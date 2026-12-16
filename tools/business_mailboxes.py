#!/usr/bin/env python3
"""The business-mailbox list Vince needs (security plan v4; VINCE-AWS-STEPS steps 11 and 13),
and the PowerShell that applies it, from what mail capture reads today.

The list is every mailbox the capture store holds (``mailboxes``: what the directory-wide
capture read, its HR/payroll deny list and the people exclusion already applied at capture
time), checked again against today's deny list (``integrations/mail_all_mailboxes_scope.json``,
``mail_directory_scope.DenyList``: a mailbox it matches now is left out and counted), each
with its purpose as capture decided it (``shared`` or ``personal``). Nothing here decides what
a mailbox is.

Writes (outside Git: it names staff mailboxes) into ``--out``:

* ``business-mailboxes.csv``: upn, purpose;
* ``vince-mailbox-steps.ps1``: step 11 (read rights for the full readers, from
  ``deploy/aws/org/names.json``) and step 13 (the custom attribute that puts each mailbox in
  the pickup app's Exchange scope), one loop each, each line's result printed, stopping on
  nothing silently (a mailbox that no longer exists is reported as such);
* a count summary on stdout (no address).

Read-only on the capture store (``mode=ro``):

    python3 tools/business_mailboxes.py --capture-db /data/plx-state/mail-capture/capture.db \\
        --out /data/scratch/security-1214/vince --people people.json

``--people``: a JSON list of the full readers' sign-in addresses, in the order of names.json's
``full_readers`` (addresses are not kept in the repo).
"""
from __future__ import annotations

import argparse
import csv
import json
from pathlib import Path
import sqlite3
import sys

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

ATTRIBUTE = "CustomAttribute10"
MARK = "PLX-Business"


def mailboxes(db: Path) -> list[dict]:
    conn = sqlite3.connect(f"file:{db}?mode=ro", uri=True)
    rows = conn.execute(
        "SELECT m.upn, m.identities, coalesce(p.purpose, 'undecided'), d.department "
        "FROM mailboxes m LEFT JOIN mailbox_purpose p USING (mailbox_id) "
        "LEFT JOIN mailbox_directory d USING (mailbox_id) ORDER BY lower(m.upn)").fetchall()
    out = []
    for upn, identities, purpose, department in rows:
        try:
            ids = json.loads(identities or "[]")
        except ValueError:
            ids = []
        proxies = [f"smtp:{a}" for a in ids if isinstance(a, str) and "@" in a]
        out.append({"upn": upn.lower(), "purpose": purpose, "department": department,
                    "proxyAddresses": proxies})
    return out


def deny_list():
    from integrations.mail_directory_scope import DenyList
    scope = json.loads((ROOT / "integrations" / "mail_all_mailboxes_scope.json").read_text())
    d = scope["deny"]
    return DenyList(d["address_tokens"], d["departments"], d["reason"])


def script(boxes: list[dict], people: list[str]) -> str:
    q = lambda s: "'" + s.replace("'", "''") + "'"   # noqa: E731
    lines = [
        "# PLX: business mailboxes (VINCE-AWS-STEPS.md steps 11 and 13). Run in Exchange",
        "# Online PowerShell after Connect-ExchangeOnline. Every line prints what it did.",
        "$ErrorActionPreference = 'Continue'",
        "$mailboxes = @(" + ", ".join(q(b["upn"]) for b in boxes) + ")",
        "$people = @(" + ", ".join(q(p) for p in people) + ")",
        "",
        "# Step 11: read rights for the full readers on every business mailbox",
        "foreach ($m in $mailboxes) { foreach ($p in $people) {",
        "  try { Add-MailboxPermission -Identity $m -User $p -AccessRights FullAccess "
        "-InheritanceType All -AutoMapping $false -ErrorAction Stop | Out-Null; "
        "Write-Output \"ok    $p -> $m\" }",
        "  catch { Write-Output \"FAIL  $p -> $m : $($_.Exception.Message)\" } } }",
        "",
        f"# Step 13: mark each business mailbox for the pickup app's Exchange scope",
        "foreach ($m in $mailboxes) {",
        f"  try {{ Set-Mailbox -Identity $m -{ATTRIBUTE} '{MARK}' -ErrorAction Stop; "
        "Write-Output \"ok    marked $m\" }",
        "  catch { Write-Output \"FAIL  $m : $($_.Exception.Message)\" } }",
        "",
        f"# check: how many carry the mark (should equal {len(boxes)})",
        f"(Get-Mailbox -ResultSize Unlimited -Filter \"{ATTRIBUTE} -eq '{MARK}'\").Count",
    ]
    return "\n".join(lines) + "\n"


def main(argv=None) -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--capture-db", type=Path, required=True)
    ap.add_argument("--out", type=Path, required=True)
    ap.add_argument("--people", type=Path, required=True)
    args = ap.parse_args(argv)
    names = json.loads((ROOT / "deploy" / "aws" / "org" / "names.json").read_text())
    people = json.loads(args.people.read_text())
    if not isinstance(people, list) or not all(isinstance(p, str) and "@" in p for p in people):
        raise SystemExit("--people is a JSON list of sign-in addresses")
    wanted = len([x for x in names["full_readers"].replace(" and ", ", ").split(", ") if x])
    if len(people) != wanted:
        raise SystemExit(f"names.json lists {wanted} full readers; --people has {len(people)}")
    deny = deny_list()
    boxes, denied = [], 0
    for b in mailboxes(args.capture_db):
        if deny.denies({"mail": b["upn"], "userPrincipalName": b["upn"],
                        "proxyAddresses": b["proxyAddresses"], "department": b["department"]}):
            denied += 1
            continue
        boxes.append(b)
    args.out.mkdir(parents=True, exist_ok=True, mode=0o700)
    with open(args.out / "business-mailboxes.csv", "w", newline="") as f:
        w = csv.writer(f)
        w.writerow(["upn", "purpose"])
        for b in boxes:
            w.writerow([b["upn"], b["purpose"]])
    (args.out / "vince-mailbox-steps.ps1").write_text(script(boxes, people), "utf-8")
    counts = {}
    for b in boxes:
        counts[b["purpose"]] = counts.get(b["purpose"], 0) + 1
    print(json.dumps({"mailboxes": len(boxes), "by_purpose": counts,
                      "left_out_by_todays_deny_list": denied, "people": len(people)}))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
