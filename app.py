#!/usr/bin/env python3
"""code-qda — minimal qualitative data analysis for .md files

Two ways to run it:

    python3 app.py [PORT]            local: this computer only, no accounts
    python3 app.py --hosted ...      hosted: invite-only accounts, projects

Local mode serves the repository's md/ directory to http://localhost only.
Hosted mode is for putting the app behind Tailscale Funnel (see
docs/hosting.md): every request is authenticated, and each study's data is a
separate project that only its members can see. `python3 app.py admin ...`
manages accounts and projects.
"""
from __future__ import annotations

import argparse
import hashlib
import http.server
import json
import os
import re
import socket
import socketserver
import stat
import sys
import threading
import time
import traceback
import urllib.parse
from dataclasses import dataclass
from pathlib import Path
from typing import TYPE_CHECKING

import qda_coding
import qda_editing
import qda_export
import qda_media
import qda_notes
from qda_hosted import HostedMixin
from qda_projects import Project, local_project, safe_name

if TYPE_CHECKING:
    from qda_auth import Auth
    from qda_projects import Registry
    from qda_transcribe import Transcriber

ROOT = Path(__file__).resolve().parent
MD_DIR = ROOT / "md"
STATIC_DIR = ROOT / "static"
PAGES_DIR = ROOT / "pages"
# Interview audio is not in the repo and must not be — it is IRB-controlled.
# Point this at approved storage; the default is a gitignored local directory.
AUDIO_DIR = Path(os.environ.get("QDA_AUDIO_DIR", MD_DIR / "audio"))
STATIC_CONTENT_TYPES = {
    ".css": "text/css; charset=utf-8",
    ".js": "application/javascript; charset=utf-8",
}

MAX_BODY = 4 * 1024 * 1024      # a whole file's annotations fit many times over
MAX_UPLOAD = 1024 ** 3          # one uploaded audio file
UPLOAD_MIN_RATE = 64 * 1024     # bytes/second an upload must average
MAX_CONNECTIONS = 64
REQUEST_TIMEOUT = 30            # seconds per socket operation, not per request
BODY_DEADLINE = 20              # seconds to receive a whole request body

# Inline style attributes are part of how coded spans are drawn, hence
# 'unsafe-inline' for styles only. No inline script anywhere.
CSP = ("default-src 'self'; script-src 'self'; style-src 'self' 'unsafe-inline'; "
       "img-src 'self'; media-src 'self'; connect-src 'self'; font-src 'self'; "
       "object-src 'none'; base-uri 'none'; frame-ancestors 'none'; form-action 'self'")
SECURITY_HEADERS = (
    ("Content-Security-Policy", CSP),
    ("X-Content-Type-Options", "nosniff"),
    ("Referrer-Policy", "no-referrer"),
    ("X-Frame-Options", "DENY"),
    ("Cross-Origin-Opener-Policy", "same-origin"),
    ("Cross-Origin-Resource-Policy", "same-origin"),
    ("Permissions-Policy", "camera=(), microphone=(), geolocation=()"),
)

LOCAL_HOST_RE = re.compile(r"(?:localhost|127\.0\.0\.1|\[::1\])(?::\d{1,5})?", re.I)
# A request carrying any of these came through a proxy. Local mode has no
# login, so it must never answer one: pointing Tailscale Funnel (or any
# reverse proxy) at it by mistake fails closed instead of publishing data.
PROXY_HEADERS = ("x-forwarded-for", "x-forwarded-host", "x-forwarded-proto",
                 "forwarded", "x-real-ip", "via")


def transcript_name(project, name):
    """Resolve old transcript links without creating separate coding files."""
    if project.document_path(name) is None:
        return None
    for suffix in (".md", ".tx.json"):
        legacy = ".16k" + suffix
        if name.endswith(legacy) and not (project.md_dir / name).exists():
            canonical = name[:-len(legacy)] + suffix
            if project.document_path(canonical) and (project.md_dir / canonical).exists():
                return canonical
    return name


