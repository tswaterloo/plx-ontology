"""What the company's own documents say about who does what, kept as notebook notes the model
reads (Ask through ``plx.notes``, the people map, the alert judge, the Autopilot pass).

Two documents the owner shares, each loaded on its own and re-loaded when a newer version
comes:

* **The org chart** (an HTML page whose ``<script id="data">`` holds the chart as JSON): one
  role card per person (title, the chart's own status for it, reporting lines, purpose,
  duties, what they decide, who they work with, how they are measured, the basis it was
  drafted from and what is still to confirm), written ABOUT that person (``note.about``,
  their directory object id) when the directory holds exactly one person of that name, or
  one the owner links (``--link``); otherwise about the org, naming them, and the load says
  so. Open seats and the chart's own framing (how to read it, each department's
  introduction, what is still open, who is not placed) are notes about the org. A private
  copy of the page is kept beside the notebook (``sources/``); every note cites it (title,
  as-of date, digest, the part it comes from).
* **The access workbook** (``.xlsx``): per person, their ``@petralabx.com`` alias (a note
  about them every colleague may read); everything the workbook says about their access
  (the summary row, the logins mapped to them, the other addresses it says are theirs,
  their Entra tenant row) in one note only the owner reads (marking ``access_admin``,
  ``notebook.OWNER_ONLY``); each AWS IAM user's sign-in state (MFA, console, password and
  key activity) in a note only the owner reads (``credentials``). Access-key ids, ARNs and
  IAM user ids are never read: only the columns ``CREDENTIAL_COLUMNS`` names are, and a
  load whose notes would still hold an AWS identifier or a secret-looking string is refused
  whole (``unsafe``), the value never printed. Every Entra account is also a fact every
  colleague may read (its name, address, whether it is active, when it joined and whether
  the summary lists it), so the model can tell a test or service account from a person by
  reading it. A sheet this module does not declare is not loaded and is named in the result.

**Who decides.** Nothing here reads meaning into a title, a department, an address or a
name: the documents' words are kept as they stand, with their source and date, and the
model reads them. The fixed parts are plumbing (where a table starts in a sheet) and
permission (which sheet is read by whom, which columns are never read).

**Re-loading** (idempotent): every note carries a seed key ``orgdoc:<source>:<part>:<digest
of its words, reader and markings>``. A load keeps a note whose key it makes again (its
evidence then cites the newer version; its status, checks and the person's corrections
stay), adds the new ones, and retires the rest (kept as history with why: replaced by the
newer note, or no longer in the document as of its date; ``NotebookStore.retire``). A
version older than the one loaded is refused, as is a document that cannot be read whole:
nothing is changed then. A person's own correction outranks a role card as it does any
note about them.

    python3 -m operator_api.org_document load [--state-dir DIR] [--dsn DSN] \\
        [--org FILE.html] [--access FILE.xlsx] [--link ORG_ID=EMAIL ...] \\
        [--owner-said TEXT] [--dry-run]

Evidence: isolated-fixture (``operator_api/tests/test_org_document.py``).
"""
from __future__ import annotations

import argparse
import hashlib
import html
import json
import logging
import os
import re
import sys
import unicodedata
from dataclasses import dataclass, field
from datetime import date, datetime, timezone
from pathlib import Path
from typing import Any, Iterable, Mapping, Optional, Sequence

from . import notebook as nb

LOG = logging.getLogger("operator_api.org_document")
PREFIX = nb.ORG_DOCUMENT_PREFIX   # one definition (notebook: plx.notes leaves them to plx.who)
AUTHOR = "org-document"
AUTHOR_NAME = "the company's own documents, shared by the owner"
ACCESS, CREDENTIALS = nb.OWNER_ONLY

# ---- the access workbook's sheets: where each table starts (its header cell) and who reads
# what it holds (plumbing and permission, nothing about meaning) ----------------------------
SUMMARY = "PLX Team Members"
LOGINS = "Login Map"
ENTRA = "Entra_Tenant Users"
IAM = "IAM"
IAM_CREDENTIALS = "IAM_Credentials"
# sheets kept whole, one note per sheet, owner only: (sheet, its header cell)
ROSTERS = (("Dept Group Map", "Department"), ("Vercel", "login"), ("Github Users", "login"),
           ("Chatgpt", "login"), ("Anti_Gravity", "login"), ("Claude_Users", "Email"),
           ("Grok_Users", "Email"))
KNOWN_SHEETS = frozenset({SUMMARY, LOGINS, ENTRA, IAM, IAM_CREDENTIALS} | {s for s, _ in ROSTERS})
# the identity columns of the summary: the alias every colleague may read, and the other
# addresses the workbook says are the person's (owner only, used to match their records)
ALIAS_COLUMN = "@petralabx.com alias"
OTHER_ADDRESSES_COLUMN = "Other linked emails"
# the Entra columns every colleague may read about an account the summary does not list
ACCOUNT_FACT_COLUMNS = ("Name", "Email", "Active", "Joined")
# the only IAM columns ever read (safety: key ids, ARNs and user ids are never among them)
CREDENTIAL_COLUMNS = {
    IAM: ("User name", "Email", "Groups", "Group names", "MFA", "Console access",
          "Password last used", "Password last changed", "Access key count", "Active keys",
          "Signing certs", "Creation time"),
    IAM_CREDENTIALS: ("user", "user_creation_time", "password_enabled", "password_last_used",
                      "password_last_changed", "password_next_rotation", "mfa_active",
                      "access_key_1_active", "access_key_1_last_rotated",
                      "access_key_1_last_used_date", "access_key_1_last_used_region",
                      "access_key_1_last_used_service", "access_key_2_active",
                      "access_key_2_last_rotated", "access_key_2_last_used_date",
                      "access_key_2_last_used_region", "access_key_2_last_used_service",
                      "cert_1_active", "cert_1_last_rotated", "cert_2_active",
                      "cert_2_last_rotated")}
