// Which of an answer's files open as a living document: a Word file Ask made for the reader
// (its kind, as the server states it, is docx and it is served from the reader's own files).
export function wordFileId(doc: { kind?: string | null; download_url?: string | null }): string | null {
  if ((doc.kind ?? "").toLowerCase() !== "docx") return null;
  const m = /^\/api\/instruct\/files\/(f_[0-9a-f]{24})(?:$|[?#])/.exec(doc.download_url ?? "");
  return m ? m[1] : null;
}
