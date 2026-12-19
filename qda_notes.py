"""Notes: memos and comment threads on passages of a document.

A note marks its passage with its own offsets, never with a coding's id.
Passages often carry several codes, and codings come and go: a merge drops
one that repeats another, a code gets removed. A note attached to a coding
would have to pick one of them and would disappear with it. `codeIds` says
which codes, if any, the note is about. The note's span plus a code id names
exactly one coding, because no two codings share both.

On disk, <stem>.notes.json beside the .md is a list of

    {"id", "start", "end", "text", "codeIds": [...],
     "entries": [{"id", "body", "ts", "by"?, "edited"?}],
     "resolved"?: {"ts", "by"?}, "stale"?: true}

A note whose start and end are null is about the whole document. A memo is a
note with one entry; replies make it a thread. Everyone in a project sees
every note. Changes go one note at a time, each under the project lock, so
two people only contend when they change the same note.
"""
from __future__ import annotations

import json
import secrets
from pathlib import Path
from typing import TYPE_CHECKING

import txfmt
from qda_coding import code_redirects, codebook_ids, coded_spans, file_rev, now_stamp
from qda_projects import ID_RE

if TYPE_CHECKING:
    from app import Handler

MAX_BODY_LENGTH = 20_000        # characters in one entry
MAX_ENTRIES = 500               # in one note
MAX_NOTES = 5_000               # in one document
MAX_CODE_IDS = 50


def notes_path(md_path):
    return Path(md_path).with_name(Path(md_path).name[:-len(".md")] + ".notes.json")


def browser_text(text):
    """One character per UTF-16 code unit, matching JavaScript string offsets."""
    if text.isascii():
        return text
    return "".join(chr(unit) for unit in memoryview(text.encode("utf-16")[2:]).cast("H"))


def _stamp(raw):
    """A {ts, by?} record in its on-disk shape, or None."""
    if not isinstance(raw, dict) or not isinstance(raw.get("ts"), str):
        return None
    out = {"ts": raw["ts"]}
    if isinstance(raw.get("by"), str) and raw["by"]:
        out["by"] = raw["by"]
    return out


def _clean_entry(raw):
    if not isinstance(raw, dict):
        return None
    entry_id, body = raw.get("id"), raw.get("body")
    stamp = _stamp(raw)
    if not (isinstance(entry_id, str) and ID_RE.fullmatch(entry_id)
            and isinstance(body, str) and body.strip() and stamp):
        return None
    entry = {"id": entry_id, "body": body, **stamp}
    if isinstance(raw.get("edited"), str):
        entry["edited"] = raw["edited"]
    return entry


def _int(value):
    return isinstance(value, int) and not isinstance(value, bool)


def _clean_note(raw):
    """One note in its on-disk shape, or None if it is unusable."""
    if not isinstance(raw, dict) or not isinstance(raw.get("id"), str) \
            or not ID_RE.fullmatch(raw["id"]):
        return None
    start, end = raw.get("start"), raw.get("end")
    if start is None and end is None:
        text = ""
    elif _int(start) and _int(end) and 0 <= start < end and isinstance(raw.get("text"), str):
        text = raw["text"]
    else:
        return None
    if not isinstance(raw.get("entries"), list):
        return None
    entries = [e for e in map(_clean_entry, raw["entries"]) if e]
    if not entries:
        return None
    codes = raw.get("codeIds")
    code_ids = []
    for code_id in codes if isinstance(codes, list) else []:
        if isinstance(code_id, str) and ID_RE.fullmatch(code_id) and code_id not in code_ids:
            code_ids.append(code_id)
    note = {"id": raw["id"], "start": start, "end": end, "text": text,
            "codeIds": code_ids, "entries": entries}
    resolved = _stamp(raw.get("resolved"))
    if resolved:
        note["resolved"] = resolved
    if raw.get("stale") is True:
        note["stale"] = True
    return note


