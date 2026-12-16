# Warm-then-switch API restarts (ARCH-T6)

`plx-release restart` (and `deploy_compat.sh`, `plx-release deploy`) never routes readers to a
cold API, and never reloads Caddy to do it.

Caddy sends `/api/*` to 127.0.0.1:8780 and, when that takes no connection, to the standby
plx-api@standby on `unix//run/plx-api-standby/api.sock` (`lb_policy first`); a refused
connection goes to the other (nothing was sent, so any request may go again) and the
refusing one is passed over for 2 s (deploy/Caddyfile). The standby serves only on that
socket, in the unit's RuntimeDirectory (owned by the API's user, 0711, removed when it stops),
so no dev or mock API anyone starts on a TCP port or elsewhere can ever be sent a reader; and
`serve --unix-socket` refuses `--mock`, `--dev-employee-oid` and `--dev-fixture-principal`.
At rest only plx-api.service listens, on 8780. A restart:

1. mirrors plx-api.service's drop-ins into `/etc/systemd/system/plx-api@.service.d/` (symlinks,
   plus `zzzz-slot.conf`: plx-api.service's own ExecStart with `--unix-socket`, and
   `RuntimeDirectoryMode=0711`) and checks that every
   setting deciding what the API may read, write and run is the same for plx-api and
   plx-api@standby (user, environment, sandbox, capabilities, weights, ExecStart but the port),
   and that the standby's socket directory lets others search it (o+x). systemd keeps ONE
   RuntimeDirectoryMode for all of a unit's runtime directories: from 12-08 to 12-15 the mirrored
   `zzzz-ask-shell.conf` (its `plx-ask-shell` directory, 0700) made `/run/plx-api-standby` 0700,
   so neither Caddy nor this probe (other users) reached `api.sock`, the standby (ready in about
   a minute) looked unready for the whole wait and every warm switch rolled back. The slot's
   drop-in sorts last and sets 0711 (each Ask workspace's own directory is 0700); a standby
   that never answers is said with what the probe got (`never answered /api/health: ...`);
2. checks the host has memory for a second API (MemAvailable minus the serving API's
   anonymous memory >= 2 GiB), that role `plx_api` has room for a second API's Postgres
   sessions (in use + the API's own + 8 <= its connection limit) and that the running Caddy
   sends to the standby's socket (its admin socket, read as the caddy user);
3. writes `/run/plx-api/hold-plx-api-standby` and starts plx-api@standby on current: an API
   started while its hold file (under 15 min old) exists starts its warm-up at once and opens
   its socket or port only once ready, at most 180 s (the Today and main screens of the
   readers active in the last 30 min read and kept on disk under the new code version, cut at
   25 s; everyone else, the directory too, is read after, while it serves;
   operator_api/server.py, operator_api/warm_process.py). A read-ahead reads pages only: no
   Ask session (a Claude Code process and its tool host) is made ready by the API's own
   warm-up requests, in the warm-up process or on the standby at all; the serving API makes
   one when a reader opens a page (`simple_ask.ready_sessions_off`). plx-release waits for its
   `/api/health` and `/api/ready` (at most 240 s, past the 180 s hold; below 1 GiB available
   it stops it);
4. restarts plx-api.service held the same way (`/run/plx-api/hold-8780`). SIGTERM makes the
   API close 8780, so Caddy sends the next request to the standby, and drain: the requests
   and every Ask answer under way run to their end, at most `PLX_API_DRAIN_SECONDS` (1800 s),
   then it exits (12-15 3:35 PM ET the old 180 s drain cut two answers). A reader the switch
   sends to the other API still reads the answer: the run's owner appends every frame it sends
   to a journal beside the run's mark (`<state>/ask-runs/`), and the other API follows it for
   a reattach, the thread read and the chats list; a Stop or an answer to the run's question
   asked there is handed to the owner through a file beside the mark
   (operator_api/ask_runs.py). The finished answer is kept in the work log, which every API
   reads. The stop waits only while something still runs and says so ("plx-api stops: ...");
   the hold file's age limit counts the drain. The new plx-api opens 8780 once warm and Caddy
   sends to it again. Both units have `Environment=PLX_API_DRAIN_SECONDS=1800`,
   `TimeoutStopSec=1830` (the drain + 20 s worker joins + margin) and KillMode=mixed;
5. waits 3 s (Caddy's 2 s pass-over) and stops plx-api@standby the same graceful way, without
   waiting for it: it drains the answers it took while 8780 serves their readers (the next
   switch's start of the standby waits for that stop).

Hold files are removed after each start, on an interrupted run (a trap), and at the start of
the next switch. Two APIs share the state directory for the switch: the work log, feedback,
replay guard and action journals are cross-process safe, and the known readers' file is
written under a file lock.

A rollback never waits on a drain: `plx-release rollback` (and the self-rollback) leaves a mark
that makes the restart loading the old release cut the drain of each API it stops (the bad
plx-api, and the standby still draining from the switch): SIGUSR1 to the API's main process only
(`systemctl kill --kill-whom=main`, never its Ask helpers). An API stopping ends its drain at
once; one still serving drains nothing at its stop. A failed switch cuts the drain of the API it
stops too. The answers still running on the release taken off end "restart": their readers are
told and they show as interrupted. A rollback beats an answer. (An API sent the cut whose stop
then never comes drains nothing at a later stop either; it says so in its log.)

Drain bound (12-15): Ask answers have no run limit; 1800 s is every read's own ceiling
(`operating.runaway.RUNAWAY_SECONDS`). Of the 1,018 Asks kept 11-15..12-15, 1,016 took less
(p90 255 s, p99 793 s). An answer still running at the bound ends "restart", said to its reader
and kept as interrupted, as before. Install (once, with sudo; the drain applies to an API
started after it, so from the second switch on):

```
R=<a checkout or release of this change>
python3 $R/deploy/render.py --out /tmp/plx-units
sudo install -m 644 /tmp/plx-units/plx-api.service.d/zz-stop.conf /etc/systemd/system/plx-api.service.d/
sudo systemctl daemon-reload
systemctl show -p TimeoutStopUSec plx-api plx-api@standby    # 30min 30s for both
```

Undo: install the previous zz-stop.conf (TimeoutStopSec=210, no drain line) and daemon-reload.

Edge cases left: a POST that Caddy sends on a pooled keep-alive connection at the instant the
old API closes it gets a 502 (never sent twice: Caddy retries only GETs after a connection was
made); one transport error on 8780 (a 120 s response timeout) makes Caddy pass it over for 2 s,
so requests in those 2 s wait for it.

`restart` and `slots` always run the serving release's own copy of `plx-release`: a copy
anywhere else (the repository checkout on PATH, the release a deploy started from) hands
them to `current/deploy/release/plx-release` (sealed) once. 11-22: a checkout from before
the restart guard asked for a direct `systemctl restart plx-api`, which the host refuses.

plx-api.service is the serving unit again at the end, so every script that starts, stops or
reads plx-api and 127.0.0.1:8780 works as before. A standby that is not ready is stopped and
the old API keeps serving (exit 1: deploy_compat.sh rolls back). If step 1 or 2 fails, the API
restarts in place as before and the reason is printed ("warm switch off: ...") and logged in
history.log. `plx-release slots` shows both units and whether the switch is on, writing
nothing; `plx-release slots sync` writes the mirror.

A restart reloads Caddy only when the release's Caddyfile differs from the previous one's: a
reload drops requests under way (measured on this host: 6-12 failed requests in 30 reloads of
an unchanged config at ~350 requests/s). `/api/ready` is answered 404 by Caddy: the probe is
for loopback only.

## Host install (once, with sudo)

Before the release with this change is deployed (the standby upstream is new in the
Caddyfile; nothing listens there until a deploy starts it, so the reload changes nothing
for readers):

```
R=<a checkout or release of this change>
python3 $R/deploy/render.py --out /tmp/plx-units
sudo install -m 644 /tmp/plx-units/plx-api@.service /etc/systemd/system/plx-api@.service
sudo install -m 644 /tmp/plx-units/plx-api.service.d/zz-stop.conf /etc/systemd/system/plx-api.service.d/
sudo systemctl daemon-reload
$R/deploy/release/plx-release slots sync     # writes plx-api@.service.d, prints the state
```

Then deploy the release as usual: its first `plx-release restart` reloads Caddy (the Caddyfile
changed), and from the next restart on the API switches warm. To switch warm on the first one
too, deploy with `PLX_DEPLOY_NO_RESTART=1`, `sudo systemctl reload plx-caddy`, then
`plx-release restart`.

Undo: `sudo rm -r /etc/systemd/system/plx-api@.service /etc/systemd/system/plx-api@.service.d
/etc/systemd/system/plx-api.service.d/zz-stop.conf /run/plx-api && sudo systemctl daemon-reload`
(the next restart is in place again: "plx-api@.service is not installed"). The Caddyfile's
standby upstream is harmless with nothing on its socket.

## No direct restart (restart guard, 11-22)

A direct `sudo systemctl restart plx-api` (a settings change, a fix) bypassed all of the above
and served cold: Home 33 s, Insights 32-56 s with 504s (11-22 11:30 AM ET). plx-api.service
now refuses a direct restart or stop (`RefuseManualStop=yes`): `systemctl` answers
"Operation refused, unit plx-api.service may be requested by dependency only". It is
restarted or stopped only through `plx-api-cycle.target` (`PartOf=`), which plx-release
uses (`api_restart`, `api_stop`) inside the warm switch; so a settings change is
`plx-release restart`. Starting it stays manual (`systemctl start plx-api`), a crash still
restarts it by itself, and the standby (plx-api@standby) is not guarded (plx-release stops it).
A host without the guard (plx-api.service without `RefuseManualStop`) restarts it directly, as
before. Install (once, with sudo):

```
R=<a checkout or release of this change>
python3 $R/deploy/render.py --out /tmp/plx-units
sudo install -m 644 /tmp/plx-units/plx-api.service /tmp/plx-units/plx-api-cycle.target /etc/systemd/system/
sudo systemctl daemon-reload
systemctl show -p RefuseManualStop,PartOf plx-api    # yes, plx-api-cycle.target
```

Undo: remove the two lines (`PartOf=`, `RefuseManualStop=`) from
/etc/systemd/system/plx-api.service and `sudo systemctl daemon-reload`. A stop for
maintenance: `sudo systemctl stop plx-api-cycle.target` (stops the API with it).
