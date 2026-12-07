"""First-class work & tracker views: ``biz.sharepoint_list_items`` and
``biz.mission_control_items``.

Registered by ``operating.pg.business_views`` after ``business_views_chain_extra``
(import ``business_views``, never this module first).

Security & ACL parity with ``biz.records``:
- Every record keeps its exact ``audience_key`` (per-list SharePoint ACL, per-project MC
  ACL, per-plan Planner ACL), version markings, and column markings (PII / finance).
- Records whose handle scheme is outside ``BUSINESS_SCHEMES`` (``sharepoint-list://``,
  ``planner-task://``) carry ``access_classes.FULL_KEY`` in their row audience, matching
  ``operating.pg.generic_records`` identically so non-full readers never gain extra reach.
- ``MCTask`` and ``MCApproval`` are in ``document_marks.DOCUMENT_TYPES``, so
  ``business_views_access._resolved_rows`` automatically resolves document marks and
  people exclusions (``OWNER_KEY``) through the Door.
- ``covers=False`` keeps all source types in ``biz.records`` as well so existing generic
  queries and ``records_search`` keep working unchanged.
"""
from __future__ import annotations

import datetime as dt
import json
import re
from typing import Any, Iterator, Mapping, Sequence
from urllib.parse import unquote

from operating.pg import access_classes as ac
from operating.pg.business_views import (
    BUSINESS_SCHEMES, Cell, Reader, Rec, Row, Thing, _binds, _marks, _marks_size,
    _text, pick, to_date, view,
)

SHAREPOINT_LIST_SCHEMES = ("sharepoint-list",)
WORK_ITEM_SCHEMES = ("mc", "planner-task")

SP_LIST_PROPS = (
    "id", "created_date_time", "last_modified_date_time",
    "created_by", "last_modified_by", "web_url",
    "parent_reference_site_id", "sharepoint_ids_list_id", "fields",
)
EXPENSE_RECEIPT_PROPS = (
    "title", "vendor", "doc_date", "amount", "currency", "category",
    "status", "paid_by", "tax_year", "list_id", "web_url",
    "created_by", "created_date_time", "last_modified_by", "last_modified_date_time",
)
VENDOR_INVOICE_PROPS = (
    "title", "vendor", "invoice_date", "amount", "currency", "category",
    "status", "description", "email_from", "list_id", "web_url",
    "created_by", "created_date_time", "last_modified_by", "last_modified_date_time",
)

MC_PROJECT_PROPS = (
    "project_id", "name", "owner", "health", "status", "target",
    "description", "retired_in_mc",
)
MC_TASK_PROPS = (
    "task_id", "title", "description", "stage", "bucket", "priority",
    "assignee", "reporter", "accountable_owner",
    "created_at", "updated_at", "completed_at", "estimate", "due_date",
)
MC_APPROVAL_PROPS = (
    "gate_id", "task_id", "status", "reason",
    "requested_by", "requested_at", "decided_by", "decided_at",
    "requested_runtime", "workbench_intent_id",
)
PLANNER_TASK_PROPS = (
    "id", "plan_id", "plan_title", "group_id", "bucket_id", "bucket_name",
    "title", "description", "percent_complete", "priority",
    "start_at", "due_at", "completed_at", "created_at",
    "created_by", "completed_by", "assignees", "checklist",
)

_SP_NOISE_KEYS = frozenset({
    "attachments", "contenttype", "edit", "linktitle", "linktitlenomenu",
    "linkfilename", "linkfilenamenomenu", "itemchildcount", "folderchildcount",
    "docicon", "_uiversionstring", "_complianceflags", "_compliancetag",
    "_compliancetagwrittentime", "_compliancetaguserid", "appauthorlookupid",
    "appeditorlookupid", "_isrecord", "authorlookupid", "editorlookupid",
    "id", "created", "modified",
})
_SITE_RE = re.compile(r"/sites/([^/?#]+)", re.I)
_LISTS_RE = re.compile(r"/Lists/([^/?#]+)", re.I)
_HOST_PATH_RE = re.compile(r"^https?://[^/]+/(.+)$", re.I)
_PLANNER_PRIORITY = {
    "0": "urgent", "1": "urgent", "2": "urgent",
    "3": "important", "4": "important",
    "5": "medium", "6": "medium", "7": "medium",
    "8": "low", "9": "low", "10": "low",
}


def _people_excluded_covered_ver(rd: Reader) -> int | None:
    """The people-exclusion ``covered_ver`` watermark (``generic_views.UNDECIDED`` /
    ``generic_records.py`` parity): non-business scheme records (``sharepoint-list://``,
    ``planner-task://``) are served only when ``v.ver <= covered_ver``. Returns ``None``
    (fail closed: skip all non-business rows) when the state table/row is absent, empty,
    or unreadable."""
    def _read() -> int | None:
        conn = getattr(rd, "conn", None)
        if conn is None:
            return None
        try:
            if getattr(conn, "_pg", None) is not None or type(conn).__module__.startswith("psycopg"):
                reg = conn.execute("SELECT to_regclass('ontology.people_excluded_state')").fetchone()
                if not reg or reg[0] is None:
                    return None
            row = conn.execute(
                "SELECT min(covered_ver) FROM ontology.people_excluded_state "
                "WHERE exclusion IS NOT NULL AND exclusion <> ''"
            ).fetchone()
            val = row[0] if row else None
            return int(val) if val is not None else None
        except Exception:  # noqa: BLE001 - fail closed when exclusion state is absent/unreadable
            return None
    return rd.memo("people_excluded_covered_ver", _read)


