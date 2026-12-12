#!/usr/bin/env python3
"""KDD: controllo strutturale dei 29 requisiti e del perimetro delle PR.

Non certifica l'autorità dell'autore, l'effettiva esecuzione dei collaudi o
l'utilità economica. La cronologia dei documenti è in Git, non nel README.
"""
from __future__ import annotations

import argparse
import os
from pathlib import Path
import re
import subprocess
import sys

TITLES = ["Kraken BalanceEx read-only, 10 posizioni","Patrimonio strategico gestito asset per asset","T0 convenzionale e registrazione dei movimenti","Analisi concentrazione e allocazione patrimonio","Disponibilità e finanziamento flessibile delle opportunità Spot, con alternative e costi","Kraken Spot: catalogo e scelta coppie","Scanner opportunità in diversi regimi","Quattro timeframe per ogni posizione","Grafici reali 15m/1H/4H/1D","EMA20/50, pivot, swing S/R","Figure candlestick nel contesto","Book Kraken, spread, profondità, costi FX","Benchmark Binance Spot","Delta spot, esecuzioni Kraken Trades","OI e CVD derivati","Funding, liquidazioni, heatmap, whale trades, Volume Profile","Identità asset, contract, chain e dati on-chain","Tokenomics, supply, unlock, vesting, diluizione","Metriche DeFi (TVL, fees/revenue), DEX liquidity/bridge","Notizie specifiche ai token e fonti primarie","Macroeconomia, geopolitica e scenari","Riconoscimento dei regimi di mercato","GPT interpretazione in chat, intero portafoglio","Catena diretta GPT-chat → Samsung → browser","Proposta unica in cima, comprensibile su mobile","Archivio delle proposte e riesame","Aggiornamento ricorrente, sorveglianza, alert","Futures long/short, margine, funding e rischio collaterale","Effettiva utilità economica e qualità della proposta"]
ALLOWED = frozenset({
    "PRESENTE_DA_ACCETTARE", "PARZIALE", "DA_REALIZZARE",
    "SPERIMENTALE", "USO_LIMITATO", "NON_DIMOSTRATO", "COMPLETO"
})
TABLE_HEADER = ("| Casella / ID immutabile | Requisito dell'autore | "
                "Stato di completamento | Evidenza acquisita | Lavoro residuo o perimetro accettato |")
# Compatibilità esclusivamente per leggere la base Git precedente alla riforma.
LEGACY_TABLE_HEADER = ("| Casella / ID immutabile | Requisito dell'autore | "
                       "Stato di completamento | Fatto verificato (fotografia 02/11) | "
                       "Lavoro ancora da svolgere |")
LEGACY_KDD26 = "Approvazione, eventi storici e riesame"
ROW = re.compile(r"^\|\s*- \[([ x])\] (KDD-\d{2})\s*\|\s*(.*?)\s*"
                 r"\|\s*([A-Z_]+)\s*\|\s*(.*?)\s*\|\s*(.*?)\s*\|$")
CANONICAL = frozenset({"README.md", "GOVERNO_KDD.md", "ROADMAP_KDD.md",
                       "SUBENTRO_SUPERVISIONE_APICALE.md"})
CONTRACT = frozenset({"scripts/check_roadmap_contract.py", "scripts/test_roadmap_contract.py"})


class GateError(ValueError):
    pass


def plain(text: str) -> str:
    return re.sub(r"[\x60*]", "", text).strip()


def parse(text: str, *, legacy_base: bool = False) -> dict[str, tuple[str, str, str, str, str]]:
    """Preserva identità, stati, perimetri e riferimenti probatori delle 29 righe."""
    header = TABLE_HEADER
    legacy = legacy_base and TABLE_HEADER not in text and LEGACY_TABLE_HEADER in text
    if legacy:
        header = LEGACY_TABLE_HEADER
    if text.count(header) != 1 or (not legacy and LEGACY_TABLE_HEADER in text):
        raise GateError("Intestazione checklist assente, doppia o superata")
    lines = text[text.index(header):].splitlines()
    region = []
    for line in lines:
        if not line.startswith("|"):
            break
        region.append(line)
    if len(region) != 31 or region[1].strip() != "| --- | --- | --- | --- | --- |":
        raise GateError("La checklist deve contenere esattamente 29 righe")
    if len(re.findall(r"(?m)^\|\s*- \[[ x]\] KDD-\d{2}\s*\|", text)) != 29:
        raise GateError("Checklist duplicata o righe esterne alla tabella")
    result = {}
    for i, line in enumerate(region[2:], 1):
        m = ROW.fullmatch(line.strip())
        if not m:
            raise GateError(f"Riga {i}: sintassi non valida")
        checked, ident, label, state, evidence, gap = m.groups()
        expected = f"KDD-{i:02d}"
        if ident != expected:
            raise GateError(f"Identificativo {ident}, atteso {expected}")
        title = LEGACY_KDD26 if legacy and i == 26 else TITLES[i - 1]
        if plain(label) != title:
            raise GateError(f"{ident}: requisito modificato o eliminato")
        if state not in ALLOWED or (checked == "x") != (state == "COMPLETO"):
            raise GateError(f"{ident}: stato o casella incoerenti")
        if len(evidence.strip()) < 18 or len(gap.strip()) < 15:
            raise GateError(f"{ident}: evidenza o lavoro residuo/perimetro mancanti")
        if state == "COMPLETO":
            if not re.search(r"PROVA:\s*\S.{10,}", evidence) or not re.search(r"GO-AUTORE:\s*\S.{8,}", evidence):
                raise GateError(f"{ident}: chiusura senza prova e GO dell'autore")
        result[ident] = (checked, label.strip(), state, evidence.strip(), gap.strip())
    return result


