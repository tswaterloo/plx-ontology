"""The Portal's departments are read from the Portal, and what the Portal keeps only in code is
pinned with a by-value drift alarm (operating.portal_departments,
operating.ops_alarms_portal_copies; owner 12-10). Evidence: isolated-fixture."""
from __future__ import annotations

from datetime import datetime, timezone
import os
from pathlib import Path
import subprocess
import tempfile
import unittest

from operating import doc_metadata_taxonomy as taxonomy
from operating import employee_permissions_portal as portal
from operating import ops_alarms_portal_copies as copies
from operating import portal_departments as pd
from operating.employee_permissions import (EmployeePermissionPolicy, EmployeePermissionResolver,
                                            EntraDirectoryRead)
from operating.tests import portal_departments_fixture as fixture
from operating.tests.test_employee_permissions import EMPLOYEE, OID, POLICY, Calls, portal_user

NOW = datetime(2026, 12, 10, 12, 0, tzinfo=timezone.utc)


class CatalogueTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.state = Path(self.tmp.name)
        self.addCleanup(self.tmp.cleanup)

    def test_departments_resolve_by_the_portals_rows_and_its_roster_aliases(self):
        fixture.mirror(self.state)
        catalogue = pd.MirrorCatalogue(self.state)()
        cases = {"finance": ("FIN", pd.KNOWN), " Quality Control ": ("QC", pd.KNOWN),
                 "QA/QC": ("QUALITY", pd.ALIAS), "Sales": ("SALES", pd.ALIAS),
                 "Sourcing": ("SOURCING", pd.KNOWN), "QA Escalation": ("QA_ESCALATION", pd.KNOWN),
                 "Accounts Payable": (None, pd.NO_DEPARTMENT),
                 "Customer Service": (None, pd.UNKNOWN), "QA / QC": (None, pd.UNKNOWN),
                 "Finance Team": (None, pd.UNKNOWN), "  ": (None, pd.BLANK), None: (None, pd.BLANK)}
        for department, (code, status) in cases.items():
            got = catalogue.resolve(department)
            self.assertEqual((got.code, got.status), (code, status), department)
        self.assertEqual(catalogue.names["SALES"], "Sales & Business Development")
        self.assertFalse(catalogue.resolve("Accounts Payable").loud)
        self.assertTrue(catalogue.resolve("Customer Service").loud)

    def test_a_department_the_portal_adds_or_renames_applies_on_the_next_read(self):
        fixture.mirror(self.state)
        source = pd.MirrorCatalogue(self.state)
        self.assertEqual(source().resolve("Customer Service").status, pd.UNKNOWN)
        renamed = [dict(r, name="Finance & Accounting") if r["code"] == "FIN" else r
                   for r in fixture.ROWS]
        fixture.mirror(self.state, [*renamed, {"id": "d-cs", "code": "CS",
                                               "name": "Customer Service", "is_active": True}])
        catalogue = source()
        self.assertEqual(catalogue.resolve("Customer Service").code, "CS")
        self.assertEqual(catalogue.resolve("Finance").status, pd.UNKNOWN)
        self.assertEqual(catalogue.resolve("finance & accounting").code, "FIN")

    def test_a_catalogue_that_cannot_be_read_fails_closed_loudly_and_is_not_cached(self):
        source = pd.MirrorCatalogue(self.state)
        with self.assertRaises(pd.DepartmentsUnavailable) as absent:
            source()
        self.assertEqual(absent.exception.reason, "mirror_absent")
        with self.assertLogs("operating.portal_departments", "ERROR"):
            got = pd.resolve("Finance", source)
        self.assertEqual((got.code, got.status), (None, pd.UNAVAILABLE))
        with self.assertNoLogs("operating.portal_departments"):   # no department: nothing read
            self.assertEqual(pd.resolve(" ", source).status, pd.BLANK)
        fixture.mirror(self.state, captured=False)
        with self.assertRaises(pd.DepartmentsUnavailable) as uncaptured:
            source()
        self.assertEqual(uncaptured.exception.reason, "relation_not_captured")
        fixture.mirror(self.state, [{"id": "x", "code": "", "name": "Finance"}])
        with self.assertRaises(pd.DepartmentsUnavailable) as invalid:
            source()
        self.assertEqual(invalid.exception.reason, "department_row_invalid")
        fixture.mirror(self.state)
        self.assertEqual(pd.resolve("Finance", source).code, "FIN")

    def test_a_name_two_portal_rows_share_with_different_codes_resolves_to_nothing(self):
        catalogue = pd.Catalogue.from_rows([*fixture.ROWS, {"code": "FIN2", "name": "finance"}],
                                           source="fixture")
        self.assertEqual(catalogue.resolve("Finance").status, pd.AMBIGUOUS)
        self.assertIsNone(catalogue.resolve("Finance").code)

    def test_an_unknown_department_is_logged_once_per_spelling(self):
        spelling = "Department No Portal Has 4711"
        with self.assertLogs("operating.portal_departments", "WARNING") as said:
            for _ in range(3):
                self.assertEqual(pd.resolve(spelling, fixture.provider).status, pd.UNKNOWN)
        self.assertEqual(len([m for m in said.output if spelling in m]), 1)


