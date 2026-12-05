"use client";

import { useParams } from "next/navigation";
import { ReportPage } from "@/components/report-view";

export default function Page() {
  const params = useParams<{ fileId: string }>();
  const fileId = typeof params?.fileId === "string" ? params.fileId : "";
  if (!/^f_[0-9a-f]{24}$/.test(fileId)) {
    return <p className="mx-auto max-w-[1100px] px-6 py-8 text-[13px] text-muted">That is not a file made for you.</p>;
  }
  return <ReportPage fileId={fileId} />;
}
