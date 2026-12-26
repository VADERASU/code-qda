"""Downloads for analysis elsewhere: coded passages, the codebook, an archive.

Nothing here changes a project. Each export is read under the project lock, so
its codings, codebook and text belong together. Positions are given as Unicode
codepoints, which is how Python and R count characters; on disk they are the
browser's UTF-16 units.
"""
from __future__ import annotations

import csv
import datetime
import hashlib
import io
import re
import shutil
import tempfile
import time
import zipfile
from pathlib import Path
from typing import TYPE_CHECKING
from urllib.parse import quote, unquote

import qda_coding
import qda_notes
import qda_pdf
import txfmt
from qda_media import DISK_RESERVE, FIGURE_TYPES
from qda_projects import DOCUMENT_SUFFIXES, safe_name
from qda_transcribe import AUDIO_SUFFIXES

if TYPE_CHECKING:
    from app import Handler
    from qda_projects import Project

# The order the sidebar lists top-level codes in (PALETTE in static/state.js).
PALETTE = ("#a6cee3", "#1f78b4", "#b2df8a", "#33a02c", "#fb9a99", "#e31a1c",
           "#fdbf6f", "#ff7f00", "#cab2d6", "#6a3d9a", "#ffff99", "#b15928")

COLOR_NAMES = dict(zip(PALETTE, (
    "light blue", "dark blue", "light green", "dark green", "light red", "dark red",
    "light orange", "dark orange", "light purple", "dark purple", "yellow", "brown"), strict=True))

PASSAGE_COLUMNS = ("document", "page", "section", "speaker", "audio_start", "audio_end",
                   "code", "code_path", "quote", "context", "other_codes",
                   "coded_by", "coded_at", "notes", "status", "start", "end",
                   "code_id", "coding_id")
PEOPLE_COLUMNS = ("coded_by", "notes")
CODEBOOK_COLUMNS = ("code_path", "code", "level", "color", "memo", "codings",
                    "codings_with_subcodes", "documents_with_subcodes", "code_id")

MISSING_COLUMNS = ("document", "page", "figure", "reason")
FIGURE_SECONDS = 240            # to crop figures for one archive; the browser is waiting
_IMAGE_OR_PAGE = re.compile(
    r"^ {0,3}##[ \t]+Page[ \t]+(?P<page>\d+)[ \t#]*$"
    r"|!\[[^\]]*\]\s*\(\s*<?(?P<src>[^()<>\n]+?)>?(?:\s+[\"'][^\"'\n]*[\"'])?\s*\)", re.M | re.I)

README = """{name}
Exported from code-qda on {date}

coded-passages.csv  One row per coding, with its quote, speaker and notes
codebook.csv        Every code, its memo and how often it is used
codebook.md         The same codebook, for reading
documents/          The project's own files, exactly as code-qda stores them
{audio}SHA256SUMS          Checksums; check them with: sha256sum -c SHA256SUMS

In documents/, each document has a .md file (its text). Beside it there may be
  .annot.json   codings: code, start, end (in UTF-16 units) and quote
  .notes.json   passage and document notes
  .tx.json      transcript with speakers, word timings and edit history
  .pdf          the original PDF
Figures cropped from a PDF are saved as images where the .md refers to them.
{missing}codes.json is the codebook and code-merges.json the log of merged codes.

To open the project in code-qda again, use documents/ as its data directory
and put any recordings in its audio directory.

These files contain participants' words and the names of speakers and coders.
"""


# --- tables ---------------------------------------------------------------


def _cell(value):
    """A CSV cell that no spreadsheet will run as a formula.

    Excel evaluates text starting with these characters, and a quote or a
    collaborator's note can start with one. A leading apostrophe stops it."""
    if isinstance(value, str) and value.startswith(("=", "+", "-", "@", "\t", "\r")):
        return "'" + value
    return "" if value is None else value


