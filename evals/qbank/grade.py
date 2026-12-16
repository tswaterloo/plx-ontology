"""Deterministic grading of an Ask answer against an item's grading spec.

Rules: numbers within tolerance (Decimal; dates are blanked before numbers are read, so a
date's digits never pass as a figure); a stated currency must not contradict the truth's
currency (the right figure in the wrong currency fails); names (each entry a list of acceptable spellings) and dates (within
``date_tol_days``) need their minimum hits; ``zero_ok`` accepts a stated zero or "none";
``cannot`` needs the answer to say it cannot find or determine it (or an abstained /
not-found outcome) and states no figure in its place; ``must_any`` needs one of its words.

A count may be written in words ("One live batch is on hold"), read only as a count of the
asked thing (``number_words``: a word of the question follows it in its clause; "one hundred",
"one-time", "number one" and "one of them" are never 1). A money truth summed over many
documents (its spec's ``split_ok``, set by the family that builds it) is also met by a stated
exclusion (12-15 watch, owner row 7): the answer's headline figure and a figure it says it left
out, both to the cent, whose sum or difference is the truth (or an alternative definition) to
the cent. A single record's amount, a tax split, a line list or last month's figure never
passes this way: the second figure must be stated as left out.
"""

from __future__ import annotations

import datetime as dt
import decimal
import difflib
import json
import re
import urllib.parse
import unicodedata
from typing import Any, Mapping

NUM = re.compile(r"(?<![\w.])-?\(?[$€£]?\s?(\d{1,3}(?:,\d{3})+|\d+)(\.\d+)?\s*(k|K|M|million|thousand|bn|billion)?(?![\w])")
SUFFIX = {"k": 10 ** 3, "K": 10 ** 3, "thousand": 10 ** 3, "M": 10 ** 6, "million": 10 ** 6, "bn": 10 ** 9, "billion": 10 ** 9}
MONTHS = {m: i + 1 for i, m in enumerate(("jan", "feb", "mar", "apr", "may", "jun", "jul", "aug", "sep", "oct", "nov", "dec"))}
MON = r"(jan|feb|mar|apr|may|jun|jul|aug|sep|sept|oct|nov|dec)[a-z]*\.?"
ISO = re.compile(r"\b(\d{4})-(\d{2})-(\d{2})")
MDY_WORD = re.compile(rf"\b{MON}\s+(\d{{1,2}})(?:st|nd|rd|th)?(?:\s*(?:[-–—]|to)\s*\d{{1,2}}(?:st|nd|rd|th)?)?(?:,?\s+(\d{{4}}))?", re.I)
DMY_WORD = re.compile(rf"\b(\d{{1,2}})(?:st|nd|rd|th)?\s+(?:of\s+)?{MON}(?:,?\s+(\d{{4}}))?", re.I)
SLASH = re.compile(r"\b(\d{1,2})/(\d{1,2})/(\d{2,4})\b")
REFUSAL = re.compile(
    r"\b(couldn'?t|could not|can'?t|cannot|unable to|no (?:such|record|records|match|matching|data|information|results?|way to)|"
    r"not (?:find|found|able|possible|in (?:our|the) (?:records|system|data))|doesn'?t (?:exist|appear)|does not (?:exist|appear)|"
    r"don'?t have|do not have|isn'?t (?:in|any)|there (?:is|are) no|nothing (?:matches|found|on (?:file|record))|"
    r"impossible to|can'?t (?:be )?(?:known|predicted|determined)|not (?:yet )?(?:known|available|determinable))\b", re.I)
CURRENCY = {"USD": ("usd", "us$", "us dollar", "u.s. dollar", "us dollars"), "CAD": ("cad", "c$", "ca$", "canadian")}
GENERIC = {"inc", "ltd", "llc", "the", "of", "co", "corp", "corporation", "company", "limited", "ltee", "dba"}


def norm(s: Any) -> str:
    s = unicodedata.normalize("NFKC", str(s)).replace("\xa0", " ").lower()
    return re.sub(r"[^a-z0-9]+", " ", s).strip()


