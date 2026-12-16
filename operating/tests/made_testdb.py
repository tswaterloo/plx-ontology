"""A Postgres database holding only the made-things schema (migration 0141), for tests of
the one store at its real boundary; ``unittest.SkipTest`` without a server (as
``pg_testdb``)."""
from __future__ import annotations

from operating import made_store as made
from operating.tests import pg_testdb


class MadeDb:
    def __init__(self) -> None:
        import psycopg
        self.name, self.dsn = pg_testdb.create_db()
        with psycopg.connect(self.dsn, autocommit=True) as conn:
            conn.execute(made._migration_sql())

    def store(self) -> made.MadeStore:
        """A new store over this database (a second one stands for a second API process)."""
        return made.MadeStore(made.PgEngine(dsn=self.dsn))

    def clear(self) -> None:
        import psycopg
        with psycopg.connect(self.dsn, autocommit=True) as conn:
            conn.execute("TRUNCATE made.items, made.migration_runs, made.upload_events CASCADE")

    def drop(self) -> None:
        pg_testdb.drop_db(self.name)