# safety backstop: an AWS identifier (access key, role, user, group or policy id) or an ARN
_AWS_ID = re.compile(r"\b(?:AKIA|ASIA|AIDA|AROA|AIPA|ANPA|ANVA|AGPA|APKA|ABIA|ACCA)"
                     r"[A-Z0-9]{12,}\b|\barn:aws[a-z-]*:")


class DocumentRefused(ValueError):
    """The document is not loaded (nothing changed), with the reason the caller is told."""


@dataclass
class Planned:
    """One note a load wants to hold."""
    part: str                       # stable within its source: "role:<chart id>", ...
    text: str
    markings: list[str]
    about: Optional[str] = None     # the person's object id, or None: about the org
    status: str = "unconfirmed"
    confirmed_by: Optional[str] = None
    evidence: list[dict[str, Any]] = field(default_factory=list)

    def key(self, source: str) -> str:
        digest = hashlib.sha256(json.dumps([self.text, self.about, sorted(self.markings)],
                                           ensure_ascii=False).encode()).hexdigest()[:12]
        return f"{PREFIX}{source}:{self.part}:{digest}"


@dataclass
class Plan:
    source: str                     # "org" or "access"
    title: str
    as_of: str                      # ISO date
    sha256: str
    notes: list[Planned]
    said: dict[str, Any]            # what the load reports (unlinked people, sheets not read)


# ---------------------------------------------------------------------------- helpers

def _norm(name: Any) -> str:
    """A name compared as written: Unicode-normalised, case-folded, spaces collapsed (no
    letters dropped, no part of a name matched alone)."""
    return " ".join(unicodedata.normalize("NFC", str(name or "")).casefold().split())


def _split(head: str, lines: Sequence[str], limit: int = nb.MAX_TEXT) -> list[str]:
    """``head`` and ``lines`` as one text, or as parts that each say which part they are when
    one would pass the notebook's bound: every line kept, none cut. A single line over the
    bound refuses the load (said with where it is)."""
    whole = "\n".join([head, *lines])
    if len(whole) <= limit:
        return [whole]
    parts: list[list[str]] = [[]]
    room = limit - len(head) - 40
    for line in lines:
        if len(line) > room:
            raise DocumentRefused(f"one line of '{head[:80]}' is {len(line)} characters, "
                                  f"more than a note holds ({limit})")
        if parts[-1] and len("\n".join(parts[-1] + [line])) > room:
            parts.append([])
        parts[-1].append(line)
    return [f"{head} (part {i} of {len(parts)})\n" + "\n".join(p)
            for i, p in enumerate(parts, 1)]


def _iso(value: str, what: str) -> str:
    for fmt in ("%d %B %Y", "%B %d, %Y", "%Y-%m-%d"):
        try:
            return datetime.strptime(value.strip(), fmt).date().isoformat()
        except ValueError:
            continue
    raise DocumentRefused(f"{what}: its date '{value}' could not be read; give --as-of")


# ---------------------------------------------------------------------------- the directory

@dataclass
class Directory:
    """The staff directory (``biz.staff``): who a name or an address is."""
    rows: list[dict[str, Any]]

    def __post_init__(self) -> None:
        self.by_email = {str(r.get("email") or "").strip().lower(): r
                         for r in self.rows if r.get("email")}

    def oid_of_email(self, email: Any) -> Optional[str]:
        row = self.by_email.get(str(email or "").strip().lower())
        return (str(row.get("person_id") or "").strip().lower() or None) if row else None

    def by_name(self, name: Any) -> list[dict[str, Any]]:
        want = _norm(name)
        return [r for r in self.rows if want and _norm(r.get("name")) == want
                and str(r.get("person_id") or "").strip()]

    def manager_oid(self, oid: str) -> Optional[str]:
        row = next((r for r in self.rows
                    if str(r.get("person_id") or "").strip().lower() == oid), None)
        return self.oid_of_email(row.get("manager_email")) if row else None

    def name_of(self, oid: str) -> Optional[str]:
        row = next((r for r in self.rows
                    if str(r.get("person_id") or "").strip().lower() == oid), None)
        return str(row.get("name") or "") or None if row else None


# ---------------------------------------------------------------------------- the org chart

_DATA = re.compile(r"<script[^>]*\bid=[\"']data[\"'][^>]*>(.*?)</script>", re.S | re.I)
_TITLE = re.compile(r"<title>(.*?)</title>", re.S | re.I)


