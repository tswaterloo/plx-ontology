"use client";

import Link from "next/link";
import * as Dialog from "@radix-ui/react-dialog";
import { useCallback, useEffect, useMemo, useRef, useState } from "react";
import { useSearchParams } from "next/navigation";
import { fastLazy } from "@/lib/fast-lazy";
import { cellText, colLabel, formatCellValue, isHiddenColumn, isIdColumn, isMonthStartColumn, RecordCell } from "@/components/answer-format";
import { AnswerCharts } from "@/components/answer-chart";
import type { GalleryArtifact } from "@/components/artifacts/artifacts-studio";
import { pinChartSpec, type CanvasArtifact } from "@/components/ask-answer-helpers";
import { AnswerContextPanel } from "@/components/answer-context";
import { ArtifactFrame } from "@/components/artifact-frame";
import { saveCsv } from "@/components/charts/export";
import { FileViewer, viewOf } from "@/components/file-viewer/file-viewer";
import { OpenInOffice } from "@/components/file-viewer/open-in-office";
import { toDocumentArtifact, type AskDrawerFile } from "@/components/ask-chats";
import { getSharePointFolders, keepLayout, saveInsight, type SharePointFolderInfo } from "@/lib/api";
import { cn } from "@/lib/cn";
import { plainError } from "@/lib/errors";
import { formatDate, plural, safeHref } from "@/lib/format";
import { BarChart3, Check, Download, Ellipsis, FileSpreadsheet, FileText, FolderUp, Maximize2, Pencil, Pin, Table2, X } from "@/lib/icons";
import { SheetEditor } from "./sheet-editor/sheet-editor";
import { editableSheets } from "./sheet-editor/inline-sheets";
import { docEditable, FILE_SAVED_EVENT, getFileVersions } from "./doc-editor/model";

const DocEditor = fastLazy(() => import("./doc-editor/doc-editor").then((m) => m.DocEditor));

const ExcelExportButton = fastLazy(() => import("@/components/excel-export-button").then((m) => m.ExcelExportButton));
const SharePointUploadPopover = fastLazy(() =>
  import("@/components/artifacts/sharepoint-upload-popover").then((m) => m.SharePointUploadPopover),
);

const ARTIFACT_RE = /^\/api\/instruct\/files\/f_[0-9a-f]{24}\/artifact\.html$/;
const FILE_ID_RE = /\/api\/instruct\/files\/(f_[0-9a-f]{24})(?:\?|$)/;

function extractFileId(downloadUrl: string): string | null {
  const m = FILE_ID_RE.exec(downloadUrl || "");
  return m ? m[1] : null;
}

function isSpreadsheetDoc(name: string, kind?: string): boolean {
  const k = (kind || "").toLowerCase();
  if (k === "xlsx" || k === "csv") return true;
  return /\.(xlsx|csv)$/i.test(name || "");
}

function docBadgeType(name: string, kind?: string): GalleryArtifact["type"] {
  const k = (kind || "").toLowerCase();
  if (k === "xlsx" || k === "csv" || /\.(xlsx|csv)$/i.test(name || "")) return "Sheet";
  if (k === "pptx" || /\.pptx$/i.test(name || "")) return "Slides";
  return "Doc";
}

/** Whether the person may leave an editor here: yes when no editor holds unsaved changes
 * (`data-unsaved` on the document or grid editor), else when they say so. */
function leaveUnsaved(): boolean {
  if (typeof document === "undefined" || !document.querySelector('[data-unsaved="true"]')) return true;
  return window.confirm("Your unsaved changes in this file will be lost. Close it anyway?");
}

/** The format a made file is saved in: its own kind (a page stays a page, never `.html.docx`);
 * only an answer with no file made of it yet picks one, Word by default. */
export function docUploadFormat(name: string, kind?: string): string {
  const k = (kind || "").toLowerCase().replace(/[^a-z0-9]/g, "");
  if (k) return k;
  const ext = /\.([a-z0-9]{1,8})$/i.exec(name || "");
  return ext ? ext[1].toLowerCase() : "docx";
}

const PANEL_BTN =
  "inline-flex h-7 items-center gap-1.5 rounded-lg border border-border bg-bg px-2 text-[12px] font-medium text-fg transition-all duration-150 hover:border-border-strong hover:bg-surface-2 active:scale-[0.98] disabled:opacity-50 cursor-pointer";

const ICON_BTN =
  "inline-flex size-7 shrink-0 items-center justify-center rounded-lg text-muted transition-colors hover:bg-surface-2 hover:text-fg cursor-pointer";

const KIND_META = {
  chart: { label: "Chart", icon: BarChart3 },
  table: { label: "Table", icon: Table2 },
  document: { label: "Document", icon: FileText },
} as const;

/** The side panel: an answer's own context (``AnswerContextPanel``: a source, a figure, How I
 * got this, a made item; a made file opens as a deliverable inside it) or a deliverable. */
export function AskSidePanelContent({
  artifact,
  onClose,
  inLightbox = false,
  editing = false,
  threadFiles = [],
  onOpenFile,
}: {
  artifact: CanvasArtifact;
  onClose?: () => void;
  inLightbox?: boolean;
  /** in the expanded layer: the workbook open in the editor (Edit), not the viewer */
  editing?: boolean;
  /** every file made in this chat, newest first: listed above a file when there is more than one */
  threadFiles?: AskDrawerFile[];
  onOpenFile?: (artifact: CanvasArtifact) => void;
}) {
  if (artifact.kind === "context" && artifact.context) {
    const ctx = artifact.context;
    return (
      <AnswerContextPanel
        ctx={ctx}
        openKey={artifact.id}
        onClose={onClose}
        renderFile={(doc) => (
          <Deliverable artifact={{ id: `doc:${doc.download_url}`, kind: "document", title: doc.name, subtitle: "", question: artifact.question, documents: [doc] }} inLightbox={inLightbox} threadFiles={threadFiles} onOpenFile={onOpenFile} />
        )}
      />
    );
  }
  return <Deliverable artifact={artifact} onClose={onClose} inLightbox={inLightbox} editing={editing} threadFiles={threadFiles} onOpenFile={onOpenFile} />;
}

