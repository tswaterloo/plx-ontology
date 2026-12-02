"use client";

// A record a person can read: the system it lives in, the number people use for it (OR1000154282,
// SO100108, BC-26323F, TASK-5871) instead of a database id, who it is for, and where it opens.
// Names come from the record itself (the source read); nothing is guessed from the handle.
import { useEffect, useState } from "react";
import { getSource } from "@/lib/api";
import type { SourceView } from "@/lib/types";

/** Mission Control task pages (the host the MC integration uses). */
export const MC_TASKS = "https://mc.plxcustomer.io/tasks/";
/** The live Portal. Record pages are keyed by each database's own ids, and the live Portal reads
 *  the production database while Workbench reads the staging replica, so a generated id is not
 *  proven to exist there. Links therefore open the Portal's own list filtered by the number people
 *  use (its list pages take ?q=, read from the Portal's routes), which finds the record in any
 *  database; FileMaker order entries keep their FileMaker number and open their page directly. */
export const PORTAL = "https://www.plxcustomer.io";
const PORTAL_LISTS: Record<string, string> = {
  "batch": "/operations/batch-records?q=",
  "sales order": "/mrp/sales-orders?q=",
  "purchase order": "/mrp/purchase-orders?q=",
  "manufacturing order": "/operations/manufacturing-orders?q=",
};
/** SharePoint search across the company tenant, for files a job found by searching. */
export const spSearch = (q: string) => `https://petrasoap.sharepoint.com/_layouts/15/search.aspx?q=${encodeURIComponent(q)}`;

export type RecordRef = {
  handle: string;
  system: string; // Portal, Business Central, Sage, Mission Control, SharePoint, Mail, Teams, Query
  kind: string; // sales order, batch, task, email…
  id: string | null; // the number people use
  who: string | null; // the customer or supplier it is for
  href: string | null; // a page in the system that holds it (external)
  ready: boolean; // false while it is being read
  failed?: boolean;
  via?: string; // the search that found it, for files known only by a job's search
};

const SYSTEM: Record<string, string> = { BC: "Business Central", MC: "Mission Control", File: "SharePoint", Email: "Mail" };
const ID_KEYS = [
  "order_number", "row.number", "custpocode", "batch_name", "batch_number", "lot_number", "po_number", "portal_po_number", "fm_po_number",
  "ordnumber", "invnumber", "document_no", "row.displayName", "task_id", "key", "number", "name", "title", "subject", "filename", "file_name",
];
const WHO_KEYS = ["row.customerName", "row.vendorName", "row.buyFromVendorName", "customer_name", "vendor_name", "supplier_name", "bilname", "customer"];
const URL_KEYS = ["web_url", "webUrl", "row.webUrl", "url", "link"];
const clean = (v?: string | null) => {
  const s = (v ?? "").trim();
  return !s || /^\*+\s*new\s*\*+$/i.test(s) || /^[0-9a-f]{8}-[0-9a-f]{4}-/i.test(s) || /^c[a-z0-9]{16,}$/.test(s) ? null : s;
};
const pick = (f: Record<string, string>, keys: string[]) => { for (const k of keys) { const v = clean(f[k]); if (v) return v; } return null; };

