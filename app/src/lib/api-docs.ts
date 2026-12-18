import { call, getFresh, getJson, getSessionFresh } from "./api-core";
import { ApiError } from "./errors";

// ---- SharePoint folders & artifact upload ----

export interface SharePointFolderInfo {
  path: string;
  label: string;
  drive_id: string;
  parent_id: string;
  site: string;
  file_count: number;
  source: string;
}

export interface SharePointFoldersResponse {
  folders: SharePointFolderInfo[];
}

export interface SharePointUploadRequest {
  title: string;
  format: string;
  drive_id: string;
  folder_id: string;
  /** The file's name in SharePoint (default: the made file's own). */
  name?: string;
  /** The person's confirm: nothing is written without it. */
  confirm: boolean;
  content_markdown?: string;
  artifact_id?: string;
  source_url?: string;
}

/** A folder of the SharePoint directory (``/api/sharepoint/browse``). */
export interface SharePointBrowseFolder {
  drive_id: string;
  folder_id: string;
  path: string;
  name: string;
  depth: number;
  children: number;
  site: string;
  library: string;
  /** On the person's own OneDrive (else a team site). */
  personal?: boolean;
  /** "Site / Library / Folder / Sub", as a person reads it. */
  location: string;
}

export interface SharePointLibrary {
  drive_id: string;
  folder_id: string;
  site: string;
  library: string;
  personal: boolean;
  folders: number;
  walked_at?: string | null;
  /** What saving here needs, as the person reads it (empty: nothing more). */
  note?: string;
}

export interface SharePointBrowse {
  kind: "libraries" | "folder" | "search";
  total: number;
  next_offset: number | null;
  libraries?: SharePointLibrary[];
  folders?: SharePointBrowseFolder[];
  library?: SharePointLibrary;
  folder?: SharePointBrowseFolder;
  trail?: { folder_id: string; name: string }[];
  /** A folder page: its sub-folders read live from SharePoint beside the walked index
   *  ("ok"; "partial" past the read's 5,000-item ceiling; "unreachable"; "not_run"). */
  live?: { status: string; read_at?: string };
  /** The libraries page only: the folders the person saved files into, the latest first. */
  recent?: SharePointBrowseFolder[];
  /** The libraries page only: the folders where the person last changed files (the
   *  capture's lastModifiedBy), the latest first, none already in ``recent``. */
  suggested?: (SharePointBrowseFolder & { why?: string; at?: string })[];
  /** "reading" while the server's first read of who changed what runs; "failed": not read. */
  suggested_status?: "ok" | "reading" | "failed";
}

/** One answer of the save routes: ``status`` "ok"/"saved" or the reason's code. */
export interface SharePointOutcome {
  status: string;
  reason: string;
  message: string;
  /** Trying again is safe (it can never overwrite). */
  retry: boolean;
  free_name?: string;
  taken?: boolean;
  web_url?: string | null;
  missing?: string[];
  acknowledge?: string;
}

export interface SharePointUploadResponse extends SharePointOutcome {
  folder: SharePointBrowseFolder;
  filename: string;
  size_bytes: number;
  download_url: string;
}

/** The reader's SharePoint libraries (each its root folder). */
export function getSharePointFolders(signal?: AbortSignal): Promise<SharePointFoldersResponse> {
  return getSessionFresh<SharePointFoldersResponse>("/api/sharepoint/folders", 300_000, signal);
}

/** Libraries, one folder's sub-folders, or every folder matching ``q`` (a page). */
export function browseSharePoint(
  where: { drive_id?: string; folder_id?: string; q?: string; offset?: number },
  signal?: AbortSignal,
): Promise<SharePointBrowse> {
  const qs = new URLSearchParams();
  for (const [k, v] of Object.entries(where)) if (v !== undefined && v !== "") qs.set(k, String(v));
  const tail = qs.toString();
  return getJson<SharePointBrowse>(`/api/sharepoint/browse${tail ? `?${tail}` : ""}`, signal);
}

/** Whether a file of ``name`` can be saved into the folder now (read live). */
export function checkSharePointSave(
  drive_id: string,
  folder_id: string,
  name: string,
  signal?: AbortSignal,
): Promise<SharePointOutcome> {
  const qs = new URLSearchParams({ drive_id, folder_id, name });
  return getJson<SharePointOutcome>(`/api/sharepoint/check?${qs.toString()}`, signal);
}