@dataclass
class App:
    """What one server instance serves, and how strictly."""
    mode: str = "local"                 # "local" | "hosted"
    local: Project | None = None        # local mode's only project
    auth: Auth | None = None
    registry: Registry | None = None
    public_origin: str | None = None    # e.g. https://host.tailnet.ts.net
    allowed_hosts: frozenset = frozenset()
    trust_forwarded: bool = False       # X-Forwarded-For is set by tailscaled
    max_body: int = MAX_BODY
    max_upload: int = MAX_UPLOAD
    state_dir: Path | None = None
    roots: dict | None = None           # allowed roots for registering existing storage
    transcriber: Transcriber | None = None


# (method, path under the project) -> (handler, writes?)
PROJECT_ROUTES = {
    ("GET", "/api/files"): (qda_coding.list_files, False),
    ("POST", "/api/import-pdf"): (qda_media.import_pdf, "self-locking"),
    ("GET", "/api/pdf"): (qda_media.get_pdf, False),
    ("GET", "/api/figure"): (qda_media.get_figure, False),
    ("GET", "/api/file"): (qda_coding.get_file, False),
    ("GET", "/api/codes"): (qda_coding.get_codes, False),
    ("GET", "/api/codes-overview"): (qda_coding.get_codes_overview, False),
    ("GET", "/api/instances"): (qda_coding.get_instances, False),
    ("GET", "/api/export/passages"): (qda_export.export_passages, False),
    ("GET", "/api/export/codebook"): (qda_export.export_codebook, False),
    ("GET", "/api/export/archive"): (qda_export.export_archive, False),
    ("GET", "/api/tx"): (qda_editing.get_tx, False),
    ("GET", "/api/notes"): (qda_notes.get_notes, False),
    ("GET", "/api/related-notes"): (qda_notes.get_related_notes, False),
    ("GET", "/api/audio"): (qda_media.get_audio, False),
    ("HEAD", "/api/audio"): (qda_media.get_audio, False),
    ("POST", "/api/codes"): (qda_coding.save_codes, True),
    ("POST", "/api/recode"): (qda_coding.recode_passage, True),
    ("POST", "/api/prune-codes"): (qda_coding.prune_codes, True),
    ("POST", "/api/delete-code"): (qda_coding.delete_code_node, True),
    ("POST", "/api/merge-code"): (qda_coding.merge_code, True),
    ("POST", "/api/add-code"): (qda_coding.add_code_node, True),
    ("POST", "/api/save-codes"): (qda_coding.save_shared_tree, True),
    ("POST", "/api/clean-ocr"): (qda_media.clean_ocr, "self-locking"),
    ("POST", "/api/edit-text"): (qda_editing.edit_text, True),
    ("POST", "/api/notes"): (qda_notes.change_notes, True),
    ("POST", "/api/tx-edit"): (qda_editing.tx_edit, True),
    ("POST", "/api/upload"): (qda_media.upload, "stream"),   # reads its own raw body
    ("GET", "/api/recordings"): (qda_media.list_recordings, False),
    ("POST", "/api/transcribe"): (qda_media.start_transcription, True),
    ("POST", "/api/transcribe/cancel"): (qda_media.cancel_transcription, True),
}


