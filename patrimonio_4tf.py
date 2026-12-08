"""KDD portfolio-specific four-timeframe evidence, public Kraken Spot only.

The scanner sample is independent. Every registered wallet row receives a result,
including malformed rows, unknown pairs and deferred/failed observations.
No private API, trading, finance conversion, Drive or file writes.
"""
from __future__ import annotations

import datetime as dt
import math
import time

import decision_desk as desk
import grafico_4h as charts
import kdd_candles

LABELS = (("15m", "15m"), ("1H", "1h"), ("4H", "4h"), ("1D", "1d"))
from mercati_spot import ANALYSIS_QUOTES, analysis_reference, canonical_base

QUOTES = ANALYSIS_QUOTES
MAX_OHLC_PER_REFRESH = 80  # request budget; NEVER a wallet-position limit
SOURCE = "Kraken Spot pubblico /0/public/OHLC"


def select_pair(token, catalog, observed=None):
    """Choose an actual online Kraken pair, rejecting alias collisions."""
    matches = {}
    for key, meta in catalog.items():
        if canonical_base(meta["base"]) != canonical_base(token) or meta["quote"] not in QUOTES:
            continue
        matches.setdefault(meta["quote"], []).append(meta)
    for quote in QUOTES:
        if len(matches.get(quote, [])) > 1:
            return None, "COPPIA_AMBIGUA", "Più identificativi Kraken per " + quote
    chosen = analysis_reference([p[0] for p in matches.values() if p])
    if isinstance(observed, dict) and chosen is not None:
        # The common scanner reference is accepted only with exact catalogue identity.
        ref = catalog.get(observed.get("pair_key"))
        if (ref and ref.get("pair") == observed.get("pair")
                and canonical_base(ref["base"]) == canonical_base(token)
                and ref["quote"] == observed.get("quote")):
            chosen = ref
    if chosen is not None:
        return chosen, None, None
    return None, "COPPIA_NON_DISPONIBILE", "Nessuna coppia Kraken Spot EUR/USD/USDC online verificata"


def from_old_4h(observation, meta, now):
    """Only reuse validated, same-pair 4H close bars from this refresh."""
    if not isinstance(observation, dict) or (observation.get("stato") != "OK"
            or observation.get("coppia") != meta["pair"]
            or observation.get("pair_key") != meta["pair_key"]
            or canonical_base(observation.get("token")) != canonical_base(meta["base"])):
        return None
    raw = observation.get("serie_ohlcv_chiuse")
    if not isinstance(raw, list) or len(raw) < 50:
        return None
    records = []
    for v in raw:
        if not isinstance(v, dict):
            return None
        records.append({"time": v["apertura_ts_utc"], "open": v["open"],
                        "high": v["high"], "low": v["low"], "close": v["close"],
                        "volume": v["volume_base"]})
    stamp=observation.get("rilevazione_utc")
    if not isinstance(stamp,str):return None
    result = {"observed_utc": stamp,
              "closed_at_utc": dt.datetime.fromtimestamp(
                  records[-1]["time"]+14400, dt.timezone.utc).isoformat(timespec="seconds"),
              "pair": meta["pair"], "pair_key": meta["pair_key"],
              "token": meta["base"], "timeframe": "4H",
              "interval_seconds": 14400, "candles": records,
              "source": observation.get("fonte") or "Kraken Spot 4H già verificato nel dossier corrente"}
    if not charts.temporal_consistency(result, now=now)["fresh"]:
        return None
    # Validate all OHLC, continuity and completeness, not just the last bar.
    prior = None
    for v in records:
        if (type(v["time"]) is not int or v["time"] % 14400
                or (prior is not None and v["time"] - prior != 14400)
                or not all(type(v[k]) in (int, float) and math.isfinite(v[k])
                           for k in ("open", "high", "low", "close", "volume"))
                or not (0 < v["low"] <= min(v["open"], v["close"]) <=
                        max(v["open"], v["close"]) <= v["high"] and v["volume"] >= 0)):
            return None
        prior = v["time"]
    if "candela_in_formazione" in observation:
        result["forming_candle"]=observation["candela_in_formazione"]
        kdd_candles.forming(result)  # validate original clock and geometry
    return result


