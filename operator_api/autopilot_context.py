"""What an autopilot draft takes from the person it is prepared for: their memory
(``operator_api.memory``) and their matching template (``operator_api.templates``).

``operating`` never imports ``operator_api`` (tools/layer_contract.py), so the autopilot
cycle asks ``operating.autopilot.DRAFT_CONTEXT_FACTORY`` for a provider and this module
registers it (``register``; ``python3 -m operator_api.autopilot_context follow|fast ...``
runs the autopilot command line with it, as ``operator_api.learning_memory`` does for the
learner). Without it, or without Postgres, drafts are prepared as before and record nothing.

For each prepared item (``DraftContext.for_draft``):

* **Whose.** The item's owner (a person id) is read under the principals key their own
  memory already uses (``learning_memory.OfflineWriter``: the newest key naming
  ``employee:<oid>``); a person who never used the Ask has no key, so nothing is read.
* **Memory.** Their core memory as ``Memory.core`` gives it (the people exclusion with the
  excluded people's names, re-checked per row; fail closed: unavailable, nothing), with
  every row that cites a source withheld (no read policy decides here, so undecided rows
  never pass). Kept for this draft: an instruction or preference about writing (or sharing
  this draft's words), a commitment or fact about one of the draft's records (or sharing
  its words). At most ``MOST_MEMORY``.
* **Applied.** The kept instructions and preferences change the draft where they state a
  rule (``apply_memory``): a greeting or sign-off ("sign off with Cheers, Sam", "no
  greeting"), a never-write phrase, and "keep it short" (courtesy filler taken out). A line
  with a figure or address is never changed; a draft is never left with nothing to say.
* **Template.** Their own most-used template of the draft's document type (a customer's
  message: ``customer_email``, a supplier's: ``supplier_email``, an order confirmation:
  ``order_confirmation``; else ``phrasing``), visible through ``TemplateStore.list`` (same
  exclusion). Its closing block (the lines after its last blank line: a closing line such
  as "Thanks," then only name lines, no placeholder, figure or sentence) becomes the
  draft's sign-off, replacing the drafter's sign-off and the name under it; a template with
  no such block, a draft already ending with it, or a sign-off the person stated in memory
  (that wins) means it is not used. No template store (schema absent): memory alone.
* **What is recorded** (``used``): ``{"memory": [ids that changed the draft], "related":
  [ids read for it that changed nothing], "template": id or None}``, ids only, kept in the
  item's body, so whoever may read the item reads which entries it used (and resolves them
  only where they may read them: memory is its owner's alone).

Nothing here sends, writes to a system, or keeps any memory or template text.
Evidence: isolated-fixture (``operator_api/tests/test_autopilot_context.py``).
"""
from __future__ import annotations

import logging
import os
from pathlib import Path
import re
import sys
from typing import Any, Callable, Mapping, Optional, Sequence

from operating import learning

from . import memory as mem
from operating.autopilot_records import shown

LOG = logging.getLogger(__name__)

# its own name: the served PLX_PG_DSN changes other paths of the autopilot (entity resolution)
DSN_ENV = "PLX_AUTOPILOT_MEMORY_DSN"
MOST_MEMORY = 20         # memory rows a draft reads
MEMORY_CHARS = 2000      # of each (a cut is said in the text)
WORDS_SHARED = 0.34
_WRITING = re.compile(
    r"\b(?:repl(?:y|ies|ying)|email|e-mail|draft|write|writing|message|sign(?:-?off|ed|s)?"
    r"|tone|greet\w*|regards|cc|subject|teams|chat|formal|short|brief)\b", re.I)
_SIGN_OFF = re.compile(r"^\s*(?:(?:(?:best|kind|warm|warmest)\s+)?regards|thanks?(?: again| so much)?"
                       r"|thank you(?: again| so much)?|many thanks|cheers|sincerely|best"
                       r"|all the best|best wishes|talk soon|take care)\s*[,!.]?\s*$", re.I)
_PLACEHOLDER = re.compile(r"\{\{|\}\}|\[check:")
_SENTENCE_END = re.compile(r"[.!?]\s*$|\b(?:is|are|was|will|we|you|please|let)\b", re.I)
# a writing instruction asking for shorter replies: the draft's courtesy filler goes
_SHORT = re.compile(r"\b(?:short|shorter|brief|briefer|concise|to the point|keep it tight|"
                    r"fewer words|no (?:filler|pleasantries|small talk))\b", re.I)
# the draft fields an autopilot item may carry, by system: a text the person reads
_TEXT_DRAFTS = ("draft", "teams_draft")


def _draft_text(work: Mapping[str, Any]) -> str:
    parts = [str(work.get("summary") or "")]
    for key in (*_TEXT_DRAFTS, "task", "write"):
        got = work.get(key)
        if isinstance(got, Mapping):
            parts += [str(got.get(k) or "") for k in ("subject", "body", "text", "title",
                                                       "description", "note")]
    for got in work.get("writes") or ():
        if isinstance(got, Mapping):
            parts += [str(got.get(k) or "") for k in ("title", "note", "description")]
    return " ".join(p for p in parts if p)


