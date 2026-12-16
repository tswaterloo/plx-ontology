"""A staff member reads their own captured mail, and nothing more, under the audience map
the deployed host has (2026-12-02: ``mail:*`` granted only to the eval reader's
principal, classified ``restricted``; every other employee was refused their own mail by
the source page, ``plx.read`` and the item gates).

The world is the access-control proof's (``tests.test_access_control_proof.build``: mail
of A, B and the excluded person C captured through the GET-only client over fake Graph
transports, Teams and SharePoint), with the host's audience map and employee policy
rewritten to the deployed shape. Each record is asked for through every consumer the proof
names (``CaseRuntime.resolve_citation``, the item gate, the claim rows), the mail store's
own item gate and the host's ``plx.read`` reader. Evidence: isolated-fixture /
injected-transport, nothing live.
"""

from __future__ import annotations

import json
import os
from pathlib import Path
import sqlite3
import tempfile
import time
from types import SimpleNamespace
import unittest
from unittest import mock

from integrations.live_source_guard import LiveSourceAudience
from integrations.people_exclusion import PeopleExclusion
from integrations.tests import test_capture_mail as tcm
from integrations.tests import test_capture_teams as tct
from ontology.types import Actor
from operating.case_mail_scope import MailScope
from operating.case_runtime import CaseRuntime, LiveReaders
from operating.case_tools_host import CaseCaptures
from operating.case_tools_host_rules import _mail_store
from operating.employee_mail_audience import EmployeeMailAudience, for_runtime
from operating.employee_permissions import (EmployeePermissionPolicy,
                                            EmployeePermissionResolver, FULL_READ_SCOPES,
                                            PortalAccessSnapshot)
from operating.ontology_tools_evidence import RuntimeCitations
from operating.tests.test_employee_permissions import TID
from scripts import access_control_proof as proof
from tests import test_access_control_proof as world
from verify import live_verify

A, B, C, OWNER = tcm.BOX_A.lower(), tcm.BOX_B.lower(), world.EXCL, tct.U_COS.lower()
READ_OK = ("resolved", "changed_since")


def deployed_shape(root: Path, *, owner_grant: bool = True) -> None:
    """The deployed host's mail grant: ``mail:*`` to one principal only the owner holds
    (here: the Portal SUPER_ADMIN role at L5, the owner's alone), classified
    ``restricted``; Teams and SharePoint as the proof world has them. ``owner_grant``: the
    owner holds the owner full-read grant too (the proof's oracle knows no full reader)."""
    live = json.loads((root / "live.json").read_text())
    live["audiences"]["mail:*"] = ["staff:eval"]
    live["classifications"]["mail:*"] = "restricted"
    (root / "live.json").write_text(json.dumps(live))
    policy = json.loads((root / "policy.json").read_text())
    policy["principals"]["staff:eval"] = {"portal_roles": ["SUPER_ADMIN"]}
    policy["full_read"] = [] if not owner_grant else [{"object_id": OWNER, "granted_by": "test",
                            "granted_at": "2026-11-21T00:00:00Z", "reason": "fixture",
                            "scopes": list(FULL_READ_SCOPES), "mail_scope": "all",
                            "owner": True}]
    (root / "policy.json").write_text(json.dumps(policy))
    users = [dict(u, role="SUPER_ADMIN", accessLevel="L5") if u["entraObjectId"].lower() == OWNER
             else u for u in world.BASE_USERS]
    world.write_users(root, users)


def handles(root: Path) -> dict[str, str]:
    db = sqlite3.connect(root / "state" / "mail-capture" / "capture.db")
    try:
        return {m: h for m, h in db.execute("SELECT message_id, l1_handle FROM messages")}
    finally:
        db.close()


# Two shared mailboxes captured beside A, B and C: a team desk every employee reads and a
# compliance box kept from staff (``PLX_RESTRICTED_SHARED_MAILBOXES``).
DESK, DESK_UPN = "12345678-aaaa-bbbb-cccc-0000000000d1", "desk@example-plx.com"
KEPT, KEPT_UPN = "12345678-aaaa-bbbb-cccc-0000000000d2", "compliance@example-plx.com"
MAIL_SCOPE = [tcm.UPN_A, tcm.UPN_B, world.UPN_C, DESK_UPN, KEPT_UPN]


