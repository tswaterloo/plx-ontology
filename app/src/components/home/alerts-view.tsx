"use client";

import { ALERTS_HREF, useHash } from "@/components/nav-hash";
import { Loader2, RefreshCw } from "@/lib/icons";
import { Pending } from "@/components/ui/skeleton";
import { EmptyState } from "@/components/ui/empty-state";
import { AlertKindsSection, DataHealthSection } from "@/components/watching/alert-kinds";
import { AlertFeed, FiredKind, firedKinds } from "@/components/watching/fired";
import Link from "next/link";
import { useCallback, useEffect, useMemo, useRef, useState } from "react";
import { LoadProblem } from "@/components/ui/notice";
import { SidebarPinButton } from "@/components/ui/sidebar-pin-button";
import { Toolbar, ToolbarButton } from "@/components/ui/toolbar";
import { PageIntro } from "@/components/ui/page-intro";
import { compileRule, createRule, deleteRule, getAlertKinds, getBriefing, getWatchlist, markAlertsRead, setFollowing } from "@/lib/api";
import { ruleParams } from "@/lib/rule-params";
import { cn } from "@/lib/cn";
import { ApiError, noticeKind, plainError } from "@/lib/errors";
import { objectHref, typeLabel } from "@/lib/format";
import type { AlertKinds, Briefing, Watchlist, WatchRuleDraft } from "@/lib/types";

/** A work role (team snapshot key) and the alert-type role codes (alert_kinds.json) it reads. */
const ROLE_ALERT_CODES: Record<string, string[]> = {
  purchasing: ["PROC"],
  customer_service: ["CS", "SALES", "ACCTMGMT"],
  quality: ["QUALITY", "QA", "QC"],
  production_planning: ["PROD", "WH"],
  finance: ["FIN"],
  receivables: ["FIN"],
  payables: ["FIN"],
  rnd: ["RND"],
};
const ROLE_WORDS: Record<string, string> = {
  purchasing: "purchasing", customer_service: "customer service", quality: "quality", production_planning: "production planning",
  finance: "finance", receivables: "finance", payables: "finance", rnd: "R&D",
};

const EXAMPLES = ["Tell me when any order over $50k slips", "Alert me if a supplier is late twice in a month", "Tell me when a duplicate supplier invoice over $10k is found"];

function said(err: unknown): string {
  return err instanceof ApiError && err.detail && err.status < 500 ? err.detail : plainError(err);
}

/** Shown when the server could not read some of the reader's alerts (Watchlist.complete false). */
const ALERTS_SHORT = "Some of your alerts couldn't be read just now, so this list may be missing some. Try again in a minute.";

/** Shown when the briefing answered but could not count what fired (status other than "read"). */
const BRIEFING_UNREAD = "What fired couldn't be counted just now. Try again in a minute.";

/** Home's Alerts tab (was Watching, /watching): what fired first (per alert kind, its count, what is new and its records;
 * then your rules' and follows' alerts by day), with your rules, follows and the alert
 * kinds' standing in the rail. */
