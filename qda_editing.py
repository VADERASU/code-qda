"""Transcript verification, edits and annotation remapping."""
from __future__ import annotations

import json
from typing import TYPE_CHECKING

import qda_notes
import txfmt
from qda_coding import clean_annotations, file_rev, write_json
from qda_media import audio_available
from qda_projects import MAX_TEXT_LENGTH

if TYPE_CHECKING:
    from app import Handler


def served_piece(piece, spans):
    """A split's row as /api/tx would serve it: with its span and timings."""
    out = dict(piece, span=spans.get(piece["id"]))
    timings = txfmt.text_timings(piece)
    if timings is not None:
        out["text_words"] = timings
    return out


# --- transcript verification ------------------------------------------
#
# The .tx.json is the source of truth for a transcript; the .md that codes
# are applied to is a render of it. Editing a segment therefore rewrites
# the .md, which shifts every character offset after the edit — and code
# annotations *are* character offsets. So every edit re-renders and remaps
# in one place, here, under the project's write lock. Nothing else may
# write the .md.


def _tx_path(request: Handler, name):
    stem = name
    for suffix in (".md", ".tx.json"):
        if stem.endswith(suffix):
            stem = stem[: -len(suffix)]
            break
    fp = request.project.document_path(stem + ".tx.json")
    return fp if fp and fp.is_file() else None


def get_tx(request: Handler, params):
    fp = _tx_path(request, params.get("name", [""])[0])
    if fp is None:
        request._status(404)
        return
    try:
        tx = txfmt.load(fp)
    except Exception as e:
        print(f"tx read error: {e}", flush=True)
        request._status(500)
        return
    _md, spans = txfmt.render_md(tx)
    for seg in tx.get("segments", []):
        seg["span"] = spans.get(seg["id"])
        timings = txfmt.text_timings(seg)
        if timings is not None:
            seg["text_words"] = timings
    tx["audioAvailable"] = audio_available(request.project, tx)
    request._json(tx)


class _EditError(ValueError):
    def __init__(self, status, message):
        super().__init__(message)
        self.status = status


def _apply_correction(tx, seg, payload, author):
    """Validate and apply a correction in memory before writing any files."""
    seg_id = seg["id"]
    method = str(payload.get("method") or "human")

    edit = None
    pieces = None
    if "drop" in payload:
        # Its own request too, and it leaves the review status alone:
        # restoring a row brings back the state it was dropped in.
        if (not isinstance(payload["drop"], bool) or any(k in payload for k in
                ('text', 'speaker', 'newSpeaker', 'status', 'speakerDecision', 'split'))):
            raise _EditError(400, 'Invalid drop')
        edit = txfmt.drop_segment(tx, seg_id, payload["drop"],
                                  author=author, method=method)
    elif seg.get("dropped"):
        raise _EditError(409, 'This row was dropped. Restore it before changing it.')
    if "split" in payload:
        # Its own request: the pieces carry the text, and each piece's
        # speaker is set afterwards, one at a time, while listening.
        split = payload["split"]
        if (not isinstance(split, list) or not all(isinstance(p, str) for p in split)
                or any(k in payload for k in
                       ('text', 'speaker', 'newSpeaker', 'status', 'speakerDecision'))):
            raise _EditError(400, 'Invalid split')
        try:
            edits, pieces = txfmt.split_segment(tx, seg_id, split,
                                                author=author, method=method)
        except ValueError as error:
            raise _EditError(409, str(error)) from error
        edit = edits[-1]
    decision = payload.get('speakerDecision')
    if decision is not None:
        if (not isinstance(decision, dict) or
                any(k in payload for k in ('text', 'speaker', 'newSpeaker', 'status'))):
            raise _EditError(400, 'Invalid speaker decision')
        try:
            edit = txfmt.review_speaker(tx, seg_id, decision.get('action'),
                                        decision, author=author)
        except ValueError as error:
            raise _EditError(409, str(error)) from error
    if isinstance(payload.get("text"), str):
        edit = txfmt.apply_edit(
            tx, seg_id, payload["text"], author=author, method=method)

    # Reassigning a segment to a person diarization missed entirely:
    # mint them a key first, then attach the segment to it.
    speaker = payload.get("speaker")
    if isinstance(payload.get("newSpeaker"), str):
        speaker = txfmt.add_speaker(tx, payload["newSpeaker"])
    if isinstance(speaker, str):
        edit = txfmt.set_speaker(
            tx, seg_id, speaker, author=author, method=method) or edit

    if isinstance(payload.get("status"), str):
        txfmt.mark_reviewed(tx, seg_id, payload["status"], author=author)
    elif (edit is not None and edit.get('field') != 'drop'
          and (decision or {}).get('action') != 'keep'):
        txfmt.mark_reviewed(tx, seg_id, "edited")
    return edit, pieces


