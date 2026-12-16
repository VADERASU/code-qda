"""A corrected row keeps word timings: txfmt.text_timings and what /api/tx serves."""
import json
import unittest

from support import Client, Project, guard, local_server, require, temp_dir, txfmt

A, B = "SPEAKER_00", "SPEAKER_01"
HEARD = "test transcription from Hugging Face."


def words(text, t0=1.0, step=0.5, speaker=A):
    return [{"w": w, "t0": round(t0 + i * step, 3), "t1": round(t0 + i * step + 0.4, 3),
             "p": 0.9, "speaker": speaker} for i, w in enumerate(text.split())]


def row(text, heard=HEARD, **extra):
    seg = {"id": "s0001", "speaker": A, "start": 1.0, "end": 3.4, "text": text,
           "orig": heard, "words": words(heard), "status": "edited"}
    if text != heard:
        seg["words_stale"] = True
    seg.update(extra)
    return seg


def times(seg):
    return [(w["w"], w.get("t0"), w.get("t1")) for w in require(txfmt.text_timings(seg))]


class TextTimings(unittest.TestCase):
    def test_a_row_as_heard_needs_none(self):
        self.assertIsNone(txfmt.text_timings(row(HEARD)))
        self.assertIsNone(txfmt.text_timings(row("Okay.", words=[])))

    def test_merged_words_take_the_whole_span(self):
        self.assertEqual(times(row("test transcription from HuggingFace.")),
                         [("test", 1.0, 1.4), ("transcription", 1.5, 1.9),
                          ("from", 2.0, 2.4), ("HuggingFace.", 2.5, 3.4)])

    def test_kept_words_keep_time_and_confidence_through_case_and_punctuation(self):
        out = require(txfmt.text_timings(row("Test transcription, from hugging face")))
        self.assertEqual([(w["t0"], w["t1"]) for w in out],
                         [(1.0, 1.4), (1.5, 1.9), (2.0, 2.4), (2.5, 2.9), (3.0, 3.4)])
        self.assertTrue(all(w["p"] == 0.9 and w["speaker"] == A for w in out))

    def test_words_retyped_one_for_one_take_each_time_but_not_its_confidence(self):
        out = require(txfmt.text_timings(row("test translation from Hugging Face.")))
        self.assertEqual((out[1]["w"], out[1]["t0"], out[1]["t1"]), ("translation", 1.5, 1.9))
        self.assertNotIn("p", out[1])          # the ASR scored "transcription"
        self.assertEqual(out[1]["speaker"], A)

    def test_one_word_typed_as_several_shares_its_span_by_length(self):
        seg = row("hugging face", heard="huggingface")
        seg["words"] = [{"w": "huggingface", "t0": 2.0, "t1": 3.2, "speaker": B}]
        self.assertEqual(times(seg), [("hugging", 2.0, 2.764), ("face", 2.764, 3.2)])  # 7 of 11 letters
        self.assertTrue(all(w["speaker"] == B for w in require(txfmt.text_timings(seg))))

    def test_a_word_the_asr_never_heard_gets_no_time(self):
        out = require(txfmt.text_timings(row("yeah so test transcription from Hugging Face.")))
        self.assertEqual([w["w"] for w in out if "t0" not in w], ["yeah", "so"])
        self.assertEqual(out[2]["t0"], 1.0)

    def test_untimed_asr_words_lend_no_time(self):
        seg = row("test transcription from HuggingFace.")
        for w in seg["words"][3:]:
            del w["t0"], w["t1"]
        self.assertEqual(times(seg)[-1], ("HuggingFace.", None, None))

    def test_one_entry_per_word_of_the_text_in_order(self):
        text = "  test   transcription\tfrom  HuggingFace.  "
        out = require(txfmt.text_timings(row(text)))
        self.assertEqual([w["w"] for w in out], text.split())

    def test_mixed_speakers_under_a_merge_give_no_speaker(self):
        seg = row("test transcription from HuggingFace.")
        seg["words"][4]["speaker"] = B
        self.assertNotIn("speaker", require(txfmt.text_timings(seg))[-1])


class Served(unittest.TestCase):
    def setUp(self):
        base = temp_dir(self)
        md, audio = base / "demo" / "md", base / "demo" / "audio"
        md.mkdir(parents=True)
        audio.mkdir(parents=True)
        guard(md, audio)
        self.md = md
        heard = HEARD + " yes"
        tx = {"version": 1, "title": "demo", "audio": "demo.wav", "duration": 10.0,
              "speakers": {A: "INTERVIEWER", B: "PARTICIPANT"}, "edits": [],
              "segments": [
                  {"id": "s0001", "speaker": A, "start": 1.0, "end": 3.9, "text": heard,
                   "orig": heard, "words": words(heard), "status": "unreviewed"},
                  {"id": "s0002", "speaker": B, "start": 5.0, "end": 5.4, "text": "Okay.",
                   "orig": "Okay.", "words": words("Okay.", 5.0, speaker=B), "status": "unreviewed"}]}
        txfmt.save(md / "demo.tx.json", tx)
        (md / "demo.md").write_text(txfmt.render_md(tx)[0], encoding="utf-8")
        self.client = Client(local_server(self, Project("demo", "Demo", md, audio)))

    def stored(self):
        return json.loads((self.md / "demo.tx.json").read_text())["segments"]

    def served(self):
        resp = self.client.get("/api/tx?name=demo.md")
        self.assertEqual(resp.status, 200, resp.body)
        return {s["id"]: s for s in resp.json()["segments"]}

    def test_an_edit_returns_the_timings_and_stores_none(self):
        self.assertNotIn("text_words", self.served()["s0001"])
        resp = self.client.post("/api/tx-edit?name=demo.md",
                                {"seg": "s0001", "text": "test transcription from HuggingFace. yes"})
        self.assertEqual(resp.status, 200, resp.body)
        timed = resp.json()["segment"]["textWords"]
        self.assertEqual([(w["w"], w["t0"], w["t1"]) for w in timed][3:],
                         [("HuggingFace.", 2.5, 3.4), ("yes", 3.5, 3.9)])
        self.assertEqual(self.served()["s0001"]["text_words"], timed)
        self.assertNotIn("text_words", self.served()["s0002"])
        self.assertTrue(all("text_words" not in s for s in self.stored()))

    def test_a_corrected_split_serves_each_piece_its_timings(self):
        resp = self.client.post("/api/tx-edit?name=demo.md",
                                {"seg": "s0001", "split": ["test transcription from HuggingFace.", "yes"]})
        self.assertEqual(resp.status, 200, resp.body)
        first, second = resp.json()["pieces"]
        self.assertEqual(first["text_words"][-1], {"w": "HuggingFace.", "t0": 2.5, "t1": 3.4, "speaker": A})
        self.assertNotIn("text_words", second)              # as heard: words are the text
        self.assertTrue(all("text_words" not in s for s in self.stored()))


if __name__ == "__main__":
    unittest.main()
