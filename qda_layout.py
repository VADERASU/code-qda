"""Optional, offline DocLayout-YOLO worker. Only the olmOCR Python needs ML packages."""
from __future__ import annotations

import atexit
import io
import json
import os
import re
import selectors
import subprocess
import sys
import tempfile
import threading
from pathlib import Path


def detector():
    """Resolve trusted local weights only. Never ask a model hub to download them."""
    python = Path(os.environ.get("QDA_LAYOUT_PYTHON", "/opt/conda-envs/olmocr/bin/python"))
    if not python.is_file():
        return None
    configured = os.environ.get("QDA_LAYOUT_MODEL")
    if configured == "off":
        return None
    if configured is not None:
        model = Path(configured)
    else:
        hub = Path(os.environ.get("HF_HOME", "/var/cache/olmocr/huggingface")) / "hub"
        repo = hub / "models--juliozhao--DocLayout-YOLO-DocStructBench"
        try:
            revision = (repo / "refs/main").read_text().strip()
        except (OSError, UnicodeError):
            return None
        model = repo / "snapshots" / revision / "doclayout_yolo_docstructbench_imgsz1024.pt"
    if model.is_file():
        return python.absolute(), model.absolute()
    return None


# Only one model is resident, even if several pages enter view together.
_lock = threading.Lock()
_process = None
_config = None
_idle = None


def _stop():
    global _process
    if _process is not None:
        # EOF lets the worker clean up its temporary directory on idle exit.
        try:
            _process.stdin.close()
            _process.wait(timeout=3)
        except (OSError, subprocess.TimeoutExpired):
            _process.kill()
            _process.wait()
        _process.stdout.close()
        _process = None


def _expire():
    with _lock:
        if threading.current_thread() is _idle:
            _stop()


def detect(config, page, *, references=False):
    """Return the box (or verified printed number) for each numbered PNG."""
    global _process, _config, _idle
    with _lock:
        if _idle:
            _idle.cancel()
        if _process is None or _process.poll() is not None or config != _config:
            _stop()
            python, model = config
            _process = subprocess.Popen(
                [python, "-I", "-u", Path(__file__).absolute(), model],
                stdin=subprocess.PIPE, stdout=subprocess.PIPE,
                env=dict(os.environ, OMP_NUM_THREADS="3",
                         OPENBLAS_NUM_THREADS="1", HF_HUB_OFFLINE="1", YOLO_AUTOINSTALL="false"))
            _config = config
        try:
            _process.stdin.write(json.dumps([str(page), references]).encode() + b"\n")
            _process.stdin.flush()
            with selectors.DefaultSelector() as selector:
                selector.register(_process.stdout, selectors.EVENT_READ)
                if not selector.select(30):
                    raise TimeoutError("Figure detection timed out")
                boxes = json.loads(_process.stdout.readline())
            if not isinstance(boxes, list):
                raise ValueError("Figure detection failed")
            return boxes
        except (OSError, ValueError):
            _stop()
            raise
        finally:
            if _process:
                _idle = threading.Timer(120, _expire)
                _idle.daemon = True
                _idle.start()


def figure_boxes(detections, width, height):
    """Give the labels breathing room without including a separate caption."""
    for label, (left, top, right, bottom) in detections:
        if label != "figure" or right <= left or bottom <= top:
            continue
        pad_x = max(16, round((right - left) * 0.025))
        pad_y = max(16, round((bottom - top) * 0.025))
        x0, y0 = left - pad_x, top - pad_y
        x1, y1 = right + pad_x, bottom + pad_y
        # On skewed scans a label can extend a few pixels beyond the
        # detected edge at the opposite end of a nearby caption.
        for kind, (cap_left, cap_top, cap_right, cap_bottom) in detections:
            if kind != "figure_caption":
                continue
            if cap_left < right and cap_right > left:
                if cap_top >= bottom:
                    y1 = min(y1, max(bottom + 6, cap_top - 4))
                if cap_bottom <= top:
                    y0 = max(y0, min(top - 6, cap_bottom + 4))
            if cap_top < bottom and cap_bottom > top:
                if cap_left >= right:
                    x1 = min(x1, max(right + 6, cap_left - 4))
                if cap_right <= left:
                    x0 = max(x0, min(left - 6, cap_right + 4))
        yield max(0, x0), max(0, y0), min(width, x1), min(height, y1)


def _printed_number(image, box):
    """Read only a detected caption, never a mention in the surrounding prose."""
    left, top, right, bottom = box
    region = image.crop((max(0, left - 9), max(0, top - 9),
                         min(image.width, right + 9), min(image.height, bottom + 9)))
    raster = io.BytesIO()
    region.save(raster, format="PPM")
    try:
        result = subprocess.run(
            ["tesseract", "stdin", "stdout", "--psm", "6"], input=raster.getvalue(),
            stdout=subprocess.PIPE, stderr=subprocess.DEVNULL, timeout=2, check=True,
            env=dict(os.environ, OMP_THREAD_LIMIT="1"))
    except (OSError, subprocess.SubprocessError):
        return None
    # A printed square bullet sometimes comes back as a single letter.
    match = re.match(r"^\s*(?:\S\s+)?(?:figure|fig\.?)\s+(\d+(?:\.\d+)*)\b(?!\.\d)",
                     result.stdout.decode(errors="replace"), re.I)
    return match[1] if match else None


