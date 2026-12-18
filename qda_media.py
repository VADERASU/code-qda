"""Audio playback, transcript and audio uploads, and transcription requests."""
from __future__ import annotations

import errno
import json
import math
import os
import re
import shutil
import socket
import tempfile
from urllib.parse import quote
from pathlib import Path
from typing import TYPE_CHECKING

import qda_pdf
import txfmt
from qda_projects import DOCUMENT_SUFFIXES, ID_RE, MAX_TEXT_LENGTH, safe_name

if TYPE_CHECKING:
    from app import Handler


AUDIO_CONTENT_TYPES = {
    ".opus": "audio/ogg",
    ".ogg": "audio/ogg",
    ".m4a": "audio/mp4",
    ".mp3": "audio/mpeg",
    ".wav": "audio/wav",
}
FIGURE_TYPES = {".png": "image/png", ".jpg": "image/jpeg", ".jpeg": "image/jpeg",
                ".webp": "image/webp", ".gif": "image/gif"}
MAX_TRANSCRIPT_UPLOAD = 32 * 1024 * 1024
DISK_RESERVE = 2 * 1024 ** 3    # uploads never leave less than this free
MAX_SEGMENTS = 100_000

_playback_cache = {}    # .tx.json path -> (signature, the audio file it names)


def audio_available(project, tx):
    audio = tx.get("audio")
    name = safe_name(audio) if isinstance(audio, str) else None
    return bool(name and (project.audio_dir / name).is_file())


def playback_name(tx_path):
    """The audio file a .tx.json names, read once per version of the file."""
    try:
        st = os.stat(tx_path)
    except OSError:
        return None
    sig = (st.st_ino, st.st_mtime_ns, st.st_size)
    cached = _playback_cache.get(str(tx_path))
    if cached and cached[0] == sig:
        return cached[1]
    try:
        audio = txfmt.load(tx_path).get("audio")
    except (OSError, ValueError, AttributeError):
        audio = None
    name = safe_name(audio) if isinstance(audio, str) else None
    _playback_cache[str(tx_path)] = (sig, name)
    return name


UPLOAD_TYPES = ("Upload a PDF, a transcript (.txt, .md or .tx.json) or audio "
                f"({', '.join(sorted(AUDIO_CONTENT_TYPES))}).")


def upload_kind(name):
    """-> ("tx" | "text" | "pdf", stem) for a transcript, ("audio", None), or (None, None)."""
    lower = name.lower()
    if lower.endswith(".pdf"):
        return "pdf", name[:-4]
    if lower.endswith(".tx.json"):
        return "tx", name[:-len(".tx.json")]
    for ext in (".md", ".txt"):
        if lower.endswith(ext):
            return "text", name[:-len(ext)]
    if Path(lower).suffix in AUDIO_CONTENT_TYPES:
        return "audio", None
    return None, None


def looks_like_audio(suffix, head):
    """Does the file start the way this kind of audio file does?"""
    if suffix in (".opus", ".ogg"):
        return head[:4] == b"OggS"
    if suffix == ".m4a":
        return head[4:8] == b"ftyp"
    if suffix == ".mp3":
        return head[:3] == b"ID3" or (len(head) > 1 and head[0] == 0xFF and head[1] & 0xE0 == 0xE0)
    if suffix == ".wav":
        return head[:4] == b"RIFF" and head[8:12] == b"WAVE"
    return False


def _number(value):
    return (isinstance(value, (int, float)) and not isinstance(value, bool)
            and math.isfinite(value) and value >= 0)


