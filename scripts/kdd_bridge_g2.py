#!/usr/bin/env python3
"""KDD G2: private-only bridge and explicit human-authorised portfolio return.

No Android/shared-storage writer, Drive, FolderSync, Kraken call, trade, or GPT API.
Digest comparisons prove local byte consistency, NOT remote origin authentication.
"""
from __future__ import annotations
import argparse
import contextlib
import copy
import fcntl
import tempfile
import datetime as dt
from decimal import Decimal, InvalidOperation
import hashlib
import html
import json
import os
from pathlib import Path
import re
import stat
import sys
import secrets

from scripts import kdd_wallet_packet_g0 as wallet
import piano_gpt

UTC = dt.timezone.utc
SCHEMA_BUNDLE = "kdd_private_handoff_v001"
SCHEMA_PROPOSAL = "kdd_portfolio_proposal_v001"
SCHEMA_PROSPECTIVE = "kdd_portfolio_proposal_v002"
SCHEMA_ECONOMIC = "kdd_portfolio_proposal_v003"
SCHEMA_FUTURES = "kdd_portfolio_proposal_v004"
EVIDENCE_SCHEMAS = (SCHEMA_ECONOMIC, SCHEMA_FUTURES)
PROSPECTIVE_SCHEMAS = (SCHEMA_PROSPECTIVE, *EVIDENCE_SCHEMAS)
PRIVATE_ROOT = Path.home() / ".local" / "state" / "kraken-decision-desk" / "bridge"
OUTBOX = "outgoing"
INBOX = "incoming"
ARCHIVE = "approvals"
MAX_BYTES = 8_000_000
HEX = re.compile(r"[0-9a-f]{64}\Z")
CODE = re.compile(r"[A-Za-z0-9][A-Za-z0-9._-]{0,39}\Z")
ALLOWED = frozenset(("MANTENERE", "INCREMENTARE", "ALLEGGERIRE", "USCIRE", "RUOTARE", "RINVIARE"))
FRAMES = {"15m": 900, "1H": 3600, "4H": 14400, "1D": 86400}
# In-memory origin is producer evidence within one process; CLI uses the private outbox.
_LOCAL_ORIGINS = set()
STAGING = re.compile(r"\.kdd-stage-[A-Za-z0-9_-]+\.tmp\Z")
PENDING = re.compile(r"\.pending-[0-9a-f]{64}\.json\Z")
PENDING_SCHEMA_R4 = "kdd_file_commit_v002"
PENDING_SCHEMA_R5 = "kdd_file_commit_v003"
PENDING_SCHEMA_ANDROID = "kdd_android_rename_commit_v001"
ATTEMPT = re.compile(r"[0-9a-f]{32}\Z")
RESOLVED = re.compile(r"\.(?:resolved|cancelled)-[0-9a-f]{64}(?:-[0-9a-f]{32})?\.json\Z")
SOURCE_FILES = tuple(wallet.SRC_MAX)
CANONICAL_KDD_SOURCE = wallet.DEFAULT_SOURCE
PROPOSAL_FIELDS = frozenset(("schema", "proposta_id", "snapshot_id", "snapshot_utc", "creato_utc", "posizioni", "scenario", "scenario_alternativo", "rischi_comuni", "liquidita", "revisione", "fonti_esterne", "sostituisce_sha256"))
POSITION_FIELDS = frozenset(("indice", "token", "azione", "tesi", "rischi", "alternativa", "invalidazione", "riesame", "costi", "evidenze"))
SOURCE_REF_FIELDS = frozenset(("nome", "url"))
APPROVAL_FIELDS = frozenset(("versione_sha256", "consenso", "approvato_utc",
                             "snapshot_id", "proposta", "nessun_ordine", "esecuzione"))
# Only Exchange installs this independent durability verifier at import.
# Without it, read-only approval HTML is deliberately STOP, not self-attesting.
_approval_view_reader = None


class BridgeError(ValueError):
    """Fixed, nonsensitive rejection reasons."""


class PublicationUncertain(OSError):
    """Final file may exist, but its directory entry is not yet durable."""
    state = "PUBBLICAZIONE_INCERTA"


def canonical(value):
    try:
        return json.dumps(value, ensure_ascii=False, sort_keys=True,
                          separators=(",", ":"), allow_nan=False).encode("utf-8")
    except (TypeError, ValueError, OverflowError) as exc:
        raise BridgeError("JSON non canonico") from exc


def digest(value):
    return hashlib.sha256(canonical(value)).hexdigest()


def instant(value):
    try:
        return wallet.when(value, "ponte")
    except (wallet.PacketError, TypeError, AttributeError) as exc:
        raise BridgeError("Timestamp non verificabile") from exc


def checked_now(now):
    now = now or dt.datetime.now(UTC)
    if not isinstance(now, dt.datetime) or not now.tzinfo or now.utcoffset() is None:
        raise BridgeError("Orologio senza fuso")
    return now.astimezone(UTC)


def numeric(value):
    if value is None:
        return None
    if type(value) not in (float, int, str):
        raise BridgeError("Valore numerico non valido")
    try:
        result = Decimal(str(value))
        if not result.is_finite():
            raise ValueError("nonfinite")
        return result
    except (InvalidOperation, ValueError):
        raise BridgeError("Valore numerico non valido") from None


def strict_json(raw):
    if not 2 <= len(raw) <= MAX_BYTES:
        raise BridgeError("Dimensione documento non valida")
    def unique(pairs):
        obj = {}
        for key, val in pairs:
            if key in obj:
                raise BridgeError("Chiave JSON duplicata")
            obj[key] = val
        return obj
    try:
        parsed = json.loads(raw.decode("utf-8"), object_pairs_hook=unique,
                            parse_constant=lambda _: (_ for _ in ()).throw(BridgeError("Numero JSON non standard")))
    except (UnicodeError, ValueError) as exc:
        raise BridgeError("Documento JSON non leggibile") from exc
    if not isinstance(parsed, dict):
        raise BridgeError("Documento non oggetto")
    return parsed


def _check_dir(path, *, owner_only=True):
    """Check the opened directory descriptor, not merely a preceding stat."""
    try:
        fd = os.open(path, os.O_RDONLY | getattr(os, "O_DIRECTORY", 0) | getattr(os, "O_NOFOLLOW", 0))
        try:
            st = os.fstat(fd)
            if (not stat.S_ISDIR(st.st_mode) or st.st_uid != os.getuid()
                    or (st.st_mode & (0o077 if owner_only else 0o022))):
                raise BridgeError("Directory privata non sicura")
            current = os.stat(path, follow_symlinks=False)
            if (st.st_ino, st.st_dev) != (current.st_ino, current.st_dev):
                raise BridgeError("Directory sostituita durante apertura")
            return st.st_dev, st.st_ino
        finally:
            os.close(fd)
    except OSError as exc:
        raise BridgeError("Directory non verificabile") from exc


def ensure_dir(path):
    """No symlink, even after an EEXIST due to concurrent creation."""
    path = Path(path)
    try:
        path.mkdir(mode=0o700, parents=False, exist_ok=True)
    except OSError as exc:
        raise BridgeError("Creazione directory fallita") from exc
    _check_dir(path)
    return path


def private_directory(name, *, create=False):
    """Only named children under the existing owner-only Termux app state."""
    if name not in (OUTBOX, INBOX, ARCHIVE):
        raise BridgeError("Nome directory non autorizzato")
    root = PRIVATE_ROOT
    parent = root.parent
    if create:
        for path in (Path.home() / ".local", Path.home() / ".local" / "state", parent, root):
            try:
                path.mkdir(mode=0o700, exist_ok=True)
            except OSError as exc:
                raise BridgeError("Creazione percorso privato fallita") from exc
            _check_dir(path, owner_only=(path in (parent, root)))
        return ensure_dir(root / name)
    _check_dir(parent)
    _check_dir(root)
    child = root / name
    _check_dir(child)
    return child


def read_regular(path, *, expected_parent=None, expected_nlink=1):
    """Fail closed on the actual opened inode (owner, mode, link count, type)."""
    path = Path(path)
    if expected_parent is not None and path.parent != expected_parent:
        raise BridgeError("Percorso fuori dal perimetro privato")
    try:
        fd = os.open(path, os.O_RDONLY | getattr(os, "O_NOFOLLOW", 0) |
                     getattr(os, "O_NONBLOCK", 0))
        with os.fdopen(fd, "rb") as stream:
            st = os.fstat(stream.fileno())
            if (not stat.S_ISREG(st.st_mode) or st.st_uid != os.getuid()
                    or st.st_mode & 0o077 or st.st_nlink != expected_nlink
                    or not 2 <= st.st_size <= MAX_BYTES):
                raise BridgeError("Input non privato o non regolare")
            current = os.stat(path, follow_symlinks=False)
            if (current.st_ino, current.st_dev) != (st.st_ino, st.st_dev):
                raise BridgeError("Input sostituito durante apertura")
            raw = stream.read(MAX_BYTES+1)
            if len(raw) > MAX_BYTES or len(raw) != st.st_size:
                raise BridgeError("Input troncato o mutato")
            return raw
    except OSError as exc:
        raise BridgeError("Input non leggibile") from exc


def _sync_dir(directory):
    fd = os.open(directory, os.O_RDONLY | getattr(os, "O_DIRECTORY", 0) |
                 getattr(os, "O_NOFOLLOW", 0))
    try:
        info = os.fstat(fd)
        if not stat.S_ISDIR(info.st_mode) or info.st_uid != os.getuid() or info.st_mode & 0o077:
            raise BridgeError("Directory di commit insicura")
        os.fsync(fd)
    finally:
        os.close(fd)


def _path_present(path):
    """lstat (no follow): a dangling symlink is present, NEVER 'no pending'."""
    try:
        os.lstat(path)
    except FileNotFoundError:
        return False
    except OSError as exc:
        raise BridgeError("Percorso transazione non verificabile") from exc
    return True


def _pending_file(directory, filename):
    """R4 uses the identical durable journal for approvals and private snapshots."""
    if directory.name not in (ARCHIVE, OUTBOX) or not HEX.fullmatch(filename[:-5]):
        return None
    return directory / (".pending-" + filename)


def _validate_transaction_document(directory, filename, raw):
    doc = strict_json(raw)
    if directory.name == ARCHIVE:
        validate_approval_record(doc, expected_sha=filename[:-5])
    elif directory.name == OUTBOX:
        if (not isinstance(doc, dict) or digest(doc) != filename[:-5]
                or doc.get("schema") != SCHEMA_BUNDLE):
            raise BridgeError("Fotografia outbox non verificabile")
        read_context(doc, now=instant(doc.get("preparato_utc")))
    return doc


def _verified_transaction_file(path, directory, marker, *, expected_raw=None):
    """Validate the *opened* regular file and its name against a durable journal."""
    raw = read_regular(path, expected_parent=directory)
    st = os.stat(path, follow_symlinks=False)
    if (st.st_dev != marker["device"] or st.st_ino != marker["inode"]
            or st.st_uid != marker["owner"]
            or stat.S_IMODE(st.st_mode) != marker["mode"]
            or hashlib.sha256(raw).hexdigest() != marker["sha256_bytes"]
            or expected_raw is not None and raw != expected_raw):
        raise BridgeError("Documento di transazione non corrispondente: STOP")
    return raw


def _finalize_pending(directory, filename, expected_raw=None, *, explicit=False, validator=None):
    """Android: explicit recovery of ONE verified journal. Legacy pending => STOP.

    No hardlinks, no completed-mark files. The pending name is the read gate:
    it is unlinked ONLY AFTER the final directory fsync has succeeded. Removing
    the pending name does not require another fsync for the document's safety:
    after power loss it may reappear and block reading, never promote a partial.
    """
    pending = _pending_file(directory, filename)
    if pending is None or not _path_present(pending):
        return "NESSUNA_PENDENZA"
    marker = strict_json(read_regular(pending, expected_parent=directory))
    if not isinstance(marker, dict) or marker.get("schema") != PENDING_SCHEMA_ANDROID:
        # R3-R5 were never deployed on Samsung. Never silently reinterpret
        # their hardlink-specific journals or erase evidence on a new backend.
        raise BridgeError("Journal storico o sconosciuto: STOP assistito")
    if set(marker) != {"schema", "filename", "stage", "attempt_id",
                       "sha256_bytes", "inode", "device", "owner", "mode"}:
        raise BridgeError("Journal non canonico: STOP")
    attempt = marker.get("attempt_id")
    stage_name = marker.get("stage")
    if (marker.get("filename") != filename
            or not isinstance(attempt, str) or not ATTEMPT.fullmatch(attempt)
            or not isinstance(stage_name, str) or not STAGING.fullmatch(stage_name)
            or not stage_name.startswith(".kdd-stage-" + attempt + "-")
            or not isinstance(marker.get("inode"), int)
            or not isinstance(marker.get("device"), int)
            or marker.get("owner") != os.getuid()
            or marker.get("mode") != 0o600
            or not isinstance(marker.get("sha256_bytes"), str)
            or not HEX.fullmatch(marker["sha256_bytes"])):
        raise BridgeError("Identita journal non verificabile: STOP")
    stage = directory / stage_name
    dest = directory / filename
    has_final, has_stage = _path_present(dest), _path_present(stage)
    if has_final and has_stage:
        raise BridgeError("Finale e staging concorrenti: STOP")
    if has_final:
        if not explicit:
            raise BridgeError("PUBBLICAZIONE_INCERTA: riconciliare")
        raw = _verified_transaction_file(dest, directory, marker, expected_raw=expected_raw)
        if validator is not None:
            validator(raw)
        # Mandatory final-name durability boundary: an error leaves pending
        # in place and the normal reader will NOT accept this document.
        _sync_dir(directory)
        pending.unlink()
        return "PUBBLICATO_CONFERMATO"
    if has_stage:
        if not explicit:
            raise BridgeError("NON_PUBBLICATO: riconciliazione richiesta")
        _verified_transaction_file(stage, directory, marker, expected_raw=expected_raw)
        # A verified pre-rename stage is NEVER promoted to a final document.
        # SIGKILL after stage unlink, before journal unlink => STOP assisted;
        # no evidence is silently erased or guessed in that ambiguous state.
        stage.unlink()
        _sync_dir(directory)
        pending.unlink()
        return "NON_PUBBLICATO"
    raise BridgeError("Transazione senza finale o staging: STOP assistito")


def _directory_write_lock(folder):
    """Exclusive flock for *all* private producers and recovery operations."""
    name = ".approval.lock" if folder.name == ARCHIVE else ".publish.lock"
    lock = folder / name
    try:
        fd = os.open(lock, os.O_CREAT | os.O_RDWR | getattr(os, "O_NOFOLLOW", 0), 0o600)
    except OSError as exc:
        raise BridgeError("Lock privato non sicuro") from exc
    try:
        st = os.fstat(fd)
        if (not stat.S_ISREG(st.st_mode) or st.st_uid != os.getuid()
                or st.st_nlink != 1 or st.st_mode & 0o077):
            raise BridgeError("Lock privato non regolare")
        return fd
    except BaseException:
        os.close(fd)
        raise


def reconcile_directory(name):
    """A separate, explicit CLI operation. Never trusts an unlogged stage."""
    if name not in (ARCHIVE, OUTBOX):
        raise BridgeError("Directory non riconciliabile")
    folder = private_directory(name)
    with _archive_write_lock(folder):
        pending = sorted(p for p in folder.iterdir() if PENDING.fullmatch(p.name))
        statuses = []
        for p in pending:
            statuses.append(_finalize_pending(
                folder, p.name[len(".pending-"):], explicit=True,
            validator=lambda raw, fn=p.name[len(".pending-"):]:
                _validate_transaction_document(folder, fn, raw)))
        return statuses


def reconcile_archive():
    return reconcile_directory(ARCHIVE)


def reconcile_outbox():
    return reconcile_directory(OUTBOX)


def exclusive_json(directory, filename, obj):
    """Public writer ALWAYS takes the directory lock; no bypass boolean."""
    directory = Path(directory)
    if directory not in (PRIVATE_ROOT / OUTBOX, PRIVATE_ROOT / ARCHIVE):
        raise BridgeError("Destinazione pubblicazione fuori dalle directory KDD")
    _check_dir(directory)
    with _archive_write_lock(directory):
        return _exclusive_json_locked(directory, filename, obj)


def _exclusive_json_locked(directory, filename, obj):
    """Internal-only path for holders of the matching private-directory flock.

    Cooperative writers are the explicit trust boundary. Never claims to
    resist a process that writes the final name without taking this lock.
    """
    directory = Path(directory)
    if directory not in (PRIVATE_ROOT / OUTBOX, PRIVATE_ROOT / ARCHIVE):
        raise BridgeError("Destinazione pubblicazione fuori dalle directory KDD")
    if (not filename.endswith(".json") or not HEX.fullmatch(filename[:-5])):
        raise BridgeError("Documento non identificato da SHA256")
    _check_dir(directory)
    dest = directory / filename
    raw = canonical(obj) + b"\n"
    if len(raw) > MAX_BYTES:
        raise BridgeError("Documento troppo grande")
    pending = _pending_file(directory, filename)
    if pending is not None and _path_present(pending):
        raise BridgeError("PUBBLICAZIONE_INCERTA: riconciliazione esplicita")
    if _path_present(dest):
        if read_regular(dest, expected_parent=directory) == raw:
            return "GIA_PRESENTE"
        raise BridgeError("Collisione finale: STOP")
    # Unknown orphan staging is an explicit operator STOP; do not delete by glob.
    if any(STAGING.fullmatch(p.name) for p in directory.iterdir()):
        raise BridgeError("Staging senza transazione: STOP assistito")
    attempt_id = secrets.token_hex(16)
    fd, stage_name = tempfile.mkstemp(
        prefix=".kdd-stage-" + attempt_id + "-", suffix=".tmp", dir=directory)
    stage = Path(stage_name)
    recorded = False
    try:
        with os.fdopen(fd, "wb") as stream:
            os.fchmod(stream.fileno(), 0o600)
            stream.write(raw)
            stream.flush()
            os.fsync(stream.fileno())
        st = os.stat(stage, follow_symlinks=False)
        if pending is not None:
            marker = canonical({
                "schema": PENDING_SCHEMA_ANDROID, "filename": filename,
                "stage": stage.name, "attempt_id": attempt_id,
                "sha256_bytes": hashlib.sha256(raw).hexdigest(),
                "inode": st.st_ino, "device": st.st_dev,
                "owner": st.st_uid, "mode": stat.S_IMODE(st.st_mode),
            }) + b"\n"
            journal_fd = os.open(pending, os.O_WRONLY | os.O_CREAT | os.O_EXCL |
                                 getattr(os, "O_NOFOLLOW", 0), 0o600)
            with os.fdopen(journal_fd, "wb") as out:
                out.write(marker)
                out.flush()
                os.fsync(out.fileno())
            _sync_dir(directory)
            recorded = True
        # Under the mandatory lock, no OTHER COOPERATIVE writer can create
        # this name. Plain rename CAN overwrite a noncooperative insertion.
        # This is deliberately not a no-replace guarantee against same-UID
        # noncooperative writers; the independent red team must test that limit.
        if _path_present(dest):
            raise BridgeError("Collisione durante pubblicazione: STOP")
        os.rename(stage, dest)
        _sync_dir(directory)         # REQUIRED before any success or pending release
        if pending is not None:
            # The journal's removal is a visibility gate. We DO NOT claim
            # its removal is power-loss durable: reappearance => safe STOP.
            pending.unlink()
        return "INSERITO"
    except (OSError, BridgeError) as exc:
        if recorded or _path_present(dest):
            # Post-rename errors are uncertain even when rename itself raised.
            # Never unlink a transaction stage or journal here.
            raise PublicationUncertain(
                "PUBBLICAZIONE_INCERTA: verifica esplicita obbligatoria") from exc
        # No durable journal, no possible confirmed commit in a compliant
        # execution. Cleanup only our exact stage; preserve original error.
        if _path_present(stage):
            try:
                stage.unlink()
            except OSError:
                pass
        raise


@contextlib.contextmanager
def _archive_write_lock(folder):
    fd = _directory_write_lock(folder)
    try:
        fcntl.flock(fd, fcntl.LOCK_EX)
        yield
    finally:
        fcntl.flock(fd, fcntl.LOCK_UN)
        os.close(fd)


def _source_evidence(root, *, fixture=False):
    """Bracket wallet.build with exact dir+four-file inode and content evidence.

    Fixture injection is a Python test-only seam. The CLI does not expose it.
    Same-UID concurrent writers remain outside this local guarantee.
    """
    canonical_root = Path.home() / "kraken-decision-desk" / "KRAKEN_DECISION_DESK_V001"
    root = Path(root)
    if not fixture and (root != canonical_root or root.is_symlink()):
        raise BridgeError("Sorgente non canonica KDD")
    if root.is_symlink() or not root.is_dir():
        raise BridgeError("Directory sorgente non regolare")
    try:
        directory_fd = os.open(root, os.O_RDONLY | getattr(os, "O_DIRECTORY", 0) |
                               getattr(os, "O_NOFOLLOW", 0))
        try:
            dir_st = os.fstat(directory_fd)
            if not stat.S_ISDIR(dir_st.st_mode) or dir_st.st_uid != os.getuid():
                raise BridgeError("Sorgente di proprietario diverso")
            listed = os.stat(root, follow_symlinks=False)
            if (dir_st.st_dev, dir_st.st_ino) != (listed.st_dev, listed.st_ino):
                raise BridgeError("Directory sorgente sostituita")
            files = []
            for name in SOURCE_FILES:
                fd = os.open(name, os.O_RDONLY | getattr(os, "O_NOFOLLOW", 0) |
                             getattr(os, "O_NONBLOCK", 0), dir_fd=directory_fd)
                with os.fdopen(fd, "rb") as stream:
                    st = os.fstat(stream.fileno())
                    on_path = os.stat(name, dir_fd=directory_fd, follow_symlinks=False)
                    if (not stat.S_ISREG(st.st_mode) or st.st_uid != os.getuid()
                            or st.st_nlink != 1 or not 2 <= st.st_size <= wallet.SRC_MAX[name]
                            or (st.st_dev, st.st_ino) != (on_path.st_dev, on_path.st_ino)):
                        raise BridgeError("Fonte KDD irregolare o sostituita")
                    contents = stream.read(wallet.SRC_MAX[name]+1)
                    if len(contents) != st.st_size:
                        raise BridgeError("Fonte KDD mutata durante lettura")
                    files.append((name, st.st_dev, st.st_ino, hashlib.sha256(contents).hexdigest()))
            return ((dir_st.st_dev, dir_st.st_ino), tuple(files))
        finally:
            os.close(directory_fd)
    except OSError as exc:
        raise BridgeError("Sorgente KDD non verificabile") from exc


