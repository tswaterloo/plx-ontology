"""Messages -> customers/suppliers by participant domains and party names: the MODEL decides
(``biz.link_judgements``); a key links only the rows it was judged a link to, and a key judged
not a link, one the model could not tell and one not judged yet link nothing and are reported.
At the boundary (``PartyIndex`` over party rows and judgements), never one test per helper."""
import tempfile
import unittest
from unittest import mock

from operating.pg import message_parties as mp


def party(kind, handle, name, email=None, website=None, active=True):
    return {"kind": kind, "handle": handle, "name": name, "email": email, "website": website,
            "active": active}


PARTIES = [
    party("customer", "c1", "Acme Foods Inc.", "ap@acmefoods.com"),
    party("customer", "c2", "Acme Foods Ltd", "ap@acmefoods.com"),     # same name: one party
    party("customer", "c3", "Northwind Spa", "x@shared-agency.com"),
    party("supplier", "s1", "Brightline Chemicals", None, "https://www.brightline.ca/x"),
    party("supplier", "s2", "Other Agency", "y@shared-agency.com"),     # two parties: ambiguous
    party("customer", "c4", "Gmail User", "someone@gmail.com"),
    party("customer", "c5", "Ours Customer", "q@ourco.com"),
    party("customer", "c6", "Sunrise", None),
    party("customer", "c7", "Sunrise Foods", None),
    party("customer", "c8", "Unused Name Corp", None, active=False),
    party("customer", "c9", "Venessa Bandiera", None),
    party("customer", "c10", "For and Against", None),
    party("customer", "c11", "Zorbex", None),
    party("customer", "c12", "Express Wash Co", None),
    party("customer", "c13", "Royal Coach Express Wash Co", None),
    party("customer", "c14", "Staff Person Customer", "someone@ourco.com"),
    {"people": ["Venessa Bandiera"]},
]


JUDGED = {
    ("comm_domain", "acmefoods.com", "customer", "c1"): "link",
    ("comm_domain", "acmefoods.com", "customer", "c2"): "link",
    ("comm_domain", "brightline.ca", "supplier", "s1"): "link",
    ("comm_domain", "gmail.com", "customer", "c4"): "not_link",
    ("comm_domain", "shared-agency.com", "customer", "c3"): "cannot_tell",
    ("comm_domain", "shared-agency.com", "supplier", "s2"): "cannot_tell",
    ("comm_name", "acme foods", "customer", "c1"): "link",
    ("comm_name", "acme foods", "customer", "c2"): "not_link",
    ("comm_name", "zorbex", "customer", "c11"): "link",
    ("comm_name", "express wash", "customer", "c12"): "link",
    ("comm_name", "royal coach express wash", "customer", "c13"): "link",
    ("comm_name", "for and against", "customer", "c10"): "link",   # the model, not a word list
    ("comm_name", "sunrise", "customer", "c6"): "not_link",
}


class DomainRules(unittest.TestCase):
    def setUp(self):
        self.ix = mp.PartyIndex(PARTIES, own_domains=["ourco.com"], judged=JUDGED)

    def test_a_domain_links_only_the_rows_the_model_judged_it_a_link_to(self):
        got = self.ix.parties_of_domains(["mail.acmefoods.com"])    # a subdomain of a held domain
        self.assertEqual(got, {("customer", "c1"), ("customer", "c2")})
        self.assertEqual(self.ix.parties_of_domains(["brightline.ca"]), {("supplier", "s1")})

    def test_rejected_unsure_unjudged_and_own_domains_link_nothing_and_say_why(self):
        for d in ("shared-agency.com", "gmail.com", "ourco.com", "unknown-domain.org"):
            self.assertEqual(self.ix.parties_of_domains([d]), set(), d)
        self.assertNotIn("ourco.com", self.ix.domains)   # our own domain is us: never a key
        self.assertEqual(mp._held(self.ix, "comm_domain", {"gmail.com": 4, "shared-agency.com": 2,
                                                           "acmefoods.com": 9}),
                         {"not_link": 1, "cannot_tell": 1, "unjudged": []})
        unjudged = mp.PartyIndex(PARTIES, own_domains=["ourco.com"])   # no judgement stored
        self.assertEqual(unjudged.parties_of_domains(["acmefoods.com"]), set())
        self.assertEqual(mp._held(unjudged, "comm_domain", {"acmefoods.com": 9})["unjudged"],
                         ["acmefoods.com"])


