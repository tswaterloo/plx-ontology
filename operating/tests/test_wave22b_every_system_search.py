"""Wave 22B tests: every-system search surfacing (attachments for all staff + semantic
attachment resolution, 698k+ non-ERP search.chunks gated through Door, SharePoint list
routing), pool size & lazy stemming, SQL token view extraction for 6 derived/snapshot
views, and updated calendar catalog text.

Purely synthetic fixtures; no hardcoded business names.
"""
from __future__ import annotations

import datetime as dt
import unittest
from types import SimpleNamespace
from unittest import mock

from operating import ontology_tools_search as ots_search
from operating import ontology_tools_sql as sqlt
from operating import ontology_tools_sql_catalog as catalog
from operating.pg import business_views as bv
from operating.pg import records_search as rs
from operating.search import plug


class PoolAndCatalogTests(unittest.TestCase):
    def test_pool_size_raised_and_clamped_safely(self):
        self.assertGreaterEqual(sqlt.POOL_SIZE, 12)
        self.assertLessEqual(sqlt.POOL_SIZE, 32)
        self.assertEqual(sqlt._parse_pool_size(None), 12)
        self.assertEqual(sqlt._parse_pool_size(""), 12)
        self.assertEqual(sqlt._parse_pool_size("not-a-number"), 12)
        self.assertEqual(sqlt._parse_pool_size("1"), 4)
        self.assertEqual(sqlt._parse_pool_size("999"), 32)
        self.assertEqual(sqlt._parse_pool_size("16"), 16)

    def test_calendar_catalog_text_updated_from_stale_23_of_165(self):
        # what the Ask is told of the meetings (its catalogue entry): no stale capture count,
        # and whose calendar is captured is read from the coverage view, never assumed
        doc = catalog._dictionary()["meetings"]["about"]
        self.assertNotIn("23 of", doc)
        self.assertNotIn("165", doc)
        self.assertNotIn("all active staff calendars", doc)
        self.assertIn("mail_coverage", doc)
        self.assertIn("no row is not proof of no meeting", doc)
        self.assertNotIn(("meetings", ""), catalog.DOC_UNTIL_TRAIN)