def _legends(page: str) -> dict[str, dict[str, str]]:
    """The chart's own words for its codes, read from its script: status (``STATUS``),
    division (``DIVS``: the long name), basis level (``names``) and the reporting-line flag.
    A legend not found is absent: the code is then shown as it stands, said in the note."""
    out: dict[str, dict[str, str]] = {"status": {}, "division": {}, "basis": {}, "line": {}}
    m = re.search(r"\bSTATUS\s*=\s*\{([^}]*)\}", page)
    if m:
        out["status"] = dict(re.findall(r"(\w+)\s*:\s*\"([^\"]*)\"", m.group(1)))
    m = re.search(r"\bDIVS\s*=\s*\{(.*?)\}\s*\}\s*;", page, re.S)
    if m:
        out["division"] = dict(re.findall(r"(\w+)\s*:\s*\{[^}]*?\blong\s*:\s*\"([^\"]*)\"",
                                          m.group(1)))
    m = re.search(r"\bnames\s*=\s*\{([^}]*)\}", page)
    if m:
        out["basis"] = dict(re.findall(r"(\d+)\s*:\s*\"([^\"]*)\"", m.group(1)))
    m = re.search(r"\.lineOpen\)\s*\w+\.append\([^;]*?text\s*:\s*\"([^\"]+)\"", page)
    if m:
        out["line"] = {"true": m.group(1)}
    return out


def _code(legend: Mapping[str, str], value: Any) -> str:
    said = legend.get(str(value))
    return said if said else f"'{value}' (the chart's legend for it was not found)"


def org_plan(data: bytes, directory: Directory, *, links: Mapping[str, str] = (),
             as_of: Optional[str] = None, copy: Optional[str] = None) -> Plan:
    """The notes the org chart's page holds (``data``: its bytes)."""
    page = data.decode("utf-8", errors="strict")
    block = _DATA.search(page)
    if block is None:
        raise DocumentRefused("the page holds no <script id=\"data\"> block: not the org chart")
    try:
        chart = json.loads(block.group(1))
    except ValueError as exc:
        raise DocumentRefused(f"the chart's data block is not JSON ({exc})") from None
    people = chart.get("people") if isinstance(chart, Mapping) else None
    if not isinstance(people, list) or not people:
        raise DocumentRefused("the chart's data holds no people")
    bad = [i for i, p in enumerate(people)
           if not isinstance(p, Mapping) or not p.get("id") or not p.get("title")]
    if bad:
        raise DocumentRefused(f"chart entries {bad[:5]} have no id or title")
    title = html.unescape((_TITLE.search(page).group(1) if _TITLE.search(page) else "")
                          .strip()) or "the org chart"
    stated = str(chart.get("asOf") or "")
    when = as_of or (_iso(stated, title) if stated else None)
    if not when:
        raise DocumentRefused(f"{title} states no as-of date; give --as-of")
    sha = hashlib.sha256(data).hexdigest()
    legend = _legends(page)
    by_id = {str(p["id"]): p for p in people}
    cite = {"kind": "document", "document": title, "as_of": when, "digest": sha[:16],
            **({"copy": copy} if copy else {})}
    notes: list[Planned] = []
    said: dict[str, Any] = {"people": 0, "linked": 0, "open_seats": 0, "not_linked": [],
                            "links_unused": sorted(set(links) - set(by_id))}

    def label(pid: Any) -> Optional[str]:
        p = by_id.get(str(pid)) if pid else None
        if p is None:
            return None
        return f"the open seat '{p['title']}'" if p.get("open") else \
            f"{p.get('name')} ({p['title']})"

    shown = {"id", "name", "title", "open", "status", "manager", "also", "group", "lineOpen",
             "dept", "division", "reportsTo", "basisKind", "basisLevel", "basis", "purpose",
             "duties", "notes", "decides", "worksWith", "measuredBy"}
    for p in people:
        pid = str(p["id"])
        seat = bool(p.get("open"))
        lines = [f"Status on the chart: {_code(legend['status'], p.get('status'))}."]
        lines.append(f"Division: {_code(legend['division'], p.get('division'))}; department: "
                     f"{p.get('dept') or 'not stated'}"
                     + (f"; group: {p['group']}" if p.get("group") else "") + ".")
        lines.append(f"Reports to: {p.get('reportsTo') or 'not stated'}"
                     + (f"; on the chart under {label(p.get('manager'))}"
                        if label(p.get("manager")) else "")
                     + "".join(f"; also reports to {label(a)}" for a in p.get("also") or ()
                               if label(a))
                     + ".")
        if p.get("lineOpen"):
            lines.append(f"Reporting line: {_code(legend['line'], 'true')}.")
        basis = p.get("basis") or p.get("basisKind")
        if basis:
            lines.append(f"Basis of this synopsis: {basis}"
                         + (f" ({legend['basis'][str(p.get('basisLevel'))]})"
                            if str(p.get("basisLevel")) in legend["basis"] else "") + ".")
        if p.get("purpose"):
            lines.append(f"Purpose: {p['purpose']}")
        duties = [str(d) for d in p.get("duties") or ()]
        if duties:
            lines.append(("Proposed responsibilities:" if seat else "Responsibilities:"))
            lines += [f"- {d}" for d in duties]
        for k, words in (("decides", "Decides"), ("worksWith", "Works with"),
                         ("measuredBy", "Measured by")):
            if p.get(k):
                lines.append(f"{words}: {p[k]}")
        for n in p.get("notes") or ():
            if isinstance(n, Mapping):
                lines.append(f"To confirm ({n.get('kind') or 'note'}): {n.get('text') or ''}")
        for k in sorted(set(p) - shown):      # a field this version adds: kept as it stands
            lines.append(f"{k}: {json.dumps(p[k], ensure_ascii=False)}")
        status = str(p.get("status") or "")
        confirmed = status == "confirmed"
        evidence = [{**cite, "part": f"people/{pid}", "status_on_chart": status,
                     "basis": basis}]
        about = None
        if seat:
            head = (f"Open seat on {title}: {p['title']} (no holder; as of {when}).")
            said["open_seats"] += 1
        else:
            said["people"] += 1
            name = str(p.get("name") or pid)
            about, how = _link(pid, name, directory, links)
            if about:
                said["linked"] += 1
                evidence.append({"kind": "identity", "person": about, "basis": how})
                head = f"{name}'s role, as {title} (as of {when}) states it: {p['title']}."
            else:
                said["not_linked"].append({"chart_id": pid, "name": name, "why": how})
                head = (f"{name}'s role, as {title} (as of {when}) states it: {p['title']}. "
                        f"(Not linked to a directory person: {how}.)")
        for i, text in enumerate(_split(head, lines)):
            notes.append(Planned(part=f"{'seat' if seat else 'role'}:{pid}:{i}", text=text,
                                 markings=[], about=about,
                                 status="confirmed" if confirmed else "unconfirmed",
                                 confirmed_by=(f"{title} (as of {when}) marks it "
                                               f"'{_code(legend['status'], status)}'")
                                 if confirmed else None,
                                 evidence=evidence))
    # the chart's own framing: about the org
    framing: list[tuple[str, str, list[str]]] = []
    for section, paras in (chart.get("intro") or {}).items():
        framing.append((f"intro:{section}", f"{title} (as of {when}), {section}:",
                        [str(x) for x in (paras or ())]))
    how_to = []
    for item in chart.get("howto") or ():
        if isinstance(item, Mapping):
            how_to += ([str(item["p"])] if item.get("p") else []) + \
                [f"- {x}" for x in item.get("list") or ()]
    if how_to:
        framing.append(("howto", f"How to read {title} (as of {when}):", how_to))
    if chart.get("general"):
        framing.append(("general", f"What {title} (as of {when}) says is still open across "
                        "the company:", [f"- {x}" for x in chart["general"]]))
    unplaced = [f"- {u.get('label')}: {u.get('names')}" for u in chart.get("unplaced") or ()
                if isinstance(u, Mapping)]
    if unplaced:
        framing.append(("unplaced", f"People {title} (as of {when}) does not place on the "
                        "chart, by why:", unplaced))
    framing.append(("source", f"{title} is the company's org chart and role synopses as of "
                    f"{when} (shared by the owner).",
                    [f"It lists {said['people']} people and {said['open_seats']} open seats."]
                    + ([f"A copy is kept at {copy}."] if copy else [])))
    for part, head, body in framing:
        for i, text in enumerate(_split(head, body)):
            notes.append(Planned(part=f"org:{part}:{i}", text=text, markings=[],
                                 evidence=[{**cite, "part": part}]))
    return Plan("org", title, when, sha, notes, said)


