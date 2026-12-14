"use client";

import { FileText, X } from "@/lib/icons";
import { cn } from "@/lib/cn";
import { sizeWords, type Attachment } from "@/lib/attachments";

export interface AttachmentTileItem {
  id: string;
  name: string;
  size?: number | null;
  image?: boolean;
  previewUrl?: string;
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
      {items.map((f) => {
        const ext = extOf(f.name);
        const isImgPreview = Boolean(f.image && f.previewUrl);
        return (
          <li
            key={f.id}
            data-testid="attachment-tile"
            title={f.name}
            className={cn(
              "group/tile relative overflow-hidden rounded-xl border border-border bg-bg/90 shadow-xs transition-colors hover:border-border-strong dark:bg-surface-2/90",
              isImgPreview ? "size-[84px]" : "flex h-[84px] w-[116px] flex-col justify-between p-2",
            )}
          >
            {isImgPreview ? (
              <>
                <a
                  href={f.previewUrl}
                  target="_blank"
                  rel="noopener noreferrer"
                  aria-label={`Open ${f.name}`}
                  className="block size-full cursor-zoom-in"
                >
                  {/* eslint-disable-next-line @next/next/no-img-element */}
                  <img
                    src={f.previewUrl}
                    alt={f.name}
                    className="size-full object-cover"
                  />
                </a>
                <span className="pointer-events-none absolute inset-x-0 bottom-0 truncate bg-black/60 px-1.5 py-0.5 text-[10px] font-medium text-white">
                  {f.name}
                </span>
              </>
            ) : (
              <>
                <div className="flex items-center justify-between gap-1">
                  <span
                    className={cn(
                      "inline-flex items-center gap-1 rounded-md border px-1.5 py-0.5 text-[10px] font-semibold tracking-[0.02em]",
                      badgeTone(ext),
                    )}
                  >
                    <FileText className="size-2.5 shrink-0" strokeWidth={2.2} aria-hidden />
                    {ext}
                  </span>
                </div>
                <div className="min-w-0 space-y-0.5">
                  <p className="line-clamp-2 break-words text-[11px] font-medium leading-[14px] text-fg">
                    {f.name}
                  </p>
                  {typeof f.size === "number" && f.size > 0 && (
                    <p className="text-[10px] leading-none text-muted tabular-nums">
                      {sizeWords(f.size)}
                    </p>
                  )}
                </div>
              </>
            )}

            {onRemove && (
              <button
                type="button"
                aria-label={`Remove ${f.name}`}
                onClick={() => onRemove(f.id)}
                className={cn(
                  "absolute top-1 right-1 inline-flex size-5 items-center justify-center rounded-full border transition-colors cursor-pointer",
                  isImgPreview
                    ? "border-white/25 bg-black/60 text-white hover:bg-black/80"
                    : "border-border bg-bg/95 text-muted hover:border-border-strong hover:text-fg",
                )}
              >
                <X className="size-3" strokeWidth={2.2} aria-hidden />
              </button>
            )}
          </li>
        );
      })}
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
