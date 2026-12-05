"""KDD-27 experimental coordinator. No enrollment on import or startup."""
from __future__ import annotations

import argparse
import datetime as dt
import html
import json
import math
import os
from pathlib import Path
import signal
import shutil
import shlex
import stat
import subprocess
import sys
import threading
import time
import urllib.request
import zlib

from scripts import kdd27_runtime as rt
from scripts.kdd27_families import SPECS, TRIAL_PERIODS

def schema(store):
    with store.connection() as c:
        c.executescript("""
        CREATE TABLE IF NOT EXISTS trial_policy(
          id INTEGER PRIMARY KEY CHECK(id=1), starts TEXT NOT NULL, expires TEXT NOT NULL,
          daily_budget INTEGER NOT NULL, private_allowed INTEGER NOT NULL,
          export_allowed INTEGER NOT NULL);
        CREATE TABLE IF NOT EXISTS service_state(key TEXT PRIMARY KEY, value TEXT NOT NULL);
        CREATE TABLE IF NOT EXISTS monitor_alerts(
          id TEXT PRIMARY KEY, observation_id TEXT NOT NULL, pair_key TEXT NOT NULL,
          pair TEXT NOT NULL, observed_at TEXT NOT NULL, value_pct REAL NOT NULL,
          previous_id TEXT NOT NULL, focus_until TEXT NOT NULL);
        CREATE TABLE IF NOT EXISTS battery_samples(
          observed_at TEXT PRIMARY KEY, payload_json TEXT NOT NULL);
        CREATE TABLE IF NOT EXISTS drive_receipts(
          observation_id TEXT PRIMARY KEY, sha256 TEXT NOT NULL, drive_file_id TEXT NOT NULL,
          verified_at TEXT NOT NULL);
        CREATE TABLE IF NOT EXISTS monitor_exports(
          observation_id TEXT PRIMARY KEY, filename TEXT NOT NULL, sha256 TEXT NOT NULL,
          staged_at TEXT NOT NULL);
        """)

def configure_trial(store, expires, *, periods=None, daily_budget=6000,
                    allow_private=False, export_history=False, now=None,
                    allow_futures_private=False, futures_period=None, futures_history_period=None,
                    export_futures_history=False):
    """Call only after separate authorization; no network or private reads."""
    now=rt.instant(now); expires=rt.instant(expires)
    periods=dict(TRIAL_PERIODS if periods is None else periods)
    if set(periods)!=set(TRIAL_PERIODS) or any(type(v) is not int or not 60<=v<=86400 for v in periods.values()):
        raise ValueError("Invalid trial periods")
    if type(daily_budget) is not int or not 1<=daily_budget<=10000:
        raise ValueError("Invalid experimental budget")
    if not now<expires<=now+dt.timedelta(days=30):
        raise ValueError("Trial expiry must be within 30 days")
    if export_history and not allow_private:
        raise ValueError("Private history export needs separate authorization")
    if (futures_period is not None or futures_history_period is not None or export_futures_history) and not allow_futures_private:
        raise ValueError("Futures private authorization required")
    if export_futures_history and not export_history:
        raise ValueError("Futures history needs explicit private export authorization")
    for name,value in (("futures_account",futures_period),("futures_account_history",futures_history_period)):
        if value is not None:
            if type(value) is not int or not 60<=value<=86400:raise ValueError("Explicit Futures period required")
            periods[name]=value
    schema(store)
    with store.exclusive(nonblocking=True), store.connection() as c:
        c.execute("BEGIN IMMEDIATE")
        if c.execute("SELECT 1 FROM jobs WHERE enabled=1").fetchone():
            raise ValueError("Stop existing jobs before trial")
        stamp=int(now.timestamp())
        for name,period in periods.items():
            c.execute("INSERT INTO jobs VALUES(?,?,?,?,1,'C') ON CONFLICT(name) DO UPDATE SET "
                      "interval_s=excluded.interval_s,epoch_s=excluded.epoch_s,next_due_s=excluded.next_due_s,enabled=1,profile='C'",
                      (name,period,stamp,stamp))
        c.execute("INSERT OR REPLACE INTO trial_policy VALUES(1,?,?,?,?,?)",
                  (rt.iso(now),rt.iso(expires),daily_budget,int(allow_private),int(export_history)))
        c.execute("INSERT OR REPLACE INTO service_state VALUES(?,?)",
                  ("futures_policy",json.dumps({"private_allowed":allow_futures_private is True,
                    "export_allowed":export_futures_history is True,"expires":rt.iso(expires)})))
        c.commit()

