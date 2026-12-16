"""A RACI matrix of real size for prompt-size checks (no Postgres): ``matrix_of(rows)`` builds an
``org_raci.Matrix`` shaped like Luis's matrix of 12-15 (148 activities in 23 areas, 24 people,
actions of about 46 characters, two people doing and one or two deciding most activities, up to
a dozen told) from made-up names, never real ones."""
from __future__ import annotations

from operating import org_raci as o

# measured 12-15 on Luis's matrix: the full index form (R, A and I) was 14,770 characters
# and the R-and-A form 12,772; the fixture of the same row count is at least as long in both
# (the size test asserts it)
REAL_ROWS, REAL_FULL_INDEX, REAL_COMPACT_INDEX = 148, 14770, 12772
PEOPLE = [f"Name{n:02d} Surname{n:02d}" for n in range(24)]


def matrix_of(rows: int = REAL_ROWS) -> o.Matrix:
    def cell(text: str, picks: list[int]) -> o.Cell:
        return o.Cell(text, tuple(o.Holder(f"id-{p}", PEOPLE[p], "model", "test") for p in picks))
    out = []
    for n in range(rows):
        area = f"Area number {n % 23:02d}"
        action = f"Do the step {n:03d} of the process, per the procedure"[:46]
        told = [(n + k) % 24 for k in range(n % 5)]
        out.append(o.Row(f"raci-{n:010d}", n + 2, area, f"Screen {n % 7}", action, "Stated",
                         "V1 1:00", "", cells={
                             "r": cell("Doer role", [n % 24, (n + 1) % 24]),
                             "a": cell("Decider role", [(n + 2) % 24] if n % 3 else [n % 24, (n + 1) % 24]),
                             "c": cell("", []), "i": cell("Told role", told)}))
    return o.Matrix(1, "matrix.csv", "2026-12-15", "2026-12-15T12:00:00", "Tester", out,
                    ordinal=1)
