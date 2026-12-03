"""txfmt — the .tx.json transcript format: read, render, edit, remap.

A .tx.json file is the source of truth for one interview's transcript. The
.md that code-qda codes against is a *render* of it, regenerated whenever a
segment's text changes. Word timings therefore survive editing, which is what
makes click-a-word-to-hear-it possible.

    {
      "version": 1,
      "audio": "ip1feb102026.16k.opus",      # basename, resolved against AUDIO_DIR
      "duration": 4709.27,
      "models": {...},                        # what produced this, for the record
      "speakers": {"SPEAKER_00": "ERICK"},    # cluster id -> display name;
                                              # MANUAL_nn keys are people a
                                              # human added, not pyannote
      "segments": [
        {"id": "s0001", "speaker": "SPEAKER_00", "start": 8.1, "end": 9.2,
         "text": "I see. Okay.",              # current text; edited in place
         "orig": "I see. Okay.",              # what the ASR said; never changes
         "words": [{"w": "I", "t0": 8.1, "t1": 8.2, "p": 0.91}],
         "logprob": -0.13,                    # Whisper's own segment confidence
         "alt": "I see, okay.",               # second-opinion ASR over this span
         "risk": 0.42, "flags": ["disagree"], # computed by flag()
         "status": "unreviewed" | "ok" | "edited",
         "speaker_review_pending": true,     # optional, after splitting a row
         "dropped": true}                    # optional: out of the .md, the
                                              # queue and playback; see drop_segment
      ],
      "edits": [                              # append-only; the audit trail AND
        {"ts": "...", "seg": "s0001",         # the corrections corpus
         "field": "text" | "speaker" | "speaker-review" | "split" | "drop",
                                              # absent on older entries,
         "before": "...", "after": "...",     # which are all text edits
         "by": "rolando", "method": "human"}
      ]
    }

Segments, not turns, are the unit of edit: a turn is a display-time merge of
consecutive same-speaker segments, and merging is what the old pipeline did
irreversibly. Stdlib only — app.py depends on this.
"""

import datetime
import difflib
import hashlib
import json
import os
import re
import stat
import tempfile
from pathlib import Path

VERSION = 1

PAUSE_THRESHOLD = 5.0   # seconds of gap before a pause marker is rendered
MIN_SEG_WORDS = 3       # below this, a low logprob means nothing
REVIEW_BUDGET = 0.15    # flag this fraction of segments, worst first

# Patterns that are probably a mishearing but are also plausible English, so
# they are never substituted — only surfaced for a human to judge with the
# audio in front of them.
SUSPECT = {
    r"\b(?:lighter|ladder|slider)\b": "LiDAR?",
    r"\bdiscourse\b": "DA scores?",
    r"\bshankler\b": "Chandler?",
    r"\bwebinar\b": "VLM?",
    r"\bthank you for watching\b": "hallucination in silence?",
    r"\bnuisance\b": "nuScenes?",
    r"\brepl\b": "repo?",
    r"\bros ?(?:bank|back)\b": "rosbag?",
    r"\b(?:whimo|whmo|wimo|weimo)\b": "Waymo?",
    r"\b(?:eagle|legal|eco) vehicle\b": "ego vehicle?",
    r"\b(?:hanging|hugging) place\b": "Hugging Face?",
    r"\bzo+ey? ?de(?:p|pth)s?\b": "ZoeDepth?",
    r"\b(?:bad|bev) fusion\b": "BEVFusion?",
}


# --- io ---------------------------------------------------------------------


def load(path):
    return json.loads(Path(path).read_text(encoding="utf-8"))


def save(path, tx):
    write_text_atomic(path, json.dumps(tx, indent=1, ensure_ascii=False))


# Read once, while importing is still single-threaded: os.umask can only be
# queried by setting it, which would race with other threads creating files.
_UMASK = os.umask(0)
os.umask(_UMASK)


