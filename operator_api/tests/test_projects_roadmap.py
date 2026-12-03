"""``/projects`` read from Mission Control and Planner, with the Workbench layer on top.

Each test drives the API (or the store, where only the reader's address differs) on rows shaped
as the reader's door returns them (``biz_page.records`` / ``staff``):

- every row is an MC project or Planner plan (or a person's own item); no purchase order, sales
  order or quote is turned into a project; progress is done over not-cancelled tasks and a
  project with no tasks has no measure; retired MC projects and tasks of unknown state are
  never counted as done; tasks the capture cannot place are said in the parts;
- a source that cannot be read is a ``failed`` part, never an empty page;
- the overlay (ball, comments, linked emails, lease) shows only while the reader's own door
  returns the project; a linked email's subject only to who linked it; personal items owner-only;
- the ball goes to one person from the directory, who sees it on My Plate and in Home's
  Needs-you until they take it up;
- a lease is one Assist job (confirm first), its status read back from the job log, its link
  and summary only for its own person; no role is picked from the project's words.
"""

from __future__ import annotations

from datetime import datetime, timedelta, timezone
from pathlib import Path
from tempfile import TemporaryDirectory
from types import SimpleNamespace
from typing import Any, Optional
import unittest
from unittest import mock

from fastapi.testclient import TestClient

from operating import project_sources as ps
from operating import session_identity as si
from operating.projects_roadmap import ProjectsRoadmapStore
from operator_api import home_needs
from operator_api.app import create_app
from operator_api.auth import DevAuth
from operator_api.mock import MockBackend

NOW = datetime.now(timezone.utc)


def _iso(days_ago: float) -> str:
    return (NOW - timedelta(days=days_ago)).isoformat().replace("+00:00", "Z")


def _rec(fields: dict[str, Any], handle: str = "h") -> dict[str, Any]:
    return {"handle": handle, "label": fields.get("name") or fields.get("title"), "changed_at": None, "fields": fields}


STAFF = [
    {"name": "Vince Alton", "email": "vince@petrasoap.com", "person_id": "aad-vince"},
    {"name": "Jesse Vieira", "email": "jesse@petrasoap.com", "person_id": "aad-jesse"},
    {"name": "Ross Pennino", "email": "ross@petrasoap.com", "person_id": "aad-ross"},
]


def _rows(*, with_portal: bool = True, n_extra: int = 0) -> ps.SourceRows:
    rows = ps.SourceRows(staff=list(STAFF))
    rows.mc_projects = [
        _rec({"project_id": "PRJ-BC", "name": "BC Go-Live", "owner": "vince", "status": "active", "health": "risk",
              "description": "Cut over to BC", "retired_in_mc": None}),
        _rec({"project_id": "PRJ-EMPTY", "name": "Empty project", "owner": "stephen", "status": "active"}),
        _rec({"project_id": "PRJ-OLD", "name": "Retired one", "owner": "vince", "status": "active",
              "retired_in_mc": "2026-10-01"}),
    ]
    rows.mc_buckets = [_rec({"bucket_id": "BKT-1", "project": "PRJ-BC"})]
    stages = ["merged", "verified", "cancelled", "progress", "review", "mystery"]
    rows.mc_tasks = [
        _rec({"task_id": f"TASK-{i}", "title": f"Task {i}", "stage": st, "bucket": "BKT-1",
              "reporter": "vince@petrasoap.com", "assignee": "jesse" if st == "progress" else None,
              "completed_at": _iso(2) if st in ("merged", "verified", "cancelled") else None},
             handle=f"mc://live/tasks/TASK-{i}@v1")
        for i, st in enumerate(stages)
    ]
    rows.mc_tasks.append(_rec({"task_id": "TASK-X", "title": "Lost", "stage": "backlog", "bucket": "BKT-GONE"}))
    rows.mc_gates = [_rec({"task_id": "TASK-4", "status": "pending"}), _rec({"task_id": "TASK-0", "status": "approved"})]
    plan = [
        {"id": "p1", "title": "Label check", "percent_complete": 100, "completed_at": _iso(1), "created_at": _iso(3),
         "assignees": '["aad-ross"]', "due_at": None},
        {"id": "p2", "title": "Spec sheet", "percent_complete": 50, "completed_at": None, "created_at": _iso(40),
         "assignees": '["aad-ross", "aad-unknown"]', "due_at": _iso(12)},
        {"id": "p3", "title": "COA file", "percent_complete": 0, "completed_at": None, "created_at": _iso(2),
         "assignees": "[]", "due_at": _iso(-5)},
    ]
    rows.planner_tasks = [
        _rec({**t, "plan_id": "PLAN-QA", "plan_title": "QA Documents", "bucket_name": "To do"},
             handle=f"planner-task://PLAN-QA/{t['id']}@v1") for t in plan
    ]
    for n in range(n_extra):
        rows.planner_tasks.append(_rec({"id": f"x{n}", "title": f"t{n}", "percent_complete": 0, "plan_id": f"PLAN-{n}",
                                        "plan_title": f"Plan {n}", "assignees": "[]", "created_at": _iso(1)}))
    if not with_portal:
        rows.mc_projects = rows.mc_projects[1:]
    return rows


