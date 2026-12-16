"use client";

import dynamic from "next/dynamic";
import { ArrowRight, ArrowUpRight, Bookmark, Check, ChevronRight, CornerDownRight, Loader2, RotateCw, Square } from "@/lib/icons";
import Link from "next/link";
import { useEffect, useState } from "react";
import { cn } from "@/lib/cn";
import { FINAL_ERRORS, type NoticeKind } from "@/lib/errors";
import type { TurnRequest } from "@/lib/thread";
import { formatDate, internalType, objectHref, plural, proseMoney, readable, recordKind, recordLabel, safeHref, scrubProgressUuids, SYSTEM_LABEL, typeLabel } from "@/lib/format";
import { fieldPairs, parseMarkdown, splitTables, type Block } from "@/lib/markdown";
import { lastPick, rememberPick } from "@/lib/picks";
import { toggleSaved, useSaved } from "@/lib/saved";
import type { Answer, AskPersonEvent, Fact, ObjectRef, Source, Understanding } from "@/lib/types";
import { AskedPerson } from "./ask-person-card";
import { CheckedList, ConflictCard, conflictField, Disclosure, FactList, FreshnessLabel, HiddenNotice, isRealConflict, missingText, NotFoundSection, unconfirmed } from "./answer-parts";
import { EvidenceTrailCard, trailNextAction, trailStepCount } from "./evidence-trail";
import { EvidenceList } from "./evidence-list";
import { orderSources } from "./answer-sources";
import { Feedback } from "./feedback";
import { AskDrafts, AttachmentNotes } from "./ask-drafts";
import type { InstructAsk } from "./instruction-part";
import { ClarifyPart, type ClarifyReply } from "./clarify-part";
import { CopyMarkdownButton, PortToChartsButton, PortToSwitchButton, ReadAloudButton } from "./ask-answer-actions";
import { AskDisplaySwitcher } from "./ask-display-switcher";
import { Inlines, RichText } from "./rich-text";
import { CiteNumbers, EvidenceDrawer, SourceChips, sourceName } from "./source-chip";
import { lateFigure, OpenRing, StatusGlyph, SystemCode } from "./ui/glyphs";
import { ErrorNotice } from "./ui/notice";
import { SimpleAnswer, type CanvasArtifact } from "./simple-answer";
import { fileArtifact, isSimple } from "./ask-answer-helpers";
import { MadeCards } from "./answer-context";
import { progressSteps } from "@/lib/ask-progress";
export { isSimple };
import { fastLazy } from "@/lib/fast-lazy";
import { ShowAll } from "@/components/show-all";
import { colLabel } from "@/components/answer-format";

const Related = fastLazy(() => import("@/components/related").then((m) => m.Related));
const ProfitabilityView = fastLazy(() => import("./cost-breakdown").then((m) => m.ProfitabilityView));
const EmailDraftButton = fastLazy(() => import("./email-draft-button").then((m) => m.EmailDraftButton));
const ExcelExportButton = fastLazy(() => import("./excel-export-button").then((m) => m.ExcelExportButton));
const ProposalCards = fastLazy(() => import("./proposal-cards").then((m) => m.ProposalCards));
const InstructionPart = fastLazy(() => import("./instruction-part").then((m) => m.InstructionPart));
const AskOrganizer = fastLazy(() => import("./ask-organize").then((m) => m.AskOrganizer));
const AskSchedulePopover = fastLazy(() => import("./ask-schedule-popover").then((m) => m.AskSchedulePopover));

/** Server prose as a reader reads it: codes and dates in words, amounts with their currency. */
/** Format dates, currency and record spacing without rewriting the answer's claims. */
export const prose = (s: string) =>
  proseMoney(readable(s)).replace(/\b(PO|SO)(?=\d{3,}\b)/g, "$1 ");

/**
 * Server text that leaks an internal name ("purchaseOrder.renumbered to@portal.app", a bare
 * "PurchaseOrder", "Link key not served") says nothing to a reader: such a line is left out.
 */
export const internalWords = (s: string) =>
  /@[a-z]+\.app\b|\b[a-z]+[A-Z][A-Za-z]*\.[a-z]|^\s*[A-Z][a-z]+[A-Z][A-Za-z]+\.?\s*$|\bLink key not served\b|\b(?:PurchaseOrder|SalesOrder|AssemblyOrder)\b/.test(s);

export type TurnPhase = "thinking" | "streaming" | "done" | "error";

/** The one click a withheld saved answer offers: the same question, read with the access you have now. */
export const ASK_AGAIN = "Ask it again";

export interface Turn {
  id: string;
  question: string;
  phase: TurnPhase;
  understanding?: Understanding;
  status?: string;
  /** Every plain-words progress step so far ("Finding PO 90412", "Reading Business Central receipts"). */
  steps?: string[];
  /** When the run started, by this browser's clock (``thread.runStart``): the server's run clock
   * once its stream answers, until then the moment it was sent; none on a reopened run until
   * the reattached stream says. The timer counts from it and never goes back. */
  startedMs?: number;
  /** The answer's first line, sent once the answer gate accepted it (before the full answer). */
  verdict?: string;
  /** Validated charts streamed early before the final answer payload arrives. */
  charts?: Answer["charts"];
  /** The files kept so far while the answer still works (each `documents` event: all of
   * them, each at its latest version): a page shows in the side panel as it lands. */
  liveDocuments?: Answer["documents"];
  sourcesFound?: number;
  streamed: string;
  answer?: Answer;
  error?: string;
  /** Set when the error is a server state (busy, ask switched off): shown as a banner. */
  notice?: NoticeKind;
  /** The person stopped this run (Stop, or a follow-up sent over it): a plain notice, the
   * steps done so far kept in view, never an error. */
  stopped?: boolean;
  /** Optional custom label for the inline retry/resend action button on an errored turn. */
  retryLabel?: string;
  /** A reopened answer whose query results were read again under the reader's access now: the quiet note. */
  rechecked?: string;
  /** The request this turn was sent with, so Retry resends it whole. */
  request?: TurnRequest;
  /** The answer streams whole (the simple Ask): shown as the answer and its Sources line alone. */
  simple?: boolean;
  /** Genie Space label if the question was asked inside a scoped department space. */
  spaceLabel?: string;
  /** The questions the session asked the person while it worked (plx.ask_person), latest state each. */
  asks?: AskPersonEvent[];
}

/** What the person picked to disambiguate: an object id plus its label. */
export interface Pick {
  object_id: string;
  type: string;
  label: string;
}

function refHref(r: ObjectRef): string {
  return safeHref(r.open_url) ?? objectHref(r.type, r.object_id);
}

/** The answer's records as a line of links: "PO 106093 · Viva Distribution (Canada) Ltd". */
function SubjectsLine({ refs, timeFrame, className }: { refs: ObjectRef[]; timeFrame?: string | null; className?: string }) {
  const [all, setAll] = useState(false);
  if (refs.length === 0 && !timeFrame) return null;
  const shown = all ? refs : refs.slice(0, 4);
  return (
    <div className={cn("flex flex-wrap items-center gap-x-1 gap-y-1 text-[13px]", className)} data-testid="understanding">
      {shown.map((r) => (
        <Link key={r.object_id} href={refHref(r)} className="inline-flex h-7 max-w-full items-center gap-2 rounded-lg px-1.5 hover:bg-hover" data-testid="entity-link">
          <span className="truncate">{recordLabel(r.type, r.label)}</span>
        </Link>
      ))}
      {refs.length > 4 && (
        <button type="button" onClick={() => setAll((v) => !v)} className="inline-flex h-7 items-center rounded-lg px-1.5 text-muted hover:bg-hover hover:text-fg cursor-pointer" aria-expanded={all}>
          {all ? "Fewer" : `${refs.length - 4} more`}
        </button>
      )}
      {timeFrame && <span className="px-1.5 text-muted">{timeFrame}</span>}
    </div>
  );
}

