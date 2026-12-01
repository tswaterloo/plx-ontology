import type { UpcomingMeeting } from "@/lib/types";

export const MEETING_TZ = "America/Toronto";

const PARTS_FMT = new Intl.DateTimeFormat("en-CA", {
  timeZone: MEETING_TZ,
  year: "numeric",
  month: "2-digit",
  day: "2-digit",
  hour: "2-digit",
  minute: "2-digit",
  hourCycle: "h23",
});

/** Calendar date and wall-clock hour/minute of `d` in America/Toronto (matching Home). */
export function zonedParts(d: Date): { year: number; month: number; day: number; hour: number; minute: number } {
  const parts = PARTS_FMT.formatToParts(d);
  const num = (t: Intl.DateTimeFormatPartTypes) => Number(parts.find((p) => p.type === t)?.value ?? 0);
  const hour = num("hour");
  return {
    year: num("year"),
    month: num("month"),
    day: num("day"),
    hour: hour === 24 ? 0 : hour,
    minute: num("minute"),
  };
}

/** A calendar day key, YYYY-MM-DD, in America/Toronto. */
export function dayKey(d: Date): string {
  const { year, month, day } = zonedParts(d);
  return `${year}-${String(month).padStart(2, "0")}-${String(day).padStart(2, "0")}`;
}

export function startOf(m: UpcomingMeeting): Date | null {
  const d = m.start ? new Date(m.start) : null;
  return d && !Number.isNaN(d.getTime()) ? d : null;
}

export function endOf(m: UpcomingMeeting): Date | null {
  const d = m.end ? new Date(m.end) : null;
  return d && !Number.isNaN(d.getTime()) ? d : null;
}

export interface Day {
  key: string;
  date: Date;
  meetings: UpcomingMeeting[];
}

/** Meetings grouped by America/Toronto day, soonest first; a meeting without a readable start is dropped. */
export function byDay(meetings: UpcomingMeeting[]): Day[] {
  const days = new Map<string, Day>();
  for (const m of meetings) {
    const s = startOf(m);
    if (!s) continue;
    const key = dayKey(s);
    const day = days.get(key) ?? { key, date: new Date(`${key}T12:00:00Z`), meetings: [] };
    day.meetings.push(m);
    days.set(key, day);
  }
  const out = [...days.values()].sort((a, b) => a.key.localeCompare(b.key));
  for (const d of out) d.meetings.sort((a, b) => (startOf(a)?.getTime() ?? 0) - (startOf(b)?.getTime() ?? 0));
  return out;
}

/** The Monday of the America/Toronto week holding `d` (anchored at noon UTC). */
export function mondayOf(d: Date): Date {
  const anchor = new Date(`${dayKey(d)}T12:00:00Z`);
  const dow = (anchor.getUTCDay() + 6) % 7;
  return new Date(anchor.getTime() - dow * 86_400_000);
}

export function addDays(d: Date, n: number): Date {
  return new Date(d.getTime() + n * 86_400_000);
}

const TIME = new Intl.DateTimeFormat("en-CA", { hour: "numeric", minute: "2-digit", hour12: true, timeZone: MEETING_TZ });

/** "9:30 a.m." as "9:30 AM" in America/Toronto; the locale's dotted meridiem is set plainly. */
export function clock(d: Date): string {
  return TIME.format(d).replace(/a\.m\./i, "AM").replace(/p\.m\./i, "PM");
}

/** Whole-hour ruler label ("7 AM", "12 PM", "6 PM") without local-TZ Date drift. */
export function hourLabel(h: number): string {
  const h24 = ((h % 24) + 24) % 24;
  if (h24 === 0) return "12 AM";
  if (h24 < 12) return `${h24} AM`;
  if (h24 === 12) return "12 PM";
  return `${h24 - 12} PM`;
}

/** Minutes between start and end; null when either is unreadable or the end comes first. */
export function minutes(m: UpcomingMeeting): number | null {
  const s = startOf(m);
  const e = endOf(m);
  if (!s || !e || e <= s) return null;
  return Math.round((e.getTime() - s.getTime()) / 60000);
}

