"""Project-relative document identities and real PDF import using synthetic pages."""
import json
import os
import shutil
import struct
import subprocess
import sys
import unittest
from unittest.mock import patch
from urllib.parse import quote

from support import Client, fixture_project, local_server, temp_dir
from test_upload import upload
import qda_layout
import qda_pdf


def sample_pdf(scan=None):
    """Minimal PDF with a text page and optionally a raster-only second page."""
    def stream(data, properties=b""):
        return (b"<< /Length %d " % len(data) + properties + b">>\nstream\n"
                + data + b"\nendstream")

    objects = [
        b"<< /Type /Catalog /Pages 2 0 R >>",
        b"<< /Type /Pages /Kids [3 0 R] /Count 1 >>",
        b"<< /Type /Page /Parent 2 0 R /MediaBox [0 0 600 300] "
        b"/Resources << /Font << /F1 4 0 R >> >> /Contents 5 0 R >>",
        b"<< /Type /Font /Subtype /Type1 /BaseFont /Helvetica >>",
        stream(b"BT /F1 24 Tf 50 150 Td (Digital interview) Tj ET"),
    ]
    if scan is not None:
        objects[1] = b"<< /Type /Pages /Kids [3 0 R 6 0 R] /Count 2 >>"
        objects.extend([
            b"<< /Type /Page /Parent 2 0 R /MediaBox [0 0 600 300] "
            b"/Resources << /XObject << /Img 7 0 R >> >> /Contents 8 0 R >>",
            stream(scan, b"/Type /XObject /Subtype /Image /Width 600 /Height 300 "
                         b"/ColorSpace /DeviceGray /BitsPerComponent 8 "),
            stream(b"q 600 0 0 300 0 0 cm /Img Do Q"),
        ])
    data = b"%PDF-1.4\n"
    offsets = []
    for index, obj in enumerate(objects, 1):
        offsets.append(len(data))
        data += b"%d 0 obj\n" % index + obj + b"\nendobj\n"
    start = len(data)
    data += b"xref\n0 %d\n0000000000 65535 f \n" % (len(objects) + 1)
    for offset in offsets:
        data += b"%010d 00000 n \n" % offset
    return data + b"trailer\n<< /Size %d /Root 1 0 R >>\nstartxref\n%d\n%%%%EOF\n" % (
        len(objects) + 1, start)


class OCRWatchdog(unittest.TestCase):
    def test_worker_counts(self):
        progress = qda_pdf._Progress()
        self.assertTrue(progress.advanced(b"INFO - vllm server is ready."))
        self.assertFalse(progress.advanced(b"INFO - vllm server is ready."))
        self.assertFalse(progress.advanced(b"Worker ID | finished | started"))
        self.assertTrue(progress.advanced(b"0         | 1        | 20"))
        self.assertFalse(progress.advanced(b"0         | 1        | 20"))
        self.assertTrue(progress.advanced(b"0         | 2        | 20"))
        self.assertTrue(progress.advanced(b"INFO - Finished TaskGroup for worker on abc"))
        self.assertTrue(progress.advanced(b"0         | 1        | 20"))

    def test_progress_extends_timeout(self):
        script = """
import time, sys
print('Worker ID | finished', file=sys.stderr)
for n in range(1, 7):
    time.sleep(.15)
    print('0 |', n, file=sys.stderr)
"""
        with subprocess.Popen([sys.executable, "-c", script], stderr=subprocess.PIPE) as process:
            self.assertEqual(qda_pdf._wait_for_ocr(process, .6), 0)

    def test_repeated_logs_and_partial_lines_do_not_extend_timeout(self):
        script = """
import time, sys
for _ in range(50):
    sys.stderr.write('Worker ID | started\\n0 | 1\\n')
    sys.stderr.flush()
    time.sleep(.02)
sys.stderr.write('incomplete')
sys.stderr.flush()
time.sleep(.5)
"""
        with subprocess.Popen([sys.executable, "-c", script], stderr=subprocess.PIPE) as process:
            try:
                with self.assertRaises(subprocess.TimeoutExpired):
                    qda_pdf._wait_for_ocr(process, .2)
            finally:
                process.kill()


