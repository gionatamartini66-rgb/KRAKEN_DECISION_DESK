"""KDD-27 G2 family-scheduling and source contracts. Synthetic IO only."""
from __future__ import annotations
import datetime as dt
from pathlib import Path
import tempfile
import unittest
from unittest import mock
import zlib
import sqlite3
from scripts import kdd27_runtime as core
from scripts import kdd27_families as families

START=dt.datetime(2026,11,1,tzinfo=dt.timezone.utc)


class FamilyJobTests(unittest.TestCase):
    def setUp(self):
        self.tmp=tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.store=core.Store(Path(self.tmp.name))

    def insert(self,family,payload,when=START,state="OSSERVATO"):
        raw=core.encode(payload)
        ident=core.sha(core.encode([family,when.isoformat(),core.sha(raw)]))
        with self.store.connection() as c:
            c.execute("""INSERT INTO observations VALUES(?,?,?,?,?,?,?,?,?)""",
                      (ident,"fixture",family,core.iso(when),core.iso(when),
                       core.sha(raw),sqlite3.Binary(zlib.compress(raw)),len(raw),state))
        return ident

    def test_family_schedule_is_explicit_disabled_by_default_and_independent(self):
        self.assertEqual(self.store.status()["jobs"],[])
        self.store.setup_families("A",START,enable=False)
        statuses=self.store.family_coverage(START)
        self.assertGreaterEqual(len(statuses),12)
        self.assertEqual(set(statuses),set(families.SPECS))
        self.assertTrue(all(not item["attivo"] for item in statuses.values()))
        self.assertEqual(self.store.run_due(lambda *a:self.fail("not enabled"),START+
                                             dt.timedelta(days=30)),[])
        periods={name:value["periodo_s"] for name,value in statuses.items()}
        self.assertNotEqual(periods["wallet_spot"],periods["scanner"])
        self.assertNotEqual(periods["scanner"],periods["primary_events"])
        self.assertTrue(all(not spec["approved"] for spec in families.SPECS.values()))
        with self.assertRaises(ValueError):
            self.store.setup_families("A",START,enable=True)

    def test_30_days_source_cursors_and_scheduler_without_any_dossier(self):
        self.store.setup_families("A",START,enable=True)
        with self.store.connection() as c:
            c.execute("DELETE FROM jobs WHERE name NOT IN"
                      " ('wallet_spot','market_catalog','scanner')")
        counter={"wallet_spot":0,"market_catalog":0,"scanner":0}
        def worker(name,run_id,due):
            counter[name]+=1
            old=self.store.latest(name)
            old_cursor=((old or {}).get("payload") or {}).get("rotation",0)
            return {"payload":{"rotation":old_cursor+1},
                    "state":"OSSERVATO","observed_at":core.iso(due),
                    "cursor":{"rotation":old_cursor+1},
                    "metrics":{"source_calls":1,"source_bytes":32}}
        for hour in range(1,721):
            result=self.store.run_due(worker,START+dt.timedelta(hours=hour))
            self.assertTrue(all(row["status"]=="RIUSCITO" for row in result))
        self.assertEqual(counter,{"wallet_spot":720,"market_catalog":720,"scanner":120})
        self.assertEqual(self.store.status()["dossiers"],{})
        self.assertEqual(self.store.status()["observations"],1560)
        self.assertEqual(self.store.latest("scanner")["payload"]["rotation"],120)
        self.assertEqual(self.store.latest("wallet_spot")["payload"]["rotation"],720)
        self.assertEqual(self.store.latest("market_catalog")["payload"]["rotation"],720)
        with self.store.connection() as c:
            self.assertEqual(c.execute("SELECT COUNT(*) FROM gaps").fetchone()[0],0)
            self.assertEqual(c.execute("SELECT COUNT(*) FROM dossier_requests").fetchone()[0],0)

    def test_late_android_wake_records_individual_missed_windows(self):
        self.store.setup_families("A",START,enable=True)
        # Avoid performing public IO. Same timestamp, different independent intervals.
        now=START+dt.timedelta(days=31)
        results=self.store.run_due(lambda name,uid,due:{
            "payload":{"family":name},"observed_at":core.iso(now),
            "metrics":{"source_calls":0}},now)
        self.assertEqual(len(results),len(families.TRIAL_PERIODS))
        by_family={x["family"]:x["missed"] for x in results}
        self.assertGreater(by_family["wallet_spot"],by_family["scanner"])
        self.assertGreater(by_family["scanner"],by_family["primary_events"])
        with self.store.connection() as c:
            missed=dict(c.execute("SELECT name,count FROM gaps"))
            self.assertEqual(missed["wallet_spot"],by_family["wallet_spot"])
            self.assertEqual(missed["primary_events"],by_family["primary_events"])
        self.assertEqual(self.store.status()["dossiers"],{})

    def test_ttl_is_checked_at_consumer_even_when_sample_is_retained(self):
        ident=self.insert("market_catalog",{"pairs":{},"tickers":{}})
        recent=families.source(self.store,"market_catalog",START+dt.timedelta(minutes=5))
        self.assertEqual(recent["pairs"],{})
        self.assertTrue(self.store.latest("market_catalog")["observation_id"]==ident)
        with self.assertRaisesRegex(families.MissingSource,"FONTE_SCADUTA"):
            families.source(self.store,"market_catalog",START+dt.timedelta(hours=2))
        report=self.store.family_coverage(START+dt.timedelta(hours=2))
        self.assertEqual(report["market_catalog"]["stato"],"SCADUTO")
        self.assertEqual(self.store.status()["observations"],1)

    def test_recent_valid_sample_remains_usable_after_failed_provider_cycle(self):
        self.insert("market_catalog",{"pairs":{"X":1},"tickers":{}},START)
        self.insert("market_catalog",{"stato":"NON_ACQUISITO"},
                    START+dt.timedelta(minutes=9),state="NON_ACQUISITO")
        selected=families.source(self.store,"market_catalog",
                                 START+dt.timedelta(minutes=10))
        self.assertEqual(selected["pairs"],{"X":1})
        report=self.store.family_coverage(START+dt.timedelta(minutes=10))
        self.assertEqual(report["market_catalog"]["stato"],"RECENTE")
        self.assertEqual(report["market_catalog"]["ultimo_tentativo_stato"],
                         "NON_ACQUISITO")
        self.assertEqual(report["market_catalog"]["eta_s"],600)
        with self.assertRaises(families.MissingSource):
            families.source(self.store,"market_catalog",
                             START+dt.timedelta(hours=2))

    def test_missing_scanner_input_yields_zero_external_calls_not_fake_market(self):
        with mock.patch("decision_desk.kraken") as api:
            out=families.collect(self.store,"scanner",START)
        self.assertEqual(out["state"],"NON_ACQUISITO")
        self.assertEqual(out["metrics"]["source_calls"],0)
        self.assertIn("FONTE_ASSENTE",out["payload"]["motivo"])
        api.assert_not_called()

    def test_actual_wallet_and_catalog_adapters_use_bounded_original_producers(self):
        import decision_desk as desk
        wallet={"posizioni":[{"token":"BTC","quantita":"1"}]}
        with mock.patch.object(desk,"load",return_value=wallet):
            balance=families.collect(self.store,"wallet_spot",START,
                     overrides={"saldo":lambda:{"stato":"RIUSCITO"}})
        self.assertEqual(balance["state"],"OSSERVATO")
        self.assertEqual(balance["payload"]["wallet"],wallet)
        self.assertEqual(balance["metrics"]["source_calls"],0)
        called=[]
        def fake_kraken(endpoint,**kwargs):
            called.append(endpoint)
            return {}
        out=families.collect(self.store,"market_catalog",START,
                             overrides={"kraken":fake_kraken})
        self.assertEqual(called,["AssetPairs","Ticker"])
        self.assertEqual(out["metrics"]["source_calls"],2)
        self.assertEqual(out["state"],"OSSERVATO")

    def test_budget_enforced_before_a_third_request_even_if_supplier_fails(self):
        calls=[]
        def supplier(name):
            calls.append(name)
            if name=="FAIL":
                raise OSError("no network")
        bounded=families.BoundCalls(supplier,2)
        with self.assertRaises(OSError):
            bounded("FAIL")
        bounded("second")
        with self.assertRaises(families.ProducerBudget):
            bounded("forbidden")
        self.assertEqual(calls,["FAIL","second"])
        self.assertEqual(bounded.calls,2)

    def test_scanner_rotation_cursor_from_archived_observation(self):
        import ricerca_setup,mercati_spot,decision_desk as desk
        self.insert("market_catalog",{"pairs":{},"tickers":{}},START)
        visits=[]
        def fake_scan(markets,configuration,fetch,now,max_requests=24,*,previous=None):
            prior=(previous or {}).get("ciclo",0)
            visits.append(prior)
            return [],{"ciclo":prior+1,"richieste_ohlc_1h":0,
                       "copertura_progressiva_pct":None},{}
        with mock.patch.object(ricerca_setup,"scan",side_effect=fake_scan), \
             mock.patch.object(mercati_spot,"assemble",return_value=({},{})), \
             mock.patch.object(desk,"load",return_value={"scanner":{}}):
            for index in range(2):
                at=START+dt.timedelta(minutes=index+1)
                acquired=families.collect(self.store,"scanner",at,
                           overrides={"kraken":lambda *_a,**_k:self.fail("unexpected HTTP")})
                self.insert("scanner",acquired["payload"],at)
        self.assertEqual(visits,[0,1])
        self.assertEqual(self.store.latest("scanner")["payload"]["ricerca"]["ciclo"],2)


