import { ApiError } from "./errors";
import {
  call,
  getFresh,
  getJson,
  getPaneRead,
  getRead,
  getSessionFresh,
  readKey,
  shared,
} from "./api-core";
import {
  askPanel,
  bizPagePath,
  cancelPrefetchRecords,
  exploreReadPath,
  getLateList,
  getSource,
  historyReadPath,
  impactWhyPath,
  isObjectType,
  prefetchFriendlyRecord,
  prefetchRecord,
  recordListPath,
  sourceReadPath,
  suggest,
  takeAhead,
  type RecordListRead,
} from "./api-records-core";
export {
  askPanel,
  bizPagePath,
  cancelPrefetchRecords,
  exploreReadPath,
  getLateList,
  getSource,
  historyReadPath,
  impactWhyPath,
  isObjectType,
  prefetchFriendlyRecord,
  prefetchRecord,
  recordListPath,
  sourceReadPath,
  suggest,
  type RecordListRead,
};
import type {
  AlertKinds,
  AlertPlaybook,
  BizKind,
  BizPage,
  Briefing,
  BriefingItems,
  BriefingPages,
  BriefingSeen,
  BriefingUnjudged,
  BriefingView,
  DataHealth,
  Explore,
  FeedStates,
  FileList,
  ImpactPanel,
  LabelChanges,
  LabelRevisions,
  LateList,
  ObjectPage,
  ObjectSection,
  PanelAnswer,
  PoClosure,
  RecordAsOf,
  RecordHistory,
  RecordList,
  RecordPack,
  RecordViews,
  SectionName,
  SourceRecords,
  SourceView,
  SuggestResponse,
  WatchFollow,
  Watchlist,
  WatchReadResult,
  WatchRule,
  WatchRuleDeleted,
  WatchRuleDraft,
  WatcherItemState,
  WatcherItemStateRequest,
} from "./types";

/** Your briefing: the top events routed to you, every other one counted by type, with the digest preview. */
export function getBriefing(signal?: AbortSignal, view: BriefingView = "all", withPages = false): Promise<Briefing> {
  // withPages: the first page of each group Home lists past its top items comes in the same answer
  const q = [view === "all" ? "" : `view=${view}`, withPages ? "pages=true" : ""].filter(Boolean).join("&");
  return getRead<Briefing>(q ? `/api/briefing?${q}` : "/api/briefing", signal);
}

/** One event type's items of your briefing, a page at a time (a group's "+N more"). */
export function getBriefingItems(
  eventType: string,
  offset = 0,
  view: BriefingView = "all",
  signal?: AbortSignal,
): Promise<BriefingItems> {
  const q = new URLSearchParams({ event_type: eventType, offset: String(offset), limit: "25", view });
  return getFresh<BriefingItems>(`/api/briefing/items?${q}`, 20_000, signal);
}

/** The first page of several event types' items of your briefing in one request (Home's groups). */
export function getBriefingPages(eventTypes: string[], view: BriefingView = "all", signal?: AbortSignal): Promise<BriefingPages> {
  const q = new URLSearchParams({ limit: "25", view });
  for (const t of eventTypes) q.append("event_type", t);
  return getFresh<BriefingPages>(`/api/briefing/pages?${q}`, 20_000, signal);
}

/** The records one check could not judge that you may read (a data note's list), a page at a time. */
export function getBriefingUnjudged(check: string, reason: string, offset = 0, signal?: AbortSignal): Promise<BriefingUnjudged> {
  const q = new URLSearchParams({ check, reason, offset: String(offset), limit: "50" });
  return getFresh<BriefingUnjudged>(`/api/briefing/unjudged?${q}`, 20_000, signal);
}

/** Marks your briefing seen: the next "since your last visit" starts now. */
export async function markBriefingSeen(): Promise<BriefingSeen> {
  return (await (await call("/api/briefing/seen", { method: "POST" })).json()) as BriefingSeen;
}

/** Dismiss or snooze one item the AI watcher flagged in your briefing ("open" undoes it).
 * Only your own briefing changes; nothing is sent. */
export async function setWatcherItemState(
  itemId: string,
  state: WatcherItemStateRequest["state"],
  until?: string,
): Promise<WatcherItemState> {
  const json: WatcherItemStateRequest = until ? { state, until } : { state };
  const path = `/api/briefing/watcher/${encodeURIComponent(itemId)}`;
  return (await (await call(path, { method: "POST", json })).json()) as WatcherItemState;
}

/** Your follows, alert rules and alerts, as your grant shows them now. */
export function getWatchlist(signal?: AbortSignal, ahead = false): Promise<Watchlist> {
  return getFresh<Watchlist>("/api/watch", 30_000, signal, ahead);
}

