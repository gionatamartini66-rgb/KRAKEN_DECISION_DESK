"""Osservazione multi-coppia spot Kraken: EUR, USD, USDC soltanto.

Raggruppa mercati dello stesso token, mantenendo distinti:
- volume aggregato su Kraken nelle quote incluse, solo per scoperta;
- volume/spread della coppia specifica per l'operatività;
- conversione indicativa di USD/USDC in EUR a prezzi mid pubblici.
Non verifica la negoziabilità sul conto dell'utente e non calcola fee reali.
"""
from collections import defaultdict

QUOTES = {"EUR", "USD", "USDC"}
ANALYSIS_QUOTES = ("USDC", "USD", "EUR")
EXCLUDE_BASE = {
    "EUR", "USD", "GBP", "JPY", "CHF", "CAD", "AUD", "NZD", "SGD",
    "USDC", "USDT", "EURC", "DAI", "RLUSD", "PYUSD", "ZCHF",
    "EUROP", "USDG", "EURQ", "USD1", "USDE",
    # L'area di ricerca e' il mercato crypto, non esposizione al prezzo dell'oro.
    # Prodotti tokenizzati gold/commodities restano fuori dal radar spot.
    "PAXG", "XAUT",
}
ALIASES = {"XBT": "BTC", "XXBT": "BTC", "XDG": "DOGE", "XXDG": "DOGE"}


def canonical_base(value):
    return ALIASES.get(value, value)


def canonical_market_identity(base, quote):
    """Identity of a native book after only documented Kraken aliases."""
    return canonical_base(base), quote


def market_identity_conflicts(pairs):
    """Count catalogue identities before any ticker/FX/volume filter."""
    owners=defaultdict(list)
    for key,meta in pairs.items():
        if (not isinstance(meta,dict) or meta.get("status")!="online"
                or not isinstance(key,str) or ".d" in key.lower()):
            continue
        name=meta.get("wsname")
        if not isinstance(name,str) or name.count("/")!=1:
            continue
        base,quote=name.split("/")
        owners[canonical_market_identity(base.upper(),quote)].append(key)
    return {identity for identity,keys in owners.items() if len(keys)>1}


def num(value):
    try:
        n = float(value)
        return n if n > 0 and n < float("inf") else 0.0
    except (TypeError, ValueError, OverflowError):
        return 0.0


def ticker_mid(ticker):
    if not ticker:
        return None
    bid = num((ticker.get("b") or [0])[0])
    ask = num((ticker.get("a") or [0])[0])
    return (bid + ask) / 2 if 0 < bid <= ask else None


def eur_per_quote(pairs, tickers):
    """Richiediamo cambi diretti Kraken; niente ipotesi di parità per USDC."""
    rates = {"EUR": {"eur": 1.0, "source": "EUR"}}
    conflicts=market_identity_conflicts(pairs)
    for key, meta in pairs.items():
        if (not isinstance(meta,dict) or meta.get("status") != "online"
                or not isinstance(key,str) or ".d" in key.lower()):
            continue
        w = meta.get("wsname", "")
        if not isinstance(w,str) or w.count("/")!=1 or canonical_market_identity(*w.split("/")) in conflicts:
            continue
        ticker = tickers.get(key)
        mid = ticker_mid(ticker)
        if not mid:
            continue
        if w == "EUR/USD":
            rates["USD"] = {"eur": 1.0 / mid, "source": w}
        elif w == "USD/EUR":
            rates["USD"] = {"eur": mid, "source": w}
        elif w == "USDC/EUR":
            rates["USDC"] = {"eur": mid, "source": w}
        elif w == "EUR/USDC":
            rates["USDC"] = {"eur": 1.0 / mid, "source": w}
        elif w == "EURC/EUR":
            rates["EURC"] = {"eur": mid, "source": w}
        elif w == "EUR/EURC":
            rates["EURC"] = {"eur": 1.0 / mid, "source": w}
    return rates


def analysis_reference(options, *, min_vol=None, max_spread=None):
    """Select an actual native series, never a fabricated synthetic REST key.

    Scanner quality filters take precedence over currency preference. Without
    eligible rows retain the most liquid observed row (exploratory evidence).
    The portfolio can use the same observed selection, or the quote order
    when only a verified instrument catalogue is available.
    """
    if not options:
        return None
    if min_vol is None or max_spread is None:
        return min(options, key=lambda p: ANALYSIS_QUOTES.index(p["quote"]))
    good = [p for p in options if p["spread_pct"] <= max_spread
            and p["volume_24h_eur_stimato"] is not None
            and p["volume_24h_eur_stimato"] >= min_vol]
    if good:
        return min(good, key=lambda p: (ANALYSIS_QUOTES.index(p["quote"]),
                    -p["volume_24h_eur_stimato"], p["spread_pct"]))
    spread_ok = [p for p in options if p["spread_pct"] <= max_spread]
    return min(spread_ok or options,
               key=lambda p: (p["volume_24h_eur_stimato"] is None,
                              -(p["volume_24h_eur_stimato"] or 0), p["spread_pct"],
                              ANALYSIS_QUOTES.index(p["quote"])))


