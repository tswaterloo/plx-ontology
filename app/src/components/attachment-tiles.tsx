"use client";

import { useEffect, useState } from "react";
import { FileText, X } from "@/lib/icons";
import { cn } from "@/lib/cn";
import { fetchApiFile } from "@/lib/api";
import { openHref } from "@/lib/api-links";
import { sizeWords, type Attachment } from "@/lib/attachments";

export interface AttachmentTileItem {
  id: string;
  name: string;
  size?: number | null;
  image?: boolean;
  /** this browser's own copy (the composer, a turn sent from this tab) */
  previewUrl?: string;
  /** the server's kept copy (`/api/instruct/files/<id>`): shown and opened through the
   * session's identity, so it opens later and in a reopened chat */
  url?: string;
}

/** The kept copy of an image, read with the session's identity (a Microsoft reader's token: a
 * bare image request carries none) as a local picture; null until it arrives, "failed" when it
 * could not be read. */
function useKeptImage(url: string | undefined): string | null | "failed" {
  const [src, setSrc] = useState<string | null | "failed">(null);
  useEffect(() => {
    if (!url) return;
    const ctl = new AbortController();
    let made: string | null = null;
    setSrc(null);
    fetchApiFile(url, ctl.signal)
      .then((res) => res.blob())
      .then((blob) => {
        if (ctl.signal.aborted) return;
        made = URL.createObjectURL(blob);
        setSrc(made);
      })
      .catch(() => {
        if (!ctl.signal.aborted) setSrc("failed");
      });
    return () => {
      ctl.abort();
      if (made) URL.revokeObjectURL(made);
    };
  }, [url]);
  return src;
}

function Tile({ f, onRemove }: { f: AttachmentTileItem; onRemove?: (id: string) => void }) {
  const kept = useKeptImage(f.image && !f.previewUrl ? f.url : undefined);
  const src = f.previewUrl ?? (typeof kept === "string" && kept !== "failed" ? kept : undefined);
  return <TileBody f={f} src={src} unread={kept === "failed"} onRemove={onRemove} />;
}

function extOf(name: string): string {
  const m = /\.([A-Za-z0-9]{2,5})$/.exec(name.trim());
  return m ? m[1].toUpperCase() : "FILE";
}

function badgeTone(ext: string): string {
  switch (ext) {
    case "PDF":
      return "bg-rose-500/15 text-rose-700 dark:text-rose-300 border-rose-500/25";
    case "XLSX":
    case "XLS":
    case "CSV":
      return "bg-emerald-500/15 text-emerald-700 dark:text-emerald-300 border-emerald-500/25";
    case "DOCX":
    case "DOC":
      return "bg-sky-500/15 text-sky-700 dark:text-sky-300 border-sky-500/25";
    case "PPTX":
    case "PPT":
      return "bg-amber-500/15 text-amber-700 dark:text-amber-300 border-amber-500/25";
    case "PNG":
    case "JPG":
    case "JPEG":
    case "GIF":
    case "WEBP":
      return "bg-violet-500/15 text-violet-700 dark:text-violet-300 border-violet-500/25";
    default:
      return "bg-surface-2 text-muted border-border";
  }
}

/**
 * Square file & image preview tiles shown both in the Ask composer (with remove
 * buttons) and on sent user turns so uploaded files are immediately visible.
 */
export function AttachmentTiles({
  items,
  onRemove,
  align = "start",
  testId = "attachments",
  className,
}: {
  items: AttachmentTileItem[];
  onRemove?: (id: string) => void;
  align?: "start" | "end";
  testId?: string;
  className?: string;
}) {
  if (items.length === 0) return null;
  return (
    <ul
      aria-label="Attachments"
      data-testid={testId}
      className={cn(
        "flex flex-wrap gap-2",
        align === "end" ? "justify-end" : "justify-start",
        className,
      )}
    >
      {items.map((f) => (
        <Tile key={f.id} f={f} onRemove={onRemove} />
      ))}
    </ul>
  );
}

export function fromAttachments(files: Attachment[]): AttachmentTileItem[] {
  return files.map((f) => ({
    id: f.id,
    name: f.name,
    size: f.size,
    image: f.image,
    previewUrl: f.previewUrl,
  }));
}

