"""The words a person reads for one Assist item in the Work focus view: a short title, why it
matters, the choices with what each one leads to, and the sources it rests on.

The matters and plans carry text written for the machine ("Ricardo's 26 Nov Workbench decisions
(one key per person or shared key...) are still open", "3 parts ready"). This step rewrites it
once per item with one cheap model turn, under fixed copy rules, and keeps the result until the
item's facts change. If the model's text breaks a rule, the item gets a plain rule-built title
instead; the raw matter text is never shown as a title. Nothing here writes to a business system.
"""
from __future__ import annotations

import hashlib
import json
import logging
import re
import sqlite3
import threading
from pathlib import Path
from typing import Any, Callable, Mapping, Optional, Sequence

LOG = logging.getLogger("operating.assist_display")

VERSION = 5
TITLE_WORDS = 8
WHY_WORDS = 34
WHY_SENTENCES = 2
CHOICE_WORDS = 14
BATCH = 1

# the machine's words, which a person never needs to read on this page
INTERNAL = ("part", "parts", "matter", "matters", "prepared", "plan", "plans", "job", "jobs",
            "card", "cards", "records read", "choices to pick from", "piece", "pieces", "handle")
_INTERNAL = re.compile(r"\b(" + "|".join(re.escape(w) for w in INTERNAL) + r")\b", re.I)
_URL = re.compile(r"https?://\S+|www\.\S+", re.I)
_BRACKET = re.compile(r"[()\[\]]")
_MONTH_DATE = re.compile(r"\b\d{1,2}\s(Jan|Feb|Mar|Apr|May|Jun|Jul|Aug|Sep|Oct|Nov|Dec)\b|\b\d{4}-\d{2}-\d{2}\b")

RULES = """You write the words a busy person reads in their work queue. Each item is something
that needs them. Write for a CEO reading on a phone between meetings.

For each item return:
- "title": what they need to do, verb first, at most 8 words. No dates, no brackets, no names
  of systems unless needed. Example: "Choose the signing approach".
- "why": at most 2 short sentences, about 30 words in total: why it needs them now. Use plain
  words and real names. Example: "Ana can't start building until you and Sam pick. Sam
  hasn't replied in 6 days."
- "brief": the paragraph a chief of staff would say about it, in the first person ("I"), at
  most 3 sentences and 60 words: what is going on, who is waiting, and what you recommend
  and why. Name the people. No greeting, no sign-off. Example: "Ana can't start building
  until you pick the signing approach. She suggested signing in the Portal for now; Sam
  hasn't weighed in for six days. I'd go with her suggestion."
- "choices": 2 to 4 choices taken ONLY from the item's options (keep their meaning). Each has
  "label" (at most 14 words, starting with a verb) and "consequence" (one short sentence: what
  happens next if they pick it). If the item has no options, return the single obvious next
  step as one choice.

A "reply" item is answered by a message back to its sender, so its title says what to tell or
do for that sender ("Tell Ana to ask Sam for access", "Confirm holiday hours with
Lee"), never a task for someone else. When the sender asked several things, the title names
the one that needs an answer. Never write about what you could not find or what is "not shown";
say only what is true and useful.

A "finished" item is work Assist already did; its title states the finding itself, with the
number that matters ("21 of 22 orders for one customer shipped late this month"), its why says what to
do about it in one sentence, and its one choice is the obvious next step.

Never use these words: part, parts, plan, matter, prepared, job, card, piece, records read.
Never write a URL; say "3 links" or name the page instead. No ellipsis character. Use only
names, numbers and facts that appear in the item. Answer with JSON only:
{"items": [{"key": "...", "title": "...", "why": "...", "brief": "...", "choices": [{"label": "...", "consequence": "..."}]}]}"""


def problems(d: Mapping[str, Any]) -> list[str]:
    """The copy rules as a check; an empty list means the text may be shown."""
    out: list[str] = []
    title = str(d.get("title") or "").strip()
    why = str(d.get("why") or "").strip()
    if not title:
        out.append("no title")
    if len(title.split()) > TITLE_WORDS:
        out.append("title too long")
    if _BRACKET.search(title) or _MONTH_DATE.search(title):
        out.append("title has a date or bracket")
    brief = str(d.get("brief") or "").strip()
    if len([x for x in re.split(r"(?<=[.!?])\s+", brief) if x.strip()]) > 3 or len(brief.split()) > 64:
        out.append("brief too long")
    sentences = [s for s in re.split(r"(?<=[.!?])\s+", why) if s.strip()]
    if len(sentences) > WHY_SENTENCES or len(why.split()) > WHY_WORDS:
        out.append("why too long")
    choices = d.get("choices") or []
    if not isinstance(choices, list) or not choices:
        out.append("no choices")
    texts = [title, why, brief]
    for c in choices if isinstance(choices, list) else []:
        label = str((c or {}).get("label") or "")
        if not label or len(label.split()) > CHOICE_WORDS:
            out.append("choice label missing or too long")
        texts += [label, str((c or {}).get("consequence") or "")]
    blob = " ".join(texts)
    if _INTERNAL.search(blob):
        out.append("internal word")
    if _URL.search(blob):
        out.append("raw address")
    if "…" in blob:
        out.append("ellipsis")
    return out


def stamp(facts: Mapping[str, Any]) -> str:
    """Changes only when the item's facts change (a newer message, new options)."""
    body = json.dumps(facts, sort_keys=True, default=str)
    return hashlib.sha256(f"{VERSION}|{body}".encode()).hexdigest()[:24]


