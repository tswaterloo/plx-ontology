"""Meetings capture over an injected Graph transport (evidence: injected-transport).

No network and no credentials: an in-process fake Graph holds a small tenant (two staff,
one person on the exclusion list, an external organizer), their calendars, online meetings
with transcripts and Planner plans. Covers the boundary the capture must hold: GET only
through the closed grammar; the people guard fails closed before any request when the
exclusion list does not load; the excluded person's calendar, tasks, meetings and
transcripts are read and kept like anyone's (owner 2026-12-13: nothing kept out for the
exclusion or an undecided participant), their own calendar in their own unit (the unit the
people set keeps the owner's); an HR / payroll organizer of the deny list is still
withheld; incremental reads by change key and etag; a refused online-meeting read is a
blocked part naming its permission; a transcript naming an unlisted speaker is kept; every
event survives paging at N=1/10/60; and a reader the audience does not grant sees nothing.
"""

from __future__ import annotations

import argparse
from datetime import datetime, timedelta, timezone
import json
from unittest import mock
from pathlib import Path
import re
import tempfile
import unittest
from urllib.parse import parse_qs, unquote, urlencode, urlsplit

from integrations import capture_meetings as cm
from integrations import graph_read
from integrations.live_source_guard import LiveSourceAudience
from ontology.types import Actor

# The fixture's meetings sit two days before now (the live-check argv reads with the real
# clock and a 30-day window).
NOW = datetime.now(timezone.utc).replace(minute=0, second=0, microsecond=0)
A_ID, B_ID = "0000aaaa-0000-4000-8000-0000000000a1", "0000bbbb-0000-4000-8000-0000000000b1"
X_ID = "0e0e0e0e-0000-4000-8000-00000000e0e1"   # the excluded person
A, B, X = "ann.test@example-plx.com", "bob.test@example-plx.com", "xena.test@example-plx.com"
EXTERNAL = "guest@vendor-example.com"
GROUP = "0000cccc-0000-4000-8000-0000000000c1"
ENV = {"PLX_EXCLUDED_PEOPLE_OIDS": X_ID, "PLX_MEETINGS_TRANSCRIPTS_GRANTED": "1",
       "AZURE_TENANT_ID": "11111111-2222-3333-4444-555555555555",
       "AZURE_CLIENT_ID": "aaaaaaaa-bbbb-cccc-dddd-eeeeeeeeeeee",
       "AZURE_CLIENT_SECRET": "s3cr3t~AZURE~value~do-not-leak"}
CAPTURE = Actor("plx", frozenset({cm.CAPTURE_PRINCIPAL}), "restricted")
MEMBER = Actor("plx", frozenset({"staff:plan-member"}), "restricted")
WITHHELD = Actor("plx", frozenset({"staff:meetings-withheld"}), "restricted")


def audience() -> LiveSourceAudience:
    return LiveSourceAudience(
        {"mail:*": [cm.CAPTURE_PRINCIPAL], "teams:planner:*": [cm.CAPTURE_PRINCIPAL,
                                                               "staff:plan-member"]},
        tenant="plx", identities={"staff:plan-member": [f"group:{GROUP}"]})


def j(status, value):
    return status, {}, json.dumps(value).encode()


def who(address, name):
    return {"emailAddress": {"address": address, "name": name}}


def join_url(n):
    return f"https://teams.microsoft.com/l/meetup-join/19%3ameeting_M{n}%40thread.v2/0"


def user(oid, address, name):
    return {"id": oid, "mail": address, "userPrincipalName": address, "displayName": name,
            "proxyAddresses": [f"SMTP:{address}"], "userType": "Member", "department": "Ops"}


VTT = ("WEBVTT\n\n1\n00:00:01.000 --> 00:00:04.000\n<v Ann Test>Shipping PO PO100235 "
       "today.</v>\n\n00:00:05.000 --> 00:00:07.500\n<v Bob Test>Vendor Acme confirmed.</v>\n")


class FakeGraph:
    """A small tenant's directory, calendars, online meetings and Planner."""

    def __init__(self) -> None:
        self.users = {A_ID: user(A_ID, A, "Ann Test"), B_ID: user(B_ID, B, "Bob Test"),
                      X_ID: user(X_ID, X, "Xena Test")}
        self.events: dict[str, dict[str, dict]] = {A_ID: {}, B_ID: {}}
        self.meetings: dict[str, dict] = {}       # join url -> meeting
        self.transcripts: dict[str, list[dict]] = {}
        self.vtt: dict[str, str] = {}
        self.plans = {"PlanOne_000000000000000001": {"title": "Ops board", "group": GROUP}}
        self.tasks: dict[str, dict] = {}
        self.forbidden: list[str] = []
        self.calls: list[tuple[str, str]] = []
        # Microsoft 365 groups: id -> (member ids, plan ids); a server page cap; 429s owed
        self.groups: dict[str, tuple[list[str], list[str]]] = {}
        self.page_cap = 1000
        self.throttle: dict[str, int] = {}
        # The people guard's own groups listing (no $filter): None leaves it unanswered
        # (a failed listing), a list answers it complete.
        self.guard_groups: list[dict] | None = None
        past = NOW - timedelta(days=2)
        self.event(A_ID, "EvA1", organizer=(A, "Ann Test"), attendees=[(B, "Bob Test")],
                   start=past, online=1, organizer_flag=True, subject="Weekly PO review")
        self.event(A_ID, "EvA2", organizer=(X, "Xena Test"), attendees=[(A, "Ann Test")],
                   start=past, online=2, subject="excluded organizer")
        self.event(A_ID, "EvA3", organizer=(A, "Ann Test"), attendees=[(X, "Xena Test")],
                   start=past, online=3, subject="excluded attendee")
        self.event(A_ID, "EvA4", organizer=(A, "Ann Test"), attendees=[(B, "Bob Test")],
                   start=past,
                   online=4, sensitivity="private", subject="private matter")
        self.event(B_ID, "EvB1", organizer=(A, "Ann Test"), attendees=[(B, "Bob Test")],
                   start=past, online=1, subject="Weekly PO review")
        self.meeting(1, "MeetingOne", ["TranscriptOne"])
        self.meeting(3, "MeetingThree", ["TranscriptThree"])
        self.task("TaskAnn_00000000000000001", assignees=[A_ID], title="Chase PO100235")
        self.task("TaskXena_0000000000000001", assignees=[X_ID], title="excluded assignee")
        self.task("TaskMade_0000000000000001", assignees=[B_ID], creator=X_ID,
                  title="excluded creator")

    def event(self, box, eid, *, organizer, attendees, start, online=None, subject="",
              sensitivity="normal", organizer_flag=False, change="ck1"):
        self.events[box][eid] = {
            "id": eid, "iCalUId": f"ical-{eid if not online else online}", "changeKey": change,
            "subject": subject, "bodyPreview": f"body of {subject}",
            "body": {"contentType": "text", "content": f"body of {subject}"},
            "location": {"displayName": "Room 1"}, "webLink": "https://outlook.example/x",
            "organizer": who(*organizer),
            "attendees": [{**who(*a), "type": "required",
                           "status": {"response": "accepted"}} for a in attendees],
            "start": {"dateTime": start.strftime("%Y-%m-%dT%H:%M:%S.0000000"),
                      "timeZone": "UTC"},
            "end": {"dateTime": (start + timedelta(hours=1)).strftime(
                "%Y-%m-%dT%H:%M:%S.0000000"), "timeZone": "UTC"},
            "isAllDay": False, "isCancelled": False, "isOrganizer": organizer_flag,
            "isOnlineMeeting": bool(online), "sensitivity": sensitivity, "type": "singleInstance",
            "onlineMeeting": {"joinUrl": join_url(online)} if online else None,
            "onlineMeetingProvider": "teamsForBusiness" if online else "unknown",
            "createdDateTime": "2026-10-01T10:00:00Z",
            "lastModifiedDateTime": "2026-10-02T10:00:00Z"}

    def meeting(self, n, mid, transcripts):
        self.meetings[join_url(n)] = {"id": mid, "joinWebUrl": join_url(n)}
        held = (NOW - timedelta(days=2, minutes=-5)).isoformat()   # in the fixture meeting
        self.transcripts[mid] = [{"id": t, "createdDateTime": held, "endDateTime": held}
                                 for t in transcripts]
        for t in transcripts:
            self.vtt[t] = VTT

    def task(self, tid, *, assignees, title, creator=A_ID, etag='W/"1"'):
        self.tasks[tid] = {"id": tid, "planId": "PlanOne_000000000000000001",
                           "bucketId": "BucketOne_00000000000000001", "title": title,
                           "percentComplete": 50, "priority": 5,
                           "dueDateTime": "2026-11-10T00:00:00Z",
                           "createdDateTime": "2026-10-20T00:00:00Z",
                           "createdBy": {"user": {"id": creator}},
                           "assignments": {a: {} for a in assignees}, "@odata.etag": etag}

    def gets(self, pattern: str) -> list[str]:
        return [url for method, url in self.calls if method == "GET"
                and re.search(pattern, unquote(url))]

    def group_pass_gets(self, pattern: str) -> list[str]:
        """The planner group pass's group reads: not the people guard's own (unfiltered)
        groups listing, which the mailbox opens read once per run."""
        return [url for url in self.gets(pattern)
                if not re.search(r"/v1\.0/groups\?(?!.*\$filter)", unquote(url))]

    def _page(self, parts, items):
        query = {k: v[0] for k, v in parse_qs(parts.query).items()}
        top = min(int(query.get("$top", "1000")), self.page_cap)
        skip = int(query.get("$skip", "0"))
        page = {"value": items[skip:skip + top]}
        if skip + top < len(items):
            rest = {k: v for k, v in query.items() if k != "$skip"}
            page["@odata.nextLink"] = (f"https://graph.microsoft.com{parts.path}?"
                                       + urlencode({**rest, "$skip": skip + top}))
        return j(200, page)

    def __call__(self, method, url, headers, body, timeout, max_bytes):
        self.calls.append((method, url))
        parts = urlsplit(url)
        if parts.hostname == "login.microsoftonline.com":
            return j(200, {"access_token": "eyJ.TOKEN-do-not-leak.sig", "expires_in": 3599})
        assert method == "GET", method
        path = unquote(parts.path)
        query = {k: v[0] for k, v in parse_qs(parts.query).items()}
        if any(re.search(p, path) for p in self.forbidden):
            return j(403, {"error": {"code": "Forbidden"}})
        for pattern, owed in list(self.throttle.items()):
            if owed and re.search(pattern, path):
                self.throttle[pattern] = owed - 1
                return 429, {"Retry-After": "1"}, b'{"error": {"code": "TooManyRequests"}}'
        if path == "/v1.0/groups" and "$filter" not in query \
                and self.guard_groups is not None:
            return self._page(parts, self.guard_groups)
        if path == "/v1.0/groups":
            assert query["$filter"] == "groupTypes/any(c:c eq 'Unified')", query
            return self._page(parts, [{"id": g} for g in sorted(self.groups)])
        got = re.fullmatch(r"/v1\.0/groups/([^/]+)/(members|planner/plans)", path)
        if got and got[1] in self.groups:
            members, plans = self.groups[got[1]]
            if got[2] == "members":
                return self._page(parts, [{"id": m, **({"mail": self.users[m]["mail"]}
                                                       if m in self.users else {})}
                                          for m in members])
            return self._page(parts, [{"id": p} for p in plans])
        if path == "/v1.0/users":
            return self._page(parts, list(self.users.values()))
        found = re.fullmatch(r"/v1\.0/users/([^/]+)(/.*)?", path)
        if found:
            ref, rest = found[1].lower(), found[2] or ""
            box = next((u for u in self.users.values() if ref in (u["id"], u["mail"])), None)
            if box is None:
                return j(404, {"error": {"code": "Request_ResourceNotFound"}})
            if not rest:
                return j(200, {k: box[k] for k in ("id", "mail", "userPrincipalName",
                                                   "proxyAddresses")})
            events = self.events.get(box["id"], {})
            if rest == "/calendarView":
                fields = query["$select"].split(",")
                # calendarView lists the events overlapping its window (ISO UTC text sorts
                # as time); the window's nextLink keeps it
                low, high = (query[k].rstrip("Z") for k in ("startDateTime", "endDateTime"))
                listed = [{k: e[k] for k in fields if k in e} for e in events.values()
                          if e["end"]["dateTime"][:19] > low and e["start"]["dateTime"][:19] < high]
                return self._page(parts, sorted(listed, key=lambda e: e["id"]))
            got = re.fullmatch(r"/events/([^/]+)", rest)
            if got and got[1] in events:
                fields = query["$select"].split(",")
                return j(200, {k: events[got[1]][k] for k in fields if k in events[got[1]]})
            if rest == "/onlineMeetings":
                url_given = re.fullmatch(r"JoinWebUrl eq '(.*)'", query["$filter"])[1]
                meeting = self.meetings.get(url_given.replace("''", "'"))
                return j(200, {"value": [meeting] if meeting else []})
            got = re.fullmatch(r"/onlineMeetings/([^/]+)/transcripts(/([^/]+)/content)?", rest)
            if got and got[2]:
                return 200, {"Content-Type": "text/vtt"}, self.vtt[got[3]].encode()
            if got:
                return j(200, {"value": self.transcripts.get(got[1], [])})
            if rest == "/planner/tasks":
                mine = [t for t in self.tasks.values() if box["id"] in t["assignments"]]
                return self._page(parts, mine)
            return j(404, {"error": {"code": "itemNotFound"}})
        got = re.fullmatch(r"/v1\.0/planner/plans/([^/]+)(/buckets|/tasks)?", path)
        if got and got[1] in self.plans:
            plan = self.plans[got[1]]
            if got[2] == "/buckets":
                return j(200, {"value": [{"id": "BucketOne_00000000000000001",
                                          "name": "Doing", "planId": got[1]}]})
            if got[2] == "/tasks":
                return self._page(parts, list(self.tasks.values()))
            return j(200, {"id": got[1], "title": plan["title"],
                           "container": {"containerId": plan["group"], "type": "group"}})
        got = re.fullmatch(r"/v1\.0/planner/tasks/([^/]+)/details", path)
        if got and got[1] in self.tasks:
            return j(200, {"id": got[1], "description": "Vendor Acme owes the CoA",
                           "checklist": {"a": {"title": "Call vendor", "isChecked": True}},
                           "references": {"https%3A//x": {"alias": "PO100235 sheet",
                                                          "type": "Excel"}}})
        return j(404, {"error": {"code": "itemNotFound"}})


