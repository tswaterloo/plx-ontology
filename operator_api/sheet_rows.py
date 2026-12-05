"""A spreadsheet or CSV row of a document's text (``operating.doc_read``: "r5 | 5099056 |
2025-07-16 | ...") as a person reads it, for an evidence excerpt (``ask_evidence``)."""
from __future__ import annotations

import re
from typing import Optional


_ROW_LINE = re.compile(r"^r\d+ \| ")
_SHEET_MARK = re.compile(r"^\[(?:sheet [^\]]*|rows: \d+)\]$")
_ISO_DAY = re.compile(r"^(\d{4})-(\d{2})-(\d{2})(?:[T ]00:00(?::00)?)?$")
_DECIMAL = re.compile(r"^-?\d+\.\d+$")
ROW_WORDS_MOST = 6   # labelled cells said from one row; the rest is one click away
ROW_VALUES_BARE = 4  # values said from a row whose sheet has no header row


def _cell_words(value: str) -> str:
    v = value.strip()
    day = _ISO_DAY.match(v)
    if day:
        import datetime as _dt
        try:
            d = _dt.date(int(day.group(1)), int(day.group(2)), int(day.group(3)))
            return f"{d.day} {d.strftime('%b')} {d.year}"
        except ValueError:
            return v
    if _DECIMAL.match(v):          # thousands marked, its own decimals kept (never rounded)
        whole, frac = v.split(".")
        sign = "-" if whole.startswith("-") else ""
        return f"{sign}{int(whole.lstrip('-') or 0):,}.{frac}"
    return v


def _cells(line: str) -> list[str]:
    return [c.strip() for c in _ROW_LINE.sub("", line).split(" | ")]


def sheet_row_words(text: str, passage: str) -> Optional[str]:
    """A spreadsheet or CSV row (``doc_read``: "r5 | 5099056 | 2025-07-16 | ...") as a
    person reads it: each value under its sheet's header cell ("Invoice 5099056 · Date 16
    Jul 2025 · Amount 2,775.00"), at most ``ROW_WORDS_MOST`` of them. The header is the
    first row of the row's sheet when every cell named is text (not a number or a date);
    a sheet with no such row gives its first few values only. None when the passage is not
    a row of ``text`` (it stays as quoted)."""
    core = passage.strip().strip("\u2026").strip()
    if not core or " | " not in core:
        return None
    lines = text.split("\n")
    at = next((i for i, ln in enumerate(lines) if _ROW_LINE.match(ln) and core in ln), None)
    if at is None:
        return None
    head = None
    for j in range(at - 1, -1, -1):
        if _SHEET_MARK.match(lines[j].strip()) or j == 0:
            k = j + 1 if _SHEET_MARK.match(lines[j].strip()) else j
            while k < at and not _ROW_LINE.match(lines[k]):
                k += 1
            head = lines[k] if k < at else None
            break
    values = _cells(lines[at])
    names = _cells(head) if head else []
    named = [n for n in names if n]
    texty = named and all(not _ISO_DAY.match(n) and not re.fullmatch(r"-?[\d,.]+", n)
                          for n in named) and len(named) * 2 >= len([v for v in values if v])
    out: list[str] = []
    if texty:
        for name, value in zip(names, values):
            if name and value:
                out.append(f"{name} {_cell_words(value)}")
        cap = ROW_WORDS_MOST
    else:
        out = [_cell_words(v) for v in values if v]
        cap = ROW_VALUES_BARE
    if not out:
        return None
    return " \u00b7 ".join(out[:cap]) + (" \u2026" if len(out) > cap else "")