def read_notes(path):
    """A document's notes, skipping any that are malformed."""
    try:
        data = json.loads(Path(path).read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return []
    return [n for n in map(_clean_note, data if isinstance(data, list) else []) if n]


def write_notes(path, notes):
    """Replace a document's notes. With none left, the file goes too."""
    path = Path(path)
    if notes:
        txfmt.write_text_atomic(path, json.dumps(notes, indent=2, ensure_ascii=False))
    else:
        path.unlink(missing_ok=True)


def _span(item):
    return item.get("start"), item.get("end")


def follow_codings(notes, before, after):
    """Move notes with the codings they are about. -> whether any changed.

    `before` and `after` are a document's codings either side of one save.
    A note moves only when every coding at its span that it is about (any
    coding, for a note about the passage) moved to the same new span or code,
    and none stayed behind. A note about several codes stays put while any of
    them is still applied there. Removing a coding never moves or deletes a
    note.
    """
    previous = {a["id"]: a for a in before
                if isinstance(a, dict) and isinstance(a.get("id"), str)}
    moves = {}
    for ann in after:
        old = previous.get(ann["id"])
        if old is not None and (_span(old), old.get("codeId")) != (_span(ann), ann["codeId"]):
            moves[ann["id"]] = (old, ann)
    if not moves:
        return False
    changed = False
    for note in notes:
        span = _span(note)
        if note.get("stale") or span[0] is None:
            continue
        about = note["codeIds"]
        moved = [(old, new) for old, new in moves.values()
                 if _span(old) == span and (not about or old.get("codeId") in about)]
        targets = {_span(new) for _, new in moved}
        if len(targets) != 1:
            continue
        target = targets.pop()
        if not about and target == span:
            continue  # recoded in place: a note about the passage stays as it is
        moved_ids = {new["id"] for _, new in moved}
        if any(_span(a) == span and a["id"] not in moved_ids
               and (not about or a["codeId"] in about) for a in after):
            continue
        recoded = {old.get("codeId"): new["codeId"] for old, new in moved}
        note["start"], note["end"] = target
        note["text"] = moved[0][1].get("text", note["text"])
        note["codeIds"] = list(dict.fromkeys(recoded.get(c, c) for c in about))
        changed = True
    return changed


def redirect_notes(notes, redirects):
    """Point notes about merged-away codes at the codes that took them over.
    -> how many notes changed."""
    changed = 0
    for note in notes:
        codes = list(dict.fromkeys(redirects.get(c, c) for c in note["codeIds"]))
        if codes != note["codeIds"]:
            note["codeIds"] = codes
            changed += 1
    return changed


def mark_stale(notes):
    """Mark every passage note stale. -> whether any changed."""
    changed = False
    for note in notes:
        if note["start"] is not None and not note.get("stale"):
            note["stale"] = True
            changed = True
    return changed


def remap_notes(notes, old_spans, new_spans, old_md, new_md, changed_segments):
    """Move passage notes onto a re-rendered transcript, as its codings are
    moved. -> whether any changed."""
    passages = [n for n in notes if n["start"] is not None]
    before = json.dumps(passages)
    txfmt.remap_annotations(passages, old_spans, new_spans, old_md, new_md, changed_segments)
    return json.dumps(passages) != before


# --- requests -------------------------------------------------------------

def _document(request: Handler, params):
    """The .md for ?name=, or None after answering 404."""
    name = params.get("name", [""])[0]
    path = request.project.md_dir / name
    if not name.endswith(".md") or not path.is_file():
        request._status(404)
        return None
    return path


def _author(request: Handler):
    return request.user.get("handle") if request.user is not None else None


def served(request: Handler, notes):
    """Notes as the client sees them: each entry says whether it is yours to
    edit. Locally there are no accounts, so every entry is."""
    me = _author(request)
    local = request.user is None
    return [{**note, "entries": [{**e, "mine": local or (bool(me) and e.get("by") == me)}
                                 for e in note["entries"]]} for note in notes]


def document_notes(request: Handler, md_path):
    """Include the reader's edit permissions in the offline snapshot."""
    return served(request, read_notes(notes_path(md_path)))


def _reply(request: Handler, md_path, notes, **extra):
    request._json({"ok": True, "notes": served(request, notes),
                   "owner": request.user["email"] if request.user else None,
                   "rev": file_rev(notes_path(md_path)), **extra})


def get_related_notes(request: Handler, params):
    """A thread can reference a code even after its coding is removed.

    Return both sets in one pass so switching between them is local. Only
    read annotation files for documents that actually have passage notes.
    """
    code_id = params.get("codeId", [""])[0]
    if not ID_RE.fullmatch(code_id):
        request._status(400)
        return
    project = request.project
    results = []
    for path in sorted(project.documents(".notes.json")):
        name = path.relative_to(project.md_dir).as_posix().removesuffix(".notes.json") + ".md"
        md_path = project.md_dir / name
        with project.lock:
            if not md_path.is_file():
                continue
            notes = [n for n in read_notes(path) if n["start"] is not None]
            if not notes:
                continue
            spans = set(coded_spans(md_path, code_id))
        for note in notes:
            coded = not note.get("stale") and _span(note) in spans
            if coded or code_id in note["codeIds"]:
                results.append({"file": name, "coded": coded, "note": note})
    request._json(results)


def get_notes(request: Handler, params):
    md_path = _document(request, params)
    if md_path is None:
        return
    with request.project.lock:
        notes = read_notes(notes_path(md_path))
        _reply(request, md_path, notes)


def _body(data):
    body = data.get("body")
    if not isinstance(body, str):
        return None
    body = body.replace("\r\n", "\n").replace("\r", "\n").strip()
    if not body or len(body) > MAX_BODY_LENGTH or "\x00" in body:
        return None
    return body


def _new_id():
    return secrets.token_urlsafe(9)


def _entry(request: Handler, body, client_id):
    entry = {"id": client_id or _new_id(), "body": body, "ts": now_stamp()}
    author = _author(request)
    if author:
        entry["by"] = author
    return entry


def _code_ids(request: Handler, raw):
    """The codes a new note is about: valid ids in the codebook, any merged
    away since the tab loaded redirected to the codes that took them over."""
    if raw is None:
        return []
    if not isinstance(raw, list) or len(raw) > MAX_CODE_IDS:
        return None
    present = codebook_ids(request.project)
    redirects = code_redirects(request.project, present)
    out = []
    for code_id in raw:
        if not isinstance(code_id, str) or not ID_RE.fullmatch(code_id):
            return None
        code_id = redirects.get(code_id, code_id)
        if "owner" in request.body and code_id not in present:
            raise _Refused(409, "A code this note refers to no longer exists.")
        if code_id in present and code_id not in out:
            out.append(code_id)
    return out


class _Refused(Exception):
    def __init__(self, status, message):
        super().__init__(message)
        self.status = status


def _find(notes, data):
    note = next((n for n in notes if n["id"] == data.get("id")), None)
    if note is None:
        raise _Refused(404, "This note was deleted.")
    return note


def _find_entry(request: Handler, note, data):
    entry = next((e for e in note["entries"] if e["id"] == data.get("entryId")), None)
    if entry is None:
        raise _Refused(404, "This comment was deleted.")
    if request.user is not None and entry.get("by") != _author(request):
        raise _Refused(403, "Only the person who wrote a comment can change it.")
    if "previous" in data and data["previous"] != entry["body"]:
        if data["action"] != "edit" or _body(data) != entry["body"]:
            raise _Refused(409, "This comment changed on another device.")
    return entry


def _add(request: Handler, md_path, notes, data):
    body = _body(data)
    code_ids = _code_ids(request, data.get("codeIds"))
    start, end, text = data.get("start"), data.get("end"), data.get("text")
    if body is None or code_ids is None:
        raise _Refused(400, "Write a note of up to 20,000 characters.")
    if len(notes) >= MAX_NOTES:
        raise _Refused(400, "This document has too many notes.")
    if start is None and end is None:
        if code_ids:
            raise _Refused(400, "A note about the whole document cannot be about codes.")
        text = ""
    else:
        if not (_int(start) and _int(end) and 0 <= start < end and isinstance(text, str)):
            raise _Refused(400, "Malformed passage.")
        content = browser_text(md_path.read_text(encoding="utf-8"))
        if end > len(content) or content[start:end] != browser_text(text):
            raise _Refused(409, "The document text changed. Reload it and add the note again.")
    client_id = data.get("clientId")
    note = {"id": client_id or _new_id(), "start": start, "end": end, "text": text,
            "codeIds": code_ids, "entries": [_entry(request, body, client_id)]}
    notes.append(note)
    return note["id"]


def _reply_to(request: Handler, notes, data):
    note = _find(notes, data)
    body = _body(data)
    if body is None:
        raise _Refused(400, "Write a reply of up to 20,000 characters.")
    if len(note["entries"]) >= MAX_ENTRIES:
        raise _Refused(400, "This note has too many replies.")
    note["entries"].append(_entry(request, body, data.get("clientId")))
    note.pop("resolved", None)  # a reply reopens the discussion


def _edit(request: Handler, notes, data):
    entry = _find_entry(request, _find(notes, data), data)
    body = _body(data)
    if body is None:
        raise _Refused(400, "Write a note of up to 20,000 characters.")
    if body != entry["body"]:
        entry["body"] = body
        entry["edited"] = now_stamp()


def _delete(request: Handler, notes, data):
    note = _find(notes, data)
    entry = _find_entry(request, note, data)
    note["entries"].remove(entry)
    if not note["entries"]:
        notes.remove(note)


def _resolve(request: Handler, notes, data):
    note = _find(notes, data)
    if "lastEntry" in data and data["lastEntry"] != note["entries"][-1]["id"]:
        raise _Refused(409, "This discussion changed on another device.")
    if data.get("resolved") is True:
        note["resolved"] = {"ts": now_stamp()}
        if _author(request):
            note["resolved"]["by"] = _author(request)
    elif data.get("resolved") is False:
        note.pop("resolved", None)
    else:
        raise _Refused(400, "Say whether the note is resolved.")


def _already_added(request: Handler, notes, data):
    """Use a device-generated id for both a new thread and its first entry.
    Replies can then refer to it offline, and a lost response is safe to retry."""
    key = data.get("clientId")
    if key is None:
        return False
    if not isinstance(key, str) or not ID_RE.fullmatch(key):
        raise _Refused(400, "Invalid comment id.")
    target = key if data["action"] == "add" else data.get("id")
    for note in notes:
        for entry in note["entries"]:
            if entry["id"] == key:
                if (note["id"] == target and entry.get("by") == _author(request)
                        and entry["body"] == _body(data)):
                    return True
                raise _Refused(409, "This comment id is already in use.")
        if note["id"] == key:
            raise _Refused(409, "The original comment was deleted.")
    return False


def change_notes(request: Handler, params):
    """Add a note, or reply to, edit, delete or resolve one. Runs under the
    project lock; answers with every note on the document, so the tab also
    picks up what others changed."""
    md_path = _document(request, params)
    if md_path is None:
        return
    data = request.body
    if "owner" in data and (not request.user or data["owner"] != request.user["email"]):
        request._status(403)
        return
    path = notes_path(md_path)
    notes = read_notes(path)
    action = data.get("action")
    extra = {}
    try:
        if action in ("add", "reply") and _already_added(request, notes, data):
            if action == "add":
                extra["id"] = data["clientId"]
            _reply(request, md_path, notes, **extra)
            return
        if action == "add":
            extra["id"] = _add(request, md_path, notes, data)
        elif action == "reply":
            _reply_to(request, notes, data)
        elif action == "edit":
            _edit(request, notes, data)
        elif action == "delete":
            _delete(request, notes, data)
        elif action == "resolve":
            _resolve(request, notes, data)
        else:
            raise _Refused(400, "Unknown action.")
    except _Refused as refused:
        request._json({"error": str(refused), "notes": served(request, read_notes(path))},
                      status=refused.status)
        return
    write_notes(path, notes)
    _reply(request, md_path, notes, **extra)
