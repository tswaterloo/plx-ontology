"""Live Assist Learning & Anticipation Health route (``GET /api/assist/learning-health``).

Reads the nightly model-free score snapshot written by ``plx-assist-score.service``
(``<state_dir>/assist/nightly-score.json``, schema ``assist.nightly_score.v1``) and
optional read-only counts from ``assist.routines``.

Privacy & access control:
* Strictly authenticated (401 unauthenticated).
* Returns the signed-in caller's own metrics by default (``scope=me``).
* Company-wide totals (``scope=company``) are served ONLY to full-access / owner
  readers (``backend._is_owner(who)`` and not in view-as); regular staff receive 403.
* Never exposes other people's private ``by_person`` rows.
* Returns honest ``status="not_measured"`` whenever the snapshot is missing, unreadable,
  or has no activity for the caller (never invents numbers or crashes).
"""

from __future__ import annotations

import json
import logging
from pathlib import Path
from typing import Any, Callable, Literal, Mapping, Optional, Sequence

from fastapi import Depends, FastAPI, Query
from pydantic import BaseModel, ConfigDict, Field

from operating.assist_score import PROMOTION_MIN_ACCEPT_RATE, PROMOTION_MIN_JUDGED
from . import models as m
from .auth import Reader
from .errors import UserFacing

LOG = logging.getLogger(__name__)
NIGHTLY_SCORE_SCHEMA = "assist.nightly_score.v1"
NIGHTLY_SCORE_REL = Path("assist") / "nightly-score.json"


class _LearningModel(BaseModel):
    model_config = ConfigDict(extra="forbid")


class LearningScoreBucket(_LearningModel):
    """Measured action, recipient, anticipation, and judgement counts."""

    kind_matched: int = 0
    kind_total: int = 0
    kind_score: str = "0 of 0"
    recipient_matched: int = 0
    recipient_total: int = 0
    recipient_score: str = "0 of 0"
    no_real_act_yet: int = 0
    real_acts: int = 0
    anticipated_acts: int = 0
    anticipation_score: str = "0 of 0"
    anticipation_rate: Optional[float] = None
    accepted_unchanged: int = 0
    edited: int = 0
    rejected: int = 0
    judged_total: int = 0
    accept_unchanged_rate: Optional[float] = None
    promotion_eligible: bool = False


class PromotionGateModel(_LearningModel):
    """Honest promotion gate progress (>= 15 judged & >= 90% accept-unchanged)."""

    min_judged: int = PROMOTION_MIN_JUDGED
    min_accept_rate: float = PROMOTION_MIN_ACCEPT_RATE
    judged_total: int = 0
    accept_unchanged_rate: Optional[float] = None
    eligible: bool = False
    mode: Literal["shadow", "evaluating", "eligible"] = "shadow"


class RoutineHealthSummary(_LearningModel):
    """Read-only summary of mined routines from ``assist.routines``."""

    available: bool = False
    total_candidates: int = 0
    promoted_count: int = 0
    chain_count: int = 0
    clock_count: int = 0


class LearningHealthResponse(_LearningModel):
    """Response for ``GET /api/assist/learning-health``."""

    status: Literal["ok", "not_measured"]
    scope: Literal["me", "company"] = "me"
    can_view_company: bool = False
    schema_version: Optional[str] = None
    as_of: Optional[str] = None
    window_days: Optional[int] = None
    metrics: LearningScoreBucket = Field(default_factory=LearningScoreBucket)
    promotion_gate: PromotionGateModel = Field(default_factory=PromotionGateModel)
    routines: RoutineHealthSummary = Field(default_factory=RoutineHealthSummary)
    people_measured: Optional[int] = Field(
        default=None,
        description="Count of measured people (populated for company scope only).",
    )
    unmatched_real_acts: Optional[int] = Field(
        default=None,
        description="Count of real acts not preceded by a prepared matter (company scope only).",
    )
    not_measured_reasons: list[str] = Field(default_factory=list)


def _norm_id(value: Any) -> str:
    s = str(value or "").strip()
    if "<" in s and ">" in s:
        inner = s[s.rfind("<") + 1 : s.rfind(">")].strip()
        if "@" in inner:
            s = inner
    return s.lower()


