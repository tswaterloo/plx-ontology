"""Wave 15B regression tests: live UI 503/404 fixes and reply-draft thread deduplication.

Covers:
1. ``/api/files?carrying=`` (``file_finder._record_number``): reads ``biz_page.*`` through
   ``scoped_read(..., as_role=True)`` with a fresh ``Door(door.grant)``, routes via lag-guarded
   standby with primary fallback, retries transient ``Busy``, and ``CARRYING_SQL`` avoids
   combining ``chunks_kind`` with ``chunks_tsv_gin`` via a materialized ``tsv`` CTE.
2. ``/api/source?handle=`` (``ScreensMixin._pg_record_source``): reads ``biz_page.records``
   through ``scoped_read(..., as_role=True)`` with a fresh ``Door(door.grant)`` for versioned
   ``api://`` and ``bc://`` purchase-order handles, falls back from standby to primary, and
   retries transient ``Busy``.
3. View/door refresh 503 resilience: ``PageReads.call`` and ``served.read`` retry transient
   ``Busy`` (and abort immediately when cancelled); ``served.biz_page`` falls through from
   ``order_from_record`` to views on ``not_ready``/``busy``; client-cancelled requests log/return
   499 rather than fake 503s while genuine server 503s remain 503.
4. Reply-draft deduplication (``assist_routes._dedupe_prepared_items``): collapses multiple
   ``reply`` variants on the same email/chat thread (by thread key or normalized subject +
   overlapping participants) to the newest active draft while preserving distinct threads and
   non-reply job cards.

SYNTHETIC handles, rows, and readers. Evidence label: ``isolated-fixture``.
"""
from __future__ import annotations

import asyncio
from contextlib import nullcontext
from types import SimpleNamespace
import unittest
from unittest import mock

from operating import call_limits
from operating.ontology_tools_sql import Busy, Door, ToolError
from operating.page_reads import PageReads
from operator_api import assist_routes, file_finder, models as m, page_sql, served
from operator_api.backend_screens import ScreensMixin


class _FakePool:
    def __init__(self, conn: object) -> None:
        self._conn = conn

    def connection(self):
        return nullcontext(self._conn)


class _DummyDoors:
    def __init__(self, door: Door, dsn: str = "postgresql:///primary") -> None:
        self._door = door
        self._dsn = dsn

    def get(self, _reader: object):
        return (self._door, self._dsn, None)


class CarryingFilesFixTests(unittest.TestCase):
    def test_carrying_sql_materializes_tsv_before_kind_filter(self) -> None:
        sql = file_finder.CARRYING_SQL
        self.assertIn("WITH raw AS MATERIALIZED", sql)
        self.assertIn("WHERE c.tsv @@ phraseto_tsquery('simple', %(number)s)", sql)
        self.assertIn("FROM raw r WHERE r.kind = 'attachment'", sql)

    def test_record_number_uses_as_role_true_fresh_door_and_standby_fallback(self) -> None:
        shared_door = Door(grant={"actor": "staff-1"})
        shared_door.decided = {"stamp": 42}
        backend = SimpleNamespace(doors=_DummyDoors(shared_door, "postgresql:///primary"))
        reader = SimpleNamespace(key="staff-1")
        seen_calls: list[dict] = []

        def fake_scoped(pg, door, work, seconds, **kwargs):
            seen_calls.append({"pg": pg, "door": door, "kwargs": kwargs})
            if pg == "standby-conn":
                raise Busy("standby replaying primary")
            if len(seen_calls) == 2:
                raise Busy("primary swapping views")
            return {"view": "purchase_orders", "number": "PO900001", "also": ["PO9001"], "as_of": "2026-12-03"}

        def fake_pool_for(dsn: str):
            return _FakePool("standby-conn" if "standby" in dsn else "primary-conn")

        marked: list[str] = []
        with (
            mock.patch("operating.ontology_tools_sql.scoped_read", side_effect=fake_scoped),
            mock.patch("operating.page_reads.pool_for", side_effect=fake_pool_for),
            mock.patch("operator_api.standby_reads.read_dsn", return_value="postgresql:///standby"),
            mock.patch("operator_api.standby_reads.mark_failed", side_effect=marked.append),
            mock.patch("operator_api.original_documents.document_views", return_value={"purchase_orders": {"number": "po_number", "also": []}}),
            mock.patch("operator_api.file_finder.time.sleep"),
        ):
            got = file_finder._record_number(
                backend, reader, "api://public.app_purchase_order/%7B%22id%22%3A%22po-1%22%7D@snap-1"
            )

        self.assertIsNotNone(got)
        self.assertEqual(got["number"], "PO900001")
        self.assertEqual(marked, ["postgresql:///standby"])
        self.assertEqual(len(seen_calls), 3)
        for call in seen_calls:
            self.assertTrue(call["kwargs"].get("as_role"))
            self.assertTrue(call["kwargs"].get("person"))
            self.assertIsInstance(call["door"], Door)
            self.assertIsNot(call["door"], shared_door)
            self.assertEqual(call["door"].grant, shared_door.grant)


