"""Decrypt budgets that act without anyone watching (security plan v4 section 2.6).

Each person and each job has a budget per window (``WINDOWS``: ten minutes and a day) of
values opened: ``session_breaker.TRIP_FACTOR`` (10, one definition) times its MEASURED normal
(``budgets.json`` beside this module: per window, with where it was measured and n). Before any
value is unwrapped the door debits the count in one atomic step (``state.debit``) that also
checks the principal is not frozen and the global stop is not on.

* Over budget: the principal FREEZES (``freeze#<who>``): every later call of theirs is refused
  (``frozen``), the owner is told (an alarm), and it stays until a named lifter (``policy.
  lifters``) lifts it. Nobody lifts their own; if the owner is frozen, another lifter (Vince)
  lifts it. A freeze is per principal, so signing in again does not reset it. Lifting deletes
  the freeze and the principal's current window counters (a fresh window starts).
* Global breaker: everyone together past TRIP_FACTOR times the busiest measured day stops the
  door (``stop#global``, by ``breaker``) until a lifter resumes it; a lifter can also stop it by
  hand (the stop switch).
* A principal with no measured normal: a person gets the ``default`` person normal (said in the
  answer's ``budget.source``); a job with none is refused (``no_budget``): a job is measured
  before it opens anything.

Windows are fixed buckets (a burst across a bucket edge can reach twice a window's budget
within one window's length; the day budget still binds). Freezes do not expire on their own
(a security freeze waits for a person); every status call lists each freeze with its age, and
the alarm repeats daily while one is open (``stale_freezes``), so none is forgotten.
"""
from __future__ import annotations

from dataclasses import dataclass
import json
from pathlib import Path
import time
from typing import Any, Callable, Mapping, Optional

from operating.record_door.state import Counter, StateStore
from operating.session_breaker import TRIP_FACTOR

WINDOWS = {"10m": 600, "day": 86400}
BUDGETS_FILE = Path(__file__).with_name("budgets.json")
GLOBAL_STOP = "stop#global"
STALE_FREEZE_SECONDS = 86400


class Refusal(Exception):
    def __init__(self, code: str, message: str):
        super().__init__(message)
        self.code, self.message = code, message


@dataclass(frozen=True)
class Normal:
    per_window: Mapping[str, int]
    source: str


class Normals:
    def __init__(self, data: Mapping[str, Any]):
        def normal(entry: Mapping[str, Any]) -> Normal:
            per = {w: int(entry[w]) for w in WINDOWS}
            if any(v <= 0 for v in per.values()):
                raise ValueError("a normal is a positive count per window")
            return Normal(per, str(entry.get("source") or ""))
        self.people = {k: normal(v) for k, v in (data.get("people") or {}).items()}
        self.jobs = {k: normal(v) for k, v in (data.get("jobs") or {}).items()}
        g = data.get("global") or {}
        self.global_day = int(g["day"]) if "day" in g else None
        self.global_source = str(g.get("source") or "")

    @classmethod
    def load(cls, path: Path = BUDGETS_FILE) -> "Normals":
        return cls(json.loads(Path(path).read_text("utf-8")))

    def of(self, who: str, kind: str) -> Normal:
        if kind == "job":
            got = self.jobs.get(who)
            if got is None:
                raise Refusal("no_budget", f"job {who} has no measured normal: it opens nothing")
            return got
        got = self.people.get(who) or self.people.get("default")
        if got is None:
            raise Refusal("no_budget", "no person budget is configured")
        return got


