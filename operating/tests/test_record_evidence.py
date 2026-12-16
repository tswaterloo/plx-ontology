"""Which documents are a record's evidence (``operating.record_evidence.assess``), at its
boundary: the verdict per listed document from the facts Postgres states, read through a
fake connection that answers each of the module's statements. The cases are the owner's
12-02 PO page: sync logs and app files are never evidence, a bare number another supplier's
order also carries is never history, a lead needs a second fact, and a delivery report is
the mail system's, never someone's message. Evidence: isolated-fixture."""
from __future__ import annotations

from datetime import date, datetime, timezone
import json
import unittest

from operating import mail_layout
from operating import record_evidence as rev
from operating import record_identity as ri

ROOT = 'PurchaseOrder:portal.app_purchase_order:{"id":"a1"}'
TWIN = 'PurchaseOrder:portal.fm_generated_purchase_order:{"id":5533}'
ROW = "api://po/a1@v1"
SUPPLIER = "bc://vendors/actera@v1"
SUPPLIER_TWIN = "bc://vendors/actera-2@v1"
TODAY = date(2026, 12, 2)


def mention(number):
    return json.dumps([{"feature": "identifier_mention", "normalized": number}])


class Result:
    def __init__(self, rows, cols=None):
        self.rows = list(rows)
        self.description = [type("C", (), {"name": c})() for c in (cols or ())]

    def fetchall(self):
        return self.rows

    def fetchone(self):
        return self.rows[0] if self.rows else None


class Pg:
    """Answers the module's statements from a small world: one PO (``ROOT`` and its
    FileMaker twin), its supplier (two handles, one party), and the documents given."""

    def __init__(self, docs, links, *, holders=None, folders=None, people=(), row=None,
                 layout=None):
        self.docs, self.links = docs, links
        self.layout = layout   # digest -> (copies, conversations, mailboxes); None: no table
        self.holders = holders or {}
        self.folders = folders or {}
        self.people = set(people)
        self.row = row or {"handle": ROW, "po_number": "PO100439",
                           "supplier_po_number": "PO5508", "supplier": "Actera Ingredients",
                           "supplier_handle": SUPPLIER, "order_date": date(2026, 10, 1),
                           "requested_date": date(2026, 11, 10), "promised_date": None,
                           "status": "open"}
        self.calls = []

    def execute(self, sql, params=None):
        self.calls.append(sql)
        p = params or {}
        if sql.startswith("SET "):
            return Result([])
        if sql == rev.TWINS_SQL:
            return Result([(ROOT, TWIN)])
        if sql == rev.ROOT_SQL:
            return Result([(ROW, [ROOT])])
        if sql.startswith("SELECT * FROM biz.purchase_orders"):
            return Result([tuple(self.row.values())], self.row.keys())
        if sql == rev.PARTIES_SQL:
            return Result([(SUPPLIER, [SUPPLIER, SUPPLIER_TWIN])])
        if sql == rev.DOCS_SQL:
            return Result([d for d in self.docs if d[1] in p["h"]])
        if sql == rev.DOMAINS_SQL:
            return Result([("petrasoap.com",)])
        if sql == rev.SENT_BY_SQL:
            return Result([(m,) for m in p["m"] if m in self.people])
        if sql == rev.FOLDER_SQL:
            return Result([(k, n) for k in p["keys"] for n in self.folders.get(k, ())])
        if sql == rev.LINKS_SQL:
            return Result([ln for ln in self.links if ln[0] in p["d"]])
        if "has_table_privilege" in sql:   # mail_layout.ready
            return Result([(self.layout is not None,)])
        if sql == mail_layout.DIGESTS_SQL:
            return Result([(d, *self.layout[d]) for d in p["d"] if d in self.layout])
        if "FROM biz.purchase_orders WHERE" in sql:   # record_identity.holders
            return Result(self.holders.get(p["v"], [(ROW, SUPPLIER, None, "portal")]))
        raise AssertionError(f"unexpected statement: {sql[:80]}")


def mail(handle, oid, day, parties=(), sender="ross@petrasoap.com"):
    return ("email", handle, oid, datetime(*day, tzinfo=timezone.utc), list(parties), None,
            sender, None, None)


