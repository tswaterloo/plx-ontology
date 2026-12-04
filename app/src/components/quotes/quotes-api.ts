import { ownerStreamHeaders } from "@/lib/api";
import { ApiError, apiErrorFrom, GENERIC_ERROR, userMessage } from "@/lib/errors";
import { viewingAs } from "@/lib/view-as";
import type {
  QuoteChangeOp,
  QuoteChangeResponse,
  QuoteFinishRequest,
  QuoteFinishResponse,
  QuoteListResponse,
  QuoteStartRequest,
  QuoteStartResponse,
  QuoteViewResponse,
} from "./quotes-types";

async function quotesFetch<T>(
  path: string,
  init: { method?: "GET" | "POST"; json?: unknown; signal?: AbortSignal } = {},
): Promise<T> {
  if (viewingAs()) {
    throw new ApiError(403, "view_as_refused");
  }
  const method = init.method ?? "GET";
  const hdrs = await ownerStreamHeaders({
    Accept: "application/json",
    ...(init.json !== undefined ? { "Content-Type": "application/json" } : {}),
  });
  let res: Response;
  try {
    res = await fetch(path, {
      method,
      credentials: "same-origin",
      signal: init.signal,
      headers: hdrs,
      body: init.json !== undefined ? JSON.stringify(init.json) : undefined,
    });
  } catch (err) {
    if (err instanceof DOMException && err.name === "AbortError") throw err;
    throw new ApiError(0, "network");
  }
  if (!res.ok) {
    throw await apiErrorFrom(res);
  }
  return (await res.json()) as T;
}

/** Map any Quotes API failure to a clean user-facing sentence; never expose raw runtime Error.message. */
export function quoteErrorText(err: unknown): string {
  if (err instanceof ApiError) {
    // 503 UserFacing from quote_api (`not_ready`, `read_failed`) carries a plain user-facing explanation
    if ((err.code === "not_ready" || err.code === "read_failed") && err.detail?.trim()) {
      return err.detail.trim();
    }
    return userMessage(err);
  }
  if (err instanceof TypeError) {
    return userMessage(err);
  }
  return GENERIC_ERROR;
}

export function listQuotes(signal?: AbortSignal): Promise<QuoteListResponse> {
  return quotesFetch<QuoteListResponse>("/api/quotes", { method: "GET", signal });
}

export function getQuote(draftId: string, signal?: AbortSignal): Promise<QuoteViewResponse> {
  return quotesFetch<QuoteViewResponse>(`/api/quotes/${encodeURIComponent(draftId)}`, {
    method: "GET",
    signal,
  });
}

export function startQuote(body: QuoteStartRequest): Promise<QuoteStartResponse> {
  return quotesFetch<QuoteStartResponse>("/api/quotes", {
    method: "POST",
    json: body,
  });
}

export function changeQuote(draftId: string, changes: QuoteChangeOp[]): Promise<QuoteChangeResponse> {
  return quotesFetch<QuoteChangeResponse>(
    `/api/quotes/${encodeURIComponent(draftId)}/changes`,
    {
      method: "POST",
      json: { changes },
    },
  );
}

export function finishQuote(draftId: string, body: QuoteFinishRequest): Promise<QuoteFinishResponse> {
  return quotesFetch<QuoteFinishResponse>(
    `/api/quotes/${encodeURIComponent(draftId)}/finish`,
    {
      method: "POST",
      json: body,
    },
  );
}
