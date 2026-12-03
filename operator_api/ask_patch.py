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

_END = re.compile(r"(?:(?<=[.!?])|(?<=[.!?]\*\*)|(?<=[.!?][\"')\]])|(?<=[.!?]\*\*[\"')\]]))\s+(?=[A-Z0-9*{\"'(\[])")
_LIST_PREFIX = re.compile(r"^([ \t]*(?:[-*+]|\d+[.)])\s+)")
_WORD_TOK = re.compile(r"[a-z0-9]+")
_FENCE_LINE = re.compile(r"^[ \t]*```")
_INLINE_CODE = re.compile(r"`[^`\n]*`")
_FENCED_BLOCK = re.compile(r"```+.*?(?:```+|$)", re.S)
_BOLD_MARK = re.compile(r"(?<!\*)\*{2,3}(?!\*)")
_REF_SPAN = re.compile(r"\{\{[^{}]*\}\}")
_SOURCE_MARK_ONE = (
    r"(?:(?:graph-mail|teams-chat|teams-channel|calendar-event|meeting-transcript|"
    r"sharepoint|original|planner-task)://[A-Za-z0-9_.:/@+=!,%~-]{4,}?|"
    r"(?:sql|doc)://[0-9a-f]{20}#row=[0-9]{1,5})"
)
_TRAILING_SOURCE_MARKS = re.compile(
    rf"(?:\s*\{{\{{\s*{_SOURCE_MARK_ONE}(?:\s*[,;]\s*{_SOURCE_MARK_ONE})*\s*\}}\}})+\s*$"
)
_ATX_HEADING = re.compile(r"^[ \t]*(#{1,6})[ \t]+\S")
_BOLD_COLON_HEADING = re.compile(r"^[ \t]*\*\*[^*\n]{1,120}?\*\*:[ \t]*$|^[ \t]*\*\*[^*\n]{1,120}?:\*\*[ \t]*$")
_PLAIN_COLON_HEADING = re.compile(r"^[ \t]*[A-Z][^|\n]{1,100}:[ \t]*$")
STANDS = "stands"
DROP = "drop"


@dataclass
class Patch:
    start: int
    end: int
    sentence: str
    why: str
    ask: str = ""
    kinds: tuple[str, ...] = ()


@dataclass
class Applied:
    text: str
    replaced: int = 0
    dropped: int = 0
    stood: int = 0
    restated: int = 0   # untouched sentences taken out: a replacement said them again
    rejected: int = 0   # patches rejected because they would corrupt markdown/section structure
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


def _heading_level(line: str) -> Optional[int]:
    """Return a section heading's nesting level (1..6 for ATX ``#`` headings, 7 for
    standalone colon lead-in headings such as ``**What to chase, in order:**`` or
    ``What to chase, in order:``), or None for a non-heading line."""
    stripped = line.strip()
    if not stripped or stripped.startswith("|") or _LIST_PREFIX.match(line):
        return None
    m = _ATX_HEADING.match(line)
    if m:
        return len(m.group(1))
    if _BOLD_COLON_HEADING.match(line):
        return 7
    if _PLAIN_COLON_HEADING.match(line) and ". " not in stripped[:-1]:
        return 7
    return None


def _empty_headings(text: str) -> list[tuple[int, str]]:
    """Headings in ``text`` that have ZERO non-heading body lines before the next heading
    of equal or higher level (or end of text)."""
    lines = text.splitlines()
    in_fence = False
    meta: list[tuple[int, Optional[int], bool, str]] = []
    for idx, ln in enumerate(lines):
        if _FENCE_LINE.match(ln):
            in_fence = not in_fence
            meta.append((idx, None, True, ln))
            continue
        if in_fence:
            meta.append((idx, None, True, ln))
            continue
        lvl = _heading_level(ln)
        has_body = bool(ln.strip()) and lvl is None
        meta.append((idx, lvl, has_body, ln))
    empty: list[tuple[int, str]] = []
    for i, (idx, lvl, _has_body, ln) in enumerate(meta):
        if lvl is None:
            continue
        found_body = False
        for _jidx, next_lvl, next_body, _nln in meta[i + 1:]:
            if next_lvl is not None and next_lvl <= lvl:
                break
            if next_body:
                found_body = True
                break
        if not found_body:
            empty.append((idx, ln.strip()))
    return empty


