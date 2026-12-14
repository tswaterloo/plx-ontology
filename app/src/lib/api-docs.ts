import { call, getFresh, getJson, getSessionFresh } from "./api-core";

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

/** A made file's bytes through the signed-in call (a refusal throws, never saved as a file). */
export async function fetchMadeFile(url: string): Promise<Blob> {
  const res = await call(url);
  return await res.blob();
}

export type ReportColumnType = "text" | "id" | "integer" | "number" | "money" | "percent" | "date" | "link";

export interface ReportColumn {
  name: string;
  type: ReportColumnType;
  currency?: string | null;
  symbol?: string | null;
  total?: boolean | null;
}

/** A cell: blank, its words (a number as exact decimal text, a date as ISO) or a link. */
export type ReportCell = string | null | { text: string; url: string };

export interface ReportSection {
  name: string;
  title: string;
  note: string;
  columns: ReportColumn[];
  rows: ReportCell[][];
  totals: Record<string, string>;
  totals_note: string;
}

export interface ReportFigure {
  label: string;
  value: ReportCell | number;
  type: string;
  currency?: string | null;
  note?: string | null;
  /** Where the file's own tables hold it ("sum of Amount in Invoices"); absent: as the answer states it. */
  basis?: string | null;
}

export interface InstructReport {
  file_id: string;
  name: string;
  kind: string;
  download_url: string;
  title: string;
  subtitle: string;
  as_of?: string | null;
  figures: ReportFigure[];
  notes: { text: string; heading: boolean }[];
  sections: ReportSection[];
  charts: Record<string, unknown>[];
  sources: { item: string; records: string; as_of: string; measure: string; statement: string }[];
  summary?: string[];
  next_steps?: string[];
  /** Where the designed report is (``report_html``: one self-contained page, no script, its
   *  own content policy), when the file was made from a layout; the page frames it as it is
   *  and prints it as the PDF. */
  page_url?: string | null;
  /** The designed report as an A4 PDF, and its tables whole as a workbook. */
  pdf_url?: string | null;
  workbook_url?: string | null;
  deck_url?: string | null;
  word_url?: string | null;
}

/** The report page of a made file (its tables, charts and figures in the app, printable as PDF). */
export function reportHref(downloadUrl: string): string | null {
  const m = /^\/api\/instruct\/files\/(f_[0-9a-f]{24})$/.exec(downloadUrl || "");
  return m ? `/ask/report/${m[1]}` : null;
}

/** A document made for you as a report page: the same tables, charts, key figures and sources as the file. */
export function getInstructReport(fileId: string, signal?: AbortSignal): Promise<InstructReport> {
  return getJson<InstructReport>(`/api/instruct/files/${encodeURIComponent(fileId)}/report`, signal);
}


/** Prepare the record updates a PO's mail supports (by key, as `/api/po/mine` or `/api/po/lifecycle`
 * listed them): each becomes a prepared change you confirm on its card. Nothing is written here. */
export async function preparePoUpdates(keys: string[]): Promise<{ results: { key: string; prepared_id?: string | null; error?: string | null }[] }> {
  return (await (await call("/api/po/updates/prepare", { method: "POST", json: { keys } })).json()) as {
    results: { key: string; prepared_id?: string | null; error?: string | null }[];
  };
}

// ---- Draft quotes (operator_api/quote_api.py): the person's own working quotes ----------------

