"""The workspace backend's screen serving: suggestions, kept copies, access checks, refresh."""

from __future__ import annotations

import re
import threading
import time
from concurrent.futures import Future, TimeoutError as FutureTimeout
from pathlib import Path
from typing import Any, Callable, Iterable, Mapping, Optional, Sequence

from . import errors, models as m
from .auth import Reader
from .serving import (
    LAST_GOOD_SECONDS, READ_TIMEOUT_SECONDS, SNAPSHOT_RECENT_SECONDS, SNAPSHOT_REFRESH_KEPT
)
from operating.po_pilot import bc_pilot_object_sql
from .suggest import (
    ITEM_CHECK_SECONDS, party_codes, projection_suggest, SAME_RECORD_SECONDS, same_records,
    SameRecordMemo, SUGGEST_FUZZY, suggest_phrases, SUGGEST_ROWS, SUGGEST_TYPE_RANK, suggestions
)
from .page_parts import shown_objects

from .backend_common import UNSERVABLE_STATUSES, is_unservable_page

# the screens whose last good page is never served across a code version (a deploy): a
# record's page is the code's own rendering of its record (title, conflict wording, labels),
# so one read by other code is read again; Home and the lists keep serving theirs marked stale
# while they are read again (``page_store.KEPT_FORMAT``)
RENDERED_BY_CODE = frozenset({"page"})


def _screen_of(key: tuple) -> Optional[str]:
    """A ``_serving`` key's screen name (``(reader key, mode, (screen, ...))``)."""
    name = key[2] if len(key) > 2 else None
    return name[0] if isinstance(name, tuple) and name and isinstance(name[0], str) else None
from .backend_pages import (
    _kept_good_model, _portable_model, _ReadByOtherCode, exclusion_set_moved
)



def own_issued_kept(rows: list[tuple]) -> list[tuple]:
    """Suggestion ``rows`` (the object id at 1) without the PLX-issued sales documents the
    served store holds as supplier documents (``operating.pg.own_issued``), hidden from
    every reader as every visible-object read hides them."""
    from operating.pg.own_issued import hidden_ids
    hidden = hidden_ids()
    return [r for r in rows if r[1] not in hidden] if hidden else rows



def _under_set_now(held: tuple) -> Optional[tuple]:
    """``held`` as it may be served under the exclusion set this process holds now: kept
    under another version of it (``exclusion_set_moved``), it is served only once every
    record it shows is decided again for the reader (as a page read by other code:
    ``_ReadByOtherCode``); one whose records cannot all be named is a miss."""
    if isinstance(held, _ReadByOtherCode) or not exclusion_set_moved(held[2]):
        return held
    objects = shown_objects(held[1])
    if objects is None:
        return None
    return _ReadByOtherCode(held, objects)

