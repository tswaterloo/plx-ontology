"""Messages tied to the customers and suppliers they are with or about, beyond the stored
links: the mail addresses on a message, and the party names its text spells.

``biz.emails.customers`` / ``suppliers`` held only the ontology's own links (the sender
step's, a record number's). A customer's mail from a colleague's address, a reply copying a
supplier, and a Teams message naming a customer were linked to nothing, so a roll-up from a
customer to everything said about it missed them. Two kinds of key can link a message:

* **Domain** (mail): a participant address (sender, to, cc) on a registrable domain that
  party rows hold (a customer's or supplier's stored ``email`` or ``website``, a BC contact
  related to it); never one of our own domains (the staff table's).
* **Name** (mail subject, Teams text): a party's whole normalized name
  (``identity_scoring.normalize_name``) as a run of words; a name inside a longer name also
  spelled there is part of that name.

WHO DECIDES: the model. A key links a message to a party row only where
``operating.pg.link_judge`` judged that key a link to that row (``biz.link_judgements``,
read once per run); a key judged not_link or cannot_tell, or not judged yet, links nothing
and is counted by why (``held``; the unjudged keys are kept in the table's marks and alarmed
by ``ops_alarms`` until the judge reads them). No word list, letter count, message count or
sender spread decides: those are evidence the model reads.

Run by ``fill`` and ``refresh_changed`` on the rows they write, by ``link_judge apply`` on the
rows a changed judgement bears on (``redecide``), and as ``python3 -m
operating.pg.message_parties`` (``measure`` counts and writes nothing; ``apply`` writes the
union of the stored links and the judged keys). Stdlib plus psycopg."""
from __future__ import annotations

import json
import re
import sys
import zlib
from collections import defaultdict
from typing import Any, Iterable, Iterator, Mapping, Sequence

from operating.crypto import identity

BATCH = 20000
# the rule's version (``business_comms.links_rule``): the judgements' reading version
RULES = {"judged_by": "operating.pg.link_judge"}
_ADDR = re.compile(r"[A-Za-z0-9._%+'-]+@([A-Za-z0-9.-]+\.[A-Za-z]{2,})")
_KINDS = ("customer", "supplier")
_TABLES = {"customer": "customers", "supplier": "suppliers"}


# English function words: evidence for the link judge (``link_judge.name_candidates``) and
# ``party_keys``; never a verdict here
FUNCTION_WORDS = frozenset(
    "a an and are as at be but by can do dont for from had has have he her his i if in is it "
    "its me my no not of on one or our she so that the their them there they this to up us "
    "use was we were what when who will with you your all any each more most new old other "
    "some such than then these those very unknown misc miscellaneous cash default test "
    "customer supplier vendor sample samples other general".split())


class PartyIndex:
    """Every domain and name a party row holds (``link_judge.keys``) and, per key, the rows the
    model judged it a link to (``judged``: (kind, key, party kind, handle) -> verdict)."""

    def __init__(self, parties: Iterable[Mapping[str, Any]], own_domains: Iterable[str] = (),
                 judged: Mapping[tuple, str] | None = None):
        from ontology.identity_scoring import normalize_name
        from operating.pg import link_judge
        self._norm = normalize_name
        by_domain, by_name, _ = link_judge.keys(list(parties), own_domains)
        judged = judged or {}
        self.state: dict[tuple[str, str], str] = {}

        def served(kind: str, key: str, holders: Sequence[Mapping[str, Any]]) -> tuple:
            verdicts = [judged.get((kind, key, h["kind"], h["handle"])) for h in holders]
            linked = tuple(sorted({(h["kind"], h["handle"]) for h, v in zip(holders, verdicts)
                                   if v == "link"}))
            self.state[(kind, key)] = ("link" if linked else "unjudged" if None in verdicts
                                       else "not_link" if "not_link" in verdicts
                                       else "cannot_tell")
            return linked
        self.domains = {d: served("comm_domain", d, hs) for d, hs in by_domain.items()}
        self.names = {n: served("comm_name", n, hs) for n, hs in by_name.items()}
        self.max_len = max((len(n.split(" ")) for n in self.names), default=1)

    def parties_of_domains(self, domains: Iterable[str]) -> set:
        from ontology import mentions
        out: set = set()
        for d in domains:
            out.update(self.domains.get(mentions.registrable_domain(d.lower()), ()))
        return out

    def names_in(self, text: str) -> set:
        """The normalized party names a text spells (whole word runs)."""
        words = self._norm(text).split(" ")
        spans = []
        for i in range(len(words)):
            for n in range(1, min(self.max_len, len(words) - i) + 1):
                run = " ".join(words[i:i + n])
                if run in self.names:
                    spans.append((i, i + n, run))
        # a name inside a longer name that is also spelled here is part of that name
        # ("Express Car Wash" inside "Royal Coach Express Car Wash"): the longest stays
        return {run for a, b, run in spans
                if not any(c <= a and b <= d and (d - c) > (b - a) for c, d, _ in spans)}


