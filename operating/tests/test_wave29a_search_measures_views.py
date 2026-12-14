"""Wave 29A tests:
1. Shared 22s ``_PAGED_DEADLINE`` across ``search_whole.answer()`` / ``gather()`` + cold-helper
   parallel ``docs_leg`` when ``split_sp`` isolates SharePoint.
2. ``senders`` column in ``search_whole.tables()`` subject rollup + multi-mailbox email copy
   deduplication in ``operating/pg/comms_search.py`` AFTER Door/ACL filtering.
3. Disjoint waterfall set-partitioning for ``measures.effective_where(..., only=...)`` and
   specific-before-catchall parameter ordering (``included + sum(excluded) == base_where``).
4. ``created_at`` (timestamptz) exposed on ``biz.sharepoint_list_items``.
5. ``customer_po`` exposed on ``biz.sales_order_lines`` with inherited lineage/markings.
"""
from __future__ import annotations

import datetime as dt
import json
import threading
import time
import unittest
import zlib
from contextlib import nullcontext
from decimal import Decimal
from types import SimpleNamespace
from unittest import mock

from ontology.json_contract import validate
from operating import measures as ms
from operating import ontology_tools_search as ots
from operating import search_whole as sw
from operating.mcp_server_calls import CallsMixin, search_fits
from operating.pg import business_views as bv
from operating.pg import business_views_work as bvw
from operating.pg import comms_search as cs
from operating.pg import scratch_db

scratch_db.use_test_cluster()

CONTRACT = json.loads(
    (sw.Path(ots.__file__).with_name("ontology_tool_contracts.json")).read_text(encoding="utf-8")
)


def _pg_available() -> bool:
    try:
        with scratch_db.admin() as conn:
            conn.execute("SELECT 1")
        return True
    except Exception:  # noqa: BLE001
        return False


def _mail(i: int, *, title: str = "", sender: str = "", date: str = "") -> dict:
    cite = f"graph-mail://m/{i}"
    return {
        "citation": cite,
        "kind": "email",
        "title": {"untrusted_text": title or f"Subject {i}", "origin": {"citation": cite}},
        "sender": {
            "address": {"untrusted_text": sender or f"u{i % 3}@acme.com", "origin": {"citation": cite}},
            "sender_class": "external",
        },
        "snippet": {"untrusted_text": f"body text {i}", "origin": {"citation": cite}},
        "date": date or f"2026-11-{1 + (i % 28):02d}T10:00:00Z",
    }


def _host(legs: dict) -> CallsMixin:
    class Host(CallsMixin):
        def _generic_call(self, name, wanted):
            return legs[name](wanted)

        def _ontology_host(self):
            return SimpleNamespace(request=nullcontext, per_call=nullcontext)

        def _refs(self):
            return SimpleNamespace(search=lambda result: result)

    return Host()


# --------------------------------------------------------------------------- Fix 1

