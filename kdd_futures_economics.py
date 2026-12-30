"""KDD-28 deterministic analysis only. Explicit hypotheses, no order interface."""
from __future__ import annotations
from decimal import Decimal as D
import datetime as dt
from collections import Counter
import re
from kraken_futures_readonly import number as n, moment, symbol, at_read as account_at_read

MARKET_SCHEMA = "kdd_futures_contracts_v001"
ECONOMIC_SCHEMA = "kdd_futures_economic_v001"
EEA_SPEC = "https://support.kraken.com/articles/perpetual-contract-specifications-for-clients-in-the-eea"
EEA_MARGIN = "https://support.kraken.com/articles/derivatives-margin-schedule-and-maximum-leverage-eea"
# USD thresholds of the EEA schedule verified 2026-12-05; not international API tiers.
# A class must be established per contract from the EEA specifications; never infer from token.
TIERS = {"A": (0, 30_000_000, 50_000_000, 150_000_000),
         "B": (0, 10_000_000, 20_000_000, 50_000_000),
         "C": (0, 2_000_000, 5_000_000, 10_000_000),
         "D": (0, 250_000, 1_000_000, 3_000_000),
         "E": (0, 250_000, 1_000_000, 2_000_000),
         "F": (None, 0, 25_000, 250_000)}
IM = tuple(map(D, ("0.10", "0.20", "0.30", "0.50")))
MM = tuple(map(D, ("0.05", "0.10", "0.15", "0.25")))
UTC = dt.timezone.utc

def s(x): return None if x is None else str(x)
def alias(t): return {"XBT":"BTC","XXBT":"BTC","XDG":"DOGE"}.get(t,t)

def _stamp(value, now, ttl=900):
    age = (moment(now)-moment(value)).total_seconds()
    return "RECENTE" if -5 <= age <= ttl else "STORICO" if age > ttl else "NON_VERIFICATO"

def _pair_matches(sym, base, pair):
    return pair == base+":USD" or (
        sym=="PF_XBTUSD" and base=="BTC" and pair=="XBT:USD")


def _identity(sym, base, expiry):
    root = "XBT" if base=="BTC" and sym.startswith(("PF_XBTUSD","FF_XBTUSD_")) else base
    if sym.startswith("PF_"):
        return expiry is None and sym=="PF_"+root+"USD"
    return expiry is not None and sym=="FF_"+root+"USD_"+moment(expiry).strftime("%y%m%d")


def _ticker_matches(t, sym, base, expiry):
    if (t.get("symbol")!=sym or not _pair_matches(sym,base,t.get("pair"))
            or t.get("suspended") is not False or t.get("quote","USD")!="USD"
            or t.get("type","flexible_futures")!="flexible_futures"
            or t.get("base",base)!=base or t.get("underlying",base)!=base):
        return False
    if any(t.get(k) is not None and (not expiry or moment(t[k])!=moment(expiry))
           for k in ("expiry","lastTradingTime","expirationDate","maturityTime")):
        return False
    if expiry:
        return t.get("tag","fixed") in ("fixed","month","quarter","semiannual","week")
    return t.get("tag","perpetual" if t["pair"]==base+":USD" else None)=="perpetual"


def contract_catalog(catalogue, tickers, *, observed_catalog, observed_ticker, acquired_ticker=None):
    """Same public responses as KDD-16/#97; identity per contract, not per token.
    Does not assert personal eligibility or turn international margin levels into EEA rules.
    """
    received = moment(acquired_ticker if acquired_ticker is not None else observed_ticker)
    if moment(observed_ticker) > received + dt.timedelta(seconds=5):
        raise ValueError("ticker successivo alla ricezione")
    raw = catalogue.get("instruments", [])
    ticker_rows = tickers.get("tickers", [])
    counts = Counter(r.get("symbol") for r in raw if isinstance(r,dict))
    tc = Counter(r.get("symbol") for r in ticker_rows if isinstance(r,dict))
    by_ticker = {r["symbol"]:r for r in ticker_rows if isinstance(r,dict) and isinstance(r.get("symbol"),str)}
    rows = []
    conflicts=[]
    for r in raw:
        if not isinstance(r,dict) or not isinstance(r.get("symbol"),str):
            continue
        sym = r["symbol"]
        if counts[sym] != 1 or not re.fullmatch(r"(?:PF|FF)_[A-Z0-9_]+",sym):
            continue
        if r.get("type") != "flexible_futures" or r.get("quote") != "USD":
            continue
        if r.get("tradfi") is not False:
            # Unknown classification is not evidence that a contract belongs to the crypto mandate.
            continue
        try:
            base = symbol(r["base"])
            if r.get("pair") != base+":USD": raise ValueError("pair")
            if sym.startswith("PF_"):
                kind = "PERPETUAL"
            elif sym.startswith("FF_"):
                kind = "FIXED"
            else:
                continue
            # Settlement is a separate event. Never infer a grace period.
            times={moment(r[k]) for k in ("lastTradingTime","expiry","expirationDate","maturityTime")
                   if r.get(k) is not None}
            if len(times)>1:
                conflicts.append({"contratto":sym,"motivo":"SCADENZE_DISCORDI"})
                continue
            expiry=next(iter(times),None)
            if expiry is not None: expiry=moment(expiry).isoformat()
            if not _identity(sym,base,expiry) or r.get("underlying",base)!=base:
                continue
            row = {"contratto":sym,"sottostante":alias(base),"base":base,"quote":"USD","tipo":kind,
                   "scadenza_utc":expiry, "contract_size":s(n(r["contractSize"],positive=True)),
                   "tick_size":s(n(r["tickSize"],positive=True)),
                   "precisione_quantita":r.get("contractValueTradePrecision"),
                   "max_position_size":s(n(r["maxPositionSize"],positive=True)) if r.get("maxPositionSize") is not None else None,
                   "margin_levels_globali":r.get("marginLevels"), "retail_margin_levels_globali":r.get("retailMarginLevels"),
                   "classe_see":eea_class(sym), "fonte_classe_see":EEA_SPEC if eea_class(sym) else None,
                   "classe_see_data":EEA_CLASS_DATE if eea_class(sym) else None, "accesso_individuale":"NON_ATTESTATO",
                   "territorio":"VIETATO_IT" if "IT" in (r.get("countriesBanned") or []) else "NON_ATTESTATO",
                   "stato":"SCADUTO" if r.get("isExpired") is True else "SOSPESO" if r.get("suspended") is True else
                       "PUBBLICATO" if r.get("tradeable") is True else "NON_NEGOZIABILE",
                   "catalogo_utc":moment(observed_catalog).isoformat(),
                   "ticker":None}
            t = by_ticker.get(sym)
            if t and tc[sym]==1 and _ticker_matches(t,sym,base,expiry):
                last=moment(t["lastTime"])
                if last>moment(observed_ticker): raise ValueError("ticker futuro")
                if t["pair"]!=r["pair"]:
                    row.update(pair_catalogo=r["pair"],pair_ticker=t["pair"])
                row["ticker"]={"mark_usd":s(n(t["markPrice"],positive=True)),
                    "index_usd":s(n(t["indexPrice"],positive=True)), "osservato_utc":moment(observed_ticker).isoformat(),
                    "ticker_server_utc":moment(observed_ticker).isoformat(),
                    "ultimo_trade_utc":last.isoformat(), "acquisito_utc":received.isoformat(),
                    "funding_assoluto_orario":s(n(t["fundingRate"])) if kind=="PERPETUAL" and t.get("fundingRate") is not None else None,
                    "funding_previsto_assoluto_orario":s(n(t["fundingRatePrediction"])) if kind=="PERPETUAL" and t.get("fundingRatePrediction") is not None else None,
                    "funding_relativo_orario":s(n(t["relativeFundingRate"])) if kind=="PERPETUAL" and t.get("relativeFundingRate") is not None else None}
            rows.append(row)
        except (ValueError,TypeError,KeyError,ArithmeticError):
            continue
    return {**({"conflitti":conflicts} if conflicts else {}),"schema":MARKET_SCHEMA,"righe":rows,"fonte":"Kraken Futures instruments/tickers",
            "accesso_individuale":"NON_ATTESTATO","nessun_ordine":True}

