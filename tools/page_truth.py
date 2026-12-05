#!/usr/bin/env python3
"""Page numbers against the measure layer's SQL (read-only, no model).

Each check reads one number from a served page (the live API as the signed-in reader of
``TICKET_FILE``) and the same fact from its measure (``operating/measures.json``: the one
definition, ``measures.where_sql``) on the standby (``STANDBY_DSN``, default the local
socket), and says where they differ. Exit 1 on any difference or unreadable side: a number
that cannot be compared is a failure, never a pass.

  python3 tools/page_truth.py            run every check
  python3 tools/page_truth.py --list     name them

Meant to run nightly on the standby side and after each deploy; the seeded edge rows (a BC
pilot PO, a NULL days_late, a cancelled hold, a NULL owner_role) are the tests' fixtures
(operator_api/tests/test_page_sql.py, test_page_account.py)."""
from __future__ import annotations

import json
import os
import subprocess
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))
from operating import measures  # noqa: E402

HOST = os.environ.get("BASE_HOST", "")
if not HOST:
    raise SystemExit("page_truth: set BASE_HOST to the host name the app answers on (no default)")
DSN = os.environ.get("STANDBY_DSN", "host=/run/plx-standby-pg dbname=plx user=plx_api")
TICKET = Path(os.environ.get("TICKET_FILE", Path.home() / ".config/plx/page-measure-access-link"))


def api(path: str, jar: str) -> dict:
    out = subprocess.run(["curl", "-sk", "--max-time", "90", "--resolve", f"{HOST}:443:127.0.0.1",
                          "-b", jar, f"https://{HOST}{path}"], capture_output=True, text=True)
    return json.loads(out.stdout)


def login(jar: str) -> None:
    """Sign in with a measure session minted now (a ticket is single use)."""
    subprocess.run(["sudo", "-n", "/usr/local/sbin/plx-mint-link", "--measure", "30"],
                   check=True, capture_output=True)
    ticket = TICKET.read_text().strip().split("#ticket=")[1]
    subprocess.run(["curl", "-sk", "--resolve", f"{HOST}:443:127.0.0.1", "-c", jar, "-H",
                    "content-type: application/json", "-d", json.dumps({"ticket": ticket}),
                    f"https://{HOST}/api/auth/service-login", "-o", os.devnull], check=True)


def sql(statement: str) -> int:
    # the measures' where clauses name their tables unqualified: the biz schema first
    env = {**os.environ, "PGOPTIONS": "-c search_path=biz,public"}
    out = subprocess.run(["psql", DSN, "-Atc", statement], capture_output=True, text=True, env=env)
    if out.returncode or not out.stdout.strip():
        raise RuntimeError(f"the standby read failed: {out.stderr.strip()[:200] or 'no value'}")
    return int(out.stdout.strip())


def count(measure: str) -> int:
    """The measure's own value; ``rows:<measure>``: how many rows its definition selects (a
    list page counts rows, the measure counts distinct codes: the gap is the rows with none)."""
    rows = measure.startswith("rows:")
    name = measure.removeprefix("rows:")
    m = measures.measures()[name]
    return sql(f"SELECT {'count(*)' if rows else m['value']} FROM biz.{m['view']} "
               f"WHERE {measures.where_sql(name)}")


# (name, page path, the number in its answer, measure)
CHECKS = [
    ("home late POs", "/api/home", lambda d: d["needs_attention"]["late_total"], "late_purchase_orders"),
    ("sidebar late POs", "/api/sidebar", lambda d: d["late_total"], "late_purchase_orders"),
    ("late list total", "/api/late?limit=1", lambda d: d["total"], "late_purchase_orders"),
    ("records QC hold (rows)", "/api/records/list?view=batches&f=on_hold:yes&limit=1&facets=false",
     lambda d: d["total"], "rows:batches_on_hold"),
]


def rows(statement: str) -> list[list[str]]:
    out = subprocess.run(["psql", DSN, "-AtF", "\t", "-c", statement], capture_output=True, text=True)
    if out.returncode:
        raise RuntimeError(out.stderr.strip()[:200])
    return [line.split("\t") for line in out.stdout.splitlines() if line]


# Team: a person's mail sent in the last 28 days against the measure ``mail_sent`` (distinct
# non-bulk messages whose sender is the person's address, ET days ending at the panel's window).
TEAM_PEOPLE = 12


