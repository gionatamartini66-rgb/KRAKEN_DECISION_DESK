"""KDD G2-C synthetic-only, deterministic recovery and original-bridge comparisons."""
from __future__ import annotations
import builtins
import copy
import datetime as dt
import hashlib
import importlib.util
import json
import subprocess
import sys
import unittest
from unittest import mock

from scripts import kdd_drive_index as index
from scripts import kdd_drive_connector as connector
from scripts import kdd_gpt_drive_retriever as r

T = dt.datetime(2026, 11, 20, 12, 0, tzinfo=dt.timezone.utc)
FOLDER = "SYNTHETIC_ONLY_FOLDER_123456"


class SyntheticBridge:
    """Test double for ONLY the retrieval algorithm. Not production validation."""
    def validate(self, handoff, when, logical_sha):
        if handoff.get("schema") != r.SCHEMA or handoff.get("packet_sha256") != hashlib.sha256(
                r.canonical(handoff["packet"])).hexdigest():
            raise ValueError("synthetic packet digest")
        pkt = handoff["packet"]
        if pkt.get("nessun_ordine") is not True:
            raise ValueError("synthetic no order")
        observed = dt.datetime.fromisoformat(pkt["rilevazione_kdd_utc"])
        balance_timestamp = pkt["saldo"].get("ultima_acquisizione_utc")
        saldo = dt.datetime.fromisoformat(balance_timestamp) if balance_timestamp else None
        if observed > when + dt.timedelta(minutes=2):
            raise ValueError("future")
        state = lambda timestamp: "RECENTE" if when - timestamp <= dt.timedelta(minutes=30) else "DA_AGGIORNARE"
        return {"schema": "kdd_gpt_read_context_v001", "snapshot_utc": pkt["rilevazione_kdd_utc"],
                "mercato": {"stato": state(observed)}, "saldo": {"stato": state(saldo) if saldo else "ORIGINE_SCONOSCIUTA"},
                "nessun_ordine": True, "test_double": True}


def synth_handoff(*, when=T, marker="A"):
    timestamp = when.isoformat()
    pkt = {"schema": "kdd_wallet_analysis_packet_v001", "generato_utc": timestamp,
           "rilevazione_kdd_utc": timestamp, "nessun_ordine": True,
           "saldo": {"ultima_acquisizione_utc": timestamp},
           "patrimonio": {"n_posizioni": 1, "posizioni": [{"indice": 0, "token": marker}]}}
    return {"schema": r.SCHEMA, "packet": pkt, "packet_sha256": hashlib.sha256(r.canonical(pkt)).hexdigest(),
            "preparato_utc": timestamp}


def file_metadata(name, file_id, raw, when=T):
    return {"id": file_id, "name": name, "parents": [FOLDER],
            "size": str(len(raw)), "mimeType": "application/json", "trashed": False,
            "sha256Checksum": hashlib.sha256(raw).hexdigest(),
            "md5Checksum": hashlib.md5(raw).hexdigest(),
            "createdTime": when.isoformat(), "modifiedTime": when.isoformat()}


def publication_files(bundle, file_id, *, raw=None, drive_when=T):
    if raw is None:
        raw = r.canonical(bundle) + b"\n"
    dossier, manifest, obj = index.publication(bundle, raw)
    raw_index = r.canonical(obj) + b"\n"
    files = [file_metadata(manifest, file_id+"-index", raw_index, drive_when),
             file_metadata(dossier, file_id, raw, drive_when)]
    return files, {file_id: raw, file_id+"-index": raw_index}


class FakeDrive:
    def __init__(self, pages, blobs, *, alter_second_scan=None,
                 deny_list=False, deny_download=False):
        self.pages = pages
        self.blobs = blobs
        self.alter_second_scan = alter_second_scan
        self.deny_list = deny_list
        self.deny_download = deny_download
        self.scan_number = 0
        self.requests = []
        self.downloads = []
        self.metadata_requests = []

    def list_page(self, token, *, timeout):
        if self.deny_list:
            raise r.AccessUnavailable("revoked")
        if token is None:
            self.scan_number += 1
        self.requests.append(token)
        pages = self.pages
        if self.scan_number >= 2 and self.alter_second_scan is not None:
            pages = self.alter_second_scan
        return copy.deepcopy(pages[0 if token is None else int(token)])

    def file_metadata(self, file_id, *, timeout):
        self.metadata_requests.append(file_id)
        pages = self.alter_second_scan if self.alter_second_scan is not None else self.pages
        return copy.deepcopy(next(file for page in pages for file in page["files"]
                                  if file["id"] == file_id))

    def download(self, file_id, *, max_bytes, timeout):
        self.downloads.append(file_id)
        if self.deny_download:
            raise r.AccessUnavailable("download forbidden")
        return self.blobs[file_id]


def pages_from(files, page_size=999):
    parts = [files[i:i+page_size] for i in range(0, len(files), page_size)] or [[]]
    return [{"files": part, "incompleteSearch": False,
             "nextPageToken": str(i+1) if i+1 < len(parts) else None}
            for i, part in enumerate(parts)]


class RecoveryG2CTests(unittest.TestCase):
    def setUp(self):
        self.files, self.blobs = publication_files(synth_handoff(), "current")
        self.manifest, self.dossier = self.files
        self.validator = mock.Mock(wraps=SyntheticBridge())

    def recover(self, files, blobs=None, *, page_size=999, **driver_kwargs):
        driver = FakeDrive(pages_from(files, page_size), self.blobs if blobs is None else blobs,
                           **driver_kwargs)
        result = r.kdd_get_latest_verified_dossier(driver, FOLDER, validator=self.validator, now=T)
        return result, driver

    def test_kdd_order_survives_inverted_drive_times_and_delayed_reuploads(self):
        old, _ = publication_files(synth_handoff(when=T-dt.timedelta(hours=4)), "old",
                                   drive_when=T+dt.timedelta(days=1))
        for stored in old:
            stored["sha256Checksum"] = "corrupted history, never downloaded"
        reuploaded = [dict(file, id=file["id"]+"-copy") for file in old]
        extras = {"id": "unrelated", "name": "kdd_handoff_notes.md", "parents": ["elsewhere"],
                  "trashed": True}
        result, drive = self.recover([*old, self.manifest, extras, *reuploaded, self.dossier],
                                     page_size=2)
        self.assertEqual(result["stato"], r.RECOVERED)
        self.assertEqual(result["file_id"], "current")
        self.assertEqual(result["criterio_selezione"], "MASSIMO_PREPARATO_UTC_INDICIZZATO")
        self.assertTrue(result["massimo_preparato_utc_verificato"])
        self.assertEqual(result["nomi_fuori_schema_con_prefisso_kdd"], 1)
        self.assertEqual(drive.downloads, ["current-index", "current"])
        self.validator.validate.assert_called_once()

    def test_current_publication_incomplete_never_falls_back(self):
        old, old_blobs = publication_files(synth_handoff(when=T-dt.timedelta(hours=4)), "old")
        legacy = dict(self.dossier, id="legacy", name="kdd_handoff_"+"a"*64+".json")
        # An unindexed NEWER dossier is a precommit orphan, not a publication:
        # the older indexed pair is selected and its actual stale age reported.
        result, drive = self.recover([self.dossier, *old, legacy],
                                     dict(self.blobs, **old_blobs))
        self.assertEqual(result["stato"], r.STALE)
        self.assertEqual(result["codice"], "FONTI_BASE_SCADUTE")
        self.assertEqual(result["file_id"], "old")
        self.assertEqual(drive.downloads, ["old-index", "old"])
        self.assertEqual(result["dossier_storici_senza_indice"], 1)
        self.validator.reset_mock()
        # A newer INDEX is already a commit claim; missing its dossier MUST
        # remain a blocking failure, with no fallback to an older pair.
        cases = (
            ([self.manifest, *old, legacy], "DOSSIER_INDICIZZATO_NON_ARRIVATO"),
            ([legacy], "INDICE_CORRENTE_ASSENTE"),
        )
        for files, code in cases:
            with self.subTest(code=code, count=len(files)):
                result, drive = self.recover(files)
                self.assertEqual(result["stato"], r.UNVERIFIABLE)
                self.assertEqual(result["codice"], code)
                self.assertFalse(drive.downloads)
                self.assertEqual(result["dossier_storici_senza_indice"], 1)
        self.validator.validate.assert_not_called()

    def test_same_timestamp_distinct_index_digests_are_ambiguous(self):
        another, _ = publication_files(synth_handoff(marker="B"), "another")
        result, drive = self.recover([*self.files, another[0]])
        self.assertEqual(result["codice"], "PUBBLICAZIONE_CORRENTE_AMBIGUA")
        self.assertFalse(drive.downloads)

    def test_current_index_matches_filename_date_and_dossier_identity(self):
        manifest = json.loads(self.blobs["current-index"])
        for key, value, code in (
            ("preparato_utc", (T-dt.timedelta(minutes=1)).isoformat(timespec="microseconds"),
             "INDICE_CORRENTE_INVALIDO"),
            ("snapshot_id", "a"*64, "INDICE_E_DOSSIER_DISCORDANTI"),
            ("snapshot_utc", T.replace(microsecond=1).isoformat(timespec="microseconds"),
             "INDICE_E_DOSSIER_DISCORDANTI"),
            ("dossier", "another.json", "INDICE_CORRENTE_INVALIDO"),
            ("dimensione_byte", manifest["dimensione_byte"]+1, "DIMENSIONE_DOSSIER_DISCORDE_DA_INDICE"),
        ):
            with self.subTest(key=key):
                raw = r.canonical(dict(manifest, **{key: value}))+b"\n"
                files = [file_metadata(self.manifest["name"], "current-index", raw), self.dossier]
                result, _ = self.recover(files, dict(self.blobs, **{"current-index": raw}))
                self.assertEqual(result["codice"], code)
        self.validator.validate.assert_not_called()

    def test_current_index_noncanonical_or_corrupt_blocks_old(self):
        old, _ = publication_files(synth_handoff(when=T-dt.timedelta(hours=4)), "old")
        for raw in (b"broken-json\n", self.blobs["current-index"]+b"\n"):
            with self.subTest(raw_size=len(raw)):
                metadata = file_metadata(self.manifest["name"], "current-index", raw)
                result, drive = self.recover([*old, metadata, self.dossier],
                                             dict(self.blobs, **{"current-index": raw}))
                self.assertEqual(result["stato"], r.UNVERIFIABLE)
                self.assertEqual(result["codice"], "INDICE_CORRENTE_INVALIDO")
                self.assertEqual(drive.downloads, ["current-index"])

    def test_corrupted_current_dossier_rejected_even_with_updated_drive_checksums(self):
        old, _ = publication_files(synth_handoff(when=T-dt.timedelta(hours=4)), "old")
        raw = self.blobs["current"].replace(b'"token":"A"', b'"token":"B"')
        meta = file_metadata(self.dossier["name"], "current", raw)
        result, drive = self.recover([*old, self.manifest, meta], dict(self.blobs, current=raw))
        self.assertEqual(result["codice"], "BYTE_DOSSIER_DISCORDI_DA_INDICE")
        self.assertEqual(drive.downloads, ["current-index", "current"])
        self.validator.validate.assert_not_called()

    def test_identical_copies_share_one_validation_disagreeing_copy_blocks(self):
        copy = dict(self.dossier, id="z-copy")
        result, drive = self.recover([copy, *self.files],
                                     dict(self.blobs, **{"z-copy": self.blobs["current"]}))
        self.assertEqual(result["stato"], r.RECOVERED)
        self.assertEqual(result["file_id"], "current")
        self.assertEqual(drive.downloads, ["current-index", "current", "z-copy"])
        self.validator.validate.assert_called_once()
        other = self.blobs["current"].replace(b'"token":"A"', b'"token":"B"')
        copy = file_metadata(self.dossier["name"], "z-copy", other)
        result, _ = self.recover([copy, *self.files], dict(self.blobs, **{"z-copy": other}))
        self.assertEqual(result["codice"], "DUPLICATO_CORRENTE_DISCORDANTE")

    def test_large_archive_downloads_only_current_index_and_dossier(self):
        files = []
        for i in range(1200):
            bundle = synth_handoff(when=T-dt.timedelta(minutes=i+1), marker=f"old{i}")
            pair, _ = publication_files(bundle, f"old-{i}")
            files.extend(pair)
        result, drive = self.recover([*files, *self.files], page_size=31)
        self.assertEqual(result["stato"], r.RECOVERED)
        self.assertEqual(result["numero_file_indicizzazione"], 2402)
        self.assertEqual((len(drive.requests), len(drive.downloads), self.validator.validate.call_count),
                         (156, 2, 1))
        print("G2-C: 1200 coppie storiche + 1 corrente, 156 richieste lista, 2 download, 1 validazione",
              flush=True)

    def test_access_unavailable_and_inventory_ambiguities(self):
        for kwargs in ({"deny_list": True}, {"deny_download": True}):
            result, _ = self.recover(self.files, **kwargs)
            self.assertEqual(result["stato"], r.ACCESS)
        result, _ = self.recover([*self.files, dict(self.dossier, name="notes")])
        self.assertEqual(result["codice"], "IDENTIFICATIVO_DRIVE_DUPLICATO")
        cases = (
            ([{"files": self.files}], "INVENTARIO_NON_COMPLETO"),
            ([{"files": self.files, "incompleteSearch": True}], "INVENTARIO_NON_COMPLETO"),
            ([{"files": [], "nextPageToken": "1", "incompleteSearch": False}]*2,
             "PAGINAZIONE_INCOERENTE"),
        )
        for pages, code in cases:
            with self.subTest(code=code):
                drive = FakeDrive(pages, self.blobs)
                result = r.kdd_get_latest_verified_dossier(drive, FOLDER, now=T)
                self.assertEqual(result["codice"], code)
                self.assertFalse(drive.downloads)

    def test_race_with_newer_indexed_pair_stops_but_unindexed_orphan_does_not(self):
        earlier, blobs = publication_files(synth_handoff(when=T-dt.timedelta(minutes=1)), "before")
        for files, code in (
            ([*earlier, *self.files], "INVENTARIO_CAMBIATO_DURANTE_LA_LETTURA"),
            ([*earlier, self.dossier], None),  # uncommitted orphan, ignored
            ([*earlier, self.manifest], "DOSSIER_INDICIZZATO_NON_ARRIVATO"),
        ):
            with self.subTest(expected=code):
                self.validator.reset_mock()
                result, drive = self.recover(earlier, blobs, alter_second_scan=pages_from(files))
                if code is None:
                    self.assertEqual(result["stato"],r.RECOVERED)
                    self.assertEqual(result["file_id"],"before")
                    self.assertEqual(drive.downloads,["before-index","before"])
                    self.validator.validate.assert_called_once()
                else:
                    self.assertEqual(result["stato"],r.UNVERIFIABLE)
                    self.assertEqual(result["codice"],code)
                    self.validator.validate.assert_not_called()

    def test_limits_bound_inventory_and_selected_bytes(self):
        more = [dict(self.dossier, id=f"copy-{i}") for i in range(4)]
        large = [dict(self.dossier, size=r.MAX_BYTES), dict(more[0], size=r.MAX_BYTES)]
        for files, code in (([self.manifest, *large], "LIMITE_BYTE_RECUPERO"),
                            ([self.manifest, *more], "LIMITE_CANDIDATI_CORRENTI")):
            result, drive = self.recover(files)
            self.assertEqual(result["codice"], code)
            self.assertFalse(drive.downloads)
        with mock.patch.object(r, "MAX_INVENTORY_FILES", 1):
            result, _ = self.recover(self.files)
            self.assertEqual(result["codice"], "LIMITE_INVENTARIO")
        with mock.patch.object(r, "MAX_LIST_PAGES", 1):
            result, _ = self.recover(self.files, page_size=1)
            self.assertEqual(result["codice"], "LIMITE_PAGINE")
        with mock.patch.object(r.time, "monotonic", side_effect=[0, 0, 31]):
            result, drive = self.recover(self.files)
        self.assertEqual(result["codice"], "LIMITE_DURATA_RECUPERO")
        self.assertFalse(drive.downloads)

    def test_rfc3339_drive_dates_support_nanoseconds_and_offsets(self):
        for created, modified, code in (
            ("2026-11-20T12:00:00.123456789Z", "2026-11-20t13:00:00.12345678900+01:00",
             "FONTI_BASE_RECENTI"),
            ("2026-11-20T12:00:00.123456789Z", "2026-11-20T12:00:00.123456788Z",
             "FONTI_BASE_RECENTI"),
            ("2026-11-20T12:00:00Z", "2010-01-01", "TIMESTAMP_DRIVE_INVALIDO"),
            ("2026-11-20T12:00:00+03:70", None, "TIMESTAMP_DRIVE_INVALIDO"),
            ("2016-12-31T23:59:60.9Z", "2017-01-01T00:00:00Z", "FONTI_BASE_RECENTI"),
            ("2016-12-30T23:59:60Z", None, "TIMESTAMP_DRIVE_INVALIDO"),
        ):
            with self.subTest(created=created, modified=modified):
                changed = dict(self.dossier, createdTime=created, modifiedTime=modified)
                result, _ = self.recover([self.manifest, changed])
                self.assertEqual(result["codice"], code)

    def test_invalid_candidate_metadata_fails_closed(self):
        for changed, code in (
            ({"parents": ["OTHER"]}, "CARTELLA_ORIGINE_NON_ATTESTATA"),
            ({"trashed": True}, "ELEMENTO_CESTINATO_NELLA_RISPOSTA"),
            ({"mimeType": "application/vnd.google-apps.shortcut"}, "TIPO_FILE_NON_BINARY"),
            ({"name": index.INDEX_PREFIX+"incorrect.json"}, "NOME_PUBBLICAZIONE_KDD_INVALIDO"),
        ):
            with self.subTest(code=code):
                result, driver = self.recover([self.manifest, dict(self.dossier, **changed)])
                self.assertEqual(result["codice"], code)
                self.assertFalse(driver.downloads)

    def test_versions_include_both_files_and_detect_changes_at_either_check(self):
        pair = [dict(file, version="1", headRevisionId="revision-1") for file in self.files]
        for changed_position, field in ((0, "headRevisionId"), (1, "version")):
            candidate = pair[changed_position]
            changed = dict(candidate, **{field: "2"})
            second = pair.copy()
            second[changed_position] = changed
            result, _ = self.recover(pair, alter_second_scan=pages_from(second))
            self.assertEqual(result["codice"], "INVENTARIO_CAMBIATO_DURANTE_LA_LETTURA")
            drive = FakeDrive(pages_from(pair), self.blobs)
            original = drive.file_metadata

            def point(file_id, *, timeout):
                return changed if file_id == changed["id"] else original(file_id, timeout=timeout)

            with mock.patch.object(drive, "file_metadata", side_effect=point):
                result = r.kdd_get_latest_verified_dossier(drive, FOLDER, validator=self.validator, now=T)
            self.assertEqual(result["codice"], "VERSIONE_CORRENTE_CAMBIATA_DURANTE_LA_LETTURA")
        self.validator.validate.assert_not_called()
        result, drive = self.recover(pair)
        self.assertEqual(drive.metadata_requests, ["current-index", "current"])
        self.assertEqual(result["numero_controlli_versione"], 2)
        self.assertFalse(result["atomicita_inventario"])

    def test_provider_checksums_augmented_by_index(self):
        result, _ = self.recover([self.manifest, dict(self.dossier, sha256Checksum="0"*64)])
        self.assertEqual(result["codice"], "CHECKSUM_DRIVE_DISCORDANTE")
        result, drive = self.recover([self.manifest, dict(self.dossier, sha256Checksum=None)])
        self.assertEqual(result["stato"], r.RECOVERED)
        self.assertFalse(result["sha256_drive_confrontato"])
        self.assertEqual(result["integrita_origine"], "NON_AUTENTICATA")
        self.assertEqual(drive.downloads, ["current-index", "current"])

    def test_canonical_and_unique_keys_still_required_for_dossier(self):
        raw = self.blobs["current"]
        for changed, code in (
            (raw+b"\n", "BYTE_NON_CANONICI"),
            (raw[:-2]+b',"schema":"kdd_private_handoff_v001"}\n', "JSON_DUPLICATE_KEYS"),
        ):
            files, blobs = publication_files(synth_handoff(), "malformed", raw=changed)
            result, _ = self.recover(files, blobs)
            self.assertEqual(result["codice"], code)

    def test_missing_real_bridge_fails_closed(self):
        driver = FakeDrive(pages_from(self.files), self.blobs)
        original_import = builtins.__import__

        def unavailable_import(name, globals=None, locals=None, fromlist=(), level=0):
            if name == "scripts" and "kdd_bridge_g2" in (fromlist or ()):
                raise ImportError("synthetic missing bridge")
            return original_import(name, globals, locals, fromlist, level)

        with mock.patch("builtins.__import__", side_effect=unavailable_import):
            result = r.kdd_get_latest_verified_dossier(driver, FOLDER, now=T)
        self.assertEqual(result["codice"], "VALIDATORE_KDD_INDISPONIBILE")

    def test_rest_adapter_scopes_queries_and_enforces_transport_contract(self):
        def json_get(url, params, **bounds):
            return {}
        with mock.patch.object(r.DriveV3ReadOnlyAdapter, "ROOT", "https://example.test/files"):
            rows = mock.Mock(side_effect=json_get)
            bytes_get = mock.Mock(return_value=b"sample")
            drive = r.DriveV3ReadOnlyAdapter(FOLDER, rows, bytes_get)
            drive.list_page("opaque", timeout=5)
            drive.download("file/a", timeout=2, max_bytes=8)
            drive.file_metadata("file/a", timeout=1)
        self.assertIn(FOLDER, rows.call_args_list[0].args[1]["q"])
        self.assertIn("headRevisionId", rows.call_args_list[0].args[1]["fields"])
        self.assertEqual(rows.call_args_list[0].args[1]["pageToken"], "opaque")
        self.assertEqual(rows.call_args_list[0].kwargs["max_bytes"], r.MAX_METADATA_BYTES)
        self.assertEqual(rows.call_args_list[1].args[0], "https://example.test/files/file%2Fa")
        self.assertEqual(bytes_get.call_args.args[1]["alt"], "media")
        self.assertEqual(bytes_get.call_args.kwargs, {"timeout": 2, "max_bytes": 8})


