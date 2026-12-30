"""KDD-16: bounded public Kraken Futures PF_XBTUSD observations.

The public tape is not a heatmap, historical market profile or whale ledger.
Read-time checks recompute summaries from bounded normalized executions.
"""
from __future__ import annotations

import datetime as dt
from decimal import Decimal, InvalidOperation
import json
import re

BASE = "https://futures.kraken.com/derivatives/api/v3/"
SYMBOL = "PF_XBTUSD"
TYPES = frozenset(("fill", "liquidation", "assignment", "termination", "block"))
UTC = dt.timezone.utc
COVERAGE = "Solo perpetual BTC Kraken Futures, NON cross-exchange"
FUNDING_UNIT = "Valore grezzo API Kraken; periodo/scaling percentuale non attestati"
# Engineering quarantine, NOT an official Kraken contractual maximum:
# the published ticker example is around 1e-7 in raw API units; |x| > 1
# is orders of magnitude beyond it. Reject rather than re-scale/round.
MAX_ABS_FUNDING_RAW = Decimal("1")
MAX_TRADE_ID = 2147483647  # Kraken /history trade_id: integer<int32>
FUNDING_LIMIT = (
    "Stima funding non equivale a pagamento realizzato o costo netto; "
    "valori grezzi oltre +/-1 in quarantena (soglia ingegneristica, "
    "NON massimo contrattuale Kraken)")
TRADES_UNIT = "size contratto da attestare; prezzi USD, non volumi in USD"
TRADES_LIMIT = (
    "Ultime <=100 esecuzioni in finestra variabile, fino a 7 giorni/riavvio motore; "
    "zero liquidazioni nel campione non equivale a zero sul mercato; "
    "trade grande non identifica whale; bins NON sono heatmap")
HEATMAP = {"stato": "NON_DISPONIBILE",
           "motivo": "Nessuna posizione di liquidazione futura inferibile dal trade tape"}


def _date(value):
    if not isinstance(value, str):
        raise ValueError("timestamp missing")
    instant = dt.datetime.fromisoformat(value.replace("Z", "+00:00"))
    if instant.tzinfo is None:
        raise ValueError("timestamp without timezone")
    return instant.astimezone(UTC)


def _number(value, *, positive=False, signed=False):
    if type(value) not in (int, float, str):
        raise ValueError("invalid numeric type")
    try:
        result = Decimal(str(value))
    except (InvalidOperation, ValueError):
        raise ValueError("invalid numeric value") from None
    if not result.is_finite() or (not signed and (result <= 0 if positive else result < 0)):
        raise ValueError("nonfinite, negative or zero value")
    return result


class FundingAnomaly(ValueError):
    """Finite but implausibly large raw funding, distinct from missing data."""


def _funding_value(value):
    number = _number(value, signed=True)
    if abs(number) > MAX_ABS_FUNDING_RAW:
        raise FundingAnomaly("funding raw exceeds engineering quarantine threshold")
    return number


def _read(endpoint, request):
    payload = json.loads(request(BASE + endpoint, timeout=13).decode("utf-8"))
    if not isinstance(payload, dict) or payload.get("result") != "success" or payload.get("errors"):
        raise ValueError("Kraken Futures public source rejected")
    return payload


def _stamp(value):
    return value.isoformat(timespec="seconds")


def _fresh(source_time, now, minutes=15):
    delta = (now - source_time).total_seconds()
    return 0 <= delta <= minutes * 60


def _moment(now):
    value = dt.datetime.fromtimestamp(now, UTC) if type(now) in (int, float) else now
    if not isinstance(value, dt.datetime) or value.tzinfo is None or value.utcoffset() is None:
        raise ValueError("now must be timezone-aware")
    return value.astimezone(UTC)


def _server_time(data, now):
    observed = _date(data.get("serverTime"))
    if observed > now:
        raise ValueError("future serverTime")
    return observed


def _funding(data, now):
    observed = _server_time(data, now)
    tickers = data.get("tickers")
    if not isinstance(tickers, list):
        raise ValueError("ticker array absent")
    selected = [t for t in tickers if isinstance(t, dict) and t.get("symbol") == SYMBOL]
    if len(selected) != 1:
        raise ValueError("perpetual BTC ticker missing or duplicated")
    ticker = selected[0]
    if ticker.get("suspended") is not False:
        raise ValueError("suspended or unverified perpetual")
    last = _date(ticker["lastTime"])
    if last > observed or last > now:
        raise ValueError("future/incoherent lastTime")
    current = _funding_value(ticker["fundingRate"])
    predicted = _funding_value(ticker["fundingRatePrediction"])
    if not _fresh(observed, now):
        return {"stato": "SCADUTO", "osservato_utc": _stamp(observed),
                "limite": "Funding storico: numeri soppressi"}
    return {
        "stato": "OSSERVATO",
        "osservato_utc": _stamp(observed),
        "ultimo_trade_utc": _stamp(last),
        "funding_rate_grezzo": str(current),
        "funding_rate_previsione_grezza": str(predicted),
        "unita": FUNDING_UNIT, "limite": FUNDING_LIMIT
    }


def _normalize_trades(trades, observed, now):
    """Bounded public evidence; stable trade_id/uid, not timestamp/price dedupe."""
    if not isinstance(trades, list) or not 0 < len(trades) <= 100:
        raise ValueError("invalid public history sample")
    result, ids, uids = [], {}, {}
    for row in trades:
        if not isinstance(row, dict) or row.get("type") not in TYPES:
            raise ValueError("unverifiable trade type")
        timestamp = _date(row.get("time"))
        if timestamp > observed or timestamp > now:
            raise ValueError("future trade timestamp")
        trade_id = row.get("trade_id")
        uid = row.get("uid")
        if trade_id is not None and (type(trade_id) is not int or not 1 <= trade_id <= MAX_TRADE_ID):
            raise ValueError("invalid trade_id")
        if uid is not None and (not isinstance(uid, str) or not 1 <= len(uid) <= 128):
            raise ValueError("invalid uid")
        if trade_id is None and uid is None:
            raise ValueError("public trade lacks a stable identifier")
        price = _number(row.get("price"), positive=True)
        size = _number(row.get("size"), positive=True)
        normalized = {"trade_id": trade_id, "uid": uid, "time": timestamp.isoformat(),
                      "price": str(price), "size": str(size), "type": row["type"]}
        # A repeated identity may repeat the same observation, but conflicting
        # IDs or changed economic data cannot be safely counted.
        prior_id = ids.get(trade_id) if trade_id is not None else None
        prior_uid = uids.get(uid) if uid is not None else None
        if (prior_id is not None and prior_id != normalized
                or prior_uid is not None and prior_uid != normalized):
            raise ValueError("conflicting trade identifiers or contents")
        if prior_id is not None or prior_uid is not None:
            continue
        if trade_id is not None:
            ids[trade_id] = normalized
        if uid is not None:
            uids[uid] = normalized
        result.append(normalized)
    if not result:
        raise ValueError("no distinct executions")
    result.sort(key=lambda row: _date(row["time"]), reverse=True)
    return result


