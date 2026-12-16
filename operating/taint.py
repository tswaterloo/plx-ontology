"""Untrusted content taints a model session; a tainted session's outbound tools are held at
the tool boundary (security plan v3, L4; step 3).

Anyone can email PLX. A session that has read a mail, an attachment, a Teams message, a
document, a web page or a note may carry instructions someone outside wrote, and the model
reads them as text like any other. What keeps the session's data in is not the model
spotting them (no keyword, no classifier) but the tool boundary:

* **Taint.** A session is tainted once anything not written by the person enters it: a tool
  result of any tool not declared ``CLEAN`` (an unknown tool taints: fail closed), the host's
  own reads it was fed, or a task whose text the caller did not declare the person's own
  (``prompt_trusted``). It never clears inside the session (follow-up turns included).
* **Outbound after taint.** ``OUTBOUND`` tools reach the outside. In a tainted session one
  runs only when its target was not built from data: a URL that appears verbatim in the
  person's task or in a result this session read (a link the mail itself carries, never one
  the model composed, so a value can be neither appended as a query string nor put in a
  path), or a URL on ``ALLOWED_HOSTS`` without a query string or fragment. The built-in
  WebSearch is refused outright once tainted (its query is text the model writes), by a
  Claude Code PreToolUse hook (``hook_settings``) that reads the session's taint file: the
  hook refuses too when it cannot read the file's state (fail closed).
* **Writes.** Every write the model prepares already waits for the person's two-step
  confirmation (``prepared_writes``), the card showing exactly what leaves; prepared in a
  tainted session it carries the session's mark (``outbound_mark``) and the card names it as
  a reason the confirm acknowledges (``outbound_holds``; the executor enforces it). An
  unattended autopilot write built from untrusted content that says anything waits for the
  person too (``autopilot_write``, ``needs_person``).
* **Held, not frozen.** A refused outbound call sends nothing and the session goes on
  (``operating.session_breaker`` records it for Admin); reads are never bounded.

* **Lineage.** Every string a tool returns leaves the output boundary as an envelope, the
  Workbench's own text under ``workbench://<tool>`` (``injection_guard``), whatever the tool
  read, so that label taints every result of every tool (fail closed). ``plx.sql``'s main read
  and ``plx.shell`` state what they really read (``LINEAGE_KEY``, ``operating.pg.
  read_lineage``: the relations Postgres counted the read scanning; a workspace's every
  brokered read): a result whose lineage says it read only the company's own records
  (``company_own``) is not tainted by that label; any other envelope origin in it still is.
  A lineage saying anything else taints, named by what it read; none keeps the label rule.
  The field is read from the parsed result (its structured content, else its JSON text),
  never from a pattern over its text, and only of the tools that state it (``LINEAGE_TOOLS``).
* **Carried.** Anything a tainted session saves (a notebook note, a kept answer) keeps the
  mark (``CARRIED``: the sources that tainted it, ``mark``), and a later session whose read
  returns a saved item with that mark is tainted by it (``outside_origin``), whoever's
  session it is. A local tool saving inside a session reads the session's taint through
  ``acting`` (the gate sets it around each local call).

A refusal is a typed tool error the model sees (``REFUSAL``), with why; the gate logs it.
Who decides: a fixed rule, class safety (``tools/decision-rules.json``): which tools reach
outside and which return no outside text is a property of the tool, never of the content.
"""
from __future__ import annotations

import json
import os
import re
import sys
import threading
from pathlib import Path
from typing import Any, Iterable, Mapping, Sequence
from urllib.parse import urlsplit

REFUSAL = "untrusted_session_egress"
FROZEN = "session_frozen"     # a session its breaker stopped (``operating.session_breaker``)
# Where a text was written (the citation scheme of its ``untrusted_text`` envelope's origin,
# ``operating.citation_schemes``): by people outside the Workbench's systems of record
# (mail, Teams, meetings, files and their attachments) or by the company's own systems
# (Portal, BC, Mission Control, Planner, the brain). Mail from a colleague counts as
# outside too: a forward carries an outsider's text whole, and an account can be phished.
OUTSIDE_SCHEMES = frozenset({"graph-mail", "teams-chat", "teams-channel", "calendar-event",
                             "meeting-transcript", "sharepoint", "original"})
