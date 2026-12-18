"""The plaintext meter (FINAL-PLAN section 3, the proof metric): how many sensitive values are
stored in plaintext, per data class and per table, and how many plaintext copies sit on the box
and the Sparks. The target is 0; until encryption is switched on the number is shown on Admin ->
Data health as progress, never as an open alarm.

It adds no definition of its own: what is sensitive and what its treated form is comes from the
coverage manifest (``coverage.json``), the counting is ``coverage.check`` (counts only, never a
value), and each value's class is the key class of its treatment (``coverage.key_class``).

* A table the catalog estimates at no more than ``--full-below`` rows is read whole: its counts
  are exact. A bigger one is read as a ``TABLESAMPLE SYSTEM`` sample of about ``--sample`` rows and
  its count is ``untreated / rows read x the table's rows`` (``pg_class.reltuples``): an estimate,
  marked so per table and in the total's ``why``.
* A drop-and-rebuild table that still exists counts each of its rows.
* A content column the manifest does not classify is not counted (nothing says whether it is
  sensitive): the total is then ``partial`` and says how many.
* Files: the manifest's file entries per host (``coverage.check_files``); another host's through
  one ssh call that only tests each path and reads at most 4 bytes of it.

    python3 -m operating.crypto.plaintext_meter measure --dsn D [--sample 20000]
            [--full-below 200000] --out report.json         (on a Spark: its standby)
    python3 -m operating.crypto.plaintext_meter publish --report report.json --state-dir S
            [--spark-host s7d3d]... [--ssh-config F]       (on the box: files, then the summary)
    python3 -m operating.crypto.plaintext_meter publish --failed "<why>" --state-dir S

``publish`` writes ``<state-dir>/security/plaintext-meter.json`` (one C1 envelope, atomically);
``read`` is what the Trust page serves: no file is ``not_run``, an unreadable one ``failed``.
"""
from __future__ import annotations

import argparse
from datetime import datetime, timezone
import json
import os
from pathlib import Path
import subprocess
import sys
from typing import Any, Callable, Mapping, Optional, Sequence

from operating.crypto import coverage
from operating.crypto.classes import DataClass
from operating.value import Value, parse

RELATIVE = Path("security") / "plaintext-meter.json"
SOURCE_JOB = "plx-plaintext-meter"
TARGET = 0   # the plan's proof line: no sensitive value stored in plaintext
SSH_CONFIG = "/data/plx-state/ts-petra/ssh_config"


def _now() -> str:
    return datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


def estimate(finding: Mapping, sample: int = 0) -> tuple[Optional[int], bool]:
    """(plaintext values, exact) of one coverage finding; (None, False) when it counts nothing.
    A table read with fewer rows than the sample asked for was read whole (exact)."""
    if finding.get("found") == "table still exists":
        rows = finding.get("table_rows")
        return (max(0, int(rows)), False) if rows is not None and rows >= 0 else (None, False)
    if "untreated" not in finding:
        return None, False
    untreated, read = int(finding["untreated"]), int(finding.get("rows_read") or 0)
    if finding.get("every_row") or (isinstance(sample, int) and 0 < read < sample):
        return untreated, True
    rows = finding.get("table_rows")
    if not read or rows is None or rows < 0:
        return None, False
    return round(untreated / read * rows), False