class SharedDeadlineAndColdHelperTests(unittest.TestCase):
    def test_search_whole_binds_shared_paged_deadline_and_restores_contextvar(self) -> None:
        observed_deadlines: list[float | None] = []

        def comms(args):
            observed_deadlines.append(ots._PAGED_DEADLINE.get())
            start = int(args["cursor"].split(":")[1]) if args.get("cursor") else 0
            stop = min(70, start + int(args.get("limit", 20)))
            more = stop < 70
            return {
                "documents": [_mail(i) for i in range(start, stop)],
                "searched": {"sources": ["graph_mail"]},
                "gaps": [],
                "completeness": {
                    "complete": not more,
                    "truncated": more,
                    "returned": stop - start,
                    **({"reason": "page_cap", "next_cursor": f"c1:{stop}"} if more else {}),
                },
            }

        self.assertIsNone(ots._PAGED_DEADLINE.get())
        h = _host({ots.COMMS_SEARCH: comms, ots.DOCUMENTS: lambda w: {"documents": []}})
        got = h._call(ots.TOOL_NAME, {"participant": "@acme.com", "since": "2026-10-01"})
        self.assertNotIn("error", got)
        self.assertEqual(got["rollup"]["matched"], 70)
        # Both pages observed the EXACT SAME non-None shared deadline
        self.assertEqual(len(observed_deadlines), 2)
        self.assertIsNotNone(observed_deadlines[0])
        self.assertEqual(observed_deadlines[0], observed_deadlines[1])
        # ContextVar cleanly reset on exit
        self.assertIsNone(ots._PAGED_DEADLINE.get())

        # Also restored when run raises
        def boom(_args):
            self.assertIsNotNone(ots._PAGED_DEADLINE.get())
            raise RuntimeError("boom")

        h_err = _host({ots.COMMS_SEARCH: boom, ots.DOCUMENTS: lambda w: {"documents": []}})
        with self.assertRaises(RuntimeError):
            h_err._call(ots.TOOL_NAME, {"participant": "@acme.com", "since": "2026-10-01"})
        self.assertIsNone(ots._PAGED_DEADLINE.get())

    def test_gather_breaks_cleanly_under_headroom_preserving_hits_and_next_cursor(self) -> None:
        calls: list[dict] = []

        def fake_run(args):
            calls.append(dict(args))
            if args.get("cursor"):
                self.fail("must not issue continuation page when remaining < 1.5s")
            return {
                "documents": [_mail(i) for i in range(5)],
                "searched": {"sources": ["graph_mail"]},
                "gaps": [],
                "completeness": {
                    "complete": False,
                    "truncated": True,
                    "returned": 5,
                    "reason": "page_cap",
                    "continue": [
                        {"sources": ["graph_mail"], "cursor": "c1:5"},
                        {"sources": ["records"], "cursor": "r1:5"},
                    ],
                    "next_cursor": "c1:5",
                },
            }

        # Bind a shared deadline with only 0.8s remaining (< GATHER_DEADLINE_HEADROOM = 1.5s)
        tok = ots._PAGED_DEADLINE.set(time.monotonic() + 0.8)
        try:
            held = sw.Gathered()
            got = sw.answer(fake_run, {"query": "acme", "since": "2026-10-01"}, held, search_fits)
        finally:
            ots._PAGED_DEADLINE.reset(tok)

        self.assertEqual(len(calls), 1)
        self.assertEqual(got["rollup"]["matched"], 5)
        self.assertEqual(len(got["documents"]), 5)
        self.assertFalse(got["completeness"]["complete"])
        self.assertTrue(got["completeness"]["truncated"])
        self.assertEqual(got["completeness"]["next_cursor"], "c1:5")
        self.assertEqual(
            [c["cursor"] for c in got["completeness"].get("continue") or ()],
            ["c1:5", "r1:5"],
        )
        self.assertTrue(any(g.get("reason") == "timeout" for g in got["gaps"]))
        self.assertEqual(
            validate(got, CONTRACT["tools"][ots.TOOL_NAME]["output"], root=CONTRACT),
            [],
        )

    def test_gather_shared_deadline_bounds_slow_continuation_inside_run(self) -> None:
        release = threading.Event()
        self.addCleanup(release.set)

        def comms(args):
            if args.get("cursor"):
                release.wait(10)
                return {"documents": [], "searched": {"sources": ["graph_mail"]},
                        "completeness": {"complete": True, "truncated": False}}
            time.sleep(0.15)
            return {
                "documents": [_mail(1)],
                "searched": {"sources": ["graph_mail"]},
                "gaps": [],
                "completeness": {
                    "complete": False,
                    "truncated": True,
                    "returned": 1,
                    "reason": "page_cap",
                    "next_cursor": "c1:1",
                },
            }

        with mock.patch.object(ots, "OUTER_TIMEOUT_SECONDS", 0.45), \
                mock.patch.object(ots, "MAIL_SOURCE_TIMEOUT_SECONDS", 5.0), \
                mock.patch.object(ots, "SOURCE_TIMEOUT_SECONDS", 5.0), \
                mock.patch.object(sw, "GATHER_DEADLINE_HEADROOM", 0.05):
            t0 = time.monotonic()
            h = _host({ots.COMMS_SEARCH: comms, ots.DOCUMENTS: lambda w: {"documents": []}})
            got = h._call(ots.TOOL_NAME, {"participant": "@acme.com", "since": "2026-10-01"})
            elapsed = time.monotonic() - t0

        # Single shared 0.45s deadline applies across page 1 + page 2 (never 2x!),
        # and a mid-flight continuation timeout MUST mark failed=cursor (complete=False,
        # next_cursor kept, rollup.read=READ_FAILED), never falsely complete=True!
        self.assertLess(elapsed, 0.9)
        self.assertEqual(got["rollup"]["matched"], 1)
        self.assertFalse(got["completeness"]["complete"])
        self.assertEqual(got["completeness"]["next_cursor"], "c1:1")
        self.assertEqual(got["rollup"]["read"], sw.READ_FAILED)
        self.assertTrue(any(g.get("reason") == "timeout" for g in got["gaps"]))

    def test_gather_tightens_looser_outer_paged_deadline_and_restores_it(self) -> None:
        observed: list[float | None] = []
        far_future = time.monotonic() + 3600.0
        tok = ots._PAGED_DEADLINE.set(far_future)
        try:
            with mock.patch.object(ots, "OUTER_TIMEOUT_SECONDS", 5.0):
                def fake_run(_args):
                    observed.append(ots._PAGED_DEADLINE.get())
                    return {"documents": [_mail(1)], "searched": {"sources": ["graph_mail"]},
                            "gaps": [], "completeness": {"complete": True, "truncated": False}}
                sw.gather(fake_run, {"query": "x", "since": "2026-10-01"})
            # Restored cleanly to caller's previous value
            self.assertEqual(ots._PAGED_DEADLINE.get(), far_future)
        finally:
            ots._PAGED_DEADLINE.reset(tok)
        self.assertEqual(len(observed), 1)
        self.assertIsNotNone(observed[0])
        self.assertLess(observed[0], far_future - 3500.0)

    def test_cold_helper_starts_original_docs_leg_in_parallel_with_split_sp(self) -> None:
        # Barrier of 3 proves comms_leg, comms_sp_leg, AND docs_leg(["original"]) all
        # execute concurrently from t=0 even when comms_files is None (cold helper).
        all_three = threading.Barrier(3, timeout=3.0)
        docs_seen: list[list[str] | None] = []
        told: list[bool] = []

        def comms(args):
            srcs = list(args.get("sources") or ())
            all_three.wait()
            if srcs == ["sharepoint"]:
                return {
                    "documents": [{"citation": "sharepoint://s/f1.pdf", "kind": "sharepoint_file",
                                   "date": "2026-11-28"}],
                    "searched": {"sources": ["sharepoint"]},
                    "completeness": {"complete": True, "truncated": False},
                }
            return {
                "documents": [{"citation": "graph-mail://m/1", "kind": "email",
                               "date": "2026-11-29"}],
                "searched": {"sources": ["graph_mail", "teams"]},
                "completeness": {"complete": True, "truncated": False},
            }

        def docs(args):
            docs_seen.append(args.get("sources"))
            all_three.wait()
            return {
                "documents": [{"citation": "original://o/1.pdf", "kind": "original",
                               "date": "2026-11-27"}],
                "searched": {"sources": ["original"]},
                "completeness": {"complete": True, "truncated": False},
            }

        got = ots.run(docs, {"query": "contract"}, call_comms=comms,
                      comms_files=None, files_seen=told.append)
        self.assertEqual(told, [True])
        self.assertEqual(docs_seen, [["original"]])
        self.assertEqual(
            {d["citation"] for d in got["documents"]},
            {"graph-mail://m/1", "sharepoint://s/f1.pdf", "original://o/1.pdf"},
        )

    def test_cold_helper_non_full_reader_still_spills_sharepoint_to_docs_with_acl_intact(self) -> None:
        docs_seen: list[list[str] | None] = []
        told: list[bool] = []

        def comms(args):
            srcs = list(args.get("sources") or ())
            if srcs == ["sharepoint"]:
                return {
                    "documents": [],
                    "searched": {"sources": []},
                    "completeness": {"complete": True, "truncated": False},
                }
            return {
                "documents": [{"citation": "graph-mail://m/1", "kind": "email",
                               "date": "2026-11-29"}],
                "searched": {"sources": ["graph_mail", "teams"]},
                "completeness": {"complete": True, "truncated": False},
            }

        def docs(args):
            docs_seen.append(args.get("sources"))
            out = []
            if "sharepoint" in (args.get("sources") or ()):
                out.append({"citation": "sharepoint://acl-ok/doc.pdf", "kind": "sharepoint_file",
                            "date": "2026-11-30"})
            if "original" in (args.get("sources") or ()):
                out.append({"citation": "original://o/1.pdf", "kind": "original",
                            "date": "2026-11-28"})
            return {"documents": out, "searched": {"sources": list(args.get("sources") or ())},
                    "completeness": {"complete": True, "truncated": False}}

        got = ots.run(docs, {"query": "contract"}, call_comms=comms,
                      comms_files=None, files_seen=told.append)
        self.assertEqual(told, [False])
        self.assertEqual(docs_seen[-1], ["sharepoint", "original"])
        self.assertEqual(
            {d["citation"] for d in got["documents"]},
            {"sharepoint://acl-ok/doc.pdf", "graph-mail://m/1", "original://o/1.pdf"},
        )


# --------------------------------------------------------------------------- Fix 2A

class RollupSubjectSendersTests(unittest.TestCase):
    def test_tables_includes_senders_column_and_prevents_subject_misattribution(self) -> None:
        hits = [
            _mail(1, title="Accepted: Sync with Alice Chen", sender="bob.smith@acme.com",
                  date="2026-11-28T09:00:00Z"),
            _mail(2, title="RE: Pricing", sender="alice@vendor.com", date="2026-11-20T09:00:00Z"),
            _mail(3, title="RE: Pricing", sender="carol@plx.com", date="2026-11-25T09:00:00Z"),
            _mail(4, title="RE: Group Thread", sender="s1@ex.com", date="2026-11-01T09:00:00Z"),
            _mail(5, title="RE: Group Thread", sender="s2@ex.com", date="2026-11-02T09:00:00Z"),
            _mail(6, title="RE: Group Thread", sender="s3@ex.com", date="2026-11-03T09:00:00Z"),
            _mail(7, title="RE: Group Thread", sender="s4@ex.com", date="2026-11-04T09:00:00Z"),
            {"citation": "graph-mail://m/8", "kind": "email",
             "title": {"untrusted_text": "System Notice"},
             "sender": {"sender_class": "unknown"},
             "date": "2026-11-10T09:00:00Z"},
        ]
        lines = sw.tables(hits)
        self.assertIn("subjects (4): hits | first | last | senders | subject", lines)
        subj_idx = lines.index("subjects (4): hits | first | last | senders | subject")
        subj_rows = lines[subj_idx + 1:]

        accepted = next(r for r in subj_rows if "Accepted: Sync with Alice Chen" in r)
        self.assertEqual(
            accepted,
            "1 | 2026-11-28 | 2026-11-28 | bob.smith@acme.com | Accepted: Sync with Alice Chen",
        )

        pricing = next(r for r in subj_rows if "RE: Pricing" in r)
        self.assertEqual(
            pricing,
            "2 | 2026-11-20 | 2026-11-25 | carol@plx.com, alice@vendor.com | RE: Pricing",
        )

        group = next(r for r in subj_rows if "RE: Group Thread" in r)
        self.assertEqual(
            group,
            "4 | 2026-11-01 | 2026-11-04 | s4@ex.com, s3@ex.com (+2) | RE: Group Thread",
        )

        no_sender = next(r for r in subj_rows if "System Notice" in r)
        self.assertEqual(
            no_sender,
            f"1 | 2026-11-10 | 2026-11-10 | {sw.NO_SENDER} | System Notice",
        )

    def test_tables_sanitizes_pipe_in_sender_to_prevent_column_injection(self) -> None:
        hits = [
            _mail(1, title="Pipe Subject", sender="alice | ops@acme.com",
                  date="2026-11-28T09:00:00Z"),
        ]
        lines = sw.tables(hits)
        row = next(r for r in lines if "Pipe Subject" in r)
        cols = row.split(" | ")
        self.assertEqual(len(cols), 5)
        self.assertEqual(cols[3], "alice / ops@acme.com")
        self.assertEqual(cols[4], "Pipe Subject")

    def test_compact_and_contract_preserve_copies_on_deduplicated_hits(self) -> None:
        raw = {
            "documents": [{**_mail(1), "copies": 4}, _mail(2)],
            "searched": {"sources": ["graph_mail"]},
            "gaps": [],
            "completeness": {"complete": True, "truncated": False, "returned": 2},
        }
        comp = ots.compact(raw)
        self.assertEqual(comp["documents"][0]["copies"], 4)
        self.assertNotIn("copies", comp["documents"][1])
        self.assertEqual(
            validate(comp, CONTRACT["tools"][ots.TOOL_NAME]["output"], root=CONTRACT),
            [],
        )


