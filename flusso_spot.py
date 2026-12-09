"""Aggressione buy/sell da ultime esecuzioni pubbliche Kraken Spot.

Misura una FINESTRA CONOSCIUTA di trade recenti, non CVD storico continuo,
derivati, tutti gli exchange, ordini a book, né previsione di direzione.
"""
import datetime as dt
import math
from decimal import Decimal, InvalidOperation
import decision_desk as desk

FULL_SECONDS=4*3600
SHORT_SECONDS=15*60
MAX_ROWS=1000
MAX_LAG_SECONDS=300


def iso(seconds):
    return dt.datetime.fromtimestamp(seconds,dt.timezone.utc).isoformat(timespec='seconds')


def subset(rows, lower):
    eligible=[x for x in rows if x['t']>=lower]
    buy=sum(x['qval'] for x in eligible if x['side']=='b')
    sell=sum(x['qval'] for x in eligible if x['side']=='s')
    return {'numero_trade':len(eligible),
            'acquisti_aggressivi_quote':round(buy,4),
            'vendite_aggressive_quote':round(sell,4),
            'delta_quote':round(buy-sell,4),
            'percentuale_netto_su_volume':round(100*(buy-sell)/(buy+sell),2)
               if buy+sell>0 else None}


def volume_profile(rows):
    """Observed four-hour price distribution, not a liquidation heatmap."""
    if not rows:return None
    low=min(x["price"] for x in rows);high=max(x["price"] for x in rows)
    step=(high-low)/12 if high>low else 0
    bins={}
    for x in rows:
        j=min(11,int((x["price"]-low)/step)) if step else 0
        b=bins.setdefault(j,{"volume_base":0.,"volume_quote":0.,"n":0})
        b["volume_base"]+=x["qty"];b["volume_quote"]+=x["qval"];b["n"]+=1
    result=[]
    for j,b in sorted(bins.items()):
        result.append({"prezzo_da":low+j*step,"prezzo_a":high if j==11 else low+(j+1)*step,**b})
    poc=max(result,key=lambda b:b["volume_base"])
    return {"stato":"FINESTRA_4H_COPERTA","metodo":"12 fasce equiprezzo, POC per volume base",
            "fasce":result,"poc":dict(poc),"n_trade":len(rows),
            "limite":"Profilo osservato della sola coppia, non liquidita disponibile o livelli futuri."}