def summarise(report: Mapping, files: Sequence[Mapping], as_of: str) -> Value:
    """The meter's envelope from one ``coverage.check`` report and the file checks per host."""
    if not isinstance(report.get("findings"), list) or "by_treatment" not in report:
        raise coverage.CoverageError("the report is not a coverage check")
    tables: list[dict] = []
    classes = {c.value: 0 for c in (DataClass.COMMS, DataClass.IDENTITY, DataClass.SEARCH)}
    uncounted, estimated = [], 0
    for f in report["findings"]:
        if f.get("found") == "unclassified" or str(f.get("where", "")).startswith("setting "):
            continue
        n, exact = estimate(f, report.get("sample") if isinstance(report.get("sample"), int) else 0)
        if n is None:
            uncounted.append(f["where"])
            continue
        cls = f.get("class")
        if cls not in classes:
            raise coverage.CoverageError(f"{f['where']}: no key class in the report")
        classes[cls] += n
        estimated += 0 if exact else 1
        tables.append({"where": f["where"], "class": cls, "values": n, "exact": exact,
                       "found": f["found"], **({"rows_read": f["rows_read"]} if "rows_read" in f else {})})
    tables.sort(key=lambda t: -t["values"])
    copies, unreached = [], []
    for host in files:
        if "error" in host:   # a host the probe could not reach: its copies are not counted
            unreached.append(f"{host['host']} ({host['error']})")
            continue
        for f in host["findings"]:
            if f["found"].startswith("could not be checked"):
                unreached.append(f"{host['host']}:{f['where']} (no permission)")
                continue
            copies.append({"host": host["host"], "where": f["where"], "found": f["found"]})
    unclassified = int(report.get("unclassified", {}).get("columns", 0))
    total = sum(classes.values())
    why = [f"Postgres sample {report.get('sample')} rows per large table; {estimated} of "
           f"{len(tables)} counts are estimates from samples, the rest exact"]
    if unclassified:
        why.append(f"{unclassified} content columns the manifest does not classify are not counted")
    if uncounted:
        why.append(f"{len(uncounted)} places could not be counted ({', '.join(uncounted)})")
    if not tables and uncounted:
        raise coverage.CoverageError(f"nothing could be counted: {len(uncounted)} places unread "
                                     f"({', '.join(uncounted)})")
    if unreached:
        why.append("copies not checked on " + ", ".join(unreached))
    status = "partial" if unclassified or uncounted or unreached else "ok"
    value = {"target": TARGET, "plaintext_values": total, "by_class": classes, "tables": tables,
             "copies": copies,
             "copies_by_host": {h["host"]: sum(1 for c in copies if c["host"] == h["host"])
                                for h in files if "error" not in h},
             "unclassified_columns": unclassified, "database": report.get("database")}
    return Value(value, status, total, as_of, "; ".join(why) + ".", SOURCE_JOB)


def ssh_probe(host: str, config: str = SSH_CONFIG,
              job: Optional[Callable[[Sequence[str]], Mapping[str, Any]]] = None
              ) -> Callable[[Sequence[str]], dict]:
    """``coverage.local_probe`` for every path on ``host`` in one ``file_probe`` job (the signed
    job protocol, docs/spark-protocol.md): each path is tested and at most its first 4 bytes
    read (hex), nothing else leaves or reaches the host. ``job``: a stand-in (paths -> the
    job's checked result envelope)."""
    def call(paths: Sequence[str]) -> Mapping[str, Any]:
        from integrations.spark_job_client import protocol
        proto = protocol()
        try:
            return proto.call(host, "file_probe", {"paths": list(paths)},
                              ssh=proto.ssh_base(config, ["-o", "ConnectTimeout=20"]), timeout=120)
        except proto.JobFailed as exc:
            raise coverage.CoverageError(f"{host}: file probe failed ({exc})") from exc

    def probe(paths: Sequence[str]) -> dict:
        res = (job or call)(paths)
        files = (res.get("result") or {}).get("files") if res.get("status") == "ok" else None
        if not isinstance(files, dict) or set(files) != set(paths):
            raise coverage.CoverageError(f"{host}: file probe failed (exit {res.get('exit_code')}, "
                                         f"{len(files or {})} of {len(paths)} answers)")
        out: dict = {}
        for p in paths:
            kind, head = files[p]["kind"], files[p]["head"]
            out[p] = (None if kind == "missing" else b"" if kind == "other"
                      else coverage.UNREADABLE if kind == "unreadable" else bytes.fromhex(head))
        return out
    return probe