def stop_trial(store):
    schema(store)
    with store.exclusive(nonblocking=True), store.connection() as c:
        c.execute("BEGIN IMMEDIATE")
        c.execute("UPDATE jobs SET enabled=0 WHERE profile='C'")
        c.execute("DELETE FROM trial_policy")
        c.execute("DELETE FROM service_state WHERE key='futures_policy'")
        c.commit()

def policy(store, now=None):
    now=rt.instant(now)
    with store.connection() as c:
        row=c.execute("SELECT starts,expires,daily_budget,private_allowed,export_allowed FROM trial_policy WHERE id=1").fetchone()
        frow=c.execute("SELECT value FROM service_state WHERE key='futures_policy'").fetchone()
    if not row:return None
    future=json.loads(frow[0]) if frow else {}
    active=row[0]<=rt.iso(now)<row[1]
    enabled=active and future.get("expires")==row[1] and future.get("private_allowed") is True
    return dict(starts=row[0],expires=row[1],daily_budget=row[2],private_allowed=bool(row[3]),
                export_allowed=bool(row[4]),active=active, futures_private_allowed=enabled,
                futures_export_allowed=enabled and future.get("export_allowed") is True)

def used_calls(store, now=None):
    now=rt.instant(now)
    start=now.replace(hour=0,minute=0,second=0,microsecond=0).timestamp()
    total=0
    with store.connection() as c:
        rows=c.execute("SELECT status,metrics_json FROM runs WHERE start_s>=?",(start,)).fetchall()
    for status,raw in rows:
        try:
            m=json.loads(raw or "{}")
            if "reserved_calls" not in m:continue
            total+=int(m.get("total",{}).get("calls",m["reserved_calls"])) if status!="IN_CORSO" else int(m["reserved_calls"])
        except (ValueError,TypeError,KeyError):continue
    return total

def put_state(store,key,value):
    with store.connection() as c:
        c.execute("INSERT INTO service_state VALUES(?,?) ON CONFLICT(key) DO UPDATE SET value=excluded.value",
                  (key,json.dumps(value,ensure_ascii=False)))

def alerts(store,now=None):
    """Same native pair, positive finite prices, short elapsed window; no recommendation."""
    now=rt.instant(now)
    with store.connection() as c:
        rows=c.execute("SELECT observation_id,observed_at,sha256,payload_z FROM observations WHERE "
                       "family='market_catalog' AND state='OSSERVATO' ORDER BY observed_at DESC,received_at DESC LIMIT 2").fetchall()
        if len(rows)<2:return []
        new,old=rows
        age=(now-dt.datetime.fromisoformat(new[1])).total_seconds()
        gap=(dt.datetime.fromisoformat(new[1])-dt.datetime.fromisoformat(old[1])).total_seconds()
        if not 0<=age<=1800 or not 0<gap<=2400:return []
        def marks(row):
            raw=zlib.decompress(row[3])
            if rt.sha(raw)!=row[2]:raise ValueError("CORRUZIONE_OSSERVAZIONE")
            return {r["pair_key"]:r for r in json.loads(raw)["quotazioni_riesame"]["righe"]}
        before,after=marks(old),marks(new)
        out=[]
        for key in sorted(before.keys() & after.keys()):
            a,b=before[key],after[key]
            if a["pair"]!=b["pair"] or a["quote"]!=b["quote"]:continue
            try:
                x,y=float(a["prezzo_quote"]),float(b["prezzo_quote"])
                if not (math.isfinite(x) and math.isfinite(y) and min(x,y)>0):continue
                delta=(y/x-1)*100
                if not math.isfinite(delta) or abs(delta)<3:continue
            except (ValueError,TypeError,ZeroDivisionError):continue
            ident=rt.sha(rt.encode([new[0],key,"VARIAZIONE_3PCT"]))
            until=rt.iso(dt.datetime.fromisoformat(new[1])+dt.timedelta(hours=1))
            cur=c.execute("INSERT OR IGNORE INTO monitor_alerts VALUES(?,?,?,?,?,?,?,?)",
                          (ident,new[0],key,b["pair"],new[1],delta,old[0],until))
            if cur.rowcount:out.append(ident)
        return out