def _summary(normalized, observed, now):
    """One algorithm for acquisition and consumer; do not trust stored totals."""
    trades = [{"t": _date(x["time"]), "price": _number(x["price"], positive=True),
               "size": _number(x["size"], positive=True), "type": x["type"]}
              for x in normalized]
    lo, hi = min(r["price"] for r in trades), max(r["price"] for r in trades)
    step = (hi-lo)/10 if hi > lo else None
    bands = {}
    for item in trades:
        idx = min(9, int((item["price"]-lo)/step)) if step else 0
        quantity, count = bands.get(idx, (Decimal(0), 0))
        bands[idx] = (quantity+item["size"], count+1)
    bins = []
    for idx, (quantity, count) in bands.items():
        left = lo + step*idx if step else lo
        right = lo + step*(idx+1) if step and idx < 9 else hi
        bins.append({"prezzo_da": str(left), "prezzo_a": str(right),
                     "volume_size_grezzo": str(quantity), "n_esecuzioni": count})
    bins.sort(key=lambda b: Decimal(b["volume_size_grezzo"]), reverse=True)
    largest = sorted(trades, key=lambda x: x["size"], reverse=True)[:3]
    latest, earliest = trades[0]["t"], trades[-1]["t"]
    total_size = sum((x["size"] for x in trades), Decimal(0))
    liquidation_size = sum((x["size"] for x in trades
                            if x["type"] == "liquidation"), Decimal(0))
    top3_size = sum((x["size"] for x in largest), Decimal(0))
    per_type = {
        typ: {"n": sum(x["type"] == typ for x in trades),
              "size_grezza": str(sum((x["size"] for x in trades
                                     if x["type"] == typ), Decimal(0)))}
        for typ in sorted(TYPES)
    }
    span = Decimal(str((latest-earliest).total_seconds()))
    return {
        "stato": ("CAMPIONE_RECENTE" if _fresh(latest, now) and _fresh(observed, now)
                  else "SCADUTO"),
        "osservato_utc": _stamp(observed),
        "primo_trade_utc": _stamp(earliest),
        "ultimo_trade_utc": _stamp(latest),
        "n_esecuzioni": len(trades),
        "durata_campione_secondi": round((latest-earliest).total_seconds(), 3),
        "n_liquidazioni_nel_campione": sum(x["type"] == "liquidation" for x in trades),
        "n_block_nel_campione": sum(x["type"] == "block" for x in trades),
        "n_assignment_nel_campione": sum(x["type"] == "assignment" for x in trades),
        "distribuzione_esecuzioni_per_tipo": per_type,
        "size_totale_campione_grezza": str(total_size),
        "quota_size_liquidazioni_pct": str((100*liquidation_size/total_size).quantize(
            Decimal("0.001"))),
        "quota_size_top3_pct": str((100*top3_size/total_size).quantize(
            Decimal("0.001"))),
        "intensita_esecuzioni_minuto_nel_campione": (
            str((60*Decimal(len(trades))/span).quantize(Decimal("0.001")))
            if span >= 60 else None),
        "price_range_campione_pct": str((100*(hi-lo)/lo).quantize(Decimal("0.001"))),
        "lettura_rischio": {
            "ipotesi": "Concentrazione delle size e liquidazioni possono segnalare discontinuita nel solo campione.",
            "controipotesi": "Un tape di massimo 100 esecuzioni non documenta l'intero mercato o la leva globale.",
            "condizione_riesame": "Ripetere il campione con copertura temporale e confronto OI/funding.",
            "limite": "Size grezza senza conversione contrattuale; nessun soggetto identificabile, heatmap o flusso istituzionale attribuito."},
        "profilo_volumi_campione": bins[:5],
        "tre_maggiori_esecuzioni": [
            {"prezzo": str(x["price"]), "size_grezza": str(x["size"]),
             "tipo": x["type"], "timestamp": _stamp(x["t"])} for x in largest],
        "trade_normalizzati": normalized,
        "unita": TRADES_UNIT, "limite": TRADES_LIMIT
    }


def _history(data, now):
    observed = _server_time(data, now)
    normalized = _normalize_trades(data.get("history"), observed, now)
    row = _summary(normalized, observed, now)
    if row["stato"] != "CAMPIONE_RECENTE":
        return {"stato": "SCADUTO", "osservato_utc": _stamp(observed),
                "limite": "Campione storico: numeri soppressi"}
    return row


def collect(now, *, request=None):
    """Exactly two public GETs; source failures are explicit and independent."""
    if request is None:
        import decision_desk as desk
        request = desk.request
    moment = _moment(now)
    result = {
        "strumento": SYMBOL,
        "fonte_ticker": BASE + "tickers",
        "fonte_trades": BASE + "history?symbol=" + SYMBOL,
        "copertura": COVERAGE,
        "richieste_pubbliche_massime": 2,
        "heatmap": dict(HEATMAP)
    }
    for field, endpoint, parser in (
            ("funding", "tickers", _funding),
            ("esecuzioni", "history?symbol=" + SYMBOL, _history)):
        try:
            result[field] = parser(_read(endpoint, request), moment)
        except FundingAnomaly:
            result[field] = {"stato": "NON_VERIFICATO",
                             "motivo": "FUNDING_FUORI_SOGLIA_INGEGNERISTICA"}
        except (OSError, ValueError, TypeError, KeyError, OverflowError,
                ArithmeticError, UnicodeError) as exc:
            result[field] = {"stato": "NON_VERIFICATO", "motivo": type(exc).__name__}
    return result


def _same(expected, observed):
    """Strict canonical comparison rejects bool-as-int, NaN, type changes and edits."""
    return (json.dumps(expected, sort_keys=True, allow_nan=False) ==
            json.dumps(observed, sort_keys=True, allow_nan=False))


def _read_funding(row, now):
    if not isinstance(row, dict) or row.get("stato") not in ("OSSERVATO", "SCADUTO"):
        return {"stato": "NON_VERIFICATO"}
    observed = _date(row.get("osservato_utc"))
    if observed > now:
        raise ValueError("future funding source time")
    if row["stato"] == "SCADUTO":
        if (set(row) != {"stato", "osservato_utc", "limite"}
                or row.get("limite") not in ("Funding storico: numeri soppressi",
                                             "Numeri storici soppressi: aggiornare la fonte")):
            raise ValueError("invalid stale funding")
        return {"stato": "SCADUTO", "osservato_utc": _stamp(observed),
                "limite": "Numeri storici soppressi: aggiornare la fonte"}
    last = _date(row.get("ultimo_trade_utc"))
    if last > observed or last > now:
        raise ValueError("funding lastTime future or incoherent")
    current = _funding_value(row.get("funding_rate_grezzo"))
    predicted = _funding_value(row.get("funding_rate_previsione_grezza"))
    expected = {"stato": "OSSERVATO", "osservato_utc": _stamp(observed),
                "ultimo_trade_utc": _stamp(last),
                "funding_rate_grezzo": str(current),
                "funding_rate_previsione_grezza": str(predicted),
                "unita": FUNDING_UNIT, "limite": FUNDING_LIMIT}
    if not _same(expected, row):
        raise ValueError("funding contents or descriptions altered")
    if not _fresh(observed, now):
        return {"stato": "SCADUTO", "osservato_utc": _stamp(observed),
                "limite": "Numeri storici soppressi: aggiornare la fonte"}
    return expected


