"""Wave 31B regression tests (strictly synthetic fixtures, zero live network/DB mutation):

1. Pillar 1: ``case_console.employee_resolver`` wires ``EntraDirectoryProvider`` when
   ``entra_directory=True`` (and ``operating.host.console_arguments`` emits ``--entra-directory``),
   resolving ``staff:quality`` for an L2/STAFF employee with Entra ``department="QA/QC"``,
   failing closed on directory outage, and staying backward-compatible when disabled.
2. Pillar 2: ``operating.pg.schema_check.check`` supports both ``chunks`` mode (requires
   legacy chunk vector HNSW indexes) and ``narrow`` mode (allows dropping legacy indexes and
   checks ``search.chunk_vectors`` partition HNSW indexes).
3. Pillar 3:
   - ``_pg_suggest`` never promotes a cross-referenced secondary alias on an unrelated PO
     (``PO-4673`` matching ``PO4648``) to ``match="exact"``, and ranks prefix searches like
     ``OR1000`` newest/open-first.
   - ``receivables_to_chase`` guarantees ``0 <= overdue_over_60 <= overdue`` (overdue open
     invoices only, a customer's unapplied receipts and credits on a line of their own).
   - Customer ``Last invoices`` links ``order_number`` directly to ``/order?kind=sales_order&h=...``
     via ``order_handle`` even for closed invoiced orders.
4. Auto-naming Ask sidebar chats (``operator_api.work_log``):
   - ``_clean_chat_title`` preserves proper nouns and strips dangling prepositions.
   - Background Haiku auto-titler (mocked subprocess) titles unnamed chats on Turn 1,
     never overwrites a manually renamed chat (``named=True``), and fails silently on error.
5. Numeric verification tracer (``operator_api.ask_refs``):
   - Brand/product numerals (``Sage 300``, ``Microsoft 365``, ``Office 365``,
     ``Dynamics 365``, ``M365``, ``ISO 9001``) never trigger false untraced-figure alarms.
   - Exact overall & per-currency column sums of tabular tool results are recognized as
     grounded while fabricated numbers are still caught.
"""
from __future__ import annotations

import datetime as dt
from decimal import Decimal
import json
import os
from pathlib import Path
import subprocess
import tempfile
import threading
from types import SimpleNamespace
import unittest
from unittest import mock

from operating import employee_permissions as ep
from operating.employee_permissions_entra import EntraDirectoryProvider
from operating.pg import chunk_vectors, schema_check
from operator_api import ask_refs, insights as ins, page_sql, suggest as sg, work_log as wl
from operator_api.backend_serving import ServingMixin
from operator_api.workspace import case_console


# --------------------------------------------------------------------------- Pillar 1

