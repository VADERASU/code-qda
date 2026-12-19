"""Data safety: atomic writes, input validation, concurrent and stale saves."""
import json
import os
import threading
import unittest
from unittest import mock

from support import Client, fixture_project, local_server, temp_dir, txfmt


class AtomicWrite(unittest.TestCase):
    def test_keeps_mode_and_replaces_whole(self):
        path = temp_dir(self) / "f.json"
        path.write_text("old")
        os.chmod(path, 0o640)
        txfmt.write_text_atomic(path, "new")
        self.assertEqual(path.read_text(), "new")
        self.assertEqual(os.stat(path).st_mode & 0o777, 0o640)

    def test_failure_leaves_original_and_no_temp_file(self):
        base = temp_dir(self)
        path = base / "f.json"
        path.write_text("original")
        with mock.patch("txfmt.os.replace", side_effect=OSError("disk full")):
            with self.assertRaises(OSError):
                txfmt.write_text_atomic(path, "replacement")
        self.assertEqual(path.read_text(), "original")
        self.assertEqual(sorted(p.name for p in base.iterdir()), ["f.json"])

    def test_writes_through_symlinks(self):
        base = temp_dir(self)
        real = base / "real.json"
        real.write_text("a")
        link = base / "link.json"
        link.symlink_to(real)
        txfmt.write_text_atomic(link, "b")
        self.assertTrue(link.is_symlink())
        self.assertEqual(real.read_text(), "b")


