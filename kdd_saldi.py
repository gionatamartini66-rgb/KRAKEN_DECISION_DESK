"""Bridge: successful Kraken read-only BalanceEx -> KDD current holdings.
Never modifies the independent immutable T0 baseline.
"""
from decimal import Decimal, InvalidOperation
from pathlib import Path
import json
import kraken_readonly as k

DIR = Path(__file__).resolve().parent

def positive_decimal(value):
    v = Decimal(str(value))
    if not v.is_finite() or v < 0:
        raise ValueError("Valore saldo non valido")
    return v

def apply(snapshot, path=None):
    path = Path(path) if path else DIR / "portafoglio.json"
    original = json.loads(path.read_text(encoding="utf-8"))
    projected = project_snapshot(snapshot, original)
    k.save_private(path, projected)
    return {"positions": len(projected["posizioni"]),
            "source": projected["data_ora_saldo_privato_utc"],
            "spot_USDC": projected["liquidita_spot_api"]["USDC"]["disponibile"],
            "spot_EUR": projected["liquidita_spot_api"]["EUR"]["disponibile"]}


def project_snapshot(snapshot, original):
    """Same balance reconciliation, pure; periodic observations never rewrite wallet/T0."""
    import copy
    original=copy.deepcopy(original)
    if snapshot.get("source") != "Kraken Spot REST /0/private/BalanceEx (read-only)":
        raise ValueError("Fonte non riconosciuta")
    acquired = snapshot.get("acquired_utc")
    segments = snapshot.get("account_segments")
    if not acquired or not isinstance(segments, list):
        raise ValueError("Saldo non completo")
    if not original.get("t0_id") or not original.get("t0_sha256"):
        raise ValueError("T0 assente: blocco sostituzione")
    earlier = {x["token"]: x for x in original.get("posizioni", [])}
    positions = []
    seen = set()
    liquidity = {}
    all_balances = {}
    for item in segments:
        if not isinstance(item, dict):
            raise ValueError("Segmento saldo non valido")
        token = item["token"].upper()
        segment = item["account_segment"]
        qty = positive_decimal(item["balance"])
        available = positive_decimal(item["available_balance"])
        if available > qty:
            raise ValueError("Disponibile maggiore del saldo: interrompo")
        all_balances.setdefault(token, []).append({
            "segment": segment, "saldo": str(qty), "disponibile": str(available)})
        if segment != "spot":
            continue
        if token in seen:
            raise ValueError("Token spot duplicato")
        seen.add(token)
        if token in ("EUR", "USDC", "USD", "EURC"):
            liquidity[token] = {"saldo": str(qty), "disponibile": str(available)}
            continue
        if qty == 0:
            continue
        positions.append({"token": token, "quantita": str(qty),
                          "costo_medio_eur": earlier.get(token, {}).get("costo_medio_eur"),
                          "disponibile_spot": str(available)})
    if not positions and not liquidity:
        raise ValueError("Nessun asset valido: non sostituisco il portafoglio")
    # Every successful BalanceEx snapshot can show a zero explicitly or omit
    # an asset entirely. Neither is a failed acquisition; errors above do not
    # write anything. Preserve earlier observations without rewriting T0.
    previous_active = set(earlier)
    current_active = {x["token"] for x in positions}
    historic = set(original.get("token_visti_in_precedenza", []))
    historic |= previous_active
    zeros = sorted(token for token, parts in all_balances.items()
                   if token not in ("EUR", "USD", "USDC", "EURC")
                   and any(x["segment"] == "spot" and Decimal(x["saldo"]) == 0
                           for x in parts))
    entering = sorted(current_active - previous_active)
    events = list(original.get("storico_transizioni_posizioni", []))
    if not all(isinstance(x, dict) for x in events):
        raise ValueError("Storico delle transizioni non verificabile")
    for token in entering:
        events.append({"acquisito_utc": acquired, "token": token,
                       "evento": "RIENTRO" if token in historic else "INGRESSO"})
    for token in sorted(previous_active - current_active):
        events.append({"acquisito_utc": acquired, "token": token,
                       "evento": "USCITA",
                       "evidenza": ("ZERO_ESPLICITO_BALANCEEX" if token in zeros
                                    else "ASSENTE_DALLA_FOTOGRAFIA_BALANCEEX")})
    original["token_visti_in_precedenza"] = sorted(historic | current_active)
    original["storico_transizioni_posizioni"] = events
    original["riconciliazione_posizioni"] = {
        "acquisito_utc": acquired, "stato": "ACQUISIZIONE_COMPLETA",
        "attive": sorted(current_active),
        "zero_esplicito": zeros,
        "assenti_rispetto_alla_precedente": sorted(
            token for token in previous_active-current_active if token not in zeros),
        "entrate": sorted(token for token in entering if token not in historic),
        "rientrate": sorted(token for token in entering if token in historic),
        "uscite": sorted(previous_active-current_active),
        "limite": "Assenza dalla nuova lettura non equivale a saldo zero. Errori di lettura non aggiornano il wallet."
    }
    # Copy the T0 ID and digest unchanged; the T0 file itself is never opened for writing.
    original["posizioni"] = sorted(positions, key=lambda x: x["token"])
    original["fonte_quantita"] = "Kraken BalanceEx API privata SOLA LETTURA, " + acquired
    original["data_ora_saldo_privato_utc"] = acquired
    original["liquidita_spot_api"] = {
        token: liquidity.get(token, {"saldo":"0", "disponibile":"0"})
        for token in ("EUR", "USDC", "USD", "EURC")}
    original["segmenti_non_spot"] = {
        token: [x for x in values if x["segment"] != "spot"]
        for token, values in all_balances.items()
        if any(x["segment"] != "spot" for x in values)}
    original["nota_saldi_api"] = (
        "Quantità disponibili aggiornate da BalanceEx, non prezzo di carico. "
        "Assenza di EUR/USDC nel risultato spot significa nessun saldo positivo nel risultato; "
        "conti derivati e altre posizioni non sono inclusi. T0 conservato in storico_portafoglio.")
    try:
        original["fotografie_movimenti_balanceex"] = capture_movement_photo(original,snapshot)
    except (ValueError,TypeError,KeyError,ArithmeticError):
        # A movement anchor must never invalidate an otherwise valid balance.
        original["stato_fotografie_movimenti"]="ANCORAGGIO_NON_VERIFICABILE"
    else:
        original["stato_fotografie_movimenti"]="ANCORAGGIO_OSSERVATO"
    return original

