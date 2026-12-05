// What a catalogue measure leaves out of its figure, said the same way wherever the figure is
// shown (Home's metric cards, the Schedule's late orders): the parameter's own words and its
// count, read through the reader's door by the server (``measures.excluded_statements``).
export type LeftOut = { parameter: string; says: string; n?: number | null; why?: string | null };

/** One left-out line: "Not counted here: 46 open on the books but not live: ..." (a count that
 * could not be read says so, never 0). */
export function leftOutLine(x: LeftOut): string {
  const says = x.says.trim().replace(/\.$/, "");
  return x.n == null ? `Not counted here (count not read): ${says}` : `Not counted here: ${x.n} ${says}`;
}

/** The lines worth saying beside a figure: every exclusion that leaves something out, or whose
 * count could not be read. */
export function leftOutLines(items: readonly LeftOut[] | null | undefined): string[] {
  return (items ?? []).filter((x) => x.n == null || x.n > 0).map(leftOutLine);
}

/** The quiet one-line form of what a figure leaves out ("15 not counted"; "Some not counted" when a
 * count could not be read), the full lines being its hover text. null when nothing is left out. */
export function leftOutShort(items: readonly LeftOut[] | null | undefined): string | null {
  const shown = (items ?? []).filter((x) => x.n == null || x.n > 0);
  if (shown.length === 0) return null;
  if (shown.some((x) => x.n == null)) return "Some not counted";
  return `${shown.reduce((t, x) => t + (x.n ?? 0), 0).toLocaleString("en-US")} not counted`;
}