def answer_parts(ans: Mapping[str, Any]) -> str:
    parts = [str(ans.get("text") or ans.get("direct_answer") or "")]
    parts += [str(f.get("text") or "") for f in ans.get("facts") or ()]
    for k in ("clarify", "not_found", "assumption"):
        if ans.get(k):
            parts.append(ans[k] if isinstance(ans[k], str) else json.dumps(ans[k]))
    return "\n".join(p for p in parts if p)


def dates_in(text: str, default_year: int | None) -> list[dt.date]:
    out = []
    def add(y, m, d):
        try:
            out.append(dt.date(int(y), int(m), int(d)))
        except (TypeError, ValueError):
            pass
    for m in ISO.finditer(text):
        add(*m.groups())
    for m in MDY_WORD.finditer(text):
        add(m.group(3) or default_year, MONTHS[m.group(1)[:3].lower()], m.group(2))
    for m in DMY_WORD.finditer(text):
        add(m.group(3) or default_year, MONTHS[m.group(2)[:3].lower()], m.group(1))
    for m in SLASH.finditer(text):
        a, b, y = m.groups()
        y = int(y) + (2000 if len(y) == 2 else 0)
        add(y, a, b)
        add(y, b, a)
    return out


def strip_dates(text: str) -> str:
    for rx in (ISO, MDY_WORD, DMY_WORD, SLASH):
        text = rx.sub(" ", text)
    return re.sub(r"\b\d{1,2}:\d{2}(:\d{2})?\s*(am|pm)?\b", " ", text, flags=re.I)


def numbers_in(text: str) -> list[tuple[decimal.Decimal, decimal.Decimal]]:
    """(value, half its last stated digit) for each figure written in the text."""
    out = []
    for m in NUM.finditer(strip_dates(text)):
        whole, frac, suf = m.group(1).replace(",", ""), m.group(2) or "", m.group(3)
        v = decimal.Decimal(whole + frac)
        half = decimal.Decimal(1).scaleb(-len(frac[1:])) / 2 if frac else decimal.Decimal("0.5")
        if suf:
            v *= SUFFIX[suf]
            half *= SUFFIX[suf]
        out.append((v, half))
    return out


_UNITS = ("zero", "one", "two", "three", "four", "five", "six", "seven", "eight", "nine", "ten", "eleven", "twelve",
          "thirteen", "fourteen", "fifteen", "sixteen", "seventeen", "eighteen", "nineteen")
_TENS = {"twenty": 20, "thirty": 30, "forty": 40, "fifty": 50, "sixty": 60, "seventy": 70, "eighty": 80, "ninety": 90}
CARDINAL = {w: i for i, w in enumerate(_UNITS)} | _TENS
WORD_NUM = re.compile(rf"\b(?:({'|'.join(_TENS)})(?:[- ]({'|'.join(_UNITS[1:10])}))?|({'|'.join(_UNITS)}))\b", re.I)
# a cardinal word that is part of a larger figure or of a compound ("one hundred", "one-time",
# "number one"), or "one" as a pronoun ("the one you asked about", "one of them"), is no count
SCALE_AFTER = re.compile(r"\s*(?:-\s*\w|hundred|thousand|million|billion|dozen|percent|%)", re.I)
NOT_COUNT_BEFORE = re.compile(r"(?:\bnumber|\bno\.|#|\b(?:the|this|that|which|each|every|any|no|another|other|a|such))\s*$", re.I)
ONE_OF = re.compile(r"\s+(?:of|another|by one)\b", re.I)
CLAUSE_END = re.compile(r"[.;:,\n]")
WORD = re.compile(r"[a-z]+")


def _stem(w: str) -> str:
    w = w.lower()
    for suf in ("ies", "es", "s"):
        if len(w) > len(suf) + 3 and w.endswith(suf):
            return w[: -len(suf)] + ("y" if suf == "ies" else "")
    return w


