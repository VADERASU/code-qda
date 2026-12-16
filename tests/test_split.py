"""Splitting a row that holds two speakers: txfmt.split_segment and /api/tx-edit."""
import json
import sys
import unittest

from support import ROOT, Client, Project, guard, local_server, require, temp_dir, txfmt

sys.path.insert(0, str(ROOT / "bescribe" / "pipeline"))
import apply_timings  # noqa: E402
import speaker_evidence  # noqa: E402

A, B = "SPEAKER_00", "SPEAKER_01"


def words(text, t0, step=0.3):
    return [{"w": w, "t0": round(t0 + i * step, 3), "t1": round(t0 + i * step + 0.25, 3),
             "p": 0.9, "speaker": B} for i, w in enumerate(text.split())]


ANSWER = "we log everything is that a rosbag yes every run then we copy it over"


def transcript():
    rows = [("s00001", A, "How do you keep track of runs?", 0.0),
            ("s00002", B, ANSWER, 2.0),
            ("s00003", A, "Okay.", 8.0)]
    segments = []
    for sid, spk, text, t0 in rows:
        ws = words(text, t0)
        segments.append({"id": sid, "speaker": spk, "start": t0, "end": ws[-1]["t1"],
                         "text": text, "orig": text, "words": ws, "status": "unreviewed",
                         "alt": text, "align": {"n": len(ws), "miss": 0, "words": []},
                         "flags": ["queue", "disagree"], "risk": 0.4,
                         "speaker_basis": {"start": t0, "end": ws[-1]["t1"], "speaker": spk}})
    return {"version": 1, "title": "demo", "audio": "demo.wav", "duration": 10.0,
            "speakers": {A: "INTERVIEWER", B: "PARTICIPANT"}, "segments": segments, "edits": []}


class SplitSegment(unittest.TestCase):
    def test_cuts_on_the_words_under_each_line(self):
        tx = transcript()
        edits, made = txfmt.split_segment(
            tx, "s00002", ["we log everything", "is that a rosbag", "yes every run then we copy it over"],
            author="rolando")
        self.assertEqual([p["id"] for p in made], ["s00002", "s00002-2", "s00002-3"])
        self.assertEqual([s["id"] for s in tx["segments"]],
                         ["s00001", "s00002", "s00002-2", "s00002-3", "s00003"])
        self.assertEqual([[w["w"] for w in p["words"]] for p in made],
                         [["we", "log", "everything"], ["is", "that", "a", "rosbag"],
                          "yes every run then we copy it over".split()])
        # Outer edges stay put; inner edges are the words' own times.
        self.assertEqual(made[0]["start"], 2.0)
        self.assertEqual(made[0]["end"], 2.85)
        self.assertEqual(made[1]["start"], 2.9)
        self.assertEqual(made[-1]["end"], 6.45)
        for piece in made:
            self.assertEqual(piece["text"], piece["orig"])       # words stay clickable
            self.assertNotIn("words_stale", piece)
            self.assertEqual(piece["speaker"], B)                # kept; set by ear
            self.assertEqual(piece["status"], "edited")
            self.assertEqual(piece["source_id"], "s00002")
            self.assertNotIn("alt", piece)                        # whole-row facts dropped
            self.assertEqual(piece["flags"], ["queue"])
        # Only newlines were added, so there is no text edit to log.
        self.assertEqual([e["field"] for e in edits], ["split"])
        self.assertEqual(edits[0]["into"], ["s00002", "s00002-2", "s00002-3"])
        self.assertEqual(edits[0]["at"], [2.9, 4.1])
        md, spans = txfmt.render_md(tx)
        self.assertEqual(md, txfmt.render_md(transcript())[0])  # same speaker: same .md

    def test_corrected_text_logs_a_text_edit_and_maps_by_word_order(self):
        tx = transcript()
        seg = tx["segments"][1]
        seg["text"] = ANSWER.replace("is that a rosbag", "[is that a rosbag]")
        seg["words_stale"] = True
        edits, made = txfmt.split_segment(
            tx, "s00002", ["we log everything", "is that a ROS bag", "yes every run then we copy it over"])
        self.assertEqual([e["field"] for e in edits], ["text", "split"])
        self.assertEqual(edits[0]["after"], "we log everything is that a ROS bag yes every run then we copy it over")
        self.assertEqual([len(p["words"]) for p in made], [3, 4, 8])
        self.assertTrue(made[1]["words_stale"])                   # typed words differ
        self.assertNotIn("words_stale", made[0])

    def test_refuses_a_piece_with_no_recorded_words(self):
        tx = transcript()
        before = json.dumps(tx)
        with self.assertRaises(ValueError):
            txfmt.split_segment(tx, "s00002", [ANSWER, "and something nobody said"])
        with self.assertRaises(ValueError):
            txfmt.split_segment(tx, "s00002", [ANSWER])
        self.assertEqual(json.dumps(tx), before)                  # nothing changed

    def test_new_ids_never_collide(self):
        tx = transcript()
        txfmt.split_segment(tx, "s00002", ["we log everything", ANSWER[len("we log everything "):]])
        _edits, made = txfmt.split_segment(tx, "s00002-2", ["is that a rosbag", "yes every run then we copy it over"])
        self.assertEqual([p["id"] for p in made], ["s00002-2", "s00002-3"])

    def test_pieces_get_no_machine_speaker_suggestions(self):
        tx = transcript()
        # The voice changes at 5s: enough of the second piece to name someone
        # else, not enough of the whole row. That is a suggestion, unprotected.
        tx["diarization"] = {"turns": [{"start": 0, "end": 5.0, "speaker": B},
                                       {"start": 5.0, "end": 20, "speaker": A}]}
        txfmt.split_segment(tx, "s00002", ["we log everything is that a rosbag", "yes every run then we copy it over"])
        self.assertEqual(speaker_evidence.refresh_suggestions(tx), 0)

    def test_apply_timings_still_matches_the_original_segments(self):
        tx = transcript()
        raw = [{"source_id": s["id"], "words": [{"word": w["w"], "start": w["t0"], "end": w["t1"]}
                                                for w in s["words"]]} for s in tx["segments"]]
        txfmt.split_segment(tx, "s00002", ["we log everything", "is that a rosbag yes every run then we copy it over"])
        mine, theirs = apply_timings.matched_streams(tx, raw)
        self.assertEqual(len(mine), len(theirs))
        self.assertEqual([w["w"] for _s, w in mine], [w["word"] for _s, w in theirs])


