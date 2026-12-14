"""Teams everything: every channel the census clears (evidence label: injected-transport).

The capture widens from the teams a
member joined to every team the census enumerates and the people guard clears. Owner
decision 2026-10-26: that set is read with no human content confirmation; a
``content-confirmation.json`` beside the census is neither required nor consulted.
A team, channel or chat with an excluded member is read like any other (owner
2026-12-13; until 2026-12-14 it was refused before any request naming it); the client's
request log still counts every GET against the guard, and for a guard that does exclude
it catches a request that slipped through; chats without ``Chat.Read.All`` stay their
own blocked part. The live-check spec
``graph.teams_all_channels`` runs its own argv here over an in-process fake Graph:
no network, no credentials.
"""

from __future__ import annotations

import contextlib
import io
import json
from pathlib import Path
import re
import tempfile
import time
import unittest
from unittest import mock
from urllib.parse import unquote, urlsplit

from verify import live_verify as lv
from integrations import capture_teams, graph_read
from integrations.capture_teams import (CONFIRMATION_PART, CONFIRMATION_SCHEMA, TeamsCapture,
                                        TeamsCaptureError, TeamsScope, census_path,
                                        confirmation_path, default_state_dir)
from integrations.tests.test_capture_teams import (CHAT, COS, ENV, GENERAL, PRIVATE,
                                                   SECRET_TEXT, TEAM, U_COS, j)
from integrations.tests.test_capture_teams_census import (EXCLUDED, EXCLUDED_ADDRESS,
                                                          ManyTeamsGraph)

ROOT = Path(__file__).resolve().parents[2]
SPEC = json.loads((ROOT / lv.SPECS_DIR_NAME / "graph.teams_all_channels.json").read_text())
SHIPPED = (capture_teams.DEFAULT_SCOPE,
           ROOT / "examples" / "teams_capture_scope.all_channels.live-check.json")
# A team the tenant lists whose members hold the excluded person (one standard channel,
# one message), and a one-on-one chat of cos@ with that person (its id embeds both object
# ids; one message the excluded person sent).
EXCLUDED_TEAM = "7eaa0000-0000-0000-0002-0000000000e1"
EXCLUDED_CHANNEL = "19:payroll0000@thread.tacv2"
EXCLUDED_CHAT = f"19:{U_COS}_{EXCLUDED}@unq.gbl.spaces"
DIRECTIVE = "5e1f0c2a9b7d"