SYSTEM_SCHEMES = frozenset({"api", "bc", "mc", "planner-task", "sharepoint-list", "brain"})
# Tools whose whole result is a page or a file from outside (no envelope of their own).
OUTSIDE_TOOLS = frozenset({"plx.read_web_link", "plx.read_document"})
# Tools that send a request outside (the arguments name the target): held once tainted.
OUTBOUND = frozenset({"plx.read_web_link"})
# The built-in tools that reach outside: refused once tainted (``hook_settings``).
OUTBOUND_BUILTIN = frozenset({"WebSearch", "WebFetch"})
# The destinations every service may reach (the egress firewall's allowlist,
# ``deploy/egress/allowlist.json``): a URL to one of them without a query string or a
# fragment is not an exfiltration channel to anyone outside those systems.
ALLOWLIST_FILE = Path(__file__).resolve().parents[1] / "deploy" / "egress" / "allowlist.json"
# the result field where plx.sql and plx.shell state what they read (``operating.pg.
# read_lineage.verdict``): {"relations": [...], "outside": [...], "company_own": bool}
LINEAGE_KEY = "read_lineage"
LINEAGE_TOOLS = frozenset({"plx.sql", "plx.shell"})
_ORIGIN = re.compile(r"origin\W{0,8}:\W{0,8}\{\W{0,8}citation\W{0,8}:\W{0,8}"
                     r"([a-z][a-z0-9-]{0,31})://")
_VIEWS = re.compile(r"\bviews\W{0,8}:\W{0,8}\[([^\]]*)\]")
_SQL_ID = re.compile(r"sql://([0-9a-f]{8,40})")
# the mark a saved item keeps when a tainted session wrote it: the sources that tainted it
CARRIED = "untrusted_by"
_CARRIED = re.compile(r"\b" + CARRIED + r"[\s\\\"']{0,8}:\s*\[[\s\\\"']{0,8}\w")
_ACTING = threading.local()


def outside_views() -> frozenset[str]:
    """The business views holding messages and files as their authors wrote them (the
    communications views, ``business_comms.SPECS``, one definition) and their text sidecar."""
    from operating.pg import business_comms, rls
    return frozenset(business_comms.SPECS) | {rls.COMM_TEXT}


def _tenant_hosts(environ: Mapping[str, str] | None = None) -> tuple[str, ...]:
    """The company's own SharePoint hosts, from its configured site (the one derivation,
    ``live_source_guard.tenant_download_hosts``): a SharePoint link counts as the company's
    only on these, never on any ``*.sharepoint.com``."""
    from integrations import live_source_guard as lsg
    return tuple(sorted(lsg.tenant_download_hosts(lsg.sharepoint_host_from_env(environ))))


def _narrowed(hosts: Iterable[str], environ: Mapping[str, str] | None = None
              ) -> tuple[str, ...]:
    """``hosts`` with a ``.sharepoint.com`` wildcard replaced by the tenant's own hosts."""
    out = [h for h in hosts if h != ".sharepoint.com"]
    if len(out) != len(list(hosts)):
        out += list(_tenant_hosts(environ))
    return tuple(out)


def allowed_hosts(path: Path = ALLOWLIST_FILE) -> tuple[str, ...]:
    """The allowlisted host names and ``.suffix`` entries a tainted session may still reach
    (the SharePoint wildcard narrowed to the tenant's own hosts); a missing or unreadable
    file allows nothing (fail closed)."""
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return ()
    return _narrowed([str(h).lower() for h in data.get("hosts") or () if str(h).strip()])


def host_allowed(host: str, hosts: Iterable[str]) -> bool:
    host = (host or "").lower().rstrip(".")
    for h in hosts:
        if h.startswith("."):
            if host.endswith(h) or host == h[1:]:
                return True
        elif host == h:
            return True
    return False


def _parsed(result: Any) -> list[Mapping[str, Any]]:
    """The tool result as structured values: a tool call's ``structuredContent`` and each of
    its text parts that is JSON of an object, else the result itself when it is one (a tool's
    own value, or its JSON text)."""
    if isinstance(result, str):
        try:
            got = json.loads(result)
        except ValueError:
            return []
        return [got] if isinstance(got, Mapping) else []
    if not isinstance(result, Mapping):
        return []
    out: list[Mapping[str, Any]] = []
    if isinstance(result.get("structuredContent"), Mapping):
        out.append(result["structuredContent"])
    content = result.get("content")
    if isinstance(content, list):
        for part in content:
            if isinstance(part, Mapping) and part.get("type") == "text" \
                    and isinstance(part.get("text"), str):
                try:
                    got = json.loads(part["text"])
                except ValueError:
                    continue
                if isinstance(got, Mapping):
                    out.append(got)
    if "structuredContent" not in result and "content" not in result:
        out.append(result)
    return out