def _held(index: PartyIndex, kind: str, hits: Mapping[str, int]) -> dict[str, Any]:
    """Keys a pass found in messages that link nothing, by why (counts; the unjudged keys
    themselves, for the judge and the alarm)."""
    out: dict[str, Any] = {"not_link": 0, "cannot_tell": 0, "unjudged": []}
    for key in hits:
        state = index.state.get((kind, key), "unjudged")
        if state == "unjudged":
            out["unjudged"].append(key)
        elif state != "link":
            out[state] += 1
    out["unjudged"].sort()
    return out


ACTIVE = {"customer": ("sales_orders", "sales_invoices", "customer_balances"),
          "supplier": ("purchase_orders", "supplier_invoices", "supplier_balances")}


def load_parties(conn: Any) -> tuple[list[dict], list[str]]:
    """The parties with business behind them (an order, an invoice or a balance: a row
    nothing was ever done with names nothing) and our own domains and people's names."""
    rows = []
    for kind, view, website in (("customer", "customers", "NULL"),
                                ("supplier", "suppliers", "website")):
        active = " OR ".join(f"EXISTS (SELECT 1 FROM biz.{t} x WHERE x.{kind}_handle = "
                             "p.handle)" for t in ACTIVE[kind])
        for name, email, site, handle, ok in conn.execute(
                f"SELECT name, email, {website}, handle, {active} FROM biz.{view} p"):
            rows.append({"kind": kind, "name": name, "email": email, "website": site,
                         "handle": handle, "active": bool(ok)})
    if identity.state():   # party addresses are vault tokens: the rules read written forms
        for r, email in zip(rows, identity.plain_values([r["email"] for r in rows],
                                                         purpose="message_parties")):
            r["email"] = email
    # the addresses party records and BC contacts hold (comm_links.identities) are the party's
    # too: its domain rule reads them as it reads the party row's own email
    from operating.pg import comm_links
    held: dict[str, set] = {}
    for addr, owners in comm_links.identities(conn).items():
        for kind, handle, _ in owners:
            held.setdefault(handle, set()).add(addr)
    for r in rows:
        extra = held.get(r["handle"])
        if extra:
            r["email"] = " ".join(filter(None, [r["email"], *sorted(extra)]))
    if identity.state():   # staff addresses and names are vault tokens: read back
        own = sorted({e.lower().split("@")[1] for e in identity.plain_values(
            [r[0] for r in conn.execute("SELECT email FROM biz.staff WHERE email IS NOT NULL")],
            purpose="message_parties") if "@" in e})
        people = identity.plain_values(
            [r[0] for r in conn.execute("SELECT name FROM biz.staff WHERE name IS NOT NULL")],
            purpose="message_parties")
    else:
        own = [r[0] for r in conn.execute(
            "SELECT DISTINCT split_part(lower(email), '@', 2) FROM biz.staff "
            "WHERE email LIKE '%@%'")]
        people = [r[0] for r in conn.execute("SELECT name FROM biz.staff WHERE name IS NOT NULL")]
    rows.append({"people": people})
    return rows, own


