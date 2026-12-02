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