/** Save a made file into the chosen folder (only with the person's confirm). */
export async function uploadArtifactToSharePoint(
  body: SharePointUploadRequest,
): Promise<SharePointUploadResponse> {
  const res = await call("/api/artifacts/sharepoint-upload", { method: "POST", json: body });
  return (await res.json()) as SharePointUploadResponse;
}

/** A file the model makes for you outside a chat (``POST /api/model-files``): a chart as Word,
 * PowerPoint or PDF, a brief's attachment, an answer to save. It runs in the background: while it
 * runs ``onRunning`` gets the server's words; the made file is returned, or its why is thrown. */
export type ModelFileRequest = {
  kind: "docx" | "pptx" | "pdf" | "xlsx" | "csv";
  name: string;
  text?: string;
  chart?: unknown;
  chat?: string;
};
export type ModelFile = { file_id: string; name: string; kind: string; size?: number; download_url: string };
type ModelFileState = Partial<ModelFile> & { status: "running" | "made" | "not_made"; job_id: string; message?: string; why?: string };

export async function makeFileByModel(
  req: ModelFileRequest,
  onRunning?: (message: string) => void,
  wait: (ms: number) => Promise<void> = (ms) => new Promise((ok) => setTimeout(ok, ms)),
): Promise<ModelFile> {
  let got = (await (await call("/api/model-files", { method: "POST", json: req })).json()) as ModelFileState;
  while (got.status === "running") {
    onRunning?.(got.message || "Still making the file.");
    await wait(4000);
    got = (await (await call(`/api/model-files/${encodeURIComponent(got.job_id)}`)).json()) as ModelFileState;
  }
  if (got.status !== "made" || !got.file_id || !got.download_url) {
    throw new ApiError(422, "not_made", undefined, got.why || "The file was not made; try again.");
  }
  return { file_id: got.file_id, name: got.name || req.name, kind: got.kind || req.kind, size: got.size, download_url: got.download_url };
}

/** A made file's bytes through the signed-in call (a refusal throws, never saved as a file). */
export async function fetchMadeFile(url: string): Promise<Blob> {
  const res = await call(url);
  return await res.blob();
}

/** Prepare the record updates a PO's mail supports (by key, as `/api/po/mine` or `/api/po/lifecycle`
 * listed them): each becomes a prepared change you confirm on its card. Nothing is written here. */
export async function preparePoUpdates(keys: string[]): Promise<{ results: { key: string; prepared_id?: string | null; error?: string | null }[] }> {
  return (await (await call("/api/po/updates/prepare", { method: "POST", json: { keys } })).json()) as {
    results: { key: string; prepared_id?: string | null; error?: string | null }[];
  };
}

// ---- The layout kept for a kind of document (operator_api/layout_choices.py) --------------------

/** Keep a document you can open as the layout to follow for a kind of document, yours (`me`) or
 *  the company's default (the owner only, `confirm`: their second step); the server says what
 *  it kept or why not. Each person opens a company default only if they may open the document. */
export async function keepLayout(kind: string, file: string, scope: "me" | "company" = "me", confirm = false): Promise<{ kept?: boolean; kind?: string; name?: string }> {
  return (await (await call("/api/layouts", { method: "POST", json: { kind, file, scope, confirm } })).json()) as { kept?: boolean; kind?: string; name?: string };
}

/** The Work focus view's words for some items: a short title, why it needs you, the choices and
 * what each leads to. Written once per item on the server under fixed copy rules (owner only). */
export type DisplayChoice = { label: string; consequence: string };
export type DisplayText = { title: string; why: string; brief?: string; choices: DisplayChoice[]; source: "model" | "rules" };
export type DisplayFacts = {
  key: string;
  kind: string;
  who?: string | null;
  channel?: string | null;
  at?: string | null;
  text?: string | null;
  said?: string | null;
  options?: { label: string; reply?: string | null }[];
};
export async function getDisplayText(items: DisplayFacts[]): Promise<Record<string, DisplayText>> {
  if (!items.length) return {};
  const res = await call("/api/work/display", { method: "POST", json: { items } });
  return ((await res.json()) as { items: Record<string, DisplayText> }).items ?? {};
}
