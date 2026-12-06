"use client";

// Things to do by hand that no prepared change reaches (a system with no write path, a
// question an hourly look raised). The person marks the item done or not needed; nothing
// here writes to any system.

import { Fragment, useEffect, useState } from "react";
import { Download, FileText } from "@/lib/icons";
import { Button } from "@/components/ui/button";
import { ItemActions, type OptimisticCallbacks } from "@/components/autopilot/item-actions";
import { StatusIndicator } from "@/components/autopilot/jobs";
import { PreparedChange } from "@/components/prepared-change";
import { useProblemSlot } from "@/components/ui/notice";
import { decideAutopilotItem, requestDraft, type PreparedItem, type TodoStep } from "@/lib/api";
import { plainError } from "@/lib/errors";
import { countedWords, formatDateTime, safeHref } from "@/lib/format";
import { cleanHeadline, formatSender, noteParts, saidOnce } from "@/components/autopilot/lines";
import { cn } from "@/lib/cn";

const SYSTEMS: Record<string, string> = {
  bc: "Business Central",
  portal: "Portal",
  mc: "Mission Control",
  planner: "Planner",
  calendar: "Calendar",
  sharepoint: "SharePoint",
  sage: "Sage",
  filemaker: "FileMaker",
  mail: "Mail",
  teams: "Teams",
};

/** The steps as a list: system and record first when the step names them. */
export function TodoSteps({ todos }: { todos: TodoStep[] }) {
  if (todos.length === 0) return null;
  return (
    <div className="max-w-[46rem] space-y-1.5" data-testid="todo-steps">
      <p className="text-[12px] font-medium uppercase tracking-[0.04em] text-faint">To do by hand</p>
      <ul className="list-disc space-y-1 pl-4 text-[13.5px] leading-relaxed text-fg/90">
        {todos.map((t, n) => {
          const where = [SYSTEMS[t.system.toLowerCase()] ?? t.system, t.record].filter((x) => x.trim() !== "").join(", ");
          return (
            <li key={n}>
              {where && <span className="font-medium text-fg">{where}: </span>}
              {t.what}
            </li>
          );
        })}
      </ul>
    </div>
  );
}

/** Staged system changes and proactively prepared reports/files attached to an Assist item. */
export function PreparedOutputs({ item }: { item: PreparedItem }) {
  const writes = item.prepared_writes ?? [];
  const docs = item.prepared_documents ?? [];
  if (writes.length === 0 && docs.length === 0) return null;
  return (
    <div className="space-y-4" data-testid="prepared-outputs">
      {docs.length > 0 && (
        <section className="space-y-2" data-testid="prepared-documents">
          <p className="text-[12px] font-medium uppercase tracking-[0.04em] text-faint">Prepared reports &amp; files</p>
          <ul className="space-y-2">
            {docs.map((d, idx) => {
              const title = d.name || d.summary || `Prepared file ${idx + 1}`;
              const href = safeHref(d.download_url) ?? (d.file_id ? `/api/instruct/files/${encodeURIComponent(d.file_id)}` : null);
              return (
                <li
                  key={d.file_id || `${title}-${idx}`}
                  className="flex flex-wrap items-center justify-between gap-2 rounded-xl border border-border bg-surface/80 px-3.5 py-2.5"
                >
                  <div className="flex min-w-0 items-start gap-2.5">
                    <FileText className="mt-0.5 size-4 shrink-0 text-accent" aria-hidden />
                    <div className="min-w-0">
                      <p className="truncate text-[13.5px] font-medium text-fg">{title}</p>
                      {d.summary && d.summary !== title && (
                        <p className="mt-0.5 text-[12.5px] text-muted">{d.summary}</p>
                      )}
                    </div>
                  </div>
                  {href && (
                    <a
                      href={href}
                      download={d.name || undefined}
                      className="btn btn-sm shrink-0"
                    >
                      <Download className="size-3.5" aria-hidden />
                      Download
                    </a>
                  )}
                  {!href && typeof d.ask === "string" && d.ask.trim() && (
                    // made from the records when opened (Ask designs it); nothing is sent from here
                    <a href={`/ask?q=${encodeURIComponent(d.ask)}`} className="btn btn-sm shrink-0" data-testid="prepared-document-make">
                      Make it
                    </a>
                  )}
                </li>
              );
            })}
          </ul>
        </section>
      )}
      {writes.length > 0 && (
        <section className="space-y-2.5" data-testid="prepared-writes">
          <p className="text-[12px] font-medium uppercase tracking-[0.04em] text-faint">Staged system actions</p>
          <div className="space-y-2">
            {writes.map((w, idx) =>
              w.prepared_id ? (
                <PreparedChange key={w.prepared_id} id={w.prepared_id} />
              ) : (
                <div
                  key={`${w.system ?? "sys"}-${w.operation ?? "op"}-${idx}`}
                  className="rounded-xl border border-border bg-surface/80 px-3.5 py-2.5 text-[13px] text-fg"
                >
                  <span className="font-semibold">
                    {SYSTEMS[(w.system ?? "").toLowerCase()] ?? w.system ?? "System"}
                    {w.operation ? ` · ${w.operation}` : ""}
                  </span>
                  {w.summary ? <span className="text-muted">: {w.summary}</span> : null}
                </div>
              ),
            )}
          </div>
        </section>
      )}
    </div>
  );
}

