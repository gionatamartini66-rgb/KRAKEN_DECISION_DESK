"""Read successful paginated Drive connector captures and exact local raw downloads.

This module provides a local execution entry point for ChatGPT or an operator
with the connector and a Python checkout available in the same task. It does
not call the connector, authenticate, or write files.
"""
from __future__ import annotations

import argparse
import json
import os
from pathlib import Path
import re
import stat
import time

from scripts import kdd_gpt_drive_retriever as retriever

DRIVE_ID = re.compile(r"[A-Za-z0-9_-]{1,128}\Z")
POINT_FIELDS = retriever.FILE_FIELDS
FIELD_ALIASES = {
    "id": ("id", "file_id"),
    "name": ("name", "title"),
    "mimeType": ("mimeType", "mime_type"),
    "parents": ("parents", "parent_ids"),
    "size": ("size", "size_bytes"),
    "createdTime": ("createdTime", "created_time"),
    "modifiedTime": ("modifiedTime", "modified_time"),
    "sha256Checksum": ("sha256Checksum", "sha256_checksum"),
    "md5Checksum": ("md5Checksum", "md5_checksum"),
    "trashed": ("trashed",),
    "version": ("version",),
    "headRevisionId": ("headRevisionId", "head_revision_id"),
}


def _id(value: str, *, minimum: int = 1) -> str:
    if not isinstance(value, str) or not DRIVE_ID.fullmatch(value) or len(value) < minimum:
        raise retriever.EvidenceFailure("IDENTIFICATIVO_CONNETTORE_INVALIDO")
    return value


def _read_local(path: Path, max_bytes: int, missing: str) -> bytes:
    try:
        fd = os.open(path, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK)
    except FileNotFoundError as exc:
        raise retriever.EvidenceFailure(missing) from exc
    with os.fdopen(fd, "rb") as stream:
        info = os.fstat(stream.fileno())
        if not stat.S_ISREG(info.st_mode) or info.st_size > max_bytes:
            raise retriever.EvidenceFailure("FILE_LOCALE_IRREGOLARE_O_TROPPO_GRANDE")
        raw = stream.read(max_bytes + 1)
        if len(raw) != info.st_size:
            raise retriever.EvidenceFailure("FILE_LOCALE_MUTATO")
        return raw


def _read_json(path: Path, max_bytes: int, missing: str) -> dict:
    try:
        value = json.loads(_read_local(path, max_bytes, missing),
                           object_pairs_hook=retriever._strict_object,
                           parse_constant=retriever._reject_constant)
    except (ValueError, RecursionError) as exc:
        raise retriever.EvidenceFailure("CATTURA_CONNETTORE_INVALIDA") from exc
    if not isinstance(value, dict):
        raise retriever.EvidenceFailure("CATTURA_CONNETTORE_INVALIDA")
    return value


def _normalize_metadata(row: dict) -> dict:
    if not isinstance(row, dict):
        raise retriever.EvidenceFailure("METADATI_CONNETTORE_INVALIDI")
    normalized = {}
    for target, aliases in FIELD_ALIASES.items():
        values = [row[name] for name in aliases if name in row]
        if values:
            if any(value != values[0] or type(value) is not type(values[0]) for value in values[1:]):
                raise retriever.EvidenceFailure("METADATI_CONNETTORE_DISCORDANTI")
            normalized[target] = values[0]
    _id(normalized.get("id"))
    # Missing fields stay missing. Predicate evidence is recorded separately.
    return normalized


def _size_value(value):
    return str(value) if type(value) is int else value


def _candidate_query(folder_id: str, name: str) -> str:
    # A selected canonical KDD name and the validated folder ID have no quotes.
    return f"'{folder_id}' in parents and trashed = false and name = '{name}'"


def _known_provenance(file: dict, folder_id: str) -> dict:
    result = {}
    parents, trashed = file.get("parents"), file.get("trashed")
    if parents is not None:
        if parents != [folder_id]:
            raise retriever.EvidenceFailure("CARTELLA_ORIGINE_DISCORDE_CONNETTORE")
        result["cartella"] = "METADATI_PROVIDER"
    if trashed is not None:
        if trashed is not False:
            raise retriever.EvidenceFailure("STATO_CESTINO_DISCORDE_CONNETTORE")
        result["cestino"] = "METADATI_PROVIDER"
    return result


def proposal_metadata_from_connector(point, folder_id, name, *, search=None):
    """Reuse the connector's point metadata and positive provider filter.

    The normalized Google tool may omit trashed/parents. Never assume an
    absent field or an empty search means a verified original.
    """
    folder_id=_id(folder_id, minimum=6)
    if not isinstance(name,str) or not re.fullmatch(r"[A-Za-z0-9._ -]{1,250}",name):
        raise retriever.EvidenceFailure("NOME_PROPOSTA_NON_VALIDO")
    resolved=_normalize_metadata(point)
    if resolved.get("name")!=name:
        raise retriever.EvidenceFailure("IDENTITA_METADATI_PUNTUALI_DISCORDE")
    evidence=_known_provenance(resolved,folder_id)
    if search is not None or len(evidence)<2:
        if (not isinstance(search,dict) or search.get("query")!=_candidate_query(folder_id,name)
                or not isinstance(search.get("results"),list)
                or search.get("next_page_token") is not None):
            raise retriever.EvidenceFailure("FILTRO_CANDIDATO_CONNETTORE_NON_DOCUMENTATO")
        matches=[_normalize_metadata(row) for row in search["results"]]
        if len(matches)!=1 or matches[0]["id"]!=resolved["id"] or matches[0].get("name")!=name:
            raise retriever.EvidenceFailure("IDENTITA_FILTRO_CONNETTORE_DISCORDE")
        match=matches[0]
        _known_provenance(match,folder_id)
        for key in ("size","mimeType","sha256Checksum","md5Checksum","createdTime","modifiedTime"):
            previous,value=resolved.get(key),match.get(key)
            if key=="size":previous,value=_size_value(previous),_size_value(value)
            if previous is not None and value is not None and previous!=value:
                raise retriever.EvidenceFailure("METADATI_PUNTUALI_DISCORDI_DA_INVENTARIO")
        # These values are the documented predicates of the positive result.
        resolved["parents"]=[folder_id]
        resolved["trashed"]=False
    return resolved


