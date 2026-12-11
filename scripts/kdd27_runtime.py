"""KDD-27: durable experimental scheduler, source observations and dossier queue.

No job is installed or enabled by importing this module. All data stays local:
no private source or balance is transmitted to GitHub. Python stdlib only.
The original producers, packet and Drive bridge remain authoritative.
"""
from __future__ import annotations

import argparse
import contextlib
import datetime as dt
import fcntl
import hashlib
import json
import os
import re
from pathlib import Path
import sqlite3
import time
import uuid
import zlib

UTC = dt.timezone.utc
SCHEMA = 1
# Experimental configurations only; no automatic enrollment or Android job.
PROFILES = {"A": 7200, "B": 3600}
MONITOR_JOB = "legacy_public_and_wallet_refresh"
MAX_BATCH = 40  # Work per invocation, NEVER an admission or daily dossier cap.


class BudgetDeferred(RuntimeError):
    """A source refresh is deferred, never reported as current."""
    def __init__(self, reason, retry_at=None):
        super().__init__(reason)
        self.retry_at=retry_at
CACHE_SECONDS = 300
SNAPSHOT_MAX_AGE_SECONDS = 600


def instant(value=None):
    if value is None:
        return dt.datetime.now(UTC)
    if isinstance(value, (int, float)):
        return dt.datetime.fromtimestamp(value, UTC)
    if isinstance(value, dt.datetime) and value.tzinfo:
        return value.astimezone(UTC)
    raise ValueError("Aware UTC timestamp required")


def iso(value=None):
    return instant(value).isoformat(timespec="microseconds")


def sha(raw):
    return hashlib.sha256(raw).hexdigest()


def encode(obj):
    return json.dumps(obj, ensure_ascii=False, sort_keys=True, separators=(",", ":"),
                      allow_nan=False).encode("utf-8")


def private_root():
    # Exact app-local destination, never the FolderSync export directory.
    return Path(__file__).resolve().parents[1] / ".kdd27_private"



def read_analytic_history(family, since, until, *, root=None, limit=500):
    """Bounded, read-only view of the existing periodic archive; no refresh."""
    if family not in {"spot_trades","futures_public","network_defi","primary_events","macro_context","portfolio_4tf"}:
        raise ValueError("Famiglia non ammessa")
    lo,hi=instant(since),instant(until)
    if lo>hi or type(limit) is not int or not 1<=limit<=500:
        raise ValueError("Intervallo o limite")
    path=(Path(root) if root is not None else private_root())/"monitor.sqlite3"
    if not path.exists():return []
    if path.is_symlink() or not path.is_file():raise ValueError("Archivio non verificabile")
    out=[]
    with contextlib.closing(sqlite3.connect(path.resolve().as_uri()+"?mode=ro",uri=True)) as c:
        sql=("SELECT observation_id,run_id,observed_at,received_at,sha256,payload_z,payload_bytes "
             "FROM observations WHERE family=? AND state='OSSERVATO' AND observed_at>=? AND observed_at<=? AND received_at<=? "
             "ORDER BY observed_at DESC,observation_id DESC LIMIT ?")
        for uid,rid,stamp,received,digest,compressed,size in c.execute(sql,(family,lo.isoformat(timespec="seconds"),hi.isoformat(timespec="microseconds"),hi.isoformat(timespec="microseconds"),limit)):
            observed=instant(dt.datetime.fromisoformat(stamp))
            if not lo<=observed<=hi or instant(dt.datetime.fromisoformat(received))>hi:continue
            raw=zlib.decompress(compressed)
            if len(raw)!=size or sha(raw)!=digest or uid!=sha(encode([rid,family,stamp,digest])):
                raise ValueError("CORRUZIONE_OSSERVAZIONE")
            obj=json.loads(raw)
            if encode(obj)!=raw or not isinstance(obj,dict):raise ValueError("Payload non canonico")
            out.append({"observation_id":uid,"sha256":digest,"osservato_utc":stamp,
                        "ricevuto_utc":received,"payload":obj})
    return list(reversed(out))


def spot_history(pair, pair_key, since, until, *, root=None, intervals=()):
    import flusso_spot
    observations=read_analytic_history("spot_trades",since,until,root=root)
    samples=[];provenance=[]
    for o in observations:
        rows=[r for r in o["payload"].get("coppie",[]) if r.get("pair_key")==pair_key and r.get("coppia")==pair]
        if rows:
            samples.extend(rows)
            provenance.append({k:o[k] for k in ("observation_id","sha256","osservato_utc")})
    result=flusso_spot.continuity(samples,pair,pair_key,intervals=intervals)
    result["provenienza"]=provenance
    result["tipo"]="STORICO_NON_ATTESTA_FRESCHEZZA"
    return result


def futures_history(tokens, since, until, *, root=None):
    import kdd_futures_flow
    return kdd_futures_flow.historical_markets(
        read_analytic_history("futures_public",since,until,root=root),tokens,until)


def analytic_archive_context(pairs,tokens,until,*,root=None,intervals=None,since=None,limit=48):
    """Bounded historical consultation from the original archive; never current evidence.
    One scan per family, no refresh, no proposal prerequisite.
    """
    import flusso_spot,kdd_futures_flow
    until=instant(until);since=instant(since) if since is not None else until-dt.timedelta(days=3)
    if not since<until or until-since>dt.timedelta(days=3) or type(limit) is not int or not 1<=limit<=500:
        raise ValueError("Periodo storico massimo 72 ore per consultazione; selezionare un periodo precedente")
    pairs=sorted(set((pair,key) for pair,key in pairs if isinstance(pair,str) and pair.count("/")==1 and isinstance(key,str) and key))[:204]
    tokens=sorted(set(t for t in tokens if isinstance(t,str)))[:204]
    obs=read_analytic_history("spot_trades",since,until,root=root,limit=limit) if pairs else []
    futures=read_analytic_history("futures_public",since,until,root=root,limit=limit) if tokens else []
    samples={k:[] for k in pairs}
    provenance={k:[] for k in pairs}
    for o in obs:
        for r in o["payload"].get("coppie",[]):
            key=(r.get("coppia"),r.get("pair_key"))
            if key not in samples:continue
            samples[key].append(r)
            provenance[key].append({k:o[k] for k in ("observation_id","sha256","osservato_utc")})
    spot=[dict(flusso_spot.continuity(samples[k],*k,intervals=(intervals or {}).get(k,[])),provenienza=provenance[k]) for k in pairs]
    future=kdd_futures_flow.historical_markets(futures,tokens,until)
    return {"schema":"kdd_storico_analitico_v001","stato":"STORICO_NON_ATTESTA_FRESCHEZZA",
            "da_utc":iso(since),"fino_utc":iso(until),"limite_osservazioni_per_famiglia":limit,
            "n_spot":len(obs),"n_futures":len(futures),"spot":spot,"futures":future,
            "provenienza_futures":[{k:o[k] for k in ("observation_id","sha256","osservato_utc")} for o in futures],
            "limite":f"Ultime {limit} osservazioni per famiglia nel periodo scelto (massimo 72h); non copertura universale. Sintesi produttore da originali SQLite verificati; non attestazione indipendente del consumer."}


def analytic_archive_for_dossier(dossier,until,*,root=None):
    positions=(dossier.get("patrimonio_4tf") or {}).get("posizioni",[])
    candidates=dossier.get("candidati",[])
    pairs=[(r.get("coppia"),r.get("pair_key")) for r in positions if isinstance(r,dict)]
    pairs.extend((r.get("coppia_analisi"),r.get("kraken_pair_key")) for r in candidates if isinstance(r,dict))
    tokens=[r.get("token") for r in positions+candidates if isinstance(r,dict)]
    intervals={}
    def add(pair,key,frames):
        if not isinstance(pair,str) or not key or not isinstance(frames,dict):return
        for tf,seconds in (("15m",900),("1H",3600),("4H",14400),("1D",86400)):
            try:
                f=frames[tf];end=instant(dt.datetime.fromisoformat(f["chiusura_utc"])).timestamp()
                if end<=until.timestamp():
                    x=(end-seconds,end);arr=intervals.setdefault((pair,key),[])
                    if x not in arr:arr.append(x)
            except (TypeError,KeyError,ValueError,AttributeError):continue
    for r in positions:
        if isinstance(r,dict):add(r.get("coppia"),r.get("pair_key"),r.get("timeframe"))
    for r in candidates:
        if isinstance(r,dict):
            tf=r.get("tecnica_4tf") or {}
            add(r.get("coppia_analisi"),r.get("kraken_pair_key"),tf.get("timeframe"))
    return analytic_archive_context(pairs,tokens,until,root=root,intervals=intervals)


