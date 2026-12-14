"use client";

import {
  ArrowUpRight,
  Check,
  CheckCircle2,
  ChevronRight,
  Download,
  FolderUp,
  Loader2,
  RotateCw,
  Search,
  X,
} from "@/lib/icons";
import { useCallback, useEffect, useMemo, useRef, useState } from "react";
import { createPortal } from "react-dom";
import { Button } from "@/components/ui/button";
import {
  browseSharePoint,
  checkSharePointSave,
  fetchMadeFile,
  uploadArtifactToSharePoint,
  type SharePointBrowse,
  type SharePointBrowseFolder,
  type SharePointFolderInfo,
  type SharePointLibrary,
  type SharePointOutcome,
  type SharePointUploadResponse,
} from "@/lib/api";
import { cn } from "@/lib/cn";
import { plainError } from "@/lib/errors";
import { safeHref } from "@/lib/format";
import type { ArtifactBadgeType, GalleryArtifact } from "./artifacts-studio";

const UPLOAD_FORMATS = [
  { id: "xlsx", label: ".xlsx" },
  { id: "docx", label: ".docx" },
  { id: "pptx", label: ".pptx" },
  { id: "csv", label: ".csv" },
  { id: "pdf", label: ".pdf" },
] as const;

const MADE_FILE = /\/api\/instruct\/files\/f_[0-9a-f]{24}/;

function defaultFormatForType(type: ArtifactBadgeType): string {
  switch (type) {
    case "Sheet":
    case "Chart":
      return "xlsx";
    case "Slides":
      return "pptx";
    default:
      return "docx";
  }
}

/** The name the file gets in SharePoint: the title with the format's extension. */
export function saveName(title: string, format: string): string {
  const base = title.trim().replace(/\.(docx|xlsx|pptx|pdf|csv)$/i, "") || "Document";
  return `${base}.${format}`;
}

/** A library as the person reads it: "Site · Library", or once when both say the same ("OneDrive"). */
export function libraryLabel(lib: Pick<SharePointLibrary, "site" | "library">): string {
  return lib.site === lib.library ? lib.site : `${lib.site} · ${lib.library}`;
}

/** Where the picker is: the libraries, a folder (with its trail), or a search. */
type Place =
  | { kind: "libraries" }
  | { kind: "folder"; drive_id: string; folder_id: string }
  | { kind: "search"; q: string };

/** A download through the signed-in call: a refused one says why, never saves an error page. */
async function downloadThrough(url: string, name: string): Promise<void> {
  const blob = await fetchMadeFile(url);
  const href = URL.createObjectURL(blob);
  const a = document.createElement("a");
  a.href = href;
  a.download = name;
  document.body.appendChild(a);
  a.click();
  a.remove();
  setTimeout(() => URL.revokeObjectURL(href), 10_000);
}

