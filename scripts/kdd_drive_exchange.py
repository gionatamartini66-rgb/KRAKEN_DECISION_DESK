"""KDD Drive handoff: existing FolderSync outbound, FolderSync inbound.
No remote API, Kraken order, automatic approval, or background synchronization.
"""
from __future__ import annotations
import argparse
import contextlib
from contextvars import ContextVar
from functools import wraps
import hashlib
import html
import json
from decimal import Decimal
import os
from pathlib import Path
import re
import secrets
import stat
import tempfile
import threading
from scripts import kdd_bridge_g2 as bridge
from scripts import kdd_drive_index as index

EXCHANGE_ROOT = Path("/storage/emulated/0/KDD_TEST_SAMSUNG")
INCOMING_NAME = "proposta_portafoglio.json"
_PENDING_EXPORT = "in-corso.json"
_DECISION_LOCK = threading.RLock()  # coordinates threads; flock coordinates processes


# Reuse successful calculations only during one Chrome page composition.
# Each access still reads the actual current file; no persistent cache.
_CONSULTATION = ContextVar("kdd_proposal_consultation", default=None)


def consultation(func):
    @wraps(func)
    def page(*args, **kwargs):
        token=_CONSULTATION.set({})
        try:
            return func(*args, **kwargs)
        finally:
            _CONSULTATION.reset(token)
    return page


def consultation_views(proposal,bundle):
    scope=_CONSULTATION.get()
    if scope is not None:
        for (document,origin),views in scope.values():
            if document is proposal and origin is bundle:
                return views
    return None


def consultation_comparison(proposal,bundle,*,economic_evidence=None):
    views=consultation_views(proposal,bundle)
    if views is not None:
        return views["comparison"]
    return bridge.prospective_comparison(proposal,bundle,economic_evidence=economic_evidence)


def consultation_comparison_html(proposal,bundle,*,economic_evidence=None):
    return bridge.prospective_html_from_comparison(
        consultation_comparison(proposal,bundle,economic_evidence=economic_evidence))


class ExportGateRejected(bridge.BridgeError):
    """A verified origin ceased to satisfy the publication gate.

    Distinct from disk failures and collisions: only rejected, verified
    journals may be retired automatically. Originals remain immutable.
    """


class ExchangeError(bridge.BridgeError):
    domain = "validation"


class FolderSyncError(ExchangeError):
    domain = "foldersync"


class PrivatePersistenceError(ExchangeError):
    domain = "private"


class ProposalValidationError(ExchangeError):
    domain = "validation"


class DecisionContinuityError(PrivatePersistenceError):
    """A missing/ambiguous chain is NOT an empty history."""
    domain = "private"


_ENROLLMENT = ".decision-enrollment-v001.json"
_WITNESSES = "decision_witnesses"
_WITNESS_SCHEMA = "kdd_decision_witness_v002"
_ENROLLMENT_SCHEMA = "kdd_decision_enrollment_v002"
_RESTORE_STOP = "STOP DECISIONI — RIPRISTINO NECESSARIO"


def _witness_dir():
    root = bridge.PRIVATE_ROOT
    bridge._check_dir(root)
    directory = root / _WITNESSES
    bridge._check_dir(directory)
    return directory


def _read_enrollment():
    """The enrollment anchors a proposal ID AND each full approval digest."""
    root = bridge.PRIVATE_ROOT
    bridge._check_dir(root)
    if any(re.fullmatch(r"\.decision-enrollment-.*\.tmp", p.name)
           for p in root.iterdir()):
        raise bridge.BridgeError("Staging iscrizione non riconciliato")
    enrollment = bridge.strict_json(bridge.read_regular(
        root / _ENROLLMENT, expected_parent=root))
    if (set(enrollment) != {"schema", "nonce", "events", "approvals"}
            or enrollment["schema"] != _ENROLLMENT_SCHEMA
            or not isinstance(enrollment["nonce"], str)
            or not re.fullmatch(r"[0-9a-f]{32}", enrollment["nonce"])
            or type(enrollment["events"]) is not list
            or enrollment["events"] != sorted(set(enrollment["events"]))
            or any(not isinstance(s, str) or not bridge.HEX.fullmatch(s)
                   for s in enrollment["events"])
            or type(enrollment["approvals"]) is not list):
        raise bridge.BridgeError("Iscrizione continuità non valida o legacy")
    approved = enrollment["approvals"]
    if (any(not isinstance(item, dict)
            or set(item) != {"versione_sha256", "record_sha256"}
            or any(not isinstance(item[k], str)
                   or not bridge.HEX.fullmatch(item[k])
                   for k in ("versione_sha256", "record_sha256"))
            for item in approved)
            or approved != sorted(approved, key=lambda x: x["versione_sha256"])
            or len({item["versione_sha256"] for item in approved}) != len(approved)):
        raise bridge.BridgeError("Iscrizione approvazioni non valida")
    return enrollment


def _read_witnesses():
    """Every approved document must exactly match witness AND enrollment."""
    enrollment = _read_enrollment()
    directory = _witness_dir()
    witnessed_events, witnessed_approvals = {}, {}
    for item in directory.iterdir():
        match = re.fullmatch(r"([ea])-([0-9a-f]{64})\.json", item.name)
        if match is None:
            raise bridge.BridgeError("Residuo di continuità non verificabile")
        kind, sha = match.groups()
        proof = bridge.strict_json(bridge.read_regular(
            item, expected_parent=directory))
        if (set(proof) != {"schema", "kind", "sha", "record", "record_sha256"}
                or proof["schema"] != _WITNESS_SCHEMA
                or proof["kind"] != kind or proof["sha"] != sha
                or not isinstance(proof["record_sha256"], str)
                or not bridge.HEX.fullmatch(proof["record_sha256"])
                or not isinstance(proof["record"], dict)
                or bridge.digest(proof["record"]) != proof["record_sha256"]):
            raise bridge.BridgeError("Testimonianza di continuità alterata")
        if kind == "e":
            if proof["record_sha256"] != sha:
                raise bridge.BridgeError("Impronta evento non valida")
            witnessed_events[sha] = proof["record"]
        else:
            bridge.validate_approval_record(proof["record"], expected_sha=sha)
            witnessed_approvals[sha] = proof["record"]
    anchor = {e["versione_sha256"]: e["record_sha256"]
              for e in enrollment["approvals"]}
    if (set(enrollment["events"]) != set(witnessed_events)
            or set(anchor) != set(witnessed_approvals)
            or any(bridge.digest(witnessed_approvals[sha]) != digest
                   for sha, digest in anchor.items())):
        raise bridge.BridgeError("Impronte di continuità mancanti o mutate")
    return witnessed_events, witnessed_approvals


def _enrollment_add(kind, sha, record):
    """Durably reserve history in the independent enrollment BEFORE witness.

    A dropped witness plus a dropped history file must still disagree with
    the persisted enrollment's monotone expected identifiers.
    """
    root = bridge.PRIVATE_ROOT
    bridge._check_dir(root)
    marker = root / _ENROLLMENT
    enrollment = _read_enrollment()
    if kind == "e":
        if sha in enrollment["events"] or bridge.digest(record) != sha:
            raise DecisionContinuityError(_RESTORE_STOP)
        enrollment["events"] = sorted([*enrollment["events"], sha])
    else:
        bridge.validate_approval_record(record, expected_sha=sha)
        if any(item["versione_sha256"] == sha for item in enrollment["approvals"]):
            raise DecisionContinuityError(_RESTORE_STOP)
        enrollment["approvals"] = sorted(
            [*enrollment["approvals"], {"versione_sha256": sha,
                                       "record_sha256": bridge.digest(record)}],
            key=lambda item: item["versione_sha256"])
    stage = None
    try:
        with tempfile.NamedTemporaryFile(prefix=".decision-enrollment-",
                                         suffix=".tmp", dir=root, delete=False) as stream:
            stage = Path(stream.name)
            stream.write(bridge.canonical(enrollment) + b"\n")
            stream.flush()
            os.fsync(stream.fileno())
        os.chmod(stage, 0o600)
        os.replace(stage, marker)
        stage = None
        bridge._sync_dir(root)
    except (bridge.BridgeError, OSError) as exc:
        raise bridge.PublicationUncertain(
            "PUBBLICAZIONE_INCERTA: iscrizione decisioni") from exc
    finally:
        # A failed enrollment write may be an interrupted approval intent.
        # Preserve an unresolved stage as forensic evidence: normal reads
        # fail closed until an explicitly authorised reconciliation.
        pass


def _verify_continuity():
    """Any missing witness OR missing original record is STOP, never empty."""
    try:
        witnessed_events, witnessed_approvals = _read_witnesses()
        events = _history_unchecked()
        approvals = _approvals_unchecked()
        actual_events = {bridge.digest(row): row for row in events}
        if (actual_events != witnessed_events
                or approvals != witnessed_approvals):
            raise bridge.BridgeError("Storia deliberazioni discontinua")
        return events, approvals
    except (bridge.BridgeError, OSError, TypeError, KeyError) as exc:
        # Diagnostic specificity is display-only. Domain routing uses types.
        label = str(exc)
        suffix = (" | " + label if label.startswith((
            "STOP ARCHIVIO DECISIONI:", "STOP ARCHIVIO APPROVAZIONI:")) else "")
        raise DecisionContinuityError(_RESTORE_STOP + suffix) from exc


def _write_witness(kind, sha, record, *, enrolling=False):
    """Write-ahead immutable evidence, fsynced BEFORE event/approval commit.

    A crash between this write and destination commit leaves a detectable
    unresolved witness; no subsequent decision may silently bypass it.
    """
    if kind not in ("e", "a") or not bridge.HEX.fullmatch(sha):
        raise bridge.BridgeError("Testimonianza non valida")
    if not isinstance(record, dict):
        raise bridge.BridgeError("Record testimonianza assente")
    if kind == "e":
        if bridge.digest(record) != sha:
            raise bridge.BridgeError("Impronta evento non valida")
    else:
        bridge.validate_approval_record(record, expected_sha=sha)
    if not enrolling:
        _enrollment_add(kind, sha, record)
    directory = _witness_dir()
    final = directory / (kind + "-" + sha + ".json")
    obj = {"schema": _WITNESS_SCHEMA, "kind": kind, "sha": sha,
           "record": record, "record_sha256": bridge.digest(record)}
    raw = bridge.canonical(obj) + b"\n"
    try:
        fd = os.open(final, os.O_WRONLY | os.O_CREAT | os.O_EXCL
                     | getattr(os, "O_NOFOLLOW", 0), 0o600)
        with os.fdopen(fd, "wb") as stream:
            stream.write(raw)
            stream.flush()
            os.fsync(stream.fileno())
        bridge._sync_dir(directory)
    except OSError as exc:
        raise bridge.PublicationUncertain(
            "PUBBLICAZIONE_INCERTA: testimonianza decisionale") from exc
    except bridge.BridgeError as exc:
        raise DecisionContinuityError(_RESTORE_STOP) from exc


def _continuity_snapshot(events, approvals):
    return bridge.digest({
        "eventi": sorted(bridge.digest(x) for x in events),
        "approvazioni": sorted(
            ({"versione_sha256": sha, "record_sha256": bridge.digest(record)}
             for sha, record in approvals.items()),
            key=lambda row: row["versione_sha256"]),
    })


def initialize_decision_continuity(*, mode, acknowledgement, expected_sha256=None,
                                   verified_approval_hashes=None):
    """EXPLICIT local enrollment or audited migration. Never called on reads.

    New: requires author acknowledgement and pristine observed inputs.
    Migration: requires independently checked expected state SHA; any
    missing-old-evidence possibility must be resolved by operator audit.
    This function is never run on the live Samsung by a test or import.
    """
    if mode not in ("NEW", "RECONCILE"):
        raise DecisionContinuityError(_RESTORE_STOP)
    literal = ("INIZIALIZZO_NUOVO_STORICO" if mode == "NEW"
               else "RICONCILIO_STORICO_PRECEDENTE")
    if acknowledgement != literal:
        raise DecisionContinuityError(_RESTORE_STOP)
    with _DECISION_LOCK:
        inbox = bridge.private_directory(bridge.INBOX, create=True)
        with bridge._archive_write_lock(inbox):
            root = bridge.PRIVATE_ROOT
            if bridge._path_present(root / _ENROLLMENT) or bridge._path_present(root / _WITNESSES):
                raise DecisionContinuityError(_RESTORE_STOP)
            events = _history_unchecked()
            approvals = _approvals_unchecked()
            out = root / bridge.OUTBOX
            if mode == "NEW":
                if events or approvals or bridge._path_present(inbox / INCOMING_NAME):
                    raise DecisionContinuityError(_RESTORE_STOP)
                if bridge._path_present(out):
                    bridge._check_dir(out)
                    if any(out.iterdir()):
                        raise DecisionContinuityError(_RESTORE_STOP)
            elif (not isinstance(expected_sha256, str)
                    or expected_sha256 != _continuity_snapshot(events, approvals)):
                raise DecisionContinuityError(_RESTORE_STOP)
            # A v001 ID-only history cannot certify archived metadata.
            # RECONCILE of pre-existing approvals requires independent,
            # explicitly supplied full-record hashes. No auto-upgrade.
            if approvals and (mode != "RECONCILE"
                    or type(verified_approval_hashes) is not dict
                    or set(verified_approval_hashes) != set(approvals)
                    or any(type(verified_approval_hashes[k]) is not str
                           or verified_approval_hashes[k] != bridge.digest(v)
                           for k, v in approvals.items())):
                raise DecisionContinuityError(_RESTORE_STOP)
            bridge.ensure_dir(root / _WITNESSES)
            for entry in events:
                _write_witness("e", bridge.digest(entry), entry, enrolling=True)
            for version, record in approvals.items():
                _write_witness("a", version, record, enrolling=True)
            # Enrollment is written LAST. Partial migration is not "new".
            enrollment = root / _ENROLLMENT
            data = bridge.canonical({
                "schema": _ENROLLMENT_SCHEMA,
                "nonce": secrets.token_hex(16),
                "events": sorted(bridge.digest(entry) for entry in events),
                "approvals": sorted(
                    ({"versione_sha256": sha, "record_sha256": bridge.digest(record)}
                     for sha, record in approvals.items()),
                    key=lambda row: row["versione_sha256"]),
            }) + b"\n"
            try:
                fd = os.open(enrollment, os.O_WRONLY | os.O_CREAT | os.O_EXCL |
                             getattr(os, "O_NOFOLLOW", 0), 0o600)
                with os.fdopen(fd, "wb") as stream:
                    stream.write(data)
                    stream.flush()
                    os.fsync(stream.fileno())
                bridge._sync_dir(root)
            except OSError as exc:
                raise bridge.PublicationUncertain(
                    "PUBBLICAZIONE_INCERTA: inizializzazione storico") from exc
            _verify_continuity()
            return {"modo": mode, "eventi": len(events), "approvazioni": len(approvals)}


