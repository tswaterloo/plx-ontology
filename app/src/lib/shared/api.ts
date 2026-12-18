// Shared items (operator_api/shared_routes.py): made by Ask, shared between people, co-edited,
// commented, versioned. The document editor and the spreadsheet grid plug in through this,
// sync.ts, roots.ts and components/shared/registry.tsx.
import { call, decodeCompactWire } from "@/lib/api-core";

export type SharedKind = "doc" | "sheet" | "page" | "file";
export type SharedRole = "view" | "comment" | "edit" | "owner";
export type LinkAccess = "off" | "view" | "comment" | "edit";

export type SharedAccess = { key: string; name: string; email?: string | null; role: SharedRole };
/** A withheld item carries only id, title ("Withheld item"), role, url and `withheld`. */
export type SharedItem = {
  id: string;
  kind?: SharedKind | null;
  title: string;
  owner_name?: string | null;
  role: SharedRole;
  created_at?: string | null;
  updated_at?: string | null;
  link_access?: LinkAccess | null;
  url: string;
  /** The chat it was made in (its owner only), `ask:<conversation id>`. */
  thread?: string | null;
  /** The answer and file it was made from (its owner only). */
  answer_id?: string | null;
  file_id?: string | null;
  /** Why its content is not shown to you, one plain line; null: shown. */
  withheld?: string | null;
  file_name?: string | null;
  file_url?: string | null;
  page_url?: string | null;
  access: SharedAccess[];
  seq: number;
  /** When you last wrote to it (an item shared with you that you edited); null: you only read it. */
  edited_at?: string | null;
};
export type SharedFigure = { status: "shown" | "withheld"; reason?: string | null; figure?: Record<string, unknown> | null };
export type SharedComment = {
  id: string;
  parent_id?: string | null;
  anchor?: string | null;
  author_name: string;
  mine: boolean;
  body: string;
  mentions: string[];
  created_at: string;
  edited_at?: string | null;
  resolved_at?: string | null;
};
export type SharedComments = { comments: SharedComment[]; not_shared: string[] };
export type SharedNotice = {
  id: string;
  item_id: string;
  item_title: string;
  comment_id?: string | null;
  kind: "mention" | "shared" | string;
  actor_name: string;
  snippet: string;
  created_at: string;
  read: boolean;
};
export type SharedVersion = { seq: number; at: string; authors: string[]; label?: string | null; updates: number };

const base = "/api/shared";
const item = (id: string) => `${base}/items/${encodeURIComponent(id)}`;

async function json<T>(path: string, init: Parameters<typeof call>[1] = {}): Promise<T> {
  const res = await call(path, init);
  const body: unknown = await res.json();
  // the API may send a list in its compact form (operator_api/wire_codec.py)
  return (res.headers.get("x-plx-wire") === "1" ? decodeCompactWire<T>(body) : body) as T;
}

function b64(bytes: Uint8Array): string {
  let s = "";
  for (let i = 0; i < bytes.length; i += 0x8000) s += String.fromCharCode(...bytes.subarray(i, i + 0x8000));
  return btoa(s);
}

/** Make a shared item of something Ask made for you (you own it). `seed`: the first Yjs state
 * of a doc or sheet (text and figure references only, never an answer's values). */
export function createSharedItem(body: {
  kind: SharedKind;
  title: string;
  answer_id?: string;
  file_id?: string;
  seed?: Uint8Array;
}): Promise<SharedItem> {
  const { seed, ...rest } = body;
  return json<SharedItem>(`${base}/items`, { method: "POST", json: { ...rest, seed: seed ? b64(seed) : undefined } });
}

export function listSharedItems(scope: "mine" | "shared", signal?: AbortSignal, thread?: string): Promise<{ items: SharedItem[]; total: number }> {
  const q = new URLSearchParams({ scope });
  if (thread) q.set("thread", thread);
  return json(`${base}/items?${q}`, { signal });
}
export const getSharedItem = (id: string, signal?: AbortSignal) => json<SharedItem>(item(id), { signal });
export const patchSharedItem = (id: string, body: { title?: string; link_access?: LinkAccess }) =>
  json<SharedItem>(item(id), { method: "PATCH", json: body });
export const deleteSharedItem = (id: string) => call(item(id), { method: "DELETE" });
export const grantSharedItem = (id: string, person: string, role: Exclude<SharedRole, "owner">) =>
  json<SharedItem>(`${item(id)}/access`, { method: "POST", json: { person, role } });
export const revokeSharedItem = (id: string, personKey: string) =>
  json<SharedItem>(`${item(id)}/access/${encodeURIComponent(personKey)}`, { method: "DELETE" });

/** Put a figure of one of your answers in the item (`part`: "chart:0", "block:1", "table:2",
 * "answer"); then reference `figure_id` from the document. */
export const insertFigure = (id: string, body: { answer_id: string; part: string }) =>
  json<{ figure_id: string }>(`${item(id)}/figures`, { method: "POST", json: body });
export const fetchFigure = (id: string, figure: string, signal?: AbortSignal) =>
  json<SharedFigure>(`${item(id)}/figures/${encodeURIComponent(figure)}`, { signal });

