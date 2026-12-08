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


if __name__ == "__main__":
    unittest.main()