@contextlib.contextmanager
def _decision_writer():
    """One read/decide/commit gate shared by HTTP, CLI and FolderSync workers.

    Lock order: process-local RLock -> inbox flock -> (if needed) bridge
    approvals flock. Reuse the private, owner-only bridge lock primitive.
    Every writer of the current proposal or its decision must use this gate.
    """
    with _DECISION_LOCK:
        inbox = bridge.private_directory(bridge.INBOX, create=True)
        with bridge._archive_write_lock(inbox):
            _verify_continuity()
            yield



@contextlib.contextmanager
def _proposal_writer():
    """Same existing lock, without deliberation enrollment or witnesses."""
    with _DECISION_LOCK:
        inbox=bridge.private_directory(bridge.INBOX,create=True)
        with bridge._archive_write_lock(inbox):
            yield


def _publish_export_file(root, name, raw, *, before_commit=None):
    """Immutable final name; optional validation at the actual rename boundary.

    The optional gate is called AFTER fsync of the staged file and IMMEDIATELY
    before its final rename. Legacy callers keep their original contract.
    """
    final = root / name
    if bridge._path_present(final):
        fd = os.open(final, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK)
        with os.fdopen(fd, "rb") as stream:
            info = os.fstat(stream.fileno())
            if (stat.S_ISREG(info.st_mode) and info.st_size == len(raw)
                    and stream.read(len(raw) + 1) == raw):
                if before_commit is not None:
                    before_commit()
                return
        raise bridge.BridgeError("Esportazione gia presente ma differente")
    stage = None
    try:
        with tempfile.NamedTemporaryFile(prefix=".kdd-handoff-", suffix=".tmp",
                                         dir=root, delete=False) as stream:
            stage = Path(stream.name)
            stream.write(raw)
            stream.flush()
            os.fsync(stream.fileno())
        if bridge._path_present(final):
            raise bridge.BridgeError("Collisione prima della pubblicazione")
        if before_commit is not None:
            before_commit()
        os.rename(stage, final)
        stage = None
    finally:
        if stage is not None:
            stage.unlink(missing_ok=True)


def _mobile_root(root, folder, name):
    """Le due sottocartelle attivano insieme la disposizione mobile."""
    folders=[root/"Dossier",root/"Aggiornamenti"]
    if not any(bridge._path_present(d) for d in folders):
        return root
    if not all(d.is_dir() and not d.is_symlink() for d in folders):
        raise bridge.BridgeError("Cartelle mobili incomplete o non sicure")
    if bridge._path_present(root/name):
        raise bridge.BridgeError("Pubblicazione in transito nella cartella precedente")
    return root/folder


def export_economic_evidence(evidence, *, clock=None, futures_export_gate=None, spot_fees_export_gate=None):
    """Same private FolderSync destination and immutable atomic publisher."""
    clock=clock or (lambda:bridge.checked_now(None))
    if "commissioni_spot" in evidence and (spot_fees_export_gate is None or spot_fees_export_gate() is not True):
        raise bridge.BridgeError("Pubblicazione commissioni personali non autorizzata")
    root=EXCHANGE_ROOT
    if root.is_symlink() or not root.is_dir():
        raise bridge.BridgeError("Cartella Kraken condivisa non disponibile")
    raw=bridge.canonical(evidence)+b"\n"
    if len(raw)>bridge.MAX_BYTES:
        raise bridge.BridgeError("Evidenza fuori misura")
    def gate():
        if "commissioni_spot" in evidence and (spot_fees_export_gate is None or spot_fees_export_gate() is not True):
            raise bridge.BridgeError("Pubblicazione commissioni personali non autorizzata")
        if evidence.get("schema")==bridge.wallet.FUTURES_EVIDENCE_SCHEMA and bridge.wallet.futures_private_content(evidence["futures"]) and (futures_export_gate is None or futures_export_gate() is not True):
            raise bridge.BridgeError("Pubblicazione privata Futures non autorizzata")
        view=bridge.wallet.economic_evidence_at_read(evidence,clock(),
                    origin_snapshot_id=evidence["snapshot_origine"])
        if view["stato"] not in ("RECENTE","RECENTE_NON_CALCOLABILE") or any(
                row["stato"]=="BOOK_PUBBLICO_OSSERVATO" and
                row["token"] not in view["books"] for row in evidence["pubblico"]["righe"]):
            raise bridge.BridgeError("Evidenze scadute prima della pubblicazione")
    name=index.economic_name(evidence["request_id"],bridge.digest(evidence),evidence["pubblico"]["ticker_utc"])
    root=_mobile_root(root,"Aggiornamenti",name)
    _publish_export_file(root,name,raw,before_commit=gate)
    fd=os.open(root,os.O_RDONLY|os.O_DIRECTORY|os.O_NOFOLLOW)
    try:os.fsync(fd)
    finally:os.close(fd)
    return str((root/name).relative_to(EXCHANGE_ROOT))


def proposal_evidence(proposal):
    if proposal.get("schema") not in bridge.EVIDENCE_SCHEMAS:
        return None
    from scripts import kdd27_runtime as runtime
    try:
        stored=runtime.read_economic_evidence(digest=proposal["evidenze_sha256"])
        if stored is None:
            raise ValueError("Evidenza assente")
        return stored["payload"]
    except (ValueError,OSError,KeyError,TypeError,runtime.sqlite3.Error,runtime.zlib.error) as exc:
        raise bridge.BridgeError("Evidenza economica originale non verificabile") from exc


def _export_bundle(bundle, *, precommit=None):
    root = EXCHANGE_ROOT
    if root.is_symlink() or not root.is_dir():
        raise bridge.BridgeError("Cartella Kraken condivisa non disponibile")
    raw = bridge.canonical(bundle) + b"\n"
    dossier, name, body = index.publication(bundle, raw)
    stamp, digest = index.INDEX.fullmatch(name).groups()
    index.check_index(body, stamp, digest)
    index_raw = bridge.canonical(body) + b"\n"
    def gate():
        if precommit is not None:
            precommit(bundle, dossier, raw, name, index_raw)
    # The dossier is not shared before the first gate. A second gate occurs
    # exactly at the index rename, which is the publication commit marker.
    dest=_mobile_root(root,"Dossier",dossier) if dossier.startswith("D ") else root
    options={} if precommit is None else {"before_commit":gate}
    _publish_export_file(dest,dossier,raw,**options)
    if dest!=root:
        child_fd=os.open(dest,os.O_RDONLY|os.O_DIRECTORY|os.O_NOFOLLOW)
        try:os.fsync(child_fd)
        finally:os.close(child_fd)
    _publish_export_file(root,name,index_raw,**options)
    fd = os.open(root, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW)
    try:
        os.fsync(fd)
    finally:
        os.close(fd)
    return str((dest/dossier).relative_to(root))


def _prepare_private_origin():
    """One canonical producer/validator for either direct chat or legacy Drive."""
    original = bridge.prepare()
    outgoing = bridge.private_directory(bridge.OUTBOX, create=True)
    name = bridge.digest(original) + ".json"
    status = bridge.exclusive_json(outgoing, name, original)
    if status not in ("INSERITO", "GIA_PRESENTE"):
        raise bridge.BridgeError("Fotografia originale non confermata")
    bridge.verify_local_origin(original)
    return original, outgoing / name


def prepare_chat():
    """KDD -> chat: owner-only retained source, NEVER shared to FolderSync."""
    original, path = _prepare_private_origin()
    return path, bridge.digest(original), original["packet_sha256"]


def _require_recent_export(bundle):
    context = bridge.read_context(bundle)
    if (context["mercato"]["stato"] != "RECENTE" or context["saldo"]["stato"] != "RECENTE"):
        raise bridge.BridgeError("Saldo o mercato non recenti: handoff automatico non preparato")


def _retire_rejected_export(journal, pending, original):
    """Crash-idempotent owner-only preservation of a rejected pending journal.

    An orphan public dossier remains immutable; its missing index means it is
    not a committed publication. The private original and journal are retained.
    A future legitimate request is free to create a fresh pending journal.
    """
    archive = bridge.ensure_dir(journal / "rejected")
    raw = bridge.read_regular(pending, expected_parent=journal)
    filename = bridge.digest(original) + ".json"
    _publish_export_file(archive, filename, raw)
    bridge._sync_dir(archive)
    pending.unlink()
    bridge._sync_dir(journal)


def prepare_export(*, require_recent=False, precommit=None):
    """Publish only after final clocks, IDs and byte integrity are verified.

    precommit is a local KDD-27 validation function. It does not alter the
    historical KDD-24 schema or execute any remote Drive/FolderSync action.
    """
    outgoing = bridge.private_directory(bridge.OUTBOX, create=True)
    journal = bridge.ensure_dir(bridge.PRIVATE_ROOT / "drive-export")
    pending = journal / _PENDING_EXPORT
    with bridge._archive_write_lock(journal):
        retry = bridge._path_present(pending)
        if retry:
            raw = bridge.read_regular(pending, expected_parent=journal)
            record = bridge.strict_json(raw)
            digest = record.get("dossier_sha256")
            if (set(record) != {"dossier_sha256"} or not isinstance(digest, str)
                    or not bridge.HEX.fullmatch(digest)):
                raise bridge.BridgeError("Esportazione in corso non verificabile")
            original = bridge.strict_json(bridge.read_regular(
                outgoing / (digest + ".json"), expected_parent=outgoing))
            if bridge.verify_local_origin(original) != digest:
                raise bridge.BridgeError("Origine esportazione in corso discordante")
            if require_recent:
                # RECOVERY-04: the pending A belongs to an earlier request.
                # Only a VERIFIED, provably expired A may be archived and
                # skipped in this same call. An ambiguous origin or clock,
                # corrupt journal or identity mismatch must fail closed.
                context = bridge.read_context(original)
                state = (context["mercato"]["stato"], context["saldo"]["stato"])
                if (all(x in ("RECENTE", "DA_AGGIORNARE") for x in state)
                        and "DA_AGGIORNARE" in state):
                    _retire_rejected_export(journal, pending, original)
                    retry = False
                elif state != ("RECENTE", "RECENTE"):
                    raise bridge.BridgeError(
                        "Journal verificato ma freschezza non accertabile")
        if not retry:
            # A stale journal has been safely retired; begin the caller's B
            # transaction without asking for another manual request.
            original, _ = _prepare_private_origin()
            if require_recent:
                _require_recent_export(original)
            raw = bridge.canonical({"dossier_sha256": bridge.digest(original)}) + b"\n"
            _publish_export_file(journal, _PENDING_EXPORT, raw)

        bridge._sync_dir(journal)
        bridge._sync_dir(journal.parent)

        def gate(bundle, dossier_name, dossier_raw, index_name, index_raw):
            try:
                if require_recent:
                    _require_recent_export(bundle)
                # Names, logical digest, byte digest and sizes must be for
                # the exact bytes about to be exposed, not a prior file.
                expected_d, expected_i, metadata = index.publication(bundle, dossier_raw)
                stamp, digest = index.INDEX.fullmatch(index_name).groups()
                index.check_index(metadata, stamp, digest)
                if (expected_d != dossier_name or expected_i != index_name
                        or bridge.canonical(metadata) + b"\n" != index_raw
                        or metadata["sha256_byte"] != hashlib.sha256(dossier_raw).hexdigest()
                        or metadata["dimensione_byte"] != len(dossier_raw)):
                    raise bridge.BridgeError("Identita pubblicazione KDD discordante")
                if precommit is not None:
                    precommit(bundle, dossier_name, dossier_raw, index_name, index_raw)
            except (bridge.BridgeError, ValueError) as exc:
                raise ExportGateRejected("Handoff scaduto o non verificabile al commit") from exc

        # At most one verified old A can be retired in favour of the
        # caller's new B. This also covers A expiring BETWEEN the initial
        # pending-read check and the precommit gate, without any unbounded
        # retries or resubmission by the author.
        for attempt in range(2):
            try:
                if retry and (require_recent or precommit is not None):
                    bundle_raw = bridge.canonical(original) + b"\n"
                    dd, ii, metadata = index.publication(original, bundle_raw)
                    gate(original, dd, bundle_raw, ii,
                         bridge.canonical(metadata) + b"\n")
                dossier = _export_bundle(
                    original, precommit=gate if (
                        require_recent or precommit is not None) else None)
            except ExportGateRejected:
                if retry and require_recent:
                    # A callback mismatch alone is never permission to
                    # discard a still-fresh journal. Only the original bridge
                    # can establish that this very A is now expired.
                    context = bridge.read_context(original)
                    state=(context["mercato"]["stato"],context["saldo"]["stato"])
                    if (all(x in ("RECENTE","DA_AGGIORNARE") for x in state)
                            and "DA_AGGIORNARE" in state):
                        _retire_rejected_export(journal, pending, original)
                        retry=False
                        # Proceed with the originally requested B while still
                        # holding the same process lock; crash before the
                        # next pending is harmless because A was archived.
                        original,_=_prepare_private_origin()
                        if require_recent:
                            _require_recent_export(original)
                        raw=bridge.canonical({
                            "dossier_sha256":bridge.digest(original)})+b"\n"
                        _publish_export_file(journal,_PENDING_EXPORT,raw)
                        bridge._sync_dir(journal)
                        bridge._sync_dir(journal.parent)
                        continue
                # A newly-created B rejected at commit is retained privately
                # and removed from the active journal; a fresh/ambiguous A
                # remains pending for fail-closed manual investigation.
                if not retry:
                    _retire_rejected_export(journal,pending,original)
                raise
            pending.unlink()
            bridge._sync_dir(journal)
            return dossier
        raise bridge.BridgeError("RECOVERY04_LIMITE_TENTATIVI_SUPERATO")



