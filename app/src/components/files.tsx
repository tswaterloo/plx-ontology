"use client";

import Link from "next/link";
import { useEffect, useMemo, useState, type ReactNode } from "react";
import { Download, ExternalLink } from "@/lib/icons";
import { fileOriginal, recordFiles } from "@/lib/api";
import { ApiError, plainError } from "@/lib/errors";
import { formatPersonName, safeHref, sourceHref } from "@/lib/format";
import type { FileHit, FileList, SourceView } from "@/lib/types";

export type FileHitWithContext = FileHit & {
  can_open?: boolean | null;
  subject?: string | null;
  email_subject?: string | null;
  parent_subject?: string | null;
  sender?: string | null;
  from?: string | null;
  record_label?: string | null;
  linked_record?: string | null;
  context?: string | null;
};

/** True for a handle whose original file the Workbench can open (a mail attachment or a SharePoint file). */
export function isFileHandle(handle: string | null | undefined): boolean {
  if (!handle) return false;
  return (handle.startsWith("graph-mail://") && handle.includes("#attachment=")) || handle.startsWith("sharepoint://");
}

/** A link can restrict the original, but cannot override the source metadata. */
export function isTextOnlySource(view: SourceView, original?: string | null): boolean {
  return original?.trim() === "text_only" || view.fields?.original === "text_only" || view.fields?.can_open === "false";
}

/** Parent email handle for a mail attachment handle (`graph-mail://...#attachment=...`), or null. */
export function parentEmailHandle(handle: string | null | undefined): string | null {
  if (!handle || !handle.startsWith("graph-mail://") || !handle.includes("#attachment=")) return null;
  const parent = handle.split("#attachment=", 1)[0].trim();
  return parent || null;
}

/** App link to the parent email for a mail attachment, or null. */
export function parentEmailHref(handle: string | null | undefined): string | null {
  const parent = parentEmailHandle(handle);
  return parent ? sourceHref(parent) : null;
}

/** "2.4 MB", "820 KB" */
export function fileSize(n: number | null | undefined): string {
  if (n == null || !Number.isFinite(n) || n <= 0) return "";
  if (n < 1024) return `${n} B`;
  if (n < 1024 * 1024) return `${Math.round(n / 1024)} KB`;
  return `${(n / (1024 * 1024)).toFixed(1)} MB`;
}

/** "3 Dec 2026" in Eastern time. */
export function fileDay(iso: string | null | undefined): string {
  if (!iso) return "";
  const d = new Date(iso);
  if (Number.isNaN(d.getTime())) return "";
  return d.toLocaleDateString("en-CA", { day: "numeric", month: "short", year: "numeric", timeZone: "America/New_York" });
}

/** Where a file lives, in words: its SharePoint folder, or that it came on an email. */
export function fileWhere(f: Pick<FileHit, "kind" | "folder">): string {
  if (f.kind === "sharepoint_file") return f.folder ? `SharePoint ${f.folder}` : "SharePoint";
  return "Email attachment";
}

const IMAGE_EXT_RE = /\.(?:png|jpe?g|gif|bmp|webp|ico)$/i;
const INLINE_SIG_NAME_RE =
  /^(?:\d{1,4}|image\d{1,4}|img_?\d{1,4}|outlook-[a-z0-9-]+|logo\d*|icon\d*|spacer\d*|signature\d*|banner\d*|clip_image\d+|att\d+)\.(?:png|jpe?g|gif|bmp|webp|ico)$/i;
const INLINE_SIG_MAX_BYTES = 15 * 1024;

/** True for obvious inline email signature icons (`1.png`, `13.png`, `image001.png`, or tiny <15 KB images). */
export function isInlineSignatureImage(f: Pick<FileHit, "name" | "size" | "content_type">): boolean {
  const name = (f.name ?? "").trim();
  const ctype = (f.content_type ?? "").toLowerCase();
  const isImage = IMAGE_EXT_RE.test(name) || ctype.startsWith("image/");
  if (!isImage) return false;
  if (INLINE_SIG_NAME_RE.test(name)) {
    return f.size == null || f.size < INLINE_SIG_MAX_BYTES;
  }
  return f.size != null && f.size > 0 && f.size < INLINE_SIG_MAX_BYTES;
}

