"""The fresh readings run (started after every capture delta, 5 minute unit timeout) must not
scan every stored reading to prune; the long run still does."""
import datetime as dt
import unittest
from unittest import mock

from operating import assist_readings as ar


class _Pg:
    def __init__(self):
        self.sql = []

    def __enter__(self):
        return self

    def __exit__(self, *a):
        return False

    def execute(self, sql, *a):
        self.sql.append(sql)
        m = mock.Mock()
        m.fetchone.return_value = (True,)
        return m

    def transaction(self):
        return self


class FreshRun(unittest.TestCase):
    def _run(self, **kw):
        pruned = mock.Mock(return_value=3)
        counts = {"failed": {}, "left": 0, "read": 0}
        with mock.patch("psycopg.connect", return_value=_Pg()), \
                mock.patch.object(ar, "ensure"), mock.patch.object(ar, "_covered", return_value=1), \
                mock.patch.object(ar, "prune", pruned), mock.patch.object(ar, "Sink"), \
                mock.patch.object(ar, "read_messages", return_value=counts):
            out = ar.run("dsn", read=lambda c: None, model="m",
                         now=dt.datetime(2026, 12, 2, tzinfo=dt.timezone.utc), **kw)
        return out, pruned

    def test_fresh_run_does_not_prune(self):
        out, pruned = self._run(fresh_minutes=30)
        pruned.assert_not_called()
        self.assertEqual(out["status"], "ok")

    def test_long_run_prunes(self):
        out, pruned = self._run()
        pruned.assert_called_once()
        self.assertEqual(out["pruned"], 3)


if __name__ == "__main__":
    unittest.main()
