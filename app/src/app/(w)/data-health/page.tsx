"use client";

import Link from "next/link";
import { CheckCircle2, CircleAlert, FileEdit, PauseCircle, RefreshCw } from "@/lib/icons";
import { useEffect, useMemo, useState } from "react";
import { AdminSectionTabs, sourceName } from "@/components/ops-helpers";
import { eastern } from "@/lib/format";
import { LoadProblem } from "@/components/ui/notice";
import { Pending } from "@/components/ui/skeleton";
import { Toolbar, ToolbarButton } from "@/components/ui/toolbar";
import { PageIntro } from "@/components/ui/page-intro";
import { StoredAge } from "@/components/ui/stored-age";
import { getTrust } from "@/lib/api";
import { useRead } from "@/lib/use-read";
import { countdownText, roleLabel, rowStateShown, workflowLabel } from "@/lib/autopilot";
import { cn } from "@/lib/cn";
import { formatDate } from "@/lib/format";
import { AnswersRight } from "@/components/watching/answers-right";
import { DataHealthSection } from "@/components/watching/alert-kinds";
import { ApiError, noticeKind, plainError } from "@/lib/errors";
import type { AutopilotWorkflowRow, TrustAlert, TrustAnswerScore, TrustAnswerSet, TrustFreshness, TrustPage, TrustPlaintext } from "@/lib/types";

function lagText(seconds: number | null | undefined): string {
  if (seconds == null) return "-";
  if (seconds < 90) return "under 2 min";
  const m = Math.round(seconds / 60);
  if (m < 120) return `${m} min`;
  const h = Math.floor(m / 60);
  if (h < 36) return m % 60 ? `${h} h ${m % 60} min` : `${h} h`;
  return `${Math.round(h / 24)} days`;
}

const pctText = (p: number | null | undefined) => (p == null ? "-" : `${p.toFixed(1)}%`);
const dayText = (iso: string | null | undefined) => {
  if (!iso) return "-";
  return formatDate(iso, { short: true }) || "-";
};

function whoOf(row: AutopilotWorkflowRow): string {
  const role = row.role ?? "";
  if (!role.startsWith("person:")) return roleLabel(role);
  const local = role.slice("person:".length).split("@")[0] ?? "";
  return local ? local.charAt(0).toUpperCase() + local.slice(1) : "One person";
}

function questionSetLabel(name: string): string {
  const raw = (name ?? "").trim();
  if (!raw) return raw;
  const known: Record<string, string> = {
    hard20: "Hard 20",
    messy12: "Messy 12",
    slice20: "Slice 20",
  };
  if (known[raw.toLowerCase()]) return known[raw.toLowerCase()];
  const words = raw.replace(/[_-]+/g, " ").trim();
  return words.charAt(0).toUpperCase() + words.slice(1);
}

function Score({ s, label }: { s: TrustAnswerScore | null | undefined; label: string }) {
  if (!s) return <td className="px-3 py-2.5 text-[12.5px] text-muted">Not measured yet</td>;
  return (
    <td className="px-3 py-2.5" aria-label={`${label} score`}>
      <span className="num text-[14px] font-semibold text-fg">{s.correct} of {s.answered} right</span>
      <span className="num ml-2.5 text-[12.5px] text-muted">{pctText(s.accuracy)} (answered {s.answered} of {s.runs})</span>
      <span className="num mt-0.5 flex flex-wrap items-center gap-x-2.5 text-[12px] text-muted">
        <span>{s.items} questions, {s.runs} runs</span>{" "}
        <span>{dayText(s.at)}</span>{" "}
        <span>{s.evidence_label}</span>
      </span>
    </td>
  );
}

function listed(names: string[]): string {
  return names.length < 2 ? (names[0] ?? "") : `${names.slice(0, -1).join(", ")} and ${names[names.length - 1]}`;
}

const plural = (n: number, one: string, many: string) => `${n} ${n === 1 ? one : many}`;

function verdictOf(f: TrustFreshness): { word: string; tone: string; ok: boolean; why: string } {
  const words = (f.state_words ?? "").trim();
  const why = words.replace(/^(Up to date|Behind)(:\s*|\.\s*)/, "").replace(/^everything read is in the app\.?\s*/i, "").trim();
  if (!f.captured_at) {
    return { word: "Not read yet", tone: "text-late", ok: false, why: why === "Never read yet." ? "" : why };
  }
  if (f.stale) {
    return { word: "Behind", tone: "text-late", ok: false, why };
  }
  if (f.capture === "failed") {
    return { word: "Last read failed", tone: "text-risk", ok: false, why: why || "The last sync stopped with an error." };
  }
  return { word: "Up to date", tone: "text-ok", ok: true, why: "" };
}

