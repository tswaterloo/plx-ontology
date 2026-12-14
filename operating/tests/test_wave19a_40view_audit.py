"""Wave 19A proactive 40-view audit regression tests.

Covers the systemic data-seam, handle-uniqueness, and index bugs uncovered by
the 40-view Spark standby audit:
1. ``Reader.records(object_type, ())`` and ``include_empty=True`` return held
   records lacking property cells instead of ``{}`` (reviving ``biz.batches``
   ``BatchSchedule`` fallback, ``biz.lots`` same-PO receipt fallback, and
   eliminating all 757 FileMaker ``biz.receipts.line_count`` mismatches).
2. ``business_views_access._indexes`` creates ``NUMBER_COLS``
   ``text_pattern_ops`` indexes atomically before table swap, and
   ``number_indexes.ensure`` / ``ensure_comms`` check per-table index ownership
   so leftover ``*_pre_*`` backup tables never block live tables from getting
   indexed (and never create duplicate indexes).
3. ``comms_indexes.INDEXES`` covers ``attachments(extension)``,
   ``sharepoint_files(mime_type)``, and ``meetings`` (trigram ``subject`` /
   ``organizer``, ``ical_uid``, ``mailbox, start_at``), and
   ``plan_sections.INDEXES`` no longer creates a duplicate ``(handle)`` index
   beside ``ADD UNIQUE (handle)``.
4. ``mail_calendar.apply`` disambiguates multi-VEVENT ``.ics`` emails so
   ``biz.meetings.handle`` stays unique per row while keeping single-VEVENT
   handles unchanged.
"""
from __future__ import annotations

import datetime as dt
import unittest
import zlib
from unittest import mock

from operating import disk_budget
from operating.pg import business_comms as bc
from operating.pg import business_views as bv
from operating.pg import business_views_access as bva
from operating.pg import comms_indexes as ci
from operating.pg import mail_calendar as mc
from operating.pg import number_indexes as ni
from operating.pg import plan_sections as ps
from operating.pg import scratch_db
from operating.pg.migrate import MIGRATIONS_DIR
from operating.pg.sqlite_compat import PgCompatConnection


def _pg_mini_store(pg) -> None:
    pg.execute("CREATE SCHEMA IF NOT EXISTS ontology")
    pg.execute(
        "CREATE OR REPLACE FUNCTION ontology.sq_julianday(text) RETURNS double precision "
        "LANGUAGE sql IMMUTABLE AS $$ SELECT 0.0 $$"
    )
    pg.execute("""
        CREATE TABLE ontology.objects (
            object_id text PRIMARY KEY,
            object_type text,
            binding_id text,
            audience_key text,
            missing_from_source_since text
        );
        CREATE TABLE ontology.object_versions (
            ver bigint PRIMARY KEY,
            object_id text,
            l1_handle text,
            markings text,
            lineage text,
            superseded_at text,
            source_deleted integer DEFAULT 0,
            removed_at text
        );
        CREATE TABLE ontology.value_sources (
            src bigint PRIMARY KEY,
            ver bigint,
            lineage text,
            superseded_at text,
            recorded_at text DEFAULT '2026-12-08T00:00:00Z'
        );
        CREATE TABLE ontology.value_fields (
            field bigint PRIMARY KEY,
            property text,
            field_path text
        );
        CREATE TABLE ontology.value_kinds (
            kind bigint PRIMARY KEY,
            authority_rank integer,
            markings text,
            unit text,
            tax_basis text
        );
        CREATE TABLE ontology.value_cells (
            src bigint,
            field bigint,
            kind bigint,
            value text,
            value_num numeric,
            currency text
        );
        CREATE TABLE ontology.object_removals (
            object_id text PRIMARY KEY,
            basis text,
            since text,
            until text
        );
        CREATE TABLE ontology.links (
            from_object text,
            to_object text,
            link_type text,
            tier text,
            markings text,
            evidence_handles text,
            superseded_at text
        );
    """)


