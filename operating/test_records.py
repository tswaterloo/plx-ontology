"""The one test-record rule: test and placeholder records are no business claim and stay out
of a business reader's default view. The proactive engine drops every claim about one
before any page reads it (``operating.proactive_engine.test_records``); the pages read the
same rules on what they label (``operator_api.test_records`` re-exports them).

What counts as one, and nothing else:

* **a name that says so**: a record whose own name carries the exact marker
  ``(DO NOT USE)``, or a record, supplier or customer whose name is exactly ``TEST`` or ends
  in `` TEST``, in capitals (``Laura TEST``); a real name with the word in it (``Test
  Kitchen Inc``, ``XYZ Lab Test``, ``Covid test``, ``... Materials Testing``) is not. A
  supplier or customer card marked ``(DO NOT USE)`` is a retired card (``Lorpon Labels (DO
  NOT USE)``, its orders migrated from FileMaker), not a test: an open order placed with it
  is still the business's order, and a late one is still late;
* **a test mark**: a record whose own label carries a test, UAT, demo or proof mark
  (``TEST_MARK``: ``INVOICETEST``, ``UAT-SH100034``, ``DEMO-``, ``pipeline-proof``,
  ``PLX-VAL-``, an ``E2E-`` run's record ...; a word such as "UAT-ready" is none). The
  proactive engine also reads it on the documents an order owns (its invoices, receipts,
  lines) and on an item's name (``V1 Demo 60 mL``);
* **the Portal's environment prefix**: a number issued by a prefix-setting Portal database
  (``UAT-SO100004``, ``UAT-AO-...``; ``ontology/schema/identifiers.json``,
  ``environment_prefixes``) is a staging record, not the business's;
* **a go-live first**: in a BC number series, the first number the series issued and the
  series' documents dated that same day, when that day is the BC go-live day the
  deployment states (``PLX_BC_GO_LIVE_DATE``, an ISO date; the proactive engine's
  ``series_firsts``). A series begun on any other day is ordinary business, lines or not:
  numbers alone never prove a test. Without a stated (or with an unreadable) day nothing is
  marked go-live (nothing is hidden on a guess);
* **the named test-record lists**: the repository's versioned list
  (``operating/test-records.json``: ``{"version": N, "records": ["<number>", ...],
  "note": "..."}``), which holds only records a source system itself marks as a test, each
  added with that evidence (it starts empty: every record the rules above mark needs no
  entry), plus the deployment's own list, ``test-records.json`` in the app's data
  directory (``--app-data-dir``) or the file ``PLX_APP_TEST_RECORDS`` names, the same shape.
  Matched on the record's label (its number or name) as shown, whole and case-folded. A
  change of either list changes ``list_version``, which is part of every classed business
  view's print, so the views are rebuilt with it.

**The record class** (``record_class``): every business record view carries one class per
row, from ``record_class`` here and nothing else: ``test`` (any rule above marks it),
``pilot`` (a Business Central pilot record: BC holds it and no other system issued it),
``real`` (anything else a source holds) or ``unknown`` (no copy names the system it came
from, so the BC-only rule cannot be read). By default a measure leaves ``test`` out and
says how many it left out; ``pilot`` and ``unknown`` are counted and flagged (revenue and
invoice totals alone show BC-only invoices beside the headline, ``conventions.json``).

Only names and numbers are judged (a record's label, its supplier's or customer's name),
never free text such as a summary or a reason: "the supplier says do not use lot 4" is
about a real order.

Hiding is a view, never a deletion: the record's own page, search and a question that
names it still open it; Home, the briefing and a profitability answer say how many test
records they left out ("2 test records hidden").
"""

from __future__ import annotations

from datetime import date
import json
import os
from pathlib import Path
import re
from typing import Any, Iterable, Optional

# Marks of a test, proof, UAT or demo record in a document number, reference or line text:
# a UAT mark is a UAT-prefixed or -suffixed document number or a bare trailing UAT, never a
# word such as "UAT-ready"
TEST_MARK = re.compile(r"(?:\binvoice ?test|\btest ?invoice|(?:\b|-)uat(?:-[a-z0-9-]*\d|\s*$)|"
                       r"\bdemo-|[- ]demo\b|pipeline[- ]proof|\bo2c[- ]proof|\bbanktest|"
                       r"\bproof line\b|\bplx-val-|\btest ?po\b|\be2e[- ])", re.I)
