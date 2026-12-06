// What a record page says first, derived from the object page payload only: the facts by
// their field, the lead sentence, at most two badges, four numbers, the key facts, and the
// lists (messages by thread, activity by month, related by type). Display only: nothing
// is recomputed that the server did not state; an unknown value is left out, never guessed.

import { cleanPhoneText, currencyCode, decodeEscapes, formatDate, formatDateTime, formatInlineMoney, formatMoney, isRawGuid, plainWords, plural, readable, recordLabel, SYSTEM_LABEL, typeLabel } from "./format";
import { etaShown as etaHeadline } from "./eta";
import { lateness, recordState, type Shown, type Status } from "./status";
import type { Fact, LinkedItem, LinkGroup, LinkRef, ObjectPage, ObjectRef, PoTrail, Source, TimelineEvent } from "./types";

export interface RecordFact {
  key: string;
  label: string;
  value: string;
  source?: Source;
}

/** Repairs broken naive trailing-"s" singularization from backend labels ("Portal order entrie" -> "Portal order entry", "Portal batche" -> "Portal batch"). */
const BROKEN_SINGULARS: readonly [RegExp, (m: string) => string][] = [
  [/\b([A-Za-z]+)ie\b/g, (m) => {
    const low = m.toLowerCase();
    // Preserve genuine English words ending in -ie (e.g. movie, cookie, brownie, rookie, calorie,erie, tie, die, lie, pie)
    if (!/(?:entr|deliver|compan|inventor|activit|propert|summar|quantit|categor|facilit|histor|memor|inquir|factor|batter|countr|industr|librar|agenc|polic|currenc|warrant|variet|priorit|entit|part|cop|repl|suppl)ie$/.test(low)) return m;
    return `${m.slice(0, -2)}${m.endsWith("IE") ? "Y" : "y"}`;
  }],
  [/\b(batch|match|branch|patch|watch|switch|dispatch|box|tax|status|address|class|glass|process|business|access|progress|loss|cross|pass|press|mess|less)e\b/gi, (m) => m.slice(0, -1)],
];

export function fixBrokenSingular(text: string): string {
  if (!text) return text;
  let out = text;
  for (const [re, fn] of BROKEN_SINGULARS) out = out.replace(re, fn);
  return out;
}

/** Capitalise known business acronyms in fact labels ("Customer po" -> "Customer PO"). */
export function normalizeFactLabel(label: string): string {
  const cleaned = fixBrokenSingular(label);
  return cleaned
    .replace(/\b(po|ao|sku|uom|eta|qc|coa|cad|usd|erp)\b/gi, (m) => m.toUpperCase())
    .replace(/^(ar|ap|so)\b(?=\s|$)/i, (m) => m.toUpperCase());
}

/** Format a quantity string with thousands separators, preserving any trailing unit ("8000 each" -> "8,000 each"). */
function formatQuantityValue(raw: string, defaultUnit?: [string, string]): string {
  const t = raw.trim();
  const bare = /^(-?\d+(?:\.\d+)?)$/.exec(t);
  if (bare) {
    const n = Number(bare[1]);
    if (Number.isFinite(n)) {
      const formatted = n.toLocaleString("en-CA");
      return defaultUnit ? `${formatted} ${n === 1 ? defaultUnit[0] : defaultUnit[1]}` : formatted;
    }
  }
  const withUnit = /^(-?\d+(?:\.\d+)?)\s+(.+)$/.exec(t);
  if (withUnit) {
    const n = Number(withUnit[1]);
    if (Number.isFinite(n)) return `${n.toLocaleString("en-CA")} ${withUnit[2]}`;
  }
  return raw;
}

const DATE_FIELD_KEYS = [
  "row.received_at", "received_at", "receivedDateTime", "row.receivedDateTime",
  "row.sent_at", "sent_at", "sentDateTime", "row.sentDateTime",
  "row.date", "date", "row.created_at", "created_at", "createdDateTime",
  "row.modified_at", "modified_at", "lastModifiedDateTime", "at", "timestamp",
] as const;

/** Resolves a valid ISO/date timestamp for a LinkedItem from its own `at`, its source fields, or a matching timeline event. */
export function resolveLinkedDate(item: LinkedItem, timeline?: TimelineEvent[]): string | null {
  if (item.at && item.at.trim()) return item.at.trim();
  const fields = item.source?.fields;
  if (fields) {
    for (const k of DATE_FIELD_KEYS) {
      const v = fields[k];
      if (typeof v === "string" && /^\d{4}-\d{2}-\d{2}/.test(v.trim())) return v.trim();
    }
    for (const [k, v] of Object.entries(fields)) {
      if (/(?:date|time|sent|received|created|_at)$/i.test(k) && typeof v === "string" && /^\d{4}-\d{2}-\d{2}/.test(v.trim())) {
        return v.trim();
      }
    }
  }
  const handle = item.source?.handle;
  if (timeline && timeline.length > 0) {
    if (handle) {
      const byHandle = timeline.find((e) => e.at && e.source?.handle === handle);
      if (byHandle?.at) return byHandle.at;
    }
    if (item.kind === "email" || item.kind === "teams") {
      const wantSubj = threadSubject(item.label).toLowerCase();
      if (wantSubj.length >= 4) {
        const bySubj = timeline.find((e) => {
          if (!e.at || (item.kind === "email" ? e.system !== "Email" : e.system !== "Teams")) return false;
          const clean = threadSubject(e.title.replace(/^(?:Email|Teams message)\s+/i, "").replace(/\s+(?:received|sent)$/i, "")).toLowerCase();
          return clean === wantSubj;
        });
        if (bySubj?.at) return bySubj.at;
      }
    }
  }
  return null;
}

/** A fact's field key ("bc_status" -> "status"), its label and value ("Status (BC): Open"). */
export function factMap(facts: Fact[] | undefined): Map<string, RecordFact> {
  const out = new Map<string, RecordFact>();
  for (const f of facts ?? []) {
    const m = /^([^:]{1,60}):\s?([\s\S]*)$/.exec(readable(f.text));
    if (!m) continue;
    const src = f.sources[0];
    const rawKey = Object.keys(src?.fields ?? {})[0] ?? m[1];
    const key = rawKey
      .replace(/^(?:row\.)/, "")
      .replace(/([a-z])([A-Z])/g, "$1_$2")
      .toLowerCase()
      .replace(/^(?:bc|portal|sage)_/, "")
      .replace(/[^a-z0-9]+/g, "_");
    out.set(key, { key, label: normalizeFactLabel(m[1].replace(/\s*\((?:BC|Portal|Sage)\)\s*$/, "").trim()), value: m[2].trim(), source: src });
  }
  return out;
}

/** The record the first of ``keys`` present is read from. */
const srcOf = (f: Map<string, RecordFact>, ...keys: string[]): Source | undefined => keys.map((k) => f.get(k)).find((x) => x && x.value !== "")?.source;

const get = (f: Map<string, RecordFact>, ...keys: string[]) => {
  for (const k of keys) {
    const v = f.get(k)?.value;
    if (v !== undefined && v !== "") return v;
  }
  return undefined;
};

/** "1,993.33 CAD" / "1993.33" + currency -> "$1,993.33 CAD"; anything else as given. */
export function moneyText(value: string | undefined, currency?: string): string | undefined {
  if (!value) return undefined;
  const m = /^(-?[\d,]+(?:\.\d+)?)\s*([A-Za-z$]{3,4})?$/.exec(value.trim());
  if (!m) return value;
  const cur = m[2] ? currencyCode(m[2]) : currency;
  return cur ? formatMoney(m[1].replace(/,/g, ""), cur) : m[1];
}

const isZero = (v: string | undefined) => !!v && /^-?0+(?:[.,]0+)?(?:\s*[A-Z]{3})?$/.test(v.trim());

/** BC's "Blocked" field: "" / "_x0020_" / "No" are not blocked; "All", "Ship", "Invoice" are. */
export function isBlocked(v: string | undefined): boolean {
  const t = (v ?? "").replace(/_x0020_/g, " ").trim();
  return !!t && !/^(?:no|none|false|0)$/i.test(t);
}

const BLOCKED_WORDS: Record<string, string> = { all: "Blocked for everything", ship: "Blocked for shipping", invoice: "Blocked for invoicing", no: "Not blocked", none: "Not blocked" };

/** BC's Blocked field says what is blocked in one word ("All"): said as a phrase; any other field or value stays as it is. */
export function blockedWords(label: string, value: string): string {
  return (/^blocked$/i.test(label.trim()) && BLOCKED_WORDS[decodeEscapes(value).trim().toLowerCase()]) || value;
}

export interface StatSpec {
  label: string;
  value: string;
  caption?: string;
  status?: Status;
  /** The stat opens this source in the drawer. */
  source?: Source;
}

export interface RecordHead {
  title: string;
  counterpart?: ObjectRef | { label: string; open_url?: string; object_id?: undefined; type?: undefined } | null;
  subline?: string | null;
  lead?: string | null;
  leadStatus?: Status;
  badges: Shown[];
  stats: StatSpec[];
  /** `source`: the record the value is read from, opened from the value. */
  keyFacts: { label: string; value: string; status?: Status; source?: Source }[];
  askLabel: string;
}

function related(obj: ObjectPage, type: RegExp): ObjectRef[] {
  return (obj.related ?? []).filter((r) => type.test(r.type));
}

/** The receipt step's "1 of 18 KG", if the trail states one. */
/** A quantity as shown: at most 2 decimals ("1.6904" -> "1.69"), thousands grouped. */
const qty = (n: number) => n.toLocaleString("en-CA", { maximumFractionDigits: 2 });

/**
 * The PO's one partial receipt ("1.69 of 2 kg", 85%). Several partial receipts are several
 * lines (or deliveries) whose sum is not known to be the order's: said as a count of lines
 * short ({ got: "Partly", of: "", lines }), never as one line's figures.
 */
