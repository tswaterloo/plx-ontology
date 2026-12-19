"use client";

// A living document in the chat: an Ask answer, a Word file Ask made, or a Word file the person
// opened, edited in place on the document page (doc-frame.tsx): select-and-Ask through Ask's
// own path (POST /api/ask), comments with replies, editing or suggesting, version history with
// restore, Word / PDF / Markdown export, and saving back to the Word file. Kept by the server
// (/api/ask-docs); the editor never decides what the content is or how it reads.
import { useCallback, useEffect, useRef, useState } from "react";
import { EditorContent, useEditor, type Editor, type JSONContent } from "@tiptap/react";
import StarterKit from "@tiptap/starter-kit";
import { TaskItem, TaskList } from "@tiptap/extension-list";
import { Table, TableCell, TableHeader, TableRow } from "@tiptap/extension-table";
import { Placeholder } from "@tiptap/extensions";
import Highlight from "@tiptap/extension-highlight";
import Image from "@tiptap/extension-image";
import { disableSuggestChanges, enableSuggestChanges } from "@handlewithcare/prosemirror-suggest-changes";
import { ask } from "@/lib/api-ask";
import { ApiError, plainError } from "@/lib/errors";
import {
  addComment,
  contentToMarkdown,
  deleteComment,
  downloadDoc,
  getDoc,
  getVersion,
  markdownToContent,
  openDoc,
  replyComment,
  resolveComment,
  restoreVersion,
  saveAsFile,
  saveDoc,
  type DocOrigin,
  type LivingDocData,
  type PMNode,
} from "@/lib/api-living-docs";
import { DocFrame, newId, when, type DocAsk, type DocComments, type DocMode, type MenuItem } from "./doc-frame";
import { CommentMark, Deletion, Insertion, Modification, SuggestChanges, SuggestDocument } from "./extensions";
import * as I from "./icons";

const SAVE_AFTER_MS = 1200;

/** The editor's schema: the node and mark names operating/living_doc.py validates. */
export function docExtensions(opts: { placeholder?: string; history?: boolean } = {}) {
  return [
    StarterKit.configure({ document: false, ...(opts.history === false ? { undoRedo: false as const } : {}), link: { openOnClick: false, autolink: true, protocols: ["mailto", "tel"] } }),
    SuggestDocument,
    TaskList,
    TaskItem.configure({ nested: true }),
    Table.configure({ resizable: false }),
    TableRow,
    TableHeader,
    TableCell,
    Highlight,
    Image.configure({ inline: false, allowBase64: true }),
    Placeholder.configure({ placeholder: opts.placeholder ?? "Write, or select text and Ask" }),
    CommentMark,
    Insertion,
    Deletion,
    Modification,
    SuggestChanges,
  ];
}

/** A selection's nodes as whole blocks of a document (text in a paragraph, list items in their
 * list, cells and rows in their table), so its Markdown says what the part is. */
function asBlocks(nodes: PMNode[]): PMNode[] {
  if (nodes.length === 0) return [{ type: "paragraph" }];
  const t = nodes[0].type;
  if (t === "text" || t === "hardBreak") return [{ type: "paragraph", content: nodes }];
  if (t === "listItem") return [{ type: "bulletList", content: nodes }];
  if (t === "taskItem") return [{ type: "taskList", content: nodes }];
  if (t === "tableRow") return [{ type: "table", content: nodes }];
  if (t === "tableCell" || t === "tableHeader") return [{ type: "table", content: [{ type: "tableRow", content: nodes }] }];
  return nodes;
}

/** Ask rewrites (or writes at the cursor) one part of the document through Ask's own path:
 * the whole document and the part go in the question; the answer's Markdown goes in place
 * (as suggestions in suggest mode). Throws when it could not. */