class Handler(HostedMixin, http.server.BaseHTTPRequestHandler):
    # Keep-alive. Audio seeking issues a burst of Range requests, and
    # HTTP/1.0 tears down the connection after each one. Every response
    # here sets Content-Length, so this is safe.
    protocol_version = "HTTP/1.1"
    server_version = "code-qda"
    sys_version = ""
    timeout = REQUEST_TIMEOUT

    @property
    def app(self) -> App:
        if not isinstance(self.server, (QDAServer, QDAUnixServer)):
            raise RuntimeError("Handler requires a QDA server")
        return self.server.app

    # --- per-request state ------------------------------------------------
    #
    # One Handler serves every request on a keep-alive connection, and behind
    # Tailscale one backend connection carries requests from different people.
    # Anything describing "this request" is reset before each one is parsed.

    _project: Project | None
    _body: dict | None

    @property
    def project(self) -> Project:
        if self._project is None:
            raise RuntimeError("No project selected for this request")
        return self._project

    @property
    def body(self) -> dict:
        if self._body is None:
            raise RuntimeError("No JSON body parsed for this request")
        return self._body

    def _reset(self):
        self.user = None
        self.session_digest = None
        self._project = None
        self._body = None
        self._body_length = 0
        self._body_pending = False
        self._responded = False
        self._sent_headers = set()
        self._status_code = 200

    def setup(self):
        super().setup()
        self._reset()

    def parse_request(self):
        self._reset()
        return super().parse_request()

    def handle(self):
        try:
            super().handle()
        except (BrokenPipeError, ConnectionResetError, TimeoutError, socket.timeout):
            # Browsers disconnect mid-response (seeking audio) and leave idle
            # keep-alive connections behind; neither is an error.
            self.close_connection = True

    def version_string(self):
        return self.server_version  # not the Python version

    def address_string(self):
        ip = self.client_ip()
        if ip:
            return ip
        ca = self.client_address
        return ca[0] if isinstance(ca, tuple) and ca else "local"

    def client_ip(self):
        """The real client's address when a trusted proxy reported it."""
        if not self.app.trust_forwarded:
            return None
        headers = getattr(self, "headers", None)
        values = headers.get_all("X-Forwarded-For") if headers else None
        if not values:
            return None
        # The right-most entry is the one tailscaled appended; anything to
        # its left came from the client and proves nothing.
        last = values[-1].split(",")[-1].strip()
        return last[:64] or None

    # --- responses --------------------------------------------------------

    def send_header(self, keyword, value):
        self._sent_headers.add(keyword.lower())
        super().send_header(keyword, value)

    def send_response_only(self, code, message=None):
        self._status_code = int(code)
        super().send_response_only(code, message)

    def end_headers(self):
        if 100 <= getattr(self, "_status_code", 200) < 200:
            # An interim "100 Continue" (Expect: 100-continue): not the
            # response, so none of the response's headers and no bookkeeping.
            super().end_headers()
            self._sent_headers = set()
            return
        for name, value in SECURITY_HEADERS:
            if name.lower() not in self._sent_headers:
                self.send_header(name, value)
        if self.app.mode == "hosted" and "strict-transport-security" not in self._sent_headers:
            self.send_header("Strict-Transport-Security", "max-age=31536000")
        if "cache-control" not in self._sent_headers:
            self.send_header("Cache-Control", "no-store")
        if self._body_pending and "connection" not in self._sent_headers:
            # The request body was never read, so the next bytes on this
            # connection are not a request. Close rather than misparse them.
            self.send_header("Connection", "close")
        self._responded = True
        super().end_headers()
        self._sent_headers = set()

    def _body_out(self, data):
        if self.command != "HEAD":
            self.wfile.write(data)

    def _serve_file(self, path, content_type, cache="no-store"):
        try:
            data = path.read_bytes()
        except FileNotFoundError:
            self._status(404)
            return
        self.send_response(200)
        self.send_header("Content-Type", content_type)
        self.send_header("Content-Length", str(len(data)))
        self.send_header("Cache-Control", cache)
        self.end_headers()
        self._body_out(data)

    def _json(self, data, status=200, headers=()):
        body = json.dumps(data, ensure_ascii=False).encode()
        self.send_response(status)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(body)))
        for name, value in headers:
            self.send_header(name, value)
        self.end_headers()
        self._body_out(body)

    def _status(self, code, headers=(), close=False):
        # Content-Length is mandatory under keep-alive even for an empty body:
        # without it the client waits for a body that never arrives and the
        # connection hangs. A browser hits this on the first /favicon.ico.
        self.send_response(code)
        self.send_header("Content-Length", "0")
        for name, value in headers:
            self.send_header(name, value)
        if close:
            self.send_header("Connection", "close")
        self.end_headers()

    def _redirect(self, code, location):
        self._status(code, headers=[("Location", location)])

    def log_request(self, code="-", size="-"):
        pass  # suppress per-request logs; errors still print

    # --- dispatch ---------------------------------------------------------

    def do_GET(self):
        self._dispatch()

    def do_HEAD(self):
        self._dispatch()

    def do_POST(self):
        self._dispatch()

    def _dispatch(self):
        try:
            if not self._precheck():
                return
            split = urllib.parse.urlsplit(self.path)
            try:
                params = urllib.parse.parse_qs(split.query, max_num_fields=50)
            except ValueError:
                self._status(400)
                return
            if self.app.mode == "hosted":
                self._dispatch_hosted(split.path, params, split.query)
            else:
                self._dispatch_local(split.path, params)
        except (BrokenPipeError, ConnectionResetError, TimeoutError, socket.timeout):
            self.close_connection = True
        except Exception:
            # The traceback, not the request: query strings can carry names.
            print(f"error handling {self.command}:", file=sys.stderr, flush=True)
            traceback.print_exc()
            if self._responded:
                self.close_connection = True
            else:
                self._status(500, close=True)

    def _precheck(self):
        """Refuse malformed or misdirected requests before routing them."""
        app = self.app
        if not self.path.startswith("/") or self.path.startswith("//"):
            self._status(400, close=True)
            return False
        lengths = self.headers.get_all("Content-Length") or []
        if self.headers.get("Transfer-Encoding") is not None:
            self._body_pending = True
            self._status(411, close=True)
            return False
        if len(lengths) > 1 or (lengths and not re.fullmatch(r"\d{1,12}", lengths[0])):
            self._status(400, close=True)
            return False
        self._body_length = int(lengths[0]) if lengths else 0
        self._body_pending = self._body_length > 0
        if self.command == "POST" and not lengths:
            self._status(411, close=True)
            return False
        if self.command != "POST" and self._body_length:
            self._status(400)
            return False
        limit = app.max_body
        if self.command == "POST" and urllib.parse.urlsplit(self.path).path.endswith("/api/upload"):
            limit = app.max_upload   # still refused unread unless signed in and a member
        if self._body_length > limit:
            self._status(413)
            return False

        hosts = self.headers.get_all("Host") or []
        host = hosts[0].strip().lower() if len(hosts) == 1 else ""
        if app.mode == "hosted":
            if host not in app.allowed_hosts:
                self._status(421)
                return False
        else:
            if not LOCAL_HOST_RE.fullmatch(host):
                self._status(421)
                return False
            for name in self.headers.keys():
                lowered = name.lower()
                if lowered in PROXY_HEADERS or lowered.startswith("tailscale-"):
                    self._status(403)
                    return False
        return True

    def _origin_ok(self):
        """Is this state-changing request from our own pages?

        Browsers attach Origin to every POST; a page on another site cannot
        forge it. Requests without one (curl) are accepted locally, and in
        hosted mode only with the browser's own same-origin marker.
        """
        origin = self.headers.get("Origin")
        fetch_site = self.headers.get("Sec-Fetch-Site")
        app = self.app
        if app.mode == "hosted":
            if origin is not None:
                return origin == app.public_origin
            return fetch_site == "same-origin"
        if origin is not None:
            host = (self.headers.get("Host") or "").strip().lower()
            return origin.lower() == "http://" + host
        return fetch_site in (None, "same-origin", "none")

    def _read_json(self, limit):
        """The request's JSON object body, or None after sending the error."""
        if self._body_length > limit:
            self._status(413)
            return None
        if self.headers.get_content_type() != "application/json":
            self._status(415)
            return None
        raw = self._read_body_bytes(self._body_length)
        self._body_pending = False
        try:
            data = json.loads(raw or b"{}")
        except ValueError:
            data = None
        if not isinstance(data, dict):
            self._json({"error": "Expected a JSON object."}, status=400)
            return None
        return data

    def _upload_seconds(self):
        return BODY_DEADLINE + self._body_length / UPLOAD_MIN_RATE

    def _read_body_bytes(self, length, seconds=None):
        """Read exactly `length` body bytes within `seconds` (default
        BODY_DEADLINE) in total.

        The socket timeout bounds each read, not the whole body: a client
        trickling one byte at a time would otherwise hold a connection slot
        forever, and enough of them would lock everyone out.
        """
        chunks = []
        self._read_body_into(chunks.append, length,
                             BODY_DEADLINE if seconds is None else seconds)
        return b"".join(chunks)

    def _read_body_into(self, sink, length, seconds):
        """Pass the body to `sink` in chunks, as it arrives (see above)."""
        deadline = time.monotonic() + seconds
        remaining = length
        try:
            while remaining:
                left = deadline - time.monotonic()
                if left <= 0:
                    raise TimeoutError("request body too slow")
                self.connection.settimeout(left)
                chunk = self.rfile.read1(min(remaining, 64 * 1024))
                if not chunk:
                    raise ConnectionResetError("request body cut short")
                sink(chunk)
                remaining -= len(chunk)
        except BaseException:
            self.close_connection = True
            raise
        finally:
            self.connection.settimeout(self.timeout)
        self._body_pending = False

    def _write_body(self, limit):
        if not self._origin_ok():
            self._status(403)
            return None
        return self._read_json(limit)

    def _dispatch_local(self, path, params):
        if path in ("/", "/index.html") and self.command == "GET":
            self._serve_file(ROOT / "index.html", "text/html; charset=utf-8")
        elif path.startswith("/static/") and self.command == "GET":
            self._try_serve_static(path)
        elif path == "/auth/me" and self.command == "GET":
            self._json({"mode": "local"})
        elif path.startswith("/api/"):
            self._project_route(self.app.local, path, params)
        else:
            self._status(404)

    def _project_route(self, project, path, params):
        route = PROJECT_ROUTES.get((self.command, path))
        if route is None:
            self._status(404)
            return
        handler, writes = route
        self._project = project
        if "name" in params:
            name = params["name"][0]
            if path == "/api/audio":
                name = safe_name(name)
            else:
                name = transcript_name(project, name)
            if name is None:
                self._status(404)
                return
            params["name"] = [name]
        if not writes:
            handler(self, params)
            return
        if writes == "stream":
            if not self._origin_ok():
                self._status(403)
                return
            handler(self, params)
            self._audit_write(path, {"name": params.get("file", [None])})
            return
        body = self._write_body(self.app.max_body)
        if body is None:
            return
        self._body = body
        if writes == "self-locking":  # Keep OCR outside the project lock.
            handler(self, params)
        else:
            with project.lock:
                handler(self, params)
        self._audit_write(path, params)

    def _serve_index(self):
        self._serve_file(ROOT / "index.html", "text/html; charset=utf-8")

    def _serve_offline_worker(self):
        assets = sorted(p for p in STATIC_DIR.iterdir() if p.suffix in (".js", ".css"))
        shell = ROOT / "index.html"
        version = hashlib.sha256()
        for path in [shell, *assets]:
            version.update(path.name.encode())
            version.update(path.read_bytes())
        data = ("const CACHE = " + json.dumps("qda-shell-" + version.hexdigest()[:24])
                + ";\nconst ASSETS = "
                + json.dumps(["/offline-shell", *["/static/" + p.name for p in assets
                                                   if p.name != "offline-worker.js"]])
                + ";\n").encode() + (STATIC_DIR / "offline-worker.js").read_bytes()
        self.send_response(200)
        self.send_header("Content-Type", "text/javascript; charset=utf-8")
        self.send_header("Content-Length", str(len(data)))
        self.end_headers()
        self._body_out(data)

    def _try_serve_static(self, request_path):
        relative_path = request_path.removeprefix("/static/")
        asset_path = (STATIC_DIR / relative_path).resolve()

        try:
            asset_path.relative_to(STATIC_DIR.resolve())
        except ValueError:
            self._status(404)
            return True

        content_type = STATIC_CONTENT_TYPES.get(asset_path.suffix)
        if content_type is None or not asset_path.is_file():
            self._status(404)
            return True

        self._serve_file(asset_path, content_type, cache="no-cache")
        return True


