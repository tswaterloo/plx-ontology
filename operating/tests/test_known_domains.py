"""The known-domain set is read from the company's mail and records, not from a list."""
import time
import unittest
from contextlib import contextmanager

from operating import known_domains as kd


class Conn:
    def __init__(self, received, sent, suppliers=(), customers=()):
        self.received, self.sent = received, sent
        self.rel = {"biz.suppliers": suppliers, "biz.customers": customers}
        self.last = None
        self.sent_internal = None

    def execute(self, sql, params=None):
        self.out = []
        if "GROUP BY 1" in sql:
            self.out = [(d,) for d in self.received]
        elif "unnest(e.domains)" in sql:
            self.sent_internal = params[0]
            self.out = [(d,) for d in self.sent]
        elif "to_regclass" in sql:
            self.out = [(False,)]
        elif "information_schema" in sql:
            self.out = [(1,)]
        elif sql.startswith("SELECT email FROM"):
            self.out = [(a,) for a in self.rel[sql.split()[3]]]
        return self

    def fetchone(self):
        return self.out[0]

    def __iter__(self):
        return iter(self.out)


def factory(conn):
    @contextmanager
    def connection():
        yield conn
    return connection


class Known(unittest.TestCase):
    def test_two_way_mail_or_a_record_contact_makes_a_domain_known_one_way_does_not(self):
        conn = Conn(received=["multimoldplastics.com", "spam.example", "plx.example"],
                    sent=["multimoldplastics.com", "onlyoutbound.example"],
                    suppliers=["Ann <ann@acme-supply.com>; bob@other.com"],
                    customers=["buyer@bigcustomer.com"])
        got = kd.load(factory(conn), {"plx.example"})
        self.assertEqual(got, {"multimoldplastics.com", "acme-supply.com", "other.com",
                               "bigcustomer.com"})
        self.assertEqual(conn.sent_internal, ["plx.example"])

    def test_an_unreadable_database_knows_nothing(self):
        @contextmanager
        def down():
            raise RuntimeError("db down")
            yield
        self.assertEqual(kd.load(down, {"plx.example"}), frozenset())

    def test_a_refresh_never_blocks_get_and_the_old_set_is_served_meanwhile(self):
        import threading
        conn = Conn(["a.com"], ["a.com"])
        gate, entered = threading.Event(), threading.Event()
        loads = []

        def connection():
            loads.append(1)
            entered.set()
            gate.wait(5)
            return factory(conn)()
        now = [0.0]
        cache = kd.Cache(connection, lambda: {"plx.example"}, ttl=100, clock=lambda: now[0])
        self.assertEqual(cache.get(), frozenset())          # first load pending: empty, at once
        self.assertTrue(entered.wait(5))
        for _ in range(60):                                  # reads during the load never wait
            self.assertEqual(cache.get(), frozenset())
        self.assertEqual(len(loads), 1)
        gate.set()
        for _ in range(100):
            if cache.get():
                break
            time.sleep(0.02)
        self.assertEqual(cache.get(), {"a.com"})
        self.assertEqual(len(loads), 1)
        # expiry: the stale set is served while a slow refresh runs
        gate.clear(); entered.clear(); conn.received = conn.sent = ["b.com"]
        now[0] = 101
        t0 = time.monotonic()
        self.assertEqual(cache.get(), {"a.com"})
        self.assertLess(time.monotonic() - t0, 1.0)
        self.assertTrue(entered.wait(5))
        self.assertEqual(cache.get(), {"a.com"})
        gate.set()
        for _ in range(100):
            if cache.get() == {"b.com"}:
                break
            time.sleep(0.02)
        self.assertEqual(cache.get(), {"b.com"})
        self.assertEqual(len(loads), 2)

    def test_the_queries_carry_a_statement_timeout(self):
        seen = []
        conn = Conn(["a.com"], ["a.com"])
        orig = conn.execute
        conn.execute = lambda sql, params=None: (seen.append(sql), orig(sql, params))[1]
        kd.load(factory(conn), {"plx.example"})
        self.assertIn("statement_timeout", seen[0])


if __name__ == "__main__":
    unittest.main()