def usdc_route(options, native_usdc, fx_by_quote):
    """Observed route candidates; cross rates are estimates, not Pro listings."""
    by_quote = defaultdict(list)
    for row in options:
        by_quote[row["quote"]].append(row)
    if len(native_usdc) > 1 or len(by_quote["USDC"]) > 1:
        return {"tipo": "NON_VERIFICABILE", "motivo": "Identita USDC ambigua"}
    if len(by_quote["USDC"]) == 1:
        row = by_quote["USDC"][0]
        return {"tipo": "NATIVA", "coppia_operativa": row["pair"],
                "mercati_sottostanti": [row["pair"]],
                "pair_keys": [row["pair_key"]],
                "bid_usdc": row["bid"], "ask_usdc": row["ask"],
                "spread_pct": row["spread_pct"], "accesso_conto": "NON_VERIFICATO"}
    if native_usdc:
        return {"tipo": "NON_VERIFICABILE", "motivo": "Coppia USDC nativa senza ticker valido"}
    for quote in ("USD", "EUR"):
        if len(by_quote[quote]) != 1 or len(fx_by_quote.get(quote, [])) != 1:
            continue
        row = by_quote[quote][0]
        key, name, bid, ask = fx_by_quote[quote][0]
        if not 0 < bid <= ask:
            continue
        if name.startswith(quote+"/"):
            bid, ask = 1/ask, 1/bid
        cross_bid, cross_ask = row["bid"]/ask, row["ask"]/bid
        if not 0 < cross_bid <= cross_ask < float("inf"):
            continue
        return {"tipo": "PERCORSO_INCROCIATO_NON_ATTESTATO_PRO",
                "coppia_operativa": row["pair"].split("/")[0]+"/USDC",
                "mercati_sottostanti": [row["pair"], name],
                "pair_keys": [row["pair_key"], key],
                "bid_usdc": cross_bid, "ask_usdc": cross_ask,
                "spread_pct": 200*(cross_ask-cross_bid)/(cross_ask+cross_bid),
                "accesso_conto": "NON_VERIFICATO",
                "limite": "Stima da due ticker nativi; non prova listing sintetico, routing Kraken o fill"}
    return {"tipo": "NON_DISPONIBILE", "motivo": "Percorso USDC non osservabile"}


def operational_route_id(route):
    import hashlib,json
    identity=[route["modello"],route["coppia_operativa"],route["pair_keys"],route["mercati_sottostanti"]]
    return hashlib.sha256(json.dumps(identity,separators=(",",":"),ensure_ascii=True).encode()).hexdigest()


def operational_routes(options, native_usdc, fx_by_quote, pairs, conflicts=None):
    """Enumerate independently observed legs, not individual Kraken Pro access."""
    out=[]
    conflicts=market_identity_conflicts(pairs) if conflicts is None else conflicts
    def add(route, model):
        keys=route["pair_keys"]
        route=dict(route,modello=model)
        out.append(dict(route, percorso_id=operational_route_id(route),
            accesso_conto="NON_VERIFICATO",
            listing_pro="NON_ATTESTATO_NATIVA_PRESENTE" if model=="SINTETICO_PRO_IPOTETICO" and native_usdc else "NON_ATTESTATO",
            fonte_condizioni="https://support.kraken.com/articles/synthetic-pairs" if model=="SINTETICO_PRO_IPOTETICO" else "Kraken AssetPairs pubblico",
            condizioni=[{k:pairs[key][k] for k in ("ordermin","costmin","lot_decimals","pair_decimals","tick_size","fees","fees_maker") if k in pairs[key]} for key in keys]))
    for row in options:
        quote=row["quote"]
        if quote=="USDC":
            route=usdc_route([row],native_usdc,fx_by_quote)
            if route.get("tipo")=="NATIVA":add(route,"NATIVO")
        else:
            for fx in fx_by_quote.get(quote,[]):
                if canonical_market_identity(*fx[1].split("/")) in conflicts:continue
                route=usdc_route([row],[],{quote:[fx]})
                if route.get("tipo")=="PERCORSO_INCROCIATO_NON_ATTESTATO_PRO":
                    add(route,"MANUALE_DUE_GAMBE")
                    add(route,"SINTETICO_PRO_IPOTETICO")
    return out


