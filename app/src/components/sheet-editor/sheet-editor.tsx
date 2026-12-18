"use client";

/**
 * A workbook edited where it is shown: every sheet a tab, cells and formulas edited with the
 * formulas recalculating, sort, filter, column widths, frozen rows, rows, columns and sheets
 * added and deleted, the workbook's charts drawn from its cells, undo and redo; Save writes
 * the edits into the same .xlsx as a new version kept for you (`/api/files/sheet/save`),
 * with the file's own formatting kept; Download gives the newest version; every version
 * stays and can be made the newest again.
 *
 * Self-contained: its own reads and writes (`/api/files/sheet*`), the grid loaded only when
 * a workbook is shown (`host.tsx`).
 */

import { useCallback, useEffect, useLayoutEffect, useRef, useState } from "react";
import { createPortal } from "react-dom";
import { apiJson, decodeCompactWire } from "@/lib/api-core";
import { cn } from "@/lib/cn";
import { ApiError, plainError } from "@/lib/errors";
import { ArrowDownWideNarrow, ArrowUpNarrowWide, ChevronDown, Download, Filter, History, Maximize2, Minimize2, RotateCcw, RotateCw } from "@/lib/icons";
import type { SheetHost } from "./host";
import { loadOfficeFonts } from "@/lib/office-fonts";
import { bookFonts, type EditableWorkbook, type SheetVersion } from "./model";

export const BTN =
  "inline-flex h-7 shrink-0 items-center gap-1.5 rounded-lg border border-border bg-bg px-2 text-[12px] font-medium text-fg transition-colors duration-150 hover:border-border-strong hover:bg-surface-2 disabled:opacity-50 cursor-pointer";
export const ICON_BTN = "inline-flex size-7 shrink-0 items-center justify-center rounded-lg text-muted hover:bg-surface-2 hover:text-fg disabled:opacity-40 cursor-pointer";

/** The API's answer, decoded when it came in the compact wire form (`wire-codec`). */
async function json<T>(path: string, init: Parameters<typeof apiJson>[1] = {}): Promise<T> {
  return decodeCompactWire<T>(await apiJson<unknown>(path, init));
}

export function openWorkbook(handle: string, signal?: AbortSignal): Promise<EditableWorkbook> {
  return json<EditableWorkbook>(`/api/files/sheet?handle=${encodeURIComponent(handle)}`, { signal });
}

interface Saved {
  handle: string;
  file_id: string;
  download_url: string;
  notes: string[];
  versions: SheetVersion[];
}

type Status = { kind: "idle" | "saving" | "saved" | "dirty" | "error"; text: string; conflict?: boolean };

export function when(at: string | null): string {
  if (!at) return "As Ask made it";
  const d = new Date(at);
  return Number.isNaN(d.getTime()) ? at : d.toLocaleString(undefined, { month: "short", day: "numeric", hour: "numeric", minute: "2-digit" });
}

