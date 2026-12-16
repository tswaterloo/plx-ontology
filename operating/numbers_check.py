"""The number check: every figure people are shown, read the way the app serves it and set
against an independent database query, so a wrong number cannot come back silently.

    python3 -m operating.numbers_check run [--state-dir STATE] [--only PREFIX] [--json]
    python3 -m operating.numbers_check list
    python3 -m operating.truth_check numbers ...        (the same, under the truth check's name)

Each check of the fixed, reviewed list (``operating.numbers_checks``, plain words in
``docs/ops-alarms.md``) does two reads that share no code:

* the PAGE side: the number through the app's own API as the owner reader, in the page
  measure's service session (``sudo -n plx-mint-link --measure``: the owner reader's claims,
  GET reads only, nothing written or remembered). The sender is ``operating.measure_sender``,
  the loopback only.
* the TRUTH side: one SQL query over the business views (``biz.*``), written beside the
  check and importing nothing of the app's code path or of ``operating.measures``. It runs on
  the standby (``PLX_NUMBERS_DSN``, default the box's own standby socket) so the check puts
  no load on the primary.

The subjects (which suppliers, customers, people, invoices) are chosen from the database by
activity at run time, never named in code. Tolerance: exact for counts, dates and sets, to the
cent for money (Decimal).

A figure that cannot be read on either side is ``unreadable`` with its reason (never a pass,
never silently dropped); a figure that differs is ``mismatch``. ``<state>/numbers-check/status.json``
(0600) holds every result and the counts; the reliability alarms read it
(``operating.ops_alarms_numbers``, check ``numbers_check``) and the daily ops mail carries a
summary line, with the nightly record-quality score beside it (``operating.record_quality``:
the share of sampled records whose page passes every rule). Exit 0 when every number matches,
1 when any differs or cannot be read, 2 on an unreadable state dir.
"""

from __future__ import annotations

import argparse
from dataclasses import dataclass, field
from datetime import date, datetime, timezone
from decimal import Decimal, InvalidOperation, ROUND_HALF_UP
import json
import logging
import os
from pathlib import Path
import re
import subprocess
import sys
import time
from typing import Any, Callable, Iterable, Mapping, Optional, Sequence

from . import record_quality
from .limits import cut, cut_list
from .measure_sender import API_BASE, measure_request

log = logging.getLogger(__name__)

SCHEMA = "plx-numbers-check/v1"
HOME, STATUS = "numbers-check", "status.json"
MINT = "/usr/local/sbin/plx-mint-link"
LINK = Path.home() / ".config" / "plx" / "page-measure-access-link"
OWNER_LINK = Path.home() / ".config" / "plx" / "workbench-access-link"
TTL_MINUTES = 60
DEFAULT_DSN = "host=/run/plx-standby-pg dbname=plx user=plx_eval"
HISTORY_KEEP = 30
MATCH, MISMATCH, UNREADABLE = "match", "mismatch", "unreadable"
# a check kept in the output with why it no longer compares a number (never counted)
RETIRED = "retired"
KINDS = ("count", "money", "date", "set", "text")
REQUEST_SECONDS = 120.0


class Unreadable(Exception):
    """A number that could not be read on one side; the message is the reason said."""


class ApiError(Unreadable):
    def __init__(self, code: str, status: int = 0) -> None:
        super().__init__(f"the app answered {code}" + (f" ({status})" if status else ""))
        self.code, self.status = code, status


# ---- comparing -----------------------------------------------------------------------------

def excerpt(text: Any, limit: int) -> str:
    """``text`` as quoted in a result line: cut at ``limit`` with the cut said."""
    c = cut(str(text), limit, say="quoted in the result")
    return c.text + (f" [{c.note}]" if c.cut else "")


def _first(items: Sequence[Any], limit: int) -> str:
    """The first ``limit`` of ``items`` for a result line; what is left out is counted."""
    c = cut_list(list(items), limit, say="the first ones shown")
    if not c.cut:
        return str(c.items)
    return f"the first {len(c.items)} of {len(items)}: {c.items}"