def route_catalog(pairs, tickers):
    """Index native and FX identities once per refresh, before ticker filtering."""
    native = defaultdict(list)
    fx = defaultdict(list)
    for key, meta in pairs.items():
        if (not isinstance(meta, dict) or meta.get("status") != "online"
                or ".d" in key.lower()):
            continue
        name = meta.get("wsname")
        if not isinstance(name, str) or name.count("/") != 1:
            continue
        base, quote = name.split("/")
        token = ALIASES.get(base, base)
        if quote == "USDC" and token not in EXCLUDE_BASE:
            native[token].append(key)
        for common in ("USD", "EUR"):
            if name not in ("USDC/"+common, common+"/USDC"):
                continue
            t = tickers.get(key) or {}
            bid = num((t.get("b") or [0])[0])
            ask = num((t.get("a") or [0])[0])
            fx[common].append((key, name, bid, ask))
    return native, fx


def checked_depth(raw, key, pair, catalog):
    """Exact catalogue-bound Depth result; no first-entry fallback."""
    meta=catalog.get(key)
    if not isinstance(meta,dict) or meta.get("pair")!=pair or not isinstance(raw,dict):
        raise ValueError("Identita Depth non verificata")
    allowed={key}
    if meta.get("altname"):
        allowed.add(meta["altname"])
    if len(raw)!=1 or next(iter(raw)) not in allowed:
        raise ValueError("Risposta Depth di un altro mercato")
    book=next(iter(raw.values()))
    if not isinstance(book,dict):
        raise ValueError("Depth non strutturata")
    return book


def assemble(pairs, tickers, min_vol=500000, max_spread=0.8, *, include_unvalued=False):
    """Ritorna token→riga osservata e tassi. Somma solo coppie spot distinte."""
    rates = eur_per_quote(pairs, tickers)
    groups = defaultdict(list)
    # Match the 4TF rule: a canonical token with a conflicting permitted
    # native quote has no unambiguous analysis reference, even if one of the
    # colliding tickers is missing. Other assets remain usable.
    conflicts=market_identity_conflicts(pairs)
    ambiguous_tokens={base for base,quote in conflicts if quote in QUOTES}
    for key, meta in pairs.items():
        if not isinstance(meta,dict):
            continue
        if meta.get("status") != "online" or ".d" in key.lower():
            continue
        name = meta.get("wsname", "")
        if not isinstance(name,str) or name.count("/") != 1:
            continue
        base, quote = name.split("/")
        base = canonical_base(base.upper())
        if quote not in QUOTES or base in EXCLUDE_BASE or base == quote or base in ambiguous_tokens:
            continue
        rate = rates.get(quote)
        t = tickers.get(key)
        if not t or (not rate and not include_unvalued):
            continue
        price = num((t.get("c") or [0])[0])
        opening = num(t.get("o"))
        ask = num((t.get("a") or [0])[0])
        bid = num((t.get("b") or [0])[0])
        if not min(price, opening, ask, bid) or ask < bid:
            continue
        mid = (ask + bid) / 2
        spread = 100 * (ask - bid) / mid
        volume_base_24h = num((t.get("v") or [0, 0])[-1])
        volume_eur = price * volume_base_24h * rate["eur"] if rate else None
        groups[base].append({
            "token": base, "pair": name, "pair_key": key,
            "quote": quote, "prezzo_quote": price,
            "prezzo_eur": price * rate["eur"] if rate else None,
            "eur_per_quote": rate["eur"] if rate else None, "conversione_fonte": rate["source"] if rate else None,
            "volume_base_24h": volume_base_24h, "osservabilita": "OSSERVATO",
            "negoziabilita_conto": "NON_VERIFICATA",
            "valorizzazione_eur": "OSSERVATA" if rate else "CAMBIO_ASSENTE",
            "var_oggi_utc_pct": 100 * (price / opening - 1),
            "volume_24h_eur_stimato": volume_eur,
            "spread_pct": spread, "bid": bid, "ask": ask,
            "costo_min_quote": num(meta.get("costmin")),
            "quantita_min": num(meta.get("ordermin")),
        })
    result = {}
    native_usdc, fx_by_quote = route_catalog(pairs, tickers)
    for token, options in groups.items():
        primary = analysis_reference(options, min_vol=min_vol, max_spread=max_spread)
        ordered = sorted(options, key=lambda p: (p["volume_24h_eur_stimato"] is None, -(p["volume_24h_eur_stimato"] or 0)))
        x = dict(primary)
        x["percorso_usdc"] = usdc_route(options, native_usdc[token], fx_by_quote)
        x["volume_token_kraken_eur_stimato"] = sum(p["volume_24h_eur_stimato"] or 0 for p in options) if any(p["volume_24h_eur_stimato"] is not None for p in options) else None
        x["percorso_usdc_alternative"] = operational_routes(options, native_usdc[token], fx_by_quote, pairs, conflicts)
        x["n_coppie"] = len(options)
        x["alternative"] = [
            {"pair": p["pair"], "quote": p["quote"],
             "volume_eur_stimato": p["volume_24h_eur_stimato"],
             "spread_pct": p["spread_pct"], "prezzo_quote": p["prezzo_quote"],
             "eur_per_quote": p["eur_per_quote"],
             "pair_key": p["pair_key"]}
            for p in ordered
        ]
        result[token] = x
    return result, rates