def tx_problem(tx):
    """Why an uploaded .tx.json can't be used, or None if it can."""
    if not isinstance(tx, dict) or tx.get("version") != 1:
        return "That isn't a version 1 .tx.json transcript."
    segments = tx.get("segments")
    if not isinstance(segments, list) or not segments or len(segments) > MAX_SEGMENTS:
        return "The transcript has no segments."
    speakers = tx.get("speakers", {})
    if not isinstance(speakers, dict) or not all(
            isinstance(k, str) and isinstance(v, str) for k, v in speakers.items()):
        return "\"speakers\" must map speaker ids to names."
    for key in ("title", "audio"):
        if tx.get(key) is not None and not isinstance(tx[key], str):
            return f"\"{key}\" must be text."
    if not isinstance(tx.get("edits", []), list):
        return "\"edits\" must be a list."
    seen = set()
    for n, seg in enumerate(segments, 1):
        if not isinstance(seg, dict):
            return f"Segment {n} isn't an object."
        seg_id = seg.get("id")
        if not isinstance(seg_id, str) or not ID_RE.fullmatch(seg_id) or seg_id in seen:
            return f"Segment {n} needs a unique id (letters, digits, - or _)."
        seen.add(seg_id)
        if not (_number(seg.get("start")) and _number(seg.get("end"))):
            return f"Segment {seg_id} needs start and end times in seconds."
        if not isinstance(seg.get("text", ""), str) or not isinstance(seg.get("speaker", ""), str):
            return f"Segment {seg_id}'s text and speaker must be text."
        words = seg.get("words", [])
        if not isinstance(words, list) or not all(isinstance(w, dict) for w in words):
            return f"Segment {seg_id}'s words must be a list of objects."
    return None


def get_audio(request: Handler, params):
    """Serve interview audio with Range support.

    Without 206 responses a browser cannot seek: <audio> either refuses to
    scrub or re-downloads the whole file, and this UI is nothing but
    scrubbing. http.server does not implement Range, so it is done here.
    """
    # Basename only, so no request can escape the audio directory.
    # Deliberately not resolve()d: audio is normally a symlink into
    # approved storage, and resolving would point outside the directory
    # and reject every real setup.
    name = safe_name(params.get("name", [""])[0])
    if not name:
        request._status(404)
        return
    fp = request.project.audio_dir / name
    content_type = AUDIO_CONTENT_TYPES.get(fp.suffix.lower())
    if content_type is None or not fp.is_file():
        request._status(404)
        return

    size = fp.stat().st_size
    start, end = 0, size - 1
    header = request.headers.get("Range", "")
    partial = False
    match = re.fullmatch(r"bytes=(\d*)-(\d*)", header.strip()) if header else None
    if match:
        first, last = match.group(1), match.group(2)
        if first:
            start = int(first)
            end = int(last) if last else size - 1
        elif last:  # suffix range: the last N bytes
            start = max(0, size - int(last))
        if start >= size or end < start:
            request.send_response(416)
            request.send_header("Content-Range", f"bytes */{size}")
            request.send_header("Content-Length", "0")
            request.end_headers()
            return
        end = min(end, size - 1)
        partial = True

    length = end - start + 1
    request.send_response(206 if partial else 200)
    request.send_header("Content-Type", content_type)
    request.send_header("Accept-Ranges", "bytes")
    request.send_header("Content-Length", str(length))
    # IRB audio: never leave a copy in a browser's disk cache.
    request.send_header("Cache-Control", "no-store")
    if partial:
        request.send_header("Content-Range", f"bytes {start}-{end}/{size}")
    request.end_headers()
    if request.command == "HEAD":
        return
    with open(fp, "rb") as fh:
        fh.seek(start)
        remaining = length
        while remaining > 0:
            block = fh.read(min(64 * 1024, remaining))
            if not block:
                break
            try:
                request.wfile.write(block)
            except (BrokenPipeError, ConnectionResetError, TimeoutError, socket.timeout):
                # The browser seeked away mid-chunk, or paused and stopped
                # reading; it reconnects with a new Range when it resumes.
                request.close_connection = True
                return
            remaining -= len(block)

# --- uploads --------------------------------------------------------
#
# One file per request, its bytes as the body and its name in ?file=.
# Nothing is ever replaced: an upload that would overwrite a transcript
# (and so orphan its codings) or an audio file is refused with 409.


def _upload_error(request: Handler, status, message):
    request._json({"error": message}, status=status)


def upload(request: Handler, params):
    name = params.get("file", [""])[0]
    if safe_name(name) is None or len(Path(name).name) > 200:
        _upload_error(request, 400, "Choose a file with a name.")
        return
    kind, stem = upload_kind(name)
    if kind is None:
        _upload_error(request, 415, UPLOAD_TYPES)
        return
    if not request._body_length:
        _upload_error(request, 400, f"{name} is empty.")
        return
    if kind == "audio":
        if name != safe_name(name):
            _upload_error(request, 400, "Upload audio at the project root.")
            return
        _upload_audio(request, name)
    else:
        _upload_transcript(request, name, kind, stem)