def tx_edit(request: Handler, params):
    """Apply one correction: edit, re-render the .md, remap annotations."""
    fp = _tx_path(request, params.get("name", [""])[0])
    if fp is None:
        request._status(404)
        return
    try:
        payload = request.body
        seg_id = payload.get("seg")
        if not isinstance(seg_id, str):
            request._status(400)
            return

        tx = txfmt.load(fp)
        seg = txfmt.find_segment(tx, seg_id)
        if seg is None:
            request._status(404)
            return
        old_md, old_spans = txfmt.render_md(tx)
        overwrite_token = payload.get("overwriteToken")
        overwritten = txfmt.check_markdown(fp, old_md, overwrite_token)

        # Signed in, the edit log records who: from the session, never the
        # request. Locally there are no accounts, so the client may say.
        if request.user is not None:
            author = request.user.get("handle") or ""
        else:
            author = str(payload.get("by") or "")
        edit, pieces = _apply_correction(tx, seg, payload, author)

        new_md, new_spans = txfmt.render_md(tx)
        moved = stale = 0
        if new_md != old_md or overwritten:
            moved, stale = _rewrite_md(
                fp, old_md, new_md, old_spans, new_spans, {seg_id},
                overwrite_token)
        txfmt.save(fp, tx)

        request._json({"ok": True, "edit": edit, "moved": moved, "stale": stale,
                       "segment": {"id": seg["id"], "text": seg["text"],
                                   "status": seg["status"],
                                   "speaker": seg.get("speaker"),
                                   "speakerSuggestion": seg.get('speaker_suggestion'),
                                   "speakerReviewPending": bool(seg.get('speaker_review_pending')),
                                   "flags": seg.get('flags', []),
                                   "dropped": bool(seg.get("dropped")),
                                   "wordsStale": bool(seg.get("words_stale")),
                                   "textWords": txfmt.text_timings(seg)},
                       "speakers": tx.get("speakers") or {},
                       # A split's rows, whole: the view inserts the new ones.
                       "pieces": [served_piece(p, new_spans) for p in pieces]
                                 if pieces else None,
                       "span": new_spans.get(seg_id),
                       # Every offset after the edit has moved, and the
                       # verification view hands one back to the coding view
                       # when it closes. Cheaper than re-fetching the tx.
                       "spans": new_spans if new_md != old_md or overwritten else None})
    except _EditError as e:
        request._json({"error": str(e)}, status=e.status)
    except txfmt.MarkdownConflict as e:
        request._json({"error": str(e), "overwriteToken": e.overwrite_token}, status=409)
    except Exception as e:
        print(f"tx-edit error: {e}", flush=True)
        request._status(500)