def focus(store,now=None):
    with store.connection() as c:
        return [r[0] for r in c.execute("SELECT pair_key FROM monitor_alerts WHERE focus_until>? AND observed_at<=? "
                  "GROUP BY pair_key ORDER BY MAX(ABS(value_pct)) DESC,pair_key LIMIT 2",(rt.iso(rt.instant(now)),rt.iso(rt.instant(now))))]

def export_pending(store,root=None,limit=4,*,allow_futures_export=False):
    """Stage historical copies, not dossiers. A staged file is NOT a Drive receipt."""
    from scripts import kdd_drive_exchange as ex
    root=Path(root) if root is not None else ex.EXCHANGE_ROOT
    if root.is_symlink() or not root.is_dir():raise ValueError("PRIVATE_HANDOFF_NOT_AVAILABLE")
    names=tuple(name for name,spec in SPECS.items() if not spec.get("private_futures") or allow_futures_export is True)
    placeholders=",".join("?" for _ in names)
    done=[]
    with store.exclusive(nonblocking=True),store.connection() as c:
        rows=c.execute("SELECT o.observation_id,o.run_id,o.family,o.observed_at,o.received_at,o.sha256,o.payload_z,o.state "
                       "FROM observations o LEFT JOIN monitor_exports e ON o.observation_id=e.observation_id "
                       "WHERE e.observation_id IS NULL AND o.family IN ("+placeholders+") "
                       "ORDER BY o.received_at,o.observation_id LIMIT ?",(*names,limit)).fetchall()
        for ident,run,family,observed,received,digest,compressed,state in rows:
            raw=zlib.decompress(compressed)
            if rt.sha(raw)!=digest:raise ValueError("CORRUZIONE_OSSERVAZIONE")
            body=rt.encode(dict(schema="KDD_HISTORY_V1",observation_id=ident,run_id=run,
                    family=family,observed_at=observed,received_at=received,payload_sha256=digest,
                    state=state,payload=json.loads(raw)))
            digest_file=rt.sha(body)
            filename="kdd_history_v001_"+ident+"_"+digest_file+".json"
            ex._publish_export_file(root,filename,body)
            fd=os.open(root,os.O_RDONLY)
            try:os.fsync(fd)
            finally:os.close(fd)
            c.execute("INSERT INTO monitor_exports VALUES(?,?,?,?)",
                      (ident,filename,digest_file,rt.iso()))
            done.append(filename)
    return done

def verify_drive_copy(store,path,drive_file_id):
    """Verify an independently retrieved Drive copy; origin supplied by operator.
    Never infer a remote receipt from the outgoing FolderSync directory.
    """
    import re
    from scripts import kdd_drive_exchange as ex
    path=Path(path)
    if path.resolve().is_relative_to(ex.EXCHANGE_ROOT.resolve()):
        raise ValueError("Outgoing staging is not Drive evidence")
    if not re.fullmatch(r"[A-Za-z0-9_-]{1,200}",drive_file_id):
        raise ValueError("Invalid Drive file ID")
    schema(store)
    with store.exclusive(nonblocking=True),store.connection() as c:
        row=c.execute("SELECT observation_id,sha256 FROM monitor_exports WHERE filename=?",(path.name,)).fetchone()
        if not row:raise ValueError("Unknown historical export")
        fd=os.open(path,os.O_RDONLY|os.O_NOFOLLOW|os.O_NONBLOCK)
        try:
            if not stat.S_ISREG(os.fstat(fd).st_mode):raise ValueError("Not a regular file")
            with os.fdopen(fd,"rb",closefd=False) as stream:
                import hashlib
                digest=hashlib.file_digest(stream,"sha256").hexdigest()
        finally:os.close(fd)
        if digest!=row[1]:raise ValueError("Drive copy digest mismatch")
        c.execute("INSERT OR IGNORE INTO drive_receipts VALUES(?,?,?,?)",(row[0],digest,drive_file_id,rt.iso()))
    return row[0]