def _find_origins(snapshots, *, current_lookup=False):
    """One bounded scan for requested snapshots; verify each original exactly once."""
    if any(not isinstance(s, str) or not bridge.HEX.fullmatch(s) for s in snapshots):
        raise ProposalValidationError("Identita della fotografia non valida")
    if not snapshots:
        return {}
    # A canonical persisted original necessarily contains the ASCII digest.
    # In a current consultation, decode only possible matches; leave other
    # historical originals to their ordinary archive readers. Every possible
    # match still goes through strict parsing, canonical identity and the
    # existing ambiguity check; file reads remain unchanged.
    needles=tuple(x.encode("ascii") for x in snapshots) if current_lookup else ()
    try:
        outgoing = bridge.private_directory(bridge.OUTBOX)
        matches = {}
        for path in outgoing.iterdir():
            if path.name.startswith(".kdd-event-") and path.name.endswith(".tmp"):
                continue
            if not re.fullmatch(r"[0-9a-f]{64}\.json", path.name):
                continue
            raw=bridge.read_regular(path, expected_parent=outgoing)
            if needles and not any(needle in raw for needle in needles):
                continue
            bundle = bridge.strict_json(raw)
            snapshot = bundle.get("packet_sha256")
            if isinstance(snapshot, str) and snapshot in snapshots:
                bridge.verify_local_origin(bundle)
                if snapshot in matches:
                    raise bridge.BridgeError("Fotografia KDD originaria assente o ambigua")
                matches[snapshot] = bundle
        if set(matches) != set(snapshots):
            raise bridge.BridgeError("Fotografia KDD originaria assente o ambigua")
        return matches
    except (bridge.BridgeError, OSError) as exc:
        raise PrivatePersistenceError(
            "STOP PERSISTENZA PRIVATA: origine KDD non verificabile") from exc


def evidence_chart_links(bundle):
    """Same original links before and after the proposal; no market requests."""
    import urllib.parse
    links = []
    p = bundle["packet"]
    for asset in p["patrimonio"]["posizioni"] + p.get("opportunita_esterne_scanner", []):
        tech = asset.get("analisi_4tf") or asset.get("analisi_candidato_4tf") or {}
        key = tech.get("pair_key")
        if not key:
            continue
        for label in ("4H", "15m", "1H", "1D"):
            frame = tech.get("timeframe", {}).get(label, {})
            f = frame.get("evidenza_4tf", frame)
            if not f.get("serie_ohlcv_chiuse"):
                continue
            href = "/grafico/evidenza?" + urllib.parse.urlencode({
                "snapshot": bundle["packet_sha256"], "pair": key, "tf": label.lower()})
            links.append("<a href='" + html.escape(href, quote=True) + "'>" +
                         html.escape(str(tech.get("coppia") or key) + " · " + key + " " + label) + "</a>")
    return list(dict.fromkeys(links))


def evidence_archive_page(snapshot=None, *, now=None):
    """Read-only browsing of the existing private immutable outbox.
    A proposal, remote index or current market observation is not a prerequisite.
    """
    import urllib.parse
    esc = lambda value: html.escape(str(value), quote=True)
    links = []
    if snapshot is not None:
        bundle = _find_origins({snapshot})[snapshot]
        read=bridge.read_context(bundle, now=now)
        links = evidence_chart_links(bundle)
        body = ("<p>Snapshot originale " + esc(snapshot) + " · preparato " +
                esc(bundle["preparato_utc"]) + "</p><p>" +
                (" · ".join(links) if links else "Nessuna serie originale 4TF conservata in questa fotografia.") +
                "</p><p><a href='/gpt/grafici'>Altre fotografie originali</a></p>")
        for label,key in (("Serie Spot/Futures storiche","storico_analitico"),("Regime, fondamentali, macro, eventi","evidenze_economiche_alla_lettura"),
                          ("Flussi Spot","flussi_spot_patrimonio_alla_lettura"),("Futures","mercati_futures_alla_lettura"),("Rete e DeFi","rete_defi_alla_lettura")):
            if read.get(key) is not None:
                body+="<details><summary>"+esc(label)+"</summary><pre style='white-space:pre-wrap'>"+esc(json.dumps(read[key],ensure_ascii=False,indent=2))+"</pre></details>"
    else:
        entries = {}
        if bridge._path_present(bridge.PRIVATE_ROOT / bridge.OUTBOX):
            outgoing = bridge.private_directory(bridge.OUTBOX)
            for path in outgoing.iterdir():
                if not re.fullmatch(r"[a-f0-9]{64}\.json", path.name):
                    continue
                original = bridge.strict_json(bridge.read_regular(path, expected_parent=outgoing))
                origin = bridge.verify_local_origin(original)
                if path.name != origin + ".json" or bridge.digest(original.get("packet")) != original.get("packet_sha256"):
                    raise PrivatePersistenceError("Fotografia archiviata non coerente")
                key = original["packet_sha256"]
                if key in entries:
                    raise PrivatePersistenceError("Fotografia archiviata ambigua")
                entries[key] = (bridge.instant(original["preparato_utc"]),origin)
        for key, (stamp,identity) in sorted(entries.items(), key=lambda item:(item[1],item[0]), reverse=True):
            href = "/gpt/grafici?" + urllib.parse.urlencode({"snapshot":key})
            links.append("<li><a href='" + esc(href) + "'>" + esc("D "+index.label(stamp.isoformat(),identity)) +
                         " · " + esc(stamp.isoformat()) + "</a> · <a href='/gpt?origine="+key+
                         "#kdd-evidence-refresh'>Aggiorna asset di questo dossier</a></li>")
        body = ("<p>Seleziona la fotografia già conservata, anche senza proposta GPT.</p><ul>" +
                "".join(links) + "</ul>" if links else
                "<p>Nessuna fotografia originale conservata. Usa la richiesta dossier già esistente.</p>")
    return ("<!doctype html><html lang='it'><head><meta charset='utf-8'>"
            "<meta name='viewport' content='width=device-width, initial-scale=1'>"
            "<title>KDD · Grafici originali</title><style>body{font:16px/1.5 system-ui;"
            "max-width:900px;margin:auto;padding:16px;overflow-wrap:anywhere;background:#0b1120;color:#e5edf9}"
            "a{color:#7dd3fc}li{margin:12px 0}</style></head><body>"
            "<p><a href='/'>KDD</a> · <a href='/gpt'>Dossier e proposte GPT</a></p>"
            "<h1>Grafici delle evidenze originali del dossier</h1>"
            "<p><a href='/gpt/grafici?storico=1'>Consulta osservazioni Spot/Futures dell'archivio periodico (senza refresh)</a></p>"
            "<p>Fotografie locali immutabili; nessuna nuova acquisizione, nessuna proposta richiesta. "
            "Orari e mercati originali restano distinti dai grafici aggiornati.</p>" + body + "</body></html>")


def analytic_archive_page(query=None, *, now=None, root=None):
    """Select a bounded past interval from the original public archive.
    No dossier, proposal, Drive transfer, current wallet or acquisition needed.
    """
    from scripts import kdd27_runtime as rt
    import datetime as dt
    from html import escape
    q=query or {"storico":["1"]}
    allowed={"storico","da","a","pair","key","token","famiglia"}
    if set(q)-allowed or any(not isinstance(v,list) or len(v)!=1 for v in q.values()) or q.get("storico")!=["1"]:
        raise ValueError("Parametri storico")
    current=rt.instant(now)
    def val(k,default=""):return q.get(k,[default])[0]
    start=val("da");end=val("a")
    pair=val("pair");key=val("key");token=val("token");family=val("famiglia","mercati")
    form=("<form action='/gpt/grafici' method='get'><input type='hidden' name='storico' value='1'>"
          "<p>Periodo UTC (fino a tre giorni, anche molto precedenti): "
          "<label>Dal <input required type='date' name='da' value='"+escape(start,quote=True)+"'></label> "
          "<label>Al <input required type='date' name='a' value='"+escape(end,quote=True)+"'></label></p>"
          "<p><label>Famiglia <select name='famiglia'>"+''.join(
              "<option value='"+f+"'"+(" selected" if family==f else "")+">"+label+"</option>"
              for f,label in (("mercati","Spot / Futures"),("primary_events","Eventi primari"),("macro_context","Macro"),("network_defi","Rete / DeFi")))+
          "</select></label></p><p><label>Coppia Spot nativa <input name='pair' placeholder='BTC/USD' value='"+escape(pair,quote=True)+"'></label> "
          "<label>Chiave REST <input name='key' placeholder='XXBTZUSD' value='"+escape(key,quote=True)+"'></label></p>"
          "<p><label>Asset Futures <input name='token' placeholder='BTC' value='"+escape(token,quote=True)+"'></label></p>"
          "<button>Consulta originali storici</button></form>")
    body=""
    if start or end:
        if not (re.fullmatch(r"[0-9]{4}-[0-9]{2}-[0-9]{2}",start) and re.fullmatch(r"[0-9]{4}-[0-9]{2}-[0-9]{2}",end)):
            raise ValueError("Date UTC")
        lo=dt.datetime.combine(dt.date.fromisoformat(start),dt.time(),tzinfo=dt.timezone.utc)
        hi=min(dt.datetime.combine(dt.date.fromisoformat(end)+dt.timedelta(days=1),dt.time(),tzinfo=dt.timezone.utc)-dt.timedelta(microseconds=1),current)
        if not lo<hi or hi-lo>dt.timedelta(days=3):raise ValueError("Periodo non valido: massimo tre giorni")
        if family=="mercati":
            if bool(pair)!=bool(key) or (pair and not re.fullmatch(r"[A-Z0-9._-]{1,20}/[A-Z0-9._-]{1,20}",pair)) or (key and not re.fullmatch(r"[A-Za-z0-9_.-]{2,48}",key)) or (token and not re.fullmatch(r"[A-Z0-9._-]{1,20}",token)) or not (pair or token):
                raise ValueError("Indicare coppia e chiave native, oppure asset Futures")
            data=rt.analytic_archive_context([(pair,key)] if pair else [],[token] if token else [],hi,
                                             root=root,since=lo,limit=500)
        elif family in ("primary_events","macro_context","network_defi"):
            obs=rt.read_analytic_history(family,lo,hi,root=root,limit=12)
            data={"stato":"STORICO_NON_ATTESTA_FRESCHEZZA","famiglia":family,"osservazioni":obs,
                  "limite":"Ultime 12 osservazioni del periodo; restringere le date per consultarne altre."}
        else:raise ValueError("Famiglia non valida")
        raw=json.dumps(data,ensure_ascii=False,indent=2)
        if len(raw.encode())>8_000_000:body="<p>Risposta troppo ampia: restringere il periodo.</p>"
        else:body="<pre style='white-space:pre-wrap;overflow-wrap:anywhere'>"+escape(raw)+"</pre>"
    return ("<!doctype html><meta charset='utf-8'><meta name='viewport' content='width=device-width'>"
            "<h1>Osservazioni storiche dell'archivio periodico</h1><p><a href='/gpt/grafici'>Archivio</a></p>"
            "<p>Nessun nuovo dato, dossier o proposta necessari. I periodi sono UTC; le evidenze storiche non certificano la freschezza.</p>"+form+body)

def find_origin(proposal):
    """Origin is private KDD evidence, never part of FolderSync transport."""
    snapshot = proposal.get("snapshot_id") if isinstance(proposal, dict) else None
    if not isinstance(snapshot, str) or not bridge.HEX.fullmatch(snapshot):
        raise ProposalValidationError("Identita della fotografia non valida")
    if _CONSULTATION.get() is not None:
        return _find_origins({snapshot}, current_lookup=True)[snapshot]
    return _find_origins({snapshot})[snapshot]


def validate_raw(raw, *, require_current=False):
    scope=_CONSULTATION.get() if not require_current else None
    if scope is not None and raw in scope:
        return scope[raw][0]
    try:
        proposal, _ = bridge.read_proposal_return(raw)
    except bridge.BridgeError as exc:
        raise ProposalValidationError("STOP VALIDAZIONE: documento non valido") from exc
    bundle = find_origin(proposal)
    try:
        evidence=proposal_evidence(proposal)
        views={} if scope is not None else None
        if views is None:
            bridge.validate_proposal(proposal,bundle,economic_evidence=evidence)
        else:
            bridge.validate_proposal(proposal,bundle,economic_evidence=evidence,consultation_views=views)
        if require_current:
            bridge.require_current_evidence(proposal,bundle,evidence)
    except bridge.BridgeError as exc:
        raise ProposalValidationError("STOP VALIDAZIONE: proposta incompatibile") from exc
    item=(proposal,bundle)
    if scope is not None:
        scope[raw]=(item,views)
    return item



def _approved_head(approved):
    """Use the bridge's approved version chain, never just a syntactically valid SHA."""
    if not approved:
        return None
    heads = set(approved) - {
        entry["proposta"].get("sostituisce_sha256") for entry in approved.values()
    }
    if len(heads) != 1:
        raise bridge.BridgeError("Successione approvazioni ambigua: STOP")
    return next(iter(heads))


