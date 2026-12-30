"""Regression tests for genuine public Kraken Futures data shapes (synthetic only)."""
import datetime as dt
import json
import unittest
from unittest.mock import patch

import kdd_futures_flow as flow


class FuturesFlowTests(unittest.TestCase):
    def setUp(self):
        self.now = dt.datetime(2026, 11, 9, 17, 25, tzinfo=dt.timezone.utc)
        self.ticker = {
            "result": "success", "serverTime": "2026-11-09T17:24:35Z",
            "tickers": [{"symbol": "PF_XBTUSD", "suspended": False,
                         "fundingRate": -0.0123,
                         "fundingRatePrediction": 0.025,
                         "lastTime": "2026-11-09T17:24:30Z"}]}
        self.history = {
            "result": "success", "serverTime": "2026-11-09T17:24:35Z",
            "history": [
                {"time": "2026-11-09T17:24:30Z", "price": 74900, "size": "0.2",
                 "side": "buy", "type": "liquidation", "trade_id": 101, "uid": "exec-101"},
                {"time": "2026-11-09T17:24:20Z", "price": 74910, "size": "0.1",
                 "side": "sell", "type": "fill", "trade_id": 102, "uid": "exec-102"},
                {"time": "2026-11-09T17:23:20Z", "price": 74920, "size": "0.8",
                 "side": "buy", "type": "block", "trade_id": 103, "uid": "exec-103"}]}

    def fake_request(self, url, timeout=13):
        self.assertTrue(url.startswith(flow.BASE))
        self.assertEqual(timeout, 13)
        return json.dumps(self.ticker if url.endswith("tickers")
                          else self.history).encode()

    def test_public_funding_liquidations_vap_and_consumer(self):
        calls = []
        def request(url, timeout=13):
            calls.append(url)
            return self.fake_request(url, timeout)
        result = flow.collect(self.now.timestamp(), request=request)
        self.assertEqual(len(calls), 2)
        self.assertEqual(result["strumento"], "PF_XBTUSD")
        self.assertEqual(result["funding"]["stato"], "OSSERVATO")
        self.assertEqual(result["funding"]["funding_rate_grezzo"], "-0.0123")
        self.assertEqual(result["esecuzioni"]["stato"], "CAMPIONE_RECENTE")
        self.assertEqual(result["esecuzioni"]["n_liquidazioni_nel_campione"], 1)
        self.assertEqual(result["esecuzioni"]["n_block_nel_campione"], 1)
        self.assertEqual(result["esecuzioni"]["n_esecuzioni"], 3)
        # KDD-16: significant sampled concentration and liquidation size,
        # NOT a cross-exchange heatmap, open positions or identified whales.
        self.assertEqual(result["esecuzioni"]["size_totale_campione_grezza"], "1.1")
        self.assertEqual(result["esecuzioni"]["quota_size_top3_pct"], "100.000")
        self.assertEqual(result["esecuzioni"]["quota_size_liquidazioni_pct"], "18.182")
        self.assertEqual(result["esecuzioni"]["distribuzione_esecuzioni_per_tipo"]
                         ["liquidation"]["n"], 1)
        self.assertIsNotNone(result["esecuzioni"]["intensita_esecuzioni_minuto_nel_campione"])
        self.assertIn("controipotesi", result["esecuzioni"]["lettura_rischio"])
        self.assertEqual(sum(x["n_esecuzioni"] for x in
                             result["esecuzioni"]["profilo_volumi_campione"]), 3)
        self.assertEqual(result["heatmap"]["stato"], "NON_DISPONIBILE")
        read = flow.at_read(result, self.now)
        self.assertEqual(read["funding"]["stato"], "OSSERVATO")
        self.assertEqual(read["esecuzioni"]["n_liquidazioni_nel_campione"], 1)
        expired = flow.at_read(result, self.now + dt.timedelta(minutes=18))
        self.assertEqual(expired["funding"]["stato"], "SCADUTO")
        self.assertEqual(expired["esecuzioni"]["stato"], "SCADUTO")
        self.assertNotIn("funding_rate_grezzo", expired["funding"])
        self.assertNotIn("n_liquidazioni_nel_campione", expired["esecuzioni"])

    def test_sample_liquidation_share_is_recomputed_not_self_attested(self):
        import copy
        fresh=self._fresh()
        observed=fresh["esecuzioni"]
        self.assertEqual(observed["quota_size_liquidazioni_pct"],"18.182")
        altered=copy.deepcopy(fresh)
        altered["esecuzioni"]["quota_size_liquidazioni_pct"]="99.999"
        self.assertEqual(flow.at_read(altered,self.now)["esecuzioni"]["stato"],
                         "NON_VERIFICATO")
        altered=copy.deepcopy(fresh)
        altered["esecuzioni"]["distribuzione_esecuzioni_per_tipo"]["liquidation"]["n"]=99
        self.assertEqual(flow.at_read(altered,self.now)["esecuzioni"]["stato"],
                         "NON_VERIFICATO")
        stale=flow.at_read(fresh,self.now+dt.timedelta(minutes=20))
        self.assertNotIn("quota_size_liquidazioni_pct",stale["esecuzioni"])

    def test_zero_observed_liquidations_is_only_sample_zero(self):
        for row in self.history["history"]:
            row["type"] = "fill"
        out = flow.collect(self.now, request=self.fake_request)
        self.assertEqual(out["esecuzioni"]["n_liquidazioni_nel_campione"], 0)
        self.assertIn("non equivale a zero sul mercato", out["esecuzioni"]["limite"])

    def test_api_missing_duplicate_or_wrong_contract_fails_closed(self):
        self.ticker["tickers"] = [{"symbol": "PI_XBTUSD", "suspended": False,
                                  "fundingRate": .1, "fundingRatePrediction": .2}]
        out = flow.collect(self.now, request=self.fake_request)
        self.assertEqual(out["funding"]["stato"], "NON_VERIFICATO")
        self.assertEqual(out["esecuzioni"]["stato"], "CAMPIONE_RECENTE")
        source = self._fresh()
        source["strumento"] = "PI_XBTUSD"
        self.assertEqual(flow.at_read(source, self.now)["stato"], "NON_VERIFICATO")

    def _fresh(self):
        self.ticker["tickers"] = [{
            "symbol": "PF_XBTUSD", "suspended": False,
            "fundingRate": -.1, "fundingRatePrediction": .2,
            "lastTime": "2026-11-09T17:24:30Z"}]
        return flow.collect(self.now, request=self.fake_request)

    def test_stale_trades_and_malformed_types_are_not_attributed(self):
        self._fresh()
        for i, row in enumerate(self.history["history"]):
            row["time"] = "2026-11-09T16:00:00Z"
        bad = flow.collect(self.now, request=self.fake_request)
        self.assertEqual(bad["esecuzioni"]["stato"], "SCADUTO")
        self.assertEqual(bad["funding"]["stato"], "OSSERVATO")
        self.history["history"][0]["time"] = "2026-11-09T17:24:30Z"
        self.history["history"][0]["type"] = "unrecognized"
        bad = flow.collect(self.now, request=self.fake_request)
        self.assertEqual(bad["esecuzioni"]["stato"], "NON_VERIFICATO")

    def test_live_ordering_variance_is_sorted_without_dropping_trades(self):
        # Actual Kraken /history can be out of timestamp order.
        self.history["history"] = list(reversed(self.history["history"]))
        observed = flow.collect(self.now, request=self.fake_request)
        self.assertEqual(observed["esecuzioni"]["stato"], "CAMPIONE_RECENTE")
        self.assertEqual(observed["esecuzioni"]["n_esecuzioni"], 3)
        self.assertEqual(observed["esecuzioni"]["n_liquidazioni_nel_campione"], 1)
        self.assertEqual(observed["esecuzioni"]["primo_trade_utc"], "2026-11-09T17:23:20+00:00")

    def test_funding_nonfinite_and_trade_size_zero_fail_closed(self):
        self.ticker["tickers"][0]["fundingRate"] = "NaN"
        self.history["history"][0]["size"] = 0
        out = flow.collect(self.now, request=self.fake_request)
        self.assertEqual(out["funding"]["stato"], "NON_VERIFICATO")
        self.assertEqual(out["esecuzioni"]["stato"], "NON_VERIFICATO")

    def test_no_cross_exchange_whale_attribution(self):
        out = self._fresh()
        self.assertEqual(out["copertura"], "Solo perpetual BTC Kraken Futures, NON cross-exchange")
        self.assertNotIn("whale", json.dumps(out).lower().replace("identifica whale", ""))
        self.assertEqual(len(out["esecuzioni"]["tre_maggiori_esecuzioni"]), 3)

    def test_packet_consumes_same_futures_and_rechecks_age(self):
        from scripts import kdd_wallet_packet_g0 as pkt
        sample = self._fresh()
        when = self.now.isoformat()
        dossier = {"kraken_istantanea_utc": when,
                   "contesto_derivati_btc": {"strumento": "PF_XBTUSD",
                                            "flusso_futures": sample}}
        snapshot = {"rilevazione_utc": when, "feed": [], "trends": {}}
        evidence = pkt.analytic_evidence(snapshot, dossier, [], [], self.now)
        futures = evidence["derivati_btc"]["flusso_futures"]
        self.assertEqual(futures["esecuzioni"]["n_liquidazioni_nel_campione"], 1)
        self.assertEqual(futures["funding"]["funding_rate_grezzo"], "-0.1")
        expired = pkt.analytic_evidence(snapshot, dossier, [], [],
                                        self.now + dt.timedelta(minutes=18))
        self.assertEqual(expired["derivati_btc"]["flusso_futures"]["funding"]["stato"], "SCADUTO")

    def test_live_dossier_adapter_collects_without_private_calls(self):
        import dossier_trade as dtmod
        def mock_request(url, timeout=13):
            if "/api/charts/v1/analytics/" in url:
                raise OSError("legacy OI/CVD temporarily unavailable")
            return self.fake_request(url, timeout=timeout)
        with patch.object(dtmod.desk, "request", side_effect=mock_request), \
             patch.object(dtmod.time, "sleep"):
            result = dtmod.derivatives_context(self.now.timestamp())
        self.assertEqual(result["open-interest"]["errore"], "OSError")
        self.assertEqual(result["cvd"]["errore"], "OSError")
        self.assertEqual(result["flusso_futures"]["esecuzioni"]["n_liquidazioni_nel_campione"], 1)


    def test_read_time_funding_numeric_mutations_are_rejected(self):
        import copy
        source = self._fresh()
        for name in ("funding_rate_grezzo", "funding_rate_previsione_grezza"):
            for bad in ("NaN", "Infinity", "-Infinity", "nonsense", True, False,
                        float("nan"), float("inf"), None):
                with self.subTest(name=name, bad=str(bad)):
                    forged = copy.deepcopy(source)
                    forged["funding"][name] = bad
                    read = flow.at_read(forged, self.now)
                    self.assertEqual(read["funding"]["stato"], "NON_VERIFICATO")
                    self.assertNotIn("funding_rate_grezzo", read["funding"])
        self.assertEqual(flow.at_read(source, self.now)["funding"]
                         ["funding_rate_grezzo"], "-0.1")
        for bad in ("NaN", "Infinity", True, "no-number"):
            self.ticker["tickers"][0]["fundingRatePrediction"] = bad
            self.assertEqual(flow.collect(self.now, request=self.fake_request)
                             ["funding"]["stato"], "NON_VERIFICATO")

    def test_read_time_summary_counts_bins_and_raw_tape_cannot_disagree(self):
        import copy
        sample = self._fresh()
        self.assertEqual(sample["esecuzioni"]["n_liquidazioni_nel_campione"], 1)
        for name, bad in (("n_liquidazioni_nel_campione", 99),
                          ("n_liquidazioni_nel_campione", 99999),
                          ("n_esecuzioni", 99), ("n_block_nel_campione", -1),
                          ("durata_campione_secondi", float("inf"))):
            with self.subTest(name=name, bad=bad):
                forged = copy.deepcopy(sample)
                forged["esecuzioni"][name] = bad
                observed = flow.at_read(forged, self.now)["esecuzioni"]
                self.assertEqual(observed["stato"], "NON_VERIFICATO")
                self.assertNotIn("n_esecuzioni", observed)
        for name, bad in (("volume_size_grezzo", "9999999"),
                          ("n_esecuzioni", 99), ("prezzo_da", "-9")):
            with self.subTest(name=name):
                forged = copy.deepcopy(sample)
                forged["esecuzioni"]["profilo_volumi_campione"][0][name] = bad
                self.assertEqual(flow.at_read(forged, self.now)["esecuzioni"]
                                 ["stato"], "NON_VERIFICATO")
        for field, bad in (("size", "-1"), ("size", "Infinity"),
                           ("price", "NaN"), ("type", "fill")):
            forged = copy.deepcopy(sample)
            forged["esecuzioni"]["trade_normalizzati"][0][field] = bad
            self.assertEqual(flow.at_read(forged, self.now)["esecuzioni"]
                             ["stato"], "NON_VERIFICATO")
        for field in ("copertura", "richieste_pubbliche_massime", "heatmap"):
            forged = copy.deepcopy(sample)
            forged[field] = "market-wide liquidation heatmap"
            self.assertEqual(flow.at_read(forged, self.now)["stato"],
                             "NON_VERIFICATO")
        for section, label in (("funding", "unita"), ("funding", "limite"),
                               ("esecuzioni", "unita"), ("esecuzioni", "limite")):
            forged = copy.deepcopy(sample)
            forged[section][label] = "whales, USD notional, full heatmap"
            self.assertEqual(flow.at_read(forged, self.now)[section]["stato"],
                             "NON_VERIFICATO")

    def test_trade_ids_duplicates_conflicts_and_equal_time_price(self):
        import copy
        self.history["history"][1]["time"] = self.history["history"][0]["time"]
        self.history["history"][1]["price"] = self.history["history"][0]["price"]
        distinct = self._fresh()
        self.assertEqual(distinct["esecuzioni"]["n_esecuzioni"], 3)
        self.assertEqual(len(distinct["esecuzioni"]["trade_normalizzati"]), 3)
        # A byte-for-byte repeated public trade is counted only once.
        repeat = copy.deepcopy(self.history["history"][0])
        self.history["history"].append(repeat)
        duplicate = flow.collect(self.now, request=self.fake_request)
        self.assertEqual(duplicate["esecuzioni"]["n_esecuzioni"], 3)
        self.assertEqual(flow.at_read(duplicate, self.now)["esecuzioni"]
                         ["n_esecuzioni"], 3)
        self.history["history"][-1]["size"] = "0.9999"
        self.assertEqual(flow.collect(self.now, request=self.fake_request)
                         ["esecuzioni"]["stato"], "NON_VERIFICATO")
        self.history["history"][-1] = copy.deepcopy(repeat)
        self.history["history"][-1]["trade_id"] = 999  # same uid, different ID
        self.assertEqual(flow.collect(self.now, request=self.fake_request)
                         ["esecuzioni"]["stato"], "NON_VERIFICATO")
        del self.history["history"][-1]
        self.history["history"][0]["trade_id"] = None
        self.history["history"][0]["uid"] = None
        self.assertEqual(flow.collect(self.now, request=self.fake_request)
                         ["esecuzioni"]["stato"], "NON_VERIFICATO")

    def test_source_clock_consistency_and_staleness(self):
        import copy
        good = self._fresh()
        future = (self.now + dt.timedelta(minutes=20)).isoformat()
        self.ticker["tickers"][0]["lastTime"] = future
        self.assertEqual(flow.collect(self.now, request=self.fake_request)
                         ["funding"]["stato"], "NON_VERIFICATO")
        self.ticker["serverTime"] = future
        self.assertEqual(flow.collect(self.now, request=self.fake_request)
                         ["funding"]["stato"], "NON_VERIFICATO")
        del self.ticker["serverTime"]
        self.assertEqual(flow.collect(self.now, request=self.fake_request)
                         ["funding"]["stato"], "NON_VERIFICATO")
        self.history["serverTime"] = "2026-11-09T17:24:00Z"
        self.assertEqual(flow.collect(self.now, request=self.fake_request)
                         ["esecuzioni"]["stato"], "NON_VERIFICATO")
        self.history["serverTime"] = future
        self.assertEqual(flow.collect(self.now, request=self.fake_request)
                         ["esecuzioni"]["stato"], "NON_VERIFICATO")
        old = flow.at_read(good, self.now+dt.timedelta(minutes=18))
        self.assertEqual(old["esecuzioni"]["stato"], "SCADUTO")
        self.assertEqual(old["funding"]["stato"], "SCADUTO")
        self.assertNotIn("trade_normalizzati", old["esecuzioni"])
        self.assertNotIn("funding_rate_grezzo", old["funding"])
        tamper = copy.deepcopy(good)
        tamper["esecuzioni"]["ultimo_trade_utc"] = future
        self.assertEqual(flow.at_read(tamper, self.now)["esecuzioni"]["stato"],
                         "NON_VERIFICATO")

    def test_public_errors_zero_sample_and_old_oi_cvd(self):
        import urllib.error
        import dossier_trade
        from unittest.mock import patch
        for condition in ("http429", "http503", "invalid_json", "empty", "missing"):
            with self.subTest(condition=condition):
                def request(url, timeout=13):
                    if condition.startswith("http"):
                        raise urllib.error.HTTPError(url, int(condition[4:]), "blocked", None, None)
                    if condition == "invalid_json":
                        return b"{broken json"
                    data = dict(self.ticker if url.endswith("tickers") else self.history)
                    if condition == "empty":
                        data["history"] = []
                    if condition == "missing":
                        data.pop("serverTime", None)
                    return json.dumps(data).encode()
                result = flow.collect(self.now, request=request)
                if condition != "empty":
                    self.assertEqual(result["funding"]["stato"], "NON_VERIFICATO")
                self.assertEqual(result["esecuzioni"]["stato"], "NON_VERIFICATO")
        # Existing, independent OI/CVD data cannot be erased by tape failures.
        seen = []
        def request(url, timeout=13):
            seen.append(url)
            if "analytics/" in url:
                raise OSError("OI/CVD temporarily unavailable")
            raise urllib.error.HTTPError(url, 503, "futures tape unavailable", None, None)
        with patch.object(dossier_trade.desk, "request", side_effect=request), \
             patch.object(dossier_trade.time, "sleep"):
            result = dossier_trade.derivatives_context(self.now.timestamp())
        self.assertEqual(result["open-interest"]["errore"], "OSError")
        self.assertEqual(result["cvd"]["errore"], "OSError")
        self.assertEqual(result["flusso_futures"]["esecuzioni"]["stato"], "NON_VERIFICATO")
        self.assertEqual(sum("/derivatives/api/v3/" in x for x in seen), 2)

    def test_rt2_trade_id_int32_contract_at_collection_and_read(self):
        import copy
        for value in (1, 2147483647):
            with self.subTest(accepted=value):
                self.history["history"][0]["trade_id"] = value
                observed = flow.collect(self.now, request=self.fake_request)
                self.assertEqual(observed["esecuzioni"]["stato"], "CAMPIONE_RECENTE")
                after_wire = json.loads(json.dumps(observed))
                self.assertEqual(flow.at_read(after_wire, self.now)["esecuzioni"]
                                 ["n_esecuzioni"], 3)
        baseline = flow.collect(self.now, request=self.fake_request)
        for value in (2147483648, 0, True, False, -1, "1"):
            with self.subTest(rejected=repr(value)):
                self.history["history"][0]["trade_id"] = value
                captured = flow.collect(self.now, request=self.fake_request)
                self.assertEqual(captured["esecuzioni"]["stato"], "NON_VERIFICATO")
                poisoned = copy.deepcopy(baseline)
                poisoned["esecuzioni"]["trade_normalizzati"][0]["trade_id"] = value
                self.assertEqual(flow.at_read(poisoned, self.now)["esecuzioni"]
                                 ["stato"], "NON_VERIFICATO")
        self.history["history"][0]["trade_id"] = 2147483647
        duplicate = copy.deepcopy(self.history["history"][0])
        self.history["history"].append(duplicate)
        observed = flow.collect(self.now, request=self.fake_request)
        self.assertEqual(observed["esecuzioni"]["n_esecuzioni"], 3)
        self.assertEqual(flow.at_read(observed, self.now)["esecuzioni"]["n_esecuzioni"], 3)

    def test_rt2_raw_funding_engineering_quarantine_acquire_and_read(self):
        import copy
        # This is engineering anomaly quarantine, not Kraken's contractual limit.
        self.assertEqual(str(flow.MAX_ABS_FUNDING_RAW), "1")
        for field, persisted in (("fundingRate", "funding_rate_grezzo"),
                                 ("fundingRatePrediction", "funding_rate_previsione_grezza")):
            for value in ("0.000001", "-0.0123", "0", "1", "-1"):
                with self.subTest(field=field, accepted=value):
                    self._fresh()
                    self.ticker["tickers"][0][field] = value
                    captured = flow.collect(self.now, request=self.fake_request)
                    self.assertEqual(captured["funding"]["stato"], "OSSERVATO")
                    wire = json.loads(json.dumps(captured))
                    read = flow.at_read(wire, self.now)
                    self.assertEqual(read["funding"]["stato"], "OSSERVATO")
                    self.assertEqual(read["funding"][persisted], value)
            for bad in ("1.000000000001", "-1.000000000001", "1E+308",
                        "1E+1000", "-1E+308", "NaN", "Infinity", True, None):
                with self.subTest(field=field, rejected=repr(bad)):
                    valid = self._fresh()
                    self.ticker["tickers"][0][field] = bad
                    captured = flow.collect(self.now, request=self.fake_request)
                    self.assertEqual(captured["funding"]["stato"], "NON_VERIFICATO")
                    if bad in ("1.000000000001", "-1.000000000001", "1E+308",
                               "1E+1000", "-1E+308"):
                        self.assertEqual(captured["funding"]["motivo"],
                                         "FUNDING_FUORI_SOGLIA_INGEGNERISTICA")
                    mutated = copy.deepcopy(valid)
                    mutated["funding"][persisted] = bad
                    after_wire = json.loads(json.dumps(mutated))
                    read = flow.at_read(after_wire, self.now)
                    self.assertEqual(read["funding"]["stato"], "NON_VERIFICATO")
                    self.assertNotIn("funding_rate_grezzo", read["funding"])
                    if bad in ("1.000000000001", "-1.000000000001", "1E+308",
                               "1E+1000", "-1E+308"):
                        self.assertEqual(read["funding"]["motivo"],
                                         "FUNDING_FUORI_SOGLIA_INGEGNERISTICA")

    def test_futures_two_read_passes_provenance_fresh_stale_and_tampered(self):
        import copy
        source = self._fresh()
        first = flow.at_read(source, self.now)
        self.assertEqual(first["stato"], "EVIDENZE_CON_LIMITI")
        self.assertEqual(first["fonte_ticker"], flow.BASE + "tickers")
        self.assertEqual(first["fonte_trades"],
                         flow.BASE + "history?symbol=" + flow.SYMBOL)
        self.assertEqual(first["richieste_pubbliche_massime"], 2)
        second = flow.at_read(json.loads(json.dumps(first)), self.now)
        self.assertEqual(second["funding"]["stato"], "OSSERVATO")
        self.assertEqual(second["esecuzioni"]["stato"], "CAMPIONE_RECENTE")
        self.assertEqual(second, first)
        old = flow.at_read(first, self.now + dt.timedelta(minutes=18))
        old_again = flow.at_read(json.loads(json.dumps(old)),
                                 self.now + dt.timedelta(minutes=18))
        self.assertEqual(old_again["funding"]["stato"], "SCADUTO")
        self.assertEqual(old_again["esecuzioni"]["stato"], "SCADUTO")
        self.assertEqual(old_again, old)
        self.assertNotIn("funding_rate_grezzo", old_again["funding"])
        self.assertNotIn("n_liquidazioni_nel_campione", old_again["esecuzioni"])
        for field, poison in (("fonte_ticker", "https://wrong.example"),
                              ("fonte_trades", "https://wrong.example"),
                              ("richieste_pubbliche_massime", 999)):
            modified = copy.deepcopy(first)
            modified[field] = poison
            self.assertEqual(flow.at_read(modified, self.now)["stato"],
                             "NON_VERIFICATO")
        modified = copy.deepcopy(first)
        modified["funding"]["funding_rate_grezzo"] = "1E+1000"
        self.assertEqual(flow.at_read(modified, self.now)["funding"]["stato"],
                         "NON_VERIFICATO")
        modified = copy.deepcopy(first)
        modified["esecuzioni"]["n_liquidazioni_nel_campione"] = 99
        self.assertEqual(flow.at_read(modified, self.now)["esecuzioni"]["stato"],
                         "NON_VERIFICATO")


    def test_real_producer_serialized_packet_and_bridge_revalidate(self):
        import copy
        import dossier_trade
        from scripts import kdd_wallet_packet_g0 as wallet
        from scripts import kdd_bridge_g2 as bridge
        # The legacy fixture imports the packet module by its top-level name.
        # Reuse the already-loaded package module without external PYTHONPATH.
        with patch.dict("sys.modules", {"kdd_wallet_packet_g0": wallet}):
            from scripts import test_kdd_wallet_packet_g0 as fixture_mod

        fixture = fixture_mod.WalletPacketG0Tests(
            "test_wallet_first_all_assets_even_if_quote_missing")
        fixture.setUp()
        self.addCleanup(fixture.doCleanups)
        fixture._analytic_fixture()
        moment = fixture_mod.T
        def ts(s):
            return (moment - dt.timedelta(seconds=s)).isoformat()
        self.ticker["serverTime"] = ts(5)
        self.ticker["tickers"][0]["lastTime"] = ts(9)
        self.history["serverTime"] = ts(5)
        for i, item in enumerate(self.history["history"]):
            item["time"] = ts(10 + i*5)
        def request(url, timeout=13):
            if "/api/charts/" in url:
                raise OSError("OI/CVD synthetic offline")
            return self.fake_request(url, timeout)
        with patch.object(dossier_trade.desk, "request", side_effect=request), \
             patch.object(dossier_trade.time, "sleep"):
            producer = dossier_trade.derivatives_context(moment.timestamp())
        self.assertEqual(producer["flusso_futures"]["esecuzioni"]["stato"],
                         "CAMPIONE_RECENTE")
        # Keep existing OI/CVD fixture; attach only the new public producer.
        fixture.dossier["contesto_derivati_btc"]["flusso_futures"] = producer["flusso_futures"]
        fixture.dump()
        pkt = wallet.build(fixture.root, now=moment)
        self.assertEqual(pkt["evidenze_multifonte"]["derivati_btc"]["open-interest"]
                         ["stato"], "DISPONIBILE")
        self.assertEqual(pkt["evidenze_multifonte"]["derivati_btc"]["cvd"]["stato"],
                         "DISPONIBILE")
        def bundle(packet):
            return {"schema": bridge.SCHEMA_BUNDLE, "packet": packet,
                    "packet_sha256": bridge.digest(packet),
                    "preparato_utc": moment.isoformat(timespec="seconds")}
        wire = json.loads(json.dumps(bundle(pkt)))
        current = bridge.read_context(wire, now=moment)
        self.assertEqual(current["flusso_futures_alla_lettura"]["funding"]
                         ["stato"], "OSSERVATO")
        self.assertEqual(current["flusso_futures_alla_lettura"]["esecuzioni"]
                         ["stato"], "CAMPIONE_RECENTE")
        self.assertEqual(current["flusso_futures_alla_lettura"]["esecuzioni"]
                         ["n_liquidazioni_nel_campione"], 1)
        stale = bridge.read_context(wire, now=moment+dt.timedelta(minutes=18))
        self.assertEqual(stale["flusso_futures_alla_lettura"]["esecuzioni"]
                         ["stato"], "SCADUTO")
        self.assertNotIn("n_esecuzioni",
                         stale["flusso_futures_alla_lettura"]["esecuzioni"])
        # Tamper dossier before actual packet build, not a fake processor.
        fixture.dossier["contesto_derivati_btc"]["flusso_futures"][
            "esecuzioni"]["n_liquidazioni_nel_campione"] = 99
        fixture.dump()
        bad_source_pkt = wallet.build(fixture.root, now=moment)
        self.assertEqual(bad_source_pkt["evidenze_multifonte"]["derivati_btc"]
                         ["flusso_futures"]["esecuzioni"]["stato"], "NON_VERIFICATO")
        # Tamper a valid packet, recompute local transport digest, then read.
        attacked = copy.deepcopy(wire)
        attacked["packet"]["evidenze_multifonte"]["derivati_btc"]["flusso_futures"][
            "esecuzioni"]["n_liquidazioni_nel_campione"] = 99
        attacked["packet_sha256"] = bridge.digest(attacked["packet"])
        context = bridge.read_context(attacked, now=moment)
        self.assertEqual(context["flusso_futures_alla_lettura"]["esecuzioni"]
                         ["stato"], "NON_VERIFICATO")
        self.assertNotIn("n_liquidazioni_nel_campione",
                         context["flusso_futures_alla_lettura"]["esecuzioni"])
        # Out-of-domain funding cannot recover a positive verdict after
        # read-back of the serialized GPT handoff and renewed local digest.
        poisoned_funding = copy.deepcopy(wire)
        poisoned_funding["packet"]["evidenze_multifonte"]["derivati_btc"][
            "flusso_futures"]["funding"]["funding_rate_grezzo"] = "1E+308"
        poisoned_funding["packet_sha256"] = bridge.digest(poisoned_funding["packet"])
        consumed = bridge.read_context(
            json.loads(json.dumps(poisoned_funding)), now=moment)
        self.assertEqual(consumed["flusso_futures_alla_lettura"]["funding"]
                         ["stato"], "NON_VERIFICATO")
        self.assertEqual(consumed["flusso_futures_alla_lettura"]["funding"]
                         ["motivo"], "FUNDING_FUORI_SOGLIA_INGEGNERISTICA")
        self.assertNotIn("funding_rate_grezzo",
                         consumed["flusso_futures_alla_lettura"]["funding"])
        # Dossier tamper, before packet build, also fails on real consumer.
        fixture.dossier["contesto_derivati_btc"]["flusso_futures"][
            "funding"]["funding_rate_previsione_grezza"] = "1E+1000"
        fixture.dump()
        bad_funding_packet = wallet.build(fixture.root, now=moment)
        self.assertEqual(bad_funding_packet["evidenze_multifonte"]["derivati_btc"]
                         ["flusso_futures"]["funding"]["stato"], "NON_VERIFICATO")
        # Existing OI/CVD and other asset rows survive quarantine.
        self.assertEqual(bad_funding_packet["evidenze_multifonte"]["derivati_btc"]
                         ["open-interest"]["stato"], "DISPONIBILE")
        self.assertEqual(bad_funding_packet["patrimonio"]["n_posizioni"], 3)
        # An old packet without Futures remains usable, but not verified.
        old = copy.deepcopy(wire)
        del old["packet"]["evidenze_multifonte"]["derivati_btc"]["flusso_futures"]
        old["packet_sha256"] = bridge.digest(old["packet"])
        self.assertEqual(bridge.read_context(old, now=moment)
                         ["flusso_futures_alla_lettura"]["stato"], "NON_VERIFICATO")

    def test_multicontract_public_catalog_rotation_series_and_reader(self):
        import copy
        import urllib.parse
        calls=[]
        now=self.now
        end=int(now.timestamp())//3600*3600
        stamp=(now-dt.timedelta(seconds=2)).isoformat()
        tokens=["BTC","SOL","ADA","ETH","DOGE"]
        symbols={t:"PF_"+("XBT" if t=="BTC" else t)+"USD" for t in tokens}
        contracts=[dict(symbol=symbols[t],base=t,quote="USD",pair=t+":USD",
                       type="flexible_futures",tradeable=True,suspended=False,isExpired=False,
                       contractSize=1,tickSize=0.01) for t in tokens]
        ticker=[dict(symbol=symbols[t],pair=("XBT" if t=="BTC" else t)+":USD",
                     tag="perpetual",suspended=False,lastTime=stamp,markPrice=101,indexPrice=100,
                     openInterest=1000,volumeQuote=5000,fundingRate=1.55 if t=="BTC" else .002,
                     fundingRatePrediction=2 if t=="BTC" else .003,
                     relativeFundingRate=.00002,relativeFundingRatePrediction=.00003) for t in tokens]
        stamps=list(range(end-24*3600,end+3600,3600))
        def request(url,timeout=13):
            calls.append(url)
            if url.endswith("/instruments"):payload={"result":"success","serverTime":stamp,"instruments":contracts}
            elif url.endswith("/tickers"):payload={"result":"success","serverTime":stamp,"tickers":ticker}
            elif "/history?" in url:payload={"result":"success","serverTime":stamp,"history":[
                {"time":stamp,"price":100,"size":2,"type":"liquidation","trade_id":1}]}
            else:
                metric=urllib.parse.urlparse(url).path.split("/")[-1]
                if metric=="open-interest":data=[[100+i]*4 for i in range(len(stamps))]
                elif metric=="cvd":data={"buy_volume":[3]*len(stamps),"sell_volume":[1]*len(stamps),"cvd":list(range(len(stamps)))}
                else:data=[2]*len(stamps)
                payload={"result":{"timestamp":stamps,"more":False,"data":data}}
            return json.dumps(payload).encode()
        source=flow.collect_markets(tokens[1:]+["UNKNOWN"],request=request,clock=lambda:now)
        self.assertEqual(len(calls),22)
        self.assertEqual(source["richieste"],22)
        read=flow.markets_at_read(source,tokens+["UNKNOWN"],now)
        rows={r["token"]:r for r in read["righe"]}
        self.assertEqual(rows["BTC"]["ticker"]["funding_rate_grezzo"],"1.55")
        self.assertEqual(rows["BTC"]["ticker"]["funding_relativo_grezzo"],"0.00002")
        m=rows["SOL"]["approfondimento"]["metriche"]
        self.assertEqual(m["open-interest"]["variazione_4h"],"4")
        self.assertEqual(m["open-interest"]["ultimo"],"123")
        self.assertEqual(m["cvd"]["delta_4h"],"8")
        self.assertEqual(m["liquidation-volume"]["totale_4h"],"8")
        self.assertEqual(m["trade-volume"]["n_barre_orarie"],24)
        self.assertEqual(rows["UNKNOWN"]["stato"],"CONTRATTO_NON_TROVATO")
        self.assertEqual(flow.markets_at_read(read,tokens+["UNKNOWN"],now),read)
        stale=flow.markets_at_read(read,tokens+["UNKNOWN"],now+dt.timedelta(hours=2))
        self.assertEqual(stale["righe"][0]["ticker"]["stato"],"SCADUTO")
        self.assertNotIn("funding_rate_grezzo",stale["righe"][0]["ticker"])
        self.assertEqual(stale["righe"][0]["approfondimento"]["metriche"]["cvd"]["stato"],"SCADUTO")
        self.assertEqual(flow.markets_at_read(stale,tokens+["UNKNOWN"],now+dt.timedelta(hours=2)),stale)
        bad=copy.deepcopy(source)
        bad["righe"][0]["approfondimento"]["metriche"]["cvd"]["delta_4h"]="999"
        self.assertEqual(flow.markets_at_read(bad,tokens,now)["righe"][0]["approfondimento"]["metriche"]["cvd"]["stato"],"NON_DISPONIBILE")
        bad=copy.deepcopy(source)
        bad["righe"][0]["contratto"]["base"]="ETH"
        self.assertEqual(flow.markets_at_read(bad,tokens,now)["righe"][0]["stato"],"NON_VERIFICATO")
        calls.clear()
        reused=flow.collect_markets(tokens[1:],periodic=source,request=request,clock=lambda:now)
        self.assertTrue(reused["riuso_periodico"])
        self.assertEqual(reused["richieste"],0)
        self.assertEqual(calls,[])
        partial=copy.deepcopy(source)
        partial["righe"][1]["approfondimento"]["metriche"].pop("cvd")
        calls.clear()
        out=flow.collect_markets(tokens[1:],periodic=partial,request=request,clock=lambda:now)
        self.assertEqual(out["richieste"],1)
        self.assertEqual(len(calls),1)
        self.assertIn("/cvd?",calls[0])
        # A missing contract must not force another 20 deep calls.
        calls.clear()
        incomplete=flow.collect_markets(tokens[1:]+["UNKNOWN"],periodic=source,request=request,clock=lambda:now)
        self.assertLessEqual(incomplete["richieste"],2)
        self.assertTrue(incomplete["riuso_periodico"])
        history=flow.historical_markets([
            {"osservato_utc":now.isoformat(),"payload":source,"observation_id":"a"*64},
            {"osservato_utc":now.isoformat(),"payload":source,"observation_id":"b"*64}],tokens,now)
        historic_btc=next(r for r in history["righe"] if r["contratto"]["token"]=="BTC")
        segment=historic_btc["metriche"]["cvd"]["segmenti"][0]
        self.assertEqual(segment["n_barre"],24)
        self.assertEqual(float(segment["delta_cvd_relativo"]),48.0)
        self.assertEqual(len(historic_btc["ticker"]),1)
        rotated=flow.collect_markets(tokens[1:],previous=source,request=request,clock=lambda:now)
        self.assertEqual(rotated["righe"][4]["approfondimento"]["stato"],"CAMPIONATO")
        self.assertEqual(rotated["richieste"],22)
        self.assertEqual(flow.markets_at_read(source,["BTC"],now)["righe"][0]["token"],"BTC")
        self.assertEqual(len(flow.markets_at_read(source,["BTC"],now)["righe"]),1)

    def test_participation_context_no_cross_contract_size_sum(self):
        def row(token,delta,end="2026-11-09T17:00:00+00:00"):
            return {"token":token,"approfondimento":{"strumento":"PF_"+token+"USD","metriche":{
                "open-interest":{"stato":"OSSERVATO","fine_utc":end,"variazione_4h":"2"},
                "cvd":{"stato":"OSSERVATO","fine_utc":end,"delta_4h":delta}}}}
        a={"righe":[row("BTC","100"),row("SOL","3"),row("SUI","-100000")]}
        view=flow.participation_context(a)
        self.assertEqual(view["n_alt_delta_positivo"],1)
        self.assertEqual(view["n_alt_delta_negativo"],1)
        a["righe"][2]=row("SUI","-1","2026-11-09T16:00:00+00:00")
        self.assertIsNone(flow.participation_context(a)["n_alt_delta_negativo"])

    def test_multicontract_rejects_gaps_and_ongoing_bars(self):
        end=int(self.now.timestamp())//3600*3600
        stamps=list(range(end-6*3600,end+3600,3600))
        raw={"result":{"timestamp":stamps,"more":False,"data":[1]*7}}
        rows=flow._bars("liquidation-volume",raw,end)
        self.assertEqual(len(rows),6)
        raw["result"]["timestamp"][1]+=60
        with self.assertRaises(ValueError):
            flow._bars("liquidation-volume",raw,end)



