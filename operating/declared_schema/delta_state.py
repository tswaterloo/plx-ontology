"""Declared schema of the delta state store (see ``operating.declared_schema``)."""

STORE = "delta_state"
STEPS = ((1, "initial", (
            "CREATE TABLE IF NOT EXISTS meta (name TEXT PRIMARY KEY, value TEXT);"
            "CREATE TABLE IF NOT EXISTS changed (source TEXT NOT NULL, key TEXT NOT NULL, "
            "seen_at TEXT NOT NULL, closed INTEGER NOT NULL DEFAULT 0, "
            "PRIMARY KEY (source, key));"
            "CREATE TABLE IF NOT EXISTS context (source TEXT NOT NULL, key TEXT NOT NULL, "
            "PRIMARY KEY (source, key));"
            "CREATE TABLE IF NOT EXISTS owned (object_id TEXT PRIMARY KEY, source TEXT NOT NULL, "
            "key TEXT NOT NULL);"
            "CREATE TABLE IF NOT EXISTS slow (digest TEXT PRIMARY KEY, "
            "timeouts INTEGER NOT NULL);"
)),
         # a followed record naming, by its key, an object no store holds yet (``target``):
         # projected again when that object arrives (``ontology.delta``, ``State.arrived``)
         (2, "awaited", (
            "CREATE TABLE IF NOT EXISTS awaited (target TEXT NOT NULL, source TEXT NOT NULL, "
            "key TEXT NOT NULL, since TEXT NOT NULL, PRIMARY KEY (target, source, key));"
            "CREATE INDEX IF NOT EXISTS awaited_by_record ON awaited (source, key);"
         )),
         # the oldest wait and the expiry (``delta_awaited.AWAIT_DAYS``) read by an index
         (3, "awaited_since", (
            "CREATE INDEX IF NOT EXISTS awaited_by_since ON awaited (since);"
         )))
