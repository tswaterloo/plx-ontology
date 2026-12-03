"""The operator a guarded communications view (and the row-level policy, ``rls.comms_rule``)
tests a row's unit with (split from ``business_comms``, which re-exports every name)."""
from __future__ import annotations

from typing import Any


# How a guarded communications view (and the row-level policy, ``rls.comms_rule``) tests a
# row's unit against the units the reader holds: ``unit <@ <held units as int4multirange>``,
# the builtin element-in-multirange test (a binary search of the ranges) under an operator of
# its own whose planner estimate is ``neqsel``'s constant for an operator with no negator
# (0.995) and that no index serves. The view's rule was ``unit = ANY(ARRAY(<held units>))``:
# the planner sized it at a few hundred rows whatever the reader holds (an InitPlan's array is
# unknown at plan time), so it read the (unit, received_at) index into a bitmap beside every
# other index of a statement, and for a reader holding every unit (the owner: 4,955 units, all
# 3.3M mails) that bitmap was the whole table at every scan of the view: 190 ms per lateral
# probe, 0.68-0.91M heap blocks per statement, nested loops re-reading the view per outer row
# because it looked small (12-03 replay of the owner's real plx.sql statements on the standby:
# 16-25 s). The rows are the same: a row's unit inside the reader's held units.
GUARD_SCHEMA = "plx_guard"
UNIT_FN = f"{GUARD_SCHEMA}.unit_held(integer, int4multirange)"
UNIT_OP = f"OPERATOR({GUARD_SCHEMA}.<@)"


def ensure_unit_op(write: Any) -> None:
    """``UNIT_OP``, its function and schema, made when missing (a superuser's statement: the
    ``plx_no_code`` trigger refuses anyone else; whoever makes the guarded views is one). No
    reader needs a grant: a view's operator is resolved when the view is made."""
    if write.execute("SELECT 1 FROM pg_catalog.pg_operator WHERE oprname = '<@' AND "
                     "oprnamespace = to_regnamespace(%s) AND oprleft = 'integer'::regtype AND "
                     "oprright = 'int4multirange'::regtype", (GUARD_SCHEMA,)).fetchone():
        return
    write.execute(f"CREATE SCHEMA IF NOT EXISTS {GUARD_SCHEMA}")
    write.execute(f"REVOKE ALL ON SCHEMA {GUARD_SCHEMA} FROM PUBLIC")
    write.execute(f"CREATE OR REPLACE FUNCTION {UNIT_FN} RETURNS boolean LANGUAGE internal "
                  "IMMUTABLE STRICT PARALLEL SAFE AS 'elem_contained_by_multirange'")
    write.execute(f"CREATE OPERATOR {GUARD_SCHEMA}.<@ (LEFTARG = integer, RIGHTARG = "
                  f"int4multirange, FUNCTION = {UNIT_FN.split('(')[0]}, RESTRICT = neqsel)")