class ReaderEmptyPropsTests(unittest.TestCase):
    def test_records_empty_props_and_include_empty_return_held_shells(self) -> None:
        import psycopg
        from ontology.schema import load_schema

        scratch_db.use_test_cluster()
        name, dsn = scratch_db.create_db()
        try:
            with psycopg.connect(dsn, autocommit=True) as pg:
                _pg_mini_store(pg)
                pg.execute("""
                    INSERT INTO ontology.objects VALUES
                        ('BatchSchedule:portal.app_batch_schedule:1', 'BatchSchedule', 'portal.app_batch_schedule', 'api:portal', NULL),
                        ('ReceiptLine:portal.fm_receipt_rm:1', 'ReceiptLine', 'portal.fm_receipt_rm', 'api:fm', NULL),
                        ('ReceiptLine:portal.fm_receipt_rm:2', 'ReceiptLine', 'portal.fm_receipt_rm', 'api:fm', NULL);
                    INSERT INTO ontology.object_versions VALUES
                        (1, 'BatchSchedule:portal.app_batch_schedule:1', 'api://public.batch_schedule/1', '[]', 'portal', NULL, 0, NULL),
                        (2, 'ReceiptLine:portal.fm_receipt_rm:1', 'api://public.receipt_rm/1', '[]', 'fm', NULL, 0, NULL),
                        (3, 'ReceiptLine:portal.fm_receipt_rm:2', 'api://public.receipt_rm/2', '[]', 'fm', NULL, 0, NULL);
                    INSERT INTO ontology.value_sources VALUES (10, 2, 'fm', NULL);
                    INSERT INTO ontology.value_fields VALUES (1, 'received_quantity', 'row.qty');
                    INSERT INTO ontology.value_kinds VALUES (1, 1, '[]', 'KG', NULL);
                    INSERT INTO ontology.value_cells VALUES (10, 1, 1, '50', 50, NULL);
                """)
            with PgCompatConnection(dsn) as conn:
                rd = bv.Reader(conn, load_schema())

                # Empty props must return all held BatchSchedule shells (previously returned {})
                sched = rd.records("BatchSchedule", ())
                self.assertEqual(list(sched), ["BatchSchedule:portal.app_batch_schedule:1"])
                self.assertEqual(
                    list(sched["BatchSchedule:portal.app_batch_schedule:1"].handles),
                    ["api://public.batch_schedule/1"],
                )

                # include_empty=False keeps existing behavior (only records with a cell in props)
                only_qty = rd.records("ReceiptLine", ("received_quantity",))
                self.assertEqual(list(only_qty), ["ReceiptLine:portal.fm_receipt_rm:1"])

                # include_empty=True includes FileMaker receipt lines lacking received_quantity
                all_lines = rd.records("ReceiptLine", ("received_quantity",), include_empty=True)
                self.assertEqual(
                    sorted(all_lines),
                    ["ReceiptLine:portal.fm_receipt_rm:1", "ReceiptLine:portal.fm_receipt_rm:2"],
                )
                self.assertIsNotNone(all_lines["ReceiptLine:portal.fm_receipt_rm:1"].cell("received_quantity"))
                self.assertIsNone(all_lines["ReceiptLine:portal.fm_receipt_rm:2"].cell("received_quantity"))
        finally:
            scratch_db.drop_db(name)

    def test_receipts_counts_filemaker_lines_without_received_quantity(self) -> None:
        import psycopg
        from ontology.schema import load_schema

        scratch_db.use_test_cluster()
        name, dsn = scratch_db.create_db()
        try:
            with psycopg.connect(dsn, autocommit=True) as pg:
                _pg_mini_store(pg)
                pg.execute("""
                    INSERT INTO ontology.objects VALUES
                        ('Receipt:portal.fm_receipt:1002', 'Receipt', 'portal.fm_receipt', 'api:fm', NULL),
                        ('ReceiptLine:portal.fm_receipt_rm:8868', 'ReceiptLine', 'portal.fm_receipt_rm', 'api:fm', NULL);
                    INSERT INTO ontology.object_versions VALUES
                        (1, 'Receipt:portal.fm_receipt:1002', 'api://public.receipt/1002', '[]', 'fm', NULL, 0, NULL),
                        (2, 'ReceiptLine:portal.fm_receipt_rm:8868', 'api://public.receipt_rm/8868', '[]', 'fm', NULL, 0, NULL);
                    INSERT INTO ontology.value_sources VALUES (10, 1, 'fm', NULL), (11, 2, 'fm', NULL);
                    INSERT INTO ontology.value_fields VALUES
                        (1, 'received_date', 'row.date'),
                        (2, 'supplier_lot_number', 'row.lot');
                    INSERT INTO ontology.value_kinds VALUES (1, 1, '[]', NULL, NULL);
                    INSERT INTO ontology.value_cells VALUES
                        (10, 1, 1, '2026-11-25', NULL, NULL),
                        (11, 2, 1, 'LOT-99', NULL, NULL);
                    INSERT INTO ontology.links VALUES (
                        'ReceiptLine:portal.fm_receipt_rm:8868',
                        'Receipt:portal.fm_receipt:1002',
                        'ReceiptLine.line_of',
                        'verified',
                        '[]',
                        '["api://public.receipt_rm/8868"]',
                        NULL
                    );
                """)
            with PgCompatConnection(dsn) as conn:
                rd = bv.Reader(conn, load_schema())
                rows = list(bv.VIEWS["receipts"].build(rd, dt.date(2026, 12, 3)))
                self.assertEqual(len(rows), 1)
                self.assertEqual(rows[0].values["line_count"], 1)
                self.assertIsNone(rows[0].values["total_received_qty"])
        finally:
            scratch_db.drop_db(name)


