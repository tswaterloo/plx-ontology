"""The company's org chart and access workbook as notebook notes (``operator_api.org_document``):
role cards about each person with the chart's own status, open seats and framing about the
org, aliases and account facts every colleague reads, access and credentials only the owner
reads (through every reader of notes), key ids never read, and a re-load that keeps,
replaces or retires notes by what the newer version says. Evidence: isolated-fixture."""

from __future__ import annotations

import contextlib
import io
import json
import time
import unittest
import zipfile
from pathlib import Path
from unittest import mock
from xml.sax.saxutils import escape

from operator_api import feedback as fb
from operator_api import notebook as nb
from operator_api import org_document as od
from operator_api.tests.test_feedback import Grants, client_for
from operator_api.tests import test_notebook as tn   # its TestCases stay out of this module

ANA, BEN, CAL = ("aaaaaaaa-0000-4000-8000-00000000000a", "bbbbbbbb-0000-4000-8000-00000000000b",
                 "cccccccc-0000-4000-8000-00000000000c")
KEY_ID = "AKIA" + "QX7EXAMPLE0KEY12"          # a planted access-key id (never a real one)
USER_ID = "AIDA" + "QX7EXAMPLEUSER0001"
ARN = "arn:aws:iam::000000000000:user/ana_l"


def directory(extra=()):
    return od.Directory([
        {"name": "Ana Lima", "email": "ana@example-soap.test", "person_id": ANA,
         "active": True, "manager_email": "ben@example-soap.test"},
        {"name": "Ben Ortiz", "email": "ben@example-soap.test", "person_id": BEN,
         "active": True, "manager_email": None},
        {"name": "Cal Doe", "email": "cal@example-soap.test", "person_id": CAL,
         "active": True, "manager_email": None},
        {"name": "Cal Doe", "email": "cal@elsewhere.test", "person_id": "dd" + CAL[2:],
         "active": True, "manager_email": None}, *extra])


def person(pid, name, title, status="confirmed", manager=None, duties=("Raise the POs.",),
           **more):
    return {"id": pid, "name": name, "title": title, "open": False, "status": status,
            "manager": manager, "group": None, "lineOpen": False, "dept": "Operations",
            "division": "plx", "reportsTo": "the COO", "basisKind": "Drafted",
            "basisLevel": 1, "basis": "Drafted (from the title)", "purpose": f"{title} work.",
            "duties": list(duties), "notes": [], "decides": "supplier choice",
            "worksWith": "Production", "measuredBy": "on-time POs", **more}


def chart(people, as_of="9 December 2026"):
    data = {"asOf": as_of, "people": people,
            "intro": {"Operations": ["Operations plans the work."]},
            "howto": [{"p": "Each synopsis states the role.", "h": None},
                      {"list": ["Drafted: nothing is on file."]}],
            "general": ["Letters are missing for two people."],
            "unplaced": [{"label": "No department", "names": "Dee Free"}]}
    script = ('var STATUS = {confirmed:"Title confirmed", confirm:"Title to confirm", '
              'open:"Open seat"};\nvar DIVS = {\n  plx:{chip:"PLX", long:"PLX (manufacturing '
              'division)"}\n};\nnames = {1:"Drafted, nothing on file"};\n'
              'if (p.lineOpen) pills.append(h("li", {"class":"pill warn", '
              'text:"Reporting line to confirm"}));')
    return (f"<html><head><title>Example Org and Roles</title></head><body>"
            f'<script type="application/json" id="data">{json.dumps(data)}</script>'
            f"<script>{script}</script></body></html>").encode()


def base_people():
    return [person("ana-lima", "Ana Lima", "Buyer", manager="ben-ortiz"),
            person("ben-ortiz", "Ben Ortiz", "COO", status="confirm"),
            person("cal-doe", "Cal Doe", "Analyst", manager="ben-ortiz"),
            {**person("open-planner", "Open seat", "Planner", status="open",
                      manager="ben-ortiz"), "open": True}]


class _Zip(zipfile.ZipFile):
    """Fixed member dates: the same workbook is the same bytes (a load cites its digest)."""
    def writestr(self, name, data, *args, **kw):
        info = zipfile.ZipInfo(name, date_time=(2026, 12, 9, 0, 0, 0))
        return super().writestr(info, data, *args, **kw)