/** Follow a record you can open (its page's object id), or stop following it. */
export async function setFollowing(objectId: string, on: boolean): Promise<WatchFollow> {
  const res = on
    ? await call("/api/watch/follow", { method: "POST", json: { object_id: objectId } })
    : await call(`/api/watch/follow/${encodeURIComponent(objectId)}`, { method: "DELETE" });
  return (await res.json()) as WatchFollow;
}

/** An alert rule in plain words, compiled and shown back; nothing is kept. */
export async function compileRule(text: string): Promise<WatchRuleDraft> {
  return (await (await call("/api/watch/rules/compile", { method: "POST", json: { text } })).json()) as WatchRuleDraft;
}

/** Keep the very rule you were shown. */
export async function createRule(draft: WatchRuleDraft): Promise<WatchRule> {
  const json = { text: draft.text, spec: draft.spec, digest: draft.digest };
  return (await (await call("/api/watch/rules", { method: "POST", json })).json()) as WatchRule;
}

export async function deleteRule(ruleId: string): Promise<WatchRuleDeleted> {
  return (await (await call(`/api/watch/rules/${encodeURIComponent(ruleId)}`, { method: "DELETE" })).json()) as WatchRuleDeleted;
}

export async function markAlertsRead(alertIds: string[]): Promise<WatchReadResult> {
  return (await (await call("/api/watch/alerts/read", { method: "POST", json: { alert_ids: alertIds } })).json()) as WatchReadResult;
}

/** Every late purchase order you may see, a page at a time, longest late first ("show all"). */
/** Every data-health check: the findings you may see and how many are on records you may not open. */
export function getDataHealth(signal?: AbortSignal): Promise<DataHealth> {
  return getSessionFresh<DataHealth>("/api/data-health", 30_000, signal);
}

/** One check's findings from `offset` (the page after those listed), as this reader may see them. */
export function getDataHealthPage(check: string, offset: number, signal?: AbortSignal, limit = 50): Promise<DataHealth> {
  return getJson<DataHealth>(`/api/data-health?check=${encodeURIComponent(check)}&offset=${Math.max(0, Math.floor(offset))}&limit=${limit}`, signal);
}

/** Every list Records offers (one per business view the reader's door serves). */
export function getRecordViews(signal?: AbortSignal): Promise<RecordViews> {
  return getSessionFresh<RecordViews>("/api/records/views", 120_000, signal);
}

/** One Records list: its filters, text, sort and page. `facets` asks for the filters' choices (the first read of a list). */
export function getRecordList(
  view: string,
  f: RecordListRead,
  signal?: AbortSignal,
): Promise<RecordList> {
  return getSessionFresh<RecordList>(recordListPath(view, f), 20_000, signal);
}

/** Where the findings download as a spreadsheet (all checks, or one). */
export function dataHealthExportHref(check?: string): string {
  return check ? `/api/data-health/export?check=${encodeURIComponent(check)}` : "/api/data-health/export";
}

/** Whether the background jobs behind Home's lists run (reply drafts, autopilot entries, late orders): a stopped job is said, never an empty list. */
export function getFeeds(signal?: AbortSignal): Promise<FeedStates> {
  return getJson<FeedStates>("/api/feeds", signal);
}

/** Which purchase order: the handle a late list row carries (its first source), or the page's object id. */
export type PoKey = { handle?: string | null; object_id?: string | null };

/** Whether a person closed this order in the Workbench (who, when, why, what came after). */
export function getPoClosure(key: PoKey, signal?: AbortSignal): Promise<PoClosure> {
  const q = key.handle ? `handle=${encodeURIComponent(key.handle)}` : `object_id=${encodeURIComponent(key.object_id ?? "")}`;
  return getFresh<PoClosure>(`/api/purchase-orders/closure?${q}`, 20_000, signal);
}

/** Close the order for everyone, in the Workbench only (nothing is written to the source system). */
export async function closePo(key: PoKey, reason: string | null): Promise<PoClosure> {
  return (await (await call("/api/purchase-orders/close", { method: "POST", json: { ...key, reason } })).json()) as PoClosure;
}

/** Undo a close. */
export async function reopenPo(key: PoKey): Promise<PoClosure> {
  return (await (await call("/api/purchase-orders/reopen", { method: "POST", json: { ...key } })).json()) as PoClosure;
}


/** One alert's ready-to-use next steps (drafts, links, the change to make in the source system). */
export function getAlertPlaybook(alertId: string, signal?: AbortSignal): Promise<AlertPlaybook> {
  return getFresh<AlertPlaybook>(`/api/alerts/${encodeURIComponent(alertId)}/playbook`, 30_000, signal);
}


