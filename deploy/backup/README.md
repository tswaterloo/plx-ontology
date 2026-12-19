# Backups of the Workbench server

Rishi (29 Oct 2026): backups in three places (a local copy plus two other regions or
providers), nightly Postgres dumps and state backups, and a restore test.

## What is backed up (nightly, 03:15 ET; restore test nightly, 04:30 ET)

- **Postgres `plx`** (`pg_dump -Fc` on one exported snapshot): the DDL of every schema and
  the extensions; the data of `plx_meta` (and `public`). The data of `search` and
  `ontology` (~100 GB, rebuilt by the projection build and the search follower) is left out
  by default; `PLX_BACKUP_PG_SCHEMA_ONLY=` (empty) dumps everything. The manifest holds the
  exact row count of every table whose data is dumped (null: schema only).
- **Small state** under `/data/plx-state` (online SQLite backups on read-only connections,
  never a copy of a live WAL file; then one tar.gz, ~7 MB): `console-journal.sqlite` (the
  console's actions journal), `projection/ontology.sqlite.gap-inbox.sqlite` (gaps, acks,
  visits, history), `projection/CURRENT`, `projection/delta/CURRENT.json` and
  `cycles.jsonl` (delta state, not the delta layers), `host/host.sqlite`,
  `carried-cloud/host.sqlite`, `reviews.sqlite`, `case-runtime/{cases,originals,
  kind-confirmations}.sqlite` and `.cursors`, `session-replay.sqlite`,
  `console-ticket-audit.jsonl`, `search/follow.json`, `truth-check/{status.json,report.md}`
  and small JSON files; `actions.sqlite` and `actions/journal.jsonl` when they exist; the AI
  watcher store and its switch (`ai-watcher/watcher.sqlite`, `ai-watcher/switch.json`); and
  the app's data dir `${XDG_STATE_HOME:-~/.local/state}/plx-workbench-app` (feedback,
  known readers, test records), archived under `extra/`. A file over 512 MB is refused.
- **Config**: `~/.config/plx`, `/etc/plx`, `/etc/systemd/system/plx-*` as a tar with modes,
  owners and times kept. Only an allowlist is stored in plain text: unit files (`.service`,
  `.timer`, `.path`) and the Caddyfile whose text assigns no key/secret/token/password/DSN/
  authorization value, plus systemd drop-ins (`<unit>.d/*.conf`) and the reader-policy files
  (`host.json`, `employee_policy.json`, `portal_access.json`, `*_audience.json`) under the same
  screen. A backup that would leave out one of these (a secret-shaped line, an unreadable
  file) and has no passphrase to encrypt it exits 7 and lists it as `restore_files_missing`.
  Every other file (JSON, `.conf`, env files, anything unfamiliar) is
  a secret-class file, whatever its content looks like (the name screen is a second check,
  not the boundary): with
  `PLX_BACKUP_SECRETS_PASSPHRASE_FILE` set it goes to `secrets-<stamp>.tar.gpg` (gpg
  symmetric AES256; keep the passphrase off this machine too), else it is only listed in the
  manifest (path, mode, size).
- NOT backed up (large, rebuilt from the source systems): the projection store and delta
  layers, `case-runtime/source-mirror.sqlite` (62 GB), the capture stores.

## Layout, rotation, disk budget

`/data/backups/daily/` holds the 4 newest sets, `/data/backups/weekly/` the 4 newest weekly
sets (hard links). A set is `plx-<stamp>.dump`, `state-<stamp>.tar.gz`,
`config-<stamp>.tar.gz`, optionally `secrets-<stamp>.tar.gpg`, and `manifest-<stamp>.json`
(written last; a set without it is incomplete). Then the oldest sets are removed while all
exceed `PLX_BACKUP_MAX_GB` (20). No run starts when `/data` would keep less than
`PLX_BACKUP_MIN_FREE_GB` (200) free (exit 5).