def _rewrite_md(tx_path, old_md, new_md, old_spans, new_spans, changed,
                overwrite_token=None):
    """Write the re-rendered .md and move code annotations onto it."""
    overwritten = txfmt.check_markdown(tx_path, old_md, overwrite_token)
    stem = tx_path.name[: -len(".tx.json")]
    txfmt.write_text_atomic(tx_path.parent / (stem + ".md"), new_md)

    notes_file = tx_path.parent / (stem + ".notes.json")
    notes = qda_notes.read_notes(notes_file)
    if overwritten:
        notes_changed = qda_notes.mark_stale(notes)
    else:
        notes_changed = qda_notes.remap_notes(notes, old_spans, new_spans, old_md, new_md, changed)
    if notes_changed:
        qda_notes.write_notes(notes_file, notes)

    af = tx_path.parent / (stem + ".annot.json")
    if not af.exists():
        return 0, 0
    try:
        annotations = json.loads(af.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return 0, 0
    if not isinstance(annotations, list):
        return 0, 0
    if overwritten:
        # Their offsets refer to independently edited Markdown, so the
        # old transcript's segment spans cannot safely relocate them.
        for annotation in annotations:
            annotation["stale"] = True
        moved, stale = 0, len(annotations)
    else:
        annotations, moved, stale = txfmt.remap_annotations(
            annotations, old_spans, new_spans, old_md, new_md, changed)
    write_json(af, annotations)
    if stale:
        print(f"{stem}: {moved} annotations moved, {stale} marked stale "
              f"(their text was edited)", flush=True)
    return moved, stale


def _edit_bounds(old, new):
    """-> (prefix, suffix): how much text the edit left alone at each end."""
    limit = min(len(old), len(new))
    prefix = 0
    while prefix < limit and old[prefix] == new[prefix]:
        prefix += 1
    suffix = 0
    while suffix < limit - prefix and old[-suffix - 1] == new[-suffix - 1]:
        suffix += 1
    return prefix, suffix


def _move_passage(item, old, new, prefix, suffix):
    """Move one passage onto the edited text. -> whether it moved.

    Raises ValueError if the passage changed or cannot be found uniquely."""
    start, end = item["start"], item["end"]
    quote = qda_notes.browser_text(item["text"])
    if not quote or old[start:end] != quote or end > len(old) or item.get("stale"):
        raise ValueError
    if end <= prefix:
        return False
    if start >= len(old) - suffix:
        position = start + len(new) - len(old)
    else:
        position = new.find(quote)
        if position < 0 or new.find(quote, position + 1) >= 0 or old.find(quote) != old.rfind(quote):
            raise ValueError
    if position == start:
        return False
    item.update(start=position, end=position + len(quote))
    return True


def _move_passages(annotations, old, new):
    """Keep untouched ends in place and require unique matches inside the edit."""
    old, new = qda_notes.browser_text(old), qda_notes.browser_text(new)
    bounds = _edit_bounds(old, new)
    return sum(_move_passage(ann, old, new, *bounds) for ann in annotations)


def _move_notes(notes, old, new):
    """Move passage notes onto the edited text. Unlike a coding, a note on a
    passage that changed does not stop the edit: it is marked stale and keeps
    its quote. -> whether any note changed."""
    old, new = qda_notes.browser_text(old), qda_notes.browser_text(new)
    bounds = _edit_bounds(old, new)
    changed = False
    for note in notes:
        if note["start"] is None or note.get("stale"):
            continue
        try:
            changed |= _move_passage(note, old, new, *bounds)
        except ValueError:
            note["stale"] = True
            changed = True
    return changed


def edit_text(request: Handler, params):
    """Save reviewed Markdown under the project lock, never a rendered audio transcript."""
    name = params.get("name", [""])[0]
    target = request.project.md_dir / name
    if not name.endswith(".md") or not target.is_file():
        request._status(404)
        return
    if target.with_suffix(".tx.json").exists():
        request._json({"error": "Use audio verification to edit this transcript."}, status=409)
        return
    data = request.body
    text = data.get("content")
    if (not isinstance(text, str) or not text.strip() or "\x00" in text
            or len(text) > MAX_TEXT_LENGTH or any(0xD800 <= ord(c) <= 0xDFFF for c in text)):
        request._json({"error": "Enter valid text up to one million characters."}, status=400)
        return
    text = text.replace("\r\n", "\n").replace("\r", "\n")
    af = target.with_suffix(".annot.json")
    if data.get("textRev") != file_rev(target) or data.get("rev") != file_rev(af):
        request._json({"error": "Text or codes changed. Copy your edits and reopen the document."}, status=409)
        return
    old = target.read_text(encoding="utf-8")
    try:
        annotations = json.loads(af.read_text(encoding="utf-8")) if af.exists() else []
        if clean_annotations(annotations) is None:
            raise ValueError
        moved = _move_passages(annotations, old, text) if annotations else 0
    except ValueError:
        request._json({"error": "A coded passage changed or cannot be located uniquely. "
                                "Keep its original wording or review its codes before editing."}, status=409)
        return
    ocr = data.get("ocr") is True
    marker = target.with_suffix(".ocr.json")
    if ocr and (not target.with_suffix(".pdf").is_file() or marker.exists()):
        request._json({"error": "OCR cleanup is no longer available. Reload the document."}, status=409)
        return
    notes_file = qda_notes.notes_path(target)
    notes = qda_notes.read_notes(notes_file)
    notes_moved = _move_notes(notes, old, text)
    txfmt.write_text_atomic(target, text)
    try:
        if ocr:
            write_json(marker, {"engine": "olmocr", "reviewed": True})
        if moved:
            write_json(af, annotations)
        if notes_moved:
            qda_notes.write_notes(notes_file, notes)
    except OSError:
        txfmt.write_text_atomic(target, old)
        if ocr:
            marker.unlink(missing_ok=True)
        raise
    request._json({"ok": True, "moved": moved})