class DoorTests(unittest.TestCase):
    """Through the resolver: the Entra department names a Portal department only through the
    Portal's catalogue, and a person whose department it does not know is cleared for nothing,
    with the reason on the entitlement."""

    def entitlement(self, department, codes, departments):
        policy = {**POLICY, "library_security_classes": {}}
        return EmployeePermissionResolver(
            EmployeePermissionPolicy.from_json(policy),
            Calls(portal_user("STAFF", clearance_departments=frozenset(codes))),
            directory=lambda principal: EntraDirectoryRead(
                "read", OID, department=department, source="graph:directory@fixture",
                read_at="2026-10-01T09:00:00Z"),
            departments=departments).resolve(EMPLOYEE)

    def test_clearance_follows_the_portals_catalogue(self):
        cleared = self.entitlement("Finance", {"FIN"}, fixture.provider)
        self.assertEqual(cleared.file_clearance, {"FINANCE", "BUSINESS_CENTRAL"})
        self.assertFalse([n for n in cleared.notes if n.startswith("entra_department:")])
        quality = self.entitlement("QA/QC", {"QUALITY"}, fixture.provider)
        self.assertTrue(quality.qc_document_reader)
        renamed = pd.Catalogue.from_rows(
            [dict(r, name="Finance & Accounting") if r["code"] == "FIN" else r
             for r in fixture.ROWS], source="fixture")
        with self.assertLogs("operating.portal_departments", "WARNING"):
            stale = self.entitlement("Finance", {"FIN"}, lambda: renamed)
        self.assertEqual(stale.file_clearance, frozenset())
        self.assertIn("entra_department:unknown", stale.notes)

    def test_an_unreadable_catalogue_clears_nobody_and_says_so(self):
        def unreadable():
            raise pd.DepartmentsUnavailable("mirror_absent")
        with self.assertLogs("operating.portal_departments", "ERROR"):
            got = self.entitlement("Finance", {"FIN"}, unreadable)
        self.assertIsNotNone(got.actor)
        self.assertEqual(got.file_clearance, frozenset())
        self.assertIn("entra_department:catalogue_unavailable", got.notes)


class DepartmentAlarmTests(unittest.TestCase):
    def test_staff_departments_the_portal_does_not_know_are_named_with_counts(self):
        with tempfile.TemporaryDirectory() as tmp:
            state = Path(tmp)
            fixture.mirror(state)
            held = {"Finance": 3, "QA/QC": 2, "Customer Service": 5, "Marketing": 1}
            check = copies.departments_check(state, "dsn", people=lambda dsn: held)
            self.assertEqual((check["state"], check["value"], check["level"]),
                             ("breach", 2, "warning"))
            self.assertIn("'Customer Service' (5, unknown)", check["detail"])
            self.assertIn("'Marketing' (1, unknown)", check["detail"])
            self.assertIn("6 active staff", check["detail"])
            ok = copies.departments_check(state, "dsn", people=lambda dsn: {"Finance": 3})
            self.assertEqual(ok["state"], "ok", ok["detail"])
            gone = copies.departments_check(state, "dsn", people=lambda dsn: {"Finance": 3},
                                            routed_codes=lambda: frozenset({"FIN", "CS"}))
            self.assertEqual((gone["state"], gone["value"]), ("breach", 1))
            self.assertIn("routed to are not Portal departments: CS", gone["detail"])
            unknown = copies.departments_check(state, None, people=lambda dsn: held)
            self.assertEqual(unknown["state"], "unknown")
            fixture.mirror(state, captured=False)
            broken = copies.departments_check(state, "dsn", people=lambda dsn: held)
            self.assertEqual((broken["state"], broken["level"]), ("breach", "high"))
            self.assertIn("relation_not_captured", broken["detail"])

    def test_no_portal_source_on_the_host_no_checks(self):
        with tempfile.TemporaryDirectory() as tmp:
            self.assertEqual(copies.checks(Path(tmp), NOW, None, {}), [])