class SourceRecordFastPathTests(unittest.TestCase):
    def _make_screens(self, door: Door) -> ScreensMixin:
        obj = ScreensMixin()
        obj.doors = _DummyDoors(door, "postgresql:///primary")
        return obj

    def test_pg_record_source_reads_api_and_bc_handles_with_as_role_true_and_fresh_door(self) -> None:
        shared_door = Door(grant={"actor": "staff-2"})
        shared_door.decided = {"stamp": 99}
        screens = self._make_screens(shared_door)
        reader = SimpleNamespace(key="staff-2")

        for handle, label, fields in (
            (
                "api://public.app_purchase_order/%7B%22id%22%3A%22ord-1%22%7D@snap-11",
                "PO900001",
                {"po_number": "PO900001", "status": "Open"},
            ),
            (
                "bc://production/co-1/purchaseOrders/uuid-2@snap-22",
                "PO900002",
                {"po_number": "PO900002", "vendor_name": "Example Vendor"},
            ),
        ):
            with self.subTest(handle=handle):
                seen_calls: list[dict] = []

                class _Conn:
                    def execute(self, _sql, _params=None):
                        return SimpleNamespace(
                            fetchone=lambda: ("PurchaseOrder", label, fields, "2026-12-03T10:00:00+00:00", handle)
                        )

                def fake_scoped(pg, door, work, seconds, **kwargs):
                    seen_calls.append({"pg": pg, "door": door, "kwargs": kwargs})
                    if len(seen_calls) == 1:
                        raise Busy("view swap in progress")
                    return work(_Conn())

                with (
                    mock.patch("operating.ontology_tools_sql.scoped_read", side_effect=fake_scoped),
                    mock.patch("operating.page_reads.pool_for", return_value=_FakePool("primary-conn")),
                    mock.patch("operator_api.standby_reads.read_dsn", return_value="postgresql:///primary"),
                    mock.patch("operator_api.backend_screens.time.sleep"),
                ):
                    sv = screens._pg_record_source(reader, handle, 0)

                self.assertIsNotNone(sv)
                self.assertEqual(sv.title, label)
                self.assertEqual(sv.fields.get("po_number"), label)
                self.assertEqual(len(seen_calls), 2)
                for call in seen_calls:
                    self.assertTrue(call["kwargs"].get("as_role"))
                    self.assertTrue(call["kwargs"].get("person"))
                    self.assertIsInstance(call["door"], Door)
                    self.assertIsNot(call["door"], shared_door)