def _records(work: Mapping[str, Any], event: Mapping[str, Any]) -> set[str]:
    out = {str(event.get("object_id") or "")}
    out.update(str(r) for r in event.get("records") or () if r)
    out.update(str(c) for c in work.get("records") or () if isinstance(c, str))
    return {r for r in out if r}


def doc_type(work: Mapping[str, Any], event: Mapping[str, Any], autopilot: str) -> str:
    """The template type a draft is of (module doc)."""
    if "order" in autopilot and "confirm" in (autopilot + str(work.get("summary") or "")
                                              ).lower():
        return "order_confirmation"
    side = event.get("side")
    if side == "customer":
        return "customer_email"
    if side == "supplier":
        return "supplier_email"
    return "phrasing"


def closing_block(body: str) -> Optional[list[str]]:
    """A template's closing lines (after its last blank line), when they are plain words:
    no placeholder, no figure, at most four short lines; else None."""
    blocks = [b for b in re.split(r"\n\s*\n", str(body or "").strip()) if b.strip()]
    if len(blocks) < 2:
        return None
    lines = [ln.rstrip() for ln in blocks[-1].splitlines() if ln.strip()]
    if not lines or len(lines) > 4 or any(len(ln) > 80 or _PLACEHOLDER.search(ln)
                                          or re.search(r"\d", ln) or "@" in ln
                                          for ln in lines):
        return None
    # a sign-off: it opens with a closing line ("Thanks,", "Best regards,"), and what follows
    # is a name or title (no sentence); a content sentence is never taken as one
    if not _is_sign_off(lines[0]) or any(_SENTENCE_END.search(ln) for ln in lines[1:]):
        return None
    return lines


def _is_sign_off(line: str) -> bool:
    return bool(_SIGN_OFF.match(line) or learning._CLOSE.match(line.strip()))


def _sign_off_tail(lines: Sequence[str]) -> Optional[int]:
    """Where the draft's sign-off starts: a closing line among its last three non-empty
    lines with only name lines (no sentence, no figure) after it; None when it has none."""
    filled = [i for i, ln in enumerate(lines) if ln.strip()]
    for i in reversed(filled[-3:]):
        if _is_sign_off(lines[i]):
            after = [lines[j] for j in filled if j > i]
            if all(len(a) <= 60 and not _SENTENCE_END.search(a) and not re.search(r"\d", a)
                   for a in after):
                return i
            return None
    return None


def with_closing(draft: Mapping[str, Any], closing: Sequence[str]) -> Optional[dict]:
    """The draft with ``closing`` as its sign-off: replacing its sign-off line, or after
    its last line when it has none; None when it already ends with those lines."""
    body = str(draft.get("body") or "").rstrip()
    lines = body.split("\n")
    if [ln.strip() for ln in lines[-len(closing):]] == [c.strip() for c in closing]:
        return None
    tail = _sign_off_tail(lines)
    if tail is not None:          # the drafter's sign-off and any name under it
        lines = lines[:tail]
        while lines and not lines[-1].strip():
            lines.pop()
    out = dict(draft)
    out["body"] = "\n".join([*lines, "", *closing])
    return out