def prepare_services(destination,root,python,bash,sv):
    """Generate disabled runit service templates OUTSIDE installed services.
    No enrollment, start, wake-lock, package installation or boot registration.
    """
    dest=Path(destination)
    if dest.exists():raise ValueError("Destination must be new")
    paths=[Path(v) for v in (root,python,bash,sv)]
    if not all(p.is_absolute() for p in paths):raise ValueError("Absolute paths required")
    root,python,bash,sv=map(str,paths)
    for name,action in (("kdd-monitor","run"),("kdd-web","watch-web")):
        d=dest/name;d.mkdir(parents=True,mode=0o700)
        (d/"down").touch()
        program="#!"+bash+"\ncd "+shlex.quote(root)+" || exit 1\nexec "+shlex.quote(python)+" -m scripts.kdd27_service "+action+"\n"
        (d/"run").write_text(program);(d/"run").chmod(0o700)
    # Boot helper is deliberately only a template; user must first install runit.
    (dest/"boot-template").write_text("#!"+bash+"\n# Copy only after explicit boot GO and termux-services setup.\n. "+shlex.quote(str(Path(sv).parent.parent/"etc/profile.d/start-services.sh"))+"\n")
    return str(dest)

def battery_sample(store,now=None):
    """Optional Android Termux:API measurement, not an estimate of energy use."""
    now=rt.instant(now)
    with store.connection() as c:
        last=c.execute("SELECT MAX(observed_at) FROM battery_samples").fetchone()[0]
        if last and (now-dt.datetime.fromisoformat(last)).total_seconds()<1800:return
    binary=shutil.which("termux-battery-status")
    result={"stato":"NON_DISPONIBILE"}
    if binary:
        try:
            proc=subprocess.run([binary],capture_output=True,timeout=5,check=True)
            data=json.loads(proc.stdout)
            value=data.get("percentage")
            if type(value) is int and 0<=value<=100:
                result={"stato":"OSSERVATO","percentage":value,
                        "status":str(data.get("status",""))[:32],
                        "plugged":str(data.get("plugged",""))[:32]}
        except (OSError,ValueError,subprocess.SubprocessError):pass
    with store.connection() as c:
        c.execute("INSERT OR IGNORE INTO battery_samples VALUES(?,?)",(rt.iso(now),rt.encode(result).decode()))
    return result