def _link(chart_id: str, name: str, directory: Directory, links: Mapping[str, str]
          ) -> tuple[Optional[str], str]:
    """(the person's object id or None, how: the basis, or why not)."""
    if chart_id in links:
        oid = directory.oid_of_email(links[chart_id])
        if oid:
            return oid, f"the owner linked them to {links[chart_id].lower()} when loading"
        return None, f"the owner's link to {links[chart_id]} names no directory person"
    rows = directory.by_name(name)
    oids = sorted({str(r["person_id"]).strip().lower() for r in rows})
    if len(oids) == 1:
        return oids[0], "the directory holds exactly one person of this name"
    if not oids:
        return None, "no directory person has this exact name"
    return None, f"{len(oids)} directory people have this name"


# ---------------------------------------------------------------------------- the workbook

def _table(rows: Sequence[tuple[int, list[str]]], header: str, *, group_row: bool = False
           ) -> Optional[tuple[int, list[tuple[int, str]], list[tuple[int, dict[str, str]]]]]:
    """The table whose header row holds the cell ``header`` (the first such row): (its
    header row number, its columns (index, heading: the contiguous non-empty headings
    around that cell, each under the group heading of the row above when ``group_row``),
    its rows as heading -> value, read down to the first gap in row numbers)."""
    for at, (number, cells) in enumerate(rows):
        col = next((i for i, c in enumerate(cells) if c.strip() == header), None)
        if col is None:
            continue
        lo = col
        while lo > 0 and cells[lo - 1].strip():
            lo -= 1
        hi = col
        while hi + 1 < len(cells) and cells[hi + 1].strip():
            hi += 1
        groups: dict[int, str] = {}
        if group_row and at > 0 and rows[at - 1][0] == number - 1:
            above, last = rows[at - 1][1], ""
            for i in range(lo, hi + 1):
                g = above[i].strip() if i < len(above) else ""
                last = g or last
                groups[i] = last
        columns = [(i, (f"{groups[i]} / " if groups.get(i) else "") + cells[i].strip())
                   for i in range(lo, hi + 1)]
        out: list[tuple[int, dict[str, str]]] = []
        expect = number + 1
        for n, row in rows[at + 1:]:
            if n != expect:
                break
            values = {h: (row[i].strip() if i < len(row) else "") for i, h in columns}
            if not any(values.values()):
                break
            out.append((n, values))
            expect = n + 1
        return number, columns, out
    return None


