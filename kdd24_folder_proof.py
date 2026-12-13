"""Experimental Work bridge for a positively filtered Drive folder inventory."""
from __future__ import annotations

import argparse
import json
from pathlib import Path
import re
from urllib.parse import parse_qs, urlsplit

from scripts import kdd_drive_connector as capture_reader
from scripts import kdd_gpt_drive_retriever as kdd


CONTROL_CURSOR = "kdd-g0-invalid-continuation-token"


def check_folder_query(receipt, folder_id):
    """Check the provider request URL disclosed by an invalid-cursor control."""
    failure = kdd.EvidenceFailure("PREDICATO_CARTELLA_DRIVE_NON_ATTESTATO")
    error = receipt.get("error")
    if receipt.get("error_code") != "INVALID_ARGUMENT" or not isinstance(error, str):
        raise failure
    match = re.search(r"Request URL:\s*(\S+)", error)
    if not match or "HTTPError: 400:" not in error or "'location': 'pageToken'" not in error:
        raise failure
    url = urlsplit(match[1])
    params = parse_qs(url.query)
    if (url.scheme != "https" or url.netloc != "www.googleapis.com"
            or url.path != "/drive/v3/files"
            or params.get("q") != [f"'{folder_id}' in parents and trashed=false"]
            or params.get("pageToken") != [CONTROL_CURSOR]
            or "incompleteSearch" not in params.get("fields", [""])[0].split(",")
            or len(params.get("pageSize", [])) != 1):
        raise failure
    page_size = params["pageSize"][0]
    if not page_size.isdecimal() or int(page_size) != receipt.get("page_size"):
        raise failure
    return int(page_size)


class FolderProofReader(capture_reader.ConnectorCaptureReader):
    def __init__(self, folder_id, directory):
        super().__init__(folder_id, directory)
        self.listed = set()
        self.page_size = None

    def list_page(self, page_token, *, timeout):
        if page_token is None:
            control = capture_reader._read_json(
                self.capture / "controllo-predicato.json", kdd.MAX_METADATA_BYTES,
                "PREDICATO_CARTELLA_DRIVE_NON_ATTESTATO")
            self.page_size = check_folder_query(control, self.folder_id)
            self.listed.clear()
        result = super().list_page(page_token, timeout=timeout)
        if len(result["files"]) > self.page_size:
            raise kdd.EvidenceFailure("PAGINA_CARTELLA_DRIVE_DISCORDE")
        self.listed.update(row["id"] for row in result["files"])
        return result

    def attest_candidate(self, file, *, timeout):
        if file["id"] not in self.listed:
            raise kdd.EvidenceFailure("MEMBRO_LISTA_DRIVE_NON_ATTESTATO")
        phase = ("prima-prove", "dopo-prove")[self.scan]
        path = self.capture / phase / (capture_reader._id(file["id"]) + ".json")
        receipt = capture_reader._read_json(
            path, kdd.MAX_METADATA_BYTES, "PROVE_CANDIDATO_CONNETTORE_ASSENTI")
        point = capture_reader._normalize_metadata(receipt.get("metadata"))
        if (point["id"], point.get("name")) != (file["id"], file["name"]):
            raise kdd.EvidenceFailure("IDENTITA_METADATI_PUNTUALI_DISCORDE")
        if point.get("parents") != [self.folder_id]:
            raise kdd.EvidenceFailure("CARTELLA_ORIGINE_NON_ATTESTATA_DA_METADATI")
        if point.get("size") is None or file.get("size") is None:
            raise kdd.EvidenceFailure("DIMENSIONE_DRIVE_NON_ATTESTATA")
        capture_reader._known_provenance(point, self.folder_id)
        capture_reader._known_provenance(file, self.folder_id)
        resolved = dict(file)
        for key, value in point.items():
            if value is None:
                continue
            previous = resolved.get(key)
            if key == "size":
                previous = capture_reader._size_value(previous)
                value = capture_reader._size_value(value)
            if previous is not None and (previous != value or type(previous) is not type(value)):
                raise kdd.EvidenceFailure("METADATI_PUNTUALI_DISCORDI_DA_INVENTARIO")
            resolved[key] = value
        evidence = capture_reader._known_provenance(resolved, self.folder_id)
        evidence.setdefault("cestino", "APPARTENENZA_ELENCO_DRIVE_V3_TRASHED_FALSE")
        return resolved, evidence


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("action", choices=("select", "plan", "validate"))
    parser.add_argument("folder_id")
    parser.add_argument("capture", type=Path)
    args = parser.parse_args()
    try:
        reader = FolderProofReader(args.folder_id, args.capture)
        if args.action == "validate":
            result = kdd.kdd_get_latest_verified_dossier(reader, reader.folder_id)
        else:
            result = capture_reader.plan_downloads(reader, needs_evidence=args.action == "select")
    except kdd.EvidenceFailure as exc:
        result = kdd._presentation(kdd.UNVERIFIABLE, str(exc))
    except (OSError, ValueError, RecursionError):
        result = kdd._presentation(kdd.ACCESS, "CATTURA_CONNETTORE_NON_LEGGIBILE")
    print(json.dumps(result, ensure_ascii=True, separators=(",", ":")))
    return 0 if result["stato"] in ("PIANO_PROVE", "PIANO_DOWNLOAD", kdd.STALE, kdd.RECOVERED) else 2


if __name__ == "__main__":
    raise SystemExit(main())