def tick(store,now=None,*,worker=None,producer=None):
    now=rt.instant(now); schema(store)
    p=policy(store,now)
    if not p or not p["active"]:
        if p:stop_trial(store)
        return "INATTIVO"
    # Preserve explicit request identity/recovery; never create a request here.
    with store.connection() as c:
        ready=c.execute("SELECT 1 FROM dossier_requests WHERE status IN ('IN_ATTESA','IN_CORSO') OR "
                        "(status IN ('RINVIATO_PROVIDER','RINVIATO_RETE') AND next_attempt_at<=?) LIMIT 1",(rt.iso(now),)).fetchone()
    if ready:
        # Private authorization for the request itself belongs to the existing UI.
        # A trial without such authorization does not initiate/resume private dossier calls.
        if p["private_allowed"] or producer is not None:
            result=store.process_queue(producer or rt.real_dossier_producer,now,limit=1)
            if result:return "RICHIESTA_ESPLICITA"
    if worker is None:
        battery_sample(store,now)
        with store.connection() as c:
            row=c.execute("SELECT payload_json FROM battery_samples ORDER BY observed_at DESC LIMIT 1").fetchone()
        b=json.loads(row[0]) if row else {}
        if b.get("stato")=="OSSERVATO" and b.get("percentage",100)<=15 and b.get("plugged") in ("UNPLUGGED",""):
            put_state(store,"energy_warning","BATTERIA_BASSA: monitoraggio sospeso; Chrome disponibile")
            return "RINVIATO_BATTERIA"
    put_state(store,"energy_warning",None)
    free=shutil.disk_usage(store.root).free
    if free<512*1024*1024:
        put_state(store,"storage_warning","SPAZIO_INSUFFICIENTE: nuove acquisizioni sospese; storico conservato")
        return "RINVIATO_SPAZIO"
    put_state(store,"storage_warning",None)
    alerts(store,now)
    focused=focus(store,now)
    caps={}
    def reserve(name):
        cap=0 if name not in SPECS else min(SPECS[name]["producer_budget_calls"],max(0,p["daily_budget"]-used_calls(store,now)))
        caps[name]=cap
        return cap
    def work(name,ident,due):
        if name not in SPECS:raise ValueError("LEGACY_JOB_NOT_AUTHORIZED")
        if worker:return worker(name,ident,due)
        return rt.real_family_worker(store,name,ident,due,max_calls=caps[name],
                   overrides={"focus_pairs":focused},allow_private=p["private_allowed"],
                   allow_futures_private=p.get("futures_private_allowed") is True)
    extra=None
    if focused and used_calls(store,now)<p["daily_budget"]:
        with store.connection() as c:
            for name in ("spot_book","spot_trades"):
                last=c.execute("SELECT MAX(due_s) FROM runs WHERE name=?",(name,)).fetchone()[0]
                if last is None or now.timestamp()-last>=900:
                    extra=name;break
    results=store.run_due(work,now,limit=1,reservation=reserve,extra_family=extra)
    if p["export_allowed"] and p["private_allowed"]:
        try:
            export_pending(store,allow_futures_export=p.get("futures_export_allowed") is True)
            put_state(store,"handoff_error",None)
        except (OSError,ValueError,RuntimeError) as exc:put_state(store,"handoff_error",type(exc).__name__)
    put_state(store,"heartbeat",rt.iso())
    return results

def status(store,now=None):
    schema(store); now=rt.instant(now)
    p=policy(store,now)
    with store.connection() as c:
        state={k:json.loads(v) for k,v in c.execute("SELECT key,value FROM service_state")}
        recent=[dict(zip(("pair","observed_at","value_pct","source_id","previous_id","focus_until"),r))
                for r in c.execute("SELECT pair,observed_at,value_pct,observation_id,previous_id,focus_until "
                                   "FROM monitor_alerts ORDER BY observed_at DESC,id LIMIT 100")]
        size,count=c.execute("SELECT COALESCE(SUM(length(payload_z)),0),COUNT(*) FROM observations").fetchone()
        gaps=c.execute("SELECT COALESCE(SUM(count),0) FROM gaps").fetchone()[0]
        exports=c.execute("SELECT COUNT(*) FROM monitor_exports").fetchone()[0]
        receipts=c.execute("SELECT COUNT(*) FROM drive_receipts").fetchone()[0]
        battery=[{"observed_at":r[0],**json.loads(r[1])} for r in c.execute("SELECT observed_at,payload_json FROM battery_samples ORDER BY observed_at DESC LIMIT 48")]
        db_bytes=sum(p.stat().st_size for p in (store.path,Path(str(store.path)+"-wal"),Path(str(store.path)+"-shm")) if p.exists())
        metrics=[dict(family=r[0],status=r[1],metrics=json.loads(r[2] or "{}"))
                 for r in c.execute("SELECT name,status,metrics_json FROM runs ORDER BY start_s DESC LIMIT 30")]
    wallet=store.latest("wallet_spot",observed_only=True)
    future=store.latest("futures_account",observed_only=True)
    import kraken_futures_readonly as fr
    import kdd_futures_economics as fe
    future_view=fr.at_read((future or {}).get("payload"),now)
    future_alerts=fe.risk_alerts(future_view)
    return dict(policy=p,service=state,coverage=store.family_coverage(now),alerts=recent,
                futures_account=future_view,futures_alerts=future_alerts,
                wallet=wallet,compressed_bytes=size,observations=count,gaps=gaps,
                staged_not_receipts=exports-receipts,drive_verified_copies=receipts,used_calls=used_calls(store,now),recent_metrics=metrics,battery=battery,db_bytes=db_bytes)