def _chunks(seq: Sequence, n: int) -> Iterator[Sequence]:
    for i in range(0, len(seq), n):
        yield seq[i:i + n]


def domain_hits(conn: Any, index: PartyIndex, table: str, where: str
                ) -> tuple[dict[str, set], dict[str, int]]:
    """(object id -> parties of its participant domains judged links, registrable domain ->
    messages for every party domain found), read from the table's own ``domains`` column."""
    from ontology import mentions
    seen: dict[str, str] = {}
    for (d,) in conn.execute(f"SELECT DISTINCT unnest(t.domains) FROM {table} t WHERE {where}"):
        reg = mentions.registrable_domain(d.lower())
        if reg in index.domains:
            seen[d] = reg
    out: dict[str, set] = {}
    found: dict[str, int] = defaultdict(int)
    if not seen:
        return out, dict(found)
    conn.execute("CREATE TEMP TABLE IF NOT EXISTS mp_seen (domain text PRIMARY KEY)")
    conn.execute("TRUNCATE mp_seen")
    with conn.cursor().copy("COPY mp_seen (domain) FROM STDIN") as cp:
        for d in seen:
            cp.write_row((d,))
    for oid, doms in conn.execute(
            f"SELECT object_ids[1], domains FROM {table} t WHERE {where} AND "
            "domains && ARRAY(SELECT domain FROM mp_seen)"):
        for reg in {seen[d] for d in doms if d in seen}:
            found[reg] += 1
            for party in index.domains[reg]:
                out.setdefault(oid, set()).add(party)
    return out, dict(found)


def _has_col(conn: Any, table: str, col: str) -> bool:
    schema, _, name = table.partition(".")
    if not name:
        schema, name = "biz", schema
    row = conn.execute(
        "SELECT EXISTS (SELECT 1 FROM information_schema.columns WHERE table_schema = %s "
        "AND table_name = %s AND column_name = %s)", (schema, name, col)).fetchone()
    return isinstance(row, (tuple, list)) and bool(row) and row[0] is True


def _texts(conn: Any, view: str, table: str, where: str) -> Iterator[tuple[str, str]]:
    """(object id, text) of the rows: a mail's subject, a Teams message's own text (``said``,
    ``subject`` and ``chat_topic`` when carried by the table, else the version's unmarked
    document text as ``comms_search`` opens it)."""
    if view == "emails":
        yield from conn.execute(f"SELECT t.object_ids[1], t.subject FROM {table} t WHERE {where} "
                                "AND t.subject IS NOT NULL")
        return
    if _has_col(conn, table, "said"):
        topic_expr = "t.chat_topic" if _has_col(conn, table, "chat_topic") else "NULL::text"
        for oid, subj, topic, said in conn.execute(
                f"SELECT t.object_ids[1], t.subject, {topic_expr}, t.said FROM {table} t "
                f"WHERE {where} AND (t.said IS NOT NULL OR t.subject IS NOT NULL OR "
                f"{topic_expr} IS NOT NULL)"):
            parts = [p for p in (subj, topic, own_text(said) if said else None) if p]
            if parts:
                yield oid, "\n".join(parts)
        return
    cur = conn.execute(
        f"SELECT t.object_ids[1], c.body FROM {table} t JOIN ontology.text_fields fd ON "
        "fd.version_handle = t.handle AND fd.object_id = t.object_ids[1] AND fd.markings = '[]' "
        f"JOIN ontology.text_chunks c ON c.field_id = fd.field_id WHERE {where} "
        "ORDER BY t.object_ids[1], fd.field_id, c.start")
    last, parts = None, []
    for oid, body in cur:
        if oid != last and parts:
            yield last, own_text("\n".join(parts))
            parts = []
        last = oid
        try:
            parts.append(zlib.decompress(bytes(body)).decode("utf-8", "replace"))
        except zlib.error:
            continue
    if parts:
        yield last, own_text("\n".join(parts))


