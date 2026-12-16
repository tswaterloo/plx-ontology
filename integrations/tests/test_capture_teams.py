"""Teams capture over an injected Graph transport (evidence label: injected-transport).

No network and no credentials: every request goes to an in-process fake Graph
(directory, joined teams, chats, channels, membership, channel message delta with
skip/delta tokens, replies, chat message listing). Covers the rules the capture
must hold: GET-only through the closed grammar, paging/caps/resume/delta with
honest completeness, membership trimming for a reader outside a channel, a 403
reported as ``blocked: missing_permission`` (a chat read under its own part), whose
chats are read (every account of the mail allowlist, derived from it), the live-check
spec against the fixture run, its state carried across daily runs in the host state
directory and its time budget.
"""

from __future__ import annotations

import argparse
import contextlib
from datetime import datetime, timedelta, timezone
import io
import json
from pathlib import Path
import re
import sqlite3
import tempfile
import unittest
from unittest import mock
from urllib.parse import parse_qs, unquote, urlencode, urlsplit

from verify import live_verify as lv
from integrations import capture_teams, graph_read
from integrations import live_source_grammar as grammar
from integrations.capture_teams import Conversation, TeamsCapture, TeamsScope, open_store
from integrations.live_source_guard import (BoundedBackoff, LiveSourceAudience,
                                            ReadOnlyGuardError, RequestDeadline,
                                            check_request)
from ontology.project_graph import TeamsCaptures
from ontology.types import Actor
from operating.case_mail_scope import MailScope
from tests import tmpdirs

ROOT = Path(__file__).resolve().parents[2]
ENV = {"PLX_EXCLUDED_PEOPLE_OIDS": "0e0e0e0e-0000-4000-8000-00000000e0e1",
       "MICROSOFT_GRAPH_TENANT_ID": "11111111-2222-3333-4444-555555555555",
       "MICROSOFT_GRAPH_CLIENT_ID": "aaaaaaaa-bbbb-cccc-dddd-eeeeeeeeeeee",
       "MICROSOFT_GRAPH_CLIENT_SECRET": "s3cr3t~CLIENT~value~do-not-leak"}
COS, VINCE, OTHER = "cos@petrasoap.com", "vince@petrasoap.com", "guest@example-plx.com"
U_COS = "0000aaaa-0000-0000-0000-000000000001"
U_VINCE = "0000aaaa-0000-0000-0000-000000000002"
U_OTHER = "0000aaaa-0000-0000-0000-000000000003"
TEAM = "7eaa0000-0000-0000-0000-00000000000a"
GENERAL = "19:general0001@thread.tacv2"
PRIVATE = "19:private0002@thread.tacv2"
CHAT = "19:0000aaaa-0000-0000-0000-000000000001_0000aaaa@unq.gbl.spaces"
SECRET_TEXT = "Freight quote for PO12172025 is 4,200 USD"
PREVIEW_TEXT = "Preview body the capture never keeps"
FULL_HISTORY = "0001-01-01T00:00:00Z"   # Graph's visibleHistoryStartDateTime: all history

CAPTURE = Actor("plx", frozenset({"svc:teams-capture"}), "restricted")
MEMBER = Actor("plx", frozenset({"staff:teams-member"}), "restricted")
OUTSIDER = Actor("plx", frozenset({"staff:teams-outsider"}), "restricted")
COS_ONLY = Actor("plx", frozenset({"staff:cos"}), "restricted")
VINCE_ONLY = Actor("plx", frozenset({"staff:vince"}), "restricted")


def j(status, value):
    return status, {}, json.dumps(value).encode()


class FakeTeamsGraph:
    """Graph for one team (a standard and a private channel) and one chat."""

    def __init__(self) -> None:
        # Every account of the built-in allowlist resolves: the shipped scopes read their chats.
        self.users = {address: f"0000bbbb-0000-0000-0000-{n:012d}" for n, address
                      in enumerate(sorted(MailScope.builtin().addresses))}
        self.users.update({COS: U_COS, VINCE: U_VINCE})
        self.team_members = [(U_COS, COS), (U_VINCE, VINCE)]
        self.channel_members = {PRIVATE: [(U_VINCE, VINCE)]}
        self.chat_members = [(U_COS, COS), (U_OTHER, OTHER)]
        self.names = {U_COS: "Cos", U_VINCE: "Vince", U_OTHER: "Guest"}
        # A member's visibleHistoryStartDateTime (default: the whole history; None: absent).
        self.history: dict[str, str | None] = {}
        self.seq = 0
        # Messages are stamped 10 minutes apart from here (a test may move it to now).
        self.epoch = datetime(2026, 10, 1, tzinfo=timezone.utc)
        self.roots: dict[str, dict[str, dict]] = {GENERAL: {}, PRIVATE: {}}
        self.changed: dict[str, dict[str, int]] = {GENERAL: {}, PRIVATE: {}}
        self.replies: dict[tuple[str, str], list[dict]] = {}
        self.chat: dict[str, dict] = {}
        self.forbidden: list[str] = []
        self.failing: dict[str, int] = {}       # path pattern -> HTTP status answered
        self.expired: set[str] = set()          # continuation URLs answering 410
        self.channel_types = {GENERAL: "standard", PRIVATE: "private"}
        # The tenant hosting CHAT (ENV's own by default; a cross-tenant chat otherwise).
        self.chat_tenant = ENV["MICROSOFT_GRAPH_TENANT_ID"]
        # The chat listing's lastUpdatedDateTime (members or name changed), when set.
        self.chat_updated: str | None = None
        # The chat's lastMessagePreview, answered only to a listing that expands it
        # ("absent": the key is absent; None: Graph's null for a chat without messages).
        # Default: an old preview, as Graph lists for a chat with messages (the live check
        # counts the chats listed with one, ``discovery.chat_previews``).
        self.chat_preview: dict | None | str = {"id": "1500000000000",
                                                "createdDateTime": "2020-01-01T00:00:00.000Z"}
        # Empty listing pages served before the chat (Graph pages the expanded listing).
        self.chat_listing_pad = 0
        # The chat ids each of those pages lists (by page; unset pages are empty), and the
        # page whose nextLink loops back to the second page (a server pagination loop).
        self.chat_listing_ids: list[list[str]] = []
        self.chat_listing_loop_at: int | None = None
        # The HTTP status a listing that expands lastMessagePreview answers (None: served).
        self.chat_expand_status: int | None = None
        # Channels whose delta, while they hold no message, answers an empty page and a
        # nextLink Graph then refuses with 400 (live 2026-10-27).
        self.refused_empty_delta: set[str] = set()
        # The census's reads: the tenant's teams, names, and the 30-day activity report.
        self.team_names = {TEAM: "Operations"}
        self.channel_names = {GENERAL: "General", PRIVATE: "QA hand-offs"}
        self.chat_topics = {CHAT: "R&D Bi-weekly Meeting"}
        self.activity: list[dict] = [{"teamId": TEAM, "details": [
            {"reportPeriod": "30", "channelMessages": 12}]}]
        self.calls: list[tuple[str, str]] = []
        # pictures pasted into chat messages, by hosted content id (bytes answered)
        self.pictures: dict[str, bytes] = {}

    def _stamp(self) -> str:
        self.seq += 1
        moment = self.epoch + timedelta(minutes=10 * self.seq)
        return moment.strftime("%Y-%m-%dT%H:%M:%S.000Z")

    def message(self, message_id: str, text: str, *, channel: str | None = None,
                reply_to: str | None = None) -> dict:
        stamp = self._stamp()
        where = ({"channelIdentity": {"teamId": TEAM, "channelId": channel}} if channel
                 else {"chatId": CHAT})
        return {"id": message_id, "replyToId": reply_to, "etag": stamp, "messageType": "message",
                "createdDateTime": stamp, "lastModifiedDateTime": stamp, **where,
                "from": {"user": {"id": U_COS, "displayName": "Cos Agent"}},
                "body": {"contentType": "html", "content": f"<p>{text}</p>"},
                "attachments": [{"id": "att-1", "contentType": "reference", "name": "quote.pdf",
                                 "contentUrl": "https://petrasoap.sharepoint.com/q.pdf"}],
                "mentions": [{"id": 0, "mentionText": "Vince",
                              "mentioned": {"user": {"id": U_VINCE, "displayName": "Vince"}}}],
                "webUrl": "https://teams.microsoft.com/l/message/x"}

    def post_root(self, channel: str, message_id: str, text: str = SECRET_TEXT,
                  replies: int = 0) -> None:
        self.roots[channel][message_id] = self.message(message_id, text, channel=channel)
        self.changed[channel][message_id] = self.seq
        self.replies[(channel, message_id)] = [
            self.message(f"{message_id}{n}", f"reply {n}", channel=channel, reply_to=message_id)
            for n in range(1, replies + 1)]

    def post_chat(self, message_id: str, text: str = SECRET_TEXT) -> None:
        self.chat[message_id] = self.message(message_id, text)

    def _page(self, base: str, items: list, query: dict, *, end: dict) -> tuple:
        top = int(query.get("$top", ["50"])[0])
        start = int(query.get("$skiptoken", ["0"])[0])
        page = {"value": items[start:start + top]}
        if start + top < len(items):
            rest = {k: v[0] for k, v in query.items() if k != "$skiptoken"}
            rest["$skiptoken"] = str(start + top)
            page["@odata.nextLink"] = base + "?" + urlencode(rest)
        else:
            page.update(end)
        return j(200, page)

    def __call__(self, method, url, headers, body, timeout, max_bytes):
        self.calls.append((method, url))
        parts = urlsplit(url)
        if parts.hostname == "login.microsoftonline.com":
            return j(200, {"access_token": "eyJ.TOKEN-do-not-leak.sig", "expires_in": 3599})
        assert method == "GET", method
        path, query = unquote(parts.path), parse_qs(parts.query)
        base = f"https://graph.microsoft.com{parts.path}"
        if any(re.search(p, path) for p in self.forbidden):
            return j(403, {"error": {"code": "Forbidden"}})
        for pattern, status in self.failing.items():
            if re.search(pattern, path):
                return j(status, {"error": {"code": "serviceNotAvailable"}})
        if url in self.expired:
            return j(410, {"error": {"code": "resyncRequired"}})
        if path == "/v1.0/users":
            # The people guard's one directory listing (every user, one page).
            return j(200, {"value": [{"id": u, "userPrincipalName": a, "mail": a,
                                      "proxyAddresses": [f"SMTP:{a}"]}
                                     for a, u in sorted(self.users.items())]})
        found = re.fullmatch(r"/v1\.0/users/([^/]+)", path)
        if found:
            user = self.users.get(found[1].lower())
            return (j(200, {"id": user, "userPrincipalName": found[1].lower(),
                            "mail": found[1].lower()}) if user
                    else j(404, {"error": {"code": "Request_ResourceNotFound"}}))
        if re.fullmatch(r"/v1\.0/users/[^/]+/joinedTeams", path):
            return j(200, {"value": [{"id": TEAM}]})
        if path == f"/v1.0/users/{U_COS}/chats":
            if self.chat_expand_status and "$expand" in query:
                return j(self.chat_expand_status, {"error": {"code": "BadRequest"}})
            item = {"id": CHAT, "chatType": "oneOnOne",
                    **({"lastUpdatedDateTime": self.chat_updated}
                       if self.chat_updated else {})}
            if self.chat_preview != "absent" and query.get("$expand") == ["lastMessagePreview"]:
                item["lastMessagePreview"] = self.chat_preview
            at = int(query.get("$skiptoken", ["0"])[0])
            if at < self.chat_listing_pad:
                rest = {k: v[0] for k, v in query.items() if k != "$skiptoken"}
                ids = self.chat_listing_ids[at] if at < len(self.chat_listing_ids) else []
                following = 1 if at == self.chat_listing_loop_at else at + 1
                return j(200, {"value": [{"id": i, "chatType": "group"} for i in ids],
                               "@odata.nextLink": base + "?" + urlencode(
                                   {**rest, "$skiptoken": str(following)})})
            return j(200, {"value": [item]})
        if re.fullmatch(r"/v1\.0/users/[^/]+/chats", path):
            return j(200, {"value": []})
        if path == "/v1.0/teams":
            return j(200, {"value": [{"id": team} for team in self.team_names]})
        if path == f"/v1.0/teams/{TEAM}":
            return j(200, {"id": TEAM, "displayName": self.team_names[TEAM]})
        found = re.fullmatch(rf"/v1\.0/teams/{TEAM}/channels/([^/]+)", path)
        if found and found[1] in self.channel_types:
            return j(200, {"id": found[1], "membershipType": self.channel_types[found[1]],
                           "displayName": self.channel_names.get(found[1], "Thread")})
        if path == f"/v1.0/chats/{CHAT}":
            return j(200, {"id": CHAT, "chatType": "oneOnOne", "tenantId": self.chat_tenant,
                           "topic": self.chat_topics.get(CHAT)})
        if path == "/v1.0/reports/getTeamsTeamActivityDetail(period='D30')":
            return j(200, {"value": self.activity})
        if path == f"/v1.0/teams/{TEAM}/channels":
            return j(200, {"value": [{"id": c, **({"membershipType": t} if t else {})}
                                     for c, t in self.channel_types.items()]})
        members = None
        if path == f"/v1.0/teams/{TEAM}/members":
            members = self.team_members
        if path == f"/v1.0/chats/{CHAT}/members":
            members = self.chat_members
        found = re.fullmatch(rf"/v1\.0/teams/{TEAM}/channels/([^/]+)/members", path)
        if found:
            members = self.channel_members[found[1]]
        if members is not None:
            return j(200, {"value": [
                {"userId": u, "email": e, "roles": [],   # e None: Graph's email null
                 # Graph drops the name with the address (11-14/11-15)
                 "displayName": (self.names.get(u) or e.split("@")[0].title()) if e else None,
                 **({} if self.history.get(u, FULL_HISTORY) is None else
                    {"visibleHistoryStartDateTime": self.history.get(u, FULL_HISTORY)})}
                for u, e in members]})
        found = re.fullmatch(rf"/v1\.0/teams/{TEAM}/channels/([^/]+)/messages", path)
        if found:   # the plain listing: newest roots first
            items = sorted(self.roots[found[1]].values(),
                           key=lambda m: m["lastModifiedDateTime"], reverse=True)
            return self._page(base, items, query, end={})
        found = re.fullmatch(rf"/v1\.0/teams/{TEAM}/channels/([^/]+)/messages/delta", path)
        if found and found[1] in self.refused_empty_delta and not self.roots[found[1]]:
            if "$skiptoken" in query:
                return j(400, {"error": {"code": "BadRequest"}})
            return j(200, {"value": [], "@odata.nextLink": f"{base}?$skiptoken=empty"})
        if found:
            channel = found[1]
            since = int(query.get("$deltatoken", ["0"])[0])
            changed = sorted(m for m, seq in self.changed[channel].items() if seq > since)
            items = [self.roots[channel][m] for m in changed]
            return self._page(base, items, query,
                              end={"@odata.deltaLink": f"{base}?$deltatoken={self.seq}"})
        found = re.fullmatch(rf"/v1\.0/teams/{TEAM}/channels/([^/]+)/messages/(\d+)/replies",
                             path)
        if found:
            return self._page(base, self.replies.get((found[1], found[2]), []), query, end={})
        found = re.fullmatch(rf"/v1\.0/chats/{re.escape(CHAT)}/messages/([^/]+)/"
                             r"hostedContents/([^/]+)/\$value", path)
        if found:
            data = self.pictures.get(found[2])
            if data is None:
                return j(404, {"error": {"code": "NotFound"}})
            return 200, {"Content-Type": "image/png"}, data
        if path == f"/v1.0/chats/{CHAT}/messages":
            items = sorted(self.chat.values(), key=lambda m: m["lastModifiedDateTime"],
                           reverse=True)
            wanted = query.get("$filter", [""])[0]
            if wanted:
                since = wanted.split(" gt ", 1)[1]
                items = [m for m in items if m["lastModifiedDateTime"] > since]
            return self._page(base, items, query, end={})
        return j(404, {"error": {"code": "NotFound"}})

    def gets(self) -> list[str]:
        return [url for method, url in self.calls if method == "GET"]


