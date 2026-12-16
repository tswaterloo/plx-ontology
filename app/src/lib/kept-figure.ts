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
 *  asked again ahead of them) whose answer named no period or trend: it says it is as of that
 *  answer and how to update it, never a bare date that reads stale (12-16: "Gross margin" read
 *  only "As of Dec 9, 12:14 PM" beside cards with a comparison and a trend line). */
export function askedFigureWords(asOf?: string | null): string {
  const read = asOf ? asOf.replace(/^As of /, "") : "";
  return read ? `From your answer of ${read}; ask again to update` : "From your answer; ask again to update";
}
