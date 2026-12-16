"""Which mail and Teams links to a customer or supplier are real: decided by the model from the
evidence, once per rule key, and kept (queue 7 "ontology links by model"; audit B finding 1).

``message_parties`` links a message to a party by two rules: a participant's mail DOMAIN that a
party's rows hold, and a party's NAME spelled in the message. Fixed filters (word lists, letter
counts, a sender-spread bound, the domain-spelling test) decided which domains and names may
link; a hand check found 11.8% of the domain links wrong and right abbreviations refused. Here
every key the rules can match is a candidate ``(kind, key, target)``:

* ``comm_domain``: a registrable domain held in a party row's mail or website fields (or a BC
  contact's address related to it), to that party; never one of our own domains (the staff
  table's: that is us, a fact, not a judgement);
* ``comm_name``: a party's normalised name, to that party;

only keys some message carries (a key no message carries links nothing and costs nothing). The
old filters' outcomes are FEATURES in the evidence the model reads (``signals``), never a
verdict. The model answers ``link`` / ``not_link`` / ``cannot_tell`` with its reason and the
evidence it used; a cheap model first (``PLX_LINK_MODEL``, default haiku), a stronger one
(``PLX_LINK_STRONG_MODEL``, default sonnet) only for what the first could not tell or answered
unusably. Every judgement is kept in ``biz.link_judgements`` (migration 0123) with its evidence:
a key whose identity facts (``basis_sha``: the party rows, the other holders of the key) did not
change is never sent again (decided once = $0). A rejected candidate is kept with the model's
reason; nothing is dropped.

* ``export`` (a Spark or the box against a standby: read-only): candidates with evidence,
  judged, one JSON line per judgement in a file (resumable; a key already in the file or
  already judged on the same basis is skipped; ``--seconds`` bounds a run and says what is left);
* ``apply`` (the box): the file's lines upserted into ``biz.link_judgements``;
* ``run`` (``plx-link-judge.timer``): ``export`` on the Ask's standby into the run's own file,
  ``apply`` of it on the primary, and ``<state>/link-judge/status.json`` (watched as an output);
  every standby read is keyed pages or one short statement, repeated when the standby's replay
  cancels it (``operating.standby_route``: 12-15 the export was cancelled three times running);
* ``status``: judgements by kind, verdict, status and model, the candidates not yet judged, and
  each run's measured cost (``total_cost_usd`` of each answered call, summed) in the
  export's output and ``<out>.runs``.

Messages shown to the model pass the comms door's reader-independent half (``ai_ok``, not
excluded, no excluded person's object); the evidence keeps their object ids, not their text.
"""
from __future__ import annotations

import argparse
import concurrent.futures as cf
import datetime as dt
import hashlib
import json
import logging
import os
import sys
import time
from collections import defaultdict
from decimal import Decimal
from pathlib import Path
from typing import Any, Callable, Iterable, Mapping, Optional, Sequence

from operating import standby_route as sr
from operating.pg import party_adjudication as pa

log = logging.getLogger(__name__)
FEATURE = "link_judge"
READ_VER = 3       # 2: a chain's accounts are linked (12-09: v1 left chain mail linked to none); 3: a vendor serving the chain is not the chain
TABLE = "biz.link_judgements"
KINDS = ("comm_domain", "comm_name")
VERDICTS = ("link", "not_link", "cannot_tell")
MODEL_ENV, STRONG_ENV = "PLX_LINK_MODEL", "PLX_LINK_STRONG_MODEL"
BATCH = 10      # candidates per model call (a model window: one candidate is ~300 tokens)
PARALLEL = 4
SHOWN = 8       # messages shown per candidate, newest first; the evidence says "shown of n"
# statement sizes on a standby (each well under its 30 s replay delay; every id and domain is
# read, in as many statements as it takes)
IDS_PER_READ = 2000
DOMAINS_PER_READ = 20
DOMAIN_RANGE_ROWS = 50000   # messages per domain-count statement (an index range; ~1-3 s cold)


# --------------------------------------------------------------------------- candidates
def _domains_of(party: Mapping[str, Any]) -> set[str]:
    from ontology import mentions
    from operating.pg.message_parties import _ADDR
    held = {m.group(1).lower() for m in _ADDR.finditer(party.get("email") or "")}
    site = mentions.website_domain(party.get("website"))
    if site:
        held.add(site)
    return {mentions.registrable_domain(d) for d in held if d}


def keys(parties: Sequence[Mapping[str, Any]], own: Iterable[str]
         ) -> tuple[dict[str, list[dict]], dict[str, list[dict]], list[str]]:
    """(domain -> holder rows, normalised name -> holder rows, staff names) from
    ``message_parties.load_parties``: every key a rule could match, unfiltered. Our own
    domains are left out (they are us)."""
    from ontology import mentions
    from ontology.identity_scoring import normalize_name
    own_regs = {mentions.registrable_domain(d.lower()) for d in own if d}
    by_domain: dict[str, list[dict]] = defaultdict(list)
    by_name: dict[str, list[dict]] = defaultdict(list)
    staff: list[str] = []
    for p in parties:
        if "people" in p:
            staff.extend(normalize_name(n) for n in p["people"] if n)
            continue
        for reg in _domains_of(p):
            if reg and reg not in own_regs:
                by_domain[reg].append(dict(p))
        name = normalize_name(p.get("name"))
        if name:
            by_name[name].append(dict(p))
    return dict(by_domain), dict(by_name), sorted(set(staff))


