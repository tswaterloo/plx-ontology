"use client";

import Link from "next/link";
import { usePathname, useSearchParams } from "next/navigation";
import type { ViewingAs } from "@/lib/view-as";

/** Routes the server's read-only View-As mode (operator_api/view_as.py) actually serves: Home
 *  (including alerts & late POs), Assist (inbox, jobs, workflows & switches), Insights, Meetings,
 *  read-only record/order/account pages, Data health, and Help.
 *  Every other page gets a clear notice instead of firing 403 Forbidden reads. */
const VIEW_AS_ASSIST_TABS = new Set(["overview", "ready", "waiting", "replies", "tasks", "working", "done", "history", "workflows", "switches", "automations", "memory", "log"]);

export function isAllowedInViewAs(path: string, tab: string | null): boolean {
  if (
    path === "/" ||
    path === "/help" ||
    path === "/insights" ||
    path === "/order" ||
    path === "/account" ||
    path === "/data-health" ||
    path === "/preview/work" ||
    path.startsWith("/po/") ||
    path === "/source" ||
    path.startsWith("/source/") ||
    path === "/meetings" ||
    path.startsWith("/meetings/") ||
    path.startsWith("/object/") ||
    path.startsWith("/supplier/") ||
    path.startsWith("/customer/") ||
    path.startsWith("/ao/")
  ) {
    return true;
  }
  return path === "/assist" && (!tab || VIEW_AS_ASSIST_TABS.has(tab));
}

export function ViewAsGateActive({ va, children }: { va: ViewingAs; children: React.ReactNode }) {
  const path = usePathname() || "/";
  const searchParams = useSearchParams();
  const tab = searchParams?.get("tab") ?? null;
  const allowed = isAllowedInViewAs(path, tab);
  if (allowed) return <>{children}</>;
  return (
    <div className="wn mx-auto max-w-[680px] px-8 py-14" data-testid="view-as-scope-gate">
      <section className="card space-y-4 p-6">
        <p className="t-meta">Read-only view as {va.name}</p>
        <h1 className="t-page">This screen isn&apos;t part of View as {va.name}</h1>
        <p className="t-read text-[var(--w-ink-2)]">
          Viewing as {va.name} covers {va.name}&apos;s Home desk, Assist inbox &amp; workflows, Insights, Meetings, and read-only records (every view is audited). Stop viewing to open this screen as yourself.
        </p>
        <div className="flex flex-wrap items-center gap-2 pt-1">
          <Link href="/" prefetch={false} className="btn btn-primary">Back to {va.name}&apos;s Home</Link>
          <Link href="/assist" prefetch={false} className="btn">{va.name}&apos;s Assist</Link>
          <Link href="/insights" prefetch={false} className="btn">{va.name}&apos;s Insights</Link>
          <Link href="/meetings" prefetch={false} className="btn">{va.name}&apos;s Meetings</Link>
          <button type="button" onClick={() => void import("@/components/view-as").then((m) => m.switchTo(null))} className="btn btn-quiet">Stop viewing</button>
        </div>
      </section>
    </div>
  );
}
