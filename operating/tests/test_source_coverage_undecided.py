import unittest

from operating.pg import source_coverage as sc


def _report(undecided):
    return {"findings": [], "types": [], "undecided": undecided}


class UndecidedAlarm(unittest.TestCase):
    def test_absolute_count_alarms_without_any_baseline(self):
        got = sc.alarming(_report({"attachments": {"rows": 3_000_000, "undecided": 21_815}}), None)
        self.assertEqual([a["kind"] for a in got], ["undecided_text"])
        self.assertEqual(got[0]["undecided"], 21_815)

    def test_small_table_share_alarms_and_a_clean_table_does_not(self):
        got = sc.alarming(_report({"events": {"rows": 400, "undecided": 10},
                                   "emails": {"rows": 3_000_000, "undecided": 12}}), None)
        self.assertEqual([a["view"] for a in got], ["events"])

    def test_report_without_the_field_still_reads(self):
        self.assertEqual(sc.alarming({"findings": [], "types": []}, None), [])


class GroupedCoverageReport(unittest.TestCase):
    def test_only_keyed_surface_counts_verified_copies_and_fails_closed(self):
        from unittest.mock import MagicMock, patch
        from operating.pg import coa_identity

        name = coa_identity.VIEW
        owner = {name: {"rows": 3, "records": 3, "type": "fixture"},
                 "other": {"rows": 2, "records": 2, "type": "other"}}
        settings, held = {"plx.classes": "{7}"}, [7]
        pg = MagicMock()
        pg.execute.return_value.fetchall.return_value = []
        # A refresh between the broad scan and the grouped comparison may add a row.
        for keyed, counts in ((True, (3, 3)), (True, (4, 4)), (True, (4, None)),
                              (True, None), (False, None)):
            ordinary = {"records": 0, "other": 2}
            if not keyed:
                ordinary[name] = 3
            with (self.subTest(keyed=keyed, counts=counts),
                  patch("psycopg.connect") as connect,
                  patch.object(sc, "full_scope", return_value=(settings, held)),
                  patch.object(sc, "_owner_counts", return_value={k: v.copy() for k, v in owner.items()}),
                  patch.object(sc, "undecided_counts", return_value={}),
                  patch.object(coa_identity, "has_certificate_key", return_value=keyed),
                  patch.object(sc, "_door_counts", return_value={
                      "views": dict(ordinary), "records": {},
                      "held": {k: v for k, v in ordinary.items() if k != "records"}}) as doors,
                  patch.object(sc, "_grouped_counts", return_value=counts) as grouped):
                connect.return_value.__enter__.return_value = pg
                report = sc.check("fixture", biz="biz")
                doors.assert_called_once_with(pg, "biz", settings, ["records", *sorted(
                    n for n in ordinary if n != "records")], held)
                if keyed:
                    grouped.assert_called_once_with(pg, "biz", settings, held, name)
                else:
                    grouped.assert_not_called()
                alarms = []
                if keyed and (counts is None or counts[1] is None):
                    alarms.append({"kind": "door_mismatch", "view": name, "door": None,
                                   "held": counts[0] if counts else 3})
                self.assertEqual(report["findings"], alarms)
                self.assertEqual(sc.alarming(report, None), alarms)


if __name__ == "__main__":
    unittest.main()
