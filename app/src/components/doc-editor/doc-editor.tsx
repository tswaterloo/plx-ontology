"use client";

/**
 * A document edited where it is shown, the way the grid edits a workbook (`sheet-editor`): one
 * editor for every other kind Ask makes or opens. A Word file and a deck as the file has them,
 * their text edited in place (bold, italic, underline, new paragraphs, undo and redo), the
 * pieces it keeps as they are (fields, tracked changes, pictures, charts) said when selected; a
 * Markdown file formatted (headings, lists, links, code, tables) and saved back as Markdown; a
 * text file line by line; a PDF with notes placed on its pages and its fill-in fields filled.
 * Save writes the edits into the same file as a new version kept for you
 * (`/api/files/doc/save`), the file's own formatting kept; Download gives the newest version;
 * every version stays and can be made the newest again (Versions).
 */

import { useCallback, useEffect, useRef, useState, type ComponentType, type MouseEvent as ReactMouseEvent } from "react";
import { ApiError, plainError } from "@/lib/errors";
import { cn } from "@/lib/cn";
import { ChevronDown, Download, History, MessageSquareText, RotateCcw, RotateCw } from "@/lib/icons";
import * as I from "@/components/living-doc/icons";
import { fastLazy } from "@/lib/fast-lazy";
import { BTN, ICON_BTN, when } from "@/components/sheet-editor/sheet-editor";
import { openEditableDoc, restoreEditableDoc, saveEditableDoc, type EditableDoc } from "./model";
import type { FlowHandle, Refusal } from "./flow-editor";
import type { MdBlockKind, MdHandle, MdList, MdMark } from "./md-editor";
import type { PdfHandle } from "./pdf-editor";
import "./doc-editor.css";

const FlowEditor = fastLazy(() => import("./flow-editor").then((m) => m.FlowEditor));
const MdEditor = fastLazy(() => import("./md-editor").then((m) => m.MdEditor));
const PdfEditor = fastLazy(() => import("./pdf-editor").then((m) => m.PdfEditor));

type Status = { kind: "idle" | "saving" | "saved" | "dirty" | "error"; text: string; conflict?: boolean };
type Active = {
  undo: boolean;
  redo: boolean;
  marks: Record<string, boolean>;
  block: MdBlockKind | "other";
  lists: Record<string, boolean>;
  link: boolean;
};
const NO_ACTIVE: Active = { undo: false, redo: false, marks: {}, block: "paragraph", lists: {}, link: false };

const REFUSED: Record<Refusal, string> = {
  kept: "Fields, tracked changes, pictures and charts stay as the file has them: edit the text around them.",
  structure: "Tables, slides and text boxes keep their shape here: edit the text inside them.",
};

const mod = typeof navigator !== "undefined" && /Mac|iPhone|iPad/.test(navigator.platform) ? "⌘" : "Ctrl";

function shortcuts(kind: string): [string, string][] {
  const common: [string, string][] = [[`${mod}+S`, "Save"], [`${mod}+Z`, "Undo"], [`${mod}+Shift+Z`, "Redo"]];
  if (kind === "pdf") return [[`${mod}+S`, "Save"], ["Add text, then click a page", "Place a note"]];
  if (kind === "text") return common;
  const marks: [string, string][] = [[`${mod}+B`, "Bold"], [`${mod}+I`, "Italic"]];
  if (kind === "markdown") {
    return [...common, ...marks, [`${mod}+Shift+S`, "Strikethrough"], [`${mod}+E`, "Code"], [`${mod}+K`, "Link"],
      [`${mod}+Alt+1, 2, 3`, "Heading 1 to 3"], [`${mod}+Alt+0`, "Normal text"], [`${mod}+Shift+8`, "Bullet list"], [`${mod}+Shift+7`, "Numbered list"],
      ["# , ## , - , 1. , > ", "Type at a line's start for a heading, list or quote"], ["**text** , `text`", "Type for bold or code"]];
  }
  return [...common, ...marks, [`${mod}+U`, "Underline"], ["Shift+Enter", "Line break in the paragraph"], ["Click a field or picture", "Says what it is and why it is kept"]];
}