/** A choice's label as a reader reads it: "PO PO100109" once, ISO dates as dates, "po number" as "PO". */
export function choiceLabel(c: Pick): string {
  return readable(recordLabel(c.type, c.label))
    .replace(/\bfm po number\b/gi, "Portal PO")
    .replace(/\bpo number\b/gi, "PO")
    .replace(/\bPO (?=PO\d)/g, "");
}

/** Choices shown before "Show all". */
const CHOICES = 6;

function DidYouMean({ text, choices, onPick }: { text?: string; choices: Pick[]; onPick?: (p: Pick) => void }) {
  if (choices.length === 0) return null;
  const ids = choices.map((c) => c.object_id);
  const last = lastPick(ids);
  const ordered = last ? [...choices].sort((a, b) => Number(b.object_id === last) - Number(a.object_id === last)) : choices;
  return (
    <section data-testid="did-you-mean">
      <SectionTitle>Which one{text ? <> is “{text}”</> : null}?</SectionTitle>
      <ul className="min-w-0">
        <ShowAll items={ordered} first={CHOICES} as="li">{(c) => (
          <li key={c.object_id}>
            <button
              type="button"
              onClick={() => {
                rememberPick(ids, c.object_id);
                onPick?.(c);
              }}
              disabled={!onPick}
              data-last-pick={c.object_id === last ? "true" : undefined}
              className="group flex min-h-9 w-full items-center gap-3 rounded-lg px-2 py-1 text-left text-[13px] hover:bg-hover disabled:cursor-default disabled:opacity-60 cursor-pointer"
            >
              <span className="min-w-0 flex-1">
                <span className="font-medium">{choiceLabel(c)}</span>
                <span className="text-muted"> · {typeLabel(c.type)}</span>
                {c.object_id === last && <span className="text-muted"> (last picked)</span>}
              </span>
              <ArrowRight className="size-3.5 shrink-0 text-faint opacity-0 group-hover:opacity-100" aria-hidden />
            </button>
          </li>
        )}</ShowAll>
      </ul>
    </section>
  );
}

function SectionTitle({ children, aside }: { children: React.ReactNode; aside?: React.ReactNode }) {
  return (
    <div className="mb-2.5 flex items-baseline justify-between gap-3">
      <h3 className="text-[12px] leading-4 font-medium text-muted">{children}</h3>
      {aside}
    </div>
  );
}

/** A quiet tactile pill button for the answer's own toolbar (Save, Correct, Wrong). */
export const quietButton =
  "inline-flex h-7 items-center gap-1.5 rounded-lg border border-transparent px-2 py-1 text-[12px] font-medium text-muted transition-all duration-150 hover:border-border hover:bg-surface-2 hover:text-fg active:scale-[0.98] disabled:opacity-50 cursor-pointer [&_svg]:size-[14px]";

function SaveButton({ question, href }: { question: string; href: string }) {
  const saved = useSaved();
  const key = `q:${question}`;
  const on = saved.some((s) => s.key === key);
  return (
    <button
      type="button"
      aria-pressed={on}
      aria-label={on ? "Remove from saved" : "Save this question"}
      title={on ? "Saved" : "Save"}
      onClick={() => toggleSaved({ key, kind: "question", label: question, href })}
      className={cn(quietButton, on && "text-fg")}
    >
      <Bookmark className={cn(on && "fill-current")} strokeWidth={2} aria-hidden />
      <span className="max-sm:hidden">{on ? "Saved" : "Save"}</span>
    </button>
  );
}

/** Seconds the run has been going, from its own start (``Turn.startedMs``), ticking each
 * second and at once when the tab is shown again; null while the start is not known yet (a
 * reopened run before its stream answers), never a count from this view's mount. */
function useRunElapsed(startedMs: number | undefined): number | null {
  const [now, setNow] = useState(() => Date.now());
  useEffect(() => {
    if (startedMs === undefined) return;
    const tick = () => setNow(Date.now());
    tick();
    const id = setInterval(tick, 1000);
    const shown = () => {
      if (document.visibilityState === "visible") tick();
    };
    document.addEventListener("visibilitychange", shown);
    return () => {
      clearInterval(id);
      document.removeEventListener("visibilitychange", shown);
    };
  }, [startedMs]);
  if (startedMs === undefined) return null;
  return Math.max(0, Math.floor((now - startedMs) / 1000));
}

const SEARCHED = ["BC", "Portal", "Email", "File"];

/** Done steps shown before the earlier ones fold behind "N earlier steps" (display only: one
 * click shows every one). */
const RECENT_STEPS = 6;

/** Live progress trace while an answer runs: crisp spinner icon, elapsed timer, and collapsible step list (zero colored dots). */
function Progress({ turn }: { turn: Turn }) {
  const elapsed = useRunElapsed(turn.startedMs);
  const [showEarlier, setShowEarlier] = useState(false);
  const found = turn.sourcesFound ? plural(turn.sourcesFound, "source") : null;
  const steps = progressSteps(turn);
  const current = steps[steps.length - 1];
  const priorSteps = steps.slice(0, -1);
  const earlier = showEarlier ? 0 : Math.max(0, priorSteps.length - RECENT_STEPS);
  const shownPrior = priorSteps.slice(earlier);
  // a simple Ask turn keeps its words in the answer's place as a draft (``SimpleAnswer``):
  // they are not moved into the steps here
  const thinkingPreview = turn.phase === "thinking" && !isSimple(turn) ? (turn.streamed || "").trim() : "";
  const hasDetails = priorSteps.length > 0 || Boolean(thinkingPreview);

  if (!hasDetails) {
    return (
      <div
        role="status"
        aria-live="polite"
        data-testid="progress"
        className="rounded-xl border border-border bg-surface/75 transition-all duration-150"
      >
        <div
          data-testid="progress-summary"
          data-pending=""
          className="flex items-center gap-2.5 px-3.5 py-2.5 text-[12.5px] select-none"
        >
          <Loader2 className="size-3.5 shrink-0 animate-spin text-accent" strokeWidth={2} aria-hidden />
          <span className="min-w-0 flex-1 truncate font-medium text-fg">{current.label}</span>
          {current.tiles && (
            <span className="flex shrink-0 gap-1" aria-hidden>
              {SEARCHED.map((x) => (
                <SystemCode key={x} system={x} size={14} />
              ))}
            </span>
          )}
          {found && current.label !== "Writing" && (
            <span className="shrink-0 text-[11.5px] text-muted tabular-nums">{found}</span>
          )}
          {elapsed !== null && (
            <span className="shrink-0 font-mono text-[11.5px] tabular-nums text-faint" data-testid="progress-elapsed">
              {elapsed}s
            </span>
          )}
        </div>
      </div>
    );
  }

  return (
    <div
      role="status"
      aria-live="polite"
      data-testid="progress"
      className="rounded-xl border border-border bg-surface/75 transition-all duration-150"
    >
      <details open className="group">
        <summary
          data-testid="progress-summary"
          className="flex cursor-pointer list-none items-center gap-2.5 rounded-xl px-3.5 py-2.5 text-[12.5px] select-none transition-colors duration-150 hover:bg-hover/60 [&::-webkit-details-marker]:hidden"
        >
          <Loader2 className="size-3.5 shrink-0 animate-spin text-accent" strokeWidth={2} aria-hidden />
          <span className="min-w-0 flex-1 truncate font-medium text-fg">{current.label}</span>
          {found && current.label !== "Writing" && (
            <span className="shrink-0 text-[11.5px] text-muted tabular-nums">{found}</span>
          )}
          {steps.length > 1 && (
            <span className="shrink-0 rounded-md border border-border bg-surface-2 px-1.5 py-0.5 text-[11px] font-medium text-muted tabular-nums">
              {plural(steps.length, "step")}
            </span>
          )}
          {elapsed !== null && (
            <span className="shrink-0 font-mono text-[11.5px] tabular-nums text-faint" data-testid="progress-elapsed">
              {elapsed}s
            </span>
          )}
          <ChevronRight
            className="size-3.5 shrink-0 text-faint transition-transform duration-150 group-open:rotate-90"
            strokeWidth={2}
            aria-hidden
          />
        </summary>
        <div className="space-y-2 border-t border-border/60 px-3.5 py-2.5">
          {earlier > 0 && (
            <button
              type="button"
              onClick={() => setShowEarlier(true)}
              data-testid="progress-earlier"
              className="text-[12px] font-medium text-muted hover:text-fg cursor-pointer"
            >
              {plural(earlier, "earlier step")}
            </button>
          )}
          {shownPrior.length > 0 && (
            <ol className="space-y-1.5 border-l border-border pl-3 text-[12.5px] leading-5" data-pending="" data-testid="progress-steps">
              {shownPrior.map((s, i) => (
                <li key={earlier + i} className="flex items-center gap-2.5 text-muted">
                  <Check className="size-3.5 shrink-0 text-ok" strokeWidth={2.2} aria-hidden />
                  <span className="min-w-0 line-clamp-2">{s.label}</span>
                  {s.tiles && (
                    <span className="flex shrink-0 gap-1" aria-hidden>
                      {SEARCHED.map((x) => (
                        <SystemCode key={x} system={x} size={14} />
                      ))}
                    </span>
                  )}
                  <span className="sr-only">(done)</span>
                </li>
              ))}
            </ol>
          )}
          {thinkingPreview && (
            <p className="line-clamp-3 whitespace-pre-wrap text-[12px] leading-5 text-muted">
              {thinkingPreview}
            </p>
          )}
        </div>
      </details>
    </div>
  );
}

