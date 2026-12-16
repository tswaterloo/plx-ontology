"""The model logins the Workbench's own jobs run on: whether each still works, said to a person.

Autopilot, the alert judge, the readings and the classifiers call ``claude -p`` on one
access-token-only config (``PLX_CHAT_ASK_CLAUDE_HOME``, default
``/var/lib/plx-autopilot/claude-home``). That config has no refresh token: a root job
(``plx-claude-cred-sync``) copies the operator account's current access token into it. On
2026-12-09 the copy had stopped, the token expired, and every model call of those jobs
failed quietly (they return "no answer", they do not crash) until a person noticed.

Two readings, both alarmed (``ops_alarms`` checks ``claude_login:*``):

* ``token_state`` / ``token_checks``: the access token's own expiry in each home, read from
  the credentials file (never the token). Past its expiry by ``GRACE_MINUTES`` is a breach:
  nothing renewed it.
* ``probe`` (``python3 -m operating.claude_logins probe --state-dir S``, hourly by
  ``plx-claude-login-probe.timer``): one one-word Haiku call on the product home exactly as
  the jobs make it. A token that is unexpired but revoked or rejected shows only here. The
  verdict (ok, seconds, a class name) is kept in ``<S>/claude-logins/status.json``; never a
  prompt, a reply or a token.

Stdlib only.
"""
from __future__ import annotations

import argparse
from datetime import datetime, timedelta, timezone
import json
import os
from pathlib import Path
import re
import subprocess
import sys
import time
from typing import Any, Callable, Mapping, Optional

from . import ops_health
from .claude_failures import AUTH_TEXT, HTTP_STATUS, LIMIT_TEXT, provider_code
from .ops_health import Check, _check

HOME_ENV = "PLX_CHAT_ASK_CLAUDE_HOME"
SOURCE_ENV = "PLX_CLAUDE_SOURCE_HOME"
DEFAULT_PRODUCT_HOME = "/var/lib/plx-autopilot/claude-home"
BINARY = "/usr/local/bin/claude"
GRACE_MINUTES = 20            # past its expiry this long and nothing has renewed it
PROBE_STALE_MINUTES = 180     # the hourly probe has not reported for this long
PROBE_SECONDS = 90.0
STATUS_DIR, STATUS = "claude-logins", "status.json"
KEEP_RUNS = 12


def homes(environ: Mapping[str, str]) -> list[tuple[str, Path, str]]:
    """``(label, home, role)``: the product home the jobs run on, and the operator home
    the sync copies it from."""
    product = Path(environ.get(HOME_ENV) or DEFAULT_PRODUCT_HOME)
    source = Path(environ.get(SOURCE_ENV) or (Path(environ.get("HOME") or Path.home())))
    return [("product", product, "the model login of autopilot, alerts and readings"),
            ("source", source, "the operator login the product's token is copied from")]


def token_state(home: Path, now: datetime) -> dict[str, Any]:
    """``{"readable": bool, "minutes_left": float|None, "has_refresh": bool}`` of one home."""
    try:
        held = json.loads((home / ".claude" / ".credentials.json").read_text())
        oauth = held["claudeAiOauth"]
        expires = datetime.fromtimestamp(float(oauth["expiresAt"]) / 1000.0, timezone.utc)
        return {"readable": True,
                "minutes_left": round((expires - now).total_seconds() / 60.0, 1),
                "has_refresh": bool(oauth.get("refreshToken"))}
    except (OSError, ValueError, KeyError, TypeError):
        return {"readable": False, "minutes_left": None, "has_refresh": False}


def _span(minutes: float) -> str:
    minutes = abs(minutes)
    return f"{round(minutes)} min" if minutes < 120 else f"{round(minutes / 60)} h"