def history(store,family, before=None, limit=20):
    if family not in SPECS or not 1<=limit<=50:raise ValueError("Invalid history selection")
    with store.connection() as c:
        sql="SELECT observation_id,run_id,observed_at,received_at,sha256,payload_z,state FROM observations WHERE family=?"
        args=[family]
        if before:
            # Cursor is a previously returned stable observation ID.
            anchor=c.execute("SELECT received_at,observation_id FROM observations WHERE family=? AND observation_id=?",(family,before)).fetchone()
            if not anchor:raise ValueError("Invalid history cursor")
            sql+=" AND (received_at,observation_id)<(?,?)"
            args.extend(anchor)
        rows=c.execute(sql+" ORDER BY received_at DESC,observation_id DESC LIMIT ?",(*args,limit+1)).fetchall()
    result=[]
    for ident,run,obs,rec,digest,compressed,state in rows[:limit]:
        raw=zlib.decompress(compressed)
        if rt.sha(raw)!=digest:raise ValueError("CORRUZIONE_OSSERVAZIONE")
        result.append(dict(observation_id=ident,run_id=run,observed_at=obs,received_at=rec,sha256=digest,state=state,payload=json.loads(raw)))
    return dict(family=family,observations=result,next_cursor=result[-1]["observation_id"] if len(rows)>limit else None,
                warning="Storico datato; la presenza non attesta freschezza economica.")