# --- servers -------------------------------------------------------------


class _ConnectionCap(socketserver.ThreadingMixIn, socketserver.BaseServer):
    """Refuse connections beyond a fixed number rather than spawn threads
    without bound."""

    _slots: threading.BoundedSemaphore

    def process_request(self, request, client_address):
        if not self._slots.acquire(blocking=False):
            self.shutdown_request(request)
            return
        try:
            super().process_request(request, client_address)
        except BaseException:
            self._slots.release()
            raise

    def process_request_thread(self, request, client_address):
        try:
            super().process_request_thread(request, client_address)
        finally:
            self._slots.release()


class QDAServer(_ConnectionCap, http.server.ThreadingHTTPServer):
    def __init__(self, address, app, max_connections=MAX_CONNECTIONS):
        self.app = app
        self._slots = threading.BoundedSemaphore(max_connections)
        super().__init__(address, Handler)


class QDAUnixServer(_ConnectionCap, socketserver.UnixStreamServer):
    """Hosted mode behind tailscaled: a socket only this user (and root)
    can connect to, unlike a loopback port, which any local account can."""
    daemon_threads = True

    def __init__(self, path, app, max_connections=MAX_CONNECTIONS):
        self.app = app
        self._slots = threading.BoundedSemaphore(max_connections)
        # Tailscale opens several upstream connections at once for workspace assets.
        self.request_queue_size = max_connections
        self.socket_path = str(path)
        super().__init__(self.socket_path, Handler)

    def server_bind(self):
        path = self.socket_path
        try:
            if stat.S_ISSOCK(os.lstat(path).st_mode):
                os.unlink(path)  # left behind by a previous run
        except FileNotFoundError:
            pass
        old = os.umask(0o177)
        try:
            super().server_bind()
        finally:
            os.umask(old)

    def server_close(self):
        super().server_close()
        try:
            os.unlink(self.socket_path)
        except FileNotFoundError:
            pass


