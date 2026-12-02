"use client";

import { Check, Code2, Copy, Database, RotateCw, ShieldCheck } from "@/lib/icons";
import Link from "next/link";
import { useEffect, useMemo, useState } from "react";
import { definitionMeta } from "@/components/definition-lines";
import { recordsHrefFor } from "@/components/insights/ontology-map";
import { cn } from "@/lib/cn";
import { ago, formatDate } from "@/lib/format";
import type { InsightInfo, InsightResult } from "@/lib/types";

const SQL_SOURCE_RE = /\b(?:from|join)\s+((?:[a-z_][a-z0-9_]*\.)?[a-z_][a-z0-9_]*)/gi;
const SQL_KEYWORDS = new Set(["select", "where", "lateral", "unnest", "values", "generate_series"]);

/** Pure: extract table/view names referenced in a SQL query when `work.views` is absent. */
export function extractSqlSources(sql?: string | null, declaredViews?: readonly string[] | null): string[] {
  const seen = new Set<string>();
  const out: string[] = [];
  const add = (raw: string) => {
    const clean = raw.trim().replace(/^"+|"+$/g, "");
    if (!clean || SQL_KEYWORDS.has(clean.toLowerCase())) return;
    if (!seen.has(clean.toLowerCase())) {
      seen.add(clean.toLowerCase());
      out.push(clean);
    }
  };
  for (const v of declaredViews ?? []) add(v);
  if (out.length === 0 && sql) {
    let m: RegExpExecArray | null;
    const re = new RegExp(SQL_SOURCE_RE.source, "gi");
    while ((m = re.exec(sql)) !== null) {
      add(m[1]);
    }
  }
  return out;
}

/**
 * Databricks Genie-grade "SQL & Data" provenance and query inspector:
 * - Verified Asset badge when backed by a governed measure
 * - Source tables/views queried (clickable to /records)
 * - Row count & freshness timestamps
 * - Expandable governed SQL with one-click Copy SQL
 */