class FuturesAccountEconomicsTests(unittest.TestCase):
    def setUp(self):
        import kraken_futures_readonly as fr
        import kdd_futures_economics as fe
        self.fr, self.fe = fr, fe
        self.now=dt.datetime(2026,12,5,12,tzinfo=dt.timezone.utc)
        self.wallet={"type":"multiCollateralMarginAccount","currencies":{"USD":{"quantity":"1000","value":"1000","collateral":"1000","available":"800"}},"portfolioValue":"1000","marginEquity":"1000","maintenanceMargin":"50","initialMargin":"100","availableMargin":"900"}
        self.positions=[{"symbol":"PF_XBTUSD","side":"short","size":"0.1","price":"10000","unrealizedPnl":"0","unrealizedFunding":"2","pnlCurrency":"USD"}]
        self.raw={"accounts":{"flex":self.wallet},"openpositions":self.positions,"openorders":[],"leveragepreferences":[{"symbol":"PF_XBTUSD","marginMode":"cross","maxLeverage":"5"}],"pnlpreferences":[]}
    def fetch(self,e,p):
        return {"result":"success","serverTime":self.now.isoformat(),self.fr.FIELDS[e]:self.raw[e]}
    def observed(self):
        return self.fr.capture(authorized=True,fetch=self.fetch,clock=lambda:self.now)
    def catalog(self):
        common={"type":"flexible_futures","quote":"USD","base":"XBT","pair":"XBT:USD","tradfi":False,"contractSize":1,"tickSize":0.1,"tradeable":True}
        symbols=["PF_XBTUSD","FF_XBTUSD_270326"]
        return self.fe.contract_catalog({"instruments":[{**common,"symbol":symbols[0]},{**common,"symbol":symbols[1],"lastTradingTime":"2027-03-26T12:00:00Z"},{**common,"symbol":"PF_SPXUSD","tradfi":True}]},{"tickers":[{"symbol":k,"pair":"XBT:USD","suspended":False,"markPrice":10000,"indexPrice":9999,"lastTime":self.now.isoformat(),"fundingRate":1} for k in symbols]},observed_catalog=self.now,observed_ticker=self.now)
    def test_denial_and_allowlist(self):
        with patch.object(self.fr,"read_credentials",side_effect=AssertionError("private")),patch.object(self.fr,"query_only",side_effect=AssertionError("private")):
            self.assertEqual(self.fr.capture()["stato"],"NON_ACQUISITO")
            self.assertEqual(self.fr.capture_history()["stato"],"NON_ACQUISITO")
        with self.assertRaises(ValueError):self.fr.query_only("sendorder",{})
        with self.assertRaises(ValueError):self.fr.query_only("leveragepreferences",{},params={"maxLeverage":20})
    def test_account_observation_and_expiry(self):
        raw=self.observed()
        view=self.fr.at_read(raw,self.now)
        self.assertEqual(view["stato"],"RECENTE")
        self.assertEqual(view["posizioni"][0]["direzione"],"short")
        self.assertEqual(view["posizioni"][0]["modalita_margine_preferenza"],"cross")
        self.assertIsNone(view["posizioni"][0]["prezzo_liquidazione_osservato"])
        self.assertEqual(self.fr.at_read(raw,self.now+dt.timedelta(seconds=901))["stato"],"STORICO")
        self.raw["openpositions"]=[]
        self.assertEqual(self.fr.at_read(self.observed(),self.now)["posizioni_stato"],"NESSUNA_POSIZIONE")
        self.assertEqual(self.fr.at_read(None,self.now)["stato"],"NON_ACQUISITO")
        self.assertEqual(self.fr.at_read({**raw,"fonti":None},self.now)["stato"],"NON_VERIFICATO")
    def test_account_inactive_and_partial(self):
        raw=self.fr.capture(authorized=True,fetch=lambda e,p:{"error":"accountInactive"} if e=="accounts" else self.fetch(e,p),clock=lambda:self.now)
        self.assertEqual(self.fr.at_read(raw,self.now)["stato"],"NON_ABILITATO")
        def broken(e,p):
            if e=="openpositions":raise OSError("fixture")
            return self.fetch(e,p)
        raw=self.fr.capture(authorized=True,fetch=broken,clock=lambda:self.now)
        self.assertEqual(self.fr.at_read(raw,self.now)["stato"],"PARZIALE")
        self.assertNotIn("posizioni_stato",self.fr.at_read(raw,self.now))
    def test_contract_identity_and_portfolio(self):
        markets=self.fe.markets_at_read(self.catalog(),self.now)
        self.assertEqual(len(markets["righe"]),2)
        self.assertEqual({r["tipo"] for r in markets["righe"]},{"FIXED","PERPETUAL"})
        self.assertTrue(all(r["accesso_individuale"]=="NON_ATTESTATO" for r in markets["righe"]))
        account=self.fr.at_read(self.observed(),self.now)
        cash={"EUR":"1000","USD":"0","USDC":"0","EURC":"0"}
        kwargs={"usd_to_eur":"1","cash_values_eur":cash}
        self.assertIsNone(self.fe.portfolio_view({"BTC":"1000"},account,markets,**kwargs)["patrimonio"]["totale_eur"])
        sep=self.fe.portfolio_view({"BTC":"1000"},account,markets,topology={"tipo":"SEPARATO","fonte":"fixture"},**kwargs)
        uni=self.fe.portfolio_view({"BTC":"1000"},account,markets,topology={"tipo":"UNIFIED","fonte":"fixture","sovrapposizione_eur":"1000"},**kwargs)
        from decimal import Decimal
        self.assertEqual(Decimal(sep["patrimonio"]["totale_eur"]),3000)
        self.assertEqual(Decimal(uni["patrimonio"]["totale_eur"]),2000)
        self.assertEqual(Decimal(sep["esposizione"]["netta_eur_per_asset"]["BTC"]),0)
    def test_dossier_packet_consumer_private_fixture(self):
        from scripts import kdd_wallet_packet_g0 as wallet, kdd_bridge_g2 as bridge
        with patch.dict("sys.modules", {"kdd_wallet_packet_g0": wallet}):
            from scripts import test_kdd_wallet_packet_g0 as fixture_mod
        fixture=fixture_mod.WalletPacketG0Tests("test_wallet_first_all_assets_even_if_quote_missing")
        fixture.setUp()
        self.addCleanup(fixture.doCleanups)
        self.now=fixture_mod.T
        fixture._analytic_fixture()
        fixture.dossier["futures_v001"]={"schema":"kdd_futures_dossier_v001","mercati":self.catalog(),"conto":self.observed()}
        fixture.dump()
        pkt=wallet.build(fixture.root,now=self.now)
        bundle={"schema":bridge.SCHEMA_BUNDLE,"packet":pkt,"packet_sha256":bridge.digest(pkt),"preparato_utc":self.now.isoformat(timespec="seconds")}
        wire=json.loads(json.dumps(bundle))
        view=bridge.read_context(wire,now=self.now)["futures_alla_lettura"]
        self.assertEqual(view["conto"]["stato"],"RECENTE")
        self.assertEqual(view["quadro"]["esposizione"]["posizioni_futures"][0]["direzione"],"short")
        self.assertIsNone(view["quadro"]["patrimonio"]["totale_eur"])
        expired=bridge.read_context(wire,now=self.now+dt.timedelta(seconds=901))["futures_alla_lettura"]
        self.assertEqual(expired["conto"]["stato"],"STORICO")
    def test_long_short_and_book(self):
        from decimal import Decimal
        self.assertEqual(Decimal(self.fe.linear_position("2",100,110)["pnl_teorico_usd"]),20)
        self.assertEqual(Decimal(self.fe.linear_position("-2",100,110)["pnl_teorico_usd"]),-20)
        b={"asks":[[101,1],[102,2]],"bids":[[99,1],[98,2]]}
        self.assertEqual(Decimal(self.fe.walk_book(b,2,mark=100)["costo_vs_mark"]),3)
        self.assertEqual(Decimal(self.fe.walk_book(b,-2,mark=100)["costo_vs_mark"]),3)
        self.assertEqual(self.fe.walk_book(b,4,mark=100)["stato"],"PROFONDITA_INSUFFICIENTE")
        self.assertEqual(Decimal(self.fe.margin_requirements(1000,1000,"A")["im_usd"]),100)
        with self.assertRaises(ValueError):self.fe.margin_requirements(1000,1000,None)
    def test_mobile_contract_and_depth(self):
        import kdd_futures_flow as flow
        import kdd_futures_economics as fe
        import copy,json
        stamp="2026-12-20T12:00:00+00:00"
        now=flow._date(stamp)
        names=["PF_XBTUSD","PF_ETHUSD"]
        catalog=[dict(symbol=s,base=a,pair=a+":USD",quote="USD",type="flexible_futures",tradfi=False,
                      tradeable=True,contractSize=1,tickSize=1) for s,a in zip(names,["BTC","ETH"])]
        ticks=[dict(symbol=s,pair=a+":USD",suspended=False,tag="perpetual",markPrice=100,
                    indexPrice=100,lastTime=stamp,fundingRate=0) for s,a in zip(names,["XBT","ETH"])]
        original={"bids":[[98,2],[99,1]],"asks":[[101,1],[102,2]]}
        def fetch(url,timeout):
            return json.dumps(dict(result="success",serverTime=stamp,instruments=catalog,
                                   tickers=ticks,orderBook=original)).encode()
        raw=flow.collect_targeted(names,None,None,clock=lambda:now,request=fetch)
        self.assertEqual(raw["richieste_pubbliche"],4)
        self.assertEqual(raw["mercati"]["righe"][0]["pair_ticker"],"XBT:USD")
        for sym in names:
            book=raw["books"][sym]
            self.assertEqual(book["livelli"],original)
            view=flow.book_at_read(book,sym,now)
            self.assertEqual(view["stato"],"RECENTE")
            for size in (-2,2):
                self.assertEqual(fe.walk_book(view,size,mark=100),
                    fe.walk_book(dict(original,bids=original["bids"][::-1]),size,mark=100))
        for bids in ([],[[90,1],[90,2]],[[91,1],[92,1],[90,1]],[[0,1]],[[90,-1]],[[102,1]]):
            with self.assertRaises(ValueError):flow._book_levels(dict(original,bids=bids))
        end="2026-12-25T16:00:00Z"
        fixed=dict(catalog[0],symbol="FF_XBTUSD_261225",lastTradingTime=end,expiry=end)
        tick=dict(ticks[0],symbol=fixed["symbol"],tag="week",pair="BTC:USD",expiry=end)
        def inspect(row,tickers):
            return fe.contract_catalog({"instruments":[row]},{"tickers":tickers},
                                       observed_catalog=now,observed_ticker=now)
        self.assertTrue(inspect(fixed,[tick])["righe"][0]["ticker"])
        later="2027-01-29T16:00:00Z"
        collision=inspect(dict(fixed,expiry=later),[tick])
        self.assertFalse(collision["righe"])
        self.assertEqual(collision["conflitti"][0]["motivo"],"SCADENZE_DISCORDI")
        for invalid in ([tick,tick],[dict(tick,expiry=later)]):
            self.assertIsNone(inspect(fixed,invalid)["righe"][0]["ticker"])
        for patch in (dict(symbol="PF_ETHUSD"),dict(pair="XBT:EUR"),dict(base="ETH"),dict(tag="quarter"),
                      dict(underlying="ETH"),dict(expiry=stamp),dict(type="inverse")):
            bad=[dict(ticks[0],**patch)]
            if patch.get("symbol"):bad.append(ticks[1])
            rows=fe.contract_catalog({"instruments":catalog},{"tickers":bad},
                                     observed_catalog=now,observed_ticker=now)["righe"]
            self.assertFalse(any(r["ticker"] for r in rows))

    def test_comparison_and_breach(self):
        from decimal import Decimal
        kw=dict(origin_eur=2000,spot_exposure=1000,available_eur=1000,futures_signed_base=0,mark_usd=100,
            usd_to_eur=1,price_path_usd=[110],book={"asks":[[100,100]],"bids":[[100,100]]},
            fee_rate=0,funding_hourly=1,horizon_hours=1,margin_class="A",collateral_usd=1000,
            collateral_change_usd=0,margin_mode="cross",other_maintenance_usd=0,other_initial_usd=0)
        result=self.fe.compare_scenarios(**kw,scenarios={"mantieni":{},"riduci":{"delta_spot_eur":-500},"short":{"delta_futures_base":-5},"long":{"delta_futures_base":5}})
        rows={r["nome"]:r for r in result["scenari"]}
        self.assertEqual({r["capitale_originario_eur"] for r in rows.values()},{"2000"})
        self.assertEqual(Decimal(rows["riduci"]["esposizione_netta_iniziale_eur"]),Decimal(rows["short"]["esposizione_netta_iniziale_eur"]))
        self.assertEqual(Decimal(rows["short"]["funding_netto_usd"]),5)
        self.assertEqual(Decimal(rows["long"]["funding_netto_usd"]),-5)
        self.assertNotEqual(rows["riduci"]["patrimonio_finale_eur"],rows["short"]["patrimonio_finale_eur"])
        kw.update(collateral_usd=100,price_path_usd=[1])
        r=self.fe.compare_scenarios(**kw,scenarios={"long":{"delta_futures_base":10}})["scenari"][0]
        self.assertEqual(r["stato"],"INSUFFICIENZA_MARGINE_SIMULATA")
        self.assertIsNone(r["patrimonio_finale_eur"])
    def test_ticker_clock_and_distinct_other_margins(self):
        raw=self.catalog()
        first=raw["righe"][0]["ticker"]
        self.assertEqual(first["ultimo_trade_utc"],self.now.isoformat())
        first["acquisito_utc"]=(self.now+dt.timedelta(seconds=30)).isoformat()
        view=self.fe.markets_at_read(raw,self.now+dt.timedelta(seconds=901))
        self.assertEqual(view["righe"][0]["ticker_stato"],"STORICO")
        kw=dict(origin_eur=2000,spot_exposure=1000,available_eur=1000,futures_signed_base=0,
            mark_usd=100,usd_to_eur=1,price_path_usd=[100],book={"asks":[[100,100]],"bids":[[100,100]]},
            fee_rate=0,funding_hourly=0,horizon_hours=1,margin_class="A",collateral_usd=150,
            collateral_change_usd=0,margin_mode="cross",other_maintenance_usd=20,
            scenarios={"long":{"delta_futures_base":10}})
        self.assertEqual(self.fe.compare_scenarios(**kw)["scenari"][0]["stato"],"RISCHIO_NON_CALCOLABILE")
        self.assertEqual(self.fe.compare_scenarios(**kw,other_initial_usd=80)["scenari"][0]["stato"],"MARGINE_INIZIALE_INSUFFICIENTE")


    def test_multi_contract_reconciled_comparison(self):
        from fractions import Fraction
        from decimal import Decimal
        self.wallet.update(balanceValue="1000",collateralValue="1000",initialMarginWithOrders="100")
        self.raw["openpositions"]=[]
        account=self.fr.at_read(self.observed(),self.now)
        markets=self.fe.markets_at_read(self.catalog(),self.now)
        # Add second underlying by exact documented contract symbol.
        import copy
        sol=copy.deepcopy(markets["righe"][0]);sol.update(contratto="PF_SOLUSD",base="SOL",sottostante="SOL",max_position_size="100000")
        sol["ticker"]["mark_usd"]="100";sol["ticker"]["funding_assoluto_orario"]="0.01"
        markets["righe"].append(sol)
        view={"stato":"RECENTE","base":{"BTC":{"q":Fraction(1,10),"p":Fraction(10000)}},
              "cash":{"USD":{"saldo":"0"},"USDC":{"saldo":"1000"},"EUR":{"saldo":"0"},"EURC":{"saldo":"0"}},
              "marks":{"fx":{"USD":{"eur":"1"},"USDC":{"eur":"1"},"EUR":{"eur":"1"},"EURC":{"eur":"1"}},"righe":{}}}
        rec=self.fe.reconcile_assets(view,account,markets,{"tipo":"SEPARATO","fonte":"ATTESTAZIONE_AUTORE"})
        self.assertEqual(Decimal(rec["patrimonio_eur"]),3000)
        with self.assertRaises(ValueError):
            self.fe.reconcile_assets(view,account,markets,{"tipo":"UNIFIED","fonte":"ATTESTAZIONE_AUTORE"})
        row={"allocazione_eur":{"BTC":"1000"},"liquidita_eur":{"USDC":"1000","USD":"0","EUR":"0","EURC":"0"},
             "valore_iniziale_post_costi_eur":"2000","disponibile_per_valuta":{"USDC":"1000"}}
        spot={"capitale_iniziale_eur":"2000","scenari":{"principale":row,"alternativa":row,"mantenimento":row}}
        specs={"principale":{"operazioni":[{"contratto":"PF_XBTUSD","delta_base":"-0.05","fee_rate":"0","mode":"cross","leva":None},
                    {"contratto":"PF_SOLUSD","delta_base":"2","fee_rate":"0","mode":"cross","leva":None}],"trasferimento_usdc":"100"},
               "alternativa":{"operazioni":[],"trasferimento_usdc":"0"}}
        books={"PF_XBTUSD":{"bids":[[10000,1]],"asks":[[10000,1]]},"PF_SOLUSD":{"bids":[[100,100]],"asks":[[100,100]]}}
        result=self.fe.compare_integrated(rec,spot,markets,books,specs,horizon_hours=1,paths={"BTC":["1.1"],"SOL":["1.2"]},fx_usdc=1)
        p=result["scenari"]["principale"]
        self.assertEqual(Decimal(p["capitale_originario_eur"]),3000)
        self.assertEqual(Decimal(p["im_cross_usd"]),70)
        self.assertEqual(Decimal(p["mm_cross_usd"]),35)
        self.assertEqual(Decimal(p["esposizione_netta_eur"]["BTC"]),500)
        self.assertEqual(Decimal(p["esposizione_netta_eur"]["SOL"]),200)
        self.assertEqual(Decimal(p["usdc_residuo"]),900)
        self.assertEqual(Decimal(p["patrimonio_finale_eur"]),Decimal("3090.03"))
        # Observed residual requirements are not freed by counterfactual trades.
        residual={**rec,"im_osservato_usd":"990","mm_osservato_usd":"40",
                  "im_ordini_riservato_usd":"0"}
        res=self.fe.compare_integrated(residual,spot,markets,books,specs,horizon_hours=1,
                                       paths={"BTC":["1.1"],"SOL":["1.2"]},fx_usdc=1)
        self.assertEqual(Decimal(res["scenari"]["principale"]["im_residuo_non_attribuito_usd"]),990)
        self.assertEqual(Decimal(res["scenari"]["principale"]["mm_residuo_non_attribuito_usd"]),40)
        # Shared assets are counted once, at the Spot valuation; provider
        # equity remains distinct even when the two marks differ.
        import copy
        unified=copy.deepcopy(account)
        flex=next(w for w in unified["wallet"] if w["tipo"]=="multiCollateralMarginAccount")
        flex["saldi"]=[{"asset":"BTC","quantity":"0.1","value":"999","collateral":"989.01"},
                       {"asset":"USDC","quantity":"1000","value":"1000","collateral":"995"}]
        flex["valori"].update(balanceValue="1999",portfolioValue="2049",collateralValue="1984.01",
                             marginEquity="2034.01",initialMargin="0",maintenanceMargin="0",initialMarginWithOrders="0")
        uni=self.fe.reconcile_assets(view,unified,markets,{"tipo":"UNIFIED","fonte":"ATTESTAZIONE_AUTORE"})
        self.assertEqual(Decimal(uni["patrimonio_eur"]),2050)
        self.assertEqual(Decimal(uni["sovrapposizione_eur"]),2000)
        zero={"principale":{"operazioni":[],"trasferimento_usdc":"0"},
              "alternativa":{"operazioni":[],"trasferimento_usdc":"0"}}
        ur=self.fe.compare_integrated(uni,spot,markets,{},zero,horizon_hours=1,
                                      paths={"BTC":["1"],"SOL":["1"]},fx_usdc=1)
        self.assertEqual(Decimal(ur["scenari"]["mantenimento"]["equity_margine_usd"]),Decimal("2034.01"))
        self.assertEqual(Decimal(ur["scenari"]["mantenimento"]["patrimonio_finale_eur"]),2050)

    def test_distinct_monitor_permission(self):
        from scripts import kdd27_runtime as rt, kdd27_service as svc
        import tempfile
        with tempfile.TemporaryDirectory() as d:
            store=rt.Store(d)
            out=rt.real_family_worker(store,"futures_account","fixture",self.now,allow_private=True,
                overrides={"futures_private_fetch":lambda *a: self.fail("private query")})
            self.assertEqual(out["payload"]["motivo"],"FUTURES_PRIVATE_NON_AUTORIZZATO")
            with self.assertRaises(ValueError):
                svc.configure_trial(store,self.now+dt.timedelta(days=1),now=self.now,allow_private=True,futures_period=600)
            svc.configure_trial(store,self.now+dt.timedelta(days=1),now=self.now,allow_private=True)
            self.assertFalse(svc.policy(store,self.now)["futures_private_allowed"])
            with store.connection() as c:
                self.assertEqual(c.execute("select count(*) from jobs where name like 'futures_account%'").fetchone()[0],0)

if __name__ == "__main__":
    unittest.main()
