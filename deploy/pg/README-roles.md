# Postgres roles (ARCH T7)

Who logs in as what, so no routine session is a superuser. Times are ET.

| Login | Cluster | What it may do | File |
|---|---|---|---|
| `plx_api` | served (5432), db `plx` | read ontology/search/plx_meta; write its query log and feedback; append to each person's memory log and keep their memory items (migration 0030, no DELETE) | `plx_api_role.sql` (SEC-S-13) |
| `plx_loader` | served (5432), db `plx` | runs as `plx_owner`: owns the tables and sequences of the data schemas (ontology, search, plx_meta, memory, delta_stage, steps_stage), creates tables there; `temp_file_limit` | `plx_loader_role.sql` |
| `plx_eval` | served and test | every eval and harness (`scripts/eval_guard.py` sets `PGUSER`): SELECT on the read schemas, its own temporary tables, every transaction read-only by default; no write to any shared table | `plx_eval_role.sql` (ops-hardening-1117) |
| `plx_test` | test (5433) | create and drop its own throwaway databases (CREATEDB only) | `plx_test_role.sql` |
| `<host user>` (superuser) | both | migrations, the ingest host, agents' ad hoc work, the role files themselves | - |

None of them has a SUPERUSER or CREATEROLE attribute or a superuser's membership. The
loader owns tables, which superuser sessions (migrations, the ingest host, agents, and the API
until it runs as `plx_api`) still read and write; a table owner who could define code (a
trigger, rule, policy, view, function, operator or type) could make such a session run it as
a superuser. So in `plx` code stays a superuser's: functions, views, types and the schemas
are not the loader's, and the event trigger `plx_no_code` refuses every code-defining
statement to a session whose user is no superuser (it also fires for `plx_api`); the event trigger `plx_no_code_expr` refuses a non-superuser's table or index statement that leaves a column default, generated column, CHECK or index expression calling any function but a short list of plain ones (`plx_admin.safe_expr`), since those run in the session that writes the row. The event
trigger `plx_data_owner` gives a table a superuser creates in a data schema later (a
migration) to `plx_owner`. Probed on a rehearsal database (11-13,
`operating/tests/test_pg_loader_role.py`): the loader creates, indexes, truncates, analyzes
and drops tables and sequences, sets `temp_file_limit`; it is refused ALTER ROLE, CREATE ROLE,
`session_replication_role`, COPY ... PROGRAM, `pg_read_file`, SET ROLE, ALTER SYSTEM, DROP
EXTENSION, the event triggers and their functions, CREATE/replace FUNCTION (a trigger
function too, pg_temp too), CREATE TRIGGER, RULE, VIEW, POLICY, TYPE, OPERATOR and SCHEMA,
and ALTER DEFAULT PRIVILEGES.
Residual: as a table owner the loader can still disable or drop an existing trigger on its
tables (`memory.log_append_only`'s append-only guard), and change or delete the data, which
is a loader's job; neither runs anything as a superuser. The live database does not have
`plx_no_code_expr` yet: it comes with the next run of the file (the quiet-window step below),
before any unit logs in as the loader.

## Row-level security (part E of the data-protection plan): built, OFF

`operating/pg/rls.py` (no migration: the business and comms tables are re-created by their
builds, so the policies are kept by code). OFF until someone runs `enable`; none of the
commands below has been run on the served database.

| Command (a superuser login, `--dsn`) | What it does |
|---|---|
| `python3 -m operating.pg.rls status` | switch, roles, per table RLS / policies / reader grant, drift (`problems`; exit 1 when any) |
| `python3 -m operating.pg.rls sql` | prints every policy statement (review aid; runs nothing) |
| `python3 -m operating.pg.rls apply` | roles, the reader role's grants, policies; no effect on any read while RLS is off |
| `python3 -m operating.pg.rls enable` | `apply`, RLS on per enforced table (short lock each), then `ALTER DATABASE plx SET plx.rls = 'on'` (`ts_match_vq` LEAKPROOF only if a word index is enforced: none today) |
| `python3 -m operating.pg.rls disable` | switch off first, then RLS off per table (policies kept) |
| `python3 -m operating.pg.rls drop` | `disable`, policies dropped, the reader role's grants revoked, `ts_match_vq` NOT LEAKPROOF |

Policies are made for: `biz.emails`, `attachments`, `teams_messages`, `sharepoint_files`,
`meetings`, `meeting_transcripts` (the reader's held comms units), `biz.comm_text` (its
message's row), every class-guarded `biz` table (the door's held classes: records,
record_links, page_items, sales_*, purchase_*, customers, suppliers, measure_values ...),
`ontology.text_fields` (its object's audience key and marking set), `ontology.text_chunks` and
`ontology.chunk_words` (their field's), `search.chunks` and `search.entities` (audience key and
held markings, as `retrievers.PERM`).

`enable` turns RLS on only where it costs no read any time (owner bar 11-30: every compared
read at or below today's p50 and p90, same rows): the class-guarded `biz` tables, `search.*`
and (12-01) the six comms tables. The comms rule is `unit OPERATOR(plx_guard.<@) <held units as an
int4multirange>` (`operating/pg/comms_unit_op.py`, the same operator the AI's guarded comms
views use, kept outside `plx_rls` so `rls drop` never removes it): an operator whose planner estimate is a constant (0.995), so a reader's
statement keeps the plan the API's role gets (the 11-30 form, `unit = ANY(int4[])`, let the
planner size the reader's share and a staff mail search read all text fields: minutes instead
of seconds). What the search reads of the whole table (date floors, whether a handle is a
message, a word's estimate) it reads through `plx_rls` (dates views, `<schema>_words_rows`),
never under the reader's policy. `comm_text` and the text/word indexes keep their policies but
stay off (`rls.NOT_ENFORCED*`): their rules join every matched row to its message or object, a
lookup per matched row; they come on with a `unit` column of their own (a comms train), each
with its own measured pass.

Roles: `plx_rls_reader` (NOLOGIN, never BYPASSRLS) is what the API switches to for a reader's
own-table transaction (the mail and Teams search and open); `plx_rls_full` holds a
`USING (true)` policy on every covered table and its members keep full access:
`plx_api`, `plx_eval` (outside a reader's transaction: workers, Assist, Autopilot, Insights),
`plx_loader`, `plx_owner`, `plx_standby`. They are granted `WITH INHERIT TRUE`: `plx_api`,
`plx_eval` and `plx_owner` are NOINHERIT, and a plain grant would leave them under a
default-deny with RLS on (`enable` refuses when a member would not hold the policy).
Superusers (the host user: coding agents and ops; `postgres`) and table owners bypass RLS.
Revoking the members' full access later is one statement:
`REVOKE plx_rls_full FROM plx_api, plx_eval, plx_loader, plx_owner, plx_standby;`
(agents' superuser login is separate: `ALTER ROLE <host user> NOSUPERUSER`, owner's call).

The guarded views (`biz_sql`, `biz_page`, `biz_person`) are owned by the superuser, so RLS
does not apply through them: they already are the database door for plx.sql and pages.

Builds: a swap's new table carries no policy. `sql_views.drop` drops the `comm_text` reader
policy before a comms swap (it reads the comms table and would block the swap's DROP of the
old one) and `sql_views.make` puts the policy, RLS and the reader grant back while the switch
is on (`rls.unfollow` / `rls.follow`). Both run in the build's superuser session (the
`plx_no_code` trigger refuses policy DDL to anyone else). A session reads the switch it
started with: after `enable` or `disable`, `plx-release restart` (warm switch) moves the API's
pooled sessions. Emergency stop for one process: `PLX_PG_RLS=off`.

## Logging in as a role: peer maps
Each OS user maps to the role in `pg_ident.conf`, and a `pg_hba.conf` line above the generic
`local all all peer` uses the map:
```
# served cluster /etc/postgresql/17/main
pg_ident.conf:  plxeval    <host user>         plx_eval
                plxeval    plx-sparkpg    plx_eval
                plxapi     plx-workbench  plx_api
                plxapi     <host user>         plx_api
                plxloader  <host user>         plx_loader
pg_hba.conf:    local  plx  plx_eval    peer map=plxeval
                local  plx  plx_api     peer map=plxapi
                local  plx  plx_loader  peer map=plxloader
# test cluster /etc/postgresql/17/test
pg_ident.conf:  plxeval    <host user>  plx_eval
                plxtest    <host user>  plx_test
                plxloader  <host user>  plx_loader      (rehearsals only)
pg_hba.conf:    local  all  plx_eval    peer map=plxeval
                local  all  plx_test    peer map=plxtest
                local  all  plx_loader  peer map=plxloader
```
`plx-sparkpg` was the Spark runs' relay to the served cluster (removed 12-05: every byte a
Spark read from the box was AWS egress, ~$50-140/day). Spark runs read their Spark's hot
standby only (`deploy/spark/standby_guard.py`, `deploy/spark/egress_budget.json`); the box
keeps the `pg_ident` line until it is dropped (undo of the drop: add it back, reload).
Backups of the files before each change: `*.bak-s13` (API), `*.bak-t7` (loader, tests), `*.bak-eval` (eval role, 11-17), `pg_ident.conf.bak-sparkpg` (Spark relay).
`sudo pg_ctlcluster 17 <main|test> reload` applies them; nothing restarts.

## Tests
`tools/testslot.py` sets `PGUSER=plx_test` for a run it points at the test cluster, when that
login works and is no superuser (else the run logs in as before). The few tests that prove a
superuser-run deploy file (the role files) log in as the OS user's own superuser explicitly
(`operating.pg.scratch_db.superuser_dsn`). Undo: delete the two map lines (or set
`PLX_TEST_PG_USER` to the OS user), then `DROP ROLE plx_test` once its databases are gone.

## Loaders
1. `psql -X -d plx -f deploy/pg/plx_loader_role.sql`; re-run until `left_with_another_owner`
   is 0 (a table a long reader holds misses its 3 s lock wait and is moved on a later run).
2. A loader unit logs in as the role through `PGUSER` (the DSN names no user, so libpq takes
   it; the env files are left alone). A drop-in per unit, used on the unit's next start (the
   path/timer units start on their own; nothing is restarted by hand):
   ```
   # /etc/systemd/system/<unit>.service.d/zz-pg-loader.conf
   [Service]
   Environment=PGUSER=plx_loader
   ```
   Units: `plx-ontology-pg-follow`, `plx-search-follow`, `plx-search-generation`,
   `plx-delta-compact`, `plx-delta`. Then `sudo systemctl daemon-reload`, and after each
   unit's next run: `journalctl -u <unit> --since -15min | grep -i 'permission denied\|must be owner'`.
3. Undo a unit: delete its drop-in and daemon-reload (its next run logs in as before).
   Undo everything: the drop-ins, then `psql -X -d plx -f deploy/pg/plx_loader_role_undo.sql`.

## plx-ingest (an operator step, never an automated one)
`plx-ingest` (operating.host serve, ingest mode) is the capture host and stays on the owner
login until an operator moves it in a quiet window: add the same drop-in to
`plx-ingest.service`, `daemon-reload`, and restart it only when no capture cycle is mid-run
(`python3 -m operating.host status --state-dir $PLX_INGEST_STATE` shows idle). Its Postgres
work is the same delta/follow statements as the loaders above, so the grants cover it; watch
the first cycle's journal for `permission denied`, and undo by deleting the drop-in and
restarting it again. The job queue (`plx_jobq` database, `plx-jobq-worker`) and the
proactive, truth-check and autopilot units are readers plus their own state; they move to a
reader role in a later step (the API's grants are the model).

## Live state and the read check (11-13, 8:45 PM ET)
The first version of the role file (8:00 PM) moved two views (`ontology.object_values`,
`object_values_typed`) to `plx_owner` while 9 of their tables stayed the superuser's (their
long readers held the lock), so every read through the views failed until the coordinator
granted plx_owner SELECT. Fixed: the views are the superuser's again (checked first in a
rolled-back transaction, then committed), and the file now grants plx_owner SELECT on
every relation of the data schemas and never moves a view. Before and after any further
ownership step, run as the superuser, as plx_api and as plx_owner:
```sh
for r in "" "SET ROLE plx_api;" "SET ROLE plx_owner;"; do
  psql -X -At -d plx -c "$r" -f deploy/pg/read_check.sql | grep -ci error; done
```
(expected 0 / 7 / 0 once migration 0030 is applied: plx_api has never been granted the
delta_stage schema; 0 / 9 / 0 before it, when memory.log and memory.item fail too.)
Still to do, in a quiet window only (no delta, follower or proactive run reading the
ontology), with the read check after: the 9 ontology tables still the superuser's
(objects, object_versions, value_sources, link_rows, link_skeletons, link_texts,
schema_migrations, load_state, store_meta) - re-run the role file. Only then add the unit
drop-ins. One-command undo of everything: `psql -X -d plx -f deploy/pg/plx_loader_role_undo.sql`.