class DraftContext:
    """The provider the autopilot cycle calls once per prepared item (module doc).
    ``keys``: person id -> their memory's reader key (default: as ``OfflineWriter``)."""

    def __init__(self, memory: Any, templates: Any = None,
                 keys: Optional[Callable[[str], Optional[str]]] = None) -> None:
        from .learning_memory import OfflineWriter
        self.memory, self.templates = memory, templates
        self._keys = keys or OfflineWriter(memory)._key_from_memory
        self._held: dict[str, Optional[str]] = {}

    def _key(self, owner: str) -> Optional[str]:
        oid = learning.person_id(owner)
        if not oid or "employee:" in oid or "," in oid:
            return None
        if oid not in self._held:
            try:
                self._held[oid] = self._keys(oid)
            except Exception:  # noqa: BLE001 - memory unreadable: nothing read
                self._held[oid] = None
        return self._held[oid]

    def _memory(self, reader: Any, text: str, records: set[str]) -> list[dict[str, Any]]:
        rows = self.memory.core(reader, decide=lambda handles: {})
        terms = mem._terms(text, most=24)
        out: list[dict[str, Any]] = []
        for row in rows:
            body = f"{row.get('subject') or ''} {row.get('text') or ''}"
            shared = mem._coverage(terms, body) if terms else 0.0
            if row["kind"] in ("instruction", "preference"):
                # a standing preference ("always ...", "never mention Y to Z") holds for
                # every draft of theirs: kept whatever the message says (owner 11-18)
                keep = True
            else:
                keep = bool(records & set(row.get("records") or ())) or shared >= WORDS_SHARED
            if keep:
                out.append(row)
            if len(out) >= MOST_MEMORY:
                break
        return out

    def _template(self, reader: Any, kind: str) -> Optional[tuple[int, list[str]]]:
        if self.templates is None:
            return None
        try:
            rows = self.templates.list(reader, doc_type=kind) or []
        except Exception:  # noqa: BLE001 - no template store (schema absent): memory only
            return None
        for row in rows:
            if not row.get("mine"):
                continue
            closing = closing_block(row.get("body") or "")
            if closing:
                return int(row["id"]), closing
        return None

    def writing(self, owner: str, event: Mapping[str, Any], work: Mapping[str, Any]
                ) -> list[str]:
        """The person's own memory a reply drafted for them should follow (the rows
        ``_memory`` keeps for this message: how they write, and facts about its records),
        as one line each, for the model that writes the reply
        (``operating.autopilot_drafter``). [] when they have no memory key."""
        key = self._key(owner)
        if not key:
            return []
        text = f"{event.get('subject') or ''} {event.get('text') or ''}"
        rows = self._memory(mem.KeyReader(key), text, _records(work, event))
        # a preference or instruction carries its id (``autopilot_drafter.PREFERENCE``): the
        # model names the ones it followed, shown on the draft as applied
        return [(f"[pref {int(r['id'])}] " if r.get("kind") in ("instruction", "preference")
                 and type(r.get("id")) is int else "")
                + shown(" ".join(f"{r.get('subject') or ''} {r.get('text') or ''}".split()),
                        MEMORY_CHARS)
                for r in rows]

    def for_draft(self, owner: str, autopilot: str, work: Mapping[str, Any],
                  event: Mapping[str, Any]) -> tuple[dict[str, Any], Optional[dict]]:
        """(the work with the person's memory and template applied, ``used`` or None when
        nothing was kept)."""
        out = dict(work)
        followed = out.pop("memory_followed", None) or ()
        key = self._key(owner)
        if not key:
            return out, None
        reader = mem.KeyReader(key)
        kept = self._memory(reader, _draft_text(work), _records(work, event))
        drafts = [k for k in _TEXT_DRAFTS if isinstance(work.get(k), Mapping)
                  and isinstance(work[k].get("body"), str)]
        applied: list[int] = []
        signed = False
        for name in drafts:
            body, ids, own_sign_off = apply_memory(out[name]["body"], kept, event,
                                                   chat=name == "teams_draft")
            if ids:
                out[name] = {**out[name], "body": body}
                applied += [i for i in ids if i not in applied]
                signed = signed or own_sign_off
        used_template = None
        if drafts and not signed:     # a sign-off the person stated wins over a template's
            got = self._template(reader, doc_type(work, event, autopilot))
            if got is not None:
                for name in drafts:
                    changed = with_closing(out[name], got[1])
                    if changed is not None:
                        out[name] = changed
                        used_template = got[0]
        # the preferences the model followed writing the reply (``memory_followed``: only
        # ids of this person's own rows read here)
        mine = {int(r["id"]) for r in kept}
        applied += [i for i in followed if type(i) is int and i in mine and i not in applied]
        related = [int(r["id"]) for r in kept if int(r["id"]) not in applied]
        if not applied and not related and used_template is None:
            return out, None
        return out, {"memory": applied, "related": related, "template": used_template}


_PERSON = "draft-owner"


def _lesson(row_id: int, n: int, rule: Mapping[str, str]) -> "learning.Lesson":
    return learning.Lesson(lesson_id=f"st_mem{row_id}_{n}", scope="person", who=_PERSON,
                           kind="style", key=rule["key"], value=rule["value"],
                           confidence=1.0, weight=1.0, total=1.0, seen=1, first_at="",
                           last_at="", evidence=[], text=rule["text"])


def apply_memory(body: str, rows: Sequence[Mapping[str, Any]], event: Mapping[str, Any],
                 *, chat: bool = False) -> tuple[str, list[int], bool]:
    """``body`` with the person's own writing instructions and preferences applied:
    the greeting, sign-off and never-write rules they stated (``learning.stated_rules``,
    applied as stated lessons by ``Lessons.restyle``, which never changes a line with a
    figure or address), and "keep it short" (their draft's courtesy filler taken out, a
    draft never left with nothing to say). Returns (body, the ids of the entries that
    changed it, whether a sign-off of theirs was applied); an entry that changed nothing
    is not in the ids. For one rule the entry ``core`` ranks first wins."""
    writing = [r for r in rows if r.get("kind") in ("instruction", "preference")
               and isinstance(r.get("text"), str)]
    lessons: dict[str, learning.Lesson] = {}
    for row in writing:     # ``core`` ranks first, newest first on ties: the first wins
        for n, rule in enumerate(learning.stated_rules(row["text"])):
            lessons.setdefault(rule["key"], _lesson(int(row["id"]), n, rule))
    applied: list[int] = []
    signed = False
    if lessons and not chat:
        work = body
        if any(k.endswith("signoff") for k in lessons):
            # their sign-off replaces the drafter's whole (the name lines under it too)
            lines = body.split("\n")
            tail = _sign_off_tail(lines)
            if tail is not None:
                work = "\n".join(lines[:tail + 1])
        styled, used = learning.Lessons(lessons.values()).restyle(
            work, _PERSON, (), event=event)
        if used and styled != body:
            body = styled
            for lesson in used:
                rid = int(lesson.lesson_id[len("st_mem"):].split("_")[0])
                if rid not in applied:
                    applied.append(rid)
                signed = signed or lesson.key.endswith("signoff")
    short = next((r for r in writing if _SHORT.search(r["text"])), None)
    if short is not None:
        trimmed = _without_filler(body)
        if trimmed != body:
            body = trimmed
            if int(short["id"]) not in applied:
                applied.append(int(short["id"]))
    return body, applied, signed


