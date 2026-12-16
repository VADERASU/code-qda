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
from pathlib import Path
from typing import TYPE_CHECKING

import txfmt
from qda_projects import ID_RE, MAX_TEXT_LENGTH, safe_name

if TYPE_CHECKING:
    from app import Handler


AUDIO_CONTENT_TYPES = {
    ".opus": "audio/ogg",
    ".ogg": "audio/ogg",
    ".m4a": "audio/mp4",
    ".mp3": "audio/mpeg",
    ".wav": "audio/wav",
}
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


UPLOAD_TYPES = ("Upload a transcript (.txt, .md or .tx.json) or audio "
                f"({', '.join(sorted(AUDIO_CONTENT_TYPES))}).")


def upload_kind(name):
    """-> ("tx" | "text", stem) for a transcript, ("audio", None), or (None, None)."""
    lower = name.lower()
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
    name = safe_name(params.get("file", [""])[0])
    if name is None or len(name) > 200:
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
        _upload_audio(request, name)
    else:
        _upload_transcript(request, name, kind, stem)


def _upload_transcript(request: Handler, name, kind, stem):
    if request._body_length > MAX_TRANSCRIPT_UPLOAD:
        _upload_error(request, 413, "Transcripts can be at most 32 MB.")
        return
    if not stem.strip() or stem != stem.strip():
        _upload_error(request, 400, "Give the file a name that doesn't start or end with a space.")
        return
    raw = request._read_body_bytes(request._body_length, request._upload_seconds())
    try:
        text = raw.decode("utf-8-sig")
    except UnicodeDecodeError:
        _upload_error(request, 400, f"{name} isn't UTF-8 text.")
        return
    tx = None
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
            tx["title"] = stem
        md, _spans = txfmt.render_md(tx)
    else:
        md = text.replace("\r\n", "\n").replace("\r", "\n")
        if "\x00" in md or not md.strip():
            _upload_error(request, 400, f"{name} is empty or isn't text.")
            return
    if len(md) > MAX_TEXT_LENGTH:
        _upload_error(request, 413, f"{name} is too long for one transcript.")
        return
    md_dir = request.project.md_dir
    paths = [md_dir / (stem + suffix) for suffix in (".md", ".tx.json", ".annot.json")]
    with request.project.lock:
        if any(os.path.lexists(p) for p in paths):
            _upload_error(request, 409, f"There's already a transcript named {stem}.md. "
                                       f"Rename the file to upload it as well.")
            return
        if tx is not None:   # as txfmt.save writes it, but private
            txfmt.write_text_atomic(paths[1], json.dumps(tx, indent=1, ensure_ascii=False),
                                    mode=0o600)
        txfmt.write_text_atomic(paths[0], md, mode=0o600)
    request._json({"ok": True, "kind": "transcript", "name": stem + ".md"})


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
    playback = {playback_name(p) for p in request.project.md_dir.glob("*.tx.json")}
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