def _reader(email: str, key: str, name: str) -> Any:
    session = SimpleNamespace(email=email, identities=frozenset({email}), principals=frozenset({key}))
    return SimpleNamespace(key=key, display_name=name, email=email, session=session)


def _weekly_plan_rows(weeks: int = 12, late_from: int = 3) -> ps.SourceRows:
    """A plan of two weekly checks nobody closes (the last ``weeks - late_from`` weeks' instances are past due
    and open) plus one ordinary late task, all given to the same two people."""
    rows = ps.SourceRows(staff=list(STAFF))
    plan = []
    for title in ("Conductivity calibration", "Scale monitoring"):
        for w in range(weeks):
            ago = 7 * (weeks - w) + 20           # w = 0 is the oldest, all due before today
            done = w < late_from
            plan.append({"id": f"{title[:3]}{w}", "title": f"{title} - {(NOW - timedelta(days=ago)):%m-%d-%Y}",
                         "percent_complete": 100 if done else 0, "completed_at": _iso(ago - 1) if done else None,
                         "created_at": _iso(ago + 7), "assignees": '["aad-ross", "aad-jesse"]', "due_at": _iso(ago)})
    plan.append({"id": "one", "title": "Sign the audit report", "percent_complete": 0, "completed_at": None,
                 "created_at": _iso(90), "assignees": '["aad-ross"]', "due_at": _iso(40)})
    rows.planner_tasks = [_rec({**t, "plan_id": "PLAN-SCHED", "plan_title": "QA/QC Task Schedule"},
                               handle=f"planner-task://PLAN-SCHED/{t['id']}@v1") for t in plan]
    return rows