def _unbalanced_bold_count(text: str) -> int:
    """Count paragraphs and list/table lines holding an odd number of ``**``/``***``
    markers (outside fenced blocks and inline code)."""
    cleaned = _FENCED_BLOCK.sub("", text)
    cleaned = _INLINE_CODE.sub("", cleaned)
    bad = 0
    for para in re.split(r"\r?\n[ \t]*\r?\n", cleaned):
        if not para.strip():
            continue
        if len(_BOLD_MARK.findall(para)) % 2 == 1:
            bad += 1
        for ln in para.splitlines():
            if _LIST_PREFIX.match(ln) or ln.lstrip().startswith("|"):
                if len(_BOLD_MARK.findall(ln)) % 2 == 1:
                    bad += 1
    return bad


def _unbalanced_fences(text: str) -> int:
    return sum(1 for ln in text.splitlines() if _FENCE_LINE.match(ln)) % 2


def _section_heading_for_offset(text: str, offset: int) -> Optional[str]:
    """The nearest section heading governing character position ``offset`` in ``text``."""
    prefix = text[:offset]
    lines = prefix.splitlines()
    # If offset is inside the current line, exclude that line itself when searching above.
    if prefix and not prefix.endswith("\n"):
        lines = lines[:-1]
    in_fence = False
    headings: list[Optional[str]] = []
    for ln in lines:
        if _FENCE_LINE.match(ln):
            in_fence = not in_fence
            headings.append(None)
            continue
        if in_fence:
            headings.append(None)
            continue
        headings.append(ln.strip() if _heading_level(ln) is not None else None)
    for h in reversed(headings):
        if h is not None:
            return h
    return None


def _table_pipe_count(row: str) -> int:
    """Count markdown table cell separator pipes, ignoring ``|`` inside ``{{...}}`` spans
    and escaped ``\\|``."""
    return _REF_SPAN.sub("", row).replace(r"\|", "").count("|")


def _split_trailing_source_marks(text: str) -> tuple[str, str]:
    """Separate trailing citation source-mark ``{{...}}`` tags (which print empty) from
    the sentence body so terminal punctuation is checked and placed before them."""
    m = _TRAILING_SOURCE_MARKS.search(text)
    if not m:
        return text, ""
    return text[:m.start()], text[m.start():]