def own_text(text: str) -> str:
    """The sender's own words: a reply's quoted history and a forward's body are another
    message's text (``mentions.quoted_ranges``)."""
    from ontology import mentions
    ranges = mentions.quoted_ranges(text)
    if not ranges:
        return text
    out, at = [], 0
    for start, end in sorted(ranges):
        if start > at:
            out.append(text[at:start])
        at = max(at, end)
    out.append(text[at:])
    return "\n".join(out)


def name_hits(conn: Any, index: PartyIndex, view: str, table: str, where: str
              ) -> tuple[dict[str, set], dict[str, int]]:
    """(object id -> parties of the names its text spells judged links, name -> messages
    spelling it, for every party name found)."""
    out: dict[str, set] = {}
    found: dict[str, int] = defaultdict(int)
    for oid, text in _texts(conn, view, table, where):
        for name in index.names_in(text):
            found[name] += 1
            if index.names[name]:
                out.setdefault(oid, set()).update(index.names[name])
    return out, dict(found)


def judged_index(conn: Any) -> PartyIndex:
    """The index over the party rows now and the model's judgements now."""
    from operating.pg import link_judge
    parties, own = load_parties(conn)
    return PartyIndex(parties, own, link_judge.verdicts(conn))


def infer(conn: Any, view: str, table: str, where: str = "true",
          index: PartyIndex | None = None) -> tuple[dict[str, set], dict[str, Any]]:
    """The parties each row of ``table`` (where ``where``) is with or about: the judged keys
    it carries, then ``comm_links``' own rules. ``held``: the keys found that link nothing, by
    why."""
    index = index or judged_index(conn)
    row_where = (
        f"({where}) AND NOT (t.message_type = 'unknownFutureValue' "
        "AND coalesce(btrim(t.said), '') = '' AND coalesce(btrim(t.subject), '') = '')"
        if (view == "teams_messages" and _has_col(conn, table, "message_type")
            and _has_col(conn, table, "said")) else where)
    got, doms = (domain_hits(conn, index, table, row_where)
                 if (view == "emails" or (view == "teams_messages"
                                          and _has_col(conn, table, "domains")))
                 else ({}, {}))
    by_name, names = name_hits(conn, index, view, table, row_where)
    n_dom = len(got)
    basis: dict[tuple, tuple] = {}
    for via, found in (("domain", got), ("name", by_name)):
        for oid, ps in found.items():
            for k, h in ps:
                basis.setdefault((oid, k, h), (via, "model"))
    for oid, parties_ in by_name.items():
        got.setdefault(oid, set()).update(parties_)
    from operating.pg import comm_links
    comm = comm_links.infer(conn, view, table, row_where, got, basis)
    held = {"domain": _held(index, "comm_domain", doms), "name": _held(index, "comm_name", names)}
    return got, {"basis": basis, "comm_links": comm, "by_domain": n_dom,
                 "by_name": len(by_name), "union": len(got), "held": held,
                 "unjudged": sorted({*(f"domain:{k}" for k in held["domain"]["unjudged"]),
                                     *(f"name:{k}" for k in held["name"]["unjudged"])}),
                 "linking_names": sum(1 for v in index.names.values() if v),
                 "linking_domains": sum(1 for v in index.domains.values() if v)}


