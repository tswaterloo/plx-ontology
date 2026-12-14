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

# the reader's permission door in its parts under each door mark an answer was read with
# (``operator_api.ask_reopen_door``): zlib-compressed JSON, one row per mark
_DOOR_PARTS = """
CREATE TABLE IF NOT EXISTS door_parts (
  mark TEXT PRIMARY KEY, reader TEXT NOT NULL, at TEXT NOT NULL, body BLOB NOT NULL);
"""

STORE = "ask_queries"
# how each result gets its figures in the Ask session's own words (``plx.sql``'s ``about``,
# owner 12-09: people read these, never the statement); one row per result that has them
_DESCRIBED = """
CREATE TABLE IF NOT EXISTS described (rid TEXT PRIMARY KEY, words TEXT NOT NULL);
"""

STEPS = ((1, "initial", (_DDL,)), (2, "door_parts", (_DOOR_PARTS,)),
         (3, "described", (_DESCRIBED,)))
