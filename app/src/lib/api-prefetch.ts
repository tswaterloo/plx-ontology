import { isSavedRowHandle } from "./saved-row";
import { viewingAs } from "./view-as";
import {
  getSessionFresh,
  getSessionFreshRead,
  peekFresh,
  peekSessionFresh,
  shouldSkipPrefetch,
  warmFreshJson,
  warmPaneJson,
  warmSessionJson,
} from "./api-core";
import {
  bizPagePath,
  exploreReadPath,
  historyReadPath,
  impactWhyPath,
  isObjectType,
  prefetchFriendlyRecord,
  prefetchRecord,
  recordListPath,
  sourceReadPath,
  type RecordListRead,
} from "./api-records-core";
import { getInsights, readInsightsNotServed } from "./api-insights-core";
import type { BizKind } from "./types";

const VIEW_AS_PREFETCH_ROUTES = new Set(["/", "/assist", "/meetings"]);
const PREFETCH_BRIEF_TYPES: readonly string[] = ["CalendarEvent", "Meeting", "Customer", "Supplier"];
const PREFETCH_AUTOPILOT_REUSE_MS = 10_000;

/** Quietly warm a source email/Teams/SharePoint/record preview on hover/focus intent. */
export function prefetchSource(handle: string | null | undefined): void {
  if (!handle || handle.length < 3 || handle.length > 2000) return;
  // A preview must not seed a TTL cache that bypasses the saved row's access check.
  if (isSavedRowHandle(handle)) return;
  warmFreshJson(sourceReadPath(handle, 0), 60_000);
}

/** Quietly warm a meeting prep brief on hover/focus intent. */
export function prefetchMeetingBrief(type: string, id: string): void {
  if (!type || !id || !PREFETCH_BRIEF_TYPES.includes(type)) return;
  warmFreshJson(`/api/brief/${encodeURIComponent(type)}/${encodeURIComponent(id)}`, 60_000);
}

/** Quietly warm a Meetings secondary tab on hover/focus intent. */
export function prefetchMeetingsTab(view: "upcoming" | "weekly" | "follow-ups", person?: string | null): void {
  if (shouldSkipPrefetch()) return;
  if (view === "upcoming") {
    warmSessionJson("/api/brief/meetings", 60_000);
  } else if (view === "weekly") {
    warmFreshJson("/api/brief/weekly", 60_000);
  } else if (view === "follow-ups") {
    const path = person ? `/api/meetings/action-items?person=${encodeURIComponent(person)}` : "/api/meetings/action-items";
    warmFreshJson(path, 30_000);
  }
}

/** Quietly warm a recorded meeting follow-up page on hover/focus intent. */
export function prefetchMeetingFollowUp(meetingId: string): void {
  if (!meetingId) return;
  warmFreshJson(`/api/meetings/follow-up/${encodeURIComponent(meetingId)}`, 30_000);
}

/** Quietly warm an Assist secondary tab on hover/focus intent (primary read only to avoid speculative fan-out). */
export function prefetchAssistTab(tab: string): void {
  if (shouldSkipPrefetch()) return;
  switch (tab) {
    case "suggestions":
      if (peekFresh("/api/suggestions") === undefined) {
        warmFreshJson("/api/suggestions", 30_000);
      }
      break;
    case "workflows":
      warmSessionJson("/api/assist/workflows", 30_000);
      break;
    case "memory":
      warmPaneJson("/api/memory");
      break;
    case "log":
      warmFreshJson("/api/work-log?limit=80", 20_000);
      break;
    case "actions":
      warmFreshJson("/api/actions/log", 20_000);
      break;
    case "scorecard":
      warmFreshJson("/api/work-log/autopilot-days?days=14", 30_000);
      break;
    case "audit":
      warmFreshJson("/api/autopilot/audit", 20_000);
      break;
    case "switches":
      warmFreshJson("/api/autopilot", PREFETCH_AUTOPILOT_REUSE_MS);
      break;
    case "automations":
      warmSessionJson("/api/assist/workflows", 30_000);
      break;
    case "history":
      warmFreshJson("/api/work-log?limit=80", 20_000);
      break;
    default:
      break;
  }
}

/** Quietly warm a Team person drill-down sheet on hover/focus intent. */
export function prefetchTeamPerson(key: string): void {
  if (!key) return;
  warmFreshJson(`/api/team/${encodeURIComponent(key)}`, 30_000);
}

/** Quietly warm a record's History tab on hover/focus intent. */
export function prefetchRecordHistory(type: string, id: string): void {
  if (!isObjectType(type) || !id || id.length > 700) return;
  warmFreshJson(historyReadPath(type, id), 30_000);
}

/** Quietly warm a record's Link Explorer neighbours on hover/focus intent. */
export function prefetchExplore(type: string, id: string): void {
  if (!isObjectType(type) || !id || id.length > 700) return;
  warmFreshJson(exploreReadPath(type, id), 30_000);
}

/** Quietly warm an order's Why panel on hover/focus intent. */
export function prefetchImpactWhy(type: string, id: string): void {
  if (!isObjectType(type) || !id || id.length > 700) return;
  warmFreshJson(impactWhyPath(type, id), 30_000);
}