export async function askIntoDocument(editor: Editor, instruction: string, before: () => Promise<unknown>, after: (label: string) => Promise<unknown>): Promise<void> {
  const { from, to, empty } = editor.state.selection;
  const marked = editor.state.tr.insertText("⟧", to).insertText("⟦", from).doc;
  const sliced = (editor.state.doc.slice(from, to).content.toJSON() ?? []) as PMNode[];
  editor.setEditable(false);
  try {
    const [docText, part] = await Promise.all([
      contentToMarkdown(marked.toJSON() as PMNode),
      empty ? Promise.resolve("") : contentToMarkdown({ type: "doc", content: asBlocks(sliced) }),
    ]);
    const question = empty
      ? `In my document below, write what I ask at the place marked ⟦⟧: ${instruction}\n\nRead whatever you need. Reply with only the new text for that place, in Markdown, ready to put there: no preface, no notes, no markers.\n\nMy document:\n\n${docText}`
      : `In my document below, rewrite the part between ⟦ and ⟧ as I ask: ${instruction}\n\nThe part now reads:\n\n${part}\n\nRead whatever you need. Reply with only the new text for that part, in Markdown, ready to put in its place: no preface, no notes, no markers.\n\nMy document:\n\n${docText}`;
    await before();
    let answer: string | null = null;
    for await (const ev of ask({ question, conversation_id: newId("doc") } as never, undefined, { machine: true })) {
      if (ev.event === "answer") answer = ev.data.direct_answer ?? "";
      else if (ev.event === "error") throw new Error((ev.data as { message?: string }).message || "Ask could not answer");
    }
    if (!answer || !answer.trim()) throw new Error("Ask gave no text for that part");
    const content = await markdownToContent(answer.trim());
    const blocks = (content.content ?? []) as JSONContent[];
    editor.setEditable(true);
    const sameBlock = editor.state.doc.resolve(from).sameParent(editor.state.doc.resolve(to));
    const one = blocks.length === 1 && blocks[0].type === "paragraph";
    editor.chain().focus().insertContentAt({ from, to }, one && sameBlock ? (blocks[0].content ?? []) : blocks).run();
    await after(`Ask: ${instruction}`.slice(0, 200));
  } finally {
    editor.setEditable(true);
  }
}

type Props = {
  origin: DocOrigin;
  /** Shown in the header while the document opens. */
  name?: string;
  onClose?: () => void;
  /** Show nothing when the document is not the reader's to open (a colleague's file in a
   * shared conversation): its file card stays as it was. */
  quietIfNotFound?: boolean;
};

/** Opens the document for `origin` (the same origin reopens the same document) and edits it. */
export function LivingDoc({ origin, name, onClose, quietIfNotFound }: Props) {
  const [doc, setDoc] = useState<LivingDocData | null>(null);
  const [error, setError] = useState<string | null>(null);
  const [notFound, setNotFound] = useState(false);
  const key = JSON.stringify(origin);
  useEffect(() => {
    const ctl = new AbortController();
    setError(null);
    setNotFound(false);
    openDoc(JSON.parse(key) as DocOrigin, ctl.signal)
      .then(setDoc)
      .catch((e) => {
        if (ctl.signal.aborted) return;
        if (e instanceof ApiError && e.status === 404) setNotFound(true);
        setError(plainError(e));
      });
    return () => ctl.abort();
  }, [key]);
  if (error && notFound && quietIfNotFound) return null;
  if (error) {
    return (
      <div className="ld ld-small" data-testid="living-doc-error">
        <div className="ld-head">
          <span className="ld-head-left"><I.FileText className="ld-head-ic" /><span className="ld-status">{name ?? "Document"}</span></span>
          {onClose && <button type="button" className="ld-tb" onClick={onClose} aria-label="Close document"><I.X /></button>}
        </div>
        <p className="ld-note" role="alert">This document could not be opened: {error}</p>
      </div>
    );
  }
  if (!doc) {
    return (
      <div className="ld ld-small" data-testid="living-doc-loading" aria-busy="true">
        <div className="ld-head"><span className="ld-head-left"><I.FileText className="ld-head-ic" /><span className="ld-status">Opening {name ?? "the document"}</span></span></div>
        <div className="ld-skeleton"><span /><span /><span /></div>
      </div>
    );
  }
  return <DocEditor initial={doc} onClose={onClose} />;
}

type SaveState = { state: "saved" | "saving" | "unsaved" | "error"; message?: string };

