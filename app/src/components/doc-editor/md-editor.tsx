"use client";

// A Markdown file edited formatted (operating/md_edit.py): headings, lists, task lists, quotes,
// code, tables, links, bold, italic, strikethrough and highlight as they read, the same node and
// mark names the server's one converter (operating/living_doc.py) reads and writes. Markdown's
// own typing shortcuts work ("# " a heading, "- " a list, "**bold**", "`code`"). Each top-level
// block carries the id it was opened with, so a save rewrites only the blocks that changed; a
// block the converter would not write back as it reads is its own Markdown text (`mdRaw`),
// edited as text and saved as typed.
import { useEffect, useImperativeHandle, useRef, type Ref } from "react";
import { EditorContent, Extension, Node as TNode, useEditor, type Editor } from "@tiptap/react";
import StarterKit from "@tiptap/starter-kit";
import { TaskItem, TaskList } from "@tiptap/extension-list";
import { Table, TableCell, TableHeader, TableRow } from "@tiptap/extension-table";
import Highlight from "@tiptap/extension-highlight";
import { Placeholder } from "@tiptap/extensions";
import { MD_BLOCKS, toMarkdownDoc, toMdEdit, type MdBlock, type MdEdit } from "./model";

export type MdBlockKind = "paragraph" | "h1" | "h2" | "h3";
export type MdMark = "bold" | "italic" | "strike" | "code" | "highlight";
export type MdList = "bulletList" | "orderedList" | "taskList" | "blockquote" | "codeBlock";
export interface MdHandle {
  edit(): MdEdit;
  undo(): void;
  redo(): void;
  toggle(mark: MdMark): void;
  block(kind: MdBlockKind): void;
  wrap(kind: MdList): void;
  /** The link at the cursor, or none. */
  link(): string | null;
  setLink(href: string | null): void;
  active(): { block: MdBlockKind | "other"; marks: Record<MdMark, boolean>; lists: Record<MdList, boolean>; undo: boolean; redo: boolean; link: boolean };
  focus(): void;
}

/** A block kept as its own Markdown text (front matter, HTML, a reference link ...), edited as text. */
const MdRaw = TNode.create({
  name: "mdRaw",
  group: "block",
  content: "text*",
  marks: "",
  code: true,
  defining: true,
  addAttributes: () => ({ bid: { default: null, rendered: false }, why: { default: "" } }),
  parseHTML: () => [{ tag: "div.md-raw", preserveWhitespace: "full" }],
  renderHTML: ({ node }) => {
    const dom = document.createElement("div");
    dom.className = "md-raw";
    dom.setAttribute("data-label", `Markdown kept as written${node.attrs.why ? ` (${node.attrs.why})` : ""}`);
    const pre = document.createElement("pre");
    const code = document.createElement("code");
    pre.append(code);
    dom.append(pre);
    return { dom, contentDOM: code };
  },
});

/** Each top-level block's id (the one it was opened with), never drawn; a block split off is new. */
const BlockIds = Extension.create({
  name: "mdBlockIds",
  addGlobalAttributes: () => [{ types: MD_BLOCKS.filter((t) => t !== "mdRaw"), attributes: { bid: { default: null, rendered: false, keepOnSplit: false } } }],
});

/** ``readOnly``: the file shown formatted as it reads, nothing typed into it (the file viewer). */
export function MdEditor({ blocks, onChange, onReady, handleRef, readOnly = false }: { blocks: MdBlock[]; onChange: () => void; onReady: () => void; handleRef: Ref<MdHandle>; readOnly?: boolean }) {
  const changed = useRef(onChange);
  changed.current = onChange;
  const ready = useRef(onReady);
  ready.current = onReady;
  const editor: Editor | null = useEditor({
    immediatelyRender: false,
    // TipTap's own stylesheet is an inline <style> the app's content security policy refuses;
    // the rules it needs are in doc-editor.css
    injectCSS: false,
    extensions: [
      StarterKit.configure({ underline: false, trailingNode: false, link: { openOnClick: false, autolink: true, protocols: ["mailto", "tel"] } }),
      TaskList,
      TaskItem.configure({ nested: true }),
      Table.configure({ resizable: false }),
      TableRow,
      TableHeader,
      TableCell,
      Highlight,
      MdRaw,
      BlockIds,
      Placeholder.configure({ placeholder: "Start writing" }),
    ],
    content: toMarkdownDoc(blocks),
    editable: !readOnly,
    editorProps: {
      attributes: readOnly
        ? { class: "md-content", "data-testid": "md-view-content" }
        : { class: "md-content", spellcheck: "true", "data-testid": "doc-editor-content", role: "textbox", "aria-multiline": "true" },
    },
    onUpdate: () => changed.current(),
    onSelectionUpdate: () => changed.current(),
  });
  useImperativeHandle(handleRef, () => ({
    edit: () => toMdEdit((editor?.getJSON() ?? { type: "doc" }) as Parameters<typeof toMdEdit>[0]),
    undo: () => void editor?.chain().focus().undo().run(),
    redo: () => void editor?.chain().focus().redo().run(),
    toggle: (mark) => {
      if (!editor) return;
      const c = editor.chain().focus();
      if (mark === "bold") c.toggleBold().run();
      else if (mark === "italic") c.toggleItalic().run();
      else if (mark === "strike") c.toggleStrike().run();
      else if (mark === "code") c.toggleCode().run();
      else c.toggleHighlight().run();
    },
    block: (kind) => {
      if (!editor) return;
      const c = editor.chain().focus();
      if (kind === "paragraph") c.setParagraph().run();
      else c.setHeading({ level: Number(kind.slice(1)) as 1 | 2 | 3 }).run();
    },
    wrap: (kind) => {
      if (!editor) return;
      const c = editor.chain().focus();
      if (kind === "bulletList") c.toggleBulletList().run();
      else if (kind === "orderedList") c.toggleOrderedList().run();
      else if (kind === "taskList") c.toggleTaskList().run();
      else if (kind === "blockquote") c.toggleBlockquote().run();
      else c.toggleCodeBlock().run();
    },
    link: () => (editor?.isActive("link") ? ((editor.getAttributes("link").href as string | undefined) ?? null) : null),
    setLink: (href) => {
      if (!editor) return;
      const c = editor.chain().focus().extendMarkRange("link");
      if (href) c.setLink({ href }).run();
      else c.unsetLink().run();
    },
    active: () => {
      const is = (n: string, a?: Record<string, unknown>) => !!editor?.isActive(n, a);
      const block: MdBlockKind | "other" = is("heading", { level: 1 }) ? "h1" : is("heading", { level: 2 }) ? "h2" : is("heading", { level: 3 }) ? "h3" : is("paragraph") ? "paragraph" : "other";
      return {
        block,
        marks: { bold: is("bold"), italic: is("italic"), strike: is("strike"), code: is("code"), highlight: is("highlight") },
        lists: { bulletList: is("bulletList"), orderedList: is("orderedList"), taskList: is("taskList"), blockquote: is("blockquote"), codeBlock: is("codeBlock") },
        undo: !!editor?.can().undo(),
        redo: !!editor?.can().redo(),
        link: is("link"),
      };
    },
    focus: () => void editor?.commands.focus(),
  }), [editor]);
  useEffect(() => {
    if (editor) ready.current();
  }, [editor]);
  useEffect(() => () => editor?.destroy(), [editor]);
  return <EditorContent editor={editor} />;
}
