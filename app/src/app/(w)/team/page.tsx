"use client";

import dynamic from "next/dynamic";
import Link from "next/link";
import { RefreshCw } from "@/lib/icons";
import { useSearchParams } from "next/navigation";
import { Suspense, useEffect, useRef, useState } from "react";
import { cn } from "@/lib/cn";
import { useAuth } from "@/components/auth";
import { hasTeamGrant } from "@/components/shell-access";
import { LoadProblem } from "@/components/ui/notice";
import { SafeBoundary } from "@/components/ui/safe-boundary";
import { Pending } from "@/components/ui/skeleton";
import { Toolbar, ToolbarButton } from "@/components/ui/toolbar";
import { PageIntro } from "@/components/ui/page-intro";
import { TeamDashboard } from "@/components/team/dashboard";
import { fastLazy } from "@/lib/fast-lazy";
import { getLabour, getTeam } from "@/lib/api";
import { useRead } from "@/lib/use-read";
import { StoredAge } from "@/components/ui/stored-age";
import { ApiError, noticeKind, plainError } from "@/lib/errors";
import type { LabourPage, TeamView } from "@/lib/types";

const LabourView = fastLazy(
  () => import("@/components/labour-view").then((m) => m.LabourView),
  () => <Pending label="Loading labour hours" />,
);
const TeamApprovals = fastLazy(
  () => import("@/components/team/approvals").then((m) => m.TeamApprovals),
  () => <Pending label="Loading approvals" />,
);
const WorkloadSection = fastLazy(
  () => import("@/components/team/workload").then((m) => m.WorkloadSection),
  () => <Pending label="Loading workload" />,
);
const WhoDoesWhatSection = fastLazy(
  () => import("@/components/team/who-does-what").then((m) => m.WhoDoesWhatSection),
  () => <Pending label="Reading the RACI matrix" />,
);
const TimeSavedPanel = fastLazy(
  () => import("@/components/time-saved").then((m) => m.TimeSavedPanel),
  () => <Pending label="Loading time saved" />,
);

/** A read of `key` (its API path) drawn from the kept reads, read again behind it. */
function useLoad<T>(key: string, load: (s: AbortSignal) => Promise<T>, on: boolean) {
  return useRead<T>(key, load, on);
}

/** Team: each person's activity across systems and open work (everyone for the owner and the
 * named Team readers, else only your own row: the server decides), what waits on other people
 * (approvals) for a reader with a team grant and, for a reader with the hr or ops-management
 * grant, labour hours. */
