// Display helpers. Money stays a decimal string end to end: it is formatted,
// never parsed into a float or recomputed in the browser.

import type { SourceSystem } from "./types";

// Any control character (C0, DEL) or backslash: browsers drop tabs and newlines from a URL
// and read "\\" as "/", so "/\n/evil.example" or "/\\evil.example" would leave the site.
const URL_UNSAFE = /[\u0000-\u001f\u007f\\]/;
// A fixed origin to resolve a path against: what matters is that it stays on that origin.
const SAME = "https://workbench.invalid";

/** A same-origin path, resolved ("/a/../b" -> "/b"); null when it is anything else. */
function samePath(u: string): string | null {
  if (!u.startsWith("/") || u.startsWith("//") || URL_UNSAFE.test(u)) return null;
  try {
    const parsed = new URL(u, SAME);
    return parsed.origin === SAME ? parsed.pathname + parsed.search + parsed.hash : null;
  } catch {
    return null;
  }
}

/** Only same-origin paths and https links are clickable; anything else (http:, javascript:, data:, //host, control characters, backslashes) is not. */
export function safeHref(url: string | null | undefined): string | null {
  if (!url || typeof url !== "string") return null;
  const u = url.trim();
  if (URL_UNSAFE.test(u)) return null;
  if (u.startsWith("/")) return samePath(u);
  try {
    const parsed = new URL(u);
    return parsed.protocol === "https:" && !parsed.username && !parsed.password ? parsed.href : null;
  } catch {
    return null;
  }
}

/** Only a same-origin path is a valid post-sign-in destination (never the sign-in page itself). */
export function safeNext(next: string | null | undefined): string {
  if (!next || typeof next !== "string") return "/";
  const path = samePath(next);
  if (!path || path === "/signin" || path.startsWith("/signin/") || path.startsWith("/signin?") || path.startsWith("/signin#")) return "/";
  return path;
}

const DECIMAL = /^-?\d+(\.\d+)?$/;

/** "CAD$", "US$", "cad" -> "CAD", "USD", "CAD"; anything else as given (trimmed). */
export function currencyCode(raw: string | null | undefined): string {
  const t = (raw ?? "").trim().toUpperCase();
  const forms: Record<string, string> = { US$: "USD", $US: "USD", C$: "CAD", CA$: "CAD", CAN$: "CAD", CDN$: "CAD", $CAN: "CAD", $CDN: "CAD" };
  if (forms[t]) return forms[t];
  const m = /^[$€£]?([A-Z]{3})[$€£]?$/.exec(t);
  return m ? m[1] : t;
}

/**
 * "12345.5" + "CAD" -> "$12,345.50 CAD": the amount always says its currency, so a
 * Canadian and a US dollar never read alike. Non-decimal input is shown as given.
 */
/**
 * The figure a binary float's noise stands for ("116.25000000000001" -> "116.25"), else null.
 * Only text that is exactly the shortest form of a double (what String(number) writes), at
 * least 15 significant digits long, within 4 units in the last place of a figure with fewer
 * digits: a real figure with many places ("100000000.1234567", "1234.5678901", a 29-digit
 * decimal) is never touched. The backend's ontology.measure.float_residue is the same rule.
 */
export function floatResidue(text: string): string | null {
  if (!/^-?\d+\.\d+$/.test(text)) return null;
  const digits = text.replace(/^-/, "").replace(".", "").replace(/^0+/, "");
  if (digits.length < 15) return null;
  const x = Number(text);
  if (!Number.isFinite(x) || String(x) !== text) return null;
  const slack = 4 * ulp(x);
  const places = text.length - text.indexOf(".") - 1;
  for (let keep = 0; keep < places && keep <= 100; keep++) {
    const near = x.toFixed(keep);
    if (Math.abs(Number(near) - x) <= slack) return near.replace(/^-(0(?:\.0*)?)$/, "$1");
  }
  return null;
}

/** The distance from |x| to the next double above it (one unit in the last place). */
function ulp(x: number): number {
  const box = new Float64Array([Math.abs(x)]);
  const bits = new BigInt64Array(box.buffer);
  bits[0] += BigInt(1);
  return box[0] - Math.abs(x);
}

/**
 * A plain decimal with its whole part grouped ("1234567.125" -> "1,234,567.125"): exact, from
 * its text, never through a float; a float's noise out first (floatResidue). Anything that is
 * not a bare decimal as given.
 */
export function groupDigits(value: string): string {
  const s = String(value ?? "");
  const t = s.trim();
  if (!/^-?\d+(?:\.\d+)?$/.test(t)) return s;
  const v = floatResidue(t) ?? t;
  const neg = v.startsWith("-");
  const [int, frac] = (neg ? v.slice(1) : v).split(".");
  const whole = int.replace(/^0+(?=\d)/, "").replace(/\B(?=(\d{3})+(?!\d))/g, ",");
  return `${neg ? "-" : ""}${whole}${frac !== undefined ? `.${frac}` : ""}`;
}

/** A figure with its unit after it ("1234567.5 kg" -> "1,234,567.5 kg"): the number grouped, the rest as given. */
export function formatNumber(value: string): string {
  const s = String(value ?? "");
  const m = /^(\s*-?\d+(?:\.\d+)?)(\D.*)?$/.exec(s);
  return m ? `${groupDigits(m[1].trim())}${m[2] ?? ""}` : s;
}

/** Each figure carrying a float's noise written as the figure it is (floatResidue). */
export function withoutFloatNoise(text: string): string {
  return text.replace(/(?<![\w.])(-?\d+\.\d{7,})(?![\w.])/g, (m) => floatResidue(m) ?? m);
}

export function formatMoney(amount: string, currency: string, locale = "en-CA"): string {
  const a = withoutFloatNoise(String(amount ?? "").trim());
  const code = currencyCode(currency);
  if (!DECIMAL.test(a)) return `${a} ${code}`.trim();
  const neg = a.startsWith("-");
  const [int, frac = ""] = (neg ? a.slice(1) : a).split(".");
  const grouped = int.replace(/^0+(?=\d)/, "").replace(/\B(?=(\d{3})+(?!\d))/g, ",");
  // exact: trailing zeros past the cents carry no value ("25113.600" -> "25,113.60"), real digits stay
  const f = frac.replace(/0+$/, "");
  const cents = (f + "00").slice(0, Math.max(2, f.length));
  const symbol = currencySymbol(code, locale);
  return `${neg ? "-" : ""}${symbol}${grouped}.${cents}${code ? ` ${code}` : ""}`;
}