# KDD-03: use the actual Kraken ledger, not a reconstruction of trades from
# balance differences. No new private API endpoint or permission.
LEDGER_FILE = "movimenti_ledger.json"
LEDGER_SCHEMA = "kdd-kraken-ledger-import-v001"
LEDGER_LIMIT = 30000
PHOTO_LIMIT = 32


def _utc(value, *, csv_time=False):
    import datetime as dt
    if not isinstance(value,str):
        raise ValueError("Orario assente")
    when=dt.datetime.fromisoformat(value.replace("Z","+00:00"))
    if when.tzinfo is None:
        if not csv_time:
            raise ValueError("Orario senza timezone")
        # Kraken ledger exports display UTC, not local phone time.
        when=when.replace(tzinfo=dt.timezone.utc)
    return when.astimezone(dt.timezone.utc)


def _decimal(value, *, signed=False):
    v=Decimal(str(value))
    if (not v.is_finite() or (not signed and v<0) or
            abs(v)>Decimal("1e30") or v.as_tuple().exponent < -30):
        raise ValueError("Quantita ledger fuori scala")
    return v


def _asset(raw):
    import re
    if not isinstance(raw,str) or not re.fullmatch(r"[A-Z0-9][A-Z0-9._-]{0,39}",raw):
        raise ValueError("Asset ledger non valido")
    token,segment=k.normalize(raw)
    return token+segment


def _balance_photo(snapshot):
    t=_utc(snapshot["acquired_utc"])
    amounts={}
    for item in snapshot["account_segments"]:
        token=item["token"]
        segment=item["account_segment"]
        if segment not in ("spot",*k.SUFFIXES):
            raise ValueError("Segmento non riconosciuto")
        asset=_asset(token+("" if segment=="spot" else segment))
        if asset in amounts:
            raise ValueError("Asset/segmento duplicato")
        amounts[asset]=str(_decimal(item["balance"]))
    return {"utc":t.isoformat(timespec="microseconds"),"saldi":amounts}


def capture_movement_photo(original,snapshot):
    """Bounded comparison anchors; the immutable T0 is not an acquisition."""
    new=_balance_photo(snapshot)
    history=original.get("fotografie_movimenti_balanceex",[])
    if not isinstance(history,list):raise ValueError("Fotografie movimenti non valide")
    if history:
        prev=history[-1]
        if _utc(prev["utc"])>_utc(new["utc"]):raise ValueError("Fotografia saldo retrodatata")
        if prev["utc"]==new["utc"]:
            if prev!=new:raise ValueError("Due saldi diversi con lo stesso orario")
            return history
    return (history+[new]) if len(history)<PHOTO_LIMIT else [history[0],*history[-(PHOTO_LIMIT-2):],new]


