"""The org chart (``biz.staff``) and the meetings tables (``meetings``,
``meeting_transcripts``) read through the one door (``plx.sql``).

Checked at the boundary:
- ``staff_rows`` at 1/10/60 reports per manager: no row lost or doubled, the count exact; a
  manager is named only when listed; one without a served Person (excluded, withheld) is
  never named.
- Who holds ``org:chart``: a staff reader only with a usable people exclusion; a guest's
  policy never (``reader_grants``).
- Postgres (the mail parity fixture, its finance owner B excluded): the excluded person is
  never a row nor anyone's manager or report; a reader with ``org:chart`` reads the rest, a
  guest nothing.
- Postgres (the meetings capture fixture plus 1/10/60 events on one calendar, an event and a
  transcript naming Freightcom): a calendar reader sees their calendar only, counts exact;
  Freightcom never reaches the AI; a transcript is read by a participant holding the unit
  or a full reader, never by the unit alone (a delegate) or an unset reader setting.

Evidence label: injected-transport (no network, made-up ids and addresses)."""
from __future__ import annotations

import json
import os
import sqlite3
import tempfile
import unittest
from datetime import timedelta
from pathlib import Path
from unittest import mock

from ontology.types import Actor
from operating import ontology_tools as ot
from operating import ontology_tools_policy as otp
from operating import ontology_tools_search as tss
from operating import ontology_tools_sql as ts
from operating import staff_scope
from operating.pg import business_staff as bs
from operating.pg import business_views as bv
from operating.pg import people_excluded, sql_views
from operating.pg.migrate import MIGRATIONS_DIR
from tests import test_ontology_tools_evidence as ev


def oid(n: int) -> str:
    return f"00000000-0000-4000-8000-{n:012d}"


def org_row(n: int, boss: int | None, state: str = "listed") -> dict:
    return {"object_id": oid(n), "upn": f"p{n}@example-plx.com", "display_name": f"P {n:03d}",
            "job_title": "Clerk", "department": "Ops", "office": "Mill",
            "manager_object_id": oid(boss) if boss is not None and state == "listed" else None,
            "manager_state": state}


def _cell(value):
    return value["untrusted_text"] if isinstance(value, dict) else value


class StaffRows(unittest.TestCase):
    def test_reports_at_1_10_60_exact_and_unlisted_managers_never_named(self):
        org, persons = {}, {}
        boss_of = {}
        n = 1000
        for boss, size in ((1, 1), (2, 10), (3, 60)):
            org[oid(boss)] = org_row(boss, None, "none")
            for _ in range(size):
                n += 1
                org[oid(n)] = org_row(n, boss)
                boss_of[n] = boss
        # 900: the excluded / withheld manager (in the org store, no served Person);
        # 901 reports to them; 902's manager was withheld by the capture
        org[oid(900)] = org_row(900, None, "none")
        org[oid(901)] = org_row(901, 900)
        org[oid(902)] = org_row(902, None, "withheld")
        for o in org:
            if o != oid(900):
                persons[o] = (f"Person:{o}", f"h://{o}", '["pii"]')   # a mail contact's
        rows = list(bs.staff_rows(org, persons))
        # the org chart's values carry no record marking of the Person's
        self.assertEqual({m for r in rows for m in r.marks}, {"[]"})
        names = [r.values["name"] for r in rows]
        self.assertEqual(len(names), len(set(names)))
        self.assertEqual(len(rows), len(org) - 1)
        self.assertNotIn("P 900", names)
        by = {r.values["name"]: r for r in rows}
        for boss, size in ((1, 1), (2, 10), (3, 60)):
            r = by[f"P {boss:03d}"]
            self.assertEqual(r.values["reports_count"], size)
            self.assertEqual(len(r.values["reports"]), size)
            self.assertEqual(r.col_names["reports"], {f"Person:{oid(k)}" for k, b in
                                                      boss_of.items() if b == boss})
        for k, b in boss_of.items():
            self.assertEqual(by[f"P {k:03d}"].values["manager"], f"P {b:03d}")
        flat = json.dumps([r.values for r in rows])
        self.assertNotIn("P 900", flat)
        self.assertNotIn("p900@", flat)
        self.assertNotIn(oid(900).lower(), flat.lower())   # never the excluded one's id
        # the join key to their own mailbox, calendar and Teams sender id
        self.assertEqual(by["P 002"].values["person_id"], oid(2).lower())
        self.assertIsNone(by["P 901"].values["manager"])
        self.assertEqual(by["P 901"].values["manager_state"], "not_known")
        self.assertEqual(by["P 902"].values["manager_state"], "not_known")
        self.assertTrue(all(r.audience == {staff_scope.ORG_CHART_KEY} for r in rows))
        self.assertTrue(all(len(r.objects) == 1 for r in rows))

    def test_active_is_the_directory_accounts_enabled_flag_never_guessed(self):
        """12-05: "staff by department" counted 166 directory accounts as staff; 71 were
        disabled (people who left, mailboxes nobody signs in to). A row says whether its
        account is enabled; a row whose flag the capture did not say is not active."""
        org = {oid(n): org_row(n, None, "none") for n in (1, 2, 3)}
        org[oid(1)]["account_enabled"] = True
        org[oid(2)]["account_enabled"] = False
        persons = {o: (f"Person:{o}", f"h://{o}", "[]") for o in org}
        by = {r.values["name"]: r for r in bs.staff_rows(org, persons)}
        self.assertEqual({k: r.values["active"] for k, r in by.items()},
                         {"P 001": True, "P 002": False, "P 003": False})
        self.assertIn("active", by["P 001"].cites)
        cols = {c.name: c.kind for c in bv.VIEWS["staff"].cols}
        self.assertEqual(cols.get("active"), "boolean")

    def test_org_chart_key_only_with_a_usable_exclusion(self):
        own = oid(1)
        got = staff_scope.staff_grants([], {}, own=own, excluded=lambda ids: False)
        self.assertIs(got[staff_scope.ORG_CHART_KEY], True)
        got = staff_scope.staff_grants([], {}, own=own, excluded=None)
        self.assertIs(got[staff_scope.ORG_CHART_KEY], False)
        # the owner's alone key rides the same view-only list (2ed8b9108a)
        self.assertEqual(otp.VIEW_ONLY_KEYS, (staff_scope.ORG_CHART_KEY, otp.OWNER_KEY))
        guest = ot.ReadPolicy(tenant="plx", audiences={})
        reader = Actor("plx", frozenset({"guest:x"}), "restricted")
        keys, *_ = otp.reader_grants(object(), guest, reader, ("mail:x",))
        self.assertNotIn(staff_scope.ORG_CHART_KEY, keys)
        staff = ot.ReadPolicy(tenant="plx", audiences={"org:chart": {"staff:a"}})
        keys, *_ = otp.reader_grants(object(), staff, Actor(
            "plx", frozenset({"staff:a"}), "restricted"), ("mail:x",))
        self.assertIn(staff_scope.ORG_CHART_KEY, keys)
        self.assertNotIn(otp.OWNER_KEY, keys)   # a staff reader never holds the owner-only key
        self.assertNotIn("mail:x", keys)


