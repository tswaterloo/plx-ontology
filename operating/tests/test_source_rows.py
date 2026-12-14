"""``plx.source`` (``operating.source_rows``): the captured source rows through the person's
door, and the Ask workspace's way to them (``operating.ask_shell`` broker and client).

Fixture stores in the real shapes (the source mirror's ``row_current``/``relation_state``, a
generic capture store's ``versions``), read with the committed schema's real markings
(``ontology.raw_markings``) and the committed classes (``ontology/source_classes.json``).
Evidence: isolated-fixture."""
from __future__ import annotations

import importlib.util
import json
import os
import sqlite3
import tempfile
import unittest
from pathlib import Path

from operating import source_rows as sr

PO = "public.app_purchase_order"          # bound: subtotal purchasing_prices, tax_amount finance
GENPO = "public.generatedpo"              # unbound business: cost purchasing_prices (12-04)
NOTES = "public.app_notification"         # unbound, others' private items: full readers only
RATES = "public.app_rate_settings"        # unbound business, finance on the whole row
LAB = "public.app_bulk_inventory_lab_id"  # unbound business, amt_* given back (not money)
NEW = "public.zz_table_added_later"       # neither bound nor classified
ADJ = "sage.ic_adjd"                      # bound: cost finance
CAPTURED = "2026-12-08T10:00:00Z"


class Policy:
    """A read policy (``ReadPolicy``'s reading surface)."""

    def __init__(self, *, owner=False, full=False, held=("quality_controlled",
                                                          "purchasing_prices"),
                 keys=None, denied=()):
        self.owner, self.unrestricted = owner, full or owner
        self._held, self._keys, self._denied = frozenset(held), keys, set(denied)

    def may_read(self, actor, key):
        if key in self._denied:
            return False
        return self._keys is None or key in self._keys

    def held_markings(self, actor):
        return self._held


def _mirror(path: Path, rows: dict) -> None:
    db = sqlite3.connect(path)
    db.executescript("""
        PRAGMA journal_mode = wal;
        CREATE TABLE mirror_meta (name TEXT PRIMARY KEY, value TEXT NOT NULL);
        CREATE TABLE relation_state (relation TEXT PRIMARY KEY, columns_json TEXT,
          key_columns_json TEXT, row_count INTEGER, absent_count INTEGER,
          last_refresh_at TEXT, last_full_traversal_at TEXT);
        CREATE TABLE row_current (relation TEXT NOT NULL, key_json TEXT NOT NULL,
          run_index INTEGER NOT NULL, row_json TEXT NOT NULL, capture_id INTEGER NOT NULL,
          first_seen_at TEXT, last_seen_at TEXT, absent_since_capture INTEGER,
          missing_from_source_since TEXT, deleted_in_source TEXT, lineage TEXT,
          PRIMARY KEY (relation, key_json, run_index));""")
    db.execute("INSERT INTO mirror_meta VALUES ('generation', 'abcdef0123456789')")
    for relation, items in rows.items():
        cols = sorted({c for r in items for c in r})
        db.execute("INSERT INTO relation_state VALUES (?, ?, ?, ?, 0, ?, ?)",
                   (relation, json.dumps(cols), json.dumps(["id"]), len(items), CAPTURED,
                    CAPTURED))
        for r in items:
            db.execute("INSERT INTO row_current VALUES (?, ?, 0, ?, 7, ?, ?, NULL, NULL, "
                       "NULL, 'fm_bronze')",
                       (relation, json.dumps({"id": r["id"]}), json.dumps(r), CAPTURED,
                        CAPTURED))
    db.commit()
    db.close()