def markets_at_read(source, now):
    if not isinstance(source,dict) or source.get("schema")!=MARKET_SCHEMA or source.get("nessun_ordine") is not True:
        return {"schema":MARKET_SCHEMA,"stato":"NON_ACQUISITO","righe":[]}
    rows=[]; seen=set()
    for r in source.get("righe",[]):
        try:
            sym=symbol(r["contratto"])
            if sym in seen or r["quote"]!="USD" or alias(symbol(r["base"]))!=r["sottostante"]:
                raise ValueError("identity")
            if ("pair_catalogo" in r or "pair_ticker" in r) and (
                    not _identity(sym,r["base"],r["scadenza_utc"]) or r["tipo"]!="PERPETUAL"
                    or r["pair_catalogo"]!=r["base"]+":USD" or not _pair_matches(sym,r["base"],r["pair_ticker"])):
                raise ValueError("alias incoerente")
            seen.add(sym)
            cat=_stamp(r["catalogo_utc"],now)
            tick=r.get("ticker")
            ts=_stamp(tick["osservato_utc"],now) if tick else "NON_ACQUISITO"
            if tick:
                n(tick["mark_usd"],positive=True); n(tick["index_usd"],positive=True)
                if "ticker_server_utc" in tick:
                    server=moment(tick["ticker_server_utc"]); received=moment(tick["acquisito_utc"])
                    if (server!=moment(tick["osservato_utc"]) or moment(tick["ultimo_trade_utc"])>server
                            or server>received+dt.timedelta(seconds=5) or received>moment(now)+dt.timedelta(seconds=5)):
                        raise ValueError("orologi ticker incoerenti")
            n(r["contract_size"],positive=True)
            rows.append({**r,"catalogo_stato":cat,"ticker_stato":ts})
        except (ValueError,KeyError,TypeError,ArithmeticError):
            return {"schema":MARKET_SCHEMA,"stato":"NON_VERIFICATO","righe":[]}
    return {"schema":MARKET_SCHEMA,"stato":"OSSERVATO" if rows else "NON_ACQUISITO","righe":rows}

def margin_requirements(notional, entry_notional, margin_class, *, leverage_limit=None):
    """Scenario under explicitly attested EEA class. Whole-position tier, entry value basis.
    No liquidation quote; schedule and price shocks can change requirements.
    """
    N=n(notional,nonnegative=True); E=n(entry_notional,nonnegative=True)
    if margin_class not in TIERS: raise ValueError("classe SEE non attestata")
    i=max(i for i,t in enumerate(TIERS[margin_class]) if t is not None and N>=D(t))
    im=IM[i]; mm=MM[i]
    if leverage_limit is not None: im=max(im,D(1)/n(leverage_limit,positive=True))
    return {"scaglione":i+1,"im_rate":s(im),"mm_rate":s(mm),"im_usd":s(E*im),"mm_usd":s(E*mm),
            "fonte":EEA_MARGIN,"stato":"STIMA_CONDIZIONALE"}

def linear_position(qty_signed, entry, mark, *, base_per_size=1):
    q=n(qty_signed)*n(base_per_size,positive=True); p=n(entry,positive=True); m=n(mark,positive=True)
    return {"quantita_base":s(q),"nozionale_usd":s(abs(q)*m),"esposizione_usd":s(q*m),
            "pnl_teorico_usd":s(q*(m-p))}

def walk_book(book, signed_quantity, *, mark):
    """Observed ladder in base units: simulate full fill or explicit insufficient depth."""
    q=n(signed_quantity); m=n(mark,positive=True)
    if q==0: return {"stato":"NESSUN_CAMBIO","quantita": "0","vwap":None,"costo_vs_mark":"0","nozionale":"0"}
    levels=book.get("asks" if q>0 else "bids")
    if not isinstance(levels,list) or not levels: raise ValueError("book assente")
    ladder=[(n(p,positive=True),n(v,positive=True)) for p,v in levels]
    if any((b[0]<=a[0] if q>0 else b[0]>=a[0]) for a,b in zip(ladder,ladder[1:])):
        raise ValueError("book non ordinato")
    remaining=abs(q); value=D(0)
    for p,v in ladder:
        used=min(v,remaining); remaining-=used; value+=p*used
        if remaining==0:break
    if remaining:
        return {"stato":"PROFONDITA_INSUFFICIENTE","quantita_non_coperta":s(remaining)}
    avg=value/abs(q)
    return {"stato":"STIMA_BOOK","quantita":s(q),"vwap":s(avg),"nozionale":s(value),
            "costo_vs_mark":s(q*(avg-m))}

