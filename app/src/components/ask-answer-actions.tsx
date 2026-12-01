"use client";

import { useState } from "react";
import Link from "next/link";
import { BarChart3, Check, Copy, SlidersHorizontal } from "@/lib/icons";
import { answerToMarkdown, portToAssist, portToInsights } from "@/lib/ask-port";
import type { Answer } from "@/lib/types";
import type { AskChart } from "./answer-chart";

async function copyTextSafe(text: string): Promise<boolean> {
  if (!text) return false;
  try {
    if (typeof navigator !== "undefined" && navigator.clipboard?.writeText) {
      await navigator.clipboard.writeText(text);
      return true;
    }
  } catch {
    // Fallback below if clipboard API is unavailable or blocked
  }
  if (typeof document === "undefined") return false;
  try {
    const area = document.createElement("textarea");
    area.value = text;
    area.setAttribute("readonly", "");
    area.style.position = "fixed";
    area.style.opacity = "0";
    document.body.appendChild(area);
    area.select();
    const ok = document.execCommand("copy");
    document.body.removeChild(area);
    return ok;
  } catch {
    return false;
  }
}

export function CopyMarkdownButton({
  answer,
  question,
  className,
}: {
  answer: Partial<Answer>;
  question?: string | null;
  className: string;
}) {
  const [copied, setCopied] = useState(false);
  const md = answerToMarkdown(answer, question);
  if (!md) return null;

  const handleCopy = async () => {
    const ok = await copyTextSafe(md);
    if (ok) {
      setCopied(true);
      window.setTimeout(() => setCopied(false), 1800);
    }
  };

  return (
    <button
      type="button"
      onClick={() => void handleCopy()}
      data-testid="answer-copy-md"
      title="Copy clean Markdown of this answer and its tables"
      className={className}
    >
      {copied ? (
        <Check className="size-3.5 shrink-0 text-ok" strokeWidth={2.2} aria-hidden />
      ) : (
        <Copy className="size-3.5 shrink-0" strokeWidth={2} aria-hidden />
      )}
      <span>{copied ? "Copied Markdown" : "Copy Markdown"}</span>
    </button>
  );
}

export function PortToChartsButton({
  answer,
  chart,
  question,
  className,
}: {
  answer: Answer;
  chart?: AskChart;
  question?: string | null;
  className: string;
}) {
  const citedWithSql = (answer.cited ?? []).find((t) => Boolean(t.query));
  const sql = chart?.sql || citedWithSql?.query || undefined;
  const summary = (answer.direct_answer || "").trim();
  const title = (chart?.title || citedWithSql?.about || question || answer.question || "Saved tile").slice(0, 160);
  if (!sql && !summary && !(answer.charts ?? []).length) return null;

  return (
    <Link
      href="/insights?port=1"
      prefetch={false}
      onClick={() =>
        portToInsights({
          title,
          question: (question || answer.question || "").slice(0, 600) || undefined,
          summary: summary || undefined,
          sql,
          chart,
          charts: answer.charts,
          backHref: answer.conversation_id ? `/ask?c=${encodeURIComponent(answer.conversation_id)}` : "/ask",
        })
      }
      data-testid="answer-port-charts"
      title="Open this query or chart in the charts builder"
      className={className}
    >
      <BarChart3 className="size-3.5 shrink-0" strokeWidth={2} aria-hidden />
      <span>Open in charts</span>
    </Link>
  );
}

export function PortToSwitchButton({
  answer,
  question,
  className,
}: {
  answer: Answer;
  question?: string | null;
  className: string;
}) {
  const cleanQuestion = (question || answer.question || "").trim();
  const summary = (answer.direct_answer || "").trim();
  if (!cleanQuestion && !summary) return null;

  const title = (cleanQuestion || "Monitor this finding").slice(0, 120);
  const instruction = cleanQuestion
    ? `Monitor: ${cleanQuestion}${summary ? `\n\nBaseline finding: ${summary.slice(0, 600)}` : ""}`
    : summary.slice(0, 800);

  return (
    <Link
      href="/assist?tab=switches&port=1"
      prefetch={false}
      onClick={() =>
        portToAssist({
          mode: "switch",
          title,
          instruction,
          summary: summary || undefined,
          sourceQuestion: cleanQuestion || undefined,
          backHref: answer.conversation_id ? `/ask?c=${encodeURIComponent(answer.conversation_id)}` : "/ask",
        })
      }
      data-testid="answer-port-switch"
      title="Turn this check into a recurring custom switch in Assist"
      className={className}
    >
      <SlidersHorizontal className="size-3.5 shrink-0" strokeWidth={2} aria-hidden />
      <span>Create switch</span>
    </Link>
  );
}
