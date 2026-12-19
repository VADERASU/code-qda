"""Project files, shared code trees and transcript annotations."""
from __future__ import annotations

import datetime
import hashlib
import json
import re
import shutil
from bisect import bisect_left, bisect_right
from pathlib import Path
from typing import TYPE_CHECKING

import txfmt
from qda_media import audio_available
from qda_projects import ID_RE, MAX_TEXT_LENGTH, SANDBOX, normalize_starter_colors

if TYPE_CHECKING:
    from app import Handler
    from qda_projects import Project


COLOR_RE = re.compile(r"#(?:[0-9A-Fa-f]{3,4}|[0-9A-Fa-f]{6}|[0-9A-Fa-f]{8})")
MAX_NAME_LENGTH = 1000
MAX_MEMO_LENGTH = 20_000


def file_rev(path):
    """A version stamp for an annotation file: changes whenever it does."""
    try:
        return hashlib.sha256(Path(path).read_bytes()).hexdigest()[:32]
    except FileNotFoundError:
        return "none"


def _invalid_memo(node):
    if not isinstance(node, dict) or "memo" not in node:
        return False
    memo = node["memo"]
    return not isinstance(memo, str) or len(memo) > MAX_MEMO_LENGTH or "\x00" in memo


def _clean_node(raw, index):
    """One code-tree node in its on-disk shape, or None if it is unusable."""
    if not isinstance(raw, dict):
        return None
    code_id, name = raw.get("id"), raw.get("name")
    if not isinstance(code_id, str) or not ID_RE.fullmatch(code_id):
        return None
    if not isinstance(name, str) or not name.strip() or len(name) > MAX_NAME_LENGTH:
        return None
    parent_id = raw.get("parentId")
    if not isinstance(parent_id, str) or not ID_RE.fullmatch(parent_id):
        parent_id = None
    color = raw.get("color")
    color = color if isinstance(color, str) and COLOR_RE.fullmatch(color) else None
    order = raw.get("order")
    order = order if isinstance(order, int) and not isinstance(order, bool) else index
    node = {"id": code_id, "name": name.strip(), "parentId": parent_id,
            "color": color, "order": order}
    if raw.get("manualOrder") is True:
        node["manualOrder"] = True
    memo = raw.get("memo")
    if isinstance(memo, str) and memo.strip() and "\x00" not in memo:
        node["memo"] = memo.strip()
    return node


def sanitize_code_tree(code_tree):
    """-> {id: node}: valid nodes, no dangling parents or cycles, and only
    root codes carrying a color (children inherit theirs)."""
    nodes = {}
    for index, raw in enumerate(code_tree if isinstance(code_tree, list) else []):
        node = _clean_node(raw, index)
        if node is not None:
            nodes[node["id"]] = node

    for node in nodes.values():
        parent_id = node["parentId"]
        if parent_id == node["id"] or parent_id not in nodes:
            node["parentId"] = None

    for node in nodes.values():
        seen = set()
        current = node
        while current["parentId"]:
            parent_id = current["parentId"]
            if parent_id in seen:
                node["parentId"] = None
                break
            seen.add(parent_id)
            current = nodes.get(parent_id)
            if current is None:
                node["parentId"] = None
                break

    for node in nodes.values():
        if node["parentId"] is not None:
            node["color"] = None
    return nodes


def disk_tree(nodes):
    """The on-disk list for sanitized nodes: no color key on child codes."""
    out = []
    for node in nodes.values():
        node = dict(node)
        if node.get("color") is None:
            node.pop("color", None)
        out.append(node)
    return out


def _clean_tree(tree):
    nodes = {}
    for index, raw in enumerate(tree if isinstance(tree, list) else []):
        node = _clean_node(raw, index)
        if node is not None:
            nodes[node["id"]] = node
    return nodes


class MemoConflict(Exception):
    """The memo being edited has changed or its code is gone."""


def _without_memo(node):
    return {k: v for k, v in node.items() if k != "memo"} if node is not None else None