def _versions(path: Path, rows: list) -> None:
    db = sqlite3.connect(path)
    db.executescript("""
        CREATE TABLE unit_acl (kind TEXT, unit TEXT, acl TEXT, recorded_at TEXT);
        CREATE TABLE versions (capture_id INTEGER PRIMARY KEY AUTOINCREMENT, kind TEXT,
          path TEXT, unit TEXT, payload TEXT, recorded_at TEXT, superseded_at TEXT,
          last_seen_at TEXT, missing_from_source_since TEXT, lineage TEXT);""")
    for kind, path_, unit, meta, row in rows:
        db.execute("INSERT INTO versions (kind, path, unit, payload, recorded_at, "
                   "last_seen_at, lineage) VALUES (?, ?, ?, ?, ?, ?, 'live')",
                   (kind, path_, unit, json.dumps({"meta": meta, "row": row}), CAPTURED,
                    CAPTURED))
    db.commit()
    db.close()


def _bc(company: str, n: int, balance: str) -> tuple:
    return ("bc", f"production/{company}/customers/{n}", f"bc:{company}/customers",
            {"entity_set": "customers", "live_citation":
             f"bc://production/{company}/customers/{n}@v1"},
            {"id": str(n), "displayName": f"Customer {n}", "balanceDue": balance,
             "city": "Concord"})


