"""The Trust page (``/api/trust``) and Draft mode for the autopilot.

* Trust: only the owner and the Team readers read it (404 for anyone else); freshness per
  system with its lag, answer scores read from the eval results file ("not measured yet"
  when absent, a tampered entry dropped), alert precision with correct never above
  judged, write switches from the server's flags, and no record of any reader's queue.
* Draft: the configured person's workflows are prepared before their gate passed, for
  that person only (live follow; a replay never drafts); an unknown workflow or
  other_external refuses the whole config; the workflow rows say draft and carry the
  countdown from the counts the write gate admitted (the page and the gate agree).
* Scorecard: a reader's own prepared / accepted / edited / rejected per Eastern day.

SYNTHETIC queue, gate files, scorer output and people. Evidence label: ``isolated-fixture``.
"""

from __future__ import annotations

from datetime import datetime, timedelta, timezone
import json
import os
from pathlib import Path
import sqlite3
import tempfile
import unittest
from unittest import mock

from fastapi.testclient import TestClient

from operating import eval_results as results_file
from integrations.people_exclusion import PeopleExclusion
from operating import autopilot as ap
from operating import autopilot_engine
from operating import autopilot_write as aw
from operating.tests.test_autopilot_write import admit_judged
from operating.session_identity import CHANNEL_CONSOLE, fixture_session
from operator_api import models as m
from operator_api import work_log as wl
from operator_api.app import create_app
from operator_api.auth import DevAuth
from operator_api.mock import MockBackend
from operator_api.tests.test_autopilot_area import queued
from operator_api.tests.test_work_log import Guard

OWNER = ("ana@plx.example", "33333333-3333-4333-8333-333333333333")
TEAM = ("lee@plx.example", "44444444-4444-4444-8444-444444444444")
OTHER = ("sam@plx.example", "55555555-5555-4555-8555-555555555555")
ROLE = f"person:{TEAM[0]}"
FLOW = "internal_approval"


class People:
    """The people exclusion as the autopilot reads it: a directory and a clear check."""

    def __init__(self, directory, excluded=(), unavailable=None):
        self.directory, self.excluded, self.unavailable = directory, set(excluded), unavailable

    def identity_clear(self, oid):
        return oid not in self.excluded

    participants_decide = True   # a tuning-style screen: a participant the exclusion bars is skipped

    def participant_clear(self, who):
        return self.identity_clear(who)


class DraftConfig(unittest.TestCase):
    def write(self, doc) -> dict:
        with tempfile.NamedTemporaryFile("w", suffix=".json", delete=False) as f:
            f.write(doc if isinstance(doc, str) else json.dumps(doc))
        self.addCleanup(os.unlink, f.name)
        return {autopilot_engine.DRAFT_ENV: f.name}

    def test_the_shipped_config_loads_and_other_external_only_for_its_exempt_people(self):
        # Drafts on for the people the file names, outside mail
        # (other_external) only for those its exemption list names one by one
        raw = json.loads(autopilot_engine.DRAFT_FILE.read_text())
        found = ap.load_draft({})
        self.assertEqual(set(found), {k.lower() for k in raw["people"]})
        exempt = {a.lower() for a in raw.get(autopilot_engine.DRAFT_NEVER_FOR, [])}
        for who, flows in found.items():
            if who not in exempt:
                self.assertNotIn("other_external", flows, who)

    def test_the_never_list_holds_for_everyone_the_exemption_does_not_name(self):
        key = autopilot_engine.DRAFT_NEVER_FOR
        base = {"schema": autopilot_engine.DRAFT_SCHEMA}
        both = {TEAM[0]: [FLOW, "other_external"]}
        self.assertEqual(ap.load_draft(self.write({**base, "people": both, key: [TEAM[0].upper()]})),
                         {TEAM[0]: sorted([FLOW, "other_external"])})
        for bad in ({**base, "people": {**both, OTHER[0]: ["other_external"]}, key: [TEAM[0]]},
                    {**base, "people": both, key: [OTHER[0]]},
                    {**base, "people": both, key: []},
                    {**base, "people": both, key: TEAM[0]},
                    {**base, "people": both, key: [1]}):
            with self.subTest(bad=bad):
                self.assertEqual(ap.load_draft(self.write(bad)), {})

    def test_an_unknown_or_forbidden_workflow_refuses_the_whole_file(self):
        good = {"schema": autopilot_engine.DRAFT_SCHEMA, "people": {TEAM[0]: [FLOW]}}
        self.assertEqual(ap.load_draft(self.write(good)), {TEAM[0]: [FLOW]})
        for bad in ({**good, "people": {TEAM[0]: [FLOW], OTHER[0]: ["no_such_flow"]}},
                    {**good, "people": {TEAM[0]: [FLOW, "other_external"]}},
                    {**good, "people": {TEAM[0]: FLOW}},
                    {**good, "schema": "plx-autopilot-draft/v0"},
                    "{not json", [good]):
            with self.subTest(bad=bad):
                self.assertEqual(ap.load_draft(self.write(bad)), {})
        self.assertEqual(ap.load_draft({autopilot_engine.DRAFT_ENV: "/nonexistent/draft.json"}), {})

    def test_draft_prepares_for_the_named_person_only_and_keeps_the_gate_for_others(self):
        directory = {TEAM[0]: TEAM[1], OTHER[0]: OTHER[1]}
        drafted = ap.draft_owners({TEAM[0]: [FLOW], "nobody@plx.example": [FLOW]},
                                  directory, People(directory))
        self.assertEqual(drafted, {TEAM[1]: frozenset({FLOW})})
        gate, _ = autopilot_engine.gate_of(None)                        # nothing passed
        drafted_gate = ap.with_draft(gate, drafted)
        self.assertTrue(drafted_gate(TEAM[1], FLOW))
        self.assertTrue(drafted_gate(TEAM[1].upper(), FLOW))
        self.assertFalse(drafted_gate(TEAM[1], "other_external"))
        self.assertFalse(drafted_gate(OTHER[1], FLOW))   # same event, another owner
        # an excluded person or an unloaded exclusion: nothing in draft
        self.assertEqual(ap.draft_owners({TEAM[0]: [FLOW]}, directory,
                                         People(directory, excluded=[TEAM[1]])), {})
        self.assertEqual(ap.draft_owners({TEAM[0]: [FLOW]}, directory,
                                         People(directory, unavailable="down")), {})
        self.assertIs(ap.with_draft(gate, {}), gate)


def ledger(path: Path, rows) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    conn = sqlite3.connect(path)
    conn.execute("CREATE TABLE source_state (source TEXT, captured_at TEXT, configured INT, "
                 "stale_since TEXT, error TEXT, attempted_at TEXT)")
    conn.executemany("INSERT INTO source_state VALUES (?, ?, 1, NULL, ?, ?)",
                     [(*r, None, r[1]) if len(r) == 2 else r for r in rows])
    conn.commit()
    conn.close()