def apply(conn: Any, view: str, table: str, where: str = "true", *, write: bool = True,
          index: PartyIndex | None = None) -> dict[str, Any]:
    """Union the inferred parties into the rows' ``customers`` / ``suppliers`` (never removes
    a stored link). ``write`` False: count only."""
    needed = ["biz.staff", *(f"biz.{t}" for k in _KINDS for t in
                             (_TABLES[k], *ACTIVE[k]))]
    missing = [r for r in needed if index is None and conn.execute(
        "SELECT to_regclass(%s) IS NULL", (r,)).fetchone()[0]]
    if missing:   # the party tables are not built yet (a first build): nothing is claimed
        return {"skipped": f"no {', '.join(missing)}", "rows_updated": 0, "unjudged": []}
    got, stats = infer(conn, view, table, where, index)
    changed = 0
    if got:
        conn.execute("DROP TABLE IF EXISTS pg_temp.mp_add")
        conn.execute("CREATE TEMP TABLE mp_add (oid text PRIMARY KEY, customers text[], "
                     "suppliers text[])")
        with conn.cursor().copy("COPY mp_add (oid, customers, suppliers) FROM STDIN") as cp:
            for oid, ps in got.items():
                cp.write_row((oid, sorted(h for k, h in ps if k == "customer"),
                              sorted(h for k, h in ps if k == "supplier")))
        stats["newly_covered"] = conn.execute(
            f"SELECT count(*) FROM {table} t JOIN mp_add a ON t.object_ids[1] = a.oid WHERE "
            "t.customers = '{}' AND t.suppliers = '{}'").fetchone()[0]
        if write:   # one statement: a row gaining both kinds is rewritten once
            def gain(col: str) -> str:
                return f"(cardinality(a.{col}) > 0 AND NOT t.{col} @> a.{col})"

            def union(col: str) -> str:
                return (f"CASE WHEN {gain(col)} THEN ARRAY(SELECT DISTINCT x FROM unnest("
                        f"t.{col} || a.{col}) x ORDER BY 1) ELSE t.{col} END")
            changed = conn.execute(
                "UPDATE " + table + " t SET " + ", ".join(
                    f"{c} = {union(c)}" for c in _TABLES.values()) + " FROM mp_add a WHERE "
                "t.object_ids[1] = a.oid AND (" + " OR ".join(
                    gain(c) for c in _TABLES.values()) + ")").rowcount
    stats["rows_updated"] = changed
    stats.pop("basis", None)   # the derived links' basis goes to ``derive``, never a wide update
    return stats


def _stage_links(write: Any, view: str, where: str = "true") -> None:
    """Temp tables ``mp_r`` (the objects with a link of the table's types or a value held)
    and ``mp_lk`` (their links by ``business_comms._links_sql``, the build's own rule)."""
    from operating.pg import business_comms as bc
    spec = bc.SPECS[view]
    t = f"{bc.bv.SCHEMA}.{view}"
    bc._prep(write, spec, None)
    write.execute("SET LOCAL search_path = ontology, public")
    types = ", ".join(bc.bv_lit(x) for x in spec.types)
    write.execute("DROP TABLE IF EXISTS pg_temp.mp_r")
    scoped = "" if where == "true" else (
        f" AND l.from_object IN (SELECT t.object_ids[1] FROM {t} t WHERE {where})")
    write.execute("CREATE TEMP TABLE mp_r AS SELECT DISTINCT l.from_object AS object_id "
                  "FROM links l JOIN objects o ON o.object_id = l.from_object WHERE "
                  f"l.superseded_at IS NULL AND o.object_type IN ({types}){scoped} UNION SELECT "
                  f"t.object_ids[1] FROM {t} t WHERE ({where}) AND (t.customers <> '{{}}' OR "
                  "t.suppliers <> '{}' OR t.records <> '{}')")
    write.execute("CREATE INDEX ON mp_r (object_id)")
    write.execute("ANALYZE mp_r")
    write.execute("DROP TABLE IF EXISTS pg_temp.mp_lk")
    write.execute("CREATE TEMP TABLE mp_lk AS " + bc._links_sql(spec, "mp_r"))
    write.execute("CREATE INDEX ON mp_lk (oid)")
    write.execute("ANALYZE mp_lk")