class AllTeamsGraph(ManyTeamsGraph):
    """The census fake (one joined team, ``extra`` teams nobody in the scope joined, each
    with one standard channel holding one message) plus, with ``excluded_team``, a team
    nobody in the scope joined, and a one-on-one chat, of the excluded person, served like
    any other. Every request is recorded before it is answered."""

    def __init__(self, extra: int, excluded_team: bool = True) -> None:
        super().__init__(extra)
        if excluded_team:
            self.team_names[EXCLUDED_TEAM] = "Payroll"
            self.extra[EXCLUDED_TEAM] = EXCLUDED_CHANNEL
            self.activity.append({"teamId": EXCLUDED_TEAM, "details": [
                {"reportPeriod": "30", "channelMessages": 1}]})
        for team, channel in self.extra.items():
            root = self.message(f"9{len(self.roots):04d}", SECRET_TEXT)
            del root["chatId"]
            root["channelIdentity"] = {"teamId": team, "channelId": channel}
            self.roots[channel] = {root["id"]: root}
        said = self.message("8001", SECRET_TEXT)
        said.update(chatId=EXCLUDED_CHAT,
                    **{"from": {"user": {"id": EXCLUDED, "displayName": "Excluded Person"}}})
        self.excluded_chat = [said]

    def __call__(self, method, url, headers, body, timeout, max_bytes):
        path = unquote(urlsplit(url).path)
        if any(re.search(p, path) for p in [*self.forbidden, *self.failing]):
            return super().__call__(method, url, headers, body, timeout, max_bytes)
        if path == f"/v1.0/teams/{EXCLUDED_TEAM}/members":
            self.calls.append((method, url))
            return j(200, {"value": [{"userId": U_COS, "email": COS, "roles": []},
                                     {"userId": EXCLUDED, "email": EXCLUDED_ADDRESS,
                                      "roles": []}]})
        if path == f"/v1.0/users/{U_COS}/chats":
            self.calls.append((method, url))
            return j(200, {"value": [{"id": CHAT, "chatType": "oneOnOne"},
                                     {"id": EXCLUDED_CHAT, "chatType": "oneOnOne"}]})
        if path.startswith(f"/v1.0/chats/{EXCLUDED_CHAT}"):
            self.calls.append((method, url))
            rest = path[len(f"/v1.0/chats/{EXCLUDED_CHAT}"):]
            if rest == "":
                return j(200, {"id": EXCLUDED_CHAT, "chatType": "oneOnOne",
                               "tenantId": self.chat_tenant, "topic": None})
            if rest == "/members":
                return j(200, {"value": [
                    {"userId": U_COS, "email": COS, "roles": [], "displayName": "Cos"},
                    {"userId": EXCLUDED, "email": EXCLUDED_ADDRESS, "roles": [],
                     "displayName": "Excluded Person"}]})
            if rest == "/messages":
                return j(200, {"value": self.excluded_chat})
            return j(404, {"error": {"code": "NotFound"}})
        found = re.fullmatch(r"/v1\.0/teams/([0-9a-f-]{36})/channels/([^/]+)/messages"
                             r"(/delta|/\d+/replies)", path)
        if found and found[1] in self.extra and self.extra[found[1]] == found[2]:
            self.calls.append((method, url))
            base = f"https://graph.microsoft.com{urlsplit(url).path}"
            if found[3] == "/delta":
                return j(200, {"value": list(self.roots[found[2]].values()),
                               "@odata.deltaLink": f"{base}?$deltatoken={self.seq}"})
            return j(200, {"value": []})
        return super().__call__(method, url, headers, body, timeout, max_bytes)


class AllChannelsCase(unittest.TestCase):
    def setUp(self) -> None:
        self.tmp = tempfile.TemporaryDirectory()
        self.env = {**ENV, "XDG_STATE_HOME": self.tmp.name}
        self.state = default_state_dir(self.env, injected=True)

    def tearDown(self) -> None:
        self.tmp.cleanup()

    def fresh(self) -> None:
        self.tmp.cleanup()
        self.setUp()

    def fixture(self, extra: int = 3, excluded_team: bool = True) -> AllTeamsGraph:
        graph = AllTeamsGraph(extra, excluded_team)
        graph.post_root(GENERAL, "1001", replies=1)
        graph.post_root(PRIVATE, "2001")
        graph.post_chat("3001")
        return graph

    def confirm_all(self, **fields) -> Path:
        """An old all-form confirmation as a person would beside the census (a
        fixture shaped as human-authored; ``fields`` replace or, set to None, drop its
        keys). Since 2026-10-26 the run neither needs nor reads it."""
        document = {"schema": CONFIRMATION_SCHEMA, "scope": "all_census_cleared",
                    "confirmed_by": "Pat Morgan", "confirmed_at": "2026-10-21",
                    "directive": DIRECTIVE, "note": "Teams everything"}
        document.update(fields)
        path = confirmation_path(self.state)
        path.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
        path.write_text(json.dumps({k: v for k, v in document.items() if v is not None}),
                        encoding="utf-8")
        return path

    def run_spec(self, graph) -> tuple[int, dict, str]:
        argv = [str(ROOT / a) if a.startswith("examples/") else a for a in SPEC["command"][3:]]
        out = io.StringIO()
        with contextlib.redirect_stdout(out):
            code = graph_read.main(argv, environ=self.env, sender=graph)
        return code, json.loads(out.getvalue()), out.getvalue()

    @staticmethod
    def urls(graph) -> list[str]:
        return [unquote(u).lower() for u in graph.gets()
                if urlsplit(u).hostname == "graph.microsoft.com"]

    def cleared(self) -> tuple[set[tuple[str, str]], set[str]]:
        listing = json.loads(census_path(self.state).read_text(encoding="utf-8"))
        return ({(t["team_id"], c["channel_id"]) for t in listing["teams"]
                 for c in t["channels"]}, {c["chat_id"] for c in listing["chats"]})

    def read(self, graph) -> tuple[set[tuple[str, str]], set[str]]:
        """The channels whose message delta and the chats whose messages were requested."""
        channels, chats = set(), set()
        for url in graph.gets():
            path = unquote(urlsplit(url).path)
            found = re.fullmatch(r"/v1\.0/teams/([^/]+)/channels/([^/]+)/messages/delta", path)
            if found:
                channels.add((found[1], found[2]))
            found = re.fullmatch(r"/v1\.0/chats/([^/]+)/messages", path)
            if found:
                chats.add(found[1])
        return channels, chats

    def assert_nothing_named(self, text: str) -> None:
        for value in (EXCLUDED, EXCLUDED_ADDRESS, EXCLUDED_TEAM, EXCLUDED_CHAT, TEAM, GENERAL,
                      CHAT, COS, SECRET_TEXT, "Payroll", "Operations", "do-not-leak", "TOKEN"):
            self.assertNotIn(value, text)