/** What can be said about a handle before reading it (and all there is for some kinds). */
export function quickRef(h: string): RecordRef {
  const base = { handle: h, id: null, who: null, href: null, ready: true };
  const task = /^TASK-\d+$/.exec(h);
  if (task) return { ...base, system: "Mission Control", kind: "task", id: h, href: MC_TASKS + h };
  if (h.startsWith("sql://")) return { ...base, system: "Query", kind: "governed query" };
  if (h.startsWith("graph-mail://")) return { ...base, system: "Mail", kind: "email", ready: false };
  if (h.startsWith("teams-chat://") || h.startsWith("teams://")) return { ...base, system: "Teams", kind: "message", ready: false };
  if (/^sharepoint:\/\/r\.[a-z0-9]+$/.test(h)) return { ...base, system: "SharePoint", kind: "file" }; // a job's own short reference: only its search leads back
  if (h.startsWith("sharepoint://")) return { ...base, system: "SharePoint", kind: "file", ready: false };
  if (/^[^@\s/]+@[^@\s/]+\.[a-z]{2,}$/i.test(h)) return { ...base, system: "Directory", kind: "person", id: h };
  const api = /^api:\/\/([a-z]+)\.([a-z_]+)\/([^@]*)/.exec(h);
  if (api) {
    const sys = api[1] === "public" ? "Portal" : api[1] === "sage" ? "Sage" : api[1] === "fm" ? "FileMaker" : api[1];
    const kind = api[2].replace(/^(app|oe|ar|ap)_/, "").replace(/_(record|header)$/, "").replace(/_/g, " ");
    let href: string | null = null;
    if (api[1] === "public" && api[2] === "order_entry") {
      try { const key = JSON.parse(decodeURIComponent(api[3])) as { id?: string | number }; if (key.id != null) href = `${PORTAL}/mrp/orders/${encodeURIComponent(String(key.id))}`; } catch { /* no page */ }
    }
    return { ...base, system: sys, kind, href, ready: false };
  }
  const bc = /^bc:\/\/[^/]+\/[^/]+\/([A-Za-z]+)\//.exec(h);
  if (bc) return { ...base, system: "Business Central", kind: bc[1].replace(/([a-z])([A-Z])/g, "$1 $2").toLowerCase().replace(/s$/, ""), ready: false };
  const typed = /^(PurchaseOrder|SalesOrder|SalesInvoice|SupplierInvoice|Batch|AssemblyOrder|Customer|Supplier|Product):([a-z_]+):(.+)$/i.exec(h);
  if (typed) {
    const rawSys = typed[2].toLowerCase();
    const sys = rawSys === "bc" ? "Business Central" : rawSys === "mc" ? "Mission Control" : rawSys === "portal" ? "Portal" : rawSys === "sage" ? "Sage" : rawSys === "fm" ? "FileMaker" : typed[2];
    const kind = typed[1].replace(/([a-z])([A-Z])/g, "$1 $2").toLowerCase();
    const id = clean(typed[3]);
    const list = sys === "Portal" && id ? PORTAL_LISTS[kind] : undefined;
    const href = sys === "Mission Control" && id ? MC_TASKS + id : list && id ? PORTAL + list + encodeURIComponent(id) : null;
    return { ...base, system: sys, kind, id, href, ready: false };
  }
  return { ...base, system: "Source", kind: "record", ready: false };
}

/** The readable reference, once the record is read. */
export function refFromView(h: string, v: SourceView): RecordRef {
  const q = quickRef(h);
  const f = (v.fields ?? {}) as Record<string, string>;
  const system = SYSTEM[v.system] ?? v.system ?? q.system;
  const kind = (v.label || "").replace(new RegExp(`^(${v.system}|${system})\\s+`, "i"), "").trim().toLowerCase() || q.kind;
  const id = clean(v.title) && !/ record$/i.test(v.title ?? "") ? clean(v.title) : pick(f, ID_KEYS);
  const url = pick(f, URL_KEYS);
  const taskId = id && /^TASK-\d+$/.test(id) ? id : null;
  const list = system === "Portal" && id ? PORTAL_LISTS[kind.replace(/^batch record$/, "batch")] : undefined;
  const href = taskId ? MC_TASKS + taskId : url && /^https:\/\//.test(url) ? url : list ? PORTAL + list + encodeURIComponent(id!) : q.href;
  const nice = kind.replace(/^batch record$/, "batch").replace(/^oe order header$/, "sales order").replace(/^oe invoice header$/, "invoice").replace(/^oe credit header$/, "credit note").replace(/^oe shipment header$/, "shipment").replace(/^ar customer$/, "customer").replace(/^ap vendor$/, "supplier");
  return { handle: h, system, kind: nice, id, who: pick(f, WHO_KEYS)?.replace(/\s+/g, " ") ?? null, href, ready: true };
}

// One read per handle for the whole session, four at a time, shared by every view.
const cache = new Map<string, RecordRef>();
const waiting = new Map<string, Promise<RecordRef>>();
let running = 0;
const queue: (() => void)[] = [];
const slot = () => new Promise<void>((r) => { if (running < 4) { running++; r(); } else queue.push(() => { running++; r(); }); });
const release = () => { running--; queue.shift()?.(); };

// A session's short reference (`graph-mail://r.<10 letters>`, operating/open_refs.py): it names a
// handle only inside the session that wrote it, so no source read can open it; never asked for.
const SESSION_REF = /^[a-z][a-z-]{1,30}:\/\/r\.[a-z2-7]{10}$/;