export function durationText(mins: number | null): string | null {
  if (mins == null) return null;
  if (mins < 60) return `${mins} min`;
  const h = Math.floor(mins / 60);
  const r = mins % 60;
  return r ? `${h} h ${r}` : `${h} h`;
}

export type When = "past" | "now" | "soon" | "later";

/** Where a meeting sits against `now`: over, running, starting within the hour, later. */
export function whenOf(m: UpcomingMeeting, now: Date): When {
  const s = startOf(m);
  const e = endOf(m) ?? (s ? new Date(s.getTime() + 30 * 60000) : null);
  if (!s || !e) return "later";
  if (e <= now) return "past";
  if (s <= now) return "now";
  return s.getTime() - now.getTime() <= 60 * 60000 ? "soon" : "later";
}

/** "in 40 min", "in 3 h", "now", "ended"; days are said by the day header. */
export function relative(m: UpcomingMeeting, now: Date): string | null {
  const s = startOf(m);
  if (!s) return null;
  const w = whenOf(m, now);
  if (w === "past") return "ended";
  if (w === "now") return "now";
  const mins = Math.round((s.getTime() - now.getTime()) / 60000);
  if (mins < 60) return `in ${mins} min`;
  if (mins < 24 * 60) return `in ${Math.round(mins / 60)} h`;
  return null;
}

export function dayTitle(d: Date, now: Date): string {
  const today = dayKey(now);
  const key = dayKey(d);
  const name = d.toLocaleDateString("en-GB", { weekday: "long", day: "numeric", month: "short", timeZone: MEETING_TZ }).replace("Sept", "Sep");
  if (key === today) return `Today · ${name}`;
  if (key === dayKey(addDays(now, 1))) return `Tomorrow · ${name}`;
  return name;
}

export function readablePersonName(raw: string): string {
  const s = raw.trim();
  if (!s.includes("@")) return s;
  const local = s.split("@")[0].replace(/[._-]+/g, " ").trim();
  if (!local) return s;
  return local
    .split(/\s+/)
    .map((w) => (w ? w[0].toUpperCase() + w.slice(1) : ""))
    .join(" ");
}

/** People on the invitation (organizer first), as the list shows them: a few names then a count. */
export function peopleLine(m: UpcomingMeeting, shown = 3): { names: string[]; more: number } {
  const all = [m.organizer, ...(m.attendees ?? [])].filter((p): p is NonNullable<typeof p> => !!p && p.role !== "resource");
  return { names: all.slice(0, shown).map((p) => readablePersonName(p.name)), more: Math.max(0, all.length - shown) };
}

/** The outside organisations on the invitation, by their address domain. */
export function outsideDomains(m: UpcomingMeeting): string[] {
  const out = new Set<string>();
  for (const p of [m.organizer, ...(m.attendees ?? [])]) {
    if (p?.outside && p.address) out.add(p.address.split("@")[1]?.toLowerCase() ?? "");
  }
  out.delete("");
  return [...out];
}

/** The week offsets (0 is this week) that hold any meeting, never narrower than this week and next. */
export function weekBounds(meetings: UpcomingMeeting[], now: Date): { min: number; max: number } {
  const base = mondayOf(now).getTime();
  let min = 0;
  let max = 1;
  for (const m of meetings) {
    const s = startOf(m);
    if (!s) continue;
    const w = Math.floor(Math.round((mondayOf(s).getTime() - base) / 86_400_000) / 7);
    min = Math.min(min, w);
    max = Math.max(max, w);
  }
  return { min, max };
}

/** The hours a day column shows: 7 AM to 7 PM, widened to whole hours when a timed meeting
 * starts earlier or ends later, so none is cut off. `last` is an exclusive hour (24 at most). */