def ledger_entry(row):
    import re
    if not isinstance(row,dict):raise ValueError("Riga ledger non valida")
    out={}
    for field in ("txid","refid"):
        v=row[field]
        if not isinstance(v,str) or not re.fullmatch(r"[A-Za-z0-9_-]{1,96}",v):
            raise ValueError("Identificativo ledger non valido")
        out[field]=v
    for field in ("type","subtype"):
        v=row.get(field,"")
        if not isinstance(v,str) or not re.fullmatch(r"[a-zA-Z0-9_-]{0,64}",v):
            raise ValueError("Tipo ledger non valido")
        out[field]=v.lower()
    if not out["type"]:raise ValueError("Tipo ledger assente")
    out.update(asset=_asset(row["asset"]),time=_utc(row["time"],csv_time=True).isoformat(timespec="microseconds"),
               amount=str(_decimal(row["amount"],signed=True)),fee=str(_decimal(row["fee"])),
               balance=str(_decimal(row["balance"],signed=True)))
    return out


def _read_ledger(path):
    if not path.exists():return {"schema":LEDGER_SCHEMA,"righe":[],"finestre":[]}
    if path.is_symlink() or not path.is_file() or path.stat().st_size>20_000_000:
        raise ValueError("Archivio ledger non regolare o fuori misura")
    raw=json.loads(path.read_text(encoding="utf-8"))
    if (raw.get("schema")!=LEDGER_SCHEMA or not isinstance(raw.get("righe"),list)
            or len(raw["righe"])>LEDGER_LIMIT or not isinstance(raw.get("finestre"),list)):
        raise ValueError("Archivio ledger non valido")
    return raw


def import_ledger(csv_path, start, end, *, root=DIR):
    """Explicit local Kraken CSV export; no automatic query, network or order.
    Declared export window is not an independently authenticated completeness proof.
    Re-imports are idempotent; conflicting IDs abort without rewriting anything.
    """
    import csv
    import io
    import datetime as dt
    import hashlib
    source=Path(csv_path)
    path=Path(root)/LEDGER_FILE
    if source.is_symlink() or not source.is_file() or not 0<source.stat().st_size<=15_000_000:
        raise ValueError("CSV non regolare o fuori misura")
    begin,finish=_utc(start),_utc(end)
    if not begin<finish<=dt.datetime.now(dt.timezone.utc):raise ValueError("Finestra export non valida")
    csv_bytes=source.read_bytes()
    if not 0<len(csv_bytes)<=15_000_000:raise ValueError("CSV fuori misura")
    with io.StringIO(csv_bytes.decode("utf-8-sig"),newline="") as stream:
        reader=csv.DictReader(stream)
        required={"txid","refid","time","type","asset","amount","fee","balance"}
        if not required.issubset(reader.fieldnames or []):raise ValueError("CSV ledger Kraken atteso")
        count=0;incoming=[]
        for row in reader:
            count+=1
            if count>LEDGER_LIMIT:raise ValueError("Export supera il limite")
            item=ledger_entry(row)
            if not begin<=_utc(item["time"])<=finish:raise ValueError("Movimento fuori finestra dichiarata")
            incoming.append(item)
    window={"inizio_utc":begin.isoformat(timespec="microseconds"),
            "fine_utc":finish.isoformat(timespec="microseconds"),
            "sha256_csv":hashlib.sha256(csv_bytes).hexdigest(),
            "n_righe_csv":count,"fonte":"EXPORT_LEDGER_KRAKEN_CSV_DICHIARATO"}
    return _commit_ledger(path,incoming,window)