def _private_file_identity(path):
    """None ONLY for proven ENOENT. EIO, symlink and unsafe inode are STOP."""
    try:
        info = os.lstat(path)
    except FileNotFoundError:
        return None
    except OSError as exc:
        raise bridge.BridgeError("Voce privata non verificabile: STOP") from exc
    if (not stat.S_ISREG(info.st_mode) or info.st_uid != os.getuid()
            or info.st_mode & 0o077 or info.st_nlink != 1):
        raise bridge.BridgeError("Voce privata non regolare: STOP")
    return (info.st_dev, info.st_ino)


def _approvals_unchecked():
    """Strict archive reader for continuity reconciliation; no recursion."""
    # Never mistake an unreadable approval archive for an empty consent chain.

    try:
        try:
            folder = bridge.private_directory(bridge.ARCHIVE)
        except bridge.BridgeError:
            if _missing_private_directory(bridge.ARCHIVE):
                return {}
            raise
        identity = bridge._check_dir(folder)
        versions = bridge.load_archive()
        if bridge._check_dir(folder) != identity:
            raise bridge.BridgeError("Archivio approvazioni sostituito")
        expected = {p.stem for p in folder.iterdir()
                    if re.fullmatch(r"[0-9a-f]{64}\.json", p.name)}
        if expected != set(versions):
            raise bridge.BridgeError("Archivio approvazioni non riconciliato")
        return versions
    except (OSError, bridge.BridgeError) as exc:
        raise bridge.BridgeError("STOP ARCHIVIO APPROVAZIONI: stato non verificabile") from exc


def _checked_approvals():
    return _verify_continuity()[1]


# Downward dependency injection: Bridge never imports Exchange. All direct
# approved_html() consumers use this exact fail-closed continuity validator.
bridge._approval_view_reader = _checked_approvals


# Document lifecycle, independent of the decision/event/witness chain.
# The existing private INCOMING_NAME remains the atomic current reference
# and retains its original proposal schema. History is committed BEFORE
# changing it; the current version may therefore also be in history after
# an interrupted transition, but is never displayed as superseded then.
_PROPOSAL_ARCHIVE = "proposal_versions"
_PROPOSAL_INDEX = "proposal_versions.json"
_PROPOSAL_INDEX_SCHEMA = "kdd_proposal_history_v001"


def _successor(new, old):
    """Strict creation order and non-regressing KDD observation; equal is ambiguous."""
    return (bridge.instant(new["creato_utc"]) > bridge.instant(old["creato_utc"])
            and bridge.instant(new["snapshot_utc"]) >= bridge.instant(old["snapshot_utc"]))


def _read_proposal_history(folder, current, current_raw=None, current_bundle=None, *, closed=False):
    """Verify immutable versions and the durable ordered index, not human choices.

    The sole permitted unindexed original is the still-current proposal:
    interruption between preserving it and committing the updated index.
    The sole permitted indexed current is the last one: interruption before
    replacing the current reference. Neither is a supersession.
    """
    parent_identity = bridge._check_dir(folder)
    directory = folder / _PROPOSAL_ARCHIVE
    marker = folder / _PROPOSAL_INDEX
    current_sha = bridge.digest(current) if current is not None else None
    try:
        os.lstat(marker)
    except FileNotFoundError:
        indexed = []
        byte_hashes = {}
    else:
        obj = bridge.strict_json(bridge.read_regular(marker, expected_parent=folder))
        if (not isinstance(obj, dict) or set(obj) != {"schema", "versions", "byte_sha256"}
                or obj["schema"] != _PROPOSAL_INDEX_SCHEMA
                or not isinstance(obj["versions"], list)
                or any(not isinstance(x, str) or not bridge.HEX.fullmatch(x)
                       for x in obj["versions"])
                or len(set(obj["versions"])) != len(obj["versions"])
                or not isinstance(obj["byte_sha256"], dict)
                or set(obj["byte_sha256"]) != set(obj["versions"])
                or any(not isinstance(x, str) or not bridge.HEX.fullmatch(x)
                       for x in obj["byte_sha256"].values())):
            raise bridge.BridgeError("Indice storico proposte non valido")
        indexed = obj["versions"]
        byte_hashes = obj["byte_sha256"]

    records = {}
    origins = ({current["snapshot_id"]: current_bundle}
               if current is not None and current_bundle is not None else {})
    try:
        os.lstat(directory)
    except FileNotFoundError:
        pass
    else:
        identity = bridge._check_dir(directory)
        for path in directory.iterdir():
            if re.fullmatch(r"\.kdd-proposal-history-[A-Za-z0-9_-]+\.tmp", path.name):
                _private_file_identity(path)
                continue
            if not re.fullmatch(r"[0-9a-f]{64}\.json", path.name):
                raise bridge.BridgeError("Voce storica inattesa")
            raw = bridge.read_regular(path, expected_parent=directory)
            proposal = bridge.strict_json(raw)
            if (not isinstance(proposal, dict)
                    or not bridge.proposal_shape(proposal)
                    or bridge.digest(proposal) != path.stem):
                raise bridge.BridgeError("Originale storico non integro")
            if (path.stem in byte_hashes
                    and hashlib.sha256(raw).hexdigest() != byte_hashes[path.stem]):
                raise bridge.BridgeError("Byte originali storici discordanti")
            if path.stem == current_sha and raw != current_raw:
                raise bridge.BridgeError("Originale corrente e copia storica discordanti")
            snapshot = proposal["snapshot_id"]
            if not isinstance(snapshot, str) or not bridge.HEX.fullmatch(snapshot):
                raise bridge.BridgeError("Fotografia storica non valida")
            records[path.stem] = proposal
        if bridge._check_dir(directory) != identity:
            raise bridge.BridgeError("Archivio proposte sostituito")
    # Current validation already verified its origin. Batch only the remaining
    # distinct snapshots: at most two outbox scans per document-state read,
    # no persistent cache and no reuse across operations.
    origins.update(_find_origins({p["snapshot_id"] for p in records.values()} - set(origins)))
    for proposal in records.values():
        if (proposal["snapshot_utc"]
                != origins[proposal["snapshot_id"]]["packet"]["rilevazione_kdd_utc"]
                or bridge.instant(proposal["creato_utc"])
                < bridge.instant(proposal["snapshot_utc"])):
            raise bridge.BridgeError("Fotografia storica incoerente")
        if proposal["schema"] in bridge.PROSPECTIVE_SCHEMAS:
            bridge.validate_proposal(proposal,origins[proposal["snapshot_id"]],
                now=bridge.instant(proposal["creato_utc"]),economic_evidence=proposal_evidence(proposal))
    if bridge._check_dir(folder) != parent_identity:
        raise bridge.BridgeError("Inbox proposte sostituita")
    expected = set(indexed)
    if (not expected.issubset(records)
            or set(records) - expected - ({current_sha} if current_sha else set())
            or (current_sha in expected and indexed[-1] != current_sha)
            or (current is None and not closed and (records or indexed))):
        raise bridge.BridgeError("Indice e originali storici non riconciliati")
    ordered = [records[sha] for sha in indexed if sha != current_sha]
    if current is not None:
        ordered.append(current)
    if any(not _successor(b, a) for a, b in zip(ordered, ordered[1:])):
        raise bridge.BridgeError("Successione storica incoerente")
    return ({sha: records[sha] for sha in indexed if sha != current_sha},
            (indexed, byte_hashes))


def _write_history_file(folder, name, raw, *, immutable=False, before_commit=None):
    """Same-directory durable publication, under the existing decision flock."""
    if len(raw) > bridge.MAX_BYTES:
        raise bridge.BridgeError("Documento storico troppo grande: STOP")
    target = folder / name
    if immutable and bridge._path_present(target):
        if bridge.read_regular(target, expected_parent=folder) != raw:
            raise bridge.BridgeError("Collisione originale storico: STOP")
        bridge._sync_dir(folder)
        return
    stage = None
    try:
        with tempfile.NamedTemporaryFile(prefix=".kdd-proposal-history-",
                                         suffix=".tmp", dir=folder, delete=False) as f:
            stage = Path(f.name)
            f.write(raw)
            f.flush()
            os.fsync(f.fileno())
        os.chmod(stage, 0o600)
        if immutable and bridge._path_present(target):
            raise bridge.BridgeError("Collisione originale storico: STOP")
        if before_commit is not None:before_commit()
        try:
            os.replace(stage, target)
            stage = None
            bridge._sync_dir(folder)
        except (OSError, bridge.BridgeError) as exc:
            raise bridge.PublicationUncertain(
                "PUBBLICAZIONE_INCERTA: storico proposte da riconciliare") from exc
    finally:
        if stage is not None:
            stage.unlink(missing_ok=True)


def _preserve_current(folder, raw, proposal, indexed):
    sha = bridge.digest(proposal)
    directory = bridge.ensure_dir(folder / _PROPOSAL_ARCHIVE)
    _write_history_file(directory, sha + ".json", raw, immutable=True)
    # A successfully fsynced index also makes creation of its sibling archive
    # directory durable. A retry may find the predecessor already indexed.
    versions, hashes = indexed
    versions = versions if sha in versions else [*versions, sha]
    hashes = {**hashes, sha: hashlib.sha256(raw).hexdigest()}
    _write_history_file(folder, _PROPOSAL_INDEX, bridge.canonical({
        "schema": _PROPOSAL_INDEX_SCHEMA, "versions": versions,
        "byte_sha256": hashes}) + b"\n")


def _check_current_chain(item, approved, events):
    """A restored old reference is not a newly deliberable current document."""
    if item is None:
        return
    proposal = item[0]
    sha = bridge.digest(proposal)
    head = _approved_head(approved)
    # The approved chain may contain legitimate legacy approvals with equal
    # proposal timestamps; an already approved head is not a new deliberation.
    anchors = ([] if sha in approved else
               [entry["proposta"] for entry in approved.values()])
    anchors += [e["proposta"] for e in events
                if "proposta" in e and e["versione_sha256"] != sha]
    if ((sha in approved and sha != head)
            or (sha not in approved and proposal["sostituisce_sha256"] != head)
            or any(not _successor(proposal, p) for p in anchors)):
        raise PrivatePersistenceError(
            "STOP PERSISTENZA PRIVATA: corrente incoerente con deliberazioni conservate")


def _reconcile_current(folder, item, approved, events):
    """Under the existing decision flock, verify chain then retry durability.

    The staged bytes were fsynced before rename. Directory syncs must succeed
    even after restart, without relying on a volatile uncertainty flag.
    """
    _check_current_chain(item, approved, events)
    if item is None:
        return
    try:
        directory = folder / _PROPOSAL_ARCHIVE
        if bridge._path_present(directory):
            bridge._sync_dir(directory)
        bridge._sync_dir(folder)
    except (OSError, bridge.BridgeError) as exc:
        raise PrivatePersistenceError(
            "STOP PERSISTENZA PRIVATA: corrente da riconciliare") from exc


def receive(raw):
    """Import the operational copy; no decision or local growing archive."""
    with _proposal_writer():
        return _receive_locked(raw)


def _receive_locked(raw, *, synced=False):
    proposal,bundle=validate_raw(raw)
    proposal,ref=bridge.read_proposal_return(raw)
    sha=bridge.digest(proposal)
    folder=bridge.private_directory(bridge.INBOX,create=True)
    final=folder/INCOMING_NAME
    before=_private_file_identity(final)
    item,oldraw,oldref=_current_state(folder)
    if item is not None:
        previous=item[0]
        if bridge.digest(previous)==sha:
            if oldref is not None or ref is None:
                try:bridge._sync_dir(folder)
                except (OSError,bridge.BridgeError) as exc:
                    raise bridge.PublicationUncertain("PUBBLICAZIONE_INCERTA: inbox da riconciliare") from exc
                return sha
        else:
            order=bridge.proposal_order(proposal,ref)
            oldorder=bridge.proposal_order(previous,oldref)
            if order<oldorder:
                return sha  # late delivery never rolls back the current copy
            if order==oldorder:
                raise ProposalValidationError("cronologia proposta ambigua")
        if ref is None:
            raise ProposalValidationError("Nuova proposta senza originale datato Drive")
        if oldref is None:
            # One-time preservation of the pre-existing legacy current.
            # Never remove unique legacy bytes or modify earlier originals.
            # This closed legacy archive is not used for new deposits.
            _,indexed=_read_proposal_history(folder,previous,oldraw,item[1])
            _preserve_current(folder,oldraw,previous,indexed)
    elif ref is None:
        # A pre-existing raw file can be restored/read, but never start a
        # growing local archive. Subsequent deposits require the Drive path.
        pass
    def before_commit():
        if _private_file_identity(final)!=before:
            raise PrivatePersistenceError("Inbox privata mutata durante ricezione")
    try:
        # Use the existing durable, atomic writer. Keep exact received bytes.
        _write_history_file(folder,INCOMING_NAME,raw if ref is not None else bridge.canonical(proposal)+b"\n",
                            before_commit=before_commit)
    except (bridge.PublicationUncertain,PrivatePersistenceError):
        raise
    except (OSError,bridge.BridgeError) as exc:
        raise PrivatePersistenceError("STOP PERSISTENZA PRIVATA: copia corrente non conservata") from exc
    return sha