class Pillar1EntraDirectoryWebResolverTests(unittest.TestCase):
    def _write_policy_and_snapshot(self, root: Path, oid: str) -> tuple[Path, Path]:
        now_iso = dt.datetime.now(dt.timezone.utc).isoformat()
        tid = "11111111-1111-4111-8111-111111111111"
        policy_path = root / "employee-policy.json"
        policy_path.write_text(json.dumps({
            "schema": "plx-employee-permission-policy/v1",
            "tenant": "plx",
            "entra_tenant_id": tid,
            "clearance_by_access_level": {
                "L1": "internal", "L2": "internal", "L3": "confidential",
                "L4": "confidential", "L5": "restricted",
            },
            "principals": {
                "staff:operations": {"portal_roles": ["STAFF"]},
                "staff:quality": {
                    "portal_roles": ["STAFF"],
                    "entra_departments": ["QA/QC"],
                },
            },
            "service_principal_object_ids": [],
        }), encoding="utf-8")
        snap_path = root / "portal-access.json"
        snap_path.write_text(json.dumps({
            "schema": "plx-portal-access-snapshot/v1",
            "source": "portal:test",
            "read_at": now_iso,
            "users": [{
                "id": "cmuserqc00001",
                "email": "qc.tech@petra.example",
                "entraTenantId": tid,
                "entraObjectId": oid,
                "role": "STAFF",
                "accessLevel": "L2",
                "isActive": True,
                "departmentIds": [],
                "accessScopes": [],
                "policyDenies": [],
            }],
        }), encoding="utf-8")
        return policy_path, snap_path

    def test_l2_staff_with_qa_qc_department_resolves_staff_quality_and_fails_closed_on_outage(self) -> None:
        from integrations.graph_directory import GraphDirectoryReader

        tid = "11111111-1111-4111-8111-111111111111"
        oid = "22222222-2222-4222-8222-222222222222"
        principal = ep.EmployeePrincipal(
            tenant_id=tid,
            object_id=oid,
        )
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            policy_path, snap_path = self._write_policy_and_snapshot(root, oid)

            # 1. Backward-compatible default (entra_directory=False): no directory attached,
            #    so department-gated staff:quality stays withheld (fail closed).
            plain = case_console.employee_resolver(policy_path, snap_path, root)
            dec_plain = plain.resolve(principal)
            self.assertIsNotNone(dec_plain.actor)
            self.assertIn("staff:operations", dec_plain.actor.principals)
            self.assertNotIn("staff:quality", dec_plain.actor.principals)

            # 2. With entra_directory=True and Graph credentials in env:
            #    EntraDirectoryProvider resolves department="QA/QC" -> staff:quality granted!
            ok_read = ep.EntraDirectoryRead(
                status="read",
                object_id=oid,
                group_ids=frozenset(),
                group_basis=ep.GROUP_BASIS_TRANSITIVE,
                department="QA/QC",
                user_principal_name="qc.tech@petra.example",
                mail="qc.tech@petra.example",
                source=f"graph:directory/users/{oid}",
                read_at=dt.datetime.now(dt.timezone.utc).isoformat(),
            )
            fake_reader = mock.MagicMock(spec=GraphDirectoryReader)
            fake_reader.read.return_value = ok_read
            with mock.patch("integrations.graph_read.build_graph", return_value=(object(), object())), \
                    mock.patch("integrations.graph_directory.GraphDirectoryReader", return_value=fake_reader):
                wired = case_console.employee_resolver(
                    policy_path, snap_path, root, entra_directory=True,
                    environ={"GRAPH_TENANT_ID": "t", "GRAPH_CLIENT_ID": "c", "GRAPH_CLIENT_SECRET": "s"},
                )
            self.assertIsInstance(wired._directory, EntraDirectoryProvider)
            dec_qc = wired.resolve(principal)
            self.assertIsNotNone(dec_qc.actor)
            self.assertIn("staff:operations", dec_qc.actor.principals)
            self.assertIn("staff:quality", dec_qc.actor.principals)

            # 3. Directory outage fails closed (denies whole entitlement with entra_directory:*).
            outage_read = ep.EntraDirectoryRead(
                status="unavailable",
                object_id=oid,
                reason="unreadable:http_503",
                read_at=dt.datetime.now(dt.timezone.utc).isoformat(),
            )
            fake_down = mock.MagicMock(spec=GraphDirectoryReader)
            fake_down.read.return_value = outage_read
            with mock.patch("integrations.graph_read.build_graph", return_value=(object(), object())), \
                    mock.patch("integrations.graph_directory.GraphDirectoryReader", return_value=fake_down):
                down_res = case_console.employee_resolver(
                    policy_path, snap_path, root, entra_directory=True,
                    environ={"GRAPH_TENANT_ID": "t", "GRAPH_CLIENT_ID": "c", "GRAPH_CLIENT_SECRET": "s"},
                )
            dec_down = down_res.resolve(principal)
            self.assertIsNone(dec_down.actor)
            self.assertTrue(dec_down.rights_unresolved)
            self.assertIn("entra_directory:", str(dec_down.denied_reason or ""))

            # 4. host.console_arguments emits --entra-directory iff config.entra_directory is True.
            from operating import host as host_mod
            fake_host = SimpleNamespace(
                state_dir=root,
                config=SimpleNamespace(
                    employee_policy=policy_path,
                    mirror_audience=root / "mirror.json",
                    portal_access=snap_path,
                    portal_access_max_age_hours=None,
                    entra_directory=True,
                    sources={},
                    freshness_hours={},
                    interval_seconds=3600,
                    live_audience=None,
                ),
            )
            with mock.patch.object(host_mod, "_serves_projection", return_value=False), \
                    mock.patch.object(host_mod, "_freshness_arguments", return_value=[]), \
                    mock.patch.object(host_mod, "_live_arguments", return_value=[]):
                argv_on = host_mod.console_arguments(fake_host, 0)
                fake_host.config.entra_directory = False
                argv_off = host_mod.console_arguments(fake_host, 0)
            self.assertIn("--entra-directory", argv_on)
            self.assertNotIn("--entra-directory", argv_off)

    def test_batch_runner_console_args_make_the_directory_optional(self) -> None:
        """A Spark plan runner holds no Graph credentials: its console arguments carry
        --directory-optional, so it starts (directory absent, gated principals withheld)."""
        from operator_api import plan_batch
        with mock.patch("operator_api.cli.console_argv", return_value=["--entra-directory"]):
            argv = plan_batch.console_args("/nonexistent/host.json", "postgresql:///x")
        self.assertIn("--directory-optional", argv)

    def test_entra_directory_missing_credentials_fails_closed_unless_not_required(self) -> None:
        oid = "22222222-2222-4222-8222-222222222222"
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            policy_path, snap_path = self._write_policy_and_snapshot(root, oid)
            with self.assertRaisesRegex(ValueError, "entra_directory_credentials_unavailable"):
                case_console.employee_resolver(
                    policy_path, snap_path, root, entra_directory=True, environ={},
                )
            opt = case_console.employee_resolver(
                policy_path, snap_path, root, entra_directory=True,
                require_directory=False, environ={},
            )
            self.assertIsNone(opt._directory)


