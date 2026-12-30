"""Independent KDD-05/12 public order-book tests. No private balances or network."""
import datetime as dt
import json
from scripts import kdd_wallet_packet_g0 as p
from scripts import kdd_bridge_g2 as bridge
import unittest
from unittest import mock

UTC = dt.timezone.utc
T = dt.datetime(2026, 10, 25, 18, 0, tzinfo=UTC)


class FundingBookTests(unittest.TestCase):
    def test_mobile_net_and_rotation(self):
        import costi_spot as costs
        from mercati_spot import operational_route_id
        from decimal import Decimal
        rules=dict(lot_decimals=3,pair_decimals=2,ordermin="0.001",costmin="0.01")
        route=dict(modello="MANUALE_DUE_GAMBE",tipo="PERCORSO_INCROCIATO_NON_ATTESTATO_PRO",
                   coppia_operativa="AAA/USDC",pair_keys=["AAAUSD","USDCUSD"],
                   mercati_sottostanti=["AAA/USD","USDC/USD"],condizioni=[rules,dict(rules,ordermin="5")])
        route["percorso_id"]=operational_route_id(route)
        def book(price):
            return {"bids":[[price,"100"]],"asks":[[price,"100"]]}
        books=[book("10"),book("1")]
        fees=["0.001","0.001"]
        for qty,expected in [("0.5","MINIMO_OPERATIVO_NON_RAGGIUNTO"),("0.51","SIMULAZIONE_COMPLETA_NON_APPROVATA")]:
            result=costs.simulate_operational_route(route,books,side="sell",input_amount=qty,fee_rates=fees)
            self.assertEqual(result["stato"],expected)
        equal=costs.rotation_outcome(route,books,"20",["0","0"],{"pari":books},["0","0"],"20")
        for k in ("contro_mantenimento","contro_liquidita"):
            self.assertEqual(Decimal(equal["scenari"]["pari"][k]),0)
        target=costs.sale_for_net(route,books,"2","5",fees)
        self.assertEqual(target["lordo_base"],"0.502")
        self.assertFalse(target["parita_esatta"])
        self.assertGreater(Decimal(target["netto_usdc"]),5)
        self.assertEqual(costs.sale_for_net(route,books,"0.5","5",fees)["stato"],"NETTO_NON_RAGGIUNGIBILE")
        cases=costs.rotation_outcome(route,books,"20",fees,
            {k:[book(v),book("1")] for k,v in (("tesi","12"),("contrario","8"))},fees,"21")["scenari"]
        for k in ("contro_mantenimento","contro_liquidita"):
            self.assertGreater(Decimal(cases["tesi"][k]),0)
            self.assertLess(Decimal(cases["contrario"][k]),0)

    def test_mobile_effect(self):
        shocks={"comune":{"X":"-0.1","Y":"-0.1"},"diverso":{"X":"-0.2","Y":"0.1"}}
        a,b=[p.allocation_effect({"X":x,"Y":80-x},{"USDC":19},shocks) for x in (40,70)]
        key="valore_finale_ipotetico_eur"
        self.assertEqual(a[key]["comune"],b[key]["comune"])
        self.assertNotEqual(a[key]["diverso"],b[key]["diverso"])
        self.assertEqual((a["spot_totale_eur"],a["investito_eur"]),("99","80"))
        self.assertNotEqual(a["hhi_spot"],b["hhi_spot"])
        bars=[{"time":i*86400,"close":100 if i==0 else 200 if i==60 else 150} for i in range(91)]
        daily={"serie_ohlcv_chiuse":bars,"chiusura_utc":dt.datetime.fromtimestamp(91*86400,UTC).isoformat()}
        rows=[{"token":t,"analisi_4tf":{"coppia":t+"/USD","timeframe":{"1D":daily}}} for t in ("AAA","BBB")]
        w=p.aligned_windows(rows)["finestre_giorni"]
        self.assertEqual([w[k]["rendimenti"]["AAA"] for k in ("30","90")],["-0.25","0.5"])
        rows[0]["analisi_4tf"]["coppia"]="AAA/EUR"
        with self.assertRaises(p.PacketError):p.aligned_windows(rows)

    def test_kdd12_trade_volume_signed_read_only_and_denial(self):
        import base64,io,tempfile,urllib.parse
        from pathlib import Path
        import kraken_readonly as private
        fake={"api_key":"synthetic-key","api_secret":base64.b64encode(b"x"*32).decode()}
        response={"error":[],"result":{"currency":"ZUSD","volume":"123456789",
            "fees":{"XXBTZUSD":{"fee":"0.2600"},"USDCUSD":{"fee":"0.2000"}},
            "fees_maker":{"XXBTZUSD":{"fee":"0.0000"}}}}
        pairs={"XXBTZUSD":"BTC/USD","USDCUSD":"USDC/USD"}
        requests=[]
        def upstream(req,timeout):
            requests.append(req)
            self.assertEqual(req.full_url,"https://api.kraken.com/0/private/TradeVolume")
            self.assertEqual(req.get_method(),"POST")
            params=dict(urllib.parse.parse_qsl(req.data.decode()))
            self.assertEqual(set(params),{"nonce","pair"})
            self.assertEqual(params["pair"],"XXBTZUSD,USDCUSD")
            self.assertEqual(req.get_header("Api-sign"),private.sign("/0/private/TradeVolume",params,fake["api_secret"]))
            return io.BytesIO(json.dumps(response).encode())
        with tempfile.TemporaryDirectory() as root:
            auth=Path(root)/"readonly.json"
            auth.write_text(json.dumps(fake));auth.chmod(0o600)
            with mock.patch.object(private,"AUTH",auth),mock.patch.object(private.urllib.request,"urlopen",side_effect=upstream):
                with self.assertRaises(ValueError):private.observe_spot_fees(pairs)
                with self.assertRaises(ValueError):private.query_only("TradeVolume",fake)
                with self.assertRaises(ValueError):private._post_read("AddOrder",fake,{})
                with self.assertRaises(ValueError):private._post_read("TradeVolume",fake,{"pair":"XXBTZUSD","nonce":"1"})
                self.assertEqual(requests,[])
                obs=private.observe_spot_fees(pairs,authorized=True,clock=lambda:T)
                self.assertEqual(len(requests),1)
                self.assertEqual(obs["righe"]["XXBTZUSD"]["maker_pct"],"0.0000")
                self.assertIsNone(obs["righe"]["USDCUSD"]["maker_pct"])
                self.assertNotIn("123456789",json.dumps(obs))
                response.clear();response.update(error=["EGeneral:Permission denied"])
                denied=private.observe_spot_fees(pairs,authorized=True,clock=lambda:T)
                self.assertEqual(denied["esito"],"RIFIUTATA_O_NON_DISPONIBILE")
                self.assertTrue(all(r["taker_pct"] is None for r in denied["righe"].values()))
                auth.chmod(0o644)
                private.observe_spot_fees(pairs,authorized=True,clock=lambda:T)
                self.assertEqual(len(requests),2)

    def test_kdd12_personal_fee_observation_and_comparison(self):
        import dossier_trade,costi_spot
        from decimal import Decimal
        from copy import deepcopy
        now=[T]
        prices={"AAAUSD":"10","AAAUSDC":"10","USDCUSD":"1","USDCEUR":"1","USDEUR":"1"}
        pairs={key:{"wsname":name,"altname":key,"status":"online","lot_decimals":3,"pair_decimals":2,
                    "ordermin":"0.001","costmin":"0.01","tick_size":"0.01"}
               for key,name in {"AAAUSD":"AAA/USD","AAAUSDC":"AAA/USDC","USDCUSD":"USDC/USD","USDCEUR":"USDC/EUR","USDEUR":"USD/EUR"}.items()}
        calls=[]
        def upstream(ep,**kw):
            now[0]+=dt.timedelta(seconds=1)
            if ep=="AssetPairs":return pairs
            if ep=="Ticker":return {k:{"a":[v],"b":[v],"c":[v],"o":v,"v":["1","100000"]} for k,v in prices.items()}
            key=kw["pair"]
            return {key:{"bids":[[prices[key],"150" if key=="USDCUSD" else "1000"]],
                         "asks":[[prices[key],"150" if key=="USDCUSD" else "1000"]]}}
        def balance(ep):
            self.assertEqual(ep,"BalanceEx")
            return {"AAA":{"balance":"10"},"USDC":{"balance":"200"},"ZUSD":{"balance":"20"}}
        def fees(ep,*,pair):
            self.assertEqual(ep,"TradeVolume");calls.append(pair.split(","))
            now[0]+=dt.timedelta(seconds=1)
            return {"fees":{"AAAUSDC":{"fee":"0.4000"},"AAAUSD":{"fee":"0.3000"},"USDCUSD":{"fee":"0.2000"}},
                    "fees_maker":{"AAAUSDC":{"fee":"0.0000"},"AAAUSD":{"fee":"0.1000"}}}
        kwargs=dict(balance_fetch=balance,kraken_client=upstream,clock=lambda:now[0],pause=lambda _:None,spot_fee_fetch=fees)
        old=dossier_trade.acquire_economic_evidence("a"*64,"no-fee",["AAA","USD"],**kwargs)
        self.assertNotIn("commissioni_spot",old);self.assertEqual(calls,[])
        evidence=dossier_trade.acquire_economic_evidence("a"*64,"with-fee",["AAA","USD"],spot_fees_private=True,**kwargs)
        self.assertEqual(calls,[["AAAUSD","AAAUSDC","USDCUSD"]])
        view=p.economic_evidence_at_read(evidence,now[0],origin_snapshot_id="a"*64)
        observed=view["commissioni_spot"]
        self.assertEqual(observed["stato"],"RECENTE")
        self.assertEqual(observed["righe"]["AAAUSDC"]["maker_pct"],"0.0000")
        self.assertEqual(observed["righe"]["USDCUSD"]["tipo_coppia"],"STABLE_FX")
        self.assertIsNone(observed["righe"]["USDCUSD"]["maker_pct"])
        choices={b["percorso"]["modello"]:rid for rid,b in view["alternative_books"].items()}
        self.assertEqual(set(choices),{"NATIVO","MANUALE_DUE_GAMBE","SINTETICO_PRO_IPOTETICO"})
        bundle={"packet_sha256":"a"*64,"packet":{"generato_utc":T.isoformat()}}
        proposal={"schema":bridge.SCHEMA_ECONOMIC,"evidenze_sha256":bridge.digest(evidence),"posizioni":[{"token":"AAA","azione":"INCREMENTARE"}]}
        def op(model,rate="PERSONALI",amount="100"):
            return {"token":"AAA","lato":"buy","input":amount,"fee_rates":rate,"percorso_id":choices[model]}
        spec={"stato":"SIMULAZIONE_USDC","orizzonte_utc":(T+dt.timedelta(days=1)).isoformat(),"scenari":{
            "principale":{"operazioni":[op("NATIVO")]},
            "alternativa":{"operazioni":[op("MANUALE_DUE_GAMBE")]},
            "sintetico":{"operazioni":[op("SINTETICO_PRO_IPOTETICO",["0.003"])]},
            "conversione":{"operazioni":[{"token":"USD","lato":"sell","input":"20","fee_rates":"PERSONALI"}]}}}
        def compare(ev=evidence,plan=spec,clock=None):
            return bridge._economic_comparison({**proposal,"evidenze_sha256":bridge.digest(ev)},bundle,{"snapshot_id":"a"*64},plan,clock or now[0],economic_evidence=ev)
        result=compare();sc=result["scenari"]
        self.assertEqual(Decimal(result["capitale_iniziale_eur"]),320)
        self.assertEqual(Decimal(sc["principale"]["quantita"]["AAA"]),Decimal("19.96"))
        self.assertEqual(Decimal(sc["alternativa"]["quantita"]["AAA"]),Decimal("19.95006"))
        self.assertEqual(Decimal(sc["sintetico"]["quantita"]["AAA"]),Decimal("19.97"))
        self.assertEqual(Decimal(sc["principale"]["fee_simulate_tariffe_personali_eur"]),Decimal("0.4"))
        self.assertEqual(Decimal(sc["alternativa"]["fee_simulate_tariffe_personali_eur"]),Decimal("0.4994"))
        self.assertEqual(Decimal(sc["sintetico"]["fee_simulate_tariffe_personali_eur"]),0)
        self.assertEqual(Decimal(sc["sintetico"]["fee_simulate_tariffe_ipotetiche_eur"]),Decimal("0.2991"))
        self.assertEqual(Decimal(sc["conversione"]["liquidita_per_valuta"]["USDC"]),Decimal("219.96"))
        self.assertTrue(sc["principale"]["operazioni_simulate"][0]["simulazione"]["fee_personali_verificate"])
        self.assertFalse(sc["sintetico"]["operazioni_simulate"][0]["simulazione"]["fee_personali_verificate"])
        self.assertEqual(sc["principale"]["operazioni_simulate"][0]["percorso"]["accesso_conto"],"NON_VERIFICATO")
        saved=deepcopy(evidence)
        self.assertEqual(compare(),result);self.assertEqual(evidence,saved)
        bad=deepcopy(spec);bad["scenari"]["sintetico"]["operazioni"][0]["fee_rates"]="PERSONALI"
        with self.assertRaises(bridge.BridgeError):compare(plan=bad)
        # Shared FX book of 150 cannot fund two 100 USDC manual routes.
        bad=deepcopy(spec);bad["scenari"]["alternativa"]["operazioni"]=[op("MANUALE_DUE_GAMBE"),op("MANUALE_DUE_GAMBE")]
        with self.assertRaises(bridge.BridgeError):compare(plan=bad)
        # A partial rate snapshot supports only a fully observed route.
        partial=deepcopy(evidence);r=partial["commissioni_spot"]["righe"]["AAAUSD"];r.update(taker_pct=None,stato="NON_ACQUISITO")
        partial_view=p.economic_evidence_at_read(partial,now[0],origin_snapshot_id="a"*64)["commissioni_spot"]
        self.assertEqual(partial_view["stato"],"PARZIALE")
        native=view["alternative_books"][choices["NATIVO"]]["percorso"]
        self.assertEqual(Decimal(costi_spot.personal_route_rates(native,partial_view)[0]),Decimal("0.004"))
        with self.assertRaises(bridge.BridgeError):compare(ev=partial)
        for field,value in (("coppia","BBB/USD"),("taker_pct","nan"),("taker_pct","100")):
            invalid=deepcopy(evidence);invalid["commissioni_spot"]["righe"]["AAAUSD"][field]=value
            with self.assertRaises(p.PacketError):p.economic_evidence_at_read(invalid,now[0],origin_snapshot_id="a"*64)
        stale=p.economic_evidence_at_read(evidence,now[0]+dt.timedelta(minutes=6),origin_snapshot_id="a"*64)
        self.assertEqual(stale["commissioni_spot"]["stato"],"SCADUTO")
        with self.assertRaises(ValueError):costi_spot.personal_route_rates(native,stale["commissioni_spot"])
        self.assertEqual(evidence,saved)
        # Legacy numeric rates remain explicitly hypothetical.
        self.assertNotIn("commissioni_spot",p.economic_evidence_at_read(old,now[0],origin_snapshot_id="a"*64))

    def test_g2_route_comparison_real_economic_producer_and_consumer(self):
        import dossier_trade
        from fractions import Fraction
        from decimal import Decimal
        from copy import deepcopy
        now=[T]
        prices={"AAAUSD":"10","AAAUSDC":"10","USDCUSD":"1","USDCEUR":"1","USDEUR":"1"}
        pairs={key:{"wsname":name,"altname":key,"status":"online","lot_decimals":3,"pair_decimals":2,"ordermin":"0.001","costmin":"0.01","tick_size":"0.01"}
               for key,name in {"AAAUSD":"AAA/USD","AAAUSDC":"AAA/USDC","USDCUSD":"USDC/USD","USDCEUR":"USDC/EUR","USDEUR":"USD/EUR"}.items()}
        calls=[]
        def fetch(ep,**kw):
            calls.append((ep,kw.get("pair")))
            now[0]+=dt.timedelta(seconds=1)
            if ep=="AssetPairs":return pairs
            if ep=="Ticker":return {k:{"a":[v],"b":[v],"c":[v],"o":v,"v":["1","100000"]} for k,v in prices.items()}
            key=kw["pair"]
            return {key:{"bids":[[prices[key],"1000"]],"asks":[[prices[key],"1000"]]}}
        def balance(ep):
            self.assertEqual(ep,"BalanceEx")
            now[0]+=dt.timedelta(seconds=1)
            return {"AAA":{"balance":"10"},"USDC":{"balance":"200"}}
        evidence=dossier_trade.acquire_economic_evidence("a"*64,"test-route",["AAA"],
            balance_fetch=balance,kraken_client=fetch,clock=lambda:now[0],pause=lambda _:None)
        view=p.economic_evidence_at_read(evidence,now[0],origin_snapshot_id="a"*64)
        choices={b["percorso"]["modello"]:rid for rid,b in view["alternative_books"].items()}
        self.assertEqual(set(choices),{"NATIVO","MANUALE_DUE_GAMBE","SINTETICO_PRO_IPOTETICO"})
        self.assertEqual(calls.count(("Depth","USDCUSD")),1)
        self.assertEqual(calls.count(("Depth","AAAUSDC")),1)
        bundle={"packet_sha256":"a"*64,"packet":{"generato_utc":T.isoformat()}}
        proposal={"schema":bridge.SCHEMA_ECONOMIC,"evidenze_sha256":bridge.digest(evidence),"posizioni":[{"token":"AAA","azione":"INCREMENTARE"}]}
        def operation(model,amount,fees):return {"token":"AAA","lato":"buy","input":amount,"fee_rates":fees,"percorso_id":choices[model]}
        spec={"stato":"SIMULAZIONE_USDC","orizzonte_utc":(T+dt.timedelta(days=1)).isoformat(),"scenari":{
            "principale":{"operazioni":[operation("SINTETICO_PRO_IPOTETICO","100.1",["0.001"])]},
            "alternativa":{"operazioni":[operation("MANUALE_DUE_GAMBE","100",["0.01","0.01"])]}}}
        result=bridge._economic_comparison(proposal,bundle,{"snapshot_id":"a"*64},spec,now[0],economic_evidence=evidence)
        self.assertEqual(Decimal(result["capitale_iniziale_eur"]),Decimal("300"))
        self.assertEqual(Decimal(result["scenari"]["principale"]["quantita"]["AAA"]),Decimal("20"))
        self.assertEqual(Decimal(result["scenari"]["alternativa"]["quantita"]["AAA"]),Decimal("19.801"))
        self.assertEqual(Decimal(result["scenari"]["principale"]["fee_ipotetiche_eur"]),Decimal("0.1"))
        old=deepcopy(evidence)
        self.assertEqual(bridge._economic_comparison(proposal,bundle,{"snapshot_id":"a"*64},spec,now[0],economic_evidence=evidence),result)
        self.assertEqual(evidence,old)
        self.assertFalse(p.economic_evidence_at_read(evidence,now[0]+dt.timedelta(minutes=6),origin_snapshot_id="a"*64).get("alternative_books"))
    def test_kdd92_requested_books_public_producer_and_freshness(self):
        import dossier_trade
        pairs = {key: {"wsname": name, "altname": key, "status": "online"}
                 for key, name in {"AAAUSD":"AAA/USD", "BBBUSD":"BBB/USD",
                                   "USDCUSD":"USDC/USD", "USDEUR":"USD/EUR",
                                   "ZZZEUR":"ZZZ/EUR", "USDCEUR":"USDC/EUR"}.items()}
        calls = []
        now = [T]
        prices = {"AAAUSD":"10", "BBBUSD":"20", "USDCUSD":"1", "USDEUR":"0.9",
                  "ZZZEUR":"5", "USDCEUR":"0.9"}

        def fetch(ep, **kw):
            calls.append((ep, kw.get("pair")))
            now[0] += dt.timedelta(seconds=1)
            if ep == "AssetPairs":
                return pairs
            if ep == "Ticker":
                return {k: {"a":[v],"b":[v],"c":[v],"o":v,"v":["1","100000"]}
                        for k,v in prices.items()}
            key = kw["pair"]
            if key == "BBBUSD" and prices["BBBUSD"] == "21":
                return {"AAAUSD":{"bids":[["10","100"]],"asks":[["10","100"]]}}
            return {key: {"bids":[[prices[key],"100"]],"asks":[[prices[key],"100"]]}}

        def acquire():
            return dossier_trade.acquire_requested_usdc_books(
                ["AAA","BBB","AAA","EUR","USDC","UNKNOWN"], valuation_tokens=["ZZZ"],
                kraken_client=fetch, clock=lambda:now[0], pause=lambda _:None)

        first = acquire()
        rows = {r["token"]:r for r in first["righe"]}
        self.assertEqual(first["richieste_depth"],4)
        self.assertEqual(calls.count(("Depth","USDCUSD")),1)
        self.assertNotIn(("Depth","ZZZEUR"),calls)
        self.assertEqual(rows["AAA"]["stato"],"BOOK_PUBBLICO_OSSERVATO")
        self.assertEqual(rows["BBB"]["stato"],"BOOK_PUBBLICO_OSSERVATO")
        self.assertEqual(rows["EUR"]["percorso"]["tipo"],"CAMBIO_NATIVO")
        self.assertEqual(rows["USDC"]["stato"],"VALUTA_OPERATIVA_NESSUN_BOOK")
        self.assertNotEqual(rows["UNKNOWN"]["stato"],"BOOK_PUBBLICO_OSSERVATO")
        self.assertEqual(rows["AAA"]["orari_book_utc"][1],rows["BBB"]["orari_book_utc"][1])
        self.assertIn("ZZZ",[r["token"] for r in first["marks"]["righe"]])
        old = json.dumps(first,sort_keys=True)
        now[0] += dt.timedelta(hours=2)
        prices["BBBUSD"] = "21"
        second = acquire()
        self.assertEqual(json.dumps(first,sort_keys=True),old)
        self.assertEqual(second["righe"][1]["stato"],"BOOK_NON_VERIFICATO")
        self.assertGreater(second["righe"][0]["osservato_utc"],rows["AAA"]["osservato_utc"])
        self.assertEqual(calls.count(("Depth","USDCUSD")),2)

    def test_kdd92_independent_evidence_and_current_capital(self):
        import dossier_trade
        from fractions import Fraction
        now = [T]
        prices = {"ADAUSDC":"10", "ETHUSD":"20", "SOLUSDC":"4",
                  "USDCUSD":"1", "USDEUR":"0.9", "USDCEUR":"0.9"}
        pairs = {k: {"wsname":v,"altname":k,"status":"online"} for k,v in
                 {"ADAUSDC":"ADA/USDC","ETHUSD":"ETH/USD","SOLUSDC":"SOL/USDC",
                  "USDCUSD":"USDC/USD","USDEUR":"USD/EUR","USDCEUR":"USDC/EUR"}.items()}
        balances = {"ADA":{"balance":"100","hold_trade":"5"},
                    "XETH":{"balance":"50"}, "USDC":{"balance":"200"},
                    "SOL.S":{"balance":"5"}, "ZEUR":{"balance":"0"}}
        calls=[]
        def fetch(ep, **kw):
            calls.append(ep)
            now[0] += dt.timedelta(seconds=1)
            if ep=="AssetPairs": return pairs
            if ep=="Ticker":
                return {k:{"a":[v],"b":[v],"c":[v],"o":v,"v":["1","100000"]}
                        for k,v in prices.items()}
            k=kw["pair"]
            return {k:{"bids":[[prices[k],"10000"]],"asks":[[prices[k],"10000"]]}}
        def balance(ep):
            self.assertEqual(ep,"BalanceEx")
            now[0] += dt.timedelta(seconds=1)
            return balances
        def acquire(request_id,tokens):
            return dossier_trade.acquire_economic_evidence(
                "a"*64,request_id,tokens,balance_fetch=balance,kraken_client=fetch,
                clock=lambda:now[0],pause=lambda _:None)
        first=acquire("one",["ADA","ETH","SOL"])
        view=p.economic_evidence_at_read(first,now[0],origin_snapshot_id="a"*64)
        self.assertEqual(view["base"]["ADA"]["free"],95)
        self.assertEqual(view["base"]["ETH"]["p"],18)
        self.assertEqual(set(view["base"]),{"ADA","ETH"})
        self.assertEqual(view["cash"]["USDC"]["disponibile"],"200")
        self.assertEqual(view["stati_saldo"]["EUR"],"ZERO_ESPLICITO")
        self.assertEqual(view["stati_saldo"]["USD"],"ASSENTE_DALLA_FOTOGRAFIA_COMPLETA")
        self.assertEqual(set(view["books"]),{"ADA","ETH","SOL"})
        original=json.dumps(first,sort_keys=True)
        now[0]+=dt.timedelta(hours=2)
        stale=p.economic_evidence_at_read(first,now[0],origin_snapshot_id="a"*64)
        self.assertEqual(stale["stato"],"DA_AGGIORNARE")
        self.assertEqual(stale["books"],{})
        balances["ADA"]["balance"]="80"
        balances["USDC"]["balance"]="0"
        prices["USDCEUR"]="0.8";prices["USDEUR"]="0.8"
        second=acquire("two",["ADA","SOL"])
        view=p.economic_evidence_at_read(second,now[0],origin_snapshot_id="a"*64)
        self.assertEqual(view["base"]["ADA"]["q"],80)
        self.assertEqual(view["base"]["ADA"]["p"],8)
        self.assertEqual(view["base"]["ETH"]["p"],16)
        self.assertEqual(view["cash"]["USDC"]["saldo"],"0")
        self.assertEqual(set(view["books"]),{"ADA","SOL"})
        self.assertEqual(json.dumps(first,sort_keys=True),original)
        balances["BAD"]={}
        with self.assertRaises(ValueError): acquire("bad",["ADA"])
        balances.pop("BAD")
        balances["ETH"]={"balance":"1"}
        with self.assertRaises(ValueError): acquire("alias",["ADA"])

        balances.pop("ETH")
        balances["MISSING"]={"balance":"3"}
        incomplete=acquire("missing-price",["ADA","SOL"])
        view=p.economic_evidence_at_read(incomplete,now[0],origin_snapshot_id="a"*64)
        self.assertEqual(view["stato"],"RECENTE_NON_CALCOLABILE")
        self.assertEqual(view["lacune_valutazione"],["MISSING"])
        self.assertIsNone(view["base"]["MISSING"]["p"])
        self.assertEqual(view["base"]["MISSING"]["q"],3)
        import copy
        inconsistent=copy.deepcopy(incomplete)
        inconsistent["pubblico"]["marks"]["righe"][0]["eur_per_quote"]="999"
        with self.assertRaises(p.PacketError):
            p.economic_evidence_at_read(inconsistent,now[0],origin_snapshot_id="a"*64)
        n=len(calls)
        def unavailable(_):
            raise OSError("synthetic disconnected")
        with self.assertRaises(OSError):
            dossier_trade.acquire_economic_evidence("a"*64,"disconnected",["ADA"],
                balance_fetch=unavailable,kraken_client=fetch,clock=lambda:now[0])
        self.assertEqual(len(calls),n)
        balances.pop("MISSING")
        pairs["DUPADA"]={"wsname":"ADA/USDC","altname":"DUPADA","status":"online"}
        from serve import KrakenMarketDataUnavailable
        with self.assertRaises(KrakenMarketDataUnavailable):
            acquire("ambiguous-market",["ADA","SOL"])

    def test_usdc_capacity_two_ladders_shared_fx_and_consumer(self):
        import costi_spot, dossier_trade, mercati_spot
        import copy
        pairs={k:{"wsname":v,"altname":k,"status":"online"} for k,v in
               {"AAAUSD":"AAA/USD","BBBUSD":"BBB/USD","CCCUSDC":"CCC/USDC",
                "USDCUSD":"USDC/USD"}.items()}
        def route(token, native=False):
            legs=[token+"/USDC"] if native else [token+"/USD","USDC/USD"]
            return {"tipo":"NATIVA" if native else "PERCORSO_INCROCIATO_NON_ATTESTATO_PRO",
                    "coppia_operativa":token+"/USDC","mercati_sottostanti":legs,
                    "pair_keys":[p.replace("/","") for p in legs]}
        routes=[route("AAA"),route("BBB"),route("CCC",True)]
        tokens=["AAA","BBB","CCC"]
        source={"_verified_asset_pairs":pairs,"rilevazione_utc":T.isoformat(),
                "mercati_analisi":{t:{"prezzo_eur":10,"percorso_usdc":r}
                                    for t,r in zip(tokens,routes)}}
        portfolio={"posizioni":[{"token":t,"quantita":"10","disponibile_spot":"10"} for t in tokens]}
        book={"bids":[["10","10"]],"asks":[["11","10"]]}
        fx={"bids":[["1","100"]],"asks":[["1","20"],["2","10"]]}
        calls=[]
        def fetch(ep,**kw):
            self.assertEqual(ep,"Depth")
            calls.append(kw["pair"])
            return {kw["pair"]: fx if kw["pair"]=="USDCUSD" else book}
        with mock.patch.object(dossier_trade.desk,"NOW",return_value=T),mock.patch.object(dossier_trade.time,"sleep"):
            raw=dossier_trade.liquidabilita_usdc_book(source,portfolio,saldo_recente=True,kraken_client=fetch)
        self.assertEqual(len(calls),4)
        self.assertEqual(calls.count("USDCUSD"),1)
        self.assertEqual(raw["richieste_depth"],4)
        self.assertEqual(raw["righe"][0]["stima"]["quantita_base_teorica"],"4")
        self.assertEqual(raw["righe"][0]["stima"]["quantita_senza_profondita"],"6")
        self.assertEqual(raw["righe"][0]["stima"]["lordo_usdc"],"30")
        self.assertEqual(raw["righe"][0]["stima"]["netto_fee_ipotetica_usdc"],"29.76")
        self.assertEqual(raw["righe"][1]["stima"],raw["righe"][0]["stima"])
        self.assertEqual(raw["righe"][2]["stima"]["netto_fee_ipotetica_usdc"],"99.2")
        positions=[{"indice":i,"token":t,"stato_identita":"VALIDA","quantita_spot":"10",
                    "disponibile_spot":"10","percorso_usdc":r} for i,(t,r) in enumerate(zip(tokens,routes))]
        dossier={"fotografia_portafoglio_sha256":"hash","profondita_book_pubblica":raw}
        packet=p.book_150_per_gpt(dossier,positions,"hash",T.isoformat(),T,target_eur=None)
        self.assertEqual(packet["schema"],"USDC_V1")
        b={"patrimonio":{"profondita_book_pubblica":packet,"posizioni":positions}}
        read=bridge.stato_book_150_alla_lettura(b,T,mercato_stato="RECENTE",saldo_stato="RECENTE")
        self.assertEqual(read["book_recenti"],3)
        self.assertEqual(read["righe_usdc"][0]["stima"]["netto_fee_ipotetica_usdc"],"29.76")
        self.assertIsNotNone(read["righe_usdc"][0]["books_osservati"])
        tampered=copy.deepcopy(b)
        tampered["patrimonio"]["profondita_book_pubblica"]["righe"][0]["books_osservati"][0]["bids"][0][0]="8"
        invalid=bridge.stato_book_150_alla_lettura(tampered,T,mercato_stato="RECENTE",saldo_stato="RECENTE")
        self.assertIsNone(invalid["righe_usdc"][0]["stima"])
        self.assertIsNone(invalid["righe_usdc"][0]["books_osservati"])
        inv=p.funding_inventory(positions,{"USDC":{"saldo":"30","disponibile":"20"}},read,
                                market_status="RECENTE",balance_status="RECENTE")
        self.assertEqual(inv["liquidita_per_valuta"]["USDC"]["disponibile"],"20")
        self.assertEqual(inv["fonti_alternative"][0]["massimo_usdc_ipotetico"],"29.76")
        self.assertIsNone(inv["obiettivo_monetario"])

        for moment,balance in ((T+dt.timedelta(minutes=6),"RECENTE"),(T,"DA_AGGIORNARE")):
            stale=bridge.stato_book_150_alla_lettura(b,moment,mercato_stato="RECENTE",saldo_stato=balance)
            self.assertTrue(all(x["stima"] is None for x in stale["righe_usdc"]))
        for key,value in (("stima",dict(raw["righe"][0]["stima"],netto_fee_ipotetica_usdc="999")),
                          ("orari_book_utc",[T.isoformat(),(T+dt.timedelta(seconds=1)).isoformat()])):
            bad=copy.deepcopy(dossier)
            bad["profondita_book_pubblica"]["righe"][0][key]=value
            self.assertEqual(p.book_150_per_gpt(bad,positions,"hash",T.isoformat(),T,target_eur=None)["stato"],"NON_ATTESTATO")
        with self.assertRaises(ValueError):
            mercati_spot.checked_depth({"BBBUSD":book},"AAAUSD","AAA/USD",{"AAAUSD":{"pair":"AAA/USD"}})
        calls.clear()
        with mock.patch.object(dossier_trade.desk,"NOW",return_value=T),mock.patch.object(dossier_trade.time,"sleep"):
            budget=dossier_trade.liquidabilita_usdc_book(source,portfolio,saldo_recente=True,
                                                         kraken_client=fetch,max_calls=2)
        self.assertEqual(len(calls),2)
        self.assertEqual(budget["righe"][1]["stato"],"RINVIATO_LIMITE_RICHIESTE")
        self.assertEqual(budget["righe"][2]["stato"],"RINVIATO_LIMITE_RICHIESTE")
        reverse=dict(routes[0],mercati_sottostanti=["AAA/USD","USD/USDC"])
        inverse={"bids":[["1","20"],["0.5","20"]],"asks":[["1","100"]]}
        self.assertEqual(costi_spot.stima_liquidabilita_usdc(reverse,[book,inverse],"10"),
                         raw["righe"][0]["stima"])


    def test_kdd91_native_fx_and_shared_ladder_not_double_counted(self):
        import costi_spot
        from fractions import Fraction
        route={"tipo":"NATIVA","coppia_operativa":"AAA/USDC",
               "mercati_sottostanti":["AAA/USDC"],"pair_keys":["AAAUSDC"]}
        original=[{"bids":[["4","25"]],"asks":[["4","25"]]}]
        first=costi_spot.simulate_usdc_amount(route,original,side="buy",input_amount="100",
                                            fee_rates=["0.01"],consume=True)
        self.assertEqual(first["output_esatto"],Fraction(99,4))
        self.assertEqual(first["books_residui"][0]["asks"],[])
        second=costi_spot.simulate_usdc_amount(route,first["books_residui"],side="buy",
                                             input_amount="100",fee_rates=["0.01"],consume=True)
        self.assertEqual(second["stato"],"SIMULAZIONE_PARZIALE_NON_APPROVATA")
        self.assertEqual(second["output_esatto"],0)
        self.assertEqual(second["residui"]["USDC"],"100")
        self.assertEqual(original[0]["asks"],[["4","25"]])
        # Opposite side remains available; empty ask is not a new order book.
        reverse=costi_spot.simulate_usdc_amount(route,first["books_residui"],side="sell",
                                             input_amount="10",fee_rates=["0.01"],consume=True)
        self.assertEqual(reverse["output_esatto"],Fraction(198,5))
        fx={"tipo":"CAMBIO_NATIVO","coppia_operativa":"EUR/USDC",
            "mercati_sottostanti":["USDC/EUR"],"pair_keys":["USDCZEUR"]}
        book=[{"bids":[["0.9","100"]],"asks":[["0.9","100"]]}]
        converted=costi_spot.simulate_usdc_amount(fx,book,side="sell",input_amount="90",
                                             fee_rates=["0"],consume=True)
        self.assertEqual(converted["output_esatto"],100)
        self.assertEqual(converted["books_residui"][0]["asks"],[])
        cross={"tipo":"PERCORSO_INCROCIATO_NON_ATTESTATO_PRO","coppia_operativa":"BBB/USDC",
               "mercati_sottostanti":["BBB/EUR","USDC/EUR"],"pair_keys":["BBBEUR","USDCZEUR"]}
        failed=costi_spot.simulate_usdc_amount(cross,[{"bids":[["9","100"]],"asks":[["9","100"]]},
                   converted["books_residui"][0]],side="sell",input_amount="10",fee_rates=["0","0"],consume=True)
        self.assertEqual(failed["stato"],"SIMULAZIONE_PARZIALE_NON_APPROVATA")
        self.assertEqual(failed["residui"]["EUR"],"90")
        self.assertEqual(failed["output_esatto"],0)

    def test_recent_book_does_not_override_stale_market_or_balance(self):
        from scripts import kdd_bridge_g2 as bridge
        packet = {"patrimonio": {"book_pubblico_150": {
            "stato": "STIMA_BOOK_CON_FEE_IPOTETICA",
            "righe": [{"indice": 0, "token": "BTC",
                       "stato": "BOOK_PUBBLICO_OSSERVATO",
                       "osservato_utc": T.isoformat()}]}}}
        fresh = bridge.stato_book_150_alla_lettura(
            packet, T, mercato_stato="RECENTE", saldo_stato="RECENTE")
        self.assertEqual(fresh["stato"], "RECENTE_SOLO_FEE_IPOTETICA")
        for market, balance in (("RECENTE", "DA_AGGIORNARE"),
                                ("DA_AGGIORNARE", "RECENTE"),
                                ("DA_AGGIORNARE", "DA_AGGIORNARE")):
            with self.subTest(market=market, balance=balance):
                result = bridge.stato_book_150_alla_lettura(
                    packet, T, mercato_stato=market, saldo_stato=balance)
                self.assertEqual(result["stato"], "DATI_BASE_NON_RECENTI")
        old = bridge.stato_book_150_alla_lettura(
            packet, T + dt.timedelta(minutes=6),
            mercato_stato="RECENTE", saldo_stato="RECENTE")
        self.assertEqual(old["stato"], "SCADUTO")


    def test_bridge_rechecks_book_age_at_read(self):
        packet = {"patrimonio": {"book_pubblico_150": {
            "stato": "STIMA_BOOK_CON_FEE_IPOTETICA",
            "righe": [{"stato": "BOOK_PUBBLICO_OSSERVATO",
                       "osservato_utc": T.isoformat()}]}}}
        fresh = bridge.stato_book_150_alla_lettura(
            packet, T, mercato_stato="RECENTE", saldo_stato="RECENTE")
        old = bridge.stato_book_150_alla_lettura(
            packet, T+dt.timedelta(minutes=6),
            mercato_stato="RECENTE", saldo_stato="RECENTE")
        self.assertEqual(fresh["stato"], "RECENTE_SOLO_FEE_IPOTETICA")
        self.assertEqual(old["stato"], "SCADUTO")
        self.assertEqual(old["book_scaduti"], 1)
        self.assertEqual(bridge.stato_book_150_alla_lettura(
            {"patrimonio": {}}, T)["stato"], "NON_ATTESTATO")
        malformed = json.loads(json.dumps(packet))
        malformed["patrimonio"]["book_pubblico_150"]["righe"][0]["osservato_utc"] = "no"
        self.assertEqual(bridge.stato_book_150_alla_lettura(
            malformed, T)["stato"], "NON_VERIFICABILE")

    def test_book_packet_rejects_wrong_wallet_pair_and_stale_time(self):
        first = {"indice": 0, "token": "ADA", "stato_identita": "VALIDA",
                 "quantita_spot": "200", "disponibile_spot": "200",
                 "fonte_prezzo_eur": {"pair": "ADA/EUR", "pair_key": "ADAEUR"}}
        second = {"indice": 1, "token": "ETH", "stato_identita": "VALIDA",
                  "quantita_spot": "1", "disponibile_spot": "1",
                  "fonte_prezzo_eur": {"pair": "ETH/EUR", "pair_key": "XETHZEUR"}}
        import costi_spot
        bids = [["2000", "0.5", 1]]
        estimate = costi_spot.stima_vendita_book_150(bids, "1")
        record = {"indice": 1, "token": "ETH", "stato": "BOOK_PUBBLICO_OSSERVATO",
                  "pair": "ETH/EUR", "pair_key": "XETHZEUR",
                  "osservato_utc": T.isoformat(), "bids_osservati": bids,
                  "stima": estimate}
        dossier = {"fotografia_portafoglio_sha256": "hash123",
                   "finanziamento_150_book_pubblico": {
                       "rilevazione_mercato_utc": T.isoformat(),
                       "righe": [{"indice": 0, "token": "ADA",
                                  "stato": "SOTTO_150_LORDI_SU_PREZZO_INDICATIVO"}, record]}}
        self.assertEqual(p.book_150_per_gpt(
            dossier, [first, second], "hash123", T.isoformat(), T)["stato"],
            "STIMA_BOOK_CON_FEE_IPOTETICA")
        self.assertEqual(p.book_150_per_gpt(
            dossier, [first, second], "another", T.isoformat(), T)["stato"],
            "NON_ATTESTATO")
        tampered = json.loads(json.dumps(dossier))
        tampered["finanziamento_150_book_pubblico"]["righe"][1]["pair"] = "BTC/EUR"
        self.assertEqual(p.book_150_per_gpt(
            tampered, [first, second], "hash123", T.isoformat(), T)["stato"],
            "NON_ATTESTATO")
        tampered_net = json.loads(json.dumps(dossier))
        tampered_net["finanziamento_150_book_pubblico"]["righe"][1]["stima"]["proventi_netto_fee_ipotesi_eur"] = "999"
        self.assertEqual(p.book_150_per_gpt(
            tampered_net, [first, second], "hash123", T.isoformat(), T)["stato"],
            "NON_ATTESTATO")
        late = p.book_150_per_gpt(
            dossier, [first, second], "hash123", T.isoformat(),
            T + dt.timedelta(minutes=7))
        self.assertEqual(late["righe"][1]["freschezza"], "SCADUTO")

    def test_book_acquisition_two_owned_assets_only_and_bounded_calls(self):
        import dossier_trade
        source = {"rilevazione_utc": T.isoformat(),
                  "markets": {"BTC": {"token": "BTC", "pair": "XBT/EUR",
                                      "pair_key": "XXBTZEUR", "prezzo_eur": "70000"},
                              "ETH": {"token": "ETH", "pair": "ETH/EUR",
                                      "pair_key": "XETHZEUR", "prezzo_eur": "2000"},
                              "SOL": {"token": "SOL", "pair": "SOL/EUR",
                                      "pair_key": "SOLEUR", "prezzo_eur": "20"}}}
        source["_verified_asset_pairs"] = {
            "XXBTZEUR": {"wsname": "XBT/EUR", "altname": "XBTEUR", "status": "online"},
            "XETHZEUR": {"wsname": "ETH/EUR", "altname": "ETHEUR", "status": "online"},
            "SOLEUR": {"wsname": "SOL/EUR", "altname": "SOLEUR", "status": "online"}}
        portfolio = {"posizioni": [
            {"token": "BTC", "quantita": "0.003", "disponibile_spot": "0.003"},
            {"token": "ETH", "quantita": "0.1", "disponibile_spot": "0.1"},
            {"token": "SOL", "quantita": "1", "disponibile_spot": "1"}]}
        calls = []
        def fake(endpoint, **kwargs):
            calls.append((endpoint, kwargs["pair"], kwargs["count"]))
            return {kwargs["pair"]: {"bids": [["70000" if kwargs["pair"] == "XXBTZEUR"
                                             else "2000" if kwargs["pair"] == "XETHZEUR"
                                             else "20", "0.5", 1]]}}
        with mock.patch.object(dossier_trade.desk, "NOW", return_value=T),\
             mock.patch.object(dossier_trade.time, "sleep"):
            out = dossier_trade.finanziamento_150_book(
                source, portfolio, saldo_recente=True, kraken_client=fake)
        self.assertEqual(len(calls), 3)
        self.assertEqual(set(x[1] for x in calls), {"XXBTZEUR", "XETHZEUR", "SOLEUR"})
        self.assertTrue(all(x[0] == "Depth" and x[2] == 25 for x in calls))
        self.assertEqual([x["stato"] for x in out["righe"]],
                         ["BOOK_PUBBLICO_OSSERVATO",
                          "BOOK_PUBBLICO_OSSERVATO",
                          "BOOK_PUBBLICO_OSSERVATO"])
        self.assertEqual(out["richieste_depth"], 3)
        from decimal import Decimal
        self.assertEqual(Decimal(out["righe"][2]["stima"]["proventi_netto_fee_ipotesi_eur"]), Decimal("9.92"))
        def mismatched(endpoint, **kwargs):
            return {"WRONG_PAIR": {"bids": [["70000", "1", 1]]}}
        bad = dossier_trade.finanziamento_150_book(
            source, portfolio, saldo_recente=True, kraken_client=mismatched)
        self.assertEqual(bad["righe"][0]["stato"], "BOOK_NON_VERIFICATO")
        self.assertEqual(bad["righe"][1]["stato"], "BOOK_NON_VERIFICATO")
        out_stale = dossier_trade.finanziamento_150_book(
            source, portfolio, saldo_recente=False, kraken_client=fake)
        self.assertEqual(out_stale["richieste_depth"], 0)

    def test_book_150_kraken_bids_and_hypothetical_fee(self):
        import costi_spot
        rows = [["2000", "0.05", 1], ["1990", "0.20", 1]]
        quote = costi_spot.stima_vendita_book_150(
            rows, "0.2", target_eur="150", fee_ipotesi="0.008")
        self.assertEqual(quote["stato"],
                         "150_NETTI_SOLO_CON_FEE_IPOTETICA_E_BOOK_FOTOGRAFATO")
        self.assertEqual(quote["livelli_bid_utilizzati"], 2)
        self.assertTrue(quote["nessun_fill_attestato"])
        self.assertEqual(quote["fee_ipotetica_pct"], "0.800")
        self.assertIn("Fee NON verificata", quote["limite"])

    def test_book_150_partial_depth_balance_and_adversarial_rejections(self):
        import costi_spot
        rows = [["2000", "0.01", 1], ["1900", "0.01", 1]]
        quote = costi_spot.stima_vendita_book_150(rows, "1")
        self.assertEqual(quote["stato"], "PROFONDITA_BOOK_INSUFFICIENTE")
        quote = costi_spot.stima_vendita_book_150(
            [["2000", "1", 1]], "0.01")
        self.assertEqual(quote["stato"], "SALDO_DISPONIBILE_INSUFFICIENTE")
        for bids in ([["2000", "0.2"], ["2001", "0.3"]],
                     [["2000", "-1"]], [["NaN", "1"]],
                     [["2000", "0.1"], ["2000", "1"]], []):
            with self.subTest(bids=bids):
                with self.assertRaises(ValueError):
                    costi_spot.stima_vendita_book_150(bids, "1")
        with self.assertRaises(ValueError):
            costi_spot.stima_vendita_book_150([["1000", "1"]], "1",
                                             fee_ipotesi="1")


    def test_rt1_f1_exact_decimal_reaches_target_and_flexible_smaller_case(self):
        import costi_spot
        from decimal import Decimal
        exact = costi_spot.stima_vendita_book_150(
            [["14.27305907", "100"]], "100", target_eur="150", fee_ipotesi="0.008")
        self.assertEqual(exact["stato"], "150_NETTI_SOLO_CON_FEE_IPOTETICA_E_BOOK_FOTOGRAFATO")
        self.assertGreaterEqual(Decimal(exact["proventi_netto_fee_ipotesi_eur"]), Decimal("150"))
        smaller = costi_spot.stima_vendita_book_150(
            [["1", "140"]], "140", target_eur="150", fee_ipotesi="0.008")
        self.assertNotEqual(smaller["stato"], "150_NETTI_SOLO_CON_FEE_IPOTETICA_E_BOOK_FOTOGRAFATO")
        self.assertEqual(Decimal(smaller["proventi_netto_fee_ipotesi_eur"]), Decimal("138.880"))

    def test_rt1_f2_wrong_rest_key_is_rejected_before_depth(self):
        import dossier_trade
        pairs = {
            "XXBTZEUR": {"wsname": "XBT/EUR", "status": "online", "altname": "XBTEUR"},
            "XETHZEUR": {"wsname": "ETH/EUR", "status": "online", "altname": "ETHEUR"}}
        source = {"rilevazione_utc": T.isoformat(), "_verified_asset_pairs": pairs,
                  "markets": {"BTC": {"token": "BTC", "pair": "XBT/EUR",
                                       "pair_key": "XETHZEUR", "prezzo_eur": "70000"}}}
        portfolio = {"posizioni": [{"token": "BTC", "quantita": "0.01",
                                     "disponibile_spot": "0.01"}]}
        calls = []
        def fake(endpoint, **kwargs):
            calls.append((endpoint, kwargs))
            return {"XETHZEUR": {"bids": [["2000", "1", 1]]}}
        with mock.patch.object(dossier_trade.desk, "NOW", return_value=T), \
             mock.patch.object(dossier_trade.time, "sleep"):
            out = dossier_trade.finanziamento_150_book(
                source, portfolio, saldo_recente=True, kraken_client=fake)
        self.assertEqual(out["richieste_depth"], 0)
        self.assertNotEqual(out["righe"][0]["stato"], "BOOK_PUBBLICO_OSSERVATO")
        self.assertEqual(calls, [])

    def test_rt2_f2_duplicate_wsname_rejected_before_depth_and_gpt(self):
        """Two different REST keys share XBT/EUR despite distinct altname."""
        import serve
        import dossier_trade
        pairs = {
            "XXBTZEUR": {"wsname": "XBT/EUR", "status": "online", "altname": "XBTEUR"},
            "XETHZEUR": {"wsname": "XBT/EUR", "status": "online", "altname": "ETHEUR"}}
        source = {"rilevazione_utc": T.isoformat(), "_verified_asset_pairs": pairs,
                  "markets": {"BTC": {"token": "BTC", "pair": "XBT/EUR",
                                       "pair_key": "XXBTZEUR", "prezzo_eur": "70000"}}}
        portfolio = {"posizioni": [{"token": "BTC", "quantita": "0.01",
                                     "disponibile_spot": "0.01"}]}
        calls = []
        def depth(endpoint, **kwargs):
            calls.append((endpoint, kwargs["pair"]))
            return {kwargs["pair"]: {"bids": [["70000", "0.1", T.timestamp()]]}}
        for rows in (pairs, dict(reversed(list(pairs.items())))):
            with self.subTest(order=list(rows)):
                calls.clear()
                with mock.patch.object(dossier_trade.desk, "NOW", return_value=T), \
                     mock.patch.object(dossier_trade.time, "sleep"):
                    funding = dossier_trade.finanziamento_150_book(
                        dict(source, _verified_asset_pairs=rows), portfolio,
                        saldo_recente=True, kraken_client=depth)
                with self.subTest(consumer="producer"):
                    self.assertEqual(calls, [], "Ambiguous REST/wsname must never request Depth")
                    self.assertNotEqual(funding["righe"][0]["stato"], "BOOK_PUBBLICO_OSSERVATO")
                position = {"indice": 0, "token": "BTC", "stato_identita": "VALIDA",
                            "quantita_spot": "0.01", "disponibile_spot": "0.01",
                            "fonte_prezzo_eur": {"pair": "XBT/EUR", "pair_key": "XXBTZEUR"}}
                dossier = {"fotografia_portafoglio_sha256": "synthetic-digest",
                           "finanziamento_150_book_pubblico": funding}
                packet_book = p.book_150_per_gpt(
                    dossier, [position], "synthetic-digest", T.isoformat(), T)
                read = bridge.stato_book_150_alla_lettura(
                    {"patrimonio": {"book_pubblico_150": packet_book}}, T,
                    mercato_stato="RECENTE", saldo_stato="RECENTE")
                with self.subTest(consumer="GPT"):
                    self.assertFalse(any("stima" in row for row in packet_book["righe"]))
                    self.assertNotEqual(read["stato"], "RECENTE_SOLO_FEE_IPOTETICA")
                with self.subTest(consumer="catalog"):
                    with self.assertRaises(serve.KrakenMarketDataUnavailable):
                        serve.spot_catalog(lambda _: rows)

    def test_rt2_f2_valid_kraken_btc_xbt_alias_keeps_depth_and_gpt(self):
        import serve
        import dossier_trade
        pairs = {
            "XXBTZEUR": {"wsname": "XBT/EUR", "status": "online", "altname": "XBTEUR"},
            "XETHZEUR": {"wsname": "ETH/EUR", "status": "online", "altname": "ETHEUR"}}
        catalog = serve.spot_catalog(lambda _: pairs)
        self.assertEqual(catalog["XXBTZEUR"]["pair"], "XBT/EUR")
        source = {"rilevazione_utc": T.isoformat(), "_verified_asset_pairs": pairs,
                  "markets": {"BTC": {"token": "BTC", "pair": "XBT/EUR",
                                       "pair_key": "XXBTZEUR", "prezzo_eur": "70000"}}}
        portfolio = {"posizioni": [{"token": "BTC", "quantita": "0.01",
                                     "disponibile_spot": "0.01"}]}
        calls = []
        def depth(endpoint, **kwargs):
            calls.append((endpoint, kwargs["pair"]))
            return {kwargs["pair"]: {"bids": [["70000", "0.1", T.timestamp()]]}}
        with mock.patch.object(dossier_trade.desk, "NOW", return_value=T), \
             mock.patch.object(dossier_trade.time, "sleep"):
            funding = dossier_trade.finanziamento_150_book(
                source, portfolio, saldo_recente=True, kraken_client=depth)
        self.assertEqual(calls, [("Depth", "XXBTZEUR")])
        self.assertEqual(funding["righe"][0]["stato"], "BOOK_PUBBLICO_OSSERVATO")
        position = {"indice": 0, "token": "BTC", "stato_identita": "VALIDA",
                    "quantita_spot": "0.01", "disponibile_spot": "0.01",
                    "fonte_prezzo_eur": {"pair": "XBT/EUR", "pair_key": "XXBTZEUR"}}
        dossier = {"fotografia_portafoglio_sha256": "synthetic-digest",
                   "finanziamento_150_book_pubblico": funding}
        packet_book = p.book_150_per_gpt(
            dossier, [position], "synthetic-digest", T.isoformat(), T)
        self.assertEqual(packet_book["righe"][0]["stato"], "BOOK_PUBBLICO_OSSERVATO")
        self.assertIn("netto_fee_ipotetica_eur", packet_book["righe"][0]["stima"])
        self.assertEqual(bridge.stato_book_150_alla_lettura(
            {"patrimonio": {"book_pubblico_150": packet_book}}, T,
            mercato_stato="RECENTE", saldo_stato="RECENTE")["stato"],
            "RECENTE_SOLO_FEE_IPOTETICA")

    def test_rt1_f3_future_book_is_not_recent(self):
        row = {"stato": "BOOK_PUBBLICO_OSSERVATO",
               "osservato_utc": (T + dt.timedelta(seconds=90)).isoformat()}
        pkt = {"patrimonio": {"book_pubblico_150": {
            "stato": "STIMA_BOOK_CON_FEE_IPOTETICA", "righe": [row]}}}
        out = bridge.stato_book_150_alla_lettura(
            pkt, T, mercato_stato="RECENTE", saldo_stato="RECENTE")
        self.assertNotEqual(out["stato"], "RECENTE_SOLO_FEE_IPOTETICA")
        self.assertEqual(out["stato"], "OROLOGIO_INCOERENTE")

    def test_rt1_f7_both_invested_and_total_portfolio_denominators(self):
        from decimal import Decimal
        positions = [
            {"indice": 0, "token": "ETH", "stato_identita": "VALIDA",
             "prezzo_eur": "1000", "quantita_spot": "2", "disponibile_spot": "2",
             "valore_eur": "2000",
             "fonte_prezzo_eur": {"token": "ETH", "pair": "ETH/EUR", "valuta": "EUR"}},
            {"indice": 1, "token": "BTC", "stato_identita": "VALIDA",
             "prezzo_eur": "800", "quantita_spot": "1", "disponibile_spot": "1",
             "valore_eur": "800",
             "fonte_prezzo_eur": {"token": "BTC", "pair": "XBT/EUR", "valuta": "EUR"}}]
        result = p.alternative_liquidazione_150_lorda(
            positions, "2800", mercato_stato="RECENTE", saldo_stato="RECENTE")
        eth = result["alternative"][0]
        self.assertEqual(Decimal(eth["peso_asset_post_alleggerimento_pct"]), Decimal("69.81"))
        self.assertEqual(Decimal(eth["peso_asset_su_intero_patrimonio_pct"]), Decimal("66.07"))
        self.assertEqual(Decimal(eth["liquidita_teorica_ricavata_eur"]), Decimal("150"))
        self.assertEqual(result["alternativa_senza_operazione"]["azione"], "NON_CONVERTIRE_ORA")


    def test_rt1_real_producer_dossier_packet_and_gpt_bridge(self):
        """Actual source JSON -> verified AssetPairs -> Depth -> dossier -> GPT packet."""
        import dossier_trade
        import copy
        from scripts import test_kdd_wallet_packet_g0 as fixtures
        fixture = fixtures.WalletPacketG0Tests(
            "test_wallet_first_all_assets_even_if_quote_missing")
        fixture.setUp()
        self.addCleanup(fixture.doCleanups)
        asset_pairs = {
            "ADAEUR": {"wsname": "ADA/EUR", "status": "online", "altname": "ADAEUR"},
            "XETHZEUR": {"wsname": "ETH/EUR", "status": "online", "altname": "ETHEUR"}}
        source = dict(fixture.snapshot, _verified_asset_pairs=asset_pairs)
        calls = []
        def depth(endpoint, **kwargs):
            self.assertEqual(endpoint, "Depth")
            calls.append(kwargs["pair"])
            price = "2000" if kwargs["pair"] == "XETHZEUR" else "1"
            return {kwargs["pair"]: {"bids": [[price, "2", T.timestamp()]]}}
        with mock.patch.object(dossier_trade.desk, "NOW", return_value=T), \
             mock.patch.object(dossier_trade.time, "sleep"):
            funding = dossier_trade.finanziamento_150_book(
                source, fixture.portfolio, saldo_recente=True,
                kraken_client=depth, target_eur=None)
        self.assertEqual(set(calls), {"XETHZEUR", "ADAEUR"})
        self.assertEqual(funding["righe"][1]["stato"], "BOOK_PUBBLICO_OSSERVATO")
        self.assertEqual(funding["righe"][0]["stato"], "BOOK_PUBBLICO_OSSERVATO")
        self.assertLess(
            float(funding["righe"][0]["stima"]["proventi_netto_fee_ipotesi_eur"]), 150)
        fixture.dossier["profondita_book_pubblica"] = funding
        fixture.dossier["fotografia_portafoglio_sha256"] = p.portfolio_identity(fixture.portfolio)
        fixture.report["fotografia_portafoglio_sha256"] = p.portfolio_identity(fixture.portfolio)
        fixture.dump()
        packet = p.build(fixture.root, now=T)
        self.assertEqual(packet["patrimonio"]["profondita_book_pubblica"]["stato"],
                         "STIMA_BOOK_DISPONIBILITA_CON_FEE_IPOTETICA")
        alternative = packet["patrimonio"]["profondita_book_pubblica"]["righe"][0]["stima"]
        self.assertNotIn("sotto_riferimento_non_esclusa",alternative)
        self.assertIsNone(alternative["usdc_effettivamente_disponibili_da_vendita"])
        self.assertGreater(float(alternative["netto_fee_ipotetica_eur"]), 0)
        prepared = bridge.prepare(fixture.root, now=T, _fixture=True)
        context = bridge.read_context(prepared, now=T)
        self.assertEqual(context["book_alla_lettura"]["stato"],
                         "RECENTE_SOLO_FEE_IPOTETICA")
        late = bridge.read_context(prepared, now=T + dt.timedelta(minutes=7))
        self.assertNotEqual(late["book_alla_lettura"]["stato"],
                            "RECENTE_SOLO_FEE_IPOTETICA")
        self.assertTrue(packet["nessun_ordine"])
        wrong = copy.deepcopy(source)
        wrong["_verified_asset_pairs"]["XETHZEUR"]["wsname"] = "XBT/EUR"
        calls.clear()
        with mock.patch.object(dossier_trade.desk, "NOW", return_value=T), \
             mock.patch.object(dossier_trade.time, "sleep"):
            bad = dossier_trade.finanziamento_150_book(
                wrong, fixture.portfolio, saldo_recente=True, kraken_client=depth)
        self.assertNotIn("XETHZEUR", calls)
        self.assertNotEqual(bad["righe"][1]["stato"], "BOOK_PUBBLICO_OSSERVATO")



if __name__ == "__main__":
    unittest.main()