def _normalize_replacement(orig: str, new: str, full_text: str,
                           start: int, end: int) -> Optional[str]:
    """Normalize a non-empty replacement for ``orig`` at ``[start, end)`` in ``full_text``.
    Returns None when the replacement would corrupt list indentation/bullet count or table
    row structure (caller rejects that patch cleanly and keeps the original)."""
    orig_lines = orig.splitlines()
    new_lines = new.splitlines()
    orig_pref = _LIST_PREFIX.match(orig)
    orig_bullets = sum(1 for ln in orig_lines if _LIST_PREFIX.match(ln))
    new_bullets = sum(1 for ln in new_lines if _LIST_PREFIX.match(ln))

    if orig_pref and len(orig_lines) == 1:
        # Never splice extra bullets into a single bullet slot.
        if len(new_lines) > 1 and any(_LIST_PREFIX.match(ln) for ln in new_lines[1:]):
            return None
        first = new_lines[0]
        # Strip any model-supplied (or duplicated) list marker and restore exact original indent+marker.
        while True:
            m = _LIST_PREFIX.match(first)
            if not m:
                break
            first = first[m.end():]
        first = first.lstrip()
        if not first:
            return None
        pref = orig_pref.group(1)
        if len(new_lines) == 1:
            new = pref + first
        else:
            cont_indent = " " * len(pref)
            rest = [ln if (not ln.strip() or ln.startswith(cont_indent)) else cont_indent + ln.lstrip()
                    for ln in new_lines[1:]]
            new = "\n".join([pref + first, *rest])
    elif orig_bullets > 0:
        if new_bullets > orig_bullets:
            return None
        if orig_pref and not _LIST_PREFIX.match(new):
            new = orig_pref.group(1) + new.lstrip()
    elif new_bullets > 0:
        # Never splice a bullet marker mid-line after existing prose, or inflate prose into bullets.
        if (start > 0 and full_text[start - 1] not in "\r\n") or new_bullets > 1:
            return None

    # Table rows must stay single-line rows with matching separator pipe structure
    # (ignoring pipes inside {{...}} refs and escaped \|).
    if orig.lstrip().startswith("|"):
        if ("\n" in new or not new.lstrip().startswith("|")
                or _table_pipe_count(orig) != _table_pipe_count(new)):
            return None

    # Preserve split **bold** boundary markers when replacing one half of a bold sentence pair
    # (ignoring ** inside inline code and never doubling existing ** markers).
    orig_stars = len(_BOLD_MARK.findall(_INLINE_CODE.sub("", orig)))
    new_stars = len(_BOLD_MARK.findall(_INLINE_CODE.sub("", new)))
    if orig_stars % 2 == 1 and new_stars % 2 == 0:
        pref = orig_pref.group(1) if orig_pref else ""
        orig_body = orig[len(pref):]
        new_body = new[len(pref):] if new.startswith(pref) else new
        if (orig_body.startswith("**") and not orig_body.endswith("**")
                and not new_body.startswith("**")):
            new = (pref if new.startswith(pref) else "") + "**" + new_body
        elif (orig_body.endswith("**") and not orig_body.startswith("**")
              and not new_body.endswith("**")):
            new = (pref if new.startswith(pref) else "") + new_body + "**"

    # When another sentence follows on the same line, preserve terminal punctuation so
    # adjacent fragments never collide (e.g. "48,030 Twelve lines"), checking/inserting
    # before any trailing citation source-mark {{...}} so we never produce ". .".
    rest_on_line = full_text[end:].split("\n", 1)[0]
    if rest_on_line.strip():
        orig_body_no_marks, _ = _split_trailing_source_marks(orig)
        new_body_no_marks, new_tail_marks = _split_trailing_source_marks(new)
        orig_core = orig_body_no_marks.rstrip("*_\"') ]")
        new_core = new_body_no_marks.rstrip("*_\"') ]")
        if new_core and new_core[-1] not in ".!?:;":
            punct = orig_core[-1] if (orig_core and orig_core[-1] in ".!?") else "."
            suffix = new_body_no_marks[len(new_core):]
            new = new_core + punct + suffix + new_tail_marks
    return new


_ORPHAN_NUM_SPLICE = re.compile(
    r"([.!?][\"')\]*]*[ \t]+)([0-9]{1,3}(?:,[0-9]{3})+|[0-9]+(?:\.[0-9]+)?)([ \t]+)"
    r"(?!(?:Jan(?:uary)?|Feb(?:ruary)?|Mar(?:ch)?|Apr(?:il)?|May|Jun(?:e)?|Jul(?:y)?|"
    r"Aug(?:ust)?|Sep(?:t|tember)?|Oct(?:ober)?|Nov(?:ember)?|Dec(?:ember)?)\b)"
    r"(?=[A-Z][a-z])"
)


def clean_orphan_ref_splices(text: str) -> tuple[str, int]:
    """Strip stray duplicate orphan numbers spliced between a sentence terminator and the
    next capitalized sentence (e.g. ``...48,030 of 58,000 units across 14 lines. 48,030 Twelve
    lines are fully received.`` -> ``...14 lines. Twelve lines are fully received.``).
    Only removes the orphan number when that exact numeric token ALREADY appears in the
    immediately preceding sentence, so real sentences starting with a count are untouched."""
    raw = str(text or "")
    if not raw or not _ORPHAN_NUM_SPLICE.search(raw):
        return raw, 0
    removed = 0

    def _fix(m: re.Match) -> str:
        nonlocal removed
        num = m.group(2)
        src = m.string
        # Look back to the start of the preceding sentence on the same line within this chunk.
        line_start = src.rfind("\n", 0, m.start()) + 1
        prev_slice = src[line_start:m.start()]
        # Find the immediately preceding sentence boundary (if any).
        last_break = max(prev_slice.rfind(". "), prev_slice.rfind("! "), prev_slice.rfind("? "))
        prev_sent = prev_slice[last_break + 2:] if last_break >= 0 else prev_slice
        if re.search(r"(?<![\d,.])" + re.escape(num) + r"(?![\d,.])", prev_sent):
            removed += 1
            return m.group(1)
        return m.group(0)

    out_parts: list[str] = []
    for idx, chunk in enumerate(re.split(r"(```+.*?(?:```+|$))", raw, flags=re.S)):
        if idx % 2 == 1:
            out_parts.append(chunk)
        else:
            out_parts.append(_ORPHAN_NUM_SPLICE.sub(_fix, chunk))
    return "".join(out_parts), removed