# --------------------------------------------------------------------------- Pillar 2

class Pillar2NarrowModeSchemaCheckTests(unittest.TestCase):
    def _fake_conn(self, *, mode: str, drop_legacy: bool, parts: dict[str, str],
                   part_hnsw: set[str]):
        dim = 1024
        col_rows = []
        for table, cols in schema_check.CONTRACT_COLUMNS.items():
            for col, (typ, notnull) in cols.items():
                real_typ = f"halfvec({dim})" if typ == schema_check.DIM else typ
                gen = "s" if (table == "chunks" and col == "tsv") else ""
                col_rows.append((table, col, real_typ, notnull, gen))
        col_rows.append(("embedding_config", "model", "text", True, ""))

        idx_rows = []
        for name, (tbl, am, mentions) in schema_check.CONTRACT_INDEXES.items():
            if drop_legacy and name in schema_check.LEGACY_CHUNK_VECTOR_INDEXES:
                continue
            idx_rows.append((name, tbl, am, f"CREATE INDEX {name} ON search.{tbl} USING {am} ({mentions})"))
        for _kind, part_tbl in parts.items():
            idx_rows.append((f"{part_tbl}_pkey", part_tbl, "btree",
                             f"CREATE UNIQUE INDEX {part_tbl}_pkey ON search.{part_tbl} (kind, content_sha, embed_model)"))
            if part_tbl in part_hnsw:
                idx_rows.append((f"{part_tbl}_hnsw", part_tbl, "hnsw",
                                 f"CREATE INDEX {part_tbl}_hnsw ON search.{part_tbl} USING hnsw (embedding halfvec_cosine_ops)"))

        trig_rows = [(t,) for t in schema_check.CONTRACT_TRIGGERS]
        part_rows = [(tbl, f"FOR VALUES IN ('{k}')") for k, tbl in parts.items()]

        class _Cur:
            def __init__(self, rows):
                self._rows = rows

            def __iter__(self):
                return iter(self._rows)

            def fetchall(self):
                return list(self._rows)

            def fetchone(self):
                return self._rows[0] if self._rows else None

        class _Conn:
            info = SimpleNamespace(host="test", port=5432, dbname=f"db_{mode}_{drop_legacy}")

            def execute(self, sql, params=None):
                s = " ".join(sql.split())
                if "FROM pg_attribute" in s:
                    return _Cur(col_rows)
                if "to_regclass('search.vector_mode')" in s:
                    return _Cur([(True,)])
                if "FROM search.vector_mode" in s:
                    return _Cur([(mode,)])
                if "FROM pg_index" in s:
                    return _Cur(idx_rows)
                if "to_regclass('search.chunk_vectors')" in s:
                    return _Cur([("search.chunk_vectors",)])
                if "FROM pg_inherits" in s:
                    return _Cur(part_rows)
                if "FROM pg_trigger" in s:
                    return _Cur(trig_rows)
                if "to_regclass('search.write_generation')" in s:
                    return _Cur([("search.write_generation",)])
                if "FROM search.embedding_config" in s:
                    return _Cur([("BAAI/bge-m3", dim)])
                raise AssertionError(f"unexpected SQL: {s}")

        return _Conn()

    def test_chunks_mode_requires_legacy_vector_indexes(self) -> None:
        chunk_vectors.clear_cache()
        ok_conn = self._fake_conn(mode="chunks", drop_legacy=False, parts={}, part_hnsw=set())
        self.assertEqual(schema_check.check(ok_conn, model="BAAI/bge-m3"), [])

        bad_conn = self._fake_conn(mode="chunks", drop_legacy=True, parts={}, part_hnsw=set())
        probs = schema_check.check(bad_conn, model="BAAI/bge-m3")
        self.assertIn("index_missing:search.chunks_embedding_hnsw", probs)
        self.assertIn("index_missing:search.chunks_embedding_bq_hnsw", probs)

    def test_narrow_mode_allows_dropping_legacy_indexes_and_checks_partition_hnsw(self) -> None:
        chunk_vectors.clear_cache()
        parts = {"email": "chunk_vectors_k_email", "file": "chunk_vectors_k_file"}
        ok_narrow = self._fake_conn(
            mode="narrow", drop_legacy=True, parts=parts,
            part_hnsw={"chunk_vectors_k_email", "chunk_vectors_k_file"},
        )
        self.assertEqual(schema_check.check(ok_narrow, model="BAAI/bge-m3"), [])

        missing_part_idx = self._fake_conn(
            mode="narrow", drop_legacy=True, parts=parts,
            part_hnsw={"chunk_vectors_k_email"},
        )
        probs = schema_check.check(missing_part_idx, model="BAAI/bge-m3")
        self.assertEqual(probs, ["index_missing:search.chunk_vectors_k_file_hnsw"])

        no_parts = self._fake_conn(mode="narrow", drop_legacy=True, parts={}, part_hnsw=set())
        self.assertIn("chunk_vectors_partitions_missing:search.chunk_vectors",
                      schema_check.check(no_parts, model="BAAI/bge-m3"))