export function SqlLineageInspector({
  item,
  data,
  sqlExpandedDefault = false,
  onRefresh,
  refreshing = false,
}: {
  item: InsightInfo;
  data: InsightResult;
  sqlExpandedDefault?: boolean;
  onRefresh?: () => void;
  refreshing?: boolean;
}) {
  const [sqlOpen, setSqlOpen] = useState(sqlExpandedDefault);
  const [copied, setCopied] = useState(false);

  useEffect(() => {
    if (sqlExpandedDefault) setSqlOpen(true);
  }, [sqlExpandedDefault]);

  const sources = useMemo(
    () => extractSqlSources(data.sql, data.work?.views),
    [data.sql, data.work?.views],
  );
  const domain = item.measure?.owner || (item.group ? item.group.replace(/^Measures:\s*/i, "") : "Operations");
  const rowCount = data.row_count ?? data.rows?.length ?? 0;
  const rowText = data.truncated && data.total_rows
    ? `${rowCount.toLocaleString()} of ${data.total_rows.toLocaleString()} rows`
    : `${rowCount.toLocaleString()} ${rowCount === 1 ? "row" : "rows"}`;
  const asOf = data.drawn?.as_of ?? data.as_of ?? null;

  const copySql = async () => {
    if (!data.sql) return;
    try {
      await navigator.clipboard.writeText(data.sql);
      setCopied(true);
      window.setTimeout(() => setCopied(false), 1800);
    } catch {
      // clipboard unavailable in restricted contexts
    }
  };

  return (
    <div
      className="space-y-2 rounded-lg border border-border/80 bg-bg/70 p-2.5 text-[12px]"
      data-testid={`sql-lineage-${item.id}`}
    >
      {/* Provenance & Trust Summary Bar */}
      <div className="flex flex-wrap items-center justify-between gap-2">
        <div className="flex flex-wrap items-center gap-1.5">
          {item.measure ? (
            <span
              className="inline-flex items-center gap-1 rounded-md border border-border bg-surface px-1.5 py-0.5 text-[11px] font-medium text-muted"
              title={definitionMeta(item.measure)}
              data-testid={`trusted-asset-badge-${item.id}`}
            >
              {/* "Verified" waits for accuracy checks that have run (12-01: 0 of 76 had) */}
              <ShieldCheck className="size-3 shrink-0" strokeWidth={2.2} aria-hidden />
              Defined measure
            </span>
          ) : (
            <span className="inline-flex items-center gap-1 rounded-md border border-border bg-surface px-1.5 py-0.5 text-[11px] font-medium text-muted">
              <Code2 className="size-3 shrink-0" strokeWidth={2} aria-hidden />
              {item.saved ? "Saved SQL" : "Live SQL"}
            </span>
          )}
          <span className="text-muted tabular-nums" data-testid={`lineage-rows-${item.id}`}>
            {rowText}
          </span>
          {asOf && (
            <>
              <span className="h-3 w-px bg-border" aria-hidden />
              <span className="text-muted tabular-nums">As of {formatDate(asOf, { short: true })}</span>
            </>
          )}
          {data.read_at && (
            <>
              <span className="h-3 w-px bg-border" aria-hidden />
              <span className="text-faint tabular-nums">Read {ago(data.read_at)}</span>
            </>
          )}
        </div>
        {onRefresh && (
          <button
            type="button"
            onClick={onRefresh}
            disabled={refreshing}
            className="inline-flex h-6 items-center gap-1 rounded-md border border-border bg-bg px-2 text-[11.5px] font-medium text-muted hover:border-border-strong hover:bg-hover hover:text-fg disabled:opacity-50 cursor-pointer"
          >
            <RotateCw className={cn("size-3 shrink-0", refreshing && "animate-spin")} strokeWidth={2} aria-hidden />
            {refreshing ? "Updating" : "Refresh"}
          </button>
        )}
      </div>

      {/* Queried Sources */}
      {sources.length > 0 && (
        <div className="flex flex-wrap items-center gap-1.5 text-[11.5px]">
          <span className="inline-flex items-center gap-1 text-faint">
            <Database className="size-3 shrink-0" strokeWidth={1.9} aria-hidden />
            Sources:
          </span>
          {sources.map((src) => (
            <Link
              key={src}
              prefetch={false}
              href={recordsHrefFor(src, domain)}
              className="inline-flex items-center rounded border border-border/80 bg-surface px-1.5 py-0.5 font-mono text-[11px] text-fg transition-colors hover:border-border-strong hover:text-accent"
            >
              {src}
            </Link>
          ))}
        </div>
      )}

      {/* Expandable SQL Block with 1-Click Copy */}
      {data.sql && (
        <div className="space-y-1.5" data-testid={`insight-query-${item.id}`}>
          <div className="flex items-center justify-between gap-2">
            <button
              type="button"
              aria-expanded={sqlOpen}
              onClick={() => setSqlOpen((o) => !o)}
              className="text-[12px] text-accent underline-offset-2 hover:underline cursor-pointer"
            >
              {sqlOpen ? "Hide query" : "Show query"}
            </button>
            {sqlOpen && (
              <button
                type="button"
                onClick={() => void copySql()}
                data-testid={`copy-sql-${item.id}`}
                className="inline-flex h-6 items-center gap-1 rounded-md border border-border bg-bg px-2 text-[11.5px] font-medium text-muted hover:border-border-strong hover:bg-hover hover:text-fg cursor-pointer"
              >
                {copied ? (
                  <>
                    <Check className="size-3 shrink-0 text-ok" strokeWidth={2.2} aria-hidden />
                    Copied SQL
                  </>
                ) : (
                  <>
                    <Copy className="size-3 shrink-0" strokeWidth={2} aria-hidden />
                    Copy SQL
                  </>
                )}
              </button>
            )}
          </div>
          {sqlOpen && (
            <pre className="max-h-56 overflow-auto whitespace-pre-wrap rounded-md border border-border bg-surface p-2.5 font-mono text-[11.5px] leading-relaxed text-fg">
              {data.sql}
            </pre>
          )}
        </div>
      )}
    </div>
  );
}