def token_checks(now: datetime, environ: Mapping[str, str]) -> list[Check]:
    out: list[Check] = []
    for label, home, role in homes(environ):
        state = token_state(home, now)
        name = f"claude_login:{label}"
        if not state["readable"]:
            # the alarm user cannot read it (or it is gone): said, never assumed fine
            check = _check(name, None, GRACE_MINUTES, True, "min",
                           f"{role}: the login file of {home} is missing or unreadable")
        else:
            left = state["minutes_left"]
            breach = left < -GRACE_MINUTES
            check = _check(name, left, -GRACE_MINUTES, breach, "min",
                           f"{role}: access token expired {_span(left)} ago and nothing has "
                           "renewed it; every model call on it fails" if breach else
                           f"{role}: access token valid for {_span(left)}")
        check["level"] = "critical" if label == "product" else "high"
        out.append(check)
    return out


def _status_path(state: Path) -> Path:
    return state / STATUS_DIR / STATUS


def probe_checks(state: Path, now: datetime) -> list[Check]:
    name = "claude_login_probe"
    try:
        held = json.loads(_status_path(state).read_text())
        runs = [r for r in held.get("runs") or () if isinstance(r, dict)]
    except (OSError, ValueError, AttributeError):
        runs = []
    if not runs:
        check = _check(name, None, PROBE_STALE_MINUTES, True, "min",
                       "no live model-login probe has run: a revoked login would go unseen "
                       "(plx-claude-login-probe.timer)")
        check["level"] = "high"
        return [check]
    age = ops_health._minutes(now, ops_health._parse(runs[0].get("at")))
    if age is None or age > PROBE_STALE_MINUTES:
        check = _check(name, age, PROBE_STALE_MINUTES, True, "min",
                       "the live model-login probe last ran "
                       + ("never" if age is None else f"{_span(age)} ago")
                       + " (hourly)")
        check["level"] = "high"
        return [check]
    failed = [r for r in runs[:2] if not r.get("ok")]
    breach = len(runs) >= 2 and len(failed) == 2 or (len(runs) == 1 and bool(failed))
    newest = runs[0]
    check = _check(name, len(failed), 2, breach, "runs",
                   f"live model-login call: {'ok' if newest.get('ok') else 'FAILED'} "
                   f"({newest.get('verdict')}, {newest.get('seconds')} s); "
                   f"{len(failed)} of the last {min(2, len(runs))} runs failed")
    check["level"] = "critical"
    return [check]


def login_checks(state: Path, now: datetime, environ: Mapping[str, str]) -> list[Check]:
    from . import model_account
    return (token_checks(now, environ) + probe_checks(state, now)
            + model_account.checks(now, environ))


# ---- the probe -----------------------------------------------------------------------

_VERDICTS = {"authentication": "login_rejected", "rate_limit": "rate_limited",
             "account": "model_error"}


def _diagnostic(value: Any) -> Optional[str]:
    """Read only diagnostic fields, including an API error embedded in CLI text."""
    if isinstance(value, dict):
        code = provider_code(value) or provider_code({"error": value})
        if code:
            return _VERDICTS[code]
        for key in ("error", "api_error", "message", "result", "errors"):
            if verdict := _diagnostic(value.get(key)):
                return verdict
    elif isinstance(value, list):
        for entry in value:
            if verdict := _diagnostic(entry):
                return verdict
    elif isinstance(value, str):
        # A prefixed JSON error may carry request IDs, usage and timing as well.
        message, brace, body = value.partition("{")
        if brace:
            try:
                detail, _ = json.JSONDecoder().raw_decode(brace + body)
            except ValueError:
                detail = None
            if verdict := _diagnostic(detail):
                return verdict
        if match := HTTP_STATUS.search(message):
            return "rate_limited" if match[1] == "429" else "login_rejected"
        if LIMIT_TEXT.search(message):
            return "rate_limited"
        if AUTH_TEXT.search(message) or re.search(r"\b(?:token|login) (?:was )?revoked\b",
                                                  message, re.I):
            return "login_rejected"
    return None


def _verdict(reply: Any, stderr: str) -> tuple[bool, str]:
    """(worked, a short class name); never the reply's words."""
    data = reply if isinstance(reply, dict) else {}
    failed = data.get("is_error") or data.get("error") or data.get("api_error") or provider_code(data)
    if not failed and isinstance(data.get("result"), str) and data["result"].strip():
        return True, "ok"
    return False, _diagnostic(data) or _diagnostic(stderr) or "model_error"