def _is_full_access_reader(backend: Any, reader: Reader) -> bool:
    """True only for an owner/full-access reader (never true in view-as; fails closed)."""
    session = getattr(reader, "session", None)
    if session is None or getattr(session, "view_as", False):
        return False
    decide = getattr(backend, "_is_owner", None)
    if not callable(decide):
        return False
    try:
        return bool(decide(reader))
    except Exception:  # noqa: BLE001 - fail closed when owner check cannot decide
        return False


def _caller_identities(backend: Any, reader: Reader) -> list[str]:
    """Collect the signed-in reader's own normalized emails and staff identifiers."""
    out: set[str] = set()
    if getattr(reader, "email", None):
        out.add(_norm_id(reader.email))
    session = getattr(reader, "session", None)
    if session is not None:
        for attr in ("email", "subject_email", "subject_oid"):
            v = getattr(session, attr, None)
            if v:
                out.add(_norm_id(v))
        for ident in getattr(session, "identities", ()) or ():
            val = _norm_id(ident)
            if val:
                out.add(val)
        emp = getattr(session, "employee", None)
        if emp is not None:
            for attr in ("email", "upn", "object_id"):
                v = getattr(emp, attr, None)
                if v:
                    out.add(_norm_id(v))
    apa_me = getattr(backend, "_apa_me", None)
    if callable(apa_me):
        try:
            for ident in apa_me(reader) or ():
                val = _norm_id(ident)
                if val and val != "unknown":
                    out.add(val)
        except Exception:  # noqa: BLE001 - best-effort identity enrichment
            pass
    out.discard("")
    return sorted(out)


def _int_val(raw: Mapping[str, Any], key: str) -> int:
    try:
        return max(0, int(raw.get(key) or 0))
    except (TypeError, ValueError):
        return 0


def _bucket_from_raw(raw_list: Sequence[Mapping[str, Any]]) -> LearningScoreBucket:
    """Sum one or more raw nightly-score buckets and recompute exact rates and scores."""
    km = sum(_int_val(r, "kind_matched") for r in raw_list)
    kt = sum(_int_val(r, "kind_total") for r in raw_list)
    rm = sum(_int_val(r, "recipient_matched") for r in raw_list)
    rt = sum(_int_val(r, "recipient_total") for r in raw_list)
    no_act = sum(_int_val(r, "no_real_act_yet") for r in raw_list)
    real_acts = sum(_int_val(r, "real_acts") for r in raw_list)
    anticipated = sum(_int_val(r, "anticipated_acts") for r in raw_list)
    accepted = sum(_int_val(r, "accepted_unchanged") for r in raw_list)
    edited = sum(_int_val(r, "edited") for r in raw_list)
    rejected = sum(_int_val(r, "rejected") for r in raw_list)
    judged = accepted + edited + rejected

    anticipation_rate = round(anticipated / real_acts, 4) if real_acts > 0 else None
    accept_rate = round(accepted / judged, 4) if judged > 0 else None
    eligible = bool(
        judged >= PROMOTION_MIN_JUDGED
        and accept_rate is not None
        and accept_rate >= PROMOTION_MIN_ACCEPT_RATE
    )
    return LearningScoreBucket(
        kind_matched=km,
        kind_total=kt,
        kind_score=f"{km} of {kt}",
        recipient_matched=rm,
        recipient_total=rt,
        recipient_score=f"{rm} of {rt}",
        no_real_act_yet=no_act,
        real_acts=real_acts,
        anticipated_acts=anticipated,
        anticipation_score=f"{anticipated} of {real_acts}",
        anticipation_rate=anticipation_rate,
        accepted_unchanged=accepted,
        edited=edited,
        rejected=rejected,
        judged_total=judged,
        accept_unchanged_rate=accept_rate,
        promotion_eligible=eligible,
    )


def _promotion_gate(bucket: LearningScoreBucket) -> PromotionGateModel:
    if bucket.promotion_eligible:
        mode: Literal["shadow", "evaluating", "eligible"] = "eligible"
    elif bucket.judged_total > 0:
        mode = "evaluating"
    else:
        mode = "shadow"
    return PromotionGateModel(
        min_judged=PROMOTION_MIN_JUDGED,
        min_accept_rate=PROMOTION_MIN_ACCEPT_RATE,
        judged_total=bucket.judged_total,
        accept_unchanged_rate=bucket.accept_unchanged_rate,
        eligible=bucket.promotion_eligible,
        mode=mode,
    )