class ConnectorCaptureReader:
    """Read two independently captured list_folder_page scans in core order."""

    def __init__(self, folder_id: str, capture: Path):
        self.folder_id = _id(folder_id, minimum=6)
        self.capture = capture
        self.scan = -1
        self.page = 0
        self.pages = []

    def list_page(self, page_token: str | None, *, timeout: float) -> dict:
        if page_token is None:
            self.scan += 1
            self.page = 0
            if self.scan > 1:
                raise retriever.EvidenceFailure("SCANSIONE_CONNETTORE_INATTESA")
            name = ("prima.json", "dopo.json")[self.scan]
            capture = _read_json(self.capture / name,
                                 retriever.MAX_LIST_PAGES * (retriever.MAX_METADATA_BYTES + 1024),
                                 "SCANSIONE_CONNETTORE_ASSENTE")
            self.pages = capture.get("pages")
            if (capture.get("folder_id") != self.folder_id or not isinstance(self.pages, list)
                    or not 1 <= len(self.pages) <= retriever.MAX_LIST_PAGES):
                raise retriever.EvidenceFailure("SCANSIONE_CONNETTORE_INVALIDA")

        if self.page >= len(self.pages):
            raise retriever.EvidenceFailure("PAGINA_CONNETTORE_ASSENTE")
        receipt = self.pages[self.page]
        if (not isinstance(receipt, dict) or "requested_page_token" not in receipt
                or receipt["requested_page_token"] != page_token):
            raise retriever.EvidenceFailure("PAGINA_CONNETTORE_DISCORDE")
        response = receipt.get("response")
        if (not isinstance(response, dict) or not isinstance(response.get("files"), list)
                or response.get("isError") is True or response.get("error") is not None
                or "nextPageToken" in response
                or len(retriever.canonical(response)) > retriever.MAX_METADATA_BYTES):
            raise retriever.EvidenceFailure("RISPOSTA_CONNETTORE_INVALIDA")
        self.page += 1
        next_token = response.get("next_page_token")
        if next_token is None and self.page != len(self.pages):
            raise retriever.EvidenceFailure("PAGINE_CONNETTORE_SOVRANNUMERARIE")
        # list_folder_page reports an incomplete provider search as an error.
        # The capture contract takes only successful result payloads from it.
        for flag in ("incompleteSearch", "incomplete_search"):
            if flag in response and response[flag] is not False:
                raise retriever.EvidenceFailure("INVENTARIO_NON_COMPLETO")
        return {"files": [_normalize_metadata(row) for row in response["files"]],
                "nextPageToken": next_token, "incompleteSearch": False}

    def download(self, file_id: str, *, max_bytes: int, timeout: float) -> bytes:
        return _read_local(self.capture / "blobs" / _id(file_id), max_bytes, "BYTE_CONNETTORE_ASSENTI")

    def attest_candidate(self, file: dict, *, timeout: float) -> tuple[dict, dict]:
        path = self.capture / ("prima-prove", "dopo-prove")[self.scan] / (_id(file["id"]) + ".json")
        receipt = _read_json(path, retriever.MAX_METADATA_BYTES, "PROVE_CANDIDATO_CONNETTORE_ASSENTI")
        point = _normalize_metadata(receipt.get("metadata"))
        if (point["id"], point.get("name")) != (file["id"], file["name"]):
            raise retriever.EvidenceFailure("IDENTITA_METADATI_PUNTUALI_DISCORDE")
        resolved = dict(file)
        for key, value in point.items():
            if value is None:
                continue
            previous = resolved.get(key)
            if key == "size":
                previous, value = _size_value(previous), _size_value(value)
            if previous is not None and (previous != value or type(previous) is not type(value)):
                raise retriever.EvidenceFailure("METADATI_PUNTUALI_DISCORDI_DA_INVENTARIO")
            resolved[key] = value
        evidence = _known_provenance(resolved, self.folder_id)
        search = receipt.get("search")
        if search is None and len(evidence) == 2:
            return resolved, evidence
        query = _candidate_query(self.folder_id, file["name"])
        if (not isinstance(search, dict) or search.get("query") != query
                or not isinstance(search.get("results"), list)):
            raise retriever.EvidenceFailure("FILTRO_CANDIDATO_CONNETTORE_NON_DOCUMENTATO")
        matches = [row for row in map(_normalize_metadata, search["results"])
                   if row["id"] == file["id"]]
        if len(matches) > 1 or (matches and matches[0].get("name") != file["name"]):
            raise retriever.EvidenceFailure("IDENTITA_FILTRO_CONNETTORE_DISCORDE")
        if matches:
            match = matches[0]
            filtered_size = _size_value(match.get("size"))
            resolved_size = _size_value(resolved.get("size"))
            if (filtered_size is not None and resolved_size is not None
                    and (filtered_size != resolved_size or type(filtered_size) is not type(resolved_size))):
                raise retriever.EvidenceFailure("DIMENSIONE_FILTRO_CONNETTORE_DISCORDE")
            _known_provenance(match, self.folder_id)
            for label in ("cartella", "cestino"):
                evidence.setdefault(label, "FILTRO_PROVIDER")
        elif len(evidence) < 2:
            # An empty search never proves anything about the missing candidate.
            code = ("STATO_CESTINO_NON_ATTESTATO_DAL_CONNETTORE" if "cestino" not in evidence
                    else "CARTELLA_NON_ATTESTATA_DAL_CONNETTORE")
            raise retriever.EvidenceFailure(code)
        return resolved, evidence



