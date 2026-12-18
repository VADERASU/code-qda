"""Import a PDF once, preserving page boundaries and stable coding offsets."""
from __future__ import annotations

import json
import os
import re
import selectors
import signal
import socket
import shutil
import subprocess
import tempfile
import threading
import time
from collections import OrderedDict
from pathlib import Path

import qda_layout
from qda_projects import MAX_TEXT_LENGTH

MAX_PAGES = 300
OCR_IDLE_SECONDS = 300
_imports = threading.BoundedSemaphore(2)
_figures = threading.BoundedSemaphore(2)
_gpu = threading.Lock()
_page_lock = threading.Lock()
_page_cache = OrderedDict()
_cache_bytes = 0


class PDFError(ValueError):
    def __init__(self, message, status=400):
        super().__init__(message)
        self.status = status


def _run(directory, tool, *args):
    executable = shutil.which(tool)
    if not executable:
        raise PDFError(f"PDF import needs Poppler ({tool}) on the server.", 503)
    command = [executable, *args]
    # Bound native decoder memory and output on Linux, even for compressed input.
    limit = shutil.which("prlimit")
    if limit:
        command = [limit, "--as=1073741824", "--fsize=33554432", "--", *command]
    try:
        subprocess.run(command, cwd=directory, check=True, timeout=60,
                       stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
                       env=dict(os.environ, OMP_THREAD_LIMIT="1"))
    except subprocess.TimeoutExpired as exc:
        raise PDFError("PDF processing timed out. Try a shorter document.") from exc
    except subprocess.CalledProcessError as exc:
        raise PDFError("Cannot read this PDF. Check for damage or password protection.") from exc


def _page_figures(source, number, config, *, references=False):
    """Cache the whole page's crops together, including a successful empty result."""
    global _cache_bytes
    stat = source.stat()
    key = (source.absolute(), stat.st_dev, stat.st_ino, stat.st_mtime_ns, stat.st_size, number, config, references)
    with _page_lock:
        if key in _page_cache:
            _page_cache.move_to_end(key)
            return _page_cache[key]
        with tempfile.TemporaryDirectory(prefix="qda-page-") as tmp:
            _run(tmp, "pdftoppm", "-singlefile", "-f", number, "-l", number,
                 "-scale-to", "2048", str(source.absolute()), "page")
            labels = qda_layout.detect(config, Path(tmp) / "page.ppm", references=references)
            crops = [(label, (Path(tmp) / f"{i}.png").read_bytes()) for i, label in enumerate(labels)]

        # Scans vary greatly in size. Bound both PNG bytes and empty pages.
        _page_cache[key] = crops
        _cache_bytes += sum(len(data) for _, data in crops)
        while _cache_bytes > 32 * 1024 * 1024 or len(_page_cache) > 128:
            _, oldest = _page_cache.popitem(last=False)
            _cache_bytes -= sum(len(data) for _, data in oldest)
        return crops


def _detected_figures(source, number, *, references=False):
    config = qda_layout.detector()
    if config:
        try:
            return _page_figures(source, number, config, references=references)
        except (OSError, ValueError) as exc:
            print(f"Figure detection unavailable: {exc}", flush=True)
    return []


def referenced_figure(source, number, reference):
    """A prose reference can point to another page. Require a unique printed match."""
    if (not re.fullmatch(r"[0-9]{1,3}", number) or not 1 <= int(number) <= MAX_PAGES
            or not re.fullmatch(r"[0-9]{1,4}(?:\.[0-9]{1,4}){0,3}", reference)):
        raise PDFError("Invalid figure reference.", 404)
    if not shutil.which("tesseract"):
        return None
    matches = [data for label, data in _detected_figures(source, number, references=True)
               if label == reference]
    return matches[0] if len(matches) == 1 else None


def caption_figure(source, number, ordinal, count):
    """Match a numbered caption only when every caption has a distinct crop."""
    if (not re.fullmatch(r"[0-9]{1,3}", number) or not 1 <= int(number) <= MAX_PAGES
            or not re.fullmatch(r"[1-9][0-9]?", ordinal)
            or not re.fullmatch(r"[1-9][0-9]?", count) or int(ordinal) > int(count)):
        raise PDFError("Invalid figure position.", 404)
    crops = _detected_figures(source, number)
    if len(crops) != int(count):
        return None

    # Detector output is confidence-ordered. Read across each row first,
    # allowing for different top edges on skewed or unevenly sized plots.
    remaining = sorted(crops, key=lambda crop: crop[0][1])
    ordered = []
    while remaining:
        (_, top, _, bottom), _ = remaining[0]
        row, later = [], []
        for crop in remaining:
            _, y0, _, y1 = crop[0]
            overlap = min(bottom, y1) - y0
            if 2 * overlap >= min(bottom - top, y1 - y0):
                row.append(crop)
            else:
                later.append(crop)
        ordered.extend(sorted(row, key=lambda crop: crop[0][0]))
        remaining = later
    return ordered[int(ordinal) - 1][1]


