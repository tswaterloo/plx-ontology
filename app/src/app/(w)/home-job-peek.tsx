"use client";

import { ArrowUpRight, Check, Loader2, X } from "@/lib/icons";
import Link from "next/link";
import { useRef } from "react";
import { Dialog } from "radix-ui";
import { fastLazy } from "@/lib/fast-lazy";
import type { AssistJob } from "@/lib/api";
import { assistItemPortPayload, portToAsk } from "@/lib/ask-port";
import { ago, at } from "../(main)/live";
import { jobTitle } from "../_core/data";
import { Rich } from "./parts-text";
import { useGlass } from "./glass";

const Piece = fastLazy(() => import("./parts").then((m) => m.Piece));

export function JobPeek({ job, onClose, onJob }: { job: AssistJob | null; onClose: () => void; onJob: () => void }) {
  const glass = useGlass<HTMLDivElement>({ bezel: 18, depth: 26, blur: 14 });
  const bodyRef = useRef<HTMLDivElement | null>(null);
  const pendingPieces = job ? job.pieces.filter((pc) => pc.status === "prepared" && !pc.decision) : [];
  const triggerFooterApprove = () => {
    const root = bodyRef.current;
    if (!root) return;
    const primaryBtn = root.querySelector<HTMLButtonElement>("article footer button.btn-primary:not(:disabled)");
    if (primaryBtn) {
      primaryBtn.scrollIntoView({ behavior: "smooth", block: "center" });
      primaryBtn.focus();
      primaryBtn.click();
    } else {
      root.scrollTo({ top: root.scrollHeight, behavior: "smooth" });
    }
  };
  const openJobInAsk = (j: AssistJob) => {
    const piecesSummary = j.pieces
      .slice(0, 4)
      .map((pc) => `- **${pc.title}**: ${pc.summary || pc.reply || pc.status}`)
      .join("\n");
    portToAsk(
      assistItemPortPayload(
        {
          id: j.job_id,
          title: jobTitle(j.text),
          kind: "Assist job",
          status: j.status,
          when: j.requested_at ? at(j.requested_at) : undefined,
          summary: [j.summary || j.message, piecesSummary].filter(Boolean).join("\n\n"),
        },
        { isJob: true, backHref: `/assist?job=${encodeURIComponent(j.job_id)}` },
      ),
    );
  };
  return (
    <Dialog.Root open={!!job} onOpenChange={(o) => !o && onClose()}>
      <Dialog.Portal>
        <Dialog.Overlay className="w-scrim fixed inset-0 z-50 bg-[var(--w-scrim)] backdrop-blur-[2px]" />
        <Dialog.Content ref={glass} data-dir="w" className="wn glass sheet fixed inset-y-3 right-3 z-50 flex w-[620px] max-w-[calc(100%-24px)] flex-col overflow-clip rounded-[var(--r-sheet)]">
          {job && (
            <>
              <div className="px-6 pt-5 pb-3">
                <div className="flex items-start justify-between gap-3">
                  <div className="min-w-0 flex-1">
                    <p className="t-meta">Assist, asked {ago(job.requested_at)}</p>
                    <Dialog.Title className="t-page mt-0.5">{jobTitle(job.text)}</Dialog.Title>
                  </div>
                  <Dialog.Close aria-label="Close" className="btn btn-quiet btn-sm shrink-0 !px-2"><X className="size-5" /></Dialog.Close>
                </div>
                <div className="mt-3 flex flex-wrap items-center gap-2">
                  <Link href="/ask?port=1" prefetch={false} onClick={() => openJobInAsk(job)} data-testid="job-peek-open-ask" className="btn btn-sm inline-flex items-center gap-1">Open in Ask<ArrowUpRight className="size-3.5" aria-hidden /></Link>
                  <Link href={`/assist?job=${encodeURIComponent(job.job_id)}`} prefetch={false} className="btn btn-sm">Open in Assist</Link>
                </div>
              </div>
              <Dialog.Description className="sr-only">The job&apos;s checklist and each prepared change, with approve and confirm.</Dialog.Description>
              <div ref={bodyRef} className="min-h-0 flex-1 space-y-5 overflow-y-auto overscroll-contain px-6 pb-6">
                {(job.status === "running" || job.status === "queued") && (
                  <p className="flex items-center gap-2 rounded-[12px] bg-[var(--w-well)] px-4 py-3 text-[14px] text-[var(--w-ink-2)]">
                    <Loader2 className="size-4 shrink-0 animate-spin" aria-hidden />
                    <span>{job.progress || "Working on this draft..."}</span>
                  </p>
                )}
                {job.summary && <Rich text={job.summary} />}
                {job.checklist.length > 0 && (
                  <section className="well px-5 py-4">
                    <h3 className="t-sec">Check before you approve</h3>
                    <ul className="mt-3 space-y-2.5">{job.checklist.map((c, k) => <li key={k}><label className="grid cursor-pointer grid-cols-[22px_1fr] gap-3 text-[15px] leading-[23px]"><input type="checkbox" className="check" /><span><Rich text={c.text} className="!text-[15px] !leading-[23px]" /></span></label></li>)}</ul>
                  </section>
                )}
                {job.pieces.filter((pc) => pc.status === "prepared" || pc.status === "outdated").map((pc) => <Piece key={pc.n} job={job} piece={pc} onJob={onJob} onStep={() => {}} />)}
              </div>
              {pendingPieces.length > 0 && (
                <div data-testid="job-peek-footer" className="flex items-center justify-between gap-3 border-t border-[var(--w-line)] bg-[var(--w-canvas)] px-6 py-3.5">
                  <span className="text-[13.5px] font-medium text-[var(--w-ink-2)]">
                    <span className="num font-semibold text-[var(--w-green)]">{pendingPieces.length}</span> ready to approve
                  </span>
                  <div className="flex items-center gap-2">
                    <button type="button" onClick={onClose} className="btn btn-quiet btn-sm">Close</button>
                    <button type="button" onClick={triggerFooterApprove} className="btn btn-primary btn-sm">
                      <Check className="size-4" aria-hidden />
                      Approve
                    </button>
                  </div>
                </div>
              )}
            </>
          )}
        </Dialog.Content>
      </Dialog.Portal>
    </Dialog.Root>
  );
}