def transcript_ids(case) -> set[str]:
    """The ids of the transcripts a test case's store holds."""
    return {v["row"]["id"] for v in case.rows(cm.TRANSCRIPT_KIND).values()}


def scope(**overrides) -> cm.MeetingsScope:
    return cm.MeetingsScope({"schema": cm.SCOPE_SCHEMA, "mailboxes": [A, B, X],
                             "page_size": 2, **overrides})


class MeetingsCaptureTest(unittest.TestCase):
    def setUp(self) -> None:
        self.tmp = tempfile.TemporaryDirectory()
        self.state = Path(self.tmp.name)
        self.graph = FakeGraph()
        self.store = cm.open_store(self.state, audience())
        self.addCleanup(self.store.close)
        self.addCleanup(self.tmp.cleanup)

    def capture(self, env=ENV, granted=True, **scope_overrides):
        api, transport = cm.build_api(env, sender=self.graph)
        capture = cm.MeetingsCapture(self.store, api, audience(), CAPTURE,
                                     transcripts_granted=granted, workers=2,
                                     clock=lambda: NOW)
        return capture.run(scope(**scope_overrides)), transport

    def test_transcripts_dormant_without_the_grant(self) -> None:
        # Until OnlineMeetingTranscript.Read.All is recorded as granted, no online-meeting
        # or transcript request is made; the calendar is still captured.
        report, _ = self.capture(granted=False)
        self.assertEqual(report["transcripts"]["status"], "dormant")
        self.assertEqual([u for m, u in self.graph.calls
                          if "onlineMeetings" in u or "transcripts" in u], [])
        self.assertTrue(self.rows(cm.EVENT_KIND))
        self.assertEqual(self.rows(cm.TRANSCRIPT_KIND), {})

    def test_meetings_held_from_earlier_runs_are_looked_up(self) -> None:
        # A run reading only the calendar, then one reading only transcripts (as an
        # incremental calendar read re-reads no unchanged event): the meetings held from
        # the first run are looked up, with the same guards (2026-11-08: no lookup ever
        # ran while 272 ended online meetings were held).
        self.capture(parts=["calendar"])
        self.assertEqual(self.graph.gets(r"onlineMeetings"), [])
        report, _ = self.capture(parts=["transcripts"])
        self.assertEqual(report["transcripts"]["status"], "complete",
                         report["transcripts"]["reasons"])
        self.assertTrue(self.graph.gets(r"onlineMeetings"))
        self.assertEqual(transcript_ids(self), {"TranscriptOne", "TranscriptThree"})
        # the excluded person's meetings are looked up like anyone's; a private event's never
        self.assertTrue(self.graph.gets(r"meeting_M2") and self.graph.gets(r"meeting_M3"))
        self.assertEqual(self.graph.gets(r"meeting_M4"), [])
        # without the grant the held meetings are not looked up either
        self.graph.calls.clear()
        report, _ = self.capture(granted=False, parts=["transcripts"])
        self.assertEqual(report["transcripts"]["status"], "dormant")
        self.assertEqual(self.graph.gets(r"onlineMeetings"), [])

    def test_held_meetings_stay_due_whoever_is_excluded_since(self) -> None:
        # The calendar read under a narrower exclusion, the transcripts under the current
        # one (owner 2026-12-13): a meeting an attendee was excluded from since is still
        # looked up and its transcript kept, the excluded person speaking in it included;
        # every mailbox owner on the list still gives its candidates (until 2026-12-14 the
        # first was never requested and the second gave none).
        narrower = {**ENV, "PLX_EXCLUDED_PEOPLE_OIDS": "0e0e0e0e-0000-4000-8000-00000000ffff"}
        self.capture(env=narrower, parts=["calendar"])
        self.graph.vtt["TranscriptThree"] = VTT.replace("Bob Test", "Xena Test")
        self.graph.calls.clear()
        report, _ = self.capture(parts=["transcripts"])   # X excluded now
        self.assertTrue(self.graph.gets(r"meeting_M3") and self.graph.gets(r"MeetingThree"))
        three = [v["row"] for p, v in self.rows(cm.TRANSCRIPT_KIND).items()
                 if p[2] == "TranscriptThree"]
        self.assertEqual([r["speakers"] for r in three], [["Ann Test", "Xena Test"]])
        self.assertEqual((report["counts"]["transcripts_withheld_excluded"],
                          report["counts"]["transcripts_recheck_withheld"]), (0, 0))
        # every mailbox owner on the list since the calendar read (a fresh store): their
        # meetings are still looked up and their transcripts kept
        self.setUp()
        self.capture(env=narrower, parts=["calendar"])
        self.graph.calls.clear()
        report, _ = self.capture(env={**ENV, "PLX_EXCLUDED_PEOPLE_OIDS":
                                      f"{X_ID},{A_ID},{B_ID}"}, parts=["transcripts"])
        self.assertTrue(self.graph.gets(r"onlineMeetings"))
        self.assertEqual(transcript_ids(self), {"TranscriptOne", "TranscriptThree"})
        self.assertEqual(report["counts"]["transcripts_withheld_excluded"], 0)

    def rows(self, kind):
        return {r.path: r.payload for unit in self.store.units(kind.name)
                for r in self.store.current_records(kind.name, unit)}

    def test_the_whole_body_is_kept_and_events_held_without_it_are_read_once_more(self):
        # Queue 1209 #4: bodyPreview stops at 255 characters (2,766 of 36,932 live events cut
        # there); the agenda past it is the body's. Events captured before bodies were
        # (no body_text) are read once more within the run's cap, then never again unchanged.
        agenda = "Agenda: " + " ".join(f"item {n} PO 45000{n:05d}" for n in range(60))
        self.graph.events[A_ID]["EvA1"]["body"] = {"contentType": "text", "content": agenda}
        self.graph.events[A_ID]["EvA1"]["bodyPreview"] = agenda[:255]
        real = cm.event_row

        def before_bodies(*args, **kwargs):   # a row as captured before bodies were
            row = real(*args, **kwargs)
            row.pop(cm.BODY_FIELD, None)
            return row
        with mock.patch.object(cm, "event_row", before_bodies):
            self.capture(parts=["calendar"])
        rows = {p[1]: v["row"] for p, v in self.rows(cm.EVENT_KIND).items()}
        self.assertNotIn(cm.BODY_FIELD, rows["EvA1"])
        self.graph.calls.clear()
        self.capture(parts=["calendar"])
        self.assertEqual(len(self.graph.gets(r"/events/EvA1")), 1)   # read once more
        rows = {p[1]: v["row"] for p, v in self.rows(cm.EVENT_KIND).items()}
        self.assertEqual(rows["EvA1"][cm.BODY_FIELD], agenda)   # whole, never cut
        self.assertGreater(len(agenda), 255)
        # private: never read for content, so no body either way
        self.assertIsNone(rows["EvA4"].get(cm.BODY_FIELD))
        self.assertEqual(self.graph.gets(r"/events/EvA4"), [])
        self.assertEqual(rows["EvA1"]["locations"], [])
        self.graph.calls.clear()
        self.capture(parts=["calendar"])
        self.assertEqual(self.graph.gets(r"/events/"), [])   # unchanged: not read again
        # the body is text the index reads (``project_meetings`` documents)
        from ontology import project_meetings
        self.assertIn(cm.BODY_FIELD, project_meetings._DOCUMENT_FIELDS[
            project_meetings.CALENDAR_EVENTS][1])

    def test_excluded_people_are_read_and_kept_like_anyone(self) -> None:
        # Owner 2026-12-13 (until 2026-12-14 all of this was refused before its request):
        # the excluded person's own calendar and task list are opened, events and tasks
        # naming them are read and kept, and their meetings looked up.
        self.graph.events[X_ID] = {}
        self.graph.event(X_ID, "EvX1", organizer=(X, "Xena Test"), attendees=[(B, "Bob Test")],
                         start=NOW - timedelta(days=1), subject="Xena's own meeting")
        report, _ = self.capture()
        self.assertEqual(report["status"], "complete", report["reasons"])
        counts = report["counts"]
        self.assertTrue(self.graph.gets(rf"/users/({X_ID}|{re.escape(X)})/calendarView"))
        self.assertTrue(self.graph.gets(rf"/users/({X_ID}|{re.escape(X)})/planner/tasks"))
        self.assertEqual((counts["mailboxes_excluded"], counts["mailboxes_open"]), (0, 3))
        self.assertEqual(len(self.graph.gets(r"/events/EvA[23]")), 2)
        self.assertTrue(self.graph.gets(r"meeting_M2") and self.graph.gets(r"meeting_M3"))
        self.assertEqual((counts["events_withheld"], counts["events_undecided"],
                          counts["tasks_withheld"]), (0, 0, 0))
        events = self.rows(cm.EVENT_KIND)
        self.assertEqual({p[1] for p in events}, {"EvA1", "EvA2", "EvA3", "EvA4", "EvB1", "EvX1"})
        rows = {p[1]: v["row"] for p, v in events.items()}
        self.assertEqual(rows["EvA2"]["organizer"]["address"], X)
        self.assertEqual([a["address"] for a in rows["EvA3"]["attendees"]], [X])
        # Their own calendar sits in their own unit: the unit the people set keeps the
        # owner's (``own_unit``), so it is not every full reader's.
        from integrations.people_exclusion import PeopleExclusion
        from operating.pg import people_excluded
        guard = PeopleExclusion.from_env(ENV)   # the people set's guard (not the capture's)
        own = [u for u in self.store.units(cm.EVENT_KIND.name) if X_ID in u]
        self.assertEqual(len(own), 1)
        self.assertEqual(people_excluded.own_unit_keys(own, guard), own)
        self.assertEqual(people_excluded.own_unit_keys(
            [u for u in self.store.units(cm.EVENT_KIND.name) if X_ID not in u], guard), [])
        # Planner: tasks assigned to or created by them are read for details and kept.
        self.assertEqual(len(self.graph.gets(r"/planner/tasks/Task(Xena|Made)[^/]*/details")), 2)
        self.assertEqual({p[1] for p in self.rows(cm.TASK_KIND)},
                         {"TaskAnn_00000000000000001", "TaskXena_0000000000000001",
                          "TaskMade_0000000000000001"})

    def test_task_without_details_is_not_read_for_them(self) -> None:
        self.graph.task("TaskBare_0000000000000001", assignees=[A_ID], title="no details")
        self.graph.tasks["TaskBare_0000000000000001"].update(
            hasDescription=False, checklistItemCount=0, referenceCount=0)
        self.capture(parts=["planner"])
        self.assertEqual(self.graph.gets(r"/planner/tasks/TaskBare"), [])
        rows = {p[1]: v["row"] for p, v in self.rows(cm.TASK_KIND).items()}
        self.assertEqual(rows["TaskBare_0000000000000001"]["title"], "no details")
        self.assertEqual(rows["TaskBare_0000000000000001"]["checklist"], [])

    def test_directory_mailboxes_include_the_excluded(self) -> None:
        report, _ = self.capture(mailboxes=[], all_mailboxes=True, parts=["calendar"])
        self.assertEqual(report["status"], "complete", report["reasons"])
        self.assertEqual((report["counts"]["mailboxes_open"],
                          report["counts"]["mailboxes_excluded"]), (3, 0))
        self.assertTrue(self.graph.gets(rf"/users/{X_ID}/calendarView"))

    def group_plans(self, *, directory_env=None, retry=None, out_of_time=lambda: False,
                    **scope_overrides):
        """A planner-only run finding plans through the tenant's groups."""
        api, transport = cm.build_api(ENV, sender=self.graph, retry=retry)
        directory, _ = (cm.build_api(directory_env, sender=self.graph, retry=retry)
                        if directory_env else (None, None))
        capture = cm.MeetingsCapture(self.store, api, audience(), CAPTURE, workers=4,
                                     clock=lambda: NOW, directory_api=directory)
        return capture.run(scope(**{"mailboxes": [], "all_mailboxes": True,
                                    "parts": ["planner"], "plan_groups": True,
                                    **scope_overrides}), out_of_time=out_of_time), transport

    def test_group_plans_found_whoever_their_members_and_unread_groups_skipped(self) -> None:
        self.graph.tasks.clear()          # no mailbox task names a plan: groups must
        two, three, four = ("PlanTwo_000000000000000001", "PlanThree_0000000000000001",
                            "PlanFour_00000000000000001")
        for plan in (two, three, four):
            self.graph.plans[plan] = {"title": plan, "group": GROUP}
        only_x, mixed, refused, empty = (f"0000dddd-0000-4000-8000-00000000000{i}"
                                         for i in range(4))
        self.graph.groups = {GROUP: ([A_ID, B_ID], ["PlanOne_000000000000000001"]),
                             only_x: ([X_ID], [two]),
                             mixed: ([X_ID, B_ID], [three]),
                             refused: ([A_ID], [four]),
                             empty: ([], [])}
        self.graph.forbidden = [rf"/groups/{refused}/members"]
        report, transport = self.group_plans()
        counts = report["counts"]
        # A group of only the excluded person, and one they share, are read like any
        # (until 2026-12-14 the first was skipped); one whose members cannot be read is not.
        self.assertEqual((counts["groups_listed"], counts["groups_excluded"],
                          counts["groups_unread"], counts["plans_from_groups"]), (5, 0, 1, 3))
        self.assertEqual(len(report["plans"]), 3)
        self.assertTrue(self.graph.gets(rf"/groups/{only_x}/planner"))
        self.assertTrue(self.graph.gets(r"/planner/plans/PlanTwo"))
        self.assertEqual(self.graph.gets(rf"/groups/{refused}/planner"), [])
        self.assertEqual(self.graph.gets(r"/planner/plans/PlanFour"), [])
        self.assertIn("blocked:missing_permission:GroupMember.Read.All", report["reasons"])
        # GET only (the token POST aside)
        self.assertEqual(transport.requests_sent - transport.gets_sent, 1)

    def test_group_listing_with_its_own_credentials_and_paging(self) -> None:
        directory_env = {**ENV, "PLX_MEETINGS_GRAPH_CREDENTIALS": "MICROSOFT_GRAPH",
                         "MICROSOFT_GRAPH_TENANT_ID": ENV["AZURE_TENANT_ID"],
                         "MICROSOFT_GRAPH_CLIENT_ID": "bbbbbbbb-bbbb-cccc-dddd-eeeeeeeeeeee",
                         "MICROSOFT_GRAPH_CLIENT_SECRET": "s3cr3t~GRAPH~value~do-not-leak"}
        for n in (1, 10, 60):
            with self.subTest(n=n):
                self.setUp()
                self.graph.tasks.clear()
                self.graph.page_cap = 7
                self.graph.groups = {f"0000eeee-0000-4000-8000-{i:012d}":
                                     ([A_ID, X_ID] if i % 2 else [X_ID], []) for i in range(n)}
                # one plan per mixed group; an excluded-only group has none (each is read)
                for i, g in enumerate(sorted(self.graph.groups)):
                    if i % 2:
                        plan = f"PlanG{i:03d}_" + "0" * 17
                        self.graph.groups[g][1].append(plan)
                        self.graph.plans[plan] = {"title": plan, "group": g}
                report, _ = self.group_plans(directory_env=directory_env,
                                             parts=["planner"], max_plans_per_run=500)
                c = report["counts"]
                self.assertEqual((c["groups_listed"], c["groups_excluded"],
                                  c["plans_from_groups"]), (n, 0, n // 2))
                self.assertEqual(len(self.graph.group_pass_gets(r"/v1\.0/groups\?")),
                                 -(-n // 7))
                self.assertNotIn("cap:group_listing", report["reasons"])
                tokens = [u for m, u in self.graph.calls if m == "POST"]
                self.assertEqual(len(tokens), 2)   # one token per application

    def test_deny_listed_people_skip_groups_and_withhold_tasks(self) -> None:
        hr_id, hr = "0000ffff-0000-4000-8000-0000000000f1", "hr.test@example-plx.com"
        self.graph.users[hr_id] = user(hr_id, hr, "Hana Test")
        only_hr, mixed = "0000dddd-0000-4000-8000-0000000000f1", GROUP
        self.graph.groups = {only_hr: ([hr_id], ["PlanTwo_000000000000000001"]),
                             mixed: ([A_ID, hr_id], ["PlanOne_000000000000000001"])}
        self.graph.plans["PlanTwo_000000000000000001"] = {"title": "HR", "group": only_hr}
        self.graph.tasks.clear()
        self.graph.task("TaskHrAssg_00000000000001", assignees=[hr_id], title="hr assignee")
        self.graph.task("TaskHrMade_00000000000001", assignees=[A_ID], creator=hr_id,
                        title="hr creator")
        self.graph.task("TaskHrDone_00000000000001", assignees=[A_ID], title="hr completer")
        self.graph.tasks["TaskHrDone_00000000000001"]["completedBy"] = {"user": {"id": hr_id}}
        self.graph.task("TaskAnn_00000000000000001", assignees=[A_ID], title="Chase PO100235")
        report, _ = self.group_plans()
        c = report["counts"]
        self.assertEqual((c["groups_excluded"], c["plans_from_groups"], c["tasks_denied"]),
                         (1, 1, 3))
        self.assertEqual(self.graph.gets(rf"/groups/{only_hr}/planner"), [])
        self.assertEqual(self.graph.gets(r"/planner/plans/PlanTwo"), [])
        self.assertEqual(self.graph.gets(r"/planner/tasks/TaskHr"), [])
        kept = {path[-1] for path in self.rows(cm.TASK_KIND)}
        self.assertEqual(kept, {"TaskAnn_00000000000000001"})

    def test_group_pass_stops_at_the_time_budget(self) -> None:
        self.graph.groups = {GROUP: ([A_ID], ["PlanOne_000000000000000001"])}
        report, _ = self.group_plans(out_of_time=lambda: True)
        self.assertIn(cm.TIME_BUDGET, report["reasons"])
        self.assertEqual(self.graph.group_pass_gets(r"/groups"), [])
        self.setUp()
        self.graph.groups = {GROUP: ([A_ID], ["PlanOne_000000000000000001"]),
                             "0000dddd-0000-4000-8000-000000000001": ([B_ID], [])}
        report, _ = self.group_plans(
            out_of_time=lambda: bool(self.graph.group_pass_gets(r"/v1\.0/groups\?")))
        self.assertIn(cm.TIME_BUDGET, report["reasons"])
        self.assertEqual(len(self.graph.group_pass_gets(r"/groups")), 1)   # the listing only
        self.assertEqual(report["counts"]["plans_from_groups"], 0)

    def test_throttled_group_reads_are_retried_not_dropped(self) -> None:
        self.graph.tasks.clear()
        self.graph.groups = {GROUP: ([A_ID, B_ID], ["PlanOne_000000000000000001"])}
        self.graph.throttle = {r"^/v1\.0/groups$": 1, r"/planner/plans$": 1}
        slept: list[float] = []
        report, _ = self.group_plans(retry=graph_read.BoundedBackoff(
            sleep=slept.append, jitter=lambda: 0.0, budget_seconds=60))
        self.assertEqual(report["counts"]["plans_from_groups"], 1)
        self.assertEqual(len(slept), 2)
        self.assertEqual(self.graph.throttle, {r"^/v1\.0/groups$": 0, r"/planner/plans$": 0})

    def test_rows_content_and_sensitive_events(self) -> None:
        self.capture()
        events = {p[1]: v["row"] for p, v in self.rows(cm.EVENT_KIND).items()}
        one = events["EvA1"]
        self.assertEqual(one["subject"], "Weekly PO review")
        self.assertEqual(one["start"], (NOW - timedelta(days=2)).strftime("%Y-%m-%dT%H:%M:%SZ"))
        self.assertEqual(one["attendees"][0]["address"], B)
        self.assertEqual(one["online_meeting"]["join_url"], join_url(1))
        # A private event is kept without content, and its content is never requested.
        self.assertEqual(events["EvA4"]["content"], "withheld_sensitivity")
        self.assertIsNone(events["EvA4"]["subject"])
        self.assertEqual((events["EvA4"]["attendees"], events["EvA4"]["categories"]), ([], []))
        self.assertEqual(self.graph.gets(r"/events/EvA4"), [])
        # ... nor is its online meeting looked up.
        self.assertEqual(self.graph.gets(r"meeting_M4"), [])
        # Listing reads identity fields only.
        for listing in self.graph.gets(r"/calendarView"):
            self.assertNotIn("subject", parse_qs(urlsplit(listing).query)["$select"][0])
        task = next(iter(self.rows(cm.TASK_KIND).values()))
        self.assertEqual(task["row"]["bucket_name"], "Doing")
        self.assertEqual(task["row"]["checklist"], [{"title": "Call vendor", "checked": True}])
        self.assertNotIn("https", json.dumps(task["row"]["references"]))
        self.assertIn(f"group:{GROUP}", task["meta"]["source_acl"]["identities"])

    def test_transcript_with_speakers_and_unknown_speaker_kept(self) -> None:
        report, _ = self.capture()
        transcripts = {v["row"]["id"]: v for v in self.rows(cm.TRANSCRIPT_KIND).values()}
        # MeetingOne once, though on two calendars; MeetingThree (the excluded attendee's)
        self.assertEqual(set(transcripts), {"TranscriptOne", "TranscriptThree"})
        row = transcripts["TranscriptOne"]["row"]
        self.assertEqual(row["speakers"], ["Ann Test", "Bob Test"])
        self.assertEqual(row["cues"][0], {"start": "00:00:01.000", "end": "00:00:04.000",
                                          "speaker": "Ann Test",
                                          "text": "Shipping PO PO100235 today."})
        self.assertIn("[00:00:01] Ann Test: Shipping PO PO100235", row["content_text"])
        # Checked once per join URL: a second run does not look it up again.
        before = len(self.graph.gets(r"/onlineMeetings$|/onlineMeetings\?"))
        self.capture()
        self.assertEqual(len(self.graph.gets(r"/onlineMeetings$|/onlineMeetings\?")), before)
        # A speaker the invitation did not list is kept with the rest (owner 2026-12-13;
        # until 2026-12-14 it withheld the transcript whole).
        fresh = FakeGraph()
        fresh.vtt["TranscriptOne"] = VTT + "\n00:00:09.000 --> 00:00:10.000\n<v Stranger>hi</v>\n"
        self.graph = fresh
        self.store.close()
        self.store = cm.open_store(Path(self.tmp.name) / "other", audience())
        report, _ = self.capture()
        self.assertNotIn("transcripts_withheld_unknown_speaker", report["counts"])
        rows = {v["row"]["id"]: v["row"] for v in self.rows(cm.TRANSCRIPT_KIND).values()}
        self.assertEqual(rows["TranscriptOne"]["speakers"], ["Ann Test", "Bob Test", "Stranger"])
        self.assertIn("Stranger: hi", rows["TranscriptOne"]["content_text"])

    def test_a_tenant_without_speaker_attribution_serves_the_cues_as_text(self) -> None:
        # 12-16 live: Graph refuses a transcript's WebVTT with 403 SpeakerAttributionNotAllowed
        # and serves the same cues, no voices, as transcript+text; read once more in that form
        class NoVoices(FakeGraph):
            def __call__(self, method, url, headers, body, timeout, max_bytes):
                if re.search(r"/transcripts/[^/]+/content$", unquote(urlsplit(url).path)):
                    self.calls.append((method, url))
                    accept = {k.lower(): v for k, v in headers.items()}.get("accept")
                    if accept != "application/vnd.microsoft.graph.transcript+text":
                        return j(403, {"error": {"code": "Forbidden", "innerError": {
                            "code": "SpeakerAttributionNotAllowed"}}})
                    return 200, {"Content-Type": "text/plain"}, (
                        "00:00:01.000 --> 00:00:04.000\nShipping PO PO100235 today.\n\n"
                        "00:00:05.000 --> 00:00:07.500\nVendor Acme confirmed.\n").encode()
                return super().__call__(method, url, headers, body, timeout, max_bytes)
        self.graph = NoVoices()
        report, _ = self.capture()
        rows = {v["row"]["id"]: v["row"] for v in self.rows(cm.TRANSCRIPT_KIND).values()}
        self.assertIn("TranscriptOne", rows)
        row = rows["TranscriptOne"]
        self.assertEqual(row["speakers"], [])
        self.assertEqual(row["cues"][0], {"start": "00:00:01.000", "end": "00:00:04.000",
                                          "speaker": None,
                                          "text": "Shipping PO PO100235 today."})
        self.assertFalse(any(r.startswith("blocked:") for r in report["reasons"]),
                         report["reasons"])

    def test_an_event_unread_before_a_pause_is_never_marked_missing_by_the_resume(
            self) -> None:
        # CAPTURE-002: the count of events whose content read failed is kept with the
        # run's cursor; the segment that resumes after a page cap finishes partial, so the
        # unread event keeps its held version instead of going missing
        class Failing(FakeGraph):
            fail = False

            def __call__(self, method, url, headers, body, timeout, max_bytes):
                if self.fail and unquote(urlsplit(url).path).endswith("/events/EvA1"):
                    self.calls.append((method, url))
                    return j(404, {"error": {"code": "itemNotFound"}})
                return super().__call__(method, url, headers, body, timeout, max_bytes)
        self.graph = Failing()

        def held():
            return {p[1] for p in self.rows(cm.EVENT_KIND)}
        self.capture(parts=["calendar"])
        self.assertIn("EvA1", held())
        self.graph.events[A_ID]["EvA1"]["changeKey"] = "ck2"
        self.graph.fail = True
        report, _ = self.capture(parts=["calendar"], max_pages_per_mailbox=1)
        self.assertIn("cap:page_cap", report["reasons"])
        report, _ = self.capture(parts=["calendar"])          # resumes after page one
        self.assertIn("event_content_unread", report["reasons"])
        self.assertIn("EvA1", held())                        # never marked missing
        self.graph.fail = False
        report, _ = self.capture(parts=["calendar"])          # a fresh run reads it
        self.assertEqual(report["status"], "complete", report["reasons"])
        self.assertIn("EvA1", held())
        self.assertEqual({r.path[1]: r.source_version for r in self.store.current_records(
            cm.EVENT_KIND.name, cm.EVENT_KIND.unit((A_ID, "x")))}["EvA1"], "ck2")

    def test_a_transcript_whose_read_fails_leaves_its_meeting_due(self) -> None:
        # CAPTURE-001: a meeting is marked checked only when its reads answered; a failed
        # transcript read is asked again by the next run, which then holds it
        class Failing(FakeGraph):
            fail = True

            def __call__(self, method, url, headers, body, timeout, max_bytes):
                if self.fail and re.search(r"/transcripts/[^/]+/content$",
                                           unquote(urlsplit(url).path)):
                    self.calls.append((method, url))
                    return j(404, {"error": {"code": "itemNotFound"}})
                return super().__call__(method, url, headers, body, timeout, max_bytes)
        self.graph = Failing()
        report, _ = self.capture()
        self.assertEqual(report["transcripts"]["status"], "incomplete")
        self.assertEqual(self.rows(cm.TRANSCRIPT_KIND), {})
        looked = len(self.graph.gets(r"/onlineMeetings$|/onlineMeetings\?"))
        self.graph.fail = False
        report, _ = self.capture()
        self.assertEqual(report["transcripts"]["status"], "complete",
                         report["transcripts"]["reasons"])
        self.assertGreater(len(self.graph.gets(r"/onlineMeetings$|/onlineMeetings\?")), looked)
        self.assertEqual(transcript_ids(self), {"TranscriptOne", "TranscriptThree"})
        # now checked: the third run asks nothing again
        looked = len(self.graph.gets(r"/onlineMeetings$|/onlineMeetings\?"))
        self.capture()
        self.assertEqual(len(self.graph.gets(r"/onlineMeetings$|/onlineMeetings\?")), looked)

    def test_series_transcripts_match_their_own_occurrence_and_later_ones_are_read(
            self) -> None:
        # A weekly series: one join URL, two occurrences 9 and 2 days ago, each with its
        # own attendees; a third transcript appears after a later occurrence ends.
        for eid, days, attendee in (("EvS1", 9, (B, "Bob Test")), ("EvS2", 2, None)):
            self.graph.event(A_ID, eid, organizer=(A, "Ann Test"),
                             attendees=[attendee] if attendee else [],
                             start=NOW - timedelta(days=days), online=7, organizer_flag=True,
                             subject=f"Standup {days}")
            self.graph.events[A_ID][eid]["type"] = "occurrence"
            self.graph.events[A_ID][eid]["iCalUId"] = f"ical-{eid}"
        self.graph.meeting(7, "MeetingSeven", ["TrWeek1", "TrWeek2"])
        listed = self.graph.transcripts["MeetingSeven"]
        listed[0]["createdDateTime"] = (NOW - timedelta(days=9, minutes=-5)).isoformat()
        listed[1]["createdDateTime"] = (NOW - timedelta(days=2, minutes=-5)).isoformat()
        self.graph.vtt["TrWeek2"] = VTT.split("\n\n00:00:05")[0] + "\n"   # Ann only
        self.capture()
        rows = {r["row"]["id"]: r for r in self.rows(cm.TRANSCRIPT_KIND).values()
                if r["row"]["meeting_id"] == "MeetingSeven"}
        self.assertEqual({t: rows[t]["row"]["subject"] for t in rows},
                         {"TrWeek1": "Standup 9", "TrWeek2": "Standup 2"})
        # access follows the occurrence: Bob attended week 1 only
        self.assertIn(B, rows["TrWeek1"]["meta"]["source_acl"]["identities"])
        self.assertNotIn(B, rows["TrWeek2"]["meta"]["source_acl"]["identities"])
        # A later occurrence ends: the join URL is due again and only the new one is read.
        later = NOW + timedelta(days=5)
        self.graph.event(A_ID, "EvS3", organizer=(A, "Ann Test"), attendees=[],
                         start=later - timedelta(hours=2), online=7, organizer_flag=True,
                         subject="Standup next")
        self.graph.events[A_ID]["EvS3"]["iCalUId"] = "ical-EvS3"
        listed.append({"id": "TrWeek3", "createdDateTime": (later - timedelta(hours=2))
                       .isoformat(), "endDateTime": later.isoformat()})
        self.graph.vtt["TrWeek3"] = self.graph.vtt["TrWeek2"]
        api, _ = cm.build_api(ENV, sender=self.graph)
        cm.MeetingsCapture(self.store, api, audience(), CAPTURE, transcripts_granted=True, clock=lambda: later
                           ).run(scope(window_days_back=30))
        rows = {r["row"]["id"]: r["row"] for r in self.rows(cm.TRANSCRIPT_KIND).values()}
        self.assertEqual(rows["TrWeek3"]["subject"], "Standup next")
        self.assertEqual(len(self.graph.gets(r"/transcripts/TrWeek1/content")), 1)
        # a transcript no cleared occurrence holds is withheld whole
        listed.append({"id": "TrOrphan", "createdDateTime": (NOW - timedelta(days=20))
                       .isoformat()})
        cm.MeetingsCapture(self.store, api, audience(), CAPTURE, transcripts_granted=True,
                           clock=lambda: later + timedelta(days=2)).run(
            scope(window_days_back=30))
        self.assertNotIn("TrOrphan", {p[2] for p in self.rows(cm.TRANSCRIPT_KIND)})

    def test_events_the_window_moved_past_stay_current_and_deleted_ones_go_missing(
            self) -> None:
        # 11-21: a rolling 365-day window marked every event that aged out of it missing,
        # so served meeting history lost a day per day. An event held wholly outside the
        # window stays current as held; one the source dropped inside the window still goes
        # missing; one naming a person excluded since then is kept (owner 2026-12-13); a window widened
        # again lists the source's own events back (their missing mark cleared).
        old = NOW - timedelta(days=400)
        self.graph.event(A_ID, "EvOld", organizer=(A, "Ann Test"), attendees=[(B, "Bob Test")],
                         start=old, subject="Last year's supplier review")
        self.graph.event(A_ID, "EvOldX", organizer=(A, "Ann Test"),
                         attendees=[(X, "Xena Test")], start=old, subject="excluded later")
        self.graph.event(A_ID, "EvOldGone", organizer=(A, "Ann Test"),
                         attendees=[(B, "Bob Test")], start=old, subject="aged out, gone")
        self.graph.event(A_ID, "EvMoved", organizer=(A, "Ann Test"),
                         attendees=[(B, "Bob Test")], start=old, subject="moved to this week")
        future = NOW + timedelta(days=60)
        self.graph.event(A_ID, "EvAhead", organizer=(A, "Ann Test"),
                         attendees=[(B, "Bob Test")], start=future, subject="next quarter")

        def held():
            return {p[1]: v["row"] for p, v in self.rows(cm.EVENT_KIND).items()}
        # read first while Xena was not excluded yet
        narrower = {**ENV, "PLX_EXCLUDED_PEOPLE_OIDS": "0e0e0e0e-0000-4000-8000-00000000ffff"}
        report, _ = self.capture(env=narrower, parts=["calendar"], window_days_back=500)
        self.assertEqual({m["status"] for m in report["mailboxes"]}, {"complete"}, report)
        self.assertTrue({"EvOld", "EvOldX", "EvOldGone", "EvAhead", "EvA1"} <= set(held()))
        first = held()
        # now: the default window (365 back) no longer lists the 400-day-old events, a
        # 30-day look-ahead no longer lists EvAhead, EvA1 and EvOldGone are deleted at the
        # source, and Xena (EvOldX's guest) is excluded
        del self.graph.events[A_ID]["EvA1"], self.graph.events[A_ID]["EvOldGone"]
        # EvMoved is rescheduled into the window: the source's new version wins over the
        # held old one
        self.graph.event(A_ID, "EvMoved", organizer=(A, "Ann Test"),
                         attendees=[(B, "Bob Test")], start=NOW - timedelta(days=3),
                         subject="moved to this week", change="ck2")
        reads = len(self.graph.gets(r"/events/")) + 1
        report, _ = self.capture(parts=["calendar"], window_days_ahead=30)
        self.assertEqual({m["status"] for m in report["mailboxes"]}, {"complete"}, report)
        now = held()
        self.assertEqual(now["EvOld"], first["EvOld"])            # kept, content as held
        self.assertEqual(now["EvAhead"], first["EvAhead"])
        self.assertEqual(now["EvMoved"]["change_key"], "ck2")
        self.assertNotIn("EvA1", now)                               # deleted in the window
        self.assertEqual(now["EvOldX"], first["EvOldX"])   # names a person excluded now: kept
        self.assertIn("EvOldGone", now)    # outside the window nothing tells it is gone
        self.assertEqual(report["counts"]["events_kept_outside_window"], 4)
        self.assertEqual(len(self.graph.gets(r"/events/")), reads)   # no content re-read
        # a kept event carries its mailbox's current ACL (as one the window lists does)
        metas = {p[1]: v["meta"] for p, v in self.rows(cm.EVENT_KIND).items()}
        self.assertEqual(metas["EvOld"]["source_acl"], metas["EvA4"]["source_acl"])
        # the window widened again lists the source's own old events: EvOldGone is gone
        # there, so it goes missing now; EvOldX stays as the source holds it
        report, _ = self.capture(env=narrower, parts=["calendar"], window_days_back=500)
        self.assertEqual({m["status"] for m in report["mailboxes"]}, {"complete"}, report)
        self.assertNotIn("EvOldGone", held())
        self.assertEqual(held()["EvOldX"], first["EvOldX"])
        self.assertEqual(held()["EvOld"], first["EvOld"])

    def test_hr_organizer_is_withheld(self) -> None:
        self.graph.event(A_ID, "EvHr", organizer=("payroll@example-plx.com", "Payroll"),
                         attendees=[(A, "Ann Test")], start=NOW - timedelta(days=1),
                         subject="pay review")
        report, _ = self.capture(parts=["calendar"])
        # This fake answers no people-guard groups listing, so payroll@ (an address no
        # listed user holds, in a tenant domain) may be a distribution list: undecided by
        # the people guard, which since 2026-12-14 withholds nothing for that; the HR deny
        # list still withholds it.
        self.assertEqual((report["counts"]["events_undecided"],
                          report["counts"]["events_denied"]), (0, 1))
        self.assertEqual(self.graph.gets(r"/events/EvHr"), [])
        self.assertNotIn("EvHr", {p[1] for p in self.rows(cm.EVENT_KIND)})
        # With a complete groups listing (payroll@ is no list) the HR deny list decides it.
        self.setUp()
        self.graph.guard_groups = []
        self.graph.event(A_ID, "EvHr", organizer=("payroll@example-plx.com", "Payroll"),
                         attendees=[(A, "Ann Test")], start=NOW - timedelta(days=1),
                         subject="pay review")
        report, _ = self.capture(parts=["calendar"])
        self.assertEqual((report["counts"]["events_undecided"],
                          report["counts"]["events_denied"]), (0, 1))
        self.assertEqual(self.graph.gets(r"/events/EvHr"), [])
        self.assertNotIn("EvHr", {p[1] for p in self.rows(cm.EVENT_KIND)})

    def test_refused_online_meetings_is_a_blocked_part(self) -> None:
        self.graph.forbidden = [r"/onlineMeetings$"]
        report, _ = self.capture()
        self.assertEqual(report["status"], "blocked")
        part = next(p for p in report["blocked_upstream"]
                    if p["part"] == "meetings.online_meetings")
        # the role alone does not open /onlineMeetings: the reason names the Teams
        # application access policy too (live 2026-11-18: both roles held, 403)
        self.assertEqual((part["http_status"], part["permission"]),
                         (403, "OnlineMeetings.Read.All:application_access_policy"))
        self.assertIn("blocked:missing_permission:OnlineMeetings.Read.All:"
                      "application_access_policy", report["transcripts"]["reasons"])
        # every organizer is asked once (the policy is granted per user or tenant-wide),
        # never once per meeting
        self.assertEqual(len(self.graph.gets(r"/onlineMeetings")), 2)
        self.assertEqual(part["organizers_refused"], 2)
        self.assertEqual(report["transcripts"]["grant"]["status"], "refused")
        self.assertEqual(len(self.rows(cm.EVENT_KIND)), 5)              # calendars still held
        self.assertEqual(self.rows(cm.TRANSCRIPT_KIND), {})

    def test_one_refused_organizer_never_stops_the_others(self) -> None:
        # 12-15: a Teams application access policy granted per user refuses (403) the
        # organizers it does not name; the run stopped at the first refusal, so the
        # organizers it does name were never asked and no transcript was ever kept
        self.graph.forbidden = [rf"/users/{X_ID}/onlineMeetings$"]
        report, _ = self.capture()
        self.assertEqual(transcript_ids(self), {"TranscriptOne", "TranscriptThree"})
        self.assertEqual(report["transcripts"]["status"], "incomplete")
        self.assertIn("refused:organizers:1", report["transcripts"]["reasons"])
        part = next(p for p in report["blocked_upstream"]
                    if p["part"] == "meetings.online_meetings")
        self.assertEqual(part["organizers_refused"], 1)
        self.assertEqual(report["counts"]["organizers_answered"], 1)
        # the grant as Teams answered it is kept, never assumed
        self.assertEqual(report["transcripts"]["grant"]["status"], "partial")
        self.assertEqual(json.loads(self.store.state(cm.TRANSCRIPT_GRANT))["status"], "partial")

    def test_scope_records_the_transcript_grant(self) -> None:
        # The ingest child gets no grant variable from the host's environment (2026-11-18:
        # 0 transcript lookups ever, the part dormant): the reviewed scope records it.
        report, _ = self.capture(granted=False, transcripts_granted=True)
        self.assertEqual(report["transcripts"]["status"], "complete",
                         report["transcripts"]["reasons"])
        self.assertTrue(self.graph.gets(r"onlineMeetings"))
        self.assertEqual(transcript_ids(self), {"TranscriptOne", "TranscriptThree"})
        self.assertEqual(self.graph.gets(r"meeting_M4"), [])   # private: never
        for bad in ("yes", 1, None, [True]):
            with self.assertRaises(cm.MeetingsCaptureError):
                scope(transcripts_granted=bad)
        # the shipped scope records the grant and stays valid
        shipped = cm.MeetingsScope.from_file(Path(cm.__file__).parent
                                             / "meetings_capture_scope.json")
        self.assertTrue(shipped.transcripts_granted)
        self.assertIn("transcripts", shipped.parts)

    def test_guard_unavailable_reads_nothing(self) -> None:
        env = {k: v for k, v in ENV.items() if k != "PLX_EXCLUDED_PEOPLE_OIDS"}
        self.graph.groups = {GROUP: ([A_ID], ["PlanOne_000000000000000001"])}
        report, transport = self.capture(env=env, all_mailboxes=True, plan_groups=True)
        self.assertEqual(report["status"], "blocked")
        self.assertEqual(report["blocked_upstream"][0]["part"], "meetings.people_exclusion")
        self.assertEqual([c for c in self.graph.calls if c[0] == "GET"], [])
        self.assertEqual(self.store.units(cm.EVENT_KIND.name), [])

    def test_incremental_reads_only_changed(self) -> None:
        self.capture()
        first = len(self.graph.gets(r"/events/"))
        self.capture()
        self.assertEqual(len(self.graph.gets(r"/events/")), first)
        self.graph.events[A_ID]["EvA1"]["changeKey"] = "ck2"
        self.graph.events[A_ID]["EvA1"]["subject"] = "Weekly PO review moved"
        self.graph.tasks["TaskAnn_00000000000000001"]["@odata.etag"] = 'W/"2"'
        details = len(self.graph.gets(r"/details"))
        report, _ = self.capture()
        self.assertEqual(self.graph.gets(r"/events/")[first:],
                         [u for u in self.graph.gets(r"/events/EvA1")][-1:])
        self.assertEqual(len(self.graph.gets(r"/details")), details + 1)
        self.assertEqual(report["counts"]["versions_new"], 2)
        rows = {p[1]: v["row"] for p, v in self.rows(cm.EVENT_KIND).items()}
        self.assertEqual(rows["EvA1"]["subject"], "Weekly PO review moved")

    def test_cardinality_paging_keeps_every_event(self) -> None:
        for n in (1, 10, 60):
            with self.subTest(n=n):
                graph = FakeGraph()
                graph.events = {A_ID: {}, B_ID: {}}
                for i in range(n):
                    graph.event(A_ID, f"Ev{i:03d}", organizer=(A, "Ann Test"),
                                attendees=[(B, "Bob Test")], start=NOW - timedelta(days=i))
                self.graph = graph
                store = cm.open_store(self.state / f"n{n}", audience())
                self.addCleanup(store.close)
                api, _ = cm.build_api(ENV, sender=graph)
                report = cm.MeetingsCapture(store, api, audience(), CAPTURE, transcripts_granted=True, clock=lambda: NOW
                                            ).run(scope(mailboxes=[A], page_size=7,
                                                        parts=["calendar"]))
                self.assertEqual(report["status"], "complete")
                held = [r.path[1] for u in store.units(cm.EVENT_KIND.name)
                        for r in store.current_records(cm.EVENT_KIND.name, u)]
                self.assertEqual(sorted(held), sorted(graph.events[A_ID]))
                self.assertEqual(len(graph.gets(r"/events/")), n)

    def test_content_cap_resumes_from_the_page(self) -> None:
        report, _ = self.capture(max_event_reads_per_run=1, parts=["calendar"])
        self.assertIn("cap:event_reads", report["reasons"])
        report, _ = self.capture(parts=["calendar"])
        self.assertEqual(report["status"], "complete")
        self.assertEqual({p[1] for p in self.rows(cm.EVENT_KIND)},
                         {"EvA1", "EvA2", "EvA3", "EvA4", "EvB1"})

    def test_readers_are_trimmed(self) -> None:
        self.capture()
        for kind in cm.KINDS:
            for unit in self.store.units(kind.name):
                with self.assertRaises(Exception):
                    self.store.records(WITHHELD, kind.name, unit, limit=10)
        unit = self.store.units(cm.TASK_KIND.name)[0]
        # the plan's group member sees every task of the plan, those naming the excluded
        # person included (a plan's group decides, not who is on the exclusion list)
        self.assertEqual(len(self.store.records(MEMBER, cm.TASK_KIND.name, unit,
                                                limit=10)["items"]), 3)
        # The capture actor holds the plan's audience but not its group: a teams: resource
        # needs the task's own people or group.
        self.assertEqual(self.store.records(CAPTURE, cm.TASK_KIND.name, unit,
                                            limit=10)["items"], [])

    def at(self, hours: float):
        """The store's clock moved ``hours`` past its real time (what readers are
        decided at and what a run stamps)."""
        from datetime import datetime as _dt
        start = getattr(self, "_start", None) or _dt.now(timezone.utc)
        self._start = start
        self.store._clock = lambda: start + timedelta(hours=hours)

    def test_planner_task_permissions_lapse_unless_a_run_reads_them_again(self) -> None:
        """INT-008: a task's permissions (its plan's group, its people) decide only while a
        run listed the task within the bound (``ITEM_ACL_MAX_AGE`` by its current version's
        last_seen_at); the next run reads them again, and the people a listing names now
        replace those held, a task whose details failed or were not read included."""
        from integrations import capture_store as cstore
        self.assertEqual(cm.TASK_KIND.acl_max_age, cstore.ITEM_ACL_MAX_AGE)
        self.at(0)
        self.capture(parts=["planner"])
        unit = self.store.units(cm.TASK_KIND.name)[0]

        def shown(actor=MEMBER):
            return sorted(r["row"]["id"] for r in self.store.records(
                actor, cm.TASK_KIND.name, unit, limit=10)["items"])
        every = sorted(self.graph.tasks)
        self.assertEqual(len(every), 3)
        self.assertEqual(shown(), every)
        for hours, visible in ((47, True), (49, False), (24 * 30, False)):
            with self.subTest(hours=hours):
                self.at(hours)
                self.assertEqual(bool(shown()), visible)
        self.at(49)
        self.capture(parts=["planner"])          # read again: decides again
        self.assertEqual(shown(), every)
        # its details fail to read after a change that moved it to another group's plan
        # member: the held row stays, under the people this listing names
        self.graph.plans["PlanOne_000000000000000001"]["group"] = \
            "99999999-0000-4000-8000-000000000099"
        task = self.graph.tasks["TaskAnn_00000000000000001"]
        task.update({"@odata.etag": 'W/"2"', "description": "x"})
        self.graph.forbidden = [r"/details$"]
        self.capture(parts=["planner"])
        self.assertEqual(shown(), [])            # the group no longer grants it
        held = {r.path[1]: r for r in self.store.current_records(cm.TASK_KIND.name, unit)}
        self.assertEqual(held["TaskAnn_00000000000000001"].source_version, 'W/"1"')

    def test_held_transcripts_lapse_unless_their_meeting_still_lists_them(self) -> None:
        """INT-008: a held transcript decides only while a run confirmed it within the
        bound: its meeting's transcript list still names it. Runs look up held ones twice
        per bound; one the meeting no longer lists is not confirmed and lapses. Who is on
        the exclusion list since decides nothing (owner 2026-12-13; until 2026-12-14 a
        participant excluded since stopped the look-up and the transcript lapsed)."""
        from integrations import capture_store as cstore
        self.assertEqual(cm.TRANSCRIPT_KIND.acl_max_age, cstore.ITEM_ACL_MAX_AGE)
        ann = Actor("plx", frozenset({"staff:ann"}), "restricted")
        self.store.audience = LiveSourceAudience(
            {"mail:*": [cm.CAPTURE_PRINCIPAL, "staff:ann"]}, tenant="plx",
            identities={"staff:ann": [A_ID]})
        self.at(0)
        self.capture()
        unit = self.store.units(cm.TRANSCRIPT_KIND.name)[0]
        both = ["TranscriptOne", "TranscriptThree"]   # Ann took part in both meetings

        def shown():
            return sorted(r["row"]["id"] for r in self.store.records(
                ann, cm.TRANSCRIPT_KIND.name, unit, limit=10)["items"])
        self.assertEqual(shown(), both)
        self.at(47)
        self.assertEqual(shown(), both)
        self.at(49)
        self.assertEqual(shown(), [])
        # a run (after the meeting's due day: no due lookup) confirms them from their lists
        self.graph.calls.clear()
        report, _ = self.capture(parts=["transcripts"])
        self.assertEqual(report["counts"]["transcripts_confirmed"], 2, report["counts"])
        self.assertEqual(self.graph.gets(r"/content$"), [])        # never read again
        self.assertEqual(shown(), both)
        # within the half bound: not looked up again
        self.graph.calls.clear()
        self.at(60)
        self.capture(parts=["transcripts"])
        self.assertEqual(self.graph.gets(r"transcripts"), [])
        # MeetingOne no longer lists its transcript: not confirmed, it lapses
        self.graph.transcripts["MeetingOne"] = []
        self.at(80)
        report, _ = self.capture(parts=["transcripts"])
        self.assertEqual(report["counts"]["transcripts_gone"], 1, report["counts"])
        self.at(98)
        self.assertEqual(shown(), ["TranscriptThree"])
        # listed again while a participant (Bob) and the attendee of MeetingThree (Xena)
        # are on the list: both are looked up and confirmed, nothing withheld
        self.graph.transcripts["MeetingOne"] = [{"id": "TranscriptOne"}]
        self.graph.calls.clear()
        report, _ = self.capture(env={**ENV, "PLX_EXCLUDED_PEOPLE_OIDS": f"{X_ID},{B_ID}"},
                                 parts=["transcripts"])
        self.assertEqual(report["counts"]["transcripts_recheck_withheld"], 0)
        self.assertTrue(self.graph.gets(r"MeetingOne"))
        self.assertEqual(shown(), both)

    def test_scope_and_credentials_fail_closed(self) -> None:
        for bad in ({"schema": cm.SCOPE_SCHEMA}, {"schema": cm.SCOPE_SCHEMA, "mailboxes": [A],
                                                  "parts": ["mail"]},
                    {"schema": cm.SCOPE_SCHEMA, "mailboxes": ["not an address"]},
                    {"schema": cm.SCOPE_SCHEMA, "mailboxes": [A], "surprise": 1},
                    {"schema": cm.SCOPE_SCHEMA, "mailboxes": [A], "plan_groups": "yes"},
                    {"schema": cm.SCOPE_SCHEMA, "mailboxes": [A], "directory_credentials": "BC"}):
            with self.assertRaises(cm.MeetingsCaptureError):
                cm.MeetingsScope(bad)
        with self.assertRaises(cm.MeetingsCaptureError):
            cm.credential_prefix({cm.CREDENTIALS_ENV: "BC"})
        # Every other reader still refuses the send-only admin application's credentials.
        from integrations.live_source_guard import ClientCredentials, ReadOnlyGuardError
        with self.assertRaises(ReadOnlyGuardError):
            ClientCredentials.from_env("AZURE", ENV)
        with self.assertRaises(Exception):
            graph_read.build_graph(ENV, sender=self.graph)   # no MICROSOFT_GRAPH_* given
        self.assertEqual(cm.credential_prefix({}), "AZURE")

    def test_cli_reports_counts_only(self) -> None:
        tmp = Path(self.tmp.name)
        (tmp / "scope.json").write_text(json.dumps({"schema": cm.SCOPE_SCHEMA,
                                                    "mailboxes": [A, B, X]}))
        args = argparse.Namespace(state_dir=str(tmp / "cli"), scope=str(tmp / "scope.json"),
                                  live_audience=str(Path(cm.REPO_ROOT) / "examples"
                                                    / "meetings_capture_audience.live-check.json"),
                                  principal=cm.CAPTURE_PRINCIPAL,
                                  withheld_principal="staff:meetings-withheld", runs=1,
                                  budget_seconds=None, workers=2)
        report = cm.run_cli(args, environ=ENV, sender=self.graph)
        self.assertTrue(report["ok"], report)
        self.assertEqual(report["evidence_label"], "injected-transport")
        # every calendar and task list of the scope, the excluded person's included
        self.assertEqual(report["relations"]["calendarEvents"], 5)
        self.assertEqual(report["calendars_complete"], 3)
        self.assertEqual(report["planner_mailboxes_complete"], 3)
        self.assertEqual(report["user_planner_tasks_sent"],
                         len(self.graph.gets(r"/users/[^/]+/planner/tasks")))
        self.assertEqual(report["user_planner_tasks_throttled"], 0)
        self.assertEqual(report["leak_check"], {"withheld_actor_rows": 0,
                                                "withheld_actor_resolved": 0})
        text = json.dumps(report)
        for secret in (ENV["AZURE_CLIENT_SECRET"], "TOKEN-do-not-leak", A, X_ID, "PO100235"):
            self.assertNotIn(secret, text)

    def test_planner_failure_keeps_calendar_counts_and_combined_status(self) -> None:
        self.graph.forbidden = [r"/planner/tasks$"]
        report, _ = self.capture(parts=["calendar", "planner"])
        self.assertEqual(report["counts"]["calendars_complete"], 3)
        self.assertEqual(report["counts"]["planner_mailboxes_complete"], 0)
        self.assertEqual([row["status"] for row in report["mailboxes"]], ["blocked"] * 3)

    def test_wide_calendar_window_chunks_under_graph_limit_and_resumes(self) -> None:
        # Graph rejects oversized /calendarView spans with HTTP 400 (live regression on
        # 2026-11-21 when window_days_back increased to 3650).
        class Guarded(FakeGraph):
            def __call__(self, method, url, headers, body, timeout, max_bytes):
                parts = urlsplit(url)
                if unquote(parts.path).endswith("/calendarView"):
                    qs = parse_qs(parts.query)
                    low = datetime.fromisoformat(qs["startDateTime"][0].replace("Z", "+00:00"))
                    high = datetime.fromisoformat(qs["endDateTime"][0].replace("Z", "+00:00"))
                    if (high - low) > timedelta(days=cm.MAX_CALENDAR_VIEW_DAYS):
                        self.calls.append((method, url))
                        return j(400, {"error": {"code": "ErrorCalendarViewRangeTooBig"}})
                return super().__call__(method, url, headers, body, timeout, max_bytes)

        self.graph = Guarded()
        old_start = NOW - timedelta(days=1800)
        self.graph.event(A_ID, "EvOld5y", organizer=(A, "Ann Test"),
                         attendees=[(B, "Bob Test")], start=old_start,
                         subject="Five-year-old review", change="ck-old5y")
        self.graph.event(A_ID, "EvRecent", organizer=(A, "Ann Test"),
                         attendees=[(B, "Bob Test")], start=NOW - timedelta(days=2),
                         subject="Recent review", change="ck-rec")

        # First pass pauses mid-slices via max_pages_per_mailbox; second pass finishes cleanly.
        r1, _ = self.capture(parts=["calendar"], window_days_back=3650,
                             window_days_ahead=90, max_pages_per_mailbox=3)
        self.assertEqual(r1["status"], "incomplete", r1)
        self.assertIn("cap:page_cap", r1["reasons"])
        r2, _ = self.capture(parts=["calendar"], window_days_back=3650,
                             window_days_ahead=90, max_pages_per_mailbox=50)
        self.assertEqual(r2["status"], "complete", r2)
        self.assertTrue(any(m.get("resumed_from") in ("slice", "cursor")
                            for m in r2["mailboxes"]), r2)

        held = {p[1]: v["row"] for p, v in self.rows(cm.EVENT_KIND).items()}
        self.assertIn("EvOld5y", held)
        self.assertIn("EvRecent", held)
        self.assertEqual(held["EvOld5y"]["subject"], "Five-year-old review")
        # Every /calendarView call respected MAX_CALENDAR_VIEW_DAYS.
        cv_calls = self.graph.gets(r"/calendarView")
        self.assertGreater(len(cv_calls), 1)
        for url in cv_calls:
            qs = parse_qs(urlsplit(url).query)
            low = datetime.fromisoformat(qs["startDateTime"][0].replace("Z", "+00:00"))
            high = datetime.fromisoformat(qs["endDateTime"][0].replace("Z", "+00:00"))
            self.assertLessEqual(high - low, timedelta(days=cm.MAX_CALENDAR_VIEW_DAYS))

    def test_calendar_credentials_routes_calendar_reads_to_separate_api(self) -> None:
        """When the primary app is blocked on calendars by Exchange ApplicationAccessPolicy,
        ``calendar_credentials`` lets calendar reads use a second Graph app (e.g.
        ``MICROSOFT_GRAPH``) while Planner keeps the primary app."""
        scope = cm.MeetingsScope({
            "schema": cm.SCOPE_SCHEMA,
            "mailboxes": [A],
            "parts": ["calendar", "planner"],
            "calendar_credentials": "MICROSOFT_GRAPH",
        })
        self.assertEqual(scope.calendar_credentials, "MICROSOFT_GRAPH")
        with self.assertRaises(cm.MeetingsCaptureError):
            cm.MeetingsScope({
                "schema": cm.SCOPE_SCHEMA,
                "mailboxes": [A],
                "calendar_credentials": "INVALID",
            })
        cal_graph = FakeGraph()
        # Primary app answers 403 on calendarView (simulating Exchange RAOP block)
        self.graph.forbidden.append(r"/calendarView")
        primary_api, _ = cm.build_api(ENV, sender=self.graph)
        cal_api, _ = cm.build_api(
            {**ENV, cm.CREDENTIALS_ENV: "MICROSOFT_GRAPH",
             "MICROSOFT_GRAPH_TENANT_ID": ENV["AZURE_TENANT_ID"],
             "MICROSOFT_GRAPH_CLIENT_ID": ENV["AZURE_CLIENT_ID"],
             "MICROSOFT_GRAPH_CLIENT_SECRET": ENV["AZURE_CLIENT_SECRET"]},
            sender=cal_graph,
        )
        capture = cm.MeetingsCapture(
            self.store, primary_api, audience(), CAPTURE,
            clock=lambda: NOW, calendar_api=cal_api,
        )
        report = capture.run(scope)
        self.assertEqual(report["status"], "complete", report)
        self.assertTrue(cal_graph.gets(r"/calendarView"))
        self.assertFalse(self.graph.gets(r"/calendarView"))
        self.assertTrue(self.graph.gets(r"/planner/tasks"))
        self.assertFalse(cal_graph.gets(r"/planner/tasks"))


class ProbeTests(unittest.TestCase):
    """The live-check spec's own argv over the fake Graph: its expectations hold on the
    fixture output, which carries no content."""

    SPEC = json.loads((Path(cm.REPO_ROOT) / "devloop/live-checks/graph.meetings_capture.json")
                      .read_text())

    def test_the_spec_passes_on_the_fixture(self) -> None:
        import contextlib
        import io
        from verify import live_verify as lv

        root = Path(cm.REPO_ROOT)
        with tempfile.TemporaryDirectory() as tmp:
            argv = [str(root / a) if a.startswith("examples/") else a.replace("{tmp}", tmp)
                    for a in self.SPEC["command"][3:]]
            out = io.StringIO()
            graph = FakeGraph()
            with contextlib.redirect_stdout(out):
                code = graph_read.main(argv, environ=ENV, sender=graph)
        report = json.loads(out.getvalue())
        self.assertEqual(lv.check_expectations(self.SPEC, code, report), [], report)
        self.assertEqual(report["evidence_label"], "injected-transport")
        self.assertEqual(report["status"], "complete")
        self.assertIn("graph.online_meeting_transcript_content", report["operations_read"])
        text = json.dumps(report)
        for value in (A, B, X, X_ID, "Weekly PO", "PO100235", "do-not-leak"):
            self.assertNotIn(value, text)


if __name__ == "__main__":
    unittest.main()