class OriginalBridgeDifferentialTests(unittest.TestCase):
    def setUp(self):
        if importlib.util.find_spec("scripts.kdd_bridge_g2") is None:
            self.skipTest("Original KDD sources not present")
        from scripts import kdd_bridge_g2 as bridge
        from scripts import test_kdd_wallet_packet_g0 as fixtures
        self.bridge = bridge
        self.t = fixtures.T
        self.fixture = fixtures.WalletPacketG0Tests("test_wallet_first_all_assets_even_if_quote_missing")
        self.fixture.setUp()
        self.addCleanup(self.fixture.doCleanups)

    def drive_for(self, bundle):
        files, blobs = publication_files(bundle, "real-bridge")
        for file in files:
            file.update(version="1", headRevisionId="rev-original")
        return FakeDrive(pages_from(files), blobs)

    def test_rt99_11_01_candle_contract_through_real_retriever(self):
        """Exercise the same full discriminator through indexed Drive recovery."""
        from scripts.test_kdd_portfolio_4tf import PortfolioFourTFTests
        fixture = PortfolioFourTFTests(
            "test_rt99_11_01_ordinary_consumer_exposes_original_candles")
        fixture.setUp()
        self.addCleanup(fixture.doCleanups)

        def read(bundle, when):
            files, blobs = publication_files(bundle, "rt99-11-01")
            for f in files:
                f.update(version="1", headRevisionId="fixture")
            return r.kdd_get_latest_verified_dossier(
                FakeDrive(pages_from(files), blobs), FOLDER, now=when)["contesto_kdd"]

        fixture.assert_rt99_11_01_candle_contract(read)

    def test_actual_export_files_recover_through_original_bridge(self):
        from scripts import kdd_drive_exchange as exchange
        from scripts import test_kdd_bridge_g2 as fixtures

        fixture = fixtures.BridgeG2Tests("test_02_freshness_reevaluated_at_read")
        fixture.setUp()
        self.addCleanup(fixture.doCleanups)
        sync = fixture.home / "synthetic-sync"
        sync.mkdir()
        with (mock.patch.object(exchange, "EXCHANGE_ROOT", sync),
              mock.patch.object(self.bridge, "prepare", return_value=fixture.bundle)):
            exported = exchange.prepare_export()
        blobs = {path.name: path.read_bytes() for path in sync.iterdir()}
        drive = FakeDrive(pages_from([file_metadata(name, name, raw) for name, raw in blobs.items()]), blobs)
        result = r.kdd_get_latest_verified_dossier(drive, FOLDER, now=self.t)
        self.assertEqual(result["nome"], exported)
        self.assertEqual(drive.downloads, [result["nome_indice"], exported])
        self.assertEqual(result["contesto_kdd"], self.bridge.read_context(
            fixture.bundle, now=self.t, expected_sha256=self.bridge.digest(fixture.bundle)))

    def test_original_read_context_matches_fresh_stale_and_missing_balance(self):
        normal = self.bridge.prepare(self.fixture.root, now=self.t, _fixture=True)
        self.fixture.portfolio.pop("data_ora_saldo_privato_utc")
        self.fixture.portfolio["fonte_quantita"] = "synthetic balance has no timestamp"
        self.fixture.dump()
        missing = self.bridge.prepare(self.fixture.root, now=self.t, _fixture=True)
        for bundle in (normal, missing):
            packet = bundle["packet"]
            del packet["evidenze_multifonte"]["derivati_btc"]["flusso_futures"]
            del packet["patrimonio"]["profondita_book_pubblica"]
            bundle["packet_sha256"] = self.bridge.digest(packet)
        for bundle, when, outcome, market, balance in (
            (normal, self.t, r.RECOVERED, "RECENTE", "RECENTE"),
            (normal, self.t+dt.timedelta(hours=4), r.STALE, "SCADUTA", "SCADUTA"),
            (missing, self.t, r.UNVERIFIABLE, "RECENTE", "ASSENTE"),
            (missing, self.t+dt.timedelta(hours=4), r.UNVERIFIABLE, "SCADUTA", "ASSENTE"),
        ):
            with self.subTest(when=when, balance=balance):
                result = r.kdd_get_latest_verified_dossier(self.drive_for(bundle), FOLDER, now=when)
                original = self.bridge.read_context(bundle, now=when, expected_sha256=self.bridge.digest(bundle))
                self.assertEqual(result["contesto_kdd"], original)
                self.assertEqual(result["stato"], outcome)
                self.assertEqual(result["integrita_documento"], "VERIFICATA")
                self.assertEqual(result["fonti_base"]["mercato"]["stato"], market)
                self.assertEqual(result["fonti_base"]["saldo"]["stato"], balance)
                self.assertEqual(result["evidenze"]["economia"]["disponibilita"], "ASSENTE")
                self.assertEqual(result["evidenze"]["flusso_futures"]["disponibilita"], "ASSENTE")
                self.assertEqual(result["evidenze"]["rete_defi"]["disponibilita"], "ASSENTE")
                self.assertEqual(result["evidenze"]["book"]["disponibilita"], "ASSENTE")
                self.assertEqual(result["limiti_analitici"]["lacune_da_verificare"],
                                 original["lacune_da_verificare"])
                if balance == "ASSENTE":
                    self.assertEqual(result["codice"], "FONTE_BASE_ASSENTE")

    def test_original_optional_evidence_can_expire_while_base_sources_are_recent(self):
        import kdd_futures_flow as flow
        from test_kdd_futures_flow import FuturesFlowTests

        fixture = FuturesFlowTests()
        fixture.setUp()
        fixture.now = self.t
        observed = (self.t-dt.timedelta(seconds=30)).isoformat()
        fixture.ticker["serverTime"] = fixture.history["serverTime"] = observed
        fixture.ticker["tickers"][0]["lastTime"] = observed
        for row in fixture.history["history"]:
            row["time"] = observed
        futures = flow.collect(self.t, request=fixture.fake_request)
        bundle = self.bridge.prepare(self.fixture.root, now=self.t, _fixture=True)
        packet = bundle["packet"]
        packet["evidenze_multifonte"]["derivati_btc"]["flusso_futures"] = futures
        bundle["packet_sha256"] = self.bridge.digest(packet)
        for minutes, funding, executions in (
            (0, "OSSERVATO", "CAMPIONE_RECENTE"), (18, "SCADUTO", "SCADUTO")
        ):
            with self.subTest(minutes=minutes):
                when = self.t + dt.timedelta(minutes=minutes)
                result = r.kdd_get_latest_verified_dossier(self.drive_for(bundle), FOLDER, now=when)
                context = self.bridge.read_context(bundle, now=when, expected_sha256=self.bridge.digest(bundle))
                self.assertEqual(result["contesto_kdd"], context)
                self.assertEqual(result["stato"], r.RECOVERED)
                self.assertEqual(result["evidenze"]["flusso_futures"]["disponibilita"], "STATI_NEL_CONTESTO")
                self.assertEqual(result["evidenze"]["book"]["disponibilita"], "NON_VERIFICABILE")
                self.assertEqual(context["flusso_futures_alla_lettura"]["funding"]["stato"], funding)
                self.assertEqual(context["flusso_futures_alla_lettura"]["esecuzioni"]["stato"], executions)

    def test_real_bridge_reads_final_clock_after_drive_revision_verification(self):
        bundle = self.bridge.prepare(self.fixture.root, now=self.t, _fixture=True)
        drive = self.drive_for(bundle)
        current = self.t + dt.timedelta(minutes=29)
        original_metadata = drive.file_metadata

        def file_metadata(file_id, *, timeout):
            nonlocal current
            current += dt.timedelta(minutes=1)
            return original_metadata(file_id, timeout=timeout)

        clock = mock.Mock(side_effect=lambda: current)
        with (mock.patch.object(drive, "file_metadata", side_effect=file_metadata),
              mock.patch.object(self.bridge, "read_context", wraps=self.bridge.read_context) as validated):
            result = r.kdd_get_latest_verified_dossier(drive, FOLDER, clock=clock)
        self.assertEqual(clock.call_count, 2)
        validated.assert_called_once_with(bundle, now=current, expected_sha256=self.bridge.digest(bundle))
        self.assertEqual(result["stato"], r.STALE)
        self.assertEqual(result["fonti_base"]["mercato"]["stato"], "SCADUTA")
        self.assertEqual(result["fonti_base"]["saldo"]["stato"], "SCADUTA")
        self.assertEqual(result["contesto_kdd"], self.bridge.read_context(
            bundle, now=current, expected_sha256=self.bridge.digest(bundle)))

    def test_real_bridge_revalidates_when_sources_expire_during_bridge_or_presentation(self):
        bundle = self.bridge.prepare(self.fixture.root, now=self.t, _fixture=True)
        first = self.t + dt.timedelta(minutes=30, milliseconds=-500)
        read_context = self.bridge.read_context
        present = r._presentation
        for phase in ("bridge", "presentation"):
            with self.subTest(phase=phase):
                current = first

                def advance():
                    nonlocal current
                    if current == first:
                        current += dt.timedelta(seconds=1)

                def validation(*args, **kwargs):
                    result = read_context(*args, **kwargs)
                    if phase == "bridge":
                        advance()
                    return result

                def presentation(*args, **kwargs):
                    result = present(*args, **kwargs)
                    if phase == "presentation":
                        advance()
                    return result

                with (mock.patch.object(self.bridge, "read_context", side_effect=validation) as validated,
                      mock.patch.object(r, "_presentation", side_effect=presentation)):
                    result = r.kdd_get_latest_verified_dossier(
                        self.drive_for(bundle), FOLDER, clock=lambda: current)
                self.assertEqual([call.kwargs["now"] for call in validated.call_args_list],
                                 [first, first+r.VALIDATION_WINDOW, current])
                self.assertEqual(result["stato"], r.STALE)
                self.assertEqual(result["validita_controllata_utc"], current.isoformat())
                self.assertEqual(result["contesto_kdd"], read_context(
                    bundle, now=current, expected_sha256=self.bridge.digest(bundle)))

    def test_real_bridge_freshness_window_stable_or_explicit_stop(self):
        bundle = self.bridge.prepare(self.fixture.root, now=self.t, _fixture=True)
        read_context = self.bridge.read_context
        for remaining, outcome in ((5, r.RECOVERED), (0.5, r.UNVERIFIABLE)):
            with self.subTest(remaining=remaining):
                started = self.t + dt.timedelta(minutes=30, seconds=-remaining)
                current = started

                def validation(*args, **kwargs):
                    nonlocal current
                    result = read_context(*args, **kwargs)
                    current += dt.timedelta(milliseconds=50)
                    return result

                with mock.patch.object(self.bridge, "read_context", side_effect=validation) as checked:
                    result = r.kdd_get_latest_verified_dossier(
                        self.drive_for(bundle), FOLDER, clock=lambda: current)
                self.assertEqual(result["stato"], outcome)
                if outcome == r.RECOVERED:
                    self.assertEqual(checked.call_count, 2)
                    self.assertEqual(result["validita_controllata_utc"], current.isoformat())
                    self.assertEqual(result["contesto_kdd"], read_context(
                        bundle, now=started, expected_sha256=self.bridge.digest(bundle)))
                else:
                    self.assertEqual(checked.call_count, 4)
                    self.assertEqual(result["codice"], "FRESCHEZZA_FINALE_NON_GARANTITA")
                    self.assertNotIn("contesto_kdd", result)


    def _fresh01_bundle(self, candidates=("SOL", "ZZTEST"), *, requested=True):
        """Real wallet producer + economic monitor; all inputs invented."""
        import kdd_economics as econ
        import kdd_economic_sources as primary
        iso = self.t.isoformat()
        def row(i, token, pair, group):
            key = pair.replace("/", "")
            base, quote = pair.split("/")
            ident = econ.identify(token, pair, key, catalog={
                key: {"pair_key": key, "pair": pair, "base": base, "quote": quote}})
            payload = release = None
            if token == "ADA":
                payload = {"id": ident["coingecko_id"], "symbol": "ada",
                           "name": ident["progetto"], "market_data": {
                               "last_updated": iso, "circulating_supply": 100,
                               "total_supply": 120, "max_supply": 150,
                               "market_cap": {"usd": 1000},
                               "fully_diluted_valuation": {"usd": 1500}}}
                release = {"html_url": "https://github.com/" + ident["repository_primario"]
                           + "/releases/tag/v-synthetic", "tag_name": "v-synthetic",
                           "published_at": iso, "name": "Synthetic release",
                           "draft": False, "prerelease": False}
            out = {"indice": i, "token": token, "identita": ident,
                   "fondamentali": econ.fundamentals(ident, payload, self.t, self.t),
                   "evento": econ.release_event(ident, release, self.t, self.t)}
            if group != "posizioni":
                out["coppia_analisi"] = pair
            if group == "richiesti":
                out.update(richiesto_utc=iso, origine="CLI_ESPLICITO_LOCALE")
            return out
        f = self.fixture
        f.snapshot["schede_v02"] = [
            {"token": token, "esito": "RIESAME MIRATO", "categoria": "ripartenza",
             "coppia_analisi": token + "/USD", "evidenze": ["Synthetic"], "criticita": []}
            for token in candidates]
        f.dossier["candidati"] = [{"token": token, "coppia_analisi": token + "/USD"}
                                for token in candidates]
        positions = [row(i, x["token"], x["token"] + "/EUR", "posizioni")
                     for i, x in enumerate(f.portfolio["posizioni"])]
        shortlist = [row(i, token, token + "/USD", "candidati")
                     for i, token in enumerate(candidates)]
        requested_rows = [row(0, "QQTEST", "QQTEST/EUR", "richiesti")] if requested else []
        roster = {"posizioni": positions, "candidati": shortlist, "richiesti": requested_rows}
        def no_network(url):
            raise AssertionError("No external I/O in this fixture: " + url)
        monitor = primary.collect(self.t, roster, {}, no_network, network_allowed=False)
        f.dossier["asset_richiesti_espliciti"] = [
            {k: item[k] for k in ("token", "coppia_analisi", "richiesto_utc", "origine")}
            for item in requested_rows]
        f.dossier["evidenze_economiche"] = dict(
            roster, schema=econ.VERSION, acquisito_utc=iso, monitor_fonti=monitor,
            macro=econ.macro([], self.t), fonti_economiche=econ.sources_matrix(),
            regime={"stato": "INDETERMINATO", "qualita": "INSUFFICIENTE"})
        f.dump()
        return self.bridge.prepare(f.root, now=self.t, _fixture=True)

    def _fresh01_advancing(self, bundle, start, milliseconds=50):
        ticks = iter(range(100))
        return r.kdd_get_latest_verified_dossier(
            self.drive_for(bundle), FOLDER,
            clock=lambda: start + dt.timedelta(milliseconds=milliseconds * next(ticks)))

    def test_fresh01_original_bridge_advancing_clock_recent_stale_and_rosters(self):
        original_positions = self.fixture.portfolio["posizioni"]
        original_report = self.fixture.report["posizioni"]
        for candidates, requested, order in ((("SOL", "ZZTEST"), True, (0, 1, 2)),
                                             (("ZZTEST", "ETH", "YYTEST"), False, (2, 0, 1)),
                                             ((), True, (1, 0))):
            self.fixture.portfolio["posizioni"] = [original_positions[i] for i in order]
            self.fixture.report["posizioni"] = [original_report[i] for i in order]
            bundle = self._fresh01_bundle(candidates, requested=requested)
            for delta, outcome in ((dt.timedelta(minutes=5), r.RECOVERED),
                                   (dt.timedelta(hours=4), r.STALE)):
                with self.subTest(candidates=candidates, requested=requested, outcome=outcome):
                    when = self.t + delta
                    expected = self.bridge.read_context(
                        bundle, now=when, expected_sha256=self.bridge.digest(bundle))
                    economy = expected["evidenze_economiche_alla_lettura"]
                    self.assertEqual(len(economy["candidati"]), len(candidates))
                    self.assertEqual(len(economy["richiesti"]), int(requested))
                    self.assertEqual([p["token"] for p in economy["posizioni"]],
                                     [original_positions[i]["token"] for i in order])
                    for p in economy["posizioni"]:
                        self.assertEqual(p["identita"]["stato"],
                                         "NON_VERIFICATO" if p["token"] == "SXT"
                                         else "IDENTITA_VERIFICATA_DA_CATALOGO")
                    result = self._fresh01_advancing(bundle, when)
                    self.assertEqual((result["stato"], result["codice"]),
                                     (outcome, "FONTI_BASE_RECENTI" if outcome == r.RECOVERED
                                      else "FONTI_BASE_SCADUTE"))
                    self.assertEqual(result["contesto_kdd"], expected)
                    self.assertGreater(dt.datetime.fromisoformat(result["validita_controllata_utc"]),
                                       when)
                    self.assertEqual(result["integrita_documento"], "VERIFICATA")
                    self.assertEqual(economy["monitor_fonti"]["letto_utc"], expected["letto_utc"])

    def test_fresh01_real_clock_and_true_ttl_boundary(self):
        bundle = self._fresh01_bundle()
        # No mocked wall clock: the original bridge and the recuperator read
        # actual UTC. A dated fixture must remain stale, never appear refreshed.
        actual = dt.datetime.now(dt.timezone.utc)
        real = r.kdd_get_latest_verified_dossier(self.drive_for(bundle), FOLDER)
        self.assertEqual(real["stato"], r.STALE)
        self.assertGreaterEqual(dt.datetime.fromisoformat(real["validita_controllata_utc"]), actual)
        self.assertEqual(real["contesto_kdd"]["evidenze_economiche_alla_lettura"]
                         ["monitor_fonti"]["acquisito_utc"], self.t.isoformat())
        first = self.t + dt.timedelta(minutes=30, milliseconds=-500)
        result = self._fresh01_advancing(bundle, first)
        self.assertEqual((result["stato"], result["codice"]),
                         (r.UNVERIFIABLE, "FRESCHEZZA_FINALE_NON_GARANTITA"))
        self.assertNotIn("contesto_kdd", result)
        after = first + dt.timedelta(seconds=1)
        clock = iter((first, after, after, after))
        settled = r.kdd_get_latest_verified_dossier(
            self.drive_for(bundle), FOLDER, clock=lambda: next(clock))
        self.assertEqual((settled["stato"], settled["codice"]),
                         (r.STALE, "FONTI_BASE_SCADUTE"))
        self.assertEqual(settled["contesto_kdd"], self.bridge.read_context(
            bundle, now=after, expected_sha256=self.bridge.digest(bundle)))

    def test_fresh01_optional_evidence_expires_inside_the_window(self):
        bundle = self._fresh01_bundle()
        first = self.t + dt.timedelta(days=1, milliseconds=-500)
        before = self.bridge.read_context(bundle, now=first)
        after = self.bridge.read_context(bundle, now=first+r.VALIDATION_WINDOW)
        def fundamentals(context):
            return context["evidenze_economiche_alla_lettura"]["posizioni"][0]["fondamentali"]
        self.assertEqual(fundamentals(before)["stato"], "VERIFICATO")
        self.assertEqual(fundamentals(after)["stato"], "SCADUTO")
        self.assertNotEqual(r._without_read_clock(before), r._without_read_clock(after))
        result = self._fresh01_advancing(bundle, first)
        self.assertEqual((result["stato"], result["codice"]),
                         (r.UNVERIFIABLE, "FRESCHEZZA_FINALE_NON_GARANTITA"))
        self.assertNotIn("contesto_kdd", result)

    def test_fresh01_compare_keeps_real_acquisition_provenance_and_changes(self):
        bundle = self._fresh01_bundle()
        when = self.t + dt.timedelta(minutes=5)
        digest = self.bridge.digest(bundle)
        left = self.bridge.read_context(bundle, now=when, expected_sha256=digest)
        right = self.bridge.read_context(bundle, now=when+r.VALIDATION_WINDOW,
                                         expected_sha256=digest)
        originals = copy.deepcopy((left, right))
        self.assertEqual(r._without_read_clock(left), r._without_read_clock(right))
        self.assertEqual((left, right), originals)
        econ = left["evidenze_economiche_alla_lettura"]
        self.assertEqual(econ["posizioni"][0]["fondamentali"]["stato"], "VERIFICATO")
        self.assertEqual(econ["posizioni"][0]["evento"]["stato"], "VERIFICATO")
        self.assertEqual(econ["posizioni"][1]["evento"]["stato"], "NON_VERIFICATO")
        # Isolate single-field variations in authentic generated contexts.
        # Even a verified identity's unsuccessful acquisition is not a clock.
        for group, idx, field, key, value in (
            ("posizioni", 0, "fondamentali", "acquisito_utc",
             (self.t+dt.timedelta(seconds=1)).isoformat()),
            ("posizioni", 0, "evento", "acquisito_utc",
             (self.t+dt.timedelta(seconds=1)).isoformat()),
            ("posizioni", 1, "evento", "acquisito_utc", right["letto_utc"]),
            ("posizioni", 0, "fondamentali", "capitalizzazione_usd", 9999),
            ("candidati", 1, "evento", "sintesi", "Changed"),
            ("candidati", 1, "identita", "motivo", "Changed"),
            ("richiesti", 0, "fondamentali", "acquisito_utc", self.t.isoformat()),
        ):
            with self.subTest(group=group, field=field, key=key):
                changed = copy.deepcopy(right)
                changed["evidenze_economiche_alla_lettura"][group][idx][field][key] = value
                self.assertNotEqual(r._without_read_clock(left), r._without_read_clock(changed))
        changed = copy.deepcopy(right)
        changed["evidenze_economiche_alla_lettura"]["monitor_fonti"]["acquisito_utc"] = right["letto_utc"]
        self.assertNotEqual(r._without_read_clock(left), r._without_read_clock(changed))
        # A mismatched read clock is not normalized as if it were generated.
        changed = copy.deepcopy(right)
        changed["evidenze_economiche_alla_lettura"]["monitor_fonti"]["letto_utc"] = self.t.isoformat()
        self.assertNotEqual(r._without_read_clock(left), r._without_read_clock(changed))

    def test_fresh01_original_bridge_preserves_clock_and_document_stops(self):
        bundle = self._fresh01_bundle()
        when = self.t + dt.timedelta(minutes=5)
        for times, expected in (
            ((when, when-dt.timedelta(seconds=1)), "OROLOGIO_ARRETRATO_DURANTE_VALIDAZIONE"),
            ((when, when+dt.timedelta(seconds=3), when+dt.timedelta(seconds=6)),
             "FRESCHEZZA_FINALE_NON_GARANTITA"),
        ):
            clock = iter(times)
            answer = r.kdd_get_latest_verified_dossier(
                self.drive_for(bundle), FOLDER, clock=lambda: next(clock))
            self.assertEqual((answer["stato"], answer["codice"]), (r.UNVERIFIABLE, expected))
            self.assertNotIn("contesto_kdd", answer)
        # Authentic semantic validation still rejects a rehashed bad identity.
        tampered = copy.deepcopy(bundle)
        packet = tampered["packet"]
        packet["evidenze_multifonte"]["economia"]["posizioni"][0]["identita"]["coingecko_id"] = "bitcoin"
        tampered["packet_sha256"] = self.bridge.digest(packet)
        result = r.kdd_get_latest_verified_dossier(self.drive_for(tampered), FOLDER, now=when)
        self.assertEqual((result["stato"], result["codice"]),
                         (r.UNVERIFIABLE, "VALIDATORE_KDD_NON_SUPERATO"))
        self.assertNotIn("contesto_kdd", result)


