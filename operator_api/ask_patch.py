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
    restated: int = 0   # untouched sentences taken out: a replacement said them again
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


# how much of two sentences' words the other holds for one to restate the other (both ways,
# counted as multisets): a sentence the reply rewrote and its stale copy left beside it differ
# by a joining word or two ("..., and most of the others" / "... . Most of the others")
RESTATED_SHARE = 0.85
RESTATED_MIN_WORDS = 5
REPEAT_MIN_WORDS = 4   # non-adjacent repeat of fewer words is left alone
ADJACENT_REPEAT_MIN_WORDS = 2   # adjacent exact repeat on the same line ("Mostly, yes. Mostly, yes."); 1-word ("Yes. Yes.") stays


def _share(a: list[str], b: list[str]) -> float:
    """The share of ``a``'s words (as a multiset) that ``b`` holds."""
    from collections import Counter
    if not a:
        return 0.0
    ca, cb = Counter(a), Counter(b)
    return sum(min(n, cb[w]) for w, n in ca.items()) / len(a)


def _restated(stale: str, new_sents: Sequence[str]) -> bool:
    """Whether ``stale`` (a sentence the reply did not touch) says again what the reply's
    sentences ``new_sents`` say: a near copy of one of them (``_is_redundant_neighbor``),
    or the words of one of them or of two in a row, both ways at ``RESTATED_SHARE``."""
    wb = _norm_words(stale)
    # a figure or a capitalised word (a name, a code) of the sentence that the reply does
    # not hold: the sentence is about something else ("Acme shipped ..." is no copy of
    # "Beta shipped ..."), so it stays
    marked = {t.lower() for t in re.findall(r"[A-Za-z0-9]+", stale)
              if t[0].isupper() or any(c.isdigit() for c in t)}
    if marked - set(_norm_words(" ".join(new_sents))):
        return False
    if len(wb) < RESTATED_MIN_WORDS:
        return any(_is_redundant_neighbor(r, stale) for r in new_sents)
    runs = [list(new_sents[i:i + k]) for k in (1, 2) for i in range(len(new_sents) - k + 1)]
    for run in runs:
        if len(run) == 1 and _is_redundant_neighbor(run[0], stale):
            return True
        wa = _norm_words(" ".join(run))
        if len(wa) >= RESTATED_MIN_WORDS and _share(wb, wa) >= RESTATED_SHARE \
                and _share(wa, wb) >= RESTATED_SHARE:
            return True
    return False


def _paragraph(text: str, at: int) -> tuple[int, int]:
    """The paragraph (a run of lines with no blank line) holding position ``at``."""
    start = text.rfind("\n\n", 0, at)
    start = 0 if start < 0 else start + 2
    end = text.find("\n\n", at)
    return start, len(text) if end < 0 else end


def _cut_span(text: str, start: int, end: int) -> tuple[int, int]:
    """``(start, end)`` widened to take the spaces that joined the sentence to the next
    one on its line (or, last on its line, to the one before)."""
    after = end
    while after < len(text) and text[after] in " \t":
        after += 1
    if after > end and after < len(text) and text[after] not in "\r\n":
        return start, after
    before = start
    while before > 0 and text[before - 1] in " \t":
        before -= 1
    if before > 0 and text[before - 1] not in "\r\n":
        return before, end
    return start, end


def repeated(text: str) -> list[tuple[int, int]]:
    """The sentences of ``text`` that repeat, word for word (case, spacing and punctuation
    aside), an earlier sentence of at least ``REPEAT_MIN_WORDS`` words ON THE SAME LINE,
    or the immediately preceding sentence of at least ``ADJACENT_REPEAT_MIN_WORDS`` words
    on the same line (e.g. ``Mostly, yes. Mostly, yes.``): the same sentence on another
    line (under another heading, bullet or paragraph) is another item's own fact
    ("### Ross / No emails ..." and "### Jesse / No emails ...") and stays. Table rows
    and fenced blocks are not sentences here."""
    seen: set[tuple[int, tuple[str, ...]]] = set()
    prev: Optional[tuple[int, tuple[str, ...]]] = None
    out = []
    for a, b in spans(text):
        if text[a:b].lstrip().startswith("|"):
            prev = None
            continue
        words = tuple(_norm_words(text[a:b]))
        if not words:
            prev = None
            continue
        line = text.rfind("\n", 0, a)   # the line the sentence is on, by its start
        key = (line, words)
        if (len(words) >= ADJACENT_REPEAT_MIN_WORDS and prev == key) \
                or (len(words) >= REPEAT_MIN_WORDS and key in seen):
            out.append((a, b))
        if len(words) >= REPEAT_MIN_WORDS:
            seen.add(key)
        prev = key
    return out


def without_repeats(text: str) -> tuple[str, int]:
    """``text`` with every sentence that repeats an earlier one on its line (``repeated``) taken out,
    and how many were: the last check before an answer is shown (no answer ships a
    sentence twice; 12-03 a patched answer said one sentence twice in its first
    paragraph)."""
    again = repeated(text)
    for a, b in sorted(again, reverse=True):
        a, b = _cut_span(text, a, b)
        text = text[:a] + text[b:]
    return text, len(again)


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
    # the sentence right before or after a patched one (same paragraph) that the reply did
    # not touch, and that says again what the replacement says, goes with it (12-03: the reply restated the sentence before the
    # patched one, and the answer said it twice); a patched sentence itself never goes here
    touched = [(start, end) for start, end, _ in work]
    stale: set[tuple[int, int]] = set()
    for start, end, new in work:
        if not new:
            continue
        new_sents = [new[a:b] for a, b in spans(new)] or [new]
        lo, hi = _paragraph(out.text, start)
        near = [(a, b) for a, b in spans(out.text) if lo <= a and b <= hi]
        # the sentences right before and right after the patched one, in its paragraph
        before = [sp for sp in near if sp[1] <= start][-1:]
        after = [sp for sp in near if sp[0] >= end][:1]
        for a, b in before + after:
            if any(a < e and s_ < b for s_, e in touched):
                continue
            if out.text[a:b].lstrip().startswith("|"):
                continue
            if _restated(out.text[a:b], new_sents):
                stale.add((a, b))
    edits = [(start, end, new) for start, end, new in work] + \
        [(*_cut_span(out.text, a, b), None) for a, b in stale]
    for start, end, new in sorted(edits, key=lambda e: e[0], reverse=True):
        if new is None:
            out.text = out.text[:start] + out.text[end:]
            out.restated += 1
            continue
        out.text = out.text[:start] + new + out.text[end:]
        if new:
            out.replaced += 1
        else:
            out.dropped += 1
    return out
