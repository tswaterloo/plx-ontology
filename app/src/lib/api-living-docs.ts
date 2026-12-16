// Living documents (/api/ask-docs, operator_api/living_docs.py): what Ask writes or opens,
// edited in the chat. The content is ProseMirror JSON in the editor's own schema.
import { apiJson, fetchApiFile } from "./api-core";
import { ApiError } from "./errors";

export interface PMMark {
  type: string;
  attrs?: Record<string, unknown>;
}

export interface PMNode {
  type: string;
  attrs?: Record<string, unknown>;
  content?: PMNode[];
  marks?: PMMark[];
  text?: string;
}

export interface DocReply {
  id: string;
  body: string;
  by: string;
  at: string;
}

export interface DocComment {
  id: string;
  body: string;
  quote: string;
  by: string;
  at: string;
  resolved: boolean;
  resolved_by?: string | null;
  replies: DocReply[];
  imported?: boolean;
}

export interface DocVersion {
  n: number;
  rev: number;
  at: string;
  by: string;
  label: string;
}

export interface DocImportNote {
  kind: string;
  count: number;
  what: string;
}

export interface DocFile {
  file_id: string;
  name: string;
  rev: number;
  at: string;
  size: number;
  download_url: string;
  replaces?: string | null;
}

export interface LivingDocData {
  id: string;
  title: string;
  rev: number;
  content: PMNode;
  mode: "edit" | "suggest";
  origin: { kind: "answer" | "file" | "source"; answer_id?: string; file_id?: string; conversation_id?: string | null; source?: string; name?: string };
  created_at: string;
  updated_at: string;
  comments: DocComment[];
  import_notes: DocImportNote[];
  file: DocFile | null;
  role: string | null;
  versions: DocVersion[];
}

export type DocOrigin =
  | { markdown: string; answer_id: string; conversation_id?: string | null; title?: string }
  | { file_id: string; conversation_id?: string | null }
  | { source: string };

const base = (id: string) => `/api/ask-docs/${encodeURIComponent(id)}`;

/** Open (or reopen, with every edit since) the document of an answer, a made file or an original. */
export function openDoc(origin: DocOrigin, signal?: AbortSignal): Promise<LivingDocData> {
  return apiJson<LivingDocData>("/api/ask-docs", { method: "POST", json: origin, signal });
}

export function getDoc(id: string, signal?: AbortSignal): Promise<LivingDocData> {
  return apiJson<LivingDocData>(base(id), { signal });
}

export type SaveResult = { ok: true; doc: LivingDocData } | { ok: false; changed: true };

/** Save from revision `rev`; a document changed since (another window) is not written over. */
export async function saveDoc(id: string, body: { rev: number; content: PMNode; title?: string; label?: string; mode?: "edit" | "suggest" }): Promise<SaveResult> {
  try {
    return { ok: true, doc: await apiJson<LivingDocData>(base(id), { method: "PUT", json: body }) };
  } catch (e) {
    if (e instanceof ApiError && e.status === 409) return { ok: false, changed: true };
    throw e;
  }
}

export function getVersion(id: string, n: number): Promise<DocVersion & { title: string; content: PMNode }> {
  return apiJson(`${base(id)}/versions/${n}`);
}

export function restoreVersion(id: string, n: number, rev: number): Promise<LivingDocData> {
  return apiJson(`${base(id)}/versions/${n}/restore`, { method: "POST", json: { rev } });
}

export function addComment(id: string, c: { id: string; body: string; quote: string }): Promise<LivingDocData> {
  return apiJson(`${base(id)}/comments`, { method: "POST", json: c });
}

export function replyComment(id: string, cid: string, body: string): Promise<LivingDocData> {
  return apiJson(`${base(id)}/comments/${encodeURIComponent(cid)}/replies`, { method: "POST", json: { body } });
}

export function resolveComment(id: string, cid: string, resolved: boolean): Promise<LivingDocData> {
  return apiJson(`${base(id)}/comments/${encodeURIComponent(cid)}`, { method: "PATCH", json: { resolved } });
}

export function deleteComment(id: string, cid: string): Promise<LivingDocData> {
  return apiJson(`${base(id)}/comments/${encodeURIComponent(cid)}`, { method: "DELETE" });
}

/** Save the document as a Word file among the person's Ask files (a made file: saved back). */
export function saveAsFile(id: string): Promise<LivingDocData> {
  return apiJson(`${base(id)}/file`, { method: "POST" });
}

/** Markdown (an Ask answer) as document content, converted by the server's one converter. */
export async function markdownToContent(markdown: string): Promise<PMNode> {
  return (await apiJson<{ content: PMNode }>("/api/ask-docs/markdown", { method: "POST", json: { markdown } })).content;
}

/** Document content as Markdown (what Ask reads), by the same server converter. */
export async function contentToMarkdown(content: PMNode): Promise<string> {
  return (await apiJson<{ markdown: string }>("/api/ask-docs/as-markdown", { method: "POST", json: { content } })).markdown;
}

/** Download the document as a Word file, PDF or Markdown (the file's own name). */
export async function downloadDoc(id: string, fmt: "docx" | "pdf" | "md", fallbackName: string): Promise<void> {
  const res = await fetchApiFile(`${base(id)}/export.${fmt}`);
  const blob = await res.blob();
  const cd = res.headers.get("Content-Disposition") ?? "";
  const star = /filename\*=UTF-8''([^;]+)/i.exec(cd);
  const name = star ? decodeURIComponent(star[1]) : `${fallbackName}.${fmt}`;
  const url = URL.createObjectURL(blob);
  const a = document.createElement("a");
  a.href = url;
  a.download = name;
  document.body.appendChild(a);
  a.click();
  a.remove();
  setTimeout(() => URL.revokeObjectURL(url), 10_000);
}