def review_observations(horizon, now, *, root=None, required_tokens=None):
    """Read the existing SQLite archive, without enrolling jobs or writing.
    Selection uses the recorded actual ticker clock, not the current wallet.
    Return only the earliest observation(s), including missing mark coverage.
    """
    horizon=instant(horizon);now=instant(now)
    path=(Path(root) if root is not None else private_root())/"monitor.sqlite3"
    if not path.exists():return []
    if path.is_symlink() or not path.is_file():
        raise ValueError("Archivio monitor non verificabile")
    best_time=None;best=[]
    def parse(stamp):
        return instant(dt.datetime.fromisoformat(stamp))
    with contextlib.closing(sqlite3.connect(path.resolve().as_uri()+"?mode=ro",uri=True)) as c:
        families=(MONITOR_JOB,"DOSSIER_FRESHNESS","market_catalog")
        if required_tokens is not None:families+=("ECONOMIC_EVIDENCE",)
        placeholders=",".join("?" for _ in families)
        sql=("SELECT observation_id, run_id, family, observed_at, received_at, sha256, payload_z "
             "FROM observations WHERE state='OSSERVATO' AND family IN ("+placeholders+") "
             "AND observed_at>=? AND observed_at<? ORDER BY observed_at,observation_id")
        for uid,run_id,family,observed_at,received_at,digest,compressed in c.execute(
                sql,(*families,
                     horizon.isoformat(timespec="seconds"),(now+dt.timedelta(seconds=1)).isoformat(timespec="seconds"))):
            recorded=parse(observed_at)
            if recorded<horizon or recorded>now:continue
            raw=zlib.decompress(compressed)
            expected=(sha(encode(["DOSSIER_FRESHNESS",observed_at,digest])) if family=="DOSSIER_FRESHNESS"
                      else sha(encode([run_id,family,observed_at,digest])))
            if sha(raw)!=digest or uid!=expected:
                raise ValueError("CORRUZIONE_OSSERVAZIONE")
            obj=json.loads(raw)
            if family=="ECONOMIC_EVIDENCE":
                public=obj["pubblico"]
                if (obj.get("request_id")!=run_id or public["ticker_utc"]!=observed_at
                        or obj.get("schema") not in ("kdd_economic_evidence_v001","kdd_economic_evidence_v002")):
                    raise ValueError("Identità osservazione economica")
                # A selective acquisition for unrelated assets is not a
                # pertinent observation of this frozen counterfactual basket.
                if not set(required_tokens)<=set(public["richiesti"])|set(public["valutazione_richiesta"]):
                    continue
                snapshot={"rilevazione_utc":observed_at,"quotazioni_riesame":public["marks"],
                          "orari_fonti":{"kraken_ticker_risposta_utc":observed_at}}
            elif family==MONITOR_JOB:
                if obj.get("schema")!="kdd27_monitor_observation_v001":
                    raise ValueError("Schema osservazione monitor")
                snapshot=obj["snapshot"]
            elif family=="DOSSIER_FRESHNESS":
                snapshot=obj
            else:
                # The independent catalog already archives AssetPairs/Ticker.
                # New observations carry the producer's actual completion time.
                snapshot=obj
            if family=="market_catalog":
                mark=snapshot.get("quotazioni_riesame")
                clock=snapshot.get("ticker_osservato_utc")
                # An old family observation without actual ticker time is a
                # documented lacuna, not a fresh mark derived with a new clock.
            else:
                if parse(snapshot["rilevazione_utc"])!=recorded:
                    raise ValueError("Orario snapshot SQLite discordante")
                mark=snapshot.get("quotazioni_riesame")
                clock=(snapshot.get("orari_fonti") or {}).get("kraken_ticker_risposta_utc")
            if isinstance(mark,dict) and mark.get("osservato_utc"):
                actual=parse(mark["osservato_utc"])
                if clock and actual!=parse(clock):
                    raise ValueError("Orologio ticker SQLite discordante")
                if parse(mark["rilevazione_utc"])!=recorded:
                    raise ValueError("Fotografia ticker SQLite discordante")
            else:
                actual=parse(clock) if clock else recorded
                mark=None
            if actual>recorded or actual>now:
                raise ValueError("Ticker SQLite futuro")
            if actual<horizon:continue
            row={"observation_id":uid,"sha256":digest,"family":family,
                 "osservato_utc":actual.isoformat(),"quotazioni":mark}
            if best_time is None or actual<best_time:
                best_time=actual;best=[row]
            elif actual==best_time:best.append(row)
    return best



def read_futures_accounting(now, *, since=None, until=None, root=None):
    """Read immutable previously captured history from the same observation store."""
    import kraken_futures_readonly as fr
    now=instant(now)
    root=Path(root) if root is not None else private_root()
    path=root/"monitor.sqlite3"
    samples=[]
    if not path.exists():return fr.accounting_history(samples,now,since=since,until=until)
    if path.is_symlink() or not path.is_file():raise ValueError("Archivio monitor non verificabile")
    with contextlib.closing(sqlite3.connect(path.resolve().as_uri()+"?mode=ro",uri=True)) as c:
        sql=("SELECT observation_id,run_id,family,observed_at,received_at,sha256,payload_z,payload_bytes FROM observations "
             "WHERE family IN ('futures_account_history','futures_account') AND state='OSSERVATO' ORDER BY observed_at,observation_id")
        for uid,rid,family,stamp,received,digest,compressed,size in c.execute(sql):
            if instant(dt.datetime.fromisoformat(received))>now:continue
            raw=zlib.decompress(compressed)
            if len(raw)!=size or sha(raw)!=digest or uid!=sha(encode([rid,family,stamp,digest])):
                raise ValueError("Corruzione storico Futures")
            payload=json.loads(raw)
            if encode(payload)!=raw:raise ValueError("Storico non canonico")
            samples.append({"payload":payload,"received_at":received,"sha256":digest})
    return fr.accounting_history(samples,now,since=since,until=until)


def review_futures_observations(horizon,now,*,origin_id,contracts,root=None):
    """Earliest relevant targeted v002 after horizon, no new acquisition.
    Validate immutable storage through the existing reader; scope, not success,
    determines selection so missing prices do not allow looking forward."""
    horizon=instant(horizon);now=instant(now)
    root=Path(root) if root is not None else private_root()
    path=root/"monitor.sqlite3"
    if not path.exists():return []
    if path.is_symlink() or not path.is_file():raise ValueError("Archivio monitor non verificabile")
    with contextlib.closing(sqlite3.connect(path.resolve().as_uri()+"?mode=ro",uri=True)) as c:
        ids=[x[0] for x in c.execute("SELECT run_id FROM observations WHERE family='ECONOMIC_EVIDENCE' AND state='OSSERVATO' AND observed_at>=? AND observed_at<? ORDER BY observed_at,observation_id",
                (horizon.isoformat(timespec="seconds"),(now+dt.timedelta(seconds=1)).isoformat(timespec="seconds")))]
    result=[]
    for rid in ids:
        item=read_economic_evidence(request_id=rid,root=root)
        if item is None:raise ValueError("Evidenza archiviata assente")
        e=item["payload"]
        if e.get("schema")!="kdd_economic_evidence_v002" or e.get("snapshot_origine")!=origin_id:continue
        f=e["futures"];public=e["pubblico"]
        if not set(contracts)<=set(f["roster"]):continue
        stamp=instant(dt.datetime.fromisoformat(public["ticker_utc"]))
        assembled=instant(dt.datetime.fromisoformat(f["osservato_utc"]))
        if not horizon<=stamp<=assembled<=now:continue
        result.append({"observation_id":item["observation_id"],"sha256":item["sha256"],
                       "family":"ECONOMIC_EVIDENCE","osservato_utc":stamp.isoformat(),
                       "assembled":assembled.isoformat(),"quotazioni":public["marks"],"mercati":f["mercati"]})
    if not result:return []
    first=min(x["osservato_utc"] for x in result)
    return [x for x in result if x["osservato_utc"]==first]