# --------------------------------------------------------------- a Portal clone, rendered

def _ts_files(aliases=None, readers=None) -> dict[str, str]:
    """The Portal declarations the Workbench pins, rendered in the Portal's syntax from the
    Workbench's own values (so an unchanged Portal compares equal)."""
    aliases = dict(pd.ALIASES if aliases is None else aliases)
    readers = taxonomy.RESTRICTED_CLASS_READERS if readers is None else readers
    alias_lines = "\n".join(f'  "{k}": ' + ("null" if v is None else f'"{v}"') + ","
                            for k, v in aliases.items())
    presets = {(False, True, True, True): "OWNED_SCOPES", (True, True, True, False): "SCOPED",
               (False, False, False, False): "GLOBAL"}
    caps = "\n".join(
        f'  {n}: capability("{d.minimum_level}", '
        f'{presets[(d.required_scopes.department, d.required_scopes.company, d.required_scopes.data, d.required_scopes.owner)]}'
        + ("" if d.elevatable else ", false") + "),"
        for n, d in portal.CAPABILITY_REGISTRY.items())
    roles = "\n".join(
        f"  {r}: new Set([\n" + (
            "    ...Object.values(PERMISSIONS),\n" if r == "SUPER_ADMIN" else
            "".join(f"    PERMISSIONS.{p},\n" for p in sorted(ps))) + "  ]),"
        for r, ps in portal.ROLE_PERMISSIONS.items())
    keys = sorted(portal.RBAC_DATA_KEYS - {"identity.user-administration"})
    return {
        pd.ALIASES_PATH: ("export const DEPT_ALIASES: Record<string, string | null> = {\n"
                          '  Purchasing: "Procurement",\n};\n\n'
                          "export const ROSTER_DEPT_ALIASES: Record<string, string | null> = {\n"
                          "  ...DEPT_ALIASES,\n  // a comment\n" + alias_lines + "\n};\n"),
        copies.CLEARANCE_TS: ("export const RESTRICTED_CLASS_READERS: Readonly<\n"
                              "  Record<RestrictedSecurityClass, readonly string[]>\n> = {\n"
                              + "".join(f'  {c}: [{", ".join(chr(34) + x + chr(34) for x in v)}],\n'
                                        for c, v in readers.items()) + "};\n"),
        copies.QC_TS: ("export const QC_DOCUMENT_DEPARTMENT_CODES: readonly string[] = ["
                       + ", ".join(f'"{c}"' for c in taxonomy.QC_READER_DEPARTMENTS) + "];\n"),
        copies.ROLES_TS: ("const ROLE_LEVEL: Record<Role, number> = {\n"
                          + "".join(f"  {r}: {n},\n" for r, n in portal.ROLE_LEVEL.items())
                          + "};\n\nexport const PERMISSIONS = {\n"
                          + "".join(f'  {p}: "{p}",\n' for p in portal.PERMISSIONS)
                          + "} as const;\n\nconst ROLE_PERMISSIONS: Record<Role, Set<Permission>> = {\n"
                          + roles + "\n};\n"),
        copies.POLICY_TS: ('export const ACCESS_LEVELS = ["L1", "L2", "L3", "L4", "L5"] as const;\n'
                           'export const USER_ADMIN_DATA_KEY = "identity.user-administration";\n'
                           "const OWNED_SCOPES = {\n  department: false,\n  company: true,\n"
                           "  data: true,\n  owner: true,\n};\n"
                           "const SCOPED = {\n  department: true,\n  company: true,\n"
                           "  data: true,\n  owner: false,\n};\n"
                           "const GLOBAL = {\n  department: false,\n  company: false,\n"
                           "  data: false,\n  owner: false,\n};\n"
                           "export const CAPABILITY_REGISTRY = {\n" + caps + "\n} as const;\n"
                           f'export const POLICY_VERSION = "{portal.POLICY_VERSION}";\n'
                           "export const LEGACY_ROLE_BOOTSTRAP = {\n"
                           + "".join(f'  {r}: "{lv}",\n'
                                     for r, lv in portal.LEGACY_ROLE_BOOTSTRAP.items())
                           + "} as const satisfies Record<Role, AccessLevel>;\n"),
        copies.KEYS_TS: ("export const RBAC_DATA_KEYS = {\n"
                         "  identityUserAdministration: USER_ADMIN_DATA_KEY,\n"
                         + "".join(f'  k{i}: "{k}",\n' for i, k in enumerate(keys))
                         + "} as const;\n"),
    }