export function SharePointUploadPopover({
  artifact,
  defaultFormat,
  onClose,
}: {
  artifact: GalleryArtifact;
  /** Loaded by older callers; the dialog browses the directory itself. */
  folders?: SharePointFolderInfo[];
  defaultFormat?: string;
  onClose: () => void;
}) {
  const madeFile = MADE_FILE.test(artifact.href ?? "");
  const [format, setFormat] = useState(() => defaultFormat || defaultFormatForType(artifact.type));
  const [name, setName] = useState(() => saveName(artifact.title, defaultFormat || defaultFormatForType(artifact.type)));
  const nameEdited = useRef(false);
  const [place, setPlace] = useState<Place>({ kind: "libraries" });
  const [query, setQuery] = useState("");
  const [page, setPage] = useState<SharePointBrowse | null>(null);
  const [rows, setRows] = useState<(SharePointLibrary | SharePointBrowseFolder)[]>([]);
  const [browseError, setBrowseError] = useState<string | null>(null);
  const [loading, setLoading] = useState(false);
  const [chosen, setChosen] = useState<SharePointBrowseFolder | null>(null);
  const [check, setCheck] = useState<SharePointOutcome | null>(null);
  const [checking, setChecking] = useState(false);
  const [mounted, setMounted] = useState(false);
  const [submitting, setSubmitting] = useState(false);
  const [error, setError] = useState<string | null>(null);
  const [result, setResult] = useState<SharePointUploadResponse | null>(null);
  const [downloading, setDownloading] = useState(false);
  const [downloadError, setDownloadError] = useState<string | null>(null);
  // a file made from the text when the save was tried: downloadable whatever its outcome
  const [keptUrl, setKeptUrl] = useState<string | null>(null);
  useEffect(() => setMounted(true), []);

  useEffect(() => {
    const onKey = (e: KeyboardEvent) => {
      if (e.key === "Escape") onClose();
    };
    window.addEventListener("keydown", onKey);
    return () => window.removeEventListener("keydown", onKey);
  }, [onClose]);

  useEffect(() => {
    if (!nameEdited.current) setName(saveName(artifact.title, format));
  }, [artifact.title, format]);

  // the folder list for where the picker is (a page; "Show more" reaches every row)
  const load = useCallback(
    (where: Place, offset: number, signal?: AbortSignal) => {
      setLoading(true);
      setBrowseError(null);
      const ask =
        where.kind === "libraries"
          ? { offset }
          : where.kind === "folder"
            ? { drive_id: where.drive_id, folder_id: where.folder_id, offset }
            : { q: where.q, offset };
      browseSharePoint(ask, signal)
        .then((got) => {
          if (signal?.aborted) return;
          setPage(got);
          const next = (got.kind === "libraries" ? got.libraries : got.folders) ?? [];
          setRows((prev) => (offset === 0 ? next : [...prev, ...next]));
          if (got.kind === "folder" && got.folder && offset === 0) setChosen(got.folder);
        })
        .catch((err) => {
          if (!signal?.aborted) setBrowseError(plainError(err));
        })
        .finally(() => {
          if (!signal?.aborted) setLoading(false);
        });
    },
    [],
  );

  useEffect(() => {
    const ctl = new AbortController();
    load(place, 0, ctl.signal);
    return () => ctl.abort();
  }, [place, load]);

  // a typed search runs after a pause; clearing it goes back to where the picker was
  const lastPlace = useRef<Place>({ kind: "libraries" });
  useEffect(() => {
    const q = query.trim();
    const t = setTimeout(() => {
      if (q) {
        setPlace((p) => {
          if (p.kind !== "search") lastPlace.current = p;
          return { kind: "search", q };
        });
      } else {
        setPlace((p) => (p.kind === "search" ? lastPlace.current : p));
      }
    }, 250);
    return () => clearTimeout(t);
  }, [query]);

  // the chosen folder read live: can this person save this name there now
  const runCheck = useCallback(() => {
    if (!chosen || !name.trim()) {
      setCheck(null);
      return () => undefined;
    }
    const ctl = new AbortController();
    setChecking(true);
    setCheck(null);
    checkSharePointSave(chosen.drive_id, chosen.folder_id, name.trim(), ctl.signal)
      .then((got) => {
        if (!ctl.signal.aborted) setCheck(got);
      })
      .catch((err) => {
        if (!ctl.signal.aborted)
          setCheck({ status: "error", reason: "error", message: plainError(err), retry: true });
      })
      .finally(() => {
        if (!ctl.signal.aborted) setChecking(false);
      });
    return () => ctl.abort();
  }, [chosen, name]);

  useEffect(() => {
    const t = setTimeout(runCheck, 300);
    return () => clearTimeout(t);
  }, [runCheck]);

  const retryable = !!error && !!check?.retry;
  const canSave = !!chosen && !submitting && ((check?.status === "ok" && !check.taken) || retryable);

  async function handleSubmit(e: React.FormEvent) {
    e.preventDefault();
    if (!chosen || !canSave) return;
    setSubmitting(true);
    setError(null);
    try {
      const res = await uploadArtifactToSharePoint({
        title: artifact.title,
        format,
        drive_id: chosen.drive_id,
        folder_id: chosen.folder_id,
        name: name.trim(),
        confirm: true,
        artifact_id: artifact.id,
        source_url: artifact.href,
      });
      if (res.download_url) setKeptUrl(res.download_url);
      if (res.status === "saved") setResult(res);
      else {
        setCheck(res);
        setError(res.message || "SharePoint did not save the file.");
      }
    } catch (err) {
      setError(plainError(err));
    } finally {
      setSubmitting(false);
    }
  }

  async function handleDownload(url: string, fileName: string) {
    setDownloading(true);
    setDownloadError(null);
    try {
      await downloadThrough(url, fileName);
    } catch (err) {
      setDownloadError(plainError(err));
    } finally {
      setDownloading(false);
    }
  }

  const trail = useMemo(() => {
    if (place.kind !== "folder" || !page || page.kind !== "folder") return [];
    return (page.trail ?? []).map((t, i) => ({
      ...t,
      label: i === 0 && page.library ? libraryLabel(page.library) : t.name,
    }));
  }, [place, page]);

  if (!mounted) return null;

  const madeUrl = madeFile ? safeHref(artifact.href) : keptUrl ? safeHref(keptUrl) : null;
  const where = result?.folder?.personal ? "OneDrive" : "SharePoint";

  const modalTree = (
    <div data-dir="w" className="contents">
      <div
        className="fixed inset-0 z-50 flex items-center justify-center bg-[var(--w-scrim)] p-4 backdrop-blur-xs"
        role="presentation"
        onClick={(e) => {
          if (e.target === e.currentTarget) onClose();
        }}
      >
      <div
        role="dialog"
        aria-modal="true"
        aria-labelledby="sp-upload-title"
        data-testid="sharepoint-upload-popover"
        className="glass plx-panel-animate w-full max-w-[480px] rounded-[16px] border border-border/80 bg-bg/95 shadow-[var(--w-shadow-2)]"
      >
        <div className="flex items-start justify-between gap-3 border-b border-border px-5 py-4">
          <div className="min-w-0 flex-1 space-y-1">
            <div className="flex items-center gap-1.5 text-[11.5px] font-medium text-muted">
              <FolderUp className="size-3.5" aria-hidden />
              <span>Save to SharePoint</span>
            </div>
            <h3
              id="sp-upload-title"
              title={artifact.title}
              className="line-clamp-2 break-words text-[14.5px] leading-5 font-semibold tracking-[-0.01em] text-fg"
            >
              {artifact.title}
            </h3>
          </div>
          <button
            type="button"
            onClick={onClose}
            aria-label="Close SharePoint dialog"
            className="flex size-7 shrink-0 cursor-pointer items-center justify-center rounded-md text-muted transition-colors hover:bg-hover hover:text-fg"
          >
            <X className="size-4" aria-hidden />
          </button>
        </div>

        {result ? (
          <div className="space-y-4 p-5" data-testid="sp-upload-result">
            <div className="rounded-lg border border-ok-line bg-ok-soft p-3.5 text-[13px] text-fg">
              <div className="flex items-start gap-2.5">
                <CheckCircle2 className="mt-0.5 size-4 shrink-0 text-ok" aria-hidden />
                <div className="min-w-0 space-y-1">
                  <p className="font-semibold">Saved to {where}</p>
                  <p className="text-[12.5px] leading-relaxed text-muted">
                    {where} has the file: it was read back after the save.
                  </p>
                </div>
              </div>
              <dl className="mt-3 grid grid-cols-[auto_1fr] gap-x-3 gap-y-1 border-t border-border/70 pt-2.5 text-[12px]">
                <dt className="text-faint">File</dt>
                <dd className="truncate font-mono text-fg">{result.filename}</dd>
                <dt className="text-faint">Folder</dt>
                <dd className="truncate font-mono text-fg">{result.folder.location}</dd>
                {safeHref(result.web_url) && (
                  <>
                    <dt className="text-faint">Link</dt>
                    <dd className="truncate">
                      <a
                        href={safeHref(result.web_url)!}
                        target="_blank"
                        rel="noreferrer"
                        data-testid="sp-upload-link"
                        className="font-mono text-fg underline underline-offset-2"
                      >
                        {result.web_url}
                      </a>
                    </dd>
                  </>
                )}
              </dl>
            </div>

            {downloadError && (
              <p role="alert" className="rounded-md border border-late/40 bg-late/10 px-3 py-2 text-[12.5px] text-late">
                {downloadError}
              </p>
            )}
            <div className="flex flex-wrap items-center justify-between gap-2">
              <div className="flex flex-wrap items-center gap-2">
                {safeHref(result.download_url) && (
                  <button
                    type="button"
                    onClick={() => void handleDownload(result.download_url, result.filename)}
                    disabled={downloading}
                    data-testid="sp-upload-download"
                    className="inline-flex h-8 cursor-pointer items-center gap-1.5 rounded-md border border-border-strong bg-bg px-3 text-[12.5px] font-medium text-fg transition-colors hover:bg-hover"
                  >
                    <Download className="size-3.5" aria-hidden />
                    <span>Download file</span>
                  </button>
                )}
                {safeHref(result.web_url) && (
                  <a
                    href={safeHref(result.web_url)!}
                    target="_blank"
                    rel="noreferrer"
                    data-testid="sp-upload-open"
                    className="inline-flex h-8 items-center gap-1.5 rounded-md bg-accent px-3 text-[12.5px] font-medium text-accent-fg transition-colors hover:opacity-90"
                  >
                    <span>Open in {where}</span>
                    <ArrowUpRight className="size-3.5" aria-hidden />
                  </a>
                )}
              </div>
              <Button type="button" variant="secondary" size="sm" onClick={onClose}>
                Done
              </Button>
            </div>
          </div>
        ) : (
          <form onSubmit={handleSubmit} className="space-y-4 p-5">
            <div className="space-y-1.5">
              <label htmlFor="sp-upload-search" className="block text-[12px] font-medium text-muted">
                Destination folder
              </label>
              <div className="relative">
                <Search className="pointer-events-none absolute top-1/2 left-2.5 size-3.5 -translate-y-1/2 text-faint" aria-hidden />
                <input
                  id="sp-upload-search"
                  type="search"
                  value={query}
                  onChange={(e) => setQuery(e.target.value)}
                  placeholder="Search folders by name"
                  data-testid="sp-upload-search"
                  className="h-9 w-full rounded-md border border-border-strong bg-bg pr-3 pl-8 text-[13px] text-fg placeholder:text-faint focus:border-accent/60 focus:outline-none"
                />
              </div>
              <nav aria-label="Folder path" className="flex min-h-5 flex-wrap items-center gap-0.5 text-[11.5px] text-muted" data-testid="sp-upload-trail">
                <button
                  type="button"
                  onClick={() => {
                    setQuery("");
                    setChosen(null);
                    setPlace({ kind: "libraries" });
                  }}
                  className="cursor-pointer rounded px-1 hover:bg-hover hover:text-fg"
                >
                  All locations
                </button>
                {place.kind === "search" && (
                  <>
                    <ChevronRight className="size-3 text-faint" aria-hidden />
                    <span className="px-1">Results for “{place.q}”</span>
                  </>
                )}
                {trail.map((t) => (
                  <span key={t.folder_id} className="flex items-center gap-0.5">
                    <ChevronRight className="size-3 text-faint" aria-hidden />
                    <button
                      type="button"
                      onClick={() =>
                        place.kind === "folder" &&
                        setPlace({ kind: "folder", drive_id: place.drive_id, folder_id: t.folder_id })
                      }
                      className="max-w-[160px] cursor-pointer truncate rounded px-1 hover:bg-hover hover:text-fg"
                    >
                      {t.label}
                    </button>
                  </span>
                ))}
              </nav>
              <div
                className="max-h-48 space-y-1 overflow-y-auto rounded-md border border-border bg-bg/70 p-1.5"
                data-testid="sp-upload-folders"
                aria-busy={loading}
              >
                {browseError && (
                  <div className="flex items-center justify-between gap-2 px-2 py-1 text-[12px] text-late" role="alert">
                    <span>{browseError}</span>
                    <button type="button" onClick={() => load(place, 0)} className="inline-flex cursor-pointer items-center gap-1 text-muted hover:text-fg">
                      <RotateCw className="size-3" aria-hidden />
                      Retry
                    </button>
                  </div>
                )}
                {!browseError && !loading && rows.length === 0 && (
                  <p className="px-2 py-1 text-[12px] text-faint">
                    {place.kind === "search" ? "No folder matches." : place.kind === "folder" ? "No sub-folders here." : "No SharePoint locations you can browse."}
                  </p>
                )}
                {rows.map((row) => {
                  const isLibrary = !("location" in row);
                  const key = `${row.drive_id}:${row.folder_id}`;
                  const selected = !!chosen && chosen.drive_id === row.drive_id && chosen.folder_id === row.folder_id;
                  const label = isLibrary
                    ? libraryLabel(row as SharePointLibrary)
                    : place.kind === "search"
                      ? (row as SharePointBrowseFolder).location
                      : (row as SharePointBrowseFolder).name;
                  const note = isLibrary ? (row as SharePointLibrary).note : "";
                  return (
                    <button
                      key={key}
                      type="button"
                      onClick={() => {
                        setQuery("");
                        setPlace({ kind: "folder", drive_id: row.drive_id, folder_id: row.folder_id });
                      }}
                      data-testid="sp-upload-folder"
                      className={cn(
                        "flex w-full cursor-pointer items-center justify-between gap-2 rounded px-2 py-1 text-left text-[12px] transition-colors",
                        selected ? "bg-surface-2 font-medium text-fg" : "text-muted hover:bg-hover hover:text-fg",
                      )}
                    >
                      <span className="min-w-0">
                        <span className="block truncate font-mono text-[11.5px]">{label}</span>
                        {note && (
                          <span className="block truncate text-[11px] text-faint" data-testid="sp-upload-folder-note">
                            {note}
                          </span>
                        )}
                      </span>
                      <span className="flex shrink-0 items-center gap-1.5 text-[11px] text-faint">
                        {selected && <Check className="size-3 text-fg" aria-hidden />}
                        <ChevronRight className="size-3" aria-hidden />
                      </span>
                    </button>
                  );
                })}
                {loading && (
                  <p className="flex items-center gap-1.5 px-2 py-1 text-[12px] text-faint">
                    <Loader2 className="size-3 animate-spin" aria-hidden />
                    Loading folders
                  </p>
                )}
                {!loading && page?.next_offset != null && (
                  <button
                    type="button"
                    onClick={() => load(place, page.next_offset!)}
                    className="w-full cursor-pointer rounded px-2 py-1 text-left text-[12px] text-muted hover:bg-hover hover:text-fg"
                  >
                    Show more ({page.total - rows.length} more)
                  </button>
                )}
              </div>
            </div>

            <div className="space-y-1.5">
              <label htmlFor="sp-upload-name" className="block text-[12px] font-medium text-muted">
                File name
              </label>
              <input
                id="sp-upload-name"
                type="text"
                value={name}
                onChange={(e) => {
                  nameEdited.current = true;
                  setName(e.target.value);
                }}
                data-testid="sp-upload-name"
                className="h-9 w-full rounded-md border border-border-strong bg-bg px-3 font-mono text-[12.5px] text-fg placeholder:text-faint focus:border-accent/60 focus:outline-none"
              />
            </div>

            {!madeFile && (
              <div className="space-y-1.5">
                <span className="block text-[12px] font-medium text-muted">File format</span>
                <div
                  role="group"
                  aria-label="Export file format"
                  className="liquid-glass-pill inline-flex flex-wrap items-center gap-0.5 rounded-lg p-0.5"
                >
                  {UPLOAD_FORMATS.map((opt) => {
                    const active = format === opt.id;
                    return (
                      <button
                        key={opt.id}
                        type="button"
                        aria-pressed={active}
                        onClick={() => setFormat(opt.id)}
                        className={cn(
                          "inline-flex h-7 cursor-pointer items-center rounded-md px-2.5 font-mono text-[11.5px] font-medium transition-colors",
                          active ? "liquid-glass-active" : "text-muted hover:text-fg",
                        )}
                      >
                        {opt.label}
                      </button>
                    );
                  })}
                </div>
              </div>
            )}

            <div className="space-y-1 text-[12px]" data-testid="sp-upload-status" aria-live="polite">
              {chosen ? (
                <p className="truncate font-mono text-[11.5px] text-fg" title={chosen.location}>
                  {chosen.location}
                </p>
              ) : (
                <p className="text-faint">Open a folder to save into it.</p>
              )}
              {chosen && checking && (
                <p className="flex items-center gap-1.5 text-faint">
                  <Loader2 className="size-3 animate-spin" aria-hidden />
                  Checking your access in SharePoint
                </p>
              )}
              {chosen && !checking && check?.status === "ok" && !check.taken && (
                <p className="text-muted">Saves a copy here without replacing anything.</p>
              )}
              {chosen && !checking && check?.status === "ok" && check.taken && (
                <p className="text-late">
                  A file with this name is already there; nothing is overwritten.{" "}
                  {check.free_name && (
                    <button
                      type="button"
                      data-testid="sp-upload-use-free-name"
                      onClick={() => {
                        nameEdited.current = true;
                        setName(check.free_name!);
                      }}
                      className="cursor-pointer font-medium text-fg underline underline-offset-2"
                    >
                      Use {check.free_name}
                    </button>
                  )}
                </p>
              )}
              {chosen && !checking && check && check.status !== "ok" && !error && (
                <p className="text-late">
                  {check.message}{" "}
                  {check.retry && (
                    <button type="button" onClick={runCheck} className="cursor-pointer font-medium text-fg underline underline-offset-2">
                      Try again
                    </button>
                  )}
                </p>
              )}
            </div>

            {error && (
              <div
                role="alert"
                data-testid="sp-upload-error"
                className="rounded-md border border-late/40 bg-late/10 px-3 py-2 text-[12.5px] text-late"
              >
                <p>{error}</p>
                {check?.free_name && check.reason === "name_taken" && (
                  <button
                    type="button"
                    onClick={() => {
                      nameEdited.current = true;
                      setError(null);
                      setName(check.free_name!);
                    }}
                    className="mt-1 cursor-pointer font-medium text-fg underline underline-offset-2"
                  >
                    Use {check.free_name}
                  </button>
                )}
              </div>
            )}
            {downloadError && (
              <p role="alert" className="rounded-md border border-late/40 bg-late/10 px-3 py-2 text-[12.5px] text-late">
                {downloadError}
              </p>
            )}

            <div className="flex items-center justify-between gap-2 border-t border-border pt-3.5">
              <div>
                {madeUrl && (
                  <button
                    type="button"
                    onClick={() => void handleDownload(madeUrl, name.trim() || artifact.title)}
                    disabled={downloading}
                    data-testid="sp-upload-download"
                    className="inline-flex h-8 cursor-pointer items-center gap-1.5 rounded-md px-2 text-[12.5px] font-medium text-muted transition-colors hover:bg-hover hover:text-fg"
                  >
                    {downloading ? <Loader2 className="size-3.5 animate-spin" aria-hidden /> : <Download className="size-3.5" aria-hidden />}
                    <span>Download</span>
                  </button>
                )}
              </div>
              <div className="flex items-center gap-2">
                <Button type="button" variant="secondary" size="md" onClick={onClose}>
                  Cancel
                </Button>
                <Button
                  type="submit"
                  variant="primary"
                  size="md"
                  disabled={!canSave}
                  data-testid="sp-upload-submit"
                >
                  {submitting ? (
                    <>
                      <Loader2 className="size-3.5 animate-spin" aria-hidden />
                      <span>Saving</span>
                    </>
                  ) : retryable ? (
                    <>
                      <RotateCw className="size-3.5" aria-hidden />
                      <span>Try again</span>
                    </>
                  ) : (
                    <>
                      <FolderUp className="size-3.5" aria-hidden />
                      <span>Save here</span>
                    </>
                  )}
                </Button>
              </div>
            </div>
          </form>
        )}
      </div>
      </div>
    </div>
  );

  return createPortal(modalTree, document.body);
}
