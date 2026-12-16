"""KDD-27 — independent source-family adapters over the existing KDD producers.

All frequencies here are UNAPPROVED G0 experimental candidates. Importing or
configuring the registry never installs Android jobs. Coverage, TTL and
producer budgets remain separate: a prior sample can be historical, not fresh.
No adapter buys, sells, sends an order or publishes a GPT dossier.
"""
from __future__ import annotations
import datetime as dt
import time
from collections import OrderedDict

UTC = dt.timezone.utc
# name, seconds profile A, seconds B, consumer TTL, max producer calls,
# source dependencies. This is NOT an exchange/provider rate-limit assertion.
_FAMILIES = (
 ("wallet_spot",3600,1800,1800,1,()),
 ("market_catalog",3600,1800,1800,2,()),
 ("scanner",21600,10800,3600,24,("market_catalog",)),
 ("portfolio_4tf",21600,10800,7200,80,("market_catalog","wallet_spot")),
 ("spot_book",7200,3600,300,12,("market_catalog","wallet_spot")),
 ("spot_trades",7200,3600,300,12,("market_catalog","wallet_spot")),
 ("binance_catalog",21600,21600,21600,1,()),
 ("binance_spot",7200,3600,900,12,("market_catalog","wallet_spot","binance_catalog")),
 ("futures_public",7200,3600,900,22,()),
 ("fundamentals",43200,21600,86400,9,("market_catalog","wallet_spot","portfolio_4tf")),
 ("primary_events",43200,21600,86400,8,("fundamentals","market_catalog")),
 ("network_defi",43200,21600,86400,48,("wallet_spot","fundamentals")),
 ("macro_context",43200,21600,86400,5,()),
 ("decision_review",21600,10800,86400,8,()),
)
# A provider pause blocks only families actually querying that provider.
# This maps network paths, not a claim of complete provider coverage.
FAMILY_PROVIDERS = {
 "wallet_spot":("kraken",), "market_catalog":("kraken",),
 "scanner":("kraken",), "portfolio_4tf":("kraken",),
 "spot_book":("kraken",),"spot_trades":("kraken",),
 "binance_catalog":("binance",), "binance_spot":("binance",),"futures_public":("kraken",),
 "fundamentals":("coingecko","github"),
 "primary_events":("github",), "network_defi":("defillama",),
 "macro_context":("coingecko",), "decision_review":("kraken",)
}

TRIAL_PERIODS = {
 "wallet_spot":1200,"market_catalog":600,"scanner":3600,
 "portfolio_4tf":900,"spot_book":1800,"spot_trades":1800,
 "binance_catalog":10800,"binance_spot":900,"futures_public":600,
 "fundamentals":10800,"primary_events":3600,"network_defi":10800,
 "macro_context":3600,"decision_review":10800,
}

SPECS = OrderedDict((name,dict(
    name=name,intervals={"A":a,"B":b,"C":TRIAL_PERIODS[name]},ttl_s=ttl,
    producer_budget_calls=calls,dependencies=dependencies,
    approved=False,
)) for name,a,b,ttl,calls,dependencies in _FAMILIES)


# When both jobs are due, scan before 4TF. Scanner is optional input:
# absence or expiry never prevents observing the existing holdings.
SPECS["portfolio_4tf"]["optional_ordering_dependencies"]=("scanner",)
# No A/B/C interval by default: only explicit later Futures authorization and period.
SPECS["futures_account"] = dict(name="futures_account", intervals={}, ttl_s=900,
    producer_budget_calls=5, dependencies=(), approved=False, private_futures=True)
SPECS["futures_account_history"] = dict(name="futures_account_history", intervals={}, ttl_s=86400,
    producer_budget_calls=2, dependencies=(), approved=False, private_futures=True)
FAMILY_PROVIDERS.update(futures_account=("kraken",), futures_account_history=("kraken",))


class MissingSource(RuntimeError):
    """Required source absent/stale; never fabricate a zero observation."""


class ProducerBudget(RuntimeError):
    """Actual per-family request ceiling. This is not a provider quota."""


def stamped(value):
    try:
        t=dt.datetime.fromisoformat(value)
        if t.tzinfo is None:
            return None
        return t.astimezone(UTC)
    except (ValueError, TypeError, OverflowError):
        return None