class SourceRowsTest(unittest.TestCase):
    def setUp(self) -> None:
        self.tmp = tempfile.TemporaryDirectory()
        self.state = Path(self.tmp.name)
        (self.state / "case-runtime").mkdir()
        self.mirror = self.state / sr.MIRROR
        _mirror(self.mirror, {
            PO: [{"id": "po1", "po_number": "PO5702", "status": "SENT", "subtotal": "1200.50",
                  "tax_amount": "156.07", "supplier_id": "s1"},
                 {"id": "po2", "po_number": "PO5703", "status": "DRAFT", "subtotal": "88.10",
                  "tax_amount": "11.45", "supplier_id": "s2"}],
            GENPO: [{"id": 1, "name": "PO5702-07", "status": "Sent", "cost": "73.25",
                     "qty": 40}],
            NOTES: [{"id": "n1", "user_id": "u9", "message": "Your review is due"}],
            RATES: [{"id": "r1", "margin_percent": "35.5"}],
            LAB: [{"id": "l1", "amt_on_hand": "120.5", "lot_number": "L-7"}],
            NEW: [{"id": "z1", "anything": "x"}],
            ADJ: [{"id": "a1", "fmtitemno": "FG-1", "qty": "3", "cost": "41.20"}],
        })
        (self.state / "bc-capture").mkdir()
        _versions(self.state / "bc-capture" / "capture.sqlite",
                  [_bc("c1", 1, "5000.25"), _bc("c1", 2, "12.75"), _bc("c2", 3, "1.10")])
        (self.state / "teams-capture").mkdir()
        _versions(self.state / "teams-capture" / "capture.db",
                  [("teams_chat", "chat/1/m1", "teams:chat:1", {},
                    {"body": "a private message"})])
        self.rows = sr.SourceRows(self.state)

    def tearDown(self) -> None:
        self.tmp.cleanup()

    def door(self, policy, excluded=frozenset()):
        def read():
            if isinstance(excluded, Exception):
                raise excluded
            return excluded
        return sr.door_for(policy, None, self.state, excluded=read)

    def read(self, door, **args):
        return sr.call(self.rows, door, args)

    def every(self, door, relation, **args):
        out, after = [], None
        while True:
            got = self.read(door, relation=relation, **args,
                            **({"after": after} if after else {}))
            self.assertNotIn("error", got, got)
            out += got["rows"]
            after = got["next"]
            if not after:
                return out

    # ---- staff --------------------------------------------------------------------------
    def test_staff_reads_business_rows_with_finance_withheld(self) -> None:
        staff = self.door(Policy())
        rows = self.every(staff, PO)
        self.assertEqual([r["po_number"] for r in rows], ["PO5702", "PO5703"])
        self.assertEqual(rows[0]["subtotal"], "1200.50")           # purchasing_prices held
        self.assertNotIn("tax_amount", rows[0])                     # finance not held
        self.assertIn("tax_amount", rows[0]["@withheld"])
        self.assertEqual(rows[0]["@last_captured"], CAPTURED)
        genpo = self.every(staff, GENPO)[0]
        self.assertEqual((genpo["name"], genpo["qty"]), ("PO5702-07", 40))
        # a FileMaker PO's cost is a supply cost every staff reader holds (owner 12-04), on
        # the table no type binds too; a reader without purchasing_prices still lacks it
        self.assertEqual(genpo["cost"], "73.25")
        lacking = self.every(self.door(Policy(held=("quality_controlled",))), GENPO)[0]
        self.assertNotIn("cost", lacking)
        self.assertIn("cost", lacking["@withheld"])
        lab = self.every(staff, LAB)[0]
        self.assertEqual(lab["amt_on_hand"], "120.5")               # classified not money

    def test_a_filter_on_a_withheld_column_matches_nothing(self) -> None:
        staff = self.door(Policy())
        got = self.read(staff, relation=PO, where=[["tax_amount", "eq", "156.07"]])
        self.assertEqual(got["rows"], [])
        owner = self.door(Policy(owner=True))
        self.assertEqual(len(self.read(owner, relation=PO,
                                       where=[["tax_amount", "eq", "156.07"]])["rows"]), 1)

    def test_staff_never_reads_private_unclassified_finance_rows_or_files(self) -> None:
        staff = self.door(Policy())
        for relation in (NOTES, NEW, RATES, "teams-capture/teams_chat",
                         "file:bc-capture/versions"):
            got = self.read(staff, relation=relation)
            self.assertEqual(got.get("error", {}).get("code"), "refused", relation)
        listed = {r["relation"]: r for r in self.rows.catalog(staff)["relations"]}
        for relation in (NOTES, NEW, RATES, "teams-capture/teams_chat",
                         "file:bc-capture/versions"):
            self.assertEqual(listed[relation]["access"], sr.REFUSED, relation)
        self.assertIn("not classified", listed[NEW]["why"])
        self.assertEqual(listed[PO]["access"], sr.PARTIAL)

    def test_bc_rows_by_unit_grant_and_entity_set_markings(self) -> None:
        staff = self.door(Policy(denied={"bc:c2/customers"}))
        rows = self.every(staff, "bc-capture/bc")
        self.assertEqual([r["displayName"] for r in rows], ["Customer 1", "Customer 2"])
        self.assertTrue(all("balanceDue" not in r for r in rows))
        got = self.read(staff, relation="bc-capture/bc")
        self.assertEqual(got["rows_withheld"], 1)                    # c2's unit not granted
        self.assertIn("balanceDue", got["columns_withheld"])
        full = self.door(Policy(full=True))
        self.assertEqual(self.every(full, "bc-capture/bc")[2]["balanceDue"], "1.10")

    def test_unbound_business_needs_the_portal_family_whole(self) -> None:
        narrow = self.door(Policy(keys={f"api:{PO}"}))
        self.assertFalse(narrow.portal_whole)
        self.assertEqual(self.read(narrow, relation=GENPO)["error"]["code"], "refused")
        self.assertEqual(len(self.every(narrow, PO)), 2)
        other = self.door(Policy(denied={f"api:{PO}"}))
        self.assertEqual(self.read(other, relation=PO)["error"]["code"], "refused")

    # ---- full readers and the people rule --------------------------------------------------
    def test_full_reader_reads_private_and_unclassified_never_the_owners_or_partners(self
                                                                                     ) -> None:
        from integrations.source_mirror import make_citation
        partner = make_citation(PO, {"id": "po2"}, 7, "abcdef0123456789").split("@")[0]
        vince = self.door(Policy(full=True), excluded=frozenset({partner}))
        self.assertEqual(self.every(vince, NOTES)[0]["message"], "Your review is due")
        self.assertEqual(self.every(vince, NEW)[0]["anything"], "x")
        self.assertEqual(self.every(vince, PO)[0]["tax_amount"], "156.07")
        self.assertEqual([r["po_number"] for r in self.every(vince, PO)], ["PO5702"])
        for relation in ("teams-capture/teams_chat", "file:teams-capture/versions"):
            self.assertEqual(self.read(vince, relation=relation)["error"]["code"], "refused")
        owner = self.door(Policy(owner=True), excluded=frozenset({partner}))
        self.assertEqual(len(self.every(owner, PO)), 2)
        self.assertEqual(self.every(owner, "teams-capture/teams_chat")[0]["body"],
                         "a private message")
        self.assertEqual(len(self.every(owner, "file:bc-capture/versions")), 3)

    def test_people_rule_unread_refuses_everyone_but_the_owner(self) -> None:
        broken = self.door(Policy(full=True), excluded=OSError("standby down"))
        got = self.read(broken, relation=PO)
        self.assertEqual(got["error"]["code"], "refused")
        self.assertIn("people rule", got["error"]["message"])
        self.assertIn("unread", self.rows.catalog(broken)["people_rule"])
        owner = self.door(Policy(owner=True), excluded=OSError("standby down"))
        self.assertEqual(len(self.every(owner, PO)), 2)

    # ---- input, paging and load -----------------------------------------------------------
    def test_unknown_input_fails_closed_by_name(self) -> None:
        staff = self.door(Policy())
        for args, code in (({"relation": PO, "limit": 5}, "invalid_request"),
                           ({"relation": PO, "where": [["status", "like", "S%"]]},
                            "invalid_where"),
                           ({"relation": PO, "after": "not-a-cursor"}, "invalid_after"),
                           ({"relation": "public.nope"}, "refused"),
                           ({"list": True, "relation": PO}, "invalid_request")):
            self.assertEqual(sr.call(self.rows, staff, args)["error"]["code"], code, args)

    def test_every_row_once_across_pages_and_chunks(self) -> None:
        for n in (1, 10, 60):
            with self.subTest(rows=n):
                _mirror_rows = [{"id": f"k{i:03d}", "name": f"PO{i}", "qty": i}
                                for i in range(n)]
                db = sqlite3.connect(self.mirror)
                db.execute("DELETE FROM row_current WHERE relation = ?", (GENPO,))
                for r in _mirror_rows:
                    db.execute("INSERT INTO row_current VALUES (?, ?, 0, ?, 7, ?, ?, NULL, "
                               "NULL, NULL, NULL)", (GENPO, json.dumps({"id": r["id"]}),
                                                     json.dumps(r), CAPTURED, CAPTURED))
                db.commit()
                db.close()
                self.rows = sr.SourceRows(self.state, chunk=5, page=7)
                got = self.every(self.door(Policy()), GENPO)
                self.assertEqual([r["id"] for r in got], [r["id"] for r in _mirror_rows])
                odd = self.every(self.door(Policy()), GENPO, where=[["qty", "gte", 1]])
                self.assertEqual(len(odd), max(0, n - 1))

    def test_no_read_transaction_spans_two_chunks(self) -> None:
        """A writer checkpoints the WAL to empty between two chunks of one read."""
        self.rows = sr.SourceRows(self.state, chunk=1, page=100)
        staff = self.door(Policy())
        writer = sqlite3.connect(self.mirror, isolation_level=None)
        seen = []
        original = staff.row

        def checkpointing(source, relation, handle, row):
            writer.execute("UPDATE mirror_meta SET value = value WHERE name = 'generation'")
            seen.append(writer.execute("PRAGMA wal_checkpoint(TRUNCATE)").fetchone()[0])
            return original(source, relation, handle, row)
        staff.row = checkpointing
        self.assertEqual(len(self.every(staff, PO)), 2)
        self.assertEqual(seen, [0, 0])                               # 0: not busy
        self.assertEqual(os.path.getsize(str(self.mirror) + "-wal"), 0)
        writer.close()

    # ---- classification -------------------------------------------------------------------
    def test_every_unbound_relation_or_kind_has_a_class_or_is_named(self) -> None:
        self.assertEqual(sr.unclassified(self.state), [NEW])
        with self.assertRaises(ValueError):
            bad = Path(self.tmp.name) / "bad.json"
            bad.write_text(json.dumps({"format": "plx-source-classes/v1",
                                       "relations": {GENPO: {"class": "open"}}}))
            sr.load_classes(bad)
        from operating import ops_alarms_source_classes as alarm
        check = alarm.classes_check(self.state)
        self.assertEqual((check["state"], check["value"]), ("breach", 1))
        self.assertIn(NEW, check["detail"])