class Store:
    def __init__(self, root=None):
        self.root = Path(root) if root is not None else private_root()
        self.root.mkdir(mode=0o700, parents=True, exist_ok=True)
        os.chmod(self.root, 0o700)
        self.path = self.root / "monitor.sqlite3"
        self.lock_path = self.root / "runner.lock"
        with self.connection() as conn:
            conn.executescript("""
              CREATE TABLE IF NOT EXISTS jobs(
                name TEXT PRIMARY KEY, interval_s INTEGER NOT NULL CHECK(interval_s >= 60),
                epoch_s INTEGER NOT NULL, next_due_s INTEGER NOT NULL,
                enabled INTEGER NOT NULL CHECK(enabled IN (0,1)),
                profile TEXT NOT NULL);
              CREATE TABLE IF NOT EXISTS runs(
                run_id TEXT PRIMARY KEY, name TEXT NOT NULL, due_s INTEGER NOT NULL,
                start_s REAL NOT NULL, finish_s REAL, status TEXT NOT NULL,
                missed INTEGER NOT NULL DEFAULT 0, error TEXT,
                metrics_json TEXT, snapshot_sha TEXT);
              CREATE INDEX IF NOT EXISTS runs_name_due ON runs(name,due_s);
              CREATE TABLE IF NOT EXISTS gaps(
                run_id TEXT PRIMARY KEY, name TEXT NOT NULL,
                start_s INTEGER NOT NULL, end_s INTEGER NOT NULL, count INTEGER NOT NULL);
              CREATE TABLE IF NOT EXISTS observations(
                observation_id TEXT PRIMARY KEY, run_id TEXT NOT NULL, family TEXT NOT NULL,
                observed_at TEXT NOT NULL, received_at TEXT NOT NULL,
                sha256 TEXT NOT NULL, payload_z BLOB NOT NULL,
                payload_bytes INTEGER NOT NULL, state TEXT NOT NULL);
              CREATE INDEX IF NOT EXISTS observations_time
                ON observations(family,observed_at);
              CREATE TABLE IF NOT EXISTS cursors(
                family TEXT PRIMARY KEY, data_json TEXT NOT NULL, updated_at TEXT NOT NULL);
              CREATE TABLE IF NOT EXISTS dossier_requests(
                request_id TEXT PRIMARY KEY, requested_at TEXT NOT NULL,
                status TEXT NOT NULL, started_at TEXT, completed_at TEXT,
                snapshot_sha TEXT, snapshot_time TEXT, dossier_sha TEXT,
                handoff_file TEXT, source_run_id TEXT,
                reused_from TEXT, error TEXT, metrics_json TEXT);
              CREATE INDEX IF NOT EXISTS dossier_pending
                ON dossier_requests(status,requested_at);
            """)
        with self.connection() as c:
            c.execute("""CREATE TABLE IF NOT EXISTS provider_pauses(
                provider TEXT PRIMARY KEY, until_utc TEXT NOT NULL,
                last_429_utc TEXT NOT NULL, attempts INTEGER NOT NULL)""")
            columns={row[1] for row in c.execute("PRAGMA table_info(dossier_requests)")}
            for name in ("snapshot_id","manifest_sha","source_observation_id",
                         "publication_state","quality_json","next_attempt_at",
                         "request_kind","request_json","economic_sha"):
                if name not in columns:
                    c.execute("ALTER TABLE dossier_requests ADD COLUMN "+name+" TEXT")
        os.chmod(self.path, 0o600)

    @contextlib.contextmanager
    def connection(self):
        c = sqlite3.connect(self.path, timeout=30, isolation_level=None)
        try:
            c.execute("PRAGMA busy_timeout=30000")
            c.execute("PRAGMA journal_mode=WAL")
            c.execute("PRAGMA synchronous=FULL")
            c.execute("PRAGMA foreign_keys=ON")
            yield c
        finally:
            c.close()

    @contextlib.contextmanager
    def exclusive(self, nonblocking=False):
        with open(self.lock_path, "a+b") as f:
            os.chmod(self.lock_path, 0o600)
            try:
                fcntl.flock(f.fileno(), fcntl.LOCK_EX |
                            (fcntl.LOCK_NB if nonblocking else 0))
            except BlockingIOError:
                raise RuntimeError("KDD27_BUSY") from None
            try:
                yield
            finally:
                fcntl.flock(f.fileno(), fcntl.LOCK_UN)

    def active_pauses(self, now=None):
        checked=iso(instant(now))
        with self.connection() as c:
            return {provider:until for provider,until in
                c.execute("SELECT provider,until_utc FROM provider_pauses"
                          " WHERE until_utc>?",(checked,))}

    def record_throttles(self, entries, now=None):
        """Persist observed provider 429, never a guessed daily request quota."""
        if not entries:
            return
        moment=instant(now)
        with self.connection() as c:
            c.execute("BEGIN IMMEDIATE")
            for entry in entries:
                provider=entry.get("provider")
                if not isinstance(provider,str) or not 1<=len(provider)<=64:
                    continue
                row=c.execute("SELECT attempts,until_utc FROM provider_pauses"
                              " WHERE provider=?",(provider,)).fetchone()
                attempts=(row[0]+1) if row else 1
                retry=entry.get("retry_after_s")
                if type(retry) is not int or not 1<=retry<=86400:
                    retry=min(3600,60*(2**min(attempts,5)))
                until=iso(moment+dt.timedelta(seconds=retry))
                if row:until=max(until,row[1])
                c.execute("INSERT INTO provider_pauses VALUES(?,?,?,?)"
                          " ON CONFLICT(provider) DO UPDATE SET"
                          " until_utc=excluded.until_utc,"
                          " last_429_utc=excluded.last_429_utc,"
                          " attempts=excluded.attempts",
                          (provider,until,iso(moment),attempts))
            c.commit()

    def setup_families(self, profile, now, *, enable=False):
        """Experimental per-source schedules; no Android enrollment.

        The caller must explicitly enable the local schedules; imports and
        status requests never create jobs or infer author approval of rates.
        """
        from scripts.kdd27_families import SPECS
        if profile not in PROFILES:
            raise ValueError("Unknown experimental profile")
        timestamp=int(instant(now).timestamp())
        with self.connection() as c:
            c.execute("BEGIN IMMEDIATE")
            for name,spec in SPECS.items():
                if profile not in spec["intervals"]:continue
                period=spec["intervals"][profile]
                epoch=timestamp-timestamp%period
                old=c.execute("SELECT name FROM jobs WHERE name=?",(name,)).fetchone()
                if old is not None:
                    c.rollback()
                    raise ValueError("Existing family schedule: "+name)
                c.execute("INSERT INTO jobs VALUES(?,?,?,?,?,?)",
                         (name,period,epoch,epoch+period,int(enable),profile))
            c.commit()

    def get_cursor(self, family):
        with self.connection() as c:
            row=c.execute("SELECT data_json FROM cursors WHERE family=?",
                          (family,)).fetchone()
        return json.loads(row[0]) if row else None

    def family_coverage(self, now=None):
        from scripts.kdd27_families import SPECS, stamped
        moment=instant(now)
        report={}
        with self.connection() as c:
            for name,spec in SPECS.items():
                attempt=c.execute("SELECT observed_at,state FROM observations"
                                  " WHERE family=? ORDER BY observed_at DESC,received_at DESC"
                                  " LIMIT 1",(name,)).fetchone()
                row=c.execute("SELECT observed_at,state FROM observations"
                              " WHERE family=? AND state='OSSERVATO'"
                              " ORDER BY observed_at DESC,received_at DESC LIMIT 1",
                              (name,)).fetchone()
                job=c.execute("SELECT interval_s,next_due_s,enabled FROM jobs"
                              " WHERE name=?",(name,)).fetchone()
                observed=stamped(row[0]) if row else None
                age=(moment-observed).total_seconds() if observed else None
                state=("NON_ACQUISITO" if row is None
                       else "FUTURO" if age < -120
                       else "SCADUTO" if age > spec["ttl_s"]
                       else "RECENTE")
                report[name]={"stato":state,
                              "ttl_s":spec["ttl_s"],
                              "eta_s":age,
                              "osservato_utc":row[0] if row else None,
                              "ultimo_tentativo_stato":attempt[1] if attempt else None,
                              "ultimo_tentativo_utc":attempt[0] if attempt else None,
                              "periodo_s":job[0] if job else None,
                              "prossima_scadenza_s":job[1] if job else None,
                              "attivo":bool(job[2]) if job else False,
                              "limite_chiamate_produttore":spec["producer_budget_calls"],
                              "budget_provider_attestato":False}
        return report

    def setup(self, profile, now, *, enable=False):
        if profile not in PROFILES:
            raise ValueError("Unknown experimental profile")
        period = PROFILES[profile]
        stamp = int(instant(now).timestamp())
        epoch = stamp - (stamp % period)
        with self.connection() as c:
            c.execute("BEGIN IMMEDIATE")
            previous = c.execute("SELECT name FROM jobs WHERE name=?", (MONITOR_JOB,)).fetchone()
            if previous:
                # No silent migration from an enrolled timetable.
                c.rollback()
                raise ValueError("Existing schedule; explicit reset needed")
            c.execute("INSERT INTO jobs VALUES(?,?,?,?,?,?)",
                      (MONITOR_JOB, period, epoch, epoch + period, int(enable), profile))
            c.commit()

    def status(self):
        with self.connection() as c:
            jobs = c.execute("SELECT name,interval_s,next_due_s,enabled,profile FROM jobs").fetchall()
            pending = c.execute("SELECT status,COUNT(*) FROM dossier_requests GROUP BY status").fetchall()
            n = c.execute("SELECT COUNT(*) FROM observations").fetchone()[0]
            return {"jobs": jobs, "dossiers": dict(pending), "observations": n}

    def _recover(self, c):
        # Caller MUST hold exclusive file lock: no live sibling process can own a run.
        c.execute("UPDATE runs SET status='INTERROTTO', error='PROCESSO_INTERROTTO',"
                  " finish_s=start_s WHERE status='IN_CORSO'")
        c.execute("UPDATE dossier_requests SET status='IN_ATTESA',"
                  " error='RIPRESA_DOPO_INTERRUZIONE' WHERE status='IN_CORSO'")

    def run_due(self, worker, now=None, *, limit=None, reservation=None, extra_family=None):
        """One durable reservation at a time, dependency-first, no replay of missed slots.

        The autonomous coordinator passes limit=1 so an explicit request can
        take the shared runner lock between families. Existing callers can drain
        the due set. A killed process cannot advance jobs it never started.
        """
        from scripts.kdd27_families import SPECS
        timestamp = int(instant(now).timestamp())
        with self.exclusive(nonblocking=True):
            with self.connection() as c:
                c.execute("BEGIN IMMEDIATE")
                self._recover(c)
                if c.execute("SELECT 1 FROM sqlite_master WHERE type='table' AND name='trial_policy'").fetchone():
                    active=c.execute("SELECT 1 FROM trial_policy WHERE starts<=? AND expires>?",(iso(instant(now)),iso(instant(now)))).fetchone()
                    if not active:c.execute("UPDATE jobs SET enabled=0 WHERE profile='C'")
                if reservation is None:
                    # Profile C is executed exclusively by the budgeted coordinator.
                    eligible=" AND profile!='C'"
                else:eligible=""
                rows = c.execute("SELECT name,interval_s,next_due_s FROM jobs"
                                 " WHERE enabled=1 AND next_due_s<=?"+eligible+
                                 " ORDER BY next_due_s,name",(timestamp,)).fetchall()
                c.commit()
            extra=False
            if not rows and reservation is not None and extra_family in SPECS:
                with self.connection() as c:
                    row=c.execute("SELECT name,interval_s,next_due_s FROM jobs WHERE name=? AND enabled=1",(extra_family,)).fetchone()
                if row:
                    rows=[(row[0],row[1],timestamp)]
                    extra=True
            by_name = {row[0]:row for row in rows}
            ordered, visited = [], set()
            def visit(name):
                if name in visited or name not in by_name:
                    return
                visited.add(name)
                spec=SPECS.get(name,{})
                for dep in spec.get("dependencies",())+spec.get("optional_ordering_dependencies",()):
                    visit(dep)
                ordered.append(by_name[name])
            for name,_,_ in rows:
                visit(name)
            results = []
            for name,period,next_due in ordered[:limit]:
                missed = (timestamp - next_due) // period
                due = next_due + missed * period
                run_id = uuid.uuid4().hex
                reserved = reservation(name) if reservation else None
                with self.connection() as c:
                    c.execute("BEGIN IMMEDIATE")
                    c.execute("INSERT INTO runs(run_id,name,due_s,start_s,status,missed,metrics_json)"
                              " VALUES(?,?,?,?,?,?,?)",
                              (run_id,name,due,time.time(),"IN_CORSO",missed,
                               encode({"reserved_calls":reserved}).decode()
                               if reserved is not None else None))
                    if missed:
                        c.execute("INSERT INTO gaps VALUES(?,?,?,?,?)",
                                  (run_id,name,next_due,due-period,missed))
                    if not extra:
                        c.execute("UPDATE jobs SET next_due_s=? WHERE name=?",
                                  (due+period,name))
                    c.commit()
                try:
                    measurement = worker(name,run_id,due)
                    if not isinstance(measurement,dict) or "payload" not in measurement:
                        raise ValueError("Worker must return payload")
                    payload=measurement["payload"]
                    serialized=encode(payload)
                    digest=sha(serialized)
                    measured_at=measurement.get("observed_at") or iso()
                    metrics=dict(measurement.get("metrics") or {})
                    if reserved is not None:
                        metrics["reserved_calls"]=reserved
                    cursor=measurement.get("cursor")
                    state=measurement.get("state","OSSERVATO")
                    if state not in ("OSSERVATO","NON_ACQUISITO","NON_DISPONIBILE",
                                     "RINVIATO_BUDGET"):
                        raise ValueError("Invalid producer observation state")
                    observation_id=sha(encode([run_id,name,measured_at,digest]))
                    with self.connection() as c:
                        c.execute("BEGIN IMMEDIATE")
                        c.execute("INSERT OR IGNORE INTO observations VALUES(?,?,?,?,?,?,?,?,?)",
                                  (observation_id,run_id,name,measured_at,iso(),digest,
                                   sqlite3.Binary(zlib.compress(serialized)),len(serialized),state))
                        if cursor is not None:
                            c.execute("INSERT INTO cursors VALUES(?,?,?)"
                                      " ON CONFLICT(family) DO UPDATE SET "
                                      "data_json=excluded.data_json,updated_at=excluded.updated_at",
                                      (name,encode(cursor).decode(),iso()))
                        c.execute("UPDATE runs SET status=?,finish_s=?,metrics_json=?,snapshot_sha=? WHERE run_id=?",
                                  ("RIUSCITO" if state=="OSSERVATO" else state,time.time(),
                                   encode(metrics).decode(),digest,run_id))
                        c.commit()
                    results.append({"run_id":run_id,"status":"RIUSCITO" if state=="OSSERVATO" else state,
                                    "missed":missed,"family":name,"sha256":digest})
                except Exception as exc:
                    with self.connection() as c:
                        c.execute("UPDATE runs SET status='ERRORE',finish_s=?,error=? WHERE run_id=?",
                                  (time.time(),type(exc).__name__,run_id))
                    results.append({"run_id":run_id,"status":"ERRORE",
                                    "error":type(exc).__name__,"missed":missed,"family":name})
            return results

    def run_manual_monitor(self, worker, now=None):
        """An explicit desk refresh is also archived, without shifting A deadlines."""
        moment = instant(now)
        run_id = uuid.uuid4().hex
        with self.exclusive():
            with self.connection() as c:
                c.execute("INSERT INTO runs(run_id,name,due_s,start_s,status)"
                          " VALUES(?,?,?,?,?)", (run_id,MONITOR_JOB,
                            int(moment.timestamp()),time.time(),"IN_CORSO"))
            try:
                produced=worker(MONITOR_JOB,run_id,int(moment.timestamp()))
                raw=encode(produced["payload"])
                digest=sha(raw)
                observed=produced.get("observed_at") or iso()
                with self.connection() as c:
                    c.execute("BEGIN IMMEDIATE")
                    c.execute("INSERT INTO observations VALUES(?,?,?,?,?,?,?,?,?)",
                              (sha(encode([run_id,MONITOR_JOB,observed,digest])),run_id,
                               MONITOR_JOB,observed,iso(),digest,
                               sqlite3.Binary(zlib.compress(raw)),len(raw),"OSSERVATO"))
                    if produced.get("cursor") is not None:
                        c.execute("INSERT INTO cursors VALUES(?,?,?) ON CONFLICT(family)"
                                  " DO UPDATE SET data_json=excluded.data_json,"
                                  "updated_at=excluded.updated_at",
                                  (MONITOR_JOB,encode(produced["cursor"]).decode(),iso()))
                    c.execute("UPDATE runs SET status='MANUALE',finish_s=?,"
                              "metrics_json=?,snapshot_sha=? WHERE run_id=?",
                              (time.time(),encode(produced.get("metrics") or {}).decode(),
                               digest,run_id))
                    c.commit()
                return {"run_id":run_id,"snapshot_sha":digest,
                        "observed_at":observed,"status":"MANUALE"}
            except BaseException as exc:
                with self.connection() as c:
                    c.execute("UPDATE runs SET status='ERRORE',finish_s=?,error=?"
                              " WHERE run_id=?",
                              (time.time(),type(exc).__name__,run_id))
                raise

    def record_dossier_snapshot(self, request_id, snapshot, observed_at):
        """Append an independently acquired B snapshot, never alter A calendar."""
        raw = encode(snapshot)
        digest = sha(raw)
        observed = dt.datetime.fromisoformat(observed_at)
        if observed.tzinfo is None or observed > instant()+dt.timedelta(minutes=2):
            raise ValueError("Invalid dossier snapshot time")
        uid = sha(encode(['DOSSIER_FRESHNESS', observed_at, digest]))
        with self.connection() as c:
            c.execute("BEGIN IMMEDIATE")
            c.execute("INSERT OR IGNORE INTO observations VALUES(?,?,?,?,?,?,?,?,?)",
                      (uid, request_id, 'DOSSIER_FRESHNESS', observed_at, iso(),
                       digest, sqlite3.Binary(zlib.compress(raw)),len(raw),'OSSERVATO'))
            c.commit()
        return {'sha256':digest,'observation_id':uid}

    def latest(self, family=MONITOR_JOB, *, observed_only=False):
        with self.connection() as c:
            sql=("SELECT run_id,observed_at,sha256,payload_z,"
                 "observation_id,state,received_at"
                 " FROM observations WHERE family=?")
            if observed_only:
                sql+=" AND state='OSSERVATO'"
            row = c.execute(sql+" ORDER BY observed_at DESC,received_at DESC LIMIT 1",
                            (family,)).fetchone()
        if not row:
            return None
        raw = zlib.decompress(row[3])
        if sha(raw) != row[2]:
            raise ValueError("CORRUZIONE_OSSERVAZIONE")
        return {"run_id": row[0], "observed_at": row[1],
                "sha256": row[2], "payload": json.loads(raw),
                "observation_id":row[4],"state":row[5],
                "received_at":row[6]}

    def enqueue_dossier(self, request_id=None, now=None):
        request_id = request_id or uuid.uuid4().hex
        if not isinstance(request_id, str) or not 1 <= len(request_id) <= 80:
            raise ValueError("Invalid request id")
        timestamp = iso(now)
        with self.connection() as c:
            c.execute("BEGIN IMMEDIATE")
            row = c.execute("SELECT status,request_kind FROM dossier_requests WHERE request_id=?",
                            (request_id,)).fetchone()
            if row:
                if row[1] not in (None,"DOSSIER"):
                    raise ValueError("Identificativo richiesta già associato")
                c.commit()
                return {"request_id": request_id, "status": row[0], "reused_id": True}
            c.execute("INSERT INTO dossier_requests(request_id,requested_at,status)"
                      " VALUES(?,?,'IN_ATTESA')", (request_id,timestamp))
            c.commit()
        return {"request_id": request_id, "status": "IN_ATTESA", "reused_id": False}

    def enqueue_economic(self, origin_snapshot_id, tokens, request_id=None, now=None, *, futures_contracts=None, wallet_mode=None, futures_private=False, futures_export=False, spot_fees_private=False, spot_fees_export=False):
        """Explicit request on the same queue and runner lock as the dossier."""
        from scripts import kdd_wallet_packet_g0 as wallet
        request_id = request_id or uuid.uuid4().hex
        if (not isinstance(origin_snapshot_id,str) or not re.fullmatch(r"[a-f0-9]{64}",origin_snapshot_id)
                or not isinstance(request_id,str) or not re.fullmatch(r"[A-Za-z0-9._-]{1,80}",request_id)
                or not isinstance(tokens,list) or not 1<=len(tokens)<=40):
            raise ValueError("Richiesta economica non valida")
        requested=list(dict.fromkeys(wallet.canonical_wallet_alias(wallet.safe_symbol(t)) for t in tokens))
        if not requested:
            raise ValueError("Nessun asset richiesto")
        spec={"snapshot_origine":origin_snapshot_id,"tokens":requested}
        if type(spot_fees_private) is not bool or type(spot_fees_export) is not bool or (spot_fees_export and not spot_fees_private):
            raise ValueError("Consensi commissioni Spot non validi")
        if spot_fees_private:
            spec.update(spot_fees_private=True,spot_fees_export=spot_fees_export)
        if type(futures_private) is not bool or type(futures_export) is not bool:
            raise ValueError("Consensi Futures non validi")
        if futures_contracts is not None:
            import kdd_futures_flow as flow
            if wallet_mode not in (None,"SEPARATO","UNIFIED") or (wallet_mode is not None and not futures_private):
                raise ValueError("Topologia non attestata o consenso assente")
            if futures_export and not futures_private:
                raise ValueError("Consenso trasferimento privato senza acquisizione")
            spec.update(futures_contracts=flow.requested_contracts(futures_contracts),wallet_mode=wallet_mode,
                        futures_private=futures_private,futures_export=futures_export)
        elif wallet_mode is not None or futures_private or futures_export:
            raise ValueError("Consensi senza richiesta Futures")
        payload=encode(spec).decode()
        with self.connection() as c:
            c.execute("BEGIN IMMEDIATE")
            row=c.execute("SELECT status,request_kind,request_json FROM dossier_requests WHERE request_id=?",
                          (request_id,)).fetchone()
            if row:
                if row[1:]!=("ECONOMIC",payload):
                    raise ValueError("Identificativo richiesta già associato")
                return {"request_id":request_id,"status":row[0],"reused_id":True}
            c.execute("INSERT INTO dossier_requests(request_id,requested_at,status,request_kind,request_json)"
                      " VALUES(?,?,'IN_ATTESA','ECONOMIC',?)",(request_id,iso(now),payload))
            c.commit()
        return {"request_id":request_id,"status":"IN_ATTESA","reused_id":False}

    def record_economic_evidence(self, request_id, evidence):
        """Immutable existing observation store; exact JSON hash used by proposals."""
        from scripts import kdd_wallet_packet_g0 as wallet
        moment=instant()
        wallet.economic_evidence_at_read(evidence,moment,origin_snapshot_id=evidence["snapshot_origine"])
        if evidence["request_id"]!=request_id:
            raise ValueError("Evidenza di altra richiesta")
        raw=encode(evidence);digest=sha(raw);stamp=evidence["pubblico"]["ticker_utc"]
        uid=sha(encode([request_id,"ECONOMIC_EVIDENCE",stamp,digest]))
        with self.connection() as c:
            c.execute("BEGIN IMMEDIATE")
            previous=c.execute("SELECT sha256 FROM observations WHERE run_id=? AND family='ECONOMIC_EVIDENCE'",
                               (request_id,)).fetchall()
            if previous and previous!=[(digest,)]:
                raise ValueError("Richiesta economica già congelata")
            c.execute("INSERT OR IGNORE INTO observations VALUES(?,?,?,?,?,?,?,?,?)",
                      (uid,request_id,"ECONOMIC_EVIDENCE",stamp,iso(moment),digest,
                       sqlite3.Binary(zlib.compress(raw)),len(raw),"OSSERVATO"))
            c.commit()
        return {"sha256":digest,"observation_id":uid}

    def dossier_status(self, request_id=None, limit=20):
        with self.connection() as c:
            if request_id:
                rows = c.execute("SELECT * FROM dossier_requests WHERE request_id=?",
                                 (request_id,)).fetchall()
            else:
                rows = c.execute("SELECT * FROM dossier_requests ORDER BY requested_at DESC"
                                 " LIMIT ?", (limit,)).fetchall()
            keys = [item[1] for item in c.execute("PRAGMA table_info(dossier_requests)")]
        return [dict(zip(keys, row)) for row in rows]

    def process_queue(self, producer, now=None, limit=MAX_BATCH, *, wait=False):
        """Serialize dossier runs with monitor runs, without modifying job dates."""
        results = []
        with self.exclusive(nonblocking=not wait):
            with self.connection() as c:
                c.execute("BEGIN IMMEDIATE")
                self._recover(c)
                # Recover provider-delayed requests only when their recorded
                # retry clock has elapsed, without changing the original id.
                c.execute("UPDATE dossier_requests SET status='IN_ATTESA'"
                          " WHERE status IN ('RINVIATO_PROVIDER','RINVIATO_RETE')"
                          " AND next_attempt_at IS NOT NULL AND next_attempt_at<=?",
                          (iso(instant(now)),))
                c.commit()
            for _ in range(limit):
                with self.connection() as c:
                    c.execute("BEGIN IMMEDIATE")
                    row = c.execute("SELECT request_id,request_kind FROM dossier_requests WHERE"
                                    " status='IN_ATTESA' ORDER BY requested_at LIMIT 1").fetchone()
                    if row is None:
                        c.commit()
                        break
                    request_id = row[0]
                    c.execute("UPDATE dossier_requests SET status='IN_CORSO',started_at=?,"
                              "error=NULL WHERE request_id=?", (iso(), request_id))
                    c.commit()
                try:
                    produced = producer(self, request_id, instant(now))
                    if not isinstance(produced, dict):
                        raise ValueError("Invalid dossier producer result")
                    if row[1]=="ECONOMIC":
                        private_local=produced.get("publication_state")=="PRIVATO_LOCALE_NON_AUTORIZZATO_AL_TRASFERIMENTO"
                        if (not all(produced.get(k) for k in ("economic_sha","snapshot_id","snapshot_time","source_observation_id"))
                                or not private_local and not produced.get("handoff_file")
                                or private_local and produced.get("handoff_file") is not None):
                            raise ValueError("Provenienza economica incompleta")
                        state=produced.get("economic_status","PARZIALE_LOCALE")
                        if state not in ("PRONTO_LOCALE","PARZIALE_LOCALE"):
                            raise ValueError("Stato economico non valido")
                        with self.connection() as c:
                            c.execute("UPDATE dossier_requests SET status=?,completed_at=?,"
                                      "economic_sha=?,snapshot_id=?,snapshot_time=?,source_observation_id=?,"
                                      "handoff_file=?,publication_state=?,metrics_json=? WHERE request_id=?",
                                      (state,iso(),produced["economic_sha"],produced["snapshot_id"],produced["snapshot_time"],
                                       produced["source_observation_id"],produced["handoff_file"],
                                       produced.get("publication_state","NON_PREPARATO"),
                                       encode(produced.get("metrics") or {}).decode(),request_id))
                        results.append((request_id,state))
                        continue
                    required = ("snapshot_sha","snapshot_time","snapshot_id",
                                "manifest_sha","dossier_sha","source_observation_id")
                    if any(not produced.get(k) for k in required):
                        raise ValueError("Incomplete dossier provenance")
                    with self.connection() as c:
                        state=produced.get("dossier_status","PARZIALE_LOCALE")
                        if state not in ("PRONTO_LOCALE","PARZIALE_LOCALE"):
                            raise ValueError("Invalid dossier completion state")
                        c.execute("UPDATE dossier_requests SET status=?,completed_at=?,"
                                  "snapshot_sha=?,snapshot_time=?,dossier_sha=?,handoff_file=?,"
                                  "source_run_id=?,reused_from=?,metrics_json=?,snapshot_id=?,"
                                  "manifest_sha=?,source_observation_id=?,publication_state=?,"
                                  "quality_json=? WHERE request_id=?",
                                  (state,iso(),produced["snapshot_sha"],
                                   produced["snapshot_time"],produced["dossier_sha"],
                                   produced.get("handoff_file"),produced.get("source_run_id"),
                                   produced.get("reused_from"),
                                   encode(produced.get("metrics") or {}).decode(),
                                   produced["snapshot_id"],produced["manifest_sha"],
                                   produced["source_observation_id"],
                                   produced.get("publication_state","NON_PREPARATO"),
                                   encode(produced.get("quality") or {}).decode(),request_id))
                    results.append((request_id,state))
                except Exception as exc:
                    state = ('RINVIATO_PROVIDER' if isinstance(exc,BudgetDeferred)
                             else 'RINVIATO_RETE' if isinstance(exc, (OSError,ConnectionError))
                             else 'ERRORE')
                    due=(getattr(exc,"retry_at",None) or
                         iso(instant(now)+dt.timedelta(minutes=5))) if (
                         state.startswith("RINVIATO_")) else None
                    with self.connection() as c:
                        c.execute("UPDATE dossier_requests SET status=?,"
                                  "completed_at=?,error=?,next_attempt_at=?"
                                  " WHERE request_id=?",
                                  (state,iso(),type(exc).__name__,due,request_id))
                    results.append((request_id,state))
        return results


