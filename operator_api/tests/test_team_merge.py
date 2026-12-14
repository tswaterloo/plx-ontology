"""One person, one Team row. Rows of the snapshot join only when they share the local part of
an address at the directory's own domains, one of them has a Teams display name and the other
has none or the same one, and neither is a directory group. Two name-less rows are never
joined (a role mailbox at two brands, or two people with one first name), nor a calendar's
name with anything, nor an address outside the directory's domains. Counts add, none twice."""
from __future__ import annotations

import unittest
from collections import Counter

from operator_api import team_view as tv

DOMAINS = ("petrasoap.com", "petrasoap.onmicrosoft.com", "1hourafter.com", "petralabx.com")


def row(name, source, addresses, days=None, **kw):
    return {"name": name, "name_from": source, "addresses": addresses, "roles": kw.get("roles", []),
            "department": kw.get("department"), "days": days or {}, "hours": [1] + [0] * 23,
            "group_address": kw.get("group", False), "with": kw.get("with", {}),
            "reply": {"7": None, "28": 10}, "reply_n": {"7": 0, "28": kw.get("n", 1)}, "reply_weeks": {}}


PEOPLE = {
    "V": row("Vince Alton", "teams", ["vince@petrasoap.com", "vince2614@petrasoap.onmicrosoft.com"],
             {"2026-11-20": {"mail_sent": 3}}, department="Marketing", n=5),
    "W": row("vince2674", "address", ["vince2674@petrasoap.onmicrosoft.com", "vince@1hourafter.com"],
             {"2026-11-20": {"mail_sent": 1}, "2026-11-21": {"teams": 2}}),
    "M": row("Marie Alton", "calendar", ["admin@petrasoap.com"]),
    "X": row("admin", "address", ["admin@petrasoap.onmicrosoft.com"]),
    "C": row("info", "address", ["info@petrasoap.com"], {"2026-11-20": {"mail_sent": 4}}),
    "D": row("info", "address", ["info@petralabx.com"], {"2026-11-20": {"mail_sent": 2}}),
    "E": row("Greg Mitchell", "teams", ["greg@petrasoap.com"]),
    "F": row("Greg Other", "teams", ["greg@1hourafter.com"]),
    "G": row("dana", "address", ["dana@petrasoap.com"]),
    "H": row("dana", "address", ["dana@1hourafter.com"]),
    "T": row("Tess Roe", "teams", ["tess@petrasoap.com"]),
    "Y": row("tess", "address", ["tess@outside-vendor.com"]),   # not the directory's domain
    "L": row("Tess list", "address", ["tess@1hourafter.com"], group=True),   # a directory group
    "P": row("Pat Kay", "teams", ["pat@petrasoap.com"]),
    "Q": row("pat", "address", ["pat@petrasoap.com"]),
    "R": row("pat", "address", ["pat@1hourafter.com"]),   # two name-less rows beside one named person
}
PEOPLE["V"]["with"] = {"W": 3, "G": 2}
PEOPLE["G"]["with"] = {"V": 2}


class ListWeeks(unittest.TestCase):
    def test_the_list_carries_this_week_and_last_and_the_person_row_all_four(self):
        row_ = PEOPLE["V"]
        until = tv.date(2026, 11, 22)
        full = tv.person_row("V", row_, until=until, team=None, open_={}, is_self=False)
        self.assertEqual(len(full["weeks"]), 4)

        class Host(tv.TeamViewMixin):
            def _team_parts(self, reader):
                snap = {"status": "built", "window": {"to": until.isoformat()}, "coverage": []}
                return (True, frozenset(), lambda o: False, snap, {}, {}, {"V": row_}, {"V"},
                        {}, {})
        got = Host().team_view(None).people
        self.assertEqual([len(p.weeks) for p in got], [tv.LIST_WEEKS])
        self.assertEqual([w.week for w in got[0].weeks], [w["week"] for w in full["weeks"][-2:]])


