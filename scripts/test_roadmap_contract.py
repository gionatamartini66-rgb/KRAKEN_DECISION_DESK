"""Prove strutturali del governo KDD: nessuna API, dati privati o runtime."""
from pathlib import Path
import unittest
from unittest.mock import patch

from scripts import check_roadmap_contract as c


class RoadmapContractTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.current = Path("ROADMAP_KDD.md").read_text(encoding="utf-8")
        # Stato di prova indipendente dal progresso reale: i test restano
        # validi anche a 29/29 e non dipendono da vecchie registrazioni PR.
        rows = []
        for i, title in enumerate(c.TITLES, 1):
            ident = f"KDD-{i:02d}"
            checked = i in (1, 17)
            state = "COMPLETO" if checked else "PARZIALE"
            proof = ("PROVA: osservazione sintetica di test; GO-AUTORE: decisione sintetica di test"
                     if checked else "CODICE/TEST: evidenza sintetica del requisito")
            gap = "Perimetro accettato: fixture" if checked else "Residuo: collaudo funzionale sintetico"
            rows.append(f"| - [{'x' if checked else ' '}] {ident} | {title} | {state} | {proof} | {gap} |")
        cls.content = c.TABLE_HEADER + "\n| --- | --- | --- | --- | --- |\n" + "\n".join(rows) + "\n"

    def test_all_29_in_order(self):
        rows = c.parse(self.current)
        self.assertEqual(list(rows), [f"KDD-{i:02d}" for i in range(1, 30)])
        self.assertEqual([c.plain(x[1]) for x in rows.values()], c.TITLES)

    def test_missing_duplicate_reordered_and_rewritten_requirements(self):
        line = next(s for s in self.content.splitlines() if s.startswith("| - [x] KDD-17 |") or s.startswith("| - [ ] KDD-17 |"))
        for bad in (self.content.replace(line + "\n", "", 1),
                    self.content + "\n" + line + "\n",
                    self.content.replace("KDD-17 |", "KDD-16 |", 1),
                    self.content.replace("Quattro timeframe per ogni posizione", "Un timeframe facoltativo", 1),
                    self.content.replace(c.TITLES[4], "Liquidità prefissata a 150 EUR", 1),
                    self.content.replace(c.TITLES[25], c.LEGACY_KDD26, 1)):
            with self.subTest(case=bad[:40]), self.assertRaises(c.GateError):
                c.parse(bad)

    def test_checkbox_state_and_completion_evidence(self):
        row = next(s for s in self.content.splitlines() if "KDD-02 |" in s)
        for bad in (row.replace("- [ ]", "- [x]"),
                    row.replace("| PARZIALE |", "| COMPLETO |"),
                    row.replace("- [ ]", "- [x]").replace("| PARZIALE |", "| COMPLETO |")):
            with self.assertRaises(c.GateError):
                c.parse(self.content.replace(row, bad, 1))
        complete = next(s for s in self.content.splitlines() if "| COMPLETO |" in s)
        for marker in ("PROVA:", "GO-AUTORE:"):
            with self.assertRaises(c.GateError):
                c.parse(self.content.replace(complete, complete.replace(marker, "MANCANTE:"), 1))

    def test_legacy_only_for_base(self):
        legacy = self.content.replace(c.TABLE_HEADER, c.LEGACY_TABLE_HEADER).replace(c.TITLES[25], c.LEGACY_KDD26)
        with self.assertRaises(c.GateError):
            c.parse(legacy)
        self.assertEqual(len(c.parse(legacy, legacy_base=True)), 29)

    def gate(self, *, before=None, after=None, files="serve.py\n",
             mode="TECNICA-SENZA-MODIFICA", ids="KDD-25", mandate=True,
             proof=True, go=True):
        base, head = "a"*40, "b"*40
        before = self.content if before is None else before
        after = self.content if after is None else after
        values = {("show", f"{base}:ROADMAP_KDD.md"): before,
                  ("show", f"{head}:ROADMAP_KDD.md"): after,
                  ("diff", "--name-only", base, head): files}
        body = (f"ROADMAP-IDS: {ids}\n"
                f"ROADMAP-MODALITA: {mode}\n"
                + ("MANDATO-AUTORE: incarico espresso dell'autore\n" if mandate else "")
                + ("PROVE: riscontri effettivi della modifica\n" if proof else "")
                + ("GO-MERGE: PENDENTE - SERVE DECISIONE ESPLICITA DELL'AUTORE\n" if go else "GO-MERGE: AUTORIZZATO DAL PROGRAMMA\n"))
        with patch.object(c, "git", side_effect=lambda *a: values[a]):
            return c.check_pr(base, head, body)

    def test_technical_pr_needs_no_duplicate_registration(self):
        self.assertEqual(self.gate()["declared_ids"], ["KDD-25"])

    def test_technical_pr_preserves_canonical_documents(self):
        for path in c.CANONICAL:
            with self.assertRaises(c.GateError):
                self.gate(files=f"{path}\nserve.py\n")

    def test_technical_pr_missing_mandate_proof_ids_or_human_merge(self):
        for params in ({"mandate": False}, {"proof": False}, {"go": False},
                       {"ids": "KDD-99"}, {"ids": "KDD-25, KDD-25"}, {"ids": "NESSUNO"}, {"files": ""}):
            with self.subTest(params=params), self.assertRaises(c.GateError):
                self.gate(**params)

    def test_documental_pr_can_replace_obsolete_readme_governo_subentro(self):
        files = "README.md\nGOVERNO_KDD.md\nSUBENTRO_SUPERVISIONE_APICALE.md\n"
        self.assertEqual(self.gate(mode="DOCUMENTALE", ids="NESSUNO", files=files)["changed_ids"], [])

    def test_documental_pr_cannot_mix_application(self):
        with self.assertRaises(c.GateError):
            self.gate(mode="DOCUMENTALE", ids="NESSUNO", files="README.md\nserve.py\n")

    def test_documental_row_edit_needs_matching_id(self):
        row = next(s for s in self.content.splitlines() if "KDD-26 |" in s)
        after = self.content.replace(row, row.replace("Residuo:", "Residuo aggiornato:", 1), 1)
        self.assertEqual(self.gate(mode="DOCUMENTALE", ids="KDD-26", after=after,
                                   files="ROADMAP_KDD.md\n")["changed_ids"], ["KDD-26"])
        with self.assertRaises(c.GateError):
            self.gate(mode="DOCUMENTALE", ids="KDD-25", after=after, files="ROADMAP_KDD.md\n")

    def test_branch_cannot_invent_new_completion_even_with_go_marker(self):
        row = next(s for s in self.content.splitlines() if "KDD-02 |" in s)
        changed = row.replace("- [ ]", "- [x]").replace("| PARZIALE |", "| COMPLETO |")
        changed = changed.replace("CODICE/TEST:", "PROVA: fixture; GO-AUTORE: finto consenso; CODICE/TEST:", 1)
        with self.assertRaises(c.GateError):
            self.gate(mode="DOCUMENTALE", ids="KDD-02", after=self.content.replace(row, changed, 1),
                      files="ROADMAP_KDD.md\n")

    def test_reorganization_preserves_all_states(self):
        legacy = self.content.replace(c.TABLE_HEADER, c.LEGACY_TABLE_HEADER).replace(c.TITLES[25], c.LEGACY_KDD26)
        paths = "\n".join(sorted(c.CANONICAL | c.CONTRACT)) + "\n"
        self.assertEqual(self.gate(before=legacy, mode="DOCUMENTALE", ids="KDD-26",
                                   files=paths)["changed_ids"], ["KDD-26"])
        row = next(s for s in self.content.splitlines() if "| COMPLETO |" in s)
        ident = row.split()[3]
        after = self.content.replace(row, row.replace("- [x]", "- [ ]").replace("| COMPLETO |", "| PARZIALE |"), 1)
        with self.assertRaises(c.GateError):
            self.gate(before=legacy, after=after, mode="DOCUMENTALE", ids=f"{ident}, KDD-26", files=paths)


if __name__ == "__main__":
    unittest.main()