export function DocEditor({ handle, name, height = 640, showName = true, onSaved }: {
  /** The document first opened: `file:<id>` for one Ask made, or an attachment's or SharePoint file's handle. */
  handle: string;
  name: string;
  height?: number;
  showName?: boolean;
  onSaved?: (head: string) => void;
}) {
  const [doc, setDoc] = useState<EditableDoc | null>(null);
  const [load, setLoad] = useState<{ error?: string; n: number }>({ n: 0 });
  const [status, setStatus] = useState<Status>({ kind: "idle", text: "" });
  const [notice, setNotice] = useState<string | null>(null);
  const [hint, setHint] = useState<string | null>(null);
  const [panel, setPanel] = useState<"versions" | "keys" | "link" | null>(null);
  const [linkDraft, setLinkDraft] = useState("");
  const [active, setActive] = useState<Active>(NO_ACTIVE);
  const [width, setWidth] = useState(900);
  const head = useRef(handle);
  const flow = useRef<FlowHandle | null>(null);
  const md = useRef<MdHandle | null>(null);
  const pdf = useRef<PdfHandle | null>(null);
  const saved = useRef<string>("");
  const scroll = useRef<HTMLDivElement>(null);
  const hintTimer = useRef<ReturnType<typeof setTimeout> | null>(null);

  useEffect(() => {
    const ctl = new AbortController();
    setDoc(null);
    openEditableDoc(handle, ctl.signal)
      .then((got) => {
        head.current = got.head;
        saved.current = "";
        setDoc(got);
        // a save or restore just made: said until the next change
        setStatus((s) => (s.kind === "saved" ? s : { kind: "idle", text: "" }));
        setLoad((l) => ({ n: l.n }));
      })
      .catch((e: unknown) => {
        if (ctl.signal.aborted) return;
        setLoad((l) => ({ n: l.n, error: e instanceof ApiError && e.detail ? e.detail : plainError(e) }));
      });
    return () => ctl.abort();
  }, [handle, load.n]);

  useEffect(() => {
    const el = scroll.current;
    if (!el) return;
    const measure = () => setWidth(el.clientWidth);
    measure();
    if (typeof ResizeObserver === "undefined") return;
    const ro = new ResizeObserver(measure);
    ro.observe(el);
    return () => ro.disconnect();
  }, [doc]);
  useEffect(() => () => {
    if (hintTimer.current) clearTimeout(hintTimer.current);
  }, []);

  const kind = doc?.doc.kind;
  const currentEdit = useCallback(() => (kind === "pdf" ? pdf.current?.edit() : kind === "markdown" ? md.current?.edit() : flow.current?.edit()), [kind]);
  const current = useCallback((): string => {
    const edit = currentEdit();
    return edit ? JSON.stringify(edit) : "";
  }, [currentEdit]);

  // the document as opened: what "unsaved" is measured from (set once the editor is drawn)
  const onReady = useCallback(() => {
    saved.current = current();
    setActive(NO_ACTIVE);
  }, [current]);
  // what is on screen against what was opened or last saved: unsaved or not
  const onChange = useCallback(() => {
    const now = current();
    if (!saved.current) return;
    if (flow.current) {
      const a = flow.current.active();
      setActive({ ...NO_ACTIVE, undo: a.undo, redo: a.redo, marks: { bold: a.bold, italic: a.italic, underline: a.underline } });
    } else if (md.current) {
      const a = md.current.active();
      setActive({ undo: a.undo, redo: a.redo, marks: a.marks, block: a.block, lists: a.lists, link: a.link });
    }
    setStatus((s) => (s.kind === "saving" ? s : now !== saved.current ? { kind: "dirty", text: "Unsaved changes" } : s.kind === "dirty" ? { kind: "idle", text: "" } : s));
  }, [current]);
  const say = useCallback((text: string | null, ms = 0) => {
    if (hintTimer.current) clearTimeout(hintTimer.current);
    setHint(text);
    if (text && ms) hintTimer.current = setTimeout(() => setHint(null), ms);
  }, []);
  const onRefused = useCallback((why: Refusal) => say(REFUSED[why], 6000), [say]);
  const onKept = useCallback((label: string | null) => say(label), [say]);

  const dirty = status.kind === "dirty";
  const save = useCallback(async () => {
    if (!doc) return;
    const edit = currentEdit();
    if (!edit) return;
    if (JSON.stringify(edit) === saved.current) {
      setStatus({ kind: "idle", text: "No changes to save" });
      return;
    }
    setStatus({ kind: "saving", text: "Saving" });
    try {
      const res = await saveEditableDoc(handle, head.current, edit);
      head.current = res.handle;
      setNotice(res.notes.length ? res.notes.join(" ") : null);
      onSaved?.(res.handle);
      // the new version opened again: its paragraphs as the file now has them
      setStatus({ kind: "saved", text: `Saved ${new Date().toLocaleTimeString(undefined, { hour: "numeric", minute: "2-digit" })} as a new version` });
      setLoad((l) => ({ n: l.n + 1 }));
    } catch (e) {
      if (e instanceof ApiError && e.code === "unchanged") {
        saved.current = JSON.stringify(edit);
        setStatus({ kind: "idle", text: "No changes to save" });
        return;
      }
      setStatus({ kind: "error", text: e instanceof ApiError && e.detail ? e.detail : plainError(e), conflict: e instanceof ApiError && e.status === 409 });
    }
  }, [doc, handle, onSaved, currentEdit]);

  const restore = useCallback(async (version: string) => {
    setPanel(null);
    if (dirty && !window.confirm("Your unsaved changes here will be lost. Open this version?")) return;
    setStatus({ kind: "saving", text: "Opening that version" });
    try {
      const res = await restoreEditableDoc(handle, head.current, version);
      head.current = res.handle;
      onSaved?.(res.handle);
      setStatus({ kind: "saved", text: "That version is now the newest" });
      setLoad((l) => ({ n: l.n + 1 }));
    } catch (e) {
      setStatus({ kind: "error", text: e instanceof ApiError && e.detail ? e.detail : plainError(e), conflict: e instanceof ApiError && e.status === 409 });
    }
  }, [handle, onSaved, dirty]);

  const openLink = useCallback(() => {
    if (!md.current) return;
    setLinkDraft(md.current.link() ?? "https://");
    setPanel("link");
  }, []);

  useEffect(() => {
    const key = (e: KeyboardEvent) => {
      if (!(e.ctrlKey || e.metaKey)) {
        if (e.key === "Escape" && panel) {
          e.preventDefault();
          e.stopPropagation();
          setPanel(null);
        }
        return;
      }
      const k = e.key.toLowerCase();
      if (k === "s" && !e.shiftKey) {
        e.preventDefault();
        void save();
      } else if (k === "k" && kind === "markdown" && scroll.current?.contains(document.activeElement)) {
        e.preventDefault();
        openLink();
      }
    };
    window.addEventListener("keydown", key, true);
    return () => window.removeEventListener("keydown", key, true);
  }, [save, kind, openLink, panel]);
  useEffect(() => {
    const leave = (e: BeforeUnloadEvent) => {
      if (dirty) e.preventDefault();
    };
    window.addEventListener("beforeunload", leave);
    return () => window.removeEventListener("beforeunload", leave);
  }, [dirty]);

  const model = doc?.doc;
  const versions = doc?.versions ?? [];
  const copy = !handle.startsWith("file:");
  const rich = kind === "docx" || kind === "pptx";
  const keep = (e: ReactMouseEvent) => e.preventDefault();          // the editor keeps its selection
  const markBtn = (on: boolean | undefined, label: string, testid: string, Icon: ComponentType<{ className?: string }>, act: () => void) => (
    <button type="button" className={cn(ICON_BTN, on && "bg-surface-2 text-fg")} aria-pressed={!!on} title={label} aria-label={label.replace(/ \(.*\)$/, "")} onMouseDown={keep} onClick={act} data-testid={testid}>
      <Icon className="size-4" />
    </button>
  );
  const mdMark = (m: MdMark) => () => md.current?.toggle(m);
  const mdWrap = (l: MdList) => () => md.current?.wrap(l);
  // a slide fitted to the panel's width (never larger than its own size); a page keeps its own
  // width (the panel scrolls across when narrower)
  const fit = model?.kind === "pptx" ? Math.min(1, Math.max(0.2, Math.min(width - 48, 960) / (model.width_pt * (4 / 3)))) : 1;
  const canSave = !!doc && status.kind !== "saving" && (dirty || status.kind === "error");
  const statusText = hint ?? status.text;

  return (
    <div data-testid="doc-editor" data-unsaved={dirty ? "true" : undefined} className="flex min-w-0 flex-1 flex-col overflow-hidden rounded-xl border border-border bg-bg" style={{ height }}>
      <div className="relative flex shrink-0 flex-wrap items-center gap-0.5 border-b border-border px-2 py-1.5" role="toolbar" aria-label={`${name}: editing`}>
        {showName && <p className="mr-1 min-w-0 max-w-[40%] truncate text-[13px] font-semibold text-fg" title={name}>{name}</p>}
        {model && model.kind !== "pdf" && (
          <>
            <button type="button" className={ICON_BTN} title={`Undo (${mod}+Z)`} aria-label="Undo" disabled={!active.undo} onMouseDown={keep} onClick={() => (md.current ?? flow.current)?.undo()} data-testid="doc-undo"><RotateCcw className="size-4" aria-hidden /></button>
            <button type="button" className={ICON_BTN} title={`Redo (${mod}+Shift+Z)`} aria-label="Redo" disabled={!active.redo} onMouseDown={keep} onClick={() => (md.current ?? flow.current)?.redo()} data-testid="doc-redo"><RotateCw className="size-4" aria-hidden /></button>
          </>
        )}
        {rich && (
          <>
            <span className="mx-1 h-4 w-px bg-border" aria-hidden />
            {markBtn(active.marks.bold, `Bold (${mod}+B)`, "doc-bold", I.TextB, () => flow.current?.toggle("bold"))}
            {markBtn(active.marks.italic, `Italic (${mod}+I)`, "doc-italic", I.TextItalic, () => flow.current?.toggle("italic"))}
            {markBtn(active.marks.underline, `Underline (${mod}+U)`, "doc-underline", I.TextUnderline, () => flow.current?.toggle("underline"))}
          </>
        )}
        {kind === "markdown" && (
          <>
            <span className="mx-1 h-4 w-px bg-border" aria-hidden />
            <select
              aria-label="Text style"
              data-testid="doc-block"
              className="h-7 rounded-lg border border-transparent bg-transparent px-1.5 text-[12px] text-fg hover:border-border focus:border-border-strong focus:outline-none"
              value={active.block === "other" ? "paragraph" : active.block}
              onChange={(e) => md.current?.block(e.target.value as MdBlockKind)}
            >
              <option value="paragraph">Normal text</option>
              <option value="h1">Heading 1</option>
              <option value="h2">Heading 2</option>
              <option value="h3">Heading 3</option>
            </select>
            {markBtn(active.marks.bold, `Bold (${mod}+B)`, "doc-bold", I.TextB, mdMark("bold"))}
            {markBtn(active.marks.italic, `Italic (${mod}+I)`, "doc-italic", I.TextItalic, mdMark("italic"))}
            {markBtn(active.marks.strike, `Strikethrough (${mod}+Shift+S)`, "doc-strike", I.TextStrikethrough, mdMark("strike"))}
            {markBtn(active.marks.code, `Code (${mod}+E)`, "doc-code", I.Code, mdMark("code"))}
            {markBtn(active.link, `Link (${mod}+K)`, "doc-link", I.LinkSimple, openLink)}
            <span className="mx-1 h-4 w-px bg-border" aria-hidden />
            {markBtn(active.lists.bulletList, `Bullet list (${mod}+Shift+8)`, "doc-bullets", I.ListBullets, mdWrap("bulletList"))}
            {markBtn(active.lists.orderedList, `Numbered list (${mod}+Shift+7)`, "doc-numbers", I.ListNumbers, mdWrap("orderedList"))}
            {markBtn(active.lists.taskList, "Checklist", "doc-tasks", I.ListChecks, mdWrap("taskList"))}
            {markBtn(active.lists.blockquote, `Quote (${mod}+Shift+B)`, "doc-quote", I.Quotes, mdWrap("blockquote"))}
            {markBtn(active.lists.codeBlock, `Code block (${mod}+Alt+C)`, "doc-codeblock", I.CodeBlock, mdWrap("codeBlock"))}
          </>
        )}
        {model?.kind === "pdf" && (
          <button type="button" className={BTN} onClick={() => pdf.current?.placeNote()} data-testid="doc-add-note" title="Place a text note on a page">
            <MessageSquareText className="size-3.5" aria-hidden />
            <span>Add text</span>
          </button>
        )}
        <span className="ml-auto flex min-w-0 items-center gap-1.5 truncate px-1.5 text-[12px] text-muted" role="status" aria-live="polite" data-testid="doc-status" data-kind={hint ? "hint" : status.kind}>
          {!hint && dirty && <span className="size-1.5 shrink-0 rounded-full bg-accent" aria-hidden />}
          {status.kind === "error" && !hint ? <span className="truncate text-late">{statusText}</span> : <span className="truncate" title={statusText}>{statusText}</span>}
        </span>
        {status.conflict && <button type="button" className={BTN} onClick={() => setLoad((l) => ({ n: l.n + 1 }))} data-testid="doc-reload">Reopen newest</button>}
        {model && (
          <button type="button" className={ICON_BTN} title="Keyboard shortcuts" aria-label="Keyboard shortcuts" aria-expanded={panel === "keys"} onClick={() => setPanel((p) => (p === "keys" ? null : "keys"))} data-testid="doc-keys">
            <span className="text-[13px] font-semibold" aria-hidden>?</span>
          </button>
        )}
        <div className="relative">
          <button type="button" className={BTN} aria-expanded={panel === "versions"} onClick={() => setPanel((p) => (p === "versions" ? null : "versions"))} data-testid="doc-versions" disabled={versions.length < 2} title={versions.length < 2 ? "Each save keeps a new version; none yet" : "Every version of this file"}>
            <History className="size-3.5" aria-hidden />
            <span>{versions.length < 2 ? "Versions" : `Versions (${versions.length})`}</span>
            <ChevronDown className="size-3.5" aria-hidden />
          </button>
          {panel === "versions" && (
            <ol className="absolute right-0 top-8 z-20 max-h-80 w-72 overflow-y-auto rounded-lg border border-border bg-bg p-1 text-[12px] shadow-lg" data-testid="doc-version-list">
              {[...versions].reverse().map((v, i) => (
                <li key={`${v.handle}-${i}`} className="flex items-center justify-between gap-2 rounded px-2 py-1.5 hover:bg-surface-2">
                  <span className="min-w-0 truncate">
                    {v.saved ? `${v.restored ? "Restored" : "Saved"} ${when(v.at)}` : "The file as it was made"}
                    {i === 0 && <span className="ml-1 text-muted">(open now)</span>}
                  </span>
                  <span className="flex shrink-0 items-center gap-2">
                    {v.download_url && <a href={v.download_url} download={name} className="text-muted hover:text-fg hover:underline">Download</a>}
                    {i > 0 && <button type="button" className="text-accent hover:underline" onClick={() => void restore(v.handle)}>Restore</button>}
                  </span>
                </li>
              ))}
            </ol>
          )}
        </div>
        {doc?.download_url && (
          <a href={doc.download_url} download={name} className={BTN} data-testid="doc-download" title={dirty ? "Downloads the last saved version (your unsaved changes are not in it)" : "Download this version"}>
            <Download className="size-3.5" aria-hidden />
            <span>Download</span>
          </a>
        )}
        <button
          type="button"
          onClick={() => void save()}
          disabled={!canSave}
          className={cn(BTN, canSave && "border-fg bg-fg text-bg hover:bg-fg/90 hover:text-bg")}
          data-testid="doc-save"
          title={copy ? `Save a copy for you (${mod}+S): the original stays as it is` : `Save (${mod}+S): a new version of this file, kept for you`}
        >
          {status.kind === "saving" ? "Saving" : copy ? "Save a copy" : "Save"}
        </button>
        {panel === "keys" && (
          <div className="absolute right-2 top-full z-20 mt-1 w-80 rounded-lg border border-border bg-bg p-3 text-[12px] shadow-lg" role="dialog" aria-label="Keyboard shortcuts" data-testid="doc-keys-list">
            <p className="mb-2 font-semibold text-fg">Keyboard shortcuts</p>
            <dl className="grid grid-cols-[auto_1fr] gap-x-3 gap-y-1">
              {shortcuts(kind ?? "").map(([k, what]) => (
                <div key={k} className="contents">
                  <dt className="whitespace-nowrap font-mono text-[11px] text-fg">{k}</dt>
                  <dd className="text-muted">{what}</dd>
                </div>
              ))}
            </dl>
          </div>
        )}
        {panel === "link" && (
          <form
            className="absolute left-2 top-full z-20 mt-1 flex w-96 items-center gap-1.5 rounded-lg border border-border bg-bg p-2 shadow-lg"
            data-testid="doc-link-form"
            onSubmit={(e) => {
              e.preventDefault();
              const href = linkDraft.trim();
              if (href && !/^(https?:|mailto:|tel:|\/|#)/i.test(href)) {
                say("A link starts with https://, mailto:, tel:, / or #.", 5000);
                return;
              }
              md.current?.setLink(href || null);
              setPanel(null);
            }}
          >
            <input autoFocus aria-label="Link address" value={linkDraft} onChange={(e) => setLinkDraft(e.target.value)} className="h-7 min-w-0 flex-1 rounded-md border border-border bg-bg px-2 text-[12px] outline-none focus:border-border-strong" />
            <button type="submit" className={BTN}>Apply</button>
            {active.link && <button type="button" className={BTN} onClick={() => { md.current?.setLink(null); setPanel(null); }}>Remove</button>}
          </form>
        )}
      </div>
      {notice && (
        <div className="flex shrink-0 items-start justify-between gap-3 border-b border-border bg-surface/60 px-3 py-1.5 text-[12px] text-muted" role="note" data-testid="doc-notice">
          <span>{notice}</span>
          <button type="button" className="shrink-0 text-fg hover:underline" onClick={() => setNotice(null)}>Dismiss</button>
        </div>
      )}
      <div ref={scroll} className="de-scroll relative min-h-0 flex-1 overflow-auto" style={{ ["--de-fit" as string]: String(fit) }} onMouseDown={() => panel && panel !== "link" && setPanel(null)}>
        {load.error ? (
          <div className="flex h-full flex-col items-center justify-center gap-3 p-6 text-center text-[13px] text-muted" role="alert" data-testid="doc-error">
            <p>{load.error}</p>
            <button type="button" className={BTN} onClick={() => setLoad((l) => ({ n: l.n + 1 }))}>Try again</button>
          </div>
        ) : !doc || !model ? (
          <div className="de-opening" aria-busy="true" data-testid="doc-opening">
            <span className="sr-only">Opening {name}</span>
            <span className="skeleton" /><span className="skeleton" /><span className="skeleton" /><span className="skeleton" />
          </div>
        ) : model.kind === "pdf" ? (
          <PdfEditor key={doc.head} model={model} head={doc.head} width={width} onChange={onChange} onReady={onReady} handleRef={pdf} />
        ) : model.kind === "markdown" ? (
          <div className="de-page de-md" style={{ width: "612pt", padding: "48pt 64pt" }}>
            <MdEditor key={doc.head} blocks={model.blocks} onChange={onChange} onReady={onReady} handleRef={md} />
          </div>
        ) : model.kind === "pptx" ? (
          model.slides.length ? (
            <div className="de-deck" style={{ ["--de-slide-w" as string]: `${model.width_pt}pt`, ["--de-slide-h" as string]: `${model.height_pt}pt` }}>
              <FlowEditor key={doc.head} model={model} text={false} onChange={onChange} onReady={onReady} onRefused={onRefused} onKept={onKept} handleRef={flow} />
            </div>
          ) : (
            <p className="flex h-full items-center justify-center text-[13px] text-muted" data-testid="doc-empty">This presentation has no slides.</p>
          )
        ) : (
          <div
            className={cn("de-page", model.kind === "text" && "de-text")}
            style={model.kind === "docx"
              ? { width: `${model.page.width ?? 612}pt`, padding: `${model.page.top ?? 72}pt ${model.page.right ?? 72}pt ${model.page.bottom ?? 72}pt ${model.page.left ?? 72}pt` }
              : { width: "612pt", padding: "48pt 56pt" }}
          >
            <FlowEditor key={doc.head} model={model} text={model.kind === "text"} onChange={onChange} onReady={onReady} onRefused={onRefused} onKept={onKept} handleRef={flow} />
          </div>
        )}
      </div>
    </div>
  );
}