# KDD-25/26/29: staged ordinary-chat calls over the existing connector.
# The capture is disposable chat workspace, never an archive on Samsung.
# Provider operations remain with the connected chat; this module has no
# credentials, network or independent transport.
class ProposalAction(Exception):
    def __init__(self,result):
        self.result=result


def _proposal_action(state, **fields):
    raise ProposalAction({"stato":state,**fields})


def _complete_proposal_scan(reader):
    """Reuse the connector's successful paginated folder responses."""
    cursor=None;seen=set();tokens=set();rows=[]
    for _ in range(retriever.MAX_LIST_PAGES):
        page=reader.list_page(cursor,timeout=retriever.MAX_SECONDS)
        for row in page["files"]:
            ident=_id(row["id"])
            if ident in seen or len(seen)>=retriever.MAX_INVENTORY_FILES:
                raise retriever.EvidenceFailure("INVENTARIO_PROPOSTE_DUPLICATO_O_TROPPO_GRANDE")
            seen.add(ident)
            if not isinstance(row.get("name"),str) or not row["name"]:
                raise retriever.EvidenceFailure("NOME_FILE_MANCANTE")
            _known_provenance(row,reader.folder_id)
            rows.append(row)
        cursor=page["nextPageToken"]
        if cursor is None:return rows
        if not isinstance(cursor,str) or not cursor or cursor in tokens:
            raise retriever.EvidenceFailure("PAGINAZIONE_PROPOSTE_INCOERENTE")
        tokens.add(cursor)
    raise retriever.EvidenceFailure("LIMITE_PAGINE_PROPOSTE")