def _read_history(row, now):
    if not isinstance(row, dict) or row.get("stato") not in ("CAMPIONE_RECENTE", "SCADUTO"):
        return {"stato": "NON_VERIFICATO"}
    observed = _date(row.get("osservato_utc"))
    if observed > now:
        raise ValueError("future execution source time")
    if row["stato"] == "SCADUTO":
        if (set(row) != {"stato", "osservato_utc", "limite"}
                or row.get("limite") not in ("Campione storico: numeri soppressi",
                                             "Numeri storici soppressi: aggiornare la fonte")):
            raise ValueError("invalid stale execution sample")
        return {"stato": "SCADUTO", "osservato_utc": _stamp(observed),
                "limite": "Numeri storici soppressi: aggiornare la fonte"}
    normalized = _normalize_trades(row.get("trade_normalizzati"), observed, now)
    recomputed = _summary(normalized, observed, now)
    # Recompute *every* public sample metric from the bounded tape, including
    # the 1 -> 99 mutation that fits a 100-trade cap.
    expected = dict(recomputed, stato="CAMPIONE_RECENTE")
    if not _same(expected, row):
        raise ValueError("execution tape and summary disagree")
    if recomputed["stato"] != "CAMPIONE_RECENTE":
        return {"stato": "SCADUTO", "osservato_utc": _stamp(observed),
                "limite": "Numeri storici soppressi: aggiornare la fonte"}
    return expected


def at_read(source, now):
    """Full read-time semantic revalidation after persistence and serialization."""
    try:
        moment = _moment(now)
        if (not isinstance(source, dict) or source.get("strumento") != SYMBOL
                or source.get("fonte_ticker") != BASE + "tickers"
                or source.get("fonte_trades") != BASE + "history?symbol=" + SYMBOL
                or source.get("copertura") != COVERAGE
                or source.get("richieste_pubbliche_massime") != 2
                or not _same(source.get("heatmap"), HEATMAP)):
            return {"strumento": SYMBOL, "stato": "NON_VERIFICATO",
                    "motivo": "Fonte, contratto o descrizioni non attribuibili"}
        # Preserve already verified source identity for the packet -> GPT bridge:
        # the second at_read must apply the same provenance checks, not lose them.
        out = {"strumento": SYMBOL, "stato": "EVIDENZE_CON_LIMITI",
               "fonte_ticker": BASE + "tickers",
               "fonte_trades": BASE + "history?symbol=" + SYMBOL,
               "richieste_pubbliche_massime": 2,
               "copertura": COVERAGE, "heatmap": dict(HEATMAP)}
        for name, verifier in (("funding", _read_funding), ("esecuzioni", _read_history)):
            try:
                out[name] = verifier(source.get(name), moment)
            except FundingAnomaly:
                out[name] = {"stato": "NON_VERIFICATO",
                             "motivo": "FUNDING_FUORI_SOGLIA_INGEGNERISTICA"}
            except (ValueError, KeyError, TypeError, OverflowError, ArithmeticError):
                out[name] = {"stato": "NON_VERIFICATO", "motivo": "CONTENUTO_NON_CONGRUENTE"}
        return out
    except (ValueError, KeyError, TypeError, OverflowError, ArithmeticError):
        return {"strumento": SYMBOL, "stato": "NON_VERIFICATO",
                "motivo": "Formato o provenienza non verificabile"}

# KDD-15/16: one shared public catalog/ticker, bounded contract analytics.
# Do not infer contract availability by constructing symbols from spot tickers.
CHARTS = "https://futures.kraken.com/api/charts/v1/analytics/"
MULTI_VERSION = "KDD_FUTURES_MARKETS_V1"
METRICS = ("open-interest", "cvd", "liquidation-volume", "trade-volume")
DEEP_LIMIT = 4
MULTI_LIMIT = "Kraken perpetual USD pubblici; non esposizione del conto, accesso personale, leva globale o heatmap di liquidazioni future."


def _asset(token):
    import re
    if not isinstance(token, str) or not re.fullmatch(r"[A-Z0-9][A-Z0-9._-]{0,19}", token):
        raise ValueError("asset non valido")
    return {"XBT":"BTC","XXBT":"BTC","XDG":"DOGE","XXDG":"DOGE"}.get(token, token)


def _contract(row):
    import re
    symbol = row.get("symbol")
    base = row.get("base")
    if (not isinstance(symbol,str) or not re.fullmatch(r"PF_[A-Z0-9]{2,32}",symbol)
            or row.get("type") != "flexible_futures" or row.get("quote") != "USD"
            or row.get("pair") != str(base)+":USD" or row.get("tradeable") is not True
            or row.get("suspended") is not False or row.get("isExpired") is not False):
        raise ValueError("contratto non riconciliato")
    return {"strumento":symbol,"token":_asset(base),"base":base,"quote":"USD",
            "pair":row["pair"],"tipo":row["type"],
            "contract_size":str(_number(row.get("contractSize"),positive=True)),
            "tick_size":str(_number(row.get("tickSize"),positive=True)),
            "isin":row.get("isin") if isinstance(row.get("isin"),str) else None}


def _ticker_multi(ticker, contract, observed, now):
    if (ticker.get("symbol")!=contract["strumento"]
            or not isinstance(ticker.get("pair"),str) or ticker["pair"].count(":")!=1
            or _asset(ticker["pair"].split(":")[0])!=contract["token"] or ticker["pair"].split(":")[1]!="USD"
            or ticker.get("tag")!="perpetual" or ticker.get("suspended") is not False):
        raise ValueError("ticker estraneo")
    last=_date(ticker["lastTime"])
    if last>observed or not _fresh(observed,now):
        raise ValueError("ticker scaduto o incoerente")
    mark=_number(ticker["markPrice"],positive=True)
    index=_number(ticker["indexPrice"],positive=True)
    return {"stato":"OSSERVATO","osservato_utc":_stamp(observed),"ultimo_trade_utc":_stamp(last),
            "open_interest_grezzo":str(_number(ticker["openInterest"])),
            "mark_usd":str(mark),"index_usd":str(index),
            "basis_mark_index_pct":str((100*(mark/index-1)).quantize(Decimal("0.000001"))),
            "volume_quote_24h_usd":str(_number(ticker["volumeQuote"])),
            "funding_rate_grezzo":str(_number(ticker["fundingRate"],signed=True)),
            "funding_previsione_grezza":str(_number(ticker["fundingRatePrediction"],signed=True)),
            "funding_relativo_grezzo":str(_funding_value(ticker["relativeFundingRate"])),
            "funding_relativo_previsione_grezza":str(_funding_value(ticker["relativeFundingRatePrediction"])),
            "unita_oi":"Valore grezzo API, non nozionale USD",
            "unita_funding":"Assoluto USD per unita contrattuale per ora, relativo frazione per ora; non pagamento realizzato",
            "fonte_unita_funding":"https://support.kraken.com/it/articles/perpetual-contract-specifications-for-clients-in-the-eea"}