/** Quiet collapsible thinking disclosure shown above a completed answer: calm muted summary line (e.g. "Checked 6 sources · 18s"), expandable for full steps, tables, measures, and SQL. */
function ThoughtProcess({ turn }: { turn: Turn }) {
  const a = turn.answer;
  // a run the person stopped keeps the steps it had done in view (12-09 walk: they vanished)
  const stopped = !a && turn.phase === "error" && !!turn.stopped;
  if (!stopped && (!a || a.clarify || a.assistant_unavailable)) return null;

  const rawSteps = (turn.steps ?? [])
    .filter((t) => t !== "Reading your question" && t !== "Writing the answer")
    .map((t) => scrubProgressUuids(readable(t).replace(/…$/, "")));

  const tableSet = new Set<string>();
  const derivedSteps: string[] = [];
  for (const t of a?.cited ?? []) {
    const views = (t.work?.views ?? []).length > 0 ? t.work!.views : (t.profile?.views ?? []);
    if (views.length > 0) {
      for (const v of views) tableSet.add(colLabel(v));
    } else if (t.about) {
      tableSet.add(t.about);
    }
    if (rawSteps.length === 0 && t.about) {
      derivedSteps.push(t.records > 0 ? `Read ${t.about} (${plural(t.records, "row")})` : `Read ${t.about}`);
    }
  }
  const objectLabels = [
    ...new Set(
      (a?.subjects ?? []).map((s) => recordLabel(s.type, s.label)),
    ),
  ];
  const measures = a?.definitions ?? [];
  const stepLines = rawSteps.length > 0 ? rawSteps : derivedSteps;
  const tables = [...tableSet];
  // the sources as the answer's source list counts them (one per thread, one per set of like records)
  const evidenceCount = orderSources(a?.evidence ?? []).length;

  if (stepLines.length === 0 && tables.length === 0 && objectLabels.length === 0 && measures.length === 0 && evidenceCount === 0) {
    return null;
  }

  const sourceTotal = evidenceCount > 0 ? evidenceCount : tables.length + objectLabels.length;
  const leadText = stopped
    ? `${plural(stepLines.length, "step")} before you stopped`
    : sourceTotal > 0
      ? `Checked ${plural(sourceTotal, "source")}`
      : stepLines.length > 0
        ? `Reviewed ${plural(stepLines.length, "step")}`
        : `Used ${plural(measures.length, "measure")}`;
  const seconds = a?.latency_ms && a.latency_ms >= 1000 ? `${Math.round(a.latency_ms / 1000)}s` : null;
  const summaryLine = [leadText, seconds].filter(Boolean).join(" · ");

  return (
    <details
      open={stopped || undefined}
      className="group rounded-xl border border-transparent transition-colors open:border-border/70 open:bg-surface/35 open:px-3.5 open:pt-1.5 open:pb-3.5"
      data-testid="thought-process"
    >
      <summary
        data-testid="thought-process-summary"
        className="-ml-1 inline-flex h-7 max-w-full cursor-pointer list-none items-center gap-1.5 rounded-md px-1 text-[12.5px] text-muted select-none transition-colors hover:text-fg [&::-webkit-details-marker]:hidden"
      >
        <span className="min-w-0 truncate tabular-nums">{summaryLine}</span>
        <ChevronRight
          className="size-3.5 shrink-0 text-faint transition-transform duration-150 group-open:rotate-90"
          strokeWidth={1.9}
          aria-hidden
        />
      </summary>
      <div className="thought-body mt-2 space-y-3.5 text-[12.5px]">
        {stepLines.length > 0 && (
          <ol className="space-y-1.5 border-l border-border pl-3 leading-5" data-testid="thought-process-steps">
            {stepLines.map((line, i) => (
              <li key={i} className="flex items-start gap-2 text-muted">
                {/* the step a stopped run was on when it was stopped did not finish: never ticked */}
                {stopped && i === stepLines.length - 1 ? (
                  <Square className="mt-0.5 size-3.5 shrink-0 text-faint" strokeWidth={2.2} role="img" aria-label="Stopped here" />
                ) : (
                  <Check className="mt-0.5 size-3.5 shrink-0 text-ok" strokeWidth={2.2} aria-hidden />
                )}
                <span className="min-w-0 text-fg">{line}</span>
              </li>
            ))}
          </ol>
        )}
        {(tables.length > 0 || objectLabels.length > 0) && (
          <div className="space-y-1.5" data-testid="thought-process-sources">
            <p className="proof-label">Sources consulted</p>
            <div className="flex flex-wrap gap-1.5">
              {tables.map((name) => (
                <span
                  key={`tbl-${name}`}
                  className="inline-flex items-center rounded-md bg-surface-2/80 px-2 py-0.5 text-[12px] text-fg"
                >
                  {name}
                </span>
              ))}
              {objectLabels.map((label) => (
                <span
                  key={`obj-${label}`}
                  className="inline-flex items-center rounded-md bg-surface-2/80 px-2 py-0.5 text-[12px] text-fg"
                >
                  {label}
                </span>
              ))}
            </div>
          </div>
        )}
        {measures.length > 0 && (
          <div className="space-y-1.5" data-testid="thought-process-measures">
            <p className="proof-label">Agreed measures used</p>
            <ul className="space-y-1">
              {measures.map((m) => (
                <li key={m.id} className="flex flex-wrap items-baseline gap-x-2 text-[12px]">
                  <span className="font-medium text-fg">{m.name}</span>
                  {m.owner && <span className="text-faint">({m.owner})</span>}
                  <span className="text-muted">{m.definition}</span>
                </li>
              ))}
            </ul>
          </div>
        )}
      </div>
    </details>
  );
}