def _csv(columns, rows):
    out = io.StringIO(newline="")
    writer = csv.writer(out)
    writer.writerow(columns)
    for row in rows:
        writer.writerow([_cell(row.get(column)) for column in columns])
    return out.getvalue().encode("utf-8-sig")  # Excel needs the BOM to read UTF-8


def _path(nodes, code_id):
    parts = []
    while code_id:
        parts.append(nodes[code_id]["name"])
        code_id = nodes[code_id]["parentId"]
    return " / ".join(reversed(parts))


def _transcript_rows(path, content):
    """[(start, end, speaker, t0, t1)] in codepoints, if `path` is a transcript.

    Empty when the text is not what the transcript renders to: the offsets
    would then point at the wrong speaker."""
    try:
        tx = txfmt.load(path.with_suffix(".tx.json"))
        rendered, spans = txfmt.render_md(tx)
    except (OSError, ValueError, AttributeError, KeyError, TypeError):
        return []
    if rendered != content:
        return []
    return [(*spans[seg["id"]], txfmt.speaker_name(tx, seg.get("speaker", "UNKNOWN")),
             seg["start"], seg["end"]) for seg in tx["segments"] if seg["id"] in spans]


def _thread(note):
    return "\n".join(f"{entry.get('by') or 'Unknown'} ({entry['ts'][:10]}): {entry['body']}"
                     for entry in note["entries"])


def passage_rows(project: Project, nodes, target_ids=None, document=None):
    """One row per coding, in document and source order.

    With no `target_ids`, codings whose code has left the codebook are
    included too, marked as such, so nothing is dropped unannounced."""
    for af in sorted(project.documents(".annot.json")):
        path = af.with_name(af.name.removesuffix(".annot.json") + ".md")
        name = path.relative_to(project.md_dir).as_posix()
        if document is not None and name != document:
            continue
        annotations = [a for a in qda_coding._read_annotations(af)
                       if qda_coding.clean_annotations([a])]
        wanted = {a["codeId"] for a in annotations} if target_ids is None else target_ids
        try:
            content = path.read_text(encoding="utf-8")
        except (OSError, ValueError):
            content = ""
        codepoint = qda_coding.codepoint_index(content)
        turns = _transcript_rows(path, content)
        notes = {}
        for note in qda_notes.read_notes(qda_notes.notes_path(path)):
            if note["start"] is not None and not note.get("stale"):
                notes.setdefault((note["start"], note["end"]), []).append(_thread(note))

        for passage in qda_coding._document_passages(path, annotations, wanted):
            row = {"document": name, "status": "current"}
            if passage.get("stale"):
                row["status"] = "text changed since coding"
            else:
                start, end = codepoint(passage["start"]), codepoint(passage["end"])
                heard = [t for t in turns if t[0] < end and t[1] > start]
                row.update(
                    page=passage["page"], section=passage["section"], start=start, end=end,
                    quote=content[start:end], context=passage["context"],
                    speaker="; ".join(dict.fromkeys(t[2] for t in heard)),
                    audio_start=txfmt.hms(heard[0][3]) if heard else "",
                    audio_end=txfmt.hms(heard[-1][4]) if heard else "",
                    notes="\n\n".join(notes.get((passage["start"], passage["end"]), ())))
            for ann in passage["matches"]:
                code_id = ann["codeId"]
                known = code_id in nodes
                yield {**row, "quote": row.get("quote", ann["text"]),
                       "code": nodes[code_id]["name"] if known else "",
                       "code_path": _path(nodes, code_id) if known else "",
                       "status": row["status"] if known else "code not in codebook",
                       "other_codes": "; ".join(_path(nodes, other) for other in passage["codes"]
                                                if other != code_id and other in nodes),
                       "coded_by": ann.get("by"), "coded_at": ann.get("ts"),
                       "code_id": code_id, "coding_id": ann["id"]}


def passages_csv(project, nodes, people=True, **filters):
    columns = [c for c in PASSAGE_COLUMNS if people or c not in PEOPLE_COLUMNS]
    return _csv(columns, passage_rows(project, nodes, **filters))


# --- codebook -------------------------------------------------------------