/** The files made in this chat, one row: the one shown marked, any other one click away. */
function ThreadFiles({ files, current, onOpen }: { files: AskDrawerFile[]; current: string; onOpen: (artifact: CanvasArtifact) => void }) {
  return (
    <nav aria-label="Files in this chat" data-testid="thread-files" className="mt-2 flex items-center gap-1 overflow-x-auto text-[12px] [scrollbar-width:thin]">
      <span className="shrink-0 pr-1 text-muted">{plural(files.length, "file")} in this chat</span>
      {files.map((f) => {
        const here = f.downloadUrl === current;
        const Glyph = /\.(xlsx|xlsm|csv)$/i.test(f.name) || ["xlsx", "csv"].includes((f.kind || "").toLowerCase()) ? FileSpreadsheet : FileText;
        return (
          <button
            key={f.id}
            type="button"
            aria-current={here || undefined}
            onClick={() => !here && onOpen(toDocumentArtifact(f))}
            title={f.name}
            className={cn(
              "inline-flex h-6 max-w-[220px] shrink-0 items-center gap-1 rounded-md border px-1.5 cursor-pointer",
              here ? "border-border-strong bg-surface-2 font-medium text-fg" : "border-transparent text-muted hover:bg-surface-2 hover:text-fg",
            )}
          >
            <Glyph className="size-3 shrink-0" strokeWidth={2} aria-hidden />
            <span className="truncate">{f.name}</span>
          </button>
        );
      })}
    </nav>
  );
}

