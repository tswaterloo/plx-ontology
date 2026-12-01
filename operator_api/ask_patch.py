"""One sentence of an answer replaced, never the whole answer written again (Fable spec
16.2 item 5 and 16.4 F-R1: the whole-answer repair turn made the model rewrite its answer in
19 of 42 answers). A host finds the sentences that need a second look (a reference that does
not resolve, a figure no result holds, a sentence the covering-read pass listed), sends them
back numbered with why, and swaps in only what the session returns for each number:

* ``N. <new sentence>`` replaces sentence N;
* ``N. stands`` keeps it as written (a flag that proved wrong costs a read and changes
  nothing);
* ``N. drop`` takes it out;
* a number the reply does not mention keeps its sentence, and the turn says so
  (``Applied``: ``kept`` lists them).

A sentence is a line or a run ending at . ! or ? followed by a space: the split is of the
text's layout only and reads no meaning from it."""
from __future__ import annotations

import re
from dataclasses import dataclass, field
from typing import Optional, Sequence

_END = re.compile(r"(?<=[.!?])\s+(?=[A-Z0-9*{\"'(\[])")
_LIST_PREFIX = re.compile(r"^([ \t]*(?:[-*+]|\d+[.)])\s+)")
_WORD_TOK = re.compile(r"[a-z0-9]+")
STANDS = "stands"
DROP = "drop"


@dataclass
class Patch:
    start: int
    end: int
    sentence: str
    why: str
    ask: str = ""


@dataclass
class Applied:
    text: str
    replaced: int = 0
    dropped: int = 0
    stood: int = 0
    kept: list[int] = field(default_factory=list)   # numbers the reply did not answer
    changes: list[dict] = field(default_factory=list)   # {n, was, now}: what each swap replaced


def spans(text: str) -> list[tuple[int, int]]:
    """The sentences of ``text`` as (start, end), in order; fenced blocks and table rows
    are never split (a row is one unit), blank lines belong to no sentence."""
    out: list[tuple[int, int]] = []
    fenced = False
    pos = 0
    for line in text.splitlines(keepends=True):
        body = line.rstrip("\r\n")
        start = pos
        pos += len(line)
        if body.lstrip().startswith("```"):
            fenced = not fenced
            continue
        if fenced or not body.strip():
            continue
        if body.lstrip().startswith("|"):
            out.append((start, start + len(body)))
            continue
        last = 0
        for m in _END.finditer(body):
            if body[last:m.start()].strip():
                out.append((start + last, start + m.start()))
            last = m.end()
        if body[last:].strip():
            out.append((start + last, start + len(body)))
    return out


def sentence_with(text: str, needle: str, after: int = 0) -> Optional[tuple[int, int]]:
    """The span of the first sentence holding ``needle`` (at or after ``after``)."""
    at = text.find(needle, after)
    if at < 0:
        return None
    return next(((a, b) for a, b in spans(text) if a <= at < b), None)


def find(text: str, quoted: str) -> Optional[tuple[int, int]]:
    """The span of the sentence(s) a flag quotes: exact span(s) first (spanning every
    sentence covered by a verbatim multi-sentence quote), else a contiguous run of
    same-paragraph sentences covered by a multi-sentence quote with different spacing,
    else the single sentence holding or held by the quote."""
    quoted_raw = str(quoted or "").strip()
    quoted = " ".join(quoted_raw.split())
    if not quoted:
        return None
    all_spans = spans(text)
    for needle in (quoted_raw, quoted):
        at = text.find(needle)
        if at >= 0:
            end_at = at + len(needle) - 1
            first = next(((a, b) for a, b in all_spans if a <= at < b), None)
            last = next(((a, b) for a, b in all_spans if a <= end_at < b), None)
            if first and last:
                return first[0], last[1]
            if first:
                return first
    flat = [(a, b, " ".join(text[a:b].split())) for a, b in all_spans]
    for a, b, s in flat:
        if quoted == s or quoted in s:
            return a, b
    # Multi-sentence quote: cover every consecutive same-paragraph sentence contained in
    # ``quoted`` instead of truncating to the first sentence (which leaves the rest
    # dangling and duplicated when patched).
    for i, (a, b, s) in enumerate(flat):
        if len(s) > 12 and s in quoted:
            end_b = b
            j = i
            while j + 1 < len(flat):
                na, nb, ns = flat[j + 1]
                gap = text[end_b:na]
                if "\n\n" in gap or "\r\n\r\n" in gap:
                    break
                if ns and ns in quoted:
                    end_b = nb
                    j += 1
                else:
                    break
            return a, end_b
    return None


