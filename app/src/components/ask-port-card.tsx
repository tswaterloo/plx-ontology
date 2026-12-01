"use client";

import { useState } from "react";
import Link from "next/link";
import {
  ArrowUpRight,
  BarChart3,
  Box,
  Calendar,
  CheckSquare,
  ChevronDown,
  ChevronUp,
  CornerDownRight,
  Database,
  FileText,
  Sparkles,
  X,
} from "@/lib/icons";
import { askPortKindLabel, sanitizePortMetadata, type AskPortKind, type AskPortPayload } from "@/lib/ask-port";
import { formatDateTime, objectHref, typeLabel } from "@/lib/format";
import { parseMarkdown } from "@/lib/markdown";
import { RichText } from "@/components/rich-text";

const ISO_DATE_VALUE = /^\d{4}-\d{2}-\d{2}T\d{2}:\d{2}(?::\d{2}(?:\.\d+)?)?(?:Z|[+-]\d{2}:?\d{2})$/;

function formatPortValue(raw: string): string {
  const trimmed = raw.trim();
  if (ISO_DATE_VALUE.test(trimmed)) {
    return formatDateTime(trimmed) || raw;
  }
  return trimmed.replace(/\b\d{4}-\d{2}-\d{2}T\d{2}:\d{2}(?::\d{2}(?:\.\d+)?)?(?:Z|[+-]\d{2}:?\d{2})\b/g, (m) => formatDateTime(m) || m);
}

function portRecordTypeLabel(type: string): string {
  const t = type.trim();
  if (!t) return "Record";
  if (t.length <= 4 && t === t.toUpperCase()) return t;
  return typeLabel(t) || t;
}

function KindIcon({ kind }: { kind: AskPortKind }) {
  const cls = "size-3.5";
  switch (kind) {
    case "meeting":
    case "weekly":
      return <Calendar className={cls} strokeWidth={1.9} aria-hidden />;
    case "followup":
      return <CheckSquare className={cls} strokeWidth={1.9} aria-hidden />;
    case "record":
      return <Box className={cls} strokeWidth={1.9} aria-hidden />;
    case "insight":
      return <BarChart3 className={cls} strokeWidth={1.9} aria-hidden />;
    case "assist":
      return <Sparkles className={cls} strokeWidth={1.9} aria-hidden />;
    case "brief":
    case "document":
    default:
      return <FileText className={cls} strokeWidth={1.9} aria-hidden />;
  }
}