def _said(values: Mapping[str, str], only: Optional[Iterable[str]] = None) -> str:
    keys = list(only) if only is not None else list(values)
    return "; ".join(f"{k}: {values[k]}" for k in keys if values.get(k))


def _addresses(text: str) -> list[str]:
    return [a.strip().lower() for a in re.split(r"[,;\s]+", text or "") if "@" in a]


def access_plan(data: bytes, directory: Directory, *, name: str = "the access workbook",
                as_of: Optional[str] = None) -> Plan:
    """The notes the access workbook holds."""
    from operating import doc_read
    try:
        sheets = {s.name: s for s in doc_read.xlsx_sheets(data)}
    except doc_read.Unread as exc:
        raise DocumentRefused(f"{name}: {exc}") from None
    sha = hashlib.sha256(data).hexdigest()
    when = as_of or _saved(data)
    if not when:
        raise DocumentRefused(f"{name} states no saved date; give --as-of")
    missing = sorted(KNOWN_SHEETS - set(sheets))
    damaged = sorted(n for n in KNOWN_SHEETS & set(sheets) if sheets[n].unread)
    if missing or damaged:
        raise DocumentRefused(f"{name}: sheets missing {missing}, unreadable {damaged}; "
                              "nothing loaded (a partial load would retire what it lacks)")
    cite = {"kind": "document", "document": name, "as_of": when, "digest": sha[:16]}
    said: dict[str, Any] = {"not_loaded_sheets": sorted(set(sheets) - KNOWN_SHEETS),
                            "users": 0, "users_linked": 0, "accounts": 0,
                            "accounts_not_on_summary": 0,
                            "iam_users": 0, "columns_not_read": {}}

    def table(sheet: str, header: str, group_row: bool = False):
        got = _table(sheets[sheet].rows, header, group_row=group_row)
        if got is None:
            raise DocumentRefused(f"{name}: sheet '{sheet}' has no '{header}' heading")
        return got

    notes: list[Planned] = []
    _, cols, users = table(SUMMARY, "Email", group_row=True)
    heads = [h for _, h in cols]
    email_h = next(h for h in heads if h.endswith("Email"))
    alias_h = next((h for h in heads if h.endswith(ALIAS_COLUMN)), None)
    other_h = next((h for h in heads if h.endswith(OTHER_ADDRESSES_COLUMN)), None)
    said["identity_columns_missing"] = [c for c, h in ((ALIAS_COLUMN, alias_h),
                                                       (OTHER_ADDRESSES_COLUMN, other_h)) if not h]
    _, _, logins = table(LOGINS, "Login")
    _, _, alias_rows = table(LOGINS, "Alias Email")
    _, _, entra = table(ENTRA, "Email")
    entra_by = {r["Email"].strip().lower(): (n, r) for n, r in entra if r.get("Email")}
    on_summary: set[str] = set()
    for n, row in users:
        email = row.get(email_h, "").strip().lower()
        if not email:
            continue
        on_summary.add(email)
        said["users"] += 1
        oid = directory.oid_of_email(email)
        said["users_linked"] += bool(oid)
        who = row.get(next((h for h in heads if h.endswith("Name")), ""), "") or email
        part = {**cite, "part": f"{SUMMARY}/row {n}"}
        others = sorted(set(_addresses(row.get(other_h, "") if other_h else "")) |
                        {r["Alias Email"].strip().lower() for _, r in alias_rows
                         if r.get("User Email", "").strip().lower() == email
                         and r.get("Alias Email")})
        alias = _addresses(row.get(alias_h, "") if alias_h else "")
        idents = [{"address": a, "basis": f"the alias {name} (saved {when}) lists for "
                   f"{email}"} for a in alias] + \
                 [{"address": a, "basis": f"an address {name} (saved {when}) says is "
                   f"{email}'s"} for a in others]
        if alias:
            notes.append(Planned(
                part=f"alias:{email}", markings=[], about=oid, status="confirmed",
                confirmed_by=f"{name} (saved {when})",
                text=(f"{who} <{email}> also has the address "
                      f"{', '.join(alias)}, as {name} (saved {when}) lists it."),
                evidence=[part, {"kind": "identity", "person": oid, "of": email,
                                 "addresses": idents[:len(alias)]}]))
        lines = [f"Summary: {_said(row)}"]
        lines += [f"Login ({LOGINS} row {ln}): {_said(r)}" for ln, r in logins
                  if r.get("Mapped User Email", "").strip().lower() == email]
        lines += [f"Address of theirs ({LOGINS} row {ln}): {_said(r)}" for ln, r in alias_rows
                  if r.get("User Email", "").strip().lower() == email]
        if email in entra_by:
            en, er = entra_by[email]
            lines.append(f"Entra tenant row ({ENTRA} row {en}): {_said(er)}")
        for i, text in enumerate(_split(f"What {name} (saved {when}) says about {who} "
                                         f"<{email}>'s access:", lines)):
            notes.append(Planned(part=f"user:{email}:{i}", text=text, markings=[ACCESS],
                                 status="confirmed", confirmed_by=f"{name} (saved {when})",
                                 evidence=[part, {"kind": "identity", "person": oid,
                                                  "of": email, "addresses": idents}]))
    for n, row in entra:
        email = row.get("Email", "").strip().lower()
        if not email:
            continue
        listed = email in on_summary
        said["accounts"] += 1
        said["accounts_not_on_summary"] += not listed
        part = {**cite, "part": f"{ENTRA}/row {n}"}
        notes.append(Planned(
            part=f"account:{email}", markings=[], status="confirmed",
            confirmed_by=f"{name} (saved {when})",
            text=(f"An account in the Entra tenant list of {name} (saved {when}): "
                  f"{_said(row, ACCOUNT_FACT_COLUMNS)}. The workbook's user summary "
                  f"('{SUMMARY}') {'lists' if listed else 'does not list'} it."),
            evidence=[part]))
        if listed:
            continue        # its whole row is in the user's own access note
        notes.append(Planned(
            part=f"account-access:{email}", markings=[ACCESS], status="confirmed",
            confirmed_by=f"{name} (saved {when})",
            text=f"The Entra tenant row of {name} (saved {when}) for <{email}>: {_said(row)}",
            evidence=[part]))
    # IAM users: the declared columns only, the credentials row joined by user name
    _, icols, iam = table(IAM, "User name")
    _, ccols, creds = table(IAM_CREDENTIALS, "user")
    for sheet, cols_ in ((IAM, icols), (IAM_CREDENTIALS, ccols)):
        skipped = [h for _, h in cols_ if h not in CREDENTIAL_COLUMNS[sheet]]
        if skipped:
            said["columns_not_read"][sheet] = len(skipped)
    cred_by = {r.get("user", "").strip(): (n, r) for n, r in creds if r.get("user")}
    for n, row in iam:
        user = row.get("User name", "").strip()
        if not user:
            continue
        said["iam_users"] += 1
        lines = [f"{IAM} row {n}: {_said(row, CREDENTIAL_COLUMNS[IAM])}"]
        evidence = [{**cite, "part": f"{IAM}/row {n}"}]
        if user in cred_by:
            cn, cr = cred_by.pop(user)
            lines.append(f"{IAM_CREDENTIALS} row {cn}: "
                         f"{_said(cr, CREDENTIAL_COLUMNS[IAM_CREDENTIALS])}")
            evidence.append({**cite, "part": f"{IAM_CREDENTIALS}/row {cn}"})
        for i, text in enumerate(_split(f"AWS IAM user {user}, as {name} (saved {when}) "
                                        "lists its sign-in state:", lines)):
            notes.append(Planned(part=f"iam:{user}:{i}", text=text, markings=[CREDENTIALS],
                                 status="confirmed", confirmed_by=f"{name} (saved {when})",
                                 evidence=evidence))
    for user, (cn, cr) in sorted(cred_by.items()):     # on the credentials sheet only
        notes.append(Planned(
            part=f"iam:{user}:0", markings=[CREDENTIALS], status="confirmed",
            confirmed_by=f"{name} (saved {when})",
            text=(f"AWS IAM user {user}, as {name} (saved {when}) lists its sign-in state:\n"
                  f"{IAM_CREDENTIALS} row {cn}: "
                  f"{_said(cr, CREDENTIAL_COLUMNS[IAM_CREDENTIALS])}"),
            evidence=[{**cite, "part": f"{IAM_CREDENTIALS}/row {cn}"}]))
    for sheet, header in ROSTERS:
        hn, _, rows = table(sheet, header)
        intro = [" ".join(c for c in cells if c) for number, cells in sheets[sheet].rows
                 if number < hn]
        lines = intro + [f"row {n}: {_said(r)}" for n, r in rows]
        for i, text in enumerate(_split(f"The '{sheet}' sheet of {name} (saved {when}):",
                                        lines)):
            notes.append(Planned(part=f"sheet:{sheet}:{i}", text=text, markings=[ACCESS],
                                 status="confirmed", confirmed_by=f"{name} (saved {when})",
                                 evidence=[{**cite, "part": sheet}]))
    framing = []
    for sheet in (SUMMARY, LOGINS, ENTRA, IAM, IAM_CREDENTIALS):
        first = {SUMMARY: "Email", LOGINS: "Login", ENTRA: "Email", IAM: "User name",
                 IAM_CREDENTIALS: "user"}[sheet]
        hn = table(sheet, first, group_row=sheet == SUMMARY)[0]
        words = [" ".join(c for c in cells if c) for number, cells in sheets[sheet].rows
                 if number < hn - (1 if sheet == SUMMARY else 0)]
        framing += [f"{sheet}: {w}" for w in words if w]
    framing.append(f"Sheets not loaded (not declared): {', '.join(said['not_loaded_sheets'])}"
                   if said["not_loaded_sheets"] else "Every sheet was loaded.")
    for i, text in enumerate(_split(f"{name} (saved {when}) is the owner's "
                                    "summary of who may use which system. What its sheets "
                                    "say about themselves:", framing)):
        notes.append(Planned(part=f"source:{i}", text=text, markings=[ACCESS],
                             status="confirmed", confirmed_by=f"{name} (saved {when})",
                             evidence=[{**cite, "part": "workbook"}]))
    return Plan("access", name, when, sha, notes, said)