export function AlertsView() {
  const [data, setData] = useState<Watchlist | null>(null);
  const [problem, setProblem] = useState<unknown>(null);
  const [text, setText] = useState("");
  const [draft, setDraft] = useState<WatchRuleDraft | null>(null);
  const [refused, setRefused] = useState<string | null>(null);
  const [busy, setBusy] = useState(false);
  const [markingRead, setMarkingRead] = useState(false);
  const [deleting, setDeleting] = useState<string | null>(null);
  const [unfollowing, setUnfollowing] = useState<string | null>(null);
  const [followError, setFollowError] = useState<string | null>(null);

  const load = useCallback(() => {
    setProblem(null);
    getWatchlist().then(setData, setProblem);
  }, []);
  useEffect(load, [load]);
  const [reg, setReg] = useState<AlertKinds | null>(null);
  const [briefing, setBriefing] = useState<Briefing | null>(null);
  const [kindsError, setKindsError] = useState<unknown>(null);
  const [briefingError, setBriefingError] = useState<unknown>(null);
  const [round, setRound] = useState(0);
  const retryKinds = useCallback(() => setRound((n) => n + 1), []);
  useEffect(() => {
    const ctl = new AbortController();
    setKindsError(null);
    setBriefingError(null);
    getAlertKinds(ctl.signal).then(setReg, (e) => !ctl.signal.aborted && setKindsError(e));
    // what fired and data health are counted from the briefing: its failure is said, with a retry
    getBriefing(ctl.signal).then(setBriefing, (e) => !ctl.signal.aborted && setBriefingError(e));
    return () => ctl.abort();
  }, [round]);
  // ?for=<role>: the alerts for one role (a pinned "Supplier issues" is ?for=purchasing)
  const [forRole, setForRole] = useState<string | null>(null);
  useEffect(() => setForRole(new URLSearchParams(window.location.search).get("for")), []);
  const codes = forRole ? ROLE_ALERT_CODES[forRole] : undefined;
  // two tabs on one page: Alerts (no fragment) and Data health (#data-health). Records to fix
  // (data-health kinds) are counted and listed on their own tab only, never again under Alerts.
  const health = useHash() === "#data-health";
  const healthKinds = useMemo(() => new Set((reg?.kinds ?? []).filter((k) => k.surface === "data_health").map((k) => k.kind)), [reg]);
  const fired = useMemo(() => {
    if (!reg) return firedKinds(reg, briefing);
    const types = reg.types.filter((t) => !healthKinds.has(t.kind) && (!codes || (t.roles ?? []).some((r) => codes.includes(r))));
    return firedKinds({ ...reg, kinds: reg.kinds.filter((k) => !healthKinds.has(k.kind)), types }, briefing);
  }, [reg, briefing, codes, healthKinds]);
  const healthTypes = new Set((reg?.types ?? []).filter((t) => healthKinds.has(t.kind)).map((t) => t.type));
  const healthGroups = briefing?.status === "read" ? (briefing.groups ?? []).filter((g) => healthTypes.has(g.event_type)) : [];
  const healthCount = healthGroups.reduce((n, g) => n + g.count, 0);
  const panelError = kindsError ?? briefingError;
  const ruleInput = useRef<HTMLInputElement>(null);

  const run = async (fn: () => Promise<unknown>) => {
    setBusy(true);
    setRefused(null);
    try {
      await fn();
    } catch (err) {
      setRefused(said(err));
    } finally {
      setBusy(false);
    }
  };
  const preview = () => run(async () => setDraft(await compileRule(text.trim())));
  const confirm = () =>
    run(async () => {
      if (!draft) return;
      await createRule(draft);
      setDraft(null);
      setText("");
      load();
    });
  const unread = (data?.alerts ?? []).filter((a) => !a.read).map((a) => a.alert_id);

  const alertsPinHref = forRole ? `/?show=alerts&for=${encodeURIComponent(forRole)}` : "/?show=alerts";
  const alertsPinLabel = forRole && ROLE_WORDS[forRole] ? `Alerts · ${ROLE_WORDS[forRole]}` : "Alerts";

  return (
    <div className="flex min-h-0 flex-1 flex-col bg-list">
      <Toolbar
        pin={false}
        heading
        parent={{ label: "Home", href: "/" }}
        title={
          <>
            Alerts
            {data && data.unread > 0 && <>{" "}<span className="ml-1 text-[13px] font-normal num text-faint">{data.unread} new</span></>}
          </>
        }
        actions={
          <>
            <SidebarPinButton
              id={`view:${alertsPinHref}`}
              label={alertsPinLabel}
              href={alertsPinHref}
              kind="view"
              compact
              testId="pin-alerts-view"
            />
            <ToolbarButton
              onClick={() => {
                load();
                retryKinds();
              }}
              title="Refresh alerts"
              aria-label="Refresh alerts"
            >
              <RefreshCw aria-hidden />
              <span className="max-sm:sr-only">Refresh</span>
            </ToolbarButton>
            {unread.length > 0 && (
              <ToolbarButton
                disabled={busy || markingRead}
                onClick={async () => {
                  setMarkingRead(true);
                  try {
                    await run(async () => {
                      await markAlertsRead(unread);
                      load();
                    });
                  } finally {
                    setMarkingRead(false);
                  }
                }}
              >
                {markingRead && <Loader2 className="animate-spin" aria-hidden />}
                {markingRead ? "Marking" : "Mark all read"}
              </ToolbarButton>
            )}
            {data?.configured !== false && (
              <ToolbarButton
                primary
                className="dark:bg-surface"
                onClick={() => {
                  ruleInput.current?.scrollIntoView({ behavior: "smooth", block: "center" });
                  ruleInput.current?.focus();
                }}
              >
                New rule
              </ToolbarButton>
            )}
          </>
        }
      />
      <PageIntro path="/?show=alerts" />
      <div className="w-full overflow-y-auto px-6 py-5">
        {problem ? <LoadProblem message={plainError(problem)} onRetry={load} /> : null}
        {data && !data.configured && <EmptyState title="Watchlists are off on this server." />}
        {health ? (
          <div className="max-w-4xl">
            <DataHealthSection />
          </div>
        ) : (
        <>
        {/* only counters with something in them; a counter still being read shows a dot, never a 0 */}
        <div className="flex flex-wrap items-end gap-x-10 gap-y-3 border-b border-border pb-4" data-testid="watching-figures">
          {(
            [
              ["Firing now", briefing?.status === "read" && reg ? briefing.count - healthCount : null, ""],
              ["New since your visit", briefing?.status === "read" && reg ? briefing.new_since_visit - healthGroups.reduce((n, g) => n + g.new_since_visit, 0) : null, "text-accent"],
              ["From your rules and follows", data ? data.alerts.length : null, ""],
              ["Following", data ? data.follows.length : null, ""],
            ] as const
          )
            .filter(([, v]) => v !== 0)
            .map(([k, v, tone]) => (
            <div key={k}>
              <p className="text-[12px] text-muted">{k}</p>
              <p className={cn("num text-[19px] leading-6", typeof v === "number" && v > 0 && tone)}>{v ?? "·"}</p>
            </div>
          ))}
        </div>
        <div className="grid gap-10 pt-5 lg:grid-cols-[minmax(0,1fr)_320px]">
          <div className="min-w-0 space-y-8">
            <section aria-labelledby="fired-title">
              <h2 id="fired-title" className="text-[15px] font-semibold">What fired</h2>
              {codes && forRole && (
                <p className="mt-0.5 text-[12px] text-muted" data-testid="fired-for">
                  The {ROLE_WORDS[forRole]} alerts only.{" "}
                  <Link href={ALERTS_HREF} prefetch={false} onClick={() => setForRole(null)} className="font-medium text-fg underline underline-offset-2 hover:no-underline">
                    Show every alert
                  </Link>
                </p>
              )}
              {panelError ? (
                <LoadProblem message={plainError(panelError)} busy={noticeKind(panelError) === "busy"} onRetry={retryKinds} />
              ) : !reg || !briefing ? (
                <Pending label="Reading what fired" />
              ) : briefing.status !== "read" ? (
                <LoadProblem message={BRIEFING_UNREAD} onRetry={retryKinds} />
              ) : fired.length === 0 ? (
                <p className="mt-1 text-[13px] text-muted">Nothing fired on the alert kinds you can see.</p>
              ) : (
                <div className="divide-y divide-border">{fired.map((f) => <FiredKind key={f.kind} f={f} />)}</div>
              )}
            </section>
            {data?.configured !== false && (
              <section aria-labelledby="rule-alerts">
                <h2 id="rule-alerts" className="mb-1 text-[15px] font-semibold">From your rules and follows</h2>
                {data && data.complete === false && <LoadProblem message={ALERTS_SHORT} onRetry={load} className="mb-2" />}
                {!data ? problem ? <p className="text-[13px] text-muted">Not loaded: see the note above.</p> : <Pending label="Reading your alerts" /> : data.alerts.length === 0 ? (data.complete === false ? null : <p className="text-[13px] text-muted">None yet. A rule or a follow shows its changes here.</p>) : <AlertFeed alerts={data.alerts} />}
              </section>
            )}
          </div>
          <aside className="space-y-8 lg:border-l lg:border-border lg:pl-6">
            {data?.configured !== false && (
            <>
        <section aria-labelledby="new-rule" className="space-y-3">
          <h2 id="new-rule" className="text-[11px] font-semibold tracking-[0.04em] text-muted uppercase">New alert rule</h2>
          <p className="text-[12px] text-muted">In plain words. You see what it will do before it is kept; it reads only what you may read.</p>
          <div className="flex flex-col gap-2">
            <input
              ref={ruleInput}
              aria-label="Alert rule in plain words"
              value={text}
              maxLength={300}
              onChange={(e) => { setText(e.target.value); setDraft(null); }}
              onKeyDown={(e) => { if (e.key === "Enter" && text.trim()) preview(); }}
              placeholder={EXAMPLES[0]}
              className="h-9 min-w-0 shrink-0 rounded-md border border-border-strong bg-bg px-3 text-[13px] text-fg outline-none focus:border-accent dark:bg-surface"
            />
            <button type="button" disabled={busy || !text.trim()} onClick={preview} className="h-8 self-start rounded-md border border-border bg-bg px-3 text-[13px] font-medium text-fg hover:border-border-strong hover:bg-hover dark:bg-surface cursor-pointer disabled:opacity-50">
              {busy && !draft ? "Checking" : "Check"}
            </button>
          </div>
          <div className="space-y-1.5 text-[12px] text-faint">
            <p>For example:</p>
            <div className="flex flex-wrap gap-1.5">
              {EXAMPLES.map((ex) => (
                <button
                  key={ex}
                  type="button"
                  className="rounded-md border border-border/70 bg-bg/70 px-2 py-1 text-left text-[11.5px] leading-snug text-muted transition-colors hover:border-border-strong hover:bg-hover hover:text-fg cursor-pointer"
                  onClick={() => { setText(ex); setDraft(null); }}
                >
                  “{ex}”
                </button>
              ))}
            </div>
          </div>
          {refused && <p role="alert" className="text-[13px] text-late">{refused}</p>}
          {draft && (
            <div className="space-y-2 rounded-lg border border-border p-3">
              <p className="text-[13px] font-medium">{draft.description}</p>
              <dl aria-label="Rule conditions" className="grid grid-cols-[auto_1fr] gap-x-3 gap-y-0.5 text-[12px]">
                {ruleParams(draft.spec).map((p) => (
                  <div key={p.name} className="contents"><dt className="text-muted">{p.name}</dt><dd>{p.value}</dd></div>
                ))}
              </dl>
              {draft.markings.length > 0 && <p className="text-[12px] text-muted">Reads {draft.markings.join(", ")} figures: only people cleared for them can set it or see its alerts.</p>}
              <div className="flex flex-col gap-2">
                <button
                  type="button"
                  disabled={busy}
                  onClick={confirm}
                  className="inline-flex h-8 items-center justify-center gap-1.5 rounded-lg bg-[color-mix(in_srgb,var(--fg)_8%,transparent)] px-3 text-[13px] font-medium transition-colors hover:bg-[color-mix(in_srgb,var(--fg)_12%,transparent)] disabled:pointer-events-none disabled:opacity-50 cursor-pointer"
                >
                  {busy && <Loader2 className="size-3.5 animate-spin" aria-hidden />}
                  {busy ? "Saving" : "Keep this rule"}
                </button>
                <button type="button" disabled={busy} onClick={() => setDraft(null)} className="h-8 rounded-lg px-3 text-[13px] text-muted transition-colors hover:bg-hover hover:text-fg disabled:opacity-50 cursor-pointer">
                  Cancel
                </button>
              </div>
            </div>
          )}
        </section>

        {(data || !problem) && (
        <>
        <section aria-labelledby="rules" className="space-y-1" hidden={!data}>
          <h2 id="rules" className="text-[11px] font-semibold tracking-[0.04em] text-muted uppercase">Your rules</h2>
          {data && data.rules.length === 0 && <EmptyState title="No rules yet." />}
          <ul className="divide-y divide-border">
            {(data?.rules ?? []).map((r) => (
              <li key={r.rule_id} className="flex items-start gap-3 py-2.5">
                <div className="min-w-0 flex-1">
                  <p className="text-[13px] text-fg">{r.text}</p>
                  <p className="text-[12px] text-muted">{r.description}{r.state !== "active" ? ` (${r.state}${r.note ? `: ${r.note}` : ""})` : r.watching_since ? "" : " (starts with the next update)"}</p>
                </div>
                {deleting === r.rule_id ? (
                  <span className="flex shrink-0 items-center gap-1">
                    <button type="button" disabled={busy} className="h-7 rounded-md px-2 text-[12px] font-medium text-fg hover:bg-hover cursor-pointer" onClick={() => run(async () => { await deleteRule(r.rule_id); setDeleting(null); load(); })}>
                      Delete this rule
                    </button>
                    <button type="button" className="h-7 rounded-md px-2 text-[12px] text-muted hover:bg-hover cursor-pointer" onClick={() => setDeleting(null)}>
                      Keep
                    </button>
                  </span>
                ) : (
                  <button type="button" className="h-7 rounded-md px-2 text-[12px] text-muted hover:bg-hover cursor-pointer" onClick={() => setDeleting(r.rule_id)}>
                    Delete
                  </button>
                )}
              </li>
            ))}
          </ul>
        </section>

        <section aria-labelledby="follows" className="space-y-1" hidden={!data}>
          <h2 id="follows" className="text-[11px] font-semibold tracking-[0.04em] text-muted uppercase">Following</h2>
          {followError && <p role="alert" className="text-[12px] text-late">{followError}</p>}
          {data && data.follows.length === 0 && <p className="text-[13px] text-muted">Use Follow on any record page.</p>}
          <ul className="divide-y divide-border">
            {(data?.follows ?? []).map((f) => {
              const removing = unfollowing === f.object_id;
              return (
                <li key={f.object_id} className="flex items-center gap-3 py-2.5">
                  <div className="min-w-0 flex-1 text-[13px]">
                    {f.readable && f.object_type ? <Link href={objectHref(f.object_type, f.object_id)} prefetch={false} className="truncate hover:underline">{f.label ?? typeLabel(f.object_type)}</Link> : <span className="text-muted">A record you can no longer open</span>}
                  </div>
                  <button
                    type="button"
                    disabled={busy || removing}
                    className="inline-flex h-7 items-center gap-1 rounded-md px-2 text-[12px] text-muted transition-colors hover:bg-hover hover:text-fg disabled:pointer-events-none disabled:opacity-50 cursor-pointer"
                    onClick={async () => {
                      setUnfollowing(f.object_id);
                      setFollowError(null);
                      try {
                        await setFollowing(f.object_id, false);
                        load();
                      } catch (err) {
                        setFollowError(said(err));
                      } finally {
                        setUnfollowing(null);
                      }
                    }}
                  >
                    {removing && <Loader2 className="size-3 animate-spin" aria-hidden />}
                    {removing ? "Removing" : "Unfollow"}
                  </button>
                </li>
              );
            })}
          </ul>
        </section>
        </>
        )}
            </>
            )}
            {/* a failed read is said once, under What fired */}
            {!kindsError && <AlertKindsSection compact data={{ reg, briefing, error: kindsError, retry: retryKinds }} />}
          </aside>
        </div>
        </>
        )}
      </div>
    </div>
  );
}
