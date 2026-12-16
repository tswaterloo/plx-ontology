// The Yjs roots of each co-edited kind. Fixed names, so a version can
// be rebuilt and restored without knowing the editor.
import * as Y from "yjs";
import { versionUpdates, type SharedKind } from "./api";

export type RootType = "xml" | "map" | "array" | "text";
export const SHARED_ROOTS: Partial<Record<SharedKind, Record<string, RootType>>> = {
  doc: { default: "xml" },
  // the spreadsheet grid names its own roots here
  sheet: { cells: "map", meta: "map" },
};

function root(doc: Y.Doc, name: string, type: RootType): Y.AbstractType<unknown> {
  switch (type) {
    case "xml":
      return doc.getXmlFragment(name) as unknown as Y.AbstractType<unknown>;
    case "map":
      return doc.getMap(name) as unknown as Y.AbstractType<unknown>;
    case "array":
      return doc.getArray(name) as unknown as Y.AbstractType<unknown>;
    default:
      return doc.getText(name) as unknown as Y.AbstractType<unknown>;
  }
}

/** The item as it was at `seq`, in a new document (nothing is changed). */
export async function versionDoc(itemId: string, seq: number): Promise<Y.Doc> {
  const doc = new Y.Doc();
  for (const u of await versionUpdates(itemId, seq)) Y.applyUpdate(doc, u);
  return doc;
}

const copy = (v: unknown) => (v instanceof Y.AbstractType ? (v as unknown as { clone(): unknown }).clone() : v);

/** Put the item back as it was at `seq`: each root replaced by its old content in one change,
 * which syncs to everyone and is itself a new version (nothing is lost). */
export async function restoreVersion(itemId: string, kind: SharedKind, live: Y.Doc, seq: number): Promise<void> {
  const roots = SHARED_ROOTS[kind];
  if (!roots) throw new Error(`no roots for ${kind}`);
  const old = await versionDoc(itemId, seq);
  live.transact(() => {
    for (const [name, type] of Object.entries(roots)) {
      const from = root(old, name, type);
      const to = root(live, name, type);
      if (from instanceof Y.XmlFragment && to instanceof Y.XmlFragment) {
        to.delete(0, to.length);
        to.insert(0, from.toArray().map((n) => n.clone()) as (Y.XmlElement | Y.XmlText)[]);
      } else if (from instanceof Y.Map && to instanceof Y.Map) {
        for (const k of Array.from(to.keys())) to.delete(k);
        from.forEach((v, k) => to.set(k, copy(v)));
      } else if (from instanceof Y.Array && to instanceof Y.Array) {
        to.delete(0, to.length);
        to.insert(0, from.toArray().map(copy));
      } else if (from instanceof Y.Text && to instanceof Y.Text) {
        to.delete(0, to.length);
        to.applyDelta(from.toDelta());
      }
    }
  }, "restore");
  old.destroy();
}
