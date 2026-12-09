"""Discriminating public-source and immutable historical analytics contracts."""
import copy
import datetime as dt
import tempfile
import unittest
from decimal import Decimal
from pathlib import Path
from unittest.mock import patch
import flusso_spot as spot
import kdd_futures_flow as futures
import kdd_network_defi as defi
import kdd_economic_sources as sources
import kdd_economics as econ
from scripts import kdd27_runtime as rt
from scripts import kdd_wallet_packet_g0 as wallet
from scripts import kdd_bridge_g2 as bridge

NOW=dt.datetime(2026,12,8,12,0,tzinfo=dt.timezone.utc)
T=NOW.timestamp()
PAIR="NEW/USD";KEY="NEWUSD"

def tape(ids, offsets, sides=None):
    rows=[["2","3",str(T+o),(sides or ["b"]*len(ids))[n],"m","",i] for n,(i,o) in enumerate(zip(ids,offsets))]
    result=spot.execution_tape(rows,PAIR,KEY,str(int(T*1e9)),T)
    return dict(coppia=PAIR,pair_key=KEY,osservato_utc=result["osservato_utc"],tape=result)

class AnalyticsTests(unittest.TestCase):
    def test_exact_overlap_gap_and_closed_window(self):
        a=tape([1,2,3],[-7201,-3601,-1800],["b","s","b"])
        b=tape([3,4],[-1800,-1])
        c=tape([7,8],[-1,0])
        h=spot.continuity([a,b,c],PAIR,KEY,intervals=[(T-3600,T-1800),(T-3600,T)])
        self.assertEqual([(r["id_da"],r["id_a"]) for r in h["segmenti"]],[(1,4),(7,8)])
        self.assertEqual(h["segmenti"][0]["cvd_relativo"],{"n":4,"delta_base":"6","delta_quote":"12"})
        self.assertEqual(h["intervalli_chiusi"][0]["stato"],"COMPLETO")
        self.assertEqual(h["intervalli_chiusi"][1]["stato"],"NON_COPERTO")
        self.assertEqual(h["lacune_tra_segmenti"],1)
        self.assertTrue(h["segmenti"][0]["punti_cvd_orari"])
    def test_conflict_and_legacy_samples(self):
        a=tape([1,2],[-50,-20])
        b=tape([2,3],[-20,0],["s","b"])
        self.assertEqual(spot.continuity([a,b],PAIR,KEY)["stato"],"NON_VERIFICATO")
        self.assertEqual(spot.continuity([dict(coppia=PAIR,pair_key=KEY)],PAIR,KEY)["stato"],"NON_RICOSTRUIBILE")
        other=copy.deepcopy(a);other["tape"]["pair_key"]="OTHER"
        self.assertEqual(spot.continuity([other],PAIR,KEY)["stato"],"NON_VERIFICATO")
    def test_fresh_reuse_and_packet_consumer(self):
        a=tape([1,2,3],[-14401,-901,-1])
        def no_fetch(*args,**kw):self.fail("new public request")
        result=spot.fetch_or_reuse(PAIR,KEY,periodic={"coppie":[a]},now=T+20,fetcher=no_fetch)
        self.assertEqual(result["richieste_trades"],0)
        self.assertEqual(result["osservato_utc"],a["osservato_utc"])
        p=wallet.spot_flow_evidence(result,PAIR,NOW,KEY)
        r=bridge.spot_flow_at_read(p,NOW+dt.timedelta(days=1),False,KEY)
        self.assertIsNone(r["delta_4h"])
        self.assertEqual(r["sequenza_esecuzioni"]["tipo"],"STORICO_NON_ATTESTA_FRESCHEZZA")
        with self.assertRaises(bridge.BridgeError):bridge.spot_flow_at_read(p,NOW,True,"WRONG")
        bad=copy.deepcopy(p);bad["sequenza_esecuzioni"]["segmenti"][0]["id_a"]+=1
        with self.assertRaises(bridge.BridgeError):bridge.spot_flow_at_read(bad,NOW,True,KEY)
    def test_actual_producer_schema_and_cursor(self):
        row=["2","3",str(T-1),"b","m","",100]
        def get(*args,**kwargs):return {KEY:[row],"last":"123"}
        x=spot.fetch(PAIR,KEY,now=T,fetcher=get,retain_tape=True)
        self.assertEqual(x["tape"]["cursor"],"123")
        self.assertEqual(x["tape"]["rows"][0][0],100)
    def test_archive_empty_and_historical_consumer(self):
        with tempfile.TemporaryDirectory() as d:
            h=rt.analytic_archive_context([(PAIR,KEY)],["NEW"],NOW,root=Path(d))
            self.assertEqual(h["spot"][0]["stato"],"NON_RICOSTRUIBILE")
            r=wallet.historic_analytics(h,[{"token":"NEW","analisi_4tf":{"coppia":PAIR,"pair_key":KEY}}],[],NOW)
            self.assertEqual(r["stato"],"STORICO_NON_ATTESTA_FRESCHEZZA")
            self.assertEqual(len(r["spot"]),1)
            self.assertEqual(wallet.historic_analytics(h,[{"token":"ZZZ","analisi_4tf":{"coppia":"ZZZ/USD","pair_key":"ZZZUSD"}}],[],NOW)["spot"],[])
    def test_fred_cpi_period_and_mutation(self):
        s=sources.US_MACRO_SERIES[0]
        self.assertEqual(s[2],"CPIAUCNS")
        r=sources._fred_csv("observation_date,CPIAUCNS\n2025-11-01,100\n2026-10-01,106\n2026-11-01,110\n2026-12-01,.\n",s,NOW)
        self.assertEqual(r["variazione_12m_pct"],10)
        self.assertEqual(r["periodo"],"2026-11")
        self.assertIsNone(r["pubblicato_utc"])
        sources._fred_read_valid(r,s,NOW)
        r["variazione_12m_pct"]=99
        with self.assertRaises(ValueError):sources._fred_read_valid(r,s,NOW)
    def test_event_origin_and_decision_distinction(self):
        desc={"url":"https://forum.example.test/latest.rss","tipo":"FORUM_GOVERNANCE"}
        xml='<rss version="2.0"><channel><item><title>Proposal</title><link>https://forum.example.test/t/proposal/1</link><pubDate>Tue, 08 Dec 2026 10:00:00 GMT</pubDate></item></channel></rss>'
        e=sources._project_rss_events(xml,desc,NOW)
        self.assertEqual(e[0]["stato_fatto"],"DISCUSSIONE_NON_DECISIONE")
        self.assertIsNone(e[0]["decisione_utc"])
        self.assertEqual(sources._project_rss_events(xml.replace("forum.example.test","evil.example.test"),desc,NOW),[])
    def test_defi_direction_budget_and_generic_catalog(self):
        self.assertIn("dailyIncomingVolume",defi._defi_url("solana","bridge_in",2))
        self.assertIn("dailyOutgoingVolume",defi._defi_url("solana","bridge_out",2))
        self.assertIn("pump-fun",defi._protocol_descriptors())
        self.assertIn("ondo-finance",defi._protocol_descriptors())
        rows={"posizioni":[{"token":"NEW","progetto_id":"new-project","reti_possibili":[]}],"candidati":[]}
        desc={"new-project":{"slug":"new-project","response_slug":"new-project","id":"123","gecko_id":"new-project","url":"https://example.test","chains":["solana"],"metrics":["fees"]}}
        with patch.object(defi,"_protocol_descriptors",return_value=desc):
            self.assertIn(("new-project","protocol_fees"),defi._metric_targets(rows,2))
            calls=[]
            def get(url):calls.append(url);raise OSError("fixture no source")
            x=defi.defi_collect(NOW,rows,None,get,version=2)
            self.assertLessEqual(len(calls),defi.DEFI_BUDGET)
            self.assertEqual(x["richieste"],len(calls))
            self.assertEqual(defi.defi_read(x,rows,NOW)["schema"],defi.DEFI_SCHEMA_V2)
    def test_regime_existing_one_classifier_does_not_infer_missing_market(self):
        r=econ.regime_integrato({}, {}, NOW,asset_evidence=[{"token":"NEW","coppia":PAIR,"scope":"CANDIDATO","trend":{"4H":"SALITA","1D":"DISCESA"},"spot":{}}])
        self.assertEqual(r["stato"],"INDETERMINATO")
        self.assertIsNone(r["lettura_per_asset"][0]["orientamento_4h_1d"])
        self.assertTrue(r["lettura_per_asset"][0]["contrari"])
        self.assertTrue(r["lettura_per_asset"][0]["lacune"])

    def test_two_successive_archived_spot_pages_use_persisted_cursor(self):
        import decision_desk as desk, sqlite3, zlib
        from scripts import kdd27_families as fam
        with tempfile.TemporaryDirectory() as d:
            store=rt.Store(Path(d))
            start=rt.instant()-dt.timedelta(minutes=3)
            store.setup_families("A",start,enable=True)
            pairs={KEY:{"wsname":PAIR,"status":"online","altname":KEY}}
            ticks={KEY:{"a":["2"],"b":["2"],"c":["2"],"o":"2","v":["10","1000"]}}
            for name,payload in (("wallet_spot",{"wallet":{"posizioni":[{"token":"NEW"}]}}),
                                 ("market_catalog",{"pairs":pairs,"tickers":ticks})):
                raw=rt.encode(payload);stamp=rt.iso(start);dig=rt.sha(raw)
                with store.connection() as c:
                    c.execute("INSERT INTO observations VALUES(?,?,?,?,?,?,?,?,?)",
                              (rt.sha(rt.encode(["fixture",name,stamp,dig])),"fixture",name,stamp,stamp,dig,
                               sqlite3.Binary(zlib.compress(raw)),len(raw),"OSSERVATO"))
            with store.connection() as c:c.execute("DELETE FROM jobs WHERE name!='spot_trades'")
            called=[]
            for n,ids in enumerate(([1,2,3],[3,4,5])):
                at=start+dt.timedelta(seconds=10+n*10)
                # Same overlap ID has identical economic contents and time.
                def fetch(endpoint,**kw):
                    self.assertEqual(endpoint,"Trades");called.append(kw.get("since"))
                    return {KEY:[["2","3",str(start.timestamp()+i),"b" if i%2 else "s","m","",i] for i in ids],
                            "last":str(1000+n)}
                with store.connection() as c:c.execute("UPDATE jobs SET next_due_s=? WHERE name='spot_trades'",(int(at.timestamp()),))
                with patch.object(desk,"NOW",return_value=at):
                    res=store.run_due(lambda name,rid,due:fam.collect(store,name,at,
                        overrides={"kraken":fetch,"max_calls":1}),at)
                self.assertEqual(res[0]["status"],"RIUSCITO")
            self.assertEqual(called,[None,"1000"])
            self.assertEqual(store.get_cursor("spot_trades")["tape_cursors"][KEY]["cursor"],"1001")
            h=rt.spot_history(PAIR,KEY,start,rt.instant(),root=Path(d))
            self.assertEqual(len(h["provenienza"]),2)
            self.assertEqual(h["segmenti"][0]["cvd_relativo"],{"n":5,"delta_base":"3","delta_quote":"6"})
            self.assertEqual(h["lacune_tra_segmenti"],0)
            from scripts import kdd_drive_exchange as ex
            q={"storico":["1"],"da":[start.date().isoformat()],"a":[start.date().isoformat()],
               "pair":[PAIR],"key":[KEY],"token":[""],"famiglia":["mercati"]}
            page=ex.analytic_archive_page(q,now=rt.instant(),root=Path(d))
            self.assertIn("SEGMENTI_ATTESTATI",page)
            self.assertIn("1000",str(called))
            self.assertIn("Nessun nuovo dato",page)
            self.assertEqual(store.status()["dossiers"],{})
            print("KDD102_SPOT_CONTINUITY",{"calls":called,"unique_fills":5,"archive_observations":2})

    def test_uk_official_news_source_and_at_read_legacy(self):
        import hashlib,json
        raw=json.dumps({"results":[{"title":"UK announces new financial sanctions",
          "link":"/government/news/uk-announces-new-financial-sanctions","public_timestamp":"2026-12-07T10:00:00Z"},
          {"title":"Unrelated story","link":"/government/news/unrelated","public_timestamp":"2026-12-07T10:00:00Z"}]})
        events=sources._uk_macro_news(raw,NOW)
        self.assertEqual(len(events),1)
        self.assertIsNone(events[0]["efficacia_confermata_utc"])
        def empty(spec):return {"id":spec[0],"fonte":spec[1],"categoria":spec[2],"stato":"RINVIATO_BUDGET","eventi":[],"acquisito_utc":None}
        legacy=[empty(x) for x in sources.MACRO_RELEASE_FEEDS]
        self.assertEqual(len(sources._macro_release_read(legacy,NOW)),2)
        uk=dict(empty(sources.UK_MACRO_RELEASE_FEED),stato="OSSERVATO",eventi=events,acquisito_utc=NOW.isoformat(),
                sha256_feed_originale=hashlib.sha256(raw.encode()).hexdigest(),
                stato_acquisizione="RISPOSTA_PUBBLICA_RICEVUTA_DAL_PRODUTTORE")
        self.assertEqual(sources._macro_release_read(legacy+[uk],NOW)[-1]["stato_alla_lettura"],"OSSERVATO")
        uk["eventi"][0]["fonte"]="https://example.test/government/news/uk-announces-new-financial-sanctions"
        with self.assertRaises(ValueError):sources._macro_release_read(legacy+[uk],NOW)

    def test_macro_periodic_uses_original_clock_and_source(self):
        import dossier_trade as producer
        import decision_desk as desk
        name,url,_=desk.FEEDS[0]
        link="https://www.federalreserve.gov/newsevents/pressreleases/monetary20261207a.htm"
        acquired=NOW-dt.timedelta(minutes=10)
        g={"fonte":producer.URL_GLOBAL,"aggiornato_sorgente_utc":acquired.timestamp(),
           "capitalizzazione_totale_usd":1000,"volume_24h_usd":10,"var_capitalizzazione_24h_pct":1}
        data={"global":g,"feed":[{"fonte":name,"link":link,"titolo":"FOMC statement",
                 "data":(NOW-dt.timedelta(days=1)).isoformat()}],
                 "fonti":[{"fonte":url,"stato":"OSSERVATO","osservato_utc":acquired.isoformat()}]}
        ext,src,reused=producer.periodic_macro_context({"feed":[]},data,NOW)
        self.assertTrue(reused)
        self.assertIs(ext["coingecko_global"],g)
        self.assertEqual(src["feed"][0]["link"],link)
        bad=copy.deepcopy(data);bad["global"]["aggiornato_sorgente_utc"]=(NOW-dt.timedelta(hours=3)).timestamp()
        bad["fonti"][0]["stato"]="NON_DISPONIBILE"
        ext,src,reused=producer.periodic_macro_context({"feed":[]},bad,NOW)
        self.assertFalse(reused)
        self.assertEqual(ext,{})
        self.assertEqual(src["feed"],[])
