"use client";

// The editor every living document shows in: a chat's document (living-doc.tsx) and a shared
// one (shared-doc-editor.tsx). The page is the document exactly as the model or the person
// wrote it: nothing is added above, around or inside it (no title block, no date or author on
// the page; those are in the version history). Around it, as the app's own chrome: an outline
// rail of the document's own headings, a floating toolbar at the foot (table, text style,
// lists, insert, more, Ask), Editing / Suggesting / Viewing, comments in a side panel, the
// people here now, and Share.
import "./living-doc.css";
import { useCallback, useEffect, useRef, useState, type ReactNode } from "react";
import { EditorContent, type Editor } from "@tiptap/react";
import { BubbleMenu } from "@tiptap/react/menus";
import {
  applySuggestion,
  applySuggestions,
  revertSuggestion,
  revertSuggestions,
  suggestChangesKey,
} from "@handlewithcare/prosemirror-suggest-changes";
import { plainError } from "@/lib/errors";
import * as I from "./icons";

export type DocMode = "edit" | "suggest" | "view";
export type DocReply = { id: string; body: string; by: string; at: string };
export type DocThread = { id: string; body: string; quote: string; by: string; at: string; resolved: boolean; replies: DocReply[]; mine?: boolean };
export type DocComments = {
  threads: DocThread[];
  canComment: boolean;
  add(c: { id: string; body: string; quote: string }): Promise<void>;
  reply(id: string, body: string): Promise<void>;
  resolve(id: string, resolved: boolean): Promise<void>;
  remove(id: string): Promise<void>;
};
export type DocPerson = { name: string; color: string };
export type MenuItem = { label: string; onSelect: () => void | Promise<void>; hint?: string; disabled?: boolean; icon?: ReactNode } | "sep";
export type DocAsk = { run(instruction: string): Promise<void> } | { unavailable: string };

const MODE_WORDS: Record<DocMode, { label: string; help: string }> = {
  edit: { label: "Editing", help: "Edit the document directly" },
  suggest: { label: "Suggesting", help: "Edits become suggestions to accept or reject" },
  view: { label: "Viewing", help: "Read without changing anything" },
};
const PALETTE = ["#b4572e", "#2e6eb4", "#2e9a5a", "#8a4bb4", "#b48a2e", "#2e9aa0", "#a8326e"];

export function personColor(name: string): string {
  let h = 0;
  for (const ch of name) h = (h * 31 + ch.charCodeAt(0)) >>> 0;
  return PALETTE[h % PALETTE.length];
}

export function newId(prefix: string): string {
  const a = new Uint8Array(6);
  crypto.getRandomValues(a);
  return prefix + Array.from(a, (b) => b.toString(16).padStart(2, "0")).join("");
}

export function when(at: string): string {
  const d = new Date(at);
  if (Number.isNaN(d.getTime())) return "";
  return d.toLocaleString(undefined, { month: "short", day: "numeric", hour: "numeric", minute: "2-digit" });
}

function initials(name: string): string {
  const parts = name.trim().split(/\s+/).filter(Boolean);
  return ((parts[0]?.[0] ?? "") + (parts.length > 1 ? parts[parts.length - 1][0] : "")).toUpperCase() || "?";
}

/** The ids of the suggestions in the document, in order. */
function suggestionCount(editor: Editor): number {
  const seen = new Set<unknown>();
  editor.state.doc.descendants((node) => {
    for (const m of node.marks) if (m.type.name === "insertion" || m.type.name === "deletion" || m.type.name === "modification") seen.add(m.attrs.id);
  });
  return seen.size;
}

function marksAt(editor: Editor): { suggestion: string | number | null; comments: string[] } {
  const { $from } = editor.state.selection;
  const marks = [...$from.marks(), ...($from.nodeAfter?.marks ?? [])];
  const sug = marks.find((m) => m.type.name === "insertion" || m.type.name === "deletion" || m.type.name === "modification");
  return { suggestion: (sug?.attrs.id as string | number | undefined) ?? null, comments: [...new Set(marks.filter((m) => m.type.name === "comment").map((m) => String(m.attrs.id)))] };
}

export function commentRanges(editor: Editor, id: string): { from: number; to: number }[] {
  const out: { from: number; to: number }[] = [];
  editor.state.doc.descendants((node, pos) => {
    if (node.isText && node.marks.some((m) => m.type.name === "comment" && String(m.attrs.id) === id)) {
      const last = out[out.length - 1];
      if (last && last.to === pos) last.to = pos + node.nodeSize;
      else out.push({ from: pos, to: pos + node.nodeSize });
    }
  });
  return out;
}