/** The record types a document pack is made for (``operating.document_pack.EXPECTED``). */
export const PACK_TYPES = ["SalesOrder", "CustomerPurchaseOrder", "SalesInvoice", "Shipment", "PurchaseOrder", "SupplierInvoice", "Receipt", "Lot", "Batch"];

/** The documents a party usually asks for about one record, with a drafted reply (never sent here). */
export function getRecordPack(type: string, id: string, signal?: AbortSignal): Promise<RecordPack> {
  return getFresh<RecordPack>(`/api/record-pack/${encodeURIComponent(type)}/${encodeURIComponent(id)}`, 30_000, signal);
}


/** Every pending approval on your alert list, by who it waits on, with a drafted nudge each. */
/** The alert registry: each alert type's measured precision, kind and default. */
export function getAlertKinds(signal?: AbortSignal): Promise<AlertKinds> {
  return getFresh<AlertKinds>("/api/alert-kinds", 60_000, signal);
}


// An item's label and artwork changes from your own alert list.
export function getLabelChanges(objectId: string, signal?: AbortSignal): Promise<LabelChanges> {
  return getFresh<LabelChanges>(`/api/label-changes/${encodeURIComponent(objectId)}`, 30_000, signal);
}

export function getLabelRevisions(objectId: string, signal?: AbortSignal): Promise<LabelRevisions> {
  return getFresh<LabelRevisions>(`/api/label-revisions/${encodeURIComponent(objectId)}`, 30_000, signal);
}


/** A business record page (customer, chain, supplier account; PO or customer order). */
export function bizPage(kind: BizKind, key: { h?: string; chain?: string; record?: string }, signal?: AbortSignal, reuse = true, ahead = false): Promise<BizPage> {
  const path = bizPagePath(kind, key);
  return reuse ? getPaneRead<BizPage>(path, signal, ahead) : getJson<BizPage>(path, signal, ahead);
}

/** A record's page; `quick`: a first read without the checks (`complete` false) to show
 * while the full page is read. */
export function getObject(type: string, id: string, signal?: AbortSignal, quick = false, bypassCache = false): Promise<ObjectPage> {
  if (!isObjectType(type) || !id || id.length > 700) return Promise.reject(new ApiError(404, "not_found"));
  const path = `/api/object/${type}/${encodeURIComponent(id)}${quick ? "?quick=1" : ""}`;
  const ahead = quick && !bypassCache && !signal?.aborted ? takeAhead<ObjectPage>(path, signal) : null;
  if (!ahead) return getRead<ObjectPage>(path, signal);
  return ahead.then((page) => (page?.reading ? getRead<ObjectPage>(path, signal) : page));
}

/** A record's core read: its own details only (`core`, status "reading"), served before the
 * quick read while its status, timeline, links and documents are read. */
export function getObjectCore(type: string, id: string, signal?: AbortSignal): Promise<ObjectPage> {
  if (!isObjectType(type) || !id || id.length > 700) return Promise.reject(new ApiError(404, "not_found"));
  const path = `/api/object/${type}/${encodeURIComponent(id)}?quick=1&core=1`;
  return (!signal?.aborted ? takeAhead<ObjectPage>(path, signal) : null) ?? shared(readKey(path), (s) => getJson<ObjectPage>(path, s), signal);
}

/** A record's neighbours one hop out, by kind of link, as this reader may see them (the
 * link explorer). Walking on is this call for a neighbour. */
export function getExplore(type: string, id: string, signal?: AbortSignal, ahead = false): Promise<Explore> {
  if (!isObjectType(type) || !id || id.length > 700) return Promise.reject(new ApiError(404, "not_found"));
  return getFresh<Explore>(exploreReadPath(type, id), 30_000, signal, ahead);
}

/** A record's change log, newest first, a page at a time (`cursor`: the page before's
 * `next_cursor`), as this reader may read it. */
export function getHistory(type: string, id: string, cursor?: string | null, signal?: AbortSignal, ahead = false): Promise<RecordHistory> {
  if (!isObjectType(type) || !id || id.length > 700) return Promise.reject(new ApiError(404, "not_found"));
  return getFresh<RecordHistory>(historyReadPath(type, id, cursor), 30_000, signal, ahead);
}

