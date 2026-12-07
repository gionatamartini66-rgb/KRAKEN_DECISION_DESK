"""Deterministic, closed-bar KDD-11 observations; no trading instructions."""
from __future__ import annotations
import datetime as dt
import math
import statistics

LEGACY_VERSION = "kdd11-candle-v002"
VERSION = "kdd11-candle-v003"
FRAMES = {"15m": 900, "1H": 3600, "4H": 14400, "1D": 86400}


def recognize(data, *, now=None, _history=False, version=VERSION, _forming=False):
    """Recompute from OHLCV; every event uses only bars available at its close."""
    if version not in (VERSION, LEGACY_VERSION):raise ValueError("Versione figure non riconosciuta")
    modern=version==VERSION
    import grafico_4h as charts
    now = now or dt.datetime.now(dt.timezone.utc)
    label = data["timeframe"]
    seconds = FRAMES[label]
    bars = data["candles"]
    if len(bars) < 50 or len(bars) > 200:
        return {"schema": version, "stato": "STORICO_INSUFFICIENTE",
                "timeframe": label, "figure": [], "barre": len(bars)}
    timing = charts.temporal_consistency(data, now=now)
    if _forming:
        # The last Kraken row is uncommitted. Only geometry is evaluated on
        # this prefix; the real closed series and its clocks remain unchanged.
        partial = data["forming_candle"]
        observed = timing["observed"]
        if (version != VERSION or not _history or
                not isinstance(partial, dict) or set(partial) != {"time","open","high","low","close","volume"} or
                type(partial["time"]) is not int or
                partial["time"] != bars[-1]["time"] + seconds or
                not partial["time"] <= observed < partial["time"] + seconds):
            raise ValueError("Candela in formazione non attribuibile alla rilevazione")
        bars = [*bars, partial]
    previous = None
    for b in bars:
        t = b.get("time")
        vals = [b.get(k) for k in ("open", "high", "low", "close", "volume")]
        if (type(t) is not int or t % seconds
                or (previous is not None and t-previous != seconds)
                or any(type(v) not in (int, float) or not math.isfinite(v) for v in vals)
                or not (0 < vals[2] <= min(vals[0], vals[3]) <=
                        max(vals[0], vals[3]) <= vals[1] and vals[4] >= 0)):
            raise ValueError("Serie OHLCV discontinua o non verificabile")
        previous = t
    last = bars[-1]
    prev = bars[-2]
    o, h, l, c = (last[k] for k in ("open", "high", "low", "close"))
    spread = h-l
    body = abs(c-o)
    upper = h-max(o,c)
    lower = min(o,c)-l
    prior_volumes = [x["volume"] for x in bars[-21:-1]]
    avg = statistics.mean(prior_volumes)
    ratio = round(last["volume"]/avg, 4) if avg > 0 else None
    closes = [x["close"] for x in bars]
    prior_move = (closes[-2]-closes[-7])/closes[-7]
    trend = "SALITA" if prior_move > .008 else "DISCESA" if prior_move < -.008 else "LATERALE"
    levels = charts.structural_levels(bars[:-1])
    support = (levels.get("supports") or [{}])[0].get("price")
    resistance = (levels.get("resistances") or [{}])[0].get("price")
    ema20 = charts.ema_points(bars, 20)[-1]["value"]
    ema50 = charts.ema_points(bars, 50)[-1]["value"]
    figures = []
    closed = dt.datetime.fromtimestamp(last["time"]+seconds, dt.timezone.utc).isoformat(timespec="seconds")
    def add(kind, condition, invalidation, *, event_time=None, event_index=None,
            level=None, phases=None):
        # Shape is independent from interpretation. Context can contradict a
        # geometric figure, and a closed future candle is required to resolve it.
        direction = ("RIALZISTA" if kind in ("HAMMER_PIN_BAR", "POSSIBILE_MORNING_STAR",
                      "FALSA_ROTTURA_INFERIORE", "RETEST_DOPO_BREAKOUT", "DOPPIO_TEST_LIVELLO")
                     else "RIBASSISTA" if kind in ("SHOOTING_STAR", "FALSA_ROTTURA_SUPERIORE")
                     else "NEUTRA")
        index = len(bars)-1 if event_index is None else event_index
        if _forming and index != len(bars)-1:
            return  # an earlier CLOSED event is not a new provisional shape
        if modern:
            if kind=="ENGULFING":direction="RIALZISTA" if bars[index]["close"]>bars[index]["open"] else "RIBASSISTA"
            elif kind=="BREAKOUT_DA_VERIFICARE":direction="RIALZISTA"
            elif kind=="ROTTURA_RIBASSISTA_DA_VERIFICARE":direction="RIBASSISTA"
        # The event's causal context is frozen at its own closing candle.
        # Subsequent bars may resolve the event, never rewrite its context.
        if index == len(bars)-1:
            event_trend, event_support, event_resistance = trend, support, resistance
            event_ema20, event_ema50, event_ratio = ema20, ema50, ratio
            event_close = c
        else:
            prefix = bars[:index+1]
            prior_close = prefix[-2]["close"]
            event_move = (prior_close-prefix[-7]["close"])/prefix[-7]["close"]
            event_trend = ("SALITA" if event_move > .008 else
                           "DISCESA" if event_move < -.008 else "LATERALE")
            event_levels = charts.structural_levels(prefix[:-1])
            event_support = (event_levels.get("supports") or [{}])[0].get("price")
            event_resistance = (event_levels.get("resistances") or [{}])[0].get("price")
            event_ema20 = charts.ema_points(prefix, 20)[-1]["value"]
            event_ema50 = charts.ema_points(prefix, 50)[-1]["value"]
            event_avg = statistics.mean(x["volume"] for x in prefix[-21:-1])
            event_ratio = (round(prefix[-1]["volume"]/event_avg, 4)
                           if event_avg > 0 else None)
            event_close = prefix[-1]["close"]
        near = (event_support is not None and
                abs(event_close-event_support)/event_support <= .01
                if direction == "RIALZISTA" else
                event_resistance is not None and
                abs(event_close-event_resistance)/event_resistance <= .01
                if direction == "RIBASSISTA" else None)
        aligned = (event_trend == "DISCESA" if direction == "RIALZISTA"
                   else event_trend == "SALITA" if direction == "RIBASSISTA" else None)
        conflicts = []
        if direction != "NEUTRA" and not near:
            conflicts.append("NESSUN_LIVELLO_STRUTTURALE_VICINO_ENTRO_1_PERCENTO")
        if direction != "NEUTRA" and not aligned:
            conflicts.append("TREND_ANTECEDENTE_NON_COERENTE_CON_IPOTESI_INVERSIONE")
        if event_ratio is None:
            conflicts.append("VOLUME_RELATIVO_NON_VALUTABILE")
        elif event_ratio < 1:
            conflicts.append("VOLUME_INFERIORE_ALLA_MEDIA20")
        event = {"figura": kind, "forma_osservata": condition,
                 "stato": "IN_ATTESA_CONFERMA",
                 "evento_chiusura_utc": event_time or closed,
                 "criterio": condition, "invalidazione": invalidation,
                 "contesto": {"trend_antecedente": event_trend,
                             "direzione_ipotesi": direction,
                             "presso_livello_strutturale_1pct": near,
                             "volume_vs_media20": event_ratio,
                             "ema20": event_ema20, "ema50": event_ema50,
                             "supporto": event_support, "resistenza": event_resistance},
                 "conflitti": conflicts,
                 "conferme_mancanti": ["CHIUSURA_SUCCESSIVA_COERENTE"],
                 "fasi_utc": phases or [event_time or closed]}
        if level is not None:
            event["livello_testato"] = level
        if modern:
            first=max(0,index-(2 if kind=="POSSIBILE_MORNING_STAR" else 1 if kind=="ENGULFING" else 0))
            determining=set(range(first,index+1))
            for phase in event["fasi_utc"]:
                determining.update(j for j,bar in enumerate(bars[:index+1]) if dt.datetime.fromtimestamp(bar["time"]+seconds,dt.timezone.utc).isoformat(timespec="seconds")==phase)
            event["candele_determinanti"]=[dict(bars[j]) for j in sorted(determining)]
            event["contesto"]["range_evento"]=bars[index]["high"]-bars[index]["low"]
            event["contesto"]["range_mediano20_precedenti"]=statistics.median(v["high"]-v["low"] for v in bars[max(0,index-20):index])
            threshold=level if level is not None else (min(bars[j]["low"] for j in determining) if direction=="RIALZISTA" else max(bars[j]["high"] for j in determining))
            event["soglia_invalidazione"]=threshold if direction!="NEUTRA" else None
            event["soglia_reazione"]=(bars[index]["high"] if direction=="RIALZISTA" else bars[index]["low"]) if direction!="NEUTRA" else None
            if direction=="NEUTRA":
                event["stato"]="CONFIGURAZIONE_OSSERVATA"
                event["conferme_mancanti"]=[]
            elif kind in ("BREAKOUT_DA_VERIFICARE","ROTTURA_RIBASSISTA_DA_VERIFICARE","RETEST_DOPO_BREAKOUT"):
                event["conflitti"]=[v for v in event["conflitti"] if v!="TREND_ANTECEDENTE_NON_COERENTE_CON_IPOTESI_INVERSIONE"]
        # Follow only CLOSED candles strictly after the event. No future input
        # enters detection at the event's own timestamp.
        for later in bars[index+1:]:
            if modern:
                bullish=direction=="RIALZISTA"
                invalid=(later["close"]<event["soglia_invalidazione"] if bullish else later["close"]>event["soglia_invalidazione"]) if direction!="NEUTRA" else False
                reaction=(later["close"]>event["soglia_reazione"] if bullish else later["close"]<event["soglia_reazione"]) if direction!="NEUTRA" else False
            elif kind in ("HAMMER_PIN_BAR", "DOPPIO_TEST_LIVELLO", "RETEST_DOPO_BREAKOUT",
                        "FALSA_ROTTURA_INFERIORE", "POSSIBILE_MORNING_STAR"):
                invalid = later["close"] < (level if level is not None else bars[index]["low"])
                reaction = later["close"] > bars[index]["high"]
            elif kind in ("SHOOTING_STAR", "FALSA_ROTTURA_SUPERIORE"):
                invalid = later["close"] > (level if level is not None else bars[index]["high"])
                reaction = later["close"] < bars[index]["low"]
            else:
                invalid = False
                reaction = False
            if invalid or reaction:
                event["stato"] = "INVALIDATA" if invalid else "REAZIONE_CHIUSA_OSSERVATA"
                event["risoluzione_utc"] = dt.datetime.fromtimestamp(
                    later["time"]+seconds, dt.timezone.utc).isoformat(timespec="seconds")
                event["conferme_mancanti"] = [] if reaction else ["IPOTESI_INVALIDATA"]
                break
        if _forming:
            # Expected end is a boundary, NEVER the timestamp of a closure.
            # Do not expose a closed reaction, invalidation or confirmation
            # even if a provisional price crosses an earlier threshold.
            event["stato"] = "IN_FORMAZIONE"
            event.pop("evento_chiusura_utc")
            event["fasi_chiuse_utc"] = [t for t in event.pop("fasi_utc") if t != closed]
            event["candele_determinanti_chiuse"] = [
                b for b in event.pop("candele_determinanti") if b["time"] != last["time"]]
            event["contesto_provvisorio"] = event.pop("contesto")
            event["soglia_invalidazione_ipotetica"] = event.pop("soglia_invalidazione")
            event["soglia_reazione_ipotetica"] = event.pop("soglia_reazione")
            event["conferme_mancanti"] = ["CHIUSURA_CANDELA_IN_FORMAZIONE",
                                         "EVENTUALE_CONFERMA_SUCCESSIVA"]
            event.pop("risoluzione_utc", None)
        figures.append(event)
    if spread > 0:
        if body/spread <= .1:
            add("DOJI", "corpo/range <= 0.10", "Chiusura successiva oltre l'estremo opposto")
        if lower/spread >= .55 and upper/spread <= .18 and body/spread <= .35:
            add("HAMMER_PIN_BAR", "ombra inferiore/range >= 0.55", "Chiusura successiva sotto minimo")
        if upper/spread >= .55 and lower/spread <= .18 and body/spread <= .35:
            add("SHOOTING_STAR", "ombra superiore/range >= 0.55", "Chiusura successiva sopra massimo")
        if ((c-o)*(prev["close"]-prev["open"]) < 0 and
                min(o,c) <= min(prev["open"],prev["close"]) and
                max(o,c) >= max(prev["open"],prev["close"])):
            add("ENGULFING", "corpo attuale include corpo precedente, verso opposto",
                "Chiusura successiva oltre estremo opposto")
        ranges = [x["high"]-x["low"] for x in bars[-21:-1]]
        median = statistics.median(ranges)
        if median > 0 and spread >= 1.8*median:
            add("ESPANSIONE", "range >= 1.8 volte mediana precedente", "Rientro nel range precedente")
        if median > 0 and spread <= .5*median:
            add("COMPRESSIONE", "range <= 0.5 volte mediana precedente", "Espansione successiva")
        a,b=bars[-3],bars[-2]
        if (a["close"]<a["open"] and abs(b["close"]-b["open"])<=.35*(b["high"]-b["low"])
                and c>o and c>(a["open"]+a["close"])/2):
            add("POSSIBILE_MORNING_STAR", "ribasso, corpo piccolo, recupero sopra meta prima candela",
                "Chiusura sotto minimo della sequenza")
    # Level events use the PREVIOUS 20 bars, never the current bar to define the level.
    prior20=bars[-21:-1]
    hi=max(x["high"] for x in prior20)
    lo=min(x["low"] for x in prior20)
    if c > hi and prev["close"] <= hi:
        add("BREAKOUT_DA_VERIFICARE", "chiusura oltre massimo 20 barre precedenti",
            "Chiusura sotto livello superato", **({"level":hi} if modern else {}))
    if c < lo and prev["close"] >= lo:
        add("ROTTURA_RIBASSISTA_DA_VERIFICARE", "chiusura sotto minimo 20 barre precedenti",
            "Chiusura sopra livello violato", **({"level":lo} if modern else {}))
    if h > hi and c <= hi:
        add("FALSA_ROTTURA_SUPERIORE", "massimo oltre livello e chiusura rientrata",
            "Nuova chiusura sopra livello", **({"level":hi} if modern else {}))
    if l < lo and c >= lo:
        add("FALSA_ROTTURA_INFERIORE", "minimo sotto livello e chiusura rientrata",
            "Nuova chiusura sotto livello", **({"level":lo} if modern else {}))
    # A retest needs an earlier closed breakout, followed by a distinct closed bar.
    for j in range(max(21,len(bars)-6),len(bars)-1):
        prior=bars[j-20:j]
        level=max(x["high"] for x in prior)
        breakout=bars[j]
        if breakout["close"] <= level:
            continue
        if (level*.997 <= l <= level*1.003 and c >= level
                and all(x["close"] >= level for x in bars[j+1:])):
            add("RETEST_DOPO_BREAKOUT", "breakout precedente e test entro 0.3% su candela distinta",
                "Chiusura sotto livello del breakout", level=level,
                phases=[dt.datetime.fromtimestamp(breakout["time"]+seconds, dt.timezone.utc).isoformat(timespec="seconds"),
                        closed])
            break
    # A double test is two separate closed lows near a PRIOR level, without a close below it.
    if len(bars)>=27:
        level=min(x["low"] for x in bars[-27:-7])
        touches=[(i,x) for i,x in enumerate(bars[-7:], start=len(bars)-7)
                 if abs(x["low"]-level)/level <= .003 and x["close"] >= level]
        found = None
        for first_idx, first in touches:
            for second_idx, second in touches:
                if second_idx-first_idx < 2:
                    continue
                between = bars[first_idx+1:second_idx]
                # Require a CLOSED rebound >= 0.6%, not repeated sideways wicks.
                if (between and max(x["close"] for x in between) >= level*1.006
                        and all(x["close"] >= level for x in bars[first_idx:second_idx+1])):
                    found = (first_idx, second_idx)
                    break
            if found:
                break
        if found:
            a,b=found
            utc=lambda i: dt.datetime.fromtimestamp(
                bars[i]["time"]+seconds, dt.timezone.utc).isoformat(timespec="seconds")
            add("DOPPIO_TEST_LIVELLO", "due test entro 0.3%, reazione chiusa >= 0.6% tra i test",
                "Chiusura sotto livello", event_time=utc(b), event_index=b,
                level=level, phases=[utc(a),utc(b)])
    if not _history:
        # Historical shapes are detected at their own close, then resolved
        # using only subsequent closed bars, never the other way around.
        for index in range(max(50, len(bars)-5), len(bars)-1):
            prefix = bars[:index+1]
            event_end = dt.datetime.fromtimestamp(
                prefix[-1]["time"]+seconds, dt.timezone.utc).isoformat(timespec="seconds")
            earlier = recognize(dict(data, candles=prefix,
                closed_at_utc=event_end, observed_utc=event_end),
                now=dt.datetime.fromisoformat(event_end), _history=True, version=version)
            for old in earlier["figure"]:
                if modern and (old["contesto"]["direzione_ipotesi"]=="NEUTRA" or old["figura"] in ("DOPPIO_TEST_LIVELLO","RETEST_DOPO_BREAKOUT")):continue
                if not modern and old["figura"] not in ("HAMMER_PIN_BAR", "SHOOTING_STAR",
                                        "POSSIBILE_MORNING_STAR", "FALSA_ROTTURA_INFERIORE",
                                        "FALSA_ROTTURA_SUPERIORE"):
                    continue
                event = dict(old)
                for later in bars[index+1:]:
                    bullish = old["figura"] in ("HAMMER_PIN_BAR", "POSSIBILE_MORNING_STAR",
                                                 "FALSA_ROTTURA_INFERIORE")
                    invalid = (later["close"] < prefix[-1]["low"] if bullish
                               else later["close"] > prefix[-1]["high"])
                    reaction = (later["close"] > prefix[-1]["high"] if bullish
                                else later["close"] < prefix[-1]["low"])
                    if modern:
                        bullish=old["contesto"]["direzione_ipotesi"]=="RIALZISTA"
                        invalid=later["close"]<old["soglia_invalidazione"] if bullish else later["close"]>old["soglia_invalidazione"]
                        reaction=later["close"]>old["soglia_reazione"] if bullish else later["close"]<old["soglia_reazione"]
                    if invalid or reaction:
                        event["stato"] = "INVALIDATA" if invalid else "REAZIONE_CHIUSA_OSSERVATA"
                        event["risoluzione_utc"] = dt.datetime.fromtimestamp(
                            later["time"]+seconds, dt.timezone.utc).isoformat(timespec="seconds")
                        event["conferme_mancanti"] = [] if reaction else ["IPOTESI_INVALIDATA"]
                        break
                figures.append(event)
    if _forming:
        return {"schema": "kdd11-formazione-v001", "stato": "IN_FORMAZIONE",
                "timeframe": label, "coppia": data.get("pair"), "pair_key": data.get("pair_key"),
                "rilevazione_utc": data["observed_utc"], "fonte": data.get("source"),
                "chiusura_precedente_utc": data["closed_at_utc"],
                "fine_intervallo_prevista_utc": closed, "candela": dict(last),
                "figure": figures,
                "limite": "Campione OHLCV non chiuso alla rilevazione; geometria, volume, EMA e soglie provvisori. Nessuna conferma o invalidazione chiusa."}
    return {"schema": version, "stato": "AGGIORNATO" if timing["fresh"] else "SCADUTO",
            "timeframe": label, "coppia": data.get("pair"), "pair_key": data.get("pair_key"),
            "chiusura_utc": closed, "rilevazione_utc": data["observed_utc"],
            "fonte": data.get("source", "Kraken Spot OHLC"),
            "barre": len(bars), "trend_precedente": trend,
            "volume_vs_media20": ratio, "ema20": ema20, "ema50": ema50,
            "supporto_precedente": support, "resistenza_precedente": resistance,
            "figure": figures if modern else figures[-8:], "limite": "Configurazioni descrittive; conferma successiva non presunta"}


