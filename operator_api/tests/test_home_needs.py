"""Home's "Needs you" (/api/home/needs) is the one per-person model judgement
(``operator_api.needs_you`` over ``operating.needs_judgement``, owner 12-09): what the model
chose work for in the person's messages and events, and its alerts on business records, in
the model's own words and order; the person's dismiss and later choices remembered and shown
in the older group, never dropped; only the reader's own judgement; each source's failure
said. Evidence label: isolated-fixture (a real Autopilot queue file, synthetic rows)."""
from __future__ import annotations

from datetime import datetime, timedelta, timezone
import json
import os
from pathlib import Path
import tempfile
from types import SimpleNamespace
import unittest
from unittest.mock import patch

from operating import autopilot_queue, needs_judgement as nj
from operator_api import home_needs as hn
from operator_api import needs_you
from operator_api.mock import MockBackend
from operator_api.backend_common import PREWARM_SCREENS, SCREENS_AHEAD
from operator_api.tests.test_app_api import mock_client, signed_in

NOW = datetime(2026, 12, 9, 15, 0, tzinfo=timezone.utc)
ME, OTHER = "0000aaaa-0000-0000-0000-000000000001", "0000bbbb-0000-0000-0000-000000000002"


def reader():
    return SimpleNamespace(
        key="reader",
        display_name="Demo Reader",
        session=SimpleNamespace(access=None, view_as=False),
    )


def owner_reader(*, view_as: bool = False):
    return SimpleNamespace(
        key="owner",
        display_name="Owner",
        session=SimpleNamespace(access=None, view_as=view_as),
    )


class Host:
    """A backend with a real Autopilot queue file and no business records connection."""

    def __init__(self, tmp: str, *, owners=(ME,)) -> None:
        self.state_dir = tmp
        self.queue_path = Path(tmp) / "autopilot" / "autopilot.sqlite"
        self.queue = autopilot_queue.Queue(self.queue_path)
        self.owners = set(owners)

    def _apa_me(self, reader):
        return self.owners

    def _ap_queue_path(self):
        return self.queue_path

    def judge(self, owner, n, *, when="today", title=None, records=(), minutes=0, conv=None,
              why=None, evidence=None):
        at = NOW - timedelta(minutes=minutes)
        event = {"event_id": f"ev{n}", "event_type": "message.received",
                 "at": at.isoformat(), "channel": "mail", "object_type": "Email",
                 "object_id": f"m{n}", "sender": f"s{n}@example.com",
                 "sender_name": f"Sender {n}", "subject": f"subject {n}",
                 "records": list(records), **({"conversation_id": conv} if conv else {})}
        decision = {"capability": "reply", "why": why or f"the model's reason {n}",
                    "evidence": evidence if evidence is not None else [f"exact words {n}"],
                    "model": "haiku", "title": title if title is not None
                    else f"the model's title {n}", "when": when}
        with self.queue.conn:
            self.queue.add_event(event, NOW.isoformat())
            nj.keep(self.queue.conn, owner, event, decision, NOW)
        return event


def me():
    return SimpleNamespace(key="me", email="me@ours.example",
                           session=SimpleNamespace(access=None, view_as=False, identities=()))


def alert(handle, why, *, when="now", title="a record changed", evidence=(), cited=()):
    return {"handle": handle, "why": why, "since": NOW - timedelta(hours=1),
            "judged": {"when": when, "title": title, "evidence": list(evidence)},
            "cited": [{"handle": h, "label": h.upper(), "type": "PurchaseOrder"}
                      for h in cited]}


