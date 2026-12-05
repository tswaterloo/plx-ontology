import { recordKind } from "@/lib/format";
import { fixBrokenSingular } from "@/lib/record";

const GENERIC_RECORD_TITLE_RE =
  /^(?:email message|teams message|bc production|bc sandbox|open document|document|source|record|arobl|apobl|oeinvh|poporh|arcus|apven|oeordh|oeshih|oecrdh|apibh|aribh|sage open document|sage record|erp record|filemaker record|portal record)$/i;

/** True when a source's raw title is an unhelpful placeholder ("Open document", "AROBL", "Record", etc.). */
export function isGenericRecordTitle(t: string | null | undefined): boolean {
  const s = (t ?? "").trim();
  return !s || GENERIC_RECORD_TITLE_RE.test(s);
}

function safeDecode(raw: string): string {
  let out = raw;
  for (let i = 0; i < 2; i++) {
    try {
      const next = decodeURIComponent(out);
      if (next === out) break;
      out = next;
    } catch {
      break;
    }
  }
  return out;
}

export function normErpKey(k: string): string {
  return k
    .replace(/^(?:row|custom_fields)\./i, "")
    .replace(/_x([0-9a-fA-F]{4})_/g, (_m, hex: string) => String.fromCharCode(parseInt(hex, 16)))
    .toLowerCase()
    .replace(/[^a-z0-9]/g, "");
}

/** Parse a composite ERP primary key like `"CUST01 | IN00000366"` into party code + document reference. */
export function parseCompositePk(raw: string | null | undefined): { partyCode: string | null; docRef: string | null } {
  const s = safeDecode(raw ?? "").trim();
  if (!s || !s.includes("|")) return { partyCode: null, docRef: null };
  const parts = s
    .split(/\s*\|\s*/)
    .map((p) => p.trim())
    .filter(Boolean);
  if (parts.length < 2) return { partyCode: null, docRef: null };
  const docIdx = parts.findIndex((p) => /^(?:IN|OR|SO|QT|PO|CN|CM|DN|DM)\d{3,}|^(?:BC|AO)[-_]?\d{4,}/i.test(p));
  if (docIdx >= 0) {
    const partyIdx = docIdx === 0 ? 1 : 0;
    return { partyCode: parts[partyIdx] || null, docRef: parts[docIdx] || null };
  }
  return { partyCode: parts[0] || null, docRef: parts[1] || null };
}

const DOC_REF_EXTRACT_RE = /\b((?:IN|OR|SO|QT|PO|CN|CM|DN|DM)\d{4,12}|(?:BC|AO)[-_]?\d{4,7}[A-Z]?|PO[- ]\d{4,8}|SO[- ]\d{5,10}|TASK-\d+)\b/i;

