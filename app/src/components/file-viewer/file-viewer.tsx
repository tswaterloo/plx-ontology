"use client";

import { useState, type ReactNode } from "react";
import { cn } from "@/lib/cn";
import { PageViewer } from "./page-viewer";
import { WorkbookGrid } from "./workbook-grid";

const SHEETS = /\.(xlsx|xlsm|csv)$/i;
const PAGES = /\.(pdf|docx?|pptx?|odt|odp|ods|rtf|xls)$/i;

/** What the viewer shows a file as: a workbook as its grid (its pages one click away), an
 *  office file or PDF as its pages; anything else has no view here. */
export function viewOf(name: string, kind?: string): "sheet" | "pages" | null {
  const k = (kind || "").toLowerCase();
  if (["xlsx", "xlsm", "csv"].includes(k) || SHEETS.test(name)) return "sheet";
  if (["pdf", "docx", "doc", "pptx", "ppt", "odt", "odp", "ods", "rtf", "xls"].includes(k) || PAGES.test(name)) return "pages";
  return null;
}

/** A file shown as it is: ``handle`` is ``file:<id>`` for one the Ask made, or a mail
 *  attachment's or SharePoint file's handle. ``fallback`` shows when its pages can't be printed. */
export function FileViewer({
  handle,
  name,
  kind,
  fallback,
  onSheets,
  reader = false,
  className,
}: {
  handle: string;
  name: string;
  kind?: string;
  fallback?: ReactNode;
  onSheets?: (n: number) => void;
  reader?: boolean;
  className?: string;
}) {
  const view = viewOf(name, kind);
  const [as, setAs] = useState<"sheet" | "pages">("sheet");
  if (view === null) return <>{fallback ?? null}</>;
  if (view === "pages") return <PageViewer handle={handle} fallback={fallback} className={className} />;
  return (
    <div data-testid="file-viewer" className={cn("flex min-h-0 flex-1 flex-col", className, reader && "reader-workbook")} data-view={as}>
      <div role="tablist" aria-label="View" className="flex shrink-0 items-center gap-1 border-b border-border px-3 pt-1.5 text-[12px]">
        {(["sheet", "pages"] as const).map((v) => (
          <button
            key={v}
            type="button"
            role="tab"
            aria-selected={as === v}
            data-testid={`file-viewer-${v}`}
            onClick={() => setAs(v)}
            className={cn("-mb-px border-b-2 px-2 pb-1.5 cursor-pointer", as === v ? "border-accent font-medium text-fg" : "border-transparent text-muted hover:text-fg")}
          >
            {v === "sheet" ? "Sheets" : "Print view"}
          </button>
        ))}
      </div>
      {as === "sheet" ? <WorkbookGrid handle={handle} onSheets={onSheets} reader={reader} /> : <PageViewer handle={handle} />}
    </div>
  );
}