def _without_filler(body: str) -> str:
    """The body without its courtesy filler sentences ("Hope you are well.", "Let me know
    if you have any questions."), never the greeting, the sign-off, a line with a figure
    or address, or the last sentence with something to say."""
    from operating import learning_fewshot as fs
    lines = body.split("\n")
    first = next((i for i, ln in enumerate(lines) if ln.strip()), None)
    tail = _sign_off_tail(lines)
    end = tail if tail is not None else len(lines)
    out, dropped, left = list(lines), False, 0
    for i in range(len(lines)):
        ln = lines[i]
        if i == first and learning.greeting_of(ln)[0] != "none" or i >= end or not ln.strip():
            continue
        sentences = [x.strip() for x in learning._SENTENCE.findall(ln) if x.strip()]
        # a sentence with a figure or address is kept word for word; only a courtesy
        # sentence with neither goes
        keep = [x for x in sentences if not fs.courtesy(x) or learning._FIGURE.search(x)
                or learning._ADDRESS.search(x)]
        left += len(keep)
        if len(keep) < len(sentences):
            line = ln
            for x in sentences:
                if x not in keep:       # cut out in place: the rest stays as written
                    line = line.replace(x, "", 1)
            out[i] = re.sub(r"[ \t]{2,}", " ", line).strip()
            dropped = True
    if not dropped or left == 0:
        return body
    # empty lines left by a dropped sentence collapse into one paragraph break
    text = "\n".join(out)
    return re.sub(r"\n\s*\n(?:\s*\n)+", "\n\n", text).strip("\n")


def factory(environ: Optional[Mapping[str, str]] = None) -> Optional[Callable[[], Any]]:
    """The ``autopilot.DRAFT_CONTEXT_FACTORY`` for this process: None without Postgres."""
    env = os.environ if environ is None else environ
    dsn = env.get(DSN_ENV)
    if not dsn:
        return None

    def make() -> Any:
        from .templates import TemplateStore
        memory = mem.Memory.for_dsn(dsn, sync=True)
        return DraftContext(memory, TemplateStore(memory.pool.connection, memory))
    return make


def register(environ: Optional[Mapping[str, str]] = None) -> None:
    from operating import autopilot, autopilot_drafter, autopilot_propose
    autopilot.DRAFT_CONTEXT_FACTORY = factory(environ)
    autopilot_drafter.LOOKUP_FACTORY = lookup_factory(environ)
    autopilot_propose.NOTES_FACTORY = propose_notes


def propose_notes(state_dir: Any) -> Callable[[str], tuple[Optional[list[str]], str]]:
    """The people map's live notes about a person for the Autopilot model pass
    (``operating.autopilot_propose``): the notebook beside the API's state, faded, retired,
    outranked or disputed notes left out, the person's own corrections first. A notebook
    that cannot be opened: (None, why) for everyone, said to the model."""
    from . import notebook as nb
    store: Any = None
    said = "no state directory"
    if state_dir is not None:
        try:
            store = nb.NotebookStore(Path(state_dir) / "notebook")
            said = ""
        except Exception as exc:  # noqa: BLE001 - said per person, counted in the pass
            said = f"the notebook is unavailable ({type(exc).__name__})"

    def notes(owner: str) -> tuple[Optional[list[str]], str]:
        about = getattr(store, "about", None)
        if store is None or not callable(about):
            return None, said or "the notebook keeps no notes about people"
        if owner.startswith("pool:"):
            return [], ""
        out = []
        for n in about(owner):
            if n.get("faded_at") or n.get("retired_at") or n.get("outranked_by") \
                    or n.get("status") == "disputed":
                continue
            out.append((n.get("source") != "person", str(n.get("text") or "")))
        return [t for _, t in sorted(out, key=lambda x: x[0]) if t], ""
    return notes


# ----------------------------------------------------------------------------- lookups
# A reply draft looks facts up with the Simple Ask's tools (plx.sql, plx.search, plx.open)
# through the permission door AS the person it is drafted for.
# It runs only for a
# person the readers file names (their identity claims, as the app's sign-in gives them),
# with the session secret the host ticket is signed with; anything missing: no lookup (the
# draft is the one plain call, as before). Only for a reply every reader of which is the
# company's own (``operating.autopilot.ours_only``).
READERS_ENV = "PLX_AUTOPILOT_READERS_FILE"     # {"<person oid>": {uid, email, entraTenantId, entraObjectId}}
HOST_CONFIG_ENV = "PLX_AUTOPILOT_HOST_CONFIG"
HOST_STATE_ENV = "PLX_AUTOPILOT_HOST_STATE"
CLAIMS = ("uid", "email", "entraTenantId", "entraObjectId")
# the whole session, killed past it; then the plain call writes the reply from what is
# known (``autopilot_drafter.LOOKUP_GAP``), both inside the cycle's draft wait (160 s)
LOOKUP_SECONDS = 100
LOOKUP_BUDGET = 70            # research ends before it (the gate's budget)
LOOKUP_STEPS = 16
LOOKUP_TURNS = 24
# a job finds the record and its ids before it proposes (``operating.autopilot_jobs``): more
# steps; it runs on the jobber's pool, so a cycle defers its event while it runs
JOB_SECONDS = 240
JOB_BUDGET = 180
JOB_STEPS = 18
JOB_TURNS = 30
# the assistant's one session per moment (``operating.autopilot_agent``): it reads the
# conversation and the records, then prepares the reply, the question or the changes
# No deadline, step or turn limit on the session (owner guardrail 1: only a hung process bounds it).
# A hung session is one whose stream has been silent this long (``agent_session.silence_spawn``:
# every line the model or a tool result writes starts the clock again); then its whole process group
# is killed and the matter's result is the typed timeout, never a guessed answer.


