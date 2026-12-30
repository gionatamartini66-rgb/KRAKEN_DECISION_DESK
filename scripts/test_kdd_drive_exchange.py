"""Real bridge + user-interface handoff tests; no Drive/network/phone involved."""
import copy
import datetime as dt
import hashlib
import html
import json
from pathlib import Path
import tempfile
import unittest
from unittest import mock

from scripts import kdd_drive_exchange as exchange
from scripts import kdd_bridge_g2 as bridge
from scripts import kdd_drive_index as index
from scripts import test_kdd_bridge_g2 as fixtures


class DriveUIHandoffTests(unittest.TestCase):
    def setUp(self):
        original=fixtures.BridgeG2Tests(
            "test_01_real_original_producer_retains_all_rows_and_eur_provenance")
        original.setUp()
        self.addCleanup(original.doCleanups)
        self.original=original
        # Explicit first-install enrollment of this freshly isolated synthetic
        # fixture; production never auto-enrolls or migrates existing history.
        if hasattr(exchange, "initialize_decision_continuity"):
            exchange.initialize_decision_continuity(
                mode="NEW", acknowledgement="INIZIALIZZO_NUOVO_STORICO")
        self.sync=Path(tempfile.mkdtemp(prefix="kdd-drive-ui-",dir=original.home))
        p=mock.patch.object(exchange,"EXCHANGE_ROOT",self.sync)
        p.start()
        self.addCleanup(p.stop)

    def _prospective_fixture(self, moment, *, prices=(1.,2000.), quantities=("4.20","1.0"), missing=()):
        """Real packet producer on invented, independently timestamped balances."""
        f=self.original.fixture
        iso=moment.isoformat(timespec="seconds")
        f.portfolio["data_ora_saldo_privato_utc"]=iso
        f.portfolio["fonte_quantita"]="Kraken BalanceEx API privata SOLA LETTURA, "+iso
        f.portfolio["posizioni"]=[]
        f.report["posizioni"]=[]
        f.snapshot["markets"]={}
        f.snapshot["rilevazione_utc"]=iso
        f.snapshot["trends"]={}
        f.dossier={"kraken_istantanea_utc":iso}
        f.report["rilevazione_utc"]=iso
        f.report["saldo_stato"]={"ultimo_tentativo":"RIUSCITO","origine":"KRAKEN_BALANCEEX","acquisizione_saldo_utc":iso}
        total=0.
        for token,qty,price,key in zip(("ADA","ETH"),quantities,prices,("ADAEUR","XETHZEUR")):
            if token in missing:continue
            f.portfolio["posizioni"].append({"token":token,"quantita":qty,"disponibile_spot":qty,"costo_medio_eur":None})
            f.snapshot["markets"][token]={"token":token,"pair":token+"/EUR","pair_key":key,"prezzo_eur":price}
            value=float(qty)*price;total+=value
            f.report["posizioni"].append({"token":token,"quantita":qty,"prezzo_eur":price,"valore_eur":value,
                "pl_non_realizzato_eur":None,"decisione":"NESSUNA DECISIONE","note":[]})
        f.report["totale_stimato_eur"]=total
        f.report["totale_parziale"]=False
        f.report["stato_totale"]="COMPLETO"
        f.report["posizioni_valorizzate"]=len(f.report["posizioni"])
        f.report["posizioni_incomplete"]=0
        f.report["fotografia_portafoglio_sha256"]=bridge.wallet.portfolio_identity(f.portfolio)
        f.dump()
        return bridge.prepare(f.root,now=moment,_fixture=True)

    def _prospective_proposal(self,bundle,created):
        old=copy.deepcopy(self.original.plan)
        old.update(schema=bridge.SCHEMA_PROSPECTIVE,proposta_id="PROSP-1",
                   snapshot_id=bundle["packet_sha256"],snapshot_utc=bundle["packet"]["rilevazione_kdd_utc"],
                   creato_utc=created.isoformat(timespec="seconds"),
                   scenario="Scenario quantitativo sintetico",scenario_alternativo="Conservazione sintetica",
                   confronto_prospettico={"stato":"SIMULAZIONE","orizzonte_utc":(created+dt.timedelta(days=1)).isoformat(),
                       "cash_eur_iniziale":"0","principale":{"variazioni_quantita":{"ADA":"-2"},"costo_eur_ipotetico":"0.10"},
                       "alternativa":{"variazioni_quantita":{},"costo_eur_ipotetico":"0"}})
        old["posizioni"]=old["posizioni"][:2]
        old["posizioni"][0]["azione"]="ALLEGGERIRE"
        return old

    def _persist_bundle(self,bundle):
        folder=bridge.private_directory(bridge.OUTBOX,create=True)
        bridge.exclusive_json(folder,bridge.digest(bundle)+".json",bundle)

    def test_mobile_selection(self):
        from zoneinfo import ZoneInfoNotFoundError
        from scripts import kdd27_runtime as rt
        for stamp,prefix in (("2026-12-20T23:15Z","21-12 00.15"),("2026-07-20T23:15Z","21-07 01.15"),
                             ("2026-03-29T01:00Z","29-03 03.00"),("2026-10-25T01:00Z","25-10 02.00")):
            with mock.patch.object(index,"ZoneInfo",side_effect=ZoneInfoNotFoundError):
                self.assertTrue(index.label(stamp,"abcd").startswith(prefix))
        for sub in ("Dossier","Aggiornamenti"):
            (self.sync/sub).mkdir()
        older=self._prospective_fixture(fixtures.T)
        newer=self._prospective_fixture(fixtures.T+dt.timedelta(seconds=2))
        for item in (older,newer):
            self._persist_bundle(item)
            name=exchange._export_bundle(item)
            self.assertTrue(name.startswith("Dossier/D "))
            self.assertEqual((self.sync/name).read_bytes(),bridge.canonical(item)+b"\n")
        oid=older["packet_sha256"]
        self.assertIn("origine="+oid,exchange.evidence_archive_page())
        page=exchange.render_page("synthetic",selected=oid)
        self.assertIn("value='"+oid+"'",page)
        with mock.patch.object(rt,"Store") as store:
            store.return_value.enqueue_economic.return_value={"request_id":"test"}
            exchange.handle("evidenze",bridge.canonical({"snapshot_origine":oid,"tokens":["ADA","ETH"]}))
            store.return_value.enqueue_economic.assert_called_once_with(oid,["ADA","ETH"])
        self.assertIn(Path(name).name,exchange.latest_export())

    def test_mobile_map(self):
        def row(t,candidate):
            node={"serie_ohlcv_chiuse":[{"close":1}]*200,"candele_chiuse":200}
            frames={k:{"evidenza_4tf":dict(node)} if candidate else dict(node) for k in ("15m","1H","4H","1D")}
            return {"token":t,("analisi_candidato_4tf" if candidate else "analisi_4tf"):{"coppia":t+"/USD","timeframe":frames}}
        for n,m in [(10,4),(3,2)]:
            packet={"patrimonio":{"posizioni":[row("FET",False)]+[row("T"+str(i),False) for i in range(n-1)]},
                    "opportunita_esterne_scanner":[row("FET",True),row("FIDD",True)]+[row("K"+str(i),True) for i in range(m-2)],
                    "terminale":{"dato":0}}
            packet["avvio_chat"]=bridge.wallet.reading_map(packet)
            a=bridge.wallet.inspect_packet(packet)
            self.assertTrue(a["mappa_coerente"])
            self.assertEqual([sum(v[5] for v in a["mappa"]["serie"] if v[0]==k) for k in ("posizioni","candidati")],[800*n,800*m])
            del packet["terminale"]
            packet["opportunita_esterne_scanner"][0]["analisi_candidato_4tf"]["timeframe"].pop("4H")
            packet["patrimonio"]["posizioni"][1]["analisi_4tf"]["coppia"]="ZZ/USD"
            bad=bridge.wallet.inspect_packet(packet)
            self.assertEqual(len(bad["anomalie_serie"]),5)
            self.assertIn("terminale",bad["sezioni_discordi"])
            packet["avvio_chat"]=bridge.wallet.reading_map(packet)
            partial=bridge.wallet.inspect_packet(packet)
            self.assertTrue(partial["mappa_coerente"])
            self.assertEqual(partial["copertura"],"PARZIALE")
            self.assertLess(partial["serie_presenti"],partial["serie_attese"])
            with self.assertRaises(bridge.BridgeError):bridge.strict_json(bridge.canonical(packet)[:-20])

    def test_kdd252629_drive_only_two_deposits_and_review(self):
        import serve,threading,time
        from http.server import ThreadingHTTPServer
        import http.client
        moment=fixtures.T
        origin=self._prospective_fixture(moment)
        self._persist_bundle(origin)
        a=self._prospective_proposal(origin,moment)
        a["proposta_id"]="SYNTH-A"
        b=self._prospective_proposal(origin,moment+dt.timedelta(seconds=1))
        b["proposta_id"]="SYNTH-B"
        b["sostituisce_sha256"]=None
        b["scenario"]="Secondo contributo sintetico"
        class FakeArchiveDrive:
            def __init__(self):
                self.files={};self.names={};self.returned=None;self.trace=[];self.clock=moment
            def create_or_read_original(self,folder,name,raw):
                self.trace.append(("archive",name))
                key=(folder,name)
                if key in self.names:
                    file_id=self.names[key]
                    if self.files[file_id][0]!=raw:raise ValueError("collisione")
                    return file_id
                file_id="file"+str(len(self.files)+100000)
                metadata={"id":file_id,"name":name,"parents":[folder],"trashed":False,
                    "mimeType":"application/json","size":str(len(raw)),
                    "sha256Checksum":hashlib.sha256(raw).hexdigest(),
                    "createdTime":self.clock.isoformat(),"modifiedTime":self.clock.isoformat()}
                self.files[file_id]=(raw,metadata);self.names[key]=file_id
                return file_id
            def read(self,file_id):
                self.trace.append(("read",file_id));return self.files[file_id]
            def current(self,folder,name):return self.returned
            def replace_current(self,folder,name,raw):
                self.trace.append(("return",name));self.returned=raw
        drive=FakeArchiveDrive()
        opts=dict(archive_folder="archive123",return_folder="return123")
        def deposit(p):
            drive.clock=max(drive.clock,bridge.instant(p["creato_utc"])+dt.timedelta(seconds=2))
            return bridge.deposit_drive_proposal(drive,p,origin,now=drive.clock,**opts)
        da=deposit(a);first=drive.returned
        db=deposit(b);second=drive.returned
        self.assertEqual(len(drive.files),2)
        self.assertEqual([x[0] for x in drive.trace],["archive","read","return","archive","read","return"])
        self.assertTrue(da["archivio"]["nome"].startswith("P "))
        self.assertNotEqual(da["archivio"]["nome"],db["archivio"]["nome"])
        # Duplicate deposit and delayed publication do not overwrite B.
        self.assertEqual(deposit(b)["stato"],"GIA_CORRENTE")
        self.assertEqual(deposit(a)["stato"],"ARCHIVIATA_NON_CORRENTE")
        self.assertEqual(drive.returned,second)
        self.assertEqual(len(drive.files),2)
        # Bad original read-back never changes the operational return.
        c=self._prospective_proposal(origin,moment+dt.timedelta(seconds=3))
        c["proposta_id"]="SYNTH-C"
        actual_read=drive.read
        def damaged(file_id):
            raw,metadata=actual_read(file_id)
            return raw+b" ",metadata
        with mock.patch.object(drive,"read",side_effect=damaged):
            with self.assertRaises(bridge.BridgeError):deposit(c)
        self.assertEqual(drive.returned,second)
        self.assertIsNone(exchange.pending())
        # Both published before the same FolderSync cycle, only B arrives.
        (self.sync/exchange.INCOMING_NAME).write_bytes(second)
        stop=threading.Event()
        receiver=threading.Thread(target=serve.proposal_receiver,args=(stop,),kwargs={"interval":0.01},daemon=True)
        receiver.start()
        self.addCleanup(receiver.join,3);self.addCleanup(stop.set)
        for _ in range(100):
            item=exchange.pending()
            if item is not None:break
            time.sleep(.02)
        self.assertIsNotNone(item)
        self.assertEqual(item[0],b)
        stop.set();receiver.join(3)
        folder=bridge.private_directory(bridge.INBOX)
        self.assertFalse((folder/exchange._PROPOSAL_ARCHIVE).exists())
        self.assertEqual(exchange.proposal_history(),{})
        self.assertEqual(exchange.decision_history(),[])
        self.assertEqual(bridge.load_archive(),{})
        self.assertEqual(exchange.receive_synced(),bridge.digest(b))
        (self.sync/exchange.INCOMING_NAME).write_bytes(first)
        self.assertEqual(exchange.receive_synced(),bridge.digest(a))
        self.assertEqual(exchange.pending()[0],b)
        self.assertEqual((folder/exchange.INCOMING_NAME).read_bytes(),second)
        self.assertFalse((folder/exchange._PROPOSAL_ARCHIVE).exists())
        with mock.patch.object(serve.desk,"DIR",self.original.fixture.root):
            page=serve.decision_home()
            self.assertEqual(page.count("id='kdd-featured-proposal'"),1)
            self.assertEqual(page.count(b["scenario"]),1)
            self.assertIn("DOCUMENTO CORRENTE",page)
            self.assertNotIn(a["proposta_id"],page)
            server=ThreadingHTTPServer(("127.0.0.1",0),serve.Handler)
            thread=threading.Thread(target=server.serve_forever,daemon=True);thread.start()
            try:
                conn=http.client.HTTPConnection("127.0.0.1",server.server_port,timeout=10)
                conn.request("GET","/gpt",headers={"Host":"127.0.0.1:8765"})
                response=conn.getresponse();body=response.read().decode();conn.close()
                self.assertEqual(response.status,200)
                self.assertIn(b["scenario"],body)
                self.assertNotIn("/gpt/conferma",body)
                self.assertNotIn("/gpt/decisione",body)
                self.assertIn("https://drive.google.com/drive/folders/archive123",body)
            finally:server.shutdown();server.server_close();thread.join(3)
        previous=self._prospective_fixture(moment-dt.timedelta(minutes=1))
        self._persist_bundle(previous)
        selected=exchange.render_page("synthetic",selected=previous["packet_sha256"])
        self.assertIn("value='"+previous["packet_sha256"]+"'",selected)
        self.assertIn(b["scenario"],selected)
        # Later market observations from genuine producer, different holdings.
        later=self._prospective_fixture(moment+dt.timedelta(days=1,minutes=1),prices=(2.,2100.),quantities=("1","2"))
        latest=self._prospective_fixture(moment+dt.timedelta(days=1,minutes=2),prices=(3.,2500.))
        def named(bundle):
            raw=bridge.canonical(bundle)+b"\n"
            return index.publication(bundle,raw)[0],raw
        for p,receipt in ((a,da),(b,db)):
            raw,metadata=drive.read(receipt["archivio"]["file_id"])
            self.assertEqual(bridge.strict_json(raw),p)
            result=bridge.review_drive_proposal(raw,metadata,"archive123",origin,
                [named(latest),named(later)],now=moment+dt.timedelta(days=2))
            self.assertEqual(result["preregistrazione"],"DOCUMENTO_DRIVE_CONSERVATO_PRIMA_DELL_OSSERVAZIONE")
            self.assertEqual(result["snapshot_successivo"],later["packet_sha256"])
            self.assertEqual(result["esecuzione"],"NON_ATTESTATA")
            self.assertEqual(set(result["scenari"]),{"principale","alternativa","mantenimento"})
            self.assertNotEqual(result["scenari"]["principale"]["valore_eur"],result["scenari"]["mantenimento"]["valore_eur"])
        raw,meta=drive.read(da["archivio"]["file_id"])
        tampered=dict(meta,modifiedTime=(moment+dt.timedelta(days=1,minutes=3)).isoformat())
        result=bridge.review_drive_proposal(raw,tampered,"archive123",origin,[named(later)],now=moment+dt.timedelta(days=2))
        self.assertEqual(result["preregistrazione"],"ANTERIORITA_NON_ATTESTATA")

    def test_kdd25_consultation_reuses_current_and_defers_local_history(self):
        import serve, threading, http.client
        from http.server import ThreadingHTTPServer
        moment=fixtures.T
        origin=self._prospective_fixture(moment)
        self._persist_bundle(origin)
        a=self._prospective_proposal(origin,moment)
        a["proposta_id"]="CONSULTATION-A"
        b=self._prospective_proposal(origin,moment+dt.timedelta(seconds=1))
        b["proposta_id"]="CONSULTATION-B"
        b["scenario"]="Secondo documento corrente"
        sha_a=exchange.receive(bridge.canonical(a))
        raw_b=self._delivery(b)
        sha_b=exchange.receive(raw_b)
        (self.sync/exchange.INCOMING_NAME).write_bytes(raw_b)
        server=ThreadingHTTPServer(("127.0.0.1",0),serve.Handler)
        thread=threading.Thread(target=server.serve_forever,daemon=True);thread.start()
        self.addCleanup(server.server_close)
        self.addCleanup(thread.join,3)
        self.addCleanup(server.shutdown)
        def get(path):
            conn=http.client.HTTPConnection("127.0.0.1",server.server_port,timeout=10)
            try:
                conn.request("GET",path,headers={"Host":"127.0.0.1:8765"})
                response=conn.getresponse()
                self.assertEqual(response.status,200)
                return response.read().decode()
            finally:conn.close()
        with mock.patch.object(serve.desk,"DIR",self.original.fixture.root):
            expected=bridge.prospective_html(b,origin)
            for _ in range(2):
                with mock.patch.object(exchange,"_find_origins",wraps=exchange._find_origins) as reads, \
                     mock.patch.object(bridge,"validate_proposal",wraps=bridge.validate_proposal) as validations, \
                     mock.patch.object(bridge,"prospective_comparison",wraps=bridge.prospective_comparison) as comparisons, \
                     mock.patch.object(exchange,"proposal_history",wraps=exchange.proposal_history) as history:
                    page=get("/gpt")
                    self.assertIn(sha_b,page)
                    self.assertIn(expected,page)
                    self.assertNotIn(sha_a,page)
                    self.assertIn("/gpt?storico=1",page)
                    self.assertEqual(reads.call_count,1)
                    self.assertEqual(validations.call_count,1)
                    self.assertEqual(comparisons.call_count,1)
                    history.assert_not_called()
            history=get("/gpt?storico=1")
            self.assertIn(sha_a,history)
            self.assertIn(sha_b,history)
            self.assertIn(expected,history)
            # A new request must revalidate the actual persisted origin.
            source=bridge.private_directory(bridge.OUTBOX)/(bridge.digest(origin)+".json")
            original=source.read_bytes()
            try:
                source.write_bytes(b'{"broken":')
                page=get("/gpt")
                self.assertIn("STOP PERSISTENZA PRIVATA",page)
                self.assertNotIn("Secondo documento corrente",page)
            finally:source.write_bytes(original)
            self.assertIn(sha_b,get("/gpt"))
        self.assertEqual(exchange.proposal_history(),{sha_a:a})
        self.assertIsNone(exchange._CONSULTATION.get())

    def test_historical_dynamic_identity_does_not_block_synced_successor(self):
        import kdd_economics as econ
        import kdd_network_defi as network
        moment=fixtures.T
        fixture=self.original.fixture
        base=self.original.bundle["packet"]
        positions=base["patrimonio"]["posizioni"]
        candidates=base["opportunita_esterne_scanner"]
        def row(i,source,candidate=False):
            token=source["token"]
            pair=source["coppia_analisi"] if candidate else token+"/EUR"
            quote=pair.split("/")[1]
            key=token+quote
            catalog={key:{"pair_key":key,"pair":pair,"base":token,"quote":quote}}
            discovered=None
            if token not in econ.PROJECTS:
                coin={"id":"synthetic-"+token.lower(),"name":"Synthetic "+token,"symbol":token}
                discovered=econ.resolve_public(token,pair,{"coins":[coin]},
                    {coin["id"]:{"name":coin["name"],"tickers":[{
                        "market":{"identifier":"kraken"},"base":token,"target":quote,
                        "is_stale":False,"is_anomaly":False}]}},moment)
            identity=econ.identify(token,pair,key,catalog=catalog,discovered=discovered)
            self.assertEqual(identity["stato"],"IDENTITA_VERIFICATA_DA_CATALOGO")
            out={"indice":i,"token":token,"identita":identity,
                 "fondamentali":econ.fundamentals(identity,None,moment,moment),
                 "evento":econ.release_event(identity,None,moment,moment)}
            if candidate:out["coppia_analisi"]=pair
            return out
        economic={"schema":econ.VERSION,"acquisito_utc":moment.isoformat(),
                  "posizioni":[row(i,r) for i,r in enumerate(positions)],
                  "candidati":[row(i,r,True) for i,r in enumerate(candidates)],
                  "fonti_economiche":econ.sources_matrix(),
                  "regime":{"stato":"INDETERMINATO","qualita":"INSUFFICIENTE"},
                  "macro":econ.macro([],moment)}
        def offline(url,payload=None):raise OSError("synthetic unavailable")
        fixture.dossier["evidenze_economiche"]=economic
        fixture.dossier["evidenze_rete_defi"]=network.collect(
            moment,positions,candidates,fetch=offline,economics=economic,defi_extended=True, capital_clock=lambda: moment)
        fixture.dump()
        bundle=bridge.prepare(fixture.root,now=moment,_fixture=True)
        self._persist_bundle(bundle)
        old=copy.deepcopy(self.original.plan)
        old["snapshot_id"]=bundle["packet_sha256"]
        first=bridge.canonical(old)
        sha=exchange.receive(first)
        self.assertEqual(sha,bridge.digest(old))
        later=moment+dt.timedelta(days=7,seconds=1)
        context=bridge.read_context(bundle,now=later)
        self.assertEqual(context["evidenze_economiche_alla_lettura"]["posizioni"][2]["identita"]["stato"],
                         "NON_VERIFICATO")
        new=copy.deepcopy(old)
        new.update(proposta_id="SYNTH-SUCCESSOR",creato_utc=later.isoformat(),sostituisce_sha256=None)
        (self.sync/exchange.INCOMING_NAME).write_bytes(self._delivery(new))
        exchange.receive_synced()
        self.assertEqual(exchange.pending()[0],new)
        self.assertEqual(exchange.proposal_history()[sha],old)
        self.assertIn(sha,exchange.render_page("TOKEN"))
        exchange.receive_synced()
        self.assertEqual(exchange.proposal_history()[sha],old)
        self.assertEqual(exchange.decision_history(),[])
        self.assertEqual(bridge.load_archive(),{})
        bad=copy.deepcopy(bundle)
        bad["packet"]["evidenze_multifonte"]["rete_defi"]["sorgente"]["asset_reti"]["posizioni"][2]["progetto_id"]="wrong-project"
        bad["packet_sha256"]=bridge.digest(bad["packet"])
        with self.assertRaises(bridge.BridgeError):
            bridge.read_context(bad,now=later)

    def test_kdd29_frozen_comparison_archived_decision_and_later_changed_wallet(self):
        moment=fixtures.T
        origin=self._prospective_fixture(moment)
        proposal=self._prospective_proposal(origin,moment)
        self._persist_bundle(origin)
        contract=bridge.read_context(origin,now=moment)["contratto_proposta"]
        self.assertEqual(contract["schema_raccomandato"],bridge.SCHEMA_PROSPECTIVE)
        self.assertEqual(set(contract["campi"]),set(proposal))
        self.assertEqual(set(contract["campi_posizione"]),set(proposal["posizioni"][0]))
        view=bridge.prospective_comparison(proposal,origin)
        self.assertEqual(view["capitale_iniziale_eur"],"2004.2")
        self.assertEqual(view["scenari"]["principale"]["cash_eur_ipotetico"],"1.9")
        self.assertEqual(view["scenari"]["principale"]["valore_iniziale_post_costi_eur"],"2004.1")
        self.assertEqual(view["scenari"]["mantenimento"]["quantita"]["ADA"],"4.2")
        version=exchange.receive(bridge.canonical(proposal))
        self.assertIn("Confronto prospettico",exchange.render_page("TOKEN"))
        self.assertEqual(bridge.load_archive(),{})
        no_review=exchange.review_archived_proposal(version)
        self.assertEqual(no_review["stato"],"NESSUNA_FOTOGRAFIA_DOPO_ORIZZONTE")
        later=self._prospective_fixture(moment+dt.timedelta(days=1),prices=(2.,1900.),quantities=("0.5","3"))
        self._persist_bundle(later)
        before=exchange.review_archived_proposal(version,later["packet_sha256"])
        self.assertEqual(before["preregistrazione"],"NON_ATTESTATA")
        self.assertEqual(before["scenari"]["mantenimento"]["valore_eur"],"1908.4")
        self.assertEqual(before["scenari"]["principale"]["valore_eur"],"1906.3")
        self.assertEqual(before["scenari"]["principale"]["differenza_vs_mantenimento_eur"],"-2.1")
        self.assertEqual(before["esecuzione"],"NON_ATTESTATA")
        # A real, explicitly dated synthetic human event, not an execution.
        real_now=bridge.checked_now
        with mock.patch.object(bridge,"checked_now",side_effect=lambda n:real_now(n if n is not None else moment+dt.timedelta(minutes=1))):
            self.assertEqual(exchange.record_decision(bridge.canonical({"sha256":version,"stato":"RIFIUTATA","nota":"Prova sintetica"})),"INSERITO")
        # Replace A, then recover the exact frozen A from the existing history.
        next_prop=self._prospective_proposal(later,moment+dt.timedelta(days=1))
        next_prop.update(proposta_id="PROSP-2",confronto_prospettico={"stato":"NON_CALCOLABILE","motivo":"Copertura di prova incompleta"})
        self.assertNotEqual(exchange.receive(self._delivery(next_prop)),version)
        self.assertEqual(exchange.proposal_history()[version],proposal)
        result=exchange.review_archived_proposal(version,later["packet_sha256"])
        self.assertEqual(result["preregistrazione"],"DECISIONE_ARCHIVIATA_PRIMA_DELLA_FOTOGRAFIA")
        self.assertEqual(result["decisione_precedente"]["stato"],"RIFIUTATA")
        self.assertEqual(result["scenari"],before["scenari"])
        self.assertEqual(len(exchange.decision_history()),1)
        self.assertEqual(bridge.load_archive(),{})
        missing=self._prospective_fixture(moment+dt.timedelta(days=2),missing=("ADA",))
        self._persist_bundle(missing)
        incomplete=exchange.review_archived_proposal(version,missing["packet_sha256"])
        self.assertEqual(incomplete["stato"],"COPERTURA_INCOMPLETA")
        self.assertEqual(incomplete["asset_non_comparabili"],["ADA"])
        self.assertIsNone(incomplete["scenari"]["principale"]["valore_eur"])
        self.assertIsNone(incomplete["scenari"]["principale"]["differenza_vs_mantenimento_eur"])
        auto=exchange.review_archived_proposal(version)
        self.assertEqual(auto["snapshot_successivo"],later["packet_sha256"])
        self.assertEqual(auto["selezione_fotografia"],"PRIMA_FOTOGRAFIA_ARCHIVIATA_DOPO_ORIZZONTE")
        self.assertEqual(auto["scenari"],result["scenari"])
        page=exchange.review_html(version)
        self.assertIn("1906.3",page)
        self.assertIn("RIFIUTATA",page)
        self.assertIn("solo prova",page)

    def test_kdd29_bad_sizing_horizon_and_incomplete_origin_rejected(self):
        origin=self._prospective_fixture(fixtures.T)
        proposal=self._prospective_proposal(origin,fixtures.T)
        for key,value in (("cash_eur_iniziale","1"),("orizzonte_utc",fixtures.T.isoformat()),
                          ("principale",{"variazioni_quantita":{"ADA":"-5"},"costo_eur_ipotetico":"0"}),
                          ("principale",{"variazioni_quantita":{"ADA":"2"},"costo_eur_ipotetico":"0"}),
                          ("principale",{"variazioni_quantita":{"ADA":"-2","ETH":"1"},"costo_eur_ipotetico":"0"}),
                          ("alternativa",{"variazioni_quantita":{"SOL":"1"},"costo_eur_ipotetico":"0"})):
            with self.subTest(key=key,value=value):
                bad=copy.deepcopy(proposal);bad["confronto_prospettico"][key]=value
                with self.assertRaises(bridge.BridgeError):bridge.validate_proposal(bad,origin,now=fixtures.T)
        bad=copy.deepcopy(proposal)
        bad["confronto_prospettico"]["alternativa"]=copy.deepcopy(bad["confronto_prospettico"]["principale"])
        with self.assertRaisesRegex(bridge.BridgeError,"Alternativa identica"):bridge.validate_proposal(bad,origin,now=fixtures.T)
        partial=self.original.bundle
        partial_plan=copy.deepcopy(self.original.plan);partial_plan.update(schema=bridge.SCHEMA_PROSPECTIVE,
            confronto_prospettico=copy.deepcopy(proposal["confronto_prospettico"]))
        with self.assertRaisesRegex(bridge.BridgeError,"integralmente"):bridge.validate_proposal(partial_plan,partial,now=fixtures.T)
        partial_plan["confronto_prospettico"]={"stato":"NON_CALCOLABILE","motivo":"Prezzo SXT assente"}
        bridge.validate_proposal(partial_plan,partial,now=fixtures.T)
        self.assertIn("Prezzo SXT assente",bridge.prospective_html(partial_plan,partial))
        # Neither an old V001 nor a declared data gap receives fabricated metrics.
        self.assertEqual(bridge.prospective_comparison(self.original.plan,partial)["stato"],"NON_PREDEFINITO_SCHEMA_STORICO")


    def test_kdd91_external_usdc_funding_and_real_sqlite_review(self):
        """Real refresh, native book producer, packet, proposal archive and
        monitor worker; only synthetic upstream responses and an isolated root.
        The later wallet/shortlist do not include the original opportunities.
        """
        import contextlib
        from decimal import Decimal
        import decision_desk as desk
        import dossier_trade as dossier
        import mercati_spot
        import binance_reference
        import verifica_piani
        import studio_delta
        from scripts import kdd27_runtime as runtime
        origin_time=fixtures.T-dt.timedelta(days=400)
        horizon=origin_time+dt.timedelta(days=366)
        f=self.original.fixture
        pairs={key:{"wsname":name,"altname":key,"status":"online"}
               for key,name in {"ADAUSDC":"ADA/USDC","ETHEUR":"ETH/EUR",
                                "SOLUSDC":"SOL/USDC","BTCUSDC":"BTC/USDC",
                                "USDCZEUR":"USDC/EUR","AVAXEUR":"AVAX/EUR"}.items()}
        monitor_root=f.root/"monitor"
        def refresh_at(moment, *, later=False, missing_x=False, after=False, euros="0", usdc="200"):
            iso=moment.isoformat(timespec="seconds")
            # A=100, B=50, 200 USDC initially; later, entirely different Z.
            roster=[("AVAX","1")] if later else [("ADA","100"),("ETH","50")]
            f.portfolio["posizioni"]=[{"token":t,"quantita":q,"disponibile_spot":q,
                                      "costo_medio_eur":None} for t,q in roster]
            f.portfolio["data_ora_saldo_privato_utc"]=iso
            f.portfolio["fonte_quantita"]="Kraken BalanceEx API privata SOLA LETTURA, "+iso
            f.portfolio["liquidita_spot_api"]={t:{"saldo":"0","disponibile":"0"} for t in ("EUR","USD","USDC","EURC")}
            if not later:
                f.portfolio["liquidita_spot_api"]["USDC"]={"saldo":usdc,"disponibile":usdc}
                f.portfolio["liquidita_spot_api"]["EUR"]={"saldo":euros,"disponibile":euros}
            f.dossier={"kraken_istantanea_utc":iso}
            f.dump()
            prices={"ADAUSDC":15 if later else 10,"ETHEUR":18 if later else 20,
                    "SOLUSDC":7.5 if later else 4,"BTCUSDC":100,
                    "USDCZEUR":0.8 if later else 0.9,"AVAXEUR":12}
            if after:prices["SOLUSDC"]=100
            if missing_x:prices.pop("SOLUSDC")
            # Ensure origin scanner admits X, and later shortlist does not.
            def tick(k,v):
                vol=1000000 if (k==("AVAXEUR" if later else "SOLUSDC")) else 1
                return {"a":[str(v)],"b":[str(v)],"c":[str(v)],"o":str(v),
                        "v":["1",str(vol)],"p":[str(v),str(v)],"h":[str(v),str(v)],
                        "l":[str(v),str(v)]}
            def fetch(endpoint,**kw):
                if endpoint=="AssetPairs":return pairs
                if endpoint=="Ticker":return {k:tick(k,v) for k,v in prices.items()}
                key=kw["pair"]
                if endpoint=="Depth":
                    v=prices[key];return {key:{"bids":[[str(v),"10000",1]],"asks":[[str(v),"10000",1]]}}
                if endpoint=="OHLC":
                    seconds=kw["interval"]*60;last=int(moment.timestamp())//seconds*seconds
                    v=prices[key];bars=[]
                    for i in range(81):
                        c=v*(0.95+0.0005*i)
                        bars.append([last-(80-i)*seconds,c,c*1.001,c*.999,c,c,10+i%3,1])
                    return {key:bars,"last":last}
                raise AssertionError("Unexpected external request "+endpoint)
            with contextlib.ExitStack() as stack:
                for obj,key,value in (
                    (desk,"DIR",f.root),(desk,"NOW",mock.Mock(return_value=moment)),
                    (desk,"kraken",mock.Mock(side_effect=fetch)),
                    (desk,"aggiorna_saldo_sola_lettura",mock.Mock(return_value={"stato":"RIUSCITO","controllato_utc":iso})),
                    (desk,"fetch_feed",mock.Mock(return_value=([],None))),
                    (desk.piano_gpt,"load",mock.Mock(return_value=None)),
                    (verifica_piani,"safe_check",mock.Mock(return_value={"stato":"NESSUN_PIANO"})),
                    (studio_delta,"safe_verify",mock.Mock(return_value={"stato":"NESSUN_ESPERIMENTO"})),
                    (binance_reference,"collect",mock.Mock(return_value={"status":"NON_DISPONIBILE","tokens":[]})),
                    (desk.time,"sleep",mock.Mock()),
                ):
                    stack.enter_context(mock.patch.object(obj,key,value))
                if later:
                    db=runtime.Store(monitor_root)
                    # Real worker persists the real public producer's result.
                    archived=db.run_manual_monitor(runtime.real_monitor_worker,moment)
                    self.assertEqual(archived["status"],"MANUALE")
                    self.assertFalse(db.latest()["payload"]["dossier_prodotto"])
                    return archived
                source=desk.refresh(prepare_dossier=False)
                self.assertIn("SOL",[r["token"] for r in source["schede_v02"]])
                funding=dossier.liquidabilita_usdc_book(dict(source,_verified_asset_pairs=pairs),
                            f.portfolio,saldo_recente=True,kraken_client=fetch)
                desk.save("dossier_multifonte.json",{"kraken_istantanea_utc":iso,
                      "fotografia_portafoglio_sha256":desk.fotografia_portafoglio_sha256(f.portfolio),
                      "profondita_book_pubblica":funding})
                return bridge.prepare(f.root,now=moment,_fixture=True)
        origin=refresh_at(origin_time)
        self._persist_bundle(origin)
        original=self.original.bundle
        self.original.bundle=origin
        proposal=self.original.proposal()
        self.original.bundle=original
        proposal.update(schema=bridge.SCHEMA_PROSPECTIVE,proposta_id="KDD91-EXTERNAL",
                        creato_utc=origin_time.isoformat(),scenario="USDC diretti",
                        scenario_alternativo="Finanziamento con vendita ADA",
                        confronto_prospettico={"stato":"SIMULAZIONE_USDC","orizzonte_utc":horizon.isoformat(),
                            "scenari":{"principale":{"operazioni":[{"token":"SOL","lato":"buy","input":"100","fee_rates":["0.01"]}]},
                                       "alternativa":{"operazioni":[{"token":"ADA","lato":"sell","input":"10","fee_rates":["0.01"]},
                                                                   {"token":"SOL","lato":"buy","input":"100","fee_rates":["0.01"]}]}}})
        bridge.validate_proposal(proposal,origin,now=origin_time)
        comp=bridge.prospective_comparison(proposal,origin)
        self.assertEqual(comp["capitale_iniziale_eur"],"2080")
        self.assertEqual(comp["scenari"]["principale"]["quantita"]["SOL"],"24.75")
        self.assertEqual(comp["scenari"]["principale"]["liquidita_per_valuta"]["USDC"],"100")
        self.assertEqual(comp["scenari"]["alternativa"]["liquidita_per_valuta"]["USDC"],"199")
        self.assertEqual(comp["scenari"]["principale"]["costo_eur_ipotetico"],"0.9")
        self.assertEqual(comp["scenari"]["alternativa"]["costo_eur_ipotetico"],"1.8")
        self.assertEqual(comp["scenari"]["principale"]["valore_iniziale_post_costi_eur"],"2079.1")
        self.assertEqual(comp["scenari"]["alternativa"]["valore_iniziale_post_costi_eur"],"2078.2")
        version=exchange.receive(bridge.canonical(proposal))
        real_now=bridge.checked_now
        with mock.patch.object(bridge,"checked_now",side_effect=lambda n:real_now(n if n is not None else origin_time+dt.timedelta(minutes=1))):
            self.assertEqual(exchange.record_decision(bridge.canonical({"sha256":version,"stato":"RIFIUTATA","nota":"Prova sintetica"})),"INSERITO")
        # Supersede the rejected version while retaining its exact original.
        newer=copy.deepcopy(proposal);newer.update(proposta_id="KDD91-SUCCESSIVA",
            creato_utc=(origin_time+dt.timedelta(minutes=2)).isoformat(),
            confronto_prospettico={"stato":"NON_CALCOLABILE","motivo":"Nuova valutazione qualitativa"})
        self.assertNotEqual(exchange.receive(self._delivery(newer)),version)
        self.assertEqual(exchange.proposal_history()[version],proposal)
        with mock.patch.object(runtime,"private_root",return_value=monitor_root):
            self.assertEqual(exchange.review_archived_proposal(version,now=horizon)["stato"],"NESSUNA_FOTOGRAFIA_DOPO_ORIZZONTE")
            refresh_at(horizon,later=True)
            refresh_at(horizon+dt.timedelta(days=1),later=True,after=True)
            result=exchange.review_archived_proposal(version,now=horizon+dt.timedelta(days=2))
        self.assertEqual(result["stato"],"OSSERVAZIONE_DOPO_ORIZZONTE")
        self.assertEqual(result["fonte_osservazione"]["famiglia"],runtime.MONITOR_JOB)
        self.assertEqual(result["ritardo_orizzonte_secondi"],0)
        self.assertEqual(result["decisione_precedente"]["stato"],"RIFIUTATA")
        self.assertEqual(result["preregistrazione"],"DECISIONE_ARCHIVIATA_PRIMA_DELLA_FOTOGRAFIA")
        values={k:v["valore_eur"] for k,v in result["scenari"].items()}
        self.assertEqual(values,{"mantenimento":"2260","principale":"2328.5","alternativa":"2287.7"})
        self.assertEqual(result["esecuzione"],"NON_ATTESTATA")
        # The alternative with no X must still be calculable when X is absent,
        # but no opportunity counterfactual may fabricate its mark.
        observation=runtime.review_observations(horizon,horizon+dt.timedelta(days=2),root=monitor_root)[0]
        bad=copy.deepcopy(observation["quotazioni"])
        bad["righe"]=[r for r in bad["righe"] if r["token"]!="SOL"]
        incomplete=bridge.review_economic_observation(proposal,comp,bad,
            observed_utc=observation["osservato_utc"],observation_id=observation["observation_id"],
            now=horizon+dt.timedelta(days=2))
        self.assertEqual(incomplete["stato"],"COPERTURA_INCOMPLETA")
        self.assertEqual(incomplete["scenari"]["mantenimento"]["valore_eur"],"2260")
        self.assertIsNone(incomplete["scenari"]["principale"]["valore_eur"])
        for bad_amount in ("201","10000000"):
            bad_proposal=copy.deepcopy(proposal)
            bad_proposal["confronto_prospettico"]["scenari"]["principale"]["operazioni"][0]["input"]=bad_amount
            with self.assertRaises(bridge.BridgeError):
                bridge.validate_proposal(bad_proposal,origin,now=origin_time)


        # Real conversion from a separately observed EUR balance (inverse
        # native USDC/EUR book), rather than treating EUR and USDC as equal.
        converted=refresh_at(origin_time+dt.timedelta(days=1),euros="90",usdc="0")
        test_proposal=copy.deepcopy(proposal)
        test_proposal.update(snapshot_id=converted["packet_sha256"],
            snapshot_utc=converted["packet"]["rilevazione_kdd_utc"],
            creato_utc=converted["packet"]["generato_utc"])
        test_proposal["confronto_prospettico"]["scenari"]={
            "principale":{"operazioni":[{"token":"EUR","lato":"sell","input":"90","fee_rates":["0"]},
                                        {"token":"SOL","lato":"buy","input":"100","fee_rates":["0.01"]}]},
            "alternativa":{"operazioni":[]},
            "altra":{"operazioni":[{"token":"ADA","lato":"sell","input":"10","fee_rates":["0.01"]},
                                   {"token":"SOL","lato":"buy","input":"99","fee_rates":["0.01"]}]}}
        # Fixture price is 0.9 EUR per USDC, so conversion yields exactly 100.
        bridge.validate_proposal(test_proposal,converted,now=origin_time+dt.timedelta(days=1))
        c=bridge.prospective_comparison(test_proposal,converted)
        self.assertEqual(c["capitale_iniziale_eur"],"1990")
        self.assertEqual(c["scenari"]["principale"]["quantita"]["SOL"],"24.75")
        self.assertEqual(c["scenari"]["principale"]["liquidita_per_valuta"]["EUR"],"0")
        self.assertEqual(c["scenari"]["principale"]["liquidita_per_valuta"]["USDC"],"0")
        self.assertEqual(c["scenari"]["mantenimento"]["liquidita_per_valuta"]["EUR"],"90")
        self.assertEqual(c["scenari"]["altra"]["liquidita_per_valuta"]["EUR"],"90")
        self.assertEqual(c["scenari"]["altra"]["liquidita_per_valuta"]["USDC"],"0")

        # Mutations remain rejected by the ordinary bridge, even when the
        # attacker recomputes the local packet digest.
        def variant(change):
            b=copy.deepcopy(origin);change(b["packet"])
            b["packet_sha256"]=bridge.digest(b["packet"])
            p=copy.deepcopy(proposal);p["snapshot_id"]=b["packet_sha256"]
            return p,b
        def stale_book(pkt):
            candidate=next(r for r in pkt["opportunita_esterne_scanner"] if r["token"]=="SOL")
            sample=candidate["book_usdc_candidato"]
            stale=(origin_time-dt.timedelta(minutes=6)).isoformat()
            sample["osservato_utc"]=stale;sample["orari_book_utc"]=[stale]
        def mismatched_book(pkt):
            candidate=next(r for r in pkt["opportunita_esterne_scanner"] if r["token"]=="SOL")
            candidate["book_usdc_candidato"]["percorso"]["pair_keys"]=["ADAUSDC"]
        def no_fx(pkt):
            del pkt["quotazioni_riesame"]["fx"]["USDC"]
        def duplicate_identity(pkt):
            r=next(r for r in pkt["quotazioni_riesame"]["righe"] if r["token"]=="SOL")
            pkt["quotazioni_riesame"]["righe"].append(dict(r,pair_key="OTHERKEY"))
        def unavailable_cash(pkt):
            pkt["patrimonio"]["liquidita_spot"]["USDC"]["disponibile"]="99"
        def missing_book(pkt):
            candidate=next(r for r in pkt["opportunita_esterne_scanner"] if r["token"]=="SOL")
            candidate.pop("book_usdc_candidato")
        for mutation in (stale_book,mismatched_book,no_fx,duplicate_identity,unavailable_cash,missing_book):
            with self.subTest(mutation=mutation.__name__):
                p,b=variant(mutation)
                with self.assertRaises(bridge.BridgeError):
                    bridge.validate_proposal(p,b,now=origin_time)
        # A first observation lacking X must never be replaced by a later,
        # more convenient observation that covers it.
        monitor_root=f.root/"monitor_incomplete"
        refresh_at(horizon,later=True,missing_x=True)
        refresh_at(horizon+dt.timedelta(days=1),later=True,after=True)
        with mock.patch.object(runtime,"private_root",return_value=monitor_root):
            r=exchange.review_archived_proposal(version,now=horizon+dt.timedelta(days=2))
            self.assertEqual(r["stato"],"COPERTURA_INCOMPLETA")
            self.assertEqual(r["ritardo_orizzonte_secondi"],0)
            self.assertEqual(r["scenari"]["mantenimento"]["valore_eur"],"2260")
            self.assertIsNone(r["scenari"]["principale"]["valore_eur"])
            # Review in the original UI exposes the source rather than a new
            # price or an execution claim.
            with mock.patch.object(bridge,"checked_now",side_effect=lambda n:real_now(n if n is not None else horizon+dt.timedelta(days=2))):
                page=exchange.review_html(version)
            self.assertIn("Fonte osservazione",page)
            self.assertIn("RIFIUTATA",page)
            self.assertIn("non calcolabile",page)

        # Actual archived worker observations serialized in the existing
        # KDD_HISTORY_V1 format. Ordinary chat must retain the first one.
        db=runtime.Store(monitor_root)
        with db.connection() as c:
            records=c.execute("SELECT observation_id,run_id,family,observed_at,received_at,sha256,payload_z,state "
                "FROM observations WHERE family=? ORDER BY observed_at DESC",(runtime.MONITOR_JOB,)).fetchall()
        self.assertEqual(len(records),2)
        exports=[]
        for ident,run,family,observed,received,sha,compressed,state in records:
            body=runtime.encode(dict(schema="KDD_HISTORY_V1",observation_id=ident,run_id=run,
                family=family,observed_at=observed,received_at=received,payload_sha256=sha,
                payload=json.loads(runtime.zlib.decompress(compressed)),state=state))
            name="kdd_history_v001_"+ident+"_"+hashlib.sha256(body).hexdigest()+".json"
            exports.append((name,body))
        raw=bridge.canonical(proposal)+b"\n"
        stamp=(origin_time+dt.timedelta(minutes=1)).isoformat()
        meta=dict(id="file-history-review",parents=["archive123"],trashed=False,
            name=bridge.proposal_archive_name(proposal),mimeType="application/json",
            size=str(len(raw)),sha256Checksum=hashlib.sha256(raw).hexdigest(),
            createdTime=stamp,modifiedTime=stamp)
        review=bridge.review_drive_proposal(raw,meta,"archive123",origin,exports,
                  now=max(bridge.checked_now(None),horizon+dt.timedelta(days=2)))
        self.assertEqual(review["stato"],"COPERTURA_INCOMPLETA")
        self.assertEqual(review["ritardo_orizzonte_secondi"],0)
        self.assertEqual(review["snapshot_successivo"],records[-1][0])
        self.assertEqual(review["scenari"],r["scenari"])
        self.assertEqual(review["copertura_ricerca"]["pertinenti_dopo_orizzonte"],2)


    def test_kdd25_current_proposal_first_and_one_archive_mobile(self):
        import serve
        moment=dt.datetime.now(dt.timezone.utc).replace(microsecond=0)
        origin=self._prospective_fixture(moment)
        proposal=self._prospective_proposal(origin,moment)
        self._persist_bundle(origin)
        version=exchange.receive(bridge.canonical(proposal))
        source="<html><body><header><h1>KDD</h1></header><h2>1 · Decisioni e posizioni</h2><p>ORIGINALE</p><h2>2 · Candidati da valutare</h2><h2>3 · Macroeconomia e geopolitica</h2></body></html>"
        with mock.patch.object(serve.desk,"DIR",self.original.fixture.root):
            page=serve.with_controls(source)
            self.assertEqual(page.count("id='kdd-featured-proposal'"),1)
            self.assertEqual(page.count("id='kdd-gpt-patrimonio'"),1)
            self.assertEqual(page.count("Scenario quantitativo sintetico"),1)
            self.assertLess(page.index("id='kdd-featured-proposal'"),page.index("id='kdd-mobile-overview'"))
            self.assertIn("DOCUMENTO CORRENTE",page)
            self.assertIn("Confronto prospettico · solo prova",page)
            self.assertIn("ORIGINALE",page)
            import http.client,threading
            from http.server import ThreadingHTTPServer
            server=ThreadingHTTPServer(("127.0.0.1",0),serve.Handler)
            thread=threading.Thread(target=server.serve_forever,daemon=True);thread.start()
            try:
                conn=http.client.HTTPConnection("127.0.0.1",server.server_port,timeout=5)
                conn.request("GET","/gpt/riesame?versione="+version,headers={"Host":"127.0.0.1:8765"})
                response=conn.getresponse();body=response.read().decode();conn.close()
                self.assertEqual(response.status,200)
                self.assertIn("NESSUNA_FOTOGRAFIA_DOPO_ORIZZONTE",body)
            finally:
                server.shutdown();server.server_close();thread.join(timeout=3)
            report=self.original.fixture.report
            report["saldo_stato"]["acquisizione_saldo_utc"]=(moment-dt.timedelta(hours=2)).isoformat()
            self.original.fixture.dump()
            stale=serve.with_controls(source)
            self.assertIn("id='kdd-featured-proposal'",stale)
            self.assertNotIn("ipotesi GPT ALLEGGERIRE",stale)
            self.assertIn("Proposta prospettica non attuale",stale)
            report["saldo_stato"]["acquisizione_saldo_utc"]=moment.isoformat(timespec="seconds")
            self.original.fixture.dump()
            # A recorded refusal changes deliberation, not origin/price.
            exchange.record_decision(bridge.canonical({"sha256":version,"stato":"RINVIATA","nota":"Prova sintetica"}))
            page=serve.with_controls(source)
            self.assertIn("id='kdd-featured-proposal'",page)
            self.assertEqual(page.count("id='kdd-gpt-patrimonio'"),1)
            self.assertIn("Proposta GPT · DOCUMENTO CORRENTE",page)
            self.assertIn("Prova sintetica",page)
            self.assertIn("ORIGINALE",page)

    def test_gpt_drive_roundtrip_with_persisted_original_and_manual_consent(self):
        with mock.patch.object(bridge,"prepare",return_value=self.original.bundle):
            exported=exchange.prepare_export()
        self.assertRegex(exported, index.DOSSIER)
        out=(self.sync/exported)
        self.assertTrue(out.is_file())
        self.assertEqual(out.read_bytes(),bridge.canonical(self.original.bundle)+b"\n")
        stamp, digest = index.DOSSIER.fullmatch(exported).groups()
        _, index_name = index.names(stamp, digest)
        index_body = json.loads((self.sync / index_name).read_bytes())
        index.check_index(index_body, stamp, digest)
        self.assertEqual(index_body["snapshot_id"], self.original.bundle["packet_sha256"])
        self.assertEqual(index_body["sha256_byte"], hashlib.sha256(out.read_bytes()).hexdigest())
        self.assertEqual(bridge.verify_local_origin(self.original.bundle),
                         bridge.digest(self.original.bundle))
        self.assertIn("Nessuna proposta",exchange.render_page("TOKEN"))
        data=bridge.canonical(self.original.plan)+b"\n"
        sha=exchange.receive(data)
        self.assertEqual(sha,bridge.digest(self.original.plan))
        self.assertIn("DOCUMENTO CORRENTE",exchange.render_page("TOKEN"))
        self.assertEqual(bridge.load_archive(),{})
        with self.assertRaisesRegex(bridge.BridgeError,"Versione diversa"):
            exchange.confirm("0"*64)
        self.assertEqual(bridge.load_archive(),{})
        self.assertEqual(exchange.confirm(sha)["stato"],"INSERITO")
        self.assertIn("ADA",bridge.approved_html())
        self.assertEqual(exchange.confirm(sha)["stato"],"GIA_PRESENTE")

    def test_incoming_is_not_self_attesting_and_rejects_mutation(self):
        with self.assertRaises(bridge.BridgeError):
            exchange.receive(bridge.canonical(self.original.plan))
        self.original.persist_origin()
        mutated=copy.deepcopy(self.original.plan)
        mutated["posizioni"][0]["token"]="MISMATCH"
        with self.assertRaises(bridge.BridgeError):
            exchange.receive(bridge.canonical(mutated))
        self.assertIsNone(exchange.pending())
        self.assertEqual(bridge.load_archive(),{})

    def test_html_escapes_proposal_and_does_not_approve_on_upload(self):
        self.original.persist_origin()
        changed=copy.deepcopy(self.original.plan)
        changed["scenario"]="<script>unsafe()</script>"
        sha=exchange.receive(bridge.canonical(changed))
        page=exchange.render_page("TOKEN")
        self.assertNotIn("<script>unsafe()",page)
        self.assertIn(html.escape(changed["scenario"],quote=True),page)
        self.assertIn(sha,page)
        self.assertEqual(bridge.load_archive(),{})

    def test_auto_export_rejects_stale_without_writing_shared_folder(self):
        with mock.patch.object(exchange, '_prepare_private_origin',
                               return_value=({'schema': 'fixture'}, None)), \
             mock.patch.object(bridge, 'read_context', return_value={
                 'mercato': {'stato': 'DA_AGGIORNARE'},
                 'saldo': {'stato': 'RECENTE'}}), \
             mock.patch.object(exchange, '_export_bundle') as write:
            with self.assertRaisesRegex(bridge.BridgeError, 'non recenti'):
                exchange.prepare_export(require_recent=True)
            write.assert_not_called()

    def test_export_failure_does_not_claim_drive_delivery(self):
        missing=self.original.home/"folder-not-configured"
        with mock.patch.object(exchange,"EXCHANGE_ROOT",missing):
            with mock.patch.object(bridge,"prepare",return_value=self.original.bundle):
                with self.assertRaisesRegex(bridge.BridgeError,"non disponibile"):
                    exchange.prepare_export()
        # Original persisted, but no shared Drive delivery was claimed.
        self.assertEqual(bridge.verify_local_origin(self.original.bundle),
                         bridge.digest(self.original.bundle))

    def test_interrupted_export_retries_original_and_leaves_history_untouched(self):
        bundle = self.original.bundle
        raw = bridge.canonical(bundle) + b"\n"
        dossier, manifest, body = index.publication(bundle, raw)
        legacy = self.sync / f"kdd_handoff_{bridge.digest(bundle)}.json"
        legacy.write_bytes(raw)
        original_legacy = legacy.stat()
        publish = exchange._publish_export_file

        def interrupt(folder, name, data):
            if name == manifest:
                raise KeyboardInterrupt
            publish(folder, name, data)

        with (mock.patch.object(bridge, "prepare", return_value=bundle),
              mock.patch.object(exchange, "_publish_export_file", side_effect=interrupt)):
            with self.assertRaises(KeyboardInterrupt):
                exchange.prepare_export()
        self.assertFalse((self.sync / manifest).exists())
        self.assertEqual((self.sync / dossier).read_bytes(), raw)
        first_dossier = (self.sync / dossier).stat()
        self.assertIn("incompleta", exchange.latest_export())
        with mock.patch.object(bridge, "prepare") as prepare:
            self.assertEqual(exchange.prepare_export(), dossier)
            prepare.assert_not_called()
        self.assertEqual((self.sync / manifest).read_bytes(), bridge.canonical(body)+b"\n")
        self.assertEqual(set(p.name for p in self.sync.iterdir()), {legacy.name, dossier, manifest})
        self.assertEqual((self.sync / dossier).stat().st_ino, first_dossier.st_ino)
        self.assertEqual((self.sync / dossier).stat().st_mtime_ns, first_dossier.st_mtime_ns)
        self.assertEqual(legacy.stat().st_mtime_ns, original_legacy.st_mtime_ns)
        self.assertEqual(legacy.read_bytes(), raw)
        self.assertEqual(bridge.verify_local_origin(bundle), bridge.digest(bundle))
        self.assertFalse((bridge.PRIVATE_ROOT / "drive-export" / exchange._PENDING_EXPORT).exists())

    def test_export_retry_preserves_and_rejects_conflicting_existing_index(self):
        bundle = self.original.bundle
        raw = bridge.canonical(bundle)+b"\n"
        dossier, manifest, _ = index.publication(bundle, raw)
        collision = self.sync / manifest
        collision.write_bytes(b"existing-different-index")
        with mock.patch.object(bridge, "prepare", return_value=bundle):
            with self.assertRaisesRegex(bridge.BridgeError, "presente ma differente"):
                exchange.prepare_export()
        with mock.patch.object(bridge, "prepare") as prepare:
            with self.assertRaisesRegex(bridge.BridgeError, "presente ma differente"):
                exchange.prepare_export()
            prepare.assert_not_called()
        self.assertEqual(collision.read_bytes(), b"existing-different-index")
        self.assertEqual((self.sync / dossier).read_bytes(), raw)
        self.assertEqual(bridge.verify_local_origin(bundle), bridge.digest(bundle))

    def test_bad_json_cannot_replace_valid_pending(self):
        self.original.persist_origin()
        sha=exchange.receive(bridge.canonical(self.original.plan))
        with self.assertRaises(bridge.BridgeError):
            exchange.receive(b'{"schema":"bad"')
        self.assertEqual(bridge.digest(exchange.pending()[0]),sha)

    def test_actual_local_http_get_and_post_drive_ui(self):
        """Exercise the real serve.Handler, not only direct helper calls."""
        import http.client
        import threading
        from http.server import ThreadingHTTPServer
        import serve
        server=ThreadingHTTPServer(("127.0.0.1",0),serve.Handler)
        thread=threading.Thread(target=server.serve_forever,daemon=True)
        thread.start()
        self.addCleanup(thread.join,1)
        self.addCleanup(server.server_close)
        self.addCleanup(server.shutdown)
        def call(method,path,body=None,with_token=True):
            conn=http.client.HTTPConnection("127.0.0.1",server.server_port,timeout=5)
            headers={"Host":"127.0.0.1:8765"}
            if with_token:
                headers["X-KDD-Token"]=serve.TOKEN
            conn.request(method,path,body=body,headers=headers)
            resp=conn.getresponse()
            result=(resp.status,resp.read().decode("utf-8"))
            conn.close()
            return result
        state,page=call("GET","/gpt")
        self.assertEqual(state,200)
        self.assertIn("Archivio delle proposte",page)
        with mock.patch.object(bridge,"prepare",return_value=self.original.bundle):
            status,message=call("POST","/gpt/prepara",b"",False)
            self.assertEqual(status,403)
            status,message=call("POST","/gpt/prepara",b"")
            self.assertEqual(status,200,message)
        status,message=call("POST","/gpt/ricevi",bridge.canonical(self.original.plan))
        self.assertEqual(status,200,message)
        self.assertIn("Documento corrente",message)
        state,page=call("GET","/gpt")
        self.assertIn("ADA",page)
        self.assertIn("DOCUMENTO CORRENTE",page)
        self.assertEqual(bridge.load_archive(),{})
        payload=json.dumps({"sha256":bridge.digest(self.original.plan)}).encode()
        state,message=call("POST","/gpt/conferma",payload)
        self.assertEqual(state,404,message)
        self.assertEqual(bridge.load_archive(),{})

    def test_foldersync_inbound_home_preview_without_approval(self):
        self.original.persist_origin()
        source=self.sync/exchange.INCOMING_NAME
        source.write_bytes(bridge.canonical(self.original.plan)+b"\n")
        import serve
        with mock.patch.object(serve,"TOKEN","SYNTHETIC"):
            home=serve.decision_home()
        self.assertIn("DOCUMENTO CORRENTE",home)
        self.assertIn("ADA",home)
        self.assertIn(bridge.digest(self.original.plan),home)
        self.assertEqual(bridge.load_archive(),{})
        self.assertEqual(bridge.digest(exchange.pending()[0]),bridge.digest(self.original.plan))

    def test_foldersync_invalid_input_keeps_previous_pending(self):
        self.original.persist_origin()
        old=exchange.receive(bridge.canonical(self.original.plan))
        (self.sync/exchange.INCOMING_NAME).write_bytes(b'{"schema":"invalid"}')
        with self.assertRaises(bridge.BridgeError):
            exchange.receive_synced()
        self.assertEqual(bridge.digest(exchange.pending()[0]),old)
        self.assertIn("STOP",__import__("serve").decision_home())

    def test_foldersync_symlink_never_imported(self):
        self.original.persist_origin()
        target=self.sync/"outside.json"
        target.write_bytes(bridge.canonical(self.original.plan))
        (self.sync/exchange.INCOMING_NAME).symlink_to(target)
        with self.assertRaises(bridge.BridgeError):
            exchange.receive_synced()
        self.assertIsNone(exchange.pending())

    def test_decision_events_require_explicit_author_and_approval(self):
        self.original.persist_origin()
        sha=exchange.receive(bridge.canonical(self.original.plan))
        payload=lambda state,note: bridge.canonical({"sha256":sha,"stato":state,"nota":note})
        with self.assertRaises(bridge.BridgeError):
            exchange.record_decision(payload("ESECUZIONE_DICHIARATA","Dichiarazione"))
        with self.assertRaises(bridge.BridgeError):
            exchange.record_decision(payload("RIFIUTATA",""))
        self.assertEqual(exchange.record_decision(payload("RINVIATA","Attendere")), "INSERITO")
        with self.assertRaises(bridge.BridgeError):
            exchange.confirm(sha)
        self.assertEqual(bridge.load_archive(),{})
        self.assertIn("RINVIATA",exchange.render_page("TOKEN"))

    def test_approved_version_has_no_second_approval_and_review_is_dated(self):
        self.original.persist_origin()
        sha=exchange.receive(bridge.canonical(self.original.plan))
        self.assertEqual(exchange.confirm(sha)["stato"],"INSERITO")
        page=exchange.render_page("TOKEN")
        self.assertIn("DOCUMENTO CORRENTE",page)
        self.assertIn("Approvazione storica",page)
        self.assertNotIn("Confermo questa versione nel KDD</button>",page)
        payload=lambda state,note: bridge.canonical({"sha256":sha,"stato":state,"nota":note})
        with self.assertRaises(bridge.BridgeError):
            exchange.record_decision(payload("RISULTATO_VERIFICATO","Riscontro"))
        self.assertEqual(exchange.record_decision(payload("ESECUZIONE_DICHIARATA","Dichiarazione manuale non verificata")),"INSERITO")
        self.assertEqual(exchange.record_decision(payload("RIESAME","Nuova rilevazione da confrontare")),"INSERITO")
        self.assertEqual(len(exchange.decision_history()),2)
        self.assertEqual(len(bridge.load_archive()),1)

    def test_handle_rejects_implicit_consent(self):
        self.original.persist_origin()
        self.assertIn("Documento corrente",exchange.handle("ricevi",bridge.canonical(self.original.plan)))
        with self.assertRaises(bridge.BridgeError):
            exchange.handle("conferma",json.dumps({"sha256":"0"*64}).encode())
        with self.assertRaises(bridge.BridgeError):
            exchange.handle("conferma",json.dumps({"sha256":bridge.digest(self.original.plan),
                                                 "consent":"APPROVO_VERSIONE"}).encode())
        self.assertEqual(bridge.load_archive(),{})


    def _delivery(self, proposal):
        raw=bridge.canonical(proposal)+b"\n"
        stamp=proposal["creato_utc"]
        meta=dict(id="file"+bridge.digest(proposal)[:16],parents=["archive123"],trashed=False,
                  name=bridge.proposal_archive_name(proposal),mimeType="application/json",
                  size=str(len(raw)),createdTime=stamp,modifiedTime=stamp,
                  sha256Checksum=hashlib.sha256(raw).hexdigest())
        return bridge.make_proposal_return(raw,meta,"archive123")

    def _candidate(self, name, parent=None):
        plan = copy.deepcopy(self.original.plan)
        plan["proposta_id"] = name
        # Most fixtures represent successive analyses, with distinct creation
        # timestamps even when they refer to the same KDD observation.
        self._proposal_sequence = getattr(self, "_proposal_sequence", 0) + 1
        plan["creato_utc"] = (bridge.instant(plan["creato_utc"])
                              + dt.timedelta(microseconds=self._proposal_sequence)).isoformat()
        plan["sostituisce_sha256"] = parent
        return plan

    def test_lifecycle_three_documents_single_current_no_deliberation(self):
        self.original.persist_origin()
        a,b,c=[self._candidate(x) for x in ("LIFE-A","LIFE-B","LIFE-C")]
        folder=bridge.private_directory(bridge.INBOX)
        for proposal in (a,b,c):
            self.assertEqual(exchange.receive(self._delivery(proposal)),bridge.digest(proposal))
        self.assertEqual(exchange.pending()[0],c)
        self.assertEqual(exchange.proposal_history(),{})
        self.assertFalse((folder/exchange._PROPOSAL_ARCHIVE).exists())
        self.assertFalse((folder/exchange._PROPOSAL_INDEX).exists())
        for proposal in (a,b,c):
            self.assertEqual(exchange.receive(self._delivery(proposal)),bridge.digest(proposal))
            self.assertEqual(exchange.pending()[0],c)
        for page in self._rt2_http_gets().values():
            self.assertIn(bridge.digest(c),page)
            self.assertIn("DOCUMENTO CORRENTE",page)
            self.assertNotIn("LIFE-A",page)
            self.assertNotIn("LIFE-B",page)
        for sha in map(bridge.digest,(a,b,c)):
            with self.assertRaises(bridge.BridgeError):exchange.confirm(sha)
            with self.assertRaises(bridge.BridgeError):
                exchange.record_decision(bridge.canonical(dict(sha256=sha,stato="RIFIUTATA",nota="Synthetic")))
        self.assertEqual(bridge.load_archive(),{})
        self.assertEqual(exchange.decision_history(),[])

    def test_lifecycle_reject_current_only_and_real_fork_late_replay(self):
        import multiprocessing as mp
        self.original.persist_origin()
        a, b = self._candidate("FORK-A"), self._candidate("FORK-B")
        sha_a = exchange.receive(bridge.canonical(a))
        sha_b = exchange.receive(self._delivery(b))
        source = self.sync / exchange.INCOMING_NAME
        source.write_bytes(bridge.canonical(a))
        ctx = mp.get_context("fork")
        output = ctx.Queue()
        def restarted():
            try:
                bridge._LOCAL_ORIGINS.clear()
                output.put((exchange.receive_synced(),
                            bridge.digest(exchange.pending()[0]),
                            list(exchange.proposal_history())))
            except BaseException as exc:
                output.put(("ERROR", str(exc)))
        process = ctx.Process(target=restarted)
        process.start()
        try:
            self.assertEqual(output.get(timeout=12), (sha_a, sha_b, [sha_a]))
        finally:
            process.join(timeout=12)
            if process.is_alive():
                process.terminate()
                process.join()
            output.close()
            output.join_thread()
        self.assertEqual(process.exitcode, 0)
        with self.assertRaises(bridge.BridgeError):
            exchange.record_decision(bridge.canonical({"sha256":sha_b,"stato":"RIFIUTATA","nota":"Synthetic"}))
        self.assertEqual(exchange.decision_history(),[])
        self.assertEqual(exchange.proposal_history(), {sha_a: a})
        self.assertEqual(bridge.load_archive(), {})

    def test_lifecycle_unknown_equal_or_older_and_corrupt_legacy_history_separate(self):
        self.original.persist_origin()
        old,a,b=[self._candidate(x) for x in ("UNKNOWN-OLD","HISTORY-A","HISTORY-B")]
        sha_a=exchange.receive(bridge.canonical(a))
        sha_b=exchange.receive(self._delivery(b))
        self.assertEqual(exchange.receive(self._delivery(old)),bridge.digest(old))
        equal=self._candidate("UNKNOWN-EQUAL");equal["creato_utc"]=b["creato_utc"]
        with self.assertRaises(bridge.BridgeError):exchange.receive(self._delivery(equal))
        source=self.sync/exchange.INCOMING_NAME
        source.write_bytes(b'{"incomplete":')
        with self.assertRaises(exchange.ProposalValidationError):exchange.receive_synced()
        self.assertEqual(exchange.pending()[0],b)
        folder=bridge.private_directory(bridge.INBOX)
        archived=folder/exchange._PROPOSAL_ARCHIVE/(sha_a+".json")
        raw=archived.read_bytes()
        for damaged in (raw+b" ",None):
            if damaged is None:archived.unlink()
            else:archived.write_bytes(damaged)
            try:
                with self.assertRaises(bridge.BridgeError):exchange.proposal_history()
                self.assertEqual(exchange.pending()[0],b)
                self.assertEqual(exchange.receive(self._delivery(old)),bridge.digest(old))
                self.assertIn("Archivio locale preesistente non verificabile",exchange.render_page("TOKEN"))
            finally:
                archived.write_bytes(raw);archived.chmod(0o600)
        self.assertEqual(exchange.proposal_history(),{sha_a:a})
        self.assertEqual(exchange.decision_history(),[])

    def test_lifecycle_interrupted_archive_index_and_current_commit(self):
        import errno
        import os
        self.original.persist_origin()
        a, b = self._candidate("INT-A"), self._candidate("INT-B")
        sha_a = exchange.receive(bridge.canonical(a))
        folder = bridge.private_directory(bridge.INBOX)
        final = folder / exchange.INCOMING_NAME
        archive = folder / exchange._PROPOSAL_ARCHIVE / (sha_a + ".json")
        original = final.read_bytes()
        real_replace = os.replace
        def fail_index(stage, target):
            if Path(target).name == exchange._PROPOSAL_INDEX:
                raise OSError(errno.EIO, "synthetic index error")
            return real_replace(stage, target)
        with mock.patch.object(exchange.os, "replace", side_effect=fail_index):
            with self.assertRaises(bridge.PublicationUncertain):
                exchange.receive(self._delivery(b))
        self.assertEqual(archive.read_bytes(), original)
        self.assertEqual(exchange.pending()[0], a)
        self.assertEqual(exchange.proposal_history(), {})
        def fail_current(stage, target):
            if Path(target) == final:
                raise OSError(errno.EIO, "synthetic current error")
            return real_replace(stage, target)
        with mock.patch.object(exchange.os, "replace", side_effect=fail_current):
            with self.assertRaises(bridge.PublicationUncertain):
                exchange.receive(self._delivery(b))
        self.assertEqual(final.read_bytes(), original)
        self.assertEqual(exchange.pending()[0], a)
        self.assertEqual(exchange.proposal_history(), {})
        def replace_then_fail(stage, target):
            result = real_replace(stage, target)
            if Path(target) == final:
                raise OSError(errno.EIO, "synthetic post-rename error")
            return result
        with mock.patch.object(exchange.os, "replace", side_effect=replace_then_fail):
            with self.assertRaises(bridge.PublicationUncertain):
                exchange.receive(self._delivery(b))
        self.assertEqual(exchange.pending()[0], b)
        self.assertEqual(exchange.receive(self._delivery(b)), bridge.digest(b))
        self.assertEqual(archive.read_bytes(), original)
        self.assertEqual(exchange.proposal_history(), {sha_a: a})
        self.assertEqual(exchange.decision_history(), [])
        self.assertEqual(bridge.load_archive(), {})

    def test_rt81_persist_01_uncertain_current_retries_without_history_growth(self):
        import errno,multiprocessing as mp
        self.original.persist_origin()
        a,b=self._candidate("RT81-A"),self._candidate("RT81-B")
        raw_a,raw_b=self._delivery(a),self._delivery(b)
        exchange.receive(raw_a)
        folder=bridge.private_directory(bridge.INBOX)
        final=folder/exchange.INCOMING_NAME
        source=self.sync/exchange.INCOMING_NAME
        source.write_bytes(raw_b)
        real_sync=bridge._sync_dir
        def fault(directory):
            if Path(directory)==folder and final.read_bytes()==raw_b:
                raise OSError(errno.EIO,"synthetic directory fsync")
            return real_sync(directory)
        with mock.patch.object(bridge,"_sync_dir",side_effect=fault):
            with self.assertRaises(exchange.PrivatePersistenceError):exchange.receive_synced()
            self.assertEqual(final.read_bytes(),raw_b)
            with self.assertRaises(exchange.PrivatePersistenceError):exchange.receive_synced()
        ctx=mp.get_context("fork");queue=ctx.Queue()
        def restarted():
            bridge._LOCAL_ORIGINS.clear()
            try:queue.put((exchange.receive_synced(),bridge.digest(exchange.pending()[0])))
            except Exception as exc:queue.put(("ERROR",str(exc)))
        proc=ctx.Process(target=restarted);proc.start()
        try:self.assertEqual(queue.get(timeout=15),(bridge.digest(b),bridge.digest(b)))
        finally:
            proc.join(15)
            if proc.is_alive():proc.terminate();proc.join()
            queue.close();queue.join_thread()
        self.assertEqual(proc.exitcode,0)
        source.write_bytes(raw_a)
        self.assertEqual(exchange.receive_synced(),bridge.digest(a))
        self.assertEqual(final.read_bytes(),raw_b)
        self.assertFalse((folder/exchange._PROPOSAL_ARCHIVE).exists())
        self.assertEqual(exchange.decision_history(),[])
        self.assertEqual(bridge.load_archive(),{})

    def test_rt81_persist_01_recovery_allows_next_document_without_deliberation(self):
        import errno
        self.original.persist_origin()
        folder=bridge.private_directory(bridge.INBOX)
        final=folder/exchange.INCOMING_NAME
        real_sync=bridge._sync_dir
        for suffix in ("FIRST","SECOND"):
            proposal=self._candidate("RECOVERY-"+suffix)
            raw=self._delivery(proposal)
            def fault(directory):
                if Path(directory)==folder and final.read_bytes()==raw:
                    raise OSError(errno.EIO,"synthetic current fsync")
                return real_sync(directory)
            with mock.patch.object(bridge,"_sync_dir",side_effect=fault):
                with self.assertRaises(bridge.PublicationUncertain):exchange.receive(raw)
            self.assertEqual(exchange.receive(raw),bridge.digest(proposal))
            self.assertEqual(exchange.pending()[0],proposal)
        self.assertEqual(exchange.proposal_history(),{})
        self.assertEqual(exchange.decision_history(),[])
        self.assertEqual(bridge.load_archive(),{})

    def test_rt81_origins_batch_reads_measured_on_twenty_distinct_snapshots(self):
        # Real producer and private originals. Each preparation time changes
        # packet identity, while the underlying observed market is the same.
        plans = []
        for i in range(20):
            now = fixtures.T + dt.timedelta(seconds=i)
            bundle = bridge.prepare(self.original.fixture.root, now=now, _fixture=True)
            self.original.bundle = bundle
            self.original.persist_origin()
            p = self.original.proposal()
            p["proposta_id"] = "RT81-PERF-%02d" % i
            p["creato_utc"] = now.isoformat()
            folder=bridge.private_directory(bridge.INBOX)
            final=folder/exchange.INCOMING_NAME
            if plans:
                previous=plans[-1]
                raw=final.read_bytes()
                _,indexed=exchange._read_proposal_history(folder,previous,raw)
                exchange._preserve_current(folder,raw,previous,indexed)
            final.write_bytes(bridge.canonical(p)+b"\n")
            final.chmod(0o600)
            plans.append(p)
        self.assertEqual(len({p["snapshot_id"] for p in plans}), 20)
        real_read, real_batch = bridge.read_regular, exchange._find_origins
        outbox = bridge.private_directory(bridge.OUTBOX)
        def measure(batch):
            counts = [0, 0]
            def metered(path, *args, **kwargs):
                raw = real_read(path, *args, **kwargs)
                if Path(path).parent == outbox:
                    counts[0] += 1
                    counts[1] += len(raw)
                return raw
            with mock.patch.object(bridge, "read_regular", side_effect=metered):
                with mock.patch.object(exchange, "_find_origins", side_effect=batch):
                    result = exchange._document_state()
            return counts, result
        # The previous algorithm called find_origin separately for every
        # distinct snapshot (including current). Singleton scans reproduce
        # that exact scan/read count with the same verification primitives.
        def previous(snapshots):
            return {sha: real_batch({sha})[sha] for sha in snapshots}
        before, old = measure(previous)
        after, new = measure(real_batch)
        self.assertEqual(old, new)
        self.assertEqual(len(new[2]), 19)
        self.assertEqual(before[0], 420)
        # validate_proposal may also reread the current origin; count only
        # assert proportional reduction if that original guard changes.
        self.assertLess(after[0], before[0] // 3)
        self.assertLess(after[1], before[1] // 3)
        print("RT81 ORIGIN READS before=%d/%d bytes after=%d/%d bytes" %
              (before[0], before[1], after[0], after[1]), flush=True)
        # No cache can mask missing or ambiguous originals on the next read.
        last = plans[0]["snapshot_id"]
        path = next(p for p in outbox.glob("*.json")
                    if bridge.strict_json(p.read_bytes()).get("packet_sha256") == last)
        saved = path.read_bytes()
        path.unlink()
        try:
            with self.assertRaises(bridge.BridgeError):
                exchange.proposal_history()
            self.assertEqual(exchange.pending()[0],plans[-1])
        finally:
            path.write_bytes(saved)
            path.chmod(0o600)
        self.assertEqual(exchange.pending()[0], plans[-1])

    def test_lifecycle_legacy_rejected_then_pending_and_stale_foldersync(self):
        self.original.persist_origin()
        rejected, a, b = [self._candidate(x) for x in
                          ("LEGACY-REJECTED", "LEGACY-PENDING", "LEGACY-NEW")]
        rejected_sha = exchange.receive(bridge.canonical(rejected))
        exchange.record_decision(bridge.canonical({
            "sha256": rejected_sha, "stato": "RIFIUTATA", "nota": "Rifiuto storico"}))
        folder = bridge.private_directory(bridge.INBOX)
        # Reproduce the old installed writer, which left the new pending file
        # without a document archive; the previous decision remains witnessed.
        final = folder / exchange.INCOMING_NAME
        final.write_bytes(bridge.canonical(a) + b"\n")
        self.assertFalse((folder / exchange._PROPOSAL_INDEX).exists())
        old_raw = final.read_bytes()
        self.assertEqual(exchange.pending()[0], a)
        sha_b = exchange.receive(self._delivery(b))
        sha_a = bridge.digest(a)
        self.assertEqual(exchange.proposal_history(), {sha_a: a})
        self.assertEqual((folder / exchange._PROPOSAL_ARCHIVE /
                          (sha_a + ".json")).read_bytes(), old_raw)
        source = self.sync / exchange.INCOMING_NAME
        for old in (rejected, a):
            source.write_bytes(bridge.canonical(old))
            self.assertEqual(exchange.receive_synced(), bridge.digest(old))
            self.assertEqual(bridge.digest(exchange.pending()[0]), sha_b)
        self.assertEqual(len(exchange.decision_history()), 1)
        self.assertEqual(exchange.decision_history()[0]["versione_sha256"], rejected_sha)
        self.assertEqual(bridge.load_archive(), {})

    def test_a_deferred_b_imported_stale_a_cannot_overwrite_even_after_restart(self):
        self.original.persist_origin()
        a = self._candidate("A")
        b = self._candidate("B")
        a_sha = exchange.receive(bridge.canonical(a))
        self.assertEqual(exchange.receive(bridge.canonical(a)), a_sha)
        self.assertEqual(exchange.record_decision(bridge.canonical(
            {"sha256": a_sha, "stato": "RINVIATA", "nota": "Riesaminare"})), "INSERITO")
        self.assertEqual(exchange.receive(self._delivery(b)), bridge.digest(b))
        events = exchange.decision_history()
        self.assertEqual(events[0]["proposta"]["posizioni"], a["posizioni"])
        self.assertEqual(events[0]["proposta"]["snapshot_utc"], a["snapshot_utc"])
        source = self.sync / exchange.INCOMING_NAME
        source.write_bytes(bridge.canonical(a) + b"\n")
        with mock.patch.object(bridge, "_LOCAL_ORIGINS", set()):
            self.assertEqual(exchange.receive_synced(), a_sha)
            self.assertEqual(exchange.pending()[0], b)
            with self.assertRaises(bridge.BridgeError):exchange.confirm(bridge.digest(b))
            self.assertEqual(exchange.pending()[0], b)
            self.assertEqual(len(exchange.decision_history()), 1)
        self.assertEqual(bridge.load_archive(),{})

    def test_historical_approval_does_not_require_parent_for_b(self):
        self.original.persist_origin()
        a=self._candidate("A")
        sha_a=exchange.receive(bridge.canonical(a))
        exchange.confirm(sha_a)
        b=self._candidate("B-UNLINKED")
        sha_b=exchange.receive(self._delivery(b))
        self.assertEqual(exchange.pending()[0],b)
        self.assertEqual(exchange.receive(bridge.canonical(a)),sha_a)
        self.assertEqual(exchange.pending()[0],b)
        self.assertEqual(bridge.digest(exchange.pending()[0]),sha_b)
        self.assertEqual(set(bridge.load_archive()),{sha_a})
        with self.assertRaises(bridge.BridgeError):exchange.confirm(sha_b)

    def test_late_stale_replay_of_decided_a_does_not_hide_current_b(self):
        self.original.persist_origin()
        a = self._candidate("A")
        b = self._candidate("B")
        sha_a = exchange.receive(bridge.canonical(a))
        exchange.record_decision(bridge.canonical(
            {"sha256": sha_a, "stato": "RIFIUTATA", "nota": "Superata"}))
        exchange.receive(self._delivery(b))
        (self.sync / exchange.INCOMING_NAME).write_bytes(bridge.canonical(a))
        real_validate = exchange.validate_raw
        def expire_only_old(raw):
            if bridge.read_proposal_return(raw)[0]["proposta_id"] == "A":
                raise bridge.BridgeError("Fotografia A scaduta")
            return real_validate(raw)
        with mock.patch.object(exchange, "validate_raw", side_effect=expire_only_old):
            with self.assertRaises(bridge.BridgeError):exchange.receive_synced()
        self.assertEqual(exchange.pending()[0], b)
        self.assertEqual(len(exchange.decision_history()), 1)

    def test_historical_deferred_parent_is_not_a_succession_gate(self):
        self.original.persist_origin()
        a = self._candidate("A")
        a_sha = exchange.receive(bridge.canonical(a))
        exchange.record_decision(bridge.canonical(
            {"sha256": a_sha, "stato": "RIFIUTATA", "nota": "Motivazione"}))
        b = self._candidate("B", a_sha)
        self.assertEqual(exchange.receive(self._delivery(b)),bridge.digest(b))
        self.assertEqual(exchange.pending()[0],b)
        self.assertEqual(len(exchange.decision_history()),1)

    def test_termux_no_os_link_and_interrupted_event_stage_is_inert(self):
        self.original.persist_origin()
        a = self._candidate("A")
        a_sha = exchange.receive(bridge.canonical(a))
        payload = bridge.canonical({"sha256": a_sha, "stato": "RIFIUTATA",
                                    "nota": "Rifiuto manuale"})
        with mock.patch.object(exchange.os, "link", side_effect=AssertionError("os.link forbidden"),
                               create=True):
            self.assertEqual(exchange.record_decision(payload), "INSERITO")
        folder = bridge.PRIVATE_ROOT / bridge.INBOX / exchange.DECISION_EVENTS
        interrupted = folder / ".kdd-event-interrupted.tmp"
        interrupted.write_bytes(b'{"partial":')
        interrupted.chmod(0o600)
        history = exchange.decision_history()
        self.assertEqual(len(history), 1)
        self.assertEqual(history[0]["proposta"], a)
        with self.assertRaisesRegex(bridge.BridgeError, "già"):
            exchange.record_decision(payload)
        page = exchange.render_page("TOKEN")
        self.assertIn("RIFIUTATA", page)
        self.assertIn(a["snapshot_utc"], page)
        self.assertEqual(len(exchange.decision_history()), 1)


    def _write_existing_event(self, sha, state, note, timestamp):
        folder = bridge.ensure_dir(
            bridge.private_directory(bridge.INBOX, create=True) / exchange.DECISION_EVENTS)
        row = {"versione_sha256": sha, "stato": state, "nota": note,
               "creato_utc": timestamp}
        path = folder / (bridge.digest(row) + ".json")
        # Reproduce the existing *committed* historical record with its
        # durability witness, rather than forging an unregistered event.
        exchange._write_witness("e", bridge.digest(row), row)
        path.write_bytes(bridge.canonical(row) + b"\n")
        path.chmod(0o600)
        return row

    def test_rt26_01_declared_result_never_certifies_market_and_legacy_remains_readable(self):
        self.original.persist_origin()
        sha = exchange.receive(bridge.canonical(self.original.plan))
        exchange.confirm(sha)
        payload = lambda state, note: bridge.canonical(
            {"sha256": sha, "stato": state, "nota": note})
        exchange.record_decision(payload("RIESAME", "Ho consultato il quadro"))
        with self.assertRaises(bridge.BridgeError):
            exchange.record_decision(payload("RISULTATO_VERIFICATO", "Prova non attestata"))
        self.assertEqual(exchange.record_decision(
            payload("RISCONTRO_DICHIARATO", "Riferisco un esito")),"INSERITO")
        legacy = self._write_existing_event(
            sha, "RISULTATO_VERIFICATO", "Nota storica senza prova allegata",
            "2026-01-01T11:00:00+00:00")
        self.assertIn(legacy, exchange.decision_history())
        page = exchange.render_page("TOKEN")
        self.assertIn("RISCONTRO STORICO DICHIARATO", page)
        self.assertIn("RISCONTRO DICHIARATO DALL", page)
        self.assertIn("verifica su dati non attestata", page)
        self.assertNotIn("<option value='RISULTATO_VERIFICATO'>", page)
        self.assertNotIn("RISULTATO_VERIFICATO ·", page)

    def test_rt26_02_general_decision_not_misattributed_to_each_token(self):
        import serve
        now = dt.datetime.now(dt.timezone.utc).replace(microsecond=0)
        created = (now - dt.timedelta(minutes=5)).isoformat()
        expiry = (now + dt.timedelta(days=1)).isoformat()
        records = [
            {"token": "PORTAFOGLIO", "scelta": "RIVEDERE", "motivo": "Quadro generale",
             "creata_utc": created, "scade_utc": expiry},
            {"token": "BTC", "scelta": "ALLEGGERIRE", "motivo": "Scelta specifica",
             "creata_utc": now.isoformat(), "scade_utc": expiry},
        ]
        report = {
            "rilevazione_utc": now.isoformat(), "stato_totale": "DISPONIBILE",
            "totale_stimato_eur": "dato di prova", "schede_v02": [],
            "posizioni": [
                {"token": token, "decisione": serve.desk.decision_state(token, records, now),
                 "valore_eur": "n.d.", "note": []}
                for token in ("ADA", "BTC")
            ] + [{"token":"ETH", "decisione":"Testo non riconciliabile",
                  "valore_eur":"n.d.", "note":[]}],
        }
        with mock.patch.object(serve.desk, "load", return_value=report), \
             mock.patch.object(serve.desk, "load_decisions", return_value=records):
            html_home = serve.decision_home()
        self.assertIn("Criterio generale PORTAFOGLIO applicato alla posizione", html_home)
        self.assertIn("Decisione specifica del token da decisioni.jsonl", html_home)
        self.assertIn("origine non accertata", html_home)
        self.assertNotIn("decisione registrata autore", html_home)

    def test_rt26_03_corrupt_report_does_not_disable_original_home_or_http(self):
        import http.client
        import threading
        from http.server import ThreadingHTTPServer
        import serve
        # Real on-disk JSON parse path; valid original HTML stays untouched.
        (self.sync / "ultimo_report.json").write_text('{"posizioni":', encoding="utf-8")
        (self.sync / "cruscotto.html").write_text(
            "<html><body><nav>ORIGINALE_PATRIMONIO_SPOT_GRAFICI</nav>"
            "<h2>1 · Decisioni e posizioni</h2></body></html>", encoding="utf-8")
        with mock.patch.object(serve.desk, "DIR", self.sync):
            server = ThreadingHTTPServer(("127.0.0.1", 0), serve.Handler)
            thread = threading.Thread(target=server.serve_forever, daemon=True)
            thread.start()
            try:
                conn = http.client.HTTPConnection("127.0.0.1", server.server_port, timeout=5)
                conn.request("GET", "/", headers={"Host":"127.0.0.1:8765"})
                resp = conn.getresponse()
                body = resp.read().decode("utf-8")
                conn.close()
            finally:
                server.shutdown()
                server.server_close()
                thread.join(timeout=2)
            self.assertEqual(resp.status, 200)
            self.assertIn("ORIGINALE_PATRIMONIO_SPOT_GRAFICI", body)
            self.assertIn("Aggiorna dati ora", body)
            self.assertIn("/mercati/spot", body)
            self.assertIn("report assente, incompleto o non leggibile", body)
            # Also isolate unforeseen failures in the added overlay only.
            with mock.patch.object(serve, "decision_home", side_effect=RuntimeError("overlay")):
                fallback = serve.with_controls(
                    "<h2>1 · Decisioni e posizioni</h2><p>STORICO ORIGINALE</p>")
            self.assertIn("STORICO ORIGINALE", fallback)
            self.assertIn("Riepilogo aggiunto non disponibile", fallback)
            self.assertIn("Aggiorna dati ora", fallback)

    def test_rt26_04_legacy_second_tie_has_no_invented_last_event(self):
        import serve
        self.original.persist_origin()
        sha = exchange.receive(bridge.canonical(self.original.plan))
        exchange.confirm(sha)
        timestamp = dt.datetime.now(dt.timezone.utc).replace(microsecond=0).isoformat()
        self._write_existing_event(sha,"RIESAME","Primo record, ordine ignoto",timestamp)
        self._write_existing_event(sha,"RISULTATO_VERIFICATO","Secondo record, ordine ignoto",timestamp)
        history = exchange.decision_history()
        self.assertEqual(len(history),2)
        recent, ambiguous = exchange.latest_events(history)
        self.assertTrue(ambiguous)
        self.assertEqual(len(recent),2)
        self.assertEqual(len(exchange.uncertain_event_seconds(history)),1)
        page = exchange.render_page("TOKEN")
        self.assertIn("ordine nel secondo non documentato",page)
        home = serve.decision_home()
        self.assertIn("ordine reciproco non documentato",home)
        self.assertIn("Primo record, ordine ignoto",home)
        self.assertIn("Secondo record, ordine ignoto",home)
        self.assertNotIn("Ultimo evento autore",home)

    def _postflight_home_with_report(self):
        """Use a physically present, well-formed report and genuine home rendering."""
        import serve
        report = {
            "rilevazione_utc": dt.datetime.now(dt.timezone.utc).isoformat(),
            "stato_totale": "PARZIALE",
            "totale_stimato_eur": None,
            "posizioni": [
                {"token": row["token"], "quantita": row["quantita_spot"],
                 "valore_eur": None, "note": [], "decisione": "NESSUNA DECISIONE"}
                for row in self.original.bundle["packet"]["patrimonio"]["posizioni"]
            ],
            "schede_v02": []
        }
        (self.sync / "ultimo_report.json").write_text(
            json.dumps(report), encoding="utf-8")
        source = ("<!doctype html><html><body><header><h1>KDD</h1></header>"
                  "<h2>1 · Decisioni e posizioni</h2><p>ORIGINALE LEGACY</p>"
                  "<h2>2 · Candidati da valutare</h2><p>SCANNER</p>"
                  "<h2>3 · Macroeconomia e geopolitica</h2></body></html>")
        with mock.patch.object(serve.desk, "DIR", self.sync):
            direct = serve.decision_home()
            integrated = serve.with_controls(source)
        self.assertIn("id='kdd-decisioni'", integrated)
        self.assertIn("ORIGINALE LEGACY", integrated)
        return direct, integrated

    def test_postflight_legacy_second_tie_with_present_report(self):
        self.original.persist_origin()
        sha = exchange.receive(bridge.canonical(self.original.plan))
        exchange.confirm(sha)
        second = dt.datetime.now(dt.timezone.utc).replace(microsecond=0).isoformat()
        self._write_existing_event(sha, "RIESAME", "RIESAME a tempo indistinguibile", second)
        self._write_existing_event(sha, "RISULTATO_VERIFICATO",
                                   "RISULTATO legacy solo dichiarato", second)
        before = exchange.decision_history()
        recent, ambiguous = exchange.latest_events(before)
        self.assertTrue(ambiguous)
        self.assertEqual(len(recent), 2)
        for page in self._postflight_home_with_report():
            self.assertIn("ordine reciproco non documentato", page)
            self.assertIn("RIESAME a tempo indistinguibile", page)
            self.assertIn("RISULTATO legacy solo dichiarato", page)
            self.assertIn("RISCONTRO STORICO DICHIARATO", page)
            self.assertIn("verifica su dati non attestata", page)
            self.assertNotIn("Ultimo evento autore", page)
            self.assertNotIn("ORDINE ESEGUITO", page)
        self.assertEqual(exchange.decision_history(), before)
        self.assertEqual(bridge.digest(exchange.pending()[0]), sha)

    def test_postflight_microsecond_events_are_ordered_and_visible_with_report(self):
        self.original.persist_origin()
        sha = exchange.receive(bridge.canonical(self.original.plan))
        exchange.confirm(sha)
        base = dt.datetime.now(dt.timezone.utc).replace(microsecond=100000)
        self._write_existing_event(sha, "RIESAME", "Riesame microsecondi", base.isoformat(timespec="microseconds"))
        self._write_existing_event(sha, "RISCONTRO_DICHIARATO", "Riscontro microsecondi",
                                   (base + dt.timedelta(microseconds=1)).isoformat(timespec="microseconds"))
        for page in self._postflight_home_with_report():
            self.assertIn("Riesame microsecondi", page)
            self.assertIn("Riscontro microsecondi", page)
            self.assertLess(page.index("Riesame microsecondi"),
                            page.index("Riscontro microsecondi"))
            self.assertNotIn("ordine reciproco non documentato", page)
            self.assertIn("RISCONTRO DICHIARATO DALL", page)
            self.assertNotIn("ORDINE ESEGUITO", page)

    def test_postflight_events_are_scoped_to_exact_proposal_version(self):
        self.original.persist_origin()
        sha_a = exchange.receive(bridge.canonical(self.original.plan))
        exchange.confirm(sha_a)
        self._write_existing_event(
            sha_a, "RIESAME", "SOLO VERSIONE A: riesame storico",
            dt.datetime.now(dt.timezone.utc).isoformat())
        old_page, old_integrated = self._postflight_home_with_report()
        self.assertIn("SOLO VERSIONE A", old_page)
        self.assertIn("DOCUMENTO CORRENTE", old_page)
        self.assertNotIn("ORDINE ESEGUITO", old_integrated)
        newer = copy.deepcopy(self.original.plan)
        newer["proposta_id"] = "VERSIONE-B-POSTFLIGHT"
        newer["creato_utc"] = (bridge.instant(newer["creato_utc"]) + dt.timedelta(microseconds=1)).isoformat()
        newer["sostituisce_sha256"] = sha_a
        sha_b = exchange.receive(self._delivery(newer))
        self.assertNotEqual(sha_a, sha_b)
        for page in self._postflight_home_with_report():
            self.assertIn("DOCUMENTO CORRENTE", page)
            self.assertNotIn("SOLO VERSIONE A", page)
            self.assertIn("href='/gpt'", page)

    def test_postflight_real_http_home_with_report_and_legacy_tie(self):
        import http.client
        import threading
        from http.server import ThreadingHTTPServer
        import serve
        self.original.persist_origin()
        sha = exchange.receive(bridge.canonical(self.original.plan))
        exchange.confirm(sha)
        stamp = dt.datetime.now(dt.timezone.utc).replace(microsecond=0).isoformat()
        self._write_existing_event(sha, "RIESAME", "HTTP: due eventi stesso secondo", stamp)
        self._write_existing_event(sha, "RISULTATO_VERIFICATO",
                                   "HTTP: risultato dichiarato legacy", stamp)
        # The report is written by the same genuine helper used for direct and
        # composed HTML; HTTP then reads the real files, not mocked loader data.
        self._postflight_home_with_report()
        (self.sync / "cruscotto.html").write_text(
            "<!doctype html><html><body><header><h1>KDD</h1></header>"
            "<h2>1 · Decisioni e posizioni</h2><p>ORIGINAL CONTROL</p>"
            "<h2>2 · Candidati da valutare</h2><p>SCANNER</p>"
            "<h2>3 · Macroeconomia e geopolitica</h2></body></html>", encoding="utf-8")
        with mock.patch.object(serve.desk, "DIR", self.sync):
            server = ThreadingHTTPServer(("127.0.0.1", 0), serve.Handler)
            thread = threading.Thread(target=server.serve_forever, daemon=True)
            thread.start()
            try:
                conn = http.client.HTTPConnection("127.0.0.1", server.server_port, timeout=5)
                conn.request("GET", "/", headers={"Host": "127.0.0.1:8765"})
                response = conn.getresponse()
                body = response.read().decode("utf-8")
                conn.close()
            finally:
                server.shutdown()
                server.server_close()
                thread.join(timeout=3)
        self.assertEqual(response.status, 200)
        self.assertIn("ORIGINAL CONTROL", body)
        self.assertIn("ordine reciproco non documentato", body)
        self.assertIn("HTTP: due eventi stesso secondo", body)
        self.assertIn("HTTP: risultato dichiarato legacy", body)
        self.assertIn("RISCONTRO STORICO DICHIARATO", body)
        self.assertIn("verifica su dati non attestata", body)
        self.assertIn("href='/mercati/spot'", body)
        self.assertIn("href='/gpt'", body)
        self.assertEqual(len(exchange.decision_history()), 2)

    def test_rt26_04_new_microsecond_order_without_digest_sort(self):
        self.original.persist_origin()
        sha = exchange.receive(bridge.canonical(self.original.plan))
        exchange.confirm(sha)
        base = dt.datetime.now(dt.timezone.utc).replace(microsecond=100000)
        first = base.isoformat(timespec="microseconds")
        second = (base + dt.timedelta(microseconds=1)).isoformat(timespec="microseconds")
        self._write_existing_event(sha,"RIESAME","Prima azione",first)
        self._write_existing_event(sha,"RISCONTRO_DICHIARATO","Seconda azione",second)
        result = exchange.decision_history()
        self.assertEqual([row["nota"] for row in result],["Prima azione","Seconda azione"])
        self.assertFalse(exchange.uncertain_event_seconds(result))
        recent, ambiguous = exchange.latest_events(result)
        self.assertFalse(ambiguous)
        self.assertEqual(recent[0]["nota"],"Seconda azione")


    def test_generated_gpt_javascript_node_syntax_and_decision_http(self):
        """Check actual /gpt JavaScript and absence of obsolete POST handlers."""
        import http.client
        import subprocess
        import threading
        from http.server import ThreadingHTTPServer
        import serve

        self.original.persist_origin()
        sha = exchange.receive(bridge.canonical(self.original.plan))
        server = ThreadingHTTPServer(("127.0.0.1", 0), serve.Handler)
        thread = threading.Thread(target=server.serve_forever, daemon=True)
        thread.start()
        self.addCleanup(thread.join, 1)
        self.addCleanup(server.server_close)
        self.addCleanup(server.shutdown)

        def call(method, path, body=None, headers=None):
            conn = http.client.HTTPConnection("127.0.0.1", server.server_port, timeout=5)
            request_headers = {"Host": "127.0.0.1:8765"}
            request_headers.update(headers or {})
            try:
                conn.request(method, path, body=body, headers=request_headers)
                response = conn.getresponse()
                return response.status, response.read().decode("utf-8")
            finally:
                conn.close()

        status, page = call("GET", "/gpt")
        self.assertEqual(status, 200)
        self.assertNotIn("kddDecision(", page)
        self.assertNotIn("id='kdd-decision-state'", page)
        self.assertNotIn("id='kdd-decision-note'", page)
        self.assertIn("<script>", page)
        script = page.split("<script>", 1)[1].split("</script>", 1)[0]

        syntax = subprocess.run(["node", "--check"], input=script,
                                text=True, capture_output=True, timeout=10)
        self.assertEqual(syntax.returncode, 0, syntax.stderr)

        for endpoint,payload in (("/gpt/conferma",{"sha256":sha}),
                                 ("/gpt/decisione",{"sha256":sha,"stato":"RINVIATA","nota":"Synthetic"})):
            status,_=call("POST",endpoint,json.dumps(payload),
                {"X-KDD-Token":serve.TOKEN,"Content-Type":"application/json"})
            self.assertEqual(status,404)
        self.assertEqual(exchange.decision_history(),[])
        self.assertEqual(bridge.load_archive(),{})
        self.assertEqual(exchange.pending()[0],self.original.plan)

    def _chat_stage(self, proposal, *, archived=False):
        """Exact bytes sent by a chat transport, stored only in private Termux."""
        import hashlib
        raw = self._delivery(proposal) if archived else bridge.canonical(proposal) + b"\n"
        file_sha = hashlib.sha256(raw).hexdigest()
        folder = bridge.private_directory(bridge.INBOX, create=True)
        path = folder / (".chat-" + file_sha + ".json")
        path.write_bytes(raw)
        path.chmod(0o600)
        return path, file_sha, bridge.digest(proposal)

    def test_direct_chat_remote_receipt_appears_on_existing_home_without_approval(self):
        import serve
        from contextlib import redirect_stdout
        import io
        self.original.persist_origin()
        path, byte_sha, proposal_sha = self._chat_stage(self.original.plan)
        self.assertFalse(any(self.sync.iterdir()))  # FolderSync remains unused.
        consent = "PUBBLICA_VERSIONE_" + proposal_sha
        output = io.StringIO()
        with redirect_stdout(output):
            result = exchange.main([
                "ricevi-chat", "--file-sha256", byte_sha,
                "--proposta-sha256", proposal_sha,
                "--consenso-pubblicazione", consent])
        self.assertEqual(result, 0)
        self.assertIn(proposal_sha, output.getvalue())
        self.assertNotIn(self.original.plan["scenario"], output.getvalue())
        self.assertEqual(bridge.digest(exchange.pending()[0]), proposal_sha)
        self.assertEqual(bridge.load_archive(), {})
        home = serve.decision_home()
        self.assertIn(proposal_sha, home)
        self.assertIn("DOCUMENTO CORRENTE", home)
        self.assertIn("DOCUMENTO CORRENTE", exchange.render_page("TOKEN"))
        # Full existing KDD home over real local HTTP, not just a helper mock.
        import http.client
        import threading
        from http.server import ThreadingHTTPServer
        (self.sync / "cruscotto.html").write_text(
            "<html><body><h2>1 · Decisioni e posizioni</h2>"
            "<p>KDD original remains visible</p></body></html>", encoding="utf-8")
        with mock.patch.object(serve.desk, "DIR", self.sync):
            server = ThreadingHTTPServer(("127.0.0.1", 0), serve.Handler)
            thread = threading.Thread(target=server.serve_forever, daemon=True)
            thread.start()
            try:
                conn = http.client.HTTPConnection(
                    "127.0.0.1", server.server_port, timeout=5)
                conn.request("GET", "/", headers={"Host": "127.0.0.1:8765"})
                response = conn.getresponse()
                shown = response.read().decode("utf-8")
                conn.close()
            finally:
                server.shutdown()
                server.server_close()
                thread.join(timeout=3)
        self.assertEqual(response.status, 200)
        self.assertIn(proposal_sha, shown)
        self.assertIn("DOCUMENTO CORRENTE", shown)
        self.assertIn("KDD original remains visible", shown)
        self.assertEqual(exchange.receive_chat(byte_sha, proposal_sha, consent),
                         proposal_sha)  # Same pending version is idempotent.
        self.assertEqual(bridge.load_archive(), {})
        self.assertTrue(path.is_file())  # Input retained for later forensic review.

    def test_direct_chat_stops_without_consent_or_matching_two_digests(self):
        self.original.persist_origin()
        source, byte_sha, proposal_sha = self._chat_stage(self.original.plan)
        consent = "PUBBLICA_VERSIONE_" + proposal_sha
        for args in [
            (byte_sha, proposal_sha, "NO"),
            ("0"*64, proposal_sha, consent),
            (byte_sha, "0"*64, consent),
            ("../outside", proposal_sha, consent),
        ]:
            with self.subTest(args=args), self.assertRaises(bridge.BridgeError):
                exchange.receive_chat(*args)
        self.assertIsNone(exchange.pending())
        self.assertEqual(bridge.load_archive(), {})
        source.write_bytes(b'{"tampered":true}')
        with self.assertRaisesRegex(bridge.BridgeError, "digest dei byte"):
            exchange.receive_chat(byte_sha, proposal_sha, consent)
        source.unlink()
        source.symlink_to(self.original.home / "nonexistent.json")
        with self.assertRaises(bridge.BridgeError):
            exchange.receive_chat(byte_sha, proposal_sha, consent)
        source.unlink()

    def test_direct_chat_rejects_world_readable_and_unregistered_origin(self):
        path, byte_sha, proposal_sha = self._chat_stage(self.original.plan)
        consent = "PUBBLICA_VERSIONE_" + proposal_sha
        with self.assertRaises(bridge.BridgeError):
            exchange.receive_chat(byte_sha, proposal_sha, consent)
        self.assertIsNone(exchange.pending())
        self.original.persist_origin()
        path.chmod(0o644)
        with self.assertRaises(bridge.BridgeError):
            exchange.receive_chat(byte_sha, proposal_sha, consent)
        self.assertIsNone(exchange.pending())

    def test_direct_chat_advances_without_decision_and_old_replay_is_inert(self):
        self.original.persist_origin()
        a = self._candidate("CHAT-A")
        b = self._candidate("CHAT-B")
        _, bytes_a, sha_a = self._chat_stage(a)
        _, bytes_b, sha_b = self._chat_stage(b,archived=True)
        self.assertEqual(exchange.receive_chat(
            bytes_a, sha_a, "PUBBLICA_VERSIONE_" + sha_a), sha_a)
        self.assertEqual(exchange.receive_chat(
            bytes_b, sha_b, "PUBBLICA_VERSIONE_" + sha_b), sha_b)
        self.assertEqual(exchange.proposal_history(), {sha_a: a})
        self.assertEqual(exchange.receive_chat(
            bytes_a, sha_a, "PUBBLICA_VERSIONE_" + sha_a), sha_a)
        self.assertEqual(bridge.digest(exchange.pending()[0]), sha_b)
        self.assertEqual(exchange.decision_history(), [])
        self.assertEqual(bridge.load_archive(), {})

    def test_direct_chat_outbound_private_cli_and_legacy_separate(self):
        """One real KDD-origin writer, no FolderSync or patrimonial stdout."""
        import io
        from contextlib import redirect_stdout
        with mock.patch.object(bridge, "prepare", return_value=self.original.bundle):
            path, origin_sha, snapshot_sha = exchange.prepare_chat()
            self.assertEqual(origin_sha, bridge.digest(self.original.bundle))
            self.assertEqual(snapshot_sha, self.original.bundle["packet_sha256"])
            self.assertEqual(path.read_bytes(), bridge.canonical(self.original.bundle) + b"\n")
            self.assertEqual(path.stat().st_mode & 0o777, 0o600)
            self.assertFalse(any(self.sync.iterdir()))
            self.assertEqual(exchange.handle("prepara-chat", b"" ).count(str(path)), 1)
            with self.assertRaises(bridge.BridgeError):
                exchange.handle("prepara-chat", b"unexpected")
            out = io.StringIO()
            with redirect_stdout(out):
                self.assertEqual(exchange.main(["prepara-chat"]), 0)
        self.assertIn(str(path), out.getvalue())
        self.assertIn(origin_sha, out.getvalue())
        self.assertIn("NON ATTESTATO", out.getvalue())
        self.assertNotIn(self.original.bundle["packet"]["patrimonio"]["posizioni"][0]["token"], out.getvalue())
        self.assertEqual(bridge.verify_local_origin(self.original.bundle), origin_sha)
        self.assertEqual(bridge.load_archive(), {})
        self.assertFalse(any(self.sync.iterdir()))

    def test_direct_chat_outbound_http_requires_csrf_and_shares_no_drive_copy(self):
        import http.client
        import threading
        from http.server import ThreadingHTTPServer
        import serve
        server = ThreadingHTTPServer(("127.0.0.1", 0), serve.Handler)
        thread = threading.Thread(target=server.serve_forever, daemon=True)
        thread.start()
        self.addCleanup(thread.join, 1)
        self.addCleanup(server.server_close)
        self.addCleanup(server.shutdown)

        def call(method, target, body=b"", token=None):
            conn = http.client.HTTPConnection("127.0.0.1", server.server_port, timeout=5)
            headers = {"Host": "127.0.0.1:8765"}
            if token is not None:
                headers["X-KDD-Token"] = token
            conn.request(method, target, body=body, headers=headers)
            response = conn.getresponse()
            result = (response.status, response.read().decode("utf-8"))
            conn.close()
            return result

        status, page = call("GET", "/gpt")
        self.assertEqual(status, 200)
        self.assertIn("/gpt/prepara-chat", page)
        status, _ = call("POST", "/gpt/prepara-chat", token="WRONG")
        self.assertEqual(status, 403)
        status, _ = call("POST", "/gpt/prepara-chat", body=b"not-empty", token=serve.TOKEN)
        self.assertEqual(status, 422)
        with mock.patch.object(bridge, "prepare", return_value=self.original.bundle):
            status, msg = call("POST", "/gpt/prepara-chat", token=serve.TOKEN)
        self.assertEqual(status, 200, msg)
        self.assertIn("nessun invio automatico", msg)
        self.assertEqual(bridge.verify_local_origin(self.original.bundle),
                         bridge.digest(self.original.bundle))
        self.assertFalse(any(self.sync.iterdir()))
        self.assertEqual(bridge.load_archive(), {})


    def test_direct_chat_not_hidden_by_corrupt_legacy_foldersync_input(self):
        import serve
        self.original.persist_origin()
        _, file_sha, plan_sha = self._chat_stage(self.original.plan)
        self.assertEqual(exchange.receive_chat(
            file_sha, plan_sha, "PUBBLICA_VERSIONE_" + plan_sha), plan_sha)
        (self.sync / exchange.INCOMING_NAME).write_bytes(b'{"broken":')
        home = serve.decision_home()
        # The shared file was read successfully but contains malformed JSON:
        # VALIDAZIONE, never a transport EIO attributed to FolderSync.
        self.assertIn("STOP VALIDAZIONE", home)
        self.assertIn("DOCUMENTO CORRENTE", home)
        self.assertIn(plan_sha, home)
        page = exchange.render_page("SYNTHETIC")
        self.assertIn("STOP VALIDAZIONE", page)
        self.assertIn("DOCUMENTO CORRENTE", page)
        self.assertIn(plan_sha, page)
        self.assertEqual(bridge.load_archive(), {})


    def test_rt33_01_two_independent_processes_cannot_both_publish(self):
        """Real forked processes: forced overlap before rename, no mock locks."""
        import multiprocessing as mp
        import os
        import time

        self.original.persist_origin()
        a, b = self._candidate("RT33-FORK-A"), self._candidate("RT33-FORK-B")
        # Independent conflicting proposals have an indistinguishable creation time.
        b["creato_utc"] = a["creato_utc"]
        sha_a, sha_b = bridge.digest(a), bridge.digest(b)
        self.assertNotEqual(sha_a, sha_b)
        ctx = mp.get_context("fork")
        start = ctx.Event()
        out = ctx.Queue()

        def worker(raw, start_gate, results):
            # A wide, predictable race window *inside* the old unprotected
            # transaction: both old processes would see an empty inbox.
            actual_replace = os.replace

            def slow_replace(source, target):
                if Path(target).name == exchange.INCOMING_NAME:
                    time.sleep(0.35)
                return actual_replace(source, target)

            with mock.patch.object(exchange.os, "replace", side_effect=slow_replace):
                try:
                    if not start_gate.wait(timeout=8):
                        results.put(("STOP", "timeout"))
                        return
                    results.put(("PASS", exchange.receive(raw)))
                except bridge.BridgeError as exc:
                    results.put(("STOP", str(exc)))
                except BaseException as exc:
                    results.put(("ERROR", type(exc).__name__))

        children = [
            ctx.Process(target=worker, args=(bridge.canonical(plan), start, out))
            for plan in (a, b)
        ]
        try:
            for child in children:
                child.start()
            start.set()
            outcomes = [out.get(timeout=12) for _ in children]
            for child in children:
                child.join(timeout=12)
                self.assertEqual(child.exitcode, 0)
        finally:
            for child in children:
                if child.is_alive():
                    child.terminate()
                    child.join(timeout=3)
            out.close()
            out.join_thread()
        successful = [status for state, status in outcomes if state == "PASS"]
        stopped = [status for state, status in outcomes if state == "STOP"]
        self.assertEqual(len(successful), 1, outcomes)
        self.assertEqual(len(stopped), 1, outcomes)
        self.assertEqual(successful[0], bridge.digest(exchange.pending()[0]))
        self.assertIn(successful[0], {sha_a, sha_b})
        self.assertIn("cronologia", stopped[0])
        self.assertEqual(bridge.load_archive(), {})

        # No hidden overwrite, even a later caller from a separate process.
        rejected = b if successful[0] == sha_a else a
        with self.assertRaisesRegex(bridge.BridgeError, "cronologia"):
            exchange.receive(bridge.canonical(rejected))
        self.assertEqual(bridge.digest(exchange.pending()[0]), successful[0])

    def test_rt33_02_eio_from_foldersync_does_not_mask_private_home_or_gpt(self):
        import errno
        import http.client
        import threading
        from http.server import ThreadingHTTPServer
        import serve

        self.original.persist_origin()
        proposal_sha = exchange.receive(bridge.canonical(self.original.plan))
        source = self.sync / exchange.INCOMING_NAME
        source.write_bytes(bridge.canonical(self._candidate("RT33-STALE")))
        actual_lstat = Path.lstat

        def error_for_synced(path, *args, **kwargs):
            if Path(path) == source:
                raise OSError(errno.EIO, "Injected EIO on synced file")
            return actual_lstat(path, *args, **kwargs)

        with mock.patch.object(Path, "lstat", autospec=True, side_effect=error_for_synced):
            with self.assertRaisesRegex(bridge.BridgeError, "FolderSync"):
                exchange.receive_synced()
            home = serve.decision_home()
            gpt_page = exchange.render_page("SYNTHETIC")
            self.assertIn(proposal_sha, home)
            self.assertIn("DOCUMENTO CORRENTE", home)
            self.assertIn(proposal_sha, gpt_page)
            self.assertIn("DOCUMENTO CORRENTE", gpt_page)
            self.assertIn("STOP FolderSync legacy", home)
            self.assertIn("STOP FolderSync legacy", gpt_page)
            self.assertEqual(bridge.load_archive(), {})

            # Exercise the actual HTTP handler on port 0, not only helpers.
            (self.sync / "cruscotto.html").write_text(
                "<html><body><h2>1 · Decisioni e posizioni</h2>"
                "<p>Intact original home</p></body></html>", encoding="utf-8")
            with mock.patch.object(serve.desk, "DIR", self.sync):
                server = ThreadingHTTPServer(("127.0.0.1", 0), serve.Handler)
                thread = threading.Thread(target=server.serve_forever, daemon=True)
                thread.start()
                try:
                    for endpoint in ("/", "/gpt"):
                        conn = http.client.HTTPConnection(
                            "127.0.0.1", server.server_port, timeout=5)
                        conn.request("GET", endpoint,
                                     headers={"Host": "127.0.0.1:8765"})
                        response = conn.getresponse()
                        page = response.read().decode("utf-8")
                        conn.close()
                        self.assertEqual(response.status, 200, endpoint)
                        self.assertIn(proposal_sha, page)
                        self.assertIn("STOP FolderSync legacy", page)
                finally:
                    server.shutdown()
                    server.server_close()
                    thread.join(timeout=3)
        self.assertEqual(bridge.digest(exchange.pending()[0]), proposal_sha)

    def test_rt33_02_eio_from_open_or_legacy_status_is_contained(self):
        import errno
        import os
        import serve

        self.original.persist_origin()
        sha = exchange.receive(bridge.canonical(self.original.plan))
        source = self.sync / exchange.INCOMING_NAME
        source.write_bytes(bridge.canonical(self._candidate("RT33-OPEN-EIO")))
        actual_open = os.open

        def error_on_open(path, *args, **kwargs):
            if Path(path) == source:
                raise OSError(errno.EIO, "Injected open error")
            return actual_open(path, *args, **kwargs)

        with mock.patch.object(exchange.os, "open", side_effect=error_on_open):
            self.assertIn(sha, serve.decision_home())
            self.assertIn(sha, exchange.render_page("TOKEN"))
            self.assertIn("STOP FolderSync legacy", exchange.render_page("TOKEN"))

        source.unlink()
        actual_iterdir = Path.iterdir

        def error_on_listing(path, *args, **kwargs):
            if Path(path) == self.sync:
                raise OSError(errno.EIO, "Injected listing error")
            return actual_iterdir(path, *args, **kwargs)

        with mock.patch.object(Path, "iterdir", autospec=True,
                               side_effect=error_on_listing):
            page = exchange.render_page("TOKEN")
            self.assertIn(sha, page)
            self.assertIn("STOP FolderSync: archivio condiviso", page)
            self.assertIn(sha, serve.decision_home())
        self.assertEqual(bridge.load_archive(), {})


    def _rt2_private_ready(self):
        self.original.persist_origin()
        sha = exchange.receive(bridge.canonical(self.original.plan))
        private = bridge.private_directory(bridge.INBOX) / exchange.INCOMING_NAME
        self.assertTrue(private.is_file())
        self.assertEqual(bridge.digest(exchange.pending()[0]), sha)
        self.assertEqual(bridge.load_archive(), {})
        return sha, private

    def _rt2_http_gets(self):
        """Actual localhost HTTP handler with synthetic original page, no live KDD."""
        import http.client
        import threading
        from http.server import ThreadingHTTPServer
        import serve

        (self.sync / "cruscotto.html").write_text(
            "<html><body><h2>1 · Decisioni e posizioni</h2>"
            "<p>ORIGINAL-SPOT-AVAILABLE</p></body></html>", encoding="utf-8")
        with mock.patch.object(serve.desk, "DIR", self.sync):
            server = ThreadingHTTPServer(("127.0.0.1", 0), serve.Handler)
            thread = threading.Thread(target=server.serve_forever, daemon=True)
            thread.start()
            try:
                out = {}
                for endpoint in ("/", "/gpt"):
                    conn = http.client.HTTPConnection(
                        "127.0.0.1", server.server_port, timeout=5)
                    conn.request("GET", endpoint,
                                 headers={"Host": "127.0.0.1:8765"})
                    reply = conn.getresponse()
                    status, body = reply.status, reply.read().decode("utf-8")
                    conn.close()
                    self.assertEqual(status, 200, endpoint)
                    out[endpoint] = body
                self.assertIn("ORIGINAL-SPOT-AVAILABLE", out["/"])
                return out
            finally:
                server.shutdown()
                server.server_close()
                thread.join(timeout=3)

    def _rt2_assert_private_stop(self, *, http=False, foldersync=False):
        """An unreadable private file is never a legitimate None."""
        import serve
        with self.assertRaisesRegex(bridge.BridgeError, r"STOP (?:PERSISTENZA PRIVATA|DECISIONI)"):
            exchange.pending()
        home = serve.decision_home()
        gpt = exchange.render_page("SYNTHETIC")
        for ui in (home, gpt):
            self.assertTrue(
                "STOP PERSISTENZA PRIVATA" in ui or "STOP DECISIONI" in ui, ui)
            self.assertNotIn("Proposta GPT: ASSENTE", ui)
            self.assertNotIn("Nessuna proposta ricevuta", ui)
            self.assertNotIn("DOCUMENTO CORRENTE", ui)
            if foldersync:
                self.assertIn("STOP FolderSync legacy", ui)
        if http:
            for ui in self._rt2_http_gets().values():
                self.assertTrue(
                "STOP PERSISTENZA PRIVATA" in ui or "STOP DECISIONI" in ui, ui)
                self.assertNotIn("Nessuna proposta ricevuta", ui)
                if foldersync:
                    self.assertIn("STOP FolderSync legacy", ui)

    def test_rt2_a_absence_verified_with_missing_inbox_and_missing_file(self):
        import serve
        self.assertIsNone(exchange.pending())
        self.assertRegex(serve.decision_home(), r"Proposta GPT(?::| ·) ASSENTE")
        self.assertIn("Nessuna proposta ricevuta", exchange.render_page("TOKEN"))
        folder = bridge.private_directory(bridge.INBOX, create=True)
        self.assertFalse((folder / exchange.INCOMING_NAME).exists())
        self.assertIsNone(exchange.pending())
        self.assertRegex(serve.decision_home(), r"Proposta GPT(?::| ·) ASSENTE")
        self.assertIn("Nessuna proposta ricevuta", exchange.render_page("TOKEN"))
        self.assertEqual(bridge.load_archive(), {})

    def test_rt2_b_valid_proposal_same_sha_in_http_no_approval(self):
        sha, _ = self._rt2_private_ready()
        pages = self._rt2_http_gets()
        for text in pages.values():
            self.assertIn(sha, text)
            self.assertIn("DOCUMENTO CORRENTE", text)
            self.assertNotIn("STOP PERSISTENZA PRIVATA", text)
        self.assertEqual(bridge.load_archive(), {})

    def test_rt2_c_private_eio_os_open_fstat_stat_read_bytes(self):
        import errno
        import os

        sha, private = self._rt2_private_ready()
        st = private.stat()
        real_open, real_fstat = os.open, os.fstat
        real_stat, real_fdopen = os.stat, os.fdopen

        def failing_open(path, *args, **kwargs):
            if Path(path) == private:
                raise OSError(errno.EIO, "synthetic private open")
            return real_open(path, *args, **kwargs)

        def failing_fstat(fd, *args, **kwargs):
            actual = real_fstat(fd, *args, **kwargs)
            if (actual.st_ino, actual.st_dev) == (st.st_ino, st.st_dev):
                raise OSError(errno.EIO, "synthetic private fstat")
            return actual

        def failing_stat(path, *args, **kwargs):
            if Path(path) == private:
                raise OSError(errno.EIO, "synthetic private stat")
            return real_stat(path, *args, **kwargs)

        class FailingReader:
            def __init__(self, original):
                self.original = original
            def __enter__(self):
                self.original.__enter__()
                return self
            def __exit__(self, *args):
                return self.original.__exit__(*args)
            def fileno(self):
                return self.original.fileno()
            def read(self, *args):
                raise OSError(errno.EIO, "synthetic private read bytes")

        def failing_fdopen(fd, *args, **kwargs):
            file = real_fdopen(fd, *args, **kwargs)
            info = real_fstat(file.fileno())
            if (info.st_ino, info.st_dev) == (st.st_ino, st.st_dev):
                return FailingReader(file)
            return file

        for name, function in (("open", failing_open),
                               ("fstat", failing_fstat),
                               ("stat", failing_stat),
                               ("fdopen", failing_fdopen)):
            with self.subTest(fault=name), mock.patch.object(bridge.os, name,
                                                               side_effect=function):
                self._rt2_assert_private_stop(http=(name == "open"))
        self.assertEqual(bridge.digest(exchange.pending()[0]), sha)
        self.assertEqual(bridge.load_archive(), {})

    def test_rt2_c_private_inbox_directory_eio_and_inaccessible(self):
        import errno
        import os
        self._rt2_private_ready()
        folder = bridge.PRIVATE_ROOT / bridge.INBOX
        real_open = os.open
        def failing_open(path, *args, **kwargs):
            if Path(path) == folder:
                raise OSError(errno.EIO, "synthetic private directory EIO")
            return real_open(path, *args, **kwargs)
        with mock.patch.object(bridge.os, "open", side_effect=failing_open):
            self._rt2_assert_private_stop()
        mode = folder.stat().st_mode & 0o777
        try:
            folder.chmod(0o755)
            self._rt2_assert_private_stop()
        finally:
            folder.chmod(mode)

    def test_rt2_e_simultaneous_foldersync_and_private_eio(self):
        import errno
        import os
        self._rt2_private_ready()
        private = bridge.PRIVATE_ROOT / bridge.INBOX / exchange.INCOMING_NAME
        shared = self.sync / exchange.INCOMING_NAME
        shared.write_text("synthetic", encoding="utf-8")
        real_open = os.open
        def failing_open(path, *args, **kwargs):
            if Path(path) in (private, shared):
                raise OSError(errno.EIO, "synthetic transport/private EIO")
            return real_open(path, *args, **kwargs)
        with mock.patch.object(bridge.os, "open", side_effect=failing_open):
            self._rt2_assert_private_stop(http=True, foldersync=True)
        self.assertEqual(bridge.load_archive(), {})

    def test_rt2_f_corrupt_symlink_permissions_owner_inode_replacement(self):
        import os
        self._rt2_private_ready()
        private = bridge.PRIVATE_ROOT / bridge.INBOX / exchange.INCOMING_NAME
        raw = private.read_bytes()
        original = private.stat()
        original_fstat, original_stat = os.fstat, os.stat

        def put_back():
            if private.exists() or private.is_symlink():
                private.unlink()
            private.write_bytes(raw)
            private.chmod(0o600)

        try:
            private.write_bytes(b'{"bad":')
            self._rt2_assert_private_stop()
            put_back()
            private.chmod(0o644)
            self._rt2_assert_private_stop()
            put_back()
            target = self.original.home / "synthetic-target.json"
            target.write_bytes(raw)
            private.unlink()
            private.symlink_to(target)
            self._rt2_assert_private_stop()
            put_back()

            def wrong_owner(fd, *args, **kwargs):
                st = original_fstat(fd, *args, **kwargs)
                if (st.st_ino, st.st_dev) == (private.stat().st_ino, private.stat().st_dev):
                    values = list(st)
                    values[4] += 1
                    return os.stat_result(values)
                return st
            with mock.patch.object(bridge.os, "fstat", side_effect=wrong_owner):
                self._rt2_assert_private_stop()

            def wrong_inode(path, *args, **kwargs):
                st = original_stat(path, *args, **kwargs)
                if Path(path) == private:
                    values = list(st)
                    values[1] += 1
                    return os.stat_result(values)
                return st
            with mock.patch.object(bridge.os, "stat", side_effect=wrong_inode):
                self._rt2_assert_private_stop()

            real_reader = bridge.read_regular
            def vanish(path, *args, **kwargs):
                if Path(path) != private:
                    return real_reader(path, *args, **kwargs)
                private.unlink()  # disappearance BETWEEN verified lstat and open
                try:
                    return real_reader(path, *args, **kwargs)
                finally:
                    private.write_bytes(raw)
                    private.chmod(0o600)  # synthetic fixture for next HTTP read
            with mock.patch.object(bridge, "read_regular", side_effect=vanish):
                self._rt2_assert_private_stop()
            put_back()
            self.assertEqual(bridge.digest(exchange.pending()[0]),
                             bridge.digest(self.original.plan))
        finally:
            put_back()
        self.assertEqual(bridge.load_archive(), {})

    def test_rt2_e_valid_shared_input_with_private_eio_is_only_private_stop(self):
        import errno
        import os
        self._rt2_private_ready()
        shared = self.sync / exchange.INCOMING_NAME
        shared.write_bytes(bridge.canonical(self.original.plan))
        private = bridge.PRIVATE_ROOT / bridge.INBOX / exchange.INCOMING_NAME
        real_open = os.open

        def private_fault(path, *args, **kwargs):
            if Path(path) == private:
                raise OSError(errno.EIO, "private read only")
            return real_open(path, *args, **kwargs)

        with mock.patch.object(bridge.os, "open", side_effect=private_fault):
            # A valid shared packet reaches the private read; this is NOT
            # a FolderSync EIO and must not fabricate two failed channels.
            self._rt2_assert_private_stop(http=True, foldersync=False)
            for page in self._rt2_http_gets().values():
                self.assertNotIn("STOP FolderSync legacy", page)
        self.assertEqual(bridge.load_archive(), {})

    def test_rt2_f_transient_eio_does_not_claim_absence_then_recovers(self):
        import errno
        import os
        sha, private = self._rt2_private_ready()
        real_open = os.open
        attempts = [0]
        def one_failure(path, *args, **kwargs):
            if Path(path) == private and attempts[0] == 0:
                attempts[0] += 1
                raise OSError(errno.EIO, "transient synthetic EIO")
            return real_open(path, *args, **kwargs)
        with mock.patch.object(bridge.os, "open", side_effect=one_failure):
            with self.assertRaisesRegex(bridge.BridgeError, "STOP PERSISTENZA PRIVATA"):
                exchange.pending()
            self.assertEqual(bridge.digest(exchange.pending()[0]), sha)
        self.assertEqual(bridge.load_archive(), {})

    def test_rt2_h_interprocess_incompatible_versions_still_serialized(self):
        # Independent processes and forced scheduling window: previous RT33-01
        # adversarial test must remain green on this exact HEAD.
        self.test_rt33_01_two_independent_processes_cannot_both_publish()


    def test_rt33_rt3_d1_missing_event_directory_is_genuinely_empty(self):
        self.original.persist_origin()
        a = self._candidate("RT3-NO-EVENT")
        sha = exchange.receive(bridge.canonical(a))
        self.assertEqual(exchange.decision_history(), [])
        self.assertEqual(exchange.confirm(sha)["stato"], "INSERITO")
        self.assertEqual(len(bridge.load_archive()), 1)

    def test_rt33_rt3_d1_eio_stat_hides_prior_rinvio_without_guard(self):
        """3.14 Path.exists may mask EIO, but prior human decision must not vanish."""
        import errno
        import os
        self.original.persist_origin()
        a = self._candidate("RT3-D1-A")
        b = self._candidate("RT3-D1-B")
        sha = exchange.receive(bridge.canonical(a))
        payload = bridge.canonical({"sha256": sha, "stato": "RINVIATA",
                                    "nota": "Rinviata prima del guasto eventi"})
        self.assertEqual(exchange.record_decision(payload), "INSERITO")
        folder = bridge.PRIVATE_ROOT / bridge.INBOX / exchange.DECISION_EVENTS
        actual_stat = os.stat
        def eio_stat(path, *args, **kwargs):
            if Path(path) == folder:
                raise OSError(errno.EIO, "EIO synthetic event metadata")
            return actual_stat(path, *args, **kwargs)

        with mock.patch.object(exchange.os, "stat", side_effect=eio_stat):
            for action in (lambda: exchange.confirm(sha),
                           lambda: exchange.record_decision(payload)):
                with self.assertRaisesRegex(bridge.BridgeError,
                                            "STOP ARCHIVIO DECISIONI"):
                    action()
            self.assertEqual(exchange.receive(self._delivery(b)),bridge.digest(b))
        self.assertEqual(bridge.load_archive(), {})
        self.assertEqual(bridge.digest(exchange.pending()[0]), bridge.digest(b))
        self.assertEqual(len(exchange.decision_history()), 1)

    def test_rt33_rt3_d1_event_directory_open_fstat_and_iter_eio(self):
        import errno
        import os
        self.original.persist_origin()
        sha = exchange.receive(bridge.canonical(self.original.plan))
        exchange.record_decision(bridge.canonical(
            {"sha256":sha, "stato":"RIFIUTATA", "nota":"Stop storico"}))
        folder = bridge.PRIVATE_ROOT / bridge.INBOX / exchange.DECISION_EVENTS
        actual_open, actual_fstat = os.open, os.fstat
        actual_iterdir = Path.iterdir
        directory_inode = folder.stat()

        def bad_open(path, *args, **kwargs):
            if Path(path) == folder:
                raise OSError(errno.EIO, "EIO event directory open")
            return actual_open(path, *args, **kwargs)
        def bad_fstat(fd, *args, **kwargs):
            current = actual_fstat(fd, *args, **kwargs)
            if (current.st_dev, current.st_ino) == (directory_inode.st_dev,
                                                      directory_inode.st_ino):
                raise OSError(errno.EIO, "EIO event directory fstat")
            return current
        def bad_iter(path, *args, **kwargs):
            if Path(path) == folder:
                raise OSError(errno.EIO, "EIO event directory enumeration")
            return actual_iterdir(path, *args, **kwargs)

        for method, fault in (("open", bad_open), ("fstat", bad_fstat)):
            with self.subTest(method=method), mock.patch.object(
                    exchange.os, method, side_effect=fault):
                with self.assertRaisesRegex(bridge.BridgeError, "STOP ARCHIVIO DECISIONI"):
                    exchange.confirm(sha)
        with mock.patch.object(Path, "iterdir", autospec=True, side_effect=bad_iter):
            with self.assertRaisesRegex(bridge.BridgeError, "STOP ARCHIVIO DECISIONI"):
                exchange.confirm(sha)
        self.assertEqual(bridge.load_archive(), {})

    def test_rt33_rt3_d2_stat_eio_cannot_replace_undecided_a_with_b(self):
        import errno
        import os
        self.original.persist_origin()
        a, b = self._candidate("RT3-D2-A"), self._candidate("RT3-D2-B")
        sha = exchange.receive(bridge.canonical(a))
        final = bridge.PRIVATE_ROOT / bridge.INBOX / exchange.INCOMING_NAME
        before = final.read_bytes()
        real_stat = os.stat
        def bad_stat(path, *args, **kwargs):
            if Path(path) == final:
                raise OSError(errno.EIO, "EIO proposal stat")
            return real_stat(path, *args, **kwargs)
        with mock.patch.object(exchange.os, "stat", side_effect=bad_stat):
            with self.assertRaises(bridge.BridgeError):
                exchange.receive(bridge.canonical(b))
        self.assertEqual(final.read_bytes(), before)
        self.assertEqual(bridge.digest(exchange.pending()[0]), sha)
        self.assertEqual(bridge.load_archive(), {})

    def test_rt33_rt3_d2_lstat_eio_symlink_and_stale_replay(self):
        import errno
        import os
        self.original.persist_origin()
        a, b = self._candidate("RT3-D2-LSTA"), self._candidate("RT3-D2-LSTB")
        sha = exchange.receive(bridge.canonical(a))
        final = bridge.PRIVATE_ROOT / bridge.INBOX / exchange.INCOMING_NAME
        before = final.read_bytes()
        real_lstat = os.lstat
        def bad_lstat(path, *args, **kwargs):
            if Path(path) == final:
                raise OSError(errno.EIO, "EIO proposal lstat")
            return real_lstat(path, *args, **kwargs)
        with mock.patch.object(exchange.os, "lstat", side_effect=bad_lstat):
            with self.assertRaises(bridge.BridgeError):
                exchange.receive(self._delivery(b))
        self.assertEqual(final.read_bytes(), before)
        final.unlink()
        target = self.original.home / "RT3-target.json"
        target.write_bytes(before)
        final.symlink_to(target)
        with self.assertRaises(bridge.BridgeError):
            exchange.receive(self._delivery(b))
        final.unlink()
        final.write_bytes(before)
        final.chmod(0o600)
        self.assertEqual(exchange.record_decision(bridge.canonical(
            {"sha256":sha, "stato":"RINVIATA", "nota":"Decisione esplicita"})), "INSERITO")
        self.assertEqual(exchange.receive(self._delivery(b)), bridge.digest(b))
        self.assertEqual(exchange.receive(bridge.canonical(a)),sha)
        self.assertEqual(exchange.pending()[0],b)
        self.assertEqual(bridge.load_archive(), {})

    def test_rt33_rt3_d3_root_eio_visible_with_valid_private_pending(self):
        import errno
        import os
        import serve
        self.original.persist_origin()
        sha = exchange.receive(bridge.canonical(self.original.plan))
        root = self.sync
        real_lstat = Path.lstat
        def broken(path, *args, **kwargs):
            if Path(path) == root:
                raise OSError(errno.EIO, "FolderSync root EIO")
            return real_lstat(path, *args, **kwargs)
        # Mock the exact Path API used by receive_synced across Python 3.12/3.14:
        # its internal os.stat/os.lstat dispatch is platform-dependent.
        with mock.patch.object(Path, "lstat", autospec=True, side_effect=broken):
            with self.assertRaisesRegex(bridge.BridgeError, "FolderSync"):
                exchange.receive_synced()
            for page in (serve.decision_home(), exchange.render_page("TOKEN")):
                self.assertIn("STOP FolderSync", page)
                self.assertIn(sha, page)
                self.assertNotIn("STOP PERSISTENZA PRIVATA", page)
        self.assertEqual(bridge.digest(exchange.pending()[0]), sha)

    def test_rt33_rt3_d3_source_eio_is_not_absence(self):
        import errno
        import os
        import serve
        self.original.persist_origin()
        sha = exchange.receive(bridge.canonical(self.original.plan))
        source = self.sync / exchange.INCOMING_NAME
        source.write_bytes(bridge.canonical(self.original.plan))
        real_stat, real_lstat = os.stat, os.lstat

        def stat_fault(path, *args, **kwargs):
            if Path(path) == source:
                raise OSError(errno.EIO, "source stat EIO")
            return real_stat(path, *args, **kwargs)
        def lstat_fault(path, *args, **kwargs):
            if Path(path) == source:
                raise OSError(errno.EIO, "source lstat EIO")
            return real_lstat(path, *args, **kwargs)
        with mock.patch.object(exchange.os, "stat", side_effect=stat_fault), (
                mock.patch.object(exchange.os, "lstat", side_effect=lstat_fault)):
            with self.assertRaisesRegex(bridge.BridgeError, "FolderSync"):
                exchange.receive_synced()
            for page in (serve.decision_home(), exchange.render_page("TOKEN")):
                self.assertIn("STOP FolderSync", page)
                self.assertIn(sha, page)
        source.unlink()
        self.assertIsNone(exchange.receive_synced())
        with mock.patch.object(exchange, "EXCHANGE_ROOT", self.original.home / "not-created"):
            self.assertIsNone(exchange.receive_synced())
        self.assertEqual(bridge.load_archive(), {})

    def test_rt33_rt3_record_decision_target_eio_must_not_be_absence(self):
        import errno
        import os
        self.original.persist_origin()
        sha = exchange.receive(bridge.canonical(self.original.plan))
        folder = bridge.PRIVATE_ROOT / bridge.INBOX / exchange.DECISION_EVENTS
        actual_stat, actual_lstat = os.stat, os.lstat
        def bad_stat(path, *args, **kwargs):
            if Path(path).parent == folder and Path(path).suffix == ".json":
                raise OSError(errno.EIO, "event collision stat EIO")
            return actual_stat(path, *args, **kwargs)
        def bad_lstat(path, *args, **kwargs):
            if Path(path).parent == folder and Path(path).suffix == ".json":
                raise OSError(errno.EIO, "event collision lstat EIO")
            return actual_lstat(path, *args, **kwargs)
        payload = bridge.canonical({"sha256":sha, "stato":"RINVIATA",
                                    "nota":"No silent collision"})
        with mock.patch.object(exchange.os, "stat", side_effect=bad_stat), (
                mock.patch.object(exchange.os, "lstat", side_effect=bad_lstat)):
            with self.assertRaises(bridge.BridgeError):
                exchange.record_decision(payload)
        # Write-ahead witness survived the failed destination check:
        # the transaction is uncertain and cannot become an empty history.
        with self.assertRaisesRegex(exchange.DecisionContinuityError,
                                    "STOP DECISIONI"):
            exchange.decision_history()
        self.assertEqual(bridge.load_archive(), {})

    def test_rt33_rt3_race_two_processes_and_author_chain_still_safe(self):
        self.test_rt33_01_two_independent_processes_cannot_both_publish()


    def test_rt33_rt3_approved_archive_eio_does_not_erase_prior_chain(self):
        import errno
        import os
        self.original.persist_origin()
        a = self._candidate("RT3-APROVED-A")
        sha_a = exchange.receive(bridge.canonical(a))
        self.assertEqual(exchange.confirm(sha_a)["stato"], "INSERITO")
        private_file = bridge.PRIVATE_ROOT / bridge.INBOX / exchange.INCOMING_NAME
        private_file.unlink()  # Synthetic no-current-inbox, approval still exists.
        folder = bridge.PRIVATE_ROOT / bridge.ARCHIVE
        real_stat = os.stat
        def error(path, *args, **kwargs):
            if Path(path) == folder:
                raise OSError(errno.EIO, "Archive metadata EIO")
            return real_stat(path, *args, **kwargs)
        b = self._candidate("RT3-APROVED-B", parent=None)
        with mock.patch.object(exchange.os, "stat", side_effect=error):
            with self.assertRaisesRegex(bridge.BridgeError, "STOP ARCHIVIO APPROVAZIONI"):
                exchange._checked_approvals()
            self.assertEqual(exchange.receive(self._delivery(b)),bridge.digest(b))
        self.assertEqual(exchange.pending()[0],b)
        self.assertEqual(set(bridge.load_archive()), {sha_a})

    def test_rt33_rt3_decision_error_is_visible_not_503_in_http(self):
        import errno
        import os
        self.original.persist_origin()
        sha = exchange.receive(bridge.canonical(self.original.plan))
        exchange.record_decision(bridge.canonical(
            {"sha256": sha, "stato": "RINVIATA", "nota": "D1 HTTP"}))
        folder = bridge.PRIVATE_ROOT / bridge.INBOX / exchange.DECISION_EVENTS
        real_stat = os.stat
        def fail(path, *args, **kwargs):
            if Path(path) == folder:
                raise OSError(errno.EIO, "Decision archive EIO")
            return real_stat(path, *args, **kwargs)
        with mock.patch.object(exchange.os, "stat", side_effect=fail):
            pages = self._rt2_http_gets()
            self.assertIn("STOP DECISIONI", pages["/"])
            self.assertIn("STOP DECISIONI STORICHE", pages["/gpt"])
            self.assertIn("DOCUMENTO CORRENTE",pages["/gpt"])
            for content in pages.values():
                self.assertNotIn("APPROVATA · ARCHIVIO", content)
                self.assertNotIn("Confermo questa versione nel KDD</button>", content)
        self.assertEqual(bridge.load_archive(), {})

    def test_rt33_rt3_receive_replace_then_exception_is_uncertain(self):
        import errno
        import os
        self.original.persist_origin()
        raw = bridge.canonical(self._candidate("RT3-REPLACE-UNCERTAIN"))
        real_replace = os.replace
        def replace_then_error(source, target):
            real_replace(source, target)
            if Path(target).name == exchange.INCOMING_NAME:
                raise OSError(errno.EIO, "simulated kernel error after replace")
        with mock.patch.object(exchange.os, "replace", side_effect=replace_then_error):
            with self.assertRaises(bridge.PublicationUncertain):
                exchange.receive(raw)
        sha = bridge.digest(bridge.strict_json(raw))
        self.assertEqual(bridge.digest(exchange.pending()[0]), sha)
        self.assertEqual(bridge.load_archive(), {})
        self.assertEqual(exchange.receive(raw), sha)

    def test_rt33_rt3_receive_directory_fsync_uncertain_then_durable_retry(self):
        import errno
        self.original.persist_origin()
        raw = bridge.canonical(self._candidate("RT3-FSYNC-UNCERTAIN"))
        original_sync = bridge._sync_dir
        folder = bridge.PRIVATE_ROOT / bridge.INBOX
        attempts = [0]
        def fail_once(directory):
            if Path(directory) == folder and attempts[0] == 0:
                attempts[0] += 1
                raise OSError(errno.EIO, "simulated fsync directory failure")
            return original_sync(directory)
        with mock.patch.object(bridge, "_sync_dir", side_effect=fail_once):
            with self.assertRaises(bridge.PublicationUncertain):
                exchange.receive(raw)
            self.assertEqual(exchange.receive(raw), bridge.digest(bridge.strict_json(raw)))
        self.assertEqual(attempts[0], 1)
        self.assertEqual(bridge.load_archive(), {})

    def test_rt33_rt3_event_after_rename_fsync_is_uncertain_no_duplicate(self):
        import errno
        self.original.persist_origin()
        sha = exchange.receive(bridge.canonical(self.original.plan))
        payload = bridge.canonical({"sha256": sha, "stato": "RINVIATA",
                                    "nota": "Evento incerto: non duplicare"})
        folder = bridge.PRIVATE_ROOT / bridge.INBOX / exchange.DECISION_EVENTS
        real_sync = bridge._sync_dir
        def fail(directory):
            if Path(directory) == folder:
                raise OSError(errno.EIO, "simulated event fsync failure")
            return real_sync(directory)
        with mock.patch.object(bridge, "_sync_dir", side_effect=fail):
            with self.assertRaises(bridge.PublicationUncertain):
                exchange.record_decision(payload)
        self.assertEqual(len(exchange.decision_history()), 1)
        with self.assertRaises(bridge.BridgeError):
            exchange.record_decision(payload)
        with self.assertRaises(bridge.BridgeError):
            exchange.confirm(sha)
        self.assertEqual(bridge.load_archive(), {})

    def test_rt33_rt3_event_after_rename_exception_is_uncertain(self):
        import errno
        import os
        self.original.persist_origin()
        sha = exchange.receive(bridge.canonical(self.original.plan))
        payload = bridge.canonical({"sha256": sha, "stato": "RIFIUTATA",
                                    "nota": "Evento rinominato ma incerto"})
        actual_rename = os.rename
        folder = bridge.PRIVATE_ROOT / bridge.INBOX / exchange.DECISION_EVENTS
        def rename_then_error(source, target):
            actual_rename(source, target)
            if Path(target).parent == folder and Path(target).suffix == ".json":
                raise OSError(errno.EIO, "kernel error after rename")
        with mock.patch.object(exchange.os, "rename", side_effect=rename_then_error):
            with self.assertRaises(bridge.PublicationUncertain):
                exchange.record_decision(payload)
        self.assertEqual(len(exchange.decision_history()), 1)
        with self.assertRaises(bridge.BridgeError):
            exchange.record_decision(payload)
        self.assertEqual(bridge.load_archive(), {})


    def test_rt33_rt3_d2_second_identity_check_stops_toctou(self):
        import os
        self.original.persist_origin()
        a, b = self._candidate("RT3-TOCTOU-A"), self._candidate("RT3-TOCTOU-B")
        sha_a = exchange.receive(bridge.canonical(a))
        exchange.record_decision(bridge.canonical(
            {"sha256":sha_a, "stato":"RINVIATA", "nota":"Successor allowed"}))
        final = bridge.PRIVATE_ROOT / bridge.INBOX / exchange.INCOMING_NAME
        original_bytes = final.read_bytes()
        real_identity = exchange._private_file_identity
        counts = [0]

        def non_cooperative_replacement(path):
            counts[0] += 1
            if counts[0] == 2:
                another = final.with_name(".rt3-synthetic-external.tmp")
                another.write_bytes(original_bytes)
                another.chmod(0o600)
                os.replace(another, final)  # new inode, same bytes
            return real_identity(path)

        with mock.patch.object(exchange, "_private_file_identity",
                               side_effect=non_cooperative_replacement):
            with self.assertRaisesRegex(bridge.BridgeError, "mutata"):
                exchange.receive(self._delivery(b))
        self.assertEqual(counts[0], 2)
        self.assertEqual(final.read_bytes(), original_bytes)
        self.assertEqual(bridge.digest(exchange.pending()[0]), sha_a)
        self.assertEqual(bridge.load_archive(), {})


    def _rt4_fork_confirm(self, sha):
        import multiprocessing as mp
        ctx = mp.get_context("fork")
        out = ctx.Queue()
        def worker():
            try:
                exchange.confirm(sha)
                out.put(("SUCCESS", ""))
            except bridge.BridgeError as exc:
                out.put(("STOP", str(exc)))
        proc = ctx.Process(target=worker)
        proc.start()
        try:
            state, detail = out.get(timeout=10)
            proc.join(timeout=10)
            self.assertEqual(proc.exitcode, 0)
            return state, detail
        finally:
            if proc.is_alive():
                proc.terminate()
                proc.join(timeout=3)
            out.close()
            out.join_thread()

    def _rt4_lost_event_history(self, state):
        self.original.persist_origin()
        a = self._candidate("RT4-A-" + state)
        sha = exchange.receive(bridge.canonical(a))
        exchange.record_decision(bridge.canonical({
            "sha256": sha, "stato": state, "nota": "Scelta autore prima di perdita"}))
        folder = bridge.PRIVATE_ROOT / bridge.INBOX / exchange.DECISION_EVENTS
        saved = folder.with_name("decision_events_hidden_rt4")
        folder.rename(saved)  # real directory disappearance, not a patch
        result, message = self._rt4_fork_confirm(sha)
        self.assertEqual(result, "STOP", message)
        self.assertIn("STOP DECISIONI", message)
        self.assertEqual(bridge.load_archive(), {})
        folder.mkdir(mode=0o700)  # apparently clean but missing the history
        result, message = self._rt4_fork_confirm(sha)
        self.assertEqual(result, "STOP", message)
        self.assertIn("STOP DECISIONI", message)
        self.assertEqual(bridge.load_archive(), {})

    def test_rt4_d1_rinviata_history_removed_restart_must_stop(self):
        self._rt4_lost_event_history("RINVIATA")

    def test_rt4_d1_rifiutata_history_removed_restart_must_stop(self):
        self._rt4_lost_event_history("RIFIUTATA")

    def test_rt4_d1_approved_archive_removed_then_empty_must_stop(self):
        self.original.persist_origin()
        a = self._candidate("RT4-APPROVED-A")
        sha = exchange.receive(bridge.canonical(a))
        self.assertEqual(exchange.confirm(sha)["stato"], "INSERITO")
        # Synthetic next-session state: completed approval no longer occupies
        # the incoming slot, so only historical continuity can block B.
        (bridge.PRIVATE_ROOT / bridge.INBOX / exchange.INCOMING_NAME).unlink()
        original = bridge.PRIVATE_ROOT / bridge.ARCHIVE
        original.rename(original.with_name("approvals_hidden_rt4"))
        with self.assertRaisesRegex(bridge.BridgeError, "STOP DECISIONI"):
            exchange._checked_approvals()
        original.mkdir(mode=0o700)
        with self.assertRaisesRegex(bridge.BridgeError, "STOP DECISIONI"):
            exchange.record_decision(bridge.canonical({
                "sha256": sha, "stato":"RIESAME", "nota":"Non consentire perdita"}))

    def test_rt4_d1_deleted_witness_and_history_still_detected_by_anchor(self):
        import shutil
        self.original.persist_origin()
        a = self._candidate("RT4-DOUBLE-DELETE")
        sha = exchange.receive(bridge.canonical(a))
        exchange.record_decision(bridge.canonical({
            "sha256":sha, "stato":"RINVIATA", "nota":"Doppia cancellazione"}))
        eventdir = bridge.PRIVATE_ROOT / bridge.INBOX / exchange.DECISION_EVENTS
        shutil.rmtree(eventdir)
        for f in (bridge.PRIVATE_ROOT / exchange._WITNESSES).glob("e-*.json"):
            f.unlink()
        with self.assertRaisesRegex(bridge.BridgeError, "STOP DECISIONI"):
            exchange.confirm(sha)
        self.assertEqual(bridge.load_archive(), {})

    def test_rt4_d1_fresh_enrolled_reboot_and_transient_failure(self):
        import errno
        import os
        self.assertEqual(exchange.decision_history(), [])
        self.assertEqual(exchange._checked_approvals(), {})
        self.original.persist_origin()
        sha = exchange.receive(bridge.canonical(self.original.plan))
        root = bridge.PRIVATE_ROOT
        real_open = os.open
        enrollment = root / exchange._ENROLLMENT
        def fault(path, *args, **kwargs):
            if Path(path) == enrollment:
                raise OSError(errno.EIO, "Transient enrollment EIO")
            return real_open(path, *args, **kwargs)
        with mock.patch.object(exchange.os, "open", side_effect=fault):
            with self.assertRaisesRegex(bridge.BridgeError, "STOP DECISIONI"):
                exchange.confirm(sha)
        self.assertEqual(exchange.confirm(sha)["stato"], "INSERITO")
        self.assertEqual(exchange._checked_approvals().keys(), {sha})
        with self.assertRaises(bridge.BridgeError):
            exchange.initialize_decision_continuity(
                mode="NEW", acknowledgement="INIZIALIZZO_NUOVO_STORICO")

    def test_rt4_d1_legacy_requires_explicit_reconciliation(self):
        self.original.persist_origin()
        a = self._candidate("RT4-LEGACY-A")
        sha = exchange.receive(bridge.canonical(a))
        exchange.record_decision(bridge.canonical({
            "sha256":sha, "stato":"RINVIATA", "nota":"Legacy evidence"}))
        root = bridge.PRIVATE_ROOT
        (root / exchange._ENROLLMENT).rename(root / "saved-enrollment.old")
        (root / exchange._WITNESSES).rename(root / "saved-witnesses.old")
        with self.assertRaisesRegex(bridge.BridgeError, "STOP DECISIONI"):
            exchange.confirm(sha)
        with self.assertRaisesRegex(bridge.BridgeError, "STOP DECISIONI"):
            exchange.initialize_decision_continuity(
                mode="NEW", acknowledgement="INIZIALIZZO_NUOVO_STORICO")
        with self.assertRaisesRegex(bridge.BridgeError, "STOP DECISIONI"):
            exchange.initialize_decision_continuity(
                mode="RECONCILE",
                acknowledgement="RICONCILIO_STORICO_PRECEDENTE",
                expected_sha256="0"*64)
        # Only after an *independent* evidence check in a test fixture:
        expected = exchange._continuity_snapshot(
            exchange._history_unchecked(), exchange._approvals_unchecked())
        result = exchange.initialize_decision_continuity(
            mode="RECONCILE", acknowledgement="RICONCILIO_STORICO_PRECEDENTE",
            expected_sha256=expected)
        self.assertEqual(result["eventi"], 1)
        with self.assertRaises(bridge.BridgeError):
            exchange.confirm(sha)
        self.assertEqual(bridge.load_archive(), {})

    def test_rt4_d3_valid_foldersync_private_outbox_eio_is_private_domain(self):
        import errno
        import os
        self.original.persist_origin()
        shared = self.sync / exchange.INCOMING_NAME
        shared.write_bytes(bridge.canonical(self.original.plan))
        outbox = bridge.PRIVATE_ROOT / bridge.OUTBOX
        real_open = os.open
        def fault(path, *args, **kwargs):
            if Path(path) == outbox:
                raise OSError(errno.EIO, "Synthetic outbox EIO")
            return real_open(path, *args, **kwargs)
        with mock.patch.object(exchange.os, "open", side_effect=fault):
            with self.assertRaises(bridge.BridgeError) as caught:
                exchange.receive_synced()
            self.assertEqual(getattr(caught.exception, "domain", None), "private")
            pages = self._rt2_http_gets()
            for body in pages.values():
                self.assertIn("STOP PERSISTENZA PRIVATA", body)
                self.assertNotIn("STOP FolderSync legacy", body)
                self.assertNotIn("Proposta GPT: ASSENTE", body)
        self.assertEqual(bridge.load_archive(), {})

    def test_rt4_d3_valid_shared_origin_missing_bad_mode_corrupt_is_private(self):
        import shutil
        self.original.persist_origin()
        (self.sync / exchange.INCOMING_NAME).write_bytes(
            bridge.canonical(self.original.plan))
        outbox = bridge.PRIVATE_ROOT / bridge.OUTBOX
        source = outbox / (bridge.digest(self.original.bundle) + ".json")
        for fault in ("mode", "corrupt", "absent"):
            with self.subTest(fault=fault):
                if fault == "mode":
                    source.chmod(0o644)
                elif fault == "corrupt":
                    source.chmod(0o600)
                    source.write_bytes(b'{"broken":')
                else:
                    shutil.rmtree(outbox)
                try:
                    with self.assertRaises(bridge.BridgeError) as caught:
                        exchange.receive_synced()
                    self.assertEqual(getattr(caught.exception, "domain", None), "private")
                    html = exchange.render_page("TEST")
                    self.assertIn("STOP PERSISTENZA PRIVATA", html)
                    self.assertNotIn("STOP FolderSync legacy", html)
                finally:
                    outbox.mkdir(mode=0o700, exist_ok=True)
                    source.write_bytes(bridge.canonical(self.original.bundle) + b"\n")
                    source.chmod(0o600)
        self.assertEqual(bridge.load_archive(), {})

    def test_rt4_d3_separate_and_joint_errors_typed_no_fake_absence(self):
        import errno
        import os
        self.original.persist_origin()
        sha = exchange.receive(bridge.canonical(self.original.plan))
        source = self.sync / exchange.INCOMING_NAME
        source.write_bytes(bridge.canonical(self.original.plan))
        outbox = bridge.PRIVATE_ROOT / bridge.OUTBOX
        real_open = os.open
        def faults(path, *args, **kwargs):
            if Path(path) in (source, outbox):
                raise OSError(errno.EIO, "Synthetic FS/private EIO")
            return real_open(path, *args, **kwargs)
        with mock.patch.object(exchange.os, "open", side_effect=faults):
            pages = self._rt2_http_gets()
            for content in pages.values():
                self.assertIn("STOP FolderSync legacy", content)
                self.assertIn("STOP PERSISTENZA PRIVATA", content)
                self.assertNotIn("DOCUMENTO CORRENTE", content)
        self.assertEqual(bridge.load_archive(), {})

        def only_folder(path, *args, **kwargs):
            if Path(path) == source:
                raise OSError(errno.EIO, "Shared EIO")
            return real_open(path, *args, **kwargs)
        with mock.patch.object(exchange.os, "open", side_effect=only_folder):
            pages = self._rt2_http_gets()
            for content in pages.values():
                self.assertIn("STOP FolderSync legacy", content)
                self.assertIn(sha, content)
                self.assertIn("DOCUMENTO CORRENTE", content)
                self.assertNotIn("STOP PERSISTENZA PRIVATA", content)

    def test_rt4_d3_valid_folder_invalid_json_is_validation_domain(self):
        self.original.persist_origin()
        (self.sync / exchange.INCOMING_NAME).write_bytes(b'{invalid')
        with self.assertRaises(bridge.BridgeError) as caught:
            exchange.receive_synced()
        self.assertEqual(getattr(caught.exception, "domain", None), "validation")
        pages = self._rt2_http_gets()
        for content in pages.values():
            self.assertIn("STOP VALIDAZIONE", content)
            self.assertNotIn("STOP FolderSync legacy", content)
        self.assertEqual(bridge.load_archive(), {})

    def test_rt4_h_interprocess_lock_and_uncertain_commit_regressions(self):
        self.test_rt33_01_two_independent_processes_cannot_both_publish()


    def test_rt4_d1_enrollment_missing_is_not_a_new_install(self):
        self.original.persist_origin()
        a = self._candidate("RT4-ALL-PROOFS-LOST")
        sha = exchange.receive(bridge.canonical(a))
        exchange.record_decision(bridge.canonical({
            "sha256":sha, "stato":"RINVIATA", "nota":"Mancano prove"}))
        import shutil
        root = bridge.PRIVATE_ROOT
        (root / exchange._ENROLLMENT).unlink()
        shutil.rmtree(root / exchange._WITNESSES)
        shutil.rmtree(root / bridge.INBOX / exchange.DECISION_EVENTS)
        with self.assertRaisesRegex(exchange.DecisionContinuityError,
                                    "STOP DECISIONI"):
            exchange.confirm(sha)
        with self.assertRaisesRegex(exchange.DecisionContinuityError,
                                    "STOP DECISIONI"):
            exchange._checked_approvals()
        b=self._candidate("RT4-LOST-B")
        self.assertEqual(exchange.receive(self._delivery(b)),bridge.digest(b))
        self.assertEqual(exchange.pending()[0],b)
        self.assertEqual(bridge.load_archive(), {})

    def test_rt4_d1_unfinished_witness_transaction_stops_authority(self):
        import errno
        import os
        self.original.persist_origin()
        sha = exchange.receive(bridge.canonical(self.original.plan))
        marker = bridge.PRIVATE_ROOT / exchange._ENROLLMENT
        real_replace = os.replace
        payload = bridge.canonical({"sha256": sha, "stato":"RINVIATA",
                                    "nota":"Riserva prima di commit"})
        def replace_then_error(source, target):
            real_replace(source, target)
            if Path(target) == marker:
                raise OSError(errno.EIO, "Synthetic EIO after enrollment replace")
        with mock.patch.object(exchange.os, "replace", side_effect=replace_then_error):
            with self.assertRaises(bridge.PublicationUncertain):
                exchange.record_decision(payload)
        with self.assertRaisesRegex(exchange.DecisionContinuityError,
                                    "STOP DECISIONI"):
            exchange.confirm(sha)
        self.assertEqual(bridge.load_archive(), {})

    def test_rt4_d1_committed_approval_reloaded_in_fork(self):
        self.original.persist_origin()
        sha = exchange.receive(bridge.canonical(self.original.plan))
        self.assertEqual(exchange.confirm(sha)["stato"], "INSERITO")
        status, detail = self._rt4_fork_confirm(sha)
        self.assertEqual(status, "SUCCESS", detail)  # idempotent, no new order
        self.assertEqual(set(exchange._checked_approvals()), {sha})


    # RT5-D1-F1: all below are synthetic-only isolated filesystem tests.
    def _rt5_approve(self):
        self.original.persist_origin()
        sha = exchange.receive(bridge.canonical(self.original.plan))
        self.assertEqual(exchange.confirm(sha)["stato"], "INSERITO")
        approved = exchange._checked_approvals()[sha]
        self.assertEqual(approved["versione_sha256"], sha)
        self.assertNotEqual(bridge.digest(approved), sha)
        root = bridge.PRIVATE_ROOT
        proof = bridge.strict_json((root / exchange._WITNESSES /
                                   ("a-" + sha + ".json")).read_bytes())
        anchor = bridge.strict_json((root / exchange._ENROLLMENT).read_bytes())
        self.assertEqual(proof["record"], approved)
        self.assertEqual(proof["record_sha256"], bridge.digest(approved))
        self.assertEqual(anchor["schema"], exchange._ENROLLMENT_SCHEMA)
        self.assertEqual(anchor["approvals"],
                         [{"versione_sha256": sha,
                           "record_sha256": bridge.digest(approved)}])
        return sha, bridge.PRIVATE_ROOT / bridge.ARCHIVE / (sha + ".json"), approved

    def _rt5_save(self, file, value):
        file.write_bytes(bridge.canonical(value) + bytes([10]))

    def test_rt5_a_full_record_metadata_differential(self):
        sha, file, original = self._rt5_approve()
        changes = (
            ("approvato_utc", "1999-01-01T00:00:00+00:00"),
            ("snapshot_id", "0"*64),
            ("nessun_ordine", False),
            ("esecuzione", "ESEGUITA"),
            ("consenso", "IGNOTO"),
            ("versione_sha256", "0"*64),
            ("proposta", {"schema": "fake"}),
            ("extra", "new"),
            ("approvato_utc", 17),
            ("nessun_ordine", 1),
            ("esecuzione", None),
        )
        try:
            for key, value in changes:
                with self.subTest(key=key, value=value):
                    changed = copy.deepcopy(original)
                    changed[key] = value
                    self._rt5_save(file, changed)
                    with self.assertRaisesRegex(bridge.BridgeError, "STOP DECISIONI"):
                        exchange._checked_approvals()
                    self.assertIn("STOP", bridge.approved_html())
                    self._rt5_save(file, original)
                    self.assertEqual(exchange._checked_approvals()[sha], original)
            for key in original:
                with self.subTest(missing=key):
                    changed = copy.deepcopy(original)
                    del changed[key]
                    self._rt5_save(file, changed)
                    with self.assertRaisesRegex(bridge.BridgeError, "STOP DECISIONI"):
                        exchange._checked_approvals()
                    self._rt5_save(file, original)
        finally:
            self._rt5_save(file, original)

    def test_rt5_b_all_http_and_direct_consumers_fail_closed(self):
        import serve
        sha, file, original = self._rt5_approve()
        self.assertIn("GPT approvata", bridge.approved_html())
        self.assertIn("DOCUMENTO CORRENTE", serve.decision_home())
        changed = copy.deepcopy(original)
        changed["approvato_utc"] = "1999-01-01T00:00:00+00:00"
        self._rt5_save(file, changed)
        try:
            for page in (bridge.approved_html(), serve.decision_home(),
                         serve.with_controls("<html><body><h2>1 · Decisioni e posizioni</h2>"
                                             "<p>SPOT-ALIVE</p></body></html>"),
                         exchange.render_page("synthetic")):
                self.assertNotIn("Proposta patrimoniale GPT approvata", page)
                self.assertNotIn("APPROVATA · ARCHIVIO", page)
                self.assertIn("STOP", page)
            http = self._rt2_http_gets()
            for endpoint, body in http.items():
                self.assertIn("STOP", body, endpoint)
                self.assertNotIn("Proposta patrimoniale GPT approvata", body, endpoint)
                self.assertNotIn("APPROVATA · ARCHIVIO", body, endpoint)
            self.assertIn("ORIGINAL-SPOT-AVAILABLE", http["/"])
            self.assertIn("href='/mercati/spot'", http["/"])
            with self.assertRaisesRegex(bridge.BridgeError, "STOP DECISIONI"):
                exchange.confirm(sha)
        finally:
            self._rt5_save(file, original)
        self.assertIn("DOCUMENTO CORRENTE", serve.decision_home())

    def test_rt5_c_archive_witness_enrollment_corruption_and_loss(self):
        sha, file, original = self._rt5_approve()
        root = bridge.PRIVATE_ROOT
        witness = root / exchange._WITNESSES / ("a-" + sha + ".json")
        enrollment = root / exchange._ENROLLMENT
        for name, path in (("approval", file), ("witness", witness),
                           ("enrollment", enrollment)):
            backup = path.read_bytes()
            for variant in ("corrupt", "delete", "mode"):
                with self.subTest(path=name, variant=variant):
                    if variant == "corrupt":
                        path.write_bytes(b'{"tampered":true}' + bytes([10]))
                    elif variant == "delete":
                        path.unlink()
                    else:
                        path.chmod(0o644)
                    try:
                        with self.assertRaisesRegex(bridge.BridgeError, "STOP DECISIONI"):
                            exchange._checked_approvals()
                    finally:
                        path.write_bytes(backup)
                        path.chmod(0o600)
                    self.assertIn(sha, exchange._checked_approvals())
        # Modify both witness and archived record coherently while leaving
        # the durable enrollment hash untouched; this MUST STILL FAIL.
        e = bridge.strict_json(enrollment.read_bytes())
        proof = bridge.strict_json(witness.read_bytes())
        changed = copy.deepcopy(original)
        changed["approvato_utc"] = "1999-01-01T00:00:00+00:00"
        proof["record"] = changed
        proof["record_sha256"] = bridge.digest(changed)
        try:
            self._rt5_save(file, changed)
            self._rt5_save(witness, proof)
            with self.assertRaisesRegex(bridge.BridgeError, "STOP DECISIONI"):
                exchange._checked_approvals()
            self.assertEqual(bridge.strict_json(enrollment.read_bytes()), e)
        finally:
            self._rt5_save(file, original)
            proof["record"] = original
            proof["record_sha256"] = bridge.digest(original)
            self._rt5_save(witness, proof)
        self.assertIn(sha, exchange._checked_approvals())

    def test_rt5_c_replaced_archive_inode_stays_unattested(self):
        import os
        sha, file, original = self._rt5_approve()
        replacement = file.with_name(".rt5-synthetic-substitution")
        altered = copy.deepcopy(original)
        altered["approvato_utc"] = "2001-01-01T00:00:00+00:00"
        try:
            self._rt5_save(replacement, altered)
            replacement.chmod(0o600)
            os.replace(replacement, file)
            with self.assertRaisesRegex(bridge.BridgeError, "STOP DECISIONI"):
                exchange._checked_approvals()
        finally:
            replacement.unlink(missing_ok=True)
            self._rt5_save(file, original)
        self.assertIn(sha, exchange._checked_approvals())

    def test_rt5_d_pre_rename_uncertain_recovery_is_not_approved(self):
        import errno
        import os
        self.original.persist_origin()
        sha = exchange.receive(bridge.canonical(self.original.plan))
        actual_rename = os.rename
        failed = [False]
        def fault(source, destination):
            if (Path(destination).parent.name == bridge.ARCHIVE
                    and Path(destination).name == sha + ".json"):
                failed[0] = True
                raise OSError(errno.EIO, "archive before rename")
            return actual_rename(source, destination)
        with mock.patch.object(bridge.os, "rename", side_effect=fault):
            with self.assertRaises(bridge.PublicationUncertain):
                exchange.confirm(sha)
        self.assertTrue(failed[0])
        with self.assertRaisesRegex(bridge.BridgeError, "STOP DECISIONI"):
            exchange._checked_approvals()
        self.assertEqual(bridge.reconcile_archive(), ["NON_PUBBLICATO"])
        # The original write-ahead witness remains forensic evidence: there
        # can be no automatic retry or invented successful publication.
        with self.assertRaisesRegex(bridge.BridgeError, "STOP DECISIONI"):
            exchange.confirm(sha)
        self.assertEqual(bridge.load_archive(), {})

    def test_rt5_d_before_witness_failure_does_not_publish(self):
        import errno
        self.original.persist_origin()
        sha = exchange.receive(bridge.canonical(self.original.plan))
        with mock.patch.object(exchange, "_write_witness",
                               side_effect=OSError(errno.EIO, "before witness")):
            with self.assertRaises(OSError):
                exchange.confirm(sha)
        self.assertEqual(bridge.load_archive(), {})
        self.assertEqual(exchange._checked_approvals(), {})
        self.assertEqual(exchange.confirm(sha)["stato"], "INSERITO")
        self.assertEqual(exchange.confirm(sha)["stato"], "GIA_PRESENTE")
        self.assertEqual(len(exchange._checked_approvals()), 1)

    def test_rt5_d_after_witness_before_commit_stops_with_evidence(self):
        import errno
        self.original.persist_origin()
        sha = exchange.receive(bridge.canonical(self.original.plan))
        with mock.patch.object(bridge, "_exclusive_json_locked",
                               side_effect=OSError(errno.EIO, "before commit")):
            with self.assertRaises(OSError):
                exchange.confirm(sha)
        self.assertEqual(bridge.load_archive(), {})
        proof = bridge.PRIVATE_ROOT / exchange._WITNESSES / ("a-" + sha + ".json")
        self.assertTrue(proof.is_file())
        self.assertIn("record_sha256", bridge.strict_json(proof.read_bytes()))
        for action in (lambda: exchange._checked_approvals(), lambda: exchange.confirm(sha)):
            with self.assertRaisesRegex(bridge.BridgeError, "STOP DECISIONI"):
                action()

    def test_rt5_d_after_witness_fsync_uncertain_stops(self):
        import errno
        self.original.persist_origin()
        sha = exchange.receive(bridge.canonical(self.original.plan))
        actual_sync = bridge._sync_dir
        def fault(folder):
            if Path(folder).name == exchange._WITNESSES:
                raise OSError(errno.EIO, "post witness fsync")
            return actual_sync(folder)
        with mock.patch.object(bridge, "_sync_dir", side_effect=fault):
            with self.assertRaises(bridge.PublicationUncertain):
                exchange.confirm(sha)
        self.assertEqual(bridge.load_archive(), {})
        with self.assertRaisesRegex(bridge.BridgeError, "STOP DECISIONI"):
            exchange._checked_approvals()

    def test_rt5_d_after_archive_rename_uncertain_explicit_recovery(self):
        import errno
        self.original.persist_origin()
        sha = exchange.receive(bridge.canonical(self.original.plan))
        actual_sync = bridge._sync_dir
        archive_syncs = [0]
        def fault(folder):
            if Path(folder).name == bridge.ARCHIVE:
                archive_syncs[0] += 1
                # First fsync persists the journal; second follows rename.
                if archive_syncs[0] == 2:
                    raise OSError(errno.EIO, "after archive rename before dir fsync")
            return actual_sync(folder)
        with mock.patch.object(bridge, "_sync_dir", side_effect=fault):
            with self.assertRaises(bridge.PublicationUncertain):
                exchange.confirm(sha)
        self.assertEqual(archive_syncs[0], 2)
        with self.assertRaisesRegex(bridge.BridgeError, "STOP DECISIONI"):
            exchange._checked_approvals()
        self.assertEqual(bridge.reconcile_archive(), ["PUBBLICATO_CONFERMATO"])
        doc = exchange._checked_approvals()[sha]
        when = doc["approvato_utc"]
        self.assertEqual(exchange.confirm(sha)["stato"], "GIA_PRESENTE")
        self.assertEqual(exchange._checked_approvals()[sha]["approvato_utc"], when)
        self.assertEqual(len(bridge.load_archive()), 1)

    def test_rt5_unenrolled_legacy_preview_is_explicitly_not_approved(self):
        sha, file, original = self._rt5_approve()
        root = bridge.PRIVATE_ROOT
        (root / exchange._ENROLLMENT).rename(root / "rt5-enrollment-held-for-audit")
        (root / exchange._WITNESSES).rename(root / "rt5-witnesses-held-for-audit")
        with self.assertRaisesRegex(bridge.BridgeError, "STOP DECISIONI"):
            exchange._checked_approvals()
        preview = bridge.approved_html()
        self.assertIn("Archivio non verificabile: STOP", preview)
        self.assertIn("Anteprima GPT storica NON CERTIFICATA", preview)
        self.assertIn("MANTENERE", preview)  # Untrusted historical prose.
        self.assertNotIn("Proposta patrimoniale GPT approvata", preview)
        import serve
        operational = serve.with_controls(
            "<html><body><h2>1 · Decisioni e posizioni</h2>"
            "<p>SPOT-PREVIEW-ALIVE</p></body></html>")
        self.assertIn("STOP", operational)
        self.assertNotIn("Proposta patrimoniale GPT approvata", operational)
        self.assertIn("SPOT-PREVIEW-ALIVE", operational)

    def test_rt5_e_legacy_id_only_cannot_auto_attest(self):
        sha, file, original = self._rt5_approve()
        root = bridge.PRIVATE_ROOT
        witness = root / exchange._WITNESSES / ("a-" + sha + ".json")
        enrollment = root / exchange._ENROLLMENT
        old = bridge.strict_json(enrollment.read_bytes())
        old["schema"] = "kdd_decision_enrollment_v001"
        old["approvals"] = [sha]
        self._rt5_save(enrollment, old)
        old_proof = {"schema": "kdd_decision_witness_v001",
                     "kind": "a", "sha": sha, "record": {"versione_sha256": sha}}
        self._rt5_save(witness, old_proof)
        with self.assertRaisesRegex(bridge.BridgeError, "STOP DECISIONI"):
            exchange._checked_approvals()
        with self.assertRaisesRegex(bridge.BridgeError, "STOP DECISIONI"):
            exchange.initialize_decision_continuity(
                mode="NEW", acknowledgement="INIZIALIZZO_NUOVO_STORICO")
        with self.assertRaisesRegex(bridge.BridgeError, "STOP DECISIONI"):
            exchange.initialize_decision_continuity(
                mode="RECONCILE", acknowledgement="RICONCILIO_STORICO_PRECEDENTE",
                expected_sha256="0"*64)
        # Synthetic evidence removed from original names only for an EXPLICIT
        # independently attested reconciliation test, never auto migration.
        enrollment.rename(root / "old-enrollment-forensic")
        (root / exchange._WITNESSES).rename(root / "old-witnesses-forensic")
        expected = exchange._continuity_snapshot([], {sha: original})
        with self.assertRaisesRegex(bridge.BridgeError, "STOP DECISIONI"):
            exchange.initialize_decision_continuity(
                mode="RECONCILE", acknowledgement="RICONCILIO_STORICO_PRECEDENTE",
                expected_sha256=expected)
        with self.assertRaisesRegex(bridge.BridgeError, "STOP DECISIONI"):
            exchange.initialize_decision_continuity(
                mode="RECONCILE", acknowledgement="RICONCILIO_STORICO_PRECEDENTE",
                expected_sha256=expected, verified_approval_hashes={sha: "0"*64})
        result = exchange.initialize_decision_continuity(
            mode="RECONCILE", acknowledgement="RICONCILIO_STORICO_PRECEDENTE",
            expected_sha256=expected,
            verified_approval_hashes={sha: bridge.digest(original)})
        self.assertEqual(result["approvazioni"], 1)
        self.assertEqual(exchange._checked_approvals()[sha], original)

    def test_rt5_d_enrollment_replace_uncertain_preserves_staging_or_stop(self):
        import errno
        import os
        self.original.persist_origin()
        sha = exchange.receive(bridge.canonical(self.original.plan))
        root = bridge.PRIVATE_ROOT
        target = root / exchange._ENROLLMENT
        original = os.replace
        def fault(source, destination):
            original(source, destination)
            if Path(destination) == target:
                raise OSError(errno.EIO, "post replace uncertainty")
        with mock.patch.object(exchange.os, "replace", side_effect=fault):
            with self.assertRaises(bridge.PublicationUncertain):
                exchange.confirm(sha)
        self.assertEqual(bridge.load_archive(), {})
        with self.assertRaisesRegex(bridge.BridgeError, "STOP DECISIONI"):
            exchange._checked_approvals()
        self.assertTrue((root / exchange._ENROLLMENT).exists())



    def test_rt6_f1_pre_replace_eio_staging_survives_and_blocks_restart(self):
        """Real enrollment writer: pre-rename EIO must not hide its .tmp intent."""
        import errno
        import os
        self.original.persist_origin()
        sha = exchange.receive(bridge.canonical(self.original.plan))
        root = bridge.PRIVATE_ROOT
        enrollment = root / exchange._ENROLLMENT
        initial = enrollment.read_bytes()
        self.assertEqual(list(root.glob(".decision-enrollment-*.tmp")), [])
        real_replace = os.replace
        interrupted = []

        def before_replace(source, destination):
            if Path(destination) == enrollment:
                interrupted.append((Path(source), Path(destination)))
                self.assertTrue(Path(source).is_file())
                raise OSError(errno.EIO, "RT6 EIO before enrollment replace")
            return real_replace(source, destination)

        with mock.patch.object(exchange.os, "replace", side_effect=before_replace):
            with self.assertRaisesRegex(bridge.PublicationUncertain,
                                        "PUBBLICAZIONE_INCERTA"):
                exchange.confirm(sha)

        self.assertEqual(len(interrupted), 1)
        stages = list(root.glob(".decision-enrollment-*.tmp"))
        self.assertEqual(len(stages), 1)
        self.assertEqual(stages[0], interrupted[0][0])
        self.assertTrue(stages[0].stat().st_size > 0)
        self.assertEqual(enrollment.read_bytes(), initial)
        self.assertEqual(bridge.load_archive(), {})
        # The real verifier MUST detect the existing, unread journal stage.
        with self.assertRaisesRegex(exchange.DecisionContinuityError,
                                    "STOP DECISIONI"):
            exchange._checked_approvals()
        with self.assertRaisesRegex(exchange.DecisionContinuityError,
                                    "STOP DECISIONI"):
            exchange.confirm(sha)
        # A new process also reads the persisted .tmp and fails closed.
        status, detail = self._rt4_fork_confirm(sha)
        self.assertEqual(status, "STOP", detail)
        self.assertIn("STOP DECISIONI", detail)
        self.assertTrue(stages[0].is_file())  # no automatic cleanup

    def test_rt6_f1_pristine_enrollment_without_staging_still_works(self):
        """A clean synthetic install retains its ordinary decision path."""
        root = bridge.PRIVATE_ROOT
        self.assertEqual(list(root.glob(".decision-enrollment-*.tmp")), [])
        self.assertEqual(exchange._checked_approvals(), {})
        self.original.persist_origin()
        sha = exchange.receive(bridge.canonical(self.original.plan))
        self.assertEqual(exchange.confirm(sha)["stato"], "INSERITO")
        self.assertEqual(exchange.confirm(sha)["stato"], "GIA_PRESENTE")
        self.assertEqual(set(exchange._checked_approvals()), {sha})
        self.assertEqual(list(root.glob(".decision-enrollment-*.tmp")), [])


if __name__ == "__main__":
    unittest.main()
