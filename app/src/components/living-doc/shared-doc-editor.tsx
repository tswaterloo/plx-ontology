"use client";

// The editor of a shared document (registered for "doc"): the
// same editor as a chat's document (doc-frame.tsx) over the item's Yjs document, with each
// person's caret and name, the people here now, comments on the item (lib/shared/api, a
// comment's anchor holds the id of its mark in the document), the item's versions, and
// figures as references the server decides per viewer. Ask is not offered on a shared
// document: its answer would put data in the shared text that each reader's access decides.
import { useEffect, useMemo, useState } from "react";
import { Node, NodeViewWrapper, ReactNodeViewRenderer, mergeAttributes, useEditor, type NodeViewProps } from "@tiptap/react";
import Collaboration from "@tiptap/extension-collaboration";
import CollaborationCaret from "@tiptap/extension-collaboration-caret";
import { disableSuggestChanges, enableSuggestChanges } from "@handlewithcare/prosemirror-suggest-changes";
import { plainError } from "@/lib/errors";
import { getAutopilotColleagues } from "@/lib/api";
import { addComment, deleteComment, editComment, getComments, type SharedComment } from "@/lib/shared/api";
import { SharedFigure } from "@/components/shared/shared-figure";
import type { SharedEditorProps } from "@/components/shared/registry";
import { VersionsPanel } from "@/components/shared/versions-panel";
import { DocFrame, type DocComments, type DocMode, type DocPerson, type DocThread, type MenuItem } from "./doc-frame";
import { docExtensions } from "./living-doc";
import * as I from "./icons";

function FigureView({ node }: NodeViewProps) {
  return (
    <NodeViewWrapper data-figure={node.attrs.figure} contentEditable={false} className="ld-figure">
      <SharedFigure item={String(node.attrs.item)} figure={String(node.attrs.figure)} />
    </NodeViewWrapper>
  );
}

/** A figure: only its item and id live in the shared document; its values never do (each
 * reader's access decides them, components/shared/shared-figure). */
export const PlxFigure = Node.create({
  name: "plxFigure",
  group: "block",
  atom: true,
  draggable: true,
  addAttributes() {
    return { item: { default: "" }, figure: { default: "" } };
  },
  parseHTML() {
    return [{ tag: "plx-figure" }];
  },
  renderHTML({ HTMLAttributes }) {
    return ["plx-figure", mergeAttributes(HTMLAttributes)];
  },
  addNodeView() {
    return ReactNodeViewRenderer(FigureView);
  },
});

function caret(user: Record<string, string>): HTMLElement {
  const el = document.createElement("span");
  el.className = "ld-caret-mark";
  el.style.borderColor = user.color;
  const label = document.createElement("span");
  label.className = "ld-caret-name";
  label.style.backgroundColor = user.color;
  label.textContent = user.name;
  el.appendChild(label);
  return el;
}

function anchorMark(anchor?: string | null): { mark?: string; quote?: string } {
  if (!anchor) return {};
  try {
    const a = JSON.parse(anchor) as { mark?: string; quote?: string };
    return { mark: typeof a.mark === "string" ? a.mark : undefined, quote: typeof a.quote === "string" ? a.quote : undefined };
  } catch {
    return { quote: anchor };
  }
}

/** The item's comments as threads: a top comment and its replies; a thread's id is its mark's
 * id in the document (the comment's own id when it has no mark). */
function threadsOf(list: SharedComment[]): { threads: DocThread[]; serverId: Map<string, string> } {
  const serverId = new Map<string, string>();
  const tops = list.filter((c) => !c.parent_id);
  const threads = tops.map((c) => {
    const a = anchorMark(c.anchor);
    const id = a.mark ?? c.id;
    serverId.set(id, c.id);
    return {
      id, body: c.body, quote: a.quote ?? "", by: c.author_name, at: c.created_at, resolved: !!c.resolved_at, mine: c.mine,
      replies: list.filter((r) => r.parent_id === c.id).map((r) => ({ id: r.id, body: r.body, by: r.author_name, at: r.created_at })),
    };
  });
  return { threads, serverId };
}

function usePresence(conn: SharedEditorProps["conn"]): DocPerson[] {
  const [people, setPeople] = useState<DocPerson[]>([]);
  useEffect(() => {
    const read = () => setPeople(
      Array.from(conn.awareness.getStates().entries())
        .filter(([id]) => id !== conn.doc.clientID)
        .map(([, s]) => s.user as DocPerson)
        .filter((u) => u?.name),
    );
    read();
    conn.awareness.on("change", read);
    return () => conn.awareness.off("change", read);
  }, [conn]);
  return people;
}