class StaffMarkings(unittest.TestCase):
    def test_a_staff_reader_holds_quality_controlled_never_finance_or_pii(self):
        """Decision 2026-11-17 (only finance and pii restrict staff; no QC restriction).
        11-18 live: a staff reader held no marking, so every business view row carrying a
        receipt's QC link (4,341 of 11,662 purchase orders, PO100045 for Cos) was hidden.
        A staff reader now holds quality_controlled, and with it the marking sets of such a
        row, and the supply-cost marking purchasing_prices;
        finance, pii and l5 stay with the host's grants; a guest (no employee) is decided
        as before."""
        from types import SimpleNamespace
        from operating import ontology_host as oh
        from operating.employee_permissions import EmployeeEntitlement, EmployeePrincipal
        own = oid(7)
        actor = Actor("plx", frozenset({"employee:" + own}), "confidential")
        entitlement = EmployeeEntitlement(
            principal=EmployeePrincipal(oid(9), own), actor=actor, denied_reason=None,
            source_identities=frozenset({own}))
        runtime = SimpleNamespace(
            employee_gate=SimpleNamespace(entitlement=lambda a: entitlement if a == actor
                                          else None),
            people_exclusion=SimpleNamespace(unavailable=False),
            staff_shared_mailboxes=lambda: frozenset())
        grants = {"finance": frozenset({"staff:finance"}),
                  "quality_controlled": frozenset({"staff:quality"})}
        policy = oh._staff_policy(runtime, actor, actor.principals, ["api:public.receipt"],
                                  None, None, grants, {})
        held = policy.held_markings(actor)
        self.assertIn("quality_controlled", held)
        self.assertIn("purchasing_prices", held)
        self.assertFalse(held & {"finance", "pii", "l5"}, held)
        keys, _held, sets, _g = otp.reader_grants(object(), policy, actor,
                                                  ("api:public.receipt",))
        self.assertIn('["quality_controlled"]', sets)
        self.assertIn('["purchasing_prices"]', sets)
        self.assertFalse([s for s in sets if {"finance", "pii", "l5"} & set(json.loads(s))],
                         sets)
        self.assertIn("api:public.receipt", keys)
        # the host's own grant holders keep theirs
        self.assertEqual(policy.markings["quality_controlled"],
                         frozenset({"staff:quality", "employee:" + own}))
        guest = Actor("plx", frozenset({"guest:x"}), "restricted")
        self.assertIsNone(oh._staff_policy(runtime, guest, guest.principals, [], None, None,
                                           grants, {}))


