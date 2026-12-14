"""Wave 22B tests: every-system search surfacing (attachments for all staff + semantic
attachment resolution, 698k+ non-ERP search.chunks gated through Door, SharePoint list
routing), pool size & lazy stemming, SQL token view extraction for 6 derived/snapshot
views, and updated calendar catalog text.

Purely synthetic fixtures; no hardcoded business names.
"""
from __future__ import annotations

import datetime as dt
import unittest
from contextlib import contextmanager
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

    @contextmanager
    def _empty_word_search(self, tool, pg=None):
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
            tool._comms_scoped = lambda conn, settings, work, actor: work(pg or FakePG())
            yield

    def test_attachment_timeout_can_restart_once_under_the_same_reader(self):
        from operating.pg import comms_search as cs
        tool = self._make_tool()
        args = {"query": "zzwidget", "sources": ["graph_mail"], "since": "2026-08-01"}
        with self._empty_word_search(tool), mock.patch.object(sqlt._ATTACH_POOL, "submit") as job:
            job.return_value.result.side_effect = sqlt.cf.TimeoutError("private")
            out = tool._comms_search(args, "alice", "biz_sql")
            self.assertNotIn("private", str(out))
            self.assertFalse(out["completeness"]["complete"])
            self.assertEqual(out["gaps"][0]["reason"], "attachment_timeout")
            self.assertEqual(out["completeness"]["continue"],
                             [{"sources": ["graph_mail"], "cursor": cs.attach_cursor(None)}])
            retry = {**args, "cursor": out["completeness"]["next_cursor"]}
            # Even a cursor obtained before a restriction must pass today's marks gate.
            with mock.patch.object(tool, "_attachments_blocked_by_marks", return_value=True) as gate:
                with self.assertRaises(sqlt.ToolError) as error:
                    tool._comms_search(retry, "alice", "biz_sql")
                gate.assert_called_once_with("alice")
                self.assertEqual(error.exception.code, "not_ready")
            job.assert_called_once()

    def test_attachment_retry_never_falls_back_to_documents(self):
        from operating.pg import comms_search as cs
        docs = mock.Mock(return_value={"documents": []})
        comms = mock.Mock(return_value={"error": {"code": "not_ready", "message": "private"}})
        args = {"query": "zzwidget", "cursor": cs.attach_cursor(None), "sources": ["graph_mail"]}
        result = ots_search.run(docs, args, call_comms=comms)
        self.assertEqual(result["error"]["code"], "not_ready")
        self.assertNotIn("private", str(result))
        self.assertEqual(ots_search.run(docs, args)["error"]["code"], "invalid_input")
        comms.assert_called_once()
        docs.assert_not_called()

    def test_unavailable_attachment_pass_has_no_retry_or_private_detail(self):
        tool = self._make_tool()
        with self._empty_word_search(tool), mock.patch.object(sqlt._ATTACH_POOL, "submit") as job:
            job.return_value.result.side_effect = RuntimeError("private")
            out = tool._comms_search({"query": "zzwidget"}, "alice", "biz_sql")
            self.assertNotIn("private", str(out))
            self.assertNotIn("timed out", str(out))
            self.assertFalse(out["completeness"]["complete"])
            self.assertIsNone(out["completeness"]["next_cursor"])
            self.assertEqual(out["gaps"][0]["reason"], "attachment_unread")
            self.assertNotIn("coverage", ots_search.with_coverage(out, {}))

    def test_attachment_statement_timeout_is_retryable_but_denial_is_not(self):
        tool = self._make_tool()
        for code in ("timeout", "query_timeout", "not_readable"):
            depth = {}
            with self.subTest(code=code), mock.patch.object(
                    tool, "_attachments_blocked_by_marks", return_value=False), mock.patch.object(
                        tool, "_comms_scoped", side_effect=sqlt.ToolError(code, "private")):
                self.assertEqual(tool._comms_attached(
                    tool.base.store.conn, {}, "biz_sql", "alice", "'zzwidget'",
                    None, None, None, 5, set(), depth=depth), [])
                self.assertEqual(depth, {"unread": True, "timed_out": code != "not_readable"})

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

        tool._comms_attached = fake_attached
        with self._empty_word_search(tool):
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

            # An interrupted walk can already have returned visible rows. Resume
            # after the last one shown instead of restarting from the beginning.
            def interrupted(*args):
                rows = fake_attached(*args)
                args[-1].update(unread=True, timed_out=True, more=False)
                return rows

            tool._comms_attached = interrupted
            partial = tool._comms_search({"query": "zzwidget"}, "alice", "biz_sql")
            self.assertEqual(partial["documents"], res["documents"])
            self.assertEqual(partial["completeness"]["next_cursor"], cont[0])
            self.assertEqual(partial["gaps"][0]["reason"], "attachment_timeout")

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
                if "FROM biz.attachments" in sql:
                    # both attachments are in biz.attachments ...
                    return SimpleNamespace(fetchall=lambda: [
                        ("Attachment:ok", "att-row-ok"),
                        ("Attachment:hidden_in_view", "att-row-hidden")])
                if "FROM biz_sql.attachments" in sql:
                    # ... but the reader's guarded view shows only the first by its handle
                    return [(h,) for h in params["hs"] if h == "att-row-ok"]
                if "SELECT split_part" in sql:
                    return [("graph-mail://alice/m1@v1",), ("graph-mail://alice/m2@v1",)]
                if "SELECT DISTINCT ON" in sql:
                    return SimpleNamespace(fetchall=lambda: att_rows)
                return _EmptyResult()

        tool._comms_scoped = lambda conn, settings, work, actor: work(FakePG())
        with mock.patch("operating.search.document_marks.params",
                        return_value={"dm_ids": "[]", "dm_types": "[]"}), \
                mock.patch("operating.pg.comms_search.attach_walks", return_value=False), \
                mock.patch("operating.pg.comms_search.listed_sql", return_value="SELECT 0 WHERE false"), \
                mock.patch("operating.pg.comms_search.attachment_blocked_sql", return_value="SELECT 0 WHERE false"):
            got = tool._comms_attached(
                tool.base.store.conn, {}, "biz_sql", "alice", "'zzwidget'",
                None, None, None, 5, set(),
            )
        self.assertEqual([r[1] for r in got], ["graph-mail://alice/m1@v1"])

    def test_attachment_sibling_visibility_before_parent_deduplication(self):
        from operating.pg import comms_search as cs

        tool = self._make_tool()
        t0 = dt.datetime(2026, 11, 10, 12, 0, tzinfo=dt.timezone.utc)
        parents = [f"graph-mail://alice/m{i}@v1" for i in range(6)]

        def row(i, file):
            version = f"{parents[i]}#attachment={file}&sha256=" + "a" * 64
            return ("emails", parents[i], "title", "vendor@example.com",
                    t0 - dt.timedelta(minutes=i), "example.com", [], b"", 0, "external",
                    version, f"Attachment:{i}:{file}")

        first = [row(i, "a") for i in range(6)]
        # First and last mail have ordinary hits. Mail 1 has two denied files,
        # a stale version, then two visible files. Mail 2 has no visible file.
        # Mail 3 was listed, mail 4 already seen. Neither should be retried.
        matches = [*first, row(1, "b"), row(1, "c"), row(1, "d"), row(1, "e"),
                   row(2, "b"), row(3, "b"), row(4, "b")]
        hidden = {first[i][-2] for i in range(1, 5)} | {row(2, "b")[-2]}
        stale = row(1, "c")[-2]
        selected = [first[0], row(1, "d"), first[5]]

        floors, scans = [], []
        class FakePG:
            def execute(self, sql, params=None):
                if "to_regclass" in sql:
                    return SimpleNamespace(fetchone=lambda: (params[0],))
                if "FROM biz.attachments" in sql:
                    return SimpleNamespace(fetchall=lambda: [
                        (oid, version if version != stale else version[:-1] + "b")
                        for *_, version, oid in matches if oid in params["ids"]])
                if "FROM biz_sql.attachments" in sql:
                    return [(h,) for h in params["hs"] if h not in hidden]
                if sql == "listed":
                    return [(parents[3],)]
                if sql == "blocked":
                    return [(row(1, "b")[-1],)]
                if "SELECT split_part" in sql and "sibling_mails" not in params:
                    scans.append(True)
                    return [(h,) for h in parents]
                if params and "sibling_mails" in params:
                    retry = params["sibling_mails"]
                    retried.extend(retry)
                    return SimpleNamespace(fetchall=lambda: sorted(
                        (r for r in matches if r[1] in retry), key=lambda r: r[-2]))
                if params and "k" in params:
                    older = [r for r in first if "c_at" not in params or
                             (r[4], r[1]) < (params["c_at"], params["c_h"])]
                    if sql == "floor":
                        floors.append(params.get("c_h"))
                        batch = older[:params["walk"]]
                        floor = (batch[-1][4], batch[-1][1], len(batch)) if batch else None
                        return SimpleNamespace(fetchone=lambda: floor)
                    if "f_at" in params:
                        older = [r for r in older if
                                 (r[4], r[1]) >= (params["f_at"], params["f_h"])]
                    return SimpleNamespace(fetchall=lambda: older[:params["k"]])
                return None

        tool._comms_scoped = lambda conn, settings, work, actor: work(FakePG())
        for common in (False, True):
            retried, depth = [], {}
            with (self.subTest(common=common),
                  mock.patch.object(tool, "_attachments_blocked_by_marks", return_value=False),
                  mock.patch.object(cs, "attach_walks", return_value=common),
                  mock.patch.object(cs, "attachment_dates", return_value=None),
                  mock.patch.object(cs, "attachment_floor_sql", return_value="floor"),
                  mock.patch.object(cs, "listed_sql", return_value="listed"),
                  mock.patch.object(cs, "attachment_blocked_sql", return_value="blocked")):
                got = tool._comms_attached(
                    tool.base.store.conn, {}, "biz_sql", "alice", "'zzwidget'",
                    None, None, None, 5, {parents[4]}, depth=depth)
                self.assertCountEqual(retried, parents[1:3])
                self.assertEqual(got, selected)
                self.assertEqual(depth["verified_attachments"], {(r[-1], r[-2]) for r in selected})
                self.assertFalse(depth.get("more"))
                self.assertFalse(depth.get("unread"))

                # Break immediately before the denied first file. The replacement
                # advances by its parent, even when finding the next hit takes
                # another batch. No proof from that lookahead belongs on this page.
                after = None
                for index, expected in enumerate(selected):
                    page = {}
                    rows = tool._comms_attached(
                        tool.base.store.conn, {}, "biz_sql", "alice", "'zzwidget'",
                        None, None, None, 1, {parents[4]}, depth=page, after=after)
                    self.assertEqual(rows, [expected])
                    self.assertEqual(page["verified_attachments"], {(expected[-1], expected[-2])})
                    self.assertEqual(bool(page.get("more")), index < len(selected) - 1)
                    self.assertFalse(page.get("unread"))
                    after = cs.read_attach_cursor(cs.attach_cursor(rows[0]))
                    self.assertEqual(after, (expected[4], expected[1]))

                if common:
                    with (mock.patch.object(cs, "ATTACH_BATCH", 2),
                          mock.patch.object(cs, "ATTACH_WALK_BATCHES", 2)):
                        # Only two hits in the first batch, much less than the
                        # speculative fetch size. The sibling supplies the lookahead.
                        floors.clear()
                        scans.clear()
                        page = {}
                        got = tool._comms_attached(
                            tool.base.store.conn, {}, "biz_sql", "alice", "'zzwidget'",
                            None, None, None, 1, {parents[4]}, spare=20, depth=page)
                        self.assertEqual(got, selected[:1])
                        self.assertTrue(page["more"])
                        self.assertEqual(floors, [None])
                        self.assertFalse(scans)
                        self.assertEqual(page["verified_attachments"], {(first[0][-1], first[0][-2])})

                        # Exactly a full visible page needs another readable hit.
                        # The next batch is denied/listed. The index tail must
                        # start at its floor and find the last readable mail.
                        floors.clear()
                        page = {}
                        got = tool._comms_attached(
                            tool.base.store.conn, {}, "biz_sql", "alice", "'zzwidget'",
                            None, None, None, 2, {parents[4]}, spare=20, depth=page)
                        self.assertEqual(got, selected[:2])
                        self.assertTrue(page["more"])
                        self.assertEqual(floors, [None, parents[1]])
                        self.assertEqual(scans, [True])
                        self.assertEqual(page["verified_attachments"],
                                         {(r[-1], r[-2]) for r in selected[:2]})

                # The first object is visible but only at a different version.
                # The next verified file must still win, including on continuation.
                with self.subTest(stale_first=True):
                    original = first[1]
                    first[1] = row(1, "c")
                    try:
                        for after in (None, (first[0][4], first[0][1])):
                            page = {}
                            got = tool._comms_attached(
                                tool.base.store.conn, {}, "biz_sql", "alice", "'zzwidget'",
                                None, None, None, 2, {parents[4]}, depth=page, after=after)
                            expected = selected[:2] if after is None else selected[1:]
                            self.assertEqual(got, expected)
                            self.assertEqual(page["verified_attachments"],
                                             {(r[-1], r[-2]) for r in expected})
                            self.assertFalse(page.get("stale_attachments"))
                            self.assertEqual(bool(page.get("more")), after is None)
                    finally:
                        first[1] = original

    def test_verified_attachment_origin_on_first_and_continued_mail_only(self):
        import zlib
        from operating import model_view, open_refs
        from operating.pg import comms_search as cs

        tool = self._make_tool()
        t0 = dt.datetime(2026, 11, 10, 12, 0, tzinfo=dt.timezone.utc)
        mailbox = "00000000-0000-4000-8000-000000000001"
        parents = [f"graph-mail://{mailbox}/m{i}@v1" for i in range(6)]
        versions = [f"{h}#attachment=file{i}&sha256=" + "a" * 64 for i, h in enumerate(parents)]
        ids = [f"Attachment:graph_mail.attachments:{i}" for i in range(len(parents))]
        rows = [
            ("emails", h, "title", "vendor@example.com", t0 - dt.timedelta(minutes=i),
             "example.com", ["alice@example.com"], zlib.compress(b"zzwidget " * 150),
             0, "external", versions[i], ids[i])
            for i, h in enumerate(parents)]
        # Visible, denied, visible, stale index, handle belonging to a different
        # object, and an already listed message. The other object's handle is
        # visible on purpose, so independent ID and handle checks would leak it.
        present = list(zip(ids, versions))
        present[3] = (ids[3], versions[3][:-1] + "b")
        present[4] = (ids[4], versions[4][:-1] + "b")
        present.append((ids[5], versions[4]))

        class FakePG:
            def execute(self, sql, params=None):
                if "to_regclass" in sql:
                    return SimpleNamespace(fetchone=lambda: (params[0],))
                if "FROM biz.attachments" in sql:
                    return SimpleNamespace(fetchall=lambda: present)
                if "FROM biz_sql.attachments" in sql:
                    return [(h,) for h in params["hs"] if h != versions[1]]
                if sql == "listed":
                    return [(parents[5],)]
                if sql == "blocked":
                    return []
                if "SELECT split_part" in sql:
                    return [(h,) for h in parents]
                if "SELECT DISTINCT ON" in sql:
                    return SimpleNamespace(fetchall=lambda: [
                        r for r in rows if "c_at" not in params or r[4] < params["c_at"]])
                return SimpleNamespace(fetchall=lambda: [], fetchone=lambda: (None,))

        args = {"query": "zzwidget", "sources": ["graph_mail"]}
        with (self._empty_word_search(tool, FakePG()),
              mock.patch.object(sqlt, "ATTACH_EXTRA", 1),
              mock.patch.object(tool, "_attachments_blocked_by_marks", return_value=False),
              mock.patch.object(cs, "attach_walks", return_value=False),
              mock.patch.object(cs, "listed_sql", return_value="listed"),
              mock.patch.object(cs, "attachment_blocked_sql", return_value="blocked")):
            first = tool._comms_search(args, "alice", "biz_sql")
            cursor = first["completeness"]["next_cursor"]
            self.assertEqual(cursor, cs.attach_cursor(rows[0]))
            later = tool._comms_search({**args, "cursor": cursor}, "alice", "biz_sql")

        self.assertEqual([d["citation"] for d in first["documents"]], [parents[0]])
        self.assertEqual([d["citation"] for d in later["documents"]], parents[2:5])
        self.assertTrue(later["completeness"]["complete"])
        mv = model_view.ModelView()
        for page, i in ((first, 0), (later, 2)):
            hit = page["documents"][0]
            self.assertEqual(hit["title"]["origin"]["citation"], parents[i])
            self.assertEqual(hit["snippet"]["origin"]["citation"], versions[i])
            result = open_refs.Refs().search(ots_search.compact(page))
            shown = mv.value("plx.search", result)["documents"][0]
            self.assertEqual(shown["citation"], parents[i])
            self.assertEqual(shown["snippet"]["origin"]["citation"], versions[i])
        for i in (1, 3, 4, 5):
            self.assertNotIn(versions[i], str((first, later)))
        # A visible object at another version is only a mail lead. Never
        # attribute the stale attachment's text to that email as a fallback.
        for stale_hit in later["documents"][1:]:
            self.assertIsNone(stale_hit["snippet"])
            self.assertIn("version differs", stale_hit["match"])
        # Neither ordinary hits nor alternate result shapes may infer an origin.
        plain = cs.hits(rows[:1], words=[], party_=None)[0]
        self.assertEqual(plain["snippet"]["origin"]["citation"], parents[0])
        unverified = cs.attachment_hits(rows[:1], words=[], party_=None, depth={})[0]
        self.assertNotIn(versions[0], str(unverified))
        for version, oid in ((versions[2], ids[2]), ("malformed", ids[0]), (1, 2),
                             (versions[0] + "&attachment=another", ids[0])):
            other = (*rows[0][:10], version, oid)
            hit = cs.attachment_hits([other], words=[], party_=None,
                                     depth={"verified_attachments": {(oid, version)}})[0]
            self.assertEqual(hit["snippet"]["origin"]["citation"], parents[0])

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
        self.assertIn("JOIN LATERAL (SELECT handle FROM biz_sql.attachments "
                      "WHERE handle = ba.handle OFFSET 0) ga ON TRUE", pg.last_sql)
        self.assertEqual(mapped, {
            "Attachment:graph_mail.attachments:1": "Email:graph_mail.messages:m1",
        })
        self.assertNotIn("Attachment:graph_mail.attachments:2", mapped)

    def test_attachment_lookup_matches_guarded_join_for_mixed_candidates(self):
        import psycopg
        from operating.tests import pg_testdb

        name, dsn = pg_testdb.create_db()
        self.addCleanup(pg_testdb.drop_db, name)
        resolve = self._make_tool(full=False)._resolve_attachment_meaning_ids
        ids = ["Attachment:a", "Attachment:hidden", "Attachment:b", "Attachment:absent", "Attachment:a"]
        with psycopg.connect(dsn) as pg:
            pg.execute("CREATE SCHEMA biz")
            pg.execute("CREATE SCHEMA guarded")
            pg.execute("CREATE TABLE biz.attachments (handle text PRIMARY KEY, object_ids text[], visible boolean)")
            pg.execute("CREATE TABLE biz.emails (handle text PRIMARY KEY, object_ids text[])")
            pg.execute("""INSERT INTO biz.emails VALUES
                ('m1', ARRAY['Email:one']), ('m2', ARRAY['Email:two']), ('m3', ARRAY['Email:three'])""")
            pg.execute("""INSERT INTO biz.attachments VALUES
                ('m1#attachment=a', ARRAY['Attachment:a'], true),
                ('m2#attachment=b', ARRAY['Attachment:b'], true),
                ('m3#attachment=h', ARRAY['Attachment:hidden'], false),
                ('m3#attachment=c', ARRAY['Attachment:other'], true)""")
            self.assertEqual(resolve(pg, "guarded", "biz", ids), {})
            pg.execute("""CREATE VIEW guarded.attachments WITH (security_barrier=true) AS
                SELECT handle FROM biz.attachments WHERE visible""")
            original = pg.execute("""SELECT ba.object_ids[1], be.object_ids[1]
                FROM biz.attachments ba JOIN guarded.attachments ga ON ga.handle = ba.handle
                JOIN biz.emails be ON be.handle = split_part(ga.handle, '#attachment=', 1)
                WHERE ba.object_ids[1] = ANY(%s::text[])""", (ids,)).fetchall()
            expected = {"Attachment:a": "Email:one", "Attachment:b": "Email:two"}
            self.assertEqual(dict(original), expected)
            self.assertEqual(resolve(pg, "guarded", "biz", ids), expected)
            self.assertEqual(resolve(pg, "guarded", "biz", ["Attachment:hidden", "Attachment:absent"]), {})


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
