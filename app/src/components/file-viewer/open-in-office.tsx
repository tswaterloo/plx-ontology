"use client";

import { useEffect, useRef, useState } from "react";
import { browseSharePoint, checkSharePointSave, uploadArtifactToSharePoint, type SharePointLibrary } from "@/lib/api";
import { cn } from "@/lib/cn";
import { plainError } from "@/lib/errors";
import { safeHref } from "@/lib/format";
import { ExternalLink } from "@/lib/icons";

const APPS: Record<string, string> = { xlsx: "Excel", xlsm: "Excel", docx: "Word", pptx: "PowerPoint" };
const MADE_FILE = /\/api\/instruct\/files\/(f_[0-9a-f]{24})(?:\?|$)/;

/** The Office app that opens a file online, from its kind or extension; null: none does. */
export function officeApp(name: string, kind?: string): string | null {
  const k = (kind || name.split(".").pop() || "").toLowerCase();
  return APPS[k] ?? null;
}

/** The person's own OneDrive among the libraries they may save to, reading every page. */
async function ownOneDrive(signal: AbortSignal): Promise<SharePointLibrary | null> {
  let offset: number | null = 0;
  while (offset !== null) {
    const page = await browseSharePoint({ offset }, signal);
    const own = (page.libraries ?? []).find((l) => l.personal);
    if (own) return own;
    offset = page.next_offset;
  }
  return null;
}

type Step = { state: "idle" | "asking" | "working" } | { state: "failed"; message: string };

/** "Open in Excel / Word / PowerPoint": a copy of a made file saved to the person's own
 *  OneDrive (the reviewed save path: a new file only, never a replace, after their confirm
 *  here) and opened in Office for the web, so nothing has to be downloaded. A person with no
 *  OneDrive they may write to is told so and pointed to Save to SharePoint. */
export function OpenInOffice({
  doc,
  className,
  onSaveElsewhere,
}: {
  doc: { name: string; kind?: string; download_url: string };
  className?: string;
  onSaveElsewhere?: () => void;
}) {
  const app = officeApp(doc.name, doc.kind);
  const [step, setStep] = useState<Step>({ state: "idle" });
  const abort = useRef<AbortController | null>(null);
  const box = useRef<HTMLDivElement>(null);
  useEffect(() => () => abort.current?.abort(), []);
  useEffect(() => {
    if (step.state !== "asking") return;
    const away = (e: MouseEvent) => {
      if (box.current && !box.current.contains(e.target as Node)) setStep({ state: "idle" });
    };
    document.addEventListener("mousedown", away);
    return () => document.removeEventListener("mousedown", away);
  }, [step.state]);
  if (!app) return null;

  const open = async () => {
    // the window is opened on the click itself (a later one is a blocked pop-up) and sent
    // to the file once it is saved; closed again when nothing was saved
    const win = window.open("", "_blank");
    if (win) {
      win.opener = null;
      win.document.title = `Opening in ${app}`;
      win.document.body.textContent = `Saving to your OneDrive and opening in ${app}…`;
    }
    const ctl = new AbortController();
    abort.current = ctl;
    setStep({ state: "working" });
    const fail = (message: string) => {
      win?.close();
      setStep({ state: "failed", message });
    };
    try {
      const drive = await ownOneDrive(ctl.signal);
      if (!drive) return fail(`Your OneDrive isn't reachable from here, so it can't open in ${app} online. Save it to SharePoint instead.`);
      const check = await checkSharePointSave(drive.drive_id, drive.folder_id, doc.name, ctl.signal);
      if (check.status !== "ok") return fail(check.message || "Your OneDrive can't take this file right now.");
      const name = check.taken && check.free_name ? check.free_name : doc.name;
      const fid = MADE_FILE.exec(doc.download_url)?.[1];
      const saved = await uploadArtifactToSharePoint({
        title: doc.name,
        format: (doc.kind || doc.name.split(".").pop() || "").toLowerCase(),
        drive_id: drive.drive_id,
        folder_id: drive.folder_id,
        name,
        confirm: true,
        artifact_id: fid ?? undefined,
        source_url: doc.download_url,
      });
      const href = safeHref(saved.web_url ?? "");
      if (saved.status !== "saved" || !href) return fail(saved.message || "OneDrive did not save the file.");
      if (win) win.location.href = href;
      else window.location.assign(href);
      setStep({ state: "idle" });
    } catch (err) {
      if (!ctl.signal.aborted) fail(plainError(err));
    }
  };

  return (
    <div ref={box} className={cn("relative", className)}>
      <button
        type="button"
        data-testid="open-in-office"
        disabled={step.state === "working"}
        onClick={() => setStep((s) => (s.state === "asking" ? { state: "idle" } : { state: "asking" }))}
        className="inline-flex h-7 items-center gap-1.5 rounded-lg border border-border bg-bg px-2 text-[12px] font-medium text-fg transition-colors hover:border-border-strong hover:bg-surface-2 disabled:opacity-60 cursor-pointer"
      >
        <ExternalLink className="size-3.5 shrink-0" strokeWidth={2} aria-hidden />
        <span>{step.state === "working" ? `Opening in ${app}` : `Open in ${app}`}</span>
      </button>
      {step.state === "asking" && (
        <div role="dialog" aria-label={`Open in ${app}`} data-testid="open-in-office-confirm" className="absolute left-0 top-8 z-40 w-72 rounded-lg border border-border bg-bg p-3 text-[12.5px] leading-5 shadow-md">
          <p className="text-fg">
            A copy goes into your OneDrive as <span className="font-medium [overflow-wrap:anywhere]">{doc.name}</span> and opens in {app} for the web. Nothing else is changed.
          </p>
          <div className="mt-2.5 flex justify-end gap-1.5">
            <button type="button" onClick={() => setStep({ state: "idle" })} className="h-7 rounded-md px-2 text-muted hover:text-fg cursor-pointer">
              Cancel
            </button>
            <button type="button" data-testid="open-in-office-go" onClick={() => void open()} className="h-7 rounded-md bg-fg px-2.5 font-medium text-bg hover:opacity-90 cursor-pointer">
              Save and open
            </button>
          </div>
        </div>
      )}
      {step.state === "failed" && (
        <div role="alert" data-testid="open-in-office-failed" className="absolute left-0 top-8 z-40 w-72 rounded-lg border border-border bg-bg p-3 text-[12.5px] leading-5 shadow-md">
          <p className="text-fg">{step.message}</p>
          <div className="mt-2.5 flex justify-end gap-1.5">
            {onSaveElsewhere && (
              <button type="button" onClick={() => { setStep({ state: "idle" }); onSaveElsewhere(); }} className="h-7 rounded-md px-2 text-fg underline underline-offset-2 cursor-pointer">
                Save to SharePoint
              </button>
            )}
            <button type="button" onClick={() => setStep({ state: "idle" })} className="h-7 rounded-md px-2 text-muted hover:text-fg cursor-pointer">
              Close
            </button>
          </div>
        </div>
      )}
    </div>
  );
}