def figure(source, filename, page):
    """Render an olmOCR figure from its page-relative pixel coordinates."""
    match = re.fullmatch(r"page_(?:([0-9]{1,3})_)?([0-9]{1,4})_([0-9]{1,4})_"
                         r"([0-9]{1,4})_([0-9]{1,4})\.png", filename)
    if not match:
        return None
    number, x, y, width, height = match.groups()
    number = number or page
    # olmOCR's figure coordinates use a 2048 px long edge and top-left origin.
    if (not re.fullmatch(r"[0-9]{1,3}", number) or not 1 <= int(number) <= MAX_PAGES
            or int(x) >= 2048 or int(y) >= 2048
            or not 0 < int(width) <= 2048 or not 0 < int(height) <= 2048):
        return None
    crops = _detected_figures(source, number)
    if crops:
        # The OCR rectangle can miss the picture entirely. Use its
        # centre to distinguish nearby diagrams, not to clip them.
        cx, cy = 2 * int(x) + int(width), 2 * int(y) + int(height)

        def distance(crop):
            (left, top, right, bottom), _ = crop
            return (left + right - cx) ** 2 + (top + bottom - cy) ** 2

        return min(crops, key=distance)[1]

    with _figures, tempfile.TemporaryDirectory(prefix="qda-figure-") as tmp:
        _run(tmp, "pdftoppm", "-png", "-singlefile", "-f", number, "-l", number,
             "-scale-to", "2048", "-x", x, "-y", y, "-W", width, "-H", height,
             str(source.absolute()), "figure")
        output = Path(tmp) / "figure.png"
        return output.read_bytes() if output.is_file() else None


class _Progress:
    """Read olmOCR's single-worker status tables. Ignore repeated snapshots."""

    def __init__(self):
        self.ready = False
        self.columns = []
        self.counts = {}

    def advanced(self, line):
        if not self.ready and b"vllm server is ready." in line:
            self.ready = True
            return True
        if b"Finished TaskGroup for worker on " in line:
            self.counts.clear()
            return True
        cells = [cell.strip() for cell in line.split(b"|")]
        if cells[0] == b"Worker ID":
            self.columns = cells[1:]
        elif cells[0] == b"0" and len(cells) == len(self.columns) + 1:
            changed = False
            for key, value in zip(self.columns, cells[1:]):
                if (key in (b"started", b"finished") and value.isdigit() and len(value) <= 10
                        and int(value) > self.counts.get(key, 0)):
                    self.counts[key] = int(value)
                    changed = True
            return changed
        return False


def _wait_for_ocr(process, idle_seconds):
    # Read bounded chunks so a partial log line cannot block the watchdog.
    progress = _Progress()
    deadline = time.monotonic() + idle_seconds
    pending = b""
    with selectors.DefaultSelector() as selector:
        selector.register(process.stderr, selectors.EVENT_READ)
        while process.poll() is None:
            remaining = deadline - time.monotonic()
            if remaining <= 0 or not selector.select(remaining):
                raise subprocess.TimeoutExpired(process.args, idle_seconds)
            chunk = os.read(process.stderr.fileno(), 65536)
            if not chunk:
                return process.wait(timeout=deadline - time.monotonic())
            lines = (pending + chunk).split(b"\n")
            pending = lines.pop()[-4096:]
            for line in lines:
                if progress.advanced(line):
                    deadline = time.monotonic() + idle_seconds
    return process.returncode


def _run_olmocr(directory, inputs):
    executable = shutil.which("olmocr")
    if not executable:
        raise PDFError("Scanned pages require olmOCR on the server.", 503)
    # Keep the inference server local. Use a free port so a separate olmOCR
    # process on its default port cannot receive this project's pages.
    with socket.socket() as listener:
        listener.bind(("127.0.0.1", 0))
        port = str(listener.getsockname()[1])
    command = [executable, "workspace", "--pdfs", *inputs, "--workers", "1",
               "--host", "127.0.0.1", "--port", port, "--enforce-eager"]
    env = dict(os.environ, HF_HUB_OFFLINE="1", VLLM_NO_USAGE_STATS="1", TMPDIR=str(directory))
    # The system wrapper runs in its own Conda environment. Avoid picking
    # up an unrelated vLLM from the web server's Python environment.
    tools = Path("/opt/conda-envs/olmocr/bin")
    if (tools / "vllm").is_file():
        env["PATH"] = str(tools) + os.pathsep + env.get("PATH", "")
    with subprocess.Popen(command, cwd=directory, env=env, start_new_session=True,
                          stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL,
                          stderr=subprocess.PIPE) as process:
        try:
            status = _wait_for_ocr(process, OCR_IDLE_SECONDS)
        except subprocess.TimeoutExpired as exc:
            # The CLI starts its own vLLM server and GPU workers.
            os.killpg(process.pid, signal.SIGKILL)
            raise PDFError("olmOCR reported no progress for 5 minutes. Try again.") from exc
    if status:
        raise PDFError("olmOCR failed. Check the server GPU and cached model.", 503)