class AllFormTests(AllChannelsCase):
    def test_the_all_form_reads_exactly_the_cleared_set_wider_than_member_joined(self):
        graph = self.fixture(extra=3)
        code, report, stdout = self.run_spec(graph)
        self.assertEqual(lv.check_expectations(SPEC, code, report), [], report)
        self.assertEqual((report["evidence_label"], lv.blocked_parts(report)),
                         ("injected-transport", []))
        channels, chats = self.cleared()
        # The census cleared the joined team's 2 channels, the 3 nobody joined and the
        # excluded person's team's one, and both chats (owner 2026-12-13: an excluded
        # member refuses nothing).
        self.assertEqual(len(channels), 6)
        self.assertIn((EXCLUDED_TEAM, EXCLUDED_CHANNEL), channels)
        self.assertEqual(chats, {CHAT, EXCLUDED_CHAT})
        self.assertEqual(self.read(graph), (channels, chats))
        content, coverage = report["content"], report["coverage"]
        self.assertEqual((content["form"], content["status"], content["confirmation"],
                          content["confirmed_channels"], content["confirmed_chats"],
                          content["confirmed_not_cleared"], content["channels_due"],
                          content["chats_due"]),
                         ("all_census_cleared", "census_cleared", "not_required",
                          6, 2, 0, 6, 2))
        self.assertFalse(confirmation_path(self.state).exists())   # code never writes it
        self.assertEqual({k: coverage[k] for k in (
            "channels_enumerated", "channels_member_joined", "wider_than_member_joined",
            "channels_captured", "chats_captured", "excluded_requested", "blocked_unnamed")},
            {"channels_enumerated": 6, "channels_member_joined": 2,
             "wider_than_member_joined": True, "channels_captured": 6, "chats_captured": 2,
             "excluded_requested": 0, "blocked_unnamed": 0})
        self.assertEqual(report["census"]["member_joined"],
                         {"accounts": 2, "accounts_excluded": 0, "teams": 1, "channels": 2})
        self.assert_nothing_named(stdout)
        # What the verifier records: counts, booleans and enums only.
        recorded = lv._recorded(SPEC, report)
        self.assertEqual(recorded["coverage"], {k: coverage[k] for k in coverage})
        self.assertEqual(recorded["content.form"], "all_census_cleared")
        self.assert_nothing_named(json.dumps(recorded))
        # A tenant whose teams the members all joined is no wider: the check fails.
        self.fresh()
        graph = self.fixture(extra=0, excluded_team=False)
        code, report, _ = self.run_spec(graph)
        self.assertIs(report["coverage"]["wider_than_member_joined"], False)
        self.assertIn("coverage.wider_than_member_joined != expected",
                      lv.check_expectations(SPEC, code, report))

    def test_no_confirmation_old_or_malformed_changes_what_is_read(self):
        """Absent, an old all form, or one malformed or code-written: none blocks the run
        and none widens it. Exactly the census-cleared set is read, the excluded person's
        team and chat with it, and the file is left as it was."""
        cases = [
            ("absent", None),
            ("old_all_form", {}),
            ("channels_beside_all", {"channels": [{"team_id": TEAM, "channel_id": GENERAL}]}),
            ("other_scope", {"scope": "all_teams"}),
            ("not_a_date", {"confirmed_at": "2026-13-01"}),
            ("an_agent", {"confirmed_by": "Claude Opus"}),
            ("an_address", {"confirmed_by": COS}),
        ]
        for name, fields in cases:
            with self.subTest(name):
                self.fresh()
                path = self.confirm_all(**fields) if fields is not None else None
                before = path.read_bytes() if path else None
                graph = self.fixture()
                code, report, stdout = self.run_spec(graph)
                self.assertEqual(lv.check_expectations(SPEC, code, report), [], report)
                self.assertEqual((code, report["status"], report["blocked_upstream"]),
                                 (0, "complete", []), report)
                self.assertNotIn(CONFIRMATION_PART, json.dumps(report))
                self.assertEqual((report["content"]["status"],
                                  report["content"]["confirmation"],
                                  report["content"]["confirmed_not_cleared"]),
                                 ("census_cleared", "not_required", 0))
                channels, chats = self.cleared()
                self.assertEqual((len(channels), chats), (6, {CHAT, EXCLUDED_CHAT}))
                self.assertEqual(self.read(graph), (channels, chats))
                self.assertEqual(report["coverage"]["excluded_requested"], 0)
                self.assert_nothing_named(stdout)
                if path is None:   # code never writes or defaults a confirmation
                    self.assertFalse(confirmation_path(self.state).exists())
                else:              # nor rewrites or removes one left over
                    self.assertEqual(path.read_bytes(), before)
        # A scope naming the cleared set by another word fails closed before any request.
        document = json.loads(SHIPPED[1].read_text(encoding="utf-8"))
        for teams in ("all", "all_member_joined", True):
            with self.assertRaises(TeamsCaptureError):
                TeamsScope({**document, "teams": teams})
        for path in SHIPPED:
            self.assertTrue(TeamsScope.from_file(path).all_census_cleared, path)