class TheJudgementAsIs(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.host = Host(self.tmp.name)

    def tearDown(self):
        self.host.queue.close()
        self.tmp.cleanup()

    def build(self, records=None):
        got = ([nj.from_alert(r) for r in records or ()],
               needs_you._part("alerts", "ok", total=len(records or ())))
        with patch.object(needs_you, "_records", return_value=got):
            return hn.build(self.host, me(), None)

    def test_model_words_and_order_only_the_readers_own(self):
        """Title, reason and quoted words are shown exactly as the model wrote them
        (nothing cleaned or guessed); the model's when orders the list, newest first
        within it, an unstated when last; another person's judgement never shows."""
        raw = "Ricardo:  expand the data access?? (5 days)"
        self.host.judge(ME, 1, when="later", minutes=5)
        self.host.judge(ME, 2, when="now", minutes=50, title=raw)
        self.host.judge(ME, 3, when="now", minutes=10)
        self.host.judge(ME, 4, when="whenever", minutes=1)
        self.host.judge(OTHER, 5, when="now")
        got = self.build()
        self.assertEqual([i.id for i in got.items],
                         ["event:ev3", "event:ev2", "event:ev1", "event:ev4"])
        two = got.items[1]
        self.assertEqual((two.title, two.line, two.quote),
                         (raw, "the model's reason 2", "exact words 2"))
        self.assertEqual([i.action_label for i in got.items],
                         ["Now", "Now", "Later", "When not stated"])
        self.assertEqual(two.href, "/object/Email/m2")
        self.assertNotIn("event:ev5", [i.id for i in got.items + got.older_items])
        self.assertEqual(got.total, 4)

    def test_a_roles_shared_need_reaches_its_members_only_where_it_opens_for_them(self):
        """HANDOFF 3a: a role's shared list (``pool:<role>``) never reached Needs you. It is
        kept once for the role and shown to each member, said as shared, only where the
        role's prepared item for that event passes the reader's own checks (``_ap_visible``);
        a non-member never sees it; an unreadable check shows none and says so."""
        self.host.judge("pool:purchasing", 1, when="now")
        self.host.judge("pool:purchasing", 2, when="today")
        self.host.judge("pool:sales", 3, when="now")
        self.host._apa_pools = lambda r: ("pool:purchasing",)
        self.host._ap_visible = lambda r, pools=(): [
            {"event_id": "ev1", "pooled": "pool:purchasing"}]
        got = self.build()
        self.assertEqual([i.id for i in got.items], ["event:ev1"])     # ev2 not open to me
        self.assertEqual(got.items[0].rank_reasons, ["Shared with the purchasing role"])
        work = next(p for p in got.parts if p.source == "work")
        self.assertIn("1 shared item(s) of your role are not shown", work.note or "")

        def broken(r, pools=()):
            raise OSError("queue locked")
        self.host._ap_visible = broken
        got = self.build()
        self.assertEqual(got.items, [])
        self.assertIn("2 shared item(s)", next(p for p in got.parts
                                                if p.source == "work").note or "")
        del self.host._apa_pools                                         # not a member
        self.assertEqual(self.build().items, [])

    def test_a_message_and_a_record_change_about_one_record_are_one_item(self):
        self.host.judge(ME, 1, when="soon", records=["po:100439"])
        self.host.judge(ME, 2, when="today")
        got = self.build([alert("po:100439", "PO 100439 is 9 days late; the supplier asked "
                                "for a new date.", when="now",
                                evidence=["days_late: 2 -> 9"], cited=["po:100439"])])
        self.assertEqual(len(got.items), 2)
        lead = got.items[0]
        self.assertEqual(lead.id, "alert:po:100439")          # the more urgent leads
        self.assertIn("the model's reason 1", lead.line)      # both reasons kept
        self.assertIn("9 days late", lead.line)
        self.assertEqual(set(lead.facts), {"exact words 1", "days_late: 2 -> 9"})
        self.assertEqual(lead.links[0].href, "/source?handle=po%3A100439")

    def test_judged_record_changes_carry_what_the_app_groups_by(self):
        """The restored app groups Needs you by kind and the record's own type: a Batch
        under quality holds, a Customer alert under customers ordering less, the rest
        (late orders) under late orders and other alerts. A model alert is ``alert`` with
        its lead record's type, and its words are the model's."""
        rows = [alert("lot:7", "Lot 7 went on hold.", title="Lot 7 on hold", cited=["lot:7"]),
                alert("cust:9", "Orders fell by half.", title="Acme ordering less",
                      cited=["cust:9"]),
                alert("po:5", "PO 5 is late.", title="PO 5 late", cited=["po:5"])]
        rows[0]["cited"][0]["type"] = "Batch"
        rows[1]["cited"][0]["type"] = "Customer"
        got = {i.id: i for i in self.build(rows).items}
        self.assertEqual({k: (i.kind, i.object_type, i.title) for k, i in got.items()}, {
            "alert:lot:7": ("alert", "Batch", "Lot 7 on hold"),
            "alert:cust:9": ("alert", "Customer", "Acme ordering less"),
            "alert:po:5": ("alert", "PurchaseOrder", "PO 5 late")})
        self.assertEqual(got["alert:lot:7"].line, "Lot 7 went on hold.")

    def test_dismissed_later_and_answered_go_older_with_the_reason_never_dropped(self):
        self.host.judge(ME, 1)
        self.host.judge(ME, 2)
        self.host.judge(ME, 3, conv="thread-3")
        self.host.judge(ME, 4)
        store = hn.item_state_store(self.host)
        store.set_state("me", "event:ev1", "closed")
        store.set_state("me", "event:ev2", "snoozed",
                        until=(datetime.now(timezone.utc) + timedelta(hours=5)).isoformat())
        self.host.queue.note_sent([{"owner": ME, "conversation": "thread-3", "to": ["s3@example.com"],
                                    "at": (NOW + timedelta(minutes=5)).isoformat()}])
        self.host.queue.conn.commit()
        got = self.build()
        self.assertEqual([i.id for i in got.items], ["event:ev4"])
        older = {i.id: i.rank_reasons[0] for i in got.older_items}
        self.assertEqual(set(older), {"event:ev1", "event:ev2", "event:ev3"})
        self.assertEqual(older["event:ev1"], "You marked it done.")
        self.assertTrue(older["event:ev2"].startswith("You moved it to later"))
        self.assertEqual(older["event:ev3"], "You have written in this conversation since.")
        store.set_state("me", "event:ev1", "open")      # restored: back in the list
        self.assertIn("event:ev1", [i.id for i in self.build().items])

    def test_work_the_settle_pass_closed_goes_older_with_its_reason(self):
        """12-15 trust watch: an MC approval decided at source (its prepared item closed
        ``approval_decided`` by the settle pass) stayed on Needs you, 183 of 326 live items so.
        The queue's own record of closed work moves a need to the older group with the
        pass's reason and day; work still open, moved to another list, or never prepared
        keeps it in the list. Nothing is dropped."""
        def item(n, event, state, reason=None, at=None, owner=ME):
            self.host.queue.add_item({
                "item_id": f"it{n}", "event_id": event, "autopilot": "job_approval",
                "owner": owner, "title": "t", "body": {}, "audiences": [], "markings": [],
                "citations": [], "due_at": NOW.isoformat(), "created_at": NOW.isoformat()})
            if state != "open":
                self.host.queue.settle_item(f"it{n}", state, reason, at)
        for n in range(1, 6):
            self.host.judge(ME, n)
        with self.host.queue.conn:
            item(1, "ev1", "done", "approval_decided", "2026-12-13T19:13:03Z")
            item(2, "ev2", "done", "question_answered", "2026-12-10T09:00:00Z")
            item(3, "ev2", "open")                       # one of its two still open
            item(4, "ev3", "superseded", "rerouted_to_role_pool", "2026-12-11T09:00:00Z")
            item(5, "ev5", "done", "owner_replied", "2026-12-12T09:00:00Z", owner=OTHER)
            item(6, "ev4", "done", "owner_replied", "2026-12-12T09:00:00Z")
        got = self.build()
        self.assertEqual(sorted(i.id for i in got.items), ["event:ev2", "event:ev3", "event:ev5"])
        older = {i.id: i.rank_reasons[0] for i in got.older_items}
        self.assertEqual(older, {"event:ev1": "Its work was closed on 2026-12-13: approval decided.",
                                 "event:ev4": "Its work was closed on 2026-12-12: owner replied."})
        self.assertEqual(got.total + len(got.older_items), 5)

        def approval(eid, status, seen, oid="m1"):
            with self.host.queue.conn:
                self.host.queue.add_event({"event_id": eid, "event_type": "approval.requested",
                                           "object_id": oid, "object_type": "MCApproval",
                                           "status": status}, seen)
        # a later "pending" event on the object of a need the owner's reply closed: no reopen
        approval("ev4-pending", "pending", "2026-12-14T07:00:00+00:00", oid="m4")
        # decided again later at the source: still closed
        approval("ev1-approved", "approved", "2026-12-14T08:00:00+00:00")
        self.assertIn("event:ev1", [i.id for i in self.build().older_items])
        # reopened in Mission Control after the close: back in the list, nothing else moves
        approval("ev1-reopened", "pending", "2026-12-14T09:00:00+00:00")
        got = self.build()
        self.assertIn("event:ev1", [i.id for i in got.items])
        self.assertEqual([i.id for i in got.older_items], ["event:ev4"])

    def test_every_need_once_at_1_10_60(self):
        for size in (1, 10, 60):
            with self.subTest(size=size):
                with self.host.queue.conn:
                    self.host.queue.conn.execute("DELETE FROM needs")
                for n in range(size):
                    self.host.judge(ME, n, when=nj.WHEN_WORDS[n % 4], minutes=n)
                got = self.build()
                ids = [i.id for i in got.items]
                self.assertEqual(sorted(ids), sorted(f"event:ev{n}" for n in range(size)))
                self.assertEqual(len(ids), len(set(ids)))
                self.assertEqual([i.rank for i in got.items], list(range(1, size + 1)))

    def test_a_failed_or_missing_source_is_said_and_the_rest_stand(self):
        self.host.judge(ME, 1)
        with patch.object(needs_you, "_records", side_effect=RuntimeError("pg down")):
            got = hn.build(self.host, me(), None)
        self.assertEqual([i.id for i in got.items], ["event:ev1"])
        self.assertEqual(got.status, "partial")
        self.assertIn("alerts", {p.source for p in got.parts if p.status == "failed"})
        self.host.queue.close()
        os.remove(self.host.queue_path)
        with patch.object(needs_you, "_records", return_value=([], needs_you._part(
                "alerts", "ok", total=0))):
            got = hn.build(SimpleNamespace(state_dir=self.tmp.name, _apa_me=lambda r: {ME},
                                           _ap_queue_path=lambda: self.host.queue_path),
                           me(), None)
        self.assertEqual(got.items, [])
        self.assertEqual({p.source: p.status for p in got.parts}["work"], "not_run")
        self.assertEqual(got.status, "partial")
        self.host.queue = autopilot_queue.Queue(self.host.queue_path)

    def test_an_unreadable_kept_row_is_counted_and_said(self):
        self.host.judge(ME, 1)
        with self.host.queue.conn:
            self.host.queue.conn.execute("INSERT INTO needs VALUES (?, 'bad', ?, ?, '{')",
                                         (ME, NOW.isoformat(), NOW.isoformat()))
        got = self.build()
        self.assertEqual([i.id for i in got.items], ["event:ev1"])
        work = next(p for p in got.parts if p.source == "work")
        self.assertEqual((work.status, work.note), ("partial", "1 kept item(s) could not be read"))


class Notices(unittest.TestCase):
    def test_gap_alerts_reach_owners_needs_you_list_and_never_other_readers(self):
        from operating import gap_list
        with tempfile.TemporaryDirectory() as tmp:
            p = os.path.join(tmp, "gaps.jsonl")
            with patch.dict(os.environ, {gap_list.ENV: p}):
                gap_list.record("measure", "fill_rate", now=NOW - timedelta(hours=2))
                gap_list.record("measure", "fill_rate", now=NOW - timedelta(hours=1))
                gap_list.record("measure", "fill_rate", now=NOW)
                gap_list.record("measure", "revenue", now=NOW)   # defined measure: never alerted
                gap_list.record("view", "receipts_missing", now=NOW - timedelta(hours=3))
                with patch("operator_api.feedback.owner_open", return_value=True):
                    got = hn.build(MockBackend(), owner_reader(), None)
                # app notices are the app's "Recurring and notices" fold (listed there, each
                # opens), never the main list whose catch-all section the app labels "Late
                # orders and other alerts" (12-09 owner walk: feedback listed as alerts)
                self.assertFalse([i for i in got.items if i.kind in ("gap", "feedback")])
                gap_items = [i for i in got.recurring_items if i.kind == "gap"]
                self.assertEqual(got.recurring_total, len(got.recurring_items))
                self.assertEqual([i.rank for i in got.recurring_items],
                                 list(range(1, len(got.recurring_items) + 1)))
                self.assertEqual(
                    [i.id for i in gap_items],
                    ["gap:measure:fill_rate", "gap:view:receipts_missing"],
                )
                self.assertEqual(gap_items[0].title, "fill_rate (measure)")
                self.assertEqual(gap_items[0].line, "Asked 3 times, no definition.")
                self.assertEqual(gap_items[0].href, "/data-health#answers-gaps")
                self.assertEqual(gap_items[1].line, "Asked once, no definition.")

                # view-as owner sees no gap alerts
                with patch("operator_api.feedback.owner_open", return_value=True):
                    self.assertEqual(hn._gaps(owner_reader(view_as=True))[0], [])

                # non-owner sees no gap alerts
                with patch("operator_api.feedback.owner_open", return_value=False):
                    rows, part = hn._gaps(reader())
                self.assertEqual((rows, part.status), ([], "off"))

            # unset PLX_GAP_LIST reports status=off cleanly without failing Home
            with patch.dict(os.environ, {}, clear=False):
                os.environ.pop(gap_list.ENV, None)
                with patch("operator_api.feedback.owner_open", return_value=True):
                    rows, part = hn._gaps(owner_reader())
                self.assertEqual((rows, part.status), ([], "off"))



    def test_universal_home_item_state_close_snooze_and_restore_route(self):
        client = signed_in()
        closed = client.post("/api/home/item-state", json={"item_id": "event:ev1",
                                                           "state": "closed"})
        self.assertEqual(closed.status_code, 200, closed.text)
        self.assertEqual(closed.json()["state"], "closed")
        snoozed = client.post("/api/home/item-state", json={"item_id": "event:ev1",
                                                            "state": "snoozed"})
        self.assertEqual(snoozed.status_code, 200, snoozed.text)
        self.assertIsNotNone(snoozed.json()["until"])
        restored = client.post("/api/home/item-state", json={"item_id": "event:ev1",
                                                             "state": "open"})
        self.assertEqual(restored.status_code, 200, restored.text)

    def test_home_needs_is_the_home_screen_read_ahead_and_its_kept_check_prewarmed(self):
        self.assertIn("home_needs", SCREENS_AHEAD)
        self.assertIn(("home_needs",), PREWARM_SCREENS)



class Route(unittest.TestCase):
    def test_route_serves_one_whole_payload(self):
        got = signed_in().get("/api/home/needs")
        self.assertEqual(got.status_code, 200, got.text)
        body = got.json()
        self.assertEqual(body["total"], len(body["items"]))
        self.assertEqual(body["older_after_days"], hn.STALE_ALERT_DAYS)
        self.assertIn(body["status"], ("ok", "partial", "stale"))
        self.assertEqual(sum(f["count"] for f in body["sources"]), body["total"])
        self.assertEqual(sum(f["count"] for f in body["kinds"]), body["total"])
        self.assertTrue(
            any(p["source"] == "work" and p["status"] != "ok" for p in body["parts"]),
            "the demo has no Autopilot queue; that is said, not an empty list",
        )

    def test_signed_out_gets_nothing(self):
        self.assertEqual(mock_client().get("/api/home/needs").status_code, 401)






class UncheckedActivity(unittest.TestCase):
    """12-16 (Home live): Needs you showed "Records: the last judging run says deferred", the
    alert job's own status. A person sees a line only when their list may be missing items, in
    plain words with how far back; a complete check shows nothing."""

    def test_the_line_says_what_may_be_missing_and_since_when(self):
        now = datetime(2026, 12, 16, 1, 10, tzinfo=timezone.utc)
        for ago, span in ((timedelta(minutes=29), "29 minutes"), (timedelta(minutes=1), "1 minute"),
                          (timedelta(hours=5), "5 hours"), (timedelta(days=3), "3 days")):
            said = needs_you.unchecked_words(now - ago, now)
            self.assertEqual(said, "some new activity isn't checked yet, so this list may be "
                                   f"missing items from the last {span}")
            for jargon in ("judg", "deferred", "run", "ceiling"):
                self.assertNotIn(jargon, said)
        # never checked completely: no time made up
        self.assertEqual(needs_you.unchecked_words(None, now),
                         "some new activity isn't checked yet, so this list may be missing items")


if __name__ == "__main__":
    unittest.main()
