# 3-Node Load Distribution Architecture (VM + s7d3d + sb4ec)

This document defines the workload roles, resource budgets, timer stagger plan, and unified-memory
protections across the three PLX hosts. Every policy here is enforced in git under
`deploy/systemd/`, `deploy/backup/`, `deploy/spark/`, `deploy/ops/`, and `deploy/user/` and
verified by `tests/test_deploy_release.py` and `tests/test_load_distribution.py`.

## 1. Host Capacities and Roles

| Host | Hardware | Primary Role | Hard Guardrails |
|---|---|---|---|
| **VM (primary box)** | 16 vCPU, 61 GiB RAM, 15 GiB swap, 870 GB `/data` NVMe + 984 GB `/data2` NVMe | Interactive serving (`plx-api`, `plx-app`, `plx-caddy`), primary PostgreSQL 17 (`shared_buffers=12GB`, `max_connections=200`), continuous capture (`plx-ingest`), authoritative small writes & apply steps, job queue (`plx-jobq-worker`) | Serving tier (`plx-api`, `plx-app`, `plx-caddy`, interactive PG) runs at `Nice=0`, `CPUWeight=1000..10000`, `IOWeight=1000..10000`. All heavy background services run at `Nice=5..19`, `IOSchedulingClass=best-effort` (or `idle`), `CPUWeight=10..50`, `IOWeight=20..50`, bounded `MemoryHigh`/`MemoryMax`/`MemorySwapMax`. Background Postgres backends are reniced to `10` by `plx-pg-priority.service`. |
| **Spark 1 (`s7d3d`)** | 20 ARM64 cores, 121 GiB unified GPU+CPU RAM (NVIDIA GB10), 15 GiB swap, 3.7 TB NVMe (~1.1 TB free) | **Primary heavy compute & GPU node**: `bge-m3` embeddings (`plx-search-follow`), incremental proactive folds (`plx-proactive-inc`), nightly Assist scoreboard (`plx-assist-nightly`), nightly question-bank truth refresh (`plx-qbank-refresh`), weekly source-precedence measurement (`plx-precedence-measure`), resident plan/history even shards, Python test suite shard 1/2, local coder LLM (`local-coder.service`), hot standby PG | `spark_run.sh` and `spark_test.sh` hold a **20 GB** unified-RAM reserve (`SPARK_MEM_RESERVE_GB=20`), set `MemoryHigh=85%`, `MemoryMax=min(avail-20G, SPARK_MEM_CAP_GB)`, `MemorySwapMax=512M`, and `oom_score_adj=800` so transient runs always yield before the hot standby PG (`plx-spark-standby.service`, `MemoryHigh=26G`, `MemoryMax=32G`, `CPUWeight=200`) or GPU LLM. |
| **Spark 2 (`sb4ec`)** | 20 ARM64 cores, 121 GiB unified GPU+CPU RAM (NVIDIA GB10), 15 GiB swap, 3.7 TB NVMe (~554 GB free) | **Hot standby PG + off-box WAL archive + secondary compute**: `plx-wal-archive.service` (`pg_receivewal`), `oldmail-store.service` (`MemoryHigh=12G`, `MemoryMax=16G`), 4-hourly whole-store proactive rules (`plx-proactive-whole`), 5-min comms text tsvector scan (`plx-comm-text`), 15-min own-issued doc judging (`plx-own-issued`), resident plan/history odd shards, Next.js app CI (`spark_test.sh --app`), Python test suite shard 2/2, local driver LLM (`local-driver.service`) | Stricter **24 GB** unified-RAM reserve (`SPARK_MEM_RESERVE_GB=24`) to protect unified GPU LLM + hot standby PG + WAL archive + `oldmail-store`. Every job carries an explicit `SPARK_MEM_CAP_GB` ceiling (`6..20G`), `MemoryHigh=85%`, `MemorySwapMax=512M`, and `oom_score_adj=800`. Standby `postgresql.conf` enforces `idle_in_transaction_session_timeout = '15min'` so idle sessions cannot pin gigabytes of RAM. |

## 2. VM Priority Tiers and Memory Budget (61 GiB RAM)

