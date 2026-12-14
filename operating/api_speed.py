"""The app getting slow, against its own week: ``api_route_speed`` and ``ask_first_words``.

Two reliability alarms (``operating.ops_alarms``, level high: on the Reliability page's
Broken list), each judged against the API's own last 7 days, never a fixed speed:

* ``api_route_speed``: the p90 milliseconds of the API's requests over the last 15 min,
  every route but Ask's (``/api/ask...``: a streamed answer takes minutes by design) and the
  probes (``/api/health``, ``/api/ready``). Breach when that p90 is over ``TIMES`` its 7-day
  baseline AND over ``ROUTE_FLOOR_MS``, at every alarm pass of the last 15 min (sustained,
  never one slow request). The line names the slowest routes of the window and the box's top
  CPU and IO consumers since the previous pass (cgroups), so a throttled box shows its cause.
* ``ask_first_words``: the p90 seconds from a person's question to the first words of the
  answer (``simple_ask`` ``first_words_ms``), people's asks only (no script, canary or
  service session: ``work_log.MACHINE_ASK``), same rule with ``ASK_FLOOR_MS``.

Where the numbers come from: each API process (plx-api and plx-api@standby, as the
plx-workbench user) keeps its last hour of samples and writes them to
``<state>/api-speed/status-<pid>.json`` (shared group, like ``ask_slots``) at most every
``WRITE_EVERY_S``; the alarm pass (the ops user, who cannot read the API's journal) merges
every process's file, keeps one row per pass in ``<state>/api-speed/history.json`` (7 days)
and judges against it. The baseline is the median of the judged rows of the last 7 days
before the current 15 min.

Measured 12-14 on the box (journal of plx-api + plx-api@standby, 12-13 11:04 UTC to 12-14
03:30 UTC, a Sunday): 201 non-Ask, non-probe requests in ~16.5 h, about 3 per 15 min, one
15-min bucket with >= 20 (its p90 186 ms), and single slow requests to 8.4 s; 62 people's and
machine asks with first words at median 18.4 s, p90 54.2 s. Hence:
* ``TIMES`` = 2 (the coordinator's rule): a p90 at double the week's usual is felt.
* ``ROUTE_FLOOR_MS`` = 1,000: with a usual p90 near 186 ms, 2x is 372 ms, not yet slow to a
  person; the floor keeps a fast baseline's noise out; slower than 1 s per page is.
* ``ROUTE_MIN_N`` = 20: a p90 of fewer requests is one or two requests (a 3-request window's
  p90 is its slowest); with ~3 requests per quiet 15 min the window widens to the newest 20
  requests of the last ``WIDEN_S`` (60 min), said in the line; fewer than 20 in an hour is
  not judged (unknown, said), never a breach.
* ``ASK_FLOOR_MS`` = 60,000: 2x a quiet baseline of 10-20 s is 20-40 s, below the 54 s p90
  people already see; past a minute to the first words is slow by any baseline.
* ``ASK_MIN_N`` = 8 asks: 62 asks in ~16.5 h is ~4 an hour, so 15 min rarely holds 8; then
  the newest 8 of the last ``ASK_WINDOW_S`` (2 h), said, else not judged.
* ``BASELINE_MIN`` = 36 judged rows (3 h of 5-min passes) before a baseline is trusted; until
  then the line says the baseline is still being built (unknown, no breach).
"""
from __future__ import annotations

from collections import deque
import json
import logging
import os
from pathlib import Path
import statistics
import threading
import time
from typing import Any, Callable, Mapping, Optional, Sequence

LOG = logging.getLogger("operating.api_speed")
DIR_NAME = "api-speed"
HISTORY = "history.json"
SCHEMA = "plx.api_speed_status.v1"
EXCLUDED_ROUTES = ("/api/health", "/api/ready")
ASK_PREFIX = "/api/ask"
KEEP_S = 3600.0               # route samples a process keeps (the widest route window)
ASK_KEEP_S = 2 * 3600.0       # first-words samples a process keeps (the Ask window)
WRITE_EVERY_S = 30.0
MAX_SAMPLES = 20000           # per process and kind; past it the oldest go, counted (dropped)
STATUS_KEEP_S = 24 * 3600.0   # a gone process's status file is removed after a day
WINDOW_S = 15 * 60.0
WIDEN_S = 60 * 60.0
ASK_WINDOW_S = 2 * 3600.0
SUSTAIN_S = 15 * 60.0
# the alarm pass's cadence (plx-ops-health.timer, 5 min): over the line at passes spanning
# SUSTAIN_S - PASS_S (the third pass in a row) is 15 min of being over, each pass judging
# its own 15 min of requests
PASS_S = 5 * 60.0
BASELINE_S = 7 * 24 * 3600.0
TIMES = 2.0
ROUTE_FLOOR_MS = 1000.0
ASK_FLOOR_MS = 60000.0
ROUTE_MIN_N = 20
ASK_MIN_N = 8
BASELINE_MIN = 36
NAMED = 3


