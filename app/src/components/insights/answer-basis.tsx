"use client";

import { CircleAlert, Pin, ShieldCheck } from "@/lib/icons";
import { useContext, useState } from "react";
import { PinnedHere } from "@/components/insights/pinned";
import { saveInsight } from "@/lib/api";
import { plainError } from "@/lib/errors";
import type { Answer, MeasureInfo } from "@/lib/types";

type Cited = NonNullable<Answer["cited"]>[number];
type Checked = NonNullable<MeasureInfo["checked"]>;
type ChartSpec = NonNullable<NonNullable<Answer["charts"]>[number]["spec"]>;

export type BasisMeasure = { id: string; name: string; definition: string; period?: string | null; checked?: Checked | null };

/** What an answer's figures stand on: governed measures (the catalogue's agreed definitions)
 * or a custom query the Ask wrote because none fits. ``trusted`` only when every figure table
 * is a measure and the nightly number check currently vouches for each one; otherwise
 * ``why`` says why not. ``kind: none``: the answer read no figure table (mail, documents). */
export type Basis = {
  kind: "measure" | "mixed" | "custom" | "none";
  measures: BasisMeasure[];
  custom: Cited[];
  trusted: boolean;
  why: string;
};

const listed = (names: string[]) =>
  names.length <= 1 ? (names[0] ?? "") : `${names.slice(0, -1).join(", ")} and ${names[names.length - 1]}`;

/** Pure: the answer's basis (see ``Basis``) from its cited tables and the measures list with
 * each one's nightly check (``InsightList.measures[].checked``). A measure the list does not
 * hold, or holds with no check, is not verified: never trusted by default. */
export function answerBasis(answer: Pick<Answer, "cited">, catalogue: readonly MeasureInfo[]): Basis {
  const figures = (answer.cited ?? []).filter((t) => t.measure || t.query);
  const byId = new Map(catalogue.map((m) => [m.id, m]));
  const seen = new Map<string, BasisMeasure>();
  for (const t of figures) {
    const m = t.measure;
    if (!m || seen.has(m.id)) continue;
    seen.set(m.id, { id: m.id, name: m.name, definition: m.definition, period: m.period ?? null, checked: byId.get(m.id)?.checked ?? null });
  }
  const measures = [...seen.values()];
  const custom = figures.filter((t) => !t.measure);
  if (figures.length === 0) return { kind: "none", measures, custom, trusted: false, why: "" };
  if (measures.length === 0)
    return {
      kind: "custom",
      measures,
      custom,
      trusted: false,
      why: "Worked out with a custom query because no agreed measure fits this question, so no nightly check covers it.",
    };
  const names = measures.map((m) => m.name);
  if (custom.length > 0)
    return {
      kind: "mixed",
      measures,
      custom,
      trusted: false,
      why: `Partly from ${listed(names)}, partly from a custom query that no nightly check covers.`,
    };
  const doubtful = measures.find((m) => m.checked?.status !== "trusted");
  if (doubtful)
    return {
      kind: "measure",
      measures,
      custom,
      trusted: false,
      why: `${doubtful.name}: ${doubtful.checked?.why ?? "its nightly check result is not available here."}`,
    };
  return {
    kind: "measure",
    measures,
    custom,
    trusted: true,
    why: `Built on ${listed(names)}, which matched the database in the last nightly check.`,
  };
}

const HIDDEN_COLUMNS = new Set(["row_count", "unread_cells", "handle", "cite"]);
const isCurrency = (c: string) => /(^|_)currency$/i.test(c);
const isTime = (c: string) => /^(month|week|day|date|quarter|year)$|_(date|month|week)$/i.test(c);
const isNumber = (v: string | null | undefined) => v !== null && v !== undefined && v !== "" && Number.isFinite(Number(v));

/** Pure: the table an answer's pin keeps (its first measure table, else its first custom
 * figure table with a numeric column) and the chart it is drawn as by default: a time column
 * gives a line, a label column a bar, neither a figure tile; a currency column splits the
 * series (a figure tile: one per currency), so currencies are never added. Null when no table
 * has a statement and a number to draw. */
export function pinOfAnswer(answer: Pick<Answer, "cited">): { table: Cited; spec: ChartSpec } | null {
  const figures = (answer.cited ?? []).filter((t) => t.query && t.rows.length > 0);
  const ordered = [...figures.filter((t) => t.measure), ...figures.filter((t) => !t.measure)];
  for (const table of ordered) {
    const cols = table.columns.map((c, i) => ({ c, i })).filter(({ c }) => !HIDDEN_COLUMNS.has(c));
    const numeric = cols.filter(({ c, i }) => !isCurrency(c) && !isTime(c) && table.rows.every((r) => r[i] === null || r[i] === "" || isNumber(r[i])) && table.rows.some((r) => isNumber(r[i])));
    if (numeric.length === 0) continue;
    const y = (numeric.some(({ c }) => c === "value") ? numeric.filter(({ c }) => c === "value") : numeric).slice(0, 6).map(({ c }) => c);
    const currency = cols.find(({ c }) => isCurrency(c))?.c ?? null;
    const time = cols.find(({ c }) => isTime(c))?.c ?? null;
    const label = cols.find(({ c, i }) => c !== currency && c !== time && !numeric.some((n) => n.i === i))?.c ?? null;
    const split = currency && y.length === 1 ? { split: currency } : {};
    if (time) return { table, spec: { kind: "line", x: time, y, ...split } };
    if (label) return { table, spec: { kind: "bar", x: label, y, ...split } };
    return { table, spec: { kind: "kpi", x: null, y, ...(currency ? { facet: currency } : {}) } };
  }
  return null;
}