export function receivedOf(trail: PoTrail | undefined): { got: string; of: string; uom: string; pct: number | null; lines?: number } | null {
  const found: { a: number; b: number; uom: string }[] = [];
  for (const s of trail?.steps ?? []) {
    if (s.kind !== "receipt") continue;
    const m = /(\d[\d,.]*)\s+of\s+(\d[\d,.]*)\s*([A-Za-z]+)?/.exec(s.title);
    if (m) found.push({ a: Number(m[1].replace(/,/g, "")), b: Number(m[2].replace(/,/g, "")), uom: (m[3] ?? "").toLowerCase() });
  }
  if (found.length === 0) return null;
  if (found.length > 1) return { got: "Partly", of: "", uom: "", pct: null, lines: found.length };
  const { a, b, uom } = found[0];
  if (!Number.isFinite(a) || !Number.isFinite(b)) return null;
  return { got: qty(a), of: qty(b), uom, pct: b > 0 ? Math.round((a / b) * 100) : null };
}

/** The needed-by date: the due-date step's, else the verdict's. */
function neededBy(trail: PoTrail | undefined): string | null {
  for (const s of trail?.steps ?? []) {
    if (s.kind === "due_date") {
      const m = /(\d{4}-\d{2}-\d{2})/.exec(s.title);
      if (m) return m[1];
    }
  }
  const m = /needed-by date (\d{4}-\d{2}-\d{2})|requested-by date (\d{4}-\d{2}-\d{2})/.exec(trail?.verdict ?? "");
  return m ? (m[1] ?? m[2]) : null;
}

/** "Mar 28, 2026" or "2026-03-28" -> "28 Mar 2026". */
function asDate(v: string | undefined): string | undefined {
  if (!v) return undefined;
  if (/^\d{4}-\d{2}-\d{2}/.test(v)) return formatDate(v);
  const d = new Date(`${v} 12:00 UTC`);
  return Number.isNaN(d.getTime()) ? v : formatDate(d.toISOString().slice(0, 10));
}

function poHead(obj: ObjectPage, f: Map<string, RecordFact>): RecordHead {
  const trail = (obj.trail?.trails ?? [])[0];
  const supplierRef = related(obj, /^(?:Supplier|Vendor)$/)[0];
  const supplier = get(f, "vendor_name", "supplier_name", "supplier") ?? supplierRef?.label;
  const status = get(f, "status");
  const draft = /^draft$/i.test(status ?? "");
  const closed = /^(?:closed|complete|completed|cancelled|canceled|received|invoiced|void|done)\b/i.test((status ?? "").trim());
  const conflict = (obj.conflicts ?? []).find((c) => /status/i.test(c.field));
  // no trail: the page's own status says the lateness ("Late by 12 days …")
  const statusDays = /(\d+)\s+days?\b/.exec(obj.status?.text ?? "")?.[1];
  const late = closed
    ? null
    : trail
      ? lateness(trail.state, trail.days_late, { draft })
      : /^(?:late|on_time|not_due)$/.test(obj.status?.state ?? "")
        ? lateness(obj.status.state, obj.status.state === "late" && statusDays ? Number(statusDays) : null)
        : null;
  const etaShown = trail?.eta ? etaHeadline(trail.eta) : null;
  const got = receivedOf(trail);
  const needed = neededBy(trail);
  const currency = get(f, "currency");
  let lead: string | null = null;
  let leadStatus: Status | undefined;
  if (conflict && conflict.values.length >= 2) {
    lead = `${conflict.values.map((v) => `${systemOf(v.source)} says ${v.value}`).join("; ")}. Check with Purchasing before acting.`;
    leadStatus = "suspect";
  } else if (draft) {
    lead = "Draft in Business Central; not sent to the supplier yet.";
  } else if (closed) {
    lead = `${status}.`;
  } else if (trail?.state === "late") {
    const who = supplier ?? "The supplier";
    const confirmed = trail.eta?.state === "confirmed";
    const parts = [
      typeof trail.days_late === "number" ? `${trail.days_late} ${trail.days_late === 1 ? "day" : "days"} late.` : "Late.",
      confirmed ? `${who} has confirmed a date` : trail.eta?.state === "lead_only" ? `${who} mentioned a date but hasn't confirmed it` : `${who} hasn't confirmed a date`,
    ];
    lead = `${parts[0]} ${parts[1]}${got ? (got.lines ? ", and part of it has arrived" : `, and ${got.got} of ${got.of}${got.uom ? ` ${got.uom}` : ""} ${got.got === "1" ? "has" : "have"} arrived`) : ""}.`;
  } else if (trail?.state === "on_time") {
    lead = `On time.${needed ? ` Due ${formatDate(needed)}.` : ""}`;
  } else if (trail?.state === "not_due") {
    lead = `Not due yet.${needed ? ` Needed by ${formatDate(needed)}.` : ""}`;
  } else if (/received|complete|closed/i.test(status ?? "")) {
    lead = `${status}.`;
  }
  const badges = [late, etaShown].filter((b): b is Shown => !!b).slice(0, 2);
  const total = moneyText(get(f, "total_cost", "total_amount_including_tax", "total_amount", "total"), currency);
  const ordered = asDate(get(f, "order_date", "document_date"));
  const stats: StatSpec[] = [];
  if (total) stats.push({ label: "Total", value: total.replace(/\s+[A-Z]{3}$/, ""), caption: currency ?? total.split(" ").pop() });
  if (needed)
    stats.push({
      label: "Needed by",
      value: formatDate(needed),
      caption: trail?.state === "late" && typeof trail.days_late === "number" ? `${trail.days_late} days ago` : undefined,
      status: trail?.state === "late" ? "late" : undefined,
    });
  if (got) stats.push({ label: "Received", value: got.lines ? got.got : `${got.got} of ${got.of}${got.uom ? ` ${got.uom}` : ""}`, caption: got.lines ? `${got.lines} receipts short of their lines` : got.pct !== null ? `${got.pct}%` : undefined, status: got.pct !== null && got.pct < 100 && trail?.state === "late" ? "risk" : undefined });
  if (ordered) stats.push({ label: "Ordered", value: ordered, caption: f.get("order_date")?.source ? "Open in Business Central" : undefined, source: f.get("order_date")?.source });
  const code = get(f, "vendor_number", "supplier_number", "vendor_no");
  const keyFacts = [
    { label: "Status", value: status ?? "" },
    { label: "Supplier", value: [supplier, code ? `(${code})` : null].filter(Boolean).join(" ") },
    { label: "Currency", value: currency ?? "" },
    { label: "Buyer", value: get(f, "purchaser", "buyer", "owner") ?? "" },
    { label: "Your reference", value: get(f, "your_reference", "vendor_invoice_number") ?? "" },
    ...otherNumbers(f, obj.label),
  ];
  const number = recordLabel(obj.type, obj.label);
  return {
    title: number,
    counterpart: supplierRef ?? (supplier ? { label: supplier } : null),
    subline: usefulSummary(obj, supplier),
    lead: lead ?? fallbackLead(obj),
    leadStatus,
    badges,
    stats,
    keyFacts,
    askLabel: number,
  };
}

/** A PO's other numbers, each named by the system that holds it (a Portal PO migrated from
 * FileMaker holds the Portal's series number PO100380 beside FileMaker's PO5447, its title):
 * a number is never shown under another system's name, and the title's own is not repeated. */
function otherNumbers(f: Map<string, RecordFact>, title: string): { label: string; value: string }[] {
  const key = (v: string) => v.toUpperCase().replace(/[^A-Z0-9]/g, "");
  const shown = new Set([key(title)]);
  const own = f.get("po_number");
  const out: { label: string; value: string }[] = [];
  for (const [label, value] of [
    ["FileMaker number", get(f, "fm_po_number")],
    ["Sage number", get(f, "sage_po_number")],
    [own?.source?.system ? `${systemOf(own.source).replace(/^The /, "")} number` : "PO number", own?.value],
    ["Portal number", get(f, "portal_number")],
  ] as const) {
    if (!value || shown.has(key(value))) continue;
    shown.add(key(value));
    out.push({ label, value });
  }
  return out;
}

function systemOf(s: Source): string {
  return s.system === "BC" ? "Business Central" : s.system === "Portal" ? "The Portal" : s.system;
}

/** The server's summary, kept only when it adds a fact (not the type, the name, or the status again). */
function usefulSummary(obj: ObjectPage, counterpart?: string): string | null {
  const s = formatInlineMoney(fixBrokenSingular(readable(obj.summary).trim()));
  if (!s) return null;
  const t = fixBrokenSingular(obj.type_label || typeLabel(obj.type)).toLowerCase();
  if (s.toLowerCase() === t || s === obj.type || s === obj.label) return null;
  if (counterpart && s.startsWith(counterpart)) return null;
  if (/no supplier confirmation|not established/i.test(s)) return null;
  return s;
}

/** The status sentence when it says something; "not established" says nothing. */
function fallbackLead(obj: ObjectPage): string | null {
  if (!obj.status || /not_established|not_applicable|^read$|^reading$/i.test(obj.status.state)) return null;
  return formatInlineMoney(readable(obj.status.text));
}

