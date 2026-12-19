"use client";

// A Markdown or plain-text file shown as it reads (12-18 walk: a .md file Ask made opened to
// "Ready to download or save to SharePoint." with nothing of it on screen). Read through the
// editor's own door and converter (``/api/files/doc``: the newest version the reader saved,
// every handle the editor opens), a Markdown file drawn by the editor's renderer with nothing
// typed into it, a text file as its lines. What could not be read is said with a retry.
import { useEffect, useState } from "react";
import { cn } from "@/lib/cn";
import { ApiError, plainError } from "@/lib/errors";
import { fastLazy } from "@/lib/fast-lazy";
import { openEditableDoc, type EditableDoc, type FlowItem, type ParaModel } from "@/components/doc-editor/model";
import "@/components/doc-editor/doc-editor.css";

const MdEditor = fastLazy(() => import("@/components/doc-editor/md-editor").then((m) => m.MdEditor));

const none = () => undefined;

function paras(items: FlowItem[]): ParaModel[] {
  const out: ParaModel[] = [];
  for (const it of items) {
    if ("t" in it && it.t === "box") out.push(...it.paras);
    else if ("t" in it && it.t === "fixed") out.push(it.para);
    else if ("t" in it && it.t === "table") for (const row of it.rows) for (const cell of row.cells) out.push(...paras(cell.flow));
  }
  return out;
}

function line(p: ParaModel): string {
  return p.runs.map((r) => ("text" in r ? r.text : r.runs.map((x) => x.text).join(""))).join("");
}

export function TextViewer({ handle, name, className }: { handle: string; name: string; className?: string }) {
  const [doc, setDoc] = useState<EditableDoc | null>(null);
  const [error, setError] = useState<string | null>(null);
  const [round, setRound] = useState(0);
  useEffect(() => {
    const ctl = new AbortController();
    setDoc(null);
    setError(null);
    openEditableDoc(handle, ctl.signal).then(
      (got) => !ctl.signal.aborted && setDoc(got),
      (e: unknown) => !ctl.signal.aborted && setError(e instanceof ApiError && e.detail ? e.detail : plainError(e)),
    );
    return () => ctl.abort();
  }, [handle, round]);
  const model = doc?.doc;
  return (
    <div data-testid="text-viewer" className={cn("de-scroll min-h-0 flex-1 overflow-auto", className)}>
      {error ? (
        <div role="alert" className="m-4 space-y-2 text-[13px]">
          <p className="text-fg">{name} could not be shown just now: {error}</p>
          <button type="button" onClick={() => setRound((n) => n + 1)} className="rounded-md border border-border px-2.5 py-1 text-[12.5px] hover:bg-hover">Try again</button>
        </div>
      ) : !model ? (
        <div className="de-opening m-4" aria-busy="true" data-testid="text-viewer-opening">
          <span className="sr-only">Opening {name}</span>
          <span className="skeleton" /><span className="skeleton" /><span className="skeleton" />
        </div>
      ) : model.kind === "markdown" ? (
        <div className="de-page de-md" style={{ maxWidth: "612pt", padding: "40pt 56pt" }}>
          <MdEditor key={doc.head} blocks={model.blocks} onChange={none} onReady={none} handleRef={null} readOnly />
        </div>
      ) : model.kind === "text" ? (
        <pre className="de-page de-text whitespace-pre-wrap break-words" style={{ maxWidth: "612pt", padding: "40pt 56pt" }} data-testid="text-view-content">
          {paras(model.body).map(line).join("\n")}
        </pre>
      ) : null}
    </div>
  );
}