def _git(repo: Path, *args: str) -> str:
    env = {**os.environ, "GIT_AUTHOR_NAME": "t", "GIT_AUTHOR_EMAIL": "t@example.invalid",
           "GIT_COMMITTER_NAME": "t", "GIT_COMMITTER_EMAIL": "t@example.invalid"}
    return subprocess.run(["git", "-C", str(repo), *args], check=True, capture_output=True,
                          text=True, env=env).stdout


class CopiesAlarmTests(unittest.TestCase):
    """The pinned Portal rules are compared by value with the Portal clone's newest fetched
    commit; a Portal change, an unreadable declaration or no clone is a breach."""

    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name)
        self.upstream = self.root / "upstream"
        self.upstream.mkdir()
        _git(self.upstream, "init", "-q", "-b", "staging")
        self.commit(_ts_files())
        self.state = self.root / "state"
        self.clone = self.state / copies.STATE_CHECKOUT
        self.clone.parent.mkdir(parents=True)
        subprocess.run(["git", "clone", "-q", str(self.upstream), str(self.clone)], check=True,
                       capture_output=True)
        fixture.mirror(self.state)

    def commit(self, files):
        for path, text in files.items():
            target = self.upstream / path
            target.parent.mkdir(parents=True, exist_ok=True)
            target.write_text(text)
        _git(self.upstream, "add", "-A")
        _git(self.upstream, "commit", "-q", "-m", "portal")

    def check(self):
        _git(self.clone, "fetch", "-q", "origin")
        found = [c for c in copies.checks(self.state, datetime.now(timezone.utc), None, {})
                 if c["name"] == copies.COPIES]
        self.assertEqual(len(found), 1)
        return found[0]

    def test_an_unchanged_portal_compares_equal(self):
        check = self.check()
        self.assertEqual((check["state"], check["value"]), ("ok", 0), check["detail"])

    def test_a_portal_change_to_a_pinned_rule_is_named(self):
        self.commit(_ts_files(aliases={**pd.ALIASES, "Customer Service": "Customer Service"},
                              readers={"FINANCE": ("FIN", "EXEC", "HR"),
                                       "BUSINESS_CENTRAL": ("FIN", "EXEC", "IT")}))
        check = self.check()
        self.assertEqual((check["state"], check["value"], check["level"]), ("breach", 2, "high"))
        self.assertIn("ROSTER_DEPT_ALIASES", check["detail"])
        self.assertIn("added Customer Service", check["detail"])
        self.assertIn("RESTRICTED_CLASS_READERS", check["detail"])
        self.assertIn("changed FINANCE", check["detail"])

    def test_a_declaration_that_no_longer_parses_or_a_removed_file_is_a_breach(self):
        files = _ts_files()
        files[copies.QC_TS] = "export const QC_CODES = [];\n"
        self.commit(files)
        _git(self.upstream, "rm", "-q", copies.KEYS_TS)
        _git(self.upstream, "commit", "-q", "-m", "drop")
        check = self.check()
        self.assertEqual(check["state"], "breach")
        self.assertIn("QC_DOCUMENT_DEPARTMENT_CODES unreadable", check["detail"])
        self.assertIn("RBAC_DATA_KEYS unreadable", check["detail"])

    def test_no_clone_is_a_breach_never_silence(self):
        with tempfile.TemporaryDirectory() as other:
            state = Path(other)
            fixture.mirror(state)
            check = copies.copies_check(state, NOW, {})
        if check["detail"].startswith("no Portal clone"):
            self.assertEqual(check["state"], "breach")
        else:   # the pin file's default checkout exists on this machine: it was compared
            self.assertIn("Portal", check["detail"])


if __name__ == "__main__":
    unittest.main()