def merge_code_trees(server_tree, client_tree, base_tree=None, keep_ids=()):
    """Fold a client's code tree into the shared one, by code id.

    Clients usually send their whole tree. With several people editing, a
    tab opened an hour ago must neither erase codes created since nor undo
    renames, moves and deletions made since. So the client also sends
    `base_tree`, the tree as it last synced it: a code it sends unchanged from
    that base is not its edit, and the server's current version of it stands,
    including its absence (someone deleted it). Only codes the client changed
    or created are taken from the client.

    `keep_ids` are codes the client's own annotations use; those (and their
    ancestors) are never dropped, or the annotations would be orphaned.
    Without a base (older clients), the client's version of each code wins.
    Deleting a code has its own endpoint, so omission never means deletion.
    """
    merged = {}
    for raw in server_tree if isinstance(server_tree, list) else []:
        if isinstance(raw, dict) and isinstance(raw.get("id"), str):
            merged[raw["id"]] = raw
    client = _clean_tree(client_tree)
    base = _clean_tree(base_tree) if isinstance(base_tree, list) else None

    keep = set()
    for code_id in keep_ids:
        seen = set()
        while code_id in client and code_id not in seen:
            keep.add(code_id)
            seen.add(code_id)
            code_id = client[code_id]["parentId"]

    for code_id, node in client.items():
        untouched = base is not None and base.get(code_id) == node
        if untouched and not (code_id in keep and code_id not in merged):
            continue
        # A rename or move from a stale tab (including pre-memo clients)
        # must never replace somebody else's memo, or vice versa.
        old = (base or {}).get(code_id, {})
        current = merged.get(code_id, {})
        memo = node.get("memo")
        if memo == old.get("memo"):
            memo = current.get("memo")
        elif (old and not current) or current.get("memo") not in (memo, old.get("memo")):
            raise MemoConflict
        elif current and _without_memo(node) == _without_memo(old):
            node = current
        merged[code_id] = {**_without_memo(node), **({"memo": memo} if memo else {})}
    return disk_tree(sanitize_code_tree(list(merged.values())))


def clean_annotations(items):
    """-> annotations in their on-disk shape, or None if any is malformed."""
    if not isinstance(items, list):
        return None
    out = []
    for item in items:
        if not isinstance(item, dict):
            return None
        ann_id, code_id = item.get("id"), item.get("codeId")
        start, end, text = item.get("start"), item.get("end"), item.get("text", "")
        if not (isinstance(ann_id, str) and ID_RE.fullmatch(ann_id)
                and isinstance(code_id, str) and ID_RE.fullmatch(code_id)):
            return None
        if (not isinstance(start, int) or isinstance(start, bool)
                or not isinstance(end, int) or isinstance(end, bool)
                or not 0 <= start <= end):
            return None
        if not isinstance(text, str) or len(text) > MAX_TEXT_LENGTH:
            return None
        ann = {"id": ann_id, "codeId": code_id, "text": text, "start": start, "end": end}
        if item.get("stale") is True:
            ann["stale"] = True
        out.append(ann)
    return out


def now_stamp():
    """The time now, as the transcript edit log writes it."""
    return datetime.datetime.now().astimezone().isoformat(timespec="seconds")


def parse_stamp(value):
    """An edit-log or coding timestamp as an aware datetime, or None.

    Stamps carry the offset of whichever machine wrote them, and the data has
    been coded from several time zones, so they are compared as times, never
    as strings."""
    if not isinstance(value, str):
        return None
    try:
        when = datetime.datetime.fromisoformat(value)
    except ValueError:
        return None
    return when if when.tzinfo else when.astimezone()


def stamp_annotations(annotations, previous, author, now):
    """Record who applied each coding, and when.

    Only the server writes these: clients send whole annotation lists, so a
    stamp taken from the request could claim someone else's work or rewrite
    history. A coding keeps the stamp it was first saved with through moves,
    resizes and transcript remaps. Codings saved before stamps existed stay
    unstamped rather than being dated to whenever they are next saved.
    """
    before = {a["id"]: a for a in previous
              if isinstance(a, dict) and isinstance(a.get("id"), str)}
    for ann in annotations:
        old = before.get(ann["id"])
        if old is None:
            ann["ts"] = now
            if author:
                ann["by"] = author
            continue
        for key in ("ts", "by"):
            if isinstance(old.get(key), str) and old[key]:
                ann[key] = old[key]


def coding_progress(annotations, length, code_ids):
    """How far coding has got in one transcript.

    `through` is the share of the transcript above the end of the farthest
    coding. Coders work top to bottom and leave irrelevant talk uncoded, so
    coverage says little (finished interviews here are 13-42% covered) while
    the farthest coding's position tracks progress closely.
    """
    count = reach = 0
    for ann in annotations:
        if not isinstance(ann, dict) or not isinstance(ann.get("codeId"), str):
            continue
        start, end = ann.get("start"), ann.get("end")
        if (ann["codeId"] not in code_ids or not isinstance(start, int)
                or not isinstance(end, int) or not 0 <= start < end <= length):
            continue  # what the coding view would not draw either
        count += 1
        reach = max(reach, end)
    return {"count": count, "through": round(reach / length, 3) if length else 0}