def scorer_run(root: Path, role: str, *, status="complete", start="2026-11-06T07:00:00Z",
               days=7, judged=12, matched=11, members=(TEAM[1],)) -> Path:
    """A fresh-score run folder as ``fresh_score.sh`` leaves it: per role ``result.json``
    and the run's replay gate counts (``autopilot-gate.json``, held-out split)."""
    run = root / "postgres-gen11-until-2026-11-12"
    slug = role.replace(":", "_").replace("@", "_").replace(".", "_")
    (run / slug).mkdir(parents=True, exist_ok=True)
    (run / slug / "result.json").write_text(json.dumps({
        "schema": "plx-autopilot-replay/v1", "role": role, "status": status,
        "window": [start, "2026-11-12T07:00:00Z"], "data_end": "2026-11-15T07:00:00Z",
        "days_done": days, "splits": {},
        "workflows": {FLOW: {"judged": judged + 5, "matched": matched, "prepared": 20}}}))
    gate = run / autopilot_engine.GATE_FILE
    doc = json.loads(gate.read_text()) if gate.exists() else {"schema": autopilot_engine.GATE_SCHEMA,
                                                              "roles": {}}
    doc["roles"][role] = {"members": list(members),
                          "workflows": {FLOW: {"judged": judged, "matched": matched}}}
    gate.write_text(json.dumps(doc))
    return run