/** The answer's own couldn't-confirm line ("…I couldn't confirm: …", any case, bulleted or bold). */
const MISSING_LINE = /^\s*(?:[-*•]\s+)?(?:\*\*)?What I couldn['’]t confirm\b(?:\*\*)?:?(?:\*\*)?\s*/i;

/**
 * The text without its couldn't-confirm line, and that line's words (null when
 * absent, or when it only points at the list below).
 */
export function missingLine(text: string): { text: string; missing: string | null } {
  let missing: string | null = null;
  const kept = text.split("\n").filter((line) => {
    if (!MISSING_LINE.test(line)) return true;
    const said = line.replace(MISSING_LINE, "").replace(/\*\*/g, "").trim();
    if (!missing && said && !/^from a source you can open is listed below/i.test(said)) missing = said.replace(/^./, (c) => c.toUpperCase());
    return false;
  });
  return { text: kept.join("\n").trim(), missing };
}

/** The headings the server puts over an answer's uncited part (``operating.general_answer``). */
export const GENERAL_HEADINGS = ["General knowledge (not from PLX records)", "From your attachment (not from PLX records)"] as const;

/**
 * The answer's words cut at the uncited part's heading: the company part (the cited path's
 * own words) and the general part with its heading, which never takes a source chip or a
 * fact line. The first heading wins: anything after it is shown as uncited.
 */
export function splitGeneral(text: string): { company: string; general: { heading: string; text: string } | null } {
  let at = -1;
  let heading = "";
  for (const h of GENERAL_HEADINGS) {
    const i = text.startsWith(`${h}\n`) || text === h ? 0 : text.indexOf(`\n${h}\n`);
    const start = i > 0 ? i + 1 : i;
    if (start >= 0 && (at < 0 || start < at)) {
      at = start;
      heading = h;
    }
  }
  if (at < 0) return { company: text, general: null };
  return { company: text.slice(0, at).trim(), general: { heading, text: text.slice(at + heading.length).trim() } };
}

/** The uncited part, in its own labelled section: plain text, no chips, never a fact line. */
function GeneralPart({ heading, text }: { heading: string; text: string }) {
  if (!text) return null;
  return (
    <section className="space-y-2 border-l border-[color-mix(in_srgb,var(--fg)_15%,transparent)] pl-4" aria-label={heading} data-testid="general-part">
      <h3 className="text-[12px] leading-4 font-medium text-muted">{heading}</h3>
      <RichText blocks={parseMarkdown(text)} map={prose} className="max-w-[68ch] space-y-2 text-[13px] leading-[21px] text-fg" />
    </section>
  );
}

/**
 * The direct answer and what moves out of it: at most two paragraphs lead (18 px); later
 * paragraphs and bullets become fact lines. A "Label: value" dump is never the lead: its
 * pairs become facts and a short lead is composed from the record. A verdict line followed
 * by bullets is the answer's own shape: the verdict leads, never read as a field dump.
 */
export function splitAnswer(text: string, subject?: ObjectRef | null): { lead: Block[]; rest: Block[]; composed: string | null } {
  const shaped = /^[^\n\-*•\d][^\n]*\n\s*[-*•]\s/.test(text.trim());
  const pairs = shaped ? null : fieldPairs(text);
  if (pairs) {
    const who = subject ? recordLabel(subject.type, subject.label) : null;
    const said = pairs.slice(0, 3).map(([k, v]) => `${k.toLowerCase()} ${v}`);
    const composed = `${who ? `${who}: ` : ""}${said.join(", ")}.`;
    return { lead: [], rest: [{ kind: "ul", items: pairs.map(([k, v]) => [{ text: `${k}: ${v}` }]) }], composed };
  }
  const blocks = parseMarkdown(text);
  const leadCount = blocks[0]?.kind === "p" && blocks[1]?.kind === "p" ? 2 : 1;
  return { lead: blocks.slice(0, leadCount), rest: blocks.slice(leadCount), composed: null };
}

// A claim as its words and figures in order. Case, markdown emphasis, quotes, sentence
// punctuation (: ; , ! ? and a full stop) and the commas of thousands never count; every
// word, figure, sign, comparator, bracket and currency symbol does, so "PO 123" and "PO 124",
// "12 days late" and "quantity 12", "-5" and "+5", "> 5" and "5", "€100" and "100" are
// different claims. An accounting "(1,200)" is "-1200".
const claim = (s: string) =>
  prose(s)
    .toLowerCase()
    .replace(/(\d),(?=\d{3}\b)/g, "$1")
    .replace(/\b(po|so)\s+(?=\d)/g, "$1")
    .replace(/\((\d[\d.]*)\)/g, "-$1")
    .replace(/[*_`"'\u2018\u2019\u201c\u201d]/g, "")
    .replace(/\.(?!\d)|[:;,!?]/g, " ")
    .split(/\s+/)
    .filter(Boolean)
    .join(" ");

/**
 * Which fact a bullet of the answer's cited part states, by index (or null): only a fact
 * whose claim the bullet states exactly (the same words and figures in the same order).
 * Shared figures, shared words or a shared record never lend a fact's evidence to another
 * claim (WEB-027: "PO123 quantity 12" never cites "PO123 is 12 days late", nor "PO124
 * quantity 12"); a bullet that restates a fact in other words carries no chips, and the
 * fact keeps its own line with its own chips: no citation beats a guessed one. Two facts
 * with the same claim lend nothing. A bullet only borrows the evidence chips of the gated
 * fact it restates; it never adds one, and the uncited part (``splitGeneral``) never comes
 * here.
 */
export function bulletFact(item: string, facts: Fact[], used: Set<number>): number | null {
  const said = claim(item);
  if (!said) return null;
  const same = facts.flatMap((f, i) => (claim(f.text) === said ? [i] : []));
  if (same.length !== 1 || used.has(same[0])) return null;
  return same[0];
}

/** Blocks after the lead, one fact line each; a bullet that restates a fact carries its chips. */
function restLines(rest: Block[], facts: Fact[], record: (s: Source) => string | null): { lines: React.ReactNode[]; used: Set<number> } {
  const used = new Set<number>();
  const lines = rest.flatMap((b, i) =>
    b.kind === "p"
      ? [<Inlines key={`p${i}`} xs={b.inlines} map={prose} />]
      : b.kind === "code"
        ? [
            <pre
              key={`c${i}`}
              className="overflow-x-auto rounded-lg border border-border/70 bg-surface/50 p-2.5 font-mono text-[12px] leading-[1.5] whitespace-pre"
            >
              <code>{b.code}</code>
            </pre>,
          ]
        : b.items.map((it, j) => {
          const k = bulletFact(it.map((x) => x.text).join(""), facts, used);
          if (k !== null) used.add(k);
          const f = k !== null ? facts[k] : null;
          return (
            <span key={`l${i}-${j}`} data-testid="answer-bullet">
              <Inlines xs={it} map={prose} />
              {f && unconfirmed(f) && <span className="text-muted"> (not confirmed)</span>}
              {f && (
                <>
                  {" "}
                  <SourceChips sources={f.sources} record={record} />
                </>
              )}
            </span>
          );
        }),
  );
  return { lines, used };
}

/** One late-order fact: "PO100095: 114 days late. An open purchase order needed by 14 Jul 2026 has no supplier confirmation." */
const LATE_FACT = /^(?:PO\s*)?(\d[\w-]*):\s*(\d+) days? late\.\s*An open purchase order needed by (.+?)( has no supplier confirmation)?\.?$/i;

export function lateRows(facts: Fact[]): { po: string; days: number; due: string; unconfirmed: boolean; fact: Fact }[] | null {
  if (facts.length < 3) return null;
  const rows = facts.map((f) => {
    const m = LATE_FACT.exec(readable(f.text).trim());
    return m ? { po: `PO ${m[1]}`, days: Number(m[2]), due: m[3], unconfirmed: !!m[4], fact: f } : null;
  });
  return rows.every(Boolean) ? (rows as NonNullable<(typeof rows)[number]>[]) : null;
}

function LateLedger({ rows }: { rows: NonNullable<ReturnType<typeof lateRows>> }) {
  const allUnconfirmed = rows.every((r) => r.unconfirmed);
  return (
    <div className="space-y-3" data-testid="fact-list">
      <div className="-mx-1 overflow-x-auto px-1">
        <table className="w-full text-[13px]" aria-label="Late purchase orders">
          <thead>
            <tr className="h-8 border-b border-border text-left text-[12px] text-muted">
              <th scope="col" className="pr-3 font-normal">PO</th>
              <th scope="col" className="px-3 font-normal">Needed by</th>
              <th scope="col" className="px-3 text-right font-normal">Late</th>
              {!allUnconfirmed && <th scope="col" className="px-3 font-normal">Supplier date</th>}
              <th scope="col" className="hidden pl-3 text-right font-normal sm:table-cell">Source</th>
            </tr>
          </thead>
          <tbody>
            {rows.map((r, i) => (
              <tr key={`${r.po}-${i}`} className="h-9 border-b border-border last:border-0">
                <td className="whitespace-nowrap pr-3 font-medium">{r.po}</td>
                <td className="whitespace-nowrap px-3 tabular-nums">{r.due}</td>
                <td className="whitespace-nowrap px-3 text-right tabular-nums">
                  <span className={cn("inline-flex items-center gap-1.5", lateFigure(r.days))}>
                    {r.days}d
                  </span>
                </td>
                {!allUnconfirmed && <td className="px-3 text-muted">{r.unconfirmed ? "None" : "On record"}</td>}
                <td className="hidden pl-3 text-right sm:table-cell">
                  <SourceChips sources={r.fact.sources} max={1} />
                </td>
              </tr>
            ))}
          </tbody>
        </table>
      </div>
      {allUnconfirmed && (
        <p className="flex items-center gap-2 text-[12px] leading-4 text-muted">
          <OpenRing size={12} tone="neutral" />
          None of these has a supplier date on record.
        </p>
      )}
    </div>
  );
}

/** Citation numbers for an answer's sources, in the order a reader meets them. */
function citationsOf(a: Answer | undefined, facts: Fact[], used: Set<number>): { numbers: ReadonlyMap<string, number>; cited: Source[]; owners: ReadonlyMap<string, string> } {
  const numbers = new Map<string, number>();
  const cited: Source[] = [];
  const owners = new Map<string, string>();
  if (!a) return { numbers, cited, owners };
  const add = (src: Source | null | undefined, owner?: string | null) => {
    if (!src?.handle || numbers.has(src.handle)) return;
    numbers.set(src.handle, numbers.size + 1);
    cited.push(src);
    if (owner) owners.set(src.handle, owner);
  };
  const order = [...used, ...facts.map((_, i) => i).filter((i) => !used.has(i))];
  for (const i of order) {
    // a fact about one order ("106001: 134 days late") names the record its sources are of
    const m = LATE_FACT.exec(readable(facts[i]?.text ?? "").trim());
    for (const src of facts[i]?.sources ?? []) add(src, m ? `PO ${m[1]}` : null);
  }
  for (const c of (a.conflicts ?? []).filter(isRealConflict)) for (const v of c.values) add(v.source);
  // one owner for every source says nothing: the rail then names each by what it is
  if (new Set(owners.values()).size < 2) owners.clear();
  return { numbers, cited, owners };
}

/** One numbered source in the rail: its number, its system's tile, the record it is of and what it is; it opens the evidence. */
function SourceRow({ source, n, owner }: { source: Source; n: number; owner?: string }) {
  const [open, setOpen] = useState(false);
  const name = sourceName(source);
  const sys = SYSTEM_LABEL[source.system as keyof typeof SYSTEM_LABEL] ?? source.system;
  const message = source.system === "Email" || source.system === "Teams";
  const what = message && source.label && !/^(?:email|teams)? ?message$/i.test(source.label.trim())
    ? source.label.replace(/^(?:email|teams|message)\s+/i, "").replace(/^from\s+/i, "")
    : name.includes(" · ")
      ? name.split(" · ").slice(1).join(" · ")
      : name;
  const read = source.as_of && !message ? `read ${formatDate(source.as_of, { short: true })}` : null;
  return (
    <>
      <button
        type="button"
        onClick={() => setOpen(true)}
        className="group grid h-8 w-full grid-cols-[14px_64px_minmax(0,1fr)] items-center gap-x-2 rounded-[3px] px-2 text-left text-[13px] hover:bg-hover cursor-pointer"
        aria-label={`Source ${n}: ${sys}, ${owner ? `${owner}, ` : ""}${name}`}
        title={[sys, owner, what, read].filter(Boolean).join(" · ")}
        data-testid="answer-source"
      >
        <span className="text-right text-[11px] num text-muted">{n}</span>
        <SystemCode system={source.system} size={18} />
        <span className="min-w-0 truncate">
          {owner ? (
            <>
              <span className="font-medium">{owner}</span> <span className="text-muted">{what}</span>
            </>
          ) : (
            <>
              {what} <span className="text-muted">{read ?? ""}</span>
            </>
          )}
        </span>
      </button>
      {open && <EvidenceDrawer source={source} open={open} onOpenChange={setOpen} />}
    </>
  );
}

/** The answer's sources, numbered as the marks on its claims; each opens its evidence. */
function SourcesList({ sources, owners }: { sources: Source[]; owners: ReadonlyMap<string, string> }) {
  const [all, setAll] = useState(false);
  if (sources.length === 0) return null;
  const shown = all ? sources : sources.slice(0, 9);
  return (
    <section aria-label="Sources" data-testid="answer-sources">
      <SectionTitle
        aside={
          sources.length > shown.length && (
            <button type="button" onClick={() => setAll(true)} className="text-[12px] font-medium text-muted hover:text-fg cursor-pointer">
              All {sources.length}
            </button>
          )
        }
      >
        Sources
      </SectionTitle>
      <ol className="min-w-0">
        {shown.map((src, i) => (
          <li key={src.handle} className="min-w-0">
            <SourceRow source={src} n={i + 1} owner={src.handle ? owners.get(src.handle) : undefined} />
          </li>
        ))}
      </ol>
    </section>
  );
}

/** The records the answer is about, as the rail lists them. */
function RecordsList({ refs }: { refs: ObjectRef[] }) {
  if (refs.length === 0) return null;
  return (
    <section aria-label="Records">
      <SectionTitle>Records</SectionTitle>
      <ul className="min-w-0">
        <ShowAll items={refs} first={5} as="li">{(r) => (
          <li key={r.object_id}>
            <Link href={refHref(r)} className="group flex h-8 items-center gap-2.5 rounded-lg px-2 text-[13px] hover:bg-hover">
              <span className="min-w-0 flex-1 truncate">{recordLabel(r.type, r.label)}</span>
              <ArrowUpRight className="size-3.5 shrink-0 text-faint group-hover:text-fg" aria-hidden />
            </Link>
          </li>
        )}</ShowAll>
      </ul>
    </section>
  );
}

/** Questions to ask next; each asks itself. */
function FollowUps({ items, onAsk }: { items: string[]; onAsk?: (q: string) => void }) {
  if (items.length === 0) return null;
  return (
    <section aria-label="Ask next" data-testid="follow-ups">
      <SectionTitle>Ask next</SectionTitle>
      <ul className="min-w-0">
        {items.map((q) => (
          <li key={q}>
            <button
              type="button"
              onClick={() => onAsk?.(q)}
              disabled={!onAsk}
              className="group flex min-h-8 w-full items-center gap-2.5 rounded-lg px-2 py-1 text-left text-[13px] hover:bg-hover disabled:cursor-default disabled:text-muted disabled:hover:bg-transparent cursor-pointer"
            >
              <CornerDownRight className="size-3.5 shrink-0 text-faint" strokeWidth={2} aria-hidden />
              <span className="min-w-0 flex-1">{q}</span>
            </button>
          </li>
        ))}
      </ul>
    </section>
  );
}

/** One line of confidence: answered from N records, partly answered and why, not on record. Words in ink; the glyph carries the state. */
function Confidence({ a, systems }: { a: Answer; systems: string[] }) {
  const records = new Set((a.facts ?? []).flatMap((f) => f.sources.map((s) => s.handle))).size;
  const line = "flex items-center gap-2 text-[12px] leading-4";
  if (a.assistant_unavailable)
    return (
      <p className={cn(line, "text-fg")} data-testid="outcome-badge">
        <StatusGlyph status="risk" size={13} />
        Assistant unavailable. The facts below come straight from the records.
      </p>
    );
  if (a.outcome === "partial" && (a.did_you_mean ?? []).length > 0 && (a.facts ?? []).length === 0)
    return (
      <p className={cn(line, "text-muted")} data-testid="outcome-badge">
        Pick one to get the answer
      </p>
    );
  if (a.outcome === "partial") {
    const stale = (a.not_found ?? []).find((n) => /^(?:stale source|source stale)$/i.test(n.where_it_would_live.trim()));
    const realConflicts = (a.conflicts ?? []).filter(isRealConflict);
    const why = realConflicts[0]
      ? `the systems disagree on ${conflictField(realConflicts[0])}`
      : (a.not_found ?? []).some((n) => /conflicting sources/i.test(n.where_it_would_live))
        ? "the sources disagree"
        : stale
          ? missingText(stale).replace(/\.$/, "") // "Portal data is out of date": the system keeps its capital
          : (a.not_found ?? []).find((n) => !internalWords(n.what))
          ? `${missingText((a.not_found ?? []).find((n) => !internalWords(n.what))!).replace(/[.:].*$/, "").replace(/^./, (c) => c.toLowerCase())} isn't on record`
          : null;
    return (
      <p className={cn(line, "text-fg")} data-testid="outcome-badge">
        <StatusGlyph status="risk" size={13} />
        <span className="min-w-0">Partly answered{why ? `: ${why}` : ""}</span>
      </p>
    );
  }
  if (a.outcome === "not_found" || a.outcome === "abstained")
    return (
      <p className={cn(line, "text-muted")} data-testid="outcome-badge">
        <StatusGlyph status="neutral" size={13} />
        Not on record{(a.not_found ?? [])[0] ? `: ${readable(a.not_found![0].where_it_would_live)}` : ""}
      </p>
    );
  if (a.outcome === "refused")
    return (
      <p className={cn(line, "text-muted")} data-testid="outcome-badge">
        Can&apos;t answer this
      </p>
    );
  if (records === 0) return null;
  return (
    <p className={cn(line, "text-muted")} data-testid="confidence">
      {systems.length > 0 && (
        <span className="flex gap-1" aria-hidden>
          {systems.slice(0, 4).map((x) => (
            <SystemCode key={x} system={x} size={16} />
          ))}
        </span>
      )}
      From {plural(records, "record")}
    </p>
  );
}

/** "Who to ask": from the trail's next step, else where the first missing item would live. */
function whoToAsk(a: Answer): string | null {
  const next = trailNextAction(a.trail);
  if (next) return readable(next.text);
  const nf = (a.not_found ?? [])[0];
  if (nf && /\bask\b/i.test(nf.where_it_would_live)) {
    const m = /\bask ([^.;]+)/i.exec(readable(nf.where_it_would_live));
    if (m) return `Ask ${m[1].trim()}, about ${readable(nf.what).replace(/^./, (c) => c.toLowerCase())}.`;
  }
  return null;
}

/** Words of a read that failed, as an answer or its not-found list says them. */
const READ_FAILED = /could(?:n['\u2019]t| not) be read|\b(?:execution|lookup|read|search|query) failed\b|\btimed out\b/i;

type CardProps = {
  turn: Turn;
  onPick?: (p: Pick) => void;
  onRetry?: () => void;
  onAsk?: (q: string) => void;
  onInstruct?: (q: string, extra: InstructAsk) => void;
  onClarify?: (words: string, reply: ClarifyReply) => void;
  onDeeper?: () => void;
  onOpenArtifact?: (artifact: CanvasArtifact) => void;
  activeArtifactId?: string | null;
  noteRecord?: string;
  showNote?: boolean;
  hideClarify?: boolean;
  priorEvidence?: Answer["evidence"];
  priorRecords?: ReadonlySet<string>;
};

/** The files a run kept before it ended unanswered (stopped, cut off): their cards, each
 * opening in the side panel as a finished answer's do (12-15: kept but never shown). */
function EndedFiles({ turn, onOpenArtifact }: { turn: Turn; onOpenArtifact?: (artifact: CanvasArtifact) => void }) {
  const docs = (turn.liveDocuments ?? []).filter((d) => !!d.download_url);
  if (turn.phase !== "error" || turn.answer || docs.length === 0 || !onOpenArtifact) return null;
  return (
    <div className="mt-3" data-testid="ended-files">
      <MadeCards answer={{ documents: docs } as unknown as Answer}
        onOpen={(v) => { if (v.k === "file" && docs[v.i]) onOpenArtifact(fileArtifact(docs[v.i], turn.question)); }} />
    </div>
  );
}

/** The simple Ask's turn shows the answer and its Sources line alone; every other turn the full card. */
export function AnswerCard(props: CardProps) {
  const { turn, onRetry, onDeeper, onOpenArtifact, activeArtifactId, noteRecord, showNote, hideClarify } = props;
  if (!isSimple(turn)) return <FullAnswerCard {...props} />;
  const busy = turn.phase === "thinking" || turn.phase === "streaming";
  const canDeeper = turn.phase === "done" && !!onDeeper && !turn.request?.extra?.deep && !turn.answer?.assistant_unavailable;
  // what the run asked the person on the way (the answer keeps it; live, the stream does)
  const asked = turn.answer?.asked?.length ? turn.answer.asked : (turn.asks ?? []);
  return (
    <>
      <AskedPerson asks={asked} />
      <SimpleAnswer
        turnId={turn.id}
        answer={turn.answer}
        streamed={turn.streamed}
        charts={turn.charts}
        question={turn.question}
        spaceLabel={turn.spaceLabel}
        busy={busy}
        thinking={turn.phase === "thinking"}
        status={turn.status}
        // the answer follows the question with nothing between (owner 12-09); a run the person
        // stopped keeps the steps it had done in view
        progress={busy ? <Progress turn={turn} /> : turn.stopped && !turn.answer ? <ThoughtProcess turn={turn} /> : undefined}
        onAsk={props.onAsk}
        onDeeper={canDeeper ? onDeeper : undefined}
        onRetry={turn.notice === "off" ? undefined : onRetry}
        onAskAgain={turn.phase === "done" && props.onAsk && onRetry && turn.notice !== "off" ? onRetry : undefined}
        onOpenArtifact={onOpenArtifact}
        activeArtifactId={activeArtifactId}
        noteRecord={noteRecord}
        showNote={showNote && turn.phase === "done"}
        priorEvidence={props.priorEvidence}
        priorRecords={props.priorRecords}
      />
      {!hideClarify && turn.phase === "done" && turn.answer?.clarify && <div className="mt-3 space-y-2"><p className="text-[15px] font-medium">{turn.answer.clarify.question}</p><ClarifyPart a={turn.answer} onReply={props.onClarify} /></div>}
      {turn.phase === "error" && <ErrorNotice message={turn.error ?? "This answer didn't finish. Try again."} tone={turn.stopped ? "info" : turn.notice ? "notice" : "error"} onRetry={turn.notice === "off" ? undefined : onRetry} retryLabel={turn.retryLabel ?? (turn.notice === "withheld" || turn.stopped ? ASK_AGAIN : undefined)} />}
      <EndedFiles turn={turn} onOpenArtifact={onOpenArtifact} />
    </>
  );
}

function FullAnswerCard({ turn, onPick, onRetry, onAsk, onInstruct, onClarify, hideClarify, onOpenArtifact }: CardProps) {
  const a = turn.answer;
  const busy = turn.phase === "thinking" || turn.phase === "streaming";
  const u = turn.understanding;
  const understood = (u?.entities ?? []).filter((e) => e.resolved && !e.ambiguous).map((e) => e.resolved!);
  const subjects = a ? (a.subjects ?? []) : [];
  const refs = subjects.length ? subjects : understood;
  const ambiguous = (a?.did_you_mean ?? []).length > 0 ? [] : (u?.entities ?? []).filter((e) => e.ambiguous && (e.candidates ?? []).filter((c) => !internalType(c.type)).length > 1);
  const primary = subjects[0] ?? null;
  // before the words stream, the gate-accepted first line stands in for the answer
  const shownText = a
    ? a.direct_answer
    : turn.phase === "thinking"
      ? turn.verdict || ""
      : turn.streamed || turn.verdict || "";
  const { company, general } = splitGeneral(shownText ?? "");
  const { text, missing: missingSaid } = missingLine(company);
  const { lead, rest, composed } = splitAnswer(text, primary);
  // a lead longer than a short paragraph is read, not displayed: set in the body face, not the large serif
  const leadChars = lead.reduce((n, b) => n + (b.kind === "p" ? b.inlines.reduce((m, x) => m + x.text.length, 0) : 0), 0);
  const longLead = leadChars > 320;
  const [fullLead, setFullLead] = useState(false);
  // the answer stopped or failed before it landed: what was shown early (the first line or
  // streamed words) was never confirmed, so it is muted and said as such beside the error
  const unfinished = !a && turn.phase === "error";
  // a source of the answer's one subject is named by it ("PO 106093"), not by its system
  const record = (s: Source): string | null => {
    if (subjects.length !== 1) return null;
    const kind = recordKind(s.handle, s.label);
    return kind && kind === typeLabel(subjects[0].type) && s.system !== "Email" ? recordLabel(subjects[0].type, subjects[0].label) : null;
  };
  const notFound = (a?.not_found ?? []).filter((n) => !internalWords(`${n.what} ${n.where_it_would_live}`));
  const missingCount = notFound.length + (a?.hidden && (a.hidden.count === null || (a.hidden.count ?? 0) > 0) ? 1 : 0);
  const steps = trailStepCount(a?.trail);
  const ask = a ? whoToAsk(a) : null;
  const usedSystems = a ? [...new Set((a.facts ?? []).flatMap((f) => f.sources.map((s) => s.system)))] : [];
  const facts = a?.facts ?? [];
  // a field dump's pairs stay plain lines; the answer's own bullets carry their facts' chips
  const { lines, used } = restLines(rest, composed ? [] : facts, record);
  const otherFacts = facts.filter((_, i) => !used.has(i));
  // one number per cited source, in reading order: the bullets' facts, then the rest, then
  // the systems that disagree; each claim carries its numbers and the list below names them
  const { numbers, cited, owners } = citationsOf(a, facts, used);
  // a list of late orders reads as a ledger when every fact is one late-order line
  const ledger = typeof a?.list_total === "number" && lines.length === 0 ? lateRows(otherFacts) : null;
  // what the answer couldn't confirm, in one line: its own words, else the one or two gaps it
  // lists; three or more are counted beside "Not found" and listed when opened
  const gaps = (a?.not_found ?? []).filter((n) => !internalWords(n.what)).map((n) => missingText(n).replace(/[.:].*$/, "")).filter(Boolean);
  const missing = a ? ((missingSaid && !internalWords(missingSaid) ? missingSaid : null) ?? (gaps.length && gaps.length <= 2 ? gaps.join("; ") : null)) : null;
  // an answer that says a read failed (a lookup that errored, a source that couldn't be read)
  // offers the same question again: the failure may be gone on a second try
  const readFailed =
    !!a &&
    (READ_FAILED.test(a.direct_answer ?? "") || (a.not_found ?? []).some((n) => READ_FAILED.test(`${n.what ?? ""} ${n.where_it_would_live ?? ""}`)));
  const followUps = (a?.follow_ups ?? []).filter((q) => !internalWords(q));
  const proposals = a?.proposals ?? [];
  const hasMdTable =
    !busy &&
    !!a?.direct_answer &&
    splitTables(a.direct_answer).some(
      (b) => b.kind === "table" && b.head.length > 0 && b.rows.length > 0,
    );
  const hasStructured =
    !busy &&
    !!a &&
    !a.clarify &&
    !a.assistant_unavailable &&
    ((a.cited ?? []).some((c) => c.columns.length > 0 && c.rows.length > 0) ||
      (a.charts ?? []).length > 0 ||
      (a.subjects ?? []).length > 0 ||
      (a.facts ?? []).length > 0 ||
      hasMdTable);

  const mainColumn = (
    <div className="min-w-0 space-y-7">
        <div className="space-y-3">
          <SubjectsLine refs={refs} timeFrame={u?.time_frame} className={ledger ? "hidden" : a && refs.length ? "xl:hidden" : undefined} />
          {ambiguous.map((e, i) => (
            <DidYouMean
              key={i}
              text={e.text}
              choices={(e.candidates ?? [])
                .filter((c) => !internalType(c.type))
                .map((c) => ({ object_id: c.object_id, type: c.type, label: c.label }))}
              onPick={onPick}
            />
          ))}

          {a && !a.clarify && <Confidence a={a} systems={usedSystems} />}

          {composed || lead.length > 0 ? (
            <div
              className={cn("break-words", longLead ? "max-w-[68ch] space-y-3 text-[13px] leading-[21px]" : "text-[15px] leading-[24px] tracking-[-0.006em]", unfinished ? "text-muted" : "text-fg")}
              data-testid="direct-answer"
              data-unconfirmed={unfinished || undefined}
            >
              {unfinished && (
                <p className="mb-1 text-[12px] leading-4 font-medium text-muted" data-testid="early-reading">
                  Early reading, not confirmed
                </p>
              )}
              {!a && !turn.streamed && turn.verdict ? (
                <p data-testid="verdict">{prose(turn.verdict)}</p>
              ) : composed ? (
                <p>{composed}</p>
              ) : (
                <RichText blocks={lead} map={prose} className={cn(longLead && !fullLead && turn.phase !== "streaming" && "line-clamp-4")} />
              )}
              {longLead && turn.phase !== "streaming" && (
                <button type="button" onClick={() => setFullLead((v) => !v)} aria-expanded={fullLead} className="mt-1 inline-flex h-7 items-center rounded-md px-2 text-[12px] font-medium text-muted hover:bg-hover hover:text-fg cursor-pointer">
                  {fullLead ? "Show less" : "Show all"}
                </button>
              )}
            </div>
          ) : null}

          {busy ? <Progress turn={turn} /> : turn.phase === "done" || turn.stopped ? <ThoughtProcess turn={turn} /> : null}
        </div>

        {turn.phase === "error" && (
          <ErrorNotice
            message={
              turn.notice ||
              turn.stopped ||
              /^This answer was interrupted\b/i.test(turn.error ?? "") ||
              FINAL_ERRORS.has(turn.error ?? "")
                ? (turn.error ?? "")
                : `This answer didn't finish. ${(turn.error ?? "Try again.").replace(/^Server error\.\s*/, "")}`
            }
            tone={turn.stopped ? "info" : turn.notice || FINAL_ERRORS.has(turn.error ?? "") ? "notice" : "error"}
            onRetry={turn.notice === "off" || FINAL_ERRORS.has(turn.error ?? "") ? undefined : onRetry}
            retryLabel={turn.retryLabel ?? (turn.notice === "withheld" || turn.stopped ? ASK_AGAIN : undefined)}
          />
        )}
        <EndedFiles turn={turn} onOpenArtifact={onOpenArtifact} />
  
        {a && (
          <>
            <DidYouMean
              choices={(a.did_you_mean ?? [])
                .filter((r) => !internalType(r.type))
                .map((r) => ({ object_id: r.object_id, type: r.type, label: r.label }))}
              onPick={onPick}
            />
            {ledger ? (
              <LateLedger rows={ledger} />
            ) : (
              <FactList facts={otherFacts} record={record} extra={lines} max={typeof a.list_total === "number" ? undefined : a.profitability ? 4 : composed ? 8 : 5} />
            )}
            {typeof a.list_total === "number" && a.list_total > (a.facts ?? []).length && (
              <Link href="/?show=late" className="-mt-4 inline-flex h-7 items-center gap-1.5 rounded-md px-2 text-[12px] font-medium text-muted hover:bg-hover hover:text-fg" data-testid="show-all">
                {(a.facts ?? []).length} of {a.list_total} shown. Show all
                <ArrowRight className="size-3.5" aria-hidden />
              </Link>
            )}
            {general && <GeneralPart heading={general.heading} text={general.text} />}
            {missingCount > 0 ? (
              // what wasn't found, said in one line; opened, the line gives way to each item and who to ask
              <details className="group" open={a.outcome === "partial"} data-testid="whats-missing">
                <summary className="flex cursor-pointer list-none items-start gap-3 rounded-lg px-2 py-1.5 text-[13px] leading-5 hover:bg-hover [&::-webkit-details-marker]:hidden">
                  <OpenRing size={14} tone="neutral" className="mt-[3px] group-open:hidden" />
                  <span className="min-w-0 flex-1" data-testid={missing ? "could-not-confirm" : undefined}>
                    <span className="font-medium">{notFound.length ? "Not found" : "Hidden from you"}</span>
                    {missing && (
                      <span className="group-open:hidden">
                        <span className="font-medium">: </span>
                        <span className="text-muted">{prose(missing).replace(/\.?$/, ".")}</span>
                      </span>
                    )}
                    <span className={cn("ml-1.5 tabular-nums text-muted", missing && "hidden group-open:inline")}>{notFound.length || missingCount}</span>
                    <ChevronRight className="ml-1 inline size-3.5 -translate-y-px align-middle text-muted transition-transform group-open:rotate-90" strokeWidth={2.2} aria-hidden />
                  </span>
                </summary>
                <div className="space-y-3 pt-1.5 pb-1">
                  <NotFoundSection items={notFound} bare />
                  <HiddenNotice hidden={a.hidden} />
                </div>
              </details>
            ) : missing ? (
              <p className="flex gap-3 text-[13px] leading-5" data-testid="could-not-confirm">
                <OpenRing size={14} tone="neutral" className="mt-[3px]" />
                <span className="min-w-0">
                  <span className="font-medium">Not found: </span>
                  <span className="text-muted">{prose(missing).replace(/\.?$/, ".")}</span>
                </span>
              </p>
            ) : null}
            {readFailed && onRetry && (
              <p className="flex flex-wrap items-center gap-x-3 gap-y-1 text-[13px] leading-5" data-testid="read-failed-retry">
                <span className="text-muted">Part of this couldn&apos;t be read just now.</span>
                <button
                  type="button"
                  onClick={onRetry}
                  className="inline-flex h-7 cursor-pointer items-center gap-1.5 rounded-md px-2 font-medium text-fg hover:bg-hover"
                >
                  <RotateCw className="size-3.5" strokeWidth={2.2} aria-hidden />
                  Try again
                </button>
              </p>
            )}
            {a.profitability && <ProfitabilityView p={a.profitability} />}
            {(a.conflicts ?? []).map((c, i) => (
              <ConflictCard key={i} conflict={c} />
            ))}
            <AttachmentNotes items={a.attachments ?? []} />
            <AskDrafts drafts={a.drafts ?? []} record={a.subjects?.[0]?.object_id ?? null} />
            {!hideClarify && a.clarify && <ClarifyPart a={a} onReply={onClarify} />}
            {a.instruction && <InstructionPart part={a.instruction} answerId={a.answer_id} onInstruct={onInstruct} />}
            {ask && (
              <section data-testid="who-to-ask">
                <SectionTitle>Next step</SectionTitle>
                <p className="text-[15px] leading-[22px] font-medium tracking-[-0.01em]">{ask}</p>
              </section>
            )}
            {(steps > 0 || proposals.length > 0) && (
              <div className="space-y-0.5">
                {steps > 0 && (
                  <Disclosure label="Evidence" count={steps} testId="how-we-know">
                    <EvidenceTrailCard trail={a.trail} bare showNext={false} />
                  </Disclosure>
                )}
                {proposals.length > 0 && (
                  <Disclosure label="Drafts" count={proposals.length} testId="answer-proposals">
                    <ProposalCards proposals={a.proposals} bare />
                  </Disclosure>
                )}
              </div>
            )}
            <FollowUps items={followUps} onAsk={onAsk} />
          </>
        )}
    </div>
  );

  return (
    <CiteNumbers.Provider value={a ? numbers : null}>
    <article className={cn("grid min-w-0 grid-cols-1 items-start [overflow-wrap:anywhere] gap-x-12 gap-y-8", a && !a.clarify && "xl:grid-cols-[minmax(0,1fr)_248px]")} aria-busy={busy} data-testid="answer-card">
      {hasStructured && a ? (
        <AskDisplaySwitcher
          answer={a}
          title={turn.question || undefined}
          defaultView={turn.request?.extra?.display_format ?? "brief"}
          briefContent={mainColumn}
          hideBriefExportActions
        />
      ) : (
        mainColumn
      )}

      {/* a question asked back read nothing yet: no sources or checks to list */}
      {a && !a.clarify && (
        <aside className="grid min-w-0 content-start gap-x-10 gap-y-7 sm:grid-cols-2 xl:col-start-2 xl:row-span-2 xl:row-start-1 xl:grid-cols-1 xl:self-start" aria-label="Sources and records">
          {refs.length > 0 && (
            <div className="hidden xl:block">
              <RecordsList refs={refs} />
            </div>
          )}
          <SourcesList sources={cited} owners={owners} />
          {(a.evidence ?? []).length > 0 && (
            <section aria-label="Evidence" data-testid="answer-evidence">
              <SectionTitle>Evidence, most relied on first</SectionTitle>
              <EvidenceList items={a.evidence ?? []} />
            </section>
          )}
          <section data-testid="what-checked">
            <SectionTitle>Systems used</SectionTitle>
            <CheckedList freshness={a.freshness} facts={a.facts} />
          </section>
          {refs.length > 0 && <Related records={refs.map((r) => r.object_id)} label={refs.length === 1 ? recordLabel(refs[0].type, refs[0].label) : null} dense />}
        </aside>
      )}

      {a && (
        <footer className="flex min-w-0 flex-wrap content-start items-center gap-1.5 self-start border-t border-border/70 pt-3 xl:col-start-1">
          <div className="order-last w-full min-w-0">
            <FreshnessLabel freshness={a.freshness} used={usedSystems} />
          </div>
          {!a.clarify && <CopyMarkdownButton answer={a} question={turn.question} className={quietButton} />}
          {!a.clarify && <ReadAloudButton answer={a} question={turn.question} className={quietButton} />}
          {!a.clarify && <SaveButton question={turn.question} href={`/ask?c=${encodeURIComponent(a.conversation_id)}`} />}
          {!a.clarify && <PortToChartsButton answer={a} chart={(a.charts ?? [])[0]} question={turn.question} className={quietButton} />}
          {!a.clarify && <PortToSwitchButton answer={a} question={turn.question} className={quietButton} />}
          {!a.clarify && <AskSchedulePopover question={turn.question} spaceLabel={turn.spaceLabel} />}
          {!a.clarify && <AskOrganizer conversationId={a.conversation_id} records={a.subjects ?? []} />}
          {!a.clarify && (
            <>
              <EmailDraftButton
                title={turn.question || "Workbench answer"}
                summary={a.direct_answer || ""}
                charts={(a.charts ?? []) as unknown as Record<string, unknown>[]}
                citations={(a.cited ?? []).filter((t) => t.query).map((t) => ({ label: t.about, sql: t.query, count: t.records ?? t.rows?.length ?? 0 }))}
                format={(a.charts ?? []).length > 0 ? "xlsx" : "docx"}
                className={quietButton}
              />
              <ExcelExportButton
                title={turn.question || "Workbench answer"}
                className={quietButton}
                req={() => ({
                  title: turn.question || "Workbench answer",
                  summary: a.direct_answer || "",
                  tables: (a.cited ?? []).map((t) => ({
                    title: t.about,
                    columns: t.columns,
                    rows: t.rows,
                    sql: t.query ?? null,
                    as_of: t.as_of ?? null,
                    total_rows: t.records,
                    records: t.records,
                    truncated: t.rows.length < t.records,
                  })),
                  charts: a.charts ?? [],
                })}
              />
            </>
          )}
          <Feedback answerId={a.answer_id} facts={(a.facts ?? []).map((f) => f.text)} />
          {primary && (
            <Link
              href={refHref(primary)}
              className="order-first mr-1 inline-flex h-7 items-center gap-1 rounded-lg border border-border bg-surface px-2.5 text-[12px] font-medium text-fg transition-all duration-150 hover:border-border-strong hover:bg-surface-2 active:scale-[0.98]"
              data-testid="subject-link"
            >
              Open {recordLabel(primary.type, primary.label)}
              <ArrowUpRight className="size-3.5" strokeWidth={2.2} aria-hidden />
            </Link>
          )}
        </footer>
      )}
    </article>
    </CiteNumbers.Provider>
  );
}
