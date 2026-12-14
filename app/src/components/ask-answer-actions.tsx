"use client";

import { useEffect, useState } from "react";
import Link from "next/link";
import { BarChart3, Check, Copy, SlidersHorizontal, Square } from "@/lib/icons";
import { answerToMarkdown, portToAssist, portToInsights } from "@/lib/ask-port";
import { isSpeechSynthesisSupported, speakText, stopSpeaking } from "@/lib/voice";
import type { Answer } from "@/lib/types";
import type { AskChart } from "./answer-chart";
import { useLater } from "@/lib/use-later";

export async function copyTextSafe(text: string): Promise<boolean> {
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
  label = "Copy Markdown",
  copiedLabel = "Copied Markdown",
  testId = "answer-copy-md",
}: {
  answer: Partial<Answer>;
  question?: string | null;
  className: string;
  label?: string;
  copiedLabel?: string;
  testId?: string;
}) {
  const later = useLater();
  const [copied, setCopied] = useState(false);
  const md = answerToMarkdown(answer, question);
  if (!md) return null;

  const handleCopy = async () => {
    const ok = await copyTextSafe(md);
    if (ok) {
      setCopied(true);
      later(() => setCopied(false), 1800);
    }
  };

  return (
    <button
      type="button"
      onClick={() => void handleCopy()}
      data-testid={testId}
      title="Copy clean Markdown of this answer and its tables"
      className={className}
    >
      {copied ? (
        <Check className="size-3.5 shrink-0 text-ok" strokeWidth={2.2} aria-hidden />
      ) : (
        <Copy className="size-3.5 shrink-0" strokeWidth={2} aria-hidden />
      )}
      <span>{copied ? copiedLabel : label}</span>
    </button>
  );
}

function ShareLinkGlyph({ className }: { className?: string }) {
  return (
    <svg
      xmlns="http://www.w3.org/2000/svg"
      viewBox="0 0 24 24"
      fill="none"
      stroke="currentColor"
      strokeWidth={2}
      strokeLinecap="round"
      strokeLinejoin="round"
      className={className}
      aria-hidden="true"
    >
      <path d="M9 17H7A5 5 0 0 1 7 7h2" />
      <path d="M15 7h2a5 5 0 1 1 0 10h-2" />
      <line x1="8" x2="16" y1="12" y2="12" />
    </svg>
  );
}

export function ShareAnswerButton({
  conversationId,
  answer,
  question,
  className,
}: {
  conversationId?: string | null;
  answer: Partial<Answer>;
  question?: string | null;
  className: string;
}) {
  const later = useLater();
  const [copied, setCopied] = useState(false);

  const handleShare = async () => {
    const cid = conversationId || answer.conversation_id;
    const shareText =
      cid && typeof window !== "undefined"
        ? `${window.location.origin}/ask?c=${encodeURIComponent(cid)}`
        : answerToMarkdown(answer, question);
    if (!shareText) return;
    const ok = await copyTextSafe(shareText);
    if (ok) {
      setCopied(true);
      later(() => setCopied(false), 1800);
    }
  };

  return (
    <button
      type="button"
      onClick={() => void handleShare()}
      data-testid="answer-share-btn"
      title="Copy link to share this conversation"
      className={className}
    >
      {copied ? (
        <Check className="size-3.5 shrink-0 text-ok" strokeWidth={2.2} aria-hidden />
      ) : (
        <ShareLinkGlyph className="size-3.5 shrink-0" />
      )}
      <span>{copied ? "Link copied" : "Share"}</span>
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

function SpeakerGlyph({ className }: { className?: string }) {
  return (
    <svg
      xmlns="http://www.w3.org/2000/svg"
      viewBox="0 0 24 24"
      fill="none"
      stroke="currentColor"
      strokeWidth={2}
      strokeLinecap="round"
      strokeLinejoin="round"
      className={className}
      aria-hidden="true"
    >
      <polygon points="11 5 6 9 2 9 2 15 6 15 11 19 11 5" />
      <path d="M15.54 8.46a5 5 0 0 1 0 7.07" />
      <path d="M19.07 4.93a10 10 0 0 1 0 14.14" />
    </svg>
  );
}

export function ReadAloudButton({
  answer,
  question,
  text,
  className,
}: {
  answer?: Partial<Answer>;
  question?: string | null;
  text?: string | null;
  className: string;
}) {
  const [supported, setSupported] = useState(false);
  const [speaking, setSpeaking] = useState(false);

  useEffect(() => {
    setSupported(isSpeechSynthesisSupported());
    return () => {
      stopSpeaking();
    };
  }, []);

  const rawText = (text ?? answer?.direct_answer ?? (answer ? answerToMarkdown(answer, question) : "") ?? "").trim();
  if (!supported || !rawText) return null;

  const toggle = () => {
    if (speaking) {
      stopSpeaking();
      setSpeaking(false);
      return;
    }
    const ok = speakText(rawText, {
      onStart: () => setSpeaking(true),
      onEnd: () => setSpeaking(false),
      onError: () => setSpeaking(false),
    });
    if (ok) setSpeaking(true);
  };

  return (
    <button
      type="button"
      onClick={toggle}
      aria-pressed={speaking}
      data-testid="answer-read-aloud"
      title={speaking ? "Stop reading answer aloud" : "Read this answer aloud"}
      className={className}
    >
      {speaking ? (
        <Square className="size-3 shrink-0 fill-current text-accent" aria-hidden />
      ) : (
        <SpeakerGlyph className="size-3.5 shrink-0" />
      )}
      <span>{speaking ? "Stop speaking" : "Read aloud"}</span>
    </button>
  );
}
