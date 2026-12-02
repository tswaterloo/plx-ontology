-- 0100_assist_readings_several: a reading names every person its message asks to act, not one
-- (also_persons: the staff ids asked beside actor_person; 12-02 judge: every recall miss was a
-- mail asking several people, read as someone else's), and whether the message answers, settles
-- or closes a request made earlier in its thread (answers_earlier; null: not read for it yet).
-- Additive, constant defaults (no table rewrite); a sidecar keyed by message: no comms fingerprint.
ALTER TABLE assist.readings ADD COLUMN IF NOT EXISTS also_persons text[] NOT NULL DEFAULT '{}';
ALTER TABLE assist.readings ADD COLUMN IF NOT EXISTS answers_earlier boolean;
CREATE INDEX IF NOT EXISTS readings_also ON assist.readings USING gin (also_persons) WHERE needs_act;