function supplierHead(obj: ObjectPage, f: Map<string, RecordFact>): RecordHead {
  const name = obj.label;
  const blocked = isBlocked(get(f, "blocked"));
  const balance = get(f, "balance", "balance_due");
  const currency = get(f, "currency");
  const pos = supplierPos(obj);
  const lateRows = (obj.late_lines ?? []).filter((l) => l.days_late !== 0);
  const days = /Late by (\d+) days/i.exec(obj.status?.text ?? "")?.[1];
  const lateN = new Set(lateRows.map((l) => l.line)).size || (obj.status?.state === "late" ? 1 : 0);
  const owe = balance === undefined ? null : isZero(balance) ? `Nothing is owed to ${name}.` : `Owed to them: ${moneyText(balance, currency)}.`;
  const lead = [
    blocked ? `${name} is blocked in Business Central.` : null,
    lateN > 0 ? `${plural(lateN, "purchase order")} ${lateN === 1 ? "is" : "are"} late${days ? `, by ${lateN === 1 ? "" : "up to "}${days} days` : ""}.` : pos.count ? `No late purchase orders. ${plural(pos.count, "order")} on record.` : null,
    owe,
  ]
    .filter(Boolean)
    .join(" ");
  const lastMsg = supplierLastMessage(obj);
  const stats: StatSpec[] = [
    { label: "POs on record", value: pos.count === null ? "Not counted" : String(pos.count), caption: pos.caption },
    { label: "Late", value: String(lateN), status: lateN > 0 ? "late" : undefined, caption: days ? `up to ${days} days` : undefined },
  ];
  if (balance !== undefined) stats.push({ label: "Owed to supplier", value: moneyText(balance, currency) ?? balance });
  stats.push(
    lastMsg === "not_read"
      ? { label: "Last message", value: "Not read", caption: "the account's mail could not be read" }
      : { label: "Last message", value: lastMsg ? formatDate(lastMsg.at, { short: true }) : "None found", caption: lastMsg?.label, source: lastMsg?.source },
  );
  return {
    title: name,
    subline: null,
    lead: lead || null,
    badges: blocked ? [{ status: "late", label: "Blocked" }] : [],
    stats,
    keyFacts: [
      { label: "Code", value: get(f, "code", "vendor_number", "number") ?? "" },
      { label: "Currency", value: currency ?? "" },
      { label: "Blocked", value: blocked ? "Blocked in Business Central" : f.has("blocked") ? "No" : "", status: blocked ? "late" : undefined },
      { label: "Payment terms", value: get(f, "payment_terms", "payment_terms_code") ?? "", source: srcOf(f, "payment_terms", "payment_terms_code") },
    ],
    askLabel: name,
  };
}

/**
 * The supplier's purchase orders as its account summary counts them (`obj.supplier`: every PO
 * placed with the account, never the few the page lists; its Business Central pilot orders are
 * left out of it and said, its drafts are apart and said beside); `count` null when the summary
 * says they could not be counted. A page
 * without the summary (an older page) counts the purchase orders it lists.
 */
export function supplierPos(obj: ObjectPage): { count: number | null; caption?: string } {
  const s = obj.supplier;
  if (!s) return { count: related(obj, /^PurchaseOrder$/).length };
  if (typeof s.orders_total !== "number") return { count: null, caption: "could not be counted" };
  const said = [
    s.pilot ? `${s.pilot} BC pilot left out` : null,
    s.drafts ? `plus ${plural(s.drafts, "draft")}` : null,
  ].filter(Boolean);
  return { count: s.orders_total, caption: said.length ? said.join(", ") : undefined };
}

/**
 * The supplier's last message: the newest one the account summary finds (`obj.supplier`,
 * every message tied to the account this reader may read), "not_read" when the summary says
 * its mail could not be read; a page without the summary, the newest the page lists.
 */
export function supplierLastMessage(obj: ObjectPage): { at: string; label: string; source: Source } | "not_read" | null {
  const s = obj.supplier;
  if (!s) return latestMessage(obj);
  const m = s.last_message;
  if (m?.at && m.source) return { at: m.at, label: threadSubject(m.label), source: m.source };
  return (s.not_established ?? []).some((n) => n.startsWith("Last message")) ? "not_read" : null;
}

function latestMessage(obj: ObjectPage): { at: string; label: string; source: Source } | null {
  const msgs = (obj.linked ?? [])
    .filter((l) => l.kind === "email" || l.kind === "teams")
    .map((l) => ({ item: l, at: resolveLinkedDate(l, obj.timeline) }))
    .filter((x): x is { item: LinkedItem; at: string } => !!x.at);
  msgs.sort((a, b) => b.at.localeCompare(a.at));
  if (msgs[0]) return { at: msgs[0].at, label: threadSubject(msgs[0].item.label), source: msgs[0].item.source };
  // the quick read can arrive with undated documents only: the dated mail in its activity
  // still answers (a page never says "None found" beside mail it lists)
  const mail = (obj.timeline ?? []).filter((e) => (e.system === "Email" || e.system === "Teams") && e.at && e.source).sort((a, b) => (b.at ?? "").localeCompare(a.at ?? ""))[0];
  return mail ? { at: mail.at!, label: threadSubject(mail.title.replace(/^Email\s+/, "").replace(/\s+(?:received|sent)$/, "")), source: mail.source! } : null;
}

function customerHead(obj: ObjectPage, f: Map<string, RecordFact>): RecordHead {
  const c = obj.customer;
  const blocked = isBlocked(get(f, "blocked"));
  const balance = get(f, "balance_due", "balance");
  const currency = get(f, "currency");
  const limit = get(f, "credit_limit");
  const open = c?.open_orders;
  const legal = (obj.conflicts ?? []).find((x) => x.field === "name")?.values.find((v) => v.trusted)?.value;
  // the account codes, each named by the system that holds it ("Customer Portal code KH ·
  // account no. AQUIS12"), never a bare row of codes beside the name (owner walk 11-17 C4)
  const sys = (key: string) => {
    const s = srcOf(f, key)?.system;
    return s ? (SYSTEM_LABEL as Record<string, string>)[s] ?? s : null;
  };
  const code = get(f, "code", "customer_code", "idcust");
  const erp = get(f, "erp_code");
  const codes = [
    code ? `${sys("code") ? `${sys("code")} code` : "Code"} ${code}` : null,
    erp && erp !== code ? `${sys("erp_code") === SYSTEM_LABEL.BC ? "Business Central no." : "Account no."} ${erp}` : null,
  ];
  const lead = [
    blocked ? "Blocked in Business Central." : null,
    balance !== undefined ? (isZero(balance) ? "No balance owing." : `Balance ${moneyText(balance, currency)} owing.`) : null,
    typeof open === "number" ? `${plural(open, "open order")}.` : null,
  ]
    .filter(Boolean)
    .join(" ");
  const stats: StatSpec[] = [];
  if (typeof open === "number") stats.push({ label: "Open orders", value: String(open) });
  if (typeof c?.orders_total === "number") stats.push({ label: "Orders", value: String(c.orders_total) });
  else if (typeof c?.orders_at_least === "number") stats.push({ label: "Orders", value: `${c.orders_at_least}+` });
  const last = [...(c?.recent_orders ?? []), ...(c?.open_list ?? [])].map((o) => o.date).filter(Boolean).sort().pop();
  if (last) stats.push({ label: "Last order", value: formatDate(last) });
  if (balance !== undefined) stats.push({ label: "Balance", value: moneyText(balance, currency) ?? balance });
  if (limit !== undefined) stats.push({ label: "Credit limit", value: isZero(limit) ? "No limit set" : (moneyText(limit, currency) ?? limit) });
  const curConflict = (obj.conflicts ?? []).some((x) => /currency/i.test(x.field));
  return {
    title: obj.label,
    subline: codes.filter(Boolean).join(" · ") || null,
    lead: lead || null,
    badges: blocked ? [{ status: "late", label: "Blocked" }] : [],
    stats: stats.slice(0, 4),
    keyFacts: [
      { label: "Also named", value: legal && legal !== obj.label ? legal : "" },
      { label: "Currency", value: currency ?? "", status: curConflict ? "suspect" : undefined },
      { label: "Business line", value: titleCase(get(f, "business_line")) ?? "", source: srcOf(f, "business_line") },
      { label: "Payment terms", value: get(f, "payment_terms", "payment_terms_code") ?? "", source: srcOf(f, "payment_terms", "payment_terms_code") },
      { label: "Credit limit", value: limit === undefined ? "" : isZero(limit) ? "No credit limit set" : (moneyText(limit, currency) ?? limit), source: srcOf(f, "credit_limit") },
      { label: "Blocked", value: blocked ? "Blocked in Business Central" : f.has("blocked") ? "No" : "", status: blocked ? "late" : undefined },
    ],
    askLabel: obj.label,
  };
}

function titleCase(v: string | undefined): string | undefined {
  if (!v) return v;
  return v === v.toUpperCase() ? v[0] + v.slice(1).toLowerCase() : v;
}

/** The production steps an assembly order went through (from its activity) and those not on record. */
export function productionSteps(obj: ObjectPage): { label: string; at?: string; done: boolean }[] {
  const verbs = ["Created", "Allocated", "Manufactured", "Committed", "Realized", "Filled", "Shipped"];
  const seen = new Map<string, string>();
  for (const e of obj.timeline ?? []) {
    const verb = /^(\w+):/.exec(e.title)?.[1];
    if (verb && verbs.includes(verb) && e.at && (!seen.has(verb) || seen.get(verb)! < e.at)) seen.set(verb, e.at);
  }
  const out: { label: string; at?: string; done: boolean }[] = verbs.filter((v) => seen.has(v)).map((v) => ({ label: v, at: seen.get(v), done: true }));
  for (const n of obj.not_found ?? []) {
    const step = /^(\w+) of /.exec(n.what)?.[1];
    if (step && !out.some((o) => o.label.toLowerCase().startsWith(step.toLowerCase().slice(0, 4)))) out.push({ label: step, done: false });
  }
  return out;
}

