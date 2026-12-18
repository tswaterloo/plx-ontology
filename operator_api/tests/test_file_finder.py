"""Finding files (``/api/files``) and opening one (``/api/files/original``) through the app's
routes: a reader is listed only the files their own host's item gate lets them open (a refused
file is neither listed nor counted, a gate failure is said, never "no files"), the same content
sent many times is one file shown as the newest copy the reader may open, paging reaches every
file with none lost or repeated, a short word is refused in words, and the original opens only
for a reader who may open it (a PDF inline, a page a browser could run only as a download).

SYNTHETIC candidates, gate and files: no store, no host. Evidence label: ``isolated-fixture``.
"""
from __future__ import annotations

import unittest
from urllib.parse import quote

from fastapi.testclient import TestClient

from operating.session_identity import CHANNEL_CONSOLE, fixture_session
from operator_api import file_finder
from operator_api.app import create_app
from operator_api.auth import DevAuth
from operator_api.mock import MockBackend

ALICE = ("alice@petrasoap.com", "11111111-1111-4111-8111-111111111111")
BOB = ("bob@petrasoap.com", "22222222-2222-4222-8222-222222222222")
D1 = "a" * 64
D2 = "b" * 64


def mail(n: int, digest: str, name: str, at: str, box: str = "box") -> tuple:
    h = f"graph-mail://{box}/m{n}#attachment=a{n}&sha256={digest}"
    return (file_finder.MAIL, h, name, "application/pdf", 1000 + n, at, box, digest)


def sp(n: int, name: str, at: str) -> tuple:
    return (file_finder.SHAREPOINT, f"sharepoint://drive/item{n}@%22v1%22", name,
            "application/pdf", 2000 + n, at, f"/QA/COA/{name}", None)


def client_for(backend, who) -> TestClient:
    session = fixture_session("plx", ["staff:demo"], channel=CHANNEL_CONSOLE,
                              subject_email=who[0], subject_oid=who[1])
    client = TestClient(create_app(backend, DevAuth(lambda: session, mode="mock"),
                                   secure_cookie=False), base_url="http://testserver")
    assert client.post("/api/auth/dev-login", json={}).status_code == 200
    return client