def relink(write: Any, view: str, *, dry: bool = False, where: str = "true") -> dict[str, Any]:
    """Set the rows' stored-link columns (``customers``, ``suppliers``, ``records``) to what
    the ontology's links say now (``business_comms._links_sql``, the build's own rule), for
    every row with a link of its type or a value held; only rows that differ are written.
    A table built or refreshed before its links were followed keeps none of them until
    this (measured 11-19: 57 of 160,150 sampled mails held the customers their stored links
    name; the rule gives 1,459)."""
    from operating.pg import business_comms as bc
    spec = bc.SPECS[view]
    t = f"{bc.bv.SCHEMA}.{view}"
    with write.transaction():
        _stage_links(write, view, where)
        change = ("FROM mp_r r LEFT JOIN mp_lk k ON k.oid = r.object_id WHERE t.object_ids[1] "
                  "= r.object_id AND (t.customers, t.suppliers, t.records) IS DISTINCT FROM "
                  "(coalesce(k.customers, '{}'), coalesce(k.suppliers, '{}'), "
                  "coalesce(k.records, '{}'))")
        if dry:   # count what would change; nothing written
            n = write.execute(f"SELECT count(*) FROM {t} t, " + change[len("FROM "):]
                              ).fetchone()[0]
            return {"would_relink_rows": n}
        n = write.execute(
            f"UPDATE {t} t SET customers = coalesce(k.customers, '{{}}'), suppliers = "
            f"coalesce(k.suppliers, '{{}}'), records = coalesce(k.records, '{{}}') "
            + change).rowcount
    return {"relinked_rows": n}


def redecide(write: Any, view: str, where: str) -> dict[str, Any]:
    """Decide again the party links of the rows ``where`` selects (the rows a changed
    judgement bears on): their stored links (``relink``), then the judged keys (``apply``),
    one transaction: readers see the old links or the new, never half."""
    from operating.pg import business_comms as bc
    t = f"{bc.bv.SCHEMA}.{view}"
    with write.transaction():
        out = relink(write, view, where=where)
        if view == "teams_messages":   # its own links, as ``redo``
            from operating.pg import teams_links
            out["teams_links"] = teams_links.apply(write, t, where)
        out.update(apply(write, view, t, where))
    out.pop("basis", None)
    return out


def redo(write: Any, view: str) -> dict[str, Any]:
    """Decide every row's party links again (``relink`` to the stored links, then ``apply``
    the rules) and keep the rule's stamp in the table's marks, so ``refresh_changed`` does
    not repeat it. One transaction: readers see the old links or the new, never half."""
    from operating.pg import business_comms as bc
    spec = bc.SPECS[view]
    t = f"{bc.bv.SCHEMA}.{view}"
    with write.transaction():
        out = relink(write, view)
        if view == "teams_messages":
            from operating.pg import teams_links
            out["teams_links"] = teams_links.apply(write, t)
        out.update(apply(write, view, t))
        write.execute(f"UPDATE {bc.bv.SCHEMA}.state SET notes = jsonb_set(jsonb_set(notes, "
                      "'{marks,links}', to_jsonb(%s::text)), '{marks,unjudged}', %s::jsonb) "
                      "WHERE view = %s", (bc.links_rule(spec), json.dumps(
                          out.get("unjudged", [])), view))
    return out