function DocEditor({ initial, onClose }: { initial: LivingDocData; onClose?: () => void }) {
  const [data, setData] = useState(initial);
  const title = data.title;
  const [save, setSave] = useState<SaveState>({ state: "saved" });
  const [mode, setMode] = useState<DocMode>(initial.mode);
  const [history, setHistory] = useState(false);
  const [full, setFull] = useState(false);
  const [notice, setNotice] = useState<string | null>(null);
  const rev = useRef(initial.rev);
  const timer = useRef<ReturnType<typeof setTimeout> | null>(null);
  const saving = useRef<Promise<void> | null>(null);
  const dirty = useRef(false);
  const titleRef = useRef(initial.title);
  const modeRef = useRef<"edit" | "suggest">(initial.mode);

  const editor = useEditor({
    // TipTap's own stylesheet is an inline <style> the app's content security policy refuses
    // (a console error on every page that mounts one); its rules are in living-doc.css
    injectCSS: false,
    extensions: docExtensions(),
    content: initial.content as JSONContent,
    immediatelyRender: false,
    shouldRerenderOnTransaction: false,
    editorProps: { attributes: { "aria-label": "Document text", spellcheck: "true" } },
    onUpdate: ({ transaction }) => {
      if (transaction.docChanged) schedule();
    },
  }, []);   // made once: its handlers read refs, so a re-render never re-applies its options

  useEffect(() => {
    if (editor && initial.mode === "suggest") enableSuggestChanges(editor.state, editor.view.dispatch);
  }, [editor, initial.mode]);

  const applyDoc = useCallback((d: LivingDocData, replaceContent: boolean) => {
    rev.current = d.rev;
    setData(d);
    if (replaceContent && editor) editor.commands.setContent(d.content as JSONContent, { emitUpdate: false });
  }, [editor]);

  const flush = useCallback(async (label?: string): Promise<boolean> => {
    if (!editor) return false;
    if (timer.current) clearTimeout(timer.current);
    timer.current = null;
    while (saving.current) await saving.current;
    if (!dirty.current && !label) return true;
    dirty.current = false;
    setSave({ state: "saving" });
    let ok = true;
    const run = (async () => {
      try {
        const got = await saveDoc(data.id, { rev: rev.current, content: editor.getJSON() as PMNode, title: titleRef.current, mode: modeRef.current, ...(label ? { label } : {}) });
        if (got.ok) {
          applyDoc(got.doc, false);
          setSave({ state: "saved" });
        } else {
          const fresh = await getDoc(data.id);
          applyDoc(fresh, true);
          titleRef.current = fresh.title;
          setSave({ state: "saved" });
          setNotice("This document was changed in another window, so it was reloaded. Your last few seconds of typing here were not saved.");
          ok = false;
        }
      } catch (e) {
        dirty.current = true;
        ok = false;
        setSave({ state: "error", message: plainError(e) });
      }
    })();
    saving.current = run;
    await run;
    saving.current = null;
    return ok;
  }, [editor, data.id, applyDoc]);

  const flushRef = useRef(flush);
  flushRef.current = flush;
  function schedule() {
    dirty.current = true;
    setSave({ state: "unsaved" });
    if (timer.current) clearTimeout(timer.current);
    timer.current = setTimeout(() => void flushRef.current(), SAVE_AFTER_MS);
  }

  useEffect(() => {
    const beforeUnload = (ev: BeforeUnloadEvent) => {
      if (dirty.current) {
        void flushRef.current();
        ev.preventDefault();
      }
    };
    window.addEventListener("beforeunload", beforeUnload);
    return () => {
      window.removeEventListener("beforeunload", beforeUnload);
      if (dirty.current) void flushRef.current();
    };
  }, []);

  if (!editor) return <div className="ld ld-small"><div className="ld-skeleton"><span /><span /></div></div>;

  const setModeTo = (m: DocMode) => {
    if (m === "view") return;
    (m === "suggest" ? enableSuggestChanges : disableSuggestChanges)(editor.state, editor.view.dispatch);
    setMode(m);
    modeRef.current = m;
    schedule();
  };
  const guard = async (f: () => Promise<unknown>) => {
    try {
      await f();
    } catch (e) {
      setNotice(plainError(e));
    }
  };
  const comments: DocComments = {
    canComment: true,
    threads: data.comments.map((c) => ({ id: c.id, body: c.body, quote: c.quote, by: c.by, at: c.at, resolved: c.resolved, replies: c.replies })),
    add: async (c) => { await flush(); applyDoc(await addComment(data.id, c), false); },
    reply: async (id, body) => applyDoc(await replyComment(data.id, id, body), false),
    resolve: async (id, v) => applyDoc(await resolveComment(data.id, id, v), false),
    remove: async (id) => { schedule(); applyDoc(await deleteComment(data.id, id), false); },
  };
  const askRun: DocAsk = {
    run: async (instruction) => {
      try {
        await askIntoDocument(editor, instruction, () => flush(), (label) => flush(label));
      } catch (e) {
        setNotice(`Ask could not change that part: ${e instanceof ApiError ? plainError(e) : e instanceof Error ? e.message : String(e)}`);
      }
    },
  };
  // a Word file Ask made is saved back among the chat's files; an original (SharePoint, a mail
  // attachment) is never written: a Word copy goes among the person's Ask files
  const isFile = data.origin.kind === "file";
  const exportAs = (fmt: "docx" | "pdf" | "md") => guard(async () => { await flush(); await downloadDoc(data.id, fmt, title || "Document"); });
  const more: MenuItem[] = [
    { label: "Version history", icon: <I.ClockCounterClockwise />, onSelect: () => setHistory(true) },
    "sep",
    { label: "Download as Word", icon: <I.DownloadSimple />, onSelect: () => exportAs("docx") },
    { label: "Download as PDF", icon: <I.DownloadSimple />, onSelect: () => exportAs("pdf") },
    { label: "Download as Markdown", icon: <I.DownloadSimple />, onSelect: () => exportAs("md") },
    "sep",
    {
      label: isFile ? "Save to the Word file" : "Save as a Word file",
      hint: isFile ? undefined : "in your Ask files",
      icon: <I.FloppyDisk />,
      onSelect: () => guard(async () => { await flush(); applyDoc(await saveAsFile(data.id), false); setNotice(null); }),
    },
  ];
  const statusText = save.state === "saving" ? "Saving…" : save.state === "unsaved" ? "Edited" : save.state === "error" ? `Not saved: ${save.message ?? "try again"}` : `Saved ${when(data.updated_at)}`;

  return (
    <DocFrame
      editor={editor}
      name={data.origin.name || title}
      status={{ text: statusText, tone: save.state === "error" ? "error" : undefined, retry: save.state === "error" ? () => void flush() : undefined }}
      mode={mode}
      modes={["edit", "suggest"]}
      onMode={setModeTo}
      comments={comments}
      more={more}
      ask={askRun}
      full={full}
      onFull={setFull}
      onClose={onClose ? () => { void flush(); onClose(); } : undefined}
      panel={history ? { key: "history", onClose: () => setHistory(false), node: (
        <HistoryPanel doc={data} onClose={() => setHistory(false)} onRestore={(n) => guard(async () => {
          await flush();
          const d = await restoreVersion(data.id, n, rev.current);
          applyDoc(d, true);
          titleRef.current = d.title;
        })} />
      ) } : null}
      notices={
        <>
          {data.import_notes.length > 0 && (
            <p className="ld-note" data-testid="living-doc-import-notes">
              The Word file also has {data.import_notes.map((n) => `${n.count} × ${n.what}`).join(", ")}. The editor does not show these, so a Word file saved from here will not have them; the original file stays as it was.
            </p>
          )}
          {data.file && (
            <p className="ld-note ld-note-quiet" data-testid="living-doc-file">
              Saved as {data.file.name} · {when(data.file.at)} · <a className="ld-link" href={data.file.download_url}>Download</a>
            </p>
          )}
          {notice && <p className="ld-note" role="alert">{notice} <button type="button" className="ld-link" onClick={() => setNotice(null)}>Dismiss</button></p>}
        </>
      }
    />
  );
}