/** One tier of a quote option as the server figured it (Decimal strings, never re-computed here). */
export type QuoteTier = {
  quantity: string; price: string | null; price_basis?: string | null;
  revenue_cad?: string | null; cost_cad?: string | null; margin_cad?: string | null;
  revenue_usd?: string | null; cost_usd?: string | null; margin_usd?: string | null;
  margin_pct?: string | null; making_money?: boolean | null;
  source?: { invoice?: string | null; date?: string | null; handle?: string | null } | null;
  /** The same tier at the other stated exchange rates (each named), as the server figured it. */
  at_other_rates?: { rate?: string | null; label?: string | null; margin_pct?: string | null; margin_cad?: string | null; margin_usd?: string | null; making_money?: boolean | null }[];
};
export type QuoteOptionFigures = {
  id: string; label: string; unit: string; item_code?: string | null; unit_cost_cad?: string | null;
  gaps: string[]; tiers: QuoteTier[];
};
export type QuoteFigures = {
  currency: string; rate?: string | null; selected: string; options: QuoteOptionFigures[];
  recommendation?: { option?: string | null; why?: string[] } | null;
};
export type QuoteHeadline = {
  option?: string | null; quantity?: string | null; unit?: string | null; price?: string | null;
  margin_cad?: string | null; margin_usd?: string | null; margin_pct?: string | null;
  making_money?: boolean | null; status?: string | null;
};
export type QuoteDraft = {
  id: string; status: string; version: number; updated_at?: string | null; created_at?: string | null;
  customer?: { name?: string | null; customer_code?: string | null; email?: string | null; currency?: string | null } | null;
  product?: { name?: string | null; item_code?: string | null } | null;
  assumptions: string[]; target_margin_pct?: string | number | null; selected: string;
  fx?: { rate?: string | null; label?: string | null; as_of?: string | null; basis?: string | null } | null;
  fx_other?: { rate?: string | null; label?: string | null; as_of?: string | null; basis?: string | null }[];
  evidence?: { variants_available?: { item_code?: string | null; fm_code?: string | null; name?: string | null }[] } | null;
  options: { id: string; label: string }[];
  finish?: Record<string, unknown> | null;
};
export type QuoteView = { status: string; draft: QuoteDraft; figures: QuoteFigures; headline: QuoteHeadline; change?: Record<string, unknown> | null };
export type QuoteListItem = { id: string; customer?: string | null; product?: string | null; status?: string | null; version?: number | null; updated_at?: string | null; headline?: QuoteHeadline | null };
export type QuoteList = { status: string; total: number; items: QuoteListItem[] };
/** One structured change (``quote_draft.OPS``): the server applies it and says what moved. */
export type QuoteChange = { op: string } & Record<string, unknown>;

/** Your draft quotes, newest first. */
export function getQuotes(signal?: AbortSignal): Promise<QuoteList> {
  return getFresh<QuoteList>("/api/quotes", 15_000, signal);
}

/** One draft quote with its figures now. */
export function getQuote(id: string, signal?: AbortSignal): Promise<QuoteView> {
  return getJson<QuoteView>(`/api/quotes/${encodeURIComponent(id)}`, signal);
}

/** Change a draft quote; the answer says what moved and the margin before and after. Nothing is sent. */
export async function changeQuote(id: string, changes: QuoteChange[]): Promise<QuoteView> {
  return (await (await call(`/api/quotes/${encodeURIComponent(id)}/changes`, { method: "POST", json: { changes } })).json()) as QuoteView;
}

/** What finishing a draft quote prepared: the customer's document, the email and the Business
 *  Central sales quote as prepared changes (each confirmed on its own card), the Sage lines. */
export type QuoteFinished = {
  status: string; quote_number?: string | null; valid_until?: string | null; draft_id?: string | null;
  document?: { made?: boolean; why?: string | null; name?: string | null; download_url?: string | null } | null;
  email?: { prepared?: boolean; prepared_id?: string | null; why?: string | null } | null;
  bc?: { prepared?: boolean; prepared_id?: string | null; why?: string | null } | null;
  record?: string | null;
};

/** Make the quote document and prepare the email and the BC sales quote for your confirm. Nothing is sent or written. */
export async function finishQuote(id: string, body: { to?: string[]; bc_customer?: string } = {}): Promise<QuoteFinished> {
  return (await (await call(`/api/quotes/${encodeURIComponent(id)}/finish`, { method: "POST", json: body })).json()) as QuoteFinished;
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