def _bars(metric, raw, end):
    """Exact closed contiguous hourly buckets; no zero for absent observations."""
    if not isinstance(raw,dict) or raw.get("errors"):
        raise ValueError("analytics unavailable")
    result=raw["result"]; stamps=result["timestamp"]; values=result["data"]
    if (result.get("more") is not False or not isinstance(stamps,list)
            or not 5<=len(stamps)<=25 or any(type(t) is not int or t%3600 for t in stamps)
            or any(b-a!=3600 for a,b in zip(stamps,stamps[1:]))):
        raise ValueError("serie non contigua")
    idx=[i for i,t in enumerate(stamps) if t+3600<=end]
    if len(idx)<5 or stamps[idx[-1]]+3600!=end:
        raise ValueError("ultima barra chiusa assente")
    rows=[]
    if metric=="cvd":
        buy=values.get("buy_volume",values.get("buyVolume"))
        sell=values.get("sell_volume",values.get("sellVolume"))
        cvd=values["cvd"]
        if any(not isinstance(v,list) or len(v)!=len(stamps) for v in (buy,sell,cvd)):
            raise ValueError("CVD shape")
        for i in idx:
            rows.append([stamps[i],str(_number(buy[i])),str(_number(sell[i])),str(_number(cvd[i],signed=True))])
    else:
        if not isinstance(values,list) or len(values)!=len(stamps):
            raise ValueError("analytics shape")
        for i in idx:
            v=values[i]
            if metric=="open-interest":
                if not isinstance(v,list) or len(v)!=4:
                    raise ValueError("OI shape")
                v=v[-1]
            rows.append([stamps[i],str(_number(v))])
    return rows


def _metric_summary(metric, rows, end):
    if (not isinstance(rows,list) or not 5<=len(rows)<=24
            or any(not isinstance(r,list) or len(r)!=(4 if metric=="cvd" else 2)
                   or type(r[0]) is not int or r[0]%3600 for r in rows)
            or any(b[0]-a[0]!=3600 for a,b in zip(rows,rows[1:]))
            or rows[-1][0]+3600!=end):
        raise ValueError("barre non verificabili")
    vals=[[_number(v,signed=(metric=="cvd" and i==2)) for i,v in enumerate(r[1:])] for r in rows]
    base={"stato":"OSSERVATO","fine_utc":_stamp(dt.datetime.fromtimestamp(end,UTC)),
          "inizio_utc":_stamp(dt.datetime.fromtimestamp(rows[0][0],UTC)),
          "n_barre_orarie":len(rows),"unita":"Unita grezza del contratto riportata da Kraken"}
    if metric=="open-interest":
        last,prev=vals[-1][0],vals[-5][0]
        base.update(ultimo=str(last),quattro_ore_fa=str(prev),variazione_4h=str(last-prev),
                    variazione_4h_pct=str((100*(last-prev)/prev).quantize(Decimal("0.0001"))) if prev else None)
    elif metric=="cvd":
        buy=sum(v[0] for v in vals[-4:]);sell=sum(v[1] for v in vals[-4:])
        base.update(acquisti_4h=str(buy),vendite_4h=str(sell),delta_4h=str(buy-sell),
                    cvd_ultimo=str(vals[-1][2]),cvd_quattro_ore_fa=str(vals[-5][2]),
                    limite="Delta dalle quattro barre; CVD cumulativo dipende dall'inizio della serie")
    else:
        base.update(totale_4h=str(sum(v[0] for v in vals[-4:])),
                    totale_finestra=str(sum(v[0] for v in vals)))
    return base


