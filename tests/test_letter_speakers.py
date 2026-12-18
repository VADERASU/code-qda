"""Unnamed speakers get letters: txfmt.default_speaker_name and letter_speakers.py."""
import json
import sys
import tempfile
import unittest
from pathlib import Path

import support

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "bescribe" / "pipeline"))
import letter_speakers  # noqa: E402
import txfmt  # noqa: E402


class DefaultName(unittest.TestCase):
    def test_numbered_clusters_get_letters(self):
        self.assertEqual(txfmt.default_speaker_name("SPEAKER_00"), "SPEAKER_A")
        self.assertEqual(txfmt.default_speaker_name("SPEAKER_01"), "SPEAKER_B")
        self.assertEqual(txfmt.default_speaker_name("SPEAKER_25"), "SPEAKER_Z")

    def test_anything_else_keeps_its_id(self):
        for key in ("UNKNOWN", "MANUAL_00", "SPEAKER_26", "SPEAKER_X", ""):
            self.assertEqual(txfmt.default_speaker_name(key), key)


class LetterSpeakers(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        project = support.fixture_project(self.tmp.name)
        self.md = project.md_dir
        self.path = self.md / "alpha.tx.json"
        tx = txfmt.load(self.path)
        tx["speakers"] = {"SPEAKER_00": "SPEAKER_00", "SPEAKER_01": "ERICK", "UNKNOWN": "UNKNOWN"}
        self.write(tx)

    def write(self, tx):
        """Save the transcript and its .md, with one coding on each segment."""
        txfmt.save(self.path, tx)
        text, spans = txfmt.render_md(tx)
        (self.md / "alpha.md").write_text(text, encoding="utf-8")
        annotations = [{"id": f"ann-{seg}", "codeId": "code-root1", "text": text[a:b],
                        "start": a, "end": b} for seg, (a, b) in spans.items()]
        (self.md / "alpha.annot.json").write_text(json.dumps(annotations), encoding="utf-8")

    def annotations(self):
        return json.loads((self.md / "alpha.annot.json").read_text(encoding="utf-8"))

    def test_renames_only_unnamed_and_moves_codings(self):
        before = self.annotations()
        line = letter_speakers.letter(self.path)
        self.assertIn("SPEAKER_00 -> SPEAKER_A", line)
        tx = txfmt.load(self.path)
        self.assertEqual(tx["speakers"], {"SPEAKER_00": "SPEAKER_A", "SPEAKER_01": "ERICK",
                                          "UNKNOWN": "UNKNOWN"})
        self.assertEqual([s["speaker"] for s in tx["segments"]],
                         ["SPEAKER_00", "SPEAKER_01", "SPEAKER_00"])
        md = (self.md / "alpha.md").read_text(encoding="utf-8")
        self.assertEqual(md, txfmt.render_md(tx)[0])
        self.assertIn("SPEAKER_A:", md)
        self.assertNotIn("SPEAKER_00", md)
        after = self.annotations()
        self.assertEqual([a["text"] for a in after], [a["text"] for a in before])
        for annotation in after:
            self.assertEqual(md[annotation["start"]:annotation["end"]], annotation["text"])
            self.assertNotIn("stale", annotation)
        self.assertIn("nothing to rename", letter_speakers.letter(self.path))

    def test_moves_notes_with_their_passages(self):
        text, spans = txfmt.render_md(txfmt.load(self.path))
        start, end = spans["s0003"]
        notes = [{"id": "n1", "start": start, "end": end, "text": text[start:end], "codeIds": [],
                  "entries": [{"id": "e1", "body": "Memo", "ts": "2026-01-01T00:00:00+00:00"}]},
                 {"id": "n2", "start": None, "end": None, "text": "", "codeIds": [],
                  "entries": [{"id": "e2", "body": "About it all", "ts": "2026-01-01T00:00:00+00:00"}]}]
        (self.md / "alpha.notes.json").write_text(json.dumps(notes), encoding="utf-8")
        letter_speakers.letter(self.path)
        md = (self.md / "alpha.md").read_text(encoding="utf-8")
        moved, document = json.loads((self.md / "alpha.notes.json").read_text(encoding="utf-8"))
        self.assertNotEqual(moved["start"], start)
        self.assertEqual(md[moved["start"]:moved["end"]], text[start:end])
        self.assertIsNone(document["start"])

    def test_dry_run_writes_nothing(self):
        files = {p: p.read_bytes() for p in self.md.iterdir()}
        self.assertIn("[dry run]", letter_speakers.letter(self.path, dry_run=True))
        self.assertEqual({p: p.read_bytes() for p in self.md.iterdir()}, files)

    def test_skips_a_hand_edited_md(self):
        md = self.md / "alpha.md"
        md.write_text(md.read_text(encoding="utf-8") + "note\n", encoding="utf-8")
        files = {p: p.read_bytes() for p in self.md.iterdir()}
        self.assertIn("skipped", letter_speakers.letter(self.path))
        self.assertEqual({p: p.read_bytes() for p in self.md.iterdir()}, files)

    def test_skips_when_a_coding_spans_a_label(self):
        # Only SPEAKER_01's label sits inside the coding, so it is the unnamed one.
        tx = txfmt.load(self.path)
        tx["speakers"] = {"SPEAKER_00": "ROLANDO", "SPEAKER_01": "SPEAKER_01"}
        self.write(tx)
        text, spans = txfmt.render_md(tx)
        start, end = spans["s0001"][0], spans["s0002"][1]   # across the second label
        (self.md / "alpha.annot.json").write_text(json.dumps(
            [{"id": "ann-x", "codeId": "code-root1", "text": text[start:end],
              "start": start, "end": end}]), encoding="utf-8")
        files = {p: p.read_bytes() for p in self.md.iterdir()}
        line = letter_speakers.letter(self.path)
        self.assertIn("would not move exactly", line)
        self.assertEqual({p: p.read_bytes() for p in self.md.iterdir()}, files)

    def test_keeps_a_letter_someone_already_used(self):
        tx = txfmt.load(self.path)
        tx["speakers"] = {"SPEAKER_00": "SPEAKER_00", "SPEAKER_01": "SPEAKER_A"}
        self.write(tx)
        letter_speakers.letter(self.path)
        self.assertEqual(txfmt.load(self.path)["speakers"],
                         {"SPEAKER_00": "SPEAKER_00", "SPEAKER_01": "SPEAKER_A"})


if __name__ == "__main__":
    unittest.main()