def portfolio_view(spot_values_eur, account, markets, *, usd_to_eur=None, topology=None, cash_values_eur=None):
    """Keep the original Spot value, derivative equity and exposures distinct.
    A total is permitted only with explicit non-overlap evidence. Unknown/unified
    wallet identity cannot be guessed from identical balances or a wallet label.
    """
    spot={alias(symbol(k)):n(v,nonnegative=True) for k,v in spot_values_eur.items() if v is not None}
    complete_spot=len(spot)==len(spot_values_eur)
    cash_values_eur=cash_values_eur if isinstance(cash_values_eur,dict) else {}
    cash={k:n(v,nonnegative=True) for k,v in cash_values_eur.items() if v is not None}
    complete_spot=complete_spot and len(cash)==4 and set(cash)=={"EUR","USD","USDC","EURC"}
    fx=n(usd_to_eur,positive=True) if usd_to_eur is not None else None
    bysym={x["contratto"]:x for x in markets.get("righe",[])}
    positions=[]; exposures=dict(spot); gross=dict(spot)
    for p in account.get("posizioni",[]):
        r=bysym.get(p["contratto"]); item=dict(p)
        if r and r.get("ticker_stato")=="RECENTE" and r.get("catalogo_stato")=="RECENTE":
            q=n(p["size"],positive=True)*(1 if p["direzione"]=="long" else -1)
            calc=linear_position(q,p["prezzo_ingresso"],r["ticker"]["mark_usd"],base_per_size=r["contract_size"])
            item.update(calc,sottostante=r["sottostante"],mark_usd=r["ticker"]["mark_usd"])
            if fx is not None:
                t=r["sottostante"]
                exposures[t]=exposures.get(t,D(0))+n(calc["esposizione_usd"])*fx
                gross[t]=gross.get(t,D(0))+n(calc["nozionale_usd"])*fx
        else: item["stato_valutazione"]="NON_CALCOLABILE"
        positions.append(item)
    wallets=account.get("wallet",[])
    flex=[w for w in wallets if w.get("tipo")=="multiCollateralMarginAccount"]
    equity=n(flex[0]["valori"]["portfolioValue"]) if len(flex)==1 and flex[0]["valori"].get("portfolioValue") is not None else None
    spot_total=sum(spot.values(),D(0))+sum(cash.values(),D(0)) if complete_spot else None
    total=None; derivative=equity*fx if equity is not None and fx is not None and account.get("stato")=="RECENTE" else None
    # Explicit topology and evidence are required; not yet inferred from Kraken accounts.
    if (account.get("stato")=="RECENTE" and isinstance(topology,dict) and topology.get("fonte") and
        topology.get("tipo") in ("SEPARATO","UNIFIED") and fx is not None and equity is not None and spot_total is not None):
        derivative=equity*fx
        if topology["tipo"]=="SEPARATO" and len(wallets)==1:
            total=spot_total+derivative
        elif topology["tipo"]=="UNIFIED" and topology.get("sovrapposizione_eur") is not None:
            overlap=n(topology["sovrapposizione_eur"],nonnegative=True)
            if len(wallets)==1 and overlap<=spot_total:
                total=spot_total+derivative-overlap
    risk=[{"wallet":w["id"],"valori":w["valori"],"saldi":w["saldi"]} for w in flex]
    return {"schema":ECONOMIC_SCHEMA,"stato":"CALCOLATO_CON_IPOTESI_TOPOLOGIA" if total is not None else "PARZIALE",
            "patrimonio":{"spot_eur":s(spot_total),"futures_equity_eur":s(derivative),
                          "totale_eur":s(total),"topologia":topology or "NON_ATTESTATA"},
            "esposizione":{"spot_eur_per_asset":{k:s(v) for k,v in spot.items()},
                           "netta_eur_per_asset":{k:s(v) for k,v in exposures.items()} if fx is not None and account.get("stato")=="RECENTE" and all("esposizione_usd" in p for p in positions) else None,
                           "lorda_eur_per_asset":{k:s(v) for k,v in gross.items()} if fx is not None and account.get("stato")=="RECENTE" and all("esposizione_usd" in p for p in positions) else None,
                           "posizioni_futures":positions},
            "rischio":{"wallet":risk,"limite":"Non è garanzia di liquidazione; collaterale condiviso da attestare"},
            "nessun_ordine":True}