def write_text_atomic(path, text, mode=None):
    """Replace a file's contents so a reader sees either all or none of them.

    A crash or a concurrent reader mid-write must never find a half-written
    transcript or annotation file, so the text goes to a temporary file in the
    same directory and is renamed over the original. Symlinks are written
    through, and the original's permission bits are kept unless `mode` is
    given.
    """
    target = Path(os.path.realpath(path))
    if mode is None:
        try:
            mode = stat.S_IMODE(os.stat(target).st_mode)
        except FileNotFoundError:
            mode = 0o666 & ~_UMASK
    fd, tmp = tempfile.mkstemp(dir=target.parent, prefix=f".{target.name}.",
                               suffix=".tmp")
    try:
        with os.fdopen(fd, "w", encoding="utf-8", newline="") as fh:
            fh.write(text)
            fh.flush()
            os.fsync(fh.fileno())
        os.chmod(tmp, mode)
        os.replace(tmp, target)
    except BaseException:
        try:
            os.unlink(tmp)
        except FileNotFoundError:
            pass
        raise
    try:  # make the rename itself durable
        dir_fd = os.open(target.parent, os.O_RDONLY)
    except OSError:
        return
    try:
        os.fsync(dir_fd)
    except OSError:
        pass
    finally:
        os.close(dir_fd)


class MarkdownConflict(ValueError):
    """The Markdown contains changes absent from the saved transcript."""

    def __init__(self, path, contents):
        self.overwrite_token = hashlib.sha256(contents.encode("utf-8")).hexdigest()
        super().__init__(
            f"Regenerating {path.name} will overwrite your Markdown edits with "
            "the saved transcript. Save a copy of your work elsewhere before "
            "continuing. You will need to reapply those corrections manually.")


def check_markdown(tx_path, expected, overwrite_token=None):
    """Require confirmation for the current contents before overwriting edits."""
    path = Path(tx_path)
    md_path = path.with_name(path.name.removesuffix(".tx.json") + ".md")
    if md_path.exists():
        contents = md_path.read_text(encoding="utf-8")
        if contents != expected:
            conflict = MarkdownConflict(md_path, contents)
            if overwrite_token != conflict.overwrite_token:
                raise conflict
            return True
    return False


def hms(seconds):
    s = int(seconds)
    return f"{s // 3600:d}:{(s % 3600) // 60:02d}:{s % 60:02d}"


def dur(seconds):
    s = int(seconds)
    return f"{s // 60}m {s % 60:02d}s" if s >= 60 else f"{s}s"


def speaker_name(tx, cluster_id):
    return (tx.get("speakers") or {}).get(cluster_id, cluster_id)


def default_speaker_name(cluster_id):
    """What to call a diarization cluster nobody has named yet: SPEAKER_A, ...

    pyannote numbers clusters from 00 and the review keys count from 1, so
    SPEAKER_00 sat on key 1 and SPEAKER_01 on key 2. A letter has no number to
    be off by one from. The cluster id itself stays SPEAKER_00.
    """
    match = re.fullmatch(r"SPEAKER_(\d+)", cluster_id or "")
    if match and int(match.group(1)) < 26:
        return "SPEAKER_" + chr(ord("A") + int(match.group(1)))
    return cluster_id


# --- flagging ---------------------------------------------------------------
#
# What NOT to use: WhisperX's per-word `score`. It is a wav2vec2 forced-
# alignment posterior, not an ASR confidence — short function words score near
# zero when they are perfectly correct. Flagging on it selected 37% of one
# interview, ranked by how many articles a sentence contained.
#
# What is used instead, in descending order of how well it predicts an actual
# error: disagreement with a second ASR model over the same span; Whisper's own
# segment avg_logprob, ranked *within the file* because recordings differ by
# more than segments within one recording do; and a hand-kept suspect list.


def _norm_words(text):
    return re.findall(r"[a-z0-9']+", (text or "").lower())


def similarity(text_a, text_b):
    """Symmetric word-level agreement, 0.0-1.0. Used for repeat detection."""
    a, b = _norm_words(text_a), _norm_words(text_b)
    if not a or not b:
        return 0.0
    matched = sum(block.size for block in
                  difflib.SequenceMatcher(a=a, b=b, autojunk=False)
                  .get_matching_blocks())
    return (2.0 * matched) / (len(a) + len(b))


# Words too common to carry meaning. An unmatched one of these is noise; an
# unmatched content word is a candidate mishearing.
STOPWORDS = frozenset("""
a an and are as at be been being but by can could did do does for from had has
have he her here his how i if in is it its just like me my no not of on or out
she should so some that the their them then there these they this to up was we
were what when where which who will with would you your yeah yes um uh okay
really very about got kind sort thing things going
""".split())