/** The record as recorded at a date (its end) or an ISO time with zone. */
export function getAsOf(type: string, id: string, at: string, signal?: AbortSignal): Promise<RecordAsOf> {
  if (!isObjectType(type) || !id || id.length > 700 || !/^\d{4}-\d{2}-\d{2}/.test(at)) return Promise.reject(new ApiError(404, "not_found"));
  return getFresh<RecordAsOf>(`/api/as-of/${type}/${encodeURIComponent(id)}?at=${encodeURIComponent(at)}`, 60_000, signal);
}

/** The slow sections of a record's page, read after its quick first read and merged in
 * (`mergeSection`): the late check, people, landed cost, how we know, the margin, what a
 * person works on, the lists from customers' and suppliers' sheets and mail and a product's formula. */
export const PAGE_SECTIONS: readonly SectionName[] = ["late", "people", "landed_cost", "trail", "margin", "knows", "documents", "formula"];
/** The record types whose page has the documents section (`operator_api.record_documents.LISTS`). */
export const DOCUMENT_LIST_TYPES: readonly string[] = ["Customer", "Supplier", "Product", "FgItem"];

export function getObjectSection(section: SectionName, type: string, id: string, signal?: AbortSignal, reuse = false): Promise<ObjectSection> {
  if (!PAGE_SECTIONS.includes(section) || !isObjectType(type) || !id || id.length > 700)
    return Promise.reject(new ApiError(404, "not_found"));
  const path = `/api/object-section/${section}/${type}/${encodeURIComponent(id)}`;
  // reuse: a pane's read (Home's detail), kept a few seconds (``getPaneRead``)
  return reuse ? getPaneRead<ObjectSection>(path, signal) : getJson<ObjectSection>(path, signal);
}

/** An order's Why panel, read on demand: its links followed back to what held it up. */
export function getImpactWhy(type: string, id: string, signal?: AbortSignal, ahead = false): Promise<ImpactPanel> {
  if (!isObjectType(type) || !id || id.length > 700) return Promise.reject(new ApiError(404, "not_found"));
  return getFresh<ImpactPanel>(impactWhyPath(type, id), 30_000, signal, ahead);
}

/** `page` with one section merged, as the full page (no `quick`) carries it. */
export function mergeSection(page: ObjectPage, s: ObjectSection): ObjectPage {
  if (s.object_id !== page.object_id) return page;
  switch (s.section) {
    case "late":
      return { ...page, ...(s.status ? { status: s.status } : {}), late_lines: s.late_lines ?? [] };
    case "people":
      return { ...page, people: s.people ?? null };
    case "landed_cost":
      return { ...page, landed_cost: s.landed_cost ?? null };
    case "trail":
      return { ...page, trail: s.trail ?? null, ...(s.not_found ? { not_found: s.not_found } : {}), ...(s.proposals ? { proposals: s.proposals } : {}) };
    case "margin":
      return { ...page, profitability: s.profitability ?? null, profitability_choices: s.profitability_choices ?? [] };
    case "knows":
      return { ...page, knows: s.knows ?? null };
    case "documents":
      return { ...page, documents: s.documents ?? null };
    case "formula":
      return { ...page, formula: s.formula ?? null };
  }
  return page;
}

/** Files you may open (mail attachments and SharePoint files) whose name or folder holds every word of `q`, newest copy first. */
export function searchFiles(q: string, cursor = "", limit = 25, signal?: AbortSignal): Promise<FileList> {
  const qs = new URLSearchParams({ q: q.slice(0, 200), limit: String(limit) });
  if (cursor) qs.set("cursor", cursor);
  return getFresh<FileList>(`/api/files?${qs.toString()}`, 30_000, signal);
}

/** Files you may open that are linked to one record (its handle). */
export function recordFiles(record: string, cursor = "", limit = 25, signal?: AbortSignal): Promise<FileList> {
  const qs = new URLSearchParams({ record, limit: String(limit) });
  if (cursor) qs.set("cursor", cursor);
  return getFresh<FileList>(`/api/files?${qs.toString()}`, 30_000, signal);
}

/** The files one record went out or came in as (mail attachments whose text holds its number), as you may open them, first the ones that also name its customer or PO. */
export function documentFiles(record: string, cursor = "", limit = 25, signal?: AbortSignal): Promise<FileList> {
  const qs = new URLSearchParams({ carrying: record, limit: String(limit) });
  if (cursor) qs.set("cursor", cursor);
  return getFresh<FileList>(`/api/files?${qs.toString()}`, 30_000, signal);
}

/** The original file behind a mail attachment or SharePoint handle, as you may open it (404: not yours to open; 410: only its text was kept). */
export async function fileOriginal(handle: string, signal?: AbortSignal): Promise<Blob> {
  const res = await call(`/api/files/original?handle=${encodeURIComponent(handle)}`, { signal });
  return res.blob();
}

