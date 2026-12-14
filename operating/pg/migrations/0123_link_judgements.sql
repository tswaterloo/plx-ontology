-- 0123_link_judgements: the model's judgement of each link rule key (operating/pg/link_judge.py).
-- A rule that would link records (a participant's mail domain to the party whose rows hold it, a
-- party's name spelled in a message to that party) is a CANDIDATE: the model reads its evidence
-- once and says link / not_link / cannot_tell with its reason; the decision is kept, so a key is
-- never paid for twice while its identity facts (``basis_sha``) stand. One row per (kind, key,
-- target): ``evidence`` holds the facts the model was shown (the party's rows, the domain or
-- name, how many messages carry it, which messages were shown by object id), ``used`` the facts
-- it cited, ``tried`` every model asked in order (a cheap model first, a stronger one only when
-- the first could not tell), ``status`` ok / failed / invalid / withheld with ``reason``.
-- A rejected candidate is never dropped: it stays here, and its links are served as leads with
-- this reason.
-- biz.comm_party_links gains ``rule_key`` (the domain or name a rule link came by), so a link
-- joins its judgement. Additive: no row, value or link changes; no digest moves. Read by the
-- full readers through 0121's default privileges; no staff door view reads it.
-- Undo: DROP TABLE biz.link_judgements; ALTER TABLE biz.comm_party_links DROP COLUMN rule_key.
DO $migration$
BEGIN
    IF to_regnamespace('biz') IS NULL THEN
        RETURN;
    END IF;
    CREATE TABLE IF NOT EXISTS biz.link_judgements (
        kind        text NOT NULL,
        key         text NOT NULL,
        target_kind text NOT NULL,
        target      text NOT NULL,
        basis_sha   text NOT NULL,
        evidence    jsonb NOT NULL,
        verdict     text NOT NULL CHECK (verdict IN ('link', 'not_link', 'cannot_tell')),
        reason      text NOT NULL,
        used        text[] NOT NULL DEFAULT '{}',
        model       text NOT NULL,
        tried       text[] NOT NULL DEFAULT '{}',
        status      text NOT NULL CHECK (status IN ('ok', 'failed', 'invalid', 'withheld')),
        read_ver    integer NOT NULL,
        read_at     timestamptz NOT NULL,
        PRIMARY KEY (kind, key, target_kind, target)
    );
    CREATE INDEX IF NOT EXISTS link_judgements_verdict ON biz.link_judgements (kind, verdict);
    IF to_regclass('biz.comm_party_links') IS NOT NULL THEN
        ALTER TABLE biz.comm_party_links ADD COLUMN IF NOT EXISTS rule_key text;
    END IF;
END
$migration$;