if __name__=="__main__":
    unittest.main()

class AutonomyTests(unittest.TestCase):
    setUp=FamilyJobTests.setUp
    insert=FamilyJobTests.insert
    def test_trial_expiry_and_private_gate(self):
        from scripts import kdd27_service as svc
        now=core.instant()
        svc.configure_trial(self.store,now+dt.timedelta(hours=1),now=now)
        self.assertEqual(self.store.run_due(lambda *a:self.fail("C bypass"),now),[])
        x=core.real_family_worker(self.store,"wallet_spot","test",0)
        self.assertEqual(x["state"],"RINVIATO_BUDGET")
        self.assertEqual(svc.tick(self.store,now+dt.timedelta(hours=2)),"INATTIVO")
        self.assertFalse(any(row[3] for row in self.store.status()["jobs"]))
        self.assertEqual(self.store.status()["dossiers"],{})

    def test_priority_and_crash_does_not_consume_siblings(self):
        from scripts import kdd27_service as svc
        now=core.instant()
        svc.configure_trial(self.store,now+dt.timedelta(hours=1),now=now)
        self.store.enqueue_dossier("explicit",now)
        events=[]
        def producer(*args):
            events.append("explicit")
            raise RuntimeError("fixture")
        self.assertEqual(svc.tick(self.store,now,producer=producer),"RICHIESTA_ESPLICITA")
        self.assertEqual(events,["explicit"])
        with self.assertRaises(KeyboardInterrupt):
            self.store.run_due(lambda *a:(_ for _ in ()).throw(KeyboardInterrupt()),
                               now,limit=1,reservation=lambda _:1)
        self.assertEqual(sum(r[2]>int(now.timestamp()) for r in self.store.status()["jobs"]),1)
        r=self.store.run_due(lambda n,i,d:{"payload":{"fixture":True},"observed_at":core.iso(now)},
                             now,limit=1,reservation=lambda _:1)
        self.assertEqual(len(r),1)
        self.assertEqual(svc.used_calls(self.store,now),2)
        with self.store.connection() as c:
            self.assertEqual(c.execute("SELECT COUNT(*) FROM runs WHERE status='INTERROTTO'").fetchone()[0],1)

    def test_alert_dedup_focus_and_history_replay(self):
        from scripts import kdd27_service as svc
        now=core.instant()
        svc.schema(self.store)
        def snap(v):return {"quotazioni_riesame":{"righe":[{"pair_key":"XBTUSD","pair":"BTC/USD","quote":"USD","prezzo_quote":str(v)}]}}
        self.insert("market_catalog",snap(100),now-dt.timedelta(minutes=20))
        self.insert("market_catalog",snap(104),now)
        self.assertEqual(len(svc.alerts(self.store,now)),1)
        self.assertEqual(svc.alerts(self.store,now),[])
        self.assertEqual(svc.focus(self.store,now),["XBTUSD"])
        self.assertEqual(svc.focus(self.store,now+dt.timedelta(hours=2)),[])
        root=Path(self.tmp.name)/"sync";root.mkdir()
        names=svc.export_pending(self.store,root)
        self.assertEqual(len(names),2)
        self.assertEqual(svc.export_pending(self.store,root),[])
        for name in names:
            self.assertEqual(core.sha((root/name).read_bytes()),name.split("_")[-1][:-5])
        with self.store.connection() as c:c.execute("DELETE FROM monitor_exports")
        self.assertEqual(svc.export_pending(self.store,root),names)
        self.assertEqual(len(list(root.iterdir())),2)
        page=svc.history(self.store,"market_catalog",limit=1)
        self.assertTrue(page["next_cursor"])
        self.assertEqual(len(svc.history(self.store,"market_catalog",page["next_cursor"],limit=1)["observations"]),1)
        self.assertIn("BTC/USD",svc.render_status(self.store))
        self.assertEqual(self.store.status()["dossiers"],{})

    def test_extra_preserves_due_and_dependency_order(self):
        from scripts import kdd27_service as svc
        now=core.instant()
        svc.configure_trial(self.store,now+dt.timedelta(hours=1),now=now)
        names=[]
        def worker(n,i,d):
            names.append(n)
            return {"payload":{"fixture":True},"observed_at":core.iso(now)}
        self.store.run_due(worker,now,reservation=lambda _:0)
        self.assertLess(names.index("market_catalog"),names.index("scanner"))
        self.assertLess(names.index("wallet_spot"),names.index("portfolio_4tf"))
        self.assertLess(names.index("scanner"),names.index("portfolio_4tf"))
        before=self.store.status()["jobs"]
        self.store.run_due(worker,now+dt.timedelta(seconds=1),limit=1,
                           reservation=lambda _:0,extra_family="spot_book")
        self.assertEqual(names[-1],"spot_book")
        self.assertEqual(before,self.store.status()["jobs"])

    def test_catalogue_reuse_preserves_metadata_clock(self):
        from unittest import mock
        import decision_desk as desk
        now=core.instant()
        old=now-dt.timedelta(minutes=10)
        pairs={"XBTUSD":{"status":"online","wsname":"XBT/USD"}}
        self.insert("market_catalog",{"pairs":pairs,"tickers":{},"catalogo_osservato_utc":core.iso(old)},old)
        calls=[]
        def fetch(endpoint,**kwargs):
            calls.append(endpoint)
            return {}
        with mock.patch.object(desk,"kraken",side_effect=fetch):
            result=families.collect(self.store,"market_catalog",now,overrides={"kraken":fetch})
        self.assertEqual(calls,["Ticker"])
        self.assertEqual(result["payload"]["catalogo_osservato_utc"],core.iso(old))
        self.assertTrue(result["payload"]["catalogo_riusato"])

    def test_independent_drive_copy_and_disabled_service_templates(self):
        from scripts import kdd27_service as svc
        import shutil
        now=core.instant()
        svc.schema(self.store)
        self.insert("market_catalog",{"value":1},now)
        root=Path(self.tmp.name)/"out";root.mkdir()
        files=svc.export_pending(self.store,root)
        downloaded=Path(self.tmp.name)/"download";downloaded.mkdir()
        path=downloaded/files[0];shutil.copyfile(root/files[0],path)
        with mock.patch("scripts.kdd_drive_exchange.EXCHANGE_ROOT",root):
            with self.assertRaises(ValueError):svc.verify_drive_copy(self.store,root/files[0],"fixture_id")
            ident=svc.verify_drive_copy(self.store,path,"fixture_id")
            self.assertTrue(ident)
            path.write_bytes(b"bad")
            with self.assertRaises(ValueError):svc.verify_drive_copy(self.store,path,"fixture_id")
        self.assertEqual(svc.status(self.store)["drive_verified_copies"],1)
        dest=Path(self.tmp.name)/"templates"
        svc.prepare_services(dest,"/fictional/root","/fictional/python","/fictional/bash","/fictional/bin/sv")
        for name in ("kdd-monitor","kdd-web"):
            self.assertTrue((dest/name/"down").exists())
            self.assertTrue((dest/name/"run").stat().st_mode & 0o100)

    def test_4tf_shared_queue_progression_churn_and_history(self):
        from scripts.test_kdd_portfolio_4tf import candles,catalogue
        import patrimonio_4tf
        now=dt.datetime(2026,11,1,17,31,tzinfo=dt.timezone.utc)
        self.insert("wallet_spot",{"wallet":{"posizioni":[{"token":"BTC"}]}},now)
        self.insert("market_catalog",{"pairs":catalogue(["BTC","ETH","SOL"]),"tickers":{}},now)
        short=[{"token":"BTC","pair_key":"PAIRBTC"},{"token":"ETH","pair_key":"PAIRETH"},
               {"token":"SOL","pair_key":"PAIRSOL"},{"token":"ALT","pair_key":"PAIRBTC"}]
        self.insert("scanner",{"shortlist":short},now)
        calls=[]
        def fetch(endpoint,**kw):
            self.assertEqual(endpoint,"OHLC")
            calls.append((kw["pair"],kw["interval"]))
            label={15:"15m",60:"1h",240:"4h",1440:"1d"}[kw["interval"]]
            return {kw["pair"]:candles(label,now=now),"last":0}
        def cycle(i,cap):
            at=now+dt.timedelta(seconds=i)
            out=families.collect(self.store,"portfolio_4tf",at,overrides={"kraken":fetch,"max_calls":cap})
            payload=out["payload"]
            ident=self.insert("portfolio_4tf",payload,at)
            with self.store.connection() as c:
                c.execute("INSERT OR REPLACE INTO cursors VALUES(?,?,?)",
                          ("portfolio_4tf",core.encode(out["cursor"]).decode(),core.iso(at)))
            return payload,ident
        with mock.patch.object(patrimonio_4tf.time,"sleep"):
            for i in range(1,7):
                payload,ident=cycle(i,2)
                self.assertEqual(len(payload["posizioni"]),1)
                self.assertEqual(len(payload["candidati"]),4)
                self.assertEqual(payload["candidati"][-1]["stato"],"COPPIA_NON_VERIFICATA")
                self.assertEqual(payload["posizioni"][0]["timeframe"],payload["candidati"][0]["timeframe"])
            self.assertEqual(len(calls),12)
            self.assertEqual(len(set(calls)),12)
            self.assertEqual(payload["copertura_periodica"]["aggiornati"],12)
            original=payload["candidati"][1]["timeframe"]["1H"]["rilevazione_utc"]
            # ETH exits; its immutable old sample remains readable.
            self.insert("scanner",{"shortlist":[short[0],short[2]]},now+dt.timedelta(seconds=7))
            out,_=cycle(8,2)
            self.assertNotIn("ETH",[r["token"] for r in out["candidati"]])
            with self.store.connection() as c:
                self.assertIsNotNone(c.execute("SELECT 1 FROM observations WHERE observation_id=?",(ident,)).fetchone())
            # Re-entry while closes are still valid: retrieve exact archived series, no new OHLC.
            self.insert("scanner",{"shortlist":short[:3]},now+dt.timedelta(seconds=9))
            out,_=cycle(10,2)
            self.assertEqual(len(calls),12)
            self.assertEqual(out["candidati"][1]["timeframe"]["1H"]["rilevazione_utc"],original)
            self.assertEqual(out["candidati"][1]["stato"],"COMPLETO")
            from scripts import kdd27_service as svc
            page=svc.render_status(self.store)
            self.assertIn("Candidato scanner",page)
            self.assertIn("ETH",page)
            self.assertIn("Stati alla raccolta",page)

    def test_g2_book_rotation_all_native_and_cross_legs(self):
        import decision_desk as desk
        names={"AAAUSD":"AAA/USD","AAAUSDC":"AAA/USDC","AAAEUR":"AAA/EUR",
               "BBBEUR":"BBB/EUR","BBBUSD":"BBB/USD","CCCUSDC":"CCC/USDC",
               "USDCUSD":"USDC/USD"}
        pairs={key:{"wsname":name,"status":"online","altname":key} for key,name in names.items()}
        tickers={key:{"a":["10"],"b":["10"],"c":["10"],"o":"10","v":["1","1000"]} for key in pairs}
        tickers["USDCUSD"]={"a":["1"],"b":["1"],"c":["1"],"o":"1","v":["1","1000"]}
        self.insert("wallet_spot",{"wallet":{"posizioni":[{"token":"AAA"},{"token":"BBB"}]}},START)
        self.insert("market_catalog",{"pairs":pairs,"tickers":tickers},START)
        self.insert("scanner",{"shortlist":[{"token":"CCC","pair_key":"CCCUSDC","pair":"CCC/USDC"}]},START)
        calls=[]
        def fetch(endpoint,**kw):
            self.assertEqual(endpoint,"Depth")
            calls.append(kw["pair"])
            return {kw["pair"]:{"bids":[["9","100"]],"asks":[["10","100"]]}}
        for i in range(4):
            at=START+dt.timedelta(seconds=i)
            with mock.patch.object(desk,"NOW",return_value=at):
                out=families.collect(self.store,"spot_book",at,overrides={"kraken":fetch,"max_calls":2})
            payload=out["payload"]
            self.assertEqual(payload["universo_coppie"],len(names))
            self.assertEqual(payload["copertura"],2)
            self.assertEqual(out["metrics"]["source_calls"],2)
            self.assertTrue(all(r["acquisizione_utc"]==at.isoformat() for r in payload["coppie"]))
            self.insert("spot_book",payload,at)
            with self.store.connection() as c:
                c.execute("INSERT OR REPLACE INTO cursors VALUES(?,?,?)",
                          ("spot_book",core.encode(out["cursor"]).decode(),core.iso(at)))
        self.assertEqual(set(calls[:7]),set(names))
        self.assertEqual(len(set(calls[:7])),7)
        self.assertEqual(calls[7],calls[0])

    def test_4tf_reuses_verified_scanner_hour_without_new_request(self):
        from scripts.test_kdd_portfolio_4tf import candles,catalogue
        import patrimonio_4tf,ricerca_setup,mercati_spot,grafico_4h
        now=dt.datetime(2026,11,1,17,31,tzinfo=dt.timezone.utc)
        self.insert("wallet_spot",{"wallet":{"posizioni":[{"token":"ETH"}]}},now)
        self.insert("market_catalog",{"pairs":catalogue(["ETH"]),"tickers":{}},now)
        calls=[]
        def fetch(endpoint,**kw):
            self.assertEqual(endpoint,"OHLC")
            calls.append((kw["pair"],kw["interval"]))
            label={15:"15m",60:"1h",240:"4h",1440:"1d"}[kw["interval"]]
            return {kw["pair"]:candles(label,now=now),"last":0}
        def scan(markets,conf,f,at,**kwargs):
            f("OHLC",pair="PAIRETH",interval=60)
            return [{"token":"ETH","pair_key":"PAIRETH"}],{"ciclo":1},{}
        with mock.patch.object(ricerca_setup,"scan",side_effect=scan),mock.patch.object(mercati_spot,"assemble",return_value=({},{})),mock.patch.object(patrimonio_4tf.time,"sleep"):
            s=families.collect(self.store,"scanner",now,overrides={"kraken":fetch})
            self.assertIn("PAIRETH",s["payload"]["ohlc_1h_verificato"])
            self.insert("scanner",s["payload"],now)
            p=families.collect(self.store,"portfolio_4tf",now+dt.timedelta(seconds=1),overrides={"kraken":fetch})["payload"]
        self.assertEqual(calls.count(("PAIRETH",60)),1)
        self.assertEqual(len(calls),4)
        self.assertEqual(p["posizioni"][0]["timeframe"],p["candidati"][0]["timeframe"])
        self.assertEqual(p["candidati"][0]["timeframe"]["1H"]["rilevazione_utc"],s["payload"]["ohlc_1h_verificato"]["PAIRETH"]["rilevazione_utc"])