def real_family_worker(store, name, run_id, due, *, max_calls=None, overrides=None, allow_private=False, allow_futures_private=False):
    """Execute ONE existing source producer in its own due window."""
    from scripts import kdd27_families as families
    from scripts.kdd27_telemetry import Telemetry
    if name==MONITOR_JOB:
        # Existing experimental DBs may still contain the legacy aggregate.
        return real_monitor_worker(name,run_id,due)
    paused=store.active_pauses()
    blocked={p:paused[p] for p in families.FAMILY_PROVIDERS[name] if p in paused}
    if blocked and name in ("wallet_spot","market_catalog","scanner","portfolio_4tf","spot_book","spot_trades","binance_catalog","binance_spot","futures_public","decision_review","futures_account","futures_account_history"):
        return {"payload":{"family":name,"stato":"RINVIATO_PROVIDER",
                           "provider_ripresa_utc":blocked},
                "observed_at":iso(),"state":"RINVIATO_BUDGET",
                "metrics":{"source_calls":0,"total":{"calls":0,"bytes":0,"errors":0},"provider_paused":blocked},
                "cursor":None}
    if families.SPECS[name].get("private_futures") and allow_futures_private is not True:
        return {"payload":{"family":name,"stato":"NON_ACQUISITO","motivo":"FUTURES_PRIVATE_NON_AUTORIZZATO"},
                "observed_at":iso(),"state":"NON_ACQUISITO","metrics":{"total":{"calls":0,"bytes":0,"errors":0}}}
    ceiling=families.SPECS[name]["producer_budget_calls"]
    if max_calls is not None:
        ceiling=min(ceiling,max_calls)
    if ceiling<=0 or (name=="wallet_spot" and not allow_private and
                     not (overrides and "balance_observe" in overrides)):
        return {"payload":{"family":name,"stato":"NON_ACQUISITO",
                           "motivo":"SALDO_NON_AUTORIZZATO" if name=="wallet_spot" else "BUDGET_GIORNALIERO"},
                "observed_at":iso(),"state":"RINVIATO_BUDGET",
                "metrics":{"total":{"calls":0,"bytes":0,"errors":0}}}
    meter=Telemetry(max_calls=ceiling,paused=paused)
    try:
        with meter:
            result=families.collect(store,name,overrides=dict(overrides or {},max_calls=ceiling,allow_futures_private=allow_futures_private))
    except (Exception,SystemExit) as exc:
        result={"payload":{"family":name,"stato":"NON_ACQUISITO","motivo":type(exc).__name__},
                "observed_at":iso(),"state":"NON_ACQUISITO","metrics":{}}
    finally:
        if hasattr(meter,"ended_utc"):
            store.record_throttles(meter.report().get("rate_limited",[]))
    measured=meter.report()
    measured.update(result.get("metrics") or {})
    measured['source_calls']=measured['total']['calls']
    measured['call_accounting']='URLLIB_MISURATO'
    if measured.get('budget_denied') and result.get('state')!='OSSERVATO':
        result['state']='RINVIATO_BUDGET'
    return {"payload":result["payload"],
            "observed_at":result.get("observed_at") or iso(),
            "state":result.get("state","OSSERVATO"),
            "cursor":result.get("cursor"),"metrics":measured}