def verify_local_origin(bundle):
    """The incoming pair cannot attest itself. An actual persisted outbox is mandatory."""
    if not isinstance(bundle, dict):
        raise BridgeError("Fotografia originale assente")
    origin_id = digest(bundle)
    try:
        outgoing = private_directory(OUTBOX)
        if _path_present(outgoing / (".pending-" + origin_id + ".json")):
            raise BridgeError("Fotografia originaria in recupero incerto")
        raw = read_regular(outgoing / (origin_id + ".json"), expected_parent=outgoing)
        original = strict_json(raw)
    except (BridgeError, OSError) as exc:
        raise BridgeError("Fotografia KDD originaria non persistita") from exc
    if original != bundle or digest(original) != origin_id or raw != canonical(original) + b"\n":
        raise BridgeError("Fotografia KDD originaria non corrispondente")
    return origin_id


def prepare(root=None, *, now=None, _fixture=False):
    """Origin contract: production always uses canonical KDD root; no auto-publish."""
    moment = checked_now(now)
    root = Path.home() / "kraken-decision-desk" / "KRAKEN_DECISION_DESK_V001" if root is None else Path(root)
    if _fixture is not True and root != (Path.home() / "kraken-decision-desk" / "KRAKEN_DECISION_DESK_V001"):
        raise BridgeError("Sorgente non canonica KDD")
    before = _source_evidence(root, fixture=_fixture)
    pkt = wallet.build(root, now=moment)
    after = _source_evidence(root, fixture=_fixture)
    if before != after:
        raise BridgeError("Fotografia KDD cambiata durante composizione")
    result = {"schema": SCHEMA_BUNDLE, "packet": pkt,
              "packet_sha256": digest(pkt), "preparato_utc": moment.isoformat(timespec="seconds"),
              "provenienza": "KDD_LOCALE_DICHIARATA_NON_AUTENTICATA",
              "trasporto": "MANUALE_NON_ESEGUITO"}
    if len(canonical(result))+1>MAX_BYTES:raise BridgeError("Dossier oltre il limite di trasporto")
    read_context(result, now=moment)
    return result


def stato_book_150_alla_lettura(packet, now, *, mercato_stato=None, saldo_stato=None):
    """Ricalcola l'eta del book a OGNI lettura, non riusa la freschezza storica."""
    pp = packet.get("patrimonio") if isinstance(packet, dict) else None
    book = (pp.get("profondita_book_pubblica",pp.get("book_pubblico_150"))
            if isinstance(pp,dict) else None)
    if not isinstance(book,dict) or book.get("stato") not in (
            "STIMA_BOOK_CON_FEE_IPOTETICA",
            "STIMA_BOOK_DISPONIBILITA_CON_FEE_IPOTETICA"):
        return {"stato": "NON_ATTESTATO", "book_recenti": 0, "book_scaduti": 0}
    rows = book.get("righe")
    if not isinstance(rows, list):
        return {"stato": "NON_VERIFICABILE", "book_recenti": 0, "book_scaduti": 0}
    recent, stale = 0, 0
    usdc_rows=[]
    alternatives=[]
    is_usdc=book.get("schema")=="USDC_V1"
    base_fresh = mercato_stato == "RECENTE" and saldo_stato == "RECENTE"
    for row in rows:
        if not isinstance(row, dict):
            return {"stato": "NON_VERIFICABILE", "book_recenti": 0, "book_scaduti": 0}
        if is_usdc and row.get("alternative_percorso"):
            alternatives.extend(wallet.alternative_books_at_read(row.get("token"),row["alternative_percorso"],None,now,snapshot_utc=packet.get("rilevazione_kdd_utc")))
        if row.get("stato") != "BOOK_PUBBLICO_OSSERVATO":
            if is_usdc:
                usdc_rows.append({"indice":row.get("indice"),"token":row.get("token"),"stato":row.get("stato"),"stima":None})
            continue
        try:
            seen = instant(row.get("osservato_utc"))
            if is_usdc:
                times=row.get("orari_book_utc")
                path=row.get("percorso") or {}
                if (not isinstance(times,list) or len(times)!=len(path.get("pair_keys") or [])
                        or not times or min(instant(t) for t in times)!=seen
                        or max(instant(t) for t in times)>now
                        or (max(instant(t) for t in times)-seen).total_seconds()>300):
                    raise ValueError("Orari gambe USDC incoerenti")
            delta = (now-seen).total_seconds()
        except (BridgeError, TypeError, ValueError):
            return {"stato": "NON_VERIFICABILE", "book_recenti": 0, "book_scaduti": 0}
        # Even a 1-second future book is not an ordinarily recent observation.
        # Clock skew cannot be converted into freshness of an order book.
        if delta < 0:
            return {"stato": "OROLOGIO_INCOERENTE", "book_recenti": 0, "book_scaduti": 0}
        if delta <= 300:
            recent += 1
        else:
            stale += 1
        if is_usdc:
            estimate=row.get("stima")
            fresh=delta<=300 and base_fresh and isinstance(estimate,dict)
            levels=row.get("books_osservati")
            # Legacy packets retain their previous capacity reading, but
            # size-specific alternatives require the original ladders.
            if fresh and levels is not None:
                try:
                    import costi_spot
                    idx=row["indice"];pos=pp["posizioni"][idx]
                    if type(idx) is not int or idx<0 or pos["token"]!=row["token"]:
                        raise ValueError("book identity")
                    if any(path.get(k)!=pos["percorso_usdc"].get(k) for k in ("tipo","coppia_operativa","mercati_sottostanti","pair_keys")):
                        raise ValueError("book route")
                    if costi_spot.stima_liquidabilita_usdc(path,levels,pos["disponibile_spot"])!=estimate:
                        raise ValueError("book arithmetic")
                except (ValueError,TypeError,KeyError,IndexError,ArithmeticError,AttributeError):
                    fresh=False
            usdc_rows.append({"indice":row.get("indice"),"token":row.get("token"),
                              "stato":"RECENTE_SOLO_FEE_IPOTETICA" if fresh else "NON_UTILIZZABILE",
                              "percorso":row.get("percorso"),"stima":estimate if fresh else None,
                              "books_osservati":levels if fresh else None,
                              "orari_book_utc":row.get("orari_book_utc"),
                              "osservato_utc":row.get("osservato_utc")})
    return {"stato": ("DATI_BASE_NON_RECENTI" if recent and not base_fresh else
                       "SCADUTO" if stale else
                       "RECENTE_SOLO_FEE_IPOTETICA" if recent else "NESSUN_BOOK_USABILE"),
            "book_recenti": recent, "book_scaduti": stale,
            **({"schema":"USDC_V1","righe_usdc":usdc_rows,**({"alternative_percorso":alternatives} if alternatives else {})} if is_usdc else {}),
            "limite": "Fee, negoziabilita e bid restano da confermare prima dell'ordine manuale."}


def capital_market_context(network, wallet_rows, spot_readings):
    """Explain capital circulation relative to same-asset Kraken spot volume.

    A chain transfer is *not* a Kraken trade. This comparison is only an
    order-of-magnitude yardstick, never net buy/sell or thresholded signal.
    """
    assets=network.get("asset_reti") if isinstance(network,dict) else None
    capital=assets.get("flussi_capitale") if isinstance(assets,dict) else None
    holdings=capital.get("posizioni") if isinstance(capital,dict) else None
    if not isinstance(holdings,list) or len(holdings)!=len(wallet_rows):
        return []  # old packets: no invented on-chain observations
    out=[]
    for original,capital_row,spot in zip(wallet_rows,holdings,spot_readings):
        token=original.get("token")
        if not isinstance(capital_row,dict) or capital_row.get("token")!=token:
            raise BridgeError("On-chain circulation identity mismatches Kraken wallet")
        kraken=spot.get("mercato_spot_kraken_alla_lettura") or {}
        denominator=None
        if kraken.get("stato")=="DISPONIBILE":
            volume=numeric(kraken.get("volume_24h_eur_stimato"))
            price=numeric(original.get("prezzo_eur"))
            if volume is not None and price is not None and volume>0 and price>0:
                denominator=volume/price
        by_chain=[]
        for observed in capital_row.get("osservazioni",[]):
            if not isinstance(observed,dict):
                continue
            active=[e for e in observed.get("eventi",[])
                    if e.get("stato_alla_lettura")=="CAMPIONE_RECENTE"]
            strongest=max(active,key=lambda x:Decimal(x["quantita"])) if active else None
            ratio=(str((Decimal(strongest["quantita"])/denominator*100)
                       .quantize(Decimal(".01")))
                   if strongest is not None and denominator is not None else None)
            deltas=[{"account":h["account"],
                     "variazione_unita_minima":h["variazione_unita_minima"],
                     "confronto_precedente_utc":h.get("confronto_precedente_utc")}
                    for h in observed.get("detentori",[]) if isinstance(h,dict)
                    and h.get("variazione_unita_minima") is not None]
            by_chain.append({"rete":observed.get("rete"),
                "asset_tecnico":observed.get("asset_tecnico"),
                "stato":observed.get("stato"),
                "eventi_recenti":len(active),
                "movimento_massimo_campionato":({
                    "tx":strongest["tx"],"tipo":strongest.get("tipo"),
                    "quantita":strongest["quantita"],
                    "rapporto_volume_kraken_spot_24h_pct":ratio,
                    "limite_confronto":"Volume giornaliero della sola coppia Kraken disponibile; trasferimento on-chain NON equivale a negoziazione Kraken"
                } if strongest is not None else None),
                "variazioni_top_detentori":deltas[:10],
                "aggregato_detentori":observed.get("aggregato_detentori"),
                "flussi_exchange_campione":observed.get("flussi_exchange_campione"),
                "copertura":observed.get("copertura"),
                "riesame":"Esaminare piu finestre, liquidita e ipotesi alternative; nessun segnale BUY/SELL"})
        out.append({"token":token,"coppia_kraken":kraken.get("coppia"),
                    "stato_mercato_kraken":kraken.get("stato"),
                    "osservazioni":by_chain})
    return out


def spot_flow_at_read(spot, moment, market_recent, pair_key=None):
    spot=spot if isinstance(spot,dict) else {}
    flow_current=market_recent and spot.get("stato")=="DISPONIBILE"
    short_current=market_recent and (spot.get("delta_15m_mobile") or {}).get("stato")=="DISPONIBILE"
    closed_current=market_recent and (spot.get("delta_candela_15m_chiusa") or {}).get("stato")=="DISPONIBILE"
    obsflow=spot.get("osservato_utc")
    if obsflow:
        age=(moment-instant(obsflow)).total_seconds()
        flow_current=flow_current and -120<=age<=3600
        short_current=short_current and -120<=age<=900
        closed_current=closed_current and -120<=age<=900
    else:flow_current=short_current=closed_current=False
    out = {
                "coppia":spot.get("coppia"),"osservato_utc":obsflow,"unita":spot.get("unita"),
                "stato":"DISPONIBILE" if flow_current else
                        "PARZIALE_15M" if short_current or closed_current else
                        "NON_ACQUISITO" if not spot else "SCADUTO_O_INCOMPLETO",
                "delta_4h":spot.get("delta_4h") if flow_current else None,
                "profilo_volumi_4h":spot.get("profilo_volumi_4h") if flow_current else None,
                "delta_15m_mobile":spot.get("delta_15m_mobile") if short_current else None,
                "delta_candela_15m_chiusa":spot.get("delta_candela_15m_chiusa") if closed_current else None,
                "acquisizione_trades":spot.get("acquisizione_trades"),
                "richieste_trades":spot.get("richieste_trades"),
                "limite":"Trades pubblici della singola coppia, non CVD storico"}
    if spot.get("tape") and spot.get("pair_key"):
        if pair_key!=spot["pair_key"]:raise BridgeError("Tape Spot da altra coppia nativa")
        recalc=wallet.spot_continuity([spot],spot.get("coppia"),spot["pair_key"])
        if recalc!=spot.get("sequenza_esecuzioni") or recalc["stato"]!="SEGMENTI_ATTESTATI":
            raise BridgeError("Sequenza Spot non coerente")
        out["sequenza_esecuzioni"]=dict(recalc,tipo="STORICO_NON_ATTESTA_FRESCHEZZA")
    return out


def candle_evidence_at_read(frame, *, label, pair, pair_key, state, moment):
    """Project only previously validated candle evidence; never detect again.

    Preserve the original recognizer schema and all event/context fields. A
    read-time freshness label applies to the observation, not to a promise
    that each historical event is still actionable. No saved evidence is
    different from a verified observation with an empty figure list.
    """
    import kdd_candles
    frame = frame if isinstance(frame, dict) else {}
    closed = frame.get("figure_candlestick")
    view = {"timeframe": label, "coppia": pair, "pair_key": pair_key,
            "stato_timeframe_alla_lettura": state,
            "disponibilita_figure_chiuse": "NON_ACQUISITA",
            "stato_alla_lettura": "NON_ACQUISITA",
            "stato_alla_rilevazione": None, "rilevazione_utc": None,
            "chiusura_utc": None, "fonte": None, "mercato": None,
            "storico": None, "evidenza_chiusa": None,
            "formazione_alla_lettura": kdd_candles.forming_at_read(None, moment),
            "limite": "Evidenza chiusa non conservata o non acquisita; assenza di dati non significa assenza di figure."}
    if closed is None:
        return view
    fresh = state == "AGGIORNATO" and closed["stato"] == "AGGIORNATO"
    view.update(disponibilita_figure_chiuse="VERIFICATA",
                stato_alla_lettura="AGGIORNATO" if fresh else "SCADUTO",
                stato_alla_rilevazione=closed["stato"],
                rilevazione_utc=closed["rilevazione_utc"],
                chiusura_utc=closed["chiusura_utc"], fonte=closed["fonte"],
                mercato="KRAKEN_SPOT", storico=not fresh,
                evidenza_chiusa=copy.deepcopy(closed),
                formazione_alla_lettura=kdd_candles.forming_at_read(
                    copy.deepcopy(frame.get("formazione_candlestick")), moment),
                limite="Osservazioni deterministiche alla rilevazione, anche di eventi precedenti; nessun segnale operativo. Non attribuire allo storico freschezza attuale.")
    return view


def scanner_candidates_at_read(rows, *, snapshot, moment, multifonte=None):
    """Keep scanner evidence attributable and recalculate freshness for GPT.

    A SHA of the packet protects byte consistency, not truth of public data.
    Numeric prices and 4TF levels are not current if either OHLC or the market
    snapshot is old. Never replace the user's holdings with shortlisted assets.
    """
    if not isinstance(rows,list) or len(rows)>4:
        raise BridgeError("Scanner candidate count exceeds KDD-07 bounds")
    market_recent=wallet.source_status(snapshot,moment)["stato"]=="RECENTE"
    durations={"15m":900,"1H":3600,"4H":14400,"1D":86400}
    out=[]
    ids=set()
    complementary=(multifonte.get("candidati")
                   if isinstance(multifonte,dict) else None)
    complementary=complementary if isinstance(complementary,list) else []
    for item in rows:
        if not isinstance(item,dict):
            raise BridgeError("Scanner candidate non strutturato")
        token=item.get("token")
        pair=item.get("coppia_analisi")
        if (not isinstance(token,str) or not wallet.SYMBOL.fullmatch(token)
                or not isinstance(pair,str) or pair.count("/")!=1):
            raise BridgeError("Scanner candidate senza identita")
        pbase,quote=pair.split("/")
        if (wallet.canonical_wallet_alias(pbase)!=wallet.canonical_wallet_alias(token)
                or quote not in ("EUR","USD","USDC")):
            raise BridgeError("Scanner candidate con coppia diversa")
        if token in ids:
            raise BridgeError("Scanner candidate duplicato")
        ids.add(token)
        origin=item.get("origine_scanner") or {}
        if not isinstance(origin,dict):
            raise BridgeError("Provenienza scanner non strutturata")
        sample=origin.get("osservato_utc")
        if sample is not None and instant(sample)>moment+dt.timedelta(minutes=2):
            raise BridgeError("Origine scanner con data futura")
        tech=item.get("analisi_candidato_4tf") or {}
        if not isinstance(tech,dict):
            raise BridgeError("Scanner 4TF non strutturato")
        if tech.get("coppia") not in (None,pair):
            raise BridgeError("Scanner 4TF: coppia incongruente")
        # Prevent a same-symbol but different Kraken REST pair from being
        # labelled with this shortlist member's chart/EMA evidence.
        origin_key=origin.get("pair_key")
        tech_key=tech.get("pair_key")
        if (origin_key is not None and tech_key is not None
                and origin_key!=tech_key):
            raise BridgeError("Scanner 4TF: pair_key diversa dalla preselezione")
        observed={}
        for label,seconds in durations.items():
            frame=(tech.get("timeframe") or {}).get(label) or {}
            if not isinstance(frame,dict):
                raise BridgeError("Scanner timeframe non strutturato")
            state=frame.get("stato","NON_DISPONIBILE")
            if state=="AGGIORNATO" and frame.get("coppia")!=pair:
                raise BridgeError("Scanner OHLC da altra coppia")
            if state=="AGGIORNATO" and tech_key is not None and (
                    frame.get("pair_key")!=tech_key):
                raise BridgeError("Scanner OHLC con pair_key da altro mercato")
            evidence=frame.get("evidenza_4tf")
            if evidence is not None:
                try:
                    data,calc=wallet.verified_candidate_frame(evidence,label,pair,tech_key,moment)
                    if any(frame.get(k)!=evidence.get(k) for k in ("chiusura_utc","rilevazione_utc","pivot_giornaliero","livelli_strutturali")) or frame.get("figure")!=evidence["figure_candlestick"]["figure"]:
                        raise ValueError("Sintesi e serie discordanti")
                    for k in ("close","ema20","ema50"):
                        if numeric(frame.get(k))!=numeric(evidence[k]):raise ValueError("Indicatore discordante")
                    if frame.get("orientamento")!=calc["orientamento"]:raise ValueError("Orientamento discordante")
                except (ValueError,TypeError,KeyError,ArithmeticError) as exc:
                    raise BridgeError("Evidenza OHLC candidato non verificabile") from exc
            source_close=frame.get("chiusura_utc")
            if source_close:
                closed=instant(source_close)
                if closed>moment+dt.timedelta(minutes=2):
                    raise BridgeError("Scanner OHLC chiusura futura")
                age=(moment-closed).total_seconds()
                fresh=(market_recent and state=="AGGIORNATO" and -120<=age<=seconds+120)
            else:
                fresh=False
            # Old OHLC is retained as labelled history, never a current EMA.
            observed[label]={"stato":"AGGIORNATO" if fresh else
                              "SCADUTO" if state in ("AGGIORNATO","SCADUTO") else
                              state,
                              "chiusura_utc":source_close,
                              "fonte":frame.get("fonte"),
                              "orientamento":frame.get("orientamento") if fresh else None,
                              "ema20":frame.get("ema20") if fresh else None,
                              "ema50":frame.get("ema50") if fresh else None,
                              "pivot_giornaliero":frame.get("pivot_giornaliero") if fresh else None,
                              "livelli_strutturali":frame.get("livelli_strutturali") if fresh else None,
                              "figure":frame.get("figure",[]) if fresh else [],
                              "motivo":frame.get("motivo")}
            # Candidate evidence has passed verified_candidate_frame above.
            # Old summaries without the original series remain unverified.
            observed[label]["figure_candlestick_alla_lettura"] = candle_evidence_at_read(
                evidence, label=label, pair=pair, pair_key=tech_key or origin_key,
                state=observed[label]["stato"], moment=moment)
            if evidence is not None:
                observed[label]["evidenza_4tf"]=evidence
                observed[label]["evidenza_storica"]=not fresh
                if "formazione_candlestick" in evidence:
                    import kdd_candles
                    observed[label]["formazione_alla_lettura"]=kdd_candles.forming_at_read(evidence["formazione_candlestick"],moment)
        all_fresh=all(x["stato"]=="AGGIORNATO" for x in observed.values())
        # Reuse already integrated costs and primary/Trades context; never
        # ascribe a candidate's financial evidence to a different pair.
        partner=next((r for r in complementary if isinstance(r,dict) and
                      r.get("token")==token and r.get("coppia")==pair),None)
        partner=partner if isinstance(partner,dict) else {}
        costs=partner.get("simulazioni_costi") or {}
        costs=costs if isinstance(costs,dict) else {}
        costs_current=(market_recent and costs.get("stato")=="IPOTESI_RECENTE")
        spot=partner.get("flusso_spot") or {}
        spot=spot if isinstance(spot,dict) else {}
        fundamentals=partner.get("fondamentali") or {}
        fundamentals=fundamentals if isinstance(fundamentals,dict) else {}
        fund_current=market_recent and fundamentals.get("stato")=="DISPONIBILE"
        fund_time=fundamentals.get("osservato_utc")
        if fund_time:
            age=(moment-instant(fund_time)).total_seconds()
            fund_current=fund_current and -120<=age<=3600
        else:fund_current=False
        cost_rows=[]
        if costs_current:
            for cost in costs.get("righe",[]):
                if not isinstance(cost,dict):
                    continue
                if (wallet.cost_book_status(cost,moment)!="RECENTE"
                        or cost.get("stato")!="IPOTESI_RECENTE"):
                    cost=dict(cost,stato="COSTO_STORICO_O_NON_VERIFICABILE",
                              costo_roundtrip_eur=None)
                cost_rows.append(cost)
        costs_current=any(row.get("stato")=="IPOTESI_RECENTE" and
                          row.get("costo_roundtrip_eur") is not None for row in cost_rows)
        complementary_at_read={
            "costi_roundtrip":{
                "stato":"IPOTESI_RECENTE" if costs_current else
                        "NON_ACQUISITO" if not costs else "SCADUTO_O_NON_VERIFICATO",
                "righe":cost_rows,
                "limite":"Fee ipotetiche e book campionato, nessuna esecuzione"},
            "flusso_spot":spot_flow_at_read(spot,moment,market_recent,tech_key or origin_key),
            "fondamentali":{
                "stato":"DISPONIBILE" if fund_current else
                        "NON_ACQUISITO" if not fundamentals else "SCADUTO_O_NON_VERIFICATO",
                "id_coingecko":fundamentals.get("id_coingecko") if fund_current else None,
                "capitalizzazione_usd":fundamentals.get("capitalizzazione_usd") if fund_current else None,
                "offerta_circolante":fundamentals.get("offerta_circolante") if fund_current else None}}
        out.append({
            "token":token,"coppia_analisi":pair,
            "percorso_usdc":wallet.usdc_route_at_read(token,item.get("percorso_usdc"),
                (item["percorso_usdc"].get("osservato_utc")
                 if isinstance(item.get("percorso_usdc"),dict) else None),moment),
            "categoria":item.get("categoria"),"motivazione":item.get("motivazione"),
            "origine_scanner":origin,
            "copertura_scanner":item.get("copertura_scanner"),
            "segnali_contrari":origin.get("segnali_contrari",[]),
            "invalidazione":origin.get("invalidazione"),
            "evidenze_complementari":complementary_at_read,
            "quattro_tf":{"stato":"COMPLETO" if all_fresh else "PARZIALE",
                          "timeframe":observed,
                          "confronto_figure":(tech.get("confronto_figure") if all_fresh else None),
                          "limite":"Stato ricalcolato alla lettura; nessun segnale operativo"},
            "mercato":{"stato":"RECENTE" if market_recent else "SCADUTO",
                       "fonte":"Kraken Spot Ticker/Depth campionato",
                       "volume_coppia_eur_stimato":(
                           (item.get("mercato_spot_kraken") or {}).get("volume_coppia_eur_stimato")
                           if market_recent else None),
                       "spread_book_pct":(
                           (item.get("mercato_spot_kraken") or {}).get("spread_book_pct")
                           if market_recent else None),
                       "profondita_bid10_eur":(
                           (item.get("mercato_spot_kraken") or {}).get("profondita_bid10_eur")
                           if market_recent else None),
                       "profondita_ask10_eur":(
                           (item.get("mercato_spot_kraken") or {}).get("profondita_ask10_eur")
                           if market_recent else None)},
            "nessun_ordine":True})
    return out