function aoHead(obj: ObjectPage, f: Map<string, RecordFact>): RecordHead {
  const status = get(f, "status");
  const product = related(obj, /^(?:Product|Item)$/)[0];
  const batch = related(obj, /^Batch$/)[0];
  const missing = (obj.not_found ?? []).map((n) => /^(\w+) of /.exec(n.what)?.[1]).filter(Boolean) as string[];
  const steps = productionSteps(obj);
  const realized = steps.find((s) => s.label === status && s.at);
  const missingWords = missing.length ? `${joinWords(missing.map((m, i) => (i === 0 ? m : m.toLowerCase())))} ${missing.length === 1 ? "isn't" : "aren't"} on record.` : "";
  const lead = [status ? `${status}${realized?.at ? ` on ${formatDate(realized.at, { short: true })}` : ""}.` : null, missingWords || null].filter(Boolean).join(" ");
  const made = get(f, "made_quantity", "produced_quantity", "quantity_produced", "actual_quantity", "output_quantity");
  const ordered = get(f, "ordered_pieces", "ordered_quantity", "quantity");
  const expected = get(f, "expected_quantity");
  const stats: StatSpec[] = [];
  if (ordered) stats.push({ label: "Ordered", value: formatQuantityValue(ordered, ["pc", "pcs"]) });
  if (expected !== undefined) stats.push({ label: "Expected", value: formatQuantityValue(expected) });
  stats.push({ label: "Made", value: made ? formatQuantityValue(made) : "not recorded", status: made ? undefined : "risk" });
  if (batch) stats.push({ label: "Batch", value: batch.label });
  return {
    title: obj.label,
    counterpart: product ?? null,
    subline: null,
    lead: lead || fallbackLead(obj),
    badges: [
      status ? { status: recordState(status), label: status } : null,
      missing.length ? { status: "risk" as Status, label: `${plural(missing.length, "step")} missing` } : null,
    ].filter((b): b is Shown => !!b),
    stats,
    keyFacts: [
      { label: "Status", value: status ?? "" },
      { label: "Product", value: product?.label ?? "" },
      { label: "Sample quantity", value: get(f, "sample_quantity") ?? "" },
    ],
    askLabel: obj.label,
  };
}

function joinWords(xs: string[]): string {
  return xs.length <= 1 ? (xs[0] ?? "") : `${xs.slice(0, -1).join(", ")} and ${xs[xs.length - 1]}`;
}

const MONTHS = ["jan", "feb", "mar", "apr", "may", "jun", "jul", "aug", "sep", "oct", "nov", "dec"];

/** True when a value is empty or an empty serialized literal ("[]", "{}", "null"). */
export function emptyFactValue(raw: string | null | undefined): boolean {
  if (!raw) return true;
  const t = raw.trim();
  return !t || /^(?:\[\s*\]|\{\s*\}|null|undefined)$/i.test(t);
}

function collectJsonStrings(v: unknown, out: string[]): void {
  if (typeof v === "string") {
    const s = v.trim();
    if (s && !emptyFactValue(s) && !isRawGuid(s)) out.push(s);
    return;
  }
  if (Array.isArray(v)) {
    for (const item of v) collectJsonStrings(item, out);
    return;
  }
  if (v && typeof v === "object") {
    const o = v as Record<string, unknown>;
    const ea = (o.emailAddress && typeof o.emailAddress === "object" ? o.emailAddress : null) as Record<string, unknown> | null;
    const name = typeof (o.name ?? o.displayName ?? o.display_name ?? ea?.name) === "string" ? String(o.name ?? o.displayName ?? o.display_name ?? ea?.name).trim() : "";
    const addr = typeof (o.address ?? o.email ?? ea?.address) === "string" ? String(o.address ?? o.email ?? ea?.address).trim() : "";
    if (name && addr && name.toLowerCase() !== addr.toLowerCase()) {
      out.push(`${name} (${addr})`);
    } else if (addr || name) {
      out.push(addr || name);
    }
  }
}

/** Parse a JSON array/object string (e.g. "[]" or '["a@b.com"]') into unique strings, or null when not JSON. */
export function parseJsonStringList(raw: string): string[] | null {
  const t = raw.trim();
  if (!t.startsWith("[") && !t.startsWith("{")) return null;
  try {
    const parsed = JSON.parse(t);
    const out: string[] = [];
    collectJsonStrings(parsed, out);
    return [...new Set(out)];
  } catch {
    return null;
  }
}

/** A fact's date or structured list formatted for a reader; empty containers ("[]", "{}") become "". */
export function factValue(raw: string): string {
  // BC's OData escapes ("Sales_x0020_Shipment") read as the text they stand for; the stored value is unchanged.
  const decoded = decodeEscapes(raw);
  const value = decoded === raw ? raw : decoded.trim();
  const v = value.trim();
  if (emptyFactValue(v)) return "";
  const list = parseJsonStringList(v);
  if (list !== null) return list.join(", ");
  if (/^\d{4}-\d{2}-\d{2}$/.test(v)) return formatDate(v) || v;
  if (/^\d{4}-\d{2}-\d{2}T\d{2}:\d{2}/.test(v)) return formatDateTime(v) || value;
  if (/^-?[\d,]+\.\d+\s[A-Z]{3}$/.test(v)) return moneyText(v) ?? value; // "25,113.600 USD" -> "$25,113.60 USD"
  const m = /^([A-Za-z]{3})[a-z]*\.? (\d{1,2}), (\d{4})$/.exec(v);
  const mon = m ? MONTHS.indexOf(m[1].toLowerCase()) : -1;
  if (!m || mon < 0) return value;
  return formatDate(`${m[3]}-${String(mon + 1).padStart(2, "0")}-${m[2].padStart(2, "0")}`) || value;
}

/** A label that names an identifier (a customer PO, an invoice or lot number, a code): its
 * value is a reference to read as written ("50023359"), never an amount to total or group. */
export function identifierLabel(label: string): boolean {
  return /\b(?:po|so|id|ids|code|ref|reference|number|no|subject|title|invoice|order|lot|batch|account|document|receipt|shipment|phone|fax|zip|postal|sku|upc|gtin|barcode)\b/i.test(label)
    && !/\b(?:total|amount|value|price|cost|balance|qty|quantity|due|paid|tax|discount|weight)\b/i.test(label);
}

/** Row keys a person never reads: surrogate ids and sync stamps ("Ord uniq", "Row version"). */
const INTERNAL_FACT = /(?:^|_)(?:\w*uniq|row_?version|etag|system_?id|last_modified_date_time|body_sha256|content_sha256|body_truncated|body_status|native_key|external_id)$/i;

/** Technical identifiers & internal handles moved out of primary Details into a collapsed disclosure. */
const TECHNICAL_KEY = /^(?:mailbox|mailbox_id|mailbox_upn|tenant_id|object_id|oid|guid|uuid|conversation_id|internet_message_id|parent_folder_id|ical_uid|series_master_id|change_key)$/i;
const TECHNICAL_LABEL = /^(?:mailbox|mailbox id|tenant id|object id|oid|guid|uuid|conversation id|internet message id|parent folder id|ical uid|series master id|change key)$/i;

/** True when a fact should stay out of the primary Details card (internal handles, UUIDs, surrogate IDs). */
export function isTechnicalFact(key: string, label: string, value: string): boolean {
  return INTERNAL_FACT.test(key) || /\buniq\b/i.test(label) || TECHNICAL_KEY.test(key) || TECHNICAL_LABEL.test(label.trim()) || isRawGuid(value);
}

/** Non-surrogate technical facts (e.g. Mailbox GUID, Conversation ID) kept out of primary Details for optional disclosure. */
export function technicalFactsOf(obj: ObjectPage): RecordHead["keyFacts"] {
  const f = factMap(obj.facts);
  const out: RecordHead["keyFacts"] = [];
  for (const x of f.values()) {
    if (INTERNAL_FACT.test(x.key) || /\buniq\b/i.test(x.label)) continue;
    const v = factValue(x.value);
    if (emptyFactValue(v)) continue;
    if (TECHNICAL_KEY.test(x.key) || TECHNICAL_LABEL.test(x.label.trim()) || isRawGuid(v)) {
      out.push({ label: x.label, value: v, source: x.source });
    }
  }
  return out;
}

/** The fact holding a record's own number, by type ("Shipment number" on a shipment). */
const OWN_NUMBER: Record<string, string[]> = { Shipment: ["shipment_number"], SalesInvoice: ["invoice_number"], CreditMemo: ["credit_memo_number"] };