class RecurringSchedulesTests(unittest.TestCase):
    def listing(self, rows: ps.SourceRows) -> dict[str, Any]:
        store = ProjectsRoadmapStore(None, source_reader=lambda _b, _r: (rows, None), job_states=lambda _b, _i: {})
        return store.list_projects(None, VINCE)

    def test_a_series_nobody_closes_is_one_line_not_a_late_task_per_week(self) -> None:
        got = self.listing(_weekly_plan_rows(weeks=12, late_from=3))
        s = got["summary"]
        # 18 missed instances (9 per series) are not late tasks; the one ordinary late task is
        self.assertEqual(s["overdue_by_age"], {"under_7d": 0, "d7_30": 0, "over_30d": 1})
        self.assertEqual(s["tasks_open"], 1)
        ross = next(p for p in s["people"] if p["name"] == "Ross Pennino")
        self.assertEqual((ross["open"], ross["overdue"]), (1, 1))
        jesse = next((p for p in s["people"] if p["name"] == "Jesse Vieira"), None)
        self.assertTrue(jesse is None or (jesse["open"], jesse["overdue"]) == (0, 0))
        plan = got["items"][0]
        self.assertEqual((plan["measure"]["open"], plan["measure"]["overdue"], plan["measure"]["recurring_series"]), (1, 1, 2))
        lines = {r["title"]: r for r in s["recurring"]}
        self.assertEqual(set(lines), {"Conductivity calibration", "Scale monitoring"})   # the date is out of the title
        line = lines["Conductivity calibration"]
        self.assertEqual((line["cadence"], line["occurrences"], line["behind"]), ("weekly", 12, 9))
        self.assertIsNotNone(line["last_done"])
        self.assertEqual(line["project"], "QA/QC Task Schedule")
        # the data is kept: the drawer lists the series, and no instance is in its open list
        detail = ProjectsRoadmapStore(None, source_reader=lambda _b, _r: (_weekly_plan_rows(), None),
                                      job_states=lambda _b, _i: {}).detail(None, VINCE, plan["id"])
        self.assertEqual([t["title"] for t in detail["open_tasks"]], ["Sign the audit report"])
        self.assertEqual(len(detail["recurring"]), 2)

    def test_the_list_and_the_people_asked_together_read_the_sources_once(self) -> None:
        import threading
        import time as _time
        reads = []

        def slow(_backend: Any, _reader: Any) -> Any:
            reads.append(1)
            _time.sleep(0.2)
            return _rows(), None
        store = ProjectsRoadmapStore(None, source_reader=slow, job_states=lambda _b, _i: {})
        threads = [threading.Thread(target=lambda f=f: f(None, VINCE)) for f in (store.list_projects, store.people)]
        for t in threads:
            t.start()
        for t in threads:
            t.join()
        self.assertEqual(len(reads), 1)

    def test_a_title_reused_without_a_rhythm_stays_an_ordinary_task(self) -> None:
        rows = ps.SourceRows(staff=list(STAFF))
        gaps = (0, 11, 90, 100, 410)            # a customer's name reordered now and then
        rows.planner_tasks = [_rec({"id": f"r{i}", "title": "Crown Dog Shampoo", "plan_id": "PLAN-RD", "plan_title": "R&D",
                                    "percent_complete": 0, "assignees": '["aad-ross"]', "due_at": _iso(500 - g),
                                    "created_at": _iso(600)}) for i, g in enumerate(gaps)]
        got = self.listing(rows)
        self.assertEqual(got["summary"]["recurring"], [])
        self.assertEqual(got["summary"]["tasks_open"], len(gaps))

    def test_cardinality_one_ten_sixty_series_lose_no_row(self) -> None:
        for n in (1, 10, 60):
            rows = _weekly_plan_rows(weeks=6, late_from=0)
            extra = [_rec({"id": f"s{k}-{w}", "title": f"Check number {k}x", "plan_id": "PLAN-SCHED",
                           "plan_title": "QA/QC Task Schedule", "percent_complete": 0, "assignees": "[]",
                           "due_at": _iso(7 * (6 - w)), "created_at": _iso(60)}) for k in range(n) for w in range(6)]
            # series keys drop digits: make each series' title differ by letters
            for k in range(n):
                for r in extra[k * 6:(k + 1) * 6]:
                    r["fields"]["title"] = "Check " + "".join(chr(97 + int(c)) for c in str(k)) + " visit"
            rows.planner_tasks += extra
            s = self.listing(rows)["summary"]
            self.assertEqual(len(s["recurring"]), 2 + n)
            self.assertEqual(sum(r["occurrences"] for r in s["recurring"]), 12 + 6 * n)


VINCE = _reader("vince@petrasoap.com", "staff:vince", "Vince Alton")
JESSE = _reader("jesse@petrasoap.com", "staff:jesse", "Jesse Vieira")
ROSS = _reader("ross@petrasoap.com", "staff:ross", "Ross Pennino")


def _store(path: Optional[Path] = None, *, by_reader: Optional[dict[str, Any]] = None,
           states: Optional[dict[str, Any]] = None) -> ProjectsRoadmapStore:
    def read(_backend: Any, reader: Any) -> Any:
        got = (by_reader or {}).get(reader.key, "default")
        if got == "default":
            return _rows(), None
        return (None, "read_failed:OperationalError") if got is None else (got, None)
    return ProjectsRoadmapStore(path, source_reader=read, job_states=lambda _b, ids: {
        i: s for i, s in (states or {}).items() if i in ids})


def _by_id(listing: dict[str, Any]) -> dict[str, dict[str, Any]]:
    return {i["id"]: i for i in listing["items"]}