def _work_records(
    rd: Reader,
    object_type: str,
    props: Sequence[str],
    schemes: Sequence[str],
) -> dict[str, Rec]:
    """Read held records of ``object_type`` whose current version handle scheme is in
    ``schemes`` (same removal, hidden, authority-sort, and ``covered_ver`` rules as
    ``Reader.records`` + ``generic_records``)."""
    gone = rd.removed(object_type) | rd.hidden()
    scheme_set = set(schemes)
    non_biz_schemes = scheme_set - set(BUSINESS_SCHEMES)
    covered_ver: int | None = None
    if non_biz_schemes:
        covered_ver = _people_excluded_covered_ver(rd)
        if covered_ver is None and not (scheme_set & set(BUSINESS_SCHEMES)):
            # Fail closed: every requested scheme is non-business and exclusion watermark is absent
            return {}
    out: dict[str, Rec] = {}
    pool: dict[Any, Any] = {}
    same = pool.setdefault
    rows = rd._rows(
        "SELECT o.object_id, o.binding_id, o.audience_key, v.ver, v.l1_handle, v.markings AS vm, "
        "COALESCE(s.lineage, v.lineage) AS lineage, f.property, f.field_path, c.value, "
        "c.value_num, c.currency, k.authority_rank, k.markings AS km, k.unit, k.tax_basis "
        "FROM objects o JOIN object_versions v ON v.object_id = o.object_id "
        "AND v.superseded_at IS NULL "
        "JOIN value_sources s ON s.ver = v.ver AND s.superseded_at IS NULL "
        "CROSS JOIN LATERAL (SELECT c.value, c.value_num, c.currency, c.field, c.kind "
        "FROM value_cells c WHERE c.src = s.src OFFSET 0) c "
        "JOIN value_fields f ON f.field = c.field "
        "JOIN value_kinds k ON k.kind = c.kind "
        f"WHERE o.object_type = :t AND f.property IN ({_marks('p', props)})",
        {"t": object_type, **_binds("p", props)},
    )
    for row in rows:
        oid = row["object_id"]
        if oid in gone:
            continue
        handle = row["l1_handle"]
        scheme = handle.split("://", 1)[0] if isinstance(handle, str) and "://" in handle else ""
        if scheme not in scheme_set:
            continue
        if scheme not in BUSINESS_SCHEMES:
            ver = row["ver"]
            if covered_ver is None or ver is None or int(ver) > covered_ver:
                continue
        rec = out.get(oid)
        if rec is None:
            rec = out[oid] = Rec(oid, object_type, row["binding_id"] or "",
                                 row["audience_key"] or "")
        handle = same(handle, handle)
        rec.handles[handle] = same(row["vm"] or "[]", row["vm"] or "[]")
        lineage = row["lineage"]
        if lineage:
            lineage = same(lineage, lineage)
            rec.lineages.add(lineage)
        rec.cells.setdefault(same(row["property"], row["property"]), []).append(Cell(
            row["value"], row["value_num"], same(row["currency"], row["currency"]),
            same(row["field_path"] or "", row["field_path"] or ""),
            row["authority_rank"] if row["authority_rank"] is not None else 1 << 30,
            same(row["km"] or "[]", row["km"] or "[]"), handle,
            same(row["unit"], row["unit"]), same(row["tax_basis"], row["tax_basis"]),
            lineage,
        ))
    for rec in out.values():
        for cells in rec.cells.values():
            cells.sort(key=lambda c: (c.rank, _marks_size(rec.handles.get(c.handle, "")),
                                      c.field_path, c.handle, str(c.value)))
    return out


def _apply_scheme_acl(row: Row, rec: Rec) -> None:
    """Enforce ``generic_records`` parity on every row:
    1. Always propagate every current version's markings (``v.markings``) into ``row.marks``
       so whole-record markings (e.g. ``ExpenseReceipt`` ``["finance","pii"]`` or
       ``VendorInvoiceEntry`` ``["finance"]``) are never dropped even if a column packs
       values directly.
    2. For any handle scheme outside ``BUSINESS_SCHEMES`` (``sharepoint-list://``,
       ``planner-task://``), require ``access_classes.FULL_KEY`` beside ``audience_key``."""
    for h, vm in rec.handles.items():
        if vm:
            row.marks.add(vm)
        scheme = h.split("://", 1)[0] if "://" in h else ""
        if scheme and scheme not in BUSINESS_SCHEMES:
            row.audience.add(ac.FULL_KEY)