/**
 * Exact decimal-string money rounded half-up to 2 decimal places ("9923.208" + "CAD" ->
 * "$9,923.21 CAD"): never uses floats, for order/invoice totals in list tables.
 */
export function formatMoneyCents(amount: string, currency: string, locale = "en-CA"): string {
  const a = withoutFloatNoise(String(amount ?? "").trim());
  const code = currencyCode(currency);
  if (!DECIMAL.test(a)) return `${a} ${code}`.trim();
  const neg = a.startsWith("-");
  const [intRaw, fracRaw = ""] = (neg ? a.slice(1) : a).split(".");
  if (fracRaw.length <= 2) return formatMoney(a, currency, locale);
  const whole = BigInt(intRaw || "0");
  const centsPart = BigInt(fracRaw.slice(0, 2));
  const roundUp = Number(fracRaw[2]) >= 5;
  const totalCents = whole * BigInt(100) + centsPart + (roundUp ? BigInt(1) : BigInt(0));
  const finalInt = (totalCents / BigInt(100)).toString();
  const finalCents = (totalCents % BigInt(100)).toString().padStart(2, "0");
  const grouped = finalInt.replace(/\B(?=(\d{3})+(?!\d))/g, ",");
  const symbol = currencySymbol(code, locale);
  const sign = neg && totalCents !== BigInt(0) ? "-" : "";
  return `${sign}${symbol}${grouped}.${finalCents}${code ? ` ${code}` : ""}`;
}

function currencySymbol(currency: string, locale: string): string {
  try {
    const parts = new Intl.NumberFormat(locale, { style: "currency", currency, currencyDisplay: "narrowSymbol" }).formatToParts(0);
    const sym = parts.find((p) => p.type === "currency")?.value;
    // a symbol that is the code itself adds nothing: the code follows the amount
    return sym && sym !== currency ? sym : "";
  } catch {
    return "";
  }
}

const TZ = "America/Toronto";

/** Today's calendar day where the business is (YYYY-MM-DD): after 7 p.m. in Toronto it is not yet tomorrow. */
export function businessToday(now: Date = new Date()): string {
  return now.toLocaleDateString("en-CA", { timeZone: TZ });
}

/** "29 Oct 2026" (one date style in prose and tables); "29 Oct" with `short` when the year is the current one. */
export function formatDate(iso: string | null | undefined, opts: { short?: boolean; now?: Date } = {}): string {
  if (!iso) return "";
  if (isUnsetDate(iso)) return "";
  const d = new Date(iso);
  if (Number.isNaN(d.getTime())) return iso;
  const dateOnly = /^\d{4}-\d{2}-\d{2}$/.test(iso);
  const timeZone = dateOnly ? "UTC" : TZ;
  const year = Number(d.toLocaleDateString("en-CA", { year: "numeric", timeZone }));
  const thisYear = Number((opts.now ?? new Date()).toLocaleDateString("en-CA", { year: "numeric", timeZone: TZ }));
  return d
    .toLocaleDateString("en-GB", {
      day: "numeric",
      month: "short",
      year: opts.short && year === thisYear ? undefined : "numeric",
      timeZone,
    })
    .replace("Sept", "Sep");
}

/** BC's empty date (0001-01-01) and its kin: no date at all. */
export function isUnsetDate(v: string | null | undefined): boolean {
  return !!v && /^0{3}1-01-01(?:$|[T ])/.test(v.trim());
}

/** "9:34 AM": the clock in Eastern, as the owner reads it. */
export function clockET(d: Date): string {
  return d.toLocaleTimeString("en-US", { hour: "numeric", minute: "2-digit", timeZone: TZ });
}

/** "29 Oct, 6:34 AM ET" (the year when it isn't this one): the app's one date-and-time style, in Eastern. */
export function formatDateTime(iso: string | null | undefined, now: Date = new Date()): string {
  if (!iso) return "";
  // a date with no time is that calendar day, never midnight UTC shown in Toronto (the
  // day before, "8:00 PM")
  if (/^\d{4}-\d{2}-\d{2}$/.test(iso)) return formatDate(iso);
  // a source's date-only column read as a zoneless midnight timestamp is that day too
  if (/^\d{4}-\d{2}-\d{2}[T ]00:00(?::00(?:\.0+)?)?$/.test(iso)) return formatDate(iso.slice(0, 10));
  if (isUnsetDate(iso)) return "";
  const d = new Date(iso);
  if (Number.isNaN(d.getTime())) return iso;
  const sameYear = d.toLocaleDateString("en-CA", { year: "numeric", timeZone: TZ }) === now.toLocaleDateString("en-CA", { year: "numeric", timeZone: TZ });
  const day = d.toLocaleDateString("en-GB", { day: "numeric", month: "short", year: sameYear ? undefined : "numeric", timeZone: TZ }).replace("Sept", "Sep");
  return `${day}, ${clockET(d)} ET`;
}

/** "12:36 PM ET" today, "9 Nov, 12:36 PM ET" before: status lines say when in Eastern, the day only when it isn't today. */
export function eastern(iso?: string | null, now: Date = new Date()): string {
  if (!iso) return "";
  const d = new Date(iso);
  if (Number.isNaN(d.getTime())) return "";
  const day = (x: Date) => x.toLocaleDateString("en-CA", { timeZone: TZ });
  return day(d) === day(now) ? `${clockET(d)} ET` : formatDateTime(iso, now);
}

/** A reliability problem's headline: the server's line up to its first "; ", with its
 * snake_case names in words ("sharepoint_lists capture" reads "sharepoint lists capture"). */
export function opsHeadline(line: string): string {
  return line.split("; ")[0].replace(/_/g, " ");
}

/** A problem as a person reads it at a glance: its first clause (the measurements and the
 * check's own words are a click away under Details). */
export function problemParts(line: string): { head: string; more: string | null } {
  const first = opsHeadline(line);
  const head = first.length > 90 && first.includes(": ") ? first.slice(0, first.indexOf(": ")) : first;
  const more = line.trim() === head.trim() ? null : line;
  return { head, more };
}

/** "5 min ago", "3 h ago", "2 days ago" relative to `now`. */
export function ago(iso: string, now: Date = new Date()): string {
  const d = new Date(iso);
  if (Number.isNaN(d.getTime())) return "";
  const s = Math.max(0, Math.round((now.getTime() - d.getTime()) / 1000));
  if (s < 60) return "just now";
  const m = Math.round(s / 60);
  if (m < 60) return `${m} min ago`;
  const h = Math.round(m / 60);
  if (h < 24) return `${h} h ago`;
  const days = Math.round(h / 24);
  return `${days} day${days === 1 ? "" : "s"} ago`;
}