# --------------------------------------------------------------------------- Pillar 3

class Pillar3SuggestOverdueAndLinksTests(unittest.TestCase):
    def test_pg_suggest_never_marks_cross_referenced_po_as_exact(self) -> None:
        class _Cur:
            def __init__(self, rows):
                self._rows = rows

            def fetchone(self):
                return self._rows[0] if self._rows else None

            def fetchall(self):
                return self._rows

        class _Conn:
            def execute(self, sql, params=None):
                if "NOT EXISTS" in sql:
                    return _Cur([(False,)])
                if "SET pg_trgm" in sql:
                    return _Cursor([]) if False else _Cur([])
                if "FROM search.entities e WHERE" in sql and "e.alias &&" in sql and "ptypes" not in (params or {}):
                    # Stage 1: PO-4673 carries PO4648 only as a secondary alias!
                    return _Cur([
                        ('PurchaseOrder:portal.app_purchase_order:{"id":"4673"}', "purchase_order",
                         "PO-4673", ["PO-4673", "PO4648"], "portal:po",
                         False, True, False, False, 1.0),
                    ])
                return _Cur([])

            def __enter__(self):
                return self

            def __exit__(self, *args):
                return False

        class _Pool:
            def connection(self):
                return _Conn()

        class _Scope:
            empty = False

            def clause(self, alias):
                return f"{alias}.audience_key = %(aud)s"

            def params(self, **kw):
                return {"aud": "portal:po", **kw}

        class _Backend(ServingMixin):
            def pg(self):
                return _Pool()

            def _scope(self, conn, reader):
                return _Scope()

            def _same_record_pairs(self, reader, ids):
                return set()

        # exact_only=False: PO-4673 is NOT labeled match="exact"!
        out = _Backend()._pg_suggest(object(), "PO4648", 8, exact_only=False)
        self.assertEqual(len(out), 1)
        self.assertEqual(out[0].label, "PO-4673")
        self.assertNotEqual(out[0].match, "exact")

        # exact_only=True: unrelated cross-referenced PO-4673 is NOT returned at all!
        out_exact = _Backend()._pg_suggest(object(), "PO4648", 8, exact_only=True)
        self.assertEqual(out_exact, [])

        # Primary ID check itself works for true matches and rejects mismatched PO numbers
        self.assertTrue(sg.primary_id_matches("purchase_order", "PO-4648", "PO4648"))
        self.assertTrue(sg.primary_id_matches("purchase_order", "PO-4648", "4648"))
        self.assertTrue(sg.primary_id_matches("purchase_order", "PO-004837", "PO4837"))
        self.assertTrue(sg.primary_id_matches("purchase_order", "PO-004837", "4837"))
        self.assertTrue(sg.primary_id_matches("purchase_order", "PO4837", "PO-004837"))
        self.assertTrue(sg.primary_id_matches("sales_invoice", "SI-1234", "invoice SI-1234"))
        self.assertTrue(sg.primary_id_matches("purchase_order", "PO-4837", "purchase order 4837"))
        self.assertTrue(sg.primary_id_matches("sales_order", "SO 1234 · Acme", "SO1234"))
        self.assertFalse(sg.primary_id_matches("purchase_order", "PO-4673", "PO4648"))
        self.assertFalse(sg.primary_id_matches("purchase_order", "PO-4673", "purchase order 4648"))
        self.assertTrue(sg.primary_id_matches("shipment", "BC doc S-SHPT102001", "S-SHPT102001"))

    def test_prefix_order_suggestions_rank_open_and_newest_ahead_of_ancient_closed(self) -> None:
        old_closed = 'SalesOrder:portal.sage_oe_order_header:{"ord":"1"}'
        new_closed = 'SalesOrder:portal.sage_oe_order_header:{"ord":"2"}'
        new_open = 'SalesOrder:portal.sage_oe_order_header:{"ord":"3"}'
        rows = [
            (1, old_closed, "sales_order", "OR10000001", ["OR10000001"], False, False, True, False, 0.9),
            (1, new_closed, "sales_order", "OR1000141040", ["OR1000141040"], False, False, True, False, 0.9),
            (1, new_open, "sales_order", "OR1000141042", ["OR1000141042"], False, False, True, False, 0.9),
        ]
        meta = {
            old_closed: {"status": "closed", "party": "Old Co", "order_date": "2019-02-01"},
            new_closed: {"status": "closed", "party": "Recent Co", "order_date": "2026-11-15"},
            new_open: {"status": "open", "party": "Active Co", "order_date": "2026-12-01"},
        }
        out = sg.suggestions(rows, 8, same_record=lambda ids: set(), order_meta=meta)
        self.assertEqual([s.label for s in out], ["OR1000141042", "OR1000141040", "OR10000001"])

    def test_receivables_to_chase_overdue_over_60_never_exceeds_overdue_or_goes_negative(self) -> None:
        import psycopg
        from operating.tests import pg_testdb

        db, dsn = pg_testdb.create_db()
        self.addCleanup(pg_testdb.drop_db, db)
        sql = {s.id: s for s in ins.builtin()}["receivables_to_chase"].sql
        today = dt.date(2026, 12, 4)
        with psycopg.connect(dsn, autocommit=True) as pg:
            pg.execute("CREATE TABLE customer_balances (customer text, customer_code text, "
                       "amount_due_currency text, amount_due numeric, days_overdue int, "
                       "document_type text, due_date date)")
            pg.execute("CREATE TABLE customers (customer_code text, contact_person text, "
                       "email text, phone text, salesperson text, name text, handle text)")
            # Case 1: +227,061.29 (>60d) and -60.00 credit memo (>60d) -> overdue 227,061.29
            # Case 2: +500 (10d) and -157 unapplied receipt (989d) -> overdue 500, over_60 0.00
            # Case 3: +1000 (75d) and -200 credit memo (10d) -> overdue 1000, over_60 1000
            # (a customer's credit is its own line, never taken off its overdue invoices)
            for row in (
                ("CustOne", "C1", "USD", Decimal("227061.29"), 90),
                ("CustOne", "C1", "USD", Decimal("-60.00"), 90),
                ("CustTwo", "C2", "CAD", Decimal("500.00"), 10),
                ("CustTwo", "C2", "CAD", Decimal("-157.00"), 989),
                ("CustThree", "C3", "CAD", Decimal("1000.00"), 75),
                ("CustThree", "C3", "CAD", Decimal("-200.00"), 10),
            ):
                pg.execute("INSERT INTO customer_balances VALUES (%s, %s, %s, %s, %s, %s, %s)",
                           (*row[:4], row[4], "invoice" if row[3] > 0 else "credit note",
                            today - dt.timedelta(days=row[4])))
            cur = pg.execute(sql)
            cols = [c.name for c in cur.description]
            by_cust = {r["customer"]: r for r in (dict(zip(cols, x)) for x in cur.fetchall())}

        self.assertEqual(by_cust["CustOne"]["overdue"], Decimal("227061.29"))
        self.assertEqual(by_cust["CustOne"]["overdue_over_60"], Decimal("227061.29"))
        self.assertEqual(by_cust["CustOne"]["unapplied_credits"], Decimal("-60.00"))
        self.assertEqual(by_cust["CustTwo"]["overdue"], Decimal("500.00"))
        self.assertEqual(by_cust["CustTwo"]["overdue_over_60"], Decimal("0.00"))
        self.assertEqual(by_cust["CustTwo"]["unapplied_credits"], Decimal("-157.00"))
        self.assertEqual(by_cust["CustThree"]["overdue"], Decimal("1000.00"))
        self.assertEqual(by_cust["CustThree"]["overdue_over_60"], Decimal("1000.00"))
        for r in by_cust.values():
            self.assertGreaterEqual(r["overdue_over_60"], Decimal("0"))
            self.assertLessEqual(r["overdue_over_60"], r["overdue"])

    def test_customer_last_invoices_links_closed_order_via_order_handle(self) -> None:
        fake_rows = {
            "customer_accounts": [{"name": "Beta Co", "customer_code": "BETA", "currency": "USD",
                                   "handle": "api://portal/app_customer/beta", "withheld": []}],
            "customer_open_orders": [],  # closed invoiced order is NOT in open orders
            "customer_open_totals": [],
            "customer_order_count": [{"orders": 1}],
            "customer_owed": [],
            "customer_invoices": [{
                "invoice_number": "IN1000999",
                "customer": "Beta Co",
                "invoice_date": "2026-11-20",
                "due_date": "2026-12-20",
                "order_number": "OR1000141042",
                "order_handle": "api://portal/sage_oe_order_header/so-141042",
                "total": Decimal("1200.00"),
                "total_currency": "USD",
                "remaining": Decimal("0.00"),
                "remaining_currency": "USD",
                "handle": "api://portal/sage_oe_invoice_header/inv-999",
                "withheld": [],
            }],
            "customer_sales_years": [],
            "customer_chain_size": [{"stores": 1}],
            "views_as_of": [],
        }
        with mock.patch.object(page_sql, "read", return_value=(fake_rows, {})):
            page = page_sql.account(object(), object(), "customer",
                                    handle="api://portal/app_customer/beta")
        inv_tbl = next(s for s in page.sections if s.key == "invoices")
        order_cell = inv_tbl.rows[0][3]
        self.assertEqual(order_cell.text, "OR1000141042")
        self.assertEqual(
            order_cell.href,
            "/order?kind=sales_order&h=api%3A%2F%2Fportal%2Fsage_oe_order_header%2Fso-141042",
        )


