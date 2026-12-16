"use client";
// A figure in a shared item, decided for the person looking at it (the server re-checks the
// answer it came from against their access): shown, or the one line why it is withheld.
import { useEffect, useState } from "react";
import { fetchFigure, type SharedFigure as Fig } from "@/lib/shared/api";
import { plainError } from "@/lib/errors";
import { Lock } from "@/lib/icons";
import { Skeleton } from "@/components/ui/skeleton";

type Table = { columns?: unknown[]; rows?: unknown[][]; about?: string; caption?: string; title?: string };

function cell(v: unknown): string {
  if (v === null || v === undefined) return "";
  return typeof v === "object" ? JSON.stringify(v) : String(v);
}

export function FigureBody({ figure }: { figure: Record<string, unknown> }) {
  const kind = String(figure.kind ?? "");
  if (kind === "answer") return <p className="text-[14px] leading-relaxed text-fg">{cell(figure.text)}</p>;
  if (kind === "chart") {
    const labels = (figure.labels as unknown[]) ?? [];
    const series = (figure.series as { name?: string; values?: unknown[] }[]) ?? [];
    return (
      <FigureTable
        t={{
          title: cell(figure.title),
          columns: [cell(figure.x) || "", ...series.map((s) => cell(s.name))],
          rows: labels.map((l, i) => [l, ...series.map((s) => (s.values ?? [])[i])]),
        }}
      />
    );
  }
  return <FigureTable t={figure as Table} />;
}

function FigureTable({ t }: { t: Table }) {
  const head = t.title || t.caption || t.about;
  return (
    <div className="space-y-1.5">
      {head && <figcaption className="text-[12.5px] font-medium text-muted">{cell(head)}</figcaption>}
      <div className="overflow-x-auto">
        <table className="w-full border-collapse text-[13px]">
          <thead>
            <tr>
              {(t.columns ?? []).map((c, i) => (
                <th key={i} className="border-b border-border-strong px-2.5 py-1.5 text-left text-[12px] font-medium text-muted first:pl-0">
                  {cell(c)}
                </th>
              ))}
            </tr>
          </thead>
          <tbody>
            {(t.rows ?? []).map((r, i) => (
              <tr key={i}>
                {r.map((v, j) => (
                  <td key={j} className="border-b border-border/60 px-2.5 py-1.5 tabular-nums text-fg first:pl-0">
                    {cell(v)}
                  </td>
                ))}
              </tr>
            ))}
          </tbody>
        </table>
      </div>
    </div>
  );
}

export function SharedFigure({ item, figure }: { item: string; figure: string }) {
  const [got, setGot] = useState<Fig | null>(null);
  const [error, setError] = useState<string | null>(null);
  useEffect(() => {
    const ctl = new AbortController();
    fetchFigure(item, figure, ctl.signal).then(setGot, (e) => !ctl.signal.aborted && setError(plainError(e)));
    return () => ctl.abort();
  }, [item, figure]);
  const status = got?.status ?? (error ? "error" : "loading");
  if (status === "withheld" || status === "error") {
    return (
      <div data-testid="shared-figure" data-status={status} className="my-3 flex items-start gap-3 rounded-xl border border-dashed border-border-strong bg-surface/50 px-4 py-3.5">
        <span className="mt-0.5 flex size-7 shrink-0 items-center justify-center rounded-full bg-surface-2 text-muted">
          <Lock className="size-3.5" aria-hidden />
        </span>
        <span className="min-w-0">
          <span className="block text-[13.5px] font-medium text-fg">{status === "withheld" ? "Hidden for you" : "This figure could not be loaded"}</span>
          <span className="block text-[12.5px] leading-relaxed text-muted">{status === "withheld" ? got?.reason : error}</span>
        </span>
      </div>
    );
  }
  return (
    <figure data-testid="shared-figure" data-status={status} className="my-3 rounded-xl border border-border bg-bg px-4 py-3">
      {status === "loading" ? (
        <div className="space-y-2" aria-label="Loading figure">
          <Skeleton className="h-3 w-1/3" />
          <Skeleton className="h-3 w-full" />
          <Skeleton className="h-3 w-5/6" />
        </div>
      ) : (
        <FigureBody figure={got?.figure ?? {}} />
      )}
    </figure>
  );
}
