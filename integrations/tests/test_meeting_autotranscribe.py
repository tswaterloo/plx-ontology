"""Automatic transcription of Petra-organised Teams meetings (evidence: injected-transport).

No network, no credentials: a fake capture (held calendar events, a people guard) and a fake
Graph holding online meetings. The boundary: nothing is touched while the one switch is off;
then every tenant organiser's own upcoming Teams meetings (never an external organiser's) get
only the three switches, only where they differ; every write is journaled with its undo and
read back; a missing application access policy, an excluded attendee, a refused or unverified
write are typed reasons, never a pass.
"""

from __future__ import annotations

import base64
from datetime import datetime, timedelta, timezone
import json
import tempfile
import unittest
from unittest import mock
from types import SimpleNamespace
from urllib.parse import parse_qs, urlsplit

from integrations import live_source_guard as guard
from integrations import meeting_autotranscribe as mat
from integrations.live_source_guard import SourceUnavailable
from integrations.capture_meetings import EVENT_KIND
from operating import ingest_forever as forever

NOW = datetime(2026, 12, 9, 12, tzinfo=timezone.utc)
ME, OTHER, X = "ann.test@example-plx.com", "bob.test@example-plx.com", "xena.test@example-plx.com"
EXT = "guest@vendor-example.com"
OID = "0000aaaa-0000-4000-8000-0000000000a1"
ENV = {"PLX_WRITES_LIVE_SYSTEMS": "onlinemeeting"}
JWT = "h." + base64.urlsafe_b64encode(json.dumps(
    {"roles": ["OnlineMeetings.ReadWrite.All"]}).encode()).decode() + ".s"


def join(n):
    return f"https://teams.microsoft.com/l/meetup-join/19%3ameeting_M{n}%40thread.v2/0"


def row(n, *, organizer=ME, days=2, organizing=True, cancelled=False, attendees=()):
    start = NOW + timedelta(days=days)
    return {"is_organizer": organizing, "is_cancelled": cancelled,
            "organizer": {"address": organizer}, "attendees": [{"address": a} for a in attendees],
            "online_meeting": {"join_url": join(n)}, "start": start.isoformat().replace("+00:00", "Z")}


class Graph:
    """Online meetings by id; records every PATCH; ``stick`` False drops a write."""

    def __init__(self, count, before=None):
        self.meetings = {f"mid{n}": {"id": f"mid{n}", "joinWebUrl": join(n),
                                     **(before or {"allowRecording": True,
                                                   "allowTranscription": False,
                                                   "recordAutomatically": False})}
                         for n in range(count)}
        self.patches, self.status, self.stick = [], 200, True

    def get_json(self, url):
        parts = urlsplit(url)
        if parts.path.endswith("/onlineMeetings"):
            wanted = parse_qs(parts.query)["$filter"][0].split("'")[1]
            return {"value": [m for m in self.meetings.values() if m["joinWebUrl"] == wanted]}
        return self.meetings[parts.path.rsplit("/", 1)[1]]

    def send(self, method, url, headers, body, timeout, max_bytes):
        assert method == "PATCH"
        change = json.loads(body)
        self.patches.append((url, change))
        if self.status == 200 and self.stick:
            self.meetings[url.rsplit("/", 1)[1]].update(change)
        return self.status, {}, b"{}"


class Capture:
    def __init__(self, rows, graph, excluded=()):
        self.rows, self.api, self.excluded = rows, graph, set(excluded)
        self.store = SimpleNamespace(
            units=lambda kind: ["u"],
            current_records=lambda kind, unit: [SimpleNamespace(payload={"row": r})
                                                for r in self.rows])

    def _decides(self, addresses):
        return False if not self.excluded & set(addresses) else True

    def _organizer(self, address, cache, counts, blocked, reasons):
        return None if address in self.excluded or address == EXT else OID


