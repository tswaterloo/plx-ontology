"""Sealed values in the app's own tables (``operating.crypto.app_seal``): off changes nothing
(same objects, the same SQL text, no key); on seals the ready columns at the writer under the
library's standard binding (table, column, row key, scope) and every reader opens them in its
own statement (``plx_aead``) or, for the state files, in Python after its door, so the outputs
are those of plaintext rows; a value moved to another row, column or table does not open;
pending columns are written plain; anything that does not open fails closed with a typed
error; the census names every module that reads a sealed relation.
Evidence label: isolated-fixture (LocalDevProvider keys, scratch Postgres; the in-database
classes build plx_aead and run where the server headers are: the Sparks)."""
from __future__ import annotations

import base64
import datetime as dt
import json
import os
from pathlib import Path
import re
import shutil
import tempfile
import unittest
from unittest import mock

from operating.crypto import app_seal, coverage
from operating.crypto.classes import DataClass
from operating.crypto.keys import DekCache, KeyRing
from operating.crypto.local import LOCAL_DEV_FLAG, LocalDevProvider

ROOT = Path(__file__).resolve().parents[2]
UTC = dt.timezone.utc
NOV, DEC = dt.datetime(2026, 11, 20, 9, tzinfo=UTC), dt.datetime(2026, 12, 1, 9, tzinfo=UTC)
READY_READING = ("quote", "promise", "topic", "waiting_on", "summary", "act")
MATTER_SEALED = ("title", "detail", "verify_note", "plan", "sources")
ON = {app_seal.SWITCH: "on", "PLX_COMMS_CRYPTO": "read", LOCAL_DEV_FLAG: "1",
      "PLX_COMMS_KEYS": "writer"}   # these tests' sessions are a writer's (the database-open key)


def install_keys(dsn: str, work: Path):
    """Comms keys over ``crypto.data_keys`` of ``dsn`` (the comms setup's tables), dev KEK."""
    import psycopg
    from operating.crypto import comms_keys, comms_setup
    with psycopg.connect(dsn, autocommit=True) as c:
        if c.execute("SELECT to_regclass('crypto.comms_scopes')").fetchone()[0] is None:
            c.execute(comms_setup.DDL)
    keyfile = work / "dev.json"     # one dev KEK per work folder: the database keeps its keys
    with mock.patch.dict(os.environ, {LOCAL_DEV_FLAG: "1"}):
        if not keyfile.exists():
            LocalDevProvider.create_key_file(keyfile, ["comms-kek"])
        provider = LocalDevProvider(keyfile)
    store = comms_keys.PgCommsKeyStore(lambda: psycopg.connect(dsn))
    keys = comms_keys.CommsKeys(KeyRing(store, provider, {DataClass.COMMS: "comms-kek"},
                                        DekCache()), store, refresh=0)
    comms_keys.set_runtime(keys)
    return keys


class Keyed:
    """Mixin: a scratch database with the comms key tables, dev keys, the switches on."""

    @classmethod
    def setUpClass(cls):
        super().setUpClass()
        from operating.tests import pg_testdb
        if not getattr(cls, "dsn", None):
            cls.keys_db, cls.dsn = pg_testdb.create_db()
            cls.addClassCleanup(pg_testdb.drop_db, cls.keys_db)
        cls.work = Path(tempfile.mkdtemp(prefix="app-seal-"))
        cls.addClassCleanup(shutil.rmtree, cls.work, True)

    def setUp(self):
        super().setUp()
        from operating.crypto import comms_keys
        patch = mock.patch.dict(os.environ, ON)
        patch.start()
        self.addCleanup(patch.stop)
        self.keys = install_keys(self.dsn, self.work)
        self.addCleanup(comms_keys.set_runtime, None)


class Off(unittest.TestCase):
    def setUp(self):
        patch = mock.patch.dict(os.environ, {app_seal.SWITCH: "", "PLX_COMMS_CRYPTO": ""})
        patch.start()
        self.addCleanup(patch.stop)

    def test_off_returns_the_same_objects_and_sql_and_needs_no_key(self):
        rows = [{"source": "emails", "message_key": "m", "quote": "when?", "said_at": NOV}]
        self.assertIs(app_seal.seal_rows("assist.readings", rows), rows)
        self.assertIs(app_seal.seal_row("assist.readings", rows[0]), rows[0])
        self.assertEqual(app_seal.opened_sql("r.quote", "assist.readings", "quote", "r", alias="quote"),
                         "r.quote")
        self.assertEqual(app_seal.open_values("assist.po_closures", "reason",
                                              [("k", app_seal.TEXT_MARK + "AAAA")]),
                         [app_seal.TEXT_MARK + "AAAA"])        # not looked at when off
        from operating import assist_waits, assist_precedents
        self.assertNotIn("plx_open_text", assist_waits._candidates_sql())
        self.assertIn("r.summary AS r_summary, r.act AS r_act,", assist_precedents._sends_sql())

    def test_an_unknown_switch_or_column_or_comms_off_fails_closed(self):
        for env in ({app_seal.SWITCH: "yes"}, {app_seal.SWITCH: "on", "PLX_COMMS_CRYPTO": "off"},
                    {app_seal.SWITCH: "read", "PLX_COMMS_CRYPTO": ""}):
            with mock.patch.dict(os.environ, env):
                for call in (app_seal.mode,
                             lambda: app_seal.seal_row("assist.readings", {"quote": "x"}),
                             lambda: app_seal.opened_sql("r.quote", "assist.readings", "quote", "r")):
                    with self.assertRaises(app_seal.AppCryptoConfigError, msg=str(env)):
                        call()
        with self.assertRaises(app_seal.AppCryptoConfigError):
            app_seal.opened_sql("r.status", "assist.readings", "status", "r")

    def test_on_and_read_make_the_reader_sql_open_with_the_row_key(self):
        self.assertEqual(app_seal.relation("assist.matters"), "assist.matters")   # off: the table
        self.assertEqual(app_seal.sealed_sql("x.t", "assist.matters", "title", "m"), "x.t")
        with mock.patch.dict(os.environ, {app_seal.SWITCH: "read", "PLX_COMMS_CRYPTO": "read"}):
            self.assertEqual(app_seal.opened_sql("r.quote", "assist.readings", "quote", "r"),
                             "plx_open_text(r.quote, 'assist.readings', 'quote', "
                             "r.source || '|' || r.message_key)")
            self.assertIn("::jsonb", app_seal.opened_sql("j.target", "assist.write_journal",
                                                         "target", "j"))
            rel = app_seal.relation("assist.matters")
            self.assertIn("plx_open_text(o.title, 'assist.matters', 'title', o.matter_id) AS title", rel)
            self.assertIn("'sources.promise'", rel)       # the commitment's words, not the keys
            self.assertIn(" o.subject_key,", rel)          # a key column read as stored
            # read: writers write plain
            self.assertEqual(app_seal.sealed_sql("x.t", "assist.matters", "title", "m"), "x.t")
        self.assertEqual(app_seal.PENDING, {})         # every reader of every column opens