def _drop_edit(text: str, start: int, end: int) -> tuple[int, int, str]:
    """Compute a clean ``(start, end, replacement)`` edit for dropping ``text[start:end]``:
    removes whole standalone lines cleanly (avoiding split lists), preserves bold balance
    when dropping one half of a split ``**...**`` span, and strips joining whitespace."""
    line_start = text.rfind("\n", 0, start) + 1
    line_end = text.find("\n", end)
    line_end_excl = len(text) if line_end < 0 else line_end
    if not text[line_start:start].strip() and not text[end:line_end_excl].strip():
        if line_end >= 0:
            return line_start, line_end + 1, ""
        if line_start > 0:
            return line_start - 1, line_end_excl, ""
        return line_start, line_end_excl, ""

    orig = text[start:end]
    cut_a, cut_b = _cut_span(text, start, end)
    if len(_BOLD_MARK.findall(_INLINE_CODE.sub("", orig))) % 2 == 1:
        before_line = text[line_start:start]
        after_line = text[end:line_end_excl]
        if (orig.rstrip().endswith("**")
                and len(_BOLD_MARK.findall(_INLINE_CODE.sub("", before_line))) % 2 == 1):
            # Attach the closing ``**`` right onto the preceding sentence (before any space).
            b_pos = start
            while b_pos > line_start and text[b_pos - 1] in " \t":
                b_pos -= 1
            return b_pos, end, "**"
        if (orig.lstrip().startswith("**")
                and len(_BOLD_MARK.findall(_INLINE_CODE.sub("", after_line))) % 2 == 1):
            # Attach the opening ``**`` right onto the following sentence (after any space).
            a_pos = end
            while a_pos < line_end_excl and text[a_pos] in " \t":
                a_pos += 1
            return start, a_pos, "**"
    return cut_a, cut_b, ""


def _apply_raw_edits(text: str, edits: Sequence[tuple[int, int, str]]) -> str:
    out = text
    for start, end, repl in sorted(edits, key=lambda e: e[0], reverse=True):
        out = out[:start] + repl + out[end:]
    return out


def validate_markdown_structure(original: str, candidate: str) -> bool:
    """True when ``candidate`` does not worsen markdown bold/fence balance or introduce
    newly-empty dangling section headings relative to ``original``."""
    if _unbalanced_bold_count(candidate) > _unbalanced_bold_count(original):
        return False
    if _unbalanced_fences(candidate) > _unbalanced_fences(original):
        return False
    orig_empty = {h for _, h in _empty_headings(original)}
    cand_empty = {h for _, h in _empty_headings(candidate)}
    if cand_empty - orig_empty:
        return False
    return True