def _commit_ledger(path,incoming,window):
    raw=_read_ledger(path);entries={}
    for item in raw["righe"]:
        value=ledger_entry(item)
        if value["txid"] in entries:raise ValueError("Archivio con duplicati")
        entries[value["txid"]]=value
    for item in incoming:
        key=item["txid"]
        if key in entries and entries[key]!=item:raise ValueError("ID ledger contrastante")
        entries[key]=item
    if len(entries)>LEDGER_LIMIT:raise ValueError("Archivio pieno: conservato senza cancellazioni")
    windows=list(raw["finestre"])
    if window not in windows:windows.append(window)
    if len(windows)>512:raise ValueError("Troppe finestre; archivio conservato")
    k.save_private(path,{"schema":LEDGER_SCHEMA,"righe":sorted(entries.values(),key=lambda x:(x["time"],x["txid"])),
                         "finestre":windows})
    return {"n_righe_archivio":len(entries),"n_righe_csv":window.get("n_righe_csv"),"n_righe_acquisite":len(incoming),"nessun_ordine":True}


def acquire_ledger(start,end,*,root=DIR,authorized=False,fetch=None):
    """No network without explicit authorization. Atomic on complete pagination.

    Kraken /0/private/Ledgers: start exclusive, end inclusive, 50/page.
    Provider count consistency is not proof of all economic flows.
    """
    import datetime as dt
    import time
    if authorized is not True:raise PermissionError("Lettura privata ledger non autorizzata")
    begin,finish=_utc(start),_utc(end)
    if (begin.microsecond or finish.microsecond or not begin<finish<=dt.datetime.now(dt.timezone.utc)):
        raise ValueError("Finestra ledger UTC a secondi interi richiesta")
    if fetch is None:
        if not k.AUTH.is_file() or k.AUTH.stat().st_mode & 0o077:
            raise PermissionError("Chiavi di lettura non disponibili")
        creds=json.loads(k.AUTH.read_text(encoding="utf-8"))
        fetch=lambda lo,hi,ofs:k.query_ledger_page(creds,lo,hi,ofs)
        pause=time.sleep
    else:pause=lambda _:None
    lo,hi=int(begin.timestamp()),int(finish.timestamp())
    incoming=[];ids=set();count=None;calls=0
    for offset in range(0,500,50):
        response=fetch(lo,hi,offset);calls+=1
        n=response.get("count");rows=response.get("ledger")
        if (type(n) is not int or not 0<=n<=500 or (count is not None and n!=count)
                or not isinstance(rows,dict) or len(rows)!=min(50,n-offset)):
            raise ValueError("Paginazione ledger incompleta o fuori budget; archivio invariato")
        count=n
        for txid,row in rows.items():
            if txid in ids or not isinstance(row,dict):raise ValueError("Ledger ID duplicato")
            ids.add(txid)
            if row.get("aclass")!="currency":raise ValueError("Classe ledger non verificata")
            ts=_decimal(row["time"])
            if not Decimal(lo)<ts<=Decimal(hi):raise ValueError("Ledger fuori intervallo")
            # The API carries fractional Unix seconds.
            whole=int(ts);micro=int((ts-whole)*1000000)
            iso=(dt.datetime.fromtimestamp(whole,dt.timezone.utc)+dt.timedelta(microseconds=micro)).isoformat(timespec="microseconds")
            incoming.append(ledger_entry(dict(row,txid=txid,time=iso)))
        if len(incoming)==count:break
        pause(1)
    if count is None or len(incoming)!=count:raise ValueError("Ledger incompleto")
    window={"inizio_utc":begin.isoformat(timespec="microseconds"),"fine_utc":finish.isoformat(timespec="microseconds"),
            "fonte":"KRAKEN_PRIVATE_LEDGERS_SOLALETTURA","n_righe_api":count,"pagine":calls}
    return _commit_ledger(Path(root)/LEDGER_FILE,incoming,window)