class OnPython(Keyed, unittest.TestCase):
    """Sealing and opening in Python (writers, the state files) under the standard binding."""

    def test_round_trip_binding_and_pending(self):
        row = {"source": "emails", "message_key": "m1", "said_at": NOV, "quote": "Send the COA ✓",
               "summary": "s", "topic": "", "findings": [{"kind": "request"}], "records": []}
        [out] = app_seal.seal_rows("assist.readings", [row], ["mail:box-a"])
        self.assertTrue(out["quote"].startswith(app_seal.TEXT_MARK))
        blob = base64.b64decode(out["quote"][1:], validate=True)
        self.assertEqual((blob[0], blob[1]), (1, DataClass.COMMS.code))
        self.assertNotIn("COA", out["quote"])
        self.assertEqual((out["topic"], out["records"]), ("", []))       # empty stays as it is
        self.assertEqual(app_seal.open_one("assist.readings", "findings", "emails|m1",
                                           out["findings"]), row["findings"])   # no text: as is
        self.assertEqual(row["quote"], "Send the COA ✓")                # the caller's row unchanged
        self.assertEqual(app_seal.open_one("assist.readings", "quote", "emails|m1", out["quote"]),
                         "Send the COA ✓")
        for moved in (("assist.readings", "quote", "emails|m2"),       # another row
                      ("assist.readings", "promise", "emails|m1"),     # another column
                      ("assist.po_closures", "reason", "emails|m1")):  # another table
            with self.assertRaises(app_seal.SealedUnreadable, msg=str(moved)):
                app_seal.open_one(*moved, out["quote"])
        with self.assertRaises(app_seal.AppCryptoConfigError):   # a sealed copy is not re-bound
            app_seal.seal_rows("assist.readings", [out], ["mail:box-a"])

    def test_scope_is_the_messages_audience_and_a_missing_message_is_said(self):
        from operating.crypto import comms_keys
        rows = [{"source": "emails", "message_key": f"m{i}", "said_at": NOV, "quote": f"q{i}"}
                for i in range(3)]
        with self.assertLogs("operating.crypto.app_seal", "WARNING") as logs:
            out = app_seal.seal_rows("assist.readings", rows, ["mail:a", "mail:b", None])
        self.assertIn("1 assist.readings row(s) without their message", logs.output[0])
        scopes = self.keys.store.scopes(["mail:a", "mail:b", app_seal.UNSCOPED])
        got = [self.keys.read_key(comms_keys.parse_header(base64.b64decode(r["quote"][1:])).dek_id)
               for r in out]
        self.assertEqual([(k.scope, k.period) for k in got],
                         [(scopes["mail:a"], "2026-11"), (scopes["mail:b"], "2026-11"),
                          (scopes[app_seal.UNSCOPED], "2026-11")])

    def test_finding_words_are_sealed_per_item_and_codes_stay(self):
        found = [{"kind": "complaint", "topic": "quality", "summary": "Lot 7 smelled off", "who": "Sam"},
                 {"kind": "praise", "topic": "service", "summary": "Thanks for the rush", "who": ""}]
        [out] = app_seal.seal_rows("assist.readings", [{"source": "emails", "message_key": "m1",
                                                       "said_at": NOV, "findings": found}], ["mail:a"])
        got = out["findings"]
        self.assertEqual([(i["kind"], i["topic"], i["who"][:0]) for i in got],
                         [("complaint", "quality", ""), ("praise", "service", "")])
        self.assertNotIn("smelled", json.dumps(got))
        self.assertEqual(got[1]["who"], "")
        self.assertEqual(app_seal.open_one("assist.readings", "findings", "emails|m1", got), found)
        swapped = [dict(got[0], summary=got[1]["summary"]), dict(got[1], summary=got[0]["summary"])]
        with self.assertRaises(app_seal.SealedUnreadable):       # moved to another item
            app_seal.open_one("assist.readings", "findings", "emails|m1", swapped)

    def test_json_columns_open_to_the_jsonb_object(self):
        target = {"record": "S1", "a": [1, {"zz": 2, "b": None}]}
        [out] = app_seal.seal_rows("assist.write_journal",
                                   [{"prepared_id": "p", "event": "prepared", "target": target}])
        got = app_seal.open_one("assist.write_journal", "target", "p|prepared", out["target"])
        self.assertEqual(got, target)
        self.assertEqual(list(got), ["a", "record"])                  # jsonb's own key order

    def test_anything_that_does_not_open_raises_a_typed_error(self):
        [out] = app_seal.seal_rows("assist.po_closures", [{"handle": "h", "action": "closed",
                                                          "by_person": "Sam", "reason": "got it"}])
        v = out["reason"]
        raw = bytearray(base64.b64decode(v[1:]))
        raw[-1] ^= 1
        for bad in (app_seal.TEXT_MARK + base64.b64encode(bytes(raw)).decode(),
                    app_seal.TEXT_MARK + "not base64!", app_seal.TEXT_MARK + "AAAA"):
            with self.assertRaises(app_seal.SealedUnreadable):
                app_seal.open_one("assist.po_closures", "reason", "h|closed|Sam", bad)

    def test_1_10_60_rows_lose_nothing(self):
        for n in (1, 10, 60):
            rows = [{"handle": f"h{i}", "action": "closed", "by_person": "Sam", "reason": f"r{i}"}
                    for i in range(n)]
            out = app_seal.seal_rows("assist.po_closures", rows)
            got = app_seal.open_values("assist.po_closures", "reason",
                                       [(f"h{i}|closed|Sam", r["reason"]) for i, r in enumerate(out)])
            self.assertEqual(got, [f"r{i}" for i in range(n)])

    def test_read_opens_but_writes_plain(self):
        [out] = app_seal.seal_rows("assist.po_closures", [{"handle": "h", "action": "closed",
                                                          "by_person": "Sam", "reason": "x"}])
        with mock.patch.dict(os.environ, {app_seal.SWITCH: "read"}):
            row = {"handle": "h", "action": "closed", "by_person": "Sam", "reason": "y"}
            self.assertIs(app_seal.seal_row("assist.po_closures", row), row)
            self.assertEqual(app_seal.open_one("assist.po_closures", "reason", "h|closed|Sam",
                                               out["reason"]), "x")


