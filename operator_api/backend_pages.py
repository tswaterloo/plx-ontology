"""Record pages and their sections: keys, kept copies, models and reads."""

from __future__ import annotations

import logging
import contextvars
from collections import OrderedDict
import hashlib
import json
import threading
from typing import Any, Iterable, Optional

from . import models as m


_STAMP_SEEN: dict[str, str] = {}


def _note_stamp(part: str, value: str) -> None:
    """Say when a part of every reader's marks stamp moves in this process (each move
    refuses the pages kept before it): the part and a digest prefix, never an id."""
    last = _STAMP_SEEN.get(part)
    if last != value:
        _STAMP_SEEN[part] = value
        # the first value too: a page another process kept is refused when its differs
        logging.getLogger("operator_api.kept").info(
            "marks stamp part %s %s", part,
            f"is {value}" if last is None else f"moved: {last} -> {value}")


def _marks_stamp(view: Any, own_issued: bool = True) -> Optional[str]:
    """A cheap fingerprint of the documents marked beyond this reader
    (``document_marks.withheld_set``), so a re-mark is a new page key. None when no marking
    applies; a store that cannot be read is its own value, so the page is rebuilt when it
    can. ``own_issued`` False: the withheld set alone, without the PLX-issued documents
    every reader is kept from (a kept main screen is then refused only when it shows one:
    ``own_shown``)."""
    from operating.search import document_marks
    try:
        grant = getattr(view.access, "grant", None)
        held = frozenset(grant()[1]) if callable(grant) else frozenset()
    except Exception:  # noqa: BLE001 - undecidable: nothing held (fail closed)
        held = frozenset()
    got = document_marks.withheld_set(held)
    _note_stamp("marks", "unreadable" if got is None else "read")
    if got is None:
        return "unreadable"
    # the PLX-issued documents every reader is kept from (``operating.pg.own_issued``):
    # a page kept before they were known (or before a refresh added one) is rebuilt
    own = _own_stamp(document_marks._own_issued()) if own_issued else ""
    if own_issued:
        _note_stamp("own", own[:12] or "none")
    if not got[0] and not got[1] and not own:
        return None
    # one digest per (withheld set, PLX-issued stamp): the withheld set is the same object
    # while the loaded marks are (``document_marks``: kept per reader marking set), and
    # sorting and hashing a staff reader's thousands of ids on every access check cost
    # ~11 s of CPU in one 3-visit walk (11-18 profile). Key by (id(got), own) so the
    # own_issued=False and own_issued=True calls in _access_job never evict each other.
    dkey = (id(got), own)
    hit = _MARK_DIGESTS.get(dkey)
    if hit is not None and hit[0] is got:
        return hit[1]
    digest = hashlib.sha256(json.dumps([sorted(got[0]), sorted(got[1])]
                                       + ([own] if own else [])).encode()).hexdigest()[:16]
    if len(_MARK_DIGESTS) >= 128:
        _MARK_DIGESTS.clear()
    _MARK_DIGESTS[dkey] = (got, digest)
    return digest


# (id(withheld set), own_stamp) -> (that set, its digest) (``_marks_stamp``)
_MARK_DIGESTS: dict[tuple[int, str], tuple] = {}


_OWN_STAMPS: dict[frozenset, str] = {}
_OWN_LAST: tuple = (None, "")   # (the set asked last (itself), its digest), swapped whole


def _own_stamp(own: frozenset) -> str:
    """A digest of the PLX-issued ids (one per loaded set: a page asks on every read).
    The set asked last is found by identity first: a background refresh loads an equal
    set as a new object, and a lookup of it compared all ~38k ids with the kept key's on
    every access check (2 s of the interpreter lock per Home visit, 11-19 profile)."""
    if not own:
        return ""
    global _OWN_LAST
    last = _OWN_LAST
    if last[0] is own:
        return last[1]
    hit = _OWN_STAMPS.get(own)
    if hit is None:
        if len(_OWN_STAMPS) >= 4:
            _OWN_STAMPS.clear()
        hit = _OWN_STAMPS[own] = hashlib.sha256(
            "\n".join(sorted(own)).encode()).hexdigest()[:16]
    _OWN_LAST = (own, hit)
    return hit