def _within(child, parent):
    try:
        Path(child).resolve().relative_to(Path(parent).resolve())
        return True
    except ValueError:
        return False


def build_hosted_app(state_dir):
    """Load and check hosted-mode state. Raises SystemExit with the fix."""
    import qda_auth
    from qda_projects import Registry
    from qda_store import StateDirError, Store, ensure_private_dir

    state_dir = Path(state_dir).expanduser()
    if not state_dir.exists():
        raise SystemExit(f"No state directory at {state_dir}.\n"
                         f"Run: python3 app.py admin init --public-origin https://HOST")
    try:
        state_dir = ensure_private_dir(state_dir, create=False)
    except StateDirError as e:
        raise SystemExit(f"Refusing to start: {e}")
    if _within(state_dir, ROOT):
        raise SystemExit(f"Refusing to start: the state directory {state_dir} is inside "
                         f"the repository, where it could be committed.")
    store = Store(state_dir)
    config = store.read("config.json", {})
    origin = config.get("public_origin")
    parts = urllib.parse.urlsplit(origin) if isinstance(origin, str) else None
    if (parts is None or parts.scheme != "https" or not parts.hostname
            or parts.path not in ("", "/") or parts.query or parts.username):
        raise SystemExit("Refusing to start: config.json needs an https public_origin.\n"
                         "Run: python3 app.py admin init --public-origin https://HOST")
    origin = f"https://{parts.netloc.lower()}"
    hosts = {parts.netloc.lower()}
    if parts.port in (None, 443):
        hosts |= {parts.hostname.lower(), f"{parts.hostname.lower()}:443"}
    hosts |= {h.lower() for h in config.get("allowed_hosts", []) if isinstance(h, str)}
    if not hasattr(__import__("hashlib"), "scrypt"):
        raise SystemExit("Refusing to start: this Python has no hashlib.scrypt "
                         "(it needs an OpenSSL-backed build).")

    registry = Registry(store)
    for slug, rec in registry.records().items():
        for key in ("data_dir", "audio_dir"):
            if _within(state_dir, rec[key]):
                raise SystemExit(f"Refusing to start: project {slug}'s {key} contains "
                                 f"the state directory.")
            if not Path(rec[key]).is_dir():
                print(f"warning: project {slug}: {key} {rec[key]} does not exist",
                      file=sys.stderr)
    auth = qda_auth.Auth(store)
    from qda_transcribe import Transcriber
    transcriber = Transcriber(store, state_dir / "transcription")
    if not auth.has_users():
        print("No accounts yet. Create yours with:\n"
              "  python3 app.py admin invite you@example.edu --admin", flush=True)
    return App(mode="hosted", auth=auth, registry=registry, public_origin=origin,
               allowed_hosts=frozenset(hosts), state_dir=state_dir,
               roots={"data": config.get("data_roots", []),
                      "audio": config.get("audio_roots", [])},
               transcriber=transcriber)


