/** A figure kept from one of the person's own answers (a saved chart pinned as a Home tile, not a
 *  measure with history) says what it is: the dates it is fixed to when its question named them,
 *  when it was read, and that it keeps no trend, so it is never taken for a broken tile (12-15
 *  walk: "Gross margin, November" read only "As of Dec 9, 12:14 p.m." beside tiles that compare
 *  and trend). `asOf`: the read time already in words ("As of Dec 9, 12:14 PM"). */
export function keptFigureWords(fixedDates?: string | null, asOf?: string | null): string {
  const read = asOf ? asOf.replace(/^As of /, "read ") : "";
  const fixed = fixedDates?.trim();
  const span = fixed ? `Fixed to ${fixed.replace(/ to /, " – ")}` : "Kept from your answer";
  return [span, read].filter(Boolean).join(", ") + (fixed ? "; kept from your answer, no trend" : "; no trend kept");
}

/** A Home card from one of the person's own questions (a tile: answered when they ask, never
 *  asked again ahead of them) whose figure has no trend: the period its model said the figure is
 *  for and the day it was answered, plainly (12-18 walk: "From your answer of Dec 9, 12:14 PM;
 *  ask again to update" read as a broken card beside cards that name their month). `answeredAt`:
 *  the answer's time (ISO); `period`: the model's own words for the period, when it gave one. */
export function askedFigureWords(answeredAt?: string | null, period?: string | null, now: Date = new Date()): string {
  const at = answeredAt ? new Date(answeredAt) : null;
  const valid = at && !Number.isNaN(at.getTime()) ? at : null;
  const sameYear = valid ? valid.getFullYear() === now.getFullYear() : true;
  const day = valid
    ? valid.toLocaleDateString("en-US", { month: "short", day: "numeric", ...(sameYear ? {} : { year: "numeric" }), timeZone: "America/New_York" })
    : null;
  const said = period?.trim();
  if (said && day) return `${said} · answered ${day}`;
  if (said) return said;
  return day ? `Answered ${day}` : "From your answer";
}