def _saved(data: bytes) -> Optional[str]:
    """The workbook's saved date (``docProps/core.xml`` ``dcterms:modified``), or None."""
    import io
    import zipfile
    try:
        with zipfile.ZipFile(io.BytesIO(data)) as z:
            core = z.read("docProps/core.xml").decode("utf-8", "replace")
    except (KeyError, zipfile.BadZipFile, OSError):
        return None
    m = re.search(r"<dcterms:modified[^>]*>(\d{4}-\d{2}-\d{2})", core)
    return m.group(1) if m else None


# ---------------------------------------------------------------------------- loading

def unsafe(plan: Plan) -> list[str]:
    """The parts of ``plan`` whose words or evidence hold an AWS identifier or a
    secret-looking string (named by part, never by value)."""
    from . import feedback as fb
    out = []
    for p in plan.notes:
        blob = p.text + "\n" + json.dumps(p.evidence, ensure_ascii=False)
        if _AWS_ID.search(blob) or fb.clean(blob, None, len(blob) + 1) != blob.strip():
            out.append(p.part)
    return out


def apply(store: nb.NotebookStore, plan: Plan, directory: Directory, *,
          allow_older: bool = False) -> dict[str, Any]:
    """Make the notebook hold ``plan``'s notes for its source: kept, added, retired (see the
    module's "Re-loading"). Refused whole, nothing changed: an unsafe plan, or a version
    older than the one held."""
    bad = unsafe(plan)
    if bad:
        raise DocumentRefused(f"{len(bad)} notes would hold an AWS identifier or a "
                              f"secret-looking string ({', '.join(bad[:5])}); nothing loaded")
    for p in plan.notes:
        try:
            nb._clean_text(p.text, None)    # the notebook's own bound, before any write
        except nb.NoteRefused as refused:
            raise DocumentRefused(f"{p.part}: {refused}; nothing loaded") from None
        if p.about and set(p.markings) & set(nb.OWNER_ONLY):
            raise DocumentRefused(f"{p.part}: an owner-only note is about the org, never a "
                                  "person; nothing loaded")
    prefix = f"{PREFIX}{plan.source}:"
    held = [n for n in store.seeded(prefix) if not n.get("retired_at")]
    newest = max((str(e.get("as_of") or "") for n in held for e in n.get("evidence") or ()
                  if isinstance(e, Mapping) and e.get("kind") == "document"), default="")
    if newest and plan.as_of < newest and not allow_older:
        raise DocumentRefused(f"{plan.title} as of {plan.as_of} is older than the version "
                              f"loaded ({newest}); nothing loaded (--allow-older to go back)")
    by_key = {n["seed_key"]: n for n in held}
    out: dict[str, Any] = {"source": plan.source, "document": plan.title,
                           "as_of": plan.as_of, "kept": 0, "added": 0, "retired": 0,
                           "people_added": 0, **plan.said}
    made: dict[str, str] = {}
    for p in plan.notes:
        key = p.key(plan.source)
        if key in by_key:
            store.restate(by_key[key]["id"], evidence=p.evidence)
            out["kept"] += 1
            continue
        if p.about and store.person(p.about) is None:
            store.keep_person(p.about, name=directory.name_of(p.about),
                              manager=directory.manager_oid(p.about))
            out["people_added"] += 1
        note = store.add(text=p.text, source="seed", author=AUTHOR, author_name=AUTHOR_NAME,
                         evidence=p.evidence, markings=p.markings, status=p.status,
                         seed_key=key, confirmed_by=p.confirmed_by,
                         confirmed_at=nb._now() if p.confirmed_by else None, about=p.about)
        made[p.part] = note["id"]
        out["added"] += 1
    wanted = {p.key(plan.source) for p in plan.notes}
    for key, n in by_key.items():
        if key in wanted:
            continue
        part = key[len(prefix):].rsplit(":", 1)[0]
        why = (f"{plan.title} as of {plan.as_of} says it differently: replaced by "
               f"{made[part]}" if part in made else
               f"{plan.title} as of {plan.as_of} no longer holds it")
        store.retire(n["id"], by=AUTHOR, by_name=AUTHOR_NAME, why=why, release_key=True)
        out["retired"] += 1
    return out


