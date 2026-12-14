"""Declared schema of the saved-question tiles store (``operating.saved_tiles``)."""

STORE = "saved_tiles"
STEPS = ((1, "initial", (
    "CREATE TABLE IF NOT EXISTS tiles (id TEXT PRIMARY KEY, owner TEXT NOT NULL, question TEXT NOT NULL, place TEXT NOT NULL, created REAL NOT NULL)",
    "CREATE TABLE IF NOT EXISTS shares (tile_id TEXT NOT NULL, recipient_key TEXT NOT NULL, recipient_email TEXT NOT NULL, recipient_name TEXT NOT NULL, recipient_oid TEXT NOT NULL, owner_name TEXT NOT NULL, at REAL NOT NULL, PRIMARY KEY (tile_id, recipient_key))",
    "CREATE TABLE IF NOT EXISTS hidden (reader TEXT NOT NULL, tile_id TEXT NOT NULL, PRIMARY KEY (reader, tile_id))",
    "CREATE TABLE IF NOT EXISTS answers (tile_id TEXT NOT NULL, reader TEXT NOT NULL, oid TEXT NOT NULL, question TEXT NOT NULL, status TEXT NOT NULL, answer TEXT, marks TEXT, door_mark TEXT, as_of TEXT, asked_at REAL, seen_at REAL, checked_at REAL, wanted_at REAL, claimed_at REAL, reason TEXT, before TEXT, note TEXT, PRIMARY KEY (tile_id, reader))",
)), (2, "freshness_and_shared", (
    "CREATE TABLE IF NOT EXISTS prefs (reader TEXT PRIMARY KEY, freshness TEXT NOT NULL, at REAL NOT NULL)",
    "CREATE TABLE IF NOT EXISTS shared (share_key TEXT PRIMARY KEY, question TEXT NOT NULL, answer TEXT NOT NULL, marks TEXT NOT NULL, as_of TEXT, asked_at REAL NOT NULL)",
)), (3, "suggestions", (
    "CREATE TABLE IF NOT EXISTS suggestions (reader TEXT PRIMARY KEY, questions TEXT NOT NULL, made_at REAL, attempted_at REAL NOT NULL, note TEXT)",
)),)