def rules(facts: Mapping[str, Any]) -> dict[str, Any]:
    """The plain fallback: who wants what, from the item's kind and person, never its raw text."""
    who = str(facts.get("who") or "").split()[0] if facts.get("who") else ""
    kind = str(facts.get("kind") or "")
    verb = {"reply": "Reply to", "decision": "Decide for", "quote": "Check the quote for",
            "change": "Approve the change for", "wait": "Chase"}.get(kind, "Answer")
    title = f"{verb} {who}".strip() if who else {"quote": "Check the draft quote"}.get(kind, "Look at this")
    options = [o for o in (facts.get("options") or []) if isinstance(o, Mapping)]
    choices = [{"label": _clip(str(o.get("label") or ""), CHOICE_WORDS), "consequence": ""}
               for o in options[:4] if o.get("label")]
    if not choices:
        choices = [{"label": "Open it", "consequence": ""}]
    return {"title": title, "why": "", "choices": choices, "source": "rules"}


def _clip(text: str, words: int) -> str:
    text = _URL.sub("a link", _BRACKET.sub("", text)).replace("…", "")
    parts = text.split()
    return " ".join(parts[:words])


class Store:
    """Display text kept per item and stamp (SQLite under the state dir)."""

    def __init__(self, path: Path) -> None:
        path.parent.mkdir(parents=True, exist_ok=True)
        self._db = sqlite3.connect(str(path), check_same_thread=False, timeout=10)
        self._db.execute("CREATE TABLE IF NOT EXISTS display (key TEXT, stamp TEXT, body TEXT, "
                         "PRIMARY KEY (key, stamp))")
        self._lock = threading.Lock()

    def get(self, key: str, st: str) -> Optional[dict[str, Any]]:
        with self._lock:
            row = self._db.execute("SELECT body FROM display WHERE key=? AND stamp=?", (key, st)).fetchone()
        return json.loads(row[0]) if row else None

    def put(self, key: str, st: str, body: Mapping[str, Any]) -> None:
        with self._lock, self._db:
            self._db.execute("INSERT OR REPLACE INTO display VALUES (?,?,?)", (key, st, json.dumps(body)))


def write(items: Sequence[Mapping[str, Any]], store: Store,
          model: Callable[[str], Optional[str]]) -> dict[str, dict[str, Any]]:
    """Display text for each item: cached text when its facts are unchanged, else one model
    turn per batch; any answer that breaks a rule falls back to ``rules``."""
    out: dict[str, dict[str, Any]] = {}
    todo: list[tuple[str, str, Mapping[str, Any]]] = []
    for it in items:
        key = str(it.get("key") or "")
        if not key:
            continue
        st = stamp(it)
        kept = store.get(key, st)
        if kept is not None:
            out[key] = kept
        else:
            todo.append((key, st, it))
    def one(chunk: list[tuple[str, str, Mapping[str, Any]]]) -> dict[str, Any]:
        answers: dict[str, Any] = {}
        prompt = "Items:\n" + json.dumps([dict(f, key=k) for k, _, f in chunk], default=str, ensure_ascii=False)
        for attempt in range(2):
            try:
                raw = model(prompt) or ""
                got = json.loads(raw[raw.find("{"):raw.rfind("}") + 1] or "{}")
                answers.update({str(a.get("key")): a for a in got.get("items", []) if isinstance(a, Mapping)})
            except Exception as error:  # noqa: BLE001 - the plain fallback below
                LOG.warning("display text not written by the model (%s: %s)", type(error).__name__, str(error)[:200])
            broken = [(k, f, answers.get(k)) for k, _, f in chunk
                      if not isinstance(answers.get(k), Mapping) or problems(answers.get(k))]
            if not broken:
                break
            LOG.info("display text broke the copy rules: %s",
                     {k: (problems(a) if isinstance(a, Mapping) else ["no answer"]) for k, _, a in broken})
            prompt = ("Rewrite these; the earlier text broke the rules listed in 'broke'.\nItems:\n"
                      + json.dumps([dict(f, key=k, earlier=a if isinstance(a, Mapping) else None,
                                         broke=problems(a) if isinstance(a, Mapping) else ["no answer"])
                                    for k, f, a in broken], default=str, ensure_ascii=False))
        return answers

    from concurrent.futures import ThreadPoolExecutor
    chunks = [todo[i:i + BATCH] for i in range(0, len(todo), BATCH)]
    with ThreadPoolExecutor(max_workers=min(6, len(chunks) or 1)) as pool:
        results = list(pool.map(one, chunks))
    for chunk, answers in zip(chunks, results):
        for key, st, facts in chunk:
            a = answers.get(key)
            body = ({"title": str(a.get("title") or "").strip(), "why": str(a.get("why") or "").strip(),
                     "brief": str(a.get("brief") or "").strip(),
                     "choices": [{"label": str(c.get("label") or "").strip(),
                                  "consequence": str(c.get("consequence") or "").strip()}
                                 for c in (a.get("choices") or []) if isinstance(c, Mapping)],
                     "source": "model"} if isinstance(a, Mapping) else None)
            if body is None or problems(body):
                out[key] = rules(facts)     # shown now, never kept: the next read tries the model again
                continue
            store.put(key, st, body)
            out[key] = body
    return out


def model_call() -> Callable[[str], Optional[str]]:
    from .humanize import rewriter
    return rewriter(model="haiku", system_prompt=RULES, caller="assist_display",
                    feature="assist_display")
