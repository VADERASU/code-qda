"""Dropping a row with nothing worth transcribing: txfmt.drop_segment and /api/tx-edit."""
import json
import unittest

from support import Client, Project, guard, local_server, require, temp_dir, txfmt

A, B = "SPEAKER_00", "SPEAKER_01"


def words(text, t0, step=0.3):
    return [{"w": w, "t0": round(t0 + i * step, 3), "t1": round(t0 + i * step + 0.25, 3),
             "p": 0.9, "speaker": B} for i, w in enumerate(text.split())]


def transcript():
    rows = [("s00001", A, "How do you keep track of runs?", 0.0),
            ("s00002", B, "Thank you for watching.", 3.0),
            ("s00003", A, "Okay.", 5.0)]
    segments = []
    for sid, spk, text, t0 in rows:
        ws = words(text, t0)
        segments.append({"id": sid, "speaker": spk, "start": t0, "end": ws[-1]["t1"],
                         "text": text, "orig": text, "words": ws, "status": "unreviewed",
                         "flags": ["queue"], "risk": 0.4})
    return {"version": 1, "title": "demo", "audio": "demo.wav", "duration": 10.0,
            "speakers": {A: "INTERVIEWER", B: "PARTICIPANT"}, "segments": segments, "edits": []}


class DropSegment(unittest.TestCase):
    def test_drop_leaves_the_md_and_queue_and_restore_brings_it_back(self):
        tx = transcript()
        before_md = txfmt.render_md(tx)[0]
        edit = require(txfmt.drop_segment(tx, "s00002", author="rolando"))
        self.assertEqual((edit["field"], edit["action"], edit["text"], edit["by"]),
                         ("drop", "drop", "Thank you for watching.", "rolando"))
        # Not a (hypothesis, truth) pair, so nothing a corpus reader could take for one.
        self.assertNotIn("before", edit)
        self.assertNotIn("after", edit)
        seg = require(txfmt.find_segment(tx, "s00002"))
        self.assertTrue(seg["dropped"])
        self.assertEqual(seg["status"], "unreviewed")          # left as it was
        md, spans = txfmt.render_md(tx)
        self.assertNotIn("watching", md)
        self.assertNotIn("s00002", spans)
        # The rows either side are now one interviewer turn.
        self.assertIn("runs? Okay.", md)
        self.assertEqual([s["id"] for s in txfmt.queue(tx)], ["s00001", "s00003"])
        self.assertIsNone(txfmt.drop_segment(tx, "s00002"))     # already dropped

        edit = require(txfmt.drop_segment(tx, "s00002", drop=False))
        self.assertEqual(edit["action"], "restore")
        self.assertNotIn("dropped", seg)
        self.assertEqual(txfmt.render_md(tx)[0], before_md)
        self.assertEqual(len(txfmt.queue(tx)), 3)
        self.assertIsNone(txfmt.drop_segment(tx, "s00002", drop=False))
        self.assertEqual([e["action"] for e in tx["edits"]], ["drop", "restore"])


class DropApi(unittest.TestCase):
    def setUp(self):
        base = temp_dir(self)
        md, audio = base / "demo" / "md", base / "demo" / "audio"
        md.mkdir(parents=True)
        audio.mkdir(parents=True)
        guard(md, audio)
        self.md = md
        tx = transcript()
        txfmt.save(md / "demo.tx.json", tx)
        text, spans = txfmt.render_md(tx)
        (md / "demo.md").write_text(text, encoding="utf-8")
        a, b = spans["s00002"]
        c, d = spans["s00003"]
        (md / "demo.annot.json").write_text(json.dumps([
            {"id": "inside", "codeId": "c", "text": text[a:b], "start": a, "end": b},
            {"id": "after", "codeId": "c", "text": text[c:d], "start": c, "end": d}]))
        self.client = Client(local_server(self, Project("demo", "Demo", md, audio)))

    def post(self, body):
        return self.client.post("/api/tx-edit?name=demo.md", {"seg": "s00002", "by": "rolando", **body})

    def test_drop_rewrites_the_md_and_moves_codes_after_it(self):
        resp = self.post({"drop": True})
        self.assertEqual(resp.status, 200, resp.body)
        body = resp.json()
        self.assertTrue(body["segment"]["dropped"])
        self.assertEqual(body["segment"]["status"], "unreviewed")
        self.assertNotIn("s00002", body["spans"])
        md = (self.md / "demo.md").read_text()
        self.assertNotIn("watching", md)
        annotations = {a["id"]: a for a in json.loads((self.md / "demo.annot.json").read_text())}
        self.assertTrue(annotations["inside"].get("stale"))
        self.assertFalse(annotations["after"].get("stale"))
        self.assertEqual(md[annotations["after"]["start"]:annotations["after"]["end"]], "Okay.")
        tx = txfmt.load(self.md / "demo.tx.json")
        self.assertEqual(tx["edits"][-1]["field"], "drop")
        self.assertEqual(tx["edits"][-1]["by"], "rolando")

        # A dropped row takes no other change until it is restored.
        before = (self.md / "demo.tx.json").read_text()
        for change in ({"text": "Something."}, {"status": "ok"}, {"speaker": A},
                       {"split": ["Thank you", "for watching."]}):
            resp = self.post(change)
            self.assertEqual(resp.status, 409, change)
            self.assertIn("Restore", resp.json()["error"])
        self.assertEqual((self.md / "demo.tx.json").read_text(), before)

        resp = self.post({"drop": False})
        self.assertEqual(resp.status, 200, resp.body)
        self.assertFalse(resp.json()["segment"]["dropped"])
        self.assertIn("Thank you for watching.", (self.md / "demo.md").read_text())
        self.assertEqual(txfmt.load(self.md / "demo.tx.json")["segments"][1]["status"], "unreviewed")

    def test_bad_drops_are_refused_and_change_nothing(self):
        before = (self.md / "demo.tx.json").read_text()
        self.assertEqual(self.post({"drop": "yes"}).status, 400)
        self.assertEqual(self.post({"drop": True, "status": "ok"}).status, 400)
        self.assertEqual(self.post({"drop": True, "text": "x"}).status, 400)
        self.assertEqual((self.md / "demo.tx.json").read_text(), before)


if __name__ == "__main__":
    unittest.main()