DISAGREE_MISS = 0.4     # fraction of a segment's words the other model missed
DISAGREE_WORDS = 2      # ...or this many unmatched content words

# How far the second model's placement of the same words may sit from our own
# before the segment's timing is called into question. Forced alignment mostly
# agrees with an independent model to within 30ms across a 90-minute recording,
# so a whole second apart is not drift — it is one of them being wrong about
# where the words are, and playing the segment then lands on the wrong audio.
TIMING_DRIFT = 1.0      # ...taken over the whole segment
TIMING_RUN_DRIFT = 0.5  # ...or sustained across a run of consecutive words,
TIMING_RUN_WORDS = 3    #    which is what tells drift from a one-word spike
TIMING_WORDS = 2        # too few matched words to trust the comparison


def timing_drift(seg):
    """How far this segment's audio position is disputed, in seconds.

    Read from seg["drift"], computed by the pipeline over word pairs the two
    models actually agreed on. Returns None when there was nothing to compare
    or nothing is wrong.
    """
    drift = seg.get("drift") or {}
    dt = drift.get("dt")
    return dt if isinstance(dt, (int, float)) else None


def align_disagreement(seg):
    """(miss_rate, unmatched content words) from the stored global alignment.

    The alignment itself is computed once per file by build_tx.py against the
    whole word stream, NOT segment by segment against a time window. That
    matters: when the two models genuinely disagree over a stretch, one falls
    behind the other by seconds, and a time-windowed comparison then flags
    every *correct* segment after it until they resync. Measured on ip1, that
    cascade produced three flags where one was warranted. Sequence alignment
    has no such failure mode — it matches on order, not on the clock.

    Returns (None, []) when there is nothing to compare.
    """
    align = seg.get("align")
    if not align or not align.get("n"):
        return None, []
    if align["n"] < MIN_SEG_WORDS:
        return None, []
    return align["miss"] / align["n"], list(align.get("words") or [])


def suspect_notes(text):
    return [note for pattern, note in SUSPECT.items()
            if re.search(pattern, text or "", flags=re.IGNORECASE)]


def _repeat_ids(segments, window=4):
    """Segments that repeat a near-identical neighbour.

    Whisper loops: on low-information audio the decoder latches onto a phrase
    and re-emits it for minutes. The repeats are individually fluent, so no
    confidence signal catches them — but they are trivially visible as text.
    """
    flagged = set()
    for i, seg in enumerate(segments):
        words = _norm_words(seg.get("text"))
        if len(words) < MIN_SEG_WORDS:
            continue
        for other in segments[max(0, i - window):i]:
            if similarity(seg.get("text"), other.get("text")) > 0.85:
                flagged.add(id(seg))
                flagged.add(id(other))
                break
    return flagged