def redo_batched(write: Any, view: str, *, batch: int = 20000, min_free_gb: float | None = None,
                 path: str = "/data", log: Any = None, budget: Any = None) -> dict[str, Any]:
    """``redo`` for a hand run over the whole table: the decision is staged in temp tables
    (the stored links by the build's rule, the rule-inferred parties; nothing written), then
    the rows that differ are rewritten ``batch`` rows per short transaction, the free space on
    ``path`` read before each (below ``min_free_gb`` it stops, nothing stamped, and the run
    can be repeated: a row already at its target is skipped). The stamp is written last, so a
    refresh never repeats it. ``write`` must be on an autocommit connection (temp tables
    live across the batches). Before each batch it waits on the WAL budget
    (``wal_budget.Budget``: paused while the standby is too far behind; a rewrite of the
    emails table's changed rows is GBs of WAL)."""
    import shutil
    from operating.pg import wal_budget
    if budget is None:
        budget = wal_budget.Budget.for_conn(write, job=f"message_parties redo {view}")
    from operating import disk_budget
    from operating.pg import business_comms as bc
    if min_free_gb is None:   # the one disk floor
        min_free_gb = disk_budget.floor_gb()
    spec = bc.SPECS[view]
    t = f"{bc.bv.SCHEMA}.{view}"
    say = log or (lambda *_: None)
    with write.transaction():
        _stage_links(write, view)
    got, stats = infer(write, view, t)
    stats.pop("basis", None)
    write.execute("DROP TABLE IF EXISTS pg_temp.mp_add")
    write.execute("CREATE TEMP TABLE mp_add (oid text PRIMARY KEY, customers text[], "
                  "suppliers text[])")
    with write.cursor().copy("COPY mp_add (oid, customers, suppliers) FROM STDIN") as cp:
        for oid, ps in got.items():
            cp.write_row((oid, sorted(h for k, h in ps if k == "customer"),
                          sorted(h for k, h in ps if k == "supplier")))
    def merged(col: str) -> str:
        return (f"ARRAY(SELECT DISTINCT x FROM unnest(coalesce(k.{col}, '{{}}') || "
                f"coalesce(a.{col}, '{{}}')) x ORDER BY 1)")
    with write.transaction():
        write.execute("DROP TABLE IF EXISTS pg_temp.mp_todo")
        write.execute(
            f"CREATE TEMP TABLE mp_todo AS SELECT row_number() OVER (ORDER BY t.object_ids[1]) "
            f"AS n, t.object_ids[1] AS oid, {merged('customers')} AS customers, "
            f"{merged('suppliers')} AS suppliers, coalesce(k.records, '{{}}') AS records "
            f"FROM {t} t LEFT JOIN mp_lk k ON k.oid = t.object_ids[1] LEFT JOIN mp_add a ON "
            "a.oid = t.object_ids[1] WHERE (t.customers, t.suppliers, t.records) IS DISTINCT "
            f"FROM ({merged('customers')}, {merged('suppliers')}, coalesce(k.records, '{{}}')) "
            "AND (k.oid IS NOT NULL OR a.oid IS NOT NULL OR t.customers <> '{}' OR "
            "t.suppliers <> '{}' OR t.records <> '{}')")
        write.execute("CREATE INDEX ON mp_todo (n)")
        total = write.execute("SELECT count(*) FROM mp_todo").fetchone()[0]
    done, lo = 0, 1
    while lo <= total:
        budget.wait()   # between transactions: a paused run holds no lock
        free = shutil.disk_usage(path).free / 1e9
        if free < min_free_gb:
            say(f"stopped: {free:.1f} GB free < {min_free_gb}")
            return {"stopped_low_disk": True, "free_gb": round(free, 1), "rows_updated": done,
                    "rows_to_update": total, "stats": stats}
        with write.transaction():
            done += write.execute(
                f"UPDATE {t} t SET customers = d.customers, suppliers = d.suppliers, records = "
                "d.records FROM mp_todo d WHERE d.n >= %s AND d.n < %s AND t.object_ids[1] = "
                "d.oid", (lo, lo + batch)).rowcount
        lo += batch
        say(f"{min(lo - 1, total)}/{total} rows, {free:.1f} GB free")
    write.execute(f"UPDATE {bc.bv.SCHEMA}.state SET notes = jsonb_set(jsonb_set(notes, "
                  "'{marks,links}', to_jsonb(%s::text)), '{marks,unjudged}', %s::jsonb) "
                  "WHERE view = %s", (bc.links_rule(spec), json.dumps(stats["unjudged"]), view))
    return {"rows_updated": done, "rows_to_update": total, "stats": stats}


