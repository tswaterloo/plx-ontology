"""The model decides which mail domains and spelled names link messages to which customer or
supplier rows: the old filters are evidence only, every holder row gets the judgement with the
model's reason (a rejected key is kept, never dropped), a cheap model first and a stronger one only
for what it could not settle, a key is paid for once while its basis stands, 1/10/60 candidates
are each judged once."""
from __future__ import annotations

import unittest
from unittest import mock

from operating.pg import link_judge as L


def party(handle, name, email=None, website=None, kind="customer", active=True):
    return {"kind": kind, "handle": handle, "name": name, "email": email, "website": website,
            "active": active}


def seen(*keys, n=3):
    return {k: {"n": n, "shown_ids": [f"m{i}" for i in range(n)]} for k in keys}


def model(answer):
    """A stand-in model: ``answer(candidate)`` -> its object (n filled in)."""
    calls = []

    def read(batch):
        calls.append([c["key"] for c in batch])
        return [None if (a := answer(c)) is None else {"n": i, **a}
                for i, c in enumerate(batch, 1)]
    read.calls = calls
    return read


class Candidates(unittest.TestCase):
    def test_old_filters_are_signals_never_verdicts(self):
        rows = [party("c1", "Acme Foods", "ap@acme.com"), party("c2", "Cash Sales", "x@gmail.com"),
                party("c3", "Joe", "joe@gmail.com"), party("s1", "Acme Foods Ltd", kind="supplier",
                                                           website="https://www.acme.com"),
                party("c4", "Our Row", "me@petra.example"), {"people": ["Jane Doe"]}]
        by_domain, by_name, staff = L.keys(rows, ["petra.example"])
        self.assertNotIn("petra.example", by_domain)      # our own domain is us, not a party
        doms = {c["key"]: c for c in L.domain_candidates(by_domain, seen("acme.com", "gmail.com"),
                                                         ["petra.example"])}
        # a shared mail provider is a candidate like any domain; the model decides
        self.assertTrue(doms["gmail.com"]["signals"]["shared_mail_provider"])
        self.assertEqual(len(doms["gmail.com"]["basis"]["holders"]), 2)
        self.assertEqual(sorted(h["handle"] for h in doms["acme.com"]["basis"]["holders"]),
                         ["c1", "s1"])
        names = {c["key"]: c for c in L.name_candidates(by_name, seen("cash sales", "joe", "acme"),
                                                        staff, ["petra.example"])}
        self.assertIn("cash sales", names)                # generic words: a signal
        self.assertEqual(names["cash sales"]["signals"]["common_words"], 2)
        self.assertIn("joe", names)                       # a short single word: a candidate
        self.assertNotIn("acme", names)                   # no row holds that name
        self.assertNotIn("acme foods", names)             # no message spells it: costs nothing


def cand(key, holders=1, kind="comm_domain"):
    hs = [party(f"{key}#{i}", f"{key} row {i}") for i in range(1, holders + 1)]
    return L._candidate(kind, key, hs, {"n": 2, "shown_ids": ["m1"], "shown": []}, {})