def _sheet(p: Mapping[str, Any], n: int) -> dict[str, Any]:
    """A holder row as the model sees it: ``n`` its number in the candidate."""
    return {"n": n, "kind": p["kind"], "handle": p["handle"], "name": p.get("name"),
            "email": p.get("email"), "website": p.get("website"),
            "has_business": bool(p.get("active", True))}


def _sha(obj: Any) -> str:
    return hashlib.sha256(json.dumps(obj, sort_keys=True, default=str).encode("utf-8")
                          ).hexdigest()[:24]


def _candidate(kind: str, key: str, holders: Sequence[Mapping[str, Any]],
               seen: Mapping[str, Any], signals: Mapping[str, Any],
               extra: Mapping[str, Any] | None = None) -> dict[str, Any]:
    """One candidate: the key and EVERY row holding it (numbered); its ``basis`` (the identity
    facts: the key, the rows, ``extra``) decides whether it must be judged again."""
    rows = [_sheet(h, i) for i, h in enumerate(sorted(holders, key=lambda h: h["handle"]), 1)]
    basis = {"key": key, "holders": rows, **(extra or {})}
    return {"kind": kind, "key": key, "basis": basis, "basis_sha": _sha(basis),
            "messages": dict(seen), "signals": dict(signals)}


def domain_candidates(by_domain: Mapping[str, list[dict]], seen: Mapping[str, Mapping[str, Any]],
                      own: Iterable[str]) -> list[dict[str, Any]]:
    """One candidate per domain some message carries, with every row holding it; ``seen``:
    domain -> {n, shown_ids} read from the messages."""
    from ontology import mentions, sender_parties as sp
    from ontology.identity_scoring import normalize_name
    own_labels = sorted({d.split(".")[0] for d in own if d})
    out = []
    for dom, holders in sorted(by_domain.items()):
        if dom not in seen:
            continue
        spells = sorted({h["handle"] for h in holders
                         if normalize_name(h.get("name"))
                         and sp.name_fits_domain(normalize_name(h.get("name")), dom)})
        out.append(_candidate("comm_domain", dom, holders, seen[dom], {
            "holders_whose_name_the_domain_spells": len(spells),
            "distinct_holder_names": len({normalize_name(h.get("name")) or h["handle"]
                                          for h in holders}),
            "shared_mail_provider": mentions.shared_mail_domain(dom),
            "own_domain_labels": own_labels}))
    return out


def name_candidates(by_name: Mapping[str, list[dict]], seen: Mapping[str, Mapping[str, Any]],
                    staff: Sequence[str], own: Iterable[str]) -> list[dict[str, Any]]:
    """One candidate per name some message spells, with every row holding it and the longer
    party names it starts (``Sunrise`` of ``Sunrise Foods``)."""
    from ontology import sender_parties as sp
    from operating.pg.message_parties import FUNCTION_WORDS
    own_labels = sorted({d.split(".")[0] for d in own if d})
    firsts: dict[str, set] = defaultdict(set)
    for n in by_name:
        firsts[n.split(" ")[0]].add(n)
    out = []
    for name, holders in sorted(by_name.items()):
        if name not in seen:
            continue
        words = name.split(" ")
        longer = sorted(n for n in firsts[words[0]] if n.startswith(name + " "))
        out.append(_candidate("comm_name", name, holders, seen[name], {
            "words": len(words),
            "common_words": sum(w in FUNCTION_WORDS or w in sp._GENERIC for w in words),
            "a_staff_name": name in staff, "own_domain_labels": own_labels},
            {"longer_party_names": longer}))
    return out


def _door(alias: str) -> str:
    from operating.pg import people_excluded as pe
    return (f"{alias}.ai_ok AND {alias}.excluded IS FALSE AND NOT EXISTS (SELECT 1 FROM "
            f"{pe.TABLE} x WHERE x.object_id = {alias}.object_ids[1])")


_MSG = ("SELECT t.object_ids[1] o, t.subject, t.sender, t.received_at at, NULL::text said "
        "FROM {mail} t WHERE t.object_ids[1] = ANY(%(ids)s) AND {door} UNION ALL "
        "SELECT t.object_ids[1], coalesce(t.subject, t.chat_topic), t.sender, t.created_at, "
        "t.said FROM {chat} t WHERE t.object_ids[1] = ANY(%(ids)s) AND {door}")


def _msg(alias: str = "t") -> str:
    """``_MSG`` reading the message tables with their comms columns opened
    (``comms.relation``: the tables themselves while the switch is off)."""
    from operating.crypto import comms
    return _MSG.format(door=_door(alias), mail=comms.relation("emails"),
                       chat=comms.relation("teams_messages"))