/** A cell style of a workbook grid (``operating.xlsx_grid``): font, fill, borders (CSS), alignment. */
export interface GridStyle {
  b?: boolean;
  i?: boolean;
  u?: "single" | "double";
  s?: boolean;
  sz?: number;
  c?: string;
  f?: string;
  bg?: string;
  ha?: string;
  va?: string;
  wrap?: boolean;
  ind?: number;
  rot?: number;
  bt?: string;
  bb?: string;
  bl?: string;
  br?: string;
}

/** Where a chart or picture sits on a sheet: its top-left cell and offset (px), then its bottom-right cell or size. */
export interface GridAnchor {
  row: number;
  row_off: number;
  col: number;
  col_off: number;
  to_row?: number;
  to_row_off?: number;
  to_col?: number;
  to_col_off?: number;
  width?: number;
  height?: number;
}

export interface GridChartSeries {
  name: string;
  categories: string[];
  values: string[];
  kind: string;
  stacked: boolean;
  color?: string;
}

export interface GridSheet {
  name: string;
  hidden: boolean;
  /** [row, col, text, style, kind, formula?] (0-based; kind n number, s text, b boolean, e error, d date; a formula as =...). */
  cells: [number, number, string, number, string, string?][];
  cols: { from: number; to: number; px?: number; hidden?: boolean }[];
  rows: { i: number; px?: number; hidden?: boolean }[];
  merges: [number, number, number, number][];
  freeze: { rows: number; cols: number };
  /** ``reverse`` .. ``legend``: how the chart's own XML says Excel draws it (``xlsx_grid._chart_dress``). */
  charts: {
    title: string;
    kind: string;
    series: GridChartSeries[];
    at: GridAnchor;
    reverse?: boolean;
    axes?: { category: boolean; value: boolean };
    value_format?: string;
    data_labels?: boolean;
    legend?: string | null;
  }[];
  pictures: { src: string; at: GridAnchor }[];
  notes: string[];
  gridlines: boolean;
  rtl?: boolean;
  tab_color?: string | null;
  default_col_px: number;
  default_row_px: number;
  max_row: number;
  max_col: number;
  /** Rows that hold cells, and the first row whose cells are not in ``cells`` (null: all are). */
  filled_rows?: number;
  more_from?: number | null;
}

export interface WorkbookGridData {
  handle: string;
  name: string;
  active: number;
  font: { name?: string; size?: number };
  styles: GridStyle[];
  sheets: GridSheet[];
}

/** A workbook your access opens now (``file:<id>`` for one the Ask made), laid out as Excel shows it. */
export function getWorkbookGrid(handle: string, signal?: AbortSignal): Promise<WorkbookGridData> {
  return getJson<WorkbookGridData>(`/api/files/grid?handle=${encodeURIComponent(handle)}`, signal);
}

/** Rows ``start`` to ``end`` (exclusive) of a sheet of that workbook, and the first row after them holding cells. */
export function getGridRows(
  handle: string,
  sheet: number,
  start: number,
  end: number,
  signal?: AbortSignal,
): Promise<{ cells: GridSheet["cells"]; more_from?: number | null }> {
  const qs = new URLSearchParams({ handle, sheet: String(sheet), start: String(start), end: String(end) });
  return getJson(`/api/files/grid/rows?${qs.toString()}`, signal);
}

export interface FilePagesData {
  handle: string;
  name: string;
  kind: string;
  pages: number;
  width_pt?: number | null;
  height_pt?: number | null;
}

/** A file your access opens now as its pages, as Word, PowerPoint, Excel or a PDF reader prints it. */
export function getFilePages(handle: string, signal?: AbortSignal): Promise<FilePagesData> {
  return getJson<FilePagesData>(`/api/files/pages?handle=${encodeURIComponent(handle)}`, signal);
}

/** One page of that file drawn at ``dpi`` (the viewer's zoom). */
export async function filePageImage(handle: string, page: number, dpi: number, signal?: AbortSignal): Promise<Blob> {
  const res = await call(`/api/files/pages/${page}?handle=${encodeURIComponent(handle)}&dpi=${Math.round(dpi)}`, { signal });
  return res.blob();
}

/** The records citing a source, as this reader may read them (404 when the source isn't theirs to open). */
export function getSourceRecords(handle: string, signal?: AbortSignal): Promise<SourceRecords> {
  if (!handle || handle.length < 3 || handle.length > 2000) return Promise.reject(new ApiError(404, "not_found"));
  return getFresh<SourceRecords>(`/api/source/records?handle=${encodeURIComponent(handle)}`, 30_000, signal);
}