export function plural(n: number, one: string, many = `${one}s`): string {
  return `${n} ${n === 1 ? one : many}`;
}

/** Every name in one phrase: "A", "A and B", "A, B and C". */
export function listNames(names: string[]): string {
  if (names.length <= 1) return names[0] ?? "";
  return `${names.slice(0, -1).join(", ")} and ${names[names.length - 1]}`;
}

/** Names in a line: each one when there are at most `max`, else their count ("5 people"),
 *  never a list cut short by a count ("A, B and 3 more"). */
export function namesOrCount(names: string[], one: string, many = `${one}s`, max = 3): string {
  return names.length <= max ? listNames(names) : plural(names.length, one, many);
}

export const SYSTEM_LABEL: Record<SourceSystem, string> = {
  BC: "Business Central",
  Portal: "Customer Portal",
  Sage: "Sage",
  FileMaker: "FileMaker",
  Email: "Email",
  Teams: "Teams",
  File: "File",
  MC: "Mission Control",
  Calendar: "Calendar",
  Planner: "Planner",
  Query: "Calculation",
  Workbench: "Workbench",
};

const TYPE_LABELS: Record<string, string> = {
  PurchaseOrder: "Purchase order",
  SalesOrder: "Customer order",
  Customer: "Customer",
  Supplier: "Supplier",
  Vendor: "Supplier",
  Product: "Product",
  Item: "Item",
  FgItem: "Product",
  Batch: "Batch",
  Lot: "Lot",
  InventoryLot: "Lot",
  Person: "Person",
  Employee: "Person",
  Quote: "Quote",
  Shipment: "Shipment",
  Receipt: "Receipt",
  SupplierInvoice: "Supplier invoice",
  PurchaseInvoice: "Supplier invoice",
  RelSageApOpenDocument: "Supplier invoice",
  // short forms some payloads use (AtRisk.kind)
  po: "Purchase order",
  purchase_order: "Purchase order",
  order: "Customer order",
  sales_order: "Customer order",
  customer: "Customer",
  supplier: "Supplier",
  product: "Product",
  item: "Item",
  batch: "Batch",
  lot: "Lot",
  shipment: "Shipment",
  receipt: "Receipt",
  supplier_invoice: "Supplier invoice",
};

/** Server wording in a reader's words: "sales order" is a customer order everywhere. */
export function plainWords(text: string): string {
  return text.replace(/\bsales (orders?)\b/gi, (m, o: string) => (m[0] === "S" ? "Customer " : "customer ") + o);
}

/** "PurchaseOrder" -> "Purchase order"; unknown CamelCase types are split into words, an
 *  initialism kept as written ("MCApproval" -> "MC approval", never "Mcapproval"). */
export function typeLabel(type: string | null | undefined): string {
  if (!type) return "Record";
  if (TYPE_LABELS[type]) return TYPE_LABELS[type];
  const words = type
    .replace(/[_-]+/g, " ")
    .replace(/([a-z0-9])([A-Z])/g, "$1 $2")
    .replace(/([A-Z]+)([A-Z][a-z])/g, "$1 $2")
    .trim()
    .split(/\s+/)
    .filter(Boolean)
    .map((w) => (w.length > 1 && w === w.toUpperCase() && /[A-Z]/.test(w) ? w : w.toLowerCase()));
  if (!words.length) return "Record";
  const first = words[0];
  return [first[0].toUpperCase() + first.slice(1), ...words.slice(1)].join(" ");
}

/** The app route of an object page (same shape as operator_api's open_url). */
export function objectHref(type: string, objectId: string): string {
  return `/object/${encodeURIComponent(type)}/${encodeURIComponent(objectId)}`;
}

/** The record types that have a record page over the business tables (the pages door). */
export const DOOR_KINDS: Readonly<Record<string, "purchase_order" | "sales_order" | "customer" | "supplier">> = {
  PurchaseOrder: "purchase_order",
  SalesOrder: "sales_order",
  Customer: "customer",
  Supplier: "supplier",
};

export type DoorKey = { kind: "purchase_order" | "sales_order" | "customer" | "supplier"; h?: string; record?: string };

/**
 * Where a record's page over the business tables is read from: the door link the server
 * gave (`/order?kind=..&h=..`, `/account?kind=..&h=..`), else the record's own id for a
 * type the door has pages for; null for anything else (the record's own page).
 */
export function doorKey(href: string | null | undefined, type: string, objectId: string): DoorKey | null {
  const m = /^\/(order|account)\?(.*)$/.exec(href ?? "");
  if (m) {
    const q = new URLSearchParams(m[2]);
    const kind = Object.values(DOOR_KINDS).find((k) => k === q.get("kind"));
    const h = q.get("h") ?? "";
    if (kind && h && (m[1] === "order") === (kind === "purchase_order" || kind === "sales_order")) return { kind, h };
    return null;
  }
  const kind = DOOR_KINDS[type];
  return kind && objectId.startsWith(`${type}:`) && objectId.length <= 700 ? { kind, record: objectId } : null;
}

/** The app route that opens a cited source. */
export function sourceHref(handle: string): string {
  return `/source?handle=${encodeURIComponent(handle)}`;
}

/** Replaces raw ISO-8601 timestamps (with or without seconds/microseconds/timezone, compact ±HHMM, or trailing UTC) with readable ET time. */
export function humanizeIsoTimestamps(text: string): string {
  return text.replace(
    /\b\d{4}-\d{2}-\d{2}T\d{2}:\d{2}(?::\d{2}(?:\.\d+)?)?(?:Z|[+-]\d{2}:?\d{2}|\s+UTC)?\b/g,
    (iso) => {
      let normalized = iso.replace(/\s+UTC$/i, "Z");
      if (/[+-]\d{4}$/.test(normalized)) {
        normalized = `${normalized.slice(0, -2)}:${normalized.slice(-2)}`;
      } else if (!/(?:Z|[+-]\d{2}:\d{2})$/i.test(normalized)) {
        normalized = `${normalized}Z`;
      }
      return eastern(normalized) || iso;
    },
  );
}

/**
 * A short server-written note (e.g. AuthConfig.message) shown only if it reads
 * as a plain sentence: no JSON, markup, paths or stack-like text.
 */