class ProposalFolder:
    """One current capture, with before/after inventory and file proof.

    The caller records unaltered successful list_folder_page result payloads
    (including terminal token), get_file_metadata, the existing KDD-24
    folder-predicate control when needed, and exact downloaded bytes. A new capture is required after
    any write or uncertain result; no write receipt alone can complete a step.
    """
    def __init__(self,folder_id,capture):
        self.id=_id(folder_id,minimum=6)
        self.root=Path(capture)
        self.reader=ConnectorCaptureReader(self.id,self.root)
        self._proof_readers={}
        self.before=self._scan("prima")
        self.before_ids={r["id"]:r for r in self.before}
        self._after=None

    def _scan(self,phase):
        if not (self.root/(phase+".json")).is_file():
            _proposal_action("ACQUISIRE_INVENTARIO",folder_id=self.id,capture=str(self.root),
                fase=phase,tool="list_folder_page",args={"url":"https://drive.google.com/drive/folders/"+self.id,"page_size":100},
                istruzione="Seguire tutti i next_page_token, conservare le risposte; dopo ogni scrittura ricatturare entrambe le scansioni.")
        n=0 if phase=="prima" else 1
        control=self.root/"controllo-predicato.json"
        if control.exists() or control.is_symlink():
            # Reuse the already acquired KDD-24 verifier unchanged.
            # Separate instances retain membership in each independent scan.
            from kdd24_folder_proof import FolderProofReader
            reader=FolderProofReader(self.id,self.root)
            reader.scan=n-1
            rows=_complete_proposal_scan(reader)
            self._proof_readers[n]=reader
            return rows
        self.reader.scan=n-1
        return _complete_proposal_scan(self.reader)

    @property
    def after(self):
        if self._after is None:self._after=self._scan("dopo")
        return self._after

    @staticmethod
    def _named(rows,name):
        matches=[r for r in rows if r["name"]==name]
        if len(matches)>1:raise retriever.EvidenceFailure("NOME_DRIVE_AMBIGUO")
        return matches[0] if matches else None

    def named(self,name):
        before=self._named(self.before,name)
        if before is None and self._named(self.after,name) is not None:
            raise retriever.EvidenceFailure("INVENTARIO_PROPOSTA_MUTATO_RICATTURARE")
        return before

    def _point(self,row,n):
        ident=row["id"];phase=("prima-prove","dopo-prove")[n]
        path=self.root/phase/(ident+".json")
        if not path.is_file():
            _proposal_action("ACQUISIRE_METADATI",folder_id=self.id,file_id=ident,nome=row["name"],
                fase=phase,capture=str(self.root),tool="get_file_metadata",
                args={"fileId":ident,"fields":POINT_FIELDS},
                query=None if n in self._proof_readers else _candidate_query(self.id,row["name"]),
                istruzione=("Conservare i metadati puntuali originali; il predicato della cartella è già verificato."
                    if n in self._proof_readers else "Se manca trashed, usare il controllo KDD-24 della cartella; la ricerca esatta non è obbligatoria."))
        receipt=_read_json(path,retriever.MAX_METADATA_BYTES,"PROVE_CANDIDATO_CONNETTORE_ASSENTI")
        if n in self._proof_readers:
            point,evidence=self._proof_readers[n].attest_candidate(row,timeout=retriever.MAX_SECONDS)
            if set(evidence)!={"cartella","cestino"}:
                raise retriever.EvidenceFailure("PROVENIENZA_PROPOSTA_NON_ATTESTATA")
            # Normalize only the attested predicates, never the raw capture.
            # An empty exact-name search contributes no evidence. A positive
            # search, if supplied, must still be consistent.
            point=dict(point,parents=[self.id],trashed=False)
            search=receipt.get("search")
            if search is not None:
                if (not isinstance(search,dict) or search.get("query")!=_candidate_query(self.id,row["name"])
                        or not isinstance(search.get("results"),list) or search.get("next_page_token") is not None):
                    raise retriever.EvidenceFailure("FILTRO_CANDIDATO_CONNETTORE_NON_DOCUMENTATO")
                if search["results"]:
                    point=proposal_metadata_from_connector(point,self.id,row["name"],search=search)
            return point
        self.reader.scan=n
        try:
            point,evidence=self.reader.attest_candidate(row,timeout=retriever.MAX_SECONDS)
        except retriever.EvidenceFailure as exc:
            # Missing provider predicates are not evidence of deletion.
            # Only request the existing proof; never invent or infer it.
            if str(exc) not in ("STATO_CESTINO_NON_ATTESTATO_DAL_CONNETTORE",
                                "FILTRO_CANDIDATO_CONNETTORE_NON_DOCUMENTATO"):
                raise
            metadata=_normalize_metadata(receipt.get("metadata"))
            if metadata.get("trashed") is not None:
                raise
            from kdd24_folder_proof import CONTROL_CURSOR
            _proposal_action("ACQUISIRE_CONTROLLO_PREDICATO",folder_id=self.id,capture=str(self.root),
                destinazione=str(self.root/"controllo-predicato.json"),tool="list_folder_page",
                args={"url":"https://drive.google.com/drive/folders/"+self.id,"page_size":100,"page_token":CONTROL_CURSOR},
                istruzione="Conservare error_code, error integrale e page_size del controllo KDD-24; ricatturare entrambe le scansioni e i metadati. Non creare ricevute artificiali.")
        if set(evidence)!={"cartella","cestino"}:
            raise retriever.EvidenceFailure("PROVENIENZA_PROPOSTA_NON_ATTESTATA")
        return proposal_metadata_from_connector(point,self.id,row["name"],search=receipt.get("search"))

    def read(self,ident):
        ident=_id(ident)
        a=self.before_ids.get(ident)
        if a is None or self._named(self.before,a["name"])!=a:
            raise retriever.EvidenceFailure("FILE_NON_PRESENTE_NELLA_PRIMA_SCANSIONE")
        first=self._point(a,0)
        path=self.root/"blobs"/ident
        if not path.is_file():
            _proposal_action("ACQUISIRE_BYTE",folder_id=self.id,file_id=ident,nome=a["name"],
                capture=str(self.root),destinazione=str(path),tool="fetch",
                args={"url":"https://drive.google.com/file/d/"+ident+"/view","download_raw_file":True,"include_base64":False},
                istruzione="Conservare il download integrale; ricatturare dopo.json e dopo-prove successivamente all'ultimo download.")
        size=retriever._candidate_size(retriever._file_metadata(first),retriever.MAX_BYTES)
        raw,_=retriever._checked_download(self.reader,retriever._file_metadata(first),size,time.monotonic()+retriever.MAX_SECONDS)
        b=self._named(self.after,a["name"])
        if b!=a:
            raise retriever.EvidenceFailure("FILE_MUTATO_O_NON_PRESENTE_NELLE_DUE_SCANSIONI")
        last=self._point(b,1)
        if first!=last:
            raise retriever.EvidenceFailure("METADATI_MUTATI_DURANTE_DOWNLOAD")
        return raw,last


class ProposalCaptureWriter:
    """Adapter of the existing archive-first bridge to a real chat's captures.

    Each invocation either proves an already completed phase or returns ONE
    connector action with exact target, expected old digest and bytes to send.
    After execution, the chat refreshes captures, then invokes again. This is
    not a journal or remote write API, and does not claim compare-and-swap.
    """
    def __init__(self,archive_folder,return_folder,capture):
        if archive_folder==return_folder:
            raise retriever.EvidenceFailure("ARCHIVIO_E_RITORNO_NON_DISTINTI")
        self.root=Path(capture)
        self.archive=ProposalFolder(archive_folder,self.root/"archive")
        self.return_id=_id(return_folder,minimum=6)
        self._returned=None
        self.last_current=None

    @property
    def returned(self):
        if self._returned is None:
            self._returned=ProposalFolder(self.return_id,self.root/"return")
        return self._returned

    def _upload(self,folder,name,raw,existing=None):
        import hashlib
        output=self.root/"output"
        output.mkdir(mode=0o700,parents=True,exist_ok=True)
        path=output/name
        # Workspace files are ephemeral; no upload action is claimed.
        fd=os.open(path,os.O_WRONLY|os.O_CREAT|os.O_TRUNC|os.O_NOFOLLOW,0o600)
        with os.fdopen(fd,"wb") as stream:
            os.fchmod(stream.fileno(),0o600)
            stream.write(raw)
        sha=hashlib.sha256(raw).hexdigest()
        args={"mime_type":"application/json"}
        if existing is None:
            args.update(parent_folder_id=folder.id,file_name=name)
            tool="upload_file"
        else:
            args.update(fileId=existing["id"])
            tool="update_file"
        _proposal_action("SCRITTURA_CONNETTORE_DA_ESEGUIRE",tool=tool,args=args,
            file_locale=str(path),richiede_file_uri=True,sha256_byte=sha,dimensione_byte=len(raw),folder_id=folder.id,nome=name,
            precedente_sha256=(hashlib.sha256(self.last_current).hexdigest() if self.last_current is not None and folder.id==self.return_id else None),
            istruzione="Usare riferimento file effettivo, non il segnaposto. Verificare nuovamente unicità e versione corrente prima della scrittura; poi rifare le catture e rileggere i byte. Non ripetere una scrittura incerta prima del readback.")

    def create_or_read_original(self,folder,name,raw):
        assert folder==self.archive.id
        from scripts import kdd_bridge_g2 as bridge
        existing=self.archive.named(name)
        prior=self.archive.named(bridge.proposal_archive_name(bridge.strict_json(raw),raw,legacy=True))
        interim=self.archive.named(bridge.proposal_archive_name(bridge.strict_json(raw),raw,prior=True))
        # Le denominazioni corrente e intermedia coincidono senza variazioni.
        if len({row["id"] for row in (existing,prior,interim) if row is not None})>1:
            raise retriever.EvidenceFailure("DOPPIO_ORIGINALE")
        existing=existing or prior or interim
        if existing is None:self._upload(self.archive,name,raw)
        return existing["id"]

    def read(self,ident):
        return self.archive.read(ident)

    def current(self,folder,name):
        assert folder==self.returned.id
        existing=self.returned.named(name)
        self.last_current=None if existing is None else self.returned.read(existing["id"])[0]
        return self.last_current

    def replace_current(self,folder,name,raw):
        assert folder==self.returned.id
        self._upload(self.returned,name,raw,self.returned.named(name))