def own_issued_stamp() -> Optional[str]:
    """The PLX-issued documents' digest now (``_own_stamp``); None when unreadable. For an
    answer whose rows cannot be named one by one (an Insights tile, a search answer):
    kept under it, so a new PLX-issued document reads it again."""
    from operating.search import document_marks
    try:
        return _own_stamp(document_marks._own_issued())
    except Exception:  # noqa: BLE001 - undecidable: nothing kept matches
        return None


# the PLX-issued set's digest -> when this process first saw it (wall clock); bounded
_OWN_SEEN: dict[str, float] = {}
# a page read up to this long before the set it is judged against was first seen may hold
# a document the set names (its read ran across the change): refused too
OWN_READ_MARGIN_SECONDS = 300.0


def own_shown(objects: Optional[Iterable[str]], read_at: Optional[float]) -> bool:
    """Whether a kept page may show a PLX-issued document (``operating.pg.own_issued``,
    kept from every reader) it must no longer show: one of the records it shows
    (``objects``: ``shown_objects``) is in the set now; or, for a page whose records cannot
    all be named (None), the set it is judged against was first seen by this process
    after (or within ``OWN_READ_MARGIN_SECONDS`` before) it was read (``read_at``, wall
    clock; None: refused). The set unreadable: refused. A new PLX-issued document so
    refuses only the pages that show it, instead of every page of every reader (11-22:
    ~2,000 kept pages refused in 6 h over ~10 moves of the set)."""
    from operating.search import document_marks
    import time as _time
    try:
        own = document_marks._own_issued()
    except Exception:  # noqa: BLE001 - undecidable: refused
        return True
    if not isinstance(own, frozenset):
        return True
    if objects is not None:
        return any(o in own for o in objects)
    digest = _own_stamp(own)
    seen = _OWN_SEEN.get(digest)
    if seen is None:
        if len(_OWN_SEEN) >= 16:
            _OWN_SEEN.clear()
        seen = _OWN_SEEN[digest] = _time.time()
    return read_at is None or seen > read_at - OWN_READ_MARGIN_SECONDS


class AccessState(tuple):
    """A reader's access state (``WorkspaceBackend._access_job``) with ``legacy``: the same
    state with the document-marks part as code before 11-22 kept it (``_marks_stamp`` with
    the PLX-issued documents' digest), or None when that is the same. A page kept under
    that older form is the reader's while the withheld set and the PLX-issued set are both
    the ones it was read under (``same_access``), so a deploy that moved the part's format
    refuses no kept page (11-22: every record page was refused and read again cold)."""

    legacy: Optional[tuple] = None

    def __reduce__(self) -> tuple:
        # kept on disk as a plain tuple (any code version reads it)
        return (tuple, (tuple(self),))


# The policy parts (``permissions.policy_parts``) that also describe other readers: the whole
# audience map (every pattern and who holds it) and its pattern names. A new mailbox or meeting
# key of someone else moved both on each delta, so a non-full reader's kept pages were refused
# after every deploy (11-22 live: 89 of 296 refusals, policy parts ["audiences",
# "audiences_keys"] alone). They are left out only beside ``audiences_reach``: every entry that
# can decide a key one of the reader's own patterns matches (a deny or another person's entry
# inside a held wildcard moves it), compared with ``audiences_held``.
OTHERS_PARTS = frozenset({"audiences", "audiences_keys"})
REACH_PART = "audiences_reach"


def _parts_of(state: Any) -> Optional[dict]:
    if not isinstance(state, tuple) or not state or not isinstance(state[0], tuple):
        return None
    if not all(isinstance(p, tuple) and len(p) == 2 for p in state[0]):
        return None
    return dict(state[0])


def _without(state: tuple, names: frozenset) -> tuple:
    return (tuple(p for p in state[0] if p[0] not in names),) + tuple(state[1:])


def _reader_match(now: Any, held: Any) -> bool:
    """Whether two access states are the same for this reader: equal with the parts of
    other readers left out when both hold the reader's own reach of the audience map
    (``REACH_PART``) and its held patterns; a state kept before that part existed is
    compared whole, the part left out of the newer one."""
    a, b = _parts_of(now), _parts_of(held)
    if a is None or b is None:
        return now == held
    if REACH_PART in a and REACH_PART in b and "audiences_held" in a \
            and "audiences_held" in b:
        return _without(now, OTHERS_PARTS) == _without(held, OTHERS_PARTS)
    reach = frozenset({REACH_PART})
    return _without(now, reach) == _without(held, reach)