def readers(path: Any) -> dict[str, dict[str, str]]:
    """The readers file: each person id with its four claims, the object id the same as
    the key; an entry that is not exactly that is left out ({} when unreadable)."""
    import json
    try:
        raw = json.loads(Path(path).read_text(encoding="utf-8"))
    except (OSError, ValueError, TypeError):
        return {}
    out: dict[str, dict[str, str]] = {}
    for oid, claims in (raw.items() if isinstance(raw, dict) else ()):
        if isinstance(claims, dict) and set(claims) == set(CLAIMS) and all(
                isinstance(claims[k], str) and claims[k].strip() for k in CLAIMS) \
                and claims["entraObjectId"].lower() == str(oid).lower():
            out[str(oid).lower()] = {k: claims[k].strip() for k in CLAIMS}
    return out


def _homed(spawn: Any, home: str) -> Any:
    """``spawn`` with the model process on the autopilot's own config home (never the
    operator's login: ``chat_ask_model.credential_path_safe``)."""
    def run(argv: list, cwd: str, env: dict, timeout: Any, **options: Any) -> Any:
        return spawn(argv, cwd, {**env, "HOME": home,
                                 "CLAUDE_CONFIG_DIR": os.path.join(home, ".claude")},
                     timeout, **options)
    run.stops = getattr(spawn, "stops", False)       # type: ignore[attr-defined]
    run.feeds = getattr(spawn, "feeds", False)       # type: ignore[attr-defined]
    return run


class Lookup:
    """One tool session per draft as its person (``operating.autopilot_drafter.Writer``)."""

    def __init__(self, environ: Mapping[str, str]) -> None:
        from operating import autopilot_drafter as ad, chat_ask_model as cm
        from operating.session_identity import session_secret
        self.secret = session_secret(environ)
        self.config = Path(str(environ.get(HOST_CONFIG_ENV) or ""))
        self.state = Path(str(environ.get(HOST_STATE_ENV) or ""))
        # read again on every session (``run``): a person added to the readers file
        # (``scripts/autopilot_staff_access.py``) or taken out of it counts at once
        self.readers_path = str(environ.get(READERS_ENV) or "")
        self.model = str(environ.get(ad.MODEL_ENV) or "").strip()
        self.binary = environ.get(cm.BINARY_ENV) or cm.BINARY
        self.home = environ.get(cm.HOME_ENV) or cm.CLAUDE_HOME
        self.graph = {n: environ[n] for n in _graph_env() if environ.get(n)}

    def run(self, owner: str, prompt: str, *, tools: Sequence[Any] = (),
            job: bool = False, agent: bool = False,
            reads: bool = True, lead: str = "",
            extra_tools: Sequence[Any] = ()) -> Optional[tuple[str, list[str]]]:
        """(the session's final text, the texts the tools returned) or None: no session
        for ``owner`` (not in the readers file, no secret, no host, an unsafe home).
        ``tools``: local tools the session gets beside the read tools (an autopilot job's
        proposal tools, ``operating.autopilot_jobs``); ``job``: the job's system prompt
        and its longer limits (``JOB_*``); ``agent``: the assistant's (``AGENT_*``,
        ``operating.autopilot_agent``); ``reads`` False: no record read tool is allowed
        (a conversation with an outside reader: ``operating.autopilot_outbound``), only
        ``tools``."""
        import json
        from operating import agent_session, chat_ask_model as cm, model_ledger
        from operating.reply_drafts import HUNG_SECONDS      # one definition of a hung read
        from operating.card_text import masked_spawn
        from operating.ontology_tools_traverse import FACTS_KEEPER_ENV
        from . import simple_ask
        claims = readers(self.readers_path).get(str(owner or "").lower())
        if not (claims and self.secret and self.model and self.config.is_file()
                and self.state.is_dir() and cm.credential_path_safe(self.binary, self.home)):
            return None
        config = json.loads(self.config.read_text(encoding="utf-8"))
        extra = dict(self.graph) if config.get("entra_directory") else {}
        extra[FACTS_KEEPER_ENV] = "0"
        from operating.read_ceiling import CEILING_ENV
        if os.environ.get(CEILING_ENV):
            # a replay of a past moment (its harness set it): the tools read as then
            extra[CEILING_ENV] = os.environ[CEILING_ENV]
        host = agent_session.ReaderHost(self.state, self.config, claims, self.secret,
                                        tenant=str(config.get("tenant") or "plx"),
                                        extra_env=extra, agent=simple_ask.AGENT)
        if not reads:
            host = NoReads(host)
        seconds, budget, steps, turns, said = (
            (HUNG_SECONDS, None, None, None, agent_system_prompt())
            if agent else (JOB_SECONDS, JOB_BUDGET, JOB_STEPS, JOB_TURNS, job_system_prompt())
            if job else (LOOKUP_SECONDS, LOOKUP_BUDGET, LOOKUP_STEPS, LOOKUP_TURNS,
                         system_prompt()))
        session = agent_session.ClaudeCodeAgent(
            binary=self.binary, model=self.model, timeout=seconds, max_turns=turns,
            spawn=masked_spawn(_homed(
                agent_session.silence_spawn if agent else agent_session._spawn, self.home)),
            budget_seconds=budget, max_steps=steps, aliases=False,
            end_at_gate=False, prefetch=False, helpers=0,
            # ``lead``: a prepared session's person block, appended to the system prompt (the
            # cached prefix: tools, then this, identical for all of the person's matters)
            extra_args=["--system-prompt", said + ("\n\n" + lead if lead else "")])
        # the Ask's prompt asks for plx.legs, plx.read_document, and {{...}} references: the
        # session gets the legs tool, ACL-gated plx.read_document (when reads=True), and its
        # tools print references before they act, then its final text is printed
        given = session_tools(tools)
        doc_read_extra = (
            [_session_read_document_tool(self.state, host, owner)]
            if reads and callable(getattr(host, "call", None))
            else []
        )
        session.local_tools = {**(getattr(session, "local_tools", None) or {}),
                               **{t.spec["name"]: t for t in [*given, *doc_read_extra, *extra_tools]}}
        import time
        started = time.monotonic()
        try:
            ran = session.run(prompt, host)
        finally:
            close = getattr(host, "close", None)
            if close is not None:
                close()
        turns, tokens = model_ledger.usage_of({"num_turns": ran.usage.get("num_turns"),
                                               "usage": ran.usage})
        model_ledger.record("autopilot_agent" if agent else "autopilot_job" if job
                            else "autopilot_draft", prompt=prompt,
                            ok=bool(ran.final_text),
                            turns=turns, tokens=tokens, seconds=time.monotonic() - started)
        looked = [str(e.get("result")) for e in ran.events
                  if e.get("type") == "tool_call" and e.get("name") in simple_ask.TOOLS
                  and not e.get("is_error") and e.get("result") is not None]
        note_session(ran)
        return session_text(ran), looked