class SqlTokenViewExtractionTests(unittest.TestCase):
    def setUp(self):
        self.known = (
            set(bv.VIEWS)
            | set(sqlt.GENERIC)
            | set(sqlt.COMMS_DERIVED)
            | set(sqlt._SNAPSHOT_VIEWS)
        )

    def test_all_six_previously_missing_views_are_extracted(self):
        cases = [
            ("SELECT * FROM comms_findings WHERE topic = 'delivery'", ["comms_findings"]),
            (
                "SELECT p.*, o.po_number FROM po_events p JOIN purchase_orders o "
                "ON o.handle = p.po_handle",
                ["po_events", "purchase_orders"],
            ),
            ("SELECT * FROM teams_message_files LIMIT 10", ["teams_message_files"]),
            ("SELECT * FROM ar_daily_snapshots WHERE snapshot_date >= '2026-01-01'",
             ["ar_daily_snapshots"]),
            ("SELECT day, sum(created) FROM daily_changes GROUP BY 1", ["daily_changes"]),
            (
                "SELECT * FROM record_links WHERE from_id = ANY("
                "ARRAY(SELECT record_id FROM records WHERE type = 'MCTask'))",
                ["record_links", "records"],
            ),
        ]
        for sql, want in cases:
            with self.subTest(sql=sql):
                self.assertEqual(sqlt._referenced_views(sql, self.known), want)

    def test_aliases_columns_literals_and_functions_do_not_misfire(self):
        self.assertEqual(
            sqlt._referenced_views("SELECT count(*) AS emails FROM customers", self.known),
            ["customers"],
        )
        self.assertEqual(
            sqlt._referenced_views(
                "SELECT e.customers, e.suppliers, e.records, e.attachments "
                "FROM emails e WHERE e.subject <> 'po_events' AND e.sender IS DISTINCT FROM 'records'",
                self.known,
            ),
            ["emails"],
        )
        self.assertEqual(
            sqlt._referenced_views(
                "SELECT extract(day FROM received_at), trim(BOTH ' ' FROM subject) "
                "FROM emails AS customers",
                self.known,
            ),
            ["emails"],
        )
        self.assertEqual(
            sqlt._referenced_views(
                "SELECT coalesce((SELECT count(*) FROM po_events), 0) AS comms_findings "
                "FROM suppliers s, LATERAL unnest(s.party_handles) ph",
                self.known,
            ),
            ["po_events", "suppliers"],
        )
        self.assertEqual(
            sqlt._referenced_views(
                'SELECT * FROM biz_sql."ar_daily_snapshots" s '
                'LEFT JOIN daily_changes d ON d.day = s.snapshot_date, record_links rl',
                self.known,
            ),
            ["ar_daily_snapshots", "daily_changes", "record_links"],
        )

    def test_cte_name_shadowing_excludes_unqualified_cte_but_keeps_schema_qualified(self):
        # Unqualified CTE shadowing ``emails`` must NOT report ``emails`` as read.
        self.assertEqual(
            sqlt._referenced_views(
                "WITH emails AS (SELECT * FROM customers) SELECT * FROM emails",
                self.known,
            ),
            ["customers"],
        )
        # Quoted recursive CTE with column list shadowing ``emails``.
        self.assertEqual(
            sqlt._referenced_views(
                'WITH RECURSIVE "emails"(x) AS ('
                "SELECT 1 UNION ALL SELECT x + 1 FROM emails WHERE x < 3"
                ") SELECT * FROM emails",
                self.known,
            ),
            [],
        )
        # Multiple CTEs (with MATERIALIZED / NOT MATERIALIZED).
        self.assertEqual(
            sqlt._referenced_views(
                "WITH po_events AS MATERIALIZED (SELECT * FROM purchase_orders), "
                "comms_findings(a) AS NOT MATERIALIZED (SELECT 1 FROM po_events) "
                "SELECT * FROM comms_findings JOIN po_events ON true",
                self.known,
            ),
            ["purchase_orders"],
        )
        # Schema-qualified reference inside a CTE is NEVER shadowed!
        self.assertEqual(
            sqlt._referenced_views(
                "WITH emails AS (SELECT * FROM biz_sql.emails) SELECT * FROM emails",
                self.known,
            ),
            ["emails"],
        )
        # Non-recursive CTE reading base table of the same name inside its own body.
        self.assertEqual(
            sqlt._referenced_views(
                "WITH emails AS (SELECT * FROM emails WHERE is_bulk = false) "
                "SELECT * FROM emails",
                self.known,
            ),
            ["emails"],
        )


