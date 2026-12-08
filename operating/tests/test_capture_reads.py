"""``operating.capture_reads.read``: captured mail and Teams items read whole for the model, each
through the runtime's own gate (``CaseRuntime.mail_capture`` / ``resolve_citation``: their gates
are tested with them), checked at this module's boundary: what a refused item shows (nothing,
the same as an uncaptured one), an attachment the gate refuses, unknown input failing closed, an
unreadable store said, N=1/10/60 handles each read once in order, and no read transaction held
on the store while the gates run. Evidence label: isolated-fixture (a throwaway SQLite file, a
stand-in runtime)."""
from __future__ import annotations

import sqlite3
import tempfile
import unittest
from pathlib import Path

from operating import capture_reads as cr
from operating.case_runtime import CitationUnresolvable


def _store(root: Path, rows: list[tuple[str, str]]) -> Path:
    path = root / "mail-capture" / "capture.db"
    path.parent.mkdir(parents=True)
    db = sqlite3.connect(path)
    db.execute("PRAGMA journal_mode=WAL")
    db.execute("CREATE TABLE attachments (message_handle TEXT NOT NULL, attachment_id TEXT "
               "NOT NULL, l1_handle TEXT UNIQUE, PRIMARY KEY (message_handle, attachment_id))")
    db.executemany("INSERT INTO attachments VALUES (?, ?, ?)",
                   [(m, a.rsplit("=", 1)[-1], a) for m, a in rows])
    db.commit()
    db.close()
    return path


def msg(i: int) -> str:
    return f"graph-mail://mbx/message/m{i}@ck{i}"


def att(i: int, j: int) -> str:
    return f"{msg(i)}#attachment=a{j}"


class Runtime:
    """The runtime's two gated readers as the module calls them: ``allowed`` decides, any
    other handle is refused (``CitationUnresolvable``) or, for ``uncaptured``, not held (None)."""

    def __init__(self, root: Path, allowed: set[str], uncaptured: set[str] = frozenset(),
                 during=None) -> None:
        self.mail_capture_dir = root
        self.allowed, self.uncaptured, self.during = allowed, uncaptured, during
        self.calls: list[str] = []

    def mail_capture(self, handle, actor, *, text=False):
        self.calls.append(handle)
        assert text is True
        if self.during is not None:
            self.during(handle)
        if handle in self.uncaptured:
            return None
        if handle not in self.allowed:
            raise CitationUnresolvable("capture_citation_unresolvable")
        if "#attachment=" in handle:
            return {"citation": handle, "relation": "graph-mail.attachment",
                    "recorded_at": "t", "row": {"content_text": f"text of {handle}"}}
        return {"citation": handle, "relation": "graph-mail.message", "recorded_at": "t",
                "row": {"subject": "s", "body_text": f"body of {handle}"}}

    def resolve_citation(self, handle, actor):
        self.calls.append(handle)
        if handle not in self.allowed:
            raise CitationUnresolvable("capture_citation_unresolvable")
        return {"relation": "teams.message", "recorded_at": "t",
                "row": {"body_text": f"said in {handle}"}}


