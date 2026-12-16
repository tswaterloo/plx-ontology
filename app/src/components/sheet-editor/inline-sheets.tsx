import type { Answer } from "@/lib/types";

const FILE = /\/api\/instruct\/files\/(f_[0-9a-f]{24})(?:[/?#]|$)/;
const EDITABLE = /\.(xlsx|xlsm)$/i;

/** The workbooks among an answer's made files that the editor opens (the side panel's Edit). */
export function editableSheets(documents: NonNullable<Answer["documents"]>): { handle: string; name: string }[] {
  const out: { handle: string; name: string }[] = [];
  for (const d of documents) {
    const id = FILE.exec(d.download_url ?? "")?.[1];
    const kind = (d.kind || "").toLowerCase();
    if (id && (kind === "xlsx" || kind === "xlsm" || EDITABLE.test(d.name))) out.push({ handle: `file:${id}`, name: d.name });
  }
  return out;
}
