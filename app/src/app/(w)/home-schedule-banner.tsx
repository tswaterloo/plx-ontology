"use client";

import { ArrowUpRight } from "@/lib/icons";
import Link from "next/link";
import { readPath } from "@/lib/api";
import { useLoad } from "../(main)/live";

type HomeScheduleQuick = {
  throughput?: {
    production?: { open_batches?: number | null; active_holds?: number | null };
  };
  open_backlog?: {
    /** the governed late_orders measure, read through the reader's door (null: not read) */
    late_active_count?: number | null;
    open_orders_count?: number | null;
  };
  blocker_summary?: { total_blockers?: number | null };
};

export function HomeScheduleBanner({ vaKey }: { vaKey: string }) {
  const sched = useLoad((signal) => readPath<HomeScheduleQuick>("/api/schedule/overview?limit=1", signal), [vaKey]);
  const prod = sched.data?.throughput?.production;
  const backlog = sched.data?.open_backlog;
  const blockers = sched.data?.blocker_summary?.total_blockers;
  return (
    <div
      className="mt-4 flex flex-wrap items-center justify-between gap-3 rounded-[10px] border border-[var(--w-line)] bg-surface px-4 py-3 text-[13px]"
      data-testid="home-schedule-banner"
    >
      <div className="flex flex-wrap items-center gap-x-4 gap-y-1">
        <span className="font-semibold text-[var(--w-ink)]">Schedule &amp; Production</span>
        {sched.data ? (
          <span className="flex flex-wrap items-center gap-x-3 gap-y-0.5 text-[12.5px] text-[var(--w-ink-2)] tabular-nums">
            {prod?.open_batches != null && <span><strong className="font-semibold text-[var(--w-ink)]">{prod.open_batches.toLocaleString("en-US")}</strong> open batches</span>}
            {prod?.active_holds != null && <span><strong className="font-semibold text-[var(--w-ink)]">{prod.active_holds.toLocaleString("en-US")}</strong> on hold</span>}
            {/* the one late figure (measure late_orders), the same as Pulse and Insights: 12-05 the
                strip counted its own "past due" (73, with stale orders and copies) beside Pulse's 48 */}
            {backlog?.late_active_count != null && (
              <span><strong className="font-semibold text-late">{backlog.late_active_count.toLocaleString("en-US")}</strong> late sales orders</span>
            )}
            {blockers != null && <span><strong className="font-semibold text-[var(--w-ink)]">{blockers.toLocaleString("en-US")}</strong> active blockers</span>}
          </span>
        ) : sched.error ? (
          <span className="text-[12.5px] text-[var(--w-ink-2)]" role="status">Not available now. <button type="button" className="font-semibold text-[var(--w-accent)] hover:underline" onClick={sched.retry}>Try again</button></span>
        ) : (
          <span className="text-[12.5px] text-[var(--w-ink-3)]">Reading...</span>
        )}
      </div>
      <Link prefetch={false}
        href="/assist"
        data-testid="home-open-schedule-hub"
        className="inline-flex shrink-0 items-center gap-1 font-medium text-[var(--w-accent)] hover:underline"
      >
        <span>Open Schedule Hub</span>
        <ArrowUpRight className="size-3.5" aria-hidden />
      </Link>
    </div>
  );
}
