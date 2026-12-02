"""bescribe/pipeline/run.py: which stages run, with the model stages stubbed out."""
import sys
import unittest
from pathlib import Path
from unittest import mock

from support import ROOT, guard, temp_dir

sys.path.insert(0, str(ROOT / "bescribe" / "pipeline"))
import run  # noqa: E402


class Stages(unittest.TestCase):
    def setUp(self):
        base = Path(temp_dir(self))
        guard(base)
        self.raw, self.install, self.playback = base / "raw", base / "install", base / "audio"
        for path in (self.raw, self.install, self.playback):
            path.mkdir()
        self.audio = base / "Breen Dr.m4a"
        self.audio.write_bytes(b"\0" * 100)
        self.src = self.raw / "Breen Dr.16k.json"
        self.ran = []

    def fake(self, argv, **_kw):
        """Each stage writes what the real one would, so later stages see it."""
        script = Path(argv[1]).name
        self.ran.append(script)
        if script == "transcribe.sh":
            self.src.write_text("{}")
            self.src.with_suffix(".opus").write_bytes(b"OggS")
        elif script == "second_opinion.py":
            self.src.with_suffix(".parakeet.json").write_text("{}")
        elif script == "realign.py":
            if not self.src.with_suffix(".parakeet.json").exists():
                raise AssertionError("realign.py ran without the second transcription")
            self.src.with_suffix(".realigned.json").write_text("{}")
        elif script == "build_tx.py":
            (self.install / "Breen Dr.tx.json").write_text("{}")

    def prepare(self, *flags):
        argv = ["run.py", str(self.audio), "--outdir", str(self.raw), "--install",
                str(self.install), "--audio-dir", str(self.playback), *flags]
        with mock.patch.object(sys, "argv", argv), \
                mock.patch.object(run.subprocess, "run", side_effect=self.fake), \
                mock.patch("sys.stdout"):
            run.main()

    def test_without_a_second_opinion_whispers_timings_are_kept(self):
        self.prepare("--no-second-opinion")
        self.assertEqual(self.ran, ["transcribe.sh", "build_tx.py"])
        self.assertTrue((self.playback / "Breen Dr.16k.opus").exists())

    def test_with_a_second_opinion_word_timings_are_refined(self):
        self.prepare()
        self.assertEqual(self.ran, ["transcribe.sh", "second_opinion.py", "realign.py",
                                    "build_tx.py"])

    def test_a_cached_second_opinion_is_still_used_for_refining(self):
        self.src.with_suffix(".parakeet.json").write_text("{}")
        self.prepare("--no-second-opinion")
        self.assertEqual(self.ran, ["transcribe.sh", "realign.py", "build_tx.py"])


if __name__ == "__main__":
    unittest.main()