class ViewSwap503ResilienceTests(unittest.TestCase):
    def test_page_reads_retries_transient_busy_and_succeeds(self) -> None:
        reads = PageReads(None)
        door = Door(grant={"actor": "staff-3"})
        attempts = 0

        def fake_scoped(pg, d, work, seconds, **kwargs):
            nonlocal attempts
            attempts += 1
            if attempts == 1:
                raise Busy("the business tables were being swapped")
            return {"views_as_of": {"columns": ["view", "built_at"], "rows": [["purchase_orders", "2026-12-03"]]}}

        with (
            mock.patch("operating.ontology_tools_sql.scoped_read", side_effect=fake_scoped),
            mock.patch("operating.page_reads.pool_for", return_value=_FakePool("primary-conn")),
            mock.patch("operating.page_reads._standby_target", return_value="postgresql:///primary"),
            mock.patch("operating.page_reads.time.sleep") as sleep_mock,
        ):
            out = reads.call({"reads": [{"name": "views_as_of"}]}, None, door=door, dsn="postgresql:///primary")

        self.assertNotIn("error", out)
        self.assertEqual(attempts, 2)
        sleep_mock.assert_called_once_with(0.15)

    def test_page_reads_does_not_sleep_when_cancelled(self) -> None:
        reads = PageReads(None)
        door = Door(grant={"actor": "staff-3"})
        cancel = call_limits.Cancel()
        cancel.set()

        with (
            call_limits.cancel_scope(cancel),
            mock.patch("operating.ontology_tools_sql.scoped_read", side_effect=Busy("swapped")),
            mock.patch("operating.page_reads.pool_for", return_value=_FakePool("primary-conn")),
            mock.patch("operating.page_reads._standby_target", return_value="postgresql:///primary"),
            mock.patch("operating.page_reads.time.sleep") as sleep_mock,
        ):
            out = reads.call({"reads": [{"name": "views_as_of"}]}, None, door=door, dsn="postgresql:///primary")

        self.assertIn("error", out)
        sleep_mock.assert_not_called()

    def test_served_biz_page_falls_through_to_views_when_order_from_record_is_not_ready(self) -> None:
        expected = m.BizPage(
            kind="purchase_order",
            title="PO900003",
            subtitle="Purchase order",
            facts=[],
            sections=[],
            sources="Read from your records.",
            took_ms=1,
        )
        with (
            mock.patch.object(page_sql, "on", return_value=True),
            mock.patch.object(page_sql, "record_door_on", return_value=True),
            mock.patch.object(page_sql, "order_from_record", side_effect=page_sql.PageDoorUnavailable("not_ready")),
            mock.patch.object(page_sql, "count_door"),
            mock.patch.object(page_sql, "resolve", return_value="api://public.app_purchase_order/x@v1"),
            mock.patch.object(page_sql, "order", return_value=expected),
        ):
            got = served.biz_page(SimpleNamespace(), SimpleNamespace(), "purchase_order", record="PurchaseOrder:p:1")

        self.assertEqual(got.title, "PO900003")
        self.assertEqual(served.SRC.get(), "views")

    def test_served_read_retries_transient_busy(self) -> None:
        shared_door = Door(grant={"actor": "staff-4"})
        backend = SimpleNamespace(doors=_DummyDoors(shared_door, "postgresql:///primary"))
        reader = SimpleNamespace(key="staff-4")
        calls = 0

        class _FakeAsOf:
            def isoformat(self) -> str:
                return "2026-12-03T15:00:00+00:00"

        def fake_scoped(pg, d, work, seconds, **kwargs):
            nonlocal calls
            calls += 1
            if calls == 1:
                raise Busy("tables swapping")
            return (('{"head": []}', _FakeAsOf(), None, 1), (False, False), ({"built": False}, []))

        with (
            mock.patch("operating.ontology_tools_sql.scoped_read", side_effect=fake_scoped),
            mock.patch("operating.page_reads.pool_for", return_value=_FakePool("primary-conn")),
            mock.patch("operator_api.standby_reads.read_dsn", return_value="postgresql:///primary"),
            mock.patch("operator_api.served.time.sleep") as sleep_mock,
        ):
            body, headers = served.read(backend, reader, "record", "PurchaseOrder:p:1")

        self.assertIn(b'"status": "ok"', body)
        self.assertEqual(headers["X-PLX-Src"], "items")
        self.assertEqual(calls, 2)
        sleep_mock.assert_called_once_with(0.15)

    def test_cancelled_503_becomes_499_while_live_503_stays_503(self) -> None:
        from operator_api import app as app_module, errors
        from operator_api.auth import DevAuth
        from operator_api.mock import MockBackend
        from operating.session_identity import CHANNEL_CONSOLE, fixture_session
        from fastapi.testclient import TestClient

        backend = MockBackend()
        session = fixture_session("plx", ["staff:demo"], channel=CHANNEL_CONSOLE,
                                  subject_email="owner@example.com",
                                  subject_oid="00000000-0000-4000-8000-000000000001")
        api = app_module.create_app(backend, DevAuth(lambda: session, mode="mock"), secure_cookie=False)
        client = TestClient(api, base_url="http://testserver")
        me = client.post("/api/auth/dev-login", json={})
        self.assertEqual(me.status_code, 200)

        with mock.patch.object(backend, "biz_page", side_effect=errors.UserFacing("page_unavailable", "busy", 503)):
            live_resp = client.get("/api/biz/page", params={"kind": "purchase_order", "h": "api://x@1"})
            self.assertEqual(live_resp.status_code, 503)

            with mock.patch("operating.call_limits.cancelled", return_value=True):
                cancelled_resp = client.get("/api/biz/page", params={"kind": "purchase_order", "h": "api://x@1"})
            self.assertEqual(cancelled_resp.status_code, 499)