def _shown(conn: Any, oids: Sequence[str]) -> dict[str, dict[str, Any]]:
    """oid -> {subject, sender, at, said} of the messages (mail, Teams) that pass the door; a
    Teams message's own words whole (it has no subject to say what it is about)."""
    from operating.crypto import identity
    out: dict[str, dict[str, Any]] = {}
    if not oids:
        return out
    rows = []
    ids = list(oids)
    for i in range(0, len(ids), IDS_PER_READ):
        part = ids[i:i + IDS_PER_READ]
        rows += sr.survive(lambda: conn.execute(_msg(), {"ids": part}).fetchall(),
                           what="link judge: messages shown")
    senders = identity.plain_values([r[2] for r in rows], purpose=FEATURE)
    for (oid, subj, _s, at, said), sender in zip(rows, senders):
        out[oid] = {"subject": subj, "sender": sender, "at": str(at)[:10] if at else None}
        if said:
            out[oid]["said"] = said
    return out


def _texts(conn: Any) -> Iterable[tuple[str, str, Any]]:
    """(object id, text, when) of every mail (subject) and Teams message (subject, chat topic
    and its own words, quoted history left out: ``message_parties.own_text``)."""
    from operating.crypto import comms
    from operating.pg.message_parties import own_text
    # keyed pages (``standby_route.keyed_pages``): a whole-table read on the standby is
    # cancelled by its replay (12-15); every row is still read
    yield from sr.keyed_pages(
        conn, "SELECT t.object_ids[1] AS k, t.subject, t.received_at FROM "
        f"{comms.relation('emails')} t WHERE t.subject IS NOT NULL", "k",
        what="link judge: mail subjects")
    for oid, subj, topic, said, at in sr.keyed_pages(
            conn, "SELECT t.object_ids[1] AS k, t.subject, t.chat_topic, t.said, t.created_at FROM "
            f"{comms.relation('teams_messages')} t WHERE t.said IS NOT NULL OR t.subject IS "
            "NOT NULL OR t.chat_topic IS NOT NULL", "k", what="link judge: Teams texts"):
        parts = [p for p in (subj, topic, own_text(said) if said else None) if p]
        if parts:
            yield oid, "\n".join(parts), at


def _newest(conn: Any, oids: Sequence[str]) -> list[str]:
    """The newest ``SHOWN`` of ``oids`` that pass the door."""
    return [r[0] for r in sr.survive(lambda: conn.execute(
        f"SELECT o FROM ({_msg()}) m ORDER BY at DESC NULLS LAST "
        f"LIMIT {SHOWN}", {"ids": list(oids)}).fetchall(), what="link judge: newest shown")]


def seen_domains(conn: Any, domains: Iterable[str]) -> dict[str, dict[str, Any]]:
    """domain -> {n: messages carrying it, shown: object ids of the newest ``SHOWN`` that pass
    the door}; read from ``biz.emails.domains`` (full participant domains, matched by
    registrable domain)."""
    from ontology import mentions
    want = set(domains)
    full: dict[str, str] = {}
    counts: dict[str, int] = defaultdict(int)
    # every message's domains counted ON the standby, one key range at a time
    # (standby_route.key_ranges: a whole-table statement there is cancelled by its replay,
    # 12-15, and only each range's distinct domains and counts cross the wire); a wanted
    # domain's count is each occurrence, as the one SQL count was
    for after, upto in sr.key_ranges(conn, "SELECT t.object_ids[1] AS k FROM biz.emails t", "k",
                                     page_rows=DOMAIN_RANGE_ROWS, what="link judge: mail domains"):
        lo = "" if after is None else "t.object_ids[1] > %(after)s AND "
        for d, n in sr.survive(lambda: conn.execute(
                "SELECT d, count(*) FROM biz.emails t, unnest(t.domains) d WHERE "
                f"{lo}t.object_ids[1] <= %(upto)s GROUP BY 1", {"after": after, "upto": upto}
                ).fetchall(), what="link judge: mail domains"):
            if d not in full:
                reg = mentions.registrable_domain(str(d).lower())
                full[d] = reg if reg in want else ""
            if full[d]:
                counts[full[d]] += n
    full = {d: reg for d, reg in full.items() if reg}
    if not full:
        return {}
    shown: dict[str, list[str]] = defaultdict(list)
    held = sorted(full)
    for i in range(0, len(held), DOMAINS_PER_READ):
        part = held[i:i + DOMAINS_PER_READ]
        for d, oids in sr.survive(lambda: conn.execute(
                "SELECT d, (SELECT array_agg(o ORDER BY at DESC) FROM (SELECT t.object_ids[1] o, "
                "t.received_at at FROM biz.emails t WHERE t.domains @> ARRAY[d] AND "
                f"{_door('t')} ORDER BY t.received_at DESC NULLS LAST LIMIT {SHOWN}) s) "
                "FROM unnest(%(ds)s::text[]) d", {"ds": part}).fetchall(),
                what="link judge: newest mail per domain"):
            shown[full[d]].extend(oids or ())
    return {reg: {"n": counts[reg], "shown_ids": shown[reg][:SHOWN]} for reg in counts}