def root_color(node):
    """The color the app shows: the saved one, else hashColor in static/state.js."""
    if node["color"]:
        return node["color"]
    value = 5381
    for unit in memoryview(node["name"].encode("utf-16-le")).cast("H"):
        value = (value * 33 & 0xffffffff) ^ unit
    return PALETTE[min(value, 2 ** 32 - value) % len(PALETTE)]


def codebook_rows(project: Project, nodes):
    """Every code, parents before children, in the sidebar's order."""
    direct, documents = {}, {}
    for path, ann in qda_coding._annotations(project, nodes):
        direct[ann["codeId"]] = direct.get(ann["codeId"], 0) + 1
        documents.setdefault(ann["codeId"], set()).add(path)
    children = {}
    for node in nodes.values():
        children.setdefault(node["parentId"], []).append(node)

    def color_rank(node):
        # Siblings below the top level all share their root's color.
        color = root_color(node) if node["parentId"] is None else ""
        return PALETTE.index(color) if color in PALETTE else len(PALETTE), color

    for siblings in children.values():
        if any(node.get("manualOrder") for node in siblings):
            siblings.sort(key=lambda n: (n["order"], color_rank(n), n["name"].casefold()))
        else:
            siblings.sort(key=lambda n: (color_rank(n), n["order"], n["name"].casefold()))

    pending = [(node, 1, root_color(node)) for node in reversed(children.get(None, []))]
    while pending:
        node, level, color = pending.pop()
        branch = qda_coding._subtree_ids(nodes, node["id"])
        yield {"code_path": _path(nodes, node["id"]), "code": node["name"], "level": level,
               "color": color, "memo": node.get("memo"), "codings": direct.get(node["id"], 0),
               "codings_with_subcodes": sum(direct.get(i, 0) for i in branch),
               "documents_with_subcodes": len(set().union(*(documents.get(i, ()) for i in branch))),
               "code_id": node["id"]}
        pending += [(child, level + 1, color) for child in reversed(children.get(node["id"], []))]


def codebook_csv(project, nodes):
    return _csv(CODEBOOK_COLUMNS, codebook_rows(project, nodes))


def _plain(text):
    """Text that Markdown shows as typed."""
    return re.sub(r"([\\`*_\[\]<>#&])", r"\\\1", text)


def codebook_md(project, nodes):
    def count(n, noun):
        return f"{n} {noun}{'' if n == 1 else 's'}"

    lines = [f"# {_plain(project.name)} codebook", "",
             f"{count(len(nodes), 'code')}. Counts are codings, including those of subcodes. "
             "Subcodes share their top-level code's color.", ""]
    for row in codebook_rows(project, nodes):
        indent = "  " * (row["level"] - 1)
        color = row["color"]
        # Viewers that drop inline styles still show the color's name and value.
        label = ""
        if row["level"] == 1:
            label = " · " + " ".join(filter(None, (COLOR_NAMES.get(color.lower()), f"`{color}`")))
        lines.append(f'{indent}- <span style="color:{color}">■</span> **{_plain(row["code"])}** '
                     f"({row['codings_with_subcodes']}){label}")
        if row["memo"]:
            lines.append("")
            lines += [f"{indent}  {line}".rstrip() for line in row["memo"].splitlines()]
            lines.append("")
    return ("\n".join(lines).rstrip() + "\n").encode()


# --- archive --------------------------------------------------------------


class _Archive:
    def __init__(self, fh, folder):
        self.zip = zipfile.ZipFile(fh, "w", zipfile.ZIP_DEFLATED)
        self.folder = folder
        self.sums = []

    def data(self, name, data):
        self.zip.writestr(f"{self.folder}/{name}", data)
        self.sums.append((hashlib.sha256(data).hexdigest(), name))

    def file(self, name, path):
        info = zipfile.ZipInfo.from_file(path, f"{self.folder}/{name}", strict_timestamps=False)
        packed = path.suffix.lower() in (*AUDIO_SUFFIXES, *FIGURE_TYPES)
        info.compress_type = zipfile.ZIP_STORED if packed else zipfile.ZIP_DEFLATED
        digest = hashlib.sha256()
        with path.open("rb") as source, self.zip.open(info, "w", force_zip64=True) as out:
            while chunk := source.read(1024 * 1024):
                digest.update(chunk)
                out.write(chunk)
        self.sums.append((digest.hexdigest(), name))

    def close(self):
        self.zip.writestr(f"{self.folder}/SHA256SUMS",
                          "".join(f"{digest}  {name}\n" for digest, name in self.sums))
        self.zip.close()