class Budgets:
    def __init__(self, state: StateStore, normals: Normals, alarm: Callable[..., None],
                 clock: Callable[[], float] = time.time, factor: int = TRIP_FACTOR):
        self.state, self.normals, self.alarm, self.clock = state, normals, alarm, clock
        self.factor = factor

    def _counters(self, who: str, n: int, normal: Normal) -> list[Counter]:
        now = self.clock()
        out = []
        for window, seconds in WINDOWS.items():
            bucket = int(now // seconds)
            out.append(Counter(f"budget#{who}#{window}#{bucket}", n,
                               self.factor * normal.per_window[window],
                               (bucket + 2) * seconds))
        if self.normals.global_day is not None:
            day = int(now // WINDOWS["day"])
            out.append(Counter(f"global#day#{day}", n, self.factor * self.normals.global_day,
                               (day + 2) * WINDOWS["day"]))
        return out

    def spend(self, who: str, kind: str, n: int) -> dict[str, Any]:
        """Debit ``n`` values for ``who`` (or refuse: ``frozen``, ``stopped``, ``no_budget``).
        Returns what the answer says about the budget (limits and where they come from)."""
        normal = self.normals.of(who, kind)
        counters = self._counters(who, n, normal)
        got = self.state.debit(counters, [f"freeze#{who}", GLOBAL_STOP])
        if got.ok:
            return {"limits": {c.key.split("#")[2]: c.limit for c in counters
                               if c.key.startswith("budget#")},
                    "source": normal.source}
        if got.guard == GLOBAL_STOP:
            raise Refusal("stopped", "the record door is stopped; an admin resumes it")
        if got.guard is not None:
            raise Refusal("frozen", "this session is paused; an admin has been told and can "
                                    "let it go on")
        if got.counter and got.counter.startswith("global#"):
            self.stop("breaker", "global budget passed",
                      detail={"limit": next(c.limit for c in counters
                                            if c.key == got.counter)})
            raise Refusal("stopped", "the record door is stopped; an admin resumes it")
        window = (got.counter or "").split("#")[2] if got.counter else "?"
        self.freeze(who, kind, "over_budget", {"window": window, "asked": n,
                                               "normal": normal.per_window.get(window),
                                               "factor": self.factor,
                                               "source": normal.source})
        raise Refusal("frozen", "this session is paused; an admin has been told and can let it "
                                "go on")

    def freeze(self, who: str, kind: str, reason: str, detail: Mapping[str, Any]) -> None:
        if self.state.put(f"freeze#{who}", {"who": who, "kind": kind, "reason": reason,
                                            "at": self.clock(), **dict(detail)}, if_absent=True):
            self.alarm("record_door_frozen", who=who, principal=kind, reason=reason,
                       **dict(detail))

    def lift(self, who: str, by_oid: str, by_name: str, why: str) -> dict[str, Any]:
        if not who:
            raise Refusal("bad_request", "name the frozen principal")
        if who == by_oid:
            raise Refusal("own_freeze", "nobody lifts their own freeze")
        if self.state.get(f"freeze#{who}") is None:
            raise Refusal("not_frozen", "this principal is not frozen")
        now = self.clock()
        keys = [f"freeze#{who}"] + [f"budget#{who}#{w}#{int(now // s)}"
                                     for w, s in WINDOWS.items()]
        self.state.delete(keys)
        self.alarm("record_door_lifted", who=who, by=by_name, why_len=len(why or ""))
        return {"lifted": who}

    def stop(self, by: str, why: str, detail: Optional[Mapping[str, Any]] = None) -> bool:
        put = self.state.put(GLOBAL_STOP, {"by": by, "why": why, "at": self.clock(),
                                           **dict(detail or {})}, if_absent=True)
        if put:
            self.alarm("record_door_stopped", by=by, why=why, **dict(detail or {}))
        return put

    def resume(self, by_name: str) -> bool:
        if self.state.get(GLOBAL_STOP) is None:
            return False
        self.state.delete([GLOBAL_STOP])
        self.alarm("record_door_resumed", by=by_name)
        return True

    def status(self) -> dict[str, Any]:
        now = self.clock()
        frozen = [{"who": item.get("who"), "kind": item.get("kind"),
                   "reason": item.get("reason"), "hours": round((now - item.get("at", now))
                                                                / 3600, 1)}
                  for _key, item in self.state.prefixed("freeze#")]
        stop = self.state.get(GLOBAL_STOP)
        return {"frozen": frozen, "stopped": None if stop is None else
                {"by": stop.get("by"), "why": stop.get("why"),
                 "hours": round((now - stop.get("at", now)) / 3600, 1)}}

    def stale_freezes(self) -> list[dict[str, Any]]:
        """Freezes open a day or more: the daily alarm names each (pauses are never left
        silent)."""
        return [f for f in self.status()["frozen"] if f["hours"] * 3600 >= STALE_FREEZE_SECONDS]
