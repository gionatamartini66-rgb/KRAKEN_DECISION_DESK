"""KDD-27 G2: authentic export/recovery time-of-check races, synthetic IO.

No Android, Drive, FolderSync, real holdings or private API. Original
scripts.kdd_drive_exchange, scripts.kdd_bridge_g2 and GPT retriever are run
in an isolated synthetic fixture. RED before precommit fix is intentional.
"""
from __future__ import annotations

import copy
import datetime as dt
import tempfile
from pathlib import Path
import unittest
from unittest import mock

from scripts import kdd_drive_exchange as exchange
from scripts import kdd_bridge_g2 as bridge
from scripts import kdd_drive_index as index
from scripts import kdd_gpt_drive_retriever as retriever
from scripts import test_kdd_bridge_g2 as source_fixture
from scripts import test_kdd_gpt_drive_retriever as retrieval_fixture

UTC=dt.timezone.utc


class ExportCommitRaceTests(unittest.TestCase):
    def setUp(self):
        fixture=source_fixture.BridgeG2Tests(
            "test_01_real_original_producer_retains_all_rows_and_eur_provenance")
        fixture.setUp()
        self.addCleanup(fixture.doCleanups)
        self.fixture=fixture
        self.bundle=fixture.bundle
        self.T=source_fixture.T
        self.folder=Path(tempfile.mkdtemp(prefix="kdd27-export-",dir=fixture.home))
        patch=mock.patch.object(exchange,"EXCHANGE_ROOT",self.folder)
        patch.start()
        self.addCleanup(patch.stop)
        self.real_read=bridge.read_context

    def _read_at(self,when):
        return lambda bundle,**kwargs: self.real_read(
            bundle,now=kwargs.get("now") or when[0])

    def _names(self):
        raw=bridge.canonical(self.bundle)+b"\n"
        dossier,manifest,_=index.publication(self.bundle,raw)
        return dossier,manifest

    def test_red_time_expired_after_dossier_rename_must_not_publish_index(self):
        """On the original HEAD: index published after base TTL expired."""
        watch=[self.T]
        dossier,index_name=self._names()
        publisher=exchange._publish_export_file
        def step(root,name,raw,**kwargs):
            publisher(root,name,raw,**kwargs)
            if name==dossier:
                watch[0]=self.T+dt.timedelta(seconds=1801)
        with mock.patch.object(bridge,"prepare",return_value=self.bundle), \
             mock.patch.object(bridge,"read_context",side_effect=self._read_at(watch)), \
             mock.patch.object(exchange,"_publish_export_file",side_effect=step):
            try:
                exchange.prepare_export(require_recent=True)
            except bridge.BridgeError:
                pass
        self.assertTrue((self.folder/dossier).is_file())
        self.assertFalse((self.folder/index_name).exists(),
                         "An expired snapshot was committed to FolderSync")

    def test_red_stale_pending_journal_must_not_commit_index_after_retry(self):
        """Interrupted after dossier; at retry source is 1801s old."""
        watch=[self.T]
        dossier,index_name=self._names()
        original=exchange._publish_export_file
        def interrupt(root,name,raw,**kwargs):
            if name==index_name:
                raise KeyboardInterrupt("fixture simulated crash after dossier")
            return original(root,name,raw,**kwargs)
        with mock.patch.object(bridge,"prepare",return_value=self.bundle), \
             mock.patch.object(bridge,"read_context",side_effect=self._read_at(watch)), \
             mock.patch.object(exchange,"_publish_export_file",side_effect=interrupt):
            with self.assertRaises(KeyboardInterrupt):
                exchange.prepare_export(require_recent=True)
        self.assertTrue((self.folder/dossier).exists())
        self.assertFalse((self.folder/index_name).exists())
        watch[0]=self.T+dt.timedelta(seconds=1801)
        with mock.patch.object(bridge,"prepare",
                               side_effect=bridge.BridgeError("Synthetic B unavailable")) as new_prepare, \
             mock.patch.object(bridge,"read_context",side_effect=self._read_at(watch)):
            with self.assertRaises(bridge.BridgeError):
                exchange.prepare_export(require_recent=True)
            # RECOVERY-04 releases the old journal and does attempt the
            # current request, even when this fixture supplies no new B.
            new_prepare.assert_called_once()
        self.assertFalse((self.folder/index_name).exists(),
                         "Retry committed an expired publication before checking age")
        journal=bridge.PRIVATE_ROOT/"drive-export"
        self.assertFalse((journal/exchange._PENDING_EXPORT).exists())
        archived=journal/"rejected"/(bridge.digest(self.bundle)+".json")
        self.assertTrue(archived.is_file())
        self.assertEqual(bridge.strict_json(archived.read_bytes()),
                         {"dossier_sha256":bridge.digest(self.bundle)})
        self.assertEqual(bridge.verify_local_origin(self.bundle),
                         bridge.digest(self.bundle))
        # A rejected journal is retained privately, but no longer blocks the
        # next authorized transaction. A synthetic test clock returns to T.
        watch[0]=self.T
        with mock.patch.object(bridge,"prepare",return_value=self.bundle), \
             mock.patch.object(bridge,"read_context",side_effect=self._read_at(watch)):
            self.assertEqual(exchange.prepare_export(require_recent=True),dossier)
        self.assertTrue((self.folder/index_name).is_file())
        self.assertEqual(archived.read_bytes(),
                         bridge.canonical({"dossier_sha256":bridge.digest(self.bundle)})+b"\n")

    def test_original_gpt_recovers_actual_previous_export_with_later_orphan(self):
        """Real writer emits both files; failed newer writer exposes only dossier."""
        watch=[self.T]
        with mock.patch.object(bridge,"prepare",return_value=self.bundle), \
             mock.patch.object(bridge,"read_context",side_effect=self._read_at(watch)):
            old_name=exchange.prepare_export(require_recent=True)
        old_raw=bridge.canonical(self.bundle)+b"\n"
        old_d,old_idx,_=index.publication(self.bundle,old_raw)
        self.assertEqual(old_name,old_d)
        self.assertTrue((self.folder/old_idx).is_file())

        later=self.T+dt.timedelta(seconds=1)
        newer=bridge.prepare(self.fixture.fixture.root,now=later,_fixture=True)
        new_raw=bridge.canonical(newer)+b"\n"
        new_d,new_idx,_=index.publication(newer,new_raw)
        self.assertNotEqual(new_d,old_d)
        writer=exchange._publish_export_file
        watch[0]=later
        def expire_after_dossier(root,name,raw,**kwargs):
            outcome=writer(root,name,raw,**kwargs)
            if name==new_d:
                watch[0]=self.T+dt.timedelta(seconds=1801)
            return outcome
        with mock.patch.object(bridge,"prepare",return_value=newer), \
             mock.patch.object(bridge,"read_context",side_effect=self._read_at(watch)), \
             mock.patch.object(exchange,"_publish_export_file",side_effect=expire_after_dossier):
            with self.assertRaises(exchange.ExportGateRejected):
                exchange.prepare_export(require_recent=True)
        self.assertTrue((self.folder/new_d).is_file())
        self.assertFalse((self.folder/new_idx).exists())

        # Drive-shaped inventory of the EXACT bytes written by real producer.
        files=[]
        blobs={}
        old_index_id=None
        old_dossier_id=None
        for i,path in enumerate(sorted(self.folder.glob("kdd_handoff*json"))):
            raw=path.read_bytes()
            file_id="actual-"+str(i)
            files.append(retrieval_fixture.file_metadata(path.name,file_id,raw))
            blobs[file_id]=raw
            if path.name==old_idx:
                old_index_id=file_id
            if path.name==old_d:
                old_dossier_id=file_id
        self.assertIsNotNone(old_index_id)
        self.assertIsNotNone(old_dossier_id)
        driver=retrieval_fixture.FakeDrive(retrieval_fixture.pages_from(files),blobs)
        got=retriever.kdd_get_latest_verified_dossier(
            driver,retrieval_fixture.FOLDER,now=later)
        self.assertEqual(got["stato"],retriever.RECOVERED)
        self.assertEqual(got["file_id"],old_dossier_id)
        self.assertEqual(driver.downloads,[old_index_id,old_dossier_id])

    def _fresh_rebuilt_bundle(self,when):
        """Create B from original synthetic KDD producer, not copied handoff."""
        source=self.fixture.fixture
        stamp=when.isoformat()
        source.portfolio["data_ora_saldo_privato_utc"]=stamp
        source.portfolio["fonte_quantita"]="Kraken BalanceEx API privata SOLA LETTURA, "+stamp
        source.snapshot["rilevazione_utc"]=stamp
        source.report["rilevazione_utc"]=stamp
        source.dossier["kraken_istantanea_utc"]=stamp
        source.dump()
        bundle=bridge.prepare(source.root,now=when,_fixture=True)
        result=self.real_read(bundle,now=when)
        self.assertEqual(result["mercato"]["stato"],"RECENTE")
        self.assertEqual(result["saldo"]["stato"],"RECENTE")
        return bundle

    def _crash_A_after_dossier(self):
        """Verified immutable A original and visible orphan, missing index."""
        dossier,index_name=self._names()
        writer=exchange._publish_export_file
        def crash(root,name,raw,**kwargs):
            if name==index_name:
                raise KeyboardInterrupt("RECOVERY04 synthetic crash after A dossier")
            return writer(root,name,raw,**kwargs)
        clock=[self.T]
        with mock.patch.object(bridge,"prepare",return_value=self.bundle), \
             mock.patch.object(bridge,"read_context",side_effect=self._read_at(clock)), \
             mock.patch.object(exchange,"_publish_export_file",side_effect=crash):
            with self.assertRaises(KeyboardInterrupt):
                exchange.prepare_export(require_recent=True)
        self.assertTrue((self.folder/dossier).is_file())
        self.assertFalse((self.folder/index_name).exists())
        return dossier,index_name

    def test_recovery04_stale_pending_A_does_not_block_fresh_B_in_same_call(self):
        """RED: A crash and 31m stale must not turn independent fresh B partial."""
        a_d,a_i=self._crash_A_after_dossier()
        a_bytes=(self.folder/a_d).read_bytes()
        when=self.T+dt.timedelta(seconds=1861)
        B=self._fresh_rebuilt_bundle(when)
        b_raw=bridge.canonical(B)+b"\n"
        b_d,b_i,_=index.publication(B,b_raw)
        self.assertNotEqual(a_d,b_d)
        checks=[]
        def b_frozen_gate(actual,*_):
            checks.append(bridge.digest(actual))
            if bridge.digest(actual)!=bridge.digest(B):
                raise bridge.BridgeError("RECOVERY04 identity drift")
        clock=[when]
        with mock.patch.object(bridge,"prepare",return_value=B) as producer, \
             mock.patch.object(bridge,"read_context",side_effect=self._read_at(clock)):
            got=exchange.prepare_export(require_recent=True,precommit=b_frozen_gate)
        self.assertEqual(got,b_d)
        producer.assert_called_once()
        self.assertGreaterEqual(len(checks),2)
        self.assertEqual(set(checks),{bridge.digest(B)})
        self.assertTrue((self.folder/b_d).is_file())
        self.assertTrue((self.folder/b_i).is_file())
        self.assertFalse((self.folder/a_i).exists())
        self.assertEqual((self.folder/a_d).read_bytes(),a_bytes)
        journal=bridge.PRIVATE_ROOT/"drive-export"
        archived=journal/"rejected"/(bridge.digest(self.bundle)+".json")
        self.assertEqual(archived.read_bytes(),
                         bridge.canonical({"dossier_sha256":bridge.digest(self.bundle)})+b"\n")
        self.assertFalse((journal/exchange._PENDING_EXPORT).exists())
        self.assertEqual(bridge.verify_local_origin(self.bundle),bridge.digest(self.bundle))
        self.assertEqual(bridge.verify_local_origin(B),bridge.digest(B))
        # The real Drive consumer reads the exact bytes from the real writer.
        files=[]
        blobs={}
        selected={}
        for i,path in enumerate(sorted(self.folder.glob("kdd_handoff*json"))):
            fid="recovery04-"+str(i)
            files.append(retrieval_fixture.file_metadata(path.name,fid,path.read_bytes()))
            blobs[fid]=path.read_bytes()
            selected[path.name]=fid
        drive=retrieval_fixture.FakeDrive(retrieval_fixture.pages_from(files),blobs)
        answer=retriever.kdd_get_latest_verified_dossier(
            drive,retrieval_fixture.FOLDER,now=when)
        self.assertEqual(answer["stato"],retriever.RECOVERED)
        self.assertEqual(answer["file_id"],selected[b_d])
        self.assertEqual(drive.downloads,[selected[b_i],selected[b_d]])

    def test_recovery04_corrupt_pending_is_never_quarantined_to_admit_B(self):
        """Malformed recovery journal is blocking, even when B would be fresh."""
        a_d,a_i=self._crash_A_after_dossier()
        journal=bridge.PRIVATE_ROOT/"drive-export"
        pending=journal/exchange._PENDING_EXPORT
        corrupt=bridge.canonical({"dossier_sha256":"f"*64})+b"\n"
        pending.write_bytes(corrupt)
        when=self.T+dt.timedelta(seconds=1861)
        fresh=self._fresh_rebuilt_bundle(when)
        raw=bridge.canonical(fresh)+b"\n"
        b_d,b_i,_=index.publication(fresh,raw)
        clock=[when]
        with mock.patch.object(bridge,"prepare",return_value=fresh) as producer, \
             mock.patch.object(bridge,"read_context",side_effect=self._read_at(clock)):
            with self.assertRaises(bridge.BridgeError):
                exchange.prepare_export(require_recent=True)
        producer.assert_not_called()
        self.assertEqual(pending.read_bytes(),corrupt)
        self.assertFalse((self.folder/a_i).exists())
        self.assertFalse((self.folder/b_i).exists())
        self.assertFalse((self.folder/b_d).exists())
        self.assertFalse((journal/"rejected").exists())
        self.assertEqual(bridge.verify_local_origin(self.bundle),
                         bridge.digest(self.bundle))

    def test_recovery04_fresh_pending_A_with_foreign_B_identity_blocks(self):
        """No silent quarantine or replacement of a *fresh* A on B mismatch."""
        a_d,a_i=self._crash_A_after_dossier()
        pending=bridge.PRIVATE_ROOT/"drive-export"/exchange._PENDING_EXPORT
        saved=pending.read_bytes()
        later=self.T+dt.timedelta(seconds=1)
        B=self._fresh_rebuilt_bundle(later)
        raw=bridge.canonical(B)+b"\n"
        b_d,b_i,_=index.publication(B,raw)
        clock=[later]
        def require_B(actual,*_):
            if bridge.digest(actual)!=bridge.digest(B):
                raise bridge.BridgeError("RECOVERY04 foreign frozen snapshot")
        with mock.patch.object(bridge,"prepare",return_value=B) as producer, \
             mock.patch.object(bridge,"read_context",side_effect=self._read_at(clock)):
            with self.assertRaises(exchange.ExportGateRejected):
                exchange.prepare_export(require_recent=True,precommit=require_B)
        producer.assert_not_called()
        self.assertEqual(pending.read_bytes(),saved)
        self.assertFalse((self.folder/a_i).exists())
        self.assertFalse((self.folder/b_i).exists())
        self.assertFalse((self.folder/b_d).exists())
        self.assertFalse((bridge.PRIVATE_ROOT/"drive-export"/"rejected").exists())

    def test_recovery04_verified_stale_A_cannot_publish_also_stale_B(self):
        """Old A may retire; B is still subject to the exact fresh-source gate."""
        a_d,a_i=self._crash_A_after_dossier()
        # B was created later than A, but now it too has expired.
        b_built_at=self.T+dt.timedelta(seconds=1000)
        B=self._fresh_rebuilt_bundle(b_built_at)
        b_raw=bridge.canonical(B)+b"\n"
        b_d,b_i,_=index.publication(B,b_raw)
        clock=[b_built_at+dt.timedelta(seconds=1861)]
        with mock.patch.object(bridge,"prepare",return_value=B) as producer, \
             mock.patch.object(bridge,"read_context",side_effect=self._read_at(clock)):
            with self.assertRaises(bridge.BridgeError):
                exchange.prepare_export(require_recent=True)
        producer.assert_called_once()
        journal=bridge.PRIVATE_ROOT/"drive-export"
        self.assertFalse((journal/exchange._PENDING_EXPORT).exists())
        self.assertTrue((journal/"rejected"/(bridge.digest(self.bundle)+".json")).exists())
        self.assertTrue((self.folder/a_d).exists())
        self.assertFalse((self.folder/a_i).exists())
        self.assertFalse((self.folder/b_i).exists())
        self.assertFalse((self.folder/b_d).exists())
        self.assertEqual(bridge.verify_local_origin(B),bridge.digest(B))

    def test_recovery04_crash_after_archiving_A_can_recover_B_next_time(self):
        """After valid A quarantine, a crash before B creation preserves progress."""
        a_d,a_i=self._crash_A_after_dossier()
        when=self.T+dt.timedelta(seconds=1861)
        B=self._fresh_rebuilt_bundle(when)
        b_raw=bridge.canonical(B)+b"\n"
        b_d,b_i,_=index.publication(B,b_raw)
        clock=[when]
        with mock.patch.object(bridge,"prepare",
                               side_effect=KeyboardInterrupt("after A quarantined")), \
             mock.patch.object(bridge,"read_context",side_effect=self._read_at(clock)):
            with self.assertRaises(KeyboardInterrupt):
                exchange.prepare_export(require_recent=True)
        journal=bridge.PRIVATE_ROOT/"drive-export"
        archived=journal/"rejected"/(bridge.digest(self.bundle)+".json")
        self.assertTrue(archived.exists())
        original_journal=archived.read_bytes()
        self.assertFalse((journal/exchange._PENDING_EXPORT).exists())
        with mock.patch.object(bridge,"prepare",return_value=B), \
             mock.patch.object(bridge,"read_context",side_effect=self._read_at(clock)):
            self.assertEqual(exchange.prepare_export(require_recent=True),b_d)
        self.assertTrue((self.folder/b_d).is_file())
        self.assertTrue((self.folder/b_i).is_file())
        self.assertTrue((self.folder/a_d).is_file())
        self.assertFalse((self.folder/a_i).exists())
        self.assertEqual(archived.read_bytes(),original_journal)

    def test_recovery04_A_expires_during_retry_and_fresh_B_still_commits(self):
        """A can cross 1800s BETWEEN initial pending read and commit gate."""
        a_d,a_i=self._crash_A_after_dossier()
        later=self.T+dt.timedelta(seconds=1801)
        B=self._fresh_rebuilt_bundle(later)
        raw=bridge.canonical(B)+b"\n"
        b_d,b_i,_=index.publication(B,raw)
        clock=[self.T+dt.timedelta(seconds=1799)]
        moved=[False]
        def advance_after_A_first_check(bundle,**kwargs):
            value=self.real_read(bundle,now=kwargs.get("now") or clock[0])
            if bridge.digest(bundle)==bridge.digest(self.bundle) and not moved[0]:
                self.assertEqual(value["mercato"]["stato"],"RECENTE")
                moved[0]=True
                clock[0]=later
            return value
        def require_B(bundle,*_):
            if bridge.digest(bundle)!=bridge.digest(B):
                raise bridge.BridgeError("RECOVERY04 foreign B identity")
        with mock.patch.object(bridge,"prepare",return_value=B) as producer, \
             mock.patch.object(bridge,"read_context",side_effect=advance_after_A_first_check):
            got=exchange.prepare_export(require_recent=True,precommit=require_B)
        self.assertTrue(moved[0])
        producer.assert_called_once()
        self.assertEqual(got,b_d)
        self.assertTrue((self.folder/b_i).is_file())
        self.assertFalse((self.folder/a_i).exists())
        journal=bridge.PRIVATE_ROOT/"drive-export"
        self.assertTrue((journal/"rejected"/(bridge.digest(self.bundle)+".json")).is_file())
        self.assertFalse((journal/exchange._PENDING_EXPORT).exists())

    def test_unused_periodic_book_expiry_does_not_block_index_commit(self):
        self._periodic_expiry_at_commit("spot_book",False)

    def test_consumed_catalogue_expiry_still_blocks_index_commit(self):
        self._periodic_expiry_at_commit("market_catalog",True)

    def test_unused_periodic_book_already_expired_at_consumption_is_archive_only(self):
        self._periodic_expiry_at_commit("spot_book",False,expired_before=True)

    def test_consumed_economic_seed_expiry_still_blocks_index_commit(self):
        self._periodic_expiry_at_commit("fundamentals",True)

    def _periodic_expiry_at_commit(self,family,used,expired_before=False):
        """Actual B -> original exchange and bridge; TTL crosses during commit."""
        import json
        import sqlite3
        import zlib
        import decision_desk as desk
        from scripts import kdd27_runtime as k27
        from scripts import kdd27_freeze as freeze
        base=self.T
        source=copy.deepcopy(self.fixture.fixture.snapshot)
        wallet=copy.deepcopy(self.fixture.fixture.portfolio)
        # Keep a genuinely built original packet and a matching frozen wallet.
        packet=self.bundle["packet"]
        wallet_sha=desk.fotografia_portafoglio_sha256(wallet)
        self.assertEqual(packet["rilevazione_kdd_utc"],source["rilevazione_utc"])
        self.assertEqual(packet["patrimonio"]["fotografia_portafoglio_sha256"],wallet_sha)
        uid="SYNTHETIC_KDD27_TTL"
        store=k27.Store(self.folder/"private_sqlite")
        store.enqueue_dossier(uid,base)
        sample=({"pairs":{"SYNTHETIC":{}},"tickers":{}} if family=="market_catalog" else
                {"acquisito_utc":k27.iso(base-dt.timedelta(seconds=86100)),"posizioni":[],"candidati":[]} if family=="fundamentals" else
                {"bid":100,"ask":101,"synthetic":True})
        observed_at=base-dt.timedelta(seconds=1500 if family=="market_catalog" else 86100 if family=="fundamentals" else 0)
        raw=k27.encode(sample)
        digest=k27.sha(raw)
        oid=k27.sha(k27.encode([family,k27.iso(observed_at),digest]))
        with store.connection() as c:
            c.execute("INSERT INTO observations VALUES(?,?,?,?,?,?,?,?,?)",
                      (oid,"fixture",family,k27.iso(observed_at),k27.iso(base),
                       digest,sqlite3.Binary(zlib.compress(raw)),len(raw),"OSSERVATO"))
        observed=store.record_dossier_snapshot(uid,source,source["rilevazione_utc"])
        frozen=freeze.freeze(store,uid,now=base,source=source,
                             source_observation_id=observed["observation_id"],wallet=wallet)
        self.assertEqual(next(x for x in frozen["manifest"]["families"]
                              if x["family"]==family)["stato"],"RECENTE")
        dossier={"schema":3,"kraken_istantanea_utc":source["rilevazione_utc"],
                 "fotografia_portafoglio_sha256":wallet_sha,"sample":"synthetic"}
        docs={"portafoglio.json":wallet,"ultima_rilevazione.json":source,
              "dossier_multifonte.json":{}}
        def build(snapshot,**kwargs):
            self.assertEqual(snapshot,source)
            if family=="market_catalog":self.assertEqual(kwargs.get("asset_pairs"),sample["pairs"])
            else:self.assertNotIn("asset_pairs",kwargs)
            if family=="fundamentals":self.assertEqual(kwargs["previous_dossier_override"]["evidenze_economiche"],sample)
            docs["dossier_multifonte.json"]=dossier
            return {"stato":"PRONTO_PER_ESAME_GPT_CON_LIMITI",
                    "stato_fonti_mercato":"VERIFICATA",
                    "idoneita_analisi_patrimoniale":"IDONEA"}
        watch=[base+dt.timedelta(seconds=301) if expired_before else base]
        genuine_instant=k27.instant
        def clock(value=None):
            return watch[0] if value is None else genuine_instant(value)
        publisher=exchange._publish_export_file
        def publishing(root,name,data,**kwargs):
            result=publisher(root,name,data,**kwargs)
            if index.DOSSIER.fullmatch(name):
                watch[0]=base+dt.timedelta(seconds=301)
            return result
        with mock.patch.object(k27,"instant",side_effect=clock), \
             mock.patch.object(desk,"load",side_effect=lambda name,default=None:
                               docs.get(name,default)), \
             mock.patch.object(desk,"prepara_dossier_aggiornamento",side_effect=build), \
             mock.patch.object(bridge,"prepare",return_value=self.bundle), \
             mock.patch.object(bridge,"read_context",side_effect=self._read_at(watch)), \
             mock.patch.object(exchange,"_publish_export_file",side_effect=publishing):
            outcome=store.process_queue(k27.real_dossier_producer,now=base,limit=1)
        state="PARZIALE_LOCALE" if used else "PRONTO_LOCALE"
        self.assertEqual(outcome,[(uid,state)])
        exports=[p.name for p in self.folder.iterdir() if p.is_file()]
        self.assertEqual(any(index.INDEX.fullmatch(name) for name in exports),not used)
        row=store.dossier_status(uid)[0]
        quality=json.loads(row["quality_json"])
        self.assertEqual(oid in quality["observations_consumed"],used)
        self.assertEqual(family in quality["periodic_inputs_used"],used)
        self.assertEqual(family in quality["archive_only_families"],not used)
        if used:
            self.assertIn("ExportGateRejected",row["publication_state"])
            self.assertIn("FONTE_SCADUTA_AL_COMMIT:"+family,quality["lacune"])
            self.assertEqual(quality["idoneita"],"NON_IDONEA_FONTE_SCADUTA")
        else:
            self.assertEqual(row["publication_state"],"PRONTO_PER_FOLDERSYNC")
            if expired_before:self.assertEqual(quality["periodic_inventory_at_consumption"][family]["stato"],"SCADUTO_AL_CONSUMO")
        self.assertIsNotNone(freeze.get(store,uid))
        self.assertEqual(store.status()["dossiers"][state],1)
        self.assertEqual(store.latest(family)["sha256"],digest)

    def test_local_publication_index_is_authoritative_without_fallback(self):
        def publish(bundle):
            raw=bridge.canonical(bundle)+b"\n"
            dossier,manifest,body=index.publication(bundle,raw)
            (self.folder/dossier).write_bytes(raw)
            (self.folder/manifest).write_bytes(index.canonical(body)+b"\n")
            return dossier,manifest
        older,old_index=publish(self.bundle)
        newer=copy.deepcopy(self.bundle)
        newer["preparato_utc"]=(self.T+dt.timedelta(seconds=1)).isoformat()
        newest,new_index=publish(newer)
        # A newer unindexed transport probe is not a publication.
        orphan=index.names("20261231T235959000000Z","0"*64)[0]
        (self.folder/orphan).write_bytes(b'{"schema":"synthetic-probe"}\n')
        self.assertIn(newest,exchange.latest_export())
        raw=(self.folder/newest).read_bytes()
        (self.folder/newest).unlink()
        self.assertTrue(exchange.latest_export().startswith("STOP"))
        (self.folder/newest).write_bytes(raw[:-2]+b"X\n")
        self.assertTrue(exchange.latest_export().startswith("STOP"))
        (self.folder/newest).write_bytes(raw)
        self.assertIn(newest,exchange.latest_export())
        # A second index at the exact same stamp is ambiguity, never fallback.
        stamp,digest=index.INDEX.fullmatch(new_index).groups()
        other=index.names(stamp,"1"*64 if digest!="1"*64 else "2"*64)[1]
        (self.folder/other).write_bytes(b"{}")
        self.assertTrue(exchange.latest_export().startswith("STOP"))
        (self.folder/other).unlink()
        (self.folder/new_index).unlink()
        self.assertIn(older,exchange.latest_export())
        (self.folder/old_index).unlink()
        self.assertTrue(exchange.latest_export().startswith("STOP"))

    def test_red_gpt_original_recovers_last_indexed_pair_despite_newer_orphan(self):
        """A newer dossier without index must not shadow valid indexed pair."""
        old_files,old_blobs=retrieval_fixture.publication_files(
            self.bundle,"old",drive_when=self.T)
        newer=copy.deepcopy(self.bundle)
        newer["preparato_utc"]=(self.T+dt.timedelta(seconds=1)).isoformat()
        new_files,new_blobs=retrieval_fixture.publication_files(
            newer,"orphan",drive_when=self.T+dt.timedelta(seconds=1))
        self.assertNotEqual(old_files[1]["name"],new_files[1]["name"])
        fake=retrieval_fixture.FakeDrive(
            retrieval_fixture.pages_from([*old_files,new_files[1]]),
            dict(old_blobs,**new_blobs))
        result=retriever.kdd_get_latest_verified_dossier(
            fake,retrieval_fixture.FOLDER,now=self.T+dt.timedelta(seconds=1))
        self.assertEqual(result["stato"],retriever.RECOVERED)
        self.assertEqual(result["file_id"],"old")
        self.assertEqual(fake.downloads,["old-index","old"])


if __name__=="__main__":
    unittest.main()