def _to_timestamp(raw: Any) -> dt.datetime | None:
    text = _clean_scalar(raw)
    if not text:
        return None
    if text.endswith("Z"):
        text = text[:-1] + "+00:00"
    try:
        parsed = dt.datetime.fromisoformat(text)
    except ValueError:
        d = to_date(text)
        if d is None:
            return None
        return dt.datetime(d.year, d.month, d.day, tzinfo=dt.timezone.utc)
    if parsed.tzinfo is None:
        return parsed.replace(tzinfo=dt.timezone.utc)
    return parsed


def _clean_scalar(raw: Any) -> str | None:
    text = _text(raw)
    if text is None:
        return None
    if text.casefold() in ("none", "null", "—", "-"):
        return None
    return text


def _person_text(raw: Any) -> str | None:
    """Extract a readable display name / email from Graph user JSON or plain text."""
    if raw is None:
        return None
    val = raw
    if isinstance(val, str):
        s = val.strip()
        if not s or s.casefold() in ("none", "null"):
            return None
        if s.startswith("{") or s.startswith("["):
            try:
                val = json.loads(s)
            except ValueError:
                return s
        else:
            return s
    if isinstance(val, dict):
        user = val.get("user") if isinstance(val.get("user"), dict) else val
        for k in ("displayName", "name", "email", "userPrincipalName", "LookupValue", "title"):
            v = _clean_scalar(user.get(k))
            if v:
                return v
        return None
    if isinstance(val, list):
        parts = [p for item in val if (p := _person_text(item))]
        return ", ".join(dict.fromkeys(parts)) or None
    return _clean_scalar(val)


def _decode_sp_segment(seg: str | None) -> str | None:
    if not seg:
        return None
    decoded = " ".join(unquote(seg).replace("_x0020_", " ").split()).strip()
    return decoded or None


def _sp_site_and_list(web_url: str | None, handle: str | None) -> tuple[str | None, str | None, str | None]:
    """Return ``(site, list_name, item_id)`` parsed from SharePoint ``web_url`` and ``handle``."""
    site: str | None = None
    list_name: str | None = None
    item_id: str | None = None
    if web_url:
        ms = _SITE_RE.search(web_url)
        if ms:
            site = _decode_sp_segment(ms.group(1))
        ml = _LISTS_RE.search(web_url)
        if ml:
            list_name = _decode_sp_segment(ml.group(1))
        else:
            mp = _HOST_PATH_RE.match(web_url)
            if mp:
                segs = [s for s in mp.group(1).split("/") if s]
                if segs and segs[0].lower() == "sites" and len(segs) >= 3:
                    list_name = _decode_sp_segment(segs[2])
                elif len(segs) >= 2:
                    if site is None:
                        site = _decode_sp_segment(segs[0])
                    list_name = _decode_sp_segment(segs[-2])
    if handle and handle.startswith("sharepoint-list://"):
        body = handle.split("://", 1)[1].split("@", 1)[0]
        parts = body.split("/")
        if len(parts) >= 3:
            item_id = unquote(parts[-1]).strip() or None
    return site, list_name, item_id


def _unpack_sp_fields(raw: Any) -> dict[str, Any]:
    """Parse ``SharePointListItem.fields`` into a flat dict with SharePoint internal noise removed."""
    if raw is None:
        return {}
    obj = raw
    if isinstance(obj, str):
        try:
            obj = json.loads(obj)
        except ValueError:
            return {}
    if not isinstance(obj, dict):
        return {}
    out: dict[str, Any] = {}
    for k, v in obj.items():
        ks = str(k)
        low = ks.lower()
        if low.startswith("@odata.") or low in _SP_NOISE_KEYS:
            continue
        if v is None or v == "":
            continue
        out[ks] = v
    return out


def _pick_ci(mapping: Mapping[str, Any], candidates: Sequence[str]) -> Any:
    """Case- and space/encoding-normalized lookup across a SharePoint item's unpacked fields."""
    if not mapping:
        return None
    normed = {
        re.sub(r"[^a-z0-9]+", "", k.replace("_x0020_", " ").lower()): v
        for k, v in mapping.items()
    }
    for cand in candidates:
        key = re.sub(r"[^a-z0-9]+", "", cand.lower())
        if key in normed and normed[key] not in (None, ""):
            return normed[key]
    return None


def _pack_jsonb(data: Mapping[str, Any]) -> str:
    return json.dumps(data, ensure_ascii=False, sort_keys=True, default=str)


def _read_clean(row: Row, cell: Cell | None, column: str, value: Any, rec: Rec) -> None:
    """Record ``value`` on ``row`` citing ``cell`` when both are present. When ``value`` is
    derived without a source ``cell`` (e.g. ``item_id`` parsed from handle, or fallback
    ``list_name``), preserve ``value`` directly instead of overwriting with ``None``."""
    if value is None:
        row.read(None, column)
    elif cell is None:
        row.values[column] = value
    else:
        row.read(cell, column, value, rec=rec)