def analyze(trades, now, pair, chiusura_15m_utc=None, *, max_rows=MAX_ROWS):
    """La finestra 4h e completa solo se il primo trade precede l'inizio."""
    if not trades:
        return {'stato':'NESSUNA_ESECUZIONE','coppia':pair,
                'motivo':'Nessun trade restituito dalla sorgente'}
    if len(trades)>max_rows:
        return {'stato':'SCHEMA_NON_VALIDO','coppia':pair,
                'motivo':'Numero esecuzioni oltre il limite richiesto'}
    clean=[]
    try:
        for x in trades:
            if len(x)<5 or x[3] not in ('b','s'):raise ValueError('Lato trade non riconosciuto')
            price=float(x[0]);quantity=float(x[1]);timestamp=float(x[2])
            if not all(math.isfinite(y) and y>0 for y in (price,quantity,timestamp)):
                raise ValueError('Esecuzione invalida')
            if timestamp>now+2:raise ValueError('Trade con timestamp futuro')
            clean.append({'t':timestamp,'qval':price*quantity,'side':x[3],'price':price,'qty':quantity})
        if any(clean[i]['t']<clean[i-1]['t'] for i in range(1,len(clean))):
            raise ValueError('Esecuzioni fuori ordine cronologico')
    except (IndexError,TypeError,ValueError,OverflowError) as exc:
        return {'stato':'SCHEMA_NON_VALIDO','coppia':pair,
                'motivo':type(exc).__name__+': '+str(exc)[:120]}
    oldest=clean[0]['t'];last=clean[-1]['t']
    lag=now-last
    if lag>MAX_LAG_SECONDS:
        return {'stato':'SCADUTO','coppia':pair,
                'primo_trade_utc':iso(oldest),'ultimo_trade_utc':iso(last),
                'ritardo_ultimo_trade_secondi':round(lag),
                'motivo':'Ultima esecuzione oltre 5 minuti fa: non idonea a conferme in tempo reale'}
    complete4=oldest<=now-FULL_SECONDS
    complete15=oldest<=now-SHORT_SECONDS
    outcome={'stato':('COMPLETO_4H' if complete4 else 'FINESTRA_4H_NON_COPERTA'),
            'coppia':pair,'fonte':'Kraken public Trades',
            'fonte_documentazione':'https://docs.kraken.com/api/docs/rest-api/get-recent-trades',
            'copertura':'UNA coppia Kraken SPOT, non derivati, non altri exchange',
            'unita':'valuta di quotazione '+pair.split('/')[-1],
            'numero_trade_ottenuti':len(clean),
            'primo_trade_utc':iso(oldest),'ultimo_trade_utc':iso(last),
            'ritardo_ultimo_trade_secondi':round(lag),
            'durata_campione_secondi':round(last-oldest),
            'finestra_4h_completa':complete4,
            'delta_4h':subset(clean,now-FULL_SECONDS) if complete4 else None,
            'profilo_volumi_4h':volume_profile([x for x in clean if x['t']>=now-FULL_SECONDS]) if complete4 else None,
            'finestra_15m_completa':complete15,
            'delta_15m':subset(clean,now-SHORT_SECONDS) if complete15 else None,
            'nota':'Delta firmato dei trade buy - sell (lato riportato da Kraken). '
                   'Il limite del campione puo troncare la finestra. '
                   'NON è un CVD cumulativo continuo e non dimostra acquisti futuri.'}
    # La finestra rolling 15m NON coincide in generale con l'ultima candela
    # OHLC 15m chiusa. Solo la seconda permette un confronto temporale
    # corretto fra delta eseguito e movimento della candela specifica.
    closed={'stato':'RIFERIMENTO_MANCANTE'}
    if chiusura_15m_utc is not None:
        try:
            end=dt.datetime.fromisoformat(chiusura_15m_utc.replace('Z','+00:00'))
            if end.tzinfo is None:
                raise ValueError('Timezone obbligatoria')
            end=end.timestamp()
            if not math.isfinite(end) or end>now or end<=0:
                raise ValueError('Fine candela non valida')
            start=end-SHORT_SECONDS
            covered=oldest<=start and last>=end
            closed={'stato':'COMPLETA' if covered else 'NON_COPERTA',
                    'inizio_utc':iso(start),'fine_utc':iso(end),
                    'misure':subset([t for t in clean if t['t']<end],start) if covered else None,
                    'nota':'Intervallo [inizio, fine) della candela chiusa, NON degli ultimi 15 minuti mobili.'}
        except (TypeError,ValueError,OverflowError,AttributeError) as exc:
            closed={'stato':'RIFERIMENTO_NON_VALIDO','motivo':type(exc).__name__}
    outcome['candela_15m_chiusa']=closed
    return outcome


def _market_trades(result,pair_key,aliases):
    keys=[k for k in result if k!="last"]
    if len(keys)!=1 or keys[0] not in {pair_key,*aliases}:
        raise ValueError("Risposta Trades di mercato estraneo")
    trades=result[keys[0]]
    if not isinstance(trades,list) or len(trades)>MAX_ROWS:
        raise ValueError("Pagina Trades non valida")
    return trades


def _ids(rows):
    # Actual Kraken REST trade ID is the seventh field. Use identities, never
    # timestamps alone: two distinct fills can have identical price/size/time.
    if any(len(r)<7 or type(r[6]) is not int or r[6]<=0 for r in rows):
        raise ValueError("trade ID non attestato")
    if any(b[6]!=a[6]+1 for a,b in zip(rows,rows[1:])):
        raise ValueError("sequenza trade non contigua")
    return {r[6]:r for r in rows}