def p90(values: Sequence[float]) -> Optional[float]:
    """The nearest-rank 90th percentile; None for no values."""
    v = sorted(values)
    if not v:
        return None
    return float(v[min(len(v) - 1, int(0.9 * len(v)))])


# ---- the API process side ------------------------------------------------------------

class Recorder:
    """One API process's last hour of request milliseconds and two hours of first words,
    written to ``status-<pid>.json`` (never on the request's critical path for more than one
    small file write every ``WRITE_EVERY_S``)."""

    def __init__(self, directory: Path, clock: Callable[[], float] = time.time) -> None:
        self.directory, self.clock = Path(directory), clock
        self.routes: deque[tuple[float, str, float]] = deque()
        self.asks: deque[tuple[float, float]] = deque()
        self.dropped = {"routes": 0, "asks": 0}
        self._lock = threading.Lock()
        self._written = 0.0

    def route(self, path: str, ms: float) -> None:
        if path in EXCLUDED_ROUTES or path.startswith(ASK_PREFIX):
            return
        self._add(self.routes, (self.clock(), str(path), float(ms)), "routes")

    def first_words(self, ms: float) -> None:
        self._add(self.asks, (self.clock(), float(ms)), "asks")

    def _add(self, items: deque, item: tuple, kind: str) -> None:
        with self._lock:
            items.append(item)
            if len(items) > MAX_SAMPLES:
                items.popleft()
                self.dropped[kind] += 1
            due = item[0] - self._written >= WRITE_EVERY_S
            if due:
                self._written = item[0]
        if due:
            self.write()

    def write(self) -> None:
        now = self.clock()
        with self._lock:
            while self.routes and self.routes[0][0] < now - KEEP_S:
                self.routes.popleft()
            while self.asks and self.asks[0][0] < now - ASK_KEEP_S:
                self.asks.popleft()
            body = {"schema": SCHEMA, "pid": os.getpid(), "at": now,
                    "routes": [list(r) for r in self.routes],
                    "asks": [list(a) for a in self.asks], "dropped": dict(self.dropped)}
        try:
            if not self.directory.is_dir():
                self.directory.mkdir(parents=True, exist_ok=True)
                # shared like the state dir (setgid group): the ops user reads the statuses
                # and keeps its history beside them (``ask_slots`` lost this once)
                os.chmod(self.directory, 0o2770)
            path = self.directory / f"status-{os.getpid()}.json"
            tmp = path.with_suffix(".tmp")
            tmp.write_text(json.dumps(body))
            os.chmod(tmp, 0o660)   # the ops user reads it through the shared group
            os.replace(tmp, path)
        except OSError as exc:   # the alarm says the numbers are missing (stale status)
            LOG.warning("api speed status not written: %s", type(exc).__name__)


_recorder: Optional[Recorder] = None


def register(state_dir: Optional[Path]) -> Optional[Recorder]:
    """The API process's recorder over ``<state_dir>/api-speed`` (None without a state dir)."""
    global _recorder
    _recorder = Recorder(Path(state_dir) / DIR_NAME) if state_dir else None
    return _recorder


def route(path: str, ms: float) -> None:
    if _recorder is not None:
        try:
            _recorder.route(path, ms)
        except Exception as exc:  # noqa: BLE001 - a measurement never fails a request
            LOG.warning("api speed route sample lost: %s", type(exc).__name__)


def first_words(ms: Optional[float]) -> None:
    if _recorder is not None and isinstance(ms, (int, float)) and ms >= 0:
        try:
            _recorder.first_words(ms)
        except Exception as exc:  # noqa: BLE001 - a measurement never fails an answer
            LOG.warning("api speed ask sample lost: %s", type(exc).__name__)


# ---- the alarm side ------------------------------------------------------------------

