"""Who took part in a message never withholds it (PRIV-1114-1's participant rule retired 2026-12-08).

The mail item gate (``RuntimeCitations.mail_capture``, which the host's item gate, the claim
gate and ``plx.read`` all read through) and the search gate
(``CaptureCaseHostTools._mail_search_gate``) serve a message of a mailbox the reader is
served whoever sent, received or was copied on it: an excluded person or a tenant address
nothing can decide changes nothing. Every tool that reaches mail through a gate shows it:
plx.find, plx.object, plx.read, plx.around, plx.aggregate, plx.query. With no usable
exclusion list no captured message is served (the mailbox owner cannot be decided).
The people directory (``operating.people_graph``) resolves an excluded person as the
person they are.

Fixture: three messages to the orders mailbox from an outside supplier, one addressed to
the orders mailbox only, one copied to a tenant address no captured mailbox and no
directory can decide, one copied to the finance mailbox whose owner is excluded after the
capture ran. Every answer shows all three.

Evidence label: injected-transport (the mail capture over the capture tests' in-process
FakeGraph, behind the real GET-only client; no network, made-up ids and addresses).
"""
from __future__ import annotations

import json
from pathlib import Path
import tempfile
import unittest

from integrations import graph_read
from integrations.capture_mail import MailCapture, MailCaptureStore
from integrations.graph_read import GraphMailReader
from integrations.live_source_guard import BoundedBackoff
from integrations.people_exclusion import PeopleExclusion
from integrations.source_mirror import AUDIENCE_SCHEMA
from integrations.tests.test_capture_mail import (BOX_A, BOX_B, CAPTURE, ENV, READER_A, SCOPE,
                                                   UPN_A, UPN_B, Clock, FakeGraph,
                                                   capture_audience, reader_audience)
from ontology import mentions
from ontology.people_directory import address_key
from ontology import schema as schema_loader
from ontology.people_links import people_links_step
from ontology.project import MailCaptures, build_store
from operating.case_mail_scope import MailScope
from operating.case_runtime import CaseRuntime, LiveReaders
from operating.case_tools_host import CaptureCaseHostTools, CaseCaptures
from operating.mcp_server import MCPServer
from operating.ontology_tools_results import item_gate_from_case_runtime
from operating.tests.test_case_tools_host import NOW, _client

SUPPLIER = "supplier@outside.example"
UNDECIDED = "pat.unlisted@example-plx.com"   # a tenant domain; no mailbox, no directory
SUBJECTS = {"cleared": "Cleared order note", "undecided": "Undecided copy note",
            "excluded": "Excluded copy note"}
MESSAGES = {"cleared": "MSG-OK", "undecided": "MSG-UND", "excluded": "MSG-EXC"}
# The finance mailbox's owner, excluded after the capture ran.
EXCLUDED_B = {**ENV, "PLX_EXCLUDED_PEOPLE_OIDS": BOX_B}
COPIES = ("undecided", "excluded")
EMAIL_LIST = {"object_type": "Email", "limit": 50,
              "filters": [{"property": "subject", "op": "present"}]}


class MailParticipantsClearedTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.tmp = tempfile.TemporaryDirectory()
        cls.state = Path(cls.tmp.name) / "mail"
        graph = FakeGraph()
        for name, mid in MESSAGES.items():
            graph.put(BOX_A, mid, "CK-" + mid, subject=SUBJECTS[name])
        graph.messages[BOX_A]["MSG-UND"]["ccRecipients"] = [
            {"emailAddress": {"address": UNDECIDED}}]
        graph.messages[BOX_A]["MSG-EXC"]["ccRecipients"] = [
            {"emailAddress": {"address": UPN_B}}]
        store = MailCaptureStore(cls.state, clock=Clock())
        api, _ = graph_read.build_graph(ENV, sender=graph, retry=BoundedBackoff(
            sleep=lambda s: None, jitter=lambda: 0.0))
        run = MailCapture(store, GraphMailReader(api, capture_audience()), CAPTURE,
                          sleep=lambda s: None).run(SCOPE)
        assert run["complete"], run
        items = store.index(READER_A, reader_audience())["items"]
        cls.handles = {name: next(i["l1_handle"] for i in items if i["message_id"] == mid)
                       for name, mid in MESSAGES.items()}
        # The capture's bound guard recorded the tenant's uncleared addresses beside its
        # listing; the class runs without that record (as a store recorded before it, or
        # one whose record aged out): an address no mailbox and no listing holds is then
        # undecided. ``TenantRecordTests`` below covers the record itself.
        cls.record = store.db.execute("SELECT value FROM meta WHERE key='tenant_withheld_at'"
                                      ).fetchone()
        with store.db:
            store.db.execute("DELETE FROM meta WHERE key='tenant_withheld_at'")
        store.close()
        cls.projection = Path(cls.tmp.name) / "ontology.sqlite"
        with MailCaptures(cls.state, internal_domains=SCOPE.internal_domains,
                          exclusion=PeopleExclusion.from_env(ENV)) as mail:
            build_store(cls.projection, schema_loader.load_schema(), {"graph_mail": mail},
                        clock=lambda: NOW,
                        post_project={"mentions": mentions.store_mention_links,
                                      "with_people": people_links_step})

    @classmethod
    def tearDownClass(cls):
        cls.tmp.cleanup()

    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.root = Path(temp.name)
        self.audience = self.root / "audience.json"
        self.audience.write_text(json.dumps({"schema": AUDIENCE_SCHEMA, "tenant": "plx",
                                             "audiences": {}}), encoding="utf-8")

    def runtime(self, environ=EXCLUDED_B) -> CaseRuntime:
        runtime = CaseRuntime(self.root / "state", client=None, audience=self.audience,
                              tenant="plx", live=LiveReaders(audience=reader_audience()),
                              mail_scope=MailScope([UPN_A, UPN_B]),
                              people_exclusion=PeopleExclusion.from_env(environ))
        self.addCleanup(runtime.close)
        runtime.captures = CaseCaptures(runtime, mail_capture_dir=self.state)
        return runtime

    def server(self, environ=EXCLUDED_B) -> MCPServer:
        runtime = self.runtime(environ)
        tools = CaptureCaseHostTools(runtime, READER_A, store_path=self.projection,
                                     mail_capture_dir=self.state,
                                     marking_grants={"pii": READER_A.principals})
        server = MCPServer(case_runtime=runtime, actor=READER_A, ontology=tools)
        self.addCleanup(server.close)
        server.handle({"jsonrpc": "2.0", "id": 1, "method": "initialize", "params": {
            "protocolVersion": "2025-11-25", "capabilities": {},
            "clientInfo": {"name": "participants-test", "version": "1"}}})
        server.handle({"jsonrpc": "2.0", "method": "notifications/initialized"})
        return server

    def call(self, server, name, arguments) -> dict:
        result = _client(server, name, arguments)
        self.assertFalse(result["isError"], result)
        return result["structuredContent"]

    def assert_all_shown(self, answer):
        text = json.dumps(answer)
        for name in MESSAGES:
            self.assertIn(MESSAGES[name], text, name)

    def emails(self, server) -> dict[str, str]:
        """Every Email object ``server``'s reader finds, with its candidate as text."""
        found = self.call(server, "plx.find", EMAIL_LIST)
        return {c["object"]["object_id"]: json.dumps(c) for c in found["candidates"]}

    # ------------------------------------------------------------------ the gate

    def test_the_item_gate_serves_every_message_whoever_took_part(self):
        # Fails on the participant rule (PRIV-1114-1): both copies were withheld.
        for environ in (EXCLUDED_B, ENV):
            gate = item_gate_from_case_runtime(self.runtime(environ))
            self.assertEqual({name: gate(READER_A, handle)
                              for name, handle in self.handles.items()},
                             {"cleared": True, "undecided": True, "excluded": True})
        # No usable list: nothing is served at all (the mailbox owner cannot be decided).
        gate = item_gate_from_case_runtime(self.runtime({}))
        self.assertFalse(any(gate(READER_A, h) for h in self.handles.values()))

    def test_the_directory_resolves_a_participant_as_who_they_are(self):
        """An excluded person, or a tenant address no mailbox holds, resolves as a person
        (who took part decides nothing); only an ambiguous or malformed identity is
        undecided, and an unusable exclusion withholds everything (fail closed)."""
        from operating.people_graph import PERSON, WITHHELD, PeopleDirectory
        runtime = self.runtime(ENV)
        store = MailCaptureStore(self.state, clock=Clock())
        self.addCleanup(store.close)
        for built in (PeopleDirectory.from_store(runtime, store),
                      PeopleDirectory.from_store(self.runtime(), store)):   # B excluded
            self.assertEqual(built.address(UPN_A).state, PERSON)
            self.assertEqual(built.address(UPN_B).state, PERSON)
            self.assertEqual(built.address(UNDECIDED).state, PERSON)   # tenant, held by none
            for bad in ("not-an-address@", "a@b@c.example"):
                self.assertEqual(built.address(bad).state, "undecided", bad)
        unusable = PeopleDirectory(PeopleExclusion(unavailable="excluded_people_file_unreadable"))
        self.assertEqual(unusable.address(SUPPLIER).state, WITHHELD)
        self.assertEqual(PeopleDirectory(None).address(SUPPLIER).state, WITHHELD)

    def test_a_copy_is_read_from_the_capture_never_live(self):
        from unittest import mock

        from operating.ontology_tools_evidence import RuntimeCitations
        runtime = self.runtime()
        runtime.live.mail = mock.Mock()
        reader = RuntimeCitations(runtime, mail_capture_dir=self.state)
        with mock.patch.object(RuntimeCitations, "_read_live",
                               side_effect=AssertionError("read live")):
            for name in MESSAGES:
                read = reader.read(self.handles[name], READER_A)
                self.assertEqual(read["status"], "resolved", name)
                self.assertIn(SUBJECTS[name], json.dumps(read), name)
                runtime.resolve_citation(self.handles[name], READER_A)
        self.assertEqual(runtime.live.mail.method_calls, [])

    # ------------------------------------------------------------------ every tool

    def test_find_object_and_read_show_every_message(self):
        server = self.server()
        found = self.call(server, "plx.find", EMAIL_LIST)
        self.assertEqual(len(found["candidates"]), 3, found)
        self.assert_all_shown(found)
        for object_id in self.emails(server):
            result = self.call(server, "plx.object", {"object_id": object_id})
            self.assertNotIn("error", result, result)
        for name in MESSAGES:
            read = self.call(server, "plx.read", {"citation": self.handles[name]})
            self.assertEqual(read["status"], "resolved", name)
            self.assertIn(SUBJECTS[name], json.dumps(read), name)
        # free text search over the captured messages (the search gate)
        text = json.dumps(self.call(server, "plx.find", {"query": "copy note"}))
        for name in COPIES:
            self.assertIn(MESSAGES[name], text, name)

    def test_around_aggregate_and_query_count_every_message(self):
        server = self.server()
        people = ['Person:graph_mail.people:{"person_key":"%s"}' % address_key(SUPPLIER)]
        around = self.call(server, "plx.around", {
            "from": people[0], "response_format": "detailed",
            "path": [{"link_type": "Email.sent_by_person", "direction": "reverse"}]})
        self.assert_all_shown(around)
        counts = self.call(server, "plx.object", {"object_id": people[0]}).get(
            "linked_counts", [])
        self.assertEqual(sum(c["count"] for c in counts
                             if c["link_type"] == "Email.sent_by_person"), 3, counts)
        aggregate = self.call(server, "plx.aggregate", {
            "object_type": "Email", "measure": {"op": "count"}})
        self.assertEqual([g["value"] for g in aggregate["groups"]], ["3"], aggregate)
        # plx.query composes find, around and aggregate (the host's own call: the agent
        # surface does not list it)
        query = server.ontology.call("plx.query", {"from": {"object_type": "Email"},
                                                   "measures": [{"op": "count"}]}, READER_A)
        self.assertNotIn("error", query, query)
        self.assertTrue(3 in _numbers(query) or '"3"' in json.dumps(query), query)

    def test_a_person_excluded_since_takes_nothing_away(self):
        supplier = 'Person:graph_mail.people:{"person_key":"%s"}' % address_key(SUPPLIER)
        args = {"from": supplier, "response_format": "detailed",
                "path": [{"link_type": "Email.sent_by_person", "direction": "reverse"}]}
        before = self.call(self.server(ENV), "plx.around", args)
        after = self.call(self.server(), "plx.around", args)
        self.assert_all_shown(before)
        self.assert_all_shown(after)