def economic_sources_at_read(packet,moment):
    raw=packet.get("quotazioni_riesame")
    try:
        marks=wallet.review_marks(raw,now=moment,snapshot_utc=packet["rilevazione_kdd_utc"])
    except (ValueError,TypeError,KeyError,ArithmeticError):
        return {"stato":"NON_VERIFICABILE_O_SCADUTO","fx":{},"candidati":[]}
    candidates=[]
    for row in packet.get("opportunita_esterne_scanner",[]):
        token=row.get("token")
        route0=row.get("percorso_usdc") or {}
        route=wallet.usdc_route_at_read(token,route0,route0.get("osservato_utc"),moment)
        book=wallet.candidate_book_at_read(row.get("book_usdc_candidato"),token,route,moment,
            snapshot_utc=packet["rilevazione_kdd_utc"])
        sources=[r for r in marks["righe"].values()
                 if wallet.canonical_wallet_alias(r["token"])==wallet.canonical_wallet_alias(token)]
        candidates.append({"token":token,"quotazioni":sources,"book":book,"percorso_usdc":route,
            **({"alternative_percorso":wallet.alternative_books_at_read(token,row["alternative_percorso"],None,moment,snapshot_utc=packet["rilevazione_kdd_utc"])} if row.get("alternative_percorso") else {})})
    return {"stato":"OSSERVATO","osservato_utc":marks["osservato_utc"],
            "fx":marks["fx"],"candidati":candidates,
            "conversioni":wallet.cash_books_at_read(packet.get("book_conversioni_usdc"),moment,
                                                  packet["rilevazione_kdd_utc"])}