EXCLUSION_PART = 2   # (the exclusion's rule stamp, the precomputed set's version or None)


def _set_version(state: Any) -> tuple[bool, Any]:
    """(whether ``state`` holds the exclusion part as (rule, set version), that version)."""
    part = state[EXCLUSION_PART] if isinstance(state, tuple) \
        and len(state) > EXCLUSION_PART else None
    if isinstance(part, tuple) and len(part) == 2:
        return True, part[1]
    return False, None


def _rule_only(state: Any) -> Any:
    """``state`` with the exclusion set's version left out of its exclusion part (the rule
    stays); any other shape as it is."""
    if not _set_version(state)[0]:
        return state
    return tuple(state[:EXCLUSION_PART]) + ((state[EXCLUSION_PART][0], None),) \
        + tuple(state[EXCLUSION_PART + 1:])


def exclusion_set_moved(held: Any) -> bool:
    """Whether a kept page's access state ``held`` was read under another version of the
    precomputed exclusion set than this process holds now (``permissions.
    exclusion_set_version``). Only a full reader's state holds one (staff: None, their
    gates decide). Such a page is the reader's only once every record it shows is
    decided again (``_held_good``): the set gains rows for newer versions only, so the
    version moved says nothing about what the page shows until that is checked."""
    from operating.pg.permissions import exclusion_set_version
    shaped, version = _set_version(held)
    if not shaped or version is None:
        return False
    try:
        now = exclusion_set_version()
    except Exception:  # noqa: BLE001 - undecidable: treated as moved (checked again)
        return True
    return now != version


def same_access(now: Any, held: Any) -> bool:
    """Whether a kept page's access state ``held`` is the reader's state ``now``: equal, or
    equal to ``now``'s older form (``AccessState.legacy``), each as ``_reader_match``
    compares them (the parts that only describe other readers left out), the exclusion
    set's version left out (``exclusion_set_moved``: a page under another one is served
    only after its records are decided again)."""
    if now == held:
        return True
    legacy = getattr(now, "legacy", None)
    now, held = _rule_only(now), _rule_only(held)
    if now == held or _reader_match(now, held):
        return True
    return legacy is not None and _reader_match(_rule_only(legacy), held)


# the parts of a reader's policy (``permissions.policy_parts``) drawn from the audience map
# and its units: they grow with the data's source keys (a new chat, mailbox, site or meeting
# key), not only with a grant. A full reader's state leaves them out (``_access_job``); a
# staff reader's keeps them, and a kept page under other values of them is the reader's
# only while what they may read has not narrowed (``kept_verdict``). One definition.
MOVING_PARTS = ("audiences", "audiences_held", "audiences_keys", "audiences_reach", "units")
MARKS_PART = 3   # the withheld documents' stamp (``_marks_stamp``)

# (actor, held, reach digests) -> (the patterns held, the denied patterns within reach):
# the values behind a state's digests (``permissions.PolicyReach``), so a later state can be
# compared with a kept page's by set, not only by digest. In memory (bounded) and, for a
# page kept on disk, beside it in the page store (``keep_reach``): the page another process
# kept is compared too.
_REACH: "OrderedDict[tuple, tuple[frozenset, frozenset]]" = OrderedDict()
_REACH_KEPT: set = set()   # those this process put on disk
_REACH_LOCK = threading.Lock()
REACH_MOST = 512


def _reach_key(parts: Any) -> Optional[tuple]:
    try:
        named = dict(parts)
        key = ("access-reach", named["actor"], named["audiences_held"],
               named["audiences_reach"])
    except (TypeError, ValueError, KeyError):
        return None
    return key if all(isinstance(k, str) for k in key) else None


def note_reach(parts: Any, reach: Any) -> None:
    """Remember the values (``permissions.PolicyReach``) behind ``parts``' digests."""
    key = _reach_key(parts)
    if key is None:
        return
    with _REACH_LOCK:
        if key in _REACH:
            _REACH.move_to_end(key)
            return
        _REACH[key] = (frozenset(reach.held), frozenset(reach.denied))
        while len(_REACH) > REACH_MOST:
            _REACH.popitem(last=False)


