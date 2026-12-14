"use client";

// Numbered citation markers in an answer's text, each pointing at its numbered source in the
// sources list under the answer (``components/answer-sources``). The markers are put into the
// text only as it is shown (never into the answer kept, copied or exported), as a private
// token the inline renderer turns into a small number.

import { useAskWorkspace } from "./ask-workspace";
import { createContext, Fragment, useContext, type ReactNode } from "react";

/** The answer the markers below belong to (its id), so a click opens that answer's list. */
export const CiteScope = createContext<string>("");

/** ⟦1,3⟧: the sources 1 and 3 back the text just before it. */
export const CITE_RE = /⟦(\d+(?:,\d+)*)⟧/g;

export const citeToken = (ns: number[]) => `⟦${ns.join(",")}⟧`;

/** ``text`` without its citation tokens, and the numbers they carried. */
export function splitCites(text: string): { text: string; marks: number[] } {
  const marks: number[] = [];
  const clean = text.replace(CITE_RE, (_m, ns: string) => {
    for (const n of ns.split(",")) marks.push(Number(n));
    return "";
  });
  return { text: clean, marks };
}

/** Ask to show source ``n`` of the answer ``scope`` (the panel opens on it, listing the
 * other numbers of the same mark, ``group``). */
export function showSource(scope: string, n: number, group: number[] = [n]) {
  if (typeof window === "undefined") return;
  window.dispatchEvent(new CustomEvent("workbench:show-source", { detail: { scope, n, group } }));
}

/** "4–6", "1, 3": a mark's numbers, a run of consecutive ones said as its ends. */
export function citeLabel(ns: number[]): string {
  const runs: [number, number][] = [];
  for (const n of [...new Set(ns)].sort((a, b) => a - b)) {
    const last = runs[runs.length - 1];
    if (last && n === last[1] + 1) last[1] = n;
    else runs.push([n, n]);
  }
  return runs.map(([a, b]) => (a === b ? `${a}` : `${a}\u2013${b}`)).join(", ");
}

/** One small chip for a mark's numbers; it opens the first and lists them all. */
export function CiteMarks({ marks, scope: given }: { marks: number[]; scope?: string }): ReactNode {
  const ask = useAskWorkspace();
  const inScope = useContext(CiteScope);
  const scope = given ?? inScope;
  if (marks.length === 0) return null;
  const ns = [...new Set(marks)].sort((a, b) => a - b);
  return (
    <sup className="ml-0.5 align-[2px] text-[11px] leading-none">
      <button
        type="button"
        onClick={() => showSource(scope ?? "", ns[0], ns)}
        className="ans-cite cursor-pointer rounded-[4px] bg-accent-soft px-[5px] py-px font-semibold text-accent"
        aria-label={ns.length > 1 ? `Sources ${ns.join(", ")}` : `Source ${ns[0]}`}
        title={!ask ? undefined : ns.length > 1 ? `Open sources ${citeLabel(ns)}` : `Open source ${ns[0]}`}
        data-testid="cite-mark"
      >
        {citeLabel(ns)}
      </button>
    </sup>
  );
}

/** Text with each citation token shown as its numbers; ``render`` draws the text between. */
export function withCites(text: string, render: (part: string, key: string) => ReactNode, scope?: string): ReactNode {
  if (!text.includes("⟦")) return render(text, "t");
  const out: ReactNode[] = [];
  let at = 0;
  let k = 0;
  for (const m of text.matchAll(CITE_RE)) {
    out.push(<Fragment key={`t${k}`}>{render(text.slice(at, m.index), `t${k}`)}</Fragment>);
    out.push(<CiteMarks key={`c${k}`} marks={m[1].split(",").map(Number)} scope={scope} />);
    at = (m.index ?? 0) + m[0].length;
    k += 1;
  }
  out.push(<Fragment key="end">{render(text.slice(at), "end")}</Fragment>);
  return out;
}

/** ⟪715,735.37⟫: a figure a source of the answer holds, where the answer says it; it opens
 * where the figure came from (``showFigure``). */
export const FIGURE_OPEN = "⟪";
export const FIGURE_CLOSE = "⟫";
export const FIGURE_MARK_RE = /⟪([^⟪⟫]+)⟫/g;
export type FigureClick = { scope: string; figure: string; button?: HTMLButtonElement };

/** Ask to show where the figure ``figure`` of the answer ``scope`` came from. */
export function showFigure(scope: string, figure: string, button?: HTMLButtonElement) {
  if (typeof window === "undefined") return;
  window.dispatchEvent(new CustomEvent("workbench:show-figure", { detail: { scope, figure, button } }));
}

function FigureMark({ figure, children }: { figure: string; children: ReactNode }) {
  const scope = useContext(CiteScope);
  return (
    <button type="button" onClick={(event) => showFigure(scope, figure, event.currentTarget)} className="ans-fig" title="Where this figure comes from" data-testid="figure-mark">
      {children}
    </button>
  );
}

/** Text with each marked figure as a button that opens its trace; ``render`` draws the rest
 * (and the figure's own words). Text with no marks is ``render``'s. */
export function withFigures(text: string, render: (part: string, key: string) => ReactNode): ReactNode {
  if (!text.includes(FIGURE_OPEN)) return render(text, "f");
  const out: ReactNode[] = [];
  let at = 0;
  let k = 0;
  for (const m of text.matchAll(FIGURE_MARK_RE)) {
    out.push(<Fragment key={`f${k}`}>{render(text.slice(at, m.index), `f${k}`)}</Fragment>);
    out.push(<FigureMark key={`m${k}`} figure={m[1]}>{render(m[1], `m${k}`)}</FigureMark>);
    at = (m.index ?? 0) + m[0].length;
    k += 1;
  }
  out.push(<Fragment key="fend">{render(text.slice(at), "fend")}</Fragment>);
  return out;
}

/** ``text`` without its figure marks (the words as written). */
export const withoutFigureMarks = (text: string) => text.replace(/[⟪⟫]/g, "");
