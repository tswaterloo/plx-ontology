"use client";

import { ThumbsDown, ThumbsUp } from "@/lib/icons";
import Link from "next/link";
import { useCallback, useEffect, useMemo, useRef, useState } from "react";
import { useFeedbackDialog } from "@/components/feedback-dialog";
import { LoadProblem } from "@/components/ui/notice";
import { Pending } from "@/components/ui/skeleton";
import { Toolbar } from "@/components/ui/toolbar";
import { PageIntro } from "@/components/ui/page-intro";
import { AdminSectionTabs } from "@/components/ops-helpers";
import { useAuth } from "@/components/auth";
import { getFeedback, setFeedbackStatus } from "@/lib/api";
import { cn } from "@/lib/cn";
import { plainError } from "@/lib/errors";
import { formatDateTime, recordLabel, SYSTEM_LABEL, typeLabel } from "@/lib/format";
import { useListKeys } from "@/lib/list-keys";
import type { FeedbackEntry, FeedbackKind, FeedbackList, FeedbackStatus } from "@/lib/types";

const KIND_WORDS: Record<FeedbackKind, string> = {
  answer: "Answer",
  alert: "Alert",
  page: "Page",
  record: "Record",
  list: "List",
  ui: "The app",
  general: "General",
};

const STATUS_WORDS: Record<FeedbackStatus, string> = { new: "New", accepted: "Accepted", fixed: "Fixed", wont_fix: "Won't fix" };
const STATUSES = Object.keys(STATUS_WORDS) as FeedbackStatus[];
const VERDICT_WORDS: Record<string, string> = { useful: "Useful", not_useful: "Not useful", wrong: "Wrong" };

/** One line saying what the feedback is: the rating or verdict, then its subject. */
function headline(e: FeedbackEntry): string {
  if (e.kind === "answer") return e.question || "An answer";
  if (e.kind === "alert") return `${VERDICT_WORDS[e.verdict ?? ""] ?? "Marked"}: ${e.label || e.item_id || "an alert"}`;
  return e.note || KIND_WORDS[e.kind];
}

function Rating({ e }: { e: FeedbackEntry }) {
  if (e.kind === "answer" && e.rating) {
    const Icon = e.rating > 0 ? ThumbsUp : ThumbsDown;
    return <Icon className={cn("size-[15px]", e.rating > 0 ? "text-muted" : "text-fg")} strokeWidth={2} aria-label={e.rating > 0 ? "Thumbs up" : "Thumbs down"} />;
  }
  return <span className="size-[15px]" aria-hidden />;
}

function Row({ e, on, onPick, admin, children }: { e: FeedbackEntry; on: boolean; onPick: () => void; admin: boolean; children?: React.ReactNode }) {
  const sub = [KIND_WORDS[e.kind], e.kind === "answer" || e.kind === "alert" ? e.note : e.page, admin && !e.mine ? e.reader_name : null].filter(Boolean).join(" · ");
  return (
    <li>
      <a
        href={`#${e.id}`}
        data-row-link
        aria-current={on ? "true" : undefined}
        onClick={(ev) => {
          ev.preventDefault();
          onPick();
        }}
        onFocus={onPick}
        className={cn(
          "grid grid-cols-[18px_minmax(0,1fr)_auto] items-start gap-x-2.5 px-4 py-3 outline-none transition-colors duration-150 focus-visible:ring-2 focus-visible:ring-inset focus-visible:ring-ring/50 lg:px-5",
          on ? "bg-row-on" : "hover:bg-hover",
        )}
        data-testid="feedback-row"
      >
        <span className="pt-px">
          <Rating e={e} />
        </span>
        <span className="min-w-0">
          <span className="block truncate text-[13px] leading-[18px] font-medium first-letter:uppercase">{headline(e)}</span>
          <span className="mt-0.5 block truncate text-[12px] leading-4 text-muted">{sub}</span>
        </span>
        <span className="text-right text-[12px] leading-[18px] tabular-nums text-muted">
          <span className="block">{formatDateTime(e.at)}</span>
          <span className={cn("block", e.status === "new" ? "font-medium text-fg" : e.status === "fixed" ? "font-medium text-ok" : "text-faint")}>{STATUS_WORDS[e.status]}</span>
        </span>
      </a>
      {/* a phone has no detail pane: the picked entry opens under its row */}
      {on && children && <div className="border-t border-border/70 bg-bg lg:hidden">{children}</div>}
    </li>
  );
}