function elapsedLabel(seconds: number): string {
  const s = Math.max(0, Math.floor(seconds));
  if (s < 60) return `${s}s`;
  const m = Math.floor(s / 60);
  const rem = s % 60;
  return rem ? `${m}m ${rem}s` : `${m}m`;
}

function startedAtMs(requestedAt?: string | null): number {
  if (requestedAt) {
    const parsed = Date.parse(requestedAt);
    if (!Number.isNaN(parsed)) return parsed;
  }
  return Date.now();
}

export function TodoCard({
  item,
  linked,
  detail,
  onGone,
  onChanged,
  onOptimistic,
  onRestore,
  onFeedback,
  feedback,
}: {
  item: PreparedItem;
  linked?: boolean;
  detail?: boolean;
  onGone: (id: string) => void;
  onChanged?: () => void;
  feedback?: React.ReactNode;
} & OptimisticCallbacks) {
  const [busy, setBusy] = useState(false);
  const card = useProblemSlot();
  const setError = card.set;
  const initiallyWorking = item.plan_status === "working";
  const [waitingSince, setWaitingSince] = useState<number | null>(() => (initiallyWorking ? startedAtMs(item.requested_at) : null));
  const [sawWorking, setSawWorking] = useState<boolean>(initiallyWorking);
  const [baselinePlanAt, setBaselinePlanAt] = useState<string | null>(null);
  const [elapsedSec, setElapsedSec] = useState<number>(() => (initiallyWorking ? Math.max(0, Math.floor((Date.now() - startedAtMs(item.requested_at)) / 1000)) : 0));
  const [draftNote, setDraftNote] = useState<string | null>(null);
  const asked = waitingSince !== null;

  useEffect(() => {
    if (waitingSince === null) return;
    setElapsedSec(Math.max(0, Math.floor((Date.now() - waitingSince) / 1000)));
    const tick = setInterval(() => setElapsedSec(Math.max(0, Math.floor((Date.now() - waitingSince) / 1000))), 1000);
    const poll = onChanged ? setInterval(onChanged, 4000) : null;
    return () => {
      clearInterval(tick);
      if (poll) clearInterval(poll);
    };
  }, [waitingSince, onChanged]);

  useEffect(() => {
    if (item.plan_status === "working") {
      setSawWorking(true);
      if (waitingSince === null) setWaitingSince(startedAtMs(item.requested_at));
      return;
    }
    const planMoved = baselinePlanAt !== null && Boolean(item.plan_at) && item.plan_at !== baselinePlanAt;
    if (waitingSince !== null && (sawWorking || planMoved)) {
      setWaitingSince(null);
      setSawWorking(false);
      setBaselinePlanAt(null);
      if (item.plan_status === "failed") {
        setDraftNote("Could not prepare a draft for this item. Ask again, or handle it directly.");
      } else {
        setDraftNote(null);
      }
    }
    // eslint-disable-next-line react-hooks/exhaustive-deps
  }, [item.plan_status, item.plan_at, item.requested_at]);

  // An Assist matter with no draft yet: offer a direct draft action ("Draft a follow-up" for
  // waiting items, "Draft reply" for open mail/Teams items, "Draft it" for deferred, "Ask again" for failed).
  const isWaiting = /^No answer yet\b/i.test((item.summary ?? "").trim()) || /^No answer yet\b/i.test((item.subject ?? "").trim());
  const isPromise = /^You said:/i.test((item.summary ?? "").trim());
  const isMessageChannel = item.channel === "mail" || item.channel === "teams";
  const canFollowUp = isWaiting && item.plan_status !== "working" && item.plan_status !== "ready" && item.plan_status !== "drafted";
  const canDraftReply = isMessageChannel && !isWaiting && !isPromise && (item.plan_status === "planned" || item.plan_status === "none");
  const canDraft = item.plan_status === "deferred" || item.plan_status === "failed" || canFollowUp || canDraftReply;

  const draft = async () => {
    setBusy(true);
    setError(null);
    setDraftNote(null);
    try {
      await requestDraft(item.item_id);
      setBaselinePlanAt(item.plan_at ?? null);
      setSawWorking(item.plan_status === "working");
      setWaitingSince(Date.now());
      setElapsedSec(0);
      onFeedback?.(canFollowUp ? "Follow-up draft requested" : "Draft requested");
      onChanged?.();
    } catch (e) {
      setError(plainError(e));
    } finally {
      setBusy(false);
    }
  };

  const decide = async (decision: "accept") => {
    if (onOptimistic) {
      setError(null);
      onOptimistic(item.item_id, "Marked done");
      try {
        await decideAutopilotItem(item.item_id, { decision });
      } catch (e) {
        const msg = plainError(e);
        setError(msg);
        onRestore?.(item.item_id, msg);
      }
      return;
    }
    setBusy(true);
    setError(null);
    try {
      await decideAutopilotItem(item.item_id, { decision });
      onFeedback?.("Marked done");
      onGone(item.item_id);
    } catch (e) {
      setError(plainError(e));
    } finally {
      setBusy(false);
    }
  };

  const safeLinks = (item.links ?? []).flatMap((l) => {
    const href = safeHref(l.href);
    return href ? [{ ...l, href }] : [];
  });

  if (detail) {
    const n = noteParts(item.note ?? "");
    const [subjectLine, summary, noteText, message] = saidOnce([item.subject ?? "", item.summary ?? "", n.text, item.message ?? ""]);
    const senderInfo = formatSender(item.sender);
    const happenedSubject = (item as { happened?: { subject?: string | null } }).happened?.subject ?? "";
    const firstTodo = item.todos?.find((t) => (t.what ?? "").trim())?.what ?? "";
    const title =
      cleanHeadline(subjectLine) ||
      cleanHeadline(summary) ||
      cleanHeadline(firstTodo) ||
      cleanHeadline(happenedSubject) ||
      senderInfo.name ||
      "Action item";
    const contextSummary = summary && cleanHeadline(summary) !== title ? summary : "";
    const statusTone = asked || item.plan_status === "working" ? "new" : isWaiting ? "neutral" : "risk";
    const statusLabel = asked || item.plan_status === "working" ? "Drafting" : isWaiting ? "Waiting" : isPromise ? "Follow up" : "Needs input";

    return (
      <li
        id={`prepared-${item.item_id}`}
        className={cn("w-full space-y-6", linked && "border-l-2 border-l-accent pl-4")}
        data-testid="prepared-todo"
      >
        {card.provide(
          <>
            <header className="space-y-3 border-b border-border pb-5">
              <div className="flex flex-wrap items-start justify-between gap-3">
                <h2 className="min-w-0 flex-1 text-[20px] font-semibold leading-[1.3] tracking-[-0.02em] text-fg">
                  {countedWords(title)}
                </h2>
                <div className="shrink-0">
                  <ItemActions
                    item={item}
                    onGone={onGone}
                    onChanged={onChanged}
                    onOptimistic={onOptimistic}
                    onRestore={onRestore}
                    onFeedback={onFeedback}
                    busy={busy}
                    menuAlign="right"
                    primary={
                      <>
                        <Button size="sm" disabled={busy} onClick={() => void decide("accept")}>
                          {busy ? "Saving..." : "Done"}
                        </Button>
                        {canDraft && !asked && (
                          <Button size="sm" variant="outline" disabled={busy} onClick={() => void draft()}>
                            {busy
                              ? "Requesting..."
                              : canFollowUp && item.plan_status !== "failed"
                                ? "Draft a follow-up"
                                : item.plan_status === "failed"
                                  ? "Ask again"
                                  : canDraftReply
                                    ? "Draft reply"
                                    : "Draft it"}
                          </Button>
                        )}
                      </>
                    }
                  />
                </div>
              </div>
              <div className="flex flex-wrap items-center gap-x-3 gap-y-1 text-[12.5px] text-muted">
                <StatusIndicator tone={statusTone} label={statusLabel} />
                {senderInfo.name && (
                  <span className="font-medium text-fg" title={senderInfo.email || item.sender || undefined}>
                    {senderInfo.name}
                  </span>
                )}
                {n.labels.map((l) => (
                  <span key={l} className="text-[12px] text-faint" data-testid="prepared-label">
                    {l}
                  </span>
                ))}
                <span className="num ml-auto text-[12px] text-faint">{formatDateTime(item.created_at)}</span>
              </div>
            </header>

            {(contextSummary || message || noteText) && (
              <section className="space-y-2.5">
                <h3 className="text-[12px] font-medium uppercase tracking-[0.04em] text-faint">What happened</h3>
                {contextSummary && <p className="text-[14.5px] leading-[1.65] text-fg">{countedWords(contextSummary)}</p>}
                {message && (
                  <p className="whitespace-pre-wrap border-l-2 border-border-strong pl-3.5 text-[14px] leading-[1.65] text-fg/85">
                    {message}
                  </p>
                )}
                {noteText && (
                  <p className="text-[13px] leading-relaxed text-muted" data-testid="prepared-note">
                    {noteText}
                  </p>
                )}
              </section>
            )}

            {(item.facts ?? []).length > 0 && (
              <section className="space-y-2 border-t border-border pt-5">
                <h3 className="text-[12px] font-medium uppercase tracking-[0.04em] text-faint">Details</h3>
                <ul className="list-disc space-y-1 pl-5 text-[14px] leading-[1.6] text-fg/90" data-testid="todo-facts">
                  {(item.facts ?? []).map((f, i) => (
                    <li key={`${i}-${f}`}>{countedWords(f)}</li>
                  ))}
                </ul>
              </section>
            )}

            {(item.todos ?? []).length > 0 && (
              <section className="border-t border-border pt-5">
                <TodoSteps todos={item.todos ?? []} />
              </section>
            )}

            {((item.prepared_writes ?? []).length > 0 || (item.prepared_documents ?? []).length > 0) && (
              <section className="border-t border-border pt-5">
                <PreparedOutputs item={item} />
              </section>
            )}

            {safeLinks.length > 0 && (
              <div className="flex flex-wrap gap-3 border-t border-border pt-4 text-[13px]">
                {safeLinks.map((l) => (
                  <a key={l.href} href={l.href} {...(l.href.startsWith("/") ? {} : { target: "_blank", rel: "noopener noreferrer" })} className="font-medium text-accent underline-offset-2 hover:underline">
                    {l.label}
                  </a>
                ))}
              </div>
            )}

            {asked && (
              <p className="text-[12.5px] text-muted" role="status" data-testid="draft-asked">
                Drafting ({elapsedLabel(elapsedSec)}). It shows here when it is ready.
              </p>
            )}
            {draftNote && <p className="text-[12.5px] text-muted">{draftNote}</p>}
            {feedback && (
              <div className="border-t border-border pt-4" data-testid="prepared-feedback-row">
                {feedback}
              </div>
            )}
          </>,
        )}
        {card.banner}
      </li>
    );
  }

  return (
    <li
      id={`prepared-${item.item_id}`}
      className={cn(
        "w-full space-y-3 py-1 transition-colors",
        linked && "border-l-2 border-l-accent pl-3",
      )}
      data-testid="prepared-todo"
    >
      {(() => {
        const n = noteParts(item.note ?? "");
        const [subjectLine, summary, noteText, message] = saidOnce([item.subject ?? "", item.summary ?? "", n.text, item.message ?? ""]);
        const firstTodo = item.todos?.find((t) => (t.what ?? "").trim())?.what ?? "";
        const happenedSubject = (item as { happened?: { subject?: string | null } }).happened?.subject ?? "";
        const cleanSummary = cleanHeadline(summary);
        const cleanSubj = cleanHeadline(subjectLine);
        const headline = cleanSummary || cleanSubj || cleanHeadline(firstTodo) || cleanHeadline(happenedSubject);
        const subHeader = cleanSummary && cleanSubj && cleanSummary !== cleanSubj ? cleanSubj : "";
        return (
          <>
            <div className="flex flex-wrap items-baseline gap-x-2 gap-y-1">
              {item.sender && <span className="text-[14px] font-semibold text-fg">{item.sender}</span>}
              {subHeader && (
                <>
                  <span className="text-faint" aria-hidden>·</span>
                  <span className="max-w-full truncate text-[13px] text-muted">
                    {subHeader}
                  </span>
                </>
              )}
              {n.labels.map((l) => (
                <Fragment key={l}>
                  <span className="text-faint" aria-hidden>·</span>
                  <p className="text-[11.5px] leading-4 text-faint" data-testid="prepared-label">
                    {l}
                  </p>
                </Fragment>
              ))}
              <span className="num ml-auto text-[12px] text-faint">{formatDateTime(item.created_at)}</span>
            </div>
            {headline && <p className="text-[14px] font-medium leading-relaxed text-fg">{countedWords(headline)}</p>}
            {noteText && <p className="text-[13px] leading-relaxed text-muted" data-testid="prepared-note">{noteText}</p>}
            {message && (
              <p className="whitespace-pre-wrap border-l-2 border-border-strong pl-3 text-[13px] leading-relaxed text-muted">
                {message}
              </p>
            )}
          </>
        );
      })()}
      {(item.facts ?? []).length > 0 && (
        <ul className="list-disc space-y-0.5 pl-4 text-[13px] leading-relaxed text-muted" data-testid="todo-facts">
          {(item.facts ?? []).map((f, i) => (
            <li key={`${i}-${f}`}>{countedWords(f)}</li>
          ))}
        </ul>
      )}
      <TodoSteps todos={item.todos ?? []} />
      {safeLinks.length > 0 && (
        <div className="flex flex-wrap gap-3 text-[13px]">
          {safeLinks.map((l) => (
            <a key={l.href} href={l.href} {...(l.href.startsWith("/") ? {} : { target: "_blank", rel: "noopener noreferrer" })} className="text-accent underline-offset-2 hover:underline">
              {l.label}
            </a>
          ))}
        </div>
      )}
      <div className="flex flex-wrap items-center justify-between gap-2 border-t border-border/70 pt-3">
        <div className="min-w-0">
          {card.provide(<ItemActions
            item={item}
            onGone={onGone}
            onChanged={onChanged}
            onOptimistic={onOptimistic}
            onRestore={onRestore}
            onFeedback={onFeedback}
            busy={busy}
            primary={
              <>
                <Button size="sm" disabled={busy} onClick={() => void decide("accept")}>
                  {busy ? "Saving..." : "Done"}
                </Button>
                {canDraft && !asked && (
                  <Button size="sm" variant="outline" disabled={busy} onClick={() => void draft()}>
                    {busy
                      ? "Requesting..."
                      : canFollowUp && item.plan_status !== "failed"
                        ? "Draft a follow-up"
                        : item.plan_status === "failed"
                          ? "Ask again"
                          : canDraftReply
                            ? "Draft reply"
                            : "Draft it"}
                  </Button>
                )}
                {asked && (
                  <span className="text-[12px] text-muted" role="status" data-testid="draft-asked">
                    Drafting ({elapsedLabel(elapsedSec)}). It shows here when it is ready.
                  </span>
                )}
              </>
            }
          />)}
        </div>
        {feedback && <div className="shrink-0" data-testid="prepared-feedback-row">{feedback}</div>}
      </div>
      {draftNote && <p className="text-[12px] text-muted">{draftNote}</p>}
      {card.banner}
    </li>
  );
}