class FigureLayout(unittest.TestCase):
    def test_full_gpu_falls_back_to_the_cpu(self):
        used = []

        class Model:
            def predict(self, image, device, **options):
                used.append((id(self), device))
                if device != "cpu" and image == "big":
                    raise RuntimeError("CUDA out of memory")
                if image == "bad":
                    raise RuntimeError("broken")
                return [image]

        models = []
        predict = qda_layout._predictor(lambda: models.append(Model()) or models[-1], True)
        with patch("sys.stderr"):
            self.assertEqual([predict(i) for i in ("small", "big", "small")], ["small", "big", "small"])
        self.assertEqual([device for _, device in used], ["cuda:0", "cuda:0", "cpu", "cpu"])
        self.assertNotEqual(used[1][0], used[2][0])
        with self.assertRaisesRegex(RuntimeError, "broken"):
            predict("bad")
        self.assertEqual(qda_layout._predictor(Model, False)("small"), "small")
        self.assertEqual(used[-1][1], "cpu")

    def test_split_stacked_figures_only_at_blank_band(self):
        try:
            import numpy  # noqa: F401
            from PIL import Image, ImageDraw
        except ImportError:
            self.skipTest("Optional layout packages unavailable")
        image = Image.new("RGB", (1000, 1000), "lightgray")
        draw = ImageDraw.Draw(image)
        draw.rectangle((100, 100, 500, 350), fill="black")
        draw.rectangle((100, 450, 500, 700), fill="black")
        detections = [
            ("figure", (100, 100, 500, 700)),
            ("figure_caption", (530, 450, 900, 550)),
            ("figure_caption", (530, 100, 900, 200)),
            ("figure_caption", (100, 780, 900, 860)),  # Distant prose.
        ]
        with patch("qda_layout.subprocess.run") as ocr:
            ocr.side_effect = [subprocess.CompletedProcess([], 0, b"a FIGURE 1.7 Full"),
                               subprocess.CompletedProcess([], 0, b"FIGURE 1.8 Fractional")]
            self.assertEqual(list(qda_layout._numbered_boxes(image, detections)),
                             [("1.7", (84, 84, 912, 400)), ("1.8", (84, 400, 912, 716))])
            draw.rectangle((100, 350, 500, 450), fill="black")
            self.assertEqual(list(qda_layout._numbered_boxes(image, detections)), [])
            self.assertEqual(ocr.call_count, 2)

    def test_padding_stops_at_page_and_caption_edges(self):
        detections = [
            ("figure", (5, 35, 195, 190)), ("figure_caption", (0, 200, 200, 230)),
            ("figure", (250, 20, 399, 270)), ("figure_caption", (205, 100, 240, 145)),
            ("plain text", (10, 0, 80, 15)), ("figure", (0, 0, 0, 0)),
        ]
        self.assertEqual(list(qda_layout.figure_boxes(detections, 400, 280)),
                         [(0, 19, 201, 196), (244, 4, 400, 280)])

    @patch("qda_layout.detector", return_value=("python", "model"))
    @patch("qda_pdf._run")
    def test_match_two_diagrams_and_invalidate_on_replacement(self, render, detector):
        pdf = temp_dir(self) / "chapter.pdf"
        pdf.write_bytes(b"original")

        def detect(config, page, *, references):
            self.assertFalse(references)
            (page.parent / "0.png").write_bytes(b"lower")
            (page.parent / "1.png").write_bytes(b"upper")
            return [(712, 1397, 1412, 1975), (529, 214, 1405, 761)]

        with patch("qda_layout.detect", side_effect=detect) as run:
            self.assertEqual(qda_pdf.figure(pdf, "page_246_180_1097_355.png", "16"), b"upper")
            self.assertEqual(qda_pdf.figure(pdf, "page_246_1097_1097_355.png", "16"), b"lower")
            self.assertEqual(qda_pdf.figure(pdf, "page_16_246_1097_1097_355.png", "1"), b"lower")
            self.assertEqual(run.call_count, 1)
            self.assertEqual(render.call_count, 1)
            pdf.write_bytes(b"replacement")
            self.assertEqual(qda_pdf.figure(pdf, "page_246_180_1097_355.png", "16"), b"upper")
            self.assertEqual(run.call_count, 2)