def owner_said(store: nb.NotebookStore, text: str, *, about_document: str, at: str
               ) -> dict[str, Any]:
    """The note given with a shared document, kept as the sharer's own word (every
    colleague reads it); the same words twice are one note."""
    text = " ".join(str(text or "").split())
    if not text:
        raise DocumentRefused("--owner-said needs words")
    words = f"The owner said, sharing {about_document} on {at}: {text}"
    key = f"{PREFIX}said:" + hashlib.sha256(words.encode()).hexdigest()[:12]
    if store.seeded(key):
        return {"owner_said": "kept"}
    store.add(text=nb._clean_text(words, None), source="seed", author=AUTHOR,
              author_name="the owner", markings=[], status="confirmed", seed_key=key,
              confirmed_by="the owner", confirmed_at=nb._now(),
              evidence=[{"kind": "owner_statement", "about": about_document, "at": at}])
    return {"owner_said": "added"}


def aliases(store: nb.NotebookStore) -> dict[str, list[tuple[str, str]]]:
    """Per person (object id), the other addresses the loaded access workbook says are
    theirs, each with its basis: identity forms the people map matches their records by
    (``people_map.study``), shown to the model with that basis."""
    out: dict[str, list[tuple[str, str]]] = {}
    for n in store.seeded(f"{PREFIX}access:"):
        if n.get("retired_at"):
            continue
        for e in n.get("evidence") or ():
            if not isinstance(e, Mapping) or e.get("kind") != "identity" or not e.get("person"):
                continue
            mine = out.setdefault(str(e["person"]).lower(), [])
            for a in e.get("addresses") or ():
                pair = (str(a.get("address") or "").lower(), str(a.get("basis") or ""))
                if pair[0] and pair[0] not in {x for x, _ in mine}:
                    mine.append(pair)
    return out