def real_monitor_worker(name, run_id, due):
    """Run original market/scanner producers without the full dossier/packet."""
    if name != MONITOR_JOB:
        raise ValueError("Unexpected job")
    import decision_desk as desk
    from scripts.kdd27_telemetry import Telemetry
    with Telemetry() as meter:
        data = desk.refresh(prepare_dossier=False)
    payload = {
        "schema": "kdd27_monitor_observation_v001",
        "monitor_run_id": run_id, "scheduled_utc": iso(due),
        "snapshot": data, "wallet_sha256": desk.fotografia_portafoglio_sha256(
            desk.load("portafoglio.json", {})),
        "dossier_prodotto": False,
        "stato": "RILEVAZIONE_COMPLETA_DEL_CORE"
    }
    return {"payload": payload, "observed_at": data["rilevazione_utc"],
            "cursor": data.get("ricerca_setup", {}),
            "metrics": dict(meter.report(),
                        scope="CORE_LEGACY_SENZA_DOSSIER",
                        scanner_requests=(data.get("ricerca_setup") or {})
                          .get("richieste_ohlc_1h"))}


def real_dossier_producer(store, request_id, now):
    """Use immutable historical snapshot; never replace it on retry."""
    from scripts.kdd27_telemetry import Telemetry
    meter=Telemetry()
    try:
        with meter:
            request=store.dossier_status(request_id)
            if request and request[0].get("request_kind")=="ECONOMIC":
                outcome=_real_economic_producer(store,request_id)
            else:
                outcome=_real_dossier_producer(store,request_id,instant(now))
    finally:
        if hasattr(meter,"ended_utc"):
            store.record_throttles(meter.report().get("rate_limited",[]))
    outcome["metrics"]=meter.report()
    return outcome


def read_economic_evidence(*, digest=None, request_id=None, root=None):
    """Recover immutable evidence without creating a store or changing timestamps."""
    if (digest is None)==(request_id is None):
        raise ValueError("Specificare un'identità economica")
    if digest is not None and (not isinstance(digest,str) or not re.fullmatch(r"[a-f0-9]{64}",digest)):
        raise ValueError("Impronta economica non valida")
    if request_id is not None and (not isinstance(request_id,str) or not re.fullmatch(r"[A-Za-z0-9._-]{1,80}",request_id)):
        raise ValueError("Richiesta economica non valida")
    path=(Path(root) if root is not None else private_root())/"monitor.sqlite3"
    if not path.exists():
        return None
    if path.is_symlink() or not path.is_file():
        raise ValueError("Archivio monitor non verificabile")
    with contextlib.closing(sqlite3.connect(path.resolve().as_uri()+"?mode=ro",uri=True)) as c:
        sql=("SELECT observation_id,run_id,observed_at,sha256,payload_z,payload_bytes"
             " FROM observations WHERE family='ECONOMIC_EVIDENCE' AND state='OSSERVATO' AND ")
        rows=c.execute(sql+("sha256=?" if digest is not None else "run_id=?"),
                       (digest if digest is not None else request_id,)).fetchall()
    if not rows:return None
    if len(rows)!=1:raise ValueError("Evidenza economica ambigua")
    uid,rid,stamp,stored,compressed,size=rows[0]
    raw=zlib.decompress(compressed)
    if len(raw)!=size or sha(raw)!=stored or uid!=sha(encode([rid,"ECONOMIC_EVIDENCE",stamp,stored])):
        raise ValueError("Corruzione evidenza economica")
    value=json.loads(raw)
    if encode(value)!=raw or value.get("request_id")!=rid or value["pubblico"]["ticker_utc"]!=stamp:
        raise ValueError("Provenienza evidenza economica incoerente")
    return {"payload":value,"sha256":stored,"observation_id":uid}