export function SharedDocEditor({ conn, item, readOnly, onComment, onShare }: SharedEditorProps) {
  const user = (conn.awareness.getLocalState()?.user as DocPerson | undefined) ?? { name: "", color: "#888" };
  const [mode, setMode] = useState<DocMode>(readOnly ? "view" : "edit");
  const [full, setFull] = useState(false);
  const [versions, setVersions] = useState(false);
  const [list, setList] = useState<SharedComment[]>([]);
  const [error, setError] = useState<string | null>(null);
  const [people, setPeople] = useState<{ key: string; name: string }[]>([]);
  const presence = usePresence(conn);
  const editor = useEditor({
    immediatelyRender: false,
    injectCSS: false,   // the CSP refuses TipTap's inline <style>; its rules are in living-doc.css
    editable: !readOnly,
    shouldRerenderOnTransaction: false,
    extensions: [
      ...docExtensions({ history: false, placeholder: readOnly ? "" : "Write here" }),
      PlxFigure,
      Collaboration.configure({ document: conn.doc, field: "default" }),
      CollaborationCaret.configure({ provider: conn.provider, user, render: caret }),
    ],
    editorProps: { attributes: { "aria-label": "Document text", "data-testid": "shared-doc-editor" } },
  }, [conn]);

  useEffect(() => { editor?.setEditable(!readOnly && mode !== "view"); }, [editor, readOnly, mode]);
  useEffect(() => {
    if (!editor) return;
    const onInsert = (e: Event) => {
      const { figure } = (e as CustomEvent<{ figure: string }>).detail;
      editor.chain().focus().insertContentAt(editor.state.selection.to, { type: "plxFigure", attrs: { item: item.id, figure } }).run();
    };
    window.addEventListener("plx-shared-insert-figure", onInsert);
    return () => window.removeEventListener("plx-shared-insert-figure", onInsert);
  }, [editor, item.id]);
  useEffect(() => {
    let gone = false;
    const load = () => getComments(item.id).then((c) => { if (!gone) setList(c.comments); }, (e) => { if (!gone) setError(plainError(e)); });
    load();
    const t = setInterval(load, 5000);
    return () => { gone = true; clearInterval(t); };
  }, [item.id]);

  const canComment = !!onComment || !readOnly;
  // the colleagues a comment can @-mention (the comments panel's list): each one named as
  // "@Their Name" in a comment gets the item's notice when they can open it
  useEffect(() => {
    if (canComment) getAutopilotColleagues().then((p) => setPeople(p.people ?? []), () => setPeople([]));
  }, [canComment]);
  const { threads, serverId } = useMemo(() => threadsOf(list), [list]);
  if (!editor) return null;
  const mentioned = (body: string) => people.filter((p) => p.name && body.includes(`@${p.name}`)).map((p) => p.key);
  const sid = (id: string) => serverId.get(id) ?? id;
  const comments: DocComments = {
    canComment,
    threads,
    add: async (c) => setList((await addComment(item.id, { body: c.body, mentions: mentioned(c.body), anchor: JSON.stringify({ mark: c.id, quote: c.quote }) })).comments),
    reply: async (id, body) => setList((await addComment(item.id, { body, mentions: mentioned(body), parent_id: sid(id) })).comments),
    resolve: async (id, v) => setList((await editComment(item.id, sid(id), { resolved: v })).comments),
    remove: async (id) => { await deleteComment(item.id, sid(id)); setList((await getComments(item.id)).comments); },
  };
  const more: MenuItem[] = [
    { label: "Version history", icon: <I.ClockCounterClockwise />, onSelect: () => setVersions(true) },
  ];
  const status = conn.status === "synced" ? (readOnly ? "View only" : "All changes saved") : conn.status === "offline" ? "Reconnecting…" : conn.status === "connecting" ? "Connecting…" : conn.reason ?? "";
  return (
    <DocFrame
      editor={editor}
      name={item.title}
      status={{ text: error ? `${status} · ${error}` : status, tone: conn.status === "offline" || error ? "error" : undefined }}
      mode={mode}
      // Suggesting is not offered on a shared document yet: over the live Yjs binding the
      // suggestion transform put typed characters out of order (two-person walk 12-14)
      modes={readOnly ? ["view"] : ["edit", "view"]}
      modeNote={readOnly ? undefined : "Suggesting isn't available in shared documents yet: edits here change the text for everyone."}
      onMode={(m) => {
        if (m === "suggest") enableSuggestChanges(editor.state, editor.view.dispatch);
        else disableSuggestChanges(editor.state, editor.view.dispatch);
        setMode(m);
      }}
      comments={comments}
      presence={presence}
      onShare={onShare}
      shareLabel={item.role === "owner" ? "Share" : "Shared"}
      more={more}
      ask={{ unavailable: "Ask writes into a document only in your own chat: in a shared document its answer would show data each reader may not see. Insert a figure instead." }}
      full={full}
      onFull={setFull}
      layout="page"
      testId="shared-doc"
      panel={versions ? { key: "versions", onClose: () => setVersions(false), node: (
        <aside className="ld-side" aria-label="Version history">
          <div className="ld-side-head"><strong>Version history</strong><button type="button" className="ld-tb" aria-label="Close history" onClick={() => setVersions(false)}><I.X /></button></div>
          <VersionsPanel itemId={item.id} kind="doc" conn={conn} canEdit={!readOnly} />
        </aside>
      ) } : null}
    />
  );
}

// registered for "doc" (full page) in components/shared/editors.ts
