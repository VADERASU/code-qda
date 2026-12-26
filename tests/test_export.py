"""Exports: what the tables say, what the archive holds, and who can get them."""
import csv
import hashlib
import io
import json
import os
import shutil
import unittest
import zipfile
from unittest.mock import patch
from urllib.parse import quote

from support import Client, fixture_project, hosted_client, hosted_setup, local_server, signed_in, temp_dir
from qda_projects import Project
from qda_export import root_color

COLORS = {
    "Tools": "#ffff99",
    "Trust": "#1f78b4",
    "sim-to-real": "#6a3d9a",
    "Día 😀": "#fb9a99",
    "A much longer code name / with punctuation": "#33a02c"
}


def table(resp):
    assert resp.status == 200, (resp.status, resp.body)
    assert resp.body.startswith(b"\xef\xbb\xbf")
    return list(csv.DictReader(io.StringIO(resp.body.decode("utf-8-sig"), newline="")))


def utf16(text):
    return len(text.encode("utf-16-le")) // 2


class Exports(unittest.TestCase):
    def setUp(self):
        self.project = fixture_project(temp_dir(self))
        self.md = self.project.md_dir
        self.client = Client(local_server(self, self.project))

    def write(self, name, data):
        (self.md / name).write_text(data if isinstance(data, str) else json.dumps(data), encoding="utf-8")

    def document(self, stem, text, *codings):
        """codings: (id, codeId, quote, extra)"""
        self.write(stem + ".md", text)
        annotations = []
        for key, code, passage, extra in codings:
            start = utf16(text[:text.index(passage)])
            annotations.append({"id": key, "codeId": code, "text": passage, "start": start,
                                "end": start + utf16(passage), **extra})
        self.write(stem + ".annot.json", annotations)

    def codes(self):
        self.write("codes.json", [
            {"id": "root", "name": "Tools", "parentId": None, "order": 0, "color": "#1f78b4", "memo": "=Any tool\nor aid"},
            {"id": "kid", "name": "Sim", "parentId": "root", "order": 0},
            {"id": "deep", "name": "Gazebo", "parentId": "kid", "order": 0},
            {"id": "other", "name": "Trust*", "parentId": None, "order": 0, "color": "#a6cee3"}])

    def passages(self, query=""):
        return table(self.client.get("/api/export/passages" + query))

    def test_transcript_row(self):
        row, = self.passages()
        self.assertEqual((row["document"], row["speaker"], row["audio_start"], row["audio_end"]),
                         ("alpha.md", "PARTICIPANT", "0:00:02", "0:00:04"))
        self.assertEqual((row["quote"], row["code"], row["status"], row["coded_by"]),
                         ("Mostly with a simulator first.", "Tools", "current", ""))
        self.assertIn(row["quote"], row["context"])

    def test_speaker_is_blank_when_transcript_and_text_disagree(self):
        path = self.md / "alpha.md"
        path.write_text(path.read_text() + "\nextra")
        self.assertEqual(self.passages()[0]["speaker"], "")

    def test_positions_count_codepoints(self):
        self.codes()
        text = "# Day 1\n\n## Page 7\n\n😀😀 so happy 😀 today"
        self.document("beta", text, ("a1", "deep", "happy 😀", {}), ("a2", "other", "today", {}))
        rows = self.passages("?name=beta.md")
        for row, quoted in zip(rows, ("happy 😀", "today"), strict=True):
            self.assertEqual(row["quote"], quoted)
            self.assertEqual(text[int(row["start"]):int(row["end"])], quoted)
            self.assertEqual((row["page"], row["section"]), ("7", "Day 1"))
        self.assertEqual(rows[0]["code_path"], "Tools / Sim / Gazebo")

    def test_co_codes_notes_and_people(self):
        self.codes()
        who = {"by": "alice", "ts": "2026-12-01T10:00:00+00:00"}
        self.document("beta", "one two three", ("a1", "kid", "two", who), ("a2", "other", "two", {}))
        self.write("beta.notes.json", [{"id": "n1", "start": 4, "end": 7, "text": "two", "entries": [
            {"id": "e1", "body": "Why?", "ts": "2026-12-02T10:00:00+00:00", "by": "bob"},
            {"id": "e2", "body": "Because", "ts": "2026-12-03T10:00:00+00:00", "by": "alice"}]}])
        first, second = self.passages("?name=beta.md")
        self.assertEqual((first["coded_by"], first["coded_at"], first["other_codes"]),
                         ("alice", who["ts"], "Trust*"))
        self.assertEqual(second["other_codes"], "Tools / Sim")
        self.assertEqual(first["notes"], "bob (2026-12-02): Why?\nalice (2026-12-03): Because")
        body = self.client.get("/api/export/passages?name=beta.md&people=0").body
        for name in (b"alice", b"bob", b"notes", b"coded_by"):
            self.assertNotIn(name, body)

    def test_filters(self):
        self.codes()
        self.document("beta", "one two three", ("a1", "root", "one", {}), ("a2", "deep", "two", {}),
                      ("a3", "other", "three", {}))
        ids = lambda query: [r["coding_id"] for r in self.passages(query)]  # noqa: E731
        self.assertEqual(ids("?codeId=root"), ["a1", "a2"])
        self.assertEqual(ids("?codeId=root&direct=1"), ["a1"])
        self.assertEqual(ids("?codeId=other&name=alpha.md"), [])
        for query in ("?codeId=gone", "?name=gone.md", "?name=../secret.md"):
            self.assertEqual(self.client.get("/api/export/passages" + query).status, 404, query)

    def test_changed_text_and_missing_codes_are_marked(self):
        self.codes()
        self.document("beta", "one two", ("a1", "root", "one", {"stale": True}), ("a2", "gone", "two", {}))
        rows = {r["coding_id"]: r for r in self.passages("?name=beta.md")}
        self.assertEqual((rows["a1"]["status"], rows["a1"]["quote"], rows["a1"]["start"]),
                         ("text changed since coding", "one", ""))
        self.assertEqual((rows["a2"]["status"], rows["a2"]["quote"], rows["a2"]["code_id"]),
                         ("code not in codebook", "two", "gone"))

    def test_formulas_are_defused(self):
        self.codes()
        self.document("beta", '=HYPERLINK("x") "quoted", yes', ("a1", "root", '=HYPERLINK("x") "quoted", yes', {}))
        self.assertEqual(self.passages("?name=beta.md")[0]["quote"], '\'=HYPERLINK("x") "quoted", yes')
        self.assertEqual(table(self.client.get("/api/export/codebook"))[1]["memo"], "'=Any tool\nor aid")

    def test_codebook(self):
        self.codes()
        self.write("alpha.annot.json", [])
        self.document("beta", "one two", ("a1", "root", "one", {}), ("a2", "deep", "two", {}))
        self.document("gamma", "one two", ("a3", "deep", "two", {}))
        rows = table(self.client.get("/api/export/codebook?format=csv"))
        self.assertEqual([(r["code_path"], r["level"], r["codings"], r["codings_with_subcodes"],
                           r["documents_with_subcodes"], r["color"]) for r in rows],
                         [("Trust*", "1", "0", "0", "0", "#a6cee3"),
                          ("Tools", "1", "1", "3", "2", "#1f78b4"),
                          ("Tools / Sim", "2", "0", "2", "2", "#1f78b4"),
                          ("Tools / Sim / Gazebo", "3", "2", "2", "2", "#1f78b4")])
        text = self.client.get("/api/export/codebook?format=md").body.decode()
        blue = '<span style="color:#1f78b4">■</span>'
        self.assertIn('- <span style="color:#a6cee3">■</span> **Trust\\*** (0) · light blue `#a6cee3`\n'
                      f"- {blue} **Tools** (3) · dark blue `#1f78b4`\n\n  =Any tool\n  or aid\n\n"
                      f"  - {blue} **Sim** (2)\n", text)
        self.assertEqual(self.client.get("/api/export/codebook?format=exe").status, 400)

    def test_unsaved_color_matches_the_app(self):
        # Expected values computed with hashColor in static/state.js.
        for name, color in COLORS.items():
            self.assertEqual(root_color({"name": name, "color": None}), color, name)

    def archive(self, query=""):
        resp = self.client.get("/api/export/archive" + query)
        self.assertEqual(resp.status, 200)
        self.assertIn("demo-archive-", resp.header("Content-Disposition"))
        self.assertEqual(int(resp.header("Content-Length")), len(resp.body))
        zf = zipfile.ZipFile(io.BytesIO(resp.body))
        self.assertIsNone(zf.testzip())
        files = {name.split("/", 1)[1]: zf.read(name) for name in zf.namelist()}
        for line in files["SHA256SUMS"].decode().splitlines():
            digest, name = line.split("  ", 1)
            self.assertEqual(hashlib.sha256(files[name]).hexdigest(), digest)
        return files

    def test_archive(self):
        (self.md / "Week 1").mkdir()
        self.document("Week 1/día", "one", ("a1", "code-root1", "one", {}))
        (self.md / "Week 1" / "fig.PNG").write_bytes(b"png")
        (self.md / "alpha.pdf").write_bytes(b"%PDF")
        (self.md / ".backups").mkdir()
        self.write(".backups/codes.json", [])
        self.write("stray.sh", "secret")
        outside = temp_dir(self) / "outside.png"
        outside.write_bytes(b"outside")
        os.symlink(outside, self.md / "link.png")
        before = {p: p.stat().st_mtime_ns for p in self.md.rglob("*")}
        files = self.archive()
        self.assertEqual(set(files), {
            "documents/codes.json", "documents/alpha.md", "documents/alpha.tx.json", "documents/alpha.annot.json",
            "documents/alpha.pdf", "documents/Week 1/día.md", "documents/Week 1/día.annot.json",
            "documents/Week 1/fig.PNG", "coded-passages.csv", "codebook.csv", "codebook.md", "README.txt", "SHA256SUMS"})
        self.assertEqual(files["documents/alpha.md"], (self.md / "alpha.md").read_bytes())
        self.assertEqual({p: p.stat().st_mtime_ns for p in self.md.rglob("*")}, before)

    @unittest.skipUnless(shutil.which("pdftoppm"), "Poppler unavailable")
    @patch("qda_layout.detector", return_value=None)
    def test_archive_figures_match_the_reader(self, detector):
        from test_documents import sample_pdf
        (self.md / "Book").mkdir()
        name, titled = "page_50_40_100_80.png", "page_2_60_40_100_80.png"
        text = f"## Page 1\n\n![A plot](./{name})\n\n## Page 2\n\n![B]\n({titled})\n\n![C](kept.png \"C\")\n"
        self.write("Book/ch.md", text + "![D](https://example.org/x.png) ![E](../alpha.png)")
        (self.md / "Book" / "ch.pdf").write_bytes(sample_pdf(bytes(600 * 300)))
        (self.md / "Book" / "kept.png").write_bytes(b"own image")
        files = self.archive()
        for src, page in ((name, 1), (titled, 2)):
            seen = self.client.get(f"/api/figure?name=Book%2Fch.md&src={src}&page={page}").body
            self.assertTrue(seen.startswith(b"\x89PNG"))
            self.assertEqual(files["documents/Book/" + src], seen)
        self.assertEqual(files["documents/Book/kept.png"], b"own image")
        self.assertEqual(files["documents/Book/ch.md"], (self.md / "Book" / "ch.md").read_bytes())
        self.assertNotIn("missing-figures.csv", files)
        self.assertFalse((self.md / "Book" / name).exists())

    def test_archive_lists_figures_it_cannot_save(self):
        name = "page_50_40_100_80.png"
        self.write("ch.md", f"## Page 1\n\n![A]({name})\n\n## Page 2\n\n![B]({name})\n\n![C](page_9_9_9_9.png)")
        (self.md / "ch.pdf").write_bytes(b"%PDF")
        self.write("nopdf.md", "![D](gone.png)")

        def reasons(crop, **limits):
            with patch("qda_pdf.figure", side_effect=crop), \
                    patch("qda_export.FIGURE_SECONDS", limits.get("FIGURE_SECONDS", 240)):
                files = self.archive()
            self.assertIn(b"missing-figures.csv", files["README.txt"])
            rows = csv.DictReader(io.StringIO(files["missing-figures.csv"].decode("utf-8-sig")))
            return files, {(r["document"], r["page"], r["figure"]): r["reason"] for r in rows}

        files, rows = reasons(lambda pdf, src, page: b"png" + page.encode())
        self.assertNotIn("documents/" + name, files)
        self.assertEqual(files["documents/page_9_9_9_9.png"], b"png2")
        self.assertEqual({k: v.split()[0] for k, v in rows.items()},
                         {("ch.md", "1", name): "the", ("ch.md", "2", name): "the", ("nopdf.md", "1", "gone.png"): "no"})
        files, rows = reasons(lambda *args: b"same picture")
        self.assertEqual(files["documents/" + name], b"same picture")
        files, rows = reasons(lambda *args: None)
        self.assertIn("could not be cropped", rows["ch.md", "2", "page_9_9_9_9.png"])
        files, rows = reasons(lambda *args: b"png", FIGURE_SECONDS=-1)
        self.assertIn("ran out of time", rows["ch.md", "2", "page_9_9_9_9.png"])

    def test_archive_opens_as_a_project(self):
        files = self.archive("?audio=1")
        self.assertEqual(files["audio/alpha.16k.opus"], (self.project.audio_dir / "alpha.16k.opus").read_bytes())
        copy = temp_dir(self)
        for name, data in files.items():
            (copy / name).parent.mkdir(parents=True, exist_ok=True)
            (copy / name).write_bytes(data)
        client = Client(local_server(self, Project("copy", "Copy", copy / "documents", copy / "audio")))
        self.assertEqual(table(client.get("/api/export/passages")), self.passages())
        self.assertTrue(client.get("/api/files").json()[0]["audioAvailable"])

    def test_empty_project(self):
        for path in self.md.iterdir():
            path.unlink()
        self.assertEqual(self.passages(), [])
        self.assertEqual(table(self.client.get("/api/export/codebook")), [])
        self.assertIn("README.txt", self.archive())


class HostedExports(unittest.TestCase):
    def test_members_only_and_logged(self):
        env = hosted_setup(self)
        alice = signed_in(env, "alice@example.edu")
        bob = signed_in(env, "bob@example.edu")
        for kind in ("passages", "codebook", "archive"):
            path = f"/p/alpha/api/export/{kind}"
            self.assertEqual(hosted_client(env).get(path).status, 401)
            self.assertEqual(bob.get(path).status, 404)
            self.assertEqual(alice.get(path).status, 200)
        logged = (env["state"] / "audit.log").read_text()
        self.assertEqual(logged.count('"export"'), 3)
        self.assertEqual(alice.get("/p/alpha/api/export/passages?name=" + quote("../../beta/md/two.md")).status, 404)


if __name__ == "__main__":
    unittest.main()
