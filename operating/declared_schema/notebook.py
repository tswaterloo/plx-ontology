"""Declared schema of the data notebook (``operator_api.notebook``; see
``operating.declared_schema``): what people and the Ask have learned about the company's
data, one row per note, and each confirmation or dispute of a note beside it.

Step 2 (the people map, ``operator_api.people_map``): a note may be about a person
(``about``: their object id), written from what they do (source ``activity``), dated by the
newest activity its evidence shows (``supported_at``), faded when nothing supports it any more
(``faded_at``: kept, never deleted) and outranked by that person's own correction
(``outranked_by``); ``person`` keeps each studied person's manager (who may confirm their
notes) and the job's read-through mark; ``person_question`` the questions their notes
suggest (their Home tiles).

Step 3 (people, not boxes): ``person_alert`` the alert types the model picked from a
person's notes as theirs, each with its reason and the notes it rests on (read as the
person may read those notes; the person's own choice outranks it,
``operating.briefing.Routing``).

Step 4 (facts that keep themselves honest, ``operator_api.notebook_recheck``): a note whose
evidence holds a ``check`` (a stored statement) is re-run nightly and when a full reader's
Ask reads it. ``note_state`` (one row per re-checked or retired note, beside the note so the
step is safe to run again): ``check_state`` is what the last re-run found (``holds``, ``contradicted`` or
``unrunnable``), ``check_found`` its words, ``contradicted_since`` when it first stopped
holding; a note contradicted past the grace period is retired (``retired_at``, by whom and
why): kept and shown as retired, never deleted. ``note_recheck`` keeps every re-run and
``note_version`` every earlier text and evidence a revision replaced."""

_DDL = """
CREATE TABLE IF NOT EXISTS note (
  id TEXT PRIMARY KEY, at TEXT NOT NULL, text TEXT NOT NULL,
  status TEXT NOT NULL DEFAULT 'candidate'
    CHECK (status IN ('candidate','confirmed','unconfirmed','disputed')),
  source TEXT NOT NULL CHECK (source IN ('ask','correction','seed','person')),
  author TEXT NOT NULL, author_name TEXT, run TEXT,
  evidence TEXT NOT NULL DEFAULT '[]', handles TEXT NOT NULL DEFAULT '[]',
  markings TEXT, seed_key TEXT UNIQUE, feedback_id TEXT,
  confirmed_by TEXT, confirmed_at TEXT, updated_at TEXT NOT NULL);
CREATE INDEX IF NOT EXISTS note_at ON note (at);
CREATE TABLE IF NOT EXISTS note_check (
  note_id TEXT NOT NULL REFERENCES note (id), at TEXT NOT NULL,
  kind TEXT NOT NULL CHECK (kind IN ('person','run')),
  holds INTEGER NOT NULL CHECK (holds IN (0, 1)),
  by TEXT NOT NULL, by_name TEXT, run TEXT, evidence TEXT NOT NULL DEFAULT '[]', said TEXT);
CREATE INDEX IF NOT EXISTS note_check_note ON note_check (note_id, at);
"""

_PEOPLE = """
CREATE TABLE note_v2 (
  id TEXT PRIMARY KEY, at TEXT NOT NULL, text TEXT NOT NULL,
  status TEXT NOT NULL DEFAULT 'candidate'
    CHECK (status IN ('candidate','confirmed','unconfirmed','disputed')),
  source TEXT NOT NULL CHECK (source IN ('ask','correction','seed','person','activity')),
  author TEXT NOT NULL, author_name TEXT, run TEXT,
  evidence TEXT NOT NULL DEFAULT '[]', handles TEXT NOT NULL DEFAULT '[]',
  markings TEXT, seed_key TEXT UNIQUE, feedback_id TEXT,
  confirmed_by TEXT, confirmed_at TEXT, updated_at TEXT NOT NULL,
  about TEXT, supported_at TEXT, faded_at TEXT, outranked_by TEXT);
INSERT INTO note_v2 (id, at, text, status, source, author, author_name, run, evidence, handles,
                     markings, seed_key, feedback_id, confirmed_by, confirmed_at, updated_at)
  SELECT id, at, text, status, source, author, author_name, run, evidence, handles, markings,
         seed_key, feedback_id, confirmed_by, confirmed_at, updated_at FROM note;
DROP TABLE note;
ALTER TABLE note_v2 RENAME TO note;
CREATE INDEX IF NOT EXISTS note_at ON note (at);
CREATE INDEX IF NOT EXISTS note_about ON note (about);
CREATE TABLE IF NOT EXISTS person (
  about TEXT PRIMARY KEY, name TEXT, manager TEXT, read_through TEXT, updated_at TEXT NOT NULL);
CREATE TABLE IF NOT EXISTS person_question (
  id TEXT PRIMARY KEY, about TEXT NOT NULL, question TEXT NOT NULL, why TEXT,
  notes TEXT NOT NULL DEFAULT '[]', handles TEXT NOT NULL DEFAULT '[]', markings TEXT,
  at TEXT NOT NULL);
CREATE INDEX IF NOT EXISTS person_question_about ON person_question (about);
"""

_ALERTS = """
CREATE TABLE IF NOT EXISTS person_alert (
  about TEXT NOT NULL, event_type TEXT NOT NULL, why TEXT,
  notes TEXT NOT NULL DEFAULT '[]', handles TEXT NOT NULL DEFAULT '[]', markings TEXT,
  at TEXT NOT NULL, PRIMARY KEY (about, event_type));
"""

_RECHECK = """
CREATE TABLE IF NOT EXISTS note_state (
  note_id TEXT PRIMARY KEY REFERENCES note (id),
  check_state TEXT CHECK (check_state IN ('holds','contradicted','unrunnable')),
  checked_at TEXT, check_found TEXT, contradicted_since TEXT,
  retired_at TEXT, retired_by TEXT, retired_why TEXT);
CREATE TABLE IF NOT EXISTS note_recheck (
  note_id TEXT NOT NULL REFERENCES note (id), at TEXT NOT NULL,
  state TEXT NOT NULL CHECK (state IN ('holds','contradicted','unrunnable')),
  found TEXT, error TEXT, by TEXT NOT NULL);
CREATE INDEX IF NOT EXISTS note_recheck_note ON note_recheck (note_id, at);
CREATE TABLE IF NOT EXISTS note_version (
  note_id TEXT NOT NULL REFERENCES note (id), at TEXT NOT NULL, text TEXT NOT NULL,
  evidence TEXT NOT NULL, by TEXT NOT NULL, by_name TEXT, why TEXT);
CREATE INDEX IF NOT EXISTS note_version_note ON note_version (note_id, at);
"""

STORE = "notebook"
STEPS = ((1, "initial", (_DDL,)), (2, "people", (_PEOPLE,)), (3, "alerts", (_ALERTS,)),
         (4, "recheck", (_RECHECK,)))