def _project_files(project: Project):
    """The files code-qda itself uses, never hidden ones, backups or links."""
    for path in sorted(project.documents("")):
        if not path.is_symlink() and (
                path in (project.codes_file, project.code_merges_file)
                or path.name.endswith(DOCUMENT_SUFFIXES) or path.suffix.lower() in FIGURE_TYPES):
            yield path


def _recordings(project: Project):
    if not project.audio_dir.is_dir():
        return []
    return sorted(p for p in project.audio_dir.iterdir()
                  if safe_name(p.name) == p.name and p.suffix.lower() in AUDIO_SUFFIXES
                  and p.is_file() and not p.is_symlink())


def _figure_references(project: Project, path):
    """-> [(path in the project, page, reference)]: a document's local images."""
    try:
        content = path.read_text(encoding="utf-8")
    except (OSError, ValueError):
        return []
    folder = path.relative_to(project.md_dir).as_posix().removesuffix(path.name)
    found, page = [], "1"
    for match in _IMAGE_OR_PAGE.finditer(content):
        if match["page"]:
            page = str(int(match["page"]))
            continue
        src = unquote(match["src"].strip()).removeprefix("./")
        # The same boundary as the reader: inside the document's own folder.
        if (Path(src).suffix.lower() in FIGURE_TYPES and not re.search(r"[:\\?#]", src)
                and project.document_path(folder + src) is not None):
            found.append((folder + src, page, src))
    return found


def _add_figures(archive, project: Project, references):
    """Save the reader's crops where the Markdown looks for them.

    -> rows for the figures that could not be. olmOCR's names need not say
    which page they are from, so one path can stand for two pictures. Neither
    is saved then: a missing figure is better than the wrong one."""
    deadline = time.monotonic() + FIGURE_SECONDS
    wanted = {}
    for path, target, page, src in references:
        if not (project.md_dir / target).is_file():  # else already archived
            wanted.setdefault(target, {}).setdefault((path, page), src)
    missing = []
    for target, sources in wanted.items():
        crops, reason = set(), ""
        for (path, page), src in sources.items():
            pdf = path.with_suffix(".pdf")
            if not pdf.is_file():
                reason = "no such image, and no PDF to crop it from"
            elif time.monotonic() > deadline:
                reason = "ran out of time; download the archive again"
            else:
                try:
                    data = qda_pdf.figure(pdf, Path(src).name, page)
                except (qda_pdf.PDFError, OSError):
                    data = None
                if data:
                    crops.add(data)
                else:
                    reason = "could not be cropped from the PDF"
            if reason:
                break
        if len(crops) > 1:
            reason = "the same filename stands for different figures"
        if not reason:
            archive.data("documents/" + target, crops.pop())
            continue
        missing += [{"document": path.relative_to(project.md_dir).as_posix(), "page": page,
                     "figure": src, "reason": reason} for (path, page), src in sources.items()]
    return missing