def collect_markets(tokens, *, candidates=(), previous=None, request=None, clock=None, deep_limit=DEEP_LIMIT, include_catalog=False, catalog_observation=None, periodic=None):
    """Shared ticker for every relevant asset; four detailed contracts per dossier.
    Rotate the non-BTC slots across dossier requests using last selected contract.
    No extra scheduled work; public observations only.
    """
    import urllib.parse
    if request is None:
        import decision_desk as desk
        request=desk.request
    clock=clock or (lambda:dt.datetime.now(UTC))
    targets=[]
    for t in ["BTC",*tokens,*candidates]:
        try:
            value=_asset(t)
            if value not in targets:targets.append(value)
        except ValueError:continue
    if type(deep_limit) is not int or not 0<=deep_limit<=DEEP_LIMIT:
        raise ValueError("Budget approfondimenti Futures non valido")
    result={"schema":MULTI_VERSION,"limite":MULTI_LIMIT,"richieste":0,
            "budget":2+5*deep_limit,"righe":[],"ultimo_approfondito":None}
    def call(endpoint):
        result["richieste"]+=1
        return _read(endpoint,request)
    reused_rows=None
    compatible={}
    if isinstance(periodic,dict) and not include_catalog:
        checked=markets_at_read(periodic,targets,_moment(clock()))
        indexed={r["token"]:r for r in checked.get("righe",[]) if r.get("contratto")}
        originals={r["token"]:r for r in periodic.get("righe",[]) if isinstance(r,dict) and r.get("token")}
        compatible=indexed
        if catalog_observation is None:
            catalog_observation=periodic.get("catalog_observation")
        if all(t in indexed and indexed[t].get("ticker",{}).get("stato")=="OSSERVATO"
               and _fresh(_date(indexed[t]["catalogo_utc"]),_moment(clock())) for t in targets):
            reused_rows=indexed
            result["righe"]=[{**originals[t],"approfondimento":{"stato":"RINVIATO_BUDGET"}} for t in targets]
            result["contratti_v001"]=periodic.get("contratti_v001")
            result["riuso_periodico"]=True
    if reused_rows is None:
        try:
            catalogue=None
            if isinstance(catalog_observation,dict):
                try:
                    candidate=catalog_observation["raw"]
                    cat_time=_server_time(candidate,_moment(clock()))
                    if _fresh(cat_time,_moment(clock())) and isinstance(candidate.get("instruments"),list):
                        catalogue=candidate
                except (ValueError,TypeError,KeyError,ArithmeticError):pass
            reused=catalogue is not None
            if catalogue is None:
                catalogue=call("instruments")
                cat_time=_server_time(catalogue,_moment(clock()))
            tickers=call("tickers")
            tick_received=_moment(clock())
            tick_time=_server_time(tickers,tick_received)
            if not _fresh(cat_time,_moment(clock())):
                raise ValueError("catalogo scaduto")
            if not isinstance(catalogue.get("instruments"),list) or not isinstance(tickers.get("tickers"),list):
                raise ValueError("catalogo o ticker assenti")
        except (OSError,ValueError,TypeError,KeyError,RuntimeError,ArithmeticError):
            fallback={t:r for t,r in compatible.items() if _fresh(_date(r["catalogo_utc"]),_moment(clock()))}
            if not fallback:
                result["righe"]=[{"token":t,"stato":"FONTE_NON_DISPONIBILE"} for t in targets]
                return result
            result["righe"]=[dict(fallback[t],approfondimento={"stato":"RINVIATO_BUDGET"}) if t in fallback
                             else {"token":t,"stato":"FONTE_NON_DISPONIBILE"} for t in targets]
            result["riuso_periodico"]=True
            reused_rows=fallback
        if reused_rows is None:
            from kdd_futures_economics import contract_catalog
            result["contratti_v001"]=contract_catalog(catalogue,tickers,observed_catalog=cat_time,observed_ticker=tick_time,acquired_ticker=tick_received)
            if include_catalog:
                result["catalog_observation"]={"raw":catalogue,"osservato_utc":_stamp(cat_time)}
                result["catalog_riusato"]=reused
            eligible={}
            for raw in catalogue["instruments"]:
                try:
                    row=_contract(raw)
                    eligible.setdefault(row["token"],[]).append(row)
                except (ValueError,TypeError,AttributeError,ArithmeticError):
                    continue
            if include_catalog:
                targets.extend(t for t in sorted(eligible) if t not in targets)
            for token in targets:
                matches=eligible.get(token,[])
                row={"token":token,"stato":"CONTRATTO_NON_TROVATO" if not matches else "IDENTITA_AMBIGUA"}
                if len(matches)==1:
                    contract=matches[0];symbol=contract["strumento"]
                    if sum(isinstance(r,dict) and r.get("symbol")==symbol for r in catalogue["instruments"])==1:
                        row.update(stato="CATALOGO_OSSERVATO",contratto=contract,catalogo_utc=_stamp(cat_time))
                        tt=[t for t in tickers["tickers"] if isinstance(t,dict) and t.get("symbol")==symbol]
                        try:
                            if len(tt)!=1:raise ValueError("ticker non univoco")
                            row["ticker"]=_ticker_multi(tt[0],contract,tick_time,_moment(clock()))
                        except (ValueError,TypeError,KeyError,ArithmeticError):
                            row["ticker"]={"stato":"NON_VERIFICATO"}
                        row["approfondimento"]={"stato":"RINVIATO_BUDGET"}
                result["righe"].append(row)
    valid=[r for r in result["righe"] if r.get("contratto")]
    others=[r for r in valid if r["token"]!="BTC"]
    cursor=previous.get("ultimo_approfondito") if isinstance(previous,dict) else None
    idx=next((i+1 for i,r in enumerate(others) if r["token"]==cursor),0)
    rotated=others[idx:]+others[:idx]
    selected=[r for r in valid if r["token"]=="BTC"] if deep_limit else []
    selected+=rotated[:deep_limit-len(selected)]
    if any(r["token"]!="BTC" for r in selected):
        result["ultimo_approfondito"]=selected[-1]["token"]
    end=int(_moment(clock()).timestamp())//3600*3600
    for row in selected:
        symbol=row["contratto"]["strumento"]
        deep={"stato":"CAMPIONATO","strumento":symbol,"metriche":{}}
        row["approfondimento"]=deep
        prior=(reused_rows or compatible).get(row["token"],{})
        prior_deep=prior.get("approfondimento",{}) if prior.get("contratto")==row["contratto"] else {}
        for metric in METRICS:
            prior_metric=(prior_deep.get("metriche") or {}).get(metric,{})
            if prior_metric.get("stato")=="OSSERVATO" and prior_metric.get("fine_utc")==_stamp(dt.datetime.fromtimestamp(end,UTC)):
                deep["metriche"][metric]=prior_metric
                result["riuso_periodico"]=True
                continue
            url=CHARTS+symbol+"/"+metric+"?"+urllib.parse.urlencode(
                {"since":end-86400,"to":end,"interval":3600})
            try:
                result["richieste"]+=1
                raw=json.loads(request(url,timeout=13).decode("utf-8"))
                bars=_bars(metric,raw,end)
                deep["metriche"][metric]={"fonte":url,"barre":bars,**_metric_summary(metric,bars,end)}
            except (OSError,ValueError,TypeError,KeyError,RuntimeError,ArithmeticError):
                deep["metriche"][metric]={"stato":"NON_DISPONIBILE","fonte":url}
        if (prior_deep.get("esecuzioni") or {}).get("stato")=="CAMPIONE_RECENTE":
            deep["esecuzioni"]=prior_deep["esecuzioni"]
            result["riuso_periodico"]=True
            continue
        try:
            raw=call("history?symbol="+symbol)
            deep["esecuzioni"]=_history(raw,_moment(clock()))
        except (OSError,ValueError,TypeError,KeyError,RuntimeError,ArithmeticError):
            deep["esecuzioni"]={"stato":"NON_DISPONIBILE"}
    return result


class HistoricalTicker(ValueError):
    pass