class ConnectorCaptureTests(unittest.TestCase):
    def setUp(self):
        from scripts import kdd_bridge_g2 as bridge
        from scripts import test_kdd_wallet_packet_g0 as fixtures

        self.bridge = bridge
        self.when = fixtures.T
        fixture = fixtures.WalletPacketG0Tests("test_wallet_first_all_assets_even_if_quote_missing")
        fixture.setUp()
        self.addCleanup(fixture.doCleanups)
        self.bundle = bridge.prepare(fixture.root, now=self.when, _fixture=True)
        self.capture = fixture.root / "capture"
        self.capture.mkdir()
        (self.capture / "blobs").mkdir()
        (self.capture / "prima-prove").mkdir()
        (self.capture / "dopo-prove").mkdir()
        self.files, self.blobs = publication_files(self.bundle, "captured")
        for file, (created, modified) in zip(self.files, (
                ("07:35:04.727", "07:34:05.155"), ("07:35:05.209", "07:34:05.091"))):
            file.update(createdTime="2026-11-21T"+created+"Z",
                        modifiedTime="2026-11-21T"+modified+"Z", version="3")
        self.write_capture()

    def write_capture(self, *, after=None, include_older=True):
        def normalized(row):
            names = {
                "id": "id", "name": "title", "mimeType": "mime_type", "parents": "parent_ids",
                "createdTime": "created_time", "modifiedTime": "modified_time",
                "headRevisionId": "head_revision_id", "sha256Checksum": "sha256_checksum",
                "md5Checksum": "md5_checksum", "size": "size_bytes",
            }
            return {names.get(key, key): value for key, value in row.items()}

        older, _ = publication_files(synth_handoff(
            when=self.when-dt.timedelta(hours=1)), "older")
        if not include_older:
            older = []
        for filename, files in (("prima.json", self.files),
                                ("dopo.json", self.files if after is None else after)):
            scan = {
                "folder_id": FOLDER,
                "pages": [
                    {"requested_page_token": None,
                     "response": {"files": list(map(normalized, older)), "next_page_token": "opaque"}},
                    {"requested_page_token": "opaque",
                     "response": {"files": list(map(normalized, files))}},
                ],
            }
            (self.capture / filename).write_bytes(r.canonical(scan))
        for folder in ("prima-prove", "dopo-prove"):
            for file in self.files:
                (self.capture / folder / (file["id"]+".json")).write_bytes(
                    r.canonical({"metadata": normalized(file)}))
        for file_id, raw in self.blobs.items():
            (self.capture / "blobs" / file_id).write_bytes(raw)

    def recover(self, when=None):
        reader = connector.ConnectorCaptureReader(FOLDER, self.capture)
        return r.kdd_get_latest_verified_dossier(reader, FOLDER, now=when or self.when)

    def test_observed_foldersync_timestamps_on_current_pair_with_real_bridge(self):
        plan = connector.plan_downloads(connector.ConnectorCaptureReader(FOLDER, self.capture))
        self.assertEqual([item["id"] for item in plan["file"]], ["captured-index", "captured"])
        for when, expected, status in (
            (self.when, r.RECOVERED, "RECENTE"),
            (self.when+dt.timedelta(hours=2), r.STALE, "SCADUTA"),
        ):
            with self.subTest(when=when):
                result = self.recover(when)
                self.assertEqual(result["stato"], expected)
                self.assertEqual(result["integrita_documento"], "VERIFICATA")
                self.assertEqual(result["integrita_origine"], "NON_AUTENTICATA")
                self.assertEqual(result["numero_controlli_versione"], 2)
                self.assertEqual(result["contesto_kdd"], self.bridge.read_context(
                    self.bundle, now=when, expected_sha256=self.bridge.digest(self.bundle)))
                self.assertTrue(result["limiti_analitici"]["lacune_da_verificare"])
                for label in ("mercato", "saldo"):
                    self.assertEqual(result["fonti_base"][label]["stato"], status)

    def test_connector_plans_only_indexed_pair_with_newer_orphan(self):
        newer = dict(self.bundle, preparato_utc=(self.when + dt.timedelta(seconds=1)).isoformat())
        (_, orphan), _ = publication_files(newer, "orphan")
        pair = self.files
        raw_ids = ["captured-index", "captured"]
        for orphan_in_first_scan in (True, False):
            with self.subTest(orphan_in_first_scan=orphan_in_first_scan):
                self.files = [*pair, orphan] if orphan_in_first_scan else pair
                self.write_capture(after=[*pair, orphan])
                reader = connector.ConnectorCaptureReader(FOLDER, self.capture)
                plan = connector.plan_downloads(reader)
                self.assertEqual([file["id"] for file in plan["file"]], raw_ids)
                reader = connector.ConnectorCaptureReader(FOLDER, self.capture)
                with mock.patch.object(reader, "download", wraps=reader.download) as download:
                    result = r.kdd_get_latest_verified_dossier(reader, FOLDER, now=self.when)
                self.assertEqual(result["stato"], r.RECOVERED)
                self.assertEqual(result["file_id"], "captured")
                self.assertEqual([call.args[0] for call in download.call_args_list], raw_ids)
                self.assertEqual(result["contesto_kdd"], self.bridge.read_context(
                    self.bundle, now=self.when, expected_sha256=self.bridge.digest(self.bundle)))

        self.files = [*pair, orphan]
        self.write_capture(after=[*pair, dict(orphan, version="4")])
        self.assertEqual(self.recover()["codice"], "INVENTARIO_CAMBIATO_DURANTE_LA_LETTURA")

    def test_connector_uses_read_clock_after_raw_capture(self):
        reader = connector.ConnectorCaptureReader(FOLDER, self.capture)
        clock = self.when
        raw_ids = []
        real_download = reader.download

        def download(file_id, **bounds):
            nonlocal clock
            raw_ids.append(file_id)
            raw = real_download(file_id, **bounds)
            clock = self.when + dt.timedelta(hours=2)
            return raw

        with mock.patch.object(reader, "download", side_effect=download):
            result = r.kdd_get_latest_verified_dossier(reader, FOLDER, clock=lambda: clock)
        self.assertEqual(raw_ids, ["captured-index", "captured"])
        self.assertEqual(result["stato"], r.STALE)
        self.assertEqual(result["codice"], "FONTI_BASE_SCADUTE")
        self.assertEqual(result["contesto_kdd"], self.bridge.read_context(
            self.bundle, now=clock, expected_sha256=self.bridge.digest(self.bundle)))

    def test_bad_timestamp_and_metadata_change_still_stop(self):
        valid = self.files
        self.files = [dict(valid[0], createdTime="2026-11-21T07:35:04.727"), valid[1]]
        self.write_capture()
        self.assertEqual(self.recover()["codice"], "TIMESTAMP_DRIVE_INVALIDO")
        self.files = valid
        changed = [dict(valid[0], modifiedTime="2026-11-21T07:34:04Z"), valid[1]]
        self.write_capture(after=changed)
        self.assertEqual(self.recover()["codice"], "INVENTARIO_CAMBIATO_DURANTE_LA_LETTURA")
        self.write_capture()
        point = self.capture / "dopo-prove/captured-index.json"
        receipt = json.loads(point.read_bytes())
        receipt["metadata"]["version"] = "4"
        point.write_bytes(r.canonical(receipt))
        self.assertEqual(self.recover()["codice"], "METADATI_PUNTUALI_DISCORDI_DA_INVENTARIO")

    def test_partial_publication_and_missing_raw_bytes_never_fall_back(self):
        files = self.files
        for row, code in ((files[1], "INDICE_CORRENTE_ASSENTE"),
                          (files[0], "DOSSIER_INDICIZZATO_NON_ARRIVATO")):
            with self.subTest(code=code):
                self.files = [row]
                self.write_capture(include_older=row is files[0])
                self.assertEqual(self.recover()["codice"], code)
        self.files = files
        self.write_capture()
        (self.capture / "blobs/captured").unlink()
        self.assertEqual(self.recover()["codice"], "BYTE_CONNETTORE_ASSENTI")

    def test_invalid_payload_rejected_even_with_preserved_modified_time(self):
        raw = self.blobs["captured"]
        altered = raw.replace(b'"ADA"', b'"XYZ"', 1)
        self.assertNotEqual(altered, raw)
        self.blobs["captured"] = altered
        # Even provider checksums for the altered version cannot supersede the index.
        provider = file_metadata(self.files[1]["name"], "captured", altered)
        self.files[1].update(sha256Checksum=provider["sha256Checksum"],
                             md5Checksum=provider["md5Checksum"])
        self.write_capture()
        result = self.recover()
        self.assertEqual(result["codice"], "BYTE_DOSSIER_DISCORDI_DA_INDICE")
        self.assertNotIn("contesto_kdd", result)

    def test_connector_cannot_invent_trash_state_or_skip_pages(self):
        path = self.capture / "prima.json"
        original = json.loads(path.read_bytes())
        incomplete = copy.deepcopy(original)
        incomplete["pages"].pop()
        path.write_bytes(r.canonical(incomplete))
        self.assertEqual(self.recover()["codice"], "PAGINA_CONNETTORE_ASSENTE")
        original["pages"][1]["response"]["files"][0].pop("trashed")
        path.write_bytes(r.canonical(original))
        point = self.capture / "prima-prove/captured-index.json"
        receipt = json.loads(point.read_bytes())
        receipt["metadata"].pop("trashed")
        point.write_bytes(r.canonical(receipt))
        self.assertEqual(self.recover()["codice"], "FILTRO_CANDIDATO_CONNETTORE_NON_DOCUMENTATO")

    def test_observed_normalization_requires_positive_evidence_for_exact_id(self):
        for phase in ("prima", "dopo"):
            path = self.capture / (phase + ".json")
            scan = json.loads(path.read_bytes())
            for row in scan["pages"][1]["response"]["files"]:
                row["parent_ids"] = None
                row.pop("trashed")
                row.pop("version")
                receipt_path = self.capture / (phase + "-prove") / (row["id"]+".json")
                receipt = json.loads(receipt_path.read_bytes())
                receipt["metadata"].pop("trashed")
                receipt["metadata"].pop("version")
                query = f"'{FOLDER}' in parents and trashed = false and name = '{row['title']}'"
                receipt["search"] = {"query": query, "results": [
                    {"id": "different-id", "title": row["title"]}]}
                receipt_path.write_bytes(r.canonical(receipt))
            path.write_bytes(r.canonical(scan))
        self.assertEqual(self.recover()["codice"], "STATO_CESTINO_NON_ATTESTATO_DAL_CONNETTORE")
        for phase in ("prima", "dopo"):
            for path in (self.capture / (phase + "-prove")).iterdir():
                receipt = json.loads(path.read_bytes())
                receipt["search"]["results"][0]["id"] = receipt["metadata"]["id"]
                if receipt["metadata"]["id"] == "captured":
                    receipt["search"]["results"][0]["size_bytes"] = int(receipt["metadata"]["size_bytes"])
                path.write_bytes(r.canonical(receipt))
        answer = self.recover()
        self.assertEqual(answer["stato"], r.RECOVERED)
        self.assertEqual(answer["stabilita_versioni_drive"], "NON_ATTESTATA")
        self.assertEqual(answer["numero_controlli_versione"], 0)
        self.assertEqual(answer["attestazioni_drive"]["captured"],
                         {"cartella": "METADATI_PROVIDER", "cestino": "FILTRO_PROVIDER"})
        self.assertFalse(answer["atomicita_inventario"])

    def assert_filter_rejected_before_download(self, rows, expected):
        for phase in ("prima", "dopo"):
            path = self.capture / (phase + ".json")
            scan = json.loads(path.read_bytes())
            for row in scan["pages"][1]["response"]["files"]:
                row.pop("trashed")
                receipt_path = self.capture / (phase + "-prove") / (row["id"] + ".json")
                receipt = json.loads(receipt_path.read_bytes())
                receipt["metadata"].pop("trashed")
                receipt["search"] = {
                    "query": connector._candidate_query(FOLDER, row["title"]),
                    "results": rows(row) if row["id"] == "captured" else [
                        {"id": row["id"], "title": row["title"]}],
                }
                receipt_path.write_bytes(r.canonical(receipt))
            path.write_bytes(r.canonical(scan))

        reader = connector.ConnectorCaptureReader(FOLDER, self.capture)
        with mock.patch.object(reader, "download", wraps=reader.download) as download:
            result = r.kdd_get_latest_verified_dossier(reader, FOLDER, now=self.when)
        self.assertEqual((result["stato"], download.call_count), (r.UNVERIFIABLE, 0))
        self.assertEqual(result["codice"], expected)
        self.assertNotIn("contesto_kdd", result)

        process = subprocess.run([sys.executable, "-S", "-B", "-m", "scripts.kdd_drive_connector",
                                  "plan", FOLDER, str(self.capture)],
                                 capture_output=True, text=True, timeout=10)
        plan = json.loads(process.stdout)
        self.assertEqual((process.returncode, plan["stato"], plan["codice"]),
                         (2, r.UNVERIFIABLE, expected))
        self.assertNotIn("file", plan)

    def test_filter_rejects_conflicting_size_before_any_download(self):
        self.assert_filter_rejected_before_download(
            lambda row: [{"id": row["id"], "title": row["title"],
                          "size_bytes": int(row["size_bytes"]) + 1}],
            "DIMENSIONE_FILTRO_CONNETTORE_DISCORDE")

    def test_filter_rejects_two_names_for_same_id_before_any_download(self):
        self.assert_filter_rejected_before_download(
            lambda row: [{"id": row["id"], "title": row["title"]},
                         {"id": row["id"], "title": "altro-nome.json"}],
            "IDENTITA_FILTRO_CONNETTORE_DISCORDE")

    def test_checkout_module_entry_point_runs_as_separate_python_process(self):
        command = [sys.executable, "-B", "-m", "scripts.kdd_drive_connector"]
        for action in ("plan", "validate"):
            with self.subTest(action=action):
                process = subprocess.run([*command, action, FOLDER, str(self.capture)],
                                         capture_output=True, text=True, timeout=10)
                self.assertEqual(process.returncode, 0, process.stderr)
                result = json.loads(process.stdout)
                if action == "plan":
                    self.assertEqual(result["stato"], "PIANO_DOWNLOAD")
                else:
                    self.assertEqual(result["integrita_documento"], "VERIFICATA")
                    self.assertEqual(result["contesto_kdd"]["schema"], "kdd_gpt_read_context_v001")