class Finder(unittest.TestCase):
    def setUp(self) -> None:
        file_finder._KEPT.clear()
        self.addCleanup(file_finder._KEPT.clear)
        self.rows: list[tuple] = []
        self.asked: list[tuple[str, dict]] = []
        self.allowed: dict[str, set[str]] = {}     # subject oid -> handles the gate allows
        self.failing: set[str] = set()
        b = self.backend = MockBackend()

        self.days: dict[str, str] = {}

        def candidates(sql, params):
            if sql == file_finder.DAYS_SQL:
                return [(h, self.days[h]) for h in params["messages"] if h in self.days]
            self.asked.append((sql, params))
            return list(self.rows)

        def gate(reader, handles):
            mine = self.allowed.get(reader.session.subject_oid or "", set())
            return ([h for h in handles if h in mine and h not in self.failing],
                    [h for h in handles if h in self.failing])
        b.file_candidates = candidates
        b.file_gate = gate

    def files(self, who, **params) -> dict:
        r = client_for(self.backend, who).get("/api/files", params=params)
        self.assertEqual(r.status_code, 200, r.text)
        return r.json()

    def test_only_what_the_reader_may_open_is_listed_or_counted(self) -> None:
        self.rows = [mail(1, D1, "Glycerin - COA.pdf", "2026-11-20T10:00:00+00:00", "alicebox"),
                     sp(2, "COA Glycerine 99.7 lot 4411.pdf", "2026-11-10T10:00:00+00:00"),
                     mail(3, D2, "Glycerin COA secret.pdf", "2026-11-01T10:00:00+00:00", "bobbox")]
        self.allowed = {ALICE[1]: {self.rows[0][1], self.rows[1][1]}, BOB[1]: {self.rows[2][1]}}
        self.backend.file_held = lambda hs: {h: "text_only" if "m1" in h else "held" for h in hs}
        alice = self.files(ALICE, q="COA glycerin")
        # only its text was kept: said, and never offered as a file to view
        self.assertEqual([(i["original"], i["viewable"]) for i in alice["items"]],
                         [("text_only", False), ("held", True)])
        self.assertEqual([i["name"] for i in alice["items"]],
                         ["Glycerin - COA.pdf", "COA Glycerine 99.7 lot 4411.pdf"])
        self.assertEqual((alice["total"], alice["more"], alice["status"]), (2, False, "ok"))
        self.assertNotIn("secret", str(alice))
        bob = self.files(BOB, q="COA glycerin")
        self.assertEqual([i["name"] for i in bob["items"]], ["Glycerin COA secret.pdf"])
        self.assertEqual(bob["total"], 1)
        self.assertNotIn("4411", str(bob))
        hit = alice["items"][1]
        self.assertEqual((hit["kind"], hit["system"], hit["folder"], hit["viewable"]),
                         ("sharepoint_file", "SharePoint", "/QA/COA", True))
        self.assertEqual(hit["file_url"], "/api/files/original?handle=" + quote(hit["handle"], safe=""))
        # every word is a bound parameter matched as text, never a pattern
        sql, params = self.asked[0]
        self.assertNotIn("glycerin", sql.lower())
        self.assertEqual(params, {"w0": "%coa%", "w1": "%glycerin%"})
        self.assertEqual(file_finder._like("50%_x"), "%50\\%\\_x%")

    def test_each_listed_file_carries_its_own_systems_link_only_where_it_opens(self) -> None:
        """12-16 measure: a search and a record's files never offered Outlook or SharePoint
        (only the "went out as" list did). Every list now carries the one resolver's link for
        the reader: a SharePoint file whose permissions name them, none for one that does not,
        none for an attachment in another person's mailbox."""
        import json
        import sqlite3
        import tempfile
        from pathlib import Path
        with tempfile.TemporaryDirectory() as d:
            (Path(d) / "sharepoint-capture").mkdir()
            db = sqlite3.connect(Path(d) / "sharepoint-capture" / "capture.db")
            db.execute("CREATE TABLE items (version_id INTEGER PRIMARY KEY, l1_handle TEXT, drive_id TEXT,"
                       " item_id TEXT, record TEXT, source_acl TEXT, superseded_at TEXT)")
            for n, granted in ((1, [ALICE[0]]), (2, ["sitegroup:5"])):
                db.execute("INSERT INTO items VALUES (?,?,?,?,?,?,NULL)", (
                    n, f"sharepoint://drive/item{n}@%22v1%22", "drive", f"item{n}",
                    json.dumps({"webUrl": f"https://petra.sharepoint.example/sites/QA/COA/f{n}.pdf"}),
                    json.dumps({"status": "read", "identities": granted})))
            db.commit()
            db.close()
            self.backend.state_dir = d
            self.rows = [sp(1, "COA lot 1.pdf", "2026-11-12T10:00:00+00:00"),
                         sp(2, "COA lot 2.pdf", "2026-11-11T10:00:00+00:00"),
                         mail(3, D1, "COA lot 3.pdf", "2026-11-10T10:00:00+00:00", "bobbox")]
            self.allowed = {ALICE[1]: {r[1] for r in self.rows}}
            got = {i["name"]: (i["external_url"], i["external_label"])
                   for i in self.files(ALICE, q="COA lot")["items"]}
        self.assertEqual(got, {
            "COA lot 1.pdf": ("https://petra.sharepoint.example/sites/QA/COA/f1.pdf", "Open in SharePoint"),
            "COA lot 2.pdf": (None, None),     # granted only through a site group: not known to open
            "COA lot 3.pdf": (None, None)})    # another person's mailbox: their copy is dead here

    def test_a_signature_picture_is_listed_only_when_its_extension_is_typed(self) -> None:
        """12-15 trust watch: signature images (image003.png, one digest in 155,695 messages)
        were listed as files. A mail attachment whose bytes are a picture of a mail's layout
        (``mail_layout``, by digest) is not listed by a name search; typing its extension
        reaches it, and the same name with other bytes (a pasted screenshot) stays listed."""
        logo = "c" * 64
        self.rows = [mail(1, logo, "image003.png", "2026-11-20T10:00:00+00:00"),
                     mail(2, D1, "image003.png", "2026-11-21T10:00:00+00:00")]
        self.allowed = {ALICE[1]: {r[1] for r in self.rows}}
        asked: list[list[str]] = []
        self.backend.file_layout = lambda digests: asked.append(list(digests)) or \
            {d for d in digests if d == logo}
        got = self.files(ALICE, q="image003")
        self.assertEqual([i["handle"] for i in got["items"]], [self.rows[1][1]])
        self.assertEqual(got["total"], 1)
        self.assertEqual(asked[-1], sorted({logo, D1}))
        typed = self.files(ALICE, q="image003 .png")
        self.assertEqual(sorted(i["handle"] for i in typed["items"]),
                         sorted(r[1] for r in self.rows))

    def test_a_name_holding_the_words_ranks_before_a_word_inside_another(self) -> None:
        self.rows = [mail(1, D1, "ETHYLHEXYLGLYCERIN------COA.pdf", "2026-11-25T10:00:00+00:00"),
                     sp(2, "spec.pdf", "2026-11-24T10:00:00+00:00"),
                     mail(3, D2, "Glycerin - COA.pdf", "2026-10-01T10:00:00+00:00")]
        self.rows[1] = self.rows[1][:6] + ("/QA/Glycerin COA/spec.pdf", None)
        self.allowed = {ALICE[1]: {r[1] for r in self.rows}}
        got = self.files(ALICE, q="glycerin coa")
        self.assertEqual([i["name"] for i in got["items"]],
                         ["Glycerin - COA.pdf", "spec.pdf", "ETHYLHEXYLGLYCERIN------COA.pdf"])

    def test_a_mail_attachments_day_is_its_messages_read_for_the_page_only(self) -> None:
        row = mail(1, D1, "COA a.pdf", None)
        self.rows = [row]
        self.allowed = {ALICE[1]: {row[1]}}
        self.days = {row[1].split("#", 1)[0]: "2026-11-30T15:00:00+00:00"}
        got = self.files(ALICE, q="coa")
        self.assertEqual(got["items"][0]["at"], "2026-11-30T15:00:00+00:00")
        # the word search reads no day per candidate; a record's few files are read with theirs
        self.assertNotIn("biz.emails", self.asked[0][0])
        self.assertIn("biz.emails", file_finder.record_sql())

    def test_one_file_for_many_copies_shown_as_the_newest_the_reader_may_open(self) -> None:
        self.rows = [mail(1, D1, "SDS Euxyl.pdf", "2026-11-20T10:00:00+00:00", "ceo"),
                     mail(2, D1, "SDS Euxyl.pdf", "2026-11-15T10:00:00+00:00", "luis"),
                     mail(3, D1, "SDS Euxyl.pdf", "2026-10-01T10:00:00+00:00", "luis")]
        self.allowed = {BOB[1]: {self.rows[1][1], self.rows[2][1]}}
        got = self.files(BOB, q="sds euxyl")
        self.assertEqual([i["handle"] for i in got["items"]], [self.rows[1][1]])
        self.assertEqual(got["total"], 1)

    def test_paging_reaches_every_file_once(self) -> None:
        for n in (1, 10, 60):
            file_finder._KEPT.clear()
            self.rows = [mail(i, f"{i:064x}", f"COA lot {i}.pdf",
                              f"2026-11-{1 + i % 28:02d}T{i % 24:02d}:00:00+00:00")
                         for i in range(n * 2)]
            # every other file is someone else's: refused files never fill a page
            self.allowed = {ALICE[1]: {r[1] for i, r in enumerate(self.rows) if i % 2 == 0}}
            seen, cursor, pages = [], "", 0
            while True:
                got = self.files(ALICE, q="coa lot", limit=25, **({"cursor": cursor} if cursor else {}))
                seen += [i["handle"] for i in got["items"]]
                pages += 1
                self.assertLessEqual(len(got["items"]), 25)
                if not got["more"]:
                    break
                cursor = got["next"]
            self.assertEqual(len(seen), n, n)
            self.assertEqual(len(set(seen)), n, n)
            self.assertEqual(set(seen), self.allowed[ALICE[1]])
            self.assertEqual(pages, max(1, -(-n // 25)), n)

    def test_a_gate_failure_is_said_never_an_empty_list(self) -> None:
        self.rows = [mail(1, D1, "COA a.pdf", "2026-11-20T10:00:00+00:00"),
                     mail(2, D2, "COA b.pdf", "2026-11-19T10:00:00+00:00")]
        self.allowed = {ALICE[1]: {self.rows[0][1], self.rows[1][1]}}
        self.failing = {self.rows[1][1]}
        got = self.files(ALICE, q="coa")
        self.assertEqual([i["name"] for i in got["items"]], ["COA a.pdf"])
        self.assertEqual(got["status"], "partial")
        self.assertIn("left out", got["why"])

    def test_no_host_to_decide_is_unavailable_not_empty(self) -> None:
        self.rows = [mail(1, D1, "COA a.pdf", "2026-11-20T10:00:00+00:00")]
        del self.backend.file_gate
        r = client_for(self.backend, ALICE).get("/api/files", params={"q": "coa"})
        self.assertEqual(r.status_code, 503)
        self.assertEqual(r.json()["error"]["code"], "files_unavailable")

    def test_inputs_fail_closed(self) -> None:
        got = self.files(ALICE, q="a 5")
        self.assertEqual((got["status"], got["items"]), ("invalid", []))
        self.assertIn("2 letters", got["why"])
        c = client_for(self.backend, ALICE)
        self.assertEqual(c.get("/api/files").status_code, 422)
        self.assertEqual(c.get("/api/files", params={"q": "coa", "record": "api://x"}).status_code, 422)
        self.assertEqual(c.get("/api/files", params={"q": "coa", "cursor": "x1"}).status_code, 422)

    def test_two_letter_queries_work_and_rank_exact_codes_newest_first(self) -> None:
        for code in ("PO", "SO", "AR", "AP", "QA", "QC"):
            file_finder._KEPT.clear()
            self.rows = [
                mail(1, D1, f"{code} 100439.pdf", "2020-05-01T10:00:00+00:00"),
                mail(2, D2, f"{code} 100999.pdf", "2026-11-28T10:00:00+00:00"),
                sp(3, f"Report_{code.lower()}x_notes.pdf", "2026-12-01T10:00:00+00:00"),
            ]
            self.allowed = {ALICE[1]: {r[1] for r in self.rows}}
            got = self.files(ALICE, q=code)
            self.assertEqual(got["status"], "ok", code)
            self.assertEqual([i["name"] for i in got["items"][:2]],
                             [f"{code} 100999.pdf", f"{code} 100439.pdf"], code)

    def test_recency_sorts_2026_above_2020_and_populates_mail_context(self) -> None:
        m_old = mail(1, D1, "COA.pdf", None)
        m_new = mail(2, D2, "COA.pdf", None)
        self.rows = [m_old, m_new]
        self.allowed = {ALICE[1]: {m_old[1], m_new[1]}}

        def candidates_with_ctx(sql, params):
            if sql == file_finder.DAYS_SQL:
                return [
                    (m_old[1].split("#", 1)[0], "2020-05-10T10:00:00+00:00",
                     "Lot 1001 Glycerin COA", "lab@supplier-a.example"),
                    (m_new[1].split("#", 1)[0], "2026-11-29T15:00:00+00:00",
                     "Lot 9982 Ceramide COA", "qa@supplier-b.example"),
                ]
            return list(self.rows)

        self.backend.file_candidates = candidates_with_ctx
        got = self.files(ALICE, q="coa")
        self.assertEqual(got["status"], "ok")
        self.assertEqual([i["at"] for i in got["items"]],
                         ["2026-11-29T15:00:00+00:00", "2020-05-10T10:00:00+00:00"])
        self.assertEqual(got["items"][0]["subject"], "Lot 9982 Ceramide COA")
        self.assertEqual(got["items"][0]["sender"], "qa@supplier-b.example")
        self.assertIn("Lot 9982 Ceramide COA", got["items"][0]["context"])
        self.assertIn("qa@supplier-b.example", got["items"][0]["context"])

    def test_search_excludes_system_and_instrument_artifacts_and_ranks_dated_mail_above_old_sp(self) -> None:
        m_coa = mail(1, D1, "Glycerin COA 2026.pdf", None)
        s_old_coa = sp(2, "Glycerin COA 2020.pdf", "2020-04-01T10:00:00+00:00")
        s_ts = (file_finder.SHAREPOINT, "sharepoint://drive/item3@%22v1%22",
                "resync-coa.ts", "application/octet-stream", 500, "2026-12-01T10:00:00+00:00",
                "/Documents/plx-customer-portal/portal/tmp/resync-coa.ts", None)
        s_opus = (file_finder.SHAREPOINT, "sharepoint://drive/item4@%22v1%22",
                  "Glycerin COA Lot 1.0", "application/octet-stream", 9000, "2026-12-01T10:00:00+00:00",
                  "/Bruker/OPUS_8.2.28/DATA/MEAS/Glycerin COA Lot 1.0", None)
        s_log = (file_finder.SHAREPOINT, "sharepoint://drive/item5@%22v1%22",
                 "coa_sync.log", "application/octet-stream", 800, "2026-12-01T10:00:00+00:00",
                 "/Documents/plx-customer-portal/tmp/sync_logs/coa_sync.log", None)
        s_personal = (file_finder.SHAREPOINT, "sharepoint://drive/item6@%22v1%22",
                      "Glycerin COA Receipt.pdf", "application/pdf", 900, "2026-12-01T10:00:00+00:00",
                      "/Personal/_Archive/Glycerin COA Receipt.pdf", None)
        s_email_png = (file_finder.SHAREPOINT, "sharepoint://drive/item7@%22v1%22",
                       "Glycerin_COA_Email.png", "image/png", 1200, "2026-12-01T10:00:00+00:00",
                       "/Quote Examples/Glycerin_COA_Email.png", None)
        self.rows = [s_old_coa, m_coa, s_ts, s_opus, s_log, s_personal, s_email_png]
        self.allowed = {ALICE[1]: {r[1] for r in self.rows}}
        self.days = {m_coa[1].split("#", 1)[0]: "2026-11-30T15:00:00+00:00"}
        got = self.files(ALICE, q="glycerin coa")
        self.assertEqual([i["name"] for i in got["items"]],
                         ["Glycerin COA 2026.pdf", "Glycerin COA 2020.pdf"])
        self.assertEqual(got["items"][0]["at"], "2026-11-30T15:00:00+00:00")

    def test_files_linked_to_a_record(self) -> None:
        # only the record's evidence (record_evidence): a file that only mentions it (a
        # screenshot citing a number two suppliers' orders carry) or a non-mirror system file
        # is not its file; the list says how many were left out, never silently. Internal
        # mirror .log dumps (po_gold_mirror_*.log / po_mirror_*.log) are excluded up front.
        self.rows = [mail(1, D1, "PO5563 confirmation.pdf", "2026-11-20T10:00:00+00:00"),
                     sp(2, "po_mirror_1105.log", "2026-11-05T10:00:00+00:00"),
                     sp(3, "forecast.png", "2026-11-03T10:00:00+00:00"),
                     sp(4, "config.json", "2026-11-04T10:00:00+00:00")]
        self.allowed = {ALICE[1]: {r[1] for r in self.rows}}
        judged = []

        def evidence(record, handles):
            judged.append((record, sorted(handles)))
            return {self.rows[0][1]: {"shown": "evidence"}, self.rows[2][1]: {"shown": "possible"},
                    self.rows[3][1]: {"shown": "left_out"}}
        self.backend.file_evidence = evidence
        got = self.files(ALICE, record="api://public.app_purchase_order/x")
        self.assertEqual([i["name"] for i in got["items"]], ["PO5563 confirmation.pdf"])
        self.assertIn("2 more files mention it", got["why"])
        # a reader who may open only the record's own file is told of no other
        self.allowed = {ALICE[1]: {self.rows[0][1]}}
        file_finder._KEPT.clear()
        got = self.files(ALICE, record="api://public.app_purchase_order/x")
        self.assertEqual([i["name"] for i in got["items"]], ["PO5563 confirmation.pdf"])
        self.assertIsNone(got["why"])
        expected_judged = sorted(r[1] for r in (self.rows[0], self.rows[2], self.rows[3]))
        self.assertEqual(judged[0], ("api://public.app_purchase_order/x", expected_judged))
        sql, params = self.asked[-1]
        # by record at any data version (a reload moves every version; the links keep theirs)
        self.assertIn("plx_ops.record_keys(a.records) && ", sql)
        self.assertIn("plx_ops.record_keys(s.records) && ", sql)
        self.assertEqual(params["record"], "api://public.app_purchase_order/x")
        # no verdict (unread): nothing listed as the record's
        self.backend.file_evidence = lambda record, handles: {}
        file_finder._KEPT.clear()
        self.assertEqual(self.files(ALICE, record="api://public.app_purchase_order/x")["items"], [])

    def test_for_record_excludes_mirror_logs_and_resolves_object_id(self) -> None:
        mirror_1 = (file_finder.SHAREPOINT, "sharepoint://drive/m1@v1",
                    "po_gold_mirror_20261105_164345.log", "text/plain", 400,
                    "2026-11-05T16:43:45+00:00",
                    "/Documents/plx-customer-portal/tmp/sync_logs/po_gold_mirror_20261105_164345.log",
                    None)
        mirror_2 = (file_finder.SHAREPOINT, "sharepoint://drive/m2@v1",
                    "gold_etl_20261106_020002.log", "text/plain", 500,
                    "2026-11-06T02:00:02+00:00",
                    "/Documents/plx-customer-portal/tmp/sync_logs/gold_etl_20261106_020002.log",
                    None)
        self.rows = [mirror_1, mirror_2]
        self.allowed = {ALICE[1]: {mirror_1[1], mirror_2[1]}}
        called = []

        def evidence(record, handles):
            called.append((record, list(handles)))
            return {}
        self.backend.file_evidence = evidence
        oid = 'PurchaseOrder:portal.app_purchase_order:{"id":"synth-po-5482"}'
        got = self.files(ALICE, record=oid)
        self.assertEqual(got["items"], [])
        self.assertIsNone(got["why"])
        self.assertEqual(called, [(oid, [])])
        sql, params = self.asked[-1]
        self.assertIn("object_ids @> ARRAY[%(record)s]::text[]", sql)
        self.assertEqual(params["record"], oid)


class Original(unittest.TestCase):
    def setUp(self) -> None:
        self.backend = b = MockBackend()
        self.opens: dict[str, tuple] = {}

        def attachment(reader, handle):
            return self.opens.get(handle) if reader.session.subject_oid == ALICE[1] else None
        b._pw_mail_attachment = attachment
        b._pw_doc_bytes = lambda reader, handle: None
        b._pw_doc_text = lambda reader, handle: None

    def get(self, who, handle, **extra):
        return client_for(self.backend, who).get("/api/files/original",
                                                 params={"handle": handle, **extra})

    def test_a_pdf_opens_inline_for_its_reader_only(self) -> None:
        h = "graph-mail://box/m1#attachment=a1&sha256=" + D1
        self.opens[h] = ("Glycerin - COA.pdf", b"%PDF-1.4 fixture", None)
        r = self.get(ALICE, h)
        self.assertEqual(r.status_code, 200)
        self.assertEqual(r.content, b"%PDF-1.4 fixture")
        self.assertEqual(r.headers["content-type"], "application/pdf")
        self.assertTrue(r.headers["content-disposition"].startswith("inline;"))
        self.assertEqual(r.headers["x-content-type-options"], "nosniff")
        self.assertIn("sandbox", r.headers["content-security-policy"])
        self.assertTrue(self.get(ALICE, h, download="true").headers["content-disposition"]
                        .startswith("attachment;"))
        other = self.get(BOB, h)
        self.assertEqual(other.status_code, 404)
        self.assertNotIn(b"PDF", other.content)

    def test_a_page_a_browser_could_run_is_only_a_download(self) -> None:
        h = "graph-mail://box/m2#attachment=a2&sha256=" + D2
        self.opens[h] = ("notes.html", b"<script>alert(1)</script>", None)
        r = self.get(ALICE, h)
        self.assertEqual(r.headers["content-type"], "application/octet-stream")
        self.assertTrue(r.headers["content-disposition"].startswith("attachment;"))

    def test_text_only_is_said_and_other_handles_are_not_found(self) -> None:
        h = "graph-mail://box/m3#attachment=a3&sha256=" + D1
        self.opens[h] = ("scan.pdf", None, "the text kept")
        r = self.get(ALICE, h)
        self.assertEqual((r.status_code, r.json()["error"]["code"]), (410, "original_not_held"))
        self.assertEqual(self.get(ALICE, "api://public.app_purchase_order/x").status_code, 404)
        self.assertEqual(self.get(ALICE, "graph-mail://box/m9#attachment=zz&sha256=" + D2)
                         .status_code, 404)


if __name__ == "__main__":
    unittest.main()


class HostGate(unittest.TestCase):
    """``plx.page``'s ``items_gate``: each handle decided by the host's own ``_item_decision``
    after one read-ahead; a failing decision is said apart, never allowed; any other input refused."""

    def reads(self, decide):
        from operating.page_reads import PageReads

        class Base:
            item_gate = object()
            ahead: list = []

            def prefetch_items(self, actor, handles):
                self.ahead.append(list(handles))

            def _item_decision(self, actor, handle):
                return decide(actor, handle)
        base = Base()
        return PageReads(base), base

    def test_decides_each_handle_with_the_hosts_gate(self) -> None:
        reads, base = self.reads(lambda actor, h: None if h.endswith("x") else h.endswith("ok"))
        got = reads.call({"items_gate": ["sharepoint://a/ok", "sharepoint://b/no",
                                         "graph-mail://c/x"]}, "actor")
        self.assertEqual(got, {"allowed": ["sharepoint://a/ok"], "failed": ["graph-mail://c/x"]})
        self.assertEqual(base.ahead, [["sharepoint://a/ok", "sharepoint://b/no", "graph-mail://c/x"]])

    def test_other_inputs_fail_closed(self) -> None:
        from operating.page_reads import ITEMS_GATE_MOST, PageReads
        reads, _ = self.reads(lambda actor, h: True)
        for bad in ({"items_gate": "sharepoint://a"}, {"items_gate": [1]},
                    {"items_gate": ["x"], "more": 1},
                    {"items_gate": ["h"] * (ITEMS_GATE_MOST + 1)}):
            self.assertEqual(reads.call(bad, "actor")["error"]["code"], "invalid_request", bad)
        self.assertEqual(PageReads(None).call({"items_gate": ["x"]}, "actor")["error"]["code"],
                         "not_served")
