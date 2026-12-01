"use client";

import Link from "next/link";
import { useEffect, useMemo, useRef, useState } from "react";
import { LoadProblem } from "@/components/ui/notice";
import { getHomeNeeds, getRecordList, peekFresh, peekSessionFresh, prefetchRecordHref, suggest } from "@/lib/api";
import { plainError } from "@/lib/errors";
import { ago, formatDate } from "@/lib/format";
import { hoverPrefetchProps } from "@/lib/prefetch";
import type { BizCell, HomeNeedItem, HomeNeeds, RecordList } from "@/lib/types";
import { useLoad } from "@/app/(main)/live";
import { useW } from "@/app/(w)/shell";

/** Resolve a hold row's target directly from its URL/metadata without blocking on search. */
export function resolveHoldTarget(i: HomeNeedItem): { objectId: string; href: string } | null {
  if (i.href) {
    try {
      const u = new URL(i.href, "http://x");
      const hd = u.searchParams.get("h");
      if (hd) return { objectId: hd, href: i.href };
      const m = /^\/object\/([^/]+)\/([^/?#]+)/.exec(u.pathname);
      if (m) return { objectId: decodeURIComponent(m[2]), href: i.href };
    } catch {
      // fall through to structured fields
    }
  }
  if (i.object_id) {
    const t = i.object_type || "Batch";
    const pageHref = i.href?.startsWith("/object/") ? i.href : `/object/${encodeURIComponent(t)}/${encodeURIComponent(i.object_id)}`;
    return { objectId: i.object_id, href: pageHref };
  }
  for (const link of i.links ?? []) {
    if (!link?.href) continue;
    const m = /^\/object\/([^/]+)\/([^/?#]+)/.exec(link.href);
    if (m && m[1].toLowerCase() === "batch") return { objectId: decodeURIComponent(m[2]), href: link.href };
  }
  return null;
}

type BatchHoldRow = {
  id: string;
  objectId: string;
  href: string;
  code: string;
  product: string;
  qty: string;
  stage: string;
  reason: string;
  title: string;
  line: string;
  when: string;
};

const RECHECK_NOTE_RE = /\s*\(not rechecked since the rules changed[^)]*\)\s*/gi;

function normalizeCodeKey(raw: string): string {
  return raw.toUpperCase().replace(/^BATCH\s+/i, "").replace(/[^A-Z0-9]+/g, "");
}

function batchHoldsFromList(list: RecordList | null | undefined): {
  total: number;
  rows: BatchHoldRow[];
  byCode: Map<string, BatchHoldRow>;
  byId: Map<string, BatchHoldRow>;
} {
  const byCode = new Map<string, BatchHoldRow>();
  const byId = new Map<string, BatchHoldRow>();
  if (!list || typeof list.total !== "number" || !Array.isArray(list.table?.rows)) {
    return { total: 0, rows: [], byCode, byId };
  }
  const cols = list.column_keys ?? [];
  const codeIdx = cols.findIndex((k) => /^(?:batch_?code|batch|code|lot_?code|lot)$/i.test(k) || /batch|code|lot/i.test(k));
  const prodIdx = cols.findIndex((k) => /product|sku|item|description|formula|name/i.test(k));
  const qtyIdx = cols.findIndex((k) => /qty|quantity|produced|amount|size|volume|units/i.test(k));
  const stageIdx = cols.findIndex((k) => /status|stage|state|phase/i.test(k));
  const dateIdx = (() => {
    const made = cols.findIndex((k) => /realized|made/i.test(k));
    if (made >= 0) return made;
    return cols.findIndex((k) => /date|scheduled|created/i.test(k));
  })();
  const reasonIdx = cols.findIndex((k) => /reason|hold|note|issue|qc/i.test(k) && !/^on_hold$/i.test(k));
  const cellVal = (c: BizCell | undefined) => (c?.text ?? c?.day ?? (c?.number != null ? String(c.number) : "")).trim();
  const rows: BatchHoldRow[] = [];
  list.table.rows.forEach((r, idx) => {
    const linkedCell = r.find((c) => !!c?.href);
    const href = linkedCell?.href ?? "";
    const code = cellVal(r[codeIdx >= 0 ? codeIdx : 0]) || cellVal(linkedCell) || `Batch ${idx + 1}`;
    const product = prodIdx >= 0 ? cellVal(r[prodIdx]) : "";
    const qty = qtyIdx >= 0 ? cellVal(r[qtyIdx]) : "";
    const stage = stageIdx >= 0 ? cellVal(r[stageIdx]) : "";
    const dateRaw = dateIdx >= 0 ? cellVal(r[dateIdx]) : "";
    const reason = reasonIdx >= 0 ? cellVal(r[reasonIdx]) : "";
    let objectId = code;
    if (href) {
      try {
        const u = new URL(href, "http://x");
        const hd = u.searchParams.get("h");
        const m = /^\/object\/([^/]+)\/([^/?#]+)/.exec(u.pathname);
        if (hd) objectId = hd;
        else if (m) objectId = decodeURIComponent(m[2]);
      } catch {
        // fallback to batch code
      }
    }
    const when = dateRaw ? formatDate(dateRaw, { short: true }) || dateRaw : "";
    const metaParts = [
      product && product.toLowerCase() !== code.toLowerCase() ? product : "",
      qty ? `Qty ${qty}` : "",
      stage || "Realized",
      reason || "On quality hold",
    ].filter(Boolean);
    const row: BatchHoldRow = {
      id: `batch-hold-${objectId}-${idx}`,
      objectId,
      href: href || `/records?kind=production&q=${encodeURIComponent(code)}`,
      code,
      product,
      qty,
      stage: stage || "Realized",
      reason: reason || "On quality hold",
      title: product && product.toLowerCase() !== code.toLowerCase() ? `${code} · ${product}` : code,
      line: metaParts.join(" · "),
      when,
    };
    if (rows.length < 20) rows.push(row);
    const key = normalizeCodeKey(code);
    if (key) byCode.set(key, row);
    if (objectId) byId.set(objectId, row);
  });
  return { total: list.total, rows, byCode, byId };
}

function cleanHoldLine(raw: string): { text: string; recheckNote: string | null } {
  const match = raw.match(RECHECK_NOTE_RE);
  const recheckNote = match ? match[0].trim().replace(/^\(|\)$/g, "") : null;
  const text = raw.replace(RECHECK_NOTE_RE, " ").replace(/\s{2,}/g, " ").trim();
  return { text, recheckNote };
}

export function Holds({ liveHoldCount }: { liveHoldCount?: number } = {}) {
  const needs = useLoad(
    (s) => getHomeNeeds(s),
    [],
    () => peekFresh?.<HomeNeeds>("/api/home/needs") ?? peekSessionFresh?.<HomeNeeds>("/api/home/needs") ?? null,
  );
  const batchHoldsLoad = useLoad((s) =>
    getRecordList(
      "batches",
      { filters: { on_hold: "yes", status: "Realized" }, sort: "realized_date", direction: "desc", offset: 0, facets: false },
      s,
    ).catch(() => null),
  );
  const holds = useMemo(() => (needs.data?.items ?? []).filter((i) => i.object_type === "Batch"), [needs.data]);
  const liveBatches = useMemo(() => batchHoldsFromList(batchHoldsLoad.data), [batchHoldsLoad.data]);
  const sharedRecheckNote = useMemo(() => {
    for (const h of holds) {
      const { recheckNote } = cleanHoldLine(h.line || "");
      if (recheckNote) return recheckNote;
    }
    return null;
  }, [holds]);
  const openCount = Math.max(holds.length, liveBatches.total, liveHoldCount ?? 0);
  const extraBatches = useMemo(() => {
    if (holds.length === 0 || liveBatches.rows.length === 0) return [];
    const seenIds = new Set<string>();
    const seenCodes = new Set<string>();
    for (const h of holds) {
      const target = resolveHoldTarget(h);
      if (target?.objectId) seenIds.add(target.objectId);
      const codeMatch = /\b[A-Z]{1,6}[-_]?\d{3,}[A-Z0-9-]*\b/i.exec(h.title)?.[0] ?? h.title;
      const ck = normalizeCodeKey(codeMatch);
      if (ck) seenCodes.add(ck);
    }
    return liveBatches.rows.filter((b) => {
      if (seenIds.has(b.objectId)) return false;
      const ck = normalizeCodeKey(b.code);
      return !ck || !seenCodes.has(ck);
    });
  }, [holds, liveBatches.rows]);
  const settled = Boolean(needs.data || batchHoldsLoad.data !== undefined);
  const { openRecord } = useW();
  const [finding, setFinding] = useState<string | null>(null);
  const suggestCtlRef = useRef<AbortController | null>(null);
  useEffect(() => () => {
    suggestCtlRef.current?.abort();
    suggestCtlRef.current = null;
  }, []);
  const open = async (i: HomeNeedItem) => {
    const direct = resolveHoldTarget(i);
    if (direct) return openRecord(direct.objectId, direct.href);
    suggestCtlRef.current?.abort();
    const ctl = new AbortController();
    suggestCtlRef.current = ctl;
    const timer = setTimeout(() => ctl.abort(), 2500);
    setFinding(i.id);
    const query = /\b[A-Z]{1,6}[-_]?\d{3,}[A-Z0-9-]*\b/i.exec(i.title)?.[0] ?? i.title.slice(0, 64);
    try {
      const r = await suggest(query, ctl.signal, 3);
      if (suggestCtlRef.current !== ctl) return;
      const hit = r.suggestions.find((s) => s.match === "exact") ?? r.suggestions[0];
      if (hit) openRecord(hit.object_id, hit.open_url);
      else openRecord(i.title, `/records?kind=production&q=${encodeURIComponent(query)}`);
    } catch {
      if (suggestCtlRef.current !== ctl) return;
      openRecord(i.title, `/records?kind=production&q=${encodeURIComponent(query)}`);
    } finally {
      clearTimeout(timer);
      if (suggestCtlRef.current === ctl) {
        suggestCtlRef.current = null;
        setFinding((cur) => (cur === i.id ? null : cur));
      }
    }
  };
  return (
    <section className="card overflow-hidden" aria-labelledby="q-holds" data-testid="quality-holds">
      <div className="flex flex-wrap items-center justify-between gap-3 px-5 pt-4 pb-2">
        <div>
          <h2 id="q-holds" className="t-sec">On hold, waiting on a decision</h2>
          {sharedRecheckNote && (
            <p className="mt-0.5 text-[12px] text-[var(--w-ink-3)]">{sharedRecheckNote.charAt(0).toUpperCase() + sharedRecheckNote.slice(1)}</p>
          )}
        </div>
        <div className="flex items-center gap-3">
          <Link href="/ask?q=Which+batches+are+on+QC+hold+right+now" className="text-[12.5px] font-medium text-accent hover:underline">
            Ask about holds
          </Link>
          <span className="t-meta tabular-nums">
            {needs.error && liveBatches.total === 0 ? "Unavailable" : settled ? `${openCount} open` : "Reading..."}
          </span>
        </div>
      </div>
      {needs.error && liveBatches.rows.length === 0 ? (
        <div className="px-5 pb-4">
          <LoadProblem message={plainError(needs.error)} onRetry={needs.retry} />
        </div>
      ) : !needs.data && liveBatches.rows.length === 0 ? (
        <div className="space-y-2 px-5 pb-4">{[0, 1, 2].map((k) => <div key={k} className="skeleton h-11 rounded-[10px]" />)}</div>
      ) : holds.length > 0 ? (
        <ul className="pb-1.5">
          {holds.map((i) => {
            const target = resolveHoldTarget(i);
            const codeMatch = /\b[A-Z]{1,6}[-_]?\d{3,}[A-Z0-9-]*\b/i.exec(i.title)?.[0] ?? i.title;
            const meta = (target?.objectId ? liveBatches.byId.get(target.objectId) : undefined)
              ?? liveBatches.byCode.get(normalizeCodeKey(codeMatch));
            const { text: cleanedReason } = cleanHoldLine(i.line || "");
            const reasonText = cleanedReason || meta?.reason || "Quality hold";
            const metaChips = [
              meta?.product && !i.title.toLowerCase().includes(meta.product.toLowerCase()) ? meta.product : null,
              meta?.qty ? `Qty ${meta.qty}` : null,
              meta?.stage || null,
              meta?.when ? `Made ${meta.when}` : null,
            ].filter((x): x is string => Boolean(x));
            return (
              <li key={i.id}>
                <button
                  type="button"
                  onClick={() => void open(i)}
                  disabled={finding === i.id}
                  {...(target?.href
                    ? hoverPrefetchProps(`q-hold:${target.href}`, () => prefetchRecordHref?.(target.href))
                    : {})}
                  className="q-row"
                >
                  <span className="q-dot" aria-hidden />
                  <span className="min-w-0 flex-1 text-left">
                    <span className="flex flex-wrap items-baseline gap-x-2 gap-y-0.5">
                      <span className="truncate text-[14.5px] font-medium text-fg">{i.title}</span>
                      {metaChips.length > 0 && (
                        <span className="text-[12px] font-normal text-[var(--w-ink-3)]">
                          {metaChips.join(" · ")}
                        </span>
                      )}
                    </span>
                    <span className="block truncate text-[13px] text-[var(--w-ink-3)]">{reasonText}</span>
                  </span>
                  <span className="shrink-0 text-[12.5px] tabular-nums text-[var(--w-ink-3)]">
                    {finding === i.id ? "Opening..." : meta?.when || (i.basis_at ? ago(i.basis_at) : "")}
                  </span>
                </button>
              </li>
            );
          })}
          {extraBatches.map((b) => (
            <li key={b.id}>
              <button
                type="button"
                onClick={() => openRecord(b.objectId, b.href)}
                {...hoverPrefetchProps(`q-extra:${b.href}`, () => prefetchRecordHref?.(b.href))}
                className="q-row"
              >
                <span className="q-dot" aria-hidden />
                <span className="min-w-0 flex-1 text-left">
                  <span className="flex flex-wrap items-baseline gap-x-2 gap-y-0.5">
                    <span className="truncate text-[14.5px] font-medium text-fg">{b.title}</span>
                    {b.when && (
                      <span className="text-[12px] font-normal text-[var(--w-ink-3)]">
                        {b.stage} · Made {b.when}
                      </span>
                    )}
                  </span>
                  <span className="block truncate text-[13px] text-[var(--w-ink-3)]">{b.line}</span>
                </span>
                <span className="shrink-0 text-[12.5px] tabular-nums text-[var(--w-ink-3)]">{b.when}</span>
              </button>
            </li>
          ))}
        </ul>
      ) : liveBatches.rows.length > 0 ? (
        <>
          <ul className="pb-1.5">
            {liveBatches.rows.map((b) => (
              <li key={b.id}>
                <button
                  type="button"
                  onClick={() => openRecord(b.objectId, b.href)}
                  {...hoverPrefetchProps(`q-live:${b.href}`, () => prefetchRecordHref?.(b.href))}
                  className="q-row"
                >
                  <span className="q-dot" aria-hidden />
                  <span className="min-w-0 flex-1 text-left">
                    <span className="block truncate text-[15px] font-medium">{b.title}</span>
                    <span className="block truncate text-[13.5px] text-[var(--w-ink-3)]">{b.line}</span>
                  </span>
                  <span className="shrink-0 text-[13px] tabular-nums text-[var(--w-ink-3)]">{b.when}</span>
                </button>
              </li>
            ))}
          </ul>
          {openCount > liveBatches.rows.length && (
            <p className="border-t border-[var(--w-line)] px-5 py-2.5 text-[13px] text-[var(--w-ink-3)]">
              Showing {liveBatches.rows.length} of {openCount} batches on hold; see the full list below.
            </p>
          )}
        </>
      ) : openCount > 0 ? (
        <p className="px-5 pb-4 text-[15px] text-[var(--w-ink-2)]">
          {openCount} {openCount === 1 ? "batch is" : "batches are"} on quality hold in the production table below.
        </p>
      ) : (
        <p className="px-5 pb-4 text-[15px] text-[var(--w-ink-2)]">No batch is on hold right now.</p>
      )}
    </section>
  );
}