export function readRef(h: string): Promise<RecordRef> {
  const known = cache.get(h);
  if (known) return Promise.resolve(known);
  const q = quickRef(h);
  if (q.ready) { cache.set(h, q); return Promise.resolve(q); }
  if (SESSION_REF.test(h)) {
    const gone = { ...q, ready: true, failed: true };
    cache.set(h, gone);
    return Promise.resolve(gone);
  }
  const pending = waiting.get(h);
  if (pending) return pending;
  const p = slot()
    .then(() => getSource(h))
    .then((v) => refFromView(h, v), () => ({ ...q, ready: true, failed: true }))
    .then((r) => { cache.set(h, r); waiting.delete(h); return r; })
    .finally(release);
  waiting.set(h, p);
  return p;
}

/** Readable references for a list of handles; each fills in as its read lands. */
export function useRefs(handles: string[]): Record<string, RecordRef> {
  const key = handles.join("\n");
  const [refs, setRefs] = useState<Record<string, RecordRef>>(() => Object.fromEntries(handles.map((h) => [h, cache.get(h) ?? quickRef(h)])));
  useEffect(() => {
    let live = true;
    setRefs(Object.fromEntries(handles.map((h) => [h, cache.get(h) ?? quickRef(h)])));
    for (const h of handles) void readRef(h).then((r) => { if (live) setRefs((m) => ({ ...m, [h]: r })); });
    return () => { live = false; };
  }, [key]); // eslint-disable-line react-hooks/exhaustive-deps
  return refs;
}

/** A file a job found by searching: links to the same search in SharePoint. */
export function withSearch(r: RecordRef | undefined, queries?: string[]): RecordRef | undefined {
  if (!r || r.href || r.system !== "SharePoint" || !queries?.length) return r;
  const via = queries[0];
  return { ...r, via, href: spSearch(via) };
}

/** How a reference reads in one line: "Sales order OR1000154282, Nature's Way" */
export function refText(r: RecordRef): string {
  if (r.via) return `File found by searching “${r.via}”`;
  const k = r.kind ? r.kind[0].toUpperCase() + r.kind.slice(1) : "Record";
  if (!r.ready) return `${k}, reading…`;
  return [r.id ? `${k} ${r.id}` : r.failed ? `${k} (could not be read)` : k, r.who].filter(Boolean).join(", ");
}

/** Humanised field names and values for the record drawer; empty and internal fields dropped. */
// Sage keeps its order and invoice headers in short upper-case column names: what each means to a
// person, and the bookkeeping columns nobody reads (left out)
const SAGE_LABEL: Record<string, string> = {
  invnumber: "invoice number", invdate: "invoice date", ordnumber: "order number", ponumber: "customer po", customer: "customer number",
  bilname: "bill to", biladdr1: "bill to address", bilcity: "bill to city", bilstate: "bill to state", bilzip: "bill to zip", bilcountry: "bill to country",
  shpname: "ship to", shpaddr1: "ship to address", shpcity: "ship to city", shpstate: "ship to state", shpzip: "ship to zip", shpcountry: "ship to country",
  shipvia: "ship via", shipdate: "ship date", expdate: "expected date", orddate: "order date", datebus: "business date", compdate: "completed on",
  desc: "description", reference: "reference", terms: "terms", termsdesc: "terms", salesper1: "salesperson", enteredby: "entered by",
  cusacctset: "account set", custdisc: "customer discount", invsubtot: "subtotal", invdisc: "discount", invnetnotx: "total before tax",
  invnetwtx: "total including tax", invitmtot: "items total", invmisc: "miscellaneous charges", invtaxtot: "tax", insourcurr: "currency",
  invweight: "weight", location: "location", ordsource: "order source", invtype: "invoice type", ponum: "customer po",
};
const SAGE_NOISE = /^(autotaxcal|dayendnum|disamtover|discavail|hasrtg|audtorg|audtuser|audttime|audtdate|values|idinvc|lastpost|postinv|invuniq|orduniq|ordlines|inprgflag|onhold|prpttype|gotolinenu|sessiondate)$/;
const sageName = (k: string) => { const raw = k.replace(/^row\./, "").toLowerCase(); return SAGE_NOISE.test(raw) ? null : SAGE_LABEL[raw] ?? null; };