def markets_at_read(source, tokens, now):
    """Keep public data attributable to the requested universe and actual read time."""
    moment=_moment(now)
    allowed={"BTC"}
    for t in tokens:
        try:allowed.add(_asset(t))
        except ValueError:continue
    if not isinstance(source,dict) or source.get("schema")!=MULTI_VERSION:
        return {"schema":MULTI_VERSION,"stato":"NON_ACQUISITO","righe":[],"limite":MULTI_LIMIT}
    rows=source.get("righe")
    if (not isinstance(rows,list) or type(source.get("richieste")) is not int
            or not 0<=source["richieste"]<=2+5*DEEP_LIMIT):
        return {"schema":MULTI_VERSION,"stato":"NON_VERIFICATO","righe":[],"limite":MULTI_LIMIT}
    output=[];seen=set()
    for original in rows:
        if not isinstance(original,dict) or original.get("token") not in allowed or original["token"] in seen:
            continue
        token=original["token"];seen.add(token)
        row={"token":token,"stato":original.get("stato")}
        try:
            c=original["contratto"]
            # Contract metadata is the public catalog observation, not a private eligibility check.
            import re
            symbol=c["strumento"]
            if (c["token"]!=token or _asset(c["base"])!=token or c["quote"]!="USD"
                    or c["pair"]!=c["base"]+":USD" or c["tipo"]!="flexible_futures"
                    or not re.fullmatch(r"PF_[A-Z0-9]{2,32}",symbol)):
                raise ValueError("identita")
            _number(c["contract_size"],positive=True);_number(c["tick_size"],positive=True)
            cat=_date(original["catalogo_utc"])
            if cat>moment:raise ValueError("future catalogue")
            row.update(contratto=c,catalogo_utc=_stamp(cat))
            ticker=original.get("ticker",{})
            try:
                observed=_date(ticker["osservato_utc"])
                if ticker.get("stato")=="SCADUTO" and observed<=moment and not _fresh(observed,moment):
                    raise HistoricalTicker("historical ticker")
                if ticker.get("stato")!="OSSERVATO":raise ValueError("ticker status")
                if observed>moment or _date(ticker["ultimo_trade_utc"])>observed:raise ValueError("clock")
                for field in ("mark_usd","index_usd"): _number(ticker[field],positive=True)
                for field in ("open_interest_grezzo","volume_quote_24h_usd"): _number(ticker[field])
                for field in ("funding_rate_grezzo","funding_previsione_grezza"):
                    _number(ticker[field],signed=True)
                for field in ("funding_relativo_grezzo","funding_relativo_previsione_grezza"):
                    _funding_value(ticker[field])
                expected=(100*(_number(ticker["mark_usd"])/_number(ticker["index_usd"])-1)).quantize(Decimal("0.000001"))
                if _number(ticker["basis_mark_index_pct"],signed=True)!=expected:raise ValueError("basis")
                row["ticker"]=ticker if _fresh(observed,moment) else {"stato":"SCADUTO","osservato_utc":_stamp(observed)}
            except HistoricalTicker:
                row["ticker"]={"stato":"SCADUTO","osservato_utc":_stamp(observed)}
            except (ValueError,TypeError,KeyError,ArithmeticError):
                row["ticker"]={"stato":"NON_VERIFICATO"}
            deep=original.get("approfondimento",{})
            if deep.get("stato")=="RINVIATO_BUDGET":
                row["approfondimento"]={"stato":"RINVIATO_BUDGET"}
            elif deep.get("strumento")==symbol:
                out={"stato":"CAMPIONATO","strumento":symbol,"metriche":{}}
                row["approfondimento"]=out
                for metric in METRICS:
                    src=deep.get("metriche",{}).get(metric,{})
                    try:
                        end=int(_date(src["fine_utc"]).timestamp())
                        if src.get("stato")=="SCADUTO" and moment.timestamp()-end>3600:
                            out["metriche"][metric]={"stato":"SCADUTO","fine_utc":src["fine_utc"]}
                            continue
                        if not src["fonte"].startswith(CHARTS+symbol+"/"+metric+"?"):raise ValueError("fonte")
                        summary=_metric_summary(metric,src["barre"],end)
                        if any(src.get(k)!=v for k,v in summary.items()):raise ValueError("totale")
                        if end>moment.timestamp():raise ValueError("future bar")
                        out["metriche"][metric]=src if moment.timestamp()-end<=3600 else {"stato":"SCADUTO","fine_utc":src["fine_utc"]}
                    except (ValueError,TypeError,KeyError,ArithmeticError,AttributeError):
                        out["metriche"][metric]={"stato":"NON_DISPONIBILE"}
                try:
                    out["esecuzioni"]=_read_history(deep.get("esecuzioni"),moment)
                    if out["esecuzioni"].get("stato")=="CAMPIONE_RECENTE":
                        tape=out["esecuzioni"]["trade_normalizzati"]
                        liquidation=[x for x in tape if x["type"]=="liquidation"]
                        bands={}
                        for x in liquidation:
                            price=str(_number(x["price"],positive=True));size=_number(x["size"],positive=True)
                            total,count=bands.get(price,(Decimal(0),0));bands[price]=(total+size,count+1)
                        out["concentrazione_liquidazioni_osservate"]={"n":len(liquidation),
                            "livelli":[{"prezzo_usd":p,"size_grezza":str(v[0]),"n":v[1]}
                                       for p,v in sorted(bands.items(),key=lambda x:x[1][0],reverse=True)[:5]],
                            "unita":"Size grezza Kraken del singolo contratto",
                            "limite":"Solo esecuzioni liquidation effettivamente presenti nel campione; non livelli futuri, non heatmap."}
                except (ValueError,TypeError,KeyError,ArithmeticError):
                    out["esecuzioni"]={"stato":"NON_VERIFICATO"}
        except (ValueError,TypeError,KeyError,ArithmeticError,AttributeError):
            if original.get("contratto") is not None:row={"token":token,"stato":"NON_VERIFICATO"}
        output.append(row)
    return {"schema":MULTI_VERSION,"stato":"EVIDENZE_CON_LIMITI","righe":output,
            "richieste":source["richieste"],"budget":2+5*DEEP_LIMIT,
            "ultimo_approfondito":source.get("ultimo_approfondito"),"limite":MULTI_LIMIT}

def participation_context(verified):
    """Summarize ONLY the read-validated sample, never sum contract units."""
    rows=verified.get("righe",[]) if isinstance(verified,dict) else []
    sample=[];ends=set()
    for r in rows:
        deep=r.get("approfondimento",{})
        m=deep.get("metriche",{})
        oi=m.get("open-interest",{});cvd=m.get("cvd",{})
        if oi.get("stato")!="OSSERVATO" or cvd.get("stato")!="OSSERVATO":continue
        if oi.get("fine_utc")!=cvd.get("fine_utc"):continue
        try:
            delta=_number(cvd["delta_4h"],signed=True)
            change=_number(oi["variazione_4h"],signed=True)
        except (ValueError,KeyError,TypeError,ArithmeticError):continue
        ends.add(oi["fine_utc"])
        sample.append({"token":r["token"],"strumento":deep["strumento"],"fine_utc":oi["fine_utc"],
                       "delta_4h_segno":"POSITIVO" if delta>0 else "NEGATIVO" if delta<0 else "ZERO",
                       "oi_4h_segno":"AUMENTO" if change>0 else "DIMINUZIONE" if change<0 else "ZERO"})
    alt=[r for r in sample if r["token"]!="BTC"]
    comparable=len(ends)==1 and len(alt)>=2
    return {"stato":"CAMPIONE_COMPARABILE" if comparable else "COPERTURA_INSUFFICIENTE",
            "contratti_con_oi_cvd_4h":sample,"n_contratti":len(sample),
            "n_altcoin_comparabili":len(alt) if comparable else 0,
            "n_alt_delta_positivo":sum(r["delta_4h_segno"]=="POSITIVO" for r in alt) if comparable else None,
            "n_alt_delta_negativo":sum(r["delta_4h_segno"]=="NEGATIVO" for r in alt) if comparable else None,
            "limite":"Conteggio dei soli segni del campione Kraken perpetual, non breadth globale o volume aggregato; una famiglia, nessun voto aggiuntivo al regime."}


TARGETED_SCHEMA="kdd_futures_targeted_v001"
CONTRACT_ID=re.compile(r"(?:PF|FF)_[A-Z0-9_]{2,44}\Z") if "re" in globals() else __import__("re").compile(r"(?:PF|FF)_[A-Z0-9_]{2,44}\Z")

def requested_contracts(values):
    if (not isinstance(values,list) or not 1<=len(values)<=40
            or any(not isinstance(v,str) or not CONTRACT_ID.fullmatch(v) for v in values)):
        raise ValueError("Identita contratti Futures richiesti")
    return list(dict.fromkeys(values))