## The guarded comms views' unit operator (12-03)

The AI's guarded comms views (`biz_sql.emails`, `teams_messages`, `attachments` ...: plx.sql and
the Ask's comms search and open) test a row's unit with `OPERATOR(plx_guard.<@)` against the
reader's held units as one int4multirange (planner estimate a constant 0.995, no index serves
it); a person's own views (`biz_person.*`) keep `unit = ANY(...)`. The operator, its function
`plx_guard.unit_held(integer, int4multirange)` and the schema are made by whoever makes the
views (`comms_unit_op.ensure_unit_op`, called from `sql_views.make` and `record_comms`): a
superuser's statement (the `plx_no_code` trigger refuses anyone else). After a deploy that
changes a guarded view's DDL, run as a superuser:

    python3 -m operating.pg.sql_views install

It makes the operator when missing and re-makes only the views whose DDL hash changed, each
step lock-bounded (`LOCK_TIMEOUT_MS`). No reader role needs a grant on `plx_guard`.

The comms layout (12-05: `emails`/`meetings` one row per message or meeting, the per-copy
rows under `email_copies`/`meeting_copies`, `mail_coverage`) is made without that step:
`python3 -m operating.pg.sql_views follow` (with the API's `PLX_PG_DSN`, the views' owner)
runs from `plx-release` once a release that reads it serves, and at the start of every
business views refresh.
Until it has run, the code reads the per-copy views under their old names and answers
an identity read "not ready" (`comms_identity.served`).