class AttachmentAndLazyStemmingTests(unittest.TestCase):
    def _make_tool(self, *, full: bool = False):
        base = SimpleNamespace(
            store=SimpleNamespace(conn=SimpleNamespace(postgres=True, dsn="")),
            policy=SimpleNamespace(
                may_read=lambda a, k: True,
                held_markings=lambda a: frozenset(),
            ),
            item_gate=SimpleNamespace(),
            clock=lambda: dt.datetime(2026, 12, 3, tzinfo=dt.timezone.utc),
            _scope=lambda a, t: SimpleNamespace(
                audience_keys=("mail:alice@example.com",),
                marking_sets=("[]",),
                held=frozenset(),
            ),
            _item_allowed=lambda a, h: True,
        )
        tool = sqlt.SqlTool(base)
        tool._full = lambda a: full
        tool._comms_reader = lambda a: (base.store.conn, {"plx.reader_audience": '["mail:alice@example.com"]'})
        return tool

    def test_non_full_staff_runs_attachment_search_and_cursor_pagination(self):
        tool = self._make_tool(full=False)
        self.assertFalse(tool._files_reader("alice"))
        t0 = dt.datetime(2026, 11, 10, 12, 0, tzinfo=dt.timezone.utc)
        att_calls: list[dict] = []

        def fake_attached(conn, settings, guarded, actor, q, who, since, until,
                          room, seen, spare=0, depth=None, after=None):
            att_calls.append({"actor": actor, "after": after, "room": room})
            if depth is not None:
                depth["read"] = True
                depth["more"] = after is None
            return [(
                "emails", "graph-mail://alice/msg-att@v1", "Monthly report",
                "vendor@example.com", t0, "example.com", ["alice@example.com"],
                None, 0, "external", "graph-mail://alice/msg-att@v1#attachment=1",
                "Attachment:graph_mail.attachments:1",
            )]

        def fake_scoped(conn, settings, work, actor):
            if getattr(work, "__name__", "") == "work":
                return ["emails"], None, []
            return None, None, []

        tool._comms_attached = fake_attached
        class FakePG:
            def execute(self, sql, params=None):
                return SimpleNamespace(fetchall=lambda: [], fetchone=lambda: (None,))

        with mock.patch.object(plug, "enabled", return_value=False), \
                mock.patch.object(sqlt, "data_as_of", return_value={"read_from": "standby", "as_of": "2026-12-03T00:00:00+00:00"}), \
                mock.patch("operating.pg.comms_search.served", return_value=(["emails"], {}, False)), \
                mock.patch("operating.pg.comms_search.reads_plan", return_value=(frozenset(), 1)), \
                mock.patch("operating.pg.comms_search.search_sql", return_value="SELECT 1"), \
                mock.patch("operating.pg.rls.dates_views", return_value={}), \
                mock.patch("operating.pg.rls.words_rows", return_value=None):
            tool._comms_scoped = lambda conn, settings, work, actor: work(FakePG())
            res = tool._comms_search({"query": "zzwidget"}, "alice", "biz_sql")
            self.assertEqual(len(att_calls), 1)
            self.assertEqual([d["citation"] for d in res["documents"]],
                             ["graph-mail://alice/msg-att@v1"])
            self.assertEqual(res["documents"][0]["match"],
                             "every word, in an attachment's text")
            # Non-full staff can also continue via a1: cursor!
            cont = [c["cursor"] for c in res["completeness"]["continue"]
                    if c["cursor"].startswith("a1:")]
            self.assertEqual(len(cont), 1)
            page2 = tool._comms_search({"query": "zzwidget", "cursor": cont[0]},
                                       "alice", "biz_sql")
            self.assertEqual(len(att_calls), 2)
            self.assertIsNotNone(att_calls[1]["after"])
            self.assertEqual([d["citation"] for d in page2["documents"]],
                             ["graph-mail://alice/msg-att@v1"])

    def test_comms_attached_fails_closed_when_dm_types_blocks_attachments(self):
        tool = self._make_tool(full=False)
        depth: dict = {}
        with mock.patch("operating.search.document_marks.params",
                        return_value={"dm_ids": "[]", "dm_types": '["Attachment","SharePointFile"]'}):
            rows = tool._comms_attached(
                tool.base.store.conn, {}, "biz_sql", "alice", "'zzwidget'",
                None, None, None, 5, set(), depth=depth,
            )
        self.assertEqual(rows, [])
        self.assertTrue(depth.get("unread"))

    def test_comms_attached_enforces_guarded_attachments_parity(self):
        tool = self._make_tool(full=False)
        t0 = dt.datetime(2026, 11, 10, 12, 0, tzinfo=dt.timezone.utc)
        att_rows = [
            ("emails", "graph-mail://alice/m1@v1", "S1", "v@e.com", t0, "e.com",
             ["alice@example.com"], None, 0, "external", "att-h1", "Attachment:ok"),
            ("emails", "graph-mail://alice/m2@v1", "S2", "v@e.com", t0, "e.com",
             ["alice@example.com"], None, 0, "external", "att-h2", "Attachment:hidden_in_view"),
        ]

        class _EmptyResult:
            def __iter__(self):
                return iter(())

            def fetchall(self):
                return []

            def fetchone(self):
                return (None,)

        class FakePG:
            def execute(self, sql, params=None):
                if "to_regclass" in sql:
                    return SimpleNamespace(fetchone=lambda: (params[0],))
                if "NOT EXISTS" in sql and "biz_sql.attachments" in sql:
                    # Attachment:hidden_in_view exists in biz.attachments but NOT in biz_sql.attachments!
                    return [("Attachment:hidden_in_view",)]
                if "SELECT split_part" in sql:
                    return [("graph-mail://alice/m1@v1",), ("graph-mail://alice/m2@v1",)]
                if "SELECT DISTINCT ON" in sql:
                    return SimpleNamespace(fetchall=lambda: att_rows)
                return _EmptyResult()

        tool._comms_scoped = lambda conn, settings, work, actor: work(FakePG())
        with mock.patch("operating.search.document_marks.params",
                        return_value={"dm_ids": "[]", "dm_types": "[]"}), \
                mock.patch("operating.pg.comms_search.walk_rows", return_value=1), \
                mock.patch("operating.pg.comms_search.listed_sql", return_value="SELECT 0 WHERE false"), \
                mock.patch("operating.pg.comms_search.attachment_blocked_sql", return_value="SELECT 0 WHERE false"):
            got = tool._comms_attached(
                tool.base.store.conn, {}, "biz_sql", "alice", "'zzwidget'",
                None, None, None, 5, set(),
            )
        self.assertEqual([r[1] for r in got], ["graph-mail://alice/m1@v1"])

    def test_lazy_stemming_skipped_when_exact_words_meet_widen_below(self):
        tool = self._make_tool(full=False)
        t0 = dt.datetime(2026, 11, 10, 12, 0, tzinfo=dt.timezone.utc)
        called_names: list[str] = []
        exact_rows = [
            ("emails", f"graph-mail://alice/m{i}@v1", f"Subject {i}",
             "s@example.com", t0 - dt.timedelta(minutes=i), "example.com",
             ["alice@example.com"], None, 0, "external", 1)
            for i in range(sqlt.WIDEN_BELOW)
        ]

        class FakePG:
            def execute(self, sql, params=None):
                if sql == "SELECT 1":
                    return SimpleNamespace(fetchall=lambda: exact_rows)
                return SimpleNamespace(fetchall=lambda: [], fetchone=lambda: ("'zzwidget'",))

        def spy_scoped(conn, settings, work, actor):
            called_names.append(getattr(work, "__name__", ""))
            return work(FakePG())

        tool._comms_scoped = spy_scoped
        tool._comms_attached = lambda *a, **k: []
        with mock.patch.object(plug, "enabled", return_value=False), \
                mock.patch.object(sqlt, "data_as_of", return_value={"read_from": "standby", "as_of": "2026-12-03T00:00:00+00:00"}), \
                mock.patch("operating.pg.comms_search.served", return_value=(["emails"], {}, False)), \
                mock.patch("operating.pg.comms_search.reads_plan", return_value=(frozenset(), 1)), \
                mock.patch("operating.pg.comms_search.search_sql", return_value="SELECT 1"), \
                mock.patch("operating.pg.rls.dates_views", return_value={}), \
                mock.patch("operating.pg.rls.words_rows", return_value=None):
            res = tool._comms_search({"query": "zzwidgets"}, "alice", "biz_sql")
        self.assertEqual(len(res["documents"]), sqlt.WIDEN_BELOW)
        self.assertIn("work", called_names)
        self.assertNotIn("stemmed", called_names)

    def test_semantic_attachment_search_includes_attachment_kind_and_resolves_guarded(self):
        tool = self._make_tool(full=False)
        captured: dict = {}
        with mock.patch.object(plug, "enabled", return_value=True), \
                mock.patch.object(plug, "submit_rank", side_effect=lambda p, a, q, kinds=None: captured.update(kinds=kinds) or "fut"):
            tool._meaning_started("quality spec", "alice", {"graph_mail", "teams"})
        self.assertIn("mail", captured["kinds"])
        self.assertIn("attachment", captured["kinds"])
        self.assertIn("teams", captured["kinds"])

        # Normalize attachment chunk handle with &page=3 for plug._gated item check.
        raw = plug.Ranked([
            {
                "object_id": "Attachment:graph_mail.attachments:1",
                "handle": "graph-mail://alice/m1@v1#attachment=a1&sha256=abc&page=3",
            },
            {
                "object_id": "Attachment:graph_mail.attachments:2",
                "handle": "graph-mail://bob/m2@v1#attachment=a2&sha256=def&page=1",
            },
        ], "hybrid:x")
        norm = tool._normalize_meaning_for_gate(raw)
        self.assertEqual(norm.hits[0]["handle"], "graph-mail://alice/m1@v1")
        self.assertEqual(norm.hits[0]["object_id"], "Attachment:graph_mail.attachments:1")

        # _resolve_attachment_meaning_ids queries guarded.attachments and returns ONLY
        # attachments visible to the reader (alice's attachment resolves; bob's does NOT).
        class FakePG:
            def execute(self, sql, params=None):
                if "to_regclass" in sql:
                    return SimpleNamespace(fetchone=lambda: ("biz_sql.attachments",))
                self.last_sql = sql
                self.last_params = params
                return SimpleNamespace(fetchall=lambda: [
                    ("Attachment:graph_mail.attachments:1", "Email:graph_mail.messages:m1"),
                ])

        pg = FakePG()
        mapped = tool._resolve_attachment_meaning_ids(
            pg, "biz_sql", "biz",
            ["Attachment:graph_mail.attachments:1", "Attachment:graph_mail.attachments:2"],
        )
        self.assertIn("JOIN biz_sql.attachments ga", pg.last_sql)
        self.assertEqual(mapped, {
            "Attachment:graph_mail.attachments:1": "Email:graph_mail.messages:m1",
        })
        self.assertNotIn("Attachment:graph_mail.attachments:2", mapped)


