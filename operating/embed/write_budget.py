"""A rolling WAL-write budget for the search follower's embedding step.

The follower is a short run started again every minute. A per-run row or seconds cap alone
does not bound its writes: enough small runs still write unbounded WAL over an hour. This
budget records the WAL bytes each committed embedding batch itself wrote (``EXPLAIN
(ANALYZE, WAL)`` of its write statement: ``operating.pg.chunk_vectors.explain_wal``) in a
small state file, keeps the last hour, and refuses another batch once the hour is full.
It never charges another writer's WAL: until 12-15 the position diff around a batch was
charged, so a delta cycle writing at the same time used up the embedding's hour (12 of
217 batches carried 42% of the bytes charged) and the backlog starved. The standby-lag
pause (``follow._wal_paused``) is what guards the cluster's total WAL. The file
is accounting only; losing it is fail-closed for a budgeted run, never a licence to write
blind.

The same file keeps what the last applies measured (hashes, WAL bytes, seconds): the
Spark-side compute sizes its next batch from those measured costs, so it encodes what the
box can apply within the budget and the window instead of a fixed guess (12-15: a fixed
2,048-hash cap sized on 2 KB per hash, while the measured cost was ~50-90 KB of WAL per
hash, let the backlog grow).
"""
from __future__ import annotations

import json
import os
import time
from pathlib import Path
from statistics import median
from typing import Any, Callable

# How many recent applies the measured per-hash costs come from (a median: one apply
# slowed by a lock or a checkpoint does not swing the next batch's size).
APPLY_HISTORY = 12


class WriteBudgetError(RuntimeError):
    """The rolling write budget could not be read or written."""


class RollingWriteBudget:
    """WAL bytes spent in the last ``window_seconds``, persisted across one-shot runs."""

    def __init__(self, path: Path, bytes_per_hour: float, *, window_seconds: float = 3600.0,
                 clock: Callable[[], float] = time.time) -> None:
        if not bytes_per_hour > 0:
            raise ValueError("bytes_per_hour must be positive")
        self.path, self.cap, self.window, self.clock = (Path(path), float(bytes_per_hour),
                                                        float(window_seconds), clock)
        self.events: list[tuple[float, float]] = []
        self.applies: list[tuple[float, int, float, float]] = []
        self.load()

    def load(self) -> None:
        try:
            raw = json.loads(self.path.read_text(encoding="utf-8"))
        except FileNotFoundError:
            return
        except (OSError, ValueError) as exc:
            raise WriteBudgetError(f"write_budget_unreadable:{type(exc).__name__}") from exc
        if not isinstance(raw, dict) or not isinstance(raw.get("events"), list):
            raise WriteBudgetError("write_budget_unreadable:shape")
        events: list[tuple[float, float]] = []
        for event in raw["events"]:
            try:
                at, written = float(event[0]), float(event[1])
            except (TypeError, ValueError, IndexError) as exc:
                raise WriteBudgetError("write_budget_unreadable:event") from exc
            if written > 0:
                events.append((at, written))
        applies: list[tuple[float, int, float, float]] = []
        for item in raw.get("applies") or []:
            try:
                at, hashes, wal, seconds = (float(item[0]), int(item[1]), float(item[2]),
                                            float(item[3]))
            except (TypeError, ValueError, IndexError) as exc:
                raise WriteBudgetError("write_budget_unreadable:apply") from exc
            if hashes > 0 and wal >= 0 and seconds >= 0:
                applies.append((at, hashes, wal, seconds))
        self.events = events
        self.applies = applies[-APPLY_HISTORY:]

    def prune(self) -> None:
        floor = self.clock() - self.window
        self.events = [(at, written) for at, written in self.events if at >= floor]

    def save(self) -> None:
        try:
            self.path.parent.mkdir(parents=True, exist_ok=True)
            temp = self.path.with_name(self.path.name + ".tmp")
            temp.write_text(json.dumps({"version": 1, "events": self.events,
                                        "applies": self.applies[-APPLY_HISTORY:]},
                                       separators=(",", ":")), encoding="utf-8")
            os.replace(temp, self.path)
        except OSError as exc:
            raise WriteBudgetError(f"write_budget_unwritable:{type(exc).__name__}") from exc

    @property
    def spent(self) -> float:
        self.prune()
        return sum(written for _, written in self.events)

    def blocked(self) -> bool:
        return self.spent >= self.cap

    def record(self, written: float) -> None:
        if written > 0:
            self.events.append((self.clock(), float(written)))
        self.prune()
        self.save()

    def record_apply(self, hashes: int, wal_bytes: float, seconds: float) -> None:
        """What one apply cost: ``hashes`` vectors stored with ``wal_bytes`` of WAL (as the
        meter charged it) in ``seconds``. An apply that stored nothing says nothing."""
        if hashes > 0:
            self.applies.append((self.clock(), int(hashes), float(max(0.0, wal_bytes)),
                                 float(max(0.0, seconds))))
            self.applies = self.applies[-APPLY_HISTORY:]
            self.save()

    def measured(self) -> dict[str, Any]:
        """The median WAL bytes and seconds one hash cost over the recent applies, or
        ``None`` for each when no apply has been measured yet (said, never guessed)."""
        if not self.applies:
            return {"bytes_per_hash": None, "seconds_per_hash": None, "applies": 0}
        return {"bytes_per_hash": int(median(w / h for _, h, w, _ in self.applies)),
                "seconds_per_hash": round(median(s / h for _, h, _, s in self.applies), 5),
                "applies": len(self.applies)}

    def status(self) -> dict[str, Any]:
        spent = self.spent
        return {"bytes_per_hour": int(self.cap), "window_seconds": int(self.window),
                "bytes_spent": int(spent), "bytes_left": int(max(0.0, self.cap - spent)),
                "blocked": spent >= self.cap, "path": str(self.path), **self.measured()}


class WalMeter:
    """The cluster's WAL position around one committed batch on this database.

    The diff includes every concurrent writer between the two positions, so it is reported
    (``cluster_wal_bytes``) and kept as the last apply's position, never charged to the
    budget (the batch's own WAL is). On a standby (or if the positions cannot be read) the
    meter is unavailable and a budgeted embedding run must refuse before writing.
    """

    def __init__(self, conn: Any) -> None:
        self.conn = conn

    def position(self) -> str | None:
        try:
            value = self.conn.execute("SELECT pg_current_wal_insert_lsn()").fetchone()[0]
            self.conn.commit()
            return str(value)
        except Exception:  # guard-ok: unreadable is fail-closed; the caller refuses before writing
            try:
                self.conn.rollback()
            except Exception:  # guard-ok: rollback is best-effort; the outer handler already fails closed
                pass
            return None

    def since(self, before: str) -> int | None:
        try:
            value = self.conn.execute(
                "SELECT pg_wal_lsn_diff(pg_current_wal_insert_lsn(), %s::pg_lsn)::bigint",
                (before,)).fetchone()[0]
            self.conn.commit()
            return max(0, int(value))
        except Exception:  # guard-ok: unreadable is fail-closed; the caller refuses before writing
            try:
                self.conn.rollback()
            except Exception:  # guard-ok: rollback is best-effort; the outer handler already fails closed
                pass
            return None