def audience() -> LiveSourceAudience:
    return LiveSourceAudience(
        {"teams:*": ["svc:teams-capture", "staff:teams-member", "staff:teams-outsider",
                     "staff:cos", "staff:vince"]},
        tenant="plx", classifications={"teams:*": "restricted"},
        identities={"staff:teams-member": [COS, VINCE], "staff:cos": [U_COS],
                    "staff:vince": [U_VINCE],
                    "staff:teams-outsider": ["outsider@petrasoap.com"]})


def scope(allowlist: tuple[str, ...] = (COS, VINCE), **caps) -> TeamsScope:
    """The test scope: every conversation is read every run (``refresh_hours`` 0) unless
    a test sets the schedule's own window."""
    return TeamsScope({"schema": capture_teams.SCOPE_SCHEMA,
                       "members": [{"address": COS, "joined_teams": True}],
                       "member_chats": "mail_allowlist", "refresh_hours": 0, **caps},
                      allowlist=MailScope(allowlist))


def confirm(state_home: str | dict, channels: list[str], chats: list[str] = (CHAT,)) -> Path:
    """Write the human content confirmation (as a person would, beside the census) into
    the injected check state of ``state_home`` ($XDG_STATE_HOME, or the whole environment):
    ``channels`` of TEAM and ``chats``. The directories it makes are 0700, as the CLI's."""
    env = state_home if isinstance(state_home, dict) else {**ENV, "XDG_STATE_HOME": state_home}
    path = capture_teams.confirmation_path(capture_teams.default_state_dir(env, injected=True))
    for parent in reversed(path.parents):
        if not parent.exists():
            parent.mkdir(mode=0o700)
    path.write_text(json.dumps({
        "schema": capture_teams.CONFIRMATION_SCHEMA, "confirmed_by": "owner",
        "confirmed_at": "2026-10-21",
        "channels": [{"team_id": TEAM, "channel_id": c} for c in channels],
        "chats": list(chats)}), encoding="utf-8")
    return path


def chat_listings(graph: FakeTeamsGraph) -> set[str]:
    """The user ids whose chats were listed."""
    return {m[1] for u in graph.gets()
            if (m := re.fullmatch(r"/v1\.0/users/([^/]+)/chats", unquote(urlsplit(u).path)))}


class CaptureCase(unittest.TestCase):
    def setUp(self) -> None:
        # removed last, after every cleanup a subclass adds (its runtime and hosts close
        # first), and again while a warm-up they left running still writes into it
        self.tmp = tmpdirs.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.graph = FakeTeamsGraph()
        self.graph.post_root(GENERAL, "1001", replies=2)
        self.graph.post_root(GENERAL, "1002")
        self.graph.post_root(PRIVATE, "2001", "Board-only pricing")
        self.graph.post_chat("3001")
        self.graph.post_chat("3002", "second")
        self.audience = audience()
        self.store = open_store(self.tmp.name, self.audience)
        api, self.transport = graph_read.build_graph(ENV, sender=self.graph, capture=True)
        self.capture = TeamsCapture(self.store, api, self.audience, CAPTURE)

    def tearDown(self) -> None:
        self.store.close()

    def unit(self, thread: str) -> tuple[str, str]:
        if thread == CHAT:
            return "teams_chat", Conversation("chat", CHAT).unit
        return "teams_channel", Conversation("channel", thread, TEAM).unit

    def visible(self, actor: Actor, thread: str) -> list[dict]:
        """The messages of a conversation the actor sees (not its own record)."""
        return [r for r in self.store.records(actor, *self.unit(thread))["items"]
                if f"/{capture_teams.CONVERSATION}@" not in r["citation"]]

    def conversation(self, actor: Actor, thread: str) -> list[dict]:
        """The conversation's own record as the actor sees it (none, or one)."""
        return [r for r in self.store.records(actor, *self.unit(thread))["items"]
                if f"/{capture_teams.CONVERSATION}@" in r["citation"]]

    def by_kind(self, run: dict) -> dict[str, dict]:
        return {f"{c['kind']}:{c['membership']}": c for c in run["conversations"]}

    def retry_passed(self) -> None:
        """Every conversation's Retry-After (429/503) is over: it is due again."""
        state = json.loads(self.store.state(capture_teams.SEEN) or "{}")
        for entry in (state.get("units") or {}).values():
            entry.pop("retry", None)
        self.store.set_state(capture_teams.SEEN, json.dumps(state))


class GetOnlyTests(CaptureCase):
    def test_pictures_pasted_into_a_message_are_kept_and_said_for_its_members_only(self):
        """12-15: an image-only chat message reached Ask as an empty message (the capture
        never read a message's hosted contents). Its pictures are fetched within the run's
        bound, kept beside it, said in its text as [image n], and read only through the
        message's own door: a member sees them, an outsider does not."""
        from integrations import teams_hosted as th
        self.graph.epoch = datetime.now(timezone.utc) - timedelta(days=2)
        src = ("https://graph.microsoft.com/v1.0/chats/" + CHAT + "/messages/3003/"
               "hostedContents/{}/$value")
        self.graph.post_chat("3003", "".join(f'<img src="{src.format(c)}">'
                                             for c in ("aWQ9b25l", "aWQ9dHdv", "aWQ9b25l")))
        png = b"\x89PNG\r\n\x1a\n" + b"x" * 64
        self.graph.pictures = {"aWQ9b25l": png, "aWQ9dHdv": png + b"2"}
        with mock.patch.object(th, "PER_RUN", 1):
            first = self.capture.run(scope())
        chat = self.by_kind(first)["chat:oneOnOne"]["counts"]
        self.assertEqual((chat["hosted_stored"], chat["hosted_waiting"]), (1, 1), chat)  # bounded
        second = TeamsCapture(self.store, self.capture.api, self.audience, CAPTURE).run(scope())
        self.assertEqual(self.by_kind(second)["chat:oneOnOne"]["counts"]["hosted_stored"], 1)
        shown = next(r for r in self.visible(MEMBER, CHAT) if r["row"]["id"] == "3003")
        self.assertEqual(shown["row"]["body_text"], "[image 1] [image 2] [image 1]")
        handle = shown["citation"]
        opens = {actor: (lambda h, a=actor: bool(self.store.resolve(h, a).get("ok")))
                 for actor in (MEMBER, OUTSIDER)}
        name, data = th.read(self.tmp.name, handle + "#image=2", opens[MEMBER])
        self.assertEqual((name, data), ("teams-image-2.png", png + b"2"))
        with self.assertRaises(th.NotOpen) as refused:
            th.read(self.tmp.name, handle + "#image=1", opens[OUTSIDER])
        self.assertEqual(str(refused.exception), "message_not_open")
        # the dry run counts what is kept and due, and the bytes measured
        plan = th.plan(self.tmp.name)
        self.assertEqual((plan["messages"], plan["pictures"], plan["kept"], plan["due"]),
                         (1, 2, 2, 0))
        self.assertEqual(plan["kept_bytes"], 2 * len(png) + 1)

    def test_a_picture_follows_its_message_door_and_its_retention(self):
        """A member added to the chat after a message reads its pictures only when his
        visible history covers it (the message's own rule); a picture whose message the
        store no longer holds is deleted on the next run (kept as long as its message)."""
        from integrations import teams_hosted as th
        self.graph.epoch = datetime.now(timezone.utc) - timedelta(days=2)
        src = (f"https://graph.microsoft.com/v1.0/chats/{CHAT}/messages/3003/hostedContents/"
               "aWQ9b25l/$value")
        self.graph.post_chat("3003", f'<img src="{src}">')
        self.graph.pictures = {"aWQ9b25l": b"\x89PNG\r\n\x1a\npic"}
        self.graph.chat_members.append((U_VINCE, VINCE))
        made = self.graph.chat["3003"]["createdDateTime"]
        opens = lambda h: bool(self.store.resolve(h, VINCE_ONLY).get("ok"))  # noqa: E731
        for start, sees in (("2030-01-01T00:00:00Z", False), (FULL_HISTORY, True)):
            self.graph.history[U_VINCE] = start
            self.capture.run(scope())
            handle = next(r["citation"] for r in self.visible(COS_ONLY, CHAT)
                          if r["row"]["id"] == "3003")
            with self.subTest(start=start, created=made):
                if sees:
                    self.assertEqual(th.read(self.tmp.name, handle + "#image=1", opens)[1],
                                     b"\x89PNG\r\n\x1a\npic")
                else:
                    with self.assertRaises(th.NotOpen):
                        th.read(self.tmp.name, handle + "#image=1", opens)
        # retention: a picture of a message the store no longer holds goes on the next run
        pictures = th.HostedStore(th.path_of(self.tmp.name))
        pictures.note("teams-chat://gone%3Athread/9999", 1, "aWQ9Z29uZQ", kind="teams_chat",
                      unit="teams:chat:gone", created_at=None, status="stored",
                      acl=None, data=b"x", now="2026-12-15T00:00:00Z")
        pictures.close()
        run = TeamsCapture(self.store, self.capture.api, self.audience, CAPTURE).run(scope())
        self.assertEqual(sum(c["counts"]["hosted_pruned"] for c in run["conversations"]), 1)
        pictures = th.HostedStore(th.path_of(self.tmp.name), read_only=True)
        self.addCleanup(pictures.close)
        self.assertEqual(pictures.stats()["pictures"]["stored"]["n"], 1)   # 3003's stays

    def test_the_pictures_store_has_the_capture_stores_modes_for_the_apis_group(self):
        """The capture (plx-ingest's user) writes hosted.sqlite; Ask reads it as the API's
        own user through the shared state group. In the shared state's setgid directory the
        pictures store and its -wal/-shm are group read-write exactly as the Teams capture
        store beside it is (``capture_store.keep_store_modes``); others get nothing; outside
        a setgid directory owner-only."""
        import os
        import stat
        from integrations import teams_hosted as th
        state = Path(self.tmp.name) / "shared"
        (state / capture_teams.STORE_DIR).mkdir(parents=True)
        shared = state / capture_teams.STORE_DIR
        os.chmod(shared, 0o2770)              # g+rwxs: as api_user_setup.sh makes it
        old = os.umask(0o077)                 # the host units' UMask
        try:
            capture = open_store(state, self.audience)
            pictures = th.HostedStore(th.path_of(state))
            pictures.note("teams-chat://x/1", 1, "aWQ9b25l", kind="teams_chat", unit="u",
                          created_at=None, status="stored", acl=None, data=b"png",
                          now="2026-12-16T00:00:00Z")
        finally:
            os.umask(old)
        self.addCleanup(capture.close)
        self.addCleanup(pictures.close)
        group = os.stat(shared).st_gid
        for suffix in ("", "-wal", "-shm"):
            mine = Path(f"{th.path_of(state)}{suffix}")
            theirs = Path(f"{shared / 'capture.db'}{suffix}")
            with self.subTest(file=mine.name):
                self.assertEqual(stat.S_IMODE(mine.stat().st_mode), 0o660)
                self.assertEqual(stat.S_IMODE(mine.stat().st_mode),
                                 stat.S_IMODE(theirs.stat().st_mode))
                self.assertEqual(mine.stat().st_gid, group)   # the state group reads it
        # outside the shared state: owner only
        private = Path(self.tmp.name) / "private"
        own = th.HostedStore(th.path_of(private))
        self.addCleanup(own.close)
        self.assertEqual(stat.S_IMODE(th.path_of(private).stat().st_mode), 0o600)

    def test_a_message_held_before_its_pictures_were_said_is_saved_again_with_them(self):
        from integrations import teams_hosted as th
        self.graph.epoch = datetime.now(timezone.utc) - timedelta(days=2)
        src = (f"https://graph.microsoft.com/v1.0/chats/{CHAT}/messages/3003/hostedContents/"
               "aWQ9b25l/$value")
        self.graph.post_chat("3003", f'<img src="{src}">')
        self.graph.pictures = {"aWQ9b25l": b"\x89PNG\r\n\x1a\nold"}
        with mock.patch.object(capture_teams, "html_text", lambda content: ""), \
                mock.patch.object(th, "PER_RUN", 0):
            self.capture.run(scope())          # held as before: no text, nothing fetched
        held = next(r for r in self.visible(MEMBER, CHAT) if r["row"]["id"] == "3003")
        self.assertEqual(held["row"]["body_text"], "")
        self.graph.chat.clear()                # an old message: not listed again
        run = TeamsCapture(self.store, self.capture.api, self.audience, CAPTURE).run(scope())
        counts = self.by_kind(run)["chat:oneOnOne"]["counts"]
        self.assertEqual((counts["hosted_text_saved"], counts["hosted_stored"]), (1, 1))
        again = next(r for r in self.visible(MEMBER, CHAT) if r["row"]["id"] == "3003")
        self.assertEqual(again["row"]["body_text"], "[image 1]")

    def test_every_request_is_a_grammar_get_and_writes_are_refused(self):
        run = self.capture.run(scope())
        self.assertTrue(run["complete"], run)
        methods = {m for m, _u in self.graph.calls}
        self.assertEqual(methods, {"GET", "POST"})
        self.assertTrue(all(urlsplit(u).hostname == "login.microsoftonline.com"
                            for m, u in self.graph.calls if m == "POST"))
        ops = {grammar.match("graph.microsoft.com", urlsplit(u).path) for u in self.graph.gets()}
        self.assertNotIn(None, ops)
        self.assertLessEqual({"graph.channel_messages_delta", "graph.channel_message_replies",
                              "graph.chat_messages", "graph.team_members",
                              "graph.channel_members", "graph.chat_members"}, ops)
        messages = Conversation("channel", GENERAL, TEAM).url("graph.channel_messages_delta")
        for method in ("POST", "PATCH", "DELETE"):
            with self.assertRaises(ReadOnlyGuardError):
                check_request(method, messages.replace("/delta", ""), environ={})
        for path in (f"/v1.0/teams/{TEAM}/channels/{GENERAL}/messages/1001/replies/post",
                     f"/v1.0/chats/{CHAT}/sendActivityNotification"):
            with self.assertRaises(ReadOnlyGuardError, msg=path):
                check_request("GET", "https://graph.microsoft.com" + path, environ={})