def main(argv=None):
    argv = sys.argv[1:] if argv is None else argv
    if argv[:1] == ["admin"]:
        import qda_admin
        return qda_admin.main(argv[1:])

    parser = argparse.ArgumentParser(
        description="code-qda — minimal QDA for .md files",
        epilog="Accounts and projects: python3 app.py admin --help")
    parser.add_argument("port", nargs="?", type=int, default=8000,
                        help="port to serve on (default: 8000)")
    parser.add_argument("-p", "--port", dest="port_opt", type=int, default=None,
                        help="port to serve on (alternative to the positional argument)")
    hosted = parser.add_argument_group("hosted mode (see docs/hosting.md)")
    hosted.add_argument("--hosted", action="store_true",
                        help="require sign-in and serve registered projects")
    hosted.add_argument("--socket", metavar="PATH",
                        help="listen on this Unix socket (recommended behind Tailscale)")
    hosted.add_argument("--state-dir", metavar="DIR",
                        help="accounts and projects (default: $QDA_STATE_DIR or "
                             "~/.local/share/code-qda)")
    args = parser.parse_args(argv)
    port = args.port_opt if args.port_opt is not None else args.port

    if not args.hosted:
        if args.socket or args.state_dir:
            parser.error("--socket and --state-dir only apply with --hosted")
        MD_DIR.mkdir(exist_ok=True)
        AUDIO_DIR.mkdir(parents=True, exist_ok=True)
        app = App(mode="local", local=local_project(MD_DIR, AUDIO_DIR))
        server = QDAServer(("127.0.0.1", port), app)
        print(f"code-qda → http://localhost:{port}")
    else:
        from qda_store import default_state_dir
        app = build_hosted_app(args.state_dir or default_state_dir())
        if args.socket:
            app.trust_forwarded = True
            server = QDAUnixServer(args.socket, app)
            where = f"unix:{args.socket}"
        else:
            # Any account on this machine can reach a loopback port and claim
            # any X-Forwarded-For, so per-address rate limits are off here.
            server = QDAServer(("127.0.0.1", port), app)
            where = f"http://127.0.0.1:{port}"
        print(f"code-qda (hosted, {app.public_origin}) → {where}", flush=True)
        assert app.transcriber is not None
        app.transcriber.start()
        problems = app.transcriber.check()
        if problems:
            print("Transcription is off until this server has " + " and ".join(problems) + ".",
                  flush=True)
    try:
        server.serve_forever()
    except KeyboardInterrupt:
        print("")
    finally:
        server.server_close()
        if app.transcriber is not None:
            app.transcriber.stop()


if __name__ == "__main__":
    sys.exit(main())
