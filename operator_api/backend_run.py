"""The workspace backend's worker processes and their entry points."""

from __future__ import annotations

from pathlib import Path
from typing import Any, Callable

from . import models as m
from .answers import normalize


def directory_oids(resolver: Any) -> list[str]:
    """The Entra object ids of the Portal snapshot's active users of the resolver's tenant
    (as ``view_as_for`` lists them), sorted; none without a Portal input."""
    rows = getattr(getattr(resolver, "_portal", None), "_rows", None)
    if not callable(rows):
        return []
    return sorted({str(r.entra_object_id).strip().lower() for r in rows()
                   if r.is_active and r.entra_object_id
                   and r.entra_tenant_id == resolver.policy.entra_tenant_id})


def view_as_for(resolver: Any, state_dir: Any, *, pg: Any = None) -> Any:
    """The owner's "view as" over the served resolver (``operator_api.view_as``): the
    candidates are the Portal snapshot's active users with an Entra object id, each viewed
    with ``session_identity.view_as_session``; the people exclusion fails closed. A resolver
    whose Portal input lists nobody (no snapshot) offers nobody."""
    from operating import briefs as br
    from operating.session_identity import view_as_session
    from . import view_as as va

    def candidates() -> list[tuple[str, str]]:
        rows = getattr(getattr(resolver, "_portal", None), "_rows", None)
        if not callable(rows):
            return []
        return [(r.entra_object_id, r.email) for r in rows()
                if r.is_active and r.entra_object_id
                and r.entra_tenant_id == resolver.policy.entra_tenant_id]

    def excluded() -> Callable[[str], bool]:
        people = br.env_people()
        if people is None or getattr(people, "unavailable", "absent"):
            raise RuntimeError("people exclusion unavailable")
        return lambda oid: bool(people.is_excluded(oid))

    def staff_meta() -> dict[str, dict[str, Any]]:
        if pg is None:
            return {}
        try:
            pool = pg() if callable(pg) else pg
            if pool is None:
                return {}
            with pool.connection() as conn:
                has_staff = conn.execute("SELECT to_regclass('biz.staff') IS NOT NULL").fetchone()
                if not has_staff or has_staff[0] is not True:
                    return {}
                # Detect external consulting suppliers (e.g. "RISHI RAIS CONSULTING (EFT)")
                # so contractor accounts with internal aliases are not listed as internal staff.
                consulting_tokens: set[str] = set()
                has_sup = conn.execute("SELECT to_regclass('biz.suppliers') IS NOT NULL").fetchone()
                if has_sup and has_sup[0] is True:
                    for (sname,) in conn.execute(
                        "SELECT name FROM biz.suppliers "
                        "WHERE name ILIKE '%consulting%' OR name ILIKE '%contractor%'"
                    ).fetchall():
                        raw = str(sname or "").strip().lower()
                        first = raw.split()[0] if raw.split() else ""
                        if len(first) >= 4:
                            consulting_tokens.add(first)
                out: dict[str, dict[str, Any]] = {}
                rows = conn.execute(
                    "SELECT person_id, email, to_jsonb(s)->>'display_name', to_jsonb(s)->>'name', "
                    "to_jsonb(s)->>'department', to_jsonb(s)->>'title' "
                    "FROM biz.staff s WHERE person_id IS NOT NULL OR email IS NOT NULL"
                ).fetchall()
                for pid, email, dname, name, dept, title in rows:
                    shown = " ".join(str(dname or name or "").split()).strip()
                    dept_s = " ".join(str(dept or "").split()).strip() or None
                    title_s = " ".join(str(title or "").split()).strip() or None
                    name_low = shown.lower()
                    email_low = str(email or "").strip().lower()
                    local = email_low.split("@", 1)[0] if "@" in email_low else ""
                    is_contractor = bool(
                        (local and local in consulting_tokens)
                        or (name_low and " " not in name_low and name_low in consulting_tokens)
                        or (title_s and any(w in title_s.lower() for w in ("consultant", "contractor")))
                    )
                    entry = {
                        "name": shown if (shown and "@" not in shown) else "",
                        "department": dept_s,
                        "role": title_s,
                        "external_contractor": is_contractor,
                    }
                    if pid:
                        out[str(pid).strip().lower()] = entry
                    if email_low:
                        out[email_low] = entry
                return out
        except Exception:  # noqa: BLE001 - best-effort staff metadata lookup
            return {}

    def staff_names() -> dict[str, str]:
        return {k: v["name"] for k, v in staff_meta().items() if v.get("name")}

    return va.ViewAs(candidates=candidates, excluded=excluded,
                     staff_names=staff_names if pg is not None else None,
                     staff_meta=staff_meta if pg is not None else None,
                     identity=lambda oid, exp: view_as_session(resolver, oid, expires_at=exp),
                     audit=va.Audit(Path(state_dir) if state_dir else None))


def _keep_found(got: m.UnderstandingEvent, base: m.UnderstandingEvent
                ) -> m.UnderstandingEvent:
    """``got`` (the optional understanding) with every record ``base`` (the reader's own
    ``plx.find`` of the question's identifiers) resolved that ``got`` did not: such a
    root replaces ``got``'s unresolved entity of the same words, so an understanding that
    could not resolve a record never erases one already found (UNDERSTAND-001)."""
    have = {entity.resolved.object_id for entity in got.entities
            if entity.resolved is not None}
    kept = [entity for entity in base.entities
            if entity.resolved is not None and entity.resolved.object_id not in have]
    if not kept:
        return got
    words = {normalize(entity.text) for entity in kept}
    rest = [entity for entity in got.entities
            if entity.resolved is not None or normalize(entity.text) not in words]
    got.entities = rest + kept
    return got