class RedoCli(unittest.TestCase):
    def run_cli(self, got_lock):
        conn = mock.MagicMock()
        conn.__enter__.return_value = conn
        conn.execute.return_value.fetchone.return_value = (got_lock,)
        with mock.patch("psycopg.connect", return_value=conn), \
                mock.patch.object(mp, "redo_batched", return_value={"rows_updated": 0}) as rb, \
                mock.patch("builtins.print"):
            code = mp.main(["redo", "--view", "emails"])
        return code, rb, conn

    def test_a_hand_redo_never_overlaps_a_views_refresh(self):
        from operating.pg import business_views as bv
        code, rb, conn = self.run_cli(False)
        self.assertEqual((code, rb.called), (2, False))
        self.assertEqual(conn.execute.call_args[0][1], (bv.REFRESH_LOCK,))
        code, rb, _ = self.run_cli(True)
        self.assertEqual((code, rb.called), (0, True))


class RedoBudget(unittest.TestCase):
    """A hand redo rewrites the changed rows of a multi-GB table: it waits on the WAL budget
    before every batch (never inside one), and a budget that stops it stops the writes."""

    def write(self, total):
        w = mock.MagicMock()
        w.transaction.return_value.__enter__.return_value = None
        w.transaction.return_value.__exit__.return_value = False

        def execute(sql, *a, **k):
            r = mock.MagicMock()
            r.fetchone.return_value = (total,)
            r.rowcount = 1
            log.append("update" if sql.lstrip().startswith("UPDATE biz.emails") else "other")
            return r
        log = []
        w.execute.side_effect = execute
        return w, log

    def run_redo(self, total, budget):
        w, log = self.write(total)
        with mock.patch.object(mp, "_stage_links"), \
                mock.patch.object(mp, "infer", return_value=({}, {"unjudged": []})), \
                mock.patch("operating.pg.business_comms.links_rule", return_value="stamp"):
            try:
                got = mp.redo_batched(w, "emails", batch=2, min_free_gb=0, budget=budget,
                                      path=tempfile.gettempdir())
            except RuntimeError as exc:
                got = exc
        return got, log

    def test_every_batch_waits_on_the_budget_first(self):
        budget = mock.MagicMock()
        got, log = self.run_redo(5, budget)
        self.assertEqual(budget.wait.call_count, 3)            # batches of 2 over 5 rows
        self.assertEqual(log.count("update"), 3)

    def test_a_budget_that_gives_up_stops_the_writes_unstamped(self):
        budget = mock.MagicMock()
        budget.wait.side_effect = [None, RuntimeError("wal budget timeout")]
        got, log = self.run_redo(5, budget)
        self.assertIsInstance(got, RuntimeError)
        self.assertEqual(log.count("update"), 1)                # one batch, then stopped


class NameRules(unittest.TestCase):
    def setUp(self):
        self.ix = mp.PartyIndex(PARTIES, own_domains=["ourco.com"], judged=JUDGED)

    def hits(self, *texts):
        with mock.patch.object(mp, "_texts", return_value=iter(
                [(f"o{i}", t) for i, t in enumerate(texts)])):
            return mp.name_hits(mock.Mock(), self.ix, "teams_messages", "t", "true")

    def test_a_name_links_only_the_rows_the_model_judged_and_every_name_found_is_counted(self):
        got, found = self.hits("Call with ACME foods, Zorbex tomorrow", "Sunrise is closed",
                               "For and Against agenda", "Gmail User asked")
        self.assertEqual(got, {"o0": {("customer", "c1"), ("customer", "c11")},
                               "o2": {("customer", "c10")}})
        self.assertEqual(found, {"acme foods": 1, "zorbex": 1, "sunrise": 1,
                                 "for and against": 1, "gmail user": 1})
        self.assertEqual(mp._held(self.ix, "comm_name", found),
                         {"not_link": 1, "cannot_tell": 0, "unjudged": ["gmail user"]})

    def test_the_longest_name_wins_where_a_shorter_one_sits_inside_it(self):
        self.assertEqual(self.ix.names_in("Royal Coach Express Wash Co order"),
                         {"royal coach express wash"})
        self.assertEqual(self.ix.names_in("Express Wash Co and Royal Coach Express Wash Co"),
                         {"express wash", "royal coach express wash"})

    def test_quoted_history_of_a_chat_message_is_not_its_text(self):
        own = mp.own_text("see Acme Foods\nOn Mon, X wrote:\n> Zorbex stuff")
        self.assertIn("Acme Foods", own)
        self.assertNotIn("Zorbex", own)
        self.assertEqual(mp.own_text("plain Zorbex"), "plain Zorbex")

    def test_1_10_60_messages_each_linked_once(self):
        for n in (1, 10, 60):
            got, found = self.hits(*["zorbex order"] * n)
            self.assertEqual((len(got), found), (n, {"zorbex": n}), n)


if __name__ == "__main__":
    unittest.main()