function TileBody({ f, src, unread, onRemove }: { f: AttachmentTileItem; src?: string; unread: boolean; onRemove?: (id: string) => void }) {
  const ext = extOf(f.name);
  const isImgPreview = Boolean(f.image && src);
  // this tab's own copy opens as a link; the server's kept copy through the session's identity
  const openKept = !f.previewUrl && f.url ? () => openHref(f.url!) : null;
  const card = (
    <>
      <div className="flex items-center justify-between gap-1">
        <span className={cn("inline-flex items-center gap-1 rounded-md border px-1.5 py-0.5 text-[10px] font-semibold tracking-[0.02em]", badgeTone(ext))}>
          <FileText className="size-2.5 shrink-0" strokeWidth={2.2} aria-hidden />
          {ext}
        </span>
      </div>
      <div className="min-w-0 space-y-0.5">
        <p className="line-clamp-2 break-words text-[11px] font-medium leading-[14px] text-fg">{f.name}</p>
        {unread ? (
          <p className="text-[10px] leading-none text-muted" data-testid="attachment-unread">Could not be shown</p>
        ) : (
          typeof f.size === "number" && f.size > 0 && <p className="text-[10px] leading-none text-muted tabular-nums">{sizeWords(f.size)}</p>
        )}
      </div>
    </>
  );
  return (
    <li
      data-testid="attachment-tile"
      title={f.name}
      className={cn(
        "group/tile relative overflow-hidden rounded-xl border border-border bg-bg/90 shadow-xs transition-colors hover:border-border-strong dark:bg-surface-2/90",
        isImgPreview ? "size-[84px]" : "h-[84px] w-[116px]",
      )}
    >
      {isImgPreview ? (
        <>
          {openKept ? (
            <button type="button" onClick={openKept} aria-label={`Open ${f.name}`} className="block size-full cursor-zoom-in">
              {/* eslint-disable-next-line @next/next/no-img-element */}
              <img src={src} alt={f.name} className="size-full object-cover" data-testid="attachment-kept-image" />
            </button>
          ) : (
            <a href={src} target="_blank" rel="noopener noreferrer" aria-label={`Open ${f.name}`} className="block size-full cursor-zoom-in">
              {/* eslint-disable-next-line @next/next/no-img-element */}
              <img src={src} alt={f.name} className="size-full object-cover" />
            </a>
          )}
          <span className="pointer-events-none absolute inset-x-0 bottom-0 truncate bg-black/60 px-1.5 py-0.5 text-[10px] font-medium text-white">{f.name}</span>
        </>
      ) : openKept ? (
        <button type="button" onClick={openKept} aria-label={`Open ${f.name}`} className="flex size-full cursor-pointer flex-col justify-between p-2 text-left">
          {card}
        </button>
      ) : (
        <div className="flex size-full flex-col justify-between p-2">{card}</div>
      )}

      {onRemove && (
        <button
          type="button"
          aria-label={`Remove ${f.name}`}
          onClick={() => onRemove(f.id)}
          className={cn(
            "absolute top-1 right-1 inline-flex size-5 items-center justify-center rounded-full border transition-colors cursor-pointer",
            isImgPreview ? "border-white/25 bg-black/60 text-white hover:bg-black/80" : "border-border bg-bg/95 text-muted hover:border-border-strong hover:text-fg",
          )}
        >
          <X className="size-3" strokeWidth={2.2} aria-hidden />
        </button>
      )}
    </li>
  );
}

type KeptNote = { name: string; size?: number | null; kind?: string | null; file_id?: string | null };

/** A turn's tiles: the files it was sent with in this tab (their own copies), each opening the
 * server's kept copy once the answer names it; a reopened chat's from its answer alone. */
export function turnTiles(sent: Attachment[] | undefined, kept: KeptNote[] | undefined, key: string): AttachmentTileItem[] {
  const notes = kept ?? [];
  const urlOf = (n: KeptNote | undefined) => (n?.file_id ? `/api/instruct/files/${n.file_id}` : undefined);
  if (sent && sent.length) {
    const left = [...notes];
    return fromAttachments(sent).map((t) => {
      const at = left.findIndex((n) => n.name === t.name);
      const n = at >= 0 ? left.splice(at, 1)[0] : undefined;
      return { ...t, url: urlOf(n) };
    });
  }
  return notes.map((n, i) => ({ id: `${key}-${i}`, name: n.name, size: n.size ?? null, image: n.kind === "image", url: urlOf(n) }));
}