def write_archive(project: Project, fh, folder, audio=False):
    archive = _Archive(fh, folder)
    recordings = _recordings(project) if audio else []

    def add(path):
        archive.file("documents/" + path.relative_to(project.md_dir).as_posix(), path)

    large, references = [], []
    with project.lock:
        for path in _project_files(project):
            # PDFs and figures never change once added, so coding need not
            # wait while they are copied.
            if path.suffix.lower() in (".pdf", *FIGURE_TYPES):
                large.append(path)
            else:
                add(path)
                if path.suffix == ".md":
                    references += [(path, *found) for found in _figure_references(project, path)]
        nodes = _nodes(project)
        tables = {"coded-passages.csv": passages_csv(project, nodes),
                  "codebook.csv": codebook_csv(project, nodes),
                  "codebook.md": codebook_md(project, nodes)}
    for path in large:
        add(path)
    missing = _add_figures(archive, project, references)
    if missing:
        tables["missing-figures.csv"] = _csv(MISSING_COLUMNS, missing)
    for path in recordings:
        archive.file("audio/" + path.name, path)
    for name, data in tables.items():
        archive.data(name, data)
    archive.data("README.txt", README.format(
        missing="missing-figures.csv lists those that could not be.\n" if missing else "",
        name=project.name, date=datetime.date.today().isoformat(),
        audio="audio/              The recordings\n" if recordings else "").encode())
    archive.close()


# --- routes ---------------------------------------------------------------


def _nodes(project):
    return qda_coding.sanitize_code_tree(qda_coding._load_shared_tree(project))


def _flag(params, name, default):
    return params.get(name, [default])[0] == "1"


def _send(request: Handler, fh, size, name, content_type):
    request._audit_write(request.path.partition("?")[0], {"name": [name]}, event="export")
    request.send_response(200)
    request.send_header("Content-Type", content_type)
    request.send_header("Content-Disposition", "attachment; filename*=UTF-8''" + quote(name, safe=""))
    request.send_header("Cache-Control", "no-store")
    request.send_header("Content-Length", str(size))
    request.end_headers()
    shutil.copyfileobj(fh, request.wfile, 1024 * 1024)


def _stem(project, *parts):
    words = [re.sub(r"[^\w-]+", "-", part).strip("-")[:60] for part in parts]
    return "-".join([project.slug, *filter(None, words), datetime.date.today().isoformat()])


def export_passages(request: Handler, params):
    """?codeId= limits to a branch (direct=1: that code alone), ?name= to a document."""
    project = request.project
    code_id = params.get("codeId", [""])[0]
    document = params.get("name", [None])[0]
    if document is not None and qda_coding._md_path(project, params) is None:
        request._status(404)
        return
    with project.lock:
        nodes = _nodes(project)
        if code_id and code_id not in nodes:
            request._status(404)
            return
        targets = None
        if code_id:
            targets = {code_id} if _flag(params, "direct", "0") else qda_coding._subtree_ids(nodes, code_id)
        data = passages_csv(project, nodes, people=_flag(params, "people", "1"),
                            target_ids=targets, document=document)
    name = _stem(project, "coded-passages", nodes[code_id]["name"] if code_id else "",
                 Path(document).stem if document else "") + ".csv"
    _send(request, io.BytesIO(data), len(data), name, "text/csv; charset=utf-8")


def export_codebook(request: Handler, params):
    kind = params.get("format", ["csv"])[0]
    if kind not in ("csv", "md"):
        request._status(400)
        return
    with request.project.lock:
        build = codebook_csv if kind == "csv" else codebook_md
        data = build(request.project, _nodes(request.project))
    _send(request, io.BytesIO(data), len(data), _stem(request.project, "codebook") + "." + kind,
          "text/csv; charset=utf-8" if kind == "csv" else "text/markdown; charset=utf-8")


def export_archive(request: Handler, params):
    project = request.project
    audio = _flag(params, "audio", "0")
    # Built on disk first: the browser then gets a size, so it can show
    # progress and tell a finished download from a cut-off one.
    size = sum(p.stat().st_size for p in [*_project_files(project),
                                         *(_recordings(project) if audio else [])])
    if shutil.disk_usage(tempfile.gettempdir()).free < size + DISK_RESERVE:
        request._json({"error": "The server is too low on disk space to build the archive."}, status=507)
        return
    folder = _stem(project, "archive")
    with tempfile.TemporaryFile() as fh:
        write_archive(project, fh, folder, audio)
        size = fh.tell()
        fh.seek(0)
        _send(request, fh, size, folder + ".zip", "application/zip")