class IndexHealthAndCollisionsTests(unittest.TestCase):
    def test_plan_sections_has_no_duplicate_handle_index(self) -> None:
        self.assertNotIn("(handle)", ps.INDEXES)

    def test_comms_indexes_include_attachments_extension_and_meetings(self) -> None:
        att_keys = {k for _m, k in ci.for_table("attachments")}
        mtg_keys = {k for _m, k in ci.for_table("meetings")}
        sp_keys = {k for _m, k in ci.for_table("sharepoint_files")}
        self.assertIn("extension", att_keys)
        self.assertIn("mime_type", sp_keys)
        self.assertTrue(
            {"subject gin_trgm_ops", "organizer gin_trgm_ops", "ical_uid", "mailbox, start_at"}
            <= mtg_keys
        )

    def test_number_indexes_survive_stale_backup_table_name_collision_and_no_duplicates(self) -> None:
        import psycopg

        scratch_db.use_test_cluster()
        name, dsn = scratch_db.create_db()
        schema = "w19a_idx"
        try:
            with psycopg.connect(dsn, autocommit=True) as pg:
                pg.execute(f"CREATE SCHEMA {schema}")
                # Simulate leftover backup table holding the canonical index name!
                pg.execute(
                    f"CREATE TABLE {schema}.emails_pre_dpbox1201 (subject text, sender_domain text, mailbox text)"
                )
                pg.execute(
                    f"CREATE INDEX emails_subject_pattern ON {schema}.emails_pre_dpbox1201 "
                    "(subject text_pattern_ops)"
                )
                # Live emails table with 10,000 rows
                pg.execute(
                    f"CREATE TABLE {schema}.emails AS "
                    "SELECT 'subj-' || g AS subject, 'd' || (g % 50) || '.com' AS sender_domain, "
                    "'m' || (g % 10) AS mailbox FROM generate_series(1, 10000) g"
                )
                pg.execute(f"ANALYZE {schema}.emails")

                with mock.patch.object(disk_budget, "reserve"), mock.patch.object(disk_budget, "release"):
                    got = ni.ensure_comms(
                        pg, schema, (("emails", "subject"), ("emails", "sender_domain"))
                    )
                    # Even though emails_subject_pattern is occupied by emails_pre_dpbox1201,
                    # live biz.emails MUST still get a text_pattern_ops index on subject!
                    self.assertEqual(len(got["made"]), 2)
                    self.assertIn("emails_sender_domain_pattern", got["made"])
                    self.assertTrue(any(idx.startswith("emails_subject_pat") for idx in got["made"]))
                    # Second run is strictly idempotent (no duplicate index created)
                    got2 = ni.ensure_comms(
                        pg, schema, (("emails", "subject"), ("emails", "sender_domain"))
                    )
                    self.assertEqual(got2["made"], [])

                # Verify planner uses the newly created index on live emails.subject
                pg.execute("SET enable_seqscan = off")
                plan = "\n".join(
                    r[0]
                    for r in pg.execute(
                        f"EXPLAIN SELECT 1 FROM {schema}.emails WHERE subject = 'subj-42'"
                    ).fetchall()
                )
                pg.execute("RESET enable_seqscan")
                self.assertIn("Index", plan)

                # Verify business_views_access._indexes creates NUMBER_COLS before swap
                # AND number_indexes.ensure creates zero duplicates afterwards
                old_schema = bv.SCHEMA
                bv.SCHEMA = schema
                try:
                    pg.execute(bv._ddl(bv.VIEWS["sales_invoices"], "sales_invoices_next"))
                    bva._indexes(pg, bv.VIEWS["sales_invoices"], "sales_invoices_next")
                finally:
                    bv.SCHEMA = old_schema
                pg.execute(f"ALTER TABLE {schema}.sales_invoices_next RENAME TO sales_invoices")
                # All NUMBER_COLS on sales_invoices must already be indexed
                for col in ("invoice_number", "order_number", "customer_po", "customer_code"):
                    hit = ni._table_pattern_index(pg, schema, "sales_invoices", col)
                    self.assertIsNotNone(hit, f"missing text_pattern_ops index on sales_invoices.{col}")
                    self.assertTrue(hit[1])
                # Running number_indexes.ensure must NOT create duplicate indexes!
                made = ni.ensure(pg, schema, {"sales_invoices": bv.VIEWS["sales_invoices"]}, bv.NUMBER_COLS)
                self.assertEqual(made, [])

                # Partial index (indpred IS NOT NULL) must NOT satisfy _table_pattern_index
                pg.execute(f"CREATE TABLE {schema}.partial_t (code text)")
                pg.execute(
                    f"CREATE INDEX partial_t_code_p ON {schema}.partial_t "
                    "(code text_pattern_ops) WHERE code IS NOT NULL"
                )
                self.assertIsNone(ni._table_pattern_index(pg, schema, "partial_t", "code"))
        finally:
            scratch_db.drop_db(name)