export function plainServerNote(text: string | null | undefined): string | null {
  if (!text || typeof text !== "string") return null;
  const t = text.trim();
  if (!t || t.length > 240) return null;
  if (/[{}<>[\]\\`]|Traceback|Error:|\bat \S+:\d+|\/srv\/|\.py\b/.test(t)) return null;
  return t;
}

export function money(m: { amount: string; currency: string } | null | undefined): string {
  return m ? formatMoney(m.amount, m.currency) : "";
}

// ---- plain words for record fields and server text ------------------------------------

const ACRONYM: Record<string, string> = { po: "PO", so: "SO", ao: "AO", eta: "ETA", uom: "UOM", gl: "GL", sku: "SKU", id: "ID", url: "URL", upc: "UPC", fm: "FM", bc: "BC", qc: "QC", coa: "COA", ar: "AR", ap: "AP", gst: "GST", hst: "HST", mo: "MO", oe: "OE", sds: "SDS", tds: "TDS" };
const SYSTEM_PREFIX: Record<string, string> = { bc: "BC", portal: "Portal", fm: "FileMaker", sage: "Sage" };

/** A record field's key without its container: "row.buyFromCity" -> "buyFromCity". */
export function fieldKey(key: string): string {
  return key.replace(/^(?:row|fields|record|values)\./, "");
}

/** "row.buyFromCity" -> "Buy from city"; "bc_fully_received" -> "Fully received"; "custom_fields.fmPoNumber" -> "FM PO number". */
export function fieldLabel(key: string): string {
  const last = fieldKey(key).split(".").pop() ?? key;
  const parts = last
    .replace(/([a-z0-9])([A-Z])/g, "$1_$2")
    .toLowerCase()
    .split(/[_\s-]+/)
    .filter(Boolean);
  // a system prefix ("bc_status") is dropped: the source line names the system
  if (parts.length > 1 && SYSTEM_PREFIX[parts[0]] && parts[0] !== "fm") parts.shift();
  const words = parts.map((p) => ACRONYM[p] ?? p).join(" ");
  const said = words ? words[0].toUpperCase() + words.slice(1) : "Value";
  return said.replace(/^Erp code$/, "Code").replace(/^Vendor (name|number)$/, "Supplier $1");
}

/** Keys, hashes and plumbing of a captured record: never shown as a business field. */
const INTERNAL_KEY =
  /(?:^|\.)(?:@odata\.\w+|id|uuid|guid|etag|e_tag|digest|lineage|kind|source|id_type|change_key|content_sha256|body_sha256|sha256|conversation_id|internet_message_id|parent_folder_id|mailbox|mailbox_upn|authentication_results|body_preview|body_truncated|body_status|original_url|last_seen\w*|lastModifiedDateTime|last_modified|lastModified|systemModifiedAt|systemCreatedAt|recorded_at|superseded_at|native_key|binding|external_id|line_count)$|(?:Id|_id|_ids|Ids|Guid|_sha256|_hash)$|^(?:row\.)?custom_fields\.(?:fmId|fmGeneratedPoId|source)$/;

/** Plumbing a capture keeps beside a record's fields (sync tags, content hashes, schema
 * versions, the API it was read from) and the record's own address (``web_url``: the page
 * shows it as its "Open in …" link, read from the raw fields): a short deny list of the keys
 * the captures write. */
const PLUMBING_KEY = /(?:^|[._])(?:c?tag|etag|ctag|hashes|quick_?xor_?hash|columns_version|field_names|source_api|source_hashes|odata\w*|web_?url|web_?link)$/i;

export function isInternalField(key: string): boolean {
  return INTERNAL_KEY.test(key) || PLUMBING_KEY.test(key);
}

/** A value that is machinery, whatever its field is called: a GUID or GUID-shaped tag
 * ("{F78…},2"), a long hex or base64 digest. Never a business value a person reads. */
const PLUMBING_VALUE = /^(?:"?\{?[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}\}?(?:,\d+)?"?|[0-9a-f]{32,}|[A-Za-z0-9+/]{27}=|"?c:\{[0-9A-F-]{36}\},\d+"?)$/i;

export function isPlumbingValue(value: string): boolean {
  return PLUMBING_VALUE.test(value.trim());
}

const ISO_STAMP = /\b(\d{4}-\d{2}-\d{2})(?:[T ]\d{2}:\d{2}(?::\d{2}(?:\.\d+)?)?(?:Z|[+-]\d{2}:?\d{2})?)?\b/g;

/** Every ISO date or timestamp in a text as "14 Jul 2026" (or "14 Jul" with `short`). */
export function plainDates(text: string, opts: { short?: boolean; now?: Date } = {}): string {
  // a timestamp is the Toronto day it falls on (02:00Z on Nov 1 is Oct 31 there); a
  // date with no time is its own day
  return text.replace(ISO_STAMP, (whole, day: string) => {
    const timed = whole.length > day.length && /[zZ]|[+-]\d{2}:?\d{2}$/.test(whole);
    const shown = formatDate(timed ? whole : day, opts);
    if (!shown || shown === day || shown === whole) return whole;
    // a local time with no zone ("2026-11-23 12:48 PM ET") keeps its time: only the day is said
    return timed ? shown : shown + whole.slice(day.length).replace(/^T/, " ");
  });
}

/** A capture or system name of the engine ("portal_api", "bc") as the system a reader knows. */
const CAPTURE_NAME: Record<string, string> = {
  portal: "Portal", portal_api: "Portal", "portal api": "Portal", bc: "Business Central", business_central: "Business Central",
  mail: "email", graph_mail: "email", email: "email", teams: "Teams", sharepoint: "SharePoint", mc: "Mission Control",
  sage: "Sage", filemaker: "FileMaker", fm: "FileMaker", projection: "Workbench", mirror: "Workbench",
};
const captureName = (raw: string) => CAPTURE_NAME[raw.toLowerCase()] ?? raw.replace(/_/g, " ");

/**
 * The reasoning engine's own vocabulary (capture staleness, lead carriers, tier floors,
 * link names such as `PurchaseOrder.same_record_as`, "not proven complete") said as a
 * business reader would; the meaning is kept, only the plumbing words go. Each clause once.
 */
export function plainReasons(text: string): string {
  if (!/Not settled: |capture is stale|tier floor|lead carrier|[A-Z][a-zA-Z]+\.[a-z_]+ link|not proven complete|read here may be out of date|Lateness is not stated|projector could not read/.test(text)) return text;
  const out = text
    .replace(/^Lateness is not stated:\s*/i, "Can't say yet whether it's late: ")
    .replace(/\bNot settled: /g, "Still to confirm: ")
    .replace(/\blead carrier:\s*/gi, "")
    .replace(/\bthe ([a-z_ ]+?) capture is stale\b/gi, (_m, sys: string) => `the ${captureName(sys)} data is out of date`)
    .replace(/\bthe ([a-z_ ]+?) read here may be out of date\b/gi, (_m, sys: string) =>
      /^(projection|mirror)$/i.test(sys) ? "the Workbench copy of the records is out of date" : `the ${captureName(sys)} data is out of date`)
    .replace(/\ban? [A-Z][a-zA-Z]+\.same_record_as link below the tier floor(?: \(lead\))?(?: is (?:not counted|no)\b)?/g, "a possible match to another copy of this order isn't confirmed")
    .replace(/\ban? [A-Z][a-zA-Z]+\.([a-z_]+) link below the tier floor(?: \(lead\))?(?: is (?:not counted|no)\b)?/g, (_m, l: string) => `an unconfirmed ${l.replace(/_/g, " ")} link`)
    .replace(/\b[A-Z][a-zA-Z]+\.([a-z_]+) link\b/g, (_m, l: string) => `${l.replace(/_/g, " ")} link`)
    .replace(/\s*below the tier floor(?: \(lead\))?/gi, " (unconfirmed)")
    .replace(/\bthe due dates are not proven complete or readable\b/gi, "not every due date could be confirmed")
    .replace(/\bthe projector could not read\b/gi, "couldn't read")
    .replace(/\bnot proven complete\b/gi, "not confirmed complete");
  // "x; x" -> "x": the same reason reached twice
  // a clause's own words: after its last "x: " lead-in, without the closing stop
  const key = (c: string) => c.slice(c.lastIndexOf(": ") + 1).replace(/[.\s]+$/, "").trim().toLowerCase();
  const clauses = out.split(/;\s+/);
  const kept = clauses.filter((c, i) => clauses.findIndex((o) => key(o) === key(c)) === i);
  const joined = kept.join("; ");
  return /[.]$/.test(out) && !/[.]$/.test(joined) ? `${joined}.` : joined;
}

/** "PurchaseOrderLine:bc.purchase_order_lines:{...}" (an object key) -> "Purchase order line". */
const OBJECT_KEY = /\b([A-Z][A-Za-z]+):[a-z][\w]*\.[\w.]+:\{[^}]*\}/g;

/** "1 open order(s) affected" (a source's own wording): the plural the count calls for. */
export function countedWords(text: string): string {
  return text.replace(/\b(?:(\d[\d,]*)(\s+(?:[A-Za-z]+\s+){0,2}?))?([A-Za-z]+)\(s\)/g, (_m, n: string | undefined, between: string | undefined, word: string) => {
    const one = n !== undefined && n.replace(/,/g, "") === "1";
    return `${n ?? ""}${between ?? ""}${one ? word : /(?:s|x|z|ch|sh)$/.test(word) ? `${word}es` : `${word}s`}`;
  });
}

const INLINE_CURRENCY_PREFIX: Readonly<Record<string, string>> = {
  CAD: "CA$",
  USD: "US$",
  EUR: "€",
  GBP: "£",
};

function formatInlineAmount(numStr: string, cur: string): string {
  const clean = numStr.replace(/,/g, "");
  const neg = clean.startsWith("-");
  const unsigned = neg ? clean.slice(1) : clean;
  const [intPart, fracPart] = unsigned.split(".");
  const grouped = intPart.replace(/^0+(?=\d)/, "").replace(/\B(?=(\d{3})+(?!\d))/g, ",");
  const prefix = INLINE_CURRENCY_PREFIX[cur.toUpperCase()] ?? `${cur.toUpperCase()} `;
  const frac = fracPart !== undefined ? `.${fracPart.length === 1 ? `${fracPart}0` : fracPart}` : "";
  return `${neg ? "-" : ""}${prefix}${grouped}${frac}`;
}

/** Format bare inline currency amounts in prose ("1645 CAD" -> "CA$1,645", "2085.06 CAD" ->
 *  "CA$2,085.06", "CAD 55,948.20" -> "CA$55,948.20") without touching already-formatted "$1,645.00 CAD". */
export function formatInlineMoney(text: string): string {
  if (!text || !/\b(?:CAD|USD|EUR|GBP)\b/.test(text)) return text;
  return text
    .replace(
      /(?<![\w$€£.,])(-?\d+(?:,\d{3})*(?:\.\d{1,2})?)\s+(CAD|USD|EUR|GBP)\b/g,
      (_m, amount: string, cur: string) => formatInlineAmount(amount, cur),
    )
    .replace(
      /\b(CAD|USD|EUR|GBP)\s+(-?\d+(?:,\d{3})*(?:\.\d{1,2})?)(?![\w,]|\.\d)/g,
      (_m, cur: string, amount: string) => formatInlineAmount(amount, cur),
    );
}

/** Trim stray trailing periods/separators on phone numbers ("(416) 743-1347 ." -> "(416) 743-1347"),
 *  preserving real extensions like "ext. 204". */
export function cleanPhoneText(value: string): string {
  const t = value.trim();
  if (!t || !/\d/.test(t)) return t;
  return t.replace(/(?<=\d)[\s\u00a0]*[.,;·]+$/, "").trim();
}

/**
 * A server sentence as a business reader reads it: escapes decoded (_x0020_), object keys
 * as their kind, codes (LINE_NOT_INVOICED) as words, ISO dates as dates, percent spacing tightened.
 * Display only.
 */
export function readable(text: string | null | undefined, opts?: { shortDates?: boolean; now?: Date }): string {
  if (!text) return "";
  return plainDates(
    plainReasons(withoutFloatNoise(countedWords(text)))
      .replace(/_x([0-9A-Fa-f]{4})_/g, (_m, hex: string) => String.fromCharCode(parseInt(hex, 16)))
      // "PO PO100109": the number already says what it is
      .replace(/\b(PO|SO) (?=\1-?\d)/g, "")
      // "28 % below" -> "28% below"
      .replace(/(\d)\s+%/g, "$1%")
      .replace(OBJECT_KEY, (_m, type: string) => typeLabel(type))
      .replace(/\b[A-Z]{2,}(?:_[A-Z]{2,})+:\s+(?=\w)/g, "")
      .replace(/\b[A-Z]{2,}(?:_[A-Z]{2,})+\b/g, (code) => code.replace(/_/g, " ").toLowerCase()),
    { short: opts?.shortDates, now: opts?.now },
  );
}

const PROGRESS_UUID = /["“']?[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}["”']?/gi;

/** Never show raw UUIDs in live progress lines. */
export function scrubProgressUuids(text: string): string {
  if (!PROGRESS_UUID.test(text)) return text;
  PROGRESS_UUID.lastIndex = 0;
  return text.replace(PROGRESS_UUID, "that record").replace(/\s{2,}/g, " ").trim();
}

/** Business Central's OData escapes ("Sales_x0020_Shipment", a blank "_x0020_") decoded as UTF-16 code units. */
export function decodeEscapes(text: string): string {
  return text.replace(/_x([0-9A-Fa-f]{4})_/g, (_m, hex: string) => String.fromCharCode(parseInt(hex, 16)));
}

/** A record field's value as shown: lists joined, escapes decoded, dates as dates. */
export function fieldValue(key: string, value: string): string {
  let v = decodeEscapes(withoutFloatNoise(value)).trim();
  if (/^(?:\[\s*\]|\{\s*\}|null|undefined)$/i.test(v)) return "";
  // Suppress raw extractor JSON blobs in evidence/metadata fields on document records (e.g. COA)
  if (/^(?:evidence|extractor|extraction|raw_json|metadata)$/i.test(key.trim()) && (v.startsWith("{") || v.startsWith("["))) {
    return "";
  }
  if (/^\[.*\]$/s.test(v)) {
    try {
      const list = JSON.parse(v);
      if (Array.isArray(list)) {
        v = list
          .map((x) => {
            if (typeof x === "string" || typeof x === "number") return String(x);
            if (x && typeof x === "object") {
              const o = x as Record<string, unknown>;
              const ea = (o.emailAddress && typeof o.emailAddress === "object" ? o.emailAddress : null) as Record<string, unknown> | null;
              return String(o.address ?? o.email ?? ea?.address ?? o.name ?? o.displayName ?? ea?.name ?? "").trim();
            }
            return "";
          })
          .filter((x) => x && !isRawGuid(x))
          .join(", ");
      }
    } catch {
      /* not a list: shown as written */
    }
  }
  if (/(?:^|\.)(?:currency|currencyCode|currency_code)$/i.test(key)) return currencyCode(v);
  if (isUnsetDate(v)) return "Not set";
  if (/^\d{4}-\d{2}-\d{2}(?:[T ][\d:.]+(?:Z|[+-]\d{2}:?\d{2})?)?$/.test(v)) return v.length > 10 ? formatDateTime(v) : formatDate(v);
  // a yes/no field reads as a word in sentence case, never the raw value ("Is online no")
  if (/^(?:true|yes)$/i.test(v)) return "Yes";
  if (/^(?:false|no)$/i.test(v)) return "No";
  return v;
}

/** Projection types that are mappings or plumbing, never a business record to pick. */
export function internalType(type: string | null | undefined): boolean {
  return !!type && /(?:Mapping|EntityMap|Map|Binding|Mirror|Lineage)$/.test(type);
}

// ---- what a cited source is, in a reader's words ---------------------------------------

/** BC API collections and Portal tables -> the kind of record they hold (whole names only). */
const RECORD_KIND: [RegExp, string][] = [
  [/^purchase_?order_?lines?$/i, "PO line"],
  [/^purchase_?orders?$/i, "Purchase order"],
  [/^(?:purchase_?)?receipts?$/i, "Receipt"],
  [/^purchase_?invoices?$/i, "Purchase invoice"],
  [/^sales_?orders?$/i, "Customer order"],
  [/^sales_?invoices?$/i, "Customer invoice"],
  [/^(?:vendors?|suppliers?|ap_vendor)$/i, "Supplier"],
  [/^ar_customer$/i, "AR record"],
  [/^oe_?order_?headers?$/i, "Sage order"],
  [/^oe_?order_?details?$/i, "Sage order line"],
  [/^customers?$/i, "Customer"],
  [/^(?:items?|products?)$/i, "Item"],
  [/^manufacturing_?orders?$/i, "Manufacturing order"],
  [/^assembly_?orders?$/i, "Assembly order"],
  [/^batch_?calibrations?$/i, "Batch calibration"],
  [/^(?:batch|batches|batch_?records?)$/i, "Batch"],
  [/^lots?$/i, "Lot"],
  [/^item_?ledger_?entr(?:y|ies)$/i, "Item ledger entry"],
];

function kindOf(name: string): string | null {
  const n = name.replace(/([a-z])([A-Z])/g, "$1_$2").replace(/\s+/g, "_");
  for (const [re, kind] of RECORD_KIND) if (re.test(n)) return kind;
  return null;
}

/** The kind of record a source handle points at ("bc://…/purchaseOrders/…" -> "Purchase order"), or null. */
export function recordKind(handle: string | null | undefined, label?: string | null): string | null {
  const h = handle ?? "";
  // a SharePoint list's row is a list item, whatever its list (the server labels it "Document")
  if (h.startsWith("sharepoint-list://")) return "SharePoint list item";
  let names: string[] = [];
  if (h.startsWith("bc://")) names = h.slice(5).split(/[/@?]/);
  else if (h.startsWith("api://")) {
    const table = (h.slice(6).split("/")[0] ?? "").split(".").pop() ?? "";
    names = [table, table.replace(/^(?:app|fm|rel|gen|sage)_/, "")];
  }
  for (const n of names) {
    const k = kindOf(n);
    if (k) return k;
  }
  const l = (label ?? "").replace(/^(?:Portal|BC|Sage|FileMaker)\s+/i, "").trim();
  if (!l || /production|sandbox|^email message$|^record$/i.test(l)) return null;
  return kindOf(l) ?? l[0].toUpperCase() + l.slice(1);
}

const RAW_GUID = /^(?:[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}|[0-9a-f]{24,})$/i;

/** True when text is a raw GUID or long hex hash (never a human-readable record title). */
export function isRawGuid(text: string | null | undefined): boolean {
  if (!text) return false;
  const t = text.trim().replace(/^\{|\}$/g, "");
  return RAW_GUID.test(t);
}

/** "PurchaseOrder" + "106093" -> "PO 106093"; a label that already says what it is stays. */
export function recordLabel(type: string | null | undefined, label: string): string {
  // "PO PO100095" (a type word before a number that already carries it) is said once
  const l = label.trim().replace(/^(PO|SO) (?=\1[- ]?\d)/i, "").replace(/^(PO|SO)(?=\d)/, "$1 "); // "PO100095" reads as "PO 100095", like the rest
  // never show a raw GUID or hash as a record title or link label
  if (isRawGuid(l)) return typeLabel(type);
  // a linked order whose number its source left empty arrives as the bare prefix: say so
  if (/^(?:PO|SO)$/i.test(l)) return `${l.toUpperCase()} (no number on record)`;
  if (/^\d[\w-]*$/.test(l)) {
    if (/^PurchaseOrder$|^purchase_order$/.test(type ?? "")) return `PO ${l}`;
    if (/^SalesOrder$|^sales_order$/.test(type ?? "")) return `SO ${l}`;
    if (/^Lot$|^lot$/.test(type ?? "")) return `Lot ${l}`;
    if (/^Batch$|^batch$/.test(type ?? "")) return `Batch ${l}`;
  }
  return l.replace(/^(PO|SO) (?=\1[- ]?\d)/i, "").replace(/^AO (AO-)/, "$1").replace(/^MO (AO-)/, "MO $1");
}

/** A number typed the way recordLabel shows it ("PO 100109", "SO 154555") as the record holds it
 *  ("PO100109"), so search finds what the app displays (12-01 walk: "PO 100109" found nothing). */
export function searchTermOf(q: string): string {
  return q.trim().replace(/^(PO|SO)\s+(?=\d)/i, (_m, p: string) => p.toUpperCase());
}

/** "9680 USD" / "14,611.33 CAD" in prose -> "$9,680.00 USD": an amount that names its currency reads as money. */
export function proseMoney(text: string): string {
  return text.replace(/(^|[\s(])(-?\d{1,3}(?:,\d{3})+(?:\.\d{1,2})?|-?\d{3,}(?:\.\d{1,2})?)\s(USD|CAD|EUR|GBP)\b/g, (_m, pre: string, n: string, cur: string) => `${pre}${formatMoney(n.replace(/,/g, ""), cur)}`);
}

/** A mail field of the captured message ("row.from"), shown as a person reads it. */
export function mailField(fields: Record<string, string> | null | undefined, name: string): string {
  const v = fields?.[`row.${name}`] ?? fields?.[name];
  return v ? fieldValue(name, v) : "";
}

/** True when an ISO date or time falls on a day before today (Eastern): the only time a page tells
 * a person how old its data is. Anything unreadable is not called old. */
export function isBeforeToday(iso: string | null | undefined, now: Date = new Date()): boolean {
  if (!iso) return false;
  const d = /^\d{4}-\d{2}-\d{2}$/.test(iso) ? iso : new Date(iso).toLocaleDateString("en-CA", { timeZone: "America/New_York" });
  if (!/^\d{4}-\d{2}-\d{2}$/.test(d)) return false;
  return d < now.toLocaleDateString("en-CA", { timeZone: "America/New_York" });
}

const KNOWN_FIRST_NAMES = [
  "christopher", "alexandra", "alexander", "elizabeth", "katherine", "catherine", "stephanie",
  "samantha", "benjamin", "nicholas", "jonathan", "kimberly", "victoria", "michelle", "jennifer",
  "margaret", "patricia", "kathleen", "virginia", "lawrence", "rebecca", "melissa", "jessica",
  "natalie", "vanessa", "valerie", "heather", "shannon", "crystal", "tiffany", "courtney",
  "brittany", "kristen", "kristin", "cynthia", "deborah", "dorothy", "frances", "marilyn",
  "theresa", "brandon", "anthony", "matthew", "richard", "william", "charles", "gregory",
  "jeffrey", "stephen", "patrick", "cameron", "zachary", "raymond", "russell", "phillip",
  "timothy", "kenneth", "michael", "taylor", "daniel", "andrew", "joseph",
  "thomas", "robert", "ashley", "amanda", "rachel", "lauren", "hannah", "nicole",
  "andrea", "angela", "brenda", "denise", "evelyn", "gloria", "janice", "judith",
  "martha", "pamela", "sandra", "sharon", "shirley", "teresa", "justin", "joshua",
  "steven", "nathan", "jordan", "morgan", "oliver", "sophia", "olivia", "claire",
  "derek", "trevor", "travis", "craig", "keith", "bruce", "wayne", "roger", "ralph",
  "eugene", "bobby", "victor", "martin", "ernest", "philip", "frank", "dennis",
  "jerry", "larry", "terry", "albert", "arthur", "jesse", "dylan", "bryan", "billy",
  "austin", "connor", "caleb", "gavin", "colin", "grant", "blake", "chase", "miles",
  "shane", "deepak", "rajesh", "sanjay", "vikram", "aditya", "nikhil", "hassan", "sarah",
  "emily", "megan", "david", "james", "kevin", "brian", "jason", "peter", "scott",
  "aaron", "tyler", "casey", "jamie", "chris", "henry", "katie", "chloe", "grace",
  "maria", "marie", "linda", "karen", "nancy", "susan", "helen", "diane", "diana",
  "julie", "julia", "kelly", "irene", "janet", "joyce", "laura", "paula", "wendy",
  "priya", "anita", "rohit", "pooja", "rahul", "arjun", "karan", "rohan", "tariq",
  "brent", "allen", "john", "mark", "paul", "sean", "adam", "alex", "nick", "matt",
  "mike", "dave", "luke", "noah", "liam", "ethan", "jacob", "lucas", "mason", "logan",
  "owen", "jack", "kate", "anna", "emma", "lisa", "ruth", "amit", "neha", "omar",
  "kyle", "chad", "brad", "todd", "troy", "kurt", "carl", "alan", "evan", "cole",
  "dean", "drew", "finn", "gage", "joel", "kane", "lane", "neil", "noel", "reid",
  "ross", "seth", "tate", "wade", "zack", "zach", "donna", "ming", "chen", "ying",
  "dan", "tom", "rob", "bob", "sam", "ben", "max", "leo", "eli", "ian", "ali", "roy",
].sort((a, b) => b.length - a.length);

const NOT_A_PERSON_PREFIX = new Set([
  "note", "update", "status", "summary", "reason", "warning", "alert", "error", "info",
  "action", "todo", "subject", "from", "to", "cc", "bcc", "re", "fw", "fwd", "batch",
  "order", "invoice", "customer", "supplier", "item", "hold", "draft", "reply", "task",
  "question", "answer", "reminder", "follow", "followup", "urgent", "fyi", "ref",
]);

function titleWord(w: string): string {
  if (!w) return "";
  if (w.length >= 2 && w === w.toUpperCase() && /[A-Z]/.test(w)) return w;
  return w[0].toUpperCase() + w.slice(1).toLowerCase();
}

function splitJammedHandle(token: string): string[] | null {
  if (!/^[a-z]{5,28}$/.test(token)) return null;
  for (const first of KNOWN_FIRST_NAMES) {
    if (token.startsWith(first) && token.length - first.length >= 3) {
      const rest = token.slice(first.length);
      if (/[aeiouy]/.test(rest)) return [first, rest];
    }
  }
  return null;
}

/**
 * Format a sender/author string into a clean human display name without raw username handles:
 * "taylorvalton" -> "Taylor Valton", "taylor.valton@plx.com" -> "Taylor Valton",
 * "Taylor Valton <tv@plx.com>" -> "Taylor Valton", "YMCA of Oakville" -> "YMCA of Oakville".
 */
export function formatPersonName(raw: string | null | undefined): string {
  const trimmed = (raw ?? "").trim();
  if (!trimmed) return "";
  // "Display Name <email@domain>" -> "Display Name"
  const angle = /^([^<>]+?)\s*<[^>]+>$/.exec(trimmed);
  const base = angle ? angle[1].trim().replace(/^["']|["']$/g, "") : trimmed;
  // Already a multi-word name with proper casing (preserve companies/acronyms like "YMCA of Oakville")
  if (/\s/.test(base)) {
    if (base !== base.toLowerCase()) return base;
    return base.split(/\s+/).filter(Boolean).map(titleWord).join(" ");
  }
  // Strip email domain when present
  const local = base.includes("@") ? base.split("@")[0].trim() : base;
  if (!local) return "";
  // Preserve explicit all-caps acronyms (e.g. "PLX", "FURGENICS")
  if (local.length >= 2 && local === local.toUpperCase() && /[A-Z]/.test(local)) return local;
  // Separated handles: taylor.valton, taylor_valton, taylor-valton
  if (/[._-]/.test(local)) {
    const parts = local.split(/[._-]+/).filter(Boolean);
    if (parts.length > 0) return parts.map(titleWord).join(" ");
  }
  // CamelCase handles: taylorValton, TaylorValton
  if (/[a-z][A-Z]/.test(local)) {
    const parts = local.split(/(?<=[a-z])(?=[A-Z])/).filter(Boolean);
    if (parts.length > 1) return parts.map(titleWord).join(" ");
  }
  // Jammed lowercase handles: taylorvalton -> Taylor Valton
  const jammed = splitJammedHandle(local.toLowerCase());
  if (jammed) return jammed.map(titleWord).join(" ");
  return titleWord(local);
}

/**
 * Clean a raw handle prefix at the start of a summary/task line (e.g. "taylorvalton: Build...")
 * and remove duplicate sender prefixes when the row already displays `knownPerson`.
 */
export function cleanLeadingHandle(text: string, knownPerson?: string | null): string {
  const m = /^([A-Za-z][A-Za-z0-9._@-]{2,40}):\s+([\s\S]+)$/.exec(text);
  if (!m) return text;
  const [, rawPrefix, rest] = m;
  const lower = rawPrefix.toLowerCase();
  if (NOT_A_PERSON_PREFIX.has(lower)) return text;
  const formattedPrefix = formatPersonName(rawPrefix);
  const formattedKnown = knownPerson ? formatPersonName(knownPerson) : "";
  const rawKnownLocal = (knownPerson ?? "").replace(/@.*/, "").trim().toLowerCase();
  // Avoid duplicating the sender prefix when the row already renders it right before this text
  if (formattedKnown && (formattedPrefix.toLowerCase() === formattedKnown.toLowerCase() || lower.replace(/@.*/, "") === rawKnownLocal)) {
    return rest;
  }
  const looksLikeRawHandle =
    rawPrefix.includes("@") ||
    /[._-]/.test(rawPrefix) ||
    /[a-z][A-Z]/.test(rawPrefix) ||
    splitJammedHandle(lower) !== null;
  if (looksLikeRawHandle) return `${formattedPrefix}: ${rest}`;
  return text;
}

const PREFIXED_CODE_RE = /^(PO|SO|IN|AO|OR|QT|BATCH|LOT|INVOICE)(?:[\s#:.-]+|(?=\d))([A-Z0-9][A-Z0-9._/-]*)$/i;

type ParsedAlias = {
  compact: string;
  prefix: string | null;
  bare: string | null;
};

function parseRecordAlias(raw: string): ParsedAlias | null {
  const trimmed = raw.trim().toUpperCase().replace(/\s+/g, " ");
  if (!trimmed) return null;
  const compact = trimmed.replace(/[\s#-]+/g, "");
  if (!compact) return null;
  const m = PREFIXED_CODE_RE.exec(trimmed);
  if (m) {
    const prefix = m[1].toUpperCase();
    const bare = m[2].replace(/[\s#-]+/g, "");
    return { compact, prefix, bare: bare || null };
  }
  return { compact, prefix: null, bare: null };
}

function isSameRecordAlias(a: ParsedAlias, b: ParsedAlias): boolean {
  if (a.compact === b.compact) return true;
  if (a.prefix && !b.prefix && a.bare !== null && a.bare === b.compact) return true;
  if (!a.prefix && b.prefix && b.bare !== null && b.bare === a.compact) return true;
  return false;
}

/**
 * Clean an "Also numbered" alias string against the record's primary displayed code or title.
 * Deduplicates case-insensitively, removes any alias matching a primary code, and returns null
 * when no other aliases remain so the caller can omit the row.
 */
export function cleanAlsoNumbered(
  rawAliases: string | null | undefined,
  primaryCodes: ReadonlyArray<string | null | undefined>,
): string | null {
  if (!rawAliases) return null;
  const primaries: ParsedAlias[] = [];
  for (const primary of primaryCodes) {
    if (!primary) continue;
    for (const piece of [primary, primary.split(" · ")[0]]) {
      const parsed = piece ? parseRecordAlias(piece) : null;
      if (parsed) primaries.push(parsed);
    }
  }
  const seen: ParsedAlias[] = [];
  const kept: string[] = [];
  for (const part of rawAliases.split(/[,;]+/)) {
    const clean = part.trim();
    if (!clean) continue;
    const parsed = parseRecordAlias(clean);
    if (!parsed) continue;
    if (seen.some((s) => isSameRecordAlias(s, parsed))) continue;
    if (primaries.some((p) => isSameRecordAlias(p, parsed))) continue;
    seen.push(parsed);
    kept.push(clean);
  }
  return kept.length > 0 ? kept.join(", ") : null;
}

/** Resolve an ExploreNode-like reference to its safe app URL. */
export function nodeHref(n: { open_url?: string | null; type: string; object_id: string }): string {
  return safeHref(n.open_url) ?? objectHref(n.type, n.object_id);
}

/** The next step as one instruction that names the supplier; other rules keep the server's words. */
export function stepWords(rule: string | null | undefined, text: string, who: string | null): string {
  const them = who ?? "the supplier";
  switch (rule) {
    case "no_confirmation":
      return `Ask ${them} to confirm a delivery date`;
    case "late_ask_supplier":
      return `Ask ${them} for a confirmed delivery date`;
    case "undated_ask_date":
      return `Ask ${them} for a delivery date and record it on the order`;
    default:
      return readable(text);
  }
}