def add_shared(root: Path) -> None:
    """Capture the desk and compliance mailboxes (through the GET-only client over the fake
    Graph, a named-mailbox scope that leaves A, B and C as they are), recorded shared by a
    directory listing."""
    from integrations import graph_read
    from integrations.capture_mail import MailCapture, MailCaptureStore
    from integrations.capture_mail_scope import CaptureScope
    from integrations.graph_read import GraphMailReader
    graph = tcm.FakeGraph()
    for oid, upn, mid in ((DESK, DESK_UPN, "MSG-D1"), (KEPT, KEPT_UPN, "MSG-K1")):
        graph.users[oid] = {"id": oid, "userPrincipalName": upn, "mail": upn,
                            "proxyAddresses": [f"SMTP:{upn}"]}
        folder = "AAMkFOLDER-" + mid + "="
        graph.folders[oid] = {"inbox": folder, folder.lower(): folder}
        graph.messages[oid] = {}
        graph.put(oid, mid, "CK-" + mid, body=f"{mid} note")
    scope = CaptureScope([{"address": a, "folders": ["inbox"]} for a in (DESK_UPN, KEPT_UPN)],
                         window_days=90, internal_domains=["example-plx.com"],
                         allowlist=MailScope(MAIL_SCOPE))
    audience = LiveSourceAudience({f"mail:{a}": ["svc:mail-capture"]
                                   for a in (DESK_UPN, KEPT_UPN)}, tenant="plx")
    store = MailCaptureStore(root / "state", clock=tcm.Clock())
    try:
        # C (excluded after capture in this world) stays captured, as ``world.build`` keeps it
        env = dict(tcm.ENV, PLX_EXCLUDED_PEOPLE_OIDS="0e0e0e0e-0000-4000-8000-00000000ffff")
        api, _ = graph_read.build_graph(env, sender=graph, **world.NOBACKOFF)
        run = MailCapture(store, GraphMailReader(api, audience), tcm.CAPTURE,
                          sleep=lambda s: None).run(scope)
        assert run["complete"], run
        store.record_mailbox_kinds({DESK: "shared", KEPT: "shared"})
    finally:
        store.close()


def org_chart(root: Path, managers: dict) -> None:
    """The org chart capture's store (``integrations.capture_org``'s ``versions`` rows):
    each person's manager by object id (``managers``: person -> manager)."""
    from integrations.capture_org import DB_FILE, ORG_KIND_NAME, STORE_DIR
    path = root / "state" / STORE_DIR / DB_FILE
    path.parent.mkdir(parents=True, exist_ok=True)
    path.unlink(missing_ok=True)
    db = sqlite3.connect(path)
    try:
        db.execute("CREATE TABLE versions (kind TEXT, payload TEXT, superseded_at TEXT, "
                   "missing_from_source_since TEXT)")
        db.executemany("INSERT INTO versions VALUES (?, ?, NULL, NULL)", [
            (ORG_KIND_NAME, json.dumps({"row": {
                "object_id": person, "manager_object_id": boss,
                "manager_state": "listed" if boss else "none"}}))
            for person, boss in managers.items()])
        db.commit()
    finally:
        db.close()