/** Contextual subtitle beside a bare filename (parent email subject, sender, linked record, or folder). */
export function fileContext(f: FileHitWithContext): string {
  const parts: string[] = [];
  const subj = (f.subject ?? f.email_subject ?? f.parent_subject ?? "").trim();
  const rawSender = (f.sender ?? f.from ?? "").trim();
  const sender = rawSender ? formatPersonName(rawSender) || rawSender : "";
  const record = (f.record_label ?? f.linked_record ?? "").trim();
  const extra = (f.context ?? "").trim();
  if (subj) parts.push(subj);
  if (sender && !subj.toLowerCase().includes(sender.toLowerCase())) parts.push(`From ${sender}`);
  if (record && !parts.some((p) => p.toLowerCase().includes(record.toLowerCase()))) parts.push(record);
  if (parts.length === 0 && extra) parts.push(extra);
  return parts.join(" · ");
}

/** Build the `/source` link for a hit, carrying `original=text_only` when the binary original is not held. */
export function fileOpenHref(f: Pick<FileHitWithContext, "open_url" | "original" | "can_open">): string {
  const base = f.open_url;
  if (f.original !== "text_only" && f.can_open !== false) return base;
  if (/[?&]original=/.test(base)) return base;
  return `${base}${base.includes("?") ? "&" : "?"}original=text_only`;
}

/** Sort files newest-first by `at` when timestamps are available, preserving relative order on ties. */
export function sortFilesNewestFirst<T extends Pick<FileHit, "at">>(files: readonly T[]): T[] {
  return files
    .map((f, idx) => {
      const ms = f.at ? Date.parse(f.at) : Number.NaN;
      return { f, idx, ms: Number.isFinite(ms) ? ms : Number.NEGATIVE_INFINITY };
    })
    .sort((a, b) => (b.ms - a.ms) || (a.idx - b.idx))
    .map((x) => x.f);
}

type Shown =
  | { state: "loading" }
  | { state: "ready"; url: string; type: string; empty: boolean }
  | { state: "text_only" }
  | { state: "gone"; message: string };

export function safeFileUrl(url: string | null | undefined): string | null {
  if (!url) return null;
  const trimmed = url.trim();
  // eslint-disable-next-line no-control-regex
  if (/^blob:(?:https?:\/\/|null\/)/i.test(trimmed) && !/[\u0000-\u001f\u007f\\]/.test(trimmed)) {
    return trimmed;
  }
  return safeHref(trimmed);
}

/** The file itself: a PDF or image shown in the page, anything else offered as a download. The
 * bytes are fetched with your sign-in and checked by the server for your access on every open. */
