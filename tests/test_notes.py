"""Notes on passages: storage, per-note changes, and following codings,
merges and text edits."""
import json
import unittest

import qda_notes
from support import Client, fixture_project, hosted_setup, local_server, signed_in, temp_dir

PASSAGE = "Mostly with a simulator first."
START, END = 90, 120        # PASSAGE in the fixture's alpha.md, coded as ann-1


def coding(ann_id, code_id, start, end, text="x"):
    return {"id": ann_id, "codeId": code_id, "start": start, "end": end, "text": text}


def note(note_id, start, end, code_ids=()):
    return {"id": note_id, "start": start, "end": end, "text": "x", "codeIds": list(code_ids),
            "entries": [{"id": "e", "body": "b", "ts": "2026-01-01T00:00:00+00:00"}]}


class FollowCodings(unittest.TestCase):
    """qda_notes.follow_codings: which notes go with a coding's change."""

    def follow(self, notes, before, after):
        changed = qda_notes.follow_codings(notes, before, after)
        return changed, [(n["start"], n["end"], n["codeIds"]) for n in notes]

    def test_note_about_a_code_follows_its_resize(self):
        before = [coding("a", "A", 0, 10), coding("b", "B", 0, 10)]
        after = [coding("a", "A", 2, 10), coding("b", "B", 0, 10)]
        changed, notes = self.follow([note("n", 0, 10, ["A"]), note("m", 0, 10, ["B"])],
                                     before, after)
        self.assertTrue(changed)
        self.assertEqual(notes, [(2, 10, ["A"]), (0, 10, ["B"])])

    def test_passage_note_stays_while_any_coding_does(self):
        before = [coding("a", "A", 0, 10), coding("b", "B", 0, 10)]
        after = [coding("a", "A", 2, 10), coding("b", "B", 0, 10)]
        self.assertEqual(self.follow([note("n", 0, 10)], before, after), (False, [(0, 10, [])]))

    def test_passage_note_follows_when_every_coding_moves_together(self):
        before = [coding("a", "A", 0, 10), coding("b", "B", 0, 10)]
        after = [coding("a", "A", 2, 10), coding("b", "B", 2, 10)]
        self.assertEqual(self.follow([note("n", 0, 10)], before, after), (True, [(2, 10, [])]))

    def test_passage_note_stays_when_codings_split_up(self):
        before = [coding("a", "A", 0, 10), coding("b", "B", 0, 10)]
        after = [coding("a", "A", 2, 10), coding("b", "B", 0, 8)]
        self.assertEqual(self.follow([note("n", 0, 10)], before, after), (False, [(0, 10, [])]))

    def test_note_about_two_codes_stays_while_one_remains(self):
        before = [coding("a", "A", 0, 10), coding("b", "B", 0, 10)]
        after = [coding("a", "A", 2, 10), coding("b", "B", 0, 10)]
        changed, notes = self.follow([note("n", 0, 10, ["A", "B"])], before, after)
        self.assertEqual(notes, [(0, 10, ["A", "B"])])

    def test_recoding_rewrites_the_code_a_note_is_about(self):
        before = [coding("a", "A", 0, 10)]
        after = [coding("a", "C", 0, 10)]
        changed, notes = self.follow([note("n", 0, 10, ["A"]), note("m", 0, 10)], before, after)
        self.assertEqual(notes, [(0, 10, ["C"]), (0, 10, [])])

    def test_removing_a_coding_leaves_its_note(self):
        before = [coding("a", "A", 0, 10)]
        self.assertEqual(self.follow([note("n", 0, 10, ["A"])], before, []),
                         (False, [(0, 10, ["A"])]))

    def test_stale_and_document_notes_never_move(self):
        stale = dict(note("n", 0, 10, ["A"]), stale=True)
        before, after = [coding("a", "A", 0, 10)], [coding("a", "A", 2, 10)]
        changed, notes = self.follow([stale, note("d", None, None)], before, after)
        self.assertEqual(notes, [(0, 10, ["A"]), (None, None, [])])