def probe(environ: Mapping[str, str], *, run: Optional[Callable[..., Any]] = None,
          clock: Callable[[], float] = time.monotonic) -> dict[str, Any]:
    """One one-word Haiku call on the product home, as the jobs make theirs."""
    from . import chat_ask_model as cam
    from . import humanize, model_ledger
    from .agent_environment import agent_environment
    run = run or subprocess.run
    exe = environ.get(cam.BINARY_ENV) or cam.BINARY
    home = environ.get(HOME_ENV) or DEFAULT_PRODUCT_HOME
    started = clock()
    if not cam.credential_path_safe(exe, home):
        return {"ok": False, "verdict": "config_unsafe", "seconds": 0.0}
    argv = [exe, "-p", "--setting-sources", "", "--tools", "", "--no-session-persistence",
            "--max-turns", "1", "--output-format", "json", "--model", "haiku"]
    try:
        env = dict(agent_environment(environ))
        env["HOME"] = home
        env["CLAUDE_CONFIG_DIR"] = os.path.join(home, ".claude")
        from operating.card_text import run_model   # the one masked model entry
        done = run_model(argv, runner=run, input="Reply with the single word: ok", capture_output=True,
                   text=True, timeout=PROBE_SECONDS, env=env, cwd=humanize.neutral_dir(),
                   start_new_session=True)
        try:
            reply = json.loads(done.stdout or "{}")
        except ValueError:
            reply = None
        ok, verdict = _verdict(reply, done.stderr or "")
    except subprocess.TimeoutExpired:
        ok, verdict = False, "timeout"
    except OSError as exc:
        ok, verdict = False, f"cannot_run:{type(exc).__name__}"
    seconds = round(clock() - started, 1)
    from .model_account import PIN_ENV
    model_ledger.record("login_probe", seconds=seconds, ok=ok,
                        reason=None if ok else verdict, account=environ.get(PIN_ENV))
    return {"ok": ok, "verdict": verdict, "seconds": seconds}


def write_status(state: Path, result: Mapping[str, Any], now: datetime) -> dict[str, Any]:
    target = _status_path(state)
    target.parent.mkdir(parents=True, exist_ok=True, mode=0o755)
    try:
        runs = list(json.loads(target.read_text()).get("runs") or [])
    except (OSError, ValueError, AttributeError):
        runs = []
    entry = dict(result, at=now.isoformat().replace("+00:00", "Z"))
    held = {"schema": "plx-claude-logins/v1", "checked_at": entry["at"],
            "runs": ([entry] + runs)[:KEEP_RUNS]}
    tmp = target.with_suffix(".tmp")
    tmp.write_text(json.dumps(held, indent=1))
    os.replace(tmp, target)
    return held


def main(argv: Optional[list[str]] = None) -> int:
    parser = argparse.ArgumentParser(prog="python3 -m operating.claude_logins")
    parser.add_argument("command", choices=("probe", "status"))
    parser.add_argument("--state-dir", required=True)
    args = parser.parse_args(argv)
    state, now = Path(args.state_dir), datetime.now(timezone.utc)
    if args.command == "status":
        json.dump([{k: v for k, v in c.items()} for c in login_checks(state, now, os.environ)],
                  sys.stdout, indent=1)
        print()
        return 0
    # every app model account, each on its own token (operating.model_account): the verdicts
    # move the choice back to UAT once its limit resets, and alarm a refused login
    from . import model_account
    accounts = {}
    for name, var in model_account.ORDER:
        if os.environ.get(var):
            got = probe({**os.environ, model_account.PIN_ENV: name})
            accounts[name] = got["verdict"]
            verdict = ("ok" if got["ok"] else model_account.VERDICT_OF.get(got["verdict"]))
            if verdict:
                model_account.mark(name, verdict, source="login_probe")
    result = probe(os.environ)
    if accounts:
        result = dict(result, accounts=accounts, active=model_account.choose(os.environ)[0])
    write_status(state, result, now)
    print(json.dumps(result))
    return 0 if result["ok"] else 1   # a failed probe fails the unit: its OnFailure alarms too


if __name__ == "__main__":
    raise SystemExit(main())