class _Portal:
    """The Portal reporting API's client as ``source_live`` reads it (injected: no network)."""

    def __init__(self, rows):
        self.rows, self.pages = rows, []

    def entry(self, relation):
        if relation not in self.rows:
            raise sr.Refused("unknown_relation", relation)
        return {"key": ["id"], "columns": sorted({c for r in self.rows[relation] for c in r})}

    @property
    def client(self):
        return self

    def read_page(self, relation, entry, *, columns, cursor=None, page_size=1000):
        self.pages.append((relation, cursor))
        rows = self.rows[relation]
        start = int(cursor or 0)
        return {"rows": rows[start:start + 1], "next_cursor":
                str(start + 1) if start + 1 < len(rows) else None}


class LiveReadsTest(unittest.TestCase):
    """``plx.live`` (``operating.source_live``): a source read now goes through the same door
    as its captured copy; what this host cannot read is refused by name, never empty."""

    setUp, tearDown, door = SourceRowsTest.setUp, SourceRowsTest.tearDown, SourceRowsTest.door

    def live(self, door, environ=None, **args):
        from operating import source_live
        portal = _Portal({PO: [{"id": "po1", "subtotal": "1200.50", "tax_amount": "156.07"},
                               {"id": "po9", "subtotal": "9.00", "tax_amount": "1.17"}],
                          NOTES: [{"id": "n1", "message": "x"}]})
        self._portal = portal
        orig = source_live._portal
        source_live._portal = lambda env: portal
        try:
            return source_live.call(None, lambda: door, None, args,
                                    environ=environ if environ is not None else {})
        finally:
            source_live._portal = orig

    def test_portal_rows_now_through_the_captured_copys_door(self) -> None:
        from integrations.source_mirror import make_citation
        gone = make_citation(PO, {"id": "po9"}, 0).split("@")[0]
        staff = self.door(Policy(), excluded=frozenset({gone}))
        first = self.live(staff, source="portal", relation=PO)
        self.assertEqual(first["rows"][0]["subtotal"], "1200.50")
        self.assertNotIn("tax_amount", first["rows"][0])            # finance, not held
        second = self.live(staff, source="portal", relation=PO, after=first["next"])
        self.assertEqual((second["rows"], second["rows_withheld"], second["next"]),
                         ([], 1, None))                                # the people rule
        owner = self.live(self.door(Policy(owner=True)), source="portal", relation=PO,
                          after="1")
        self.assertEqual(owner["rows"][0]["tax_amount"], "1.17")
        self.assertEqual(self.live(staff, source="portal", relation=NOTES)["error"]["code"],
                         "refused")

    def test_what_cannot_be_read_now_is_refused_by_name(self) -> None:
        from operating import source_live
        staff = self.door(Policy())
        for args, code in (({"source": "mc"}, "no_live_client"),
                           ({"source": "ftp"}, "invalid_request"),
                           ({"source": "portal", "relation": PO, "limit": 5},
                            "invalid_request"),
                           ({"read": "x", "source": "bc"}, "invalid_request"),
                           ({"source": "bc", "drive_id": "d"}, "invalid_request")):
            self.assertEqual(self.live(staff, **args)["error"]["code"], code, args)
        got = source_live.call(None, lambda: staff, None,
                               {"source": "portal", "relation": PO}, environ={})
        self.assertEqual(got["error"]["code"], "source_not_configured")