def last_change(annotations, tx):
    """The latest recorded change to a transcript, or None.

    Records are coding stamps and the transcript's correction log. Removing a
    coding leaves no record, and neither did codings saved before stamping,
    so this can be older than the files' last write. File times are no
    substitute: copying the data in resets every one of them.
    """
    best = None
    records = [(a, "coding") for a in annotations]
    edits = tx.get("edits") if isinstance(tx, dict) else None
    records += [(e, "correction") for e in (edits if isinstance(edits, list) else [])]
    for record, kind in records:
        if not isinstance(record, dict):
            continue
        when = parse_stamp(record.get("ts"))
        if when is None or (best is not None and when <= best[0]):
            continue
        by = record.get("by")
        best = (when, {"ts": record["ts"], "by": by if isinstance(by, str) and by else None,
                       "kind": kind})
    return best[1] if best else None


def write_json(path, data, indent=2):
    txfmt.write_text_atomic(path, json.dumps(data, indent=indent, ensure_ascii=False))


def _md_path(project: Project, params):
    """The project's .md for ?name=, or None if there is no such file."""
    name = params.get("name", [""])[0]
    fp = project.md_dir / name
    return fp if name.endswith(".md") and fp.is_file() else None


def _annot_path(md_path):
    return md_path.with_name(md_path.name[:-len(".md")] + ".annot.json")


def list_files(request: Handler, params):
    code_ids = sanitize_code_tree(_load_shared_tree(request.project)).keys()
    files = []
    for f in request.project.documents(".md"):
        tx_path = f.with_suffix(".tx.json")
        tx = None
        available = False
        if tx_path.exists():
            try:
                tx = txfmt.load(tx_path)
                available = audio_available(request.project, tx)
            except (OSError, ValueError, AttributeError):
                pass  # Keep the file list usable if a transcript cannot be read.
        try:
            length = len(f.read_text(encoding="utf-8"))
        except (OSError, ValueError):
            length = 0
        annotations = _read_annotations(_annot_path(f))
        files.append({
            "name": f.relative_to(request.project.md_dir).as_posix(),
            **({"pdf": True} if f.with_suffix(".pdf").is_file() else {}),
            **({"ocrCleaned": True} if f.with_suffix(".ocr.json").is_file() else {}),
            "tx": tx_path.exists(),
            "audioAvailable": available,
            "coding": coding_progress(annotations, length, code_ids),
            "lastChange": last_change(annotations, tx),
        })
    for source in request.project.documents(".pdf"):
        if not source.with_suffix(".md").exists():
            files.append({"name": source.relative_to(request.project.md_dir).as_posix(),
                          "needsImport": True})
    request._json(sorted(files, key=lambda f: f["name"]))


def get_file(request: Handler, params):
    fp = _md_path(request.project, params)
    if fp is None:
        request._status(404)
        return
    request._json({"content": fp.read_text(encoding="utf-8")})