def keep_reach(state: Any, store: Any, seconds: float) -> None:
    """Keep on disk (``store``: the page store) the values behind ``state``'s digests, for
    ``seconds`` (the kept page's own time), once per process; nothing when unknown."""
    parts = state[0] if isinstance(state, tuple) and state else None
    key = _reach_key(parts) if isinstance(parts, tuple) else None
    if key is None or store is None:
        return
    with _REACH_LOCK:
        got = _REACH.get(key)
        if got is None or key in _REACH_KEPT:
            return
        _REACH_KEPT.add(key)
        if len(_REACH_KEPT) > 4 * REACH_MOST:
            _REACH_KEPT.clear()
    from .page_store import kept_code
    store.put(key, (sorted(got[0]), sorted(got[1])), seconds, code=kept_code())


def _reach_then(parts: Any, store: Any) -> Optional[tuple[frozenset, frozenset]]:
    key = _reach_key(parts)
    if key is None:
        return None
    with _REACH_LOCK:
        got = _REACH.get(key)
    if got is not None or store is None:
        return got
    from .page_store import kept_code
    found = store.get(key, code=kept_code())
    value = found[1] if found is not None else None
    if not (isinstance(value, tuple) and len(value) == 2
            and all(isinstance(v, list) and all(isinstance(p, str) for p in v)
                    for v in value)):
        return None   # unknown or not of this shape: undecidable, the page is refused
    got = (frozenset(value[0]), frozenset(value[1]))
    with _REACH_LOCK:
        _REACH[key] = got
        while len(_REACH) > REACH_MOST:
            _REACH.popitem(last=False)
    return got


def _widened(then: tuple[frozenset, frozenset], now: Any) -> bool:
    """Whether the reader may read now everything they could read under ``then`` (the
    patterns held, the denied patterns within reach), ``now`` a ``PolicyReach``: every
    pattern held then is held now, unless it is an exact key the audience map no longer
    names at all (no record carries it now: nothing to read under it); and no entry within
    the reader's reach denies now what was not denied then (a deny inside a held wildcard,
    or a key that was held now denied: a grant revoked). A wildcard held then and not now
    is always a narrowing."""
    held_then, denied_then = then
    held_now, keys_now = frozenset(now.held), now.keys
    for pattern in held_then - held_now:
        if pattern.endswith("*") or pattern in keys_now:
            return False
    return frozenset(now.denied) <= denied_then


def kept_verdict(now: Any, held: Any, reach_now: Any = None, store: Any = None) -> str:
    """How a kept page's access state ``held`` stands against the reader's state ``now``:
    ``same`` (``same_access``); ``widened``: only the parts that grow with the data moved
    (``MOVING_PARTS``) and what the reader may read now holds everything they could read
    then (``_widened``, the values behind ``held``'s digests from ``note_reach`` /
    ``keep_reach``; ``reach_now``: ``permissions.policy_reach`` of the policy now);
    ``records``: as ``widened``, but the withheld documents' stamp moved too, so the page
    is the reader's only once every record it shows is decided again (as a page another
    code read, ``_ReadByOtherCode``; the documents re-marked are withheld by that
    decision); ``changed``: anything else (a marking, the actor, the exclusion's rule, a
    full reader's flag, the screen's own state, a narrowing, or values not known)."""
    if same_access(now, held):
        return "same"
    a, b = _rule_only(now), _rule_only(held)
    if not (isinstance(a, tuple) and isinstance(b, tuple)) or len(a) != len(b) \
            or len(a) <= MARKS_PART:
        return "changed"
    if any(x != y for i, (x, y) in enumerate(zip(a, b)) if i not in (0, MARKS_PART)):
        return "changed"
    pa, pb = _parts_of(a), _parts_of(b)
    if pa is None or pb is None or set(pa) != set(pb):
        return "changed"
    if any(pa[k] != pb[k] for k in pa if k not in MOVING_PARTS):
        return "changed"
    if any(pa[k] != pb[k] for k in MOVING_PARTS if k in pa):
        then = _reach_then(b[0], store)
        if then is None or reach_now is None or not _widened(then, reach_now):
            return "changed"
    if a[MARKS_PART] == b[MARKS_PART]:
        return "widened"
    if a[MARKS_PART] == "unreadable":
        return "changed"   # the withheld set unreadable now: nothing kept is decided
    return "records"


class AccessAnswer(tuple):
    """An access check's answer (access state, everything shown opens) with ``serves``:
    the kept page's state (the very object) it was checked against and found to serve
    although not the same (``kept_verdict``: widened, or records decided again), else
    None."""

    serves: Any = None
    verdict: Optional[str] = None   # ``kept_verdict``'s, when a kept state was named


