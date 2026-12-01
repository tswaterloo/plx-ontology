"use client";

// Quality: the batches on hold that need a decision, then every batch, latest made first.
import { Suspense } from "react";
import { Toolbar } from "@/components/ui/toolbar";
import { RecordList } from "@/components/record-list";
import { Holds } from "@/components/quality-holds";

export default function QualityPage() {
  return (
    <div className="flex min-h-0 flex-1 flex-col" data-testid="quality-page">
      <Toolbar heading title="Quality" />
      <p className="mx-auto w-full max-w-[1440px] px-4 pt-1 text-[13px] text-muted sm:px-6">
        Batches on quality hold waiting for a release decision, followed by every production batch.
      </p>
      <div className="mx-auto w-full max-w-[1440px] space-y-5 px-4 py-3.5 sm:px-6">
        <Holds />
        <section aria-labelledby="q-batches" className="space-y-2.5">
          <h2 id="q-batches" className="t-sec px-1">Batches, latest made first</h2>
          <Suspense>
            <RecordList
              view="batches"
              initialSort={{ key: "realized_date", direction: "desc" }}
              hideFilters={["on_hold"]}
              segments={[
                { id: "all", label: "All", filters: {} },
                { id: "hold", label: "On hold", filters: { on_hold: "yes", status: "Realized" } },
                { id: "released", label: "Released", filters: { on_hold: "no" } },
              ]}
            />
          </Suspense>
        </section>
      </div>
    </div>
  );
}
