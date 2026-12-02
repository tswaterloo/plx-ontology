#!/usr/bin/env python3
"""Real-workflow pre-deploy / post-deploy Pilot QA acceptance checker.

Verifies live production invariants in a few seconds using safe read-only
SQLite reads and lightweight local checks (no writes, no full-table PG scans):

1. Zero open blank ``"Prepared for you: "`` cards in ``autopilot.sqlite``.
2. Zero open automated ops / systemd / Power Automate bot cards in ``autopilot.sqlite``.
3. Zero open ``job_approval`` cards flooding Needs You while ``write-readiness.json``
   marks ``mc.approval_decide`` blocked.
4. Recent Ask answers (last 24h in ``work-log.sqlite``) have zero deterministic
   ``ask_cover.punt_flags()`` hits.
5. Live ``doc-style/templates.json`` exists, parses as valid JSON, and holds >0 templates.
6. ``write-readiness.json`` shows ``bc`` is ``ready-live`` and kill switch is off.
7. Core systemd services (``plx-api``, ``plx-app``) are active.
8. Capture freshness per source (``mail``, ``teams``, ``sharepoint``, ``bc``,
   ``meetings``) and ``meeting_transcript`` captured count.

Usage:
    python3 scripts/pilot_qa_gate.py --state-dir /data/plx-state [--json]
"""

from __future__ import annotations

import argparse
from dataclasses import asdict, dataclass, field
from datetime import datetime, timedelta, timezone
import json
from pathlib import Path
import re
import sqlite3
import subprocess
import sys
import time
from typing import Any, Callable, Iterable, Mapping

REPO_ROOT = Path(__file__).resolve().parent.parent
if str(REPO_ROOT) not in sys.path:
    sys.path.insert(0, str(REPO_ROOT))

DEFAULT_CORE_SOURCES = ("mail", "teams", "sharepoint", "bc", "meetings")
DEFAULT_SYSTEMD_UNITS = ("plx-api", "plx-app")

# Deterministic patterns identifying automated ops / systemd / Power Automate bot cards.
_BOT_SUBJECT_PATTERNS: tuple[tuple[str, re.Pattern[str]], ...] = (
    ("ops_alarm_tag", re.compile(r"\[[^\]]*\bops\]", re.IGNORECASE)),
    ("ops_still_open", re.compile(r"\bSTILL OPEN\b")),
    ("ops_severity_prefix", re.compile(r"\bOPEN\s+(?:high|critical|warning):", re.IGNORECASE)),
    ("ops_alarm_digest", re.compile(r"\balarm mails in one\b", re.IGNORECASE)),
    ("systemd_service_failed", re.compile(r"\.service\s*\(system\):\s*failed\b", re.IGNORECASE)),
    ("systemd_unit_failed", re.compile(r"\bcheck the failed\s+[a-z0-9._-]+\s+service\b", re.IGNORECASE)),
    ("power_automate_flow", re.compile(r"\b(?:power automate|microsoft flow)\b", re.IGNORECASE)),
    ("power_automate_subject", re.compile(r"\bone of your flows needs attention\b", re.IGNORECASE)),
)

_BOT_SENDER_PATTERNS: tuple[tuple[str, re.Pattern[str]], ...] = (
    ("noreply_sender", re.compile(r"\b(?:no-?reply|donotreply|alerts-noreply|azure-noreply)@", re.IGNORECASE)),
    ("daemon_sender", re.compile(r"\b(?:mailer-daemon|postmaster)@", re.IGNORECASE)),
    ("power_automate_sender", re.compile(r"\b(?:microsoftpowerplatform|flow-noreply|maccount)@", re.IGNORECASE)),
)