class AutotranscribeTest(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.state = self.tmp.name

    def run_pass(self, capture, env=ENV):
        return mat.run_pass(capture, self.state, env, send=capture.api.send,
                            bearer=lambda: JWT, now=NOW)

    def test_off_until_the_one_switch_is_on(self):
        graph = Graph(1)
        report = self.run_pass(Capture([row(0)], graph), env={})
        self.assertEqual((report["status"], graph.patches), ("dormant", []))

    def test_writes_every_organisers_upcoming_meetings_and_only_what_differs(self):
        rows = [row(0), row(1, organizer=OTHER), row(2, organizing=False),
                row(3, days=30), row(4, cancelled=True), row(5), row(6, organizer=EXT)]
        graph = Graph(7)
        graph.meetings["mid5"].update({k: True for k in mat.DESIRED})   # already on
        report = self.run_pass(Capture(rows, graph))
        self.assertEqual(report["status"], "complete")
        change = {"allowTranscription": True, "recordAutomatically": True}
        self.assertEqual(sorted((u.rsplit("/", 1)[1], tuple(c.items())) for u, c in graph.patches),
                         [("mid0", tuple(change.items())), ("mid1", tuple(change.items()))])
        self.assertEqual((report["counts"]["verified"], report["counts"]["already_on"],
                          report["counts"]["withheld"]), (2, 1, 1))   # mid6: external, untouched
        # idempotent: a second pass sends nothing
        again = self.run_pass(Capture(rows, graph))
        self.assertEqual((len(graph.patches), again["counts"]["already_on"],
                          again["counts"]["left_to_organizer"]), (2, 1, 2))

    def test_journal_holds_the_undo_and_undo_restores_only_what_was_set(self):
        graph = Graph(2)
        self.run_pass(Capture([row(0), row(1)], graph))
        graph.meetings["mid1"]["recordAutomatically"] = False      # the person changed it since
        counts = mat.undo(graph, self.state, ENV, send=graph.send, bearer=lambda: JWT)
        self.assertEqual((counts["undone"], counts["changed_since"]), (1, 1))
        self.assertEqual(graph.meetings["mid0"]["allowTranscription"], False)
        self.assertEqual(graph.meetings["mid0"]["allowRecording"], True)

    def test_excluded_attendee_and_closed_switch_write_nothing(self):
        graph = Graph(1)
        report = self.run_pass(Capture([row(0, attendees=[X])], graph, excluded=[X]))
        self.assertEqual((report["counts"]["withheld"], graph.patches), (1, []))
        closed = self.run_pass(Capture([row(0)], graph), env={})
        self.assertEqual((closed["status"], graph.patches), ("dormant", []))

    def test_refused_and_unverified_writes_are_typed_reasons(self):
        graph = Graph(1)
        graph.status = 403
        refused = self.run_pass(Capture([row(0)], graph))
        self.assertEqual((refused["status"], refused["reasons"]),
                         ("partial", ["autotranscribe:write_refused:403"]))
        graph.status, graph.stick = 200, False
        silent = self.run_pass(Capture([row(0)], graph))
        self.assertEqual(silent["reasons"], ["autotranscribe:not_verified"])
        self.state = tempfile.mkdtemp()          # never touched: Graph did not answer a switch
        graph.meetings["mid0"]["recordAutomatically"] = None
        unknown = self.run_pass(Capture([row(0)], graph))
        self.assertEqual(unknown["reasons"], ["autotranscribe:before_unknown"])

    def test_missing_application_access_policy_stops_the_pass_with_its_reason(self):
        graph = Graph(3)

        def refused(url):
            error = SourceUnavailable("403")
            error.http_status = 403
            raise error
        graph.get_json = refused
        report = self.run_pass(Capture([row(i) for i in range(3)], graph))
        self.assertEqual((report["status"], report["reasons"], graph.patches),
                         ("blocked", ["autotranscribe:policy_missing"], []))

    def test_graph_throttle_ends_the_pass_and_the_write_cap_carries_over(self):
        graph = Graph(5)
        graph.status = 429
        report = self.run_pass(Capture([row(i) for i in range(5)], graph))
        self.assertEqual((len(graph.patches), mat.THROTTLED in report["reasons"]), (1, True))
        graph = Graph(5)
        with mock.patch.object(mat, "MAX_WRITES_PER_RUN", 2):
            first = self.run_pass(Capture([row(i) for i in range(5)], graph))
            self.assertEqual((len(graph.patches), mat.WRITE_CAP in first["reasons"]), (2, True))
            self.run_pass(Capture([row(i) for i in range(5)], graph))
            self.run_pass(Capture([row(i) for i in range(5)], graph))
        self.assertEqual(len(graph.patches), 5)      # every meeting written once, none twice

    def test_a_choice_is_never_overridden_and_an_opt_out_is_skipped_entirely(self):
        graph = Graph(2)
        rows = [row(0), row(1, organizer=OTHER)]
        self.run_pass(Capture(rows, graph))
        self.assertEqual(len(graph.patches), 2)
        graph.meetings["mid0"]["recordAutomatically"] = False      # the organiser turned it off
        again = self.run_pass(Capture(rows, graph))
        self.assertEqual((len(graph.patches), again["counts"]["left_to_organizer"]), (2, 2))
        self.assertEqual(sorted(e.get("declined") for e in mat.journal(self.state).values()
                                if e.get("declined")), ["turned_off_by_organizer"])
        # an opt-out: no read, no write, for that organiser only
        mat.set_optout(self.state, OTHER, True, by="admin")
        fresh, calls = Graph(2), []
        fresh.get_json = lambda url, _g=fresh.get_json: (calls.append(url), _g(url))[1]
        self.state = tempfile.mkdtemp()
        mat.set_optout(self.state, OTHER, True, by="admin")
        report = self.run_pass(Capture(rows, fresh))
        self.assertEqual([u.rsplit("/", 1)[1] for u, _ in fresh.patches], ["mid0"])
        self.assertEqual(report["counts"]["opted_out"], 1)
        self.assertTrue(all("mid1" not in c and "M1%" not in c for c in calls))

    def test_excluded_organizer_or_attendee_is_skipped(self):
        for rows in ([row(0, organizer=X)], [row(0, attendees=[X])]):
            graph = Graph(1)
            report = self.run_pass(Capture(rows, graph, excluded=[X]))
            self.assertEqual((graph.patches, report["counts"]["withheld"]), ([], 1))

    def test_the_azure_token_path_cannot_send_mail_or_write_anything_else(self):
        sent = []
        transport = mat._transport(ENV, send=lambda *a: sent.append(a) or (200, {}, b"{}"),
                                   bearer=lambda: JWT)
        base = f"https://graph.microsoft.com/v1.0/users/{OID}"
        for method, url, body in (
                ("POST", base + "/sendMail", {"message": {"subject": "x"}}),
                ("PATCH", base + "/messages/AAA", {"isRead": True}),
                ("PATCH", base + "/onlineMeetings/mid0", {"subject": "renamed"}),
                ("DELETE", base + "/onlineMeetings/mid0", None)):
            status, answer = transport({"method": method, "url": url, "body": body}, "k")
            self.assertEqual((status, answer), (400, {"code": "guard_refused"}))
        self.assertEqual(sent, [])

    def test_no_meeting_lost_at_n_1_10_60(self):
        for n in (1, 10, 60):
            self.state = tempfile.mkdtemp()
            graph = Graph(n)
            report = self.run_pass(Capture([row(i) for i in range(n)], graph))
            self.assertEqual((len(graph.patches), report["counts"]["verified"]), (n, n))

    def test_guard_allows_only_the_three_switches(self):
        url = f"https://graph.microsoft.com/v1.0/users/{OID}/onlineMeetings/mid0"
        for body in (b'{"subject":"x"}', b'{"allowRecording":"yes"}', b"{}"):
            with self.assertRaises(guard.ReadOnlyGuardError):
                guard.check_write_request("PATCH", url, {}, body, environ=ENV)
        with self.assertRaises(guard.ReadOnlyGuardError):
            guard.check_write_request("PATCH", url, {}, b'{"allowRecording":true}',
                                      environ={"PLX_WRITES_LIVE_SYSTEMS": "calendar"})
        self.assertEqual(guard.check_write_request(
            "PATCH", url, {}, b'{"recordAutomatically":true}', environ=ENV), "onlinemeeting")

    def test_host_summary_carries_a_failed_pass_as_a_partial_unit(self):
        summary = forever.summarize_meetings({"runs": [{"mailboxes": [], "plans": []}],
            "autotranscribe": {"status": "partial", "reasons": ["autotranscribe:not_verified"]}})
        self.assertEqual([u["complete"] for u in summary["units"]], [False])
        quiet = forever.summarize_meetings({"runs": [{"mailboxes": [], "plans": []}],
            "autotranscribe": {"status": "dormant", "reasons": []}})
        self.assertEqual(quiet["units"], [])


class TransportAppTests(unittest.TestCase):
    """The writes use the same Graph app as the meetings capture's lookups (one Teams grant)."""

    def _prefix(self, environ):
        seen = {}

        class FakeTransport:
            def __init__(self, system, env, send=None, bearer=None):
                seen["prefix"] = env["PLX_ACTIONS_GRAPH_CREDENTIALS"]

        with mock.patch("integrations.write_transports.GraphWriteTransport", FakeTransport):
            mat._transport(environ)
        return seen["prefix"]

    def test_it_follows_the_meetings_capture_app(self):
        self.assertEqual(self._prefix({"PLX_MEETINGS_GRAPH_CREDENTIALS": "MICROSOFT_GRAPH"}),
                         "MICROSOFT_GRAPH")

    def test_it_defaults_to_the_capture_default(self):
        self.assertEqual(self._prefix({}), "AZURE")


if __name__ == "__main__":
    unittest.main()