type Heading = { level: number; text: string; pos: number };
function headingsOf(editor: Editor): Heading[] {
  const out: Heading[] = [];
  editor.state.doc.descendants((node, pos) => {
    if (node.type.name === "heading") out.push({ level: Number(node.attrs.level), text: node.textContent, pos });
    return node.type.name !== "heading";
  });
  return out;
}

/** A menu that opens from a button and closes on a click outside or Escape. */
function Pop({ button, children, align = "left", up = false, label, testId }: { button: ReactNode; children: (close: () => void) => ReactNode; align?: "left" | "right" | "center"; up?: boolean; label: string; testId?: string }) {
  const [open, setOpen] = useState(false);
  const ref = useRef<HTMLSpanElement>(null);
  useEffect(() => {
    if (!open) return;
    const away = (e: MouseEvent) => { if (ref.current && !ref.current.contains(e.target as Node)) setOpen(false); };
    const esc = (e: KeyboardEvent) => { if (e.key === "Escape") setOpen(false); };
    document.addEventListener("mousedown", away);
    document.addEventListener("keydown", esc);
    return () => { document.removeEventListener("mousedown", away); document.removeEventListener("keydown", esc); };
  }, [open]);
  return (
    <span className="ld-pop" ref={ref}>
      <button type="button" className="ld-tb" aria-haspopup="menu" aria-expanded={open} aria-label={label} title={label} data-testid={testId} onMouseDown={(e) => e.preventDefault()} onClick={() => setOpen((o) => !o)}>
        {button}
      </button>
      {open && (
        <div className={`ld-menu ld-menu-${align} ${up ? "ld-menu-up" : ""}`} role="menu" aria-label={label}>
          {children(() => setOpen(false))}
        </div>
      )}
    </span>
  );
}

function Item({ icon, label, hint, on, onClick, disabled }: { icon?: ReactNode; label: string; hint?: string; on?: boolean; onClick: () => void; disabled?: boolean }) {
  return (
    <button type="button" role="menuitem" className="ld-item" aria-pressed={on} disabled={disabled} onMouseDown={(e) => e.preventDefault()} onClick={onClick}>
      <span className="ld-item-ic">{icon}</span>
      <span className="ld-item-label">{label}</span>
      {hint && <span className="ld-item-hint">{hint}</span>}
    </button>
  );
}

const MOD = typeof navigator !== "undefined" && /Mac|iPhone|iPad/.test(navigator.platform) ? "⌘" : "Ctrl+";