def flag(tx, budget=REVIEW_BUDGET):
    """Compute risk/flags per segment. Returns the number flagged.

    Ranking is within-file: the queue is "the worst `budget` of this
    recording", which is the shape a reviewer's time budget actually has. A
    fixed logprob cutoff cannot do that — across these interviews the median
    segment logprob ranges from -0.11 to -0.22, so any absolute threshold
    flags everything in the worst recording and nothing in the best.
    """
    segments = tx.get("segments", [])
    if not segments:
        return 0

    scored = [s for s in segments
              if isinstance(s.get("logprob"), (int, float))
              and len(_norm_words(s.get("orig") or s.get("text"))) >= MIN_SEG_WORDS]
    ordered = sorted(scored, key=lambda s: s["logprob"])
    # rank 0.0 = worst logprob in this file, 1.0 = best
    rank = {id(s): (i / max(1, len(ordered) - 1)) for i, s in enumerate(ordered)}

    repeats = _repeat_ids(segments)

    for seg in segments:
        text = seg.get("text") or ""
        notes = suspect_notes(text)
        dis, odd_words = align_disagreement(seg)

        parts, flags = [], []
        if id(seg) in rank:
            parts.append(1.0 - rank[id(seg)])
        if dis is not None:
            parts.append(dis)
            # Two ways to disagree that matter: the other model missed most of
            # the segment, or it missed specific content words. The second
            # catches a one-word substitution in a long sentence, which barely
            # moves a rate.
            if dis > DISAGREE_MISS or len(odd_words) >= DISAGREE_WORDS:
                flags.append("disagree")
                seg["odd"] = odd_words[:6]
        if id(seg) in repeats:
            flags.append("repeat")
        if timing_drift(seg) is not None:
            flags.append("timing")
        if seg.get("speaker_suggestion"):
            flags.append("speaker")
        seg["risk"] = round(sum(parts) / len(parts), 4) if parts else 0.0
        seg["notes"] = notes
        seg["flags"] = flags

    # Take the worst `budget` by risk, then always add suspect-term hits and
    # hard disagreements however they ranked.
    ranked = sorted(segments, key=lambda s: -s.get("risk", 0.0))
    cutoff = max(1, int(round(len(segments) * budget)))
    queued = {id(s) for s in ranked[:cutoff]}
    for seg in segments:
        if seg.get("notes") or {"disagree", "repeat", "timing", "speaker"} & set(seg.get("flags", [])):
            queued.add(id(seg))

    for seg in segments:
        if id(seg) in queued:
            if "queue" not in seg["flags"]:
                seg["flags"].insert(0, "queue")
        seg.setdefault("status", "unreviewed")
    return sum(1 for s in segments if "queue" in s.get("flags", []))


def queue(tx):
    """Segments that still need review, worst first. A dropped row is decided."""
    return sorted(
        (s for s in tx.get("segments", [])
         if not s.get("dropped") and
         (s.get("speaker_review_pending") or
          ("queue" in s.get("flags", []) and
           (s.get("status") == "unreviewed" or s.get("speaker_suggestion"))))),
        key=lambda s: -s.get("risk", 0.0))


# --- rendering --------------------------------------------------------------


def chunks(tx):
    """The .md as an ordered list of (kind, key, text).

    kind "seg" carries a segment id and is the only text a human edits; kind
    "lit" is scaffolding (headers, speaker labels, pause markers, blank lines)
    derived from segment metadata. Rendering to a string and mapping character
    offsets both work off this one list, so they cannot drift apart.
    """
    out = [("lit", "head", f"# {tx.get('title', 'transcript')}\n\n")]
    prev_end = None
    prev_speaker = None
    for seg in tx.get("segments", []):
        text = (seg.get("text") or "").strip()
        if not text or seg.get("dropped"):
            continue
        gap = seg["start"] - prev_end if prev_end is not None else 0.0
        new_turn = (prev_end is None
                    or seg.get("speaker") != prev_speaker
                    or gap >= PAUSE_THRESHOLD)
        if new_turn:
            if prev_end is not None:
                out.append(("lit", "turn-end", "\n\n"))
                if gap >= PAUSE_THRESHOLD:
                    out.append(("lit", "pause", f"*[pause — {dur(gap)}]*\n\n"))
            label = speaker_name(tx, seg.get("speaker", "UNKNOWN"))
            out.append(("lit", "label",
                        f"**[{hms(seg['start'])}] {label}:** "))
        else:
            out.append(("lit", "join", " "))
        out.append(("seg", seg["id"], text))
        prev_end, prev_speaker = seg["end"], seg.get("speaker")
    out.append(("lit", "tail", "\n"))
    return out


def render_md(tx):
    """-> (markdown, {segment id: (start, end)} character spans)."""
    parts, spans, pos = [], {}, 0
    for kind, key, text in chunks(tx):
        if kind == "seg":
            spans[key] = (pos, pos + len(text))
        parts.append(text)
        pos += len(text)
    return "".join(parts), spans


# --- editing ----------------------------------------------------------------


def find_segment(tx, seg_id):
    for seg in tx.get("segments", []):
        if seg["id"] == seg_id:
            return seg
    return None