export function FileViewer({
  handle,
  name,
  height = 720,
  fitPdfWidth = false,
  original,
  canOpen,
  parentHref,
  parentLabel,
  textBelow = false,
  preview,
}: {
  handle: string;
  name?: string | null;
  height?: number;
  /** Ask uses the available width. Native PDF viewers can ignore the view hint. */
  fitPdfWidth?: boolean;
  original?: FileHit["original"] | string | null;
  canOpen?: boolean | null;
  parentHref?: string | null;
  parentLabel?: string | null;
  /** The page below shows what was read from the file: a failed open of the original then
   * says so, never "couldn't find that" over a page that opened. */
  textBelow?: boolean;
  /** An inline view for other formats, only after the original opened successfully. */
  preview?: ReactNode;
}) {
  const isTextOnly = original === "text_only" || canOpen === false;
  const [shown, setShown] = useState<Shown>(() => (isTextOnly ? { state: "text_only" } : { state: "loading" }));
  useEffect(() => {
    if (isTextOnly) {
      setShown({ state: "text_only" });
      return;
    }
    const c = new AbortController();
    let url = "";
    setShown({ state: "loading" });
    fileOriginal(handle, c.signal)
      .then((blob) => {
        if (c.signal.aborted) return;
        url = URL.createObjectURL(blob);
        setShown({ state: "ready", url, type: (blob.type || "").toLowerCase(), empty: blob.size === 0 });
      })
      .catch((e) => {
        if (c.signal.aborted) return;
        if (e instanceof ApiError && e.status === 410) setShown({ state: "text_only" });
        else setShown({ state: "gone", message: plainError(e) });
      });
    return () => {
      c.abort();
      if (url) URL.revokeObjectURL(url);
    };
  }, [handle, isTextOnly]);
  const label = name || "file";
  const resolvedParentHref = safeHref(parentHref) ?? parentEmailHref(handle);
  const resolvedParentLabel = parentLabel || (parentEmailHandle(handle) ? "Open parent email" : "Open linked record");
  const safeReadyUrl = shown.state === "ready" ? safeFileUrl(shown.url) : null;
  return (
    <section aria-label="The file" className="space-y-2" data-testid="file-viewer">
      {shown.state === "loading" && <p className="text-[13px] text-muted">Opening the file...</p>}
      {shown.state === "text_only" && (
        <div
          className="flex flex-wrap items-center justify-between gap-2 rounded-xl border border-border bg-surface px-3.5 py-2.5 text-[13px] text-muted"
          data-testid="file-text-only"
        >
          <span>Only the extracted text from this file was kept; its text is shown below.</span>
          {resolvedParentHref && (
            <Link
              href={resolvedParentHref}
              className="inline-flex shrink-0 items-center gap-1 font-medium text-accent hover:underline"
              data-testid="file-parent-link"
            >
              {resolvedParentLabel}
              <ExternalLink className="size-3.5" aria-hidden />
            </Link>
          )}
        </div>
      )}
      {shown.state === "gone" && (
        <p className="text-[13px] text-muted" data-testid="file-gone">
          {textBelow ? "The file itself can't be opened here right now; what was read from it is below." : shown.message}
        </p>
      )}
      {shown.state === "ready" && safeReadyUrl && (
        <>
          <div className="flex flex-wrap items-center gap-3 text-[12.5px]">
            <a href={safeReadyUrl} download={label} className="inline-flex items-center gap-1 font-medium text-accent hover:underline" data-testid="file-download">
              <Download className="size-3.5" aria-hidden /> Download
            </a>
            {!shown.empty && (shown.type === "application/pdf" || shown.type.startsWith("image/")) && (
              <a href={safeReadyUrl} target="_blank" rel="noopener noreferrer" className="inline-flex items-center gap-1 text-muted hover:text-fg hover:underline">
                <ExternalLink className="size-3.5" aria-hidden /> Open in a new tab
              </a>
            )}
          </div>
          {shown.empty ? (
            <p role="status" className="text-[13px] text-muted" data-testid="file-empty">
              The original file is empty (0 bytes).
            </p>
          ) : shown.type === "application/pdf" ? (
            <iframe
              title={label}
              src={fitPdfWidth ? `${safeReadyUrl}#navpanes=0&view=FitH` : safeReadyUrl}
              className="w-full rounded-md border border-border/70 bg-bg-subtle"
              style={{ height }}
              data-testid="file-pdf"
            />
          ) : shown.type.startsWith("image/") ? (
            // eslint-disable-next-line @next/next/no-img-element
            <img src={safeReadyUrl} alt={label} className="max-h-[720px] max-w-full rounded-md border border-border/70" data-testid="file-image" />
          ) : (
            preview ?? <p className="text-[13px] text-muted">This kind of file isn&apos;t shown in the page. Download it to open it.</p>
          )}
        </>
      )}
    </section>
  );
}

/** A list of files: each opens its own page (the file, its text and the records read from it). */
export function FileRows({
  files,
  compact,
  sortNewest = true,
  hideInlineImages,
}: {
  files: FileHitWithContext[];
  compact?: boolean;
  sortNewest?: boolean;
  hideInlineImages?: boolean;
}) {
  const [showInline, setShowInline] = useState(false);
  const ordered = useMemo(() => (sortNewest ? sortFilesNewestFirst(files) : files), [files, sortNewest]);
  const collapseInline = hideInlineImages ?? Boolean(compact);
  const { primary, inline } = useMemo(() => {
    const main: FileHitWithContext[] = [];
    const sig: FileHitWithContext[] = [];
    for (const f of ordered) {
      if (isInlineSignatureImage(f)) sig.push(f);
      else main.push(f);
    }
    if (main.length === 0) return { primary: ordered, inline: [] as FileHitWithContext[] };
    return { primary: main, inline: sig };
  }, [ordered]);

  const visible = collapseInline && !showInline ? primary : [...primary, ...inline];

  return (
    <div className="space-y-1.5">
      <ul className="divide-y divide-border/60" data-testid="file-rows">
        {visible.map((f) => {
          const ctx = fileContext(f);
          const day = fileDay(f.at);
          const meta = [fileWhere(f), day, compact ? "" : fileSize(f.size), f.original === "text_only" || f.can_open === false ? "text only" : ""]
            .filter(Boolean)
            .join(" · ");
          return (
            <li key={f.handle} className="flex items-baseline hover:bg-row-on">
              <Link href={fileOpenHref(f)} className="group flex min-w-0 flex-1 items-baseline gap-3 px-1.5 py-2">
                <span className="min-w-0 flex-1">
                  <span className="flex items-baseline gap-2">
                    <span className="truncate text-[13px] font-medium text-fg group-hover:underline">{f.name}</span>
                    {ctx && (
                      <span className="min-w-0 flex-1 truncate text-[12px] text-muted" data-testid="file-row-context">
                        {ctx}
                      </span>
                    )}
                  </span>
                  <span className="block truncate text-[11.5px] text-faint">{meta}</span>
                </span>
                {day && !compact && (
                  <span className="shrink-0 text-[11.5px] tabular-nums text-faint">{day}</span>
                )}
              </Link>
              {safeHref(f.external_url) && (
                <a
                  href={safeHref(f.external_url)!}
                  target="_blank"
                  rel="noreferrer"
                  data-testid="file-row-external"
                  className="shrink-0 px-1.5 text-[11.5px] text-muted hover:text-fg hover:underline"
                >
                  {f.external_label || "Open in its system"}
                </a>
              )}
            </li>
          );
        })}
      </ul>
      {collapseInline && inline.length > 0 && (
        <button
          type="button"
          onClick={() => setShowInline((v) => !v)}
          data-testid="file-rows-toggle-inline"
          className="cursor-pointer px-1.5 text-[12px] text-muted hover:text-fg hover:underline"
        >
          {showInline
            ? "Hide inline signature images"
            : `Show ${inline.length} inline ${inline.length === 1 ? "image" : "images"}`}
        </button>
      )}
    </div>
  );
}