# Fallback deterministic Ask punt detector when operating.ask_cover is unavailable.
_FALLBACK_PUNT_PATTERNS: tuple[tuple[str, re.Pattern[str]], ...] = (
    ("only_titles_and_links", re.compile(r"\bonly titles and links\b", re.IGNORECASE)),
    ("did_not_open_file", re.compile(
        r"\b(?:didn['’]t|did not|cannot|can['’]t|unable to)\s+(?:open|read|inspect|view|access)\s+"
        r"(?:the\s+)?(?:pdf|file|attachment|document|spreadsheet|workbook|sharepoint file)\b",
        re.IGNORECASE,
    )),
    ("no_file_access", re.compile(
        r"\b(?:don['’]t|do not)\s+have\s+(?:direct\s+)?access\s+to\s+(?:the\s+)?"
        r"(?:pdf|file|attachment|document|sharepoint)\b",
        re.IGNORECASE,
    )),
    ("file_content_unavailable", re.compile(
        r"\b(?:sharepoint|attachment|file|pdf)\s+content(?:s)?\s+(?:is|are)\s+not\s+available\b",
        re.IGNORECASE,
    )),
    ("ask_user_to_paste", re.compile(
        r"\bplease\s+(?:paste|copy|upload|provide)\s+the\s+(?:contents?|text)\s+of\s+the\s+"
        r"(?:pdf|file|attachment|document)\b",
        re.IGNORECASE,
    )),
)


@dataclass(frozen=True)
class CheckResult:
    name: str
    status: str  # "PASS", "FAIL", "WARN"
    summary: str
    critical: bool = True
    details: dict[str, Any] = field(default_factory=dict)

    def to_dict(self) -> dict[str, Any]:
        return asdict(self)


def _utc_now(now: datetime | None = None) -> datetime:
    if now is None:
        return datetime.now(timezone.utc)
    return now.astimezone(timezone.utc) if now.tzinfo else now.replace(tzinfo=timezone.utc)


def _parse_iso(raw: Any) -> datetime | None:
    if not isinstance(raw, str) or not raw.strip():
        return None
    text = raw.strip().replace("Z", "+00:00")
    try:
        dt = datetime.fromisoformat(text)
    except ValueError:
        return None
    return dt.astimezone(timezone.utc) if dt.tzinfo else dt.replace(tzinfo=timezone.utc)


def _open_ro(path: Path) -> sqlite3.Connection:
    uri = f"file:{path.resolve()}?mode=ro"
    conn = sqlite3.connect(uri, uri=True, timeout=5.0)
    conn.execute("PRAGMA query_only = ON")
    return conn


def _find_first(state_dir: Path, rel_paths: Iterable[str]) -> Path | None:
    for rel in rel_paths:
        p = state_dir / rel
        if p.is_file():
            return p
    return None


def _is_blank_prepared_title(title: Any) -> bool:
    if not isinstance(title, str):
        return True
    stripped = title.strip()
    if not stripped:
        return True
    low = stripped.casefold()
    if low == "prepared for you:":
        return True
    if low.startswith("prepared for you:"):
        return not stripped[len("prepared for you:"):].strip()
    return False


def _detect_bot_reasons(title: str, body_json: str) -> list[str]:
    reasons: list[str] = []
    happened: Mapping[str, Any] = {}
    if isinstance(body_json, str) and body_json.strip():
        try:
            parsed = json.loads(body_json)
            if isinstance(parsed, Mapping) and isinstance(parsed.get("happened"), Mapping):
                happened = parsed["happened"]
        except ValueError:
            pass
    subject = str(happened.get("subject") or "")
    sender = str(happened.get("from") or happened.get("sender") or "")
    combined_text = f"{title}\n{subject}"
    for code, rx in _BOT_SUBJECT_PATTERNS:
        if rx.search(combined_text):
            reasons.append(code)
    for code, rx in _BOT_SENDER_PATTERNS:
        if sender and rx.search(sender):
            reasons.append(code)
    return sorted(set(reasons))


def punt_flags(text: str) -> list[str]:
    """Deterministic Ask file/attachment punt detector.

    Delegates to ``operating.ask_cover.punt_flags`` when available and also
    applies the built-in fallback patterns so the checker works standalone.
    """
    if not isinstance(text, str) or not text.strip():
        return []
    flags: set[str] = set()
    try:
        from operating import ask_cover  # type: ignore[attr-defined]
    except Exception:
        ask_cover = None
    if ask_cover is not None and callable(getattr(ask_cover, "punt_flags", None)):
        raw = ask_cover.punt_flags(text)
        if isinstance(raw, Mapping):
            flags.update(str(k) for k, v in raw.items() if v)
        elif isinstance(raw, Iterable) and not isinstance(raw, (str, bytes)):
            flags.update(str(x) for x in raw if x)
    for code, rx in _FALLBACK_PUNT_PATTERNS:
        if rx.search(text):
            flags.add(code)
    return sorted(flags)


