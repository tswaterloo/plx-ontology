"use client";

import { ArrowUpRight, ChevronLeft } from "@/lib/icons";
import Link from "next/link";
import { useSearchParams } from "next/navigation";
import { Suspense, useState } from "react";
import { RecordAsk } from "@/components/record/record-ask";
import { AddToProject } from "@/components/projects/add-to-project";
import { citedLine, SourceRecordsPanel, useSourceRecords } from "@/components/source-records";
import { SourceLoader, sourceKind } from "@/components/source-view";
import { FileViewer, isFileHandle } from "@/components/files";
import { WordOriginal } from "@/components/living-doc/word-original";
import { Toolbar } from "@/components/ui/toolbar";
import { documentPortPayload, portToAsk } from "@/lib/ask-port";
import type { SourceView } from "@/lib/types";

function back() {
  if (window.history.length > 1) window.history.back();
  else window.location.assign("/");
}

function SourceReader() {
  const params = useSearchParams();
  const handle = (params.get("handle") ?? "").trim();
  return <SourceSession key={handle} handle={handle} params={params} />;
}

function SourceSession({ handle, params }: { handle: string; params: ReturnType<typeof useSearchParams> }) {
  const originalParam = (params.get("original") ?? "").trim() || null;
  const cited = params.getAll("field");
  const quote = params.get("quote");
  const [view, setView] = useState<SourceView | null>(null);
  const records = useSourceRecords(handle);
  const onRecords = records && records !== "failed" ? records : null;
  const listedAttachmentsCount = (onRecords?.records ?? []).filter(
    (r) => /attachment/i.test(r.record.type) || /attach/i.test(r.link ?? ""),
  ).length;
  const rawContext = onRecords ? citedLine(onRecords) : null;
  const titleText = (view?.title ?? "").trim().toLowerCase();
  const contextLine =
    rawContext && titleText && rawContext.toLowerCase().startsWith(`read into ${titleText}`)
      ? null
      : rawContext;
  const sourcePort = () =>
    documentPortPayload({
      kind: view ? sourceKind(view) : "Source",
      title: view?.title || view?.label || handle,
      handle,
      backHref: `/source?handle=${encodeURIComponent(handle)}`,
      excerpt: view?.text ?? undefined,
      metadata: view
        ? [
            { label: "System", value: view.system },
            ...(view.as_of ? [{ label: "As of", value: view.as_of }] : []),
          ]
        : undefined,
    });
  // Ask about this document: the question goes with its citation (AskRequest.source); the
  // server reads it as this reader may, and answers about it.
  return (
    <div className="flex min-h-0 flex-1 flex-col" data-solid-bar="">
      <Toolbar
        title={
          <span className="inline-flex max-w-full items-center gap-1 align-middle text-[13px] font-normal tracking-normal">
            <button type="button" onClick={back} className="-ml-1.5 inline-flex h-7 shrink-0 items-center gap-0.5 rounded-md pr-1.5 pl-0.5 text-muted hover:bg-hover hover:text-fg cursor-pointer">
              <ChevronLeft className="size-4" strokeWidth={2} aria-hidden />
              Back
            </button>
            <span className="text-faint" aria-hidden>
              ›
            </span>
            <span className="truncate font-medium text-fg">{view ? sourceKind(view) : "Source"}</span>
          </span>
        }
        actions={
          handle && view ? (
            <div className="flex items-center gap-2">
            {handle.startsWith("graph-mail://") ? (
              <AddToProject handle={handle} subject={view.title || view.label || ""} />
            ) : null}
            <Link
              href="/ask?port=1"
              onClick={() => portToAsk(sourcePort())}
              data-testid="source-open-in-ask"
              className="liquid-glass-surface inline-flex h-8 items-center gap-1.5 rounded-md border border-border/80 px-2.5 text-[12.5px] font-medium text-fg transition-[background-color,border-color,transform] duration-150 hover:border-border-strong hover:bg-hover active:scale-[0.98]"
            >
              <span>Open in Ask</span>
              <ArrowUpRight className="size-3.5 text-muted" strokeWidth={2} aria-hidden />
            </Link>
            </div>
          ) : undefined
        }
      />
      <div className="flex min-w-0 flex-1 flex-col">
        {!handle.trim() ? (
          <div className="mx-auto w-full max-w-[760px] px-5 pt-9 sm:px-10">
            <div className="rounded-[14px] border border-border/70 bg-bg/95 p-6 shadow-xs space-y-2.5" data-testid="source-missing">
              <h1 className="text-[18px] font-semibold tracking-[-0.015em] text-fg">No source document selected</h1>
              <p className="text-[13px] leading-5 text-muted">
                Open an email, Teams thread, or system document from a record page or an Ask citation to inspect it here.
              </p>
              <div className="flex flex-wrap gap-3 pt-1 text-[13px]">
                <Link href="/ask" className="font-medium text-accent hover:underline">Ask a question</Link>
                <Link href="/ask?find=1" className="text-muted hover:text-fg hover:underline">Search</Link>
              </div>
            </div>
          </div>
        ) : (
          <>
            {isFileHandle(handle) ? (
              // the file's preview starts at the document column's left edge (never centred on the page)
              <div className="w-full px-5 pt-6 sm:px-10" data-testid="source-file-frame">
                <WordOriginal handle={handle} name={view?.fields?.can_open === "false" ? null : (view?.title ?? view?.label)}>
                  <FileViewer
                    handle={handle}
                    name={view?.title ?? view?.label}
                    original={originalParam ?? view?.fields?.original ?? null}
                    canOpen={view?.fields?.can_open === "false" ? false : undefined}
                    textBelow={!!view}
                  />
                </WordOriginal>
              </div>
            ) : null}
            <SourceLoader
              key={handle}
              handle={handle}
              cited={cited}
              quote={quote}
              wide
              onView={setView}
              context={contextLine}
              listedAttachmentsCount={listedAttachmentsCount}
              aside={<SourceRecordsPanel got={records} />}
              recordsGot={records}
              below={
                // asking about a document is offered once it opened (never under "couldn't find
                // that"), at the foot of the document's own column
                <RecordAsk
                  placeholder="Ask about this document"
                  port={(question) => ({ ...sourcePort(), autoSubmit: true, matchQuery: question })}
                  href={(question) => `/ask?${new URLSearchParams({ q: question, source: handle }).toString()}`}
                />
              }
            />
          </>
        )}
      </div>
    </div>
  );
}

export default function SourcePage() {
  return (
    <Suspense fallback={null}>
      <SourceReader />
    </Suspense>
  );
}