| Tier | Units | Nice | CPUWeight | IOWeight / Class | MemoryHigh / MemoryMax / SwapMax |
|---|---|---:|---:|---|---|
| **Tier 0 — Interactive Serving** | `postgresql@17-main`, `plx-api`, `plx-app`, `plx-caddy` | `0` | `1000–10000` | `1000–10000` | PG `12G` shared_buffers; `plx-api` `MemoryMax=20G`; `plx-app` `MemoryMax=4G` |
| **Tier 1 — Fast Serving / Ingest** | `plx-ingest`, `plx-autopilot-fast-serve`, `plx-assist-readings-fresh`, `plx-alerts`, `plx-business-views` | `0–5` | `50–100` (unthrottled for builds/alerts) | `best-effort` (prio 5) | `plx-business-views` `10G/12G`; `plx-autopilot-fast-serve` `4G/6G/512M`; `plx-alerts` `1.5G/2G` |
| **Tier 2 — Delta & PG Followers** | `plx-delta`, `plx-ontology-pg-follow`, `plx-delta-compact`, `plx-history-pull`, `plx-plan-pull` | `5–10` | `20–30` | `best-effort` (prio 6–7), `IOWeight=20–30` | `plx-delta` `14G/16G/1G`; `plx-ontology-pg-follow` `8G/12G/1G`; `plx-delta-compact` `8G/10G/1G` |
| **Tier 3 — Spark-Offloaded Drivers (Box Side)** | `plx-proactive-inc`, `plx-proactive-whole`, `plx-search-follow`, `plx-comm-text`, `plx-own-issued`, `plx-qbank-refresh`, `plx-precedence-measure`, `plx-doc-style`, `plx-work-graph`, `plx-assist-nightly`, `plx-plan-resident@*`, `plx-history-resident@*` | `5–19` | `15–50` | `best-effort`/`idle` (prio 6–7) | Box side only prepares manifests, holds SSH, and applies compact outputs (`256M–3G` typical; `plx-proactive-whole` host drop-in `12G/14G`) |
| **Tier 4 — Batch, Backups & Maintenance** | `plx-rag-backfill`, `plx-search-generation`, `plx-search-dedup`, `plx-assist-routines`, `plx-comms-indexes`, `plx-daily-changes`, `plx-labour`, `plx-learning`, `plx-backup`, `plx-restore-test`, `plx-suite` | `10–19` | `10–25` (`50` suite) | `best-effort`/`idle` (prio 7), `IOWeight=20` | Explicit `MemoryHigh`, `MemoryMax`, and `MemorySwapMax=512M..1G` on every unit |

> **Postgres backend priority**: `plx-pg-priority.service` (`deploy/ops/pg_priority.py`) monitors
> `pg_stat_activity` every 1 s and lowers background batch backends (and `plx-api*-warm` read-ahead
> sessions) to `nice=10` while leaving interactive `plx-api`, `plx-app`, and replication sessions at
> `nice=0`.

## 3. Spark Offload Allocation and Per-Job Caps

| Workload | Runner Script | Default Spark | `SPARK_MEM_CAP_GB` | `SPARK_CPU_WEIGHT` | Local Fallback |
|---|---|---|---:|---:|---|
| Search delta chunking + `bge-m3` embeddings | `deploy/spark/search_follow.sh` | `s7d3d` | `16` | `50` | No (bounded box apply only) |
| Incremental proactive folds | `deploy/spark/proactive_inc.sh` | `s7d3d` | `10` | `60` | No (box applies folds) |
| Nightly Assist scoreboard | `deploy/spark/assist_nightly.sh` | `s7d3d` | `12` | `50` | No |
| Ask question bank truth refresh | `deploy/spark/qbank_refresh.sh` | `s7d3d` | `8` | `40` | Yes (exit 95–97) |
| Weekly source-precedence measurement | `deploy/spark/precedence_measure.sh` | `s7d3d` | `8` | `40` | Yes (exit 95–97) |
| Daily document-template learning | `deploy/spark/doc_style.sh` | `s7d3d` | `8` | `40` | Yes (exit 95–97) |
| Weekly work-graph role derivation | `deploy/spark/work_graph.sh` | `sb4ec` | `8` | `40` | Yes (exit 95–97) |
| 4-hourly whole-store proactive rules | `deploy/spark/proactive_whole.sh` | `sb4ec` | `20` | `40` | No (box applies folds) |
| 5-min comms text tsvector compute | `deploy/spark/comm_text.sh` | `sb4ec` | `6` | `50` | No (box applies rows) |
| 15-min own-issued document judge (`OWN_WORKERS=8`) | `deploy/spark/own_issued.sh` | `sb4ec` | `12` | `40` | No (box applies decisions) |
| Resident plan shards (`0..7`) | `deploy/spark/plan_resident.sh` | `PLX_PLAN_HOSTS` (`s7d3d sb4ec`) | `8` | `50` | No |
| Resident history shards (`0..7`) | `deploy/spark/history_resident.sh` | `PLX_HISTORY_HOSTS` (default `s7d3d`, supports `s7d3d sb4ec`) | `8` | `50` | No |
| Python unit test suites | `deploy/spark/spark_test.sh` | `both` (`s7d3d` + `sb4ec`) | `(avail - reserve) / slots` | `100` (worker) / `1000` (lander) | Yes (`suite_nightly.sh` / `spark_worker.py`) |
| Next.js typecheck & vitest (`--app`) | `deploy/spark/spark_test.sh --app` | `sb4ec` | `8` | `100` | Manual |