def _read_write_readiness(state_dir: Path) -> tuple[Path | None, dict[str, Any] | None, str | None]:
    path = _find_first(state_dir, ("autopilot/write-readiness.json", "autopilot-write/write-readiness.json"))
    if path is None:
        return None, None, "write-readiness.json not found"
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError) as exc:
        return path, None, f"unreadable write-readiness.json: {type(exc).__name__}"
    if not isinstance(data, dict):
        return path, None, "write-readiness.json root is not an object"
    return path, data, None


def check_blank_prepared_cards(state_dir: Path) -> CheckResult:
    db_path = _find_first(state_dir, ("autopilot/autopilot.sqlite", "autopilot.sqlite"))
    if db_path is None:
        return CheckResult("autopilot_blank_cards", "FAIL", "autopilot.sqlite not found")
    conn = _open_ro(db_path)
    try:
        rows = conn.execute(
            "SELECT item_id, title FROM items WHERE state = 'open'"
        ).fetchall()
    except sqlite3.Error as exc:
        return CheckResult("autopilot_blank_cards", "FAIL", f"sqlite error: {exc}")
    finally:
        conn.close()
    blank = [item_id for item_id, title in rows if _is_blank_prepared_title(title)]
    if blank:
        return CheckResult(
            "autopilot_blank_cards",
            "FAIL",
            f"{len(blank)} open blank 'Prepared for you:' card(s) found",
            details={"open_total": len(rows), "blank_count": len(blank), "sample_item_ids": blank[:10]},
        )
    return CheckResult(
        "autopilot_blank_cards",
        "PASS",
        f"0 open blank 'Prepared for you:' cards ({len(rows)} open total)",
        details={"open_total": len(rows), "blank_count": 0},
    )


def check_automated_bot_cards(state_dir: Path) -> CheckResult:
    db_path = _find_first(state_dir, ("autopilot/autopilot.sqlite", "autopilot.sqlite"))
    if db_path is None:
        return CheckResult("autopilot_bot_cards", "FAIL", "autopilot.sqlite not found")
    conn = _open_ro(db_path)
    try:
        rows = conn.execute(
            "SELECT item_id, title, body FROM items WHERE state = 'open'"
        ).fetchall()
    except sqlite3.Error as exc:
        return CheckResult("autopilot_bot_cards", "FAIL", f"sqlite error: {exc}")
    finally:
        conn.close()
    hits: list[dict[str, Any]] = []
    for item_id, title, body in rows:
        reasons = _detect_bot_reasons(title or "", body or "")
        if reasons:
            hits.append({"item_id": item_id, "reasons": reasons})
    if hits:
        return CheckResult(
            "autopilot_bot_cards",
            "FAIL",
            f"{len(hits)} open automated ops/systemd/Power Automate bot card(s) found",
            details={"bot_count": len(hits), "samples": hits[:10]},
        )
    return CheckResult(
        "autopilot_bot_cards",
        "PASS",
        f"0 open automated bot cards ({len(rows)} open total)",
        details={"bot_count": 0, "open_total": len(rows)},
    )


def check_blocked_mc_approvals(state_dir: Path) -> CheckResult:
    path, readiness, err = _read_write_readiness(state_dir)
    if err or readiness is None:
        return CheckResult("mc_blocked_approvals", "FAIL", err or "write-readiness unavailable")
    systems = readiness.get("systems") if isinstance(readiness.get("systems"), Mapping) else {}
    mc = systems.get("mc") if isinstance(systems.get("mc"), Mapping) else {}
    approval_decide = str(mc.get("approval_decide") or "")
    mc_blocked = approval_decide.strip().casefold().startswith("blocked")

    db_path = _find_first(state_dir, ("autopilot/autopilot.sqlite", "autopilot.sqlite"))
    if db_path is None:
        return CheckResult("mc_blocked_approvals", "FAIL", "autopilot.sqlite not found")
    conn = _open_ro(db_path)
    try:
        rows = conn.execute(
            "SELECT item_id FROM items WHERE state = 'open' AND autopilot = 'job_approval'"
        ).fetchall()
    except sqlite3.Error as exc:
        return CheckResult("mc_blocked_approvals", "FAIL", f"sqlite error: {exc}")
    finally:
        conn.close()
    ids = [r[0] for r in rows]
    if mc_blocked and ids:
        return CheckResult(
            "mc_blocked_approvals",
            "FAIL",
            f"{len(ids)} open job_approval card(s) while mc.approval_decide is blocked",
            details={
                "mc_approval_decide": approval_decide,
                "open_job_approval_count": len(ids),
                "sample_item_ids": ids[:10],
                "readiness_path": str(path),
            },
        )
    return CheckResult(
        "mc_blocked_approvals",
        "PASS",
        f"0 blocked job_approval spam cards (mc_blocked={mc_blocked}, open={len(ids)})",
        details={"mc_blocked": mc_blocked, "open_job_approval_count": len(ids)},
    )