def proposal_deposit_step(proposal,origin,*,archive_folder,return_folder,capture,economic_evidence=None,now=None):
    """Return a machine-readable next action or the verified final state."""
    from scripts import kdd_bridge_g2 as bridge
    bridge.prepare_drive_proposal(proposal,origin,economic_evidence=economic_evidence,now=now)
    try:
        writer=ProposalCaptureWriter(archive_folder,return_folder,capture)
        result=bridge.deposit_drive_proposal(writer,proposal,origin,archive_folder=archive_folder,
                 return_folder=return_folder,economic_evidence=economic_evidence,now=now)
        if result["stato"]=="GIA_CORRENTE":
            result["stato"]="ORIGINALE_E_RITORNO_VERIFICATI_SU_DRIVE"
        return result
    except ProposalAction as step:
        return step.result



class ObservationFolders:
    """Unione per lettura. Ogni prova resta vincolata alla propria cartella."""
    def __init__(self, folders):
        self.folders=folders
        if len({f.id for f in folders})!=len(folders):
            raise retriever.EvidenceFailure("CARTELLE_NON_DISTINTE")
        self.before=self._rows("before")
        self.before_ids={r["id"]:r for r in self.before}

    def _rows(self,phase):
        rows=[r for f in self.folders for r in getattr(f,phase)]
        if len({r["id"] for r in rows})!=len(rows):
            raise retriever.EvidenceFailure("ID_IN_PIU_CARTELLE")
        return rows

    @property
    def after(self):
        return self._rows("after")

    def named(self,name):
        first=ProposalFolder._named(self.before,name)
        if first!=ProposalFolder._named(self.after,name):
            raise retriever.EvidenceFailure("INVENTARIO_MUTATO")
        return first

    def read(self,ident):
        item=self.before_ids[ident]
        if self.named(item["name"])!=item:
            raise retriever.EvidenceFailure("NOME_NON_UNIVOCO")
        return next(f for f in self.folders if ident in f.before_ids).read(ident)


def observation_sources(root,technical,dossiers=None,updates=None):
    if bool(dossiers)!=bool(updates):
        raise ValueError("Indicare entrambe le cartelle mobili")
    folders=[ProposalFolder(technical,Path(root)/"observations")]
    if not dossiers:
        return folders[0]
    return ObservationFolders(folders+[ProposalFolder(dossiers,Path(root)/"dossiers"),
                                       ProposalFolder(updates,Path(root)/"updates")])


def _stable_publications(folder):
    from scripts import kdd_drive_index as idx
    def inventory(rows):
        retriever.check_publications(rows)
        return {r["id"]:r for r in rows if any(pattern.fullmatch(r["name"])
                for pattern in (idx.DOSSIER,idx.INDEX,idx.LEGACY,idx.ECONOMIC))}
    if inventory(folder.before)!=inventory(folder.after):
        raise retriever.EvidenceFailure("INVENTARIO_MUTATO_RICATTURARE")


def dossier_step(folder, ident=None, *, now=None):
    """L'ID viene dal link selezionato. Il tempo Drive non ordina le versioni."""
    from scripts import kdd_bridge_g2 as bridge, kdd_drive_index as idx
    _stable_publications(folder)
    if ident is None:
        key=idx.latest_index_key(r["name"] for r in folder.before)
        if not key:
            raise ValueError("Indice assente")
        match=folder.named(idx.names(*key)[1])
        manifest=bridge.strict_json(folder.read(match["id"])[0])
        idx.check_index(manifest,*key)
        target=folder.named(manifest["dossier"])
        if not target:
            raise ValueError("Dossier in transito")
        ident=target["id"]
        if key!=idx.latest_index_key(r["name"] for r in folder.after):
            raise ValueError("Versione mutata")
    data,meta=folder.read(ident)
    bundle=bridge.strict_json(data)
    if data!=bridge.canonical(bundle)+b"\n":
        raise ValueError("Byte non canonici")
    name,index_name,body=idx.publication(bundle,data)
    legacy=meta["name"]=="kdd_handoff_"+bridge.digest(bundle)+".json"
    if not legacy:
        if meta["name"]!=name:
            raise ValueError("Nome incoerente")
        row=folder.named(index_name)
        if not row or folder.read(row["id"])[0]!=idx.canonical(body)+b"\n":
            raise ValueError("Indice assente o discordante")
    return {"stato":"STORICO_SENZA_INDICE" if legacy else "VERIFICATO",
            "id":ident,"nome":meta["name"],"dimensione_byte":len(data),
            "sha256_byte":body["sha256_byte"],"versione":meta.get("version"),
            "contesto_kdd":bridge.read_context(bundle,now=now)}


