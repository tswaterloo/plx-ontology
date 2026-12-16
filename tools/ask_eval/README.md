# Ask accuracy harness (tools/ask_eval)

Runs a question set through the Ask of any commit on a Spark, as the owner eval reader, with the live API's
Ask settings, then grades the answers. Code lives here; data, keys and answers never do.

Moved here 12-14 from `/data/scratch/ask-eval-v2` after a cleanup deleted the scratch pieces its runners
needed (`hard20-1203r5`, `scoreboard`, `ask4-1123`). Nothing a recurring run needs lives in `/data/scratch`:
the stage a run works in is a fresh copy made at its start.

## Run

```bash
tools/ask_eval/run.sh <sha> --set hard20 --k 3                      # live settings, reasoned judge
tools/ask_eval/run.sh <sha> --set hard20 --k 3 --effort medium      # one setting changed for this run only
tools/ask_eval/run.sh <sha> --set ross21 --judge none               # answers only, a person grades them
python3 tools/ask_eval/compare.py A/grade/rg.json B/grade/rg.json   # differs beyond run-to-run noise?
python3 tools/ask_eval/cost_time.py <run dir> --per                 # seconds, cost, tokens per question
EVAL_PSQL_MODE=box python3 tools/ask_eval/check_keys.py hard20      # key queries still work (counts only)
```

Options: `--ids a,b` (a subset), `--host` / `--judge-host` (s7d3d default; the judge needs psql), `--model`,
`--judge strict` (the v2 rubric judge), `--tag`. `CONC` Ask sessions at once (default 3), `JUDGE_CONC` (3).
The commit must be known to this repo (fetched). A run prints the score, then seconds, cost and output tokens
per question, then its run dir. Exit 1 means a run lost answers or the judge failed, and no score is printed.

## How it matches live

`live_env.py` reads what the running `plx-api` unit was started with, the way systemd builds it
(`Environment=`, then each `EnvironmentFile=` in order, then `UnsetEnvironment=`), plus `--ask-workers` and
`--host-config` from the running process. Every live `PLX_*` setting is classified in `live_settings.json`:
`carry` (exported to the bench), `bench` (the bench supplies its own), `off` (never carried: writes, sends,
pages, autopilot, secrets). The run fails (exit 4) on an unclassified live setting, a carried setting in a
file it cannot read, an env file changed since the API started, or the bench host config differing from
live's. Files only root can read are compared to the owner's copies by digest (`sudo -n sha256sum`) or listed
by NAME only (`sudo -n grep`); no value of a secret is read into the harness or printed.

## Pieces

| file | what |
|---|---|
| `run.sh` | stages code + data, K runs, judge, score, cost; moves results to the data dir |
| `run_set.sh` | one run on a Spark through `deploy/spark/spark_run.sh` (owner ticket, in-process API) |
| `bench.py` | asks each item (one question, with attachments, or a conversation of turns) |
| `hook/sitecustomize.py` | bench-only: own upload folder, session traces (`traces/`, with `--effort` seen), no whole facts read |
| `bin/claude` | the Workbench's own Claude CLI and login, as the live API runs it |
| `mint_owner.sh` | the owner eval reader's ticket for one run (mode 600, removed after the run) |
| `live_env.py`, `live_settings.json` | the live settings, or a refusal |
| `judge/` | `judge_reasoned.py` (Opus analyst with read-only SQL), `judge_v2.py` (rubric judge, re-keyed checklist) |
| `score.py`, `compare.py` | mean with spread over K runs; paired sign-flip test between two gradings |

## Rules

- Quote a score only as a mean of at least 3 runs. A change counts when `compare.py` says so.
- `private45` is owner-only: never print its questions, names or answers. It is a regression set now.
- The bench passes a conversation's history itself (last 12 turns, 4,000 characters a turn), as the 12-03 to
  12-11 benches did; a live conversation's history is the app's.
- `PLX_ASK_SHELL_DIR` (plx.shell's sandbox) is a box socket; a Spark run has plx.shell only where the Spark
  can make the sandbox. Check `traces/` when an item depends on the shell.
- Runs go on the Sparks, never the box. Runs read each Spark's standby, never the box's Postgres.

The judge sees model-masked text (`operating.card_text.run_model`): card, SIN and bank-account-like numbers are masked before grading, so a verdict never rests on those digits.
