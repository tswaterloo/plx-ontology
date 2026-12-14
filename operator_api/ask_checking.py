"""Quick, then checked: the Ask shows its answer as soon as it has one, marked as being
checked, and goes on checking it in the same session (``plx.checking``).

The model decides whether and what to check; nothing here decides it (owner 12-08: no
method, rule or threshold). What the host offers is a capability and a contract:

* ``plx.checking {against}``: the answer written so far (the words of the model's current
  message, else of its last message with words) goes to the person at once, shown as being
  checked against ``against`` (the stream's ``checking``). The session goes on in the same
  turn; its reads are progress steps, never shown as the answer.
* ``plx.checking {against, holds, why}``: the check's result. ``holds`` true: the answer
  stands; the session's last message is the answer as the person keeps it (the words shown
  while checking were written before the evidence was in, and may be progress: never
  joined to it; they stand only when nothing is written after). ``holds`` false: what the
  model writes next is the corrected answer and replaces it, with ``why``.

The answer then carries ``checked`` (``settle``): ``checked`` (held), ``corrected`` (replaced,
with why and the answer it replaced), ``doubted`` (found not to hold and nothing rewritten:
the earlier answer stays, said with why) or ``unfinished`` (a check was started and the
session ended without its result: said, never presented as checked). A session that never
calls the tool answers as before (``checked`` None).

The tool reads and writes nothing; its calls are read back from the session's events, each
paired with the words the stream held when it was called (``Streamed``), in order. A call
whose arguments are not of this contract is refused by the tool, said to the model, and
ignored here."""
from __future__ import annotations

from typing import Any, Mapping, Optional, Sequence

from operating.agent_session import LocalTool

NAME = "plx.checking"
MAX_AGAINST = MAX_WHY = 20000  # abuse guard: over it the call is refused with this reason, never cut

# The capability, said once in the Ask's prompt (a format the host prints, not a method)
PROMPT_LINE = (
    "- Quick, then checked: once you have an answer you can let the person read it while you "
    "check it: plx.checking {against: what you check it against} shows your answer so far, "
    "marked as being checked. Then plx.checking {against, holds, why}: holds true, and what "
    "you write after is your final answer; holds false, and what you write after is the "
    "corrected answer, which replaces it.")

SPEC = {
    "name": NAME,
    "description": (
        "Show the answer you have written so far to the person now, marked as being checked "
        "against `against`, and go on checking it in this session ({against}). When the check "
        "is done: {against, holds, why}. holds true: the answer stands; what you write "
        "next is your final answer. holds false: what you write next is the corrected answer "
        "and replaces it; why says what the check found."),
    "inputSchema": {
        "type": "object", "additionalProperties": False, "required": ["against"],
        "properties": {
            "against": {"type": "string", "maxLength": MAX_AGAINST,
                        "description": "the source or figure you check the answer against, "
                                       "in the person's words: it is printed under the "
                                       "answer as 'Checked against ...' (the system, report "
                                       "or figure as they know it, no table or column "
                                       "names)"},
            "holds": {"type": "boolean"},
            "why": {"type": "string", "maxLength": MAX_WHY}}},
    "annotations": {"readOnlyHint": True, "destructiveHint": False},
}

STATES = ("checked", "corrected", "doubted", "unfinished")


def refused(args: Any) -> Optional[str]:
    """Why ``args`` is not of the contract (None: it is)."""
    if not isinstance(args, Mapping):
        return "the arguments are an object: {against, holds?, why?}"
    extra = sorted(set(args) - {"against", "holds", "why"})
    if extra:
        return "unknown argument(s): " + ", ".join(map(str, extra))
    against = args.get("against")
    if not isinstance(against, str) or not against.strip():
        return "against: the source or figure you check the answer against"
    if len(against) > MAX_AGAINST:
        return f"against: at most {MAX_AGAINST} characters ({len(against)} given)"
    if "holds" in args and not isinstance(args["holds"], bool):
        return "holds: true or false, as the check found"
    why = args.get("why")
    if why is not None and (not isinstance(why, str) or len(why) > MAX_WHY):
        return f"why: text of at most {MAX_WHY} characters"
    if args.get("holds") is False and not (isinstance(why, str) and why.strip()):
        return "why: what the check found, when the answer does not hold"
    return None


def call(args: Mapping[str, Any]) -> dict[str, Any]:
    """The tool's answer to the model (it reads and writes nothing)."""
    why = refused(args)
    if why is not None:
        return {"ok": False, "error": "refused", "message": why}
    if "holds" not in args:
        return {"ok": True, "message": "The person is reading your answer as written so far, "
                                       "marked as being checked against "
                                       f"{args['against'].strip()}. Call plx.checking again "
                                       "with holds when the check is done."}
    if args["holds"]:
        return {"ok": True, "message": "Recorded: the answer stands. Write your final answer "
                                       "now; your last message is the answer."}
    return {"ok": True, "message": "Recorded: the answer does not hold. Write the corrected "
                                   "answer now; it replaces the one shown."}


def tool() -> LocalTool:
    return LocalTool(spec=SPEC, call=call)


def is_call(name: Any) -> bool:
    """Whether a tool name (the catalogue's or Claude Code's ``mcp__<server>__plx_checking``)
    is this tool."""
    return str(name or "").split("__")[-1].replace(".", "_") == NAME.replace(".", "_")


def _joined(first: str, then: str) -> str:
    first, then = (first or "").strip(), (then or "").strip()
    if not then or then == first:
        return first
    if not first:
        return then
    return first + "\n\n" + then


def settle(calls: Sequence[tuple[Mapping[str, Any], str]], final_text: str
           ) -> tuple[str, Optional[dict[str, Any]]]:
    """(the answer's words as the model wrote them, its ``checked`` state) from the session's
    ``plx.checking`` calls in order, each with the words the stream held when it was made
    (``calls``: (arguments, words)), and the session's last message (``final_text``). A call
    the tool refused is skipped. No call: the last message as it is, ``None``."""
    current: Optional[dict[str, Any]] = None
    for args, words in calls:
        if refused(args) is not None:
            continue
        against = str(args["against"]).strip()
        if "holds" not in args or current is None or current["holds"] is not None:
            # a check starts (or a result with no start of its own: the words it was
            # called after are the answer it is about)
            current = {"against": against, "words": words or "", "holds": None, "why": None}
        current["against"] = against
        if "holds" in args:
            current["holds"] = bool(args["holds"])
            why = args.get("why")
            current["why"] = why.strip() if isinstance(why, str) and why.strip() else None
    if current is None:
        return final_text, None
    earlier = current["words"]
    out: dict[str, Any] = {"against": current["against"], "why": current["why"]}
    if current["holds"] is True:
        out["state"] = "checked"
        # the last message is the answer; the words held when the check started may be
        # the model's progress line, so they are never joined in front of it (12-09)
        return (final_text if (final_text or "").strip() else earlier), out
    if current["holds"] is False:
        if (final_text or "").strip() and final_text.strip() != earlier.strip():
            out.update(state="corrected", before=earlier)
            return final_text, out
        out["state"] = "doubted"
        return earlier or final_text, out
    out["state"] = "unfinished"
    return _joined(earlier, final_text), out


__all__ = ["MAX_AGAINST", "MAX_WHY", "NAME", "PROMPT_LINE", "SPEC", "STATES", "call",
           "is_call", "refused", "settle", "tool"]