def _book_levels(raw):
    from kraken_futures_readonly import number
    if not isinstance(raw,dict):raise ValueError("book non strutturato")
    result={}
    for side in ("bids","asks"):
        rows=raw.get(side)
        if not isinstance(rows,list) or not rows:raise ValueError("book senza livelli")
        levels=[]
        for row in rows:
            if not isinstance(row,(list,tuple)) or len(row)!=2:raise ValueError("livello")
            levels.append([str(number(row[0],positive=True)),str(number(row[1],positive=True))])
        prices=[number(v[0]) for v in levels]
        if side=="bids" and all(a<b for a,b in zip(prices,prices[1:])):
            levels.reverse()
        elif any((b>=a if side=="bids" else b<=a) for a,b in zip(prices,prices[1:])):
            raise ValueError("livelli non ordinati")
        result[side]=levels
    if number(result["bids"][0][0])>number(result["asks"][0][0]):raise ValueError("book incrociato")
    return result

def book_at_read(raw, contract, now):
    if not isinstance(raw,dict) or raw.get("stato")!="OSSERVATO":return {"stato":"NON_ACQUISITO"}
    try:
        if raw["contratto"]!=contract or raw["fonte"]!=BASE+"orderbook?symbol="+contract:
            raise ValueError("identita book")
        observed=_date(raw["osservato_utc"]); received=_date(raw["acquisito_utc"])
        moment=_moment(now)
        if observed>received or received>moment:raise ValueError("orologi book")
        levels=_book_levels(raw["livelli"])
        if not _fresh(observed,moment,minutes=5):
            return {"stato":"STORICO","osservato_utc":raw["osservato_utc"],"acquisito_utc":raw["acquisito_utc"]}
        return {"stato":"RECENTE","contratto":contract,"fonte":raw["fonte"],
                "osservato_utc":raw["osservato_utc"],"acquisito_utc":raw["acquisito_utc"],**levels}
    except (ValueError,TypeError,KeyError,ArithmeticError):
        return {"stato":"NON_VERIFICATO"}

def collect_targeted(contracts, account, topology, *, previous=None, previous_books=None, request=None, clock=None):
    """Reuse the existing public producer and its catalog, plus exact-contract
    GET orderbooks on explicit request. No second scanner or scheduler."""
    import kdd_futures_economics as fe
    from kraken_futures_readonly import at_read
    clock=clock or (lambda:dt.datetime.now(UTC))
    if request is None:
        import decision_desk as desk
        request=desk.request
    wanted=requested_contracts(contracts)
    now=_moment(clock())
    private=at_read(account,now)
    roster=list(dict.fromkeys(wanted+[p["contratto"] for p in private["posizioni"]]))
    # Bound book acquisitions; other positions remain visible and gaps explicit.
    book_targets=roster[:40]
    old=previous if isinstance(previous,dict) else {}
    markets=old.get("contratti_v001")
    checked=fe.markets_at_read(markets,now)
    recent={v["contratto"] for v in checked["righe"] if v["catalogo_stato"]=="RECENTE" and v["ticker_stato"]=="RECENTE"}
    if not set(roster)<=recent:
        new=collect_markets([],request=request,clock=clock,deep_limit=0,include_catalog=True,
                            catalog_observation=old.get("catalog_observation"))
        markets=new.get("contratti_v001")
        checked=fe.markets_at_read(markets,_moment(clock()))
        market_calls=new["richieste"]
    else:market_calls=0
    known={v["contratto"]:v for v in checked["righe"]}
    # Keep exact roster incl. historical positions; avoid exporting entire catalog
    # on every targeted acquisition.
    if isinstance(markets,dict):
        markets={**markets,"righe":[v for v in markets["righe"] if v["contratto"] in roster]}
    books={};calls=market_calls
    for contract in book_targets:
        row=known.get(contract)
        if (not row or row.get("ticker_stato")!="RECENTE" or row.get("stato")!="PUBBLICATO"
                or row.get("territorio")=="VIETATO_IT"):
            books[contract]={"stato":"NON_ACQUISITO","motivo":"CONTRATTO_NON_VERIFICATO"};continue
        prior=(previous_books or {}).get(contract)
        if book_at_read(prior,contract,_moment(clock()))["stato"]=="RECENTE":
            books[contract]=prior;continue
        try:
            calls+=1
            raw=_read("orderbook?symbol="+contract,request)
            received=_moment(clock()); observed=_server_time(raw,received)
            if not _fresh(observed,received,minutes=5):raise ValueError("book scaduto")
            if raw.get("symbol",contract)!=contract or raw["orderBook"].get("symbol",contract)!=contract:
                raise ValueError("contratto book")
            _book_levels(raw["orderBook"])
            books[contract]={"stato":"OSSERVATO","contratto":contract,"fonte":BASE+"orderbook?symbol="+contract,
                "osservato_utc":observed.isoformat(),"acquisito_utc":received.isoformat(),
                "livelli":raw["orderBook"]}
        except (OSError,ValueError,TypeError,KeyError,ArithmeticError,RuntimeError) as exc:
            books[contract]={"stato":"NON_ACQUISITO","motivo":type(exc).__name__}
    return {"schema":TARGETED_SCHEMA,"richiesti":wanted,"roster":roster,"topologia":topology,
            "conto":account,"mercati":markets,"books":books,"richieste_pubbliche":calls,
            "osservato_utc":_moment(clock()).isoformat(),"nessun_ordine":True}

def targeted_at_read(raw, now):
    import kdd_futures_economics as fe
    from kraken_futures_readonly import at_read
    if (not isinstance(raw,dict) or raw.get("schema")!=TARGETED_SCHEMA or raw.get("nessun_ordine") is not True
            or set(raw)-{"storico_contabile","raccordo_kdd03"}!={"schema","richiesti","roster","topologia","conto","mercati","books",
                         "richieste_pubbliche","osservato_utc","nessun_ordine"}):
        raise ValueError("contratto evidenze Futures")
    wanted=requested_contracts(raw["richiesti"])
    if (not isinstance(raw["roster"],list) or len(set(raw["roster"]))!=len(raw["roster"])
            or any(not isinstance(v,str) or not CONTRACT_ID.fullmatch(v) for v in raw["roster"])
            or type(raw["richieste_pubbliche"]) is not int or not 0<=raw["richieste_pubbliche"]<=42
            or _date(raw["osservato_utc"])>_moment(now) or not isinstance(raw["books"],dict)
            or not set(raw["books"])<=set(raw["roster"])):
        raise ValueError("copertura evidenze Futures")
    topology=raw["topologia"]
    if topology is not None and (not isinstance(topology,dict) or set(topology)!={"tipo","fonte"} or
        topology["tipo"] not in ("SEPARATO","UNIFIED") or topology["fonte"]!="ATTESTAZIONE_AUTORE"):
        raise ValueError("topologia non attestata")
    account=at_read(raw["conto"],now);markets=fe.markets_at_read(raw["mercati"],now)
    if not set(wanted+[p["contratto"] for p in account["posizioni"]])<=set(raw["roster"]):
        raise ValueError("roster conto discordante")
    if any(v["contratto"] not in raw["roster"] for v in markets["righe"]):
        raise ValueError("mercati estranei alla richiesta")
    states={k:book_at_read(raw["books"].get(k),k,now) for k in raw["roster"]}
    ready={k:v for k,v in states.items() if v["stato"]=="RECENTE"}
    marks={v["contratto"] for v in markets["righe"] if v["catalogo_stato"]=="RECENTE" and v["ticker_stato"]=="RECENTE"}
    covered=set(raw["roster"])<=marks and set(wanted)<=set(ready)
    state=("RECENTE" if account["stato"]=="RECENTE" and topology is not None else "PUBBLICO_RECENTE") if covered else "PARZIALE"
    result={"stato":state,"conto":account,"mercati":markets,"topologia":topology,
            "books":ready,"stati_book":{k:v["stato"] for k,v in states.items()},"richiesti":wanted,
            "roster":raw["roster"],"osservato_utc":raw["osservato_utc"],"nessun_ordine":True}
    if "storico_contabile" in raw:
        from kraken_futures_readonly import accounting_at_read
        result["storico_contabile"]=accounting_at_read(raw["storico_contabile"],now)
        result["raccordo_kdd03"]=raw.get("raccordo_kdd03")
    elif "raccordo_kdd03" in raw:raise ValueError("Raccordo KDD03 senza storico")
    return result