class ExcludedPeopleTests(AllChannelsCase):
    def test_a_team_and_chat_with_an_excluded_member_are_read_like_any(self):
        """Owner 2026-12-13 (until 2026-12-14 both were refused before any request naming
        them): the excluded person's team and their one-on-one chat are named, read and
        kept, the message they sent included; the report still names nobody."""
        graph = self.fixture()
        code, report, stdout = self.run_spec(graph)
        self.assertEqual(code, 0, report)
        paths = {unquote(urlsplit(u).path) for u in graph.gets()}
        self.assertIn(f"/v1.0/teams/{EXCLUDED_TEAM}/channels/{EXCLUDED_CHANNEL}/messages/delta",
                      paths)
        self.assertIn(f"/v1.0/chats/{EXCLUDED_CHAT}/messages", paths)
        census = report["census"]
        self.assertEqual((census["teams_refused"]["people_excluded"],
                          census["chats_refused"]["people_excluded"]), (0, 0))
        self.assertEqual(report["relations"], {"channelMessages": 7, "chatMessages": 2})
        coverage = report["coverage"]
        self.assertEqual((coverage["excluded_requested"], coverage["requests_logged"]),
                         (0, report["gets_sent"]))
        self.assertEqual(coverage["requests_logged"], len(graph.gets()))
        self.assertEqual(lv.check_expectations(SPEC, code, report), [], report)
        self.assert_nothing_named(stdout)

    def test_the_request_log_catches_a_guard_that_lets_an_excluded_chat_through(self):
        # The log is not vacuous: under a guard that does exclude (the plain people guard
        # in place of the capture's, which excludes nobody since 2026-12-14) and with its
        # chat-id check disabled, the one-on-one chat is requested (its members read
        # refuses it after), and the run is not ok.
        from integrations import people_capture
        from integrations.people_exclusion import PeopleExclusion
        graph = self.fixture()
        with mock.patch.object(people_capture, "capture_guard", PeopleExclusion.from_env), \
                mock.patch.object(TeamsCapture, "_id_excluded", return_value=False):
            code, report, _ = self.run_spec(graph)
        self.assertTrue([u for u in self.urls(graph) if EXCLUDED_CHAT.lower() in u])
        self.assertGreaterEqual(report["coverage"]["excluded_requested"], 1)
        self.assertEqual((code, report["ok"]), (1, False))
        self.assertIn("coverage.excluded_requested != expected",
                      lv.check_expectations(SPEC, code, report))