def lineage(tool: str, result: Any) -> Mapping[str, Any] | None:
    """What ``result`` says it read (``LINEAGE_KEY``), for a tool that states it
    (``LINEAGE_TOOLS``); None: it states none, or its parts disagree (fail closed: the label
    rule then decides). Read from the parsed result, never from a pattern over its text."""
    if tool not in LINEAGE_TOOLS:
        return None
    found = [p.get(LINEAGE_KEY) for p in _parsed(result)]
    if not found or not all(isinstance(f, Mapping) for f in found):
        return None
    if any(f != found[0] for f in found[1:]):
        return None
    return found[0]


def _company_own(said: Mapping[str, Any] | None) -> bool:
    return said is not None and said.get("company_own") is True


def _outside_of(tool: str, said: Mapping[str, Any]) -> str:
    """Why a stated lineage is not the company's own: what it read outside, else why it was
    not measured."""
    outside = said.get("outside")
    named = [_plain(o) for o in outside if _plain(o)] if isinstance(outside, list) else []
    if named:
        return f"{tool}: {named[0]}"
    return f"{tool}: {_plain(said.get('unmeasured')) or 'what it read is unknown'}"


def _plain(value: Any) -> str:
    """A field's text: as given, or an envelope's (the output boundary wraps strings)."""
    if isinstance(value, Mapping) and isinstance(value.get("untrusted_text"), str):
        value = value["untrusted_text"]
    return " ".join(str(value).split())[:120] if isinstance(value, str) else ""


def outside_origin(tool: str, result: Any, arguments: Any = None,
                   tainted_results: Iterable[str] = ()) -> str | None:
    """Why ``result`` carries text written outside the company's systems, or None.
    By where it came from, never by what it says: an envelope whose origin is an outside
    scheme (an unknown scheme counts as outside: fail closed), a tool whose whole result is
    a page or file from outside, a SQL result over a communications view, a read whose
    stated lineage is not all the company's own, or a page of a result that was one. A
    result whose lineage says it read only the company's own records is not outside by the
    Workbench's own label (``injection_guard.WORKBENCH_ORIGIN``); any other origin in it
    still is."""
    if tool in OUTSIDE_TOOLS:
        return tool
    said = lineage(tool, result)
    if said is not None and not _company_own(said):
        return _outside_of(tool, said)
    # the Workbench's own text's origin scheme (``injection_guard.WORKBENCH_ORIGIN``)
    from operating.injection_guard import WORKBENCH_ORIGIN
    workbench = WORKBENCH_ORIGIN.split(":", 1)[0] if _company_own(said) else None
    text = result if isinstance(result, str) else json.dumps(result, ensure_ascii=False,
                                                              default=str)
    for scheme in _ORIGIN.findall(text):
        if scheme not in SYSTEM_SCHEMES and scheme != workbench:
            return f"{tool or 'a read'}: {scheme}"
    views = {v.strip(" '\"\\") for m in _VIEWS.findall(text) for v in m.split(",")}
    hit = sorted(views & outside_views())
    if hit:
        return f"{tool or 'a read'}: {hit[0]}"
    named = set(_SQL_ID.findall(json.dumps(arguments, default=str))) if arguments else set()
    if named & set(tainted_results):
        return f"{tool or 'a read'}: a page of an outside result"
    if _CARRIED.search(text):
        return f"{tool or 'a read'}: saved by a session that read outside text"
    return None


def mark(state: "Taint | None" = None) -> dict[str, list[str]]:
    """What a saved item keeps (``{CARRIED: sources}``) when the session saving it
    (``state``, else the one ``acting`` set for this thread) is tainted; ``{}`` when not."""
    state = state if state is not None else getattr(_ACTING, "state", None)
    if state is None or not state.tainted:
        return {}
    return {CARRIED: list(state.sources[:5])}


