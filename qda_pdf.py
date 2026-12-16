"""Import a PDF once, preserving page boundaries and stable coding offsets."""
from __future__ import annotations

import json
import os
import signal
import socket
import shutil
import subprocess
import tempfile
import threading
import time
from pathlib import Path

from qda_projects import MAX_TEXT_LENGTH

MAX_PAGES = 300
_imports = threading.BoundedSemaphore(2)
_gpu = threading.Lock()


class PDFError(ValueError):
    def __init__(self, message, status=400):
        super().__init__(message)
        self.status = status


def _run(directory, deadline, tool, *args):
    executable = shutil.which(tool)
    if not executable:
        raise PDFError(f"PDF import needs Poppler ({tool}) on the server.", 503)
    command = [executable, *args]
    # Bound native decoder memory and output on Linux, even for compressed input.
    limit = shutil.which("prlimit")
    if limit:
        command = [limit, "--as=1073741824", "--fsize=33554432", "--", *command]
    try:
        subprocess.run(command, cwd=directory, check=True, timeout=min(60, deadline - time.monotonic()),
                       stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
                       env=dict(os.environ, OMP_THREAD_LIMIT="1"))
    except subprocess.TimeoutExpired as exc:
        raise PDFError("PDF processing timed out. Try a shorter document.") from exc
    except subprocess.CalledProcessError as exc:
        raise PDFError("Cannot read this PDF. Check for damage or password protection.") from exc


def _run_olmocr(directory, deadline, inputs):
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
                          stderr=subprocess.DEVNULL) as process:
        try:
            status = process.wait(timeout=deadline - time.monotonic())
        except subprocess.TimeoutExpired as exc:
            # The CLI starts its own vLLM server and GPU workers.
            os.killpg(process.pid, signal.SIGKILL)
            raise PDFError("olmOCR timed out. Try a shorter document.") from exc
    if status:
        raise PDFError("olmOCR failed. Check the server GPU and cached model.", 503)


def _recognize(directory, deadline, numbers):
    if not _gpu.acquire(blocking=False):
        raise PDFError("olmOCR is busy. Try again shortly.", 503)
    try:
        inputs = {}
        for number in numbers:
            _run(directory, deadline, "pdfseparate", "-f", str(number), "-l", str(number),
                 "source.pdf", "page-%d.pdf")
            inputs[f"page-{number}.pdf"] = number
        _run_olmocr(directory, deadline, inputs)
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


def _whole_pdf(directory, deadline, count):
    """Run the original PDF as a single job, preserving even blank page spans."""
    if not _gpu.acquire(blocking=False):
        raise PDFError("olmOCR is busy. Try again shortly.", 503)
    try:
        _run_olmocr(directory, deadline, ["source.pdf"])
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
    deadline = time.monotonic() + 300
    (directory / "source.pdf").write_bytes(raw)
    # Poppler emits a form feed after each page, including empty ones.
    _run(directory, deadline, "pdftotext", "-enc", "UTF-8", "-l", str(MAX_PAGES + 1),
         "source.pdf", "pages.txt")
    pages = _read_text(directory / "pages.txt").removesuffix("\f").split("\f")
    if len(pages) > MAX_PAGES:
        raise PDFError(f"Import up to {MAX_PAGES} pages at a time.", 413)
    ocr_pages = [n for n, page in enumerate(pages, 1) if not page.strip()]
    if force_ocr:
        pages = _whole_pdf(directory, deadline, len(pages))
        ocr_pages = list(range(1, len(pages) + 1))
    elif ocr_pages:
        for number, text in _recognize(directory, deadline, ocr_pages).items():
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