const RAW_DEV_INTERNALS_RE =
  /\b(?:lane\/[\w.-]+|[0-9a-f]{7,40}|[\w-]+\.md|migration-\d+|precision\.(?:value|checked)|[A-Z][A-Za-z0-9]*\.[a-z][a-z0-9_]+|[a-z]+_[a-z]+_[a-z_]+|before\s+correct-\d+|n\s*<\s*\d+|the\s+\d{4}-\d{2}-\d{2}\s+draw|(?:hr|ops-management)\s+grant)\b|\((?:surface|home)\s+[^)]+\)/i;

function hasDevInternals(text: string | null | undefined): boolean {
  return !!text && RAW_DEV_INTERNALS_RE.test(text);
}

/** True when a backend note looks hard-truncated mid-word (long text ending without terminal punctuation). */
function looksMidWordTruncated(text: string): boolean {
  return text.length >= 280 && /[a-z]$/i.test(text) && !/[.!?)]$/.test(text);
}

function cleanExecutiveAlertRule(raw: string | null | undefined): { plain: string; technical: string | null } {
  if (!raw) return { plain: "", technical: null };
  if (!hasDevInternals(raw) && !/\b(?:Watching|My work)\b/.test(raw)) {
    return { plain: raw, technical: null };
  }
  return {
    plain: "An alert type switches on once at least 15 hand-checked items reach 90% accuracy. Other checks stay off until reviewed.",
    technical: raw,
  };
}

function cleanExecutiveNote(raw: string | null | undefined): { plain: string | null; technical: string | null } {
  if (!raw || !raw.trim()) return { plain: null, technical: null };
  const trimmed = raw.trim();
  if (hasDevInternals(trimmed) || looksMidWordTruncated(trimmed)) {
    return { plain: null, technical: trimmed };
  }
  const updated = trimmed
    .replace(/\bWatching\b/g, "Alerts")
    .replace(/\bMy work\b/g, "Home");
  return { plain: updated, technical: updated !== trimmed ? trimmed : null };
}

function dedupeAlerts(list: TrustAlert[]): TrustAlert[] {
  const seen = new Set<string>();
  const out: TrustAlert[] = [];
  for (const a of list) {
    const key = [
      (a.label ?? "").trim().toLowerCase(),
      String(a.judged ?? ""),
      String(a.correct ?? ""),
      String(a.percent ?? ""),
      String(a.measured_on ?? ""),
      String(Boolean(a.on)),
      String(Boolean(a.home)),
    ].join("\0");
    if (seen.has(key)) continue;
    seen.add(key);
    out.push(a);
  }
  return out;
}

function sourcesSentence(fresh: TrustFreshness[]): string {
  if (fresh.length === 0) return "No source system is read on this server.";
  const behind = fresh.filter((f) => f.stale).map((f) => sourceName(f.system));
  const failed = fresh.filter((f) => !f.stale && f.capture === "failed").map((f) => sourceName(f.system));
  const head = behind.length === 0
    ? `The app is up to date with all ${plural(fresh.length, "system", "systems")} it reads`
    : behind.length === fresh.length
      ? `The app is behind on every system it reads (${listed(behind)})`
      : `The app is behind on ${listed(behind)}; the other ${plural(fresh.length - behind.length, "system is", "systems are")} up to date`;
  return failed.length ? `${head}, though the last read of ${listed(failed)} failed (see below).` : `${head}.`;
}

function answerSummarySentence(sets: TrustAnswerSet[]): string {
  const heldOut = sets.map((s) => s.held_out).filter((x): x is TrustAnswerScore => Boolean(x));
  if (heldOut.length > 0) {
    const correct = heldOut.reduce((sum, s) => sum + s.correct, 0);
    const answered = heldOut.reduce((sum, s) => sum + s.answered, 0);
    const pct = answered > 0 ? ` (${((correct / answered) * 100).toFixed(1)}%)` : "";
    const missing = sets.length - heldOut.length;
    return `Held-out answer accuracy: ${correct} of ${answered} right${pct} across ${plural(heldOut.length, "question set", "question sets")}${missing ? `; ${missing} pending` : ""} (scores below).`;
  }
  const dev = sets.map((s) => s.dev).filter((x): x is TrustAnswerScore => Boolean(x));
  if (dev.length > 0) {
    const correct = dev.reduce((sum, s) => sum + s.correct, 0);
    const answered = dev.reduce((sum, s) => sum + s.answered, 0);
    const pct = answered > 0 ? ` (${((correct / answered) * 100).toFixed(1)}%)` : "";
    return `Benchmark answer accuracy: ${correct} of ${answered} right${pct} across ${plural(dev.length, "question set", "question sets")} (scores below); held-out check pending.`;
  }
  return "Answer benchmark accuracy has not been recorded on this server yet.";
}