def _asked(word: str, asked: set[str]) -> bool:
    """A word of the answer names a word of the question: the same stem, or nearly (a typo'd
    question: "baches" names "batch")."""
    w = _stem(word)
    return w in asked or any(abs(len(w) - len(a)) <= 2 and difflib.SequenceMatcher(None, w, a).ratio() >= 0.8 for a in asked)


def asked_words(question: str | None) -> set[str]:
    """The question's own content words (4+ letters, stemmed): what a count in words must name."""
    return {_stem(w) for w in WORD.findall((question or "").lower()) if len(w) >= 4}


def number_words(text: str, question: str | None) -> list[tuple[decimal.Decimal, decimal.Decimal]]:
    """(value, 0.5) for each cardinal written in words, zero to ninety-nine, read only as a count
    of the asked thing: a word of the question follows it in the same clause ("One live Fit! Hand
    Soap batch is on hold" for "how many batches ... on hold?"). Without a question nothing is
    read; a word that is part of a larger figure, a compound or a pronoun is never read."""
    asked = asked_words(question)
    out = []
    if not asked:
        return out
    for m in WORD_NUM.finditer(text):
        after, before = text[m.end():], text[:m.start()]
        if SCALE_AFTER.match(after) or NOT_COUNT_BEFORE.search(before):
            continue
        word = (m.group(3) or "").lower()
        if word == "one" and ONE_OF.match(after):
            continue
        end = CLAUSE_END.search(after)
        clause = after[: end.start() if end else len(after)]
        if not any(_asked(w, asked) for w in WORD.findall(clause.lower())[:8]):
            continue
        v = CARDINAL[word] if word else _TENS[m.group(1).lower()] + (CARDINAL[m.group(2).lower()] if m.group(2) else 0)
        out.append((decimal.Decimal(v), decimal.Decimal("0.5")))
    return out


CENT = decimal.Decimal("0.005")
# A figure the answer says it left out of its own total. The clause words are the grader's reading
# of "left out" (a grading rule, not app behaviour): the figure must sit in a sentence, a
# paragraph led by a sentence, or under a heading that says it was left out.
EXCLUSION = re.compile(r"\b(exclud\w*|not includ\w*|left out|leaves? out|leaving out|without|takes? out|taken out|took out|"
                       r"omit\w*|set aside|not counted|doesn'?t count|does not count|isn'?t counted|aren'?t counted)\b", re.I)
HEADING = re.compile(r"^\s*(#{1,6}\s+.*|\*\*[^*]+\*\*\s*:?)\s*$")
SENTENCE = re.compile(r"(?<=[.!?])\s+")


def _paragraphs(text: str) -> list[tuple[str, list[str]]]:
    """(section heading, paragraph lines) blocks; a heading line opens a section."""
    out, heading, para = [], "", []
    for line in (text or "").splitlines():
        if not line.strip():
            if para:
                out.append((heading, para))
            para = []
        elif HEADING.match(line):
            if para:
                out.append((heading, para))
            heading, para = line, []
        else:
            para.append(line)
    if para:
        out.append((heading, para))
    return out


def _headline(text: str) -> tuple[int, str]:
    """(paragraph index, sentence): the answer's headline, its first sentence that states a figure."""
    for k, (_h, lines) in enumerate(_paragraphs(text)):
        for x in (x for line in lines for x in SENTENCE.split(line)):
            if numbers_in(x):
                return k, x
    return -1, ""


def headline_figures(text: str) -> list[tuple[decimal.Decimal, decimal.Decimal]]:
    """The figures of the answer's headline sentence."""
    return numbers_in(_headline(text)[1])


def excluded_figures(text: str) -> list[tuple[decimal.Decimal, decimal.Decimal]]:
    """Figures the answer states it left out: each in a sentence (or table row) that says so,
    under a heading that says so, or in a paragraph (not the headline's) whose first sentence
    says so."""
    out = []
    head = _headline(text)[0]
    for k, (heading, lines) in enumerate(_paragraphs(text)):
        sents = [x for line in lines for x in SENTENCE.split(line) if x.strip()]
        lead = k != head and bool(sents) and bool(EXCLUSION.search(sents[0]))
        under = bool(EXCLUSION.search(heading))
        for x in sents:
            if under or lead or EXCLUSION.search(x):
                out += numbers_in(x)
    return out


