"""The watch's model judge: one headless Claude turn, no tools, no settings, on the operator's
login (``agent_environment``: no paid API key passes), the text masked (``card_text``), a JSON
verdict back, and what the turn cost as the reply states it (``total_cost_usd``, tokens).

A turn that fails, or answers without the JSON asked for, is ``None``: the item is counted as
unjudged, never as a pass or a fail.
"""

from __future__ import annotations

import json
import os
import re
import subprocess
import time
from dataclasses import dataclass, field
from typing import Any, Callable, Optional

MODEL = os.environ.get("PLX_WATCH_JUDGE_MODEL", "haiku")
SECONDS = 180.0


@dataclass
class Spend:
    """What the judge's turns cost tonight, as the replies state it."""
    turns: int = 0
    failed: int = 0
    usd: float = 0.0
    tokens: int = 0
    seconds: float = 0.0
    unpriced: int = 0      # turns whose reply stated no cost (said, never counted as free)
    by_check: dict = field(default_factory=dict)

    def add(self, check: str, reply: Optional[dict], seconds: float) -> None:
        self.turns += 1
        self.seconds += seconds
        row = self.by_check.setdefault(check, {"turns": 0, "usd": 0.0})
        row["turns"] += 1
        if not isinstance(reply, dict):
            self.failed += 1
            return
        cost = reply.get("total_cost_usd")
        if isinstance(cost, (int, float)):
            self.usd += float(cost)
            row["usd"] += float(cost)
        else:
            self.unpriced += 1
        usage = reply.get("usage") or {}
        self.tokens += sum(int(usage.get(k) or 0) for k in (
            "input_tokens", "output_tokens", "cache_read_input_tokens", "cache_creation_input_tokens"))

    def as_dict(self) -> dict[str, Any]:
        return {"model": MODEL, "turns": self.turns, "failed": self.failed, "usd": round(self.usd, 4),
                "tokens": self.tokens, "seconds": round(self.seconds, 1), "unpriced": self.unpriced,
                "by_check": {k: {"turns": v["turns"], "usd": round(v["usd"], 4)} for k, v in self.by_check.items()}}


def _run(argv: list[str], text: str, seconds: float) -> Optional[dict]:
    from operating.agent_environment import agent_environment
    try:
        done = subprocess.run(argv, input=text, capture_output=True, text=True, timeout=seconds,
                              env=agent_environment(os.environ), start_new_session=True)
        reply = json.loads(done.stdout or "{}")
    except (OSError, subprocess.TimeoutExpired, ValueError):
        return None
    return reply if isinstance(reply, dict) else None


def verdict(system: str, text: str, spend: Spend, check: str, *, binary: str = "claude",
            run: Callable[[list[str], str, float], Optional[dict]] = _run) -> Optional[dict]:
    """The JSON object the model answers ``text`` with under ``system``; None when the turn
    failed or its answer holds no JSON object."""
    argv = [binary, "-p", "--setting-sources", "", "--tools", "", "--no-session-persistence",
            "--max-turns", "1", "--output-format", "json", "--model", MODEL, "--system-prompt", system]
    started = time.monotonic()
    from operating.card_text import spawn_model   # the one masked model entry
    reply = spawn_model(run, argv, text, SECONDS)
    spend.add(check, reply, time.monotonic() - started)
    if not reply or reply.get("is_error") or not isinstance(reply.get("result"), str):
        return None
    found = re.search(r"\{.*\}", reply["result"], re.S)
    if not found:
        return None
    try:
        value = json.loads(found.group(0))
    except ValueError:
        return None
    return value if isinstance(value, dict) else None