def apply_edit(tx, seg_id, new_text, author="", method="human"):
    """Record a correction. Returns the edit, or None if nothing changed.

    The edit log is append-only and is two things at once: the audit trail an
    IRB protocol wants, and the (hypothesis, truth) corpus that feeds keyterm
    biasing and, eventually, a fine-tune. Neither works if a correction is
    applied silently in place.
    """
    seg = find_segment(tx, seg_id)
    if seg is None:
        return None
    before = seg.get("text") or ""
    after = (new_text or "").strip()
    if after == before:
        return None
    seg["text"] = after
    seg["status"] = "edited"
    # Word timings described the ASR hypothesis. Keep them for playback (the
    # span is still right) but mark them as no longer aligned to the text.
    if after != (seg.get("orig") or ""):
        seg["words_stale"] = True
    else:
        seg.pop("words_stale", None)
    edit = {
        "ts": datetime.datetime.now().astimezone().isoformat(timespec="seconds"),
        "seg": seg_id,
        # Which property was corrected. Entries written before speaker editing
        # existed have no "field" and are all text edits, so read it as
        # edit.get("field", "text") — the (hypothesis, truth) corpus that feeds
        # keyterm biasing must not pick up speaker changes as transcript pairs.
        "field": "text",
        "t0": seg["start"],
        "t1": seg["end"],
        "before": before,
        "after": after,
        "by": author,
        "method": method,
    }
    tx.setdefault("edits", []).append(edit)
    return edit


def _timed(word):
    return isinstance(word.get("t0"), (int, float)) and isinstance(word.get("t1"), (int, float))


def _token_key(token):
    return "".join(_norm_words(token)) or token.lower()


def text_timings(seg):
    """Times for the words of a corrected row's text; None for a row as heard.

    A row's "words" are what the ASR heard, and stay that: apply_timings
    matches them by position across the file, and a split cuts by them. Once
    a person retypes the row, its text is aligned back onto them by word
    order, as _split_cuts aligns a split's lines, so each word can still be
    clicked to hear it and lights up as it plays:

      - a word kept as it was, give or take case and punctuation, keeps its
        own time;
      - retyped words take the time of the words they replaced: one for one
        when there are as many, and otherwise the replaced words' whole span,
        shared out by length ("Hugging Face." -> "HuggingFace." takes both);
      - a word typed where the ASR heard nothing gets no time. It shows as
        plain text, not with a neighbour's time.

    Returns one {"w", "t0", "t1", "p", "speaker"} per whitespace-separated
    word of the text, in order, carrying only the fields that are known.
    Confidence ("p") comes only with a word kept as it was: the ASR scored
    its own word, not the one typed over it. Derived on every read and never
    stored, since it follows from the text and the words.
    """
    words = seg.get("words") or []
    text = seg.get("text") or ""
    if not words or (text == (seg.get("orig") or "") and not seg.get("words_stale")):
        return None
    typed = text.split()
    out = [{"w": token} for token in typed]
    matcher = difflib.SequenceMatcher(
        a=[_token_key(w.get("w") or "") for w in words],
        b=[_token_key(token) for token in typed], autojunk=False)
    for tag, i1, i2, j1, j2 in matcher.get_opcodes():
        if tag == "equal" or (tag == "replace" and i2 - i1 == j2 - j1):
            for k in range(j2 - j1):
                word, mine = words[i1 + k], out[j1 + k]
                if not _timed(word):
                    continue
                mine.update(t0=word["t0"], t1=word["t1"])
                if word.get("speaker"):
                    mine["speaker"] = word["speaker"]
                if tag == "equal" and isinstance(word.get("p"), (int, float)):
                    mine["p"] = word["p"]
        elif tag == "replace":
            under = [w for w in words[i1:i2] if _timed(w)]
            if not under:
                continue
            t0, t1 = under[0]["t0"], under[-1]["t1"]
            speakers = {w.get("speaker") for w in under}
            speaker = speakers.pop() if len(speakers) == 1 else None
            sizes = [len(token) for token in typed[j1:j2]]
            total, done = sum(sizes), 0
            for mine, size in zip(out[j1:j2], sizes):
                mine["t0"] = round(t0 + (t1 - t0) * done / total, 3)
                done += size
                mine["t1"] = round(t0 + (t1 - t0) * done / total, 3)
                if speaker:
                    mine["speaker"] = speaker
        # "insert": typed where the ASR heard nothing — no time to give.
        # "delete": words the person removed — nothing to show them on.
    return out