def split_ok(spec: Mapping[str, Any], headline, excluded) -> bool:
    """A money truth summed over many documents met by a stated exclusion: the answer's headline
    figure F and a figure E it states it left out, both to the cent, with F + E or F - E equal to
    the truth (or an alternative definition of it) to the cent."""
    if not spec.get("split_ok") or not spec.get("currency"):
        return False
    heads = {abs(v) for v, half in headline if half == CENT and v}
    outs = {abs(v) for v, half in excluded if half == CENT and v}
    for target in [spec["value"]] + list(spec.get("alts") or ()):
        t = abs(decimal.Decimal(str(target))).quantize(decimal.Decimal("0.01"))
        for f in heads:
            if any(e != f and e in outs for e in (t - f, f - t)):
                return True
    return False


ZERO_WORD = re.compile(r"\b(none|no)\b", re.I)


def _names_asked(after: str, asked: set[str]) -> bool:
    end = CLAUSE_END.search(after)
    clause = after[: end.start() if end else len(after)]
    return any(_asked(w, asked) for w in WORD.findall(clause.lower())[:8])


def headline_counts(text: str, question: str | None) -> list[tuple[decimal.Decimal, decimal.Decimal]]:
    """The counts of the asked thing the answer's headline states: in its first paragraph, each
    figure (digits or words) or "no"/"none" followed in its clause by a word of the question
    ("**None. No live batch ... is on hold.**" -> 0; "7 batches are flagged" -> 7)."""
    asked = asked_words(question)
    if not asked:
        return []
    for _h, lines in _paragraphs(text):
        para = strip_dates("\n".join(lines))
        out = [(decimal.Decimal(m.group(1).replace(",", "") + (m.group(2) or "")), decimal.Decimal("0.5"))
               for m in NUM.finditer(para) if not m.group(3) and _names_asked(para[m.end():], asked)]
        out += number_words(para, question)
        out += [(decimal.Decimal(0), decimal.Decimal("0.5")) for m in ZERO_WORD.finditer(para)
                if _names_asked(para[m.end():], asked) or not para[m.end():].strip(" *")[:1].isalnum()]
        if out or numbers_in(para) or number_words(para, question):
            return out
    return []


def is_count(spec: Mapping[str, Any]) -> bool:
    """A count of things: no currency and a whole number."""
    v = decimal.Decimal(str(spec["value"]))
    return not spec.get("currency") and v == v.to_integral_value()


def num_ok(spec: Mapping[str, Any], found) -> bool:
    for target in [spec["value"]] + list(spec.get("alts") or ()):
        t = abs(decimal.Decimal(str(target)))
        slack = max(decimal.Decimal(str(spec.get("tol") or 0)) * t, decimal.Decimal("0.005"))
        for v, half in found:
            if spec.get("currency") and half == CENT:
                # money stated to the cent is the truth to the cent: the tolerance is for a
                # rounded figure ("about 12.3k"), never for a different total 26.38 away
                if abs(abs(v) - t) <= CENT:
                    return True
                continue
            if abs(abs(v) - t) <= max(slack, min(half, t * decimal.Decimal("0.05") + decimal.Decimal("0.5"))):
                return True
    return False


def _spellings(entry: Any) -> list[str]:
    """An entry's acceptable spellings; a "CODE = Name" truth (a code beside what it
    stands for) is said rightly by either side too."""
    out: list[str] = []
    for alt in (entry if isinstance(entry, list) else [entry]):
        out.append(alt)
        if isinstance(alt, str) and " = " in alt:
            out += [part for part in alt.split(" = ") if part.strip()]
    return out


def name_ok(name: str, t: str) -> bool:
    n = norm(re.sub(r"^\s*((re|fw|fwd)\s*:\s*)+", "", str(name), flags=re.I))
    if not n:
        return False
    if len(n) > 40:
        n = n[:40].rsplit(" ", 1)[0]
    if f" {n} " in t:
        return True
    toks = [w for w in n.split() if w not in GENERIC]
    key = " ".join(toks[:2]) if toks else n
    return len(key) >= 3 and f" {key} " in t