# --------------------------------------------------------------------------- Auto-Titler

class AutoChatTitleTests(unittest.TestCase):
    def _reader(self):
        return SimpleNamespace(
            key="ana", display_name="Ana", email="ana@plx.example",
            session=SimpleNamespace(identities=(), subject_oid=None, canary=False, service=None),
        )

    def _guard(self):
        from integrations.people_exclusion import PeopleExclusion
        g = PeopleExclusion(["99999999-9999-9999-9999-999999999999"])
        g.attach_directory([("aaaaaaaa-aaaa-aaaa-aaaa-aaaaaaaaaaaa", "ana@plx.example", [])])
        return g

    def test_clean_chat_title_preserves_proper_nouns_and_strips_orphan_prepositions(self) -> None:
        self.assertEqual(
            wl._clean_chat_title("Give me a list of Ross Pennino's open POs"),
            "Ross Pennino's open POs",
        )
        self.assertEqual(
            wl._clean_chat_title("Find all Sage expenses for Robertet"),
            "Sage expenses for Robertet",
        )
        clipped = wl._clean_chat_title("Find all Sage expenses for Robertet and Stork logistics shipments")
        self.assertIn("Robertet", clipped)
        self.assertFalse(clipped.endswith(" ro"))

    def test_background_auto_titler_titles_turn_1_respects_manual_rename_and_fails_cleanly(self) -> None:
        # 1. Mocked Haiku subprocess -> unnamed chat gets auto-titled asynchronously on Turn 1
        fake_done = SimpleNamespace(
            stdout=json.dumps({"is_error": False, "result": "Robertet Expenses & Stork BOLs"}),
            returncode=0,
        )
        with mock.patch("operating.humanize.subprocess.run", return_value=fake_done) as run_mock:
            titler = wl.default_auto_titler()
            store = wl.WorkLog(None, guard=self._guard, auto_titler=titler)
            notes = wl.Notes(store, lambda r: r.email)
            reader = self._reader()
            notes.ask(reader, {
                "conversation_id": "conv-auto-1",
                "answer_id": "ans-1",
                "question": "Find all Sage expenses for Robertet and Stork BOLs",
                "direct_answer": "Found 14 Sage expenses for Robertet totaling 42,000 CAD.",
            })
            self.assertIsNotNone(store._last_title_thread)
            store._last_title_thread.join(timeout=5)
            chats = store.chats("ana")
            self.assertEqual(chats[0]["title"], "Robertet Expenses & Stork BOLs")
            self.assertEqual(run_mock.call_count, 1)
            argv = run_mock.call_args[0][0]
            self.assertIn("--tools", argv)
            self.assertEqual(argv[argv.index("--tools") + 1], "")

        # 2. Manually renamed chat (named=True) is NEVER overwritten even if renamed mid-flight
        gate = threading.Event()
        release = threading.Event()

        def slow_titler(q: str, a: str) -> str:
            gate.set()
            release.wait(timeout=5)
            return "Auto Title Should Lose"

        store2 = wl.WorkLog(None, guard=self._guard, auto_titler=slow_titler)
        notes2 = wl.Notes(store2, lambda r: r.email)
        notes2.ask(reader, {
            "conversation_id": "conv-manual-1",
            "answer_id": "ans-2",
            "question": "Check open POs for Supplier X",
            "direct_answer": "3 open POs.",
        })
        self.assertTrue(gate.wait(timeout=5))
        store2.organise("ana", "ask:conv-manual-1", name="My Custom Name")
        release.set()
        store2._last_title_thread.join(timeout=5)
        chats2 = store2.chats("ana")
        self.assertEqual(chats2[0]["title"], "My Custom Name")
        self.assertTrue(chats2[0]["named"])

        # 3. Subprocess failure falls back cleanly to _clean_chat_title with zero error
        with mock.patch("operating.humanize.subprocess.run", side_effect=OSError("claude missing")):
            store3 = wl.WorkLog(None, guard=self._guard, auto_titler=wl.default_auto_titler())
            notes3 = wl.Notes(store3, lambda r: r.email)
            notes3.ask(reader, {
                "conversation_id": "conv-fail-1",
                "answer_id": "ans-3",
                "question": "Give me a list of Ross Pennino's open POs",
                "direct_answer": "2 open POs.",
            })
            store3._last_title_thread.join(timeout=5)
            chats3 = store3.chats("ana")
            self.assertEqual(chats3[0]["title"], "Ross Pennino's open POs")
            self.assertFalse(chats3[0]["named"])