class EconomicCircuitTests(unittest.TestCase):
    def setUp(self):
        from scripts.test_kdd_drive_exchange import DriveUIHandoffTests
        self.fixture=DriveUIHandoffTests("test_kdd91_external_usdc_funding_and_real_sqlite_review")
        self.fixture.setUp()
        self.addCleanup(self.fixture.doCleanups)
        self.original=self.fixture.original
        self.sync=self.fixture.sync
        self._persist_bundle=self.fixture._persist_bundle

    def test_kdd252629_ordinary_chat_connector_capture_deposit_and_review(self):
        """Keep the original positive exact-search regression."""
        self._exercise_chat_proposal_capture(predicate=False)

    def test_kdd2526_folder_predicate_real_connector_shape(self):
        """Reproduce omitted trashed + empty exact search; reuse KDD-24 proof."""
        self._exercise_chat_proposal_capture(predicate=True)

    def _exercise_chat_proposal_capture(self, *, predicate):
        """Actual chat adapter, genuine original bridge; provider captures synthetic."""
        from pathlib import Path
        from urllib.parse import urlencode
        from kdd24_folder_proof import CONTROL_CURSOR
        from scripts import kdd_bridge_g2 as bridge
        from scripts import test_kdd_bridge_g2 as fixtures
        moment=fixtures.T
        origin=self.fixture._prospective_fixture(moment)
        a=self.fixture._prospective_proposal(origin,moment)
        a["proposta_id"]="CHAT-DATED-A"
        b=self.fixture._prospective_proposal(origin,moment+dt.timedelta(seconds=1))
        b["proposta_id"]="CHAT-DATED-B"
        archive_id,return_id,obs_id="archive123","return123","observations123"
        capture=self.original.home/"chat-proposal-capture"
        when=moment+dt.timedelta(seconds=10)
        def meta(name,ident,data,folder,stamp=when):
            return {**file_metadata(name,ident,data,stamp),"parents":[folder]}
        def capture_folder(kind,folder,rows,*,after=None):
            path=capture/kind
            for sub in ("blobs","prima-prove","dopo-prove"):
                (path/sub).mkdir(parents=True,exist_ok=True)
            if predicate:
                control={"error_code":"INVALID_ARGUMENT","page_size":100,
                    "error":"HTTPError: 400: {'location': 'pageToken'} Request URL: https://www.googleapis.com/drive/v3/files?"+
                        urlencode({"q":f"'{folder}' in parents and trashed=false","pageToken":CONTROL_CURSOR,
                                   "fields":"nextPageToken,incompleteSearch,files(id,name)","pageSize":100})}
                (path/"controllo-predicato.json").write_bytes(r.canonical(control))
            for phase,files in (("prima",rows),("dopo",rows if after is None else after)):
                listing=[]
                for metadata,data in files:
                    point=dict(metadata);point.pop("trashed",None)
                    listing.append(point)
                    receipt={"metadata":point,
                       "search":{"query":connector._candidate_query(folder,point["name"]),
                                 "results":[] if predicate else [point],"next_page_token":None}}
                    (path/(phase+"-prove")/(point["id"]+".json")).write_bytes(r.canonical(receipt))
                    (path/"blobs"/point["id"]).write_bytes(data)
                scan={"folder_id":folder,"pages":[
                    {"requested_page_token":None,"response":{"files":[],"next_page_token":"opaque"}},
                    {"requested_page_token":"opaque","response":{"files":listing,"next_page_token":None}}]}
                (path/(phase+".json")).write_bytes(r.canonical(scan))
        raw_origin=bridge.canonical(origin)+b"\n"
        title,idx_name,manifest=index.publication(origin,raw_origin)
        idx_bytes=index.canonical(manifest)+b"\n"
        capture_folder("observations",obs_id,[(meta(idx_name,"index001",idx_bytes,obs_id),idx_bytes)])
        capture_folder("updates","updates123",[])
        capture_folder("dossiers","dossiers123",[])
        def sources():
            return connector.observation_sources(capture,obs_id,"dossiers123","updates123")
        with self.assertRaisesRegex(ValueError,"transito"):
            connector.dossier_step(sources(),now=when)
        capture_folder("dossiers","dossiers123",[(meta(title,"dossier001",raw_origin,"dossiers123"),raw_origin)])
        for ident in (None,"dossier001"):
            verified=connector.dossier_step(sources(),ident,now=when)
            self.assertEqual(verified["sha256_byte"],hashlib.sha256(raw_origin).hexdigest())
            self.assertEqual(verified["contesto_kdd"]["snapshot_id"],origin["packet_sha256"])
        old_name=index.names(*index.INDEX.fullmatch(idx_name).groups())[0]
        conflict=sources()
        conflict.before.append({"name":old_name,"id":"duplicate"})
        for operation in (lambda:r._select_candidates(conflict.before),
                          lambda:connector.dossier_step(conflict,"dossier001",now=when),
                          lambda:connector._proposal_origin(conflict,a)):
            with self.assertRaisesRegex(r.EvidenceFailure,"DOPPIA_PUBBLICAZIONE"):
                operation()
        def step(p):
            return connector.proposal_deposit_step(p,origin,archive_folder=archive_id,
                return_folder=return_id,capture=capture,now=when)
        def emitted(result):
            raw=Path(result["file_locale"]).read_bytes()
            self.assertEqual(hashlib.sha256(raw).hexdigest(),result["sha256_byte"])
            self.assertTrue(result["richiede_file_uri"])
            self.assertNotIn("file_uri",result["args"])
            return raw
        # Nomi diversi possono individuare lo stesso originale. Il numero di
        # ricerche positive non misura il numero di file nell'archivio.
        if not predicate:
            original_capture=capture
            capture=capture.parent/"varianti-proposta"
            capture_folder("return",return_id,[])
            for action in ("MANTENERE","RINVIARE","ALLEGGERIRE","RUOTARE"):
                with self.subTest(action=action):
                    variant=self.fixture._prospective_proposal(origin,moment)
                    passive=action in ("MANTENERE","RINVIARE")
                    if passive:
                        for item in variant["posizioni"]:
                            item["azione"]=action
                        variant["confronto_prospettico"]["alternativa"]=dict(variant["confronto_prospettico"]["principale"])
                        variant["confronto_prospettico"]["principale"].update(
                            variazioni_quantita={},costo_eur_ipotetico="0")
                    else:
                        variant["posizioni"][0]["azione"]=action
                    name,data=bridge.prepare_drive_proposal(variant,origin,now=when)
                    interim=bridge.proposal_archive_name(variant,data,prior=True)
                    legacy=bridge.proposal_archive_name(variant,data,legacy=True)
                    self.assertEqual(name==interim,passive)
                    for title in dict.fromkeys((name,interim,legacy)):
                        row=meta(title,"unique-file",data,archive_id)
                        capture_folder("archive",archive_id,[(row,data)])
                        result=step(variant)
                        self.assertEqual(result["folder_id"],return_id)
                        recovered,ref=bridge.read_proposal_return(emitted(result),now=when)
                        self.assertEqual(recovered,variant)
                        self.assertEqual((ref["file_id"],ref["nome"]),("unique-file",title))
                    capture_folder("archive",archive_id,[
                        (meta(name,"first-file",data,archive_id),data),
                        (meta(legacy,"second-file",data,archive_id),data)])
                    with self.assertRaisesRegex(r.EvidenceFailure,"DOPPIO_ORIGINALE"):
                        step(variant)
            capture=original_capture
        self.assertEqual(step(a)["stato"],"ACQUISIRE_INVENTARIO")
        capture_folder("archive",archive_id,[])
        x=step(a)
        self.assertEqual((x["tool"],x["args"]["parent_folder_id"]),("upload_file",archive_id))
        raw_a=emitted(x);meta_a=meta(x["nome"],"archive-file-a",raw_a,archive_id)
        # Re-read provider data, only then plan creation of current.
        capture_folder("archive",archive_id,[(meta_a,raw_a)])
        if predicate:
            control_path=capture/"archive"/"controllo-predicato.json"
            control_bytes=control_path.read_bytes()
            # Without the established positive folder proof, no write or
            # original-recovery success can result from an empty search.
            control_path.unlink()
            self.assertEqual(step(a)["stato"],"ACQUISIRE_CONTROLLO_PREDICATO")
            original_step=lambda:connector.proposal_original_step(archive_folder=archive_id,
                proposal_id=meta_a["id"],capture=capture,now=when)
            self.assertEqual(original_step()["stato"],"ACQUISIRE_CONTROLLO_PREDICATO")
            control_path.write_bytes(control_bytes)
            self.assertEqual(original_step()["stato"],"ORIGINALE_PROPOSTA_VERIFICATO")
            # No re-deposit of A. The next step is the return inventory.
            # Reject a different provider predicate, not just malformed JSON.
            invalid=json.loads(control_bytes)
            invalid["error"]=invalid["error"].replace("trashed%3Dfalse","trashed%3Dtrue")
            self.assertNotEqual(invalid,json.loads(control_bytes))
            control_path.write_bytes(r.canonical(invalid))
            for operation in (lambda:step(a),original_step):
                with self.assertRaisesRegex(r.EvidenceFailure,"PREDICATO_CARTELLA_DRIVE_NON_ATTESTATO"):
                    operation()
            control_path.write_bytes(control_bytes)
            path=capture/"archive"/"prima-prove"/(meta_a["id"]+".json")
            original_receipt=path.read_bytes()
            for field,value in (("trashed",True),("parents",["wrong-parent"]),("size","1"),
                                ("sha256Checksum","0"*64),("name","wrong-name.json")):
                receipt=json.loads(original_receipt);receipt["metadata"][field]=value
                path.write_bytes(r.canonical(receipt))
                for operation in (lambda:step(a),original_step):
                    with self.assertRaises(r.EvidenceFailure):operation()
            path.write_bytes(original_receipt)
            # Proof is separate for each scan; absent or changed candidates stop.
            capture_folder("archive",archive_id,[(meta_a,raw_a)],after=[])
            with self.assertRaisesRegex(r.EvidenceFailure,"FILE_MUTATO_O_NON_PRESENTE"):
                original_step()
            capture_folder("archive",archive_id,[(meta_a,raw_a)],
                after=[(dict(meta_a,modifiedTime=(when+dt.timedelta(seconds=1)).isoformat()),raw_a)])
            with self.assertRaisesRegex(r.EvidenceFailure,"FILE_MUTATO_O_NON_PRESENTE"):
                original_step()
            capture_folder("archive",archive_id,[(meta_a,raw_a)])
            self.assertEqual(original_step()["stato"],"ORIGINALE_PROPOSTA_VERIFICATO")
        self.assertEqual(step(a)["stato"],"ACQUISIRE_INVENTARIO")
        capture_folder("return",return_id,[])
        x=step(a)
        self.assertEqual((x["tool"],x["args"]["file_name"]),("upload_file",bridge.PROPOSAL_RETURN_NAME))
        ret_a=emitted(x)
        self.assertEqual(bridge.read_proposal_return(ret_a,now=when)[0],a)
        ret_meta=meta(x["nome"],"fixed-return-id",ret_a,return_id)
        capture_folder("return",return_id,[(ret_meta,ret_a)])
        self.assertEqual(step(a)["stato"],"ORIGINALE_E_RITORNO_VERIFICATI_SU_DRIVE")
        x=step(b)
        self.assertEqual((x["tool"],x["folder_id"]),("upload_file",archive_id))
        raw_b=emitted(x);meta_b=meta(x["nome"],"archive-file-b",raw_b,archive_id)
        originals=[(meta_a,raw_a),(meta_b,raw_b)]
        capture_folder("archive",archive_id,originals)
        x=step(b)
        self.assertEqual((x["tool"],x["args"]["fileId"]),("update_file","fixed-return-id"))
        self.assertEqual(x["precedente_sha256"],hashlib.sha256(ret_a).hexdigest())
        ret_b=emitted(x)
        capture_folder("return",return_id,[(meta(x["nome"],"fixed-return-id",ret_b,return_id),ret_b)])
        self.assertEqual(step(b)["stato"],"ORIGINALE_E_RITORNO_VERIFICATI_SU_DRIVE")
        self.assertEqual(step(a)["stato"],"ARCHIVIATA_NON_CORRENTE")
        # No return update on ambiguity or a damaged read-back.
        capture_folder("archive",archive_id,originals+[(dict(meta_b,id="duplicate-b"),raw_b)])
        with self.assertRaises(r.EvidenceFailure):step(b)
        capture_folder("archive",archive_id,[(meta_a,raw_a),(meta_b,raw_b+b" ")])
        with self.assertRaises(r.EvidenceFailure):step(b)
        capture_folder("archive",archive_id,originals)
        # Same normalized metadata predicate evidence retained from prior PR107.
        point=dict(id=meta_a["id"],title=meta_a["name"],parent_ids=meta_a["parents"],
                   mime_type=meta_a["mimeType"],size=meta_a["size"],
                   created_time=meta_a["createdTime"],modified_time=meta_a["modifiedTime"],
                   sha256_checksum=meta_a["sha256Checksum"])
        search=dict(query=connector._candidate_query(archive_id,meta_a["name"]),results=[point])
        self.assertEqual(connector.proposal_metadata_from_connector(point,archive_id,meta_a["name"],search=search),
            {k:v for k,v in meta_a.items() if k!="md5Checksum"})
        with self.assertRaises(r.EvidenceFailure):
            connector.proposal_metadata_from_connector(point,archive_id,meta_a["name"],search=dict(search,results=[]))
        # Recover selected A, not the current B; bind origin via authentic index.
        when=moment+dt.timedelta(days=2)
        original=connector.proposal_original_step(archive_folder=archive_id,
                    proposal_id=meta_a["id"],capture=capture,now=when)
        self.assertEqual(original["snapshot_id"],origin["packet_sha256"])
        self.assertEqual(original["versione_sha256"],bridge.digest(a))
        early=self.fixture._prospective_fixture(moment+dt.timedelta(days=1,minutes=1),missing=("ADA",))
        late=self.fixture._prospective_fixture(moment+dt.timedelta(days=1,minutes=2))
        observations=[]
        for packet,prefix in ((origin,"origin"),(late,"later"),(early,"earlier")):
            files,blobs=publication_files(packet,prefix)
            observations.extend((dict(m,parents=[obs_id]),blobs[m["id"]]) for m in files)
        capture_folder("observations",obs_id,observations)
        def review(partial=False):
            return connector.proposal_review_step(archive_folder=archive_id,
                proposal_id=meta_a["id"],observation_folder=obs_id,capture=capture,
                now=when,allow_partial=partial)
        result=review()
        self.assertEqual(result["snapshot_successivo"],early["packet_sha256"])
        self.assertEqual(result["stato"],"COPERTURA_INCOMPLETA")
        self.assertIn("ADA",result["asset_non_comparabili"])
        self.assertEqual(result["copertura_ricerca"]["pertinenti_dopo_orizzonte"],2)
        self.assertEqual(result["copertura_ricerca"]["file_non_acquisiti"],[])
        self.assertEqual(result["preregistrazione"],"DOCUMENTO_DRIVE_CONSERVATO_PRIMA_DELL_OSSERVAZIONE")
        (capture/"observations"/"blobs"/"earlier").unlink()
        self.assertEqual(review()["stato"],"ACQUISIRE_BYTE")
        provisional=review(True)
        self.assertEqual(provisional["snapshot_successivo"],late["packet_sha256"])
        self.assertEqual(provisional["selezione_fotografia"],"PRIMA_TRA_LE_LETTE_NON_CONCLUSIVA")
        self.assertEqual(provisional["copertura_ricerca"]["stato_selezione"],"PROVVISORIA_FILE_NON_ACQUISITI")
        self.assertTrue(any("earlier" in x for x in provisional["copertura_ricerca"]["file_non_acquisiti"]))
        self.assertEqual(provisional["esecuzione"],"NON_ATTESTATA")

    def test_kdd12_explicit_fee_queue_export_replay(self):
        import contextlib
        from decimal import Decimal
        from scripts import kdd27_runtime as rt, kdd_drive_exchange as ex
        from scripts import kdd_bridge_g2 as bridge, kdd_gpt_drive_retriever as retriever
        from scripts import test_kdd_bridge_g2 as fixtures
        origin=self.original.bundle
        self._persist_bundle(origin)
        oid=origin["packet_sha256"]
        now=[fixtures.T+dt.timedelta(hours=2)]
        root=self.original.home/"kdd12-monitor"
        real_instant=rt.instant; real_checked=bridge.checked_now
        prices={"ADAUSDC":"10","ADAUSD":"10","ETHEUR":"20","USDCUSD":"1","USDCEUR":"1","USDEUR":"1"}
        pairs={key:{"wsname":name,"altname":key,"status":"online","lot_decimals":3,"pair_decimals":2,
                    "ordermin":"0.001","costmin":"0.01","tick_size":"0.01"}
               for key,name in {"ADAUSDC":"ADA/USDC","ADAUSD":"ADA/USD","ETHEUR":"ETH/EUR",
                                "USDCUSD":"USDC/USD","USDCEUR":"USDC/EUR","USDEUR":"USD/EUR"}.items()}
        calls=[]
        def upstream(endpoint,**kw):
            if endpoint=="AssetPairs":return pairs
            if endpoint=="Ticker":return {k:{"a":[v],"b":[v],"c":[v],"o":v,"v":["1","100000"]} for k,v in prices.items()}
            self.assertEqual(endpoint,"Depth")
            k=kw["pair"]
            return {k:{"bids":[[prices[k],"1000"]],"asks":[[prices[k],"1000"]]}}
        def balance(ep):
            self.assertEqual(ep,"BalanceEx")
            return {"ADA":{"balance":"100","hold_trade":"5"},"XETH":{"balance":"50"},"USDC":{"balance":"200"}}
        def fee(ep,*,pair):
            self.assertEqual(ep,"TradeVolume");calls.append(pair)
            return {"fees":{k:{"fee":v} for k,v in {"ADAUSDC":"0.4","ADAUSD":"0.3","USDCUSD":"0.2"}.items()},
                    "fees_maker":{"ADAUSDC":{"fee":"0.1"}}}
        kwargs=dict(balance_fetch=balance,kraken_client=upstream,spot_fee_fetch=fee,clock=lambda:now[0],pause=lambda _:None)
        with contextlib.ExitStack() as stack:
            for obj,k,val in ((rt,"private_root",lambda:root),
                              (rt,"instant",lambda n=None:real_instant(now[0] if n is None else n)),
                              (bridge,"checked_now",lambda n=None:real_checked(now[0] if n is None else n))):
                stack.enter_context(mock.patch.object(obj,k,val))
            store=rt.Store()
            with self.assertRaises(ValueError):
                store.enqueue_economic(oid,["ADA"],spot_fees_export=True)
            message=ex.handle("evidenze",bridge.canonical({"snapshot_origine":oid,"tokens":["ADA"],"spot_fees_private":True,"spot_fees_export":True}))
            rid=message.rsplit(" ",1)[-1]
            self.assertEqual(calls,[])
            store.process_queue(lambda s,r,unused:rt._real_economic_producer(s,r,**kwargs),now=now[0])
            row=store.dossier_status(rid)[0]
            self.assertTrue(row["handoff_file"],row)
            raw=(self.sync/row["handoff_file"]).read_bytes()
            reader=FakeDrive(pages_from([file_metadata(row["handoff_file"],rid,raw,when=now[0])]),{rid:raw})
            got=retriever.kdd_get_economic_evidence(reader,FOLDER,origin,rid,expected_origin_sha=bridge.digest(origin),clock=lambda:now[0])
            self.assertEqual(got["stato"],"EVIDENZA_RECUPERATA",got.get("codice"))
            evidence=got["evidenza"]
            self.assertEqual(len(calls),1)
            view=bridge.wallet.economic_evidence_at_read(evidence,now[0],origin_snapshot_id=oid)
            choices={b["percorso"]["modello"]:i for i,b in view["alternative_books"].items()}
            self.assertEqual(view["commissioni_spot"]["stato"],"RECENTE")
            self.assertEqual(got["contesto_kdd"]["evidenze_mirate_alla_lettura"]["commissioni_spot"]["stato"],"RECENTE")
            def op(model):return {"token":"ADA","lato":"buy","input":"100","fee_rates":"PERSONALI","percorso_id":choices[model]}
            plan=copy.deepcopy(self.original.plan)
            plan.update(schema=bridge.SCHEMA_ECONOMIC,proposta_id="KDD12-SYNTH",
                        creato_utc=now[0].isoformat(timespec="seconds"),evidenze_sha256=got["evidenze_sha256"],
                        confronto_prospettico={"stato":"SIMULAZIONE_USDC","orizzonte_utc":(now[0]+dt.timedelta(hours=1)).isoformat(),
                            "scenari":{"principale":{"operazioni":[op("NATIVO")]},"alternativa":{"operazioni":[op("MANUALE_DUE_GAMBE")]}}})
            plan["posizioni"]=plan["posizioni"][:2]
            for r in plan["posizioni"]:r["azione"]="INCREMENTARE" if r["token"]=="ADA" else "MANTENERE"
            comp=bridge.prospective_comparison(plan,origin,economic_evidence=evidence)
            self.assertEqual(Decimal(comp["scenari"]["principale"]["fee_simulate_tariffe_personali_eur"]),Decimal("0.4"))
            bridge.require_current_evidence(plan,origin,evidence)
            # Local-only consent must not publish the annex.
            local=rt.Store(self.original.home/"kdd12-local")
            lid=local.enqueue_economic(oid,["ADA"],spot_fees_private=True)["request_id"]
            local.process_queue(lambda s,r,unused:rt._real_economic_producer(s,r,**kwargs),now=now[0])
            lr=local.dossier_status(lid)[0]
            self.assertEqual(lr["publication_state"],"PRIVATO_LOCALE_NON_AUTORIZZATO_AL_TRASFERIMENTO")
            self.assertIsNone(lr["handoff_file"])
            le=rt.read_economic_evidence(request_id=lid,root=local.root)["payload"]
            with self.assertRaises(bridge.BridgeError):ex.export_economic_evidence(le,clock=lambda:now[0])
            self.assertEqual(len(calls),2)
            pub=store.enqueue_economic(oid,["ADA"])["request_id"]
            store.process_queue(lambda s,r,unused:rt._real_economic_producer(s,r,**kwargs),now=now[0])
            self.assertNotIn("commissioni_spot",rt.read_economic_evidence(request_id=pub,root=root)["payload"])
            self.assertEqual(len(calls),2)
            for db in (store,local):
                with db.connection() as c:self.assertEqual(c.execute("SELECT COUNT(*) FROM jobs").fetchone()[0],0)
            now[0]+=dt.timedelta(seconds=301)
            self.assertEqual(bridge.prospective_comparison(plan,origin,economic_evidence=evidence),comp)
            with self.assertRaises(bridge.BridgeError):bridge.require_current_evidence(plan,origin,evidence)
            self.assertEqual((self.sync/row["handoff_file"]).read_bytes(),raw)

    def test_mobile_public_alias_to_chrome(self):
        self.test_kdd28_targeted_v004_real_archive_and_expiry(mobile=True)

    def test_kdd28_targeted_v004_real_archive_and_expiry(self,mobile=False):
        import contextlib
        from scripts import kdd27_runtime as rt, kdd27_service as service
        from scripts import kdd_drive_exchange as ex, kdd_bridge_g2 as bridge
        from scripts import test_kdd_bridge_g2 as fixtures
        from scripts import kdd_gpt_drive_retriever as retriever
        import kraken_futures_readonly as fr
        origin=self.original.bundle
        self._persist_bundle(origin)
        oid=origin["packet_sha256"]
        now=[fixtures.T+dt.timedelta(hours=2)]
        root=self.original.home/"futures-monitor"
        real_instant=rt.instant; real_checked=bridge.checked_now
        pairnames={"ADAUSDC":"ADA/USDC","ETHEUR":"ETH/EUR","SOLUSDC":"SOL/USDC",
                   "USDCEUR":"USDC/EUR","USDEUR":"USD/EUR","USDCUSD":"USDC/USD"}
        pairs={k:{"wsname":v,"altname":k,"status":"online"} for k,v in pairnames.items()}
        prices={"ADAUSDC":"10","ETHEUR":"20","SOLUSDC":"4",
                "USDCEUR":"0.9","USDEUR":"0.9","USDCUSD":"1"}
        calls=[]
        def upstream(endpoint,**kw):
            calls.append(endpoint)
            if endpoint=="AssetPairs":return pairs
            if endpoint=="Ticker":
                return {k:{"a":[v],"b":[v],"c":[v],"o":v,"v":["1","100000"]} for k,v in prices.items()}
            if endpoint!="Depth":raise AssertionError(endpoint)
            k=kw["pair"]
            return {k:{"bids":[[prices[k],"10000"]],"asks":[[prices[k],"10000"]]}}
        def balance(*args,**kwargs):
            calls.append("BalanceEx")
            return {"ADA":{"balance":"100","hold_trade":"5"},"XETH":{"balance":"50"},"USDC":{"balance":"200"}}
        def private(endpoint,params):
            calls.append(endpoint)
            cash={"type":"multiCollateralMarginAccount","balanceValue":"1000","portfolioValue":"1000",
                  "collateralValue":"1000","marginEquity":"1000","initialMargin":"0",
                  "initialMarginWithOrders":"0","maintenanceMargin":"0",
                  "currencies":{"USD":{"quantity":"1000","value":"1000","collateral":"1000","available":"1000"}}}
            return {"result":"success","serverTime":now[0].isoformat(),fr.FIELDS[endpoint]:{"flex":cash} if endpoint=="accounts" else []}
        def public(url,timeout):
            calls.append(url)
            data={"result":"success","serverTime":now[0].isoformat()}
            syms={"PF_XBTUSD":"XBT","PF_SOLUSD":"SOL"}
            if url.endswith("/instruments"):
                data["instruments"]=[{"symbol":k,"base":v,"pair":v+":USD","quote":"USD","type":"flexible_futures",
                    "tradfi":False,"contractSize":1,"tickSize":0.1,"tradeable":True} for k,v in syms.items()]
            elif url.endswith("/tickers"):
                data["tickers"]=[{"symbol":k,"pair":v+":USD","suspended":False,"lastTime":now[0].isoformat(),
                    "markPrice":100,"indexPrice":100,"fundingRate":0,"fundingRatePrediction":0,"relativeFundingRate":0} for k,v in syms.items()]
            elif "orderbook?symbol=" in url:
                data["orderBook"]={"bids":[[100,100]],"asks":[[100,100]]}
            else:raise AssertionError(url)
            if mobile:
                if "instruments" in data:
                    data["instruments"][0].update(base="BTC",pair="BTC:USD")
                if "tickers" in data:
                    data["tickers"][0]["tag"]="perpetual"
                if "orderBook" in data:
                    data["orderBook"]["bids"].insert(0,[99,100])
            return json.dumps(data).encode()
        with contextlib.ExitStack() as stack:
            for obj,k,val in ((rt,"private_root",lambda:root),
                              (rt,"instant",lambda n=None:real_instant(now[0] if n is None else n)),
                              (bridge,"checked_now",lambda n=None:real_checked(now[0] if n is None else n))):
                stack.enter_context(mock.patch.object(obj,k,val))
            store=rt.Store()
            rid=store.enqueue_economic(oid,["ADA","ETH","SOL"],futures_contracts=["PF_XBTUSD","PF_SOLUSD"],wallet_mode="SEPARATO",futures_private=True,futures_export=True)["request_id"]
            kwargs=dict(balance_fetch=balance,kraken_client=upstream,clock=lambda:now[0],pause=lambda _:None,
                        futures_fetch=private,futures_request=public)
            # Explicit author consent is independent of trial enrollment.
            self.assertEqual(calls,[])
            import kdd_saldi as ks
            def history_rows(first,stamp):
                def row(i,kind,asset,old,new,**kw):
                    return {"id":first+i,"date":stamp.isoformat(),"info":kind,"asset":asset,
                            "margin_account":"flex","old_balance":old,"new_balance":new,**kw}
                trade="synthetic-fill-"+str(first)
                liquidation="synthetic-liquidation-"+str(first)
                transfer="internal-spot-"+str(first)
                return [
                    row(0,"futures trade","PF_XBTUSD","0","1",execution=trade,trade_price="100",realized_pnl="10",fee="2"),
                    row(1,"futures trade","USD","1000","1008",execution=trade,realized_pnl="10",fee="2"),
                    row(2,"funding rate change","USD","1008","1007",contract="PF_XBTUSD",realized_funding="-1"),
                    row(3,"futures liquidation","PF_XBTUSD","1","0",execution=liquidation,trade_price="95",realized_pnl="-5",liquidation_fee="2"),
                    row(4,"futures liquidation","USD","1007","1000",execution=liquidation,realized_pnl="-5",liquidation_fee="2"),
                    row(5,"cross-exchange transfer","USD","1000","1050",booking_uid=transfer,fee="0"),
                    row(6,"transfer","USD","1050","1040",booking_uid="wallet-transfer-"+str(first),fee="0"),
                    row(7,"transfer","USD","0","10",booking_uid="wallet-transfer-"+str(first),margin_account="holding",fee="0"),
                ], [{"fill_id":trade,"symbol":"PF_XBTUSD","side":"buy","size":"1","price":"100","fillTime":stamp.isoformat(),"fillType":"taker"},
                    {"fill_id":liquidation,"symbol":"PF_XBTUSD","side":"sell","size":"1","price":"95","fillTime":stamp.isoformat(),"fillType":"liquidation"}]
            def archive_history(rows,fills,rid,after=None):
                raw=fr.capture_history(authorized=True,clock=lambda:now[0],after_id=after,
                    fetch=lambda endpoint,params: {"result":"success","serverTime":now[0].isoformat(),"fills":fills}
                     if endpoint=="fills" else {"accountUid":"synthetic-account","logs":rows})
                self.assertEqual(raw["stato"],"OSSERVATO")
                payload=rt.encode(raw);sha=rt.sha(payload);stamp=rt.iso(now[0])
                uid=rt.sha(rt.encode([rid,"futures_account_history",stamp,sha]))
                with store.connection() as c:
                    c.execute("INSERT INTO observations VALUES(?,?,?,?,?,?,?,?,?)",
                        (uid,rid,"futures_account_history",stamp,stamp,sha,rt.sqlite3.Binary(rt.zlib.compress(payload)),len(payload),"OSSERVATO"))
                    c.commit()
            rows,fills=history_rows(1,now[0]-dt.timedelta(minutes=1))
            archive_history(rows,fills,"history-a")
            archive_history(rows,fills,"history-b")
            spot_rows=[{"txid":"synthetic-ledger-1","refid":"internal-spot-1","type":"transfer","subtype":"spottofutures",
                        "asset":"USD","time":rows[5]["date"],"amount":"-50","fee":"0","balance":"100"}]
            stack.enter_context(mock.patch.object(ks,"_read_ledger",return_value={"righe":spot_rows,"finestre":[]}))
            with store.connection() as c:
                self.assertEqual(c.execute("SELECT COUNT(*) FROM jobs").fetchone()[0],0)
            result=rt._real_economic_producer(store,rid,**kwargs)
            self.assertEqual(result["economic_status"],"PRONTO_LOCALE")
            raw=(self.sync/result["handoff_file"]).read_bytes()
            reader=FakeDrive(pages_from([file_metadata(result["handoff_file"],rid,raw,when=now[0])]),{rid:raw})
            got=retriever.kdd_get_economic_evidence(reader,FOLDER,origin,rid,
                expected_origin_sha=bridge.digest(origin),clock=lambda:now[0])
            self.assertEqual(got["stato"],"EVIDENZA_RECUPERATA",got.get("codice"))
            evidence=got["evidenza"]
            p=copy.deepcopy(self.original.plan)
            p.update(schema=bridge.SCHEMA_FUTURES,proposta_id="KDD28-SYNTH",
                     creato_utc=now[0].isoformat(timespec="seconds"),evidenze_sha256=got["evidenze_sha256"],
                     confronto_prospettico={"stato":"SIMULAZIONE_SPOT_FUTURES",
                       "orizzonte_utc":(now[0]+dt.timedelta(hours=1)).isoformat(),
                       "percorsi_relativi":{"ADA":["1"],"ETH":["1"],"BTC":["1.1"],"SOL":["1.2"]},
                       "scenari":{"principale":{"operazioni":[],"operazioni_futures":[
                         {"contratto":"PF_XBTUSD","delta_base":"-1","fee_rate":"0","mode":"cross","leva":None},
                         {"contratto":"PF_SOLUSD","delta_base":"1","fee_rate":"0","mode":"cross","leva":None}],"trasferimento_usdc":"0"},
                         "alternativa":{"operazioni":[],"operazioni_futures":[],"trasferimento_usdc":"0"}}})
            p["posizioni"]=p["posizioni"][:2]
            for row in p["posizioni"]:row["azione"]="MANTENERE"
            comp=bridge.prospective_comparison(p,origin,economic_evidence=evidence)
            self.assertEqual(comp["modello"],"SPOT_FUTURES_V1")
            from decimal import Decimal
            self.assertEqual(Decimal(comp["scenari"]["principale"]["im_cross_usd"]),Decimal("20"))
            self.assertEqual(Decimal(comp["scenari"]["principale"]["mm_cross_usd"]),Decimal("10"))
            history=comp["storico_contabile_origine"]
            self.assertEqual(len(history["eventi"]),8)
            self.assertEqual(len(history["esecuzioni"]),2)
            self.assertEqual(history["liquidazioni_osservate"],1)
            totals=history["totali"]["per_valuta"]["USD"]
            self.assertEqual(Decimal(totals["delta_saldo"]),50)
            self.assertEqual(Decimal(totals["delta_economico"]),0)
            self.assertEqual(Decimal(totals["componenti"]["realized_pnl"]),5)
            self.assertEqual(Decimal(totals["componenti"]["fee"]),2)
            self.assertEqual(Decimal(totals["componenti"]["realized_funding"]),-1)
            self.assertEqual(Decimal(totals["componenti"]["liquidation_fee"]),2)
            self.assertEqual(comp["riconciliazione_movimenti_kdd03"]["spot_futures_abbinati"],1)
            self.assertEqual(len(comp["riconciliazione_movimenti_kdd03"]["trasferimenti_interni"]),2)
            # History does not add its cash delta to the current portfolio.
            self.assertEqual(Decimal(comp["capitale_iniziale_eur"]),2980)
            self.assertEqual(comp["riconciliazione_saldi_log"]["stato"],"CONFRONTO_PUNTUALE_NON_STORICO_INTEGRALE")
            # Public path cannot touch a private Futures endpoint or expose the archive.
            if mobile:
                for sub in ("Dossier","Aggiornamenti"):
                    (self.sync/sub).mkdir()
            public_id=store.enqueue_economic(oid,["ADA","ETH","SOL"],futures_contracts=["PF_XBTUSD","PF_SOLUSD"])["request_id"]
            pub=rt._real_economic_producer(store,public_id,**{**kwargs,"futures_fetch":lambda *a: self.fail("private Futures request")})
            pe=rt.read_economic_evidence(request_id=public_id,root=root)["payload"]
            if mobile:
                self.assertTrue(pub["handoff_file"].startswith("Aggiornamenti/A "))
                self.assertNotIn(public_id,pub["handoff_file"])
                self.assertEqual((self.sync/pub["handoff_file"]).read_bytes(),bridge.canonical(pe)+b"\n")
            self.assertFalse(bridge.wallet.futures_private_content(pe["futures"]))
            self.assertNotIn("storico_contabile",pe["futures"])
            self.assertEqual(pub["economic_status"],"PRONTO_LOCALE")
            pp={**p,"evidenze_sha256":pub["economic_sha"]}
            pc=bridge.prospective_comparison(pp,origin,economic_evidence=pe)
            self.assertIsNone(pc["riconciliazione"])
            pr=pc["scenari"]["principale"]
            self.assertEqual(Decimal(pr["delta_ipotetico_futures_usd"]),10)
            self.assertIsNone(pr["patrimonio_finale_eur"])
            self.assertIsNone(pr["equity_margine_usd"])
            self.assertEqual(Decimal(pr["im_teorico_lordo_usd"]),20)
            bridge.require_current_evidence(pp,origin,pe)
            import serve
            from types import SimpleNamespace
            class ClockDateTime(dt.datetime):
                @classmethod
                def now(cls,tz=None):
                    return now[0] if tz is not None else now[0].replace(tzinfo=None)
            local_dt=SimpleNamespace(datetime=ClockDateTime,timezone=dt.timezone,timedelta=dt.timedelta)
            for proposed,expected,forbidden in (
                (pp,"Analisi pubblica Futures condizionale","Confronto Spot/Futures riconciliato con il conto"),
                (p,"Confronto Spot/Futures riconciliato con il conto osservato all'origine","Analisi pubblica Futures condizionale")):
                with mock.patch.object(ex,"current_document",return_value=((proposed,origin),None)), \
                     mock.patch.object(serve,"dt",local_dt), \
                     mock.patch.object(serve.desk,"DIR",self.original.fixture.root):
                    for page in (serve.decision_home(),ex.render_page("TOKEN")):
                        self.assertIn(expected,page)
                        self.assertNotIn(forbidden,page)
                    if proposed is pp:
                        self.assertNotIn("Proposta GPT attuale riconciliata",serve.decision_home())
                with mock.patch.object(ex,"current_document",return_value=((proposed,origin),None)), \
                     mock.patch.object(serve.desk,"DIR",self.original.home/"absent-report"):
                    page=serve.decision_home()
                    self.assertIn(expected,page)
                    self.assertNotIn(forbidden,page)
            # Authorized read and no transfer, in the real queue, no trial.
            local=rt.Store(self.original.home/"local-only")
            lid=local.enqueue_economic(oid,["ADA","ETH","SOL"],futures_contracts=["PF_XBTUSD"],wallet_mode="SEPARATO",futures_private=True)["request_id"]
            local.process_queue(lambda s,rid,unused: rt._real_economic_producer(s,rid,**kwargs),now=now[0])
            self.assertEqual(local.dossier_status(lid)[0]["publication_state"],"PRIVATO_LOCALE_NON_AUTORIZZATO_AL_TRASFERIMENTO")
            self.assertIsNone(local.dossier_status(lid)[0]["handoff_file"])
            local_view=rt.local_economic_context(local,lid,now=now[0])
            self.assertEqual(local_view["publication_state"],"PRIVATO_LOCALE_NON_AUTORIZZATO_AL_TRASFERIMENTO")
            self.assertEqual(local_view["contesto_kdd"]["evidenze_mirate_alla_lettura"]["futures"]["conto"]["stato"],"RECENTE")
            json.dumps(local_view,allow_nan=False)
            with self.assertRaises(bridge.BridgeError):
                ex.export_economic_evidence(rt.read_economic_evidence(request_id=lid,root=local.root)["payload"],clock=lambda:now[0])
            with local.connection() as c:
                self.assertEqual(c.execute("SELECT COUNT(*) FROM jobs").fetchone()[0],0)
            # Inactive Futures account is not an empty wallet and still allows public analysis.
            inactive_id=store.enqueue_economic(oid,["ADA","ETH","SOL"],futures_contracts=["PF_XBTUSD","PF_SOLUSD"],futures_private=True,futures_export=True)["request_id"]
            inactive=rt._real_economic_producer(store,inactive_id,**{**kwargs,"futures_fetch":lambda *a: {"error":"accountInactive"}})
            ie=rt.read_economic_evidence(request_id=inactive_id,root=root)["payload"]
            ic=bridge.prospective_comparison({**p,"evidenze_sha256":inactive["economic_sha"]},origin,economic_evidence=ie)
            self.assertIsNone(ic["riconciliazione"])
            self.assertEqual(ic["scenari"]["principale"]["stato_futures"],"SIMULAZIONE_PUBBLICA_INCREMENTALE")
            digest=ex.receive(bridge.canonical(p))
            self.assertEqual(ex.pending()[0],p)
            self.assertIn(digest,ex.render_page("TOKEN"))
            now[0]+=dt.timedelta(seconds=901)
            self.assertEqual(bridge.prospective_comparison(p,origin,economic_evidence=evidence),comp)
            with self.assertRaises(bridge.BridgeError):bridge.require_current_evidence(p,origin,evidence)
            with self.assertRaises(bridge.BridgeError):ex.confirm(digest)
            self.assertEqual(ex.record_decision(bridge.canonical({"sha256":digest,"stato":"RINVIATA",
                                   "nota":"Decisione sintetica per prova archivio"})),"INSERITO")
            now[0]+=dt.timedelta(hours=1)
            later_rows,later_fills=history_rows(9,now[0]-dt.timedelta(minutes=1))
            archive_history(later_rows,later_fills,"history-later",after=8)
            rid2=store.enqueue_economic(oid,["ADA","ETH","SOL"],futures_contracts=["PF_XBTUSD","PF_SOLUSD"],wallet_mode="SEPARATO",futures_private=True,futures_export=True)["request_id"]
            rt._real_economic_producer(store,rid2,**kwargs)
            review=ex.review_archived_proposal(digest,now=now[0])
            self.assertEqual(review["stato"],"RIESAME_MARK_CONDIZIONALE")
            self.assertEqual(review["esecuzione"],"NON_ATTESTATA")
            self.assertEqual(review["preregistrazione"],"DECISIONE_ARCHIVIATA_PRIMA_DELLA_FOTOGRAFIA")
            self.assertEqual(review["scenari"]["principale"]["pnl_mark_futures_usd"],"0")
            self.assertIsNotNone(review["scenari"]["principale"]["valore_eur"])
            actual=review["contabilita_futures_osservata"]
            self.assertEqual(len(actual["eventi"]),8)
            self.assertEqual(len(actual["esecuzioni"]),2)
            self.assertEqual(actual["liquidazioni_osservate"],1)
            self.assertEqual(actual["attribuzione_proposta"],"NON_ATTESTATA")
            self.assertEqual(Decimal(actual["totali"]["per_valuta"]["USD"]["delta_saldo"]),50)
            self.assertEqual(review["scenari"]["principale"]["funding_realizzato"],"NON_ATTESTATO")
            self.assertIn("Contabilità Futures osservata",ex.review_html(digest))
            with mock.patch.object(rt,"read_futures_accounting",return_value=fr.accounting_history([],now[0])):
                mark_only=ex.review_archived_proposal(digest,now=now[0])
                self.assertNotIn("contabilita_futures_osservata",mark_only)
                self.assertEqual(mark_only["scenari"],review["scenari"])

    def test_complete_comparison(self):
        self.test_kdd92_same_origin_real_queue_consumer_revision_and_review(True)

    def test_kdd92_same_origin_real_queue_consumer_revision_and_review(self,extended=False):
        import contextlib
        import http.client
        import threading
        import time
        from http.server import ThreadingHTTPServer
        import decision_desk as desk
        import kraken_readonly as account
        import serve
        from scripts import kdd_drive_exchange as exchange
        from scripts import kdd_bridge_g2 as bridge
        from scripts import test_kdd_bridge_g2 as fixtures
        from scripts import kdd27_runtime as runtime
        from scripts import kdd_gpt_drive_retriever as retriever
        origin=self.original.bundle
        self._persist_bundle(origin)
        original_raw=bridge.canonical(origin)
        old_file=exchange._export_bundle(origin)
        origin_id=origin["packet_sha256"]
        now=[fixtures.T+dt.timedelta(hours=2)]
        horizon=now[0]+dt.timedelta(days=1)
        balance={"ADA":{"balance":"100","hold_trade":"5"},"XETH":{"balance":"50"},
                 "USDC":{"balance":"200"}}
        pairnames={"ADAUSDC":"ADA/USDC","ETHEUR":"ETH/EUR","SOLUSDC":"SOL/USDC",
                   "BTCUSDC":"BTC/USDC","USDCEUR":"USDC/EUR","AVAXEUR":"AVAX/EUR"}
        pairs={k:{"wsname":v,"altname":k,"status":"online"} for k,v in pairnames.items()}
        if extended:
            for pair in pairs.values():
                pair.update(lot_decimals=4,pair_decimals=2,ordermin="0.0001",costmin="0.01",tick_size="0.01")
        prices={"ADAUSDC":"10","ETHEUR":"20","SOLUSDC":"4",
                "BTCUSDC":"100","USDCEUR":"0.9","AVAXEUR":"12"}
        calls=[]
        def upstream(endpoint,**kw):
            calls.append((endpoint,kw.get("pair")))
            now[0]+=dt.timedelta(seconds=1)
            if endpoint=="AssetPairs":return pairs
            if endpoint=="Ticker":
                return {k:{"a":[v],"b":[v],"c":[v],"o":v,"v":["1","100000"]}
                        for k,v in prices.items()}
            if endpoint!="Depth":raise AssertionError(endpoint)
            k=kw["pair"]
            depth="0.8" if k=="BTCUSDC" else "10000"
            return {k:{"bids":[[prices[k],depth]],"asks":[[prices[k],depth]]}}
        def private_upstream(endpoint,creds):
            self.assertEqual(endpoint,"BalanceEx")
            calls.append((endpoint,None))
            now[0]+=dt.timedelta(seconds=1)
            return copy.deepcopy(balance)
        store_root=self.original.home/"economic-monitor"
        auth=self.original.home/"synthetic-account.json"
        auth.write_text('{"api_key":"synthetic","api_secret":"synthetic"}')
        auth.chmod(0o600)
        real_runtime_clock=runtime.instant
        real_bridge_clock=bridge.checked_now
        with contextlib.ExitStack() as stack:
            for obj,k,val in (
                (runtime,"private_root",lambda:store_root),
                (runtime,"instant",lambda n=None:real_runtime_clock(now[0] if n is None else n)),
                (bridge,"checked_now",lambda n=None:real_bridge_clock(now[0] if n is None else n)),
                (desk,"NOW",lambda:now[0]),(desk,"kraken",upstream),
                (desk,"DIR",self.original.fixture.root),
                (account,"AUTH",auth),(account,"query_only",private_upstream),
            ):
                stack.enter_context(mock.patch.object(obj,k,val))
            import dossier_trade
            stack.enter_context(mock.patch.object(dossier_trade.time,"sleep",lambda _:None))
            server=ThreadingHTTPServer(("127.0.0.1",0),serve.Handler)
            thread=threading.Thread(target=server.serve_forever,daemon=True);thread.start()
            stack.callback(thread.join,3)
            stack.callback(server.server_close)
            stack.callback(server.shutdown)
            store=runtime.Store()
            def request_http(method,path,obj=None):
                c=http.client.HTTPConnection("127.0.0.1",server.server_port,timeout=10)
                try:
                    c.request(method,path,body=None if obj is None else bridge.canonical(obj),
                              headers={"Host":"127.0.0.1:8765","X-KDD-Token":serve.TOKEN,
                                       "Content-Type":"application/json"})
                    r=c.getresponse()
                    return r.status,r.read().decode()
                finally:c.close()
            def acquire(tokens):
                start=time.monotonic()
                status,response=request_http("POST","/gpt/evidenze",{"snapshot_origine":origin_id,"tokens":tokens})
                self.assertEqual(status,200,response)
                rid=response.split()[-1]
                for _ in range(500):
                    row=store.dossier_status(rid)[0]
                    if row["status"] not in ("IN_ATTESA","IN_CORSO"):
                        break
                    threading.Event().wait(.01)
                self.assertEqual(row["status"],"PRONTO_LOCALE",row.get("error"))
                raw=(self.sync/row["handoff_file"]).read_bytes()
                files=[file_metadata(row["handoff_file"],rid,raw,when=now[0])]
                # A pre-existing dossier is visible, but must not be downloaded.
                original_files,original_blobs=publication_files(origin,"origin")
                reader=FakeDrive(pages_from(files+original_files),{rid:raw,**original_blobs})
                result=retriever.kdd_get_economic_evidence(reader,FOLDER,origin,rid,
                              expected_origin_sha=bridge.digest(origin),clock=lambda:now[0])
                self.assertEqual(result["stato"],"EVIDENZA_RECUPERATA",result.get("codice"))
                self.assertEqual(reader.downloads,[rid])
                self.assertEqual(result["evidenze_sha256"],row["economic_sha"])
                self.assertEqual(bridge.digest(result["evidenza"]),row["economic_sha"])
                self.assertEqual(result["contesto_kdd"]["mercato"]["stato"],"DA_AGGIORNARE")
                self.assertEqual(result["contesto_kdd"]["evidenze_mirate_alla_lettura"]["stato"],"RECENTE")
                # Exercise the actual connector-capture path used by GPT,
                # not just the DriveReader protocol double.
                capture=self.original.home/("capture-"+rid)
                for sub in ("blobs","prima-prove","dopo-prove"):
                    (capture/sub).mkdir(parents=True)
                receipt={"folder_id":FOLDER,"pages":[{"requested_page_token":None,
                           "response":{"files":files+original_files,"next_page_token":None}}]}
                for scan in ("prima","dopo"):
                    (capture/(scan+".json")).write_bytes(retriever.canonical(receipt))
                    (capture/(scan+"-prove")/(rid+".json")).write_bytes(
                        retriever.canonical({"metadata":files[0]}))
                (capture/"blobs"/rid).write_bytes(raw)
                select=connector.plan_downloads(connector.ConnectorCaptureReader(FOLDER,capture),
                                                 needs_evidence=True,economic_request_id=rid)
                self.assertEqual([x["id"] for x in select["file"]],[rid])
                plan=connector.plan_downloads(connector.ConnectorCaptureReader(FOLDER,capture),
                                               economic_request_id=rid)
                self.assertEqual([x["id"] for x in plan["file"]],[rid])
                captured=retriever.kdd_get_economic_evidence(
                    connector.ConnectorCaptureReader(FOLDER,capture),FOLDER,origin,rid,
                    expected_origin_sha=bridge.digest(origin),clock=lambda:now[0])
                self.assertEqual(captured["stato"],"EVIDENZA_RECUPERATA",captured.get("codice"))
                self.assertEqual(captured["evidenza"],result["evidenza"])
                elapsed=time.monotonic()-start
                print("KDD92 LOCAL HTTP-queue-producer-FolderSync fixture-Drive reader s:",round(elapsed,3))
                return result
            def op(t,side,n,fees=None):
                return {"token":t,"lato":side,"input":str(n),"fee_rates":fees or ["0.01"]}
            def proposal(result,main,alternative,extra=None,action="MANTENERE"):
                p=copy.deepcopy(self.original.plan)
                p.update(schema=bridge.SCHEMA_ECONOMIC,proposta_id="KDD92-"+result["request_id"][:8],
                         creato_utc=now[0].isoformat(timespec="seconds"),
                         evidenze_sha256=result["evidenze_sha256"],
                         confronto_prospettico={"stato":"SIMULAZIONE_USDC","orizzonte_utc":horizon.isoformat(),
                              "scenari":{"principale":{"operazioni":main},"alternativa":{"operazioni":alternative}}})
                p["posizioni"]=p["posizioni"][:2]
                p["posizioni"][0]["azione"]=action
                if extra is not None:p["confronto_prospettico"]["scenari"]["fonte_eth"]={"operazioni":extra}
                return p
            def dated(proposal):
                raw=bridge.canonical(proposal)+b"\n"
                stamp=now[0].isoformat()
                metadata=dict(id="file"+bridge.digest(proposal)[:16],parents=["archive123"],trashed=False,
                    name=bridge.proposal_archive_name(proposal),mimeType="application/json",
                    size=str(len(raw)),createdTime=stamp,modifiedTime=stamp,
                    sha256Checksum=hashlib.sha256(raw).hexdigest())
                return raw,metadata,bridge.make_proposal_return(raw,metadata,"archive123",now=now[0])
            a=acquire(["ADA","ETH","SOL"])
            self.assertNotIn("BTC",[r["token"] for r in origin["packet"]["patrimonio"]["posizioni"]])
            self.assertNotIn("BTC",[r["token"] for r in origin["packet"].get("opportunita_esterne_scanner",[])])
            p1=proposal(a,[op("SOL","buy",100)],
                           [op("ADA","sell",10),op("SOL","buy",100)],
                           [op("ETH","sell",5,["0.01","0.01"]),op("SOL","buy",150)])
            comp1=bridge.prospective_comparison(p1,origin,economic_evidence=a["evidenza"])
            self.assertEqual(comp1["capitale_iniziale_eur"],"2080")
            self.assertEqual(comp1["scenari"]["principale"]["quantita"]["SOL"],"24.75")
            self.assertEqual(comp1["scenari"]["principale"]["costo_eur_ipotetico"],"0.9")
            self.assertEqual(comp1["scenari"]["principale"]["liquidita_per_valuta"]["USDC"],"100")
            self.assertEqual(set(comp1["scenari"]),{"principale","alternativa","fonte_eth","mantenimento"})
            sha1=exchange.receive(bridge.canonical(p1))
            self.assertIn("Evidenze economiche",exchange.render_page("TOKEN"))
            from types import SimpleNamespace
            class ClockDateTime(dt.datetime):
                @classmethod
                def now(cls,tz=None):
                    return now[0] if tz is not None else now[0].replace(tzinfo=None)
            local_dt=SimpleNamespace(datetime=ClockDateTime,timezone=dt.timezone,timedelta=dt.timedelta)
            with mock.patch.object(serve,"dt",local_dt):
                page=serve.decision_home()
                self.assertEqual(page.count("id='kdd-featured-proposal'"),1)
                self.assertLess(page.index("id='kdd-featured-proposal'"),page.index("id='kdd-mobile-overview'"))
            # A second valid publication is transported only after expiry.
            # Its creation and publication are fresh; receipt must not be.
            now[0]+=dt.timedelta(seconds=1)
            delayed=copy.deepcopy(p1)
            delayed["proposta_id"]="KDD92-LATE"
            delayed["creato_utc"]=now[0].isoformat(timespec="seconds")
            delayed_sha=bridge.digest(delayed)
            bridge.validate_proposal(delayed,origin,economic_evidence=a["evidenza"])
            bridge.require_current_evidence(delayed,origin,a["evidenza"])
            delayed_original,delayed_meta,delayed_raw=dated(delayed)
            now[0]+=dt.timedelta(hours=2)
            self.assertEqual(bridge.prospective_comparison(p1,origin,economic_evidence=a["evidenza"]),comp1)
            with mock.patch.object(serve,"dt",local_dt):
                self.assertIn("evidenze da riesaminare",serve.decision_home())
            with self.assertRaises(bridge.BridgeError):exchange.confirm(sha1)
            bad=copy.deepcopy(p1);bad["creato_utc"]=now[0].isoformat()
            with self.assertRaises(bridge.BridgeError):exchange.receive(bridge.canonical(bad))
            # Receipt preserves a document validated at its creation; stale
            # evidence does not become an active economic priority.
            incoming=self.sync/exchange.INCOMING_NAME
            wrong=copy.deepcopy(delayed);wrong["evidenze_sha256"]="f"*64
            incoming.write_bytes(bridge.canonical(wrong)+b"\n")
            with self.assertRaises(bridge.BridgeError):exchange.receive_synced()
            self.assertEqual(exchange.pending()[0],p1)
            incoming.write_bytes(delayed_raw)
            status,page=request_http("GET","/gpt")
            self.assertEqual(status,200)
            self.assertIn(delayed_sha,page)
            self.assertIn("DA AGGIORNARE",page)
            self.assertIn("il confronto sottostante è quello originale",page)
            self.assertIn("Confronto prospettico",page)
            self.assertNotIn("Confermo questa versione nel KDD",page)
            self.assertIn("value='"+origin_id+"'",page)
            self.assertIn("value='ADA ETH SOL'",page)
            self.assertEqual(exchange.pending()[0],delayed)
            self.assertEqual(exchange.proposal_history()[sha1],p1)
            self.assertEqual(incoming.read_bytes(),delayed_raw)
            with mock.patch.object(serve,"dt",local_dt):
                home=serve.decision_home()
                self.assertIn("evidenze da riesaminare",home)
                self.assertIn(delayed_sha,home)
                self.assertIn("id='kdd-featured-proposal'",home)
            status,_=request_http("POST","/gpt/conferma",{"sha256":delayed_sha})
            self.assertEqual(status,404)
            self.assertEqual(bridge.load_archive(),{})
            self.assertEqual(exchange.decision_history(),[])
            self.assertEqual(exchange.receive_synced(),delayed_sha)
            incoming.write_bytes(bridge.canonical(p1)+b"\n")
            self.assertEqual(exchange.receive_synced(),sha1)
            self.assertEqual(exchange.pending()[0],delayed)
            self.assertEqual(exchange.decision_history(),[])
            balance["ADA"]["balance"]="80";balance["USDC"]["balance"]="0"
            prices["USDCEUR"]="0.8"
            b=acquire(["ADA","ETH","BTC"])
            p2=proposal(b,[op("ADA","sell",10),op("BTC","buy",80)],
                           [op("ETH","sell",5,["0.01","0.01"]),op("BTC","buy",80)],
                           action="ALLEGGERIRE")
            comp2=bridge.prospective_comparison(p2,origin,economic_evidence=b["evidenza"])
            self.assertEqual(comp2["capitale_iniziale_eur"],"1640")
            self.assertEqual(comp2["scenari"]["principale"]["quantita"]["BTC"],"0.792")
            self.assertEqual(comp2["scenari"]["principale"]["liquidita_per_valuta"]["USDC"],"19")
            self.assertEqual(comp2["scenari"]["principale"]["costo_eur_ipotetico"],"1.44")
            nofund=copy.deepcopy(p2)
            nofund["confronto_prospettico"]["scenari"]["principale"]["operazioni"]=[op("BTC","buy",80)]
            with self.assertRaisesRegex(bridge.BridgeError,"Finanziamento"):
                bridge.prospective_comparison(nofund,origin,economic_evidence=b["evidenza"])
            insufficient=copy.deepcopy(p2)
            insufficient["confronto_prospettico"]["scenari"]["principale"]["operazioni"][-1]["input"]="90"
            with self.assertRaisesRegex(bridge.BridgeError,"Profondita insufficiente"):
                bridge.prospective_comparison(insufficient,origin,economic_evidence=b["evidenza"])
            reserved=copy.deepcopy(p2)
            reserved["confronto_prospettico"]["scenari"]["principale"]["operazioni"][0]["input"]="76"
            with self.assertRaisesRegex(bridge.BridgeError,"Vendita oltre disponibilita"):
                bridge.prospective_comparison(reserved,origin,economic_evidence=b["evidenza"])
            with self.assertRaises(bridge.BridgeError):
                bridge.prospective_comparison(p2,origin,economic_evidence=a["evidenza"])
            if extended:
                view=bridge.read_context(origin,now=now[0],economic_evidence=b["evidenza"])
                routes={v["token"]:rid for rid,v in view["evidenze_mirate_alla_lettura"]["alternative_percorso"].items()
                        if v["percorso"]["modello"]=="NATIVO"}
                spec=p2["confronto_prospettico"]
                spec["shock"]={"divergenza":{"BTC":"0.2","ETH":"0","ADA":"-0.1"},
                               "inverso":{"BTC":"-0.2","ETH":"0","ADA":"0.1"}}
                sell,buy=spec["scenari"]["principale"]["operazioni"]
                sell.pop("input")
                sell.update(netto_usdc="99",percorso_id=routes["ADA"])
                buy.update(percorso_id=routes["BTC"],uscita=dict(fee_rates=["0"],mantenimento_usdc="80",
                    books={k:[{"bids":[[price,depth]],"asks":[[price,depth]]}]
                           for k,price,depth in [("alto","130","1"),("basso","80","1"),("vuoto","100","0.1")]}))
                spec["scenari"]["liquidita"]={"operazioni":[sell]}
                spec["scenari"]["ridotto"]={"operazioni":[dict(sell,netto_usdc="49.5")]}
                bridge.validate_proposal(p2,origin,economic_evidence=b["evidenza"],now=now[0])
                comparison=bridge.prospective_comparison(p2,origin,economic_evidence=b["evidenza"])
                main=comparison["scenari"]["principale"]
                sale,rotation=[v["simulazione"] for v in main["operazioni_simulate"]]
                self.assertTrue(sale["dimensionamento"]["parita_esatta"])
                outcomes=rotation["rotazione"]["scenari"]
                self.assertGreater(float(outcomes["alto"]["contro_mantenimento"]),0)
                self.assertLess(float(outcomes["basso"]["contro_mantenimento"]),0)
                self.assertNotIn("netto_usdc",outcomes["vuoto"])
                values=main["concentrazione"]["valore_finale_ipotetico_eur"]
                hold=comparison["scenari"]["mantenimento"]["concentrazione"]["valore_finale_ipotetico_eur"]
                self.assertGreater(float(values["divergenza"]),float(hold["divergenza"]))
                self.assertLess(float(values["inverso"]),float(hold["inverso"]))
                bridge.prepare_drive_proposal(p2,origin,economic_evidence=b["evidenza"],now=now[0])
            p2_original,p2_meta,p2_return=dated(p2)
            if extended:
                class Archive:
                    slot=None
                    def create_or_read_original(self,folder,name,raw):
                        self.saved=(raw,p2_meta)
                        return p2_meta["id"]
                    def read(self,ident):
                        return self.saved
                    def current(self,folder,name):
                        return self.slot
                    def replace_current(self,folder,name,raw):
                        self.slot=raw
                drive=Archive()
                receipt=bridge.deposit_drive_proposal(drive,p2,origin,archive_folder="archive123",
                    return_folder="return123",economic_evidence=b["evidenza"],now=now[0])
                self.assertEqual(drive.slot,p2_return)
                p2_original,p2_meta=drive.read(receipt["archivio"]["file_id"])
                incoming.write_bytes(drive.slot)
                sha2=exchange.receive_synced()
            else:
                sha2=exchange.receive(p2_return)
            if extended:
                code,body=request_http("GET","/gpt")
                self.assertEqual(code,200)
                self.assertIn("Rotazione alto",body)
                self.assertIn("Shock divergenza",body)
            self.assertEqual(exchange.proposal_history(),{sha1:p1})
            self.assertEqual(bridge.load_archive(),{})
            self.assertEqual(exchange.decision_history(),[])
            now[0]=horizon+dt.timedelta(minutes=1)
            balance.clear();balance.update({"AVAX":{"balance":"3"}})
            prices.update(ADAUSDC="12",ETHEUR="18",BTCUSDC="110",USDCEUR="0.7")
            c=acquire(["ADA","ETH","BTC","SOL"])
            review=exchange.review_archived_proposal(sha2,now=now[0])
            self.assertEqual(review["fonte_osservazione"]["famiglia"],"ECONOMIC_EVIDENCE")
            self.assertEqual(review["scenari"]["mantenimento"]["valore_eur"],"1572")
            self.assertEqual(review["scenari"]["principale"]["valore_eur"],"1562.284")
            self.assertEqual(review["preregistrazione"],"RIFERIMENTO_DRIVE_DA_VERIFICARE_IN_CHAT")
            later_raw=bridge.canonical(c["evidenza"])+b"\n"
            later_name=index.economic_name(c["request_id"],c["evidenze_sha256"])
            drive_review=bridge.review_drive_proposal(p2_original,p2_meta,"archive123",origin,
                [(later_name,later_raw)],economic_evidence=b["evidenza"],now=now[0])
            if extended:self.assertEqual(drive_review["scenari_originari"],comparison["scenari"])
            self.assertEqual(drive_review["scenari"],review["scenari"])
            self.assertEqual(drive_review["preregistrazione"],"DOCUMENTO_DRIVE_CONSERVATO_PRIMA_DELL_OSSERVAZIONE")
            self.assertEqual(drive_review["esecuzione"],"NON_ATTESTATA")
            status,page=request_http("GET","/gpt/riesame?versione="+sha2)
            self.assertEqual(status,200)
            self.assertIn("1562.284",page)
            import io
            output=io.StringIO()
            with contextlib.redirect_stdout(output):
                self.assertEqual(exchange.main(["riesame-prospettico","--versione",sha2]),0)
            self.assertEqual(json.loads(output.getvalue())["scenari"],review["scenari"])
            self.assertEqual(bridge.canonical(origin),original_raw)
            self.assertEqual((self.sync/old_file).read_bytes(),original_raw+b"\n")
            self.assertEqual(len([p for p in self.sync.iterdir() if index.DOSSIER.fullmatch(p.name)]),1)
            self.assertEqual([x[0] for x in calls].count("BalanceEx"),3)
            self.assertTrue(all(x[0] in ("BalanceEx","AssetPairs","Ticker","Depth") for x in calls))


if __name__ == "__main__":
    unittest.main()