def message(patches: Sequence[Patch], intro: str, how: str) -> str:
    lines = [intro]
    for n, p in enumerate(patches, 1):
        lines.append(f'{n}. "{p.sentence.strip()}"\n   Why: {p.why}'
                     + (f"\n   Settle it with: {p.ask}" if p.ask else ""))
    lines.append(how)
    lines.append('Reply with one line per number and nothing else: "N. <the replacement for '
                 'that one sentence>", or "N. stands" if the read shows it holds as written, '
                 'or "N. drop" to leave it out. Keep any leading bullet/indent, do not repeat '
                 'adjacent sentences before or after it, and keep the rest of your answer as it is.')
    return "\n".join(lines)


_LINE = re.compile(r"(?m)^\s*(\d+)[.)]\s*(.*)$")


def replies(reply: str) -> dict[int, str]:
    """``{number: text}`` from a reply of numbered lines (a number's text runs to the next
    number)."""
    got: dict[int, str] = {}
    marks = list(_LINE.finditer(reply or ""))
    for i, m in enumerate(marks):
        end = marks[i + 1].start() if i + 1 < len(marks) else len(reply)
        got[int(m.group(1))] = (m.group(2) + reply[m.end():end]).strip()
    return got


def _says(reply: str, word: str) -> bool:
    """The reply's first word is ``word`` (alone, or followed by punctuation and any
    explanation): the protocol's word, never text for the answer."""
    return re.match(rf"(?i){word}\s*(?:[.!:;,\u2014-]|$)", reply.strip()) is not None


def _norm_words(text: str) -> list[str]:
    return _WORD_TOK.findall(str(text or "").lower())


def _is_redundant_neighbor(replacement_tail: str, neighbor: str) -> bool:
    """True when ``neighbor`` (the sentence immediately after a patched span) is an exact
    or near-exact duplicate of ``replacement_tail`` (or its trailing clause)."""
    wa = _norm_words(replacement_tail)
    wb = _norm_words(neighbor)
    if not wa or not wb:
        return False
    if wa == wb and len(wb) >= 3:
        return True
    # Neighbor is an exact trailing clause of the replacement (e.g. replacement ended with
    # "...and no Teams messages were recorded for 29 Nov." right before "No Teams messages
    # were recorded for 29 Nov.").
    if len(wb) >= 4 and len(wa) >= len(wb) and wa[-len(wb):] == wb:
        return True
    if min(len(wa), len(wb)) >= 5:
        sa, sb = set(wa), set(wb)
        jaccard = len(sa & sb) / len(sa | sb)
        if jaccard >= 0.75:
            return True
    return False


def _next_same_line_sentence(text: str, pos: int) -> Optional[tuple[int, int]]:
    """Span of the immediately following sentence on the same line/paragraph after ``pos``."""
    rest = text[pos:]
    if not rest or rest.startswith("\n") or rest.startswith("\r"):
        return None
    line_end = rest.find("\n")
    line = rest if line_end < 0 else rest[:line_end]
    stripped_lead = len(line) - len(line.lstrip(" \t"))
    body = line[stripped_lead:]
    if not body or body.startswith("|") or body.startswith("```"):
        return None
    m = _END.search(body)
    s_end = stripped_lead + (m.start() if m else len(body.rstrip()))
    return pos + stripped_lead, pos + s_end


def apply(text: str, patches: Sequence[Patch], reply: str) -> Applied:
    """``text`` with each patch's sentence swapped for the reply to its number. A reply for
    a number that is neither a sentence, ``stands`` nor ``drop`` replaces the sentence.
    Preserves leading markdown list prefixes and drops any redundant duplicate sentence
    left immediately after a patched span."""
    said = replies(reply)
    out = Applied(text)
    work = []
    for n, p in enumerate(patches, 1):
        got = said.get(n)
        if got is None or got == "":
            out.kept.append(n)
        elif _says(got, STANDS):
            out.stood += 1   # "stands. Both lines ..." is still "stands": none of it is spliced
        else:
            new = "" if got.lower().rstrip(".") == DROP else got
            if new:
                # Preserve leading markdown bullet/numbered prefix if the model dropped it.
                orig_pref = _LIST_PREFIX.match(p.sentence)
                if orig_pref and not _LIST_PREFIX.match(new):
                    new = orig_pref.group(1) + new.lstrip()
            work.append((p.start, p.end, new))
            out.changes.append({"n": n, "was": p.sentence, "now": new})
    for start, end, new in sorted(work, reverse=True):
        splice_end = end
        if new:
            nxt = _next_same_line_sentence(out.text, end)
            if nxt is not None:
                n_start, n_end = nxt
                # Compare the replacement's last sentence against the next sentence.
                new_sents = [new[a:b] for a, b in spans(new)]
                tail_sent = new_sents[-1] if new_sents else new
                if _is_redundant_neighbor(tail_sent, out.text[n_start:n_end]):
                    splice_end = n_end
        out.text = out.text[:start] + new + out.text[splice_end:]
        if new:
            out.replaced += 1
        else:
            out.dropped += 1
    return out
