"""Assist's list says which conversation each item belongs to (``thread``), so the app shows
one row per conversation; and a matter's due date and kind reach the app.

Walk 12-02 (view-as Vince): one supplier thread ("URGENT - Please pay OL032 invoices, HGL
holding release") was five rows, because Outlook gave each reply-prefix variant its own
conversation id. Evidence label: isolated-fixture.
"""
from __future__ import annotations

import datetime as dt
import unittest

from operator_api import assist_routes
from operator_api import models as m

TS = "2026-12-01T12:00:00+00:00"


def item(iid: str, subject: str = "", sender: str = "", channel: str = "mail") -> m.AutopilotPrepared:
    return m.AutopilotPrepared(item_id=iid, kind="reply", channel=channel, subject=subject,
                               sender=sender, created_at=TS)


class Conversations(unittest.TestCase):
    def test_reply_prefix_variants_from_one_sender_are_one_conversation(self) -> None:
        hgl = "operation-vip@hgl-china.com"
        items = [
            item("ap_1", "Re: Re: URGENT – Please pay OL032 invoices, HGL holding release", hgl),
            item("ap_2", "Re: RE: URGENT – Please pay OL032 invoices, HGL holding release", hgl),
            item("ap_3", "Re:Re: URGENT – Please pay OL032 invoices, HGL holding release", hgl),
            item("ap_4", "RE: Re:Re: Re: URGENT – Please pay OL032 invoices, HGL holding release", hgl),
            item("ap_5", "URGENT – Please pay OL032 invoices, HGL holding release", hgl),
        ]
        assist_routes._mark_conversations(items, {})
        self.assertEqual({i.thread for i in items}, {"ap_1"})

    def test_same_subject_from_different_senders_or_different_subjects_stay_apart(self) -> None:
        items = [
            item("ap_a", "Purchase Order", "maria@petrasoap.com"),
            item("ap_b", "Purchase Order", "tom@example.com"),
            item("ap_c", "PO10005702 ETA?", "maria@petrasoap.com"),
        ]
        assist_routes._mark_conversations(items, {})
        self.assertEqual([i.thread for i in items], ["ap_a", "ap_b", "ap_c"])

    def test_a_shared_handle_joins_items_transitively_and_the_key_is_the_smallest_id(self) -> None:
        # a matter (its own words, no subject) and two queue cards: one shares the matter's
        # handle, the other shares only that card's sender + subject
        items = [
            item("f" * 24, "", "Gia"),
            item("ap_x", "Re: OL032", "gia@hgl-china.com"),
            item("ap_y", "RE: OL032", "gia@hgl-china.com"),
            item("ap_z", "", "Venessa", channel="teams"),
        ]
        keys = {"f" * 24: {"handle:mail://m1"}, "ap_x": {"handle:mail://m1"}}
        assist_routes._mark_conversations(items, keys)
        self.assertEqual([i.thread for i in items], ["ap_x", "ap_x", "ap_x", "ap_z"])

    def test_every_item_keeps_its_row_and_gets_a_thread_at_any_size(self) -> None:
        for n in (1, 10, 60):
            # n items, three per conversation by subject, none dropped or duplicated
            items = [item(f"ap_{k:03d}", f"Re: topic {k // 3}", "s@x.com") for k in range(n)]
            assist_routes._mark_conversations(items, {})
            self.assertEqual([i.item_id for i in items], [f"ap_{k:03d}" for k in range(n)])
            self.assertTrue(all(i.thread for i in items))
            self.assertEqual(len({i.thread for i in items}), (n + 2) // 3)


class MatterFieldsReachTheApp(unittest.TestCase):
    def test_due_date_and_kind_are_passed_and_absent_ones_stay_none(self) -> None:
        base = {"item_id": "a" * 24, "sender": "Maria Hooper", "channel": "mail",
                "subject": "PO10005702 ETA?", "message": "Can I please get the ETA for this PO?",
                "kind": "todo", "summary": "Maria Hooper asks for the estimated arrival date of PO10005702.",
                "note": "", "body": "", "to": [], "basis_at": dt.datetime(2026, 12, 1, 15, 54, tzinfo=dt.timezone.utc),
                "state": "open", "verified_at": None, "plan_status": "planned", "plan_reason": ""}
        got = assist_routes._prepared({**base, "due_at": dt.datetime(2026, 12, 2, 21, 0, tzinfo=dt.timezone.utc),
                                       "kind_of_matter": "conversation"})
        self.assertEqual(got.due_at, "2026-12-02T21:00:00+00:00")
        self.assertEqual(got.matter_kind, "conversation")
        none = assist_routes._prepared({**base, "due_at": None, "kind_of_matter": ""})
        self.assertIsNone(none.due_at)
        self.assertIsNone(none.matter_kind)


if __name__ == "__main__":
    unittest.main()


class RealDueTest(unittest.TestCase):
    def test_the_upsert_placeholder_is_not_a_due_date(self):
        import datetime as dt
        from operator_api.assist_routes import _real_due
        basis = dt.datetime(2026, 12, 1, 9, 0, tzinfo=dt.timezone.utc)
        self.assertIsNone(_real_due({"basis_at": basis, "due_at": basis + dt.timedelta(days=1)}))
        real = basis + dt.timedelta(days=3)
        self.assertEqual(_real_due({"basis_at": basis, "due_at": real}), real)
        self.assertIsNone(_real_due({"basis_at": basis, "due_at": None}))