class EverySystemChunksAndSharePointRoutingTests(unittest.TestCase):
    def test_chunk_kinds_and_sql_cover_all_seven_non_erp_kinds(self):
        self.assertEqual(
            set(rs.CHUNK_KINDS),
            {"mc_task", "list_item", "meeting", "record_text", "portal_text", "bc_text", "map_stage"},
        )
        sql = rs.chunk_candidates_sql(since=True, until=True)
        self.assertIn("FROM search.chunks", sql)
        self.assertIn("c.markings = '{}'::text[]", sql)
        self.assertIn("c.tsv @@ plainto_tsquery('english'::regconfig, %(q)s)", sql)
        self.assertIn("c.occurred_at IS NULL OR c.occurred_at >= %(since)s::timestamptz", sql)
        self.assertIn("c.occurred_at IS NULL OR c.occurred_at < (%(until)s::date + 1)::timestamptz", sql)
        self.assertIn("ORDER BY c.occurred_at DESC NULLS LAST, c.object_id", sql)
        self.assertIn("LIMIT %(cap)s", sql)

    def test_chunk_hits_fails_closed_when_withheld_column_missing(self):
        # 6-column row (no withheld column, as from with_withheld=False fallback) MUST fail
        # closed and NEVER emit raw chunk body or chunk title!
        six_col_rows = [
            ("mc://live/tasks/9@v1", "MCTask", "mission_control", "MCTask:mc:9",
             None, "2026-11-15"),
        ]
        meta = {
            "MCTask:mc:9": {
                "kind": "mc_task",
                "title": "SECRET_CHUNK_TITLE",
                "body": "SECRET_CHUNK_BODY calibration note",
            },
        }
        hits = rs.chunk_hits(six_col_rows, meta, ["calibration"])
        self.assertEqual(len(hits), 1)
        self.assertNotIn("SECRET_CHUNK_BODY", hits[0]["snippet"]["untrusted_text"])
        self.assertNotIn("SECRET_CHUNK_TITLE", hits[0]["title"]["untrusted_text"])
        self.assertIn("MCTask in mission_control", hits[0]["snippet"]["untrusted_text"])

    def test_records_chunks_branch3_attachments_uses_parent_email_received_date(self):
        t_mail = dt.datetime(2026, 11, 20, 15, 30, tzinfo=dt.timezone.utc)
        chunk_rows = [
            ("Attachment:graph_mail.attachments:77", "map_stage",
             "graph-mail://alice/m77@v1#attachment=77", "Spec.pdf", None,
             "Calibration tolerance table"),
        ]
        executed_att_sql: list[str] = []

        class FakePG:
            closed = False
            isolation_level = None
            read_only = False
            info = SimpleNamespace(transaction_status=0)

            def transaction(self):
                class _Ctx:
                    def __enter__(self_inner):
                        return self_inner
                    def __exit__(self_inner, *exc):
                        return False
                return _Ctx()

            def execute(self, sql, params=None):
                if "to_regclass('search.chunks')" in sql:
                    return SimpleNamespace(fetchone=lambda: ("search.chunks",))
                if "FROM search.chunks" in sql:
                    return SimpleNamespace(fetchall=lambda: chunk_rows)
                if "to_regclass" in sql:
                    return SimpleNamespace(fetchone=lambda: (params[0],))
                if "FROM pg_class c JOIN pg_namespace" in sql:   # the schema's comms layout
                    return SimpleNamespace(fetchall=lambda: [("email_copies",),
                                                             ("meeting_copies",)])
                # the parent mail by its copy's handle: the per-copy view (``email_copies``)
                if "JOIN biz_sql.email_copies pe" in sql:
                    executed_att_sql.append(sql)
                    return SimpleNamespace(fetchall=lambda: [
                        ("graph-mail://alice/m77@v1#attachment=77", "Spec.pdf",
                         t_mail, "Attachment:graph_mail.attachments:77"),
                    ])
                return SimpleNamespace(fetchall=lambda: [], fetchone=lambda: (None,))

        base = SimpleNamespace(
            store=SimpleNamespace(conn=SimpleNamespace(postgres=True, dsn="")),
            item_gate=None,
            _item_allowed=lambda a, h: True,
        )
        tool = sqlt.SqlTool(base)
        tool._full = lambda a: False
        tool._comms_settings = lambda s, a: {"plx.reader_audience": '["mail:alice"]'}
        tool._comms_scoped = lambda conn, settings, work, actor: work(FakePG())

        class _Lent:
            def __init__(self, conn):
                pass
            def __enter__(self):
                return FakePG()
            def __exit__(self, *exc):
                return False

        with mock.patch.object(sqlt, "_lent", _Lent), \
                mock.patch("operating.search.document_marks.params",
                           return_value={"dm_ids": "[]", "dm_types": "[]"}):
            hits = tool._records_chunks(
                base.store.conn, SimpleNamespace(held=frozenset()), "alice",
                {"q": "calibration", "since": "2026-11-01", "until": "2026-11-30"},
                ["calibration"], {"since": True, "until": True},
                set(), 10, lambda sql, b: [], kinds=rs.CHUNK_KINDS,
            )
        self.assertEqual(len(executed_att_sql), 1)
        self.assertIn("pe.received_date >= %(since)s::date", executed_att_sql[0])
        self.assertIn("pe.received_date <= %(until)s::date", executed_att_sql[0])
        self.assertIn("COALESCE(ga.seen_at, pe.received_at)", executed_att_sql[0])
        self.assertEqual(len(hits), 1)
        self.assertEqual(hits[0]["date"], "2026-11-20T15:30:00Z")

    def test_records_chunks_regating_blocks_unauthorized_rows_and_withheld_snippets(self):
        # Simulate search.chunks returning 3 candidates:
        # 1) mc_task visible in Door with no withheld cols -> snippet quoted from chunk body
        # 2) list_item visible in Door WITH withheld column -> chunk body NEVER quoted!
        # 3) record_text NOT visible in Door -> completely dropped!
        chunk_rows = [
            ("MCTask:mc:1", "mc_task", "mc://live/tasks/1@v1", "Task One", None,
             "Calibration checklist for sensor alpha completed"),
            ("SharePointListItem:sp:2", "list_item", "sharepoint-list://site/list/2@v1",
             "Tracker Row 2", None, "SECRET_WITHHELD_FIELD calibration note"),
            ("PlannerTask:pl:3", "record_text", "planner://plan/task/3@v1",
             "Hidden Task", None, "Restricted calibration task outside actor scope"),
        ]
        # Door's guarded records view returns ONLY #1 (clean) and #2 (withheld=['cost']).
        guarded_records = [
            ("mc://live/tasks/1@v1", "MCTask", "mission_control", "MCTask:mc:1",
             "Task One", "2026-11-15", []),
            ("sharepoint-list://site/list/2@v1", "SharePointListItem", "sharepoint",
             "SharePointListItem:sp:2", "Tracker Row 2", "2026-11-14", ["notes"]),
        ]

        class FakePG:
            closed = False
            isolation_level = None
            read_only = False
            info = SimpleNamespace(transaction_status=0)

            def transaction(self):
                class _Ctx:
                    def __enter__(self_inner):
                        return self_inner
                    def __exit__(self_inner, *exc):
                        return False
                return _Ctx()

            def execute(self, sql, params=None):
                if "to_regclass('search.chunks')" in sql:
                    return SimpleNamespace(fetchone=lambda: ("search.chunks",))
                if "FROM search.chunks" in sql:
                    return SimpleNamespace(fetchall=lambda: chunk_rows)
                return SimpleNamespace(fetchall=lambda: [], fetchone=lambda: (None,))

        base = SimpleNamespace(
            store=SimpleNamespace(conn=SimpleNamespace(postgres=True, dsn="")),
            item_gate=None,
            _item_allowed=lambda a, h: True,
        )
        tool = sqlt.SqlTool(base)
        tool._full = lambda a: False

        read_calls: list[tuple[str, dict]] = []

        def fake_read(sql, params):
            read_calls.append((sql, params))
            return guarded_records

        class _Lent:
            def __init__(self, conn):
                pass
            def __enter__(self):
                return FakePG()
            def __exit__(self, *exc):
                return False

        with mock.patch.object(sqlt, "_lent", _Lent):
            hits = tool._records_chunks(
                base.store.conn, SimpleNamespace(), "alice",
                {"q": "calibration", "since": None, "until": None},
                ["calibration"], {"since": False, "until": False},
                set(), 10, fake_read, kinds=rs.CHUNK_KINDS,
            )

        # Door read used record_id = ANY(%(ids)s::text[])
        self.assertEqual(len(read_calls), 1)
        self.assertIn("record_id = ANY(%(ids)s::text[])", read_calls[0][0])
        # Unauthorized candidate #3 was dropped; #1 and #2 returned.
        self.assertEqual([h["citation"] for h in hits], [
            "mc://live/tasks/1@v1",
            "sharepoint-list://site/list/2@v1",
        ])
        # #1 quotes unmarked chunk body; #2 has withheld column so NEVER leaks chunk body!
        self.assertIn("Calibration checklist", hits[0]["snippet"]["untrusted_text"])
        self.assertNotIn("SECRET_WITHHELD_FIELD", hits[1]["snippet"]["untrusted_text"])
        self.assertIn("SharePointListItem", hits[1]["snippet"]["untrusted_text"])

    def test_sharepoint_source_routing_surfaces_sharepoint_list_items_alongside_files(self):
        rec_calls: list[dict] = []

        def fake_comms(args):
            return {
                "documents": [{
                    "citation": "sharepoint://drive1/file1@v1",
                    "kind": "sharepoint_file",
                    "title": {"untrusted_text": "Warehouse SOP.docx"},
                    "date": "2026-11-10",
                    "snippet": None,
                }],
                "searched": {"sources": ["sharepoint"]},
                "gaps": [],
                "completeness": {"complete": True, "truncated": False, "returned": 1},
            }

        def fake_records(args):
            rec_calls.append(dict(args))
            return {
                "documents": [{
                    "citation": "sharepoint-list://site1/list1/42@v1",
                    "kind": "record",
                    "title": {"untrusted_text": "Warehouse Attendance Row 42"},
                    "date": "2026-11-12",
                    "snippet": {"untrusted_text": "Attendance check-in"},
                    "match": rs.CHUNK_MATCH_LABEL["list_item"],
                }],
                "searched": {"sources": ["sharepoint"]},
                "gaps": [],
                "completeness": {"complete": True, "truncated": False, "returned": 1},
            }

        out = ots_search.run(
            lambda a: {"documents": [], "searched": {"sources": []}, "gaps": [],
                       "completeness": {"complete": True, "truncated": False, "returned": 0}},
            {"query": "warehouse", "sources": ["sharepoint"]},
            call_comms=fake_comms,
            call_records=fake_records,
        )
        self.assertEqual(len(rec_calls), 1)
        self.assertEqual(rec_calls[0].get("chunk_kinds"), ["list_item"])
        self.assertEqual(out["searched"]["sources"], ["sharepoint"])
        self.assertEqual(
            [d["citation"] for d in out["documents"]],
            ["sharepoint-list://site1/list1/42@v1", "sharepoint://drive1/file1@v1"],
        )


if __name__ == "__main__":
    unittest.main()
