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

    def __init__(self, docs, links, *, holders=None, folders=None, people=(), row=None):
        self.docs, self.links = docs, links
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


if __name__ == "__main__":
    unittest.main()