class CaptureReads(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name)
        self.db = _store(self.root, [(msg(1), att(1, 1)), (msg(1), att(1, 2)),
                                     (msg(2), att(2, 1))])

    def test_a_message_reads_whole_with_the_attachments_the_reader_may_read(self):
        rt = Runtime(self.root, {msg(1), att(1, 1)})
        out = cr.read(rt, "reader", [msg(1)])
        (item,) = out["items"]
        self.assertEqual(item["status"], cr.READ)
        self.assertEqual(item["row"]["body_text"], f"body of {msg(1)}")
        self.assertEqual([a["handle"] for a in item["attachments"]], [att(1, 1)])
        self.assertEqual(item["attachments"][0]["row"]["content_text"], f"text of {att(1, 1)}")
        # the refused attachment: counted, nothing of it shown
        self.assertEqual(item["attachments_withheld"], 1)
        self.assertNotIn(att(1, 2), repr(item["attachments"]))
        # without attachments: none listed, none read
        rt = Runtime(self.root, {msg(1), att(1, 1)})
        (item,) = cr.read(rt, "reader", [msg(1)], attachments=False)["items"]
        self.assertNotIn("attachments", item)
        self.assertEqual(rt.calls, [msg(1)])

    def test_refused_and_uncaptured_read_alike_and_nothing_of_them_is_read(self):
        rt = Runtime(self.root, set(), uncaptured={msg(2)})
        out = cr.read(rt, "staff", [msg(1), msg(2), "teams-chat://c/m1@g-1"])
        self.assertEqual([(i["handle"], i["status"]) for i in out["items"]],
                         [(msg(1), cr.WITHHELD), (msg(2), cr.WITHHELD),
                          ("teams-chat://c/m1@g-1", cr.WITHHELD)])
        for item in out["items"]:
            self.assertEqual(set(item), {"handle", "kind", "status"})
        # a refused message's attachments are never listed or read
        self.assertNotIn(att(1, 1), rt.calls)
        self.assertNotIn(att(2, 1), rt.calls)

    def test_a_teams_message_reads_through_its_own_gate(self):
        h = "teams-channel://t/c/m9@g-1"
        (item,) = cr.read(Runtime(self.root, {h}), "reader", [h])["items"]
        self.assertEqual((item["kind"], item["status"], item["row"]["body_text"]),
                         ("teams", cr.READ, f"said in {h}"))

    def test_unknown_input_fails_closed_typed(self):
        rt = Runtime(self.root, {msg(1)})
        out = cr.read(rt, "reader", ["sharepoint://site/x", "api://rel/1", "", None, 42])
        self.assertEqual([i["status"] for i in out["items"]],
                         [cr.NOT_CAPTURE, cr.NOT_CAPTURE, cr.INVALID, cr.INVALID, cr.INVALID])
        self.assertEqual(rt.calls, [])
        self.assertEqual(out["counts"][cr.NOT_CAPTURE], 2)
        # a lone string is one handle, not its characters
        self.assertEqual(len(cr.read(rt, "reader", msg(1))["items"]), 1)

    def test_an_unreadable_store_is_said_never_an_empty_success(self):
        self.db.unlink()
        rt = Runtime(self.root, {msg(1)})
        with self.assertLogs("operating.capture_reads", "WARNING"):
            (item,) = cr.read(rt, "reader", [msg(1)])["items"]
        self.assertEqual(item["status"], cr.UNREADABLE)
        self.assertIn("could not be read", item["reason"])

    def test_n_1_10_60_handles_each_read_once_in_order(self):
        for n in (1, 10, 60):
            handles = [msg(i) for i in range(100, 100 + n)]
            rt = Runtime(self.root, set(handles[::2]))
            out = cr.read(rt, "reader", handles + handles[:3])   # repeats read once
            self.assertEqual([i["handle"] for i in out["items"]], handles, n)
            self.assertEqual(out["counts"][cr.READ], len(handles[::2]), n)
            self.assertEqual(out["counts"][cr.WITHHELD], n - len(handles[::2]), n)
            self.assertEqual(sum(out["counts"].values()), n)
            self.assertEqual(rt.calls, handles, n)

    def test_no_read_transaction_is_held_while_the_gates_run(self):
        # a writer checkpoints the WAL to empty while each attachment's gate runs (after the
        # listing): it could not if the listing's snapshot were still open (12-06: 42 GB WAL)
        writer = sqlite3.connect(self.db, isolation_level=None)
        self.addCleanup(writer.close)
        busy = []

        def during(handle):
            if "#attachment=" in handle:
                writer.execute("INSERT INTO attachments VALUES ('x', ?, NULL)", (handle,))
                busy.append(writer.execute("PRAGMA wal_checkpoint(TRUNCATE)").fetchone()[0])
        rt = Runtime(self.root, {msg(1), att(1, 1), att(1, 2)}, during=during)
        (item,) = cr.read(rt, "reader", [msg(1)])["items"]
        self.assertEqual(len(item["attachments"]), 2)
        self.assertEqual(busy, [0, 0])


if __name__ == "__main__":
    unittest.main()