class TrustAndDraft(unittest.TestCase):
    def setUp(self) -> None:
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = root = Path(tmp.name)
        self.state = root / "autopilot-write"
        self.state.mkdir()
        path = root / "queue" / ap.QUEUE_FILE
        q = ap.Queue(path)
        with q.conn:
            q.add_item({**queued("ap_secret_item", TEAM[1]), "title": "PO P-77 secret title"})
        q.close()
        (path.parent / autopilot_engine.GATE_FILE).write_text(json.dumps({"schema": autopilot_engine.GATE_SCHEMA, "roles": {
            ROLE: {"members": [TEAM[1]], "workflows": {FLOW: {"judged": 33, "matched": 29}}},
            "receivables": {"members": [OTHER[1]],
                            "workflows": {"ar_collections": {"judged": 20, "matched": 15}}}}}))
        draft = root / "draft.json"
        draft.write_text(json.dumps({"schema": autopilot_engine.DRAFT_SCHEMA,
                                     "people": {TEAM[0]: [FLOW, "teams_chat"]}}))
        guard = PeopleExclusion(["99999999-9999-4999-8999-999999999999"])
        guard.attach_directory([(o, a, []) for a, o in (OWNER, TEAM, OTHER)])
        b = self.backend = MockBackend()
        b.writes_environ = {autopilot_engine.DRAFT_ENV: str(draft)}
        b.autopilot_queue = path
        b.autopilot_write_state = self.state
        b.autopilot_grant = (lambda aud: True, frozenset(), lambda hs: {h: None for h in hs})
        b.autopilot_owner = lambda reader: reader.session.subject_oid == OWNER[1]
        b._is_owner = lambda reader: reader.session.subject_oid == OWNER[1]
        b.autopilot_guard = guard
        b.autopilot_adapters = {}
        b.state_dir = root / "state"
        ledger(b.state_dir / "host" / "host.sqlite",
               [("bc", "2026-11-11T18:00:00Z"), ("mail", "2026-11-11T18:30:00Z"),
                ("sharepoint", "2026-11-11T17:00:00Z"),
                ("sharepoint_lists", "2026-11-11T12:00:00Z")])
        b.freshness = lambda *a, **k: m.Freshness(sources=[
            m.FreshnessSource(system="BC", as_of="2026-11-11T16:00:00Z", capture="complete"),
            m.FreshnessSource(system="Email", as_of="2026-11-07T06:45:00Z", stale=True,
                              capture="partial")])
        env = mock.patch.dict(os.environ, {"PLX_TEAM_VIEW_READERS": TEAM[0]})
        env.start()
        self.addCleanup(env.stop)
        for name in ("PLX_ACTIONS_LIVE", "PLX_ACTIONS_SENDERS", "PLX_WRITES_LIVE_SYSTEMS",
                     results_file.RESULTS_ENV):
            os.environ.pop(name, None)

    def client(self, who) -> TestClient:
        session = fixture_session("plx", ["staff:demo"], channel=CHANNEL_CONSOLE,
                                  subject_email=who[0], subject_oid=who[1])
        client = TestClient(create_app(self.backend, DevAuth(lambda: session, mode="mock"),
                                       secure_cookie=False), base_url="http://testserver")
        self.assertEqual(client.post("/api/auth/dev-login", json={}).status_code, 200)
        return client

    def test_only_the_owner_and_team_readers_read_it_and_no_record_leaks(self):
        self.assertEqual(self.client(OTHER).get("/api/trust").status_code, 404)
        for who in (OWNER, TEAM):
            got = self.client(who).get("/api/trust")
            self.assertEqual(got.status_code, 200, got.text)
            self.assertNotIn("ap_secret_item", got.text)
            self.assertNotIn("P-77", got.text)
        with mock.patch.dict(os.environ, {"PLX_TEAM_VIEW_READERS": ""}):
            self.assertEqual(self.client(TEAM).get("/api/trust").status_code, 404)
            self.assertEqual(self.client(OWNER).get("/api/trust").status_code, 200)

    def test_the_gate_words_come_from_the_write_rules(self):
        rules = aw.load_rules()
        line = "Autopilot sends and writes"
        page = self.client(TEAM).get("/api/trust").json()
        g = rules["gate"]
        self.assertEqual(page["autopilot_gate"], {"need_judged": int(g["min_judged"]),
                                                  "need_percent": float(g["precision"]) * 100})
        stricter = {**rules, "gate": {**g, "min_judged": 20, "precision": "0.95"}}
        with mock.patch.object(aw, "load_rules", return_value=stricter):
            page = self.client(TEAM).get("/api/trust").json()
        self.assertEqual(page["autopilot_gate"], {"need_judged": 20, "need_percent": 95.0})
        words = next(x["words"] for x in page["lines"] if x["words"].startswith(line))
        self.assertIn("after 20 judged held-out items at 95% or better", words)
        self.assertNotIn("approves", words)
        # API-020: kinds opened to person-approved writes skip the gate, and it says so
        self.backend.writes_environ = {**self.backend.writes_environ,
                                       aw.APPROVED_ENV: "bc_write,send_mail"}
        words = next(x["words"] for x in self.client(TEAM).get("/api/trust").json()["lines"]
                     if x["words"].startswith(line))
        self.assertIn("or for Business Central changes, mail when a person approves and "
                      "confirms", words)
        with mock.patch.object(aw, "load_rules", side_effect=aw.RulesInvalid("schema")):
            page = self.client(TEAM).get("/api/trust").json()
        self.assertIsNone(page["autopilot_gate"])
        words = next(x["words"] for x in page["lines"] if x["words"].startswith(line))
        self.assertIn("no workflow acts", words)

    def test_freshness_answers_alerts_and_switches(self):
        captured = datetime(2026, 11, 11, 18, tzinfo=timezone.utc)
        before = int((datetime.now(timezone.utc) - captured).total_seconds())
        page = self.client(OWNER).get("/api/trust").json()
        after = int((datetime.now(timezone.utc) - captured).total_seconds())
        fresh = {r["system"]: r for r in page["freshness"]}
        self.assertEqual((fresh["BC"]["captured_at"], fresh["BC"]["served_at"]),
                         ("2026-11-11T18:00:00Z", "2026-11-11T16:00:00Z"))
        # the lag is the newest capture's age now (AUD-16), never captured minus served
        self.assertGreaterEqual(fresh["BC"]["lag_seconds"], before)
        self.assertLessEqual(fresh["BC"]["lag_seconds"], after)
        self.assertTrue(fresh["Email"]["stale"])
        # a system is as fresh as its least fresh source: SharePoint's lists at 12:00
        self.assertEqual((fresh["File"]["captured_at"], fresh["File"]["served_at"]),
                         ("2026-11-11T12:00:00Z", None))
        # nothing served still has a lag: the capture's age now (6 h older than BC's)
        self.assertGreaterEqual(fresh["File"]["lag_seconds"], before + 6 * 3600)
        self.assertLessEqual(fresh["File"]["lag_seconds"], after + 6 * 3600)
        # no results file: no set, the page says held-out is not measured
        self.assertEqual(page["answers"], [])
        held = [x["words"] for x in page["lines"] if x["words"].startswith("Held-out")]
        self.assertEqual(len(held), 1)
        self.assertIn("not measured yet on this server. Its score on questions never used "
                      "for tuning shows here once a held-out run records it", held[0])
        # alert precision: correct never above judged; an unmeasured type has no numbers
        for a in page["alerts"]:
            if a["judged"] is None:
                self.assertIsNone(a["correct"])
                self.assertIsNone(a["percent"])
            elif a["correct"] is not None:
                self.assertLessEqual(a["correct"], a["judged"])
                self.assertAlmostEqual(a["correct"] * 100 / a["judged"], a["percent"], delta=0.6)
        # retired types (e.g. customer_order_slower_than_usual) are excluded from /api/trust
        self.assertNotIn("customer_order_slower_than_usual", {a["type"] for a in page["alerts"]})
        late_order = next(a for a in page["alerts"] if a["type"] == "customer_order_late")
        self.assertTrue(late_order["on"])
        self.assertGreaterEqual(late_order["percent"], 90.0)
        for a in page["alerts"]:
            if a["on"]:
                self.assertTrue(
                    ((a["judged"] or 0) >= 15 and (a["percent"] or 0) >= 90.0)
                    or ((a["judged"] or 0) >= 1 and (a["percent"] or 0) >= 100.0),
                    a,
                )
        late = next(a for a in page["alerts"] if a["type"] == "po_late")
        self.assertEqual((late["judged"], late["correct"], late["on"]), (15, 15, True))
        # every write switch off by default; read-only systems have none
        states = {s["system"]: s["state"] for s in page["switches"]}
        self.assertEqual(states["Email and Teams messages"], "off")
        self.assertEqual({states[k] for k in ("Business Central", "SharePoint", "Planner",
                                               "Calendar")}, {"off"})
        self.assertEqual(states["Mission Control"], "none")
        self.backend.writes_environ = {**self.backend.writes_environ,
                                       "PLX_ACTIONS_LIVE": "1",
                                       "PLX_ACTIONS_SENDERS": "a@plx.example",
                                       "PLX_WRITES_LIVE_SYSTEMS": "bc,unknown"}
        states = {s["system"]: s["state"] for s in
                  self.client(OWNER).get("/api/trust").json()["switches"]}
        self.assertEqual((states["Email and Teams messages"], states["Business Central"],
                          states["Planner"]), ("on", "on", "off"))

    def test_every_source_admin_checks_has_one_verdict_on_trust(self):
        """#31: Trust listed 6 systems while Admin checks Sage, FileMaker, Calendar and
        Planner too. Each carried system gets a row with Admin's own age and bound
        (``ops_health.source_checks``): fresh is up to date, past the bound is behind, and a
        fresh Sage is still behind while the Portal data it comes in with is."""
        from datetime import timedelta
        from operating import ops_health
        now = datetime.now(timezone.utc)
        iso = lambda d: (now - d).strftime("%Y-%m-%dT%H:%M:%SZ")
        state = self.backend.state_dir
        (state / "host" / "host.sqlite").unlink()
        ledger(state / "host" / "host.sqlite",
               [("portal", iso(timedelta(minutes=5))), ("meetings", iso(timedelta(minutes=5)))])
        mirror = state / ops_health.MIRROR_PATH
        mirror.parent.mkdir(parents=True)
        conn = sqlite3.connect(mirror)
        conn.execute("CREATE TABLE relation_state (relation TEXT, last_refresh_at TEXT)")
        conn.executemany("INSERT INTO relation_state VALUES (?, ?)",
                         [("sage.ar_customer", iso(timedelta(minutes=20))),
                          ("public.app_customer", iso(timedelta(minutes=1)))])
        conn.commit(); conn.close()
        from integrations import capture_meetings
        store = state / capture_meetings.STORE_DIR / capture_meetings.DB_FILE
        store.parent.mkdir(parents=True)
        conn = sqlite3.connect(store)
        conn.execute("CREATE TABLE runs (kind TEXT, state TEXT, finished_at TEXT)")
        conn.executemany("INSERT INTO runs VALUES (?, ?, ?)",
                         [("calendar_event", "complete", iso(timedelta(minutes=30))),
                          ("planner_tasks", "complete", iso(timedelta(days=3))),
                          ("planner_tasks", "failed", iso(timedelta(minutes=2)))])
        conn.commit(); conn.close()
        self.backend.freshness = lambda *a, **k: m.Freshness(sources=[
            m.FreshnessSource(system="Portal", as_of=iso(timedelta(minutes=5)),
                              capture="complete")])
        fresh = {r["system"]: r for r in self.client(OWNER).get("/api/trust").json()["freshness"]}
        self.assertEqual(set(fresh), {"Portal", "Sage", "Calendar", "Planner"})
        self.assertFalse(fresh["Sage"]["stale"])
        self.assertAlmostEqual(fresh["Sage"]["lag_seconds"], 20 * 60, delta=90)
        self.assertTrue(fresh["Sage"]["state_words"].startswith("Up to date"))
        self.assertFalse(fresh["Calendar"]["stale"])
        # Planner's last complete run is 3 days old (a newer failed one does not count)
        self.assertTrue(fresh["Planner"]["stale"])
        self.assertTrue(fresh["Planner"]["state_words"].startswith("Behind: not read for over"))
        # FileMaker holds no relation in the mirror: no row (Admin has no check either)
        self.assertNotIn("FileMaker", fresh)
        # the carrier behind: Sage is behind with it, said so
        self.backend.freshness = lambda *a, **k: m.Freshness(sources=[
            m.FreshnessSource(system="Portal", as_of=iso(timedelta(days=2)), stale=True,
                              capture="complete")])
        fresh = {r["system"]: r for r in self.client(OWNER).get("/api/trust").json()["freshness"]}
        self.assertTrue(fresh["Portal"]["stale"])
        self.assertTrue(fresh["Sage"]["stale"])
        self.assertIn("Portal data", fresh["Sage"]["state_words"])

    def test_served_time_is_what_the_delta_read_and_applied_per_source(self):
        """11-17: "In the served data" showed each source's stalest relation stamp while
        every capture was served within one delta cycle; review 2dedd09881: a cycle-wide
        stamp still called a skipped source (mail without the people-exclusion guard)
        served and up to date, called a capture taken during discovery served, and never
        showed a capped catch-up. Served is now, per source, the scan start of the newest
        complete read Postgres applied (``ontology.store_meta`` ``delta_reads``); a skipped,
        capped or unsettled read is behind, with its reason in one sentence."""
        from ontology.delta import READS_KEY
        now = datetime.now(timezone.utc).replace(microsecond=0)
        at = lambda minutes: (now - timedelta(minutes=minutes)).isoformat().replace(
            "+00:00", "Z")
        path = self.backend.state_dir / "host" / "host.sqlite"
        path.unlink()
        ledger(path, [("bc", at(30)), ("mail", at(2)), ("teams", at(5)),
                      ("mc", at(3 * 24 * 60)),
                      ("sharepoint", at(20), "no_units_reported", at(15)),
                      ("sharepoint_lists", at(25)),
                      ("portal", at(40), "a_code_nobody_mapped", at(5))])
        done = lambda read, through=None: {"read_from": at(read), "state": "complete",
                                           "left": 0, "served_through": at(through or read)}
        base = {"bc": done(10), "teams": done(8), "sharepoint": done(10),
                "mission_control": done(10),
                # mail skipped this cycle: the last complete read is 9 hours old
                "graph_mail": {"read_from": at(8), "state": "skipped", "left": 0,
                               "reason": "people_exclusion_unavailable",
                               "served_through": at(9 * 60)},
                # a capped catch-up: 1,234 records left open for the next cycles
                "portal_api": {"read_from": at(8), "state": "capped", "left": 1234,
                               "served_through": at(50)}}
        pg = mock.patch("operating.pg.ontology_reader.pg_only", return_value=True)
        pg.start()
        self.addCleanup(pg.stop)

        def fresh(meta):
            with mock.patch("operating.pg.ontology_reader.store_meta",
                            side_effect=meta if callable(meta) else lambda keys: meta):
                page = self.client(OWNER).get("/api/trust").json()
            return {r["system"]: r for r in page["freshness"]}

        got = fresh({READS_KEY: json.dumps(base)})
        # captured before the scan began: all of it served, the ledger's own time
        self.assertEqual((got["BC"]["served_at"], got["BC"]["stale"]), (at(30), False))
        self.assertEqual(got["BC"]["state_words"], "Up to date: everything read is in the app.")
        # captured at 5 min, after Teams' scan began at 8 min (the discovery window: the
        # layer is named and applied later): served only up to the scan start, not behind
        self.assertEqual((got["Teams"]["served_at"], got["Teams"]["stale"]), (at(8), False))
        self.assertIn("within a few minutes", got["Teams"]["state_words"])
        # skipped: never "up to date", served up to its last complete read, why in words
        self.assertEqual((got["Email"]["served_at"], got["Email"]["stale"]), (at(540), True))
        self.assertEqual(got["Email"]["state_words"],
                         "Behind: the last update of the app's data did not read email: the "
                         "list of people whose mail is kept out could not be read, so no "
                         "mail was read.")
        # capped: behind, how many wait, served up to the last complete read
        self.assertEqual((got["Portal"]["served_at"], got["Portal"]["stale"]), (at(50), True))
        self.assertTrue(got["Portal"]["state_words"].startswith(
            "Behind: the app's data is catching up on the Portal; 1,234 changed records "
            "wait for the next updates."), got["Portal"]["state_words"])
        self.assertIn("failed: it stopped with an error.", got["Portal"]["state_words"])
        # a read past the system's bound is behind, and says so in words
        self.assertTrue(got["MC"]["stale"])
        self.assertTrue(got["MC"]["state_words"].startswith("Behind: not read for over"))
        # a failed read: the reason in plain words with both times, never the code;
        # the last good read is served, so not behind
        file = got["File"]
        self.assertEqual((file["capture"], file["stale"], file["captured_at"],
                          file["served_at"]), ("failed", False, at(25), at(25)))
        self.assertIn("The last read of SharePoint files, at ", file["state_words"])
        self.assertIn("failed: it finished without reporting anything it read. The last good "
                      "read was at ", file["state_words"])
        for row in got.values():
            self.assertNotIn("_", row["state_words"])
        # the newest complete read two hours old with newer captures: behind from it; a
        # read waiting on an earlier layer, one in a state not known here, and a source
        # no cycle read: behind, never up to date (fail closed)
        later = {**base, "teams": done(120),
                 "bc": {**done(10, 60), "state": "waiting"},
                 "sharepoint": {**done(10), "state": "exploded"}}
        later.pop("mission_control")
        got = fresh({READS_KEY: json.dumps(later)})
        self.assertEqual((got["Teams"]["served_at"], got["Teams"]["stale"]), (at(120), True))
        self.assertIn("Behind: records of Teams read since ", got["Teams"]["state_words"])
        self.assertEqual((got["BC"]["served_at"], got["BC"]["stale"]), (at(60), True))
        self.assertIn("waits for an earlier one", got["BC"]["state_words"])
        self.assertTrue(got["File"]["stale"])
        self.assertIn("cannot say how far it holds SharePoint files",
                      got["File"]["state_words"])
        self.assertEqual((got["MC"]["served_at"], got["MC"]["stale"]), (None, True))
        self.assertIn("no update of the app's data has read Mission Control yet",
                      got["MC"]["state_words"])
        # no record, an unreadable one, or Postgres down: never a guessed time; the
        # served projection's own stamps (the fixture's) as before
        for meta in ({}, None, {READS_KEY: "not json"}, {READS_KEY: "[1]"},
                     mock.Mock(side_effect=RuntimeError("pg down"))):
            got = fresh(meta)
            self.assertEqual(got["BC"]["served_at"], "2026-11-11T16:00:00Z", meta)
            self.assertTrue(got["Email"]["stale"])

    def test_answer_scores_come_from_the_results_file_and_a_tampered_entry_is_dropped(self):
        path = self.backend.state_dir / results_file.RELATIVE
        at = datetime(2026, 11, 10, 15, 0, tzinfo=timezone.utc)
        outcomes = {"runs": 40, "correct": 31, "answered": 36, "unscored": 0}
        results_file.record(path, "ask_general", "dev", outcomes, items=20,
                            evidence_label="live-captures", at=at)
        results_file.record(path, "ask_general", "held_out",
                            {**outcomes, "correct": 9, "answered": 10, "runs": 12}, items=12,
                            evidence_label="live-captures", at=at)
        results_file.record(path, "hard42", "dev", outcomes, items=20,
                            evidence_label="isolated-fixture", at=at)
        with self.assertRaises(ValueError):
            results_file.record(path, "x", "test", outcomes, items=1,
                                evidence_label="live-captures")
        with self.assertRaises(ValueError):
            results_file.record(path, "x", "dev", {**outcomes, "correct": 37}, items=1,
                                evidence_label="live-captures")
        doc = json.loads(path.read_text())
        doc["sets"]["hard42"]["dev"]["accuracy"] = "0.990"   # not what its counts say
        path.write_text(json.dumps(doc))
        sets = {s["name"]: s for s in self.client(TEAM).get("/api/trust").json()["answers"]}
        self.assertEqual(sorted(sets), ["ask_general"])
        dev, held = sets["ask_general"]["dev"], sets["ask_general"]["held_out"]
        self.assertEqual((dev["accuracy"], dev["coverage"], dev["runs"], dev["at"]),
                         (86.1, 90.0, 40, "2026-11-10T15:00:00Z"))
        self.assertEqual((held["accuracy"], held["items"]), (90.0, 12))

    def test_the_plaintext_meter_is_served_as_progress_and_a_bad_file_says_failed(self):
        from operating.crypto import plaintext_meter
        from operating.value import Value
        page = self.client(OWNER).get("/api/trust").json()
        self.assertEqual((page["plaintext"]["status"], page["plaintext"]["values"]), ("not_run", None))
        plaintext_meter.write(self.backend.state_dir, Value(
            {"plaintext_values": 12, "by_class": {"comms": 7, "identity": 5, "search": 0},
             "copies_by_host": {"box": 2, "s7d3d": 1}}, "partial", 12, "2026-12-10T05:00:00Z",
            "1 content column not counted.", plaintext_meter.SOURCE_JOB))
        got = self.client(TEAM).get("/api/trust").json()["plaintext"]
        self.assertEqual((got["status"], got["values"], got["target"], got["copies"]), ("partial", 12, 0, 3))
        self.assertEqual({c["data_class"]: c["values"] for c in got["by_class"]},
                         {"comms": 7, "identity": 5, "search": 0})
        (self.backend.state_dir / plaintext_meter.RELATIVE).write_text('{"value": 1, "status": "fine"}')
        got = self.client(OWNER).get("/api/trust").json()["plaintext"]
        self.assertEqual((got["status"], got["values"]), ("failed", None))

    def test_draft_rows_and_the_fresh_day_countdown(self):
        rules = aw.load_rules()
        # nothing admitted yet: no countdown, never a number
        rows = [w for w in self.client(OWNER).get("/api/autopilot").json()["workflows"]
                if w["role"] == ROLE]
        self.assertEqual({w["workflow"]: (w["draft"], w["countdown"]) for w in rows},
                         {FLOW: (True, None), "teams_chat": (True, None)})
        # the scorer's run: one role complete and fresh, one partial, one tuned-on window,
        # admitted into the write gate's own counts file (what the gate reads)
        run = scorer_run(self.root / "fresh", ROLE)
        scorer_run(self.root / "fresh", "receivables", status="partial", members=(OTHER[1],))
        scorer_run(self.root / "fresh", "owner", start="2026-10-26T07:00:00Z")
        out = aw.record_scores(run, self.state / aw.WRITE_GATE_FILE, rules)
        self.assertEqual(out, {"admitted": [ROLE], "refused": {
            "owner": "not_held_out", "receivables": "status:partial"}})
        team = self.client(TEAM).get("/api/autopilot").json()["workflows"]
        row = next(w for w in team if w["role"] == ROLE and w["workflow"] == FLOW)
        self.assertEqual((row["draft"], row["state"], row["dev"]["percent"]),
                         (True, "dry_run", 87.9))
        # the gate's counts (12 judged held-out), not result.json's whole-window 17
        self.assertEqual({k: row["countdown"][k] for k in (
            "judged", "matched", "need_judged", "need_percent", "percent", "passes",
            "data_end")},
            {"judged": 12, "matched": 11, "need_judged": 15, "need_percent": 90.0,
             "percent": 91.7, "passes": False, "data_end": "2026-11-15T07:00:00Z"})
        # a reader outside the role sees none of it
        self.assertEqual([w["role"] for w in self.client(OTHER).get("/api/autopilot")
                          .json()["workflows"]], ["receivables"])
        # the Trust page shows the same rows and says draft is live
        page = self.client(TEAM).get("/api/trust").json()
        self.assertIn(FLOW, {w["workflow"] for w in page["autopilot"] if w["draft"]})
        self.assertTrue(any(line["state"] == "live" and line["words"].startswith("Draft:")
                            for line in page["lines"]))
        # counts that do not add up are refused, the admitted entry kept
        bad = scorer_run(self.root / "bad", ROLE, judged=3, matched=4)
        self.assertEqual(aw.record_scores(bad, self.state / aw.WRITE_GATE_FILE, rules)
                         ["refused"], {ROLE: "counts"})
        self.assertEqual(aw.gate_counts(self.state, rules)[ROLE]["workflows"][FLOW]
                         ["matched"], 11)
        # the refusal shows beside the older counts it did not replace
        row = next(w for w in self.client(TEAM).get("/api/autopilot").json()["workflows"]
                   if w["role"] == ROLE and w["workflow"] == FLOW)
        self.assertEqual((row["countdown"]["matched"], row["countdown"]["run"],
                          row["countdown"]["refused"], row["countdown"]["refused_run"]),
                         (11, run.name, "counts", bad.name))
        # no judged score of the category: the replay counts alone pass nothing
        good = scorer_run(self.root / "m15", ROLE, judged=15, matched=15)
        aw.record_scores(good, self.state / aw.WRITE_GATE_FILE, rules)
        row = next(w for w in self.client(TEAM).get("/api/autopilot").json()["workflows"]
                   if w["role"] == ROLE and w["workflow"] == FLOW)
        self.assertEqual((row["countdown"]["passes"], row["countdown"].get("judged_score")),
                         (False, None))
        self.assertEqual(aw.WriteGate(self.state / aw.WRITE_GATE_FILE, rules).passing(), [])
        admit_judged(self.state, self.root, 15, 15, categories=("approvals",))
        # 15 judged at 14 passes on the countdown and the gate alike; 13 fails both
        for matched, passes in ((14, True), (13, False)):
            good = scorer_run(self.root / f"m{matched}", ROLE, judged=15, matched=matched)
            aw.record_scores(good, self.state / aw.WRITE_GATE_FILE, rules)
            row = next(w for w in self.client(TEAM).get("/api/autopilot").json()["workflows"]
                       if w["role"] == ROLE and w["workflow"] == FLOW)
            self.assertEqual(row["countdown"]["passes"], passes)
            self.assertIsNone(row["countdown"]["refused"])     # admitted: refusal cleared
            self.assertEqual((ROLE, FLOW) in aw.WriteGate(
                self.state / aw.WRITE_GATE_FILE, rules).passing(), passes)
            # admitting counts switched nothing to live: the owner's flag is still unset
            self.assertNotEqual(row["state"], "live")
        # unreadable write rules: the page still answers, says nothing is performed and
        # shows no countdown (review 81cfd5a948: it raised before)
        with mock.patch.object(aw, "load_rules", side_effect=aw.RulesInvalid("schema")):
            got = self.client(TEAM).get("/api/autopilot")
        self.assertEqual(got.status_code, 200, got.text)
        self.assertIn("nothing is performed", json.dumps(got.json()))
        self.assertTrue(all(w["countdown"] is None for w in got.json()["workflows"]))
        # an unreadable gate file: no countdown, and the gate passes nothing
        (self.state / aw.WRITE_GATE_FILE).write_text("{not json")
        row = next(w for w in self.client(TEAM).get("/api/autopilot").json()["workflows"]
                   if w["role"] == ROLE and w["workflow"] == FLOW)
        self.assertIsNone(row["countdown"])
    def test_the_scorer_admits_a_run_through_the_repo_script(self):
        """tools/autopilot_admit_scores.sh: the scorer's one admission step. A complete fresh
        run lands in the gate's counts; a run without its gate counts admits nothing."""
        import subprocess
        import sys
        script = Path(__file__).resolve().parents[2] / "tools" / "autopilot_admit_scores.sh"
        env = {"PATH": f"{Path(sys.executable).parent}:/usr/bin:/bin"}
        empty = self.root / "empty-run"
        empty.mkdir()
        got = subprocess.run(["bash", str(script), str(empty), str(self.state)], env=env,
                             capture_output=True, text=True, timeout=120)
        self.assertEqual(got.returncode, 2, got.stdout + got.stderr)
        self.assertFalse((self.state / aw.WRITE_GATE_FILE).exists())
        run = scorer_run(self.root / "fresh", ROLE)
        scorer_run(self.root / "fresh", "receivables", status="partial", members=(OTHER[1],))
        got = subprocess.run(["bash", str(script), str(run), str(self.state)], env=env,
                             capture_output=True, text=True, timeout=120)
        self.assertEqual(got.returncode, 0, got.stdout + got.stderr)
        self.assertEqual(json.loads(got.stdout)["admitted"], [ROLE])
        counts = aw.gate_counts(self.state, aw.load_rules())
        self.assertEqual(sorted(counts), [ROLE])
        self.assertEqual(json.loads((self.state / aw.WRITE_GATE_FILE).read_text())
                         ["refused"]["receivables"]["reason"], "status:partial")

    def test_a_draft_reply_with_live_send_on_needs_its_confirm(self):
        """Review 20dcbd014b: a Draft item (prepared for the drafted person before any gate
        passed) accepted while live send is on: a single accept answers a confirm token and
        sends nothing, a bulk accept is refused, someone else's confirm sends nothing, the
        owner's confirm sends once and a repeat never sends twice."""
        from operating import autopilot_write_adapters as wa

        class Sender:
            calls = 0

            def dispatch(self, kind, sender, payload):
                Sender.calls += 1
                return {"status": "sent", "http_status": 202, "missing": []}

        class FromMailbox(wa.MailAdapter):
            def request(self, action):
                return super().request({**action, "target": {"sender": TEAM[0]}})

        q = ap.Queue(self.backend.autopilot_queue)
        with q.conn:
            q.add_item({**queued("ap_draft", TEAM[1]), "autopilot": "approval_request",
                        "title": "Approval asked", "body": {
                            "label": "Approval asked",
                            "happened": {"event_type": "message.received",
                                         "object_type": "Email", "sender": OTHER[0],
                                         "subject": "Approve PO P-9?"},
                            "prepared": {"summary": "Approve PO P-9", "gaps": [], "draft": {
                                "channel": "email", "to": [{"address": OTHER[0]}],
                                "subject": "RE: Approve PO P-9", "body": "Approved."}}}})
        q.close()
        live = {"PLX_ACTIONS_LIVE": "1", "PLX_ACTIONS_SENDERS": TEAM[0],
                aw.APPROVED_ENV: "send_mail", aw.MASTER_ENV: "1"}
        self.backend.writes_environ = {**self.backend.writes_environ, **live}
        self.backend.autopilot_adapters = {
            "send_mail": FromMailbox(Sender(), environ=self.backend.writes_environ)}
        lee = self.client(TEAM)
        listed = {i["item_id"]: i for i in lee.get("/api/autopilot").json()["items"]}
        self.assertEqual((listed["ap_draft"]["workflow"], listed["ap_draft"]["live"],
                          listed["ap_draft"]["live_kinds"]),
                         (FLOW, True, ["send_mail"]))
        url = "/api/autopilot/items/ap_draft/decision"
        bulk = lee.post(url, json={"decision": "accept", "bulk": True})
        self.assertEqual((bulk.status_code, Sender.calls), (409, 0), bulk.text)
        first = lee.post(url, json={"decision": "accept"})
        self.assertEqual(first.status_code, 200, first.text)
        token = first.json()["confirm_token"]
        self.assertTrue(token)
        self.assertEqual((first.json()["state"], Sender.calls), ("waiting", 0))
        # the app owner holding the token is not the item's owner: nothing is sent
        other = self.client(OWNER).post(url, json={"decision": "accept",
                                                   "confirm_token": token})
        self.assertEqual((other.status_code, Sender.calls), (404, 0), other.text)
        done = lee.post(url, json={"decision": "accept", "confirm_token": token})
        self.assertEqual(done.status_code, 200, done.text)
        self.assertEqual((done.json()["decision"]["outcome"], Sender.calls), ("done", 1))
        lee.post(url, json={"decision": "accept", "confirm_token": token})
        self.assertEqual(Sender.calls, 1)


