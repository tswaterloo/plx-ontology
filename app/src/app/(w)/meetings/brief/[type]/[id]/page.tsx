"use client";

import { ArrowUpRight } from "@/lib/icons";
import Link from "next/link";
import { notFound, useParams } from "next/navigation";

import { BriefView } from "@/components/brief-view";
import { AddContext } from "@/components/brief-context";
import { Pending } from "@/components/ui/skeleton";
import { Toolbar } from "@/components/ui/toolbar";
import { LoadProblem } from "@/components/ui/notice";
import { BRIEF_TYPES, getMeetingBrief } from "@/lib/api";
import { meetingPortPayload, portToAsk } from "@/lib/ask-port";
import { StoredAge } from "@/components/ui/stored-age";
import { useRead } from "@/lib/use-read";
import { noticeKind, plainError } from "@/lib/errors";
import type { Brief } from "@/lib/types";

function safeDecode(s: string): string {
  try {
    return decodeURIComponent(s);
  } catch {
    return s;
  }
}

export default function BriefPage() {
  const { type, id } = useParams<{ type: string; id: string }>();
  // A type no brief is prepared for fails closed: no request is made.
  if (!BRIEF_TYPES.includes(type) || !id) notFound();
  const objectId = safeDecode(id);
  const { data: brief, error, retry, at } = useRead<Brief>(`/api/brief/${encodeURIComponent(type)}/${encodeURIComponent(objectId)}`, (signal) => getMeetingBrief(type, objectId, signal));
  const title = brief?.title ?? "Meeting brief";
  const openInAsk = () => {
    portToAsk(
      meetingPortPayload(
        {
          object: { type, object_id: objectId, label: title },
        },
        brief ?? null,
        {
          backHref: "/meetings",
          prefillPrompt: `Prepare a meeting brief for "${title}" with key context, open items, and risks. Keep it structured so we can add sections in chat.`,
          autoSubmit: true,
        },
      ),
    );
  };
  return (
    <div className="flex min-h-0 flex-1 flex-col bg-bg">
      <Toolbar
        heading={!brief}
        title={brief?.title ?? "Brief"}
        parent={{ label: "Meetings", href: "/meetings" }}
        actions={
          <Link
            href="/ask?port=1"
            onClick={openInAsk}
            data-testid="brief-open-in-ask"
            className="btn btn-primary btn-sm inline-flex items-center gap-1.5"
          >
            <span>Open in Ask</span>
            <ArrowUpRight className="size-3.5" strokeWidth={1.9} aria-hidden />
          </Link>
        }
      />
      <div className="mx-auto w-full max-w-[1160px] px-4 py-5 sm:px-6">
        <StoredAge at={at} className="pb-2" />
        {error ? (
          <div className="space-y-4">
            <LoadProblem message={plainError(error)} busy={noticeKind(error) === "busy"} onRetry={retry} />
            <div className="flex items-center gap-3 rounded-xl border border-border bg-surface p-4">
              <p className="flex-1 text-[13.5px] text-muted">
                You can build this meeting brief directly in Ask chat and add custom sections as you go.
              </p>
              <Link
                href="/ask?port=1"
                onClick={openInAsk}
                className="inline-flex h-8 shrink-0 items-center gap-1.5 rounded-md bg-fg px-3 text-[12.5px] font-medium text-bg hover:opacity-90"
              >
                <span>Open in Ask</span>
                <ArrowUpRight className="size-3.5" strokeWidth={1.9} aria-hidden />
              </Link>
            </div>
          </div>
        ) : brief ? (
          <div className="space-y-6">
            <BriefView brief={brief} />
            <div className="border-t border-border pt-5">
              <AddContext brief={brief} onSaved={retry} />
            </div>
          </div>
        ) : (
          <Pending page limit={null} label="Preparing the brief" />
        )}
      </div>
    </div>
  );
}
