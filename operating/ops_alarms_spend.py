"""``model_spend`` (``operating.ops_alarms``, high): where the model money goes, per job and hour.

The usage meter (``operating.usage_meter``) writes every metered Claude call to
``/data/plx-state/usage/usage-YYYYMMDD.jsonl`` with its job (``plx.source``: the systemd unit or
the login), the module that started it (``plx.caller``) and the model; those files are ~1.7 GB a
day, mostly other metrics, so reading them whole for every page view is out. Each alarm pass
(``update``) reads only what was added since the last pass (a byte offset per file), keeps the
``api_request`` cost by (hour UTC, source, caller, model) for ``KEEP_HOURS`` in
``<state>/spend/hourly.json``, and the Ops page and ``/api/ops/status`` read that small file
(``read``). Dollars are the API price of the call (what the plan's limit is measured against).

Alarm: the newest *complete* hour of a job (source) is a breach when it passes ``FLOOR_USD`` and
``TIMES`` its own median over the hours it ran in the day before (a new job has no median: the
floor alone). 2026-12-02: one hour of the autopilot fast feed cost $23.55 against about $1.5 a
typical hour, which nothing showed. Unreadable usage files or state are a typed ``unknown``,
never a silent empty table.
"""
from __future__ import annotations

import json
import os
import statistics
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any, Mapping, Optional

from .ops_health import Check, _check
from . import usage_report

NAME = "model_spend"
LABEL = "Model spend by job"
DIR = "spend"
FILE = "hourly.json"
SCHEMA = "plx-model-spend/v1"
USAGE_DIR_ENV = "PLX_USAGE_DIR"
KEEP_HOURS = 72
FLOOR_USD_ENV, TIMES_ENV = "PLX_SPEND_HOUR_FLOOR_USD", "PLX_SPEND_HOUR_TIMES"
FLOOR_USD = 10.0     # one job's complete hour at or under this never alarms
TIMES = 3.0          # and one over it must also be this many times the job's usual hour
NAMED = 3


def usage_dir(environ: Mapping[str, str]) -> Path:
    """The usage meter's directory: ``PLX_USAGE_DIR``, else ``usage_report.DEFAULT_DIR``."""
    return Path(environ.get(USAGE_DIR_ENV) or usage_report.DEFAULT_DIR)


def _path(state: Path) -> Path:
    return Path(state) / DIR / FILE


def _hour(t: datetime) -> str:
    return t.astimezone(timezone.utc).strftime("%Y-%m-%dT%H")