def carried(value: Any) -> list[str]:
    """The sources a saved value's mark names (``[]``: it carries none), anywhere in it."""
    if isinstance(value, Mapping):
        got = value.get(CARRIED)
        if isinstance(got, list) and got:
            return [str(g) for g in got]
        return [s for v in value.values() for s in carried(v)]
    if isinstance(value, (list, tuple)):
        return [s for v in value for s in carried(v)]
    return []


class acting:
    """``with acting(state):`` a local tool's call in this thread saves with ``state``'s mark
    (``mark``); the gate wraps every local call in it."""

    def __init__(self, state: "Taint | None") -> None:
        self.state = state

    def __enter__(self) -> None:
        self.before = getattr(_ACTING, "state", None)
        _ACTING.state = self.state

    def __exit__(self, *exc: Any) -> None:
        _ACTING.state = self.before


class Taint:
    """One session's taint state. ``path``: the file the hook reads (made when tainted)."""

    def __init__(self, path: Path | None = None, hosts: Iterable[str] | None = None):
        self.path = path
        self.hosts = tuple(allowed_hosts() if hosts is None else hosts)
        self.sources: list[str] = []
        self._trusted: list[str] = []      # the person's own words (targets may come from)
        self._results: set[str] = set()    # sql:// ids of results read from outside text
        self._read: list[str] = []         # every result's text (a link it showed as written)
        self.held: list[str] = []          # the tools of outbound calls held in this session
        self._lock = threading.Lock()
        if path is not None:
            for stale in (path, person_file(path), hook_refused(path), frozen_mark(path)):
                try:
                    stale.unlink()
                except OSError:
                    pass

    @property
    def tainted(self) -> bool:
        return bool(self.sources)

    def mark(self, source: str) -> None:
        with self._lock:
            first = not self.sources
            if source not in self.sources:
                self.sources.append(source)
        if first and self.path is not None:
            # written before the result reaches the model: the hook never sees a stale state
            self.path.write_text(json.dumps({"tainted": True, "by": source}), encoding="utf-8")

    def task(self, prompt: str, trusted: bool, words: Iterable[str] | None = None) -> None:
        """The turn's task: ``words`` are the person's own (their question and earlier
        turns; default: the whole prompt when ``trusted``): a link they typed may be opened
        and a search they typed may run in a tainted session. A task not ``trusted`` (it
        carries a message or file) taints the session."""
        mine = [w for w in (words if words is not None else ([prompt] if trusted else []))
                if isinstance(w, str) and w.strip()]
        with self._lock:
            self._trusted.extend(mine)
            kept = list(self._trusted)
        if self.path is not None:
            # what the hook may let a built-in web tool search for (written before the turn)
            person_file(self.path).write_text(json.dumps(kept), encoding="utf-8")
        if not trusted:
            # the message or file the task carries is a read too: a link quoted from it as
            # written stays a link (``link_kept``), it is never opened (``refuse``)
            with self._lock:
                self._read.append(prompt)
            self.mark("task")

    def observe(self, tool: str, result: Any, arguments: Any = None) -> None:
        """A result that reaches the model (an error result too: it may quote the source)."""
        with self._lock:
            known = set(self._results)
            self._read.append(result if isinstance(result, str) else
                              json.dumps(result, ensure_ascii=False, default=str))
        why = outside_origin(tool, result, arguments, known)
        if why is None:
            return
        text = result if isinstance(result, str) else json.dumps(result, default=str)
        with self._lock:
            self._results.update(_SQL_ID.findall(text))
        self.mark(why)

    def note_held(self, tool: str) -> None:
        """An outbound call of this session was held (``session_breaker``): later prepared
        writes say so (``outbound_holds``)."""
        with self._lock:
            self.held.append(str(tool))

    def _typed_by_person(self, url: str) -> bool:
        with self._lock:
            return person_typed(url, self._trusted)

    def refuse(self, tool: str, arguments: Any) -> dict[str, Any] | None:
        """The refusal of an outbound call in a tainted session, or None (it may run).
        Tainted, a URL goes out only when the person typed it, or to an allowlisted host
        without a query string or fragment: never one built in the session, and never one
        taken from the outside text itself (a link there may carry what its author wants
        to learn, or count who opened it)."""
        if tool not in OUTBOUND or not self.tainted:
            return None
        url = str((arguments or {}).get("url") or "") if isinstance(arguments, Mapping) else ""
        try:
            parts = urlsplit(url)
            host = parts.hostname or ""
        except ValueError:
            parts, host = None, ""
        if url and self._typed_by_person(url):
            return None
        if parts is not None and host_allowed(host, self.hosts) \
                and not carries_read_value(url, self):
            return None
        return {"ok": False, "error": REFUSAL,
                "reason": ("not sent: this session has read text written outside the "
                           "company (" + ", ".join(self.sources[:5]) + "); from here a link "
                           "is opened only if the person typed it, or on an allowlisted "
                           "system"),
                "detail": HELD_DETAIL}