def serves_kept(now: Optional[tuple], held: Any) -> bool:
    """Whether an access check's answer ``now`` lets the kept page read under ``held``
    (its access state) be served: everything shown opens, and the state is the same
    (``same_access``) or the check found it serves that very page (``AccessAnswer``)."""
    if now is None or now[1] is not True:
        return False
    return same_access(now[0], held) or getattr(now, "serves", None) is held


def same_answer_access(now: Any, held: Any) -> bool:
    """``same_access`` for an answer kept with (access state, the PLX-issued documents'
    digest) (``InsightsMixin._insight_access``): equal, or ``held`` the state alone as
    code before 11-22 kept it (its marks part then held that digest: ``same_access``)."""
    if now == held:
        return True
    # an answer names no records to decide again: the exclusion set's version must be
    # the one it was read under (``same_access`` alone leaves it to ``_held_good``)
    return isinstance(now, tuple) and len(now) == 2 and same_access(now[0], held) \
        and _set_version(now[0]) == _set_version(held)


class _ReadByOtherCode(tuple):
    """A last good page (when read, the page, the access state) read by another code
    version (``_held_good``), with ``objects``: every record id it shows, each decided for
    the reader again before it is served."""

    objects: frozenset[str]

    def __new__(cls, held: tuple, objects: Iterable[str]) -> "_ReadByOtherCode":
        out = super().__new__(cls, held)
        out.objects = frozenset(objects)
        return out


def _portable_model(value: Any) -> tuple[str, str, Any]:
    """A screen's page as data any code version reads back (``_kept_good_model``): its
    model's name in ``operator_api.models`` and its JSON form."""
    return ("model", type(value).__name__, value.model_dump(mode="json"))


def _kept_good_model(value: Any) -> Any:
    """A last good page as kept on disk (``_portable_model`` in place of the model, the
    code version it was read under last), built again with the code serving it: None when
    it no longer fits that code's model (a field added or changed by a deploy) or is not of
    that shape."""
    if not (isinstance(value, tuple) and len(value) == 4 and isinstance(value[1], tuple)
            and len(value[1]) == 3 and value[1][0] == "model"):
        return None
    model = getattr(m, str(value[1][1]), None)
    from pydantic import BaseModel
    if not (isinstance(model, type) and issubclass(model, BaseModel)):
        return None
    try:
        return (value[0], model.model_validate(value[1][2]), value[2], value[3])
    except ValueError:   # pydantic's ValidationError: the page no longer fits
        return None


# How a record page's margin reads its orders side by side (``WorkspaceBackend._spread``:
# the Ask pool's workers, each as this reader); None: one after another on the page's view.
SPREAD_SECTIONS = ("margin",)   # read beside the Ask pool rather than on a section slot


def on_slots(section: str, ask_workers: Any) -> bool:
    """Whether ``section`` is read on its slot of the section pool: not a section of
    ``SPREAD_SECTIONS`` while the Ask pool has two workers or more. The margin reads each
    order on its own plan run, waiting on the store: spread (``WorkspaceBackend._spread``)
    its orders are read side by side, on a slot one by one. The one rule for the app's
    section request (``_run_section``), the full page's read (``_sections_on_pool``) and
    the sections started after a quick read (``_sections_ahead``): the last two sent the
    margin to a slot anyway, beside the app's own spread read of it, where a large
    customer's ran past the slot's limit (``section_pool.SECTION_SECONDS``), which stops
    the slot for the process's life (live 12-10: a customer's full page took 543 s)."""
    return not (section in SPREAD_SECTIONS and len(ask_workers or ()) >= 2)


PAGE_SPREAD_PRIORITY = 2   # after a question waiting on the Ask pool (priority 1)


PAGE_SPREAD: "contextvars.ContextVar[Optional[Callable[..., list]]]" = contextvars.ContextVar(
    "plx_page_spread", default=None)


def plan_families(kind: str) -> set[str]:
    from operator_api.workspace.object_workspace import plans_for
    return {plan["family"] for plan in plans_for(kind)} if kind else set()


def _count(value: Any) -> int:
    """A non-negative count from a mapping value (anything else is 0)."""
    return value if isinstance(value, int) and not isinstance(value, bool) and value > 0 else 0
