#!/usr/bin/env python3
"""Second opinion: an independent transcription for Whisper to disagree with.

Parakeet TDT 0.6B v2 (NVIDIA's English model, run through onnx-asr on the CPU)
transcribes the same 16 kHz WAV that WhisperX did. Nothing here is used as
the transcript. Two later stages read it:

  build_tx.py  aligns the two word streams and queues the segments where the
               models disagree; that is the review queue's strongest signal
  realign.py   re-times words between anchors, words both models place
               within 0.15 s of each other

So what matters is that it is *independent* of Whisper, and that each word's
start time is right. End times are approximate (see words_from_tokens), and
nothing downstream reads them except to sort.

Full precision, always. int8 is 2.7x faster but shares more of Whisper's
mistakes, and a second opinion that agrees with the first one's errors finds
nothing (measured in bescribe/README.md, "Run the second opinion at full
precision").

The model sees the audio in overlapping fixed windows rather than VAD
segments. A VAD would be another model that can drop quiet speech, and the
words it dropped would show up as disagreements that are not there. Each cut
between two windows is placed in the widest silence the two windows agree on,
inside their overlap, so no word is lost or counted twice at a seam.

    ../.venv-asr/bin/python pipeline/second_opinion.py data/raw/*.16k.wav

Writes <stem>.parakeet.json beside each WAV:
    {"model": ..., "words": [{"w": "Hello,", "t0": 0.32, "t1": 0.64}, ...]}
"""
import argparse
import pathlib
import time
import wave

from artifacts import DEFAULT_INSTALL_DIR, find_transcript, write_json

MODEL = "nemo-parakeet-tdt-0.6b-v2"
RATE = 16_000
FRAME = 0.08       # seconds per decoder step: 10 ms features, 8x subsampling
WINDOW = 40.0      # seconds of audio per model call
OVERLAP = 8.0      # shared by consecutive windows; the cut goes inside it
EDGE = 2.0         # never cut closer than this to either window's edge,
                   # where the model has the least context


def windows(duration, window=WINDOW, overlap=OVERLAP):
    """(start, end) in seconds: overlapping windows covering [0, duration].

    Every window but the first starts `overlap` before the previous one ends,
    and the last is always longer than `overlap`.
    """
    if not 0 < 2 * overlap < window:
        raise ValueError("overlap must be positive and under half the window")
    if duration <= 0:
        return []
    starts = [0.0]
    while starts[-1] + window < duration:
        starts.append(starts[-1] + window - overlap)
    return [(s, min(s + window, duration)) for s in starts]


def words_from_tokens(tokens, timestamps, offset, limit):
    """SentencePiece tokens with start times -> [(t0, t1, word)].

    onnx-asr gives each token's start time, relative to the window, and marks
    a word's first token with a leading space. A word starts at its first
    token that has text. The model reports no ends, so a word is taken to end
    one decoder step after its last token starts, but never after the next
    word's start or `limit`.
    """
    spans = []                       # [t0, last token start, text]
    for token, ts in zip(tokens, timestamps):
        t = offset + ts
        if token[:1].isspace() or not spans:
            spans.append([None, None, ""])
        piece = token.strip()
        if piece:
            word = spans[-1]
            if word[0] is None:
                word[0] = t
            word[1] = t
            word[2] += piece
    spans = [w for w in spans if w[2]]
    out = []
    for i, (t0, last, text) in enumerate(spans):
        nxt = spans[i + 1][0] if i + 1 < len(spans) else limit
        out.append((round(t0, 3), round(max(t0, min(last + FRAME, nxt)), 3), text))
    return out


def cut_point(a, b, lo, hi):
    """A time in [lo, hi] inside the widest gap where neither word list has
    a word; the middle of [lo, hi] if there is no gap at all."""
    spans = sorted((max(t0, lo), min(t1, hi)) for t0, t1, _w in (*a, *b)
                   if t1 > lo and t0 < hi)
    best, width, cursor = (lo + hi) / 2, 0.0, lo
    for t0, t1 in spans:
        if t0 - cursor > width:
            best, width = (cursor + t0) / 2, t0 - cursor
        cursor = max(cursor, t1)
    if hi - cursor > width:
        best = (cursor + hi) / 2
    return best


