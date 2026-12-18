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
import * as Dialog from "@radix-ui/react-dialog";
import { Button } from "@/components/ui/button";
import {
  browseSharePoint,
  checkSharePointSave,
  fetchMadeFile,
  makeFileByModel,
  uploadArtifactToSharePoint,
  type SharePointBrowse,
  type SharePointBrowseFolder,
  type SharePointFolderInfo,
  type SharePointLibrary,
  type SharePointOutcome,
  type SharePointUploadResponse,
} from "@/lib/api";
import { cn } from "@/lib/cn";
import { ApiError, plainError } from "@/lib/errors";
import { formatDate, safeHref } from "@/lib/format";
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

// every extension a title may already end in comes off before the format's own goes on: a
// name never carries two (12-15: a page offered as `petra-fy-growth.html.docx`)
const FILE_EXTS = /(?:\.(?:docx|xlsx|xlsm|pdf|pptx|csv|xls|doc|ppt|html|htm|md|txt))+$/i;

/** The name the file gets in SharePoint: the title with the format's extension and no other. */
export function saveName(title: string, format: string): string {
  const base = title.trim().replace(FILE_EXTS, "").replace(/[ .]+$/, "") || "Document";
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

/** A folder the person picked by clicking (``onPick``), or one to open the dialog at. */
export type PickedFolder = Pick<SharePointBrowseFolder, "drive_id" | "folder_id" | "location">;

export function SharePointUploadPopover({
  artifact,
  defaultFormat,
  initialFolder,
  onPick,
  onClose,
}: {
  artifact: GalleryArtifact;
  /** Loaded by older callers; the dialog browses the directory itself. */
  folders?: SharePointFolderInfo[];
  defaultFormat?: string;
  /** Open at this folder (one the person picked before), still checked live. */
  initialFolder?: Pick<PickedFolder, "drive_id" | "folder_id"> | null;
  /** Choose a folder only (no file is saved): the picked folder, after its live check. */
  onPick?: (folder: PickedFolder) => void;
  onClose: () => void;
}) {
  const madeFile = MADE_FILE.test(artifact.href ?? "");
  const [format, setFormat] = useState(() => defaultFormat || defaultFormatForType(artifact.type));
  const [name, setName] = useState(() => saveName(artifact.title, defaultFormat || defaultFormatForType(artifact.type)));
  const nameEdited = useRef(false);
  const [place, setPlace] = useState<Place>(() =>
    initialFolder ? { kind: "folder", drive_id: initialFolder.drive_id, folder_id: initialFolder.folder_id } : { kind: "libraries" });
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
  const [making, setMaking] = useState<string | null>(null);
  const [result, setResult] = useState<SharePointUploadResponse | null>(null);
  const [downloading, setDownloading] = useState(false);
  const [downloadError, setDownloadError] = useState<string | null>(null);
  // a file made from the text when the save was tried: downloadable whatever its outcome
  const [keptUrl, setKeptUrl] = useState<string | null>(null);
  useEffect(() => setMounted(true), []);

  useEffect(() => {
    if (!nameEdited.current) setName(saveName(artifact.title, format));
  }, [artifact.title, format]);

  // the folder list for where the picker is (a page; "Show more" reaches every row)
  // the dialog opens on a place a save works: the folders they saved into before and the ones
  // they changed files in, listed first, else their own OneDrive (12-15: a team-site save needs their own Microsoft
  // sign-in, still waiting on admin approval); once, and never over a folder they were sent
  // to or one they went to themselves
  const defaulted = useRef(!!initialFolder);
  const [teamSitesClosed, setTeamSitesClosed] = useState(false);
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
          if (got.kind === "libraries") {
            const libs = got.libraries ?? [];
            if (libs.some((l) => !l.personal && !!l.note)) setTeamSitesClosed(true);
            const own = libs.find((l) => l.personal);
            const offered = (got.recent ?? []).length + (got.suggested ?? []).length > 0 || got.suggested_status === "reading";
            if (!defaulted.current && offset === 0 && own && !offered) {
              defaulted.current = true;
              setPlace({ kind: "folder", drive_id: own.drive_id, folder_id: own.folder_id });
              return;
            }
            defaulted.current = true;
          }
          setPage(got);
          const next = (got.kind === "libraries" ? got.libraries : got.folders) ?? [];
          setRows((prev) => (offset === 0 ? next : [...prev, ...next]));
          // the same folder read again (a refresh, suggestions arriving) is the same choice: its
          // live check is not run again, so a shown "Use <free name>" never blinks away (12-17)
          if (got.kind === "folder" && got.folder && offset === 0) {
            const folder = got.folder;
            setChosen((cur) => (cur && cur.drive_id === folder.drive_id && cur.folder_id === folder.folder_id ? cur : folder));
          }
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

  // the server reads who changed files where in the background: the list is read again once
  // when that read has had time to finish, so its folders join without reopening the dialog
  const suggestedReading = place.kind === "libraries" && page?.kind === "libraries" && page.suggested_status === "reading";
  useEffect(() => {
    if (!suggestedReading) return;
    const ctl = new AbortController();
    const t = setTimeout(() => load({ kind: "libraries" }, 0, ctl.signal), 12_000);
    return () => {
      clearTimeout(t);
      ctl.abort();
    };
  }, [suggestedReading, load]);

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
      // nothing to check: no check is running (one stopped when the name was emptied said
      // "Checking" until the next one)
      setCheck(null);
      setChecking(false);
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
    // a check still running for an earlier folder or name is stopped, never left to answer later
    let stop: () => void = () => undefined;
    const t = setTimeout(() => {
      stop = runCheck();
    }, 300);
    return () => {
      clearTimeout(t);
      stop();
    };
  }, [runCheck]);

  const retryable = !!error && !!check?.retry;
  const canSave = !!chosen && !submitting && ((check?.status === "ok" && (!check.taken || !!onPick)) || retryable);

  async function handleSubmit(e: React.FormEvent) {
    e.preventDefault();
    if (!chosen || !canSave) return;
    if (onPick) {
      onPick({ drive_id: chosen.drive_id, folder_id: chosen.folder_id, location: chosen.location });
      onClose();
      return;
    }
    setSubmitting(true);
    setError(null);
    try {
      const upload = (source: string | undefined) =>
        uploadArtifactToSharePoint({
          title: artifact.title,
          format,
          drive_id: chosen.drive_id,
          folder_id: chosen.folder_id,
          name: name.trim(),
          confirm: true,
          artifact_id: artifact.id,
          source_url: source,
        });
      let res;
      try {
        res = await upload(artifact.href);
      } catch (err) {
        // an answer with no file made of it: the model makes the file (owner 12-14: no house
        // layout), then that file is saved under the same confirm
        if (!(err instanceof ApiError && err.code === "no_made_file") || !artifact.id.startsWith("chat:")) throw err;
        const made = await makeFileByModel(
          { kind: format as "docx" | "pptx" | "pdf" | "xlsx" | "csv", name: name.trim() || artifact.title, chat: artifact.id },
          setMaking,
        );
        setMaking(null);
        res = await upload(made.download_url);
      }
      if (res.download_url) setKeptUrl(res.download_url);
      if (res.status === "saved") setResult(res);
      else {
        setCheck(res);
        setError(res.message || "SharePoint did not save the file.");
      }
    } catch (err) {
      setError(err instanceof ApiError && err.code === "not_made" && err.detail ? err.detail : plainError(err));
    } finally {
      setMaking(null);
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

  // its own dialog layer (Radix): opened from inside another modal (the library's viewer,
  // an expanded preview) it stacks on it and takes the pointer and focus; a bare portal under
  // <body> inherited the outer modal's pointer-events: none (12-15)
  const modalTree = (
    <Dialog.Root open onOpenChange={(open) => !open && onClose()}>
      <Dialog.Portal>
      <Dialog.Overlay data-dir="w" className="fixed inset-0 z-[70] bg-[var(--w-scrim)] backdrop-blur-xs" />
      <Dialog.Content
        data-dir="w"
        aria-labelledby="sp-upload-title"
        aria-describedby={undefined}
        data-testid="sharepoint-upload-popover"
        className="glass plx-panel-animate fixed left-1/2 top-1/2 z-[70] w-[calc(100%-2rem)] max-w-[480px] -translate-x-1/2 -translate-y-1/2 rounded-[16px] border border-border/80 bg-bg/95 shadow-[var(--w-shadow-2)] outline-none"
      >
        <div className="flex items-start justify-between gap-3 border-b border-border px-5 py-4">
          <div className="min-w-0 flex-1 space-y-1">
            <div className="flex items-center gap-1.5 text-[11.5px] font-medium text-muted">
              <FolderUp className="size-3.5" aria-hidden />
              <span>{onPick ? "Choose where to save" : "Save to SharePoint"}</span>
            </div>
            <Dialog.Title asChild>
              <h3
                id="sp-upload-title"
                title={artifact.title}
                className="line-clamp-2 break-words text-[14.5px] leading-5 font-semibold tracking-[-0.01em] text-fg"
              >
                {artifact.title}
              </h3>
            </Dialog.Title>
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
            {teamSitesClosed && (
              <p className="rounded-md border border-border bg-surface/60 px-3 py-2 text-[12px] leading-relaxed text-muted" data-testid="sp-upload-team-sites-note">
                Team sites can&apos;t be saved to yet: that needs your own Microsoft sign-in, which is waiting on admin approval.
                Your OneDrive works.
              </p>
            )}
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
                {!browseError && place.kind === "folder" && (page?.live?.status === "unreachable" || page?.live?.status === "partial") && (
                  <p className="px-2 py-1 text-[11.5px] text-faint" data-testid="sp-upload-live-note">
                    {page.live.status === "partial"
                      ? "This folder holds more than SharePoint returns in one read; folders made recently may be missing here."
                      : "SharePoint could not be read just now: these are the folders as last recorded, and one made since may be missing."}
                  </p>
                )}
                {!browseError && !loading && rows.length === 0 && (
                  <p className="px-2 py-1 text-[12px] text-faint">
                    {place.kind === "search" ? "No folder matches." : place.kind === "folder" ? "No sub-folders here." : "No SharePoint locations you can browse."}
                  </p>
                )}
                {place.kind === "libraries" && ((page?.recent?.length ?? 0) > 0 || (page?.suggested?.length ?? 0) > 0) && (
                  <div className="pb-1" data-testid="sp-upload-recent">
                    {[
                      { key: "recent", title: "Where you saved before", rows: page?.recent ?? [] },
                      { key: "suggested", title: "Folders you changed files in", rows: page?.suggested ?? [] },
                    ]
                      .filter((g) => g.rows.length > 0)
                      .map((g) => (
                        <div key={g.key} data-testid={`sp-upload-${g.key}-group`}>
                          <p className="px-2 pt-0.5 pb-1 text-[11px] font-medium text-faint">{g.title}</p>
                          {g.rows.map((r) => (
                            <button
                              key={`${g.key}:${r.drive_id}:${r.folder_id}`}
                              type="button"
                              onClick={() => {
                                setQuery("");
                                setPlace({ kind: "folder", drive_id: r.drive_id, folder_id: r.folder_id });
                              }}
                              data-testid={g.key === "recent" ? "sp-upload-recent-place" : "sp-upload-suggested-place"}
                              className="flex w-full cursor-pointer items-center justify-between gap-2 rounded px-2 py-1 text-left text-[12px] text-muted transition-colors hover:bg-hover hover:text-fg"
                            >
                              <span className="min-w-0 truncate font-mono text-[11.5px]">{r.location}</span>
                              <span className="flex shrink-0 items-center gap-1.5 text-[11px] text-faint">
                                {formatDate((r as { at?: string }).at, { short: true })}
                                <ChevronRight className="size-3" aria-hidden />
                              </span>
                            </button>
                          ))}
                        </div>
                      ))}
                    <p className="border-t border-border/70 px-2 pt-1.5 pb-1 mt-1 text-[11px] font-medium text-faint">All locations</p>
                  </div>
                )}
                {place.kind === "libraries" && page?.kind === "libraries" && page.suggested_status && page.suggested_status !== "ok" && (
                  <p className="px-2 pb-1 text-[11.5px] text-faint" data-testid="sp-upload-suggested-status">
                    {page.suggested_status === "reading"
                      ? "Finding the folders you changed files in; they show here in a moment."
                      : "The folders you changed files in could not be read just now; every location is below."}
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

            {!onPick && <div className="space-y-1.5">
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
            </div>}

            {madeFile && !onPick && (
              <p className="text-[12px] text-muted" data-testid="sp-upload-kind">
                Saved as it was made: a .{format} file.
              </p>
            )}
            {!madeFile && !onPick && (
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
              {making && <p className="text-fg" data-testid="sp-upload-making">{making}</p>}
              {chosen ? (
                <p className="truncate font-mono text-[11.5px] text-fg" title={chosen.location}>
                  {chosen.location}
                </p>
              ) : (
                <p className="text-faint">{onPick ? "Open a folder to choose it." : "Open a folder to save into it."}</p>
              )}
              {chosen && checking && (
                <p className="flex items-center gap-1.5 text-faint">
                  <Loader2 className="size-3 animate-spin" aria-hidden />
                  Checking your access in SharePoint
                </p>
              )}
              {chosen && !checking && check?.status === "ok" && (!check.taken || onPick) && (
                <p className="text-muted">{onPick ? "You can save here." : "Saves a copy here without replacing anything."}</p>
              )}
              {chosen && !checking && check?.status === "ok" && check.taken && !onPick && (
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
                {madeUrl && !onPick && (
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
                      <span>{onPick ? "Use this folder" : "Save here"}</span>
                    </>
                  )}
                </Button>
              </div>
            </div>
          </form>
        )}
      </Dialog.Content>
      </Dialog.Portal>
    </Dialog.Root>
  );

  return modalTree;
}