def _proposal_origin(folder, proposal):
    """Select the bound origin, never substitute the newest dossier."""
    import hashlib
    from scripts import kdd_bridge_g2 as bridge, kdd_drive_index as idx
    _stable_publications(folder)
    snap=bridge.instant(proposal["snapshot_utc"])
    created=bridge.instant(proposal["creato_utc"])
    originals=[]
    for row in folder.before:
        name=row["name"];match=idx.INDEX.fullmatch(name)
        if match:
            prepared=bridge.instant(idx.prepared_from_stamp(match[1]))
            if not snap<=prepared<=created:continue
            raw,_=folder.read(row["id"])
            manifest=bridge.strict_json(raw)
            idx.check_index(manifest,*match.groups())
            if raw!=idx.canonical(manifest)+b"\n":
                raise retriever.EvidenceFailure("INDICE_ORIGINE_NON_CANONICO")
            if manifest["snapshot_id"]!=proposal["snapshot_id"]:continue
            file=folder.named(manifest["dossier"])
            if file is None:raise retriever.EvidenceFailure("DOSSIER_ORIGINE_MANCANTE")
            data,_=folder.read(file["id"])
            if len(data)!=manifest["dimensione_byte"] or hashlib.sha256(data).hexdigest()!=manifest["sha256_byte"]:
                raise retriever.EvidenceFailure("BYTE_DOSSIER_ORIGINE_DISCORDANTI")
            bundle=bridge.strict_json(data)
            if (idx.publication(bundle,data)[2]!=manifest or data!=bridge.canonical(bundle)+b"\n" or bridge.digest(bundle)!=manifest["dossier_sha256"]
                    or bundle["packet_sha256"]!=manifest["snapshot_id"]
                    or bridge.instant(bundle["packet"]["rilevazione_kdd_utc"])!=bridge.instant(manifest["snapshot_utc"])
                    or bridge.instant(bundle["preparato_utc"])!=prepared):
                raise retriever.EvidenceFailure("DOSSIER_ORIGINE_DISCORDE")
            originals.append(bundle)
        elif idx.LEGACY.fullmatch(name):
            raw,_=folder.read(row["id"])
            bundle=bridge.strict_json(raw)
            if name!="kdd_handoff_"+bridge.digest(bundle)+".json":
                raise retriever.EvidenceFailure("DOSSIER_LEGACY_DISCORDE")
            if bundle.get("packet_sha256")==proposal["snapshot_id"]:
                originals.append(bundle)
    for row in folder.after:
        if row["id"] in folder.before_ids:continue
        name=row["name"];m=idx.INDEX.fullmatch(name)
        if idx.LEGACY.fullmatch(name) or (m and snap<=bridge.instant(idx.prepared_from_stamp(m[1]))<=created):
            raise retriever.EvidenceFailure("INVENTARIO_ORIGINE_MUTATO_RICATTURARE")
    if not originals or len({bridge.digest(x) for x in originals})!=1:
        raise retriever.EvidenceFailure("ORIGINE_PROPOSTA_ASSENTE_O_AMBIGUA")
    origin=originals[0]
    bridge.read_context(origin,now=created)
    return origin


def _proposal_evidence(folder,proposal):
    from scripts import kdd_bridge_g2 as bridge, kdd_drive_index as idx
    expected=proposal.get("evidenze_sha256")
    if expected is None:return None
    rows=[row for row in folder.before if (m:=idx.ECONOMIC.fullmatch(row["name"])) and m[2]==expected]
    if len(rows)!=1:raise retriever.EvidenceFailure("EVIDENZA_ORIGINE_ASSENTE_O_AMBIGUA")
    raw,_=folder.read(rows[0]["id"])
    if [row for row in folder.after if (m:=idx.ECONOMIC.fullmatch(row["name"])) and m[2]==expected]!=rows:
        raise retriever.EvidenceFailure("INVENTARIO_EVIDENZA_MUTATO_RICATTURARE")
    obj=bridge.strict_json(raw)
    if (bridge.digest(obj)!=expected or raw!=bridge.canonical(obj)+b"\n"
            or rows[0]["name"] not in (idx.economic_name(obj["request_id"],expected),
                idx.economic_name(obj["request_id"],expected,obj["pubblico"]["ticker_utc"]))):
        raise retriever.EvidenceFailure("EVIDENZA_ORIGINE_DISCORDE")
    return obj


def proposal_original_step(*,archive_folder,proposal_id,capture,now=None):
    """Read the selected archived original without changing the current slot."""
    from scripts import kdd_bridge_g2 as bridge
    try:
        folder=ProposalFolder(archive_folder,Path(capture)/"archive")
        raw,meta=folder.read(proposal_id)
        ref=bridge.proposal_archive_reference(raw,meta,archive_folder,now=now)
        obj=bridge.strict_json(raw)
        return {"stato":"ORIGINALE_PROPOSTA_VERIFICATO","archivio":ref,
                "file_locale":str(folder.root/"blobs"/proposal_id),
                "versione_sha256":bridge.digest(obj),"snapshot_id":obj["snapshot_id"],
                "snapshot_utc":obj["snapshot_utc"],"evidenze_sha256":obj.get("evidenze_sha256"),
                "orizzonte_utc":obj.get("confronto_prospettico",{}).get("orizzonte_utc")}
    except ProposalAction as step:return step.result