def stitch(pieces, edge=EDGE):
    """[(start, end, words)] for consecutive overlapping windows -> one list.

    At each overlap, words starting before the cut come from the earlier
    window and the rest from the later one.
    """
    out, prev = [], None
    for start, end, words in pieces:
        if prev is None:
            out = list(words)
        else:
            _p_start, p_end, p_words = prev
            margin = min(edge, (p_end - start) / 4)
            cut = cut_point(p_words, words, start + margin, p_end - margin)
            out = [w for w in out if w[0] < cut] + [w for w in words if w[0] >= cut]
        prev = (start, end, words)
    return out


def transcribe(model, path, progress=print):
    """One 16 kHz mono WAV -> (duration, [(t0, t1, word)])."""
    import numpy as np

    with wave.open(str(path), "rb") as wav:
        shape = (wav.getnchannels(), wav.getsampwidth(), wav.getframerate())
        if shape != (1, 2, RATE):
            raise SystemExit(f"{path}: expected 16 kHz mono 16-bit PCM (the .16k.wav "
                             f"transcribe.sh writes), got {shape}")
        frames = wav.getnframes()
        duration = frames / RATE
        plan = windows(duration)
        pieces, step = [], max(1, len(plan) // 10)
        for k, (start, end) in enumerate(plan):
            first, last = round(start * RATE), min(frames, round(end * RATE))
            wav.setpos(first)
            audio = np.frombuffer(wav.readframes(last - first), dtype="<i2")
            result = model.recognize(audio.astype(np.float32) / 32768.0, sample_rate=RATE)
            pieces.append((first / RATE, last / RATE,
                           words_from_tokens(result.tokens or [], result.timestamps or [],
                                             first / RATE, last / RATE)))
            if (k + 1) % step == 0 and k + 1 < len(plan):
                progress(f"    {100 * (k + 1) // len(plan)}% ({k + 1}/{len(plan)} windows)")
    return duration, stitch(pieces)


def main():
    ap = argparse.ArgumentParser(description=__doc__,
                                 formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("wav_files", nargs="+", type=pathlib.Path)
    ap.add_argument("--model", default=MODEL, help=f"onnx-asr model name (default: {MODEL})")
    ap.add_argument("--out-suffix", default=".parakeet.json")
    ap.add_argument("--install-dir", type=pathlib.Path, default=DEFAULT_INSTALL_DIR)
    ap.add_argument("--force", action="store_true", help="recompute existing results")
    args = ap.parse_args()

    model = None
    for src in args.wav_files:
        if src.suffix != ".wav":
            ap.error(f"{src}: pass the .16k.wav that transcribe.sh writes")
        if not src.is_file():
            ap.error(f"no such audio file: {src}")
        out = src.with_suffix(args.out_suffix)
        cached = find_transcript(src.stem, args.install_dir, src.parent)
        if not args.force and (cached or out.exists()):
            print(f"  reusing {cached or out}", flush=True)
            continue
        if model is None:
            import onnx_asr
            # quantization=None is full precision; see the module docstring.
            model = onnx_asr.load_model(args.model, quantization=None).with_timestamps()
        began = time.monotonic()
        duration, words = transcribe(model, src, lambda line: print(line, flush=True))
        write_json(out, {"model": args.model, "precision": "full", "audio": src.name,
                         "duration": round(duration, 3), "window": WINDOW, "overlap": OVERLAP,
                         "words": [{"w": w, "t0": t0, "t1": t1} for t0, t1, w in words]})
        took = time.monotonic() - began
        print(f"  {src.stem}: {len(words)} words in {took:.0f}s "
              f"({duration / max(took, 1e-9):.1f}x realtime) -> {out.name}", flush=True)


if __name__ == "__main__":
    main()
