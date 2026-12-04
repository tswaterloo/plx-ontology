"use client";

// The real actions, without any look: approve a prepared piece (sending any inline edits), have
// the server prepare the exact change, confirm it with its preview hash, undo it; answer a message
// with the two-step send (the first accept returns a confirm token, the second sends); close,
// snooze (always with a valid ISO `until` timestamp) or hand a Home item to Assist. Every step is
// reported to the trail and fires clear user feedback. Nothing here is simulated.
import { useEffect, useState } from "react";
import {
  decideAssistPiece,
  decideAutopilotItem,
  getPrepared,
  invalidateAssistCaches,
  prepareAssistChange,
  preparedStep,
  requestAssistJob,
  setHomeItemState,
  type AssistJob,
  type AssistPiece,
  type PreparedItem,
} from "@/lib/api";
import { ApiError, userMessage } from "@/lib/errors";
import type { HomeNeedItem, PreparedWrite } from "@/lib/types";
import { at, plain } from "../(main)/live";
import type { Step } from "./data";

const now = () => at(new Date().toISOString());
// an API failure is said in words (never its code); any other error keeps its own message
export const say = (e: unknown) => (e instanceof ApiError ? userMessage(e) : plain(e instanceof Error ? e.message : String(e)));

export type TellFn = (t: { text: string; undo?: () => void | Promise<void>; action?: { label: string; href: string } }) => void;

export type PieceDraftEdits = {
  body?: string;
  subject?: string;
  to?: string[];
  cc?: string[];
};

/** 8:00 AM tomorrow in the user's local timezone as an ISO-8601 string, for snooze requests. */
export function tomorrowMorningIso(from: Date = new Date()): string {
  const d = new Date(from);
  d.setDate(d.getDate() + 1);
  d.setHours(8, 0, 0, 0);
  return d.toISOString();
}

function normList(list?: string[] | null): string[] {
  return (list ?? []).map((x) => x.trim()).filter(Boolean);
}

function listsEqual(a?: string[] | null, b?: string[] | null): boolean {
  const la = normList(a);
  const lb = normList(b);
  return la.length === lb.length && la.every((v, i) => v === lb[i]);
}

function isBodySubjectOnlyError(err: unknown): boolean {
  if (err instanceof ApiError && err.status === 422) return true;
  const msg = err instanceof Error ? err.message : String(err);
  return /subject and body|only a message|422/i.test(msg);
}