Rotation protects the newest set, the most recent dump with intact state, and the
newest whole set, even above the byte cap. These can be three different dates after
consecutive failures. A run missing required configuration exits 7. The restore check fails on
that set, and off-box selection looks back for a whole set. The restic restore check
also rejects a partial manifest already present in a snapshot.

## Run by hand

    deploy/backup/backup.sh          # 0 ok, 3 a state store missing, 4 off-site failed,
                                     # 5 disk guard, 6 pg dump failed (state+config kept)
    deploy/backup/restore_test.sh    # newest set: digests, dump into a throwaway DB (dropped),
                                     # PRAGMA integrity_check of each restored SQLite store

## Install (system units, run as $PLX_USER)

The units run from the current release (`deploy/release/plx-release`, docs/release.md) and
are rendered from templates with the host user's settings (`~/.config/plx/deploy.env`):

    python3 $PLX_RELEASES/current/deploy/render.py --out /tmp/plx-units
    sudo install -m 644 /tmp/plx-units/plx-backup.{service,timer} \
         /tmp/plx-units/plx-restore-test.{service,timer} /etc/systemd/system/
    sudo systemctl daemon-reload
    sudo systemctl enable --now plx-backup.timer plx-restore-test.timer
    sudo systemctl start plx-backup.service && sudo systemctl start plx-restore-test.service
    systemctl list-timers 'plx-backup*' 'plx-restore*'

Settings go in `~/.config/plx/backup.env` (mode 600), e.g. `PLX_BACKUP_OFFSITE_HOOK=` or
`PLX_BACKUP_SECRETS_PASSPHRASE_FILE=`. The units never read `plx.env`.

## Restore

Stop writers first: `sudo systemctl stop plx-api-cycle.target plx-ingest plx-delta.timer
plx-delta-compact.timer plx-search-follow.timer plx-truth-check.timer`.
Pick a set: `S=/data/backups/daily; T=<stamp>`.

1. Verify: `deploy/backup/restore_test.sh` (newest set) or compare
   `sha256sum $S/*-$T.*` with `manifest-$T.json`.
2. State: `mkdir /tmp/r && tar -xzf $S/state-$T.tar.gz -C /tmp/r`; for each store to
   restore, move the live file and its `-wal`/`-shm` aside, then
   `install -m 600 /tmp/r/<rel> /data/plx-state/<rel>` (`extra/data/...` goes back to
   `/data/...`). Each restored `.sqlite` is a complete, checkpointed database.
3. Config: `sudo tar -xpzf $S/config-$T.tar.gz -C /` (modes and owners kept); secrets:
   `gpg -d --pinentry-mode loopback --passphrase-file <pass> $S/secrets-$T.tar.gpg |
   sudo tar -xpf - -C /`, or re-create the files the manifest lists (`config.secret_files`)
   from the vault with the listed modes.
4. Postgres schema: `createdb plx_new && pg_restore --no-owner -d plx_new $S/plx-$T.dump`,
   point `PLX_PG_DSN` at it, `python3 -m operating.pg status`, and let the ontology load and
   `plx-search-follow` re-fill the data from the served projection; a full-data dump
   (`PLX_BACKUP_PG_SCHEMA_ONLY=`) restores directly. Then, as a superuser, re-make what
   `pg_dump` does not carry: migration 0051's text[] operators sit in the builtin GIN
   `array_ops` family, which a dump leaves out (the `plx_ops` schema, functions and operators it does
   carry). Run its last statement, `ALTER OPERATOR FAMILY pg_catalog.array_ops USING gin ADD
   OPERATOR 1 plx_ops.&& (text[], text[]), OPERATOR 2 plx_ops.@> (text[], text[]);`, with
   `psql -d plx_new` (the ledger already records 0051); without it every `@>`/`&&` filter on a guarded view's array
   column is slow (same rows).
5. Start the services again; `systemctl status 'plx-*'`.

## Restic recovery without S3

The active `plx-offbox-restic` and `plx-offbox-restore-test` services use
`offbox_restic.py`. The older whole-file procedure below applies only to its
own repository format.