def review_market_observation(markets, rates, observed_utc, snapshot_utc):
    """Public mark catalogue from the existing AssetPairs/Ticker acquisition."""
    rows=[]
    for token, market in sorted(markets.items()):
        for opt in market.get("alternative", []):
            quote=opt["quote"]
            if quote not in rates:continue
            rows.append({"token":token, "pair":opt["pair"], "pair_key":opt["pair_key"],
                         "quote":quote, "prezzo_quote":str(opt["prezzo_quote"]),
                         "eur_per_quote":str(rates[quote]["eur"]),
                         "conversione_fonte":rates[quote]["source"]})
    return {"schema":"KDD_MARKET_REVIEW_V1","osservato_utc":observed_utc,
            "rilevazione_utc":snapshot_utc,"righe":rows,
            "fx":{k:{"eur":str(v["eur"]),"source":v["source"]} for k,v in rates.items()}}


def coverage(pairs, tickers, markets):
    """Whole public AssetPairs/Ticker census, no private trading eligibility.

    Counts are not OHLC analyzed. Explanations reconcile why catalogued
    pairs did not become a valid single-token search row.
    """
    numbers={'assetpairs_totale':len(pairs),'coppie_online':0,
             'coppie_spot_quote_consentite':0,'coppie_ticker_presenti':0,
             'coppie_ticker_valide':0,'token_mercati_convertiti':len(markets),
             'coppie_convertite':sum(x['n_coppie'] for x in markets.values())}
    excluded={}
    names=defaultdict(list)
    conflicts=market_identity_conflicts(pairs)
    ambiguous_tokens={base for base,quote in conflicts if quote in QUOTES}
    for key,meta in pairs.items():
        if not isinstance(meta,dict) or meta.get('status')!='online':
            excluded['NON_ONLINE']=excluded.get('NON_ONLINE',0)+1;continue
        numbers['coppie_online']+=1
        wsname=meta.get('wsname')
        if not isinstance(wsname,str) or wsname.count('/')!=1 or '.d' in key.lower():
            excluded['IDENTITA_O_MERCATO_NON_SPOT']=excluded.get('IDENTITA_O_MERCATO_NON_SPOT',0)+1;continue
        base,quote=wsname.split('/')
        base=canonical_base(base.upper())
        names[canonical_market_identity(base,quote)].append(key)
        if quote not in QUOTES or base in EXCLUDE_BASE or base==quote:
            excluded['QUOTE_O_ASSET_ESCLUSO']=excluded.get('QUOTE_O_ASSET_ESCLUSO',0)+1;continue
        numbers['coppie_spot_quote_consentite']+=1
        if base in ambiguous_tokens:
            excluded['IDENTITA_CANONICA_AMBIGUA']=excluded.get('IDENTITA_CANONICA_AMBIGUA',0)+1;continue
        row=tickers.get(key)
        if not isinstance(row,dict):
            excluded['TICKER_ASSENTE']=excluded.get('TICKER_ASSENTE',0)+1;continue
        numbers['coppie_ticker_presenti']+=1
        bid=num((row.get('b') or [0])[0])
        ask=num((row.get('a') or [0])[0])
        close=num((row.get('c') or [0])[0])
        opening=num(row.get('o'))
        if not min(bid,ask,close,opening) or ask<bid:
            excluded['TICKER_INCOERENTE']=excluded.get('TICKER_INCOERENTE',0)+1;continue
        numbers['coppie_ticker_valide']+=1
    numbers['coppie_identita_ambigua']=sum(len(keys) for keys in names.values() if len(keys)>1)
    numbers['motivi_esclusione_catalogo']=excluded
    numbers['limite']='Censimento ticker pubblico Kraken; la negoziabilita sul conto e i limiti SEE per ogni asset non sono attestati'
    return numbers