class MergeIdentities(unittest.TestCase):
    def merge(self, shown=None, domains=DOMAINS):
        return tv.merge_identities(PEOPLE, shown or list(PEOPLE),
                                   {"V": Counter(tasks=1), "W": Counter(tasks=2)}, domains)

    def test_a_teams_named_row_and_a_nameless_row_of_one_local_part_are_one_person(self):
        merged, counts, members = self.merge()
        self.assertEqual(members["V"], frozenset({"V", "W"}))
        self.assertNotIn("W", merged)
        self.assertEqual(merged["V"]["name"], "Vince Alton")
        self.assertEqual(merged["V"]["days"]["2026-11-20"], {"mail_sent": 4})   # 3 + 1, none twice
        self.assertEqual(merged["V"]["days"]["2026-11-21"], {"teams": 2})
        self.assertEqual(counts["V"]["tasks"], 3)
        self.assertEqual(merged["V"]["reply_n"]["28"], 5)
        self.assertEqual(merged["V"]["hours"][0], 2)
        self.assertEqual(merged["V"]["department"], "Marketing")
        self.assertEqual(merged["V"]["with"], {"G": 2})   # no partner of itself

    def test_role_mailboxes_and_two_nameless_people_are_never_joined(self):
        merged, _c, members = self.merge()
        # info@ at two brands, dana at two brands: nothing says they are one
        for a, b in (("C", "D"), ("G", "H")):
            self.assertEqual((members[a], members[b]), (frozenset({a}), frozenset({b})))
            self.assertIn(a, merged)
            self.assertIn(b, merged)
        self.assertEqual(merged["C"]["days"]["2026-11-20"], {"mail_sent": 4})

    def test_two_name_less_rows_beside_one_named_person_stay_apart(self):
        _m, _c, members = self.merge()
        self.assertEqual((members["P"], members["Q"], members["R"]),
                         (frozenset({"P"}), frozenset({"Q"}), frozenset({"R"})))

    def test_only_the_directorys_own_domains_and_never_a_group_or_a_calendar_name(self):
        _m, _c, members = self.merge()
        self.assertEqual((members["T"], members["Y"], members["L"]),
                         (frozenset({"T"}), frozenset({"Y"}), frozenset({"L"})))
        self.assertEqual((members["M"], members["X"]), (frozenset({"M"}), frozenset({"X"})))   # a calendar name never anchors
        # no known domains: nothing is joined
        _m2, _c2, none = self.merge(domains=())
        self.assertTrue(all(len(v) == 1 for v in none.values()))

    def test_two_given_names_that_disagree_are_never_merged(self):
        _m, _c, members = self.merge()
        self.assertEqual((members["E"], members["F"]), (frozenset({"E"}), frozenset({"F"})))

    def test_only_rows_the_reader_may_see_are_merged(self):
        merged, _c, members = self.merge(["V", "C"])
        self.assertEqual(members["V"], frozenset({"V"}))   # W is not shown, so not folded in
        self.assertEqual(merged["V"]["days"]["2026-11-20"], {"mail_sent": 3})
        self.assertIn("W", merged)   # kept for lookups that name it, never shown

    def test_a_hidden_person_is_hidden_with_every_account_of_theirs(self):
        # 12-02 live: the owner hidden by his id, his second account (same person by these
        # rules) stood alone as "Vince Alton" with 3 mails received and no team
        live = {**PEOPLE, "W": {**PEOPLE["W"], "name": "Vince Alton", "name_from": "calendar"}}
        # (hidden ids are kept lower-case, as directory object ids are)
        for people in (PEOPLE, live):
            self.assertEqual(tv.hidden_people([], ["V"], people, DOMAINS), {"v", "w"})
        self.assertEqual(tv.hidden_people(["vince@1hourafter.com"], [], live, DOMAINS),
                         {"v", "w"})
        # nobody else is hidden with them; nothing hidden hides nobody
        self.assertEqual(tv.hidden_people([], ["E"], live, DOMAINS), {"e"})
        self.assertEqual(tv.hidden_people([], [], live, DOMAINS), frozenset())

    def test_the_live_snapshot_shape_conserves_activity(self):
        merged, _c, _m = self.merge()
        total = lambda P: sum(sum(c.values()) for p in P.values() for c in p["days"].values())
        self.assertEqual(total(merged), total(PEOPLE))