/** An app path as words: its query decoded ("/ask?q=where is PO 90412"). */
function readablePath(path: string): string {
  try {
    return decodeURIComponent(path.replace(/\+/g, " "));
  } catch {
    return path;
  }
}

function Field({ label, children }: { label: string; children: React.ReactNode }) {
  return (
    <div>
      <dt className="mb-1 text-[11px] font-medium leading-4 text-faint">{label}</dt>
      <dd className="text-[13px] leading-5 whitespace-pre-wrap">{children}</dd>
    </div>
  );
}

function feedbackRecordLabel(e: FeedbackEntry): string {
  if (e.label) return recordLabel(e.object_type ?? "", e.label) || e.label;
  const raw = (e.object_id ?? "").trim();
  const kind = typeLabel(e.object_type);
  if (raw && !raw.includes("{") && !raw.includes(":")) return kind ? `${kind} ${raw}` : raw;
  return kind || "Open record";
}

function Detail({ e, admin, onStatus, saveError }: { e: FeedbackEntry; admin: boolean; onStatus: (s: FeedbackStatus) => void; saveError?: string | null }) {
  const flagged = new Set(e.flagged ?? []);
  const record = e.object_type && e.object_id && e.object_type !== "Source" ? `/object/${encodeURIComponent(e.object_type)}/${encodeURIComponent(e.object_id)}` : null;
  const page = e.page && e.page.startsWith("/") && !e.page.startsWith("//") ? e.page : null;
  const title = headline(e);
  const showNote = !!e.note && (e.kind === "answer" || e.kind === "alert" || e.note.trim() !== title.trim());
  const appMeta = e.app_version ? `App ${e.app_version}` : "";
  // the Ask conversation the entry is about: opened with the viewer's own access
  const conversation = e.conversation_id && /^[A-Za-z0-9_-]{1,80}$/.test(e.conversation_id) ? e.conversation_id : null;
  return (
    <article className="space-y-5 px-6 py-5" data-testid="feedback-detail" aria-label="Feedback detail">
      <header className="space-y-1.5 border-b border-border pb-4">
        <div className="flex flex-wrap items-center justify-between gap-2">
          <p className="text-[12px] text-muted">
            {KIND_WORDS[e.kind]}
            {e.reader_name ? ` · ${e.mine ? "You" : e.reader_name}` : ""} · {formatDateTime(e.at)}
          </p>
          {(conversation || (e.kind === "answer" && e.question)) && (
            <span className="flex flex-wrap gap-x-3">
              {conversation && (
                <Link href={`/ask?c=${encodeURIComponent(conversation)}`} className="text-[12px] font-medium text-accent hover:underline" data-testid="feedback-open-answer">
                  Open the answer
                </Link>
              )}
              {e.kind === "answer" && e.question && (
                <Link href={`/ask?q=${encodeURIComponent(e.question)}`} className="text-[12px] font-medium text-accent hover:underline">
                  Re-run in Ask
                </Link>
              )}
            </span>
          )}
        </div>
        <h2 className="text-[15.5px] leading-6 font-semibold tracking-[-0.01em] whitespace-pre-wrap first-letter:uppercase">{title}</h2>
      </header>
      {admin ? (
        <div className="space-y-2">
          <div className="flex flex-wrap gap-1.5" role="radiogroup" aria-label="Status" data-testid="feedback-status">
            {STATUSES.map((s) => (
              <button
                key={s}
                type="button"
                role="radio"
                aria-checked={e.status === s}
                onClick={() => e.status !== s && onStatus(s)}
                className={cn(
                  "inline-flex h-7 items-center rounded-md border px-2.5 text-[12px] transition-colors cursor-pointer",
                  e.status === s
                    ? "border-border-strong bg-surface-2 font-medium text-fg"
                    : "border-border bg-transparent text-muted hover:border-border-strong hover:text-fg",
                )}
              >
                {STATUS_WORDS[s]}
              </button>
            ))}
          </div>
          {saveError && (
            <p role="alert" className="text-[12px] text-late">
              {saveError}
            </p>
          )}
        </div>
      ) : (
        <p className="text-[12px] text-muted">Status: <span className={cn("font-medium", e.status === "fixed" ? "text-ok" : "text-fg")}>{STATUS_WORDS[e.status]}</span></p>
      )}
      <dl className="space-y-4">
        {showNote && <Field label={e.kind === "answer" ? "What was wrong" : "Note"}>{e.note}</Field>}
        {e.kind !== "answer" && e.question && <Field label="Question asked">{e.question}</Field>}
        {e.expected && <Field label="The right answer is">{e.expected}</Field>}
        {e.answer && <Field label="The answer given">{e.answer}</Field>}
        {(e.claims ?? []).length > 0 && (
          <Field label="Claims">
            <ul className="space-y-1.5">
              {(e.claims ?? []).map((c) => (
                <li key={c.i} className={cn("text-[12px] leading-[18px]", flagged.has(c.i) ? "text-fg" : "text-muted")}>
                  {flagged.has(c.i) && <span className="mr-1.5 font-medium">Marked wrong:</span>}
                  {c.text}
                  {(c.citations ?? []).length > 0 && (
                    <span className="text-faint">
                      {" · "}
                      {(c.citations ?? []).map((s) => s.label || SYSTEM_LABEL[s.system as keyof typeof SYSTEM_LABEL] || s.system).join(", ")}
                    </span>
                  )}
                </li>
              ))}
            </ul>
          </Field>
        )}
        {(page || record) && (
          <Field label="Where">
            <span className="flex flex-wrap gap-x-3">
              {page && (
                <Link href={page} className="font-medium break-all hover:underline">
                  {readablePath(page)}
                </Link>
              )}
              {record && (
                <Link href={record} className="font-medium hover:underline">
                  {feedbackRecordLabel(e)}
                </Link>
              )}
            </span>
          </Field>
        )}
        {(e.withheld ?? []).length > 0 && (
          <Field label="Withheld">
            <span className="block text-[12px] leading-[18px] text-muted" data-testid="feedback-withheld">
              Parts of this entry are not shown: they carry {(e.withheld ?? []).map((w) => w.replace(/_/g, " ")).join(", ")}, which your access does not include.
            </span>
          </Field>
        )}
      </dl>
      {(appMeta || e.served_version) && (
        <div className="space-y-1 text-[11px] leading-4 text-faint">
          {appMeta && <p>{appMeta}</p>}
          {e.served_version && (
            <details className="text-[11px] text-faint">
              <summary className="cursor-pointer select-none hover:text-muted">Technical details</summary>
              <p className="mt-1 font-mono text-[11px] text-muted">Data build {e.served_version}</p>
            </details>
          )}
        </div>
      )}
    </article>
  );
}