# what the model is told of a held outbound call: the session goes on, the person decides
HELD_DETAIL = ("Nothing was sent and this chat goes on: keep answering from what you can "
               "read. If the person needs that page or search, show them the exact link or "
               "search text; they can open it themselves or paste it into their next "
               "message, and then it may be opened.")


# --------------------------------------------------------------------------- answers

_MD_LINK = re.compile(r"(!?)\[([^\]\n]*)\]\((https?://[^)\s]+)\)")
_BARE = re.compile(r"(?<![\[(`<])\bhttps?://[^\s<>()`\]]+")
_TRAIL = ".,;:!?'\""
INERT_NOTE = ("{n} link(s) in this answer were left as text, not links: this session read "
              "text written outside the company ({why}), and a link built here could carry "
              "what was read to whoever runs that site.")


def record_hosts(path: Path = ALLOWLIST_FILE, environ: Mapping[str, str] | None = None
                 ) -> tuple[str, ...]:
    """Where the company's own records open (``allowlist.json`` ``record_hosts`` and the
    configured Portal and BC web hosts); unreadable: none (only the allowlist counts)."""
    env = os.environ if environ is None else environ
    try:
        hosts = [str(h).lower() for h in json.loads(path.read_text(encoding="utf-8")).get(
            "record_hosts") or ()]
    except (OSError, ValueError):
        hosts = []
    hosts = list(_narrowed(hosts, env))
    for name in ("PLX_PORTAL_WEB_URL", "PLX_BC_WEB_URL"):
        try:
            h = urlsplit(str(env.get(name) or "")).hostname
        except ValueError:
            h = None
        if h:
            hosts.append(h.lower())
    return tuple(hosts)


def carries_read_value(url: str, state: "Taint") -> bool:
    """Whether ``url``'s path, query or fragment carries a value a read returned in this
    session (a part of three characters or more found in a read result) that is not the
    person's own words. A link to a record (its id in the query, as a read showed it) is
    kept by ``link_kept`` when it appears whole in a read."""
    try:
        parts = urlsplit(url)
    except ValueError:
        return True
    from urllib.parse import parse_qsl, unquote
    pieces = [unquote(x) for x in parts.path.split("/")]
    pieces += [v for pair in parse_qsl(parts.query, keep_blank_values=True) for v in pair]
    pieces += [unquote(parts.fragment)]
    pieces = [x for x in pieces if len(x) >= 3]
    with state._lock:
        reads, mine = list(state._read), list(state._trusted)
    return any(any(x in r for r in reads) and not person_typed(x, mine) for x in pieces)


def link_kept(url: str, state: "Taint", internal_hosts: Iterable[str] = ()) -> bool:
    """Whether a link in an answer or draft of a tainted session stays a link: its host is
    allowlisted or one of the company's own record hosts, the person typed it, or a read
    result showed it exactly as written (not built here). An untainted session keeps all."""
    if not state.tainted:
        return True
    try:
        host = (urlsplit(url).hostname or "").lower()
    except ValueError:
        return False
    if state._typed_by_person(url):
        return True
    with state._lock:
        if any(url in t for t in state._read):
            return True
    # the company's own and allowlisted hosts too: never with a value read here in it
    return (host_allowed(host, state.hosts) or host_allowed(host, tuple(internal_hosts))) \
        and not carries_read_value(url, state)


def inert_links(text: str, state: "Taint | None",
                internal_hosts: Iterable[str] = ()) -> tuple[str, list[str]]:
    """(``text`` with every link ``link_kept`` refuses left as its visible text only, the
    links it neutralised). A markdown link keeps its label; a bare URL is shown as code (it
    reads the same, the app does not link it). Nothing else in the text changes."""
    if state is None or not state.tainted or not text:
        return text, []
    hosts = tuple(internal_hosts) or record_hosts()
    gone: list[str] = []

    def md(m: "re.Match[str]") -> str:
        url = m.group(3)
        if link_kept(url, state, hosts):
            return m.group(0)
        gone.append(url)
        return m.group(2) or f"`{url}`"

    def bare(m: "re.Match[str]") -> str:
        raw = m.group(0)
        url = raw.rstrip(_TRAIL)
        if link_kept(url, state, hosts):
            return raw
        gone.append(url)
        return f"`{url}`" + raw[len(url):]
    out = _MD_LINK.sub(md, text)
    out = _BARE.sub(bare, out)
    return out, gone