class WorkspaceSourceTest(unittest.TestCase):
    """The workspace's client reads every page of a relation through the broker, and a
    refusal reaches the command as an error, never as rows."""

    def test_client_pages_through_the_broker(self) -> None:
        from operating import ask_shell
        lib = Path(ask_shell.CLIENT_DIR) / "lib" / "plx.py"
        spec = importlib.util.spec_from_file_location("plx_client_under_test", lib)
        client = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(client)
        pages = {None: {"rows": [{"id": 1, "@withheld": []}], "rows_withheld": 2,
                        "columns_withheld": ["cost"], "next": "p2"},
                 "p2": {"rows": [{"id": 2, "@withheld": ["cost"]}], "rows_withheld": 0,
                        "columns_withheld": ["cost"], "next": None}}
        calls = []

        def dispatch(name, args):
            calls.append((name, dict(args)))
            if args.get("relation") == "public.app_notification":
                return {"error": {"code": "refused", "message": "full readers only"}}
            return pages[args.get("after")]
        with tempfile.TemporaryDirectory() as d:
            broker = ask_shell.Broker(Path(d) / "b.sock", dispatch)
            os.environ["PLX_BROKER"] = str(Path(d) / "b.sock")
            try:
                got = client.source("public.generatedpo")
                with self.assertRaises(client.BrokerError):
                    client.source("public.app_notification")
                db = Path(d) / "src.db"
                self.assertEqual(client.load_source(str(db), "public.generatedpo"),
                                 {"public.generatedpo": 2})
                self.assertEqual(sqlite3.connect(db).execute(
                    'SELECT count(*) FROM "public.generatedpo"').fetchone()[0], 2)
            finally:
                os.environ.pop("PLX_BROKER", None)
                broker.close()
        ids = list(got["id"]) if hasattr(got, "iloc") else [r["id"] for r in got]
        self.assertEqual(ids, [1, 2])
        self.assertEqual(got.attrs["rows_withheld"], 2)
        self.assertEqual(got.attrs["columns_withheld"], ["cost"])
        self.assertTrue(all(name == "plx.source" for name, _ in calls))

    def test_the_notebook_call_carries_the_workspaces_own_reads_never_the_sandboxs(self):
        from operating import ask_shell
        lib = Path(ask_shell.CLIENT_DIR) / "lib" / "plx.py"
        spec = importlib.util.spec_from_file_location("plx_client_notes", lib)
        client = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(client)
        calls = []
        rid = "a" * 20

        def dispatch(name, args):
            calls.append((name, dict(args)))
            if name == "plx.sql":
                return {"result": f"sql://{rid}", "columns": ["n"], "views": ["stock"]}
            if args.get("action") == "add" and not args.get("evidence"):
                return {"ok": False, "error": "refused", "message": "evidence is needed"}
            return {"ok": True, "note": {"id": "nb-1"}}
        with tempfile.TemporaryDirectory() as d:
            broker = ask_shell.Broker(Path(d) / "b.sock", dispatch,
                                      results=lambda r: {"rows": [[3]], "columns": ["n"]})
            os.environ["PLX_BROKER"] = str(Path(d) / "b.sock")
            try:
                client.sql("SELECT count(*) AS n FROM stock")
                client.notes("add", text="stock holds 3", evidence=[f"sql://{rid}"],
                             **{"@reads": [{"name": "plx.sql", "result": {"result": "x"}}]})
                with self.assertRaises(client.BrokerError):
                    client.notes("add", text="no evidence")
            finally:
                os.environ.pop("PLX_BROKER", None)
                broker.close()
        noted = [a for n, a in calls if n == "plx.notes"][0]
        self.assertEqual([r["result"]["result"] for r in noted[ask_shell.READS_KEY]],
                         [f"sql://{rid}"])
        self.assertEqual(noted[ask_shell.READS_KEY][0]["arguments"],
                         {"sql": "SELECT count(*) AS n FROM stock"})


if __name__ == "__main__":
    unittest.main()