def sp_file(handle, oid, day, path, drive="d1"):
    return ("file", handle, oid, datetime(*day, tzinfo=timezone.utc), [], None, None,
            path.rsplit("/", 1)[1], f"{drive}:{path}")


def attachment(handle, oid, day, name, message, sender="ross@petrasoap.com", parties=()):
    return ("attachment", handle, oid, datetime(*day, tzinfo=timezone.utc), list(parties),
            message, sender, name, None)


def assess(pg, handles):
    return rev.assess(pg, ROOT, [{"citation": h} for h in handles], today=TODAY)


class Evidence(unittest.TestCase):
    def test_the_owners_po_page(self):
        sync = sp_file("sp://log", "SharePointFile:log",
                       (2026, 11, 5), "/Documents/portal/tmp/sync_logs/po_mirror_1105.log")
        shot = sp_file("sp://png", "SharePointFile:png", (2026, 11, 3),
                       "/PLX Mission Control/PRJ-X/TASK-1/forecast.png")
        bounce = mail("gm://ndr", "Email:ndr", (2026, 10, 1), [SUPPLIER_TWIN],
                      sender="microsoftexchange329e@petrasoap.com")
        inner = mail("gm://ross", "Email:ross", (2026, 10, 20), sender="ricardo@petrasoap.com")
        sheet = attachment("gm://ross#attachment=x", "Attachment:x", (2026, 10, 20),
                           "Raw Material POs.xlsx", "Email:ross", sender="ricardo@petrasoap.com")
        confirm = mail("gm://ack", "Email:ack", (2026, 10, 2), [SUPPLIER_TWIN],
                       sender="orders@actera.com")
        recorded = mail("gm://rec", "Email:rec", (2026, 10, 3), sender="orders@actera.com")
        pg = Pg([sync, shot, bounce, inner, sheet, confirm, recorded], [
            ("SharePointFile:log", "lead", mention("PO5508")),
            ("SharePointFile:png", "lead", mention("PO100439")),
            ("Email:ndr", "lead", mention("PO5508")),
            ("Attachment:x", "lead", mention("PO5508")),
            ("Email:ack", "lead", mention("PO100439")),
            ("Email:rec", "verified", "[]")],
            holders={"PO100439": [(ROW, SUPPLIER, None, "portal"),
                                  ("bc://po/mmp@v1", "bc://vendors/mmp@v1", None, "bc")]},
            people={"Email:ross", "Email:ack", "Email:rec"})
        got = {h: v.as_dict() for h, v in assess(pg, [
            "sp://log", "sp://png", "gm://ndr", "gm://ross", "gm://ross#attachment=x",
            "gm://ack", "gm://rec"]).items()}
        # a sync log is a system file: never evidence, never even possible
        self.assertEqual(got["sp://log"]["shown"], rev.LEFT_OUT)
        # a file that cites a number another supplier's order holds is only possible
        self.assertEqual(got["sp://png"]["shown"], rev.POSSIBLE)
        self.assertIn("more than one record", got["sp://png"]["basis"])
        # a delivery report: the mail system's, never a person's message
        self.assertTrue(got["gm://ndr"]["system_mail"])
        # one of ours writing about it, within its dates, carrying the sheet: evidence by
        # its attachment, the attachment by a number no one else holds
        self.assertEqual(got["gm://ross#attachment=x"]["shown"], rev.EVIDENCE)
        self.assertEqual(got["gm://ross"]["shown"], rev.EVIDENCE)
        self.assertIn("carries an attachment", got["gm://ross"]["basis"])
        # the shared number, but the supplier's own mail: the counterparty is the 2nd fact
        self.assertEqual(got["gm://ack"]["shown"], rev.EVIDENCE)
        self.assertIn("counterparty", got["gm://ack"]["basis"])
        # a basis never names what the reader may not see (the supplier column, a file)
        self.assertNotIn("Actera", json.dumps(got))
        self.assertFalse(got["gm://ack"]["system_mail"])
        self.assertEqual(got["gm://rec"], {"shown": rev.EVIDENCE, "tier": "verified",
                                           "basis": "linked by the systems' own records",
                                           "system_mail": False})

    def test_a_signature_picture_is_never_evidence_a_pasted_one_still_is(self):
        """12-15 trust watch: 4 of 20 files shown as a record's were signature images
        (image003.png, 1 KB, one digest in 155,695 messages). A mail attachment whose bytes
        the model read as a picture of a mail's layout (``mail_layout``) is left out with its
        reason, even through a verified link, and carries no mail into the record's history;
        any other picture (a pasted screenshot) is judged as any attachment. Decided by
        digest, never by the name: both are named image003.png."""
        logo, shot = "1896e85f" + "0" * 56, "ab" * 32
        msg = mail("gm://m1", "Email:m1", (2026, 10, 20), sender="orders@actera.com")
        sig = attachment(f"gm://m1#attachment=a&sha256={logo}", "Attachment:a",
                         (2026, 10, 20), "image003.png", "Email:m1")
        pasted = attachment(f"gm://m2#attachment=b&sha256={shot}", "Attachment:b",
                            (2026, 10, 21), "image003.png", "Email:m2")
        # the same logo bytes attached on purpose (not inline) to another mail: a file
        sent = attachment(f"gm://m3#attachment=c&sha256={logo}", "Attachment:c",
                          (2026, 10, 22), "logo.png", "Email:m3")
        links = [("Attachment:a", "verified", "[]"), ("Attachment:b", "verified", "[]"),
                 ("Attachment:c", "verified", "[]")]
        handles = ["gm://m1", sig[1], pasted[1], sent[1]]
        got = {h: v.as_dict() for h, v in assess(
            Pg([msg, sig, pasted, sent], links, layout={
                logo: (173979, 155695, 2964, "a 1 KB icon in thousands of senders' mail", ["c"])}),
            handles).items()}
        self.assertEqual(got[sent[1]]["shown"], rev.EVIDENCE)
        self.assertEqual(got[sig[1]]["shown"], rev.LEFT_OUT)
        self.assertIn("not a document", got[sig[1]]["basis"])
        self.assertIn("155695 messages from 2964 senders", got[sig[1]]["basis"])
        self.assertEqual(got[pasted[1]]["shown"], rev.EVIDENCE)
        # the logo carries nothing: its mail is not the record's by it
        self.assertNotIn("carries an attachment", got["gm://m1"]["basis"])
        # a page of the same attachment is the same bytes
        paged = f"{sig[1]}&page=2"
        self.assertEqual(mail_layout.digest_of(paged), logo)
        # a store without the table (or a role without its grant) decides nothing here:
        # the picture is judged as any attachment, never hidden on a guess
        bare = {h: v.shown for h, v in assess(Pg([msg, sig, pasted, sent], links),
                                              handles).items()}
        self.assertEqual(bare[sig[1]], rev.EVIDENCE)

    def test_a_lead_needs_a_second_fact(self):
        early = mail("gm://old", "Email:old", (2024, 1, 5), sender="a@other.com")
        bare = sp_file("sp://pdf", "SharePointFile:pdf", (2026, 10, 9), "/Shared/Scans/x.pdf")
        filed = sp_file("sp://coa", "SharePointFile:coa", (2026, 10, 9),
                        "/Suppliers/actera  ingredients/COA.pdf")
        pg = Pg([early, bare, filed], [("Email:old", "lead", mention("PO5508")),
                                       ("SharePointFile:pdf", "lead", mention("PO5508")),
                                       ("SharePointFile:coa", "lead", mention("PO5508"))])
        got = assess(pg, ["gm://old", "sp://pdf", "sp://coa"])
        self.assertEqual((got["gm://old"].shown, got["gm://old"].basis),
                         (rev.POSSIBLE, "dated outside this record's life"))
        # a file's saved day is not a second fact; a folder named for the supplier is
        self.assertEqual(got["sp://pdf"].shown, rev.POSSIBLE)
        self.assertEqual(got["sp://coa"].shown, rev.EVIDENCE)

    def test_a_number_no_view_holds_is_unknown_not_unique(self):
        # a mention whose number no business row holds (spelled unlike any view's) never
        # passes the date rule as "no other record holds it"
        odd = mail("gm://odd", "Email:odd", (2026, 10, 2), sender="a@other.com")
        pg = Pg([odd], [("Email:odd", "lead", mention("PO-5508-A"))],
                holders={"PO-5508-A": []}, people={"Email:odd"})
        got = assess(pg, ["gm://odd"])["gm://odd"]
        self.assertEqual(got.shown, rev.POSSIBLE)
        self.assertIn("no record here is known by", got.basis)

    def test_a_program_folder_is_a_system_folder_whatever_the_file(self):
        shot = sp_file("sp://shot", "SharePointFile:shot", (2026, 11, 3),
                       "/Documents/repo/public/screen.png")
        pg = Pg([shot], [("SharePointFile:shot", "verified", "[]")],
                folders={"d1:/Documents/repo/public": ["a.js", "b.ts", "c.css", "screen.png"]})
        self.assertEqual(assess(pg, ["sp://shot"])["sp://shot"].shown, rev.LEFT_OUT)
        # the same image among documents is judged by its link
        pg = Pg([shot], [("SharePointFile:shot", "verified", "[]")],
                folders={"d1:/Documents/repo/public": ["a.pdf", "b.docx", "screen.png"]})
        self.assertEqual(assess(pg, ["sp://shot"])["sp://shot"].shown, rev.EVIDENCE)

    def test_instrument_and_temp_artifacts_are_left_out(self):
        opus = sp_file("sp://opus", "SharePointFile:opus", (2026, 10, 7),
                       "/Bruker/OPUS_8.2.28/DATA/MEAS/CAB-O-SIL PO4301 (3 OF 4) Lot# 5910496.0")
        xml = sp_file("sp://xml", "SharePointFile:xml", (2026, 10, 7),
                      "/Documents/Advantage2016/PO0123.xml")
        tmp = sp_file("sp://tmp", "SharePointFile:tmp", (2026, 10, 7),
                      "/Documents/plx-customer-portal/portal/tmp/resync-po100022.pdf")
        pg = Pg([opus, xml, tmp], [
            ("SharePointFile:opus", "corroborated", "[]"),
            ("SharePointFile:xml", "corroborated", "[]"),
            ("SharePointFile:tmp", "corroborated", "[]"),
        ])
        got = assess(pg, ["sp://opus", "sp://xml", "sp://tmp"])
        self.assertEqual(rev.file_kind("CAB-O-SIL.0"), "instrument")
        self.assertEqual(rev.file_kind("PO0123.xml"), "config")
        self.assertEqual(got["sp://opus"].shown, rev.LEFT_OUT)
        self.assertEqual(got["sp://xml"].shown, rev.LEFT_OUT)
        self.assertEqual(got["sp://tmp"].shown, rev.LEFT_OUT)

    def test_personal_folders_portal_repo_sql_and_email_screenshots_are_left_out(self):
        personal = sp_file("sp://personal", "SharePointFile:personal", (2026, 10, 7),
                           "/Personal/_Archive/2025-05-14_INV_Alex Morgan Receipt.pdf")
        sql_script = sp_file("sp://sql", "SharePointFile:sql", (2026, 10, 7),
                             "/Documents/plx-customer-portal/migrations/backfill.sql")
        portal_doc = sp_file("sp://portal", "SharePointFile:portal", (2026, 10, 7),
                             "/Documents/plx-customer-portal/docs/notes.pdf")
        email_shot = sp_file("sp://shot", "SharePointFile:shot", (2026, 10, 7),
                             "/Quote Examples/VendorA/Jordan_Email.png")
        label_img = sp_file("sp://label", "SharePointFile:label", (2026, 10, 7),
                            "/Products/Bottle_Label_Front.png")
        pg = Pg([personal, sql_script, portal_doc, email_shot, label_img], [
            ("SharePointFile:personal", "corroborated", "[]"),
            ("SharePointFile:sql", "corroborated", "[]"),
            ("SharePointFile:portal", "corroborated", "[]"),
            ("SharePointFile:shot", "corroborated", "[]"),
            ("SharePointFile:label", "corroborated", "[]"),
        ])
        got = assess(pg, ["sp://personal", "sp://sql", "sp://portal", "sp://shot", "sp://label"])
        self.assertEqual(rev.file_kind("backfill.sql"), "program")
        self.assertEqual(got["sp://personal"].shown, rev.LEFT_OUT)
        self.assertEqual(got["sp://sql"].shown, rev.LEFT_OUT)
        self.assertEqual(got["sp://portal"].shown, rev.LEFT_OUT)
        self.assertEqual(got["sp://shot"].shown, rev.LEFT_OUT)
        # genuine product/packaging image stays business evidence
        self.assertEqual(got["sp://label"].shown, rev.EVIDENCE)

    def test_lead_with_contradicting_filename_or_short_po_number_is_possible_not_evidence(self):
        wrong_po = attachment("gm://m1#a=1", "Attachment:wrong_po", (2026, 10, 2),
                              "PO #PO30005587.PDF", "Email:m1",
                              sender="orders@northfield.example", parties=[SUPPLIER])
        matching_po = attachment("gm://m2#a=1", "Attachment:match_po", (2026, 10, 2),
                                 "PO #PO5508.PDF", "Email:m2",
                                 sender="orders@northfield.example", parties=[SUPPLIER])
        short_po = attachment("gm://m3#a=1", "Attachment:short_po", (2026, 10, 2),
                              "VENDOR 507971.pdf", "Email:m3",
                              sender="orders@northfield.example", parties=[])
        pg = Pg([wrong_po, matching_po, short_po], [
            ("Attachment:wrong_po", "lead", mention("PO5508")),
            ("Attachment:match_po", "lead", mention("PO5508")),
            ("Attachment:short_po", "lead", mention("PO10")),
        ], holders={
            "PO5508": [(ROW, SUPPLIER, None, "portal")],
            "PO10": [("api://po/short@v1", "bc://vendors/other@v1", None, "portal")],
        })
        got = assess(pg, ["gm://m1#a=1", "gm://m2#a=1", "gm://m3#a=1"])
        self.assertEqual(got["gm://m1#a=1"].shown, rev.POSSIBLE)
        self.assertIn("different purchase order", got["gm://m1#a=1"].basis)
        self.assertEqual(got["gm://m2#a=1"].shown, rev.EVIDENCE)
        self.assertEqual(got["gm://m3#a=1"].shown, rev.POSSIBLE)
        self.assertIn("short number", got["gm://m3#a=1"].basis)
        so_root = rev.Root(frozenset({"SalesOrder:1"}), "sales_order", {"order_number": "OR1000142532"})
        self.assertIsNone(rev._filename_contradicts_root(
            so_root, rev.Doc("sp://ok", name="OR1000142532 2.A Packing Slip.pdf")))
        self.assertIsNotNone(rev._filename_contradicts_root(
            so_root, rev.Doc("sp://bad", name="Order #OR1000999999.PDF")))

    def test_a_file_reached_only_through_its_mail_and_naming_another_order_is_not_this_orders(self):
        """PO4344 (12-05) listed a Sidia "Commerical invoice PO-00212.pdf" attached to the same
        mail as its own POD: a file reached only by its message's firm link whose own name
        names another order is "in the same email", never this order's file; a sibling
        naming this order, or naming none, stays the order's."""
        sibling = attachment("gm://m1#a=2", "Attachment:other", (2026, 10, 2),
                             "Commerical invoice PO-00212.pdf", "Email:m1")
        own = attachment("gm://m1#a=1", "Attachment:own", (2026, 10, 2),
                         "250718-PO5508-POD.pdf", "Email:m1")
        plain = attachment("gm://m1#a=3", "Attachment:plain", (2026, 10, 2),
                           "packing list.pdf", "Email:m1")
        pg = Pg([sibling, own, plain], [("Email:m1", "verified", "[]")], holders={})
        got = assess(pg, ["gm://m1#a=2", "gm://m1#a=1", "gm://m1#a=3"])
        self.assertEqual(got["gm://m1#a=2"].shown, rev.POSSIBLE)
        self.assertIn("in the same email", got["gm://m1#a=2"].basis)
        self.assertEqual(got["gm://m1#a=1"].shown, rev.EVIDENCE)
        self.assertEqual(got["gm://m1#a=3"].shown, rev.EVIDENCE)

    def test_an_unknown_document_is_never_evidence(self):
        pg = Pg([], [])
        got = assess(pg, ["gm://gone"])
        self.assertEqual(got["gm://gone"].shown, rev.POSSIBLE)
        self.assertIn("could not be read", got["gm://gone"].basis)

    def test_every_listed_document_gets_one_verdict(self):
        # N=1/10/60: no document lost or doubled, one read per statement whatever N
        for n in (1, 10, 60):
            docs = [mail(f"gm://m{i}", f"Email:m{i}", (2026, 10, 2), [SUPPLIER])
                    for i in range(n)]
            pg = Pg(docs, [(f"Email:m{i}", "lead", mention("PO5508")) for i in range(n)],
                    people={f"Email:m{i}" for i in range(n)})
            got = assess(pg, [d[1] for d in docs])
            self.assertEqual(sorted(got), sorted(d[1] for d in docs))
            self.assertTrue(all(v.shown == rev.EVIDENCE for v in got.values()))
            self.assertLessEqual(len(pg.calls), 12)