def team_mail_sent(jar: str) -> list[tuple[str, object, object]]:
    team = api("/api/team", jar)
    if "error" in team:
        raise RuntimeError(f"the Team page answered {team['error'].get('code')}")
    to = team["window_to"][:10]
    staff = {n.lower(): e for n, e in rows("SELECT name, lower(email) FROM biz.staff WHERE email "
                                           "IS NOT NULL AND name IS NOT NULL")}
    people = [p for p in team["people"] if not p.get("shared") and p["name"].lower() in staff]
    people.sort(key=lambda p: -(p.get("d28") or {}).get("mail_sent", 0))
    out = []
    for p in people[:TEAM_PEOPLE]:
        m = measures.measures()["mail_sent"]
        truth = sql(f"SELECT count(DISTINCT message_id) FROM biz.emails WHERE "
                    f"{measures.where_sql('mail_sent')} AND lower(sender) = '{staff[p['name'].lower()]}' "
                    f"AND (sent_at AT TIME ZONE 'America/New_York')::date BETWEEN "
                    f"DATE '{to}' - 27 AND DATE '{to}'")
        out.append((f"team mail sent 28 d: {p['name']}", p["d28"]["mail_sent"], truth))
    if not out:
        raise RuntimeError("no Team person could be matched to a staff address")
    return out


def insight_measure_tiles(jar: str) -> list[tuple[str, object, object]]:
    """Insights: every snapshot measure's tile (one value, as it stands now) against the
    measure's own value on the standby. A tile whose statement was rewritten, or read through
    a narrower door, differs here."""
    out = []
    for name, m in measures.measures().items():
        if m.get("date") or m.get("per") or m.get("unit") not in ("count",):
            continue
        tile = api(f"/api/insights/measure_{name}", jar)
        if "error" in tile or not tile.get("rows"):
            raise RuntimeError(f"tile measure_{name} answered "
                               f"{(tile.get('error') or {}).get('code', 'no rows')}")
        col = tile["columns"].index("value")
        out.append((f"insights tile measure_{name}", int(float(tile["rows"][0][col])), count(name)))
    if not out:
        raise RuntimeError("no snapshot count measure tile was read")
    return out


def late_order_numbers(jar: str) -> list[tuple[str, object, object]]:
    """Late customer orders: the open ``customer_order_late`` alerts (what the briefing and the
    alert list count) against the measure ``late_orders`` (one definition: open, past required
    date, of record). "Later than this customer's orders usually are" is its own alert type
    (``customer_order_slower_than_usual``) and is not counted here."""
    out = []
    alerts = sql("SELECT count(*) FROM biz.alerts WHERE rule = 'customer_order_late' AND "
                 "state = 'open'")
    out.append(("alerts customer_order_late open", alerts, count("late_orders")))
    return out


def main(argv: list[str]) -> int:
    if "--list" in argv:
        print("\n".join([c[0] for c in CHECKS] + ["team mail sent 28 d (per person)",
                                                  "late customer orders (records, alerts)",
                                                  "insights measure tiles (counts)"]))
        return 0
    jar = f"/tmp/page-truth-{os.getpid()}.jar"
    try:
        login(jar)
        bad = 0
        for name, path, pick, measure in CHECKS:
            try:
                body = api(path, jar)
                if "error" in body:
                    raise RuntimeError(f"the page answered {body['error'].get('code')}")
                page, truth = pick(body), count(measure)
            except Exception as exc:  # noqa: BLE001 - uncomparable is a failure
                print(f"FAIL {name}: unreadable ({type(exc).__name__}: {exc})")
                bad += 1
                continue
            same = page == truth
            bad += not same
            print(f"{'ok  ' if same else 'FAIL'} {name}: page {page}, measure {measure} {truth}")
        for group in (team_mail_sent, late_order_numbers, insight_measure_tiles):
            try:
                results = group(jar)
            except Exception as exc:  # noqa: BLE001 - uncomparable is a failure
                print(f"FAIL {group.__name__}: unreadable ({type(exc).__name__}: {exc})")
                bad += 1
                continue
            for name, page, truth in results:
                same = page == truth
                bad += not same
                print(f"{'ok  ' if same else 'FAIL'} {name}: page {page}, measure {truth}")
        return 1 if bad else 0
    finally:
        Path(jar).unlink(missing_ok=True)


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