NAME_RULE = re.compile(r"\(\s*DO\s+NOT\s+USE\s*\)", re.I)
# "TEST" exactly as placeholder names write it (upper-case trailing TEST, e.g. "Laura TEST"),
# or an explicit placeholder party/account name ("Test Customer", "Test Account", "Test Vendor",
# "Test Supplier", "Test Client"). Real business names with "test"/"testing" ("Test Kitchen Inc",
# "Materials Testing Lab", "Latest Trends", "XYZ Lab Test", "Covid test") stay untouched.
TEST_NAME = re.compile(
    r"(?:^|\s)TEST\s*$"
    r"|(?i:^\s*test\s+(?:customer|account|vendor|supplier|client)\b)"
)
ENVIRONMENT_PREFIX = re.compile(r"^\s*UAT-", re.I)
LIST_FILE = "test-records.json"
# the repository's named, versioned list (module doc): records a source marks as tests only
REPO_LIST = Path(__file__).with_name(LIST_FILE)
# the record classes (module doc), and the order a measure's flags read them in
REAL, PILOT, TEST, UNKNOWN = "real", "pilot", "test", "unknown"
CLASSES = (REAL, PILOT, TEST, UNKNOWN)
GO_LIVE_ENV = "PLX_BC_GO_LIVE_DATE"
_ISO_DAY = re.compile(r"^\d{4}-\d{2}-\d{2}$")


def go_live_day(environ: Any = os.environ) -> Optional[date]:
    """The BC go-live day the deployment states (``PLX_BC_GO_LIVE_DATE``, ``YYYY-MM-DD``);
    None without one or with anything else (nothing is marked go-live on a guess)."""
    said = str((environ.get(GO_LIVE_ENV) if environ is not None else None) or "").strip()
    if not _ISO_DAY.match(said):
        return None
    try:
        return date.fromisoformat(said)
    except ValueError:
        return None


def _list_file(path: Optional[Path]) -> tuple[Any, frozenset[str]]:
    """(version, case-folded labels) of one list file; (None, empty) without one or with
    one that is unreadable (nothing is hidden on a guess)."""
    if path is None or not path.is_file():
        return None, frozenset()
    try:
        got = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return None, frozenset()
    if not isinstance(got, dict):
        return None, frozenset()
    records = got.get("records")
    return got.get("version"), frozenset(
        str(r).strip().casefold() for r in (records if isinstance(records, list) else ())
        if isinstance(r, (str, int)) and str(r).strip())


def _deployment_list(data_dir: Optional[Path], environ: Any) -> Optional[Path]:
    named = environ.get("PLX_APP_TEST_RECORDS") if environ is not None else None
    return Path(named) if named else (Path(data_dir) / LIST_FILE if data_dir else None)


def listed(data_dir: Optional[Path], environ: Any = os.environ) -> frozenset[str]:
    """The named test records (case-folded labels): the repository's list and the
    deployment's own; a missing or unreadable file names none."""
    return (_list_file(REPO_LIST)[1]
            | _list_file(_deployment_list(data_dir, environ))[1])


def list_version(data_dir: Optional[Path] = None, environ: Any = os.environ) -> str:
    """What the named lists say, as one print: each list's stated version and a digest of
    its labels. A view whose class reads the lists is rebuilt when this changes."""
    import hashlib
    parts = []
    for path in (REPO_LIST, _deployment_list(data_dir, environ)):
        version, labels = _list_file(path)
        parts.append(f"{version}:" + hashlib.sha256(
            "\n".join(sorted(labels)).encode("utf-8")).hexdigest()[:16])
    return "|".join(parts)


def record_class(*, test: bool, pilot: Optional[bool]) -> str:
    """The one record class (module doc): ``test`` when a test rule marks the record (a
    test pilot record is a test), else ``unknown`` when the BC-only rule could not be read
    (``pilot`` None), else ``pilot`` or ``real``."""
    if test:
        return TEST
    if pilot is None:
        return UNKNOWN
    return PILOT if pilot else REAL


def is_test(texts: Iterable[Any], named: frozenset[str] = frozenset(),
            parties: Iterable[Any] = ()) -> bool:
    """Whether any of ``texts`` (a record's own label or number) or ``parties`` (its
    supplier's or customer's name; never free text) marks a test or placeholder record
    (module doc). A party's ``(DO NOT USE)`` marks a retired card, never a test."""
    for text, party in [*((t, False) for t in texts), *((p, True) for p in parties)]:
        if not isinstance(text, str) or not text.strip():
            continue
        if (not party and (NAME_RULE.search(text) or TEST_MARK.search(text))) \
                or TEST_NAME.search(text) or ENVIRONMENT_PREFIX.match(text):
            return True
        if text.strip().casefold() in named:
            return True
    return False