def git(*args: str) -> str:
    proc = subprocess.run(["git", *args], text=True, capture_output=True)
    if proc.returncode:
        raise GateError(f"git {' '.join(args[:2])}: {proc.stderr.strip()[:250]}")
    return proc.stdout


def field(body: str, name: str) -> str:
    vals = re.findall(rf"(?m)^{re.escape(name)}:\s*(.+)\s*$", body)
    if len(vals) != 1 or len(vals[0].strip()) < (6 if name == "ROADMAP-IDS" else 9):
        raise GateError(f"PR: campo {name} assente o ambiguo")
    return vals[0].strip()


def check_pr(base: str, head: str, body: str, *, pr_number: str | None = None) -> dict:
    """Controlla il diff effettivo, non una seconda registrazione nella Roadmap."""
    if not re.fullmatch(r"[a-f0-9]{40}", base) or not re.fullmatch(r"[a-f0-9]{40}", head):
        raise GateError("PR: riferimenti Git SHA esatti richiesti")
    current = git("show", f"{head}:ROADMAP_KDD.md")
    preceding = git("show", f"{base}:ROADMAP_KDD.md")
    now, before = parse(current), parse(preceding, legacy_base=True)
    changed = {k for k in now if now[k] != before[k]}
    files = set(git("diff", "--name-only", base, head).splitlines())
    if not files:
        raise GateError("PR senza diff")
    mode = field(body, "ROADMAP-MODALITA")
    raw_ids = field(body, "ROADMAP-IDS")
    ids = [] if raw_ids == "NESSUNO" else [x.strip() for x in raw_ids.split(",")]
    if len(ids) != len(set(ids)) or any(x not in now for x in ids):
        raise GateError("ROADMAP-IDS: identificativi duplicati o inesistenti")
    field(body, "MANDATO-AUTORE")
    field(body, "PROVE")
    if field(body, "GO-MERGE") not in ("PENDENTE - SERVE DECISIONE ESPLICITA DELL'AUTORE",
                                       "RICHIESTO - NON EQUIVALE AD AUTORIZZAZIONE"):
        raise GateError("GO-MERGE resta una decisione dell'autore")
    if mode == "DOCUMENTALE":
        if not files & CANONICAL or files - CANONICAL - CONTRACT:
            raise GateError("PR documentale mescolata a modifiche applicative")
        if set(ids) != changed:
            raise GateError("ROADMAP-IDS non corrisponde alle righe modificate")
        for key in changed:
            if now[key][2] == "COMPLETO" and before[key][2] != "COMPLETO":
                raise GateError(f"{key}: nuova accettazione da registrare dalla Supervisione dopo GO autore")
        if LEGACY_TABLE_HEADER in preceding and any(now[k][2] != before[k][2] for k in now):
            raise GateError("Riorganizzazione: preservare tutti gli stati acquisiti")
    elif mode == "TECNICA-SENZA-MODIFICA":
        if files & CANONICAL or current != preceding or not ids:
            raise GateError("PR tecnica: documenti canonici invariati e requisiti espliciti")
    else:
        raise GateError("ROADMAP-MODALITA non riconosciuta")
    return {"changed_ids": sorted(changed), "declared_ids": sorted(ids),
            "mode": mode, "files": sorted(files)}


def main() -> int:
    parser = argparse.ArgumentParser()
    parser.add_argument("--roadmap", default="ROADMAP_KDD.md")
    parser.add_argument("--check-pr", action="store_true")
    args = parser.parse_args()
    try:
        entries = parse(Path(args.roadmap).read_text(encoding="utf-8"))
        print(f"KDD roadmap: {len(entries)}/29 identità integre, "
              f"{sum(x[2]=='COMPLETO' for x in entries.values())} chiuse")
        if args.check_pr:
            result = check_pr(os.environ.get("KDD_BASE_SHA", ""),
                              os.environ.get("KDD_HEAD_SHA", ""),
                              os.environ.get("KDD_PR_BODY", ""))
            print(f"PR {result['mode']}: {len(result['files'])} file; GO-MERGE resta umano.")
    except (GateError, OSError, UnicodeError) as exc:
        print(f"STOP ROADMAP: {exc}", file=sys.stderr)
        return 2
    return 0


if __name__ == "__main__":
    sys.exit(main())