def note_session(ran: Any) -> None:
    """The cost the model reported and every tool call the session made, for the caller that
    began a trace (``operating.session_trace``: a prepared session's run row and its reads).
    The model writes the short refs its results showed (``open_refs``) and a ref means
    something only inside its session, so the calls are kept with the full handles and the
    refs go to the caller, which writes the handles into what it keeps."""
    import json
    from operating import open_refs, session_trace
    refs: dict[str, str] = {}
    for e in ran.events:
        if e.get("type") == "tool_call" and e.get("result") is not None:
            open_refs.handles_in(json.dumps(e["result"], default=str), refs)
    # the gate's own map: it saw every result whole, where a long result's copy in the events
    # may be cut by the client (live 12-01: 7 mail refs of one Assist job resolved to nothing
    # and every load of it asked /api/source for them three times, 404 each)
    gate_refs = (getattr(ran, "agent", None) or {}).get("refs")
    if isinstance(gate_refs, dict):
        for ref, handle in gate_refs.items():
            if open_refs.is_ref(ref) and isinstance(handle, str) and open_refs.short(handle) == ref:
                refs.setdefault(ref, handle)
    session_trace.note(
        (ran.usage or {}).get("cost_usd_estimate"),
        [{"tool": e.get("name"), "arguments": open_refs.resolved(e.get("arguments"), refs),
          "failed": bool(e.get("is_error"))}
         for e in ran.events if e.get("type") == "tool_call"], ran.usage, refs)


def session_tools(tools: Sequence[Any] = ()) -> list[Any]:
    """A session on the Ask's prompt (``simple_ask.system_prompt``): ``tools`` each
    printing the session's references before it acts (``ask_refs.rendering``): one prompt,
    one renderer."""
    from . import ask_refs
    return [ask_refs.rendering(t) for t in tools]