All Spark workloads read the Spark's local hot standby Postgres (`--pg standby` guarded by
`standby_guard.py`) and never write to the VM's Postgres directly; compact output files return via
`--out` or `--spark-out` and are applied transactionally on the VM.

## 4. Staggered Timer Wheel (Eliminating `:00` and Nightly Collisions)

### Sub-Hourly & Hourly Wheel
| Minute Offset | Cadence | Unit | RandomizedDelaySec |
|---|---|---|---|
| `:00` (`*:0/5`) | 5 min | `plx-comm-text.timer` (Spark `sb4ec`) | `20s` |
| `:00` (`*:0/2`) | 2 min | `plx-ontology-pg-follow.timer` (drop-in) | `15s` |
| `:01` (`*:1/5`) | 5 min | `plx-proactive-inc.timer` (drop-in, Spark `s7d3d`) | `30s` |
| `:02` (`*:2/15`, `*:2/10`, `*:2/5`) | 15 / 10 / 5 min | `plx-alerts.timer`, `plx-people-excluded.timer`, `claude-watchdog.timer` | `30s` / `30s` / `15s` |
| `:03` (`*:3/10`) | 10 min | `plx-autopilot-follow.timer` (+ drop-in) | `30s` |
| `:04` (`*:4/15`, `*:4/5`) | 15 / 5 min | `plx-assist-readings.timer`, `plx-ingest-keeper.timer` | `45s` / `20s` |
| `:06` (`*:6/10`) | 10 min | `plx-master-roll.timer` | `30s` |
| `:07` (`*:7/30`, `*:07`) | 30 / 60 min | `plx-business-views.timer`, `ops-daily-summary.timer` | `60s` / — |
| `:08` (`*:08:00`) | hourly | `plx-reply-drafts.timer` (no-op unless `PLX_ASSIST_PREPARE_AHEAD=1`) | `45s` |
| `:11` (`*:11/15`) | 15 min | `plx-own-issued.timer` (Spark `sb4ec`) | `60s` |
| `:17` | hourly | `plx-learning.timer` | `AccuracySec=5min` |
| `:23` | hourly | `plx-self-check.timer` | — |
| `:25` | hourly | `plx-team-activity.timer` | `120s` |
| `:37` | hourly | `plx-truth-check.timer` (+ drop-in) | `180s` |
| `:38` (`*:38:00`) | hourly | `plx-assist-prepared.timer` (no-op unless `PLX_ASSIST_PREPARE_AHEAD=1`) | `45s` |
| `:41` | hourly | `plx-ai-watcher.timer` (drop-in), `plx-host-drift.timer` | — |
| `:47` | hourly | `plx-tmp-sweep.timer` | `300s` |

### Nightly Batch Window (US Eastern)
| Time (ET) | Unit | Target Node | RandomizedDelaySec |
|---|---|---|---|
| `00:55 EST` (`05:55 UTC`) | `plx-capture-backup.timer` | VM (`/data2`) | `10m` |
| `01:15` (every 4h) | `plx-proactive-whole.timer` | Spark `sb4ec` | `120s` |
| `01:30` | `plx-suite.timer` | Sparks `s7d3d` + `sb4ec` | `120s` |
| `01:55` | `plx-usage-review.timer` | VM (lightweight) | `180s` |
| `02:15` | `plx-search-dedup.timer` | VM | `300s` |
| `02:35` | `plx-qbank-refresh.timer` | Spark `s7d3d` | `180s` |
| `02:50` | `plx-sheet-readings.timer` | VM | `300s` |
| `03:05` | `plx-system-activity.timer` | VM | `300s` |
| `03:15` | `plx-backup.timer` | VM | `300s` |
| `03:30` | `plx-proactive-nightly.timer` | VM | `180s` |
| `03:40` | `plx-tls-files.timer` | VM (lightweight) | — |
| `03:55` | `plx-assist-routines.timer` | VM | `300s` |
| `04:05` (Sun) | `plx-work-graph.timer` | Spark `sb4ec` | `300s` |
| `04:30` | `plx-restore-test.timer` | VM | `180s` |
| `04:40` | `plx-assist-nightly.timer` | Spark `s7d3d` | `180s` |
| `05:00` | `plx-doc-style.timer` | Spark `s7d3d` | `300s` |
| `05:15` | `plx-worktree-prune.timer` | VM | `180s` |
| `05:40` | `plx-labour.timer` | VM | `180s` |
| `06:05 EST` (`11:05 UTC`) | `plx-capture-restore-test.timer` | VM | `300s` |
| `06:45` | `plx-offbox-restic.timer` | VM -> Spark (dedup, changed chunks only) | `10m` |
| `06:50` | `ops-expiry.timer` | VM (lightweight) | — |
| `12:30` | `plx-offbox-restore-test.timer` | VM / Spark | `10m` |