function FloatingToolbar({ editor, more, ask, onAsk, readOnly, onPicture }: { editor: Editor; more: MenuItem[]; ask: DocAsk; onAsk: () => void; readOnly: boolean; onPicture: () => void }) {
  const c = () => editor.chain().focus();
  const inTable = editor.isActive("table");
  const style = editor.isActive("heading", { level: 1 }) ? "Heading 1" : editor.isActive("heading", { level: 2 }) ? "Heading 2" : editor.isActive("heading", { level: 3 }) ? "Heading 3" : editor.isActive("blockquote") ? "Quote" : editor.isActive("codeBlock") ? "Code" : "Text";
  return (
    <div className="ld-float" role="toolbar" aria-label="Document tools" data-testid="living-doc-toolbar">
      {!readOnly && (
        <>
          {inTable ? (
            <Pop label="Table" button={<><I.Table /><I.CaretDown className="ld-caret" /></>} up align="left">
              {(close) => (
                <>
                  <Item icon={<I.Rows />} label="Add row below" onClick={() => { c().addRowAfter().run(); close(); }} />
                  <Item icon={<I.Columns />} label="Add column right" onClick={() => { c().addColumnAfter().run(); close(); }} />
                  <Item icon={<I.Rows />} label="Delete row" onClick={() => { c().deleteRow().run(); close(); }} />
                  <Item icon={<I.Columns />} label="Delete column" onClick={() => { c().deleteColumn().run(); close(); }} />
                  <Item label="Header row" on={editor.isActive("tableHeader")} onClick={() => { c().toggleHeaderRow().run(); close(); }} />
                  <div className="ld-menu-sep" />
                  <Item icon={<I.Trash />} label="Delete table" onClick={() => { c().deleteTable().run(); close(); }} />
                </>
              )}
            </Pop>
          ) : (
            <button type="button" className="ld-tb" aria-label="Insert table" title="Insert table" onMouseDown={(e) => e.preventDefault()} onClick={() => c().insertTable({ rows: 3, cols: 3, withHeaderRow: true }).run()}>
              <I.Table />
            </button>
          )}
          <Pop label={`Text style: ${style}`} button={<><I.TextAa /><I.CaretDown className="ld-caret" /></>} up testId="living-doc-style">
            {(close) => (
              <>
                <Item icon={<I.Paragraph />} label="Text" hint={`${MOD}⌥0`} on={style === "Text"} onClick={() => { c().setParagraph().run(); close(); }} />
                <Item icon={<I.TextHOne />} label="Heading 1" hint={`${MOD}⌥1`} on={style === "Heading 1"} onClick={() => { c().setHeading({ level: 1 }).run(); close(); }} />
                <Item icon={<I.TextHTwo />} label="Heading 2" hint={`${MOD}⌥2`} on={style === "Heading 2"} onClick={() => { c().setHeading({ level: 2 }).run(); close(); }} />
                <Item icon={<I.TextHThree />} label="Heading 3" hint={`${MOD}⌥3`} on={style === "Heading 3"} onClick={() => { c().setHeading({ level: 3 }).run(); close(); }} />
                <Item icon={<I.Quotes />} label="Quote" hint={`${MOD}⇧B`} on={style === "Quote"} onClick={() => { c().toggleBlockquote().run(); close(); }} />
                <Item icon={<I.CodeBlock />} label="Code" hint={`${MOD}⌥C`} on={style === "Code"} onClick={() => { c().toggleCodeBlock().run(); close(); }} />
                <div className="ld-menu-sep" />
                <div className="ld-menu-row">
                  {[
                    { k: "bold", l: "Bold", i: <I.TextB />, f: () => c().toggleBold().run() },
                    { k: "italic", l: "Italic", i: <I.TextItalic />, f: () => c().toggleItalic().run() },
                    { k: "underline", l: "Underline", i: <I.TextUnderline />, f: () => c().toggleUnderline().run() },
                    { k: "strike", l: "Strikethrough", i: <I.TextStrikethrough />, f: () => c().toggleStrike().run() },
                    { k: "highlight", l: "Highlight", i: <I.HighlighterCircle />, f: () => c().toggleHighlight().run() },
                    { k: "code", l: "Inline code", i: <I.Code />, f: () => c().toggleCode().run() },
                  ].map((b) => (
                    <button key={b.k} type="button" className="ld-tb" aria-pressed={editor.isActive(b.k)} aria-label={b.l} title={b.l} onMouseDown={(e) => e.preventDefault()} onClick={b.f}>{b.i}</button>
                  ))}
                </div>
              </>
            )}
          </Pop>
          <Pop label="Lists" button={<><I.ListBullets /><I.CaretDown className="ld-caret" /></>} up testId="living-doc-lists">
            {(close) => (
              <>
                <Item icon={<I.ListBullets />} label="Bulleted list" hint={`⇧${MOD}8`} on={editor.isActive("bulletList")} onClick={() => { c().toggleBulletList().run(); close(); }} />
                <Item icon={<I.ListNumbers />} label="Numbered list" hint={`⇧${MOD}7`} on={editor.isActive("orderedList")} onClick={() => { c().toggleOrderedList().run(); close(); }} />
                <Item icon={<I.ListChecks />} label="Checklist" hint={`⇧${MOD}9`} on={editor.isActive("taskList")} onClick={() => { c().toggleTaskList().run(); close(); }} />
              </>
            )}
          </Pop>
          <Pop label="Insert" button={<><I.Plus /><I.CaretDown className="ld-caret" /></>} up testId="living-doc-insert">
            {(close) => (
              <>
                <Item icon={<I.Table />} label="Table" onClick={() => { c().insertTable({ rows: 3, cols: 3, withHeaderRow: true }).run(); close(); }} />
                <Item icon={<I.Image />} label="Picture" onClick={() => { close(); onPicture(); }} />
                <Item icon={<I.Minus />} label="Divider" onClick={() => { c().setHorizontalRule().run(); close(); }} />
                <Item icon={<I.CodeBlock />} label="Code block" onClick={() => { c().setCodeBlock().run(); close(); }} />
                <Item icon={<I.ListChecks />} label="Checklist" onClick={() => { c().toggleTaskList().run(); close(); }} />
              </>
            )}
          </Pop>
        </>
      )}
      <Pop label="More" button={<I.DotsThree />} up align={readOnly ? "center" : "right"} testId="living-doc-more">
        {(close) => (
          <>
            {!readOnly && (
              <>
                <Item icon={<I.ArrowCounterClockwise />} label="Undo" hint={`${MOD}Z`} disabled={!editor.can().undo()} onClick={() => { c().undo().run(); close(); }} />
                <Item icon={<I.ArrowClockwise />} label="Redo" hint={`⇧${MOD}Z`} disabled={!editor.can().redo()} onClick={() => { c().redo().run(); close(); }} />
                <div className="ld-menu-sep" />
              </>
            )}
            {more.map((m, i) => m === "sep"
              ? <div key={i} className="ld-menu-sep" />
              : <Item key={m.label} icon={m.icon} label={m.label} hint={m.hint} disabled={m.disabled} onClick={() => { close(); void m.onSelect(); }} />)}
          </>
        )}
      </Pop>
      {!readOnly && (
        <button
          type="button"
          className="ld-ask"
          onMouseDown={(e) => e.preventDefault()}
          onClick={onAsk}
          disabled={"unavailable" in ask}
          title={"unavailable" in ask ? ask.unavailable : "Ask to write or rewrite part of this document"}
          data-testid="living-doc-ask-bar"
        >
          <I.ChatCircleText /> Ask
        </button>
      )}
    </div>
  );
}