def _load(state: Path) -> dict[str, Any]:
    try:
        held = json.loads(_path(state).read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return {"schema": SCHEMA, "files": {}, "hours": {}}
    if not isinstance(held, dict) or held.get("schema") != SCHEMA:
        return {"schema": SCHEMA, "files": {}, "hours": {}}
    held.setdefault("files", {})
    held.setdefault("hours", {})
    return held


def _save(state: Path, held: Mapping[str, Any]) -> None:
    path = _path(state)
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_suffix(".tmp")
    tmp.write_text(json.dumps(held, sort_keys=True), encoding="utf-8")
    os.replace(tmp, path)


def _ingest_line(raw: bytes, hours: dict[str, dict[str, list[float]]], keep_from: str) -> int:
    """Parse one complete usage line into ``hours``; returns 1 if unreadable, else 0."""
    if b'"api_request"' not in raw:
        return 0
    try:
        line = json.loads(raw)
    except ValueError:
        return 1
    if line.get("kind") != "event" or line.get("name") != "api_request":
        return 0
    when = usage_report.when(line)
    if when is None:
        return 1
    hour = _hour(when)
    if hour < keep_from:
        return 0
    line.setdefault("res", {})
    line.setdefault("attrs", {})
    key = "|".join(usage_report.KEYS[k](line) for k in ("source", "caller", "model"))
    row = hours.setdefault(hour, {}).setdefault(key, [0, 0.0])
    row[0] += 1
    row[1] += usage_report.num(line["attrs"].get("cost_usd"))
    return 0


def _scan(path: Path, offset: int, hours: dict[str, dict[str, list[float]]],
          keep_from: str) -> tuple[int, int]:
    """Add the ``api_request`` lines of ``path`` past ``offset`` (whole lines only) into
    ``hours``; (the new offset, lines that were not readable)."""
    bad = 0
    with open(path, "rb") as fh:
        fh.seek(offset)
        while True:
            at = fh.tell()
            raw = fh.readline()
            if not raw:
                return at, bad
            if not raw.endswith(b"\n"):
                return at, bad          # a line still being written: read whole next pass
            bad += _ingest_line(raw, hours, keep_from)


def _scan_compressed(path: Path, offset: int, hours: dict[str, dict[str, list[float]]],
                     keep_from: str) -> tuple[int, int]:
    """Stream a compressed ``.jsonl.zst``/``.jsonl.gz`` day file, skipping the first
    ``offset`` uncompressed bytes already scanned while the file was plain ``.jsonl``."""
    bad = 0
    pos = 0
    with usage_report.open_usage_bytes(path) as fh:
        for raw in fh:
            line_start = pos
            pos += len(raw)
            if line_start < offset:
                continue
            if not raw.endswith(b"\n"):
                return line_start, bad
            bad += _ingest_line(raw, hours, keep_from)
    return pos, bad


def update(state: Path, now: datetime, environ: Mapping[str, str] = os.environ
           ) -> dict[str, Any]:
    """Read what the meter added since the last pass into the kept hours; returns the kept
    state (with ``unreadable`` counting lines that could not be read)."""
    held = _load(state)
    directory = usage_dir(environ)
    keep_from = _hour(now - timedelta(hours=KEEP_HOURS))
    bad = 0
    first = (now - timedelta(hours=KEEP_HOURS)).date()
    day = first
    while day <= now.date():
        name = f"usage-{day:%Y%m%d}.jsonl"
        path = directory / name
        if path.is_file():
            offset = int(held["files"].get(name) or 0)
            if offset > path.stat().st_size:
                offset = 0              # the file was replaced: read it again
            held["files"][name], n = _scan(path, offset, held["hours"], keep_from)
            bad += n
        else:
            for ext in (".jsonl.zst", ".jsonl.gz"):
                comp = directory / f"usage-{day:%Y%m%d}{ext}"
                if not comp.is_file():
                    continue
                comp_size = comp.stat().st_size
                if held["files"].get(comp.name) == comp_size:
                    break               # already scanned whole at this compressed size
                offset = int(held["files"].get(name) or 0)
                held["files"][name], n = _scan_compressed(comp, offset, held["hours"], keep_from)
                held["files"][comp.name] = comp_size
                bad += n
                break
        day += timedelta(days=1)
    held["files"] = {n: o for n, o in held["files"].items() if n >= f"usage-{first:%Y%m%d}.jsonl"}
    held["hours"] = {h: v for h, v in held["hours"].items() if h >= keep_from}
    held["checked_at"] = now.astimezone(timezone.utc).isoformat(timespec="seconds")
    held["unreadable"] = int(held.get("unreadable") or 0) + bad
    _save(state, held)
    return held


def _by_source(hour: Mapping[str, list[float]]) -> dict[str, float]:
    out: dict[str, float] = {}
    for key, (_n, cost) in hour.items():
        source = key.split("|", 1)[0]
        out[source] = out.get(source, 0.0) + cost
    return out


def spikes(held: Mapping[str, Any], now: datetime) -> list[dict[str, Any]]:
    """The jobs whose newest complete hour breaks the rule (module text), biggest first."""
    floor = float(os.environ.get(FLOOR_USD_ENV) or FLOOR_USD)
    times = float(os.environ.get(TIMES_ENV) or TIMES)
    hours = held.get("hours") or {}
    newest = _hour(now - timedelta(hours=1))
    last = _by_source(hours.get(newest) or {})
    before = [h for h in hours if newest > h >= _hour(now - timedelta(hours=25))]
    out = []
    for source, cost in last.items():
        if cost <= floor:
            continue
        past = [v for h in before if (v := _by_source(hours[h]).get(source))]
        usual = statistics.median(past) if past else 0.0
        if cost > times * usual:
            out.append({"source": source, "hour": newest, "usd": round(cost, 2),
                        "usual_usd": round(usual, 2)})
    return sorted(out, key=lambda r: -r["usd"])


def spend_checks(state: Path, now: datetime, environ: Mapping[str, str] = os.environ
                 ) -> list[Check]:
    """``model_spend`` (module text); ``unknown`` when the usage files or the kept state cannot
    be read; nothing without a meter directory."""
    directory = usage_dir(environ)
    if not directory.is_dir():
        return []
    try:
        held = update(state, now, environ)
    except OSError as exc:
        found = _check(NAME, None, 0, None, "usd/h",
                       f"the usage files could not be read ({type(exc).__name__}): "
                       "nobody sees where the model money goes")
        found["level"] = "high"
        return [found]
    hot = spikes(held, now)
    if hot:
        from operating.prose_style import some_of
        detail = "an hour of model spend far above the job's usual: " + some_of(
            [f"{r['source']} ${r['usd']:.2f} in the hour of {r['hour']} UTC "
             f"(usually ${r['usual_usd']:.2f})" for r in hot], NAMED)
        found = _check(NAME, hot[0]["usd"], FLOOR_USD, True, "usd/h", detail)
    else:
        newest = _by_source(held["hours"].get(_hour(now - timedelta(hours=1))) or {})
        found = _check(NAME, round(sum(newest.values()), 2), FLOOR_USD, False, "usd/h",
                       "no job's last complete hour is far above its usual")
    found["level"] = "high"
    return [found]


def read(state: Path, now: Optional[datetime] = None, hours: int = 24) -> dict[str, Any]:
    """What the Ops page shows: the last ``hours`` hours per job (source, caller, model: requests
    and dollars) and the hourly dollars per source (US Eastern labels are the page's)."""
    now = now or datetime.now(timezone.utc)
    held = _load(state)
    if not held["hours"]:
        return {"schema": SCHEMA, "status": "unknown",
                "reason": "no usage has been read yet", "jobs": [], "hourly": []}
    start = _hour(now - timedelta(hours=hours))
    jobs: dict[str, list[float]] = {}
    hourly: dict[str, dict[str, float]] = {}
    for hour in sorted(h for h in held["hours"] if h >= start):
        for key, (n, cost) in held["hours"][hour].items():
            row = jobs.setdefault(key, [0, 0.0])
            row[0] += n
            row[1] += cost
            source = key.split("|", 1)[0]
            hourly.setdefault(hour, {})[source] = hourly.get(hour, {}).get(source, 0.0) + cost
    rows = []
    for key, (n, cost) in jobs.items():
        source, caller, model = (key.split("|") + ["", "", ""])[:3]
        rows.append({"source": source, "caller": caller, "model": model,
                     "requests": int(n), "usd": round(cost, 2)})
    rows.sort(key=lambda r: -r["usd"])
    return {"schema": SCHEMA, "status": "ok", "as_of": held.get("checked_at"), "hours": hours,
            "total_usd": round(sum(r["usd"] for r in rows), 2), "jobs": rows,
            "hourly": [{"hour": h, "usd": round(sum(v.values()), 2),
                        "by_source": {s: round(c, 2) for s, c in sorted(
                            v.items(), key=lambda kv: -kv[1])[:6]}}
                       for h, v in sorted(hourly.items())],
            "spikes": spikes(held, now), "unreadable_lines": int(held.get("unreadable") or 0)}