class Judging(unittest.TestCase):
    def test_the_model_names_the_holders_and_every_holder_keeps_the_reason(self):
        read = model(lambda c: {"verdict": "link", "holders": [2], "used": ["messages"],
                                "reason": "mail is with the second row"})
        rows, left = L.judge([cand("acme.com", holders=3)], [("haiku", read)])
        self.assertEqual(left, 0)
        self.assertEqual({r["target"]: r["verdict"] for r in rows},
                         {"acme.com#1": "not_link", "acme.com#2": "link", "acme.com#3": "not_link"})
        self.assertTrue(all(r["reason"] == "mail is with the second row" and r["model"] == "haiku"
                            for r in rows))
        self.assertEqual(rows[0]["evidence"]["linked_holders"], [2])

    def test_a_rejected_key_is_kept_with_its_reason(self):
        read = model(lambda c: {"verdict": "not_link", "used": ["signals"],
                                "reason": "a free mail provider"})
        rows, _ = L.judge([cand("gmail.com", holders=2)], [("haiku", read)])
        self.assertEqual([(r["verdict"], r["status"], r["reason"]) for r in rows],
                         [("not_link", "ok", "a free mail provider")] * 2)

    def test_only_what_the_cheap_model_could_not_settle_goes_to_the_strong_one(self):
        def cheap(c):
            return {"a.com": {"verdict": "link", "holders": [1], "used": [], "reason": "r"},
                    "b.com": {"verdict": "cannot_tell", "used": [], "reason": "unclear"},
                    "c.com": {"verdict": "link", "holders": [7], "used": [], "reason": "r"},
                    "d.com": None, "e.com": {"verdict": "link", "holders": [1], "used": ["name"],
                                             "reason": "r"}}[c["key"]]
        haiku, sonnet = model(cheap), model(lambda c: {"verdict": "not_link", "used": [],
                                                       "reason": "strong says no"}
                                            if c["key"] != "d.com" else None)
        rows, _ = L.judge([cand(k) for k in ("a.com", "b.com", "c.com", "d.com", "e.com")],
                          [("haiku", haiku), ("sonnet", sonnet)])
        by = {r["key"]: r for r in rows}
        self.assertEqual(sorted(k for call in sonnet.calls for k in call),
                         ["b.com", "c.com", "d.com", "e.com"])   # a.com settled by haiku
        self.assertEqual((by["a.com"]["verdict"], by["a.com"]["tried"]), ("link", ["haiku"]))
        self.assertEqual((by["b.com"]["verdict"], by["b.com"]["model"]), ("not_link", "sonnet"))
        # a reply neither model made usable is kept as such with its reason, never dropped
        self.assertEqual((by["d.com"]["verdict"], by["d.com"]["status"], by["d.com"]["tried"]),
                         ("cannot_tell", "failed", ["haiku", "sonnet"]))

    def test_an_unsure_candidate_the_strong_model_had_no_time_for_is_left_not_stored(self):
        cheap = model(lambda c: {"verdict": "cannot_tell", "used": [], "reason": "unclear"}
                      if c["key"] == "b.com" else
                      {"verdict": "link", "holders": [1], "used": [], "reason": "r"})
        strong = model(lambda c: {"verdict": "not_link", "used": [], "reason": "no"})
        # the deadline passes while the cheap model answers, before the strong pass
        with mock.patch.object(L.time, "monotonic", lambda: 99.0 if cheap.calls else 0.0):
            rows, left = L.judge([cand("a.com"), cand("b.com")],
                                 [("haiku", cheap), ("sonnet", strong)], deadline=1.0)
        self.assertEqual(strong.calls, [])
        self.assertEqual(left, 1)                          # counted as left, not settled
        self.assertEqual([r["key"] for r in rows], ["a.com"])   # no row: the next run reads it
        self.assertEqual(L.due([cand("b.com")], {(r["kind"], r["key"], r["basis_sha"])
                                                 for r in rows}), [cand("b.com")])

    def test_a_link_naming_no_holder_or_a_missing_one_and_a_cited_non_field_are_invalid(self):
        c = cand("x.com", holders=2)
        for raw in ({"verdict": "link", "holders": [], "reason": "r"},
                    {"verdict": "link", "holders": [3], "reason": "r"},
                    {"verdict": "not_link", "used": ["the name"], "reason": "r"},
                    {"verdict": "link", "holders": [1]}):
            got = L.reading_of(c, raw)
            self.assertEqual((got["status"], got["verdict"]), ("invalid", "cannot_tell"), raw)
        self.assertEqual(L.reading_of(c, {"verdict": "maybe"})["status"], "failed")

    def test_a_key_is_paid_for_once_while_its_basis_stands(self):
        first = cand("acme.com", holders=2)
        settled = {("comm_domain", "acme.com", first["basis_sha"])}
        self.assertEqual(L.due([first], settled), [])
        moved = cand("acme.com", holders=3)        # a new row holds the domain: judged again
        self.assertEqual(L.due([moved], settled), [moved])

    def test_1_10_60_candidates_each_judged_once(self):
        for n in (1, 10, 60):
            read = model(lambda c: {"verdict": "link", "holders": [1], "used": [], "reason": "r"})
            cands = [cand(f"d{i}.com", holders=1 + i % 3) for i in range(n)]
            rows, left = L.judge(cands, [("haiku", read), ("sonnet", model(lambda c: None))])
            sent = [k for call in read.calls for k in call]
            self.assertEqual((sorted(sent), left), (sorted(c["key"] for c in cands), 0), n)
            self.assertEqual(len(read.calls), -(-n // L.BATCH), n)
            self.assertEqual(len(rows), sum(len(c["basis"]["holders"]) for c in cands), n)


class ScheduledRun(unittest.TestCase):
    """12-16: nothing scheduled export + apply, so links_unjudged cleared only by hand. ``run``
    reads only a standby, applies its own file and says the run in status.json."""

    def test_no_standby_reads_nothing(self):
        import tempfile
        from pathlib import Path
        with tempfile.TemporaryDirectory() as tmp, \
                mock.patch.object(L, "export", side_effect=AssertionError("read")):
            with self.assertRaises(SystemExit):
                L.run(Path(tmp), standby=None, primary="host=primary", seconds=1)
            self.assertFalse((Path(tmp) / "link-judge" / "status.json").exists())

    def test_export_on_the_standby_then_apply_of_that_file_then_status(self):
        import datetime as dt
        import json
        import tempfile
        from pathlib import Path
        seen_export, seen_apply = [], []

        def export(dsn, out, *, seconds):
            seen_export.append(dsn)
            out.write_text('{"kind": "comm_domain"}\n')
            return {"judged_now": 1, "left": 0}

        def apply(conn, path):
            seen_apply.append(path.read_text())
            return {"lines": 1, "stored": 1}
        conn = mock.MagicMock()
        with tempfile.TemporaryDirectory() as tmp, \
                mock.patch.object(L, "export", side_effect=export), \
                mock.patch.object(L, "apply", side_effect=apply), \
                mock.patch("psycopg.connect", return_value=conn) as connect:
            got = L.run(Path(tmp), standby="host=standby", primary="host=primary", seconds=1,
                        now=dt.datetime(2026, 12, 16, 7, tzinfo=dt.timezone.utc))
            status = json.loads((Path(tmp) / "link-judge" / "status.json").read_text())
            self.assertTrue((Path(tmp) / "link-judge" / "run-20261216T070000Z.jsonl").exists())
        self.assertEqual(seen_export, ["host=standby"])
        connect.assert_called_once_with("host=primary")
        self.assertEqual(seen_apply, ['{"kind": "comm_domain"}\n'])
        self.assertEqual((status["apply"], status["export"], status["file"]),
                         ({"lines": 1, "stored": 1}, {"judged_now": 1, "left": 0},
                          "run-20261216T070000Z.jsonl"))
        self.assertEqual(got["at"], status["at"])

    def test_nothing_judged_applies_nothing_and_still_says_the_run(self):
        import json
        import tempfile
        from pathlib import Path
        with tempfile.TemporaryDirectory() as tmp, \
                mock.patch.object(L, "export", return_value={"judged_now": 0, "left": 0}), \
                mock.patch.object(L, "apply", side_effect=AssertionError("applied")), \
                mock.patch("psycopg.connect", side_effect=AssertionError("primary")):
            L.run(Path(tmp), standby="host=standby", primary="host=primary", seconds=1)
            status = json.loads((Path(tmp) / "link-judge" / "status.json").read_text())
        self.assertEqual(status["apply"], {"lines": 0})


if __name__ == "__main__":
    unittest.main()