def read_context(bundle, *, now=None, expected_sha256=None, economic_evidence=None):
    """GPT read-time contract: recalculate age/status and coverage, never authorise action."""
    moment = checked_now(now)
    if not isinstance(bundle, dict) or bundle.get("schema") != SCHEMA_BUNDLE:
        raise BridgeError("Schema trasporto sconosciuto")
    pkt = bundle.get("packet")
    if not isinstance(pkt, dict) or pkt.get("schema") != wallet.SCHEMA:
        raise BridgeError("Schema pacchetto sconosciuto")
    if not HEX.fullmatch(str(bundle.get("packet_sha256", ""))) or digest(pkt) != bundle["packet_sha256"]:
        raise BridgeError("Integrita locale pacchetto discordante")
    if expected_sha256 is not None and digest(bundle) != expected_sha256:
        raise BridgeError("Impronta esterna discordante")
    prepared, generated = instant(bundle.get("preparato_utc")), instant(pkt.get("generato_utc"))
    snap = instant(pkt.get("rilevazione_kdd_utc"))
    if abs((prepared-generated).total_seconds()) > 2 or snap > prepared + dt.timedelta(seconds=2):
        raise BridgeError("Fotografie temporali incompatibili")
    if prepared > moment + dt.timedelta(minutes=2):
        raise BridgeError("Orologio futuro")
    section = pkt.get("patrimonio")
    if not isinstance(section, dict) or not isinstance(section.get("posizioni"), list):
        raise BridgeError("Patrimonio non strutturato")
    rows = section["posizioni"]
    # Optional, backwards-compatible identity on new packets only. It hashes
    # the *source wallet JSON*, not this packet, proposal or market timestamp.
    wallet_sha = section.get("fotografia_portafoglio_sha256")
    if wallet_sha is not None and (
            not isinstance(wallet_sha, str) or not HEX.fullmatch(wallet_sha)):
        raise BridgeError("Impronta patrimoniale originaria non valida")
    if pkt.get("nessun_ordine") is not True:
        raise BridgeError("Pacchetto non di sola analisi")
    if len(rows) != section.get("n_posizioni") or not rows:
        raise BridgeError("Cardinalita portafoglio incongruente")
    have_prices = []
    canon_tokens = []
    complete = 0
    observations = []
    sum_eur = Decimal(0)
    for i, row in enumerate(rows):
        if not isinstance(row, dict) or type(row.get("indice")) is not int or row["indice"] != i:
            raise BridgeError("Identita o indice posizione incongruente")
        price, val, qty = (numeric(row.get(field)) for field in ("prezzo_eur", "valore_eur", "quantita_spot"))
        pnl = numeric(row.get("pl_indicativo_eur"))
        if (price is not None and price <= 0) or (val is not None and val < 0) or (qty is not None and qty < 0):
            raise BridgeError("Prezzo o quantita non valida")
        if pnl is not None and val is None:
            raise BridgeError("P/L senza valutazione")
        token = row.get("token")
        if row.get("stato_identita") == "VALIDA":
            if not isinstance(token, str) or not wallet.SYMBOL.fullmatch(token):
                raise BridgeError("Identita valida ma token non verificabile")
            identity = wallet.canonical_wallet_alias(token)
            if identity in canon_tokens:
                raise BridgeError("Collisione asset nel pacchetto")
            canon_tokens.append(identity)
        if (price is None) != (val is None):
            raise BridgeError("Prezzo o controvalore assente")
        if val is not None:
            provenance = row.get("fonte_prezzo_eur")
            token = row.get("token")
            if not isinstance(provenance, dict) or provenance.get("token") != token:
                raise BridgeError("Provenienza quotazione EUR non verificabile")
            if provenance.get("rilevazione_utc") != pkt["rilevazione_kdd_utc"]:
                raise BridgeError("Fotografia quotazione EUR incoerente")
            if provenance.get("valuta") != "EUR" or not isinstance(provenance.get("pair"), str):
                raise BridgeError("Valuta quotazione non EUR")
            parts = provenance["pair"].split("/")
            if (len(parts) != 2 or parts[1] not in ("EUR","USD","USDC")
                    or wallet.canonical_wallet_alias(parts[0]) != wallet.canonical_wallet_alias(token)
                    or (parts[1] != "EUR" and provenance.get("valuta_mercato") != parts[1])):
                raise BridgeError("Base quotazione incompatibile")
            if not isinstance(provenance.get("pair_key"), str) or not wallet.KRAKEN_PAIR_KEY.fullmatch(provenance["pair_key"]):
                raise BridgeError("Identificativo mercato non verificabile")
            if qty is None or float(qty) * float(price) != float(val):
                raise BridgeError("Controvalore incoerente")
            sum_eur += val
        have_prices.append(val is not None and qty is not None)
        tf = row.get("analisi_4tf")
        states = {}
        figure_read_states = {}
        if tf and tf.get("stato") == "COMPLETO":
            original_frames = tf.get("timeframe")
            if (not isinstance(original_frames, dict)
                    or any(not isinstance(original_frames.get(k), dict) for k in FRAMES)
                    or any(original_frames[k].get("stato") not in ("AGGIORNATO", "SCADUTO") for k in FRAMES)):
                raise BridgeError("Quattro timeframe dichiarati ma incompleti")
        if isinstance(tf, dict):
            frames = tf.get("timeframe")
            if isinstance(frames, dict):
                for label, seconds in FRAMES.items():
                    f = frames.get(label)
                    if not isinstance(f, dict):
                        states[label] = "NON_DISPONIBILE"
                        continue
                    state = f.get("stato")
                    if state not in ("AGGIORNATO", "SCADUTO", "NON_DISPONIBILE",
                                     "NON_VALIDO", "RINVIATO_BUDGET", "STORICO_INSUFFICIENTE"):
                        raise BridgeError("Stato timeframe non verificabile")
                    if state == "AGGIORNATO":
                        closed = instant(f.get("chiusura_utc"))
                        sequence = f.get("serie_ohlcv_chiuse")
                        if (not isinstance(sequence, list) or not 50 <= len(sequence) <= 200
                                or not isinstance(sequence[-1], dict)
                                or type(sequence[-1].get("time")) is not int
                                or closed.timestamp() != sequence[-1]["time"] + seconds
                                or closed > moment + dt.timedelta(minutes=2)):
                            raise BridgeError("Serie 4TF o ultima chiusura incoerente")
                        last = int((moment.timestamp()-120)//seconds)*seconds
                        state = "AGGIORNATO" if closed.timestamp() >= last else "SCADUTO"
                    if f.get("figure_candlestick") is not None:
                        import kdd_candles
                        sequence = f.get("serie_ohlcv_chiuse")
                        if not isinstance(sequence, list) or len(sequence) < 50:
                            raise BridgeError("OHLCV figure assenti: "+label)
                        try:
                            original = kdd_candles.recognize({
                                "timeframe": label, "interval_seconds": seconds,
                                "candles": sequence, "pair": tf.get("coppia"),
                                "pair_key": tf.get("pair_key"),
                                "observed_utc": f["rilevazione_utc"],
                                "closed_at_utc": f["chiusura_utc"],
                                "source": f.get("fonte"),
                            }, now=instant(f["rilevazione_utc"]),version=f["figure_candlestick"].get("schema",kdd_candles.LEGACY_VERSION))
                        except (ValueError, KeyError, TypeError, OverflowError) as exc:
                            raise BridgeError("Figure OHLCV non verificabili: "+label) from exc
                        if original != f["figure_candlestick"]:
                            raise BridgeError("Figure OHLCV alterate: "+label)
                    if "formazione_candlestick" in f:
                        if f.get("figure_candlestick") is None:
                            raise BridgeError("Formazione priva di evidenza chiusa: "+label)
                        import kdd_candles
                        try:
                            kdd_candles.verify_forming({
                                "timeframe":label,"interval_seconds":seconds,
                                "candles":f["serie_ohlcv_chiuse"],"pair":tf.get("coppia"),
                                "pair_key":tf.get("pair_key"),"source":f.get("fonte"),
                                "observed_utc":f["rilevazione_utc"],"closed_at_utc":f["chiusura_utc"]},
                                f["formazione_candlestick"])
                            if instant(f["rilevazione_utc"]) > moment + dt.timedelta(seconds=2):
                                raise ValueError("Formazione futura")
                        except (ValueError,KeyError,TypeError,OverflowError) as exc:
                            raise BridgeError("Formazione OHLCV non verificabile: "+label) from exc
                    if f.get("figure_candlestick") is not None:
                        pair, pair_key = tf.get("coppia"), tf.get("pair_key")
                        if (not isinstance(pair, str) or pair.count("/") != 1
                                or not isinstance(token, str)
                                or wallet.canonical_wallet_alias(pair.split("/")[0]) != wallet.canonical_wallet_alias(token)
                                or not isinstance(pair_key, str) or not wallet.KRAKEN_PAIR_KEY.fullmatch(pair_key)):
                            raise BridgeError("Identita mercato figure non coerente: "+label)
                    figure_read_states[label] = candle_evidence_at_read(
                        f, label=label, pair=tf.get("coppia"), pair_key=tf.get("pair_key"),
                        state=state, moment=moment)
                    states[label] = state
        if len(states) != 4:
            states = {k: states.get(k, "NON_DISPONIBILE") for k in FRAMES}
        # Missing frames must not be interpreted as a negative recognition.
        for label in FRAMES:
            if label not in figure_read_states:
                figure_read_states[label] = candle_evidence_at_read(
                    None, label=label, pair=tf.get("coppia") if isinstance(tf, dict) else None,
                    pair_key=tf.get("pair_key") if isinstance(tf, dict) else None,
                    state=states[label], moment=moment)
        # Do not reuse the packet's historical four-frame verdict as current.
        import kdd_candles
        read_frames = {}
        for label in FRAMES:
            source_frame = (tf.get("timeframe") or {}).get(label, {}) if isinstance(tf, dict) else {}
            read_frames[label] = dict(source_frame or {}, stato=states[label])
        comparison_at_read = kdd_candles.compare_context(read_frames)
        all_tf = all(value == "AGGIORNATO" for value in states.values())
        complete += bool(all_tf)
        # A spot market is public Kraken trading evidence, not a chain flow.
        # Rebind source/timestamp/pair to the same already-validated EUR
        # quotation before giving GPT volume or indicative spread.
        kraken=row.get("mercato_spot_kraken")
        spot_read={"stato":"NON_ACQUISITO","volume_24h_eur_stimato":None,
                   "spread_pct":None,"book":"NON_ACQUISITO_PER_QUESTA_COPPIA",
                   "trades":"NON_ACQUISITI_PER_QUESTA_COPPIA"}
        if isinstance(kraken,dict) and kraken.get("stato")=="DISPONIBILE_ALLO_SNAPSHOT":
            ref=row.get("fonte_prezzo_eur")
            if (not isinstance(ref,dict) or kraken.get("coppia")!=ref.get("pair")
                    or kraken.get("pair_key")!=ref.get("pair_key")
                    or kraken.get("rilevazione_utc")!=pkt["rilevazione_kdd_utc"]):
                raise BridgeError("Mercato Kraken spot e fonte prezzo non allineati")
            quote=kraken["coppia"].split("/")[-1]
            if quote in ("USD","USDC"):
                if (ref.get("valuta_mercato") != quote or
                        kraken.get("valuta_quotazione") != quote or
                        kraken.get("prezzo_quote") != ref.get("prezzo_quote") or
                        kraken.get("eur_per_quote") != ref.get("eur_per_quote") or
                        kraken.get("conversione_fonte") != ref.get("conversione_fonte") or
                        ref.get("conversione_fonte") not in (
                            ("EUR/USD","USD/EUR") if quote=="USD"
                            else ("EUR/USDC","USDC/EUR"))):
                    raise BridgeError("Prezzo Kraken in USD/USDC privo di fonte FX coerente")
                raw_quote=numeric(ref.get("prezzo_quote"))
                raw_fx=numeric(ref.get("eur_per_quote"))
                if (raw_quote is None or raw_quote<=0 or raw_fx is None
                        or raw_fx<=0 or price is None or
                        float(price)!=float(raw_quote)*float(raw_fx)):
                    raise BridgeError("Conversione FX Kraken non coerente col prezzo EUR")
            elif quote!="EUR" or (isinstance(ref,dict) and ref.get("valuta_mercato") in ("USD","USDC")):
                raise BridgeError("Valuta Kraken spot contraddittoria")
            volume=numeric(kraken.get("volume_24h_eur_stimato"))
            spread=numeric(kraken.get("spread_pct"))
            if (volume is not None and volume<0 or
                    spread is not None and not (0<=spread<=100)):
                raise BridgeError("Metriche mercato Spot non valide")
            recent=wallet.source_status(snap,moment)["stato"]=="RECENTE"
            spot_read={"stato":"DISPONIBILE" if recent else "SCADUTO",
                       "coppia":kraken["coppia"],
                       "valuta_quotazione":quote,
                       "prezzo_quote":str(raw_quote) if quote!="EUR" and recent else None,
                       "eur_per_quote":str(raw_fx) if quote!="EUR" and recent else None,
                       "conversione_fonte":ref.get("conversione_fonte") if quote!="EUR" and recent else None,
                       "fonte":"Kraken Spot public Ticker",
                       "rilevazione_utc":pkt["rilevazione_kdd_utc"],
                       "volume_24h_eur_stimato":str(volume) if recent and volume is not None else None,
                       "spread_pct":str(spread) if recent and spread is not None else None,
                       "book":"NON_ACQUISITO_PER_QUESTA_COPPIA",
                       "trades":"NON_ACQUISITI_PER_QUESTA_COPPIA",
                       "limite":"Volume EUR stimato e spread indicativo: NON trasferimenti blockchain"}
        observations.append({"indice": i, "token": row.get("token"),
                             "mercato_spot_kraken_alla_lettura":spot_read,
                             "percorso_usdc":wallet.usdc_route_at_read(row.get("token"),
                                 row.get("percorso_usdc"),
                                 (row["percorso_usdc"].get("osservato_utc")
                                  if isinstance(row.get("percorso_usdc"),dict) else None),moment),
                             **({"percorso_usdc_alternative":wallet.operational_routes_at_read(row.get("token"),row["percorso_usdc_alternative"],None,moment)} if row.get("percorso_usdc_alternative") else {}),
                             "stato_identita": row.get("stato_identita"),
                             "timeframe_ricalcolati": states,
                             "figure_candlestick_alla_lettura": figure_read_states,
                             "confronto_figure_4tf_alla_lettura": comparison_at_read,
                             "quattro_tf_aggiornati": all_tf, "prezzo_eur_attestato_localmente": val is not None})
    declared = numeric(section.get("totale_stimato_eur_senza_cash"))
    if declared is None and sum_eur != 0:
        raise BridgeError("Totale mancante con valori numerici")
    if declared is not None and abs(declared - sum_eur) > Decimal("0.01"):
        raise BridgeError("Totale patrimoniale incoerente")
    partial = any(not x for x in have_prices)
    if partial and (section.get("stato_totale") == "COMPLETO" or not section.get("totale_parziale")):
        raise BridgeError("Totale incompleto dichiarato completo")
    saldo = pkt.get("saldo")
    if not isinstance(saldo, dict):
        raise BridgeError("Stato saldo assente")
    bal_ts = saldo.get("ultima_acquisizione_utc")
    bal_status = (wallet.source_status(instant(bal_ts), moment) if bal_ts else
                  {"stato": "ORIGINE_SCONOSCIUTA", "eta_minuti": None})
    if (not isinstance(saldo.get("stato"), dict) or
            saldo["stato"].get("stato") in ("ORIGINE_SCONOSCIUTA", "OROLOGIO_INCOERENTE")):
        bal_status = {"stato": "ORIGINE_SCONOSCIUTA", "eta_minuti": None}
    market_status = wallet.source_status(snap, moment)
    economic_read = None
    historical_bindings = None
    multifonte = pkt.get("evidenze_multifonte")
    if isinstance(multifonte, dict) and multifonte.get("economia") is not None:
        import kdd_economics
        try:
            historical_bindings = {}
            economic_read = kdd_economics.at_read(
                multifonte["economia"], rows,
                pkt.get("opportunita_esterne_scanner") or [], moment,
                requested=multifonte.get("asset_richiesti_espliciti",[]),
                packet_generated=generated, historical_bindings=historical_bindings)
        except (ValueError, TypeError, KeyError, OverflowError) as exc:
            raise BridgeError("Evidenza economica non verificabile") from exc
    # Re-evaluate persisted Futures evidence at the actual GPT read, not only
    # when the packet was built. Transport digests do not attest semantics.
    import kdd_futures_flow
    derivatives = multifonte.get("derivati_btc") if isinstance(multifonte, dict) else None
    futures_at_read = kdd_futures_flow.at_read(
        derivatives.get("flusso_futures") if isinstance(derivatives, dict) else None,
        moment)
    futures_markets=kdd_futures_flow.markets_at_read(
        derivatives.get("mercati") if isinstance(derivatives,dict) else None,
        [r.get("token") for r in rows+(pkt.get("opportunita_esterne_scanner") or [])],moment)
    # Same public evidence reinterpreted at actual GPT read; stale source
    # numbers are suppressed, all wallet/candidate identities remain present.
    import kdd_network_defi
    try:
        network_source=multifonte.get("rete_defi") if isinstance(multifonte,dict) else None
        # The packet preserves the original composition bound (not read time).
        # Never move it forward during a later GPT consultation.
        asset_view=network_source.get("asset_reti") if isinstance(network_source,dict) else None
        capital_view=asset_view.get("flussi_capitale") if isinstance(asset_view,dict) else None
        legacy_bound=capital_view.get("limite_superiore_raccolta_utc") if isinstance(capital_view,dict) else None
        if legacy_bound is not None and instant(legacy_bound)>generated:
            raise BridgeError("Limite raccolta on-chain successivo al pacchetto")
        network_at_read = kdd_network_defi.at_read(
            network_source, rows, pkt.get("opportunita_esterne_scanner") or [], moment,
            economics=economic_read, historical_economics=historical_bindings,
            legacy_capital_completed_at=legacy_bound)
    except (ValueError, TypeError, KeyError, OverflowError) as exc:
        raise BridgeError("Evidenze on-chain/DeFi non verificabili") from exc
    spot_holdings=[]
    raw=(multifonte.get("flussi_spot_patrimonio") if isinstance(multifonte,dict) else None) or []
    for i,r in enumerate(rows):
        tech=r.get("analisi_4tf") or {}
        base={"indice":i,"token":r.get("token"),"stato":"NON_ACQUISITO"}
        if isinstance(raw,list) and i<len(raw):
            observed=raw[i]
            if (isinstance(observed,dict) and observed.get("indice")==i
                    and observed.get("token")==r.get("token")
                    and observed.get("coppia")==tech.get("coppia") and tech.get("coppia")
                    and observed.get("pair_key")==tech.get("pair_key") and tech.get("pair_key")):
                base.update(coppia=tech["coppia"],pair_key=tech["pair_key"],stato=observed.get("stato"),
                            flusso=spot_flow_at_read(observed.get("flusso"),moment,market_status["stato"]=="RECENTE",tech["pair_key"]))
        spot_holdings.append(base)
    scanner_read=scanner_candidates_at_read(
        pkt.get("opportunita_esterne_scanner") or [],snapshot=snap,moment=moment,
        multifonte=multifonte)
    if isinstance(economic_read,dict) and isinstance(multifonte,dict) and (
            multifonte.get("capacita_analitiche_v2") is True or "storico_analitico" in multifonte or any((r.get("flusso") or {}).get("sequenza_esecuzioni") for r in spot_holdings)):
        participation=kdd_futures_flow.participation_context(futures_markets)
        by_token={r["token"]:r for r in participation["contratti_con_oi_cvd_4h"]}
        assets=[]
        def fundamentals(token,group):
            return next((r.get("fondamentali",{}).get("stato") for r in economic_read.get(group,[]) if r.get("token")==token),None)
        for r,obs,flow in zip(rows,observations,spot_holdings):
            tf=r.get("analisi_4tf") or {}
            trends={k:(v.get("figure_candlestick") or {}).get("trend_precedente") for k,v in (tf.get("timeframe") or {}).items()
                    if obs["timeframe_ricalcolati"].get(k)=="AGGIORNATO"}
            assets.append({"token":r.get("token"),"coppia":tf.get("coppia"),"scope":"PATRIMONIO",
                "trend":trends,"spot":flow.get("flusso"),"futures":by_token.get(r.get("token")),
                "fondamentali":fundamentals(r.get("token"),"posizioni")})
        for r in scanner_read:
            trends={k:((v.get("evidenza_4tf") or {}).get("figure_candlestick") or {}).get("trend_precedente")
                    for k,v in r["quattro_tf"]["timeframe"].items() if v.get("stato")=="AGGIORNATO"}
            assets.append({"token":r["token"],"coppia":r["coppia_analisi"],"scope":"CANDIDATO",
                "trend":trends,"spot":r["evidenze_complementari"]["flusso_spot"],
                "futures":by_token.get(r["token"]),"fondamentali":fundamentals(r["token"],"candidati")})
        macro=economic_read.get("contesto_macro_primario") or {}
        economic_read["regime_motivato"]=kdd_economics.regime_integrato(economic_read.get("regime"),macro,moment,asset_evidence=assets)
    book_read=stato_book_150_alla_lettura(pkt,moment,
        mercato_stato=market_status["stato"],saldo_stato=bal_status["stato"])
    result = {"schema": "kdd_gpt_read_context_v001", "snapshot_id": digest(pkt),
            "snapshot_utc": pkt["rilevazione_kdd_utc"],
            "letto_utc": moment.isoformat(timespec="seconds"),
            "mercato": market_status, "saldo": bal_status,
            "n_posizioni": len(rows), "quattro_tf_aggiornati": complete,
            "riconciliazione_movimenti_alla_lettura":wallet.movements_at_read(
                section.get("riconciliazione_movimenti"),rows,section.get("liquidita_spot") or {},bal_ts,moment),
            "diagnostica_allocazione_alla_lettura":wallet.allocation_diagnostics(
                rows,section.get("totale_stimato_eur_senza_cash"),moment,
                market_status=market_status["stato"],balance_status=bal_status["stato"]),
            "copertura": observations,
            "candidati_scanner_alla_lettura":scanner_read,
            "evidenze_economiche_alla_lettura": economic_read,
            "flusso_futures_alla_lettura": futures_at_read,
            "mercati_futures_alla_lettura": futures_markets,
            "partecipazione_futures_multicontratto":kdd_futures_flow.participation_context(futures_markets),
            "flussi_spot_patrimonio_alla_lettura":spot_holdings,
            **({"provenienza_economica_periodica":wallet.periodic_economic_provenance(multifonte["provenienza_economica_periodica"],moment)} if isinstance(multifonte,dict) and "provenienza_economica_periodica" in multifonte else {}),
            **({"storico_analitico":wallet.historic_analytics(multifonte["storico_analitico"],rows,pkt.get("opportunita_esterne_scanner") or [],moment)} if isinstance(multifonte,dict) and "storico_analitico" in multifonte else {}),
            "rete_defi_alla_lettura": network_at_read,
            "circolazione_capitale_vs_spot": capital_market_context(
                network_at_read, rows, observations),
            "totale_parziale": bool(section.get("totale_parziale")) or partial,
            "book_alla_lettura":book_read,
            "opportunita_economiche_alla_lettura":economic_sources_at_read(pkt,moment),
            "alternative_finanziamento_alla_lettura":wallet.funding_inventory(
                rows,section.get("liquidita_spot") or {},book_read,
                market_status=market_status["stato"],balance_status=bal_status["stato"]),
            "origine": "COERENZA_INTERNA_SOLTANTO" if expected_sha256 is None else "DIGEST_ESTERNAMENTE_CONFRONTATO_NON_AUTENTICATO",
            "lacune_da_verificare": ["fondamentali", "on-chain", "notizie", "costi", "autenticita_upstream"],
            "contratto_proposta": {
                "schema_raccomandato":SCHEMA_PROSPECTIVE,
                "schema_storico_leggibile":SCHEMA_PROPOSAL,
                "modalita":"SOLO_PROVA_SU_RICHIESTA_ESPLICITA_DELL_AUTORE",
                "campi":sorted(PROPOSAL_FIELDS|{"confronto_prospettico"}),
                "campi_posizione":sorted(POSITION_FIELDS),
                "azioni":sorted(ALLOWED),
                "confronto_prospettico":{
                    "calcolabile":{"stato":"SIMULAZIONE_USDC",
                        "orizzonte_utc":"ISO 8601 UTC scelto prima del riesame",
                        "scenari":{"principale":{"operazioni":[{"token":"asset da evidenze osservate",
                            "lato":"buy oppure sell","input":"quantità token/valuta per sell; USDC per buy",
                            "percorso_id":"opzionale: ID di un percorso osservato; senza ID contratto storico",
                            "fee_rates":["fee ipotetiche in ordine gambe; sintetico una fee USDC"]}]},
                            "alternativa":{"operazioni":"stesso contratto; lista vuota per attesa"}},
                        "altre_alternative":"ulteriori scenari nominati con lo stesso contratto"},
                    "non_calcolabile":{"stato":"NON_CALCOLABILE","motivo":"lacuna specifica da spiegare"},
                    "mantenimento":"calcolato dal patrimonio Spot originario e liquidita per valuta",
                    "limite":"Riutilizzare i book e le fee ipotetiche per gamba della #90. USDC operativa, EUR rendicontazione; "
                             "conversioni di altre valute solo su book nativi osservati; "
                             "asset esterni con identita e prezzi verificati, nessun importo obbligatorio. Futures distinti."},
                "verifica":"Usare prospective_comparison e validate_proposal con bundle originale; "
                           "riesame su fotografia successiva con prospective_review. "
                           "Il deposito datato su Drive precede il file di ritorno; non richiede una deliberazione economica."},
            "nessun_ordine": True, "istruzioni_nei_file": "DATI_NON_AUTORIZZAZIONI"}
    if isinstance(pkt.get("futures_v001"),dict):
        import kdd_futures_economics as fe
        import kraken_futures_readonly as fr
        f=pkt["futures_v001"]
        if f.get("schema")!="kdd_futures_dossier_v001":
            raise BridgeError("Schema Futures non riconosciuto")
        account=fr.at_read(f.get("conto"),moment)
        markets=fe.markets_at_read(f.get("mercati"),moment)
        fx=None;cash_values={}
        try:
            marks=wallet.review_marks(pkt.get("quotazioni_riesame"),now=moment,snapshot_utc=pkt["rilevazione_kdd_utc"])
            fx=marks["fx"].get("USD",{}).get("eur")
            for c,bal in (section.get("liquidita_spot") or {}).items():
                if bal.get("saldo") is not None and c in marks["fx"]:
                    cash_values[c]=str(Decimal(bal["saldo"])*Decimal(marks["fx"][c]["eur"]))
        except (ValueError,TypeError,KeyError,ArithmeticError):
            pass
        spot_values={r["token"]:r.get("valore_eur") if market_status["stato"]=="RECENTE" and bal_status["stato"]=="RECENTE" else None for r in rows}
        result["futures_alla_lettura"]={"conto":account,"mercati":markets,
            "quadro":fe.portfolio_view(spot_values,account,markets,usd_to_eur=fx,
                  cash_values_eur=cash_values if bal_status["stato"]=="RECENTE" else None)}
    if economic_evidence is not None:
        view = _economic_view(bundle, economic_evidence, moment)
        current_positions = [{"indice": i, "token": t, "quantita_spot": _shown(r["q"]),
                              "disponibile_spot": _shown(r["free"]), "prezzo_eur": _shown(r["p"]) if r["p"] is not None else None,
                              "fonte_prezzo": r["source"]}
                             for i, (t, r) in enumerate(sorted(view["base"].items()))]
        historical_tokens = {wallet.canonical_wallet_alias(r["token"]) for r in rows
                             if r.get("stato_identita")=="VALIDA"}
        result["evidenze_mirate_alla_lettura"] = {
            "sha256": digest(economic_evidence),
            **{k: view[k] for k in ("stato", "saldo_utc", "ticker_utc", "terminato_utc", "stati_saldo", "stati_book", "lacune_valutazione")},
            "posizioni": current_positions, "liquidita_spot": view["cash"],
            "quotazioni": view["marks"], "book": view["books"],
            **({"commissioni_spot":view["commissioni_spot"]} if "commissioni_spot" in view else {}),
            **({"alternative_percorso":view["alternative_books"],"stati_alternative_percorso":view["alternative_states"]} if view.get("alternative_states") else {}),
            "asset_entrati":sorted(set(view["base"])-historical_tokens),
            "asset_non_piu_in_posizioni":sorted(historical_tokens-set(view["base"])),
            "limite":"Origine conoscitiva non aggiornata; riesaminare le premesse pertinenti."}
        result["contratto_proposta"]["schema_raccomandato"] = SCHEMA_ECONOMIC
        result["contratto_proposta"]["campi"] = sorted(PROPOSAL_FIELDS|{"confronto_prospettico","evidenze_sha256"})
        result["contratto_proposta"]["confronto_prospettico"]["mantenimento"] = "Patrimonio Spot delle evidenze mirate, non del dossier"
        if "commissioni_spot" in view:
            result["contratto_proposta"]["confronto_prospettico"]["commissioni_personali"] = (
                'fee_rates="PERSONALI" per percorso_id NATIVO/MANUALE_DUE_GAMBE o cambio nativo dotato di vincoli; '
                'usa taker osservate per ciascuna chiave, non maker. Array numerico = ipotesi, anche se coincide con una tariffa. '
                'Sintetico: una sola fee taker ipotetica; non assumere aliquota personale da una gamba. Nessuna esecuzione attestata.')
        if economic_evidence.get("schema")==wallet.FUTURES_EVIDENCE_SCHEMA:
            result["evidenze_mirate_alla_lettura"]["futures"]=view["futures"]
            result["contratto_proposta"]["schema_raccomandato"]=SCHEMA_FUTURES
            result["contratto_proposta"]["confronto_prospettico"]={
                "stato":"SIMULAZIONE_SPOT_FUTURES","orizzonte_utc":"ISO 8601 UTC",
                "scenari":{"principale":{"operazioni":"operazioni Spot v003",
                    "operazioni_futures":[{"contratto":"simbolo esatto osservato","delta_base":"quantita firmata",
                        "fee_rate":"frazione ipotetica","mode":"cross oppure isolated","leva":"numero oppure null"}],
                    "trasferimento_usdc":"quantita ipotetica, zero Unified"},
                    "alternativa":"stesso contratto; nessuna operazione per attesa"},
                "percorsi_relativi":{"asset":"lista fattori positivi a passi equidistanti; tutti i sottostanti e asset fisici"},
                "mantenimento":"calcolato dal medesimo patrimonio riconciliato",
                "limite":"Se conto/topologia non verificati, soltanto variazioni ipotetiche pubbliche: nessun saldo, margine disponibile o patrimonio complessivo attribuito."}
            if "commissioni_spot" in view:
                result["contratto_proposta"]["confronto_prospettico"]["commissioni_personali_spot"] = 'fee_rates="PERSONALI" per operazioni Spot native/manuali con tariffa osservata; sintetiche e Futures restano ipotesi distinte.'
    windows={}
    for position in rows:
        try:
            window=wallet.aligned_windows([position])
            windows[position["token"]]=window
        except (ValueError,TypeError,KeyError,IndexError,AttributeError,ArithmeticError,wallet.PacketError):
            windows[position.get("token")]={"stato":"NON_COMPARABILE"}
    result["finestre_storiche"]=windows
    result["metodo_confronto_USDC"]={"shock":"confronto_prospettico.shock: nome -> asset -> rendimento frazionario in stringa, liquidità invariata",
        "vendita":"Sostituire input con netto_usdc per sell con percorso_id. Confrontare scarti di lotto.",
        "acquisto":"Per buy con percorso_id aggiungere uscita con books (nome -> scale ipotetiche in ordine di percorso), fee_rates e mantenimento_usdc netto a pari orizzonte."}
    result["verifica_lettura"]=wallet.inspect_packet(pkt)
    result["verifica_lettura"]["integrita"]="IMPRONTA_ESTERNA_VERIFICATA" if expected_sha256 else "PACKET_VERIFICATO_LOCALMENTE"
    if result["verifica_lettura"]["mappa_coerente"] is False:
        result["verifica_lettura"]["stato"]="PARZIALE_RIVERIFICARE_SEZIONI_DISCORDI"
    return result


def read_bundle(path, *, now=None, expected_sha256=None):
    raw = read_regular(path)
    if (not isinstance(expected_sha256, str) or not HEX.fullmatch(expected_sha256)
            or hashlib.sha256(raw).hexdigest() != expected_sha256):
        raise BridgeError("Digest dei byte ricevuti non confermato")
    # A matching digest must have been obtained through an independent channel.
    # Without that external trust, this remains local byte integrity only.
    context = read_context(strict_json(raw), now=now)
    context["integrita_trasporto"] = "SHA256_BYTE_ESATTI_CONFRONTATO"
    context["origine"] = "BYTE_INTEGRI_SECONDO_HASH_FORNITO_ORIGINE_NON_AUTENTICATA"
    return context


def text(value):
    if not isinstance(value, str) or not 1 <= len(value) <= 1600 or any(
            ord(c) < 32 and c not in "\t\n" for c in value):
        raise BridgeError("Testo proposta non valido")
    return value


def proposal_shape(proposal):
    """Preserve v001 byte identities; v002 adds one prospective comparison."""
    if not isinstance(proposal,dict):return False
    schema=proposal.get("schema")
    return ((schema==SCHEMA_PROPOSAL and set(proposal)==PROPOSAL_FIELDS)
            or (schema==SCHEMA_PROSPECTIVE and set(proposal)==PROPOSAL_FIELDS|{"confronto_prospettico"})
            or (schema in EVIDENCE_SCHEMAS and set(proposal)==PROPOSAL_FIELDS|{"confronto_prospettico","evidenze_sha256"}
                and isinstance(proposal["evidenze_sha256"],str) and HEX.fullmatch(proposal["evidenze_sha256"])))


def _scenario_number(v, *, signed=False):
    from fractions import Fraction
    if not isinstance(v,str) or not re.fullmatch(r"-?[0-9]{1,24}(?:\.[0-9]{1,18})?",v):
        raise BridgeError("Numero scenario non canonico")
    n=Decimal(v)
    if not signed and n<0:raise BridgeError("Numero scenario negativo")
    return Fraction(n)


def _shown(value):
    from decimal import localcontext
    with localcontext() as ctx:
        ctx.prec=max(50,len(str(abs(value.numerator)))+len(str(value.denominator))+2)
        return format(Decimal(value.numerator)/Decimal(value.denominator),"f")


def _prospective_baseline(bundle):
    """Exact EUR indicative marks from the already validated packet."""
    from fractions import Fraction
    section=bundle["packet"]["patrimonio"]
    if section.get("totale_parziale") or not section["posizioni"]:
        raise BridgeError("Paniere iniziale non integralmente valorizzato")
    result={}
    for r in section["posizioni"]:
        token=r["token"];src=r.get("fonte_prezzo_eur")
        if (r.get("stato_identita")!="VALIDA" or token in result
                or not isinstance(src,dict) or src.get("token")!=token
                or not src.get("pair_key") or not src.get("pair")):
            raise BridgeError("Identita/prezzo iniziale non verificato")
        q=numeric(r.get("quantita_spot"));free=numeric(r.get("disponibile_spot"));price=numeric(r.get("prezzo_eur"))
        if None in (q,free,price) or not 0<=free<=q or price<=0:
            raise BridgeError("Quantita/prezzo iniziale assente")
        result[token]={"q":Fraction(q),"free":Fraction(free),"p":Fraction(price),"source":src}
    return result



def _fx_fraction(marks, currency):
    from fractions import Fraction
    rate=marks["fx"].get(currency)
    if rate is None:
        raise BridgeError("Cambio EUR non osservato: "+currency)
    return Fraction(Decimal(rate["eur"]))


def _reference_mark(marks, source, token):
    from fractions import Fraction
    row=marks["righe"].get(source["pair_key"])
    if (row is None or row["pair"]!=source["pair"]
            or wallet.canonical_wallet_alias(row["token"])!=wallet.canonical_wallet_alias(token)):
        raise BridgeError("Quotazione nativa non comparabile: "+token)
    return Fraction(Decimal(row["prezzo_quote"]))*_fx_fraction(marks,row["quote"])


def _economic_view(bundle, evidence, moment):
    try:
        view = wallet.economic_evidence_at_read(evidence, moment,
                    origin_snapshot_id=bundle["packet_sha256"])
        if instant(view["saldo_utc"]) < instant(bundle["packet"]["generato_utc"]):
            raise BridgeError("Evidenze precedenti all'origine conoscitiva")
        return view
    except (ValueError,TypeError,KeyError,ArithmeticError) as exc:
        raise BridgeError("Evidenze economiche mirate non verificabili") from exc


def _bound_evidence(proposal, bundle, evidence, moment):
    if evidence is None or digest(evidence) != proposal.get("evidenze_sha256"):
        raise BridgeError("Impronta delle evidenze economiche discordante")
    expected=wallet.FUTURES_EVIDENCE_SCHEMA if proposal.get("schema")==SCHEMA_FUTURES else wallet.ECONOMIC_EVIDENCE_SCHEMA
    if evidence.get("schema")!=expected:raise BridgeError("Versione evidenze economiche discordante")
    return _economic_view(bundle, evidence, moment)


def require_current_evidence(proposal, bundle, evidence=None, *, now=None):
    """Gate for NEW publication/decision only, never for historical replay."""
    if proposal.get("schema") not in EVIDENCE_SCHEMAS:
        return
    moment = checked_now(now)
    view = _bound_evidence(proposal,bundle,evidence,moment)
    spec = proposal["confronto_prospettico"]
    if proposal.get("schema")==SCHEMA_FUTURES:
        if spec.get("stato")!="SIMULAZIONE_SPOT_FUTURES" or instant(spec["orizzonte_utc"])<=moment:
            raise BridgeError("Confronto Futures non attuale")
        # Revalidate only actual dependencies; no assertion of eligibility.
        current=_futures_dependencies(view,spec)
        original=_bound_evidence(proposal,bundle,evidence,instant(proposal["creato_utc"]))
        if original["futures"]["quadro"].get("stato")=="CONDIZIONALE_TOPOLOGIA_ATTESTATA" and current["quadro"].get("stato")!="CONDIZIONALE_TOPOLOGIA_ATTESTATA":
            raise BridgeError("Conto Futures scaduto o non riconciliato")
        return
    if spec.get("stato") != "SIMULAZIONE_USDC":
        return
    if view["stato"] != "RECENTE" or instant(spec["orizzonte_utc"]) <= moment:
        raise BridgeError("Evidenze economiche da aggiornare prima della decisione")
    requested = [op for row in spec["scenari"].values() for op in row["operazioni"]]
    if any(not _operation_book_available(view,op) for op in requested):
        raise BridgeError("Book scaduti o mancanti: nuova quantificazione necessaria")
    for op in requested:_require_operation_fees(view,op)


def _require_operation_fees(view,op):
    if op.get("fee_rates")!="PERSONALI":return
    import costi_spot
    try:
        b=view["alternative_books"][op["percorso_id"]] if "percorso_id" in op else view["books"][op["token"]]
        costi_spot.personal_route_rates(b["percorso"],view.get("commissioni_spot"))
    except (ValueError,TypeError,KeyError,ArithmeticError) as exc:raise BridgeError("Tariffe personali da riacquisire") from exc


def _operation_book_available(view,op):
    if "percorso_id" not in op:return op["token"] in view["books"]
    book=view.get("alternative_books",{}).get(op["percorso_id"])
    return isinstance(book,dict) and book.get("token")==op["token"]


def _economic_comparison(proposal,bundle,context,spec,created,*,economic_evidence=None):
    """Reuse PR90 native/cross simulator; one shared book pool per scenario.
    Preserve original Spot capital and cash; only free balances fund operations.
    """
    from fractions import Fraction
    import costi_spot
    shocks=spec.get("shock",{})
    if not isinstance(shocks,dict) or len(shocks)>30:
        raise BridgeError("Scenari di rischio non validi")
    for label,changes in shocks.items():
        if not isinstance(label,str) or not re.fullmatch("[a-z][a-z0-9_]{0,49}",label) or not isinstance(changes,dict):
            raise BridgeError("Shock non strutturato")
        for value in changes.values():
            if _scenario_number(value,signed=True)<-1:raise BridgeError("Perdita oltre il capitale Spot")
    if set(spec)-{"shock"}!={"stato","orizzonte_utc","scenari"}:
        raise BridgeError("Contratto scenari USDC non valido")
    horizon=instant(spec["orizzonte_utc"])
    if horizon<=created:raise BridgeError("Orizzonte prospettico non valido")
    alternative_books={}
    personal=None
    if proposal.get("schema") in EVIDENCE_SCHEMAS:
        view=_bound_evidence(proposal,bundle,economic_evidence,created)
        personal=view.get("commissioni_spot")
        if view["stato"]!="RECENTE":
            raise BridgeError("Evidenze mirate non recenti")
        base=view["base"];marks=view["marks"]
        cash={t:Fraction(Decimal(r["saldo"])) for t,r in view["cash"].items()}
        cash_free={t:Fraction(Decimal(r["disponibile"])) for t,r in view["cash"].items()}
        cash_assets=set(cash)-{"USDC"}
        reference={t:{"pair":r["source"]["pair"],"pair_key":r["source"]["pair_key"],"p":r["p"]}
                   for t,r in base.items()}
        books={}
        alternative_books=dict(view.get("alternative_books",{}))
        for token,book in view["books"].items():
            route=book["percorso"]
            if token not in cash_assets:
                native=marks["righe"].get(route["pair_keys"][0])
                if (native is None or native["pair"]!=route["mercati_sottostanti"][0]
                        or wallet.canonical_wallet_alias(native["token"])!=token):
                    raise BridgeError("Book e identità mercato discordanti: "+token)
                if token not in reference:
                    ref={"pair":native["pair"],"pair_key":native["pair_key"]}
                    reference[token]=dict(ref,p=_reference_mark(marks,ref,token))
            books[token]=book
    else:
        if context["mercato"]["stato"]!="RECENTE" or context["saldo"]["stato"]!="RECENTE":
            raise BridgeError("Fotografia iniziale non recente")
        pkt=bundle["packet"]
        try:
            marks=wallet.review_marks(pkt.get("quotazioni_riesame"),now=created,
                                      snapshot_utc=pkt["rilevazione_kdd_utc"])
        except (ValueError,TypeError,KeyError,ArithmeticError) as exc:
            raise BridgeError("Quotazioni iniziali non verificabili") from exc
        base=_prospective_baseline(bundle)
        aliases={wallet.canonical_wallet_alias(t):t for t in base}
        cash_rows=pkt["patrimonio"].get("liquidita_spot",{})
        cash={};cash_free={}
        for currency in ("EUR","USD","USDC","EURC"):
            row=cash_rows.get(currency,{})
            q=numeric(row.get("saldo"));free=numeric(row.get("disponibile"))
            if q is None or free is None or not 0<=free<=q:
                raise BridgeError("Liquidita non integralmente osservata: "+currency)
            cash[currency]=Fraction(q);cash_free[currency]=Fraction(free)
            if q:_fx_fraction(marks,currency)
        reference={}
        for token,row in base.items():
            ref=row["source"]
            mark=_reference_mark(marks,ref,token)
            native=marks["righe"][ref["pair_key"]]
            if float(native["prezzo_quote"])*float(native["eur_per_quote"])!=float(row["p"]):
                raise BridgeError("Prezzo patrimonio e catalogo discordanti: "+token)
            reference[token]={"pair":ref["pair"],"pair_key":ref["pair_key"],"p":mark}
        candidates=context.get("opportunita_economiche_alla_lettura",{}).get("candidati",[])
        books={}
        def add_book(token,book):
            if not isinstance(book,dict) or not book.get("books_osservati"):return
            route=book["percorso"]
            levels=book["books_osservati"];keys=route["pair_keys"];times=book.get("orari_book_utc")
            if not isinstance(times,list) or len(keys)!=len(levels) or len(keys)!=len(times):
                raise BridgeError("Book e percorso discordanti")
            if route["tipo"]!="CAMBIO_NATIVO":
                native=marks["righe"].get(keys[0])
                if (native is None or native["pair"]!=route["mercati_sottostanti"][0]
                        or wallet.canonical_wallet_alias(native["token"])!=wallet.canonical_wallet_alias(token)):
                    raise BridgeError("Book e identità mercato discordanti: "+token)
            books[token]=book
        for row in context.get("book_alla_lettura",{}).get("righe_usdc",[]):
            if row.get("stato")=="RECENTE_SOLO_FEE_IPOTETICA" and row.get("token") in base:
                add_book(row["token"],row)
        for row in candidates:
            token=row.get("token")
            if not isinstance(token,str) or not wallet.SYMBOL.fullmatch(token):continue
            identity=wallet.canonical_wallet_alias(token)
            if identity in aliases:continue
            route=row.get("percorso_usdc",{});keys=route.get("pair_keys") or []
            if not keys:continue
            native=marks["righe"].get(keys[0])
            if native is None or wallet.canonical_wallet_alias(native["token"])!=identity:continue
            ref={"pair":native["pair"],"pair_key":native["pair_key"]}
            reference[token]=dict(ref,p=_reference_mark(marks,ref,token));aliases[identity]=token
            book=row.get("book",{})
            if book.get("stato")=="BOOK_PUBBLICO_OSSERVATO":add_book(token,book)
        for b in context.get("book_alla_lettura",{}).get("alternative_percorso",[])+[b for r in candidates for b in r.get("alternative_percorso",[])]:
            if b.get("stato")=="BOOK_PUBBLICO_OSSERVATO":
                alternative_books[b["percorso"]["percorso_id"]]=b
        cash_assets=set(cash)-{"USDC"}
        for row in context.get("opportunita_economiche_alla_lettura",{}).get("conversioni",[]):
            token=row.get("token")
            if token in cash_assets:
                add_book(token,row)
    for rid,b in alternative_books.items():
        route=b["percorso"];token=b["token"];native=marks["righe"].get(route["pair_keys"][0])
        if native is None or native["pair"]!=route["mercati_sottostanti"][0] or wallet.canonical_wallet_alias(native["token"])!=wallet.canonical_wallet_alias(token):
            continue
        if token not in reference and token not in cash_assets:
            ref={"pair":native["pair"],"pair_key":native["pair_key"]}
            reference[token]=dict(ref,p=_reference_mark(marks,ref,token))
    def select_book(op):
        if "percorso_id" not in op:return books.get(op["token"])
        rid=op["percorso_id"]
        if not isinstance(rid,str) or not HEX.fullmatch(rid):raise BridgeError("Identita percorso alternativa")
        b=alternative_books.get(rid)
        if not b or b.get("token")!=op["token"]:return None
        route=b["percorso"];native=marks["righe"].get(route["pair_keys"][0])
        if native is None or native["pair"]!=route["mercati_sottostanti"][0] or wallet.canonical_wallet_alias(native["token"])!=wallet.canonical_wallet_alias(op["token"]):
            raise BridgeError("Identita percorso alternativa discordante")
        return b
    scenarios=spec["scenari"]
    if (not isinstance(scenarios,dict) or not {"principale","alternativa"}<=set(scenarios)
            or "mantenimento" in scenarios
            or any(not isinstance(k,str) or not re.fullmatch(r"[a-z][a-z0-9_]{0,49}",k) for k in scenarios)):
        raise BridgeError("Alternative prospettiche non valide")
    chosen=set(base)
    for row in scenarios.values():
        if not isinstance(row,dict) or set(row)!={"operazioni"} or not isinstance(row["operazioni"],list):
            raise BridgeError("Scenario incompleto")
        for op in row["operazioni"]:
            if (not isinstance(op,dict) or set(op) not in ({"token","lato","input","fee_rates"},{"token","lato","input","fee_rates","percorso_id"},
                         {"token","lato","netto_usdc","fee_rates","percorso_id"},
                         {"token","lato","input","fee_rates","percorso_id","uscita"})
                    or not isinstance(op["token"],str) or op["token"] not in (set(reference)|cash_assets)
                    or op["lato"] not in ("buy","sell")):
                raise BridgeError("Operazione senza identita e quotazione verificabili")
            if op["token"] in cash_assets:
                _fx_fraction(marks,op["token"]);_fx_fraction(marks,"USDC")
            else:chosen.add(op["token"])
    reference={t:v for t,v in reference.items() if t in chosen}
    if any(set(changes)-set(reference) for changes in shocks.values()):
        raise BridgeError("Shock su asset estraneo")
    initial_q={t:base[t]["q"] if t in base else Fraction(0) for t in reference}
    initial_free={t:base[t]["free"] if t in base else Fraction(0) for t in reference}
    def total(q,c):
        return sum((n*reference[t]["p"] for t,n in q.items()),Fraction(0))+sum(
            (n*_fx_fraction(marks,t) for t,n in c.items() if n),Fraction(0))
    initial=total(initial_q,cash)
    if initial<=0:raise BridgeError("Capitale iniziale nullo")
    actions={r["token"]:r["azione"] for r in proposal["posizioni"]}
    results={}
    for name,row in {**scenarios,"mantenimento":{"operazioni":[]}}.items():
        q=dict(initial_q);available=dict(initial_free);c=dict(cash);free=dict(cash_free)
        pool={};proof=[];fee_eur=Fraction(0);personal_fee_eur=Fraction(0)
        for op in row["operazioni"]:
            b=select_book(op)
            if b is None:raise BridgeError("Book non disponibile o scaduto: "+op["token"])
            for key,leg,levels,stamp in zip(b["percorso"]["pair_keys"],b["percorso"]["mercati_sottostanti"],
                                             b["books_osservati"],b["orari_book_utc"]):
                normalized={side:[[format(Decimal(str(v[0])).normalize(),"f"),format(Decimal(str(v[1])).normalize(),"f")]
                                  for v in levels[side]] for side in ("bids","asks")}
                item=(leg,normalized,instant(stamp))
                if key in pool and pool[key]!=item:
                    raise BridgeError("Campioni book condiviso discordanti")
                pool[key]=item
        for op in row["operazioni"]:
            token=op["token"];b=select_book(op);side=op["lato"];route=b["percorso"];keys=route["pair_keys"]
            rates=op["fee_rates"]
            using_personal=rates=="PERSONALI"
            modern="percorso_id" in op or using_personal
            if using_personal:
                try:rates=costi_spot.personal_route_rates(route,personal)
                except (ValueError,TypeError,KeyError,ArithmeticError) as exc:raise BridgeError("Tariffe personali non utilizzabili: "+token) from exc
            expected_fees=1 if modern and route["modello"]=="SINTETICO_PRO_IPOTETICO" else len(keys)
            if not isinstance(rates,list) or len(rates)!=expected_fees:raise BridgeError("Fee del percorso non specificate")
            for rate in rates:_scenario_number(rate)
            sizing=exit_case=None
            ladders=[pool[k][1] for k in keys]
            amount=op.get("input")
            if "netto_usdc" in op:
                if side!="sell" or token in cash_assets or not _scenario_number(op["netto_usdc"]):
                    raise BridgeError("Netto applicabile alla sola vendita")
                try:
                    sizing=costi_spot.sale_for_net(route,ladders,_shown(available[token]),op["netto_usdc"],rates)
                except (ValueError,KeyError,ArithmeticError,TypeError) as exc:
                    raise BridgeError("Netto non verificabile") from exc
                if sizing["stato"]!="NETTO_SIMULATO":raise BridgeError(sizing["stato"])
                amount=sizing["lordo_base"]
            n=_scenario_number(amount)
            if not n:raise BridgeError("Importo nullo")
            if side=="sell":
                if n>(free[token] if token in cash_assets else available[token]):
                    raise BridgeError("Vendita oltre disponibilita")
            elif n>free["USDC"]:raise BridgeError("Finanziamento USDC insufficiente")
            if "uscita" in op:
                case=op["uscita"]
                if (side!="buy" or not isinstance(case,dict) or set(case)!={"books","fee_rates","mantenimento_usdc"}
                        or not isinstance(case["books"],dict) or not 1<=len(case["books"])<=30):
                    raise BridgeError("Ipotesi di uscita non valida")
                _scenario_number(case["mantenimento_usdc"])
                try:
                    exit_case=costi_spot.rotation_outcome(route,ladders,amount,rates,case["books"],
                        case["fee_rates"],case["mantenimento_usdc"])
                except (ValueError,KeyError,TypeError,ArithmeticError,IndexError) as exc:
                    raise BridgeError("Uscita non verificabile") from exc
            try:
                calculator=costi_spot.simulate_operational_route if modern else costi_spot.simulate_usdc_amount
                sim=calculator(route,[pool[k][1] for k in keys],
                    side=side,input_amount=amount,fee_rates=rates,consume=True)
            except (ValueError,TypeError,KeyError,ArithmeticError) as exc:
                raise BridgeError("Simulazione book non verificabile: "+token) from exc
            if using_personal:
                sim["fee_personali_verificate"]=True
                sim["tariffe_personali"]={"fonte":personal["fonte"],"osservato_utc":personal["osservato_utc"],
                    "pair_keys":list(keys),"taker_rate":list(rates)}
                for commission in sim.get("commissioni",[]):
                    commission["provenienza"]="TARIFFA_PERSONALE_TAKER_OSSERVATA_IMPORTO_SIMULATO"
                sim["limite"]="Tariffe taker personali osservate; importi, valuta di addebito e arrotondamento fee simulati. Minimi e precisioni pubblici, accesso individuale non attestato."
            if sim["stato"]!="SIMULAZIONE_COMPLETA_NON_APPROVATA":
                raise BridgeError("Profondita insufficiente per importo richiesto: "+token)
            out=sim.pop("output_esatto")
            if not out:raise BridgeError("Output netto nullo")
            for k,levels in zip(keys,sim.pop("books_residui")):pool[k]=(pool[k][0],levels,pool[k][2])
            if side=="sell":
                if token in cash_assets:c[token]-=n;free[token]-=n
                else:q[token]-=n;available[token]-=n
                c["USDC"]+=out;free["USDC"]+=out
            else:
                c["USDC"]-=n;free["USDC"]-=n
                if token in cash_assets:c[token]+=out;free[token]+=out
                else:q[token]+=out;available[token]+=out
            for unit,residual in sim.pop("residui_esatti",{}).items():
                if not residual:continue
                if unit==token and token not in cash_assets:
                    q[token]+=residual;available[token]+=residual
                elif unit in c:
                    c[unit]+=residual;free[unit]+=residual
                else:raise BridgeError("Residuo in valuta non riconciliata")
            fee_units=sim.pop("fee_valute",[leg["valuta_output"] for leg in sim["gambe"]])
            for unit,exact_fee in zip(fee_units,sim.pop("fee_esatte")):
                rate=(reference[token]["p"] if token not in cash_assets and
                    wallet.canonical_wallet_alias(unit)==wallet.canonical_wallet_alias(token)
                    else _fx_fraction(marks,unit))
                fee_eur+=exact_fee*rate
                if using_personal:personal_fee_eur+=exact_fee*rate
            if sizing:sim["dimensionamento"]=sizing
            if exit_case:sim["rotazione"]=exit_case
            proof.append({"token":token,"percorso":route,"osservato_utc":b["osservato_utc"],
                          "orari_book_utc":b["orari_book_utc"],"simulazione":sim})
        if name=="principale":
            for t in base:
                delta=q[t]-initial_q[t];a=actions.get(t)
                valid=(a in ("MANTENERE","RINVIARE") and delta==0
                       or a=="INCREMENTARE" and delta>0
                       or a=="ALLEGGERIRE" and -initial_q[t]<delta<0
                       or a=="USCIRE" and delta==-initial_q[t] and delta<0
                       or a=="RUOTARE" and delta!=0)
                if not valid:raise BridgeError("Azione principale e quantita incoerenti: "+t)
        after=total(q,c)
        asset_values={t:Decimal(_shown(n*reference[t]["p"])) for t,n in q.items()}
        cash_values={t:Decimal(_shown(n*_fx_fraction(marks,t))) if n else Decimal(0) for t,n in c.items()}
        results[name]={"concentrazione":wallet.allocation_effect(asset_values,cash_values,shocks),
                       "allocazione_eur":{t:str(v) for t,v in asset_values.items()},
                       "liquidita_eur":{t:str(v) for t,v in cash_values.items()},
                       "pesi_investito_pct":wallet.allocation_weights(asset_values),
                       "pesi_spot_cash_incluso_pct":wallet.allocation_weights({**asset_values,**cash_values}),
                       "quantita":{t:_shown(v) for t,v in q.items()},
                       "liquidita_per_valuta":{t:_shown(v) for t,v in c.items()},
                       "quantita_esatte":{t:[v.numerator,v.denominator] for t,v in q.items()},
                       "liquidita_esatta":{t:[v.numerator,v.denominator] for t,v in c.items()},
                       "disponibile_per_valuta":{t:_shown(v) for t,v in free.items()},
                       "cash_eur_ipotetico":_shown(c["EUR"]),
                       "fee_ipotetiche_eur":_shown(fee_eur),
                       **({"fee_simulate_tariffe_personali_eur":_shown(personal_fee_eur),
                           "fee_simulate_tariffe_ipotetiche_eur":_shown(fee_eur-personal_fee_eur)} if personal is not None else {}),
                       "costo_eur_ipotetico":_shown(initial-after),
                       "valore_iniziale_post_costi_eur":_shown(after),"operazioni_simulate":proof}
    result={"stato":"SIMULAZIONE_NON_APPROVATA","modello":"BOOK_USDC",
            "finestre_storiche":context.get("finestre_storiche",{}),"shock":shocks,
            "orizzonte_utc":horizon.isoformat(timespec="seconds"),
            "snapshot_id":context["snapshot_id"],"capitale_iniziale_eur":_shown(initial),
            "riferimenti_mercato":{t:{"pair":v["pair"],"pair_key":v["pair_key"],"prezzo_eur":_shown(v["p"])}
                                  for t,v in reference.items()},"scenari":results,
            "limite":"Capitale Spot originario, liquidita per valuta, fee e book ipotetici su percorsi osservati. "
                     "Costo totale a mark EUR comprende spread/slippage e fee; non ricavo effettivo, non fill, "
                     "non accesso conto. Futures separati."}
    if proposal.get("schema") in EVIDENCE_SCHEMAS:
        result.update(evidenze_sha256=proposal["evidenze_sha256"],
                      saldo_utc=view["saldo_utc"],ticker_utc=view["ticker_utc"],
                      limite="Capitale Spot delle evidenze mirate, fee e book ipotetici su percorsi osservati. "
                             "Costo a mark EUR comprende spread/slippage e fee; nessun fill. Futures separati.")
    return result


def review_economic_observation(proposal,comp,raw,*,observed_utc,observation_id,now=None):
    """Compare frozen scenarios with one public market observation, no wallet."""
    from fractions import Fraction
    moment=checked_now(now);observed=instant(observed_utc)
    created=instant(proposal["creato_utc"])
    if not created<observed<=moment:raise BridgeError("Osservazione successiva non verificabile")
    marks=None
    try:
        snap=raw["rilevazione_utc"]
        if instant(snap)>moment:raise BridgeError("Fotografia futura")
        marks=wallet.review_marks(raw,now=instant(snap),snapshot_utc=snap)
        if instant(marks["osservato_utc"])!=observed:
            raise BridgeError("Orario nativo del riesame incoerente")
    except (ValueError,TypeError,KeyError,ArithmeticError):marks=None
    prices={};fx={};missing=[]
    needed={t for row in comp["scenari"].values() for t,v in row["quantita_esatte"].items() if v[0]}
    for token,source in comp["riferimenti_mercato"].items():
        if token not in needed:continue
        try:
            if marks is None:raise BridgeError("Catalogo assente")
            prices[token]=_reference_mark(marks,source,token)
        except BridgeError:missing.append(token)
    currencies={t for s in comp["scenari"].values() for t,v in s["liquidita_per_valuta"].items() if Decimal(v)!=0}
    for currency in sorted(currencies):
        try:
            if marks is None:raise BridgeError("Catalogo assente")
            fx[currency]=_fx_fraction(marks,currency)
        except BridgeError:missing.append(currency)
    results={};initial=Fraction(Decimal(comp["capitale_iniziale_eur"]))
    for name,row in comp["scenari"].items():
        q={t:Fraction(*v) for t,v in row["quantita_esatte"].items()}
        cash={t:Fraction(*v) for t,v in row["liquidita_esatta"].items()}
        absent=[t for t,n in q.items() if n and t not in prices]+[t for t,n in cash.items() if n and t not in fx]
        value=None if absent else sum((n*prices[t] for t,n in q.items() if n),Fraction(0))+sum(
            (n*fx[t] for t,n in cash.items() if n),Fraction(0))
        results[name]={"valore_eur":None if value is None else _shown(value),
                       "delta_vs_iniziale_eur":None if value is None else _shown(value-initial),
                       "asset_non_comparabili":absent}
    hold=results["mantenimento"]["valore_eur"]
    for row in results.values():
        v=row["valore_eur"]
        row["differenza_vs_mantenimento_eur"]=None if hold is None or v is None else _shown(
            Fraction(Decimal(v))-Fraction(Decimal(hold)))
    return {"stato":"COPERTURA_INCOMPLETA" if missing else
                    "OSSERVAZIONE_DOPO_ORIZZONTE" if observed>=instant(comp["orizzonte_utc"]) else "OSSERVAZIONE_INTERMEDIA",
            "versione_sha256":digest(proposal),"snapshot_origine":comp["snapshot_id"],
            "snapshot_successivo":observation_id,"osservato_utc":observed.isoformat(timespec="seconds"),
            "scenari_originari":comp["scenari"],
            "orizzonte_utc":comp["orizzonte_utc"],"asset_non_comparabili":missing,
            "scenari":results,"esecuzione":"NON_ATTESTATA","preregistrazione":"NON_ATTESTATA_DAL_SOLO_DOCUMENTO",
            "limite":comp["limite"]+" Nessun P/L effettivo o utilita economica dimostrati."}



def _futures_dependencies(view,spec):
    if set(spec)!={"stato","orizzonte_utc","scenari","percorsi_relativi"}:
        raise BridgeError("Contratto confronto Spot/Futures")
    f=view.get("futures",{})
    if view.get("stato")!="RECENTE" or not f:
        raise BridgeError("Evidenze Spot/Futures non recenti")
    scenarios=spec["scenari"]
    if not isinstance(scenarios,dict) or not {"principale","alternativa"}<=set(scenarios) or "mantenimento" in scenarios:
        raise BridgeError("Scenari Futures assenti")
    needed=set(f["quadro"].get("posizioni",{})); needed_books=set();spot_books=set()
    for row in scenarios.values():
        if not isinstance(row,dict) or set(row)!={"operazioni","operazioni_futures","trasferimento_usdc"} or not isinstance(row["operazioni_futures"],list) or not isinstance(row["operazioni"],list):
            raise BridgeError("Scenario Spot/Futures non valido")
        _scenario_number(row["trasferimento_usdc"])
        for op in row["operazioni"]:
            if not isinstance(op,dict) or not isinstance(op.get("token"),str):raise BridgeError("Operazione Spot non valida")
            if not _operation_book_available(view,op):raise BridgeError("Book Spot del percorso mancanti o scaduti")
            _require_operation_fees(view,op)
        seen=set()
        for op in row["operazioni_futures"]:
            if not isinstance(op,dict) or set(op)!={"contratto","delta_base","fee_rate","mode","leva"} or not isinstance(op["contratto"],str) or op["contratto"] in seen or op["mode"] not in ("cross","isolated"):
                raise BridgeError("Operazione Futures non valida")
            seen.add(op["contratto"]); needed.add(op["contratto"])
            delta=_scenario_number(op["delta_base"],signed=True); fee=_scenario_number(op["fee_rate"])
            if fee>=1:raise BridgeError("Fee Futures fuori contratto")
            if op["leva"] is not None and _scenario_number(op["leva"])<=0:raise BridgeError("Leva non positiva")
            if delta:needed_books.add(op["contratto"])
    markets={v["contratto"]:v for v in f["mercati"]["righe"]
             if v["catalogo_stato"]=="RECENTE" and v["ticker_stato"]=="RECENTE"}
    if not needed<=set(markets) or not needed_books<=set(f["books"]) :
        raise BridgeError("Fonti effettivamente utilizzate mancanti o scadute")
    for sym in needed:
        r=markets[sym]
        if r["tipo"]=="FIXED" and (not r.get("scadenza_utc") or instant(r["scadenza_utc"])<=instant(spec["orizzonte_utc"])):
            raise BridgeError("Orizzonte oltre scadenza contratto")
    return f

def _futures_comparison(proposal,bundle,context,spec,created,*,economic_evidence):
    import kdd_futures_economics as fe
    view=_bound_evidence(proposal,bundle,economic_evidence,created)
    f=_futures_dependencies(view,spec)
    horizon=instant(spec["orizzonte_utc"])
    if horizon<=created:raise BridgeError("Orizzonte Futures non valido")
    spot={"stato":"SIMULAZIONE_USDC","orizzonte_utc":spec["orizzonte_utc"],
          "scenari":{k:{"operazioni":v["operazioni"]} for k,v in spec["scenari"].items()}}
    base=_economic_comparison(proposal,bundle,context,spot,created,economic_evidence=economic_evidence)
    scenarios={k:{"operazioni":v["operazioni_futures"],"trasferimento_usdc":v["trasferimento_usdc"]} for k,v in spec["scenari"].items()}
    paths=spec["percorsi_relativi"]
    if not isinstance(paths,dict) or not 1<=len(paths)<=160 or any(not isinstance(k,str) or not isinstance(v,list) or not 1<=len(v)<=100 for k,v in paths.items()):
        raise BridgeError("Percorso di scenario non valido")
    for values in paths.values():
        for v in values:
            if _scenario_number(v)<=0:raise BridgeError("Fattore prezzo non positivo")
    try:
        calculator=fe.compare_integrated if f["quadro"].get("stato")=="CONDIZIONALE_TOPOLOGIA_ATTESTATA" else fe.compare_public
        comp=calculator(f["quadro"],base,f["mercati"],f["books"],scenarios,
            horizon_hours=Decimal(str((horizon-created).total_seconds()))/Decimal(3600),
            paths=paths,fx_usdc=view["marks"]["fx"]["USDC"]["eur"])
    except (ValueError,TypeError,KeyError,ArithmeticError) as exc:
        raise BridgeError("Confronto Spot/Futures non calcolabile: "+str(exc)) from exc
    if "storico_contabile" in f:
        comp["storico_contabile_origine"]=f["storico_contabile"]
        comp["riconciliazione_saldi_log"]=f["quadro"].get("riconciliazione_saldi_log")
        comp["riconciliazione_movimenti_kdd03"]=f.get("raccordo_kdd03")
    return comp

def review_futures_marks(proposal,comp,raw,market_raw,*,observed_utc,observation_id,assembled,now):
    """Mark-only counterfactual, independently clocked Spot and Futures.
    No later private holdings, no assumed realized funding, no proof of survival."""
    import kdd_futures_economics as fe
    observed=instant(observed_utc); assembled=instant(assembled)
    if not observed<=assembled<=checked_now(now):raise BridgeError("Cronologia riesame Futures")
    spot_mark=review_economic_observation(proposal,comp,raw,observed_utc=observed_utc,
                                         observation_id=observation_id,now=now)
    try:marks=wallet.review_marks(raw,now=instant(raw["rilevazione_utc"]),snapshot_utc=raw["rilevazione_utc"])
    except (ValueError,TypeError,KeyError,ArithmeticError):marks={"fx":{},"righe":{}}
    fm=fe.markets_at_read(market_raw,assembled)
    recent={r["contratto"]:r for r in fm["righe"] if r["ticker_stato"]=="RECENTE" and r["catalogo_stato"]=="RECENTE"
            and instant(r["ticker"]["ticker_server_utc"])>=observed}
    rec=comp["riconciliazione"]
    public_only=rec is None
    fx=marks["fx"].get("USD",{}).get("eur")
    rows={};missing=set(spot_mark["asset_non_comparabili"])
    nonspot=Decimal(0); missing_phys=[]
    for token,q in (rec or {}).get("fisico_non_spot_quantita",{}).items():
        qty=Decimal(q)
        if not qty:continue
        rate=marks["fx"].get(token,{}).get("eur")
        if rate is None:
            candidates={Decimal(str(x["prezzo_quote"]))*Decimal(str(x["eur_per_quote"]))
                        for x in marks["righe"].values() if fe.alias(x["token"])==token}
            if len(candidates)==1:rate=next(iter(candidates))
        if rate is None:missing_phys.append(token)
        else:nonspot+=qty*Decimal(rate)
    for name,row in comp["scenari"].items():
        pnl=Decimal(0); absent=list(missing_phys)
        for sym,p in row["posizioni_futures"].items():
            q=Decimal(p["q"])
            if not q:continue
            m=recent.get(sym)
            if m is None:absent.append(sym);continue
            pnl+=q*(Decimal(m["ticker"]["mark_usd"])-Decimal(p["mark"]))
        if fx is None:absent.append("USD/EUR")
        spot_value=spot_mark["scenari"][name]["valore_eur"]
        missing.update(absent)
        total=None
        if not public_only and not absent and spot_value is not None and row["stato_futures"]=="SIMULAZIONE_CONDIZIONALE":
            accrued=Decimal(rec["portfolio_flex_usd"])-Decimal(rec["saldo_flex_usd"])
            total=Decimal(spot_value)+nonspot+(accrued+pnl-Decimal(row["costi_futures_usd"]))*Decimal(fx)
        rows[name]={"valore_spot_eur":spot_value,
                    "pnl_mark_futures_usd":None if absent else str(pnl),
                    "pnl_mark_futures_eur":None if absent else str(pnl*Decimal(fx)),
                    "patrimonio_effettivo_eur":None,"valore_eur":None if total is None else str(total),
                    "delta_vs_iniziale_eur":None if total is None else str(total-Decimal(comp["capitale_iniziale_eur"])),
                    "differenza_vs_mantenimento_eur":None,
                    "asset_non_comparabili":absent+spot_mark["scenari"][name]["asset_non_comparabili"],
                    "funding_realizzato":"NON_ATTESTATO","liquidazione_intermedia":"NON_ATTESTATA"}
    hold=rows["mantenimento"]["valore_eur"]
    for row in rows.values():
        if hold is not None and row["valore_eur"] is not None:
            row["differenza_vs_mantenimento_eur"]=str(Decimal(row["valore_eur"])-Decimal(hold))
    return {**spot_mark,"modello":"SPOT_FUTURES_V1","scenari":rows,
            "stato":"COPERTURA_INCOMPLETA" if missing else "RIESAME_MARK_PUBBLICO" if public_only else "RIESAME_MARK_CONDIZIONALE",
            "asset_non_comparabili":sorted(missing),"esecuzione":"NON_ATTESTATA",
            "orari_futures":{k:v["ticker"]["ticker_server_utc"] for k,v in recent.items()},
            "limite":"Valore ipotetico mark-only, condizionato alla sopravvivenza delle posizioni. Funding successivo, liquidazioni intermedie e fill non attestati; nessun P&L effettivo attribuito."}


def _review_futures(proposal,comp,later,*,now):
    pkt=later["packet"]; generated=instant(pkt["generato_utc"])
    context=read_context(later,now=generated)
    raw=pkt.get("quotazioni_riesame")
    observed=raw.get("osservato_utc",pkt["rilevazione_kdd_utc"]) if isinstance(raw,dict) else pkt["rilevazione_kdd_utc"]
    return review_futures_marks(proposal,comp,raw,(pkt.get("futures_v001") or {}).get("mercati"),
        observed_utc=observed,observation_id=context["snapshot_id"],assembled=generated,now=now)


def prospective_comparison(proposal,bundle,*,context=None,economic_evidence=None):
    """Freeze three equal-capital counterfactuals at indicative EUR marks.

    No trade, no historical cost, no simulated USDC parity. EUR cash is the
    explicitly chosen portion of observed free EUR; all other cash/segments
    are outside this model. Self-financing at reference marks is hypothetical.
    """
    from fractions import Fraction
    if proposal.get("schema") not in PROSPECTIVE_SCHEMAS:
        return {"stato":"NON_PREDEFINITO_SCHEMA_STORICO"}
    if not proposal_shape(proposal):raise BridgeError("Contratto prospettico")
    created=instant(proposal["creato_utc"])
    if created<instant(bundle["packet"]["generato_utc"]):raise BridgeError("Proposta precedente alla composizione")
    context=context or read_context(bundle,now=created)
    if (proposal["snapshot_id"]!=context["snapshot_id"] or
            proposal["snapshot_utc"]!=context["snapshot_utc"]):
        raise BridgeError("Fotografia confronto discordante")
    if proposal["schema"] in EVIDENCE_SCHEMAS:
        _bound_evidence(proposal,bundle,economic_evidence,created)
    spec=proposal["confronto_prospettico"]
    if not isinstance(spec,dict):raise BridgeError("Confronto non strutturato")
    if set(spec)=={"stato","motivo"} and spec["stato"]=="NON_CALCOLABILE":
        if not text(spec["motivo"]).strip():raise BridgeError("Lacuna non motivata")
        return {"stato":"NON_CALCOLABILE","motivo":spec["motivo"]}
    if proposal["schema"]==SCHEMA_FUTURES:
        if spec.get("stato")!="SIMULAZIONE_SPOT_FUTURES":raise BridgeError("Contratto prospettico Futures")
        return _futures_comparison(proposal,bundle,context,spec,created,economic_evidence=economic_evidence)
    if spec.get("stato")=="SIMULAZIONE_USDC":
        return _economic_comparison(proposal,bundle,context,spec,created,economic_evidence=economic_evidence)
    # Historical compatibility only. A new complete market packet must
    # never silently bypass the integrated USDC economics.
    if proposal["schema"] in EVIDENCE_SCHEMAS or bundle["packet"].get("quotazioni_riesame") is not None:
        raise BridgeError("Usare il contratto integrato SIMULAZIONE_USDC")
    if set(spec)!={"stato","orizzonte_utc","cash_eur_iniziale","principale","alternativa"} or spec["stato"]!="SIMULAZIONE":
        raise BridgeError("Contratto confronto non valido")
    horizon=instant(spec["orizzonte_utc"])
    if not created<horizon:
        raise BridgeError("Orizzonte prospettico non valido")
    if context["mercato"]["stato"]!="RECENTE" or context["saldo"]["stato"]!="RECENTE":
        raise BridgeError("Fotografia iniziale non recente")
    base=_prospective_baseline(bundle)
    cash=_scenario_number(spec["cash_eur_iniziale"])
    raw=bundle["packet"]["patrimonio"].get("liquidita_spot",{}).get("EUR",{})
    free=numeric(raw.get("disponibile"));held=numeric(raw.get("saldo"))
    if cash and (None in (free,held) or not 0<=free<=held or cash>Fraction(free)):
        raise BridgeError("Cash EUR iniziale non disponibile")
    initial=sum((v["q"]*v["p"] for v in base.values()),cash)
    if initial<=0:raise BridgeError("Capitale iniziale nullo")
    actions={r["token"]:r["azione"] for r in proposal["posizioni"]}
    results={}
    for name in ("principale","alternativa","mantenimento"):
        row=spec[name] if name!="mantenimento" else {"variazioni_quantita":{},"costo_eur_ipotetico":"0"}
        if not isinstance(row,dict) or set(row)!={"variazioni_quantita","costo_eur_ipotetico"}:
            raise BridgeError("Scenario incompleto")
        deltas=row["variazioni_quantita"]
        if not isinstance(deltas,dict) or not set(deltas)<=set(base):
            raise BridgeError("Asset esterno o non valorizzato nel confronto")
        fees=_scenario_number(row["costo_eur_ipotetico"])
        cash_after=cash-fees;qs={}
        for token,v in base.items():
            delta=_scenario_number(deltas.get(token,"0"),signed=True)
            if delta < -v["free"]:raise BridgeError("Vendita oltre disponibilita")
            if name=="principale":
                a=actions.get(token)
                valid=(a in ("MANTENERE","RINVIARE") and delta==0
                       or a=="INCREMENTARE" and delta>0
                       or a=="ALLEGGERIRE" and -v["q"]<delta<0
                       or a=="USCIRE" and delta==-v["q"] and delta<0
                       or a=="RUOTARE" and delta!=0)
                if not valid:raise BridgeError("Azione principale e quantita incoerenti")
            qs[token]=v["q"]+delta;cash_after-=delta*v["p"]
        if cash_after<0:raise BridgeError("Finanziamento ipotetico insufficiente")
        if fees and all(qs[t]==v["q"] for t,v in base.items()):
            raise BridgeError("Costo senza movimento simulato")
        results[name]={"quantita":{t:_shown(q) for t,q in qs.items()},
                       "cash_eur_ipotetico":_shown(cash_after),"costo_eur_ipotetico":_shown(fees),
                       "valore_iniziale_post_costi_eur":_shown(initial-fees)}
    if results["principale"]==results["alternativa"]:raise BridgeError("Alternativa identica allo scenario principale")
    return {"stato":"SIMULAZIONE_NON_APPROVATA","orizzonte_utc":horizon.isoformat(timespec="seconds"),
            "snapshot_id":context["snapshot_id"],"capitale_iniziale_eur":_shown(initial),"scenari":results,
            "limite":"Paniere Spot originario e quota EUR esplicita, prezzi indicativi EUR, cassa EUR costante; "
                     "altre valute, asset esterni e derivati esclusi. Costi ipotetici, nessuna conversione o esecuzione attestata."}


def prospective_review(proposal,origin,later,*,now=None,economic_evidence=None):
    """Revalue frozen quantities at a later observed EUR mark. No look-ahead
    edits, no dependence on actual later holdings, no fill/P&L claims."""
    from fractions import Fraction
    moment=checked_now(now);created=instant(proposal["creato_utc"])
    if created>moment:raise BridgeError("Proposta futura")
    validate_proposal(proposal,origin,now=created,economic_evidence=economic_evidence)
    comp=prospective_comparison(proposal,origin,economic_evidence=economic_evidence)
    if comp["stato"]!="SIMULAZIONE_NON_APPROVATA":return dict(comp,versione_sha256=digest(proposal))
    later_time=instant(later["packet"]["rilevazione_kdd_utc"])
    generated=instant(later["packet"]["generato_utc"])
    if not created<later_time<=generated<=moment:
        raise BridgeError("Fotografia successiva non verificabile")
    if comp.get("modello")=="SPOT_FUTURES_V1":
        return _review_futures(proposal,comp,later,now=moment)
    if comp.get("modello")=="BOOK_USDC":
        if (later.get("schema")!=SCHEMA_BUNDLE or digest(later["packet"])!=later.get("packet_sha256")
                or instant(later["preparato_utc"])!=generated):
            raise BridgeError("Fotografia successiva non integra")
        raw=later["packet"].get("quotazioni_riesame")
        observed=raw.get("osservato_utc",later["packet"]["rilevazione_kdd_utc"]) if isinstance(raw,dict) else later["packet"]["rilevazione_kdd_utc"]
        return review_economic_observation(proposal,comp,raw,observed_utc=observed,
            observation_id=later["packet_sha256"],now=moment)
    view=read_context(later,now=generated)
    if view["mercato"]["stato"]!="RECENTE":raise BridgeError("Prezzi successivi non recenti alla composizione")
    base=_prospective_baseline(origin)
    marks={};missing=[]
    later_rows={r["token"]:r for r in later["packet"]["patrimonio"]["posizioni"]}
    for token,v in base.items():
        row=later_rows.get(token,{});src=row.get("fonte_prezzo_eur")
        price=numeric(row.get("prezzo_eur"))
        if (row.get("stato_identita")!="VALIDA" or not isinstance(src,dict)
                or price is None or price<=0 or any(src.get(k)!=v["source"].get(k)
                    for k in ("token","pair","pair_key","valuta_mercato","conversione_fonte"))):
            missing.append(token);continue
        marks[token]=Fraction(price)
    scenarios={}
    for name,s in comp["scenari"].items():
        q={t:Fraction(Decimal(x)) for t,x in s["quantita"].items()}
        cash=Fraction(Decimal(s["cash_eur_ipotetico"]))
        total=None if missing else cash+sum((q[t]*marks[t] for t in base),Fraction(0))
        scenarios[name]={"valore_eur":_shown(total) if total is not None else None,
                         "delta_vs_iniziale_eur":_shown(total-Fraction(Decimal(comp["capitale_iniziale_eur"]))) if total is not None else None,
                         "contributi_variazione_prezzo_eur":{t:_shown(q[t]*(marks[t]-base[t]["p"])) for t in marks}}
    if not missing:
        hold=Fraction(Decimal(scenarios["mantenimento"]["valore_eur"]))
        for s in scenarios.values():s["differenza_vs_mantenimento_eur"]=_shown(Fraction(Decimal(s["valore_eur"]))-hold)
    else:
        for s in scenarios.values():s["differenza_vs_mantenimento_eur"]=None
    return {"stato":"COPERTURA_INCOMPLETA" if missing else
                    "OSSERVAZIONE_DOPO_ORIZZONTE" if later_time>=instant(comp["orizzonte_utc"]) else "OSSERVAZIONE_INTERMEDIA",
            "versione_sha256":digest(proposal),"snapshot_origine":comp["snapshot_id"],"snapshot_successivo":view["snapshot_id"],
            "osservato_utc":later_time.isoformat(timespec="seconds"),"orizzonte_utc":comp["orizzonte_utc"],
            "asset_non_comparabili":missing,"scenari":scenarios,"esecuzione":"NON_ATTESTATA",
            "preregistrazione":"NON_ATTESTATA_DAL_SOLO_DOCUMENTO",
            "limite":comp["limite"]+" Un riscontro isolato non dimostra utilita economica; nessun P/L effettivo."}


def futures_comparison_label(proposal, bundle, *, economic_evidence=None):
    """Classify the frozen comparison, independently of receipt and freshness."""
    if proposal.get("schema")!=SCHEMA_FUTURES:
        return None
    view=prospective_comparison(proposal,bundle,economic_evidence=economic_evidence)
    return futures_label_from_comparison(view)


def futures_label_from_comparison(view):
    """Render the classification of an already calculated comparison."""
    if view.get("modello")!="SPOT_FUTURES_V1":
        return "Confronto Futures non calcolabile"
    if view.get("riconciliazione") is None:
        return "Analisi pubblica Futures condizionale · conto non attestato"
    return "Confronto Spot/Futures riconciliato con il conto osservato all'origine · simulazione condizionale"


def prospective_html(proposal,bundle,*,economic_evidence=None):
    return prospective_html_from_comparison(
        prospective_comparison(proposal,bundle,economic_evidence=economic_evidence))


def prospective_html_from_comparison(view):
    """Present a computed comparison without repeating its reconstruction."""
    esc=lambda v:html.escape(str(v),quote=True)
    if view["stato"]=="NON_PREDEFINITO_SCHEMA_STORICO":
        return "<p>Confronto quantitativo prospettico non predefinito nella versione storica.</p>"
    if view["stato"]=="NON_CALCOLABILE":
        return "<p>Confronto quantitativo non calcolabile: "+esc(view["motivo"])+"</p>"
    public_only=view.get("modello")=="SPOT_FUTURES_V1" and view.get("riconciliazione") is None
    parts=["<details class='kdd-prospective'><summary>Confronto prospettico · solo prova</summary>",
           "<p>"+("Capitale esclusivamente Spot EUR " if public_only else "Capitale comune EUR ")+esc(view["capitale_iniziale_eur"])+" · orizzonte "+esc(view["orizzonte_utc"])+"</p>"]
    if view.get("modello")=="SPOT_FUTURES_V1":
        parts.append("<p><strong>"+("Analisi pubblica Futures condizionale · conto non attestato; nessun patrimonio Futures totale ricostruito"
            if public_only else "Confronto Spot/Futures riconciliato con il conto osservato all'origine · simulazione condizionale")+"</strong></p>")

    for token,series in view.get("finestre_storiche",{}).items():
        if "finestre_giorni" in series:
            parts.append("<p>"+esc(token)+" · "+esc(series["quote"])+" · ultima apertura UTC (s) "+
                esc(series["ultima_apertura_utc_s"])+" · rendimenti frazionari "+
                esc(" / ".join(days+" g "+str(next(iter(data["rendimenti"].values()),"n.d."))
                    for days,data in series["finestre_giorni"].items()))+"</p>")
    for name,row in view["scenari"].items():
        parts.append("<p><b>"+esc(name.capitalize())+"</b> · costi ipotetici EUR "+esc(row["costo_eur_ipotetico"])
                     +" · cassa EUR ipotetica "+esc(row["cash_eur_ipotetico"])+"</p>"
                     +"<p>Quantità simulate: "+esc(", ".join(t+" "+v for t,v in row["quantita"].items()))+"</p>")
        if "concentrazione" in row:
            risk=row["concentrazione"]
            for scenario,value in risk["valore_finale_ipotetico_eur"].items():
                parts.append("<p>Shock "+esc(scenario)+" · Spot EUR "+esc(value if value is not None else "copertura incompleta")+"</p>")
            parts.append("<p>HHI Spot su "+esc(risk["spot_totale_eur"])+" EUR · "+esc(risk["hhi_spot"])+
                         " · HHI investito su "+esc(risk["investito_eur"])+" EUR · "+esc(risk["hhi_investito"])+"</p>")
        if "fee_simulate_tariffe_personali_eur" in row:
            parts.append("<p>Commissioni simulate su tariffe personali osservate EUR "+esc(row["fee_simulate_tariffe_personali_eur"])
                +" · su tariffe ipotetiche EUR "+esc(row["fee_simulate_tariffe_ipotetiche_eur"])+"</p>")
        if view.get("modello")=="SPOT_FUTURES_V1":
            parts.append("<p>Futures: "+esc(row["stato_futures"])+" · patrimonio simulato EUR "+esc(row["patrimonio_finale_eur"])+
                " · IM cross "+esc(row["im_cross_usd"])+" · MM cross "+esc(row["mm_cross_usd"])+
                " · IM isolated "+esc(row["im_isolated_usd"])+" · MM isolated "+esc(row["mm_isolated_usd"])+
                " · funding USD "+esc(row["funding_futures_usd"])+" · costi USD "+esc(row["costi_futures_usd"])+"</p>")
            if public_only:
                parts.append("<p>Incremento ipotetico Futures USD "+esc(row["delta_ipotetico_futures_usd"])+" · IM teorico lordo "+esc(row["im_teorico_lordo_usd"])+" · MM teorico lordo "+esc(row["mm_teorico_lordo_usd"])+" · conto non attestato</p>")
            for sym,pos in row["posizioni_futures"].items():
                parts.append("<p>"+esc(sym)+" · quantità firmata "+esc(pos["q"])+" · "+esc(pos["mode"])+"</p>")
        if "liquidita_per_valuta" in row:
            parts.append("<p>Liquidità per valuta: "+esc(", ".join(t+" "+v for t,v in row["liquidita_per_valuta"].items()))+
                         " · fee ipotetiche EUR "+esc(row["fee_ipotetiche_eur"])+"</p>")
            parts.append("<p>Pesi Spot inclusa liquidità: "+esc(", ".join(t+" "+str(v)+"%" for t,v in row["pesi_spot_cash_incluso_pct"].items()))+"</p>")
            for operation in row["operazioni_simulate"]:
                sim=operation["simulazione"]
                if "dimensionamento" in sim:
                    detail=sim["dimensionamento"]
                    parts.append("<p>Obiettivo netto "+esc(detail["target_usdc"])+" USDC · simulato "+esc(detail["netto_usdc"])+"</p>")
                if "rotazione" in sim:
                    for case,exit_row in sim["rotazione"]["scenari"].items():
                        parts.append("<p>Rotazione "+esc(case)+" · USDC rispetto a mantenimento / liquidità "+
                                     esc(exit_row.get("contro_mantenimento","uscita impraticabile"))+" / "+
                                     esc(exit_row.get("contro_liquidita","n.d."))+"</p>")
                if "modello" in sim:
                    parts.append("<p>Percorso "+esc(sim["modello"])+" · condizioni pubbliche; fee ipotetiche; accesso conto non attestato</p>")
                    for leg in sim["gambe"]:
                        parts.append("<p>"+esc(leg["coppia"])+" · prezzo medio "+esc(leg["prezzo_medio_quote"])+" · slippage % "+esc(leg["slippage_pct"])+" · minimo base "+esc(leg["minimo_base"])+" · minimo quote "+esc(leg["minimo_quote"])+"</p>")
                    parts.append("<p>Commissioni "+esc(sim["commissioni"])+" · residui "+esc(sim["residui"])+"</p>")
                parts.append("<p>"+esc(sim["lato"]+" "+operation["token"]+" · "+sim["input_richiesto"]+" "+sim["valuta_input"]
                    +" → "+sim["output_netto_ipotetico"]+" "+sim["valuta_output"]+" · "+", ".join(operation["percorso"]["mercati_sottostanti"]))+"</p>")
    history=view.get("storico_contabile_origine")
    if history:
        parts.append("<h3>Storico contabile osservato, non aggiunto al patrimonio</h3><p>"+esc(history["stato"])+" · "+esc(history["totali"]["per_valuta"])+"</p>")
    parts.append("<p>"+esc(view["limite"])+"</p></details>")
    return "".join(parts)


def validate_proposal(proposal, bundle, *, now=None, economic_evidence=None, consultation_views=None):
    """Validate immutable proposals; historical comparison uses creation time.

    v001 has no frozen comparison, v002 has a frozen dossier comparison,
    v003 additionally binds separately persisted targeted evidence. Current
    confirmation remains subject to require_current_evidence.
    """
    moment = checked_now(now)
    if not proposal_shape(proposal):
        raise BridgeError("Contratto proposta non chiuso o schema sconosciuto")
    context = read_context(bundle, now=moment)
    if proposal.get("snapshot_id") != context["snapshot_id"]:
        raise BridgeError("Fotografia proposta non attribuibile")
    if proposal.get("snapshot_utc") != context["snapshot_utc"]:
        raise BridgeError("Fotografia temporale proposta incoerente")
    created = instant(proposal.get("creato_utc"))
    snap = instant(context["snapshot_utc"])
    if created < snap or created > moment + dt.timedelta(minutes=2):
        raise BridgeError("Data proposta incoerente")
    if not CODE.fullmatch(str(proposal.get("proposta_id", ""))):
        raise BridgeError("Identificativo proposta non valido")
    rows = proposal.get("posizioni")
    if proposal["schema"] in EVIDENCE_SCHEMAS:
        economic = _bound_evidence(proposal,bundle,economic_evidence,created)
        originals = [{"token":t,"stato_identita":"VALIDA"} for t in sorted(economic["base"])]
    else:
        originals = bundle["packet"]["patrimonio"]["posizioni"]
    if not isinstance(rows, list) or len(rows) != len(originals):
        raise BridgeError("Proposta non copre tutto il patrimonio")
    for i, (row, original) in enumerate(zip(rows, originals)):
        if not isinstance(row, dict) or set(row) != POSITION_FIELDS:
            raise BridgeError("Campi posizione sconosciuti")
        if row.get("indice") != i or row.get("token") != original.get("token"):
            raise BridgeError("Identita proposta e portafoglio discordanti")
        if row.get("azione") not in ALLOWED or (original.get("stato_identita") != "VALIDA" and row.get("azione") != "RINVIARE"):
            raise BridgeError("Azione posizione non autorizzata")
        for field in ("tesi", "rischi", "alternativa", "invalidazione", "riesame", "costi", "evidenze"):
            text(row.get(field))
    for key in ("scenario", "scenario_alternativo", "rischi_comuni", "liquidita", "revisione"):
        text(proposal.get(key))
    refs = proposal.get("fonti_esterne")
    if not isinstance(refs, list) or len(refs) > 30:
        raise BridgeError("Fonti non strutturate")
    for s in refs:
        if (not isinstance(s, dict) or set(s) != SOURCE_REF_FIELDS or not isinstance(s.get("url"), str)
                or not piano_gpt.safe_url(s["url"])):
            raise BridgeError("Fonte esterna non valida")
        text(s.get("nome"))
    parent = proposal.get("sostituisce_sha256")
    if parent is not None and (not isinstance(parent, str) or not HEX.fullmatch(parent)):
        raise BridgeError("Riferimento revisione non valido")
    comparison={"stato":"NON_PREDEFINITO_SCHEMA_STORICO"}
    if proposal["schema"] in PROSPECTIVE_SCHEMAS:
        # Validate at creation, not the current read, so historical proposals
        # remain readable without pretending their data are current.
        comparison=prospective_comparison(proposal,bundle,context=read_context(bundle,now=created),economic_evidence=economic_evidence)
    if consultation_views is not None:
        # Output only: publish the existing calculations after all checks.
        # This is not a way to pass a prevalidated input to the validator.
        consultation_views.update(context=context,comparison=comparison)
    return proposal



# Drive owns the dated original; the return channel carries one operational copy.
# These helpers do not call Drive or perform any action on behalf of the author.
PROPOSAL_RETURN_SCHEMA = "kdd_proposal_return_v001"
PROPOSAL_ARCHIVE_FOLDER = "KDD_ARCHIVIO_PROPOSTE"
PROPOSAL_RETURN_NAME = "proposta_portafoglio.json"
_DRIVE_ID = re.compile(r"[A-Za-z0-9_-]{6,128}\Z")


def proposal_archive_name(proposal, raw=None, *, legacy=False, prior=False):
    """Human-recognisable UTC date/time first; immutable logical identity last."""
    if not proposal_shape(proposal) or not CODE.fullmatch(str(proposal["proposta_id"])):
        raise BridgeError("Documento proposta non valido")
    created=instant(proposal["creato_utc"])
    if not legacy:
        from scripts.kdd_drive_index import label
        actions={r.get("azione") for r in proposal["posizioni"]}
        subject=("Futures" if proposal["schema"]==SCHEMA_FUTURES else
                 "Rotazione" if "RUOTARE" in actions else
                 "Riduzione" if actions & {"ALLEGGERIRE","USCIRE"} else
                 "Acquisto" if "INCREMENTARE" in actions else "Attesa")
        sha=hashlib.sha256(canonical(proposal)+b"\n" if raw is None else raw).hexdigest()
        if not prior:
            tokens=[r["token"] for r in proposal["posizioni"] if r.get("azione") not in ("MANTENERE","RINVIARE")
                    and re.fullmatch("[A-Z][A-Z0-9]{1,9}",str(r.get("token")))]
            obj=subject[:3]+(" "+tokens[0] if tokens else "")
            return "P "+obj+" "+label(created.isoformat(),sha)+" "+subject+"_"+created.strftime("%Y%m%dT%H%M%S%fZ")+"_"+sha+".json"
        return "P "+subject[:3]+" "+label(created.isoformat(),sha)+" "+subject+"_"+created.strftime("%Y%m%dT%H%M%S%fZ")+"_"+sha+".json"
    return ("Proposta_"+created.strftime("%Y%m%dT%H%M%S%fZ")+"_"+
            proposal["proposta_id"]+"_"+hashlib.sha256(canonical(proposal)+b"\n" if raw is None else raw).hexdigest()+".json")


def prepare_drive_proposal(proposal, bundle, *, economic_evidence=None, now=None):
    """Validate the original comparison; document validity is not freshness."""
    moment=checked_now(now)
    validate_proposal(proposal,bundle,now=moment,economic_evidence=economic_evidence)
    raw=canonical(proposal)+b"\n"
    if len(raw)>MAX_BYTES:raise BridgeError("Proposta troppo grande")
    return proposal_archive_name(proposal),raw


def _check_archive_reference(proposal, ref, *, now=None, raw=None):
    moment=checked_now(now)
    if (not isinstance(ref,dict)
            or set(ref)!={"file_id","folder_id","nome","sha256_byte","conservato_utc"}
            or any(not isinstance(ref[k],str) or not _DRIVE_ID.fullmatch(ref[k])
                   for k in ("file_id","folder_id"))
            or ref["nome"] not in (proposal_archive_name(proposal,raw),proposal_archive_name(proposal,raw,legacy=True),proposal_archive_name(proposal,raw,prior=True))
            or ref["sha256_byte"]!=hashlib.sha256(canonical(proposal)+b"\n" if raw is None else raw).hexdigest()
            or not instant(proposal["creato_utc"])<=instant(ref["conservato_utc"])<=moment):
        raise BridgeError("Riferimento archivio Drive incoerente")
    return ref


def proposal_archive_reference(raw, metadata, folder_id, *, now=None):
    """Bind the retrieved exact original to actual provider metadata.

    Called by the GPT consumer with bytes retrieved from Drive, not with a
    locally fabricated receipt. A missing provider creation/modification time
    does not attest prospective preservation. Never infer it from the JSON.
    """
    proposal=strict_json(raw)
    if not proposal_shape(proposal):
        raise BridgeError("Originale proposta non valido")
    if not isinstance(metadata,dict):
        raise BridgeError("Metadati Drive assenti")
    if (metadata.get("parents")!=[folder_id] or metadata.get("trashed") is not False
            or metadata.get("name") not in (proposal_archive_name(proposal,raw),proposal_archive_name(proposal,raw,legacy=True),proposal_archive_name(proposal,raw,prior=True))
            or metadata.get("mimeType") not in ("application/json","application/octet-stream","text/plain")
            or str(metadata.get("size"))!=str(len(raw))):
        raise BridgeError("Identità originale Drive non verificabile")
    checksum=hashlib.sha256(raw).hexdigest()
    if metadata.get("sha256Checksum") is not None and (not isinstance(metadata["sha256Checksum"],str) or metadata["sha256Checksum"].lower()!=checksum):
        raise BridgeError("Checksum originale Drive discordante")
    if metadata.get("md5Checksum") is not None and (not isinstance(metadata["md5Checksum"],str) or metadata["md5Checksum"].lower()!=hashlib.md5(raw).hexdigest()):
        raise BridgeError("MD5 originale Drive discordante")
    created=instant(metadata.get("createdTime"))
    modified=instant(metadata.get("modifiedTime"))
    # A later edit cannot acquire the earlier file creation date as proof.
    ref={"file_id":metadata.get("id"),"folder_id":folder_id,"nome":metadata["name"],
         "sha256_byte":checksum,"conservato_utc":max(created,modified).isoformat()}
    return _check_archive_reference(proposal,ref,now=now,raw=raw)


def make_proposal_return(raw, metadata, folder_id, *, now=None):
    """Build the single return ONLY after independent archive read-back."""
    if raw!=canonical(strict_json(raw))+b"\n":raise BridgeError("Ritorno richiede originale canonico")
    ref=proposal_archive_reference(raw,metadata,folder_id,now=now)
    result=canonical({"schema":PROPOSAL_RETURN_SCHEMA,"proposta":strict_json(raw),
                      "archivio_drive":ref})+b"\n"
    if len(result)>MAX_BYTES:raise BridgeError("Ritorno proposta troppo grande")
    return result


def read_proposal_return(raw, *, now=None):
    """Read both old raw documents and the new transport. No remote attestation
    on Samsung: the reference is declared by GPT and checked for consistency.
    """
    obj=strict_json(raw)
    if isinstance(obj,dict) and obj.get("schema")==PROPOSAL_RETURN_SCHEMA:
        if set(obj)!={"schema","proposta","archivio_drive"} or raw!=canonical(obj)+b"\n":
            raise BridgeError("Ritorno proposta incoerente")
        proposal=obj["proposta"]
        return proposal,_check_archive_reference(proposal,obj["archivio_drive"],now=now)
    if not proposal_shape(obj):raise BridgeError("Contratto proposta sconosciuto")
    return obj,None


def proposal_order(proposal, ref=None):
    """Creation controls succession, provider archive time breaks real ties."""
    created=instant(proposal["creato_utc"])
    return created,instant(ref["conservato_utc"]) if ref else created


def deposit_drive_proposal(writer, proposal, bundle, *, archive_folder, return_folder,
                           economic_evidence=None, now=None):
    """Existing Drive transport adapter: archive -> verified read-back -> current.
    writer provides create_or_read_original(folder,name,raw), read(id),
    current(folder,name), replace_current(folder,name,raw). The adapter must
    reject ambiguous names and never overwrite a dated original. No new API
    credentials; the GPT caller uses its existing Drive connector.
    """
    moment=checked_now(now)
    if (archive_folder==return_folder or
            any(not isinstance(f,str) or not _DRIVE_ID.fullmatch(f)
                for f in (archive_folder,return_folder))):
        raise BridgeError("Archivio e ritorno devono essere distinti")
    name,raw=prepare_drive_proposal(proposal,bundle,economic_evidence=economic_evidence,now=moment)
    file_id=writer.create_or_read_original(archive_folder,name,raw)
    stored,metadata=writer.read(file_id)
    if stored!=raw or metadata.get("id")!=file_id:
        raise BridgeError("Originale Drive non verificato: ritorno non aggiornato")
    moment=checked_now(now)
    result=make_proposal_return(stored,metadata,archive_folder,now=moment)
    _,ref=read_proposal_return(result,now=moment)
    current=writer.current(return_folder,PROPOSAL_RETURN_NAME)
    if current is not None:
        old,oldref=read_proposal_return(current,now=moment)
        if digest(old)==digest(proposal):
            if oldref is not None:
                if oldref!=ref:
                    raise BridgeError("Riferimento corrente diverso dall'originale verificato")
                return {"stato":"GIA_CORRENTE","archivio":ref}
        elif proposal_order(proposal,ref)<=proposal_order(old,oldref):
            if proposal_order(proposal,ref)==proposal_order(old,oldref):
                raise BridgeError("Ordine dei depositi ambiguo")
            return {"stato":"ARCHIVIATA_NON_CORRENTE","archivio":ref}
        if oldref is None:
            # Protect the pre-existing unique raw return before overwriting it.
            prior_id=writer.create_or_read_original(archive_folder,proposal_archive_name(old,current),current)
            prior,prior_meta=writer.read(prior_id)
            if prior!=current or prior_meta.get("id")!=prior_id:
                raise BridgeError("Originale di ritorno preesistente non preservato")
            proposal_archive_reference(prior,prior_meta,archive_folder,now=checked_now(now))
    if writer.current(return_folder,PROPOSAL_RETURN_NAME)!=current:
        raise BridgeError("Ritorno mutato durante deposito; ripetere confronto")
    writer.replace_current(return_folder,PROPOSAL_RETURN_NAME,result)
    if writer.current(return_folder,PROPOSAL_RETURN_NAME)!=result:
        raise BridgeError("Ritorno Drive non verificato; originale conservato")
    return {"stato":"ARCHIVIATA_E_CORRENTE_SU_DRIVE","archivio":ref}


def review_drive_proposal(raw, metadata, folder_id, origin, observations, *,
                          economic_evidence=None, now=None, missing_files=()):
    """Riesame a partire dall'originale scelto, con osservazioni Drive fornite.

    observations: list of (filename, raw bytes) of existing KDD dossiers,
    economic attachments and KDD_HISTORY_V1 exports, from a pertinent interval.
    Selection is the first pertinent supplied observation after horizon.
    An incomplete supplied interval never proves the first in the whole Drive.
    """
    moment=checked_now(now)
    ref=proposal_archive_reference(raw,metadata,folder_id,now=moment)
    proposal=strict_json(raw)
    validate_proposal(proposal,origin,now=moment,economic_evidence=economic_evidence)
    comp=prospective_comparison(proposal,origin,economic_evidence=economic_evidence)
    if comp["stato"]!="SIMULAZIONE_NON_APPROVATA":
        return dict(comp,versione_sha256=digest(proposal),esecuzione="NON_ATTESTATA")
    horizon=instant(comp["orizzonte_utc"])
    candidates=[]
    pertinent=0
    examined=0
    def consider(row):
        nonlocal pertinent
        pertinent+=1
        if not candidates or row[0]<candidates[0][0]:
            candidates[:]=[row]
        elif row[0]==candidates[0][0]:
            candidates.append(row)
    gaps=[]
    book=comp.get("modello") in ("BOOK_USDC","SPOT_FUTURES_V1")
    needed=set(comp.get("riferimenti_mercato",{}))
    futures=comp.get("modello")=="SPOT_FUTURES_V1"
    contracts={sym for row in comp["scenari"].values()
               for sym,position in row.get("posizioni_futures",{}).items() if Decimal(position["q"])}
    from scripts import kdd_drive_index as idx
    for name,data in observations:
        examined+=1
        if not isinstance(name,str) or not isinstance(data,bytes):
            raise BridgeError("Originale osservazione non valido")
        obj=strict_json(data)
        h=hashlib.sha256(data).hexdigest()
        dossier_match=idx.DOSSIER.fullmatch(name)
        legacy_match=idx.LEGACY.fullmatch(name)
        economic_match=idx.ECONOMIC.fullmatch(name)
        history_match=re.fullmatch(r"kdd_history_v001_([0-9a-f]{64})_([0-9a-f]{64})\.json",name)
        if dossier_match or legacy_match:
            pkt=obj.get("packet",{})
            if (obj.get("schema")!=SCHEMA_BUNDLE or data!=canonical(obj)+b"\n"
                    or digest(pkt)!=obj.get("packet_sha256")
                    or (dossier_match and (name!=idx.publication(obj,data)[0] or dossier_match[2]!=digest(obj)
                        or instant(idx.prepared_from_stamp(dossier_match[1]))!=instant(obj["preparato_utc"])))
                    or (legacy_match and name!="kdd_handoff_"+digest(obj)+".json")):
                raise BridgeError("Originale dossier discordante")
            composed=instant(pkt["rilevazione_kdd_utc"])
            generated=instant(pkt["generato_utc"])
            marks=pkt.get("quotazioni_riesame")
            observed=(instant(marks["osservato_utc"]) if book and isinstance(marks,dict) and marks.get("osservato_utc") else composed)
            if not observed<=composed<=generated<=moment or instant(obj["preparato_utc"])!=generated:
                raise BridgeError("Orario dossier discordante")
            if observed>=horizon:
                # A portfolio dossier is a pertinent observation even when
                # its Futures marks are missing: keep the earliest and expose
                # incomplete coverage rather than looking forward.
                consider((observed,obj["packet_sha256"],"DOSSIER",obj,None,None))
        elif economic_match:
            if (data!=canonical(obj)+b"\n" or economic_match[2]!=digest(obj)
                    or name not in (idx.economic_name(obj["request_id"],economic_match[2]),
                                    idx.economic_name(obj["request_id"],economic_match[2],obj["pubblico"]["ticker_utc"]))):
                raise BridgeError("Originale evidenza discordante")
            if obj.get("schema") not in (wallet.ECONOMIC_EVIDENCE_SCHEMA,wallet.FUTURES_EVIDENCE_SCHEMA):
                raise BridgeError("Schema evidenza discordante")
            public=obj["pubblico"]
            wallet.economic_evidence_at_read(obj,moment,origin_snapshot_id=obj["snapshot_origine"])
            observed=instant(public["ticker_utc"])
            if observed>moment:raise BridgeError("Osservazione futura")
            if observed<horizon:continue
            if not book or not needed<=set(public["richiesti"])|set(public["valutazione_richiesta"]):
                gaps.append({"nome":name,"motivo":"ACQUISIZIONE_MIRATA_DI_AMBITO_DIVERSO"})
                continue
            if futures and (obj.get("schema")!=wallet.FUTURES_EVIDENCE_SCHEMA
                    or obj.get("snapshot_origine")!=proposal["snapshot_id"]
                    or not contracts<=set(obj["futures"]["roster"])):
                gaps.append({"nome":name,"motivo":"AMBITO_FUTURES_DIVERSO"})
                continue
            f=obj.get("futures",{})
            consider((observed,digest(obj),"EVIDENZA",public["marks"],
                               f.get("mercati") if futures else None,f.get("osservato_utc") if futures else None))
        elif history_match:
            identity=(["DOSSIER_FRESHNESS",obj["observed_at"],obj["payload_sha256"]]
                      if obj.get("family")=="DOSSIER_FRESHNESS"
                      else [obj["run_id"],obj["family"],obj["observed_at"],obj["payload_sha256"]])
            if (obj.get("schema")!="KDD_HISTORY_V1" or h!=history_match[2]
                    or obj.get("observation_id")!=history_match[1]
                    or digest(obj["payload"])!=obj["payload_sha256"]
                    or digest(identity)!=obj["observation_id"]):
                raise BridgeError("Originale storico discordante")
            stamp=instant(obj["observed_at"])
            if not stamp<=instant(obj["received_at"])<=moment:
                raise BridgeError("Cronologia osservazione discordante")
            if obj["family"] not in ("market_catalog","legacy_public_and_wallet_refresh","DOSSIER_FRESHNESS"):
                continue
            if stamp<horizon:continue
            if obj["state"]!="OSSERVATO":
                gaps.append({"nome":name,"motivo":"ACQUISIZIONE_NON_OSSERVATA"})
                continue
            if comp.get("modello")!="BOOK_USDC":continue
            payload=obj["payload"]
            if obj["family"]=="legacy_public_and_wallet_refresh":
                if payload.get("schema")!="kdd27_monitor_observation_v001":
                    raise BridgeError("Schema osservazione monitor discordante")
                payload=payload["snapshot"]
            marks=payload.get("quotazioni_riesame")
            clock=(payload.get("ticker_osservato_utc") if obj["family"]=="market_catalog"
                   else (payload.get("orari_fonti") or {}).get("kraken_ticker_risposta_utc"))
            if isinstance(marks,dict) and marks.get("osservato_utc"):
                observed=instant(marks["osservato_utc"])
                if (clock and observed!=instant(clock)) or instant(marks["rilevazione_utc"])!=stamp:
                    raise BridgeError("Orologio ticker storico discordante")
            else:
                observed=instant(clock) if clock else stamp
                marks=None
            if not observed<=stamp:raise BridgeError("Cronologia ticker discordante")
            if observed>=horizon:
                consider((observed,obj["observation_id"],"STORICO",marks,None,None))
        else:
            raise BridgeError("Nome osservazione KDD non riconosciuto")
    missing_files=list(missing_files)
    if any(not isinstance(x,str) or not x for x in missing_files):
        raise BridgeError("Lacune di inventario non valide")
    coverage={"inventario":"ORIGINALI_FORNITI_NON_GARANZIA_DI_CONTINUITA",
              "file_non_acquisiti":sorted(set(missing_files)),
              "osservazioni_non_pertinenti":gaps,
              "file_esaminati":examined,"pertinenti_dopo_orizzonte":pertinent,
              "stato_selezione":("PROVVISORIA_FILE_NON_ACQUISITI" if missing_files else "PRIMA_TRA_LE_OSSERVAZIONI_LETTE"),
              "continuita_monitoraggio":"NON_ATTESTATA"}
    if not candidates:
        return {"stato":"NESSUNA_OSSERVAZIONE_FORNITA_DOPO_ORIZZONTE","versione_sha256":digest(proposal),
                "orizzonte_utc":comp["orizzonte_utc"],"copertura_ricerca":coverage,"esecuzione":"NON_ATTESTATA"}
    earliest=min(c[0] for c in candidates)
    first=[c for c in candidates if c[0]==earliest]
    def comparable(c):
        if comp.get("modello")=="BOOK_USDC":
            return c[3]["packet"].get("quotazioni_riesame") if c[2]=="DOSSIER" else c[3]
        if futures:
            if c[2]=="DOSSIER":
                pkt=c[3]["packet"]
                return [pkt.get("quotazioni_riesame"),(pkt.get("futures_v001") or {}).get("mercati"),pkt["generato_utc"]]
            return [c[3],c[4],c[5]]
        return [c[2],c[3],c[4],c[5]]
    if len({digest(comparable(c)) for c in first})!=1:
        raise BridgeError("Prima osservazione fornita ambigua")
    observed,ident,kind,payload,markets,assembled=sorted(first,key=lambda c:(c[2],c[1]))[0]
    if kind=="DOSSIER":
        result=prospective_review(proposal,origin,payload,now=moment,economic_evidence=economic_evidence)
    elif futures:
        result=review_futures_marks(proposal,comp,payload,markets,observed_utc=observed.isoformat(),
                                    observation_id=ident,assembled=assembled,now=moment)
    else:
        result=review_economic_observation(proposal,comp,payload,observed_utc=observed.isoformat(),
                                          observation_id=ident,now=moment)
    actual=instant(result["osservato_utc"])
    result.update(preregistrazione=("DOCUMENTO_DRIVE_CONSERVATO_PRIMA_DELL_OSSERVAZIONE"
                   if instant(ref["conservato_utc"])<actual else "ANTERIORITA_NON_ATTESTATA"),
                  archivio_drive=ref,selezione_fotografia=("PRIMA_TRA_LE_LETTE_NON_CONCLUSIVA" if missing_files
                    else "PRIMA_OSSERVAZIONE_PERTINENTE_FRA_QUELLE_FORNITE"),
                  copertura_ricerca=coverage,
                  ritardo_orizzonte_secondi=(actual-horizon).total_seconds(),
                  esecuzione="NON_ATTESTATA")
    return result


def validate_approval_record(entry, *, expected_sha=None):
    """One strict schema contract for archive, transaction and witnesses."""
    if not isinstance(entry, dict) or set(entry) != APPROVAL_FIELDS:
        raise BridgeError("Record integrale approvazione non canonico")
    proposal = entry["proposta"]
    if (not isinstance(proposal, dict)
            or type(entry["versione_sha256"]) is not str
            or not HEX.fullmatch(entry["versione_sha256"])
            or expected_sha is not None and entry["versione_sha256"] != expected_sha
            or digest(proposal) != entry["versione_sha256"]
            or entry["consenso"] != "CONFERMATO_DA_COMANDO_UTENTE"
            or type(entry["consenso"]) is not str
            or type(entry["snapshot_id"]) is not str
            or entry["snapshot_id"] != proposal.get("snapshot_id")
            or not HEX.fullmatch(entry["snapshot_id"])
            or type(entry["approvato_utc"]) is not str
            or entry["nessun_ordine"] is not True
            or type(entry["esecuzione"]) is not str
            or entry["esecuzione"] != "NON_ATTESTATA"):
        raise BridgeError("Record integrale approvazione incoerente")
    when = instant(entry["approvato_utc"])
    if (when.tzinfo is None or when.utcoffset() is None
            or when.utcoffset() != dt.timedelta(0)):
        raise BridgeError("Data approvazione senza UTC")
    if entry["approvato_utc"] != when.isoformat(timespec="seconds"):
        raise BridgeError("Data approvazione non canonica")
    return entry


def make_approval_record(proposal, *, now=None):
    """Freeze the complete approved document BEFORE its write-ahead witness."""
    version = digest(proposal)
    return validate_approval_record({
        "versione_sha256": version,
        "consenso": "CONFERMATO_DA_COMANDO_UTENTE",
        "approvato_utc": checked_now(now).isoformat(timespec="seconds"),
        "snapshot_id": proposal["snapshot_id"], "proposta": proposal,
        "nessun_ordine": True, "esecuzione": "NON_ATTESTATA",
    }, expected_sha=version)


def load_archive(*, create=False):
    try:
        folder = private_directory(ARCHIVE, create=create)
    except BridgeError:
        if not create and not (PRIVATE_ROOT / ARCHIVE).exists():
            return {}
        raise
    out = {}
    for file in sorted(folder.iterdir()):
        if file.name == ".approval.lock" or STAGING.fullmatch(file.name) or RESOLVED.fullmatch(file.name):
            if file.is_symlink() or not file.is_file() or file.stat().st_mode & 0o077:
                raise BridgeError("Residuo archivio non sicuro")
            continue
        if PENDING.fullmatch(file.name):
            # A pending final is not a confirmed version. An unfinished stage
            # without final is invisible to read-only views; writers still STOP.
            if (folder / file.name[len(".pending-"):]).exists():
                raise BridgeError("PUBBLICAZIONE_INCERTA: archivio non confermato")
            read_regular(file, expected_parent=folder)
            continue
        if file.is_symlink() or not file.is_file() or not re.fullmatch(r"[0-9a-f]{64}\.json", file.name):
            raise BridgeError("Archivio non regolare")
        entry = strict_json(read_regular(file, expected_parent=folder))
        out[file.stem] = validate_approval_record(entry, expected_sha=file.stem)
    return out


def approved_import(proposal, bundle, approved_sha, consent, *, now=None,
                    prepared_record=None, before_commit=None, economic_evidence=None):
    """Only a KDD-origin photograph may be bound to explicit human consent."""
    verify_local_origin(bundle)
    validate_proposal(proposal, bundle, now=now, economic_evidence=economic_evidence)
    version = digest(proposal)
    if not isinstance(approved_sha, str) or approved_sha != version or consent != "APPROVO_VERSIONE":
        raise BridgeError("Consenso umano esplicito assente o versione diversa")
    folder = private_directory(ARCHIVE, create=True)
    with _archive_write_lock(folder):
        if any(PENDING.fullmatch(p.name) for p in folder.iterdir()):
            raise BridgeError("PUBBLICAZIONE_INCERTA: riconciliazione obbligatoria")
        existing = load_archive()
        if version in existing:
            if existing[version]["proposta"] != proposal:
                raise BridgeError("Versione gia archiviata ma differente")
            return {"stato": "GIA_PRESENTE", "versione_sha256": version}
        parent = proposal.get("sostituisce_sha256")
        heads = set(existing) - {e["proposta"].get("sostituisce_sha256") for e in existing.values()}
        if existing and (len(heads) != 1 or parent not in heads):
            raise BridgeError("Revisione non collegata alla versione corrente")
        if not existing and parent is not None:
            raise BridgeError("Versione precedente inesistente")
        require_current_evidence(proposal,bundle,economic_evidence,now=now)
        # Approval timestamp and every metadata byte were frozen earlier in
        # Exchange. Bridge MUST write that identical prepared record.
        entry = (make_approval_record(proposal, now=now) if prepared_record is None
                 else validate_approval_record(prepared_record, expected_sha=version))
        if entry["proposta"] != proposal:
            raise BridgeError("Record approvazione diverso dalla proposta autorizzata")
        # Called under the approval flock, after parent/consent validation and
        # immediately before a real archive publication. Crash after intent
        # but before commit => unresolved witness => STOP, not false success.
        if before_commit is not None:
            before_commit(entry)
        status = _exclusive_json_locked(folder, version+".json", entry)
        return {"stato": status, "versione_sha256": version}


def approved_html(*, verified_records=None):
    """Verified approval view; an unanchored legacy archive is STOP-only text.

    The old standalone bridge has no enrollment/witness and historically
    exposed the GPT prose for review. Preserve that *untrusted preview* for
    compatibility without presenting it as an attested human approval.
    Operational HTTP callers ALWAYS pass Exchange-verified records; a broken
    v002 enrollment is never promoted to a legacy preview.
    """
    esc = lambda value: html.escape(str(value), quote=True)
    unverified_legacy = False
    try:
        if verified_records is not None:
            records = verified_records
        elif _approval_view_reader is not None:
            try:
                records = _approval_view_reader()
            except Exception:
                # The presence of an enrollment (valid, old, or corrupted)
                # categorically forbids legacy downgrade. Symlink counts as
                # present, and an undecidable path is STOP via the catch.
                if _path_present(PRIVATE_ROOT / ".decision-enrollment-v001.json"):
                    raise
                records = load_archive()
                unverified_legacy = True
        else:
            # Only a standalone pre-Exchange legacy bridge can reach here.
            # The textual content is *not* a certified approval.
            if _path_present(PRIVATE_ROOT / ".decision-enrollment-v001.json"):
                raise BridgeError("Verifica continuità obbligatoria")
            records = load_archive()
            unverified_legacy = True
        if not isinstance(records, dict):
            raise BridgeError("Approvazioni non verificabili")
        for sha, record in records.items():
            validate_approval_record(record, expected_sha=sha)
    except Exception:
        return "<section id='kdd-gpt-patrimonio'><h2>Proposte patrimoniali GPT</h2><p>Archivio non verificabile: STOP.</p></section>"
    if not records:
        if unverified_legacy:
            return "<section id='kdd-gpt-patrimonio'><h2>Proposte patrimoniali GPT</h2><p>Archivio non verificabile: STOP. Nessuna approvazione attestata.</p></section>"
        return "<section id='kdd-gpt-patrimonio'><h2>Proposte patrimoniali GPT</h2><p>Nessuna versione approvata importata.</p></section>"
    heads = set(records) - {e["proposta"].get("sostituisce_sha256") for e in records.values()}
    if len(heads) != 1:
        return "<section><h2>Proposte patrimoniali GPT</h2><p>Revisione ambigua: STOP.</p></section>"
    latest = records[next(iter(heads))]
    p = latest["proposta"]
    items = "".join(
        "<li><b>"+esc(r["token"])+" — "+esc(r["azione"])+
        "</b><p>"+esc(r["tesi"])+"</p><details><summary>Rischi, condizioni e riesame</summary>"+
        "<p>Rischi: "+esc(r["rischi"])+"</p><p>Alternativa: "+esc(r["alternativa"])+
        "</p><p>Invalidazione: "+esc(r["invalidazione"])+
        "</p><p>Costi: "+esc(r["costi"])+
        "</p><p>Evidenze: "+esc(r["evidenze"])+
        "</p><p>Riesame: "+esc(r["riesame"])+"</p></details></li>"
        for r in p["posizioni"])
    heading = ("<h2>Anteprima GPT storica NON CERTIFICATA · STOP</h2>"
               if unverified_legacy else
               "<h2>Proposta patrimoniale GPT approvata</h2>")
    warning = ("<p role='status'>Archivio non verificabile: STOP. Il testo"
               " seguente è un'anteprima storica non attribuibile a consenso"
               " integro e non costituisce decisione approvata.</p>"
               if unverified_legacy else "")
    return ("<section id='kdd-gpt-patrimonio'>" + heading + warning +
            "<p>Versione "+esc(latest["versione_sha256"][:16])+" · snapshot "+esc(p["snapshot_utc"])+
            " · ESECUZIONE NON ATTESTATA. Testo generato da GPT, non verificato come fatto finanziario. Valutazione storica: riesaminare al nuovo mercato.</p>"
            "<p>Scenario: "+esc(p["scenario"])+"</p><p>Alternativa generale: "+
            esc(p["scenario_alternativo"])+"</p><p>Liquidità: "+esc(p["liquidita"])+
            "</p><p>Rischi comuni: "+esc(p["rischi_comuni"])+
            "</p><p>Riesame: "+esc(p["revisione"])+"</p>"
            "<ul>"+items+"</ul><p>Versioni conservate: "+str(len(records))+
            ". Nessun ordine finanziario deducibile dall'approvazione.</p></section>")


def main(argv=None):
    ap = argparse.ArgumentParser(description="Ponte KDD privato G2: nessuna sincronizzazione")
    sub = ap.add_subparsers(dest="action", required=True)
    prep = sub.add_parser("prepare")
    review = sub.add_parser("review")
    review.add_argument("--file", type=Path, required=True)
    review.add_argument("--expected-sha256", required=True)
    sub.add_parser("preview-proposal", help="valida e mostra solo il digest della proposta privata")
    imp = sub.add_parser("import-approved")
    imp.add_argument("--approved-sha256", required=True)
    imp.add_argument("--consent", required=True)
    sub.add_parser("reconcile-archive", help="riconcilia sotto lock i commit privati incerti")
    sub.add_parser("reconcile-outbox", help="riconcilia fotografie KDD senza Drive")
    args = ap.parse_args(argv)
    try:
        if args.action == "reconcile-outbox":
            print("RECUPERO OUTBOX:", ",".join(reconcile_outbox()) or "NESSUNA_PENDENZA")
        elif args.action == "reconcile-archive":
            print("RECUPERO ARCHIVIO:", ",".join(reconcile_archive()) or "NESSUNA_PENDENZA")
        elif args.action == "prepare":
            result = prepare()
            out = private_directory(OUTBOX, create=True)
            with _archive_write_lock(out):
                if any(p.name.startswith(".pending-") for p in out.iterdir()):
                    raise BridgeError("PUBBLICAZIONE_INCERTA: riconciliare outbox")
                status = _exclusive_json_locked(out, digest(result)+".json", result)
            # Exact bytes as written, including the final LF; used as transport manifest.
            raw = canonical(result) + b"\n"
            print("PREPARATO SOLO PRIVATO:", status, "| sha256_file:", hashlib.sha256(raw).hexdigest())
        elif args.action == "review":
            # Review of a local copy only; expected digest must arrive on a separate trusted channel.
            result = read_bundle(args.file, expected_sha256=args.expected_sha256)
            print("LETTURA:", result["mercato"]["stato"], result["saldo"]["stato"],
                  "posizioni:", result["n_posizioni"], "4TF attuali:", result["quattro_tf_aggiornati"])
        else:
            inbox = private_directory(INBOX)
            raw = read_regular(inbox / "proposta_portafoglio.json", expected_parent=inbox)
            prop = strict_json(raw)
            envelope = strict_json(read_regular(inbox / "pacchetto_riferimento.json", expected_parent=inbox))
            verify_local_origin(envelope)
            validate_proposal(prop, envelope)
            if args.action == "preview-proposal":
                print("ANTEPRIMA NON APPROVATA | versione:", digest(prop),
                      "| posizioni:", len(prop["posizioni"]),
                      "| fotografia:", prop["snapshot_id"])
            else:
                result = approved_import(prop, envelope, args.approved_sha256, args.consent)
                print("APPROVAZIONE:", result["stato"], "sha256:", result["versione_sha256"])
        return 0
    except (BridgeError, wallet.PacketError, OSError, PublicationUncertain) as exc:
        status = "PUBBLICAZIONE_INCERTA" if isinstance(exc, PublicationUncertain) else "NON_PUBBLICATO_O_NON_VERIFICATO"
        detail = str(exc) if isinstance(exc, (BridgeError, wallet.PacketError)) else type(exc).__name__
        print("STOP G2:", status, detail)
        return 2


if __name__ == "__main__":
    raise SystemExit(main())