def read_samples(directory: Path, now: float) -> tuple[list, list, int, dict]:
    """Every live process's samples: (routes, asks, processes read, dropped counts)."""
    routes: list = []
    asks: list = []
    read = 0
    dropped = {"routes": 0, "asks": 0}
    if not directory.is_dir():
        return routes, asks, 0, dropped
    for path in sorted(directory.glob("status-*.json")):
        try:
            got = json.loads(path.read_text())
        except (OSError, ValueError):
            continue
        at = got.get("at")
        if not isinstance(at, (int, float)):
            continue
        if now - at > STATUS_KEEP_S:
            try:
                path.unlink()
            except OSError:
                pass
            continue
        read += 1
        routes += [r for r in got.get("routes") or () if isinstance(r, list) and len(r) == 3]
        asks += [a for a in got.get("asks") or () if isinstance(a, list) and len(a) == 2]
        for k in dropped:
            dropped[k] += int((got.get("dropped") or {}).get(k) or 0)
    return routes, asks, read, dropped


def window(samples: list, now: float, span: float, widen: float, need: int
           ) -> tuple[Optional[list], str]:
    """The samples judged now: those of the last ``span``, else the newest ``need`` of the
    last ``widen``; None when even that holds fewer than ``need`` (said)."""
    recent = [s for s in samples if s[0] >= now - span]
    if len(recent) >= need:
        return recent, f"{len(recent)} in the last {int(span // 60)} min"
    wider = sorted((s for s in samples if s[0] >= now - widen), key=lambda s: s[0])
    if len(wider) >= need:
        return wider[-need:], (f"the newest {need} of the last {int(widen // 60)} min "
                               f"(only {len(recent)} in {int(span // 60)} min)")
    return None, f"{len(wider)} in the last {int(widen // 60)} min, under the {need} judged"


def cgroup_usage(root: Path = Path("/sys/fs/cgroup")) -> dict[str, tuple[float, float]]:
    """Every service or scope cgroup's (CPU seconds, IO bytes) used so far."""
    out: dict[str, tuple[float, float]] = {}
    if not root.is_dir():
        return out
    for cpu in root.glob("**/cpu.stat"):
        unit = cpu.parent
        if not unit.name.endswith((".service", ".scope")):
            continue
        try:
            usec = next(int(ln.split()[1]) for ln in cpu.read_text().splitlines()
                        if ln.startswith("usage_usec "))
        except (OSError, StopIteration, ValueError, IndexError):
            continue
        io = 0.0
        try:
            for ln in (unit / "io.stat").read_text().splitlines():
                for f in ln.split()[1:]:
                    k, _, v = f.partition("=")
                    if k in ("rbytes", "wbytes") and v.isdigit():
                        io += int(v)
        except OSError:
            pass
        out[str(unit.relative_to(root))] = (usec / 1e6, io)
    return out


def top_consumers(before: Mapping[str, Any], after: Mapping[str, Any], seconds: float
                  ) -> str:
    """The top CPU and IO users between two ``cgroup_usage`` readings, said."""
    if not before or seconds <= 0:
        return "box consumers not measured yet (first pass)"
    cpu, io = [], []
    for unit, (c, b) in after.items():
        if unit in before:
            c0, b0 = before[unit]
            cpu.append((c - c0, unit))
            io.append((b - b0, unit))
    cpu = sorted((x for x in cpu if x[0] > 0), reverse=True)[:NAMED]
    io = sorted((x for x in io if x[0] > 0), reverse=True)[:NAMED]
    name = lambda u: u.rsplit("/", 1)[-1]  # noqa: E731
    said_cpu = ", ".join(f"{name(u)} {c / seconds:.1f} cores" for c, u in cpu) or "none"
    said_io = ", ".join(f"{name(u)} {b / seconds / 1e6:.1f} MB/s" for b, u in io) or "none"
    return f"top CPU over the last {seconds / 60:.0f} min: {said_cpu}; top IO: {said_io}"


def _load(path: Path) -> dict[str, Any]:
    try:
        got = json.loads(path.read_text())
        return got if isinstance(got, dict) else {}
    except (OSError, ValueError):
        return {}


def _judge(rows: list, key: str, now: float, current: Optional[float], floor: float
           ) -> tuple[Optional[bool], Optional[float], str]:
    """(breach, baseline, why) of ``current`` against the week's judged rows of ``key``."""
    if current is None:
        return None, None, "not judged"
    past = [r[key] for r in rows if r.get(key) is not None
            and now - BASELINE_S <= r["at"] < now - SUSTAIN_S]
    if len(past) < BASELINE_MIN:
        return None, None, (f"baseline still being built ({len(past)} of {BASELINE_MIN} "
                            "judged passes in 7 days)")
    base = float(statistics.median(past))
    over = lambda v: v > TIMES * base and v > floor  # noqa: E731
    if not over(current):
        return False, base, ""
    start = now   # the oldest pass of the unbroken run of passes over the line, ending now
    for r in sorted(rows, key=lambda r: r["at"], reverse=True):
        if r["at"] >= now or r.get(key) is None or not over(r[key]):
            if r["at"] < now:
                break
            continue
        start = r["at"]
    sustained = now - start >= SUSTAIN_S - PASS_S
    return sustained, base, ("" if sustained else "over its line, not yet for 15 min")