def compare_scenarios(*, origin_eur, spot_exposure, available_eur, futures_signed_base, mark_usd,
                      usd_to_eur, price_path_usd, scenarios, book, fee_rate, funding_hourly,
                      horizon_hours, margin_class, collateral_usd, collateral_change_usd,
                      margin_mode, isolated_margin_usd=None, other_maintenance_usd=None, other_initial_usd=None):
    """Single-contract deterministic comparison on same origin, conditional assumptions.
    Price path is explicit (no inference of fill or realized P&L).
    Does not extrapolate past margin insufficiency; liquidation outcome stays unknown.
    """
    origin=n(origin_eur,positive=True); spot=n(spot_exposure,nonnegative=True)
    cash=n(available_eur,nonnegative=True); q0=n(futures_signed_base)
    mark=n(mark_usd,positive=True); fx=n(usd_to_eur,positive=True)
    fee=n(fee_rate,nonnegative=True); funding=n(funding_hourly); hours=n(horizon_hours,nonnegative=True)
    collateral=n(collateral_usd,nonnegative=True); shock=n(collateral_change_usd)
    if fee>=1 or margin_mode not in ("cross","isolated"): raise ValueError("parametri")
    if not isinstance(price_path_usd,list) or not price_path_usd: raise ValueError("percorso prezzi")
    path=[n(p,positive=True) for p in price_path_usd]
    results=[]
    for name, spec in scenarios.items():
        dq=n(spec.get("delta_futures_base",0)); ds=n(spec.get("delta_spot_eur",0))
        spot_cost=n(spec.get("spot_cost_eur",0),nonnegative=True)
        if spot+ds<0 or cash-ds-spot_cost<0:
            results.append({"nome":name,"stato":"DISPONIBILITA_SPOT_INSUFFICIENTE"}); continue
        exe=walk_book(book,dq,mark=mark)
        if exe["stato"]=="PROFONDITA_INSUFFICIENTE":
            results.append({"nome":name,**exe}); continue
        q=q0+dq; trading_fee=n(exe["nozionale"])*fee; slippage=n(exe["costo_vs_mark"])
        cost=trading_fee+slippage
        requirements=margin_requirements(abs(q)*mark,abs(q)*mark,margin_class,
                                         leverage_limit=spec.get("leva_massima"))
        initial=n(requirements["im_usd"])
        # Explicit funding of incremental margin from Spot cash; transfer internal.
        transfer=n(spec.get("trasferimento_collaterale_eur",0),nonnegative=True)
        if cash-ds-spot_cost-transfer<0:
            results.append({"nome":name,"stato":"FINANZIAMENTO_INSUFFICIENTE"}); continue
        eq=collateral+transfer/fx-cost
        isolated=n(isolated_margin_usd,nonnegative=True) if isolated_margin_usd is not None else None
        other=n(other_maintenance_usd,nonnegative=True) if other_maintenance_usd is not None else None
        # A known zero maintenance alone is insufficient to attest open-order IM.
        other_im=n(other_initial_usd,nonnegative=True) if other_initial_usd is not None else None
        if other is None or other_im is None or other_im<other or (margin_mode=="isolated" and isolated is None):
            results.append({"nome":name,"stato":"RISCHIO_NON_CALCOLABILE"}); continue
        cap=eq if margin_mode=="cross" else min(eq,isolated+transfer/fx-cost)
        if cap < initial or eq < initial+other_im:
            results.append({"nome":name,"stato":"MARGINE_INIZIALE_INSUFFICIENTE"}); continue
        breach=None
        for i,p in enumerate(path,1):
            elapsed=hours*D(i)/D(len(path))
            pnl=q*(p-mark); f=-q*funding*elapsed
            req=margin_requirements(abs(q)*p,abs(q)*mark,margin_class)
            mm=n(req["mm_usd"])
            total_eq=eq+pnl+f+shock*D(i)/D(len(path))
            pos_eq=cap+pnl+f if margin_mode=="isolated" else total_eq
            if (q!=0 and pos_eq<=mm) or ((q!=0 or other>0) and total_eq<=mm+other):
                breach=i; break
        base={"nome":name,"capitale_originario_eur":s(origin),"delta_spot_eur":s(ds),"quantita_futures_base":s(q),
              "esposizione_netta_iniziale_eur":s(spot+ds+q*mark*fx),"esposizione_lorda_iniziale_eur":s(spot+ds+abs(q)*mark*fx),
              "margine_iniziale_usd":s(initial),"margine_iniziale_altre_usd":s(other_im),
              "margine_mantenimento_altre_usd":s(other),"capitale_spot_residuo_eur":s(cash-ds-spot_cost-transfer),
              "collaterale_trasferito_eur":s(transfer),"costi_spot_eur":s(spot_cost),"commissione_futures_usd":s(trading_fee),
              "slippage_vs_mark_usd":s(slippage),"leva_nozionale_su_margine":s(abs(q)*mark/initial) if initial else None}
        if breach is not None:
            results.append({**base,"stato":"INSUFFICIENZA_MARGINE_SIMULATA","passo":breach,"patrimonio_finale_eur":None}); continue
        f=-q*funding*hours; pnl=q*(path[-1]-mark); spot_pnl=(spot+ds)*(path[-1]/mark-1)
        results.append({**base,"stato":"SIMULAZIONE_CONDIZIONALE","funding_netto_usd":s(f),"pnl_futures_usd":s(pnl),
                        "patrimonio_finale_eur":s(origin+spot_pnl-spot_cost+(pnl+f-cost+shock)*fx)})
    return {"schema":ECONOMIC_SCHEMA,"stato":"SOLO_PROVA","scenari":results,
            "limite":"Scenario mark-to-market, non chiusura eseguita; costi di uscita/conversione e altri rischi richiedono evidenze"}


def risk_alerts(account):
    """Provider values, not a forecast of the liquidation time."""
    if account.get("stato")!="RECENTE":
        return ["CONTO_FUTURES_"+str(account.get("stato","NON_ACQUISITO"))]
    alerts=[]
    for w in account.get("wallet",[]):
        if w.get("tipo")!="multiCollateralMarginAccount":continue
        v=w.get("valori",{})
        try:
            eq=n(v["marginEquity"]); mm=n(v["maintenanceMargin"],nonnegative=True)
            avail=n(v["availableMargin"])
            if mm>0 and eq<=mm:alerts.append({"tipo":"MARGINE_MANTENIMENTO_INSUFFICIENTE","wallet":w["id"],"equity_usd":s(eq),"mm_usd":s(mm)})
            if avail<=0 and mm>0:alerts.append({"tipo":"MARGINE_DISPONIBILE_NON_POSITIVO","wallet":w["id"],"available_usd":s(avail)})
        except (ValueError,KeyError,ArithmeticError):alerts.append({"tipo":"RISCHIO_NON_CALCOLABILE","wallet":w["id"]})
    return alerts


# Documented SEE mapping, snapshot 2026-11-13; no inference from global tiers.
# A missing symbol remains unclassified; extend from the official table, never
# by extrapolating from a similar asset. Fixed maturities have their own class.
EEA_CLASSES = {
    "PF_XBTUSD":"A", "PF_ETHUSD":"A", "PF_SOLUSD":"A", "PF_BNBUSD":"A",
    "PF_NEARUSD":"A", "PF_SUIUSD":"A", "PF_XRPUSD":"A", "PF_LINKUSD":"A",
    "PF_FETUSD":"B", "PF_RENDERUSD":"B", "PF_JUPUSD":"D",
    "PF_ADAUSD":"A","PF_AVAXUSD":"A","PF_DOGEUSD":"A","PF_DOTUSD":"A","PF_LTCUSD":"A","PF_UNIUSD":"A",
    "PF_AAVEUSD":"B","PF_ALGOUSD":"B","PF_APTUSD":"B","PF_ARBUSD":"B","PF_ATOMUSD":"B","PF_CRVUSD":"B",
    "PF_DASHUSD":"B","PF_ENAUSD":"B","PF_FILUSD":"B","PF_ONDOUSD":"B","PF_SEIUSD":"B","PF_TAOUSD":"B",
    "PF_TIAUSD":"B","PF_TONUSD":"B","PF_TRXUSD":"B","PF_VIRTUALUSD":"B","PF_WIFUSD":"B",
    "PF_AXSUSD":"C","PF_ASTERUSD":"C","PF_BONKUSD":"C","PF_FLOKIUSD":"C","PF_GALAUSD":"C","PF_JTOUSD":"C","PF_LDOUSD":"C","PF_SANDUSD":"C",
    "PF_APEUSD":"D","PF_CHZUSD":"D","PF_COMPUSD":"D","PF_DYDXUSD":"D","PF_EGLDUSD":"D","PF_ENSUSD":"D",
    "PF_KASUSD":"D","PF_KSMUSD":"D","PF_MANAUSD":"D","PF_STRKUSD":"D","PF_STXUSD":"D","PF_SUSHIUSD":"D",
    "PF_1INCHUSD":"E","PF_CAKEUSD":"E","PF_CELOUSD":"E","PF_CFXUSD":"E","PF_GMXUSD":"E","PF_MINAUSD":"E","PF_VETUSD":"E",
    "FF_XBTUSD":"A", "FF_ETHUSD":"A", "FF_SOLUSD":"B",
}
EEA_CLASS_DATE = "2026-11-13"
COLLATERAL_SOURCE = "https://support.kraken.com/articles/collateral-currencies-eea"
COLLATERAL_DATE = "2026-10-30"
# Haircut fractions, not fees; only the documented EEA currency list.
HAIRCUT = {k:D(v) for k,v in {
    "USD":"0","CAD":"0","EUR":"0","GBP":"0","AUD":"0","CHF":"0",
    "EURC":"0.01","USDC":"0.005","PAXG":"0.03","BTC":"0.01","ETH":"0.01",
    "ALGO":"0.1","FET":"0.1","ARB":"0.1","AVAX":"0.1","ADA":"0.075",
    "TIA":"0.1","LINK":"0.1","ATOM":"0.1","CRV":"0.1","DOGE":"0.075",
    "WIF":"0.2","ENA":"0.1","FARTCOIN":"0.2","FIL":"0.2","INJ":"0.2",
    "KAS":"0.2","LTC":"0.075","ONDO":"0.1","DOT":"0.075","KSM":"0.2",
    "MINA":"0.2","PEPE":"0.2","XRP":"0.05","SEI":"0.1","SHIB":"0.2",
    "SOL":"0.075","SPX":"0.2","GRT":"0.2","TRX":"0.1","UNI":"0.1"}.items()}