function OutlineRail({ editor, scroller }: { editor: Editor; scroller: React.RefObject<HTMLDivElement | null> }) {
  const heads = headingsOf(editor);
  const [active, setActive] = useState(0);
  useEffect(() => {
    const el = scroller.current;
    if (!el) return;
    const onScroll = () => {
      const top = el.getBoundingClientRect().top + 80;
      let at = 0;
      heads.forEach((h, i) => {
        const dom = editor.view.nodeDOM(h.pos) as HTMLElement | null;
        if (dom && dom.getBoundingClientRect().top <= top) at = i;
      });
      setActive(at);
    };
    onScroll();
    el.addEventListener("scroll", onScroll, { passive: true });
    return () => el.removeEventListener("scroll", onScroll);
  });
  if (heads.length < 2) return null;
  const go = (h: Heading) => {
    const dom = editor.view.nodeDOM(h.pos) as HTMLElement | null;
    dom?.scrollIntoView({ behavior: "smooth", block: "start" });
  };
  return (
    <nav className="ld-rail" aria-label="Outline" data-testid="living-doc-outline">
      <ul className="ld-rail-marks" aria-hidden>
        {heads.map((h, i) => <li key={i} className="ld-rail-mark" data-level={Math.min(h.level, 3)} data-on={i === active} />)}
      </ul>
      <ul className="ld-rail-list">
        {heads.map((h, i) => (
          <li key={i}>
            <button type="button" data-level={Math.min(h.level, 3)} data-on={i === active} onClick={() => go(h)}>{h.text || "Untitled section"}</button>
          </li>
        ))}
      </ul>
    </nav>
  );
}

function Avatar({ name, color, size = 26 }: { name: string; color?: string; size?: number }) {
  return (
    <span className="ld-avatar" title={name} style={{ background: color ?? personColor(name), width: size, height: size, fontSize: size * 0.4 }}>
      {initials(name)}
    </span>
  );
}

function CommentsSide({ editor, comments, active, setActive, onClose }: { editor: Editor; comments: DocComments; active: string | null; setActive: (id: string | null) => void; onClose: () => void }) {
  const [showResolved, setShowResolved] = useState(false);
  const [error, setError] = useState<string | null>(null);
  const open = comments.threads.filter((t) => !t.resolved);
  const done = comments.threads.filter((t) => t.resolved);
  const list = showResolved ? done : open;
  const go = (t: DocThread) => {
    setActive(t.id);
    const r = commentRanges(editor, t.id)[0];
    if (r) {
      editor.commands.setTextSelection(r);
      (editor.view.domAtPos(r.from).node as HTMLElement | null)?.parentElement?.scrollIntoView({ behavior: "smooth", block: "center" });
    }
  };
  const guard = (f: () => Promise<void>) => f().catch((e) => setError(plainError(e)));
  return (
    <aside className="ld-side" aria-label="Comments" data-testid="living-doc-comments">
      <div className="ld-side-head">
        <strong>Comments</strong>
        <span className="ld-side-tabs">
          <button type="button" aria-pressed={!showResolved} onClick={() => setShowResolved(false)}>Open {open.length > 0 ? open.length : ""}</button>
          <button type="button" aria-pressed={showResolved} onClick={() => setShowResolved(true)}>Resolved {done.length > 0 ? done.length : ""}</button>
        </span>
        <button type="button" className="ld-tb" aria-label="Close comments" onClick={onClose}><I.X /></button>
      </div>
      {error && <p className="ld-note" role="alert">{error}</p>}
      {list.length === 0 && (
        <p className="ld-empty">{showResolved ? "No resolved comments." : comments.canComment ? "Select text and choose Comment to start a thread." : "No comments yet."}</p>
      )}
      {list.map((t) => (
        <Thread key={t.id} t={t} active={active === t.id} onGo={() => go(t)} comments={comments} guard={guard} editor={editor} />
      ))}
    </aside>
  );
}

