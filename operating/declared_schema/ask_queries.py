"""Declared schema of the ask_queries store (see ``operating.declared_schema``): the
statement and rows behind each ``sql://`` result an Ask answer cites, kept as long as the
answer is (``operator_api.ask_queries``)."""

_DDL = """
CREATE TABLE IF NOT EXISTS query (
  rid TEXT PRIMARY KEY, at TEXT NOT NULL, reader TEXT NOT NULL, door_mark TEXT,
  answer_id TEXT, about TEXT NOT NULL, statement TEXT NOT NULL,
  columns TEXT NOT NULL, rows TEXT NOT NULL, records INTEGER NOT NULL,
  as_of TEXT, measure TEXT);
CREATE INDEX IF NOT EXISTS query_reader ON query (reader, at);
"""

STORE = "ask_queries"
STEPS = ((1, "initial", (_DDL,)),)