class OnTheDocumentsTool(unittest.TestCase):
    """``plx.documents`` around a record: each listed document carries the verdict, read on
    the page pool (never the store's locked connection); a failed read says so on every
    document; a store without Postgres judges nothing."""

    def judge(self, conn, page, pool):
        from types import SimpleNamespace
        from unittest import mock
        from operating.ontology_tools_evidence import EvidenceTools
        tools = SimpleNamespace(store=SimpleNamespace(conn=conn))
        with mock.patch("operating.page_reads.pool_for", return_value=pool):
            EvidenceTools._judge_evidence(tools, ROOT, page)
        return page

    def test_verdicts_failures_and_no_postgres(self):
        import contextlib
        from types import SimpleNamespace

        class Pooled(Pg):
            def transaction(self):
                return contextlib.nullcontext()

        world = Pooled([mail("gm://a", "Email:a", (2026, 10, 2), [SUPPLIER])],
                       [("Email:a", "lead", mention("PO5508"))], people={"Email:a"})
        pool = SimpleNamespace(connection=lambda: contextlib.nullcontext(world))
        pg_store = SimpleNamespace(postgres=True, dsn="dbname=plx")
        got = self.judge(pg_store, [{"citation": "gm://a"}], pool)
        self.assertEqual(got[0]["evidence"]["shown"], rev.EVIDENCE)
        self.assertIn("SET TRANSACTION READ ONLY", world.calls)

        def broken():
            raise OSError("pool closed")
        got = self.judge(pg_store, [{"citation": "gm://a"}, {"citation": "gm://b"}],
                         SimpleNamespace(connection=broken))
        self.assertEqual({d["evidence"]["shown"] for d in got}, {rev.POSSIBLE})
        self.assertTrue(all("could not be checked (OSError)" in d["evidence"]["basis"]
                            for d in got))
        sqlite_store = SimpleNamespace(postgres=False, dsn=None)
        self.assertNotIn("evidence", self.judge(sqlite_store, [{"citation": "gm://a"}],
                                                pool)[0])