class ChatScopeTests(CaptureCase):
    def test_chats_are_read_for_exactly_the_allowlisted_accounts(self):
        # The shipped scopes name no chat account: they derive them from the allowlist.
        builtin = MailScope.builtin()
        for path in (capture_teams.DEFAULT_SCOPE,
                     ROOT / "examples" / "teams_capture_scope.live-check.json"):
            chats = {a for a, _joined, with_chats in TeamsScope.from_file(path).members
                     if with_chats}
            self.assertEqual(chats, set(builtin.addresses), path)
            self.assertFalse(chats & builtin.excluded, path)
        # The same scope document follows the allowlist it is given, on the wire too.
        self.capture.run(scope())
        self.assertEqual(chat_listings(self.graph), {U_COS, U_VINCE})
        self.graph.calls.clear()
        self.capture.run(scope(allowlist=(COS,)))
        self.assertEqual(chat_listings(self.graph), {U_COS})
        # The shipped scope sets no conversation cap; an invalid one fails closed.
        self.assertIsNone(TeamsScope.from_file(capture_teams.DEFAULT_SCOPE).max_conversations)
        for bad in (0, True, "5", 1_000_001):
            with self.assertRaises(capture_teams.TeamsCaptureError):
                scope(max_conversations=bad)

    def test_an_unknown_or_unbounded_chat_scope_fails_closed(self):
        base = {"schema": capture_teams.SCOPE_SCHEMA, "members": [{"address": COS}]}
        for document, allowlist, code in (
                ({**base, "member_chats": "everyone"}, MailScope([COS]),
                 "scope_member_chats_invalid"),
                ({**base, "members": [{"address": COS, "chats": True}]}, MailScope([COS]),
                 "scope_member_invalid"),          # no second, hand-kept list of chat accounts
                ({**base, "member_chats": "mail_allowlist"}, MailScope.unrestricted(),
                 "scope_member_chats_unbounded")):
            with self.subTest(code), self.assertRaises(capture_teams.TeamsCaptureError) as err:
                TeamsScope(document, allowlist=allowlist)
            self.assertEqual(err.exception.code, code)