def _extract_ask_text(detail_raw: Any) -> str:
    if not isinstance(detail_raw, str) or not detail_raw.strip():
        return ""
    try:
        parsed = json.loads(detail_raw)
    except ValueError:
        return detail_raw
    if not isinstance(parsed, Mapping):
        return ""
    parts: list[str] = []
    for key in ("direct_answer", "answer", "summary", "text", "reply"):
        val = parsed.get(key)
        if isinstance(val, str) and val.strip():
            parts.append(val)
    return "\n".join(parts)


def check_recent_ask_punts(
    state_dir: Path,
    *,
    window_hours: float = 24.0,
    now: datetime | None = None,
    punt_detector: Callable[[str], Iterable[str]] = punt_flags,
) -> CheckResult:
    db_path = _find_first(state_dir, ("work-log/work-log.sqlite", "work-log.sqlite"))
    if db_path is None:
        return CheckResult("ask_recent_punts", "FAIL", "work-log.sqlite not found")
    cutoff = _utc_now(now) - timedelta(hours=window_hours)
    conn = _open_ro(db_path)
    try:
        rows = conn.execute(
            "SELECT seq, at, detail FROM event WHERE kind = 'ask' AND verb = 'asked' ORDER BY seq DESC LIMIT 500"
        ).fetchall()
    except sqlite3.Error as exc:
        return CheckResult("ask_recent_punts", "FAIL", f"sqlite error: {exc}")
    finally:
        conn.close()
    scanned = 0
    hits: list[dict[str, Any]] = []
    for seq, at, detail in rows:
        ts = _parse_iso(at)
        if ts is None or ts < cutoff:
            continue
        scanned += 1
        answer_text = _extract_ask_text(detail)
        flags = sorted(set(str(f) for f in punt_detector(answer_text) if f))
        if flags:
            hits.append({"seq": seq, "at": at, "flags": flags})
    if hits:
        return CheckResult(
            "ask_recent_punts",
            "FAIL",
            f"{len(hits)}/{scanned} Ask answer(s) in last {window_hours:g}h hit punt_flags",
            details={"scanned": scanned, "hit_count": len(hits), "samples": hits[:10]},
        )
    return CheckResult(
        "ask_recent_punts",
        "PASS",
        f"0 punt_flags hits across {scanned} Ask answer(s) in last {window_hours:g}h",
        details={"scanned": scanned, "hit_count": 0},
    )


def check_doc_style_templates(state_dir: Path) -> CheckResult:
    path = state_dir / "doc-style" / "templates.json"
    if not path.is_file():
        return CheckResult("doc_style_templates", "FAIL", f"{path} not found")
    try:
        doc = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError) as exc:
        return CheckResult("doc_style_templates", "FAIL", f"invalid templates.json: {type(exc).__name__}")
    templates = doc.get("templates") if isinstance(doc, Mapping) else doc
    if not isinstance(templates, list) or len(templates) == 0:
        return CheckResult("doc_style_templates", "FAIL", "templates.json contains 0 templates")
    return CheckResult(
        "doc_style_templates",
        "PASS",
        f"templates.json valid ({len(templates)} templates)",
        details={"template_count": len(templates), "schema": doc.get("schema") if isinstance(doc, Mapping) else None},
    )