function alertsSentence(on: number, off: number, unmeasured: number, total: number): string {
  if (total === 0) return "No alert types are set up.";
  const rest: string[] = [];
  if (off) rest.push(`${off} ${off === 1 ? "was" : "were"} checked by hand but ${off === 1 ? "has" : "have"} not passed yet`);
  if (unmeasured) rest.push(`${unmeasured} ${unmeasured === 1 ? "has" : "have"} not been checked yet`);
  return `${on} of the ${total} alert types ${on === 1 ? "is" : "are"} switched on${rest.length ? `; the rest stay off (${rest.join(", ")})` : ""}.`;
}

const CLASS_WORDS: Record<string, string> = { comms: "message text", identity: "personal fields", search: "search copies and indexes" };

/** The plaintext meter as progress toward 0 (a number, never an alarm). */
function plaintextSentence(p: TrustPlaintext | null | undefined): string | null {
  if (!p) return null;
  const target = `target ${p.target ?? 0}`;
  if (p.status === "not_run") return `Plaintext sensitive values: not counted yet; ${target}.`;
  if (p.status === "failed" || p.values == null) return `Plaintext sensitive values: the last count did not finish${p.why ? ` (${p.why})` : ""}; ${target}.`;
  const n = new Intl.NumberFormat("en-US");
  const parts = (p.by_class ?? []).filter((c) => c.values > 0).map((c) => `${CLASS_WORDS[c.data_class] ?? c.data_class} ${n.format(c.values)}`);
  const copies = p.copies ? `, plus ${plural(p.copies, "plaintext copy", "plaintext copies")} on disk` : "";
  const when = p.as_of ? `; counted ${eastern(p.as_of)}` : "";
  const part = p.status === "partial" ? " (some places not counted yet)" : "";
  return `Plaintext sensitive values: ${n.format(p.values)}${parts.length ? ` (${parts.join(", ")})` : ""}${copies}${part}; ${target}${when}.`;
}

function autopilotSentence(rows: AutopilotWorkflowRow[]): string {
  if (rows.length === 0) return "No Assist workflow is set up on this server yet.";
  const drafted = rows.filter((r) => r.draft).length;
  const live = rows.filter((r) => r.state === "live").length;
  if (!drafted && !live) return "Assist sends and changes nothing yet.";
  const parts: string[] = [];
  if (drafted) parts.push(`prepares drafts for a person to confirm in ${plural(drafted, "kind of work", "kinds of work")}`);
  if (live) parts.push(`acts on a person's approval in ${live}`);
  return `Assist ${parts.join(" and ")}; nothing goes out without that person's click.`;
}

function AlertRow({ a }: { a: TrustAlert }) {
  const under = a.percent != null && a.percent < 90;
  const note = cleanExecutiveNote(a.note);
  return (
    <tr className="align-top transition-colors duration-150 hover:bg-row-on/60">
      <td className="py-2.5 pr-4 text-fg">
        <span className="font-medium">{a.label}</span>
        {note.plain && <span className="mt-0.5 block text-[12px] leading-4 text-muted">{note.plain}</span>}
      </td>
      <td className="num px-3 py-2.5 text-right text-fg">{a.judged ?? "-"}</td>
      <td className="num px-3 py-2.5 text-right text-fg">{a.correct ?? "-"}</td>
      <td className={cn("num px-3 py-2.5 text-right font-medium", a.percent == null ? "text-muted" : under ? "text-risk" : "text-ok")}>
        {pctText(a.percent)}
      </td>
      <td className="num px-3 py-2.5 whitespace-nowrap text-muted max-sm:hidden">{a.measured_on ? (formatDate(a.measured_on, { short: true }) || a.measured_on) : ""}</td>
      <td className="py-2.5 pl-3 whitespace-nowrap">
        <span
          className={cn(
            "inline-flex items-center gap-1.5 text-[12px] font-medium",
            a.on ? "text-ok" : "text-muted",
          )}
        >
          {a.on ? <CheckCircle2 className="size-3.5 shrink-0" aria-hidden /> : <PauseCircle className="size-3.5 shrink-0" aria-hidden />}
          {a.on ? (a.home ? "On, Home" : "On") : "Off"}
        </span>
      </td>
    </tr>
  );
}

const problemFirst = (fresh: TrustFreshness[]) => {
  const bad = (f: TrustFreshness) => (!f.captured_at ? 0 : f.stale ? 1 : f.capture === "failed" ? 2 : 3);
  return [...fresh].sort((a, b) => bad(a) - bad(b));
};

type FreshFilter = "all" | "issues";