class Identity(unittest.TestCase):
    def test_a_po_is_shown_by_the_number_its_supplier_quotes(self):
        row = {"po_number": "PO100439", "supplier_po_number": "PO5508",
               "supplier": "Actera Ingredients", "source_systems": "filemaker,portal"}
        self.assertEqual(ri.display("purchase_order", row),
                         {"number": "PO5508", "also": "PO100439",
                          "counterparty": "Actera Ingredients", "systems": "FileMaker, Portal"})
        self.assertEqual(ri.label("purchase_order", row),
                         "PO5508 · Actera Ingredients (FileMaker, Portal; also PO100439)")
        bc_only = {"po_number": "PO106001", "supplier_po_number": None, "supplier": "X",
                   "source_systems": "bc"}
        self.assertEqual(ri.number("purchase_order", bc_only), "PO106001")

    def test_display_suppresses_self_alias_and_deduplicates_case_insensitively(self):
        same_case = {"po_number": "PO100414", "supplier_po_number": "PO100414",
                     "supplier": "Actera", "source_systems": "bc,portal"}
        self.assertIsNone(ri.display("purchase_order", same_case)["also"])

        diff_case = {"po_number": "PO100414", "supplier_po_number": "po100414",
                     "supplier": "Actera", "source_systems": "bc,portal"}
        self.assertIsNone(ri.display("purchase_order", diff_case)["also"])

        bare_vs_prefix = {"po_number": "PO100414", "supplier_po_number": "100414",
                          "supplier": "Actera", "source_systems": "bc,portal"}
        self.assertIsNone(ri.display("purchase_order", bare_vs_prefix)["also"])

        spaced_vs_compact = {"po_number": "PO100414", "supplier_po_number": "PO 100414",
                             "supplier": "Actera", "source_systems": "bc,portal"}
        self.assertIsNone(ri.display("purchase_order", spaced_vs_compact)["also"])

        genuine_alt = {"po_number": "PO100414", "supplier_po_number": "PO5482",
                       "supplier": "Actera", "source_systems": "filemaker,portal"}
        self.assertEqual(ri.display("purchase_order", genuine_alt)["number"], "PO5482")
        self.assertEqual(ri.display("purchase_order", genuine_alt)["also"], "PO100414")

        portal_word = {"po_number": "PORTAL100", "supplier_po_number": "RTAL100",
                       "supplier": "Actera", "source_systems": "portal"}
        self.assertEqual(ri.display("purchase_order", portal_word)["also"], "PORTAL100")

    def test_one_number_two_counterparties_is_two_records(self):
        self.assertTrue(ri.shared([{"counterparty": "a"}, {"counterparty": "b"}]))
        self.assertFalse(ri.shared([{"counterparty": "a"}, {"counterparty": "a"}]))
        # a lot number is one record within its item; a supplier's invoice number within
        # that supplier (two suppliers' INV-1 are two records, one supplier's twice is not)
        self.assertFalse(ri.shared([{"counterparty": None, "handle": "l1", "scope": "R-1"},
                                    {"counterparty": None, "handle": "l2", "scope": "R-2"}]))
        self.assertFalse(ri.shared([{"counterparty": "s1", "handle": "i1", "scope": "s1"},
                                    {"counterparty": "s2", "handle": "i2", "scope": "s2"}]))
        self.assertTrue(ri.shared([{"counterparty": "s1", "handle": "i1", "scope": "s1"},
                                   {"counterparty": "s1", "handle": "i3", "scope": "s1"}]))
        self.assertEqual(ri.kind_of(ROOT), "purchase_order")
        self.assertIsNone(ri.kind_of("Email:x"))