class ServingMixin:
    """Serving screens: suggestions, kept copies, access checks and refresh."""

    # ---- suggest ----------------------------------------------------------------------

    def _reader_policy(self, reader: Reader) -> tuple[Any, Any]:
        """(gated actor, ``ReadPolicy``) of the reader now, from its own workspace on the
        read worker. Never cached here: the ``ScopeCache`` keys the scope on the
        policy's fingerprint and the exclusion, so a revoked grant changes the key at once."""
        def job(view: Any) -> tuple[Any, Any]:
            with view._request():
                return view.access.reader_policy()
        # a keystroke's search waits on this: on the access worker (the readers' policies
        # are decided there first), else ahead of the queued page reads, never behind them
        # (live 11-18: Records search answered "busy" behind a record page's section reads)
        from .serving import access_run
        return access_run(self, reader, job, timeout=10)

    def _scope(self, conn: Any, reader: Reader) -> Any:
        from operating.pg.permissions import reader_scope
        gated, policy = self._reader_policy(reader)
        return reader_scope(conn, policy, gated)

    def _pg_staff_suggest(self, reader: Reader, q: str, limit: int) -> list[m.Suggestion]:
        """Search real team members (``biz_person.staff``) strictly through this reader's
        Postgres door (enforcing people exclusion and all reader access rules). Returns
        at most ``limit`` matching staff suggestions; empty list if unavailable."""
        from urllib.parse import quote
        doors = getattr(self, "doors", None)
        text = " ".join(str(q or "").split())[:100]
        if doors is None or len(text) < 2:
            return []
        held = doors.get(reader)
        if held is None:
            return []
        door, dsn = held[0], held[1]
        from operating.ontology_tools_sql import Door, scoped_read
        from operating.page_reads import pool_for
        from operating.pg import business_views as bv, sql_views
        page_schema = sql_views.page_schema(bv.SCHEMA)
        plain_q = text.replace("%", "").replace("_", "")
        if len(plain_q) < 2:
            return []
        lo = plain_q.lower()

        def _read_staff(conn: Any) -> list[tuple]:
            return conn.execute(
                f"SELECT person_id, name, department, title, email FROM {page_schema}.staff "
                "WHERE name IS NOT NULL AND btrim(name) <> '' "
                "AND (lower(name) = %(lo)s OR lower(name) LIKE %(p)s OR lower(name) LIKE %(w)s "
                "     OR lower(coalesce(email, '')) LIKE %(p)s) "
                "ORDER BY (lower(name) = %(lo)s) DESC, "
                "         (lower(name) LIKE %(p)s) DESC, "
                "         (lower(name) LIKE %(w)s) DESC, "
                "         (department IS NOT NULL) DESC, "
                "         length(name), name "
                "LIMIT %(n)s",
                {"lo": lo, "p": lo + "%", "w": "% " + lo + "%", "n": max(1, min(limit, 8))},
            ).fetchall()

        try:
            with pool_for(dsn).connection() as pg:
                found = scoped_read(
                    pg, Door(door.grant), _read_staff, 1.5, person=True, as_role=True, lock_ms=100
                )
        except Exception:  # noqa: BLE001 - fail closed: fall back to team snapshot below
            found = []
        from . import page_sql
        out: list[m.Suggestion] = []
        seen_names: set[str] = set()
        staff_cands: list[tuple[int, int, int, str, str, Any, Any, Any]] = []
        for pid, name, dept, title, email in found or ():
            clean_name = str(name or "").strip()
            if not clean_name or page_sql._is_non_person_mailbox(clean_name, email):
                continue
            tier = page_sql._person_match_tier(clean_name, lo)
            is_int = 0 if page_sql._is_internal_staff(
                {"code": email, "context": dept or title or ""}, clean_name) else 1
            staff_cands.append((tier, is_int, len(clean_name), str(pid or clean_name), clean_name, dept, title, email))
        staff_cands.sort(key=lambda x: x[:3])
        for tier, _is_int, _ln, pid_key, clean_name, dept, title, email in staff_cands:
            base = page_sql._person_base_name(clean_name)
            if not base or base in seen_names:
                continue
            seen_names.add(base)
            parts = ["Person"]
            if isinstance(dept, str) and dept.strip():
                parts.append(dept.strip())
            elif isinstance(title, str) and title.strip():
                parts.append(title.strip())
            else:
                parts.append("Team")
            if isinstance(email, str) and email.strip():
                parts.append(email.strip())
            match = "exact" if tier == 0 else ("prefix" if tier <= 2 else "fuzzy")
            score = 1.0 if tier == 0 else (0.95 if tier <= 2 else 0.7)
            out.append(m.Suggestion(
                object_id=f"Person:staff:{pid_key}",
                type="Person",
                label=clean_name[:200],
                sublabel=" · ".join(parts)[:200],
                match=match,
                score=score,
                open_url=f"/team?person={quote(clean_name, safe='')}",
            ))
            if len(out) >= limit:
                break
        if not out and hasattr(self, "_team_file") and hasattr(self, "_team_scope"):
            # Fallback to the in-memory team snapshot strictly filtered through this reader's
            # ``_team_scope`` (enforcing team visibility, excluded people, and shared mailboxes).
            try:
                from . import team_accounts as ta_accounts, team_view as tv
                everyone, me, gone, _known = self._team_scope(reader)
                snap = tv.snapshot(self._team_file())
                people = (snap or {}).get("people") if isinstance(snap, Mapping) else None
                if isinstance(people, Mapping):
                    cands: list[tuple[int, int, int, str, str, str]] = []
                    for oid, row in people.items():
                        oid_lo = str(oid).lower()
                        if not isinstance(row, Mapping):
                            continue
                        if not everyone and oid_lo != me:
                            continue
                        if gone(oid_lo):
                            continue
                        if ta_accounts.is_shared(oid_lo, row, getattr(self, "state_dir", None)):
                            continue
                        clean_name = str(row.get("name") or "").strip()
                        if not clean_name:
                            continue
                        addrs = [str(a).strip() for a in (row.get("addresses") or ())
                                 if isinstance(a, str) and "@" in a and "#ext#@" not in a.lower()]
                        primary_email = next((a for a in addrs if not a.lower().endswith(".onmicrosoft.com")),
                                             addrs[0] if addrs else "")
                        if page_sql._is_non_person_mailbox(clean_name, primary_email):
                            continue
                        tier = page_sql._person_match_tier(clean_name, lo)
                        email_local = primary_email.lower().partition("@")[0]
                        if tier > 2 and not email_local.startswith(lo):
                            continue
                        is_int = 0 if page_sql._is_internal_staff({"code": primary_email}, clean_name) else 1
                        cands.append((tier, is_int, len(clean_name), oid_lo, clean_name, primary_email))
                    cands.sort(key=lambda x: x[:3])
                    for tier, _is_int, _ln, oid_lo, clean_name, primary_email in cands:
                        base = page_sql._person_base_name(clean_name)
                        if not base or base in seen_names:
                            continue
                        seen_names.add(base)
                        parts = ["Person", "Team"]
                        if primary_email:
                            parts.append(primary_email)
                        out.append(m.Suggestion(
                            object_id=f"Person:team:{oid_lo}",
                            type="Person",
                            label=clean_name[:200],
                            sublabel=" · ".join(parts)[:200],
                            match="exact" if tier == 0 else ("prefix" if tier <= 2 else "fuzzy"),
                            score=1.0 if tier == 0 else (0.95 if tier <= 2 else 0.7),
                            open_url=f"/team?person={quote(clean_name, safe='')}",
                        ))
                        if len(out) >= limit:
                            break
            except Exception:  # noqa: BLE001 - fail closed
                pass
        return out

    def _pg_suggest(self, reader: Reader, q: str, limit: int, *,
                    members: Optional[dict[str, list[str]]] = None,
                    exact_only: bool = False
                    ) -> Optional[list[m.Suggestion]]:
        """``search.entities`` through the reader's scope (before ranking); None when Postgres holds no entities yet.
        Uses a fast staged query (exact/code, then bounded prefix/word, then fuzzy only
        when needed) so generic words like ``PO`` or ``invoice`` never compute
        ``word_similarity`` over 100k+ rows, and excludes noisy individual Email/Teams
        message sender rows while merging real staff from ``biz_person.staff``."""
        pg_fn = getattr(self, "pg_read", None)
        pool = pg_fn() if callable(pg_fn) else self.pg()
        if pool is None:
            return None
        phrases = suggest_phrases(q)
        if not phrases:
            return []
        rows: list[tuple] = []
        try:
            with pool.connection() as conn:
                if conn.execute("SELECT NOT EXISTS (SELECT 1 FROM search.entities)"
                                ).fetchone()[0]:
                    return None
                scope = self._scope(conn, reader)
                if scope.empty:
                    return []
                conn.execute("SET pg_trgm.word_similarity_threshold = %s"
                             % float(SUGGEST_FUZZY))
                type_order = "CASE e.type " + " ".join(
                    f"WHEN '{kind}' THEN {rank}" for kind, rank in SUGGEST_TYPE_RANK.items()
                ) + " ELSE 9 END"
                from operating.chunking.entities import fold as _fold
                raw_words = q.strip().split()[-4:]
                raw_by_folded: dict[str, set[str]] = {}
                for start in range(len(raw_words)):
                    tail = " ".join(raw_words[start:])
                    folded_tail = _fold(tail)
                    if len(folded_tail) >= 2:
                        raw_by_folded.setdefault(folded_tail, set()).update(
                            (tail, tail.upper(), tail.lower()))
                # Exclude noisy individual email/Teams message rows indexed as type='person'
                # (179k rows whose sender name is "Po"/"Invoice"/"Vince", drowning out real
                # records and people). Real people come from Contacts + biz_person.staff.
                non_msg = (
                    " AND e.object_id IS NOT NULL"
                    " AND e.object_id NOT LIKE 'Email:%%'"
                    " AND e.object_id NOT LIKE 'TeamsChatMessage:%%'"
                    " AND e.object_id NOT LIKE 'TeamsChannelMessage:%%'"
                )
                scope_sql = scope.clause("e")
                iter_phrases = phrases[:1] if exact_only else phrases
                # High-priority business entity types that must never be starved out of
                # Stage 2 by hundreds of Product SKU variants (e.g. searching "Three Ships"
                # must always find the Customer before 300 "Three Ships ..." SKU items).
                priority_types = (
                    "customer", "supplier", "purchase_order", "sales_order",
                    "batch", "assembly_order", "lot", "sales_invoice", "supplier_invoice",
                )
                type_keywords = {
                    "batch": ("batch",),
                    "batches": ("batch",),
                    "lot": ("lot", "batch"),
                    "lots": ("lot", "batch"),
                    "assembly": ("assembly_order",),
                    "invoice": ("sales_invoice",),
                    "invoices": ("sales_invoice",),
                }
                if not exact_only:
                    from operating.chunking.entities import fold as _fold_kw
                    folded_q = _fold_kw(q)
                    kw_parts = folded_q.split()
                    if kw_parts and kw_parts[0] in type_keywords:
                        wanted_types = list(type_keywords[kw_parts[0]])
                        rest_kw = " ".join(kw_parts[1:]).strip()
                        if not rest_kw:
                            kw_found = conn.execute(
                                "SELECT e.object_id, e.type, e.name, e.alias, e.audience_key, "
                                "false AS exact, false AS code, true AS prefix, false AS word, "
                                "0.95::float8 AS s "
                                "FROM ("
                                "  SELECT e.object_id, e.type, e.name, e.alias, e.audience_key "
                                "  FROM search.entities e WHERE " + scope_sql + non_msg +
                                "  AND e.type = ANY(%(types)s::text[]) "
                                "  AND e.name ~ '[A-Za-z0-9]{2}' "
                                "  LIMIT 200"
                                ") e "
                                "ORDER BY " + type_order + ", e.name DESC LIMIT %(n)s",
                                scope.params(types=wanted_types, n=SUGGEST_ROWS),
                            ).fetchall()
                            rows += [(max(1, len(kw_parts)), *row) for row in kw_found]
                            if len(kw_found) >= limit:
                                iter_phrases = []
                        elif len(rest_kw) >= 2:
                            sub_pat = "%" + rest_kw.replace("%", "").replace("_", "") + "%"
                            kw_found = conn.execute(
                                "SELECT e.object_id, e.type, e.name, e.alias, e.audience_key, "
                                "(e.normalized = %(rest)s) AS exact, false AS code, "
                                "true AS prefix, true AS word, 0.96::float8 AS s "
                                "FROM search.entities e WHERE " + scope_sql + non_msg +
                                " AND e.type = ANY(%(types)s::text[]) "
                                " AND e.normalized LIKE %(sub)s "
                                "ORDER BY (e.normalized = %(rest)s) DESC, "
                                + type_order + ", e.name DESC LIMIT %(n)s",
                                scope.params(types=wanted_types, rest=rest_kw, sub=sub_pat,
                                             n=SUGGEST_ROWS),
                            ).fetchall()
                            rows += [(len(kw_parts), *row) for row in kw_found]
                for words, needle in iter_phrases:
                    plain_needle = needle.replace("%", "").replace("_", "")
                    po_alts: set[str] = set()
                    m_po = re.fullmatch(r"(?:(?:purchase\s*order|po)\s*[:#\-\s]*)?(\d{2,}[a-z0-9-]*)", needle, re.I)
                    if m_po:
                        bare_po = m_po.group(1).upper()
                        po_alts.update((bare_po, f"PO{bare_po}", f"PO-{bare_po}", f"PO {bare_po}",
                                        bare_po.lower(), f"po{bare_po.lower()}", f"po-{bare_po.lower()}"))
                    codes = sorted({needle, needle.upper(),
                                    *raw_by_folded.get(needle, ()), *po_alts})
                    raw_lowers = sorted({c.lower() for c in codes})
                    p_pat = plain_needle + "%"
                    w_pat = "% " + plain_needle + "%"
                    # Stage 1: exact name or code match (fast GIN/btree lookup)
                    exact_found = conn.execute(
                        "SELECT e.object_id, e.type, e.name, e.alias, e.audience_key, "
                        "(e.normalized = %(q)s OR lower(e.name) = ANY(%(raw_lowers)s::text[])) AS exact, "
                        "(e.alias && %(codes)s::text[]) AS code, "
                        "e.normalized LIKE %(p)s AS prefix, "
                        "e.normalized LIKE %(w)s AS word, "
                        "1.0::float8 AS s "
                        "FROM search.entities e WHERE " + scope_sql + non_msg +
                        " AND (e.normalized = %(q)s OR e.alias && %(codes)s::text[]) "
                        "ORDER BY " + type_order + ", " + bc_pilot_object_sql("e.object_id") +
                        ", length(e.name), e.name LIMIT %(n)s",
                        scope.params(q=needle, p=p_pat, w=w_pat, codes=codes,
                                     raw_lowers=raw_lowers, n=SUGGEST_ROWS)).fetchall()
                    if exact_only:
                        rows += [(words, *row) for row in exact_found]
                        break
                    # Stage 2a: priority-type prefix/word match (Customers, Suppliers, Orders,
                    # Batches, Invoices) queried independently so 300+ Product SKUs never
                    # crowd out a Customer like "Three Ships" before LIMIT 300.
                    # For numeric/code prefixes (e.g. "OR1000"), order inner candidates newest/
                    # highest-numbered first so recent open orders aren't crowded out by old ones.
                    has_digits = any(ch.isdigit() for ch in plain_needle)
                    pri_inner_order = (
                        " ORDER BY length(e.normalized) DESC, e.normalized DESC"
                        if has_digits else ""
                    )
                    pri_outer_name_order = (
                        "length(e.name) DESC, e.name DESC"
                        if has_digits else "length(e.name), e.name"
                    )
                    pri_found = conn.execute(
                        "SELECT e.object_id, e.type, e.name, e.alias, e.audience_key, "
                        "(e.normalized = %(q)s OR lower(e.name) = ANY(%(raw_lowers)s::text[])) AS exact, "
                        "(e.alias && %(codes)s::text[]) AS code, "
                        "e.normalized LIKE %(p)s AS prefix, "
                        "e.normalized LIKE %(w)s AS word, "
                        "0.92::float8 AS s "
                        "FROM ("
                        "  SELECT e.object_id, e.type, e.name, e.alias, e.audience_key, e.normalized "
                        "  FROM search.entities e WHERE " + scope_sql + non_msg +
                        "  AND e.type = ANY(%(ptypes)s::text[]) "
                        "  AND (e.normalized LIKE %(p)s OR e.normalized LIKE %(w)s)"
                        + pri_inner_order +
                        "  LIMIT 150"
                        ") e "
                        "ORDER BY " + type_order + ", (e.normalized LIKE %(p)s) DESC, "
                        + bc_pilot_object_sql("e.object_id") +
                        ", " + pri_outer_name_order + " LIMIT %(n)s",
                        scope.params(q=needle, p=p_pat, w=w_pat, codes=codes,
                                     raw_lowers=raw_lowers, ptypes=list(priority_types),
                                     n=SUGGEST_ROWS)).fetchall()
                    # Stage 2b: bounded prefix / word match across all types (never scans/sorts 140k rows)
                    pre_found = conn.execute(
                        "SELECT e.object_id, e.type, e.name, e.alias, e.audience_key, "
                        "(e.normalized = %(q)s OR lower(e.name) = ANY(%(raw_lowers)s::text[])) AS exact, "
                        "(e.alias && %(codes)s::text[]) AS code, "
                        "e.normalized LIKE %(p)s AS prefix, "
                        "e.normalized LIKE %(w)s AS word, "
                        "0.9::float8 AS s "
                        "FROM ("
                        "  SELECT e.object_id, e.type, e.name, e.alias, e.audience_key, e.normalized "
                        "  FROM search.entities e WHERE " + scope_sql + non_msg +
                        "  AND (e.normalized LIKE %(p)s OR e.normalized LIKE %(w)s) "
                        "  LIMIT 300"
                        ") e "
                        "ORDER BY (e.normalized LIKE %(p)s) DESC, "
                        + type_order + ", " + bc_pilot_object_sql("e.object_id") +
                        ", length(e.name), e.name LIMIT %(n)s",
                        scope.params(q=needle, p=p_pat, w=w_pat, codes=codes,
                                     raw_lowers=raw_lowers, n=SUGGEST_ROWS)).fetchall()
                    found = list(exact_found) + list(pri_found) + list(pre_found)
                    # Stage 3: fuzzy typo fallback ONLY when exact+prefix+word returned < limit
                    fuzzy = len(needle) >= 4 and words <= 2
                    if fuzzy and len({r[0] for r in found}) < limit:
                        fuzzy_found = conn.execute(
                            "SELECT e.object_id, e.type, e.name, e.alias, e.audience_key, "
                            "false AS exact, false AS code, false AS prefix, false AS word, "
                            "word_similarity(%(q)s, e.normalized) AS s "
                            "FROM ("
                            "  SELECT e.object_id, e.type, e.name, e.alias, e.audience_key, e.normalized "
                            "  FROM search.entities e WHERE " + scope_sql + non_msg +
                            "  AND %(q)s <%% e.normalized LIMIT 200"
                            ") e "
                            "ORDER BY " + type_order + ", s DESC, length(e.name), e.name LIMIT %(n)s",
                            scope.params(q=needle, n=SUGGEST_ROWS)).fetchall()
                        found.extend(fuzzy_found)
                    rows += [(words, *row) for row in found]
                    strong = {r[1] for r in rows if any(r[6:10])}
                    if len(strong) >= SUGGEST_ROWS:
                        break   # enough whole-phrase matches: shorter phrases rank below
                # an order's supplier or customer by name, its code beside it: the party
                # entities that carry the orders' party codes, within the same scope
                codes = sorted({code for r in rows for code in party_codes(r[4])})[:40]
                from operating.query_understanding import item_families
                gated_families = sorted(item_families())
                parties: dict[str, str] = {}
                if codes:
                    for name, alias in conn.execute(
                            "SELECT e.name, e.alias FROM search.entities e WHERE "
                            + scope_sql + " AND e.type IN ('supplier', 'customer') "
                            "AND split_part(e.audience_key, ':', 1) <> ALL(%(gated)s::text[]) "
                            "AND e.alias && %(codes)s::text[] ORDER BY e.name",
                            scope.params(codes=codes, gated=gated_families)).fetchall():
                        for code in set(alias or ()) & set(codes):
                            parties.setdefault(code, str(name))
        except (TimeoutError, LookupError):
            raise
        except Exception:  # noqa: BLE001 - Postgres down: the projection answers
            return None
        rows = self._item_checked_suggestions(reader, own_issued_kept(rows))
        # Guard match="exact" for numbered documents/orders: a cross-field/secondary alias hit
        # (e.g. PO-4673 referencing PO4648 in its aliases) must NEVER be labeled match="exact".
        from .suggest import primary_id_matches
        checked_rows: list[tuple] = []
        for r in rows:
            if len(r) == 10:
                words_r, oid_r, kind_r, name_r, alias_r, exact_r, code_r, prefix_r, word_r, sim_r = r
                if (exact_r or code_r) and not primary_id_matches(str(kind_r), str(name_r or ""), q):
                    if exact_only:
                        continue
                    exact_r = False
                    code_r = False
                    sim_r = min(float(sim_r or 0.0), 0.5)
                checked_rows.append((words_r, oid_r, kind_r, name_r, alias_r,
                                     exact_r, code_r, prefix_r, word_r, sim_r))
            else:
                checked_rows.append(r)
        rows = checked_rows
        order_meta: dict[str, dict[str, str]] = {}
        order_oids = [
            str(r[1]) for r in rows
            if len(r) >= 3 and r[2] in ("purchase_order", "sales_order") and isinstance(r[1], str)
        ]
        if order_oids:
            try:
                from operating.pg import business_views as _bv
                with pool.connection() as conn:
                    for otype, view_name, party_col in (
                        ("PurchaseOrder:", "purchase_orders", "supplier"),
                        ("SalesOrder:", "sales_orders", "customer"),
                    ):
                        subset = [oid for oid in dict.fromkeys(order_oids) if oid.startswith(otype)]
                        if not subset:
                            continue
                        got_meta = conn.execute(
                            f"SELECT u.oid, v.status, v.{party_col}, v.order_date "
                            f"FROM unnest(%s::text[]) AS u(oid) "
                            f"JOIN {_bv.SCHEMA}.lineage l ON l.view = %s AND l.object_ids @> ARRAY[u.oid]::text[] "
                            f"JOIN {_bv.SCHEMA}.{view_name} v ON v.handle = l.handle",
                            (subset, view_name),
                        ).fetchall()
                        for meta_row in got_meta:
                            oid = meta_row[0] if len(meta_row) >= 1 else None
                            st = meta_row[1] if len(meta_row) >= 2 else None
                            pty = meta_row[2] if len(meta_row) >= 3 else None
                            odate = meta_row[3] if len(meta_row) >= 4 else None
                            if oid and oid not in order_meta:
                                order_meta[str(oid)] = {
                                    "status": str(st or "").strip(),
                                    "party": str(pty or "").strip(),
                                    "order_date": str(odate or "").strip(),
                                }
            except Exception:  # noqa: BLE001 - optional display enrichment only
                order_meta = {}
        out = suggestions(rows, limit, members=members, parties=parties,
                          order_meta=order_meta,
                          same_record=lambda ids: self._same_record_pairs(reader, ids))
        # Merge real staff hits from biz_person.staff (strictly door-scoped & exclusion-checked)
        # ahead of ambiguous customer_po/fuzzy rows so searching e.g. "Vince" shows Vince Alton.
        staff = self._pg_staff_suggest(reader, q, min(3, limit))
        if staff:
            existing_ids = {s.object_id for s in out}
            existing_labels = {(s.type.lower(), s.label.lower()) for s in out}
            fresh_staff = [s for s in staff if s.object_id not in existing_ids
                           and (s.type.lower(), s.label.lower()) not in existing_labels]
            if fresh_staff:
                # Place exact/prefix staff hits before customer_po/fuzzy hits, after exact non-customer_po hits
                exact_records = [s for s in out if s.match == "exact" and s.type != "CustomerPurchaseOrder"]
                rest = [s for s in out if not (s.match == "exact" and s.type != "CustomerPurchaseOrder")]
                out = (exact_records + fresh_staff + rest)[:limit]
        return out

    def _item_checked_suggestions(self, reader: Reader, rows: list[tuple]) -> list[tuple]:
        """``rows`` (``_pg_suggest``'s, the audience key at 5) without it, each row of an
        item-gated source (a mail or Teams participant, a file or chat name) kept only
        when this reader's read opens its record (``visible_objects``: the item permission
        a unit grant does not decide); an unreadable decision keeps none of them."""
        from operating.call_limits import SQL_GRACE
        from operating.query_understanding import item_gated
        gated = sorted({r[1] for r in rows if item_gated(r[5])})
        opens: frozenset[str] = frozenset()
        if gated:
            def job(view: Any) -> frozenset[str]:
                with view._request():
                    seen = view.access.visible_objects(gated)
                return frozenset(seen) if isinstance(seen, (set, frozenset)) else frozenset()
            # a keystroke waits for the item check as long as for the same-record walk
            # (ITEM_CHECK_SECONDS), never a full read: undecided, the gated rows are hidden
            future = self.reads.submit(
                reader, job, priority=-1,
                deadline=time.monotonic() + ITEM_CHECK_SECONDS + SQL_GRACE)
            try:
                got = future.result(timeout=ITEM_CHECK_SECONDS)
                opens = got if isinstance(got, frozenset) else frozenset()
            except Exception:  # noqa: BLE001 - undecided or failed: no item-gated suggestion
                future.cancel()
                opens = frozenset()
        return [(*r[:5], *r[6:]) for r in rows if not item_gated(r[5]) or r[1] in opens]

    def _same_record_pairs(self, reader: Reader, ids: Sequence[str]) -> set[frozenset[str]]:
        """The suggestion copies this reader reads as one record: the kept walks at once;
        records not walked yet are walked on a read worker, waited for at most
        ``SAME_RECORD_SECONDS`` and kept as each is read, so the next keystroke has them
        (until then their copies stay apart)."""
        memo = self.__dict__.setdefault("_same_record_memo", SameRecordMemo())
        if not memo.missing(reader.key, ids):
            return memo.pairs(reader.key, ids)
        future = self.reads.submit(reader, lambda view: same_records(
            view, ids, memo=memo, reader=reader.key), priority=-1)
        try:
            return future.result(timeout=SAME_RECORD_SECONDS)
        except FutureTimeout:
            return memo.pairs(reader.key, ids)

    SUGGEST_KEPT_SECONDS = 20.0
    SUGGEST_KEPT_MOST = 256

    def suggest(self, reader: Reader, q: str, limit: int, *, person: bool = False
                ) -> m.SuggestResponse:
        """``_suggest`` kept briefly per (reader, query, limit) for the person's own search
        box: a repeat (the same word again, a back and forth, a Refresh) is answered from the
        copy while the reader's access state (``_access_now``: policy fingerprint,
        unrestricted, people exclusion, document markings) and the served inputs are exactly
        those it was read under, confirmed before and after that read. Only a business-table
        answer is kept (its rows are decided by the policy alone); a record-search answer
        holds item-level (mail, Teams, file) rows whose permissions are in no state, and a
        viewing-as session reads and keeps nothing. Never kept when the access state
        could not be read."""
        session = getattr(reader, "session", None)
        if not person or reader is None or getattr(session, "view_as", False) \
                or not callable(getattr(self, "_access_now", None)):
            return self._suggest(reader, q, limit, person=person)
        started = time.perf_counter()
        key = (reader.key, getattr(reader, "mode", None), q, limit)
        before = self._suggest_access(reader)
        inputs = self.inputs_stamp()
        now = time.monotonic()
        with self._lock:
            kept = self.__dict__.setdefault("_suggest_kept", {})
            hit = kept.get(key)
        if hit is not None and before is not None and inputs is not None \
                and now - hit[0] < self.SUGGEST_KEPT_SECONDS and hit[1] == before \
                and hit[2] == inputs:
            return hit[3].model_copy(update={
                "took_ms": int((time.perf_counter() - started) * 1000)})
        out = self._suggest(reader, q, limit, person=True)
        if before is not None and inputs is not None and out.source == "business" \
                and self._suggest_access(reader) == before and self.inputs_stamp() == inputs:
            with self._lock:
                kept = self.__dict__.setdefault("_suggest_kept", {})
                kept[key] = (now, before, inputs, out)
                if len(kept) > self.SUGGEST_KEPT_MOST:
                    for k in sorted(kept, key=lambda k: kept[k][0])[:len(kept) // 4]:
                        kept.pop(k, None)
        return out

    def _suggest_access(self, reader: Reader) -> Optional[tuple]:
        """``_access_now`` with the PLX-issued documents' digest (a search answer's rows are
        not named one by one: a new PLX-issued document reads it again); None: unreadable."""
        from .backend_pages import own_issued_stamp
        state, own = self._access_now(reader), own_issued_stamp()
        return None if state is None or own is None else (state, own)

    def _suggest(self, reader: Reader, q: str, limit: int, *, person: bool = False
                 ) -> m.SuggestResponse:
        """``person``: the person's own search box (``/api/suggest``), whose answer only
        that person reads. Only then the business-table search (``page_sql.search``, the
        person-only views: Freightcom rows a person may see). Every other caller (an
        instruction or a form a model works on) reads the record search below, so nothing
        a person-only view holds reaches a model through a lookup."""
        started = time.perf_counter()
        from . import page_sql
        if person and page_sql.on():
            # the one search box over the business tables, through the reader's door; an
            # unreadable door falls back to the record search below (never "no match")
            try:
                found = page_sql.search(self, reader, q, limit)
            except page_sql.PageDoorUnavailable as exc:
                if exc.code in ("timeout", "busy"):
                    # the door ran out of time or connections: said so, never the record
                    # search run after it (that one waited up to 60 s: a no-match took 30 s)
                    raise errors.UserFacing("search_busy", "The search is taking too long. "
                                            "Try again in a moment.", 503) from None
                found = None
            if found is not None:
                return m.SuggestResponse(query=q, suggestions=found, source="business",
                                         took_ms=int((time.perf_counter() - started) * 1000))
        found = self._pg_suggest(reader, q, limit)
        source = "search_entities"
        if found is None:
            source = "projection"
            found = self.reads.run(reader, lambda view: projection_suggest(view, q, limit),
                                   timeout=READ_TIMEOUT_SECONDS)
        return m.SuggestResponse(query=q, suggestions=found, source=source,
                                 took_ms=int((time.perf_counter() - started) * 1000))

    def biz_page(self, reader: Reader, kind: str, handle: str = "", chain: str = "",
                 record: str = "") -> m.BizPage:
        """An account or record page through the reader's door, read on every request
        (``served.biz_page``: one door read, no kept copy)."""
        from . import served
        return served.biz_page(self, reader, kind, handle=handle, chain=chain, record=record)

    def records_views(self, reader: Reader) -> list[m.RecordView]:
        """Every list Records offers (``page_sql.record_views``; the views' metadata, no
        read)."""
        from . import page_sql
        return page_sql.record_views()

    def records_list(self, reader: Reader, view: str, filters: Optional[Mapping[str, str]] = None,
                     q: str = "", sort: str = "", direction: str = "", offset: int = 0,
                     limit: int = 25, facets: bool = True) -> m.RecordList:
        """A Records list (``page_sql.record_list``) through the reader's door, kept per
        reader and filter as every screen is."""
        from . import page_sql
        if not page_sql.on("batch"):
            raise errors.UserFacing("pages_off", "These lists aren't switched on on this "
                                    "server yet.", 404)
        chosen = {k: v for k, v in (filters or {}).items() if v}

        def read() -> m.RecordList:
            try:
                return page_sql.record_list(self, reader, view, filters=chosen, q=q, sort=sort,
                                            direction=direction, offset=offset, limit=limit,
                                            with_filters=facets)
            except page_sql.NotFound:
                raise errors.UserFacing("not_found", "No such list.", 404) from None
            except page_sql.PageDoorUnavailable as exc:
                why = ("took too long" if exc.code == "timeout" else
                       "is busy" if exc.code == "busy" else "couldn't be read")
                raise errors.UserFacing("page_unavailable", f"The list {why}; try again in a "
                                        "minute.", 503) from None
        if getattr(self, "doors", None) is not None:
            # The reader's door is already decided ahead and scoped_read re-checks the door
            # stamp and people exclusion inside Postgres: run directly without stalling on
            # _serving's worker access checks (Data -> Customers / Orders / Suppliers).
            return read()
        return self._serving(reader, ("records_list", view, tuple(sorted(chosen.items())), q,
                                      sort, direction, offset, limit, facets),
                             read, self._screen_inputs())

    def test_named(self) -> frozenset[str]:
        """The deployment's named test records (``operator_api.test_records``)."""
        from .test_records import listed
        return listed(self.data_dir)

    def _pg_load_stamp(self) -> Any:
        """Over Postgres: the load state rows' count and newest write, plus the business
        views' newest ``built_at`` when ``biz.state`` exists (a midnight-rollover rebuild
        moves ``biz.state`` even when ``ontology.load_state`` did not move). None without
        one; an unreadable one raises."""
        pool = self.pg() if self.pg_dsn else None
        if pool is None:
            return None
        from operating.pg import business_views as bv
        from operating.pg import business_views_reads
        from .page_views import ViewMarks, view_marks
        with pool.connection() as conn, business_views_reads.unseen():
            row = conn.execute("SELECT count(*), max(updated_at) FROM ontology.load_state"
                               ).fetchone()
            marks = ViewMarks()
            if conn.execute("SELECT to_regclass(%s)", (f"{bv.SCHEMA}.state",)).fetchone()[0]:
                # per view, when its rows last changed (``page_views``): a page is stale only
                # once a view it read changed (12-16: one view or another rebuilt every 1-4
                # minutes, and every kept page of every reader went stale each time)
                marks = view_marks(conn, bv.SCHEMA)
        return (int(row[0]), str(row[1]), marks)

    def _inputs_of(self, reader: Reader, inputs_of: Optional[Callable[[], Any]] = None,
                   screen: Any = None) -> Any:
        """``inputs_stamp`` with the count of the reader's own writes (``reader_wrote``:
        every one, and those that name ``screen``) and the screen's own inputs
        (``inputs_of``); None without a stamp or when the screen's own cannot be read
        (nothing is current then)."""
        stamp = self.inputs_stamp()
        if stamp is None:
            return None
        own = None
        if inputs_of is not None:
            try:
                own = inputs_of()
            except Exception:  # noqa: BLE001 - unreadable inputs: nothing is current
                return None
            if own is None:
                return None
        with self._lock:
            writes = self.__dict__.setdefault("_reader_writes", {})
            return (stamp, (writes.get(reader.key, 0), writes.get((reader.key, screen), 0)),
                    own)

    def reader_wrote(self, reader: Any, screens: Optional[Iterable[str]] = None) -> None:
        """The reader changed something their own screens show (any request that is not a
        read, before and after it runs; an Ask answered): none of their kept pages is
        current any more, and the next visit reads (a page read before keeps nothing
        current either). ``screens``: only those screens (the first part of a screen's
        name: a briefing marked seen changes the briefing and Home, not My work)."""
        key = getattr(reader, "key", None)
        if key is None:
            return
        with self._lock:
            writes = self.__dict__.setdefault("_reader_writes", {})
            for one in ([key] if screens is None else [(key, s) for s in screens]):
                writes[one] = writes.get(one, 0) + 1

    def reread_after_write(self, reader: Any, screens: Optional[Iterable[str]]) -> int:
        """After a write that changed only ``screens`` of the reader's (Home's seen mark:
        the briefing and Home), read those of their screens served lately again now, off
        the request, so their next visit is served a kept page rather than paying the read
        (measured on live data: briefing 1.25 s, Home 0.6 s on the visit after each mark).
        A write of every screen (``screens`` None) reads nothing ahead. How many started."""
        key = getattr(reader, "key", None)
        if key is None or screens is None:
            return 0
        names = frozenset(screens)
        with self._lock:
            again = [(k, v) for k, v in self._snap_reads().items()
                     if k[0] == key and k[2] and k[2][0] in names]
        started = 0
        for k, (remembered, read, *_) in again:
            if self._may_read_ahead(remembered):
                self._refresh_later(remembered, k, read)
                started += 1
        return started

    def _snap_inputs(self) -> dict:
        return self.__dict__.setdefault("_good_inputs", {})

    def _snap_views(self) -> dict:
        """Per kept page: the views its read read (``page_views.views_read``)."""
        return self.__dict__.setdefault("_good_views", {})

    def _snap_reads(self) -> dict:
        return self.__dict__.setdefault("_good_reads", {})

    def _watch_inputs(self) -> None:
        """Start, once, the thread that reads the recent screens again when the inputs
        change (``_refresh_changed``)."""
        with self._lock:
            if getattr(self, "_inputs_watch", None) is not None:
                return
            self._inputs_watch = threading.Thread(target=self._refresh_on_change,
                                                  name="snapshot-inputs", daemon=True)
        self._inputs_watch.start()

    def _refresh_changed(self) -> int:
        """Read again, one at a time, off any request and only while no request is being
        read (``wait_idle``), the screens served within
        ``SNAPSHOT_RECENT_SECONDS`` (newest first, at most ``SNAPSHOT_REFRESH_KEPT``) whose
        kept page was read under other inputs; each kept as a fresh read is (the access
        state the same before and after). The count read."""
        stamp = self.inputs_stamp()
        cut = time.monotonic() - SNAPSHOT_RECENT_SECONDS
        from .page_views import stamp_current
        with self._lock:
            under, views = self._snap_inputs(), self._snap_views()
            # read again: those whose kept page is not current under the stamp now (a
            # view it read changed: ``page_views``; any other input moved)
            recent = sorted(((k, v) for k, v in self._snap_reads().items()
                             if v[2] >= cut and not stamp_current(
                                 (under.get(k) or (None,))[0], stamp, views.get(k))),
                            key=lambda kv: -kv[1][2])[:SNAPSHOT_REFRESH_KEPT]
        done = 0
        for key, (reader, read, *_) in recent:
            if not self._may_read_ahead(reader):
                continue
            # a live request first: each screen waits until the read workers are idle
            # (a refresh read never queues ahead of, or beside, a reader's own read)
            if getattr(self, "yield_to_live", False):
                self.wait_idle()
            if self._refresh_now(reader, key, read):
                done += 1
        return done

    def _may_read_ahead(self, reader: Reader) -> bool:
        """Whether a screen may be read for ``reader`` with no request of theirs: a real
        session (not a read-ahead one) still unexpired whose ticket is not revoked (the
        replay guard, as ``warm_known``; without one, every ticket counts as revoked)."""
        session = getattr(reader, "session", None)
        ref, exp = getattr(session, "session_ref", None), getattr(session, "expires_at", None)
        if not isinstance(ref, str) or not isinstance(exp, int) or exp <= time.time() \
                or getattr(session, "warm_ahead", False) or getattr(session, "view_as", False):
            return False
        try:
            return not self.revoked(ref)
        except Exception:  # noqa: BLE001 - undecidable: not read ahead
            return False

    def _refused(self, reader: Reader, key: tuple, held: Optional[tuple], before: Future,
                 read: Callable[[], Any], error: Exception, refresh: bool = True) -> Any:
        """A read that timed out or was refused busy: the reader's last good page (read
        again in the background), else the refusal. ``refresh`` False: a request that
        joined another's read (``_screen_read``), whose own refusal starts the one read
        again; the joiners start none beside it."""
        if isinstance(error, errors.UserFacing) and error.code not in (
                errors.BUSY.code, "page_unavailable", "not_ready", "insight_not_ready"):
            before.cancel()
            raise error
        stale = self._stale_copy(key, held, before)
        if stale is None:
            before.cancel()
            # nothing to serve meanwhile: the read goes on off the request, with more time
            # than a request has, and keeps its page for the app's retry (cut at the
            # request's limit its work was lost, and a page needing longer never finished)
            if refresh:
                self._refresh_later(reader, key, read)
            raise error
        if refresh:
            self._refresh_later(reader, key, read)
        return stale

    def _held_good(self, key: tuple) -> Optional[tuple]:
        """The last good page of ``key``: in memory, else in the page store on disk (the
        same entry another process or an earlier run kept), within ``LAST_GOOD_SECONDS``.

        One read by other code (a deploy since: its ``code_version`` is not this one's) is
        held as ``_ReadByOtherCode``, naming every record it shows (``shown_objects``): it
        is served only once each of them, as well as each source it cites, is decided
        open for the reader by the code serving it (``_access_later``). One whose records
        cannot all be named is a miss. A record's page (``RENDERED_BY_CODE``) read by other
        code is a miss too: what it shows (titles, conflict wording, labels) is the code's
        own rendering, so a deploy that changes it is read again, never served as the old
        page marked stale (12-05: PO4344 still showed the pre-deploy conflict wording and
        "Last updated 12:57 AM" an hour after a 2:20 AM release)."""
        with self._lock:
            held = self._good.get(key)
        if held is not None:
            return _under_set_now(held)
        store = getattr(getattr(self, "page_cache", None), "store", None)
        if store is None:
            return None
        from .page_store import kept_code
        found = store.get(("last-good",) + key, code=kept_code())
        if found is None:
            return None
        value = _kept_good_model(found[1])
        if not (isinstance(value, tuple) and len(value) == 4
                and isinstance(value[0], float) and isinstance(value[2], tuple)
                and hasattr(value[1], "model_copy")
                and getattr(value[1], "stale_since", None) is None
                and not is_unservable_page(value[1])):
            return None   # not a kept page of this shape: never served
        held = value[:3]
        if value[3] != store.code and _screen_of(key) in RENDERED_BY_CODE:
            return None   # rendered by other code: read again by this code
        if value[3] != store.code:
            objects = shown_objects(value[1])
            if objects is None:
                return None   # a record it shows cannot be named: never served
            held = _ReadByOtherCode(held, objects)
        with self._lock:
            if key not in self._good:
                self._bound_good()
            held = self._good.setdefault(key, held)
        return _under_set_now(held)

    @staticmethod
    def _state_of(answer: Optional[tuple]) -> Optional[tuple]:
        return None if answer is None else answer[0]

    @staticmethod
    def _access_result(future: Future, wait: float) -> Optional[tuple]:
        try:
            return future.result(timeout=wait)
        except Exception:  # noqa: BLE001 - undecidable: never matches a kept page
            future.cancel()
            return None

    def _keep_good(self, key: tuple, value: Any, before: Optional[tuple],
                   after: Optional[tuple], inputs: Any = None, measured: Any = None) -> None:
        """Keep a fresh page under the access state it was read under: the same before and
        after the read (a state that changed or could not be read keeps nothing), with the
        inputs stamp taken before its read began (None: never current)."""
        from operating.call_limits import cancelled
        if getattr(value, "stale_since", None) is not None or getattr(value, "reading", False):
            return   # never a page served stale (or one still being read) kept as fresh
        if cancelled():
            return   # read for a request dropped meanwhile: it may have stopped early
        if is_unservable_page(value):
            return   # API-012: a page that could not be read is no last good page
        store = getattr(getattr(self, "page_cache", None), "store", None)
        from .backend_pages import same_access
        kept = before is not None and after is not None and same_access(after, before)
        # the copy before the lock: a record page's deep copy took the backend's one lock
        # for as long as it ran, and every request that takes it (``/api/me``'s warm-up
        # check among them) waited behind it
        copy = value.model_copy(deep=True) if kept else None
        with self._lock:
            self._good.pop(key, None)
            self._snap_inputs().pop(key, None)
            self._snap_views().pop(key, None)
        if not kept:   # the page may not match any one access state: never served stale
            if store is not None:   # nor its disk copy, not left there for 12 h
                from .page_store import kept_code
                store.pop(("last-good",) + key, code=kept_code())
            return
        with self._lock:
            self._bound_good()
            held = self._good[key] = (time.time(), copy, before)
            if inputs is not None:
                self._snap_inputs()[key] = inputs
                # the views its read read (``page_views``; None: every view)
                from .page_views import views_read
                stamp = inputs[0] if isinstance(inputs, tuple) and inputs else None
                pg = stamp[1] if isinstance(stamp, tuple) and len(stamp) == 2 else None
                self._snap_views()[key] = views_read(
                    measured, pg[2] if isinstance(pg, tuple) and len(pg) == 3 else None)
        if store is not None:   # on disk too: a restart or a deploy starts from it
            from .page_store import kept_code
            store.put(("last-good",) + key,
                      (held[0], _portable_model(held[1]), held[2], store.code),
                      LAST_GOOD_SECONDS, code=kept_code())
            # the values behind its state's digests beside it, so the process serving it
            # later compares a moved state by set (``backend_pages.kept_verdict``)
            from .backend_pages import keep_reach
            keep_reach(held[2], store, LAST_GOOD_SECONDS)

    def _refresh_over(self, key: tuple) -> None:
        """The screen's background read ended (kept or failed): a request waiting on it
        goes on."""
        with self._lock:
            self._refreshing.discard(key)
            done = self.__dict__.setdefault("_refresh_events", {}).pop(key, None)
        if done is not None:
            done.set()

    def _refresh_now(self, reader: Reader, key: tuple, read: Callable[[], Any]) -> bool:
        """``_refresh_later`` on this thread (False: one is under way or it failed)."""
        with self._lock:
            if key in self._refreshing:
                return False
            self._refreshing.add(key)
        try:
            self._read_and_keep(reader, key, read)
            return True
        except Exception:  # noqa: BLE001 - the next request tries again
            return False
        finally:
            with self._lock:
                self._refreshing.discard(key)

    def _read_and_keep(self, reader: Reader, key: tuple, read: Callable[[], Any]) -> tuple:
        """The screen read again and kept: (the read's value, the reader's access state
        before and after it, the inputs stamp taken before it)."""
        with self._lock:   # the screen's own inputs, as its last request named them
            own = self.__dict__.get("_screen_inputs_fns", {}).get(key)
            served = self._snap_reads().get(key)
            if own is None and served and len(served) > 3:
                own = served[3]
        inputs = self._inputs_of(reader, own, key[2][0] if key[2] else None)
        before = self._access_now(reader, key[2])
        from .page_views import measured
        with measured() as got:
            value = read()
        after = self._access_now(reader, key[2])
        self._keep_good(key, value, before, after, inputs, got)
        return value, before, after, inputs

    def _grants_file(self) -> Optional[Path]:
        from operating import inbox_triage as it
        return Path(self.data_dir) / it.GRANTS_FILE if self.data_dir else None

    @staticmethod
    def _flight_key(reader: Reader, key: tuple, inputs: Any) -> Optional[tuple]:
        """What a request must share with a read under way to be handed it: the screen
        and reader (``key``), the inputs it is served under (``inputs``: the store, the
        screen's own files and the reader's own writes, so a request after the reader's
        approval never gets a read begun before it) and whether the owner is viewing as
        that reader (never the same page as the reader's own). None, nothing to join on:
        no inputs (nothing is current) or inputs that cannot be compared."""
        if inputs is None:
            return None
        flight = (key, inputs, bool(getattr(getattr(reader, "session", None),
                                            "view_as", False)))
        try:
            hash(flight)
        except TypeError:
            return None
        return flight

    def _screen_read(self, key: Optional[tuple], read: Callable[[], Any],
                     here: bool) -> tuple[Future, bool]:
        """The read of ``key`` (``_flight_key``: the reader's principals and mode, the
        screen, the inputs served under and view-as) under way on another request,
        joined: (its future, False); ``key`` None is never joined nor joinable. None under way: ``read()`` is
        started, on this request's thread when ``here`` (nothing kept to serve meanwhile)
        else on its own thread, and (its future, True).

        Every request used to start its own read: when the kept page could not be served
        (no access answer within its 3 s, or none kept) each of a reader's requests for
        the same screen queued one more full read on the shared read workers, and the
        app's retry after a refusal another (11-16 walk: 27 Home requests of 1-2 browsers
        in flight at once, each refused busy after 60 s). One read per screen and reader
        now answers them all; the same principals and mode read the same page, as a kept
        page is shared between them already."""
        with self._lock:
            flights = self.__dict__.setdefault("_screen_reads", {})
            box = flights.get(key) if key is not None else None
            if box is not None:
                return box, False
            box = Future()
            if key is not None:   # None: a read of its own that nobody joins
                flights[key] = box

        def run() -> None:
            from operating.call_limits import cancel_scope, current_cancel
            try:
                # a read others may join (and that keeps its page for the next request)
                # is no one request's: the one that started it leaving never cuts it
                from .page_views import measured
                with cancel_scope(None if key is not None else current_cancel()):
                    with measured() as got:
                        value = read()
                    box.plx_measured = got   # what it read (``page_views``)
                    box.set_result(value)
            except BaseException as error:  # noqa: BLE001 - handed to the requests
                box.set_exception(error)
            finally:
                with self._lock:
                    if flights.get(key) is box:
                        del flights[key]

        if here:
            run()   # nothing to serve meanwhile: read on the request's own thread
        else:
            threading.Thread(target=run, name="serving-read", daemon=True).start()
        return box, True