class LocalNotes(unittest.TestCase):
    def setUp(self):
        self.project = fixture_project(temp_dir(self))
        self.md = self.project.md_dir
        self.client = Client(local_server(self, self.project))

    def change(self, body, status=200, name="alpha.md"):
        resp = self.client.post(f"/api/notes?name={name}", body)
        self.assertEqual(resp.status, status, resp.body)
        return resp.json()

    def add(self, text="Why first?", **extra):
        body = {"action": "add", "start": START, "end": END, "text": PASSAGE, "body": text}
        return self.change({**body, **extra})

    def stored(self):
        path = self.md / "alpha.notes.json"
        return json.loads(path.read_text()) if path.exists() else []

    def save_codings(self, annotations):
        rev = self.client.get("/api/codes?name=alpha.md").json()["rev"]
        resp = self.client.post("/api/codes?name=alpha.md", {"annotations": annotations, "rev": rev})
        self.assertEqual(resp.status, 200, resp.body)

    def test_add_and_read_back(self):
        self.assertEqual(self.client.get("/api/notes?name=alpha.md").json()["notes"], [])
        data = self.add(codeIds=["code-root1"])
        [served] = data["notes"]
        self.assertEqual(served["id"], data["id"])
        self.assertEqual((served["start"], served["end"], served["text"]), (START, END, PASSAGE))
        self.assertEqual(served["codeIds"], ["code-root1"])
        self.assertEqual(served["entries"][0]["body"], "Why first?")
        self.assertTrue(served["entries"][0]["mine"])  # no accounts locally
        [stored] = self.stored()
        self.assertNotIn("by", stored["entries"][0])
        self.assertNotIn("mine", stored["entries"][0])
        self.assertEqual(self.client.get("/api/notes?name=alpha.md").json()["notes"], data["notes"])

    def test_add_refuses_bad_input(self):
        self.change({"action": "add", "start": START, "end": END, "text": "something else",
                     "body": "x"}, 409)
        self.change({"action": "add", "start": END, "end": START, "text": PASSAGE, "body": "x"}, 400)
        self.change({"action": "add", "start": START, "end": END, "text": PASSAGE, "body": "  "}, 400)
        self.change({"action": "add", "start": START, "end": END, "text": PASSAGE, "body": "x",
                     "codeIds": "code-root1"}, 400)
        self.change({"action": "add", "body": "x", "codeIds": ["code-root1"]}, 400)
        self.change({"action": "shout"}, 400)
        self.assertEqual(self.client.post("/api/notes?name=missing.md", {}).status, 404)
        self.assertEqual(self.stored(), [])

    def test_unknown_codes_are_dropped_and_merged_ones_redirected(self):
        tree = json.loads((self.md / "codes.json").read_text())
        tree.append({"id": "code-two", "name": "Two", "parentId": None, "order": 1})
        (self.md / "codes.json").write_text(json.dumps(tree))
        self.assertTrue(self.client.post("/api/merge-code?from=code-two&into=code-root1").json()["ok"])
        data = self.add(codeIds=["code-two", "nope", "code-root1"])
        self.assertEqual(data["notes"][0]["codeIds"], ["code-root1"])

    def test_document_note(self):
        data = self.change({"action": "add", "body": "Interview ran short."})
        self.assertEqual((data["notes"][0]["start"], data["notes"][0]["end"]), (None, None))

    def test_related_notes_distinguish_links_from_current_codings(self):
        url = "/api/related-notes?codeId=code-root1"
        linked = self.add(codeIds=["code-root1"])["id"]
        general = self.add()["id"]
        self.change({"action": "add", "body": "Overlapping", "start": START + 1, "end": END, "text": PASSAGE[1:]})
        self.change({"action": "add", "body": "Document note"})
        self.change({"action": "resolve", "id": linked, "resolved": True})
        folder = self.md / "Part 1"
        folder.mkdir()
        (folder / "two.md").write_text("x")
        other = [note("link", 0, 1, ["code-root1"]), note("general", 0, 1),
                 dict(note("old", 0, 1, ["code-root1"]), stale=True)]
        qda_notes.write_notes(folder / "two.notes.json", other)
        qda_notes.write_notes(folder / "missing.notes.json", other)
        (folder / "two.annot.json").write_text(json.dumps([
            dict(coding("a", "code-root1", 0, 1), stale=True), coding("b", "other", 0, 1)]))
        rows = self.client.get(url).json()
        self.assertCountEqual([(r["file"], r["note"]["id"], r["coded"]) for r in rows],
                              [("alpha.md", linked, True), ("alpha.md", general, True),
                               ("Part 1/two.md", "link", False), ("Part 1/two.md", "old", False)])
        self.save_codings([])
        [remaining] = [r for r in self.client.get(url).json() if r["file"] == "alpha.md"]
        self.assertEqual(remaining["note"]["id"], linked)
        self.assertIn("resolved", remaining["note"])
        self.assertFalse(remaining["coded"])
        self.assertEqual(self.client.get("/api/related-notes").status, 400)
        self.assertEqual(self.client.get("/api/related-notes?codeId=bad%20id").status, 400)

    def test_thread_lifecycle(self):
        note_id = self.add()["id"]
        data = self.change({"action": "reply", "id": note_id, "body": "Because of safety."})
        first, reply = data["notes"][0]["entries"]
        self.change({"action": "resolve", "id": note_id, "resolved": True})
        self.assertIn("resolved", self.stored()[0])
        self.change({"action": "reply", "id": note_id, "body": "Reopening."})
        self.assertNotIn("resolved", self.stored()[0])
        self.change({"action": "edit", "id": note_id, "entryId": first["id"], "body": "Why first??"})
        edited = self.stored()[0]["entries"][0]
        self.assertEqual(edited["body"], "Why first??")
        self.assertIn("edited", edited)
        self.change({"action": "delete", "id": note_id, "entryId": reply["id"]})
        self.assertEqual(len(self.stored()[0]["entries"]), 2)
        for entry in self.stored()[0]["entries"]:
            self.change({"action": "delete", "id": note_id, "entryId": entry["id"]})
        self.assertFalse((self.md / "alpha.notes.json").exists())
        self.change({"action": "reply", "id": note_id, "body": "x"}, 404)

    def test_notes_follow_a_resized_coding(self):
        about = self.add(codeIds=["code-root1"])["id"]
        passage = self.add()["id"]
        annotations = self.client.get("/api/codes?name=alpha.md").json()["annotations"]
        annotations[0].update(start=START + 7, text=PASSAGE[7:])
        self.save_codings(annotations)
        notes = {n["id"]: n for n in self.stored()}
        for note_id in (about, passage):
            self.assertEqual((notes[note_id]["start"], notes[note_id]["end"]), (START + 7, END))
            self.assertEqual(notes[note_id]["text"], PASSAGE[7:])

    def test_removing_the_coding_keeps_the_note(self):
        self.add(codeIds=["code-root1"])
        self.save_codings([])
        [kept] = self.stored()
        self.assertEqual((kept["start"], kept["end"], kept["codeIds"]), (START, END, ["code-root1"]))

    def test_prune_and_delete_keep_note_only_branches(self):
        self.save_codings([])
        for key, parent in [("child", "code-root1"), ("empty", None)]:
            self.client.post("/api/add-code", {"id": key, "name": key, "parentId": parent})
        folder = self.md / "nested"
        folder.mkdir()
        (folder / "other.md").write_text(PASSAGE)
        data = self.change({"action": "add", "body": "Keep this", "codeIds": ["child"],
                            "text": PASSAGE, "start": 0, "end": len(PASSAGE)}, name="nested/other.md")
        self.change({"action": "resolve", "id": data["id"], "resolved": True}, name="nested/other.md")
        result = self.client.post("/api/prune-codes").json()
        self.assertEqual(result["pruned"], 1)
        self.assertEqual({n["id"] for n in result["codeTree"]}, {"code-root1", "child"})
        for key in ("child", "code-root1"):
            result = self.client.post(f"/api/delete-code?id={key}").json()
            self.assertFalse(result["ok"])
            self.assertIn("nested/other.md", result["error"])
        self.change({"action": "delete", "id": data["id"], "entryId": data["notes"][0]["entries"][0]["id"]},
                    name="nested/other.md")
        self.assertEqual(self.client.post("/api/prune-codes").json()["pruned"], 2)

    def test_code_memos_survive_renames_and_merge_and_can_be_cleared(self):
        self.save_codings([])
        base = self.client.get("/api/codes-overview").json()["codeTree"]

        def save(tree, old):
            return self.client.post("/api/save-codes", {"codeTree": tree, "codeTreeBase": old})

        self.assertEqual(save([dict(base[0], memo="x" * 20001)], base).status, 400)
        self.assertEqual(save([dict(base[0], memo="First")], base).status, 200)
        self.assertEqual(save([dict(base[0], memo="Competing")], base).status, 409)
        tree = save([dict(base[0], name="Renamed")], base).json()["codeTree"]
        self.assertEqual(tree[0]["memo"], "First")
        self.client.post("/api/add-code", {"id": "child", "name": "Child", "memo": "Second"})
        self.assertFalse(self.client.post("/api/delete-code?id=child").json()["ok"])
        self.assertEqual(self.client.post("/api/prune-codes").json()["pruned"], 0)
        data = self.client.post("/api/merge-code?from=child&into=code-root1").json()
        self.assertEqual(data["codeTree"][0]["memo"], "First\n\nChild\nSecond")
        tree = self.client.get("/api/codes?name=alpha.md").json()["codeTree"]
        self.assertEqual(tree, data["codeTree"])
        self.assertNotIn("memo", save([dict(tree[0], memo="")], tree).json()["codeTree"][0])
        self.assertEqual(self.client.post("/api/prune-codes").json()["pruned"], 1)

    def test_merge_rewrites_notes_and_backs_them_up(self):
        tree = json.loads((self.md / "codes.json").read_text())
        tree.append({"id": "code-two", "name": "Two", "parentId": None, "order": 1})
        (self.md / "codes.json").write_text(json.dumps(tree))
        self.add(codeIds=["code-two", "code-root1"])
        self.add(codeIds=["code-two"])
        data = self.client.post("/api/merge-code?from=code-two&into=code-root1").json()
        self.assertTrue(data["ok"])
        self.assertEqual([n["codeIds"] for n in self.stored()], [["code-root1"], ["code-root1"]])
        backup = self.md / data["backup"] / "alpha.notes.json"
        self.assertEqual(json.loads(backup.read_text())[1]["codeIds"], ["code-two"])

    def test_transcript_edit_moves_notes_or_marks_them_stale(self):
        self.add()
        self.change({"action": "add", "body": "Whole interview."})
        resp = self.client.post("/api/tx-edit?name=alpha.md",
                                {"seg": "s0001", "text": "How do you use the robot arm?"})
        self.assertEqual(resp.status, 200, resp.body)
        moved, document = self.stored()
        shift = len(" arm")
        self.assertEqual((moved["start"], moved["end"]), (START + shift, END + shift))
        self.assertNotIn("stale", moved)
        self.assertIsNone(document["start"])
        resp = self.client.post("/api/tx-edit?name=alpha.md",
                                {"seg": "s0002", "text": "Mostly in a simulator first."})
        self.assertEqual(resp.status, 200, resp.body)
        self.assertTrue(self.stored()[0]["stale"])

    def test_text_edit_moves_notes_and_never_blocks_on_one(self):
        name = "plain.md"
        (self.md / name).write_text("Alpha beta gamma. Delta epsilon.")
        self.change({"action": "add", "start": 18, "end": 31, "text": "Delta epsilon",
                     "body": "Moves"}, name=name)
        self.change({"action": "add", "start": 6, "end": 10, "text": "beta",
                     "body": "Goes stale"}, name=name)
        snapshot = self.client.get(f"/api/codes?name={name}&text=1").json()
        resp = self.client.post(f"/api/edit-text?name={name}",
                                dict(snapshot, content="Alpha BETA gamma! Delta epsilon."))
        self.assertEqual(resp.status, 200, resp.body)
        moved, stale = json.loads((self.md / "plain.notes.json").read_text())
        self.assertEqual((moved["start"], moved["end"]), (18, 31))
        self.assertNotIn("stale", moved)
        self.assertTrue(stale["stale"])
        resp = self.client.post(f"/api/edit-text?name={name}",
                                dict(self.client.get(f"/api/codes?name={name}&text=1").json(),
                                     content="New: Alpha BETA gamma! Delta epsilon."))
        self.assertEqual(resp.status, 200, resp.body)
        moved, stale = json.loads((self.md / "plain.notes.json").read_text())
        self.assertEqual((moved["start"], moved["end"]), (23, 36))
        self.assertEqual((stale["start"], stale["end"]), (6, 10))  # stale notes stay put

    def test_upload_will_not_reuse_a_stem_with_notes(self):
        (self.md / "fresh.notes.json").write_text("[]")
        resp = self.client.post("/api/upload?file=fresh.md", b"# Fresh\n",
                                headers={"Content-Type": "application/octet-stream"})
        self.assertEqual(resp.status, 409, resp.body)