def _merge_col_marks(row: Row, column: str, cells: Sequence[Cell]) -> None:
    """Attach the union of every source cell's markings to ``column`` as canonical compact
    JSON matching ``ontology.store_ddl.MARKING_SETS`` (no spaces after commas) so Door v2
    recognizes the marking set for every authorized reader including the Owner."""
    marks: set[str] = set()
    for c in cells:
        if c is not None and c.marks and c.marks != "[]":
            try:
                marks.update(m for m in json.loads(c.marks) if isinstance(m, str) and m)
            except ValueError:
                pass
    if marks:
        row.col_marks[column] = json.dumps(sorted(marks), separators=(",", ":"))


# why its rows carry no record class (contract C3)
@view(
    "sharepoint_list_items",
    "Every captured SharePoint list item (SharePointListItem, ExpenseReceipt, "
    "VendorInvoiceEntry) with its decoded list_name, site, item_id, title, status, owner, "
    "assigned_to, due_date, created_at, updated_at, web_url, and flat unpacked fields JSONB. "
    "Reader-scoped by exact per-list SharePoint ACL and people exclusions. Query this view "
    "FIRST for SharePoint lists, trackers, schedules, attendance logs, QA/QC logs, "
    "warehouse tasks, bug trackers, and expense/invoice lists instead of raw records.",
    [
        ("list_id", "text", "SharePoint list GUID"),
        ("list_name", "text", "decoded SharePoint list name (e.g. 'Daily Attendance', "
         "'QAQC Task Schedule', 'WH Tasks')"),
        ("site", "text", "SharePoint site name"),
        ("item_id", "text", "item id within the list"),
        ("item_type", "text", "ontology type: SharePointListItem, ExpenseReceipt, or "
         "VendorInvoiceEntry"),
        ("title", "text", "item title (Title field or display label)"),
        ("status", "text", "item status / state when stated"),
        ("owner", "text", "item owner, submitter, or creator display name"),
        ("assigned_to", "text", "assignee / person named on the item, when stated"),
        ("due_date", "date", "due, target, scheduled, or document date, when stated"),
        ("created_at", "timestamp", "creation timestamp (created_date_time)"),
        ("updated_at", "timestamp", "last modified (else created) timestamp"),
        ("web_url", "text", "SharePoint web URL of the item"),
        ("source_system", "text", "source system ('sharepoint')"),
        ("fields", "jsonb", "flat JSONB of the list item's unpacked custom columns "
         "(query fields->>'ColumnName' directly; SharePoint internal metadata stripped)"),
    ],
    reads=("SharePointListItem", "ExpenseReceipt", "VendorInvoiceEntry"),
    covers=False,
    version=3,
    grain=("list_id", "item_id"),
)
def _sharepoint_list_items(rd: Reader, as_of: dt.date) -> Iterator[Row]:
    # 1. Generic SharePointListItem rows
    sp_recs = _work_records(rd, "SharePointListItem", SP_LIST_PROPS, SHAREPOINT_LIST_SCHEMES)
    for oid in sorted(sp_recs):
        rec = sp_recs[oid]
        thing = Thing([rec])
        row = Row(thing)
        _apply_scheme_acl(row, rec)
        web_cell, _ = pick(thing, "web_url")
        web_url = _clean_scalar(web_cell.value) if web_cell else None
        site, list_name, handle_item_id = _sp_site_and_list(web_url, row.handle)
        lid_cell, _ = pick(thing, "sharepoint_ids_list_id")
        id_cell, _ = pick(thing, "id")
        fields_cell, _ = pick(thing, "fields")
        unpacked = _unpack_sp_fields(fields_cell.value if fields_cell else None)
        created_by_cell, _ = pick(thing, "created_by")
        mod_at_cell, _ = pick(thing, "last_modified_date_time")
        cre_at_cell, _ = pick(thing, "created_date_time")

        _read_clean(row, lid_cell, "list_id", _clean_scalar(lid_cell.value) if lid_cell else None, rec)
        _read_clean(row, web_cell, "list_name", list_name, rec)
        _read_clean(row, web_cell, "site", site, rec)
        _read_clean(row, id_cell, "item_id",
                    (_clean_scalar(id_cell.value) if id_cell else None) or handle_item_id, rec)
        row.values["item_type"] = "SharePointListItem"

        title_raw = _pick_ci(unpacked, ("Title", "Name", "Task", "Subject", "TabName", "FileLeafRef"))
        status_raw = _pick_ci(unpacked, ("Status", "State", "Stage", "Progress", "Outcome"))
        owner_raw = _pick_ci(unpacked, ("Owner", "SubmittedBy", "LoggedBy", "RequestedBy",
                                        "CreatedBy", "Author", "AccountableOwner"))
        owner_from_fields = _person_text(owner_raw)
        owner_val = owner_from_fields or _person_text(created_by_cell.value if created_by_cell else None)
        assigned_raw = _pick_ci(unpacked, ("AssignedTo", "Assignee", "Person", "TestedBy",
                                           "Responsible", "Tobenotify"))
        due_raw = _pick_ci(unpacked, ("DueDate", "ExpectedCompletion", "TargetDate",
                                      "NextPerformDate", "Date", "CompletedDate"))

        _read_clean(row, fields_cell, "title", _clean_scalar(title_raw), rec)
        _read_clean(row, fields_cell, "status", _clean_scalar(status_raw), rec)
        _read_clean(row, fields_cell if owner_from_fields else created_by_cell,
                    "owner", owner_val, rec)
        _read_clean(row, fields_cell, "assigned_to", _person_text(assigned_raw), rec)
        _read_clean(row, fields_cell, "due_date", to_date(due_raw), rec)
        _read_clean(row, cre_at_cell, "created_at",
                    _to_timestamp(cre_at_cell.value) if cre_at_cell else None, rec)
        ts_cell = mod_at_cell if (mod_at_cell and _to_timestamp(mod_at_cell.value)) else cre_at_cell
        _read_clean(row, ts_cell, "updated_at",
                    _to_timestamp(ts_cell.value) if ts_cell else None, rec)
        _read_clean(row, web_cell, "web_url", web_url, rec)
        row.values["source_system"] = "sharepoint"
        _read_clean(row, fields_cell, "fields", _pack_jsonb(unpacked), rec)
        _merge_col_marks(row, "fields", [c for cells in rec.cells.values() for c in cells])
        yield row

    # 2. Curated SharePoint list types (ExpenseReceipt, VendorInvoiceEntry)
    for obj_type, props, date_prop in (
        ("ExpenseReceipt", EXPENSE_RECEIPT_PROPS, "doc_date"),
        ("VendorInvoiceEntry", VENDOR_INVOICE_PROPS, "invoice_date"),
    ):
        recs = _work_records(rd, obj_type, props, SHAREPOINT_LIST_SCHEMES)
        for oid in sorted(recs):
            rec = recs[oid]
            thing = Thing([rec])
            row = Row(thing)
            _apply_scheme_acl(row, rec)
            web_cell, _ = pick(thing, "web_url")
            web_url = _clean_scalar(web_cell.value) if web_cell else None
            site, list_name, handle_item_id = _sp_site_and_list(web_url, row.handle)
            lid_cell, _ = pick(thing, "list_id")
            title_cell, _ = pick(thing, "title")
            vendor_cell, _ = pick(thing, "vendor")
            status_cell, _ = pick(thing, "status")
            owner_cell, _ = pick(thing, "paid_by") if obj_type == "ExpenseReceipt" else pick(thing, "email_from")
            created_by_cell, _ = pick(thing, "created_by")
            due_cell, _ = pick(thing, date_prop)
            mod_at_cell, _ = pick(thing, "last_modified_date_time")
            cre_at_cell, _ = pick(thing, "created_date_time")

            _read_clean(row, lid_cell, "list_id", _clean_scalar(lid_cell.value) if lid_cell else None, rec)
            _read_clean(row, web_cell, "list_name", list_name or obj_type, rec)
            _read_clean(row, web_cell, "site", site, rec)
            row.values["item_id"] = handle_item_id
            row.values["item_type"] = obj_type
            tcell = title_cell if (title_cell and _clean_scalar(title_cell.value)) else vendor_cell
            _read_clean(row, tcell, "title", _clean_scalar(tcell.value) if tcell else None, rec)
            _read_clean(row, status_cell, "status",
                        _clean_scalar(status_cell.value) if status_cell else None, rec)
            ocell = owner_cell if (owner_cell and _person_text(owner_cell.value)) else created_by_cell
            _read_clean(row, ocell, "owner", _person_text(ocell.value) if ocell else None, rec)
            row.values["assigned_to"] = None
            _read_clean(row, due_cell, "due_date",
                        to_date(due_cell.value) if due_cell else None, rec)
            _read_clean(row, cre_at_cell, "created_at",
                        _to_timestamp(cre_at_cell.value) if cre_at_cell else None, rec)
            ts_cell = mod_at_cell if (mod_at_cell and _to_timestamp(mod_at_cell.value)) else cre_at_cell
            _read_clean(row, ts_cell, "updated_at",
                        _to_timestamp(ts_cell.value) if ts_cell else None, rec)
            _read_clean(row, web_cell, "web_url", web_url, rec)
            row.values["source_system"] = "sharepoint"
            packed: dict[str, Any] = {}
            used_cells: list[Cell] = []
            for p in props:
                c, _ = pick(thing, p)
                if c is not None and _clean_scalar(c.value) is not None:
                    packed[p] = c.value
                    if c.currency:
                        packed[f"{p}_currency"] = c.currency
                    used_cells.append(c)
            row.values["fields"] = _pack_jsonb(packed)
            _merge_col_marks(row, "fields", used_cells)
            yield row


