"""Write the continuous-ingest host config from a cycle-mode one (``operating.host serve``).

    python3 scripts/ingest_continuous_config.py --from COLD.json --out CONTINUOUS.json \\
        [--priority-mailbox ADDRESS ...]

Same sources, scopes, audiences and budgets as ``--from`` (the Portal's except its relation
list: every served relation the mirror audience grants is captured); what changes is how they run
(``operating.ingest_forever.Continuous``): every source in its own loop, all at once
(``max_parallel`` one per source), each re-run ``min_interval_seconds`` after it ends
(:data:`CADENCE`), and nothing built (``ingest.builds`` ``off``: the row deltas keep
Postgres current, docs/no-builds.md). One writer per store still: each source is one
capture process writing its own store, and the host alone writes its ledger.

``--priority-mailbox`` (repeatable, in order): the mailboxes the mail capture reads first
(``integrations.capture_mail.MailPriority``); the mail scope is then written beside
``--out`` as ``<out stem>.mail-scope.json`` with that ``priority`` section. Addresses stay in
the deployment's own files, never in Git. Prints the paths written, nothing else.
"""

from __future__ import annotations

import argparse
import json
from pathlib import Path
import sys

# Seconds between the end of one run of a source and the start of its next. Mail and
# SharePoint run back to back (each run resumes from its cursors); Teams 2 minutes after its
# last run (a run, census included, was 285-360 s and 2,300 requests on 2026-11-13: a chat
# message reaches the autopilot's fast feed about 4 min after it is sent at the median,
# against 57 min at 30 min plus the build hold), its member lists re-read each run; the
# rest follow their upstream's pace, except the Portal: 20 minutes after its last run
# (a run is ~25 min), so it makes progress within its 1 h freshness target (owner 11-13),
# and Mission Control: 2 minutes after its last run, its fast poll (``fast_poll_seconds``)
# re-listing every 90 s of a run, so a question or approval asked in MC reaches the
# Autopilot within minutes (a run reads one request at a time: no more MC load at once,
# only less idle time between runs).
CADENCE = {"mail": 60, "sharepoint": 60, "teams": 120, "bc": 1800, "portal": 1200,
           "mc": 120, "sharepoint_lists": 3600, "meetings": 1800}


# The checkout this script runs from: a file of it is written ``repo:<path>``, which the
# host resolves against the code it runs (its release), never against this checkout
# (``operating.ingest_forever.config_path``; 12-15: absolute paths into the main checkout
# kept a deployed scope fix from ever reaching the SharePoint capture).
REPO = Path(__file__).resolve().parents[1]


def config_value(base: Path, value: str) -> str:
    """A config path: ``repo:<path>`` for a file of this repository, else absolute."""
    if value.startswith("repo:"):
        return value
    path = (base / value).resolve()
    if REPO in path.parents:
        return "repo:" + path.relative_to(REPO).as_posix()
    return str(path)


def local_path(value: str) -> Path:
    """Where a written config path is in this checkout (to read it here)."""
    return REPO / value[len("repo:"):] if value.startswith("repo:") else Path(value)


def continuous(document: dict, base: Path) -> dict:
    """The continuous config of a cycle-mode ``plx-host-config/v1`` document: paths made
    ``repo:`` (a file of this repository) or absolute against ``base`` (the source file's
    directory), every capture section given its cadence, ingest set to run every source at
    once and build from snapshots."""
    out = json.loads(json.dumps(document))
    for key in ("capture_audience", "mirror_audience"):
        if isinstance(out.get(key), str):
            out[key] = config_value(base, out[key])
    for name, seconds in CADENCE.items():
        section = out.get(name)
        if not isinstance(section, dict):
            continue
        for key in ("scope", "live_audience", "registry", "audience"):
            if isinstance(section.get(key), str):
                section[key] = config_value(base, section[key])
        section.setdefault("min_interval_seconds", seconds)
    portal = out.get("portal")
    if isinstance(portal, dict):
        # Served by default: the capture reads every relation the Portal catalog serves
        # that the mirror audience grants (its exact and family denials are the one list of
        # what is never captured), so a relation the Portal adds is captured without a
        # config edit. A hand list fell behind: 248 of 1,178 served relations on 2026-12-04.
        portal.pop("relations", None)
    ingest = dict(out.get("ingest") or {})
    configured = sum(1 for name in CADENCE if isinstance(out.get(name), dict))
    ingest.pop("build_inputs", None)
    ingest.update({"mode": "capture_clis", "max_parallel": max(1, min(8, configured)),
                   "builds": "off"})
    ingest.setdefault("grace_seconds", 900)
    out["ingest"] = ingest
    out["note"] = ("Continuous ingest (scripts/ingest_continuous_config.py): every source in "
                   "its own loop at once, nothing built; written from a cycle-mode config. "
                   + str(out.get("note", "")))
    return out


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument("--from", dest="source", required=True, type=Path)
    parser.add_argument("--out", required=True, type=Path)
    parser.add_argument("--priority-mailbox", action="append", default=[])
    args = parser.parse_args(argv)
    document = json.loads(args.source.read_text(encoding="utf-8"))
    out = continuous(document, args.source.resolve().parent)
    written = [args.out]
    mail = out.get("mail")
    if args.priority_mailbox:
        if not isinstance(mail, dict) or not mail.get("scope"):
            print(json.dumps({"error": "mail_scope_not_configured"}), file=sys.stderr)
            return 2
        scope = json.loads(local_path(mail["scope"]).read_text(encoding="utf-8"))
        scope["priority"] = {**(scope.get("priority") or {}),
                             "mailboxes": list(dict.fromkeys(args.priority_mailbox))}
        target = args.out.with_name(args.out.stem + ".mail-scope.json")
        target.write_text(json.dumps(scope, indent=1) + "\n", encoding="utf-8")
        target.chmod(0o600)
        mail["scope"] = str(target.resolve())
        written.append(target)
    args.out.write_text(json.dumps(out, indent=1) + "\n", encoding="utf-8")
    args.out.chmod(0o600)
    print(json.dumps({"written": [str(p) for p in written]}))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
