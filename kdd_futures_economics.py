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
            expiry = r.get("lastTradingTime") or r.get("expiry") or r.get("expirationDate")
            if expiry is not None: expiry=moment(expiry).isoformat()
            row = {"contratto":sym,"sottostante":alias(base),"base":base,"quote":"USD","tipo":kind,
                   "scadenza_utc":expiry, "contract_size":s(n(r["contractSize"],positive=True)),
                   "tick_size":s(n(r["tickSize"],positive=True)),
                   "precisione_quantita":r.get("contractValueTradePrecision"),
                   "max_position_size":s(n(r["maxPositionSize"],positive=True)) if r.get("maxPositionSize") is not None else None,
                   "margin_levels_globali":r.get("marginLevels"), "retail_margin_levels_globali":r.get("retailMarginLevels"),
                   "classe_see":None, "fonte_classe_see":None, "accesso_individuale":"NON_ATTESTATO",
                   "territorio":"VIETATO_IT" if "IT" in (r.get("countriesBanned") or []) else "NON_ATTESTATO",
                   "stato":"SCADUTO" if r.get("isExpired") is True else "SOSPESO" if r.get("suspended") is True else
                       "PUBBLICATO" if r.get("tradeable") is True else "NON_NEGOZIABILE",
                   "catalogo_utc":moment(observed_catalog).isoformat(),
                   "ticker":None}
            t = by_ticker.get(sym)
            if t and tc[sym]==1 and t.get("pair")==r["pair"] and t.get("suspended") is False:
                last=moment(t["lastTime"])
                if last>moment(observed_ticker): raise ValueError("ticker futuro")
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
    return {"schema":MARKET_SCHEMA,"righe":rows,"fonte":"Kraken Futures instruments/tickers",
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