def _mc_project_from_audience(audience_key: str | None) -> str | None:
    """Extract the MC project id from ``mc:<scope>/<collection>/<project>``."""
    if not audience_key or not audience_key.startswith("mc:"):
        return None
    parts = audience_key.split("/")
    if len(parts) >= 3 and parts[2] and parts[2] != "unparented":
        return parts[2]
    return None


# why its rows carry no record class (contract C3)
MISSION_CONTROL_ITEMS_UNCLASSED = (
    "Mission Control and Planner work items: PLX's own task tracking, never a record a "
    "business system issued (no Business Central copy, no document number a test rule "
    "reads)")


@view(
    "mission_control_items",
    "Every Mission Control project (MCProject), task (MCTask), approval gate (MCApproval), and "
    "Microsoft Planner task (PlannerTask) in one typed, reader-scoped view: item_kind, project, "
    "bucket, title, status, health, target, description, priority, owner, assigned_to, due_date, "
    "completed_at, updated_at, source_system, and fields JSONB. Enforces exact MC per-project "
    "ACLs, Planner plan ACLs, PII column masking, document markings, and people exclusions. "
    "Query this view FIRST for Mission Control or Planner projects/work items instead of raw records.",
    [
        ("item_id", "text", "project id (e.g. PRJ-1), task id (e.g. TASK-2515), approval gate id, or Planner task id"),
        ("item_kind", "text", "project (MCProject), task (MCTask), approval (MCApproval), or planner_task (PlannerTask)"),
        ("project", "text", "Mission Control project id or Microsoft Planner plan title"),
        ("bucket", "text", "Mission Control bucket, Planner bucket name, or approved task id"),
        ("title", "text", "project name, task title, or approval gate summary"),
        ("status", "text", "MC project status (active/archived), MC task stage (backlog..verified/merged/cancelled), "
         "approval status, or Planner state (not_started/in_progress/completed)"),
        ("health", "text", "MC project health (e.g. on_track/risk/off_track) for item_kind='project'"),
        ("target", "text", "MC project target date or milestone for item_kind='project'"),
        ("description", "text", "MC project/task or Planner task description when stated"),
        ("priority", "text", "task priority (urgent/high/important/medium/low)"),
        ("owner", "text", "project owner / accountable owner / reporter / requester / creator (PII-masked per reader)"),
        ("assigned_to", "text", "assignee / decider (PII-masked per reader)"),
        ("due_date", "date", "due date (or project target date) when stated"),
        ("completed_at", "timestamp", "completion or decision timestamp when stated"),
        ("updated_at", "timestamp", "last updated (else completed/decided/created) timestamp"),
        ("source_system", "text", "mission_control or planner"),
        ("fields", "jsonb", "flat JSONB of additional fields (description, estimate, reason, "
         "health, target, retired_in_mc, checklist, etc.; masked per reader when holding PII)"),
    ],
    reads=("MCProject", "MCTask", "MCApproval", "PlannerTask"),
    covers=False,
    version=2,
    unclassed=MISSION_CONTROL_ITEMS_UNCLASSED,
    grain=("item_kind", "item_id"),
)
def _mission_control_items(rd: Reader, as_of: dt.date) -> Iterator[Row]:
    # 0. Mission Control Projects
    mc_projects = _work_records(rd, "MCProject", MC_PROJECT_PROPS, ("mc",))
    for oid in sorted(mc_projects):
        rec = mc_projects[oid]
        thing = Thing([rec])
        row = Row(thing)
        _apply_scheme_acl(row, rec)
        pid_cell, _ = pick(thing, "project_id")
        name_cell, _ = pick(thing, "name")
        owner_cell, _ = pick(thing, "owner")
        health_cell, _ = pick(thing, "health")
        status_cell, _ = pick(thing, "status")
        target_cell, _ = pick(thing, "target")
        desc_cell, _ = pick(thing, "description")
        retired_cell, _ = pick(thing, "retired_in_mc")

        pid = _clean_scalar(pid_cell.value) if pid_cell else None
        status_val = _clean_scalar(status_cell.value) if status_cell else None
        retired_val = _clean_scalar(retired_cell.value) if retired_cell else None
        if status_val is None and retired_val:
            status_val = "archived"
        target_val = _clean_scalar(target_cell.value) if target_cell else None
        _read_clean(row, pid_cell, "item_id", pid, rec)
        row.values["item_kind"] = "project"
        row.values["project"] = pid or _mc_project_from_audience(rec.audience_key)
        row.values["bucket"] = None
        _read_clean(row, name_cell, "title", _clean_scalar(name_cell.value) if name_cell else None, rec)
        _read_clean(row, status_cell or retired_cell, "status", status_val, rec)
        _read_clean(row, health_cell, "health", _clean_scalar(health_cell.value) if health_cell else None, rec)
        _read_clean(row, target_cell, "target", target_val, rec)
        _read_clean(row, desc_cell, "description", _clean_scalar(desc_cell.value) if desc_cell else None, rec)
        row.values["priority"] = None
        _read_clean(row, owner_cell, "owner", _clean_scalar(owner_cell.value) if owner_cell else None, rec)
        row.values["assigned_to"] = None
        _read_clean(row, target_cell, "due_date", to_date(target_val) if target_val else None, rec)
        row.values["completed_at"] = None
        row.values["updated_at"] = None
        row.values["source_system"] = "mission_control"
        packed_p: dict[str, Any] = {}
        used_p: list[Cell] = []
        for p in MC_PROJECT_PROPS:
            c, _ = pick(thing, p)
            val = _clean_scalar(c.value) if c else None
            if val is not None:
                packed_p[p] = val
                used_p.append(c)
        row.values["fields"] = _pack_jsonb(packed_p)
        _merge_col_marks(row, "fields", used_p)
        yield row

    # 1. Mission Control Tasks
    mc_tasks = _work_records(rd, "MCTask", MC_TASK_PROPS, ("mc",))
    for oid in sorted(mc_tasks):
        rec = mc_tasks[oid]
        thing = Thing([rec])
        row = Row(thing)
        _apply_scheme_acl(row, rec)
        tid_cell, _ = pick(thing, "task_id")
        title_cell, _ = pick(thing, "title")
        desc_cell, _ = pick(thing, "description")
        stage_cell, _ = pick(thing, "stage")
        bucket_cell, _ = pick(thing, "bucket")
        prio_cell, _ = pick(thing, "priority")
        acct_cell, _ = pick(thing, "accountable_owner")
        rep_cell, _ = pick(thing, "reporter")
        asgn_cell, _ = pick(thing, "assignee")
        due_cell, _ = pick(thing, "due_date")
        comp_cell, _ = pick(thing, "completed_at")
        upd_cell, _ = pick(thing, "updated_at")
        cre_cell, _ = pick(thing, "created_at")

        _read_clean(row, tid_cell, "item_id", _clean_scalar(tid_cell.value) if tid_cell else None, rec)
        row.values["item_kind"] = "task"
        bucket_val = _clean_scalar(bucket_cell.value) if bucket_cell else None
        row.values["project"] = _mc_project_from_audience(rec.audience_key) or bucket_val
        _read_clean(row, bucket_cell, "bucket", bucket_val, rec)
        _read_clean(row, title_cell, "title", _clean_scalar(title_cell.value) if title_cell else None, rec)
        _read_clean(row, stage_cell, "status", _clean_scalar(stage_cell.value) if stage_cell else None, rec)
        row.values["health"] = None
        row.values["target"] = None
        _read_clean(row, desc_cell, "description", _clean_scalar(desc_cell.value) if desc_cell else None, rec)
        _read_clean(row, prio_cell, "priority", _clean_scalar(prio_cell.value) if prio_cell else None, rec)
        owner_cell = acct_cell if (acct_cell and _clean_scalar(acct_cell.value)) else rep_cell
        _read_clean(row, owner_cell, "owner",
                    _clean_scalar(owner_cell.value) if owner_cell else None, rec)
        _read_clean(row, asgn_cell, "assigned_to",
                    _clean_scalar(asgn_cell.value) if asgn_cell else None, rec)
        _read_clean(row, due_cell, "due_date", to_date(due_cell.value) if due_cell else None, rec)
        comp_ts = _to_timestamp(comp_cell.value) if comp_cell else None
        _read_clean(row, comp_cell, "completed_at", comp_ts, rec)
        upd_ts_cell = (upd_cell if (upd_cell and _to_timestamp(upd_cell.value))
                       else comp_cell if comp_ts else cre_cell)
        _read_clean(row, upd_ts_cell, "updated_at",
                    _to_timestamp(upd_ts_cell.value) if upd_ts_cell else None, rec)
        row.values["source_system"] = "mission_control"
        packed: dict[str, Any] = {}
        used_cells: list[Cell] = []
        for p in ("description", "estimate", "reporter", "accountable_owner", "assignee", "bucket", "task_id"):
            c, _ = pick(thing, p)
            val = _clean_scalar(c.value) if c else None
            if val is not None:
                packed[p] = val
                used_cells.append(c)
        row.values["fields"] = _pack_jsonb(packed)
        _merge_col_marks(row, "fields", used_cells)
        yield row

    # 2. Mission Control Approval Gates
    mc_approvals = _work_records(rd, "MCApproval", MC_APPROVAL_PROPS, ("mc",))
    for oid in sorted(mc_approvals):
        rec = mc_approvals[oid]
        thing = Thing([rec])
        row = Row(thing)
        _apply_scheme_acl(row, rec)
        gid_cell, _ = pick(thing, "gate_id")
        tid_cell, _ = pick(thing, "task_id")
        st_cell, _ = pick(thing, "status")
        reason_cell, _ = pick(thing, "reason")
        req_by, _ = pick(thing, "requested_by")
        req_at, _ = pick(thing, "requested_at")
        dec_by, _ = pick(thing, "decided_by")
        dec_at, _ = pick(thing, "decided_at")

        gid = _clean_scalar(gid_cell.value) if gid_cell else None
        tid = _clean_scalar(tid_cell.value) if tid_cell else None
        reason = _clean_scalar(reason_cell.value) if reason_cell else None
        _read_clean(row, gid_cell, "item_id", gid, rec)
        row.values["item_kind"] = "approval"
        row.values["project"] = _mc_project_from_audience(rec.audience_key)
        _read_clean(row, tid_cell, "bucket", tid, rec)
        title_val = (reason[:160] if reason else (f"Approval {gid}" + (f" ({tid})" if tid else "") if gid else None))
        _read_clean(row, reason_cell if reason else gid_cell, "title", title_val, rec)
        _read_clean(row, st_cell, "status", _clean_scalar(st_cell.value) if st_cell else None, rec)
        row.values["health"] = None
        row.values["target"] = None
        _read_clean(row, reason_cell, "description", reason, rec)
        row.values["priority"] = None
        _read_clean(row, req_by, "owner", _clean_scalar(req_by.value) if req_by else None, rec)
        _read_clean(row, dec_by, "assigned_to", _clean_scalar(dec_by.value) if dec_by else None, rec)
        row.values["due_date"] = None
        dec_ts = _to_timestamp(dec_at.value) if dec_at else None
        _read_clean(row, dec_at, "completed_at", dec_ts, rec)
        upd_c = dec_at if dec_ts else req_at
        _read_clean(row, upd_c, "updated_at", _to_timestamp(upd_c.value) if upd_c else None, rec)
        row.values["source_system"] = "mission_control"
        packed = {}
        used_cells = []
        for p in MC_APPROVAL_PROPS:
            c, _ = pick(thing, p)
            val = _clean_scalar(c.value) if c else None
            if val is not None:
                packed[p] = val
                used_cells.append(c)
        row.values["fields"] = _pack_jsonb(packed)
        _merge_col_marks(row, "fields", used_cells)
        yield row

    # 3. Microsoft Planner Tasks
    planner_tasks = _work_records(rd, "PlannerTask", PLANNER_TASK_PROPS, ("planner-task",))
    for oid in sorted(planner_tasks):
        rec = planner_tasks[oid]
        thing = Thing([rec])
        row = Row(thing)
        _apply_scheme_acl(row, rec)
        id_cell, _ = pick(thing, "id")
        plan_title_cell, _ = pick(thing, "plan_title")
        plan_id_cell, _ = pick(thing, "plan_id")
        bname_cell, _ = pick(thing, "bucket_name")
        title_cell, _ = pick(thing, "title")
        pct_cell, _ = pick(thing, "percent_complete")
        prio_cell, _ = pick(thing, "priority")
        cre_by, _ = pick(thing, "created_by")
        asgn_cell, _ = pick(thing, "assignees")
        due_cell, _ = pick(thing, "due_at")
        comp_cell, _ = pick(thing, "completed_at")
        cre_at, _ = pick(thing, "created_at")

        _read_clean(row, id_cell, "item_id", _clean_scalar(id_cell.value) if id_cell else None, rec)
        row.values["item_kind"] = "planner_task"
        p_cell = plan_title_cell if (plan_title_cell and _clean_scalar(plan_title_cell.value)) else plan_id_cell
        _read_clean(row, p_cell, "project", _clean_scalar(p_cell.value) if p_cell else None, rec)
        _read_clean(row, bname_cell, "bucket", _clean_scalar(bname_cell.value) if bname_cell else None, rec)
        _read_clean(row, title_cell, "title", _clean_scalar(title_cell.value) if title_cell else None, rec)
        pct_raw = _clean_scalar(pct_cell.value) if pct_cell else None
        status_val: str | None = None
        if pct_raw is not None:
            try:
                pct_n = int(float(pct_raw))
                status_val = "completed" if pct_n >= 100 else ("in_progress" if pct_n > 0 else "not_started")
            except ValueError:
                status_val = pct_raw
        _read_clean(row, pct_cell, "status", status_val, rec)
        row.values["health"] = None
        row.values["target"] = None
        p_desc_cell, _ = pick(thing, "description")
        _read_clean(row, p_desc_cell, "description",
                    _clean_scalar(p_desc_cell.value) if p_desc_cell else None, rec)
        prio_raw = _clean_scalar(prio_cell.value) if prio_cell else None
        _read_clean(row, prio_cell, "priority", _PLANNER_PRIORITY.get(prio_raw or "", prio_raw), rec)
        _read_clean(row, cre_by, "owner", _person_text(cre_by.value if cre_by else None), rec)
        _read_clean(row, asgn_cell, "assigned_to", _person_text(asgn_cell.value if asgn_cell else None), rec)
        _read_clean(row, due_cell, "due_date", to_date(due_cell.value) if due_cell else None, rec)
        comp_ts = _to_timestamp(comp_cell.value) if comp_cell else None
        _read_clean(row, comp_cell, "completed_at", comp_ts, rec)
        upd_c = comp_cell if comp_ts else cre_at
        _read_clean(row, upd_c, "updated_at", _to_timestamp(upd_c.value) if upd_c else None, rec)
        row.values["source_system"] = "planner"
        packed = {}
        used_cells = []
        for p in ("plan_id", "plan_title", "bucket_name", "description", "percent_complete",
                  "checklist", "start_at", "completed_by", "assignees"):
            c, _ = pick(thing, p)
            val = _clean_scalar(c.value) if c else None
            if val is not None:
                packed[p] = val
                used_cells.append(c)
        row.values["fields"] = _pack_jsonb(packed)
        _merge_col_marks(row, "fields", used_cells)
        yield row


from operating.pg import business_views as _bv  # noqa: E402
_bv._register_submodules()