class ProjectsFromSourcesTests(unittest.TestCase):
    def test_rows_are_mc_projects_and_planner_plans_counted_from_tasks(self) -> None:
        store = _store()
        listing = store.list_projects(None, VINCE)
        items = _by_id(listing)
        self.assertEqual(set(items), {"mc:PRJ-BC", "mc:PRJ-EMPTY", "planner:PLAN-QA"})   # retired one out
        bc = items["mc:PRJ-BC"]
        # merged+verified done; cancelled out of the total; "mystery" stage neither done nor open
        self.assertEqual((bc["measure"]["done"], bc["measure"]["total"], bc["measure"]["open"]), (2, 4, 2))
        self.assertEqual(bc["measure"]["unknown_state"], 1)
        self.assertEqual(bc["progress_pct"], 50)
        self.assertEqual(bc["owner"], "Vince Alton")        # bare MC login read in MC's own domain
        self.assertEqual(bc["collaborators"], ["Jesse Vieira"])
        self.assertEqual(bc["blockers"][0]["kind"], "gate")
        self.assertEqual(bc["stage"], "blocked")
        self.assertEqual(bc["open_url"], "https://mc.plxcustomer.io/projects/PRJ-BC")
        self.assertIsNone(bc["measure"]["opened_7d"])       # MC records no creation time
        empty = items["mc:PRJ-EMPTY"]
        self.assertIsNone(empty["progress_pct"])
        self.assertIn("no measure", empty["measure_note"])
        self.assertEqual(empty["owner"], "stephen")         # no staff row: as MC wrote it
        qa = items["planner:PLAN-QA"]
        self.assertEqual((qa["measure"]["done"], qa["measure"]["total"], qa["progress_pct"]), (1, 3, 33))
        self.assertEqual(qa["measure"]["overdue"], 1)
        self.assertEqual(qa["measure"]["opened_7d"], 2)
        self.assertEqual(qa["open_url"], "https://planner.cloud.microsoft/webui/plan/PLAN-QA/view/board")
        parts = {p["source"]: p for p in listing["parts"]}
        self.assertEqual(parts["mc"]["unplaced_tasks"], 1)
        self.assertIn("1 Mission Control task belongs to a bucket Mission Control does not list", parts["mc"]["note"])
        self.assertEqual(parts["planner"]["note"], "")      # an assignee outside the directory is no page note
        for item in listing["items"]:
            self.assertNotIn(item["source"], ("ontology",))
            self.assertFalse(any(r.get("object_type") in ("PurchaseOrder", "SalesOrder", "Quote")
                                 for r in item["linked_records"]))
        summary = listing["summary"]
        self.assertEqual(summary["tasks_closed_7d"], 3)     # 2 MC done + 1 Planner, cancelled not counted
        self.assertEqual(summary["overdue_by_age"]["d7_30"], 1)
        ross = next(p for p in summary["people"] if p["name"] == "Ross Pennino")
        self.assertEqual((ross["open"], ross["overdue"], ross["late_in"]), (1, 1, [{"project": "QA Documents", "count": 1}]))
        detail = store.detail(None, JESSE, "planner:PLAN-QA")
        self.assertEqual([t["title"] for t in detail["open_tasks"]], ["Spec sheet", "COA file"])   # overdue first
        self.assertEqual(detail["open_tasks"][0]["assignee"], "Ross Pennino")

    def test_every_plan_is_listed_at_any_cardinality(self) -> None:
        for n in (1, 10, 60):
            rows = _rows(n_extra=n)
            items, _, _ = ps.build_items(rows)
            plans = [i for i in items if i["source"] == "planner"]
            self.assertEqual(len(plans), n + 1)
            self.assertEqual(len({i["id"] for i in items}), len(items))

    def test_unreadable_sources_are_said_and_own_items_stay(self) -> None:
        store = _store(by_reader={"staff:jesse": None})
        created = store.create_project(None, JESSE, {"title": "Line 2 changeover", "scope": "cross_team"})
        listing = store.list_projects(None, JESSE)
        self.assertEqual([i["id"] for i in listing["items"]], [created["id"]])
        self.assertTrue(all(p["status"] == "failed" and p["note"] for p in listing["parts"]))
        self.assertIsNone(listing["items"][0]["progress_pct"])

    def test_system_numbers_are_not_edited_here(self) -> None:
        store = _store()
        with self.assertRaisesRegex(ValueError, "owned_by_source"):
            store.update_project(None, VINCE, "mc:PRJ-BC", {"stage": "done"})
        noted = store.update_project(None, VINCE, "mc:PRJ-BC", {"notes": "Waiting on Ricardo's cutover date"})
        self.assertEqual(noted["workbench_notes"], "Waiting on Ricardo's cutover date")
        self.assertEqual(noted["progress_pct"], 50)