export function hourSpan(meetings: UpcomingMeeting[]): { first: number; last: number } {
  let first = 7;
  let last = 19;
  for (const m of meetings) {
    const s = startOf(m);
    if (!s || m.all_day) continue;
    const sp = zonedParts(s);
    first = Math.min(first, sp.hour);
    const e = endOf(m);
    const end = e && e > s ? e : new Date(s.getTime() + 30 * 60000);
    const ep = zonedParts(end);
    last = Math.max(last, dayKey(end) === dayKey(s) ? Math.min(24, ep.hour + (ep.minute > 0 ? 1 : 0)) : 24);
  }
  return { first, last };
}

export interface Placed {
  m: UpcomingMeeting;
  /** This meeting's column among the ones it overlaps, and how many columns that group needs. */
  col: number;
  cols: number;
}

/** Side-by-side columns for one day's timed meetings: any that overlap in time share the width, so none hides another. */
export function layoutDay(meetings: UpcomingMeeting[]): Placed[] {
  const timed = meetings
    .filter((m) => !m.all_day && startOf(m))
    .map((m) => {
      const s = startOf(m)!.getTime();
      const e = Math.max(endOf(m)?.getTime() ?? 0, s + 30 * 60000);
      return { m, s, e };
    })
    .sort((a, b) => a.s - b.s || a.e - b.e);
  const out: Placed[] = [];
  let group: { m: UpcomingMeeting; s: number; e: number; col: number }[] = [];
  let groupEnd = -Infinity;
  const flush = () => {
    const cols = group.reduce((n, g) => Math.max(n, g.col + 1), 0);
    for (const g of group) out.push({ m: g.m, col: g.col, cols });
    group = [];
  };
  const colEnds: number[] = [];
  for (const t of timed) {
    if (t.s >= groupEnd) {
      flush();
      colEnds.length = 0;
      groupEnd = -Infinity;
    }
    let col = colEnds.findIndex((end) => end <= t.s);
    if (col < 0) col = colEnds.length;
    colEnds[col] = t.e;
    group.push({ ...t, col });
    groupEnd = Math.max(groupEnd, t.e);
  }
  flush();
  return out;
}

const INVITE_CUTOFF =
  /^(?:_{6,}|-{6,}|={6,}|microsoft teams(?:\s+meeting|\s+need help|\s+join)?|join (?:the meeting now|on your computer|zoom meeting|microsoft teams|with google meet)|need help\?|meeting id\s*:|passcode\s*:|dial[- ]in by phone|find a local number|for organizers\s*:|meeting options\b|reset dial-in pin|org help\b|privacy and security\b|tap to join from a mobile device|one tap mobile|join by sip|learn more about teams)/i;
const ANGLE_URL = /<https?:\/\/[^>]+>/gi;
const BARE_INVITE_URL = /\bhttps?:\/\/(?:[^\s<>]*(?:teams\.microsoft\.com|safelinks\.protection\.outlook\.com|aka\.ms\/JoinTeamsMeeting|dialin\.teams\.microsoft\.com|zoom\.us|meet\.google\.com|webex\.com)[^\s<>]*)/gi;
const ANY_LONG_URL = /\bhttps?:\/\/\S{40,}/gi;

/** Strip raw Microsoft Teams / Zoom / Outlook invite link soup from a calendar event body,
 * leaving only the human-written agenda lines (or an empty array when nothing real remains). */
export function cleanMeetingAgenda(raw: string | null | undefined): string[] {
  if (!raw) return [];
  const out: string[] = [];
  for (const line of raw.replace(/\r\n?/g, "\n").split("\n")) {
    const trimmed = line.trim();
    if (!trimmed) continue;
    if (INVITE_CUTOFF.test(trimmed)) break;
    const cleaned = trimmed
      .replace(ANGLE_URL, "")
      .replace(BARE_INVITE_URL, "")
      .replace(ANY_LONG_URL, "")
      .replace(/^[|·•\-–]+\s*$/, "")
      .replace(/\s{2,}/g, " ")
      .trim();
    if (!cleaned || /^https?:\/\/\S+$/i.test(cleaned)) continue;
    out.push(cleaned);
  }
  return out;
}