class Scorecard(unittest.TestCase):
    def setUp(self):
        self.now = datetime(2026, 11, 11, 15, 0, tzinfo=timezone.utc)
        self.guard = Guard()
        self.store = wl.WorkLog(None, guard=lambda: self.guard, clock=lambda: self.now)

    def reader(self, who):
        return type("R", (), {"key": f"plx:staff:{who}", "display_name": who.title(),
                              "email": f"{who}@plx.example",
                              "session": type("S", (), {"identities": frozenset(),
                                                        "subject_oid": None})()})()

    def put(self, who, verb, item, at):
        self.store.clock = lambda: at
        self.store.record(self.reader(who), kind="autopilot", verb=verb, title="t",
                          thread=f"autopilot:{item}", source="autopilot_queue", source_id=item)
        self.store.clock = lambda: self.now

    def test_per_eastern_day_own_items_once_per_verb_at_any_volume(self):
        late = datetime(2026, 11, 11, 3, 0, tzinfo=timezone.utc)   # 10 Nov in Eastern
        for n in (1, 10, 60):
            with self.subTest(n=n):
                self.store = wl.WorkLog(None, guard=lambda: self.guard, clock=lambda: self.now)
                for i in range(n):
                    self.put("ana", "prepared", f"a{i}", self.now)
                    self.put("ana", "prepared", f"a{i}", self.now)       # seen twice: once
                    self.put("ana", ("accepted", "edited", "rejected")[i % 3], f"a{i}", self.now)
                    self.put("sam", "prepared", f"s{i}", self.now)      # another reader's
                self.put("ana", "prepared", "old", late)
                days = wl.autopilot_days(self.store, reader="plx:staff:ana", days=3)
                self.assertEqual([d["day"] for d in days],
                                 ["2026-11-11", "2026-11-10", "2026-11-09"])
                today = days[0]
                self.assertEqual(today["prepared"], n)
                self.assertEqual(today["accepted"] + today["edited"] + today["rejected"], n)
                self.assertEqual((days[1]["prepared"], days[2]["prepared"]), (1, 0))
        self.guard = Guard(unavailable=True)
        self.assertIsNone(wl.autopilot_days(self.store, reader="plx:staff:ana"))

    def test_the_route_is_the_readers_own(self):
        from operator_api.tests.test_work_log import client_for
        backend = MockBackend()
        backend.work_log = self.store
        self.store.clock = lambda: datetime.now(timezone.utc)
        ana = client_for(backend, "staff:ana")
        self.put("plx:staff:ana".split(":")[-1], "prepared", "x1", datetime.now(timezone.utc))
        got = ana.get("/api/work-log/autopilot-days", params={"days": 2}).json()
        self.assertTrue(got["available"])
        self.assertEqual(len(got["days"]), 2)
        sam = client_for(backend, "staff:sam").get("/api/work-log/autopilot-days").json()
        self.assertEqual(sum(d["prepared"] for d in sam["days"]), 0)
        self.assertEqual(ana.get("/api/work-log/autopilot-days",
                                 params={"days": 61}).status_code, 422)
        self.guard = Guard(unavailable=True)
        self.assertEqual(ana.get("/api/work-log/autopilot-days").json(),
                         {"available": False, "days": []})


