"use client";

import { Suspense } from "react";
import { QuotesWorkspace } from "@/components/quotes/quotes-workspace";
import { PageIntro } from "@/components/ui/page-intro";

export default function QuotesPage() {
  return (
    <Suspense>
      <PageIntro path="/quotes" />
      <QuotesWorkspace />
    </Suspense>
  );
}
