"""Role routing (``operating.autopilot_roster``, ``operating.autopilot``,
``operating.autopilot_qc_entry``): a role's members come only from what people did (owner
12-08: people, not boxes; no department or job title puts anyone in or keeps anyone out), and
an empty operational role never falls back to the approver roster."""
from __future__ import annotations

from datetime import date
import unittest
from unittest import mock

from operating import autopilot as ap
from operating import autopilot_qc_entry as qc
from operating import autopilot_roster as roster
from operating.tests.test_proactive_threads import people


class OperationalRoleRouting(unittest.TestCase):
    def test_empty_operational_role_never_falls_back_to_approvers(self):
        directory = {
            "vince@petrasoap.com": "u-vince",
            "theo@petrasoap.com": "u-theo",
            "ali@petrasoap.com": "u-ali",
        }
        with mock.patch("operating.autopilot._approvers", return_value=["u-vince", "u-theo"]):
            owners, basis = ap.owners_of(
                "role:quality", {"fields": {}}, directory=directory, addresses_of={}, roles={},
            )
            self.assertEqual((owners, basis), ([], "role_unassigned"))

            # role:owner still falls back to approvers when roles["owner"] is absent
            owners, basis = ap.owners_of(
                "role:owner", {"fields": {}}, directory=directory, addresses_of={}, roles={},
            )
            self.assertEqual((owners, basis), (["u-vince", "u-theo"], None))

            # populated role:quality routes to the quality pool (never approvers)
            owners, basis = ap.owners_of(
                "role:quality",
                {"fields": {}},
                directory=directory,
                addresses_of={},
                roles={"quality": ["u-ali"]},
            )
            self.assertEqual((owners, basis), (["pool:quality"], None))

    def test_no_title_or_department_decides_a_role(self):
        for gone in ("DEPARTMENT_RULES", "is_non_operational_staff", "staff_matches_role",
                     "derive_from_staff", "_non_operational_ids", "_has_operational_title"):
            self.assertFalse(hasattr(roster, gone), gone)

    def test_qc_hold_reroute_follows_the_roster_and_never_guesses_without_one(self):
        from operating import autopilot_engine as eng

        class Q:
            def __init__(self):
                self.calls = 0

            def items(self):
                self.calls += 1
                return []
        q = Q()
        # no roster: nothing rerouted and the queue is not even read (never a title's guess)
        self.assertEqual(eng._reconcile_qc_hold_owners(q, "s", roles=None,
                                                       staff_rows=[{"person_id": "u-x",
                                                                    "department": "IT",
                                                                    "title": "CEO"}]), 0)
        self.assertEqual(q.calls, 0)
        self.assertEqual(eng._reconcile_qc_hold_owners(q, "s", roles={"quality": ["u-ali"]}), 0)
        self.assertEqual(q.calls, 1)

    def test_qc_entry_keyer_is_whoever_keyed_it_last_whatever_their_title(self):
        peers = [
            (date(2026, 10, 20), "Batch:2", {"tested_by": {"value": "theo"}}),
            (date(2026, 10, 19), "Batch:1", {"tested_by": {"value": "ali"}}),
        ]
        p = people()
        directory = {
            "theo@petrasoap.com": "u-theo",
            "ali@petrasoap.com": "u-ali",
        }
        staff_rows = [
            {"person_id": "u-theo", "department": "Production", "title": "Software Engineer"},
            {"person_id": "u-ali", "department": "QA/QC", "title": "QA/QC Manager"},
        ]
        with mock.patch.object(
            ap, "_people_maps", return_value=(directory, {}, ("petrasoap.com",)),
        ), mock.patch.object(p, "identity_clear", return_value=True):
            # theo keyed the latest batch's QC: he is the keyer, whatever the directory says
            self.assertEqual(
                qc.keyer(None, peers, "tested_by", p, staff_rows=staff_rows),
                "u-theo",
            )


class RosterNeverWrittenWithoutItsLabels(unittest.TestCase):
    """12-14: the work graph ran as plx_eval, which could not read assist.work_types; every
    message was looked up as unread, four roles came out empty and the run replaced the good
    roster (3,030 -> 1,001 bytes) that Assist reads. A roster derived while the labels could not
    be read is never written: the old file stays, the run exits 1 and says why."""

    def run_roster(self, error):
        import json
        import tempfile
        from pathlib import Path
        from operating import proactive_engine as pe
        from operating import work_types as wt
        out = Path(tempfile.mkdtemp()) / "roles-derived.json"
        out.write_text(json.dumps({"roles": {"purchasing": ["u-old"]}}))

        def derive(st, people, role, since, until, staff_rows=None):
            wt.of_handle("graph-mail://box/1")   # a lookup the derivation makes
            return {"status": "complete", "members": ["u-new"], "evidence": {}}

        class Store:
            def close(self):
                pass

        state = {"labels": {}, "error": error, "hits": 0, "misses": 0, "loaded_at": None,
                 "pinned": True}
        with mock.patch.dict(wt._state, state), \
                mock.patch.object(roster.ap, "_store", return_value=Store()), \
                mock.patch.object(pe, "_people", return_value=None), \
                mock.patch.object(roster, "_load_staff_rows", return_value=[]), \
                mock.patch.object(roster, "derive", side_effect=derive), \
                mock.patch("sys.stdout"):
            code = roster.main(["--store", "/nonexistent", "--role", "purchasing",
                                "--out", str(out)])
        return code, json.loads(out.read_text())["roles"]["purchasing"]

    def test_unreadable_labels_keep_the_old_roster_and_fail(self):
        self.assertEqual(self.run_roster("InsufficientPrivilege: permission denied"), (1, ["u-old"]))

    def test_readable_labels_write_the_roster(self):
        self.assertEqual(self.run_roster(None), (0, ["u-new"]))


if __name__ == "__main__":
    unittest.main()
