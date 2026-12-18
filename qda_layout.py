"""Optional, offline DocLayout-YOLO worker. Only the olmOCR Python needs ML packages."""
from __future__ import annotations

import atexit
import json
import os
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


# Only one CPU model is resident, even if several pages enter view together.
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


def detect(config, page):
    """One request at a time. The child sees just a temporary rasterized page."""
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
                env=dict(os.environ, CUDA_VISIBLE_DEVICES="", OMP_NUM_THREADS="3",
                         OPENBLAS_NUM_THREADS="1", HF_HUB_OFFLINE="1", YOLO_AUTOINSTALL="false"))
            _config = config
        try:
            _process.stdin.write(json.dumps(str(page)).encode() + b"\n")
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
        model = YOLOv10(sys.argv[1])
        for line in sys.stdin:
            path = Path(json.loads(line))
            with Image.open(path) as image:
                result = model.predict(np.asarray(image), device="cpu", conf=0.35, verbose=False)[0]
                detections = [(result.names[int(label)], tuple(map(round, coords)))
                              for label, coords in zip(result.boxes.cls, result.boxes.xyxy.tolist())]
                boxes = list(figure_boxes(detections, image.width, image.height))
                for i, box in enumerate(boxes):
                    image.crop(box).save(path.parent / f"{i}.png", compress_level=2)
            print(json.dumps(boxes), file=output, flush=True)


if __name__ == "__main__":
    _worker()
else:
    atexit.register(_stop)