export function SheetEditor({
  handle,
  name,
  className,
  height = 460,
  showName = true,
  onSaved,
}: {
  /** The workbook first opened: `file:<id>` for one Ask made, or an attachment's or SharePoint file's handle. */
  handle: string;
  name: string;
  className?: string;
  /** The grid's height in the conversation (it fills the screen when expanded). */
  height?: number;
  /** The file's name above the grid (off where the conversation names it already). */
  showName?: boolean;
  onSaved?: (head: string) => void;
}) {
  const box = useRef<HTMLDivElement>(null);
  const root = useRef<HTMLDivElement>(null);
  const host = useRef<SheetHost | null>(null);
  const [book, setBook] = useState<EditableWorkbook | null>(null);
  const [load, setLoad] = useState<{ error?: string; n: number }>({ n: 0 });
  const [status, setStatus] = useState<Status>({ kind: "idle", text: "" });
  const [notice, setNotice] = useState<string | null>(null);
  const [full, setFull] = useState(false);
  const [versionsOpen, setVersionsOpen] = useState(false);
  const head = useRef<string>(handle);

  // the workbook, at its newest version for you
  useEffect(() => {
    const ctl = new AbortController();
    setBook(null);
    openWorkbook(handle, ctl.signal)
      .then((got) => {
        head.current = got.head;
        setBook(got);
        setLoad((l) => ({ n: l.n }));
      })
      .catch((e: unknown) => {
        if (ctl.signal.aborted) return;
        setLoad((l) => ({ n: l.n, error: e instanceof ApiError && e.detail ? e.detail : plainError(e) }));
      });
    return () => ctl.abort();
  }, [handle, load.n]);

  // the grid on it
  useEffect(() => {
    if (!book || !box.current) return;
    let gone = false;
    let mounted: SheetHost | null = null;
    const el = box.current;
    void import("./host").then(async ({ mountSheet }) => {
      // the workbook's fonts (or their open twins) loaded before the grid draws in them
      const { fonts, text } = bookFonts(book);
      await loadOfficeFonts(fonts, text);
      if (gone) return;
      mounted = mountSheet(el, book, {
        change: () =>
          setStatus((s) => (s.kind === "saving" ? s : mounted?.changed() ? { kind: "dirty", text: "Unsaved changes" } : s.kind === "dirty" ? { kind: "idle", text: "" } : s)),
        refused: (message) => setNotice(message),
        dark: document.documentElement.classList.contains("dark"),
      });
      host.current = mounted;
    });
    return () => {
      gone = true;
      mounted?.dispose();
      host.current = null;
    };
  }, [book]);

  const save = useCallback(async () => {
    const h = host.current;
    if (!h || !book) return;
    setStatus({ kind: "saving", text: "Saving" });
    try {
      const got = await h.collect();
      // nothing changed since it was opened or saved: no new version
      if (!h.changed()) {
        setStatus({ kind: "idle", text: "No changes to save" });
        return;
      }
      const res = await json<Saved>("/api/files/sheet/save", {
        method: "POST",
        json: { handle, base: head.current, edit: got.payload },
      });
      head.current = res.handle;
      h.saved(got);
      setBook((b) => (b ? Object.assign(b, { head: res.handle, download_url: res.download_url, versions: res.versions }) : b));
      const notes = [...res.notes, ...got.notes];
      setNotice(notes.length ? notes.join(" ") : null);
      setStatus({ kind: "saved", text: "Saved" });
      onSaved?.(res.handle);
    } catch (e) {
      // the server keeps no version of a save that changes nothing (said, not an error)
      if (e instanceof ApiError && e.code === "unchanged") {
        h.saved(await h.collect());
        setStatus({ kind: "idle", text: "No changes to save" });
        return;
      }
      const conflict = e instanceof ApiError && e.status === 409;
      setStatus({ kind: "error", text: e instanceof ApiError && e.detail ? e.detail : plainError(e), conflict });
    }
  }, [book, handle, onSaved]);

  const restore = useCallback(
    async (version: string) => {
      setVersionsOpen(false);
      if (host.current?.changed() && !window.confirm("Your unsaved changes here will be lost. Open this version?")) return;
      setStatus({ kind: "saving", text: "Opening that version" });
      try {
        const res = await json<Saved>("/api/files/sheet/restore", { method: "POST", json: { handle, base: head.current, version } });
        head.current = res.handle;
        onSaved?.(res.handle);
        setStatus({ kind: "saved", text: "That version is now the newest" });
        setLoad((l) => ({ n: l.n + 1 }));
      } catch (e) {
        setStatus({ kind: "error", text: e instanceof ApiError && e.detail ? e.detail : plainError(e), conflict: e instanceof ApiError && e.status === 409 });
      }
    },
    [handle, onSaved],
  );

  // Expanded, the editor fills the window over the app; Esc brings it back. The editor lives
  // in its own element, moved between its place in the conversation and the page, so the
  // grid is never reloaded (and its menus, drawn on the page, stay in view).
  const [layer, setLayer] = useState<HTMLDivElement | null>(null);
  const slot = useRef<HTMLDivElement>(null);
  useEffect(() => {
    const el = document.createElement("div");
    el.dataset.sheetLayer = "";
    setLayer(el);
    return () => el.remove();
  }, []);
  useLayoutEffect(() => {
    if (!layer) return;
    const target = full ? document.body : slot.current;
    if (!target) return;
    layer.className = full ? "fixed inset-0 z-[60] flex bg-black/30 p-3" : "flex h-full w-full min-w-0";
    target.appendChild(layer);
  }, [layer, full]);
  useEffect(() => {
    if (!full) return;
    const esc = (e: KeyboardEvent) => {
      if (e.key === "Escape" && !e.defaultPrevented) setFull(false);
    };
    window.addEventListener("keydown", esc);
    return () => window.removeEventListener("keydown", esc);
  }, [full]);
  const toggleFull = () => setFull((f) => !f);
  // Ctrl/Cmd+S saves
  useEffect(() => {
    if (!layer) return;
    const key = (e: KeyboardEvent) => {
      if ((e.ctrlKey || e.metaKey) && e.key.toLowerCase() === "s") {
        e.preventDefault();
        void save();
      }
    };
    layer.addEventListener("keydown", key, true);
    return () => layer.removeEventListener("keydown", key, true);
  }, [save, layer]);
  useEffect(() => {
    const leave = (e: BeforeUnloadEvent) => {
      if (host.current?.changed()) e.preventDefault();
    };
    window.addEventListener("beforeunload", leave);
    return () => window.removeEventListener("beforeunload", leave);
  }, []);

  const act = (fn: (h: SheetHost) => string | null | void) => () => {
    const h = host.current;
    if (!h) return;
    const said = fn(h);
    if (said) setNotice(said);
  };
  const versions = book?.versions ?? [];
  const dirty = status.kind === "dirty";
  // a mail attachment or SharePoint file: a save is your own copy, the original unchanged
  const copy = !handle.startsWith("file:");

  const editor = (
    <div
      ref={root}
      data-testid="sheet-editor"
      data-full={full || undefined}
      data-unsaved={dirty ? "true" : undefined}
      className={cn("flex min-w-0 flex-1 flex-col overflow-hidden rounded-xl border border-border bg-bg", full && "shadow-2xl", className)}
    >
      <div className="flex shrink-0 flex-wrap items-center gap-1 border-b border-border px-2 py-1.5" role="toolbar" aria-label={`${name}: editing`}>
        {(showName || full) && (
          <p className="mr-1 min-w-0 max-w-[40%] truncate text-[13px] font-semibold text-fg" title={name}>
            {name}
          </p>
        )}
        <button type="button" className={ICON_BTN} title="Undo (Ctrl+Z)" aria-label="Undo" onClick={act((h) => h.undo())} data-testid="sheet-undo">
          <RotateCcw className="size-4" aria-hidden />
        </button>
        <button type="button" className={ICON_BTN} title="Redo (Ctrl+Y)" aria-label="Redo" onClick={act((h) => h.redo())} data-testid="sheet-redo">
          <RotateCw className="size-4" aria-hidden />
        </button>
        <span className="mx-0.5 h-4 w-px bg-border" aria-hidden />
        <button type="button" className={ICON_BTN} title="Sort the rows by the selected column, A to Z" aria-label="Sort A to Z" onClick={act((h) => h.sort(true))} data-testid="sheet-sort-asc">
          <ArrowUpNarrowWide className="size-4" aria-hidden />
        </button>
        <button type="button" className={ICON_BTN} title="Sort the rows by the selected column, Z to A" aria-label="Sort Z to A" onClick={act((h) => h.sort(false))} data-testid="sheet-sort-desc">
          <ArrowDownWideNarrow className="size-4" aria-hidden />
        </button>
        <button type="button" className={ICON_BTN} title="Filter the selected table (again to remove)" aria-label="Filter" onClick={act((h) => h.filter())} data-testid="sheet-filter">
          <Filter className="size-4" aria-hidden />
        </button>
        <button type="button" className={cn(ICON_BTN, "w-auto px-1.5 text-[12px] font-medium")} title="Keep the rows above the selected cell in view (again to unfreeze)" onClick={act((h) => h.freeze())} data-testid="sheet-freeze">
          Freeze
        </button>
        <span className="ml-auto min-w-0 truncate px-1 text-[12px] text-muted" role="status" data-testid="sheet-status" data-kind={status.kind}>
          {status.kind === "error" ? <span className="text-late">{status.text}</span> : status.text}
        </span>
        {status.conflict && (
          <button type="button" className={BTN} onClick={() => setLoad((l) => ({ n: l.n + 1 }))} data-testid="sheet-reload">
            Reopen newest
          </button>
        )}
        <div className="relative">
          <button type="button" className={BTN} aria-expanded={versionsOpen} onClick={() => setVersionsOpen((o) => !o)} data-testid="sheet-versions" disabled={versions.length < 2}>
            <History className="size-3.5" aria-hidden />
            <span>{versions.length < 2 ? "History" : `${versions.length - 1} ${versions.length === 2 ? "save" : "saves"}`}</span>
            <ChevronDown className="size-3.5" aria-hidden />
          </button>
          {versionsOpen && (
            <ol className="absolute right-0 top-8 z-20 max-h-72 w-64 overflow-y-auto rounded-lg border border-border bg-bg p-1 text-[12px] shadow-lg" data-testid="sheet-version-list">
              {[...versions].reverse().map((v, i) => (
                <li key={`${v.handle}-${i}`} className="flex items-center justify-between gap-2 rounded px-2 py-1.5 hover:bg-surface-2">
                  <span className="min-w-0 truncate">
                    {when(v.at)}
                    {i === 0 && <span className="ml-1 text-muted">(open now)</span>}
                  </span>
                  {i > 0 && (
                    <button type="button" className="shrink-0 text-accent hover:underline" onClick={() => void restore(v.handle)}>
                      Restore
                    </button>
                  )}
                </li>
              ))}
            </ol>
          )}
        </div>
        {book?.download_url && (
          <a href={book.download_url} download={name} className={BTN} data-testid="sheet-download" title={dirty ? "Downloads the last saved version" : "Download"}>
            <Download className="size-3.5" aria-hidden />
            <span>Download</span>
          </a>
        )}
        <button
          type="button"
          onClick={() => void save()}
          disabled={!book || status.kind === "saving"}
          className={cn(BTN, dirty && "border-fg bg-fg text-bg hover:bg-fg/90 hover:text-bg")}
          data-testid="sheet-save"
          title={copy ? "Save a copy for you (Ctrl+S): the original stays as it is" : "Save (Ctrl+S): a new version of this file, kept for you"}
        >
          {status.kind === "saving" ? "Saving" : copy ? "Save a copy" : "Save"}
        </button>
        <button type="button" className={ICON_BTN} aria-label={full ? "Back to the conversation" : "Full screen"} title={full ? "Back to the conversation (Esc)" : "Full screen (Esc to come back)"} onClick={toggleFull} data-testid="sheet-full">
          {full ? <Minimize2 className="size-4" aria-hidden /> : <Maximize2 className="size-4" aria-hidden />}
        </button>
      </div>
      {notice && (
        <div className="flex shrink-0 items-start justify-between gap-3 border-b border-border bg-surface/60 px-3 py-1.5 text-[12px] text-muted" role="note" data-testid="sheet-notice">
          <span>{notice}</span>
          <button type="button" className="shrink-0 text-fg hover:underline" onClick={() => setNotice(null)}>
            Dismiss
          </button>
        </div>
      )}
      {book?.sheets.some((s) => s.notes.length > 0) && (
        <p className="shrink-0 border-b border-border px-3 py-1 text-[12px] text-muted" data-testid="sheet-file-notes">
          {[...new Set(book.sheets.flatMap((s) => s.notes))].join(" ")}
        </p>
      )}
      {load.error ? (
        <div className="flex flex-1 items-center justify-center p-6 text-center text-[13px] text-muted" role="alert" data-testid="sheet-error">
          {load.error}
        </div>
      ) : (
        <div className="relative min-h-0 flex-1">
          {!book && <p className="absolute inset-0 flex items-center justify-center text-[13px] text-muted">Opening {name}</p>}
          <div ref={box} className="absolute inset-0" data-testid="sheet-grid" />
        </div>
      )}
    </div>
  );
  return (
    <div ref={slot} className={cn("w-full min-w-0", !full && "flex")} style={{ height }} data-testid="sheet-editor-slot">
      {layer ? createPortal(editor, layer) : null}
    </div>
  );
}