def _tool(dsn, sqlite, compiled, policy):
    from operating.pg.ontology_reader import PgStoreReader
    from operating.pg.sqlite_compat import PgCompatConnection
    conn = PgCompatConnection(dsn, link_guard=True)
    reader = PgStoreReader(conn, ot.StoreReader(sqlite))
    base = ot.OntologyTools(reader, policy, item_gate=lambda a, h: True,
                            schema=ot.SchemaView.from_compiled(compiled), grammar=None,
                            contracts=ev.CONTRACTS, clock=lambda: ev.NOW)
    return conn, ts.SqlTool(base)


def _migrate(dsn):
    import psycopg
    from operating.pg.migrate import MIGRATIONS_DIR
    with psycopg.connect(dsn, autocommit=True) as pg:
        for name in ("0027_item_audiences.sql", "0038_own_issued_documents.sql", "0040_people_excluded_objects.sql",
                     "0041_business_views.sql"):
            pg.execute((MIGRATIONS_DIR / name).read_text(encoding="utf-8"))


class StaffThroughTheDoor(unittest.TestCase):
    """B (the finance mailbox's owner) excluded; A manages C and B; B manages A."""

    @classmethod
    def setUpClass(cls):
        import psycopg
        from integrations.capture_org import DB_FILE, ORG_KIND_NAME, STORE_DIR
        from operating.tests import test_table_mail_parity as tmp
        cls.tmp_mod = tmp
        tmp.TableMailParity.setUpClass.__func__(cls)
        cls.env = mock.patch.dict(os.environ, {"PLX_STATE_DIR": str(cls.state)})
        cls.env.start()
        a, b, c = tmp.BOX_A.lower(), tmp.BOX_B.lower(), tmp.BOX_C.lower()
        rows = [{"object_id": a, "upn": "orders@example-plx.com", "display_name": "Ann Orders",
                 "manager_object_id": b, "manager_state": "listed"},
                {"object_id": b, "upn": "finance@example-plx.com",
                 "display_name": "Bea Finance", "manager_object_id": None,
                 "manager_state": "none"},
                {"object_id": c, "upn": "sales@example-plx.com", "display_name": "Cal Sales",
                 "manager_object_id": a, "manager_state": "listed"}]
        (cls.state / STORE_DIR).mkdir(parents=True, exist_ok=True)
        with sqlite3.connect(cls.state / STORE_DIR / DB_FILE) as db:
            # the columns ``capture_org.current_rows`` reads (the store's own layout is
            # tested in integrations/tests/test_capture_org.py)
            db.execute("CREATE TABLE versions (kind TEXT, superseded_at TEXT, "
                       "missing_from_source_since TEXT, payload TEXT)")
            db.executemany("INSERT INTO versions VALUES (?, NULL, NULL, ?)",
                           [(ORG_KIND_NAME, json.dumps({"row": r})) for r in rows])
        # the fixture serves one staff Person (B's): A's and C's are made as copies of it
        # in the served store (every text column with B's id read with theirs; a new
        # version number), before the people exclusion's set is built over them
        with psycopg.connect(cls.dsn, autocommit=True) as pg:
            for table in ("objects", "object_versions"):
                cols = pg.execute(
                    "SELECT column_name, data_type, column_default IS NOT NULL OR "
                    "is_identity = 'YES' FROM information_schema.columns WHERE "
                    "table_schema = 'ontology' AND table_name = %s ORDER BY ordinal_position",
                    (table,)).fetchall()
                for new in (a, c):
                    keep = [(n, t) for n, t, _ in cols]
                    names = ", ".join(f'"{n}"' for n, _ in keep)
                    picks = ", ".join(
                        f'replace("{n}", %(b)s, %(n)s)' if t == "text" else
                        "(SELECT max(ver) + 1 FROM ontology.object_versions)" if n == "ver"
                        else f'"{n}"' for n, t in keep)
                    pg.execute(f"INSERT INTO ontology.{table} ({names}) SELECT {picks} FROM "
                               f"ontology.{table} WHERE object_id = %(id)s",
                               {"b": b, "n": new, "id": bs.person_id(b)})
            persons = {r[0] for r in pg.execute(
                "SELECT object_id FROM ontology.object_versions WHERE object_id LIKE "
                "'Person:%%' AND superseded_at IS NULL")}
        assert {bs.person_id(o) for o in (a, b, c)} <= persons, sorted(persons)[:5]
        _migrate(cls.dsn)
        with psycopg.connect(cls.dsn) as pg:
            people_excluded.build(pg, cls.state, environ=tmp.EXCLUDED_B, workers=2)
        bv.build(cls.dsn, ["staff"], schema=cls.compiled)
        sql_views.install(cls.dsn)
        # as served: a staff reader holds the org chart key and no pii marking (only
        # STAFF_MARKINGS); the guest holds pii and not the key
        cls.policy = ot.ReadPolicy(tenant="plx", audiences={"org:chart": {"staff:orders"}},
                                   markings={"pii": {"guest:visitor"},
                                             "quality_controlled": {"staff:orders"}})

    @classmethod
    def tearDownClass(cls):
        cls.env.stop()
        cls.tmp_mod.TableMailParity.tearDownClass.__func__(cls)

    def rows(self, actor):
        conn, tool = _tool(self.dsn, self.sqlite, self.compiled, self.policy)
        self.addCleanup(conn.close)
        out = tool.call("plx.sql", {"sql": "SELECT name, manager, reports, email FROM staff "
                                           "ORDER BY name"}, actor)
        self.assertNotIn("error", out, out)
        return [[_cell(c) for c in r["cells"]] for r in out["rows"]]

    def test_excluded_person_is_never_a_row_manager_or_report(self):
        got = self.rows(self.tmp_mod.NARROW)
        self.assertEqual([r[0] for r in got], ["Ann Orders", "Cal Sales"])
        ann, cal = got
        self.assertIsNone(ann[1])   # her manager is the excluded person: never named
        self.assertEqual(cal[1], "Ann Orders")
        self.assertIn("Cal Sales", json.dumps(ann[2]))
        flat = json.dumps(got)
        self.assertNotIn("Bea", flat)
        self.assertNotIn("finance@", flat)

    def test_a_guest_reads_no_row(self):
        # holds the marking, not the org chart key: nothing
        guest = Actor("plx", frozenset({"guest:visitor"}), "restricted")
        self.assertEqual(self.rows(guest), [])

    def test_a_staff_reader_without_pii_reads_the_org_chart(self):
        # the staff Person versions are pii-marked mail contacts; the org chart's own
        # values carry no marking, so a reader holding no marking at all still reads it
        policy = self.policy
        self.policy = ot.ReadPolicy(tenant="plx", audiences={"org:chart": {"staff:orders"}})
        try:
            self.assertEqual([r[0] for r in self.rows(self.tmp_mod.NARROW)],
                             ["Ann Orders", "Cal Sales"])
        finally:
            self.policy = policy