def render_status(store):
    s=status(store); esc=lambda x:html.escape(str(x),quote=True)
    p=s["policy"] or {}
    beat=s["service"].get("heartbeat")
    age=(rt.instant()-dt.datetime.fromisoformat(beat)).total_seconds() if beat else None
    out=["<!doctype html><meta charset=utf-8><meta name=viewport content='width=device-width,initial-scale=1'>",
         "<title>KDD autonomia</title><h1>Autonomia KDD-27</h1><p><a href='/'>KDD</a></p>",
         "<p>Profilo: "+esc("SPERIMENTALE ATTIVO" if p.get("active") else "NON ATTIVO")+"; heartbeat: "+esc(beat)+"; età s: "+esc(round(age) if age is not None else "N/D")+"</p>",
         "<p>Chiamate periodiche UTC: "+esc(s["used_calls"])+"; archivio compresso: "+esc(s["compressed_bytes"])+" byte; lacune: "+esc(s["gaps"])+"; copie preparate (non ricevute Drive): "+esc(s["staged_not_receipts"])+"; copie Drive verificate: "+esc(s["drive_verified_copies"])+"</p>",
         "<p>Batteria: "+esc(s["battery"][0] if s["battery"] else "NON MISURATA")+"; SQLite e WAL: "+esc(s["db_bytes"])+" byte</p>",
         "<h2>Fonti</h2><table><tr><th>Famiglia</th><th>Stato</th><th>Ultima osservazione UTC</th><th>TTL (s)</th></tr>"]
    for k,v in s["coverage"].items():
        out.append("<tr><td><a href='/monitor/storico?family="+esc(k)+"'>"+esc(k)+"</a></td>"+"".join("<td>"+esc(x)+"</td>" for x in (v["stato"],v["osservato_utc"],v["ttl_s"]))+"</tr>")
    out+=["</table><h2>Segnalazioni da esaminare</h2><p>Variazione sperimentale ≥3% tra osservazioni della stessa coppia entro 40 minuti; non è proposta economica. Dati storici datati.</p><ul>"]
    for a in s["alerts"]:
        out.append("<li>"+esc(a["pair"])+" "+esc(round(a["value_pct"],2))+"% · "+esc(a["observed_at"])+" · fonte Kraken Ticker "+esc(a["source_id"])+"</li>")
    out+=["</ul><h2>Futures — osservazioni private</h2>",
          "<p>Stato: "+esc(s["futures_account"]["stato"])+" · nessuna garanzia di avviso prima della liquidazione.</p><ul>"]
    for a in s["futures_alerts"]:
        out.append("<li>"+esc(a)+"</li>")
    for pos in s["futures_account"]["posizioni"]:
        out.append("<li>"+esc(pos["contratto"]+" "+pos["direzione"]+" "+pos["size"])+"</li>")
    out+=["</ul><h2>Ultima fotografia privata archiviata</h2>"]
    w=s["wallet"]
    market=store.latest("market_catalog",observed_only=True)
    by_token={}
    for m in ((market or {}).get("payload",{}).get("quotazioni_riesame") or {}).get("righe",[]):
        by_token.setdefault(m.get("token"),[]).append(m)
    if market:
        out.append("<p>Mercato Kraken: "+esc(market["observed_at"])+" · "+esc(s["coverage"]["market_catalog"]["stato"])+"; prezzi indicativi, non eseguibili.</p>")
    if w:
        out.append("<p>"+esc(w["observed_at"])+" · "+esc(s["coverage"]["wallet_spot"]["stato"])+"</p><ul>")
        for r in w["payload"].get("wallet",{}).get("posizioni",[]):
            if isinstance(r,dict):
                token=r.get("token")
                marks="; ".join(str(m.get("pair"))+" "+str(m.get("prezzo_quote")) for m in by_token.get(token,[]))
                out.append("<li>"+esc(token)+" · quantità archiviata "+esc(r.get("quantita","N/D"))+" · "+esc(marks or "quotazione non disponibile")+"</li>")
        out.append("</ul>")
    else:out.append("<p>Non acquisita.</p>")
    scan=store.latest("scanner",observed_only=True)
    if scan:
        out.append("<h2>Mercati da esaminare</h2><p>"+esc(scan["observed_at"])+" · "+esc(s["coverage"]["scanner"]["stato"])+" · copertura progressiva "+esc(scan["payload"].get("copertura"))+"%</p><ul>")
        for r in scan["payload"].get("shortlist",[]):
            out.append("<li>"+esc(r.get("token"))+" · "+esc(r.get("pair"))+" · "+esc(r.get("categoria"))+"</li>")
        out.append("</ul>")
    four=store.latest("portfolio_4tf",observed_only=True)
    if four:
        data=four["payload"]; selection=data.get("selezione_scanner") or {}
        out.append("<h2>Quattro timeframe: patrimonio e candidati</h2><p>Campione archiviato UTC: "+esc(four["observed_at"])+
                   "; selezione scanner UTC: "+esc(selection.get("osservato_utc"))+
                   ". Stati alla raccolta, non prova di attualità economica. "+
                   "<a href='/monitor/storico?family=portfolio_4tf'>Storico integrale 4TF</a></p>")
        out.append("<table><tr><th>Ambito</th><th>Asset / coppia</th><th>15m</th><th>1H</th><th>4H</th><th>1D</th></tr>")
        for group,label in (("posizioni","Patrimonio"),("candidati","Candidato scanner")):
            for row in data.get(group,[]):
                frames=row.get("timeframe",{})
                out.append("<tr><td>"+esc(label)+"</td><td>"+esc(row.get("token"))+" / "+esc(row.get("coppia"))+"</td>")
                for tf in ("15m","1H","4H","1D"):
                    frame=frames.get(tf,{})
                    out.append("<td>"+esc(frame.get("stato","NON_DISPONIBILE"))+" · "+esc(frame.get("chiusura_utc","N/D"))+"</td>")
                out.append("</tr>")
        out.append("</table>")
    for key in ("storage_warning","energy_warning","handoff_error","last_error"):
        if s["service"].get(key):out.append("<p>"+esc(s["service"][key])+"</p>")
    out.append("<p><a href='/monitor/storico'>Stato e dati archiviati JSON</a></p>")
    return "".join(out)