def add_speaker(tx, name):
    """Register a speaker who is not in the diarization. Returns their key.

    Diarization can miss a person entirely — someone who speaks twice in ninety
    minutes may never get a cluster of their own. Manual keys are minted in
    their own MANUAL_nn namespace so they are never confused with something
    pyannote actually found.
    """
    name = (name or "").strip()
    if not name:
        return None
    speakers = tx.setdefault("speakers", {})
    for key, existing in speakers.items():
        if existing.casefold() == name.casefold():
            return key
    n = 0
    while f"MANUAL_{n:02d}" in speakers:
        n += 1
    key = f"MANUAL_{n:02d}"
    speakers[key] = name
    return key


def set_speaker(tx, seg_id, cluster_id, author="", method="human"):
    """Reassign one segment to a different speaker. Returns the edit, or None.

    Only this segment moves. A whole cluster that carries the wrong name is a
    different fix — rename it in tx["speakers"] — and doing it one segment at a
    time would be both tedious and a lie about what went wrong.
    """
    seg = find_segment(tx, seg_id)
    if seg is None or cluster_id not in (tx.get("speakers") or {}):
        return None
    before = seg.get("speaker")
    if cluster_id == before:
        return None
    seg["speaker"] = cluster_id
    seg["status"] = "edited"
    seg.pop("speaker_review_pending", None)
    clear_speaker_suggestion(seg)
    edit = {
        "ts": datetime.datetime.now().astimezone().isoformat(timespec="seconds"),
        "seg": seg_id,
        "field": "speaker",
        "t0": seg["start"],
        "t1": seg["end"],
        "before": speaker_name(tx, before),
        "after": speaker_name(tx, cluster_id),
        "by": author,
        "method": method,
    }
    tx.setdefault("edits", []).append(edit)
    return edit


