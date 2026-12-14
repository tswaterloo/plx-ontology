"""Which model account the Workbench's own jobs call Claude on, and when it switches.

Owner 12-10 and 12-13: every app job (box services, their Spark runs) calls Claude on the UAT
account first; when UAT is over its usage limit the jobs fall back to the COS account (the
"old" Workbench account) and go back to UAT once its limit resets. Never a person's own login.

Tokens reach a job only as environment variables, set by systemd from root-only 0600 files
(``plx-.service.d`` drop-in): ``CLAUDE_CODE_OAUTH_TOKEN`` is UAT's
(/etc/plx/ai-account-uat.env), ``PLX_AI_FALLBACK_OAUTH_TOKEN`` COS's
(/etc/plx/ai-account-cos.env). Nothing here prints, logs or stores a token: the state file
holds account names, verdicts and times only.

* ``choose(environ)``: the first account in ``ORDER`` whose token is set and that is neither
  over its limit (``limited_until`` in the future) nor refused (``login_failed``); none usable:
  UAT (the call then fails and says why; the alarm below has already gone to a person).
  ``agent_environment`` puts the chosen token in ``CLAUDE_CODE_OAUTH_TOKEN`` for every agent
  subprocess; a Spark run is given the chosen token by its box-side runner.
* ``mark(account, verdict)``: a call's or the probe's verdict. ``rate_limit``: limited for
  ``RETRY_MINUTES`` (the hourly probe, ``claude_logins probe``, reads every account and marks
  one whose limit has reset ``ok`` sooner); ``authentication``: refused until a probe reads it
  ok; ``ok``: usable. Each change of the chosen account is one line of ``switches.jsonl`` (from, to, why,
  at).
* ``checks(now)``: ``model_account:all_limited`` (no account usable) and
  ``model_account:<name>:login`` (an account refuses its token), read by ``ops_alarms``.

Stdlib only.
"""
from __future__ import annotations

import argparse
import contextlib
from datetime import datetime, timedelta, timezone
import fcntl
import json
import logging
import os
from pathlib import Path
import sys
from typing import Any, Iterator, Mapping, Optional

LOG = logging.getLogger(__name__)

# (account, the environment variable holding its token), in the order they are used
ORDER: tuple[tuple[str, str], ...] = (("uat", "CLAUDE_CODE_OAUTH_TOKEN"),
                                      ("cos", "PLX_AI_FALLBACK_OAUTH_TOKEN"))
TOKEN = ORDER[0][1]
STATE_ENV = "PLX_MODEL_ACCOUNT_STATE"
STATE = Path("/data/plx-state/model-account")
PIN_ENV = "PLX_MODEL_ACCOUNT_PIN"     # the probe reads one named account, never the choice
REQUIRED_ENV = "PLX_MODEL_ACCOUNT_REQUIRED"   # an app job: no token means no model call
RETRY_MINUTES = 60
VERDICTS = ("ok", "rate_limit", "authentication")
# the callers' words for the two failures that move the choice (claude_failures.provider_code
# and document_readings say rate_limit/authentication; the login probe rate_limited/login_rejected)
VERDICT_OF = {"rate_limit": "rate_limit", "rate_limited": "rate_limit",
              "authentication": "authentication", "login_rejected": "authentication"}


def _dir(environ: Mapping[str, str] = os.environ) -> Path:
    return Path(environ.get(STATE_ENV) or STATE)


def _now() -> datetime:
    return datetime.now(timezone.utc)


def _iso(moment: datetime) -> str:
    return moment.astimezone(timezone.utc).isoformat(timespec="seconds").replace("+00:00", "Z")


def _parse(value: Any) -> Optional[datetime]:
    try:
        return datetime.fromisoformat(str(value).replace("Z", "+00:00"))
    except ValueError:
        return None


def read(environ: Mapping[str, str] = os.environ) -> dict[str, Any]:
    """The kept verdicts ({} when none: every account is taken as usable)."""
    try:
        held = json.loads((_dir(environ) / "state.json").read_text())
    except FileNotFoundError:
        return {}
    except (OSError, ValueError) as exc:
        LOG.warning("model account state unreadable (%s): every account taken as usable",
                    type(exc).__name__)
        return {}
    return held if isinstance(held, dict) else {}