class ProjectsOverlayAccessTests(unittest.TestCase):
    def test_overlay_follows_the_readers_door_and_subjects_stay_with_the_linker(self) -> None:
        with TemporaryDirectory() as tmp:
            no_bc = _rows(with_portal=False)
            store = _store(Path(tmp) / "r.sqlite", by_reader={"staff:ross": no_bc})
            store.add_comment(None, VINCE, "mc:PRJ-BC", body="Cutover Friday")
            store.link_thread(None, VINCE, "mc:PRJ-BC", handle="graph-mail://mbx/msg1@v1", subject="Re: cutover plan")
            mine = _by_id(store.list_projects(None, VINCE))["mc:PRJ-BC"]
            self.assertEqual(mine["threads"][0]["subject"], "Re: cutover plan")
            theirs = _by_id(store.list_projects(None, JESSE))["mc:PRJ-BC"]
            self.assertEqual((theirs["threads"][0]["subject"], theirs["threads"][0]["handle"]), ("", ""))
            self.assertEqual(theirs["comments"][0]["body"], "Cutover Friday")
            ross = store.list_projects(None, ROSS)
            self.assertNotIn("mc:PRJ-BC", _by_id(ross))
            self.assertNotIn("Cutover Friday", str(ross))
            with self.assertRaises(KeyError):
                store.add_comment(None, ROSS, "mc:PRJ-BC", body="sneak")
            with self.assertRaisesRegex(ValueError, "not_an_email"):
                store.link_thread(None, VINCE, "mc:PRJ-BC", handle="bc://production/x")
            personal = store.create_project(None, VINCE, {"title": "My notes", "scope": "personal"})
            self.assertNotIn(personal["id"], _by_id(store.list_projects(None, JESSE)))

    def test_ball_passed_to_a_person_reaches_their_plate_and_needs_you(self) -> None:
        store = _store()
        with self.assertRaisesRegex(ValueError, "unknown_person"):
            store.handoff_project(None, VINCE, "planner:PLAN-QA", to_email="Purchasing Team")
        passed = store.handoff_project(None, VINCE, "planner:PLAN-QA", to_email="jesse@petrasoap.com",
                                       note="Can you chase the COA?")
        self.assertEqual(passed["ball_in_court"], "Jesse Vieira")
        self.assertEqual(passed["handoff_log"][-1]["actor"], "Vince Alton")
        jesse = store.list_projects(None, JESSE, scope="personal")
        self.assertEqual(jesse["items"][0]["id"], "planner:PLAN-QA")
        self.assertTrue(jesse["items"][0]["passed_to_me"])
        self.assertEqual([i["id"] for i in store.passed_to(None, JESSE)], ["planner:PLAN-QA"])
        needs, part = home_needs._projects(SimpleNamespace(projects_store=store), JESSE)
        self.assertEqual(part.status, "ok")
        self.assertEqual([(n.id, n.source, n.line, n.person) for n in needs],
                         [("project:planner:PLAN-QA", "projects", "Can you chase the COA?", "Vince Alton")])
        # no Projects list page (owner 12-02): the link opens search on the project's title
        self.assertTrue(needs[0].href.startswith("/ask?find="))
        self.assertNotIn("/projects", needs[0].href)
        self.assertEqual(home_needs._projects(SimpleNamespace(projects_store=store), ROSS)[0], [])
        self.assertEqual(store.passed_to(None, ROSS), [])
        with self.assertRaisesRegex(ValueError, "not_yours"):
            store.take_up(None, ROSS, "planner:PLAN-QA")
        store.take_up(None, JESSE, "planner:PLAN-QA")
        self.assertEqual(store.passed_to(None, JESSE), [])
        self.assertEqual(store.list_projects(None, JESSE)["summary"]["passed_to_me"], 0)