export function AskPortCard({
  payload,
  onDetach,
  onPickPrompt,
  compact = false,
}: {
  payload: AskPortPayload;
  onDetach: () => void;
  onPickPrompt?: (prompt: string) => void;
  compact?: boolean;
}) {
  const [expanded, setExpanded] = useState(false);
  const [showSql, setShowSql] = useState(false);

  const cleanMetadata = sanitizePortMetadata(payload.metadata) ?? [];
  const hasDetails = Boolean(
    payload.summaryMarkdown ||
      cleanMetadata.length > 0 ||
      (payload.linkedRecords && payload.linkedRecords.length > 0) ||
      payload.sql,
  );
  const blocks = payload.summaryMarkdown ? parseMarkdown(payload.summaryMarkdown) : [];
  const prompts = compact ? (payload.suggestedPrompts ?? []).slice(0, 2) : (payload.suggestedPrompts ?? []).slice(0, 3);

  return (
    <section
      className="liquid-glass-surface ask-ported-card rounded-2xl border border-border/75 px-3.5 py-2.5 text-fg shadow-[var(--shadow-sm)]"
      data-testid="ask-ported-context"
      aria-label="Ported context"
    >
      <div className="flex items-start gap-2.5">
        <span className="mt-0.5 flex size-7 shrink-0 items-center justify-center rounded-lg bg-accent-soft text-accent">
          <KindIcon kind={payload.kind} />
        </span>

        <div className="min-w-0 flex-1">
          <div className="flex flex-wrap items-center gap-1.5">
            <span className="inline-flex items-center rounded-[var(--radius)] border border-border/65 bg-bg/75 px-1.5 py-0.5 text-[10.5px] font-semibold uppercase tracking-[0.06em] text-muted">
              {askPortKindLabel(payload.kind)}
            </span>
            <h3 className="truncate text-[13.5px] font-medium leading-5 text-fg">{payload.title}</h3>
          </div>
          {payload.subtitle && (
            <p className="mt-0.5 truncate text-[12px] leading-4 text-muted">{formatPortValue(payload.subtitle)}</p>
          )}
        </div>

        <div className="flex shrink-0 items-center gap-1">
          {payload.backHref && (
            <Link
              href={payload.backHref}
              className="hidden h-7 items-center gap-1 rounded-lg px-2 text-[11.5px] font-medium text-muted transition-colors hover:bg-hover hover:text-fg sm:inline-flex"
            >
              <span>{payload.backLabel || "Source"}</span>
              <ArrowUpRight className="size-3" strokeWidth={1.9} aria-hidden />
            </Link>
          )}
          {hasDetails && (
            <button
              type="button"
              onClick={() => setExpanded((v) => !v)}
              aria-expanded={expanded}
              className="inline-flex h-7 items-center gap-1 rounded-lg border border-border/60 bg-bg/65 px-2 text-[11.5px] font-medium text-muted transition-colors hover:border-border-strong hover:text-fg focus-visible:outline-none focus-visible:ring-2 focus-visible:ring-ring/50"
            >
              <span>{expanded ? "Hide" : "Preview"}</span>
              {expanded ? (
                <ChevronUp className="size-3" strokeWidth={1.9} aria-hidden />
              ) : (
                <ChevronDown className="size-3" strokeWidth={1.9} aria-hidden />
              )}
            </button>
          )}
          <button
            type="button"
            onClick={onDetach}
            aria-label="Remove ported context"
            title="Remove ported context"
            className="inline-flex size-7 items-center justify-center rounded-lg text-muted transition-colors hover:bg-hover hover:text-fg focus-visible:outline-none focus-visible:ring-2 focus-visible:ring-ring/50"
          >
            <X className="size-3.5" strokeWidth={2} aria-hidden />
          </button>
        </div>
      </div>

      {prompts.length > 0 && onPickPrompt && (
        <div className="mt-2 flex flex-wrap items-center gap-1.5 pl-9" data-testid="ask-ported-prompts">
          {prompts.map((prompt) => (
            <button
              key={prompt}
              type="button"
              onClick={() => onPickPrompt(prompt)}
              className="inline-flex max-w-full items-center gap-1.5 rounded-[var(--radius)] border border-border/60 bg-bg/70 px-2.5 py-1 text-left text-[11.5px] leading-4 text-fg/85 transition-[background-color,border-color,transform] duration-150 hover:border-border-strong hover:bg-hover active:scale-[0.98]"
            >
              <CornerDownRight className="size-3 shrink-0 text-accent" strokeWidth={1.9} aria-hidden />
              <span className="truncate">{prompt}</span>
            </button>
          ))}
        </div>
      )}

      {expanded && hasDetails && (
        <div
          className="mt-2.5 space-y-2.5 border-t border-border/55 pt-2.5 pl-0.5 text-[12.5px] leading-5 text-fg/90"
          data-testid="ask-ported-preview"
        >
          {cleanMetadata.length > 0 && (
            <dl className="grid grid-cols-1 gap-x-4 gap-y-2 sm:grid-cols-2 md:grid-cols-3">
              {cleanMetadata.map((item) => (
                <div key={`${item.label}:${item.value}`} className="min-w-0">
                  <dt className="text-[10.5px] font-medium uppercase tracking-[0.05em] text-muted">
                    {item.label}
                  </dt>
                  <dd className="break-words leading-[1.35] text-[12.5px] text-fg">{formatPortValue(item.value)}</dd>
                </div>
              ))}
            </dl>
          )}

          {payload.linkedRecords && payload.linkedRecords.length > 0 && (
            <div className="flex flex-wrap items-center gap-1.5">
              <span className="text-[11px] font-medium text-muted">Linked records:</span>
              {payload.linkedRecords.map((rec) => (
                <Link
                  key={`${rec.type}:${rec.object_id}`}
                  href={objectHref(rec.type, rec.object_id)}
                  className="inline-flex items-center gap-1 rounded-[var(--radius)] border border-border/65 bg-bg/75 px-2 py-0.5 text-[11.5px] text-fg transition-colors hover:border-border-strong hover:bg-hover"
                >
                  <span className="text-muted">{portRecordTypeLabel(rec.type)}</span>
                  <span className="font-medium">{rec.label}</span>
                </Link>
              ))}
            </div>
          )}

          {blocks.length > 0 && (
            <div className="max-h-48 overflow-y-auto rounded-lg border border-border/50 bg-bg/55 px-3 py-2 text-[12.5px] leading-5">
              <RichText blocks={blocks} />
            </div>
          )}

          {payload.sql && (
            <div>
              <button
                type="button"
                onClick={() => setShowSql((v) => !v)}
                className="inline-flex items-center gap-1 text-[11.5px] font-medium text-muted hover:text-fg"
              >
                <Database className="size-3" strokeWidth={1.9} aria-hidden />
                <span>{showSql ? "Hide SQL" : "Show SQL"}</span>
              </button>
              {showSql && (
                <pre className="mt-1.5 max-h-40 overflow-auto rounded-lg border border-border/60 bg-subtle/80 p-2.5 font-mono text-[11.5px] leading-4 text-fg">
                  {payload.sql}
                </pre>
              )}
            </div>
          )}
        </div>
      )}
    </section>
  );
}