def usable(entry: Mapping[str, Any], now: datetime) -> bool:
    if entry.get("login_failed"):
        return False
    until = _parse(entry.get("limited_until")) if entry.get("limited_until") else None
    return until is None or until <= now


def choose(environ: Mapping[str, str] = os.environ, *, state: Optional[Mapping[str, Any]] = None,
           now: Optional[datetime] = None) -> tuple[str, Optional[str]]:
    """(account, its token) for a call now; (``uat``, None) when no token is set at all."""
    pinned = environ.get(PIN_ENV)
    have = [(name, environ.get(var)) for name, var in ORDER if environ.get(var)]
    if pinned:
        return pinned, dict(have).get(pinned)
    if not have:
        return ORDER[0][0], None
    now = now or _now()
    accounts = (read(environ) if state is None else state).get("accounts") or {}
    for name, token in have:
        if usable(accounts.get(name) or {}, now):
            return name, token
    return have[0]


@contextlib.contextmanager
def _locked(environ: Mapping[str, str]) -> Iterator[dict[str, Any]]:
    folder = _dir(environ)
    folder.mkdir(parents=True, exist_ok=True)
    fd = os.open(folder / "state.lock", os.O_WRONLY | os.O_CREAT | os.O_APPEND, 0o660)
    with contextlib.suppress(OSError):   # every service user of the group writes the state
        os.fchmod(fd, 0o660)
    with os.fdopen(fd, "a") as lock:
        fcntl.flock(lock, fcntl.LOCK_EX)
        held = read(environ)
        yield held
        _write(folder / "state.json", json.dumps(held, indent=1, sort_keys=True) + "\n")


def _write(path: Path, text: str, append: bool = False) -> None:
    flags = os.O_WRONLY | os.O_CREAT | (os.O_APPEND if append else os.O_TRUNC)
    target = path if append else path.with_name(f"{path.name}.{os.getpid()}.tmp")
    fd = os.open(target, flags, 0o660)
    with contextlib.suppress(OSError):   # another writer's file: its mode stands
        os.fchmod(fd, 0o660)
    with os.fdopen(fd, "a" if append else "w") as handle:
        handle.write(text)
    if not append:
        os.replace(target, path)


def mark(account: str, verdict: str, *, environ: Mapping[str, str] = os.environ,
         now: Optional[datetime] = None, until: Optional[datetime] = None,
         source: str = "call") -> Optional[dict[str, Any]]:
    """Keep ``account``'s verdict; returns the switch made (None: the choice stands).
    A state that cannot be written is logged, never raised: the call it came from stands."""
    if verdict not in VERDICTS or account not in dict(ORDER):
        return None
    now = now or _now()
    try:
        with _locked(environ) as held:
            accounts = held.setdefault("accounts", {})
            before, _ = choose(environ, state=held, now=now)
            entry = accounts.setdefault(account, {})
            entry.update(verdict=verdict, at=_iso(now), source=source)
            entry.pop("limited_until", None)
            entry.pop("login_failed", None)
            if verdict == "rate_limit":
                entry["limited_until"] = _iso(until or now + timedelta(minutes=RETRY_MINUTES))
            elif verdict == "authentication":
                entry["login_failed"] = True
            after, _ = choose(environ, state=held, now=now)
            held["active"] = after
            switch = None
            if after != before:
                switch = {"at": _iso(now), "from": before, "to": after,
                          "why": f"{account} {verdict} ({source})"}
                held["last_switch"] = switch
                _write(_dir(environ) / "switches.jsonl", json.dumps(switch) + "\n",
                       append=True)
                LOG.warning("model account switched %s -> %s: %s", before, after,
                            switch["why"])
            return switch
    except OSError as exc:
        LOG.warning("model account verdict %s %s not kept (%s)", account, verdict,
                    type(exc).__name__)
        return None