# --------------------------------------------------------------------------- Fix 2B (Real PG)

class CommsSearchMultiMailboxDedupTests(unittest.TestCase):
    @unittest.skipUnless(_pg_available(), "Postgres test cluster not reachable")
    def test_dedup_after_acl_and_across_pages_in_scratch_pg(self) -> None:
        import psycopg

        name, dsn = scratch_db.create_db()
        self.addCleanup(scratch_db.drop_db, name)

        with psycopg.connect(dsn, autocommit=True) as pg:
            pg.execute("CREATE SCHEMA biz; CREATE SCHEMA guarded; CREATE SCHEMA ontology;")
            pg.execute("""
                CREATE TABLE biz.emails (
                    handle text PRIMARY KEY,
                    object_ids text[] NOT NULL,
                    subject text,
                    sender text,
                    sender_domain text,
                    addresses text[],
                    domains text[],
                    customers text[],
                    suppliers text[],
                    received_at timestamptz,
                    message_id text,
                    mailbox text,
                    unit integer NOT NULL,
                    ai_ok boolean NOT NULL DEFAULT true,
                    excluded boolean NOT NULL DEFAULT false,
                    words tsvector NOT NULL DEFAULT ''::tsvector
                );
                CREATE INDEX ON biz.emails (message_id, mailbox);
                CREATE INDEX ON biz.emails (received_at DESC, handle DESC);
                CREATE INDEX ON biz.emails USING gin (words);

                CREATE VIEW guarded.emails WITH (security_barrier = true) AS
                SELECT handle, object_ids, subject, sender, sender_domain, addresses, domains,
                       customers, suppliers, received_at, message_id, mailbox
                FROM biz.emails
                WHERE ai_ok AND NOT excluded
                  AND unit = ANY(
                      string_to_array(
                          coalesce(nullif(current_setting('plx.test_units', true), ''), '0'),
                          ','
                      )::int[]
                  );

                CREATE TABLE ontology.text_fields (
                    field_id integer PRIMARY KEY,
                    object_id text NOT NULL,
                    version_handle text NOT NULL,
                    document_kind text NOT NULL DEFAULT 'email',
                    markings text NOT NULL DEFAULT '[]',
                    sender_class text NOT NULL DEFAULT 'external'
                );
                CREATE TABLE ontology.text_chunks (
                    chunk_id integer PRIMARY KEY,
                    field_id integer NOT NULL REFERENCES ontology.text_fields(field_id),
                    start integer NOT NULL DEFAULT 0,
                    body bytea NOT NULL
                );
                CREATE TABLE ontology.chunk_words (
                    chunk_id integer PRIMARY KEY REFERENCES ontology.text_chunks(chunk_id),
                    words tsvector NOT NULL
                );
            """)

            fid = 1

            def add_mail(handle: str, oid: str, subj: str, sender: str, at: str,
                         mid: str | None, box: str, unit: int, body_text: str | None):
                nonlocal fid
                dom = sender.split("@", 1)[1] if "@" in sender else ""
                pg.execute(
                    """INSERT INTO biz.emails
                       (handle, object_ids, subject, sender, sender_domain, addresses, domains,
                        customers, suppliers, received_at, message_id, mailbox, unit, words)
                       VALUES (%s, ARRAY[%s], %s, %s, %s, ARRAY[%s, %s], ARRAY[%s],
                               '{}', '{}', %s::timestamptz, %s, %s, %s,
                               to_tsvector('simple', coalesce(%s, '') || ' ' || coalesce(%s, '')))""",
                    (handle, oid, subj, sender, dom, sender, box, dom, at, mid, box, unit,
                     subj, sender),
                )
                if body_text is not None:
                    pg.execute(
                        "INSERT INTO ontology.text_fields (field_id, object_id, version_handle) "
                        "VALUES (%s, %s, %s)",
                        (fid, oid, handle),
                    )
                    pg.execute(
                        "INSERT INTO ontology.text_chunks (chunk_id, field_id, start, body) "
                        "VALUES (%s, %s, 0, %s)",
                        (fid, fid, zlib.compress(body_text.encode("utf-8"))),
                    )
                    pg.execute(
                        "INSERT INTO ontology.chunk_words (chunk_id, words) "
                        "VALUES (%s, to_tsvector('simple', %s))",
                        (fid, body_text),
                    )
                    fid += 1

            # M1: 3 mailbox copies of same Internet Message-ID (units 1, 2, 3)
            add_mail("graph-mail://boxA/m1", "Email:m1a", "Shipment Update", "sup@v.com",
                     "2026-11-20T10:00:05Z", "<msg-1@v.com>", "a@plx.com", 1, "container update")
            add_mail("graph-mail://boxB/m1", "Email:m1b", "Shipment Update", "sup@v.com",
                     "2026-11-20T10:00:03Z", "<msg-1@v.com>", "b@plx.com", 2, "container update")
            add_mail("graph-mail://boxC/m1", "Email:m1c", "Shipment Update", "sup@v.com",
                     "2026-11-20T10:00:01Z", "<msg-1@v.com>", "c@plx.com", 3, "container update")

            # M2: NULL message_id — 2 copies within same minute -> collapse to 1 (copies=2)
            add_mail("graph-mail://boxA/m2", "Email:m2a", "Null Mid Update", "sup@v.com",
                     "2026-11-20T09:30:40Z", None, "a@plx.com", 1, "container null mid")
            add_mail("graph-mail://boxB/m2", "Email:m2b", "null mid update", "SUP@V.COM",
                     "2026-11-20T09:30:10Z", None, "b@plx.com", 2, "container null mid")
            # M2b: NULL message_id — DIFFERENT minute -> NOT collapsed
            add_mail("graph-mail://boxA/m2c", "Email:m2c", "Null Mid Update", "sup@v.com",
                     "2026-11-20T09:35:10Z", None, "a@plx.com", 1, "container null mid")

            # M3a / M3b: DISTINCT message_ids in the same minute/sender/subject -> NOT collapsed
            add_mail("graph-mail://boxA/m3a", "Email:m3a", "Alert Update", "sup@v.com",
                     "2026-11-20T08:00:45Z", "<msg-3a@v.com>", "a@plx.com", 1, "container alert 1")
            add_mail("graph-mail://boxA/m3b", "Email:m3b", "Alert Update", "sup@v.com",
                     "2026-11-20T08:00:15Z", "<msg-3b@v.com>", "a@plx.com", 1, "container alert 2")

            # M4: ACL shadowing test — newer copy in Box B (unit 2, UNAUTHORIZED for Reader A),
            # older copy in Box A (unit 1, AUTHORIZED for Reader A).
            add_mail("graph-mail://boxB/m4", "Email:m4b", "Secret Copy Update", "sup@v.com",
                     "2026-11-20T12:00:05Z", "<msg-4@v.com>", "b@plx.com", 2, "container secret")
            add_mail("graph-mail://boxA/m4", "Email:m4a", "Secret Copy Update", "sup@v.com",
                     "2026-11-20T12:00:01Z", "<msg-4@v.com>", "a@plx.com", 1, "container secret")

            # M5: Body-only match (tier 0) with a NEWER received_at than all tier-1 matches:
            # must NOT suppress itself when paginating from a tier-1 cursor!
            add_mail("graph-mail://boxA/m5", "Email:m5a", "Lab Notes", "sup@v.com",
                     "2026-11-25T15:00:00Z", "<msg-5@v.com>", "a@plx.com", 1, "latest update in body")

            # M6: Unmatched newer copy A (no "needle" in header or body) must NEVER suppress
            # older matching copy B ("needle" in body) on tier-0 queries!
            add_mail("graph-mail://boxB/m6", "Email:m6b", "Generic Subject", "sup@v.com",
                     "2026-11-24T12:00:05Z", "<msg-6@v.com>", "b@plx.com", 2, "plain body nothing")
            add_mail("graph-mail://boxA/m6", "Email:m6a", "Generic Subject", "sup@v.com",
                     "2026-11-24T12:00:01Z", "<msg-6@v.com>", "a@plx.com", 1, "contains needle word")

            # M7..M16: 10 distinct emails EACH with 17 mailbox copies (= 170 rows) to prove
            # zero silent truncation on high fan-out pagination!
            for idx in range(10):
                for copy_i in range(17):
                    add_mail(
                        f"graph-mail://fan{copy_i:02d}/f{idx}",
                        f"Email:f{idx}_{copy_i}",
                        f"Fanout Huddle {idx}",
                        "huddle@v.com",
                        f"2026-11-{10 + idx:02d}T10:00:{copy_i:02d}Z",
                        f"<fan-{idx}@v.com>",
                        f"u{copy_i}@plx.com",
                        1,
                        f"fanout huddle body {idx}",
                    )

        def run_search(units: str, *, limit: int = 20, cursor: str | None = None):
            cur = cs.read_cursor(cursor) if cursor else None
            sql = cs.search_sql(
                ["emails"], guarded="guarded", biz="biz", query=True,
                party_kind=None, since=False, until=False,
                cursor=cur is not None and cur[2] is not None,
                cursor_tier=cur[0] if cur and cur[0] is not None else 0,
                direct=frozenset({("emails", 1), ("emails", 0)}),
            )
            with psycopg.connect(dsn) as pg:
                pg.execute("SELECT set_config('plx.test_units', %s, true)", (units,))
                rows = pg.execute(sql, {
                    "q": "update", "party": None, "since": None, "until": None,
                    "c_at": cur[1] if cur else None, "c_h": cur[2] if cur else None,
                    "k": limit + 1, "k_own": limit + 1, "walk": 1,
                }).fetchall()
            more = len(rows) > limit
            kept = rows[:limit]
            nxt = cs.cursor_of(kept[-1]) if more else None
            return kept, cs.hits(kept, words=["update"], party_=None), nxt

        # 1. Owner (units 1,2,3): 7 unique messages (M4, M1, M2b, M2, M3a, M3b in tier 1 + M5 in tier 0)
        _rows, owner_hits, nxt = run_search("1,2,3", limit=20)
        self.assertIsNone(nxt)
        by_cite = {h["citation"]: h for h in owner_hits}
        self.assertEqual(
            set(by_cite),
            {
                "graph-mail://boxB/m4",   # newer copy of M4 (copies=2)
                "graph-mail://boxA/m1",   # newest copy of M1 (copies=3)
                "graph-mail://boxA/m2c",  # M2b different minute (copies=1)
                "graph-mail://boxA/m2",   # newer NULL-mid copy of M2 (copies=2)
                "graph-mail://boxA/m3a",  # distinct mid 3a
                "graph-mail://boxA/m3b",  # distinct mid 3b
                "graph-mail://boxA/m5",   # newer tier-0 body-only match
            },
        )
        self.assertEqual(by_cite["graph-mail://boxA/m1"]["copies"], 3)
        self.assertEqual(by_cite["graph-mail://boxA/m2"]["copies"], 2)
        self.assertEqual(by_cite["graph-mail://boxB/m4"]["copies"], 2)
        self.assertNotIn("copies", by_cite["graph-mail://boxA/m2c"])
        self.assertNotIn("copies", by_cite["graph-mail://boxA/m3a"])
        self.assertNotIn("copies", by_cite["graph-mail://boxA/m3b"])

        # 2. Cross-page pagination (limit=1): ZERO duplicate copies across pages, ZERO drops!
        paged_cites: list[str] = []
        cursor = None
        for _ in range(20):
            _r, page_hits, cursor = run_search("1,2,3", limit=1, cursor=cursor)
            paged_cites.extend(h["citation"] for h in page_hits)
            if cursor is None:
                break
        self.assertEqual(len(paged_cites), len(set(paged_cites)), f"duplicate across pages: {paged_cites}")
        self.assertEqual(set(paged_cites), set(by_cite))

        # 3. Reader A (unit 1 ONLY): unauthorized Box B copy of M4 NEVER hides Box A copy,
        #    and unauthorized copies NEVER leak into copies count!
        _rows_a, hits_a, _nxt_a = run_search("1", limit=20)
        by_cite_a = {h["citation"]: h for h in hits_a}
        self.assertIn("graph-mail://boxA/m4", by_cite_a)
        self.assertNotIn("copies", by_cite_a["graph-mail://boxA/m4"])
        self.assertIn("graph-mail://boxA/m1", by_cite_a)
        self.assertNotIn("copies", by_cite_a["graph-mail://boxA/m1"])
        self.assertIn("graph-mail://boxA/m2", by_cite_a)
        self.assertNotIn("copies", by_cite_a["graph-mail://boxA/m2"])
        self.assertIn("graph-mail://boxA/m5", by_cite_a)
        self.assertEqual(len(by_cite_a), 7)

        # 4. Reader A paginated (limit=1): unauthorized Box B copy at 12:00:05 never suppresses
        #    authorized Box A copy at 12:00:01 on any cursor page!
        paged_a: list[str] = []
        cursor = None
        for _ in range(20):
            _r, ph, cursor = run_search("1", limit=1, cursor=cursor)
            paged_a.extend(h["citation"] for h in ph)
            if cursor is None:
                break
        self.assertEqual(set(paged_a), set(by_cite_a))
        self.assertEqual(len(paged_a), 7)

        # 5. meaning_sql deduplicates, joins text_fields via biz.emails.object_ids[1] (no
        #    Seq Scan), orders by semantic rank (array_position) first so rank-1 wins even
        #    if older, and preserves row[-2] (every) & row[-1] (oid)
        msql = cs.meaning_sql(
            ["emails"], guarded="guarded", biz="biz", party_kind=None,
            since=False, until=False,
        )
        self.assertIn("ON fd.object_id = bf.object_ids[1] AND fd.version_handle = bf.handle", msql)
        self.assertIn("array_position(%(ids)s::text[], g.oid)", msql)
        with psycopg.connect(dsn) as pg:
            pg.execute("SELECT set_config('plx.test_units', '1,2,3', true)")
            mrows = pg.execute(msql, {
                "ids": ["Email:m1c", "Email:m1a", "Email:m1b"],
                "q": "container", "q_all": "container",
                "party": None, "since": None, "until": None,
            }).fetchall()
        self.assertEqual(len(mrows), 1)
        self.assertEqual(mrows[0][1], "graph-mail://boxC/m1")  # rank-1 in ids wins!
        self.assertEqual(mrows[0][11], 3)       # copies
        self.assertIs(mrows[0][-2], True)       # every
        self.assertEqual(mrows[0][-1], "Email:m1c")  # oid

        # 6. BLOCKER-2 correctness: unmatched newer copy (m6b) NEVER suppresses older
        #    matching copy (m6a) on tier-0 body query, and copies == 1!
        needle_sql = cs.search_sql(
            ["emails"], guarded="guarded", biz="biz", query=True,
            party_kind=None, since=False, until=False, cursor=False,
            direct=frozenset({("emails", 1), ("emails", 0)}),
        )
        # Split NOT EXISTS (no OR between message_id and NULL-mid branches inside one NOT EXISTS)
        self.assertNotIn("dup.message_id = x.msg_id) OR (", needle_sql)
        with psycopg.connect(dsn) as pg:
            pg.execute("SELECT set_config('plx.test_units', '1,2,3', true)")
            nrows = pg.execute(needle_sql, {
                "q": "needle", "party": None, "since": None, "until": None,
                "c_at": None, "c_h": None, "k": 10, "k_own": 10, "walk": 1,
            }).fetchall()
        self.assertEqual(len(nrows), 1)
        self.assertEqual(nrows[0][1], "graph-mail://boxA/m6")
        self.assertEqual(nrows[0][11], 1)

        # 7. BLOCKER-3 high fan-out (10 emails x 17 copies = 170 rows) paginated with
        #    limit=3: EVERY page returns 3 distinct emails (17 copies each), ZERO silent
        #    truncation, ZERO duplicates across all 4 pages!
        fan_cites: list[str] = []
        fan_copies: list[int] = []
        fcursor = None
        for _ in range(10):
            fcur = cs.read_cursor(fcursor) if fcursor else None
            fsql = cs.search_sql(
                ["emails"], guarded="guarded", biz="biz", query=True,
                party_kind=None, since=False, until=False,
                cursor=fcur is not None and fcur[2] is not None,
                cursor_tier=fcur[0] if fcur and fcur[0] is not None else 0,
                direct=frozenset({("emails", 1), ("emails", 0)}),
            )
            with psycopg.connect(dsn) as pg:
                pg.execute("SELECT set_config('plx.test_units', '1,2,3', true)")
                frows = pg.execute(fsql, {
                    "q": "fanout & huddle", "party": None, "since": None, "until": None,
                    "c_at": fcur[1] if fcur else None, "c_h": fcur[2] if fcur else None,
                    "k": 4, "k_own": 4, "walk": 1,
                }).fetchall()
            fmore = len(frows) > 3
            fkept = frows[:3]
            fan_cites.extend(r[1] for r in fkept)
            fan_copies.extend(r[11] for r in fkept)
            fcursor = cs.cursor_of(fkept[-1]) if fmore else None
            if fcursor is None:
                break
        self.assertEqual(len(fan_cites), 10, f"expected all 10 fanout emails, got {fan_cites}")
        self.assertEqual(len(set(fan_cites)), 10)
        self.assertEqual(fan_copies, [17] * 10)

    def test_plain_email_floor_sql_shape_rls_and_no_walk_param(self) -> None:
        sql = cs.search_sql(
            ["emails"], guarded="biz_sql", biz="biz", query=False,
            party_kind=None, since=True, until=True, cursor=False,
            floor_from={"emails": "plx_rls.biz_emails_dates"},
        )
        self.assertIn("pfloor_0 AS MATERIALIZED", sql)
        self.assertIn("pfound_0 AS MATERIALIZED", sql)
        self.assertIn("FROM plx_rls.biz_emails_dates e", sql)
        self.assertIn(f"OFFSET GREATEST(%(k_own)s * {cs.PLAIN_FLOOR_MULT}, {cs.PLAIN_FLOOR_MIN}) - 1", sql)
        self.assertNotIn("%(walk)s", sql)
        # Preserve test_files_search invariant: plain SQL never emits a word-match CTE ("wm")
        self.assertNotIn("wm", sql.replace("with", ""))

        party_sql = cs.search_sql(
            ["emails"], guarded="biz_sql", biz="biz", query=False,
            party_kind="domain", since=True, until=False, cursor=False,
            floor_from={"emails": "plx_rls.biz_emails_dates"},
        )
        self.assertIn("pfloor_0 AS MATERIALIZED", party_sql)
        self.assertIn(f">= {cs.PARTY_ROWS}", party_sql)
        self.assertNotIn("%(walk)s", party_sql)

    @unittest.skipUnless(_pg_available(), "Postgres test cluster not reachable")
    def test_plain_email_floor_and_fallback_below_floor_in_scratch_pg(self) -> None:
        """B5: query=False uses the floor CTE without requiring %(walk)s, falls back cleanly
        below the floor when the newest slice collapses to fewer than k_own visible canonical
        emails, suppresses cross-floor duplicate copies, and agrees across party branches."""
        import psycopg

        name, dsn = scratch_db.create_db()
        self.addCleanup(scratch_db.drop_db, name)

        with psycopg.connect(dsn) as pg:
            pg.execute("""
                CREATE SCHEMA biz;
                CREATE SCHEMA guarded;
                CREATE SCHEMA plx_rls;
                CREATE SCHEMA ontology;
                CREATE TABLE biz.emails (
                    handle text PRIMARY KEY,
                    object_ids text[] NOT NULL,
                    subject text,
                    sender text,
                    sender_domain text,
                    addresses text[],
                    domains text[],
                    customers text[],
                    suppliers text[],
                    received_at timestamptz,
                    message_id text,
                    mailbox text,
                    unit integer NOT NULL DEFAULT 1,
                    ai_ok boolean NOT NULL DEFAULT true,
                    excluded boolean NOT NULL DEFAULT false,
                    words tsvector NOT NULL DEFAULT ''::tsvector
                );
                CREATE INDEX ON biz.emails (message_id, mailbox);
                CREATE INDEX ON biz.emails (received_at DESC, handle DESC);
                CREATE INDEX ON biz.emails USING gin (domains);

                CREATE VIEW guarded.emails WITH (security_barrier = true) AS
                SELECT handle, object_ids, subject, sender, sender_domain, addresses, domains,
                       customers, suppliers, received_at, message_id, mailbox
                FROM biz.emails
                WHERE ai_ok AND NOT excluded
                  AND unit = ANY(
                      string_to_array(
                          coalesce(nullif(current_setting('plx.test_units', true), ''), '0'),
                          ','
                      )::int[]
                  );

                CREATE VIEW plx_rls.biz_emails_dates AS
                SELECT received_at, handle FROM biz.emails;

                CREATE TABLE ontology.text_fields (
                    field_id integer PRIMARY KEY,
                    object_id text NOT NULL,
                    version_handle text NOT NULL,
                    document_kind text NOT NULL DEFAULT 'email',
                    markings text NOT NULL DEFAULT '[]',
                    sender_class text NOT NULL DEFAULT 'external'
                );
                CREATE TABLE ontology.text_chunks (
                    chunk_id integer PRIMARY KEY,
                    field_id integer NOT NULL REFERENCES ontology.text_fields(field_id),
                    start integer NOT NULL DEFAULT 0,
                    body bytea NOT NULL
                );
                CREATE TABLE ontology.chunk_words (
                    chunk_id integer PRIMARY KEY REFERENCES ontology.text_chunks(chunk_id),
                    words tsvector NOT NULL
                );
            """)

            def add_mail(handle: str, subj: str, sender: str, at: str, mid: str | None,
                         box: str, unit: int = 1):
                dom = sender.split("@", 1)[1].lower()
                pg.execute(
                    """INSERT INTO biz.emails
                       (handle, object_ids, subject, sender, sender_domain, addresses, domains,
                        customers, suppliers, received_at, message_id, mailbox, unit)
                       VALUES (%s, ARRAY[%s], %s, %s, %s, ARRAY[%s, %s], ARRAY[%s],
                               '{}', '{}', %s::timestamptz, %s, %s, %s)""",
                    (handle, f"Email:{handle}", subj, sender, dom, sender, box, dom, at, mid, box, unit),
                )

            # Top slice (newest 10 raw rows):
            # - 4 unauthorized rows (unit 2) so Reader (unit 1) sees only 1 canonical email here!
            for i in range(4):
                add_mail(f"graph-mail://unauth/u{i}", f"Secret {i}", "boss@v.com",
                         f"2026-11-30T12:00:5{i}Z", f"<unauth-{i}@v.com>", f"u{i}@plx.com", unit=2)
            # - 6 copies of the same message M1 (5 above floor + 1 older copy intentionally
            #   placed BELOW the floor at 2026-11-10 to test cross-floor duplicate suppression!)
            for i in range(5):
                add_mail(f"graph-mail://m1/c{i}", "Top Broadcast", "team@v.com",
                         f"2026-11-29T10:00:0{i}Z", "<m1@v.com>", f"b{i}@plx.com", unit=1)
            add_mail("graph-mail://m1/old_below_floor", "Top Broadcast", "team@v.com",
                     "2026-11-10T10:00:00Z", "<m1@v.com>", "old@plx.com", unit=1)

            # Below the floor: 5 more distinct canonical emails (some with 2 copies, one NULL mid)
            add_mail("graph-mail://m2/c1", "Second Mail", "team@v.com",
                     "2026-11-25T10:00:05Z", "<m2@v.com>", "a@plx.com", unit=1)
            add_mail("graph-mail://m2/c0", "Second Mail", "team@v.com",
                     "2026-11-25T10:00:01Z", "<m2@v.com>", "b@plx.com", unit=1)
            add_mail("graph-mail://m3/c1", "Third Null Mid", "team@v.com",
                     "2026-11-24T09:15:40Z", None, "a@plx.com", unit=1)
            add_mail("graph-mail://m3/c0", "third null mid", "TEAM@V.COM",
                     "2026-11-24T09:15:10Z", None, "b@plx.com", unit=1)
            add_mail("graph-mail://m4/c0", "Fourth Mail", "other@w.com",
                     "2026-11-23T08:00:00Z", "<m4@w.com>", "a@plx.com", unit=1)
            add_mail("graph-mail://m5/c0", "Fifth Mail", "team@v.com",
                     "2026-11-22T08:00:00Z", "<m5@v.com>", "a@plx.com", unit=1)
            add_mail("graph-mail://m6/c0", "Sixth Mail", "team@v.com",
                     "2026-11-21T08:00:00Z", "<m6@v.com>", "a@plx.com", unit=1)

        def run_plain(units: str, *, limit: int, cursor: str | None = None,
                      party_kind: str | None = None, party: str | None = None):
            cur = cs.read_cursor(cursor) if cursor else None
            sql = cs.search_sql(
                ["emails"], guarded="guarded", biz="biz", query=False,
                party_kind=party_kind, since=True, until=True,
                cursor=cur is not None and cur[2] is not None,
                cursor_tier=cur[0] if cur and cur[0] is not None else 0,
                floor_from={"emails": "plx_rls.biz_emails_dates"},
            )
            # Intentionally OMIT "walk" from params to prove query=False never requires it!
            params = {
                "party": party,
                "since": "2026-11-01T00:00:00Z",
                "until": "2026-12-01T00:00:00Z",
                "c_at": cur[1] if cur else None,
                "c_h": cur[2] if cur else None,
                "k": limit + 1,
                "k_own": limit + 1,
            }
            with psycopg.connect(dsn) as pg:
                pg.execute("SELECT set_config('plx.test_units', %s, true)", (units,))
                rows = pg.execute(sql, params).fetchall()
            more = len(rows) > limit
            kept = rows[:limit]
            nxt = cs.cursor_of(kept[-1]) if more else None
            return kept, nxt

        expected_order = [
            ("graph-mail://m1/c4", 6),  # 5 above floor + 1 below floor = 6 visible copies
            ("graph-mail://m2/c1", 2),
            ("graph-mail://m3/c1", 2),
            ("graph-mail://m4/c0", 1),
            ("graph-mail://m5/c0", 1),
            ("graph-mail://m6/c0", 1),
        ]

        # Force a tiny floor (6 raw rows) so top slice holds 4 unauth + 2 copies of m1 (= 1
        # visible canonical email) -> MUST trigger the fallback below the floor!
        with mock.patch.object(cs, "PLAIN_FLOOR_MIN", 6), \
                mock.patch.object(cs, "PLAIN_FLOOR_MULT", 1):
            # 1. Single page requesting all 6 emails triggers fallback below floor
            rows, nxt = run_plain("1", limit=10)
            self.assertIsNone(nxt)
            self.assertEqual([(r[1], r[11]) for r in rows], expected_order)

            # 1b. When the floor slice already holds >= k_own visible canonical emails, the
            #     below-floor fallback is skipped via one-time filter (Never Executed).
            with mock.patch.object(cs, "PLAIN_FLOOR_MIN", 12):
                sql_hit = cs.search_sql(
                    ["emails"], guarded="guarded", biz="biz", query=False,
                    party_kind=None, since=True, until=True, cursor=False,
                    floor_from={"emails": "plx_rls.biz_emails_dates"},
                )
                with psycopg.connect(dsn) as pg:
                    pg.execute("SELECT set_config('plx.test_units', '1', true)")
                    plan_lines = [
                        r[0] for r in pg.execute(
                            "EXPLAIN (ANALYZE, COSTS OFF) " + sql_hit,
                            {
                                "party": None,
                                "since": "2026-11-01T00:00:00Z",
                                "until": "2026-12-01T00:00:00Z",
                                "c_at": None, "c_h": None, "k": 2, "k_own": 2,
                            },
                        ).fetchall()
                    ]
                self.assertIn("never executed", "\n".join(plan_lines))
                rows_hit, nxt_hit = run_plain("1", limit=1)
                self.assertIsNotNone(nxt_hit)
                self.assertEqual([(r[1], r[11]) for r in rows_hit], expected_order[:1])

            # 2. Cross-page pagination (limit=2) across the floor boundary: zero dups, zero drops!
            paged: list[tuple[str, int]] = []
            cur_s = None
            for _ in range(10):
                page_rows, cur_s = run_plain("1", limit=2, cursor=cur_s)
                paged.extend((r[1], r[11]) for r in page_rows)
                if cur_s is None:
                    break
            self.assertEqual(paged, expected_order)

            # 3. Party domain search: both held < PARTY_ROWS and held >= PARTY_ROWS (floor +
            #    fallback) agree identically!
            expected_v = [item for item in expected_order if item[0] != "graph-mail://m4/c0"]
            rows_direct, nxt_d = run_plain("1", limit=10, party_kind="domain", party="v.com")
            self.assertIsNone(nxt_d)
            self.assertEqual([(r[1], r[11]) for r in rows_direct], expected_v)

            with mock.patch.object(cs, "PARTY_ROWS", 3):
                rows_floor, nxt_f = run_plain("1", limit=10, party_kind="domain", party="v.com")
                self.assertIsNone(nxt_f)
                self.assertEqual([(r[1], r[11]) for r in rows_floor], expected_v)