class MailCalendarMultiVeventHandleTests(unittest.TestCase):
    def test_multi_vevent_email_produces_unique_deterministic_handles(self) -> None:
        import psycopg

        multi_ics = (
            "BEGIN:VCALENDAR\r\n"
            "VERSION:2.0\r\n"
            "METHOD:PUBLISH\r\n"
            "BEGIN:VEVENT\r\n"
            "UID:digest-ev-001@petrasoap.com\r\n"
            "DTSTART:20261204T140000Z\r\n"
            "DTEND:20261204T150000Z\r\n"
            "SUMMARY:First Digest Event\r\n"
            "END:VEVENT\r\n"
            "BEGIN:VEVENT\r\n"
            "UID:digest-ev-002@petrasoap.com\r\n"
            "DTSTART:20261205T160000Z\r\n"
            "DTEND:20261205T170000Z\r\n"
            "SUMMARY:Second Digest Event\r\n"
            "END:VEVENT\r\n"
            "END:VCALENDAR\r\n"
        )
        single_ics = (
            "BEGIN:VCALENDAR\r\n"
            "VERSION:2.0\r\n"
            "METHOD:REQUEST\r\n"
            "BEGIN:VEVENT\r\n"
            "UID:single-ev-001@petrasoap.com\r\n"
            "DTSTART:20261206T140000Z\r\n"
            "DTEND:20261206T150000Z\r\n"
            "SUMMARY:Single Invite Event\r\n"
            "END:VEVENT\r\n"
            "END:VCALENDAR\r\n"
        )

        scratch_db.use_test_cluster()
        name, dsn = scratch_db.create_db()
        try:
            with psycopg.connect(dsn, autocommit=True) as pg:
                pg.execute("CREATE SCHEMA IF NOT EXISTS ontology")
                pg.execute("CREATE SCHEMA IF NOT EXISTS biz")
                pg.execute((MIGRATIONS_DIR / "0006_ontology.sql").read_text(encoding="utf-8"))
                pg.execute("ALTER TABLE ontology.object_versions ADD COLUMN IF NOT EXISTS ver bigint")
                pg.execute((MIGRATIONS_DIR / "0040_people_excluded_objects.sql").read_text(encoding="utf-8"))
                pg.execute((MIGRATIONS_DIR / "0041_business_views.sql").read_text(encoding="utf-8"))
                pg.execute(
                    "CREATE OR REPLACE FUNCTION ontology.sq_words(text) RETURNS tsvector "
                    "LANGUAGE sql IMMUTABLE AS $$ SELECT to_tsvector('simple', coalesce($1, '')) $$"
                )
                pg.execute(
                    "CREATE TABLE IF NOT EXISTS ontology.text_fields ("
                    "field_id bigint PRIMARY KEY, object_id text, version_handle text, "
                    "citation text, field_path text, document_kind text, sender_class text, "
                    "markings text, text_digest text)"
                )
                pg.execute(
                    "CREATE TABLE IF NOT EXISTS ontology.text_chunks ("
                    "chunk_id bigint PRIMARY KEY, field_id bigint, start integer, body bytea)"
                )
                cols = ", ".join(f'"{c}" {t}' for c, t in bc.columns(bv.VIEWS["meetings"]))
                pg.execute(f"CREATE TABLE biz.meetings ({cols})")
                pg.execute(
                    "CREATE TABLE biz.emails (handle text, mailbox text, object_ids text[], "
                    "systems text[], audience_keys text[], rec_marks text[], excluded boolean, "
                    "ver bigint, received_at timestamptz, customers text[], suppliers text[], "
                    "records text[])"
                )
                pg.execute(
                    "CREATE TABLE biz.attachments (handle text, object_ids text[], "
                    "systems text[], audience_keys text[], mailbox text, extension text, "
                    "content_type text, rec_marks text[], excluded boolean, ver bigint)"
                )
                pg.execute("CREATE TABLE biz.staff (person_id text, email text)")

                e1 = "graph-mail://box/multi-email"
                a1 = f"{e1}#attachment=att1"
                e2 = "graph-mail://box/single-email"
                a2 = f"{e2}#attachment=att2"
                ts = dt.datetime(2026, 12, 3, 12, 0, tzinfo=dt.timezone.utc)

                for eh, ah, oid_e, oid_a, fid, payload in (
                    (e1, a1, "Email:g:1", "Attachment:g:1", 101, multi_ics),
                    (e2, a2, "Email:g:2", "Attachment:g:2", 102, single_ics),
                ):
                    pg.execute(
                        "INSERT INTO biz.emails VALUES (%s, 'alice', %s, %s, %s, %s, false, 1, %s, '{}', '{}', '{}')",
                        (eh, [oid_e], ["graph-mail"], ["mail:alice"], ["[]"], ts),
                    )
                    pg.execute(
                        "INSERT INTO biz.attachments VALUES (%s, %s, %s, %s, 'alice', 'ics', 'text/calendar', %s, false, 1)",
                        (ah, [oid_a], ["graph-mail"], ["mail:alice"], ["[]"]),
                    )
                    pg.execute(
                        "INSERT INTO ontology.text_fields VALUES (%s, %s, %s, %s, 'body', 'attachment', 'internal', '[]', 'd')",
                        (fid, oid_a, ah, ah),
                    )
                    pg.execute(
                        "INSERT INTO ontology.text_chunks VALUES (%s, %s, 0, %s)",
                        (fid, fid, zlib.compress(payload.encode("utf-8"))),
                    )

                stats = mc.apply(pg, "biz.meetings")
                self.assertEqual(stats["inserted_from_mail"], 3)
                rows = pg.execute(
                    "SELECT handle, ical_uid, subject FROM biz.meetings ORDER BY ical_uid"
                ).fetchall()
                handles = [r[0] for r in rows]
                # All 3 handles MUST be unique
                self.assertEqual(len(handles), len(set(handles)))
                by_uid = {r[1]: r[0] for r in rows}
                # Single-VEVENT email keeps exact email handle
                self.assertEqual(by_uid["single-ev-001@petrasoap.com"], e2)
                # Multi-VEVENT email disambiguates both rows with #vevent=<hash>
                self.assertTrue(by_uid["digest-ev-001@petrasoap.com"].startswith(f"{e1}#vevent="))
                self.assertTrue(by_uid["digest-ev-002@petrasoap.com"].startswith(f"{e1}#vevent="))
                self.assertNotEqual(
                    by_uid["digest-ev-001@petrasoap.com"],
                    by_uid["digest-ev-002@petrasoap.com"],
                )

                # Guarded biz_person.meetings door + ScreensMixin._pg_calendar_source:
                # authorized reader gets exact VEVENT row; unauthorized/excluded/bad-fragment fail closed!
                from operator_api.backend_screens import ScreensMixin

                pg.execute("CREATE SCHEMA IF NOT EXISTS biz_person")
                pg.execute("CREATE TABLE IF NOT EXISTS biz.state (view text PRIMARY KEY, built_at text, digest text, rows bigint, seconds double precision, notes jsonb)")
                pg.execute("CREATE TABLE IF NOT EXISTS ontology.own_issued_documents (object_id text PRIMARY KEY)")
                pg.execute(
                    "INSERT INTO ontology.people_excluded_state (one, exclusion, built_at, covered_ver, objects, handles) "
                    "VALUES (true, 'tag1', '2026-12-03T00:00:00Z', 999, 0, 0) ON CONFLICT DO NOTHING"
                )
                pg.execute(
                    "INSERT INTO biz.state (view, built_at, digest, rows, seconds) "
                    "VALUES ('meetings', '2026-12-03T00:00:00Z', 'd', 3, 0.1) "
                    "ON CONFLICT DO NOTHING"
                )
                pg.execute(bc.view_ddl(bv.VIEWS["meetings"], "biz", "biz_person", ai=False))

                # Mark an extra VEVENT row as excluded=true to verify exclusion fail-closed
                ex_handle = f"{e1}#vevent=abcdef012345"
                pg.execute(
                    "INSERT INTO biz.meetings ("
                    "start_at, start_date, end_at, subject, organizer, attendees, location, "
                    "is_cancelled, is_online, is_organizer, is_all_day, ical_uid, mailbox, "
                    "source_kind, customers, suppliers, records, handle, object_ids, systems, "
                    "copies, audience_keys, rec_marks, col_marks, cites, ver, unit, ai_ok, "
                    "excluded, words) "
                    "SELECT start_at, start_date, end_at, 'Excluded Secret Event', organizer, "
                    "attendees, location, is_cancelled, is_online, is_organizer, is_all_day, "
                    "'excluded-uid', mailbox, source_kind, customers, suppliers, records, %s, "
                    "object_ids, systems, copies, audience_keys, rec_marks, col_marks, cites, "
                    "ver, unit, ai_ok, true, words FROM biz.meetings WHERE handle = %s LIMIT 1",
                    (ex_handle, by_uid["digest-ev-001@petrasoap.com"]),
                )

                class _FakeDoors:
                    def __init__(self, dsn_val: str, comms_map: dict[str, dict[str, str]]) -> None:
                        self._dsn = dsn_val
                        self._comms = comms_map

                    def get(self, reader: object) -> tuple[object, str, dict[str, str]]:
                        return (object(), self._dsn, self._comms[str(reader)])

                comms_alice = {
                    "plx.reader_audience": '["mail:alice"]',
                    "plx.reader_marks": '["[]"]',
                    "plx.reader_hidden": "[]",
                    "plx.reader_people": "tag1",
                }
                comms_bob = {
                    "plx.reader_audience": '["mail:bob"]',
                    "plx.reader_marks": '["[]"]',
                    "plx.reader_hidden": "[]",
                    "plx.reader_people": "tag1",
                }
                backend = object.__new__(ScreensMixin)
                backend.doors = _FakeDoors(dsn, {"alice": comms_alice, "bob": comms_bob})

                h1 = by_uid["digest-ev-001@petrasoap.com"]
                h2 = by_uid["digest-ev-002@petrasoap.com"]
                sv1 = backend._pg_calendar_source("alice", h1, 0)
                sv2 = backend._pg_calendar_source("alice", h2, 0)
                self.assertIsNotNone(sv1)
                self.assertIsNotNone(sv2)
                self.assertEqual(sv1.title, "First Digest Event")
                self.assertEqual(sv2.title, "Second Digest Event")
                # Unauthorized reader (bob) fails closed
                self.assertIsNone(backend._pg_calendar_source("bob", h1, 0))
                # Excluded meeting fails closed for non-owner reader
                self.assertIsNone(backend._pg_calendar_source("alice", ex_handle, 0))
                # Arbitrary non-vevent fragment fails closed
                self.assertIsNone(backend._pg_calendar_source("alice", f"{e1}#unknown=123", 0))
        finally:
            scratch_db.drop_db(name)

    def test_vevent_handle_resolves_in_mail_capture_and_host_gate_and_fails_closed_otherwise(self) -> None:
        import json
        import tempfile
        from pathlib import Path
        from integrations.capture_mail import MailCaptureStore
        from integrations.live_source_guard import LiveSourceAudience
        from ontology.types import Actor
        from operating.case_tools_host_gates import _GatesMixin

        # Helper regex validation
        base_h = "graph-mail://mb-alice/msg-1@ck-1"
        good_h = f"{base_h}#vevent=0123456789ab"
        self.assertTrue(mc.is_mail_vevent_handle(good_h))
        self.assertEqual(mc.strip_vevent_fragment(good_h), base_h)
        for bad in (
            f"{base_h}#unknown=0123456789ab",
            f"{base_h}#vevent=012345",
            f"{base_h}#vevent=0123456789AZ",
            f"{base_h}#vevent=0123456789ab#extra",
            f"{base_h}#evil=1#vevent=0123456789ab",
            "calendar-event://mb-alice/ev-1#vevent=0123456789ab",
        ):
            self.assertFalse(mc.is_mail_vevent_handle(bad), bad)
            self.assertEqual(mc.strip_vevent_fragment(bad), bad)

        with tempfile.TemporaryDirectory() as tmp:
            store = MailCaptureStore(Path(tmp) / "mail")
            try:
                store.db.execute(
                    "INSERT INTO mailboxes (mailbox_id, upn, identities, resources, "
                    "source_acl, first_captured_at, identity_checked_at) "
                    "VALUES (?, ?, ?, ?, ?, ?, ?)",
                    ("mb-alice", "alice@petrasoap.com",
                     json.dumps(["alice@petrasoap.com"]),
                     json.dumps(["mail:mb-alice"]),
                     json.dumps(["user:alice"]),
                     "2026-12-03T00:00:00Z", "2026-12-03T00:00:00Z"),
                )
                rec = {
                    "id": "msg-1",
                    "subject": "Weekly Digest",
                    "from": "alice@petrasoap.com",
                    "sender": "alice@petrasoap.com",
                    "to": ["bob@petrasoap.com"],
                    "cc": [],
                    "bcc": [],
                }
                store.db.execute(
                    "INSERT INTO messages (l1_handle, mailbox_id, message_id, change_key, "
                    "folder_id, record, digest, body_status, attachments_status, recorded_at, "
                    "last_seen_at) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
                    (base_h, "mb-alice", "msg-1", "ck-1", "inbox", json.dumps(rec),
                     "dig-1", "none", "none", "2026-12-03T00:00:00Z", "2026-12-03T00:00:00Z"),
                )
                store.db.commit()

                alice = Actor(tenant="t1", principals=frozenset({"user:alice"}), clearance="confidential")
                bob = Actor(tenant="t1", principals=frozenset({"user:bob"}), clearance="confidential")
                aud = LiveSourceAudience({"mail:mb-alice": ("user:alice",)}, tenant="t1")

                # Authorized reader resolves #vevent=<12hex> to underlying email
                got = store.resolve(good_h, alice, aud)
                self.assertIsNotNone(got)
                self.assertEqual(got["relation"], "graph-mail.message")
                self.assertEqual(got.get("message_handle"), base_h)
                self.assertEqual(got["row"]["subject"], "Weekly Digest")

                # Unauthorized reader fails closed
                self.assertIsNone(store.resolve(good_h, bob, aud))

                # Arbitrary / double-# fragments fail closed even for authorized reader
                self.assertIsNone(store.resolve(f"{base_h}#unknown=0123456789ab", alice, aud))
                self.assertIsNone(store.resolve(f"{base_h}#vevent=nothex123456", alice, aud))
                self.assertIsNone(store.resolve(f"{base_h}#evil=1#vevent=0123456789ab", alice, aud))

                # Host gate _mail_facts resolves #vevent=<12hex> and fails closed on unknown fragments
                memo: dict = {}
                bad_frag = f"{base_h}#unknown=0123456789ab"
                _GatesMixin._mail_facts(store, [good_h, bad_frag], memo)
                facts_good = memo[("mail_facts", str(store.path), good_h)]
                self.assertIsNotNone(facts_good)
                self.assertEqual(facts_good[0], base_h)
                self.assertEqual(facts_good[1], "mb-alice")
                self.assertIsNone(memo[("mail_facts", str(store.path), bad_frag)])
            finally:
                store.close()


if __name__ == "__main__":
    unittest.main()