class Documents(unittest.TestCase):
    def setUp(self):
        self.project = fixture_project(temp_dir(self))
        self.root = self.project.md_dir
        self.client = Client(local_server(self, self.project))

    def test_nested_coding(self):
        name = "Visits/May & June/alpha.md"
        response = upload(self.client, name, b"Field notes", "")
        self.assertEqual(response.json()["name"], name)
        self.assertEqual(upload(self.client, name, b"New", "").status, 409)
        self.assertEqual({f["name"] for f in self.client.get("/api/files").json()},
                         {name, "alpha.md"})
        url = "/api/codes?name=" + quote(name, safe="")
        self.assertEqual(self.client.get(url + "&text=1").json()["content"], "Field notes")
        annotation = dict(id="new", codeId="code-root1", start=0, end=5, text="Field")
        self.assertEqual(self.client.post(url, {"annotations": [annotation]}).status, 200)
        self.assertTrue((self.root / name).with_suffix(".annot.json").exists())
        results = self.client.get("/api/instances?codeId=code-root1").json()
        self.assertEqual({r["file"] for r in results}, {name, "alpha.md"})
        self.assertEqual(next(r["context"] for r in results if r["file"] == name), "Field notes")
        self.assertEqual(self.client.get("/api/codes-overview").json()["codes"][0]["count"], 2)

    def test_project_boundary(self):
        (self.root / "link").symlink_to(self.project.audio_dir)
        (self.root / "bad.md").write_text("text")
        (self.root / "bad.annot.json").symlink_to(self.root / "alpha.annot.json")
        for name in ("../alpha.md", "/alpha.md", "a//alpha.md", "a/./alpha.md",
                     ".git/alpha.md", "codes.json/file.md", "new.annot.json/file.md", "a\\alpha.md", "link/alpha.md", "bad.md"):
            with self.subTest(name=name):
                self.assertEqual(self.client.get("/api/file?name=" + quote(name)).status, 404)
                self.assertEqual(upload(self.client, name, b"Test", "").status, 400)
        self.assertEqual([f["name"] for f in self.client.get("/api/files").json()], ["alpha.md"])
        local = type(self.project)("demo", "Demo", self.root, self.root / "audio")
        local.audio_dir.mkdir()
        (local.audio_dir / "secret.md").write_text("private")
        self.assertIsNone(local.document_path("audio/secret.md"))
        self.assertNotIn(local.audio_dir / "secret.md", local.documents(".md"))

    @unittest.skipUnless(shutil.which("pdftotext"), "Poppler unavailable")
    def test_pdf_round_trip(self):
        data = sample_pdf()
        result = upload(self.client, "Notes/sample.PDF", data, "")
        self.assertEqual(result.status, 200, result.body)
        self.assertEqual(result.json()["ocrPages"], [])
        self.assertEqual(result.json()["name"], "Notes/sample.md")
        content = self.client.get("/api/file?name=Notes/sample.md").json()["content"]
        self.assertIn("## Page 1\n\nDigital interview", content)
        self.assertTrue(next(f["pdf"] for f in self.client.get("/api/files").json()
                             if f["name"] == "Notes/sample.md"))
        source = self.client.get("/api/pdf?name=Notes/sample.md")
        self.assertEqual(source.body, data)
        self.assertEqual(source.header("Cache-Control"), "no-store")
        self.assertEqual(upload(self.client, "Notes/sample.txt", b"x", "").status, 409)
        self.assertEqual(upload(self.client, "broken.pdf", b"%PDF-1.5 junk", "").status, 400)
        self.assertFalse((self.root / "broken.pdf").exists())

    def test_relative_figures_are_scoped_to_the_document_folder(self):
        folder = self.root / "Notes"
        (folder / "Images").mkdir(parents=True)
        (folder / "paper.md").write_text("![Chart](Images/chart.png)")
        chart = folder / "Images" / "chart.png"
        chart.write_bytes(b"\x89PNG\r\n\x1a\n")
        url = "/api/figure?name=Notes%2Fpaper.md&src="
        response = self.client.get(url + "Images%2Fchart.png")
        self.assertEqual(response.body, chart.read_bytes())
        self.assertEqual(response.header("Content-Type"), "image/png")
        self.assertEqual(response.header("Cache-Control"), "no-store")
        (folder / "link.png").symlink_to(chart)
        (folder / "redirect").symlink_to(folder / "Images")
        (folder / "active.svg").write_text("<svg/>")
        (self.root / "other.png").write_bytes(chart.read_bytes())
        for src in ("../other.png", "/other.png", "link.png", "redirect/chart.png",
                    "active.svg", "paper.md", r"Images\chart.png", "https://example.org/chart.png"):
            with self.subTest(src=src):
                self.assertEqual(self.client.get(url + quote(src)).status, 404)

    @patch("qda_layout.detector", return_value=("python", "model"))
    @patch("qda_pdf._page_figures")
    def test_caption_crops_follow_rows_and_require_matching_counts(self, detect, detector):
        (self.root / "chapter.md").write_text("## Page 5\n\nFIGURE 1.3\n\nFIGURE 1.4\n\nFIGURE 1.5")
        pdf = self.root / "chapter.pdf"
        pdf.write_bytes(b"pdf")
        url = "/api/figure?name=chapter.md&page=5&count=3&caption="
        for invalid in ("0", "4", "-1", "2.5", "100", "text"):
            self.assertEqual(self.client.get(url + invalid).status, 404)
        for invalid in ("page=301&count=1", "page=0&count=1", "page=5&count=-1"):
            self.assertEqual(self.client.get(f"/api/figure?name=chapter.md&{invalid}&caption=1").status, 404)
        detect.assert_not_called()
        detect.return_value = [((100, 400, 500, 600), b"bottom"),
                               ((800, 20, 1200, 310), b"right"),
                               ((300, 40, 700, 300), b"left")]
        for index, expected in enumerate((b"left", b"right", b"bottom"), 1):
            response = self.client.get(url + str(index))
            self.assertEqual(response.body, expected)
            self.assertEqual(response.header("Content-Type"), "image/png")
        detect.assert_called_with(pdf, "5", ("python", "model"), references=False)
        detect.return_value = detect.return_value[:2]
        self.assertEqual(self.client.get(url + "1").status, 204)
        detector.return_value = None
        self.assertEqual(self.client.get(url + "1").status, 204)
        pdf.unlink()
        self.assertEqual(self.client.get(url + "1").status, 404)

    @patch("qda_pdf._run")
    @patch("qda_layout.detector", return_value=("python", "model"))
    def test_prose_references_require_unique_printed_numbers(self, detector, render):
        (self.root / "chapter.md").write_text("## Page 7\n\nSee Figure 1.7 and Figure 1.8.")
        (self.root / "chapter.pdf").write_bytes(b"pdf")
        url = "/api/figure?name=chapter.md&page=7&reference="

        def detect(config, page, *, references):
            self.assertTrue(references)
            for i, data in enumerate((b"lower", b"upper", b"ambiguous", b"duplicate")):
                (page.parent / f"{i}.png").write_bytes(data)
            return ["1.8", "1.7", "1.9", "1.9"]

        with patch("qda_pdf.shutil.which", return_value=None):
            self.assertEqual(self.client.get(url + "1.7").status, 204)
        with patch("qda_pdf.shutil.which", return_value="/bin/tesseract"), \
                patch("qda_layout.detect", side_effect=detect):
            self.assertEqual(self.client.get(url + "../1.7").status, 404)
            self.assertEqual(self.client.get(url.replace("page=7", "page=0") + "1.8").status, 404)
            render.assert_not_called()
            self.assertEqual(self.client.get(url + "1.7").body, b"upper")
            self.assertEqual(self.client.get(url + "1.8").body, b"lower")
            self.assertEqual(self.client.get(url + "1.9").status, 204)
            self.assertEqual(self.client.get(url + "1.10").status, 204)
            self.assertEqual(render.call_count, 1)

    @unittest.skipUnless(shutil.which("pdftoppm"), "Poppler unavailable")
    @patch("qda_layout.detector", return_value=None)
    def test_pdf_figure_coordinates(self, detector):
        (self.root / "paper.md").write_text("## Page 2\n\n![Plot](page_1096_1342_410_180.png)")
        (self.root / "paper.pdf").write_bytes(
            sample_pdf(bytes(600 * 300)).replace(b"600 300]", b"600 600]"))
        url = "/api/figure?name=paper.md&src=page_"
        crop = "1096_1342_410_180.png"
        response = self.client.get(url + crop + "&page=2")
        self.assertEqual(response.header("Content-Type"), "image/png")
        self.assertEqual(response.body[:8], b"\x89PNG\r\n\x1a\n")
        self.assertEqual(struct.unpack(">II", response.body[16:24]), (410, 180))
        self.assertEqual(self.client.get(url + "2_" + crop).body, response.body)
        self.assertNotEqual(self.client.get(url + crop + "&page=1").body, response.body)
        with patch("qda_pdf._run") as run:
            for invalid in (crop + "&page=0", crop + "&page=301", "1_1_0_1.png",
                            "5000_1_1_1.png", "1_1_30000_30000.png", "other.png"):
                self.assertEqual(self.client.get(url + invalid).status, 404)
            run.assert_not_called()

    @unittest.skipUnless(shutil.which("pdftoppm"), "Poppler unavailable")
    @patch("qda_layout.detector", return_value=("python", "model"))
    def test_figure_detection_fallback(self, detector):
        pdf = self.root / "paper.pdf"
        pdf.write_bytes(sample_pdf())
        with patch("qda_layout.detect", side_effect=[TimeoutError(), []]) as detect:
            for _ in range(3):
                data = qda_pdf.figure(pdf, "page_50_40_100_80.png", "1")
                self.assertEqual(struct.unpack(">II", data[16:24]), (100, 80))
            # Retry transient failures, but remember that a page had no figures.
            self.assertEqual(detect.call_count, 2)

    @unittest.skipUnless(shutil.which("pdftotext"), "Poppler unavailable")
    def test_existing_pdf_requires_explicit_import(self):
        (self.root / "paper.pdf").write_bytes(sample_pdf())
        listing = self.client.get("/api/files").json()
        self.assertIn({"name": "paper.pdf", "needsImport": True}, listing)
        self.assertFalse((self.root / "paper.md").exists())
        url = "/api/import-pdf?name=paper.pdf"
        self.assertEqual(self.client.post(url, {}).status, 200)
        self.assertEqual(self.client.post(url, {}).status, 409)
        self.assertIn("Digital interview", (self.root / "paper.md").read_text())

    def test_missing_dependency(self):
        with patch("qda_pdf.shutil.which", return_value=None):
            response = upload(self.client, "missing.pdf", sample_pdf(), "")
        self.assertEqual(response.status, 503)
        self.assertIn("Poppler", response.json()["error"])
        self.assertFalse((self.root / "missing.md").exists())

    @unittest.skipUnless(shutil.which("pdftotext") and shutil.which("pdfseparate"), "Poppler unavailable")
    def test_scanned_page_import(self):
        def recognize(directory, inputs):
            self.assertEqual(inputs, {"page-2.pdf": 2})
            self.assertTrue((directory / "page-2.pdf").read_bytes().startswith(b"%PDF"))
            results = directory / "workspace" / "results"
            results.mkdir(parents=True)
            record = {"text": "Scan text", "metadata": {"Source-File": "page-2.pdf"}}
            (results / "output_test.jsonl").write_text(json.dumps(record))

        raw = sample_pdf(bytes(600 * 300))
        with patch("qda_pdf._run_olmocr", side_effect=recognize) as runner:
            text, pages = qda_pdf.extract(raw)
        runner.assert_called_once()
        self.assertEqual(pages, [2])
        self.assertEqual(text, "## Page 1\n\nDigital interview\n\n## Page 2\n\nScan text\n\n")
        with patch("qda_pdf._run_olmocr"):
            response = upload(self.client, "incomplete.pdf", raw, "")
        self.assertEqual(response.status, 400)
        self.assertIn("olmOCR", response.json()["error"])
        self.assertFalse((self.root / "incomplete.md").exists())

    @unittest.skipUnless(os.environ.get("QDA_TEST_OLMOCR") == "1", "opt-in GPU test")
    @unittest.skipUnless(all(shutil.which(t) for t in ("pdftotext", "pdftoppm", "pdfseparate", "olmocr")),
                         "PDF or OCR tools unavailable")
    def test_mixed_pdf(self):
        # Rasterize a different text page to create a real scan without a
        # fixture file or an imaging library.
        raster = subprocess.check_output(
            ["pdftoppm", "-gray", "-singlefile", "-r", "72", "-"],
            input=sample_pdf().replace(b"Digital interview", b"Scanned interview"))
        scan = raster.split(b"\n", 3)[3]
        text, pages = qda_pdf.extract(sample_pdf(scan))
        self.assertEqual(pages, [2])
        self.assertIn("Digital interview", text)
        self.assertIn("## Page 2\n\nScanned interview", text)

    def test_edit_preserves_coded_passages_and_rejects_conflicts(self):
        name = "notes.md"
        (self.root / name).write_text("Some text here.")
        url = "/api/codes?name=" + name
        edit = "/api/edit-text?name=" + name
        before_coding = self.client.get(url + "&text=1").json()
        ann = dict(id="ann1", codeId="code-root1", start=5, end=9, text="text")
        self.assertEqual(self.client.post(url, {"annotations": [ann]}).status, 200)
        self.assertEqual(self.client.post(edit, dict(before_coding, content="new")).status, 409)
        snapshot = self.client.get(url + "&text=1").json()
        for unsafe in ("Some edits here.", "New text and more text."):
            self.assertEqual(self.client.post(edit, dict(snapshot, content=unsafe)).status, 409)
            self.assertEqual((self.root / name).read_text(), "Some text here.")
        response = self.client.post(edit, dict(snapshot, content="📄 Some text here."))
        self.assertEqual(response.json(), {"ok": True, "moved": 1})
        after = self.client.get(url + "&text=1").json()
        self.assertEqual(after["annotations"], [dict(snapshot["annotations"][0], start=8, end=12)])
        self.assertEqual(self.client.post(edit, dict(snapshot, content="old")).status, 409)
        self.assertEqual(self.client.post(url, {"expectedTextRev": snapshot["textRev"],
                                               "annotations": []}).status, 409)
        self.assertEqual(self.client.post("/api/edit-text?name=alpha.md", {}).status, 409)
        self.assertEqual(self.client.post("/api/clean-ocr?name=notes.md", {}).status, 404)

    @unittest.skipUnless(shutil.which("pdftotext"), "Poppler unavailable")
    def test_force_ocr_reviews_even_embedded_text(self):
        def recognize(directory, inputs):
            self.assertEqual(inputs, ["source.pdf"])
            results = directory / "workspace" / "results"
            results.mkdir(parents=True)
            doc = {"text": "New text", "metadata": {},
                   "attributes": {"pdf_page_numbers": [[0, 8, 1]]}}
            (results / "output.jsonl").write_text(json.dumps(doc))

        original = sample_pdf()
        (self.root / "test.pdf").write_bytes(original)
        (self.root / "test.md").write_text("Old text")
        with patch("qda_pdf._run_olmocr", side_effect=recognize):
            result = self.client.post("/api/clean-ocr?name=test.md", {})
        self.assertEqual(result.json(), {"content": "## Page 1\n\nNew text\n\n", "ocrPages": [1]})
        self.assertEqual((self.root / "test.md").read_text(), "Old text")
        self.assertEqual((self.root / "test.pdf").read_bytes(), original)