1. Recover on a separate, trusted machine with fresh private storage. Use the
   configured data repository over SFTP and obtain its restic password from
   independent escrow. Keep it off the data host. Check that the separate
   secrets-archive passphrase and any keys required for sealed pieces are also
   recoverable. Stop if either host's identity or recovery material is uncertain.
2. Inspect the repository's snapshots for `plx-box`. Select a complete snapshot
   by full ID and confirm its single PG date tag. Exclude pending and incomplete
   attempts. A green `restore-status.json` records the exact ID sampled, when
   available. Several retries can share a date. A seeding result only reports
   repository growth.
3. Check repository integrity, then restore that full ID into an empty private
   directory. Keep both the dated daily set and its accompanying capture tree
   together. Check all declared file hashes and lengths against the two restored
   manifests before extraction. Verify the separate encrypted archive opens,
   test the restored databases and capture archives in isolation, and confirm
   the schema-only sources can be rebuilt before cutover. The daily procedure
   above covers the local artifacts after recovery.
4. The scheduled restore checks a share of packs and a file sample. It always
   checks the digest of a declared encrypted secrets archive. It does not prove
   the inner passphrase works, or that a complete rebuild succeeded.

One copy run carries one pinned set until restic publishes it complete (`held.json` records
it); it stops early only when restic reports no input progress for 2 h, or at a 4-day
backstop. A stop interrupts restic with SIGINT, on which restic 0.16 removes its repository
lock (on SIGTERM it dies holding it). The restore test is not ordered after the copy and runs
beside a long one: it removes only stale locks (`restic unlock`), checks with `--no-lock`,
and holds the box's maintenance lock, which the copy's publish and prune wait on.

Retention keeps the newest `PLX_OFFBOX_KEEP` (7) complete snapshots of the host over all
input paths, plus the snapshot the last green restore test read (`offbox_restic.retain`,
forgotten by ID; a listing it cannot read forgets nothing). Until 12-19 restic's own
`--keep-last` grouped by host and paths, and every night's dated file names made a new
group, so no night was ever forgotten (449 GB on sb4ec by 12-18).

## Legacy whole-file off-box copy (15 Nov 2026)

`offbox_copy.py` (units `plx-offbox-copy`, daily 6:45 AM ET, and `plx-offbox-restore-test`,
daily 12:30 PM ET) copies the newest healthy nightly set and the capture backup to the DGX
Spark sb4ec (`PLX_OFFBOX_HOSTS`, sb4ec only), over the tailnet ssh. Each file
is encrypted on this box (gpg AES256, key `~/.config/plx/offbox.key`, 0600, made once with
`offbox_copy.py init-key`, never printed; its one escrow copy is described below), sent with `rsync --checksum` into
`~/plx-offbox` (0700, ours, files 0600) and kept only after the Spark's sha256 matches.
Objects are content-addressed, so an unchanged piece is sent once; the newest 7 records are
kept. Green only when the sources are whole and every object of the record matched on the
Spark in that run; otherwise the unit fails (exit 3 incomplete, 1 failed) and the plx-
OnFailure alarm fires. Status: `~/.local/state/plx-offbox/{status,restore-status}.json`.

Data host and key never on one machine (review 459af42e5c): s7d3d holds the key's escrow
copy, so it is never a data host. A host listed in both `PLX_OFFBOX_HOSTS` and
`PLX_OFFBOX_ESCROW_HOSTS` (s7d3d) is refused before any connection, and a run fails before
any upload when a configured data host holds `~/.config/plx/offbox.key`. The host of the
first copy is kept; when it is unreachable the run FAILS (exit 1, the alarm) and never moves
the copy to another Spark.

