"use client";

// Numbered citation markers in an answer's text, each pointing at its numbered source in the
// sources list under the answer (``components/answer-sources``). The markers are put into the
// text only as it is shown (never into the answer kept, copied or exported), as a private
// token the inline renderer turns into a small number.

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

/** Ask to show source ``n`` of the answer ``scope`` (the panel opens and scrolls to it). */
export function showSource(scope: string, n: number) {
  if (typeof window === "undefined") return;
  window.dispatchEvent(new CustomEvent("workbench:show-source", { detail: { scope, n } }));
}

export function CiteMarks({ marks, scope: given }: { marks: number[]; scope?: string }): ReactNode {
  const inScope = useContext(CiteScope);
  const scope = given ?? inScope;
  if (marks.length === 0) return null;
  return (
    <>
      {marks.map((n, i) => (
        <sup key={i} className="ml-0.5 align-[2px] text-[11px] leading-none">
          <button
            type="button"
            onClick={() => showSource(scope ?? "", n)}
            className="cursor-pointer rounded-[4px] bg-accent-soft px-[5px] py-px font-semibold text-accent"
            aria-label={`Source ${n}`}
            data-testid="cite-mark"
          >
            {n}
          </button>
        </sup>
      ))}
    </>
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