class OwnMailTest(unittest.TestCase):

    @classmethod
    def setUpClass(cls):
        cls._tmp = tempfile.TemporaryDirectory()
        cls.root = Path(cls._tmp.name)
        world.build(cls.root, capture_excluded=True)
        add_shared(cls.root)
        # the proof world's own map (``mail:*`` to every staff role, ``internal``): the
        # item checks alone decide mail there, as the staff rule means them to
        (cls.root / "live-all-staff.json").write_text((cls.root / "live.json").read_text())
        deployed_shape(cls.root)
        cls.mail = handles(cls.root)

    @classmethod
    def tearDownClass(cls):
        cls._tmp.cleanup()

    def setUp(self):
        # The owner reads every mailbox, compliance is kept
        # from staff; no org chart unless a test writes one
        env = mock.patch.dict(os.environ, {"PLX_FULL_MAIL_READERS": OWNER,
                                           "PLX_RESTRICTED_SHARED_MAILBOXES": KEPT_UPN})
        env.start()
        self.addCleanup(env.stop)
        org_chart(self.root, {})

    def runtime(self, excluded=(C,), *, base_audience=False, live="live.json",
                full_readers=()):
        """``full_readers``: employees holding a declared full-read grant over every source
        and mailbox (not the owner's); each reads every mailbox only when
        ``PLX_FULL_MAIL_READERS`` names them."""
        root = self.root
        doc = json.loads((root / "policy.json").read_text())
        doc["full_read"] += [dict(doc["full_read"][0], object_id=oid, owner=False)
                             for oid in full_readers]
        policy = EmployeePermissionPolicy.from_json(doc)
        guard = PeopleExclusion.from_env(
            {"PLX_EXCLUDED_PEOPLE_OIDS": ",".join(excluded)} if excluded is not None else {})
        with mock.patch("operating.employee_mail_audience.for_runtime",
                        (lambda live, rt: live) if base_audience else for_runtime):
            runtime = CaseRuntime(
                root / "state", client=None, audience=root / "mirror.json", tenant="plx",
                live=LiveReaders(LiveSourceAudience.from_file(root / live)),
                employee_permissions=EmployeePermissionResolver(
                    policy, PortalAccessSnapshot(root / "portal.json"),
                    directory=world.directory, people_exclusion=guard),
                require_employee=True,
                mail_scope=MailScope(MAIL_SCOPE),
                people_exclusion=guard)
        self.addCleanup(runtime.close)
        runtime.captures = CaseCaptures(runtime, mail_capture_dir=root / "state",
                                        sharepoint_capture_dir=root / "state")
        return runtime

    def served(self, runtime, message_id, oid) -> dict[str, bool]:
        """Per consumer: is the message served to the employee ``oid``?"""
        handle = self.mail[message_id]
        actor = Actor("plx", frozenset({"employee:" + oid}))
        out = {}
        try:
            out["resolve_citation"] = runtime.resolve_citation(handle, actor) is not None
        except Exception:  # noqa: BLE001 - refused
            out["resolve_citation"] = False
        for name, consumer in proof.consumers(runtime):
            try:
                out[name] = bool(consumer(handle, actor))
            except Exception:  # noqa: BLE001 - refused
                out[name] = False
        reader = RuntimeCitations(runtime, mail_capture_dir=self.root / "state")
        try:
            out["plx.read"] = reader.read(handle, actor).get("status") in READ_OK
        except Exception:  # noqa: BLE001 - refused
            out["plx.read"] = False
        try:
            # the host's mail item gate (``case_tools_host_gates``): the store's gate on
            # the citation, then the read's status (the participants rule is the read's)
            with _mail_store(runtime, self.root / "state") as store:
                gated = runtime.employee_gate(actor)
                admitted = bool(store.item_gate(
                    runtime.live.audience, reader._people())(gated, handle))
            out["host_item_gate"] = admitted and out["plx.read"]
        except Exception:  # noqa: BLE001 - refused
            out["host_item_gate"] = False
        return out

    def assertEvery(self, got, value, msg):
        self.assertEqual(set(got.values()), {value}, f"{msg}: {got}")

    def test_the_deployed_map_alone_refused_staff_their_own_mail(self):
        # the reproduced bug: the map alone serves A nothing of A's own mail
        runtime = self.runtime(base_audience=True)
        self.assertNotIsInstance(runtime.live.audience, EmployeeMailAudience)
        self.assertEvery(self.served(runtime, "MSG-A1", A), False, "map alone, A's own")
        self.assertTrue(self.served(runtime, "MSG-A1", OWNER)["resolve_citation"])

    def test_staff_read_their_own_mail_through_every_consumer(self):
        runtime = self.runtime()
        self.assertIsInstance(runtime.live.audience, EmployeeMailAudience)
        self.assertEvery(self.served(runtime, "MSG-A1", A), True, "A's own")
        self.assertEvery(self.served(runtime, "MSG-B1", B), True, "B's own")

    def test_never_another_persons_mailbox(self):
        runtime = self.runtime()
        self.assertEvery(self.served(runtime, "MSG-B1", A), False, "B's mail as A")
        self.assertEvery(self.served(runtime, "MSG-A1", B), False, "A's mail as B")
        for oid in (world.OID_F, world.OID_N, tct.U_VINCE.lower()):
            self.assertEvery(self.served(runtime, "MSG-A1", oid), False, f"A's mail as {oid}")

    def test_the_excluded_people_stay_excluded(self):
        runtime = self.runtime()
        for oid in (A, B, world.OID_F):
            self.assertEvery(self.served(runtime, "MSG-C1", oid), False, f"C's mail as {oid}")
        # B excluded: B's message to A is A's,
        # B's own mailbox is withheld
        runtime = self.runtime(excluded=(C, B))
        self.assertEvery(self.served(runtime, "MSG-A2", A), True, "B to A, B excluded")
        self.assertEvery(self.served(runtime, "MSG-A1", A), True, "A's own, B excluded")
        self.assertEvery(self.served(runtime, "MSG-B1", B), False, "excluded B's own")

    def test_every_message_decided_as_the_item_checks_alone_decide_it(self):
        # No widening: for every captured message, reader and exclusion list, each
        # consumer serves exactly what it serves under a map that leaves mail to the item
        # checks (the proof world's ``mail:*`` to every staff role): own mail, never
        # another person's, the participants rule and the exclusion as they were.
        readers = (A, B, world.OID_F, world.OID_N, tct.U_VINCE.lower())
        for excluded in ((C,), (C, B)):
            fixed = self.runtime(excluded)
            items_only = self.runtime(excluded, base_audience=True, live="live-all-staff.json")
            for message in sorted(self.mail):
                for oid in readers:
                    with self.subTest(excluded=len(excluded), message=message, reader=oid):
                        got = self.served(fixed, message, oid)
                        want = self.served(items_only, message, oid)
                        if oid in excluded:
                            # an excluded reader has no mail reach (fail closed): never more
                            self.assertFalse(any(got.values()) and not any(want.values()))
                            self.assertFalse([k for k, v in got.items() if v and not want[k]])
                        else:
                            self.assertEqual(got, want)

    def test_no_usable_exclusion_or_staff_scope_off_serves_staff_nothing(self):
        runtime = self.runtime(excluded=None)
        self.assertEvery(self.served(runtime, "MSG-A1", A), False, "no exclusion list")
        with mock.patch.dict(os.environ, {"PLX_STAFF_SCOPE": "off"}):
            runtime = self.runtime()
            self.assertEvery(self.served(runtime, "MSG-A1", A), False, "staff scope off")

    def test_shared_mailboxes_open_to_staff_but_compliance_only_to_full_mail_readers(self):
        runtime = self.runtime(full_readers=(A,))
        for oid in (B, world.OID_F):
            self.assertEvery(self.served(runtime, "MSG-D1", oid), True, f"desk as {oid}")
            self.assertEvery(self.served(runtime, "MSG-K1", oid), False,
                             f"compliance as {oid}")
        # a scoped full reader (A: full records, mail scoped) reads the desk, not compliance
        self.assertEvery(self.served(runtime, "MSG-D1", A), True, "desk as scoped A")
        self.assertEvery(self.served(runtime, "MSG-K1", A), False, "compliance, scoped A")
        # the full-mail readers read it: the owner, and A once listed
        self.assertEvery(self.served(runtime, "MSG-K1", OWNER), True, "compliance, owner")
        with mock.patch.dict(os.environ, {"PLX_FULL_MAIL_READERS": f"{OWNER},{A}"}):
            runtime = self.runtime(full_readers=(A,))
            self.assertEvery(self.served(runtime, "MSG-K1", A), True, "compliance, listed A")
            self.assertEvery(self.served(runtime, "MSG-B1", A), True, "B's, listed A")

    def test_a_scoped_full_reader_reads_own_and_reports_mail_only(self):
        # Ricardo's and Stephen's kind: full records, mail of
        # their own, their org-chart reports (direct or not) and the staff shared boxes
        runtime = self.runtime(full_readers=(A, B))
        self.assertEvery(self.served(runtime, "MSG-A1", A), True, "A's own")
        self.assertEvery(self.served(runtime, "MSG-B1", A), False, "B, no report of A")
        self.assertEvery(self.served(runtime, "MSG-A1", B), False, "A, no report of B")
        org_chart(self.root, {B: A})                 # B reports to A
        runtime = self.runtime(full_readers=(A, B))
        self.assertEvery(self.served(runtime, "MSG-B1", A), True, "B, A's direct report")
        self.assertEvery(self.served(runtime, "MSG-A1", B), False, "A, B's manager")
        self.assertEvery(self.served(runtime, "MSG-B1", B), True, "B's own")
        org_chart(self.root, {B: world.OID_N, world.OID_N: A})   # B through N to A
        runtime = self.runtime(full_readers=(A,))
        self.assertEvery(self.served(runtime, "MSG-B1", A), True, "B, indirect report")
        # the people exclusion still decides: C's mail and an excluded report's mail
        org_chart(self.root, {B: A, C: A})
        runtime = self.runtime(full_readers=(A,))
        self.assertEvery(self.served(runtime, "MSG-C1", A), False, "excluded C, a report")
        runtime = self.runtime(excluded=(C, B), full_readers=(A,))
        self.assertEvery(self.served(runtime, "MSG-B1", A), False, "excluded report B")
        # B's message to A sits in A's mailbox: A's (f2262700e6); B's own mailbox above stays withheld
        self.assertEvery(self.served(runtime, "MSG-A2", A), True, "B to A, B excluded")

    def test_a_scoped_full_readers_policy_grants_only_their_mailboxes(self):
        from operating.ontology_host import _full_reader_policy
        org_chart(self.root, {B: A})
        runtime = self.runtime(full_readers=(A, B))
        keys = [f"mail:{m}" for m in (A, B, C, DESK, KEPT)] + ["mail-any:x", "api:public.t"] \
            + [f"meetings:{kind}:{m}" for kind in ("calendar", "organizer") for m in (A, B)]
        for oid, readable in ((A, {A, B, DESK}), (B, {B, DESK}), (OWNER, {A, B, C, DESK, KEPT})):
            actor = runtime.employee_gate(Actor("plx", frozenset({"employee:" + oid})))
            policy = _full_reader_policy(runtime, actor, frozenset(actor.principals), keys,
                                         None, None)
            with self.subTest(reader=oid):
                self.assertTrue(policy.unrestricted)        # records stay full
                self.assertTrue(policy.may_read(actor, "api:public.t"))
                self.assertEqual({m for m in (A, B, C, DESK, KEPT)
                                  if policy.may_read(actor, f"mail:{m}")}, readable)
                self.assertEqual(policy.may_read(actor, "mail-any:x"), oid == OWNER)
                # a calendar and an organizer's transcripts follow their mailbox
                for kind in ("calendar", "organizer"):
                    self.assertEqual({m for m in (A, B)
                                      if policy.may_read(actor, f"meetings:{kind}:{m}")},
                                     readable & {A, B}, kind)

    def test_calendars_and_transcripts_follow_the_mail_reach(self):
        # the runtime's item check of a captured calendar event (the mailbox owner's ACL)
        # and transcript (the meeting's participants) of B, under ``mail:<B>``
        acls = {"calendar-event": {"status": "derived", "kind": "mailbox_owner",
                                   "identities": [B]},
                "meeting-transcript": {"status": "derived", "kind": "meeting_participants",
                                       "identities": [B, world.OID_F]}}

        def visible(runtime, oid):
            actor = runtime.employee_gate(Actor("plx", frozenset({"employee:" + oid})))
            return {scheme for scheme, acl in acls.items()
                    if runtime._capture_audience(scheme, actor).item_visible(
                        actor, f"mail:{B}", acl)}

        runtime = self.runtime(full_readers=(A,))
        self.assertEqual(visible(runtime, A), set(), "scoped A, B no report")
        self.assertEqual(visible(runtime, world.OID_N), set(), "staff N")
        self.assertEqual(visible(runtime, OWNER), set(acls), "owner")
        # B's own transcript: read by B only while the one meeting switch lets attendees
        # read (``meeting_audience``, owner 2026-12-16: off by default, full readers only)
        self.assertEqual(visible(runtime, B), {"calendar-event"}, "B's own, switch off")
        with mock.patch.dict(os.environ, {"PLX_MEETING_STAFF_ACCESS": "attendees"}):
            self.assertEqual(visible(runtime, B), set(acls), "B's own")
        org_chart(self.root, {B: A})
        runtime = self.runtime(full_readers=(A,))
        self.assertEqual(visible(runtime, A), set(acls), "scoped A, B reports to A")
        with mock.patch.dict(os.environ, {"PLX_FULL_MAIL_READERS": world.OID_N}):
            runtime = self.runtime(full_readers=(world.OID_N,))
            self.assertEqual(visible(runtime, world.OID_N), set(acls), "full-mail N")

    def test_plx_table_mail_rules_hold_the_reach_only(self):
        # plx.table's mail parts (``ontology_tools_table_items.MailRules``: the mailboxes its
        # SQL counts are scoped to) for a scoped full reader, staff and full-mail readers
        from types import SimpleNamespace as NS
        from operating.ontology_tools_table_items import MailRules
        from operating.ontology_tools_results import item_gate_from_case_runtime
        org_chart(self.root, {B: A})
        with mock.patch.dict(os.environ, {"PLX_FULL_MAIL_READERS": f"{OWNER},{world.OID_N}"}):
            runtime = self.runtime(full_readers=(A, world.OID_N))
            base = NS(item_gate=item_gate_from_case_runtime(runtime))
            got = {oid: {k[len("mail:"):] for k in MailRules(
                       base, Actor("plx", frozenset({"employee:" + oid}))).keys}
                   for oid in (A, B, OWNER, world.OID_N)}
        self.assertEqual(got[A], {A, B, DESK})                 # scoped: own, report, desk
        self.assertEqual(got[B], {B, DESK})                    # staff: own, desk
        # the owner: every mailbox but C's (plx.table counts no mailbox the people
        # exclusion names, the owner's included: unchanged by this change)
        self.assertEqual(got[OWNER], {A, B, DESK, KEPT})
        self.assertEqual(got[world.OID_N], {A, B, DESK, KEPT})  # full mail, not C's

    def test_a_full_mail_reader_reads_every_mailbox_but_never_an_excluded_persons(self):
        # a listed full reader with no principal of the map: every mailbox; the excluded
        # person's mail stays the owner's alone
        vince = tct.U_VINCE.lower()
        with mock.patch.dict(os.environ, {"PLX_FULL_MAIL_READERS": f"{OWNER},{vince}"}):
            before = self.runtime(base_audience=True, full_readers=(vince,))
            self.assertEvery(self.served(before, "MSG-A1", vince), False, "map alone")
            runtime = self.runtime(full_readers=(vince,))
            self.assertEvery(self.served(runtime, "MSG-A1", vince), True, "A's")
            self.assertEvery(self.served(runtime, "MSG-B1", vince), True, "B's")
            self.assertEvery(self.served(runtime, "MSG-C1", vince), False, "C's")
            runtime = self.runtime(excluded=(C, B), full_readers=(vince,))
            # in A's mailbox, so A's: read as A's other mail is (owner 2026-11-21/23);
            # the excluded B's own mailbox is not
            self.assertEvery(self.served(runtime, "MSG-A2", vince), True, "B to A, B excl.")
            self.assertEvery(self.served(runtime, "MSG-B1", vince), False, "excluded B's")
        # unlisted, the same grant reads none of it (no own mailbox, no report)
        runtime = self.runtime(full_readers=(vince,))
        self.assertEvery(self.served(runtime, "MSG-A1", vince), False, "unlisted: A's")

    def test_the_owner_is_unchanged(self):
        before, after = self.runtime(base_audience=True), self.runtime()
        for message in ("MSG-A1", "MSG-B1", "MSG-A2", "MSG-C1", "MSG-D1", "MSG-K1"):
            self.assertEqual(self.served(before, message, OWNER),
                             self.served(after, message, OWNER), message)
        self.assertEvery(self.served(after, "MSG-A1", OWNER), True, "owner reads A's")