def _scalar(kind: str, value: Any) -> Any:
    if value is None:
        raise Unreadable("no value")
    if kind == "count":
        try:
            number = Decimal(str(value).replace(",", "").strip())
        except InvalidOperation:
            raise Unreadable(f"not a count: {excerpt(value, 40)!r}") from None
        if number != number.to_integral_value():
            raise Unreadable(f"not a whole count: {number}")
        return int(number)
    if kind == "money":
        try:
            number = Decimal(str(value).replace(",", "").strip())
        except InvalidOperation:
            raise Unreadable(f"not an amount: {excerpt(value, 40)!r}") from None
        return number.quantize(Decimal("0.01"), rounding=ROUND_HALF_UP)
    if kind == "date":
        if isinstance(value, (date, datetime)):
            return value.isoformat()[:10]
        text = str(value).strip()
        if not re.match(r"\d{4}-\d{2}-\d{2}", text):
            raise Unreadable(f"not a date: {excerpt(text, 40)!r}")
        return text[:10]  # guard-ok: the date part of an ISO timestamp, a parse not a cut
    return str(value).strip()


def normal(kind: str, value: Any) -> Any:
    """``value`` in its comparable form: a scalar, a ``set`` of scalars (kind ``set``), or a
    mapping of key to scalar (a figure per currency or per month)."""
    if kind not in KINDS:
        raise ValueError(f"unknown kind {kind!r}")
    if kind == "set":
        return frozenset(str(v).strip() for v in value)
    if isinstance(value, Mapping):
        return {str(k): _scalar(kind, v) for k, v in value.items()}
    return _scalar(kind, value)


def _show(value: Any) -> Any:
    if isinstance(value, frozenset):
        c = cut_list(sorted(value), 12, say="the first ones shown")
        return c.items + ([f"({len(c.items)} of {len(value)} shown)"] if c.cut else [])
    if isinstance(value, Mapping):
        return {k: _show(v) for k, v in sorted(value.items())}
    return str(value) if isinstance(value, Decimal) else value


def differ(page: Any, truth: Any) -> str:
    """"" when equal, else what differs (first differences, counted)."""
    if isinstance(page, frozenset):
        extra, missing = sorted(page - truth), sorted(truth - page)
        parts = []
        if extra:
            parts.append(f"{len(extra)} on the page but not in the database: {_first(extra, 5)}")
        if missing:
            parts.append(f"{len(missing)} in the database but not on the page: {_first(missing, 5)}")
        return "; ".join(parts)
    if isinstance(page, Mapping):
        diffs = [f"{k}: page {_show(page.get(k))} database {_show(truth.get(k))}"
                 for k in sorted(set(page) | set(truth)) if page.get(k) != truth.get(k)]
        shown = cut_list(diffs, 5, say="the first ones shown")
        head = f"{len(diffs)} differ" + (f", the first {len(shown.items)} shown" if shown.cut else "")
        return (head + ": " + "; ".join(shown.items)) if diffs else ""
    return "" if page == truth else f"page {_show(page)}, database {_show(truth)}"


@dataclass
class Result:
    id: str
    label: str
    route: str
    kind: str
    status: str
    page: Any = None
    truth: Any = None
    detail: str = ""

    def public(self) -> dict[str, Any]:
        return {"id": self.id, "label": self.label, "route": self.route, "kind": self.kind,
                "status": self.status, "page": _show(self.page), "truth": _show(self.truth),
                "detail": excerpt(self.detail, 400)}


# ---- the app side -------------------------------------------------------------------------