function Thread({ t, active, onGo, comments, guard, editor }: { t: DocThread; active: boolean; onGo: () => void; comments: DocComments; guard: (f: () => Promise<void>) => void; editor: Editor }) {
  const [reply, setReply] = useState("");
  const remove = () => guard(async () => {
    const tr = editor.state.tr;
    for (const r of commentRanges(editor, t.id)) tr.removeMark(r.from, r.to, editor.schema.marks.comment.create({ id: t.id }));
    tr.setMeta(suggestChangesKey, { skip: true });
    if (tr.docChanged) editor.view.dispatch(tr);
    await comments.remove(t.id);
  });
  return (
    <div className="ld-thread" data-active={active} data-resolved={t.resolved} data-testid="living-doc-thread" onClick={onGo}>
      {t.quote && <div className="ld-quote">{t.quote}</div>}
      <div className="ld-msg">
        <Avatar name={t.by} size={24} />
        <div className="ld-msg-body">
          <div className="ld-who">{t.by}<span className="ld-when">{when(t.at)}</span></div>
          <p>{t.body}</p>
        </div>
        {comments.canComment && (
          <span className="ld-thread-acts" onClick={(e) => e.stopPropagation()}>
            <button type="button" className="ld-tb" aria-label={t.resolved ? "Reopen" : "Resolve"} title={t.resolved ? "Reopen" : "Resolve"} onClick={() => guard(() => comments.resolve(t.id, !t.resolved))}>
              {t.resolved ? <I.ArrowCounterClockwise /> : <I.Check />}
            </button>
            {(t.mine ?? true) && <button type="button" className="ld-tb" aria-label="Delete thread" title="Delete thread" onClick={remove}><I.Trash /></button>}
          </span>
        )}
      </div>
      {t.replies.map((r) => (
        <div key={r.id} className="ld-msg ld-msg-reply">
          <Avatar name={r.by} size={22} />
          <div className="ld-msg-body">
            <div className="ld-who">{r.by}<span className="ld-when">{when(r.at)}</span></div>
            <p>{r.body}</p>
          </div>
        </div>
      ))}
      {comments.canComment && !t.resolved && (active || t.replies.length === 0) && (
        <form
          className="ld-reply"
          onClick={(e) => e.stopPropagation()}
          onSubmit={(e) => {
            e.preventDefault();
            const v = reply.trim();
            if (!v) return;
            guard(async () => { await comments.reply(t.id, v); setReply(""); });
          }}
        >
          <input className="ld-input" value={reply} onChange={(e) => setReply(e.target.value)} placeholder="Reply" aria-label="Reply" />
          {reply.trim() && <button type="submit" className="ld-send" aria-label="Send reply"><I.PaperPlaneRight /></button>}
        </form>
      )}
    </div>
  );
}