# --------------------------------------------------------------------------- Numeric Tracer Polish

class NumericTracerBrandAndSumTests(unittest.TestCase):
    def test_brand_numerals_and_column_sums_are_grounded_while_fabricated_numbers_are_caught(self) -> None:
        events = [{
            "type": "tool_call",
            "name": "plx.sql",
            "is_error": False,
            "result": json.dumps({
                "result": "sql://r1",
                "columns": ["supplier", "currency", "value"],
                "rows": [
                    {"cells": ["Sup A", "CAD", "2500000.40"]},
                    {"cells": ["Sup B", "CAD", "1522000.22"]},
                    {"cells": ["Sup C", "USD", "1000000.00"]},
                    {"cells": ["Sup D", "USD", "534745.58"]},
                ],
            }),
        }]
        # Brand names (Sage 300, Microsoft 365, Office 365, Dynamics 365, M365, ISO 9001) +
        # exact per-currency sums (4,022,000.62 CAD and 1,534,745.58 USD) -> ZERO untraced!
        clean_text = (
            "In Sage 300 (integrated with Microsoft 365, Office 365, Dynamics 365, M365, ISO 9001), "
            "total purchase order value is 4,022,000.62 CAD and 1,534,745.58 USD."
        )
        res_clean = ask_refs.render(clean_text, events)
        self.assertEqual(res_clean.untraced, [])

        # Fabricated number (556,614.99) and bare untraced 300 (NOT "Sage 300") are STILL caught!
        bad_text = "Total is 556,614.99 CAD across 300 orders."
        res_bad = ask_refs.render(bad_text, events)
        self.assertIn("556,614.99", res_bad.untraced)
        self.assertIn("300", res_bad.untraced)

    def test_column_sums_handle_over_26_digit_tracking_numbers_without_invalid_operation(self) -> None:
        big = "123456789012345678901234567890"  # 30 digits -> quantize(0.01) raises InvalidOperation
        events = [{
            "type": "tool_call",
            "name": "plx.sql",
            "is_error": False,
            "result": json.dumps({
                "result": "sql://r2",
                "columns": ["tracking_code", "amount"],
                "rows": [
                    {"cells": [big, "10.00"]},
                    {"cells": [big, "25.50"]},
                ],
            }),
        }]
        back = ask_refs.backing(events)
        self.assertIn(Decimal("35.50"), back.numbers)
        res = ask_refs.render("Total amount is 35.50.", events)
        self.assertEqual(res.untraced, [])


if __name__ == "__main__":
    unittest.main()