def _read_annotations(af):
    if not af.exists():
        return []
    try:
        data = json.loads(af.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return []
    return data if isinstance(data, list) else []


def coded_spans(md_path, code_id):
    """The current passages with this exact code, excluding stale offsets."""
    for item in _read_annotations(_annot_path(md_path)):
        if isinstance(item, dict) and item.get("codeId") == code_id and not item.get("stale"):
            start, end = item.get("start"), item.get("end")
            if type(start) is int and type(end) is int and 0 <= start < end:
                yield start, end


def get_codes(request: Handler, params):
    name = params.get("name", [""])[0]
    if not name.endswith(".md"):
        request._status(404)
        return
    if not request.project.codes_file.exists():
        with request.project.lock:
            if not request.project.codes_file.exists():
                _migrate_to_shared_codes(request.project)
    fp = request.project.md_dir / name
    af = _annot_path(fp)
    with request.project.lock:  # annotations and their rev must match
        result = {"version": 2, "codeTree": _load_shared_tree(request.project),
                  "annotations": _read_annotations(af), "rev": file_rev(af)}
        if params.get("text") == ["1"]:
            import qda_notes
            try:
                raw = fp.read_bytes()
            except FileNotFoundError:
                request._status(404)
                return
            result.update(content=raw.decode("utf-8").replace("\r\n", "\n").replace("\r", "\n"),
                          textRev=hashlib.sha256(raw).hexdigest()[:32],
                          notes=qda_notes.document_notes(request, fp),
                          owner=request.user["email"] if request.user else None)
            if fp.with_suffix(".pdf").is_file():
                result["pdf"] = True
    request._json(result)


def _annotations(project, code_ids):
    """Yield matching annotations in file order, skipping malformed entries."""
    for path in sorted(project.documents(".annot.json")):
        for ann in _read_annotations(path):
            code_id = ann.get("codeId") if isinstance(ann, dict) else None
            if isinstance(code_id, str) and code_id in code_ids:
                yield path, ann


def _subtree_ids(nodes, code_id):
    children = {}
    for node in nodes.values():
        children.setdefault(node.get("parentId"), []).append(node["id"])
    ids = set()
    pending = [code_id]
    while pending:
        current = pending.pop()
        if current not in ids:
            ids.add(current)
            pending.extend(children.get(current, ()))
    return ids


def get_codes_overview(request: Handler, params):
    counts = {}  # codeId -> count
    nodes = sanitize_code_tree(_load_shared_tree(request.project))
    for _, ann in _annotations(request.project, nodes):
        code_id = ann["codeId"]
        counts[code_id] = counts.get(code_id, 0) + 1

    overview = [{"id": k, "count": v} for k, v in counts.items()]
    request._json({"codes": overview, "codeTree": list(nodes.values())})


def recode_passage(request: Handler, params):
    """Change one application under the project lock without replacing other edits."""
    path = _md_path(request.project, params)
    if not path:
        request._status(404)
        return
    target = request.body.get("target")
    expected = clean_annotations([request.body.get("annotation")])
    if not expected or not isinstance(target, str):
        request._status(400)
        return
    old = expected[0]
    annotations = clean_annotations(_read_annotations(_annot_path(path)))
    if not annotations or old not in annotations or old.get("stale") or target not in codebook_ids(request.project):
        request._json({"error": "The coding or codebook changed. Reopen this list."}, status=409)
        return
    if any(a["codeId"] == target and a["start"] == old["start"] and a["end"] == old["end"]
           for a in annotations):
        request._json({"error": "This passage already has that code."}, status=409)
        return
    annotations[annotations.index(old)]["codeId"] = target
    save_codes(request, params, data={"annotations": annotations})


def save_codes(request: Handler, params, *, data=None):
    """Save one transcript's annotations (and fold in its code tree).

    `rev` is the annotation file's version when the client loaded it. A
    conflicting save is refused (409). Offline saves also check the text
    version, and retries can confirm an earlier write.
    """
    fp = _md_path(request.project, params)
    if fp is None:
        request._status(404)
        return
    if data is None:
        data = request.body
    af = _annot_path(fp)
    current = file_rev(af)
    rev = data.get("rev")
    offline = "textRev" in data
    if offline and (request.user is None or data.get("owner") != request.user["email"]):
        request._status(403)
        return
    if "expectedTextRev" in data and data["expectedTextRev"] != file_rev(fp):
        request._json({"error": "The document text changed.", "rev": current}, status=409)
        return
    if offline and data["textRev"] != file_rev(fp):
        request._json({"error": "The transcript text changed.", "rev": current}, status=409)
        return
    stale = rev is not None and rev != current
    if stale and not offline:
        request._json({"error": "These codes were changed by someone else.",
                       "rev": current}, status=409)
        return
    annotations = clean_annotations(data.get("annotations", []))
    if annotations is None:
        request._json({"error": "Malformed annotations."}, status=400)
        return
    previous = _read_annotations(af)
    shared = _load_shared_tree(request.project)
    # A tab loaded before a merge still holds the merged-away code: its
    # codings go to the code that took them over, and its tree lets go of it.
    redirects = code_redirects(request.project, {n.get("id") for n in shared if isinstance(n, dict)})
    annotations, redirected, _ = redirect_codings(annotations, redirects)
    if redirects:
        # Do not silently discard a memo edited offline while its code merged.
        base = _clean_tree(data.get("codeTreeBase"))
        for key, node in _clean_tree(data.get("codeTree")).items():
            if key in redirects and node.get("memo") != base.get(key, {}).get("memo"):
                request._json({"error": "This code was merged while you edited its codebook memo."}, status=409)
                return
        for key in ("codeTree", "codeTreeBase"):
            if isinstance(data.get(key), list):
                data[key] = _redirect_tree(data[key], redirects)
    merged = shared
    if "codeTree" in data:
        if not isinstance(data["codeTree"], list) or any(map(_invalid_memo, data["codeTree"])):
            request._json({"error": "Malformed code tree."}, status=400)
            return
        if offline:
            base = _clean_tree(data.get("codeTreeBase"))
            server = _clean_tree(shared)
            edited = _clean_tree(data["codeTree"])
            # A rename and a memo edit can sync independently. The merge
            # below checks memo conflicts for all clients.
            if any(_without_memo(node) != _without_memo(base.get(key))
                   and _without_memo(server.get(key)) not in (_without_memo(node), _without_memo(base.get(key)))
                   for key, node in edited.items()):
                request._json({"error": "The same code was changed by someone else.",
                               "rev": current}, status=409)
                return
        try:
            merged = merge_code_trees(shared, data["codeTree"], data.get("codeTreeBase"),
                                      keep_ids={a["codeId"] for a in annotations})
        except MemoConflict:
            request._json({"error": "This codebook memo changed. Reload to see the latest version."}, status=409)
            return
    import qda_notes  # here, not at the top: qda_notes builds on this module
    if stale:
        # A retry whose acknowledgement was lost can confirm the earlier
        # write without touching the project again.
        if annotations == clean_annotations(previous) and merged == shared:
            request._json({"ok": True, "rev": current, "annotations": previous, "codeTree": shared,
                           "notes": qda_notes.document_notes(request, fp)})
        else:
            request._json({"error": "These codes were changed by someone else.",
                           "rev": current}, status=409)
        return
    if merged != shared:
        write_json(request.project.codes_file, merged)
    author = request.user.get("handle") if request.user is not None else None
    stamp_annotations(annotations, previous, author, now_stamp())
    text = json.dumps(annotations, indent=2, ensure_ascii=False)
    txfmt.write_text_atomic(af, text)
    # Notes about a coding that was resized or recoded go with it.
    notes_file = qda_notes.notes_path(fp)
    notes = qda_notes.read_notes(notes_file)
    if qda_notes.follow_codings(notes, previous, annotations):
        qda_notes.write_notes(notes_file, notes)
    result = {"ok": True, "rev": hashlib.sha256(text.encode("utf-8")).hexdigest()[:32]}
    if redirected:
        result["redirected"] = True  # what the tab shows is out of date: reload
    if offline:
        result.update(annotations=annotations, codeTree=merged, notes=qda_notes.served(request, notes))
    request._json(result)


def _migrate_to_shared_codes(project: Project):
    """One-time migration: merge codeTrees from all *.annot.json → codes.json."""
    all_nodes = {}
    for af in sorted(project.documents(".annot.json")):
        try:
            raw = json.loads(af.read_text(encoding="utf-8"))
        except (OSError, ValueError):
            continue
        if not isinstance(raw, dict) or raw.get("version") != 2:
            continue
        for node in raw.get("codeTree", []):
            if isinstance(node, dict):
                node_id = node.get("id")
                if node_id and node_id not in all_nodes:
                    all_nodes[node_id] = node
    write_json(project.codes_file, list(all_nodes.values()))
    print(f"migrated {len(all_nodes)} codes to {project.codes_file.name}", flush=True)


def _passage_contexts(content, spans):
    """Index Markdown once. Stored annotation offsets count UTF-16 code units."""
    extra = [m.start() for m in re.finditer(r"[\U00010000-\U0010ffff]", content)]
    units = [offset + i for i, offset in enumerate(extra)]

    def browser(index):
        return index + bisect_left(extra, index)

    breaks = list(re.finditer(r"\n(?:[ \t]*\n)+", content))
    starts = [0, *(m.end() for m in breaks)]
    ends = [*(m.start() for m in breaks), len(content)]
    headings = iter(re.finditer(r"^ {0,3}(#{1,6})[ \t]+(.+)$", content, re.M))
    heading = next(headings, None)
    section = page = None
    length = browser(len(content))
    for start, end in spans:
        if not 0 <= start < end <= length:
            continue
        left = start - bisect_left(units, start)
        right = end - bisect_left(units, end)
        first = bisect_right(starts, left) - 1
        last = bisect_left(ends, right)
        lo, hi = starts[first], ends[last]
        while heading and heading.start() < lo:
            title = heading[2].strip()
            number = re.fullmatch(r"Page\s+(\d+)", title, re.I) if heading[1] == "##" else None
            if number:
                page = number[1]
            else:
                section = title
            heading = next(headings, None)
        yield (start, end), {
            "length": length, "section": section, "page": page,
            "context": content[lo:hi], "contextStart": start - browser(lo),
            "contextEnd": end - browser(lo),
            "before": content[starts[max(0, first - 1)]:lo],
            "after": content[hi:ends[min(len(ends) - 1, last + 1)]],
        }


def _document_passages(path, annotations, target_ids):
    import qda_notes

    try:
        content = path.read_text(encoding="utf-8")
    except (OSError, ValueError):
        content = ""
    notes = {}
    for note in qda_notes.read_notes(qda_notes.notes_path(path)):
        if note["start"] is not None and not note.get("stale"):
            # The source view fetches the live discussion when opened.
            first = note["entries"][0]
            notes.setdefault((note["start"], note["end"]), []).append({
                "id": note["id"], "resolved": bool(note.get("resolved")),
                "by": first.get("by"), "body": first["body"], "comments": len(note["entries"]),
            })

    grouped = {}
    stale = []
    for ann in annotations:
        if not clean_annotations([ann]):
            continue
        if ann.get("stale"):
            if ann["codeId"] in target_ids:
                stale.append(ann)
            continue
        grouped.setdefault((ann["start"], ann["end"]), []).append(ann)

    # Sweep in source order. Touching ranges are not overlapping, and only
    # identical endpoints can share a passage note.
    spans = sorted(grouped)
    hits = {span: [a for a in grouped[span] if a["codeId"] in target_ids] for span in spans}
    contexts = dict(_passage_contexts(content, (s for s in spans if hits[s])))
    active = []
    for span in spans:
        start, end = span
        active = [other for other in active if other[1] > start]
        if hits[span] and span not in contexts:
            stale.extend(hits[span])
            continue
        for other in active:
            if other in contexts:
                contexts[other].setdefault("overlap", set()).update(a["codeId"] for a in grouped[span])
            if span in contexts:
                contexts[span].setdefault("overlap", set()).update(a["codeId"] for a in grouped[other])
        active.append(span)

    for span, context in contexts.items():
        yield {**context, "start": span[0], "end": span[1], "matches": hits[span],
               "codes": list(dict.fromkeys(a["codeId"] for a in grouped[span])),
               "overlap": sorted(context.get("overlap", ())), "notes": notes.get(span, [])}
    for ann in stale:
        yield {"stale": True, "context": ann.get("text", ""), "matches": [ann],
               "codes": [ann["codeId"]], "notes": [], "overlap": []}


def get_instances(request: Handler, params):
    code_id = params.get("codeId", [""])[0]
    if not code_id:
        request._status(400)
        return
    nodes = sanitize_code_tree(_load_shared_tree(request.project))
    if code_id not in nodes:
        request._json([])
        return

    target_ids = _subtree_ids(nodes, code_id)
    instances = []
    for af in sorted(request.project.documents(".annot.json")):
        annotations = _read_annotations(af)
        if not any(isinstance(a, dict) and isinstance(a.get("codeId"), str)
                   and a["codeId"] in target_ids for a in annotations):
            continue
        path = af.with_name(af.name.removesuffix(".annot.json") + ".md")
        name = path.relative_to(request.project.md_dir).as_posix()
        for passage in _document_passages(path, annotations, target_ids):
            if params.get("passages") == ["1"]:
                instances.append({"file": name, **passage})
                continue
            # Existing clients expect a flat row per coding.
            for ann in passage["matches"]:
                instances.append({"file": name, "codeId": ann["codeId"], "annotId": ann["id"],
                                  "text": ann.get("text", ""), "context": passage["context"],
                                  "contextStart": passage.get("contextStart", 0),
                                  "contextEnd": passage.get("contextEnd", len(passage["context"]))})
    request._json(instances)


def codebook_ids(project: Project):
    """The ids of every code in the project's codebook."""
    return set(sanitize_code_tree(_load_shared_tree(project)))


def _load_shared_tree(project: Project):
    if not project.codes_file.exists():
        return []
    try:
        data = json.loads(project.codes_file.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return []
    if not isinstance(data, list):
        return []
    if project.slug == SANDBOX:
        normalize_starter_colors(data)
    return data


def _note_references(project: Project):
    import qda_notes
    for path in project.documents(".notes.json"):
        for note in qda_notes.read_notes(path):
            for code_id in note["codeIds"]:
                yield path, code_id


def _used_code_ids(project: Project, nodes):
    """Codings, notes and code memos all keep their branch of the tree."""
    used = {ann["codeId"] for _, ann in _annotations(project, nodes)}
    used.update(code_id for _, code_id in _note_references(project) if code_id in nodes)
    used.update(key for key, node in nodes.items() if node.get("memo"))
    for code_id in list(used):
        parent = nodes[code_id]["parentId"]
        while parent and parent not in used:
            used.add(parent)
            parent = nodes[parent]["parentId"]
    return used


def prune_codes(request: Handler, params):
    shared_tree = _load_shared_tree(request.project)
    if not shared_tree:
        request._json({"pruned": 0, "codeTree": []})
        return
    nodes = sanitize_code_tree(shared_tree)
    used_ids = _used_code_ids(request.project, nodes)
    new_tree = [
        n for n in shared_tree if isinstance(n, dict) and n.get("id") in used_ids
    ]
    pruned = len(shared_tree) - len(new_tree)
    write_json(request.project.codes_file, new_tree)
    request._json({"pruned": pruned, "codeTree": new_tree})


def delete_code_node(request: Handler, params):
    code_id = params.get("id", [""])[0]
    if not ID_RE.fullmatch(code_id):
        request._status(400)
        return
    shared_tree = _load_shared_tree(request.project)
    nodes = sanitize_code_tree(shared_tree)
    if code_id not in nodes:
        request._json({"ok": False, "error": "code not found"})
        return

    to_delete = _subtree_ids(nodes, code_id)
    if any(nodes[key].get("memo") for key in to_delete):
        request._json({"ok": False, "error": "Clear the codebook memo before deleting this branch."})
        return
    for path, key in _note_references(request.project):
        if key in to_delete:
            stem = path.relative_to(request.project.md_dir).as_posix().removesuffix(".notes.json")
            request._json({"ok": False, "error": f"Used by a note in {stem}.md"})
            return
    for af, _ in _annotations(request.project, to_delete):
        stem = af.relative_to(request.project.md_dir).as_posix().removesuffix(".annot.json")
        request._json({"ok": False, "error": f"still used in {stem}.md"})
        return
    new_tree = [
        n
        for n in shared_tree
        if isinstance(n, dict) and n.get("id") not in to_delete
    ]
    write_json(request.project.codes_file, new_tree)
    request._json({"ok": True, "codeTree": new_tree})


def _code_merges(project: Project):
    """The project's merge log, oldest first: one entry per merge."""
    try:
        log = json.loads(project.code_merges_file.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return []
    return [entry for entry in log if isinstance(entry, dict)
            and isinstance(entry.get("from"), str) and isinstance(entry.get("into"), str)
            ] if isinstance(log, list) else []


def code_redirects(project: Project, present):
    """-> {merged-away code id: the code in `present` holding its codings now}.

    A code merged into one that was itself merged later follows the chain. An
    id still in the codebook (`present`) is not redirected, nor is one whose
    chain ends at a code since deleted.
    """
    direct = {entry["from"]: entry["into"] for entry in _code_merges(project)}
    redirects = {}
    for code_id, target in direct.items():
        if code_id in present:
            continue
        seen = {code_id}
        while target in direct and target not in seen and target not in present:
            seen.add(target)
            target = direct[target]
        if target in present:
            redirects[code_id] = target
    return redirects


def _coding_key(ann, code_id):
    """What makes two codings the same: code and span. None if malformed."""
    start, end = ann.get("start"), ann.get("end")
    if isinstance(start, int) and isinstance(end, int):
        return code_id, start, end
    return None


def redirect_codings(annotations, redirects):
    """-> (annotations, moved, dropped): each coding of a code in `redirects`
    moved to the code it maps to, keeping its id and stamps. One that would
    repeat a coding already on that span with that code is dropped. Every
    other entry, malformed ones included, passes through unchanged."""
    def code_of(ann):
        code_id = ann.get("codeId") if isinstance(ann, dict) else None
        return code_id if isinstance(code_id, str) else None

    if not any(code_of(ann) in redirects for ann in annotations):
        return annotations, 0, 0
    taken = {_coding_key(ann, code_of(ann)) for ann in annotations
             if code_of(ann) is not None and code_of(ann) not in redirects}
    out, moved, dropped = [], 0, 0
    for ann in annotations:
        target = redirects.get(code_of(ann))
        if target is None:
            out.append(ann)
            continue
        key = _coding_key(ann, target)
        if key is not None and key in taken:
            dropped += 1
            continue
        taken.add(key)
        out.append({**ann, "codeId": target})
        moved += 1
    return out, moved, dropped


def _redirect_tree(tree, redirects):
    """A client's code tree without merged-away codes, their children under
    the codes they were merged into."""
    out = []
    for raw in tree:
        if isinstance(raw, dict):
            code_id, parent_id = raw.get("id"), raw.get("parentId")
            if isinstance(code_id, str) and code_id in redirects:
                continue
            if isinstance(parent_id, str) and parent_id in redirects:
                raw = {**raw, "parentId": redirects[parent_id]}
        out.append(raw)
    return out


def _backup(project: Project, paths, label):
    """Copy the existing `paths` to md/.backups/<time>-<label>/, each at its
    place under md/. -> that directory. Hidden, so never listed as a document."""
    root = project.md_dir / ".backups"
    name = f"{datetime.datetime.now().strftime('%Y%m%d-%H%M%S')}-{label}"
    dest, n = root / name, 2
    while dest.exists():
        dest, n = root / f"{name}-{n}", n + 1
    for path in paths:
        if path.is_file():
            copy = dest / path.relative_to(project.md_dir)
            copy.parent.mkdir(parents=True, exist_ok=True)
            shutil.copy2(path, copy)
    return dest


def merge_code(request: Handler, params):
    """Merge code `from` into code `into`, across every transcript.

    Codings of `from` become codings of `into`, keeping their ids, authors and
    dates; one that would repeat a coding of `into` on the same span is
    dropped. Codes nested in `from` move under `into`, and `from` leaves the
    codebook. Everything touched is first copied to md/.backups/, and the
    merge is logged in code-merges.json, which also sends a stale tab's
    codings of `from` to `into` when it saves. Transcripts are written before
    the codebook, so a merge cut short still lists `from`, and repeating it
    finishes the job.
    """
    source = params.get("from", [""])[0]
    target = params.get("into", [""])[0]
    if not (ID_RE.fullmatch(source) and ID_RE.fullmatch(target)):
        request._status(400)
        return
    project = request.project
    nodes = sanitize_code_tree(_load_shared_tree(project))
    if source not in nodes or target not in nodes:
        request._json({"ok": False, "error": "code not found"})
        return
    if target in _subtree_ids(nodes, source):
        request._json({"ok": False, "error": "a code cannot be merged into itself or a code inside it"})
        return

    source_memo = nodes[source].get("memo")
    if source_memo:
        dest_memo = nodes[target].get("memo")
        if not dest_memo:
            nodes[target]["memo"] = source_memo
        elif dest_memo != source_memo:
            combined = f"{dest_memo}\n\n{nodes[source]['name']}\n{source_memo}"
            if len(combined) > MAX_MEMO_LENGTH:
                request._json({"ok": False, "error": "Shorten the combined codebook memos to 20,000 characters first"})
                return
            nodes[target]["memo"] = combined

    import qda_notes  # here, not at the top: qda_notes builds on this module
    rewrites = []
    for af in sorted(project.documents(".annot.json")):
        annotations, moved, dropped = redirect_codings(_read_annotations(af), {source: target})
        if moved or dropped:
            rewrites.append((af, annotations, moved, dropped))
    # Notes about `from` become notes about `into`. A note is never dropped,
    # even where its coding was: the passage it describes is still there.
    note_rewrites = []
    for path in sorted(project.documents(".notes.json")):
        notes = qda_notes.read_notes(path)
        if qda_notes.redirect_notes(notes, {source: target}):
            note_rewrites.append((path, notes))
    backup = _backup(project, [project.codes_file, project.code_merges_file,
                               *(af for af, *_ in rewrites), *(p for p, _ in note_rewrites)],
                     f"merge-{source}-into-{target}")
    for af, annotations, _, _ in rewrites:
        txfmt.write_text_atomic(af, json.dumps(annotations, indent=2, ensure_ascii=False))
    for path, notes in note_rewrites:
        qda_notes.write_notes(path, notes)

    children = sorted((n for n in nodes.values() if n["parentId"] == source), key=lambda n: n["order"])
    first = max((n["order"] for n in nodes.values() if n["parentId"] == target), default=-1) + 1
    for offset, child in enumerate(children):
        child.update(parentId=target, order=first + offset, color=None)
    removed = nodes.pop(source)
    files = [af.relative_to(project.md_dir).as_posix().removesuffix(".annot.json") + ".md"
             for af, *_ in rewrites]
    moved = sum(r[2] for r in rewrites)
    dropped = sum(r[3] for r in rewrites)
    entry = {"from": source, "into": target, "name": removed["name"], "intoName": nodes[target]["name"],
             "at": now_stamp(), "codings": moved, "duplicates": dropped, "files": files,
             "subcodes": len(children)}
    if request.user is not None and request.user.get("handle"):
        entry["by"] = request.user["handle"]
    write_json(project.code_merges_file, _code_merges(project) + [entry])
    tree = disk_tree(sanitize_code_tree(list(nodes.values())))
    write_json(project.codes_file, tree)
    request._json({"ok": True, "codeTree": tree, "moved": moved, "duplicates": dropped,
                   "files": files, "subcodes": len(children),
                   "backup": backup.relative_to(project.md_dir).as_posix()})


def add_code_node(request: Handler, params):
    shared_tree = _load_shared_tree(request.project)
    node = _clean_node(request.body, len(shared_tree))
    if node is None or _invalid_memo(request.body):
        request._status(400)
        return
    if any(isinstance(n, dict) and n.get("id") == node["id"] for n in shared_tree):
        request._json({"ok": False, "error": "a code with this id exists"}, status=409)
        return
    if node["parentId"] is not None:
        node["color"] = None
    shared_tree.append(disk_tree({node["id"]: node})[0])
    write_json(request.project.codes_file, shared_tree)
    request._json({"ok": True, "codeTree": shared_tree})


def save_shared_tree(request: Handler, params):
    """Persist the shared code tree from the no-file overview view.

    Mirrors the file view, which already saves the whole codeTree; the
    client has computed the reparent/reorder. Merged by id and sanitized
    before writing, so neither a stale tab nor a bad payload can erase or
    corrupt codes.json.
    """
    tree = request.body.get("codeTree")
    if not isinstance(tree, list) or any(map(_invalid_memo, tree)):
        request._status(400)
        return
    try:
        merged = merge_code_trees(_load_shared_tree(request.project), tree, request.body.get("codeTreeBase"))
    except MemoConflict:
        request._json({"error": "This codebook memo changed. Reload to see the latest version."}, status=409)
        return
    write_json(request.project.codes_file, merged)
    request._json({"ok": True, "codeTree": merged})
