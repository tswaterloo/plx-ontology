"""``page_items.ensure`` replays migration 0064 (the store, its request table and a revoke of
every runner grant on both) and then the runners' read grants. 12-16: the grants replayed were
0078's alone (page_items), so every ensure (the History pull runs one each start) revoked
0147's read of page_requests again and the eight resident History builders failed
InsufficientPrivilege for hours (record_history_stale)."""

from __future__ import annotations

import unittest

from operating.pg import page_items


class _Recorder:
    def __init__(self) -> None:
        self.sql: list[str] = []

    def execute(self, sql: str, *args: object) -> None:
        self.sql.append(sql)


class EnsureGrantsTests(unittest.TestCase):
    def test_every_runner_grant_follows_the_revoking_replay(self) -> None:
        pg = _Recorder()
        page_items.ensure(pg, "biz")
        create = next(i for i, s in enumerate(pg.sql) if "CREATE TABLE IF NOT EXISTS biz.page_requests" in s)
        after = "\n".join(pg.sql[create + 1:])
        self.assertIn("GRANT SELECT ON biz.page_items TO plx_eval", after)
        self.assertIn("GRANT SELECT ON biz.page_requests TO plx_eval", after)

    def test_a_scratch_schema_gets_its_own_grants(self) -> None:
        pg = _Recorder()
        page_items.ensure(pg, "biz_next")
        text = "\n".join(pg.sql)
        self.assertIn("GRANT SELECT ON biz_next.page_requests TO plx_eval", text)
        self.assertNotIn("biz.page_requests", text)


if __name__ == "__main__":
    unittest.main()