/** True when a label is an internal object key or a raw GUID/hash, never a title to show. */
function isInternalLabel(label: string): boolean {
  const t = label.trim();
  return !t || /:\{|^[A-Za-z]+:[a-z]+\./.test(t) || isRawGuid(t);
}

/** Deduplicated non-internal facts from the payload, keeping each fact's source. */
function cleanFacts(f: Map<string, RecordFact>, excludeLabels: RegExp = /^name$/i, limit = 8): RecordHead["keyFacts"] {
  const prepared = [...f.values()].map((x) => {
    const raw = blockedWords(x.label, factValue(x.value));
    const val = /\b(?:phone|fax|tel(?:ephone)?)\b/i.test(x.label) ? cleanPhoneText(raw) : raw;
    return { ...x, formatted: val };
  });
  return prepared
    .filter((x) => !excludeLabels.test(x.label) && !emptyFactValue(x.formatted) && !isTechnicalFact(x.key, x.label, x.formatted))
    .filter((x, i, all) => all.findIndex((y) => y.formatted === x.formatted && aliasLabels(y.label, x.label)) === i)
    .slice(0, limit)
    .map((x) => ({ label: x.label, value: x.formatted, source: x.source }));
}

function linkedRef(obj: ObjectPage, type: RegExp, role?: string): ObjectRef | null {
  if (role) {
    const hit = (obj.links ?? []).find((g) => g.role === role)?.records?.[0];
    if (hit) return hit;
  }
  const fromLinks = (obj.links ?? []).find((g) => type.test(g.type))?.records?.[0];
  return fromLinks ?? related(obj, type)[0] ?? null;
}

/** Whether a batch has not been manufactured yet (so QC status "On-Hold" is never a hold badge). */
export function isUnmadeBatch(f: Map<string, RecordFact>, statusText?: string): boolean {
  const st = (statusText ?? get(f, "status") ?? "").trim().toLowerCase();
  if (st === "cancelled") return false;
  const made = /^(?:realized|completed|manufactured|filled|shipped|released|closed|done)$/i.test(st);
  if (made) return false;
  const realizedDate = get(f, "realized_date", "made_date", "completed_date");
  if (realizedDate) return false;
  const produced = get(f, "produced_quantity", "made_quantity", "actual_quantity", "output_quantity");
  if (produced && !isZero(produced)) return false;
  return !st || /^(?:planned|scheduled|draft|open|new|allocated|committed|not started|pending|unmade)$/i.test(st) || !realizedDate;
}

function salesOrderHead(obj: ObjectPage, f: Map<string, RecordFact>): RecordHead {
  const customerRef = linkedRef(obj, /^Customer$/, "customer");
  const customer = get(f, "customer_name", "customer", "sell_to_customer_name") ?? customerRef?.label;
  const ownNo = get(f, "order_number", "number");
  const rawName = (isInternalLabel(obj.label) ? (ownNo ? recordLabel("SalesOrder", ownNo) : typeLabel("SalesOrder")) : recordLabel("SalesOrder", obj.label))
    .replace(/^SO\s+(?=(?:OR|SO)[- ]?\d)/i, "");
  const status = get(f, "status");
  const currency = get(f, "currency", "currency_code");
  const statusBadge: Shown | null = status
    ? { status: recordState(status), label: status }
    : obj.status && !/not_established|^read$|^reading$/i.test(obj.status.state)
      ? { status: recordState(obj.status.state), label: shortState(obj.status.state) }
      : null;
  const chosen: RecordHead["keyFacts"] = [
    { label: "Status", value: status ?? "", source: srcOf(f, "status") },
    { label: "Customer", value: customer ?? "", source: srcOf(f, "customer_name", "customer", "sell_to_customer_name") },
    { label: "Customer PO", value: get(f, "external_document_number", "customer_po", "customer_po_number") ?? "", source: srcOf(f, "external_document_number", "customer_po", "customer_po_number") },
    { label: "Currency", value: currency ?? "", source: srcOf(f, "currency", "currency_code") },
    { label: "Rep", value: get(f, "salesperson", "salesperson_code", "rep") ?? "", source: srcOf(f, "salesperson", "salesperson_code", "rep") },
    { label: "Ordered", value: asDate(get(f, "order_date", "document_date")) ?? "", source: srcOf(f, "order_date", "document_date") },
    { label: "Needed by", value: asDate(get(f, "requested_delivery_date", "promised_delivery_date", "shipment_date", "requested_date", "required_date")) ?? "", source: srcOf(f, "requested_delivery_date", "promised_delivery_date", "shipment_date", "requested_date", "required_date") },
  ].filter((k) => k.value);
  const seen = new Set(chosen.map((k) => k.value.toLowerCase()));
  for (const extra of cleanFacts(f, /^(?:name|status|customer|customer name|currency|order date|document date|requested delivery date|requested date|required date|salesperson|rep)$/i, 6)) {
    if (!seen.has(extra.value.toLowerCase()) && chosen.length < 8) chosen.push(extra);
  }
  return {
    title: rawName,
    counterpart: customerRef ?? (customer ? { label: customer } : null),
    subline: usefulSummary(obj, customer),
    lead: fallbackLead(obj),
    badges: statusBadge && statusBadge.label ? [statusBadge] : [],
    stats: [],
    keyFacts: chosen,
    askLabel: rawName,
  };
}

function productHead(obj: ObjectPage, f: Map<string, RecordFact>): RecordHead {
  const code = get(f, "item_code", "code", "erp_code", "sku", "number");
  const name = isInternalLabel(obj.label) ? (get(f, "description", "display_name", "name") ?? code ?? typeLabel(obj.type)) : recordLabel(obj.type, obj.label);
  const category = get(f, "category", "item_category_code");
  const uom = get(f, "uom", "base_unit_of_measure", "unit");
  const blocked = isBlocked(get(f, "blocked"));
  const activeRaw = get(f, "active");
  const inactive = activeRaw !== undefined && /^(?:no|false|0|inactive)$/i.test(activeRaw.trim());
  const currency = get(f, "currency", "currency_code");
  const onHand = get(f, "on_hand", "inventory", "quantity_on_hand");
  const unitCost = get(f, "unit_cost");
  const unitPrice = get(f, "unit_price");
  const stats: StatSpec[] = [];
  if (onHand !== undefined) stats.push({ label: "On hand", value: onHand, caption: uom, source: srcOf(f, "on_hand", "inventory", "quantity_on_hand") });
  if (unitCost !== undefined && !isZero(unitCost)) {
    const m = moneyText(unitCost, currency) ?? unitCost;
    stats.push({ label: "Unit cost", value: m.replace(/\s+[A-Z]{3}$/, ""), caption: /\s([A-Z]{3})$/.exec(m)?.[1] ?? currency, source: srcOf(f, "unit_cost") });
  }
  if (unitPrice !== undefined && !isZero(unitPrice)) {
    const m = moneyText(unitPrice, currency) ?? unitPrice;
    stats.push({ label: "Unit price", value: m.replace(/\s+[A-Z]{3}$/, ""), caption: /\s([A-Z]{3})$/.exec(m)?.[1] ?? currency, source: srcOf(f, "unit_price") });
  }
  const badges: Shown[] = [];
  if (blocked) badges.push({ status: "late", label: "Blocked" });
  else if (inactive) badges.push({ status: "neutral", label: "Inactive" });
  else if (activeRaw !== undefined && /^(?:yes|true|1|active)$/i.test(activeRaw.trim())) badges.push({ status: "ok", label: "Active" });
  const subline = [code && code !== name ? code : null, category].filter(Boolean).join(" · ") || usefulSummary(obj);
  return {
    title: name,
    subline,
    lead: fallbackLead(obj),
    badges,
    stats,
    keyFacts: cleanFacts(f),
    askLabel: name,
  };
}

function batchHead(obj: ObjectPage, f: Map<string, RecordFact>): RecordHead {
  const code = get(f, "batch_code", "batch_number");
  const name = isInternalLabel(obj.label) ? (code ? recordLabel("Batch", code) : typeLabel("Batch")) : recordLabel("Batch", obj.label);
  const productRef = linkedRef(obj, /^(?:Product|Item|FgItem)$/);
  const product = get(f, "product", "product_name") ?? productRef?.label;
  const lot = get(f, "lot_number", "lot");
  const status = get(f, "status");
  const qc = get(f, "quality_status", "qc_status");
  const cancelled = /^cancelled$/i.test((status ?? "").trim());
  const unmade = isUnmadeBatch(f, status);
  const qcHold = /\b(?:hold|quarantine)\b/i.test(qc ?? "") || /\b(?:hold|quarantine)\b/i.test(obj.status?.state ?? "");
  const badges: Shown[] = [];
  if (cancelled) {
    badges.push({ status: "neutral", label: "Cancelled" });
  } else if (unmade) {
    badges.push({ status: "neutral", label: status || "Not made yet" });
  } else {
    if (status) badges.push({ status: recordState(status), label: status });
    if (qcHold) badges.push({ status: "risk", label: "On hold" });
    else if (qc && /released|pass/i.test(qc)) badges.push({ status: "ok", label: qc });
  }
  const planned = get(f, "planned_quantity");
  const produced = get(f, "produced_quantity");
  const scheduled = asDate(get(f, "scheduled_date"));
  const made = asDate(get(f, "realized_date"));
  const stats: StatSpec[] = [];
  if (planned) stats.push({ label: "Planned", value: formatQuantityValue(planned), source: srcOf(f, "planned_quantity") });
  if (produced && !isZero(produced)) stats.push({ label: "Produced", value: formatQuantityValue(produced), source: srcOf(f, "produced_quantity") });
  else if (unmade) stats.push({ label: "Produced", value: "Not made yet" });
  if (made) stats.push({ label: "Made", value: made, source: srcOf(f, "realized_date") });
  else if (scheduled) stats.push({ label: "Scheduled", value: scheduled, source: srcOf(f, "scheduled_date") });
  return {
    title: name,
    counterpart: productRef ?? (product ? { label: product } : null),
    subline: lot ? `Lot ${lot}` : usefulSummary(obj, product),
    lead: unmade && qcHold ? "Not made yet; QC status reads on hold." : fallbackLead(obj),
    badges: badges.slice(0, 2),
    stats,
    keyFacts: cleanFacts(f),
    askLabel: name,
  };
}

function lotHead(obj: ObjectPage, f: Map<string, RecordFact>): RecordHead {
  const lotNo = get(f, "lot_number", "lot");
  const name = isInternalLabel(obj.label) ? (lotNo ? recordLabel("Lot", lotNo) : typeLabel("Lot")) : recordLabel("Lot", obj.label);
  const productRef = linkedRef(obj, /^(?:Product|Item|FgItem)$/) ?? linkedRef(obj, /^(?:Supplier|Vendor)$/);
  const productName = get(
    f,
    "product_name",
    "item_name",
    "material_name",
    "product",
    "item_description",
    "raw_material_name",
    "description",
  );
  const status = get(f, "quality_status", "qc_status", "status");
  const badges: Shown[] = [];
  if (status) {
    const st = /\b(?:hold|quarantine)\b/i.test(status) ? "risk" : /expired/i.test(status) ? "late" : /\b(?:released|pass|passed|approved)\b/i.test(status) ? "ok" : recordState(status);
    badges.push({ status: st, label: status });
  } else if (obj.status && !/not_established|^read$|^reading$/i.test(obj.status.state)) {
    const label = shortState(obj.status.state);
    if (label) badges.push({ status: recordState(obj.status.state), label });
  }
  const qtyVal = get(f, "quantity_on_hand", "on_hand", "remaining_quantity", "quantity_received", "quantity");
  const expiry = asDate(get(f, "expiry_date", "expiration_date"));
  const received = asDate(get(f, "received_date", "receipt_date", "date_received", "received_at", "received"));
  const stats: StatSpec[] = [];
  if (productName) {
    stats.push({
      label: "Product",
      value: productName,
      source: srcOf(f, "product_name", "item_name", "material_name", "product", "item_description", "raw_material_name", "description"),
    });
  }
  if (received) {
    stats.push({
      label: "Received",
      value: received,
      source: srcOf(f, "received_date", "receipt_date", "date_received", "received_at", "received"),
    });
  }
  if (qtyVal) stats.push({ label: "Quantity", value: formatQuantityValue(qtyVal) });
  if (expiry) stats.push({ label: "Expires", value: expiry, source: srcOf(f, "expiry_date", "expiration_date") });
  const counterpart = productRef ?? (productName ? { label: productName } : null);
  return {
    title: name,
    counterpart,
    subline: usefulSummary(obj, counterpart?.label),
    lead: fallbackLead(obj),
    badges,
    stats,
    keyFacts: cleanFacts(f, /^name$/i, 8),
    askLabel: name,
  };
}

function shipmentHead(obj: ObjectPage, f: Map<string, RecordFact>): RecordHead {
  const parent = (obj.related ?? []).find((r) => /Order$/.test(r.type) && !/Line$/.test(r.type));
  const named = isInternalLabel(obj.label)
    ? `${parent ? `${recordLabel(parent.type, parent.label)}, ` : ""}${(obj.type_label || typeLabel(obj.type)).toLowerCase()}`
    : recordLabel(obj.type, obj.label);
  const ownNo = get(f, "shipment_number", "document_number");
  const name = ownNo && !named.includes(ownNo) ? ownNo : named;
  const customerRef = linkedRef(obj, /^Customer$/);
  const customer = get(f, "customer_name", "customer", "sell_to_customer_name") ?? customerRef?.label;
  const status = get(f, "status");
  const s = status
    ? { status: recordState(status), label: status }
    : obj.status && !/not_established|^read$|^reading$/i.test(obj.status.state)
      ? { status: recordState(obj.status.state), label: shortState(obj.status.state) }
      : null;
  const shipDate = asDate(get(f, "ship_date", "shipment_date", "posting_date"));
  const carrier = get(f, "carrier", "shipping_agent_code", "ship_via");
  const tracking = get(f, "tracking_number", "package_tracking_no");
  const stats: StatSpec[] = [];
  if (shipDate) stats.push({ label: "Shipped", value: shipDate, source: srcOf(f, "ship_date", "shipment_date", "posting_date") });
  if (carrier) stats.push({ label: "Carrier", value: carrier, source: srcOf(f, "carrier", "shipping_agent_code", "ship_via") });
  if (tracking) stats.push({ label: "Tracking", value: tracking, source: srcOf(f, "tracking_number", "package_tracking_no") });
  return {
    title: name.charAt(0).toUpperCase() + name.slice(1),
    counterpart: customerRef ?? (customer ? { label: customer } : null),
    subline: name !== named ? named : usefulSummary(obj, customer),
    lead: fallbackLead(obj),
    badges: s && s.label ? [s] : [],
    stats,
    keyFacts: cleanFacts(f),
    askLabel: name,
  };
}

function receiptHead(obj: ObjectPage, f: Map<string, RecordFact>): RecordHead {
  const parent = (obj.related ?? []).find((r) => /Order$/.test(r.type) && !/Line$/.test(r.type));
  const ownNo = get(f, "receipt_number", "document_number", "number");
  const named = isInternalLabel(obj.label)
    ? (ownNo ? `Receipt ${ownNo}` : `${parent ? `${recordLabel(parent.type, parent.label)}, ` : ""}receipt`)
    : recordLabel(obj.type, obj.label);
  const name = ownNo && !named.includes(ownNo) ? ownNo : named;
  const supplierRef = linkedRef(obj, /^(?:Supplier|Vendor)$/);
  const supplier = get(f, "supplier_name", "vendor_name", "supplier") ?? supplierRef?.label;
  const status = get(f, "status");
  const s = status
    ? { status: recordState(status), label: status }
    : obj.status && !/not_established|^read$|^reading$/i.test(obj.status.state)
      ? { status: recordState(obj.status.state), label: shortState(obj.status.state) }
      : null;
  const recDate = asDate(get(f, "receipt_date", "received_date", "posting_date", "document_date"));
  const qtyVal = get(f, "quantity_received", "quantity");
  const currency = get(f, "currency", "currency_code");
  const amt = get(f, "total_amount", "amount", "total");
  const stats: StatSpec[] = [];
  if (recDate) stats.push({ label: "Received", value: recDate, source: srcOf(f, "receipt_date", "received_date", "posting_date", "document_date") });
  if (qtyVal) stats.push({ label: "Quantity", value: qtyVal });
  if (amt && !isZero(amt)) {
    const m = moneyText(amt, currency) ?? amt;
    stats.push({ label: "Amount", value: m.replace(/\s+[A-Z]{3}$/, ""), caption: /\s([A-Z]{3})$/.exec(m)?.[1] ?? currency });
  }
  return {
    title: name.charAt(0).toUpperCase() + name.slice(1),
    counterpart: supplierRef ?? (supplier ? { label: supplier } : null),
    subline: name !== named ? named : usefulSummary(obj, supplier),
    lead: fallbackLead(obj),
    badges: s && s.label ? [s] : [],
    stats,
    keyFacts: cleanFacts(f),
    askLabel: name,
  };
}

function supplierInvoiceHead(obj: ObjectPage, f: Map<string, RecordFact>): RecordHead {
  const docNo = get(f, "document_number", "invoice_number", "vendor_invoice_number", "number");
  const raw = isInternalLabel(obj.label) || /^rel sage ap/i.test(obj.label.trim())
    ? (docNo ? `Invoice ${docNo}` : "Supplier invoice")
    : recordLabel(obj.type, obj.label);
  const name = docNo && !raw.includes(docNo) ? `Invoice ${docNo}` : raw;
  const supplierRef = linkedRef(obj, /^(?:Supplier|Vendor)$/);
  const supplier = get(f, "supplier", "supplier_name", "vendor_name") ?? supplierRef?.label;
  const currency = get(f, "currency", "currency_code");
  const amount = get(f, "original_amount", "total_amount_including_tax", "total_amount", "amount");
  const owed = get(f, "amount_due", "remaining_amount", "balance_due");
  const paidRaw = get(f, "paid");
  const paid = /^(?:yes|true|1|paid)$/i.test((paidRaw ?? "").trim()) || (owed !== undefined && isZero(owed) && amount !== undefined && !isZero(amount));
  const status = get(f, "status");
  const dated = asDate(get(f, "document_date", "invoice_date", "posting_date"));
  const due = asDate(get(f, "due_date"));
  const badges: Shown[] = [];
  if (paid) badges.push({ status: "ok", label: "Paid" });
  else if (status) badges.push({ status: recordState(status), label: status });
  else if (owed !== undefined && !isZero(owed)) badges.push({ status: "neutral", label: "Open" });
  const stats: StatSpec[] = [];
  if (amount !== undefined && !isZero(amount)) {
    const m = moneyText(amount, currency) ?? amount;
    stats.push({ label: "Amount", value: m.replace(/\s+[A-Z]{3}$/, ""), caption: /\s([A-Z]{3})$/.exec(m)?.[1] ?? currency });
  }
  if (owed !== undefined) {
    const m = moneyText(owed, currency) ?? owed;
    stats.push({ label: "Still owed", value: m.replace(/\s+[A-Z]{3}$/, ""), caption: /\s([A-Z]{3})$/.exec(m)?.[1] ?? currency });
  }
  if (dated) stats.push({ label: "Dated", value: dated });
  if (due) stats.push({ label: "Due", value: due });
  return {
    title: name,
    counterpart: supplierRef ?? (supplier ? { label: supplier } : null),
    subline: usefulSummary(obj, supplier),
    lead: fallbackLead(obj),
    badges,
    stats,
    keyFacts: cleanFacts(f),
    askLabel: name,
  };
}

/** Every other type: its status sentence, its facts as key facts. */
function genericHead(obj: ObjectPage, f: Map<string, RecordFact>): RecordHead {
  // a record with no name of its own arrives labelled by its internal id ("SalesOrderLine:bc.…:{"id":…}"):
  // it is called by its kind and the record it belongs to, never by the id
  const parent = (obj.related ?? []).find((r) => /Order$/.test(r.type) && !/Line$/.test(r.type));
  const internal = isInternalLabel(obj.label);
  const named = internal ? `${parent ? `${recordLabel(parent.type, parent.label)}, ` : ""}${(obj.type_label || typeLabel(obj.type)).toLowerCase()}` : recordLabel(obj.type, obj.label);
  // a shipment labelled "OR1000154433, shipment" has a number of its own: that is its name,
  // the order it ships stays in the label's place below
  const ownNo = OWN_NUMBER[obj.type] ? get(f, ...OWN_NUMBER[obj.type]) : undefined;
  const name = ownNo && !named.includes(ownNo) ? ownNo : named;
  const s = obj.status && !/not_established|^read$|^reading$/.test(obj.status.state) ? { status: recordState(obj.status.state), label: shortState(obj.status.state) } : null;
  return {
    title: name.charAt(0).toUpperCase() + name.slice(1),
    subline: name !== named ? named : usefulSummary(obj),
    lead: fallbackLead(obj),
    badges: s && s.label ? [s] : [],
    stats: [],
    keyFacts: cleanFacts(f, /^name$/i, 6),
    askLabel: name,
  };
}

/** Two names of one identifier ("Lot number" and "Lot text"): the same words but a last one that only says it is a name, number or code. */
function aliasLabels(a: string, b: string): boolean {
  if (a === b) return true;
  const ID = /^(?:text|number|no|code|name|id|ref|reference)$/i;
  const wa = a.toLowerCase().split(/\s+/), wb = b.toLowerCase().split(/\s+/);
  return wa.length === wb.length && wa.length > 1 && wa.slice(0, -1).join(" ") === wb.slice(0, -1).join(" ") && ID.test(wa[wa.length - 1]) && ID.test(wb[wb.length - 1]);
}

function shortState(state: string): string {
  const w = state.replace(/_/g, " ");
  return w.length > 24 ? "" : w[0].toUpperCase() + w.slice(1);
}

export const IS_MESSAGE_RECORD = /^(?:Email|MailMessage|TeamsMessage|Message)$/i;

const MESSAGE_CARD_LABELS = new Set([
  "subject", "sender", "from", "from address", "to", "to addresses", "cc", "cc addresses",
  "bcc", "bcc addresses", "sent at", "received at", "body", "body text", "body preview", "content", "snippet",
]);

export interface MessageRecordView {
  kind: "email" | "message";
  subject: string;
  sender: string | null;
  to: string[];
  cc: string[];
  bcc: string[];
  when: string | null;
  body: string | null;
  source?: Source;
  shownLabels: Set<string>;
}

function parseAddressField(raw: string | undefined): string[] {
  if (!raw || emptyFactValue(raw)) return [];
  const fromJson = parseJsonStringList(raw);
  if (fromJson !== null) return fromJson;
  return [...new Set(raw.split(/\s*[;,]\s*/).map((s) => factValue(s).trim()).filter((s) => s && !isRawGuid(s)))];
}

function formatMessageWhen(raw: string | undefined): string | null {
  if (!raw || emptyFactValue(raw)) return null;
  const v = factValue(raw);
  return v || null;
}

function formatMessageBody(raw: string | undefined): string | null {
  if (!raw || emptyFactValue(raw)) return null;
  const decoded = decodeEscapes(raw)
    .replace(/\r\n?/g, "\n")
    .replace(/<style\b[^>]*>[\s\S]*?<\/style>/gi, "")
    .replace(/<br\s*\/?>/gi, "\n")
    .replace(/<\/(?:p|div|tr|li)>/gi, "\n")
    .replace(/<\/?(?:p|div|span|font|b|strong|i|em|u|table|tbody|thead|tr|td|th|ul|ol|li|html|head|body|meta)\b[^>]*>/gi, "")
    .replace(/&nbsp;/gi, " ")
    .replace(/&amp;/gi, "&")
    .replace(/&lt;/gi, "<")
    .replace(/&gt;/gi, ">")
    .replace(/&quot;/gi, '"')
    .replace(/&#39;|&apos;/gi, "'")
    .replace(/\[cid:[^\]]*\]/g, "")
    .replace(/<mailto:[^>\s]+>/g, "")
    .replace(/(\bhttps?:\/\/\S+?|\bwww\.\S+?)<https?:\/\/[^>\s]*>/g, "$1")
    .replace(/<https:\/\/[^>\s]*safelinks\.protection\.outlook\.com[^>\s]*>/g, " (link)")
    .replace(/[\u200B-\u200D\uFEFF]/g, "")
    .trim();
  if (!decoded || emptyFactValue(decoded)) return null;
  // Preserve explicit line breaks while humanizing dates/money and collapsing ASCII divider rules.
  const lines = decoded.split("\n").map((line) => {
    const t = line.trim();
    if (!t) return "";
    if (/^([_\-=*~])\1{9,}$/.test(t)) return "–";
    return readable(line.replace(/[ \t]+$/, ""));
  });
  return lines.join("\n").replace(/\n{3,}/g, "\n\n").trim() || null;
}

/** Structured email/message card data for Email, MailMessage, TeamsMessage, and Message records. */
export function extractMessageRecord(obj: ObjectPage): MessageRecordView | null {
  if (!IS_MESSAGE_RECORD.test(obj.type)) return null;
  const f = factMap(obj.facts);
  const subjectRaw = factValue(get(f, "subject") ?? "");
  const fallbackName = isInternalLabel(obj.label) ? typeLabel(obj.type) : recordLabel(obj.type, obj.label);
  const subject = subjectRaw || fallbackName;
  const senderFromFact = parseAddressField(get(f, "sender", "from", "from_address"))[0] ?? null;
  const senderFromPeople = obj.people?.find((p) => /^(?:sender|from)$/i.test(p.role))?.name ?? null;
  const sender = senderFromFact ?? (senderFromPeople && !isRawGuid(senderFromPeople) ? senderFromPeople : null);
  const to = parseAddressField(get(f, "to_addresses", "to"));
  const cc = parseAddressField(get(f, "cc_addresses", "cc"));
  const bcc = parseAddressField(get(f, "bcc_addresses", "bcc"));
  const when = formatMessageWhen(get(f, "sent_at")) ?? formatMessageWhen(get(f, "received_at")) ?? formatMessageWhen(get(f, "created_at", "date"));
  const body = formatMessageBody(get(f, "body", "body_text", "body_preview", "content", "snippet"));
  return {
    kind: /^(?:Email|MailMessage)$/i.test(obj.type) ? "email" : "message",
    subject,
    sender,
    to,
    cc,
    bcc,
    when,
    body,
    source: srcOf(f, "body", "body_text", "body_preview", "subject", "sender"),
    shownLabels: MESSAGE_CARD_LABELS,
  };
}

function messageHead(obj: ObjectPage, f: Map<string, RecordFact>): RecordHead {
  const msg = extractMessageRecord(obj)!;
  const genericLabel = !obj.label || isInternalLabel(obj.label) || obj.label.trim().toLowerCase() === obj.type.toLowerCase();
  const title = !genericLabel ? recordLabel(obj.type, obj.label) : msg.subject;
  const subline = msg.sender && msg.sender.toLowerCase() !== title.toLowerCase()
    ? msg.when ? `${msg.sender} · ${msg.when}` : msg.sender
    : msg.when;
  return {
    title: title.charAt(0).toUpperCase() + title.slice(1),
    subline: subline ?? null,
    lead: fallbackLead(obj),
    badges: [],
    stats: [],
    keyFacts: cleanFacts(f, /^name$/i, 8),
    askLabel: title,
  };
}

/** The page's head, by record type. */
export function recordHead(obj: ObjectPage): RecordHead {
  const f = factMap(obj.facts);
  if (/^PurchaseOrder$/.test(obj.type)) return poHead(obj, f);
  if (/^SalesOrder$/.test(obj.type)) return salesOrderHead(obj, f);
  if (/^(?:Supplier|Vendor)$/.test(obj.type)) return supplierHead(obj, f);
  if (/^Customer$/.test(obj.type)) return customerHead(obj, f);
  if (/^(?:AssemblyOrder|ManufacturingOrder)$/.test(obj.type)) return aoHead(obj, f);
  if (/^(?:Product|Item|FgItem)$/.test(obj.type)) return productHead(obj, f);
  if (/^Batch$/.test(obj.type)) return batchHead(obj, f);
  if (/^(?:Lot|InventoryLot)$/.test(obj.type)) return lotHead(obj, f);
  if (/^Shipment$/.test(obj.type)) return shipmentHead(obj, f);
  if (/^Receipt$/.test(obj.type)) return receiptHead(obj, f);
  if (/^(?:SupplierInvoice|PurchaseInvoice|RelSageApOpenDocument)$/.test(obj.type)) return supplierInvoiceHead(obj, f);
  if (IS_MESSAGE_RECORD.test(obj.type)) return messageHead(obj, f);
  return genericHead(obj, f);
}

/** A subject without "RE:"/"FW:" prefixes. */
export function threadSubject(label: string): string {
  return label.replace(/^(?:(?:RE|FW|FWD|AW|TR)\s*:\s*)+/i, "").trim();
}

export interface Thread {
  subject: string;
  count: number;
  latest?: string | null;
  kind: LinkedItem["kind"];
  items: LinkedItem[];
}

/** Messages and documents grouped by thread subject, latest first; a generic "Email message" stays its own row. */
/** A mail's inline picture ("image006.png", "Outlook-abc.png"): a signature logo, not a document. */
export const INLINE_IMAGE = /^(?:image\d{3}|Outlook-[\w-]+)\.(?:png|jpe?g|gif|bmp)$/i;

const FILE_EXT = /\.(?:pdf|docx?|xlsx?|csv|pptx?|txt|png|jpe?g|msg|eml|zip)$/i;

/** A file's name as a person would say it: "Invoice_106093-v2 (1).pdf" is "Invoice 106093 v2". Anything that is not a file name stays as it is. */
export function fileTitle(label: string): string {
  const t = label.trim();
  if (!FILE_EXT.test(t)) return label;
  const base = t.replace(FILE_EXT, "").replace(/\s*\((?:\d+)\)$/, "").replace(/[_]+/g, " ").replace(/\s+/g, " ").trim();
  // a scanner's name is its timestamp ("20261104221657521"): said as the scan it is
  const scan = /^(\d{4})(\d{2})(\d{2})(\d{2})(\d{2})\d{2,}(?: \d+)?$/.exec(base);
  if (scan && +scan[2] >= 1 && +scan[2] <= 12 && +scan[3] >= 1 && +scan[3] <= 31) return `Scan of ${formatDate(`${scan[1]}-${scan[2]}-${scan[3]}`)}, ${scan[4]}:${scan[5]}`;
  return base || label;
}

export function groupLinked(items: LinkedItem[]): Thread[] {
  const map = new Map<string, Thread>();
  for (const l of items) {
    if (l.kind !== "email" && l.kind !== "teams" && INLINE_IMAGE.test(l.label.trim())) continue;
    // a document's file name said plainly; the same file saved twice ("x.pdf", "x (1).pdf") is one row with a count
    const file = l.kind !== "email" && l.kind !== "teams" && FILE_EXT.test(l.label.trim());
    const subject = file ? fileTitle(l.label) : threadSubject(l.label) || l.label;
    const key = `${l.kind}|${subject.toLowerCase()}`;
    const t = map.get(key) ?? { subject, count: 0, latest: null, kind: l.kind, items: [] };
    t.count += 1;
    t.items.push(l);
    if (l.at && (!t.latest || l.at > t.latest)) t.latest = l.at;
    map.set(key, t);
  }
  return [...map.values()].sort((a, b) => (b.latest ?? "").localeCompare(a.latest ?? ""));
}

export interface MonthGroup {
  month: string;
  rows: { event: TimelineEvent; count: number }[];
}

/** What an event's verb ("Required: sales order SO-1") says happened to its record. */
const EVENT_VERB: Record<string, string> = { required: "due", posted: "posted", created: "created", issued: "issued", received: "received", shipped: "shipped", invoiced: "invoiced", modified: "changed", updated: "changed", confirmed: "confirmed" };

/**
 * An activity row's title: "Sales order SO-1 due" for one event, "2 sales orders due" for
 * repeats of one verb in a month; a title not in "Verb: record" form is said as it is
 * ("Posted ×3" only when the verb is unknown).
 */
export function activityTitle(title: string, count: number): string {
  // "Bc invoiced: …" (a system's code in sentence case) says the system as it is written
  title = title.replace(/^bc\b/i, "BC");
  // "Email RE: Eucarol inquiry received" beside its Mail chip: its subject ("RE: Eucarol inquiry");
  // a message the reader got is the row's own kind, never a word on its subject
  const message = /^(?:Email|Teams message)\s+\S.*\s(?:received|sent)$/.test(title);
  if (message) title = title.replace(/^(?:Email|Teams message)\s+/, "").replace(/\s+received$/, "");
  const m = message ? null : /^([A-Za-z ]+):\s*(.+)$/.exec(title.trim());
  const verb = m ? EVENT_VERB[m[1].trim().toLowerCase()] : undefined;
  // repeats of one row say the whole title once with their count ("RE: PO4344 ×3", never "RE ×3")
  if (!m || !verb) return count > 1 ? `${readable(title)} ×${count}` : readable(title);
  const record = plainWords(readable(m[2]));
  if (count === 1) return `${record[0].toUpperCase()}${record.slice(1)} ${verb}`;
  // the record's kind: its words before the first one holding a digit ("sales order SO-1" -> "sales order")
  const kind = record.split(/\s+/).filter((w, i, all) => !all.slice(0, i + 1).some((x) => /\d/.test(x))).join(" ").toLowerCase();
  return kind ? `${count} ${kind.replace(/(?:s|x|ch|sh)$/, "$&e").replace(/y$/, "ie")}s ${verb}` : `${count} records ${verb}`;
}

/** Activity by month, newest first, repeats of one title in a month collapsed ("Required ×40"). */
export function groupTimeline(events: TimelineEvent[]): MonthGroup[] {
  const sorted = [...events].sort((a, b) => (b.at ?? "").localeCompare(a.at ?? ""));
  const months: MonthGroup[] = [];
  for (const e of sorted) {
    const month = e.at ? new Date(`${e.at.slice(0, 7)}-15T12:00:00Z`).toLocaleDateString("en-GB", { month: "long", year: "numeric", timeZone: "UTC" }) : "Undated";
    let g = months[months.length - 1];
    if (!g || g.month !== month) {
      g = { month, rows: [] };
      months.push(g);
    }
    const verb = /^([^:]+):/.exec(e.title)?.[1] ?? e.title;
    const same = g.rows.find((r) => (/^([^:]+):/.exec(r.event.title)?.[1] ?? r.event.title) === verb && r.event.system === e.system);
    if (same) same.count += 1;
    else g.rows.push({ event: e, count: 1 });
  }
  return months;
}

/** Related records: one row per label and type, rows named only by their type dropped, grouped by type with counts. */
export function groupRelated(refs: ObjectRef[]): { type: string; label: string; items: (ObjectRef & { times: number })[]; unnamed: number }[] {
  const byType = new Map<string, { type: string; label: string; items: (ObjectRef & { times: number })[]; unnamed: number }>();
  for (const r of refs) {
    const tl = typeLabel(r.type);
    const g = byType.get(r.type) ?? { type: r.type, label: tl, items: [], unnamed: 0 };
    const generic = r.label.trim().toLowerCase() === tl.toLowerCase() || r.label.trim().toLowerCase().replace(/\s+/g, "") === r.type.toLowerCase() || /^(?:PO line|Receipt|Aged (?:payable|receivable))$/i.test(r.label.trim());
    if (generic) g.unnamed += 1;
    else {
      const same = g.items.find((x) => x.label === r.label);
      if (same) same.times += 1;
      else g.items.push({ ...r, times: 1 });
    }
    byType.set(r.type, g);
  }
  return [...byType.values()];
}

/** The kind of page section a record's link groups land in. */
export type LinkPlace = "fulfilment" | "linked";

/**
 * A record's links (one group per link kind the schema declares) for the page: the
 * shipments and invoices section, and the linked list of everything else. Whatever the
 * header or a section already shows is left out: an order's customer (the header names
 * it), a customer's orders and a supplier's purchase orders (their own tables). A group
 * whose records are all named only by their type ("Order line") is left out; a group of
 * the same type as another says its link's words. `shownInHeader`: the record the header
 * names (a purchase order's supplier), not listed again. Any link kind declared later lands in
 * one of the two with no page code of its own.
 */
export function linkSections(obj: Pick<ObjectPage, "type" | "links">, shownInHeader?: string | null): Record<LinkPlace, { group: LinkGroup; heading: string; records: (LinkRef & { times?: number })[] }[]> {
  const groups = (obj.links ?? []).filter((g) => {
    if (g.role === "customer" && obj.type === "SalesOrder") return false;
    if (obj.type === "Customer" && g.type === "SalesOrder") return false;
    if (/^(?:Supplier|Vendor)$/.test(obj.type) && g.type === "PurchaseOrder") return false;
    return true;
  });
  const sameType = new Map<string, number>();
  for (const g of groups) sameType.set(g.type, (sameType.get(g.type) ?? 0) + 1);
  const out: Record<LinkPlace, { group: LinkGroup; heading: string; records: (LinkRef & { times?: number })[] }[]> = { fulfilment: [], linked: [] };
  for (const g of groups) {
    const tl = fixBrokenSingular(g.type_label || typeLabel(g.type));
    const records = (g.records ?? []).filter((r) => {
      if (r.object_id === shownInHeader) return false;
      const l = fixBrokenSingular(r.label.trim()).toLowerCase();
      return l !== tl.toLowerCase() && l.replace(/\s+/g, "") !== r.type.toLowerCase() && !/^(?:(?:PO|order|sales order|invoice|shipment|credit memo) line|Receipt|Aged (?:payable|receivable))$/i.test(r.label.trim());
    });
    if (records.length === 0) continue;
    // rows of one document all carry its number ("IN1000180804" five times): one row, ×5
    // only a raw table's rows (named by type_label): two curated records sharing a name stay apart
    const once = new Map<string, LinkRef & { times?: number }>();
    for (const r of records) {
      // the same file or message held in two places (two mailboxes, two mails attaching one
      // PDF) is one row, ×n: its content key, never its name
      const k = g.type_label ? `${r.label.trim().toLowerCase()}|${r.possible ? 1 : 0}|${r.tier ?? ""}` : r.content ? `c:${r.content}|${r.possible ? 1 : 0}` : r.object_id;
      const seen = once.get(k);
      if (seen) seen.times = (seen.times ?? 1) + 1;
      else once.set(k, { ...r });
    }
    const heading = fixBrokenSingular(g.role === "same_record" ? g.words : (sameType.get(g.type) ?? 0) > 1 ? `${tl} · ${g.words.toLowerCase()}` : tl);
    out[g.role === "fulfilment" ? "fulfilment" : "linked"].push({ group: g, heading, records: [...once.values()] });
  }
  return out;
}

const LINKED_PLAIN_LABELS: Readonly<Record<string, string>> = {
  "ar customer period statistics": "Customer period totals",
  "ar customer optional field": "Customer custom fields",
  "ar customer group optional field": "Customer group custom fields",
  "ar customer group period statistics": "Customer group period totals",
  "ar national account optional field": "National account custom fields",
  "ar national account period statistics": "National account period totals",
  "ar statement customer optional field": "Statement custom fields",
  "ar salesperson period statistics": "Salesperson period totals",
  "ar open document journal line": "Receivables journal entries",
  "ar open document line optional field": "Receivables line custom fields",
  "ar open document optional field": "Receivables custom fields",
  "ar posted transaction line": "Receivables transactions",
  "ar posted transaction line optional field": "Receivables transaction line custom fields",
  "ar posted transaction optional field": "Receivables transaction custom fields",
  "ar invoice entry": "Receivables invoice entries",
  "ar invoice entry optional field": "Receivables invoice custom fields",
  "ar invoice line optional field": "Receivables invoice line custom fields",
  "ar open document": "Open receivables",
  "ar customer comment": "Account notes",
  "ap vendor period statistics": "Supplier period totals",
  "ap vendor optional field": "Supplier custom fields",
  "ap vendor group period statistics": "Supplier group period totals",
  "ap open document journal line": "Payables journal entries",
  "ap open document line optional field": "Payables line custom fields",
  "ap open document optional field": "Payables custom fields",
  "ap posted transaction line": "Payables transactions",
  "ap posted transaction line optional field": "Payables transaction line custom fields",
  "ap posted transaction optional field": "Payables transaction custom fields",
  "ap invoice entry": "Payables invoice entries",
  "ap invoice entry optional field": "Payables invoice custom fields",
  "ap invoice line optional field": "Payables invoice line custom fields",
  "ap recurring payable optional field": "Recurring payable custom fields",
};

/** Maps internal Sage/BC technical entity labels in the Linked rail to plain English. */
export function plainLinkedHeading(heading: string): string {
  const fixed = fixBrokenSingular(heading);
  const [base, ...rest] = fixed.split(" · ");
  const mapped = LINKED_PLAIN_LABELS[base.trim().toLowerCase()];
  if (!mapped) return fixed;
  return rest.length > 0 ? `${mapped} · ${rest.join(" · ")}` : mapped;
}

/** True for low-level Sage/BC accounting, optional-field, period-statistics, and journal-line
 * link groups that belong folded under "Accounting records" rather than crowding primary links. */
export function isAccountingLinkGroup(group: { type?: string | null; type_label?: string | null }, heading: string): boolean {
  const t = (group.type ?? "").trim();
  if (/^RelSage(?:Ar|Ap|Gl)/i.test(t)) return true;
  const text = `${group.type_label ?? ""} ${heading}`.trim();
  return /\b(?:optional field|period statistics|journal line|posted transaction|period totals|custom fields|journal entries|receivables transactions|payables transactions)\b/i.test(text) || /^(?:AR|AP|GL)\s+/i.test(text);
}