def forming(data):
    """Same recognizer; preserve separate provenance and never pretend closure."""
    if "forming_candle" not in data:
        return None
    if len(data["candles"]) < 50:
        return None
    acquired = dt.datetime.fromisoformat(data["observed_utc"].replace("Z", "+00:00"))
    return recognize(data, now=acquired, _history=True, _forming=True)


def verify_forming(data, saved):
    """Recompute at original observation. The expired interval stays provisional."""
    if not isinstance(saved, dict) or not isinstance(saved.get("candela"), dict):
        raise ValueError("Formazione non strutturata")
    expected = forming(dict(data, forming_candle=saved["candela"]))
    if expected is None or expected != saved:
        raise ValueError("Formazione non coerente con OHLCV originale")
    return expected


def forming_at_read(saved, now):
    if saved is None:
        return {"stato": "NON_ACQUISITA"}
    end = dt.datetime.fromisoformat(saved["fine_intervallo_prevista_utc"])
    return {"stato": "CAMPIONE_PROVVISORIO_DATATO" if now < end else "CAMPIONE_PROVVISORIO_STORICO",
            "osservazione": saved,
            "limite": "Non rivalutabile come chiusura; nuova osservazione necessaria."}


def compare_context(frames):
    """Four-frame comparison with explicit current-vs-historical validity.

    A stored figure's AGGIORNATO is a *source-time* label, not permission
    to use it as a current observation. Missing legacy frame states fail closed.
    """
    current, historical, coverage, closings = {}, {}, {}, {}
    for label in FRAMES:
        frame = frames.get(label) or {}
        evidence = frame.get("figure_candlestick") or {}
        state = frame.get("stato", "NON_DISPONIBILE")
        trend = evidence.get("trend_precedente")
        valid_trend = trend if trend in ("SALITA", "DISCESA", "LATERALE") else None
        closings[label] = evidence.get("chiusura_utc") or frame.get("chiusura_utc")
        historical[label] = valid_trend or "NON_DISPONIBILE"
        fresh = state == "AGGIORNATO" and evidence.get("stato") == "AGGIORNATO"
        coverage[label] = "AGGIORNATO" if fresh and valid_trend else (
            "SCADUTO" if state == "SCADUTO" or evidence.get("stato") == "SCADUTO"
            else "NON_DISPONIBILE")
        current[label] = valid_trend if coverage[label] == "AGGIORNATO" else "NON_VALUTABILE"
    # Four current frames are required; otherwise false would conflate
    # absence of evidence with a verified absence of contradiction.
    evaluable = all(coverage[k] == "AGGIORNATO" for k in FRAMES)
    higher = [current[k] for k in ("4H", "1D") if current[k] in ("SALITA", "DISCESA")]
    lower = [current[k] for k in ("15m", "1H") if current[k] in ("SALITA", "DISCESA")]
    conflict = (bool(higher and lower and any(a != b for a in higher for b in lower))
                if evaluable else None)
    return {"schema": LEGACY_VERSION, "stato_confronto": "VALUTABILE" if evaluable else "NON_VALUTABILE",
            "trend_per_timeframe": current,
            "trend_storici_per_timeframe": historical,
            "copertura_per_timeframe": coverage,
            "chiusure_utc": closings,
            "contraddizione_alto_basso": conflict,
            "limite": ("Confronto descrittivo tra chiusure diverse"
                       if evaluable else "Dati scaduti o insufficienti; nessun confronto attuale")}