class StateStores(Keyed, unittest.TestCase):
    """The reply and email draft stores: on, nothing of a draft's text is in the file, and each
    reader gets back exactly what it gets from a store written with the switch off."""

    def kept(self, switch):
        from operating import reply_drafts as rd
        with mock.patch.dict(os.environ, {app_seal.SWITCH: switch}):
            store = rd.Kept(Path(tempfile.mkdtemp()) / rd.DIR / rd.FILE)
            for i in range(3):
                store.mark(f"p-ann{'' if i < 2 else 'x'}", f"o{i}", "ready", kind="reply",
                           body=f"Hi — the COA for lot {i} is attached ✓", ask="" if i else "Which lot?",
                           options=["send", f"wait {i}"], why="they asked", seconds=1.5)
            return store

    def test_reply_drafts_sealed_in_the_file_and_read_back_the_same(self):
        import sqlite3
        plain, sealed = self.kept(""), self.kept("on")
        raw = sqlite3.connect(sealed.path).execute("SELECT body, ask, options, why FROM drafts").fetchall()
        flat = " ".join(str(v) for r in raw for v in r)
        self.assertNotIn("COA for lot", flat)   # not "COA": 3 letters turn up by chance in base64
        self.assertNotIn("they asked", flat)
        self.assertTrue(all(v == "" or v.startswith(app_seal.TEXT_MARK) for r in raw for v in r))
        drop_at = lambda rows: {k: {f: v for f, v in r.items() if f != "at"} for k, r in rows.items()}
        for owners in (["p-ann"], ["p-annx"], ["p-ann", "p-annx"], ["nobody"]):
            self.assertEqual(drop_at(sealed.rows(owners)), drop_at(plain.rows(owners)), owners)
        # a draft moved to another person's row does not open there
        db = sqlite3.connect(sealed.path)
        db.execute("UPDATE drafts SET body = (SELECT body FROM drafts WHERE object_id = 'o0') "
                   "WHERE object_id = 'o1'")
        db.commit()
        with self.assertRaises(app_seal.SealedUnreadable):
            sealed.rows(["p-ann"])

    def test_email_drafts_keep_the_reader_plain_and_the_card_sealed(self):
        from operator_api.brief_email import _DraftStore
        card = {"subject": "Croda COA", "body": "Dear Sam, the COA ✓", "to": ["a@x.example"],
                "chart": {"type": "bar", "values": [1, 2]}}
        path = Path(tempfile.mkdtemp()) / "email-drafts" / "drafts.json"
        store = _DraftStore(path)
        store.put("reader-a", "c1", card)
        text = path.read_text("utf-8")
        for word in ("Croda", "Dear Sam", "a@x.example"):
            self.assertNotIn(word, text)
        self.assertEqual(json.loads(text)["c1"]["reader"], "reader-a")
        self.assertEqual(store.get("reader-a", "c1"), {**card, "reader": "reader-a"})
        self.assertIsNone(store.get("reader-b", "c1"))           # the door before any opening
        data = json.loads(text)
        data["c2"] = data["c1"]                                   # a card copied to another id
        path.write_text(json.dumps(data), "utf-8")
        with self.assertRaises(app_seal.SealedUnreadable):
            store.get("reader-a", "c2")
        with mock.patch.dict(os.environ, {app_seal.SWITCH: ""}):
            off = _DraftStore(Path(tempfile.mkdtemp()) / "drafts.json")
            off.put("reader-a", "c1", card)
            self.assertEqual(json.loads(off.path.read_text("utf-8"))["c1"], {**card, "reader": "reader-a"})
            got_off = off.get("reader-a", "c1")
            with self.assertRaises(app_seal.SealedUnreadable):   # sealed card, switch off: said
                store.get("reader-a", "c1")
        self.assertEqual(got_off, store.get("reader-a", "c1"))

    def test_each_state_store_is_read_only_by_its_listed_module(self):
        from operating import reply_drafts as rd
        names = {app_seal.STATE_REPLY_DRAFTS: rf"\b{rd.FILE}\b|DIR = \"{rd.DIR}\"|reply_drafts\.Kept\b",
                 app_seal.STATE_EMAIL_DRAFTS: r"\"email-drafts\"|_DraftStore\b"}
        self.assertEqual(set(names), set(app_seal.STATE_READERS))
        for store, pattern in names.items():
            rx = re.compile(pattern)
            found = sorted(".".join(p.relative_to(ROOT).with_suffix("").parts)
                           for p in [*ROOT.glob("operating/**/*.py"), *ROOT.glob("operator_api/**/*.py")]
                           if "tests" not in p.parts and rx.search(p.read_text("utf-8")))
            self.assertEqual(found, sorted(app_seal.STATE_READERS[store]), store)


# what a module calls to open (or, a writer, to seal) the sealed values it touches
OPENS = ("opened_sql", "relation", "sealed_sql", "seal_row", "seal_rows", "items_sql", "item_sql")


