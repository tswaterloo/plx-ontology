"""A source's chain of custody (``ask_custody.trail``): only what is on record, never a guess,
and a history that cannot be read is said, not dropped."""
from __future__ import annotations

import unittest

from operator_api import ask_custody


class _Conn:
    def __init__(self, rows):
        self.rows = rows
        self.args = None

    def __enter__(self):
        return self

    def __exit__(self, *a):
        return False

    def execute(self, sql, args):
        self.args = args
        return self

    def fetchall(self):
        return self.rows


class _Backend:
    def __init__(self, rows=None, fail=False):
        self.conn = _Conn(rows or [])
        self.fail = fail

    def pg(self):
        if self.fail:
            raise RuntimeError("down")
        return self

    def connection(self):
        return self.conn


class Custody(unittest.TestCase):

    def test_a_record_says_its_systems_stamps_and_its_copies(self):
        b = _Backend([("2026-09-30T05:00:00Z", 3, "2026-11-11T14:20:00Z")])
        got = ask_custody.trail(b, "api://public.app_purchase_order/1@v", "Portal", {
            "portal_created_at": "2026-09-30T01:06:49.594", "portal_updated_at": "2026-11-11T14:20:44.73"})
        self.assertEqual(got, [
            # a naive Portal time is UTC (as Prisma writes it): 1:06 AM UTC is 29 Sep in Toronto
            "Created in Portal on 29 Sep 2026",
            "Last changed in Portal on 11 Nov 2026",
            "Copied into Workbench on 30 Sep 2026, 1:00 AM ET; changed 2 times since, last on "
            "11 Nov 2026, 9:20 AM ET"])
        self.assertEqual(b.conn.args, ("api://public.app_purchase_order/1@v",))

    def test_nothing_on_record_is_left_out_never_guessed(self):
        got = ask_custody.trail(_Backend([("2026-11-30T18:33:04Z", 1, "2026-11-30T18:33:04Z")]),
                                "api://public.receipt_raw_material/1@v", "Portal",
                                {"qc_status": "Quarantine"})
        self.assertEqual(got, ["Copied into Workbench on 30 Nov 2026, 1:33 PM ET; unchanged since"])
        self.assertEqual(ask_custody.trail(_Backend([]), "bc://x/items/1@v", "BC", {}), [])

    def test_a_mail_says_sent_received_and_captured(self):
        got = ask_custody.trail(_Backend([("2026-12-04T22:20:00Z", 1, "2026-12-04T22:20:00Z")]),
                                "graph-mail://box/m1", "Email", {
            "row.sent_at": "2026-12-04T22:10:26Z", "row.from": "luis@petrasoap.com",
            "row.received_at": "2026-12-04T22:11:26Z", "row.mailbox_upn": "giulia@petrasoap.com"})
        self.assertEqual(got, [
            "Sent 4 Dec 2026, 5:10 PM ET by luis@petrasoap.com",
            "Received 4 Dec 2026, 5:11 PM ET in giulia@petrasoap.com's mailbox",
            "Copied into Workbench on 4 Dec 2026, 5:20 PM ET; unchanged since"])

    def test_a_history_that_cannot_be_read_is_said(self):
        with self.assertLogs("operator_api.ask_custody", "WARNING"):
            got = ask_custody.trail(_Backend(fail=True), "api://x/1", "Portal",
                                    {"portal_created_at": "2026-09-30T01:06:49"})
        self.assertEqual(got, ["Created in Portal on 29 Sep 2026",
                               "Its copy history in Workbench could not be read just now."])


if __name__ == "__main__":
    unittest.main()