def seen_names(conn: Any, names: Iterable[str]) -> dict[str, dict[str, Any]]:
    """name -> {n, shown_ids}: the messages (mail subjects, Teams text) spelling it, by the
    same word-run match the serving rule uses (``message_parties.PartyIndex.names_in``); the
    shown ones are the newest that pass the door, picked from the newest ``4 * SHOWN`` per
    name (a heap: a name in a million subjects never sends a million ids back)."""
    import heapq
    from operating.pg import message_parties as mp
    index = mp.PartyIndex([])
    index.names = {n: () for n in names}
    index.max_len = max((len(n.split(" ")) for n in index.names), default=1)
    count: dict[str, int] = defaultdict(int)
    newest: dict[str, list] = defaultdict(list)
    floor = dt.datetime.min.replace(tzinfo=dt.timezone.utc)
    for oid, text, at in _texts(conn):
        for name in index.names_in(text):
            count[name] += 1
            item = (at or floor, oid)
            heap = newest[name]
            if len(heap) < 4 * SHOWN:
                heapq.heappush(heap, item)
            elif item > heap[0]:
                heapq.heapreplace(heap, item)
    return {n: {"n": c, "shown_ids": _newest(conn, [o for _, o in newest[n]])}
            for n, c in count.items()}


def candidates(conn: Any, kinds: Sequence[str] = KINDS) -> list[dict[str, Any]]:
    """Every candidate of ``kinds`` with its evidence (the messages' subjects attached for the
    model under ``messages.shown``; the stored evidence keeps only their ids)."""
    from operating.pg import message_parties as mp
    parties, own = sr.survive(lambda: mp.load_parties(conn), what="link judge: parties")
    by_domain, by_name, staff = keys(parties, own)
    out: list[dict[str, Any]] = []
    if "comm_domain" in kinds:
        out += domain_candidates(by_domain, seen_domains(conn, by_domain), own)
    if "comm_name" in kinds:
        out += name_candidates(by_name, seen_names(conn, by_name), staff, own)
    shown = _shown(conn, sorted({o for c in out for o in c["messages"]["shown_ids"]}))
    for c in out:
        c["messages"]["shown"] = [shown[o] for o in c["messages"]["shown_ids"] if o in shown]
    return out


# --------------------------------------------------------------------------- the model
def prompt_of(batch: Sequence[Mapping[str, Any]]) -> str:
    lines = [
        "A company links its mail and Teams messages to its customers and suppliers. Two rules "
        "propose links: DOMAIN (a sender or recipient address is on a domain that the listed "
        "customer/supplier rows hold in their email or website) and NAME (a name the listed "
        "rows carry, normalised, is spelled in a message subject or Teams text). For each "
        "candidate decide which of its holder rows the messages the rule would link really are "
        "with or about: verdict link with holders = the numbers of those rows (one, several "
        "that are one company, or all). A chain or group whose separate accounts (stores, "
        "clubs, locations) are the holder rows is that company too: its messages are with or "
        "about the chain, so link every holder row that is one of its accounts. A company "
        "that serves or sells to the chain or its accounts (a carrier or freight company, an "
        "expense, invoice or booking tool, a distributor, any other vendor) is not the chain, "
        "even when it appears in many of the chain's threads: judge from the evidence whom "
        "each sender represents (signature, address, what the mail is about), and link a "
        "holder only when the messages are with that holder itself as the party PLX deals "
        "with, not mass marketing or automated notices from a larger company that shares its "
        "name or domain. not_link when "
        "they are with or about none of them (an agent, a service, a mail provider, an "
        "ordinary word, a person, a place, another company), or cannot_tell "
        "when the evidence does not settle it. signals are facts computed by code, not "
        "verdicts. Reply with JSON only: [{\"n\": 1, \"verdict\": \"link\", \"holders\": "
        "[1], \"used\": [\"messages\"], \"reason\": \"<one line>\"}], one object per "
        "candidate, n as given; used lists only fields of that candidate (holders, "
        "longer_party_names, messages, signals).", ""]
    for i, c in enumerate(batch, 1):
        shown = c["messages"].get("shown") or []
        body = {"rule": "DOMAIN" if c["kind"] == "comm_domain" else "NAME", "key": c["key"],
                "holders": c["basis"]["holders"],
                "messages": {"carrying_it": c["messages"]["n"],
                             "shown": f"{len(shown)} of {c['messages']['n']}, newest first",
                             "examples": shown},
                "signals": c["signals"]}
        if "longer_party_names" in c["basis"]:
            body["longer_party_names"] = c["basis"]["longer_party_names"]
        lines.append(f"CANDIDATE {i}: " + json.dumps(body, default=str, ensure_ascii=False))
    return "\n".join(lines)