const SELECT = "h-7 rounded-md border border-border bg-bg px-2 text-[12px] text-fg focus:outline-2 focus:outline-ring dark:bg-surface cursor-pointer";

/** Feedback: yours, or every reader's for the owner and the admins, to triage. */
export default function FeedbackPage() {
  const { state } = useAuth();
  const dialog = useFeedbackDialog();
  const [kind, setKind] = useState("");
  const [status, setStatus] = useState("");
  const [order, setOrder] = useState<"newest" | "oldest">("newest");
  const [page, setPage] = useState("");
  const [list, setList] = useState<FeedbackList | null>(null);
  const [error, setError] = useState<string | null>(null);
  const [picked, setPicked] = useState<string | null>(null);
  const [saveError, setSaveError] = useState<string | null>(null);
  const [refreshRound, setRefreshRound] = useState(0);
  const [isDesktop, setIsDesktop] = useState(true);
  useEffect(() => {
    if (typeof window === "undefined") return;
    const onSubmitted = () => setRefreshRound((n) => n + 1);
    window.addEventListener("plx:feedback-submitted", onSubmitted);
    return () => window.removeEventListener("plx:feedback-submitted", onSubmitted);
  }, []);
  useEffect(() => {
    if (typeof window === "undefined" || typeof window.matchMedia !== "function") return;
    const mq = window.matchMedia("(min-width: 1024px)");
    const sync = () => setIsDesktop(mq.matches);
    sync();
    mq.addEventListener?.("change", sync);
    return () => mq.removeEventListener?.("change", sync);
  }, []);
  const listRef = useRef<HTMLUListElement>(null);
  useListKeys(listRef);

  const load = useCallback(() => {
    const c = new AbortController();
    setError(null);
    getFeedback({ kind, status, order, page: page.trim() || undefined, limit: 100 }, c.signal)
      .then((l) => setList(l))
      .catch((e) => !c.signal.aborted && setError(plainError(e)));
    return () => c.abort();
  }, [kind, status, order, page, refreshRound]);
  useEffect(() => load(), [load]);

  const entries = useMemo(() => list?.entries ?? [], [list]);
  const current = entries.find((e) => e.id === picked) ?? entries[0] ?? null;
  const admin = !!list?.all_readers || (state.status === "signed-in" && !!state.me.feedback_admin);
  const allCount = list ? Object.values(list.counts ?? {}).reduce((a, b) => a + b, 0) : 0;

  async function changeStatus(id: string, s: FeedbackStatus) {
    setSaveError(null);
    try {
      const done = await setFeedbackStatus(id, s);
      // shown at once; the counts (and a status filter) follow from the server
      setList((l) => l && { ...l, entries: l.entries.map((x) => (x.id === id ? { ...x, status: done.status } : x)) });
      load();
    } catch (e) {
      setSaveError(plainError(e));
    }
  }

  return (
    <div className="flex min-h-0 flex-1 flex-col bg-bg">
      <Toolbar
        pin="Feedback"
        heading
        title={
          <>
            {admin ? "Feedback" : "Your feedback"}
            {list && <>{" "}<span className="ml-1 text-[13px] font-normal tracking-normal num text-faint">{list.total}</span></>}
          </>
        }
        actions={
          <button type="button" onClick={dialog.open} className="inline-flex h-8 items-center rounded-md px-2.5 text-[13px] font-medium hover:bg-hover cursor-pointer">
            Give feedback
          </button>
        }
      />
      <AdminSectionTabs />
      <PageIntro path="/feedback" className="mx-auto w-full max-w-[1360px] px-4 sm:px-6" />
      <div className="mx-auto flex min-h-0 w-full max-w-[1360px] flex-1 flex-col gap-3 px-4 py-4 sm:px-6">
      {!error && (
      <div className="flex flex-wrap items-center gap-1.5 rounded-[14px] border border-border/70 bg-bg/95 px-4 py-2.5 shadow-xs" data-testid="feedback-filters">
        <div className="mr-2 flex gap-0.5 max-sm:-mx-1 max-sm:mr-0 max-sm:w-[calc(100%+8px)] max-sm:overflow-x-auto max-sm:px-1" role="tablist" aria-label="Status">
          {[["", "All", allCount] as const, ...STATUSES.map((s) => [s, STATUS_WORDS[s], list?.counts?.[s] ?? 0] as const)].map(([value, label, n]) => (
            <button
              key={value || "all"}
              type="button"
              role="tab"
              aria-selected={status === value}
              onClick={() => setStatus(value)}
              className={cn("inline-flex h-7 shrink-0 items-center gap-1.5 whitespace-nowrap rounded-md px-2.5 text-[12px] cursor-pointer", status === value ? "bg-nav-on font-medium text-fg" : "text-muted hover:bg-hover hover:text-fg")}
            >
              {label}
              {list && <span className="num text-faint">{n}</span>}
            </button>
          ))}
        </div>
        <label className="sr-only" htmlFor="fb-kind">
          Type
        </label>
        <select id="fb-kind" value={kind} onChange={(e) => setKind(e.target.value)} className={SELECT}>
          <option value="">Every type</option>
          {(Object.keys(KIND_WORDS) as FeedbackKind[]).map((k) => (
            <option key={k} value={k}>
              {KIND_WORDS[k]}
            </option>
          ))}
        </select>
        <label className="sr-only" htmlFor="fb-page">
          Page
        </label>
        <input id="fb-page" value={page} onChange={(e) => setPage(e.target.value)} placeholder="Page, e.g. /assist" className={cn(SELECT, "w-36 cursor-text placeholder:text-faint")} />
        <label className="sr-only" htmlFor="fb-order">
          Order
        </label>
        <select id="fb-order" value={order} onChange={(e) => setOrder(e.target.value as "newest" | "oldest")} className={SELECT}>
          <option value="newest">Newest first</option>
          <option value="oldest">Oldest first</option>
        </select>
        {(kind || status || page.trim()) && (
          <button
            type="button"
            onClick={() => {
              setKind("");
              setStatus("");
              setPage("");
            }}
            className="ml-auto cursor-pointer text-[12px] text-muted hover:text-fg hover:underline"
          >
            Clear filters
          </button>
        )}
      </div>
      )}
      {error ? (
        <div className="rounded-[14px] border border-border/70 bg-bg/95 p-5 shadow-xs">
          <LoadProblem message={error} onRetry={load} />
        </div>
      ) : !list ? (
        <Pending page label="Reading feedback" testId="feedback-pending" />
      ) : entries.length === 0 ? (
        <div className="flex flex-1 flex-col items-center justify-center rounded-[14px] border border-border/70 bg-bg/95 px-6 py-16 text-center shadow-xs" data-testid="feedback-empty">
          <p className="text-[13px] font-medium">
            {kind || status || page.trim() ? "No feedback matches these filters." : "No feedback."}
          </p>
          <p className="mt-1 max-w-[320px] text-[12px] leading-[18px] text-muted">
            {kind || status || page.trim()
              ? "Try clearing your active filters to see all entries."
              : "Send one with Give feedback, or press F on any page."}
          </p>
          {(kind || status || page.trim()) && (
            <button
              type="button"
              onClick={() => {
                setKind("");
                setStatus("");
                setPage("");
              }}
              className="mt-3 rounded-md border border-border px-3 py-1 text-[12px] font-medium text-fg hover:bg-hover cursor-pointer"
            >
              Clear filters
            </button>
          )}
        </div>
      ) : (
        <div className="flex min-h-[420px] flex-1 overflow-hidden rounded-[14px] border border-border/70 bg-bg/95 shadow-xs">
          <ul ref={listRef} className="min-w-0 flex-1 divide-y divide-border/70 overflow-y-auto lg:max-w-[440px] lg:border-r lg:border-border" data-testid="feedback-list">
            {entries.map((e) => (
              <Row key={e.id} e={e} on={current?.id === e.id} onPick={() => setPicked(e.id)} admin={admin}>
                {!isDesktop && current?.id === e.id && <Detail e={e} admin={admin} saveError={saveError} onStatus={(s) => void changeStatus(e.id, s)} />}
              </Row>
            ))}
          </ul>
          {isDesktop && (
            <div className="hidden min-w-0 flex-1 overflow-y-auto lg:block">
              {current && <Detail e={current} admin={admin} saveError={saveError} onStatus={(s) => void changeStatus(current.id, s)} />}
            </div>
          )}
        </div>
      )}
      </div>
    </div>
  );
}