export const getComments = (id: string, signal?: AbortSignal) => json<SharedComments>(`${item(id)}/comments`, { signal });
export const addComment = (id: string, body: { body: string; anchor?: string; parent_id?: string; mentions?: string[] }) =>
  json<SharedComments>(`${item(id)}/comments`, { method: "POST", json: body });
export const editComment = (id: string, cid: string, body: { body?: string; resolved?: boolean }) =>
  json<SharedComments>(`${item(id)}/comments/${encodeURIComponent(cid)}`, { method: "PATCH", json: body });
export const deleteComment = (id: string, cid: string) =>
  json<SharedComments>(`${item(id)}/comments/${encodeURIComponent(cid)}`, { method: "DELETE" });

export const getNotices = (signal?: AbortSignal) => json<{ notices: SharedNotice[]; unread: number }>(`${base}/notifications`, { signal });
export const readNotices = (ids?: string[]) =>
  json<{ notices: SharedNotice[]; unread: number }>(`${base}/notifications/read`, { method: "POST", json: { ids } });

/** A page of versions, newest first; `next`: pass it as `before` for the page after. */
export const getVersions = (id: string, signal?: AbortSignal, before?: number) =>
  json<{ versions: SharedVersion[]; next?: number | null }>(`${item(id)}/versions${before ? `?before=${before}` : ""}`, { signal });
export const nameVersion = (id: string, label: string) =>
  json<{ versions: SharedVersion[] }>(`${item(id)}/versions`, { method: "POST", json: { label } });

/** Every update up to `seq`, as the server framed them (a 4-byte length, then the bytes). */
export async function versionUpdates(id: string, seq: number): Promise<Uint8Array[]> {
  const res = await call(`${item(id)}/versions/${seq}`);
  const buf = new Uint8Array(await res.arrayBuffer());
  const out: Uint8Array[] = [];
  const view = new DataView(buf.buffer, buf.byteOffset, buf.byteLength);
  for (let at = 0; at + 4 <= buf.length; ) {
    const n = view.getUint32(at);
    out.push(buf.subarray(at + 4, at + 4 + n));
    at += 4 + n;
  }
  return out;
}

/** Add one Yjs update without the socket (an editor). */
export const sendUpdate = (id: string, update: Uint8Array) =>
  json<{ seq: number }>(`${item(id)}/updates`, { method: "POST", json: { update: b64(update) } });

/** A file the person made in an Ask chat (shared or not), from GET /api/shared/made. */
export type MadeFile = {
  file_id: string;
  /** null while `decided` is false: nothing of a file is said before its answer is decided for you */
  name?: string | null;
  kind: string;
  size?: number | null;
  at?: string | null;
  answer_id?: string | null;
  conversation_id?: string | null;
  chat_title?: string | null;
  shared_item?: string | null;
  withheld?: string | null;
  /** false: not decided in the listing; its thumbnail read decides it (the card stays closed until then). */
  decided?: boolean;
  /** An interactive page's own route (shown in Ask's page frame). */
  artifact_url?: string | null;
  /** The name it was made with, when the person renamed it in the library. */
  made_name?: string | null;
  /** Removed from the library (listed only when asked, to be put back). */
  removed?: boolean;
};
/** Every kept file; ``not_kept`` counts the ones an answer made that are no longer kept
 *  (never shown as cards), with the plain reason; ``removed``: the ones the person removed. */
/** A file an answer made that is not kept to open: when, in which chat (its name once decided). */
export type GoneFile = { at?: string | null; conversation_id?: string | null; name?: string | null; chat_title?: string | null; elsewhere?: boolean };
export type MadeFiles = { items: MadeFile[]; total: number; removed?: number; not_kept?: number; not_kept_reason?: string | null; gone?: GoneFile[] };
export const listMadeFiles = (signal?: AbortSignal, withRemoved = false) =>
  json<MadeFiles>(`${base}/made${withRemoved ? "?removed=true" : ""}`, { signal });
/** One made file decided for you with no picture: its name, or why it is closed to you now. */
export type MadeDecided = { file_id: string; name?: string | null; withheld?: string | null };
/** Most files asked in one request (the address stays short); a longer list is asked in several. */
export const DECIDE_BATCH = 40;
/** Decide many made files at once (GET /api/shared/made/decided): a file you do not hold is left out of the answer. */
export async function decideMadeFiles(fileIds: string[], signal?: AbortSignal): Promise<MadeDecided[]> {
  const out: MadeDecided[] = [];
  for (let i = 0; i < fileIds.length; i += DECIDE_BATCH) {
    const q = fileIds.slice(i, i + DECIDE_BATCH).map((f) => `file=${encodeURIComponent(f)}`).join("&");
    out.push(...(await json<{ items: MadeDecided[] }>(`${base}/made/decided?${q}`, { signal })).items);
  }
  return out;
}
/** Rename a made file in your library ("" = its made name again), or remove / bring it back. */
export const markMadeFile = (fileId: string, body: { name?: string; removed?: boolean }) =>
  json<{ file_id: string; name: string; made_name: string; removed: boolean }>(`${base}/made/${encodeURIComponent(fileId)}`, { method: "PATCH", json: body });