def _upload_transcript(request: Handler, name, kind, stem):
    if request._body_length > MAX_TRANSCRIPT_UPLOAD:
        _upload_error(request, 413, "Transcripts can be at most 32 MB.")
        return
    title = stem.rsplit("/", 1)[-1]
    if not title.strip() or title != title.strip():
        _upload_error(request, 400, "Give the file a name that doesn't start or end with a space.")
        return
    target = request.project.document_path(stem + ".md")
    if target is None:
        _upload_error(request, 400, "Invalid document path.")
        return
    raw = request._read_body_bytes(request._body_length, request._upload_seconds())
    if kind == "pdf":
        _store_pdf(request, target, raw, existing=False)
        return
    tx = None
    try:
        text = raw.decode("utf-8-sig")
    except UnicodeDecodeError:
        _upload_error(request, 400, f"{name} isn't UTF-8 text.")
        return
    if kind == "tx":
        try:
            tx = json.loads(text)
        except ValueError:
            _upload_error(request, 400, f"{name} isn't valid JSON.")
            return
        problem = tx_problem(tx)
        if problem:
            _upload_error(request, 400, f"{name}: {problem}")
            return
        tx.pop("audioAvailable", None)       # added by /api/tx, not stored
        for seg in tx["segments"]:
            seg.pop("span", None)
            seg.pop("text_words", None)      # likewise
        if not tx.get("title"):
            tx["title"] = title
        md, _spans = txfmt.render_md(tx)
    else:
        md = text.replace("\r\n", "\n").replace("\r", "\n")
        if "\x00" in md or not md.strip():
            _upload_error(request, 400, f"{name} is empty or isn't text.")
            return
    if len(md) > MAX_TEXT_LENGTH:
        _upload_error(request, 413, f"{name} is too long for one transcript.")
        return
    with request.project.lock:
        if not _prepare_document(request, target):
            return
        if tx is not None:
            txfmt.write_text_atomic(target.with_suffix(".tx.json"),
                                    json.dumps(tx, indent=1, ensure_ascii=False), mode=0o600)
        txfmt.write_text_atomic(target, md, mode=0o600)
    request._json({"ok": True, "kind": "transcript", "name": stem + ".md"})


def _prepare_document(request: Handler, target, existing_pdf=False):
    """Under the write lock, recheck the path and reserve the whole stem."""
    project = request.project
    relative = target.relative_to(project.md_dir)
    if project.document_path(relative.as_posix()) != target:
        _upload_error(request, 409, "Document folder is unavailable.")
        return False
    if any(os.path.lexists(target.with_suffix(ext)) for ext in DOCUMENT_SUFFIXES
           if not (existing_pdf and ext == ".pdf")):
        _upload_error(request, 409, f"There's already a document or coding file for {relative}. "
                                   "Rename the file to upload it as well.")
        return False
    parent = project.md_dir
    for part in relative.parts[:-1]:
        parent /= part
        parent.mkdir(mode=0o700, exist_ok=True)
    return True


def clean_ocr(request: Handler, params):
    """Generate a preview. Only an explicit text save can modify the document."""
    name = params.get("name", [""])[0]
    target = request.project.md_dir / name
    if (not name.endswith(".md") or not target.is_file()
            or target.with_suffix(".tx.json").exists() or not target.with_suffix(".pdf").is_file()):
        request._status(404)
        return
    raw = _read_pdf(request, target.with_suffix(".pdf"))
    if raw is None:
        return
    try:
        md, pages = qda_pdf.extract(raw, force_ocr=True)
    except qda_pdf.PDFError as exc:
        _upload_error(request, exc.status, str(exc))
        return
    request._json({"content": md, "ocrPages": pages})


def _read_pdf(request: Handler, source):
    with source.open("rb") as fh:
        raw = fh.read(MAX_TRANSCRIPT_UPLOAD + 1)
    if len(raw) > MAX_TRANSCRIPT_UPLOAD:
        _upload_error(request, 413, "PDFs can be at most 32 MB.")
        return None
    return raw


