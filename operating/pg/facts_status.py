"""The last outcome of keeping the traverse facts (``ontology_delta._keep_facts``), kept beside
them so the ops check (``ops_health.pg_facts_check``) can say why they are absent: a failed
keep never stays in one process's report only (alarms reach a person, 12-14)."""

from __future__ import annotations

from datetime import datetime, timezone
import json
import os
from pathlib import Path
from typing import Any, Mapping

NAME = "keep-status.json"


def path() -> Path:
    """Beside the kept facts (``PLX_PG_FACTS_DIR``, as ``ontology_tools_traverse``)."""
    return Path(os.environ.get("PLX_PG_FACTS_DIR")
                or Path.home() / ".cache" / "plx" / "pg-facts") / NAME


def record(report: Mapping[str, Any], *, whole: bool) -> None:
    """Keep this keep's outcome: who (the follower reads in full, the cycle folds only),
    when, kept or not and why. A file that cannot be written is said on the report's
    ``facts_status_error`` by the caller (``OSError`` raised)."""
    target = path()
    target.parent.mkdir(parents=True, exist_ok=True, mode=0o700)
    body = {"at": datetime.now(timezone.utc).isoformat(), "by": "follower" if whole else "cycle",
            "kept": bool(report.get("facts_kept")), "error": report.get("facts_error"),
            "catch_up": report.get("facts_catch_up")}
    temp = target.with_name(f".{NAME}.{os.getpid()}.tmp")
    temp.write_text(json.dumps(body, sort_keys=True), encoding="utf-8")
    os.replace(temp, target)


def read() -> dict[str, Any] | None:
    """The last recorded outcome, None when none was recorded or it cannot be read."""
    try:
        found = json.loads(path().read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return None
    return found if isinstance(found, dict) else None