# downstream of the decision: cycles here are decided by the old rules, scripted
# (``autopilot_rules_model``); who decides is tested in ``test_autopilot_propose``
from operating.tests.autopilot_rules_model import rules_decide  # noqa: E402
setUpModule, tearDownModule = rules_decide()


if __name__ == "__main__":
    unittest.main()


from operating import proactive_engine as pe  # noqa: E402
from operating import workflows as wf  # noqa: E402
from operating.tests.test_autopilot import NOW, Fixture  # noqa: E402
from operating.tests.test_proactive_engine import OURS_OID  # noqa: E402
from operating.tests.test_proactive_threads import OURS, people  # noqa: E402


class DraftPrepares(Fixture):
    """The autopilot's own run into a queue people read (``autopilot.main``): with no
    workflow over its replay gate, live follow in Draft prepares the configured person's
    workflows and nothing else; with no draft for them nothing is prepared; a replay
    (a past window into the same shared queue) never drafts."""

    def run_into(self, name: str, draft: dict, command: str = "follow") -> int:
        import contextlib
        import io
        texts = ("Please send the COA for lot 9.", "Where is order SO-2? When will it ship?")
        ids = [self.message(70 + n, t) for n, t in enumerate(texts)]
        store = self.w.build(self.dir / f"{name}.sqlite")
        queue = self.dir / name / ap.QUEUE_FILE
        queue.parent.mkdir()
        conf = self.dir / f"{name}-draft.json"
        conf.write_text(json.dumps({"schema": autopilot_engine.DRAFT_SCHEMA, "people": draft}))
        out = io.StringIO()
        with contextlib.redirect_stdout(out), \
                mock.patch.dict(os.environ, {autopilot_engine.DRAFT_ENV: str(conf)}), \
                mock.patch.object(ap, "window_ids", return_value=ids), \
                mock.patch.object(ap, "layer_ids", return_value=(set(ids), [], 0)), \
                mock.patch.object(ap, "_utcnow", return_value=NOW), \
                mock.patch.object(pe, "_people", return_value=people()):
            code = ap.main([command, "--store", str(store), "--queue", str(queue)]
                           + (["--until", ap._iso(NOW)] if command == "replay" else []))
        self.assertEqual(code, 0, out.getvalue())
        q = ap.Queue(queue)
        try:
            rows = q.conn.execute("SELECT owner FROM items").fetchall()
        finally:
            q.close()
        self.assertTrue(all(r[0] == OURS_OID for r in rows), rows)
        summary = json.loads(out.getvalue()[out.getvalue().index("{"):])
        if command == "follow" and summary.get("status") != "off":
            # each live cycle logs what became of the prepared items (row 22): all waiting
            logged = summary["outcomes"]
            self.assertEqual((logged["items"], logged["waiting"]), (len(rows), len(rows)))
        return len(rows)

    def test_draft_prepares_only_the_configured_workflows(self):
        texts = ("Please send the COA for lot 9.", "Where is order SO-2? When will it ship?")
        flows = sorted({wf.of_item("customer_request", {"subject": "PO", "text": t,
                                                        "side": "customer"}) for t in texts}
                       - autopilot_engine.DRAFT_NEVER)
        self.assertTrue(flows)
        self.assertGreater(self.run_into("drafted", {OURS: flows}), 0)
        other = sorted(wf.names() - set(flows) - autopilot_engine.DRAFT_NEVER)[0]
        self.assertEqual(self.run_into("other", {OURS: [other]}), 0)
        self.assertEqual(self.run_into("nobody", {"nobody@plx.example": flows}), 0)
        # the same draft in a replay prepares nothing into the shared queue
        self.assertEqual(self.run_into("replayed", {OURS: flows}, "replay"), 0)