def xlsx(sheets, saved="2026-12-09T00:16:35Z"):
    """A workbook of inline-string cells: {sheet: [(row number, [cells])]}."""
    out = io.BytesIO()
    with _Zip(out, "w") as z:
        z.writestr("[Content_Types].xml", '<?xml version="1.0"?><Types xmlns="http://schemas.'
                   'openxmlformats.org/package/2006/content-types"/>')
        z.writestr("docProps/core.xml", '<?xml version="1.0"?><cp:coreProperties xmlns:cp="x" '
                   'xmlns:dcterms="http://purl.org/dc/terms/"><dcterms:modified>'
                   f"{saved}</dcterms:modified></cp:coreProperties>")
        names = list(sheets)
        z.writestr("xl/workbook.xml", '<?xml version="1.0"?><workbook xmlns="http://schemas.'
                   'openxmlformats.org/spreadsheetml/2006/main" xmlns:r="http://schemas.'
                   'openxmlformats.org/officeDocument/2006/relationships"><sheets>' + "".join(
                       f'<sheet name="{escape(n)}" sheetId="{i}" r:id="rId{i}"/>'
                       for i, n in enumerate(names, 1)) + "</sheets></workbook>")
        z.writestr("xl/_rels/workbook.xml.rels", '<?xml version="1.0"?><Relationships xmlns='
                   '"http://schemas.openxmlformats.org/package/2006/relationships">' + "".join(
                       f'<Relationship Id="rId{i}" Target="worksheets/sheet{i}.xml" Type="w"/>'
                       for i in range(1, len(names) + 1)) + "</Relationships>")
        for i, n in enumerate(names, 1):
            rows = "".join(
                f'<row r="{r}">' + "".join(
                    f'<c r="{chr(65 + j)}{r}" t="inlineStr"><is><t>{escape(v)}</t></is></c>'
                    for j, v in enumerate(cells) if v) + "</row>" for r, cells in sheets[n])
            z.writestr(f"xl/worksheets/sheet{i}.xml", '<?xml version="1.0"?><worksheet xmlns='
                       '"http://schemas.openxmlformats.org/spreadsheetml/2006/main"><sheetData>'
                       f"{rows}</sheetData></worksheet>")
    return out.getvalue()


def workbook(extra_sheets=None, drop=(), mfa="No", planted_in_allowed=False, users=None):
    users = users if users is not None else [
        ("ana@example-soap.test", "Ana Lima", "ana@example-labx.test", "ana.home@mail.test"),
        ("ben@example-soap.test", "Ben Ortiz", "ben@example-labx.test", "")]
    summary = [(1, ["User Access Summary"]), (2, ["One row per unique user."]),
               (4, ["User", "", "", "", "Entra", "", "AWS IAM", ""]),
               (5, ["Email", "Name", "@petralabx.com alias", "Other linked emails", "Role",
                    "Level", "IAM user name(s)", "MFA"])]
    summary += [(6 + i, [e, n, a, o, "ADMIN", "L4", e.split("@")[0] + "_l", mfa])
                for i, (e, n, a, o) in enumerate(users)]
    sheets = {
        od.SUMMARY: summary,
        od.LOGINS: [(1, ["Login Map"]),
                    (4, ["Platform", "Login", "Mapped User Email", "Match Basis", "", "",
                         "Alias Email", "User Email", "Note"]),
                    (5, ["GitHub", "analima", "ana@example-soap.test", "Inferred", "", "",
                         "ana.old@mail.test", "ana@example-soap.test", "Confirmed by user"])],
        od.ENTRA: [(1, ["Entra", "Name", "Email", "Role", "Level", "Active", "Joined"]),
                   (2, ["Entra", "UAT Testing", "uat@example-soap.test", "SUPER_ADMIN", "L5",
                        "TRUE", "2026-10-28"]),
                   (3, ["Entra", "Ana Lima", "ana@example-soap.test", "ADMIN", "L4", "TRUE",
                        "2026-09-11"])],
        od.IAM: [(1, ["User name", "Email", "MFA", "Console access", "Access keys", "ARN",
                      "User ID", "Active keys"]),
                 (2, ["ana_l", "ana@example-soap.test", "No", "Disabled",
                      f"{KEY_ID} (Active, created 2026-10-30)", ARN, USER_ID, "1"]),
                 (3, ["deploy-bot", "", "No" if not planted_in_allowed else KEY_ID, "Disabled",
                      f"{KEY_ID} (Inactive)", ARN, USER_ID, "0"])],
        od.IAM_CREDENTIALS: [(1, ["user", "arn", "mfa_active", "access_key_1_active"]),
                             (2, ["ana_l", ARN, "false", "true"]),
                             (3, ["<root_account>", ARN, "true", "false"])],
        **{s: [(1, [s.split("_")[0], h]), (2, [s.split("_")[0], f"{s} member"])]
           for s, h in od.ROSTERS}}
    for s in drop:
        sheets.pop(s)
    sheets.update(extra_sheets or {})
    return xlsx(sheets)