class Census(unittest.TestCase):
    # modules whose SQL names a sealed relation but reads none of its sealed columns: why
    NO_TEXT = {
        "operating.assist_readings": "the writer; its reads are keys, statuses and counts",
        "operating.assist_activity": "joins readings by keys and times only",
        "operating.assist_workflows": "teams triggers: handles and times of readings only",
        "operating.assist_plan": "the basis reading's keys and handles only",
        "operating.assist_prepared": "the basis reading's handles only",
        "operating.assist_worker": "the basis reading's handles only",
        "operating.assist_sheets": "the journal's writer; reads matter ids and events only",
        "operating.pg.swap_dependents": "re-creates the items view (DDL)",
        "operator_api.assist_routes": "matter ids, existence and times only",
        "operator_api.ask_answer_cache": "max(read_at) and counts only",
        "operator_api.team_view": "counts only",
        "operating.people_evidence": "counts of readings per person (asked_of, asking) only (8c831c5846)",
        "operator_api.open_work_tool": "reads matters through assist_matters.as_items (opens)",
        "operating.page_reads": "closed handles arrive as a parameter (po_closing reads them)",
        "operating.purchasing_events": "reads readings' message keys, record numbers and times only",
        "operator_api.schedule_routes": "names assist.matters in prose; reads matters through assist_matters (opens)",
        "operating.assist_routines": "a routine's matter ids and kinds only",
        "operating.pg.comms_indexes": "index definitions only (mentions assist.readings in a comment)",
    }

    def test_every_reader_of_a_sealed_relation_opens_or_is_listed(self):
        names = sorted({r for rels in app_seal.READ_THROUGH.values() for r in rels})
        rels = "|".join(re.escape(r.split(".")[1]) for r in names)
        rx = re.compile(rf"(?:assist|\{{SCHEMA\}}|\{{S\}}|\{{s\}})\.(?:{rels})\b|\bITEMS_VIEW\b|"
                        r"\bCARD_READINGS_(?:VIEW|TABLE)\b")
        pending = {m for mods in app_seal.PENDING.values() for m in mods}
        unlisted = []
        for path in sorted([*ROOT.glob("operating/**/*.py"), *ROOT.glob("operator_api/**/*.py")]):
            rel = path.relative_to(ROOT)
            name = ".".join(rel.with_suffix("").parts)
            if "tests" in rel.parts or rel.parts[:2] == ("operating", "crypto"):
                continue
            text = path.read_text("utf-8")
            if not rx.search(text) or any(f".{f}(" in text for f in OPENS):
                continue
            if name not in self.NO_TEXT and name not in pending:
                unlisted.append(name)
        self.assertEqual(unlisted, [], "readers of sealed relations that neither open "
                         "(app_seal.opened_sql) nor are listed in app_seal.PENDING / NO_TEXT")
        for name in [*self.NO_TEXT, *pending]:
            self.assertTrue((ROOT / (name.replace(".", "/") + ".py")).exists(), name)

    def test_the_sealed_columns_are_the_manifests_built_seal_entries(self):
        m = coverage.load()
        files = {f["path"].rsplit("/", 1)[-1]: f for f in m.raw["files"] if f["host"] == "box"}
        for col in app_seal.COLUMNS:
            if col.table.startswith("state:"):    # a state store: its file entry, sealed per row
                f = files[col.table.split(":", 1)[1]]
                self.assertEqual((f["treatment"], f.get("form"), f["built"]), ("seal", "rows", True))
                self.assertIn("app_seal", f["by"])
                continue
            e = m.decision(col.table, col.column)
            self.assertIsNotNone(e, col.name)
            self.assertEqual(e.treatment, "seal", col.name)
            self.assertEqual(e.built, app_seal.ready(col), col.name)
        for f in files.values():
            if "app_seal" in f.get("by", ""):
                self.assertIn("state:" + f["path"].rsplit("/", 1)[-1], app_seal.STATE_READERS)
        for table in app_seal.READ_THROUGH:
            built = [e.column for e in m.entries_of(table) if e.treatment == "seal" and e.built]
            self.assertEqual(sorted(built), sorted(c.column for c in app_seal.COLUMNS
                                                   if c.table == table and app_seal.ready(c)))

    def test_each_columns_sql_row_key_is_its_writers(self):
        for col in app_seal.COLUMNS:
            fields = re.findall(r"\{t\}\.([a-z_]+)", col.row_key_sql)
            row = {f: f"v-{f}" for f in fields}
            self.assertEqual(col.row_key(row), "|".join(row[f] for f in fields), col.name)


# ------------------------------------------------------------------------------ in Postgres

try:
    from operating.tests import test_assist_matters as base
    from operating.tests import test_assist_waits as tw
    from operating.tests.test_comms_crypto import _pg_config, build_extension, extension_sql
    from operator_api.tests import test_po_closing as tpc
except Exception as exc:   # pragma: no cover - the scratch-Postgres suites are not importable
    raise unittest.SkipTest(f"assist test bases unavailable: {exc}")


def _untreated(pg, table, columns, where=("true", ())):
    """{column: (filled, untreated)} by the coverage check's own predicate."""
    m = coverage.load()
    out = {}
    for col in columns:
        e = m.decision(table, col)
        typ = pg.execute("SELECT format_type(atttypid, atttypmod) FROM pg_attribute WHERE "
                         "attrelid = %s::regclass AND attname = %s", (table, col)).fetchone()[0]
        pred = coverage.plain_predicate(e, col, typ)
        filled = coverage.filled_sql(f's."{col}"', typ)
        out[col] = pg.execute(f"SELECT count(*) FILTER (WHERE {filled}), count(*) FILTER (WHERE "
                              f"{filled} AND {pred}) FROM {table} s WHERE {where[0]}",
                              where[1]).fetchone()
    return out


def _reseal(pg, key):
    """Write the reading ``key`` again through the real writer (``put_rows``), switch on."""
    from operating import assist_readings as ar
    row = pg.execute("SELECT to_jsonb(r) FROM assist.readings r WHERE message_key = %s",
                     (key,)).fetchone()[0]
    ar.put_rows(pg, [row])


class InDb(Keyed):
    """Mixin: plx_aead built and installed in the class's database; ``attach`` loads the
    session key into a connection (what the pool does for every connection)."""

    @classmethod
    def setUpClass(cls):
        super().setUpClass()
        import psycopg
        cls.so = build_extension(cls.work)
        with psycopg.connect(cls.dsn, autocommit=True) as c:
            c.execute(extension_sql(cls.so))

    def attach(self, conn):
        from operating.crypto import comms
        from operating.tests.test_comms_crypto import key_host
        if not conn.autocommit:
            key_host(conn)
        else:
            conn.execute("SELECT plx_crypto_loaded()")
            conn.execute("SET plx_aead.key_host = on; SET log_parameter_max_length = 0; "
                         "SET log_parameter_max_length_on_error = 0")
        self.assertTrue(comms.attach(conn))
        return conn