export default function DataHealthPage() {
  const { data: page, error, retry, at } = useRead<TrustPage>("/api/trust", (signal) => getTrust(signal));
  const [freshFilter, setFreshFilter] = useState<FreshFilter>("all");
  const [refreshing, setRefreshing] = useState(false);
  useEffect(() => {
    setRefreshing(false);
  }, [page, error, at]);
  const uniqueAlerts = useMemo(() => dedupeAlerts(page?.alerts ?? []), [page?.alerts]);
  const alerts = useMemo(() => {
    return {
      on: uniqueAlerts.filter((a) => a.on),
      off: uniqueAlerts.filter((a) => !a.on && a.judged != null),
      unmeasured: uniqueAlerts.filter((a) => a.judged == null),
    };
  }, [uniqueAlerts]);
  const refused = error instanceof ApiError && (error.status === 403 || error.status === 404);
  const fresh = useMemo(() => page?.freshness ?? [], [page?.freshness]);
  const rows = page?.autopilot ?? [];
  const orderedFresh = useMemo(() => problemFirst(fresh), [fresh]);
  const issueFresh = useMemo(() => orderedFresh.filter((f) => !f.captured_at || f.stale || f.capture === "failed"), [orderedFresh]);
  const staleOrUnreadCount = useMemo(() => orderedFresh.filter((f) => !f.captured_at || f.stale).length, [orderedFresh]);
  const visibleFresh = freshFilter === "issues" ? issueFresh : orderedFresh;
  const healthyCount = fresh.length - issueFresh.length;
  const alertRuleInfo = useMemo(() => cleanExecutiveAlertRule(page?.alert_rule), [page?.alert_rule]);
  const alertTechNotes = useMemo(() => {
    const out: { label: string; raw: string }[] = [];
    if (alertRuleInfo.technical) out.push({ label: "Rule definition", raw: alertRuleInfo.technical });
    for (const a of page?.alerts ?? []) {
      const n = cleanExecutiveNote(a.note);
      if (n.technical) out.push({ label: a.label, raw: n.technical });
    }
    return out;
  }, [alertRuleInfo.technical, page?.alerts]);

  const attention = useMemo(
    () =>
      issueFresh.map((f) => {
        const v = verdictOf(f);
        const name = sourceName(f.system);
        if (!f.captured_at) return `${name} has not been read yet.${v.why ? ` ${v.why}` : ""}`;
        if (f.stale) return `${name} is behind${v.why ? `: ${v.why}` : "."}`;
        return `${name}: ${v.why}`;
      }),
    [issueFresh],
  );

  return (
    <div className="flex min-h-0 flex-1 flex-col bg-bg">
      <Toolbar
        heading
        title="Admin"
        actions={
          !refused ? (
            <ToolbarButton
              onClick={() => {
                setRefreshing(true);
                retry();
              }}
              title="Refresh data health"
              aria-label="Refresh data health"
            >
              <RefreshCw className={cn("size-3.5", refreshing && "animate-spin")} strokeWidth={1.9} aria-hidden />
              <span className="max-sm:sr-only">Refresh</span>
            </ToolbarButton>
          ) : undefined
        }
      />
      <AdminSectionTabs />
      <PageIntro path="/data-health" className="mx-auto w-full max-w-[1360px] px-4 sm:px-6 lg:px-6" />
      {!refused && <StoredAge at={at} className="mx-auto w-full max-w-[1360px] px-4 pb-1 sm:px-6" />}
      <div className="mx-auto flex w-full max-w-[1360px] flex-col gap-9 overflow-y-auto px-4 py-6 sm:px-6" data-testid="data-health-page">
        {refused ? (
          <div className="rounded-[14px] border border-border/70 bg-bg/95 p-5 shadow-xs space-y-2.5">
            <p className="text-[14px] font-medium text-fg" data-testid="trust-refused">{plainError(new ApiError(403, "forbidden"))}</p>
            <p className="text-[13px] text-muted">
              System freshness, evaluation accuracy, and workflow gates are only visible to administrators and operations leads.
            </p>
            <div className="flex flex-wrap gap-3 pt-1 text-[13px]">
              <Link href="/" className="font-medium text-accent hover:underline">Open Home</Link>
              <Link href="/ask" className="text-muted hover:text-fg hover:underline">Ask a question</Link>
            </div>
          </div>
        ) : error ? (
          <LoadProblem message={plainError(error)} busy={noticeKind(error) === "busy"} onRetry={retry} />
        ) : !page ? (
          <Pending page label="Reading freshness, scores and switches" />
        ) : (
          <>
            <dl className="order-1 grid grid-cols-2 gap-px overflow-hidden rounded-[14px] border border-border/70 bg-border/60 shadow-xs sm:grid-cols-4">
              <div className="bg-bg px-5 py-3.5 tabular-nums">
                <dt className="text-[12px] font-medium text-muted">Systems up to date</dt>
                <dd className="mt-1 flex items-baseline gap-1.5">
                  <span
                    className={cn(
                      "text-[22px] leading-7 font-semibold tracking-[-0.02em]",
                      staleOrUnreadCount > 0 ? "text-late" : issueFresh.length > 0 ? "text-risk" : "text-ok",
                    )}
                  >
                    {fresh.length > 0 ? healthyCount : "-"}
                  </span>
                  {fresh.length > 0 && <span className="text-[12.5px] text-muted">of {fresh.length}</span>}
                </dd>
              </div>
              <div className="bg-bg px-5 py-3.5 tabular-nums">
                <dt className="text-[12px] font-medium text-muted">Alert types on</dt>
                <dd className="mt-1 flex items-baseline gap-1.5">
                  <span className="text-[22px] leading-7 font-semibold tracking-[-0.02em] text-fg">
                    {uniqueAlerts.length > 0 ? alerts.on.length : "-"}
                  </span>
                  {uniqueAlerts.length > 0 && <span className="text-[12.5px] text-muted">of {uniqueAlerts.length}</span>}
                </dd>
              </div>
              <div className="bg-bg px-5 py-3.5 tabular-nums">
                <dt className="text-[12px] font-medium text-muted">Assist workflows</dt>
                <dd className="mt-1 flex items-baseline gap-1.5">
                  <span className="text-[22px] leading-7 font-semibold tracking-[-0.02em] text-fg">{rows.length}</span>
                  <span className="text-[12.5px] text-muted">
                    {rows.filter((r) => r.state === "live").length > 0
                      ? `${rows.filter((r) => r.state === "live").length} live`
                      : `${rows.filter((r) => r.draft).length} drafting`}
                  </span>
                </dd>
              </div>
              <div className="bg-bg px-5 py-3.5 tabular-nums">
                <dt className="text-[12px] font-medium text-muted">Last checked</dt>
                <dd className="mt-1 text-[15px] leading-7 font-semibold text-fg">{eastern(page.checked_at) || "Just now"}</dd>
              </div>
            </dl>

            <section
              aria-labelledby="trust-attention"
              className="order-1 space-y-2.5 rounded-[14px] border border-border/70 bg-bg/95 p-5 shadow-xs"
            >
              <div className="flex flex-wrap items-center justify-between gap-2 border-b border-border pb-2">
                <div className="flex items-center gap-2">
                  {attention.length > 0 ? (
                    <CircleAlert className="size-4 shrink-0 text-late" aria-hidden />
                  ) : (
                    <CheckCircle2 className="size-4 shrink-0 text-ok" aria-hidden />
                  )}
                  <h2 id="trust-attention" className="text-[14px] font-semibold tracking-[-0.01em] text-fg">
                    {attention.length > 0 ? "Needs attention" : "System summary"}
                  </h2>
                </div>
                {page.checked_at && (
                  <p className="text-[12px] text-muted">Checked {eastern(page.checked_at)}.</p>
                )}
              </div>
              <ul className="space-y-1.5 text-[13.5px] leading-6 text-fg" data-testid="trust-summary">
                {attention.length === 0 ? <li>{sourcesSentence(fresh)}</li> : attention.map((l) => <li key={l}>{l}</li>)}
                <li className="text-muted">{answerSummarySentence(page.answers ?? [])}</li>
                <li className="text-muted">{alertsSentence(alerts.on.length, alerts.off.length, alerts.unmeasured.length, uniqueAlerts.length)}</li>
                {plaintextSentence(page.plaintext) && (
                  <li className="text-muted" data-testid="trust-plaintext">{plaintextSentence(page.plaintext)}</li>
                )}
              </ul>
              <div className="flex flex-wrap items-center gap-4 border-t border-border/60 pt-2.5 text-[12.5px]">
                <Link href="/ops" className="text-muted hover:text-fg hover:underline">
                  Operations status
                </Link>
                <Link href="/feedback" className="text-muted hover:text-fg hover:underline">
                  Feedback triage
                </Link>
                <Link href="/ask?q=Which+systems+or+records+need+data+cleanup+right+now" className="font-medium text-accent hover:underline">
                  Ask about data health
                </Link>
              </div>
            </section>

            <section
              aria-labelledby="trust-fresh"
              className="order-2 space-y-2 rounded-[14px] border border-border/70 bg-bg/95 p-5 shadow-xs"
            >
              <div className="flex flex-wrap items-center justify-between gap-2 border-b border-border pb-2">
                <h2 id="trust-fresh" className="text-[14px] font-semibold tracking-[-0.01em] text-fg">Is each system up to date?</h2>
                {issueFresh.length > 0 && (
                  <div
                    role="group"
                    aria-label="Filter systems"
                    className="inline-flex items-center gap-0.5 rounded-lg border border-border/80 bg-[var(--w-well)] p-0.5 text-[12.5px]"
                  >
                    <button
                      type="button"
                      aria-pressed={freshFilter === "all"}
                      onClick={() => setFreshFilter("all")}
                      className={cn(
                        "inline-flex h-7 items-center gap-1 rounded-md px-2.5 cursor-pointer transition-colors",
                        freshFilter === "all"
                          ? "bg-[var(--w-canvas)] font-medium text-fg shadow-xs"
                          : "text-muted hover:text-fg",
                      )}
                    >
                      All <span className="num text-muted">{fresh.length}</span>
                    </button>
                    <button
                      type="button"
                      aria-pressed={freshFilter === "issues"}
                      onClick={() => setFreshFilter("issues")}
                      className={cn(
                        "inline-flex h-7 items-center gap-1 rounded-md px-2.5 cursor-pointer transition-colors",
                        freshFilter === "issues"
                          ? "bg-[var(--w-canvas)] font-medium text-fg shadow-xs"
                          : "text-muted hover:text-fg",
                      )}
                    >
                      Needs attention <span className="num text-muted">{issueFresh.length}</span>
                    </button>
                  </div>
                )}
              </div>
              {fresh.length === 0 ? (
                <p className="py-3 text-[13.5px] text-muted">This server holds no capture ledger or served data to read.</p>
              ) : (
                <div className="overflow-x-auto">
                  <table className="w-full text-left text-[13.5px]" data-testid="trust-freshness">
                    <thead className="border-b border-border text-[12px] text-muted">
                      <tr>
                        <th className="py-2 pr-4 font-medium">Source</th>
                        <th className="px-3 py-2 font-medium">State</th>
                        <th className="px-3 py-2 font-medium">Last read</th>
                        <th className="py-2 pl-3 font-medium max-sm:hidden">Details</th>
                      </tr>
                    </thead>
                    <tbody className="divide-y divide-border/70">
                      {visibleFresh.map((f) => {
                        const v = verdictOf(f);
                        return (
                          <tr key={f.system} className="align-top transition-colors duration-150 hover:bg-row-on/60">
                            <td className="py-2.5 pr-4 font-medium text-fg">{sourceName(f.system)}</td>
                            <td className="px-3 py-2.5 whitespace-nowrap">
                              <span className={cn("inline-flex items-center gap-1.5 text-[12.5px] font-medium", v.tone)}>
                                {v.ok ? <CheckCircle2 className="size-3.5 shrink-0" aria-hidden /> : <CircleAlert className="size-3.5 shrink-0" aria-hidden />}
                                {v.word}
                              </span>
                            </td>
                            <td className="num px-3 py-2.5 whitespace-nowrap text-fg">
                              {f.captured_at
                                ? f.lag_seconds != null
                                  ? `${eastern(f.captured_at)} (${lagText(f.lag_seconds)} ago)`
                                  : eastern(f.captured_at)
                                : "-"}
                            </td>
                            <td className="py-2.5 pl-3 text-[12.5px] text-muted max-sm:hidden">{v.why}</td>
                          </tr>
                        );
                      })}
                    </tbody>
                  </table>
                </div>
              )}
            </section>

            <section
              aria-labelledby="trust-answers"
              className="order-4 space-y-3 rounded-[14px] border border-border/70 bg-bg/95 p-5 shadow-xs"
            >
              <div className="border-b border-border pb-2">
                <h2 id="trust-answers" className="text-[14px] font-semibold tracking-[-0.01em] text-fg">Are the answers right?</h2>
                <p className="mt-0.5 text-[12.5px] text-muted">Latest benchmark scores by question set. Held-out sets are reserved for independent verification.</p>
              </div>
              {(page.answers ?? []).length === 0 ? (
                <p className="py-2 text-[13.5px] text-muted" data-testid="trust-answers-empty">
                  No benchmark run has been recorded on this server yet.
                </p>
              ) : (
                <div className="overflow-x-auto">
                  <table className="w-full text-left text-[13.5px]" data-testid="trust-answers">
                    <thead className="border-b border-border text-[12px] text-muted">
                      <tr>
                        <th className="py-2 pr-4 font-medium">Question set</th>
                        <th className="px-3 py-2 font-medium">Development</th>
                        <th className="px-3 py-2 font-medium">Held-out</th>
                      </tr>
                    </thead>
                    <tbody className="divide-y divide-border/70">
                      {(page.answers ?? []).map((s) => (
                        <tr key={s.name} className="align-top transition-colors duration-150 hover:bg-row-on/60">
                          <td className="py-2.5 pr-4 font-medium text-fg">{questionSetLabel(s.name)}</td>
                          <Score s={s.dev} label="Development" />
                          <Score s={s.held_out} label="Held-out" />
                        </tr>
                      ))}
                    </tbody>
                  </table>
                </div>
              )}
              <details className="border-t border-border pt-3" data-testid="trust-answers-diagnostics">
                <summary className="cursor-pointer text-[12.5px] font-medium text-muted hover:text-fg">
                  Technical diagnostics (feedback, Ask run logs and gaps)
                </summary>
                <div className="mt-3">
                  <AnswersRight />
                </div>
              </details>
            </section>

            <section
              aria-labelledby="trust-autopilot"
              className="order-4 space-y-2.5 rounded-[14px] border border-border/70 bg-bg/95 p-5 shadow-xs"
            >
              <div className="border-b border-border pb-2">
                <h2 id="trust-autopilot" className="text-[14px] font-semibold tracking-[-0.01em] text-fg">What Assist may do</h2>
                <p className="mt-0.5 text-[13.5px] text-fg">{autopilotSentence(rows)}</p>
                <p className="mt-0.5 text-[12.5px] text-muted">
                  Practice score: replayed days the rules were tuned on.{" "}
                  {page.autopilot_gate
                    ? `Gate: at least ${page.autopilot_gate.need_judged} held-out items judged (fresh days, or past days never tuned on), ${page.autopilot_gate.need_percent}% or more right, before a workflow may act on approval.`
                    : "Gate: no workflow acts without explicit approval."}
                </p>
              </div>
              {rows.length === 0 ? (
                <p className="py-2 text-[13.5px] text-muted">
                  {page.autopilot_note && !/could not be read/i.test(page.autopilot_note)
                    ? page.autopilot_note
                    : "Workflow practice scores are not recorded on this server yet."}
                </p>
              ) : (
                <div className="overflow-x-auto">
                  <table className="w-full text-left text-[13.5px]" data-testid="trust-autopilot">
                    <thead className="border-b border-border text-[12px] text-muted">
                      <tr>
                        <th className="py-2 pr-4 font-medium">Workflow</th>
                        <th className="px-3 py-2 font-medium">For</th>
                        <th className="px-3 py-2 font-medium">Mode</th>
                        <th className="px-3 py-2 text-right font-medium">Practice</th>
                        <th className="py-2 pl-3 font-medium">
                          {page.autopilot_gate ? `Gate: held-out items at ≥${page.autopilot_gate.need_percent}%` : "Gate"}
                        </th>
                      </tr>
                    </thead>
                    <tbody className="divide-y divide-border/70">
                      {rows.map((r) => {
                        const shown = rowStateShown(r, false);
                        return (
                          <tr key={`${r.role}/${r.workflow}`} className="align-top transition-colors duration-150 hover:bg-row-on/60">
                            <td className="py-2.5 pr-4 font-medium text-fg">{workflowLabel(r.workflow)}</td>
                            <td className="px-3 py-2.5 text-muted">{whoOf(r)}</td>
                            <td className="px-3 py-2.5 whitespace-nowrap">
                              <span
                                className={cn(
                                  "inline-flex items-center gap-1.5 text-[12px] font-medium",
                                  r.draft
                                    ? "text-new"
                                    : shown.status === "ok"
                                      ? "text-ok"
                                      : "text-muted",
                                )}
                              >
                                {r.draft ? (
                                  <FileEdit className="size-3.5 shrink-0" aria-hidden />
                                ) : shown.status === "ok" ? (
                                  <CheckCircle2 className="size-3.5 shrink-0" aria-hidden />
                                ) : (
                                  <PauseCircle className="size-3.5 shrink-0" aria-hidden />
                                )}
                                {shown.label}
                              </span>
                            </td>
                            <td className="num px-3 py-2.5 text-right text-fg">
                              {r.dev ? pctText(r.dev.percent) : "-"}
                              {r.dev && <span className="block text-[12px] text-muted">{r.dev.matched} of {r.dev.judged}</span>}
                            </td>
                            <td className="num py-2.5 pl-3 text-[12.5px] text-muted">
                              {countdownText(r.countdown) ?? <span className="text-muted">not scored yet</span>}
                            </td>
                          </tr>
                        );
                      })}
                    </tbody>
                  </table>
                </div>
              )}
            </section>

            <section
              aria-labelledby="trust-alerts"
              className="order-4 space-y-2.5 rounded-[14px] border border-border/70 bg-bg/95 p-5 shadow-xs"
            >
              <div className="border-b border-border pb-2">
                <h2 id="trust-alerts" className="text-[14px] font-semibold tracking-[-0.01em] text-fg">Do the alerts get it right?</h2>
                {alertRuleInfo.plain && <p className="mt-0.5 text-[12.5px] leading-5 text-muted">{alertRuleInfo.plain}</p>}
              </div>
              <div className="overflow-x-auto">
                <table className="w-full text-left text-[13.5px]" data-testid="trust-alerts">
                  <thead className="border-b border-border text-[12px] text-muted">
                    <tr>
                      <th className="py-2 pr-4 font-medium">Alert</th>
                      <th className="px-3 py-2 text-right font-medium">Judged</th>
                      <th className="px-3 py-2 text-right font-medium">Right</th>
                      <th className="px-3 py-2 text-right font-medium">Right when shown</th>
                      <th className="px-3 py-2 font-medium max-sm:hidden">Checked</th>
                      <th className="py-2 pl-3 font-medium">Shown</th>
                    </tr>
                  </thead>
                  <tbody className="divide-y divide-border/70">
                    {[...alerts.on, ...alerts.off].map((a) => (
                      <AlertRow key={a.type} a={a} />
                    ))}
                  </tbody>
                </table>
              </div>
              {alerts.unmeasured.length > 0 && (
                <details className="border-t border-border pt-3 text-[13px]">
                  <summary className="cursor-pointer text-[12.5px] font-medium text-muted hover:text-fg">
                    {alerts.unmeasured.length} types not measured yet (off until hand-checked)
                  </summary>
                  <ul className="mt-2 divide-y divide-border/70">
                    {alerts.unmeasured.map((a) => {
                      const note = cleanExecutiveNote(a.note);
                      return (
                        <li key={a.type} className="py-2">
                          <span className="font-medium text-fg">{a.label}</span>
                          {note.plain && <span className="mt-0.5 block text-[12px] text-muted">{note.plain}</span>}
                        </li>
                      );
                    })}
                  </ul>
                </details>
              )}
              {alertTechNotes.length > 0 && (
                <details className="border-t border-border pt-3 text-[12.5px]" data-testid="trust-alerts-diagnostics">
                  <summary className="cursor-pointer font-medium text-muted hover:text-fg">
                    Technical diagnostics ({alertTechNotes.length})
                  </summary>
                  <ul className="mt-2 space-y-1.5 border-l border-border-strong pl-3 text-[12px] text-muted">
                    {alertTechNotes.map((item, idx) => (
                      <li key={`${item.label}-${idx}`}>
                        <span className="font-medium text-fg">{item.label}:</span> {item.raw}
                      </li>
                    ))}
                  </ul>
                </details>
              )}
            </section>

            <section
              aria-labelledby="trust-switches"
              className="order-4 space-y-2.5 rounded-[14px] border border-border/70 bg-bg/95 p-5 shadow-xs"
            >
              <div className="border-b border-border pb-2">
                <h2 id="trust-switches" className="text-[14px] font-semibold tracking-[-0.01em] text-fg">Switches for changing other systems</h2>
              </div>
              <div className="overflow-x-auto">
                <table className="w-full text-left text-[13.5px]" data-testid="trust-switches">
                  <tbody className="divide-y divide-border/70">
                    {(page.switches ?? []).map((s) => (
                      <tr key={s.system} className="transition-colors duration-150 hover:bg-row-on/60">
                        <td className="w-52 py-2.5 pr-4 font-medium text-fg">{s.system}</td>
                        <td className="w-28 px-3 py-2.5 whitespace-nowrap">
                          <span
                            className={cn(
                              "inline-flex items-center gap-1.5 text-[12px] font-medium",
                              s.state === "on" ? "text-ok" : "text-muted",
                            )}
                          >
                            {s.state === "on" ? <CheckCircle2 className="size-3.5 shrink-0" aria-hidden /> : <PauseCircle className="size-3.5 shrink-0" aria-hidden />}
                            {s.state === "on" ? "On" : s.state === "off" ? "Off" : "Read only"}
                          </span>
                        </td>
                        <td className="py-2.5 pl-3 text-[12.5px] text-muted">{s.words}</td>
                      </tr>
                    ))}
                  </tbody>
                </table>
              </div>
            </section>
          </>
        )}
        {!refused && (
          <section
            aria-labelledby="data-health-title"
            className="order-3 space-y-2 rounded-[14px] border border-border/70 bg-bg/95 p-5 shadow-xs"
            data-testid="data-health-records"
          >
            <DataHealthSection />
          </section>
        )}
      </div>
    </div>
  );
}