def alarm_checks(state: Path, now: float, *, cgroups: Callable[[], dict] = cgroup_usage
                 ) -> list[dict[str, Any]]:
    """``api_route_speed`` and ``ask_first_words`` (module doc). Nothing while no API has
    written a status (the API's speed is not measured on this host)."""
    from .ops_health import _check
    directory = Path(state) / DIR_NAME
    routes, asks, procs, dropped = read_samples(directory, now)
    if not procs:
        return []
    hist_path = directory / HISTORY
    held = _load(hist_path)
    rows = [r for r in held.get("rows") or () if isinstance(r, dict)
            and isinstance(r.get("at"), (int, float)) and now - r["at"] <= BASELINE_S]
    use, said_n = window(routes, now, WINDOW_S, WIDEN_S, ROUTE_MIN_N)
    route_p90 = p90([s[2] for s in use]) if use else None
    ask_use, ask_n = window(asks, now, WINDOW_S, ASK_WINDOW_S, ASK_MIN_N)
    ask_p90 = p90([s[1] for s in ask_use]) if ask_use else None
    usage = cgroups()
    prev_at = held.get("usage_at")
    consumers = top_consumers(held.get("usage") or {}, usage,
                              now - prev_at if isinstance(prev_at, (int, float)) else 0)
    r_breach, r_base, r_why = _judge(rows, "route_p90", now, route_p90, ROUTE_FLOOR_MS)
    a_breach, a_base, a_why = _judge(rows, "ask_p90", now, ask_p90, ASK_FLOOR_MS)
    rows.append({"at": now, "route_p90": route_p90, "route_n": len(use or ()),
                 "ask_p90": ask_p90, "ask_n": len(ask_use or ())})
    try:
        tmp = hist_path.with_suffix(".tmp")
        tmp.write_text(json.dumps({"rows": rows, "usage": usage, "usage_at": now}))
        os.replace(tmp, hist_path)
    except OSError as exc:   # without its history the alarm cannot judge: said
        r_breach = a_breach = None
        r_why = a_why = f"history not kept ({type(exc).__name__})"
    lost = (f"; {dropped['routes']} route samples dropped past {MAX_SAMPLES} per process"
            if dropped["routes"] else "")
    if route_p90 is None:
        detail = f"page speed not judged: {said_n}{lost}"
    else:
        per: dict[str, list] = {}
        for s in use:
            per.setdefault(s[1], []).append(s[2])
        slow = sorted(((p90(v), r, len(v)) for r, v in per.items()), reverse=True)[:NAMED]
        base = f"{r_base:.0f} ms" if r_base is not None else "unknown"
        detail = (f"page p90 {route_p90:.0f} ms over {said_n} (7-day usual {base}; breach past "
                  f"{TIMES:g}x and {ROUTE_FLOOR_MS:.0f} ms for 15 min)"
                  + (f": {r_why}" if r_why else "")
                  + "; slowest: " + ", ".join(f"{r} {v:.0f} ms (n {n})" for v, r, n in slow)
                  + f"; {consumers}{lost}")
    route_check = _check("api_route_speed", route_p90, ROUTE_FLOOR_MS, r_breach, "ms", detail)
    route_check["level"] = "high"
    lost_a = (f"; {dropped['asks']} ask samples dropped past {MAX_SAMPLES} per process"
              if dropped["asks"] else "")
    if ask_p90 is None:
        a_detail = f"Ask first words not judged: {ask_n}{lost_a}"
    else:
        base = f"{a_base / 1000:.0f} s" if a_base is not None else "unknown"
        a_detail = (f"Ask first words p90 {ask_p90 / 1000:.0f} s over {ask_n} (7-day usual "
                    f"{base}; breach past {TIMES:g}x and {ASK_FLOOR_MS / 1000:.0f} s for 15 min)"
                    + (f": {a_why}" if a_why else "") + f"; {consumers}{lost_a}")
    ask_check = _check("ask_first_words", ask_p90, ASK_FLOOR_MS, a_breach, "ms", a_detail)
    ask_check["level"] = "high"
    return [route_check, ask_check]