def import_pdf(request: Handler, params):
    """Explicitly import an existing project PDF. Listing never runs OCR."""
    name = params.get("name", [""])[0]
    source = request.project.md_dir / name
    if not name.endswith(".pdf") or not source.is_file():
        request._status(404)
        return
    raw = _read_pdf(request, source)
    if raw is None:
        return
    _store_pdf(request, source.with_suffix(".md"), raw, existing=True)


def _store_pdf(request: Handler, target, raw, *, existing):
    try:
        md, ocr_pages = qda_pdf.extract(raw)
    except qda_pdf.PDFError as exc:
        _upload_error(request, exc.status, str(exc))
        return
    source = target.with_suffix(".pdf")
    with request.project.lock:
        if not _prepare_document(request, target, existing_pdf=existing):
            return
        if existing:
            if not source.is_file() or source.stat().st_size != len(raw) or source.read_bytes() != raw:
                _upload_error(request, 409, "The PDF changed during import. Try again.")
                return
        else:
            with tempfile.NamedTemporaryFile(dir=target.parent, prefix=".pdf-") as tmp:
                tmp.write(raw)
                tmp.flush()
                os.fsync(tmp.fileno())
                os.link(tmp.name, source)
        try:
            txfmt.write_text_atomic(target, md, mode=0o600)
        except OSError:
            if not existing:
                source.unlink()
            raise
    request._json({"ok": True, "kind": "transcript", "pdf": True, "ocrPages": ocr_pages,
                   "name": target.relative_to(request.project.md_dir).as_posix()})


def get_pdf(request: Handler, params):
    name = params.get("name", [""])[0]
    target = request.project.md_dir / name
    source = target.with_suffix(".pdf") if name.endswith(".md") else None
    if not source or not target.is_file() or not source.is_file():
        request._status(404)
        return
    with source.open("rb") as fh:
        request.send_response(200)
        request.send_header("Content-Type", "application/pdf")
        request.send_header("Content-Disposition", "attachment; filename*=UTF-8''" + quote(source.name))
        request.send_header("Cache-Control", "no-store")
        request.send_header("Content-Length", str(os.fstat(fh.fileno()).st_size))
        request.end_headers()
        shutil.copyfileobj(fh, request.wfile)


def get_figure(request: Handler, params):
    """Serve local raster images or crop the matching PDF, always within this project."""
    name = params.get("name", [""])[0]
    src = params.get("src", [""])[0]
    document = request.project.md_dir / name
    if not name.endswith(".md") or not document.is_file():
        request._status(404)
        return
    if src:
        content_type = FIGURE_TYPES.get(Path(src).suffix.lower())
        # Validate the literal path before joining it. document_path checks the
        # directories and document sidecars, so check the image leaf itself too.
        image = request.project.document_path(name.removesuffix(document.name) + src)
        if not content_type or ":" in src or image is None or image.is_symlink():
            request._status(404)
            return
        if image.is_file():
            if image.stat().st_size > MAX_TRANSCRIPT_UPLOAD:
                request._status(413)
                return
            request._serve_file(image, content_type)
            return

    pdf = document.with_suffix(".pdf")
    if not pdf.is_file() or pdf.stat().st_size > MAX_TRANSCRIPT_UPLOAD:
        request._status(404)
        return
    page = params.get("page", ["1"])[0]
    try:
        if src:
            data = qda_pdf.figure(pdf, Path(src).name, page)
        elif "reference" in params:
            data = qda_pdf.referenced_figure(pdf, page, params["reference"][0])
        else:
            data = qda_pdf.caption_figure(pdf, page, params.get("caption", [""])[0],
                                          params.get("count", [""])[0])
    except qda_pdf.PDFError as exc:
        request._status(exc.status)
        return
    if not data:
        request._status(404 if src else 204)
        return
    request.send_response(200)
    request.send_header("Content-Type", "image/png")
    request.send_header("Content-Length", str(len(data)))
    request.end_headers()
    request._body_out(data)


