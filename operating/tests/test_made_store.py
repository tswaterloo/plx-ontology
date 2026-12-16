"""The one store of made things (``operating.made_store``) in Postgres: every made thing is one
item whose versions are all kept (a follow-up, an edit, a grid edit, a restore each a new
version), its content sealed at rest when the switch is on and opened only for a reader,
the upload desk's files and grid saves are its items, and the migration copies the old
directories exactly (counted, digest-checked, never twice), refuses files it does not know
and is undone exactly, leaving the old directories as they were.

Evidence label: ``isolated-fixture`` (a scratch Postgres database)."""
from __future__ import annotations

import hashlib
import json
import os
from pathlib import Path
import sqlite3
import tempfile
import unittest
from unittest import mock

from operating import instruct_files as files
from operating import made_migrate as mm
from operating import made_store as made
from operating.tests.made_testdb import MadeDb


class MadeStoreTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls) -> None:
        cls.db = MadeDb()

    @classmethod
    def tearDownClass(cls) -> None:
        cls.db.drop()

    def setUp(self) -> None:
        self.db.clear()
        self.store = self.db.store()
        self.tmp = Path(tempfile.mkdtemp(prefix="made-store-"))

    def test_every_version_is_kept_and_a_restore_is_a_new_version(self) -> None:
        desk = files.UploadDesk(None, self.store)
        first = desk.prepare("k-ana", name="Plan.docx", kind="docx", data=b"v1", target=None)
        # a follow-up keeps the next version of the same item, not a second file
        follow = desk.prepare("k-ana", name="Plan.docx", kind="docx", data=b"v2", target=None,
                              version_of=first["file_id"])
        self.assertEqual(first["item_id"], follow["item_id"])
        item = first["item_id"]
        self.store.restore(item, 1, by_key="k-ana", by_name="Ana")
        got = [(v["n"], v["source"], self.store.body(item, v["n"]))
               for v in self.store.version_list(item)]
        self.assertEqual(got, [(3, "restore", b"v1"), (2, "ask_follow_up", b"v2"),
                               (1, "ask", b"v1")])
        self.assertEqual(self.store.body(item), b"v1")
        # every version's file is served to its owner, to nobody else
        self.assertEqual(desk.file_for(("k-ana",), follow["file_id"]), b"v2")
        self.assertIsNone(desk.file_for(("k-ben",), follow["file_id"]))
        self.assertEqual(desk.held_for(("k-ben",), [first["file_id"]]), set())
        # a version of a file the reader does not hold is refused, nothing kept
        with self.assertRaises(files.FileRefused):
            desk.prepare("k-ben", name="x.docx", kind="docx", data=b"x", target=None,
                         version_of=first["file_id"])
        self.assertEqual(self.store.owned("k-ben"), [])
        # one writer: a version made on one that is no longer the newest is refused
        with self.assertRaises(files.FileRefused) as refused:
            desk.prepare("k-ana", name="Plan.docx", kind="docx", data=b"v9", target=None,
                         version_of=follow["file_id"], strict_version=True)
        self.assertEqual(refused.exception.code, "overtaken")
        self.assertEqual(len(self.store.version_list(item)), 3)

    def test_sharing_an_ask_file_is_that_item_and_ending_it_keeps_the_owners_file(self) -> None:
        from operator_api.shared_items import SharedItems
        desk = files.UploadDesk(None, self.store)
        made_file = desk.prepare("k-ana", name="POs.pdf", kind="pdf", data=b"%PDF po",
                                 target=None)
        shared = SharedItems(self.store)
        item = shared.create(kind="file", title="POs", owner_key="k-ana", owner_name="Ana",
                             owner_ids=("k-ana",), answer_id="ans_1", thread="ask:c",
                             file_id=made_file["file_id"], file_name="POs.pdf",
                             file_kind="pdf", file_bytes=b"%PDF po")
        self.assertEqual(item["id"], made_file["item_id"])      # one item, not a copy
        shared.grant(item["id"], person_key="k-ben", email="ben@x", name="Ben", oid="o",
                     role="view", granted_by="k-ana")
        self.assertEqual([i["id"] for i, _a in shared.shared_with(["k-ben"])], [item["id"]])
        shared.delete(item["id"])
        self.assertEqual(shared.shared_with(["k-ben"]), [])
        self.assertEqual(shared.owned("k-ana"), [])
        self.assertEqual(desk.file_for(("k-ana",), made_file["file_id"]), b"%PDF po")

    def test_each_source_migrates_as_the_user_who_can_read_it(self) -> None:
        # 12-15 box: the API's user cannot read the Assist documents (0600)
        if os.geteuid() == 0:
            self.skipTest("root reads every file")
        state = self._old_dirs()
        doc = next((state / "assist-docs").rglob("*.docx"))
        doc.chmod(0)
        self.addCleanup(doc.chmod, 0o600)
        code, out = mm.migrate(self.store, state)
        self.assertEqual((code, out["unreadable"], out["first"]), (2, 1, [str(doc)]))
        self.assertEqual(self.store.owned_by_any(("employee:a",)), [])   # nothing written
        code, out = mm.migrate(self.store, state, sources=["instruct", "shared", "ask_docs"])
        self.assertEqual((code, sorted(out["copied"])),
                         (0, ["ask_doc", "instruct_file", "instruct_row", "shared_item"]), out)
        doc.chmod(0o600)
        code, out = mm.migrate(self.store, state, sources=["assist"])
        self.assertEqual((code, out["copied"], out["verify"]["problems"]),
                         (0, {"assist_doc": 1}, []), out)
        self.assertEqual(mm.verify(self.store, state, out["run_id"])["problems"], [])

    def test_a_migration_stopped_midway_resumes_without_a_duplicate(self) -> None:
        state = self._old_dirs()
        real, calls = mm.Run.mark, []

        def crash(run, source, key, item_id, tx=None):
            calls.append(source)
            if source == "assist_doc":          # copied, then the process dies before marking
                raise SystemExit("killed")
            return real(run, source, key, item_id, tx)
        with mock.patch.object(mm.Run, "mark", crash):
            with self.assertRaises(SystemExit):
                mm.migrate(self.store, state)
        code, out = mm.migrate(self.store, state)
        self.assertEqual((code, out["problems"]), (0, []), out)
        with self.store.engine.tx() as tx:
            items = tx.one("SELECT COUNT(*) AS n FROM made.items")["n"]
            events = tx.one("SELECT COUNT(*) AS n FROM made.upload_events")["n"]
        self.assertEqual((items, events), (7, 4))     # each source once

    def test_without_postgres_a_served_process_refuses_and_locks_never_starve_the_pool(
            self) -> None:
        with mock.patch.dict(os.environ, {"PLX_ONTOLOGY_PG": "only"}):
            with mock.patch.dict(os.environ, {"PLX_PG_DSN": ""}):
                with self.assertRaises(made.NoStore):
                    made.MadeStore.for_dsn(None)

            class Backend:
                pg_dsn = None
            with self.assertRaises(made.NoStore):
                made.MadeStore.for_backend(Backend())
        # six writers each holding a lock while they write, over a pool of four: all finish
        import threading
        done, errors = [], []

        def write(i):
            try:
                with self.store.locked(f"k{i}"):
                    self.store.create(kind="doc", title=f"d{i}", owner_key="k", owner_name="",
                                      owner_ids=("k",), origin="living_doc", body=b"x",
                                      name="d")
                    done.append(i)
            except Exception as error:  # noqa: BLE001 - collected and asserted below
                errors.append(repr(error))
        threads = [threading.Thread(target=write, args=(i,)) for i in range(6)]
        for t in threads:
            t.start()
        for t in threads:
            t.join(60)
        self.assertEqual((sorted(done), errors), (list(range(6)), []))

    def test_assist_owners_are_read_from_real_matters(self) -> None:
        # 12-15 cutover: this read ran only against a stand-in in the rehearsal and failed on
        # the box (a jsonb ? taken for a placeholder, then no SELECT for the API's login)
        import psycopg
        from operating.pg.migrate import MIGRATIONS_DIR
        try:
            with psycopg.connect(self.db.dsn, autocommit=True) as conn:
                conn.execute("CREATE SCHEMA IF NOT EXISTS assist")
                conn.execute("DROP TABLE IF EXISTS assist.matters")
                conn.execute("CREATE TABLE assist.matters (owner_person text, plan jsonb)")
                # the API's read goes through 0143's function: refused until it exists
                with self.assertRaises(RuntimeError):
                    mm._assist_owners(self.store)
                rows = (("oid-ann", {"prepared_documents": [{"artifact_id": "doc_1"},
                                                            {"title": "no id"}]}),
                        ("oid-bob", {"prepared_documents": {"not": "a list"}}),
                        ("oid-cy", {"acts": []}),
                        ("oid-ann", {"prepared_documents": [{"artifact_id": "doc_2"}]}),
                        ("oid-bob", {"prepared_documents": [{"artifact_id": "doc_2"}]}))
                for owner, plan in rows:
                    conn.execute("INSERT INTO assist.matters VALUES (%s, %s)",
                                 (owner, json.dumps(plan)))
                conn.execute((MIGRATIONS_DIR / "0143_made_assist_owners.sql").read_text())
            # one listed for two people is nobody's
            self.assertEqual(mm._assist_owners(self.store), {"doc_1": "oid-ann", "doc_2": ""})
        finally:
            with psycopg.connect(self.db.dsn, autocommit=True) as conn:
                conn.execute("DROP SCHEMA IF EXISTS assist CASCADE")

    def test_two_processes_one_store_and_n_items_none_lost(self) -> None:
        # each API process has its own store object over the one database
        other = self.db.store()
        for n in (1, 10, 60):
            self.db.clear()
            made_ids = {self.store.create(kind="file", title=f"f{i}", owner_key="k", owner_name="",
                                          owner_ids=("k",), origin="ask", body=b"%d" % i,
                                          name=f"f{i}.pdf")["id"] for i in range(n)}
            seen = [i["id"] for i in other.owned_by_any(("k",))]
            self.assertEqual((len(seen), set(seen)), (n, made_ids))

    def test_content_is_sealed_at_rest_and_opens_only_for_a_reader(self) -> None:
        from operating.record_door import context, local, sealed
        from operating.tests import test_record_door as rd
        env = rd.Env(self.tmp)
        cols = [*rd.policy_doc()["columns"], *({"table": t, "column": c,
                                                "class": "confidential"}
                                               for t, c in made.SEALED_COLUMNS)]
        Path(env.cfg["policy"]).write_text(json.dumps(rd.policy_doc(columns=cols)))
        env.door = local.build_door(env.cfg)
        env.client = local.client(env.cfg, env.door, env.keys)
        context.use_door(env.sealer, env.client)
        self.addCleanup(context.reset_door)
        with mock.patch.dict(os.environ, {sealed.SWITCH: "on"}):
            item = self.store.create(kind="doc", title="Margins", owner_key="k-ana",
                                     owner_name="Ana", owner_ids=("k-ana",), origin="ask",
                                     body=b"margin 41.2% on PO 5598", name="m.docx")["id"]
            seq = self.store.append(item, "k-ana", "Ana", b"yjs: PO 5598")
            import psycopg
            with psycopg.connect(self.db.dsn) as conn:
                body, flag = conn.execute("SELECT body, sealed FROM made.versions").fetchone()
                data = conn.execute("SELECT data FROM made.updates").fetchone()[0]
            self.assertEqual(flag, 1)
            for raw in (bytes(body), bytes(data)):
                self.assertNotIn(b"5598", raw)
            # nobody reading (a background job): said, never empty bytes
            with self.assertRaises(made.Unopened) as no:
                self.store.body(item)
            self.assertEqual(no.exception.why, "no_reader")
            with context.reading_as(rd.who(rd.ALICE, ["Door.Staff"])):
                self.assertEqual(self.store.body(item), b"margin 41.2% on PO 5598")
                self.assertEqual(self.store.updates(item), [(seq, b"yjs: PO 5598")])
            # a reader the door gives no staff role opens nothing
            with context.reading_as(rd.who("oid-guest")):
                with self.assertRaises(made.Unopened):
                    self.store.body(item)

    def _old_dirs(self) -> Path:
        state = self.tmp / "state"
        (state / "instruct" / "files").mkdir(parents=True)
        rows = []
        for i, reader in enumerate(("employee:a", "employee:a", "employee:b")):
            data = f"file {i}".encode()
            fid = made.file_id_of(data)
            (state / "instruct" / "files" / fid).write_bytes(data)
            rows.append({"event": "prepared", "upload_id": f"up_{i}", "reader": reader,
                         "file_id": fid, "name": f"F{i}.docx", "kind": "docx", "size": len(data),
                         "digest": hashlib.sha256(data).hexdigest(), "target": None,
                         "people": [], "at": "2026-12-10T10:00:00Z"})
        rows.append({"event": "approved", "upload_id": "up_0", "reader": "employee:a",
                     "preview_hash": "h", "live": False, "at": "2026-12-10T10:01:00Z"})
        orphan = b"nobody's"
        (state / "instruct" / "files" / made.file_id_of(orphan)).write_bytes(orphan)
        (state / "instruct" / "files" / (rows[0]["file_id"] + ".ocr.json")).write_text("{}")
        (state / "instruct" / "uploads.jsonl").write_text(
            "".join(json.dumps(r) + "\n" for r in rows))
        (state / "assist-docs" / "doc_1").mkdir(parents=True)
        (state / "assist-docs" / "doc_1" / "Batch card.docx").write_bytes(b"PK assist")
        (state / "ask_docs").mkdir()
        doc = {"id": "d_" + "1" * 24, "owner": "employee:a", "title": "Notes", "rev": 1,
               "acl": [{"principal": "employee:a", "role": "own", "name": "A"}],
               "content": {"type": "doc"}, "comments": []}
        (state / "ask_docs" / f"{doc['id']}.json").write_text(json.dumps(doc))
        (state / "ask_docs" / f"{doc['id']}.versions.json").write_text(json.dumps(
            [{"n": 1, "rev": 1, "label": "Opened", "content": {"type": "doc"},
              "title": "Notes"}]))
        (state / "shared-items" / "files").mkdir(parents=True)
        db = sqlite3.connect(state / "shared-items" / "shared.sqlite")
        db.executescript(
            "CREATE TABLE items (id TEXT PRIMARY KEY, kind TEXT, title TEXT, owner_key TEXT, "
            "owner_name TEXT, owner_ids TEXT, answer_id TEXT, thread TEXT, file_id TEXT, "
            "file_name TEXT, file_kind TEXT, link_access TEXT, seq INTEGER, bytes INTEGER, "
            "access_epoch INTEGER, created_at REAL, updated_at REAL, deleted_at REAL);"
            "CREATE TABLE updates (item_id TEXT, seq INTEGER, at REAL, author_key TEXT, "
            "author_name TEXT, data BLOB);"
            + "".join(f"CREATE TABLE {t} (item_id TEXT);" for t in mm.SHARED_TABLES[1:]
                      if t != "updates"))
        db.execute("INSERT INTO items VALUES ('s_1', 'doc', 'Shared plan', 'employee:a', 'A', "
                   "'[]', NULL, NULL, NULL, NULL, NULL, 'off', 1, 4, 0, 1.0, 2.0, NULL)")
        db.execute("INSERT INTO updates VALUES ('s_1', 1, 1.5, 'employee:a', 'A', ?)",
                   (b"\x01yjs",))
        db.commit()
        db.close()
        return state

    def _tree(self, root: Path) -> dict[str, str]:
        return {str(p.relative_to(root)): hashlib.sha256(p.read_bytes()).hexdigest()
                for p in sorted(root.rglob("*")) if p.is_file()}

    def test_migration_copies_exactly_once_verifies_refuses_unknown_and_undoes(self) -> None:
        state = self._old_dirs()
        before = self._tree(state)
        code, dry = mm.migrate(self.store, state, dry=True)
        self.assertEqual(code, 0, dry)
        self.assertEqual(self.store.owned_by_any(("employee:a", "employee:b", "")), [])
        code, out = mm.migrate(self.store, state)
        self.assertEqual((code, out["problems"]), (0, []), out)
        self.assertEqual(out["copied"], {"instruct_row": 4, "instruct_file": 4,
                                         "shared_item": 1, "ask_doc": 1, "assist_doc": 1})
        self.assertEqual(out["copied"], dry["copied"])
        self.assertEqual(out["found"]["instruct_ocr_cache_left"], 1)
        # each file is its reader's item; the file no journal row names is nobody's
        desk = files.UploadDesk(None, self.store)
        a = [r["file_id"] for r in json.loads("[" + ",".join(
            (state / "instruct" / "uploads.jsonl").read_text().split("\n")[:-1]) + "]")
            if r["event"] == "prepared"]
        self.assertEqual(desk.held_for(("employee:a",), a), set(a[:2]))
        self.assertEqual(desk.held_for(("employee:b",), a), {a[2]})
        self.assertEqual(desk.get("employee:a", "up_0")["status"], "would_upload")
        self.assertEqual(len(self.store.owned("")), 2)     # the orphan and the Assist file
        self.assertEqual(self.store.get("s_1")["title"], "Shared plan")
        self.assertEqual(self.store.version_list("d_" + "1" * 24)[0]["label"], "Opened")
        # each living doc and shared item is checked by content, not only counted
        self.assertEqual(self.store.updates("s_1"), [(1, b"\x01yjs")])
        with self.store.engine.tx() as tx:
            tx.x("UPDATE made.updates SET data = ? WHERE item_id = 's_1'", (b"\x01changed",))
        self.store.put_state("d_" + "1" * 24, b'{"id": "changed"}')
        self.assertEqual(sorted(mm.verify(self.store, state, out["run_id"])["problems"]),
                         ["digest:ask_doc:d_" + "1" * 24, "digest:shared_updates:s_1"])
        with self.store.engine.tx() as tx:
            tx.x("UPDATE made.updates SET data = ? WHERE item_id = 's_1'", (b"\x01yjs",))
        self.store.put_state("d_" + "1" * 24, (state / "ask_docs" / f"d_{'1' * 24}.json"
                                                ).read_bytes())
        # a second run copies nothing again
        code, again = mm.migrate(self.store, state)
        self.assertEqual((code, again["copied"]), (0, {}), again)
        self.assertEqual(again["verify"]["problems"], [])
        # a file it does not know stops the run before anything is written
        (state / "instruct" / "sheet_saves.jsonl").write_text("{}\n")
        code, refused = mm.migrate(self.store, state)
        self.assertEqual(code, 2)
        self.assertIn(str(state / "instruct" / "sheet_saves.jsonl"), refused["unknown"])
        (state / "instruct" / "sheet_saves.jsonl").unlink()
        # undo removes exactly what the run added; the old directories never changed
        code, undone = mm.undo(self.store, out["run_id"])
        self.assertEqual((code, undone["items_deleted"], undone["journal_rows_deleted"]),
                         (0, 7, 4), undone)
        self.assertEqual(desk._rows(), [])
        self.assertIsNone(self.store.get("s_1", deleted=True))
        self.assertEqual(self._tree(state), before)
        self.assertEqual(mm.undo(self.store, "run_nope")[0], 2)


if __name__ == "__main__":
    unittest.main()