def eea_class(contract):
    if contract in EEA_CLASSES:
        return EEA_CLASSES[contract]
    if re.fullmatch(r"FF_(?:XBT|ETH|SOL)USD_[0-9]{6}",contract):
        return EEA_CLASSES[contract.rsplit("_",1)[0]]
    return None

def decimal_exact(v):
    """Accept the exact Fraction used by the existing USDC simulator."""
    from fractions import Fraction
    if isinstance(v,Fraction):
        return D(v.numerator)/D(v.denominator)
    return n(v)

def reconcile_assets(view, account, markets, topology):
    """Compute one patrimony, not a sum of notional, equity and collateral.

    Topology is an explicit account attestation attached to the observation;
    equality of two quantities alone does not establish a unified wallet.
    In unified mode the entire observed flex balance must match the Spot
    balance by asset. An ambiguous/partial mapping is a gap, not an estimate.
    """
    if view.get("stato")!="RECENTE" or account.get("stato")!="RECENTE":
        raise ValueError("fotografie Spot/Futures non recenti")
    if not isinstance(topology,dict) or set(topology)!={"tipo","fonte"} or topology["fonte"]!="ATTESTAZIONE_AUTORE" or topology["tipo"] not in ("SEPARATO","UNIFIED"):
        raise ValueError("topologia conto non attestata")
    fx=n(view["marks"]["fx"]["USD"]["eur"],positive=True)
    spot={}; prices={}; cash={}
    for token,row in view["base"].items():
        k=alias(token)
        if k in spot:raise ValueError("alias Spot duplicato")
        spot[k]=decimal_exact(row["q"]); prices[k]=decimal_exact(row["p"])
    for token,row in view["cash"].items():
        qty=n(row["saldo"],nonnegative=True)
        if token in spot:raise ValueError("saldo duplicato")
        cash[token]=qty; spot[token]=qty
        rate=view["marks"]["fx"].get(token)
        if rate is None and qty:raise ValueError("cambio non osservato")
        if rate is not None:prices[token]=n(rate["eur"],positive=True)
    original=sum((q*prices[k] for k,q in spot.items() if q),D(0))
    wallets=account["wallet"]
    flex=[w for w in wallets if w["tipo"]=="multiCollateralMarginAccount"]
    if len(flex)!=1:raise ValueError("wallet Multi-M univoco non attestato")
    active=flex[0]; values=active["valori"]
    portfolio=n(values["portfolioValue"])
    balance=n(values["balanceValue"])
    equity=n(values["marginEquity"])
    collateral=n(values["collateralValue"])
    im=n(values["initialMargin"],nonnegative=True)
    mm=n(values["maintenanceMargin"],nonnegative=True)
    im_orders=n(values["initialMarginWithOrders"],nonnegative=True)
    if im_orders<im or im<mm:raise ValueError("margini osservati incoerenti")
    holding=D(0); physical={}; physical_qty={}; active_assets={}; overlap=D(0)
    for row in active["saldi"]:
        k=alias(row["asset"]); q=n(row["quantity"]); value=n(row["value"]); cv=n(row["collateral"])
        if k in active_assets:raise ValueError("collaterale duplicato")
        if (q==0 and (value!=0 or cv!=0)) or (q*value<0):raise ValueError("saldo incoerente")
        if q>0 and not D(0)<=cv<=value:raise ValueError("collaterale incoerente")
        active_assets[k]={"quantity":s(q),"value_usd":s(value),"collateral_usd":s(cv)}
        if topology["tipo"]=="UNIFIED":
            if q<0 or spot.get(k,D(0))!=q:raise ValueError("sovrapposizione Unified non riconciliata")
            if q:overlap+=q*prices[k]
        else:
            physical[k]=physical.get(k,D(0))+value*fx
            physical_qty[k]=physical_qty.get(k,D(0))+q
    # Provider aggregate is authoritative; do not silently assume missing
    # currency rows account for an unexplained difference.
    if abs(sum((n(v["value_usd"]) for v in active_assets.values()),D(0))-balance)>D("0.02"):
        raise ValueError("balanceValue non riconciliato con saldi")
    if abs(sum((n(v["collateral_usd"]) for v in active_assets.values()),D(0))-collateral)>D("0.02"):
        raise ValueError("collateralValue non riconciliato con saldi")
    for w in wallets:
        if w is active:continue
        for row in w["saldi"]:
            q=n(row["quantity"])
            if not q:continue
            if topology["tipo"]=="UNIFIED":raise ValueError("wallet aggiuntivo Unified non riconciliato")
            if w["tipo"]!="cashAccount":raise ValueError("wallet non Multi-M non valorizzabile")
            k=alias(row["asset"])
            if k not in prices:
                candidates=[n(x["prezzo_quote"],positive=True)*n(x["eur_per_quote"],positive=True)
                    for x in view["marks"]["righe"].values() if alias(x["token"])==k]
                if not candidates or len(set(candidates))!=1:raise ValueError("holding senza prezzo univoco")
                prices[k]=candidates[0]
            value=q*prices[k];holding+=value;physical[k]=physical.get(k,D(0))+value
            physical_qty[k]=physical_qty.get(k,D(0))+q
    # In unified mode substitute the provider value for duplicate Spot assets,
    # retaining the non-overlapping Spot part. No addition of notional or PnL.
    total=original+portfolio*fx+holding-(balance*fx if topology["tipo"]=="UNIFIED" else D(0))
    bysym={x["contratto"]:x for x in markets["righe"]}
    positions={}
    for p in account["posizioni"]:
        sym=p["contratto"]; row=bysym.get(sym)
        if not row or row.get("ticker_stato")!="RECENTE" or row.get("catalogo_stato")!="RECENTE":
            raise ValueError("posizione senza mark recente: "+sym)
        if sym in positions:raise ValueError("posizione duplicata")
        q=n(p["size"],positive=True)*(1 if p["direzione"]=="long" else -1)
        # SEE linear size is denominated in base units (1 contract = 1 base).
        mark=n(row["ticker"]["mark_usd"],positive=True)
        entry=n(p["prezzo_ingresso"],positive=True)
        mode=p.get("modalita_margine_preferenza")
        lev=p.get("leva_massima_posizione") or p.get("leva_massima_preferenza")
        if mode not in ("cross","isolated"):raise ValueError("modalita margine non attestata")
        if mode=="isolated" and lev is None:raise ValueError("leva isolated non attestata")
        positions[sym]={"q":s(q),"entry":s(entry),"mark":s(mark),"mode":mode,
                        "leverage":lev,"asset":row["sottostante"]}
    return {"schema":"kdd_futures_reconciled_v001","stato":"CONDIZIONALE_TOPOLOGIA_ATTESTATA",
            "patrimonio_eur":s(total),"spot_eur":s(original),"futures_portfolio_eur":s(portfolio*fx),
            "holding_eur":s(holding),"sovrapposizione_eur":s(overlap),"usd_eur":s(fx),
            "spot_per_asset_eur":{k:s(q*prices[k]) for k,q in spot.items() if q},
            "saldo_flex_usd":s(balance),"portfolio_flex_usd":s(portfolio),
            "fisico_non_spot_quantita":{k:s(v) for k,v in physical_qty.items()},
            "topologia":topology,"posizioni":positions,"collaterale":active_assets,
            "fisico_non_spot_eur":{k:s(v) for k,v in physical.items()},
            "equity_margine_usd":s(equity),"collateral_value_usd":s(collateral),
            "im_osservato_usd":s(im),"mm_osservato_usd":s(mm),
            "im_ordini_riservato_usd":s(im_orders-im),"ordini":account["ordini"],
            "fonte_collaterale":COLLATERAL_SOURCE,"nessun_ordine":True}