def movement_summary(portfolio,root,*,now):
    """Local balance/ledger reconciliation. Never expose txid/refid or raw CSV to GPT."""
    import datetime as dt
    from collections import defaultdict
    blank={"stato":"NON_ACQUISITO","intervallo":None,"righe":[],
           "pnl_fiscale":None,"costo_storico":None,
           "limite":"Movimenti Spot per asset, esclusi altri segmenti; non prezzo storico o P/L fiscale; depositi/prelievi possono includere trasferimenti interni."}
    photos=portfolio.get("fotografie_movimenti_balanceex",[])
    if not isinstance(photos,list) or len(photos)<2:return dict(blank,stato="FOTOGRAFIE_INSUFFICIENTI")
    if portfolio.get("stato_fotografie_movimenti")=="ANCORAGGIO_NON_VERIFICABILE":return dict(blank,stato="REGISTRO_NON_VERIFICABILE")
    try:
        if not str(portfolio.get("fonte_quantita") or "").startswith("Kraken BalanceEx API privata SOLA LETTURA, "):
            raise ValueError("Fonte fotografie non verificata")
        ledger=_read_ledger(Path(root)/LEDGER_FILE)
        windows=ledger["finestre"]
        if not windows:return blank
        end=photos[-1];endtime=_utc(end["utc"])
        if endtime!=_utc(portfolio["data_ora_saldo_privato_utc"]) or endtime>now:raise ValueError("Fotografia non associabile")
        # Choose the longest observed interval ending at current balance for
        # which a single declared export window covers both observations.
        start=None;selected=None
        for photo in photos[:-1]:
            st=_utc(photo["utc"])
            compatible=[w for w in windows if w.get("fonte") in ("EXPORT_LEDGER_KRAKEN_CSV_DICHIARATO","KRAKEN_PRIVATE_LEDGERS_SOLALETTURA")
                        and _utc(w["inizio_utc"])<st and endtime+dt.timedelta(seconds=1)<=_utc(w["fine_utc"])]
            if st<endtime and compatible:
                start=photo;selected=next((w for w in compatible if w["fonte"]=="KRAKEN_PRIVATE_LEDGERS_SOLALETTURA"),compatible[0]);break
        if start is None:return dict(blank,stato="NESSUNA_FINESTRA_LEDGER_COMPATIBILE")
        begin=_utc(start["utc"]); movements=defaultdict(list); boundary=set()
        seen=set()
        for raw in ledger["righe"]:
            entry=ledger_entry(raw)
            if entry["txid"] in seen:raise ValueError("ID ledger duplicato")
            seen.add(entry["txid"]);t=_utc(entry["time"])
            if abs((t-begin).total_seconds())<1 or abs((t-endtime).total_seconds())<1:
                boundary.add(entry["asset"])
            if begin<t<endtime:movements[entry["asset"]].append(entry)
        result=[]
        for token in sorted(set(start["saldi"])|set(end["saldi"])|set(movements)|boundary):
            if token.endswith(k.SUFFIXES):continue # only Spot in the GPT packet
            before=_decimal(start["saldi"][token]) if token in start["saldi"] else None
            after=_decimal(end["saldi"][token]) if token in end["saldi"] else None
            rows=movements[token];by=defaultdict(lambda:[Decimal(0),Decimal(0),0])
            for x in rows:
                bucket=by[x["type"]];bucket[0]+=_decimal(x["amount"],signed=True)
                bucket[1]+=_decimal(x["fee"]);bucket[2]+=1
            delta=sum((a-f for a,f,_ in by.values()),Decimal(0))
            error=after-before-delta if before is not None and after is not None else None
            status=("CONFINE_TEMPORALE_AMBIGUO" if token in boundary else
                    "SALDO_ESTREMO_NON_OSSERVATO" if error is None else
                    "DELTA_COINCIDENTE" if error==0 else "SCOSTAMENTO")
            # For equal timestamps there is no proven ledger ordering.
            chain="NON_VERIFICABILE"
            if before is not None and rows and len({x["time"] for x in rows})==len(rows):
                running=before;ok=True
                for x in sorted(rows,key=lambda x:x["time"]):
                    running+=_decimal(x["amount"],signed=True)-_decimal(x["fee"])
                    if running!=_decimal(x["balance"],signed=True):ok=False
                chain="CONTINUA" if ok else "DISCONTINUA"
                if not ok and status=="DELTA_COINCIDENTE":status="SALDI_LEDGER_DISCONTINUI"
            result.append({"asset_segmento":token,"saldo_inizio":str(before) if before is not None else None,
                           "saldo_fine":str(after) if after is not None else None,
                           "per_tipo":{kind:{"importo":str(a),"fee":str(f),"n":n} for kind,(a,f,n) in sorted(by.items())},
                           "delta_ledger":str(delta),"scostamento":str(error) if error is not None else None,
                           "catena_saldi_ledger":chain,"stato":status})
        return dict(blank,stato="RICONCILIAZIONE_ARITMETICA_PARZIALE" if not result or any(r["stato"]!="DELTA_COINCIDENTE" for r in result)
                    else "DELTA_COINCIDENTI_CONTEGGIO_API_RICONCILIATO" if selected["fonte"]=="KRAKEN_PRIVATE_LEDGERS_SOLALETTURA" else "DELTA_COINCIDENTI_COMPLETEZZA_EXPORT_NON_ATTESTATA",
                    intervallo={"inizio_utc":start["utc"],"fine_utc":end["utc"],
                                "copertura":"FINESTRA_API_CONTEGGIO_PAGINATO" if selected["fonte"]=="KRAKEN_PRIVATE_LEDGERS_SOLALETTURA" else "FINESTRA_CSV_DICHIARATA_NON_ATTESTAZIONE_API"},
                    righe=result)
    except (ValueError,TypeError,KeyError,OSError,ArithmeticError,AttributeError):
        return dict(blank,stato="REGISTRO_NON_VERIFICABILE")