class Saves(unittest.TestCase):
    def setUp(self):
        self.project = fixture_project(temp_dir(self))
        self.server = local_server(self, self.project)
        self.client = Client(self.server)
        self.md = self.project.md_dir

    def codes(self):
        return json.loads((self.md / "codes.json").read_text())

    def load(self, name="alpha.md"):
        resp = self.client.get(f"/api/codes?name={name}")
        self.assertEqual(resp.status, 200)
        return resp.json()

    def test_hostile_values_never_stored(self):
        data = self.load()
        tree = data["codeTree"] + [
            {"id": "ok-1", "name": "Fine", "parentId": None, "order": 1,
             "color": "red;background:url(https://evil.example/x)"},
            {"id": '"><img src=x onerror=alert(1)>', "name": "Bad id", "parentId": None},
        ]
        resp = self.client.post("/api/codes?name=alpha.md",
                                {"codeTree": tree, "annotations": data["annotations"],
                                 "rev": data["rev"]})
        self.assertEqual(resp.status, 200, resp.body)
        stored = {n["id"]: n for n in self.codes()}
        self.assertIn("ok-1", stored)
        self.assertNotIn("color", stored["ok-1"])
        self.assertFalse(any("<" in n["id"] for n in stored.values()))

        bad = dict(data["annotations"][0], id='x" onmouseover="alert(1)')
        resp = self.client.post("/api/codes?name=alpha.md",
                                {"annotations": [bad], "rev": resp.json()["rev"]})
        self.assertEqual(resp.status, 400)

    def test_cannot_create_files_for_missing_transcripts(self):
        resp = self.client.post("/api/codes?name=nothing.md", {"annotations": []})
        self.assertEqual(resp.status, 404)
        self.assertFalse((self.md / "nothing.annot.json").exists())

    def test_stale_tab_does_not_erase_new_codes(self):
        stale = self.load()
        # Someone else adds a code after this tab loaded.
        resp = self.client.post("/api/add-code", {"id": "theirs-1", "name": "Theirs",
                                                  "parentId": None, "order": 5})
        self.assertEqual(resp.status, 200)
        # The stale tab saves its whole (older) tree.
        resp = self.client.post("/api/codes?name=alpha.md",
                                {"codeTree": stale["codeTree"],
                                 "annotations": stale["annotations"], "rev": stale["rev"]})
        self.assertEqual(resp.status, 200)
        self.assertIn("theirs-1", {n["id"] for n in self.codes()})
        resp = self.client.post("/api/save-codes", {"codeTree": stale["codeTree"]})
        self.assertIn("theirs-1", {n["id"] for n in resp.json()["codeTree"]})

    def test_stale_tab_does_not_undo_others_edits(self):
        """A tab sends its whole tree plus the tree it last synced (the base).
        Codes it didn't touch keep whatever others have done to them since."""
        self.client.post("/api/add-code", {"id": "spare-1", "name": "Spare", "parentId": None,
                                           "order": 3})
        stale = self.load()
        base = stale["codeTree"]
        # Another person renames one code and prunes the unused one.
        other = Client(self.server)
        tree = other.get("/api/codes?name=alpha.md").json()["codeTree"]
        for node in tree:
            if node["id"] == "code-root1":
                node["name"] = "Tools (renamed)"
        other.post("/api/save-codes", {"codeTree": tree, "codeTreeBase": base})
        other.post("/api/prune-codes")
        # The stale tab makes its own edit: a new code, used by a new annotation.
        mine = [dict(n) for n in base] + [{"id": "mine-1", "name": "Mine", "parentId": None,
                                           "order": 9}]
        annotations = stale["annotations"] + [dict(stale["annotations"][0], id="ann-2",
                                                    codeId="mine-1")]
        resp = self.client.post("/api/codes?name=alpha.md",
                                {"codeTree": mine, "codeTreeBase": base,
                                 "annotations": annotations, "rev": stale["rev"]})
        self.assertEqual(resp.status, 200, resp.body)
        codes = {n["id"]: n["name"] for n in self.codes()}
        self.assertEqual(codes, {"code-root1": "Tools (renamed)", "mine-1": "Mine"})

    def test_own_edits_win_and_used_codes_survive(self):
        stale = self.load()
        base = stale["codeTree"]
        # Someone deletes a code (it was unused at the time)...
        self.client.post("/api/add-code", {"id": "gone-1", "name": "Gone", "parentId": None})
        fresh = self.load()
        self.client.post("/api/delete-code?id=gone-1")
        # ...while a tab that still has it codes a passage with it and renames Tools.
        mine = [dict(n) for n in fresh["codeTree"]]
        for node in mine:
            if node["id"] == "code-root1":
                node["name"] = "Instruments"
        annotations = fresh["annotations"] + [dict(fresh["annotations"][0], id="ann-3",
                                                   codeId="gone-1")]
        resp = self.client.post("/api/codes?name=alpha.md",
                                {"codeTree": mine, "codeTreeBase": fresh["codeTree"],
                                 "annotations": annotations, "rev": fresh["rev"]})
        self.assertEqual(resp.status, 200, resp.body)
        codes = {n["id"]: n["name"] for n in self.codes()}
        self.assertEqual(codes["code-root1"], "Instruments")
        self.assertIn("gone-1", codes, "a code an annotation uses is never dropped")
        self.assertIsNotNone(base)

    def test_stale_annotation_save_is_refused(self):
        first = self.load()
        resp = self.client.post("/api/codes?name=alpha.md",
                                {"annotations": first["annotations"][:0], "rev": first["rev"]})
        self.assertEqual(resp.status, 200)
        new_rev = resp.json()["rev"]
        self.assertEqual(new_rev, self.load()["rev"])
        # A second tab still holding the first version.
        resp = self.client.post("/api/codes?name=alpha.md",
                                {"annotations": first["annotations"], "rev": first["rev"]})
        self.assertEqual(resp.status, 409)
        self.assertEqual(resp.json()["rev"], new_rev)
        self.assertEqual(json.loads((self.md / "alpha.annot.json").read_text()), [])

    def test_transcript_edit_invalidates_open_coding_view(self):
        before = self.load()
        resp = self.client.post("/api/tx-edit?name=alpha.md",
                                {"seg": "s0001", "text": "How do you use the robot arm?",
                                 "by": "rolando"})
        self.assertEqual(resp.status, 200, resp.body)
        tx = txfmt.load(self.md / "alpha.tx.json")
        self.assertEqual(tx["edits"][-1]["by"], "rolando")  # local mode: client says
        resp = self.client.post("/api/codes?name=alpha.md",
                                {"annotations": before["annotations"], "rev": before["rev"]})
        self.assertEqual(resp.status, 409)

    def test_concurrent_code_additions_all_land(self):
        errors = []

        def add(i):
            try:
                client = Client(self.server)
                resp = client.post("/api/add-code", {"id": f"c-{i}", "name": f"Code {i}",
                                                     "parentId": None, "order": i})
                if resp.status != 200:
                    errors.append(resp.status)
            except Exception as e:  # pragma: no cover - reported below
                errors.append(e)

        threads = [threading.Thread(target=add, args=(i,)) for i in range(20)]
        for t in threads:
            t.start()
        for t in threads:
            t.join()
        self.assertEqual(errors, [])
        ids = {n["id"] for n in self.codes()}
        self.assertTrue({f"c-{i}" for i in range(20)} <= ids)
        self.assertEqual(self.client.post("/api/add-code", {"id": "c-1", "name": "Dup"}).status, 409)

    def test_descendant_annotations_count_and_protect_their_parent(self):
        child = {"id": "child", "name": "Simulators", "parentId": "code-root1"}
        self.assertTrue(self.client.post("/api/add-code", child).json()["ok"])
        ann = dict(self.load()["annotations"][0], codeId="child")
        (self.md / "alpha.annot.json").write_text(json.dumps([None, {"codeId": []}, ann]))

        overview = self.client.get("/api/codes-overview").json()
        self.assertEqual(overview["codes"], [{"id": "child", "count": 1}])
        instances = self.client.get("/api/instances?codeId=code-root1").json()
        self.assertEqual([(i["file"], i["annotId"]) for i in instances],
                         [("alpha.md", ann["id"])])
        self.assertFalse(self.client.post("/api/delete-code?id=code-root1").json()["ok"])
        self.assertEqual(self.client.post("/api/prune-codes").json()["pruned"], 0)
        self.assertEqual({n["id"] for n in self.codes()}, {"code-root1", "child"})

    def test_passage_context_and_relationships(self):
        self.client.post("/api/add-code", {"id": "child", "name": "Subcode", "parentId": "code-root1"})
        text = "## Page 12\n\n# Arrival\n\n🚌 Before.\n\n  🚉 **Hello** there.  \n\nAfter."
        (self.md / "alpha.md").write_text(text)
        start = len(text.split("Hello")[0].encode("utf-16-le")) // 2
        ann = dict(id="one", codeId="code-root1", start=start, end=start + 5, text="Hello")
        annotations = [
            dict(ann, id="later", start=start + 8, end=start + 13, text="there"),
            ann, dict(ann, id="two", codeId="child"),
            dict(ann, id="same", codeId="exact"),
            dict(ann, id="over", codeId="partial", start=start + 2, text="llo"),
            dict(ann, id="near", codeId="adjacent", end=start, start=start - 2, text="**"),
            dict(ann, id="old", stale=True, text="Original"),
            dict(ann, id="bad", start=5000, end=5100, text="Missing"),
        ]
        (self.md / "alpha.annot.json").write_text(json.dumps(annotations))
        note = dict(ann, codeIds=[], entries=[dict(id="e1", body="Review", ts="2026-01-01")])
        (self.md / "alpha.notes.json").write_text(json.dumps([
            note, dict(note, id="old", stale=True), dict(note, id="nearby", start=start + 1)
        ]))
        items = self.client.get("/api/instances?codeId=code-root1&passages=1").json()
        self.assertEqual(len(items), 4)
        first = items[0]
        self.assertEqual((first["section"], first["page"]), ("Arrival", "12"))
        self.assertEqual(first["length"], len(text) + 2)
        self.assertEqual(first["context"], "  🚉 **Hello** there.  ")
        self.assertEqual((first["contextStart"], first["contextEnd"]), (7, 12))
        self.assertEqual(first["before"], "🚌 Before.\n\n")
        self.assertEqual(first["after"], "\n\nAfter.")
        self.assertEqual(first["codes"], ["code-root1", "child", "exact"])
        self.assertEqual(first["overlap"], ["partial"])
        self.assertEqual([a["id"] for a in first["matches"]], ["one", "two"])
        self.assertEqual([n["id"] for n in first["notes"]], ["one"])
        self.assertEqual(items[1]["matches"][0]["id"], "later")
        self.assertTrue(all(p["stale"] and not p["notes"] for p in items[2:]))

    def test_recode_only_the_expected_application(self):
        self.client.post("/api/add-code", {"id": "next", "name": "Next"})
        original = self.load()["annotations"][0]
        another = dict(original, id="later", start=1, end=2, text="x")
        path = self.md / "alpha.annot.json"
        path.write_text(json.dumps([dict(original, by="sam", ts="2026-01-01"), another]))
        url = "/api/recode?name=alpha.md"
        request = dict(annotation=original, target="next")
        for change in [dict(target="missing"), dict(target="code-root1"),
                       dict(annotation=dict(original, start=0))]:
            self.assertEqual(self.client.post(url, {**request, **change}).status, 409)
        self.assertEqual(self.client.post(url, request).status, 200)
        self.assertEqual(self.client.post(url, request).status, 409)
        self.assertEqual(self.load()["annotations"], [
            dict(original, by="sam", ts="2026-01-01", codeId="next"), another])

    def test_delete_and_prune_still_work(self):
        self.client.post("/api/add-code", {"id": "unused-1", "name": "Unused", "parentId": None})
        resp = self.client.post("/api/delete-code?id=code-root1")
        self.assertFalse(resp.json()["ok"])  # still used by an annotation
        resp = self.client.post("/api/prune-codes")
        self.assertEqual(resp.json()["pruned"], 1)
        self.assertEqual({n["id"] for n in self.codes()}, {"code-root1"})