class ProjectsLeaseTests(unittest.TestCase):
    def test_lease_is_one_assist_job_read_back_from_the_log(self) -> None:
        states = {"job-1": {"status": "running", "progress": "Reading the BC tasks", "summary": "Plan: chase 2 gates"}}
        store = _store(states=states)
        store.link_thread(None, JESSE, "mc:PRJ-BC", handle="graph-mail://jesse-mbx/m1@v1", subject="Jesse's own")
        store.link_thread(None, VINCE, "mc:PRJ-BC", handle="graph-mail://vince-mbx/m2@v1", subject="Vince's")
        asked: list[tuple[str, dict[str, Any]]] = []
        item = store.lease_to_agent(None, VINCE, "mc:PRJ-BC", objective="Chase the pending gate",
                                    request_job=lambda text, opts: asked.append((text, dict(opts))) or "job-1")
        text, opts = asked[0]
        self.assertIn("2 of 4 tasks done", text)
        self.assertIn("waiting on an approval", text)
        self.assertIn("Chase the pending gate", text)
        self.assertNotIn("Agent", text)                      # no role picked from the project's words
        self.assertIn("graph-mail://vince-mbx/m2@v1", text)
        self.assertNotIn("jesse-mbx", text)                  # another person's linked email stays theirs
        self.assertEqual(opts, {"project_id": "mc:PRJ-BC", "source": "projects"})
        lease = item["agent_lease"]
        self.assertEqual((lease["status"], lease["job_id"], lease["mine"]), ("running", "job-1", True))
        self.assertEqual(lease["inspect_url"], "/assist?tab=jobs&job=job-1")
        other = _by_id(store.list_projects(None, JESSE))["mc:PRJ-BC"]["agent_lease"]
        self.assertEqual(other["status"], "running")
        self.assertIsNone(other["inspect_url"])
        self.assertEqual(other["summary"], "")
        states["job-1"] = {"status": "finished"}
        ledger = store.ledger(None, JESSE)
        self.assertEqual([(r["project_id"], r["status"]) for r in ledger], [("mc:PRJ-BC", "finished")])
        states.clear()
        gone = _by_id(store.list_projects(None, VINCE))["mc:PRJ-BC"]["agent_lease"]
        self.assertEqual(gone["status"], "missing")
        self.assertIn("not in the job log", gone["note"])

    def test_lease_needs_a_confirm_and_routes_refuse_without_a_session(self) -> None:
        with TemporaryDirectory() as tmp:
            backend = MockBackend()
            backend.state_dir = Path(tmp)
            backend.projects_store = _store()
            session = si.fixture_session("plx", ["staff:vince"], channel=si.CHANNEL_CONSOLE, clearance="internal",
                                         client="plx-workbench-app-dev", subject_email="vince@petrasoap.com")
            auth = DevAuth(lambda: session, mode="mock")
            client = TestClient(create_app(backend, auth, secure_cookie=False), base_url="http://testserver")
            self.assertEqual(client.get("/api/projects").status_code, 401)
            self.assertEqual(client.post("/api/projects/mc:PRJ-BC/lease-agent", json={}).status_code, 401)
            self.assertEqual(client.post("/api/auth/dev-login", json={}).status_code, 200)
            listing = client.get("/api/projects")
            self.assertEqual(listing.status_code, 200, listing.text)
            self.assertIn("mc:PRJ-BC", {i["id"] for i in listing.json()["items"]})
            refused = client.post("/api/projects/mc:PRJ-BC/lease-agent", json={"objective": "x"})
            self.assertEqual(refused.status_code, 428, refused.text)
            with mock.patch("operator_api.assist_jobs.request_job", return_value="job-9") as req:
                ok = client.post("/api/projects/mc:PRJ-BC/lease-agent", json={"confirmed": True})
            self.assertEqual(ok.status_code, 200, ok.text)
            self.assertEqual(req.call_count, 1)
            self.assertEqual(ok.json()["agent_lease"]["job_id"], "job-9")
            stage = client.patch("/api/projects/mc:PRJ-BC", json={"stage": "done"})
            self.assertEqual(stage.status_code, 422)
            detail = client.get("/api/projects/planner:PLAN-QA")
            self.assertEqual(detail.status_code, 200, detail.text)
            self.assertEqual(len(detail.json()["open_tasks"]), 2)
            self.assertEqual(client.get("/api/projects/mc:NOPE").status_code, 404)

    def test_project_routes_enrich_linked_records_and_threads_via_source_links_and_portal_ids(self) -> None:
        import json
        import sqlite3
        with TemporaryDirectory() as tmp:
            state = Path(tmp)
            (state / "mail-capture").mkdir(parents=True)
            mail_h = "graph-mail://mbx-vince/MSG-PRJ-1@v1"
            with sqlite3.connect(state / "mail-capture" / "capture.db") as c:
                c.execute(
                    "CREATE TABLE messages (version_id INTEGER PRIMARY KEY, l1_handle TEXT, "
                    "mailbox_id TEXT, message_id TEXT, record TEXT, superseded_at TEXT)"
                )
                c.execute(
                    "INSERT INTO messages VALUES (1, ?, 'mbx-vince', 'MSG-PRJ-1', ?, NULL)",
                    (mail_h, json.dumps({"original_url": "https://outlook.office365.com/owa/?ItemID=MSG-PRJ-1"})),
                )
            backend = MockBackend()
            backend.state_dir = state
            backend.projects_store = _store()
            session = si.fixture_session("plx", ["staff:vince"], channel=si.CHANNEL_CONSOLE, clearance="internal",
                                         client="plx-workbench-app-dev", subject_email="vince@petrasoap.com")
            auth = DevAuth(lambda: session, mode="mock")
            client = TestClient(create_app(backend, auth, secure_cookie=False), base_url="http://testserver")
            self.assertEqual(client.post("/api/auth/dev-login", json={}).status_code, 200)

            from operator_api.source_links import LinkReader
            portal_h = 'api://public.app_purchase_order/{"id":"cmpo77"}@v1'
            bc_h = "bc://production/fbd2ba74-f148-f111-b476-7ced8db443c4/purchaseOrders/uuid-1"
            with mock.patch("operator_api.ask_evidence.link_reader_for",
                            return_value=LinkReader(mailboxes=frozenset({"mbx-vince"}))), \
                 mock.patch("operator_api.portal_ids.finder",
                            return_value=lambda hs: {portal_h: {"fm_generated_po_id": "FM-77"}}), \
                 mock.patch.dict("os.environ", {
                     "PLX_BC_WEB_URL": "https://businesscentral.dynamics.com/t/Production?company=Default",
                     "PLX_PORTAL_WEB_URL": "https://portal.petrasoap.com",
                 }):
                created = client.post("/api/projects", json={
                    "title": "Supplier Link Test",
                    "linked_records": [
                        {"handle": bc_h, "object_type": "PurchaseOrder", "label": "PO100432", "system": "BC"},
                        {"handle": portal_h, "object_type": "PurchaseOrder", "label": "PO-77", "system": "Portal"},
                    ],
                })
                self.assertEqual(created.status_code, 200, created.text)
                pid = created.json()["id"]
                recs = {r["handle"]: r for r in created.json()["linked_records"]}
                self.assertIn("businesscentral.dynamics.com", recs[bc_h]["external_url"] or "")
                self.assertEqual(recs[bc_h]["external_label"], "Open in Business Central")
                self.assertIn("portal.petrasoap.com", recs[portal_h]["external_url"] or "")
                self.assertEqual(recs[portal_h]["external_label"], "Open in Portal")

                # Link an email thread and verify Outlook external jump link on list + detail
                threaded = client.post(f"/api/projects/{pid}/threads", json={
                    "handle": mail_h, "subject": "PO100432 confirmation",
                })
                self.assertEqual(threaded.status_code, 200, threaded.text)
                self.assertEqual(
                    threaded.json()["threads"][0]["external_url"],
                    "https://outlook.office365.com/owa/?ItemID=MSG-PRJ-1",
                )
                self.assertEqual(threaded.json()["threads"][0]["external_label"], "Open in Outlook")
                detail = client.get(f"/api/projects/{pid}")
                self.assertEqual(detail.status_code, 200, detail.text)
                self.assertEqual(
                    detail.json()["project"]["threads"][0]["external_url"],
                    "https://outlook.office365.com/owa/?ItemID=MSG-PRJ-1",
                )


if __name__ == "__main__":
    unittest.main()