def local_economic_context(store, request_id, *, now=None):
    """Existing private archive consumer, never creates a Drive copy or starts a job."""
    from scripts import kdd_drive_exchange as exchange
    from scripts import kdd_bridge_g2 as bridge
    rows=store.dossier_status(request_id)
    if len(rows)!=1 or rows[0].get("request_kind")!="ECONOMIC":return None
    row=rows[0]
    item=read_economic_evidence(request_id=request_id,root=store.root)
    if item is None:return None
    if row.get("economic_sha")!=item["sha256"]:raise ValueError("Richiesta e archivio economico discordanti")
    evidence=item["payload"];oid=evidence["snapshot_origine"]
    origin=exchange._find_origins({oid})[oid]
    return {"schema":"kdd_local_economic_context_v001","request_id":request_id,
            "publication_state":row.get("publication_state"),"evidenze_sha256":item["sha256"],
            "contesto_kdd":bridge.read_context(origin,now=instant(now),economic_evidence=evidence),
            "limite":"Consultazione locale di osservazioni archiviate; nessuna nuova acquisizione o esportazione."}


def _real_economic_producer(store, request_id, *, balance_fetch=None, kraken_client=None, clock=None, pause=None,
                            futures_fetch=None, futures_request=None, spot_fee_fetch=None):
    import dossier_trade
    from scripts import kdd_drive_exchange as exchange
    from scripts import kdd_wallet_packet_g0 as wallet
    clock=clock or instant
    req=store.dossier_status(request_id)
    if len(req)!=1 or req[0].get("request_kind")!="ECONOMIC":
        raise ValueError("Richiesta economica non registrata")
    spec=json.loads(req[0]["request_json"])
    origin_id=spec["snapshot_origine"]
    origin=exchange._find_origins({origin_id})[origin_id]
    previous=read_economic_evidence(request_id=request_id,root=store.root)
    if ("spot_fees_private" in spec or "spot_fees_export" in spec) and (
            spec.get("spot_fees_private") is not True or type(spec.get("spot_fees_export")) is not bool):
        raise ValueError("CONSENSI_COMMISSIONI_NON_ATTESTATI")
    def fees_go():return spec.get("spot_fees_private") is True
    def fees_export_go():return fees_go() and spec.get("spot_fees_export") is True
    future_requested="futures_contracts" in spec
    # Consent is bound to this immutable, explicit request; never derived from
    # a trial or inherited from a prior request. Legacy queued requests fail closed.
    if future_requested and ("futures_private" not in spec or "futures_export" not in spec):
        raise ValueError("FUTURES_CONSENSI_NON_ATTESTATI")
    def futures_go():
        return future_requested and spec.get("futures_private") is True
    def export_go():
        return futures_go() and spec.get("futures_export") is True
    if previous is None:
        paused=store.active_pauses(clock()).get("kraken")
        if paused:raise BudgetDeferred("KRAKEN_HTTP_429",retry_at=paused)
        evidence=dossier_trade.acquire_economic_evidence(
            origin_id,request_id,spec["tokens"],balance_fetch=balance_fetch,
            kraken_client=kraken_client,clock=clock,pause=pause,
            **({"spot_fees_private":True,"spot_fee_fetch":spot_fee_fetch} if fees_go() else {}))
        if exchange.bridge.instant(evidence["saldo"]["osservato_utc"])<exchange.bridge.instant(origin["packet"]["generato_utc"]):
            raise ValueError("Acquisizione precedente all'origine")
        if future_requested:
            import kraken_futures_readonly as private_futures
            import kdd_futures_flow as flow
            account=private_futures.capture(authorized=futures_go(),fetch=futures_fetch,clock=clock,authorization=futures_go)
            old=(store.latest("futures_public",observed_only=True) or {}).get("payload")
            prior=(store.latest("ECONOMIC_EVIDENCE",observed_only=True) or {}).get("payload",{}).get("futures",{})
            evidence={**evidence,"schema":wallet.FUTURES_EVIDENCE_SCHEMA,
                "futures":flow.collect_targeted(spec["futures_contracts"],account,
                    {"tipo":spec["wallet_mode"],"fonte":"ATTESTAZIONE_AUTORE"} if spec["wallet_mode"] else None,
                    previous=old,previous_books=prior.get("books"),request=futures_request,clock=clock)}
            if futures_go():
                # Freeze historical evidence only with this request's private consent;
                # no account-log or fills network acquisition is performed here.
                try:history=read_futures_accounting(clock(),root=store.root)
                except (ValueError,OSError,KeyError,TypeError,ArithmeticError,sqlite3.Error,zlib.error):
                    history=private_futures.accounting_history([],clock())
                    history.update(stato="NON_VERIFICABILE",lacune=["STORICO_ARCHIVIATO_NON_VERIFICABILE"])
                if history["stato"]!="NON_ACQUISITO":
                    import kdd_saldi
                    evidence["futures"]["storico_contabile"]=history
                    evidence["futures"]["raccordo_kdd03"]=kdd_saldi.futures_movement_context(history)
        previous=store.record_economic_evidence(request_id,evidence)
    else:
        evidence=previous["payload"]
    view=wallet.economic_evidence_at_read(evidence,clock(),origin_snapshot_id=origin_id)
    if view["stato"] not in ("RECENTE","RECENTE_NON_CALCOLABILE"):
        raise ValueError("Evidenza scaduta: nuova richiesta necessaria")
    if "commissioni_spot" in evidence and not fees_export_go():
        return {"economic_status":"PARZIALE_LOCALE","economic_sha":previous["sha256"],
                "snapshot_id":origin_id,"snapshot_time":view["ticker_utc"],
                "source_observation_id":previous["observation_id"],"handoff_file":None,
                "publication_state":"PRIVATO_LOCALE_NON_AUTORIZZATO_AL_TRASFERIMENTO"}
    if future_requested and futures_go() and not export_go():
        return {"economic_status":"PARZIALE_LOCALE","economic_sha":previous["sha256"],
                "snapshot_id":origin_id,"snapshot_time":view["ticker_utc"],
                "source_observation_id":previous["observation_id"],"handoff_file":None,
                "publication_state":"PRIVATO_LOCALE_NON_AUTORIZZATO_AL_TRASFERIMENTO"}
    name=exchange.export_economic_evidence(evidence,clock=clock,
            **({"futures_export_gate":export_go} if future_requested else {}),
            **({"spot_fees_export_gate":fees_export_go} if fees_go() else {}))
    complete=(view["stato"]=="RECENTE" and all(s in ("BOOK_PUBBLICO_OSSERVATO","VALUTA_OPERATIVA_NESSUN_BOOK")
                                               for s in view["stati_book"].values()))
    if fees_go():
        personal=view.get("commissioni_spot",{})
        complete=complete and personal.get("stato")=="RECENTE" and all(r["stato"]=="OSSERVATO" for r in personal.get("righe",{}).values())
    if future_requested:
        complete=complete and view.get("futures",{}).get("stato") in ("RECENTE","PUBBLICO_RECENTE")
    return {"economic_status":"PRONTO_LOCALE" if complete else "PARZIALE_LOCALE",
            "economic_sha":previous["sha256"],"snapshot_id":origin_id,
            "snapshot_time":view["ticker_utc"],"source_observation_id":previous["observation_id"],
            "handoff_file":name,"publication_state":"PRONTO_FOLDER_SYNC_NON_ATTESTATO"}


