"""One entity per Certificate of Analysis across mail and SharePoint copies
(``biz_sql.certificates_of_analysis`` and ``biz_page.certificates_of_analysis``).

Each captured ``CertificateOfAnalysis`` record is one source copy (a mailbox attachment in
``graph_mail`` or a file in ``sharepoint``), each with its own DOOR v2 ``access_class``.
Merging mail and SharePoint copies in the base table would union their ``audience_keys``
(an AND gate), locking SharePoint readers out of SharePoint COAs whenever another mailbox
or an excluded person also received the same certificate.

Instead:

* The base table ``biz.certificates_of_analysis`` keeps one row per copy (preserving exact
  per-copy permissions and lineage) and stamps a deterministic per-row ``certificate_key``
  from that copy's own stated identity evidence: normalized ``(product_code, lot)`` (else
  ``(product, lot)`` when both are sufficiently specific), deriving its column provenance
  from those cells. Unkeyed certificates carry ``certificate_key = NULL`` and are never
  merged on a guess. No cross-row inspection happens at build time (zero cross-reader
  side-channel).
* ``door.view_ddl`` wraps the guarded per-copy DOOR v2 SELECT in ``wrap_ddl`` so
  ``biz_sql.certificates_of_analysis`` and ``biz_page.certificates_of_analysis`` deduplicate
  strictly over the rows DOOR v2 already admitted to this reader:
  - Per-reader date-conflict disambiguation splits copies sharing a ``certificate_key`` when
    the reader's admitted copies state conflicting non-null ``document_date`` or
    ``manufacture_date`` values (re-tests on different dates stay separate).
  - Representative selection prefers SharePoint over mail, then richest linked handles, then
    non-null dates/supplier, then lowest handle; linked handles coalesce across admitted
    copies; C3 class columns (``record_class``, ``pilot``, ``is_test``) are aggregated with
    one consistent ordering; and both sources appear as lineage (``source_systems``,
    ``copies``, ``copy_handles``).
"""
from __future__ import annotations

import re
from typing import Any, Sequence

VIEW = "certificates_of_analysis"
_ALNUM = re.compile(r"[^0-9a-z]+")
_IDENT = re.compile(r"^[a-z_][a-z0-9_]*$")

# Columns whose non-null values from any admitted copy enrich the representative row
_COALESCE_COLS = (
    "product", "product_code", "lot", "manufacture_date", "document_date", "supplier",
    "customer", "lot_handle", "receipt_line_handle", "product_handle", "supplier_handle",
    "customer_handle", "po_handle", "batch_handle",
)
_CLASS_COLS = frozenset({"record_class", "pilot", "is_test"})

EXTRA_DOCS: dict[str, str] = {
    "copies": "integer: number of copies of this certificate you may read across mail and SharePoint",
    "copy_handles": "list: handles of every admitted copy of this certificate across mail and SharePoint (lineage)",
}

DEDUP_ABOUT = (
    "One row per Certificate of Analysis you may read (mail and SharePoint copies deduplicated "
    "by certificate_key strictly within your own permissions, never leaking or locking out "
    "other readers). Both sources appear in source_systems, copies, and copy_handles; linked "
    "handles coalesce across your admitted copies. Unkeyed certificates and conflicting test "
    "dates stay separate rows."
)


def _ident(name: str, label: str) -> str:
    if not isinstance(name, str) or not _IDENT.fullmatch(name):
        raise ValueError(f"invalid {label}: {name!r}")
    return name


def _norm_alnum(raw: Any) -> str:
    if not isinstance(raw, str):
        return ""
    return _ALNUM.sub("", raw.casefold())


def assign_certificate_keys(rows: Sequence[Any]) -> None:
    """Stamp ``certificate_key`` on each built ``certificates_of_analysis`` ``Row`` strictly
    from that row's own cells (never inspecting other rows, so no cross-reader side-channel):

    * ``product_code`` (>=2 alnum chars) + ``lot`` (>=2 alnum chars) -> ``code:<code>|lot:<lot>``
    * else ``product`` (>=4 alnum chars) + ``lot`` (>=3 alnum chars) -> ``prod:<prod>|lot:<lot>``
    * else ``None`` (unkeyed: stays its own row).

    Date-conflict disambiguation runs per reader inside ``wrap_ddl`` over ``admitted``."""
    for row in rows:
        pc = _norm_alnum(row.values.get("product_code"))
        lt = _norm_alnum(row.values.get("lot"))
        pr = _norm_alnum(row.values.get("product"))
        if len(pc) >= 2 and len(lt) >= 2:
            row.values["certificate_key"] = f"code:{pc}|lot:{lt}"
            row.derive("certificate_key", row, "product_code")
            row.derive("certificate_key", row, "lot")
        elif len(pr) >= 4 and len(lt) >= 3:
            row.values["certificate_key"] = f"prod:{pr}|lot:{lt}"
            row.derive("certificate_key", row, "product")
            row.derive("certificate_key", row, "lot")
        else:
            row.values["certificate_key"] = None