class OrgDocumentNotes(unittest.TestCase):
    def setUp(self):
        tn.Notebook.setUp(self)     # the notebook test's store, feedback store and guard
        self.dir = directory()
        self.state = Path(self.tmp.name)
        self.oids = {}
        patch = mock.patch.object(nb, "reader_oid",
                                  lambda r: self.oids.get(getattr(r, "key", None)))
        patch.start()
        self.addCleanup(patch.stop)

    def load(self, org=None, access=None, **kw):
        out = []
        if org is not None:
            out.append(od.apply(self.store, od.org_plan(org, self.dir, **kw), self.dir))
        if access is not None:
            out.append(od.apply(self.store, od.access_plan(access, self.dir), self.dir))
        return out

    def texts(self, notes):
        return "\n".join(n["text"] for n in notes)

    def test_role_cards_are_about_their_person_with_the_charts_own_status_and_basis(self):
        got, = self.load(org=chart(base_people()))
        ana = [n for n in self.store.about(ANA) if n["seed_key"].startswith("orgdoc:org:")]
        self.assertEqual(len(ana), 1)
        card = ana[0]
        self.assertIn("Ana Lima's role, as Example Org and Roles (as of 2026-12-09) states it: "
                      "Buyer.", card["text"])
        for words in ("Status on the chart: Title confirmed.", "on the chart under Ben Ortiz "
                      "(COO)", "Purpose: Buyer work.", "- Raise the POs.", "Decides: supplier "
                      "choice", "Works with: Production", "Measured by: on-time POs",
                      "Basis of this synopsis: Drafted (from the title) (Drafted, nothing on "
                      "file)", "PLX (manufacturing division)"):
            self.assertIn(words, card["text"])
        self.assertEqual((card["status"], card["source"], card["markings"]),
                         ("confirmed", "seed", []))
        doc = next(e for e in card["evidence"] if e["kind"] == "document")
        self.assertEqual((doc["document"], doc["as_of"], doc["part"], doc["status_on_chart"]),
                         ("Example Org and Roles", "2026-12-09", "people/ana-lima", "confirmed"))
        # "to confirm" is kept as the chart says it, never promoted
        ben = next(n for n in self.store.about(BEN) if "role" in n["seed_key"])
        self.assertEqual(ben["status"], "unconfirmed")
        self.assertIn("Title to confirm", ben["text"])
        # the person row: their directory name and manager (who may judge their notes)
        self.assertEqual(self.store.manager_of(ANA), BEN)
        # two directory people of one name: not guessed, about the org, said
        self.assertEqual(self.store.about(CAL), [])
        self.assertEqual([x["chart_id"] for x in got["not_linked"]], ["cal-doe"])
        cal = next(n for n in self.store.all() if "role:cal-doe" in (n["seed_key"] or ""))
        self.assertIsNone(cal["about"])
        self.assertIn("Not linked to a directory person: 2 directory people", cal["text"])
        # the owner's link settles it, with that basis
        self.load(org=chart(base_people()), links={"cal-doe": "cal@example-soap.test"})
        mine = [n for n in self.store.about(CAL) if not n.get("retired_at")]
        self.assertEqual(len(mine), 1)
        self.assertIn("the owner linked them", json.dumps(mine[0]["evidence"]))
        # open seats and the chart's framing are about the org
        org = [n for n in self.store.all() if n["about"] is None and not n.get("retired_at")]
        text = self.texts(org)
        for words in ("Open seat on Example Org and Roles: Planner (no holder",
                      "Proposed responsibilities:", "Operations plans the work.",
                      "Each synopsis states the role.", "Letters are missing",
                      "No department: Dee Free", "It lists 3 people and 1 open seats."):
            self.assertIn(words, text)

    def test_a_restricted_reader_never_sees_access_or_credentials_through_any_reader(self):
        self.load(org=chart(base_people()), access=workbook())
        restricted_words = ("MFA", "ADMIN", "analima", "ana.home@mail.test", "deploy-bot",
                            "IAM", "Vercel member", "UAT Testing\", \"SUPER_ADMIN")
        # a colleague holding every marking the read policy has: the HTTP notebook and the
        # person view show the org's words, never access or credentials
        self.backend.held_markings = Grants({"staff:zed": {"finance", "pii", "l5",
                                                           "purchasing_prices",
                                                           "quality_controlled"}})
        zed = client_for(self.backend, "staff:zed")
        self.oids[tn.key_of("staff:zed")] = CAL
        listed = zed.get("/api/notebook").json()
        seen = json.dumps(listed)
        self.assertIn("Ana Lima's role", seen)
        self.assertIn("also has the address ana@example-labx.test", seen)
        self.assertIn("UAT Testing; Email: uat@example-soap.test; Active: TRUE", seen)
        for words in ("MFA", "analima", "ana.home@mail.test", "deploy-bot", "Vercel member",
                      "SUPER_ADMIN"):
            self.assertNotIn(words, seen, words)
        # the Ask: plx.notes leaves the org documents to plx.who and says how many matched;
        # plx.who gives this reader the org's words under the same rules, never access
        from operator_api import who_tool
        reader = tn.reader(tn.key_of("staff:zed"))
        with mock.patch.object(nb, "reader_oid", lambda r: CAL), \
                mock.patch.object(who_tool, "matrix", lambda b: (None, "not loaded")):
            notes = nb.tool(self.backend, reader).call({"action": "read", "query": "Ana"})
            who = json.dumps(who_tool.read(self.backend, reader, {"query": "Ana"}))
        self.assertNotIn("Ana Lima's role", json.dumps(notes["notes"]))
        self.assertIn("plx.who reads them", notes["org_documents"])
        self.assertIn("Ana Lima's role", who)
        for words in restricted_words:
            self.assertNotIn(words, who, words)
        with mock.patch.object(nb, "reader_oid", lambda r: CAL):
            about = json.dumps(nb.about_person(self.backend, reader, ANA))
        self.assertIn("Ana Lima's role", about)
        for words in ("MFA", "analima", "ana.home@mail.test"):
            self.assertNotIn(words, about, words)
        # the owner reads every note
        with mock.patch.object(fb, "owner_open", lambda session: True):
            whole = json.dumps(zed.get("/api/notebook").json())
        for words in ("MFA: No", "analima", "ana.home@mail.test", "deploy-bot",
                      "Vercel member", "SUPER_ADMIN"):
            self.assertIn(words, whole, words)
        # the readers of notes about a person (Autopilot, people map) get the role card and
        # the alias, never an owner-only note
        from operator_api import autopilot_context as ac
        proposed, _ = ac.propose_notes(self.state)(ANA)
        for got in (json.dumps(proposed),):
            self.assertIn("Ana Lima's role", got)
            for words in restricted_words:
                self.assertNotIn(words, got, words)
        # and the store refuses an owner-only note about a person at all
        for marking in nb.OWNER_ONLY:
            with self.assertRaises(ValueError):
                self.store.add(text="x", source="seed", author="t", markings=[marking],
                               about=ANA)

    def test_key_ids_arns_and_user_ids_are_never_read_and_a_planted_one_refuses_the_load(self):
        self.load(access=workbook())
        everything = json.dumps(self.store.all())
        for secret in (KEY_ID, USER_ID, ARN, "arn:aws"):
            self.assertNotIn(secret, everything)
        iam = next(n for n in self.store.all() if ":iam:ana_l:" in (n["seed_key"] or ""))
        self.assertEqual(iam["markings"], ["credentials"])
        self.assertIn("MFA: No", iam["text"])
        self.assertIn("mfa_active: false", iam["text"])
        root = next(n for n in self.store.all() if "<root_account>" in n["text"])
        self.assertEqual(root["markings"], ["credentials"])
        # a key id in a column that is read: the whole load is refused, the id never said
        before = len(self.store.all())
        with self.assertRaises(od.DocumentRefused) as refused:
            self.load(access=workbook(planted_in_allowed=True))
        self.assertNotIn(KEY_ID, str(refused.exception))
        self.assertEqual(len(self.store.all()), before)
        # the command line says the same and prints no key id
        out = io.StringIO()
        planted = self.state / "planted.xlsx"
        planted.write_bytes(workbook(planted_in_allowed=True))
        with mock.patch.object(od, "_directory", lambda dsn: (self.dir, "test")), \
                contextlib.redirect_stdout(out):
            code = od.main(["load", "--state-dir", str(self.state), "--access", str(planted)])
        self.assertEqual(code, 2)
        self.assertNotIn(KEY_ID, out.getvalue())
        self.assertEqual(json.loads(out.getvalue())["status"], "refused")
        # Loaded into
        # the state's notebook, the owner's words kept once, no key id printed
        good = self.state / "good.xlsx"
        good.write_bytes(workbook())
        for expected in ("added", "kept"):
            out = io.StringIO()
            with mock.patch.object(od, "_directory", lambda dsn: (self.dir, "test")), \
                    contextlib.redirect_stdout(out):
                code = od.main(["load", "--state-dir", str(self.state), "--access", str(good),
                                "--owner-said", "the Entra list holds test accounts"])
            self.assertEqual(code, 0, out.getvalue())
            got = json.loads(out.getvalue())
            self.assertEqual(got["owner_said"], expected)
            self.assertNotIn(KEY_ID, out.getvalue())
        said = [n for n in self.store.all() if n["text"].startswith("The owner said")]
        self.assertEqual(len(said), 1)
        self.assertEqual((said[0]["markings"], said[0]["status"]), ([], "confirmed"))

    def test_an_undeclared_sheet_is_not_loaded_and_a_missing_one_changes_nothing(self):
        got, = self.load(access=workbook(extra_sheets={"Secrets": [(1, ["name", "token"]),
                                                                   (2, ["x", "zzz-plain"])]}))
        self.assertEqual(got["not_loaded_sheets"], ["Secrets"])
        self.assertNotIn("zzz-plain", json.dumps(self.store.all()))
        before = [(n["id"], n.get("retired_at")) for n in self.store.all()]
        with self.assertRaises(od.DocumentRefused):
            self.load(access=workbook(drop=(od.IAM,)))
        self.assertEqual([(n["id"], n.get("retired_at")) for n in self.store.all()], before)
        with self.assertRaises(od.DocumentRefused):
            od.org_plan(b"<html><script id='data'>not json</script></html>", self.dir)

    def test_a_reload_keeps_replaces_retires_and_never_goes_back(self):
        self.load(org=chart(base_people()))
        card = next(n for n in self.store.about(ANA) if "role" in n["seed_key"])
        # Ana disputes her card; the same version again keeps it, her word and its id
        self.store.check(card["id"], kind="person", holds=False, by="staff:ana", by_oid=ANA)
        again, = self.load(org=chart(base_people()))
        self.assertEqual((again["added"], again["retired"]), (0, 0))
        kept = self.store.get(card["id"])
        self.assertEqual((kept["status"], kept.get("retired_at")), ("disputed", None))
        # a newer version: Ana's duty changed, Cal left the chart
        newer = [person("ana-lima", "Ana Lima", "Buyer", manager="ben-ortiz",
                        duties=("Raise and chase the POs.",)), base_people()[1],
                 base_people()[3]]
        got, = self.load(org=chart(newer, as_of="20 January 2027"))
        self.assertGreaterEqual(got["retired"], 2)
        old = self.store.get(card["id"])
        self.assertTrue(old["retired_at"])
        current = [n for n in self.store.about(ANA) if not n.get("retired_at")]
        self.assertEqual(len(current), 1)
        self.assertIn("Raise and chase the POs.", current[0]["text"])
        self.assertIn(f"replaced by {current[0]['id']}", old["retired_why"])
        cal = [n for n in self.store.all() if "role:cal-doe" in (n["seed_key"] or "")]
        self.assertTrue(all(n["retired_at"] for n in cal))
        self.assertIn("no longer holds it", cal[0]["retired_why"])
        # the readers of notes about Ana see the current card only
        from operator_api import autopilot_context as ac
        judged = json.dumps(ac.propose_notes(self.state)(ANA)[0])
        self.assertIn("Raise and chase", judged)
        self.assertNotIn("Raise the POs.", judged)
        # an older version is refused, nothing changed
        snapshot = [(n["id"], n.get("retired_at")) for n in self.store.all()]
        with self.assertRaises(od.DocumentRefused):
            self.load(org=chart(base_people()))
        self.assertEqual([(n["id"], n.get("retired_at")) for n in self.store.all()], snapshot)
        # a later version that says the first words again: a new, current note
        back, = self.load(org=chart(base_people(), as_of="1 March 2027"))
        self.assertGreaterEqual(back["added"], 1)
        live = [n for n in self.store.about(ANA) if not n.get("retired_at")]
        self.assertIn("Raise the POs.", live[0]["text"])
        # the same workbook saved again (other bytes, same words): nothing moves, each note
        # cites the newer file
        first, = self.load(access=workbook())
        out = io.BytesIO()
        with zipfile.ZipFile(io.BytesIO(workbook())) as old, \
                zipfile.ZipFile(out, "w", zipfile.ZIP_DEFLATED) as new:
            for member in old.namelist():
                new.writestr(member, old.read(member))
        resaved = out.getvalue()
        self.assertNotEqual(resaved, workbook())
        again, = self.load(access=resaved)
        self.assertEqual((again["added"], again["retired"], again["kept"]),
                         (0, 0, first["added"]))

    def test_aliases_become_identity_forms_with_their_basis(self):
        from operating import people_evidence as pe
        from operator_api import people_map as pm
        self.load(access=workbook())
        ana = pe.Person(oid=ANA, name="Ana Lima", email="ana@example-soap.test")
        ben = pe.Person(oid=BEN, name="Ben Ortiz", email="ben@example-soap.test")
        # another person's own address is never added to Ana
        ben.forms.append(("ana.old@mail.test", "address"))
        got = pm.with_aliases(self.store, [ana, ben])
        forms = dict(ana.forms)
        self.assertIn("ana@example-labx.test", forms)
        self.assertIn("ana.home@mail.test", forms)
        self.assertIn("lists for ana@example-soap.test", forms["ana@example-labx.test"])
        self.assertNotIn("ana.old@mail.test", forms)
        self.assertEqual(got, {"added": 3, "another_persons": 1})   # Ana 2, Ben 1; 1 refused

    def test_every_person_and_account_is_loaded_once_at_1_10_and_60(self):
        for n in (1, 10, 60):
            with self.subTest(n=n):
                self.store = nb.NotebookStore(None)
                rows = [{"name": f"Person {i}", "email": f"p{i}@example-soap.test",
                         "person_id": f"{i:08d}-0000-4000-8000-000000000000", "active": True,
                         "manager_email": None} for i in range(n)]
                self.dir = od.Directory(rows)
                people = [person(f"p-{i}", f"Person {i}", f"Role {i}") for i in range(n)]
                users = [(f"p{i}@example-soap.test", f"Person {i}",
                          f"p{i}@example-labx.test", "") for i in range(n)]
                started = time.monotonic()
                org, acc = self.load(org=chart(people), access=workbook(users=users))
                took = time.monotonic() - started
                self.assertEqual((org["people"], org["linked"], acc["users"]), (n, n, n))
                for i in range(n):
                    oid = rows[i]["person_id"]
                    keys = [x["seed_key"].split(":")[2] for x in self.store.about(oid)]
                    self.assertEqual(sorted(keys), ["alias", "role"], i)
                again = self.load(org=chart(people), access=workbook(users=users))
                moved = [(x["seed_key"], x["text"][:300]) for x in self.store.all()
                         if x.get("retired_at")]
                self.assertEqual([(r["added"], r["retired"]) for r in again],
                                 [(0, 0), (0, 0)], moved)
                self.assertLess(took, 20.0)


if __name__ == "__main__":
    unittest.main()
