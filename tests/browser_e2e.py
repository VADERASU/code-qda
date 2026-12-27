"""Browser end-to-end check over the Chrome DevTools protocol (stdlib only).

    make test-browser            # or: python3 tests/browser_e2e.py

Synthetic data in a temp dir, never md/. Drives local mode, the hosted
sign-in redirect, the coding view, the invite page, the admin page and sign
out in headless Chromium, and fails on any console error, uncaught exception
or Content-Security-Policy violation. Not part of `make test`: it needs a
Chromium binary. Set CHROME=/path/to/chrome, or it looks on PATH and in
Playwright's download cache; with none found, it skips.
"""
import base64
import json
import os
import shutil
import socket
import struct
import subprocess
import sys
import tempfile
import threading
import time
import types
import unittest
import urllib.parse
import urllib.request
import zlib
from pathlib import Path
from unittest import mock

sys.path.insert(0, str(Path(__file__).resolve().parent))
import support  # noqa: E402


def find_chrome():
    if os.environ.get("CHROME"):
        return Path(os.environ["CHROME"])
    cache = Path.home() / ".cache" / "ms-playwright"
    for pattern in ("chromium_headless_shell-*/*/chrome-headless-shell", "chromium_headless_shell-*/*/headless_shell"):
        found = sorted(cache.glob(pattern))
        if found:
            return found[-1]
    for name in ("chromium", "chromium-browser", "google-chrome", "google-chrome-stable"):
        if executable := shutil.which(name):
            return Path(executable)
    return None


CHROME = find_chrome()


def solid_png(width, height):
    def chunk(kind, data):
        return struct.pack(">I", len(data)) + kind + data + struct.pack(">I", zlib.crc32(kind + data))
    rows = b"".join(b"\x00" + b"\x80\x40\x20" * width for _ in range(height))
    return (b"\x89PNG\r\n\x1a\n" + chunk(b"IHDR", struct.pack(">IIBBBBB", width, height, 8, 2, 0, 0, 0))
            + chunk(b"IDAT", zlib.compress(rows)) + chunk(b"IEND", b""))


class WS:
    def __init__(self, url):
        rest = url.split("://", 1)[1]
        hostport, path = rest.split("/", 1)
        host, port = hostport.split(":")
        self.sock = socket.create_connection((host, int(port)), timeout=30)
        key = base64.b64encode(os.urandom(16)).decode()
        self.sock.sendall((f"GET /{path} HTTP/1.1\r\nHost: {hostport}\r\nUpgrade: websocket\r\n"
                           f"Connection: Upgrade\r\nSec-WebSocket-Key: {key}\r\n"
                           f"Sec-WebSocket-Version: 13\r\n\r\n").encode())
        buf = b""
        while b"\r\n\r\n" not in buf:
            buf += self.sock.recv(4096)
        assert b" 101 " in buf.split(b"\r\n")[0], buf
        self.extra = buf.split(b"\r\n\r\n", 1)[1]

    def _read(self, n):
        while len(self.extra) < n:
            chunk = self.sock.recv(65536)
            if not chunk:
                raise ConnectionError("websocket closed")
            self.extra += chunk
        out, self.extra = self.extra[:n], self.extra[n:]
        return out

    def send(self, text):
        data = text.encode()
        n = len(data)
        header = bytes([0x81])
        if n < 126:
            header += bytes([0x80 | n])
        elif n < 65536:
            header += bytes([0x80 | 126]) + struct.pack(">H", n)
        else:
            header += bytes([0x80 | 127]) + struct.pack(">Q", n)
        mask = os.urandom(4)
        self.sock.sendall(header + mask + bytes(b ^ mask[i % 4] for i, b in enumerate(data)))

    def _frame(self):
        """Parse one complete frame from the buffer without consuming a
        partial one, so a read timeout can never desync the stream."""
        while True:
            buf = self.extra
            if len(buf) >= 2:
                n, off = buf[1] & 0x7F, 2
                if n == 126 and len(buf) >= 4:
                    n, off = struct.unpack(">H", buf[2:4])[0], 4
                elif n == 127 and len(buf) >= 10:
                    n, off = struct.unpack(">Q", buf[2:10])[0], 10
                if (buf[1] & 0x7F) < 126 or off > 2:
                    if len(buf) >= off + n:
                        self.extra = buf[off + n:]
                        return buf[0], buf[off:off + n]
            chunk = self.sock.recv(65536)
            if not chunk:
                raise ConnectionError("websocket closed")
            self.extra += chunk

    def recv(self):
        parts = []
        while True:
            b1, payload = self._frame()
            parts.append(payload)
            if b1 & 0x80:
                return b"".join(parts).decode()


