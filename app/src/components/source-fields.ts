// A captured record's fields as a person reads them, before they are curated into the sheet:
// one rule per kind of value, never per record (12-05 walk of the record pages: SharePoint
// people and columns printed as JSON, an e-tag shown, Planner's priority a bare number, an empty
// template description shown, an all-day event shifted into the evening).
import { formatDate, isRawGuid } from "@/lib/format";

type Fields = Record<string, string>;

const bare = (k: string) => k.replace(/^(?:row|fields|record|values)\./, "");

/** A JSON object or array written as text, parsed; anything else null. */
function parsed(v: string): unknown {
  const t = v.trim();
  if (!/^[[{][\s\S]*[\]}]$/.test(t)) return null;
  try {
    return JSON.parse(t);
  } catch {
    return null;
  }
}

/** The name an object carries for a person to read: a Microsoft 365 identity set
 *  ({user: {displayName}}, else the application or device), else its own displayName or
 *  name; null when it names nothing (an id alone is never a name). */
export function objectName(o: unknown): string | null {
  if (!o || typeof o !== "object" || Array.isArray(o)) return null;
  const r = o as Record<string, unknown>;
  for (const who of ["user", "group", "application", "device"]) {
    const inner = r[who];
    if (inner && typeof inner === "object") {
      const n = objectName(inner);
      if (n) return n;
    }
  }
  for (const k of ["displayName", "display_name", "name", "title"]) {
    const n = r[k];
    if (typeof n === "string" && n.trim() && !isRawGuid(n)) return n.trim();
  }
  return null;
}

const scalar = (v: unknown): string | null =>
  typeof v === "string" ? v : typeof v === "number" || typeof v === "boolean" ? String(v) : null;

/** A list's own columns (SharePoint's `fields`): each a field of the record, its plumbing
 *  (`@odata.*`, SharePoint's bookkeeping names starting with `_` or `odata`) left out. */
const COLUMN_PLUMBING = /^(?:@|_|odata|ContentType$|Edit$|LinkTitle|AppAuthor|AppEditor|ItemChildCount|FolderChildCount|Attachments$)/;

/** Planner's priority (0-10) in the words Planner itself shows: 0-1 urgent, 2-4 important,
 *  5-7 medium, 8-10 low (Microsoft Graph plannerTask.priority). */
export function plannerPriority(v: string): string | null {
  if (!/^\d{1,2}$/.test(v.trim())) return null;
  const n = Number(v);
  if (n > 10) return null;
  return n <= 1 ? "Urgent" : n <= 4 ? "Important" : n <= 7 ? "Medium" : "Low";
}

/** A heading: one or two words, each starting with a capital or a digit ("MOQ", "Current Usage"). */
const HEADING = /^[A-Z0-9][\w/&().-]*(?: [A-Z0-9][\w/&().-]*)?$/;

/** Whether a text is only headings with nothing after any of them ("Material: MOQ: LT:
 *  Current Usage: Formula Cost:", a template never filled in): every piece between colons a
 *  heading and nothing after the last colon. */
function onlyHeadings(text: string): boolean {
  const t = text.trim();
  if (!t.endsWith(":")) return false;
  const pieces = t.slice(0, -1).split(/:\s+/);
  return pieces.length > 0 && pieces.every((p) => HEADING.test(p.trim()));
}

/** A text with its empty headings gone: a text that is only headings says nothing (empty),
 *  a line that is only a heading goes, and every line with a value stays as written. */
export function withoutEmptyHeadings(text: string): string {
  if (!text.trim() || onlyHeadings(text.replace(/\s+/g, " "))) return "";
  return text
    .split("\n")
    .filter((line) => !line.trim() || !onlyHeadings(line))
    .join("\n")
    .trim();
}

/** An all-day event's days ("1 Nov 2023", "1-3 Nov 2023"), from the dates the server gives it
 *  (all-day events have dates, not times: never shifted into another zone's evening). */
export function allDayWhen(start: string, end: string | null | undefined): string {
  const a = formatDate(start);
  const b = end && end !== start ? formatDate(end) : "";
  if (!b) return `${a}, all day`;
  const [ad, am, ay] = a.split(" ");
  const [bd, bm, by] = b.split(" ");
  if (ay === by && am === bm) return `${ad}-${bd} ${bm} ${by}, all day`;
  if (ay === by) return `${ad} ${am} - ${bd} ${bm} ${by}, all day`;
  return `${a} - ${b}, all day`;
}

/**
 * A source's fields with every value in a form a person reads: JSON objects as the name they
 * carry (or left out), a list's own columns as fields, keys of plumbing (e-tags) and bare ids
 * left out, and the source's own scales (Planner priority, an all-day event's days) in words.
 * Messages (mail, Teams) are not records: their fields are left as they are.
 */
export function readableFields(system: string | null | undefined, fields: Fields | null | undefined): Fields | null {
  if (!fields || typeof fields !== "object") return fields ?? null;
  const out: Fields = {};
  const put = (k: string, v: string) => {
    if (!(k in out) && v.trim()) out[k] = v;
  };
  const allDay = /^(?:true|yes)$/i.test(fields.all_day ?? fields["row.all_day"] ?? "");
  for (const [k, raw] of Object.entries(fields)) {
    if (typeof raw !== "string") continue;
    const key = bare(k);
    if (/^(?:e_?tag|@odata\.etag)$/i.test(key)) continue;
    // a bare id is no value a person reads (a person's id the server could not name included)
    if (isRawGuid(raw)) continue;
    const obj = parsed(raw);
    if (obj && !Array.isArray(obj)) {
      if (/^fields$/i.test(key)) {
        for (const [ck, cv] of Object.entries(obj as Record<string, unknown>)) {
          if (COLUMN_PLUMBING.test(ck)) continue;
          const s = scalar(cv) ?? objectName(cv);
          if (s && !isRawGuid(s)) put(ck, s);
        }
        continue;
      }
      const name = objectName(obj);
      if (name) put(k, name);
      continue;
    }
    if (Array.isArray(obj) && obj.some((x) => x && typeof x === "object")) {
      const names = obj.map(objectName).filter((x): x is string => !!x);
      if (names.length) put(k, names.join(", "));
      continue;
    }
    if (system === "Planner" && key === "priority") {
      put(k, plannerPriority(raw) ?? raw);
      continue;
    }
    if (allDay && /^(?:start|end)_(?:at|date)$|^all_day$/.test(key)) continue;
    // a percentage field holding a bare number reads as a percentage ("Percent complete 100%")
    if (/percent/i.test(key) && /^-?\d+(?:\.\d+)?$/.test(raw.trim())) {
      put(k, `${raw.trim()}%`);
      continue;
    }
    const text = raw.includes(":") ? withoutEmptyHeadings(raw) : raw;
    if (text) put(k, text);
  }
  if (allDay) {
    const start = fields.start_date ?? fields["row.start_date"];
    if (start) out.when = allDayWhen(start, fields.end_date ?? fields["row.end_date"]);
  }
  return out;
}