function extractFromHandle(handle: string | null | undefined): {
  docRef: string | null;
  partyCode: string | null;
  tableHint: string | null;
} {
  const h = safeDecode(handle ?? "").trim();
  if (!h) return { docRef: null, partyCode: null, tableHint: null };
  const tableMatch =
    /(?:^|\/\/|\/|\.)(AROBL|APOBL|OEINVH|POPORH|ARCUS|APVEN|OEORDH|OESHIH|OECRDH|purchaseOrders|salesOrders|salesInvoices|purchaseInvoices|customers|vendors|items|app_purchase_order|app_sales_order|app_batch_record)(?:\/|$|\?)/i.exec(
      h,
    );
  const tableHint = tableMatch ? tableMatch[1].toLowerCase() : null;

  const jsonIdx = h.indexOf("{");
  if (jsonIdx >= 0) {
    const jsonEnd = h.lastIndexOf("}");
    if (jsonEnd > jsonIdx) {
      try {
        const parsed = JSON.parse(h.slice(jsonIdx, jsonEnd + 1)) as Record<string, unknown>;
        const byLow = new Map<string, string>();
        for (const [k, v] of Object.entries(parsed)) {
          if (v != null && String(v).trim()) byLow.set(normErpKey(k), String(v).trim());
        }
        const docRef =
          byLow.get("idinvc") ??
          byLow.get("docnbr") ??
          byLow.get("invnumber") ??
          byLow.get("ponumber") ??
          byLow.get("ordnumber") ??
          byLow.get("number") ??
          null;
        const partyCode = byLow.get("idcust") ?? byLow.get("idvend") ?? null;
        if (docRef || partyCode) return { docRef, partyCode, tableHint };
        // one composite key ({"_sage_pk": "BLAN01 | 1752"}): its party and its document
        const composite = [...byLow.values()].find((v) => v.includes("|"));
        if (composite) {
          const pk = parseCompositePk(composite);
          if (pk.docRef || pk.partyCode) return { ...pk, tableHint };
        }
      } catch {
        // fall through
      }
    }
  }

  const lastSeg = h.split(/[/?#@]/).filter(Boolean).pop() ?? "";
  if (lastSeg.includes("|")) {
    const { partyCode, docRef } = parseCompositePk(lastSeg);
    if (docRef || partyCode) return { docRef, partyCode, tableHint };
  }

  const m = DOC_REF_EXTRACT_RE.exec(h);
  return { docRef: m ? m[1].replace(/\s+/g, "") : null, partyCode: null, tableHint };
}

export interface RecordIdentity {
  docRef: string | null;
  poRef: string | null;
  party: string | null;
  partyCode: string | null;
  kindLabel: string | null;
  isVendorTable: boolean;
  title: string | null;
  onPremSystem: "Sage 300" | "FileMaker" | null;
}

export function cleanScalarField(v: unknown): string {
  if (v == null) return "";
  const s = String(v)
    .replace(/_x([0-9a-fA-F]{4})_/g, (_m, hex: string) => String.fromCharCode(parseInt(hex, 16)))
    .trim();
  if (!s || /^(?:null|none|undefined|\[\s*\]|\{\s*\}|\*+\s*new\s*\*+)$/i.test(s)) return "";
  if (/^[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}$/i.test(s.replace(/^\{|\}$/g, ""))) return "";
  return s;
}

/** Extract clean document reference, counterparty, record kind, and executive title from fields + handle. */
export function extractRecordIdentity(params: {
  handle?: string | null;
  system?: string | null;
  label?: string | null;
  title?: string | null;
  who?: string | null;
  fields?: Record<string, unknown> | null;
}): RecordIdentity {
  const handle = (params.handle ?? "").trim();
  const sysRaw = (params.system ?? "").trim();
  const lowHandle = handle.toLowerCase();
  const onPremSystem: "Sage 300" | "FileMaker" | null =
    sysRaw === "Sage" || lowHandle.startsWith("sage://") || lowHandle.startsWith("api://sage.")
      ? "Sage 300"
      : sysRaw === "FileMaker" || lowHandle.startsWith("filemaker://") || lowHandle.startsWith("fm://") || lowHandle.startsWith("api://fm.")
        ? "FileMaker"
        : null;

  const byNorm = new Map<string, string>();
  if (params.fields && typeof params.fields === "object") {
    for (const [k, v] of Object.entries(params.fields)) {
      const cleaned = cleanScalarField(v);
      if (!cleaned) continue;
      const nk = normErpKey(k);
      if (nk && !byNorm.has(nk)) byNorm.set(nk, cleaned);
    }
  }

  const pickKeys = (keys: string[]): string | null => {
    for (const k of keys) {
      const hit = byNorm.get(k);
      if (hit) return hit;
    }
    return null;
  };

  const fromHandle = extractFromHandle(handle);
  const pkVal = byNorm.get("pk") ?? "";
  const fromPk = parseCompositePk(pkVal);
  const fromTitlePk = !pkVal && params.title?.includes("|") ? parseCompositePk(params.title) : { partyCode: null, docRef: null };

  const isVendorTable = Boolean(
    fromHandle.tableHint && /^(?:apobl|apven|poporh|purchaseorders|purchaseinvoices|vendors|app_purchase_order)$/.test(fromHandle.tableHint) ||
      byNorm.has("idvend") ||
      byNorm.has("vendname") ||
      byNorm.has("vendorname") ||
      byNorm.has("buyfromvendorname"),
  );

  const invoiceNum = pickKeys(["idinvc", "docnbr", "invnumber", "invoicenumber", "invoiceno"]);
  const poNum = pickKeys(["ponumber", "custpo", "ponum", "fmponumber", "portalponumber", "purchaseordernumber"]);
  const orderNum = pickKeys(["ordnumber", "ordernumber", "orderno", "sonumber", "salesordernumber"]);
  const genericNum = pickKeys(["number", "no", "documentnumber", "documentno", "docnum", "aocode", "batchnumber", "batchname", "lotnumber", "taskid", "code"]);

  const docRef = invoiceNum ?? orderNum ?? poNum ?? genericNum ?? fromPk.docRef ?? fromTitlePk.docRef ?? fromHandle.docRef ?? null;

  const partyName = pickKeys([
    "namcust",
    "customername",
    "selltocustomername",
    "bilname",
    "vendname",
    "vendorname",
    "buyfromvendorname",
    "suppliername",
    "paytoname",
    "displayname",
    "name",
  ]);
  const partyCode =
    pickKeys(["idcust", "customercode", "customernumber", "idvend", "vendorcode", "vendornumber"]) ??
    fromPk.partyCode ??
    fromTitlePk.partyCode ??
    fromHandle.partyCode ??
    null;
  const rawWho = cleanScalarField(params.who);
  const party = partyName ?? (rawWho || null) ?? partyCode ?? null;

  const rawKind = recordKind(handle, params.label ?? undefined);
  const hint = fromHandle.tableHint ?? "";
  let kindLabel: string | null = null;
  if (
    invoiceNum ||
    /^(?:arobl|apobl|oeinvh|salesinvoices|purchaseinvoices)$/.test(hint) ||
    (docRef && /^IN\d/i.test(docRef))
  ) {
    kindLabel = "Invoice";
  } else if (
    /^(?:poporh|purchaseorders|app_purchase_order)$/.test(hint) ||
    (docRef && /^PO[- ]?\d/i.test(docRef)) ||
    rawKind === "Purchase order"
  ) {
    kindLabel = "PO";
  } else if (
    /^(?:oeordh|salesorders|app_sales_order)$/.test(hint) ||
    (docRef && /^(?:OR|SO)[- ]?\d/i.test(docRef)) ||
    rawKind === "Customer order"
  ) {
    kindLabel = "Sales order";
  } else if (docRef && /^QT\d/i.test(docRef)) {
    kindLabel = "Quote";
  } else if (/^(?:oecrdh)$/.test(hint) || (docRef && /^(?:CN|CM)\d/i.test(docRef))) {
    kindLabel = "Credit memo";
  } else if (/^(?:arcus|customers)$/.test(hint)) {
    kindLabel = "Customer";
  } else if (/^(?:apven|vendors)$/.test(hint)) {
    kindLabel = "Supplier";
  } else if (rawKind && !isGenericRecordTitle(rawKind)) {
    kindLabel = fixBrokenSingular(rawKind);
  }

  const poRef =
    kindLabel === "PO" && docRef
      ? docRef
      : poNum && !invoiceNum
        ? poNum
        : docRef && /^PO[- ]?\d/i.test(docRef)
          ? docRef
          : null;

  let synthesizedTitle: string | null = null;
  if (docRef) {
    let head = docRef;
    if (kindLabel === "Invoice") {
      head = /^invoice\b/i.test(docRef) ? docRef : `Invoice ${docRef}`;
    } else if (kindLabel === "PO") {
      head = /^po\b/i.test(docRef) || /^po\d/i.test(docRef) ? docRef : `PO ${docRef}`;
    } else if (kindLabel && !docRef.toLowerCase().startsWith(kindLabel.toLowerCase())) {
      head = `${kindLabel} ${docRef}`;
    }
    const showParty = party && party.toLowerCase() !== docRef.toLowerCase() && !head.toLowerCase().includes(party.toLowerCase());
    synthesizedTitle = showParty ? `${head} · ${party}` : head;
  } else if (party) {
    synthesizedTitle = kindLabel && !party.toLowerCase().includes(kindLabel.toLowerCase()) ? `${kindLabel} · ${party}` : party;
  }

  return {
    docRef,
    poRef,
    party,
    partyCode,
    kindLabel,
    isVendorTable,
    title: synthesizedTitle,
    onPremSystem,
  };
}

const CANONICAL_OBJECT_TYPE_RE =
  /^(PurchaseOrder|SalesOrder|SalesInvoice|SupplierInvoice|Customer|Supplier|Batch|Product|AssemblyOrder|Lot|Person|Receipt|Shipment|Quote|Item):/;

const DISAMBIGUATED_PO_HANDLE_RE =
  /^(?:bc:\/\/[^/]+\/[^/]+\/purchaseOrders\/|api:\/\/(?:public\.app_purchase_order|sage\.po_header|public\.generated_purchase_order)\/)/i;

/**
 * Compute an ALWAYS-clickable Workbench route for any record handle + extracted identity:
 * - Canonical `object_id` + `record_type` (or ontology object handle) -> `/object/<type>/<object_id>`
 * - PO records -> `/po/<po>` (with `?handle=...` disambiguation when backed by a canonical ERP PO handle)
 * - Records with an extracted document ref (e.g. `IN00000366`, `OR1000152752`, `QT...`) -> `/ask?find=<ref>`
 * - Anything else -> `/source?handle=<encoded>`
 */
export function exactRecordHref(
  handle: string | null | undefined,
  identity?: (Pick<RecordIdentity, "docRef" | "poRef" | "kindLabel"> & {
    object_id?: string | null;
    record_type?: string | null;
  }) | null,
): string | null {
  const h = (handle ?? "").trim();
  const explicitObjectId = (identity?.object_id ?? "").trim();
  const explicitRecordType = (identity?.record_type ?? "").trim();
  if (explicitObjectId && explicitRecordType) {
    return `/object/${encodeURIComponent(explicitRecordType)}/${encodeURIComponent(explicitObjectId)}`;
  }
  if (!h) return null;
  const ontMatch = CANONICAL_OBJECT_TYPE_RE.exec(h);
  if (ontMatch) {
    return `/object/${encodeURIComponent(ontMatch[1])}/${encodeURIComponent(h)}`;
  }
  const id = identity ?? extractRecordIdentity({ handle: h });
  if (id.poRef && (id.kindLabel === "PO" || /^PO[- ]?\d/i.test(id.poRef))) {
    const ref = id.poRef.replace(/\s+/g, "");
    if (DISAMBIGUATED_PO_HANDLE_RE.test(h)) {
      return `/po/${encodeURIComponent(ref)}?handle=${encodeURIComponent(h)}`;
    }
    return `/po/${encodeURIComponent(ref)}`;
  }
  if (id.docRef) {
    return `/ask?find=${encodeURIComponent(id.docRef)}`;
  }
  return `/source?handle=${encodeURIComponent(h)}`;
}

/** Plain-English external link label for a source system. */
export function externalLinkLabel(system: string | null | undefined, extUrl?: string | null, override?: string | null): string {
  if (override && override.trim()) return override.trim();
  const isOneDrive = Boolean(extUrl && /-my\.sharepoint\.com/i.test(extUrl));
  if (system === "Email" || system === "Mail") return "Open in Outlook";
  if (system === "Teams") return "Open in Teams";
  if (system === "Calendar") return "Open in Outlook Calendar";
  if (system === "BC" || system === "Business Central") return "Open in Business Central";
  if (system === "Portal") return "Open in Portal";
  if (system === "MC" || system === "Mission Control") return "Open in Mission Control";
  if (system === "Planner") return "Open in Planner";
  if (system === "File" || system === "SharePoint") return isOneDrive ? "Open in OneDrive" : "Open in SharePoint";
  return system ? `Open in ${system}` : "Open original";
}