class LivePgEnrichment(unittest.TestCase):
    def test_enrich_from_pg_merges_actions_matters_and_omits_zero_meetings(self):
        from datetime import date, datetime, timezone

        class FakeCur:
            def __init__(self, rows):
                self._rows = rows
            def fetchone(self):
                return self._rows[0] if self._rows else None
            def fetchall(self):
                return list(self._rows)

        class FakePg:
            def execute(self, sql, params=None):
                if "to_regclass('assist.actions')" in sql:
                    return FakeCur([(True,)])
                if "FROM assist.actions" in sql:
                    return FakeCur([
                        ("v", "mail", "mail_sent", date(2026, 11, 25), 7),
                        ("v", "filemaker", "qc_tested", date(2026, 11, 25), 4),
                        ("v", "sharepoint", "sharepoint_edit", date(2026, 11, 24), 3),
                        ("w", "teams", "teams_sent", date(2026, 11, 25), 5),
                    ])
                if "FROM assist.matter_items" in sql:
                    return FakeCur([("v", "task", "", 6), ("w", "task", "", 2)])
                if "FROM assist.person_closed" in sql:
                    return FakeCur([("v", date(2026, 11, 25), "owner_acted", 11),
                                    ("w", date(2026, 11, 24), "answered", 3)])
                if "to_regclass('biz.meetings')" in sql:
                    return FakeCur([(True,)])
                if "FROM biz.meetings" in sql:
                    return FakeCur([])
                return FakeCur([(False,)])

        merged, counts, members = tv.merge_identities(
            PEOPLE, ["V", "W", "T"], {"V": Counter(tasks=1)}, DOMAINS,
        )
        # Seed a literal 0 meeting entry to verify it is stripped
        merged["T"]["days"]["2026-11-20"] = {"meetings": 0, "mail_sent": 2}
        enriched_people, enriched_counts, new_until = tv.enrich_from_pg(
            FakePg(), merged, counts, members, until=date(2026, 11, 22),
        )
        self.assertEqual(new_until, date(2026, 11, 25))
        self.assertEqual(enriched_people["V"]["days"]["2026-11-25"], {
            "mail_sent": 7, "filemaker": 4, "teams": 5,
        })
        self.assertEqual(enriched_people["V"]["days"]["2026-11-24"]["sharepoint"], 3)
        self.assertEqual(enriched_counts["V"]["tasks"], 8)          # 6 + 2 across V & W
        self.assertEqual(enriched_counts["V"]["alerts_closed"], 14) # 11 + 3 across V & W
        self.assertNotIn("meetings", enriched_people["T"]["days"]["2026-11-20"])
        self.assertIn("filemaker", tv.DONE_CHANNELS)


class TeamCleanlinessAndCachingTests(unittest.TestCase):
    def setUp(self) -> None:
        tv.clear_cache()

    def tearDown(self) -> None:
        tv.clear_cache()

    def test_filters_non_human_and_external_personal_accounts_only(self) -> None:
        domains = ("acme.example",)
        self.assertTrue(tv._is_non_human_or_external_account(
            row("printer", "address", ["printer@acme.example"]), domains))
        self.assertTrue(tv._is_non_human_or_external_account(
            row("No Reply", "address", ["no-reply@acme.example"]), domains))
        self.assertTrue(tv._is_non_human_or_external_account(
            row("Mailer Daemon", "address", ["mailer-daemon@acme.example"]), domains))
        self.assertTrue(tv._is_non_human_or_external_account(
            row("External User", "address", ["outsider@gmail.com"]), domains))
        self.assertTrue(tv._is_non_human_or_external_account(
            row("External Yahoo", "address", ["someone@yahoo.com"]), domains))
        # Real staff member with both company address and personal alias stays visible
        self.assertFalse(tv._is_non_human_or_external_account(
            row("Alex Rivera", "teams", ["alex@acme.example", "alex.personal@gmail.com"]), domains))
        self.assertFalse(tv._is_non_human_or_external_account(
            row("Jordan Lee", "teams", ["jordan@acme.example"]), domains))

    def test_team_parts_uses_60s_ttl_cache(self) -> None:
        from unittest import mock

        class Host(tv.TeamViewMixin):
            store_path = None
            data_dir = None
            state_dir = None
            pg_dsn = None
            def _team_file(self):
                return None
            def _team_scope(self, _r):
                return (True, frozenset(), lambda _o: False, True)
            def _workload_grants(self):
                return None

        host = Host()
        snap = {
            "status": "built",
            "window": {"to": "2026-11-25"},
            "domains": ["acme.example"],
            "people": {
                "a1": row("Alex Rivera", "teams", ["alex@acme.example"]),
                "p1": row("Printer", "address", ["printer@acme.example"]),
                "g1": row("Outsider", "address", ["outsider@gmail.com"]),
            },
        }
        with mock.patch.object(tv, "snapshot", return_value=snap) as m_snap:
            first = host.team_view(None)
            second = host.team_view(None)
        self.assertEqual([p.name for p in first.people], ["Alex Rivera"])
        self.assertEqual([p.name for p in second.people], ["Alex Rivera"])
        # Snapshot only parsed once because the second call hit the 60s TTL cache
        self.assertEqual(m_snap.call_count, 1)


if __name__ == "__main__":
    unittest.main()