def proposal_review_step(*,archive_folder,proposal_id,observation_folder,capture,
                         origin=None,economic_evidence=None,now=None,allow_partial=False,dossiers=None,updates=None):
    """Recover the chosen original, then enumerate ALL observation candidates.

    Only dated dossier preparation BEFORE horizon is a safe name-only
    exclusion. Economic and history names carry no observation clock; fetch
    their original contents rather than inferring it from Drive modification.
    A partial review names every not-acquired candidate; never attests global
    first observation or continuity of monitoring.
    """
    from scripts import kdd_bridge_g2 as bridge, kdd_drive_index as idx
    try:
        archive=ProposalFolder(archive_folder,Path(capture)/"archive")
        raw,meta=archive.read(proposal_id)
        bridge.proposal_archive_reference(raw,meta,archive_folder,now=now)
        proposal=bridge.strict_json(raw)
        folder=observation_sources(capture,observation_folder,dossiers,updates)
        _stable_publications(folder)
        if origin is None:origin=_proposal_origin(folder,proposal)
        if economic_evidence is None:economic_evidence=_proposal_evidence(folder,proposal)
        bridge.validate_proposal(proposal,origin,economic_evidence=economic_evidence,now=now)
        comp=bridge.prospective_comparison(proposal,origin,economic_evidence=economic_evidence)
        if comp["stato"]!="SIMULAZIONE_NON_APPROVATA":
            return bridge.review_drive_proposal(raw,meta,archive_folder,origin,[],economic_evidence=economic_evidence,now=now)
        # Plan from the first inventory; compare the terminal inventory only
        # after raw downloads. Newly visible candidates are not silently omitted.
        rows={r["id"]:r for r in folder.before}
        missing=[];count=0
        horizon=bridge.instant(comp["orizzonte_utc"])
        def relevant_name(name):
            d=idx.DOSSIER.fullmatch(name)
            if d and bridge.instant(idx.prepared_from_stamp(d[1]))<horizon:return False
            return bool(d or idx.LEGACY.fullmatch(name) or idx.ECONOMIC.fullmatch(name)
                    or re.fullmatch(r"kdd_history_v001_[0-9a-f]{64}_[0-9a-f]{64}\.json",name))
        def observations():
            nonlocal count
            for ident,row in sorted(rows.items()):
                name=row["name"]
                if not relevant_name(name):continue
                count+=1
                try:
                    data,_=folder.read(ident)
                except ProposalAction:
                    if not allow_partial:raise
                    missing.append(name+" ["+ident+"]")
                except (retriever.EvidenceFailure,OSError,ValueError):
                    if not allow_partial:raise
                    missing.append(name+" ["+ident+"]")
                else:
                    yield name,data
            for row in folder.after:
                if row["id"] in rows or not relevant_name(row["name"]):continue
                count+=1;missing.append(row["name"]+" ["+row["id"]+"]")
            if missing and not allow_partial:
                raise retriever.EvidenceFailure("INVENTARIO_OSSERVAZIONI_MUTATO_RICATTURARE")
        result=bridge.review_drive_proposal(raw,meta,archive_folder,origin,observations(),
                 economic_evidence=economic_evidence,now=now,missing_files=missing)
        if "copertura_ricerca" in result:
            result["copertura_ricerca"].update(cartella_osservazioni=observation_folder,
                candidati_inventariati=count,
                inventario=("CANDIDATI_VISIBILI_ESAMINATI; CONTINUITA_MONITORAGGIO_NON_ATTESTATA"
                  if not missing else "INVENTARIO_CON_LACUNE; PRIMA_GLOBALE_NON_ATTESTATA"))
        return result
    except ProposalAction as step:
        return step.result


def plan_downloads(reader: ConnectorCaptureReader, *, needs_evidence: bool = False,
                   economic_request_id=None) -> dict:
    deadline = time.monotonic() + retriever.MAX_SECONDS
    inventory, _ = retriever._inventory(
        reader, reader.folder_id, deadline, attest_current=True,
        economic_request_id=economic_request_id)
    if economic_request_id is not None:
        files=retriever.economic_candidates(inventory)
        if needs_evidence:
            return {"stato":"PIANO_PROVE","file":[
                {"id":f["id"],"nome":f["name"],"fields":POINT_FIELDS,
                 "query":_candidate_query(reader.folder_id,f["name"])} for f in files]}
        files=[reader.attest_candidate(f,timeout=retriever._remaining(deadline))[0] for f in files]
        sizes=[retriever._candidate_size(f,retriever.MAX_BYTES) for f in files]
        if sum(sizes)>retriever.MAX_TOTAL_BYTES:raise retriever.EvidenceFailure("LIMITE_BYTE_RECUPERO")
        return {"stato":"PIANO_DOWNLOAD","file":[
            {"id":f["id"],"nome":f["name"],"dimensione_byte":size,
             "controllo_versione":f["version"] is not None or f["headRevisionId"] is not None}
            for f,size in zip(files,sizes)]}
    selected = retriever._select_candidates(inventory)
    if needs_evidence:
        return {"stato": "PIANO_PROVE", "file": [
            {"id": file["id"], "nome": file["name"], "fields": POINT_FIELDS,
             "query": _candidate_query(reader.folder_id, file["name"])}
            for file in selected[2] + selected[3]
        ]}
    (_, _, indices, dossiers), _ = retriever._attest_current(
        selected, reader.attest_candidate, deadline)
    index_sizes, dossier_sizes = retriever._current_sizes(indices, dossiers)
    return {"stato": "PIANO_DOWNLOAD", "file": [
        {"id": file["id"], "nome": file["name"], "dimensione_byte": size,
         "controllo_versione": file["version"] is not None or file["headRevisionId"] is not None}
        for file, size in zip(indices + dossiers, index_sizes + dossier_sizes)
    ]}



