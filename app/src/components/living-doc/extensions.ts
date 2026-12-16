// The living document's schema beyond TipTap's own nodes: comment marks, the suggestion marks
// of @handlewithcare/prosemirror-suggest-changes (insertion, deletion, modification) and the
// suggest-mode transform, wired into TipTap's dispatch. The node and mark names are the ones
// operating/living_doc.py validates and converts.
import { Extension, Mark, Node, mergeAttributes } from "@tiptap/react";
import {
  deletion,
  insertion,
  isSuggestChangesEnabled,
  modification,
  suggestChanges,
  suggestChangesKey,
  transformToSuggestionTransaction,
} from "@handlewithcare/prosemirror-suggest-changes";
import type { MarkSpec } from "@tiptap/pm/model";

/** The top node (TipTap's Document), whose blocks can carry a suggestion mark (an inserted or
 * deleted paragraph, list, table ...). */
export const SuggestDocument = Node.create({
  name: "doc",
  topNode: true,
  content: "block+",
  marks: "insertion modification deletion",
});

function suggestionMark(name: "insertion" | "deletion" | "modification", spec: MarkSpec) {
  return Mark.create({
    name,
    inclusive: false,
    excludes: String(spec.excludes ?? ""),
    addAttributes() {
      const attrs: Record<string, { default: unknown }> = { id: { default: null } };
      if (name === "modification") {
        for (const k of ["type", "attrName", "previousValue", "newValue"]) attrs[k] = { default: null };
      }
      return attrs;
    },
    parseHTML() {
      return (spec.parseDOM ?? []).map((rule) => ({ ...rule })) as never;
    },
    renderHTML({ mark }) {
      const out = spec.toDOM?.(mark as never, true);
      return (out ?? ["span", 0]) as never;
    },
  });
}

export const Insertion = suggestionMark("insertion", insertion);
export const Deletion = suggestionMark("deletion", deletion);
export const Modification = suggestionMark("modification", modification);

/** Suggest mode: with it on, every edit is kept as a suggestion (the library's own transform,
 * under the same conditions as its `withSuggestChanges`: never on undo/redo or a remote change). */
export const SuggestChanges = Extension.create({
  name: "suggestChanges",
  addProseMirrorPlugins() {
    return [suggestChanges()];
  },
  dispatchTransaction({ transaction, next }) {
    const state = this.editor.state;
    const ySync = (transaction.getMeta("y-sync$") ?? {}) as { isUndoRedoOperation?: boolean; isChangeOrigin?: boolean };
    const skip = "skip" in ((transaction.getMeta(suggestChangesKey) ?? {}) as object);
    const transform =
      transaction.docChanged &&
      isSuggestChangesEnabled(state) &&
      !transaction.getMeta("history$") &&
      !transaction.getMeta("collab$") &&
      !ySync.isUndoRedoOperation &&
      !ySync.isChangeOrigin &&
      !skip;
    next(transform ? transformToSuggestionTransaction(transaction, state) : transaction);
  },
});

/** A comment on a span: its id names the thread the server keeps. Comments may overlap. */
export const CommentMark = Mark.create({
  name: "comment",
  inclusive: false,
  excludes: "",
  addAttributes() {
    return { id: { default: null, parseHTML: (el: HTMLElement) => el.getAttribute("data-comment-id"), renderHTML: (a: { id?: string | null }) => ({ "data-comment-id": a.id }) } };
  },
  parseHTML() {
    return [{ tag: "span[data-comment-id]" }];
  },
  renderHTML({ HTMLAttributes }) {
    return ["span", mergeAttributes(HTMLAttributes, { class: "ld-comment" }), 0];
  },
});