def _numbers(value) -> list:
    if isinstance(value, bool):
        return []
    if isinstance(value, (int, float)):
        return [value]
    if isinstance(value, dict):
        return [n for v in value.values() for n in _numbers(v)]
    if isinstance(value, list):
        return [n for v in value for n in _numbers(v)]
    return []


class TenantRecordTests(unittest.TestCase):
    """The tenant's uncleared addresses (``people_exclusion.tenant_withheld_rows``): with a
    recent record an address the tenant does not hold at all (a former employee's) is no
    current person of ours and withholds nothing; one the record holds stays withheld; no
    record, a stale one or one of another listing decides nothing (fail closed)."""

    PARTNER, GONE = "11111111-1111-4111-8111-111111111111", "gone.person@example-plx.com"

    def guard(self, *, groups=True):
        from datetime import datetime, timezone
        guard = PeopleExclusion([self.PARTNER])
        guard._bound = True
        guard._listing = [(self.PARTNER, "p@example-plx.com", ["p@example-plx.com",
                                                                "alias.p@example-plx.com"]),
                          ("22222222-2222-4222-8222-222222222222", "a@example-plx.com",
                           ["a@example-plx.com", "shared@example-plx.com"]),
                          ("33333333-3333-4333-8333-333333333333", "b@example-plx.com",
                           ["b@example-plx.com", "shared@example-plx.com"])]
        guard._addresses = frozenset({"p@example-plx.com", "alias.p@example-plx.com"})
        guard._listing_at = datetime.now(timezone.utc)
        guard._groups = {"team@example-plx.com": False, "all@example-plx.com": True} \
            if groups else None
        return guard

    def test_the_record_holds_every_uncleared_address_and_no_cleared_one(self):
        from integrations.people_exclusion import address_digest, tenant_withheld_rows
        self.assertIsNone(tenant_withheld_rows(self.guard(groups=False)))
        self.assertIsNone(tenant_withheld_rows(PeopleExclusion([self.PARTNER])))  # unbound
        _at, rows = tenant_withheld_rows(self.guard())
        kinds = dict(rows)
        self.assertEqual(kinds[address_digest("p@example-plx.com")], "excluded")
        self.assertEqual(kinds[address_digest("alias.p@example-plx.com")], "excluded")
        for address in ("shared@example-plx.com", "team@example-plx.com",
                        "all@example-plx.com"):
            self.assertEqual(kinds[address_digest(address)], "uncleared", address)
        for address in ("a@example-plx.com", "b@example-plx.com", self.GONE):
            self.assertNotIn(address_digest(address), kinds, address)
        self.assertNotIn("p@example-plx.com", json.dumps(rows))   # digests only

    def test_the_capture_keeps_a_recent_record_of_the_tenant_listing(self):
        from datetime import datetime, timedelta, timezone
        from integrations.people_exclusion import mail_capture_tenant_withheld
        with tempfile.TemporaryDirectory() as tmp:
            store = MailCaptureStore(Path(tmp), clock=Clock())
            self.addCleanup(store.close)
            self.assertGreater(store.record_tenant_listing(self.guard()), 0)
            # the excluded person's own mailbox is not captured: their alias history is
            # not known, so an address no listing holds decides nothing yet
            self.assertIsNone(mail_capture_tenant_withheld(tmp))
            # captured, with a sent message from an old alias no listing names any more
            with store.db:
                store.db.execute("INSERT INTO mailboxes VALUES (?, ?, '[]', '[]', '{}', ?, ?)",
                                 (self.PARTNER, "p@example-plx.com", "2026-11-01T00:00:00Z",
                                  "2026-11-01T00:00:00Z"))
                store.db.execute("INSERT INTO folders (mailbox_id, folder_key, folder_id, "
                                 "status) VALUES (?, 'sentitems', 'F-SENT', 'complete')",
                                 (self.PARTNER,))
                store.db.execute(
                    "INSERT INTO messages (l1_handle, mailbox_id, message_id, change_key, "
                    "folder_id, record, digest, body_status, recorded_at, last_seen_at) VALUES "
                    "('h-old', ?, 'M-OLD', 'CK', 'F-SENT', ?, 'd', 'none', 'x', 'x')",
                    (self.PARTNER, json.dumps({"from": "old.p@example-plx.com"})))
            self.assertGreater(store.record_tenant_listing(self.guard()), 0)
            recorded = mail_capture_tenant_withheld(tmp)
            self.assertIsNotNone(recorded)
            later = datetime.now(timezone.utc) + timedelta(days=2)
            self.assertIsNone(mail_capture_tenant_withheld(tmp, now=later))   # stale
            # a later listing recorded without a groups listing: the old record no longer
            # matches the listing's time and decides nothing
            with store.db:
                store.db.execute("UPDATE meta SET value='2000-01-01T00:00:00Z' "
                                 "WHERE key='tenant_listing_at'")
            self.assertIsNone(mail_capture_tenant_withheld(tmp))


if __name__ == "__main__":
    unittest.main()