function Deliverable({
  artifact,
  onClose,
  inLightbox = false,
  editing = false,
  threadFiles = [],
  onOpenFile,
}: {
  artifact: CanvasArtifact;
  onClose?: () => void;
  inLightbox?: boolean;
  editing?: boolean;
  threadFiles?: AskDrawerFile[];
  onOpenFile?: (artifact: CanvasArtifact) => void;
}) {
  const [moreOpen, setMoreOpen] = useState(false);
  // "use this layout from now on": the kind of document it is the layout of, in the person's words
  const [layoutKind, setLayoutKind] = useState("");
  const [layoutSaid, setLayoutSaid] = useState("");
  // the company's default is the owner's own second step: what it shares, then Confirm
  const [companyAsk, setCompanyAsk] = useState(false);
  const [expanded, setExpanded] = useState(false);
  // Edit opens the workbook in the editor in the expanded layer, room to work; closing it
  // comes back to the viewer here (12-15: an editable grid drawn in the chat column after a
  // reload, a read-only viewer when it was made: one place to view, one Edit to change it)
  const [editOpen, setEditOpen] = useState(false);
  const [sheetCount, setSheetCount] = useState<number | null>(null);
  const [pinState, setPinState] = useState<"idle" | "saving" | "pinned" | "failed">("idle");
  const [pinError, setPinError] = useState("");
  const [spUpload, setSpUpload] = useState<{ artifact: GalleryArtifact; defaultFormat: string } | null>(null);
  const [spFolders, setSpFolders] = useState<SharePointFolderInfo[]>([]);
  const spFoldersAbortRef = useRef<AbortController | null>(null);
  const moreRef = useRef<HTMLDivElement>(null);
  const expandBtnRef = useRef<HTMLButtonElement>(null);
  const tableScrollRef = useRef<HTMLDivElement>(null);
  const [canScrollRight, setCanScrollRight] = useState(false);

  useEffect(() => {
    return () => {
      spFoldersAbortRef.current?.abort();
    };
  }, []);

  useEffect(() => {
    if (!moreOpen) return;
    const onPointerDown = (e: MouseEvent) => {
      if (moreRef.current && !moreRef.current.contains(e.target as Node)) setMoreOpen(false);
    };
    const onKeyDown = (e: KeyboardEvent) => {
      if (e.key === "Escape") {
        e.preventDefault();
        e.stopPropagation();
        setMoreOpen(false);
      }
    };
    document.addEventListener("mousedown", onPointerDown);
    document.addEventListener("keydown", onKeyDown, true);
    return () => {
      document.removeEventListener("mousedown", onPointerDown);
      document.removeEventListener("keydown", onKeyDown, true);
    };
  }, [moreOpen]);

  // the folder the person picked when asking for the file (the Create studio's "Save to"):
  // the save opens there, checked live, and saves only on their confirm
  const searchParams = useSearchParams();
  const saveTo = useMemo(() => {
    const raw = searchParams?.get("save_to") ?? "";
    const [drive_id, folder_id] = raw.split("|");
    return drive_id && folder_id ? { drive_id, folder_id } : null;
  }, [searchParams]);

  const openSharePointUpload = useCallback(
    (doc: { name: string; kind?: string; download_url: string; size?: number }) => {
      const fid = extractFileId(doc.download_url);
      setSpUpload({
        artifact: {
          id: fid || doc.download_url,
          title: doc.name,
          subtitle: artifact.subtitle || "",
          subtitleParts: artifact.subtitle ? [artifact.subtitle] : [],
          type: docBadgeType(doc.name, doc.kind),
          date: new Date().toISOString(),
          href: doc.download_url,
          openLabel: "Download",
          sourceKind: "chat",
        },
        defaultFormat: docUploadFormat(doc.name, doc.kind),
      });
      if (spFolders.length === 0) {
        spFoldersAbortRef.current?.abort();
        const ctrl = new AbortController();
        spFoldersAbortRef.current = ctrl;
        getSharePointFolders(ctrl.signal)
          .then((res) => {
            if (!ctrl.signal.aborted) setSpFolders(res.folders ?? []);
          })
          .catch(() => undefined);
      }
    },
    [artifact.subtitle, spFolders.length],
  );

  const syncTableScroll = useCallback(() => {
    const el = tableScrollRef.current;
    if (!el) {
      setCanScrollRight(false);
      return;
    }
    setCanScrollRight(el.scrollWidth - el.clientWidth - el.scrollLeft > 4);
  }, []);

  useEffect(() => {
    setMoreOpen(false);
    setExpanded(false);
    setSheetCount(null);
    setPinState("idle");
    setPinError("");
    setSpUpload(null);
  }, [artifact.id]);

  useEffect(() => {
    const el = tableScrollRef.current;
    if (!el) {
      setCanScrollRight(false);
      return;
    }
    syncTableScroll();
    if (typeof ResizeObserver === "undefined") return;
    const ro = new ResizeObserver(syncTableScroll);
    ro.observe(el);
    return () => ro.disconnect();
  }, [artifact.id, artifact.kind, syncTableScroll]);

  const docs = artifact.kind === "document" ? (artifact.documents ?? []) : [];
  // a made file's versions (a page fixed or edited again is its next version, never a second
  // file), oldest first, the latest shown unless the person picks an earlier one
  const latestDoc = docs.length === 1 ? docs[0] : null;
  const versions = latestDoc ? [...(latestDoc.versions ?? []), latestDoc] : [];
  const [pickedVersion, setPickedVersion] = useState<{ id: string; url: string } | null>(null);
  const shownVersion = versions.find((v) => pickedVersion?.id === artifact.id && v.download_url === pickedVersion.url);
  const primaryDoc =
    latestDoc && shownVersion && shownVersion !== latestDoc
      ? {
          ...latestDoc,
          name: shownVersion.name ?? latestDoc.name,
          size: shownVersion.size ?? 0,
          download_url: shownVersion.download_url,
          artifact_url: shownVersion.artifact_url ?? null,
          changes: [],
          versions: [],
        }
      : latestDoc;
  const primaryDocFileId = primaryDoc ? extractFileId(primaryDoc.download_url) : null;
  const primaryIsSpreadsheet = Boolean(primaryDoc && primaryDocFileId && isSpreadsheetDoc(primaryDoc.name, primaryDoc.kind));
  // a workbook the editor opens (the latest version of it: an earlier one is only viewed)
  const sheetEditable = Boolean(primaryDoc && latestDoc && primaryDoc.download_url === latestDoc.download_url
    && editableSheets([primaryDoc]).length > 0);
  // every other kind the one document editor opens (Word, PowerPoint, a PDF, Markdown, text)
  const docEditableHere = Boolean(!sheetEditable && primaryDoc && latestDoc && primaryDocFileId
    && primaryDoc.download_url === latestDoc.download_url && docEditable(primaryDoc.name, primaryDoc.kind));
  const editable = sheetEditable || docEditableHere;
  // the newest version the person saved of the latest file (grid or document editor): what is
  // shown and downloaded once they saved one; the file itself until then
  const rootHandle = latestDoc && editable ? `file:${extractFileId(latestDoc.download_url) ?? ""}` : null;
  const [saves, setSaves] = useState<{ root: string; head: string; count: number; download_url: string | null } | null>(null);
  const [savesProblem, setSavesProblem] = useState<string | null>(null);
  useEffect(() => {
    if (!rootHandle) return;
    const ctl = new AbortController();
    const read = () =>
      getFileVersions(rootHandle, ctl.signal).then(
        (got) => {
          const last = got.versions[got.versions.length - 1];
          setSaves({ root: rootHandle, head: got.head, count: got.versions.filter((v) => v.saved).length, download_url: last?.download_url ?? null });
          setSavesProblem(null);
        },
        // not known: the file itself is shown, and said (the editor still opens the newest)
        (e) => !ctl.signal.aborted && setSavesProblem(`Your saved versions of it could not be checked (${plainError(e)}); this is the file as it was made.`),
      );
    void read();
    const onSaved = (e: Event) => {
      if ((e as CustomEvent<{ root?: string }>).detail?.root === rootHandle) void read();
    };
    window.addEventListener(FILE_SAVED_EVENT, onSaved);
    return () => {
      ctl.abort();
      window.removeEventListener(FILE_SAVED_EVENT, onSaved);
    };
  }, [rootHandle]);
  const savedHere = saves && saves.root === rootHandle && saves.count > 0 && primaryDoc === latestDoc ? saves : null;
  const viewHandle = savedHere ? savedHere.head : `file:${primaryDocFileId}`;
  const primaryDownloadHref = savedHere?.download_url ? safeHref(savedHere.download_url) : primaryDoc ? safeHref(primaryDoc.download_url) : null;
  const tellSaved = useCallback((head: string) => {
    if (rootHandle) window.dispatchEvent(new CustomEvent(FILE_SAVED_EVENT, { detail: { root: rootHandle, head } }));
  }, [rootHandle]);

  const meta = KIND_META[artifact.kind === "context" ? "document" : artifact.kind];
  const Icon = primaryIsSpreadsheet ? FileSpreadsheet : meta.icon;
  const pinnableChart = (artifact.charts ?? []).find((c) => !!c.sql);
  // no statement is shown to people (owner 12-09: no SQL anywhere a person sees)

  const exportTables = artifact.table
    ? [
        {
          title: artifact.title,
          columns: artifact.table.head,
          rows: artifact.table.rows,
          sql: artifact.table.sql ?? null,
          as_of: artifact.table.asOf ?? null,
          total_rows: artifact.table.totalRows ?? artifact.table.rows.length,
          records: artifact.table.totalRows ?? artifact.table.rows.length,
          truncated: Boolean(artifact.table.truncated),
        },
      ]
    : (artifact.cited ?? []).map((t) => ({
        title: t.about,
        columns: t.columns,
        rows: t.rows,
        sql: t.query ?? null,
        as_of: t.as_of ?? null,
        total_rows: t.records,
        records: t.records,
        truncated: t.rows.length < t.records,
      }));

  const handlePin = async () => {
    if (!pinnableChart?.sql || pinState === "saving") return;
    setPinState("saving");
    setPinError("");
    try {
      await saveInsight({
        title: (pinnableChart.title || artifact.question).slice(0, 160) || "Pinned chart",
        question: artifact.question.slice(0, 2000),
        sql: pinnableChart.sql,
        chart: pinChartSpec(pinnableChart),
        schedule: "",
        notify: "never",
      });
      setPinState("pinned");
    } catch (err) {
      setPinError(plainError(err));
      setPinState("failed");
    }
  };

  const isGeneratedDocument = artifact.kind === "document" && docs.length > 0;
  const showExportExcel =
    !isGeneratedDocument && (exportTables.length > 0 || (artifact.charts ?? []).length > 0);
  const hasMoreMenu = showExportExcel || Boolean(pinnableChart) || Boolean(primaryDocFileId);
  const keepAsLayout = async (scope: "me" | "company", confirm = false) => {
    if (!primaryDocFileId || !layoutKind.trim()) return;
    setCompanyAsk(false);
    try {
      const got = await keepLayout(layoutKind.trim(), `file:${primaryDocFileId}`, scope, confirm);
      setLayoutSaid(scope === "company" ? `The company's ${got.kind ?? "documents"} now follow this layout.` : `Your ${got.kind ?? "documents"} now follow this layout.`);
    } catch (err) {
      setLayoutSaid(err instanceof Error ? err.message : "Not kept.");
    }
  };

  const headerTitle = primaryDoc
    ? primaryDoc.name
    : artifact.title
      ? artifact.title[0].toUpperCase() + artifact.title.slice(1)
      : artifact.title;
  const primarySizeLabel =
    primaryDoc && primaryDoc.size > 0 ? `${Math.max(1, Math.round(primaryDoc.size / 1024))} KB` : "";
  const headerMeta = primaryIsSpreadsheet
    ? [sheetCount ? plural(sheetCount, "sheet") : null, primarySizeLabel || null].filter(Boolean).join(" · ") ||
      artifact.subtitle
    : primaryDoc
      ? primarySizeLabel || artifact.subtitle
      : artifact.subtitle;

  // an interactive page made in this chat: only its own artifact route, never another address
  const primaryArtifactSrc = primaryDoc?.artifact_url && ARTIFACT_RE.test(primaryDoc.artifact_url) ? primaryDoc.artifact_url : null;
  // the editor carries its own Download (the newest saved version): one Download, not two
  const editorShown = !!(editing && editable && primaryDoc && primaryDocFileId && !primaryArtifactSrc);
  // one made file fills the panel, shown as it is (a workbook's grid, a document's pages)
  const fullHeightFile = Boolean(
    primaryDoc && primaryDocFileId && !primaryDoc.artifact_url && viewOf(primaryDoc.name, primaryDoc.kind),
  );

  const moreMenuNode = hasMoreMenu ? (
    <div ref={moreRef} className={cn("relative", primaryDoc && "ml-auto")}>
      <button
        type="button"
        onClick={() => setMoreOpen((v) => !v)}
        aria-haspopup="menu"
        aria-expanded={moreOpen}
        aria-label="More options"
        title="More options"
        data-testid="side-panel-more-btn"
        className={cn(ICON_BTN, moreOpen && "bg-surface-2 text-fg")}
      >
        <Ellipsis className="size-4" strokeWidth={2} aria-hidden />
      </button>
      {moreOpen && (
        <div
          role="menu"
          data-testid="side-panel-more-menu"
          className="absolute right-0 z-40 mt-1 flex w-60 flex-col gap-0.5 rounded-xl border border-border bg-raised p-1 shadow-pop"
        >
          {showExportExcel && (
            <ExcelExportButton
              title={artifact.title || artifact.question}
              label="Export Excel"
              className="flex w-full items-center gap-2 rounded-md px-2.5 py-1.5 text-left text-[12.5px] font-medium text-fg transition-colors hover:bg-hover cursor-pointer"
              req={() => ({
                title: artifact.title || artifact.question,
                summary: artifact.summary ?? "",
                tables: exportTables,
                charts: artifact.charts ?? [],
              })}
            />
          )}
          {pinnableChart && (
            pinState === "pinned" ? (
              <Link
                prefetch={false}
                href="/insights"
                data-testid="side-panel-pin-done"
                onClick={() => setMoreOpen(false)}
                className="flex w-full items-center gap-2 rounded-md px-2.5 py-1.5 text-left text-[12.5px] font-medium text-ok hover:bg-hover"
              >
                <Check className="size-3.5 shrink-0" strokeWidth={2.2} aria-hidden />
                <span>Pinned to Dashboard</span>
              </Link>
            ) : (
              <button
                type="button"
                role="menuitem"
                onClick={() => {
                  setMoreOpen(false);
                  void handlePin();
                }}
                disabled={pinState === "saving"}
                data-testid="side-panel-pin-btn"
                className="flex w-full items-center gap-2 rounded-md px-2.5 py-1.5 text-left text-[12.5px] font-medium text-fg transition-colors hover:bg-hover disabled:opacity-50 cursor-pointer"
              >
                <Pin className="size-3.5 shrink-0" strokeWidth={2} aria-hidden />
                <span>{pinState === "saving" ? "Pinning" : "Pin to Dashboard"}</span>
              </button>
            )
          )}
          {primaryDocFileId && (
            <form
              data-testid="side-panel-keep-layout"
              className="flex flex-col gap-1 border-t border-border/70 px-2.5 py-2"
              onSubmit={(e) => {
                e.preventDefault();
                void keepAsLayout("me");
              }}
            >
              <label className="text-[12px] text-muted" htmlFor="keep-layout-kind">Use this layout from now on for</label>
              <input
                id="keep-layout-kind"
                value={layoutKind}
                onChange={(e) => setLayoutKind(e.target.value)}
                placeholder="customer quotes"
                className="rounded-md border border-border bg-bg px-2 py-1 text-[12.5px] text-fg"
              />
              <div className="flex gap-1.5">
                <button type="submit" disabled={!layoutKind.trim()} className="rounded-md px-2 py-1 text-[12.5px] font-medium text-fg hover:bg-hover disabled:opacity-50">Mine</button>
                <button type="button" disabled={!layoutKind.trim()} onClick={() => { setLayoutSaid(""); setCompanyAsk(true); }} className="rounded-md px-2 py-1 text-[12.5px] font-medium text-fg hover:bg-hover disabled:opacity-50">Company default</button>
              </div>
              {companyAsk && (
                <div data-testid="side-panel-company-confirm" className="flex flex-col gap-1">
                  <p className="text-[12px] text-muted">Everyone who makes {layoutKind.trim() || "this kind of document"} will open this file to follow it, with what it says.</p>
                  <div className="flex gap-1.5">
                    <button type="button" onClick={() => void keepAsLayout("company", true)} className="rounded-md px-2 py-1 text-[12.5px] font-medium text-fg hover:bg-hover">Confirm</button>
                    <button type="button" onClick={() => setCompanyAsk(false)} className="rounded-md px-2 py-1 text-[12.5px] font-medium text-muted hover:bg-hover">Cancel</button>
                  </div>
                </div>
              )}
              {layoutSaid && <p role="status" className="text-[12px] text-muted">{layoutSaid}</p>}
            </form>
          )}
        </div>
      )}
    </div>
  ) : null;

  return (
    // an interactive page fills the viewer's height in every place the panel is shown: a flex
    // column (the lightbox) sizes it by flex-1, a block of set height (the reader, the phone
    // sheet) by h-full; without it the frame keeps a browser's default 150 px
    <div className={cn("flex min-h-0 flex-1 flex-col bg-bg", primaryArtifactSrc && "h-full")} data-testid="side-panel-root">
      {/* Header: Row 1 gives long filenames full width beside Expand/Close; Row 2 holds primary document actions */}
      <div className="shrink-0 border-b border-border/80 bg-bg px-4 py-2.5">
        <div
          className="flex items-start justify-between gap-2.5"
          data-testid="side-panel-header-row-1"
        >
          <div className="flex min-w-0 flex-1 items-center gap-2.5">
            <Icon
              className={cn("size-4 shrink-0", primaryIsSpreadsheet ? "text-ok" : "text-muted")}
              strokeWidth={2}
              aria-hidden
            />
            <div className="min-w-0 flex-1">
              <h2 className="truncate text-[14px] leading-5 font-semibold text-fg" title={headerTitle}>
                {headerTitle}
              </h2>
              {headerMeta && (
                <p className="truncate text-[11.5px] leading-4 text-muted tabular-nums" data-testid="side-panel-meta">
                  {headerMeta}
                </p>
              )}
            </div>
          </div>
          <div
            className="flex shrink-0 items-center gap-1"
            data-testid={primaryDoc ? "side-panel-window-controls" : "side-panel-actions"}
          >
            {!inLightbox && (
              <button
                ref={expandBtnRef}
                type="button"
                onClick={() => setExpanded(true)}
                aria-label="Expand preview"
                title="Expand preview"
                data-testid="side-panel-expand"
                className={ICON_BTN}
              >
                <Maximize2 className="size-3.5" strokeWidth={2} aria-hidden />
              </button>
            )}
            {!primaryDoc && moreMenuNode}
            {onClose && (
              <button
                type="button"
                onClick={onClose}
                aria-label={inLightbox ? "Close expanded preview" : "Close side panel"}
                title={inLightbox ? "Close expanded preview" : "Close side panel"}
                data-testid="close-side-panel"
                className={ICON_BTN}
              >
                <X className="size-4" strokeWidth={2} aria-hidden />
              </button>
            )}
          </div>
        </div>
        {primaryDoc && onOpenFile && threadFiles.length > 1 && (
          <ThreadFiles files={threadFiles} current={latestDoc?.download_url ?? primaryDoc.download_url} onOpen={onOpenFile} />
        )}
        {savesProblem && primaryDoc === latestDoc && (
          <p className="mt-1.5 text-[12px] text-muted" role="status" data-testid="file-saves-unknown">{savesProblem}</p>
        )}
        {primaryDoc && (versions.length > 1 || savedHere) && (
          <nav aria-label="Versions of this file" data-testid="file-versions" className="mt-2 flex items-center gap-1 text-[12px]">
            <span className="shrink-0 pr-1 text-muted">Version</span>
            {versions.map((v, i) => {
              const here = v.download_url === primaryDoc.download_url;
              return (
                <button
                  key={v.download_url}
                  type="button"
                  aria-current={here || undefined}
                  onClick={() => setPickedVersion({ id: artifact.id, url: v.download_url })}
                  title={i === versions.length - 1 ? "Latest version" : `Version ${i + 1}`}
                  className={cn(
                    "inline-flex h-6 min-w-6 items-center justify-center rounded-md border px-1.5 tabular-nums cursor-pointer",
                    here ? "border-border-strong bg-surface-2 font-medium text-fg" : "border-transparent text-muted hover:bg-surface-2 hover:text-fg",
                  )}
                >
                  {i + 1}
                </button>
              );
            })}
            {primaryDoc.download_url !== latestDoc?.download_url && <span className="pl-1 text-muted">an earlier version</span>}
            {savedHere && <span className="pl-1 text-muted" data-testid="file-saved-edits">with your edits ({savedHere.count} {savedHere.count === 1 ? "save" : "saves"})</span>}
          </nav>
        )}
        {primaryDoc && (
          <div
            className="mt-2 flex flex-wrap items-center gap-1.5"
            data-testid="side-panel-actions"
          >
            {editable && !inLightbox && (
              <button
                type="button"
                onClick={() => {
                  setEditOpen(true);
                  setExpanded(true);
                }}
                data-testid="side-panel-edit"
                className={cn(PANEL_BTN, "font-semibold text-fg")}
              >
                <Pencil className="size-3.5 shrink-0" strokeWidth={2} aria-hidden />
                <span>Edit</span>
              </button>
            )}
            {primaryDocFileId && (
              <OpenInOffice doc={primaryDoc} onSaveElsewhere={() => openSharePointUpload(primaryDoc)} />
            )}
            <button
              type="button"
              onClick={() => openSharePointUpload(primaryDoc)}
              data-testid={primaryIsSpreadsheet ? "spreadsheet-save-sharepoint" : "doc-save-sharepoint"}
              title="Save to SharePoint"
              className={PANEL_BTN}
            >
              <FolderUp className="size-3.5 shrink-0" strokeWidth={2} aria-hidden />
              <span>Save to SharePoint</span>
            </button>
            {primaryDownloadHref && !editorShown && (
              <a
                href={primaryDownloadHref}
                download={primaryDoc.name}
                data-testid="spreadsheet-download"
                className="inline-flex h-7 shrink-0 items-center gap-1.5 rounded-lg bg-fg px-2.5 text-[12px] font-medium text-bg transition-opacity hover:opacity-90"
              >
                <Download className="size-3.5 shrink-0" strokeWidth={2} aria-hidden />
                <span>Download</span>
              </a>
            )}
            {moreMenuNode}
          </div>
        )}
      </div>

      {pinState === "failed" && pinError && (
        <div className="shrink-0 border-b border-border/60 bg-surface/50 px-4 py-1.5 text-[12px] text-late" role="alert">
          {pinError}
        </div>
      )}


      {/* Body fills 100% of remaining vertical height — zero dead whitespace below the grid */}
      {primaryArtifactSrc && primaryDoc ? (
        // an interactive page the Ask built, run as it was made: its own scripts in a frame
        // with no same-origin access, no parent and no network (the API serves it under
        // file_build.artifact_csp; the frame's sandbox says the same here)
        <ArtifactFrame key={primaryArtifactSrc} title={primaryDoc.name} src={primaryArtifactSrc} />
      ) : editorShown ? (
        <div className="flex min-h-0 flex-1 flex-col p-3" data-testid="side-panel-editor">
          {sheetEditable ? (
            <SheetEditor
              handle={`file:${primaryDocFileId}`}
              name={primaryDoc.name}
              showName={false}
              onSaved={tellSaved}
              height={Math.max(360, Math.round((typeof window !== "undefined" ? window.innerHeight : 900) * 0.9) - 170)}
            />
          ) : (
            <DocEditor
              handle={`file:${primaryDocFileId}`}
              name={primaryDoc.name}
              showName={false}
              onSaved={tellSaved}
              height={Math.max(360, Math.round((typeof window !== "undefined" ? window.innerHeight : 900) * 0.9) - 170)}
            />
          )}
        </div>
      ) : fullHeightFile && primaryDoc && primaryDocFileId ? (
        <div className="flex min-h-0 flex-1 flex-col">
          <FileViewer
            handle={viewHandle}
            name={primaryDoc.name}
            kind={primaryDoc.kind}
            onSheets={setSheetCount}
          />
          {(primaryDoc.changes ?? []).length > 0 && (
            <details
              data-testid="side-panel-revisions"
              className="group shrink-0 border-t border-border/70 bg-surface/40 px-4 py-2 text-[12px]"
            >
              <summary className="flex cursor-pointer list-none items-center gap-1.5 font-medium text-muted select-none hover:text-fg [&::-webkit-details-marker]:hidden">
                <span>
                  {(primaryDoc.changes ?? []).length === 1
                    ? "1 revision"
                    : `${(primaryDoc.changes ?? []).length} revisions`}
                </span>
                <span aria-hidden className="text-[11px] text-faint transition-transform group-open:rotate-90">
                  ▸
                </span>
              </summary>
              <ol className="mt-2 max-h-36 space-y-1 overflow-y-auto text-[12px]">
                {(primaryDoc.changes ?? []).map((c, idx) => (
                  <li key={idx}>
                    <span className="text-muted">{c.field}: </span>
                    {c.before && <del className="text-late">{c.before}</del>}
                    {c.before && c.after && " "}
                    {c.after && <ins className="text-ok no-underline">{c.after}</ins>}
                  </li>
                ))}
              </ol>
            </details>
          )}
        </div>
      ) : (
        <div className="flex min-h-0 flex-1 flex-col overflow-y-auto p-4">
          {artifact.kind === "chart" && artifact.charts && artifact.charts.length > 0 && (
            <div className="rounded-xl border border-border/80 bg-bg p-4">
              <AnswerCharts charts={artifact.charts} question={artifact.question} caption={false} hideFooter />
            </div>
          )}

          {artifact.kind === "table" && artifact.table && (() => {
            const keepCols = artifact.table.head
              .map((h, idx) => (isHiddenColumn(h, artifact.table!.rows, idx) ? -1 : idx))
              .filter((idx) => idx >= 0);
            const visibleIndices = keepCols.length > 0 ? keepCols : artifact.table.head.map((_, idx) => idx);
            const visibleHead = visibleIndices.map((idx) => artifact.table!.head[idx]);
            const visibleRows = artifact.table.rows.map((r) => visibleIndices.map((idx) => r[idx] ?? null));
            const monthCols = visibleHead.map((h, j) => isMonthStartColumn(h, visibleRows, j));
            return (
              <div className="flex min-h-0 flex-1 flex-col space-y-2.5">
                <div className="flex shrink-0 items-center justify-between gap-2 text-[12px] text-muted">
                  <span className="tabular-nums">
                    {plural(visibleRows.length, "row")}
                    {artifact.table.asOf ? ` · as of ${formatDate(artifact.table.asOf)}` : ""}
                    {canScrollRight ? " · Scroll for more columns" : ""}
                  </span>
                  <button
                    type="button"
                    onClick={() => saveCsv(visibleHead, visibleRows, artifact.title)}
                    className="inline-flex h-7 items-center gap-1.5 rounded-md px-2 text-[12px] font-medium text-muted hover:bg-hover hover:text-fg cursor-pointer"
                  >
                    <Download className="size-3.5" strokeWidth={2} aria-hidden />
                    <span>CSV</span>
                  </button>
                </div>
                <div
                  ref={tableScrollRef}
                  onScroll={syncTableScroll}
                  data-testid="side-panel-table-scroll"
                  className={cn(
                    "min-h-0 flex-1 overflow-auto overscroll-x-contain rounded-lg border border-border/80 bg-bg",
                    canScrollRight && "cat-tabs",
                  )}
                >
                  <table className="w-full border-collapse text-left text-[13px] [overflow-wrap:normal]">
                    <thead className="sticky top-0 bg-surface">
                      <tr className="border-b border-border-strong">
                        {visibleHead.map((h, i) => (
                          <th key={i} className="whitespace-nowrap px-3 py-2 text-[12px] font-medium text-muted">
                            {colLabel(h)}
                          </th>
                        ))}
                      </tr>
                    </thead>
                    <tbody>
                      {visibleRows.map((r, i) => (
                        <tr key={i} className="border-b border-border/60 last:border-0 hover:bg-hover/40">
                          {visibleHead.map((h, j) => {
                            const raw = (r[j] ?? "").replace(/\*\*/g, "");
                            const isId = isIdColumn(h);
                            const v = isId
                              ? cellText(raw)
                              : formatCellValue(raw, h, { monthOnly: monthCols[j] });
                            return (
                              <td
                                key={j}
                                title={v.length > 32 ? v : undefined}
                                className="max-w-[240px] truncate whitespace-nowrap px-3 py-2 align-middle text-fg tabular-nums"
                              >
                                {isId && v ? <RecordCell value={v} kind={colLabel(h)} /> : (v || "-")}
                              </td>
                            );
                          })}
                        </tr>
                      ))}
                    </tbody>
                  </table>
                </div>
              </div>
            );
          })()}

          {artifact.kind === "document" && docs.length > 0 && (
            <div className="flex min-h-0 flex-1 flex-col space-y-3">
              {docs.map((d) => {
                const fid = extractFileId(d.download_url);
                const shown = Boolean(fid && viewOf(d.name, d.kind));
                const safeDocUrl = safeHref(d.download_url);
                const isSingle = docs.length === 1;
                return (
                  <div key={d.download_url} className={cn("space-y-3", shown && isSingle && "flex min-h-0 flex-1 flex-col")}>
                    {shown && fid ? (
                      <div className={cn("flex flex-col overflow-hidden rounded-xl border border-border", isSingle ? "min-h-0 flex-1" : "h-[70vh]")}>
                        <div className="flex shrink-0 items-center justify-between gap-2 border-b border-border px-3 py-1.5">
                          <p className="truncate text-[13px] font-semibold text-fg" title={d.name}>{d.name}</p>
                          <div className="flex shrink-0 items-center gap-1.5">
                            <button type="button" onClick={() => openSharePointUpload(d)} data-testid="doc-save-sharepoint" className={PANEL_BTN}>
                              <FolderUp className="size-3.5 shrink-0" strokeWidth={2} aria-hidden />
                              <span>Save to SharePoint</span>
                            </button>
                            {safeDocUrl && (
                              <a href={safeDocUrl} download={d.name} className="inline-flex h-7 shrink-0 items-center gap-1.5 rounded-lg bg-fg px-2.5 text-[12px] font-medium text-bg hover:opacity-90">
                                <Download className="size-3.5" strokeWidth={2} aria-hidden />
                                <span>Download</span>
                              </a>
                            )}
                          </div>
                        </div>
                        <FileViewer handle={`file:${fid}`} name={d.name} kind={d.kind} />
                      </div>
                    ) : !isSingle ? (
                      <div className="space-y-3 rounded-xl border border-border bg-bg p-4">
                        <div className="flex flex-wrap items-center justify-between gap-2">
                          <div className="min-w-0 flex-1">
                            <p className="truncate text-[14px] font-semibold text-fg">{d.name}</p>
                            <p className="text-[12px] text-muted">{Math.max(1, Math.round(d.size / 1024))} KB</p>
                          </div>
                          <div className="flex shrink-0 items-center gap-1.5">
                            <button
                              type="button"
                              onClick={() => openSharePointUpload(d)}
                              data-testid="doc-save-sharepoint"
                              className={PANEL_BTN}
                            >
                              <FolderUp className="size-3.5 shrink-0" strokeWidth={2} aria-hidden />
                              <span>Save to SharePoint</span>
                            </button>
                            {safeDocUrl && (
                              <a
                                href={safeDocUrl}
                                download={d.name}
                                className="inline-flex h-7 shrink-0 items-center gap-1.5 rounded-lg bg-fg px-2.5 text-[12px] font-medium text-bg hover:opacity-90"
                              >
                                <Download className="size-3.5" strokeWidth={2} aria-hidden />
                                <span>Download</span>
                              </a>
                            )}
                          </div>
                        </div>
                      </div>
                    ) : (
                      <div className="rounded-xl border border-border/70 bg-surface/40 p-4 text-[13px] text-muted">
                        <p className="text-fg">Ready to download or save to SharePoint.</p>
                      </div>
                    )}
                    {(d.changes ?? []).length > 0 && (
                      <details
                        data-testid="side-panel-revisions"
                        className="group rounded-xl border border-border bg-bg px-3.5 py-2 text-[12.5px]"
                      >
                        <summary className="flex cursor-pointer list-none items-center gap-1.5 font-medium text-muted select-none hover:text-fg [&::-webkit-details-marker]:hidden">
                          <span>
                            {(d.changes ?? []).length === 1 ? "1 revision" : `${(d.changes ?? []).length} revisions`}
                          </span>
                          <span aria-hidden className="text-[11px] text-faint transition-transform group-open:rotate-90">
                            ▸
                          </span>
                        </summary>
                        <ol className="mt-2 space-y-1">
                          {(d.changes ?? []).map((c, idx) => (
                            <li key={idx}>
                              <span className="text-muted">{c.field}: </span>
                              {c.before && <del className="text-late">{c.before}</del>}
                              {c.before && c.after && " "}
                              {c.after && <ins className="text-ok no-underline">{c.after}</ins>}
                            </li>
                          ))}
                        </ol>
                      </details>
                    )}
                  </div>
                );
              })}
            </div>
          )}
        </div>
      )}

      {spUpload && (
        <SharePointUploadPopover
          artifact={spUpload.artifact}
          initialFolder={saveTo}
          folders={spFolders}
          defaultFormat={spUpload.defaultFormat}
          onClose={() => setSpUpload(null)}
        />
      )}

      {!inLightbox && (
        // The expanded preview is its own dialog layer (Radix): opened from inside another
        // modal (the library's viewer) it stacks on it, so it takes the pointer and focus
        // (a bare portal under <body> inherited the outer dialog's pointer-events: none:
        // nothing in it scrolled or clicked, 12-15) and Esc or X close only this layer.
        <Dialog.Root open={expanded} onOpenChange={(open) => {
          if (!open && !leaveUnsaved()) return;
          setExpanded(open);
          if (!open) setEditOpen(false);
        }}>
          <Dialog.Portal>
            <Dialog.Overlay className="fixed inset-0 z-[60] bg-fg/40 backdrop-blur-xs" />
            <Dialog.Content
              aria-describedby={undefined}
              data-testid="side-panel-lightbox"
              onOpenAutoFocus={(e) => {
                const close = (e.currentTarget as HTMLElement | null)?.querySelector<HTMLElement>('[data-testid="close-side-panel"]');
                if (close) {
                  e.preventDefault();
                  close.focus();
                }
              }}
              onCloseAutoFocus={(e) => {
                e.preventDefault();
                expandBtnRef.current?.focus();
              }}
              onEscapeKeyDown={(e) => {
                // a menu or the save dialog open inside it takes Esc first
                const here = e.currentTarget as HTMLElement | null;
                if (here?.querySelector('[role="menu"]') || document.querySelector('[data-testid="sharepoint-upload-popover"]')) e.preventDefault();
              }}
              className="fixed left-1/2 top-1/2 z-[60] flex h-[90vh] w-[90vw] max-w-[1440px] -translate-x-1/2 -translate-y-1/2 flex-col overflow-hidden rounded-2xl border border-border-strong bg-bg shadow-2xl outline-none"
            >
              <Dialog.Title className="sr-only">{headerTitle || "Expanded preview"}</Dialog.Title>
              <AskSidePanelContent artifact={artifact} onClose={() => { if (!leaveUnsaved()) return; setExpanded(false); setEditOpen(false); }} inLightbox editing={editOpen} />
            </Dialog.Content>
          </Dialog.Portal>
        </Dialog.Root>
      )}
    </div>
  );
}