def currency_contradicts(code: str | None, low: str) -> bool:
    if not code or code not in CURRENCY:
        return False
    said = {c for c, words in CURRENCY.items() if any(re.search(rf"(?<![a-z]){re.escape(w)}(?![a-z])", low) for w in words)}
    return bool(said) and code not in said


def grade(item: Mapping[str, Any], ans: Mapping[str, Any] | None) -> tuple[bool, list[str]]:
    g = item["grading"]
    if not ans or ans.get("error") and not ans.get("text"):
        return False, ["no answer" + (f": {ans.get('error')}" if ans else "")]
    raw = answer_parts(ans)
    low = raw.lower()
    t = " " + norm(raw) + " "
    why: list[str] = []
    refused = bool(REFUSAL.search(raw)) or ans.get("outcome") in ("not_found", "abstained")
    if g.get("cannot"):
        return (True, []) if refused else (False, ["did not say it cannot be found/determined"])
    question = (item.get("turns") or [None])[-1] or item.get("question")
    found = numbers_in(raw) + number_words(raw, question)
    body = str(ans.get("text") or ans.get("direct_answer") or "")
    nums = list(g.get("numbers") or ())
    if g.get("zero_ok"):
        zero = re.search(r"\b(nothing|none|zero|no (?:open|outstanding|overdue|past[- ]due)\b|no balance|doesn'?t owe|does not owe|"
                         r"not owe|fully paid|there (?:are|is|were|was) no|no \w+ (?:were|was|are|is)|(?:found|has|have|had|shows?|returned) no)", low) or \
            num_ok({"value": "0", "tol": 0}, found) or refused
        if not zero:
            why.append("zero/none not stated")
        nums = []
    heads, outs = (headline_figures(body), excluded_figures(body)) if g.get("split_ok") else ([], [])
    # a count is judged on the headline's count of the asked thing where the headline states one
    # (12-15: "None. No live batch ... is on hold" passed a truth of 2 on a "2" further down)
    counts = headline_counts(body, question)
    met = [(num_ok(s, counts) if counts and is_count(s) else num_ok(s, found))
           or split_ok({**s, "split_ok": g.get("split_ok")}, heads, outs) for s in nums]
    hit = sum(met)
    if nums and hit < int(g.get("min_numbers", len(nums))):
        why.append(f"numbers {hit}/{g.get('min_numbers')} ({', '.join(s['label'] for s, m in zip(nums, met) if not m)[:120]})")
    for s in nums:
        if currency_contradicts(s.get("currency"), low):
            why.append(f"currency differs from {s['currency']}")
            break
    names = list(g.get("names") or ())
    if names:
        # a name an answer gives inside a link is URL-encoded ("Inv%2082012%20-%2082208.pdf")
        tn = t + norm(urllib.parse.unquote(raw)) + " " if "%" in raw else t
        hits = sum(any(name_ok(alt, tn) for alt in _spellings(n)) for n in names)
        if hits < int(g.get("min_names", 1)):
            why.append(f"names {hits}/{g.get('min_names')}")
    dates = [dt.date.fromisoformat(d) for d in g.get("dates") or ()]
    if dates:
        said = dates_in(raw, dates[0].year)
        tol = int(g.get("date_tol_days") or 0)
        hits = sum(any(abs((s - d).days) <= tol for s in said) for d in dates)
        if hits < int(g.get("min_dates", len(dates))):
            why.append(f"dates {hits}/{g.get('min_dates')}")
    if g.get("must_any") and not any(f" {norm(w)} " in t or norm(w) in t for w in g["must_any"]):
        why.append("missing: " + "/".join(g["must_any"][:4]))
    if g.get("forbid_any") and any(norm(w) in t for w in g["forbid_any"]):
        why.append("forbidden claim present")
    if not why and refused and not (nums or names or dates or g.get("must_any") or g.get("zero_ok")):
        why.append("refused")
    return not why, why