function HistoryPanel({ doc, onRestore, onClose }: { doc: LivingDocData; onRestore: (n: number) => Promise<void>; onClose: () => void }) {
  const [open, setOpen] = useState<number | null>(null);
  const [content, setContent] = useState<PMNode | null>(null);
  const [err, setErr] = useState<string | null>(null);
  const versions = [...doc.versions].reverse();
  const current = doc.versions[doc.versions.length - 1]?.n;
  useEffect(() => {
    if (open === null) return;
    let gone = false;
    setContent(null);
    setErr(null);
    getVersion(doc.id, open).then((v) => { if (!gone) setContent(v.content); }).catch((e) => { if (!gone) setErr(plainError(e)); });
    return () => { gone = true; };
  }, [open, doc.id]);
  return (
    <aside className="ld-side" aria-label="Version history" data-testid="living-doc-history">
      <div className="ld-side-head"><strong>Version history</strong><button type="button" className="ld-tb" aria-label="Close history" onClick={onClose}><I.X /></button></div>
      {versions.map((v) => (
        <div key={v.n} className="ld-ver-wrap">
          <button type="button" className="ld-ver" aria-pressed={open === v.n} onClick={() => setOpen(open === v.n ? null : v.n)}>
            <span className="ld-ver-label">{v.label}{v.n === current ? <span className="ld-ver-now">Current</span> : null}</span>
            <span className="ld-when">{v.by} · {when(v.at)}</span>
          </button>
          {open === v.n && (
            <div>
              {err && <p className="ld-note">{err}</p>}
              {content && <VersionPreview content={content} />}
              {v.n !== current && content && (
                <button type="button" className="ld-primary" onClick={() => void onRestore(v.n).then(() => setOpen(null))}>Restore this version</button>
              )}
            </div>
          )}
        </div>
      ))}
    </aside>
  );
}

function VersionPreview({ content }: { content: PMNode }) {
  const editor = useEditor({ injectCSS: false, extensions: docExtensions({ placeholder: "" }), content: content as JSONContent, editable: false, immediatelyRender: false }, [content]);   // remade per version
  return <div className="ld-preview ld-doc"><EditorContent editor={editor} /></div>;
}

export default LivingDoc;