def _upload_audio(request: Handler, name):
    audio_dir = request.project.audio_dir
    final = audio_dir / name
    taken = f"There's already an audio file named {name}."
    if os.path.lexists(final):
        _upload_error(request, 409, taken)
        return
    try:
        free = shutil.disk_usage(audio_dir).free
    except OSError:
        free = None
    if free is not None and free - request._body_length < DISK_RESERVE:
        _upload_error(request, 507, "The server is too low on disk space for this file.")
        return
    fd, tmp = tempfile.mkstemp(dir=audio_dir, prefix=".upload-", suffix=".part")
    head = bytearray()

    def sink(chunk):
        if len(head) < 16:
            head.extend(chunk[:16 - len(head)])
        fh.write(chunk)

    try:
        with os.fdopen(fd, "wb") as fh:
            try:
                request._read_body_into(sink, request._body_length, request._upload_seconds())
                fh.flush()
                os.fsync(fh.fileno())
            except OSError as e:
                if e.errno not in (errno.ENOSPC, errno.EDQUOT):
                    raise
                request.close_connection = True
                _upload_error(request, 507, "The server ran out of disk space.")
                return
        if not looks_like_audio(final.suffix.lower(), bytes(head)):
            _upload_error(request, 400, f"{name} doesn't look like a {final.suffix} audio file.")
            return
        with request.project.lock:
            if os.path.lexists(final):
                _upload_error(request, 409, taken)
                return
            os.replace(tmp, final)
            tmp = None
    finally:
        if tmp is not None:
            try:
                os.unlink(tmp)
            except FileNotFoundError:
                pass
    request._json({"ok": True, "kind": "audio", "name": name})

# --- transcription ---------------------------------------------------
#
# Recordings are the project's audio files that no transcript plays yet
# (playback renders made by the pipeline are hidden), each with its
# latest transcription job. The jobs run in qda_transcribe.


def _job_view(job):
    view = {k: job.get(k) for k in ("id", "status", "stage", "error", "transcript",
                                    "speakers", "ahead", "secondOpinion")}
    view["by"] = job.get("handle")
    return view


def _recordings(request: Handler):
    transcriber = request.app.transcriber
    playback = {playback_name(p) for p in request.project.documents(".tx.json")}
    jobs = transcriber.jobs_for(request.project.md_dir) if transcriber else {}
    recordings = []
    try:
        entries = sorted(request.project.audio_dir.iterdir())
    except OSError:
        entries = []
    for path in entries:
        name = path.name
        if (name.startswith(".") or path.suffix.lower() not in AUDIO_CONTENT_TYPES
                or not path.is_file() or (name in playback and name not in jobs)):
            continue
        job = jobs.get(name)
        recordings.append({"name": name, "size": path.stat().st_size,
                           "job": _job_view(job) if job else None})
    if transcriber is None:
        status = {"available": False, "local": True, "problems": []}
    else:
        status = transcriber.status()
    return {"recordings": recordings, "transcribe": status}


def list_recordings(request: Handler, params):
    request._json(_recordings(request))


def _transcription_request(request: Handler, action):
    from qda_transcribe import NotFound, TranscribeError
    if request.app.transcriber is None:
        request._json({"error": "Transcription runs only on the hosted server. "
                                "Here, use make prepare AUDIO=... in a terminal."}, status=400)
        return
    try:
        action(request.app.transcriber)
    except NotFound as e:
        request._json({"error": str(e)}, status=404)
        return
    except TranscribeError as e:
        request._json({"error": str(e)}, status=400)
        return
    request._json(_recordings(request))


def start_transcription(request: Handler, params):
    audio = safe_name(request.body.get("audio")) if isinstance(request.body.get("audio"), str) else None
    user = request.user or {}

    def start(transcriber):
        from qda_transcribe import NotFound
        if audio is None:
            raise NotFound("Choose a recording.")
        job = transcriber.submit(request.project, audio, request.body.get("speakers"),
                                 user.get("email"), user.get("handle"))
        if request.app.auth is not None:
            request.app.auth.audit("transcription_queued", email=user.get("email"),
                                   project=request.project.slug, file=audio,
                                   speakers=job["speakers"], job=job["id"])
    _transcription_request(request, start)


def cancel_transcription(request: Handler, params):
    _transcription_request(request,
        lambda transcriber: transcriber.cancel(request.project, request.body.get("id")))