def mark_active(verdict: str, environ: Mapping[str, str] = os.environ,
                source: str = "call", account: Optional[str] = None) -> None:
    """A call failed with ``verdict`` (a caller's word for it, ``VERDICT_OF``; any other reason
    moves nothing) on ``account`` when the caller named it (a pinned probe), else on the
    account chosen now (``agent_environment`` gave the call that one)."""
    kind = VERDICT_OF.get(str(verdict or ""))
    if kind and any(environ.get(v) for _, v in ORDER):
        mark(account or choose(environ)[0], kind, environ=environ, source=source)


class ModelAccountMissing(OSError):
    """An app job (``REQUIRED_ENV``) was given no model account token: it calls no model
    rather than fall back to whatever login its HOME holds (a person's). An ``OSError``: each
    model call site already turns a call that could not start into its own typed failure
    (no answer, its reason ``ModelAccountMissing`` in the model ledger), so one job fails with
    this reason and no service loop dies of it."""


def require(environ: Mapping[str, str]) -> None:
    """Fail closed for an app job with no account token (``REQUIRED_ENV`` set by the plx-
    drop-in and passed to its Spark runs)."""
    if environ.get(REQUIRED_ENV) == "1" and not any(environ.get(v) for _, v in ORDER):
        raise ModelAccountMissing(
            "no app model account token (/etc/plx/ai-account-uat.env, ai-account-cos.env): "
            "no model call is made on another login")


def checks(now: datetime, environ: Mapping[str, str] = os.environ) -> list[dict[str, Any]]:
    """The model-account alarms (``ops_alarms`` via ``claude_logins.login_checks``)."""
    from .ops_health import _check
    held = read(environ)
    accounts = held.get("accounts") or {}
    out = []
    names = [name for name, _ in ORDER]
    missing = environ.get(REQUIRED_ENV) == "1" and not any(environ.get(v) for _, v in ORDER)
    c = _check("model_account:missing", int(missing), 0, missing, "tokens",
               "the app's jobs have no model account token (/etc/plx/ai-account-uat.env, "
               "ai-account-cos.env): every model call fails" if missing else "")
    if missing:
        c["level"] = "critical"
    out.append(c)
    down = [n for n in names if not usable(accounts.get(n) or {}, now)]
    why = "; ".join(f"{n}: {(accounts.get(n) or {}).get('verdict')} at "
                    f"{(accounts.get(n) or {}).get('at')}" for n in down)
    c = _check("model_account:all_limited", len(down), len(names), len(down) == len(names),
               "accounts", ("no model account is usable, the app's model calls fail: " + why)
               if len(down) == len(names) else "")
    if len(down) == len(names):
        c["level"] = "critical"
    out.append(c)
    for name in names:
        entry = accounts.get(name) or {}
        bad = bool(entry.get("login_failed"))
        c = _check(f"model_account:{name}:login", int(bad), 0, bad, "logins",
                   f"the {name} model account refuses its token since {entry.get('at')}: "
                   f"renew it (claude setup-token) in its /etc/plx/ai-account-*.env"
                   if bad else "")
        if bad:
            c["level"] = "high"
        out.append(c)
    return out


def main(argv: Optional[list[str]] = None) -> int:
    parser = argparse.ArgumentParser(prog="python3 -m operating.model_account")
    sub = parser.add_subparsers(dest="cmd", required=True)
    sub.add_parser("active", help="the account a call would use now (a name, never a token)")
    sub.add_parser("var", help="the environment variable holding that account's token")
    m = sub.add_parser("mark")
    m.add_argument("account", choices=[n for n, _ in ORDER])
    m.add_argument("verdict", choices=VERDICTS)
    m.add_argument("--source", default="cli")
    sub.add_parser("status")
    args = parser.parse_args(argv)
    if args.cmd == "active":
        print(choose(os.environ)[0])
    elif args.cmd == "var":
        name = choose(os.environ)[0]
        print(dict(ORDER)[name] if os.environ.get(dict(ORDER)[name]) else "")
    elif args.cmd == "mark":
        print(json.dumps(mark(args.account, args.verdict, source=args.source)))
    else:
        print(json.dumps({"active": choose(os.environ)[0], **read()}, indent=1))
    return 0


if __name__ == "__main__":
    sys.exit(main())