def analyze_frame(data, now):
    """Original chart calculations plus actual closed OHLC evidence."""
    description = charts.summarize_timeframe(data, now=now)
    if description["stato"] not in ("AGGIORNATO", "SCADUTO"):
        return description
    calculations = charts.technical_from_candles(
        data["candles"], interval_seconds=data["interval_seconds"])
    result = dict(description,
                pair_key=data["pair_key"], coppia=data["pair"],
                asset_base=data["token"],
                valuta_quotazione=data["pair"].split("/", 1)[1],
                ultima_candela_ohlcv_chiusa=dict(data["candles"][-1]),
                serie_ohlcv_chiuse=data["candles"],
                pivot_giornaliero=calculations["pivots"],
                livelli_strutturali=calculations["structure"],
                intervallo_secondi=data["interval_seconds"],
                figure_candlestick=kdd_candles.recognize(data, now=now),
                fonte=data["source"], limiti=[
                    "Solo candele chiuse, non quotazione eseguibile",
                    "EMA e livelli descrittivi, nessun ordine o segnale automatico",
                    "Freschezza da ricalcolare al momento di utilizzare il pacchetto"])
    formation = kdd_candles.forming(data)
    if formation is not None:
        result["formazione_candlestick"] = formation
    return result


def collect(portfolio, source, *, asset_pairs=None, fetch=None, now=None,
            old_4h=None, max_queries=MAX_OHLC_PER_REFRESH, pause=None,
            previous=None, rotation=0, periodic=False, frame_rotation=0,
            candidates=None, pending=None, archived_frames=None, observed_clock=None,
            session_frames=None):
    """One entry PER original wallet row, independent of scanner sample size.

    Requests are bounded; if budget is exhausted all rows remain visible with
    RINVIATO_BUDGET. A catalog failure does not delete registered positions.
    """
    import serve  # existing authoritative Kraken alias and OHLC identity checks
    now = now or desk.NOW()
    fetch = fetch or desk.kraken
    pause = pause if pause is not None else time.sleep
    positions = portfolio.get("posizioni") if isinstance(portfolio, dict) else None
    snapshot = source.get("rilevazione_utc")
    result = {"schema": 1, "rilevazione_kraken_utc": snapshot,
              "portafoglio_sha256": desk.fotografia_portafoglio_sha256(portfolio),
              "creato_utc": now.isoformat(timespec="seconds"),
              "fonte_catalogo": "Kraken /0/public/AssetPairs (status online)",
              "fonte_candele": SOURCE,
              "richieste_ohlc": 0, "riusi_4h": 0,
              "budget_ohlc": max_queries,
              "limite": "Il budget limita le richieste per ciclo, mai le posizioni rappresentate.",
              "posizioni": []}
    if not isinstance(positions, list):
        result["errore"] = "SCHEMA_POSIZIONI_NON_VALIDO"
        return result
    try:
        raw_pairs = asset_pairs if asset_pairs is not None else fetch("AssetPairs")
        catalog = serve.spot_catalog(lambda name: raw_pairs)
        catalog_error = None
    except (OSError, RuntimeError, TypeError, ValueError, KeyError) as exc:
        catalog = {}
        catalog_error = type(exc).__name__ + ": catalogo non verificabile"
    # Alias spellings refer to the same underlying Kraken holding.
    # Preserve raw wallet row labels but never attribute a duplicated asset.
    counts = {}
    for row in positions:
        if isinstance(row, dict):
            sym, valid = desk.wallet_symbol(row.get("token"))
            if valid:
                key = canonical_base(sym)
                counts[key] = counts.get(key, 0) + 1
    duplicates = {key for key, count in counts.items() if count > 1}
    # Interleave requests fairly: first timeframe for ALL positions, then the
    # next. A late wallet row must not be denied analysis by scanner rank.
    entries = []
    for index, row in enumerate(positions):
        raw = row.get("token") if isinstance(row, dict) else None
        sym, valid = desk.wallet_symbol(raw)
        entry = {"indice": index, "token": sym, "identita_valida": valid,
                 "rilevazione_kraken_utc": snapshot,
                 "timeframe": {label: {"timeframe": label, "stato": "NON_DISPONIBILE",
                                       "motivo": "Non acquisito"} for label, _ in LABELS}}
        if not valid or not isinstance(row, dict):
            entry["stato"] = "IDENTITA_NON_VALIDA"
        elif canonical_base(sym) in duplicates:
            entry["stato"] = "IDENTITA_DUPLICATA"
        elif catalog_error:
            entry.update(stato="CATALOGO_NON_DISPONIBILE", motivo=catalog_error)
        else:
            observed = (source.get("mercati_analisi") or {}).get(canonical_base(sym))
            meta, state, reason = select_pair(sym, catalog, observed)
            if state:
                entry.update(stato=state, motivo=reason)
            else:
                entry.update(stato="IN_ANALISI", coppia=meta["pair"],
                             pair_key=meta["pair_key"], asset_base=meta["base"],
                             valuta_quotazione=meta["quote"],
                             eleggibilita_conto="NON_VERIFICATA",
                             metodo_scelta="Mercato nativo osservato; riferimento USDC, USD, EUR con filtri di liquidita")
                entry["_meta"] = meta
                if isinstance(observed,dict):
                    entry["percorso_usdc"] = observed.get("percorso_usdc")
                    entry["percorso_usdc_osservato_utc"] = (
                        source.get("orari_fonti") or {}).get("kraken_ticker_risposta_utc")
        if entry["stato"] != "IN_ANALISI":
            for label, _ in LABELS:
                entry["timeframe"][label]["motivo"] = entry["stato"]
        entries.append(entry)
    # For autonomous acquisition only, retain two distinct rosters. Both
    # consume a single native-pair/timeframe cache and a single fair queue.
    candidate_entries=[]
    if periodic:
        seen=set()
        for index,row in enumerate(candidates or []):
            token=row.get("token") if isinstance(row,dict) else None
            key=row.get("pair_key") if isinstance(row,dict) else None
            pair=row.get("pair") if isinstance(row,dict) else None
            sym,valid=desk.wallet_symbol(token)
            canonical=canonical_base(sym) if valid else None
            entry={"indice":index,"token":sym,"pair_key":key,"coppia":pair,
                   "stato":"IN_ANALISI","timeframe":{label:{"timeframe":label,
                   "stato":"NON_DISPONIBILE","motivo":"Non acquisito"} for label,_ in LABELS}}
            meta=catalog.get(key) if isinstance(key,str) else None
            if not canonical or canonical in seen:
                entry["stato"]="IDENTITA_ASSENTE_O_DUPLICATA"
            elif not meta or canonical_base(meta["base"])!=canonical or meta["quote"] not in QUOTES or (pair is not None and pair!=meta["pair"]):
                entry["stato"]="COPPIA_NON_VERIFICATA"
            else:
                entry.update(coppia=meta["pair"],asset_base=meta["base"],
                             valuta_quotazione=meta["quote"],_meta=meta)
            if canonical:seen.add(canonical)
            if entry["stato"]!="IN_ANALISI":
                for frame in entry["timeframe"].values():frame["motivo"]=entry["stato"]
            candidate_entries.append(entry)
        entries+=candidate_entries
    cache={}
    old_rows=dict(archived_frames or {})
    # Native pair identity, not roster membership. A candidate becoming
    # a holding (or vice versa) can reuse exactly the same closed candles.
    for row in (previous or {}).get("posizioni",[])+(previous or {}).get("candidati",[]):
        if not isinstance(row,dict):continue
        for label,frame in row.get("timeframe",{}).items():
            if isinstance(frame,dict) and frame.get("stato")=="AGGIORNATO":
                key=(row.get("pair_key"),label)
                old=old_rows.get(key,{})
                if (frame.get("chiusura_utc",""),frame.get("rilevazione_utc","")) >= (old.get("chiusura_utc",""),old.get("rilevazione_utc","")):
                    old_rows[key]=frame
    session_keys=set()
    for key,frame in (session_frames or {}).items():
        old=old_rows.get(key,{})
        if (frame.get("chiusura_utc",""),frame.get("rilevazione_utc",""))>(old.get("chiusura_utc",""),old.get("rilevazione_utc","")):
            old_rows[key]=frame
            session_keys.add(key)
    if entries:
        rotation=int(rotation)%len(entries)
    rotated=entries[rotation:]+entries[:rotation]
    tasks=[(entry,label,tf) for label,tf in LABELS for entry in rotated if entry.get("_meta")]
    if periodic:
        by_key={}
        for entry,label,tf in tasks:
            by_key.setdefault((entry["_meta"]["pair_key"],label),(entry,label,tf))
        order=[]; seen_keys=set()
        for item in pending or []:
            if isinstance(item,(list,tuple)) and len(item)==2 and all(isinstance(v,str) for v in item):
                key=tuple(item)
                if key in by_key and key not in seen_keys:
                    order.append(key);seen_keys.add(key)
        # New entries join the tail. Each attempted or freshly satisfied
        # key moves to the tail, even on upstream failure. Deferred keys
        # retain their position. No frame or roster can monopolise the cap.
        order.extend(key for key in by_key if key not in seen_keys)
        tasks=[by_key[k] for k in order]
        deferred=[]; completed=[]
    for entry,label,tf in tasks:
        meta=entry["_meta"]
        cache_key=(meta["pair_key"],label)
        if cache_key not in cache:
            frame = None
            old=old_rows.get(cache_key,{})
            if (old.get("stato")=="AGGIORNATO" and old.get("pair_key")==meta["pair_key"]
                    and old.get("coppia")==meta["pair"] and canonical_base(old.get("asset_base"))==canonical_base(meta["base"])):
                try:
                    candidate={"timeframe":label,"observed_utc":old["rilevazione_utc"],
                               "closed_at_utc":old["chiusura_utc"],"pair":meta["pair"],
                               "pair_key":meta["pair_key"],"token":meta["base"],
                               "interval_seconds":charts.TIMEFRAMES[tf][0]*60,
                               "candles":old["serie_ohlcv_chiuse"],"source":old["fonte"]}
                    check_time=observed_clock() if observed_clock is not None else now
                    if old.get("formazione_candlestick") is not None:
                        kdd_candles.verify_forming(candidate,old["formazione_candlestick"])
                        candidate["forming_candle"]=old["formazione_candlestick"]["candela"]
                    if charts.temporal_consistency(candidate,now=check_time)["fresh"]:
                        # Preserve upstream observation and close clocks.
                        cache[cache_key]=analyze_frame(candidate,check_time)
                        reuse="riusi_sessione" if cache_key in session_keys else "riusi_chiusure"
                        result[reuse]=result.get(reuse,0)+1
                        if periodic:completed.append(cache_key)
                        entry["timeframe"][label]=cache[cache_key]
                        continue
                except (ValueError,KeyError,TypeError,ArithmeticError):
                    pass
            if label == "4H" and isinstance(old_4h, dict):
                try:
                    frame = from_old_4h(old_4h.get(entry["token"]), meta,
                                        observed_clock() if observed_clock else now)
                except (KeyError, ValueError, TypeError, OverflowError):
                    frame = None
                if frame is not None:
                    result["riusi_4h"] += 1
            if frame is None:
                if result["richieste_ohlc"] >= max_queries:
                    cache[cache_key] = {"timeframe": label, "stato": "RINVIATO_BUDGET",
                                        "motivo": "Budget chiamate OHLC esaurito"}
                else:
                    result["richieste_ohlc"] += 1
                    try:
                        raw = fetch("OHLC", pair=meta["pair_key"],
                                    interval=charts.TIMEFRAMES[tf][0])
                        checked = serve.checked_spot_ohlc(raw, meta)
                        acquired=observed_clock() if observed_clock is not None else now
                        frame = charts.data_from_kraken_ohlc(
                            checked, tf, now=acquired, pair=meta["pair"],
                            token=meta["base"], pair_key=meta["pair_key"])
                    except (OSError, RuntimeError, ValueError, KeyError,
                            TypeError, IndexError, OverflowError) as exc:
                        cache[cache_key] = {"timeframe": label, "stato": "NON_DISPONIBILE",
                                            "motivo": type(exc).__name__ + ": " + str(exc)[:105]}
                    if pause is not None:
                        pause(0.25)
            if cache_key not in cache:
                try:
                    cache[cache_key] = analyze_frame(frame, observed_clock() if observed_clock is not None else now)
                except (KeyError, ValueError, TypeError, IndexError, OverflowError,
                        ZeroDivisionError) as exc:
                    cache[cache_key] = {"timeframe": label, "stato": "NON_VALIDO",
                                        "motivo": type(exc).__name__ + ": dati tecnici non verificabili"}
        entry["timeframe"][label] = cache[cache_key]
        if periodic:
            (deferred if cache[cache_key]["stato"]=="RINVIATO_BUDGET" else completed).append(cache_key)
    if periodic:
        # Assign shared frames to every matching row, including held/candidate overlap.
        for entry in entries:
            if entry.get("_meta"):
                for label,_ in LABELS:
                    entry["timeframe"][label]=cache[(entry["_meta"]["pair_key"],label)]
        result["prossima_coda"]=[list(k) for k in deferred+completed]
        result["candidati"]=[]
        result["copertura_periodica"]={"coppie_timeframe_unici":len(cache),
            "aggiornati":sum(v["stato"]=="AGGIORNATO" for v in cache.values()),
            "rinviati_budget":len(deferred)}
    for entry in entries:
        entry.pop("_meta", None)
        if entry["stato"] == "IN_ANALISI":
            vals = list(entry["timeframe"].values())
            entry["stato"] = ("COMPLETO" if all(v["stato"] == "AGGIORNATO" for v in vals)
                              else "PARZIALE")
        entry["confronto_figure_4tf"] = kdd_candles.compare_context(entry["timeframe"])
        if periodic and any(entry is candidate for candidate in candidate_entries):
            result["candidati"].append(entry)
        else:
            result["posizioni"].append(entry)
    if periodic:
        result["prossima_rotazione"]=0
        result["prossimo_frame"]=0
    return result