def write(state_dir: Path, value: Value) -> Path:
    """The reading, atomically; readable by the API's group (the state dir's setgid group)."""
    path = Path(state_dir) / RELATIVE
    if not path.parent.is_dir():
        path.parent.mkdir(parents=True)
        os.chmod(path.parent, 0o2750)
    tmp = path.with_suffix(".tmp")
    tmp.write_text(json.dumps(value.to_json(), sort_keys=True))
    os.chmod(tmp, 0o640)
    os.replace(tmp, path)
    return path


def read(state_dir: Optional[Path]) -> Value:
    """The latest published meter for the Trust page."""
    if not state_dir:
        return Value(None, "not_run", why="no state directory on this server", source_job=SOURCE_JOB)
    path = Path(state_dir) / RELATIVE
    try:
        raw = json.loads(path.read_text())
    except FileNotFoundError:
        return Value(None, "not_run", why="the plaintext meter has not run on this server yet",
                     source_job=SOURCE_JOB)
    except (OSError, ValueError) as error:
        return Value(None, "failed", why=f"the meter's file cannot be read ({type(error).__name__})",
                     source_job=SOURCE_JOB)
    try:
        return parse(raw)
    except (TypeError, ValueError) as error:
        return Value(None, "failed", why=f"the meter's file is not an envelope ({error})",
                     source_job=SOURCE_JOB)


def main(argv: Optional[Sequence[str]] = None) -> int:
    ap = argparse.ArgumentParser(prog="python3 -m operating.crypto.plaintext_meter")
    sub = ap.add_subparsers(dest="cmd", required=True)
    m = sub.add_parser("measure")
    m.add_argument("--dsn", required=True)
    m.add_argument("--database", default="plx")
    m.add_argument("--sample", type=int, default=20000)
    m.add_argument("--full-below", type=int, default=200_000)
    m.add_argument("--out", type=Path, required=True)
    m.add_argument("--psql", default="psql")
    p = sub.add_parser("publish")
    p.add_argument("--state-dir", type=Path, required=True)
    p.add_argument("--report", type=Path)
    p.add_argument("--failed", help="publish a failed reading with this reason (the measure step failed)")
    p.add_argument("--spark-host", action="append", default=[])
    p.add_argument("--ssh-config", default=SSH_CONFIG)
    args = ap.parse_args(argv)
    if args.cmd == "measure":
        try:
            report = coverage.check(coverage.Db(args.dsn, args.psql), coverage.load(),
                                    database=args.database, sample=args.sample,
                                    full_below=args.full_below)
        except (coverage.CoverageError, subprocess.SubprocessError, OSError) as error:
            print(json.dumps({"status": "failed", "error": str(error)}))
            return 2
        report["measured_at"] = _now()
        args.out.write_text(json.dumps(report, sort_keys=True, default=str))
        print(f"measured: {len(report['findings'])} findings, sample {report['sample']}")
        return 0
    if args.failed or not args.report:
        why = args.failed or "no report to publish"
        write(args.state_dir, Value(None, "failed", as_of=_now(), why=why, source_job=SOURCE_JOB))
        print(f"published failed: {why}")
        return 1
    try:
        report = json.loads(args.report.read_text())
        manifest = coverage.load()
        files = [coverage.check_files(manifest, "box")]
        for host in args.spark_host:
            try:
                files.append(coverage.check_files(manifest, host, ssh_probe(host, args.ssh_config)))
            except (coverage.CoverageError, subprocess.SubprocessError, OSError) as error:
                print(f"{host}: {error}", file=sys.stderr)
                files.append({"host": host, "error": str(error)})
        value = summarise(report, files, report.get("measured_at") or _now())
    except (coverage.CoverageError, OSError, ValueError, subprocess.SubprocessError) as error:
        write(args.state_dir, Value(None, "failed", as_of=_now(), why=str(error),
                                    source_job=SOURCE_JOB))
        print(f"published failed: {error}", file=sys.stderr)
        return 1
    write(args.state_dir, value)
    print(json.dumps({"status": value.status, "plaintext_values": value.total,
                      "by_class": value.value["by_class"], "copies_by_host": value.value["copies_by_host"]}))
    return 0


if __name__ == "__main__":
    sys.exit(main())