class FollowReadsTheLayers(Fixture):
    """Live follow (``autopilot.main follow``) takes in the delta layers only from a store
    that holds their records: on Postgres, whose content stamp is ``<digest>@<data
    version>``, each layer once it is applied (one not applied yet waits for a later
    cycle, never taken in unread); the SQLite generation file alone takes in none. Before
    11-13 follow compared the whole stamp with the delta's base and took in no layer on
    Postgres, ever (the live feed prepared nothing)."""

    def test_follow_takes_applied_layers_under_a_moving_stamp_and_none_from_the_file(self):
        import contextlib
        import io
        texts = ("Please send the COA for lot 9.", "Where is order SO-2? When will it ship?")
        ids = [self.message(90 + n, t) for n, t in enumerate(texts)]
        flows = sorted({wf.of_item("customer_request", {"subject": "PO", "text": t,
                                                        "side": "customer"}) for t in texts}
                       - autopilot_engine.DRAFT_NEVER)
        store = self.w.build(self.dir / "s.sqlite")
        with sqlite3.connect(store) as conn:
            digest = conn.execute("SELECT value FROM store_meta WHERE key = "
                                  "'content_digest'").fetchone()[0]
        delta = self.dir / "delta"
        delta.mkdir()
        layers: list[dict] = []
        for n, oid in enumerate(ids, 1):
            layer = delta / f"delta-{n}.sqlite"
            with sqlite3.connect(layer) as conn:
                conn.execute("CREATE TABLE delta_owned (object_id TEXT PRIMARY KEY)")
                conn.execute("INSERT INTO delta_owned VALUES (?)", (oid,))
            layers.insert(0, {"store": str(layer)})
        (delta / "CURRENT.json").write_text(json.dumps({
            "format": "plx-delta/v1", "base_digest": digest, "store": layers[0]["store"],
            "layers": layers}))
        conf = self.dir / "draft.json"
        conf.write_text(json.dumps({"schema": autopilot_engine.DRAFT_SCHEMA, "people": {OURS: flows}}))
        version, applied, seen = [100], set(), []
        real_meta = pe._Store.meta

        def stamped(st, key):
            value = real_meta(st, key)
            return f"{value}@{version[0]}" if key == "content_digest" else value

        def follow(queue: Path, reads_postgres: bool, *, now=NOW, window=()) -> dict:
            out = io.StringIO()
            with contextlib.redirect_stdout(out), \
                    mock.patch.dict(os.environ, {autopilot_engine.DRAFT_ENV: str(conf)}), \
                    mock.patch.object(ap, "_utcnow", return_value=now), \
                    mock.patch.object(ap, "window_ids", lambda _st, _r, since, until:
                                      seen.append((since, until)) or list(window)), \
                    mock.patch.object(pe, "_people", return_value=people()), \
                    mock.patch.object(pe._Store, "meta", stamped), \
                    mock.patch("operating.proactive_incremental._applied",
                               lambda _s: set(applied) if reads_postgres else None):
                code = ap.main(["follow", "--store", str(store), "--queue", str(queue)])
            self.assertEqual(code, 0, out.getvalue())
            return json.loads(out.getvalue())

        def events(queue: Path) -> int:
            q = ap.Queue(queue)
            try:
                return q.conn.execute("SELECT COUNT(*) FROM events").fetchone()[0]
            finally:
                q.close()
        pg = self.dir / "pg" / ap.QUEUE_FILE
        pg.parent.mkdir()
        applied.add("delta-1.sqlite")                 # delta-2 not in Postgres yet
        self.assertEqual(follow(pg, True)["layers_taken"], 1)
        self.assertEqual(events(pg), 1)
        version[0], applied = 101, applied | {"delta-2.sqlite"}
        self.assertEqual(follow(pg, True)["layers_taken"], 1)   # only the new one
        self.assertEqual(events(pg), 2)
        version[0] = 102
        self.assertEqual(follow(pg, True)["layers_taken"], 0)   # both kept, nothing new
        # a layer the pointer says is over the cap is taken in without being opened (its
        # file need not even be readable): the window feed covers its records
        big = {"store": str(delta / "delta-big.sqlite"), "owned": ap.FOLLOW_LAYER_CAP + 1}
        layers.insert(0, big)
        (delta / "CURRENT.json").write_text(json.dumps({
            "format": "plx-delta/v1", "base_digest": digest, "store": big["store"],
            "layers": layers}))
        applied.add("delta-big.sqlite")
        out = follow(pg, True)
        self.assertEqual((out["layers_taken"], out["read"]["layer_records_unread"],
                          out["read"]["layer_records"]), (1, ap.FOLLOW_LAYER_CAP + 1, 0))
        self.assertFalse((delta / "delta-big.sqlite").exists())
        # the cap is on the records one cycle reads: two layers that together pass it are
        # not both opened
        for n, size in ((3, ap.FOLLOW_LAYER_CAP - 1), (4, 2)):
            layer = delta / f"delta-{n}.sqlite"
            with sqlite3.connect(layer) as conn:
                conn.execute("CREATE TABLE delta_owned (object_id TEXT PRIMARY KEY)")
                conn.execute("INSERT INTO delta_owned VALUES (?)", (ids[0],))
            layers.insert(0, {"store": str(layer), "owned": size})
            applied.add(layer.name)
        (delta / "CURRENT.json").write_text(json.dumps({
            "format": "plx-delta/v1", "base_digest": digest, "store": layers[0]["store"],
            "layers": layers}))
        out = follow(pg, True)
        self.assertEqual((out["layers_taken"], out["read"]["layer_records_unread"]),
                         (2, ap.FOLLOW_LAYER_CAP - 1), out["read"])
        q = ap.Queue(pg)
        try:
            self.assertGreater(q.conn.execute("SELECT COUNT(*) FROM items").fetchone()[0], 0)
        finally:
            q.close()
        # the generation file alone holds none of the layers' records: none taken in
        sq = self.dir / "file" / ap.QUEUE_FILE
        sq.parent.mkdir()
        self.assertEqual(follow(sq, False)["layers_taken"], 0)
        self.assertEqual(events(sq), 0)
        # the window feed (what the replay gate scored): the horizon back, read again only
        # when the store changed (its stamp moved): versions 100, 101, 102 and the file's
        self.assertEqual(seen, [(ap._iso(NOW - ap.FOLLOW_HORIZON), ap._iso(NOW))] * 4)
        # a message older than the horizon is not prepared (a first cycle never fills
        # the queue with a week of answered mail)
        late = self.dir / "late" / ap.QUEUE_FILE
        late.parent.mkdir()
        out = follow(late, False, now=NOW + timedelta(days=4), window=ids)
        self.assertEqual((events(late), out["skipped"]["before_horizon"]), (0, 2), out)
        on_time = self.dir / "on-time" / ap.QUEUE_FILE
        on_time.parent.mkdir()
        follow(on_time, False, window=ids)
        self.assertEqual(events(on_time), 2)