class Merges(unittest.TestCase):
    """Merging one code into another rewrites every transcript's codings."""

    def setUp(self):
        self.project = fixture_project(temp_dir(self), stems=("alpha", "beta", "gamma"))
        self.server = local_server(self, self.project)
        self.client = Client(self.server)
        self.md = self.project.md_dir
        for code in ({"id": "dup", "name": "Instruments", "parentId": None, "color": "#e31a1c"},
                     {"id": "dup-child", "name": "Lidar", "parentId": "dup"},
                     {"id": "kid", "name": "Simulators", "parentId": "code-root1", "order": 0}):
            self.assertTrue(self.client.post("/api/add-code", code).json()["ok"])
        alpha = self.annotations("alpha")
        first = alpha[0]
        other = {"start": 0, "end": 5, "text": first["text"][:5]}
        self.write("alpha", alpha + [
            dict(first, id="ann-2", codeId="dup"),                        # repeats ann-1
            dict(first, **other, id="ann-3", codeId="dup", ts="2026-12-01T10:00:00+00:00", by="ana"),
            dict(first, **other, id="ann-4", codeId="dup-child"),
        ])
        self.write("beta", self.annotations("beta") + [dict(first, **other, id="ann-5", codeId="dup")])
        self.before = {stem: (self.md / f"{stem}.annot.json").read_text() for stem in ("alpha", "beta")}

    def annotations(self, stem):
        return json.loads((self.md / f"{stem}.annot.json").read_text())

    def write(self, stem, annotations):
        (self.md / f"{stem}.annot.json").write_text(json.dumps(annotations))

    def codes(self):
        return {n["id"]: n for n in json.loads((self.md / "codes.json").read_text())}

    def merge(self, source, target):
        return self.client.post(f"/api/merge-code?from={source}&into={target}")

    def test_merge_moves_codings_and_subcodes_and_keeps_a_backup(self):
        resp = self.merge("dup", "code-root1")
        self.assertEqual(resp.status, 200, resp.body)
        data = resp.json()
        self.assertEqual((data["ok"], data["moved"], data["duplicates"], data["subcodes"]), (True, 2, 1, 1))
        self.assertEqual(data["files"], ["alpha.md", "beta.md"])

        alpha = {a["id"]: a for a in self.annotations("alpha")}
        self.assertNotIn("ann-2", alpha)  # code-root1 already coded that span
        self.assertEqual(alpha["ann-3"]["codeId"], "code-root1")
        self.assertEqual((alpha["ann-3"]["ts"], alpha["ann-3"]["by"]), ("2026-12-01T10:00:00+00:00", "ana"))
        self.assertEqual(alpha["ann-4"]["codeId"], "dup-child")
        self.assertEqual({a["codeId"] for a in self.annotations("beta")}, {"code-root1"})

        codes = self.codes()
        self.assertNotIn("dup", codes)
        self.assertEqual(codes["dup-child"]["parentId"], "code-root1")
        self.assertNotIn("color", codes["dup-child"])
        self.assertGreater(codes["dup-child"]["order"], codes["kid"]["order"])
        self.assertEqual({n["id"] for n in data["codeTree"]}, set(codes))

        log = json.loads((self.md / "code-merges.json").read_text())
        self.assertEqual([(e["from"], e["into"], e["name"], e["codings"]) for e in log],
                         [("dup", "code-root1", "Instruments", 2)])

        # The backup holds everything as it was, and is never listed as a transcript.
        backup = self.md / data["backup"]
        self.assertTrue(data["backup"].startswith(".backups/"))
        self.assertIn('"dup"', (backup / "codes.json").read_text())
        for stem, text in self.before.items():
            self.assertEqual((backup / f"{stem}.annot.json").read_text(), text)
        self.assertFalse((backup / "gamma.annot.json").exists())
        listed = [f["name"] for f in self.client.get("/api/files").json()]
        self.assertEqual(sorted(listed), ["alpha.md", "beta.md", "gamma.md"])

    def test_refused_merges_change_nothing(self):
        codes = self.codes()
        for source, target in (("dup", "dup"), ("dup", "dup-child"), ("dup", "missing")):
            data = self.merge(source, target).json()
            self.assertFalse(data["ok"], (source, target))
        self.assertEqual(self.merge("dup", "bad%20id").status, 400)
        self.assertEqual(self.codes(), codes)
        self.assertFalse((self.md / ".backups").exists())
        self.assertFalse((self.md / "code-merges.json").exists())

    def test_stale_tab_saves_to_the_merged_code(self):
        """A tab that loaded gamma before the merge still has the old code. Its
        new codings go to the code that took over, and it cannot bring the old
        code back by editing it."""
        stale = self.client.get("/api/codes?name=gamma.md").json()
        self.assertTrue(self.merge("dup", "code-root1").json()["ok"])
        first = stale["annotations"][0]
        tree = [dict(n, name="Instruments (renamed)") if n["id"] == "dup" else n for n in stale["codeTree"]]
        tree = [dict(n, name="Lidar scans") if n["id"] == "dup-child" else n for n in tree]
        annotations = stale["annotations"] + [
            dict(first, id="ann-8", codeId="dup"),                        # repeats ann-1
            dict(first, start=0, end=5, id="ann-9", codeId="dup"),
        ]
        resp = self.client.post("/api/codes?name=gamma.md",
                                {"codeTree": tree, "codeTreeBase": stale["codeTree"],
                                 "annotations": annotations, "rev": stale["rev"]})
        self.assertEqual(resp.status, 200, resp.body)
        self.assertTrue(resp.json()["redirected"])
        saved = {a["id"]: a["codeId"] for a in self.annotations("gamma")}
        self.assertEqual(saved, {"ann-1": "code-root1", "ann-9": "code-root1"})
        codes = self.codes()
        self.assertNotIn("dup", codes)
        # Its own edit to the moved sub-code stands, under the new parent.
        self.assertEqual((codes["dup-child"]["name"], codes["dup-child"]["parentId"]),
                         ("Lidar scans", "code-root1"))
        # A save with nothing to redirect says nothing about it.
        resp = self.client.post("/api/codes?name=gamma.md",
                                {"annotations": self.annotations("gamma"), "rev": resp.json()["rev"]})
        self.assertNotIn("redirected", resp.json())

    def test_redirects_follow_chained_merges(self):
        import qda_coding
        (self.md / "code-merges.json").write_text(json.dumps([
            {"from": "x", "into": "dup"}, {"from": "dup", "into": "code-root1"},
            {"from": "gone", "into": "deleted"}, {"from": "loop-a", "into": "loop-b"},
            {"from": "loop-b", "into": "loop-a"}, "junk"]))
        present = {"code-root1", "kid"}
        self.assertEqual(qda_coding.code_redirects(self.project, present),
                         {"x": "code-root1", "dup": "code-root1"})
        # A code back in the codebook is left alone.
        self.assertEqual(qda_coding.code_redirects(self.project, present | {"dup"}), {"x": "dup"})

    def test_repeating_a_merge_cut_short_finishes_it(self):
        import qda_coding
        write_json = qda_coding.write_json

        def fail_on_log(path, data, **kw):
            if path.name == "code-merges.json":
                raise OSError("disk full")
            return write_json(path, data, **kw)

        with mock.patch.object(qda_coding, "write_json", fail_on_log):
            self.assertEqual(self.merge("dup", "code-root1").status, 500)
        self.assertIn("dup", self.codes())  # the codebook still lists it
        data = self.merge("dup", "code-root1").json()
        self.assertTrue(data["ok"])
        self.assertEqual((data["moved"], data["duplicates"]), (0, 0))
        self.assertNotIn("dup", self.codes())
        self.assertEqual({a["codeId"] for a in self.annotations("beta")}, {"code-root1"})
        self.assertEqual(sorted(a["id"] for a in self.annotations("alpha")), ["ann-1", "ann-3", "ann-4"])


if __name__ == "__main__":
    unittest.main()