class HostedNotes(unittest.TestCase):
    def setUp(self):
        self.env = hosted_setup(self)
        self.alice = signed_in(self.env, "alice@example.edu")
        self.carol = signed_in(self.env, "carol@example.edu")
        self.url = "/p/alpha/api/notes?name=one.md"

    def test_everyone_sees_notes_but_only_authors_change_entries(self):
        start = (self.env["alpha"].md_dir / "one.md").read_text().index(PASSAGE)
        resp = self.carol.post(self.url, {"action": "add", "start": start,
                                          "end": start + len(PASSAGE), "text": PASSAGE,
                                          "body": "Carol's memo", "by": "alice"})
        self.assertEqual(resp.status, 200, resp.body)
        note_id = resp.json()["id"]
        [mine] = resp.json()["notes"][0]["entries"]
        self.assertEqual(mine["by"], "carol")
        self.assertTrue(mine["mine"])

        [seen] = self.alice.get(self.url).json()["notes"]
        self.assertFalse(seen["entries"][0]["mine"])
        for action in ("edit", "delete"):
            resp = self.alice.post(self.url, {"action": action, "id": note_id,
                                              "entryId": mine["id"], "body": "Hijacked"})
            self.assertEqual(resp.status, 403, resp.body)
        resp = self.alice.post(self.url, {"action": "reply", "id": note_id, "body": "Agreed"})
        self.assertEqual(resp.json()["notes"][0]["entries"][1]["by"], "alice")
        resp = self.alice.post(self.url, {"action": "resolve", "id": note_id, "resolved": True})
        self.assertEqual(resp.json()["notes"][0]["resolved"]["by"], "alice")
        stored = json.loads((self.env["alpha"].md_dir / "one.notes.json").read_text())
        self.assertEqual(stored[0]["entries"][0]["body"], "Carol's memo")

    def test_device_actions_retry_safely_and_keep_authorship(self):
        add = {"action": "add", "body": "First", "clientId": "new-thread", "owner": "carol@example.edu"}
        self.assertEqual(self.alice.post(self.url, add).status, 403)
        self.assertEqual(self.carol.post(self.url, dict(add, clientId="bad id")).status, 400)
        for _ in range(2):
            result = self.carol.post(self.url, add).json()
            self.assertEqual(result["id"], "new-thread")
            self.assertEqual(len(result["notes"]), 1)
        reply = dict(add, action="reply", id="new-thread", clientId="reply", body="Second")
        for _ in range(2):
            result = self.carol.post(self.url, reply).json()
            self.assertEqual(len(result["notes"][0]["entries"]), 2)
        self.assertEqual(self.carol.post(self.url, dict(reply, body="Different")).status, 409)
        edit = {"action": "edit", "id": "new-thread", "entryId": "reply", "body": "Third", "previous": "Second"}
        for _ in range(2):
            self.assertEqual(self.carol.post(self.url, edit).status, 200)
        self.assertEqual(self.carol.post(self.url, dict(edit, body="Fourth")).status, 409)
        self.assertEqual(self.carol.post(self.url, dict(edit, action="delete")).status, 409)
        self.assertEqual(self.carol.post(self.url, {"action": "resolve", "id": "new-thread",
                                                   "lastEntry": "new-thread", "resolved": True}).status, 409)
        for client, mine in [(self.alice, False), (self.carol, True)]:
            snapshot = client.get("/p/alpha/api/codes?name=one.md&text=1").json()
            entry = snapshot["notes"][0]["entries"][1]
            self.assertEqual((entry["body"], entry["by"], entry["mine"]), ("Third", "carol", mine))

    def test_other_projects_cannot_read_or_write(self):
        bob = signed_in(self.env, "bob@example.edu")
        self.assertNotEqual(bob.get("/p/alpha/api/related-notes?codeId=code-root1").status, 200)
        self.assertNotEqual(bob.get(self.url).status, 200)
        self.assertNotEqual(bob.post(self.url, {"action": "add", "body": "x"}).status, 200)
        self.assertFalse((self.env["alpha"].md_dir / "one.notes.json").exists())


if __name__ == "__main__":
    unittest.main()