class ChatPermissionTests(AllChannelsCase):
    def test_chats_without_permission_stay_their_own_blocked_part(self):
        for forbidden, part, permission in (
                (r"/chats/[^/]+/messages$", "teams.chat_messages", "Chat.Read.All"),
                (r"/users/[^/]+/chats$", "teams.chats", "Chat.ReadBasic.All")):
            with self.subTest(part):
                self.fresh()
                graph = self.fixture()
                graph.forbidden = [forbidden]
                code, report, stdout = self.run_spec(graph)
                self.assertEqual((code, report["status"]), (1, "blocked"))
                self.assertEqual({(p["part"], p["error_code"], p.get("permission"))
                                  for p in report["blocked_upstream"]},
                                 {(part, "missing_permission", permission)})
                coverage = report["coverage"]
                self.assertEqual((coverage["channels_captured"], coverage["chats_captured"]),
                                 (6, 0))
                self.assertEqual(lv.check_expectations(SPEC, code, report,
                                                       SPEC["expect_blocked"]), [], report)
                self.assert_nothing_named(stdout)
        # A block naming no permission (a refused token, 401) is not one the check accepts.
        self.fresh()
        graph = self.fixture()
        graph.failing = {r"/chats/[^/]+/messages$": 401}
        code, report, _ = self.run_spec(graph)
        self.assertEqual(report["coverage"]["blocked_unnamed"], 1)
        self.assertIn("coverage.blocked_unnamed != expected",
                      lv.check_expectations(SPEC, code, report, SPEC["expect_blocked"]))


class CardinalityTests(AllChannelsCase):
    def test_every_cleared_channel_is_read_once_at_any_cardinality(self):
        for extra in (1, 10, 60):
            with self.subTest(extra=extra):
                self.fresh()
                graph = self.fixture(extra)
                started = time.monotonic()
                code, report, _ = self.run_spec(graph)
                elapsed = time.monotonic() - started
                self.assertEqual(lv.check_expectations(SPEC, code, report), [], report)
                channels, _chats = self.cleared()
                self.assertEqual(len(channels), 3 + extra)   # with the excluded person's team
                self.assertEqual(self.read(graph)[0], channels)
                deltas = [u for u in graph.gets() if urlsplit(u).path.endswith("/delta")]
                # One delta read per channel and run that took it: never twice in a run.
                self.assertEqual(len(deltas), len(set(deltas)))
                coverage = report["coverage"]
                self.assertEqual((coverage["channels_enumerated"],
                                  coverage["channels_captured"]), (3 + extra, 3 + extra))
                # 2 roots and 1 reply in the joined team, one root in each other channel,
                # one message in each chat: no row lost or duplicated.
                self.assertEqual(report["relations"],
                                 {"channelMessages": 4 + extra, "chatMessages": 2})
                self.assertLess(elapsed, 60, extra)


if __name__ == "__main__":
    unittest.main()