def fetch(pair, pair_key, now=None, chiusura_15m_utc=None, *, fetcher=None,
          aliases=(), max_pages=1, retain_tape=False, since_cursor=None):
    """Recent sample plus bounded forward pages, joined only by exact IDs.
    An incomplete backfill never replaces the original recent sample.
    """
    try:
        get=fetcher or desk.kraken
        params={"pair":pair_key,"count":MAX_ROWS}
        if since_cursor is not None:
            if not isinstance(since_cursor,str) or not since_cursor.isdecimal() or len(since_cursor)>30:
                raise ValueError("Cursore Trades non valido")
            params["since"]=since_cursor
        result=get('Trades',**params)
        if since_cursor is not None and (not str(result.get("last","")).isdecimal()
                or int(result["last"])<int(since_cursor)):
            raise ValueError("Cursore Trades retrogrado")
        observed=desk.NOW().timestamp() if now is None else now
        trades=_market_trades(result,pair_key,aliases)
        outcome=analyze(trades,observed,pair,chiusura_15m_utc=chiusura_15m_utc)
        if since_cursor is not None and len(trades)==MAX_ROWS:
            outcome.update(stato="PAGINA_STORICA_DA_CURSORE",finestra_4h_completa=False,
                finestra_15m_completa=False,delta_4h=None,delta_15m=None,profilo_volumi_4h=None,
                candela_15m_chiusa={"stato":"NON_COPERTA"})
        if trades and all(len(r)>=7 for r in trades):_ids(trades)
        pages=1
        coverage="CAMPIONE_RECENTE"
        if max_pages>1 and trades and outcome.get("stato")=="FINESTRA_4H_NON_COPERTA":
            # Start a minute before the target to prove the lower boundary.
            # If the budget cannot bridge the gap, keep the recent sample.
            try:
                recent=_ids(trades)
                if not recent:raise ValueError("sample empty")
                lower=observed-FULL_SECONDS
                if not outcome.get("finestra_15m_completa") or outcome.get("candela_15m_chiusa",{}).get("stato")=="NON_COPERTA":
                    lower=observed-SHORT_SECONDS
                    try:
                        close=dt.datetime.fromisoformat(chiusura_15m_utc.replace("Z","+00:00")).timestamp()
                        lower=min(lower,close-SHORT_SECONDS)
                    except (ValueError,TypeError,AttributeError):pass
                since=int((lower-60)*1_000_000_000)
                collected={}
                for _ in range(min(max_pages,3)-1):
                    pages+=1
                    page=get('Trades',pair=pair_key,count=MAX_ROWS,since=str(since))
                    batch=_market_trades(page,pair_key,aliases)
                    found=_ids(batch)
                    if not found:break
                    for key,value in found.items():
                        if key in collected and collected[key]!=value:raise ValueError("ID contrastante")
                        collected[key]=value
                    overlap=set(collected)&set(recent)
                    if overlap:
                        if any(collected[k]!=recent[k] for k in overlap):raise ValueError("overlap contrastante")
                        joined=collected|recent
                        merged=[joined[k] for k in sorted(joined) if k<=max(recent)]
                        _ids(merged)
                        expanded=analyze(merged,observed,pair,chiusura_15m_utc=chiusura_15m_utc,max_rows=3*MAX_ROWS)
                        if (expanded.get("finestra_4h_completa") or
                                expanded.get("finestra_15m_completa") or
                                expanded.get("candela_15m_chiusa",{}).get("stato")=="COMPLETA"):
                            outcome=expanded;coverage="PAGINE_CONTIGUE";trades=merged
                        break
                    nxt=int(page["last"])
                    if nxt<=since:raise ValueError("cursore non progressivo")
                    since=nxt
                if coverage!="PAGINE_CONTIGUE":coverage="BUDGET_O_COPERTURA_INSUFFICIENTE"
            except (ValueError,TypeError,KeyError,IndexError,RuntimeError,OSError,ArithmeticError):
                coverage="PAGINAZIONE_NON_VERIFICABILE"
        outcome["osservato_utc"]=iso(observed)
        outcome["richieste_trades"]=pages
        outcome["acquisizione_trades"]=coverage
        if coverage=="PAGINE_CONTIGUE":
            outcome["nota"]="Delta da pagine contigue con ID Kraken verificati; non CVD globale o previsione."
        if retain_tape and trades:
            try:
                outcome["pair_key"]=pair_key
                outcome["cursore_richiesto"]=since_cursor
                outcome["tape"] = execution_tape(trades,pair,pair_key,result.get("last"),observed)
            except (ValueError,TypeError,KeyError,ArithmeticError):
                outcome["tape_stato"]="IDENTITA_O_CONTINUITA_NON_ATTESTATA"
        return outcome
    except Exception as exc:
        return {'stato':'NON_DISPONIBILE','coppia':pair,
                'errore':type(exc).__name__,'motivo':str(exc)[:130]}


def catalog_aliases(asset_pairs, pair_key, pair):
    """Only aliases from an unambiguous native catalog; malformed rows are absent."""
    import serve
    try:
        meta=serve.spot_lookup(pair_key,serve.spot_catalog(lambda _:asset_pairs))
        if meta["pair"]==pair and meta["altname"]:
            return (meta["altname"],)
    except (ValueError,TypeError,KeyError,RuntimeError):
        pass
    return ()