def has_certificate_key(write: Any, src: str) -> bool:
    """Whether ``<src>.certificates_of_analysis`` carries ``certificate_key`` (v5+)."""
    src = _ident(src, "schema")
    return bool(write.execute(
        "SELECT 1 FROM information_schema.columns "
        "WHERE table_schema = %s AND table_name = %s AND column_name = 'certificate_key'",
        (src, VIEW),
    ).fetchone())


def wrap_ddl(dst: str, v: Any, inner_select: str) -> str:
    """Wrap ``door.view_ddl``'s guarded per-copy SELECT in one ``security_barrier`` view
    ``<dst>.certificates_of_analysis`` deduplicating strictly over the reader-admitted rows."""
    dst = _ident(dst, "schema")
    rank = (
        "(CASE WHEN position('sharepoint' in coalesce(c.source_systems, '')) > 0 "
        "THEN 0 ELSE 1 END), "
        "((c.lot_handle IS NOT NULL)::int + (c.product_handle IS NOT NULL)::int + "
        "(c.po_handle IS NOT NULL)::int + (c.supplier_handle IS NOT NULL)::int + "
        "(c.batch_handle IS NOT NULL)::int) DESC, "
        "((c.document_date IS NOT NULL)::int + (c.manufacture_date IS NOT NULL)::int + "
        "(c.supplier IS NOT NULL)::int) DESC, "
        "c.handle ASC"
    )
    class_rank = (
        "CASE c.\"record_class\" WHEN 'real' THEN 0 WHEN 'pilot' THEN 1 "
        "WHEN 'unknown' THEN 2 ELSE 3 END, " + rank
    )
    # Per-reader date-conflict disambiguation over admitted rows only: min <> max ignores NULLs
    # and is true iff >=2 distinct non-null dates exist among this reader's admitted copies.
    gkey_expr = (
        "CASE WHEN nullif(c.certificate_key, '') IS NOT NULL "
        "AND (min(c.document_date) OVER (PARTITION BY c.certificate_key) "
        "IS DISTINCT FROM max(c.document_date) OVER (PARTITION BY c.certificate_key) "
        "OR min(c.manufacture_date) OVER (PARTITION BY c.certificate_key) "
        "IS DISTINCT FROM max(c.manufacture_date) OVER (PARTITION BY c.certificate_key)) "
        "THEN CASE WHEN c.document_date IS NULL AND c.manufacture_date IS NULL "
        "THEN c.handle "
        "ELSE c.certificate_key "
        "|| '|d:' || coalesce(c.document_date::text, '') "
        "|| '|m:' || coalesce(c.manufacture_date::text, '') END "
        "ELSE coalesce(nullif(c.certificate_key, ''), c.handle) END"
    )
    selects: list[str] = []
    out_names: list[str] = []
    for col in v.cols:
        cname = _ident(col.name, "column")
        out_names.append(f'"{cname}"')
        if cname == "source_systems":
            selects.append(
                "(SELECT string_agg(DISTINCT trim(s), ',' ORDER BY trim(s)) "
                "FROM unnest(string_to_array(coalesce(string_agg(c.source_systems, ','), ''), ',')) AS s "
                "WHERE trim(s) <> '') AS \"source_systems\""
            )
        elif cname in _CLASS_COLS:
            selects.append(
                f'(array_agg(c."{cname}" ORDER BY {class_rank}))[1] AS "{cname}"'
            )
        elif cname in _COALESCE_COLS:
            selects.append(
                f'(array_agg(c."{cname}" ORDER BY {rank}) '
                f'FILTER (WHERE c."{cname}" IS NOT NULL))[1] AS "{cname}"'
            )
        else:
            selects.append(f'(array_agg(c."{cname}" ORDER BY {rank}))[1] AS "{cname}"')

    selects.extend([
        f"(array_agg(c.handle ORDER BY {rank}))[1] AS handle",
        "(SELECT coalesce(array_agg(DISTINCT w ORDER BY w), '{}'::text[]) "
        "FROM unnest(string_to_array(coalesce(string_agg("
        "nullif(array_to_string(c.withheld, ','), ''), ','), ''), ',')) AS w "
        "WHERE w <> '') AS withheld",
        "count(*)::integer AS copies",
        "array_agg(c.handle ORDER BY c.handle) AS copy_handles",
    ])
    out_names.extend(["handle", "withheld", "copies", "copy_handles"])
    return (
        f"CREATE VIEW {dst}.{VIEW} WITH (security_barrier) AS "
        f"WITH admitted AS ({inner_select}), "
        f"dated AS (SELECT c.*, ({gkey_expr}) AS _gkey FROM admitted c), "
        f"grouped AS (SELECT c._gkey, "
        + ", ".join(selects)
        + " FROM dated c GROUP BY 1"
        f") SELECT " + ", ".join(out_names) + " FROM grouped"
    )
