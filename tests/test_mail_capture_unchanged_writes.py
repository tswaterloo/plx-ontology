"""A capture cycle over unchanged mail must not rewrite stored message rows (measured
2026-12-07: ``observe`` re-wrote every listed message each cycle, 1-3 GB/min of WAL)."""
import json
import tempfile
import unittest
from datetime import datetime, timedelta, timezone

from integrations.capture_mail import MailCaptureStore, mailbox_seen_to


class _Clock:
    def __init__(self):
        self.t = datetime(2026, 12, 7, 12, 0, tzinfo=timezone.utc)

    def __call__(self):
        self.t += timedelta(minutes=1)
        return self.t


class UnchangedMailWritesNothingBig(unittest.TestCase):
    def test_second_cycle_rewrites_no_message_row(self):
        with tempfile.TemporaryDirectory() as tmp:
            clock = _Clock()
            store = MailCaptureStore(tmp, clock=clock)
            big = json.dumps({"from": "a@example.com", "received_at": "2026-12-01T00:00:00Z",
                              "pad": "x" * 300_000})
            with store.db:
                store.db.execute("INSERT INTO mailboxes VALUES ('MB', 'a@example.com', '[]', "
                                 "'[]', '{}', 'x', 'x')")
                for i in range(10):
                    store.db.execute(
                        "INSERT INTO messages (l1_handle, mailbox_id, message_id, change_key, "
                        "folder_id, record, digest, body_status, recorded_at, last_seen_at) "
                        "VALUES (?, 'MB', ?, 'CK', 'F1', ?, 'd', 'none', 'x', '2026-12-01T00:00:00Z')",
                        (f"h{i}", f"M{i}", big))
            statements = []
            store.db.set_trace_callback(statements.append)
            for _cycle in range(2):
                for i in range(10):
                    self.assertEqual(store.observe(f"h{i}", "F1"), "seen")
            store.db.set_trace_callback(None)
            updates = [s for s in statements if s.lstrip().upper().startswith("UPDATE MESSAGES")]
            self.assertEqual(updates, [], "an unchanged message row was rewritten")
            # the sighting is still recorded (reconcile_round relies on it)
            self.assertEqual(store.db.execute("SELECT count(*) FROM message_seen").fetchone()[0], 10)
            # and a moved folder still updates the row
            self.assertEqual(store.observe("h0", "F2"), "seen")
            self.assertEqual(store.db.execute(
                "SELECT folder_id FROM messages WHERE l1_handle='h0'").fetchone()[0], "F2")

    def test_reconcile_counts_a_recent_sighting(self):
        with tempfile.TemporaryDirectory() as tmp:
            clock = _Clock()
            store = MailCaptureStore(tmp, clock=clock)
            with store.db:
                store.db.execute("INSERT INTO mailboxes VALUES ('MB', 'a@example.com', '[]', "
                                 "'[]', '{}', 'x', 'x')")
                for i in range(2):
                    store.db.execute(
                        "INSERT INTO messages (l1_handle, mailbox_id, message_id, change_key, "
                        "folder_id, record, digest, body_status, recorded_at, last_seen_at) "
                        "VALUES (?, 'MB', ?, 'CK', 'F1', ?, 'd', 'none', 'x', '2026-12-01T00:00:00Z')",
                        (f"h{i}", f"M{i}", json.dumps({"received_at": "2026-12-02T00:00:00Z"})))
            started = store.now()
            store.observe("h0", "F1")   # listed by the round; h1 was not
            self.assertEqual(store.reconcile_round("MB", "F1", started, "2026-12-01T00:00:00Z"), 1)
            cur = store.db.execute("SELECT message_id FROM messages WHERE superseded_at IS NULL")
            self.assertEqual([r[0] for r in cur], ["M0"])

    def test_listed_again_with_no_new_mail_advances_seen_to(self):
        with tempfile.TemporaryDirectory() as tmp:
            store = MailCaptureStore(tmp, clock=_Clock())
            with store.db:
                store.db.execute("INSERT INTO mailboxes VALUES ('MB', 'a@example.com', '[]', "
                                 "'[]', '{}', 'x', 'x')")
                store.db.execute(
                    "INSERT INTO messages (l1_handle, mailbox_id, message_id, change_key, "
                    "folder_id, record, digest, body_status, recorded_at, last_seen_at) "
                    "VALUES ('h', 'MB', 'M', 'CK', 'F1', '{}', 'd', 'none', 'x', "
                    "'2026-12-01T00:00:00Z')")
            self.assertEqual(mailbox_seen_to(store.db, ["MB"]), "2026-12-01T00:00:00Z")
            self.assertIsNone(mailbox_seen_to(store.db, ["other"]))
            store.observe("h", "F1")   # listed again, nothing new
            later = mailbox_seen_to(store.db, ["MB"])
            self.assertGreater(later, "2026-12-07")
            self.assertEqual(later, store.db.execute("SELECT seen_at FROM message_seen").fetchone()[0])


if __name__ == "__main__":
    unittest.main()