export function usePiece(
  job: AssistJob,
  piece: AssistPiece,
  onStep: (s: Step) => void,
  onJob: (j: AssistJob) => void,
  tell?: TellFn,
) {
  const proposal = piece.proposals[0];
  const change = (proposal?.arguments.change ?? {}) as { to?: string[]; cc?: string[]; subject?: string; body?: string };
  const [prepared, setPrepared] = useState<PreparedWrite | null>(null);
  const [busy, setBusy] = useState<string | null>(null);
  const [error, setError] = useState<string | null>(null);
  const text = piece.edited_text || piece.reply || change.body || "";
  // an approved or edited piece keeps its prepared change on the server: read it back so it can
  // still be confirmed (or dismissed/undone) after a reload, instead of being stuck
  const preparedId = Object.values(piece.prepared_ids ?? {})[0];
  useEffect(() => {
    setPrepared(null);
    setError(null);
  }, [job.job_id, piece.n]);
  useEffect(() => {
    if (prepared || !preparedId || (piece.decision !== "approved" && piece.decision !== "edited")) return;
    const c = new AbortController();
    getPrepared(preparedId, c.signal).then(setPrepared, () => {});
    return () => c.abort();
  }, [preparedId, piece.decision]); // eslint-disable-line react-hooks/exhaustive-deps

  const run = async (label: string, f: () => Promise<void>) => {
    setBusy(label);
    setError(null);
    try {
      await f();
    } catch (e) {
      const m = say(e);
      setError(m);
      onStep({ at: now(), who: "Server", what: `${label}: not done`, detail: m, tone: "refused" });
      tell?.({ text: `${label} failed: ${m}` });
    } finally {
      setBusy(null);
    }
  };

  const submitDecisionWithEdits = async (edits?: PieceDraftEdits): Promise<{ job: AssistJob; edited: boolean; recipientFallback: boolean }> => {
    const origBody = text;
    const origSubject = change.subject ?? "";
    const origTo = normList(change.to);
    const origCc = normList(change.cc);

    const bodyChanged = edits?.body !== undefined && edits.body !== origBody;
    const subjectChanged = edits?.subject !== undefined && edits.subject !== origSubject;
    const toChanged = edits?.to !== undefined && !listsEqual(edits.to, origTo);
    const ccChanged = edits?.cc !== undefined && !listsEqual(edits.cc, origCc);
    const anyChanged = bodyChanged || subjectChanged || toChanged || ccChanged;

    if (!anyChanged) {
      const j = await decideAssistPiece(job.job_id, piece.n, { decision: "approved" });
      return { job: j, edited: false, recipientFallback: false };
    }

    const fullFields: Record<string, string | string[]> = {};
    if (bodyChanged && edits?.body !== undefined) fullFields.body = edits.body;
    if (subjectChanged && edits?.subject !== undefined) fullFields.subject = edits.subject;
    if (toChanged && edits?.to !== undefined) fullFields.to = normList(edits.to);
    if (ccChanged && edits?.cc !== undefined) fullFields.cc = normList(edits.cc);

    const bodyText = edits?.body ?? origBody;
    try {
      const j = await decideAssistPiece(job.job_id, piece.n, {
        decision: "edited",
        text: bodyText,
        ...(proposal && Object.keys(fullFields).length > 0 ? { edits: { "0": fullFields } } : {}),
      });
      return { job: j, edited: true, recipientFallback: false };
    } catch (err) {
      // Graceful fallback if the backend copy only allows `body` and `subject` edits on pieces.
      if ((toChanged || ccChanged) && isBodySubjectOnlyError(err)) {
        const safeFields: Record<string, string> = {};
        if (bodyChanged && edits?.body !== undefined) safeFields.body = edits.body;
        if (subjectChanged && edits?.subject !== undefined) safeFields.subject = edits.subject;
        if (Object.keys(safeFields).length > 0 || bodyText.trim()) {
          const j = await decideAssistPiece(job.job_id, piece.n, {
            decision: "edited",
            text: bodyText,
            ...(proposal && Object.keys(safeFields).length > 0 ? { edits: { "0": safeFields } } : {}),
          });
          return { job: j, edited: true, recipientFallback: true };
        }
        const j = await decideAssistPiece(job.job_id, piece.n, { decision: "approved" });
        return { job: j, edited: false, recipientFallback: true };
      }
      throw err;
    }
  };

  const outcomes = (prepared?.outcome ?? []).map((o) => o.status ?? "");
  const canRetry =
    !!prepared &&
    (prepared.state === "expired" ||
      prepared.state === "dismissed" ||
      (prepared.state === "confirmed" &&
        outcomes.length > 0 &&
        outcomes.every((s) => ["failed", "not_performed", "dry_run", "refused", "skipped"].includes(s))));

  return {
    proposal,
    change,
    text,
    prepared,
    busy,
    error,
    canRetry,
    isEmail: !!proposal,
    approve: (edits?: PieceDraftEdits) =>
      run("Approve", async () => {
        const { job: j, edited, recipientFallback } = await submitDecisionWithEdits(edits);
        onJob(j);
        onStep({
          at: now(),
          who: "You",
          what: `${edited ? "Saved edits & approved" : "Approved"}: ${piece.title}`,
          tone: "done",
        });
        if (proposal) {
          const p = await prepareAssistChange(job.job_id, piece.n, 0);
          const full = await getPrepared(p.prepared_id);
          setPrepared(full);
          onStep({
            at: now(),
            who: "Server",
            what: "Prepared the exact change",
            detail: `${full.title ?? "Change"}${full.live ? ", runs live when confirmed" : ", runs as a dry run on this copy"}`,
            tone: "info",
          });
          const hasMissing = (full.missing ?? []).length > 0;
          tell?.({
            text: hasMissing
              ? `Prepared "${piece.title}", but it needs missing details before sending.`
              : recipientFallback
                ? `Saved draft edits for "${piece.title}" — confirm below to send.`
                : `Prepared "${piece.title}" — review and confirm to send.`,
          });
        } else {
          tell?.({ text: `${edited ? "Saved & approved" : "Approved"}: ${piece.title}` });
        }
      }),
    reprepareWithEdits: (edits: PieceDraftEdits) =>
      run("Update", async () => {
        if (prepared && prepared.state === "prepared") {
          try {
            await preparedStep(prepared.prepared_id, "dismiss");
          } catch (e) {
            if (!(e instanceof ApiError && e.status === 404)) {
              console.warn("Failed to dismiss previous prepared change before re-preparing:", prepared.prepared_id, e);
              throw e;
            }
          }
        }
        const { job: j } = await submitDecisionWithEdits(edits);
        onJob(j);
        if (proposal) {
          const p = await prepareAssistChange(job.job_id, piece.n, 0);
          const full = await getPrepared(p.prepared_id);
          setPrepared(full);
          const hasMissing = (full.missing ?? []).length > 0;
          tell?.({
            text: hasMissing
              ? `Updated "${piece.title}". Fill any remaining required field or dismiss below.`
              : `Updated & ready to confirm: "${piece.title}".`,
          });
        }
      }),
    confirm: () =>
      run("Confirm", async () => {
        if (!prepared) return;
        const r = await preparedStep(prepared.prepared_id, "confirm", prepared.preview_hash ?? undefined);
        setPrepared(r);
        const outcome = (r.outcome ?? []).map((o) => JSON.stringify(o)).join("; ");
        onStep({
          at: now(),
          who: "Server",
          what: r.state === "confirmed" ? "Done" : `Not done (${r.state})`,
          detail: r.reason || outcome || undefined,
          tone: r.state === "confirmed" ? "done" : "refused",
        });
        tell?.({
          text:
            r.state === "confirmed"
              ? r.live
                ? `Sent: ${piece.title} — recorded in Done.`
                : `Dry run confirmed: ${piece.title} — recorded in Done.`
              : `Not sent (${r.state}): ${r.reason || piece.title}`,
        });
      }),
    retry: () =>
      run("Retry", async () => {
        if (!prepared) return;
        const next = await preparedStep(prepared.prepared_id, "retry");
        const full = await getPrepared(next.prepared_id);
        setPrepared(full);
        onStep({ at: now(), who: "You", what: "Prepared the change again", detail: full.title ?? undefined, tone: "info" });
        tell?.({ text: `Re-prepared: ${piece.title}` });
      }),
    undo: () =>
      run("Undo", async () => {
        if (!prepared) return;
        setPrepared(await preparedStep(prepared.prepared_id, "undo"));
        onStep({ at: now(), who: "You", what: "Undid the change", tone: "info" });
        tell?.({ text: `Undid: ${piece.title}` });
      }),
    dismiss: () =>
      run("Dismiss", async () => {
        if (prepared && prepared.state === "prepared") {
          try {
            await preparedStep(prepared.prepared_id, "dismiss");
          } catch (e) {
            if (!(e instanceof ApiError && e.status === 404)) {
              console.warn("Failed to dismiss prepared change:", prepared.prepared_id, e);
              throw e;
            }
          }
        }
        const j = await decideAssistPiece(job.job_id, piece.n, { decision: "dismissed" });
        setPrepared(null);
        onJob(j);
        onStep({ at: now(), who: "You", what: `Dismissed: ${piece.title}` });
        tell?.({ text: `Dismissed: ${piece.title} — moved to History.` });
      }),
    copy: (override?: string) => navigator.clipboard?.writeText(override ?? text),
  };
}