# --------------------------------------------------------------------------- Fix 3

class MeasuresDisjointWaterfallTests(unittest.TestCase):
    def test_parameter_order_puts_specific_exclusions_before_catchalls(self) -> None:
        all_m = ms.measures()
        open_ids = [p["id"] for p in ms.parameters_of(all_m["open_orders"])]
        # 12-05: test records are a stated bucket (record_class), the last; an undated live
        # order is counted and flagged (undated), never left out, as a BC pilot order is
        # (bc_pilot, record_class = 'pilot')
        self.assertEqual(open_ids, ["copy_of_record", "order_entry_forms", "nothing_outstanding",
                                    "test_records", "undated", "bc_pilot"])
        booked_ids = [p["id"] for p in ms.parameters_of(all_m["orders_booked"])]
        self.assertEqual(booked_ids, ["copy_of_record", "order_entry_forms", "not_in_sage", "test_records",
                                      "bc_pilot"])
        late_ids = [p["id"] for p in ms.parameters_of(all_m["late_orders"])]
        self.assertEqual(late_ids, ["copy_of_record", "order_entry_forms", "nothing_outstanding",
                                    "test_records", "bc_pilot"])

        # Waterfall predicates: bucket 0 negates nothing; bucket 1 negates only bucket 0;
        # bucket 2 negates buckets 0 and 1.
        m_open = all_m["open_orders"]
        w0 = ms.effective_where(m_open, {}, only="copy_of_record")
        self.assertIn("= 'copy_of_record'", w0)
        self.assertNotIn("= 'nothing_outstanding'", w0)
        self.assertNotIn("filemaker", w0)

        w1 = ms.effective_where(m_open, {}, only="order_entry_forms")
        self.assertIn("(= 'copy_of_record')" if False else "'copy_of_record') IS NOT TRUE", w1)
        self.assertIn("coalesce(source_systems, '') = 'filemaker'", w1)
        self.assertNotIn("= 'nothing_outstanding'", w1)

        # 12-08: the third bucket is a stated fact (nothing owed), never "not live" (stale)
        w2 = ms.effective_where(m_open, {}, only="nothing_outstanding")
        self.assertIn("'copy_of_record') IS NOT TRUE", w2)
        self.assertIn("= 'filemaker') IS NOT TRUE", w2)
        self.assertIn("= 'nothing_outstanding'", w2)
        self.assertNotIn("'live'", w2)

    @unittest.skipUnless(_pg_available(), "Postgres test cluster not reachable")
    def test_disjoint_waterfall_exact_partition_in_scratch_pg(self) -> None:
        import psycopg

        name, dsn = scratch_db.create_db()
        self.addCleanup(scratch_db.drop_db, name)

        # Synthetic sales_orders table covering EVERY overlap combination + NULLs
        rows_data = [
            # (handle, status, order_type, of_record, is_test, open_state, source_systems, days_late, order_date)
            # record_class is read from is_test below (the view sets both from one rule)
            ("h1",  "open",   "order", True,  False, "live",                "sage",        0,   "2026-11-20"),
            ("h2",  "open",   "order", True,  False, "live",                "portal,sage", 10,  "2026-11-21"),
            ("h3",  "open",   "order", False, False, "live",                "portal",      5,   "2026-11-22"),
            ("h4",  "open",   "order", False, False, "live",                "bc",          0,   "2026-11-23"),
            ("h5",  "open",   "order", False, False, "copy_of_record",      "bc",          0,   "2026-11-24"),
            # Overlap: copy_of_record AND filemaker AND not_live! (Used to vanish completely!)
            ("h6",  "open",   "order", False, False, "copy_of_record",      "filemaker",   12,  "2026-11-25"),
            # Overlap: stale (not_live) AND filemaker! (Used to vanish completely!)
            ("h7",  "open",   "order", False, False, "stale",               "filemaker",   200, "2026-11-26"),
            # FileMaker live form
            ("h8",  "open",   "order", False, False, "live",                "filemaker",   3,   "2026-11-27"),
            # Not-live Sage orders (stale & nothing_outstanding)
            ("h9",  "open",   "order", True,  False, "stale",               "sage",        300, "2026-11-28"),
            ("h10", "open",   "order", True,  False, "nothing_outstanding", "sage",        50,  "2026-11-29"),
            # NULL open_state / source_systems / order_type (SQL 3-valued NULL safety)
            ("h11", "open",   None,    True,  None,  None,                  None,          1,   "2026-11-29"),
            # Outside base_where: quote, closed, of_record IS NULL; h13 is a test record (its
            # own stated bucket since 12-05, record_class = 'test')
            ("h12", "open",   "quote", True,  False, "live",                "sage",        10,  "2026-11-20"),
            ("h13", "open",   "order", True,  True,  "live",                "sage",        10,  "2026-11-20"),
            ("h14", "closed", "order", True,  False, None,                  "sage",        None, "2026-11-20"),
            ("h15", "open",   "order", None,  False, "live",                "sage",        10,  "2026-11-20"),
        ]

        with psycopg.connect(dsn, autocommit=True) as pg:
            pg.execute("""
                CREATE TABLE sales_orders (
                    handle text PRIMARY KEY,
                    status text,
                    order_type text,
                    of_record boolean,
                    is_test boolean,
                    open_state text,
                    source_systems text,
                    days_late integer,
                    order_date date,
                    record_class text
                )
            """)
            for r in rows_data:
                pg.execute(
                    "INSERT INTO sales_orders VALUES (%s,%s,%s,%s,%s,%s,%s,%s,%s::date,%s)",
                    (*r, "test" if r[4] else "real"),
                )

            for mid, kwargs, param_sets in (
                (
                    "open_orders",
                    {},
                    [{}, {"copy_of_record": True}, {"order_entry_forms": True}, {"nothing_outstanding": True},
                     {"test_records": True}],
                ),
                (
                    "late_orders",
                    {},
                    [{}, {"nothing_outstanding": True}, {"order_entry_forms": True}],
                ),
                (
                    "orders_booked",
                    {"period": "2026-11"},
                    [{}, {"order_entry_forms": True}, {"not_in_sage": True}],
                ),
            ):
                m = ms.measures()[mid]
                base_where = m["where"]
                if mid == "orders_booked":
                    base_where = f"({base_where}) AND order_date >= '2026-11-01' AND order_date < '2026-12-01'"
                base_handles = {
                    r[0] for r in pg.execute(f"SELECT handle FROM sales_orders WHERE {base_where}")
                }

                for params in param_sets:
                    with self.subTest(measure=mid, params=params):
                        inc_where = ms.effective_where(m, params)
                        if mid == "orders_booked":
                            inc_where = f"({inc_where}) AND order_date >= '2026-11-01' AND order_date < '2026-12-01'"
                        inc_handles = {
                            r[0] for r in pg.execute(f"SELECT handle FROM sales_orders WHERE {inc_where}")
                        }
                        # Also verify ms.statement + ms.excluded_statements execute cleanly and agree
                        inc_sql, _ = ms.statement(mid, parameters=params, unchecked=True, **kwargs)
                        inc_val = pg.execute(inc_sql).fetchone()[0]
                        self.assertEqual(inc_val, len(inc_handles))

                        buckets: dict[str, set[str]] = {"__included__": inc_handles}
                        excl_sum = 0
                        for p, excl_sql in ms.excluded_statements(mid, parameters=params, **kwargs):
                            ew = ms.effective_where(m, params, only=p["id"])
                            if mid == "orders_booked":
                                ew = f"({ew}) AND order_date >= '2026-11-01' AND order_date < '2026-12-01'"
                            b_handles = {
                                r[0] for r in pg.execute(f"SELECT handle FROM sales_orders WHERE {ew}")
                            }
                            b_val = pg.execute(excl_sql).fetchone()[0]
                            self.assertEqual(b_val, len(b_handles))
                            buckets[p["id"]] = b_handles
                            excl_sum += b_val

                        # 1. Exact sum: included + sum(excluded) == base_where (ZERO vanishing rows!)
                        self.assertEqual(inc_val + excl_sum, len(base_handles))
                        # 2. Pairwise disjointness across all buckets
                        union: set[str] = set()
                        for bname, bset in buckets.items():
                            self.assertEqual(union & bset, set(), f"overlap in {bname}")
                            union |= bset
                        self.assertEqual(union, base_handles)

                        # 3. Non-vacuous buckets on default open_orders and orders_booked
                        if mid == "open_orders" and not params:
                            self.assertEqual(buckets["copy_of_record"], {"h5", "h6"})
                            self.assertEqual(buckets["order_entry_forms"], {"h7", "h8"})
                            # 12-08: only the stated fact (nothing owed) is left out; the
                            # quiet h9 (stale on an old table) is owed and counted
                            self.assertEqual(buckets["nothing_outstanding"], {"h10"})
                            self.assertEqual(buckets["test_records"], {"h13"})
                            self.assertEqual(buckets["__included__"], {"h1", "h2", "h3", "h4", "h9", "h11"})
                        if mid == "orders_booked" and not params:
                            self.assertEqual(buckets["order_entry_forms"], {"h6", "h7", "h8"})
                            self.assertEqual(buckets["not_in_sage"], {"h3", "h4", "h5", "h15"})