def _recognize(directory, numbers):
    if not _gpu.acquire(blocking=False):
        raise PDFError("olmOCR is busy. Try again shortly.", 503)
    try:
        inputs = {}
        for number in numbers:
            _run(directory, "pdfseparate", "-f", str(number), "-l", str(number),
                 "source.pdf", "page-%d.pdf")
            inputs[f"page-{number}.pdf"] = number
        _run_olmocr(directory, inputs)
    finally:
        _gpu.release()

    # Workers may finish out of order. Match each JSONL result to its input.
    recognized = {}
    length = 0
    try:
        for path in (directory / "workspace" / "results").glob("*.jsonl"):
            with path.open(encoding="utf-8") as results:
                for line in results:
                    doc = json.loads(line)
                    metadata = doc["metadata"]
                    number = inputs[Path(metadata["Source-File"]).name]
                    if number in recognized or metadata.get("total-fallback-pages"):
                        raise ValueError("Unreliable OCR result")
                    text = doc["text"].strip()
                    length += len(text)
                    if length > MAX_TEXT_LENGTH:
                        raise PDFError("PDF text is too long for one document.", 413)
                    recognized[number] = text
    except PDFError:
        raise
    except (KeyError, TypeError, AttributeError, ValueError) as exc:
        raise PDFError("olmOCR returned invalid page results.", 503) from exc
    if len(recognized) != len(numbers):
        raise PDFError("olmOCR returned no text for one or more scanned pages.")
    return recognized


def _whole_pdf(directory, count):
    """Run the original PDF as a single job, preserving even blank page spans."""
    if not _gpu.acquire(blocking=False):
        raise PDFError("olmOCR is busy. Try again shortly.", 503)
    try:
        _run_olmocr(directory, ["source.pdf"])
    finally:
        _gpu.release()
    try:
        results = directory / "workspace" / "results"
        doc, = (json.loads(line) for path in results.glob("*.jsonl")
                for line in path.read_text(encoding="utf-8").splitlines())
        text = doc["text"]
        spans = doc["attributes"]["pdf_page_numbers"]
        if (not isinstance(text, str) or len(spans) != count
                or doc["metadata"].get("total-fallback-pages")):
            raise ValueError
        pages = []
        offset = 0
        for start, end, number in spans:
            if number != len(pages) + 1 or start != offset or not start <= end <= len(text):
                raise ValueError
            pages.append(text[start:end].strip())
            offset = end
        if offset != len(text):
            raise ValueError
        return pages
    except (KeyError, TypeError, AttributeError, ValueError) as exc:
        raise PDFError("olmOCR could not return a complete document. The saved text is unchanged.", 503) from exc


def _read_text(path):
    if path.stat().st_size > MAX_TEXT_LENGTH * 4:
        raise PDFError("PDF text is too long for one document.", 413)
    return path.read_text(encoding="utf-8").replace("\x00", "")


def extract(raw, *, force_ocr=False):
    if not raw.startswith(b"%PDF-"):
        raise PDFError("This file doesn't look like a PDF.", 415)
    if not _imports.acquire(blocking=False):
        raise PDFError("PDF imports are busy. Try again shortly.", 503)
    try:
        with tempfile.TemporaryDirectory(prefix="qda-pdf-") as tmp:
            return _extract(Path(tmp), raw, force_ocr)
    finally:
        _imports.release()


def _extract(directory, raw, force_ocr):
    (directory / "source.pdf").write_bytes(raw)
    # Poppler emits a form feed after each page, including empty ones.
    _run(directory, "pdftotext", "-enc", "UTF-8", "-l", str(MAX_PAGES + 1),
         "source.pdf", "pages.txt")
    pages = _read_text(directory / "pages.txt").removesuffix("\f").split("\f")
    if len(pages) > MAX_PAGES:
        raise PDFError(f"Import up to {MAX_PAGES} pages at a time.", 413)
    ocr_pages = [n for n, page in enumerate(pages, 1) if not page.strip()]
    if force_ocr:
        pages = _whole_pdf(directory, len(pages))
        ocr_pages = list(range(1, len(pages) + 1))
    elif ocr_pages:
        for number, text in _recognize(directory, ocr_pages).items():
            pages[number - 1] = text
    sections = []
    length = 0
    for number, page in enumerate(pages, 1):
        text = page.strip()
        section = f"## Page {number}\n\n{text}\n\n"
        length += len(section)
        if length > MAX_TEXT_LENGTH:
            raise PDFError("PDF text is too long for one document.", 413)
        sections.append(section)
        pages[number - 1] = text
    if not any(pages):
        raise PDFError("No readable text found in this PDF, even after OCR.")
    return "".join(sections), ocr_pages