@unittest.skipUnless(_pg_config(), "needs gcc and the Postgres server headers (run on a Spark)")
class SealedWaits(InDb, tw.Waits):
    """Every promise/wait test again with the readings written sealed: the same titles, states,
    due times and listed items, opened in the statements that read them."""

    def setUp(self):
        super().setUp()
        self.attach(self.pg)
        self.sealed_keys = []
        self.addCleanup(self.all_sealed)

    def sent(self, *a, **kw):
        h = super().sent(*a, **kw)
        _reseal(self.pg, h)
        self.sealed_keys.append(h)
        return h

    def all_sealed(self):
        got = _untreated(self.pg, "assist.readings", READY_READING,
                         where=("message_key = ANY(%s)", (self.sealed_keys,)))
        self.assertEqual({c: u for c, (_f, u) in got.items() if u}, {})
        if self.sealed_keys:
            self.assertGreater(sum(f for f, _u in got.values()), 0)
        # every matter the cycle wrote with the switch on: its texts sealed at rest
        mat = _untreated(self.pg, "assist.matters", MATTER_SEALED)
        self.assertEqual({c: u for c, (_f, u) in mat.items() if u}, {})

    def test_the_relation_names_every_column_of_the_migrated_tables(self):
        for table, cols in app_seal.RELATION_COLUMNS.items():
            got = tuple(r[0] for r in self.pg.execute(
                "SELECT attname FROM pg_attribute WHERE attrelid = %s::regclass AND attnum > 0 "
                "AND NOT attisdropped ORDER BY attnum", (table,)).fetchall())
            self.assertEqual(got, cols, table)

    def test_matters_are_sealed_at_rest_and_listed_the_same(self):
        h = self.mail("s1", "out@them.example", ["ann@ours.example"], at=tw.REAL - dt.timedelta(hours=3))
        self.read(h, thread="s1", actor=base.ANN, at=tw.REAL - dt.timedelta(hours=3))
        _reseal(self.pg, h)
        self.cycle()
        row = self.pg.execute("SELECT title, detail, matter_id FROM assist.matters WHERE "
                              "subject_key = 's1'").fetchone()
        self.assertTrue(row[0].startswith(app_seal.TEXT_MARK) and row[1].startswith(app_seal.TEXT_MARK))
        stored = self.pg.execute("SELECT summary, act FROM assist.readings WHERE message_key = %s",
                                 (h,)).fetchone()
        self.assertTrue(all(v.startswith(app_seal.TEXT_MARK) for v in stored))   # not pending now
        self.assertNotEqual(row[0], stored[0])     # re-sealed on the copy, never copied as is
        [item] = [i for i in self.listed("conversation") if i["item_id"].endswith(row[2])] or [None]
        self.assertIsNotNone(item)
        self.assertEqual(item["message"], "when?")
        self.assertIn("Asks for the delivery date", json.dumps(item, default=str))   # opened
        self.assertNotIn(app_seal.TEXT_MARK, json.dumps(item, default=str))
        # a second cycle with nothing new rewrites nothing (compared opened, not as ciphertext)
        before = self.pg.execute("SELECT title, detail FROM assist.matters WHERE subject_key = 's1'"
                                 ).fetchone()
        self.cycle()
        self.assertEqual(self.pg.execute("SELECT title, detail FROM assist.matters WHERE "
                                         "subject_key = 's1'").fetchone(), before)
        # a sealed title moved onto another matter does not open there
        import psycopg
        other = self.pg.execute("SELECT matter_id FROM assist.matters WHERE matter_id <> %s "
                                "LIMIT 1", (row[2],)).fetchone()
        if other:
            self.pg.execute("UPDATE assist.matters SET title = %s WHERE matter_id = %s",
                            (row[0], other[0]))
            with self.assertRaises(psycopg.Error):
                self.pg.execute(f"SELECT title FROM {app_seal.relation('assist.matters')} m "
                                "WHERE matter_id = %s", (other[0],)).fetchone()

    read = base.Matters.read

    def row(self, kind):     # the test's own read of a matter: through the opened relation
        return self.pg.execute("SELECT state, done_reason, next_act, due_at, title, detail FROM "
                               f"{app_seal.relation('assist.matters', named=True)} WHERE kind = %s",
                               (kind,)).fetchone()

    def test_a_conversation_item_shows_the_quote_opened_and_a_moved_quote_fails(self):
        from operating import assist_matters as am
        h = self.mail("c1", "out@them.example", ["ann@ours.example"], at=tw.REAL - dt.timedelta(hours=3))
        self.read(h, thread="c1", actor=base.ANN, at=tw.REAL - dt.timedelta(hours=3))
        _reseal(self.pg, h)
        stored = self.pg.execute("SELECT quote, summary FROM assist.readings WHERE message_key = %s",
                                 (h,)).fetchone()
        self.assertTrue(stored[0].startswith(app_seal.TEXT_MARK))      # sealed at rest
        self.assertTrue(stored[1].startswith(app_seal.TEXT_MARK))      # the summary too
        self.cycle()
        [item] = [i for i in self.listed("conversation")]
        self.assertEqual(item["message"], "when?")
        # the same sealed quote moved onto another reading's row does not open there
        h2 = self.mail("c2", "out@them.example", ["ann@ours.example"], at=tw.REAL - dt.timedelta(hours=2))
        self.read(h2, thread="c2", actor=base.ANN, at=tw.REAL - dt.timedelta(hours=2))
        self.pg.execute("UPDATE assist.readings SET quote = %s WHERE message_key = %s", (stored[0], h2))
        import psycopg
        with self.assertRaises(psycopg.Error):
            self.pg.execute(f"SELECT {app_seal.opened_sql('r.quote', 'assist.readings', 'quote', 'r')} "
                            "FROM assist.readings r WHERE message_key = %s", (h2,)).fetchone()

    def test_card_readings_open_in_the_statement(self):
        from operating import ontology_tools_card as card
        h = self.mail("k1", "out@them.example", ["ann@ours.example"], at=tw.REAL - dt.timedelta(hours=3))
        self.pg.execute(
            "INSERT INTO assist.readings (source, message_key, handles, thread_key, said_at, read_ver, "
            "needs_act, act, act_class, summary, quote, status, sender_person, actor_basis, waiting_on, "
            "promise, counterpart) VALUES ('emails', %s, %s, 'k1', %s, 2, true, 'answer', 'reply', 's', "
            "'q', 'ok', %s, '', 'the specs', 'call back Monday', 'Croda')",
            (h, [h], tw.REAL - dt.timedelta(hours=3), base.ANN))
        _reseal(self.pg, h)
        import threading
        import types
        rows, err = card._fetch_readings(types.SimpleNamespace(dsn=None, _lock=threading.Lock(),
                                                               _pg=self.pg), [h])
        self.assertIsNone(err)
        [r] = rows
        self.assertEqual((r["waiting_on"], r["promise"], r["act"], r["summary"]),
                         ("the specs", "call back Monday", "answer", "s"))