def _read_nightly_score(state_dir: Any) -> tuple[Optional[dict[str, Any]], Optional[str]]:
    """Safely load ``<state_dir>/assist/nightly-score.json`` without ever raising."""
    if not state_dir:
        return None, "nightly_score_missing"
    path = Path(state_dir) / NIGHTLY_SCORE_REL
    if not path.is_file():
        return None, "nightly_score_missing"
    try:
        raw = path.read_text(encoding="utf-8")
        data = json.loads(raw)
    except (OSError, UnicodeDecodeError, json.JSONDecodeError, ValueError):
        return None, "nightly_score_unreadable"
    if not isinstance(data, dict) or data.get("schema") != NIGHTLY_SCORE_SCHEMA:
        return None, "nightly_score_unreadable"
    return data, None


def _read_routine_counts(
    backend: Any,
    reader: Reader,
    *,
    scope: Literal["me", "company"],
    person_ids: Sequence[str],
) -> RoutineHealthSummary:
    """Safely read routine counts from ``assist.routines`` (strictly read-only)."""
    custom = getattr(backend, "learning_routine_counts", None)
    if callable(custom):
        try:
            got = custom(reader, scope=scope, person_ids=list(person_ids))
            if isinstance(got, RoutineHealthSummary):
                return got
            if isinstance(got, Mapping):
                return RoutineHealthSummary(
                    available=bool(got.get("available", True)),
                    total_candidates=_int_val(got, "total_candidates"),
                    promoted_count=_int_val(got, "promoted_count"),
                    chain_count=_int_val(got, "chain_count"),
                    clock_count=_int_val(got, "clock_count"),
                )
        except Exception as exc:  # noqa: BLE001 - optional routine count never breaks endpoint
            LOG.info("learning health: routine hook unavailable (%s)", type(exc).__name__)
            return RoutineHealthSummary(available=False)

    pool = getattr(getattr(backend, "memory", None), "pool", None)
    if pool is None:
        return RoutineHealthSummary(available=False)

    if scope == "me" and not person_ids:
        return RoutineHealthSummary(available=True)

    try:
        with pool.connection() as conn:
            if scope == "company":
                row = conn.execute(
                    """
                    SELECT
                        count(*) FILTER (WHERE status IN ('candidate', 'passed', 'live', 'promoted')),
                        count(*) FILTER (WHERE status IN ('live', 'promoted')),
                        count(*) FILTER (
                            WHERE status IN ('candidate', 'passed', 'live', 'promoted')
                              AND trigger->>'relation' = 'chain'
                        ),
                        count(*) FILTER (
                            WHERE status IN ('candidate', 'passed', 'live', 'promoted')
                              AND trigger->>'relation' = 'clock'
                        )
                    FROM assist.routines
                    """
                ).fetchone()
            else:
                row = conn.execute(
                    """
                    SELECT
                        count(*) FILTER (WHERE status IN ('candidate', 'passed', 'live', 'promoted')),
                        count(*) FILTER (WHERE status IN ('live', 'promoted')),
                        count(*) FILTER (
                            WHERE status IN ('candidate', 'passed', 'live', 'promoted')
                              AND trigger->>'relation' = 'chain'
                        ),
                        count(*) FILTER (
                            WHERE status IN ('candidate', 'passed', 'live', 'promoted')
                              AND trigger->>'relation' = 'clock'
                        )
                    FROM assist.routines
                    WHERE lower(scope) = ANY(%s)
                    """,
                    (list(person_ids),),
                ).fetchone()
        if not row:
            return RoutineHealthSummary(available=True)
        return RoutineHealthSummary(
            available=True,
            total_candidates=max(0, int(row[0] or 0)),
            promoted_count=max(0, int(row[1] or 0)),
            chain_count=max(0, int(row[2] or 0)),
            clock_count=max(0, int(row[3] or 0)),
        )
    except Exception as exc:  # noqa: BLE001 - missing table / no grant / DB hiccup
        LOG.info("learning health: assist.routines unavailable (%s)", type(exc).__name__)
        return RoutineHealthSummary(available=False)


