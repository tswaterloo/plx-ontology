"""The learning ledger's lessons into each person's memory (``operator_api.memory``), from the
offline distil job: thumbs and corrections on Ask answers become core-memory facts and
preferences the Ask reads (``operating.learning``: a corrected answer is a ``fact`` lesson,
answers rated up or down by system a ``source`` preference, draft style a preference).

``operating`` never imports ``operator_api`` (tools/layer_contract.py): this module registers
the writer on ``learning.MEMORY_FACTORY`` and runs the learning command line.

**Whose memory.** A lesson is per person (the Entra object id). Memory items are keyed by
the reader key the person's own Ask sessions use (``Reader.key``: their principals), which
an object id alone does not rebuild (it carries their groups), so the writer takes the key
the person's own memory already uses (``memory.log``/``memory.item`` rows whose key names
``employee:<oid>``; exactly one, or the newest when their groups changed) and writes nothing
for a person who has never used the Ask (``no_reader_key``). The memory store applies its
own exclusion, finance and pay checks on every write (``Memory.remember``); the learning
ledger already dropped excluded people and finance signals before (fail closed both ways).

    python3 -m operator_api.learning_memory distil --state-dir DIR [--store STORE]

``distil`` also writes each recorded meeting's action items into their owners' memory as
commitments (``meeting_commitments``: ``operating.meeting_followup.commitments``).
"""

from __future__ import annotations

import os
import sys
from typing import Any, Callable, Optional, Sequence

from operating import learning

DSN_ENV = "PLX_PG_DSN"


class OfflineWriter:
    """``remember_for(person_oid, **item)`` over a ``Memory``: the item under the reader key
    the person's memory uses (module doc), None when they have none or it is refused."""

    def __init__(self, memory: Any, keys: Optional[Callable[[str], Optional[str]]] = None
                 ) -> None:
        self.memory = memory
        self._keys = keys or self._key_from_memory
        self.skipped: dict[str, int] = {}

    def _key_from_memory(self, oid: str) -> Optional[str]:
        like = f"%employee:{oid}%"
        with self.memory.connect() as conn:
            rows = conn.execute(
                "SELECT reader, max(at) FROM (SELECT reader, at FROM memory.log WHERE reader "
                "LIKE %s UNION ALL SELECT reader, at FROM memory.item WHERE reader LIKE %s) x "
                "GROUP BY reader ORDER BY max(at) DESC", (like, like)).fetchall()
        for key, _at in rows:
            if learning.person_id(key) == oid:
                return str(key)
        # Fall back to canonical employee:<oid> for known staff in biz.staff (matching
        # live memory.item reader keys) when they have not logged an Ask turn yet, so
        # distilled lessons from replies/drafts still reach their memory.
        try:
            with self.memory.connect() as conn:
                staff_rows = conn.execute(
                    "SELECT person_id FROM biz.staff WHERE lower(person_id) = lower(%s) LIMIT 1",
                    (oid,)).fetchall()
            for row in staff_rows:
                if row and str(row[0]).lower() == oid.lower():
                    return f"employee:{oid.lower()}"
        except Exception:  # noqa: BLE001 - biz.staff absent in scratch memory-only DBs
            pass
        return None

    def remember_for(self, person: str, **item: Any) -> Optional[int]:
        oid = learning.person_id(person)
        if not oid or "employee:" in oid or "," in oid:
            self.skipped["not_a_person_id"] = self.skipped.get("not_a_person_id", 0) + 1
            return None
        try:
            key = self._keys(oid)
        except Exception:  # noqa: BLE001 - the memory unreadable: nothing written
            key = None
        if not key:
            self.skipped["no_reader_key"] = self.skipped.get("no_reader_key", 0) + 1
            return None
        from operator_api.memory import KeyReader
        return self.memory.remember(KeyReader(key), **item)


def factory(environ: Optional[dict] = None) -> Optional[Callable[[], Any]]:
    """The ``learning.MEMORY_FACTORY`` for this process: the memory over the env DSN, None
    when no Postgres is configured or the memory store is not deployed."""
    env = os.environ if environ is None else environ
    dsn = env.get(DSN_ENV)
    if not dsn:
        return None

    def make() -> Any:
        from operator_api.memory import Memory
        return OfflineWriter(Memory.for_dsn(dsn, sync=True))
    return make


def meeting_commitments(state_dir: Any, make: Optional[Callable[[], Any]] = None
                        ) -> dict[str, Any]:
    """Each recorded meeting's action items into their owners' memory
    (``operating.meeting_followup.commitments``: the meeting switch, memory's own checks),
    with this module's writer; ``not_configured`` without Postgres, a failure said."""
    make = make or factory()
    if make is None:
        return {"status": "not_configured"}
    from operating import meeting_followup as mf
    try:
        return mf.commitments(mf.FollowUps(state_dir), make())
    except Exception as exc:  # noqa: BLE001 - said in the job's output
        return {"status": "failed", "reason": type(exc).__name__}


def main(argv: Sequence[str] | None = None) -> int:
    learning.MEMORY_FACTORY = factory()
    code = learning.main(argv)
    args = list(sys.argv[1:] if argv is None else argv)
    if args[:1] == ["distil"] and "--state-dir" in args:
        import json
        state_dir = args[args.index("--state-dir") + 1]
        print(json.dumps({"meeting_commitments": meeting_commitments(state_dir)}))
    return code


if __name__ == "__main__":
    sys.exit(main())