FIELDS = ("holders", "longer_party_names", "messages", "signals")


def reading_of(item: Mapping[str, Any], raw: Any) -> dict[str, Any]:
    """The judgement in a model's object for ``item`` (missing or bad shape: failed; a cited
    non-field, a link naming no holder or a number the candidate does not have: invalid)."""
    if not isinstance(raw, dict) or raw.get("verdict") not in VERDICTS:
        return {"verdict": "cannot_tell", "used": [], "holders": [], "status": "failed",
                "reason": "no usable verdict in the model's reply"}
    used = raw.get("used") if isinstance(raw.get("used"), list) else []
    reason = str(raw.get("reason") or "").strip()
    numbers = {h["n"] for h in item["basis"]["holders"]}
    picked = raw.get("holders") if isinstance(raw.get("holders"), list) else []
    why = ""
    if [u for u in used if u not in FIELDS]:
        why = f"cited {[u for u in used if u not in FIELDS]}, not evidence fields"
    elif not reason:
        why = "the model gave no reason"
    elif raw["verdict"] == "link" and (not picked or not set(picked) <= numbers):
        why = f"link naming holders {picked}, the candidate has {sorted(numbers)}"
    if why:
        return {"verdict": "cannot_tell", "used": [u for u in used if u in FIELDS],
                "holders": [], "status": "invalid", "reason": f"{why}: {reason}".rstrip(": ")}
    return {"verdict": raw["verdict"], "used": used, "status": "ok", "reason": reason,
            "holders": sorted(set(picked)) if raw["verdict"] == "link" else []}


def _settled(r: Mapping[str, Any]) -> bool:
    return r["status"] == "ok" and r["verdict"] != "cannot_tell"


def judge(items: Sequence[Mapping[str, Any]], reads: Sequence[tuple[str, Callable[..., Any]]],
          *, deadline: float | None = None
          ) -> tuple[list[dict[str, Any]], int]:
    """(one judgement per candidate judged, candidates left at the deadline). ``reads``: the
    models in order, ``(name, read)``; a candidate goes to the next only when the previous did
    not settle it. A withheld candidate is stored as such and never sent."""
    from operating.pg.party_adjudication import withheld
    now = dt.datetime.now(dt.timezone.utc).isoformat()
    out: dict[int, dict[str, Any]] = {}
    tried: dict[int, list[str]] = defaultdict(list)
    todo: list[int] = []
    for i, it in enumerate(items):
        why = withheld(*it["basis"]["holders"])
        if why:
            out[i] = {"verdict": "cannot_tell", "used": [], "holders": [], "status": "withheld",
                      "reason": f"not sent to a model: {why}"}
        else:
            todo.append(i)
    left = 0
    for model, read in reads:
        if not todo:
            break
        batches = [todo[k:k + BATCH] for k in range(0, len(todo), BATCH)]
        nxt: list[int] = []
        with cf.ThreadPoolExecutor(PARALLEL) as pool:
            futures = {}
            for b in batches:
                if deadline is not None and time.monotonic() > deadline:
                    # not final: an earlier model's unsure or unusable answer is never stored
                    # as a decision; the candidate is read again from the start next run
                    for i in b:
                        out.pop(i, None)
                        tried.pop(i, None)
                    left += len(b)
                    continue
                futures[pool.submit(read, [items[i] for i in b])] = b
            for fut in cf.as_completed(futures):
                b = futures[fut]
                got = fut.result()
                for j, i in enumerate(b):
                    r = reading_of(items[i], got[j] if got is not None and j < len(got) else None)
                    tried[i].append(model)
                    out[i] = {**r, "model": model}
                    if not _settled(r):
                        nxt.append(i)
        todo = sorted(nxt)
    rows = []
    for i, r in sorted(out.items()):
        it = items[i]
        ev = {"basis": it["basis"], "signals": it["signals"],
              "messages": {"n": it["messages"]["n"], "shown_ids": it["messages"]["shown_ids"]},
              "linked_holders": r["holders"]}
        for h in it["basis"]["holders"]:
            # one row per holder: the candidate's verdict as it bears on this row
            verdict = r["verdict"]
            if verdict == "link" and h["n"] not in r["holders"]:
                verdict = "not_link"
            rows.append({"kind": it["kind"], "key": it["key"], "target_kind": h["kind"],
                         "target": h["handle"], "basis_sha": it["basis_sha"], "evidence": ev,
                         "verdict": verdict, "reason": r["reason"], "used": r["used"],
                         "status": r["status"], "model": r.get("model", ""),
                         "tried": tried[i], "read_ver": READ_VER, "read_at": now})
    return rows, left