class _Write:
    """The minimum ``business_comms`` asks of a writer, over one psycopg connection."""

    def __init__(self, conn: Any):
        self._c = conn

    def execute(self, *a: Any, **k: Any) -> Any:
        return self._c.execute(*a, **k)

    def cursor(self) -> Any:
        return self._c.cursor()

    def transaction(self) -> Any:
        return self._c.transaction()


def main(argv: Sequence[str] | None = None) -> int:
    import argparse
    import psycopg
    ap = argparse.ArgumentParser(description=__doc__.split("\n")[0])
    ap.add_argument("mode", choices=("measure", "apply", "relink", "relink-dry", "redo", "derive"))
    ap.add_argument("--view", choices=("emails", "teams_messages"), required=True)
    ap.add_argument("--dsn", default="dbname=plx")
    ap.add_argument("--where", default="true", help="SQL over the table (default every row)")
    ap.add_argument("--batch", type=int, default=20000, help="rows per transaction (redo)")
    ap.add_argument("--min-free-gb", type=float, default=None,
                    help="redo stops below this (default: the disk budget's floor)")
    args = ap.parse_args(argv)
    if args.mode == "derive":
        # the derived links into the narrow table only (no update of the message table)
        from operating.pg import comm_links
        with psycopg.connect(args.dsn, autocommit=True) as conn:
            got, stats = infer(conn, args.view, f"biz.{args.view}")
            n = comm_links.write_links(conn, args.view, stats.pop("basis"))
            print(json.dumps({"view": args.view, "links_written": n,
                              "comm_links": stats["comm_links"]}))
        return 0
    if args.mode in ("relink", "relink-dry", "redo"):
        with psycopg.connect(args.dsn, autocommit=True) as conn:
            w = _Write(conn)
            if args.mode == "redo":
                # the views refresh's own lock: a hand run and a refresh never overlap
                from operating.pg import business_views as bv
                if not conn.execute("SELECT pg_try_advisory_lock(%s)",
                                    (bv.REFRESH_LOCK,)).fetchone()[0]:
                    print(json.dumps({"error": "refresh_running"}))
                    return 2
            out = (redo_batched(w, args.view, batch=args.batch, min_free_gb=args.min_free_gb,
                                log=lambda m: print(m, file=sys.stderr, flush=True))
                   if args.mode == "redo" else
                   relink(w, args.view, dry=args.mode == "relink-dry"))
            print(json.dumps(out, default=str))
        return 0
    with psycopg.connect(args.dsn, autocommit=False) as conn:
        table = f"biz.{args.view}"
        before = conn.execute(
            f"SELECT count(*) FILTER (WHERE customers <> '{{}}'), count(*) FILTER (WHERE "
            f"suppliers <> '{{}}'), count(*) FILTER (WHERE customers <> '{{}}' OR suppliers "
            f"<> '{{}}'), count(*) FROM {table}").fetchone()
        stats = apply(conn, args.view, table, args.where, write=args.mode == "apply")
        after = conn.execute(
            f"SELECT count(*) FILTER (WHERE customers <> '{{}}'), count(*) FILTER (WHERE "
            f"suppliers <> '{{}}'), count(*) FILTER (WHERE customers <> '{{}}' OR suppliers "
            f"<> '{{}}'), count(*) FROM {table}").fetchone()
        if args.mode == "apply":
            conn.commit()
        print(json.dumps({"view": args.view, "rows": before[3], "customers_before": before[0],
                          "suppliers_before": before[1], "either_before": before[2],
                          "customers_after": after[0], "suppliers_after": after[1],
                          "either_after": after[2], "stats": stats}, indent=1))
    return 0


if __name__ == "__main__":
    sys.exit(main())