def _split_cuts(words, pieces):
    """Word index at which each piece after the first begins.

    The pieces' words are aligned to the row's ASR words by word order, the
    same way the second opinion is aligned (see build_tx.align_segments), so a
    break lands on the right word even when the text around it has been
    corrected: a token a person typed maps to its neighbourhood in the audio.
    """
    tokens, owner = [], []
    for i, word in enumerate(words):
        for token in _norm_words(word.get("w")):
            tokens.append(token)
            owner.append(i)
    typed, starts = [], []
    for piece in pieces:
        starts.append(len(typed))
        typed.extend(_norm_words(piece))
    where = [len(tokens)] * (len(typed) + 1)
    for tag, i1, i2, j1, j2 in difflib.SequenceMatcher(
            a=typed, b=tokens, autojunk=False).get_opcodes():
        for k in range(i2 - i1):
            where[i1 + k] = j1 + (k if tag == "equal" else (j2 - j1) * k // (i2 - i1))
    return [owner[where[s]] if where[s] < len(tokens) else len(words) for s in starts[1:]]


def split_segment(tx, seg_id, pieces, author="", method="human"):
    """Split one row into several at a person's line breaks.

    A Whisper segment ends at a pause, not at a change of speaker, so one row
    can hold two people — an interjection inside an answer is the usual case,
    and reassigning the whole row cannot make that right. Each piece takes the
    ASR words under it, so its playback, word clicks and timings stay exact.

    The first piece keeps the row's id, so the edit log and every earlier
    reference to it still point at the start of the same speech; the others
    get new ids. All of them keep the row's speaker: diarization's word labels
    are exactly what was unreliable, and you set each piece's speaker while
    listening. A change to the words is logged first as an ordinary text edit
    over the whole row, so the (hypothesis, truth) corpus is unaffected.

    Returns (edit entries, pieces). Raises ValueError, changing nothing, when
    a piece would have no recorded words to give it a place in the audio.
    """
    seg = find_segment(tx, seg_id)
    if seg is None:
        raise ValueError("No such segment.")
    pieces = [p.strip() for p in pieces if isinstance(p, str) and p.strip()]
    if len(pieces) < 2 or any("\n" in p for p in pieces):
        raise ValueError("A split needs at least two lines of text.")
    words = seg.get("words") or []
    cuts = _split_cuts(words, pieces)
    bounds = [0] + cuts + [len(words)]
    if any(a >= b for a, b in zip(bounds, bounds[1:])):
        raise ValueError("Each new row needs at least one word that is in the recording's "
                         "transcript, so it has a place in the audio. Move the line break.")
    timed = [[w for w in words[a:b] if isinstance(w.get("t0"), (int, float))
              and isinstance(w.get("t1"), (int, float))]
             for a, b in zip(bounds, bounds[1:])]
    if any(not t for t in timed):
        raise ValueError("Some of these words have no timings to split them by.")

    edits = []
    text_edit = apply_edit(tx, seg_id, " ".join(pieces), author=author, method=method)
    if text_edit:
        edits.append(text_edit)

    taken = {s["id"] for s in tx.get("segments", [])}
    source = seg.get("source_id", seg["id"])
    ids, n = [seg_id], 2
    while len(ids) < len(pieces):
        if f"{source}-{n}" not in taken:
            ids.append(f"{source}-{n}")
        n += 1

    # Inner edges come from the words; the outer two stay where they were, so
    # the lead-in and tail a person already listened to do not change.
    starts = [seg["start"]] + [t[0]["t0"] for t in timed[1:]]
    ends = [t[-1]["t1"] for t in timed[:-1]] + [seg["end"]]

    made = []
    for i, (text, a, b) in enumerate(zip(pieces, bounds, bounds[1:])):
        piece = seg if i == 0 else {}
        if i == 0:
            # Whole-row facts that would mislead on part of it: the second
            # model's words and timing for the entire row, and its rank.
            # pipeline/remap_alt.py recomputes them per row.
            for key in ("alt", "align", "odd", "drift", "speaker_suggestion"):
                seg.pop(key, None)
        orig = " ".join(w.get("w", "") for w in words[a:b])
        piece.update({
            "id": ids[i], "speaker": seg["speaker"], "start": starts[i], "end": ends[i],
            "text": text, "orig": orig, "words": words[a:b], "status": "edited",
            "speaker_review_pending": True,
            "source_id": source, "notes": suspect_notes(text),
            "flags": [f for f in seg.get("flags", []) if f == "queue"],
            "risk": seg.get("risk", 0.0),
        })
        for key in ("logprob", "speaker_basis"):
            if key in seg and i:
                piece[key] = dict(seg[key]) if isinstance(seg[key], dict) else seg[key]
        if text != orig:
            piece["words_stale"] = True
        else:
            piece.pop("words_stale", None)
        made.append(piece)

    segments = tx["segments"]
    at = next(i for i, s in enumerate(segments) if s is seg)
    segments[at + 1:at + 1] = made[1:]
    edit = {
        "ts": datetime.datetime.now().astimezone().isoformat(timespec="seconds"),
        "seg": seg_id,
        # Read as edit.get("field", "text"): this is not a (hypothesis, truth)
        # pair, and carries the pieces rather than a before/after string.
        "field": "split",
        "t0": made[0]["start"],
        "t1": made[-1]["end"],
        "before": " ".join(pieces),
        "pieces": pieces,
        "into": ids,
        "at": [p["start"] for p in made[1:]],
        "by": author,
        "method": method,
    }
    tx.setdefault("edits", []).append(edit)
    edits.append(edit)
    return edits, made


def drop_segment(tx, seg_id, drop=True, author="", method="human"):
    """Take a row out of the transcript, or put it back. Returns the edit, or None.

    For audio with nothing in it worth transcribing: noise, an inaudible
    mumble, Whisper hallucinating in silence. The segment stays in the file,
    marked `dropped`, and its text, words, speaker and review status are left
    as they were, so restoring it brings back exactly what was there. Until
    then it is left out of the .md, the review queue and playback. The
    recording itself is never changed.
    """
    seg = find_segment(tx, seg_id)
    if seg is None or bool(seg.get("dropped")) == bool(drop):
        return None
    if drop:
        seg["dropped"] = True
    else:
        seg.pop("dropped", None)
    edit = {
        "ts": datetime.datetime.now().astimezone().isoformat(timespec="seconds"),
        "seg": seg_id,
        # Read as edit.get("field", "text"): not a (hypothesis, truth) pair, so
        # the row's words go in "text", never in "before"/"after".
        "field": "drop",
        "action": "drop" if drop else "restore",
        "t0": seg["start"],
        "t1": seg["end"],
        "text": seg.get("text") or "",
        "by": author,
        "method": method,
    }
    tx.setdefault("edits", []).append(edit)
    return edit


def mark_reviewed(tx, seg_id, status="ok", author=""):
    seg = find_segment(tx, seg_id)
    if seg is None:
        return False
    if status == 'ok' and seg.get('speaker_suggestion'):
        review_speaker(tx, seg_id, 'keep', seg['speaker_suggestion'], author=author)
    if status == 'ok' and seg.pop('speaker_review_pending', False) and seg.get('status') == 'edited':
        return True  # Confirm the inherited speaker and keep the split's edited status.
    seg["status"] = status
    return True


def review_speaker(tx, seg_id, action, expected, author=""):
    """Resolve a suggestion explicitly; reject a stale or conflicting decision."""
    seg = find_segment(tx, seg_id)
    suggestion = (seg or {}).get('speaker_suggestion') or {}
    target = expected.get('speaker') if isinstance(expected, dict) else None
    protected = any(e.get('seg') == seg_id and e.get('field') in ('speaker', 'speaker-review')
                    for e in tx.get('edits', []))
    if (not seg or action not in ('accept', 'keep') or protected or not target
            or target not in tx.get('speakers', {})
            or any(suggestion.get(k) != expected.get(k) for k in ('speaker', 'start', 'end'))
            or suggestion.get('start') != seg.get('start')
            or suggestion.get('end') != seg.get('end')):
        raise ValueError('This speaker suggestion changed. Reload the transcript before deciding.')
    if action == 'accept':
        edit = set_speaker(tx, seg_id, target, author=author)
    else:
        edit = {
            'ts': datetime.datetime.now().astimezone().isoformat(timespec='seconds'),
            'seg': seg_id, 'field': 'speaker-review', 'action': 'keep',
            't0': seg['start'], 't1': seg['end'],
            'before': speaker_name(tx, seg['speaker']),
            'after': speaker_name(tx, seg['speaker']),
            'suggested': speaker_name(tx, target), 'by': author, 'method': 'human',
        }
        tx.setdefault('edits', []).append(edit)
    clear_speaker_suggestion(seg)
    return edit


def clear_speaker_suggestion(seg):
    seg.pop('speaker_suggestion', None)
    if 'flags' in seg:
        seg['flags'] = [f for f in seg['flags'] if f != 'speaker']


# --- annotation remapping ---------------------------------------------------


def remap_annotations(annotations, old_spans, new_spans, old_md, new_md,
                      changed_segments):
    """Move code annotations onto the re-rendered .md.

    Annotations are character offsets into the .md, so any transcript edit
    shifts every offset after it. Segment spans are the anchors: an annotation
    inside an unchanged segment moves with that segment exactly. One that
    overlaps edited text cannot be moved honestly, so it is marked `stale`
    instead of being silently relocated onto words nobody chose.

    Returns (annotations, moved, stale).
    """
    changed = set(changed_segments)
    ordered = sorted(old_spans.items(), key=lambda kv: kv[1][0])
    moved = stale = 0

    def locate(offset):
        """-> (segment id, offset within segment) for an offset in old_md."""
        for seg_id, (start, end) in ordered:
            if start <= offset <= end:
                return seg_id, offset - start
        return None, None

    for ann in annotations:
        start, end = ann.get("start"), ann.get("end")
        if not isinstance(start, int) or not isinstance(end, int):
            continue
        # Already correct? Cheapest and most common case after a no-op render.
        if old_md == new_md:
            continue
        a_seg, a_off = locate(start)
        b_seg, b_off = locate(end)
        if a_seg is None or b_seg is None:
            ann["stale"] = True
            stale += 1
            continue
        if a_seg in changed or b_seg in changed:
            ann["stale"] = True
            stale += 1
            continue
        if a_seg not in new_spans or b_seg not in new_spans:
            ann["stale"] = True
            stale += 1
            continue
        new_start = new_spans[a_seg][0] + a_off
        new_end = new_spans[b_seg][0] + b_off
        if new_md[new_start:new_end] != old_md[start:end]:
            ann["stale"] = True
            stale += 1
            continue
        if (new_start, new_end) != (start, end):
            ann["start"], ann["end"] = new_start, new_end
            moved += 1
        ann.pop("stale", None)
    return annotations, moved, stale