class TrustReadsTheServedArea(unittest.TestCase):
    """11-13: warm Trust took 2.5-12.5 s, reading the whole autopilot area again on every
    visit. It reads the autopilot page's served copy; one served stale (the queue or a
    switch moved since) is shown while serving it reads it again off the request (11-21:
    the queue file moves every 10-40 s, so re-reading here made most visits 1.2-3.9 s)."""

    def build(self, served):
        from types import SimpleNamespace
        from operator_api import trust
        calls = []
        row = lambda name: SimpleNamespace(workflow=name)   # noqa: E731
        backend = SimpleNamespace(
            state_dir=None, freshness=lambda: m.Freshness(),
            autopilot_area=served if callable(served) else (
                lambda who: calls.append("served") or served),
            _area_read=lambda who: calls.append("fresh") or SimpleNamespace(
                workflows=[row("fresh")]))
        with mock.patch.object(trust, "lines", lambda *a: []), \
                mock.patch.object(trust.m, "TrustPage", lambda **k: k):
            page = trust.build(backend, object(), environ={})
        return [w.workflow for w in page["autopilot"]], calls

    def test_a_served_area_current_or_stale_is_shown_and_never_read_again_here(self):
        from types import SimpleNamespace
        current = SimpleNamespace(workflows=[SimpleNamespace(workflow="kept")],
                                  stale_since=None)
        self.assertEqual(self.build(current), (["kept"], ["served"]))
        stale = SimpleNamespace(workflows=[SimpleNamespace(workflow="kept")],
                                stale_since="2026-11-13T15:00:00Z")
        self.assertEqual(self.build(stale), (["kept"], ["served"]))

    def test_a_served_area_that_is_busy_is_read_here(self):
        def busy(who):
            raise TimeoutError("workbench_busy")
        self.assertEqual(self.build(busy), (["fresh"], ["fresh"]))