def _judged(conn: Any) -> set[tuple[str, str, str]]:
    """(kind, key, basis_sha) of the candidates decided now, a strong model's cannot_tell
    included (an unusable or withheld reply is read again; a database without the table, a
    standby before the migration: none)."""
    if sr.survive(lambda: conn.execute("SELECT to_regclass(%s) IS NULL", (TABLE,)).fetchone()[0],
                  what="link judge: table"):
        return set()
    return {tuple(r) for r in sr.survive(lambda: conn.execute(
        f"SELECT DISTINCT kind, key, basis_sha FROM {TABLE} WHERE status = 'ok' AND "
        f"read_ver = {READ_VER}").fetchall(), what="link judge: settled judgements")}


def due(cands: Sequence[Mapping[str, Any]], settled: set[tuple]) -> list[Mapping[str, Any]]:
    """The candidates to send: those with no settled judgement on their current basis (a
    settled key whose rows or other holders changed is judged again; nothing else is)."""
    return [c for c in cands if (c["kind"], c["key"], c["basis_sha"]) not in settled]


def export(dsn: str, out: Path, *, kinds: Sequence[str] = KINDS, seconds: float = 3000.0,
           limit: int | None = None, reads: Optional[Sequence[tuple[str, Callable]]] = None
           ) -> dict[str, Any]:
    """The candidates not yet settled on their current basis (in the table or the file),
    judged into ``out``; ``limit`` candidates at most (the rest is counted as left)."""
    import psycopg
    done: set[tuple] = set()
    if out.exists():
        for line in out.read_text(encoding="utf-8").splitlines():
            try:
                r = json.loads(line)
            except ValueError:
                continue
            if r.get("status") == "ok":   # the last model's cannot_tell is its decision
                done.add((r["kind"], r["key"], r["basis_sha"]))
    costs: list[float] = []
    if reads is None:
        reads = [(m, pa.claude_read(m, prompt=prompt_of, feature=FEATURE, costs=costs))
                 for m in (os.environ.get(MODEL_ENV, "haiku"),
                           os.environ.get(STRONG_ENV, "sonnet"))]
    # autocommit, read-only: each statement its own snapshot, so no transaction holds a
    # standby's replay back (12-15: the export was cancelled three times in a row)
    with psycopg.connect(dsn, autocommit=True) as conn:
        conn.execute("SET default_transaction_read_only = on")
        done |= _judged(conn)
        cands = candidates(conn, kinds)
    todo_all = due(cands, done)
    todo = todo_all[:limit] if limit else todo_all
    rows, left = judge(todo, reads, deadline=time.monotonic() + seconds)
    spent = sum((Decimal(str(c)) for c in costs), Decimal(0))
    judged = len({(r["kind"], r["key"]) for r in rows})
    per = (spent / judged) if judged else Decimal(0)
    with out.open("a", encoding="utf-8") as fh:
        for r in rows:
            fh.write(json.dumps(r, ensure_ascii=False, default=str) + "\n")
    with Path(str(out) + ".runs").open("a", encoding="utf-8") as fh:   # the measured cost
        fh.write(json.dumps({"at": dt.datetime.now(dt.timezone.utc).isoformat(),
                             "candidates": judged, "cost_usd": str(spent),
                             "answered_calls": len(costs)}) + "\n")
    count: dict[str, int] = defaultdict(int)
    for r in rows:
        count[f"{r['kind']}:{r['status']}:{r['verdict']}:{r['model']}"] += 1
    return {"candidates": len(cands), "already_settled": len(cands) - len(todo_all),
            "judged_now": judged, "rows_now": len(rows), "left": left + len(todo_all) - len(todo),
            "by_kind_status_verdict_model": dict(count), "cost_usd": str(spent),
            "cost_per_candidate_usd": str(per.quantize(Decimal("0.000001"))),
            "answered_calls": len(costs)}


def verdicts(conn: Any) -> dict[tuple[str, str, str, str], str]:
    """(kind, key, party kind, handle) -> verdict of every stored judgement (``message_parties``
    serves a key only where it is ``link``). A database without the table has none: every
    key is unjudged, links nothing and is reported (never a rule's guess)."""
    if conn.execute("SELECT to_regclass(%s) IS NULL", (TABLE,)).fetchone()[0]:
        log.warning("%s missing (migration 0123): no key is judged, none links", TABLE)
        return {}
    return {(k, key, tk, t): v for k, key, tk, t, v in conn.execute(
        f"SELECT kind, key, target_kind, target, verdict FROM {TABLE}")}


def _scope(conn: Any, view: str, keys: Sequence[tuple[str, str]]) -> str | None:
    """The SQL selecting the rows of ``view`` that carry one of ``keys`` (a superset: the
    words index for names, every full domain under a registrable one), None when none can."""
    from ontology import mentions
    doms = {k for kind, k in keys if kind == "comm_domain"}
    names = sorted({k for kind, k in keys if kind == "comm_name"})
    parts = []
    if doms and view == "emails":
        full = [d for (d,) in conn.execute(f"SELECT DISTINCT unnest(domains) FROM biz.{view}")
                if mentions.registrable_domain(str(d).lower()) in doms]
        if full:
            parts.append("t.domains && " + _lit(full))
    for n in names:
        parts.append(f"t.words @@ phraseto_tsquery('simple', {_lit(n)})")
    return " OR ".join(parts) or None