def inert_note(state: "Taint", gone: Sequence[str]) -> str | None:
    """The working line that says why links were left as text (None: none were)."""
    if not gone:
        return None
    return INERT_NOTE.format(n=len(gone), why=", ".join(state.sources[:3]))


# --------------------------------------------------------------------------- writes

# what an unattended write waits for when it would carry what it read somewhere new
NEW_RECIPIENT = "needs_person:new_recipient"
BUILT_LINK = "needs_person:link_built_from_content"
_ADDRESS = re.compile(r"[A-Za-z0-9._%+'-]+@[A-Za-z0-9.-]+\.[A-Za-z]{2,}")
_LINK = re.compile(r"https?://[^\s<>\"')\]]+")


def _strings(value: Any) -> list[str]:
    if isinstance(value, str):
        return [value]
    if isinstance(value, Mapping):
        return [s for v in value.values() for s in _strings(v)]
    if isinstance(value, (list, tuple)):
        return [s for v in value for s in _strings(v)]
    return []


def needs_person(action: Mapping[str, Any], item: Mapping[str, Any],
                 internal_domains: Iterable[str] = ()) -> list[str]:
    """Why an unattended (no person's approval) autopilot action waits for the person
    ([]: it runs as before). Every autopilot item is built from what its model read, so an
    action is held only when it would carry that to a NEW destination: a message or invite
    to an address that is neither a participant of the thread it answers (the trigger's
    sender and recipients, ``happened``) nor inside the company (``internal_domains``), or
    a link in what it says that the thread did not already carry (a URL built from what was
    read). Replies within the conversation, Planner tasks and Mission Control notes go on
    as before. Money never runs unattended (class B, ``write_classes``)."""
    happened = (item.get("body") or {}).get("happened") or {}
    thread = " ".join(_strings(happened)).lower()
    participants = {a.lower() for a in _ADDRESS.findall(thread)}
    inside = {d.lower().lstrip("@") for d in internal_domains if str(d).strip()}
    said = _strings(action.get("payload"))
    why: list[str] = []
    for address in _ADDRESS.findall(" ".join(said)):
        a = address.lower()
        if a not in participants and a.rsplit("@", 1)[1] not in inside:
            why.append(NEW_RECIPIENT)
            break
    for link in _LINK.findall(" ".join(said)):
        if link.lower() not in thread:
            why.append(BUILT_LINK)
            break
    return why


# what a prepared write of a tainted session carries (``prepared_writes``) and the reasons
# its confirm must acknowledge (``autopilot_write.routine``, one definition for the card and
# the executor). Plain sentences: the card shows them as written.
OUTBOUND_MARK = "outbound_hold"
HOLD_READ = ("This chat read an email, chat, file or web page written outside the company "
             "before it prepared this. Check every recipient, word and attachment below, "
             "since this is exactly what leaves when you confirm.")
HOLD_TRIED = ("This chat also tried to open a link or search the web with text you did not "
              "type, and that was stopped. Make sure this is what you asked for.")


def outbound_mark(state: "Taint | None" = None) -> dict[str, Any]:
    """What a write prepared in a tainted session keeps (``{OUTBOUND_MARK: {"untrusted_by":
    sources, "held": n}}``): the session ``state``, else the one ``acting`` set for this
    thread; ``{}`` when it is not tainted (an untainted session's write is unchanged)."""
    state = state if state is not None else getattr(_ACTING, "state", None)
    if state is None or not state.tainted:
        return {}
    with state._lock:
        held = len(state.held)
    return {OUTBOUND_MARK: {"untrusted_by": list(state.sources[:5]), "held": held}}