def source(store, family, now, *, require_fresh=True):
    if family not in SPECS:
        raise ValueError("Unknown family")
    previous=store.latest(family,observed_only=True)
    if previous is None:
        raise MissingSource("FONTE_ASSENTE:"+family)
    observed=stamped(previous["observed_at"])
    age=(now-observed).total_seconds() if observed is not None else float("inf")
    if age < -120 or (require_fresh and age > SPECS[family]["ttl_s"]):
        raise MissingSource("FONTE_SCADUTA:"+family)
    if previous.get("state") not in (None,"OSSERVATO"):
        raise MissingSource("FONTE_NON_OSSERVATA:"+family)
    return previous["payload"]


class BoundCalls:
    """Counts calls regardless of response, and stops before exceeding the G0 ceiling."""
    def __init__(self, supplier, ceiling):
        self.supplier=supplier
        self.ceiling=ceiling
        self.calls=0
    def __call__(self,*args,**kwargs):
        if self.calls >= self.ceiling:
            raise ProducerBudget("FAMILY_CALL_CEILING")
        self.calls+=1
        return self.supplier(*args,**kwargs)


def _clock(now):
    return now.astimezone(UTC)


def _periodic_4tf_cache(store,previous,cursor,now,active_keys):
    """Reuse exact immutable archived frames, even after a candidate leaves.
    Cursor contains references only; observations remain intact indefinitely.
    A cached series is never marked current here; the OHLC reader revalidates it.
    """
    import json,zlib
    from scripts import kdd27_runtime as rt
    refs=dict((cursor or {}).get("frame_refs") or {})
    if previous:
        for row in previous["payload"].get("posizioni",[])+previous["payload"].get("candidati",[]):
            for label,frame in row.get("timeframe",{}).items():
                if frame.get("stato")!="AGGIORNATO" or not row.get("pair_key"):continue
                key=row["pair_key"]+"|"+label
                old=refs.get(key,{})
                if (frame.get("chiusura_utc",""),frame.get("rilevazione_utc",""))>(old.get("close",""),old.get("observed","")) or key not in refs:
                    refs[key]={"id":previous["observation_id"],"sha256":previous["sha256"],
                               "close":frame.get("chiusura_utc"),"observed":frame.get("rilevazione_utc")}
    refs={key:ref for key,ref in refs.items() if isinstance(ref,dict)
          and stamped(ref.get("close")) is not None
          and -120<=(now-stamped(ref["close"])).total_seconds()<=172800}
    frames={}; loaded={}
    if previous:
        loaded[previous["observation_id"]]={(row.get("pair_key"),label):frame
            for row in previous["payload"].get("posizioni",[])+previous["payload"].get("candidati",[])
            for label,frame in row.get("timeframe",{}).items() if frame.get("stato")=="AGGIORNATO"}
    with store.connection() as c:
        for key,ref in refs.items():
            pair,label=key.rsplit("|",1)
            if pair not in active_keys:continue
            oid=ref["id"]
            if oid not in loaded:
                row=c.execute("SELECT family,sha256,payload_z,state FROM observations WHERE observation_id=?",(oid,)).fetchone()
                if not row or row[0]!="portfolio_4tf" or row[1]!=ref["sha256"] or row[3]!="OSSERVATO":
                    raise ValueError("4TF_ARCHIVE_REFERENCE_INVALID")
                raw=zlib.decompress(row[2])
                if rt.sha(raw)!=row[1]:raise ValueError("4TF_ARCHIVE_DIGEST_INVALID")
                payload=json.loads(raw);loaded[oid]={}
                for entry in payload.get("posizioni",[])+payload.get("candidati",[]):
                    for tf,frame in entry.get("timeframe",{}).items():
                        if frame.get("stato")=="AGGIORNATO":
                            loaded[oid][(entry.get("pair_key"),tf)]=frame
            frame=loaded[oid].get((pair,label))
            if not frame or frame.get("chiusura_utc")!=ref["close"]:
                raise ValueError("4TF_ARCHIVE_FRAME_INVALID")
            frames[(pair,label)]=frame
    return frames,refs