def run(store):
    stop=threading.Event()
    for sig in (signal.SIGTERM,signal.SIGINT):signal.signal(sig,lambda *_:stop.set())
    schema(store)
    while not stop.is_set():
        try:
            outcome=tick(store)
            put_state(store,"heartbeat",rt.iso())
            put_state(store,"last_error",None)
        except Exception as exc:
            put_state(store,"last_error",type(exc).__name__)
        stop.wait(2 if isinstance(locals().get("outcome"),list) and outcome else 10)

def watch_web(root):
    """Restart only the child owned by this process; never kill an existing service."""
    stop=threading.Event()
    for sig in (signal.SIGTERM,signal.SIGINT):signal.signal(sig,lambda *_:stop.set())
    def health():
        with urllib.request.urlopen("http://127.0.0.1:8765/stato",timeout=5) as res:
            return res.status==200
    while not stop.is_set():
        child=subprocess.Popen([sys.executable,str(root/"serve.py")],cwd=root)
        try:
            failures=0
            while not stop.wait(10) and child.poll() is None:
                try:failures=0 if health() else failures+1
                except (OSError,ValueError):failures+=1
                if failures>=3:break
        finally:
            if child.poll() is None:
                child.terminate()
                try:child.wait(timeout=10)
                except subprocess.TimeoutExpired:child.kill();child.wait()
        stop.wait(15)

def main():
    parser=argparse.ArgumentParser()
    parser.add_argument("action",choices=("run","watch-web","configure-trial","stop-trial","status","verify-drive-copy","prepare-services"))
    parser.add_argument("--until");parser.add_argument("--daily-budget",type=int,default=6000)
    parser.add_argument("--periods-json");parser.add_argument("--allow-private",action="store_true")
    parser.add_argument("--allow-futures-private",action="store_true")
    parser.add_argument("--futures-period",type=int)
    parser.add_argument("--futures-history-period",type=int)
    parser.add_argument("--export-futures-history",action="store_true")
    parser.add_argument("--export-history",action="store_true")
    parser.add_argument("--copy");parser.add_argument("--drive-file-id")
    parser.add_argument("--destination");parser.add_argument("--installed-root");parser.add_argument("--python");parser.add_argument("--bash");parser.add_argument("--sv")
    args=parser.parse_args()
    if args.action=="prepare-services":
        if not all((args.destination,args.installed_root,args.python,args.bash,args.sv)):parser.error("absolute template paths required")
        return print(prepare_services(args.destination,args.installed_root,args.python,args.bash,args.sv))
    if args.action=="watch-web":return watch_web(Path(__file__).resolve().parents[1])
    store=rt.Store()
    if args.action=="verify-drive-copy":
        if not args.copy or not args.drive_file_id:parser.error("--copy and --drive-file-id required")
        return print(verify_drive_copy(store,args.copy,args.drive_file_id))
    if args.action=="configure-trial":
        if not args.until:parser.error("--until UTC is required")
        return configure_trial(store,dt.datetime.fromisoformat(args.until),daily_budget=args.daily_budget,
                 periods=json.loads(args.periods_json) if args.periods_json else None,
                 allow_private=args.allow_private,export_history=args.export_history,
                 allow_futures_private=args.allow_futures_private,futures_period=args.futures_period,
                 futures_history_period=args.futures_history_period,export_futures_history=args.export_futures_history)
    if args.action=="stop-trial":return stop_trial(store)
    if args.action=="run":return run(store)
    print(json.dumps(status(store),ensure_ascii=False))

if __name__=="__main__":main()