def _real_dossier_producer(store, request_id, now):
    # now supplied by the queue is the REQUEST instant, not a clock for
    # samples acquired later. Re-read the physical clock at every gate.
    with store.connection() as conn:
        requested_row=conn.execute(
            "SELECT requested_at FROM dossier_requests WHERE request_id=?",
            (request_id,)).fetchone()
    if requested_row is None:
        raise ValueError("RICHIESTA_NON_REGISTRATA")
    requested_at=dt.datetime.fromisoformat(requested_row[0])
    if requested_at.tzinfo is None:
        raise ValueError("OROLOGIO_RICHIESTA_NON_VERIFICABILE")
    requested_at=requested_at.astimezone(UTC)
    now=instant()
    import decision_desk as desk
    from scripts import kdd_drive_exchange as exchange
    from scripts import kdd27_freeze as frozen_archive

    frozen=frozen_archive.get(store,request_id)
    if frozen is None:
        wallet=desk.load("portafoglio.json",{})
        wallet_digest=desk.fotografia_portafoglio_sha256(wallet)
        monitor=store.latest()
        cached=store.latest("DOSSIER_FRESHNESS")
        chosen=None
        if monitor and monitor.get("state")=="OSSERVATO":
            source=(monitor.get("payload") or {}).get("snapshot")
            observed=(source or {}).get("rilevazione_utc") if isinstance(source,dict) else None
            if isinstance(source,dict) and monitor["payload"].get("wallet_sha256")==wallet_digest:
                try:
                    age=(now-dt.datetime.fromisoformat(observed)).total_seconds()
                    if 0<=age<=SNAPSHOT_MAX_AGE_SECONDS:
                        chosen=source
                except (ValueError,TypeError,OverflowError):
                    pass
        if chosen is None and cached and cached.get("state")=="OSSERVATO":
            source=cached.get("payload")
            observed=source.get("rilevazione_utc") if isinstance(source,dict) else None
            try:
                age=(now-dt.datetime.fromisoformat(observed)).total_seconds()
                # Reuse only if its source AND wallet were actually frozen together.
                with store.connection() as c:
                    proof=c.execute("SELECT 1 FROM dossier_freezes WHERE"
                         " source_sha256=? AND wallet_sha256=? LIMIT 1",
                         (sha(encode(source)),wallet_digest)).fetchone()
                if 0<=age<=SNAPSHOT_MAX_AGE_SECONDS and proof:
                    chosen=source
            except (ValueError,TypeError,OverflowError):
                pass
        if chosen is None:
            pause=store.active_pauses(now).get("kraken")
            if pause:
                raise BudgetDeferred("KRAKEN_HTTP_429",retry_at=pause)
            chosen=desk.refresh(prepare_dossier=False)
            now=instant()  # collection ended: request_at cannot validate this sample
            # Wallet may have changed during the refresh; save only the
            # post-refresh exact private image, never silently use an older one.
            wallet=desk.load("portafoglio.json",{})
            wallet_digest=desk.fotografia_portafoglio_sha256(wallet)
        if not isinstance(chosen,dict) or not chosen.get("rilevazione_utc"):
            raise ValueError("MERCATO_NON_DISPONIBILE")
        record=store.record_dossier_snapshot(request_id,chosen,chosen["rilevazione_utc"])
        frozen=frozen_archive.freeze(
            store,request_id,now=instant(),source=chosen,
            source_observation_id=record["observation_id"],wallet=wallet)

    # All subsequent operations consume THIS exact archived market and wallet,
    # even after the local JSON, roster, scanner or later family samples change.
    snapshot=frozen["source"]
    portfolio=frozen["wallet"]
    snapshot_sha=frozen["source_sha256"]
    wallet_sha=frozen["wallet_sha256"]
    instant_source=dt.datetime.fromisoformat(frozen["source_observed_at"])
    consumed_at=instant()
    age=(consumed_at-instant_source).total_seconds()
    if not -120<=age<=3600:
        # Frozen means frozen: a missed retry cannot silently become today's
        # snapshot. Make the stale request explicit, retain its immutable ID.
        raise ValueError("FOTOGRAFIA_CONGELATA_SCADUTA")

    # Consume only immutable, TTL-checked family observations selected when
    # this request was frozen. Later scheduler activity cannot change inputs.
    inputs=frozen_archive.family_inputs(store,frozen,consumed_at)
    # The manifest is an inventory, not the set of actual dependencies.
    # Catalog is a necessary input when pinned at freeze; if it expires before
    # consumption retain the original failure (no silent replacement).
    # Optional historical seeds count only if actually passed to the producer.
    required_at_freeze={row["family"] for row in frozen["manifest"]["families"]
                        if row["stato"]=="RECENTE" and row["family"]=="market_catalog"}
    futures_account_input=inputs.get("futures_account") or {}
    futures_observation=None
    if futures_account_input.get("stato")=="RECENTE":
        from scripts import kdd27_service
        kdd27_service.schema(store)
        futures_policy=kdd27_service.policy(store,consumed_at) or {}
        if futures_policy.get("futures_export_allowed") is True:
            futures_observation=futures_account_input.get("osservazione")
            if isinstance(futures_observation,dict):
                required_at_freeze.add("futures_account")
    used_families=set(required_at_freeze)
    used_roles={}
    catalog=inputs.get("market_catalog") or {}
    asset_pairs=((catalog.get("osservazione") or {}).get("pairs")
                 if catalog.get("stato")=="RECENTE" else None)
    previous_dossier=frozen_archive.previous_dossier(store,frozen)
    economic=inputs.get("fundamentals") or {}
    network=inputs.get("network_defi") or {}
    used_ids=[frozen["source_observation_id"]]
    if catalog.get("stato")=="RECENTE":
        used_ids.append(catalog["observation_id"])
        used_roles["market_catalog"]="CATALOGO_VERIFICATO"
    # Keep the archived dossier's acquisition sequence authoritative when
    # available. Periodic samples remain a fallback for missing families;
    # they are not allowed to rewind an already advanced dossier cursor.
    def newer_sample(name,family,key):
        if family.get("stato")!="RECENTE":return
        from scripts.kdd27_families import stamped
        sample=family.get("osservazione")
        old=previous_dossier.get(key)
        new_time=stamped(sample.get("acquisito_utc")) if isinstance(sample,dict) else None
        old_time=stamped(old.get("acquisito_utc")) if isinstance(old,dict) else None
        if isinstance(sample,dict) and (key not in previous_dossier or (new_time and old_time and new_time>old_time)):
            previous_dossier[key]=sample
            used_ids.append(family["observation_id"])
            used_families.add(name)
            used_roles[name]="SEME_STORICO_RIVALIDATO_DAL_PRODUTTORE"
    newer_sample("fundamentals",economic,"evidenze_economiche")
    newer_sample("network_defi",network,"evidenze_rete_defi")
    if "futures_account" in required_at_freeze:
        used_ids.append(futures_account_input["observation_id"])
        used_roles["futures_account"]="CONTO_FUTURES_PRIVATO_AUTORIZZATO"
    cached_artifact=frozen_archive.recent_artifact(store,frozen,instant(),CACHE_SECONDS)
    reused_from=None
    if cached_artifact:
        cached_status=cached_artifact["status"]
        contract=cached_status.get("periodic_inputs_used")
        pinned={r["family"]:r for r in frozen["manifest"]["families"]}
        if (not isinstance(contract,dict) or
                any(name not in ("market_catalog","fundamentals","network_defi","futures_account","portfolio_4tf","spot_book","spot_trades","futures_public","primary_events","macro_context")
                    or not isinstance(row,dict) or name not in pinned
                    or row.get("observation_id")!=pinned[name].get("observation_id")
                    or row.get("sha256")!=pinned[name].get("sha256")
                    for name,row in contract.items()) or
                not required_at_freeze.issubset(contract)
                or ("futures_account" in contract and futures_observation is None)):
            cached_artifact=None
    if cached_artifact:
        dossier=cached_artifact["dossier"]
        quality=cached_artifact["status"]
        contract=quality["periodic_inputs_used"]
        used_families=set(contract)
        used_ids=[frozen["source_observation_id"]]+[r["observation_id"] for r in contract.values()
                                                   if r.get("observation_id")]
        used_roles={name:row["role"] for name,row in contract.items()}
        with store.connection() as c:
            old=c.execute("SELECT request_id FROM dossier_requests WHERE"
                          " dossier_sha=? AND status IN"
                          " ('PRONTO_LOCALE','PARZIALE_LOCALE')"
                          " ORDER BY completed_at DESC LIMIT 1",
                          (cached_artifact["dossier_sha"],)).fetchone()
        reused_from=old[0] if old else None
        dossier_digest=cached_artifact["dossier_sha"]
    else:
        paused=store.active_pauses(instant())
        affected={p:paused[p] for p in ("kraken","coingecko","github")
                  if p in paused}
        if affected:
            raise BudgetDeferred("PROVIDER_HTTP_429",
                                 retry_at=max(affected.values()))
        options={"wallet_override":portfolio,
                 "previous_dossier_override":previous_dossier}
        if asset_pairs is not None:
            options["asset_pairs"]=asset_pairs
        if futures_observation is not None:
            options["futures_account_observation"]=futures_observation
        for family,kw in (("portfolio_4tf","periodic_frames"),("spot_book","periodic_books"),("spot_trades","periodic_spot"),("futures_public","periodic_futures"),("primary_events","periodic_primary"),("macro_context","periodic_macro")):
            item=inputs.get(family,{})
            if item.get("stato")=="RECENTE" and isinstance(item.get("osservazione"),dict):
                options[kw]=item["osservazione"]
        quality=desk.prepara_dossier_aggiornamento(snapshot,**options)
        quality=dict(quality or {})
        for family in ("portfolio_4tf","spot_book","spot_trades","futures_public","primary_events","macro_context"):
            if quality.get("riusi_periodici",{}).get(family,0)>0:
                used_roles[family]="EVIDENZE_PERIODICHE_RIVALIDATE"
                used_families.add(family)
                used_ids.append(inputs[family]["observation_id"])
        quality["observations_consumed"]=used_ids
        pinned={r["family"]:r for r in frozen["manifest"]["families"]}
        quality["periodic_inputs_used"]={name:{"observation_id":pinned[name]["observation_id"],
                 "sha256":pinned[name]["sha256"],"role":used_roles[name]}
                 for name in sorted(used_roles)}
        quality["snapshot_id"]=frozen["snapshot_id"]
        dossier=desk.load("dossier_multifonte.json",{})
        if not isinstance(dossier,dict) or not dossier.get("kraken_istantanea_utc"):
            raise ValueError("DOSSIER_NON_PRODOTTO")
        used_economics={k:dict(v,osservato_utc=pinned[k]["osservato_utc"]) for k,v in quality["periodic_inputs_used"].items()
                        if k in ("primary_events","macro_context")}
        if used_economics:
            dossier["provenienza_economica_periodica"]=used_economics
            desk.save("dossier_multifonte.json",dossier)
        try:
            history=analytic_archive_for_dossier(
                dossier,instant(dt.datetime.fromisoformat(frozen["manifest"]["produced_at"])),root=store.root)
            if history["n_spot"] or history["n_futures"]:
                dossier["storico_analitico"]=history
                desk.save("dossier_multifonte.json",dossier)
        except (ValueError,TypeError,KeyError,ArithmeticError,OSError,sqlite3.Error):
            dossier["storico_analitico"]={"schema":"kdd_storico_analitico_v001",
                "stato":"NON_VERIFICATO","limite":"Archivio storico non verificabile; nessun dato corrente sostitutivo."}
            desk.save("dossier_multifonte.json",dossier)
        dossier_digest=frozen_archive.persist_artifact(store,frozen,dossier,quality)

    expired_consumed=sorted(fam for fam in used_families
                            if inputs.get(fam,{}).get("stato")!="RECENTE")
    completeness=(quality.get("stato_fonti_mercato")
                  if isinstance(quality,dict) else "NON_VERIFICABILE")
    eligible=(quality.get("idoneita_analisi_patrimoniale")
              if isinstance(quality,dict) else "NON_IDONEA")
    state=quality.get("stato") if isinstance(quality,dict) else "NON_DISPONIBILE"
    if state=="NON_DISPONIBILE":
        raise ValueError("DOSSIER_NON_DISPONIBILE")
    if dossier.get("fotografia_portafoglio_sha256")!=wallet_sha:
        raise ValueError("DOSSIER_DIVERGE_DA_WALLET_CONGELATO")
    if dossier.get("kraken_istantanea_utc")!=frozen["source_observed_at"]:
        raise ValueError("DOSSIER_DIVERGE_DA_MERCATO_CONGELATO")

    local_handoff=None
    publication="NON_PREPARATO"
    missing=[]
    if isinstance(quality,dict):
        missing=list(quality.get("motivi_incompletezza") or [])[:30]
        missing+=list(quality.get("motivi_patrimoniali") or [])[:30]
    current_wallet=desk.load("portafoglio.json",{})
    wallet_same=desk.fotografia_portafoglio_sha256(current_wallet)==wallet_sha
    current_source=desk.load("ultima_rilevazione.json",{})
    market_same=(isinstance(current_source,dict)
                 and sha(encode(current_source))==snapshot_sha)
    current_dossier=desk.load("dossier_multifonte.json",{})
    dossier_same=(isinstance(current_dossier,dict)
                  and sha(encode(current_dossier))==dossier_digest)
    if not wallet_same:
        missing.append("FILE_WALLET_MUTATO_RISPETTO_ALLA_FOTO_CONGELATA")
    if not market_same:
        missing.append("FILE_MERCATO_MUTATO_RISPETTO_ALLA_FOTO_CONGELATA")
    if not dossier_same:
        missing.append("FILE_DOSSIER_MUTATO_RISPETTO_ALLA_FOTO_CONGELATA")
    for family in expired_consumed:
        missing.append("FONTE_SCADUTA_AL_CONSUMO:"+family)
    # A deep dossier may have taken minutes to build: check TTL AGAIN just
    # before local publication. No family sample is silently substituted.
    publication_checked_at=instant()
    publication_age=(publication_checked_at-instant_source).total_seconds()
    before_publish=frozen_archive.family_inputs(store,frozen,publication_checked_at)
    expired_before_publish=sorted(fam for fam in used_families
                                 if before_publish.get(fam,{}).get("stato")!="RECENTE")
    for family in expired_before_publish:
        label="FONTE_SCADUTA_ALLA_PUBBLICAZIONE:"+family
        if label not in missing:
            missing.append(label)
    if not 0<=publication_age<=SNAPSHOT_MAX_AGE_SECONDS:
        missing.append("FOTOGRAFIA_SCADUTA_ALLA_PUBBLICAZIONE")
    # PARTIAL material is preserved for review but an ineligible or stale
    # packet is NEVER automatically handed to GPT as if fully current.
    can_export=(eligible=="IDONEA" and wallet_same and market_same
                and dossier_same and not expired_before_publish
                and not expired_consumed
                and 0<=publication_age<=SNAPSHOT_MAX_AGE_SECONDS)
    expired_at_commit=[]
    if can_export:
        try:
            def frozen_export_gate(bundle,dossier_name,dossier_raw,index_name,index_raw):
                """Fail closed at BOTH public renames, especially index commit.

                The private original and immutable frozen archive are kept on
                rejection; FolderSync only sees a publication when the final
                index is committed after this check.
                """
                from scripts import kdd_bridge_g2 as bridge
                from scripts import kdd_drive_index as index
                verified=frozen_archive.get(store,request_id)
                if (verified is None or verified["snapshot_id"]!=frozen["snapshot_id"]
                        or verified["manifest_sha256"]!=frozen["manifest_sha256"]
                        or verified["source_sha256"]!=snapshot_sha
                        or verified["wallet_sha256"]!=wallet_sha):
                    raise bridge.BridgeError("KDD27_FOTOGRAFIA_CONGELATA_DIVERGENTE")
                packet=bundle.get("packet") if isinstance(bundle,dict) else None
                portfolio_packet=packet.get("patrimonio") if isinstance(packet,dict) else None
                if (not isinstance(portfolio_packet,dict)
                        or packet.get("rilevazione_kdd_utc")!=frozen["source_observed_at"]
                        or portfolio_packet.get("fotografia_portafoglio_sha256")!=wallet_sha):
                    raise bridge.BridgeError("KDD27_IDENTITA_PACKET_DIVERGENTE")
                expected_d,expected_i,metadata=index.publication(bundle,dossier_raw)
                if (dossier_name!=expected_d or index_name!=expected_i
                        or index_raw!=bridge.canonical(metadata)+b"\n"
                        or metadata["sha256_byte"]!=sha(dossier_raw)
                        or metadata["dimensione_byte"]!=len(dossier_raw)):
                    raise bridge.BridgeError("KDD27_BYTE_PUBLICAZIONE_DIVERGENTI")
                tick=instant()
                if "futures_account" in used_families:
                    from scripts import kdd27_service
                    if (kdd27_service.policy(store,tick) or {}).get("futures_export_allowed") is not True:
                        raise bridge.BridgeError("KDD28_EXPORT_PRIVATO_NON_AUTORIZZATO_AL_COMMIT")
                source_age=(tick-instant_source).total_seconds()
                if not 0<=source_age<=SNAPSHOT_MAX_AGE_SECONDS:
                    raise bridge.BridgeError("KDD27_FOTOGRAFIA_SCADUTA_AL_COMMIT")
                current=frozen_archive.family_inputs(store,verified,tick)
                invalid=[family for family in used_families
                         if current.get(family,{}).get("stato")!="RECENTE"]
                if invalid:
                    expired_at_commit.extend(invalid)
                    raise bridge.BridgeError("KDD27_FONTE_SCADUTA_AL_COMMIT")
                if (desk.fotografia_portafoglio_sha256(
                       desk.load("portafoglio.json",{}))!=wallet_sha
                    or sha(encode(desk.load("ultima_rilevazione.json",{})))!=snapshot_sha
                    or sha(encode(desk.load("dossier_multifonte.json",{})))!=dossier_digest):
                    raise bridge.BridgeError("KDD27_FILE_ORIGINE_MUTATI_AL_COMMIT")
                read=bridge.read_context(bundle,now=tick)
                if (read["mercato"]["stato"]!="RECENTE"
                        or read["saldo"]["stato"]!="RECENTE"):
                    raise bridge.BridgeError("KDD27_PACKET_SCADUTO_AL_COMMIT")

            # The export writer gates immediately BEFORE the dossier and
            # again BEFORE the final index rename, not after publication.
            local_handoff=exchange.prepare_export(
                require_recent=True,precommit=frozen_export_gate)
            # Check no producer replaced its current inputs during export.
            stable=(desk.fotografia_portafoglio_sha256(
                        desk.load("portafoglio.json",{}))==wallet_sha and
                    sha(encode(desk.load("ultima_rilevazione.json",{})))==snapshot_sha and
                    sha(encode(desk.load("dossier_multifonte.json",{})))==dossier_digest)
            finished_at=instant()
            end_age=(finished_at-instant_source).total_seconds()
            end_sources=frozen_archive.family_inputs(store,frozen,finished_at)
            end_expired=sorted(fam for fam in used_families
                               if end_sources.get(fam,{}).get("stato")!="RECENTE")
            expired_at_commit.extend(end_expired)
            if stable and 0<=end_age<=SNAPSHOT_MAX_AGE_SECONDS and not end_expired:
                publication="PRONTO_PER_FOLDERSYNC"
            else:
                local_handoff=None
                publication="PUBBLICAZIONE_INCERTA_CONSUMO_O_FILE_MUTATO"
                if not stable:
                    missing.append("FILE_MUTATO_DURANTE_ESPORTAZIONE")
                if not 0<=end_age<=SNAPSHOT_MAX_AGE_SECONDS:
                    missing.append("FOTOGRAFIA_SCADUTA_DURANTE_ESPORTAZIONE")
                for family in end_expired:
                    missing.append("FONTE_SCADUTA_DURANTE_ESPORTAZIONE:"+family)
        except Exception as exc:
            local_handoff=None
            publication="NON_PREPARATO_"+type(exc).__name__
            missing.append("HANDOFF_NON_PREPARATO:"+type(exc).__name__)
            missing.extend("FONTE_SCADUTA_AL_COMMIT:"+family for family in sorted(set(expired_at_commit)))
    else:
        publication="NON_PREPARATO_DATI_NON_IDONEI"
        if publication_age>SNAPSHOT_MAX_AGE_SECONDS:
            missing.append("FOTOGRAFIA_SCADUTA_AL_CONSUMO")

    availability=("PRONTO_LOCALE" if can_export and
                  publication=="PRONTO_PER_FOLDERSYNC"
                  else "PARZIALE_LOCALE")
    # Source quality is evaluated at THIS request's actual consumption
    # point; a formerly verified producer result cannot extend expired TTLs.
    valid_at_consumption=(not expired_consumed and not expired_before_publish and not expired_at_commit)
    idoneita_consumer=("NON_IDONEA_FOTOGRAFIA_SCADUTA"
                       if not 0<=publication_age<=SNAPSHOT_MAX_AGE_SECONDS
                       else eligible if valid_at_consumption
                       else "NON_IDONEA_FONTE_SCADUTA")
    completezza_consumer=(completeness if valid_at_consumption
                          else "PARZIALE_FONTE_SCADUTA")
    return {"snapshot_sha":snapshot_sha,
            "snapshot_time":frozen["source_observed_at"],
            "snapshot_id":frozen["snapshot_id"],
            "manifest_sha":frozen["manifest_sha256"],
            "source_observation_id":frozen["source_observation_id"],
            "source_run_id":frozen["source_observation_id"],
            "dossier_sha":dossier_digest,
            "handoff_file":str(local_handoff) if local_handoff else None,
            "publication_state":publication,
            "dossier_status":availability,
            "quality":{"stato_fonti":completezza_consumer,
                       "idoneita":idoneita_consumer,
                       "stato_produttore":state,
                       "lacune":missing,
                       "immagine_congelata_utc":frozen["frozen_at"],
                       "manifest_origin":frozen["manifest_sha256"],
                       "reused_artifact_from":reused_from,
                       "observations_consumed":used_ids,
                       "periodic_inputs_used":quality.get("periodic_inputs_used",{}),
                       "periodic_inputs_required":sorted(required_at_freeze),
                       "archive_only_families":sorted(r["family"] for r in frozen["manifest"]["families"]
                           if r.get("observation_id") and r["family"] not in used_families),
                       "periodic_inventory_at_consumption":{r["family"]:{"stato":inputs.get(r["family"],{}).get("stato"),
                           "observation_id":r.get("observation_id"),"osservato_utc":r.get("osservato_utc")}
                           for r in frozen["manifest"]["families"]},
                       "richiesto_utc":iso(requested_at),
                       "consumato_utc":iso(consumed_at),
                       "controllato_pubblicazione_utc":iso(publication_checked_at),
                       "pubblicazione_conclusa_utc":iso(instant())},
            "reused_from":reused_from}


def main(argv=None):
    parser = argparse.ArgumentParser(description="KDD-27 G2 experimental, no automatic Android registration")
    parser.add_argument("command", choices=("status","run-due","dossiers"))
    args = parser.parse_args(argv)
    store = Store()
    if args.command=="status":
        print(json.dumps(store.status(),ensure_ascii=False))
    elif args.command=="run-due":
        print(json.dumps(store.run_due(lambda n,i,d: real_family_worker(store,n,i,d)),ensure_ascii=False))
    else:
        print(json.dumps(store.process_queue(real_dossier_producer),ensure_ascii=False))


if __name__ == "__main__":
    main()
