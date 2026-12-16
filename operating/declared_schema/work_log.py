"""Declared schema of the work_log store (see ``operating.declared_schema``)."""

_DDL = """
CREATE TABLE IF NOT EXISTS event (
  seq INTEGER PRIMARY KEY AUTOINCREMENT, at TEXT NOT NULL,
  reader TEXT NOT NULL, reader_name TEXT,
  kind TEXT NOT NULL, verb TEXT NOT NULL, title TEXT NOT NULL, detail TEXT,
  thread TEXT NOT NULL, source TEXT NOT NULL, source_id TEXT,
  records TEXT NOT NULL DEFAULT '[]', people TEXT NOT NULL DEFAULT '[]',
  awaiting TEXT, once TEXT UNIQUE);
CREATE INDEX IF NOT EXISTS event_reader ON event (reader, seq);
CREATE INDEX IF NOT EXISTS event_thread ON event (reader, thread, seq);
CREATE TABLE IF NOT EXISTS event_record (seq INTEGER NOT NULL, object_id TEXT NOT NULL,
  PRIMARY KEY (object_id, seq));
CREATE TRIGGER IF NOT EXISTS event_no_update BEFORE UPDATE ON event
BEGIN SELECT RAISE(ABORT, 'work_log_is_append_only'); END;
CREATE TRIGGER IF NOT EXISTS event_no_delete BEFORE DELETE ON event
BEGIN SELECT RAISE(ABORT, 'work_log_is_append_only'); END;
CREATE TABLE IF NOT EXISTS thread (reader TEXT NOT NULL, thread TEXT NOT NULL,
  name TEXT, pinned INTEGER NOT NULL DEFAULT 0, case_id TEXT, closed_at TEXT,
  at TEXT NOT NULL, PRIMARY KEY (reader, thread));
"""

STORE = "work_log"
# A row's ``detail`` (an Ask answer, up to 200 KB) sits before ``people`` and ``awaiting``,
# so reading those from the row walks the answer's overflow pages: the reads that check
# every matching row (a page's people re-check, the autopilot's answered-in-Workbench
# lookup) are answered from these indexes alone, never from the rows (AP-11).
_COVERING = """
CREATE INDEX IF NOT EXISTS event_light ON event (reader, seq, thread, kind, at, people);
CREATE INDEX IF NOT EXISTS event_awaiting ON event (kind, at, awaiting)
  WHERE awaiting IS NOT NULL;
"""

# An Ask conversation the person deleted from their chats list: gone from the list, its
# events kept (the log is append-only and stays the record of what was asked).
_HIDDEN = """
CREATE TABLE IF NOT EXISTS thread_hidden (reader TEXT NOT NULL, thread TEXT NOT NULL,
  at TEXT NOT NULL, PRIMARY KEY (reader, thread));
"""

# ACL-safe Ask thread shares: owner shares an Ask thread with a cleared colleague;
# reading a shared thread always re-runs every turn through kept_turns under the
# recipient's own access (fail closed) and can be revoked anytime.
_SHARES = """
CREATE TABLE IF NOT EXISTS thread_shares (
  id TEXT PRIMARY KEY,
  thread TEXT NOT NULL,
  owner_key TEXT NOT NULL,
  owner_name TEXT NOT NULL,
  recipient_key TEXT NOT NULL,
  recipient_email TEXT NOT NULL DEFAULT '',
  recipient_name TEXT NOT NULL DEFAULT '',
  note TEXT,
  shared_at TEXT NOT NULL,
  revoked_at TEXT
);
CREATE INDEX IF NOT EXISTS thread_shares_recipient
  ON thread_shares (recipient_key, revoked_at, shared_at);
CREATE INDEX IF NOT EXISTS thread_shares_owner_thread
  ON thread_shares (owner_key, thread, revoked_at);
CREATE UNIQUE INDEX IF NOT EXISTS thread_shares_active_uniq
  ON thread_shares (owner_key, thread, recipient_key)
  WHERE revoked_at IS NULL;
"""

# A service session's asks (the quality walk) by seq: the chats list leaves them out without
# reading every answer's detail to find its "service" mark (12-15: 0.4-2.5 s per load for a
# reader with a few hundred answers). Filled once from the marks already kept, then by
# ``WorkLog.record`` as each is written.
_SERVICE_ASKS = """
CREATE TABLE IF NOT EXISTS ask_service (seq INTEGER PRIMARY KEY);
INSERT OR IGNORE INTO ask_service (seq)
  SELECT seq FROM event WHERE kind = 'ask' AND detail LIKE '%"service":%'
    AND json_valid(detail) AND json_extract(detail, '$.service') IS NOT NULL;
"""

STEPS = ((1, "initial", (_DDL,)),
         (2, "covering_indexes", (_COVERING,)),
         (3, "hidden_threads", (_HIDDEN,)),
         (4, "thread_shares", (_SHARES,)),
         (5, "service_asks", (_SERVICE_ASKS,)))