def _margin_net(rows):
    """Net cross long/short on the same underlying; isolated never nets."""
    cross={}; isolated=[]
    for row in rows:
        if not row["q"]:continue
        if row["mode"]=="isolated":isolated.append(row);continue
        key=row["asset"]
        bucket=cross.setdefault(key,[[D(0),D(0)],[D(0),D(0)]])
        side=bucket[0 if row["q"]>0 else 1]
        side[0]+=row["im"];side[1]+=row["mm"]
    return (sum((max(v[0][0],v[1][0]) for v in cross.values()),D(0)),
            sum((max(v[0][1],v[1][1]) for v in cross.values()),D(0)),
            sum((v["im"] for v in isolated),D(0)),
            sum((v["mm"] for v in isolated),D(0)))

def compare_integrated(reconciled, spot_comparison, markets, books, specs, *, horizon_hours, paths, fx_usdc):
    """Same Spot simulator and one original capital for every multi-asset scenario.

    All orders are counterfactual. Funding held constant at an observed rate
    is an explicit assumption, not realized funding. Risk is assessed at every
    supplied path step, not guaranteed between points.
    """
    if reconciled["stato"]!="CONDIZIONALE_TOPOLOGIA_ATTESTATA":raise ValueError("patrimonio non riconciliato")
    origin=n(reconciled["patrimonio_eur"],positive=True); fx=n(reconciled["usd_eur"],positive=True)
    usdc=n(fx_usdc,positive=True); hours=n(horizon_hours,positive=True)
    if n(spot_comparison["capitale_iniziale_eur"])!=n(reconciled["spot_eur"]):
        raise ValueError("capitale Spot di altra fotografia")
    if not isinstance(paths,dict) or not paths:raise ValueError("percorso prezzi assente")
    factors={alias(k):[n(v,positive=True) for v in vv] for k,vv in paths.items()}
    lengths={len(v) for v in factors.values()}
    if len(lengths)!=1 or not next(iter(lengths)):raise ValueError("orizzonti discordanti")
    steps=next(iter(lengths))
    current=reconciled["posizioni"]; bysym={r["contratto"]:r for r in markets["righe"]}
    base_eq=n(reconciled["equity_margine_usd"]); reserve=n(reconciled["im_ordini_riservato_usd"],nonnegative=True)
    # Anchor unknown provider margin components independently to IM and MM.
    # Never assume that closing a modeled position releases an unidentified
    # requirement elsewhere in the account. The residual is conservative,
    # not a per-position allocation asserted by the exchange.
    initial_rows=[]
    for sym,old in current.items():
        market=bysym.get(sym)
        cls=eea_class(sym)
        if market is None or cls is None:raise ValueError("margine posizione iniziale non verificabile: "+sym)
        q=n(old["q"])
        req=margin_requirements(abs(q)*n(old["mark"]),abs(q)*n(old["entry"]),cls,
                                 leverage_limit=old["leverage"] if old["mode"]=="isolated" else None)
        initial_rows.append({"q":q,"asset":old["asset"],"mode":old["mode"],
                             "im":n(req["im_usd"]),"mm":n(req["mm_usd"])})
    ci0,cm0,ii0,im0=_margin_net(initial_rows)
    im_residual=max(D(0),n(reconciled["im_osservato_usd"])-ci0-ii0)
    mm_residual=max(D(0),n(reconciled["mm_osservato_usd"])-cm0-im0)
    if set(specs)!=set(spot_comparison["scenari"])-{"mantenimento"}:raise ValueError("scenari non raccordati")
    outputs={}
    for name,sp in spot_comparison["scenari"].items():
        spec=specs.get(name,{"operazioni":[],"trasferimento_usdc":"0"})
        if set(spec)!={"operazioni","trasferimento_usdc"} or not isinstance(spec["operazioni"],list):
            raise ValueError("scenario Futures non strutturato")
        transfer=n(spec["trasferimento_usdc"],nonnegative=True)
        if reconciled["topologia"]["tipo"]=="UNIFIED" and transfer:raise ValueError("trasferimento duplicato Unified")
        if transfer>n(sp["disponibile_per_valuta"]["USDC"]):raise ValueError("USDC non disponibile")
        ops={}
        for op in spec["operazioni"]:
            if set(op)!={"contratto","delta_base","fee_rate","mode","leva"} or op["contratto"] in ops:raise ValueError("operazione non univoca")
            ops[op["contratto"]]=op
        rows=[];cost=D(0);fees=D(0)
        for sym in sorted(set(current)|set(ops)):
            market=bysym.get(sym)
            if (not market or market["ticker_stato"]!="RECENTE" or market["catalogo_stato"]!="RECENTE"
                    or market["stato"]!="PUBBLICATO" or market["territorio"]=="VIETATO_IT"):
                raise ValueError("contratto non verificabile: "+sym)
            cls=eea_class(sym)
            if cls is None:raise ValueError("classe SEE non attestata: "+sym)
            mark=n(market["ticker"]["mark_usd"],positive=True); asset=market["sottostante"]
            if asset not in factors:raise ValueError("stress sottostante mancante: "+asset)
            old=current.get(sym); q0=n(old["q"]) if old else D(0)
            op=ops.get(sym); dq=n(op["delta_base"]) if op else D(0); q=q0+dq
            mode=op["mode"] if op else old["mode"]; lev=op["leva"] if op else old["leverage"]
            if mode not in ("cross","isolated") or old and mode!=old["mode"]:raise ValueError("cambio modalita non simulabile")
            if mode=="isolated" and lev is None:raise ValueError("leva isolated mancante")
            if market["tipo"]=="FIXED" and market.get("scadenza_utc") is None:raise ValueError("scadenza assente")
            if op and dq:
                fee=n(op["fee_rate"],nonnegative=True)
                if fee>=1:raise ValueError("fee non valida")
                exe=walk_book(books[sym],dq,mark=mark)
                if exe["stato"]!="STIMA_BOOK":raise ValueError("book insufficiente: "+sym)
                fill=n(exe["vwap"]); fees+=n(exe["nozionale"])*fee
                cost+=n(exe["costo_vs_mark"])+n(exe["nozionale"])*fee
            else:fill=mark
            if q0*q>0:
                retained=min(abs(q0),abs(q)); added=abs(q)-retained
                entry=(retained*n(old["entry"])+added*fill)/abs(q)
            else:entry=fill
            if market.get("max_position_size") is not None and abs(q)>n(market["max_position_size"]):
                raise ValueError("limite posizione superato")
            rate=D(0) if market["tipo"]=="FIXED" or q==0 else n(market["ticker"]["funding_assoluto_orario"])
            req=margin_requirements(abs(q)*mark,abs(q)*entry,cls,leverage_limit=lev if mode=="isolated" else None)
            rows.append({"sym":sym,"asset":asset,"q":q,"q0":q0,"entry":entry,"mark":mark,"mode":mode,
                         "class":cls,"rate":rate,"im":n(req["im_usd"]),"mm":n(req["mm_usd"])})
        ci,cm,ii,im=_margin_net(rows)
        transfer_eur=transfer*usdc
        # The transfer changes asset destination, not net wealth. Haircut
        # applies only to the collateral recognized for margin.
        transfer_margin=transfer_eur/fx*(1-HAIRCUT["USDC"])
        spot_after=n(sp["valore_iniziale_post_costi_eur"])
        spot_cost=n(spot_comparison["capitale_iniziale_eur"])-spot_after
        physical={k:n(v) for k,v in sp["allocazione_eur"].items()}
        physical.update({k:n(v) for k,v in sp["liquidita_eur"].items()})
        spot_physical=dict(physical)
        for k,v in reconciled["fisico_non_spot_eur"].items():physical[k]=physical.get(k,D(0))+n(v)
        for k,v in physical.items():
            if v and k not in ("EUR","USD","USDC","EURC","GBP","CHF","CAD","AUD") and k not in factors:
                raise ValueError("stress asset fisico mancante: "+k)
        collateral_values={k:n(v["value_usd"]) for k,v in reconciled["collaterale"].items()}
        collateral_recognized={k:n(v["collateral_usd"]) for k,v in reconciled["collaterale"].items()}
        equity=base_eq+transfer_margin-cost
        if reconciled["topologia"]["tipo"]=="UNIFIED":
            # Use observed weights for existing assets; newly acquired eligible
            # assets use documented SEE haircut as a conditional estimate.
            for k in set(collateral_values)|set(physical):
                if k not in HAIRCUT:continue
                before=collateral_values.get(k,D(0))
                delta=(spot_physical.get(k,D(0))-n(reconciled["spot_per_asset_eur"].get(k,"0")))/fx
                if before==0 and delta<0:continue
                weight=(collateral_recognized[k]/before if before>0 else 1-HAIRCUT[k])
                after=before+delta
                if after<0:raise ValueError("collaterale residuo non verificabile: "+k)
                equity+=delta*weight
                collateral_values[k]=after;collateral_recognized[k]=after*weight
        else:
            collateral_values["USDC"]=collateral_values.get("USDC",D(0))+transfer_eur/fx
            collateral_recognized["USDC"]=collateral_recognized.get("USDC",D(0))+transfer_margin
        # Existing isolated margin remains dedicated; current PnL cannot be
        # used twice by the cross pool. Funding is general wallet cash.
        isolated_current=sum((row["q"]*(row["mark"]-row["entry"]) for row in rows if row["mode"]=="isolated"),D(0))
        cross_equity=equity-ii-isolated_current
        breach=None
        if equity<ci+ii+reserve+im_residual or cross_equity<ci+reserve+im_residual:
            breach="MARGINE_INIZIALE_INSUFFICIENTE"
        total_after=None; final_funding=None; final_pnl=None
        net={k:v for k,v in physical.items() if k not in ("EUR","USD","USDC","EURC")}
        gross={k:abs(v) for k,v in net.items()}
        for row in rows:
            v=row["q"]*row["mark"]*fx; a=row["asset"]
            net[a]=net.get(a,D(0))+v;gross[a]=gross.get(a,D(0))+abs(v)
        for i in range(steps):
            if breach:break
            pnl=D(0);fund=D(0);ipnl=D(0);stress_rows=[]
            for row in rows:
                p=row["mark"]*factors[row["asset"]][i]; q=row["q"]
                change=q*(p-row["mark"]); f=-q*row["rate"]*hours*D(i+1)/D(steps)
                pnl+=change;fund+=f
                req=margin_requirements(abs(q)*p,abs(q)*row["entry"],row["class"])
                rr={**row,"mm":n(req["mm_usd"])}
                stress_rows.append(rr)
                if row["mode"]=="isolated":
                    pos_pnl=q*(p-row["entry"]);ipnl+=pos_pnl
                    if q and row["im"]+pos_pnl<=rr["mm"]:breach="INSUFFICIENZA_ISOLATED"
            _,cross_mm,_,iso_mm=_margin_net(stress_rows)
            collateral_shock=sum((v*(factors[k][i]-1) for k,v in collateral_recognized.items() if k in factors),D(0))
            eq=equity+pnl+fund+collateral_shock
            if (any(row["q"] for row in rows) or mm_residual) and eq<=cross_mm+iso_mm+mm_residual:breach="INSUFFICIENZA_CONTO"
            elif (cross_mm or mm_residual) and eq-ii-ipnl<=cross_mm+mm_residual:breach="INSUFFICIENZA_CROSS"
            if breach:break
            economic_shock=sum((v*(factors[k][i]-1) for k,v in physical.items() if k in factors),D(0))
            total_after=origin-spot_cost-cost*fx+economic_shock+(pnl+fund)*fx
            final_funding=fund;final_pnl=pnl
        outputs[name]={**sp,"capitale_originario_eur":s(origin),
            "stato_futures":breach or "SIMULAZIONE_CONDIZIONALE",
            "patrimonio_finale_eur":None if breach else s(total_after),
            "funding_futures_usd":None if breach else s(final_funding),"pnl_futures_usd":None if breach else s(final_pnl),
            "costi_futures_usd":s(cost),"fee_futures_usd":s(fees),
            "im_cross_usd":s(ci),"mm_cross_usd":s(cm),"im_isolated_usd":s(ii),"mm_isolated_usd":s(im),
            "im_ordini_riservato_usd":s(reserve),"im_residuo_non_attribuito_usd":s(im_residual),
            "mm_residuo_non_attribuito_usd":s(mm_residual),"equity_margine_usd":s(equity),
            "trasferimento_usdc":s(transfer),"usdc_residuo":s(n(sp["disponibile_per_valuta"]["USDC"])-transfer),
            "esposizione_netta_eur":{k:s(v) for k,v in net.items()},
            "esposizione_lorda_eur":{k:s(v) for k,v in gross.items()},
            "posizioni_futures":{row["sym"]:{k:s(v) if isinstance(v,D) else v for k,v in row.items()} for row in rows}}
    return {**spot_comparison,"modello":"SPOT_FUTURES_V1","capitale_iniziale_eur":s(origin),
            "scenari":outputs,"riconciliazione":reconciled,
            "limite":"Simulazione condizionale a prezzi e funding costante; non esecuzione. FX costante; "
                     "conversioni automatiche, interessi, margini aggiornati e liquidazione reale non garantiti."}


