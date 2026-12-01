"""Tests for the fast 2-Spark step migration runner, side-by-side read fixes, and
full-unfold collapse guard."""

from __future__ import annotations

import json
import os
from pathlib import Path
import sqlite3
import tempfile
import threading
import unittest

from ontology import step_migrate as sm
from operating import step_spark_runner as runner


class SideBySideLinkReadsTests(unittest.TestCase):
    """Verify the 6 fallback SQL patterns resolve cleanly without losing undeclared-read
    soundness."""

    def test_known_non_step_link_type_and_json_each_resolve_cleanly(self):
        schema_types = {"PurchaseOrder.ordered_from", "PurchaseOrder.same_record_as",
                        "Email.mentions_purchase_order"}
        type_steps = {"Email.mentions_purchase_order": {"mentions", "unique_mentions"}}
        # Non-step FK link type -> set() (not None/undetermined)
        self.assertEqual(
            sm.link_reads("SELECT to_object FROM links WHERE link_type = 'PurchaseOrder.ordered_from'",
                          type_steps, sm.STEPS, known_types=schema_types),
            set(),
        )
        # json_each array naming known non-step types -> set()
        self.assertEqual(
            sm.link_reads(
                "SELECT * FROM links l WHERE l.link_type IN "
                "(SELECT value FROM json_each('[\"PurchaseOrder.same_record_as\"]'))",
                type_steps, sm.STEPS, known_types=schema_types,
            ),
            set(),
        )
        # json_each array naming a step-written type -> catches that step
        self.assertEqual(
            sm.link_reads(
                "SELECT * FROM links l WHERE l.link_type IN "
                "(SELECT value FROM json_each('[\"Email.mentions_purchase_order\"]'))",
                type_steps, sm.STEPS, known_types=schema_types,
            ),
            {"mentions", "unique_mentions"},
        )
        # tier = 'verified' -> never step-written
        self.assertEqual(
            sm.link_reads(
                "SELECT to_object FROM link_rows WHERE from_object = 'X:1' AND tier = 'verified'",
                type_steps, sm.STEPS, known_types=schema_types,
            ),
            set(),
        )
        # tier = 'contradicted' -> reviews only
        self.assertEqual(
            sm.link_reads(
                "SELECT to_object, link_type FROM link_rows WHERE from_object = 'MCTask:1' "
                "AND tier = 'contradicted'",
                type_steps, sm.STEPS, known_types=schema_types,
            ),
            {"reviews"},
        )
        # Genuinely undetermined query stays None (fail closed when wave_before is non-empty)
        self.assertIsNone(
            sm.link_reads("SELECT * FROM link_rows WHERE from_object = 'Email:1'",
                          type_steps, sm.STEPS, known_types=schema_types)
        )
        self.assertEqual(
            sm.undeclared_reads("sender_parties",
                                ["SELECT * FROM link_rows WHERE from_object = 'Email:1'"],
                                type_steps, sm.STEPS, known_types=schema_types,
                                wave_before={"key_joins"}),
            {"undetermined"},
        )
        # First step in wave (wave_before empty) sees exact committed serial store
        self.assertEqual(
            sm.undeclared_reads("sender_parties",
                                ["SELECT * FROM link_rows WHERE from_object = 'Email:1'"],
                                type_steps, sm.STEPS, known_types=schema_types,
                                wave_before=set()),
            set(),
        )