/** What a file list's status says, or null when it says nothing beyond its files. */
export function fileListNote(list: FileList | null): string | null {
  if (!list) return null;
  if (list.status === "invalid" || list.status === "partial") return list.why ?? null;
  return null;
}

/** The files linked to one record (its business row's handle, a version's handle or its object id),
 * as you may open them, with a way to find files named like the record. */
export function RecordFiles({ record, findName }: { record: string; findName?: string | null }) {
  const [items, setItems] = useState<FileHit[]>([]);
  const [last, setLast] = useState<FileList | null>(null);
  const [error, setError] = useState<unknown>(null);
  const [busy, setBusy] = useState(false);
  useEffect(() => {
    setItems([]);
    setLast(null);
    setError(null);
    if (!record) return;
    const c = new AbortController();
    setBusy(true);
    recordFiles(record, "", 10, c.signal)
      .then((r) => {
        if (!r || !Array.isArray(r.items)) throw new Error("unreadable");
        setItems(r.items);
        setLast(r);
      })
      .catch((e) => !c.signal.aborted && setError(e))
      .finally(() => !c.signal.aborted && setBusy(false));
    return () => c.abort();
  }, [record]);
  const more = () => {
    if (!last?.next || busy) return;
    setBusy(true);
    recordFiles(record, last.next, 25)
      .then((r) => {
        if (!r || !Array.isArray(r.items)) throw new Error("unreadable");
        setItems((cur) => [...cur, ...r.items.filter((i) => !cur.some((x) => x.handle === i.handle))]);
        setLast(r);
      })
      .catch((e) => setError(e))
      .finally(() => setBusy(false));
  };
  const name = (findName ?? "").trim();
  const note = fileListNote(last);
  return (
    <section data-testid="record-files" aria-labelledby="record-files-title" className="space-y-2">
      <h2 id="record-files-title" className="text-[13px] font-semibold text-fg">Files</h2>
      {error ? (
        <p className="text-[12.5px] text-muted">{plainError(error)}</p>
      ) : !last ? (
        <p className="text-[12.5px] text-muted">Finding the files linked to this record...</p>
      ) : (
        <>
          {note && <p className="text-[12.5px] text-muted">{note}</p>}
          {items.length > 0 ? (
            <FileRows files={items} compact />
          ) : (
            <p className="text-[12.5px] text-muted">No email attachment or SharePoint file you can open is linked to this record.</p>
          )}
          <div className="flex flex-wrap items-center gap-3 text-[12.5px]">
            {last.more && (
              <button type="button" onClick={more} disabled={busy} className="cursor-pointer font-medium text-accent hover:underline disabled:opacity-60" data-testid="record-files-more">
                {busy ? "Finding more..." : "Show more"}
              </button>
            )}
            {items.length > 0 && name.length >= 2 && (
              // an action under the list it extends, never a heading of its own (12-05 walk: it read as
              // an empty "Files named like" section)
              <Link href={`/ask?find=${encodeURIComponent(name)}`} className="font-medium text-accent hover:underline" data-testid="record-files-find">
                Search all files for {name}
              </Link>
            )}
          </div>
        </>
      )}
    </section>
  );
}