export type ItemDecisionMeta = {
  decision: "accept" | "reject" | "snooze";
  until?: string;
};

export function useItem(
  item: PreparedItem,
  onStep: (s: Step) => void,
  onGone: (id: string, what: string, meta?: ItemDecisionMeta) => void,
) {
  const isReply = item.kind === "reply" || item.kind === "your_call";
  const [text, setText] = useState(item.body ?? "");
  const [token, setToken] = useState<string | null>(null);
  const [busy, setBusy] = useState<string | null>(null);
  const [error, setError] = useState<string | null>(null);
  useEffect(() => {
    setText(item.body ?? "");
    setToken(null);
    setError(null);
  }, [item.item_id, item.body]);

  const decide = async (decision: "accept" | "reject" | "snooze", label: string) => {
    setBusy(label);
    setError(null);
    const until = decision === "snooze" ? tomorrowMorningIso() : undefined;
    try {
      const r = await decideAutopilotItem(item.item_id, {
        decision,
        text: isReply && decision === "accept" ? text : undefined,
        until,
        confirm_token: token ?? undefined,
      });
      const t = (r as { confirm_token?: string | null }).confirm_token ?? null;
      if (decision === "accept" && isReply && t && !token) {
        setToken(t);
        onStep({
          at: now(),
          who: "Server",
          what: "Checked the reply; ready to send",
          detail: "Confirm once more to send it from your mailbox",
          tone: "info",
        });
        return;
      }
      onStep({ at: now(), who: "You", what: label, tone: "done" });
      onGone(item.item_id, label, { decision, until });
    } catch (e) {
      const m = say(e);
      setError(m);
      onStep({ at: now(), who: "Server", what: `${label}: not done`, detail: m, tone: "refused" });
    } finally {
      setBusy(null);
    }
  };
  return {
    isReply,
    text,
    token,
    busy,
    error,
    edit: (t: string) => {
      setText(t);
      setToken(null);
    },
    send: () => decide("accept", token ? "Sent the reply" : "Approve and send"),
    done: () => decide("accept", "Marked done"),
    later: () => decide("snooze", "Moved to tomorrow"),
    drop: () => decide("reject", isReply ? "Dismissed" : "Dismissed"),
  };
}