def futures_movement_context(history, *, root=DIR):
    """KDD-03 raccordo: classify documented internal movements, reconcile
    exact cross-ledger references only. No raw Spot identifiers leave KDD."""
    from kraken_futures_readonly import private_id, moment, number
    from kdd_futures_economics import alias
    result={"stato":"CAMPIONE_FUTURES_NON_SOMMARE_AL_SALDO","trasferimenti_interni":[],"spot_futures_abbinati":0,
            "non_abbinati":0,"limite":"Trasferimenti tra segmenti non sono rendimenti o nuovi apporti; saldi e delta restano distinti."}
    try:
        ledger=_read_ledger(Path(root)/LEDGER_FILE)
        spot=[ledger_entry(x) for x in ledger["righe"]]
        seen=set()
        for e in history["eventi"]:
            if e["tipo_riga"]!="SALDO" or e["tipo"] not in ("transfer","cross-exchange transfer"):continue
            delta=number(e["delta"]);ref=e["booking_sha256"]
            fee=e["componenti"]["fee"]
            principal=delta+number(fee) if fee is not None else None
            if e["tipo"]=="transfer":
                matches=[x for x in history["eventi"] if x["id"]!=e["id"] and ref and x["booking_sha256"]==ref
                         and x["tipo"]=="transfer" and x["tipo_riga"]=="SALDO" and x["asset"]==e["asset"]
                         and x["conto_sha256"]!=e["conto_sha256"] and number(x["delta"])==-delta]
                matched=len(matches)==1
                if matched:
                    pair=tuple(sorted((e["id"],matches[0]["id"])))
                    if pair in seen:continue
                    seen.add(pair)
                state="INTERNO_FUTURES_RICONCILIATO" if matched else "INTERNO_FUTURES_CONTROPARTITA_NON_ATTESTATA"
            else:
                subtype="spottofutures" if delta>0 else "spotfromfutures"
                matches=[x for x in spot if ref and private_id(x["refid"])==ref and x["subtype"]==subtype
                         and alias(x["asset"])==alias(e["asset"]) and principal is not None
                         and number(x["amount"])==-principal and abs((moment(x["time"])-moment(e["utc"])).total_seconds())<=300]
                matched=len(matches)==1
                state="INTERNO_SPOT_FUTURES_RICONCILIATO" if matched else "INTERNO_SPOT_FUTURES_CONTROPARTITA_NON_ATTESTATA"
                if matched:result["spot_futures_abbinati"]+=1
            if not matched:result["non_abbinati"]+=1
            result["trasferimenti_interni"].append({"asset":e["asset"],"utc":e["utc"],"delta_futures":e["delta"],
                "stato":state,"impatto_capitale_esterno":"ESCLUSO_MOVIMENTO_INTERNO"})
        return result
    except (ValueError,TypeError,KeyError,OSError,ArithmeticError):
        return {**result,"stato":"RACCORDO_KDD03_NON_VERIFICABILE"}


if __name__=="__main__":
    import argparse
    parser=argparse.ArgumentParser(description="Registro locale movimenti Kraken, sola lettura CSV")
    sub=parser.add_subparsers(dest="command",required=True)
    imp=sub.add_parser("import-ledger")
    imp.add_argument("csv",type=Path)
    imp.add_argument("--inizio",required=True,help="Inizio export dichiarato, ISO 8601 UTC")
    imp.add_argument("--fine",required=True,help="Fine export dichiarata, ISO 8601 UTC")
    api=sub.add_parser("acquire-ledger")
    api.add_argument("--inizio",required=True)
    api.add_argument("--fine",required=True)
    api.add_argument("--autorizzo-lettura-ledger",action="store_true")
    args=parser.parse_args()
    result=(import_ledger(args.csv,args.inizio,args.fine) if args.command=="import-ledger"
            else acquire_ledger(args.inizio,args.fine,authorized=args.autorizzo_lettura_ledger))
    print("Import locale completato; righe archiviate:",result["n_righe_archivio"],"| nessun ordine")