class _SessionDocBackend:
    """Minimal read-only backend adapter so Assist sessions get the exact same ACL-gated,
    people-exclusion-gated ``plx.read_document`` tool as Ask without bypassing any door."""

    def __init__(self, state: Path, host: Any) -> None:
        self._state = Path(state)
        self.state_dir = self._state
        self.sharepoint_capture_dir = self._state
        self.mail_capture_dir = self._state
        self.prepared_doc_read = None
        self.prepared_doc_text = None
        self.prepared_mail_attachment = None
        self._host = host

    def _sp_store_dir(self) -> Any:
        from .prepared_area import DocumentEditMixin
        return DocumentEditMixin._sp_store_dir(self)  # type: ignore[arg-type]

    def _mail_store_dir(self) -> Any:
        from .prepared_area import DocumentEditMixin
        return DocumentEditMixin._mail_store_dir(self)  # type: ignore[arg-type]

    @staticmethod
    def _read_sp_blob(store: Any, digest: Any) -> Any:
        from .prepared_area import DocumentEditMixin
        return DocumentEditMixin._read_sp_blob(store, digest)

    @staticmethod
    def _sp_row_name(row: Any) -> str:
        from .prepared_area import DocumentEditMixin
        return DocumentEditMixin._sp_row_name(row)

    def _host_opens(self, _reader: Any, citation: str) -> bool:
        try:
            got = self._host.call("plx.open", {"citation": citation})
        except Exception:  # noqa: BLE001 - fail closed on any host error
            return False
        return isinstance(got, Mapping) and "error" not in got

    def _pw_file(self, _reader: Any, _file_id: str) -> None:
        return None

    def _pw_doc_bytes(self, reader: Any, citation: str, *args: Any, **kwargs: Any) -> Any:
        from .prepared_area import DocumentEditMixin
        return DocumentEditMixin._pw_doc_bytes(self, reader, citation, *args, **kwargs)  # type: ignore[arg-type]

    def _pw_doc_text(self, reader: Any, citation: str, *args: Any, **kwargs: Any) -> Any:
        from .prepared_area import DocumentEditMixin
        return DocumentEditMixin._pw_doc_text(self, reader, citation, *args, **kwargs)  # type: ignore[arg-type]

    def _pw_mail_attachment(self, reader: Any, citation: str) -> Any:
        from .prepared_area import DocumentEditMixin
        return DocumentEditMixin._pw_mail_attachment(self, reader, citation)  # type: ignore[arg-type]

    def _pw_teams_picture(self, reader: Any, citation: str) -> Any:
        from integrations import teams_hosted as th
        return th.read(self._state, citation, lambda handle: self._host_opens(reader, handle))

    def _instruct_guard(self) -> Any:
        try:
            from integrations import people_exclusion as pe
            guard = pe.PeopleExclusion.from_env(os.environ)
            if hasattr(pe, "with_state_directory"):
                guard = pe.with_state_directory(guard, self._state)
        except Exception:  # noqa: BLE001 - fail closed when exclusion cannot load
            return None
        if guard is None or getattr(guard, "unavailable", "absent"):
            return None
        return guard


def _session_read_document_tool(state: Path, host: Any, owner: str) -> Any:
    """Bind ``plx.read_document`` for an Assist session using its own ACL-gated ``host``."""
    from types import SimpleNamespace
    from . import doc_read_tool
    reader = SimpleNamespace(key=f"assist:{str(owner or '').lower()}", email=str(owner or ""))
    return doc_read_tool.tool(_SessionDocBackend(state, host), reader)


def session_text(ran: Any) -> str:
    """A session's final text with its references printed from its own results
    (``ask_refs.print_refs``). A reference that does not resolve refuses the text: it is
    returned empty, as a session that wrote no answer (the drafter then writes the reply
    without the look-up, a job or the assistant keeps only its tools' proposals), logged
    ``session_refs_unresolved`` with the count; never a draft with a hole in it."""
    from . import ask_refs
    import json
    text, bad = ask_refs.print_refs(str(ran.final_text or ""), list(ran.events or ()))
    if bad:
        logging.getLogger("operator_api.autopilot").warning(json.dumps(
            {"session_refs_unresolved": len(bad)}))
        return ""
    return text


class NoReads:
    """A reader host whose own tools are all refused (none is offered as read-only, so the
    session's gate allows none of them: ``agent_session.allowed_tools``); everything else
    is the host's."""

    def __init__(self, host: Any) -> None:
        self._host = host

    def tools(self) -> list[dict[str, Any]]:
        return [{**t, "read_only": False} for t in self._host.tools()]

    def __getattr__(self, name: str) -> Any:
        return getattr(self._host, name)


def _graph_env() -> tuple[str, ...]:
    from operating import agent_session
    return tuple(agent_session.GRAPH_ENV)


def system_prompt() -> str:
    """The Simple Ask's data dictionary and method, for a session that drafts a reply."""
    from . import simple_ask
    text = simple_ask.system_prompt(blocks=False)   # no table or record card here
    return text.replace("You answer PLX employees' questions about PLX's own business records.",
                        "You look up PLX's own business records to draft a reply for a PLX "
                        "employee; the task says what to answer and in what form.", 1)


def job_system_prompt() -> str:
    """The Simple Ask's data dictionary and method, for a session that prepares the system
    work an event calls for (``operating.autopilot_jobs``)."""
    from . import simple_ask
    text = simple_ask.system_prompt(blocks=False)   # no table or record card here
    return text.replace("You answer PLX employees' questions about PLX's own business records.",
                        "You look up PLX's own business records to prepare, for a PLX "
                        "employee, the system changes an event calls for; the task says "
                        "how. Each change is only proposed: the person confirms it.", 1)


def agent_system_prompt() -> str:
    """The Simple Ask's data dictionary and method, for the assistant's session that
    prepares what a person would do at a moment (``operating.autopilot_agent``)."""
    from . import simple_ask
    text = simple_ask.system_prompt(blocks=False)   # no table or record card here
    return text.replace("You answer PLX employees' questions about PLX's own business records.",
                        "You are a PLX employee's assistant: you look up PLX's own business "
                        "records and prepare what the employee would do next; the task says "
                        "for whom and when. Each reply, change or message is only proposed: "
                        "the employee confirms it.", 1)