const GENERIC_ACTION_LABELS = new Set([
  "check",
  "decide",
  "triage",
  "define",
  "commitment",
  "reply",
  "approve",
  "answer",
  "do",
  "do it",
  "enter it",
  "enter it in the system",
  "write to them",
  "forward it",
  "close",
]);

/** What starting an Assist job from a Home item does, asked before it starts (a paid model run). */
export const handConfirmText = (i: HomeNeedItem) =>
  `${nextStep(i)}: start an Assist job for "${i.title}"? It runs the AI model, which is billed, and prepares work for you to approve. Nothing is sent.`;

export const nextStep = (i: HomeNeedItem) => {
  const label = (i.action_label ?? "").trim();
  if (label && !GENERIC_ACTION_LABELS.has(label.toLowerCase()) && !/^waiting\b/i.test(label)) {
    return label;
  }
  const who = (i.person ?? "").trim();
  const shortWho = who && !who.includes("@") && who.length <= 24 ? who : "";
  if (i.kind === "waiting") return shortWho ? `Follow up with ${shortWho}` : "Send follow-up";
  if (i.object_type === "Customer") return "Draft a check-in";
  if (i.object_type === "Batch") return "Find what is holding it";
  if (i.kind === "reply") return shortWho ? `Reply to ${shortWho}` : "Reply to message";
  if (i.kind === "approve") return "Approve request";
  if (i.kind === "late_po") return "Follow up on PO";
  if (i.kind === "task") return shortWho ? `Confirm with ${shortWho}` : "Review task";
  return "Review item";
};

export function useNeedActions(
  hide: (id: string) => void,
  unhide: (id: string) => void,
  tell: TellFn,
  onJobStarted?: (job: AssistJob) => void,
) {
  const [busy, setBusy] = useState<string | null>(null);
  const state = async (i: HomeNeedItem, s: "closed" | "snoozed") => {
    setBusy(i.id + s);
    try {
      await setHomeItemState(i.id, s, s === "snoozed" ? tomorrowMorningIso() : undefined);
      invalidateAssistCaches();
      hide(i.id);
      tell({
        text: s === "closed" ? `Done: ${i.title}` : `Back tomorrow: ${i.title}`,
        undo: async () => {
          await setHomeItemState(i.id, "open");
          invalidateAssistCaches();
          unhide(i.id);
        },
      });
    } catch (e) {
      tell({ text: say(e) });
    } finally {
      setBusy(null);
    }
  };
  const hand = async (i: HomeNeedItem, ask: (msg: string) => boolean = (m) => window.confirm(m)): Promise<AssistJob | null> => {
    // 12-01 walk: "Review pricing" silently started a paid Assist job ($0.27); every hand-off asks first
    if (!ask(handConfirmText(i))) return null;
    setBusy(i.id + "assist");
    try {
      const detail = [
        i.line === "Only you can see this." ? "" : i.line,
        i.quote && i.quote !== i.line ? i.quote : "",
        i.ask ? `Ask: ${i.ask}` : "",
      ]
        .filter(Boolean)
        .join("\n\n");
      // a card that is an Assist matter is named, so its list row carries the job
      const fromItem = i.matter_id ?? null;
      const job = await requestAssistJob(`${nextStep(i)}: ${i.title}${detail ? `\n\n${detail}` : ""}`, fromItem);
      onJobStarted?.(job);
      tell({
        text: `Assist started: ${i.title}`,
        action: { label: "View in Assist", href: `/assist?job=${encodeURIComponent(job.job_id)}` },
      });
      return job;
    } catch (e) {
      tell({ text: say(e) });
      return null;
    } finally {
      setBusy(null);
    }
  };
  return { busy, close: (i: HomeNeedItem) => state(i, "closed"), snooze: (i: HomeNeedItem) => state(i, "snoozed"), hand };
}