def _caption_gap(image, left, right, start, end):
    """Find a blank band between stacked diagrams, allowing for gray scans."""
    import numpy as np

    if end - start < 12:
        return None
    rows = np.asarray(image.crop((left, start, right, end)).convert("L"))
    background = np.percentile(rows, 95)
    blank = (rows <= background * 0.75).sum(axis=1) < 3
    edges = np.flatnonzero(np.diff(blank, prepend=False, append=False))
    lo, hi = max(zip(edges[::2], edges[1::2]), key=lambda pair: pair[1] - pair[0], default=(0, 0))
    if hi - lo >= 12:
        return start + int(lo + hi) // 2


def _numbered_boxes(image, detections):
    """Keep the original printed caption when OCR dropped it from the text."""
    captions = [box for kind, box in detections if kind == "figure_caption"]
    if not captions or len(captions) > 12:
        return
    figures = list(figure_boxes(detections, image.width, image.height))
    pairs = [[] for _ in figures]
    for caption in captions:
        x0, y0, x1, y1 = caption
        candidates = []
        for i, (left, top, right, bottom) in enumerate(figures):
            # Require a close neighbor sharing one axis with the diagram.
            dx, dy = max(left - x1, x0 - right), max(top - y1, y0 - bottom)
            # Boxes already include padding. A full paragraph gap below
            # them can be the first line of prose mistaken for a caption.
            if min(dx, dy) < 0 and -12 <= max(dx, dy) <= 32:
                candidates.append((max(dx, dy), i))
        if candidates:
            pairs[min(candidates)[1]].append(caption)

    for (left, top, right, bottom), nearby in zip(figures, pairs):
        if not nearby:
            continue
        nearby.sort(key=lambda box: box[1])
        # A single layout box can cover multiple vertically stacked plots.
        # Only split for aligned side captions and a clear gap in the ink.
        cuts = [top]
        for previous, current in zip(nearby, nearby[1:]):
            if (abs(current[0] - previous[0]) > 48 or previous[1] < top - 32
                    or current[1] >= bottom or (current[0] < right - 12 and current[2] > left + 12)):
                break
            search_from = max(previous[3], (previous[1] + current[1]) // 2)
            gap = _caption_gap(image, left, right, search_from, current[1])
            if gap is None:
                break
            cuts.append(gap)
        if len(cuts) != len(nearby):
            continue
        cuts.append(bottom)
        for caption, start, end in zip(nearby, cuts, cuts[1:]):
            number = _printed_number(image, caption)
            if number:
                x0, y0, x1, y1 = caption
                yield number, (max(0, min(left, x0 - 12)), max(0, min(start, y0 - 12)),
                               min(image.width, max(right, x1 + 12)), min(image.height, max(end, y1 + 12)))


def _predictor(load, cuda):
    """-> predict(image), on the GPU while it works.

    OCR and transcription share the GPU and can fill it. The CPU is about 40
    times slower but always there, so the first GPU error moves this worker
    to it for good; the next worker tries the GPU again."""
    model, device = load(), "cuda:0" if cuda else "cpu"

    def predict(image):
        nonlocal model, device
        try:
            return model.predict(image, device=device, conf=0.35, verbose=False)[0]
        except RuntimeError as exc:  # includes CUDA out of memory
            if device == "cpu":
                raise
            print(f"Figure detection moved to the CPU: {exc}", file=sys.stderr, flush=True)
            # A model stays on the device it first ran on.
            model, device = load(), "cpu"
        return predict(image)

    return predict


def _worker():
    # DocLayout probes internet connectivity at import time. Keep this child
    # offline and give its settings and font caches a private working directory.
    def offline(event, args):
        if event in ("socket.connect", "socket.getaddrinfo"):
            raise OSError("Offline figure detection")

    sys.addaudithook(offline)
    with tempfile.TemporaryDirectory(prefix="qda-layout-") as tmp:
        os.chdir(tmp)
        os.environ.update(YOLO_CONFIG_DIR=tmp, MPLCONFIGDIR=tmp)
        output = sys.stdout
        sys.stdout = sys.stderr  # library progress messages must not enter the protocol
        import numpy as np
        import torch
        from doclayout_yolo import YOLOv10
        from PIL import Image

        torch.set_num_threads(3)
        predict = _predictor(lambda: YOLOv10(sys.argv[1]), torch.cuda.is_available())
        for line in sys.stdin:
            filename, references = json.loads(line)
            path = Path(filename)
            with Image.open(path) as image:
                result = predict(np.asarray(image))
                detections = [(result.names[int(label)], tuple(map(round, coords)))
                              for label, coords in zip(result.boxes.cls, result.boxes.xyxy.tolist())]
                if references:
                    crops = list(_numbered_boxes(image, detections))
                else:
                    crops = [(box, box) for box in figure_boxes(detections, image.width, image.height)]
                for i, (_, box) in enumerate(crops):
                    image.crop(box).save(path.parent / f"{i}.png", compress_level=2)
            print(json.dumps([key for key, _ in crops]), file=output, flush=True)


if __name__ == "__main__":
    _worker()
else:
    atexit.register(_stop)
