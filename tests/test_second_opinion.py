"""bescribe/pipeline/second_opinion.py: windows, words and seams, without a model."""
import sys
import unittest

from support import ROOT

sys.path.insert(0, str(ROOT / "bescribe" / "pipeline"))
import second_opinion as so  # noqa: E402


class Windows(unittest.TestCase):
    def test_overlapping_windows_cover_the_whole_recording(self):
        plan = so.windows(100.0, window=40.0, overlap=8.0)
        self.assertEqual(plan, [(0.0, 40.0), (32.0, 72.0), (64.0, 100.0)])
        for (_s0, e0), (s1, _e1) in zip(plan, plan[1:]):
            self.assertAlmostEqual(e0 - s1, 8.0)

    def test_the_last_window_is_never_a_sliver(self):
        for duration in (40.1, 41.0, 72.5, 1000.0):
            start, end = so.windows(duration)[-1]
            self.assertEqual(end, duration)
            self.assertGreater(end - start, so.OVERLAP)

    def test_short_and_empty_recordings(self):
        self.assertEqual(so.windows(12.5), [(0.0, 12.5)])
        self.assertEqual(so.windows(0.0), [])
        with self.assertRaises(ValueError):
            so.windows(100.0, window=10.0, overlap=5.0)


class Words(unittest.TestCase):
    def test_tokens_become_words_at_absolute_times(self):
        tokens = [" Hel", "lo", ",", " Mr", ".", " ", "Mup", "pet", "."]
        times = [0.08, 0.16, 0.24, 0.64, 0.72, 0.96, 1.04, 1.12, 1.20]
        self.assertEqual(so.words_from_tokens(tokens, times, offset=32.0, limit=40.0), [
            (32.08, 32.32, "Hello,"),
            (32.64, 32.8, "Mr."),
            (33.04, 33.28, "Muppet."),   # starts at its first token with text
        ])

    def test_an_end_never_passes_the_next_start_or_the_window(self):
        words = so.words_from_tokens([" a", " b"], [1.0, 1.04], offset=0.0, limit=1.06)
        self.assertEqual(words, [(1.0, 1.04, "a"), (1.04, 1.06, "b")])

    def test_no_tokens_no_words(self):
        self.assertEqual(so.words_from_tokens([], [], 0.0, 40.0), [])


class Seams(unittest.TestCase):
    def test_a_word_both_windows_heard_is_kept_once(self):
        # Both windows hear "filter" in their overlap, a frame apart.
        first = [(30.0, 30.4, "the"), (34.1, 34.5, "Kalman"), (34.5, 35.0, "filter"),
                 (37.0, 37.3, "and")]
        second = [(34.5, 35.0, "Kalman"), (35.02, 35.5, "filter"), (37.0, 37.3, "and"),
                  (45.0, 45.4, "then")]
        words = so.stitch([(0.0, 40.0, first), (32.0, 72.0, second)])
        self.assertEqual([w for _t0, _t1, w in words], ["the", "Kalman", "filter", "and", "then"])

    def test_the_cut_goes_in_the_silence_both_windows_agree_on(self):
        a = [(34.0, 34.5, "x"), (37.5, 38.0, "y")]
        b = [(34.1, 34.6, "x"), (36.0, 36.2, "z"), (37.5, 38.0, "y")]
        cut = so.cut_point(a, b, 34.0, 38.0)
        self.assertTrue(34.6 < cut < 36.0, cut)

    def test_without_any_silence_the_cut_is_mid_overlap(self):
        busy = [(30.0, 42.0, "long")]
        self.assertEqual(so.cut_point(busy, busy, 34.0, 38.0), 36.0)

    def test_one_window_passes_through(self):
        words = [(1.0, 1.2, "hi")]
        self.assertEqual(so.stitch([(0.0, 12.0, words)]), words)


if __name__ == "__main__":
    unittest.main()
