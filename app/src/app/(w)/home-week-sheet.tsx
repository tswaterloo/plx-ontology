"use client";

import { ArrowUpRight, BookOpen, CalendarDays } from "@/lib/icons";
import Link from "next/link";
import { Sheet } from "@/components/ui/sheet";
import type { ViewingAs } from "@/lib/view-as";
import { clock } from "../(main)/live";
import type { useHome } from "../_core/data";

type HomeData = ReturnType<typeof useHome>;
type TimedMeeting = NonNullable<HomeData["meetings"]["data"]>[number] & { at: number };

export function TodayFullWeekSheet({
  open,
  onOpenChange,
  h,
  va,
  calBlocked,
  groupedSheetDays,
  beyondWeekCount,
  showBeyondWeek,
  setShowBeyondWeek,
  tz,
  openMeetingInAsk,
}: {
  open: boolean;
  onOpenChange: (o: boolean) => void;
  h: HomeData;
  va: ViewingAs | null;
  calBlocked: boolean;
  groupedSheetDays: { key: string; heading: string; items: TimedMeeting[] }[];
  beyondWeekCount: number;
  showBeyondWeek: boolean;
  setShowBeyondWeek: React.Dispatch<React.SetStateAction<boolean>>;
  tz: string;
  openMeetingInAsk: (m: TimedMeeting) => void;
}) {
  const iso = (t: number) => new Date(t).toISOString();
  return (
    <Sheet
      open={open}
      onOpenChange={onOpenChange}
      title="Full week schedule"
      description="Your upcoming 7-day calendar with one-click Ask meeting prep."
      icon={<CalendarDays className="size-4 shrink-0 text-[var(--t-meetings)]" aria-hidden />}
      footer={
        <div className="flex flex-wrap items-center justify-between gap-2">
          <Link
            href="/meetings?view=weekly"
            prefetch={false}
            onClick={() => onOpenChange(false)}
            data-testid="full-week-weekly-review"
            className="btn btn-primary btn-sm inline-flex items-center gap-1.5"
          >
            <BookOpen className="size-3.5" aria-hidden />
            <span>Open Weekly review</span>
          </Link>
          <Link
            href="/meetings"
            prefetch={false}
            onClick={() => onOpenChange(false)}
            className="btn btn-quiet btn-sm inline-flex items-center gap-1"
          >
            <span>Full meetings &amp; follow-ups</span>
            <ArrowUpRight className="size-3.5" aria-hidden />
          </Link>
        </div>
      }
    >
      <div className="space-y-4" data-testid="full-week-sheet-body">
        {va && (
          <p className="rounded-[12px] border border-[var(--w-line)] bg-[var(--w-well)] px-3.5 py-2.5 text-[13.5px] text-[var(--w-ink-2)]">
            Calendar stays private while viewing as someone else.
          </p>
        )}
        {!va && calBlocked && (
          <div
            role="status"
            data-testid="full-week-calendar-banner"
            className="rounded-[12px] border border-[var(--w-line)] bg-[var(--w-amber-tint)]/70 px-3.5 py-2.5 text-[13px] leading-5 text-[var(--w-ink)]"
          >
            {h.calendarNote ?? "Your own calendar isn't connected yet."} Only meetings from connected calendars are shown.
          </div>
        )}
        {h.meetings.loading && (
          <div className="space-y-2.5">
            {[0, 1, 2, 3].map((k) => (
              <div key={k} className="h-14 rounded-[12px] bg-[var(--w-well)]" />
            ))}
          </div>
        )}
        {h.meetings.error && (
          <p className="text-[14px] text-[var(--w-red)]">
            Meetings could not be read.{" "}
            <button type="button" className="underline" onClick={h.meetings.retry}>
              Try again
            </button>
          </p>
        )}
        {!va && !h.meetings.loading && !h.meetings.error && groupedSheetDays.length === 0 && (
          <p className="py-4 text-[14px] text-[var(--w-ink-2)]">
            {calBlocked
              ? "Connect your calendar to see upcoming meetings here."
              : h.calendarStatus === "no_calendar"
                ? "No calendar found for your account."
                : "No upcoming meetings in the next 7 days."}
          </p>
        )}
        {groupedSheetDays.map((group) => (
          <section key={group.key} className="space-y-2">
            <h3 className="text-[12px] font-semibold tracking-[0.03em] text-[var(--w-ink-3)] uppercase">
              {group.heading}
            </h3>
            <ul className="divide-y divide-[var(--w-line)] rounded-[12px] border border-[var(--w-line)] bg-[var(--w-canvas)]">
              {group.items.map((m) => (
                <li key={`${m.key}-${m.at}`} className="flex items-start justify-between gap-3 px-3.5 py-2.5">
                  <div className="min-w-0 flex-1">
                    <div className="flex items-baseline gap-2">
                      <span className="num shrink-0 text-[13px] font-semibold text-[var(--w-ink)]">
                        {clock(iso(m.at))}
                      </span>
                      <span className="min-w-0 truncate text-[14px] font-semibold text-[var(--w-ink)]" title={m.title}>
                        {m.title}
                      </span>
                    </div>
                    <p className="mt-0.5 truncate text-[12.5px] text-[var(--w-ink-3)]">
                      {m.repeats
                        ? `Every ${new Intl.DateTimeFormat("en-CA", { weekday: "long", timeZone: tz }).format(new Date(m.at))}`
                        : `${m.people} ${m.people === 1 ? "person" : "people"}`}
                      {m.where ? ` · ${m.where.replace("Microsoft Teams Meeting", "Teams")}` : ""}
                    </p>
                  </div>
                  <Link
                    href="/ask?port=1"
                    prefetch={false}
                    onClick={() => {
                      openMeetingInAsk(m);
                      onOpenChange(false);
                    }}
                    data-testid="full-week-open-ask"
                    className="btn btn-sm shrink-0 inline-flex items-center gap-1"
                    title={`Prep "${m.title}" in Ask`}
                  >
                    <span>Open in Ask</span>
                    <ArrowUpRight className="size-3.5" aria-hidden />
                  </Link>
                </li>
              ))}
            </ul>
          </section>
        ))}
        {!va && beyondWeekCount > 0 && (
          <button
            type="button"
            onClick={() => setShowBeyondWeek((v) => !v)}
            className="text-[13px] font-semibold text-[var(--w-accent)] hover:underline cursor-pointer"
          >
            {showBeyondWeek ? "Show next 7 days only" : `Show ${beyondWeekCount} more in days 8–14`}
          </button>
        )}
      </div>
    </Sheet>
  );
}