/** Over a selection: Ask about this part, Comment, and quick formatting. */
function SelectionMenu({ editor, comments, ask, askOpen, setAskOpen, onComment }: {
  editor: Editor; comments: DocComments | null; ask: DocAsk; askOpen: boolean; setAskOpen: (v: boolean) => void;
  onComment: (c: { id: string; body: string; quote: string }) => Promise<void>;
}) {
  const [what, setWhat] = useState<null | "comment" | "link">(null);
  const [text, setText] = useState("");
  const [busy, setBusy] = useState<string | null>(null);
  const held = useRef(false);
  held.current = busy !== null || what !== null || askOpen;
  const canComment = !!comments?.canComment;
  const shouldShow = useCallback(({ editor: e, state }: { editor: Editor; state: Editor["state"] }) => held.current || ((e.isEditable || canComment) && !state.selection.empty), [canComment]);
  const close = () => { setWhat(null); setAskOpen(false); setText(""); };
  const submit = async () => {
    const v = text.trim();
    if (!v) return;
    if (askOpen && "run" in ask) {
      setBusy("Asking");
      try {
        await ask.run(v);
        close();
      } finally {
        setBusy(null);
      }
    } else if (what === "comment") {
      const { from, to } = editor.state.selection;
      const id = newId("c");
      const quote = editor.state.doc.textBetween(from, to, " ");
      // a reader who may comment but not edit leaves the text as it is (the quote anchors it)
      if (editor.isEditable) editor.view.dispatch(editor.state.tr.addMark(from, to, editor.schema.marks.comment.create({ id })).setMeta(suggestChangesKey, { skip: true }));
      close();
      await onComment({ id, body: v, quote });
    } else if (what === "link") {
      editor.chain().focus().extendMarkRange("link").setLink({ href: /^(https?:|mailto:|tel:|\/|#)/i.test(v) ? v : `https://${v}` }).run();
      close();
    }
  };
  const form = askOpen || what !== null;
  return (
    <BubbleMenu editor={editor} shouldShow={shouldShow} options={BUBBLE_OPTIONS}>
      <div className="ld-bubble" data-testid="living-doc-bubble">
        {busy ? (
          <div className="ld-bubble-row"><span className="ld-asking" role="status"><span className="ld-spin animate-spin" /> Ask is writing this part</span></div>
        ) : form ? (
          <form className="ld-bubble-row" onSubmit={(e) => { e.preventDefault(); void submit(); }}>
            <input
              className="ld-input"
              autoFocus
              value={text}
              onChange={(e) => setText(e.target.value)}
              placeholder={askOpen ? (editor.state.selection.empty ? "Ask to write something here" : "Ask to rewrite or extend this part") : what === "link" ? "Paste or type a link" : "Add a comment"}
              aria-label={askOpen ? "What should Ask do with this part" : what === "link" ? "Link address" : "Comment"}
              onKeyDown={(e) => { if (e.key === "Escape") close(); }}
            />
            <button type="submit" className="ld-send" aria-label={askOpen ? "Ask" : what === "link" ? "Apply link" : "Comment"} disabled={!text.trim()}><I.PaperPlaneRight /></button>
          </form>
        ) : (
          <div className="ld-bubble-row">
            {"run" in ask && <button type="button" className="ld-tb ld-tb-text" onClick={() => { setAskOpen(true); setText(""); }} data-testid="living-doc-ask"><I.ChatCircleText /> Ask</button>}
            {comments?.canComment && <button type="button" className="ld-tb ld-tb-text" onClick={() => { setWhat("comment"); setText(""); }} data-testid="living-doc-comment"><I.ChatText /> Comment</button>}
            <span className="ld-bubble-sep" />
            <button type="button" className="ld-tb" aria-pressed={editor.isActive("bold")} aria-label="Bold" onClick={() => editor.chain().focus().toggleBold().run()}><I.TextB /></button>
            <button type="button" className="ld-tb" aria-pressed={editor.isActive("italic")} aria-label="Italic" onClick={() => editor.chain().focus().toggleItalic().run()}><I.TextItalic /></button>
            <button type="button" className="ld-tb" aria-pressed={editor.isActive("underline")} aria-label="Underline" onClick={() => editor.chain().focus().toggleUnderline().run()}><I.TextUnderline /></button>
            <button type="button" className="ld-tb" aria-pressed={editor.isActive("strike")} aria-label="Strikethrough" onClick={() => editor.chain().focus().toggleStrike().run()}><I.TextStrikethrough /></button>
            <button type="button" className="ld-tb" aria-pressed={editor.isActive("link")} aria-label="Link" onClick={() => { setWhat("link"); setText(String(editor.getAttributes("link").href ?? "")); }}><I.LinkSimple /></button>
            <button type="button" className="ld-tb" aria-pressed={editor.isActive("highlight")} aria-label="Highlight" onClick={() => editor.chain().focus().toggleHighlight().run()}><I.HighlighterCircle /></button>
          </div>
        )}
      </div>
    </BubbleMenu>
  );
}
const BUBBLE_OPTIONS = { placement: "top", offset: 10 } as const;

export type DocFrameProps = {
  editor: Editor;
  /** The document's name in the app's top bar (a file's name; never put on the page). */
  name: string;
  status?: { text: string; tone?: "error"; retry?: () => void };
  mode: DocMode;
  modes: DocMode[];
  onMode: (m: DocMode) => void;
  /** A line under the modes (a mode this document does not offer, and why). */
  modeNote?: string;
  comments: DocComments | null;
  presence?: DocPerson[];
  onShare?: () => void;
  shareLabel?: string;
  more: MenuItem[];
  ask: DocAsk;
  /** A panel of the frame's own (version history): shown at the right instead of comments. */
  panel?: { key: string; node: ReactNode; onClose: () => void } | null;
  notices?: ReactNode;
  full: boolean;
  onFull?: (v: boolean) => void;
  /** "page": the editor is the whole page (a shared document's own page), not a card in a chat. */
  layout?: "card" | "page";
  onClose?: () => void;
  testId?: string;
};

export function DocFrame(p: DocFrameProps) {
  const { editor } = p;
  const [showComments, setShowComments] = useState(() => (p.comments?.threads ?? []).some((t) => !t.resolved));
  const [active, setActive] = useState<string | null>(null);
  const [atSuggestion, setAtSuggestion] = useState<string | number | null>(null);
  const [askOpen, setAskOpen] = useState(false);
  const [, setTick] = useState(0);
  const scroller = useRef<HTMLDivElement>(null);
  const fileRef = useRef<HTMLInputElement>(null);
  const readOnly = p.mode === "view";

  useEffect(() => {
    const tick = () => setTick((t) => t + 1);
    const sel = () => {
      const at = marksAt(editor);
      setAtSuggestion(at.suggestion);
      if (at.comments.length) {
        setActive(at.comments[0]);
        setShowComments(true);
      }
      tick();
    };
    editor.on("transaction", tick);
    editor.on("selectionUpdate", sel);
    return () => { editor.off("transaction", tick); editor.off("selectionUpdate", sel); };
  }, [editor]);

  useEffect(() => {
    if (!p.full) return;
    const esc = (e: KeyboardEvent) => { if (e.key === "Escape" && !document.querySelector(".ld-menu")) p.onFull?.(false); };
    window.addEventListener("keydown", esc);
    return () => window.removeEventListener("keydown", esc);
  }, [p]);

  // resolved and active comments marked on the text itself (data attributes, never an inline
  // <style>: the app's content policy refuses those), again after every change of the text
  const resolvedIds = (p.comments?.threads ?? []).filter((t) => t.resolved).map((t) => t.id).join(" ");
  useEffect(() => {
    const paint = () => {
      const done = new Set(resolvedIds.split(" ").filter(Boolean));
      editor.view.dom.querySelectorAll<HTMLElement>(".ld-comment[data-comment-id]").forEach((el) => {
        const id = el.getAttribute("data-comment-id") ?? "";
        el.dataset.resolved = String(done.has(id));
        el.dataset.active = String(id === active);
      });
    };
    paint();
    editor.on("transaction", paint);
    return () => { editor.off("transaction", paint); };
  }, [editor, resolvedIds, active]);
  const sugs = suggestionCount(editor);
  const threads = p.comments?.threads ?? [];
  const openCount = threads.filter((t) => !t.resolved).length;
  const side = p.panel ? p.panel.node : showComments && p.comments ? <CommentsSide editor={editor} comments={p.comments} active={active} setActive={setActive} onClose={() => setShowComments(false)} /> : null;

  return (
    <section className={p.full ? "ld ld-full" : p.layout === "page" ? "ld ld-pagefill" : "ld"} data-testid={p.testId ?? "living-doc"} aria-label={`Document: ${p.name}`}>
      <header className="ld-head">
        <span className="ld-head-left">
          <I.FileText className="ld-head-ic" />
          <span className="ld-name" title={p.name}>{p.name}</span>
          <span className="ld-status" data-state={p.status?.tone ?? "ok"} role="status" data-testid="living-doc-status">
            {p.status?.text}
            {p.status?.retry && <button type="button" className="ld-link" onClick={p.status.retry}>Try again</button>}
          </span>
        </span>
        <span className="ld-head-right">
          {(p.presence ?? []).length > 0 && (
            <span className="ld-presence" aria-label="Here now" data-testid="living-doc-presence">
              {(p.presence ?? []).slice(0, 5).map((u, i) => <Avatar key={`${u.name}-${i}`} name={u.name} color={u.color} />)}
              {(p.presence ?? []).length > 5 && <span className="ld-avatar ld-avatar-more">+{(p.presence ?? []).length - 5}</span>}
            </span>
          )}
          {p.modes.length > 1 ? (
            <Pop label="Mode" button={<>{p.mode === "suggest" ? <I.Eye /> : p.mode === "view" ? <I.Eye /> : <I.PencilSimple />}<span>{MODE_WORDS[p.mode].label}</span><I.CaretDown className="ld-caret" /></>} align="right" testId="living-doc-mode">
              {(close) => [...p.modes.map((m) => (
                <button key={m} type="button" role="menuitemradio" aria-checked={p.mode === m} className="ld-item ld-item-tall" onClick={() => { p.onMode(m); close(); }}>
                  <span className="ld-item-ic">{m === "edit" ? <I.PencilSimple /> : <I.Eye />}</span>
                  <span className="ld-item-label">{MODE_WORDS[m].label}<small>{MODE_WORDS[m].help}</small></span>
                  {p.mode === m && <I.Check className="ld-item-check" />}
                </button>
              )), p.modeNote ? <p key="note" className="ld-menu-note" data-testid="living-doc-mode-note">{p.modeNote}</p> : null]}
            </Pop>
          ) : (
            <span className="ld-mode-only">{MODE_WORDS[p.mode].label}</span>
          )}
          {p.comments && (
            <>
              <span className="ld-vsep" />
              <button type="button" className="ld-tb ld-tb-text" aria-pressed={!p.panel && showComments} onClick={() => { p.panel?.onClose(); setShowComments((s) => !(s && !p.panel)); }} aria-label="Comments" title="Comments" data-testid="living-doc-comments-toggle">
                <I.ChatCircle />{openCount > 0 && <span className="ld-count">{openCount}</span>}
              </button>
            </>
          )}
          {p.onShare && (
            <button type="button" className="ld-tb ld-tb-text ld-share" onClick={p.onShare} data-testid="living-doc-share"><I.LinkSimple /> {p.shareLabel ?? "Share"}</button>
          )}
          {p.onFull && (
            <button type="button" className="ld-tb" onClick={() => p.onFull?.(!p.full)} aria-label={p.full ? "Leave full screen" : "Full screen"} title={p.full ? "Leave full screen" : "Full screen"}>{p.full ? <I.ArrowsIn /> : <I.ArrowsOut />}</button>
          )}
          {p.onClose && <button type="button" className="ld-tb" onClick={p.onClose} aria-label="Close document" title="Close"><I.X /></button>}
        </span>
      </header>
      <div className="ld-body">
        <div className="ld-scroll" ref={scroller}>
          <OutlineRail editor={editor} scroller={scroller} />
          <article className="ld-doc">
            {p.notices}
            {sugs > 0 && (
              <div className="ld-sugbar" data-testid="living-doc-suggestions">
                <span>{sugs === 1 ? "1 suggestion" : `${sugs} suggestions`}</span>
                {atSuggestion !== null && !readOnly && (
                  <>
                    <button type="button" className="ld-link" onClick={() => applySuggestion(atSuggestion)(editor.state, editor.view.dispatch)}>Accept this</button>
                    <button type="button" className="ld-link" onClick={() => revertSuggestion(atSuggestion)(editor.state, editor.view.dispatch)}>Reject this</button>
                  </>
                )}
                {!readOnly && (
                  <>
                    <button type="button" className="ld-link" onClick={() => applySuggestions(editor.state, editor.view.dispatch)}>Accept all</button>
                    <button type="button" className="ld-link" onClick={() => revertSuggestions(editor.state, editor.view.dispatch)}>Reject all</button>
                  </>
                )}
              </div>
            )}
            <SelectionMenu
              editor={editor}
              comments={p.comments}
              ask={p.ask}
              askOpen={askOpen}
              setAskOpen={setAskOpen}
              onComment={async (c) => {
                setShowComments(true);
                setActive(c.id);
                await p.comments?.add(c);
              }}
            />
            <EditorContent editor={editor} />
          </article>
          <div className="ld-float-wrap">
            <FloatingToolbar
              editor={editor}
              more={p.more}
              ask={p.ask}
              readOnly={readOnly}
              onPicture={() => fileRef.current?.click()}
              onAsk={() => {
                editor.commands.focus();
                setAskOpen(true);
              }}
            />
          </div>
        </div>
        {side}
      </div>
      <input
        ref={fileRef}
        type="file"
        accept="image/png,image/jpeg,image/gif,image/webp"
        hidden
        aria-label="Picture to insert"
        onChange={(e) => {
          const f = e.target.files?.[0];
          e.target.value = "";
          if (!f) return;
          const r = new FileReader();
          r.onload = () => { if (typeof r.result === "string") editor.chain().focus().setImage({ src: r.result, alt: f.name }).run(); };
          r.readAsDataURL(f);
        }}
      />
    </section>
  );
}