def lookup_factory(environ: Optional[Mapping[str, str]] = None
                   ) -> Optional[Callable[[], Any]]:
    """``autopilot_drafter.LOOKUP_FACTORY`` for this process: None without a readers file
    or a session secret (no lookup is ever started)."""
    from operating.session_identity import session_secret
    env = dict(os.environ if environ is None else environ)
    if not env.get(READERS_ENV) or not session_secret(env):
        return None
    return lambda: Lookup(env)


# The autopilot units read the host's plx.env through this allowlist only (review of
# 686a7abc64): the Graph read app the excluded people's names are read with (memory fails
# closed without them) and the exclusion itself. Any other name in the file, a credential
# added later included, never reaches the autopilot process.
ENV_FILE_ENV = "PLX_AUTOPILOT_ENV_FILE"
ENV_ALLOWED = ("MICROSOFT_GRAPH_TENANT_ID", "MICROSOFT_GRAPH_CLIENT_ID",
               "MICROSOFT_GRAPH_CLIENT_SECRET", "PLX_EXCLUDED_PEOPLE_OIDS",
               "PLX_EXCLUDED_PEOPLE_FILE")


def allowed_env(environ: Mapping[str, str]) -> dict[str, str]:
    """The ``ENV_ALLOWED`` names of the file ``ENV_FILE_ENV`` names, minus any the process
    already has (the unit's own settings win); {} when unset or unreadable."""
    from operating.ops_notify import read_env_file
    named = str(environ.get(ENV_FILE_ENV) or "").strip()
    if not named:
        return {}
    try:
        found = read_env_file(Path(named), ENV_ALLOWED)
    except (OSError, UnicodeDecodeError):
        return {}
    return {k: v for k, v in found.items() if k not in environ}


def person_notes(memory: Any) -> Callable[[str], list[str]]:
    """``notes_of`` over the person's own memory (``operator_api.memory``): their standing
    instructions, preferences, commitments, and facts (``CORE_KINDS``), newest first, read as
    them. A person with no memory key, or memory that cannot be read, has none: said in the
    log, and the session says it read none."""
    from operator_api.memory import CORE_KINDS, KeyReader
    keys = DraftContext(memory)

    def notes(owner: str) -> list[str]:
        key = keys._key(owner)
        if not key:
            LOG.info("prepared session: no memory key for %s", owner)
            return []
        try:
            rows = memory.items(KeyReader(key), kinds=CORE_KINDS, limit=None)
        except Exception:  # noqa: BLE001 - the session goes on without them, said
            LOG.warning("prepared session: notes of %s unreadable", owner, exc_info=True)
            return []
        out: list[str] = []
        for r in rows:
            body = " ".join(str(r["text"]).split())
            kind = str(r.get("kind") or "")
            if kind in ("instruction", "preference") and body:
                body = f"[{kind}] {body}"
            if r.get("records"):
                body += f" (about {', '.join(r['records'])})"
            if body:
                out.append(body)
        return out
    return notes


def notes_factory(dsn: str):
    from operator_api.memory import Memory
    return person_notes(Memory.for_dsn(dsn))


def main(argv: Sequence[str] | None = None) -> int:
    """The autopilot's command; after a ``follow`` cycle, the Assist matters cycle
    (``operating.assist_matters``: open, re-verify, heartbeat) over the same state dir. A
    matters failure fails the unit (never silent); the follow's own result is kept."""
    from operating import autopilot
    os.environ.update(allowed_env(os.environ))
    register()
    args = list(sys.argv[1:] if argv is None else argv)
    if args[:1] == ["assist-job"]:
        # a whole job handed to Assist: the same tool session as every Assist session
        from operating import assist_job
        return assist_job.main(args[1:], notes_factory=notes_factory)
    if args[:1] == ["assist-workflows"]:
        from operating import assist_workflows
        return assist_workflows.main(args[1:])
    if args[:1] in (["assist-worker"], ["assist-prepared"]):
        # the Assist sessions (drafts asked for, prepared sessions) read through the same tool
        # session as the autopilot's drafts: registered above, never by ``operating`` itself
        from operating import assist_prepared, assist_worker
        if args[0] == "assist-worker":
            return assist_worker.main(args[1:])
        return assist_prepared.main(args[1:], notes_factory=notes_factory)
    rc = autopilot.main(args)
    if args[:1] == ["follow"]:
        rc = max(rc, matters_cycle(args))
    return rc


def matters_cycle(args: Sequence[str]) -> int:
    """``assist_matters cycle`` with the follow's state dir and queue."""
    from operating import assist_matters
    state = "/data/plx-state"
    if "--state-dir" in args and args.index("--state-dir") + 1 < len(args):
        state = args[args.index("--state-dir") + 1]
    queue = os.environ.get(assist_matters.QUEUE_ENV) or str(
        Path(state) / "autopilot" / "autopilot.sqlite")
    try:
        return assist_matters.main(["cycle", "--queue", queue, "--state-dir", state])
    except Exception:  # noqa: BLE001 - said and failed, the follow's result kept
        logging.getLogger(__name__).exception("assist matters cycle failed")
        return 1


if __name__ == "__main__":
    sys.exit(main())