def portfolio_context(positions, candidates, *, asset_pairs, previous=None, fetcher=None, pause=None, periodic=None):
    """Same native market as 4TF; reuse candidate requests, rotate three new holdings."""
    import serve
    out={"righe":[],"nuovi_mercati_massimi":3,"richieste_trades":0,"ultimo_approfondito":None}
    try:catalog=serve.spot_catalog(lambda _:asset_pairs)
    except (ValueError,TypeError,KeyError,RuntimeError):catalog={}
    reuse={}
    for card in candidates:
        flow=card.get("flusso_spot_kraken") or {}
        key=card.get("kraken_pair_key")
        if key in catalog and flow.get("coppia")==catalog[key]["pair"]:
            reuse[key]=flow
    eligible=[]
    for pos in positions:
        token=pos.get("token");key=pos.get("pair_key");pair=pos.get("coppia")
        row={"indice":pos.get("indice"),"token":token,"pair_key":key,"coppia":pair,"stato":"NON_DISPONIBILE"}
        out["righe"].append(row)
        if key not in catalog or catalog[key]["pair"]!=pair or desk.canonical(catalog[key]["base"])!=desk.canonical(token or ""):
            continue
        if key in reuse:
            row.update(stato="RIUSO_CANDIDATO",flusso=reuse[key])
        else:
            row["stato"]="RINVIATO_BUDGET";eligible.append((row,pos))
    cursor=previous.get("ultimo_approfondito") if isinstance(previous,dict) else None
    start=next((i+1 for i,(r,_) in enumerate(eligible) if r["token"]==cursor),0)
    for row,pos in (eligible[start:]+eligible[:start])[:3]:
        meta=catalog[row["pair_key"]]
        close=(pos.get("timeframe",{}).get("15m") or {}).get("chiusura_utc")
        flow=fetch_or_reuse(row["coppia"],row["pair_key"],periodic=periodic,chiusura_15m_utc=close,
                   aliases=(meta["altname"],) if meta["altname"] else (),max_pages=3,fetcher=fetcher,retain_tape=True)
        row.update(stato="CAMPIONATO",flusso=flow)
        out["richieste_trades"]+=flow.get("richieste_trades",1)
        out["ultimo_approfondito"]=row["token"]
        if pause:pause(.35)
    return out


def execution_tape(rows,pair,pair_key,cursor,observed):
    from scripts.kdd_wallet_packet_g0 import spot_execution_tape
    return spot_execution_tape(rows,pair,pair_key,cursor,observed)


def continuity(samples,pair,pair_key,*,intervals=()):
    from scripts.kdd_wallet_packet_g0 import spot_continuity
    return spot_continuity(samples,pair,pair_key,intervals=intervals)


def fetch_or_reuse(pair,pair_key,*,periodic=None,now=None,chiusura_15m_utc=None,**kwargs):
    moment=desk.NOW().timestamp() if now is None else now
    for sample in (periodic or {}).get("coppie",[]):
        if sample.get("pair_key")!=pair_key or sample.get("coppia")!=pair:continue
        try:
            tape=sample["tape"];observed=float(Decimal(tape["osservato_epoch"]))
            if not 0<=moment-observed<=MAX_LAG_SECONDS:continue
            if continuity([sample],pair,pair_key)["stato"]!="SEGMENTI_ATTESTATI":continue
            trades=[[p,q,t,side,"","",i] for i,t,p,q,side in tape["rows"]]
            result=analyze(trades,observed,pair,chiusura_15m_utc,max_rows=3*MAX_ROWS)
            # If the existing sample does not cover the requested interval,
            # retain the usual bounded backfill rather than claiming coverage.
            if not result.get("finestra_4h_completa"):continue
            if chiusura_15m_utc and result.get("candela_15m_chiusa",{}).get("stato")!="COMPLETA":continue
            return dict(result,pair_key=pair_key,tape=tape,osservato_utc=tape["osservato_utc"],
                        richieste_trades=0,acquisizione_trades="RIUSO_PERIODICO")
        except (ValueError,TypeError,KeyError,AttributeError,ArithmeticError):continue
    return fetch(pair,pair_key,now=now,chiusura_15m_utc=chiusura_15m_utc,**kwargs)