def receive_synced():
    """Read the local FolderSync file. It may remain or return after decision."""
    source = EXCHANGE_ROOT / INCOMING_NAME
    # Only the external/shared-storage read is translated to a recoverable
    # FolderSync STOP. Errors in the private commit must never be hidden here.
    try:
        try:
            shared_dir = EXCHANGE_ROOT.lstat()
        except FileNotFoundError:
            return None  # A genuinely missing shared directory is not EIO.
        if not stat.S_ISDIR(shared_dir.st_mode):
            raise bridge.BridgeError("Cartella FolderSync non regolare: STOP")
        try:
            info = source.lstat()
        except FileNotFoundError:
            # Do not interpret a vanished/replaced parent as missing proposal.
            current_dir = EXCHANGE_ROOT.lstat()
            if (current_dir.st_dev, current_dir.st_ino) != (
                    shared_dir.st_dev, shared_dir.st_ino):
                raise bridge.BridgeError("Cartella FolderSync sostituita: STOP")
            return None
        if not stat.S_ISREG(info.st_mode) or info.st_size > bridge.MAX_BYTES:
            raise bridge.BridgeError("Proposta FolderSync non regolare")
        fd = os.open(source, os.O_RDONLY | getattr(os, "O_NOFOLLOW", 0))
        try:
            opened = os.fstat(fd)
            if (opened.st_dev, opened.st_ino) != (info.st_dev, info.st_ino):
                raise bridge.BridgeError("Proposta FolderSync sostituita")
            with os.fdopen(fd, "rb", closefd=False) as stream:
                raw = stream.read(bridge.MAX_BYTES + 1)
            if len(raw) > bridge.MAX_BYTES:
                raise bridge.BridgeError("Proposta FolderSync troppo grande")
        finally:
            os.close(fd)
    except OSError as exc:
        raise FolderSyncError("STOP FolderSync: errore filesystem condiviso") from exc
    except bridge.BridgeError as exc:
        raise FolderSyncError("STOP FolderSync: file condiviso non verificabile") from exc
    # Exact known versions are inert, including undecided superseded ones.
    # Keep private persistence failures distinct from shared transport errors.
    try:
        bridge.strict_json(raw)
    except bridge.BridgeError as exc:
        raise ProposalValidationError("STOP VALIDAZIONE: proposta ricevuta malformata") from exc
    try:
        with _proposal_writer():
            return _receive_locked(raw, synced=True)
    except bridge.PublicationUncertain as exc:
        raise PrivatePersistenceError(str(exc)) from exc

_PRIVATE_STOP = "STOP PERSISTENZA PRIVATA: proposta non leggibile o non verificabile"


def _missing_private_directory(name):
    """Verified absence of one private directory, never an obscured EIO."""
    if name not in (bridge.INBOX, bridge.ARCHIVE):
        raise bridge.BridgeError("Directory privata non autorizzata")
    root = bridge.PRIVATE_ROOT
    chain = (Path.home() / ".local", Path.home() / ".local" / "state",
             root.parent, root, root / name)
    for path in chain:
        try:
            os.lstat(path)
        except FileNotFoundError:
            return True
        bridge._check_dir(path, owner_only=path in
                          (root.parent, root, root / name))
    return False


def _missing_private_inbox():
    return _missing_private_directory(bridge.INBOX)


def _current_state(folder):
    """Read only the operational copy, not the historic decision chain."""
    try:
        path=folder/INCOMING_NAME
        identity=bridge._check_dir(folder)
        try:
            os.lstat(path)
        except FileNotFoundError:
            if bridge._check_dir(folder)!=identity:raise bridge.BridgeError("Inbox sostituita")
            return None,None,None
        raw=bridge.read_regular(path,expected_parent=folder)
        item=validate_raw(raw)
        _,ref=bridge.read_proposal_return(raw)
        if bridge._check_dir(folder)!=identity:raise bridge.BridgeError("Inbox sostituita")
        return item,raw,ref
    except (bridge.BridgeError,OSError,TypeError,KeyError) as exc:
        raise PrivatePersistenceError(_PRIVATE_STOP) from exc


def _pending_state(folder):
    """Legacy-only archive reading; the new current is not part of it."""
    item,raw,ref=_current_state(folder)
    if ref is not None:
        history,indexed=_read_proposal_history(folder,None,closed=True)
    elif item is not None:
        history,indexed=_read_proposal_history(folder,item[0],raw,item[1])
    else:
        history,indexed=_read_proposal_history(folder,None,closed=True)
    return item,raw,history,indexed


def _document_state():
    try:
        folder=bridge.private_directory(bridge.INBOX)
    except bridge.BridgeError:
        if _missing_private_inbox():return None,None,{},([], {})
        raise
    return _pending_state(folder)


def current_document():
    """Return one verified snapshot of the operational document and its reference."""
    try:
        folder=bridge.private_directory(bridge.INBOX)
    except bridge.BridgeError as exc:
        try:
            if _missing_private_inbox():return None,None
        except (bridge.BridgeError,OSError) as inner:
            raise PrivatePersistenceError(_PRIVATE_STOP) from inner
        raise PrivatePersistenceError(_PRIVATE_STOP) from exc
    item,_,ref=_current_state(folder)
    return item,ref


def pending():
    return current_document()[0]


def current_archive_reference():
    return current_document()[1]


def proposal_history():
    """Frozen pre-existing local history only; new originals reside on Drive."""
    return _document_state()[2]


def drive_archive_html(ref=None):
    if ref is None:
        return "<p>Le proposte datate si consultano su Drive, cartella KDD_ARCHIVIO_PROPOSTE.</p>"
    esc=lambda x:html.escape(str(x),quote=True)
    return ("<p><a href='https://drive.google.com/drive/folders/"+esc(ref["folder_id"])+
            "'>Apri archivio proposte su Drive</a> · <a href='https://drive.google.com/file/d/"+
            esc(ref["file_id"])+"/view'>Originale datato della proposta</a></p>"+
            "<p>Nome originale: "+esc(ref["nome"])+"</p>")


def _review_snapshot_clock(bundle,*,native_clock=False):
    pkt=bundle["packet"]
    composed=bridge.instant(pkt["rilevazione_kdd_utc"])
    mark=pkt.get("quotazioni_riesame")
    observed=(bridge.instant(mark["osservato_utc"]) if native_clock and isinstance(mark,dict)
              and mark.get("osservato_utc") else composed)
    if observed>composed:raise bridge.BridgeError("Ticker archivio futuro")
    return observed


def _first_review_snapshot(horizon,now,*,native_clock=False):
    """First archived market snapshot at/after the declared horizon.
    No fall-forward to a later, more favourable or better-covered observation.
    """
    folder=bridge.private_directory(bridge.OUTBOX)
    chosen=None;ties=set()
    for path in folder.iterdir():
        if not re.fullmatch(r"[0-9a-f]{64}\.json",path.name):continue
        bundle=bridge.strict_json(bridge.read_regular(path,expected_parent=folder))
        pkt=bundle.get("packet")
        if (bundle.get("schema")!=bridge.SCHEMA_BUNDLE or not isinstance(pkt,dict)
                or bridge.digest(bundle)!=path.stem or bridge.digest(pkt)!=bundle.get("packet_sha256")):
            raise bridge.BridgeError("Archivio fotografie non verificabile")
        observed=_review_snapshot_clock(bundle,native_clock=native_clock)
        composed=bridge.instant(pkt["rilevazione_kdd_utc"])
        generated=bridge.instant(pkt["generato_utc"])
        if not observed<=composed<=generated<=now:
            raise bridge.BridgeError("Cronologia archivio fotografie non verificabile")
        if observed<horizon:continue
        if chosen is None or observed<chosen[0]:
            chosen=(observed,bundle);ties={bundle["packet_sha256"]}
        elif observed==chosen[0]:
            ties.add(bundle["packet_sha256"])
    if len(ties)>1:raise bridge.BridgeError("Prima fotografia dopo orizzonte ambigua")
    return chosen[1] if chosen is not None else None



def _first_economic_observation(horizon, now, *, required_tokens=None):
    """Use existing outbox AND SQLite archives; no new refresh or storage."""
    from scripts import kdd27_runtime as runtime
    try:
        candidates=(runtime.review_observations(horizon,now) if required_tokens is None else
                    runtime.review_observations(horizon,now,required_tokens=required_tokens))
    except (OSError,ValueError,TypeError,KeyError,runtime.sqlite3.Error,runtime.zlib.error) as exc:
        raise bridge.BridgeError("Archivio osservazioni KDD-27 non verificabile") from exc
    folder=bridge.private_directory(bridge.OUTBOX)
    for path in folder.iterdir():
        if not re.fullmatch(r"[0-9a-f]{64}\.json",path.name):continue
        raw=bridge.read_regular(path,expected_parent=folder)
        bundle=bridge.strict_json(raw)
        if raw!=bridge.canonical(bundle)+b"\n":
            raise bridge.BridgeError("Originale fotografia non canonico")
        pkt=bundle.get("packet")
        if (bundle.get("schema")!=bridge.SCHEMA_BUNDLE or not isinstance(pkt,dict)
                or bridge.digest(bundle)!=path.stem or bridge.digest(pkt)!=bundle.get("packet_sha256")):
            raise bridge.BridgeError("Archivio fotografie non verificabile")
        composed=bridge.instant(pkt["rilevazione_kdd_utc"])
        generated=bridge.instant(pkt["generato_utc"])
        if not composed<=generated<=now:
            raise bridge.BridgeError("Cronologia archivio fotografie non verificabile")
        mark=pkt.get("quotazioni_riesame")
        observed=bridge.instant(mark["osservato_utc"]) if isinstance(mark,dict) and mark.get("osservato_utc") else composed
        if observed>composed:raise bridge.BridgeError("Ticker archivio futuro")
        if observed<horizon:continue
        candidates.append({"observation_id":bundle["packet_sha256"],"family":"OUTBOX",
                           "sha256":path.stem,"osservato_utc":observed.isoformat(),
                           "quotazioni":mark})
    if not candidates:return None
    earliest=min(bridge.instant(r["osservato_utc"]) for r in candidates)
    tied=[r for r in candidates if bridge.instant(r["osservato_utc"])==earliest]
    if len({bridge.digest(r["quotazioni"]) for r in tied})>1:
        raise bridge.BridgeError("Prima osservazione dopo orizzonte ambigua")
    return sorted(tied,key=lambda r:(r["family"],r["observation_id"]))[0]