def proposal_cli(argv=None):
    from scripts import kdd_bridge_g2 as bridge
    parser=argparse.ArgumentParser(description="KDD-25/26/29: procedura con connettore Drive esistente")
    parser.add_argument("action",choices=("dossier","proposal-deposit","proposal-original","proposal-review"))
    parser.add_argument("--capture",type=Path,required=True)
    parser.add_argument("--archive-folder")
    parser.add_argument("--dossiers")
    parser.add_argument("--updates")
    parser.add_argument("--file-id")
    parser.add_argument("--return-folder")
    parser.add_argument("--observation-folder")
    parser.add_argument("--proposal",type=Path)
    parser.add_argument("--proposal-id")
    parser.add_argument("--origin",type=Path)
    parser.add_argument("--economic-evidence",type=Path)
    parser.add_argument("--allow-partial",action="store_true")
    args=parser.parse_args(argv)
    def document(path):
        return bridge.strict_json(_read_local(path,bridge.MAX_BYTES,"DOCUMENTO_ASSENTE")) if path else None
    try:
        if args.action=="dossier":
            if not args.observation_folder:parser.error("--observation-folder richiesto")
            try:
                result=dossier_step(observation_sources(args.capture,args.observation_folder,args.dossiers,args.updates),args.file_id)
            except ProposalAction as step:
                result=step.result
        elif not args.archive_folder:
            parser.error("--archive-folder richiesto")
        elif args.action=="proposal-deposit":
            if not args.proposal or not args.origin or not args.return_folder or args.allow_partial:
                parser.error("deposito: --proposal --origin --return-folder obbligatori; nessun parziale")
            result=proposal_deposit_step(document(args.proposal),document(args.origin),
                archive_folder=args.archive_folder,return_folder=args.return_folder,
                capture=args.capture,economic_evidence=document(args.economic_evidence))
        elif args.action=="proposal-original":
            if not args.proposal_id:parser.error("--proposal-id obbligatorio")
            result=proposal_original_step(archive_folder=args.archive_folder,
                proposal_id=args.proposal_id,capture=args.capture)
        else:
            if not args.proposal_id or not args.observation_folder:
                parser.error("--proposal-id e --observation-folder obbligatori")
            result=proposal_review_step(archive_folder=args.archive_folder,proposal_id=args.proposal_id,
                observation_folder=args.observation_folder,capture=args.capture,
                origin=document(args.origin),economic_evidence=document(args.economic_evidence),
                allow_partial=args.allow_partial,dossiers=args.dossiers,updates=args.updates)
    except (retriever.EvidenceFailure,ValueError,OSError,TypeError,KeyError,RecursionError) as exc:
        print(json.dumps({"stato":"STOP_PROPOSTA_NON_VERIFICABILE","codice":str(exc)},ensure_ascii=False))
        return 2
    print(json.dumps(result,ensure_ascii=False,allow_nan=False))
    return 0

def main() -> int:
    import sys
    if len(sys.argv)>1 and sys.argv[1].startswith("proposal-"):
        return proposal_cli(sys.argv[1:])
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("action", choices=("select", "plan", "validate"))
    parser.add_argument("folder_id")
    parser.add_argument("capture", type=Path)
    parser.add_argument("--economic-request")
    parser.add_argument("--origin",type=Path)
    parser.add_argument("--origin-sha256")
    args = parser.parse_args()
    try:
        reader = ConnectorCaptureReader(args.folder_id, args.capture)
        if args.action!="validate":
            result=plan_downloads(reader,needs_evidence=args.action=="select",
                                  economic_request_id=args.economic_request)
        elif args.economic_request:
            if args.origin is None or not args.origin_sha256:
                raise retriever.EvidenceFailure("ORIGINE_CONOSCITIVA_ASSENTE")
            origin=retriever._canonical_object(_read_local(args.origin,retriever.MAX_BYTES,"ORIGINE_ASSENTE"))
            result=retriever.kdd_get_economic_evidence(reader,reader.folder_id,origin,args.economic_request,
                                                       expected_origin_sha=args.origin_sha256)
        else:
            result=retriever.kdd_get_latest_verified_dossier(reader,reader.folder_id)
    except retriever.EvidenceFailure as exc:
        result = retriever._presentation(retriever.UNVERIFIABLE, str(exc))
    except (OSError, ValueError, RecursionError):
        result = retriever._presentation(retriever.ACCESS, "CATTURA_CONNETTORE_NON_LEGGIBILE")
    print(retriever.canonical(result).decode("utf-8"))
    return 0 if result["stato"] in ("PIANO_PROVE", "PIANO_DOWNLOAD", retriever.RECOVERED, retriever.STALE, "EVIDENZA_RECUPERATA","EVIDENZA_DA_AGGIORNARE","EVIDENZA_PARZIALE") else 2


if __name__ == "__main__":
    raise SystemExit(main())