def check_write_readiness_bc(state_dir: Path) -> CheckResult:
    path, readiness, err = _read_write_readiness(state_dir)
    if err or readiness is None:
        return CheckResult("write_readiness_bc", "FAIL", err or "write-readiness unavailable")
    if readiness.get("killed") is True:
        return CheckResult("write_readiness_bc", "FAIL", "write-readiness kill switch is enabled")
    systems = readiness.get("systems") if isinstance(readiness.get("systems"), Mapping) else {}
    bc = systems.get("bc") if isinstance(systems.get("bc"), Mapping) else {}
    status = bc.get("status")
    if status != "ready-live":
        return CheckResult(
            "write_readiness_bc",
            "FAIL",
            f"bc write status is {status!r}, expected 'ready-live'",
            details={"status": status, "missing": bc.get("missing", []), "path": str(path)},
        )
    return CheckResult(
        "write_readiness_bc",
        "PASS",
        "bc write-readiness is ready-live (killed=false)",
        details={"status": status, "checked_at": readiness.get("checked_at")},
    )


def check_systemd_units(
    units: Iterable[str] = DEFAULT_SYSTEMD_UNITS,
    *,
    runner: Callable[[list[str]], subprocess.CompletedProcess[str]] | None = None,
) -> CheckResult:
    unit_list = list(units)
    run = runner or (lambda cmd: subprocess.run(cmd, capture_output=True, text=True, timeout=3.0, check=False))
    states: dict[str, str] = {}
    inactive: list[str] = []
    for unit in unit_list:
        try:
            proc = run(["systemctl", "is-active", unit])
            state = (proc.stdout or proc.stderr or "").strip() or f"exit:{proc.returncode}"
        except Exception as exc:
            state = f"error:{type(exc).__name__}"
        states[unit] = state
        if state != "active":
            inactive.append(f"{unit}={state}")
    if inactive:
        return CheckResult(
            "systemd_services",
            "FAIL",
            f"inactive unit(s): {', '.join(inactive)}",
            details={"units": states},
        )
    return CheckResult(
        "systemd_services",
        "PASS",
        f"all required services active ({', '.join(unit_list)})",
        details={"units": states},
    )


def check_capture_freshness(
    state_dir: Path,
    *,
    sources: Iterable[str] = DEFAULT_CORE_SOURCES,
    max_stale_hours: float = 6.0,
    require_transcripts: bool = False,
    now: datetime | None = None,
) -> CheckResult:
    ref_now = _utc_now(now)
    host_db = state_dir / "host" / "host.sqlite"
    if not host_db.is_file():
        return CheckResult("capture_freshness", "FAIL", f"{host_db} not found")
    conn = _open_ro(host_db)
    try:
        rows = conn.execute(
            "SELECT source, captured_at, attempted_at, complete, error FROM source_state"
        ).fetchall()
    except sqlite3.Error as exc:
        return CheckResult("capture_freshness", "FAIL", f"sqlite error: {exc}")
    finally:
        conn.close()
    by_source = {
        src: {"captured_at": cap, "attempted_at": att, "complete": bool(comp), "error": err}
        for src, cap, att, comp, err in rows
    }
    stale: list[str] = []
    ages_min: dict[str, float | None] = {}
    for src in sources:
        info = by_source.get(src)
        if not info or not info.get("captured_at"):
            stale.append(f"{src}=missing")
            ages_min[src] = None
            continue
        ts = _parse_iso(info["captured_at"])
        if ts is None:
            stale.append(f"{src}=invalid_ts")
            ages_min[src] = None
            continue
        age_hours = max(0.0, (ref_now - ts).total_seconds() / 3600.0)
        ages_min[src] = round(age_hours * 60.0, 1)
        if age_hours > max_stale_hours:
            stale.append(f"{src}={age_hours:.1f}h")

    # Read meeting_transcript count from meetings-capture/capture.db (indexed scan).
    transcript_count: int | None = None
    meetings_db = state_dir / "meetings-capture" / "capture.db"
    if meetings_db.is_file():
        mconn = _open_ro(meetings_db)
        try:
            transcript_count = int(mconn.execute(
                "SELECT count(*) FROM versions "
                "WHERE kind = 'meeting_transcript' AND superseded_at IS NULL "
                "AND missing_from_source_since IS NULL"
            ).fetchone()[0])
        except sqlite3.Error:
            transcript_count = None
        finally:
            mconn.close()

    details = {
        "source_age_minutes": ages_min,
        "max_stale_hours": max_stale_hours,
        "meeting_transcripts_count": transcript_count,
    }
    if stale:
        return CheckResult(
            "capture_freshness",
            "FAIL",
            f"stale/missing capture source(s): {', '.join(stale)} (transcripts={transcript_count})",
            details=details,
        )
    if require_transcripts and (transcript_count is None or transcript_count == 0):
        return CheckResult(
            "capture_freshness",
            "FAIL",
            "meeting_transcripts count is 0 (Teams Application Access Policy required)",
            details=details,
        )
    if transcript_count == 0:
        return CheckResult(
            "capture_freshness",
            "WARN",
            f"core sources fresh (<={max_stale_hours:g}h), but meeting_transcripts=0",
            critical=False,
            details=details,
        )
    return CheckResult(
        "capture_freshness",
        "PASS",
        f"core sources fresh (<={max_stale_hours:g}h), meeting_transcripts={transcript_count}",
        details=details,
    )