# --------------------------------------------------------------------------- Fix 4 & Fix 5

class ViewColumnsTests(unittest.TestCase):
    AS_OF = dt.date(2026, 12, 4)

    def test_sharepoint_list_items_exposes_created_at_with_lineage_and_marks(self) -> None:
        sp_view = bv.VIEWS["sharepoint_list_items"]
        cols = {c.name: c.kind for c in sp_view.cols}
        self.assertEqual(cols.get("created_at"), "timestamp")
        self.assertEqual(bv.SQL_TYPES[cols["created_at"]], "timestamptz")
        self.assertGreaterEqual(sp_view.version, 2)

        def _cell(val, *, handle, marks="[]", path="row.p", num=None, currency=None, unit=None):
            return bv.Cell(
                value=val, num=num, currency=currency, field_path=path,
                recorded_at=None, marks=marks, handle=handle, unit=unit,
            )

        sp_h = "sharepoint-list://site-a/list-1/42@g1-10"
        sp_rec = bv.Rec(
            object_id="SharePointListItem:gen.sharepoint.list_items:42",
            object_type="SharePointListItem",
            binding="gen.sharepoint.list_items",
            audience_key="sharepoint-list:site-a/list-1",
            handles={sp_h: "[]"},
            lineages={},
            cells={
                "id": [_cell("42", handle=sp_h, path="row.id")],
                "sharepoint_ids_list_id": [_cell("list-1", handle=sp_h, path="row.lid")],
                "web_url": [_cell("https://ex.sharepoint.com/sites/Ops/Lists/Tasks/42_.000",
                                  handle=sp_h, path="row.web_url")],
                "created_date_time": [_cell("2026-11-10T08:15:00Z", handle=sp_h,
                                            marks='["pii"]', path="row.created_date_time")],
                "last_modified_date_time": [_cell("2026-12-03T16:45:00Z", handle=sp_h,
                                                  path="row.last_modified_date_time")],
                "fields": [_cell(json.dumps({"Title": "Check line 3"}), handle=sp_h, path="row.fields")],
            },
        )
        exp_h = "sharepoint-list://site-b/exp-1/7@g1-11"
        exp_rec = bv.Rec(
            object_id="ExpenseReceipt:sharepoint.expense_receipts:7",
            object_type="ExpenseReceipt",
            binding="sharepoint.expense_receipts",
            audience_key="sharepoint-list:site-b/exp-1",
            handles={exp_h: "[]"},
            lineages={},
            cells={
                "title": [_cell("Lunch", handle=exp_h, path="row.title")],
                "list_id": [_cell("exp-1", handle=exp_h, path="row.list_id")],
                "web_url": [_cell("https://ex.sharepoint.com/sites/Fin/Lists/Expenses/7_.000",
                                  handle=exp_h, path="row.web_url")],
                "created_date_time": [_cell("2026-11-01T12:00:00Z", handle=exp_h,
                                            path="row.created_date_time")],
                "last_modified_date_time": [_cell("2026-12-02T12:00:00Z", handle=exp_h,
                                                  path="row.last_modified_date_time")],
            },
        )

        def fake_work_records(_rd, otype, _props, _schemes):
            if otype == "SharePointListItem":
                return {sp_rec.object_id: sp_rec}
            if otype == "ExpenseReceipt":
                return {exp_rec.object_id: exp_rec}
            return {}

        with mock.patch.object(bvw, "_work_records", side_effect=fake_work_records):
            rows = list(bvw._sharepoint_list_items(SimpleNamespace(), self.AS_OF))

        r_sp = next(r for r in rows if r.values["item_type"] == "SharePointListItem")
        self.assertEqual(
            r_sp.values["created_at"],
            dt.datetime(2026, 11, 10, 8, 15, tzinfo=dt.timezone.utc),
        )
        self.assertEqual(
            r_sp.values["updated_at"],
            dt.datetime(2026, 12, 3, 16, 45, tzinfo=dt.timezone.utc),
        )
        self.assertEqual(r_sp.cites["created_at"], [sp_h, "row.created_date_time"])
        self.assertEqual(r_sp.col_marks["created_at"], '["pii"]')

        r_exp = next(r for r in rows if r.values["item_type"] == "ExpenseReceipt")
        self.assertEqual(
            r_exp.values["created_at"],
            dt.datetime(2026, 11, 1, 12, 0, tzinfo=dt.timezone.utc),
        )
        self.assertEqual(
            r_exp.values["updated_at"],
            dt.datetime(2026, 12, 2, 12, 0, tzinfo=dt.timezone.utc),
        )
        self.assertEqual(r_exp.cites["created_at"], [exp_h, "row.created_date_time"])

    def test_sales_order_lines_exposes_customer_po_with_lineage_and_marks(self) -> None:
        sol_view = bv.VIEWS["sales_order_lines"]
        cols = {c.name: c.kind for c in sol_view.cols}
        self.assertEqual(cols.get("customer_po"), "text")
        self.assertIn("customer_po", bv.NUMBER_COLS)
        self.assertGreaterEqual(sol_view.version, 5)

        def _c(val, *, handle, path, marks="[]", num=None, currency=None, unit=None):
            return bv.Cell(
                value=val, num=num, currency=currency, field_path=path,
                recorded_at=None, marks=marks, handle=handle, unit=unit,
            )

        so_h = "api://sage.oe_order_header/SO-100"
        ln_h = "api://sage.oe_order_detail/SO-100-1"
        so_rec = bv.Rec(
            object_id="SalesOrder:sage.oe_order_header:100",
            object_type="SalesOrder",
            binding="sage.oe_order_header",
            audience_key="erp:sage",
            handles={so_h: "[]"},
            lineages={},
            cells={
                "order_number": [_c("SO-100", handle=so_h, path="row.ordnumber")],
                "customer_po": [_c("PO-998877", handle=so_h, path="row.ponumber",
                                   marks='["confidential"]')],
                "order_date": [_c("2026-11-15", handle=so_h, path="row.orddate")],
                "currency": [_c("CAD", handle=so_h, path="row.currency")],
            },
        )
        ln_rec = bv.Rec(
            object_id="SalesOrderLine:sage.oe_order_detail:100-1",
            object_type="SalesOrderLine",
            binding="sage.oe_order_detail",
            audience_key="erp:sage",
            handles={ln_h: "[]"},
            lineages={},
            cells={
                "sage_item_code": [_c("ITEM-1", handle=ln_h, path="row.item")],
                "description": [_c("Widget", handle=ln_h, path="row.desc")],
                "ordered_quantity": [_c("10", handle=ln_h, path="row.qtyordered",
                                        num=Decimal("10"), unit="EA")],
                "unit_price": [_c("5.00", handle=ln_h, path="row.unitprice",
                                  num=Decimal("5.00"), currency="CAD")],
            },
        )
        order = bv.Order(
            thing=bv.Thing([so_rec]),
            status="open",
            reason="",
            wanted=None,
            value=None,
            lines=[ln_rec.object_id],
            carrier=so_rec,
            reads={},
            link_marks=set(),
            basis="sage",
            order_type="order",
            currency="CAD",
            currency_basis="header",
            currency_from=None,
            outstanding=Decimal("10"),
            ordered_on=dt.date(2026, 11, 15),
            last_invoice=None,
        )
        model = {
            "orders": {so_rec.object_id: order},
            "lines": {ln_rec.object_id: ln_rec},
            "settle_days": None,
        }

        class FakeReader:
            def linked(self, *_a, **_k):
                return {}

        with mock.patch.object(bv, "sales_orders_model", return_value=model), \
                mock.patch.object(bv, "customer_things", return_value=({}, {})), \
                mock.patch.object(bv, "product_things", return_value=({}, {})), \
                mock.patch.object(bv, "customer_chains", return_value={}):
            rows = list(bv._sales_order_lines(FakeReader(), self.AS_OF))

        self.assertEqual(len(rows), 1)
        row = rows[0]
        self.assertEqual(row.values["order_number"], "SO-100")
        self.assertEqual(row.values["customer_po"], "PO-998877")
        self.assertEqual(row.cites["customer_po"], [so_h, "row.ponumber"])
        self.assertEqual(row.col_marks["customer_po"], '["confidential"]')


if __name__ == "__main__":
    unittest.main()