class RootOfRowLookup(unittest.TestCase):
    """``root_of_row`` always scopes ``biz.lineage`` by ``view = ANY(...)`` to hit the
    ``(view, handle)`` primary key, and resolves ``object_id`` inputs via the
    ``lineage_object_ids`` GIN index instead of returning ``None``."""

    def test_handle_lookup_always_scopes_views_and_hits_pkey(self):
        calls = []

        class FakePg:
            def execute(self, sql, params):
                calls.append((sql, dict(params)))

                class Cur:
                    def fetchall(self_inner):
                        if sql == rev.ROW_ROOT_SQL:
                            return [("purchase_orders", [
                                'PurchaseOrderLine:portal.line:{"id":"l1"}',
                                'PurchaseOrder:portal.app_purchase_order:{"id":"synth-po-1"}',
                            ])]
                        return []
                return Cur()

        got = rev.root_of_row(FakePg(), "api://public.app_purchase_order/synth-po-1@v1")
        self.assertEqual(got, 'PurchaseOrder:portal.app_purchase_order:{"id":"synth-po-1"}')
        self.assertEqual(len(calls), 1)
        sql, params = calls[0]
        self.assertIn("view = ANY(%(views)s)", sql)
        self.assertIn("purchase_orders", params["views"])

    def test_object_id_lookup_uses_gin_index_and_resolves_root(self):
        calls = []
        oid = 'PurchaseOrder:portal.app_purchase_order:{"id":"synth-po-2"}'

        class FakePg:
            def execute(self, sql, params):
                calls.append((sql, dict(params)))

                class Cur:
                    def fetchall(self_inner):
                        if sql == rev.ROW_ROOT_OID_SQL:
                            return [("purchase_orders", [oid])]
                        return []
                return Cur()

        got = rev.root_of_row(FakePg(), oid)
        self.assertEqual(got, oid)
        self.assertEqual(len(calls), 1)
        sql, params = calls[0]
        self.assertEqual(sql, rev.ROW_ROOT_OID_SQL)
        self.assertIn("object_ids @> ARRAY[%(h)s]::text[]", sql)
        self.assertIn("view = ANY(%(views)s)", sql)
        self.assertEqual(params["h"], oid)


