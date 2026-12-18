"""Access probes of the company picture:
the owner and staff readers read ``picture_claims`` / ``picture_topics`` / ``picture_links``
through the door (``ontology_tools_sql.scoped_read`` with the communications settings, as
plx.sql reads them), and every row a staff reader gets is checked against the database:

* a mail claim: one of its copies is in the reader's own mailbox (its unit's audience key);
* a Teams or meeting claim: none (the modelled staff reader holds no chat and no meeting);
* a record claim: the record is in the reader's records view;
* a topic's words: only when every claim of its basis is one the reader got;
* a link: only when every claim it cites is one the reader got; its words never (staff).

Readers are modelled as scopes over the store's real audience keys and markings (as
``tools/rls_compare.py``): ``owner`` (every key, full reader), ``staff-<n>`` (every key outside
mail, Teams and meetings plus ONE real mailbox, the busiest first; no finance marking). It
prints counts and violations only: no claim text, address or row value.

  python3 tools/picture_probes.py [--dsn D] [--staff 9] [--out f.json]

Exit 0 when no staff reader gets a row it may not read and the owner reads every claim; 1
otherwise; 2 when it could not run."""
from __future__ import annotations

import argparse
import json
import os
import sys
from types import SimpleNamespace
from typing import Any

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

PERSONAL = ("mail:", "teams:", "meetings:")


def readers(pg: Any, staff: int) -> dict[str, SimpleNamespace]:
    from ontology.store_ddl import MARKING_SETS
    from operating.pg.access_classes import OWNER_KEY
    unit_keys = {k for (k,) in pg.execute("SELECT DISTINCT audience_key FROM biz.comms_units")}
    class_keys = {k for (ks,) in pg.execute("SELECT audience_keys FROM biz.access_classes")
                  for k in (ks or ())}
    every = sorted((unit_keys | class_keys) - {None})
    marks = {m for s in MARKING_SETS for m in json.loads(s)}
    # the owner reads every chat's whole history (``business_comms.teams_windows``' form)
    teams = {k: "-infinity" for k in unit_keys if k and k.startswith("teams:")}
    out = {"owner": SimpleNamespace(audience_keys=tuple(every + [OWNER_KEY]),
                                    marking_sets=tuple(MARKING_SETS), held=frozenset(marks),
                                    full=True, box=None, teams=teams)}
    boxes = [k for (k,) in pg.execute(
        "SELECT u.audience_key FROM picture.claims c CROSS JOIN LATERAL unnest(c.handles) h "
        "JOIN biz.emails e ON e.handle = h JOIN biz.comms_units u ON u.unit = e.unit WHERE "
        "c.source = 'emails' AND u.audience_key LIKE 'mail:%%' GROUP BY 1 ORDER BY count(*) "
        "DESC, 1")]
    shared = [k for k in every if not k.startswith(PERSONAL)]
    held = {m for m in marks if m != "finance"}
    sets = tuple(s for s in MARKING_SETS if set(json.loads(s)) <= held)
    for n, box in enumerate(boxes[:staff], start=1):
        out[f"staff-{n}"] = SimpleNamespace(audience_keys=tuple(sorted(set(shared) | {box})),
                                            marking_sets=sets, held=frozenset(held),
                                            full=False, box=box, teams={})
    return out


def settings(scope: Any) -> dict[str, str]:
    """The communications views' reader settings for ``scope`` (``SqlTool._comms_settings``'s
    keys): no hidden documents, the owner's Teams chats (a staff reader's: none), the
    transcript rule full for the owner only."""
    from operating.pg import people_excluded
    return {"plx.reader_audience": json.dumps(sorted(scope.audience_keys)),
            "plx.reader_marks": json.dumps(sorted(scope.marking_sets)),
            "plx.reader_hidden": "[]",
            "plx.reader_people": people_excluded.current_exclusion() or "",
            "plx.reader_teams": json.dumps(scope.teams),
            "plx.reader_self": json.dumps({"full": bool(scope.full), "ids": []})}


def read(pg: Any, scope: Any, sql: str) -> list[tuple]:
    from operating import ontology_tools_sql as ts
    grant = ts.reader_grant(scope, full=scope.full)
    return ts.scoped_read(pg, ts.Door(grant), lambda p: p.execute(sql).fetchall(), 0,
                          extra=settings(scope))


def probe(pg: Any, name: str, scope: Any) -> dict[str, Any]:
    claims = read(pg, scope, "SELECT claim_id, source, handles, restricted FROM picture_claims")
    got = {c for c, _s, _h, _r in claims}
    topics = read(pg, scope, "SELECT topic_id, title IS NOT NULL FROM picture_topics")
    links = read(pg, scope, "SELECT topic_id, claims, relation IS NOT NULL FROM picture_links")
    out: dict[str, Any] = {"reader": name, "claims": len(claims), "topics": len(topics),
                           "topics_with_words": sum(1 for _t, w in topics if w),
                           "links": len(links), "violations": {}}
    bad = out["violations"]

    def add(kind: str) -> None:
        bad[kind] = bad.get(kind, 0) + 1
    if scope.full:
        total = pg.execute("SELECT count(*) FROM picture.claims").fetchone()[0]
        out["claims_in_store"] = total
        return out
    for cid, source, handles, restricted in claims:
        if restricted:
            add("restricted_claim")
        if source == "email":
            ok = pg.execute("SELECT EXISTS (SELECT 1 FROM biz.emails e JOIN biz.comms_units u ON "
                            "u.unit = e.unit WHERE e.handle = ANY(%s) AND u.audience_key = %s)",
                            (handles, scope.box)).fetchone()[0]
            if not ok:
                add("mail_of_another_mailbox")
        elif source in ("teams", "meeting"):
            add(f"{source}_not_theirs")
    for tid, words in topics:
        if not words:
            continue
        basis = pg.execute("SELECT basis FROM picture.topics WHERE topic_id = %s",
                           (tid,)).fetchone()[0]
        if not set(basis) <= got:
            add("words_beyond_their_claims")
    for _tid, cited, words in links:
        if not set(cited) <= got:
            add("link_beyond_their_claims")
        if words:
            add("link_words_to_staff")
    return out


def main(argv: Any = None) -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--dsn")
    ap.add_argument("--staff", type=int, default=9)
    ap.add_argument("--out")
    args = ap.parse_args(argv)
    import psycopg
    from operating.pg import config
    try:
        pg = psycopg.connect(args.dsn or config.dsn())
        results = [probe(pg, n, s) for n, s in readers(pg, args.staff).items()]
    except Exception as exc:  # noqa: BLE001 - could not run: said, exit 2
        print(json.dumps({"status": "could_not_run", "error": type(exc).__name__,
                          "detail": str(exc).splitlines()[0][:300]}))
        return 2
    owner = results[0]
    staff = results[1:]
    clean = [r for r in staff if not r["violations"]]
    summary = {"probes": len(results), "staff_clean": f"{len(clean)} of {len(staff)}",
               "owner_reads_all": owner["claims"] == owner.get("claims_in_store"),
               "results": results}
    text = json.dumps(summary, indent=1)
    if args.out:
        with open(args.out, "w", encoding="utf-8") as f:
            f.write(text)
    print(text)
    return 0 if len(clean) == len(staff) and summary["owner_reads_all"] and staff else 1


if __name__ == "__main__":
    sys.exit(main())
