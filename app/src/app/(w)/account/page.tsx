"use client";

import { Suspense } from "react";
import { BizObjectPage } from "@/components/biz-page";

export default function Page() {
  return (
    <Suspense>
      <BizObjectPage allowed={["customer", "chain", "supplier"]} fallbackTitle="Account" />
    </Suspense>
  );
}