def collect(store, family, now=None, *, overrides=None):
    """Real source producer; accepts bounded in-memory fixture hooks in CI.

    Missing dependencies produce explicit NON_ACQUISITO records with zero API
    calls. Reuse from SQLite is verified at the time of consumption.
    """
    if family not in SPECS:
        raise ValueError("Unknown source family")
    now = _clock(now or dt.datetime.now(UTC))
    overrides=overrides or {}
    import decision_desk as desk
    import mercati_spot as multi
    spec=SPECS[family]
    deps={}
    try:
        for dep in spec["dependencies"]:
            try:
                deps[dep]=source(store,dep,now,require_fresh=dep!="wallet_spot")
            except MissingSource:
                if dep!="wallet_spot":raise
                # Existing locally registered identities only; no new private API.
                registered=desk.load("portafoglio.json",{})
                rows=registered.get("posizioni") if isinstance(registered,dict) else None
                if not isinstance(rows,list):raise
                deps[dep]={"wallet":{"posizioni":[{"token":r.get("token")} for r in rows if isinstance(r,dict)]},
                           "roster_origin":"REGISTRO_LOCALE_NON_AGGIORNATO",
                           "roster_osservato_utc":registered.get("data_ora_saldo_privato_utc")}
    except MissingSource as exc:
        return {"state":"NON_ACQUISITO", "observed_at":now.isoformat(),
                "payload":{"stato":"NON_ACQUISITO","motivo":str(exc),
                           "family":family,"osservato_utc":None},
                "metrics":{"source_calls":0,"max_calls":spec["producer_budget_calls"],
                           "missing_dependency":str(exc)},
                "cursor":None}
    count=BoundCalls(overrides.get("kraken",desk.kraken),min(spec["producer_budget_calls"],overrides.get("max_calls",spec["producer_budget_calls"])))
    result={}
    cursor=None
    if family=="wallet_spot":
        if "saldo" in overrides:  # backwards-compatible synthetic hook only
            status=overrides["saldo"]()
            wallet=desk.load("portafoglio.json",{"posizioni":[]})
            result={"saldo_refresh":status,"wallet":wallet,
                    "wallet_sha256":desk.fotografia_portafoglio_sha256(wallet)}
            if status.get("stato")!="RIUSCITO":result["stato"]="NON_DISPONIBILE"
        else:
            import kraken_readonly,kdd_saldi
            observe=overrides.get("balance_observe",kraken_readonly.observe_balance)
            photo=observe()
            original=desk.load("portafoglio.json",{})
            prior=store.latest("wallet_spot",observed_only=True)
            older=(prior or {}).get("payload",{}).get("wallet",{})
            # Carry archived roster transitions only within the same T0.
            if (older.get("t0_sha256") and older.get("t0_sha256")==original.get("t0_sha256")
                    and older.get("t0_id")==original.get("t0_id")
                    and stamped(older.get("data_ora_saldo_privato_utc"))
                    and (not stamped(original.get("data_ora_saldo_privato_utc")) or
                         stamped(older.get("data_ora_saldo_privato_utc"))>=stamped(original.get("data_ora_saldo_privato_utc")))):
                original=dict(original,**{k:older[k] for k in (
                    "posizioni","token_visti_in_precedenza","storico_transizioni_posizioni",
                    "fotografie_movimenti_balanceex") if k in older})
            wallet=kdd_saldi.project_snapshot(photo,original)
            now=stamped(photo["acquired_utc"])
            if now is None:raise ValueError("Saldo senza timestamp")
            result={"saldo_refresh":{"stato":"RIUSCITO","controllato_utc":now.isoformat()},
                    "wallet":wallet,"wallet_sha256":desk.fotografia_portafoglio_sha256(wallet)}
            count.calls=1
    elif family=="market_catalog":
        previous=store.latest("market_catalog",observed_only=True)
        old=(previous or {}).get("payload",{})
        meta_time=stamped(old.get("catalogo_osservato_utc"))
        reuse=bool(meta_time and 0<=(now-meta_time).total_seconds()<10800
                   and isinstance(old.get("pairs"),dict) and old["pairs"]
                   and not old.get("catalogo_da_riesaminare"))
        pairs=old["pairs"] if reuse else count("AssetPairs")
        catalog_time=meta_time if reuse else (desk.NOW() if "kraken" not in overrides else now)
        tickers=count("Ticker")
        if not isinstance(pairs,dict) or not isinstance(tickers,dict):
            raise ValueError("Invalid Kraken catalog/ticker")
        ticker_clock=desk.NOW() if "kraken" not in overrides else now
        markets,rates=multi.assemble(pairs,tickers)
        result={"pairs":pairs,"tickers":tickers,
                "catalogo_osservato_utc":catalog_time.isoformat(),
                "catalogo_riusato":reuse,
                "catalogo_chiavi_non_riconciliate":sorted(set(tickers)-set(pairs)),
                "catalogo_da_riesaminare":bool((set(tickers)-set(pairs))-set(old.get("catalogo_chiavi_non_riconciliate",[]))) if reuse else False,
                "ticker_osservato_utc":ticker_clock.isoformat(),
                "quotazioni_riesame":multi.review_market_observation(markets,rates,
                     ticker_clock.isoformat(),ticker_clock.isoformat())}
        now=ticker_clock
    elif family=="scanner":
        import ricerca_setup
        catalog=deps["market_catalog"]
        conf=desk.load("config.json",{}).get("scanner",{})
        markets,rates=multi.assemble(catalog["pairs"],catalog["tickers"],
           min_vol=desk.num(conf.get("volume_24h_min_eur",500000)),
           max_spread=desk.num(conf.get("spread_massimo_pct",0.8)))
        previous=store.get_cursor("scanner")
        if not previous:
            old=store.latest("scanner",observed_only=True)
            previous=(old["payload"].get("ricerca") if old else None)
        import serve,patrimonio_4tf,grafico_4h
        try: native=serve.spot_catalog(lambda _:catalog["pairs"])
        except (ValueError,TypeError,RuntimeError,KeyError,OSError):native={}
        captured={}
        def scanner_fetch(endpoint,**params):
            raw=count(endpoint,**params)
            meta=native.get(params.get("pair"))
            if endpoint=="OHLC" and params.get("interval")==60 and meta:
                try:
                    acquired=now if "kraken" in overrides else desk.NOW()
                    checked=serve.checked_spot_ohlc(raw,meta)
                    data=grafico_4h.data_from_kraken_ohlc(checked,"1h",now=acquired,
                          pair=meta["pair"],token=meta["base"],pair_key=meta["pair_key"])
                    frame=patrimonio_4tf.analyze_frame(data,acquired)
                    if frame.get("stato")=="AGGIORNATO":captured[meta["pair_key"]]=frame
                except (ValueError,TypeError,RuntimeError,KeyError,ArithmeticError,OSError):pass
            return raw
        chosen,report,_=ricerca_setup.scan(markets,conf,scanner_fetch,now.timestamp(),
                                  max_requests=min(spec["producer_budget_calls"],overrides.get("max_calls",spec["producer_budget_calls"])),
                                  previous=previous)
        for row in chosen:
            meta=native.get(row.get("pair_key"))
            if meta and multi.canonical_base(meta["base"])==multi.canonical_base(row.get("token")):
                row.update(pair=meta["pair"],quote=meta["quote"])
        result={"shortlist":chosen,"ricerca":report,
                "ohlc_1h_verificato":{r["pair_key"]:captured[r["pair_key"]] for r in chosen if r.get("pair_key") in captured},
                "copertura":report.get("copertura_progressiva_pct"),
                "universo_ammissibile":report.get("universo_ammissibile")}
        cursor=report
    elif family=="portfolio_4tf":
        import patrimonio_4tf
        catalog=deps["market_catalog"]
        portfolio=deps["wallet_spot"]["wallet"]
        previous=store.latest("portfolio_4tf",observed_only=True)
        old=(previous or {}).get("payload")
        import serve
        prior_cursor=store.get_cursor("portfolio_4tf") or {}
        scanner=store.latest("scanner",observed_only=True)
        scanner_payload=(scanner or {}).get("payload",{})
        candidates=scanner_payload.get("shortlist",[])
        scan_time=stamped((scanner or {}).get("observed_at"))
        if scan_time is None or (now-scan_time).total_seconds()<-120:
            candidates=[];scanner_payload={}
        try: native=serve.spot_catalog(lambda _:catalog["pairs"])
        except (ValueError,TypeError,RuntimeError,KeyError,OSError):native={}
        keys={r.get("pair_key") for r in candidates if isinstance(r,dict)}
        for row in portfolio.get("posizioni",[]):
            if isinstance(row,dict) and isinstance(row.get("token"),str):
                meta,_,_=patrimonio_4tf.select_pair(row["token"],native)
                if meta:keys.add(meta["pair_key"])
        archived,refs=_periodic_4tf_cache(store,previous,prior_cursor,now,keys)
        for key,frame in scanner_payload.get("ohlc_1h_verificato",{}).items():
            before=archived.get((key,"1H"),{})
            if key in keys and (frame.get("chiusura_utc",""),frame.get("rilevazione_utc",""))>(before.get("chiusura_utc",""),before.get("rilevazione_utc","")):
                archived[(key,"1H")]=frame
        result=patrimonio_4tf.collect(
            portfolio, {"rilevazione_utc":catalog.get("ticker_osservato_utc",now.isoformat())},
            asset_pairs=catalog["pairs"],fetch=count,now=now,max_queries=count.ceiling,
            previous=old,periodic=True,candidates=candidates,
            pending=prior_cursor.get("pending"),archived_frames=archived,
            observed_clock=None if "kraken" in overrides else desk.NOW)
        result["selezione_scanner"]={"observation_id":(scanner or {}).get("observation_id"),
            "osservato_utc":(scanner or {}).get("observed_at"),
            "stato":"NON_DISPONIBILE" if not scan_time else ("RECENTE" if 0<=(now-scan_time).total_seconds()<=SPECS["scanner"]["ttl_s"] else "SELEZIONE_STORICA"),
            "limite":"Identità da esaminare; nessuna attestazione di opportunità attuale"}
        cursor={"pending":result.get("prossima_coda",[]),"frame_refs":refs}
        if "kraken" not in overrides:now=desk.NOW()
    elif family in ("spot_book","spot_trades"):
        import serve,patrimonio_4tf,flusso_spot
        cat=deps["market_catalog"]["pairs"]
        catalog=serve.spot_catalog(lambda name:cat)
        roster={}
        for row in deps["wallet_spot"]["wallet"].get("posizioni",[]):
            if not isinstance(row,dict):continue
            meta,_,_=patrimonio_4tf.select_pair(row.get("token",""),catalog)
            if meta:roster[meta["pair_key"]]=meta
        scan=store.latest("scanner",observed_only=True)
        for row in (scan or {}).get("payload",{}).get("shortlist",[]):
            meta=catalog.get(row.get("pair_key"))
            if meta and meta["pair"]==row.get("pair"):
                roster[meta["pair_key"]]=meta
        if family=="spot_book":
            tokens={multi.canonical_base(row.get("token")) for row in deps["wallet_spot"]["wallet"].get("posizioni",[]) if isinstance(row,dict)}
            tokens.update(multi.canonical_base(row.get("token")) for row in (scan or {}).get("payload",{}).get("shortlist",[]) if isinstance(row,dict))
            observed,_=multi.assemble(cat,deps["market_catalog"]["tickers"],include_unvalued=True)
            for token in tokens:
                market=observed.get(token,{})
                # Native observation is independent of an available USDC path.
                for option in market.get("alternative",[]):
                    key=option["pair_key"]
                    if catalog.get(key,{}).get("pair")==option["pair"]:roster[key]=catalog[key]
                for route in market.get("percorso_usdc_alternative",[]):
                    for key,leg in zip(route["pair_keys"],route["mercati_sottostanti"]):
                        if catalog.get(key,{}).get("pair")==leg:roster[key]=catalog[key]
        keys=sorted(roster)
        previous_cursor=store.get_cursor(family) or {}
        last=previous_cursor.get("last")
        tape_cursors=previous_cursor.get("tape_cursors",{}) if family=="spot_trades" else {}
        tape_cursors={k:v for k,v in tape_cursors.items() if k in roster and isinstance(v,dict)
                      and v.get("pair")==roster[k]["pair"] and isinstance(v.get("cursor"),str)
                      and v["cursor"].isdecimal() and len(v["cursor"])<=30}
        pos=next((i+1 for i,k in enumerate(keys) if k==last),0)
        rotated=keys[pos:]+keys[:pos]
        focus=[k for k in overrides.get("focus_pairs",[]) if k in catalog][:2]
        for k in focus:roster.setdefault(k,catalog[k])
        selected=list(dict.fromkeys(focus+rotated))[:count.ceiling]
        rows=[roster[k] for k in selected]
        observations=[]
        for row in rows:
            if count.calls>=count.ceiling:break
            key=row["pair_key"]
            try:
                if family=="spot_trades":
                    outcome=flusso_spot.fetch(row["pair"],key,now=None,
                        fetcher=count,aliases=flusso_spot.catalog_aliases(cat,key,row["pair"]),
                        max_pages=1,retain_tape=True,
                        since_cursor=tape_cursors.get(key,{}).get("cursor"))
                    tape=outcome.get("tape")
                    if tape and tape.get("rows"):
                        tape_cursors[key]={"pair":row["pair"],"cursor":tape["cursor"]}
                else:
                    raw=count("Depth",pair=key,count=10)
                    import costi_spot
                    book=costi_spot._validated_cross_book(multi.checked_depth(raw,key,row["pair"],catalog))
                    outcome={"pair":row["pair"],"data":book,"stato":"OSSERVATO"}
                outcome=dict(outcome,pair_key=key,acquisizione_utc=desk.NOW().isoformat())
            except (OSError,ValueError,RuntimeError,TypeError) as exc:
                outcome={"pair":row["pair"],"pair_key":key,"stato":"NON_DISPONIBILE",
                         "motivo":type(exc).__name__}
            observations.append(outcome)
        scanner=store.latest("scanner",observed_only=True)
        result={"coppie":observations,"universo_coppie":len(keys),
                "selezione_scanner_utc":(scanner or {}).get("observed_at"),
                "limite":"La selezione storica non certifica prezzi/book attuali; campione a rotazione.",
                "copertura":sum(r.get("stato") in ("OSSERVATO","COMPLETO_4H",
                    "FINESTRA_4H_NON_COPERTA","PAGINA_STORICA_DA_CURSORE") or isinstance(r.get("tape"),dict) for r in observations)}
        rotated_done=[r["pair_key"] for r in observations if r["pair_key"] in rotated and r["pair_key"] not in focus]
        cursor={"last":rotated_done[-1] if rotated_done else last} if observations else None
        if cursor is not None and family=="spot_trades":cursor["tape_cursors"]=tape_cursors
        if not result["copertura"]:result["stato"]="NON_DISPONIBILE"
    elif family=="binance_catalog":
        import binance_reference
        request=overrides.get("binance_request",binance_reference.api)
        raw=request("exchangeInfo")
        if not isinstance(raw,dict) or not isinstance(raw.get("symbols"),list):
            raise ValueError("Catalogo Binance non valido")
        # Only metadata needed by the original ticker producer; no raw 18 MB cache.
        result={"symbols":[{k:row[k] for k in ("symbol","status","isSpotTradingAllowed") if k in row}
                           for row in raw["symbols"] if isinstance(row,dict)],
                "fonte":"Binance public exchangeInfo"}
        now=desk.NOW()
        count.calls=1
    elif family=="binance_spot":
        import binance_reference
        cat=deps["market_catalog"]
        wallet=deps["wallet_spot"]["wallet"]
        tokens=sorted({row["token"] for row in wallet.get("posizioni",[])
                       if isinstance(row,dict) and isinstance(row.get("token"),str)})
        scan=store.latest("scanner",observed_only=True)
        tokens+= [r["token"] for r in (scan or {}).get("payload",{}).get("shortlist",[])
                  if isinstance(r.get("token"),str)]
        bounded=BoundCalls(overrides.get("binance_request",binance_reference.api),count.ceiling)
        result=binance_reference.collect(tokens,cat["pairs"],cat["tickers"],
                   catalog=deps["binance_catalog"],request=bounded,shortlist=[r.get("token") for r in (scan or {}).get("payload",{}).get("shortlist",[]) if isinstance(r.get("token"),str)])
        count.calls=bounded.calls
        result["catalogo_osservato_utc"]=store.latest("binance_catalog",observed_only=True)["observed_at"]
        if not any(r.get("status")=="OK" for r in result.get("tokens",[])):
            result["stato"]="NON_DISPONIBILE"
    elif family in ("futures_account","futures_account_history"):
        import kraken_futures_readonly as private_futures
        if overrides.get("allow_futures_private") is not True:
            result={"stato":"NON_ACQUISITO","motivo":"FUTURES_PRIVATE_NON_AUTORIZZATO"}
        elif family=="futures_account":
            result=private_futures.capture(authorized=True,fetch=overrides.get("futures_private_fetch"),
                                           clock=overrides.get("futures_clock"))
        else:
            old=store.get_cursor(family) or {}
            result=private_futures.capture_history(authorized=True,fetch=overrides.get("futures_private_fetch"),
                    clock=overrides.get("futures_clock"), after_id=old.get("last_log_id"))
            cursor={"last_log_id":result.get("last_log_id",old.get("last_log_id"))}
        result["stato_fonte"]=result.get("stato")
        if result.get("stato") not in ("OSSERVATO","PARZIALE","NON_ABILITATO"):
            result["stato"]="NON_ACQUISITO"
        now=desk.NOW()
    elif family=="futures_public":
        import kdd_futures_flow
        wallet=store.latest("wallet_spot",observed_only=True)
        scanner=store.latest("scanner",observed_only=True)
        tokens=[r.get("token") for r in (wallet or {}).get("payload",{}).get("wallet",{}).get("posizioni",[])]
        candidates=[r.get("token") for r in (scanner or {}).get("payload",{}).get("shortlist",[])]
        import kraken_futures_readonly as fr
        private=store.latest("futures_account",observed_only=True)
        position_view=fr.at_read((private or {}).get("payload"),now)
        # Exact contract roster comes from the same existing catalog; only
        # underlying identity enters the legacy analytics rotation.
        last_market=(store.latest(family,observed_only=True) or {}).get("payload",{})
        identities={r["contratto"]:r["sottostante"] for r in (last_market.get("contratti_v001") or {}).get("righe",[])}
        tokens+=list(dict.fromkeys(identities[p["contratto"]] for p in position_view["posizioni"] if p["contratto"] in identities))
        old=store.get_cursor(family) or {}
        slot=int(now.timestamp())//14400
        deep=min(4,max(0,(overrides.get("max_calls",22)-2)//5)) if slot!=old.get("deep_slot") else 0
        bounded=BoundCalls(overrides.get("futures_request",desk.request),count.ceiling)
        result=kdd_futures_flow.collect_markets(tokens,candidates=candidates,previous=old,
                 request=bounded,clock=lambda:desk.NOW(),deep_limit=deep,include_catalog=True,
                 catalog_observation=(store.latest(family,observed_only=True) or {}).get("payload",{}).get("catalog_observation"))
        count.calls=bounded.calls
        cursor=dict(old)
        if deep and any(any(m.get("stato")=="OSSERVATO" for m in r.get("approfondimento",{}).get("metriche",{}).values()) or r.get("approfondimento",{}).get("esecuzioni",{}).get("stato")=="CAMPIONE_RECENTE" for r in result["righe"]):
            cursor["deep_slot"]=slot
            cursor["ultimo_approfondito"]=result.get("ultimo_approfondito")
        result["deep_limit"]=deep
        if not any(r.get("ticker",{}).get("stato")=="OSSERVATO" for r in result["righe"]):
            result["stato"]="NON_DISPONIBILE"
    elif family=="fundamentals":
        import dossier_trade
        cat=deps["market_catalog"]
        wallet=deps["wallet_spot"]["wallet"]
        four=deps["portfolio_4tf"]
        prev=store.latest("fundamentals",observed_only=True)
        prior=prev["payload"] if prev else None
        previous_scanner=store.latest("scanner",observed_only=True)
        scan=previous_scanner["payload"].get("shortlist",[]) if previous_scanner else []
        candidates=[{"token":row.get("token"),"coppia_analisi":row.get("pair"),
                     "kraken_pair_key":row.get("pair_key")} for row in scan[:4]]
        result=dossier_trade.economic_evidence(
            {"rilevazione_utc":now.isoformat(),"feed":[]},wallet,four,candidates,
            now,asset_pairs=cat["pairs"],previous=prior)
        count.calls=result.get("richieste_effettuate",0)
        if count.calls>spec["producer_budget_calls"]:
            raise ProducerBudget("ECONOMICS_BUDGET_DISCORDANTE")
        cursor={k:result.get(k) for k in (
            "prossimo_token_identita","prossimo_id_fondamentali",
            "prossimo_id_batch_fondamentali","prossimo_repository_release")}
    elif family=="primary_events":
        import kdd_economic_sources
        items=deps["fundamentals"]
        old=store.latest("primary_events",observed_only=True)
        previous=old["payload"] if old else None
        http=overrides.get("public_fetch",lambda url:desk.request(url,timeout=10))
        result=kdd_economic_sources.collect(
           now,items,previous,http,network_allowed=True,
           asset_pairs=deps["market_catalog"]["pairs"],
           rpc_fetch=overrides.get("rpc_fetch"),collect_project_issues=True,analytics_extended=True,
           collect_kraken_status=True)
        count.calls=result.get("richieste_pubbliche",0)
        cursor=result.get("cursori")
    elif family=="network_defi":
        import kdd_network_defi
        wallet=deps["wallet_spot"]["wallet"]
        owned=[{"token":row.get("token")} for row in wallet.get("posizioni",[])
               if isinstance(row,dict)]
        previous=store.latest("network_defi",observed_only=True)
        prior=previous["payload"] if previous else None
        econ=store.latest("fundamentals",observed_only=True)
        economic=deps["fundamentals"]
        # Network identity must be bound to the exact roster of the economic
        # observation; a newer scanner/wallet may not relabel old identities.
        owned=[{"token":r.get("token")} for r in economic.get("posizioni",[])]
        candidates=[{"token":r.get("token"),"coppia_analisi":r.get("coppia_analisi")} for r in economic.get("candidati",[])]
        result=kdd_network_defi.collect(
            now,owned,candidates,fetch=overrides.get("onchain_fetch"),
            economics=economic,previous=prior,defi_extended="v002",
            capital_clock=overrides.get("capital_clock",desk.NOW))
        if not (any(isinstance(row,dict) and row.get("stato")=="OSSERVATO"
                   for row in (result.get("fonti") or {}).values()) or
                any(r.get("stato")=="OSSERVATO" for r in (result.get("asset_reti") or {}).get("fonti_native",{}).values()) or
                any(r.get("stato")=="OSSERVATO" for r in (result.get("contesto_defi") or {}).get("righe",[]))):
            result["stato"]="NON_DISPONIBILE"
        count.calls=(result.get("asset_reti") or {}).get(
                    "flussi_capitale",{}).get("richieste_effettuate",0)
        # Public native/DeFi queries are not all counted above. Preserve
        # missing call coverage rather than misrepresenting this as a total.
        cursor={k:(result.get("asset_reti") or {}).get(k)
                for k in ("prossima_rete_nativa","prossimo_contratto")}
    elif family=="macro_context":
        import dossier_trade
        feeds=[]; errors=[]; outcomes=[]
        try: global_data=dossier_trade.global_context()
        except (OSError,ValueError,RuntimeError,KeyError) as exc:global_data={"errore":type(exc).__name__}
        for name,url,kind in desk.FEEDS:
            rows,error=desk.fetch_feed(name,url,kind)
            feeds.extend(rows)
            outcomes.append({"fonte":url,"stato":"NON_DISPONIBILE" if error else "OSSERVATO","osservato_utc":desk.NOW().isoformat(),"righe":len(rows)})
            if error:errors.append(error)
        result={"global":global_data,"feed":feeds,"fonti":outcomes,"errori":errors,
                "limite":"Campioni RSS, non giudizio macroeconomico o geopolitico"}
        count.calls=1+len(desk.FEEDS)
        if "errore" in global_data and all(r["stato"]!="OSSERVATO" for r in outcomes):result["stato"]="NON_DISPONIBILE"
    else:
        import verifica_piani
        import studio_delta
        result={"verifica_piano":verifica_piani.safe_check(),
                "studio_delta":studio_delta.safe_verify()}
        count.calls=(result["verifica_piano"].get("chiamate_kraken",0)
                     +result["studio_delta"].get("chiamate_kraken",0))
    if "wallet_spot" in deps:
        w=store.latest("wallet_spot",observed_only=True)
        result["roster_osservato_utc"]=(w or {}).get("observed_at") or deps["wallet_spot"].get("roster_osservato_utc")
        result["roster_origin"]="ARCHIVIO_SALDO" if w else "REGISTRO_LOCALE_NON_AGGIORNATO"
        result["roster_limite"]="Identità di selezione pubblica; non attestazione di saldo corrente"
    return {"state": "OSSERVATO" if result.get("stato") not in (
                   "NON_DISPONIBILE","NON_ACQUISITO") else "NON_ACQUISITO",
            "observed_at":now.isoformat(),
            "payload":result,"cursor":cursor,
            "metrics":{"source_calls":count.calls,
                       "max_calls":spec["producer_budget_calls"],
                       "call_accounting":("INCOMPLETA_NETWORK_DEFI" if family=="network_defi"
                                          else "PRODUTTORE_PER_FAMIGLIA"),
                       "coverage":result.get("copertura"),
                       "ttl_s":spec["ttl_s"]}}