function PinAnswer({ answer, question }: { answer: Answer; question: string }) {
  const here = useContext(PinnedHere);
  const [state, setState] = useState<"idle" | "saving" | "pinned" | "failed">("idle");
  const [problem, setProblem] = useState("");
  // an answer that draws a chart is pinned from the chart itself (its own pin button)
  if ((answer.charts ?? []).some((c) => c.sql)) return null;
  const pin = pinOfAnswer(answer);
  if (!pin) return null;
  const save = async () => {
    setState("saving");
    setProblem("");
    try {
      await saveInsight({
        title: question.slice(0, 160) || "Pinned answer",
        question: question.slice(0, 2000),
        sql: pin.table.query ?? "",
        chart: pin.spec,
        schedule: "",
        notify: "never",
      });
      setState("pinned");
      here?.();
    } catch (err) {
      setProblem(plainError(err));
      setState("failed");
    }
  };
  return (
    <span className="inline-flex items-center gap-2 text-[12px]">
      {state === "pinned" ? (
        <span data-testid="answer-pinned">Added to My charts</span>
      ) : (
        <button
          type="button"
          onClick={save}
          disabled={state === "saving"}
          data-testid="answer-pin"
          className="inline-flex h-7 items-center gap-1 rounded-md border border-border px-2 font-medium hover:bg-hover disabled:opacity-50 cursor-pointer"
        >
          <Pin className="size-3.5" aria-hidden />
          {state === "saving" ? "Adding" : "Add to My charts"}
        </button>
      )}
      {state === "failed" && problem && <span className="text-muted" role="alert">{problem}</span>}
    </span>
  );
}

const plainView = (v: string) => v.replace(/^biz\./, "").replace(/_/g, " ");

/** Under an Insights answer: whether its figures are trusted (a governed measure the nightly
 * number check vouches for) or not verified and why, how they were calculated (each measure's
 * definition and time window, or that a custom query was used and what it read), the SQL for
 * Advanced readers only, and a pin to My charts when the answer has no chart of its own. */
export function AnswerBasis({ answer, question, measures, advanced }: { answer: Answer; question: string; measures: readonly MeasureInfo[]; advanced: boolean }) {
  const basis = answerBasis(answer, measures);
  if (basis.kind === "none") return null;
  const views = [...new Set(basis.custom.flatMap((t) => (t.work?.views ?? []).map(plainView)))];
  const sqls = [...(answer.cited ?? [])].filter((t) => t.query).map((t) => ({ about: t.measure?.name ?? t.about, sql: t.query as string }));
  return (
    <div className="space-y-2 rounded-lg border border-border/80 bg-surface/50 px-3 py-2.5 text-[12.5px] leading-5" data-testid="answer-basis">
      <div className="flex flex-wrap items-center gap-2">
        {basis.trusted ? (
          <span className="inline-flex items-center gap-1 rounded-md bg-ok/12 px-1.5 py-0.5 font-medium text-ok" data-testid="answer-trusted">
            <ShieldCheck className="size-3.5" aria-hidden /> Trusted
          </span>
        ) : (
          <span className="inline-flex items-center gap-1 rounded-md bg-surface-2 px-1.5 py-0.5 font-medium text-muted" data-testid="answer-not-verified">
            <CircleAlert className="size-3.5" aria-hidden /> Not yet checked
          </span>
        )}
        <span className="min-w-0 flex-1 text-muted">{basis.why}</span>
        <PinAnswer answer={answer} question={question} />
      </div>
      <details className="group" data-testid="answer-how">
        <summary className="cursor-pointer font-medium text-fg [&::-webkit-details-marker]:hidden">How this was calculated</summary>
        <ul className="mt-1.5 space-y-1.5">
          {basis.measures.map((m) => (
            <li key={m.id}>
              <span className="font-medium text-fg">{m.name}</span>
              <span className="text-muted"> (agreed measure): {m.definition}</span>
              {m.period && <span className="block text-muted">Time window: {m.period}</span>}
            </li>
          ))}
          {basis.custom.length > 0 && (
            <li className="text-muted" data-testid="answer-custom-query">
              <span className="font-medium text-fg">Custom query</span>
              {views.length > 0 ? ` reading ${listed(views)}` : ""}: written for this question because no agreed measure fits it. The answer above says the period it covers.
            </li>
          )}
        </ul>
        {advanced && sqls.length > 0 && (
          <div className="mt-2 space-y-1.5" data-testid="answer-sql">
            {sqls.map((s, i) => (
              <div key={i}>
                <p className="text-[11.5px] font-medium text-muted">{s.about}</p>
                <pre className="overflow-x-auto rounded-md bg-surface-2 p-2 text-[11.5px] leading-4 whitespace-pre-wrap">{s.sql}</pre>
              </div>
            ))}
          </div>
        )}
      </details>
    </div>
  );
}