class _Embedder:
    """The search's embedder as a test double: pallets and skids mean one thing."""
    model = "test-embed"

    def embed(self, texts):
        return [[1.0, 0.0] if ("pallet" in t.lower() or "skid" in t.lower()) else [0.0, 1.0]
                for t in texts]


class MeetingsThroughTheDoor(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        import psycopg
        from contextlib import ExitStack
        from integrations import capture_meetings as cm
        from integrations.tests import test_capture_meetings as tcm
        from operating import host
        from operating.tests import pg_store_mode
        cls.tcm = tcm
        cls.tmpdir = tempfile.TemporaryDirectory()
        cls.state = Path(cls.tmpdir.name)
        graph = tcm.FakeGraph()
        past = tcm.NOW - timedelta(days=2)
        cls.sizes = (1, 10, 60)
        for size in cls.sizes:
            for i in range(size):
                graph.event(tcm.B_ID, f"Bulk{size}x{i}", organizer=(tcm.B, "Bob Test"),
                            attendees=[(tcm.A, "Ann Test")], start=past,
                            subject=f"Bulk {size} {i}", organizer_flag=True)
        graph.event(tcm.A_ID, "EvFC", organizer=(tcm.A, "Ann Test"),
                    attendees=[(tcm.B, "Bob Test")], start=past, organizer_flag=True,
                    subject="Freightcom pickup")
        graph.event(tcm.A_ID, "EvA5", organizer=(tcm.A, "Ann Test"),
                    attendees=[(tcm.B, "Bob Test")], start=past, online=5,
                    organizer_flag=True, subject="Carrier sync")
        # one meeting on both calendars (one iCalendar id and start): Ann organizes it
        for box, organizes in ((tcm.A_ID, True), (tcm.B_ID, False)):
            graph.event(box, "EvJoint", organizer=(tcm.A, "Ann Test"),
                        attendees=[(tcm.B, "Bob Test")], start=past,
                        organizer_flag=organizes, subject="Joint plan")
        graph.meeting(5, "MeetingFive", ["TranscriptFive"])
        graph.vtt["TranscriptFive"] = tcm.VTT.replace("Vendor Acme", "Freightcom")
        store = cm.open_store(cls.state, tcm.audience())
        api, _ = cm.build_api(tcm.ENV, sender=graph)
        report = cm.MeetingsCapture(store, api, tcm.audience(), tcm.CAPTURE,
                                    transcripts_granted=True, clock=lambda: tcm.NOW,
                                    ).run(tcm.scope(page_size=100))
        store.close()
        assert report["status"] == "complete", report["reasons"]
        with ExitStack() as stack:
            sources = host.state_captures(cls.state, stack)
            host.build_projection(cls.state, sources)
        cls.sqlite = sqlite3.connect(host.projection_path(cls.state))
        cls.dsn = pg_store_mode._load(str(host.projection_path(cls.state)), cls.sqlite)
        from ontology import schema as schema_loader
        cls.compiled = schema_loader.load_schema()
        # the department rule switched on, for this fixture's two-person meetings
        cls.env = mock.patch.dict(os.environ, {"PLX_STATE_DIR": str(cls.state),
                                               "PLX_MEETING_STAFF_ACCESS": "department",
                                               "PLX_MEETING_DEPARTMENT_MIN_PEOPLE": "2"})
        cls.env.start()
        _migrate(cls.dsn)
        cls.tag = people_excluded.current_exclusion(tcm.ENV)
        assert cls.tag
        # the set's build needs a mail capture this fixture has not: its state row says the
        # list decided every served version and names no object (no excluded person's own
        # calendar holds an event here; events naming them are no one's own)
        with psycopg.connect(cls.dsn, autocommit=True) as pg:
            pg.execute("INSERT INTO ontology.people_excluded_state (exclusion, built_at, "
                       "objects, handles, covered_ver) SELECT %s, '2026-11-18T00:00:00Z', 0, "
                       "0, max(ver) FROM ontology.object_versions", (cls.tag,))
        # the department rule (operating.meeting_audience, owner 2026-12-16): Bob is in the
        # warehouse with Cara; Dan is in sales; Ann has no department in the directory
        from operating import meeting_audience
        cls.ma = meeting_audience
        wh, sa = frozenset({"department:warehouse"}), frozenset({"department:sales"})
        cls.people = {tcm.A: tcm.A_ID, tcm.A_ID: tcm.A_ID, tcm.B: tcm.B_ID, tcm.B_ID: tcm.B_ID,
                      "cara@example-plx.com": "c", "dan@example-plx.com": "d"}
        cls.depts = meeting_audience.Index(
            {tcm.B: wh, tcm.B_ID: wh, "cara@example-plx.com": wh, "dan@example-plx.com": sa},
            cls.people)
        bv.build(cls.dsn, ["meetings", "meeting_transcripts"], schema=cls.compiled)
        sql_views.install(cls.dsn)
        a, b = tcm.A_ID, tcm.B_ID
        cls.ann = Actor("plx", frozenset({"staff:ann"}), "restricted")
        cls.bob = Actor("plx", frozenset({"staff:bob"}), "restricted")
        cls.delegate = Actor("plx", frozenset({"staff:delegate"}), "restricted")
        cls.owner = Actor("plx", frozenset({"staff:owner"}), "restricted")
        # every employee holds the organizer units (``staff_scope``): the item rule decides
        cls.bob_unit = Actor("plx", frozenset({"staff:bob2"}), "restricted")
        cls.cara = Actor("plx", frozenset({"staff:cara"}), "restricted")
        cls.dan = Actor("plx", frozenset({"staff:dan"}), "restricted")
        every = {"staff:cara", "staff:dan", "staff:bob2"}
        cls.policy = ot.ReadPolicy(tenant="plx", audiences={
            f"meetings:calendar:{a}": {"staff:ann", "staff:owner"},
            f"meetings:calendar:{b}": {"staff:bob", "staff:owner"},
            f"meetings:organizer:{a}": {"staff:ann", "staff:delegate", "staff:owner"} | every,
            f"meetings:organizer:{b}": {"staff:bob", "staff:owner"} | every})
        cls.self_of = {
            cls.ann: {"full": False, "ids": [a, tcm.A]},
            cls.bob: {"full": False, "ids": [b, tcm.B]},
            # the reader's side as the switch decides it now (department; the fixture's
            # meetings are two-person, so a minimum of 2) from the live index
            cls.bob_unit: cls.side([b, tcm.B]),
            cls.cara: cls.side(["cara@example-plx.com"]),
            cls.dan: cls.side(["dan@example-plx.com"]),
            cls.delegate: {"full": False, "ids": ["delegate@example-plx.com"]},
            cls.owner: {"full": True, "ids": []}}

    @classmethod
    def side(cls, own, depts=None, least="2"):
        return {"full": False, **cls.ma.reader_side(
            own, {"PLX_MEETING_STAFF_ACCESS": "department",
                  "PLX_MEETING_DEPARTMENT_MIN_PEOPLE": least}, depts or cls.depts)}

    @classmethod
    def tearDownClass(cls):
        cls.env.stop()
        cls.sqlite.close()
        cls.tmpdir.cleanup()

    def sql(self, actor, sql, me=None):
        conn, tool = _tool(self.dsn, self.sqlite, self.compiled, self.policy)
        self.addCleanup(conn.close)
        with mock.patch.object(ts, "_people_tag", return_value=self.tag), \
                mock.patch.object(ts, "_transcript_reader",
                                  return_value=self.self_of[actor] if me is None else me):
            out = tool.call("plx.sql", {"sql": sql}, actor)
        self.assertNotIn("error", out, out)
        self.assertFalse(out.get("truncated"))
        return [[_cell(c) for c in r["cells"]] for r in out["rows"]]

    def test_each_calendar_reader_sees_their_calendar_counts_exact(self):
        tcm = self.tcm
        bob = self.sql(self.bob, "SELECT subject, mailbox FROM meeting_copies")
        self.assertEqual({r[1] for r in bob}, {tcm.B_ID.lower()})
        counts: dict[str, int] = {}
        for subject, _ in bob:
            if subject and subject.startswith("Bulk "):
                counts[subject.split()[1]] = counts.get(subject.split()[1], 0) + 1
        self.assertEqual(counts, {"1": 1, "10": 10, "60": 60})
        ann = self.sql(self.ann, "SELECT subject, mailbox FROM meeting_copies")
        self.assertEqual({r[1] for r in ann}, {tcm.A_ID.lower()})
        self.assertFalse(any((r[0] or "").startswith("Bulk ") for r in ann))
        guest = Actor("plx", frozenset({"guest:x"}), "restricted")
        for view in ("meetings", "meeting_copies"):
            self.assertEqual(self.sql(guest, f"SELECT subject FROM {view}",
                                      me={"full": False, "ids": []}), [])

    def _boxes(self, cell):
        return json.loads(cell) if isinstance(cell, str) else list(cell)

    def test_meetings_is_one_row_per_meeting_of_the_calendars_the_reader_may_read(self):
        """``meetings`` (the Ask's) is one row per (iCalendar id, start) of the calendar
        copies the reader's door admits (``meeting_copies``): the meeting on both calendars
        is one row for the owner (two copies, the organizer's own), one row of one copy
        for each calendar's reader; its handle one of the reader's own copies."""
        tcm = self.tcm
        a, b = tcm.A_ID.lower(), tcm.B_ID.lower()
        q = "SELECT mailboxes, copies, from_organizer, handle FROM meetings WHERE subject = " \
            "'Joint plan'"
        for actor, boxes, organizer in ((self.owner, [a, b], True), (self.ann, [a], True),
                                        (self.bob, [b], False)):
            with self.subTest(actor=sorted(actor.principals)):
                got = self.sql(actor, q)
                self.assertEqual(len(got), 1, got)
                mailboxes, copies, from_organizer, handle = got[0]
                self.assertEqual(self._boxes(mailboxes), boxes)
                self.assertEqual(int(copies), len(boxes))
                self.assertIs(from_organizer, organizer)
                mine = {r[0] for r in self.sql(actor, "SELECT handle FROM meeting_copies")}
                self.assertIn(handle, mine)
                self.assertEqual(len(self.sql(actor, "SELECT handle FROM meeting_copies "
                                                     "WHERE subject = 'Joint plan'")),
                                 len(boxes))
        for actor in (self.owner, self.ann, self.bob, self.delegate):
            with self.subTest(actor=sorted(actor.principals), counted=True):
                ident = {r[0] for r in self.sql(actor, "SELECT handle FROM meetings")}
                copies = {r[0] for r in self.sql(actor, "SELECT handle FROM meeting_copies")}
                self.assertLessEqual(ident, copies)
                (want,), = self.sql(actor, "SELECT count(*) FROM (SELECT DISTINCT CASE WHEN "
                                           "nullif(ical_uid, '') IS NULL OR start_at IS NULL "
                                           "THEN handle ELSE ical_uid || start_at::text END "
                                           "FROM meeting_copies) d")
                self.assertEqual(len(ident), int(want))

    def test_meetings_naming_the_excluded_person_are_read_by_the_calendars_readers(self):
        """Owner 2026-12-13 (until 2026-12-14 no row named them): a meeting the excluded
        person organised or attended is read by whoever may read the calendar it is on
        (Ann's: Ann and the owner), never by another calendar's reader (Bob, the delegate);
        their own calendar is in no row's ``mailboxes`` for anyone it is not granted to."""
        x, x_id = self.tcm.X, self.tcm.X_ID.lower()
        for actor, sees in ((self.owner, True), (self.ann, True), (self.bob, False),
                            (self.delegate, False)):
            with self.subTest(actor=sorted(actor.principals)):
                for view in ("meetings", "meeting_copies"):
                    rows = self.sql(actor, f"SELECT subject, organizer, attendees FROM {view}")
                    self.assertEqual(x in json.dumps(rows), sees, view)
                self.assertFalse(any(x_id in self._boxes(r[0]) for r in self.sql(
                    actor, "SELECT mailboxes FROM meetings")))
                self.assertEqual(self.sql(actor, "SELECT handle FROM meeting_copies WHERE "
                                                 "mailbox = '%s'" % x_id), [])

    def test_the_excluded_and_freightcom_are_read_like_any(self):
        # owner 2026-12-13: meetings naming the excluded person are read like any
        rows = self.sql(self.owner, "SELECT subject, organizer, attendees FROM meetings")
        flat = json.dumps(rows)
        self.assertIn("Freightcom", flat)
        self.assertIn(self.tcm.X, flat)
        self.assertIn("Carrier sync", flat)
        subjects = [r[0] for r in self.sql(self.owner, "SELECT subject FROM "
                                                       "meeting_transcripts")]
        self.assertEqual(sorted(subjects), ["Carrier sync", "Weekly PO review",
                                            "excluded attendee"])   # Five names Freightcom

    def test_transcripts_by_participant_or_full_reader_never_the_unit_alone(self):
        q = "SELECT subject FROM meeting_transcripts"
        # ann organised all three (Five names Freightcom: read like any other since 11-23;
        # Three had the excluded person attend: read like any since 12-14)
        self.assertEqual(sorted(r[0] for r in self.sql(self.ann, q)),
                         ["Carrier sync", "Weekly PO review", "excluded attendee"])
        self.assertEqual(self.sql(self.delegate, q), [])     # the unit, no participant
        self.assertEqual(self.sql(self.bob, q), [])          # a participant, not the unit
        for me in ({"full": False, "ids": []}, {"ids": "x"}, {}):
            with self.subTest(me=me):
                self.assertEqual(self.sql(self.ann, q, me=me), [])

    def test_a_department_peer_of_an_attendee_reads_the_transcript_the_attendee_reads(self):
        """Owner 2026-12-16: a meeting's people and anyone in the same department as one of
        them read its transcript; anyone else nothing (a token the reader does not hold,
        a department nobody in the meeting is in, or no department at all)."""
        q = "SELECT subject FROM meeting_transcripts ORDER BY subject"
        bob = self.sql(self.bob_unit, q)
        self.assertTrue(bob)
        self.assertLess(len(bob), len(self.sql(self.owner, q)))   # not every meeting
        self.assertEqual(self.sql(self.cara, q), bob)
        self.assertEqual(self.sql(self.dan, q), [])
        self.assertEqual(self.sql(self.cara, q, me={"full": False, "ids": [
            "cara@example-plx.com"]}), [])
        # decided at read time from the live org chart: Cara moved to sales reads nothing
        # now (no row was rebuilt), nor below the minimum of persons (3: these are 1:1s)
        moved = self.ma.Index({**self.depts, "cara@example-plx.com": frozenset(
            {"department:sales"})}, self.people)
        self.assertEqual(self.sql(self.cara, q, me=self.side(["cara@example-plx.com"],
                                                             moved)), [])
        self.assertEqual(self.sql(self.cara, q, me=self.side(["cara@example-plx.com"],
                                                             least="3")), [])
        # the attendee rule alone (the switch at attendees): no department reading
        me = {"full": False, **self.ma.reader_side(
            ["cara@example-plx.com"], {"PLX_MEETING_STAFF_ACCESS": "attendees"}, self.depts)}
        self.assertEqual(self.sql(self.cara, q, me=me), [])
        self.assertEqual(self.sql(self.bob_unit, q, me={"full": False, **self.ma.reader_side(
            [tcm_b for tcm_b in self.self_of[self.bob_unit]["ids"]],
            {"PLX_MEETING_STAFF_ACCESS": "attendees"}, self.depts)}), bob)

    def test_meeting_items_follow_their_transcript_and_a_pointer_carries_no_content(self):
        import psycopg
        from operating.pg import meeting_notes
        with psycopg.connect(self.dsn, autocommit=True) as pg:
            pg.execute((MIGRATIONS_DIR / "0150_meeting_items.sql").read_text())
            handles = pg.execute("SELECT handle, subject FROM biz.meeting_transcripts "
                                 "ORDER BY subject").fetchall()
            records = []
            for n, (handle, subject) in enumerate(handles):
                records.append({
                    "meeting": {"meeting_id": f"m{n}", "handle": handle, "title": subject,
                                "start": "2026-11-02T14:00:00Z",
                                "markings": ["hr", "meeting", "pii"] if n == 0 else ["meeting"]},
                    "extraction": {"status": "read", "model": "test"},
                    "summary_points": [{"text": f"Pallet labels for {subject}.",
                                        "quote": "pallet labels", "citations": [handle + "#t=1"],
                                        "sensitive": False}],
                    "actions": [{"id": f"a_{n}", "kind": "action", "text": "Reprint the "
                                 "pallet labels.", "quote": "reprint them",
                                 "citations": [handle + "#t=2"], "status": "open",
                                 "sensitive": False}],
                    # matches neither the words nor the meaning asked: given with its meeting
                    "risks": [{"id": f"r_{n}", "kind": "risk", "text": "The forklift battery "
                               "is due for service.", "quote": "forklift battery",
                               "citations": [handle + "#t=3"], "sensitive": False}]})
            first = meeting_notes.publish(pg, records)          # no embedder: said, kept
            self.assertEqual((first["written"], first["not_embedded"]),
                             (len(handles), len(handles)))
            self.assertEqual(meeting_notes.publish(pg, records, _Embedder())["written"],
                             len(handles))                      # embedded at the next one
            again = meeting_notes.publish(pg, records, _Embedder())
            self.assertEqual((again["unchanged"], again["not_embedded"]), (len(handles), 0))
            # a store that could not read every follow-up removes no meeting's rows
            held = pg.execute("SELECT count(*) FROM assist.meeting_items").fetchone()[0]
            kept = meeting_notes.publish(pg, [], _Embedder(), remove_gone=False)
            self.assertEqual((kept["kept"], kept["removed"]), (len(handles), 0))
            self.assertEqual(pg.execute("SELECT count(*) FROM assist.meeting_items"
                                        ).fetchone()[0], held)
            meeting_notes.create_view(pg)
        # an empty or wrong store never removes every meeting's rows: said, kept
        held = len(handles) * 3
        self.assertEqual(meeting_notes.run(self.dsn, []), {"status": "empty_store", "held": held})
        with psycopg.connect(self.dsn, autocommit=True) as pg:
            self.assertEqual(pg.execute("SELECT count(*) FROM assist.meeting_items"
                                        ).fetchone()[0], held)
        hr_subject = handles[0][1]
        q = "SELECT DISTINCT meeting FROM meeting_notes ORDER BY meeting"
        for actor in (self.ann, self.bob_unit, self.cara, self.dan, self.delegate):
            with self.subTest(actor=sorted(actor.principals)):
                seen = {r[0] for r in self.sql(actor, "SELECT subject FROM "
                                                      "meeting_transcripts")} - {hr_subject}
                self.assertEqual({r[0] for r in self.sql(actor, q)}, seen)
        self.assertEqual({r[0] for r in self.sql(self.owner, q)}, {h[1] for h in handles})
        # the pointer: a count of the meetings the reader may not open, nothing of them
        conn, tool = _tool(self.dsn, self.sqlite, self.compiled, self.policy)
        self.addCleanup(conn.close)
        for actor, opens in ((self.dan, set()), (self.cara, {r[0] for r in self.sql(
                self.cara, "SELECT subject FROM meeting_transcripts")} - {hr_subject}),
                (self.owner, {h[1] for h in handles})):
            with self.subTest(pointer=sorted(actor.principals)), \
                    mock.patch.object(ts.SqlTool, "_meeting_embedder",
                                      staticmethod(lambda: None)), \
                    mock.patch.object(ts, "_people_tag", return_value=self.tag), \
                    mock.patch.object(ts, "_transcript_reader", return_value=self.self_of[actor]):
                c, scope = tool._reader(actor)
                hits, elsewhere, named = tool._meeting_notes(
                    c, scope, actor, "pallet labels", timeouts=[], failures=[])
                shown = {json.dumps(h) for h in hits}
                self.assertEqual({h["title"]["untrusted_text"].split(": ", 1)[1]
                                  for h in hits}, opens)
                # one hit per meeting holding every matching item: plx.search keeps one
                # hit per citation, and each item cites its transcript (12-16: 1 of 17)
                self.assertEqual(len(hits), len({h["citation"] for h in hits}))
                for h in hits:
                    lines = h["snippet"]["untrusted_text"].split("\n")
                    self.assertEqual(sorted(ln.split(":", 1)[0] for ln in lines),
                                     ["Action", "Risk", "Summary"], lines)
                merged = tss._merged([{"documents": hits}, {"documents": []}])
                self.assertEqual(sorted(json.dumps(d) for d in merged["documents"]),
                                 sorted(shown))
                # hr-marked meetings are never pointed to; a full reader has nothing elsewhere
                self.assertEqual(elsewhere, 0 if actor is self.owner
                                 else len(handles) - 1 - len(opens))
                self.assertEqual(named, [])   # the names switch is off
                for subject in {h[1] for h in handles} - opens:
                    self.assertFalse(any(subject in s for s in shown))
                # other words, the same thing: found by meaning, behind the same door
                with mock.patch.object(ts.SqlTool, "_meeting_embedder",
                                       staticmethod(lambda: _Embedder())):
                    near, _n, _w = tool._meeting_notes(c, scope, actor, "relabel the skids",
                                                       timeouts=[], failures=[])
                self.assertEqual({h["title"]["untrusted_text"].split(": ", 1)[1]
                                  for h in near}, opens)
                self.assertTrue(all(h["match"].startswith("close in meaning") for h in near))
        # a meeting withheld for any reason but "not theirs" is never pointed to: the
        # people exclusion's set holding it, or a set this reader cannot decide
        c, scope = tool._reader(self.dan)
        with psycopg.connect(self.dsn, autocommit=True) as pg:
            pg.execute("UPDATE biz.meeting_transcripts SET excluded = true")
            try:
                with mock.patch.object(ts.SqlTool, "_meeting_embedder",
                                       staticmethod(lambda: None)), \
                        mock.patch.object(ts, "_people_tag", return_value=self.tag), \
                        mock.patch.object(ts, "_transcript_reader",
                                          return_value=self.self_of[self.dan]):
                    got = tool._meeting_notes(c, scope, self.dan, "pallet labels",
                                              timeouts=[], failures=[])
            finally:
                pg.execute("UPDATE biz.meeting_transcripts SET excluded = false")
        self.assertEqual(got[:2], ([], 0))
        with mock.patch.object(ts, "_people_tag", return_value=""), \
                mock.patch.object(ts.SqlTool, "_meeting_embedder", staticmethod(lambda: None)), \
                mock.patch.object(ts, "_transcript_reader", return_value=self.self_of[self.dan]):
            self.assertEqual(tool._meeting_notes(c, scope, self.dan, "pallet labels",
                                                 timeouts=[], failures=[])[:2], ([], 0))


if __name__ == "__main__":
    unittest.main()