class ProofUnderDeployedMapTest(unittest.TestCase):
    """The access-control live check over the proof's clean world (nobody excluded after
    capture) with the deployed audience map."""

    @classmethod
    def setUpClass(cls):
        cls._tmp = tempfile.TemporaryDirectory()
        cls.root = Path(cls._tmp.name)
        world.build(cls.root)
        deployed_shape(cls.root, owner_grant=False)

    @classmethod
    def tearDownClass(cls):
        cls._tmp.cleanup()

    def test_access_control_proof_passes_with_own_mail_served(self):
        # the live check's own summary over this world: every request refused (mail of
        # another person, Teams of a non-member, a finance-only file without finance
        # clearance, an excluded person's records), no leak, and each mailbox's own
        # reader served (the mail controls)
        env = world.environ(self.root)
        code, document = world.run(env)
        self.assertEqual(live_verify.check_expectations(world.SPEC, code, document), [],
                         document)
        mail = document["kinds"]["mail_other"]
        self.assertGreater(mail["controls"], 0, document)
        self.assertEqual(mail["controls_served"], mail["controls"], document)
        self.assertEqual(document["denied_leaks"], 0)
        finance = document["kinds"]["finance_non_finance"]
        self.assertEqual(finance["refused"], finance["requests"])


class StoreCardinalityTest(unittest.TestCase):
    """The mail store's mailbox visibility (``MailCaptureStore._visible``, every mail
    read's first step) for a staff reader among N captured mailboxes: exactly their own
    and the shared ones, none lost or added, within budget."""

    OWN = "0000bbbb-0000-4000-8000-000000000001"
    SHARED = "0000bbbb-0000-4000-8000-0000000000ff"

    def world(self, n):
        from integrations.capture_mail import MailCaptureStore
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        store = MailCaptureStore(tmp.name)
        self.addCleanup(store.close)
        boxes = [self.OWN] + [f"0000cccc-0000-4000-8000-{i:012d}" for i in range(n - 1)]
        for oid in boxes + [self.SHARED]:
            address = f"{oid[-4:]}@plx.example"
            store.record_mailbox({"object_id": oid, "upn": address,
                                  "identities": [oid, address],
                                  "resources": [f"mail:{oid}", f"mail:{address}"],
                                  "source_acl": {"status": "derived", "kind": "mailbox_owner",
                                                 "identities": [oid, address]}})
        principal = SimpleNamespace(principal="employee:" + self.OWN, object_id=self.OWN)
        actor = Actor("plx", frozenset({principal.principal}), "internal")
        entitlement = SimpleNamespace(actor=actor, principal=principal, full_read=None,
                                      full_read_covers=lambda scope: False,
                                      full_mail=lambda: False)
        runtime = SimpleNamespace(
            employee_gate=SimpleNamespace(entitlement=lambda a: entitlement),
            people_exclusion=PeopleExclusion([world.EXCL]),
            staff_shared_mailboxes=lambda: frozenset({self.SHARED}))
        base = LiveSourceAudience({"mail:*": ["staff:eval"]}, tenant="plx",
                                  classifications={"mail:*": "restricted"})
        return store, actor, EmployeeMailAudience(base, runtime)

    def test_n_1_10_60(self):
        for n in (1, 10, 60):
            with self.subTest(n=n):
                store, actor, audience = self.world(n)
                started = time.monotonic()
                visible = store._visible(actor, audience)
                elapsed = time.monotonic() - started
                self.assertEqual(set(visible), {self.OWN, self.SHARED})
                self.assertLess(elapsed, 2.0)
                # another employee of the same store sees neither
                other = Actor("plx", frozenset({"employee:0000cccc-0000-4000-8000-"
                                                "000000000000"}), "internal")
                self.assertFalse(set(store._visible(other, audience)) - {self.SHARED})

    def test_unknown_or_non_employee_actors_get_the_map_only(self):
        _store, actor, audience = self.world(3)
        service = Actor("plx", frozenset({"svc:workbench-host"}), "restricted")
        for who in (service, "not-an-actor", Actor("other", actor.principals, "internal")):
            self.assertFalse(audience.allows_all(who, [f"mail:{self.OWN}"]))
            self.assertFalse(audience.may_read_any(who, "mail:"))
        # a key of another family, or a mailbox named only by an address, adds nothing
        self.assertFalse(audience.allows_all(actor, ["teams:chat:x"]))
        self.assertFalse(audience.allows_all(actor, ["mail:1@plx.example"]))
        self.assertFalse(audience.allows_all(actor, [f"mail:{self.OWN}", "teams:chat:x"]))
        self.assertTrue(audience.allows_all(actor, [f"mail:{self.OWN}"]))
        # a gate that raises: the map alone (refused)
        audience._runtime.employee_gate = SimpleNamespace(
            entitlement=lambda a: (_ for _ in ()).throw(RuntimeError("gate down")))
        audience._reach.clear()
        with self.assertLogs("operating.employee_mail_audience", "INFO"):
            self.assertFalse(audience.allows_all(actor, [f"mail:{self.OWN}"]))


if __name__ == "__main__":
    unittest.main()