class ReplyThreadDedupTests(unittest.TestCase):
    def test_collapses_duplicate_reply_variants_across_participants_to_newest(self) -> None:
        items = [
            m.AutopilotPrepared(
                item_id="ap_old_1",
                kind="reply",
                channel="mail",
                subject="Re: Urgent freight release hold on shipment S-901",
                sender="ops-desk@vendor.example",
                to=["ops-desk@vendor.example"],
                cc=[],
                body="Older reply variant 1",
                created_at="2026-12-01T14:13:04Z",
            ),
            m.AutopilotPrepared(
                item_id="ap_newest",
                kind="reply",
                channel="mail",
                subject="RE: Urgent freight release hold on shipment S-901",
                sender="alex@vendor.example",
                to=["alex@vendor.example"],
                cc=["ops-desk@vendor.example"],
                body="Newest reply variant",
                created_at="2026-12-02T05:45:52Z",
            ),
            m.AutopilotPrepared(
                item_id="ap_old_2",
                kind="reply",
                channel="mail",
                subject="Re: Re: Urgent freight release hold on shipment S-901",
                sender="ops-desk@vendor.example",
                to=["ops-desk@vendor.example"],
                cc=[],
                body="Older reply variant 2",
                created_at="2026-12-02T05:03:42Z",
            ),
        ]
        # keys only (audit 12-08 F5): one thread's reply drafts collapse to the newest; a
        # similar subject alone is no thread
        same = {i: {"thread:s901"} for i in ("ap_old_1", "ap_newest", "ap_old_2")}
        kept = assist_routes._dedupe_prepared_items(items, item_thread_keys=same)
        self.assertEqual([i.item_id for i in kept], ["ap_newest"])
        kept = assist_routes._dedupe_prepared_items(items)
        self.assertEqual([i.item_id for i in kept], ["ap_old_1", "ap_newest", "ap_old_2"])

    def test_preserves_distinct_threads_and_unrelated_senders_with_same_subject(self) -> None:
        items = [
            m.AutopilotPrepared(
                item_id="ap_vendor_a",
                kind="reply",
                channel="mail",
                subject="Purchase Order Update",
                sender="alice@alpha.example",
                to=["alice@alpha.example"],
                created_at="2026-12-02T05:00:00Z",
            ),
            m.AutopilotPrepared(
                item_id="ap_vendor_b",
                kind="reply",
                channel="mail",
                subject="Purchase Order Update",
                sender="bob@beta.example",
                to=["bob@beta.example"],
                created_at="2026-12-02T04:00:00Z",
            ),
            m.AutopilotPrepared(
                item_id="ap_other_subject",
                kind="reply",
                channel="mail",
                subject="Container ETA",
                sender="alice@alpha.example",
                to=["alice@alpha.example"],
                created_at="2026-12-02T03:00:00Z",
            ),
        ]
        kept = assist_routes._dedupe_prepared_items(items)
        self.assertEqual([i.item_id for i in kept], ["ap_vendor_a", "ap_vendor_b", "ap_other_subject"])

    def test_collapses_replies_sharing_thread_key_even_without_subject(self) -> None:
        items = [
            m.AutopilotPrepared(
                item_id="ap_teams_new",
                kind="reply",
                channel="teams",
                subject="",
                sender="Jordan",
                created_at="2026-12-02T10:00:00Z",
            ),
            m.AutopilotPrepared(
                item_id="ap_teams_old",
                kind="reply",
                channel="teams",
                subject="",
                sender="Jordan",
                created_at="2026-12-02T09:00:00Z",
            ),
        ]
        keys = {
            "ap_teams_new": {"thread:19:chat-abc"},
            "ap_teams_old": {"thread:19:chat-abc"},
        }
        kept = assist_routes._dedupe_prepared_items(items, item_thread_keys=keys)
        self.assertEqual([i.item_id for i in kept], ["ap_teams_new"])


if __name__ == "__main__":
    unittest.main()