@unittest.skipUnless(_pg_config(), "needs gcc and the Postgres server headers (run on a Spark)")
class Backfill(InDb, unittest.TestCase):
    """Rows written with the switch off, then sealed by copy-and-swap: every reader's output is
    the same, nothing is left plain, a row sealed before keeps its value; opened back (the
    rollback's step) the tables hold exactly what they held before."""
    biz_tables = base.Matters.biz_tables
    mail = base.Matters.mail
    read = base.Matters.read
    cycle = base.Matters.cycle

    def setUp(self):
        super().setUp()
        base.Matters.setUp(self)
        self.attach(self.pg)

    def snapshot(self):
        lists = am_items(self.pg)
        rows = {t: self.pg.execute(f"SELECT to_jsonb(x) FROM {t} x ORDER BY 1").fetchall()
                for t in ("assist.readings", "assist.matters")}
        return lists, rows

    def test_sealed_then_opened_back_reads_the_same(self):
        from operating.crypto import app_backfill as bf
        for i, box in enumerate((base.ANN, base.ANN, base.BOB)):
            h = self.mail(f"b{i}", "out@them.example", [f"{box}@ours.example"], box=box,
                          at=tw.REAL - dt.timedelta(hours=5 - i),
                          aud=[f"mail:{box}"] + ([f"mail:{base.CY}"] if i == 2 else []))
            self.read(h, thread=f"b{i}", actor=box, at=tw.REAL - dt.timedelta(hours=5 - i))
        h2 = self.mail("b9", "out@them.example", ["ann@ours.example"], at=tw.REAL - dt.timedelta(hours=1))
        self.pg.execute("UPDATE assist.readings SET handles = handles || %s WHERE thread_key = 'b2'",
                        ([h2],))            # a reading with two copies: a copy set's scope
        with mock.patch.dict(os.environ, {app_seal.SWITCH: "", "PLX_COMMS_CRYPTO": ""}):
            self.cycle()
            plain_lists, plain_rows = self.snapshot()
        self.assertTrue(plain_lists and plain_rows["assist.matters"])
        # one reading sealed by its writer before the backfill: kept as it is
        _reseal(self.pg, "mail://b0/1")
        kept = self.pg.execute("SELECT quote FROM assist.readings WHERE message_key = 'mail://b0/1'"
                               ).fetchone()[0]
        for t in ("assist.readings", "assist.matters"):
            out = bf.backfill(self.pg, t)
            self.assertEqual(out["untreated_after"], 0, out)
        self.assertEqual(self.pg.execute("SELECT quote FROM assist.readings WHERE message_key = "
                                         "'mail://b0/1'").fetchone()[0], kept)
        self.assertEqual(_untreated(self.pg, "assist.matters", MATTER_SEALED)["title"][1], 0)
        self.assertEqual({c: u for c, (_f, u) in _untreated(
            self.pg, "assist.readings", READY_READING).items() if u}, {})
        self.assertGreater(self.pg.execute("SELECT count(*) FROM crypto.comms_scope_members"
                                           ).fetchone()[0], 0)
        sealed_lists, _ = self.snapshot()
        self.assertEqual(sealed_lists, plain_lists)
        with mock.patch.dict(os.environ, {app_seal.SWITCH: "read"}):
            for t in ("assist.readings", "assist.matters"):
                bf.backfill(self.pg, t, direction="open")
        with mock.patch.dict(os.environ, {app_seal.SWITCH: "", "PLX_COMMS_CRYPTO": ""}):
            opened_lists, opened_rows = self.snapshot()
        self.assertEqual(opened_lists, plain_lists)
        self.assertEqual(opened_rows, plain_rows)
        with mock.patch.dict(os.environ, {app_seal.SWITCH: "read"}):
            with self.assertRaises(bf.BackfillError):        # sealing needs the switch on
                bf.backfill(self.pg, "assist.matters")


def am_items(pg):
    from operating import assist_matters as am
    out = {}
    for who in (base.ANN, base.BOB):
        got = am.as_items(pg, [who], shown=True, door=lambda items: {i["item_id"] for i in items},
                          all_ages=True, now=tw.REAL)["items"]
        out[who] = json.loads(json.dumps(got, default=str, sort_keys=True))
    return out


@unittest.skipUnless(_pg_config(), "needs gcc and the Postgres server headers (run on a Spark)")
class SealedClosing(InDb, tpc.Closing):
    """Every purchase-order close test again with the reason written sealed: the same states,
    reasons and refusals; at the end every stored reason is sealed."""

    @classmethod
    def setUpClass(cls):
        cls.dsn = None
        super().setUpClass()

    def setUp(self):
        super().setUp()       # tpc.Closing makes its own database per test: keys and extension there
        import psycopg
        with psycopg.connect(self.dsn, autocommit=True) as c:
            c.execute(extension_sql(self.so))
        pool = self.backend.memory.pool
        orig = pool.connection

        def attached(*a, **kw):
            cm = orig(*a, **kw)
            outer = self

            class _CM:
                def __enter__(self_):
                    conn = cm.__enter__()
                    outer.attach(conn)
                    return conn

                def __exit__(self_, *exc):
                    return cm.__exit__(*exc)
            return _CM()
        pool.connection = attached
        self.addCleanup(self.all_sealed)

    def all_sealed(self):
        import psycopg
        with psycopg.connect(self.dsn, autocommit=True) as pg:
            got = _untreated(pg, "assist.po_closures", ("reason",))
        self.assertEqual(got["reason"][1], 0, got)