def compare_public(quadro, spot_comparison, markets, books, specs, *, horizon_hours, paths, fx_usdc):
    """Incremental hypothetical Futures legs only; no assumed empty account,
    available collateral, margin mode eligibility or actual total wealth."""
    hours=n(horizon_hours,positive=True)
    bysym={r["contratto"]:r for r in markets["righe"]}
    factors={alias(k):[n(v,positive=True) for v in vv] for k,vv in paths.items()}
    lengths={len(v) for v in factors.values()}
    if len(lengths)!=1 or not next(iter(lengths)):raise ValueError("orizzonti discordanti")
    outputs={}
    if set(specs)!=set(spot_comparison["scenari"])-{"mantenimento"}:raise ValueError("scenari discordanti")
    for name,sp in spot_comparison["scenari"].items():
        spec=specs.get(name,{"operazioni":[],"trasferimento_usdc":"0"})
        if n(spec["trasferimento_usdc"],nonnegative=True)!=0:raise ValueError("trasferimento non simulabile senza conto")
        rows={};cost=D(0);fees=D(0);pnl=D(0);fund=D(0);im=D(0);mm=D(0)
        for op in spec["operazioni"]:
            sym=op["contratto"];m=bysym[sym];q=n(op["delta_base"])
            if sym in rows:raise ValueError("contratto duplicato")
            if m["ticker_stato"]!="RECENTE" or m["catalogo_stato"]!="RECENTE" or m["stato"]!="PUBBLICATO" or m["territorio"]=="VIETATO_IT":
                raise ValueError("contratto non verificato")
            mark=n(m["ticker"]["mark_usd"],positive=True); asset=m["sottostante"]
            fee=n(op["fee_rate"],nonnegative=True)
            if fee>=1:raise ValueError("fee non valida")
            if not q:continue
            if m.get("max_position_size") is not None and abs(q)>n(m["max_position_size"]):raise ValueError("limite pubblico posizione superato")
            exe=walk_book(books[sym],q,mark=mark)
            if exe["stato"]!="STIMA_BOOK":raise ValueError("book insufficiente")
            fees+=n(exe["nozionale"])*fee;cost+=n(exe["costo_vs_mark"])+n(exe["nozionale"])*fee
            rate=D(0) if m["tipo"]=="FIXED" else n(m["ticker"]["funding_assoluto_orario"])
            pnl+=q*mark*(factors[asset][-1]-1);fund-=q*rate*hours
            cls=eea_class(sym); req=margin_requirements(abs(q)*mark,n(exe["nozionale"]),cls,leverage_limit=op["leva"]) if cls else None
            if req:im+=n(req["im_usd"]);mm+=n(req["mm_usd"])
            rows[sym]={"q":s(q),"mark":s(mark),"mode":op["mode"],"asset":asset,"requisiti_teorici":req}
        known=all(row["requisiti_teorici"] is not None for row in rows.values())
        outputs[name]={**sp,"capitale_originario_eur":None,"stato_futures":"SIMULAZIONE_PUBBLICA_INCREMENTALE",
            "patrimonio_finale_eur":None,"funding_futures_usd":s(fund),"pnl_futures_usd":s(pnl),
            "costi_futures_usd":s(cost),"fee_futures_usd":s(fees),"delta_ipotetico_futures_usd":s(pnl+fund-cost),
            "im_teorico_lordo_usd":s(im) if known else None,"mm_teorico_lordo_usd":s(mm) if known else None,
            "im_cross_usd":None,"mm_cross_usd":None,"im_isolated_usd":None,"mm_isolated_usd":None,
            "equity_margine_usd":None,"usdc_residuo":None,"posizioni_futures":rows,
            "accesso_individuale":"NON_ATTESTATO","rischio_conto":"NON_CALCOLABILE"}
    return {**spot_comparison,"modello":"SPOT_FUTURES_V1","riconciliazione":None,
            "capitale_iniziale_eur":spot_comparison["capitale_iniziale_eur"],"scenari":outputs,
            "limite":"Capitale indicato esclusivamente Spot. Gambe Futures incrementali ipotetiche, requisiti teorici lordi non margini del conto; nessuna disponibilita, rischio di liquidazione, accessibilita o patrimonio totale attestati."}