class SplitEndpoint(unittest.TestCase):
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

    def test_split_returns_the_rows_and_marks_codes_on_it_stale(self):
        resp = self.post({"split": ["we log everything", "is that a rosbag",
                                    "yes every run then we copy it over"]})
        self.assertEqual(resp.status, 200, resp.body)
        body = resp.json()
        self.assertEqual([p["id"] for p in body["pieces"]], ["s00002", "s00002-2", "s00002-3"])
        self.assertTrue(all(p["span"] for p in body["pieces"]))
        tx = txfmt.load(self.md / "demo.tx.json")
        self.assertEqual(len(tx["segments"]), 5)
        self.assertEqual(tx["edits"][-1]["by"], "rolando")
        # A second speaker on the middle piece now renders as its own turn.
        resp = self.client.post("/api/tx-edit?name=demo.md", {"seg": "s00002-2", "speaker": A})
        self.assertEqual(resp.status, 200, resp.body)
        self.assertFalse(resp.json()["segment"]["speakerReviewPending"])
        md = (self.md / "demo.md").read_text()
        self.assertIn("INTERVIEWER:** is that a rosbag", md)
        annotations = {a["id"]: a for a in json.loads((self.md / "demo.annot.json").read_text())}
        self.assertTrue(annotations["inside"].get("stale"))
        self.assertFalse(annotations["after"].get("stale"))
        self.assertEqual(md[annotations["after"]["start"]:annotations["after"]["end"]], "Okay.")

    def test_unflagged_split_pieces_stay_queued_until_their_speakers_are_checked(self):
        path = self.md / "demo.tx.json"
        tx = txfmt.load(path)
        require(txfmt.find_segment(tx, "s00002"))["flags"] = []
        txfmt.save(path, tx)
        response = self.post({"split": ["we log everything", ANSWER[len("we log everything "):]]})
        self.assertEqual(response.status, 200, response.body)
        self.assertTrue(all(piece["speaker_review_pending"] for piece in response.json()["pieces"]))

        response = self.post({"text": "We log everything."})
        self.assertEqual(response.status, 200, response.body)
        self.assertTrue(response.json()["segment"]["speakerReviewPending"])
        self.assertTrue({"s00002", "s00002-2"} <= {piece["id"] for piece in txfmt.queue(txfmt.load(path))})

        response = self.post({"status": "ok"})
        self.assertEqual(response.status, 200, response.body)
        self.assertEqual(response.json()["segment"]["status"], "edited")
        self.assertFalse(response.json()["segment"]["speakerReviewPending"])
        self.assertEqual([piece["id"] for piece in txfmt.queue(txfmt.load(path)) if piece.get("source_id")],
                         ["s00002-2"])

    def test_bad_splits_are_refused_and_change_nothing(self):
        before = (self.md / "demo.tx.json").read_text()
        self.assertEqual(self.post({"split": "one line"}).status, 400)
        self.assertEqual(self.post({"split": ["a", "b"], "speaker": A}).status, 400)
        resp = self.post({"split": [ANSWER, "words nobody said"]})
        self.assertEqual(resp.status, 409)
        self.assertIn("Move the line break", resp.json()["error"])
        self.assertEqual((self.md / "demo.tx.json").read_text(), before)


if __name__ == "__main__":
    unittest.main()