def outbound_holds(item: Mapping[str, Any]) -> list[str]:
    """The reasons a write ``item`` waits for the person's acknowledged confirm because the
    session that prepared it read outside text ([]: it carries no mark). Every action of such
    an item is held, whatever system it writes: a value written anywhere can be carried on
    from there, and the card shows exactly what it is. A mark that is not the shape
    ``outbound_mark`` writes holds too (fail closed)."""
    if OUTBOUND_MARK not in item:
        return []
    mark_ = item.get(OUTBOUND_MARK)
    held = mark_.get("held") if isinstance(mark_, Mapping) else None
    if not isinstance(held, int) or isinstance(held, bool) or held < 0:
        return [HOLD_READ, HOLD_TRIED]
    return [HOLD_READ] + ([HOLD_TRIED] if held else [])


# --------------------------------------------------------------------------- the hook


def hook_settings(taint_file: Path) -> str:
    """The ``--settings`` JSON for a session with built-in outbound tools: a PreToolUse
    hook that refuses them once ``taint_file`` exists (or its state cannot be read)."""
    command = f"{sys.executable} -I {Path(__file__).resolve()} hook {taint_file}"
    return json.dumps({"hooks": {"PreToolUse": [
        {"matcher": "|".join(sorted(OUTBOUND_BUILTIN)),
         "hooks": [{"type": "command", "command": command}]}]}})


def person_file(taint_file: Path) -> Path:
    """Beside the taint file: the person's own typed words of the session (JSON list)."""
    return taint_file.with_name(taint_file.name + ".person.json")


def hook_refused(taint_file: Path) -> Path:
    """Beside the taint file: one line per built-in web call the hook refused (the session's
    breaker, ``operating.session_breaker``, reads it and freezes the session)."""
    return taint_file.with_name(taint_file.name + ".refused")


def frozen_mark(taint_file: Path) -> Path:
    """Beside the taint file: exists once the session's breaker froze it; the hook then
    refuses every call."""
    return taint_file.with_name(taint_file.name + ".frozen")


def _norm(text: str) -> str:
    return " ".join(str(text).lower().split())


def person_typed(value: str, words: Iterable[str]) -> bool:
    """Whether ``value`` (a search query or URL) is in the person's own typed words."""
    v = _norm(value)
    return bool(v) and any(v in _norm(w) for w in words)


def hook(taint_file: str, stdin: Any = None) -> int:
    """Exit 0: the call may go; 2: refused (Claude Code shows stderr to the model). Tainted,
    a built-in web call goes only when its query or URL is the person's own typed text."""
    try:
        raw = (stdin or sys.stdin).read()
    except OSError:
        raw = ""
    if not taint_file:
        sys.stderr.write(f"{REFUSAL}: no taint state for this session\n")
        return 2
    path = Path(taint_file)
    try:
        if not path.parent.is_dir():
            raise OSError("no session directory")
        tainted = path.exists()
    except OSError:
        sys.stderr.write(f"{REFUSAL}: the session's taint state cannot be read\n")
        return 2
    if frozen_mark(path).exists():
        sys.stderr.write(f"{FROZEN}: this session was stopped by its circuit breaker; no "
                         "further tool call runs.\n")
        return 2
    if not tainted:
        return 0
    call: Any = {}
    try:
        call = json.loads(raw or "{}")
        given = call.get("tool_input") or {}
        value = str(given.get("query") or given.get("url") or "")
        words = json.loads(person_file(path).read_text(encoding="utf-8"))
    except (OSError, ValueError, AttributeError):
        value, words = "", []
    if value and person_typed(value, words if isinstance(words, list) else []):
        return 0
    try:
        # the session's breaker reads it at its next call and freezes the session
        with hook_refused(path).open("a", encoding="utf-8") as out:
            out.write(json.dumps({"tool": str(call.get("tool_name") or "")
                                  if isinstance(call, dict) else ""}) + "\n")
    except OSError:
        sys.stderr.write(f"{REFUSAL}: the refusal could not be recorded for the session\n")
    sys.stderr.write(f"{REFUSAL}: this session has read text written outside the company "
                     "(mail, Teams, files or web pages); from here a web search or page goes "
                     "out only when the person typed it, so nothing read can leave in a "
                     f"query. {HELD_DETAIL}\n")
    return 2


if __name__ == "__main__":
    if len(sys.argv) >= 2 and sys.argv[1] == "hook":
        raise SystemExit(hook(sys.argv[2] if len(sys.argv) > 2 else os.environ.get(
            "PLX_TAINT_FILE", "")))
    raise SystemExit(2)