def review_archived_proposal(version,later_snapshot=None,*,now=None):
    """Reuse exact archived originals and verified author events. No writes/API.

    Deliberation precedes the later price observation for a prospectively
    registered comparison. A published but undecided proposal remains a
    descriptive comparison: its creation string alone is not proof of timing.
    """
    if (not isinstance(version,str) or not bridge.HEX.fullmatch(version)
            or later_snapshot is not None and (not isinstance(later_snapshot,str) or not bridge.HEX.fullmatch(later_snapshot))):
        raise bridge.BridgeError("Identita riesame non valida")
    current,ref=current_document()
    try:history=proposal_history()
    except (bridge.BridgeError,OSError):history={}
    try:events,approvals=_verify_continuity()
    except (bridge.BridgeError,OSError):events,approvals=[],{}
    proposal=history.get(version)
    if current and bridge.digest(current[0])==version:proposal=current[0]
    if proposal is None and version in approvals:proposal=approvals[version]["proposta"]
    if proposal is None:
        proposal=next((e["proposta"] for e in events if e["versione_sha256"]==version and "proposta" in e),None)
    if proposal is None:raise bridge.BridgeError("Versione non locale: recupera originale datato da Drive in chat")
    moment=bridge.checked_now(now)
    origin=find_origin(proposal)
    evidence=proposal_evidence(proposal)
    comp=bridge.prospective_comparison(proposal,origin,economic_evidence=evidence)
    if comp["stato"]!="SIMULAZIONE_NON_APPROVATA":
        return dict(comp,versione_sha256=version)
    horizon=bridge.instant(comp["orizzonte_utc"])
    if later_snapshot is None and comp.get("modello")=="SPOT_FUTURES_V1":
        from scripts import kdd27_runtime as rt
        needed={sym for row in comp["scenari"].values() for sym,p in row["posizioni_futures"].items() if Decimal(p["q"])}
        candidates=rt.review_futures_observations(horizon,moment,origin_id=proposal["snapshot_id"],contracts=needed) if moment>=horizon else []
        if len({x["sha256"] for x in candidates})>1:raise bridge.BridgeError("Prima evidenza Futures ambigua")
        later=_first_review_snapshot(horizon,moment,native_clock=True) if moment>=horizon else None
        observed=candidates[0] if candidates else None
        if observed is not None and later is not None and bridge.instant(observed["osservato_utc"])==_review_snapshot_clock(later,native_clock=True):
            pkt=later["packet"]
            if ([observed["quotazioni"],observed["mercati"],bridge.instant(observed["assembled"])]
                    !=[pkt.get("quotazioni_riesame"),(pkt.get("futures_v001") or {}).get("mercati"),bridge.instant(pkt["generato_utc"])]):
                raise bridge.BridgeError("Prima osservazione Futures dopo orizzonte ambigua")
        if observed is not None and (later is None or bridge.instant(observed["osservato_utc"])<=_review_snapshot_clock(later,native_clock=True)):
            result=bridge.review_futures_marks(proposal,comp,observed["quotazioni"],observed["mercati"],
                observed_utc=observed["osservato_utc"],observation_id=observed["observation_id"],
                assembled=observed["assembled"],now=moment)
            result["fonte_osservazione"]={"famiglia":observed["family"],"sha256":observed["sha256"]}
            selection="PRIMA_EVIDENZA_FUTURES_ARCHIVIATA_DOPO_ORIZZONTE"
        elif later is not None:
            bridge.verify_local_origin(later)
            result=bridge.prospective_review(proposal,origin,later,now=moment,economic_evidence=evidence)
            selection="PRIMA_FOTOGRAFIA_ARCHIVIATA_DOPO_ORIZZONTE"
        else:
            return {"stato":"NESSUNA_FOTOGRAFIA_DOPO_ORIZZONTE","versione_sha256":version,
                    "orizzonte_utc":comp["orizzonte_utc"],"esecuzione":"NON_ATTESTATA",
                    "limite":"Nessuna nuova acquisizione avviata."}
    elif later_snapshot is None and comp.get("modello")=="BOOK_USDC":
        required=set(comp["riferimenti_mercato"]) if proposal["schema"]==bridge.SCHEMA_ECONOMIC else None
        observed=(_first_economic_observation(horizon,moment,required_tokens=required)
                  if moment>=horizon else None)
        if observed is None:
            return {"stato":"NESSUNA_FOTOGRAFIA_DOPO_ORIZZONTE","versione_sha256":version,
                    "orizzonte_utc":comp["orizzonte_utc"],"esecuzione":"NON_ATTESTATA",
                    "limite":"Nessuna nuova acquisizione avviata."}
        result=bridge.review_economic_observation(proposal,comp,observed["quotazioni"],
            observed_utc=observed["osservato_utc"],observation_id=observed["observation_id"],now=moment)
        result["fonte_osservazione"]={"famiglia":observed["family"],"sha256":observed["sha256"]}
        selection="PRIMA_OSSERVAZIONE_MERCATO_ARCHIVIATA_DOPO_ORIZZONTE"
    else:
        if later_snapshot is None:
            later=_first_review_snapshot(horizon,moment) if moment>=horizon else None
            if later is None:
                return {"stato":"NESSUNA_FOTOGRAFIA_DOPO_ORIZZONTE","versione_sha256":version,
                        "orizzonte_utc":comp["orizzonte_utc"],"esecuzione":"NON_ATTESTATA",
                        "limite":"Nessuna nuova acquisizione avviata."}
            bridge.verify_local_origin(later)
            selection="PRIMA_FOTOGRAFIA_ARCHIVIATA_DOPO_ORIZZONTE"
        else:
            if proposal["snapshot_id"]==later_snapshot:raise bridge.BridgeError("Riesame richiede fotografia successiva")
            later=_find_origins({later_snapshot})[later_snapshot]
            selection="FOTOGRAFIA_ESPLICITA_NON_ENDPOINT_PREDEFINITO"
        result=bridge.prospective_review(proposal,origin,later,now=moment,economic_evidence=evidence)
    later_time=bridge.instant(result["osservato_utc"])
    if comp.get("modello")=="SPOT_FUTURES_V1":
        from scripts import kdd27_runtime as rt
        import kdd_saldi
        # Observed account economics over the same interval, never assigned
        # to any counterfactual or added to mark-only capital.
        try:
            actual=rt.read_futures_accounting(moment,since=bridge.instant(proposal["creato_utc"]),until=later_time)
            if actual["stato"]!="NON_ACQUISITO":
                contracts={sym for row in comp["scenari"].values() for sym in row["posizioni_futures"]}
                result["contabilita_futures_osservata"]={**actual,
                    "contratti_presenti_nella_proposta":{sym:values for sym,values in actual["totali"]["per_contratto"].items() if sym in contracts},
                    "attribuzione_proposta":"NON_ATTESTATA",
                    "raccordo_kdd03":kdd_saldi.futures_movement_context(actual)}
        except (ValueError,OSError,KeyError,TypeError,ArithmeticError,rt.sqlite3.Error,rt.zlib.error):
            result["contabilita_futures_osservata"]={"stato":"NON_VERIFICABILE","attribuzione_proposta":"NON_ATTESTATA"}
    result["selezione_fotografia"]=selection
    if "orizzonte_utc" in result:
        result["ritardo_orizzonte_secondi"]=(later_time-bridge.instant(result["orizzonte_utc"])).total_seconds()
    created=bridge.instant(proposal["creato_utc"])
    recorded=[]
    if version in approvals:
        recorded.append(("APPROVATA",bridge.instant(approvals[version]["approvato_utc"])))
    for e in events:
        if e["versione_sha256"]==version and e["stato"] in ("RIFIUTATA","RINVIATA"):
            recorded.append((e["stato"],bridge.instant(e["creato_utc"])))
    # An approval/rifiuto is human decision evidence, never actual execution.
    eligible=[(state,t) for state,t in recorded if created<=t<later_time]
    # Legacy events remain evidence of human statements only. The new
    # prospective proof is the actual original and provider metadata on Drive.
    result["preregistrazione"]="NON_ATTESTATA"
    # Historical full records remain evidence that an exact document existed
    # then; no old decision is required for new Drive-based reviews.
    frozen=((version in approvals and approvals[version]["proposta"]==proposal)
            or any(e.get("proposta")==proposal for e in events if e["versione_sha256"]==version))
    if frozen and len(eligible)==1 and len(recorded)==1:
        result["preregistrazione"]="DECISIONE_ARCHIVIATA_PRIMA_DELLA_FOTOGRAFIA"
        result["provenienza_preregistrazione"]="Documento integrale conservato nel record storico, non esecuzione."
    if ref is not None and current is not None and bridge.digest(current[0])==version:
        result["archivio_drive"]=ref
        result["preregistrazione"]="RIFERIMENTO_DRIVE_DA_VERIFICARE_IN_CHAT"
    result["decisione_precedente"]=(dict(stato=eligible[0][0],utc=eligible[0][1].isoformat())
                                    if len(eligible)==1 and len(recorded)==1 else None)
    return result


def review_html(version):
    result=review_archived_proposal(version)
    esc=lambda x:html.escape(str(x),quote=True)
    parts=["<!doctype html><html lang='it'><meta charset='utf-8'>"
           "<meta name='viewport' content='width=device-width, initial-scale=1'>"
           "<title>KDD · Riesame</title><body style='max-width:780px;margin:auto;padding:16px;"
           "background:#0b1120;color:#e5edf9;font:16px/1.5 system-ui;overflow-wrap:anywhere'>"
           "<p><a style='color:#7dd3fc' href='/gpt'>Torna a proposta e archivio</a></p>"
           "<h1>Riesame prospettico · solo prova</h1>",
           "<p>"+esc(result["stato"])+" · versione "+esc(version)+"</p>"]
    for k in ("orizzonte_utc","osservato_utc","selezione_fotografia","ritardo_orizzonte_secondi",
              "preregistrazione","asset_non_comparabili","motivo"):
        if k in result:parts.append("<p>"+esc(k.replace("_"," "))+": "+esc(result[k])+"</p>")
    source=result.get("fonte_osservazione")
    if source:parts.append("<p>Fonte osservazione: "+esc(source["famiglia"])+" · SHA256 "+esc(source["sha256"])+"</p>")
    decision=result.get("decisione_precedente")
    if decision:parts.append("<p>Decisione archiviata: "+esc(decision["stato"])+" · "+esc(decision["utc"])+"</p>")
    for name,row in result.get("scenari",{}).items():
        parts.append("<article><h2>"+esc(name.capitalize())+"</h2><p>Valore ipotetico EUR: "+
                     esc(row["valore_eur"] if row["valore_eur"] is not None else "non calcolabile")+
                     " · differenza dal mantenimento EUR: "+
                     esc(row["differenza_vs_mantenimento_eur"] if row["differenza_vs_mantenimento_eur"] is not None else "non calcolabile")+
                     "</p>"+("<p>Delta mark Futures USD: "+esc(row.get("pnl_mark_futures_usd"))+" · nessuna esecuzione attribuita</p>" if "pnl_mark_futures_usd" in row else "")+"</article>")
    actual=result.get("contabilita_futures_osservata")
    if actual:
        parts.append("<h2>Contabilità Futures osservata (non attribuita alla proposta)</h2><p>"+esc(actual["stato"])+"</p>")
        for currency,row in actual.get("totali",{}).get("per_valuta",{}).items():
            parts.append("<p>"+esc(currency)+" · delta saldo "+esc(row["delta_saldo"])+" · delta economico "+esc(row["delta_economico"])+" · componenti "+esc(row["componenti"])+"</p>")
        parts.append("<p>Esecuzioni osservate: "+esc(len(actual.get("esecuzioni",[])))+" · liquidazioni osservate: "+esc(actual.get("liquidazioni_osservate","NON_ATTESTATO"))+"</p>")
    parts.append("<p>"+esc(result.get("limite","Nessun confronto quantitativo attestato."))+
                 " Nessuna operazione o risultato effettivo attestato.</p></body></html>")
    return "".join(parts)


def confirm(sha):
    if current_archive_reference() is not None:
        raise bridge.BridgeError("La proposta è un documento: nessuna conferma richiesta")
    with _decision_writer():
        item = pending()
        if item is None:
            raise bridge.BridgeError("Nessuna proposta in attesa")
        events, approved = _verify_continuity()
        _reconcile_current(bridge.private_directory(bridge.INBOX), item, approved, events)
        proposal, bundle = item
        if not isinstance(sha, str) or bridge.digest(proposal) != sha:
            raise bridge.BridgeError("Versione diversa: rivedere la proposta")
        if any(row["versione_sha256"] == sha and row["stato"] in ("RIFIUTATA", "RINVIATA")
               for row in events):
            raise bridge.BridgeError("Versione gia rifiutata o rinviata: occorre nuova proposta")
        if sha in approved:
            # An idempotent replay must never invent a fresh timestamp.
            return {"stato": "GIA_PRESENTE", "versione_sha256": sha}
        record = bridge.make_approval_record(proposal)
        result = bridge.approved_import(
            proposal, bundle, sha, "APPROVO_VERSIONE", prepared_record=record,
            economic_evidence=proposal_evidence(proposal),
            before_commit=lambda exact: _write_witness("a", sha, exact))
        # No publication is declared successful without verifying the exact
        # durable record against BOTH enrollment and independent witness.
        _checked_approvals()
        return result

def _read_local_publication(path, limit):
    """Bounded shared-storage read: no private-mode requirement on Android."""
    info = path.lstat()
    if not stat.S_ISREG(info.st_mode) or not 2 <= info.st_size <= limit:
        raise bridge.BridgeError("File esportazione non regolare")
    fd = os.open(path, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK)
    with os.fdopen(fd, "rb") as stream:
        opened = os.fstat(stream.fileno())
        if ((info.st_dev, info.st_ino, info.st_size) !=
                (opened.st_dev, opened.st_ino, opened.st_size)
                or not stat.S_ISREG(opened.st_mode)):
            raise bridge.BridgeError("File esportazione sostituito")
        raw = stream.read(limit+1)
        after = path.lstat()
        if (len(raw) != info.st_size or
                (after.st_dev, after.st_ino, after.st_size, after.st_mtime_ns) !=
                (info.st_dev, info.st_ino, info.st_size, info.st_mtime_ns)):
            raise bridge.BridgeError("File esportazione mutato")
    return raw


def latest_export():
    try:
        if EXCHANGE_ROOT.is_symlink() or not EXCHANGE_ROOT.is_dir():
            return "Cartella di FolderSync non accessibile."
        # Include matching nonregular entries: a broken newest index must
        # fail closed instead of silently selecting an older one.
        names = {p.name for p in EXCHANGE_ROOT.iterdir()}
        key = index.latest_index_key(names)
        if key is not None:
            stamp, digest = key
            dossier, manifest = index.names(stamp, digest)
            manifest_raw = _read_local_publication(EXCHANGE_ROOT / manifest, index.MAX_INDEX_BYTES)
            metadata = bridge.strict_json(manifest_raw)
            index.check_index(metadata, stamp, digest)
            dossier = metadata["dossier"]
            dest=EXCHANGE_ROOT
            if dossier.startswith("D ") and bridge._path_present(dest/"Dossier"):
                dest=_mobile_root(dest,"Dossier",dossier)
            raw = _read_local_publication(dest / dossier, index.MAX_DOSSIER_BYTES)
            bundle = bridge.strict_json(raw)
            packet = bundle.get("packet")
            if (not isinstance(packet, dict) or bundle.get("schema") != bridge.SCHEMA_BUNDLE
                    or packet.get("schema") != bridge.wallet.SCHEMA
                    or bridge.digest(packet) != bundle.get("packet_sha256")
                    or bridge.canonical(bundle) + b"\n" != raw
                    or bridge.canonical(metadata) + b"\n" != manifest_raw
                    or index.publication(bundle, raw) != (dossier, manifest, metadata)):
                raise bridge.BridgeError("Indice e dossier discordanti")
            # This attests only the selected local pair, not receipt on Drive.
            return "Ultima coppia locale di esportazione: " + dossier + " · Ricezione Drive non verificata"
        sub=EXCHANGE_ROOT/"Dossier"
        if sub.is_dir() and not sub.is_symlink():
            names.update(p.name for p in sub.iterdir())
        if any(index.DOSSIER.fullmatch(name) for name in names):
            return "STOP FolderSync: esportazione corrente incompleta (indice assente)."
        if any(index.LEGACY.fullmatch(name) for name in names):
            return "Dossier storici senza indice presenti per FolderSync."
        return "Nessun dossier pronto per FolderSync."
    except OSError:
        return "STOP FolderSync: archivio condiviso non leggibile o coppia indicizzata incompleta."
    except (ValueError, TypeError, KeyError, OverflowError):
        return "STOP FolderSync: esportazione indicizzata corrente incompleta, alterata o ambigua."


DECISION_EVENTS = "decision_events"
# Historical RISULTATO_VERIFICATO is only a past author's assertion. It is
# readable but must never be offered as a new independently verified result.
DECISION_STATES = {"RIFIUTATA", "RINVIATA", "ESECUZIONE_DICHIARATA", "RIESAME",
                   "RISCONTRO_DICHIARATO", "RISULTATO_VERIFICATO"}
DECISION_INPUT_STATES = DECISION_STATES - {"RISULTATO_VERIFICATO"}


def event_label(state):
    if state == "RISULTATO_VERIFICATO":
        return "RISCONTRO STORICO DICHIARATO (verifica su dati non attestata)"
    if state == "RISCONTRO_DICHIARATO":
        return "RISCONTRO DICHIARATO DALL'AUTORE (non verificato su dati)"
    return state


def _event_time(row):
    return bridge.instant(row["creato_utc"])


def _event_second(row):
    return _event_time(row).replace(microsecond=0)


def uncertain_event_seconds(rows):
    """Legacy whole-second timestamps give no order within their second."""
    groups = {}
    for row in rows:
        groups.setdefault(_event_second(row), []).append(row)
    return {second for second, group in groups.items()
            if len(group) > 1 and (
                any("." not in x["creato_utc"][19:] for x in group)
                or len({_event_time(x) for x in group}) != len(group))}