/** Quietly warm a Records list view / quick filter / page on hover/focus intent. */
export function prefetchRecordList(view: string, f: RecordListRead = {}): void {
  if (!view) return;
  warmSessionJson(recordListPath(view, f), 20_000);
}

/** Quietly warm a business door page (/api/biz/page) on hover/focus intent. */
export function prefetchBizPage(kind: BizKind, key: { h?: string; chain?: string; record?: string }): void {
  warmPaneJson(bizPagePath(kind, key));
}

/** Quietly warm any internal record/order/meeting href on hover/focus intent. */
export function prefetchRecordHref(href: string | null | undefined): void {
  if (!href || shouldSkipPrefetch()) return;
  const trimmed = href.trim();
  if (!trimmed.startsWith("/")) return;
  try {
    const u = new URL(trimmed, "http://x");
    const path = u.pathname;
    const obj = /^\/object\/([A-Za-z][A-Za-z0-9_]{0,59})\/([^/]+)\/?$/.exec(path);
    if (obj) {
      prefetchRecord(obj[1], decodeURIComponent(obj[2]));
      return;
    }
    const friendly = /^\/(po|order|customer|supplier|product|batch)\/([^/]+)\/?$/.exec(path);
    if (friendly) {
      const map: Record<string, string> = {
        po: "PurchaseOrder",
        order: "SalesOrder",
        customer: "Customer",
        supplier: "Supplier",
        product: "Product",
        batch: "Batch",
      };
      prefetchFriendlyRecord(map[friendly[1]], decodeURIComponent(friendly[2]));
      return;
    }
    if (path === "/order" || path === "/account") {
      const kind = u.searchParams.get("kind") as BizKind | null;
      const h = u.searchParams.get("h") ?? undefined;
      const chain = u.searchParams.get("chain") ?? undefined;
      if (kind && (h || chain)) prefetchBizPage(kind, { h, chain });
      return;
    }
    const mtg = /^\/meetings\/([^/]+)\/?$/.exec(path);
    if (mtg) {
      prefetchMeetingFollowUp(decodeURIComponent(mtg[1]));
    }
  } catch {
    // ignore malformed href
  }
}

/** Quietly coalesce Home's secondary reads into a single GET /api/batch request (with X-PLX-Wire: 1
 * and per-path X-PLX-Batch-ETags) whenever they are not already warm in the session cache. */
export function prefetchHomeBatch(signal?: AbortSignal): Promise<void> {
  if (shouldSkipPrefetch() || typeof window === "undefined") return Promise.resolve();
  const tasks: Promise<unknown>[] = [];
  const as = viewingAs()?.key ?? "";
  if (!as) {
    if (peekSessionFresh("/api/brief/meetings", 60_000) === undefined) {
      tasks.push(getSessionFresh("/api/brief/meetings", 60_000, signal, true).catch(() => undefined));
    }
    if (peekSessionFresh("/api/assist/jobs", 30_000) === undefined) {
      tasks.push(getSessionFresh("/api/assist/jobs", 30_000, signal, true).catch(() => undefined));
    }
  }
  if (peekSessionFresh("/api/late?offset=0&limit=8", 30_000) === undefined) {
    tasks.push(getSessionFreshRead("/api/late?offset=0&limit=8", 30_000, signal, true).catch(() => undefined));
  }
  if (peekSessionFresh("/api/schedule/overview?limit=1", 60_000) === undefined) {
    tasks.push(getSessionFresh("/api/schedule/overview?limit=1", 60_000, signal, true).catch(() => undefined));
  }
  if (!readInsightsNotServed() && peekSessionFresh("/api/insights", 60_000) === undefined) {
    tasks.push(getInsights(signal).catch(() => undefined));
  }
  return tasks.length > 0 ? Promise.all(tasks).then(() => undefined) : Promise.resolve();
}

export function prefetchRouteData(href: string): void {
  if (shouldSkipPrefetch()) return;
  const route = href.split(/[?#]/)[0] || "/";
  if (viewingAs() && !VIEW_AS_PREFETCH_ROUTES.has(route)) return;

  // Warm only lightweight, safe endpoints on hover intent; never speculatively fan out
  // heavy payloads (/api/home/needs, /api/ops/status 103 KB, /api/insights/all/stream, /api/team,
  // /api/trust, /api/data-health) for nav links the user may never click.
  switch (route) {
    case "/ask":
      warmSessionJson("/api/ask/chats", 60_000);
      break;
    case "/assist":
      warmSessionJson("/api/assist/jobs", 30_000);
      if (peekFresh("/api/suggestions") === undefined) {
        warmFreshJson("/api/suggestions", 30_000);
      }
      warmSessionJson("/api/autopilot/drafts", 30_000);
      break;
    case "/insights":
      if (!readInsightsNotServed()) warmSessionJson("/api/insights", 60_000);
      break;
    case "/artifacts":
      warmSessionJson("/api/sharepoint/folders", 300_000);
      break;
    case "/quality":
      warmSessionJson("/api/records/list?view=batches&q=&offset=0&facets=true&sort=realized_date&direction=desc", 20_000);
      break;
    case "/meetings":
      warmSessionJson("/api/brief/meetings", 60_000);
      break;
    default:
      break;
  }
}