def _lit(v: Any) -> str:
    """A SQL literal (text or text[]) quoted by psycopg."""
    from psycopg import sql
    if isinstance(v, (list, tuple)):
        return "ARRAY[" + ", ".join(_lit(x) for x in v) + "]::text[]"
    return sql.Literal(str(v)).as_string(None)


def apply(conn: Any, path: Path, *, redecide: bool = True) -> dict[str, Any]:
    """Upsert the file's judgements (one statement; a line with a newer ``read_at`` wins),
    then decide again the links of the mail and Teams rows carrying a key whose served
    holders changed (``message_parties.redecide``), and clear those keys from the views'
    waiting marks."""
    rows = [json.loads(line) for line in path.read_text(encoding="utf-8").splitlines()
            if line.strip()]
    before = verdicts(conn)
    got = conn.execute(
        f"INSERT INTO {TABLE} (kind, key, target_kind, target, basis_sha, evidence, verdict, "
        "reason, used, model, tried, status, read_ver, read_at) SELECT DISTINCT ON "
        "(kind, key, target_kind, target) kind, key, target_kind, target, basis_sha, evidence, "
        "verdict, reason, used, model, tried, status, read_ver, read_at FROM "
        "jsonb_to_recordset(%s::jsonb) AS v(kind text, key text, target_kind text, target text, "
        "basis_sha text, evidence jsonb, verdict text, reason text, used text[], model text, "
        "tried text[], status text, read_ver int, read_at timestamptz) "
        "ORDER BY kind, key, target_kind, target, read_at DESC "
        "ON CONFLICT (kind, key, target_kind, target) DO UPDATE SET basis_sha = "
        "EXCLUDED.basis_sha, evidence = EXCLUDED.evidence, verdict = EXCLUDED.verdict, reason = "
        "EXCLUDED.reason, used = EXCLUDED.used, model = EXCLUDED.model, tried = EXCLUDED.tried, "
        "status = EXCLUDED.status, read_ver = EXCLUDED.read_ver, "
        f"read_at = EXCLUDED.read_at WHERE EXCLUDED.read_at >= {TABLE}.read_at",
        (json.dumps(rows, default=str),))
    out: dict[str, Any] = {"lines": len(rows), "stored": got.rowcount}
    after = verdicts(conn)
    moved = sorted({(k[0], k[1]) for k in set(before) | set(after)
                    if (before.get(k) == "link") != (after.get(k) == "link")})
    judged = {(r["kind"], r["key"]) for r in rows}
    out["keys_changed"] = len(moved)
    if not redecide:
        return out
    from operating.pg import message_parties as mp
    for view in ("emails", "teams_messages"):
        if conn.execute("SELECT to_regclass(%s) IS NULL", (f"biz.{view}",)).fetchone()[0]:
            continue
        where = _scope(conn, view, moved) if moved else None
        if where:
            out[view] = mp.redecide(conn, view, where)
        waiting = {"domain:" + k for kind, k in judged if kind == "comm_domain"} | {
            "name:" + k for kind, k in judged if kind == "comm_name"}
        conn.execute("UPDATE biz.state SET notes = jsonb_set(notes, '{marks,unjudged}', "
                     "coalesce((SELECT jsonb_agg(x) FROM jsonb_array_elements_text(notes #> "
                     "'{marks,unjudged}') x WHERE NOT x = ANY(%s)), '[]'::jsonb)) WHERE view = "
                     "%s AND notes #> '{marks,unjudged}' IS NOT NULL", (sorted(waiting), view))
    return out


def status(conn: Any) -> dict[str, Any]:
    """Judgements by kind / verdict / status / model, and the measured cost."""
    if conn.execute("SELECT to_regclass(%s) IS NULL", (TABLE,)).fetchone()[0]:
        return {"status": "not_run", "why": f"{TABLE} does not exist (migration 0123)"}
    rows = conn.execute(f"SELECT kind, verdict, status, model, count(DISTINCT key), count(*) "
                        f"FROM {TABLE} GROUP BY 1, 2, 3, 4 ORDER BY 1, 2, 3, 4").fetchall()
    return {"status": "ok", "judgements": [
        {"kind": k, "verdict": v, "status": s, "model": m, "keys": n, "rows": r}
        for k, v, s, m, n, r in rows]}