def latest_events(rows):
    """Return latest definite event, or the unordered latest-second group."""
    if not rows:
        return [], False
    ordered = sorted(rows, key=_event_time)
    latest = ordered[-1]
    second = _event_second(latest)
    if second in uncertain_event_seconds(ordered):
        return [x for x in ordered if _event_second(x) == second], True
    last_time = _event_time(latest)
    ties = [x for x in ordered if _event_time(x) == last_time]
    return ties, len(ties) > 1



def _history_unchecked():
    """Strict low-level event reader for continuity checks; no recursion."""
    try:
        try:
            parent = bridge.private_directory(bridge.INBOX)
        except bridge.BridgeError:
            if _missing_private_inbox():
                return []
            raise
        before = bridge._check_dir(parent)
        folder = parent / DECISION_EVENTS
        try:
            os.lstat(folder)
        except FileNotFoundError:
            if bridge._check_dir(parent) != before:
                raise bridge.BridgeError("Inbox decisionale sostituita: STOP")
            return []
        bridge._check_dir(folder)
        rows = []
        basic = {"versione_sha256", "stato", "nota", "creato_utc"}
        for path in sorted(folder.iterdir()):
            if re.fullmatch(r"\.kdd-event-[A-Za-z0-9_-]+\.tmp", path.name):
                _private_file_identity(path)  # Inert but must be regular/private.
                continue
            if not re.fullmatch(r"[0-9a-f]{64}\.json", path.name):
                raise bridge.BridgeError("Archivio decisionale non regolare")
            record = bridge.strict_json(bridge.read_regular(path, expected_parent=folder))
            keys = set(record)
            if (bridge.digest(record) != path.stem
                    or keys not in (basic, basic | {"proposta"})
                    or record.get("stato") not in DECISION_STATES):
                raise bridge.BridgeError("Archivio decisionale alterato")
            if "proposta" in record:
                proposal = record["proposta"]
                if (record["stato"] not in ("RIFIUTATA", "RINVIATA")
                        or not isinstance(proposal, dict)
                        or bridge.digest(proposal) != record["versione_sha256"]):
                    raise bridge.BridgeError("Collegamento proposta/evento alterato")
            rows.append(record)
        return sorted(rows, key=_event_time)
    except (bridge.BridgeError, OSError) as exc:
        raise bridge.BridgeError("STOP ARCHIVIO DECISIONI: storia non verificabile") from exc


def decision_history():
    return _verify_continuity()[0]


def record_decision(raw):
    """Legacy historical statements; no decision gate for current documents."""
    if current_archive_reference() is not None:
        raise bridge.BridgeError("Circuito deliberativo superato")
    with _decision_writer():
        obj = bridge.strict_json(raw)
        if not isinstance(obj, dict) or set(obj) != {"sha256", "stato", "nota"}:
            raise bridge.BridgeError("Decisione non valida")
        sha, state, note = obj["sha256"], obj["stato"], obj["nota"]
        if not isinstance(sha, str) or not bridge.HEX.fullmatch(sha) or state not in DECISION_INPUT_STATES:
            raise bridge.BridgeError("Versione o stato non valido")
        if not isinstance(note, str) or not note.strip() or len(note) > 1500:
            raise bridge.BridgeError("Motivazione o evidenza obbligatoria (massimo 1500 caratteri)")
        events, approved = _verify_continuity()
        if state in ("RIFIUTATA", "RINVIATA"):
            current = pending()
            _reconcile_current(bridge.private_directory(bridge.INBOX), current, approved, events)
            if current is None or bridge.digest(current[0]) != sha or sha in approved:
                raise bridge.BridgeError("Rifiuto/rinvio ammesso solo per proposta in attesa")
            if any(row["versione_sha256"] == sha and row["stato"] in ("RIFIUTATA", "RINVIATA")
                   for row in events):
                raise bridge.BridgeError("Proposta già rifiutata o rinviata")
        elif sha not in approved:
            raise bridge.BridgeError("Dichiarazioni successive richiedono versione approvata")
        if state == "RISCONTRO_DICHIARATO" and not any(
                row["versione_sha256"] == sha and row["stato"] == "RIESAME"
                for row in events):
            raise bridge.BridgeError("Riscontro dichiarato senza riesame precedente")
        entry = {"versione_sha256": sha, "stato": state, "nota": note.strip(),
                 "creato_utc": bridge.checked_now(None).isoformat(timespec="microseconds")}
        if state in ("RIFIUTATA", "RINVIATA"):
            # Preserve the actual version/asset/snapshot context when B replaces A;
            # older four-field events remain readable without invented associations.
            entry["proposta"] = current[0]
        folder = bridge.ensure_dir(bridge.private_directory(bridge.INBOX, create=True) / DECISION_EVENTS)
        filename = bridge.digest(entry) + ".json"
        # A witness exists and is fsynced BEFORE the first event write.
        _write_witness("e", bridge.digest(entry), entry)
        target = folder / filename
        if bridge._path_present(target):
            raise bridge.BridgeError("Evento gia registrato")
        stage = None
        try:
            with tempfile.NamedTemporaryFile(prefix=".kdd-event-", suffix=".tmp",
                                             dir=folder, delete=False) as f:
                stage = Path(f.name)
                f.write(bridge.canonical(entry) + b"\n")
                f.flush()
                os.fsync(f.fileno())
            os.chmod(stage, 0o600)
            if bridge._path_present(target):
                raise bridge.BridgeError("Collisione evento durante commit: STOP")
            # Same-dir rename under the shared interprocess decision lock.
            try:
                os.rename(stage, target)
            except OSError as exc:
                raise bridge.PublicationUncertain(
                    "PUBBLICAZIONE_INCERTA: evento da riconciliare") from exc
            stage = None
            try:
                bridge._sync_dir(folder)
            except (OSError, bridge.BridgeError) as exc:
                raise bridge.PublicationUncertain(
                    "PUBBLICAZIONE_INCERTA: evento da riconciliare") from exc
            return "INSERITO"
        finally:
            if stage is not None:
                stage.unlink(missing_ok=True)

@consultation
def render_page(token, *, include_history=True, selected=None):
    esc = lambda s: html.escape(str(s), quote=True)
    sync_error = private_sync_error = validation_error = None
    try:
        receive_synced()
    except FolderSyncError as exc:
        sync_error = str(exc)
    except PrivatePersistenceError as exc:
        private_sync_error = str(exc)
    except ProposalValidationError as exc:
        validation_error = str(exc)
    except bridge.BridgeError:
        validation_error = "STOP VALIDAZIONE: ricezione KDD non verificabile"
    document_history = None
    evidence_origin = evidence_tokens = ""
    ref = None
    try:
        item,ref=current_document()
        error=None
    except (bridge.BridgeError,OSError) as exc:
        item,error=None,str(exc)
    # The dated Drive return needs no local archive reconstruction to be
    # consulted. Keep the existing detailed history on explicit navigation.
    history_deferred=ref is not None and not include_history
    if not history_deferred:
        try:document_history=proposal_history()
        except (bridge.BridgeError,OSError):pass
    if error:
        preview = "<p class='warn'>STOP: " + esc(error) + "</p>"
    elif item is None:
        if private_sync_error:
            preview = "<p class='warn'>STOP PERSISTENZA PRIVATA: ricezione non verificabile.</p>"
        elif validation_error:
            preview = "<p class='warn'>STOP VALIDAZIONE: documento non attribuibile.</p>"
        elif sync_error:
            preview = "<p class='warn'>STOP FolderSync: ingresso non verificabile.</p>"
        else:
            preview = "<p>Nessuna proposta ricevuta dalla chat o da Drive.</p>"
    else:
        proposal, bundle = item
        evidence=proposal_evidence(proposal)
        views=consultation_views(proposal,bundle)
        state=views["context"] if views is not None else bridge.read_context(bundle,economic_evidence=evidence)
        sha = bridge.digest(proposal)
        economic_current=True
        if evidence is not None:
            try:bridge.require_current_evidence(proposal,bundle,evidence)
            except bridge.BridgeError:economic_current=False
        rows = "".join(
            "<article><b>" + esc(r["token"]) + " · " + esc(r["azione"]) + "</b><p>" +
            esc(r["tesi"]) + "</p><details><summary>Rischi, alternative, costi, evidenze e riesame</summary>" +
            "".join("<p><b>" + label + ":</b> " + esc(r[key]) + "</p>"
                    for key, label in (("rischi", "Rischi"), ("alternativa", "Alternativa"),
                                       ("invalidazione", "Invalidazione"), ("costi", "Costi"),
                                       ("evidenze", "Evidenze"), ("riesame", "Riesame"))) +
            "</details></article>" for r in proposal["posizioni"])
        review_link=("<p><a href='/gpt/riesame?versione="+sha+
                     "'>Riesame prospettico su fotografia archiviata</a></p>"
                     if proposal["schema"] in bridge.PROSPECTIVE_SCHEMAS else "")
        chart_links=evidence_chart_links(bundle)
        if chart_links:review_link+="<p>Grafici delle evidenze originali: "+" · ".join(dict.fromkeys(chart_links))+"</p>"
        economic_notice=""
        if evidence is not None:
            v=({"saldo_utc":evidence["saldo"]["osservato_utc"],
                "ticker_utc":evidence["pubblico"]["ticker_utc"]}
                if views is not None else state["evidenze_mirate_alla_lettura"])
            evidence_origin=proposal["snapshot_id"]
            evidence_tokens=" ".join(evidence["pubblico"]["richiesti"])
            economic_notice=("<p>Evidenze economiche · saldo "+esc(v["saldo_utc"])+" · ticker "+
                             esc(v["ticker_utc"])+" · "+esc("ATTUALI" if economic_current else "DA AGGIORNARE")+
                             ". Dossier conoscitivo conservato con data propria.</p>")
            if not economic_current:
                economic_notice+=("<p class='warn' role='status'>Proposta ricevuta e conservata; "
                    "il confronto sottostante è quello originale, non una quantificazione attuale. "
                    "<a href='#kdd-evidence-refresh'>Acquisisci evidenze mirate</a> "
                    "se vuoi riconsiderare le condizioni attuali in chat.</p>")
        preview = ("<p>SOLO PROVA DI FUNZIONALITÀ · nessun GO finanziario.</p><p><b>DOCUMENTO CORRENTE</b> · " +
                   esc(proposal["proposta_id"]) + " · creata " + esc(proposal["creato_utc"]) + " · SHA256 " + esc(sha) +
                   "</p><p>Fotografia " + esc(proposal["snapshot_utc"]) +
                   " · mercato " + esc(state["mercato"]["stato"]) +
                   " · saldo " + esc(state["saldo"]["stato"]) + "</p>" + economic_notice +
                   "<p>Scenario: " + esc(proposal["scenario"]) +
                   "</p><p>Alternativa: " + esc(proposal["scenario_alternativo"]) +
                   "</p><p>Rischi comuni: " + esc(proposal["rischi_comuni"]) +
                   "</p><p>Liquidità: " + esc(proposal["liquidita"]) +
                   "</p><p>Riesame: " + esc(proposal["revisione"]) + "</p>" + consultation_comparison_html(proposal,bundle,economic_evidence=evidence) + review_link + rows +
                   "<p>La proposta è un contributo alla discussione, non un ordine o una decisione da registrare.</p>")
    if sync_error:
        preview = ("<p class='warn'>STOP FolderSync legacy: "
                   + esc(sync_error) + "</p>" + preview)
    if private_sync_error:
        preview = ("<p class='warn'>STOP PERSISTENZA PRIVATA: "
                   + esc(private_sync_error) + "</p>" + preview)
    if validation_error:
        preview = ("<p class='warn'>STOP VALIDAZIONE: "
                   + esc(validation_error) + "</p>" + preview)
    try:
        events,approvals=_verify_continuity()
        ambiguous_seconds=uncertain_event_seconds(events)
        def event_line(e):
            source=e.get("proposta") or approvals.get(e["versione_sha256"],{}).get("proposta")
            detail=(" · fotografia "+esc(source["snapshot_utc"])+" · asset compresi nella proposta: "+
                esc(", ".join(r["token"] for r in source["posizioni"])) if isinstance(source,dict)
                else " · dettaglio asset non ricostruibile dal record storico")
            order_note=" · ordine nel secondo non documentato" if _event_second(e) in ambiguous_seconds else ""
            return "<p>"+esc(e["creato_utc"])+" · "+esc(event_label(e["stato"]))+" · "+esc(e["versione_sha256"])+detail+order_note+" · "+esc(e["nota"])+"</p>"
        history="".join(event_line(e) for e in events)
        history+="".join("<p>Approvazione storica · "+esc(sha)+" · "+esc(entry["approvato_utc"])+"</p>"
                         for sha,entry in approvals.items())
    except (bridge.BridgeError,OSError,KeyError,TypeError):
        events,approvals=[],{}
        history="<p>STOP DECISIONI STORICHE: eventi locali preesistenti non verificabili; documento corrente indipendente.</p>"
    historical_documents=[]
    legacy=dict(document_history or {})
    legacy.update({sha:entry["proposta"] for sha,entry in approvals.items()})
    legacy.update({e["versione_sha256"]:e["proposta"] for e in events if "proposta" in e})
    current_sha=bridge.digest(item[0]) if item is not None else None
    for version,original in reversed(list(legacy.items())):
        if version==current_sha:continue
        historical_documents.append("<details><summary>Originale preesistente · "+
            esc(original["creato_utc"])+" · "+esc(original["proposta_id"])+"</summary><p>SHA256: "+esc(version)+"</p>"+
            ("<p><a href='/gpt/riesame?versione="+version+"'>Riesame prospettico</a></p>"
             if original["schema"] in bridge.PROSPECTIVE_SCHEMAS else "")+
            "<pre style='white-space:pre-wrap;overflow-wrap:anywhere'>"+
            esc(json.dumps(original,ensure_ascii=False,indent=2))+"</pre></details>")
    archive=drive_archive_html(ref)+("<details><summary>Originali ed eventi locali preesistenti (sola consultazione)</summary>"+
        ("<p><a href='/gpt?storico=1'>Consulta originali storici locali (ricomposizione su richiesta)</a></p>"
         if history_deferred else "")+
        ("".join(historical_documents) or ("" if history_deferred else "<p>Nessun originale storico locale.</p>"))+
        "<p>Dichiarazioni storiche, non prova di operazioni.</p>"+history+"</details>")
    if document_history is None and not history_deferred:archive+="<p>Archivio locale preesistente non verificabile.</p>"
    chosen="Seleziona un dossier"
    if selected:
        original=_find_origins({selected},current_lookup=True)[selected]
        evidence_origin=selected
        evidence_tokens=""
        chosen="D "+index.label(original["preparato_utc"],bridge.digest(original))
    elif evidence_origin:
        chosen="Fotografia della proposta corrente"
    script = """<script>
const KDD_TOKEN=__TOKEN__;
async function kddSend(path,body,kind){
 const status=document.getElementById('feedback');status.textContent='Operazione in corso...';
 try {
  const r=await fetch(path,{method:'POST',headers:{'X-KDD-Token':KDD_TOKEN,
   'Content-Type':kind},body:body});
  status.textContent=await r.text();
  if(r.ok && path!=="/gpt/prepara-chat" && path!=="/gpt/evidenze") setTimeout(()=>location.reload(),1200);
 } catch(e) { status.textContent='KDD locale non raggiungibile.'; }
}
function kddEvidence(){
 const origin=document.getElementById("kdd-evidence-origin").value.trim();
 const tokens=document.getElementById("kdd-evidence-tokens").value.trim().toUpperCase().split(/[ ,]+/).filter(Boolean);
 if(!origin||!tokens.length)return;
 const contracts=document.getElementById("kdd-evidence-contracts").value.trim().toUpperCase().split(/[ ,]+/).filter(Boolean);
 const mode=document.getElementById("kdd-wallet-mode").value;
 const body={snapshot_origine:origin,tokens:tokens};
 const feePrivate=document.getElementById("kdd-spot-fees-private").checked;
 const feeExport=document.getElementById("kdd-spot-fees-export").checked;
 if(feePrivate||feeExport){body.spot_fees_private=feePrivate;body.spot_fees_export=feeExport;}
 if(contracts.length){
  body.futures_contracts=contracts;body.wallet_mode=mode||null;
  body.futures_private=document.getElementById("kdd-futures-private").checked;
  body.futures_export=document.getElementById("kdd-futures-export").checked;
 }
 kddSend("/gpt/evidenze",JSON.stringify(body),"application/json");
}
async function kddFile(){
 const f=document.getElementById('gpt-json').files[0];
 if(!f){document.getElementById('feedback').textContent='Scegli il JSON da Drive.';return;}
 if(f.size>8000000){document.getElementById('feedback').textContent='File troppo grande.';return;}
 await kddSend('/gpt/ricevi',await f.arrayBuffer(),'application/json');
}
</script>""".replace("__TOKEN__", json.dumps(token))
    return ("""<!doctype html><html lang="it"><head><meta charset="utf-8">
<meta name="viewport" content="width=device-width, initial-scale=1">
<title>KDD · GPT e archivio</title><style>
body{max-width:900px;margin:auto;padding:18px;background:#0b1120;color:#e5edf9;
font:16px/1.5 system-ui}article,section{background:#15223a;padding:15px;margin:12px 0;
border-radius:10px}button,input{font:inherit;padding:10px;margin:6px}button{cursor:pointer}
.warn{color:#fbbf24}a{color:#7dd3fc}details{margin:10px 0}
</style></head><body><p><a href="/">Torna al KDD</a></p>
<h1>Proposte GPT · Drive e FolderSync</h1>
<section id="kdd-current-document"><h2>Proposta corrente</h2>""" + preview +
        """</section><section><h2>Archivio delle proposte</h2>""" + archive +
        """</section>
<section><h2>Prepara la fotografia KDD per Drive</h2><p>Il KDD conserva
l'origine privata verificabile ed esporta una copia nella cartella FolderSync.
Il trasporto previsto è KDD ↔ FolderSync ↔ Google Drive ↔ ChatGPT;
la disponibilità della sincronizzazione non è attestata da questo pulsante.</p><p>""" +
        esc(latest_export()) +
        """</p><p><a href="/gpt/grafici">Grafici delle evidenze originali del dossier (anche prima della proposta GPT)</a></p><button onclick='kddSend("/gpt/prepara","","text/plain")'>
Prepara per Drive / FolderSync</button>
<details><summary>Diagnostica locale (non trasporto operativo)</summary><p>
La preparazione privata senza Drive è destinata a sviluppo e controprove.
Desktop Commander non è un requisito di esercizio del KDD.</p>
<button onclick='kddSend("/gpt/prepara-chat","","text/plain")'>
Prepara fotografia privata di prova</button></details></section>
<section id="kdd-evidence-refresh"><h2>Evidenze economiche per una discussione in corso</h2>
<p><a href="/gpt/grafici">Scegli il dossier originale per data e ora italiana</a>. Indica gli asset da confrontare,
inclusi quelli da usare per finanziamento. Il saldo e le quotazioni del patrimonio
sono acquisiti separatamente; nessun importo obbligatorio e nessun nuovo dossier.</p>
<strong>""" + esc(chosen) + """</strong><input type="hidden" id="kdd-evidence-origin" value='""" + esc(evidence_origin) + """'>
<input id="kdd-evidence-tokens" maxlength="840" placeholder="Asset, separati da spazi" value='""" + esc(evidence_tokens) + """'>
<details><summary>Commissioni personali Spot (autorizzazione distinta)</summary>
<label><input type="checkbox" id="kdd-spot-fees-private">Autorizzo TradeVolume in sola lettura per questa richiesta</label>
<label><input type="checkbox" id="kdd-spot-fees-export">Autorizzo separatamente il trasferimento delle tariffe personali per questa richiesta</label>
<p>Senza consenso al trasferimento, l'evidenza contenente le tariffe resta locale. Nessuna raccolta periodica.</p></details>
<details><summary>Confronto anche Futures (autorizzazione distinta)</summary>
<input id="kdd-evidence-contracts" maxlength="1800" placeholder="Simboli esatti PF_ o FF_">
<label>Tipo di wallet verificato personalmente su Kraken
<select id="kdd-wallet-mode"><option value="">Non attestato</option><option value="SEPARATO">Separato</option><option value="UNIFIED">Unified</option></select></label>
<p>Osservazione pubblica anche senza conto. I due consensi seguenti valgono soltanto per questa richiesta, indipendentemente dal trial.</p>
<label><input type="checkbox" id="kdd-futures-private">Autorizzo la lettura privata Futures per questa richiesta</label>
<label><input type="checkbox" id="kdd-futures-export">Autorizzo separatamente il trasferimento delle evidenze private Futures per questa richiesta</label>
<p>Se il trasferimento non è autorizzato, le evidenze private restano locali. Nessun job periodico o ordine.</p></details>
<button onclick="kddEvidence()">Acquisisci evidenze mirate</button>
<p><a href="/dossier/stato">Stato richieste</a></p></section>
<section><h2>Ricezione automatica da Drive</h2><p>GPT conserva prima l'originale datato in un archivio Drive separato,
poi aggiorna proposta_portafoglio.json nel canale di ritorno. FolderSync trasferisce soltanto la copia corrente;
le versioni precedenti si aprono da Drive e si allegano personalmente alla chat. Le evidenze scadute restano storicamente leggibili.</p>
<details><summary>Recupero manuale straordinario del file di ritorno</summary>
<input id="gpt-json" type="file" accept=".json,application/json">
<button onclick="kddFile()">Importa da file locale</button></details>
<p id="feedback" role="status"></p></section>""" + script + "</body></html>")