class FullUnfoldCollapseTests(unittest.TestCase):
    """A migration replacing all 3 mention_collapse prefixes with from=None produces a
    100% uncollapsed store; partial or incomplete migrations still fail closed."""

    def test_replaces_all_folded_mapping_and_owned(self):
        full_run = {"mentions": None, "unique_mentions": None, "task_ids": None,
                    "sender_parties": None}
        self.assertTrue(sm.replaces_all_folded(full_run))
        self.assertEqual(sm.collapse_refusals(full_run, True), [])

        # Partial from_types on mentions must still fail closed!
        partial_run = {**full_run, "mentions": ["Email"]}
        self.assertFalse(sm.replaces_all_folded(partial_run))
        self.assertIn("collapsed_store:sender_parties",
                      sm.collapse_refusals(partial_run, True))

        # Missing task_ids must still fail closed!
        missing_owner = {"mentions": None, "unique_mentions": None, "sender_parties": None}
        self.assertFalse(sm.replaces_all_folded(missing_owner))
        self.assertIn("collapsed_store:sender_parties",
                      sm.collapse_refusals(missing_owner, True))

        # Owned list form
        owned = [
            {"prefix": "mention:", "from": None},
            {"prefix": "crb-mid:", "from": None},
            {"prefix": "crb-mcid:", "from": None},
            {"prefix": "sendparty:", "from": None},
        ]
        self.assertTrue(sm.replaces_all_folded(owned))
        owned_partial = [
            {"prefix": "mention:", "from": ["Email:"]},
            {"prefix": "crb-mid:", "from": None},
            {"prefix": "crb-mcid:", "from": None},
        ]
        self.assertFalse(sm.replaces_all_folded(owned_partial))


class TcpSyncTests(unittest.TestCase):
    def test_send_and_recv_file_verifies_sha256(self):
        with tempfile.TemporaryDirectory() as tmp:
            src = Path(tmp) / "src.bin"
            dst = Path(tmp) / "dst.bin"
            payload = os.urandom(2 * 1024 * 1024 + 137)
            src.write_bytes(payload)

            port_box: dict[str, int] = {}
            err_box: list[BaseException] = []

            def serve() -> None:
                import io
                import contextlib
                buf = io.StringIO()
                try:
                    # Bind ephemeral port via send_file on 127.0.0.1
                    import socket
                    s = socket.socket()
                    s.bind(("127.0.0.1", 0))
                    p = s.getsockname()[1]
                    s.close()
                    port_box["port"] = p
                    from deploy.spark import spark_file_sync
                    with contextlib.redirect_stdout(buf):
                        spark_file_sync.send_file(src, "127.0.0.1", p, timeout=15)
                except BaseException as exc:
                    err_box.append(exc)

            t = threading.Thread(target=serve, daemon=True)
            t.start()
            while "port" not in port_box and not err_box:
                t.join(0.01)
            self.assertEqual(err_box, [])
            from deploy.spark import spark_file_sync
            info = spark_file_sync.recv_file("127.0.0.1", port_box["port"], dst)
            t.join(timeout=15)
            self.assertEqual(err_box, [])
            self.assertEqual(dst.read_bytes(), payload)
            self.assertEqual(info["bytes"], len(payload))


class DigestAndGuardTests(unittest.TestCase):
    def test_steps_digest_unchanged(self):
        # Runner edits must never touch any file in ontology/step_code.json
        step_code = Path(__file__).resolve().parents[2] / "ontology" / "step_code.json"
        listed = json.loads(step_code.read_text()) if step_code.exists() else {}
        self.assertNotIn("operating/step_spark_runner.py", json.dumps(listed))
        self.assertTrue(sm.steps_digest().startswith("steps:"))

    def test_sanity_check_rejects_exclusion_unavailable(self):
        with tempfile.TemporaryDirectory() as tmp:
            layer = Path(tmp) / "bad.sqlite"
            c = sqlite3.connect(layer)
            c.execute("CREATE TABLE link_rows (link_id TEXT)")
            c.execute(f"CREATE TABLE {sm.TABLE} (key TEXT PRIMARY KEY, value TEXT)")
            c.execute(f"INSERT INTO {sm.TABLE} VALUES ('owned', ?)", (json.dumps([]),))
            c.commit()
            c.close()
            bad_report = {"steps": {"with_owners": {"report": {"counts": {
                "exclusion_unavailable": 1}}}}}
            with self.assertRaisesRegex(RuntimeError, "exclusion_unavailable:with_owners"):
                runner.sanity_check_layer(layer, bad_report, "dbname=unused")


if __name__ == "__main__":
    unittest.main()
