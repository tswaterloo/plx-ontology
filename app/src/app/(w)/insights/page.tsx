"use client";

// Insights (owner 12-08: no formulas as truth): every tile is a saved question the Ask model
// answers by reasoning over all the data the reader may read, with how it was worked out. The
// built-in insights and measure tiles that showed a formula's result are gone from this page;
// people add their own tiles by asking (components/tiles/tiles.tsx, operator_api/tiles.py). The
// questions a person starts with are suggested from what they do, and what the Workbench noted
// about their work is theirs to see and correct (components/people/about-your-work.tsx).
import { usePathname, useSearchParams } from "next/navigation";
import { Suspense } from "react";
import { useAuth } from "@/components/auth";
import { AboutYourWork } from "@/components/people/about-your-work";
import { TilesBoard } from "@/components/tiles/tiles";
import { PageIntro } from "@/components/ui/page-intro";
import { SidebarPinButton } from "@/components/ui/sidebar-pin-button";
import { Toolbar } from "@/components/ui/toolbar";

function InsightsSidebarPin({ label }: { label: string }) {
  const { state } = useAuth();
  const authMe = state.status === "signed-in" ? state.me : null;
  const pathname = usePathname() || "/insights";
  const searchParams = useSearchParams();
  const qs = searchParams.toString();
  const href = qs ? `${pathname}?${qs}` : pathname;
  if (!authMe || !href) return null;
  return (
    <SidebarPinButton
      id={`insight-view:${href}`}
      label={label}
      href={href}
      kind="insight"
      iconOnly
      testId="pin-page"
      className="!h-[34px] !w-[34px] max-lg:hidden"
    />
  );
}

function InsightsPageInner() {
  return (
    <div className="flex min-h-0 flex-1 flex-col">
      <Toolbar heading title="Insights" pin={false} actions={<InsightsSidebarPin label="Insights" />} />
      <PageIntro path="/insights" />
      <div className="w-full px-4 py-4 lg:px-6">
        <TilesBoard />
        <AboutYourWork />
      </div>
    </div>
  );
}

export default function InsightsPage() {
  return (
    <Suspense fallback={null}>
      <InsightsPageInner />
    </Suspense>
  );
}