def alarm_checks(dsn: str | None) -> list[dict[str, Any]]:
    """Links the model has not decided are links nobody sees: ``links_unjudged`` (keys the
    mail and Teams refreshes found that no judgement covers yet: they link nothing until
    ``export`` + ``apply`` read them) and ``links_unsettled`` (stored judgements whose reply
    was unusable or withheld: their keys link nothing). Unknown without the table."""
    import psycopg
    from operating.ops_health import _check
    with psycopg.connect(dsn or "postgresql:///plx", connect_timeout=5) as conn:
        if conn.execute("SELECT to_regclass(%s) IS NULL", (TABLE,)).fetchone()[0]:
            why = f"{TABLE} missing (migration 0123 not applied)"
            return [_check("links_unjudged", None, 0, None, "keys", why),
                    _check("links_unsettled", None, 0, None, "keys", why)]
        waiting = conn.execute(
            "SELECT view, jsonb_array_length(notes #> '{marks,unjudged}') FROM biz.state WHERE "
            "view IN ('emails', 'teams_messages') AND jsonb_typeof(notes #> '{marks,unjudged}') "
            "= 'array'").fetchall()
        bad = conn.execute(f"SELECT status, count(DISTINCT (kind, key)) FROM {TABLE} WHERE "
                           "status <> 'ok' GROUP BY 1 ORDER BY 1").fetchall()
    n = sum(c for _, c in waiting)
    m = sum(c for _, c in bad)
    run = "python3 -m operating.pg.link_judge export --out F (a standby), then apply --file F"
    return [_check("links_unjudged", n, 0, n > 0, "keys",
                   ", ".join(f"{v} {c}" for v, c in waiting if c) + f"; judge them: {run}"),
            _check("links_unsettled", m, 0, m > 0, "keys",
                   ", ".join(f"{s} {c}" for s, c in bad) + f"; read again: {run}")]


def run(state: Path, *, standby: str | None, primary: str, seconds: float,
        now: dt.datetime | None = None) -> dict[str, Any]:
    """The scheduled pass (``plx-link-judge.timer``, 12-16: nothing ran export + apply, so
    ``links_unjudged`` cleared only by hand): ``export`` on the Ask's standby into this run's
    own file under ``<state>/link-judge``, then ``apply`` of that file on the primary, then
    ``<state>/link-judge/status.json`` (``at``, what was judged, stored and left; the
    ``link_judge`` row of deploy/ops/expected-outputs.json watches ``at``). No standby named is
    a failure (SystemExit), never an export read of the primary. A run's file is kept (what it
    applied, for an undo or a re-apply)."""
    if not standby:
        raise SystemExit("link judge: no standby named (PLX_ASK_STANDBY_DSN / "
                         "PLX_WARM_STANDBY_DSN); nothing was read")
    import psycopg
    now = now or dt.datetime.now(dt.timezone.utc)
    home = state / "link-judge"
    home.mkdir(mode=0o700, parents=True, exist_ok=True)
    out = home / f"run-{now.strftime('%Y%m%dT%H%M%SZ')}.jsonl"
    exported = export(standby, out, seconds=seconds)
    applied: dict[str, Any] = {"lines": 0}
    if out.exists() and out.stat().st_size:
        with psycopg.connect(primary) as conn:
            with conn.transaction():
                applied = apply(conn, out)
    result = {"at": dt.datetime.now(dt.timezone.utc).isoformat(), "file": out.name,
              "export": exported, "apply": applied}
    tmp = home / "status.json.tmp"
    tmp.write_text(json.dumps(result, default=str))
    os.chmod(tmp, 0o600)
    tmp.replace(home / "status.json")
    return result


def main(argv: Sequence[str] | None = None) -> int:
    ap = argparse.ArgumentParser(prog="link_judge", description=__doc__.split("\n")[0])
    sub = ap.add_subparsers(dest="cmd", required=True)
    e = sub.add_parser("export")
    e.add_argument("--out", required=True)
    e.add_argument("--kinds", default=",".join(KINDS))
    e.add_argument("--seconds", type=float, default=3000.0)
    e.add_argument("--limit", type=int)
    e.add_argument("--dsn")
    r = sub.add_parser("run", help="export on the Ask's standby, apply on the primary, status")
    r.add_argument("--state-dir", required=True)
    r.add_argument("--seconds", type=float, default=3000.0)
    r.add_argument("--dsn", help="the primary (apply); default the configured database")
    for name in ("apply", "status"):
        p = sub.add_parser(name)
        p.add_argument("--dsn")
        if name == "apply":
            p.add_argument("--file", required=True)
    args = ap.parse_args(argv)
    from operating.pg import config
    dsn = args.dsn or config.dsn()
    if args.cmd == "run":
        from operating import standby_route
        logging.basicConfig(level=logging.INFO, format="%(message)s")
        print(json.dumps(run(Path(args.state_dir), standby=standby_route.ask_standby_dsn(),
                             primary=dsn, seconds=args.seconds), default=str))
        return 0
    if args.cmd == "export":
        kinds = [k for k in args.kinds.split(",") if k]
        unknown = [k for k in kinds if k not in KINDS]
        if unknown:
            ap.error(f"unknown kinds {unknown}; known: {', '.join(KINDS)}")
        print(json.dumps(export(dsn, Path(args.out), kinds=kinds, seconds=args.seconds,
                                limit=args.limit)))
        return 0
    import psycopg
    with psycopg.connect(dsn) as conn:
        with conn.transaction():
            print(json.dumps(apply(conn, Path(args.file)) if args.cmd == "apply"
                             else status(conn), default=str))
    return 0


if __name__ == "__main__":
    sys.exit(main())
