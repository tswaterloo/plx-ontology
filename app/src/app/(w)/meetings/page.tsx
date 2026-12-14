"use client";

import Link from "next/link";
import { useSearchParams } from "next/navigation";
import { Suspense } from "react";
import { fastLazy } from "@/lib/fast-lazy";
import { Upcoming } from "@/components/meetings/upcoming";
import { Toolbar } from "@/components/ui/toolbar";
import { PageIntro } from "@/components/ui/page-intro";
import { cn } from "@/lib/cn";
import { prefetchMeetingsTab } from "@/lib/api";
import { hoverPrefetchProps } from "@/lib/prefetch";

const WeeklyReview = fastLazy(() => import("@/components/meetings/weekly").then((m) => m.WeeklyReview));
const MyActionItemsPanel = fastLazy(() => import("@/components/meetings/follow-up").then((m) => m.MyActionItemsPanel));
const loadWeeklyReview = () => WeeklyReview.preload();
const loadFollowUp = () => MyActionItemsPanel.preload();

const VIEWS = [
  { view: "upcoming", label: "Upcoming" },
  { view: "weekly", label: "Weekly review" },
  { view: "follow-ups", label: "Follow-ups" },
] as const;

function FollowUps({ person }: { person: string | null }) {
  return <MyActionItemsPanel person={person} />;
}

function Meetings() {
  const params = useSearchParams();
  const view = VIEWS.find((v) => v.view === params.get("view"))?.view ?? "upcoming";
  return (
    <div className="flex min-h-0 flex-1 flex-col bg-bg">
      <Toolbar heading title="Meetings" />
      <nav
        className="mx-auto flex w-full max-w-[1360px] shrink-0 items-center px-4 pt-1 pb-2 sm:px-6"
        aria-label="Meetings"
        role="tablist"
      >
        <div className="inline-flex items-center gap-1 rounded-[12px] bg-[rgb(255_255_255/0.54)] p-1 ring-1 ring-[rgb(12_52_68/0.09)] backdrop-blur-md">
          {VIEWS.map((v) => (
            <Link
              key={v.view}
              prefetch={false}
              href={v.view === "upcoming" ? "/meetings" : `/meetings?view=${v.view}`}
              role="tab"
              aria-selected={view === v.view}
              {...(view !== v.view
                ? hoverPrefetchProps(`meetings-tab:${v.view}:${params.get("person") ?? ""}`, () => {
                    if (v.view === "weekly") void loadWeeklyReview();
                    if (v.view === "follow-ups") void loadFollowUp();
                    prefetchMeetingsTab?.(v.view, params.get("person"));
                  })
                : {})}
              className={cn(
                "relative flex h-8 shrink-0 items-center whitespace-nowrap rounded-[9px] px-3.5 text-[13px] transition-all duration-150",
                view === v.view
                  ? "bg-bg font-medium text-fg shadow-xs"
                  : "text-muted hover:text-fg",
              )}
            >
              {v.label}
            </Link>
          ))}
        </div>
      </nav>
      <PageIntro path="/meetings" className="mx-auto w-full max-w-[1360px] px-4 sm:px-6 lg:px-6" />
      <div className="mx-auto w-full max-w-[1360px] px-4 py-5 sm:px-6" data-testid={`meetings-${view}`}>
        {view === "weekly" ? <WeeklyReview /> : view === "follow-ups" ? <FollowUps person={params.get("person")} /> : <Upcoming />}
      </div>
    </div>
  );
}

export default function MeetingsPage() {
  return (
    <Suspense>
      <Meetings />
    </Suspense>
  );
}