def handle(action, raw):
    if action == "prepara":
        if raw:
            raise bridge.BridgeError("Preparazione: dati inattesi")
        return "Dossier pronto per FolderSync: " + prepare_export()
    if action == "prepara-chat":
        if raw:
            raise bridge.BridgeError("Preparazione chat: dati inattesi")
        path, origin_sha, snapshot_sha = prepare_chat()
        return ("Fotografia KDD privata per chat; nessun invio automatico. "
                "Percorso: " + str(path) + " | origine: " + origin_sha
                + " | snapshot: " + snapshot_sha)
    if action == "evidenze":
        from scripts import kdd27_runtime as runtime
        if len(raw)>4096:raise bridge.BridgeError("Richiesta troppo lunga")
        obj=bridge.strict_json(raw)
        fee_fields={"spot_fees_private","spot_fees_export"}
        if (not isinstance(obj,dict) or (set(obj)&fee_fields) not in (set(),fee_fields)
                or set(obj)-fee_fields not in ({"snapshot_origine","tokens"},{"snapshot_origine","tokens","futures_contracts","wallet_mode","futures_private","futures_export"})):
            raise bridge.BridgeError("Richiesta economica non valida")
        origin=obj["snapshot_origine"]
        if not isinstance(origin,str) or not bridge.HEX.fullmatch(origin):
            raise bridge.BridgeError("Identità origine non valida")
        _find_origins({origin})
        store=runtime.Store()
        options={}
        if "futures_contracts" in obj:
            options={k:obj[k] for k in ("futures_contracts","wallet_mode","futures_private","futures_export")}
        if fee_fields<=set(obj):options.update({k:obj[k] for k in fee_fields})
        req=store.enqueue_economic(origin,obj["tokens"],**options)
        return "Richiesta economica accodata: "+req["request_id"]
    if action == "ricevi":
        return "Documento corrente ricevuto o già noto: " + receive(raw)
    raise bridge.BridgeError("Azione non autorizzata")


def receive_chat(file_sha256, proposal_sha256, publication_consent):
    """Direct ChatGPT/Termux handoff through the EXISTING KDD receiver.

    The chat transports exact bytes to the app-private incoming directory
    through an explicitly authorised remote session, never through FolderSync.
    A file/JSON digest pair is a consistency check, NOT chat authentication.
    This imports a NON-APPROVED proposal; it does not call confirm().
    """
    if (not isinstance(file_sha256, str) or not bridge.HEX.fullmatch(file_sha256)
            or not isinstance(proposal_sha256, str)
            or not bridge.HEX.fullmatch(proposal_sha256)):
        raise bridge.BridgeError("Chat: impronte SHA256 non valide")
    if publication_consent != "PUBBLICA_VERSIONE_" + proposal_sha256:
        raise bridge.BridgeError("Chat: consenso esplicito alla pubblicazione assente")
    folder = bridge.private_directory(bridge.INBOX)
    source = folder / (".chat-" + file_sha256 + ".json")
    raw = bridge.read_regular(source, expected_parent=folder)
    if hashlib.sha256(raw).hexdigest() != file_sha256:
        raise bridge.BridgeError("Chat: digest dei byte non corrispondente")
    proposal,_ = bridge.read_proposal_return(raw)
    if bridge.digest(proposal) != proposal_sha256:
        raise bridge.BridgeError("Chat: versione JSON non corrispondente")
    # Single existing validator, replay/succession guard and private writer.
    return receive(raw)


def main(argv=None):
    parser = argparse.ArgumentParser(
        description="Ingresso diretto chat -> KDD, senza FolderSync né approvazione")
    sub = parser.add_subparsers(dest="action", required=True)
    sub.add_parser("prepara-chat")
    fresh = sub.add_parser("inizializza-storico")
    fresh.add_argument("--consenso", required=True)
    migrate = sub.add_parser("riconcilia-storico")
    migrate.add_argument("--consenso", required=True)
    migrate.add_argument("--expected-sha256", required=True)
    incoming = sub.add_parser("ricevi-chat")
    incoming.add_argument("--file-sha256", required=True)
    incoming.add_argument("--proposta-sha256", required=True)
    incoming.add_argument("--consenso-pubblicazione", required=True)
    review=sub.add_parser("riesame-prospettico",help="confronto in sola lettura su due fotografie archiviate")
    review.add_argument("--versione",required=True)
    review.add_argument("--snapshot-successivo",help="osservazione esplicita, altrimenti prima fotografia dopo orizzonte")
    args = parser.parse_args(argv)
    try:
        if args.action=="riesame-prospettico":
            print(json.dumps(review_archived_proposal(args.versione,args.snapshot_successivo),ensure_ascii=False,indent=2))
            return 0
        if args.action in ("inizializza-storico", "riconcilia-storico"):
            mode = "NEW" if args.action == "inizializza-storico" else "RECONCILE"
            result = initialize_decision_continuity(
                mode=mode, acknowledgement=args.consenso,
                expected_sha256=getattr(args, "expected_sha256", None))
            print("CONTINUITA DECISIONI ISCRITTA |", result["modo"],
                  "| eventi:", result["eventi"],
                  "| approvazioni:", result["approvazioni"])
            return 0
        if args.action == "prepara-chat":
            path, origin_sha, snapshot_sha = prepare_chat()
            print("KDD -> CHAT: FOTOGRAFIA PRIVATA PRONTA | file:", path)
            print("ORIGINE_SHA256:", origin_sha, "| SNAPSHOT_SHA256:", snapshot_sha)
            print("TRASPORTO_CHAT: NON ATTESTATO | nessun invio automatico")
            return 0
        sha = receive_chat(args.file_sha256, args.proposta_sha256,
                           args.consenso_pubblicazione)
        print("CHAT -> KDD: DOCUMENTO RICEVUTO | versione:", sha)
        return 0
    except (bridge.BridgeError, OSError) as exc:
        # Never echo proposal, timestamps, prices, balances or filesystem paths.
        print("STOP CHAT -> KDD:", str(exc) if isinstance(exc, bridge.BridgeError)
              else type(exc).__name__)
        return 2


if __name__ == "__main__":
    raise SystemExit(main())