def _readings_db(pg, emails):
    """assist.readings with its feed (0063 + 0092) and a minimal biz.emails / biz_sql.emails
    (``emails``: (handle, audience, subject)) on ``pg``."""
    from operating import assist_readings as ar
    from operating.pg import comms_findings as cf
    for stmt in ("DROP SCHEMA IF EXISTS assist CASCADE", "DROP SCHEMA IF EXISTS biz CASCADE",
                 "DROP SCHEMA IF EXISTS biz_sql CASCADE", "CREATE SCHEMA biz", "CREATE SCHEMA biz_sql",
                 "CREATE TABLE biz.emails (handle text PRIMARY KEY, audience_keys text[], sender text, "
                 "subject text, thread text, customers text[], suppliers text[])",
                 "CREATE VIEW biz_sql.emails AS SELECT * FROM biz.emails",
                 # the Ask's per-copy view the findings read (comms_identity.door_rel)
                 "CREATE VIEW biz_sql.email_copies AS SELECT * FROM biz.emails"):
        pg.execute(stmt)
    for stmt in [*ar.ddl(), *ar.deltas(), *ar.several(), *cf.feed_ddl(), *cf.feed_key_ddl()]:
        pg.execute(stmt)
    for h, aud, subj in emails:
        pg.execute("INSERT INTO biz.emails VALUES (%s, %s, 'them@x.example', %s, 't', '{}', '{}')",
                   (h, [aud], subj))


def _reading(key, handles, **kw):
    return {"source": "emails", "message_key": key, "handles": handles, "thread_key": "t",
            "said_at": NOV, "read_ver": 2, "status": "ok", "read_at": NOV, **kw}


@unittest.skipUnless(_pg_config(), "needs gcc and the Postgres server headers (run on a Spark)")
class SealedFindings(InDb, unittest.TestCase):
    """The findings Ask reads (the guarded ``comms_findings`` view plx.sql serves, made by
    ``view_ddl``) and the meeting briefs' feed read: sealed at rest, the same rows opened."""

    def test_the_guarded_view_and_the_feed_readers_open_the_findings(self):
        import psycopg
        from operating import assist_readings as ar
        from operating.pg import comms_findings as cf
        pg = self.attach(psycopg.connect(self.dsn, autocommit=True))
        self.addCleanup(pg.close)
        _readings_db(pg, [("h1", "mail:a", "COA"), ("h2", "mail:a", "PO")])
        found = [{"kind": "request", "topic": "documents", "summary": "Wants the COA ✓", "who": "Sam"},
                 {"kind": "decision", "topic": "order", "summary": "Goes with lot 7", "who": ""}]
        ar.put_rows(pg, [_reading("m1", ["h1"], findings=found),
                         _reading("m2", ["h2"], findings=[])])
        stored = pg.execute("SELECT findings FROM assist.readings ORDER BY message_key").fetchall()
        self.assertEqual([(i["kind"], i["topic"]) for i in stored[0][0]],
                         [("request", "documents"), ("decision", "order")])   # codes as stored
        self.assertTrue(all(i["summary"].startswith(app_seal.TEXT_MARK) for i in stored[0][0]))
        self.assertTrue(stored[0][0][0]["who"].startswith(app_seal.TEXT_MARK))
        self.assertEqual(stored[0][0][1]["who"], "")                 # empty stays as it is
        self.assertEqual(stored[1][0], [])
        pg.execute(cf.view_ddl("biz", "biz_sql", ["emails"]))
        got = pg.execute("SELECT kind, topic, summary, who, handle FROM biz_sql.comms_findings "
                         "ORDER BY summary").fetchall()
        self.assertEqual(got, [("decision", "order", "Goes with lot 7", "", "h1"),
                               ("request", "documents", "Wants the COA ✓", "Sam", "h1")])
        elements, summary, _who = cf.items_sql("f")
        feed = pg.execute(f"SELECT {summary} FROM {cf.FEED} f, {elements} ORDER BY 1").fetchall()
        self.assertEqual([r[0] for r in feed], ["Goes with lot 7", "Wants the COA ✓"])
        # a summary moved to the other item of the same reading does not open there
        import psycopg as _p
        items = stored[0][0]
        items[0]["summary"], items[1]["summary"] = items[1]["summary"], items[0]["summary"]
        pg.execute("UPDATE assist.readings SET findings = %s WHERE message_key = 'm1'",
                   (json.dumps(items),))
        with self.assertRaises(_p.Error):
            pg.execute(f"SELECT {summary} FROM {cf.FEED} f, {elements}").fetchall()
        # a statement that reads only the codes opens nothing (it runs on the moved summaries)
        self.assertEqual(sorted(pg.execute("SELECT kind FROM biz_sql.comms_findings").fetchall()),
                         [("decision",), ("request",)])
        # off, the same view statement is today's: the stored value is never shown as text
        with mock.patch.dict(os.environ, {app_seal.SWITCH: ""}):
            self.assertIn("jsonb_array_elements(f.findings) i(item)",
                          cf.view_ddl("biz", "biz_sql", ["emails"]))