def apply(text: str, patches: Sequence[Patch], reply: str) -> Applied:
    """``text`` with each patch's sentence swapped for the reply to its number. A reply for
    a number that is neither a sentence, ``stands`` nor ``drop`` replaces the sentence.
    Preserves leading markdown list indentation & markers, guards against unbalanced
    ``**`` markers and empty/dangling section headings, rejects structurally corrupt
    individual patches cleanly, and drops redundant duplicate neighbor sentences."""
    said = replies(reply)
    out = Applied(text)
    orig_bold = _unbalanced_bold_count(text)
    orig_fences = _unbalanced_fences(text)
    orig_empty = {h for _, h in _empty_headings(text)}

    # Each accepted entry: (n, patch, is_drop, edit=(es, ee, repl), recorded_now)
    accepted: list[tuple[int, Patch, bool, tuple[int, int, str], str]] = []
    for n, p in enumerate(patches, 1):
        got = said.get(n)
        if got is None or got == "":
            out.kept.append(n)
        elif _says(got, STANDS):
            out.stood += 1   # "stands. Both lines ..." is still "stands": none of it is spliced
        else:
            is_drop = got.lower().rstrip(".") == DROP
            if is_drop:
                edit = _drop_edit(text, p.start, p.end)
                recorded = ""
            else:
                norm = _normalize_replacement(p.sentence, got, text, p.start, p.end)
                if norm is None:
                    out.rejected += 1
                    continue
                edit = (p.start, p.end, norm)
                recorded = norm
            trial = text[:edit[0]] + edit[2] + text[edit[1]:]
            if (_unbalanced_bold_count(trial) > orig_bold
                    or _unbalanced_fences(trial) > orig_fences
                    or ({h for _, h in _empty_headings(trial)} - orig_empty)):
                out.rejected += 1
                continue
            accepted.append((n, p, is_drop, edit, recorded))

    # Validate combined edits together: if multiple drops empty a previously non-empty
    # section, roll back the drops under that emptied section cleanly.
    if accepted:
        combined = _apply_raw_edits(text, [item[3] for item in accepted])
        newly_empty = {h for _, h in _empty_headings(combined)} - orig_empty
        if newly_empty:
            kept_acc = []
            for item in accepted:
                _n, p, is_drop, _edit, _rec = item
                if is_drop and _section_heading_for_offset(text, p.start) in newly_empty:
                    out.rejected += 1
                else:
                    kept_acc.append(item)
            accepted = kept_acc
            combined = _apply_raw_edits(text, [item[3] for item in accepted])
            newly_empty = {h for _, h in _empty_headings(combined)} - orig_empty
            while newly_empty and any(item[2] for item in accepted):
                for idx in range(len(accepted) - 1, -1, -1):
                    if accepted[idx][2]:
                        accepted.pop(idx)
                        out.rejected += 1
                        break
                combined = _apply_raw_edits(text, [item[3] for item in accepted])
                newly_empty = {h for _, h in _empty_headings(combined)} - orig_empty
        while accepted and (_unbalanced_bold_count(combined) > orig_bold
                            or _unbalanced_fences(combined) > orig_fences
                            or ({h for _, h in _empty_headings(combined)} - orig_empty)):
            accepted.pop()
            out.rejected += 1
            combined = _apply_raw_edits(text, [item[3] for item in accepted])

    for n, p, _is_drop, _edit, recorded in accepted:
        out.changes.append({"n": n, "was": p.sentence, "now": recorded})

    # the sentence right before or after a patched one (same paragraph) that the reply did
    # not touch, and that says again what the replacement says, goes with it (12-03: the
    # reply restated the sentence before the patched one, and the answer said it twice);
    # a patched sentence itself never goes here, and removing a stale sentence may never
    # break markdown balance or empty a heading.
    touched = [(edit[0], edit[1]) for _, _, _, edit, _ in accepted]
    stale: set[tuple[int, int]] = set()
    for _n, p, is_drop, _edit, recorded in accepted:
        if is_drop or not recorded:
            continue
        new_sents = [recorded[a:b] for a, b in spans(recorded)] or [recorded]
        lo, hi = _paragraph(text, p.start)
        near = [(a, b) for a, b in spans(text) if lo <= a and b <= hi]
        before = [sp for sp in near if sp[1] <= p.start][-1:]
        after = [sp for sp in near if sp[0] >= p.end][:1]
        for a, b in before + after:
            if any(a < e and s_ < b for s_, e in touched):
                continue
            if text[a:b].lstrip().startswith("|"):
                continue
            if _restated(text[a:b], new_sents):
                stale.add((a, b))

    # Build final edit list, checking each stale removal preserves structure.
    # Each entry: (start, end, repl, is_drop, is_stale)
    final_edits: list[tuple[int, int, str, bool, bool]] = [
        (edit[0], edit[1], edit[2], is_drop, False) for _, _, is_drop, edit, _ in accepted
    ]
    base_raw = [(s, e, r) for s, e, r, _, _ in final_edits]
    for a, b in sorted(stale):
        ca, cb, crepl = _drop_edit(text, a, b)
        if any(ca < e and s_ < cb for s_, e, _, _, _ in final_edits):
            continue
        trial = _apply_raw_edits(text, [*base_raw, (ca, cb, crepl)])
        if (_unbalanced_bold_count(trial) > orig_bold
                or _unbalanced_fences(trial) > orig_fences
                or ({h for _, h in _empty_headings(trial)} - orig_empty)):
            continue
        base_raw.append((ca, cb, crepl))
        final_edits.append((ca, cb, crepl, False, True))

    for start, end, new, is_drop, is_stale in sorted(final_edits, key=lambda e: e[0], reverse=True):
        out.text = out.text[:start] + new + out.text[end:]
        if is_stale:
            out.restated += 1
        elif is_drop:
            out.dropped += 1
        else:
            out.replaced += 1
    return out
