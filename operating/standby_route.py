"""Where the Ask's reads run: the hot standby when it answers as a replica, else the primary.

A heavy read is protected against by where it runs, never by a limit.
``plx.sql``, ``plx.search`` and ``plx.open`` read through this module's choice
(``operating.ontology_tools_sql._lent``). There is no lag threshold that refuses or cuts:
the standby is used whenever it is a reachable replica, and each result says whether it came
from the standby and as of when (the replay time of the very connection that read it); when
the standby cannot be used the primary is read and the result says so and why.

``PLX_WARM_STANDBY_DSN`` is the one setting naming the standby (the warm-up's, the Ask's):
``operator_api.standby_reads`` imports it from here."""
from __future__ import annotations

import logging
import os
import threading
import time
from typing import Any, Mapping, Optional

LOG = logging.getLogger("operating.standby_route")
DSN_ENV = "PLX_WARM_STANDBY_DSN"
# how long a probe's answer is trusted (a failed one backs off up to FAIL_PROBE_SECONDS
# so an unreachable standby never stalls concurrent readers every 10 s)
PROBE_SECONDS = 10.0
FAIL_PROBE_SECONDS = 60.0
_LOCK = threading.Lock()
_PROBED: dict[str, tuple[float, Optional[str], int]] = {}   # dsn -> (at, reason, fail_streak)
_PROBING: set[str] = set()


def standby_dsn(environ: Optional[Mapping[str, str]] = None) -> Optional[str]:
    value = str((os.environ if environ is None else environ).get(DSN_ENV, "")).strip()
    return value or None


def keys_on_primary(environ: Optional[Mapping[str, str]] = None) -> Optional[str]:
    """Why a read that may open sealed message text cannot run on the standby, or None: comms
    keys are loaded only on the primary (``plx_aead`` refuses them on a server in recovery), so
    while any comms column takes part (``comms.keys_needed``) these reads stay there."""
    from operating.crypto import comms
    if comms.keys_needed(environ):
        return ("sealed message text opens only on the primary (keys are never loaded on a "
                "standby)")
    return None


def _probe(dsn: str) -> Optional[str]:
    """None when ``dsn`` answers as a replica, else why not (said in the result)."""
    import psycopg
    timeout = 1 if "host=/" in dsn else 3
    try:
        with psycopg.connect(dsn, autocommit=True, connect_timeout=timeout) as conn:
            (recovering,) = conn.execute("SELECT pg_is_in_recovery()").fetchone()
        return None if recovering else "the standby is not in recovery (promoted)"
    except Exception as exc:  # noqa: BLE001 - said in the result, logged by type
        LOG.warning("standby unreachable: %s", type(exc).__name__)
        return f"the standby could not be reached ({type(exc).__name__})"


def route(primary: str, environ: Optional[Mapping[str, str]] = None,
          probe: Any = None, clock: Any = time.monotonic) -> tuple[str, Optional[str]]:
    """(the DSN to read, why it is the primary): the standby with None when it answers as a
    replica; else ``primary`` with the reason (no standby set, unreachable, promoted)."""
    standby = standby_dsn(environ)
    if not standby or standby == primary:
        return primary, "no standby is set for the Ask's reads"
    why_keys = keys_on_primary(environ)
    if why_keys:
        return primary, why_keys
    now = clock()
    with _LOCK:
        held = _PROBED.get(standby)
        ttl = PROBE_SECONDS
        if held is not None and held[1] is not None and probe is None:
            # Back off repeated failures on live probes: 10s -> 30s -> 60s
            ttl = min(FAIL_PROBE_SECONDS, PROBE_SECONDS * (3 ** min(held[2], 2)))
        stale = held is None or now - held[0] > ttl
        if stale and standby not in _PROBING:
            _PROBING.add(standby)
            do_probe = True
        else:
            do_probe = False
    if do_probe:
        # When a live probe already knows this standby is unreachable, refresh it asynchronously
        # so live user requests never stall for 1-3 s every backoff window waiting on a dead socket.
        if probe is None and held is not None and held[1] is not None:
            def _bg_probe(prev_streak: int) -> None:
                try:
                    why_bg = _probe(standby)
                    streak_bg = 0 if why_bg is None else (prev_streak + 1)
                    with _LOCK:
                        _PROBED[standby] = (clock(), why_bg, streak_bg)
                finally:
                    with _LOCK:
                        _PROBING.discard(standby)
            threading.Thread(target=_bg_probe, args=(held[2],), name="standby-probe", daemon=True).start()
            return primary, held[1]
        try:
            why = (probe or _probe)(standby)
            streak = 0 if why is None else ((held[2] + 1) if held is not None else 1)
            held = (clock(), why, streak)
            with _LOCK:
                _PROBED[standby] = held
        finally:
            with _LOCK:
                _PROBING.discard(standby)
    elif held is None:
        # Another thread is doing the very first probe; fall back to primary immediately
        return primary, "the standby is being checked"
    return (standby, None) if held[1] is None else (primary, held[1])


def failed(standby: str, why: str, clock: Any = time.monotonic) -> None:
    """A read on the standby could not even start (its connection failed): the primary is
    used until the next probe."""
    with _LOCK:
        prev = _PROBED.get(standby)
        streak = (prev[2] + 1) if prev is not None else 1
        _PROBED[standby] = (clock(), f"the standby could not be reached ({why})", streak)


def reset() -> None:
    with _LOCK:
        _PROBED.clear()
        _PROBING.clear()