def mint_ticket() -> Optional[str]:
    """The measure session's sign-in ticket from a freshly minted link (never the owner's
    link file, never printed); None when it cannot be minted."""
    if LINK == OWNER_LINK:
        return None
    try:
        subprocess.run(["sudo", "-n", MINT, "--measure", str(TTL_MINUTES)], check=True,
                       timeout=120, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
        text = LINK.read_text().strip()
    except (OSError, subprocess.SubprocessError):
        return None
    return text.split("#ticket=", 1)[1] if "#ticket=" in text else None


def _response_settled(body: Any) -> bool:
    """True when an API response is neither still being read (``reading: true``) nor a stale
    cached snapshot awaiting background refresh (``stale_since`` set by ``_serving`` after a
    ``biz.state`` or load-state advance)."""
    if isinstance(body, Mapping):
        if body.get("reading") or body.get("stale_since"):
            return False
    return True


class Api:
    """The app's own API as the owner reader, in the measure session. Reads are kept for the
    run (one read of a path serves every check that needs it). A tile still being filled and
    a page still being read are waited for (``wait_s``); past that they are unreadable."""

    def __init__(self, send: Callable[..., Any] = measure_request,
                 mint: Callable[[], Optional[str]] = mint_ticket, *,
                 base: str = API_BASE, wait_s: float = 150.0, pause_s: float = 5.0,
                 sleep: Callable[[float], None] = time.sleep,
                 clock: Callable[[], float] = time.monotonic) -> None:
        self.send, self.mint, self.base = send, mint, base
        self.wait_s, self.pause_s, self.sleep, self.clock = wait_s, pause_s, sleep, clock
        self.cookie: Optional[str] = None
        self.kept: dict[str, Any] = {}
        self.failed: dict[str, ApiError] = {}   # a path that failed is not waited on twice a run

    def _sign_in(self) -> None:
        ticket = self.mint()
        if not ticket:
            raise ApiError("sign_in_failed")
        status, headers, _body = self.send(
            "POST", self.base + "auth/service-login", {"Content-Type": "application/json"},
            json.dumps({"ticket": ticket}).encode(), 30)
        found = re.match(r"\s*([^=;\s]+=[^;]*)", str(headers.get("set-cookie") or ""))
        if status != 200 or not found:
            raise ApiError("sign_in_failed", status)
        self.cookie = found.group(1)

    def _once(self, path: str) -> tuple[int, Any]:
        if self.cookie is None:
            self._sign_in()
        for attempt in (0, 1):
            status, _h, body = self.send("GET", self.base + path.lstrip("/"),
                                         {"Cookie": self.cookie, "Accept": "application/json"},
                                         None, REQUEST_SECONDS)
            if status == 401 and attempt == 0:
                self._sign_in()
                continue
            try:
                return status, json.loads(body or b"null")
            except ValueError:
                raise ApiError("not_json", status) from None
        raise ApiError("sign_in_failed", 401)

    def get(self, path: str, *, settled: Callable[[Any], bool] = lambda body: True) -> Any:
        """The JSON of ``path``. ``settled(body)`` false: the page is still being read; it is
        read again until it is or ``wait_s`` has passed (ApiError ``still_reading``)."""
        if path in self.kept:
            return self.kept[path]
        if path in self.failed:
            raise self.failed[path]
        try:
            return self._get(path, settled)
        except ApiError as exc:
            self.failed[path] = exc
            raise

    def _get(self, path: str, settled: Callable[[Any], bool]) -> Any:
        deadline = self.clock() + self.wait_s
        while True:
            status, body = self._once(path)
            code = ((body or {}).get("error") or {}).get("code") if isinstance(body, Mapping) else None
            filling = code == "insight_filling" or status == 425
            if status == 200 and not code and _response_settled(body) and settled(body):
                self.kept[path] = body
                return body
            if status != 200 and not filling:
                raise ApiError(str(code or f"http_{status}"), status)
            if self.clock() >= deadline:
                stale = (isinstance(body, Mapping) and bool(body.get("stale_since"))
                         and not body.get("reading"))
                raise ApiError(
                    "still_filling" if filling else "still_stale" if stale else "still_reading",
                    status,
                )
            self.sleep(self.pause_s)


# ---- the database side ---------------------------------------------------------------------

class Db:
    """Read-only SQL on the standby; one connection per run."""

    def __init__(self, dsn: Optional[str] = None) -> None:
        self.dsn = dsn or os.environ.get("PLX_NUMBERS_DSN") or DEFAULT_DSN
        self.conn: Any = None

    def q(self, sql: str, params: Sequence[Any] = ()) -> list[tuple]:
        if self.conn is None:
            import psycopg  # optional
            self.conn = psycopg.connect(self.dsn, connect_timeout=10, autocommit=True,
                                        options="-c default_transaction_read_only=on "
                                                "-c statement_timeout=120000")
        from operating import standby_route
        from operating.pg import row_reads

        def read() -> list[tuple]:
            # the statement and the catalog its whole-row reads resolve against, one
            # transaction (rolled back whole when the standby's replay cancels it)
            with self.conn.transaction():
                run = row_reads.resolve_on(self.conn, sql, "biz")
                return [tuple(r) for r in self.conn.execute(run, params).fetchall()]

        # a read the standby cancelled for replay is read again (12-16: one figure of 61
        # said unreadable all day for one "conflict with recovery" at 1:31 AM)
        return standby_route.survive(read, what="numbers check")

    def close(self) -> None:
        if self.conn is not None:
            self.conn.close()
            self.conn = None


@dataclass
class Ctx:
    api: Api
    db: Any
    now: datetime
    invoice_reader: Any = None   # tests: the alarm's invoice reader, replaced
    # the app's data folder (``<state>/app-data``): the owner's pinned answers, read there
    app_data: Optional[Path] = None
    # reads a reader's pinned panel answer from the tile store: (store, reader key, panel id)
    # -> face. Given by the entry point (``tools/numbers_check_run.py``), since the face is
    # built in ``operator_api``, a layer above this one; none: those checks say unreadable
    face_reader: Optional[Callable[[Any, str, str], dict[str, Any]]] = None
    # what a check states beside its numbers, one line each (said every night, no breach)
    notes: list[str] = field(default_factory=list)
    # standing disagreements a check counts (kind -> {noun, says, count, of}): information, not
    # a difference; the run gives each its change since the last earlier day
    disagreements: dict[str, dict[str, Any]] = field(default_factory=dict)

    def compare(self, id: str, label: str, route: str, kind: str,
                page: Callable[[], Any], truth: Callable[[], Any]) -> Result:
        """One result: both sides read (each failure is ``unreadable`` with its reason), then
        compared to the tolerance of ``kind``."""
        side = ""
        try:
            side = "page"
            got = normal(kind, page())
            side = "database"
            want = normal(kind, truth())
        except Unreadable as exc:
            return Result(id, label, route, kind, UNREADABLE, detail=f"{side}: {exc}")
        except Exception as exc:  # noqa: BLE001 - said with its type, never a silent pass
            return Result(id, label, route, kind, UNREADABLE,
                          detail=f"{side}: {type(exc).__name__}: {excerpt(exc, 200)}")
        why = differ(got, want)
        return Result(id, label, route, kind, MISMATCH if why else MATCH, got, want, why)


# ---- the run -------------------------------------------------------------------------------

# owner and group read (the group is the state dir's, plx-state, by its setgid bit): the
# reliability alarms and the nightly quality watch read this file as other users of that
# group; at 0600 both read nothing and said "has not run" (12-10)
STATUS_MODE = 0o640


def _write(path: Path, value: Mapping[str, Any]) -> None:
    tmp = path.with_suffix(".tmp")
    fd = os.open(tmp, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, STATUS_MODE)
    os.fchmod(fd, STATUS_MODE)   # the process umask never narrows it
    with os.fdopen(fd, "w") as handle:
        json.dump(value, handle, indent=1)
    os.replace(tmp, path)


def run_checks(ctx: Ctx, only: str = "") -> list[Result]:
    from . import numbers_checks
    out: list[Result] = []
    for base_id, fn in numbers_checks.REGISTRY:
        if only and not base_id.startswith(only):
            continue
        before = set(ctx.disagreements)
        try:
            out.extend(fn(ctx))
            for kind in set(ctx.disagreements) - before:
                ctx.disagreements[kind]["check"] = base_id   # who states it, so an unread night can carry it
        except Exception as exc:  # noqa: BLE001 - the subjects could not be chosen: said
            reason = str(exc) if isinstance(exc, Unreadable) else \
                f"{type(exc).__name__}: {excerpt(exc, 200)}"
            out.append(Result(base_id, numbers_checks.LABELS.get(base_id, base_id), "", "text",
                              UNREADABLE, detail=reason))
    return out


def summary(results: Sequence[Result]) -> dict[str, Any]:
    """Counts by status; a retired check is listed with its reason, never a number compared."""
    counts = {MATCH: 0, MISMATCH: 0, UNREADABLE: 0, RETIRED: 0}
    for r in results:
        counts[r.status] += 1
    return {"total": len(results) - counts[RETIRED], **counts}


def measure_versions() -> dict[str, str]:
    """The agreed measures' definition versions this run checked (the release's catalogue):
    Insights marks a measure Trusted only while its version is still the one checked, so a
    definition changed since the night's run is not verified until the next run. Labels only:
    the truth side's SQL still imports nothing of the catalogue. Empty (said) if unreadable."""
    try:
        from . import measures as ms
        return {mid: ms.version(m) for mid, m in ms.measures().items()}
    except Exception as exc:  # noqa: BLE001 - said; Insights then trusts no measure
        log.warning("measure versions could not be read: %s", type(exc).__name__)
        return {}


def run(state: Optional[Path], *, api: Optional[Api] = None, db: Any = None,
        now: Optional[datetime] = None, only: str = "",
        face_reader: Optional[Callable[[Any, str, str], dict[str, Any]]] = None
        ) -> dict[str, Any]:
    now = now or datetime.now(timezone.utc)
    started = time.monotonic()
    own_db = db is None
    home = state or (Path(os.environ["PLX_INGEST_STATE"])
                     if os.environ.get("PLX_INGEST_STATE") else None)
    ctx = Ctx(api or Api(), db or Db(), now,
              app_data=home / "app-data" if home is not None else None,
              face_reader=face_reader)
    try:
        results = run_checks(ctx, only)
        try:
            standby = bool(ctx.db.q("SELECT pg_is_in_recovery()")[0][0])
        except Exception as exc:  # noqa: BLE001 - said: the status then does not claim a standby
            log.warning("could not tell whether the truth side is a standby: %s", type(exc).__name__)
            standby = None
    finally:
        if own_db:
            ctx.db.close()
    counts = summary(results)
    status = {"schema": SCHEMA, "checked_at": now.isoformat().replace("+00:00", "Z"),
              "ok": True, "partial": bool(only), "seconds": round(time.monotonic() - started, 1),
              "truth_on_standby": standby, **counts,
              "measure_versions": measure_versions(), "notes": list(ctx.notes),
              "results": [r.public() for r in results]}
    if state is not None:
        # the nightly record-quality score beside the numbers (operating.record_quality,
        # scored by the quality watch on the standby): what share of records' pages hold
        quality = record_quality.read_status(Path(state))
        if quality is not None:
            status["record_quality"] = {k: quality.get(k) for k in (
                "checked_at", "line", "all", "disagreements")}
        home = Path(state) / HOME
        home.mkdir(mode=0o700, parents=True, exist_ok=True)
        history: list[Any] = []
        held: Any = {}
        try:
            held = json.loads((home / STATUS).read_text())
            history = list(held.get("history") or []) if isinstance(held, dict) else []
        except (OSError, ValueError):
            pass
        # standing disagreements the checks count (stock that predates its history...): each
        # with its change since the last earlier day's run, as the record-quality check's are
        prior = held if isinstance(held, dict) else {}
        # a check that could not be read tonight states no count: its standing disagreements carry
        # their last baseline forward unread, so the next readable night compares with it
        unread = {r.id for r in results if r.status == UNREADABLE}
        for kind, was in (prior.get("disagreements") or {}).items():
            if isinstance(was, dict) and was.get("check") in unread and kind not in ctx.disagreements:
                ctx.disagreements[kind] = {k: was.get(k) for k in ("noun", "says", "check")} | {
                    "count": None, "of": None, "share_pct": None}
        for kind, d in ctx.disagreements.items():
            record_quality.track(prior, kind, d,
                                 now.date().isoformat())
        if ctx.disagreements:
            status["disagreements"] = ctx.disagreements
        if not only:   # a partial run never replaces the nightly's picture
            status["history"] = (history + [{"checked_at": status["checked_at"], **counts}]
                                 )[-HISTORY_KEEP:]
            _write(home / STATUS, status)
    return status


def lines(status: Mapping[str, Any]) -> list[str]:
    word = {MATCH: "ok   ", MISMATCH: "DIFF ", UNREADABLE: "UNREAD", RETIRED: "RETIRED"}
    out = []
    for r in status["results"]:
        tail = r["detail"] or f"{r['page']}"
        out.append(excerpt(f"{word[r['status']]} {r['id']}: {r['label']}: {tail}", 300))
    out.append(f"{status['match']} of {status['total']} numbers match the database; "
               f"{status['mismatch']} differ, {status['unreadable']} could not be read")
    out += [str(n) for n in status.get("notes") or ()]
    if status.get("record_quality"):
        out.append(f"Record pages: {status['record_quality'].get('line')}")
    return out


def main(argv: Optional[Sequence[str]] = None, *,
         face_reader: Optional[Callable[[Any, str, str], dict[str, Any]]] = None) -> int:
    parser = argparse.ArgumentParser(prog="python3 -m operating.numbers_check")
    sub = parser.add_subparsers(dest="cmd", required=True)
    r = sub.add_parser("run", help="read every number and compare it with the database")
    r.add_argument("--state-dir", default=os.environ.get("PLX_INGEST_STATE"),
                   help="where status.json goes (default: print only)")
    r.add_argument("--only", default="", help="run the checks whose id starts with this")
    r.add_argument("--json", action="store_true")
    sub.add_parser("list", help="name every check")
    given = list(sys.argv[1:] if argv is None else argv)
    if not given or given[0].startswith("-"):
        given = ["run"] + given     # no command: run every check
    args = parser.parse_args(given)
    if args.cmd == "list":
        from . import numbers_checks
        for base_id, _fn in numbers_checks.REGISTRY:
            print(f"{base_id}: {numbers_checks.LABELS.get(base_id, '')}")
        return 0
    state = Path(args.state_dir) if args.state_dir else None
    if state is not None and not state.is_dir():
        print(f"state dir {state} is not readable", file=sys.stderr)
        return 2
    status = run(state, only=args.only, face_reader=face_reader)
    print(json.dumps(status, indent=1) if args.json else "\n".join(lines(status)))
    return 1 if status["mismatch"] or status["unreadable"] or not status["total"] else 0


if __name__ == "__main__":
    sys.exit(main())