def historical_markets(observations,tokens,until):
    """Use archived public observations, retaining gaps and exact instrument identity."""
    until=_moment(until)
    allowed=set()
    for t in tokens:
        try:allowed.add(_asset(t))
        except ValueError:continue
    groups={}
    for obs in observations:
        observed=_date(obs["osservato_utc"])
        source=obs["payload"]
        if observed>until or source.get("schema")!=MULTI_VERSION:continue
        for row in source.get("righe",[]):
            if row.get("token") not in allowed:continue
            c=row.get("contratto") or {}
            try:
                symbol=c["strumento"]
                if (c["token"]!=row["token"] or _asset(c["base"])!=c["token"] or c["quote"]!="USD"
                        or c["pair"]!=c["base"]+":USD" or c["tipo"]!="flexible_futures"
                        or not re.fullmatch(r"PF_[A-Z0-9]{2,32}",symbol)):
                    continue
                identity=(symbol,c["base"],c["quote"],c["tipo"],str(_number(c["contract_size"],positive=True)),
                          str(_number(c["tick_size"],positive=True)),c.get("isin"))
                if _date(row["catalogo_utc"])>observed:continue
            except (ValueError,TypeError,KeyError,ArithmeticError):continue
            group=groups.setdefault(identity,{"contratto":dict(c),"barre":{m:{} for m in METRICS},
                "conflitti":{m:set() for m in METRICS},"ticker":{},"ticker_conflitti":set(),"fonti":set()})
            ticker=row.get("ticker") or {}
            try:
                t=_date(ticker["osservato_utc"])
                if ticker.get("stato")!="OSSERVATO" or t>observed or _date(ticker["ultimo_trade_utc"])>t:
                    raise ValueError("Ticker")
                point={"oi_grezzo":str(_number(ticker["open_interest_grezzo"])),
                       "funding_relativo_ora":str(_funding_value(ticker["funding_relativo_grezzo"])),
                       "volume_quote_24h_usd":str(_number(ticker["volume_quote_24h_usd"])),
                       "mark_usd":str(_number(ticker["mark_usd"],positive=True))}
                if t in group["ticker"] and group["ticker"][t]!=point:group["ticker_conflitti"].add(t)
                group["ticker"][t]=point;group["fonti"].add(obs["observation_id"])
            except (ValueError,TypeError,KeyError,ArithmeticError):pass
            deep=row.get("approfondimento") or {}
            if deep.get("strumento")!=symbol:continue
            for metric in METRICS:
                src=(deep.get("metriche") or {}).get(metric,{})
                try:
                    end=int(_date(src["fine_utc"]).timestamp())
                    if end>observed.timestamp() or not src["fonte"].startswith(CHARTS+symbol+"/"+metric+"?"):
                        raise ValueError("Fonte o orario")
                    summary=_metric_summary(metric,src["barre"],end)
                    if any(src.get(k)!=v for k,v in summary.items()):raise ValueError("Totali")
                    for bar in src["barre"]:
                        # CVD levels depend on source anchor. Compare buy/sell, not cumulative levels.
                        values=tuple(_number(v) for v in (bar[1:3] if metric=="cvd" else bar[1:]))
                        t=bar[0];prev=group["barre"][metric].get(t)
                        if prev is not None and prev!=values:group["conflitti"][metric].add(t)
                        group["barre"][metric][t]=values
                    group["fonti"].add(obs["observation_id"])
                except (ValueError,TypeError,KeyError,ArithmeticError,AttributeError):continue
    out=[]
    for group in groups.values():
        metrics={}
        for metric,points in group["barre"].items():
            segments=[]
            conflicts=group["conflitti"][metric]
            for t,values in sorted(points.items()):
                if t in conflicts:continue
                if not segments or t!=segments[-1][-1][0]+3600:segments.append([])
                segments[-1].append((t,values))
            result=[]
            for seg in segments:
                item={"inizio_utc":_stamp(dt.datetime.fromtimestamp(seg[0][0],UTC)),
                      "fine_utc":_stamp(dt.datetime.fromtimestamp(seg[-1][0]+3600,UTC)),
                      "n_barre":len(seg)}
                if metric=="cvd":
                    cumulative=Decimal(0);points=[]
                    for t,v in seg:
                        cumulative+=v[0]-v[1]
                        points.append({"fine_utc":_stamp(dt.datetime.fromtimestamp(t+3600,UTC)),"cvd_relativo":str(cumulative)})
                    item["delta_cvd_relativo"]=str(cumulative)
                    item["cvd_orario"]=points
                elif metric=="open-interest":
                    item["variazione_oi"]=str(seg[-1][1][0]-seg[0][1][0]) if len(seg)>1 else None
                    item["variazione_oi_pct"]=str((100*(seg[-1][1][0]-seg[0][1][0])/seg[0][1][0]).quantize(Decimal(".0001"))) if len(seg)>1 and seg[0][1][0] else None
                else:item["totale"]=str(sum((v[0] for _,v in seg),Decimal(0)))
                result.append(item)
            metrics[metric]={"segmenti":result,"barre_conflittuali":len(conflicts),
                             "unita":"Unita grezza API del singolo contratto; nessuna conversione USD implicita"}
        ticks=[{"osservato_utc":_stamp(t),**v} for t,v in sorted(group["ticker"].items()) if t not in group["ticker_conflitti"]]
        out.append({"contratto":group["contratto"],"metriche":metrics,"ticker":ticks,
                    "ticker_conflittuali":len(group["ticker_conflitti"]),"fonti":sorted(group["fonti"])})
    return {"stato":"STORICO_NON_ATTESTA_FRESCHEZZA","righe":out,
            "limite":"Confronti entro identita contrattuale, non aggregazione tra contratti. Funding orario osservato non pagamento."}