@unittest.skipUnless(_pg_config(), "needs gcc and the Postgres server headers (run on a Spark)")
class CopySets(InDb, unittest.TestCase):
    """A reading of a message kept in two mailboxes: a reader holding either copy's key opens it
    (its key pack from ``reader_scopes``, no database-open key in the session); a reader of a
    third mailbox does not; a reading of one copy keeps that copy's own scope."""

    def test_a_reader_of_any_copy_opens_and_no_other_reader_does(self):
        import psycopg
        from operating import assist_readings as ar
        from operating.crypto import comms_keys
        pg = self.attach(psycopg.connect(self.dsn, autocommit=True))
        self.addCleanup(pg.close)
        _readings_db(pg, [("ha", "mail:a", "s"), ("hb", "mail:b", "s"), ("hc", "mail:c", "s")])
        ar.put_rows(pg, [_reading("both", ["ha", "hb"], quote="Send the COA"),
                         _reading("only-c", ["hc"], quote="Other mailbox")])
        sql = (f"SELECT message_key, {app_seal.opened_sql('r.quote', 'assist.readings', 'quote', 'r')} "
               "FROM assist.readings r WHERE message_key = %s")
        keys = self.keys
        blob = pg.execute("SELECT quote FROM assist.readings WHERE message_key = 'both'").fetchone()[0]
        scope = keys.read_key(comms_keys.parse_header(base64.b64decode(blob[1:])).dek_id).scope
        want = keys.store.scopes([app_seal.copy_source(["mail:a", "mail:b"]), "mail:c"])
        self.assertEqual(scope, want[app_seal.copy_source(["mail:a", "mail:b"])])
        blob_c = pg.execute("SELECT quote FROM assist.readings WHERE message_key = 'only-c'").fetchone()[0]
        self.assertEqual(keys.read_key(comms_keys.parse_header(base64.b64decode(blob_c[1:])).dek_id).scope,
                         want["mail:c"])
        from operating.crypto import comms

        def as_reader(audience, key):
            """``sql`` in a reader's session: its pack as the permission door loads it
            (``comms.attach_door``: the reader's audiences; no database-open key)."""
            reader = psycopg.connect(self.dsn, autocommit=True)
            self.addCleanup(reader.close)
            reader.execute("SELECT plx_crypto_loaded()")
            reader.execute("SET plx_aead.key_host = on; SET log_parameter_max_length = 0; "
                           "SET log_parameter_max_length_on_error = 0")
            with mock.patch.dict(os.environ, {"PLX_COMMS_KEYS": "reader"}):
                settings = comms.attach_door(reader, [audience])
            with reader.transaction():
                for k, v in settings.items():
                    reader.execute("SELECT set_config(%s, %s, true)", (k, v))
                return reader.execute(sql, (key,)).fetchone()
        for audience, opens in (("mail:a", True), ("mail:b", True), ("mail:c", False)):
            with self.subTest(audience=audience):
                if opens:
                    self.assertEqual(as_reader(audience, "both"), ("both", "Send the COA"))
                else:
                    with self.assertRaises(psycopg.Error):
                        as_reader(audience, "both")
                    self.assertEqual(as_reader(audience, "only-c"), ("only-c", "Other mailbox"))
        # a reader with no audience gets no scope at all (nothing to load, nothing opens)
        self.assertEqual(app_seal.reader_scopes(keys.store, []), [])
        # the backfill's SQL copy set is the writer's (one definition, two languages)
        for auds in (["mail:b", "mail:A", "mail:a"], ["mail:x"], [], ["m:Z", "m:z", "m:z", ""],
                     ["Ann", "ann", "Émile", "zoe"]):
            got = pg.execute(f"WITH v(a) AS (SELECT %s::text[]) SELECT "
                             f"{app_seal.copy_source_sql('v.a')} FROM v", (auds,)).fetchone()[0]
            self.assertEqual(got, app_seal.copy_source(auds), auds)


@unittest.skipUnless(_pg_config(), "needs gcc and the Postgres server headers (run on a Spark)")
class SealedJournal(InDb, unittest.TestCase):
    def test_the_sheet_verdicts_are_sealed_and_open_to_what_was_written(self):
        import psycopg
        from operating import assist_sheets as sh
        from operating.pg.migrate import MIGRATIONS_DIR
        from operating.assist_readings import ddl
        pg = self.attach(psycopg.connect(self.dsn, autocommit=True))
        self.addCleanup(pg.close)
        pg.execute("DROP SCHEMA IF EXISTS assist CASCADE")
        for stmt in ddl():
            pg.execute(stmt)
        pg.execute("CREATE SCHEMA IF NOT EXISTS biz")
        for name in ("0063_assist_work.sql", "0065_assist_api.sql",
                     "0073_assist_items_view_columns.sql", "0076_assist_activity.sql"):
            pg.execute((MIGRATIONS_DIR / name).read_text(encoding="utf-8"))
        fields = [{"name": "qty", "value": 10, "source": "trigger.q"}]
        for key, rec in (("m1", "S1"), ("m2", "S2")):
            pg.execute("INSERT INTO assist.matters (matter_id, owner_person, kind, subject_key, sources, "
                       "basis_at, title, plan) VALUES (%s, 'p-ann', 'routine', %s, %s, %s, 't', %s)",
                       (f"matter-{key}", rec, json.dumps({"records": [rec], "act_kind": "invoice"}), NOV,
                        json.dumps({"prepared": {"system": "sage", "sheet": {"fields": fields}}})))
        out = sh.verify(pg, lambda rec, kind: {"S1": {"qty": "10"}, "S2": {"qty": 12}}.get(rec))
        self.assertEqual((out["matched"], out["mismatch"]), (1, 1))
        got = _untreated(pg, "assist.write_journal", ("target", "sources"))
        self.assertEqual(got, {"target": (2, 0), "sources": (2, 0)})
        rows = pg.execute("SELECT prepared_id, event, target, sources FROM assist.write_journal "
                          "ORDER BY prepared_id").fetchall()
        opened = [(p, app_seal.open_one("assist.write_journal", "target", f"{p}|{e}", t),
                   app_seal.open_one("assist.write_journal", "sources", f"{p}|{e}", s))
                  for p, e, t, s in rows]
        self.assertEqual(opened, [("sheet:matter-m1", {"record": "S1"}, {"differ": [], "checked": 1}),
                                  ("sheet:matter-m2", {"record": "S2"},
                                   {"differ": [{"name": "qty", "captured": 12, "prepared": 10}],
                                    "checked": 1})])
        again = sh.verify(pg, lambda rec, kind: {"S1": {"qty": "10"}, "S2": {"qty": 12}}.get(rec))
        self.assertEqual(again["open"], 0)                 # the event column stays a plain code


if __name__ == "__main__":
    unittest.main()