Speed: one ssh stream over the userspace tailnet carries ~0.7 MB/s (a per-flow limit, not
the CPU or the cipher), so batches go out on 8 separate ssh connections (~5.4 MB/s measured
15 Nov; `PLX_OFFBOX_STREAMS`, at most 12: 16 made the jump host's sshd drop connections). The
Postgres set goes first, and a newer healthy set that lands during a long run goes to the
head of the queue and replaces the older set in that run's record. `PLX_OFFBOX_BWLIMIT_KBPS`
(unit: 4096 KiB/s over all streams, split per stream) caps the upload, so a reseed after a
Spark reset does not starve the embedding and test traffic; it takes about 4-5 h for ~59 GB.
Partial uploads an interrupted run leaves in `incoming/` are removed after 12 h
(`PLX_OFFBOX_INCOMING_MAX_HOURS`). The restore test tries the newest record first, then each
older kept record until one passes, and reports the newest, the one that passed and every
one tried; a corrupt record fails it even when an older one passes.

Known limits: a capture list file (`lists/*.gz`) is copied only when the frozen capture
manifest names its digest (the piece's `listing`) and the bytes read match it; a list with no
digest (an adopted piece) is left out and counted in `capture.lists_unverifiable` (the
capture backup re-reads the archive without it). The secrets tarball and the nightly
manifest carry no digest of their own; they are encrypted as read. The Spark sees ciphertext
sizes and record timestamps, never names or contents.

Key escrow (owner, 15 Nov 2026): the data is on sb4ec and the second copy of the key is on
the OTHER Spark, `s7d3d:~/.config/plx/offbox.key` (directory 0700, file 0600, our user), so
losing one machine (this box or either Spark) leaves the data readable, while neither Spark
holds both the data and the key. It was copied over ssh stdin and checked by comparing sha256
on both ends; the key is never printed. Check it (prints only MATCH or DIFFERENT):

    F=/data/plx-state/ts-petra/ssh_config
    [ "$(sha256sum < ~/.config/plx/offbox.key)" = "$(ssh -F $F s7d3d 'sha256sum < ~/.config/plx/offbox.key')" ] && echo MATCH || echo DIFFERENT

Open risk (decision for the owner and Vince): an admin with root on both Sparks, or one
account that reaches both, could take the key from s7d3d and the ciphertext from sb4ec and
read every backup, including excluded people's capture. The code only keeps the two on
different machines; it cannot stop a person who controls both. Mitigation: move the key's
second copy off the Sparks (the owner's password vault or another machine neither Spark
admin controls), then remove it from s7d3d. There is no S3, so an off-Spark escrow needs a
place Vince provides: on the Vince list.

The backup secrets passphrase (`~/.config/plx/backup-secrets.pass`, the only passphrase of
the nightly `secrets-<stamp>.tar.gpg`) is escrowed the same way: a second copy at
`s7d3d:~/.config/plx/backup-secrets.pass` (0600, ours; copied over ssh stdin on 15 Nov 2026
and checked by sha256, never printed), never on sb4ec. Check it the same way:

    [ "$(sha256sum < ~/.config/plx/backup-secrets.pass)" = "$(ssh -F $F s7d3d 'sha256sum < ~/.config/plx/backup-secrets.pass')" ] && echo MATCH || echo DIFFERENT

The daily restore test proves recovery without this box: besides the sampled objects it
checks on s7d3d (`PLX_OFFBOX_ESCROW_HOSTS`) that the escrowed key matches this box's key and
both escrowed files are ours, 0600, in a 0700 directory, and it opens the record's secrets
archive with the ESCROWED passphrase (read over ssh into a 0600 file in its private work
directory, deleted after). A missing, unsafe, different or non-opening escrow copy, or an
unreachable s7d3d, fails the test (alarm). A new passphrase must be escrowed the same day.

The owner may keep a third copy of both in his vault. A new key (`init-key` again) makes the old
Spark copy unreadable with the new key: escrow the new key the same way the same day.

Recovery after losing this box: on a new box (or on s7d3d itself) take the key from s7d3d
(`install -m 600` it to `~/.config/plx/offbox.key`, or point `PLX_OFFBOX_KEY` at it) and the
secrets passphrase (`install -m 600` it to `~/.config/plx/backup-secrets.pass`), set
`PLX_OFFBOX_HOSTS=sb4ec` and run `offbox_copy.py restore-test` to prove the newest record
decrypts. Then `rsync` the record (`copies/<stamp>.json.gpg`) and every object it names from
`sb4ec:~/plx-offbox/` back, `gpg -d --batch --pinentry-mode loopback --passphrase-file <key>`
each, check each plaintext sha256 against the record, and put each file at its `rel` path
(`daily/...` under /data/backups, `capture/...` under /data2/backups/plx-capture); then the
restores above (Postgres first). The secrets archive opens with the escrowed passphrase:
`gpg -d --batch --pinentry-mode loopback --passphrase-file ~/.config/plx/backup-secrets.pass
daily/secrets-<stamp>.tar.gpg | tar -x -C <restore dir>`. Without this box's ssh_config, reach sb4ec through s7d3d
(`ssh -J <user>@<s7d3d> <user>@192.168.100.11`; the tailnet refuses ssh straight to sb4ec).

## Root-only /etc/plx files (all of /etc/plx, by rule)

Some stay 0600 root (plx-mint-link refuses a looser mode), and /etc/plx/bak is 0700 root.
`plx-backup.service` runs `root_secrets.sh` as `ExecStartPre=+` (root). Its settings (archive
directory, backup user, passphrase file) come only from the root-owned
`/etc/plx/backup-root.conf` (0600 root, keys `ROOT_SECRETS_DIR`, `ROOT_SECRETS_OWNER`,
`ROOT_SECRETS_PASSPHRASE_FILE`), never from the backup user's environment. Since 11-18 it
carries EVERY regular file under /etc/plx (sub-directories included, symlinks never followed),
not a named list: a new root-only file (11-18: ai-account-old.env, exit 7) is carried the
night it appears. The script pipes a tar of them into gpg
(AES256, the secrets passphrase), writes it in a fresh root-made directory under /run, chowns
it and renames it to `/run/plx-backup/root-secrets.tar.gpg` (+ `.list`: each file, then each
sub-directory with a trailing slash); the backup user
carries it. It is encrypted at rest in the set, but the backup user also holds the passphrase, so this is no secrecy boundary against that user, only against reading the files in /etc/plx. `plx_backup.py` nests that archive inside
`secrets-<stamp>.tar.gpg` and records the staged paths as `config.root_staged` in the
manifest. A file the run cannot read (or a directory it cannot list, `<dir>/`) and the root
step did not stage (no conf, no passphrase, stale or foreign-owned archive, a hand run outside
systemd) is always `restore_files_missing`, named on stderr, and the run exits 7; the alarm
`backup_set_partial` names it within 5 minutes even after a `reset-failed`. The restore test decrypts the nested archive and
fails unless every staged file is present and non-empty. No file mode changes.

## Alarms: no night missed silently (11-18)

`operating.ops_alarms` (every 5 minutes) pages, critical and never paused (a rebuild window
that stops the timers still pages), with the reason:

- `backup` / `restore_test`: the nightly set or its restore test is older than 26 h / 30 h or
  failed;
- `backup_set_partial`: the newest set left restore-needed files out (named), or a dump or
  state problem;
- `backup_capture`: the capture backup's last run did not exit 0 (`last-run.json`: refused,
  skipped pieces, an error), its manifest lists skipped pieces, or any piece was not confirmed
  current within 26 h (every store backed up in the last 26 h);
- `backup_offbox`: the off-box copy is not green or older than 26 h.

## Capture backup disk (11-18)

The capture backup streams each SQLite store's snapshot through zstd straight into the copy
on the root disk; nothing is staged on /data but the store's committed WAL pages (MBs) and
the mail blob pack's row keys (~0.3 GB). It
needs, per store, the compressed size free on the root disk above its 10 GB floor (the mail
store: ~2.9 GB), while the held copy stays until the new one is renamed over it; a store
whose snapshot is byte-identical to the held copy (the 6.5 GB blob pack, unchanged for days)
is confirmed current without a new copy when the root disk has no room for one. The restore
test unpacks a store into /data only when /data keeps 20 GB free beside it; otherwise it
checks the unpacked bytes against the digest of the snapshot that passed integrity_check.

## Physical backup: base backups and the WAL archive on sb4ec (1 Dec 2026)

The nightly set above holds only part of Postgres (the large schemas as DDL). The whole
database is kept as a **physical backup** on the Spark sb4ec, in `~/plx-backup`:

- `base-<YYYYmmddTHHMMZ>/base.tar.zst`: a base backup (a full copy) of the hot standby on
  s7d3d, with its log `base-<ts>.log` (`done`, `start_wal`, `verified`, `restore_ok`, ...);
- `wal-1122/`: every WAL segment since 22 Nov, written by `plx-wal-archive.service` (an sb4ec
  user unit, `pg_receivewal` on the box's slot `plx_sb4ec_archive`).

A base plus every WAL segment after its start restores the database up to the newest segment.

### Why it broke (found 1 Dec 2026)

Nothing was automatic. The three 22 Nov bases were taken by hand; no timer ever took another,
and nothing removed old WAL, so `wal-1122` grew to 776 GB (~90-160 GB a day) and sb4ec's disk
reached 96%. The full disk then also failed the off-box copy (`plx-offbox-copy`: "spark_space
sb4ec", it keeps a 200 GB floor there). `box-daily` was a hand copy of the nightly sets (last
on 24 Nov); its job is done automatically by the off-box copy (`~/plx-offbox`, encrypted,
checked, alarmed), so `box-daily` is no longer written. Nothing paged on any of it.

### What runs by itself now

| Unit (box, system) | When | What |
|---|---|---|
| `plx-physical-guard.timer` | hourly | reads sb4ec, s7d3d and this box; prunes by the policy; writes the status the alarms read |
| `plx-physical-backup.timer` | daily 11:30 PM ET | when a base is due: takes it, checks it, prunes, restore-tests it; otherwise only the guard |

The code is `deploy/backup/physical_backup.py` (box side) and `deploy/backup/spark/phys_remote.py`
(sent to sb4ec over ssh on each run: nothing to install there). The base itself is
`deploy/backup/spark/standby_base.sh`, sent to s7d3d the same way.

**Retention policy:**
1. A base counts once its transfer finished and its check passed: every file in the tar
   matches the backup manifest's SHA256, and the WAL from its start to the newest segment is
   all there and readable. A passed restore test also counts.
2. Keep the newest 2 bases that count (`PLX_PHYS_KEEP`). Remove older ones, bases whose check
   failed, unfinished bases older than 24 h, and unchecked bases older than the newest good one.
   A base whose restore test failed is kept (and paged) until a newer base counts. With no
   good base, nothing but dead bases is removed.
3. Remove WAL older than the oldest kept base's start (the same rule as `pg_archivecleanup`).
   This happens only after a newer base has passed its check, and only when the archive holds
   one timeline.
4. Disk: if sb4ec would stay over 85% used (`host_disk_used_pct` in `operating/ops_health.py`,
   counting room for the next base or restore test), the older kept base and its WAL go. The
   newest one is never removed this way. If the disk is still over 85%, a new base is taken
   early (at most one a day), because it frees the WAL before it.
5. A new base is due every 7 days (`physical_base_days`), or when none counts.

At about 100-160 GB of WAL a day and ~2 TB of other data on sb4ec, the 85% bound usually
leaves one base plus its WAL, not two. Keeping two needs about 1 TB more room on sb4ec.

Each deletion goes to `~/.local/state/plx-physbackup/deletions.jsonl` (path, bytes, why,
Eastern time), and the status goes to `status.json` beside it. Before deleting, sb4ec checks
the plan again: it refuses a WAL cut past a kept base's start and refuses to keep a base it
does not see as checked.

**Source:** the base is read from the s7d3d standby. It is never read from the box: that took
~8 h over the tunnel. `pg_basebackup` runs with client-side zstd at nice 19 / ionice idle,
`--max-rate=150M`, and streams straight into sb4ec's forced command (`receive_base.sh`), so no
copy lands on s7d3d. Before it starts, the cycle waits up to 6 h while s7d3d's 5-minute load is
above its core count, or while the lock in `PLX_PHYS_SOURCE_LOCK` is held. If neither clears,
it gives up for the day and the age alarm takes over.

### Alarms (owner-only mail, through `operating.ops_alarms`, every 5 minutes, never paused)

- `backup_physical`: the guard has not reported for 26 h or reports a problem (no good base,
  a WAL gap, a refused prune, disk over the bound after pruning); the WAL receiver is not
  active; the newest WAL is older than 26 h; the newest good base is older than 7 days + 26 h;
  or the last cycle failed.
- `backup_physical_restore`: the last restore test failed, had no room, or could not run; or
  the newest good base has no passed restore test 26 h after it was taken.
- `disk_used:<host>:<mount>`: any disk of the box, sb4ec or s7d3d over 85% used, or a Spark
  whose disks were not read for 3 h.

### Install (as for the other units)

    python3 $PLX_RELEASES/current/deploy/render.py --out /tmp/plx-units
    sudo install -m 644 /tmp/plx-units/plx-physical-{guard,backup}.{service,timer} /etc/systemd/system/
    sudo systemctl daemon-reload
    sudo systemctl enable --now plx-physical-guard.timer plx-physical-backup.timer

Optional settings in `~/.config/plx/backup.env`: `PLX_PHYS_KEEP` (2), `PLX_PHYS_WAL_DIRS`
(`plx-backup/wal-1122`), `PLX_PHYS_SOURCE_LOCK` (a flock file shared with other heavy Spark
jobs), `PLX_PHYS_SOURCE_WAIT_MIN` (360). sb4ec needs `~/.ssh/authorized_keys` to carry
s7d3d's push key with `command="~/plx-backup/tools/receive_base.sh"` (installed 22 Nov;
update that file from `deploy/backup/spark/receive_base.sh`).

### By hand

    cd $PLX_RELEASES/current
    python3 deploy/backup/physical_backup.py plan            # what the policy would delete, nothing deleted
    python3 deploy/backup/physical_backup.py guard           # prune by policy now
    python3 deploy/backup/physical_backup.py cycle --force   # a new base now (add --keep 1 to keep only it)
    python3 deploy/backup/physical_backup.py status

### Restore from it

Do it on sb4ec, or any machine with ~1.1x the database size free. Run `BASE=base-<ts>
WAL_DIR=plx-backup/wal-1122 KEEP=1 RESTORE_DIR=plx-restore deploy/backup/physical_restore_test.sh`
from the box. It unpacks the base into `~/plx-restore/pg` on sb4ec, replays the WAL to the
newest segment, promotes the copy, and leaves it running on a socket in `~/plx-restore/run`
(port 55700). From there, `pg_dump` it or copy the directory to the new server.

## Made-file stores (12-15)

Everything people and Ask make is in the set: `plx_backup.py MADE_STORES` (`instruct`: files Ask
wrote and the uploads; `ask_docs`: living docs; `assist-docs`; `shared-items`: shared items,
co-editing updates, comments, versions), every file of each, SQLite stores by the online backup
API. The API keeps `instruct` and `ask_docs` 0700/0600 to its own user, so the unit's second
root step `stage_private_state.sh` copies those two (fixed names, never following a link) into
`/run/plx-backup/private-state` for the run, owned by the backup user (settings from
`/etc/plx/backup-root.conf`; `ROOT_STATE_DIR` defaults to /data/plx-state). A store the run
still cannot read is `state_unreadable:<store>` and the run exits 3. The manifest's
`made_stores` holds each store's file count; the restore test fails a set whose restored
store has another count (`made_store_count`). Restore: extract `state-<stamp>.tar.gz` into the
state dir as the API user (`plx-workbench`), then `chmod -R go-rwx` `instruct` and `ask_docs`.