# ---------------------------------------------------------------------------- command line

def _directory(dsn: Optional[str]) -> tuple[Directory, str]:
    """The staff directory, read-only: ``--dsn``, else the Ask's standby, else the configured
    database (said in the result as a fallback)."""
    import psycopg
    from operating import standby_route
    from operating.pg import config
    from . import people_map
    route = "--dsn" if dsn else None
    if not dsn:
        dsn = standby_route.ask_standby_dsn()
        route = "the Ask's standby" if dsn else None
    if not dsn:
        dsn, route = config.dsn(), "fallback: the configured database (no standby named)"
    with psycopg.connect(dsn, autocommit=True, application_name="plx-org-document") as conn:
        conn.execute("SET default_transaction_read_only = on")
        # read again when the standby's replay cancelled it (one autocommit statement)
        return Directory(standby_route.survive(lambda: people_map.staff(conn),
                                               what="org document: staff")), route


def _keep_copy(state: Path, data: bytes, suffix: str) -> str:
    folder = state / "notebook" / "sources"
    folder.mkdir(parents=True, exist_ok=True, mode=0o700)
    os.chmod(folder, 0o700)
    target = folder / f"{hashlib.sha256(data).hexdigest()[:16]}{suffix}"
    if not target.exists():
        fd = os.open(str(target), os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
        with os.fdopen(fd, "wb") as handle:
            handle.write(data)
    return str(target)


def main(argv: Optional[Sequence[str]] = None) -> int:
    logging.basicConfig(level=logging.INFO, format="%(message)s")
    ap = argparse.ArgumentParser(prog="python3 -m operator_api.org_document")
    ap.add_argument("command", choices=("load",))
    ap.add_argument("--state-dir", default=os.environ.get("PLX_WORKBENCH_STATE_DIR")
                    or "/var/lib/plx-workbench/state")
    ap.add_argument("--dsn")
    ap.add_argument("--org", type=Path, help="the org chart's HTML page")
    ap.add_argument("--org-as-of", help="the chart's date when the page states none")
    ap.add_argument("--access", type=Path, help="the access workbook (.xlsx)")
    ap.add_argument("--access-as-of", help="the workbook's date when it states none")
    ap.add_argument("--link", action="append", default=[], metavar="CHART_ID=EMAIL",
                    help="the owner's link of a chart entry to a directory address")
    ap.add_argument("--owner-said", help="the note given with the access workbook when it was shared")
    ap.add_argument("--allow-older", action="store_true")
    ap.add_argument("--dry-run", action="store_true", help="plan only; the notebook is not "
                    "opened for writing and no copy is kept")
    args = ap.parse_args(argv)
    if not args.org and not args.access:
        ap.error("give --org, --access or both")
    links = {}
    for item in args.link:
        cid, sep, email = item.partition("=")
        if not sep or not cid.strip() or "@" not in email:
            ap.error(f"--link {item!r}: CHART_ID=EMAIL")
        links[cid.strip()] = email.strip().lower()
    state = Path(args.state_dir)
    directory, route = _directory(args.dsn)
    plans = []
    try:
        if args.org:
            data = args.org.read_bytes()
            copy = None if args.dry_run else _keep_copy(state, data, ".html")
            plans.append(org_plan(data, directory, links=links,
                                  as_of=_iso(args.org_as_of, "--org-as-of")
                                  if args.org_as_of else None, copy=copy))
        if args.access:
            plans.append(access_plan(args.access.read_bytes(), directory,
                                     name=f"the access workbook '{args.access.name}'",
                                     as_of=_iso(args.access_as_of, "--access-as-of")
                                     if args.access_as_of else None))
        for plan in plans:
            bad = unsafe(plan)
            if bad:
                raise DocumentRefused(f"{len(bad)} notes of {plan.title} would hold an AWS "
                                      "identifier or a secret-looking string; nothing loaded")
    except DocumentRefused as refused:
        print(json.dumps({"status": "refused", "reason": str(refused)}))
        return 2
    result: dict[str, Any] = {"directory_read_from": route, "loads": []}
    if args.dry_run:
        result["loads"] = [{"source": p.source, "document": p.title, "as_of": p.as_of,
                            "notes": len(p.notes),
                            "owner_only": sum(1 for n in p.notes if n.markings), **p.said}
                           for p in plans]
        print(json.dumps(result, indent=1, default=str))
        return 0
    store = nb.NotebookStore(state / "notebook")
    try:
        for plan in plans:
            try:
                result["loads"].append(apply(store, plan, directory,
                                             allow_older=args.allow_older))
            except DocumentRefused as refused:
                result["loads"].append({"source": plan.source, "status": "refused",
                                        "reason": str(refused)})
        if args.owner_said and args.access:
            at = next((p.as_of for p in plans if p.source == "access"),
                      date.today().isoformat())
            result.update(owner_said(store, args.owner_said,
                                     about_document=f"the access workbook "
                                     f"'{args.access.name}'", at=at))
    finally:
        store.close()
    print(json.dumps(result, indent=1, default=str))
    return 1 if any(r.get("status") == "refused" for r in result["loads"]) else 0


if __name__ == "__main__":
    sys.exit(main())