// the fields a person looks at first on any record, in this order; the rest follow as the system lists them
const FIRST = ["invoice number", "order number", "status", "number", "no", "bill to", "customer number", "customer po", "invoice date", "order date", "total including tax", "total before tax", "currency", "pay to name", "buy from vendor name", "vendor name", "sell to customer name", "customer name", "order date", "requested receipt date", "promised receipt date", "expected receipt date", "requested delivery date", "posting date", "due date", "total amount including tax", "amount including vat", "total amount excluding tax", "currency code"];
const MONEY_KEY = /amount|total|price|cost|value|balance|subtotal/i;
const MONTHS = ["Jan", "Feb", "Mar", "Apr", "May", "Jun", "Jul", "Aug", "Sep", "Oct", "Nov", "Dec"];

const safeFmtDate = (iso: string, opts: Intl.DateTimeFormatOptions): string => {
  const dt = new Date(iso);
  if (Number.isNaN(dt.getTime())) return iso;
  try {
    return new Intl.DateTimeFormat("en-CA", opts).format(dt);
  } catch {
    return iso;
  }
};

const decodeOdata = (s: string) => s.replace(/_x([0-9A-Fa-f]{4})_/g, (_m, hex: string) => String.fromCharCode(parseInt(hex, 16)));

export function readableFields(v: SourceView): [string, string][] {
  const f = (v.fields ?? {}) as Record<string, string>;
  const sage = v.system === "Sage";
  const out = Object.entries(f)
    .filter(([k]) => !sage || !SAGE_NOISE.test(k.replace(/^row\./, "").toLowerCase()))
    .filter(([k, x]) => {
      if (x == null) return false;
      const s = decodeOdata(String(x)).trim();
      if (!s || /^(?:\[\s*\]|\{\s*\}|null|undefined)$/i.test(s)) return false;
      if (/(^id$|[._]id$|Id$|uuid|guid|^row\.@|@odata|etag|hash|token|^custom_fields\.source$|^audt|^row\.mailbox|^mailbox$)/i.test(k)) return false;
      if (/^[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}$/i.test(s.replace(/^\{|\}$/g, ""))) return false;
      if (/^c[a-z0-9]{20,}$/.test(s) || /^[\[{][\s\S]*[\]}]$/.test(s)) return false;
      return true;
    })
    // Business Central writes 0001-01-01 for a date never set: it is not a date
    .filter(([, x]) => !/^0001-01-01/.test(String(x).trim()))
    .map(([k, x]) => {
      const name = (sage && sageName(k)) || k.replace(/^row\./, "").replace(/^custom_fields\./, "").replace(/[_.]+/g, " ").replace(/([a-z])([A-Z])/g, "$1 $2").trim().toLowerCase();
      const s = decodeOdata(String(x)).trim();
      // ISO dates, and Sage's 8-digit dates on its date columns (20261113)
      const d = /^(\d{4})-(\d{2})-(\d{2})$/.exec(s) ?? (/date|on$/.test(name) && /^(20\d{2})(\d{2})(\d{2})$/.test(s) ? /^(\d{4})(\d{2})(\d{2})$/.exec(s) : null);
      const mon = d ? MONTHS[Number(d[2]) - 1] : undefined;
      const val = d && mon
        ? `${Number(d[3])} ${mon} ${d[1]}`
        : /^\d{4}-\d{2}-\d{2}T00:00:00/.test(s)
          ? safeFmtDate(s, { dateStyle: "medium", timeZone: "UTC" })
          : /^\d{4}-\d{2}-\d{2}T/.test(s)
            ? safeFmtDate(s, { dateStyle: "medium", timeStyle: "short", timeZone: "America/Toronto" })
            : /^-?\d+(\.\d+)?$/.test(s) && MONEY_KEY.test(name)
              ? Number(s).toLocaleString("en-US", { minimumFractionDigits: 2, maximumFractionDigits: 2 })
              : /^(yes|no|true|false)$/i.test(s)
                ? (/^(yes|true)$/i.test(s) ? "Yes" : "No")
                : /^[A-Z]{2,}(?:_[A-Z0-9]{2,})+$/.test(s)
                  ? s.toLowerCase().replace(/_/g, " ").replace(/^[a-z]/, (c) => c.toUpperCase())
                  : s;
      return [name, sage && /^0(\.0+)?$/.test(val) && /discount|charges|weight/.test(name) ? "None" : val] as [string, string];
    });
  const rank = (n: string) => { const i = FIRST.indexOf(n); return i < 0 ? FIRST.length : i; };
  return out
    .map((e, i) => [e, i] as const)
    .sort((a, b) => rank(a[0][0]) - rank(b[0][0]) || a[1] - b[1])
    .slice(0, 40)
    .map(([[name, val]]) => [name[0].toUpperCase() + name.slice(1), val] as [string, string]);
}