function TeamContent() {
  const params = useSearchParams();
  const { state } = useAuth();
  const me = state.status === "signed-in" ? state.me : null;
  const team = hasTeamGrant(me);
  // leadership only (owner 12-02): the server refuses every Team read to anyone else
  const leader = !!me?.team_leader;
  const people = useLoad<TeamView>("/api/team", (s) => getTeam(s), leader);
  const labour = useLoad<LabourPage>("/api/labour", (s) => getLabour(s), !!me);
  const [refreshing, setRefreshing] = useState(false);
  useEffect(() => {
    setRefreshing(false);
  }, [people.data, people.error, people.at, labour.data, labour.error]);
  const peopleRefused = people.error instanceof ApiError && (people.error.status === 403 || people.error.status === 404);
  const labourOn = !!labour.data && labour.data.state !== "not_granted";
  // /labour lands on #labour: a reader without the grant is told so there, never left on Team
  // wondering where the hours went (nobody else sees a word about labour)
  const [hash, setHash] = useState("");
  const person = params?.get("person") ?? "";
  const contentRef = useRef<HTMLDivElement | null>(null);
  useEffect(() => {
    const read = () => {
      setHash(window.location.hash);
    };
    read();
    window.addEventListener("hashchange", read);
    return () => window.removeEventListener("hashchange", read);
  }, []);
  const settled = !!me && (!leader || !!people.data || !!people.error) && (!!labour.data || !!labour.error || !labourOn);
  useEffect(() => {
    if (!hash || !me) return;
    const id = hash.slice(1);
    if (!id) return;
    let dead = false;
    let userMoved = false;
    let raf = 0;
    const timers: ReturnType<typeof setTimeout>[] = [];
    const main = document.getElementById("wmain");
    const stopForUser = () => { userMoved = true; };
    const onKey = (e: KeyboardEvent) => {
      if (["ArrowDown", "ArrowUp", "PageDown", "PageUp", "Home", "End", " "].includes(e.key)) {
        userMoved = true;
      }
    };
    main?.addEventListener("wheel", stopForUser, { passive: true });
    main?.addEventListener("touchstart", stopForUser, { passive: true });
    main?.addEventListener("pointerdown", stopForUser, { passive: true });
    window.addEventListener("keydown", onKey);
    const align = () => {
      if (dead || userMoved) return;
      const el = document.getElementById(id);
      if (!el) return;
      const scroller = document.getElementById("wmain");
      if (scroller && scroller.contains(el)) {
        const mainRect = scroller.getBoundingClientRect();
        const elRect = el.getBoundingClientRect();
        const targetTop = Math.max(0, Math.round(elRect.top - mainRect.top + scroller.scrollTop - 84));
        if (Math.abs(scroller.scrollTop - targetTop) > 2) {
          scroller.scrollTop = targetTop;
        }
        if (window.scrollY !== 0) window.scrollTo(0, 0);
      } else if (typeof el.scrollIntoView === "function") {
        el.scrollIntoView({ behavior: "auto", block: "start" });
      }
    };
    const scheduleAlign = () => {
      if (dead || userMoved || raf) return;
      raf = requestAnimationFrame(() => {
        raf = 0;
        align();
      });
    };
    scheduleAlign();
    const ro = typeof ResizeObserver !== "undefined" && contentRef.current
      ? new ResizeObserver(() => scheduleAlign())
      : null;
    if (ro && contentRef.current) ro.observe(contentRef.current);
    // Re-check as async sections (Workload, Planner, Approvals, Labour) finish rendering, then release observer.
    for (const delay of [80, 220, 500, 950, 1500]) {
      timers.push(setTimeout(scheduleAlign, delay));
    }
    timers.push(setTimeout(() => { ro?.disconnect(); }, 2200));
    return () => {
      dead = true;
      if (raf) cancelAnimationFrame(raf);
      for (const t of timers) clearTimeout(t);
      ro?.disconnect();
      main?.removeEventListener("wheel", stopForUser);
      main?.removeEventListener("touchstart", stopForUser);
      main?.removeEventListener("pointerdown", stopForUser);
      window.removeEventListener("keydown", onKey);
    };
  }, [hash, me, settled, team, labourOn]);
  const labourRefused =
    (labour.data?.state === "not_granted" || (labour.error instanceof ApiError && (labour.error.status === 403 || labour.error.status === 404))) && hash === "#labour";
  const heading = people.data?.scope === "self" ? "Your activity" : "People";
  // the pinned "Approvals" (/team#approvals) opens on the approvals: the section comes first,
  // above the people table (the browser's own jump to #approvals fires before it is drawn)
  const approvalsFirst = team && hash === "#approvals";
  const cardCls = "relative isolate overflow-hidden scroll-mt-20 space-y-3 rounded-[14px] border border-border/70 bg-bg p-5 shadow-xs";
  const approvals = (
    <section
      id="approvals"
      aria-labelledby="approvals-title"
      className={cardCls}
      data-testid="team-approvals"
    >
      <h2 id="approvals-title" className="text-[15px] font-semibold tracking-[-0.015em] text-fg">Approvals waiting on others</h2>
      <TeamApprovals />
    </section>
  );
  return (
    <div className="flex min-h-0 flex-1 flex-col bg-bg">
      <Toolbar
        heading
        title="Team"
        actions={
          me ? (
            <ToolbarButton
              onClick={() => {
                setRefreshing(true);
                people.retry();
                labour.retry();
              }}
              title="Refresh team activity"
              aria-label="Refresh team activity"
            >
              <RefreshCw className={cn("size-3.5", refreshing && "animate-spin")} strokeWidth={1.9} aria-hidden />
              <span className="max-sm:sr-only">Refresh</span>
            </ToolbarButton>
          ) : undefined
        }
      />
      <PageIntro path="/team" className="mx-auto w-full max-w-[1360px] px-4 sm:px-6 lg:px-6" />
      <StoredAge at={people.at} className="mx-auto w-full max-w-[1360px] px-4 pb-1 sm:px-6" />
      <div ref={contentRef} className="mx-auto w-full max-w-[1360px] space-y-6 px-4 py-5 sm:px-6">
        {!me ? <Pending page label="Checking your access" /> : null}
        {me && !me.team_leader ? (
          <section className={cardCls} data-testid="team-leadership-only">
            <h2 className="text-[15px] font-semibold tracking-[-0.015em] text-fg">Team</h2>
            <p className="text-[13px] text-muted">Who does what is open to everyone; the rest of the Team page is open to the company&apos;s leadership only.</p>
          </section>
        ) : null}
        {approvalsFirst && approvals}
        {me && leader && (
          <section
            id="people"
            aria-labelledby="people-title"
            className={cardCls}
          >
            <h2
              id="people-title"
              className={heading === "People" ? "sr-only" : "text-[15px] font-semibold tracking-[-0.015em] text-fg"}
            >
              {heading}
            </h2>
            {peopleRefused ? (
              <div className="space-y-2 py-1" data-testid="team-refused">
                <p className="text-[14px] font-medium text-fg">{plainError(people.error)}</p>
                <p className="text-[13px] text-muted">
                  The Team page is open to the company&apos;s leadership only.
                </p>
                <div className="flex flex-wrap gap-3 text-[13px]">
                  <Link href="/" className="font-medium text-accent hover:underline">Open Home</Link>
                  <Link href="/ask" className="text-muted hover:text-fg hover:underline">Ask a question</Link>
                </div>
              </div>
            ) : people.error ? (
              <LoadProblem message={plainError(people.error)} busy={noticeKind(people.error) === "busy"} onRetry={people.retry} />
            ) : people.data ? (
              <TeamDashboard data={people.data} person={person} onAsked={people.retry} />
            ) : (
              <Pending label="Counting activity" />
            )}
          </section>
        )}
        {me && leader && (
          <section
            id="workload"
            aria-labelledby="workload-title"
            className={cardCls}
          >
            <h2 id="workload-title" className="text-[15px] font-semibold tracking-[-0.015em] text-fg">Workload</h2>
            <WorkloadSection owner={!!me.owner} />
          </section>
        )}
        {me && (
          <section
            id="who-does-what"
            aria-labelledby="who-does-what-title"
            className={cardCls}
          >
            <h2 id="who-does-what-title" className="text-[15px] font-semibold tracking-[-0.015em] text-fg">Who does what</h2>
            <SafeBoundary label="Who does what">
              <WhoDoesWhatSection />
            </SafeBoundary>
          </section>
        )}
        {me && leader && (
          <section
            id="time-saved"
            aria-label="Time saved"
            className="relative isolate overflow-hidden scroll-mt-20 rounded-[14px] border border-border/70 bg-bg p-5 shadow-xs"
          >
            <SafeBoundary label="Time saved">
              <TimeSavedPanel everyone={!!me.owner} />
            </SafeBoundary>
          </section>
        )}
        {team && !approvalsFirst && approvals}
        {labourOn && labour.data && (
          <section
            id="labour"
            aria-labelledby="labour-title"
            className={cardCls}
            data-testid="team-labour"
          >
            <h2 id="labour-title" className="text-[15px] font-semibold tracking-[-0.015em] text-fg">Labour hours</h2>
            <LabourView page={labour.data} />
          </section>
        )}
        {labourRefused && (
          <section id="labour" aria-labelledby="labour-title" className="relative isolate max-w-2xl overflow-hidden scroll-mt-20 space-y-2 rounded-[14px] border border-border/70 bg-bg p-5 shadow-xs" data-testid="team-labour-refused">
            <h2 id="labour-title" className="text-[15px] font-semibold tracking-[-0.015em] text-fg">Labour hours</h2>
            <p className="text-[13px] leading-5 text-muted">
              Labour hours by department are open to readers with the HR or operations-management grant, which you don&apos;t have. Ask the owner if you need them.
            </p>
          </section>
        )}
        {labour.error && !(labour.error instanceof ApiError && (labour.error.status === 403 || labour.error.status === 404)) ? (
          <section aria-labelledby="labour-title" className="relative isolate max-w-3xl overflow-hidden space-y-3 rounded-[14px] border border-border/70 bg-bg p-5 shadow-xs">
            <h2 id="labour-title" className="text-[15px] font-semibold tracking-[-0.015em] text-fg">Labour hours</h2>
            <LoadProblem message={plainError(labour.error)} onRetry={labour.retry} />
          </section>
        ) : null}
      </div>
    </div>
  );
}

export default function TeamPage() {
  return (
    <Suspense>
      <TeamContent />
    </Suspense>
  );
}