class ReceiptAndLeadPoLinkGuardTests(unittest.TestCase):
    def test_personal_expense_receipts_are_non_business_unless_order_numbered(self):
        self.assertTrue(rev.is_non_business_artifact(
            "2026-02-11_Alex Morgan Receipt_v01.pdf",
            "/Expenses/2026-02-11_Alex Morgan Receipt_v01.pdf",
        ))
        self.assertTrue(rev.is_non_business_artifact(
            "Uber Receipt 2026-03-01.pdf",
            "/01_Clients_Projects/Acme_Labs/Uber Receipt 2026-03-01.pdf",
        ))
        self.assertFalse(rev.is_non_business_artifact(
            "OR1000152132 Receipt.pdf",
            "/Expenses/OR1000152132 Receipt.pdf",
        ))

    def test_unnumbered_receipt_on_lead_link_cannot_promote_by_folder_alone(self):
        lead_receipt = sp_file(
            "sp://lead-rcpt", "SharePointFile:lead-rcpt", (2026, 10, 9),
            "/Suppliers/Actera Ingredients/2026-02-11_INV_Alex Morgan Receipt_v01.pdf",
        )
        corroborated_receipt = sp_file(
            "sp://corr-rcpt", "SharePointFile:corr-rcpt", (2026, 10, 9),
            "/01_Clients_Projects/Other_Client/2026-02-11_INV_Jordan Casey Receipt_v01.pdf",
        )
        pg = Pg([lead_receipt, corroborated_receipt], [
            ("SharePointFile:lead-rcpt", "lead", mention("PO5508")),
            ("SharePointFile:corr-rcpt", "corroborated", mention("PO5508")),
        ])
        got = assess(pg, ["sp://lead-rcpt", "sp://corr-rcpt"])
        self.assertEqual(got["sp://lead-rcpt"].shown, rev.POSSIBLE)
        self.assertEqual(got["sp://corr-rcpt"].shown, rev.EVIDENCE)

    def test_contradictory_lead_po_link_blocks_mismatched_customer_po_lead_only(self):
        self.assertTrue(rev.contradictory_lead_po_link(
            "CustomerPoDocument.for_purchase_order", "lead",
            "PO30009804", "PO236", {"po_number": "PO236", "fm_po_number": "PO236"},
        ))
        self.assertFalse(rev.contradictory_lead_po_link(
            "CustomerPoDocument.for_purchase_order", "corroborated",
            "PO30009804", "PO236", {"po_number": "PO236"},
        ))
        self.assertFalse(rev.contradictory_lead_po_link(
            "CustomerPoDocument.for_purchase_order", "lead",
            "PO5148", "PO100083", {"po_number": "PO100083", "fm_po_number": "PO5148"},
        ))
        self.assertTrue(rev.contradictory_lead_po_link(
            "CertificateOfAnalysis.for_purchase_order", "lead",
            "PO30009804", "PO236", {"po_number": "PO236"},
        ))
        self.assertFalse(rev.contradictory_lead_po_link(
            "PurchaseOrder.same_record_as", "lead",
            "PO30009804", "PO236", {"po_number": "PO236"},
        ))


if __name__ == "__main__":
    unittest.main()


class MachineFoldersAreNotBusinessFiles(unittest.TestCase):
    """12-05: a SharePoint ``WebPartCache`` file (JSON a page keeps for itself) was an Ask
    source and a record's file. A file in a folder a system keeps for itself (hidden, or
    named as a cache) is a system artifact, whatever its own name; a business folder whose
    name only contains the letters is not."""

    def test_cache_and_hidden_folders(self):
        from operating import record_evidence as rev
        for path in ("/WebPartCache/2516a1ec.txt", "/Lists/PersonalCacheLibrary/x/a.pdf",
                     "/cache/a.pdf", "/.sync/a.xlsx"):
            self.assertTrue(rev.is_system_artifact(path.rsplit("/", 1)[1], path), path)
        # a business folder whose name holds the word among others (12-05 review)
        for path in ("/Cachet Products/PO 5563.pdf", "/Shared Documents/QC/COA 14780.pdf",
                     "/Suppliers/Cache Creek Supplies/quote.pdf"):
            self.assertFalse(rev.is_system_artifact(path.rsplit("/", 1)[1], path), path)