def run_gate(
    state_dir: Path,
    *,
    skip_systemd: bool = False,
    ask_window_hours: float = 24.0,
    max_stale_hours: float = 6.0,
    require_transcripts: bool = False,
    now: datetime | None = None,
    systemd_runner: Callable[[list[str]], subprocess.CompletedProcess[str]] | None = None,
    punt_detector: Callable[[str], Iterable[str]] = punt_flags,
) -> dict[str, Any]:
    started = time.monotonic()
    results: list[CheckResult] = [
        check_blank_prepared_cards(state_dir),
        check_automated_bot_cards(state_dir),
        check_blocked_mc_approvals(state_dir),
        check_recent_ask_punts(
            state_dir, window_hours=ask_window_hours, now=now, punt_detector=punt_detector,
        ),
        check_doc_style_templates(state_dir),
        check_write_readiness_bc(state_dir),
        check_capture_freshness(
            state_dir,
            max_stale_hours=max_stale_hours,
            require_transcripts=require_transcripts,
            now=now,
        ),
    ]
    if not skip_systemd:
        results.append(check_systemd_units(runner=systemd_runner))
    failed = [r for r in results if r.status == "FAIL" and r.critical]
    warned = [r for r in results if r.status == "WARN"]
    elapsed_ms = round((time.monotonic() - started) * 1000.0, 1)
    return {
        "ok": len(failed) == 0,
        "state_dir": str(state_dir),
        "checked_at": _utc_now(now).isoformat(),
        "elapsed_ms": elapsed_ms,
        "passed": sum(1 for r in results if r.status == "PASS"),
        "warned": len(warned),
        "failed": len(failed),
        "checks": [r.to_dict() for r in results],
    }


def format_table(report: Mapping[str, Any]) -> str:
    lines = [
        f"Pilot QA Acceptance Report ({report['state_dir']}) — "
        f"{'PASS' if report['ok'] else 'FAIL'} "
        f"[pass={report['passed']} warn={report['warned']} fail={report['failed']} "
        f"elapsed={report['elapsed_ms']}ms]",
        "-" * 96,
        f"{'CHECK':<26} {'STATUS':<8} SUMMARY",
        "-" * 96,
    ]
    for chk in report["checks"]:
        lines.append(f"{chk['name']:<26} {chk['status']:<8} {chk['summary']}")
    lines.append("-" * 96)
    return "\n".join(lines)


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="Run live Pilot QA acceptance checks.")
    parser.add_argument("--state-dir", required=True, help="Workbench state directory (e.g. /data/plx-state)")
    parser.add_argument("--json", action="store_true", dest="as_json", help="Emit machine-readable JSON")
    parser.add_argument("--skip-systemd", action="store_true", help="Skip systemctl is-active checks")
    parser.add_argument("--ask-window-hours", type=float, default=24.0, help="Lookback window for Ask punts")
    parser.add_argument("--max-stale-hours", type=float, default=6.0, help="Max capture age in hours")
    parser.add_argument("--require-transcripts", action="store_true", help="Fail if meeting_transcripts == 0")
    args = parser.parse_args(argv)

    report = run_gate(
        Path(args.state_dir),
        skip_systemd=args.skip_systemd,
        ask_window_hours=args.ask_window_hours,
        max_stale_hours=args.max_stale_hours,
        require_transcripts=args.require_transcripts,
    )
    if args.as_json:
        print(json.dumps(report, indent=2, sort_keys=True))
    else:
        print(format_table(report))
    return 0 if report["ok"] else 1


if __name__ == "__main__":
    raise SystemExit(main())