def build_learning_health(
    backend: Any,
    reader: Reader,
    *,
    scope: Literal["me", "company"] = "me",
) -> LearningHealthResponse:
    """Compute the honest learning health payload for ``reader`` and ``scope``."""
    full_access = _is_full_access_reader(backend, reader)
    if scope == "company" and not full_access:
        raise UserFacing(
            "forbidden",
            "Company-wide learning health is restricted to full-access readers.",
            403,
        )

    person_ids = _caller_identities(backend, reader)
    routines = _read_routine_counts(backend, reader, scope=scope, person_ids=person_ids)
    snapshot, snap_err = _read_nightly_score(getattr(backend, "state_dir", None))

    if snapshot is None:
        empty = LearningScoreBucket()
        return LearningHealthResponse(
            status="not_measured",
            scope=scope,
            can_view_company=full_access,
            metrics=empty,
            promotion_gate=_promotion_gate(empty),
            routines=routines,
            not_measured_reasons=[snap_err or "nightly_score_missing"],
        )

    reasons = [str(r) for r in (snapshot.get("not_measured") or []) if str(r).strip()]
    as_of = str(snapshot.get("as_of") or "") or None
    window_raw = snapshot.get("window_days")
    window_days = int(window_raw) if isinstance(window_raw, int) and not isinstance(window_raw, bool) else None
    by_person_raw = snapshot.get("by_person")
    by_person: dict[str, Mapping[str, Any]] = (
        {_norm_id(k): v for k, v in by_person_raw.items() if isinstance(v, Mapping) and _norm_id(k)}
        if isinstance(by_person_raw, Mapping)
        else {}
    )

    if scope == "company":
        totals_raw = snapshot.get("totals")
        metrics = _bucket_from_raw([totals_raw]) if isinstance(totals_raw, Mapping) else LearningScoreBucket()
        has_any = (
            metrics.real_acts > 0
            or metrics.kind_total > 0
            or metrics.judged_total > 0
            or metrics.no_real_act_yet > 0
            or len(by_person) > 0
        )
        unmatched_raw = snapshot.get("unmatched_real_acts")
        unmatched = int(unmatched_raw) if isinstance(unmatched_raw, int) and not isinstance(unmatched_raw, bool) else None
        status: Literal["ok", "not_measured"] = "ok" if has_any or not reasons else "not_measured"
        return LearningHealthResponse(
            status=status,
            scope="company",
            can_view_company=True,
            schema_version=NIGHTLY_SCORE_SCHEMA,
            as_of=as_of,
            window_days=window_days,
            metrics=metrics,
            promotion_gate=_promotion_gate(metrics),
            routines=routines,
            people_measured=len(by_person),
            unmatched_real_acts=unmatched,
            not_measured_reasons=reasons,
        )

    matched_rows = [by_person[ident] for ident in person_ids if ident in by_person]
    if not matched_rows:
        empty = LearningScoreBucket()
        me_reasons = list(reasons)
        if "no_activity_for_reader" not in me_reasons:
            me_reasons.append("no_activity_for_reader")
        return LearningHealthResponse(
            status="not_measured",
            scope="me",
            can_view_company=full_access,
            schema_version=NIGHTLY_SCORE_SCHEMA,
            as_of=as_of,
            window_days=window_days,
            metrics=empty,
            promotion_gate=_promotion_gate(empty),
            routines=routines,
            not_measured_reasons=me_reasons,
        )

    metrics = _bucket_from_raw(matched_rows)
    return LearningHealthResponse(
        status="ok",
        scope="me",
        can_view_company=full_access,
        schema_version=NIGHTLY_SCORE_SCHEMA,
        as_of=as_of,
        window_days=window_days,
        metrics=metrics,
        promotion_gate=_promotion_gate(metrics),
        routines=routines,
        not_measured_reasons=reasons,
    )


def install(app: FastAPI, backend: Any, reader: Callable[..., Reader]) -> None:
    """Register Assist learning health routes on ``app``."""

    @app.get(
        "/api/assist/learning-health",
        response_model=LearningHealthResponse,
        tags=["assist"],
        responses={
            401: {"model": m.ErrorResponse},
            403: {"model": m.ErrorResponse},
        },
    )
    def assist_learning_health(
        scope: Literal["me", "company"] = Query(
            "me",
            description="Caller's own learning metrics ('me', default) or company totals ('company', full-access readers only).",
        ),
        who: Reader = Depends(reader),
    ) -> LearningHealthResponse:
        """Live Assist learning & anticipation health from nightly-score.json and assist.routines."""
        return build_learning_health(backend, who, scope=scope)
