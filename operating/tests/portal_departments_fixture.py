"""A Portal ``app_department`` catalogue for tests (operating.portal_departments).

Test data only: the product reads the Portal's own rows from the source mirror. ``mirror``
writes these rows into a source-mirror-shaped SQLite so the real reader is exercised."""
from __future__ import annotations

import json
from pathlib import Path
import sqlite3
from typing import Iterable, Mapping

from operating import portal_departments

ROWS = tuple({"id": f"dept-{code.lower()}", "code": code, "name": name, "is_active": True}
             for code, name in (
    ("ACCTMGMT", "Account Management"), ("ARTWORK", "Artwork"), ("COMPOUND", "Compounding"),
    ("EXEC", "Executive"), ("FIN", "Finance"), ("HR", "Human Resources"), ("IT", "IT"),
    ("MAINT", "Maintenance"), ("OPS", "Operations"), ("PROC", "Procurement"),
    ("PROD", "Production"), ("QA", "Quality Assurance"), ("QC", "Quality Control"),
    ("QUALITY", "Quality"), ("RND", "Product Development"),
    ("SALES", "Sales & Business Development"), ("SHIP", "Shipping"), ("SOURCING", "Sourcing"),
    ("QA_ESCALATION", "QA Escalation"), ("WH", "Warehouse")))
CATALOGUE = portal_departments.Catalogue.from_rows(ROWS, source="fixture:app_department")


def provider() -> portal_departments.Catalogue:
    return CATALOGUE


def mirror(state: Path, rows: Iterable[Mapping] = ROWS, *, captured: bool = True) -> Path:
    """``<state>/case-runtime/source-mirror.sqlite`` holding ``rows`` as ``public.app_department``."""
    path = portal_departments.mirror_path(state)
    path.parent.mkdir(parents=True, exist_ok=True)
    conn = sqlite3.connect(path)
    with conn:
        conn.execute("CREATE TABLE IF NOT EXISTS relation_state (relation TEXT PRIMARY KEY, "
                     "columns_json TEXT, last_full_traversal_at TEXT, last_refresh_at TEXT)")
        conn.execute("CREATE TABLE IF NOT EXISTS row_current (relation TEXT, key_json TEXT, "
                     "run_index INTEGER, row_json TEXT, missing_from_source_since TEXT, "
                     "deleted_in_source TEXT)")
        conn.execute("DELETE FROM row_current WHERE relation = ?", (portal_departments.RELATION,))
        conn.execute("DELETE FROM relation_state WHERE relation = ?",
                     (portal_departments.RELATION,))
        if captured:
            conn.execute("INSERT INTO relation_state VALUES (?, ?, ?, ?)",
                         (portal_departments.RELATION, '["code","id","is_active","name"]',
                          "2026-12-10T01:00:00Z", "2026-12-10T01:00:00Z"))
            for i, row in enumerate(rows):
                conn.execute("INSERT INTO row_current VALUES (?, ?, ?, ?, NULL, NULL)",
                             (portal_departments.RELATION, json.dumps([row.get("id")]), i,
                              json.dumps(dict(row))))
    conn.close()
    return path


_PATCH = None


def install() -> None:
    """For a test module's ``setUpModule``: every catalogue read in the process (the default
    and any state directory's provider) answers ``CATALOGUE``. ``uninstall`` in
    ``tearDownModule``."""
    from unittest import mock
    global _PATCH
    if _PATCH is None:
        _PATCH = mock.patch.object(portal_departments, "provider",
                                   lambda state_dir=None: provider)
        _PATCH.start()


def uninstall() -> None:
    global _PATCH
    if _PATCH is not None:
        _PATCH.stop()
        _PATCH = None
