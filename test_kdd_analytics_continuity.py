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