class Browser:
    def __init__(self):
        if CHROME is None:
            raise FileNotFoundError("no Chromium found (set CHROME=...)")
        with socket.socket() as s:
            s.bind(("127.0.0.1", 0))
            port = s.getsockname()[1]
        self.profile = tempfile.mkdtemp(prefix="qda-chrome-")
        args = [str(CHROME), f"--remote-debugging-port={port}"]
        if "headless" not in CHROME.name:
            # A full Chrome needs headless mode and its own throwaway profile.
            # (The headless shell already uses an in-memory one, and stalls
            # loading pages when handed a profile directory.)
            args += ["--headless=new", f"--user-data-dir={self.profile}"]
        # Autoplay: the verify view's playback is driven by synthetic clicks,
        # which do not count as a user gesture.
        self.proc = subprocess.Popen(
            args + ["--no-first-run", "--no-sandbox",
                    "--autoplay-policy=no-user-gesture-required", "about:blank"],
            stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
        for _ in range(100):
            try:
                pages = json.loads(urllib.request.urlopen(f"http://127.0.0.1:{port}/json/list").read())
                page = next(p for p in pages if p["type"] == "page")
                break
            except Exception:
                time.sleep(0.1)
        else:
            self.close()
            raise TimeoutError("Chromium did not expose a debugging page within 10 seconds")
        self.ws = WS(page["webSocketDebuggerUrl"])
        self.next_id = 0
        self.problems = []
        for domain in ("Runtime", "Log", "Page", "Network"):
            self.call(f"{domain}.enable")

    def _event(self, msg):
        method = msg.get("method")
        params = msg.get("params", {})
        if method == "Runtime.exceptionThrown":
            self.problems.append(("exception", params["exceptionDetails"].get("exception", {}).get("description")
                                  or params["exceptionDetails"].get("text")))
        elif method == "Runtime.consoleAPICalled" and params.get("type") in ("error", "assert"):
            self.problems.append(("console", [a.get("value", a.get("description")) for a in params["args"]]))
        elif method == "Log.entryAdded":
            entry = params["entry"]
            if entry.get("level") == "error" and "favicon" not in (entry.get("url") or ""):
                self.problems.append(("log", entry.get("source"), entry.get("text"), entry.get("url")))

    def call(self, method, **params):
        self.next_id += 1
        my_id = self.next_id
        self.ws.send(json.dumps({"id": my_id, "method": method, "params": params}))
        while True:
            msg = json.loads(self.ws.recv())
            if msg.get("id") == my_id:
                if "error" in msg:
                    raise RuntimeError(msg["error"])
                return msg.get("result", {})
            self._event(msg)

    def drain(self, seconds):
        end = time.time() + seconds
        self.ws.sock.settimeout(0.1)
        try:
            while time.time() < end:
                try:
                    self._event(json.loads(self.ws.recv()))
                except (socket.timeout, TimeoutError):
                    pass
        finally:
            self.ws.sock.settimeout(30)

    def go(self, url, settle=1.0):
        self.call("Page.navigate", url=url)
        self.drain(settle)

    def js(self, expr, settle=0.0):
        result = self.call("Runtime.evaluate", expression=expr, awaitPromise=True, returnByValue=True)
        if "exceptionDetails" in result:
            raise RuntimeError(result["exceptionDetails"])
        if settle:
            self.drain(settle)
        return result["result"].get("value")

    def wait_for(self, expr, timeout=8):
        end = time.time() + timeout
        while time.time() < end:
            if self.js(expr):
                return True
            self.drain(0.2)
        raise AssertionError(f"timed out waiting for: {expr}")

    def close(self):
        self.proc.terminate()
        self.proc.wait(timeout=10)
        shutil.rmtree(self.profile, ignore_errors=True)


@unittest.skipIf(CHROME is None, "no Chromium found (set CHROME=...)")
class E2E(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.browser = Browser()

    @classmethod
    def tearDownClass(cls):
        cls.browser.close()

    def setUp(self):
        # Leave the last test's page, so nothing it still does (an audio
        # element reporting a load error, say) lands in this test. And cookies
        # ignore the port, so one test's session would otherwise reach the
        # next test's server, on another port of localhost, and be refused.
        self.browser.go("about:blank", settle=0.2)
        self.browser.call("Network.clearBrowserCookies")
        self.browser.problems.clear()
        # (status, URL suffix) of refusals a test provokes on purpose; the
        # browser logs those as errors, and nothing else may appear.
        self.expected = set()
        self.expected_disconnections = set()

    def tearDown(self):
        def provoked(p):
            return (p[0] == "log" and p[1] == "network"
                    and (any(f"status of {code}" in p[2] and p[3].endswith(url)
                             for code, url in self.expected)
                         or "net::ERR_INTERNET_DISCONNECTED" in p[2]
                         and any(p[3].endswith(url) for url in self.expected_disconnections)))
        problems = [p for p in self.browser.problems if not provoked(p)]
        self.assertEqual(problems, [], "console errors / CSP violations")

    def test_upload_folder_picker(self):
        b = self.browser
        project = support.fixture_project(support.temp_dir(self))
        folder = project.md_dir / "Essentials of Immigration Law" / "Week 1"
        folder.mkdir(parents=True)
        (folder / "notes.md").write_text("Notes")
        server = support.local_server(self, project)
        b.go(f"http://localhost:{server.port}/")
        b.wait_for("!!document.querySelector('#file-list details details')")
        b.js("document.querySelector('#upload-folder').focus(); document.querySelector('#upload-folder').click()")
        self.assertEqual(b.js("document.querySelectorAll('#project-folders [role=option]').length"), 3)
        self.assertTrue(b.js("""(() => {
            const list = document.getElementById('project-folders');
            const {x, bottom} = list.lastElementChild.getBoundingClientRect();
            return list.contains(document.elementFromPoint(x + 5, bottom - 5));
        })()"""))
        b.call("Input.insertText", text="Week")
        self.assertEqual(b.js("document.getElementById('project-folders').childElementCount"), 1)
        for key in ("ArrowDown", "Enter"):
            b.call("Input.dispatchKeyEvent", type="keyDown", key=key)
        self.assertTrue(b.js("document.getElementById('folder-menu').hidden"))
        self.assertEqual(b.js("document.getElementById('upload-folder').value"), "Essentials of Immigration Law/Week 1")
        b.js("document.getElementById('upload-folder').click()")
        b.call("Input.dispatchKeyEvent", type="keyDown", key="Escape")
        self.assertTrue(b.js("document.getElementById('folder-menu').hidden"))
        b.js("document.getElementById('upload-folder').click(); document.querySelector('#project-folders [role=option]').click()")
        self.assertEqual(b.js("document.getElementById('upload-folder').value"), "")

    def test_local_mode(self):
        b = self.browser
        project = support.fixture_project(support.temp_dir(self))
        server = support.local_server(self, project)
        b.go(f"http://localhost:{server.port}/")
        b.wait_for("document.querySelectorAll('.file-item').length === 1")
        self.assertTrue(b.js("document.getElementById('session-bar').hidden"))
        b.js("document.querySelector('.file-item').click()")
        b.wait_for("document.querySelectorAll('#text-display .coded').length === 1")
        self.assertIn("simulator", b.js("document.querySelector('#text-display .coded').textContent"))
        self.assertTrue(b.js("location.search.includes('file=alpha.md')"))

    def test_export(self):
        b = self.browser
        project = support.fixture_project(support.temp_dir(self))
        server = support.local_server(self, project)
        self.addCleanup(b.call, "Emulation.clearDeviceMetricsOverride")
        fetch = """(async id => {
            const r = await fetch(document.getElementById(id).href);
            return [r.status, r.headers.get('content-disposition').split('.').at(-1), (await r.blob()).size > 50];
        })"""
        for width, mobile in ((1200, False), (390, True)):
            b.call("Emulation.setDeviceMetricsOverride", width=width, height=844, deviceScaleFactor=1, mobile=mobile)
            b.go(f"http://localhost:{server.port}/")
            b.wait_for("!!document.querySelector('[data-focus=\"tool:export\"]')")
            self.assertTrue(b.js("document.documentElement.scrollWidth <= innerWidth"))
            b.js("document.querySelector('[data-focus=\"tool:export\"]').click()")
            b.wait_for("document.getElementById('export-document').options.length === 2")
            self.assertTrue(b.js("""(() => {
                const d = document.getElementById('export-dialog'), r = d.getBoundingClientRect();
                return r.left >= 0 && r.right <= innerWidth && r.bottom <= innerHeight && d.scrollWidth <= d.clientWidth;
            })()"""))
            if os.environ.get("QDA_SHOTS"):
                shot = b.call("Page.captureScreenshot")["data"]
                Path(os.environ["QDA_SHOTS"], f"export-{width}.png").write_bytes(base64.b64decode(shot))
        for link, kind in (("export-passages", "csv"), ("export-codebook-csv", "csv"),
                           ("export-codebook-md", "md"), ("export-archive", "zip")):
            self.assertEqual(b.js(f"{fetch}('{link}')"), [200, kind, True], link)
        b.js("""(() => { const s = document.getElementById('export-document');
            s.value = 'alpha.md'; s.dispatchEvent(new Event('change'));
            document.getElementById('export-people').click(); document.getElementById('export-audio').click(); })()""")
        self.assertTrue(b.js("document.getElementById('export-passages').href.endsWith('passages?name=alpha.md&people=0')"))
        self.assertTrue(b.js("document.getElementById('export-archive').href.endsWith('archive?audio=1')"))
        b.js("document.getElementById('export-close').click()")
        self.assertFalse(b.js("document.getElementById('export-dialog').open"))
        # A code's own passages.
        b.call("Emulation.setDeviceMetricsOverride", width=1200, height=844, deviceScaleFactor=1, mobile=False)
        b.go(f"http://localhost:{server.port}/")
        b.wait_for("!!document.querySelector('#code-list [data-code-id=\"code-root1\"] .code-name')")
        b.js("document.querySelector('#code-list [data-code-id=\"code-root1\"] .code-name').click()")
        b.wait_for("document.querySelector('.passage-export')?.href.endsWith('passages?codeId=code-root1')")
        self.assertEqual(b.js("""(() => {
            const a = document.querySelector('.passage-export'), shown = getComputedStyle(a).display;
            a.hidden = true;
            const hidden = getComputedStyle(a).display;
            a.hidden = false;
            return [shown, hidden];
        })()"""), ["inline-block", "none"])
        if os.environ.get("QDA_SHOTS"):
            shot = b.call("Page.captureScreenshot")["data"]
            Path(os.environ["QDA_SHOTS"], "export-code.png").write_bytes(base64.b64decode(shot))

    @unittest.skipUnless(shutil.which("pdftotext"), "Poppler unavailable")
    def test_nested_pdf(self):
        from test_documents import sample_pdf
        b = self.browser
        project = support.fixture_project(support.temp_dir(self))
        (project.md_dir / "existing.pdf").write_bytes(sample_pdf())
        server = support.local_server(self, project)
        b.go(f"http://localhost:{server.port}/")
        b.wait_for("!!document.querySelector('.import-pdf')")
        b.js("document.querySelector('.import-pdf').click()")
        b.wait_for("location.search.includes('file=existing.md')")
        b.js("document.getElementById('upload-folder').value = 'Visits/Week 1'")
        pdf = support.temp_dir(self) / "alpha.pdf"
        pdf.write_bytes(sample_pdf())
        doc = b.call("DOM.getDocument")["root"]["nodeId"]
        node = b.call("DOM.querySelector", nodeId=doc, selector="#upload-input")["nodeId"]
        b.call("DOM.setFileInputFiles", nodeId=node, files=[str(pdf)])
        b.wait_for("new URL(location.href).searchParams.get('file') === 'Visits/Week 1/alpha.md'")
        self.assertEqual(b.js("document.querySelector('details details .active a').download"), "alpha.pdf")
        b.js("document.querySelector('#file-list summary').click()")
        b.js("document.querySelector('#file-list > .file-item').click()")
        b.wait_for("document.querySelector('#text-display .coded') !== null")
        self.assertFalse(b.js("document.querySelector('#file-list details').open"))
        b.js("document.querySelector('#file-list summary').click()")
        b.js("document.querySelector('#file-list details .file-item').click()")
        b.wait_for("document.getElementById('text-display').textContent.includes('Digital interview')")

    def test_document_editor(self):
        b = self.browser
        env = support.hosted_setup(self)
        root = env["alpha"].md_dir
        (root / "notes.md").write_text("Old text")
        (root / "notes.pdf").write_bytes(b"%PDF-original")
        host = f"localhost:{env['server'].port}"
        origin = f"http://{host}"
        env["app"].public_origin = origin
        env["app"].allowed_hosts = frozenset({host})
        b.go(f"{origin}/login?next=" + urllib.parse.quote("/p/alpha/?file=notes.md"))
        b.js(f"""(() => {{ const f = document.getElementById('login-form');
            f.email.value = 'carol@example.edu';
            f.password.value = {json.dumps(env['passwords']['carol@example.edu'])};
            f.requestSubmit(); }})()""")
        b.wait_for("document.getElementById('offline-status')?.hidden === false")
        b.wait_for("!document.getElementById('clean-ocr-btn').hidden")
        b.js("document.getElementById('edit-text-btn').click()")
        field = "document.querySelector('#inline-editor textarea')"
        b.wait_for(f"{field}.value === 'Old text' && document.activeElement === {field}")
        self.assertFalse(b.js("document.querySelector('dialog').open"))
        b.js(f"{field}.value = 'New text'; {field}.dispatchEvent(new Event('input'))")
        b.js("document.getElementById('inline-save').click()")
        b.wait_for("document.getElementById('text-display').textContent.includes('New text') && document.getElementById('inline-editor').hidden")
        self.assertEqual((root / "notes.md").read_text(), "New text")

        ready = threading.Event()

        def slow_preview(*args, **kwargs):
            ready.wait(10)
            return "## Page 1\n\nClean text", [1]

        field = "document.querySelector('#text-editor textarea')"
        progress = "document.getElementById('ocr-progress')"
        with mock.patch("qda_pdf.extract", side_effect=slow_preview) as extract:
            for action in ("cancel", "save"):
                ready.clear()
                self.assertFalse(b.js("document.getElementById('clean-ocr-btn').hidden"))
                b.js("document.getElementById('clean-ocr-btn').click()")
                b.wait_for(f"!{progress}.hidden && document.getElementById('ocr-elapsed').textContent !== '0:00'")
                ready.set()
                b.wait_for(f"{field}.value.includes('Clean text')")
                self.assertTrue(b.js(f"{progress}.hidden"))
                self.assertEqual((root / "notes.md").read_text(), "New text")
                b.js(f"document.getElementById('editor-{action}').click()")
                b.wait_for("!document.getElementById('text-editor').open")
            extract.assert_called_with(b"%PDF-original", force_ocr=True)
        self.assertTrue(b.js("document.getElementById('clean-ocr-btn').hidden"))
        b.go(f"{origin}/p/alpha/?file=notes.md")
        b.wait_for("document.getElementById('edit-text-btn')?.hidden === false")
        self.assertTrue(b.js("document.getElementById('clean-ocr-btn').hidden"))
        self.assertIn("Clean text", (root / "notes.md").read_text())
        self.assertEqual((root / "notes.pdf").read_bytes(), b"%PDF-original")
        self.assertIn("Clean text", b.js("""import('/static/offline-store.js')
            .then(module => module.offlineFile('carol@example.edu', 'alpha', 'notes.md'))
            .then(record => record.snapshot.content)"""))
        b.js("document.querySelector('.file-item:not(.active)').click()")
        b.wait_for("!document.getElementById('verify-btn').hidden")
        self.assertTrue(b.js("document.getElementById('edit-text-btn').hidden"))

    def test_inline_editor_keeps_reading_place(self):
        b = self.browser
        project = support.fixture_project(support.temp_dir(self))
        path = project.md_dir / "notes.md"
        # Markdown links and page headings put the source and the rendered
        # paragraph at very different scroll offsets.
        source = "".join(f"## Page {i}\n\nPassage {i} with **bold** and [links](https://example.org/).\n\n"
                         for i in range(1, 81))
        path.write_text(source)
        server = support.local_server(self, project)
        b.go(f"http://localhost:{server.port}/?file=notes.md")
        b.wait_for("document.querySelectorAll('#text-display p').length === 80")
        b.js("""window.reader = document.getElementById('main');
            window.field = document.querySelector('#inline-editor textarea');
            window.paragraph = () => document.querySelectorAll('#text-display p')[39];
            reader.scrollTop += paragraph().getBoundingClientRect().top -
                document.getElementById('file-bar').getBoundingClientRect().bottom - 8;""")
        original = b.js("reader.scrollTop")
        point = b.js("""(() => {
            const {left, top} = paragraph().getBoundingClientRect();
            return {x: left + 1, y: top + 14};
        })()""")
        for action in ("cancel", "save"):
            b.js("document.getElementById('edit-text-btn').click()")
            b.wait_for("document.activeElement === field")
            self.assertFalse(b.js("!!document.querySelector('dialog[open]')"))
            self.assertTrue(b.js("field.scrollHeight <= field.clientHeight + 1 && field.scrollTop === 0"))
            self.assertEqual(b.js("field.selectionStart"), source.index("Passage 40"))
            # Click where the paragraph was before entering edit mode.
            for kind in ("mousePressed", "mouseReleased"):
                b.call("Input.dispatchMouseEvent", type=kind, button="left", clickCount=1, **point)
            b.call("Input.insertText", text="Revised ")
            self.assertTrue(b.js("field.value.includes('Revised Passage 40')"))
            b.js(f"document.getElementById('inline-{action}').click()")
            b.wait_for("document.getElementById('inline-editor').hidden")
            self.assertAlmostEqual(b.js("reader.scrollTop"), original, delta=1)
            expected = source if action == "cancel" else source.replace("Passage 40", "Revised Passage 40")
            self.assertEqual(path.read_text(), expected)
            self.assertTrue(b.js("!!paragraph().querySelector('strong') && !document.getElementById('sidebar').inert"))

        # Scrolling on before saving should not snap back to an offscreen caret.
        b.js("document.getElementById('edit-text-btn').click()")
        b.wait_for("document.activeElement === field")
        b.call("Input.insertText", text="Another edit. ")
        b.js("reader.scrollTop = reader.scrollHeight")
        b.call("Input.dispatchKeyEvent", type="rawKeyDown", key="s", code="KeyS", modifiers=2)
        b.call("Input.dispatchKeyEvent", type="keyUp", key="s", code="KeyS")
        b.wait_for("document.getElementById('inline-editor').hidden")
        self.assertTrue(b.js("document.querySelector('#text-display p:last-child').getBoundingClientRect().top < innerHeight"))
        self.assertIn("Another edit. ", path.read_text())

    def test_phone_edits_from_the_more_button(self):
        b = self.browser
        project = support.fixture_project(support.temp_dir(self))
        (project.md_dir / "alpha.tx.json").unlink()
        server = support.local_server(self, project)
        b.call("Emulation.setDeviceMetricsOverride", width=390, height=844, deviceScaleFactor=1, mobile=True)
        self.addCleanup(b.call, "Emulation.clearDeviceMetricsOverride")
        b.go(f"http://localhost:{server.port}/?file=alpha.md")
        b.wait_for("!!document.querySelector('#text-display .coded')")
        self.press("#more-btn")
        self.assertEqual(b.js("[...document.querySelectorAll('#file-actions .action-list button')].map(x => x.textContent)"),
                         ["Edit", "Reading settings"])
        self.press("#file-actions .action-list button")
        b.wait_for("document.activeElement === document.querySelector('#inline-editor textarea')")
        # Only the title, Cancel and Save changes are left in the bar.
        self.assertEqual(b.js("""[...document.querySelector('#file-bar-inner').children]
            .filter(x => x.getClientRects().length).map(x => x.id)"""), ["file-bar-name", "inline-cancel", "inline-save"])
        self.press("#inline-cancel")
        b.wait_for("document.getElementById('inline-editor').hidden && document.activeElement.id === 'more-btn'")

    def test_inline_editor_protects_coded_passages(self):
        b = self.browser
        project = support.fixture_project(support.temp_dir(self))
        (project.md_dir / "alpha.tx.json").unlink()
        path = project.md_dir / "alpha.md"
        original = path.read_text()
        server = support.local_server(self, project)
        b.go(f"http://localhost:{server.port}/?file=alpha.md")
        b.wait_for("!!document.querySelector('#text-display .coded')")
        b.js("document.getElementById('edit-text-btn').click()")
        b.wait_for("document.activeElement === document.querySelector('#inline-editor textarea')")
        b.js("""window.field = document.activeElement;
            const start = field.value.indexOf('simulator');
            field.setSelectionRange(start, start + 'simulator'.length)""")
        b.call("Input.insertText", text="device")
        self.expected.add((409, "/api/edit-text?name=alpha.md"))
        b.js("document.getElementById('inline-save').click()")
        b.wait_for("document.getElementById('inline-message').textContent.includes('coded passage')")
        self.assertTrue(b.js("field.value.includes('device') && !field.readOnly && field.clientHeight > 0"))
        self.assertEqual(path.read_text(), original)
        self.send_key("Escape", "Escape", 27)
        b.wait_for("document.getElementById('inline-editor').hidden")
        self.assertIn("simulator", b.js("document.querySelector('#text-display .coded').textContent"))

    @unittest.skipUnless(shutil.which("pdftoppm"), "Poppler unavailable")
    def test_document_figures(self):
        from test_documents import sample_pdf
        b = self.browser
        project = support.fixture_project(support.temp_dir(self))
        folder = project.md_dir / "Book"
        folder.mkdir()
        # Page two is black in the requested crop. The same area on page one is white.
        (folder / "chapter.pdf").write_bytes(
            sample_pdf(bytes(600 * 300)).replace(b"600 300]", b"600 600]"))
        caption = "FIGURE 1.2 Golf experiment"
        source = ("## Page 1\n\n![White](page_1096_1342_410_180.png)\n\n"
                  "## Page 2\n\n![Golf experiment]\n(page_1096_1342_410_180.png)\n" + caption +
                  "\n\n![Local](./plot%20copy.png)\n\n![Remote](https://example.org/test.png)\n\n"
                  "![Outside](../outside.png)\n\n`![Literal](literal.png)`\n")
        (folder / "chapter.md").write_text(source)
        start = source.index(caption)
        (folder / "chapter.annot.json").write_text(json.dumps([
            {"id": "note", "codeId": "code-root1", "text": caption,
             "start": start, "end": start + len(caption)}
        ]))
        (folder / "plot copy.png").write_bytes(subprocess.check_output(
            ["pdftoppm", "-singlefile", "-png", "-scale-to", "50", "-"], input=sample_pdf()))
        # Return a corrected crop wider than the placeholder in the Markdown.
        def detect(config, page, *, references):
            self.assertFalse(references)
            # The second page has a solid black lower half. Exercise the
            # original coordinate fallback for that page.
            if bytes(1024) in page.read_bytes():
                return []
            (page.parent / "0.png").write_bytes(subprocess.check_output(
                ["pdftoppm", "-singlefile", "-png", "-scale-to", "470", "-"],
                input=sample_pdf()))
            return [(0, 0, 470, 235)]

        server = support.local_server(self, project)
        with mock.patch("qda_layout.detector", return_value=("python", "model")), \
                mock.patch("qda_layout.detect", side_effect=detect):
            b.go(f"http://localhost:{server.port}/?file=Book%2Fchapter.md")
            b.wait_for("document.querySelectorAll('#text-display img').length === 3")
            b.wait_for("[...document.images].every(img => img.complete && img.naturalWidth)")
        self.assertEqual(b.js("""Array.from(document.querySelectorAll('#text-display img'), img =>
            [img.alt, img.naturalWidth, img.naturalHeight])"""),
                         [["White", 470, 235], ["Golf experiment", 410, 180], ["Local", 50, 25]])
        self.assertEqual(b.js("document.querySelector('#text-display img').getAttribute('width')"), "470")
        self.assertEqual(b.js("""Array.from(document.querySelectorAll('#text-display img'), img => {
            const ctx = document.createElement('canvas').getContext('2d');
            ctx.drawImage(img, 0, 0);
            return ctx.getImageData(0, 0, 1, 1).data[0];
        }).slice(0, 2)"""), [255, 0])
        self.assertEqual(b.js("document.querySelector('#text-display .coded').textContent"), caption)
        text = b.js("document.getElementById('text-display').textContent")
        self.assertNotIn("page_1096", text)
        self.assertIn("Remote", text)
        self.assertIn("Outside", text)
        self.assertIn("![Literal](literal.png)", text)
        b.js("""window.firstFigure = document.querySelector('#text-display img');
            import('/static/render.js').then(module => module.renderText())""")
        self.assertTrue(b.js("firstFigure === document.querySelector('#text-display img')"))
        b.js("document.getElementById('edit-text-btn').click()")
        b.wait_for("!document.getElementById('inline-editor').hidden")
        self.assertEqual(b.js("document.querySelector('#inline-editor textarea').value"), source)
        b.js("document.getElementById('inline-cancel').click()")

    @unittest.skipUnless(shutil.which("pdftoppm"), "Poppler unavailable")
    def test_pdf_captions_without_image_links(self):
        from test_documents import sample_pdf
        b = self.browser
        project = support.fixture_project(support.temp_dir(self))
        source = ("## Page 5\n\nFIGURE 1.3\nDriver and beverage\n\n■ FIGURE 1.4 Driver and ball\n\n"
                  "Figure 1.5 shows the scores.\n\n`FIGURE 1.6`\n\n## Page 6\n\nFIGURE 1.5 Scores\n\n"
                  "## Page 7\n\nFigure 1.7 illustrates a full design.\n\nCompare Figure 1.7 with Figure 1.8."
                  "\n\nSee Figure 1.9 on the next page.")
        (project.md_dir / "chapter.md").write_text(source)
        (project.md_dir / "chapter.pdf").write_bytes(sample_pdf())
        label = "Driver and beverage"
        start = source.index(label)
        (project.md_dir / "chapter.annot.json").write_text(json.dumps([
            {"id": "note", "codeId": "code-root1", "text": label,
             "start": start, "end": start + len(label)}
        ]))

        def png(width):
            return subprocess.check_output(
                ["pdftoppm", "-singlefile", "-png", "-scale-to", str(width), "-"], input=sample_pdf())

        crops = [((848, 223, 1279, 601), png(100)), ((331, 230, 709, 586), png(80))]
        server = support.local_server(self, project)

        def reference(pdf, page, number):
            self.assertEqual(page, "7")
            return {"1.7": crops[0][1], "1.8": crops[1][1]}.get(number)

        with mock.patch("qda_pdf._detected_figures", return_value=crops), \
                mock.patch("qda_pdf.referenced_figure", side_effect=reference) as referenced:
            b.go(f"http://localhost:{server.port}/?file=chapter.md")
            b.wait_for("""document.querySelectorAll('#text-display img').length === 4
                && [...document.images].every(img => img.complete && img.naturalWidth)""")
            self.assertEqual(referenced.call_count, 3)
            self.assertEqual(b.js("""Array.from(document.querySelectorAll('#text-display [data-reference] img'),
                img => [img.alt, img.parentNode.nextElementSibling.textContent])"""),
                             [["Figure 1.7", "Figure 1.7 illustrates a full design."],
                              ["Figure 1.8", "Compare Figure 1.7 with Figure 1.8."]])
            self.assertEqual(b.js("""Array.from(document.querySelectorAll('#text-display p img'),
                img => [img.naturalWidth, img.parentNode.textContent])"""),
                             [[80, "FIGURE 1.3\nDriver and beverage"], [100, "■ FIGURE 1.4 Driver and ball"]])
            self.assertEqual(b.js("document.querySelector('#text-display .coded').textContent"), label)
            self.assertIn("FIGURE 1.5 Scores", b.js("document.getElementById('text-display').textContent"))
            b.js("""window.firstFigure = document.querySelector('#text-display img');
                import('/static/render.js').then(module => module.renderText())""")
            self.assertTrue(b.js("firstFigure === document.querySelector('#text-display img')"))
            b.js("document.getElementById('edit-text-btn').click()")
            b.wait_for("!document.getElementById('inline-editor').hidden")
            self.assertEqual(b.js("document.querySelector('#inline-editor textarea').value"), source)
            b.js("document.getElementById('inline-cancel').click()")

    def test_ocr_tables(self):
        b = self.browser
        project = support.fixture_project(support.temp_dir(self))
        source = ("# Appendix\n\n<table onclick='alert(1)'>\n  <tr><th>8 USC</th><th>INA</th></tr>\n"
                  "  <tr><td><i>1101</i></td><td><ul><li><b>101</b></li></ul></td></tr>\n"
                  "  <tr><td colspan=\"2\">A &amp; B<br><img src=x></td></tr>\n</table>\n\n"
                  "## Next\n\n<table><tbody><tr><td>1204</td><td></td></tr></tbody></table>\n\n"
                  "```\n<table><tr><td>Example</td></tr></table>\n```\n")
        (project.md_dir / "alpha.tx.json").unlink()
        (project.md_dir / "alpha.md").write_text(source, encoding="utf-8")
        start = source.index("1101")
        (project.md_dir / "alpha.annot.json").write_text(json.dumps([
            {"id": "ann-1", "codeId": "code-root1", "text": "1101", "start": start, "end": start + 4}
        ]))
        server = support.local_server(self, project)
        b.go(f"http://localhost:{server.port}/?file=alpha.md")
        b.wait_for("document.querySelectorAll('#text-display table').length === 2")
        self.assertEqual(b.js("document.querySelector('td i .coded').textContent"), "1101")
        self.assertEqual(b.js("Array.from(document.querySelectorAll('#text-display th'), t => t.textContent)"),
                         ["8 USC", "INA"])
        self.assertEqual(b.js("document.querySelector('td ul li b').textContent"), "101")
        self.assertEqual(b.js("document.querySelector('td[colspan]').textContent"), "A & B<img src=x>")
        self.assertFalse(b.js("!!document.querySelector('#text-display :is([onclick], img)')"))
        self.assertIn("<table>", b.js("document.querySelector('#text-display pre').textContent"))
        offsets = b.js("""import('/static/transcript-text.js').then(({createTranscriptText}) => {
            const root = document.createElement('div');
            const transcript = createTranscriptText(root);
            transcript.render(%s, []);
            const cell = root.querySelectorAll('table')[1].querySelector('td').firstChild;
            const entity = root.querySelector('[colspan]').childNodes[1];
            return [transcript.offsetAt(cell, 2, 'start'), transcript.offsetAt(entity, 1, 'end')];
        })""" % json.dumps(source))
        self.assertEqual(offsets, [source.index("1204") + 2, source.index("&amp;") + 5])

    def test_markdown_transcript_coding(self):
        b = self.browser
        project = support.fixture_project(support.temp_dir(self))
        source = ("# Interview\n\n**Speaker:** The **first** and *second* idea.\n\n"
                  "- List item\n\n`Inline code` and [a link](https://example.org/).\n\n"
                  "An &amp; entity and <b>bold <i>text</i></b>. <script>ignored</script>\n")
        (project.md_dir / "alpha.tx.json").unlink()
        (project.md_dir / "alpha.md").write_text(source, encoding="utf-8")
        path = project.md_dir / "alpha.annot.json"
        saved_text = "first** and *second"
        start = source.index(saved_text)
        end = start + len(saved_text)
        path.write_text(json.dumps([{"id": "ann-1", "codeId": "code-root1", "text": saved_text,
                                    "start": start, "end": end}]), encoding="utf-8")
        server = support.local_server(self, project)
        b.go(f"http://localhost:{server.port}/?file=alpha.md")
        b.wait_for("document.querySelector('#text-display h1')?.textContent === 'Interview'")
        self.assertEqual(b.js("""Array.from(document.querySelectorAll(
            '#text-display strong, #text-display em, #text-display li, #text-display code, #text-display a'
            ), el => el.textContent)"""),
                         ["Speaker:", "first", "second", "List item", "Inline code", "a link"])
        self.assertTrue(b.js("getComputedStyle(document.querySelector('#text-display strong')).fontWeight >= 600"))
        self.assertEqual(b.js("getComputedStyle(document.querySelector('#text-display b i')).fontStyle"), "italic")
        self.assertTrue(b.js("document.querySelector('#text-display').textContent.includes('An & entity and bold text. <script>ignored</script>')"))
        self.assertEqual(b.js("Array.from(document.querySelectorAll('#text-display .coded'), el => el.textContent)"),
                         ["first", " and ", "second"])

        # The passage list shows and searches the words, not the Markdown.
        b.js("""(() => {
            document.querySelector('#code-list button.code-count').click();
            const search = document.querySelector('.passages-search');
            search.value = 'first and second';
            search.dispatchEvent(new Event('input'));
        })()""")
        self.assertEqual(b.js("document.querySelector('.passages-item mark').textContent"), "first and second")
        b.js("document.getElementById('passages-menu').open = false")

        # Resize through the closing emphasis marker using the visible text.
        b.js("document.querySelector('#text-display .coded').click()")
        b.js("document.querySelector('#annotation-card .annotation-adjust').click()")
        b.wait_for("!document.getElementById('annotation-resize').hidden")
        self.send_key("ArrowRight", "ArrowRight", 39)
        b.js("document.querySelector('.annotation-resize-save').click()")
        b.wait_for("document.getElementById('save-status').textContent === 'saved'")
        [annotation] = json.loads(path.read_text())
        self.assertEqual((annotation["start"], annotation["end"], annotation["text"]),
                         (start, end + 2, saved_text + "* "))

        # A selection whose endpoints are elements still saves source offsets.
        b.js("""(() => {
            const display = document.querySelector('#text-display');
            const range = document.createRange();
            range.setStart(display.querySelectorAll('strong')[1], 0);
            const italic = display.querySelector('em');
            range.setEnd(italic, italic.childNodes.length);
            const selection = window.getSelection();
            selection.removeAllRanges();
            selection.addRange(range);
            display.dispatchEvent(new MouseEvent('mouseup', {bubbles: true}));
        })()""")
        b.wait_for("!document.getElementById('popover').hidden")
        # Apply the suggested existing code through its normal input handler.
        b.js("""(() => {
            const input = document.getElementById('code-input');
            input.value = 'Tools';
            input.dispatchEvent(new Event('input', {bubbles: true}));
            document.getElementById('code-save').click();
        })()""")
        deadline = time.monotonic() + 8
        while len(annotations := json.loads(path.read_text())) < 2 and time.monotonic() < deadline:
            b.drain(0.2)
        self.assertEqual(len(annotations), 2)
        self.assertEqual((annotations[-1]["start"], annotations[-1]["end"], annotations[-1]["text"]),
                         (start, end, saved_text))

    def test_equation_parts(self):
        """Part of an equation selects, codes and highlights as whole TeX: a
        symbol, a script, a fraction or a run of neighbours, never TeX cut in
        two. On a phone a tap picks a symbol and each further tap widens it."""
        b = self.browser
        project = support.fixture_project(support.temp_dir(self))
        source = ("Replication:\n\n\\[\n\\sigma_{\\overline{y}}^2 = \\frac{\\sigma^2}{n}\n\\]\n\n"
                  "With \\( y_1 = 145 \\) and \\( \\left( a + b \\right) \\) here.\n")
        (project.md_dir / "alpha.tx.json").unlink()
        (project.md_dir / "alpha.md").write_text(source, encoding="utf-8")
        path = project.md_dir / "alpha.annot.json"
        numerator = source.index("{\\sigma^2}")
        path.write_text(json.dumps([{"id": "ann-1", "codeId": "code-root1", "text": "{\\sigma^2}",
                                     "start": numerator, "end": numerator + len("{\\sigma^2}")}]),
                        encoding="utf-8")
        server = support.local_server(self, project)
        b.go(f"http://localhost:{server.port}/?file=alpha.md")
        b.wait_for("document.querySelectorAll('#text-display [data-math]').length === 3")

        # Coding on part of a formula marks that part, not the formula.
        self.assertEqual(b.js("document.querySelector('#text-display msup.coded')?.dataset.ids"), "ann-1")
        self.assertIsNone(b.js("document.querySelector('#text-display .coded > [data-math]')"))

        def select(script):
            b.js(f"""(() => {{
                const display = document.querySelector('#text-display');
                const math = [...display.querySelectorAll('[data-math]')];
                const text = (element, at = 0) => [element.firstChild, at];
                const selection = window.getSelection();
                selection.setBaseAndExtent(...{script});
            }})()""")

        def code_selection(script=None, clicks=None):
            """Select with a mouse, code it, and return the saved span's text:
            a selection set in script, or `clicks` quick clicks on (selector, n)."""
            count = len(json.loads(path.read_text()))
            if clicks:
                selector, n = clicks
                point = b.js(f"""(() => {{ const r = document.querySelector({json.dumps(selector)}).getBoundingClientRect();
                    return {{x: r.left + r.width / 2, y: r.top + r.height / 2}}; }})()""")
                b.call("Input.dispatchMouseEvent", type="mouseMoved", **point)
                for detail in range(1, n + 1):
                    for kind in ("mousePressed", "mouseReleased"):
                        b.call("Input.dispatchMouseEvent", type=kind, button="left", clickCount=detail, **point)
            else:
                select(script)
                b.js("document.querySelector('#text-display').dispatchEvent(new MouseEvent('mouseup', {bubbles: true}))")
            b.wait_for("!document.getElementById('popover').hidden")
            self.assertEqual(b.js("document.getElementById('code-input').value"), "")
            b.js("""(() => {
                const input = document.getElementById('code-input');
                input.value = 'Tools';
                input.dispatchEvent(new Event('input', {bubbles: true}));
                document.getElementById('code-save').click();
            })()""")
            deadline = time.monotonic() + 8
            while len(annotations := json.loads(path.read_text())) == count and time.monotonic() < deadline:
                b.drain(0.2)
            self.assertEqual(len(annotations), count + 1)
            return annotations[-1]["text"]

        # From the numerator's σ to the denominator: the whole fraction.
        self.assertEqual(code_selection("""[...text(math[0].querySelector('mfrac mi')),
            ...text(math[0].querySelector('mfrac').lastElementChild, 1)]"""), "\\frac{\\sigma^2}{n}")
        b.wait_for("document.querySelector('#text-display mfrac.coded') !== null")
        # Neighbours in a row stay a run: y₁ and the equals sign.
        self.assertEqual(code_selection("""[...text(math[1].querySelector('mi')),
            ...text(math[1].querySelector('mo'), 1)]"""), "y_1 =")
        # Inside \\left( \\right), the terms without the brackets. A bracket
        # brings in all of it, here the formula's whole content: the formula.
        self.assertEqual(code_selection("""[...text(math[2].querySelectorAll('mi')[0]),
            ...text(math[2].querySelectorAll('mi')[1], 1)]"""), "a + b")
        self.assertEqual(code_selection("""[...text(math[2].querySelector('mo[fence]')),
            ...text(math[2].querySelector('mo:not([fence])'), 1)]"""), "\\( \\left( a + b \\right) \\)")
        # From the text before into a formula: all of the formula, delimiters too.
        self.assertEqual(code_selection("""[math[1].previousSibling, 0,
            ...text(math[1].querySelector('mi'), 1)]"""), "With \\( y_1 = 145 \\)")
        # Browsers find no words in MathML: a double click picks the symbol,
        # and a third quick click widens it, here to the whole formula.
        self.assertEqual(code_selection(clicks=("#text-display [data-math=inline] semantics > mrow > mn:last-child", 2)), "145")
        self.assertEqual(code_selection(clicks=("#text-display [data-math=inline] semantics > mrow > mn:last-child", 3)),
                         "\\( y_1 = 145 \\)")
        # A coded part's card opens on a click, as on text.
        b.js("document.querySelector('#text-display mfrac.coded').dispatchEvent(new MouseEvent('click', {bubbles: true}))")
        b.wait_for("!document.getElementById('annotation-card').hidden")
        b.js("document.body.dispatchEvent(new MouseEvent('mousedown', {bubbles: true}))")
        b.wait_for("document.getElementById('annotation-card').hidden")

        # On a phone: a tap selects a symbol, taps widen it, and the bar codes it.
        b.call("Emulation.setDeviceMetricsOverride", width=390, height=844, deviceScaleFactor=1, mobile=True)
        b.call("Emulation.setTouchEmulationEnabled", enabled=True, maxTouchPoints=5)
        self.addCleanup(b.call, "Emulation.clearDeviceMetricsOverride")
        self.addCleanup(b.call, "Emulation.setTouchEmulationEnabled", enabled=False)
        b.wait_for("innerWidth === 390")
        bar = "document.getElementById('selection-bar')"
        sigma = "#text-display msubsup > mi"
        b.js(f"document.querySelector({json.dumps(sigma)}).scrollIntoView({{block: 'center'}})", settle=0.2)
        widened = []
        for _ in range(4):
            self.tap(sigma)
            b.wait_for(f"!{bar}.hidden")
            b.drain(0.3)
            widened.append(b.js("document.getElementById('selection-bar-text').textContent"))
        formula = "\\[ \\sigma_{\\overline{y}}^2 = \\frac{\\sigma^2}{n} \\]"
        self.assertEqual(widened, [
            "“\\sigma” · tap again to widen",
            "“\\sigma_{\\overline{y}}^2” · tap again to widen",
            f"“{formula[:40].rstrip()}…”",
            "“\\sigma” · tap again to widen",
        ])
        self.assertTrue(b.js(f"""(() => {{ const range = window.getSelection().getRangeAt(0);
            const sigma = document.querySelector({json.dumps(sigma)});
            return range.startContainer === sigma.firstChild && range.endContainer === sigma.firstChild; }})()"""))
        count = len(json.loads(path.read_text()))
        self.tap("#selection-code-btn")
        b.wait_for("!document.getElementById('popover').hidden")
        self.assertEqual(b.js("document.getElementById('code-input').value"), "")
        b.js("""(() => {
            const input = document.getElementById('code-input');
            input.value = 'Tools';
            input.dispatchEvent(new Event('input', {bubbles: true}));
        })()""")
        self.tap("#code-save")
        deadline = time.monotonic() + 8
        while len(annotations := json.loads(path.read_text())) == count and time.monotonic() < deadline:
            b.drain(0.2)
        self.assertEqual(annotations[-1]["text"], "\\sigma")
        # A tap on coded math opens its card instead.
        b.wait_for("document.querySelector('#text-display msubsup > mi.coded') !== null")
        self.tap("#text-display mfrac.coded mi:last-child")
        b.wait_for("!document.getElementById('annotation-card').hidden")
        self.assertTrue(b.js(f"{bar}.hidden"))

    def tap(self, selector=None, point=None):
        """A finger tap. Chromium turns the touches into pointer events and a click.
        It lands on the first line box: a wrapped span's middle may be off its text."""
        b = self.browser
        if point is None:
            point = b.js(f"""(() => {{
                const r = document.querySelector({json.dumps(selector)}).getClientRects()[0];
                return {{x: r.left + r.width / 2, y: r.top + r.height / 2}};
            }})()""")
        b.call("Input.dispatchTouchEvent", type="touchStart", touchPoints=[point])
        b.call("Input.dispatchTouchEvent", type="touchEnd", touchPoints=[])
        b.drain(0.2)

    def test_adjust_passage_by_touch(self):
        """One adjustment moves every code on the passage, and a dragged handle
        lands on whole words even when the thumb stops partway through one."""
        b = self.browser
        project = support.fixture_project(support.temp_dir(self))
        md = project.md_dir
        text = (md / "alpha.md").read_text()
        codes = json.loads((md / "codes.json").read_text())
        codes += [dict(id=key, name=key, parentId=None, order=i) for i, key in enumerate(("two", "three"), 1)]
        (md / "codes.json").write_text(json.dumps(codes))

        def ann(key, code, quote):
            start = text.index(quote)
            return dict(id=key, codeId=code, text=quote, start=start, end=start + len(quote))
        # "around" repeats a code on the passage the small one will grow into.
        (md / "alpha.annot.json").write_text(json.dumps([
            ann("a", "code-root1", "simulator"), ann("b", "two", "simulator"), ann("c", "three", "simulator"),
            ann("around", "two", "with a simulator first.")]))
        server = support.local_server(self, project)
        note = support.Client(server).post("/api/notes?name=alpha.md", dict(
            ann("a", "", "simulator"), action="add", body="Which one?"))
        self.assertEqual(note.status, 200)
        b.call("Emulation.setDeviceMetricsOverride", width=390, height=844, deviceScaleFactor=1, mobile=True)
        b.call("Emulation.setTouchEmulationEnabled", enabled=True, maxTouchPoints=5)
        self.addCleanup(b.call, "Emulation.clearDeviceMetricsOverride")
        self.addCleanup(b.call, "Emulation.setTouchEmulationEnabled", enabled=False)
        b.go(f"http://localhost:{server.port}/?file=alpha.md")
        b.wait_for("document.querySelectorAll('#text-display .coded').length === 3")
        self.tap("#text-display .coded[data-ids~='a']")
        b.wait_for("!document.getElementById('annotation-card').hidden")
        self.assertEqual(b.js("document.querySelectorAll('#annotation-card .annotation-adjust').length"), 1)
        self.tap("#annotation-card .annotation-adjust")
        b.wait_for("!document.getElementById('annotation-resize').hidden")
        self.assertIn("3 codes", b.js("document.querySelector('.annotation-resize-bar strong').textContent"))

        def letter(word, index):
            """The left edge and middle of a letter on screen."""
            return b.js(f"""(() => {{
                const nodes = document.createTreeWalker(document.getElementById('text-display'), NodeFilter.SHOW_TEXT);
                let node;
                while ((node = nodes.nextNode()) && !node.data.includes({json.dumps(word)})) {{}}
                const range = document.createRange(), at = node.data.indexOf({json.dumps(word)}) + {index};
                range.setStart(node, at);
                range.setEnd(node, at + 1);
                const r = range.getBoundingClientRect();
                return {{x: r.left, y: r.top + r.height / 2}};
            }})()""")

        def drag(edge, to, lift=True):
            # Grab the handle's knob, off the text, and keep that distance.
            box = b.js(f"""(() => {{ const r = document.querySelector('.annotation-resize-{edge}').getBoundingClientRect();
                return {{x: r.left + r.width / 2, y: r.top + r.height / 2, h: r.height}}; }})()""")
            off = (box["h"] / 2 + 12) * (-1 if edge == "start" else 1)
            self.assertTrue(b.js(f"document.elementFromPoint({box['x']}, {box['y'] + off})"
                                 f".classList.contains('annotation-resize-{edge}')"), "the knob is not the handle")
            b.call("Input.dispatchTouchEvent", type="touchStart", touchPoints=[{"x": box["x"], "y": box["y"] + off}])
            for part in (0.5, 1):
                b.call("Input.dispatchTouchEvent", type="touchMove", touchPoints=[{
                    "x": box["x"] + (to["x"] - box["x"]) * part,
                    "y": box["y"] + (to["y"] - box["y"]) * part + off}])
            # Rest before lifting, as a thumb does: Chromium takes a lift at speed
            # for a fling, and drops the click of a tap that follows at once.
            b.drain(0.3)
            if lift:
                b.call("Input.dispatchTouchEvent", type="touchEnd", touchPoints=[])
                b.drain(0.1)

        ends = "+document.querySelector('.annotation-resize-end').getAttribute('aria-valuenow')"
        starts = "+document.querySelector('.annotation-resize-start').getAttribute('aria-valuenow')"
        end = text.index("simulator") + len("simulator")
        drag("end", letter("first.", 2))      # not far enough into the word
        self.assertEqual(b.js(ends), end)
        drag("end", letter("first.", 4), lift=False)
        self.assertEqual(b.js(ends), end + len(" first"))
        self.assertIn("simulator first”", b.js("document.querySelector('.annotation-resize-bar span').textContent"))
        b.call("Input.dispatchTouchEvent", type="touchEnd", touchPoints=[])
        b.drain(0.1)
        drag("end", {**letter("first.", 5), "x": 380})      # past the period takes it too
        self.assertEqual(b.js(ends), end + len(" first."))
        drag("start", letter("with a", 1))
        self.assertEqual(b.js(starts), text.index("with a simulator"))
        # The buttons stay put when the thumb lifts and the hint comes back.
        drag("end", {**letter("first.", 5), "x": 380}, lift=False)
        top = b.js("document.querySelector('.annotation-resize-save').getBoundingClientRect().top")
        b.call("Input.dispatchTouchEvent", type="touchEnd", touchPoints=[])
        b.drain(0.1)
        self.assertEqual(b.js("document.querySelector('.annotation-resize-save').getBoundingClientRect().top"), top)
        self.tap(".annotation-resize-save")
        b.wait_for("document.getElementById('save-status').textContent === 'saved'")
        quote = "with a simulator first."
        saved = json.loads((md / "alpha.annot.json").read_text())
        self.assertEqual({(a["id"], a["codeId"], a["text"]) for a in saved},
                         {("a", "code-root1", quote), ("b", "two", quote), ("c", "three", quote)})
        [kept] = json.loads((md / "alpha.notes.json").read_text())
        self.assertEqual(kept["text"], quote)

    def test_word_stops(self):
        """Where a dragged handle may land, across formatting, blocks and formulas."""
        b = self.browser
        project = support.fixture_project(support.temp_dir(self))
        b.go(f"http://localhost:{support.local_server(self, project).port}/")
        source = 'Say "well-known" **in**ter-lab, don\'t.\n\nNext $x^2$ end'
        result = b.js(f"""import('/static/transcript-text.js').then(({{createTranscriptText}}) => {{
            const box = document.createElement('div'), text = createTranscriptText(box);
            const source = {json.dumps(source)};
            text.render(source, [], () => document.createElement('span'), 'x.md');
            const all = edge => [...new Set([...source].flatMap((_, i) => Object.values(text.wordStops(i, edge))))]
                .filter(i => i !== null).sort((a, b) => a - b);
            const inside = source.indexOf('x^2');
            return JSON.stringify({{
                start: all('start').filter(i => i <= source.indexOf('$') || i > source.lastIndexOf('$')).map(i => source.slice(i, i + 4)),
                end: all('end').filter(i => i <= source.indexOf('$') || i > source.lastIndexOf('$')).map(i => source.slice(i - 4, i)),
                inside: text.wordStops(inside, 'start').before === inside}});
        }})""")
        result = json.loads(result)
        self.assertEqual(result["start"], ["Say ", '"wel', "well", "in**", "don'", "Next", "$x^2", "end"])
        self.assertEqual(result["end"], ["", "nown", 'own"', "-lab", "lab,", "on't", "n't.", "Next", "x^2$", " end"])
        self.assertTrue(result["inside"])

    def test_touch_coding(self):
        """Coding on a phone. iOS selects text with its own handles and sends no
        mouseup afterwards; here the selection is set in script, with no mouseup,
        which is what the page sees there. Emulation cannot reproduce the
        gestures themselves: those still need a real device."""
        b = self.browser
        project = support.fixture_project(support.temp_dir(self))
        server = support.local_server(self, project)
        b.call("Emulation.setDeviceMetricsOverride", width=390, height=844, deviceScaleFactor=1, mobile=True)
        b.call("Emulation.setTouchEmulationEnabled", enabled=True, maxTouchPoints=5)
        self.addCleanup(b.call, "Emulation.clearDeviceMetricsOverride")
        self.addCleanup(b.call, "Emulation.setTouchEmulationEnabled", enabled=False)
        b.go(f"http://localhost:{server.port}/")
        b.wait_for("document.querySelectorAll('.file-item').length === 1")

        # The sidebar waits off screen and the transcript has the full width.
        sidebar = "document.getElementById('sidebar')"
        self.assertEqual(b.js(f"getComputedStyle({sidebar}).visibility"), "hidden")
        self.tap("#sidebar-toggle")
        b.wait_for(f"{sidebar}.getBoundingClientRect().left === 0")
        self.assertEqual(b.js("document.getElementById('sidebar-toggle').getAttribute('aria-expanded')"), "true")
        self.tap(".file-item")
        b.wait_for("document.querySelectorAll('#text-display .coded').length === 1")
        self.assertFalse(b.js("document.body.classList.contains('sidebar-open')"))
        self.assertEqual(b.js("document.getElementById('main').getBoundingClientRect().width"), 390)
        # Fields are 16px, or iOS zooms the page into them.
        self.assertEqual(b.js("getComputedStyle(document.getElementById('code-input')).fontSize"), "16px")
        # The file bar is one row, its buttons as tall as the toggle beside it.
        self.assertTrue(b.js("""(() => {
            const rows = ['#sidebar-toggle', '#passages-menu summary', '#notes-menu summary', '#more-btn']
                .map(selector => document.querySelector(selector).getBoundingClientRect());
            return rows.every(r => r.top === rows[0].top && r.height === 44 && r.width === 44)
                && document.getElementById('file-bar-name').clientWidth > 150
                && rows.at(-1).right <= innerWidth
                && document.getElementById('file-bar').getBoundingClientRect().height < 56;
        })()"""), "the file bar wraps on a phone")
        # No theme gives the toggle its box back, and the note count is legible.
        for theme in ("warm", "dark", "light"):
            b.js(f"""(() => {{ const select = document.getElementById('reading-theme');
                select.value = '{theme}'; select.dispatchEvent(new Event('change')); }})()""")
            self.assertEqual(b.js("getComputedStyle(document.getElementById('sidebar-toggle')).backgroundColor"),
                             "rgba(0, 0, 0, 0)", theme)
            self.assertEqual(b.js("""(() => {
                const count = document.getElementById('notes-count'), was = count.textContent;
                count.textContent = '2';
                const same = getComputedStyle(count).color === getComputedStyle(document.getElementById('main')).backgroundColor;
                count.textContent = was;
                return same; })()"""), True, theme)
        # The rest is behind the ⋯ button.
        for selector in ("#verify-btn", "#edit-text-btn", "#clean-ocr-btn", "#reading-settings summary"):
            self.assertEqual(b.js(f"document.querySelector('{selector}').getClientRects().length"), 0, selector)
        sheet = "document.getElementById('file-actions')"
        items = "[...document.querySelectorAll('#file-actions .action-list button')]"
        self.tap("#more-btn")
        b.wait_for(f"{sheet}.open")
        self.assertEqual(b.js(f"{sheet}.querySelector('h2').textContent"), "alpha.md")
        self.assertEqual(b.js(f"{items}.map(x => x.textContent)"), ["Verify against audio", "Reading settings"])
        self.tap("#file-actions .action-list button:last-child")
        b.wait_for(f"!{sheet}.open && document.getElementById('reading-settings').open")
        self.assertTrue(b.js("""(() => {
            const r = document.querySelector('.reading-panel').getBoundingClientRect();
            return r.width > 250 && r.left >= 0 && r.right <= innerWidth && r.bottom <= innerHeight;
        })()"""), "the reading settings do not fit a phone")
        self.send_key("Escape", "Escape", 27)
        b.wait_for("!document.getElementById('reading-settings').open && document.activeElement.id === 'more-btn'")

        # One tap on a coded passage pins its card; a tap on blank space closes it.
        card = "document.getElementById('annotation-card')"
        self.tap("#text-display .coded")
        b.wait_for(f"!{card}.hidden && {card}.classList.contains('is-pinned')")
        self.tap(point={"x": 195, "y": 800})
        b.wait_for(f"{card}.hidden")

        # Record what reaches the clipboard, once the browser has accepted it.
        # Headless Chromium refuses clipboard writes unless they are granted.
        b.call("Browser.grantPermissions", permissions=["clipboardSanitizedWrite"])
        self.addCleanup(b.call, "Browser.resetPermissions")
        b.js("""(() => {
            const write = navigator.clipboard.writeText.bind(navigator.clipboard);
            window.copied = [];
            navigator.clipboard.writeText = text => write(text).then(() => { window.copied.push(text); });
        })()""")

        # A selection with no mouseup offers the bar, not the popover.
        b.js("""(() => {
            const nodes = document.createTreeWalker(document.querySelector('#text-display'), NodeFilter.SHOW_TEXT);
            const phrase = 'Tell me more about that.';
            let node;
            while ((node = nodes.nextNode()) && !node.textContent.includes(phrase)) {}
            const start = node.textContent.indexOf(phrase);
            window.getSelection().setBaseAndExtent(node, start, node, start + phrase.length);
        })()""")
        bar = "document.getElementById('selection-bar')"
        b.wait_for(f"!{bar}.hidden")
        self.assertIn("Tell me more about that.", b.js(f"{bar}.textContent"))
        self.assertTrue(b.js("document.getElementById('popover').hidden"))
        self.assertTrue(b.js(f"""(() => {{ const r = {bar}.getBoundingClientRect();
            return r.left >= 0 && r.right <= innerWidth && r.bottom <= innerHeight; }})()"""))

        # The bar opens the popover as a sheet along the bottom, focused for typing.
        self.tap("#selection-code-btn")
        b.wait_for("!document.getElementById('popover').hidden")
        self.assertTrue(b.js(f"{bar}.hidden"))
        self.assertEqual(b.js("document.activeElement.id"), "code-input")
        b.wait_for("window.copied.at(-1) === 'Tell me more about that.'")
        # It waits a second above where a keyboard would be; none opens here.
        b.wait_for("""(() => { const popover = document.getElementById('popover');
            const r = popover.getBoundingClientRect();
            return popover.classList.contains('is-sheet') && r.width === innerWidth - 16
                && Math.abs(r.bottom - (visualViewport.height - 8)) < 1; })()""")
        # Tapping › opens a code; the keyboard stays up for a name to add inside it.
        self.tap('.suggestion-item[data-code-id="code-root1"] .suggestion-open')
        b.wait_for("!document.getElementById('code-scope').hidden")
        self.assertEqual(b.js("document.activeElement.id"), "code-input")
        self.assertGreaterEqual(b.js("document.querySelector('.suggestion-item.is-scope').getBoundingClientRect().height"), 44)
        b.js("""(() => {
            const input = document.getElementById('code-input');
            input.value = 'Follow-up';
            input.dispatchEvent(new Event('input', {bubbles: true}));
        })()""")
        self.tap("#code-save")
        b.wait_for("document.querySelectorAll('#text-display .coded').length === 2")
        self.assertEqual(self.wait_for_code(project, "Follow-up")["parentId"], "code-root1")
        self.assertIn("Tell me more about that.", b.js(
            "[...document.querySelectorAll('#text-display .coded')].map(s => s.textContent).join('|')"))
        self.assertTrue(b.js(f"{bar}.hidden"))

        # Back on a wide screen with a mouse: mouseup opens the popover itself,
        # beside the passage, and the bar stays away.
        b.call("Emulation.setTouchEmulationEnabled", enabled=False)
        b.call("Emulation.setDeviceMetricsOverride", width=1024, height=700, deviceScaleFactor=1, mobile=False)
        b.wait_for("innerWidth === 1024")
        self.press("#file-bar-name")
        b.js("""(() => {
            const display = document.querySelector('#text-display');
            const nodes = document.createTreeWalker(display, NodeFilter.SHOW_TEXT);
            const phrase = 'How do you use';
            let node;
            while ((node = nodes.nextNode()) && !node.textContent.includes(phrase)) {}
            const start = node.textContent.indexOf(phrase);
            window.getSelection().setBaseAndExtent(node, start, node, start + phrase.length);
            display.dispatchEvent(new MouseEvent('mouseup', {bubbles: true}));
        })()""")
        b.wait_for("!document.getElementById('popover').hidden")
        b.drain(0.3)
        self.assertTrue(b.js(f"{bar}.hidden"))
        b.wait_for("window.copied.at(-1) === 'How do you use'")
        self.assertFalse(b.js("document.getElementById('popover').classList.contains('is-sheet')"))
        self.assertEqual(b.js("getComputedStyle(document.getElementById('sidebar')).position"), "static")

    def test_tablet_hides_sidebar(self):
        """On a tablet the button hides the sidebar beside the transcript, keeps
        the passage being read on screen, and is remembered across a reload."""
        b = self.browser
        project = support.fixture_project(support.temp_dir(self))
        (project.md_dir / "long.md").write_text("\n\n".join(
            f"Paragraph {i} " + "has enough words in it to wrap over several lines. " * 6 for i in range(60)))
        server = support.local_server(self, project)
        b.call("Emulation.setDeviceMetricsOverride", width=744, height=1000, deviceScaleFactor=1, mobile=True)
        b.call("Emulation.setTouchEmulationEnabled", enabled=True, maxTouchPoints=5)
        self.addCleanup(b.call, "Emulation.clearDeviceMetricsOverride")
        self.addCleanup(b.call, "Emulation.setTouchEmulationEnabled", enabled=False)
        self.addCleanup(b.js, "localStorage.removeItem('code-qda.sidebar-hidden')")
        b.go(f"http://localhost:{server.port}/?file=long.md")
        b.wait_for("document.querySelector('#text-display').textContent.includes('Paragraph 59')")
        width = "document.getElementById('main').getBoundingClientRect().width"
        visible = "getComputedStyle(document.getElementById('sidebar')).visibility"
        expanded = "document.getElementById('sidebar-toggle').getAttribute('aria-expanded')"
        offset = "import('/static/render.js').then(m => { window.readAt = m.readingOffset(); })"
        self.assertEqual(b.js(visible), "visible")
        self.assertEqual(b.js(expanded), "true")
        beside = b.js(width)
        # The button clears the file name.
        self.assertTrue(b.js("""document.getElementById('sidebar-toggle').getBoundingClientRect().right
            <= document.getElementById('file-bar-name').getBoundingClientRect().left"""))

        b.js("document.getElementById('main').scrollTop = 4000")
        b.js(offset, settle=0.2)
        before = b.js("readAt")
        self.tap("#sidebar-toggle")
        b.wait_for(f"{visible} === 'hidden'")
        self.assertEqual(b.js(expanded), "false")
        self.assertEqual(b.js(width), 744)
        b.js(offset, settle=0.2)
        self.assertLess(abs(b.js("readAt") - before), 120)

        b.go(f"http://localhost:{server.port}/?file=long.md")
        b.wait_for("document.querySelector('#text-display').textContent.includes('Paragraph 59')")
        self.assertEqual(b.js(visible), "hidden")
        self.tap("#sidebar-toggle")
        b.wait_for(f"{visible} === 'visible'")
        self.assertEqual(b.js(width), beside)

    def phone(self, text, keyboard=0):
        """long.md on a phone with no scroll anchoring of its own, like Safari.
        A focused field brings up a `keyboard` that covers this much of the
        visual viewport; Chromium cannot emulate one."""
        b = self.browser
        project = support.fixture_project(support.temp_dir(self))
        (project.md_dir / "long.md").write_text(text)
        codes = [{"id": f"code-{i}", "name": f"Code {i}", "parentId": None, "order": i, "color": "#1a73e8"}
                 for i in range(40)]
        (project.md_dir / "codes.json").write_text(json.dumps(codes))
        server = support.local_server(self, project)
        b.call("Emulation.setTouchEmulationEnabled", enabled=True, maxTouchPoints=5)
        self.addCleanup(b.call, "Emulation.clearDeviceMetricsOverride")
        self.addCleanup(b.call, "Emulation.setTouchEmulationEnabled", enabled=False)
        self.rotated(390, 844)
        b.go(f"http://localhost:{server.port}/?file=long.md")
        b.wait_for("document.querySelector('#text-display').textContent.includes('Paragraph 59')")
        b.js(f"""(() => {{
            window.reader = document.getElementById('main');
            reader.style.overflowAnchor = 'none';
            let shown = false;
            const set = up => {{ if (up === shown) return; shown = up;
                visualViewport.dispatchEvent(new Event('resize')); }};
            Object.defineProperty(visualViewport, 'height', {{configurable: true,
                get: () => 844 - (shown ? {keyboard} : 0)}});
            const typing = () => document.activeElement.matches('input');
            addEventListener('focusin', () => setTimeout(() => set(typing()), 300));
            addEventListener('focusout', () => setTimeout(() => set(typing()), 50));
            window.selectWords = (paragraph, words) => {{
                const p = [...document.querySelectorAll('#text-display p')].find(p => p.textContent.startsWith(paragraph + ' '));
                const node = document.createTreeWalker(p, NodeFilter.SHOW_TEXT).nextNode();
                const at = node.data.indexOf(words);
                getSelection().setBaseAndExtent(node, at, node, at + words.length);
                window.passage = p;
            }};
        }})()""")
        return project

    LONG = "\n\n".join(f"Paragraph {i} " + "has enough words in it to wrap over several lines. " * 6 for i in range(60))

    def test_selection_holds_still_as_figures_load(self):
        """A figure that loads above the text must not push it down the screen."""
        b = self.browser
        self.phone(self.LONG)
        b.js("reader.scrollTop = 6000", settle=0.3)
        b.js("""(() => { const y = [...document.querySelectorAll('#text-display p')]
            .find(p => p.getBoundingClientRect().top > 300);
            selectWords(y.textContent.split(' ').slice(0, 2).join(' '), 'enough words'); })()""", settle=0.4)
        top = "passage.getBoundingClientRect().top"
        for where in ("#text-display p", "#text-display p:nth-of-type(3)"):
            before = b.js(top)
            b.js(f"""(() => {{ const figure = document.createElement('div');
                figure.style.height = '345px';
                document.querySelector({json.dumps(where)}).before(figure); }})()""", settle=0.4)
            self.assertAlmostEqual(b.js(top), before, delta=2)
        # Scrolling afterwards is the reader's.
        b.js("reader.scrollTop -= 500", settle=0.3)
        self.assertAlmostEqual(b.js(top), before + 500, delta=2)

    def test_keyboard_leaves_the_page_alone(self):
        """The app fits above the keyboard, before it opens if it can, so the
        browser has no reason to push the page up to show the field."""
        b = self.browser
        project = self.phone(self.LONG, keyboard=360)
        b.js("reader.scrollTop = 6000", settle=0.3)
        # The lowest paragraph on screen: the keyboard would cover it.
        b.js("""(() => { const p = [...document.querySelectorAll('#text-display p')]
            .filter(p => p.getBoundingClientRect().top < 700).at(-1);
            selectWords(p.textContent.split(' ').slice(0, 2).join(' '), 'enough words'); })()""")
        b.wait_for("!document.getElementById('selection-bar').hidden")
        self.tap("#selection-code-btn")
        field = "document.activeElement.getBoundingClientRect().bottom"
        self.assertEqual(b.js("document.activeElement.id"), "code-input")
        self.assertLess(b.js(field), 844 - 360)
        b.wait_for("document.body.offsetHeight === 844 - 360")
        b.drain(1.2)
        self.assertEqual(b.js("document.body.offsetHeight"), 844 - 360)
        self.assertFalse(b.js("document.getElementById('popover').hidden"))
        self.assertTrue(b.js("""(() => {
            const words = CSS.highlights.get('pending-code').values().next().value.getBoundingClientRect();
            return words.top > document.getElementById('file-bar').getBoundingClientRect().bottom
                && words.bottom <= document.getElementById('popover').getBoundingClientRect().top; })()"""))
        # Coding it moves nothing, the page included.
        before = b.js("passage.textContent.split(' ').slice(0, 2).join(' ')")
        where = f"[...document.querySelectorAll('#text-display p')].find(p => p.textContent.startsWith({json.dumps(before + ' ')})).getBoundingClientRect().top"
        top = b.js(where)
        b.js("document.getElementById('code-input').value = 'Brand new'; document.getElementById('code-input').dispatchEvent(new Event('input', {bubbles: true}))")
        self.tap("#code-save")
        self.wait_for_code(project, "Brand new")
        b.wait_for("document.body.offsetHeight === 844")
        b.drain(0.5)
        self.assertAlmostEqual(b.js(where), top, delta=2)
        self.assertEqual(b.js("[scrollX, scrollY]"), [0, 0])

    def test_rename_opens_keyboard_in_the_tap(self):
        """iOS raises the keyboard only for a focus() inside the tap itself."""
        b = self.browser
        project = self.phone(self.LONG, keyboard=360)
        self.tap("#sidebar-toggle")
        b.wait_for("document.getElementById('sidebar').getBoundingClientRect().left === 0")
        b.js("document.getElementById('codes-panel').scrollTop = 1e6", settle=0.2)
        b.js("document.querySelector('[data-code-id=\"code-38\"] .code-more').click()")
        self.assertEqual(b.js("""(() => {
            [...document.querySelectorAll('#code-actions .action-list button')]
                .find(button => button.textContent === 'Rename code').click();
            return document.activeElement.className; })()"""), "code-rename-input")
        b.wait_for("document.body.offsetHeight === 844 - 360")
        b.drain(1.2)
        self.assertTrue(b.js("""(() => {
            const r = document.activeElement.getBoundingClientRect();
            return document.activeElement.matches('.code-rename-input')
                && r.top >= document.getElementById('codes-header').getBoundingClientRect().bottom - 1
                && r.bottom <= document.getElementById('codes-panel').getBoundingClientRect().bottom + 1
                && r.bottom <= 844 - 360; })()"""))
        b.js("document.activeElement.value = 'Renamed'")
        self.send_key("Enter", "Enter", 13)
        self.wait_for_code(project, "Renamed")
        b.wait_for("document.body.offsetHeight === 844")
        self.assertEqual(b.js("[scrollX, scrollY]"), [0, 0])

    def rotated(self, width, height):
        b = self.browser
        b.call("Emulation.setDeviceMetricsOverride", width=width, height=height, deviceScaleFactor=1, mobile=True,
               screenWidth=width, screenHeight=height)
        b.wait_for(f"screen.width === {width}")
        b.drain(0.3)

    def test_rotation_keeps_place(self):
        """Turning a phone rewraps the text. The passage being read stays at the
        top, the one being coded stays on screen with its popover open, and
        turning back and forth does not creep."""
        b = self.browser
        project = support.fixture_project(support.temp_dir(self))
        (project.md_dir / "long.md").write_text("\n\n".join(
            f"Paragraph {i} " + "has enough words in it to wrap over several lines. " * 6 for i in range(60)))
        server = support.local_server(self, project)
        b.call("Emulation.setTouchEmulationEnabled", enabled=True, maxTouchPoints=5)
        self.addCleanup(b.call, "Emulation.clearDeviceMetricsOverride")
        self.addCleanup(b.call, "Emulation.setTouchEmulationEnabled", enabled=False)
        self.rotated(390, 844)
        b.go(f"http://localhost:{server.port}/?file=long.md")
        b.wait_for("document.querySelector('#text-display').textContent.includes('Paragraph 59')")
        top = "document.getElementById('main').scrollTop"

        def read_at():
            b.js("import('/static/render.js').then(m => { window.readAt = m.readingOffset(); })")
            return b.js("readAt")

        # Chromium's own scroll anchoring would hide a lost place; do without it,
        # as in browsers that have none.
        b.js("document.getElementById('main').style.overflowAnchor = 'none'")

        # At the top it stays at the top.
        self.rotated(844, 390)
        self.assertEqual(b.js(top), 0)
        self.rotated(390, 844)

        b.js(f"{top} = 9000", settle=0.3)
        before, start = read_at(), b.js(top)
        for _ in range(3):
            self.rotated(844, 390)
            self.assertLess(abs(read_at() - before), 100)
            self.rotated(390, 844)
            self.assertLess(abs(read_at() - before), 50)
        self.assertAlmostEqual(b.js(top), start, delta=40)

        # A passage low on the tall screen would be off the short one.
        b.js("""(() => {
            const main = document.getElementById('main');
            const walker = document.createTreeWalker(document.getElementById('text-display'), NodeFilter.SHOW_TEXT);
            const range = document.createRange();
            let node;
            while ((node = walker.nextNode())) {
                const at = node.data.indexOf('enough words');
                if (at < 0) continue;
                range.setStart(node, at);
                range.setEnd(node, at + 150);
                if (range.getBoundingClientRect().top > 520) break;
            }
            window.coding = range.cloneRange();
            getSelection().removeAllRanges();
            getSelection().addRange(range);
        })()""")
        b.wait_for("!document.getElementById('selection-bar').hidden")
        seen = """(() => { const r = coding.getClientRects()[0];
            return r.top >= document.getElementById('file-bar').getBoundingClientRect().bottom - 1
                && r.bottom <= innerHeight; })()"""
        self.rotated(844, 390)
        self.assertTrue(b.js(seen), "the selection is off screen")
        self.rotated(390, 844)
        self.tap("#selection-code-btn")
        b.wait_for("!document.getElementById('popover').hidden")
        b.js("""(() => { const input = document.getElementById('code-input');
            input.value = 'Half typed'; input.dispatchEvent(new Event('input', {bubbles: true})); })()""", settle=1.2)
        for size in ((844, 390), (390, 844)):
            self.rotated(*size)
            self.assertFalse(b.js("document.getElementById('popover').hidden"), "the popover closed")
            self.assertEqual(b.js("document.getElementById('code-input').value"), "Half typed")
            self.assertTrue(b.js(seen), "the passage being coded is off screen")

    def test_rotation_keeps_verify_row(self):
        b = self.browser
        project = support.fixture_project(support.temp_dir(self))
        path = next(project.md_dir.glob("*.tx.json"))
        tx = json.loads(path.read_text())
        first = tx["segments"][0]
        tx["segments"] = [{**first, "id": f"r{i}", "start": i * 10, "end": i * 10 + 9,
                           "text": f"Row {i} " + "has enough words to wrap on a phone. " * 6, "words": []}
                          for i in range(60)]
        path.write_text(json.dumps(tx))
        server = support.local_server(self, project)
        self.addCleanup(b.call, "Emulation.clearDeviceMetricsOverride")
        self.rotated(390, 844)
        b.go(f"http://localhost:{server.port}/?file=alpha.md")
        b.wait_for("document.querySelectorAll('.file-item').length === 1 && !document.getElementById('verify-btn').hidden")
        b.js("document.getElementById('verify-btn').click()")
        b.wait_for("document.querySelectorAll('.vf-row').length === 60")
        b.js("document.getElementById('main').style.overflowAnchor = 'none'")
        b.js("document.getElementById('main').scrollTop = 6000", settle=0.3)
        row = """(() => { const y = document.querySelector('.vf-header').getBoundingClientRect().bottom + 12;
            return [...document.querySelectorAll('.vf-row')].findIndex(r => r.getBoundingClientRect().bottom > y); })()"""
        before = b.js(row)
        self.assertGreater(before, 5)
        for size in ((844, 390), (390, 844)):
            self.rotated(*size)
            self.assertLessEqual(abs(b.js(row) - before), 1)

    def test_touch_open_code_in_scrolled_list(self):
        """With the keyboard up the sheet's list is short, and scrolled to its
        end. A tap on a row's › opens that row's code. The tap's mouseenter once
        hid the hint below the list, the list grew, and the click landed on the
        › of the row above."""
        b = self.browser
        project = support.fixture_project(support.temp_dir(self))
        codes = [{"id": f"code-{i}", "name": f"Code {i}", "parentId": None, "order": i, "color": "#1a73e8"}
                 for i in range(12)]
        codes[0]["id"] = "code-root1"  # the fixture's coded passage uses it
        project.codes_file.write_text(json.dumps(codes), encoding="utf-8")
        server = support.local_server(self, project)
        # 420 tall: what an 844 phone has left above its keyboard.
        b.call("Emulation.setDeviceMetricsOverride", width=390, height=420, deviceScaleFactor=1, mobile=True)
        b.call("Emulation.setTouchEmulationEnabled", enabled=True, maxTouchPoints=5)
        self.addCleanup(b.call, "Emulation.clearDeviceMetricsOverride")
        self.addCleanup(b.call, "Emulation.setTouchEmulationEnabled", enabled=False)
        b.go(f"http://localhost:{server.port}/")
        b.wait_for("document.querySelectorAll('.file-item').length === 1")
        b.js("document.querySelector('.file-item').click()")
        b.wait_for("document.querySelector('#text-display').textContent.includes('Tell me more about that.')")
        b.js("""(() => {
            const nodes = document.createTreeWalker(document.querySelector('#text-display'), NodeFilter.SHOW_TEXT);
            const phrase = 'Tell me more about that.';
            let node;
            while ((node = nodes.nextNode()) && !node.textContent.includes(phrase)) {}
            const start = node.textContent.indexOf(phrase);
            window.getSelection().setBaseAndExtent(node, start, node, start + phrase.length);
        })()""")
        b.wait_for("!document.getElementById('selection-bar').hidden")
        self.tap("#selection-code-btn")
        b.wait_for("!document.getElementById('popover').hidden")
        # The sheet takes more than half the short view, and the passage's
        # first line still shows between the file bar and the sheet. This view
        # is what a keyboard leaves, so wait out the room kept for another.
        b.drain(1.3)
        sheet = b.js("""(() => {
            const nodes = document.createTreeWalker(document.querySelector('#text-display'), NodeFilter.SHOW_TEXT);
            const phrase = 'Tell me more about that.';
            let node;
            while ((node = nodes.nextNode()) && !node.textContent.includes(phrase)) {}
            const range = document.createRange();
            const start = node.textContent.indexOf(phrase);
            range.setStart(node, start);
            range.setEnd(node, start + phrase.length);
            const line = range.getClientRects()[0];
            const popover = document.getElementById('popover').getBoundingClientRect();
            return {height: popover.height, rows: document.getElementById('code-suggestions').clientHeight / 44,
                    lineShows: line.top >= document.getElementById('file-bar').getBoundingClientRect().bottom
                        && line.bottom <= popover.top};
        })()""")
        self.assertGreater(sheet["height"], 420 / 2 + 40)
        self.assertGreaterEqual(sheet["rows"], 3.5)
        self.assertTrue(sheet["lineShows"], sheet)
        b.js("const list = document.getElementById('code-suggestions'); list.scrollTop = list.scrollHeight", settle=0.2)
        # Near the top of the last row's ›, where an 18px slide reaches the row above.
        point = b.js("""(() => {
            const open = document.querySelector('.suggestion-item[data-code-id="code-11"] .suggestion-open');
            const r = open.getBoundingClientRect();
            return {x: r.left + r.width / 2, y: r.top + 10};
        })()""")
        self.assertGreaterEqual(b.js("""document.querySelector('.suggestion-item[data-code-id="code-11"] .suggestion-open')
            .getBoundingClientRect().width"""), 64)
        self.tap(point=point)
        b.wait_for("!document.getElementById('code-scope').hidden")
        self.assertEqual(b.js("document.querySelector('#code-scope [aria-current]').textContent"), "Code 11")
        self.assertFalse(b.js("document.getElementById('popover').hidden"))

        # Back at the top, a new code's color is picked with a thumb, the
        # keyboard staying up throughout.
        self.tap("#code-scope button")
        b.wait_for("document.getElementById('code-scope').hidden")
        b.js("""(() => {
            const input = document.getElementById('code-input');
            input.value = 'Rapport';
            input.dispatchEvent(new Event('input', {bubbles: true}));
        })()""")
        self.tap(".suggestion-item.is-create .suggestion-color")
        b.wait_for("document.querySelectorAll('.suggestion-palette .palette-color').length === 12")
        self.assertGreaterEqual(b.js("document.querySelector('.palette-color').getBoundingClientRect().height"), 40)
        self.assertEqual(b.js("document.activeElement.id"), "code-input")
        self.tap(".suggestion-palette .palette-color:nth-child(2)")
        b.wait_for("!document.querySelector('.suggestion-palette')")
        self.assertEqual(b.js("document.activeElement.id"), "code-input")
        self.tap("#code-save")
        self.assertEqual(self.wait_for_code(project, "Rapport")["color"], "#1f78b4")

    def wait_for_code(self, project, name):
        """The saved codebook entry called `name`, once the page has saved it."""
        end = time.time() + 8
        while time.time() < end:
            found = [n for n in json.loads(project.codes_file.read_text()) if n["name"] == name]
            if found:
                return found[0]
            self.browser.drain(0.2)
        raise AssertionError(f"{name} never saved")

    def test_annotation_card_and_undo_notice(self):
        """A passage under several codings opens on the most specific one, and
        the undo notice clears itself unless a keyboard user is on it."""
        b = self.browser
        project = support.fixture_project(support.temp_dir(self))
        codes = json.loads(project.codes_file.read_text())
        codes += [{"id": f"code-{name}", "name": name, "parentId": None, "order": order, "color": color}
                  for order, (name, color) in enumerate(
                      [("Earlier", "#188038"), ("Later", "#d93025"), ("Wider", "#9334e6")], 1)]
        project.codes_file.write_text(json.dumps(codes), encoding="utf-8")
        text = (project.md_dir / "alpha.md").read_text(encoding="utf-8")

        def coding(id, phrase):
            start = text.index(phrase)
            return {"id": id, "codeId": f"code-{id}", "text": phrase,
                    "start": start, "end": start + len(phrase)}
        # The fixture's ann-1 covers the whole answer. Of the two equally
        # narrow codings, the later one sorts last in the card; the newest
        # coding of all is wider than both.
        path = project.md_dir / "alpha.annot.json"
        path.write_text(json.dumps(json.loads(path.read_text()) + [
            coding("Earlier", "simulator"), coding("Later", "simulator"),
            coding("Wider", "a simulator")]), encoding="utf-8")
        server = support.local_server(self, project)
        b.go(f"http://localhost:{server.port}/?file=alpha.md")
        b.wait_for("document.querySelectorAll('#text-display .coded').length > 1")
        mark = "[...document.querySelectorAll('#text-display .coded')].find(s => s.textContent === 'simulator')"
        card = "document.getElementById('annotation-card')"
        selected = f"{card}.querySelector('.annotation-row.is-selected')?.dataset.id"

        b.js(f"{mark}.dataset.probe = 'simulator'")
        self.press("[data-probe=simulator]")
        b.wait_for(f"!{card}.hidden && {card}.classList.contains('is-pinned')")
        self.assertEqual(b.js(f"[...{card}.querySelectorAll('.annotation-row')].map(r => r.dataset.id)"),
                         ["ann-1", "Wider", "Earlier", "Later"])
        self.assertEqual(b.js(selected), "Later")
        self.assertEqual(b.js("document.activeElement.closest('.annotation-row')?.dataset.id"), "Later")

        # Removed with the mouse: the notice goes after three seconds.
        notice = "document.getElementById('annotation-undo')"
        self.press(".annotation-row.is-selected .annotation-more")
        self.press(".annotation-row.is-selected .annotation-remove")
        b.wait_for(f"!{notice}.hidden")
        shown = time.monotonic()
        self.assertIn("Later", b.js(f"{notice}.textContent"))
        b.drain(2.0)
        self.assertFalse(b.js(f"{notice}.hidden"), "the notice went before three seconds")
        b.wait_for(f"{notice}.hidden", timeout=4)
        self.assertLess(time.monotonic() - shown, 4.5)

        # With one narrow coding left, it is the one selected. Removed from the
        # keyboard, the notice waits on Undo until focus leaves it.
        b.js(f"{mark}.focus()")
        self.send_key("Enter", "Enter", 13)
        b.wait_for(f"!{card}.hidden && {card}.classList.contains('is-pinned')")
        self.assertEqual(b.js(selected), "Earlier")
        b.js("document.querySelector('.annotation-row.is-selected .annotation-more').focus()")
        self.send_key("Enter", "Enter", 13)
        b.wait_for("!document.querySelector('.annotation-row.is-selected .annotation-actions').hidden")
        b.js("document.querySelector('.annotation-row.is-selected .annotation-remove').focus()")
        self.send_key("Enter", "Enter", 13)
        b.wait_for(f"!{notice}.hidden")
        self.assertTrue(b.js("document.activeElement.matches('.annotation-undo-action:focus-visible')"))
        b.drain(3.5)
        self.assertFalse(b.js(f"{notice}.hidden"), "the notice left while focused")
        self.press("#file-bar-name")
        b.drain(2.0)
        self.assertFalse(b.js(f"{notice}.hidden"))
        b.wait_for(f"{notice}.hidden", timeout=4)
        self.assertEqual(sorted(a["id"] for a in json.loads(path.read_text())), ["Wider", "ann-1"])

    def test_notes(self):
        b = self.browser
        project = support.fixture_project(support.temp_dir(self))
        server = support.local_server(self, project)
        b.call("Emulation.setDeviceMetricsOverride", width=1400, height=900, deviceScaleFactor=1, mobile=False)
        self.addCleanup(lambda: b.call("Emulation.clearDeviceMetricsOverride"))
        b.go(f"http://localhost:{server.port}/?file=alpha.md")
        b.wait_for("!!document.querySelector('#text-display .coded')")
        stored = project.md_dir / "alpha.notes.json"
        card = "document.getElementById('note-card')"
        markers = "document.querySelectorAll('#note-layer .note-marker').length"

        # Selecting text offers codes only. Notes start from the Notes menu
        # or a coded passage's card.
        b.js("""(() => {
            const display = document.querySelector('#text-display');
            const nodes = document.createTreeWalker(display, NodeFilter.SHOW_TEXT);
            let node;
            while ((node = nodes.nextNode()) && !node.textContent.includes('How do you')) {}
            const start = node.textContent.indexOf('How do you');
            window.getSelection().setBaseAndExtent(node, start, node, start + 'How do you'.length);
            display.dispatchEvent(new MouseEvent('mouseup', {bubbles: true}));
        })()""")
        b.wait_for("!document.getElementById('popover').hidden")
        self.assertEqual(b.js("[...document.querySelectorAll('#popover-main-row button')].map(x => x.textContent)"),
                         ["Apply"])
        self.send_key("Escape", "Escape", 27)
        b.wait_for("document.getElementById('popover').hidden")
        b.js("window.getSelection().removeAllRanges()")

        # A note on the whole document, from the Notes menu.
        self.press("#notes-menu summary")
        self.press(".notes-panel .notes-new")
        b.wait_for(f"!{card}.hidden && document.activeElement.matches('.note-compose .note-field')")
        b.call("Input.insertText", text="Asked before the demo started.")
        self.press(".note-compose .note-primary")
        b.wait_for("document.getElementById('notes-count').textContent === '1'")
        [first] = json.loads(stored.read_text())
        self.assertIsNone(first["start"])
        self.assertEqual(b.js(markers), 0)
        self.send_key("Escape", "Escape", 27)
        b.wait_for(f"{card}.hidden")

        # A note on a coded passage, from its annotation card.
        self.press("#text-display .coded")
        b.wait_for("!document.getElementById('annotation-card').hidden")
        self.press("#annotation-card .annotation-add-note")
        b.wait_for(f"!{card}.hidden && document.activeElement.matches('.note-compose .note-field')")
        self.assertEqual(b.js(f"{card}.querySelectorAll('input, fieldset').length"), 0)
        b.call("Input.insertText", text="Simulation comes first.")
        self.press(".note-compose .note-primary")
        b.wait_for(f"{markers} === 1")
        second = json.loads(stored.read_text())[1]
        self.assertEqual(second["start"], 90)
        self.assertNotIn("codeIds", second)
        self.assertTrue(b.js("""(() => {
            const marker = document.querySelector('#note-layer .note-marker').getBoundingClientRect();
            return marker.left >= document.getElementById('text-display').getBoundingClientRect().right;
        })()"""), "the marker sits in the margin")
        self.send_key("Escape", "Escape", 27)
        self.press("#text-display .coded")
        b.wait_for("document.querySelectorAll('#annotation-card .annotation-note').length === 1")
        self.assertIn("Simulation comes first.", b.js("document.querySelector('#annotation-card .annotation-note').textContent"))
        self.send_key("Escape", "Escape", 27)

        # The Notes menu lists both, in text order, and opens one.
        b.wait_for("document.getElementById('notes-count').textContent === '2'")
        self.press("#notes-menu summary")
        self.assertEqual(b.js("document.querySelectorAll('.notes-panel .notes-item').length"), 2)
        self.press(".notes-panel .notes-item:last-of-type")
        b.wait_for(f"!{card}.hidden && {card}.textContent.includes('Simulation comes first.')")
        self.assertFalse(b.js("document.getElementById('notes-menu').open"))

        # Reply, then delete both comments: the note goes with them. Notes are
        # never resolved.
        self.press(".note-thread-actions button")
        b.wait_for("document.activeElement.matches('.note-thread .note-field')")
        b.call("Input.insertText", text="Agreed.")
        self.press(".note-thread-actions .note-primary")
        b.wait_for(f"{card}.querySelectorAll('.note-entry').length === 2")
        self.assertEqual(b.js(f"[...{card}.querySelectorAll('.note-thread-actions button')].map(x => x.textContent)"),
                         ["Reply"])
        for entry in range(2):
            self.press(".note-entry .note-delete")
            self.press(".note-entry .note-delete.is-confirming")
            b.wait_for(f"{card}.querySelectorAll('.note-entry').length === {1 - entry}")
        b.wait_for(f"{markers} === 0")
        b.wait_for("document.getElementById('notes-count').textContent === '1'")
        self.assertEqual(len(json.loads(stored.read_text())), 1)

    def test_reading_width(self):
        b = self.browser
        server = support.local_server(self, support.fixture_project(support.temp_dir(self)))
        url = f"http://localhost:{server.port}/?file=alpha.md"
        b.call("Emulation.setDeviceMetricsOverride", width=1600, height=900, deviceScaleFactor=1, mobile=False)
        b.go(url)
        width = "document.getElementById('text-display').clientWidth"
        b.wait_for("!!document.querySelector('#text-display .coded')")
        standard = b.js(width)
        b.js("document.querySelector('#reading-settings summary').click()")
        for option in ("wide", "full"):
            b.js(f"""(() => {{ const select = document.getElementById('reading-width');
                select.value = '{option}'; select.dispatchEvent(new Event('change')); }})()""")
            self.assertEqual(b.js(width), b.js("document.getElementById('file-bar-inner').clientWidth"))
            if option == "wide":
                wide = b.js(width)
                self.assertGreater(wide, standard)
            else:
                self.assertGreater(b.js(width), wide)
        full = b.js(width)
        b.go(url)
        b.wait_for("!!document.querySelector('#text-display .coded')")
        self.assertEqual(b.js(width), full)
        b.js("document.getElementById('reading-reset').click()")
        self.assertEqual(b.js(width), standard)

    def test_sidebar_follows_reading_background(self):
        """Warm and dark backgrounds reach the sidebar while a transcript is open;
        the codebook map, which keeps its own light look, takes the sidebar back."""
        b = self.browser
        project = support.fixture_project(support.temp_dir(self))
        server = support.local_server(self, project)
        b.go(f"http://localhost:{server.port}/?file=alpha.md")
        b.wait_for("document.querySelectorAll('#text-display .coded').length === 1")
        background = "getComputedStyle(document.getElementById('{}')).backgroundColor".format
        self.assertEqual(b.js(background("sidebar")), "rgb(255, 255, 255)")
        for theme in ("warm", "dark"):
            b.js(f"""(() => {{ const select = document.getElementById('reading-theme');
                select.value = '{theme}'; select.dispatchEvent(new Event('change')); }})()""")
            self.assertEqual(b.js(background("sidebar")), b.js(background("main")))
            self.assertEqual(b.js(background("codes-header")), b.js(background("main")))
        self.assertEqual(b.js(background("sidebar")), "rgb(31, 35, 40)")
        self.assertEqual(b.js("getComputedStyle(document.querySelector('.code-name')).color"), "rgb(237, 240, 242)")
        b.go(f"http://localhost:{server.port}/")
        b.wait_for("document.querySelectorAll('.file-item').length === 1")
        self.assertEqual(b.js(background("sidebar")), "rgb(255, 255, 255)")

        # A code's passages use the reading background, so the sidebar and its
        # button do too, on a phone as well. The map takes both back.
        b.call("Emulation.setDeviceMetricsOverride", width=390, height=844, deviceScaleFactor=1, mobile=True)
        self.addCleanup(b.call, "Emulation.clearDeviceMetricsOverride")
        b.wait_for("document.querySelector('.code-label') !== null")
        b.js("document.querySelector('.code-label').click()")
        b.wait_for("document.querySelector('.instance-list-back') !== null")
        for theme, button in (("warm", "rgb(255, 252, 246)"), ("dark", "rgb(45, 51, 59)")):
            b.js(f"""(() => {{ const select = document.getElementById('reading-theme');
                select.value = '{theme}'; select.dispatchEvent(new Event('change')); }})()""")
            self.assertEqual(b.js(background("sidebar")), b.js(background("main")))
            self.assertEqual(b.js(background("sidebar-toggle")), button)
        self.assertEqual(b.js("getComputedStyle(document.querySelector('.code-label.ov-selected')).backgroundColor"),
                         "rgb(37, 58, 87)")
        b.js("document.querySelector('.instance-list-back').click()")
        b.wait_for("document.querySelector('.instance-list') === null")
        for element in ("sidebar", "sidebar-toggle"):
            self.assertEqual(b.js(background(element)), "rgb(255, 255, 255)")

    def test_page_itself_stays_put(self):
        """The panels scroll and the page does not. iPadOS rubber-bands the page
        when a swipe runs past a panel's end, and leaves it scrolled up after the
        keyboard closes; Chromium does neither, so this checks the CSS that stops
        the first and fakes the second with a page that has room to scroll."""
        b = self.browser
        project = support.fixture_project(support.temp_dir(self))
        server = support.local_server(self, project)
        b.call("Emulation.setDeviceMetricsOverride", width=820, height=1180, deviceScaleFactor=1, mobile=True)
        self.addCleanup(b.call, "Emulation.clearDeviceMetricsOverride")
        b.go(f"http://localhost:{server.port}/?file=alpha.md")
        b.wait_for("document.querySelectorAll('#text-display .coded').length === 1")
        for selector in ("html", "body"):
            self.assertEqual(b.js(f"getComputedStyle(document.querySelector('{selector}')).overscrollBehaviorY"), "none")
        for selector in ("#main", "#codes-panel", "#file-scroll"):
            self.assertEqual(b.js(f"getComputedStyle(document.querySelector('{selector}')).overscrollBehaviorY"), "contain")

        b.js("""(() => { const tall = document.createElement('div'); tall.id = 'tall';
            tall.style.cssText = 'position:absolute;top:0;width:1px;height:3000px';
            document.body.append(tall); })()""")
        b.js("scrollTo(0, 500)")
        b.wait_for("scrollY === 0")
        # A focused field keeps the room the keyboard asked for, until it closes.
        b.js("document.getElementById('code-search').focus(); scrollTo(0, 500)")
        b.drain(0.3)
        self.assertEqual(b.js("scrollY"), 500)
        b.js("document.getElementById('code-search').blur()")
        b.wait_for("scrollY === 0")
        # Pinch-zoomed, Safari moves the page's scroll position as the reader
        # pans; putting it back would yank the zoomed view on every frame.
        # Chromium's pinch leaves scrollY alone, so fake the zoom and the pan.
        b.js("Object.defineProperty(visualViewport, 'scale', {configurable: true, get: () => 2}); scrollTo(0, 500)")
        b.drain(0.3)
        self.assertEqual(b.js("scrollY"), 500)
        # Zooming back out resizes the visual viewport; then the page goes back.
        b.js("delete visualViewport.scale; visualViewport.dispatchEvent(new Event('resize'))")
        b.wait_for("scrollY === 0")
        b.js("document.getElementById('tall').remove()")

    def test_code_popover_opens_levels(self):
        """In the code popover, › opens a code to list the codes inside it, and
        a name typed there becomes a code under it, in its color."""
        b = self.browser
        project = support.fixture_project(support.temp_dir(self))
        project.codes_file.write_text(json.dumps([
            {"id": "code-root1", "name": "Tools", "parentId": None, "order": 0, "color": "#1a73e8"},
            {"id": "code-sim", "name": "Simulator", "parentId": "code-root1", "order": 0},
            {"id": "code-phys", "name": "Physics", "parentId": "code-sim", "order": 0},
            {"id": "code-root2", "name": "Travel", "parentId": None, "order": 1, "color": "#d93025"},
            {"id": "code-visa", "name": "Visa", "parentId": "code-root2", "order": 0},
        ]), encoding="utf-8")
        server = support.local_server(self, project)
        b.go(f"http://localhost:{server.port}/")
        b.wait_for("document.querySelectorAll('.file-item').length === 1")
        b.js("document.querySelector('.file-item').click()")
        b.wait_for("document.querySelectorAll('#text-display .coded').length === 1")

        def select(phrase):
            b.js(f"""(() => {{
                const display = document.querySelector('#text-display');
                const nodes = document.createTreeWalker(display, NodeFilter.SHOW_TEXT);
                let node;
                while ((node = nodes.nextNode()) && !node.textContent.includes({json.dumps(phrase)})) {{}}
                const start = node.textContent.indexOf({json.dumps(phrase)});
                window.getSelection().setBaseAndExtent(node, start, node, start + {len(phrase)});
                display.dispatchEvent(new MouseEvent('mouseup', {{bubbles: true}}));
            }})()""")
            b.wait_for("!document.getElementById('popover').hidden")

        def listed():
            return b.js("""[...document.querySelectorAll('#code-suggestions .suggestion-item')]
                .map(el => [el.dataset.codeId || 'create', el.classList.contains('is-scope') ? 'scope'
                    : el.classList.contains('is-child') ? 'child' : ''])""")

        def type_code(text):
            b.js(f"""(() => {{
                const input = document.getElementById('code-input');
                input.value = {json.dumps(text)};
                input.dispatchEvent(new Event('input', {{bubbles: true}}));
            }})()""")

        trail = "document.getElementById('code-scope')"
        open_button = '.suggestion-item[data-code-id="{}"] .suggestion-open'

        # With nothing typed, the popover lists the top-level codes.
        select("Tell me more about that.")
        self.assertTrue(b.js(f"{trail}.hidden"))
        self.assertEqual(sorted(listed()), [["code-root1", ""], ["code-root2", ""]])

        # A short selection can contain a code in the plural. Offer the existing
        # code without committing either it or the new name on Enter.
        for phrase in ("immigrant visas", "immigrant visa", "visas"):
            type_code(phrase)
            self.assertEqual(listed(), [["code-visa", ""], ["create", ""]])
            self.assertEqual(b.js("document.querySelector('.suggestion-name mark').textContent"), "Visa")
            self.assertTrue(b.js("document.getElementById('code-save').disabled"))
        for phrase in ("immigrant visages", "Tools / Visa"):
            type_code(phrase)
            self.assertEqual(listed(), [["create", ""]])
        type_code("")

        # › opens a code: the code itself, then the codes inside it.
        self.press(open_button.format("code-root1"))
        self.assertFalse(b.js("document.getElementById('popover').hidden"))
        self.assertEqual(listed(), [["code-root1", "scope"], ["code-sim", "child"]])
        self.assertEqual(b.js(f"{trail}.textContent"), "All codes›Tools")
        self.assertEqual(b.js("document.activeElement.id"), "code-input")
        self.assertEqual(b.js(f"document.querySelector({json.dumps(open_button.format('code-sim'))}).textContent"), "1›")
        self.press(open_button.format("code-sim"))
        self.assertEqual(listed(), [["code-sim", "scope"], ["code-phys", "child"]])
        self.assertEqual(b.js(f"{trail}.textContent"), "All codes›Tools›Simulator")

        # The trail goes back up. A new name is created inside the open code, in its color.
        b.js(f"[...{trail}.querySelectorAll('button')].find(el => el.textContent === 'Tools').click()")
        self.assertEqual(listed(), [["code-root1", "scope"], ["code-sim", "child"]])
        type_code("Haptics")
        self.assertEqual(listed(), [["create", ""]])
        self.assertIn("+ Create under Tools", b.js("document.querySelector('.suggestion-item.is-create').textContent"))
        self.assertEqual(b.js("getComputedStyle(document.querySelector('.is-create .suggestion-swatch')).backgroundColor"),
                         "rgb(26, 115, 232)")
        self.send_key("Enter", "Enter", 13)
        b.wait_for("document.querySelectorAll('#text-display .coded').length === 2")
        haptics = self.wait_for_code(project, "Haptics")
        self.assertEqual(haptics["parentId"], "code-root1")
        self.assertNotIn("color", haptics)

        # Keyboard: Tab opens the code a search found, Backspace goes back up,
        # and searches inside a code look only below it.
        select("How do you use the robot?")
        type_code("Sim")
        self.send_key("Tab", "Tab", 9)
        self.assertEqual(b.js(f"{trail}.querySelector('[aria-current]').textContent"), "Simulator")
        self.assertEqual(b.js("document.getElementById('code-input').value"), "")
        self.send_key("Backspace", "Backspace", 8)
        self.assertEqual(b.js(f"{trail}.querySelector('[aria-current]').textContent"), "Tools")
        type_code("Trav")
        self.assertEqual(listed(), [["create", ""]])
        type_code("Physics")
        self.assertEqual(listed(), [["code-phys", ""]])
        self.assertTrue(b.js("document.querySelector('.suggestion-item.active')?.dataset.codeId === 'code-phys'"))
        self.send_key("Enter", "Enter", 13)
        b.wait_for("document.querySelectorAll('#text-display .coded').length === 3")

        # The next popover starts at the top level again.
        select("Tell me more about that.")
        self.assertTrue(b.js(f"{trail}.hidden"))
        self.assertEqual(b.js("document.getElementById('code-input').placeholder"), "search or create a code…")

        # A new top-level code takes a color picked right there. A name that
        # lands under an existing code has no color of its own, so none is offered.
        color_button = ".suggestion-item.is-create .suggestion-color"
        type_code("Tools / Lidar")
        self.assertEqual(listed()[-1], ["create", ""])
        self.assertFalse(b.js(f"Boolean(document.querySelector({json.dumps(color_button)}))"))
        type_code("Rapport")
        self.press(color_button)
        self.assertEqual(b.js("document.querySelectorAll('.suggestion-palette .palette-color').length"), 12)
        self.assertEqual(b.js("document.activeElement.id"), "code-input")
        self.assertFalse(b.js("document.getElementById('popover').hidden"))
        self.press(".suggestion-palette .palette-color:nth-child(6)")
        self.assertFalse(b.js("Boolean(document.querySelector('.suggestion-palette'))"))
        self.assertTrue(b.js("document.querySelector('.suggestion-item.active')?.classList.contains('is-create')"))
        self.assertEqual(b.js("getComputedStyle(document.querySelector('.is-create .suggestion-swatch')).backgroundColor"),
                         "rgb(227, 26, 28)")
        self.assertEqual(b.js("document.activeElement.id"), "code-input")
        # Arrow keys still step through the codes, not the palette.
        self.send_key("ArrowDown", "ArrowDown", 40)
        self.assertTrue(b.js("document.querySelector('.suggestion-item.active')?.classList.contains('is-create')"))
        self.send_key("Enter", "Enter", 13)
        rapport = self.wait_for_code(project, "Rapport")
        self.assertEqual(rapport["color"], "#e31a1c")
        self.assertIsNone(rapport["parentId"])

    def test_merge_code(self):
        """A code merges into another from the sidebar, with or without a
        transcript open. A tab still holding a code someone else merged away
        saves its new coding under the code that took over, and reloads."""
        b = self.browser
        project = support.fixture_project(support.temp_dir(self), stems=("alpha", "beta"))
        md = project.md_dir
        md.joinpath("codes.json").write_text(json.dumps([
            {"id": "code-root1", "name": "Tools", "parentId": None, "order": 0, "color": "#1a73e8"},
            {"id": "dup", "name": "Instruments", "parentId": None, "order": 1, "color": "#e31a1c"},
            {"id": "dup-child", "name": "Lidar", "parentId": "dup", "order": 0},
            {"id": "spare", "name": "Spare", "parentId": None, "order": 2, "color": "#33a02c"},
            {"id": "gadgets", "name": "Gadgets", "parentId": None, "order": 3, "color": "#ff7f00"},
        ]), encoding="utf-8")
        for stem, code in (("alpha", "dup"), ("beta", "spare")):
            annotations = json.loads((md / f"{stem}.annot.json").read_text())
            text = (md / f"{stem}.md").read_text()
            start = text.index("Tell me more about that.")
            annotations.append({"id": f"ann-{code}", "codeId": code, "text": "Tell me more about that.",
                                "start": start, "end": start + len("Tell me more about that.")})
            (md / f"{stem}.annot.json").write_text(json.dumps(annotations))
        server = support.local_server(self, project)

        def codes():
            return {n["id"]: n for n in json.loads((md / "codes.json").read_text())}

        def coded(stem):
            return {a["id"]: a["codeId"] for a in json.loads((md / f"{stem}.annot.json").read_text())}

        def merge_button(code_id):
            return f'.code-group[data-code-id="{code_id}"] > .code-label .code-merge'

        def options():
            return b.js("[...document.querySelectorAll('#merge-list .merge-option')].map(el => el.dataset.codeId)")

        # In a transcript: the dialog offers every code outside the merged one's subtree.
        b.go(f"http://localhost:{server.port}/?file=alpha.md")
        b.wait_for("document.querySelectorAll('#text-display .coded').length === 2")
        b.wait_for(f"document.querySelector({json.dumps(merge_button('dup'))}) !== null")
        self.press(merge_button("dup"))
        b.wait_for("document.getElementById('merge-dialog').open")
        self.assertEqual(b.js("document.getElementById('merge-title').textContent"), "Merge “Instruments” into…")
        self.assertEqual(b.js("document.activeElement.id"), "merge-search")
        self.assertEqual(options(), ["gadgets", "spare", "code-root1"])
        self.assertTrue(b.js("document.getElementById('merge-confirm').disabled"))
        b.js("""(() => { const search = document.getElementById('merge-search');
            search.value = 'tool'; search.dispatchEvent(new Event('input', {bubbles: true})); })()""")
        self.assertEqual(options(), ["code-root1"])
        self.send_key("Enter", "Enter", 13)
        summary = b.js("document.getElementById('merge-summary').textContent")
        self.assertIn("1 coding of “Instruments” becomes “Tools”.", summary)
        self.assertIn("Its sub-code moves under “Tools”.", summary)
        self.assertEqual(b.js("document.getElementById('merge-confirm').textContent"), "Merge into “Tools”")
        self.press("#merge-confirm")
        b.wait_for("!document.getElementById('merge-dialog').open")
        b.wait_for("document.getElementById('save-status').textContent.includes('merged “Instruments” into “Tools”')")
        self.assertNotIn("dup", codes())
        self.assertEqual(codes()["dup-child"]["parentId"], "code-root1")
        self.assertEqual(coded("alpha"), {"ann-1": "code-root1", "ann-dup": "code-root1"})
        self.assertFalse(b.js("Boolean(document.querySelector('.code-group[data-code-id=\"dup\"]'))"))
        # The tab reloaded the rewritten file: its next save is not refused as
        # stale (that would say "changed by someone else" below).
        b.js("""(() => {
            const display = document.querySelector('#text-display');
            const nodes = document.createTreeWalker(display, NodeFilter.SHOW_TEXT);
            let node;
            while ((node = nodes.nextNode()) && !node.textContent.includes('How do you')) {}
            const start = node.textContent.indexOf('How do you');
            window.getSelection().setBaseAndExtent(node, start, node, start + 'How do you'.length);
            display.dispatchEvent(new MouseEvent('mouseup', {bubbles: true}));
        })()""")
        b.wait_for("!document.getElementById('popover').hidden")

        # Someone else merges Spare away while this tab still lists it. Coding
        # with it here saves under Tools, and the tab reloads to show so.
        self.assertTrue(support.Client(server).post("/api/merge-code?from=spare&into=code-root1").json()["ok"])
        self.assertEqual(coded("beta"), {"ann-1": "code-root1", "ann-spare": "code-root1"})
        b.js("""(() => { const input = document.getElementById('code-input');
            input.value = 'Spare'; input.dispatchEvent(new Event('input', {bubbles: true})); })()""")
        self.send_key("Enter", "Enter", 13)
        b.wait_for("document.getElementById('save-status').textContent.includes('merged into another; reloaded')")
        self.assertEqual(sorted(set(coded("alpha").values())), ["code-root1"])
        self.assertEqual(len(coded("alpha")), 3)
        self.assertNotIn("spare", codes())
        b.wait_for("!document.querySelector('.code-group[data-code-id=\"spare\"]')")

        # With no transcript open, from the codebook overview.
        b.go(f"http://localhost:{server.port}/")
        b.wait_for(f"document.querySelector({json.dumps(merge_button('gadgets'))}) !== null")
        self.press(merge_button("gadgets"))
        b.wait_for("document.getElementById('merge-dialog').open")
        self.assertEqual(sorted(options()), ["code-root1", "dup-child"])
        self.press('#merge-list .merge-option[data-code-id="code-root1"]')
        self.assertIn("“Gadgets” has no codings of its own.", b.js("document.getElementById('merge-summary').textContent"))
        self.press("#merge-confirm")
        b.wait_for("!document.getElementById('merge-dialog').open")
        self.assertEqual(set(codes()), {"code-root1", "dup-child"})
        b.wait_for(f"document.querySelector({json.dumps(merge_button('gadgets'))}) === null")
        log = json.loads((md / "code-merges.json").read_text())
        self.assertEqual([e["name"] for e in log], ["Instruments", "Spare", "Gadgets"])

    def test_retries_failed_app_download(self):
        b = self.browser
        project = support.fixture_project(support.temp_dir(self))
        server = support.local_server(self, project)
        asset = "/static/code-search.js"
        serve_static = support.appmod.Handler._try_serve_static
        failures = []

        def flaky_asset(handler, path):
            if path == asset and not failures:
                failures.append(path)
                handler._status(503)
                return True
            return serve_static(handler, path)

        self.expected.add((503, asset))
        with mock.patch.object(support.appmod.Handler, "_try_serve_static", flaky_asset):
            b.go(f"http://localhost:{server.port}/?file=alpha.md")
            b.wait_for("document.querySelector('#text-display .coded') !== null")
        self.assertEqual(failures, [asset])
        self.assertEqual(b.js("location.search"), "?file=alpha.md")

    def test_recovers_bookmark_and_file_list_after_failed_requests(self):
        b = self.browser
        env = support.hosted_setup(self)
        host = f"localhost:{env['server'].port}"
        origin = f"http://{host}"
        env["app"].public_origin = origin
        env["app"].allowed_hosts = frozenset({host})
        session = "/auth/me"
        files = "/p/sandbox/api/files"
        transcript = "/p/sandbox/api/codes?name=practice-interview.md&text=1"
        failures = {session: 1, files: 2, transcript: 2}
        dispatch = support.appmod.Handler._dispatch_hosted

        def flaky_request(handler, path, params, query):
            if failures.get(handler.path, 0):
                failures[handler.path] -= 1
                handler._status(503)
                return
            dispatch(handler, path, params, query)

        self.expected.update((503, path) for path in failures)
        target = "/p/sandbox/?file=practice-interview.md"
        with mock.patch.object(support.appmod.Handler, "_dispatch_hosted", flaky_request):
            b.go(f"{origin}/login?next=" + urllib.parse.quote(target))
            b.js(f"""(() => {{ const f = document.getElementById('login-form');
                f.email.value = 'carol@example.edu';
                f.password.value = {json.dumps(env['passwords']['carol@example.edu'])};
                f.requestSubmit(); }})()""")
            b.wait_for("document.getElementById('retry-open')?.hidden === false")
            b.wait_for("document.getElementById('retry-project')?.hidden === false")
            self.assertEqual(b.js("document.getElementById('open-status').textContent"),
                             "Could not open the transcript.")
            self.assertTrue(b.js("!document.getElementById('session-bar').hidden"))
            b.js("window.samePage = true; document.getElementById('retry-open').click()")
            b.wait_for("document.getElementById('file-bar-name')?.textContent === 'practice-interview.md'")
            self.assertFalse(b.js("Boolean(document.querySelector('.file-item'))"))
            b.js("document.getElementById('retry-project').click()")
            b.wait_for("document.querySelector('.file-item.active') !== null")
        self.assertTrue(b.js("window.samePage && location.search === '?file=practice-interview.md'"))
        self.assertEqual(failures, {session: 0, files: 0, transcript: 0})

    def test_progress_and_resume(self):
        """The file list shows how far coding has got, and opening a transcript
        lands on its farthest-down coding, not the most recently saved one."""
        b = self.browser
        project = support.fixture_project(support.temp_dir(self), stems=("alpha", "beta", "gamma"))
        md = project.md_dir
        text = "\n\n".join(f"Paragraph {i}. " + "We log every robot run to disk. " * 10
                           for i in range(80))
        (md / "alpha.md").write_text(text, encoding="utf-8")
        (md / "alpha.tx.json").unlink()   # a plain .md, so the text above is the transcript

        def coding(ann_id, paragraph):
            start = text.index(f"Paragraph {paragraph}.")
            end = start + len(f"Paragraph {paragraph}.")
            return {"id": ann_id, "codeId": "code-root1", "text": text[start:end],
                    "start": start, "end": end}

        # Saved last but near the top: the old "resume" target.
        (md / "alpha.annot.json").write_text(json.dumps([coding("far", 60), coding("near", 5)]))
        (md / "beta.annot.json").write_text("[]")
        gamma = (md / "gamma.md").read_text(encoding="utf-8")
        last = "Tell me more about that."
        start = gamma.index(last)
        (md / "gamma.annot.json").write_text(json.dumps([{
            "id": "end", "codeId": "code-root1", "text": last,
            "start": start, "end": start + len(last)}]))
        server = support.local_server(self, project)
        b.go(f"http://localhost:{server.port}/")
        b.wait_for("document.querySelectorAll('.file-item').length === 3")
        # alpha is coded through ~75%, beta not at all, gamma to its last line.
        self.assertEqual(b.js("[...document.querySelectorAll('.file-item')].map(e => e.dataset.coding).join()"),
                         "started,none,mostly")
        self.assertIn("through 75%", b.js("document.querySelector('.file-item').title"))

        b.js("document.querySelector('.file-item').click()")
        b.wait_for("document.querySelectorAll('#text-display .coded').length === 2")
        offset = b.js("""(() => {
            const main = document.getElementById('main');
            const far = document.querySelector('.coded[data-ids~="far"]');
            return far.getBoundingClientRect().top - main.getBoundingClientRect().top;
        })()""")
        self.assertGreater(b.js("document.getElementById('main').scrollTop"), 0)
        self.assertLess(abs(offset), 120, "the farthest coding sits at the top of the pane")

    def test_passages_menu_and_stepper(self):
        """The sidebar lists codes alone. A code's name steps through its
        passages in document order, and its count lists them."""
        b = self.browser
        project = support.fixture_project(support.temp_dir(self), stems=("alpha", "beta"))
        md = project.md_dir
        project.codes_file.write_text(json.dumps([
            {"id": "tools", "name": "Tools", "parentId": None, "order": 0, "color": "#1a73e8"},
            {"id": "sim", "name": "Simulator", "parentId": "tools", "order": 0},
            {"id": "idle", "name": "Idle", "parentId": "tools", "order": 1},
            {"id": "safety", "name": "Safety", "parentId": None, "order": 1, "color": "#d93025"},
            {"id": "spare", "name": "Spare", "parentId": None, "order": 2, "color": "#188038"}]))
        text = "\n\n".join(f"Paragraph {i}. It’s\nlogged on run {i}. " + "We write every robot run to disk. " * 8
                           for i in range(60))
        (md / "alpha.md").write_text(text, encoding="utf-8")
        (md / "alpha.tx.json").unlink()

        def coding(id, code, i):
            phrase = f"It’s\nlogged on run {i}."
            start = text.index(phrase)
            return {"id": id, "codeId": code, "text": phrase, "start": start, "end": start + len(phrase)}
        # Saved out of document order: the oldest coding is not the first one.
        (md / "alpha.annot.json").write_text(json.dumps([
            coding("late", "tools", 40), coding("early", "sim", 5),
            coding("middle", "tools", 20), coding("other", "safety", 30)]), encoding="utf-8")
        server = support.local_server(self, project)
        b.call("Emulation.setDeviceMetricsOverride", width=1300, height=800, deviceScaleFactor=1, mobile=False)
        self.addCleanup(lambda: b.call("Emulation.clearDeviceMetricsOverride"))
        b.go(f"http://localhost:{server.port}/?file=alpha.md")
        self.addCleanup(lambda: b.js("localStorage.removeItem('code-qda.used-codes-only')"))
        b.wait_for("new Set([...document.querySelectorAll('#text-display .coded')].flatMap(e => e.dataset.ids.split(' '))).size === 4")
        row = '#code-list .code-group[data-code-id="{}"] > .code-label'.format
        names = "[...document.querySelectorAll('#code-list .code-name')].map(e => e.textContent)"
        position = "document.querySelector('.stepper-position').textContent"
        stepper = "document.getElementById('passage-stepper')"
        menu = "document.getElementById('passages-menu')"
        items = "[...document.querySelectorAll('.passages-item .passages-quote')].map(e => e.textContent.match(/run (\\d+)/)[1]).join()"
        on = """(() => { const [range] = CSS.highlights.get('current-passage') || [];
            return range ? range.toString().match(/run (\\d+)/)[1] : null; })()"""
        b.js("document.getElementById('collapse-codes-btn').click()")
        self.assertEqual(b.js(names), ["Spare", "Tools", "Simulator", "Idle", "Safety"])
        self.assertNotIn("logged", b.js("document.getElementById('code-list').textContent"))
        self.assertEqual(b.js("document.getElementById('passages-count').textContent"), "4")

        # The name goes to the first passage of the branch, then steps and wraps.
        self.press(row("tools") + " .code-name")
        self.assertEqual((b.js(position), b.js(on)), ("1 of 3", "5"))
        self.assertTrue(b.js("""(() => { const r = document.querySelector('.coded[data-ids~="early"]').getBoundingClientRect();
            return r.top > document.getElementById('file-bar').getBoundingClientRect().bottom && r.bottom < innerHeight; })()"""))
        seen = []
        for _ in range(3):
            b.js("document.querySelector('.stepper-next').click()")
            seen.append((b.js(position), b.js(on)))
        self.assertEqual(seen, [("2 of 3", "20"), ("3 of 3", "40"), ("1 of 3", "5")])
        b.js("document.querySelector('.stepper-previous').click()")
        self.assertEqual(b.js(on), "40")

        # The count lists the same passages, in the same order.
        self.press(row("tools") + " button.code-count")
        self.assertTrue(b.js(f"{menu}.open"))
        self.assertEqual((b.js(items), b.js("document.querySelector('.passages-code').value")), ("5,20,40", "tools"))
        self.assertIn("run 40", b.js("document.querySelector('.passages-item[aria-current]').textContent"))
        # A search ignores line breaks and the style of apostrophe.
        self.assertTrue(b.js("document.activeElement.matches('.passages-search')"))
        b.call("Input.insertText", text="it's logged on run 2")
        self.assertEqual(b.js(items), "20")
        self.assertEqual(b.js("document.querySelector('.passages-status').textContent"), "1 of 3 passages")
        b.call("Input.insertText", text="zzz")
        self.assertEqual((b.js(items), b.js(position)), ("", "No matches"))
        b.js("""(() => { const s = document.querySelector('.passages-search'); s.value = '';
            s.dispatchEvent(new Event('input'));
            const code = document.querySelector('.passages-code'); code.value = '';
            code.dispatchEvent(new Event('change')); })()""")
        self.assertEqual(b.js(items), "5,20,30,40")
        self.press(".passages-item:nth-child(3)")
        self.assertFalse(b.js(f"{menu}.open"))
        self.assertEqual((b.js(position), b.js(on)), ("3 of 4", "30"))
        self.press("#passages-menu summary")
        self.send_key("Escape", "Escape", 27)
        self.assertFalse(b.js(f"{menu}.open"))

        # Removing the current coding keeps the stepper's place in the text.
        b.js("document.querySelector('.coded[data-ids~=\"other\"]').click()")
        b.wait_for("!document.getElementById('annotation-card').hidden")
        # Choosing the code on the card shows it in the codebook.
        self.press("#annotation-card .annotation-code-button")
        self.assertTrue(b.js(f"document.querySelector({json.dumps(row('safety'))}).classList.contains('code-flash')"))
        b.js("document.querySelector('#annotation-card .annotation-remove').click()")
        self.assertEqual((b.js(position), b.js(on)), ("– of 3", None))
        b.js("document.querySelector('.stepper-next').click()")
        self.assertEqual((b.js(position), b.js(on)), ("3 of 3", "40"))
        # Closing it does not move the text.
        top = "document.getElementById('text-display').getBoundingClientRect().top"
        before = b.js(top)
        b.js("document.querySelector('.stepper-close').click()", settle=0.3)
        self.assertLess(abs(b.js(top) - before), 1.5)
        self.assertEqual((b.js(f"{stepper}.hidden"), b.js(on)), (True, None))

        # Used here: only the codes applied in this document, and their parents.
        self.press("#used-codes-btn")
        self.assertEqual(b.js(names), ["Tools", "Simulator"])
        b.go(f"http://localhost:{server.port}/?file=alpha.md")
        b.wait_for("new Set([...document.querySelectorAll('#text-display .coded')].flatMap(e => e.dataset.ids.split(' '))).size === 3")
        self.assertEqual(b.js("document.getElementById('used-codes-btn').getAttribute('aria-pressed')"), "true")
        b.js("""(() => { const s = document.getElementById('code-search'); s.value = 'spare';
            s.dispatchEvent(new Event('input', {bubbles: true})); })()""")
        self.assertIn("No matching codes used here.", b.js("document.getElementById('code-list').textContent"))
        self.press(".show-all-codes")
        self.assertEqual(b.js(names), ["Spare"])
        # A new code is used nowhere yet: the filter gives way to show it.
        self.press("#used-codes-btn")
        b.js("window.prompt = () => 'Fresh'; document.getElementById('add-code-btn').click()")
        self.assertIn("Fresh", b.js(names))
        self.assertEqual(b.js("document.getElementById('used-codes-btn').getAttribute('aria-pressed')"), "false")

        # Another document starts without a stepper.
        self.press(row("tools") + " .code-name")
        self.assertFalse(b.js(f"{stepper}.hidden"))
        b.js("[...document.querySelectorAll('.file-item')].find(e => e.textContent.includes('beta')).click()")
        b.wait_for("document.getElementById('file-bar-name').textContent === 'beta.md'")
        self.assertTrue(b.js(f"{stepper}.hidden"))

    def test_single_passage(self):
        project = support.fixture_project(support.temp_dir(self), stems=())
        md = project.md_dir
        directory = md / "Essentials of Immigration Law"
        directory.mkdir()
        (md / "codes.json").write_text(json.dumps([
            dict(id="root", name="Restrictionism", color="#fdbf6f"),
        ]))
        text = ("## Page 18\n\nThe previous section covered **admission procedures**.\n\n"
                "### Restrictionism—Turn of the Century\n\n"
                "The debate over immigration turned to *who could enter* and under what conditions.")
        (directory / "Ch1_Admin.md").write_text(text)
        start = text.index("Restrictionism")
        (directory / "Ch1_Admin.annot.json").write_text(json.dumps([
            dict(id="selected", codeId="root", text="Restrictionism", start=start, end=start + 14)
        ]))
        b = self.browser
        server = support.local_server(self, project)
        self.addCleanup(b.call, "Emulation.clearDeviceMetricsOverride")
        b.call("Emulation.setDeviceMetricsOverride", width=390, height=844, deviceScaleFactor=1, mobile=True)
        b.go(f"http://localhost:{server.port}/")
        b.js("""window.find = s => document.querySelector(s);
            find('.code-group[data-code-id="root"] > .code-label').click()""")
        b.wait_for("find('.passage-stats')?.innerText === '1 passage · 1 document'")
        self.assertEqual(b.js("find('.instance-card h3 mark').innerText"), "Restrictionism")
        self.assertEqual(b.js("find('.passage-folder').innerText"), directory.name)
        self.assertEqual(b.js("find('.instance-card em').innerText"), "who could enter")
        self.assertIsNone(b.js("find('.passage-pin, .passage-filters, .passage-distribution')"))
        b.js("find('.passage-context').click()")
        self.assertIsNone(b.js("find('.instance-card em')"))
        self.assertEqual(b.js("find('.instance-card h3 mark').innerText"), "Restrictionism")
        b.js("find('.passage-memo button').click(); find('#memo-field').value = 'New memo'; find('#memo-save').click()")
        b.wait_for("find('.passage-memo details')?.innerText.includes('New memo')")
        b.js("find('.instance-card h3 mark').click()")
        b.wait_for("location.search.includes('Ch1_Admin') && find('.coded') !== null")

    def test_passage_review(self):
        b = self.browser
        project = support.fixture_project(support.temp_dir(self), stems=("Ch1_Admin", "Ch2_History"))
        md = project.md_dir
        (md / "codes.json").write_text(json.dumps([
            dict(id="root", name="Restrictionism", color="#fdbf6f",
                 memo="Arguments for limiting immigration, including quotas and exclusions."),
            dict(id="child", name="Quotas", parentId="root"),
            dict(id="other", name="Labor", color="#1f78b4"),
            dict(id="more", name="Policy", color="#33a02c"),
        ]))
        text = ("## Page 5\n\n# Turn of the Century\n\nThe debate shifted toward national policy.\n\n"
                "Support for **restrictionism** grew among *labor* groups.\n\n"
                "Later, the legislature introduced quotas.\n\nA new debate began.")
        def ann(key, code, quote):
            start = text.index(quote)
            return dict(id=key, codeId=code, text=quote, start=start, end=start + len(quote))
        hit = ann("a", "root", "restrictionism")
        for stem in ("Ch1_Admin", "Ch2_History"):
            (md / f"{stem}.md").write_text(text)
            items = [ann("b", "child", "quotas")]
            if stem == "Ch1_Admin":
                items.extend([hit, ann("c", "child", "restrictionism"), ann("d", "other", "restrictionism")])
            else:
                items.append(ann("overlap", "other", "introduced quotas"))
            (md / f"{stem}.annot.json").write_text(json.dumps(items))
        (md / "Ch1_Admin.notes.json").write_text(json.dumps([
            dict(hit, id="thread", entries=[
                dict(id="first", by="Alice", ts="2026-08-01", body="Check this against the definition.")])
        ]))
        server = support.local_server(self, project)
        self.addCleanup(b.call, "Emulation.clearDeviceMetricsOverride")
        b.call("Emulation.setDeviceMetricsOverride", width=390, height=844, deviceScaleFactor=1, mobile=True)
        b.go(f"http://localhost:{server.port}/")
        b.js("""window.find = s => document.querySelector(s);
            window.clickText = (s, label) => [...document.querySelectorAll(s)].find(x => x.textContent === label).click();
            find('.code-group[data-code-id="root"] > .code-label').click()""")
        b.wait_for("document.querySelectorAll('.instance-card').length === 3")
        self.assertEqual(b.js("find('.passage-stats').innerText"), "3 passages · 2 documents · 4 codings · 1 note")
        self.assertEqual(b.js("find('.instance-card strong mark').innerText"), "restrictionism")
        self.assertEqual(b.js("find('.instance-card em').innerText"), "labor")
        self.assertEqual(b.js("document.querySelectorAll('.passage-track i').length"), 3)
        self.assertEqual(b.js("document.querySelectorAll('.passage-doc').length"), 2)
        self.assertTrue(b.js("find('#main').scrollWidth <= find('#main').clientWidth"))
        b.js("find('.passage-doc summary').click()")
        self.assertFalse(b.js("find('.passage-doc').open"))
        b.js("find('.passage-row').click()")
        self.assertTrue(b.js("find('.passage-doc').open"))
        b.js("find('#main').scrollTop = 0")
        b.js("find('.passage-memo button').click(); find('#memo-field').value = 'Revised'; find('#memo-save').click()")
        b.wait_for("find('.passage-memo details').innerText.includes('Revised')")
        b.js("find('.passage-filters input').click()")
        self.assertEqual(b.js("document.querySelectorAll('.instance-card').length"), 1)
        b.js("find('.passage-filters input').click(); clickText('.passage-tags button', 'Labor')")
        self.assertEqual(b.js("document.querySelectorAll('.instance-card').length"), 1)
        b.js("clickText('.passage-filters button', 'All 3'); clickText('.passage-tags button', 'Overlaps · Labor')")
        self.assertEqual(b.js("document.querySelectorAll('.instance-card').length"), 1)
        self.assertIn("Ch2_History", b.js("find('.passage-doc summary').innerText"))
        b.js("clickText('.passage-filters button', 'All 3'); find('.passage-context').click()")
        self.assertIn("debate shifted", b.js("find('.instance-card-text').innerText"))
        self.assertEqual(b.js("find('.instance-card strong mark').innerText"), "restrictionism")
        b.js("find('.passage-notes summary').click()")
        self.assertIn("Alice", b.js("find('.passage-notes').innerText"))
        b.js("find('#main').scrollTop = 180; find('.passage-notes button').click()")
        b.wait_for("find('.note-back') !== null")
        b.js("find('.note-back').click()")
        b.wait_for("find('.passage-notes')?.open")
        self.assertAlmostEqual(b.js("find('#main').scrollTop"), 180, delta=2)
        b.js("find('.passage-pin').click(); find('.passage-doc:last-child .passage-pin').click(); "
             "clickText('.passage-tray button','Compare')")
        self.assertEqual(b.js("document.querySelectorAll('.passage-compare article').length"), 2)
        b.call("Emulation.setDeviceMetricsOverride", width=1200, height=850, deviceScaleFactor=1, mobile=False)
        self.assertTrue(b.js("find('.passage-compare section:last-child').offsetLeft > find('.passage-compare section').offsetLeft"))
        b.js("find('.instance-card strong mark').click()")
        b.wait_for("location.search.includes('Ch1_Admin') && find('.coded') !== null")
        b.js("history.back()")
        b.wait_for("document.querySelectorAll('.passage-compare article').length === 2")
        self.assertIn("debate shifted", b.js("find('.instance-card-text').innerText"))
        b.js("""clickText('.passage-tray button', 'Clear'); clickText('.passage-actions button', 'Recode');
            const target = find('.passage-recode select:last-of-type');
            target.value = 'more'; target.dispatchEvent(new Event('change'));
            find('.passage-recode button').click()""")
        b.wait_for("find('.passage-stats')?.innerText.includes('3 passages · 2 documents · 1 note')")
        b.js("find('.passage-filters input').click()")
        self.assertIsNone(b.js("find('.instance-card')"))

    def test_codebook_map(self):
        """With no transcript open, the sidebar opens folded and the main pane
        draws the codebook, as a treemap or a grid, which can be reshaped there
        and saves to codes.json."""
        b = self.browser
        b.call("Emulation.setDeviceMetricsOverride", width=1280, height=800, deviceScaleFactor=1, mobile=False)
        self.addCleanup(b.call, "Emulation.clearDeviceMetricsOverride")
        project = support.fixture_project(support.temp_dir(self))
        md = project.md_dir
        (md / "codes.json").write_text(json.dumps([
            {"id": "code-root1", "name": "Tools", "parentId": None, "order": 0, "color": "#1a73e8"},
            {"id": "sheet", "name": "Spreadsheet", "parentId": "code-root1", "order": 0},
            {"id": "formulas", "name": "Formulas", "parentId": "sheet", "order": 0},
            {"id": "notebook", "name": "Notebook", "parentId": "code-root1", "order": 1},
            {"id": "loss", "name": "Data loss", "parentId": None, "order": 1, "color": "#e31a1c"},
        ]), encoding="utf-8")
        annotations = json.loads((md / "alpha.annot.json").read_text())
        annotations.append(dict(annotations[0], id="ann-2", codeId="formulas"))
        (md / "alpha.annot.json").write_text(json.dumps(annotations))

        def codes():
            return {node["id"]: node for node in json.loads((md / "codes.json").read_text())}

        def wait_saved(check):
            for _ in range(40):
                if check(codes()):
                    return
                b.drain(0.2)
            self.fail(f"codes.json never changed as expected: {codes()}")

        def choose(label):
            b.js(f"[...document.querySelectorAll('.map-segmented button')]"
                 f".find(button => button.textContent === {json.dumps(label)}).click()")

        def set_map_option(name, value):
            b.js(f"""(() => {{ const select = document.querySelector('.map-setting select[name={json.dumps(name)}]');
                select.focus(); select.value = {json.dumps(value)};
                select.dispatchEvent(new Event('change', {{bubbles: true}})); }})()""")
            self.assertEqual(b.js("document.activeElement.name"), name)

        server = support.local_server(self, project)
        b.go(f"http://localhost:{server.port}/")
        # The treemap first: every code a tile, nested in its parent's.
        b.wait_for("document.querySelectorAll('#codebook-map .map-tile').length === 5")
        self.assertEqual(b.js("getComputedStyle(document.getElementById('empty-state')).display"), "none")
        self.assertIn("5 codes · 2 categories · 2 coded passages · 2 unused",
                      b.js("document.querySelector('.map-summary').textContent"))
        self.assertTrue(b.js("document.getElementById('codebook-map-help').hidden"))
        self.assertLessEqual(b.js("document.getElementById('main').scrollHeight"),
                             b.js("document.getElementById('main').clientHeight"), "the treemap fits the pane")
        item = "document.querySelector('.map-item[data-code-id=\"{}\"]')".format
        box = "{}.getBoundingClientRect()".format
        self.assertTrue(b.js(f"""(() => {{ const outer = {box(item('code-root1'))}, inner = {box(item('formulas'))};
            return inner.left >= outer.left && inner.right <= outer.right
                && inner.top >= outer.top && inner.bottom <= outer.bottom; }})()"""))
        # Passages set the area: Tools holds both, Data loss none.
        self.assertGreater(b.js(f"{box(item('code-root1'))}.width * {box(item('code-root1'))}.height"),
                           3 * b.js(f"{box(item('loss'))}.width * {box(item('loss'))}.height"))
        self.assertTrue(b.js(f"{item('loss')}.classList.contains('unused')"))
        # The sidebar shows the categories alone.
        self.assertFalse(b.js("Boolean(document.querySelector('#code-list [data-code-id=\"sheet\"]'))"))
        self.assertEqual(b.js("document.querySelector('#code-list .tree-toggle').textContent"), "▸")

        # A branch's open ground zooms in; the trail leads back out.
        b.js(f"{item('sheet')}.click()")
        b.wait_for("document.querySelectorAll('.map-crumb').length === 3")
        self.assertEqual(b.js("[...document.querySelectorAll('.map-tile')].map(t => t.dataset.codeId).join()"),
                         "formulas")
        b.js("document.querySelector('.map-crumb').click()")
        b.wait_for("document.querySelectorAll('.map-tile').length === 5")

        b.js("""window.dragCode = (from, to, where = 'inside') => {
            const target = typeof to === 'string' ? (() => {
                const item = document.querySelector(`.map-item[data-code-id="${to}"]`);
                return item.querySelector('.map-node') || item;
            })() : to;
            const sourceItem = document.querySelector(`.map-item[data-code-id="${from}"]`);
            const source = sourceItem.querySelector('.map-node') || sourceItem, dataTransfer = new DataTransfer();
            source.dispatchEvent(new DragEvent('dragstart', {bubbles: true, dataTransfer}));
            const r = target.getBoundingClientRect();
            const y = where === 'before' ? r.top + 2 : where === 'after' ? r.bottom - 2 : r.top + r.height / 2;
            const at = {bubbles: true, cancelable: true, dataTransfer, clientX: r.left + 8, clientY: y};
            const accepted = !target.dispatchEvent(new DragEvent('dragover', at));
            target.dispatchEvent(new DragEvent('drop', at));
            source.dispatchEvent(new DragEvent('dragend', {bubbles: true, dataTransfer}));
            return accepted;
        }""")
        self.assertFalse(b.js("dragCode('code-root1', 'formulas')"), "not into its own subtree")
        self.assertTrue(b.js("dragCode('notebook', 'loss')"))
        wait_saved(lambda c: c["notebook"]["parentId"] == "loss")
        self.assertTrue(b.js("dragCode('notebook', document.querySelector('.map-crumb'))"))   # onto All codes
        wait_saved(lambda c: c["notebook"]["parentId"] is None)
        b.wait_for(f"{item('notebook')}?.classList.contains('category')")
        self.assertTrue(b.js("dragCode('notebook', 'code-root1')"))
        wait_saved(lambda c: c["notebook"]["parentId"] == "code-root1")

        # Help opens on demand and follows the settings through redraws.
        help_button = "document.querySelector('.map-help-button')"
        help_panel = "document.getElementById('codebook-map-help')"
        b.js(f"{help_button}.focus(); {help_button}.click()")
        self.assertTrue(b.js(f"document.activeElement === {help_button}"))
        self.assertFalse(b.js(f"{help_panel}.hidden"))
        self.assertEqual(b.js(f"{help_button}.getAttribute('aria-expanded')"), "true")
        self.assertIn("coded passages", b.js(f"{help_panel}.textContent"))
        set_map_option("size", "codes")
        self.assertIn("number of codes", b.js(f"{help_panel}.textContent"))
        self.assertEqual(b.js("JSON.parse(localStorage.getItem('code-qda.codebook-map')).size"), "codes")

        # Largest first, Tools leads; by color, a frame per color in palette
        # order, so Data loss (a palette red) leads Tools (a color outside it).
        left = "{}.getBoundingClientRect().left".format
        self.assertFalse(b.js("Boolean(document.querySelector('.map-group'))"))
        self.assertLess(b.js(left(item('code-root1'))), b.js(left(item('loss'))))
        set_map_option("arrange", "color")
        b.wait_for("document.querySelectorAll('.map-group').length === 2")
        self.assertEqual(b.js("[...document.querySelectorAll('.map-group')].map(g => g.dataset.color).join()"),
                         "#e31a1c,#1a73e8")
        self.assertLess(b.js(left(item('loss'))), b.js(left(item('code-root1'))))
        self.assertIn("framed by color", b.js(f"{help_panel}.textContent"))
        self.assertEqual(b.js("JSON.parse(localStorage.getItem('code-qda.codebook-map')).arrange"), "color")

        # The grid: a card per category, its codes indented beneath.
        choose("Grid")
        b.wait_for("document.querySelectorAll('#codebook-map .map-card').length === 2")
        self.assertFalse(b.js(f"{help_panel}.hidden"))
        self.assertIn("top or bottom edge", b.js(f"{help_panel}.textContent"))
        self.assertEqual(b.js("document.querySelectorAll('.map-setting').length"), 0)
        b.js(f"{help_button}.click()")
        self.assertTrue(b.js(f"{help_panel}.hidden"))
        b.wait_for(f"Boolean({item('notebook')})")
        self.assertEqual(b.js(f"{item('formulas')}.dataset.depth"), "3")
        b.js(f"{item('sheet')}.querySelector('.map-toggle').click()")
        self.assertFalse(b.js(f"Boolean({item('formulas')})"))
        self.assertEqual(b.js(f"{item('sheet')}.querySelector('.map-toggle').textContent"), "+1")
        b.js(f"{item('sheet')}.querySelector('.map-toggle').click()")
        self.assertTrue(b.js(f"Boolean({item('formulas')})"))
        # No hover bar on the grid's rows: on a phone a tap would summon it.
        self.assertEqual(b.js("document.querySelectorAll('.map-grid .map-actions').length"), 0)

        self.assertTrue(b.js("dragCode('notebook', 'sheet')"))
        wait_saved(lambda c: c["notebook"]["parentId"] == "sheet")
        b.wait_for(f"{item('notebook')}?.dataset.depth === '3'")
        # A category's edge places a code among the categories.
        self.assertTrue(b.js("dragCode('formulas', 'loss', 'after')"))
        wait_saved(lambda c: c["formulas"]["parentId"] is None)
        b.wait_for("document.querySelectorAll('.map-node.category').length === 3")
        roots = "[...document.querySelectorAll('.map-node.category')].map(n => n.parentElement.dataset.codeId).join()"
        self.assertEqual(b.js(roots), "loss,formulas,code-root1")
        self.assertTrue(b.js("dragCode('loss', 'code-root1', 'after')"))
        b.wait_for(f"{roots} === 'formulas,code-root1,loss'")
        self.assertTrue(codes()["loss"].get("manualOrder"))

        # A code's passages replace the map, and lead back to it.
        b.js(f"{item('code-root1')}.querySelector('.map-name').click()")
        b.wait_for("document.querySelectorAll('.instance-card').length === 1")
        self.assertTrue(b.js("document.getElementById('codebook-map').hidden"))
        b.js("document.querySelector('.instance-list-back').click()")
        b.wait_for(f"!document.getElementById('codebook-map').hidden && {item('code-root1')}"
                   ".querySelector('.map-node').classList.contains('flash')")
        self.assertEqual(b.js("document.getElementById('text-display').textContent"), "")

        # F2 renames in place.
        b.js(f"""{item('code-root1')}.querySelector('.map-name')
            .dispatchEvent(new KeyboardEvent('keydown', {{key: 'F2', bubbles: true}}))""")
        self.assertEqual(b.js("document.activeElement.className"), "map-rename")
        b.js("""(() => { const input = document.activeElement; input.value = 'Tooling';
            input.dispatchEvent(new KeyboardEvent('keydown', {key: 'Enter', bubbles: true})); })()""")
        wait_saved(lambda c: c["code-root1"]["name"] == "Tooling")
        b.wait_for(f"{item('code-root1')}.querySelector('.map-name').textContent === 'Tooling'")

        # Searching the sidebar dims the rest of the map, in either view.
        b.js("""(() => { const search = document.getElementById('code-search'); search.value = 'loss';
            search.dispatchEvent(new Event('input')); })()""")
        self.assertTrue(b.js(f"{item('code-root1')}.classList.contains('dim')"))
        self.assertFalse(b.js(f"{item('loss')}.classList.contains('dim')"))
        choose("Treemap")
        b.wait_for(f"{item('code-root1')}?.classList.contains('map-tile')")
        self.assertTrue(b.js(f"{item('code-root1')}.classList.contains('dim')"))
        self.assertFalse(b.js(f"{item('loss')}.classList.contains('dim')"))
        frame = "document.querySelector('.map-group[data-color=\"{}\"]').classList.contains('dim')".format
        self.assertTrue(b.js(frame("#1a73e8")))
        self.assertFalse(b.js(frame("#e31a1c")))

        # The x in the search box clears it, undims the map and hides itself.
        clear = "document.getElementById('code-search-clear')"
        self.assertTrue(b.js(f"getComputedStyle({clear}).display !== 'none'"))
        b.js(f"{clear}.click()")
        self.assertEqual(b.js("document.getElementById('code-search').value"), "")
        self.assertEqual(b.js("document.activeElement.id"), "code-search")
        self.assertFalse(b.js(f"{item('code-root1')}.classList.contains('dim')"))
        self.assertEqual(b.js(f"getComputedStyle({clear}).display"), "none")

        # The toolbar wraps inside a narrow pane, including with help open.
        b.call("Emulation.setDeviceMetricsOverride", width=520, height=800, deviceScaleFactor=1, mobile=False)
        b.js(f"{help_button}.click()")
        self.assertTrue(b.js("""(() => { const header = document.querySelector('.map-header');
            return header.scrollWidth <= header.clientWidth; })()"""))

    def test_codebook_map_on_phone(self):
        """A phone gets a compact header, and a treemap of one level at a time
        whose names all fit whole, with the smallest codes further down."""
        b = self.browser
        b.call("Emulation.setDeviceMetricsOverride", width=390, height=740, deviceScaleFactor=1, mobile=True)
        self.addCleanup(b.call, "Emulation.clearDeviceMetricsOverride")
        project = support.fixture_project(support.temp_dir(self))
        md = project.md_dir
        template = json.loads((md / "alpha.annot.json").read_text())[0]
        names = ["experimental design", "factors", "Experiments", "Tools", "Models", "experimentation", "Manual steps",
                 "Workarounds", "Collaboration", "Process", "Tasks", "Comments", "Wish list", "confounders",
                 "Facts learned", "mock data", "Data loss", "Highlight", "Quotes"]
        weights = [9, 14, 7, 5, 5, 5, 3, 3, 2, 2, 2, 2, 2, 1, 1, 1, 1, 1, 1]
        codes = [{"id": f"cat{i}", "name": name, "parentId": None, "order": i, "color": "#a6cee3"}
                 for i, name in enumerate(names)]
        codes.append({"id": "factorial", "name": "factorial", "parentId": "cat0", "order": 0})
        counts = {f"cat{i}": weight for i, weight in enumerate(weights)} | {"factorial": 11}
        (md / "codes.json").write_text(json.dumps(codes), encoding="utf-8")
        (md / "alpha.annot.json").write_text(json.dumps(
            [dict(template, id=f"{code}-{n}", codeId=code) for code, count in counts.items() for n in range(count)]))
        server = support.local_server(self, project)

        def click(selector):
            b.js(f"document.querySelector({json.dumps(selector)}).click()")

        def tiles():
            return b.js("[...document.querySelectorAll('.map-tile')].map(t => t.dataset.codeId ?? 'own')")

        crumbs = "[...document.querySelectorAll('.map-crumb')].map(c => c.firstChild.textContent).join(' > ')"
        for width in (390, 320):
            with self.subTest(width=width):
                b.call("Emulation.setDeviceMetricsOverride", width=width, height=740, deviceScaleFactor=1, mobile=True)
                b.go(f"http://localhost:{server.port}/")
                b.wait_for("document.querySelectorAll('.map-tile').length > 3")
                # The sidebar's button, title and help share a line.
                middles = b.js("""['#sidebar-toggle', '.map-header h2', '.map-help-button'].map(s => {
                    const r = document.querySelector(s).getBoundingClientRect(); return (r.top + r.bottom) / 2; })""")
                self.assertLess(max(middles) - min(middles), 2)
                # Help is at the far end, in line with the map.
                self.assertEqual(*b.js("""['.map-help-icon', '.map-treemap'].map(s =>
                    Math.round(document.querySelector(s).getBoundingClientRect().right))"""))
                self.assertLess(b.js("document.querySelector('.map-treemap').getBoundingClientRect().top"), 140)
                self.assertEqual(b.js("""(() => { const m = document.getElementById('main');
                    return m.scrollWidth - m.clientWidth; })()"""), 0)
                self.assertEqual(b.js("""[...document.querySelectorAll('.map-tile')].filter(tile => {
                    const label = tile.querySelector('.map-label'), r = tile.getBoundingClientRect();
                    const text = tile.querySelector('.map-name-text');
                    return label.scrollWidth > label.clientWidth || label.scrollHeight > label.clientHeight
                        || text.scrollHeight > text.clientHeight || text.scrollWidth > text.clientWidth
                        || r.width < 43 || r.height < 43 || !tile.querySelector('.map-count');
                }).map(tile => tile.textContent)"""), [])
                # Every code is on the one page, none over another, and the map scrolls to them.
                self.assertEqual(sorted(tiles()), sorted(f"cat{i}" for i in range(len(names))))
                self.assertEqual(b.js("""(() => {
                    const map = document.querySelector('.map-treemap').getBoundingClientRect();
                    const boxes = [...document.querySelectorAll('.map-tile')].map(t => t.getBoundingClientRect());
                    return boxes.filter((a, i) => a.bottom > map.bottom + 1 || a.right > map.right + 1
                        || boxes.some((c, j) => j > i && a.left < c.right - 1 && c.left < a.right - 1
                            && a.top < c.bottom - 1 && c.top < a.bottom - 1)).length; })()"""), 0)
                self.assertTrue(b.js("""(() => { const m = document.getElementById('main');
                    return m.scrollHeight > m.clientHeight; })()"""))
                # The small codes get room for their names, not a scale of their own.
                self.assertTrue(b.js("""(() => { const areas = [...document.querySelectorAll('.map-tile')]
                    .map(t => t.offsetWidth * t.offsetHeight);
                    return areas.at(-1) < Math.max(...areas) / 2; })()"""))

        # Coming back from a code far down the map returns to it.
        last = tiles()[-1]
        in_view = f"""(() => {{ const m = document.getElementById('main').getBoundingClientRect();
            const r = document.querySelector('.map-tile[data-code-id="{last}"]').getBoundingClientRect();
            return r.top >= m.top && r.bottom <= m.bottom + 1; }})()"""
        self.assertFalse(b.js(in_view))
        click(f'.map-tile[data-code-id="{last}"]')
        b.wait_for("document.getElementById('codebook-map').hidden && Boolean(document.querySelector('.instance-list-back'))")
        click(".instance-list-back")
        b.wait_for(f"document.querySelector('.map-tile.flash')?.dataset.codeId === {json.dumps(last)}")
        self.assertTrue(b.js(in_view))

        # A branch opens; its own passages are a tile beside its codes.
        click('.map-tile[data-code-id="cat0"]')
        self.assertEqual(b.js(crumbs), "All codes > experimental design")
        self.assertEqual(tiles(), ["factorial", "own"])
        click(".map-tile.own")
        b.wait_for("document.getElementById('codebook-map').hidden && Boolean(document.querySelector('.instance-list-back'))")
        click(".instance-list-back")
        b.wait_for("!document.getElementById('codebook-map').hidden")
        self.assertEqual(b.js(crumbs), "All codes > experimental design")

        # The settings wait behind Options, which does not lay the map out anew.
        click(".map-crumb")
        # A branch shows its codes inside it, to scale: 11 of its 20 passages.
        nested = b.js("""(() => { const nest = document.querySelector('.map-tile[data-code-id="cat0"] .map-nest');
            const box = nest.getBoundingClientRect(), tile = nest.closest('.map-tile').getBoundingClientRect();
            return {name: nest.innerText.trim(), share: box.width * box.height / (tile.width * tile.height),
                inside: box.left > tile.left && box.right < tile.right && box.top > tile.top && box.bottom < tile.bottom}; })()""")
        self.assertRegex(nested["name"], r"^factorial\s*11$")
        self.assertTrue(nested["inside"])
        self.assertFalse(b.js("""[...document.querySelectorAll('.map-tile:has(.map-nest)')].some(tile =>
            tile.querySelector('.map-label').getBoundingClientRect().bottom - 7
                > Math.min(...[...tile.querySelectorAll('.map-nest')].map(n => n.getBoundingClientRect().top)))"""))
        self.assertTrue(0.35 < nested["share"] < 0.6, nested)
        height = b.js("document.querySelector('.map-treemap').offsetHeight")
        self.assertTrue(b.js("document.getElementById('codebook-map-options').hidden"))
        click(".map-options-button")
        self.assertEqual(b.js("document.querySelectorAll('#codebook-map-options select').length"), 2)
        self.assertEqual(b.js("document.querySelector('.map-treemap').offsetHeight"), height)
        # Sideways, the controls join the title's row; a tablet keeps the row
        # and gets the full treemap.
        b.call("Emulation.setTouchEmulationEnabled", enabled=True)
        self.addCleanup(b.call, "Emulation.setTouchEmulationEnabled", enabled=False)
        for width, height, phone in ((844, 390, True), (1024, 768, False)):
            with self.subTest(width=width):
                b.call("Emulation.setDeviceMetricsOverride", width=width, height=height, deviceScaleFactor=1, mobile=True)
                b.js("document.getElementById('sidebar-toggle').click()") if phone else None
                b.wait_for(f"Boolean(document.querySelector('.map-bar.wide')) && Boolean(document.querySelector('.map-tile'))"
                           f" && Boolean(document.querySelector('.map-tile.phone')) === {json.dumps(phone)}")
                boxes = b.js("""['#sidebar-toggle', '.map-header h2', '.map-segmented', '.map-help-icon', '.map-treemap'].map(s => { const r = document.querySelector(s).getBoundingClientRect();
                    return {left: r.left, right: r.right, middle: (r.top + r.bottom) / 2}; })""")
                middles = [box["middle"] for box in boxes[:-1]]
                self.assertLess(max(middles) - min(middles), 2)
                self.assertAlmostEqual(boxes[0]["left"], boxes[-1]["left"], delta=1)
                self.assertAlmostEqual(boxes[3]["right"], boxes[-1]["right"], delta=1)
                # A finger resting on a tile, or tapping it, brings up no actions; a mouse does.
                x, y = b.js("""(() => { const r = document.querySelector('.map-tile .map-name').getBoundingClientRect();
                    return [r.left + 5, r.top + 5]; })()""")
                opened = "Boolean(document.querySelector('.map-actions:popover-open'))"
                b.call("Input.dispatchTouchEvent", type="touchStart", touchPoints=[{"x": x, "y": y}])
                b.drain(0.6)
                self.assertFalse(b.js(opened))
                b.js("document.querySelector('.map-tile .map-name').focus()")
                self.assertFalse(b.js(opened))
                b.js("document.activeElement.blur()")
                b.call("Input.dispatchTouchEvent", type="touchCancel", touchPoints=[])
                b.call("Input.dispatchMouseEvent", type="mouseMoved", x=x, y=y)
                b.wait_for(opened)
                b.call("Input.dispatchMouseEvent", type="mouseMoved", x=2, y=2)
                b.wait_for("!" + opened)
        # New codes come from the sidebar, whose + cannot wait for a hover here.
        self.assertNotEqual(b.js("getComputedStyle(document.getElementById('add-code-btn')).color"), "rgba(0, 0, 0, 0)")
        b.js("localStorage.removeItem('code-qda.sidebar-hidden')")
        # The overview is light whatever the reading theme, its pinned row too.
        for theme in ("light", "warm", "dark"):
            b.js(f"document.getElementById('main').dataset.readingTheme = {json.dumps(theme)}")
            self.assertEqual(b.js("[document.querySelector('.map-bar'), document.body].map(e => getComputedStyle(e).backgroundColor)"),
                             ["rgb(250, 250, 250)"] * 2, theme)
        # Safari takes its toolbar's color from fixed elements: none may be dark.
        self.assertEqual(b.js("getComputedStyle(document.body, '::before').backgroundColor"),
                         b.js("getComputedStyle(document.body).backgroundColor"))
        self.assertEqual(b.js("getComputedStyle(document.getElementById('sidebar-backdrop')).backgroundColor"),
                         "rgba(0, 0, 0, 0)")

    def test_phone_treemap_opens_a_tile_as_it_was_drawn(self):
        """The codes drawn inside a closed tile keep their places when it opens:
        what was to the left stays left, and what was above stays above."""
        b = self.browser
        self.addCleanup(b.call, "Emulation.clearDeviceMetricsOverride")
        project = support.fixture_project(support.temp_dir(self))
        md = project.md_dir
        template = json.loads((md / "alpha.annot.json").read_text())[0]
        specs = [("design", "experimental design", None, 11), ("factorial", "factorial", "design", 9),
                 ("fractional", "fractional", "factorial", 3), ("response", "response", "design", 2),
                 ("contours", "response contours", "response", 1), ("experiments", "Experiments", None, 12),
                 ("screening", "screening experiment", "experiments", 3), ("example", "Example", "experiments", 2),
                 ("process", "Process", None, 2), ("optimize", "optimize", "process", 2),
                 ("examples", "Examples", "process", 1), ("steps", "steps", "process", 1),
                 ("factors", "factors", None, 12), ("interaction", "interaction", "factors", 6),
                 ("variables", "variables", "factors", 3), ("levels", "levels", "factors", 2),
                 ("tools", "Tools", None, 0), ("jmp", "JMP", "tools", 2), ("excel", "Excel", "tools", 1),
                 ("python", "Python", "tools", 1), ("minitab", "Minitab", "tools", 1)]
        (md / "codes.json").write_text(json.dumps(
            [{"id": code, "name": name, "parentId": parent, "order": i, "color": "#a6cee3"}
             for i, (code, name, parent, _) in enumerate(specs)]), encoding="utf-8")
        (md / "alpha.annot.json").write_text(json.dumps(
            [dict(template, id=f"{code}-{n}", codeId=code) for code, _, _, count in specs for n in range(count)]),
            encoding="utf-8")
        server = support.local_server(self, project)
        boxes = """(selector => Object.fromEntries([...document.querySelectorAll(selector)].map(e => {
            const r = e.getBoundingClientRect();
            return [e.dataset.codeId ?? 'own', [r.left, r.top, r.right, r.bottom].map(Math.round)]; })))"""

        def side(a, c):
            """Where box `a` lies from box `c`."""
            return ("left" if a[2] <= c[0] + 1 else "right" if a[0] >= c[2] - 1 else
                    "above" if a[3] <= c[1] + 1 else "below")

        compared = 0
        for width in (393, 430, 320):
            b.call("Emulation.setDeviceMetricsOverride", width=width, height=760, deviceScaleFactor=1, mobile=True)
            for arrange in ("size", "color"):
                b.go(f"http://localhost:{server.port}/")
                b.wait_for("document.querySelectorAll('.map-tile').length > 3")
                b.js(f"""(() => {{ const select = document.querySelector('select[name="arrange"]');
                    select.value = {json.dumps(arrange)};
                    select.dispatchEvent(new Event('change', {{bubbles: true}})); }})()""")
                for path in (["design"], ["design", "factorial"], ["experiments"], ["process"], ["factors"]):
                    with self.subTest(width=width, arrange=arrange, path=path):
                        b.js("document.querySelector('.map-crumb')?.click()")
                        for code in path:
                            tile = f'.map-tile[data-code-id="{code}"]'
                            closed = b.js(boxes + f"""({json.dumps(tile + ' > .map-nests > .map-nest.map-item:has(> .map-nest-name)')})""")
                            b.js(f"document.querySelector({json.dumps(tile)}).click()")
                        opened = b.js(boxes + "('.map-tile')")
                        shown = [code for code in closed if code in opened]
                        for i, one in enumerate(shown):
                            for two in shown[i + 1:]:
                                compared += 1
                                self.assertEqual(side(opened[one], opened[two]), side(closed[one], closed[two]), (one, two))
                            if "own" in opened:
                                self.assertIn(side(opened[one], opened["own"]), ("left", "above"))
        self.assertGreater(compared, 20)

    def test_treemap_keeps_its_arrangement_when_zoomed(self):
        """Opening a branch stretches what was in it: the codes keep their sides
        of each other and their share of the area, by whatever way it is reached."""
        b = self.browser
        b.call("Emulation.setDeviceMetricsOverride", width=1280, height=800, deviceScaleFactor=1, mobile=False)
        self.addCleanup(b.call, "Emulation.clearDeviceMetricsOverride")
        project = support.fixture_project(support.temp_dir(self))
        md = project.md_dir
        template = json.loads((md / "alpha.annot.json").read_text())[0]
        # Three tall columns, whose shape is far from the canvas's.
        specs = [(f"c{i}", f"Column {i}", None, 6) for i in range(3)]
        specs += [(f"c{i}-{j}", f"code {j}", f"c{i}", weight) for i in range(3) for j, weight in enumerate((14, 12, 9, 7, 5))]
        specs += [(f"c0-0-{j}", f"part {j}", "c0-0", weight) for j, weight in enumerate((9, 7, 6))]
        colors = ["#a6cee3", "#b2df8a", "#fb9a99", "#a6cee3", "#b2df8a"]
        (md / "codes.json").write_text(json.dumps(
            [{"id": code, "name": name, "parentId": parent, "order": i, "color": colors[int(code[-1])]}
             for i, (code, name, parent, _) in enumerate(specs)]), encoding="utf-8")
        (md / "alpha.annot.json").write_text(json.dumps(
            [dict(template, id=f"{code}-{n}", codeId=code) for code, _, _, count in specs for n in range(count)]),
            encoding="utf-8")
        server = support.local_server(self, project)
        b.go(f"http://localhost:{server.port}/")
        b.wait_for("document.querySelectorAll('.map-tile').length > 15")
        boxes = """Object.fromEntries([...document.querySelectorAll('.map-tile')].map(e => {
            const r = e.getBoundingClientRect(); return [e.dataset.codeId, [r.left, r.top, r.right, r.bottom]]; }))"""

        def side(a, c):
            return ("left" if a[2] <= c[0] + 1 else "right" if a[0] >= c[2] - 1 else
                    "above" if a[3] <= c[1] + 1 else "below")

        def zoom(code):
            b.js(f"""document.querySelector('.map-tile[data-code-id="{code}"]').click()""")

        for order in ("size", "color"):
            b.js(f"""(() => {{ const select = document.querySelector('select[name="arrange"]');
                select.value = {json.dumps(order)};
                select.dispatchEvent(new Event('change', {{bubbles: true}})); }})()""")
            closed = b.js(boxes)
            for branch in ("c0", "c1", "c2"):
                with self.subTest(order=order, branch=branch):
                    zoom(branch)
                    opened = b.js(boxes)
                    children = [f"{branch}-{j}" for j in range(5)]
                    for i, one in enumerate(children):
                        for two in children[i + 1:]:
                            self.assertEqual(side(opened[one], opened[two]), side(closed[one], closed[two]), (one, two))
                    if order == "size":
                        weights = {code: weight for code, _, _, weight in specs}
                        weights["c0-0"] += 22
                        area = {c: (opened[c][2] - opened[c][0]) * (opened[c][3] - opened[c][1]) for c in children}
                        for c in children:
                            self.assertAlmostEqual(area[c] / sum(area.values()),
                                                   weights[c] / sum(weights[x] for x in children), delta=0.01)
                    b.js("document.querySelector('.map-crumb').click()")
                    self.assertEqual(b.js(boxes), closed)
            # Straight there, or by way of its parent.
            zoom("c0-0")
            straight = b.js(boxes)
            b.js("document.querySelector('.map-crumb').click()")
            zoom("c0")
            zoom("c0-0")
            self.assertEqual(b.js(boxes), straight)
            b.js("document.querySelector('.map-crumb').click()")

    def test_treemap_packs_children_before_direct_passages(self):
        b = self.browser
        b.call("Emulation.setDeviceMetricsOverride", width=1920, height=960, deviceScaleFactor=1, mobile=False)
        self.addCleanup(b.call, "Emulation.clearDeviceMetricsOverride")
        project = support.fixture_project(support.temp_dir(self))
        md = project.md_dir
        template = json.loads((md / "alpha.annot.json").read_text())[0]
        specs = [("highlight", "Highlight", None, 84), ("perimeter", "clean the perimeter", "highlight", 2),
                 ("moved", "the camera moved", "highlight", 1), ("calibration", "Calibration", None, 9),
                 ("cameras", "calibrate the cameras", "calibration", 11),
                 ("matrix", "Calibration Matrix", "calibration", 1), ("landmark", "landmark", "calibration", 1)]
        codes = [{"id": code, "name": name, "parentId": parent, "order": i, "color": "#fb9a99"}
                 for i, (code, name, parent, _) in enumerate(specs)]
        annotations = [dict(template, id=f"ann-{code}-{i}", codeId=code)
                       for code, _, _, count in specs for i in range(count)]
        (md / "codes.json").write_text(json.dumps(codes), encoding="utf-8")
        (md / "alpha.annot.json").write_text(json.dumps(annotations), encoding="utf-8")

        server = support.local_server(self, project)
        b.go(f"http://localhost:{server.port}/")
        b.wait_for("Boolean(document.querySelector('.map-tile[data-code-id=\"calibration\"]'))")
        for order in ("size", "color"):
            b.js(f"""(() => {{ const select = document.querySelector('select[name="arrange"]');
                select.value = {json.dumps(order)};
                select.dispatchEvent(new Event('change', {{bubbles: true}})); }})()""")
            for branch, child_count, direct_share in (("highlight", 2, 84 / 87), ("calibration", 3, 9 / 22)):
                with self.subTest(order=order, branch=branch):
                    b.js(f"document.querySelector('.map-tile[data-code-id=\"{branch}\"]').click()")
                    result = b.js("""(() => {
                        const canvas = document.querySelector('.map-treemap');
                        const boxes = selector => [...canvas.querySelectorAll(selector)]
                            .map(tile => tile.getBoundingClientRect());
                        const children = boxes('.map-tile');
                        const direct = boxes('.map-direct');
                        const area = rect => rect.width * rect.height;
                        return {count: children.length,
                            directShare: direct.reduce((sum, rect) => sum + area(rect), 0)
                                / area(canvas.getBoundingClientRect()),
                            gap: direct.some(d => children.some(c =>
                                (d.right <= c.left && d.top < c.bottom && c.top < d.bottom)
                                || (d.bottom <= c.top && d.left < c.right && c.left < d.right))),
                            worstAspect: Math.max(...children.map(c => Math.max(c.width / c.height, c.height / c.width)))};
                    })()""")
                    b.js("document.querySelector('.map-crumb').click()")
                    self.assertEqual(result["count"], child_count)
                    self.assertAlmostEqual(result["directShare"], direct_share, delta=0.002)
                    self.assertFalse(result["gap"], "direct space belongs after the children")
                    # Stretched from the closed tile, so a little longer than packed afresh.
                    self.assertLess(result["worstAspect"], 3.2, "children should be compact")

    def test_treemap_keeps_small_codes_hoverable_beside_direct_passages(self):
        b = self.browser
        b.call("Emulation.setDeviceMetricsOverride", width=1024, height=700, deviceScaleFactor=1, mobile=False)
        self.addCleanup(b.call, "Emulation.clearDeviceMetricsOverride")
        project = support.fixture_project(support.temp_dir(self))
        md = project.md_dir
        template = json.loads((md / "alpha.annot.json").read_text())[0]
        children = [("storage", "storage space", 12), ("money", "money", 3),
                    ("load", "cognitive load", 3), ("turnover", "turnover", 2), ("rate", "rate limits", 1)]
        roots = [("pain", "Pain Points", 19)] + [(f"other{i}", f"Other {i}", 40) for i in range(5)]
        codes = [{"id": code, "name": name, "parentId": None, "order": i, "color": "#b15928"}
                 for i, (code, name, _) in enumerate(roots)]
        codes += [{"id": code, "name": name, "parentId": "pain", "order": i}
                  for i, (code, name, _) in enumerate(children)]
        annotations = [dict(template, id=f"ann-{code}-{i}", codeId=code)
                       for code, _, count in roots + children for i in range(count)]
        (md / "codes.json").write_text(json.dumps(codes), encoding="utf-8")
        (md / "alpha.annot.json").write_text(json.dumps(annotations), encoding="utf-8")

        server = support.local_server(self, project)
        b.go(f"http://localhost:{server.port}/")
        b.wait_for("Boolean(document.querySelector('.map-tile[data-code-id=\"rate\"]'))")
        for order in ("size", "color"):
            with self.subTest(order=order):
                b.js(f"""(() => {{ const select = document.querySelector('.map-setting select[name="arrange"]');
                    select.value = {json.dumps(order)};
                    select.dispatchEvent(new Event('change', {{bubbles: true}})); }})()""")
                tile = b.js("""(() => {
                    const small = document.querySelector('.map-tile[data-code-id="rate"]');
                    const r = small.getBoundingClientRect();
                    const direct = document.querySelector('.map-direct').getBoundingClientRect();
                    return {width: r.width, height: r.height, areaRatio: r.width * r.height / (direct.width * direct.height),
                        hit: small.contains(document.elementFromPoint(r.left + r.width / 2, r.top + r.height / 2))};
                })()""")
                shorter = min(tile["width"], tile["height"])
                self.assertGreaterEqual(shorter, 18, "a one-passage code has a usable hover target")
                self.assertLessEqual(max(tile["width"], tile["height"]) / shorter, 2, "a compact tile")
                self.assertAlmostEqual(tile["areaRatio"], 1 / 19, delta=0.004)
                self.assertTrue(tile["hit"])

    def test_treemap_squares_a_small_child_within_its_parent(self):
        b = self.browser
        b.call("Emulation.setDeviceMetricsOverride", width=1024, height=700, deviceScaleFactor=1, mobile=False)
        self.addCleanup(b.call, "Emulation.clearDeviceMetricsOverride")
        project = support.fixture_project(support.temp_dir(self))
        md = project.md_dir
        template = json.loads((md / "alpha.annot.json").read_text())[0]
        specs = [("robot", "robot", None, 0), ("ur5", "UR5", "robot", 7),
                 ("gripper", "two-finger gripper", "ur5", 1), ("camera", "camera", "robot", 20),
                 ("notebook", "notebook", "robot", 10), ("ports", "ports", "robot", 5)]
        specs += [(f"peer{i}", f"Peer {i}", None, 100) for i in range(4)]
        codes = [{"id": code, "name": name, "parentId": parent, "order": i, "color": "#a6cee3"}
                 for i, (code, name, parent, _) in enumerate(specs)]
        annotations = [dict(template, id=f"ann-{code}-{i}", codeId=code)
                       for code, _, _, count in specs for i in range(count)]
        (md / "codes.json").write_text(json.dumps(codes), encoding="utf-8")
        (md / "alpha.annot.json").write_text(json.dumps(annotations), encoding="utf-8")

        server = support.local_server(self, project)
        b.go(f"http://localhost:{server.port}/")
        b.wait_for("Boolean(document.querySelector('.map-tile[data-code-id=\"gripper\"]'))")
        result = b.js("""(() => {
            const tile = document.querySelector('.map-tile[data-code-id="gripper"]');
            const {width, height, left, top} = tile.getBoundingClientRect();
            const background = [...document.querySelectorAll('.map-direct')];
            const directArea = background.reduce((area, element) => {
                const r = element.getBoundingClientRect();
                return area + r.width * r.height;
            }, 0);
            return {width, height, directParts: background.length, areaRatio: width * height / directArea,
                hit: tile.contains(document.elementFromPoint(left + width / 2, top + height / 2))};
        })()""")
        self.assertGreaterEqual(min(result["width"], result["height"]), 16)
        self.assertLessEqual(abs(result["width"] - result["height"]), 1)
        self.assertEqual(result["directParts"], 2)
        self.assertAlmostEqual(result["areaRatio"], 1 / 7, delta=0.012)
        self.assertTrue(result["hit"])

    def test_treemap_labels_fit(self):
        """In a crowded treemap names get the available space, including when
        they need to turn sideways. Actions that don't fit are still usable."""
        b = self.browser
        b.call("Emulation.setDeviceMetricsOverride", width=1024, height=700, deviceScaleFactor=1, mobile=False)
        self.addCleanup(b.call, "Emulation.clearDeviceMetricsOverride")
        project = support.fixture_project(support.temp_dir(self))
        md = project.md_dir
        template = json.loads((md / "alpha.annot.json").read_text())[0]
        names = ["segmentation", "force and torque", "keyframes", "server", "retargeting", "object localization"]
        examples = {"c4-2": "SQLite", "c4-12": "flickering", "c3-0": "flickering", "c4-3": "CI", "c5-0": "lighting check"}
        codes, annotations = [], []
        for c in range(6):
            codes.append({"id": f"cat{c}", "name": f"Category {c}", "parentId": None, "order": c})
            for i in range(14):
                code = f"c{c}-{i}"
                name = examples.get(code, f"{names[i % len(names)]} {i}")
                codes.append({"id": code, "name": name, "parentId": f"cat{c}", "order": i})
                if i % 3 == 0:
                    codes.append({"id": f"{code}-x", "name": "detail", "parentId": code, "order": 0})
                annotations += [dict(template, id=f"ann-{code}-{n}", codeId=code) for n in range(1 + (i * 7 + c) % 6)]
        (md / "codes.json").write_text(json.dumps(codes), encoding="utf-8")
        (md / "alpha.annot.json").write_text(json.dumps(annotations))

        server = support.local_server(self, project)
        b.go(f"http://localhost:{server.port}/")
        b.wait_for("document.querySelectorAll('#codebook-map .map-tile').length > 80")
        # Labels and controls stay within each tile, including when rotated.
        spills = b.js("""[...document.querySelectorAll('.map-tile > .map-label')].flatMap(label => {
            const box = label.getBoundingClientRect();
            return [...label.children].filter(piece => {
                const r = piece.getBoundingClientRect();
                return r.bottom > box.bottom + 0.5 || r.right > box.right + 0.5;
            }).map(piece => `${label.parentElement.dataset.codeId}: ${piece.className}`);
        })""")
        self.assertEqual(spills, [], "labels cut off at their tile's edge")
        labels = b.js("""['c4-2', 'c4-12', 'c3-0', 'c5-0'].map(id => {
            const tile = document.querySelector(`.map-tile[data-code-id="${id}"]`);
            const name = tile.querySelector('.map-name');
            const text = name.firstElementChild;
            return {name: name.textContent, direction: getComputedStyle(name).writingMode,
                count: Boolean(tile.querySelector('.map-count')), open: tile.classList.contains('open'),
                fits: name.clientWidth >= name.scrollWidth && name.clientHeight >= name.scrollHeight
                    && text.clientHeight >= text.scrollHeight};
        })""")
        self.assertEqual(labels, [
            {"name": "SQLite", "direction": "vertical-rl", "fits": True, "count": False, "open": False},
            {"name": "flickering", "direction": "horizontal-tb", "fits": True, "count": False, "open": True},
            {"name": "flickering", "direction": "horizontal-tb", "fits": True, "count": False, "open": True},
            {"name": "lighting check", "direction": "vertical-rl", "fits": True, "count": False, "open": True},
        ])
        self.assertTrue(b.js("""['c4-2', 'c5-0'].every(id => {
            const label = document.querySelector(`[data-code-id="${id}"] .map-label`);
            const name = label.querySelector('.map-name');
            const text = name.firstElementChild.firstChild;
            const glyph = document.createRange();
            glyph.setStart(text, 0);
            glyph.setEnd(text, 1);
            const first = glyph.getBoundingClientRect();
            glyph.setStart(text, text.length - 1);
            glyph.setEnd(text, text.length);
            const last = glyph.getBoundingClientRect();
            const bounds = label.getBoundingClientRect();
            const button = name.getBoundingClientRect();
            return first.top > last.bottom && Math.abs(button.left - bounds.left) < 0.5
                && Math.abs(button.top - bounds.top) < 0.5;
        })"""), "vertical names read upward and align to the top-left corner")
        self.assertTrue(b.js("""(() => {
            const rail = document.querySelector('[data-code-id="c5-0"] .map-label').getBoundingClientRect();
            const child = document.querySelector('.map-tile[data-code-id="c5-0-x"]').getBoundingClientRect();
            return child.left >= rail.right;
        })()"""), "a branch's vertical label leaves room for its children")
        self.assertFalse(b.js("""[...document.querySelectorAll('.map-label:has(.map-count) .map-name')]
            .some(name => name.scrollWidth > name.clientWidth)"""), "a count crowds out a name")
        self.assertTrue(b.js("Boolean(document.querySelector('.map-tile:not(.open) > .map-label .map-zoom'))"))

        # Blank tiles show their names too. Menus on the top and right edges stay in view.
        for code, name in (("c3-0-x", "detail"), ("cat5", "Category 5"), ("c5-13", "force and torque 13")):
            tile = f"document.querySelector('.map-tile[data-code-id={json.dumps(code)}]')"
            bar = f"{tile}.querySelector('.map-actions')"
            if code == "c3-0-x":
                self.assertTrue(b.js(f"!{tile}.querySelector('.map-name')"))
            point = b.js(f"""(() => {{
                const tile = {tile};
                const r = (tile.querySelector('.map-name') ?? tile).getBoundingClientRect();
                return {{x: r.left + r.width / 2, y: r.top + r.height / 2}};
            }})()""")
            b.call("Input.dispatchMouseEvent", type="mouseMoved", **point)
            b.wait_for(f"{bar}.matches(':popover-open')")
            self.assertEqual(b.js(f"{bar}.querySelector('.map-actions-name').textContent"), name)
            self.assertFalse(b.js(f"{tile}.hasAttribute('title') || Boolean({tile}.querySelector('[title]'))"))
            self.assertTrue(b.js(f"""(() => {{
                const bar = {bar};
                const r = bar.getBoundingClientRect();
                return r.left >= 0 && r.right <= document.documentElement.clientWidth
                    && [...bar.querySelectorAll('button, .map-actions-name')].every(el => {{
                        const b = el.getBoundingClientRect();
                        return el.contains(document.elementFromPoint(b.left + b.width / 2, b.top + b.height / 2));
                    }});
            }})()"""), f"hover actions for {code} are clipped")
            if code == "cat5":
                self.assertTrue(b.js(f"{bar}.getBoundingClientRect().top < {tile}.parentElement.getBoundingClientRect().top"))
            button_point = b.js(f"""(() => {{
                const bar = {bar};
                const r = (bar.querySelector('button') ?? bar.querySelector('.map-actions-name')).getBoundingClientRect();
                return {{x: r.left + r.width / 2, y: r.top + r.height / 2}};
            }})()""")
            b.call("Input.dispatchMouseEvent", type="mouseMoved", **button_point)
            self.assertTrue(b.js(f"{bar}.matches(':popover-open')"))
            b.call("Input.dispatchMouseEvent", type="mouseMoved", x=5, y=5)
            b.wait_for(f"!{bar}.matches(':popover-open')")

        b.js(f"{tile}.querySelector('.map-name').focus()")
        self.assertTrue(b.js(f"{bar}.matches(':popover-open')"))
        b.call("Input.dispatchKeyEvent", type="keyDown", key="Tab", code="Tab", windowsVirtualKeyCode=9)
        b.call("Input.dispatchKeyEvent", type="keyUp", key="Tab", code="Tab", windowsVirtualKeyCode=9)
        self.assertTrue(b.js(f"{bar}.contains(document.activeElement)"), "menu buttons are reachable by keyboard")
        b.js("document.activeElement.blur()")

        moved = b.js("document.querySelector('.map-tile:not(.open) > .map-actions [data-focus^=\"zoomin:\"]')"
                     "?.closest('.map-tile').dataset.codeId")
        self.assertTrue(moved, "a branch too cramped for its zoom button")
        b.js(f"document.querySelector('.map-tile[data-code-id={json.dumps(moved)}] > .map-actions "
             "[data-focus^=\"zoomin:\"]').click()")
        b.wait_for(f"document.querySelector('.map-crumb[aria-current]')?.dataset.focus === {json.dumps('zoom:' + moved)}")

    def test_hosted_flow(self):
        b = self.browser
        env = support.hosted_setup(self)
        port = env["server"].port
        origin = f"http://localhost:{port}"
        env["app"].public_origin = origin
        env["app"].allowed_hosts = frozenset({f"localhost:{port}"})

        # Signed out: the project URL leads to sign-in and back.
        b.go(f"{origin}/p/alpha/?file=one.md")
        b.wait_for("location.pathname === '/login'")
        self.assertIn("next=", b.js("location.search"))
        b.js(f"""(() => {{
            const f = document.getElementById('login-form');
            f.email.value = 'carol@example.edu';
            f.password.value = {json.dumps(env['passwords']['carol@example.edu'])};
            f.requestSubmit();
        }})()""")
        b.wait_for("location.pathname === '/p/alpha/'")
        b.wait_for("document.querySelectorAll('#text-display .coded').length === 1")  # ?file= kept
        b.wait_for("!document.getElementById('session-bar').hidden")
        self.assertEqual(b.js("document.querySelector('#session-project').value"), "alpha")
        self.assertEqual(b.js("document.querySelector('.session-who span').textContent"), "carol")
        cookies = b.call("Network.getCookies")["cookies"]
        session = [c for c in cookies if c["name"] == "__Host-qda_session"]
        self.assertEqual(len(session), 1)
        self.assertTrue(session[0]["httpOnly"])
        self.assertEqual(b.js("document.cookie"), "")

        # Coding saves round-trip through the project API (rev included).
        status = b.js(f"""fetch('/p/alpha/api/codes?name=one.md').then(r => r.json()).then(d =>
            fetch('/p/alpha/api/codes?name=one.md', {{method: 'POST',
              headers: {{'Content-Type': 'application/json'}},
              body: JSON.stringify({{annotations: d.annotations, rev: d.rev}})}})).then(r => r.status)""")
        self.assertEqual(status, 200)

        # Another project is invisible.
        self.expected |= {(404, "/p/beta/api/files"), (401, "/p/alpha/api/files")}
        self.assertEqual(b.js("fetch('/p/beta/api/files').then(r => r.status)"), 404)

        # Sign out from the bar.
        b.js("document.getElementById('session-signout').click()")
        b.wait_for("location.pathname === '/login'")
        self.assertEqual(b.js("fetch('/p/alpha/api/files').then(r => r.status)"), 401)
        self.assertTrue(b.js("""import('/static/offline-store.js')
            .then(module => module.offlineSession()).then(session => session === undefined)"""))

    def test_two_people_editing(self):
        """The real save path: this tab's saves keep another person's codebook
        edits, and a conflicting save reloads with a notice instead of
        overwriting their codings."""
        b = self.browser
        env = support.hosted_setup(self)
        port = env["server"].port
        origin = f"http://localhost:{port}"
        env["app"].public_origin = origin
        env["app"].allowed_hosts = frozenset({f"localhost:{port}"})
        other = support.Client(env["server"], host=f"localhost:{port}", origin=origin)
        other.post("/auth/login", {"email": "alice@example.edu",
                                   "password": env["passwords"]["alice@example.edu"]})
        other.post("/p/alpha/api/add-code", {"id": "theirs-1", "name": "Theirs", "parentId": None,
                                             "order": 1})
        codes_file = env["alpha"].md_dir / "codes.json"

        def names():
            return {n["id"]: n["name"] for n in json.loads(codes_file.read_text())}

        def rename(old, new):
            b.js(f"""document.querySelector('button[aria-label="Rename {old}"]').click()""")
            b.wait_for("document.querySelector('.code-rename-input') !== null")
            b.js(f"""(() => {{ const i = document.querySelector('.code-rename-input');
                i.value = {json.dumps(new)};
                i.dispatchEvent(new KeyboardEvent('keydown', {{key: 'Enter', bubbles: true}})); }})()""")

        b.go(f"{origin}/login?next=" + urllib.parse.quote("/p/alpha/?file=one.md"))
        b.js(f"""(() => {{ const f = document.getElementById('login-form');
            f.email.value = 'carol@example.edu';
            f.password.value = {json.dumps(env['passwords']['carol@example.edu'])};
            f.requestSubmit(); }})()""")
        b.wait_for("document.querySelectorAll('#text-display .coded').length === 1")

        # Alice renames her code after this tab loaded; this tab renames Tools.
        tree = other.get("/p/alpha/api/codes?name=one.md").json()["codeTree"]
        base = [dict(n) for n in tree]
        for n in tree:
            if n["id"] == "theirs-1":
                n["name"] = "Theirs renamed"
        other.post("/p/alpha/api/save-codes", {"codeTree": tree, "codeTreeBase": base})
        rename("Tools", "Tools v2")
        b.wait_for("document.getElementById('save-status').textContent === 'saved'")
        self.assertEqual(names(), {"code-root1": "Tools v2", "theirs-1": "Theirs renamed"})

        # Alice changes this transcript's codings; this tab's next save conflicts.
        rev = other.get("/p/alpha/api/codes?name=one.md").json()["rev"]
        self.assertEqual(other.post("/p/alpha/api/codes?name=one.md",
                                    {"annotations": [], "rev": rev}).status, 200)
        self.expected.add((409, "/p/alpha/api/codes?name=one.md"))
        rename("Tools v2", "Tools v3")
        b.wait_for("document.getElementById('save-status').textContent.startsWith('Changed on the server')")
        b.wait_for("document.querySelectorAll('#text-display .coded').length === 0")  # hers now
        self.assertTrue(b.js("!document.getElementById('download-coding-draft').hidden"))
        self.assertEqual(names()["code-root1"], "Tools v2")  # the refused save changed nothing
        rename("Tools v2", "Tools v3")  # redoing it works
        b.wait_for("document.getElementById('save-status').textContent === 'saved'")
        self.assertEqual(names()["code-root1"], "Tools v3")
        self.assertEqual(json.loads((env["alpha"].md_dir / "one.annot.json").read_text()), [])

    def test_related_notes(self):
        b = self.browser
        project = support.fixture_project(support.temp_dir(self), stems=("alpha", "beta"))
        server = support.local_server(self, project)
        client = support.Client(server)
        for stem in ("alpha", "beta"):
            ann = json.loads((project.md_dir / f"{stem}.annot.json").read_text())[0]
            url = f"/api/notes?name={stem}.md"
            client.post(url, dict(ann, action="add", body="General observation"))
            second = client.post(url, dict(ann, action="add", body="Check the coding")).json()
        client.post(url, dict(action="reply", id=second["id"], body="Follow-up on training"))
        b.go(f"http://localhost:{server.port}/")
        b.wait_for("!!document.querySelector('.code-related')")
        b.js("document.querySelector('.code-related').click()")
        count = "document.querySelectorAll('#related-list .notes-item').length"
        b.wait_for(f"{count} === 4")
        self.assertEqual(b.js("document.querySelector('#related-code .note-code').textContent"), "Tools")
        self.assertTrue(b.js("document.querySelector('#related-scope option[value=current]').disabled"))

        def choose(control, value, event="change"):
            b.js(f"""(() => {{
                const input = document.getElementById('related-{control}');
                input.value = '{value}';
                input.dispatchEvent(new Event('{event}'));
            }})()""")

        self.assertFalse(b.js("!!document.getElementById('related-status')"))
        choose("search", "TRAINING", "input")
        self.assertEqual(b.js(count), 1)
        self.assertIn("Follow-up", b.js("document.getElementById('related-list').textContent"))
        self.press("#related-list .notes-item")
        b.wait_for("document.querySelector('.note-thread.is-selected')?.textContent.includes('Follow-up')")
        self.assertEqual(b.js("document.getElementById('file-bar-name').textContent"), "beta.md")
        self.press(".note-back")
        b.wait_for(f"{count} === 1")
        self.assertEqual(b.js("document.getElementById('related-search').value"), "TRAINING")
        choose("scope", "current")
        choose("search", "", "input")
        self.assertEqual(b.js(count), 2)
        self.press("#related-notes header button")
        self.press("#text-display .coded")
        self.press("#annotation-card .annotation-more")
        self.assertEqual(b.js("[...document.querySelectorAll('#annotation-card .annotation-actions button')]"
                              ".map(x => x.textContent)"), ["Move to another code", "Remove coding"])

    def test_code_note_on_phone(self):
        b = self.browser
        project = support.fixture_project(support.temp_dir(self))
        server = support.local_server(self, project)
        b.call("Emulation.setDeviceMetricsOverride", width=390, height=844, deviceScaleFactor=1, mobile=True)
        b.call("Emulation.setTouchEmulationEnabled", enabled=True, maxTouchPoints=5)
        self.addCleanup(b.call, "Emulation.clearDeviceMetricsOverride")
        self.addCleanup(b.call, "Emulation.setTouchEmulationEnabled", enabled=False)
        b.go(f"http://localhost:{server.port}/?file=alpha.md")
        b.wait_for("!!document.querySelector('.code-more')")
        self.tap("#sidebar-toggle")
        b.wait_for("document.getElementById('sidebar').getBoundingClientRect().left === 0")
        self.assertEqual(b.js("document.querySelector('.code-memo').getClientRects().length"), 0)
        self.assertNotIn("memo", b.js("document.querySelector('.code-label').innerText.toLowerCase()"))
        self.tap(".code-more")
        b.wait_for("document.getElementById('code-actions').open")
        self.assertEqual(b.js("document.querySelector('#code-actions .action-list button').textContent"), "Add codebook memo")
        self.tap("#code-actions .action-list button")
        b.wait_for("document.activeElement.id === 'memo-field'")
        b.call("Input.insertText", text="Example definition")
        self.tap("#memo-save")
        b.wait_for("!!document.querySelector('.code-memo.has-memo svg')")
        self.tap(".code-memo.has-memo")
        self.assertEqual(b.js("document.getElementById('memo-field').value"), "Example definition")
        self.tap("#memo-cancel")
        self.tap(".code-more")
        self.assertEqual(b.js("document.querySelector('#code-actions .action-list button').textContent"), "Edit codebook memo")
        self.tap("#code-actions form button")
        b.wait_for("!document.getElementById('code-actions').open")
        self.assertTrue(b.js("document.body.classList.contains('sidebar-open')"))
        self.tap(".code-more")
        self.assertEqual(b.js("document.querySelector('#code-actions .action-list button:nth-child(2)').textContent"),
                         "View related notes")
        self.tap("#code-actions .action-list button:nth-child(2)")
        b.wait_for("document.getElementById('related-summary').textContent.includes('No notes')")
        self.assertTrue(b.js("""(() => {
            const d = document.getElementById('related-notes');
            return d.scrollWidth <= d.clientWidth && d.getBoundingClientRect().right <= innerWidth;
        })()"""))
        self.tap("#related-notes header button")

    def test_files_pane_remembers_its_height(self):
        """A dragged height survives a reload, and a short window that squeezes
        the pane does not replace it. Double-clicking restores the default."""
        b = self.browser
        project = support.fixture_project(support.temp_dir(self))
        url = f"http://localhost:{support.local_server(self, project).port}/"
        height = "document.getElementById('files-panel').offsetHeight"

        def resize_window(pixels):
            b.call("Emulation.setDeviceMetricsOverride", width=1200, height=pixels, deviceScaleFactor=1, mobile=False)
        resize_window(900)
        self.addCleanup(b.call, "Emulation.clearDeviceMetricsOverride")
        b.go(url)
        self.addCleanup(b.js, "localStorage.removeItem('code-qda.files-height')")
        self.assertEqual(b.js(height), 140)
        point = b.js("""(() => { const r = document.getElementById('files-resize-handle').getBoundingClientRect();
            return {x: r.left + r.width / 2, y: r.top + r.height / 2}; })()""")
        b.call("Input.dispatchMouseEvent", type="mouseMoved", **point)
        b.call("Input.dispatchMouseEvent", type="mousePressed", button="left", clickCount=1, **point)
        point["y"] += 100
        b.call("Input.dispatchMouseEvent", type="mouseMoved", button="left", buttons=1, **point)
        b.call("Input.dispatchMouseEvent", type="mouseReleased", button="left", clickCount=1, **point)
        self.assertEqual(b.js(height), 240)
        resize_window(400)
        b.go(url)
        self.assertLess(b.js(height), 200)
        resize_window(900)
        b.go(url)
        self.assertEqual(b.js(height), 240)
        b.js("document.getElementById('files-resize-handle').dispatchEvent(new MouseEvent('dblclick'))")
        b.go(url)
        self.assertEqual(b.js(height), 140)

    def test_code_rows_use_the_whole_sidebar(self):
        """Hidden row buttons leave their room to the name, on the map and in a
        document; hovering or tabbing opens them without moving the count."""
        b = self.browser
        project = support.fixture_project(support.temp_dir(self))
        codes = json.loads(project.codes_file.read_text())
        codes[0]["name"] = "experimental design decisions and their many consequences"
        project.codes_file.write_text(json.dumps(codes))
        origin = f"http://localhost:{support.local_server(self, project).port}"
        measure = """(() => {
            const row = document.querySelector('.code-label');
            const box = selector => row.querySelector(selector).getBoundingClientRect();
            return {row: row.getBoundingClientRect().right, count: box('.code-count').right,
                    countLeft: box('.code-count').left, name: box('.code-name').right,
                    nameWidth: box('.code-name').width, edit: box('.code-merge').width,
                    y: box('.code-name').top + 5, x: box('.code-name').left + 5};
        })()"""
        for path in ("/", "/?file=alpha.md"):
            b.call("Input.dispatchMouseEvent", type="mouseMoved", x=700, y=5)
            b.go(origin + path)
            b.wait_for("!!document.querySelector('.code-label .code-count')")
            rest = b.js(measure)
            self.assertAlmostEqual(rest["count"], rest["row"], delta=1)
            self.assertLess(rest["countLeft"] - rest["name"], 5)
            self.assertEqual(rest["edit"], 0)
            b.call("Input.dispatchMouseEvent", type="mouseMoved", x=rest["x"], y=rest["y"])
            b.wait_for("document.querySelector('.code-merge').offsetWidth > 0")
            hovered = b.js(measure)
            self.assertAlmostEqual(hovered["count"], rest["count"], delta=1)
            self.assertGreater(hovered["nameWidth"], 40)
            b.call("Input.dispatchMouseEvent", type="mouseMoved", x=700, y=5)
            b.wait_for("document.querySelector('.code-merge').offsetWidth === 0")
            b.js("document.querySelector('.code-merge').focus()")
            self.assertGreater(b.js(measure)["edit"], 0)

    def test_code_memo_in_overview_and_document(self):
        b = self.browser
        project = support.fixture_project(support.temp_dir(self))
        origin = f"http://localhost:{support.local_server(self, project).port}"
        b.go(origin + "/")
        b.wait_for("!!document.querySelector('.code-memo')")
        b.js("document.querySelector('.code-memo').click()")
        b.call("Input.insertText", text="Shared definition")
        b.js("document.getElementById('memo-save').click()")
        b.wait_for("!!document.querySelector('.code-memo.has-memo')")
        b.go(origin + "/?file=alpha.md")
        b.wait_for("!!document.querySelector('.code-memo.has-memo')")
        b.js("document.querySelector('.code-memo').click()")
        self.assertEqual(b.js("document.getElementById('memo-field').value"), "Shared definition")
        b.js("document.getElementById('memo-clear').click(); document.getElementById('memo-save').click()")
        b.wait_for("document.getElementById('save-status').textContent === 'saved'")
        self.assertNotIn("memo", json.loads(project.codes_file.read_text())[0])

    def test_offline_notes_and_code_memo(self):
        b = self.browser
        env = support.hosted_setup(self)
        port = env["server"].port
        origin = f"http://localhost:{port}"
        root = env["alpha"].md_dir
        path = root / "one.notes.json"
        api = "/p/alpha/api/notes?name=one.md"
        alice = support.signed_in(env, "alice@example.edu")
        ann = json.loads((root / "one.annot.json").read_text())[0]
        first = alice.post(api, dict(ann, action="add", body="Existing passage"))
        self.assertEqual(first.status, 200)
        env["app"].public_origin = origin
        env["app"].allowed_hosts = frozenset({f"localhost:{port}"})
        b.go(f"{origin}/login?next=" + urllib.parse.quote("/p/alpha/?file=one.md"))
        b.js(f"""(() => {{ const f = document.getElementById('login-form');
            f.email.value = 'carol@example.edu';
            f.password.value = {json.dumps(env['passwords']['carol@example.edu'])};
            f.requestSubmit(); }})()""")
        badge = "document.getElementById('offline-status')"
        b.wait_for(f"{badge}?.hidden === false && {badge}.textContent === 'Available offline'")
        self.assertTrue(b.js("!!navigator.serviceWorker.controller"))
        self.expected_disconnections.update(("/auth/me", "/p/alpha/api/files", api,
                                             "/p/alpha/api/codes?name=one.md",
                                             "/p/alpha/api/codes?name=one.md&text=1"))
        pending = "import('/static/offline-store.js').then(module => module.hasPendingOfflineEdits())"

        def connect(online):
            b.call("Network.emulateNetworkConditions", offline=not online, latency=0,
                   downloadThroughput=-1, uploadThroughput=-1)

        self.addCleanup(connect, True)
        connect(False)
        b.wait_for(f"{badge}.textContent === 'Offline'")
        b.call("Page.reload")
        b.drain(0.5)
        b.wait_for("!!document.querySelector('.note-marker')")
        self.press(".note-marker")
        self.assertFalse(b.js("!!document.querySelector('.note-entry-actions')"))
        self.press(".note-thread-actions button")
        b.call("Input.insertText", text="Offline reply")
        self.press(".note-thread-actions .note-primary")
        b.wait_for("document.querySelectorAll('.note-entry').length === 2")
        self.assertTrue(b.js(pending))
        self.press(".note-close")
        b.js("document.querySelector('.code-related').click()")
        self.assertEqual(b.js("document.getElementById('related-scope').value"), "current")
        b.js("""(() => {
            const search = document.getElementById('related-search');
            search.value = 'offline reply';
            search.dispatchEvent(new Event('input'));
        })()""")
        self.assertIn("Offline reply", b.js("document.getElementById('related-list').textContent"))
        self.press("#related-notes header button")
        self.press("#notes-menu summary")
        self.press(".notes-new")
        b.call("Input.insertText", text="New thread")
        self.press(".note-compose .note-primary")
        self.press(".note-thread-actions button")
        b.call("Input.insertText", text="New reply")
        self.press(".note-thread-actions .note-primary")
        self.press(".note-close")
        b.js("document.querySelector('.code-memo').click()")
        b.call("Input.insertText", text="Definition on the plane")
        b.js("document.getElementById('memo-save').click()")
        b.wait_for("document.getElementById('save-status').textContent.startsWith('Saved on this device')")
        self.assertEqual(len(json.loads(path.read_text())[0]["entries"]), 1)
        b.call("Page.reload")
        b.drain(0.5)
        b.wait_for("!!document.querySelector('.code-memo.has-memo')")
        self.press("#notes-menu summary")
        b.wait_for("document.querySelectorAll('.notes-item').length === 2")
        self.press(".notes-item")
        b.wait_for("document.getElementById('note-card').textContent.includes('New reply')")
        self.press(".note-entry button[aria-label='Edit comment']")
        b.js("document.querySelector('.note-entry textarea').select()")
        b.call("Input.insertText", text="Revised thread")
        self.press(".note-entry .note-primary")
        self.press(".note-entry + .note-entry .note-delete")
        self.press(".note-delete.is-confirming")
        b.wait_for("document.querySelectorAll('.note-entry').length === 1")
        connect(True)
        b.js("window.dispatchEvent(new Event('online'))")
        b.wait_for(f"({pending}).then(value => !value)")
        old, new = json.loads(path.read_text())
        self.assertEqual(old["entries"][1]["body"], "Offline reply")
        self.assertEqual([e["body"] for e in new["entries"]], ["Revised thread"])
        self.assertEqual(json.loads((root / "codes.json").read_text())[0]["memo"], "Definition on the plane")

        # Another device changes the same comment while this one is away.
        # Show the server version and retain the rejected text for copying.
        connect(False)
        b.wait_for(f"{badge}.textContent === 'Offline'")
        self.press(".note-entry button[aria-label='Edit comment']")
        b.js("document.querySelector('.note-entry textarea').select()")
        b.call("Input.insertText", text="My offline revision")
        self.press(".note-entry .note-primary")
        self.assertTrue(b.js(pending))
        new["entries"][0]["body"] = "Other device"
        path.write_text(json.dumps([old, new]))
        self.expected.add((409, api))
        connect(True)
        b.js("window.dispatchEvent(new Event('online'))")
        b.wait_for("document.getElementById('notes-count').textContent.includes('!')")
        self.assertEqual(json.loads(path.read_text())[1]["entries"][0]["body"], "Other device")
        self.press("#notes-menu summary")
        b.wait_for("document.querySelector('.notes-hint .note-body')?.textContent === 'My offline revision'")
        self.press(".notes-hint .notes-retry")
        b.wait_for(f"({pending}).then(value => !value)")

    def test_offline_coding_survives_reload_and_syncs(self):
        b = self.browser
        env = support.hosted_setup(self)
        port = env["server"].port
        origin = f"http://localhost:{port}"
        env["app"].public_origin = origin
        env["app"].allowed_hosts = frozenset({f"localhost:{port}"})
        target = "/p/alpha/?file=one.md"
        b.go(f"{origin}/login?next=" + urllib.parse.quote(target))
        b.js(f"""(() => {{ const f = document.getElementById('login-form');
            f.email.value = 'carol@example.edu';
            f.password.value = {json.dumps(env['passwords']['carol@example.edu'])};
            f.requestSubmit(); }})()""")
        offline_label = "document.getElementById('offline-status')"
        b.wait_for("location.pathname === '/p/alpha/' && document.getElementById('offline-status') !== null")
        b.wait_for(f"!{offline_label}.hidden && {offline_label}.textContent === 'Available offline'")
        self.assertTrue(b.js("""caches.keys().then(keys => caches.open(keys.find(k => k.startsWith('qda-shell-'))))
            .then(cache => cache.keys()).then(entries => entries.every(entry =>
                ['/offline-shell', '/static/'].some(prefix => new URL(entry.url).pathname.startsWith(prefix))))"""))

        def connect(online):
            b.call("Network.emulateNetworkConditions", offline=not online, latency=0,
                   downloadThroughput=-1, uploadThroughput=-1)

        self.addCleanup(connect, True)
        self.expected_disconnections.update(("/auth/me", "/p/alpha/api/files",
                                             "/p/alpha/api/codes?name=one.md",
                                             "/p/alpha/api/codes?name=one.md&text=1"))
        connect(False)
        b.wait_for(f"{offline_label}.textContent === 'Offline'")
        self.assertTrue(b.js("document.getElementById('verify-btn').disabled"))
        b.js("""(() => {
            document.querySelector('button[aria-label="Rename Tools"]').click();
            const input = document.querySelector('.code-rename-input');
            input.value = 'Renamed on the plane';
            input.dispatchEvent(new KeyboardEvent('keydown', {key: 'Enter', bubbles: true}));
        })()""")
        b.wait_for("document.getElementById('save-status').textContent.startsWith('Saved on this device')")
        b.js("""(() => {
            const display = document.querySelector('#text-display');
            const nodes = document.createTreeWalker(display, NodeFilter.SHOW_TEXT);
            const phrase = 'Tell me more about that.';
            let node;
            while ((node = nodes.nextNode()) && !node.textContent.includes(phrase)) {}
            const start = node.textContent.indexOf(phrase);
            const range = document.createRange();
            range.setStart(node, start);
            range.setEnd(node, start + phrase.length);
            window.getSelection().removeAllRanges();
            window.getSelection().addRange(range);
            display.dispatchEvent(new MouseEvent('mouseup', {bubbles: true}));
        })()""")
        b.wait_for("!document.getElementById('popover').hidden")
        b.js("""(() => {
            const input = document.getElementById('code-input');
            input.value = 'Renamed on the plane';
            input.dispatchEvent(new Event('input', {bubbles: true}));
            document.getElementById('code-save').click();
        })()""")
        b.wait_for("document.querySelectorAll('#text-display .coded').length === 2")
        b.wait_for("document.getElementById('save-status').textContent.startsWith('Saved on this device')")
        codes_path = env["alpha"].md_dir / "codes.json"
        annotations_path = env["alpha"].md_dir / "one.annot.json"
        self.assertEqual(json.loads(codes_path.read_text())[0]["name"], "Tools")
        self.assertEqual(len(json.loads(annotations_path.read_text())), 1)
        b.call("Page.reload")
        b.drain(0.5)
        b.wait_for("document.querySelector('#code-list')?.textContent.includes('Renamed on the plane')")
        b.wait_for(f"!{offline_label}.hidden && {offline_label}.textContent === 'Offline'")
        self.assertIn("Tell me more about that.", b.js("[...document.querySelectorAll('#text-display .coded')].map(e => e.textContent)"))

        connect(True)
        b.wait_for("document.getElementById('save-status').textContent === 'saved'")
        self.assertEqual(json.loads(codes_path.read_text())[0]["name"], "Renamed on the plane")
        self.assertEqual(len(json.loads(annotations_path.read_text())), 2)

        # Replacing an expired session with a different account clears the
        # previous user's offline data, even before opening a project.
        b.go("about:blank", settle=0.2)
        b.call("Network.clearBrowserCookies")
        b.go(f"{origin}/login")
        b.js(f"""(() => {{ const f = document.getElementById('login-form');
            f.email.value = 'bob@example.edu';
            f.password.value = {json.dumps(env['passwords']['bob@example.edu'])};
            f.requestSubmit(); }})()""")
        b.wait_for("location.pathname === '/'")
        self.assertTrue(b.js("""import('/static/offline-store.js')
            .then(module => module.offlineSession()).then(session => session === undefined)"""))

    def test_offline_figures(self):
        """Opening a chapter online saves its figures for offline reading; the
        service worker shows them without a connection and keeps them current.
        Signing out deletes them."""
        b = self.browser
        env = support.hosted_setup(self)
        port = env["server"].port
        origin = f"http://localhost:{port}"
        env["app"].public_origin = origin
        env["app"].allowed_hosts = frozenset({f"localhost:{port}"})
        md = env["alpha"].md_dir
        (md / "chart.png").write_bytes(solid_png(40, 20))
        (md / "diagram.png").write_bytes(solid_png(30, 30))
        both = "# Figures\n\n![A chart](chart.png)\n\nBetween the two.\n\n![A diagram](diagram.png)\n"
        (md / "figures.md").write_text(both)
        diagram = "/p/alpha/api/figure?name=figures.md&src=diagram.png&page=1"

        # Hold the diagram back to see progress, then refuse it once.
        serve_figure = support.appmod.PROJECT_ROUTES[("GET", "/api/figure")][0]
        release, refuse, drop = threading.Event(), threading.Event(), threading.Event()
        refuse.set()
        self.addCleanup(release.set)

        def figure(request, params):
            if drop.is_set():
                request.close_connection = True  # no answer at all
                return
            if params.get("src") == ["diagram.png"]:
                release.wait(10)
                if refuse.is_set():
                    request._status(503)
                    return
            serve_figure(request, params)

        routes = mock.patch.dict(support.appmod.PROJECT_ROUTES, {("GET", "/api/figure"): (figure, False)})
        routes.start()
        self.addCleanup(routes.stop)
        self.expected.add((503, diagram))

        badge = "document.getElementById('offline-status')"
        saved = """caches.open('qda-figures-alpha').then(cache => cache.keys())
            .then(keys => keys.map(key => new URL(key.url).searchParams.get('src')).sort())"""
        b.go(f"{origin}/login?next=" + urllib.parse.quote("/p/alpha/?file=figures.md"))
        b.js(f"""(() => {{ const f = document.getElementById('login-form');
            f.email.value = 'carol@example.edu';
            f.password.value = {json.dumps(env['passwords']['carol@example.edu'])};
            f.requestSubmit(); }})()""")
        b.wait_for(f"{badge}?.textContent === 'Saving figures 1/2'")
        self.assertEqual(b.js(f"[{badge}.dataset.state, {badge}.ariaBusy]"), ["saving", "true"])
        release.set()
        b.wait_for(f"{badge}.textContent === '1 figure not saved offline'")
        self.assertEqual(b.js(f"[{badge}.dataset.state, {badge}.ariaBusy]"), ["partial", "false"])
        self.assertEqual(b.js(saved), ["chart.png"])

        # Opening the chapter again saves only what is missing.
        refuse.clear()
        b.wait_for("navigator.serviceWorker.controller !== null")
        b.call("Page.reload")
        b.wait_for(f"{badge}?.textContent === 'Available offline'")
        self.assertEqual(b.js(saved), ["chart.png", "diagram.png"])

        # Shown online, a saved figure is refreshed from the server.
        wider = solid_png(60, 20)
        (md / "chart.png").write_bytes(wider)
        b.call("Page.reload")
        b.wait_for(f"""caches.match(new URL('/p/alpha/api/figure?name=figures.md&src=chart.png&page=1',
            location.href).href).then(r => r.arrayBuffer()).then(data => data.byteLength === {len(wider)})""")

        def connect(online):
            b.call("Network.emulateNetworkConditions", offline=not online, latency=0,
                   downloadThroughput=-1, uploadThroughput=-1)

        self.addCleanup(connect, True)
        self.expected_disconnections.update(("/auth/me", "/p/alpha/api/files",
                                             "/p/alpha/api/codes?name=figures.md&text=1"))
        # Chrome's offline emulation covers this page, not its service worker:
        # drop figure connections so the worker's requests fail too.
        drop.set()
        connect(False)
        b.call("Page.reload")
        b.drain(0.5)
        b.wait_for(f"!{badge}.hidden && {badge}.textContent === 'Offline'")
        b.wait_for("""(() => { const images = [...document.querySelectorAll('#text-display img')];
            return images.length === 2 && images.every(image => image.complete); })()""")
        self.assertEqual(b.js("[...document.querySelectorAll('#text-display img')].map(i => i.naturalWidth)"),
                         [60, 30])

        # A chapter opened from the device saves what it lacks once back online.
        b.js(f"caches.open('qda-figures-alpha').then(cache => cache.delete(new URL({json.dumps(diagram)}, location.href).href))")
        self.assertEqual(b.js(saved), ["chart.png"])
        drop.clear()
        connect(True)
        # Chrome's emulation does not fire online in a page reloaded offline.
        b.js("dispatchEvent(new Event('online'))")
        b.wait_for(f"{badge}.textContent === 'Available offline'")
        self.assertEqual(b.js(saved), ["chart.png", "diagram.png"])

        # A figure the chapter no longer shows is deleted.
        (md / "figures.md").write_text(both.split("\n\nBetween")[0] + "\n")
        b.call("Page.reload")
        b.wait_for(f"{badge}?.textContent === 'Available offline'"
                   " && document.querySelectorAll('#text-display img').length === 1")
        b.wait_for(f"{saved}.then(names => names.join() === 'chart.png')")

        b.js("document.getElementById('session-signout').click()")
        b.wait_for("location.pathname === '/login'")
        self.assertEqual(b.js("caches.keys().then(keys => keys.filter(k => k.startsWith('qda-figures-')))"), [])

    def test_stalled_figure_is_retried(self):
        """A figure download that goes quiet, as one can when a phone's screen
        locks, gives up after 30 seconds; the screen coming back on retries it."""
        b = self.browser
        env = support.hosted_setup(self)
        port = env["server"].port
        origin = f"http://localhost:{port}"
        env["app"].public_origin = origin
        env["app"].allowed_hosts = frozenset({f"localhost:{port}"})
        md = env["alpha"].md_dir
        (md / "chart.png").write_bytes(solid_png(40, 20))
        image = solid_png(300, 300)
        (md / "diagram.png").write_bytes(image)
        (md / "figures.md").write_text("![A chart](chart.png)\n\n![A diagram](diagram.png)\n")

        # Send half the diagram, then nothing until released.
        serve_figure = support.appmod.PROJECT_ROUTES[("GET", "/api/figure")][0]
        release = threading.Event()
        self.addCleanup(release.set)

        def figure(request, params):
            if params.get("src") != ["diagram.png"] or release.is_set():
                return serve_figure(request, params)
            request.send_response(200)
            request.send_header("Content-Type", "image/png")
            request.send_header("Content-Length", str(len(image)))
            request.end_headers()
            try:
                request.wfile.write(image[:len(image) // 2])
                request.wfile.flush()
                release.wait(10)
                request.wfile.write(image[len(image) // 2:])
            except OSError:
                pass  # the browser stopped waiting

        routes = mock.patch.dict(support.appmod.PROJECT_ROUTES, {("GET", "/api/figure"): (figure, False)})
        routes.start()
        self.addCleanup(routes.stop)
        # Thirty seconds of silence take half a second here.
        quick = b.call("Page.addScriptToEvaluateOnNewDocument", source="""
            const later = setTimeout;
            window.setTimeout = (callback, delay, ...rest) => later(callback, delay === 30000 ? 500 : delay, ...rest);
        """)["identifier"]
        self.addCleanup(b.call, "Page.removeScriptToEvaluateOnNewDocument", identifier=quick)

        badge = "document.getElementById('offline-status')"
        saved = """caches.open('qda-figures-alpha').then(cache => cache.keys())
            .then(keys => keys.map(key => new URL(key.url).searchParams.get('src')).sort())"""
        b.go(f"{origin}/login?next=" + urllib.parse.quote("/p/alpha/?file=figures.md"))
        b.js(f"""(() => {{ const f = document.getElementById('login-form');
            f.email.value = 'carol@example.edu';
            f.password.value = {json.dumps(env['passwords']['carol@example.edu'])};
            f.requestSubmit(); }})()""")
        b.wait_for(f"{badge}?.textContent === '1 figure not saved offline'")
        self.assertEqual(b.js(saved), ["chart.png"])

        release.set()
        self.assertEqual(b.js("document.visibilityState"), "visible")
        b.js("document.dispatchEvent(new Event('visibilitychange'))")
        b.wait_for(f"{badge}.textContent === 'Available offline'")
        self.assertEqual(b.js(saved), ["chart.png", "diagram.png"])
        self.assertEqual(b.js(f"""caches.match(new URL('/p/alpha/api/figure?name=figures.md&src=diagram.png&page=1',
            location.href).href).then(r => r.arrayBuffer()).then(data => data.byteLength)"""), len(image))

    def test_lost_device_database(self):
        """Safari can lose its database connection while a page is in the
        background. Coding reconnects, or saves straight to the server when
        reconnecting fails too; sign-out still clears the device copy."""
        b = self.browser
        env = support.hosted_setup(self)
        port = env["server"].port
        origin = f"http://localhost:{port}"
        env["app"].public_origin = origin
        env["app"].allowed_hosts = frozenset({f"localhost:{port}"})
        codes_path = env["alpha"].md_dir / "codes.json"
        badge = "document.getElementById('offline-status')"
        b.go(f"{origin}/login?next=" + urllib.parse.quote("/p/alpha/?file=one.md"))
        b.js(f"""(() => {{ const f = document.getElementById('login-form');
            f.email.value = 'carol@example.edu';
            f.password.value = {json.dumps(env['passwords']['carol@example.edu'])};
            f.requestSubmit(); }})()""")
        b.wait_for(f"{badge}?.hidden === false && {badge}.textContent === 'Available offline'")

        def rename(old, new):
            b.js(f"""(() => {{ document.querySelector('button[aria-label="Rename {old}"]').click();
                const input = document.querySelector('.code-rename-input');
                input.value = {json.dumps(new)};
                input.dispatchEvent(new KeyboardEvent('keydown', {{key: 'Enter', bubbles: true}})); }})()""")

        # The page's connection fails; a new one works.
        b.js("""(() => {
            const transaction = IDBDatabase.prototype.transaction;
            const open = IDBFactory.prototype.open;
            const fresh = new WeakSet();
            IDBFactory.prototype.open = function (...args) {
                const request = open.apply(this, args);
                request.addEventListener('success', () => fresh.add(request.result));
                return request;
            };
            IDBDatabase.prototype.transaction = function (...args) {
                if (!fresh.has(this)) throw new DOMException('Connection to Indexed Database server lost.', 'UnknownError');
                return transaction.apply(this, args);
            };
        })()""")
        rename("Tools", "Renamed after unlock")
        b.wait_for("document.getElementById('save-status').textContent === 'saved'")
        self.assertEqual(json.loads(codes_path.read_text())[0]["name"], "Renamed after unlock")
        self.assertEqual(b.js(f"[{badge}.hidden, {badge}.textContent]"), [False, "Available offline"])

        # Every connection fails: save to the server instead.
        b.js("""IDBDatabase.prototype.transaction = function () {
            throw new DOMException('Connection to Indexed Database server lost.', 'UnknownError'); }""")
        rename("Renamed after unlock", "Saved straight to the server")
        b.wait_for("document.getElementById('save-status').textContent === 'saved'")
        self.assertEqual(json.loads(codes_path.read_text())[0]["name"], "Saved straight to the server")
        self.assertTrue(b.js(f"{badge}.hidden"))

        # Sign-out cannot clear the device copy now. It asks, since it cannot
        # check for drafts, and the next page clears the copy before any use.
        b.js("""window.confirm = message => { sessionStorage.setItem('asked', message); return true; };
            document.getElementById('session-signout').click()""")
        b.wait_for("location.pathname === '/login'")
        self.expected.add((401, "/auth/me"))
        self.assertEqual(b.js("fetch('/auth/me').then(r => r.status)"), 401)
        self.assertIn("could not check for coding drafts", b.js("sessionStorage.getItem('asked')"))
        device = """new Promise(resolve => { const request = indexedDB.open('code-qda-offline');
            request.onsuccess = () => { const keys = request.result.transaction('files').objectStore('files').getAllKeys();
                keys.onsuccess = () => { request.result.close(); resolve(keys.result); }; }; })"""
        self.assertEqual(b.js(device), [["alpha", "one.md"]])
        self.assertEqual(b.js("localStorage.getItem('code-qda-clear-offline')"), "1")
        self.assertIsNone(b.js("import('/static/offline-store.js').then(module => module.offlineSession())"))
        self.assertEqual(b.js(device), [])
        self.assertIsNone(b.js("localStorage.getItem('code-qda-clear-offline')"))

    def test_signing_in_as_someone_else_asks_about_unsynced_codings(self):
        b = self.browser
        env = support.hosted_setup(self)
        port = env["server"].port
        origin = f"http://localhost:{port}"
        env["app"].public_origin = origin
        env["app"].allowed_hosts = frozenset({f"localhost:{port}"})
        codes_path = env["alpha"].md_dir / "codes.json"
        target = "/p/alpha/?file=one.md"

        def sign_in(email):
            b.js(f"""(() => {{ const f = document.getElementById('login-form');
                f.email.value = {json.dumps(email)};
                f.password.value = {json.dumps(env['passwords'][email.strip().lower()])};
                f.requestSubmit(); }})()""")

        def connect(online):
            b.call("Network.emulateNetworkConditions", offline=not online, latency=0,
                   downloadThroughput=-1, uploadThroughput=-1)

        b.go(f"{origin}/login?next=" + urllib.parse.quote(target))
        sign_in("carol@example.edu")
        b.wait_for("document.getElementById('offline-status')?.textContent === 'Available offline'")
        self.addCleanup(connect, True)
        self.expected_disconnections.update(("/p/alpha/api/codes?name=one.md",))
        connect(False)
        b.js("""(() => { document.querySelector('button[aria-label="Rename Tools"]').click();
            const input = document.querySelector('.code-rename-input');
            input.value = 'Renamed on the plane';
            input.dispatchEvent(new KeyboardEvent('keydown', {key: 'Enter', bubbles: true})); })()""")
        b.wait_for("document.getElementById('save-status').textContent.startsWith('Saved on this device')")

        # The session ends while the change waits; someone else signs in.
        b.go("about:blank", settle=0.2)
        connect(True)
        b.call("Network.clearBrowserCookies")
        b.go(f"{origin}/login?next=" + urllib.parse.quote(target))
        b.js("window.asked = []; window.confirm = message => { window.asked.push(message); return false; }")
        sign_in("Bob@example.edu ")
        b.drain(0.5)
        asked = b.js("window.asked")
        self.assertEqual(len(asked), 1)
        self.assertIn("coding changes from another account", asked[0])
        self.assertNotIn("carol", asked[0])
        self.assertEqual(b.js("location.pathname"), "/login")
        self.assertTrue(b.js("import('/static/offline-store.js').then(module => module.hasPendingOfflineEdits())"))

        # The same person signing in again is not asked, and the change syncs.
        sign_in("carol@example.edu")
        b.wait_for("document.getElementById('save-status')?.textContent === 'saved'")
        self.assertEqual(b.js("window.asked"), None)
        self.assertEqual(json.loads(codes_path.read_text())[0]["name"], "Renamed on the plane")

    def direct_save_over_a_draft(self):
        """A rename saved on the device offline; its database breaks before
        the draft syncs; the next rename goes straight to the server."""
        b = self.browser
        env = support.hosted_setup(self)
        port = env["server"].port
        origin = f"http://localhost:{port}"
        env["app"].public_origin = origin
        env["app"].allowed_hosts = frozenset({f"localhost:{port}"})
        page = types.SimpleNamespace(codes=env["alpha"].md_dir / "codes.json",
                                     badge="document.getElementById('offline-status')",
                                     status="document.getElementById('save-status').textContent")
        b.go(f"{origin}/login?next=" + urllib.parse.quote("/p/alpha/?file=one.md"))
        b.js(f"""(() => {{ const f = document.getElementById('login-form');
            f.email.value = 'carol@example.edu';
            f.password.value = {json.dumps(env['passwords']['carol@example.edu'])};
            f.requestSubmit(); }})()""")
        b.wait_for(f"{page.badge}?.hidden === false && {page.badge}.textContent === 'Available offline'")

        def rename(old, new):
            b.js(f"""(() => {{ document.querySelector('button[aria-label="Rename {old}"]').click();
                const input = document.querySelector('.code-rename-input');
                input.value = {json.dumps(new)};
                input.dispatchEvent(new KeyboardEvent('keydown', {{key: 'Enter', bubbles: true}})); }})()""")

        def connect(online):
            b.call("Network.emulateNetworkConditions", offline=not online, latency=0,
                   downloadThroughput=-1, uploadThroughput=-1)

        page.rename, page.connect = rename, connect
        self.addCleanup(connect, True)
        self.expected_disconnections.add("/p/alpha/api/codes?name=one.md")
        connect(False)
        b.wait_for(f"{page.badge}.textContent === 'Offline'")
        rename("Tools", "Renamed on the plane")
        b.wait_for(f"{page.status}.startsWith('Saved on this device')")
        b.js("""IDBDatabase.prototype.transaction = function () {
            throw new DOMException('Connection to Indexed Database server lost.', 'UnknownError'); }""")
        connect(True)
        b.wait_for(f"{page.badge}.textContent === 'Available offline'")
        rename("Renamed on the plane", "Renamed after unlock")
        b.wait_for(f"{page.status} === 'saved'")
        self.assertEqual(json.loads(page.codes.read_text())[0]["name"], "Renamed after unlock")
        self.assertIsNotNone(b.js("localStorage.getItem('code-qda-direct-saves')"))
        return page

    def assert_caught_up(self):
        b = self.browser
        self.assertTrue(b.js("document.getElementById('download-coding-draft').hidden"))
        self.assertEqual(b.js("""import('/static/offline-store.js')
            .then(module => module.offlineFile('carol@example.edu', 'alpha', 'one.md'))
            .then(record => [Boolean(record.pending), Boolean(record.recovery)])"""), [False, False])
        self.assertIsNone(b.js("localStorage.getItem('code-qda-direct-saves')"))

    def test_drafts_overtaken_by_a_direct_save_are_dropped(self):
        """The draft the direct save includes is dropped on the next load
        rather than refused as a conflict."""
        b = self.browser
        page = self.direct_save_over_a_draft()
        b.call("Page.reload")
        b.wait_for(f"{page.badge}?.hidden === false && {page.badge}.textContent === 'Available offline'")
        b.drain(1)
        self.assertEqual(b.js(page.status), "")
        self.assertIn("Renamed after unlock", b.js("document.getElementById('code-list').textContent"))
        self.assert_caught_up()
        self.assertEqual(json.loads(page.codes.read_text())[0]["name"], "Renamed after unlock")

    def test_device_copy_catches_up_with_a_direct_save_offline(self):
        """Reopened offline, the transcript shows what the direct save put on
        the server, and coding on it syncs without a conflict."""
        b = self.browser
        page = self.direct_save_over_a_draft()
        self.expected_disconnections.update(("/auth/me", "/p/alpha/api/files",
                                             "/p/alpha/api/codes?name=one.md&text=1"))
        page.connect(False)
        b.call("Page.reload")
        b.drain(0.5)
        b.wait_for(f"{page.badge}?.hidden === false && {page.badge}.textContent === 'Offline'")
        self.assertIn("Renamed after unlock", b.js("document.getElementById('code-list').textContent"))
        self.assertEqual(b.js(page.status), "")
        page.rename("Renamed after unlock", "Renamed offline again")
        b.wait_for(f"{page.status}.startsWith('Saved on this device')")
        page.connect(True)
        # Chrome's emulation does not fire online in a page reloaded offline.
        b.js("dispatchEvent(new Event('online'))")
        b.wait_for(f"{page.status} === 'saved'")
        self.assertEqual(json.loads(page.codes.read_text())[0]["name"], "Renamed offline again")
        self.assert_caught_up()

    def test_deploy_reaches_open_pages(self):
        b = self.browser
        # A deploy changes files in static/; work on a copy.
        static = Path(tempfile.mkdtemp(prefix="qda-static-"))
        self.addCleanup(shutil.rmtree, static)
        shutil.copytree(support.appmod.STATIC_DIR, static, dirs_exist_ok=True)
        patch = mock.patch.object(support.appmod, "STATIC_DIR", static)
        patch.start()
        self.addCleanup(patch.stop)

        def deploy(build):
            with (static / "app.js").open("a", encoding="utf-8") as app:
                app.write(f"\nwindow.qdaBuild = {json.dumps(build)};\n")

        def check_passage_source():
            # Only a cached transcript gets the offline badge. Also check
            # that the deployed shell can load the passage view and return.
            b.wait_for("document.querySelector('.code-label') !== null")
            b.js("document.querySelector('.code-label').click()")
            b.wait_for("document.querySelector('.passage-open') !== null")
            b.js("document.querySelector('.passage-open').click()")
            b.wait_for("document.getElementById('offline-status')?.textContent === 'Available offline'")
            b.js("history.back()")
            b.wait_for("document.querySelector('.passage-open') !== null")
            b.js("document.querySelector('.instance-list-back').click()")
            b.wait_for("document.querySelectorAll('.map-item').length > 0")

        env = support.hosted_setup(self)
        port = env["server"].port
        origin = f"http://localhost:{port}"
        env["app"].public_origin = origin
        env["app"].allowed_hosts = frozenset({f"localhost:{port}"})
        b.go(f"{origin}/login?next=" + urllib.parse.quote("/p/alpha/"))
        b.js(f"""(() => {{ const f = document.getElementById('login-form');
            f.email.value = 'carol@example.edu';
            f.password.value = {json.dumps(env['passwords']['carol@example.edu'])};
            f.requestSubmit(); }})()""")
        b.wait_for("location.pathname === '/p/alpha/' && navigator.serviceWorker.controller !== null")
        check_passage_source()

        # One reload is enough: the stale page it loads from the cache makes
        # way for the new version by itself.
        deploy("second")
        b.call("Page.reload")
        b.wait_for("window.qdaBuild === 'second'", timeout=15)
        b.wait_for("document.querySelectorAll('.map-item').length > 0")

        # A page someone has started using is left alone; their next visit
        # gets the new version.
        check_passage_source()
        b.js("""window.stillHere = true;
            navigator.serviceWorker.addEventListener('controllerchange', () => { window.replaced = true; });
            document.dispatchEvent(new KeyboardEvent('keydown', {key: 'Shift'}));""")
        deploy("third")
        b.js("navigator.serviceWorker.getRegistration().then(r => r.update())")
        b.wait_for("window.replaced === true", timeout=15)
        b.drain(1)
        self.assertTrue(b.js("window.stillHere === true && window.qdaBuild === 'second'"))
        b.call("Page.reload")
        b.wait_for("window.qdaBuild === 'third'")

    def test_invite_and_admin_pages(self):
        b = self.browser
        env = support.hosted_setup(self)
        port = env["server"].port
        origin = f"http://localhost:{port}"
        env["app"].public_origin = origin
        env["app"].allowed_hosts = frozenset({f"localhost:{port}"})
        token = env["auth"].create_invite("erin@example.edu", handle="erin")

        b.go(f"{origin}/invite#{token}")
        b.wait_for("!document.getElementById('invite-form').hidden")
        self.assertEqual(b.js("location.href"), f"{origin}/invite")  # token gone from the URL
        self.assertEqual(b.js("document.getElementById('email').value"), "erin@example.edu")
        b.js("""(() => { const f = document.getElementById('invite-form');
            f.password.value = 'a perfectly fine passphrase';
            f.confirm.value = 'a perfectly fine passphrase'; f.requestSubmit(); })()""")
        b.wait_for("location.pathname === '/'")
        # No projects yet, but everyone has a sandbox.
        b.wait_for("!document.getElementById('no-projects').hidden")
        self.assertEqual(b.js("document.querySelectorAll('#projects li').length"), 0)
        self.assertEqual(b.js("document.getElementById('try-coding').pathname"), "/p/sandbox/")
        b.js("document.getElementById('signout').click()")
        b.wait_for("location.pathname === '/login'")

        b.js(f"""(() => {{ const f = document.getElementById('login-form');
            f.email.value = 'alice@example.edu';
            f.password.value = {json.dumps(env['passwords']['alice@example.edu'])};
            f.requestSubmit(); }})()""")
        b.wait_for("location.pathname === '/'")
        b.wait_for("document.querySelectorAll('#projects li').length === 1")  # alpha
        b.go(f"{origin}/admin")
        b.wait_for("document.querySelectorAll('#users tr').length === 4")
        b.js("""(() => { document.getElementById('invite-email').value = 'frank@example.edu';
            document.querySelector('#invite-projects input[value=alpha]').checked = true;
            document.getElementById('invite-form').requestSubmit(); })()""")
        b.wait_for("!document.getElementById('link-out').hidden")
        link = b.js("document.getElementById('link-value').value")
        self.assertTrue(link.startswith(f"{origin}/invite#"))
        b.wait_for("document.querySelectorAll('#invites tr').length === 1")
        self.assertIn("frank@example.edu", b.js("document.getElementById('projects').textContent"))

        b.js("""(() => { const form = document.getElementById('project-form');
            form.elements.name.value = 'Managed study';
            form.elements.slug.value = 'managed-study';
            form.requestSubmit(); })()""")
        b.wait_for("document.getElementById('project-status').textContent.includes('Project created')")
        self.assertIn("Managed storage", b.js("document.getElementById('projects').textContent"))

        data = env["base"] / "roots" / "data" / "existing"
        audio = env["base"] / "roots" / "audio" / "existing"
        data.mkdir()
        audio.mkdir()
        b.js(f"""(() => {{ const form = document.getElementById('register-project-form');
            form.closest('details').open = true;
            form.elements.name.value = 'Existing study';
            form.elements.slug.value = 'existing-study';
            form.elements.dataDir.value = {json.dumps(str(data))};
            form.elements.audioDir.value = {json.dumps(str(audio))};
            form.requestSubmit(); }})()""")
        b.wait_for("document.getElementById('project-status').textContent.includes('Project registered')")
        self.assertEqual(env["registry"].records()["existing-study"]["data_dir"], str(data.resolve()))


    def test_sandbox_upload_and_sharing(self):
        b = self.browser
        env = support.hosted_setup(self)
        port = env["server"].port
        origin = f"http://localhost:{port}"
        env["app"].public_origin = origin
        env["app"].allowed_hosts = frozenset({f"localhost:{port}"})
        b.go(f"{origin}/login")
        b.js(f"""(() => {{ const f = document.getElementById('login-form');
            f.email.value = 'bob@example.edu';
            f.password.value = {json.dumps(env['passwords']['bob@example.edu'])};
            f.requestSubmit(); }})()""")
        b.wait_for("location.pathname === '/'")
        b.wait_for("document.querySelectorAll('#projects li').length === 1")  # beta

        # The sandbox opens on the starter interview, already partly coded.
        b.js("document.getElementById('try-coding').click()")
        b.wait_for("location.pathname === '/p/sandbox/' && location.search === '?file=practice-interview.md'")
        b.wait_for("document.querySelectorAll('#text-display .coded').length >= 5")
        b.wait_for("!!document.querySelector('#session-bar .session-note')")
        self.assertIn("Tools", b.js("document.getElementById('code-list').textContent"))
        color_usage = b.js("""(() => {
            const roots = [...document.querySelectorAll('#code-list .code-swatch[title="Change color"]')];
            const tools = document.querySelector('[data-code-id="starter-tools"] > .code-label .code-swatch');
            tools.click();
            const active = document.querySelector('#cp-grid .cp-color.active');
            const badges = [...document.querySelectorAll('#cp-grid .cp-badge')];
            return {
                roots: roots.length,
                selected: active?.style.backgroundColor === tools.style.backgroundColor,
                counts: badges.map(badge => Number(badge.textContent)),
                countedColors: badges.map(badge => badge.parentElement.style.backgroundColor).sort(),
                otherColors: roots.filter(swatch => swatch !== tools).map(swatch => swatch.style.backgroundColor).sort()
            };
        })()""")
        self.assertEqual(color_usage["roots"], 6)
        self.assertTrue(color_usage["selected"])
        self.assertEqual(color_usage["counts"], [1] * 5)
        self.assertEqual(color_usage["countedColors"], color_usage["otherColors"])
        b.js("document.body.click()")

        # Upload through the real file picker.
        upload_dir = support.temp_dir(self)
        (upload_dir / "my notes.txt").write_text("Q: How was it?\nA: Fine.\n")
        doc = b.call("DOM.getDocument")["root"]["nodeId"]
        node = b.call("DOM.querySelector", nodeId=doc, selector="#upload-input")["nodeId"]
        b.call("DOM.setFileInputFiles", nodeId=node, files=[str(upload_dir / "my notes.txt")])
        b.wait_for("document.getElementById('upload-status').textContent.includes('Added my notes.md')")
        b.wait_for("[...document.querySelectorAll('.file-item')].length === 2")
        b.wait_for("document.getElementById('text-display').textContent.includes('How was it?')")
        self.assertTrue((env["state"] / "sandboxes" / "bob" / "transcripts" / "my notes.md").exists())
        # A second try is refused, and says why.
        self.expected.add((409, "/p/sandbox/api/upload?file=my%20notes.txt"))
        b.call("DOM.setFileInputFiles", nodeId=node, files=[str(upload_dir / "my notes.txt")])
        b.wait_for("document.getElementById('upload-status').classList.contains('error')")
        self.assertIn("already", b.js("document.getElementById('upload-status').textContent"))

        # Create a project and share it with someone who has an account.
        b.go(f"{origin}/")
        b.wait_for("!document.getElementById('new-project').disabled")
        b.js("document.getElementById('new-project').click()")
        self.assertTrue(b.js("document.getElementById('new-project-dialog').open"))
        self.assertEqual(b.js("document.activeElement.id"), "project-name")
        b.js("document.getElementById('cancel-create').click()")
        self.assertFalse(b.js("document.getElementById('new-project-dialog').open"))
        b.js("document.getElementById('new-project').click()")
        b.js("""(() => { const f = document.getElementById('create-form');
            f.elements.name.value = 'Pilot study'; f.requestSubmit(); })()""")
        b.wait_for("document.getElementById('status').textContent.includes('Created Pilot study')")
        self.assertFalse(b.js("document.getElementById('new-project-dialog').open"))
        self.assertEqual(b.js("document.activeElement.id"), "project-pilot-study")
        self.assertEqual(env["registry"].records()["pilot-study"]["owner"], "bob@example.edu")
        b.js("document.querySelector('.project-members summary').click()")
        add = """(email => { const form = document.querySelector('.project-members .add-member');
            form.querySelector('input').value = email; form.requestSubmit(); })"""
        self.expected.add((400, "/projects/api/members"))
        b.js(f"{add}('stranger@example.edu')")
        b.wait_for("document.getElementById('error').textContent.includes('ask an admin')")
        b.js(f"{add}('carol@example.edu')")
        b.wait_for("document.querySelector('.project-members summary').textContent === 'Members (2)'")
        self.assertIn("carol@example.edu", env["registry"].records()["pilot-study"]["members"])
        b.js("document.getElementById('project-pilot-study').click()")
        b.wait_for("location.pathname === '/p/pilot-study/'")
        b.wait_for("document.getElementById('upload-btn')?.innerText === 'Upload recording or transcript'")

    def open_verify_demo(self, rows=None, seconds=7, turns=None):
        """A five-row interview with real audio, open in the verify view.

        The gaps between rows are inside the 150 ms tail a bounded segment
        plays past its end; s0003's words carry two machine speakers. `rows`
        replaces them: a word given as (word, speaker, t0, t1) keeps its times.
        `turns` are diarization turns, the voice the recording holds."""
        import math
        import wave
        b = self.browser
        base = support.temp_dir(self)
        md, audio = base / "demo" / "md", base / "demo" / "audio"
        md.mkdir(parents=True)
        audio.mkdir(parents=True)
        support.guard(md, audio)

        def words(spec, t0, t1):
            # spec: [(word, speaker)], spread evenly over [t0, t1).
            step = (t1 - t0) / len(spec)
            return [{"w": w[0], "t0": w[2], "t1": w[3], "p": 0.9, "speaker": w[1]} if len(w) == 4 else
                    {"w": w[0], "t0": round(t0 + i * step, 3), "t1": round(t0 + (i + 1) * step - 0.01, 3),
                     "p": 0.9, "speaker": w[1]} for i, w in enumerate(spec)]

        A, B = "SPEAKER_00", "SPEAKER_01"
        rows = rows or [("s0001", A, 0.0, 1.0, [("How", A), ("do", A), ("you", A), ("log", A), ("runs?", A)], True),
                ("s0002", B, 1.05, 2.0, [("We", B), ("use", B), ("rosbags.", B)], False),
                ("s0003", B, 2.05, 3.5, [("Then", B), ("I", B), ("copy", A), ("them", A), ("over.", A)], True),
                ("s0004", A, 3.55, 4.5, [("Okay.", A)], False),
                ("s0005", B, 4.6, 6.0, [("Every", B), ("night.", B)], True)]
        segments = []
        for sid, spk, t0, t1, spec, flagged in rows:
            text = " ".join(w[0] for w in spec)
            segments.append({"id": sid, "speaker": spk, "start": t0, "end": t1, "text": text, "orig": text,
                             "words": words(spec, t0, t1), "status": "unreviewed",
                             "flags": ["queue"] if flagged else [], "risk": 0.5 if flagged else 0})
        tx = {"version": 1, "title": "demo", "audio": "demo.wav", "duration": float(seconds),
              "speakers": {A: "INTERVIEWER", B: "PARTICIPANT"}, "segments": segments, "edits": []}
        if turns:
            tx["diarization"] = {"version": 1, "turns": [
                {"start": t0, "end": t1, "speaker": spk} for t0, t1, spk in turns]}
        txfmt_path = md / "demo.tx.json"
        support.txfmt.save(txfmt_path, tx)
        (md / "demo.md").write_text(support.txfmt.render_md(tx)[0], encoding="utf-8")
        rate = 16000
        with wave.open(str(audio / "demo.wav"), "wb") as out:
            out.setnchannels(1)
            out.setsampwidth(2)
            out.setframerate(rate)
            out.writeframes(b"".join(struct.pack("<h", int(3000 * math.sin(2 * math.pi * 220 * i / rate)))
                                     for i in range(seconds * rate)))
        server = support.local_server(self, support.Project("demo", "Demo", md, audio))

        def saved():
            return {s["id"]: s for s in json.loads(txfmt_path.read_text())["segments"]}

        def wait_saved(check, timeout=5):
            end = time.time() + timeout
            while time.time() < end:
                if check(saved()):
                    return
                b.drain(0.1)
            raise AssertionError(f"transcript never reached the expected state: {saved()}")

        active = "document.querySelector('.vf-row.vf-active')?.dataset.id"

        def key(k):
            b.js(f"document.querySelector('#verify-view').dispatchEvent(new KeyboardEvent('keydown', {{key: {json.dumps(k)}, bubbles: true}}))")

        def play_to_end(sid):
            b.js(f"document.querySelector('.vf-row[data-id=\"{sid}\"] .vf-play').click()")
            b.wait_for("!!document.querySelector('.vf-play-on')", timeout=4)
            b.wait_for("!document.querySelector('.vf-play-on')", timeout=6)
            b.drain(0.3)     # the `pause` event's own tick lands after this

        b.go(f"http://localhost:{server.port}/?file=demo.md")
        b.wait_for("!!document.querySelector('#verify-btn:not([disabled])')")
        b.js("document.getElementById('verify-btn').click()")
        b.wait_for(f"document.querySelectorAll('.vf-row').length === {len(rows)}")
        b.wait_for("!document.querySelector('.vf-play').disabled")
        return types.SimpleNamespace(saved=saved, wait_saved=wait_saved, key=key, md=md,
                                     play_to_end=play_to_end, active=active, A=A, B=B)

    def test_verify_listen_through(self):
        """Listening to every row: the row you heard stays the one you judge,
        Enter and the speaker keys move to the row right after, and a row
        already corrected keeps its "edited" status."""
        b = self.browser
        v = self.open_verify_demo()
        saved, wait_saved, key, active, B = v.saved, v.wait_saved, v.key, v.active, v.B
        play_to_end = v.play_to_end
        self.assertEqual(b.js("[...document.querySelectorAll('.vf-said')].map(x => x.textContent)"),
                         ["1INTERVIEWER", "2PARTICIPANT"])
        # The words diarization gave to the other voice, and only those.
        self.assertEqual(b.js("[...document.querySelectorAll('.vf-row[data-id=\"s0003\"] .vf-heard-other')]"
                              ".map(x => x.textContent)"), ["copy", "them", "over."])
        self.assertEqual(b.js("document.querySelectorAll('.vf-row:not([data-id=\"s0003\"]) .vf-heard-other').length"), 0)
        # Confirm only where there is something to decide: the flagged rows.
        confirmable = "[...document.querySelectorAll('.vf-ok-btn')].map(x => x.closest('.vf-row').dataset.id).join()"
        self.assertEqual(b.js(confirmable), "s0001,s0003,s0005")

        # Played to its end, s0001 stays the current row though the audio has
        # stopped where s0002 begins — so Enter confirms s0001, not s0002.
        play_to_end("s0001")
        self.assertEqual(b.js(active), "s0001")
        key("Enter")
        wait_saved(lambda s: s["s0001"]["status"] == "ok")
        self.assertEqual(saved()["s0002"]["status"], "unreviewed")
        b.wait_for(f"{active} === 's0003'")    # Needs review: on to the next flag
        b.wait_for(f"{confirmable} === 's0003,s0005'")   # nothing left to decide on s0001

        # Every row: the row right after, flagged or not.
        b.js("[...document.querySelectorAll('.vf-tab')].find(x => x.textContent === 'Every row').click()")
        key("2")                                   # right speaker: just confirm
        wait_saved(lambda s: s["s0003"]["status"] == "ok")
        b.wait_for(f"{active} === 's0004'")
        key("2")                                   # wrong speaker: fix, then move on
        wait_saved(lambda s: s["s0004"]["speaker"] == B and s["s0004"]["status"] == "edited")
        b.wait_for(f"{active} === 's0005'")
        self.assertEqual(b.js(confirmable), "s0005")   # keys confirm unflagged rows too
        self.assertIn("PARTICIPANT", b.js("document.querySelector('.vf-row[data-id=\"s0004\"] .vf-spk').textContent"))
        # Its words still carry the machine's INTERVIEWER label, but a person
        # has now overruled that: no underline repeating it.
        self.assertEqual(b.js("document.querySelectorAll('.vf-row[data-id=\"s0004\"] .vf-heard-other').length"), 0)

        # Back up and confirm the corrected row: it moves on, and stays edited.
        key("ArrowUp")
        b.wait_for(f"{active} === 's0004'")
        key("Enter")
        b.wait_for(f"{active} === 's0005'")
        b.drain(0.5)
        self.assertEqual(saved()["s0004"]["status"], "edited")
        self.assertEqual(b.js("document.getElementById('vf-progress').textContent"), "3 of 5 rows checked")

        # The choice of group belongs to this transcript, and survives reopening it.
        b.js("document.getElementById('vf-exit').click()")
        b.wait_for("document.getElementById('verify-view').hidden")
        b.js("document.getElementById('verify-btn').click()")
        b.wait_for("document.querySelectorAll('.vf-row').length === 5")
        self.assertEqual(b.js("document.querySelector('.vf-tab-on').textContent"), "Every row")

    def press(self, selector):
        """A real left click, so focus moves the way it does under a mouse."""
        b = self.browser
        b.js(f"document.querySelector({json.dumps(selector)}).scrollIntoView({{block: 'center'}})", settle=0.2)
        # Twice: hovering a code's row opens its buttons, which moves what is in it.
        for _ in range(2):
            point = b.js(f"""(() => {{
                const r = document.querySelector({json.dumps(selector)}).getBoundingClientRect();
                return {{x: r.left + r.width / 2, y: r.top + r.height / 2}};
            }})()""")
            b.call("Input.dispatchMouseEvent", type="mouseMoved", **point)
        for kind in ("mousePressed", "mouseReleased"):
            b.call("Input.dispatchMouseEvent", type=kind, button="left", clickCount=1, **point)
        b.drain(0.1)

    def send_key(self, key, code, virtual_key):
        """Drive native keyboard behavior on the focused element."""
        event = dict(key=key, code=code, windowsVirtualKeyCode=virtual_key)
        typed = {"Enter": "\r", " ": " "}.get(key)
        if typed:
            self.browser.call("Input.dispatchKeyEvent", type="keyDown", text=typed, **event)
        else:
            self.browser.call("Input.dispatchKeyEvent", type="rawKeyDown", **event)
        self.browser.call("Input.dispatchKeyEvent", type="keyUp", **event)

    def test_verify_focused_controls_and_narrow_layout(self):
        b = self.browser
        v = self.open_verify_demo()
        b.js("document.querySelector('#vf-next').focus()")
        self.send_key("Enter", "Enter", 13)
        b.wait_for(f"{v.active} === 's0003'")
        self.assertEqual(v.saved()["s0001"]["status"], "unreviewed")
        self.assertEqual(b.js("document.activeElement.id"), "vf-next")

        b.js("document.querySelector('[data-id=s0003] .vf-split-btn').focus()")
        self.send_key("Enter", "Enter", 13)
        b.wait_for("document.activeElement.matches('.vf-edit')")
        self.assertEqual(v.saved()["s0003"]["status"], "unreviewed")
        self.send_key("Tab", "Tab", 9)
        b.wait_for("document.activeElement.matches('.vf-split-here')")
        self.send_key("Escape", "Escape", 27)
        b.wait_for("!document.querySelector('.vf-edit')")

        b.js("document.querySelector('[data-scope=all]').focus()")
        self.send_key(" ", "Space", 32)
        b.wait_for("document.activeElement.matches('[data-scope=all][aria-pressed=true]')")
        b.wait_for("document.querySelector('#vf-playpause').getAttribute('aria-label') === 'Play audio'")
        b.js("document.querySelector('#vf-scrub').focus()")
        self.send_key("Home", "Home", 36)
        b.wait_for(f"{v.active} === 's0001'")
        self.send_key("ArrowRight", "ArrowRight", 39)
        b.wait_for(f"{v.active} === 's0005'")
        b.drain(0.2)
        self.assertEqual(b.js("document.querySelector('#vf-scrub').valueAsNumber"), 5)
        self.assertEqual(b.js("document.querySelector('#vf-playpause').getAttribute('aria-label')"), "Play audio")

        b.call("Emulation.setDeviceMetricsOverride", width=390, height=844, deviceScaleFactor=1, mobile=True)
        try:
            b.wait_for("innerWidth === 390 && getComputedStyle(document.querySelector('#sidebar')).display === 'none'")
            self.assertTrue(b.js("document.querySelector('.vf-body').clientWidth > 250"))
            self.assertTrue(b.js("document.querySelector('#main').scrollWidth === document.querySelector('#main').clientWidth"))
            self.assertTrue(b.js("document.querySelector('.vf-actions').getBoundingClientRect().top >= "
                                 "document.querySelector('.vf-body').getBoundingClientRect().bottom"))
            self.press("#vf-exit")
            # Verify is behind the ⋯ button on a phone, which also starts it.
            b.wait_for("document.activeElement.id === 'more-btn'")
            self.assertTrue(b.js("document.querySelector('#more-btn').getBoundingClientRect().right <= innerWidth"))
            self.press("#more-btn")
            self.press("#file-actions .action-list button:first-child")
            b.wait_for("!document.querySelector('#verify-view').hidden && !!document.querySelector('#vf-exit')")
        finally:
            b.call("Emulation.clearDeviceMetricsOverride")

    def test_verify_current_row_follows_clicks(self):
        """One current row: a click anywhere in a row selects it, the keyboard
        goes with the outline, and playback cannot pull either away."""
        b = self.browser
        v = self.open_verify_demo()
        focused = "document.activeElement.dataset.id"
        playing = "document.querySelector('#vf-playpause').getAttribute('aria-label') === 'Pause audio'"

        # A mouse click on ▶ leaves the keyboard on the row, not the button:
        # Enter confirms instead of replaying.
        self.press('.vf-row[data-id="s0002"] .vf-play')
        b.wait_for(f"{v.active} === 's0002' && {focused} === 's0002'")
        self.assertEqual(b.js("getComputedStyle(document.querySelector('.vf-row.vf-active')).outlineStyle"), "solid")
        b.wait_for(f"!({playing})", timeout=4)
        self.send_key("Enter", "Enter", 13)
        v.wait_saved(lambda s: s["s0002"]["status"] == "ok")
        b.wait_for(f"{v.active} === 's0003' && {focused} === 's0003'")   # focus followed

        # Clicking another row while this one plays selects it and stops the
        # audio, which would otherwise take the highlight straight back.
        b.wait_for(playing, timeout=4)
        self.press('.vf-row[data-id="s0001"] .vf-time')
        b.drain(0.4)
        self.assertEqual((b.js(v.active), b.js(focused), b.js(playing)), ("s0001", "s0001", False))
        self.send_key("Enter", "Enter", 13)
        v.wait_saved(lambda s: s["s0001"]["status"] == "ok")
        self.assertEqual(v.saved()["s0003"]["status"], "unreviewed")

        # A Said by click files the current row, and the next Enter confirms the
        # next row rather than pressing that speaker again.
        b.wait_for(f"{v.active} === 's0003'")
        b.wait_for(f"!({playing})", timeout=4)
        self.press(f'.vf-said[data-speaker="{v.A}"]')
        v.wait_saved(lambda s: s["s0003"]["speaker"] == v.A)
        b.wait_for(f"{v.active} === 's0005' && {focused} === 's0005'")
        self.send_key("Enter", "Enter", 13)
        v.wait_saved(lambda s: s["s0005"]["status"] == "ok")
        self.assertEqual(v.saved()["s0005"]["speaker"], v.B)

        # Space plays the row you chose, not wherever the playhead was parked.
        b.wait_for(f"!({playing})", timeout=4)
        self.press('.vf-row[data-id="s0002"] .vf-time')
        self.send_key(" ", "Space", 32)
        b.wait_for("!!document.querySelector('.vf-row[data-id=\"s0002\"] .vf-play-on')", timeout=4)
        self.assertEqual(b.js(v.active), "s0002")

    def test_verify_split_row(self):
        """The editor's Split here button splits a row that holds two people;
        each piece is then a row of its own, for its own speaker."""
        b = self.browser
        v = self.open_verify_demo()
        b.js("document.querySelector('.vf-row[data-id=\"s0003\"] .vf-time').click()")
        v.key("e")
        b.wait_for("!!document.querySelector('.vf-edit')")
        self.assertTrue(b.js("!!document.querySelector('.vf-split-here')"))
        # The cursor inside "copy": the break goes before the word, not into it.
        b.js("document.querySelector('.vf-edit').setSelectionRange(9, 9)")
        self.press(".vf-split-here")
        self.assertEqual(b.js("document.activeElement?.className"), "vf-edit")
        self.assertEqual(b.js("document.querySelector('.vf-edit').value"), "Then I\ncopy them over.")
        self.assertIn("2 rows", b.js("document.querySelector('.vf-edit-hint').textContent"))
        self.send_key("Tab", "Tab", 9)
        b.wait_for("document.activeElement.matches('.vf-split-here')")
        self.press('.vf-row[data-id="s0003"] .vf-play')
        b.wait_for("!!document.querySelector('.vf-play-on')")
        self.assertEqual(b.js("document.querySelector('.vf-edit').value"), "Then I\ncopy them over.")
        self.assertEqual(v.saved()["s0003"]["text"], "Then I copy them over.")
        self.press(".vf-edit-save")
        b.wait_for("document.querySelectorAll('.vf-row').length === 6")
        self.assertEqual(b.js("[...document.querySelectorAll('.vf-row')].map(r => r.dataset.id)"),
                         ["s0001", "s0002", "s0003", "s0003-2", "s0004", "s0005"])
        self.assertEqual(b.js("document.querySelector('.vf-row[data-id=\"s0003-2\"] .vf-body').textContent"),
                         "copy them over.")
        # Both pieces keep the words under them, so both still seek by word.
        self.assertEqual(b.js("document.querySelectorAll('.vf-row[data-id=\"s0003-2\"] .vf-word').length"), 3)
        # The second piece inherited PARTICIPANT; diarization heard the
        # interviewer say all of it, and the underline says so.
        self.assertEqual(b.js("document.querySelectorAll('.vf-row[data-id=\"s0003-2\"] .vf-heard-other').length"), 3)
        self.assertEqual(b.js("document.querySelectorAll('.vf-row[data-id=\"s0003\"] .vf-heard-other').length"), 0)
        saved = v.saved()
        self.assertEqual([saved["s0003"]["text"], saved["s0003-2"]["text"]], ["Then I", "copy them over."])
        self.assertEqual(saved["s0003-2"]["start"], saved["s0003-2"]["words"][0]["t0"])
        self.assertTrue(saved["s0003"]["speaker_review_pending"])
        self.assertTrue(saved["s0003-2"]["speaker_review_pending"])
        self.assertEqual(b.js("document.querySelector('[data-scope=queue]').textContent"), "Needs review (4)")
        self.assertEqual(b.js("document.querySelector('#vf-progress').textContent"), "0 of 6 rows checked")

        # Enter keeps the first piece's speaker; 1 files the second under the
        # interviewer — the person diarization heard there.
        self.assertEqual(b.js(v.active), "s0003")
        self.assertEqual(b.js("document.activeElement.dataset.id"), "s0003")
        v.key("Enter")
        b.wait_for(f"{v.active} === 's0003-2'")
        self.assertFalse(v.saved()["s0003"].get("speaker_review_pending"))
        self.assertEqual(v.saved()["s0003"]["status"], "edited")
        v.key("1")
        v.wait_saved(lambda s: s["s0003-2"]["speaker"] == v.A)
        b.wait_for(f"{v.active} === 's0005'")
        self.assertFalse(v.saved()["s0003-2"].get("speaker_review_pending"))
        self.assertEqual(v.saved()["s0003"]["speaker"], v.B)

    def test_verify_split_button_starts_at_the_audio(self):
        """The row's split button puts the break before the word playing; with
        the audio elsewhere it asks where. The draft can be split again at the
        cursor before it is saved."""
        b = self.browser
        v = self.open_verify_demo()
        row = '.vf-row[data-id="s0003"]'
        # A one-word row has nowhere to split.
        self.assertFalse(b.js("!!document.querySelector('.vf-row[data-id=\"s0004\"] .vf-split-btn')"))
        self.assertTrue(b.js(f"!!document.querySelector({json.dumps(row + ' .vf-split-btn')})"))

        # Audio in another row: no break, and the hint says what to do.
        b.js("document.querySelector('.vf-row[data-id=\"s0001\"] .vf-word').click()")
        self.press(f"{row} .vf-split-btn")
        b.wait_for("!!document.querySelector('.vf-edit')")
        self.assertEqual(b.js("document.querySelector('.vf-edit').value"), "Then I copy them over.")
        self.assertIn("Place the cursor", b.js("document.querySelector('.vf-edit-hint').textContent"))
        b.js("document.querySelector('.vf-edit').dispatchEvent("
             "new KeyboardEvent('keydown', {key: 'Escape', bubbles: true}))")
        b.wait_for("!document.querySelector('.vf-edit')")

        # Clicking "copy" plays from it; split, pressed then, starts there.
        b.js(f"""(() => {{
            const row = document.querySelector({json.dumps(row)});
            [...row.querySelectorAll('.vf-word')].find(w => w.textContent === 'copy').click();
            row.querySelector('.vf-split-btn').click();
        }})()""")
        b.wait_for("!!document.querySelector('.vf-edit')")
        self.assertEqual(b.js("document.querySelector('.vf-edit').value"), "Then I\ncopy them over.")
        self.assertIn("“copy”", b.js("document.querySelector('.vf-edit-hint').textContent"))

        # Split here adds another break without saving the draft.
        b.js("(() => { const a = document.querySelector('.vf-edit'); a.setSelectionRange(a.value.length - 2, a.value.length - 2); })()")
        self.press(".vf-split-here")
        self.assertEqual(b.js("document.activeElement?.className"), "vf-edit")
        self.assertEqual(b.js("document.querySelector('.vf-edit').value"), "Then I\ncopy them\nover.")
        self.assertIn("3 rows", b.js("document.querySelector('.vf-edit-hint').textContent"))

        # Esc gives it all back; nothing was saved.
        b.js("document.querySelector('.vf-edit').dispatchEvent("
             "new KeyboardEvent('keydown', {key: 'Escape', bubbles: true}))")
        b.wait_for("!document.querySelector('.vf-edit')")
        self.assertEqual(b.js("document.querySelectorAll('.vf-row').length"), 5)
        self.assertEqual(v.saved()["s0003"]["text"], "Then I copy them over.")

    def sample_playhead(self):
        """Record the timeline's position on every frame, into window.__heard."""
        self.browser.js("""(() => {
            window.__heard = [];
            const scrub = document.querySelector('#vf-scrub');
            const sample = () => {
                window.__heard.push(scrub.valueAsNumber);
                if (window.__heard.length < 3000) requestAnimationFrame(sample);
            };
            requestAnimationFrame(sample);
        })()""")

    def test_verify_drop_row(self):
        """Drop takes a noise row out of the transcript and plays on; the row
        stays, struck through, until Restore puts it back. Its audio is
        skipped when listening through."""
        b = self.browser
        v = self.open_verify_demo()
        progress = "document.getElementById('vf-progress').textContent"
        queue_tab = "document.querySelector('[data-scope=queue]').textContent"
        b.js("document.querySelector('.vf-row[data-id=\"s0001\"] .vf-time').click()")
        v.key("d")
        v.wait_saved(lambda s: s["s0001"].get("dropped"))
        b.wait_for(f"{v.active} === 's0003'")       # on to the next row in Needs review
        self.assertEqual(v.saved()["s0001"]["status"], "unreviewed")
        self.assertTrue(b.js("document.querySelector('.vf-row[data-id=\"s0001\"]')"
                             ".matches('.vf-dropped:not(.vf-flag)')"))
        self.assertEqual(b.js("document.querySelector('.vf-row[data-id=\"s0001\"] del').textContent"),
                         "How do you log runs?")
        self.assertEqual(b.js(queue_tab), "Needs review (2)")
        self.assertEqual(b.js(progress), "0 of 4 rows checked · 1 dropped")
        self.assertEqual(b.js("document.querySelectorAll('.vf-tick').length"), 2)
        self.assertNotIn("How do you log runs?", (v.md / "demo.md").read_text())

        # ↑ passes over it; at the top, the row you are on plays again.
        v.key("ArrowUp")
        b.wait_for(f"{v.active} === 's0002'")
        v.key("ArrowUp")
        b.drain(0.2)
        self.assertEqual(b.js(v.active), "s0002")

        self.press('.vf-row[data-id="s0001"] .vf-restore-btn')
        v.wait_saved(lambda s: not s["s0001"].get("dropped"))
        b.wait_for(f"{queue_tab} === 'Needs review (3)'")
        self.assertEqual(b.js(v.active), "s0001")      # Restore stays put
        self.assertTrue(b.js("!!document.querySelector('.vf-row[data-id=\"s0001\"] .vf-ok-btn')"))
        self.assertIn("How do you log runs?", (v.md / "demo.md").read_text())
        self.assertEqual(b.js(progress), "0 of 5 rows checked")

        # Listening on from s0001 jumps over the audio of a dropped s0002.
        self.press('.vf-row[data-id="s0002"] .vf-drop-btn')
        v.wait_saved(lambda s: s["s0002"].get("dropped"))
        b.wait_for(f"{v.active} === 's0003'")
        b.wait_for("!document.querySelector('.vf-play-on')", timeout=6)
        v.play_to_end("s0001")
        self.sample_playhead()
        v.key(" ")
        b.wait_for("document.querySelector('#vf-scrub').valueAsNumber > 2.4", timeout=5)
        self.assertEqual(b.js("document.getElementById('vf-flash').textContent"), "Skipped a dropped row")
        v.key(" ")
        self.assertEqual([t for t in b.js("window.__heard") if 1.2 < t < 1.9], [])

    def test_verify_corrected_row_lights_up_word_by_word(self):
        """A corrected row still plays word by word: kept and retyped words
        take the recorded words' times, and a word the ASR never heard stays
        plain text."""
        b = self.browser
        v = self.open_verify_demo()
        row = '.vf-row[data-id="s0003"]'
        b.js(f"document.querySelector({json.dumps(row + ' .vf-time')}).click()")
        v.key("e")
        b.wait_for("!!document.querySelector('.vf-edit')")
        b.js("""(() => {
            const area = document.querySelector('.vf-edit');
            area.value = 'So then I  copied them over.';
            area.dispatchEvent(new Event('input', {bubbles: true}));
        })()""")
        self.press(".vf-edit-save")
        v.wait_saved(lambda s: s["s0003"]["text"] == "So then I  copied them over.")
        b.wait_for(f"!document.querySelector({json.dumps(row + ' .vf-edit')})")
        # Exactly the typed text, double space included, so a double-click
        # still lands on the word under it.
        self.assertEqual(b.js(f"document.querySelector({json.dumps(row + ' .vf-body')}).textContent"),
                         "So then I  copied them over.")
        self.assertEqual(b.js(f"[...document.querySelectorAll({json.dumps(row + ' .vf-word')})]"
                              ".map(w => w.textContent)"), ["then", "I", "copied", "them", "over."])
        b.js(f"""(() => {{
            window.__lit = [];
            const sample = () => {{
                const word = document.querySelector({json.dumps(row + ' .vf-now')})?.textContent;
                if (word && window.__lit.at(-1) !== word) window.__lit.push(word);
                if (window.__lit.length < 50) requestAnimationFrame(sample);
            }};
            requestAnimationFrame(sample);
        }})()""")
        v.play_to_end("s0003")
        self.assertEqual(b.js("window.__lit"), ["then", "I", "copied", "them", "over."])
        self.assertNotIn("text_words", v.saved()["s0003"])

    def test_verify_skips_silence(self):
        """Playing jumps over a stretch with no words and no voice, keeps the
        voice diarization heard inside it, and plays everything when off."""
        b = self.browser
        A, B = "SPEAKER_00", "SPEAKER_01"
        rows = [("s0001", A, 0.0, 1.0, [("How", A), ("do", A), ("you", A), ("log", A), ("runs?", A)], True),
                # WhisperX's stranded first word: "We", then 13 s with no words.
                ("s0002", B, 1.05, 15.4, [("We", B, 1.05, 1.3), ("use", B, 14.5, 14.8),
                                          ("rosbags.", B, 14.9, 15.4)], True),
                ("s0003", A, 15.6, 16.2, [("Okay.", A)], False)]
        # A voice at 4-5 s that nobody transcribed: kept, so you can hear it.
        v = self.open_verify_demo(rows=rows, seconds=18,
                                  turns=[(0.0, 1.0, A), (4.0, 5.0, B), (14.5, 15.4, B), (15.6, 16.2, A)])
        scrub = "document.querySelector('#vf-scrub')"
        self.assertEqual(b.js("document.querySelector('#vf-skip').getAttribute('aria-pressed')"), "true")
        self.sample_playhead()
        started = time.time()
        b.js("document.querySelector('.vf-row[data-id=\"s0002\"] .vf-play').click()")
        b.wait_for("!!document.querySelector('.vf-play-on')", timeout=4)
        b.wait_for("document.getElementById('vf-flash').textContent === 'Skipped 0:08 with no speech'", timeout=6)
        b.wait_for("!document.querySelector('.vf-play-on')", timeout=6)
        self.assertLess(time.time() - started, 8)       # 14.5 s of audio, unskipped
        heard = b.js("window.__heard")
        self.assertTrue(any(4.0 < t < 5.0 for t in heard), "the untranscribed voice was skipped")
        self.assertEqual([t for t in heard if 1.7 < t < 3.6 or 5.4 < t < 14.1], [])
        self.assertGreater(max(heard), 15.3)
        self.assertEqual(b.js(v.active), "s0002")

        # ← counts only audio that would play: from 16.1 s, five seconds back
        # crosses both gaps rather than landing in one and bouncing forward.
        b.js(f"(() => {{ const s = {scrub}; s.value = 16.1; s.dispatchEvent(new Event('input')); s.focus(); }})()")
        self.send_key("ArrowLeft", "ArrowLeft", 37)
        b.drain(0.2)
        self.assertAlmostEqual(b.js(f"{scrub}.valueAsNumber"), 0.1, delta=0.02)

        self.press("#vf-skip")
        self.assertEqual(b.js("document.querySelector('#vf-skip').getAttribute('aria-pressed')"), "false")
        self.assertEqual(b.js("localStorage.getItem('code-qda.verify-skip-silence')"), "off")
        self.sample_playhead()
        b.js("document.querySelector('.vf-row[data-id=\"s0002\"] .vf-play').click()")
        b.wait_for(f"{scrub}.valueAsNumber > 2.2", timeout=4)
        v.key(" ")
        self.assertTrue(any(1.7 < t < 2.2 for t in b.js("window.__heard")))

    def test_recording_to_verified_transcript(self):
        from unittest import mock
        import test_transcribe
        from qda_transcribe import Transcriber
        b = self.browser
        env = support.hosted_setup(self)
        port = env["server"].port
        origin = f"http://localhost:{port}"
        env["app"].public_origin = origin
        env["app"].allowed_hosts = frozenset({f"localhost:{port}"})
        fake = env["base"] / "fake_run.py"
        fake.write_text(test_transcribe.FAKE)
        patcher = mock.patch.dict(os.environ, {"HF_TOKEN": "hf_test", "FAKE_PIPELINE": '{"sleep": 3}',
                                               "FAKE_RECORD": str(env["base"] / "seen.json")})
        patcher.start()
        self.addCleanup(patcher.stop)
        transcriber = Transcriber(env["store"], env["state"] / "transcription", pipeline=fake,
                                  check=lambda: [], second_opinion=lambda: False)
        transcriber.start()
        self.addCleanup(transcriber.stop)
        env["app"].transcriber = transcriber

        b.go(f"{origin}/login")
        b.js(f"""(() => {{ const f = document.getElementById('login-form');
            f.email.value = 'bob@example.edu';
            f.password.value = {json.dumps(env['passwords']['bob@example.edu'])};
            f.requestSubmit(); }})()""")
        b.wait_for("location.pathname === '/'")
        # The practice interview explains that it has no audio, and how to get some.
        b.js("document.getElementById('try-coding').click()")
        b.wait_for("document.querySelectorAll('#text-display .coded').length >= 5")
        self.assertEqual(b.js("document.getElementById('upload-btn').innerText"), "Upload")
        b.js("[...document.querySelectorAll('button')].find(x => x.textContent.trim() === 'Verify against audio').click()")
        b.wait_for("document.body.textContent.includes('This transcript has no audio.')")
        self.assertNotIn("no audio filename set", b.js("document.body.textContent"))

        # Upload a recording, transcribe it, open the result.
        b.go(f"{origin}/p/beta/")
        b.wait_for("document.querySelectorAll('.file-item').length === 1")
        recording = support.temp_dir(self) / "site visit.m4a"
        recording.write_bytes(test_transcribe.M4A)
        doc = b.call("DOM.getDocument")["root"]["nodeId"]
        node = b.call("DOM.querySelector", nodeId=doc, selector="#upload-input")["nodeId"]
        b.call("DOM.setFileInputFiles", nodeId=node, files=[str(recording)])
        b.wait_for("document.getElementById('upload-status').textContent.includes('Added site visit.m4a')")
        b.wait_for("document.querySelector('#recordings .recording-name')?.textContent === 'site visit.m4a'")
        b.js("[...document.querySelectorAll('#recordings button')].find(x => x.textContent === 'Transcribe').click()")
        b.wait_for("!!document.querySelector('#recordings select')")
        b.js("""(() => { const s = document.querySelector('#recordings select'); s.value = '3';
            [...document.querySelectorAll('#recordings button')].find(x => x.textContent === 'Start').click(); })()""")
        b.wait_for("document.getElementById('recordings').textContent.includes('Transcribing')", timeout=4)
        b.wait_for("document.getElementById('upload-status').textContent.includes('site visit.md is ready')", timeout=15)
        self.assertEqual(json.loads((env["base"] / "seen.json").read_text())["speakers"], "3")
        b.wait_for("document.querySelectorAll('.file-item').length === 2")
        b.js("[...document.querySelectorAll('#recordings button')].find(x => x.textContent === 'Open transcript').click()")
        b.wait_for("document.getElementById('text-display').textContent.includes('tell me about the site')")
        b.js("[...document.querySelectorAll('button')].find(x => x.textContent.trim() === 'Verify against audio').click()")
        b.wait_for("!!document.querySelector('#vf-noaudio')")
        self.assertTrue(b.js("document.querySelector('#vf-noaudio').hidden"))   # audio is there
        self.expected.add((206, "/p/beta/api/audio?name=site%20visit.16k.opus"))


if __name__ == "__main__":
    unittest.main(verbosity=2)