def collect_candidates(candidates, *, asset_pairs=None, fetch=None, now=None,
                       old_4h=None, max_queries=16, pause=None, archived_frames=None, observed_clock=None):
    """The existing KDD-08 chart/figure analyzers for up to four scanner assets.

    No wallet data, invented OHLC, independent ranking or new producer. Every
    shortlisted row survives partial availability and a mismatched pair.
    The same exact AssetPairs identity is checked at each OHLC request.
    """
    import serve
    now=now or desk.NOW()
    fetch=fetch or desk.kraken
    pause=time.sleep if pause is None else pause
    if not isinstance(candidates,list) or len(candidates)>4:
        raise ValueError('KDD-07: massimo quattro candidati')
    if type(max_queries) is not int or not 0<=max_queries<=16:
        raise ValueError('KDD-07: budget OHLC candidati non valido')
    result={'schema':1,'fonte':SOURCE,'creato_utc':now.isoformat(timespec='seconds'),
            'richieste_ohlc':0,'riusi_4h':0,'budget_ohlc':max_queries,
            'candidati':[],'limite':'Coppie pubbliche; nessuna attestazione account, ordine o prezzo eseguibile'}
    try:
        catalog=serve.spot_catalog(lambda name:
            asset_pairs if asset_pairs is not None else fetch('AssetPairs'))
        catalog_error=None
    except (OSError,RuntimeError,ValueError,TypeError,KeyError) as exc:
        catalog={}
        catalog_error=type(exc).__name__+': catalogo Kraken non verificabile'
    seen_tokens=set()
    for index,row in enumerate(candidates):
        token=row.get('token') if isinstance(row,dict) else None
        key=row.get('kraken_pair_key') if isinstance(row,dict) else None
        pair=row.get('coppia_analisi') if isinstance(row,dict) else None
        entry={'indice':index,'token':token,'coppia':pair,'pair_key':key,
               'stato':'IN_ANALISI',
               'timeframe':{label:{'timeframe':label,'stato':'NON_DISPONIBILE',
                                   'motivo':'Non acquisito'} for label,_ in LABELS}}
        canonical=canonical_base(token) if isinstance(token,str) else None
        if not canonical or canonical in seen_tokens:
            entry.update(stato='IDENTITA_ASSENTE_O_DUPLICATA')
        elif catalog_error:
            entry.update(stato='CATALOGO_NON_DISPONIBILE',motivo=catalog_error)
        elif not isinstance(key,str) or not isinstance(pair,str) or key not in catalog:
            entry.update(stato='COPPIA_NON_VERIFICATA')
        else:
            meta=catalog[key]
            if (meta['pair']!=pair or
                canonical_base(meta['base'])!=canonical or
                meta['quote'] not in QUOTES):
                entry.update(stato='COPPIA_DIVERSA_O_NON_SPOT')
            else:
                entry['_meta']=meta
                entry.update(asset_base=meta['base'],valuta_quotazione=meta['quote'])
        if canonical:seen_tokens.add(canonical)
        if entry['stato']!='IN_ANALISI':
            for label,_ in LABELS:
                entry['timeframe'][label]['motivo']=entry['stato']
        result['candidati'].append(entry)
    cache={}
    for label,tf in LABELS:
        for entry in result['candidati']:
            meta=entry.get('_meta')
            if not meta:continue
            cachekey=(meta['pair_key'],label)
            if cachekey not in cache:
                frame=None
                old=(archived_frames or {}).get(cachekey,{})
                if old.get("stato")=="AGGIORNATO" and old.get("pair_key")==meta["pair_key"] and old.get("coppia")==meta["pair"] and canonical_base(old.get("asset_base"))==canonical_base(meta["base"]):
                    try:
                        candidate={"timeframe":label,"observed_utc":old["rilevazione_utc"],
                                   "closed_at_utc":old["chiusura_utc"],"pair":meta["pair"],
                                   "pair_key":meta["pair_key"],"token":meta["base"],
                                   "interval_seconds":charts.TIMEFRAMES[tf][0]*60,
                                   "candles":old["serie_ohlcv_chiuse"],"source":old["fonte"]}
                        check_time=observed_clock() if observed_clock else now
                        if old.get("formazione_candlestick") is not None:
                            kdd_candles.verify_forming(candidate,old["formazione_candlestick"])
                            candidate["forming_candle"]=old["formazione_candlestick"]["candela"]
                        if charts.temporal_consistency(candidate,now=check_time)["fresh"]:
                            cache[cachekey]=analyze_frame(candidate,check_time)
                            result["riusi_chiusure"]=result.get("riusi_chiusure",0)+1
                            entry["timeframe"][label]=cache[cachekey]
                            continue
                    except (ValueError,TypeError,KeyError,ArithmeticError):pass
                if label=='4H' and isinstance(old_4h,dict):
                    try:
                        frame=from_old_4h(old_4h.get(entry['token']),meta,
                                          observed_clock() if observed_clock else now)
                    except (KeyError,ValueError,TypeError,OverflowError):
                        frame=None
                    if frame is not None:result['riusi_4h']+=1
                if frame is None:
                    if result['richieste_ohlc']>=max_queries:
                        cache[cachekey]={'timeframe':label,'stato':'RINVIATO_BUDGET',
                                         'motivo':'Budget OHLC massimo raggiunto'}
                    else:
                        result['richieste_ohlc']+=1
                        try:
                            raw=fetch('OHLC',pair=meta['pair_key'],
                                      interval=charts.TIMEFRAMES[tf][0])
                            checked=serve.checked_spot_ohlc(raw,meta)
                            frame=charts.data_from_kraken_ohlc(
                                checked,tf,now=observed_clock() if observed_clock else now,pair=meta['pair'],
                                token=meta['base'],pair_key=meta['pair_key'])
                        except (OSError,RuntimeError,ValueError,KeyError,
                                TypeError,IndexError,OverflowError) as exc:
                            cache[cachekey]={'timeframe':label,'stato':'NON_DISPONIBILE',
                                             'motivo':type(exc).__name__+': '+str(exc)[:120]}
                        pause(.25)
                if cachekey not in cache:
                    try:
                        cache[cachekey]=analyze_frame(frame,observed_clock() if observed_clock else now)
                    except (KeyError,ValueError,TypeError,IndexError,
                            OverflowError,ZeroDivisionError) as exc:
                        cache[cachekey]={'timeframe':label,'stato':'NON_VALIDO',
                                         'motivo':type(exc).__name__+': serie/figure non verificabili'}
            entry['timeframe'][label]=cache[cachekey]
    for entry in result['candidati']:
        entry.pop('_meta',None)
        if entry['stato']=='IN_ANALISI':
            frames=list(entry['timeframe'].values())
            entry['stato']=('COMPLETO' if all(v['stato']=='AGGIORNATO'
                                             for v in frames) else 'PARZIALE')
        entry['confronto_figure_4tf']=kdd_candles.compare_context(entry['timeframe'])
        entry['timeframe_attuali']=sum(v['stato']=='AGGIORNATO'
                                    for v in entry['timeframe'].values())
    return result