class ScheduleTests(CaptureCase):
    """No fixed cap: every run reads the conversations due, most due first (``_schedule``),
    keyed on the store's ledger, so every conversation found is read within
    ``refresh_hours`` and the oldest membership is refreshed first."""

    def channels(self, threads: list[str]) -> None:
        self.graph.channel_types = dict.fromkeys(threads, "standard")
        for thread in threads:
            self.graph.roots.setdefault(thread, {})
            self.graph.changed.setdefault(thread, {})

    def listed(self) -> list[str]:
        """The conversations whose messages the last run listed."""
        return [m[1] for u in self.graph.gets() if (m := re.fullmatch(
            r"/v1\.0/(?:teams/[^/]+/channels|chats)/([^/]+)/messages(?:/delta)?",
            unquote(urlsplit(u).path)))]

    def run_until_complete(self, cap: int | None, total: int, change=None
                           ) -> list[list[str]]:
        reads: list[list[str]] = []
        for _ in range(total + 2):
            self.graph.calls.clear()
            run = self.capture.run(scope(refresh_hours=12,
                                         **({"max_conversations": cap} if cap else {})))
            reads.append(self.listed())
            found = sorted(self.graph.channel_types) + [CHAT]
            discovery = run["discovery"]
            self.assertEqual(discovery["discovered_total"], len(found))
            # Only the conversations due are read, each once.
            self.assertEqual(len(set(reads[-1])), len(reads[-1]))
            self.assertEqual([self.unit(t)[1] for t in reads[-1]],
                             [c["unit"] for c in run["conversations"]])
            unread = set(found) - {t for r in reads for t in r}
            self.assertEqual(discovery["unvisited"], len(unread))
            self.assertEqual(run["complete"], not unread)
            if not unread:
                return reads
            if change:
                change(len(reads))
        self.fail(f"discovery never complete in {len(reads)} runs")

    def ledger(self) -> dict:
        return json.loads(self.store.state(capture_teams.SEEN))["units"]

    def age(self, thread: str, *, seen: float | None = None, acl: float | None = None,
            activity: float | None = None) -> None:
        """Date a conversation's last settled read, membership or newest message back by
        that many hours."""
        now = datetime.now(timezone.utc)

        def ago(hours: float) -> str:
            return (now - timedelta(hours=hours)).strftime("%Y-%m-%dT%H:%M:%S.%fZ")
        kind, unit = self.unit(thread)
        ledger = self.ledger()
        entry = ledger.setdefault(unit, {})
        for key, hours in (("seen", seen), ("activity", activity)):
            if hours is not None:
                entry[key] = ago(hours)
        self.store.set_state(capture_teams.SEEN, json.dumps(
            {"version": capture_teams.SEEN_VERSION, "units": ledger}))
        if acl is not None:
            with sqlite3.connect(self.store.path) as db:
                db.execute("UPDATE unit_acl SET recorded_at = ? WHERE kind = ? AND unit = ?",
                           (ago(acl), kind, unit))

    def test_runs_read_every_conversation_at_any_cardinality_with_or_without_a_cap(self):
        for total in (1, 10, 60):
            for cap in (None, 4):
                with self.subTest(total=total, cap=cap):
                    self.tearDown()
                    self.setUp()
                    self.channels([f"19:rot{n:03d}@thread.tacv2" for n in range(total - 1)])
                    reads = self.run_until_complete(cap, total)
                    self.assertEqual(sorted(t for r in reads for t in r),
                                     sorted([*self.graph.channel_types, CHAT]))
                    self.assertEqual(len(reads), 1 if cap is None else -(-total // cap))
                    # Read within refresh_hours: the next run has nothing due.
                    self.graph.calls.clear()
                    run = self.capture.run(scope(refresh_hours=12, **(
                        {"max_conversations": cap} if cap else {})))
                    self.assertEqual((self.listed(), run["complete"]), ([], True))
                    self.assertEqual(run["sweep"]["never_read"], 0)

    def test_the_oldest_membership_goes_first_then_the_active_then_the_longest_unseen(self):
        threads = [f"19:rot{n:03d}@thread.tacv2" for n in range(8)]
        self.channels(threads)
        self.run_until_complete(None, 9)
        acl_old, acl_older, active_new, active_old, stale, staler = threads[:6]
        self.age(acl_old, acl=37)          # past 3/4 of the 48-hour bound
        self.age(acl_older, acl=47)
        self.age(active_new, activity=1)
        self.age(active_old, activity=100)
        self.age(stale, seen=13, acl=13)   # past refresh_hours (12)
        self.age(staler, seen=30, acl=30)
        self.graph.calls.clear()
        run = self.capture.run(scope(refresh_hours=12))
        self.assertEqual(self.listed(), [acl_older, acl_old, active_new, active_old, staler,
                                         stale])
        self.assertTrue(run["complete"])
        self.assertLess(run["sweep"]["membership_oldest_hours"], 1)
        self.assertEqual(run["sweep"]["membership_past_bound"], 0)
        # Under a cap the membership past the bound is still read first.
        self.age(acl_old, acl=49)
        self.age(staler, seen=30, acl=30)
        self.graph.calls.clear()
        run = self.capture.run(scope(refresh_hours=12, max_conversations=1))
        self.assertEqual(self.listed(), [acl_old])
        self.assertIn("cap:conversation_cap", run["discovery"]["reasons"])

    def test_a_chat_whose_members_graph_changed_is_read_again_first(self):
        self.capture.run(scope(refresh_hours=12))
        later = (datetime.now(timezone.utc) + timedelta(minutes=5)).strftime(
            "%Y-%m-%dT%H:%M:%S.000Z")
        self.graph.chat_updated = later
        self.graph.calls.clear()
        self.capture.run(scope(refresh_hours=12))
        self.assertEqual(self.listed(), [CHAT])   # the channels are fresh and wait
        self.assertIn("lastUpdatedDateTime", unquote(next(
            u for u in self.graph.gets() if u.split("?")[0].endswith("/chats"))))

    def preview(self, minutes: float) -> None:
        """The chat listing's last message preview, created that many minutes ago
        (body, sender and id are what Graph sends; the capture keeps none of them)."""
        created = (datetime.now(timezone.utc) - timedelta(minutes=minutes)).strftime(
            "%Y-%m-%dT%H:%M:%S.%fZ")
        self.graph.chat_preview = {"id": "1700000000000", "createdDateTime": created,
                                   "isDeleted": False, "messageType": "message",
                                   "body": {"contentType": "text", "content": PREVIEW_TEXT},
                                   "from": {"user": {"id": U_VINCE}}}

    def test_a_dormant_chat_with_a_message_newer_than_any_held_is_due_on_the_next_run(self):
        """lastUpdatedDateTime does not move on a new message (live 2026-11-16): the
        listing's lastMessagePreview does, so the first message of a dormant chat is read
        on the next run, not after refresh_hours; an older or null preview keeps the old
        rule, and the preview's body never reaches the store or the report."""
        self.capture.run(scope(refresh_hours=12))
        self.age(CHAT, seen=3, activity=200)          # dormant: read 3 h ago, quiet 8 days
        cases = (("newer", lambda: self.preview(5), [CHAT]),
                 ("older than the last read", lambda: self.preview(4 * 60), []),
                 ("older than the newest held", lambda: self.preview(201 * 60), []),
                 ("null", lambda: setattr(self.graph, "chat_preview", None), []),
                 ("absent", lambda: setattr(self.graph, "chat_preview", "absent"), []),
                 ("malformed", lambda: setattr(self.graph, "chat_preview",
                                                {"createdDateTime": "yesterday"}), []),
                 ("not an object", lambda: setattr(self.graph, "chat_preview", "x"), []))
        for name, setup, due in cases:
            with self.subTest(name):
                setup()
                self.capture.previews.clear()
                self.age(CHAT, seen=3, activity=200)
                self.graph.calls.clear()
                run = self.capture.run(scope(refresh_hours=12))
                self.assertEqual(self.listed(), due)   # the channels are fresh and wait
                self.assertEqual(run["discovery"]["chat_previews"],
                                 1 if name in ("newer", "older than the last read",
                                               "older than the newest held") else 0)
                listing = unquote(next(u for u in self.graph.gets()
                                       if u.split("?")[0].endswith("/chats")))
                self.assertIn("$expand=lastMessagePreview", listing)
        # Past refresh_hours a null preview still falls back to the dormant rotation.
        self.graph.chat_preview = None
        self.age(CHAT, seen=13, acl=13, activity=200)
        self.graph.calls.clear()
        self.capture.run(scope(refresh_hours=12))
        self.assertEqual(self.listed(), [CHAT])
        self.preview(1)
        run = self.capture.run(scope(refresh_hours=12))
        stored = b"".join(path.read_bytes() for path in Path(self.store.path).parent.rglob("*")
                          if path.is_file())
        self.assertNotIn(PREVIEW_TEXT.encode(), stored)
        self.assertNotIn(PREVIEW_TEXT, json.dumps(run, default=str))

    def test_a_preview_read_is_repeated_only_within_the_skew_then_waits(self):
        """A preview newer than the newest message held (a system event the capture does
        not keep, or a read that raced Graph's indexing) stays due only until the last
        settled read is PREVIEW_SKEW past it: bounded re-reads, never every run."""
        self.capture.run(scope(refresh_hours=12))
        skew = capture_teams.PREVIEW_SKEW.total_seconds() / 60
        self.preview(skew + 30)
        for seen_minutes, due in ((skew + 31, [CHAT]), (31, [CHAT]), (29, []), (5, [])):
            with self.subTest(seen_minutes=seen_minutes):
                # Read seen_minutes ago; the preview is skew + 30 minutes old.
                self.age(CHAT, seen=seen_minutes / 60, activity=200)
                self.graph.calls.clear()
                self.capture.run(scope(refresh_hours=12))
                self.assertEqual(self.listed(), due)

    def test_the_expanded_chat_listing_pages_through_the_guard(self):
        """The expanded listing's nextLink repeats $select and $expand: the GET-only
        guard follows it, and a preview on a later page still makes the chat due."""
        found = self.capture.run(scope(refresh_hours=12))["discovery"]["discovered_total"]
        self.age(CHAT, seen=3, activity=200)
        self.graph.chat_listing_pad = 2
        self.preview(5)
        self.graph.calls.clear()
        run = self.capture.run(scope(refresh_hours=12))
        listings = [unquote(u) for u in self.graph.gets()
                    if u.split("?")[0].endswith(f"/users/{U_COS}/chats")]
        self.assertEqual(len(listings), 3)
        self.assertTrue(all("$expand=lastMessagePreview" in u for u in listings))
        self.assertEqual(run["discovery"]["discovered_total"], found)
        self.assertEqual(run["discovery"]["status"], "complete")
        self.assertEqual(self.listed(), [CHAT])

    def test_a_refused_expanded_listing_falls_back_to_the_plain_listing(self):
        """Graph refusing the expand for a member never drops their chats: the same
        listing is read without it on that run, counted, and the chat is still found and
        captured (a new chat is read; scheduling falls back to the rules without previews)."""
        self.preview(5)
        for status in (400, 403, 500):
            with self.subTest(status=status):
                self.tearDown()
                self.setUp()
                self.graph.post_chat("3001")
                self.preview(5)
                self.graph.chat_expand_status = status
                run = self.capture.run(scope(refresh_hours=12))
                listings = [unquote(u) for u in self.graph.gets()
                            if u.split("?")[0].endswith(f"/users/{U_COS}/chats")]
                self.assertEqual(["$expand" in u for u in listings], [True, False])
                self.assertIn(CHAT, self.listed())
                self.assertEqual((run["discovery"]["chat_preview_fallbacks"],
                                  run["discovery"]["chat_previews"],
                                  run["discovery"]["status"]), (1, 0, "complete"))
                self.assertEqual(run["discovery"]["reasons"], [])
        # Without a refusal there is no fallback.
        self.graph.chat_expand_status = None
        run = self.capture.run(scope(refresh_hours=12))
        self.assertEqual(run["discovery"]["chat_preview_fallbacks"], 0)
        # Both listings refused: the member's chats part fails as before the expand.
        self.graph.forbidden.append(rf"/users/{U_COS}/chats$")
        run = self.capture.run(scope(refresh_hours=12))
        self.assertEqual(run["discovery"]["chat_preview_fallbacks"], 1)
        self.assertEqual(run["discovery"]["reasons"],
                         ["blocked:missing_permission:Chat.ReadBasic.All"])
        self.assertNotEqual(run["discovery"]["status"], "complete")

    def chat_listings(self) -> list[str]:
        return [unquote(u) for u in self.graph.gets()
                if u.split("?")[0].endswith(f"/users/{U_COS}/chats")]

    def test_a_chat_listing_is_never_cut_by_a_page_or_chat_bound(self):
        """Owner 11-23: a capture reads until the source sends no more pages. Every chat
        listing (discovery's, its plain fallback's and the census's) asks Graph for 50 a
        page and follows it to its end, however many pages: 2,101 pages (past the 2,000 the
        old bound allowed) is read whole, nothing is named capped, and the chat on the last
        page is discovered."""
        pages = 2_101
        self.graph.chat_listing_pad = pages - 1
        self.graph.calls.clear()
        run = self.capture.run(scope())
        listings = self.chat_listings()
        self.assertEqual(len(listings), pages)
        self.assertTrue(all("$top=50" in u and "$expand=lastMessagePreview" in u
                            for u in listings), listings[:1])
        found = run["discovery"]
        self.assertEqual(found["chat_listings_capped"], 0)
        self.assertFalse(any(r.startswith("cap:chat_listing") for r in found["reasons"]))
        self.assertEqual(found["status"], "complete")
        self.assertIn(CHAT, self.listed())
        census, _private = self.capture.census(scope(), [])
        self.assertEqual((census["chat_listings_capped"], census["chats"]), (0, 1))
        # The plain listing of a refused expand asks for 50 a page too.
        self.graph.chat_listing_pad = 0
        self.graph.chat_expand_status = 400
        self.graph.calls.clear()
        run = self.capture.run(scope())
        self.assertEqual(["$expand" in u for u in self.chat_listings()], [True, False])
        self.assertTrue(all("$top=50" in u for u in self.chat_listings()))
        self.assertEqual(run["discovery"]["chat_preview_fallbacks"], 1)

    def test_a_long_chat_listing_continues_in_guarded_segments_to_its_end(self):
        """Live 2026-11-17: one mailbox listed 2,608 chats over 66 pages at 50 a page, past
        the 50 pages of one guarded read. The listing continues from the nextLink left at
        the end of each segment and reads every chat once (discovery and the census), not
        cut and not counted as capped; a nextLink that loops back fails the member's
        listing (never a silent partial listing)."""
        per_page = [[f"19:vince{p:02d}x{i:02d}@thread.v2" for i in range(41 if p < 7 else 40)]
                    for p in range(65)]
        ids = [chat for page in per_page for chat in page]
        self.assertEqual((len(per_page) + 1, len(ids) + 1), (66, 2608))
        self.graph.chat_listing_pad, self.graph.chat_listing_ids = 65, per_page
        fallbacks: list[str] = []
        reasons: set[str] = set()
        listed, capped = self.capture._chat_listing(U_COS, reasons, fallbacks)
        found = [item["id"] for item in listed]
        self.assertEqual((len(self.chat_listings()), capped, reasons, fallbacks),
                         (66, False, set(), []))
        self.assertEqual(found, ids + [CHAT])
        census, _private = self.capture.census(scope(census={"max_chats": 1}), [])
        self.assertEqual((census["chats"], census["chat_listings_capped"]), (2608, 0))
        self.assertFalse(any(r.startswith("cap:chat_listing") for r in census["reasons"]))
        # A loop (page 60 links back to page 1) is refused, in segment two as in one.
        for loop_at in (60, 3):
            with self.subTest(loop_at=loop_at):
                self.graph.chat_listing_loop_at = loop_at
                self.graph.calls.clear()
                with self.assertRaisesRegex(capture_teams.SourceUnavailable, "loop"):
                    self.capture._chat_listing(U_COS, set(), [])
                # the expanded listing, then its plain fallback, each refused at the loop
                self.assertEqual(len(self.chat_listings()), 2 * (loop_at + 1))

    def test_a_census_cleared_content_run_schedules_on_the_census_listing_previews(self):
        """The CLI and the host read content only of what the census cleared, and that
        run lists no member's chats: the census's own listing carries the previews, so
        the first message of a dormant chat is read on the next invocation there too; a
        refused expand falls back in the census and is counted there."""
        self.capture.run(scope(refresh_hours=12))
        for expand_status, due, previews, fallbacks in ((None, [CHAT], 1, 0),
                                                        (403, [], 0, 1)):
            with self.subTest(expand_status=expand_status):
                self.graph.chat_expand_status = expand_status
                self.age(CHAT, seen=3, activity=200)
                self.preview(5)
                fresh = TeamsCapture(self.store, self.capture.api, self.audience, CAPTURE)
                census, private = fresh.census(scope(refresh_hours=12), [])
                self.assertEqual((census["chat_previews"], census["chat_preview_fallbacks"],
                                  census["chats"]), (previews, fallbacks, 1))
                content, _left = capture_teams.confirmed_scope(
                    scope(refresh_hours=12), private,
                    {"form": capture_teams.ALL_CENSUS_CLEARED})
                self.graph.calls.clear()
                run = fresh.run(content)
                self.assertEqual(self.chat_listings(), [])   # the content run lists none
                self.assertEqual(self.listed(), due)
                self.assertEqual(run["discovery"]["chat_previews"], previews)

    def test_the_ledger_keys_on_ids_so_added_or_removed_conversations_skip_nothing(self):
        threads = [f"19:rot{n:03d}@thread.tacv2" for n in range(1, 10)]
        self.channels(threads)
        # An unreadable ledger starts over: nothing counts as read.
        self.store.set_state(capture_teams.SEEN, "{not json")
        added, removed = "19:rot000@thread.tacv2", "19:rot009@thread.tacv2"

        def change(runs: int) -> None:
            if runs == 1:
                self.channels([added] + [t for t in threads if t != removed])
        reads = self.run_until_complete(4, len(threads) + 2, change)
        channels = [t for r in reads for t in r if t != CHAT]
        self.assertIn(added, channels)
        self.assertLessEqual(set(self.graph.channel_types), set(channels))
        # A ledger of another layout claims nothing read: every conversation is due.
        self.store.set_state(capture_teams.SEEN, json.dumps(
            {"units": {self.unit(t)[1]: {"seen": "2099-01-01T00:00:00.000000Z"}
                       for t in [*self.graph.channel_types, CHAT]}}))
        self.graph.calls.clear()
        self.capture.run(scope(refresh_hours=12))
        self.assertEqual(len(self.listed()), len(self.graph.channel_types) + 1)

    def test_a_conversation_cut_short_keeps_the_pass_open_until_its_read_completes(self):
        threads = [f"19:rot{n:03d}@thread.tacv2" for n in range(8)]
        self.channels(threads)
        cut = threads[5]
        self.graph.post_root(cut, "5001", replies=2)
        cut_unit = self.unit(cut)[1]
        for _ in range(3):   # over the reply cap every run: read again, never complete
            run = self.capture.run(scope(refresh_hours=12, max_replies_per_message=1))
            read = {c["unit"]: c for c in run["conversations"]}
            self.assertEqual(read[cut_unit]["reasons"], ["cap:reply_cap"])
            self.assertEqual((run["complete"], run["discovery"]["unvisited"]), (False, 1))
        run = self.capture.run(scope(refresh_hours=12))   # the cap fits: the pass completes
        self.assertEqual([c["unit"] for c in run["conversations"]], [cut_unit])
        self.assertEqual((run["complete"], run["discovery"]["unvisited"]), (True, 0))
        self.assertEqual(len(self.visible(MEMBER, cut)), 3)   # the root and both replies

    def test_a_reply_added_to_an_older_root_is_read_on_the_next_round(self):
        # Messages dated now: the root is active, its replies are listed again each round.
        now = datetime.now(timezone.utc) - timedelta(hours=1)
        self.graph._stamp = lambda: (now + timedelta(seconds=len(self.graph.calls))
                                     ).strftime("%Y-%m-%dT%H:%M:%S.000Z")
        self.graph.post_root(GENERAL, "1003", "fresh root")
        self.capture.run(scope(refresh_hours=12))
        self.assertEqual(len([r for r in self.visible(MEMBER, GENERAL)
                              if r["row"]["reply_to_id"] == "1003"]), 0)
        # Graph's delta lists no root (only a reply was added): the reply is read anyway.
        self.graph.replies[(GENERAL, "1003")] = [self.graph.message(
            "10031", "late reply", channel=GENERAL, reply_to="1003")]
        self.age(GENERAL, seen=13)
        run = self.capture.run(scope(refresh_hours=12))
        general = [c for c in run["conversations"] if c["unit"] == self.unit(GENERAL)[1]][0]
        self.assertEqual(general["round"], "incremental")
        self.assertGreater(general["counts"]["replies_read"], 0)
        self.assertEqual([r["row"]["id"] for r in self.visible(MEMBER, GENERAL)
                          if r["row"]["reply_to_id"] == "1003"], ["10031"])


class PagingTests(CaptureCase):
    def test_caps_report_incomplete_and_the_next_runs_resume_then_read_deltas(self):
        tight = scope(page_size=1, max_pages_per_run=1)
        first = self.by_kind(self.capture.run(tight))
        general = first["channel:standard"]
        self.assertEqual((general["status"], general["reasons"], general["round"]),
                         ("incomplete", ["cap:page_cap"], "full"))
        self.assertEqual(general["counts"]["pages"], 1)
        runs = [self.capture.run(tight) for _ in range(3)]
        self.assertEqual(self.by_kind(runs[0])["channel:standard"]["resumed_from"], "cursor")
        last = self.by_kind(runs[-1])
        self.assertTrue(all(c["status"] == "complete" for c in last.values()), last)
        self.assertEqual(len(self.visible(MEMBER, GENERAL)), 4)   # 2 roots + 2 replies
        self.assertEqual(len(self.visible(MEMBER, CHAT)), 2)
        full_chat = next(u for u in self.graph.gets() if f"/chats/{CHAT}/messages" in unquote(u))
        self.assertIn("$orderby=lastModifiedDateTime desc", unquote(full_chat).replace("+", " "))
        # New messages: the channel reads only the change since its delta link and the
        # chat only messages modified since its high-water.
        self.graph.post_root(GENERAL, "1003")
        self.graph.post_chat("3003")
        delta = self.by_kind(self.capture.run(scope()))
        for key in ("channel:standard", "chat:oneOnOne"):
            self.assertEqual((delta[key]["status"], delta[key]["round"],
                              delta[key]["counts"]["versions_new"]),
                             ("complete", "incremental", 1), key)
        self.assertEqual(delta["channel:standard"]["counts"]["messages_read"], 1)
        # The chat re-reads its overlap (the newest captured message), not its history.
        self.assertEqual(delta["chat:oneOnOne"]["counts"]["messages_read"], 2)

    def test_a_capped_full_round_whose_cursor_expired_restarts_in_full(self):
        tight = scope(page_size=1, max_pages_per_run=1)
        self.capture.run(tight)
        cursor = self.store.run(*self.unit(GENERAL))["cursor"]
        self.assertIn("skiptoken", cursor)
        self.graph.expired.add(cursor)
        general = self.by_kind(self.capture.run(scope()))["channel:standard"]
        self.assertEqual((general["status"], general["round"],
                          general["counts"]["round_restarts"]), ("complete", "full", 1), general)
        self.assertEqual(len(self.visible(MEMBER, GENERAL)), 4)

    def test_a_reply_cap_keeps_the_channel_incomplete_until_the_cap_fits(self):
        run = self.by_kind(self.capture.run(scope(max_replies_per_message=1)))
        self.assertEqual(run["channel:standard"]["reasons"], ["cap:reply_cap"])
        again = self.by_kind(self.capture.run(scope(max_replies_per_message=1)))
        self.assertEqual(again["channel:standard"]["status"], "incomplete")
        fits = self.by_kind(self.capture.run(scope()))
        self.assertEqual(fits["channel:standard"]["status"], "complete")
        self.assertEqual(len(self.visible(MEMBER, GENERAL)), 4)


class AudienceTests(CaptureCase):
    def test_a_reader_outside_the_channel_sees_and_resolves_nothing(self):
        self.capture.run(scope())
        rows = self.visible(MEMBER, GENERAL)
        root = next(r for r in rows if r["key"]["id"] == "1001")
        self.assertEqual(root["row"]["body_text"], SECRET_TEXT)
        self.assertEqual(root["row"]["attachments"][0]["captured"], "reference_only")
        self.assertEqual(root["row"]["mentions"][0]["target_id"], U_VINCE)
        self.assertEqual(root["lineage"], "mail")
        private = self.visible(MEMBER, PRIVATE)          # vince is in the private channel
        self.assertEqual(len(private), 1)
        # cos is a team member but not in the private channel: granted the resource,
        # outside its membership -> no rows, no resolve, no complete view.
        self.assertEqual(self.visible(COS_ONLY, PRIVATE), [])
        self.assertEqual(len(self.visible(COS_ONLY, GENERAL)), 4)
        self.assertEqual(self.store.resolve(private[0]["citation"], COS_ONLY)["error"],
                         "not_visible")
        for thread in (GENERAL, PRIVATE, CHAT):
            self.assertEqual(self.visible(OUTSIDER, thread), [])
        self.assertFalse(self.store.completeness(OUTSIDER, *self.unit(GENERAL))["complete"])
        # The grant map alone never widens a conversation: no source_acl_required needed.
        self.assertTrue(self.audience.source_acl_required("teams:chat:" + CHAT))

    def test_a_chat_is_trimmed_to_its_members_though_every_allowlisted_account_is_read(self):
        self.capture.run(scope())
        self.assertIn(U_VINCE, chat_listings(self.graph))
        # cos's chat with a guest outside the allowlist: cos sees it, vince (allowlisted,
        # granted every chat, his own chats read) is not a member and sees nothing.
        rows = self.visible(COS_ONLY, CHAT)
        self.assertEqual(len(rows), 2)
        self.assertEqual(self.visible(VINCE_ONLY, CHAT), [])
        self.assertEqual(self.store.resolve(rows[0]["citation"], VINCE_ONLY)["error"],
                         "not_visible")
        self.assertIsNone(self.store.claim_rows(VINCE_ONLY)(rows[0]["citation"]))

    def test_a_chat_member_sees_no_message_from_before_his_visible_history(self):
        # Vince is added to the chat after its messages (3001 at 01:00:00.000, 3002 at
        # 01:10): his current visibleHistoryStartDateTime decides which he may read.
        self.graph.chat_members.append((U_VINCE, VINCE))
        cases = (("2030-01-01T00:00:00Z", set()),   # added without history
                 (None, set()),                       # start not reported: fails closed
                 ("2026-10-01T01:05:00Z", {"3002"}),  # history from between the two
                 (FULL_HISTORY, {"3001", "3002"}),    # the whole history
                 ("2026-10-01T01:00:00.000Z", {"3001", "3002"}),  # from 3001's instant on
                 ("2026-10-01T01:00:00.5Z", {"3002"}),            # same second, after 3001
                 ("2026-10-01T01:00:00.0000001Z", {"3002"}),      # 100 ns after it
                 ("2026-10-01T01:00:00.5xZ", set()),   # unreadable start: fails closed
                 ("2030-01-01T00:00:00Z", set()))     # re-added without history
        minted: set[str] = set()
        known = None
        for start, seen in cases:
            self.graph.history[U_VINCE] = start
            self.capture.run(scope())
            rows = {r["key"]["id"]: r["citation"] for r in self.visible(COS_ONLY, CHAT)}
            minted.update(rows.values())
            known = self.store.now() if start == FULL_HISTORY else known
            self.assertEqual(set(rows), {"3001", "3002"}, start)
            self.assertEqual({r["key"]["id"] for r in self.visible(VINCE_ONLY, CHAT)}, seen,
                             start)
            for message, handle in rows.items():
                self.assertEqual(self.store.resolve(handle, VINCE_ONLY)["ok"],
                                 message in seen, (start, message))
                self.assertEqual(self.store.claim_rows(VINCE_ONLY)(handle) is not None,
                                 message in seen, (start, message))
        # Re-added without history, he reads none of it through any handle minted while
        # his history covered it, nor in a past view: his current start decides.
        self.assertGreater(len(minted), 2)
        for handle in minted:
            self.assertEqual(self.store.resolve(handle, VINCE_ONLY)["error"], "not_visible")
            self.assertIsNone(self.store.claim_rows(VINCE_ONLY)(handle))
            self.assertTrue(self.store.resolve(handle, COS_ONLY)["ok"])
        past = {a: self.store.records(a, *self.unit(CHAT), as_known_at=known)["items"]
                for a in (VINCE_ONLY, COS_ONLY)}
        # Nor the chat's own record (its latest message is outside his history).
        self.assertEqual((len(past[VINCE_ONLY]), len(past[COS_ONLY])), (0, 3))
        self.assertEqual(sum(f"/{capture_teams.CONVERSATION}@" in r["citation"]
                             for r in past[COS_ONLY]), 1)

    def gap(self, relation: str) -> str | None:
        with TeamsCaptures(self.store.path) as captured:
            return captured.capture_gap(relation)

    def test_a_chat_whose_members_read_is_refused_is_excluded_and_never_complete(self):
        # A definitive answer (403 refused, 404 not a member any more or gone) drops the
        # membership read before; a transient one keeps it (TransientMembersReadTests).
        self.capture.run(scope())
        handles = [r["citation"] for r in self.visible(COS_ONLY, CHAT)]
        self.assertEqual(len(handles), 2)
        for status, state in ((404, "incomplete"), (403, "blocked")):
            with self.subTest(status):
                self.graph.failing = {rf"/chats/{re.escape(CHAT)}/members": status}
                run = self.capture.run(scope())
                chat = self.by_kind(run)["chat:oneOnOne"]
                self.assertEqual(chat["status"], state)
                self.assertIn("members_unread", chat["reasons"])
                self.assertFalse(run["complete"])
                self.assertFalse(self.store.operator_completeness(
                    CAPTURE, *self.unit(CHAT))["complete"])
                # The membership read before is not kept: no stale member reads the chat
                # (the only chat: nothing of its relation is projected).
                self.assertEqual(self.visible(COS_ONLY, CHAT), [])
                for handle in handles:
                    self.assertEqual(self.store.resolve(handle, COS_ONLY)["error"],
                                     "not_visible")
                self.assertEqual(self.gap("chatMessages"), "source_not_captured")
        self.graph.failing = {}
        chat = self.by_kind(self.capture.run(scope()))["chat:oneOnOne"]
        self.assertEqual((chat["status"], chat["round"]), ("complete", "full"))
        self.assertEqual(len(self.visible(COS_ONLY, CHAT)), 2)
        self.assertIsNone(self.gap("chatMessages"))

    def test_a_chat_hosted_in_another_tenant_is_not_readable_never_a_blocked_part(self):
        """Live 2026-10-27: Graph refuses (403) the messages of exactly the chats hosted
        in another tenant, though the app holds Chat.Read.All. Such a chat is settled as
        ``not_readable:other_tenant`` (nothing claimed captured, no blocked part); a 403
        on a chat of this tenant, or with the home tenant unknown, stays blocked."""
        api, _transport = graph_read.build_graph(ENV, sender=self.graph, capture=True)
        home = TeamsCapture(self.store, api, self.audience, CAPTURE,
                            home_tenant=ENV["MICROSOFT_GRAPH_TENANT_ID"].upper())
        self.graph.forbidden = [rf"/chats/{re.escape(CHAT)}/messages$"]
        self.graph.chat_tenant = "99999999-8888-7777-6666-555555555555"
        run = home.run(scope())
        chat = self.by_kind(run)["chat:oneOnOne"]
        self.assertEqual((chat["status"], chat["reasons"]),
                         ("not_readable", ["not_readable:other_tenant"]))
        self.assertEqual(run["blocked_upstream"], [])
        self.assertTrue(run["complete"], run)   # the channels read, the chat settled
        self.assertEqual(self.visible(COS_ONLY, CHAT), [])   # nothing claimed captured
        self.assertFalse(self.store.operator_completeness(
            CAPTURE, *self.unit(CHAT))["complete"])
        # Fail closed: the same refusal of a chat this tenant hosts, or with no home
        # tenant known, or with the chat's own record unread, is a blocked part.
        for case, capture, tenant, record in (
                ("hosted here", home, ENV["MICROSOFT_GRAPH_TENANT_ID"], True),
                ("home unknown", self.capture, "99999999-8888-7777-6666-555555555555", True),
                ("record unread", home, "99999999-8888-7777-6666-555555555555", False)):
            with self.subTest(case):
                self.graph.chat_tenant = tenant
                self.graph.failing = {} if record else {rf"/chats/{re.escape(CHAT)}$": 503}
                run = capture.run(scope())
                chat = self.by_kind(run)["chat:oneOnOne"]
                self.assertEqual((chat["status"], chat["reasons"]),
                                 ("blocked", ["blocked:missing_permission:Chat.Read.All"]))
                self.assertFalse(run["complete"])
                self.assertEqual({b["part"] for b in run["blocked_upstream"]},
                                 {"teams.chat_messages"})
        self.graph.failing = {}

    def test_an_empty_channel_whose_delta_link_graph_refuses_is_read_complete(self):
        """Live 2026-10-27: a channel with no message answers its delta with an empty
        page and a nextLink Graph refuses (HTTP 400). One page of its plain listing
        ($top=1) proves it empty: the round ends complete; a channel that does hold a
        message keeps the 400 as a source error."""
        empty = "19:empty0003@thread.tacv2"
        self.graph.channel_types[empty] = "standard"
        self.graph.roots[empty], self.graph.changed[empty] = {}, {}
        self.graph.refused_empty_delta.add(empty)
        for _ in range(2):   # and again: no delta link kept, a full round each run
            run = self.capture.run(scope())
            channel = next(c for c in run["conversations"]
                           if c["unit"] == Conversation("channel", empty, TEAM).unit)
            self.assertEqual((channel["status"], channel["reasons"], channel["round"]),
                             ("complete", [], "full"))
            self.assertTrue(run["complete"], run)
        listings = [u for u in self.graph.gets()
                    if grammar.match("graph.microsoft.com", urlsplit(u).path)
                    == "graph.channel_messages"]
        self.assertEqual(len(listings), 2)
        self.assertTrue(all(parse_qs(urlsplit(u).query) == {"$top": ["1"]} for u in listings))
        # A refused delta link of a channel the listing shows a message in: not empty.
        self.graph.roots[empty]["9001"] = self.graph.message("9001", "x", channel=empty)
        self.graph.refused_empty_delta.discard(empty)
        delta = Conversation("channel", empty, TEAM).url("graph.channel_messages_delta")
        self.graph.failing = {re.escape(urlsplit(delta).path) + "$": 400}
        run = self.capture.run(scope())
        channel = next(c for c in run["conversations"]
                       if c["unit"] == Conversation("channel", empty, TEAM).unit)
        self.assertEqual(channel["status"], "incomplete")
        self.assertTrue(any(r.startswith("source_error:") for r in channel["reasons"]))
        self.assertFalse(run["complete"])
        self.graph.failing = {}

    def test_a_channel_whose_members_read_is_refused_loses_its_membership(self):
        private_members = rf"/channels/{re.escape(PRIVATE)}/members"
        # Never read: the channel beside a settled one keeps its relation incomplete.
        self.graph.failing = {private_members: 503}
        run = self.by_kind(self.capture.run(scope()))
        self.assertEqual(run["channel:standard"]["status"], "complete")
        self.assertEqual(run["channel:private"]["status"], "incomplete")
        self.assertEqual(self.gap("channelMessages"), "source_capture_incomplete")
        self.graph.failing = {}
        self.retry_passed()
        self.capture.run(scope())
        handles = [r["citation"] for r in self.visible(VINCE_ONLY, PRIVATE)]
        self.assertEqual(len(handles), 1)
        # Read before, then gone (404): the former member loses it through the item gate.
        self.graph.failing = {private_members: 404}
        run = self.capture.run(scope())
        private = self.by_kind(run)["channel:private"]
        self.assertEqual((private["status"], private["reasons"][0]),
                         ("incomplete", "members_unread"))
        self.assertFalse(run["complete"])
        self.assertEqual(self.visible(VINCE_ONLY, PRIVATE), [])
        for handle in handles:
            self.assertEqual(self.store.resolve(handle, VINCE_ONLY)["error"], "not_visible")
            self.assertIsNone(self.store.claim_rows(VINCE_ONLY)(handle))
        self.assertEqual(self.gap("channelMessages"), "source_capture_incomplete")

    def test_a_capped_members_read_keeps_its_cap_reason_and_its_membership(self):
        run = self.by_kind(self.capture.run(scope(max_members=1)))
        for key in ("channel:standard", "chat:oneOnOne"):
            self.assertEqual((run[key]["status"], run[key]["reasons"]),
                             ("incomplete", ["cap:member_item_cap"]), key)
        self.assertEqual(len(self.visible(COS_ONLY, GENERAL)), 4)
        # A chat is cleared by the people-exclusion guard only on a whole member list.
        with self.assertRaises(capture_teams.CaptureError):   # never read, no membership
            self.visible(COS_ONLY, CHAT)

    def test_a_member_removed_from_the_team_stops_seeing_its_messages(self):
        self.capture.run(scope())
        self.assertEqual(len(self.visible(COS_ONLY, GENERAL)), 4)
        before = self.store.now()
        cited = [r["citation"] for r in self.visible(COS_ONLY, GENERAL)]
        self.graph.team_members = [(U_VINCE, VINCE)]
        run = self.by_kind(self.capture.run(scope()))
        self.assertEqual(run["channel:standard"]["counts"]["acl_refreshed"], 4)
        self.assertEqual(self.visible(COS_ONLY, GENERAL), [])
        self.assertEqual(len(self.visible(MEMBER, GENERAL)), 4)
        # History goes too: handles minted before the removal and past views.
        for handle in cited:
            self.assertEqual(self.store.resolve(handle, COS_ONLY)["error"], "not_visible")
            self.assertIsNone(self.store.claim_rows(COS_ONLY)(handle))
            self.assertTrue(self.store.resolve(handle, MEMBER)["ok"])
        self.assertEqual(self.store.records(COS_ONLY, *self.unit(GENERAL),
                                            as_known_at=before)["items"], [])

    def test_a_channel_of_unknown_membership_type_is_gated_by_its_own_members(self):
        self.graph.channel_types[PRIVATE] = None
        self.capture.run(scope())
        self.assertEqual(self.visible(COS_ONLY, PRIVATE), [])
        self.assertEqual(len(self.visible(MEMBER, PRIVATE)), 1)


class SteadyVersionTests(CaptureCase):
    """A message Graph lists again unchanged is not saved again (11-14/11-15: 360k chat
    versions in two days, 99.8% of an unchanged source version), and a real change still
    is."""

    CARD = "643f34e9a7a7459ca7681960421ad5a5"

    def versions(self, thread: str = CHAT, message: str = "%") -> int:
        kind, unit = self.unit(thread)
        with sqlite3.connect(self.store.path) as db:
            return db.execute("SELECT count(*) FROM versions WHERE kind = ? AND unit = ? "
                              "AND path LIKE ?", (kind, unit, f"%/{message}")).fetchone()[0]

    def member_rows(self) -> set[str]:
        """The chat messages MEMBER (declared by address only: cos@, vince@) sees."""
        return {r["key"]["id"] for r in self.visible(MEMBER, CHAT)}

    def omit(self, user: str, address: str | None = None) -> None:
        self.graph.chat_members = [(u, address if u == user else e)
                                   for u, e in self.graph.chat_members]

    def test_a_member_listed_without_his_address_keeps_it_for_a_while_then_loses_it(self):
        self.capture.run(scope())
        held = self.versions()
        self.assertEqual(self.member_rows(), {"3001", "3002"})
        # Graph names cos by object id only, then by both again (the nightly flip): no
        # message, nor the chat's record, is saved again, and his address still reads.
        self.omit(U_COS)
        self.capture.run(scope())
        self.assertEqual((self.versions(), self.member_rows()), (held, {"3001", "3002"}))
        self.omit(U_COS, COS)
        self.capture.run(scope())
        self.assertEqual((self.versions(), self.member_rows()), (held, {"3001", "3002"}))
        self.assertEqual(self.store.state(capture_teams.ADDRESS_ABSENT + self.unit(CHAT)[1]),
                         "{}")
        # An absence that lasts past the grace is the membership as read: saved again,
        # and the address no longer reads (his object id still does).
        self.omit(U_COS)
        self.capture.run(scope())
        key = capture_teams.ADDRESS_ABSENT + self.unit(CHAT)[1]
        since = datetime.now(timezone.utc) - capture_teams.ADDRESS_ABSENT_GRACE \
            - timedelta(minutes=1)
        expired = json.dumps({U_COS: since.strftime("%Y-%m-%dT%H:%M:%SZ")})
        self.store.set_state(key, expired)
        self.capture.run(scope())
        self.assertGreater(self.versions(), held)
        self.assertEqual(self.member_rows(), set())
        self.assertEqual(len(self.visible(COS_ONLY, CHAT)), 2)
        # The expired start is held until the record read names the address no more
        # (it was saved without it this run), then dropped.
        self.assertEqual(self.store.state(key), expired)
        self.capture.run(scope())
        self.assertEqual(self.store.state(key), "{}")
        self.assertEqual(self.member_rows(), set())

    def test_a_run_paused_before_the_record_is_saved_keeps_the_grace_expired(self):
        self.capture.run(scope())
        self.omit(U_COS)
        key = capture_teams.ADDRESS_ABSENT + self.unit(CHAT)[1]
        since = datetime.now(timezone.utc) - capture_teams.ADDRESS_ABSENT_GRACE \
            - timedelta(minutes=1)
        expired = json.dumps({U_COS: since.strftime("%Y-%m-%dT%H:%M:%SZ")})
        self.store.set_state(key, expired)
        # The membership is read (expired: the address goes), then the messages read
        # fails: the run pauses, the conversation's record still names the address.
        self.graph.failing[rf"/chats/{re.escape(CHAT)}/messages"] = 503
        self.capture.run(scope())
        self.assertEqual(self.member_rows(), set())
        self.assertEqual(self.store.state(key), expired)
        # The next run is still past the grace: no fresh 24 h, no flip back to the address.
        self.graph.failing.clear()
        self.retry_passed()
        self.capture.run(scope())
        self.assertEqual(self.member_rows(), set())
        self.assertEqual(self.store.state(key), expired)
        self.capture.run(scope())
        self.assertEqual((self.member_rows(), self.store.state(key)), (set(), "{}"))

    def test_a_failed_absence_state_read_or_write_saves_the_membership_as_read(self):
        self.capture.run(scope())
        key = capture_teams.ADDRESS_ABSENT + self.unit(CHAT)[1]
        state, set_state = self.store.state, self.store.set_state

        def broken(real, failing):
            def call(name, *rest):
                if failing and name.startswith(capture_teams.ADDRESS_ABSENT):
                    raise sqlite3.OperationalError("database is locked")
                return real(name, *rest)
            return call

        for which in ("read", "write"):
            self.omit(U_COS, COS)
            self.capture.run(scope())
            self.store.set_state(key, "{}")
            held = self.versions()
            self.omit(U_COS)
            with mock.patch.object(self.store, "state", broken(state, which == "read")), \
                    mock.patch.object(self.store, "set_state",
                                      broken(set_state, which == "write")), \
                    self.assertLogs("integrations.capture_teams", "WARNING") as logged:
                run = self.capture.run(scope())
            chat = next(c for c in run["conversations"] if c["kind"] == "chat")
            self.assertNotIn(CHAT, "\n".join(logged.output), which)
            # Captured, as read (the old behaviour): the address-less membership saved,
            # the run not stopped, the fallback counted and logged.
            self.assertEqual(chat["status"], "complete", which)
            self.assertEqual(chat["counts"]["state_fallbacks"], 1, which)
            self.assertEqual(run["state_fallbacks"], sum(
                c["counts"]["state_fallbacks"] for c in run["conversations"]), which)
            self.assertTrue(all(c["status"] == "complete" for c in run["conversations"]),
                            which)
            self.assertGreater(self.versions(), held, which)
            self.assertEqual(self.member_rows(), set(), which)
            self.assertTrue(any("kept addresses failed" in m for m in logged.output), which)
            self.assertFalse(any(COS in m for m in logged.output), which)

    def test_a_real_membership_change_still_saves_every_message_again(self):
        self.graph.users["cos.new@petrasoap.com"] = U_COS   # in the directory read once
        self.capture.run(scope())
        held = self.versions()
        # A new address for cos: the old one reads no more.
        self.omit(U_COS, "cos.new@petrasoap.com")
        self.capture.run(scope())
        self.assertGreater(self.versions(), held)
        self.assertEqual(self.member_rows(), set())
        # His old address listed for another member now is never kept for him.
        self.omit(U_COS, COS)
        self.capture.run(scope())
        self.graph.chat_members = [(U_COS, None), (U_OTHER, COS)]
        self.capture.run(scope())
        record = self.conversation(COS_ONLY, CHAT)[0]["row"]
        self.assertEqual({p["id"]: p["email"] for p in record["participants"]},
                         {U_COS: None, U_OTHER: COS})
        # A member no longer listed keeps nothing: removed, he reads nothing.
        held = self.versions()
        self.graph.chat_members = [(U_OTHER, OTHER)]
        self.capture.run(scope())
        self.assertGreater(self.versions(), held)
        self.assertEqual(self.visible(COS_ONLY, CHAT), [])

    def test_an_unreadable_record_of_absences_keeps_no_address(self):
        self.capture.run(scope())
        key = capture_teams.ADDRESS_ABSENT + self.unit(CHAT)[1]
        for value in ("not json", "[]"):
            self.omit(U_COS, COS)
            self.capture.run(scope())
            self.store.set_state(key, value)
            self.omit(U_COS)
            self.capture.run(scope())
            self.assertEqual(self.member_rows(), set(), value)   # fails closed
            self.assertEqual(self.store.state(key), "{}", value)

    def card(self, card_id: str, text: str = "Stanford lecture") -> None:
        """Message 3003 (the newest, so every incremental round lists it again): a link
        preview Graph lists as an adaptive card, its id also in the body."""
        message = self.graph.chat.get("3003") or self.graph.message("3003", text)
        message.update({
            "body": {"contentType": "html", "content":
                     f'<p><a href="https://youtu.be/x" target="_blank">{text}</a></p>'
                     f'<attachment id="{card_id}"></attachment>'},
            "attachments": [{"id": card_id,
                             "contentType": "application/vnd.microsoft.card.adaptive",
                             "contentUrl": None, "content": '{"type":"AdaptiveCard"}',
                             "name": None}]})
        self.graph.chat["3003"] = message

    def stored_card(self) -> str:
        row = next(r for r in self.visible(COS_ONLY, CHAT) if r["key"]["id"] == "3003")["row"]
        self.assertIn(f'<attachment id="{row["attachments"][0]["id"]}">', row["body_content"])
        return row["attachments"][0]["id"]

    def test_a_card_listed_again_under_a_new_id_is_not_saved_again(self):
        self.card(self.CARD)
        self.capture.run(scope())
        held = self.versions()
        self.assertEqual(self.versions(message="3003"), 1)
        for n in range(3):   # a fresh random id on every read, the etag unchanged
            self.card(f"{n:032x}")
            self.capture.run(scope())
            self.assertEqual((self.versions(), self.stored_card()), (held, self.CARD))
        # The text changed under the same etag: saved again, as read.
        self.card("1" * 32, "Stanford lecture, part 2")
        self.capture.run(scope())
        self.assertEqual((self.versions(), self.stored_card()), (held + 1, "1" * 32))
        # An edit (a new etag): saved again whatever changed.
        message = self.graph.chat["3003"]
        message["etag"] = message["lastModifiedDateTime"] = "2026-10-01T09:00:00.000Z"
        self.card("2" * 32, "Stanford lecture, part 2")
        self.capture.run(scope())
        self.assertEqual((self.versions(message="3003"), self.stored_card()), (3, "2" * 32))

    def test_a_card_its_reactions_and_every_other_field_are_kept(self):
        # Queue 1209 #4: an approval card's words are the message (its body is only the
        # placeholder), so they are kept whole and read into body_text; a reaction and a
        # field this capture has no shape for (eventDetail, summary) are kept as received.
        card = {"type": "AdaptiveCard", "version": "1.4", "body": [
            {"type": "TextBlock", "text": "PO 4500077123 approval", "size": "Large"},
            {"type": "FactSet", "facts": [{"title": "Supplier", "value": "Croda"},
                                          {"title": "Total", "value": "12,400.00 CAD"}]},
            {"type": "Image", "url": "https://x.invalid/logo.png", "altText": "Croda logo"}],
            "actions": [{"type": "Action.Submit", "title": "Approve", "id": "a1"}]}
        message = self.graph.message("3003", "")
        message.update({
            "body": {"contentType": "html", "content": f'<attachment id="{self.CARD}"></attachment>'},
            "attachments": [{"id": self.CARD, "contentType":
                             "application/vnd.microsoft.card.adaptive", "contentUrl": None,
                             "content": json.dumps(card), "name": None,
                             "teamsAppId": "app-approvals"}],
            "reactions": [{"reactionType": "like", "displayName": "Like",
                           "createdDateTime": "2026-12-09T15:00:00Z",
                           "user": {"user": {"id": U_VINCE, "displayName": "Vince"}}}],
            "eventDetail": {"@odata.type": "#microsoft.graph.callEndedEventMessageDetail",
                            "callDuration": "PT1M"},
            "summary": "PO approval", "@odata.context": "annotation, not data"})
        self.graph.chat["3003"] = message
        self.capture.run(scope())
        row = next(r for r in self.visible(COS_ONLY, CHAT) if r["key"]["id"] == "3003")["row"]
        held = row["attachments"][0]
        self.assertEqual((held["captured"], json.loads(held["content"])), ("content", card))
        self.assertEqual(held["teams_app_id"], "app-approvals")
        for words in ("PO 4500077123 approval", "Supplier", "Croda", "12,400.00 CAD",
                      "Croda logo", "Approve"):
            self.assertIn(words, row["body_text"])
        for layout in ("Large", "TextBlock", "https://x.invalid/logo.png", "a1"):
            self.assertNotIn(layout, row["body_text"])
        self.assertTrue(row["card_text_in_body"])
        self.assertEqual(row["reactions"], [{
            "reaction_type": "like", "display_name": "Like",
            "created_at": "2026-12-09T15:00:00Z",
            "by": {"kind": "user", "id": U_VINCE, "display_name": "Vince"}}])
        self.assertEqual(row["source_fields"]["eventDetail"]["callDuration"], "PT1M")
        self.assertEqual(row["source_fields"]["summary"], "PO approval")
        self.assertNotIn("@odata.context", row["source_fields"])
        # read again unchanged: no new version (the card's content is stable)
        held_versions = self.versions()
        self.capture.run(scope())
        self.assertEqual(self.versions(), held_versions)

    def test_a_failed_read_of_held_cards_saves_the_message_as_read(self):
        self.card(self.CARD)
        self.capture.run(scope())
        held = self.versions()
        self.card("f" * 32)
        with mock.patch.object(self.capture, "_current",
                               side_effect=sqlite3.OperationalError("disk I/O error")), \
                self.assertLogs("integrations.capture_teams", "WARNING"):
            run = self.capture.run(scope())
        chat = next(c for c in run["conversations"] if c["kind"] == "chat")
        self.assertEqual(chat["status"], "complete")
        self.assertGreaterEqual(run["state_fallbacks"], 1)
        self.assertEqual((self.versions(), self.stored_card()), (held + 1, "f" * 32))

    def test_card_ids_held_under_a_store_path_with_uri_characters(self):
        self.store.close()
        odd = Path(self.tmp.name) / "a?b#c%41d"
        odd.mkdir()
        self.store = open_store(odd, self.audience)
        api, _ = graph_read.build_graph(ENV, sender=self.graph, capture=True)
        self.capture = TeamsCapture(self.store, api, self.audience, CAPTURE)
        self.card(self.CARD)
        self.capture.run(scope())
        held = self.versions()
        self.card("e" * 32)
        run = self.capture.run(scope())
        self.assertEqual(run["state_fallbacks"], 0)
        self.assertEqual((self.versions(), self.stored_card()), (held, self.CARD))

    def test_a_file_attachment_under_a_new_id_is_saved_again(self):
        self.capture.run(scope())
        held = self.versions()
        self.graph.chat["3002"]["attachments"][0]["id"] = "att-2"   # not a card
        self.capture.run(scope())
        self.assertEqual(self.versions(), held + 1)


class TransientMembersReadTests(CaptureCase):
    """A members read that fails transiently (429 after the bounded Retry-After retries,
    5xx, a timeout, a request deadline) keeps the membership recorded before and its
    recorded_at, leaves the run open (members_unread) and is read again next run; a
    definitive answer (403/404, an excluded person, a cut list, a changed membership)
    still drops or replaces it. A kept membership is served only within the store's
    capture-age bound (``capture_store.UNIT_ACL_MAX_AGE``)."""

    CHAT_MEMBERS = rf"/chats/{re.escape(CHAT)}/members"

    def recorded(self, thread: str) -> tuple | None:
        kind, unit = self.unit(thread)
        conn = sqlite3.connect(f"file:{self.store.path}?mode=ro", uri=True)
        try:
            return conn.execute("SELECT acl, recorded_at FROM unit_acl WHERE kind = ? "
                                "AND unit = ?", (kind, unit)).fetchone()
        finally:
            conn.close()

    def capture_with(self, sender, **kwargs) -> TeamsCapture:
        api, _transport = graph_read.build_graph(ENV, sender=sender, capture=True, **kwargs)
        return TeamsCapture(self.store, api, self.audience, CAPTURE)

    def assert_kept(self, chat: dict, before: tuple, handles: list[str]) -> None:
        self.assertEqual(chat["status"], "incomplete")
        self.assertIn("members_unread", chat["reasons"])
        self.assertEqual(self.recorded(CHAT), before)       # the ACL and its recorded_at
        self.assertEqual(len(self.visible(COS_ONLY, CHAT)), 2)
        for handle in handles:
            self.assertTrue(self.store.resolve(handle, COS_ONLY)["ok"])
            self.assertEqual(self.store.resolve(handle, VINCE_ONLY)["error"], "not_visible")
        self.assertEqual(self.visible(VINCE_ONLY, CHAT), [])
        self.assertFalse(self.store.operator_completeness(
            CAPTURE, *self.unit(CHAT))["complete"])
        with TeamsCaptures(self.store.path) as captured:   # projected, never complete
            self.assertEqual(captured.capture_gap("chatMessages"), "source_capture_incomplete")

    def test_a_transient_members_failure_keeps_the_membership_and_the_run_open(self):
        self.capture.run(scope())
        before = self.recorded(CHAT)
        handles = [r["citation"] for r in self.visible(COS_ONLY, CHAT)]
        self.assertEqual(len(handles), 2)

        def timing_out(method, url, *rest):
            if re.search(self.CHAT_MEMBERS, unquote(urlsplit(url).path)):
                raise TimeoutError("timed out")
            return self.graph(method, url, *rest)

        for case in ("429", "500", "502", "503", "504", "timeout"):
            with self.subTest(case):
                self.graph.failing = ({} if case == "timeout"
                                      else {self.CHAT_MEMBERS: int(case)})
                capture = self.capture_with(timing_out) if case == "timeout" else self.capture
                self.retry_passed()
                run = capture.run(scope())
                chat = self.by_kind(run)["chat:oneOnOne"]
                self.assert_kept(chat, before, handles)
                self.assertFalse(run["complete"])
                self.assertEqual(run["blocked_upstream"], [])
                # Read again next run: its run left open, unvisited by the pass.
                self.assertEqual(self.store.run(*self.unit(CHAT))["state"], "in_progress")
        # A request deadline that refuses the read before any I/O is transient too.
        self.graph.failing = {}
        deadline = RequestDeadline(0)
        with deadline.active():
            chat = self.capture.capture(Conversation("chat", CHAT, membership="oneOnOne"),
                                        scope(), [])
        self.assertEqual(deadline.refused, 1)
        self.assert_kept(chat, before, handles)
        # The next successful read records it again and completes the chat.
        chat = self.by_kind(self.capture.run(scope()))["chat:oneOnOne"]
        self.assertEqual(chat["status"], "complete")
        self.assertGreater(self.recorded(CHAT)[1], before[1])

    def test_a_throttled_members_read_is_retried_after_retry_after_within_the_budget(self):
        self.capture.run(scope())
        before = self.recorded(CHAT)
        throttled = {"left": 1}
        slept: list[float] = []

        def throttling(method, url, *rest):
            if re.search(self.CHAT_MEMBERS, unquote(urlsplit(url).path)) and throttled["left"]:
                throttled["left"] -= 1
                return 429, {"Retry-After": "3"}, b'{"error": {"code": "TooManyRequests"}}'
            return self.graph(method, url, *rest)

        retry = BoundedBackoff(sleep=slept.append, jitter=lambda: 0.0, budget_seconds=60)
        chat = self.by_kind(self.capture_with(throttling, retry=retry).run(scope()))[
            "chat:oneOnOne"]
        self.assertEqual(chat["status"], "complete")
        self.assertEqual(slept, [3.0])                   # the source's own wait, honoured
        self.assertGreater(self.recorded(CHAT)[1], before[1])
        # Throttled past every retry: transient, the membership kept, the run open.
        throttled["left"], slept[:] = 99, []
        before = self.recorded(CHAT)
        chat = self.by_kind(self.capture_with(throttling, retry=BoundedBackoff(
            sleep=slept.append, jitter=lambda: 0.0, budget_seconds=60)).run(scope()))[
            "chat:oneOnOne"]
        self.assertEqual(len(slept), 2)                  # MAX_RETRIES, then given up
        self.assertEqual((chat["status"], self.recorded(CHAT)), ("incomplete", before))
        self.assertIn("members_unread", chat["reasons"])

    def test_definitive_answers_still_drop_or_replace_the_membership(self):
        self.capture.run(scope())
        handles = [r["citation"] for r in self.visible(COS_ONLY, CHAT)]
        for status in (403, 404, 400, 401):
            with self.subTest(status):
                self.graph.failing = {self.CHAT_MEMBERS: status}
                chat = self.by_kind(self.capture.run(scope()))["chat:oneOnOne"]
                self.assertIn("members_unread", chat["reasons"])
                self.assertIsNone(self.recorded(CHAT))
                for handle in handles:
                    self.assertEqual(self.store.resolve(handle, COS_ONLY)["error"],
                                     "not_visible")
                self.graph.failing = {}
                self.capture.run(scope())
                self.assertIsNotNone(self.recorded(CHAT))
        # A cut member list may hide an excluded person: dropped, never kept.
        chat = self.by_kind(self.capture.run(scope(max_members=1)))["chat:oneOnOne"]
        self.assertEqual(chat["reasons"], ["cap:member_item_cap"])
        self.assertIsNone(self.recorded(CHAT))
        self.assertEqual(self.store.resolve(handles[0], COS_ONLY)["error"], "not_visible")

    def test_a_reader_removed_from_a_chat_loses_it_once_a_read_records_the_change(self):
        self.graph.chat_members.append((U_VINCE, VINCE))
        self.capture.run(scope())
        handles = [r["citation"] for r in self.visible(VINCE_ONLY, CHAT)]
        self.assertEqual(len(handles), 2)
        # Removed upstream, but the read fails transiently: the membership read before
        # still decides (within its bound) until a read records the change.
        self.graph.chat_members.remove((U_VINCE, VINCE))
        self.graph.failing = {self.CHAT_MEMBERS: 503}
        self.capture.run(scope())
        self.assertEqual(len(self.visible(VINCE_ONLY, CHAT)), 2)
        self.graph.failing = {}
        self.retry_passed()
        chat = self.by_kind(self.capture.run(scope()))["chat:oneOnOne"]
        self.assertEqual(chat["status"], "complete")
        self.assertEqual(self.visible(VINCE_ONLY, CHAT), [])
        for handle in handles:
            self.assertEqual(self.store.resolve(handle, VINCE_ONLY)["error"], "not_visible")
            self.assertIsNone(self.store.claim_rows(VINCE_ONLY)(handle))
            self.assertTrue(self.store.resolve(handle, COS_ONLY)["ok"])

    def test_a_kept_membership_older_than_the_serving_bound_is_not_served(self):
        from integrations.capture_store import UNIT_ACL_MAX_AGE, CaptureStore
        self.assertEqual(UNIT_ACL_MAX_AGE, timedelta(hours=48))
        self.capture.run(scope())
        self.graph.failing = {self.CHAT_MEMBERS: 429}
        self.capture.run(scope())                        # kept, not refreshed
        recorded = datetime.fromisoformat(self.recorded(CHAT)[1].replace("Z", "+00:00"))
        handles = [r["citation"] for r in self.visible(COS_ONLY, CHAT)]
        self.assertEqual(len(handles), 2)
        channel = [r["citation"] for r in self.visible(COS_ONLY, GENERAL)]
        for offset, served in ((timedelta(hours=47), True),
                               (UNIT_ACL_MAX_AGE, True),
                               (UNIT_ACL_MAX_AGE + timedelta(seconds=1), False),
                               (timedelta(days=30), False),
                               (-timedelta(hours=1), False)):   # dated after now
            with self.subTest(offset), CaptureStore(
                    self.store.path, self.audience,
                    clock=lambda o=offset: recorded + o) as later:
                rows = [r for r in later.records(COS_ONLY, *self.unit(CHAT))["items"]
                        if f"/{capture_teams.CONVERSATION}@" not in r["citation"]]
                self.assertEqual(len(rows), 2 if served else 0)
                for handle in handles:
                    self.assertEqual(later.resolve(handle, COS_ONLY).get("ok", False), served)
                    self.assertEqual(later.claim_rows(COS_ONLY)(handle) is not None, served)
                # A channel's membership is bounded alike.
                self.assertEqual(len([h for h in channel
                                      if later.resolve(h, COS_ONLY).get("ok")]),
                                 4 if served else 0)


class ProbeTests(unittest.TestCase):
    """``python3 -m integrations.graph_read teams-capture`` with the live-check spec's
    own argv over the fake Graph: its expectations hold on the fixture output."""

    SPEC = json.loads((ROOT / lv.SPECS_DIR_NAME / "graph.teams_capture.json").read_text())

    def run_spec(self, graph, state: str | None = None, *, confirmed: bool = True,
                 **flags: str) -> tuple[int, dict]:
        """The spec's argv (``flags`` replace its values) over ``graph``, its host state
        directory under ``state`` ($XDG_STATE_HOME; a fresh one when None). ``confirmed``:
        a person confirmed every channel and chat of ``graph`` (the content read)."""
        with tempfile.TemporaryDirectory() as tmp:
            if confirmed:
                confirm(state or tmp, list(graph.channel_types))
            argv = self.argv(tmp, **flags)
            out = io.StringIO()
            with contextlib.redirect_stdout(out):
                code = graph_read.main(argv, environ={**ENV, "XDG_STATE_HOME": state or tmp},
                                       sender=graph)
        return code, json.loads(out.getvalue())

    def argv(self, tmp: str, **flags: str) -> list[str]:
        argv = [a.replace("{tmp}", tmp) for a in self.SPEC["command"][3:]]
        argv = [str(ROOT / a) if a.startswith("examples/") else a for a in argv]
        for flag, value in flags.items():
            argv[argv.index("--" + flag.replace("_", "-")) + 1] = value
        return argv

    def many(self, graph: FakeTeamsGraph, threads: list[str]) -> None:
        for thread in threads:
            graph.channel_types[thread] = "standard"
            graph.roots[thread], graph.changed[thread] = {}, {}

    def fixture(self) -> FakeTeamsGraph:
        graph = FakeTeamsGraph()
        graph.post_root(GENERAL, "1001", replies=2)
        graph.post_root(PRIVATE, "2001")
        graph.post_chat("3001")
        return graph

    def test_the_spec_passes_on_the_fixture_and_prints_no_content(self):
        graph = self.fixture()
        code, report = self.run_spec(graph)
        self.assertEqual(lv.check_expectations(self.SPEC, code, report), [], report)
        self.assertEqual(report["evidence_label"], "injected-transport")
        self.assertEqual(lv.blocked_parts(report), [])
        self.assertEqual(lv.completeness(self.SPEC, report)["complete"], True)
        self.assertGreater(report["leak_check"]["outsider_actor_withheld"], 0)
        # The verifier records the ontology relations the run holds (2 roots, 2 replies;
        # 1 chat message), so a pass names them for the source registry.
        self.assertEqual(lv._recorded(self.SPEC, report)["relations"],
                         {"channelMessages": 4, "chatMessages": 1})
        self.assertEqual(lv._recorded(self.SPEC, report)["summary"]["chats"], 1)
        # The Graph reads the run was answered for: the registry credits their endpoints.
        # The census's reads, then the confirmed channels' and chat's content reads (each
        # confirmed channel's own record, no joined-teams discovery).
        self.assertEqual(lv._recorded(self.SPEC, report)["operations_read"], [
            "graph.channel_members", "graph.channel_message_replies",
            "graph.channel_messages_delta", "graph.chat", "graph.chat_members",
            "graph.chat_messages", "graph.team", "graph.team_channel", "graph.team_channels",
            "graph.team_members", "graph.teams", "graph.teams_activity_report", "graph.user",
            "graph.user_chats", "graph.users"])
        self.assertEqual({k: report["census"][k] for k in (
            "status", "teams", "teams_named", "channels", "channels_named", "chats_named")},
            {"status": "complete", "teams": 1, "teams_named": 1, "channels": 2,
             "channels_named": 2, "chats_named": 1})
        self.assertEqual(report["census"]["message_counts"]["teams_counted"], 1)
        self.assertEqual((report["content"]["status"], report["content"]["channels_due"],
                          report["content"]["chats_due"]), ("census_cleared", 2, 1))
        # The live-check scope lists the chats of every allowlisted account, no other.
        self.assertEqual(chat_listings(graph), {graph.users[a] for a in
                                                MailScope.builtin().addresses})
        text = json.dumps(report)
        for value in (SECRET_TEXT, "PO12172025", COS, U_COS, TEAM, GENERAL, CHAT, "1001",
                      "do-not-leak", "TOKEN", "Operations", "QA hand-offs", "Bi-weekly"):
            self.assertNotIn(value, text)

    def test_past_the_cap_the_spec_runs_until_one_pass_is_read_and_fails_short_of_it(self):
        # A run bound below --runs or past MAX_RUNS, or a budget not a positive finite
        # number of seconds, is refused before any request.
        for flag, bad in (("max_runs", "1"), ("max_runs", "13"), ("budget_seconds", "0"),
                          ("budget_seconds", "nan"), ("budget_seconds", "inf")):
            graph = self.fixture()
            with tempfile.TemporaryDirectory() as tmp, \
                    contextlib.redirect_stdout(io.StringIO()) as out, \
                    contextlib.redirect_stderr(io.StringIO()):
                self.assertEqual(graph_read.main(self.argv(tmp, **{flag: bad}),
                                                 environ={**ENV, "XDG_STATE_HOME": tmp},
                                                 sender=graph), 1, bad)
            self.assertEqual((graph.calls, out.getvalue()), ([], ""), bad)
        threads = [f"19:many{n:03d}@thread.tacv2" for n in range(40)]
        for cut in (False, True):
            with self.subTest(cut=cut):
                graph = self.fixture()
                self.many(graph, threads)
                graph.post_root(threads[7], "4001")
                if cut:   # over max_replies_per_message 50 every run: never read complete
                    graph.post_root(threads[9], "4002", replies=51)
                code, report = self.run_spec(graph)
                found = [r["discovery"]["discovered_total"] for r in report["runs"]]
                self.assertEqual(set(found), {43})
                self.assertEqual(report["runs"][0]["discovery"]["reasons"],
                                 ["cap:conversation_cap"])
                self.assertTrue(report["pass"]["unvisited_falling"], report["pass"])
                if cut:
                    # Once a run read every conversation due, another would only cut the
                    # same one again: the invocation stops (the next one reads it again).
                    self.assertEqual((report["pass"]["runs"], report["pass"]["stop"]),
                                     (3, "read_all_due"))
                    self.assertEqual(report["pass"]["unvisited"][-1], 1)
                    self.assertFalse(report["pass"]["last_run_complete"])
                    self.assertEqual(report["status"], "incomplete")
                    self.assertIn("status", "".join(lv.check_expectations(
                        self.SPEC, code, report)))
                    self.assertFalse(lv.completeness(self.SPEC, report)["complete"])
                else:
                    # 16 a run, each conversation once.
                    self.assertEqual(report["pass"]["unvisited"], [27, 11, 0])
                    self.assertEqual(report["sweep"]["never_read"], 0)
                    self.assertEqual(report["sweep"]["eta_hours"], 0.0)
                    self.assertEqual(lv.check_expectations(self.SPEC, code, report), [],
                                     report)
                    self.assertTrue(lv.completeness(self.SPEC, report)["complete"])
                    self.assertEqual(report["summary"]["units_captured"], 43)

    def test_a_conversation_created_mid_pass_is_not_read_before_a_census_clears_it(self):
        # Content is read only of what this invocation's census cleared: 20 channels
        # created after it (even ones in scope ahead) wait for the next census.
        graph = self.fixture()
        self.many(graph, [f"19:many{n:03d}@thread.tacv2" for n in range(40)])
        new = [f"19:new{n:03d}@thread.tacv2" for n in range(20)]
        reads = []

        def sender(method, url, *rest):
            if unquote(urlsplit(url).path).endswith("/messages/delta"):
                reads.append(url)
                if len(reads) == 1:   # the first content read: the census is done
                    self.many(graph, new)
            return graph(method, url, *rest)
        sender.channel_types = graph.channel_types   # confirmed: all 43, the new 20 too

        with tempfile.TemporaryDirectory() as host:
            confirm(host, [*graph.channel_types, *new])
            code, report = self.run_spec(sender, host, confirmed=False)
        unvisited = report["pass"]["unvisited"]
        self.assertEqual(unvisited, [27, 11, 0])                       # never rose
        self.assertEqual(report["pass"]["unvisited_first_run"], unvisited)
        self.assertEqual(report["content"]["confirmed_not_cleared"], 0)   # no confirmation
        self.assertFalse([u for _m, u in graph.calls if "new0" in unquote(u)])
        self.assertEqual(lv.check_expectations(self.SPEC, code, report), [], report)
        self.assertEqual(report["summary"]["units_captured"], 43)

    def test_the_day_a_carried_pass_completes_passes_and_starts_no_new_pass(self):
        graph = self.fixture()
        self.many(graph, [f"19:many{n:03d}@thread.tacv2" for n in range(40)])
        with tempfile.TemporaryDirectory() as host:
            day1 = self.run_spec(graph, host, runs="1", max_runs="2")[1]   # 32 of 43 read
            code, day2 = self.run_spec(graph, host)
        self.assertEqual((day1["status"], day1["pass"]["unvisited"]), ("incomplete", [27, 11]))
        # Day 2's first run completes the carried pass: its forced --runs 2 never starts
        # the next pass (whose unvisited would climb back to 27).
        self.assertEqual((day2["storage"]["carried"], day2["pass"]["runs"],
                          day2["pass"]["stop"], day2["pass"]["unvisited"]),
                         (True, 1, "complete", [0]))
        self.assertEqual(lv.check_expectations(self.SPEC, code, day2), [], day2)
        self.assertTrue(lv.completeness(self.SPEC, day2)["complete"])

    def test_the_host_state_carries_a_pass_across_daily_runs(self):
        # A 300-message chat over a cap of 200 a run: one run per daily invocation, the
        # store kept in the host state directory, so the second invocation completes it.
        graph = FakeTeamsGraph()
        for n in range(300):
            graph.post_chat(f"{5000 + n}", f"message {n}")
        with tempfile.TemporaryDirectory() as host, tempfile.TemporaryDirectory() as tmp:
            scope_file = Path(tmp) / "scope.json"
            scope_file.write_text(json.dumps({
                "schema": capture_teams.SCOPE_SCHEMA, "member_chats": "mail_allowlist",
                "members": [{"address": COS, "joined_teams": False}], "page_size": 50,
                "max_pages_per_run": 20, "max_items_per_run": 200}))
            days = [self.run_spec(graph, host, scope=str(scope_file), runs="1",
                                  max_runs="1")[1] for _ in range(2)]
            store = (Path(host) / "plx-workbench" / "teams-capture-check"
                     / "injected-transport" / "teams-capture" / "capture.db")
            self.assertTrue(store.is_file())
            self.assertEqual({oct(d.stat().st_mode & 0o777) for d in store.parents[:4]},
                             {"0o700"})   # every directory it made below the base
            # No host state directory named (or a relative one): refused before any request.
            # A relative PLX_WORKBENCH_STATE_DIR is refused, never passed over for XDG.
            for env in (ENV, {**ENV, "XDG_STATE_HOME": "relative/state"},
                        {**ENV, "XDG_STATE_HOME": host,
                         "PLX_WORKBENCH_STATE_DIR": "relative/state"}):
                graph.calls.clear()
                with contextlib.redirect_stdout(io.StringIO()), \
                        contextlib.redirect_stderr(io.StringIO()):
                    self.assertEqual(graph_read.main(self.argv(tmp), environ=env,
                                                     sender=graph), 1)
                self.assertEqual(graph.calls, [])
        chats = [[c for c in day["runs"][0]["conversations"] if c["kind"] == "chat"][0]
                 for day in days]
        self.assertEqual([(d["status"], d["storage"]["carried"], d["storage"]["host_state"])
                          for d in days],
                         [("incomplete", False, True), ("complete", True, True)])
        self.assertEqual([(c["status"], c["reasons"], c["resumed_from"]) for c in chats],
                         [("incomplete", ["cap:item_cap"], None), ("complete", [], "cursor")])
        self.assertEqual(days[1]["summary"]["messages_current"], 300)
        self.assertEqual(days[1]["pass"]["stop"], "complete")
        self.assertEqual({d["storage"]["state_base"] for d in days}, {"xdg_state_home"})

    def test_a_set_workbench_state_dir_holds_the_store_ahead_of_xdg(self):
        graph = self.fixture()
        with tempfile.TemporaryDirectory() as workbench, \
                tempfile.TemporaryDirectory() as xdg, tempfile.TemporaryDirectory() as tmp:
            reports = []
            confirm({**ENV, "XDG_STATE_HOME": xdg, "PLX_WORKBENCH_STATE_DIR": workbench},
                    list(graph.channel_types))
            for _ in range(2):
                out = io.StringIO()
                with contextlib.redirect_stdout(out):
                    code = graph_read.main(self.argv(tmp), sender=graph, environ={
                        **ENV, "XDG_STATE_HOME": xdg, "PLX_WORKBENCH_STATE_DIR": workbench})
                self.assertEqual(code, 0)
                reports.append(json.loads(out.getvalue()))
            store = (Path(workbench) / "teams-capture-check" / "injected-transport"
                     / "teams-capture" / "capture.db")
            self.assertTrue(store.is_file())
            self.assertEqual({oct(d.stat().st_mode & 0o777) for d in store.parents[:3]},
                             {"0o700"})
            self.assertEqual(list(Path(xdg).iterdir()), [])   # XDG untouched
        self.assertEqual([(r["storage"]["state_base"], r["storage"]["carried"],
                           r["storage"]["host_state"]) for r in reports],
                         [("workbench_state_dir", False, True),
                          ("workbench_state_dir", True, True)])

    def test_a_spent_time_budget_reports_incomplete_and_the_next_run_carries_on(self):
        # One conversation at a time: the deadline stops the very next read.
        self.spent_budget_case(workers=1, overshoot=0)

    def test_concurrent_conversations_overshoot_a_spent_budget_by_at_most_one_read_each(self):
        # Eight at a time: a conversation that started before the deadline was seen may
        # send the one read it had begun (its members read); none starts after it. The
        # deadline falls after 6 reads: a conversation starts only while fewer have been
        # sent and each one that ended sent at least one, so at most 5 + WORKERS of the 16
        # due can ever start, however the threads interleave on a loaded host (at 20 reads
        # all 16 could start before the deadline, the run then taking every one).
        self.assertLess(6 - 1 + capture_teams.WORKERS, 16)
        self.spent_budget_case(workers=capture_teams.WORKERS,
                               overshoot=capture_teams.WORKERS - 1, deadline_reads=6)

    def spent_budget_case(self, *, workers: int, overshoot: int,
                          deadline_reads: int = 20) -> None:
        graph = self.fixture()
        self.many(graph, [f"19:many{n:03d}@thread.tacv2" for n in range(40)])
        parser = argparse.ArgumentParser()
        capture_teams.add_cli_arguments(parser)
        with tempfile.TemporaryDirectory() as host:
            env = {**ENV, "XDG_STATE_HOME": host}
            confirm(host, list(graph.channel_types))
            args = parser.parse_args(self.argv(host)[1:] + ["--workers", str(workers)])
            # Each conversation read (members or messages) after the census's last read
            # (the activity report) takes 6300 / deadline_reads s: the 6300 s budget is
            # spent after deadline_reads of them (at 20: a conversation's members read,
            # before its messages), inside run 1.
            def reads() -> list[str]:
                urls = [u for _m, u in graph.calls]
                report = [i for i, u in enumerate(urls) if "/reports/" in urlsplit(u).path]
                return [u for u in urls[report[0] + 1:] if re.search(
                    r"/(messages|members)", urlsplit(u).path)] if report else []
            spent = capture_teams.run_cli(args, environ=env, sender=graph,
                                          clock=lambda: 6300.0 / deadline_reads
                                          * len(reads()))
            captured = reads()
            after = capture_teams.run_cli(args, environ=env, sender=graph, clock=lambda: 0.0)
        self.assertEqual((spent["status"], spent["pass"]["stop"], spent["budget"]),
                         ("incomplete", "budget", {"seconds": 6300.0, "exhausted": True}))
        self.assertEqual(spent["pass"]["runs"], 1)   # no run starts after it, --runs or not
        # no page read past the deadline
        self.assertGreaterEqual(len(captured), deadline_reads)
        self.assertLessEqual(len(captured), deadline_reads + overshoot)
        # The read under way pauses on its cursor; the conversations due after it wait.
        run = spent["runs"][0]
        self.assertIn(capture_teams.TIME_BUDGET, run["discovery"]["reasons"])
        cut = [c for c in run["conversations"] if c["reasons"] == [capture_teams.TIME_BUDGET]]
        if workers == 1:   # the last one taken is the one the deadline paused
            self.assertEqual(run["conversations"][-1]["reasons"], [capture_teams.TIME_BUDGET])
        self.assertTrue(cut)
        self.assertLess(len(run["conversations"]), run["discovery"]["conversations"])
        self.assertTrue(spent["ok"], spent)          # incomplete, not failed: no leak, no error
        self.assertNotEqual(lv.check_expectations(self.SPEC, 0, spent), [])
        self.assertFalse(lv.completeness(self.SPEC, spent)["complete"])
        # The next run starts with the conversations the budget left and completes the pass.
        self.assertEqual((after["status"], after["storage"]["carried"], after["pass"]["stop"]),
                         ("complete", True, "complete"))
        self.assertEqual(lv.check_expectations(self.SPEC, 0, after), [], after)

    def test_a_missing_teams_permission_is_blocked_not_failed(self):
        graph = self.fixture()
        graph.forbidden = [r"/messages", r"/chats$"]
        code, report = self.run_spec(graph)
        self.assertEqual(report["status"], "blocked")
        self.assertEqual({p["error_code"] for p in report["blocked_upstream"]},
                         {"missing_permission"})
        # The one Graph refusal shape (mail and SharePoint lists build the same part).
        self.assertIn({"part": "teams.chats", "source": "microsoft-graph", "http_status": 403,
                       "error_code": "missing_permission", "permission": "Chat.ReadBasic.All",
                       "cause": "host_misconfiguration"}, report["blocked_upstream"])
        parts = lv.blocked_parts(report)
        self.assertEqual({(p["http_status"], p["cause"]) for p in parts},
                         {(403, "host_misconfiguration")})
        self.assertEqual(lv.check_expectations(self.SPEC, code, report,
                                               self.SPEC["expect_blocked"]), [], report)
        self.assertNotEqual(lv.check_expectations(self.SPEC, code, report), [])

    def test_a_refused_chat_read_is_its_own_blocked_part_beside_the_members_one(self):
        chat_members = rf"/chats/{re.escape(CHAT)}/members"
        private_members = rf"/channels/{re.escape(PRIVATE)}/members"
        for forbidden, chat_part in (([private_members, chat_members], "teams.chat_members"),
                                     ([private_members, r"/chats$"], "teams.chats")):
            with self.subTest(chat_part):
                graph = self.fixture()
                graph.forbidden = forbidden
                code, report = self.run_spec(graph)
                self.assertEqual(lv.check_expectations(self.SPEC, code, report,
                                                       self.SPEC["expect_blocked"]), [], report)
                # The verdict keeps part names, not permissions: they must differ.
                self.assertEqual({p["part"] for p in lv.blocked_parts(report)},
                                 {"teams.members", chat_part})


if __name__ == "__main__":
    unittest.main()


class ChatsReconcileTests(CaptureCase):
    """The census's chat count against what the store holds: every listed chat is
    captured, hosted in another tenant, otherwise settled unreadable, pending or never
    read (2026-11-08: census 4,260, captured 3,739; the rest were other-tenant chats)."""

    def test_a_chat_no_listing_names_any_more_leaves_the_freshness_and_keeps_its_records(self):
        """Live: one chat whose run a stopped process left open on 2026-11-10, never listed
        again, held served Teams freshness 8 days old. A census whose chat listings were
        all read whole retires the stored chats none of them names (once); a cut or
        failed listing retires nothing. The retired chat's membership and records stay;
        a run that reads it again puts it back in the freshness."""
        self.capture.run(scope())
        old = "2026-09-01T00:00:00.000000Z"
        live = Conversation("chat", CHAT).unit
        gone = [Conversation("chat", f"19:gone_{i:03d}@thread.v2").unit for i in range(10)]
        for n, unit in enumerate(gone):
            run = self.store.begin_run("teams_chat", unit, [unit])
            self.store.set_unit_acl(run["run_id"], self.store.unit_acl("teams_chat", live))
            if n % 2:   # half finished, half left open by a stopped process
                self.store.finish_run(run["run_id"], "partial", reason="time_budget")
        with sqlite3.connect(self.store.path) as db:
            db.execute("UPDATE runs SET updated_at = ? WHERE unit IN (%s)"
                       % ",".join("?" * len(gone)), (old, *gone))

        def freshness():
            with TeamsCaptures(self.store.path) as captured:
                return captured.describe()["relations"]["chatMessages"]["last_refresh_at"]

        def runs():
            return self.store._db.execute("SELECT COUNT(*) FROM runs").fetchone()[0]
        self.assertEqual(freshness(), old)
        self.graph.forbidden.append(rf"/users/{U_COS}/chats$")   # a failed listing
        census, _private = self.capture.census(scope(), [])
        self.assertEqual(census["chats_retired"], 0)
        self.assertEqual(freshness(), old)
        self.graph.forbidden.remove(rf"/users/{U_COS}/chats$")
        before = runs()
        census, _private = self.capture.census(scope(), [])
        self.assertEqual(census["chats_retired"], len(gone))
        self.assertEqual(runs(), before + len(gone) // 2)   # the open runs were closed
        self.assertGreater(freshness(), old)
        self.assertEqual(freshness(), self.store.run("teams_chat", live)["updated_at"])
        for unit in gone:
            self.assertIsNotNone(self.store.unit_acl("teams_chat", unit))
            self.assertEqual(self.store.run("teams_chat", unit)["reason"],
                             capture_teams.NOT_LISTED)
        census, _private = self.capture.census(scope(), [])   # once
        self.assertEqual((census["chats_retired"], runs()), (0, before + len(gone) // 2))
        self.assertNotEqual(self.store.run("teams_chat", live)["reason"],
                            capture_teams.NOT_LISTED)
        # Read again (listed again): a new run, back in the freshness (cut, it holds it back).
        back = self.store.begin_run("teams_chat", gone[0], [gone[0]])
        self.store.pause_run(back["run_id"], reason="time_budget")
        with sqlite3.connect(self.store.path) as db:
            db.execute("UPDATE runs SET updated_at = ? WHERE run_id = ?", (old, back["run_id"]))
        self.assertEqual(freshness(), old)

    def test_a_chat_settled_not_readable_leaves_the_served_freshness(self):
        """Live: a chat hosted in another tenant, refused on its one read days ago and
        never listed again, held served Teams freshness that old while every other unit
        read within hours. The cycle's capture time (``ontology.delta.capture_refreshed``)
        leaves out units whose latest run is settled not readable (nothing of them is
        claimed captured); a stale unit of any other kind still holds it back, and a
        settled one read again counts again."""
        from ontology.delta import capture_refresh_state
        from ontology.store import instant
        self.capture.run(scope())
        old = "2026-09-01T00:00:00.000000Z"
        live = Conversation("chat", CHAT).unit
        acl = self.store.unit_acl("teams_chat", live)
        elsewhere = [Conversation("chat", f"19:meeting_x{i:02d}@thread.v2").unit
                     for i in range(3)]
        for n, unit in enumerate(elsewhere):
            run = self.store.begin_run("teams_chat", unit, [unit])
            self.store.set_unit_acl(run["run_id"], acl)
            self.store.pause_run(run["run_id"], reason=capture_teams.OTHER_TENANT
                                 if n else capture_teams.NOT_READABLE)
        with sqlite3.connect(self.store.path) as db:
            db.execute("UPDATE runs SET updated_at = ? WHERE unit IN (%s)"
                       % ",".join("?" * len(elsewhere)), (old, *elsewhere))

        def served():
            return capture_refresh_state("teams", lambda: TeamsCaptures(self.store.path), None)

        def described():
            with TeamsCaptures(self.store.path) as captured:
                return min(r["last_refresh_at"] for r in captured.describe()["relations"]
                           .values() if r.get("last_refresh_at"))
        self.assertEqual(described(), old)              # the derivation's own word
        # the served time is the newest unit's; nothing is overdue without the settled ones
        self.assertGreater(served()[0], instant(old))
        self.assertEqual(served(), (instant(max(
            self.store.run(k, u)["updated_at"] for k, u in self._latest()
            if u not in elsewhere)), False))
        # a stale unit of any other kind makes the source overdue (stale), the time stays
        cut = Conversation("chat", "19:cut_01@thread.v2").unit
        run = self.store.begin_run("teams_chat", cut, [cut])
        self.store.set_unit_acl(run["run_id"], acl)
        self.store.pause_run(run["run_id"], reason="time_budget")
        with sqlite3.connect(self.store.path) as db:
            db.execute("UPDATE runs SET updated_at = ? WHERE run_id = ?", (old, run["run_id"]))
        self.assertGreater(served()[0], instant(old))
        self.assertTrue(served()[1])
        with sqlite3.connect(self.store.path) as db:
            db.execute("DELETE FROM runs WHERE unit = ?", (cut,))
            db.execute("DELETE FROM unit_acl WHERE unit = ?", (cut,))
        # read again (a new run, not finished yet): back in the freshness
        again = self.store.begin_run("teams_chat", elsewhere[0], [elsewhere[0]])
        self.store.pause_run(again["run_id"], reason="time_budget")
        with sqlite3.connect(self.store.path) as db:
            db.execute("UPDATE runs SET updated_at = ? WHERE run_id = ?",
                       (old, again["run_id"]))
        self.assertTrue(served()[1])
        self.assertFalse(capture_refresh_state(      # and a stopped unit with the rest fresh
            "teams", lambda: TeamsCaptures(self.store.path), {"teams": []})[1])

    def _latest(self) -> list[tuple[str, str]]:
        """(kind, unit) of every unit with a captured membership."""
        return [tuple(r) for r in self.store._db.execute(
            "SELECT kind, unit FROM unit_acl")]

    def test_every_listed_chat_is_accounted_for_at_cardinality(self):
        self.capture.run(scope())   # the fixture's one chat, captured
        for n in (1, 10, 60):
            other = [f"19:meeting_{n:03d}{i:05d}@thread.v2" for i in range(n)]
            pending = [f"19:pending_{n:03d}{i:05d}@thread.v2" for i in range(n)]
            for chat, reason in [*((c, capture_teams.OTHER_TENANT) for c in other),
                                 *((c, "source_error:SourceUnavailable:retried.http_429")
                                   for c in pending)]:
                unit = Conversation("chat", chat).unit
                run = self.store.begin_run("teams_chat", unit, [unit])
                self.store.pause_run(run["run_id"], reason=reason)
            never = [f"19:never_{n:03d}{i:05d}@thread.v2" for i in range(n)]
            listed = [CHAT, *other, *pending, *never, CHAT]   # a duplicate counts once
            out = capture_teams.chats_reconcile(self.store, listed)
            self.assertEqual(out["listed"], 1 + 3 * n)
            self.assertEqual((out["captured"], out["other_tenant"], out["pending"],
                              out["never_read"]), (1, n, n, n), n)
            self.assertEqual(out["pending_reasons"], {"source_error": n})
            self.assertEqual(sum(out[s] for s in capture_teams.RECONCILE_STATES),
                             out["listed"])
