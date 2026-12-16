"use client";

import {
  ArrowLeft,
  ArrowUpRight,
  Check,
  ChevronRight,
  Clock3,
  Copy,
  ExternalLink,
  Loader2,
  Mail,
  MessageSquareText,
  Send,
  Workflow,
  X,
} from "@/lib/icons";
import dynamic from "next/dynamic";
import Link from "next/link";
import { useRouter } from "next/navigation";
import { useEffect, useMemo, useState } from "react";
import { Dialog } from "radix-ui";
import { plainError } from "@/lib/errors";
import {
  getAssistJobs,
  getAutopilotDrafts,
  getObjectCore,
  getSource,
  invalidateAssistCaches,
  requestDraft,
  suggest,
  type AssistJob,
  type PreparedItem,
} from "@/lib/api";
import { assistItemPortPayload, portToAsk } from "@/lib/ask-port";
import { viewingAs } from "@/lib/view-as";
import { readableFields } from "../_core/records";
import type { HomeNeedItem, WhoActivity } from "@/lib/types";
import { useHostDrawer } from "@/components/ui/sheet";
import { cleanSenderName } from "@/components/comms/clean-message";
import { ago, at } from "../(main)/live";
import type { useHome } from "../_core/data";
import { nextStep, useItem, useNeedActions } from "../_core/run";
import { fieldLabel, fieldValue, formatPersonName, isInternalField, isUnsetDate, safeHref, typeLabel } from "@/lib/format";
import { externalOpenLabel, Inline, messageHeading, Rich } from "./parts-text";
import { Avatar, useW } from "./shell";
import { useGlass } from "./glass";
import { useLater } from "@/lib/use-later";
import { fastLazy } from "@/lib/fast-lazy";
import { cleanNeedCopy, lineOfNeed as lineOf, presentNeedItem as present } from "./home-modules";

const CleanMessageBody = fastLazy(() => import("@/components/source-view").then((m) => m.CleanMessageBody));
const SourceLoader = fastLazy(() => import("@/components/source-view").then((m) => m.SourceLoader));
const Piece = fastLazy(() => import("./parts").then((m) => m.Piece));
const CardEvidencePanel = fastLazy(() => import("@/components/card-evidence").then((m) => m.CardEvidencePanel));

type HomeData = ReturnType<typeof useHome>;

function curatedFacts(item: HomeNeedItem, all: [string, string][]): [string, string][] {
  const title = item.title.trim().toLowerCase();
  const isBodyField = (k: string) => /^(?:body|body preview|message|text|content|html|excerpt|snippet)$/i.test(k.trim());
  const cleanAll = all.filter(([k, v]) => !isBodyField(k) && v.trim() && v.trim().toLowerCase() !== title);
  const pick = (re: RegExp, not?: RegExp) =>
    cleanAll.find(([k]) => re.test(k) && !(not && not.test(k)))?.[1];
  const day = (v?: string) => {
    if (!v) return v;
    const d = new Date(v);
    return /^\d{4}-\d{2}-\d{2}/.test(v) && !Number.isNaN(d.getTime())
      ? d.toLocaleDateString("en-CA", { month: "short", day: "numeric", year: "numeric" })
      : v;
  };
  const qty = (v?: string) => {
    if (!v) return v;
    const n = Number(v.replace(/,/g, ""));
    return Number.isFinite(n) ? n.toLocaleString("en-US", { maximumFractionDigits: 2 }) : v;
  };
  const out: [string, string][] = [];
  const seenLabels = new Set<string>();
  const add = (label: string, val: string | undefined | null) => {
    const v = (val ?? "").trim();
    if (!v || v.toLowerCase() === title) return;
    const key = label.toLowerCase();
    if (seenLabels.has(key)) return;
    seenLabels.add(key);
    out.push([label, v]);
  };

  if (item.object_type === "Batch") {
    const product = pick(/product|description|item name|article/i, /code|id$/i);
    const code = pick(/item (code|no|number)|sku|product code/i);
    if (product) add("Product", code && !product.includes(code) ? `${product} (${code})` : product);
    else if (code) add("Item", code);
    const status = pick(/^(status|state)$|batch status/i);
    const made = pick(/realiz/i, /qty|quantity/i) ?? pick(/manufactur|produced on|made/i, /qty|quantity/i);
    const since = made ?? item.basis_at ?? undefined;
    const days = since ? Math.max(0, Math.floor((Date.now() - new Date(since).getTime()) / 86400000)) : null;
    add("Hold", days !== null && Number.isFinite(days) ? `On hold ${days} ${days === 1 ? "day" : "days"}, since ${day(since)}` : "On hold");
    if (status && !/hold/i.test(status)) add("Status", status);
    const actual = pick(/(actual|produced|realized) (qty|quantity)/i);
    const planned = pick(/planned (qty|quantity)/i);
    if (actual || planned) add("Made / planned", `${qty(actual) ?? "not recorded"} of ${qty(planned) ?? "not planned"}`);
    if (made) add("Made on", day(made));
    const tested = pick(/tested/i);
    if (tested) add("Tested on", day(tested));
    const orders = pick(/oe ?list|customer order|order list|work ?order/i, /date|qty|quantity/i);
    if (orders) add("Orders waiting", [...new Set(orders.split(/[\r\n,]+/).map((x) => x.trim()).filter(Boolean))].join(", "));
  } else if (item.object_type === "Customer") {
    const dropMatch = /(?:orders?\s+down\s+\d+%[^.;]*|down\s+\d+%[^.;]*)/i.exec(item.line ?? "");
    if (dropMatch) add("90-day trend", cleanNeedCopy(dropMatch[0], item.title));
    add("Balance due", pick(/balance due|open balance|balance/i, /currency/i));
    add("Overdue AR", pick(/overdue|past due|ar overdue/i, /currency/i));
    add("Credit limit", pick(/credit limit/i, /currency/i));
    add("Last order", day(pick(/last order|order date|latest order/i)));
    add("Payment terms", pick(/payment terms|terms/i));
    add("Status", pick(/^(?:status|blocked|bc blocked)$/i));
    add("Contact", pick(/email|bc email|contact|phone/i));
    add("ERP code", pick(/erp code|customer (?:code|no|number)|^code$/i));
  } else if (item.source === "mail" || item.source === "teams" || item.object_type === "Email" || item.object_type === "Message") {
    const from = pick(/^(?:from|sender|author)$/i) ?? (item.person ? formatPersonName(item.person) : undefined);
    add("From", from ? cleanSenderName(from) || from : undefined);
    add("Subject", pick(/^subject$/i));
    add("Channel", pick(/channel|chat topic|chat name|team name/i));
    add("To", pick(/^(?:to|to addresses|recipients?)$/i));
    add("Date", day(pick(/sent at|received at|created at|date/i) ?? item.basis_at ?? undefined));
  } else {
    add("Status", pick(/^(?:status|state|blocked)$/i));
    add("Supplier", pick(/supplier|vendor name|buy from vendor/i, /code|number|id$/i));
    add("Customer", pick(/customer name|sell to customer/i, /code|number|id$/i));
    add("Total", pick(/total|amount|balance/i, /currency|qty|quantity/i));
    add("Order date", day(pick(/order date|document date|posting date/i)));
    add("Due / needed by", day(pick(/due date|needed by|expected receipt|promised|requested receipt/i)));
    add("Currency", pick(/^currency(?: code)?$/i));
    add("Reference", pick(/reference|po number|order number|erp code/i));
  }

  if (out.length < 4) {
    for (const [k, v] of cleanAll) {
      if (out.length >= 6) break;
      if (seenLabels.has(k.toLowerCase())) continue;
      if (out.some(([, ev]) => ev.toLowerCase() === v.trim().toLowerCase())) continue;
      add(k, v);
    }
  }

  return out;
}

const RECORD_SHEET_TYPES = new Set([
  "Batch", "PurchaseOrder", "SalesOrder", "Customer", "Supplier", "Product",
  "SalesInvoice", "SupplierInvoice", "PurchaseInvoice", "Shipment", "Receipt",
  "Item", "FgItem", "Lot", "Chain", "AssemblyOrder",
]);

function parseNeedObjectRef(item: HomeNeedItem): { type: string | null; id: string | null; sourceHandle: string | null; appHref: string | null } {
  const rawHref = safeHref(item.href) ?? null;
  let sourceHandle: string | null = null;
  let type: string | null = item.object_type ?? null;
  let id: string | null = item.object_id ?? null;

  const tryExtractFromHref = (href: string | null) => {
    if (!href) return;
    try {
      const u = new URL(href, "http://x");
      const h = u.searchParams.get("h");
      if (h && !sourceHandle) sourceHandle = h;
      const m = /^\/object\/([^/?#]+)\/([^/?#]+)/.exec(u.pathname);
      if (m) {
        const t = decodeURIComponent(m[1]);
        const oid = decodeURIComponent(m[2]);
        if (!type) type = t;
        if (!id) id = oid;
      }
    } catch { /* ignore malformed href */ }
  };

  tryExtractFromHref(rawHref);
  for (const lk of item.links ?? []) {
    tryExtractFromHref(safeHref(lk.href) ?? null);
  }
  if (!type && id && id.includes(":") && !id.includes("://")) {
    type = id.split(":", 1)[0] || null;
  }
  const appHref =
    rawHref ||
    (type && id ? `/object/${encodeURIComponent(type)}/${encodeURIComponent(id)}` : null) ||
    (item.matter_id ? `/assist?item=${encodeURIComponent(item.matter_id)}` : null);
  return { type, id, sourceHandle, appHref };
}

function PreparedNeedLayout({
  prepared,
  item,
  assistItemHref,
  readOnly,
  onClose,
  onGone,
  bodyBefore,
  bodyAfter,
}: {
  prepared: PreparedItem;
  item: HomeNeedItem;
  assistItemHref: string;
  readOnly: boolean;
  onClose: () => void;
  onGone: (id: string, what: string) => void;
  bodyBefore: React.ReactNode;
  bodyAfter: React.ReactNode;
}) {
  const r = useItem(prepared, () => {}, onGone);
  const readOnlyTip = readOnly ? "Read-only while viewing as someone else" : undefined;
  const isMail = item.source === "mail" || item.object_type === "Email";
  const isTeams = item.source === "teams";

  return (
    <>
      <div className="min-h-0 flex-1 space-y-4 overflow-y-auto overscroll-contain px-6 pb-6">
        {bodyBefore}
        <section className="space-y-3 rounded-[14px] border border-[var(--w-line)] bg-[var(--w-canvas)] p-4" data-testid="need-prepared-assist">
          <div className="flex items-center justify-between gap-2">
            <span className="flex items-center gap-2 text-[14px] font-semibold">
              {isTeams ? (
                <MessageSquareText className="size-4 text-[var(--w-accent)]" aria-hidden />
              ) : (
                <Mail className="size-4 text-[var(--w-accent)]" aria-hidden />
              )}
              Prepared in Assist
            </span>
            <Link href={assistItemHref} prefetch={false} onClick={onClose} className="more-link inline-flex items-center gap-1 text-[13px]">
              Open in Assist
              <ArrowUpRight className="size-3.5" aria-hidden />
            </Link>
          </div>
          {(prepared.message || prepared.summary) && (
            <div className="well px-4 py-3">
              <p className="t-meta mb-1">{messageHeading(prepared)}</p>
              <CleanMessageBody
                text={prepared.message || prepared.summary || ""}
                isEmail={isMail}
                isTeams={isTeams}
              />
            </div>
          )}
          {prepared.facts?.length > 0 && (
            <ul className="space-y-1.5 text-[14px] text-[var(--w-ink-2)]">
              {prepared.facts.map((f, idx) => (
                <li key={idx} className="flex gap-2">
                  <span className="text-[var(--w-ink-3)]">•</span>
                  <span className="min-w-0 flex-1 break-words"><Inline text={cleanNeedCopy(f, item.title)} /></span>
                </li>
              ))}
            </ul>
          )}
          {r.isReply && (
            <div className="card overflow-clip">
              <p className="flex flex-wrap items-center gap-2 px-4 pt-3.5 text-[14px]">
                <span className="text-[var(--w-ink-3)]">Reply to</span>
                {(prepared.to.length ? prepared.to : [prepared.sender]).filter(Boolean).map((a) => (
                  <span key={a} className="inline-flex items-center gap-1.5 font-medium">
                    <Avatar name={cleanSenderName(a) || a} size={20} />
                    {cleanSenderName(a) || a}
                  </span>
                ))}
              </p>
              {(prepared.options ?? []).length > 0 && (
                <div className="space-y-1.5 px-4 pt-2.5">
                  {(prepared.options ?? []).length > 1 && <p className="t-meta">Swap option</p>}
                  <div role="radiogroup" aria-label="Choose a reply" className="seg">
                    {(prepared.options ?? []).map((o) => (
                      <button
                        key={o.label}
                        type="button"
                        role="radio"
                        aria-checked={r.text === o.reply}
                        aria-selected={r.text === o.reply}
                        onClick={() => r.edit(o.reply)}
                      >
                        {o.label}
                      </button>
                    ))}
                  </div>
                </div>
              )}
              <label htmlFor={`wr-need-${prepared.item_id}`} className="sr-only">Reply</label>
              <textarea
                id={`wr-need-${prepared.item_id}`}
                name="reply"
                value={r.text}
                onChange={(e) => r.edit(e.target.value)}
                rows={5}
                placeholder={prepared.plan_status === "stale" ? "Writing the reply from everything they shared. It shows here when it is ready." : "Write the reply..."}
                className="t-read block w-full resize-y bg-transparent px-4 py-3 outline-none placeholder:text-[var(--w-ink-3)]"
              />
            </div>
          )}
          {r.error && (
            <p role="alert" className="rounded-[10px] bg-[var(--w-red-tint)] px-3 py-2 text-[14px] font-medium text-[var(--w-red)]">
              {r.error}
            </p>
          )}
        </section>
        {bodyAfter}
      </div>
      <div
        className="flex shrink-0 items-center justify-between gap-2 border-t border-[var(--w-line)] bg-[var(--w-canvas)] px-6 py-3.5 max-sm:flex-wrap"
        data-testid="need-sheet-footer"
      >
        {r.isReply ? (
          <>
            <button
              type="button"
              className="btn btn-primary min-w-0 shrink"
              disabled={readOnly || !r.text.trim() || !!r.busy}
              title={readOnlyTip}
              onClick={r.send}
            >
              <Send className="size-4 shrink-0" />
              <span className="truncate">{r.busy ? "Working..." : r.token ? "Confirm and send" : "Approve and send"}</span>
            </button>
            <span className="flex shrink-0 items-center gap-1.5">
              <button type="button" className="btn btn-quiet-line" disabled={readOnly || !!r.busy} title={readOnlyTip} onClick={r.later}>
                <Clock3 className="size-4" />
                Tomorrow
              </button>
              <button type="button" className="btn btn-quiet" disabled={readOnly || !!r.busy} title={readOnlyTip} onClick={r.drop}>
                Not needed
              </button>
            </span>
          </>
        ) : (
          <>
            <button
              type="button"
              className="btn btn-primary min-w-0 shrink"
              disabled={readOnly || !!r.busy}
              title={readOnlyTip}
              onClick={r.done}
            >
              <Check className="size-4 shrink-0" />
              <span className="truncate">{r.busy ? "Working..." : "Mark done"}</span>
            </button>
            <span className="flex shrink-0 items-center gap-1.5">
              <button type="button" className="btn btn-quiet-line" disabled={readOnly || !!r.busy} title={readOnlyTip} onClick={r.later}>
                <Clock3 className="size-4" />
                Tomorrow
              </button>
              <button type="button" className="btn btn-quiet" disabled={readOnly || !!r.busy} title={readOnlyTip} onClick={r.drop}>
                Not mine
              </button>
            </span>
          </>
        )}
      </div>
    </>
  );
}

/** Who does it, decides it and should know, as the company's RACI matrix says (the model matched
 * the item to the activity; the people and the status come from the matrix). Unknown stays unknown. */
export function WhoLine({ who }: { who: WhoActivity }) {
  return (
    <div className="rounded-[12px] border border-[var(--w-line)] px-4 py-3 text-[14px] leading-[21px]" data-testid="need-who">
      <div className="t-meta">Who does what · {who.area} / {who.action}</div>
      <ul className="mt-1 space-y-0.5">
        {(who.roles ?? []).map((r) => (
          <li key={r.letter} className="text-[var(--w-ink-2)]">
            <span className="font-semibold text-[var(--w-ink)]">{r.letter}: </span>
            {r.role}
            {(r.people ?? []).length > 0 ? ` (${(r.people ?? []).join(", ")})` : r.unknown ? <span className="text-[var(--w-ink-3)]"> (unknown: {r.unknown})</span> : null}
          </li>
        ))}
      </ul>
      <div className="t-meta mt-1">Per the company&apos;s RACI matrix ({who.document}, as of {who.as_of}), {who.status || "no status"}</div>
    </div>
  );
}

export function NeedSheet({
  item,
  onClose,
  act,
  openRecord,
  h,
  readOnly = false,
}: {
  item: HomeNeedItem | null;
  onClose: () => void;
  act: ReturnType<typeof useNeedActions>;
  openRecord: (h: string, page?: string | null) => void;
  h: HomeData;
  readOnly?: boolean;
}) {
  const later = useLater();
  const router = useRouter();
  const { tell } = useW();
  const [finding, setFinding] = useState(false);
  const [copiedDraft, setCopiedDraft] = useState(false);
  const [liveJobId, setLiveJobId] = useState<string | null>(null);
  const [fallbackJob, setFallbackJob] = useState<AssistJob | null>(null);
  const [preparedMatch, setPreparedMatch] = useState<PreparedItem | null>(null);
  const [fullMessage, setFullMessage] = useState<string | null>(null);
  const [resolvedHandle, setResolvedHandle] = useState<string | null>(null);
  const [threadPreview, setThreadPreview] = useState(false);
  const glass = useGlass<HTMLDivElement>({ bezel: 18, depth: 26, blur: 14 });

  const ref = useMemo(() => (item ? parseNeedObjectRef(item) : null), [item]);
  const liveJob = useMemo(() => {
    if (!liveJobId) return null;
    return h.jobs.data?.jobs?.find((j) => j.job_id === liveJobId) ?? fallbackJob;
  }, [liveJobId, h.jobs.data, fallbackJob]);

  const p = item ? present(item) : null;
  const { suspended } = useHostDrawer(Boolean(item), p?.title ?? "Item", onClose);

  useEffect(() => {
    setLiveJobId(null);
    setFallbackJob(null);
    setPreparedMatch(null);
    setFullMessage(null);
    setResolvedHandle(null);
    setThreadPreview(false);
    setCopiedDraft(false);
  }, [item?.id]);

  useEffect(() => {
    if (!liveJob || (liveJob.status !== "queued" && liveJob.status !== "running")) return;
    const ctl = new AbortController();
    const t = setInterval(() => {
      if (typeof document !== "undefined" && document.visibilityState === "hidden") return;
      getAssistJobs(ctl.signal, true).then((d) => {
        if (ctl.signal.aborted) return;
        h.jobs.set(d);
        const found = d.jobs.find((j) => j.job_id === liveJob.job_id);
        if (found) setFallbackJob(found);
      }, () => {});
    }, 3000);
    return () => {
      clearInterval(t);
      ctl.abort();
    };
  }, [liveJob?.job_id, liveJob?.status]); // eslint-disable-line react-hooks/exhaustive-deps

  useEffect(() => {
    if (!item || viewingAs()) return;
    if (!item.matter_id && !item.draft_ready && item.source !== "mail" && item.source !== "teams") return;
    const c = new AbortController();
    getAutopilotDrafts(c.signal)
      .then((res) => {
        if (c.signal.aborted) return;
        const rows = res.items ?? [];
        const match =
          (item.matter_id ? rows.find((x) => x.item_id === item.matter_id) : null) ??
          rows.find((x) => item.id === `matter:${x.item_id}`) ??
          null;
        if (match) setPreparedMatch(match);
        if (match?.plan_status === "stale") {
          requestDraft(match.item_id)
            .then(() => { invalidateAssistCaches(); return getAutopilotDrafts(c.signal, true); })
            .then((again) => {
              if (c.signal.aborted) return;
              const fresh = (again.items ?? []).find((x) => x.item_id === match.item_id);
              if (fresh) setPreparedMatch(fresh);
            })
            .catch((e) => {
              if (c.signal.aborted) return;
              setPreparedMatch({ ...match, plan_status: null, note: plainError(e) });
            });
        }
      })
      .catch(() => {});
    return () => c.abort();
  }, [item?.id, item?.matter_id, item?.draft_ready, item?.source]);

  const isCommsItem = Boolean(
    item && (item.source === "mail" || item.source === "teams" || item.object_type === "Email" || item.object_type === "Message"),
  );
  const previewHandle = resolvedHandle || ref?.sourceHandle || null;

  const record = async (i: HomeNeedItem) => {
    if (isCommsItem && (previewHandle || uncutMessage)) {
      setThreadPreview(true);
      return;
    }
    const info = parseNeedObjectRef(i);
    if (info.sourceHandle) {
      openRecord(info.sourceHandle, info.appHref);
      return;
    }
    if (info.id && info.type && RECORD_SHEET_TYPES.has(info.type)) {
      openRecord(info.id, info.appHref);
      return;
    }
    if (info.appHref) {
      onClose();
      router.push(info.appHref);
      return;
    }
    setFinding(true);
    try {
      const r = await suggest(i.title, undefined, 3);
      const hit = r.suggestions.find((s) => s.match === "exact") ?? r.suggestions[0];
      if (hit) {
        openRecord(hit.object_id, hit.open_url);
      } else {
        tell({ text: "No linked record found for this item. Try Open in Ask." });
      }
    } catch {
      tell({ text: "Could not open the record right now." });
    } finally {
      setFinding(false);
    }
  };

  const [facts, setFacts] = useState<[string, string][] | null>(null);
  useEffect(() => {
    setFacts(null);
    if (!item) return;
    const c = new AbortController();
    (async () => {
      const info = parseNeedObjectRef(item);
      if (info.sourceHandle) {
        setResolvedHandle(info.sourceHandle);
        try {
          const v = await getSource(info.sourceHandle, 0, c.signal);
          if (!c.signal.aborted) {
            const fields = readableFields(v).map(([k, v2]) => [String(k), String(v2)] as [string, string]);
            setFacts(fields);
            if (v.text && v.text.trim().length > (item.quote?.length ?? 0)) {
              setFullMessage(v.text.trim());
            } else {
              const bodyField = fields.find(([k]) => /^(body|message|text|content|body preview)$/i.test(k.trim()));
              if (bodyField && bodyField[1].trim().length > (item.quote?.length ?? 0)) {
                setFullMessage(bodyField[1].trim());
              }
            }
          }
          return;
        } catch { /* fall through */ }
      }
      if (info.type && info.id) {
        try {
          const obj = await getObjectCore(info.type, info.id, c.signal);
          if (!c.signal.aborted) {
            const fields: [string, string][] = [];
            const seenLabels = new Set<string>();
            const pushField = (rawKey: string, rawVal: string) => {
              const v = rawVal.trim();
              if (!v || isInternalField(rawKey) || isUnsetDate(v)) return;
              if (/^[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}$/i.test(v.replace(/^\{|\}$/g, ""))) return;
              if (/^c[a-z0-9]{20,}$/.test(v) || /^[\[{][\s\S]*[\]}]$/.test(v)) return;
              const label = fieldLabel(rawKey);
              const val = fieldValue(rawKey, v);
              if (!label || !val) return;
              const dedupeKey = `${label.toLowerCase()}::${val.toLowerCase()}`;
              if (seenLabels.has(dedupeKey)) return;
              seenLabels.add(dedupeKey);
              fields.push([label, val]);
            };
            let firstHandle: string | null = null;
            for (const f of obj.facts ?? []) {
              const colon = f.text.indexOf(":");
              if (colon > 0 && colon < 48) {
                pushField(f.text.slice(0, colon).trim(), f.text.slice(colon + 1).trim());
              } else if (f.text.trim()) {
                pushField("Fact", f.text.trim());
              }
              for (const s of f.sources ?? []) {
                if (!firstHandle && s.handle) firstHandle = s.handle;
                if (s.quote && s.quote.trim().length > (item.quote?.length ?? 0)) {
                  setFullMessage(s.quote.trim());
                }
                for (const [fk, fv] of Object.entries(s.fields ?? {})) {
                  if (fv && String(fv).trim()) {
                    if (/^(body|message|text|content|body preview|excerpt)$/i.test(fk.trim()) && String(fv).trim().length > (item.quote?.length ?? 0)) {
                      setFullMessage(String(fv).trim());
                    }
                    pushField(fk, String(fv));
                  }
                }
              }
            }
            if (firstHandle && !c.signal.aborted) {
              setResolvedHandle(firstHandle);
              try {
                const v = await getSource(firstHandle, 0, c.signal);
                if (!c.signal.aborted) {
                  const srcFields = readableFields(v).map(([k, v2]) => [String(k), String(v2)] as [string, string]);
                  if (v.text && v.text.trim().length > (item.quote?.length ?? 0)) {
                    setFullMessage(v.text.trim());
                  } else {
                    const bodyField = srcFields.find(([k]) => /^(body|message|text|content|body preview)$/i.test(k.trim()));
                    if (bodyField && bodyField[1].trim().length > (item.quote?.length ?? 0)) {
                      setFullMessage(bodyField[1].trim());
                    }
                  }
                  setFacts(srcFields.length > 0 ? srcFields : fields);
                  return;
                }
              } catch { /* keep object facts */ }
            }
            setFacts(fields);
          }
          return;
        } catch { /* fall through */ }
      }
      if (item.source !== "mail" && item.source !== "teams") {
        try {
          const r = await suggest(item.title, c.signal, 3);
          const hd = (r.suggestions.find((x) => x.match === "exact") ?? r.suggestions[0])?.object_id ?? null;
          if (hd && !c.signal.aborted) {
            setResolvedHandle(hd);
            const v = await getSource(hd, 0, c.signal);
            if (!c.signal.aborted) {
              setFacts(readableFields(v).map(([k, v2]) => [String(k), String(v2)]));
              return;
            }
          }
        } catch { /* fall through */ }
      }
      if (!c.signal.aborted) setFacts([]);
    })();
    return () => c.abort();
  }, [item]);

  const uncutMessage = useMemo(() => {
    // a message's own words; the model's quoted evidence is one only for a message (mail,
    // Teams): for a record it is shown once, as the quoted lines above
    const candidates = [fullMessage, preparedMatch?.message, isCommsItem ? item?.quote : null]
      .map((s) => (s ? cleanNeedCopy(s, item?.title) : ""))
      .filter(Boolean)
      .sort((a, b) => b.length - a.length);
    return candidates[0] ?? null;
  }, [fullMessage, preparedMatch?.message, item?.quote, item?.title, isCommsItem]);

  // the quoted lines, each once, and none the message shown below already holds
  const quotedLines = useMemo(() => {
    const shown = (uncutMessage ?? "").toLowerCase();
    return [...new Set(item?.facts ?? [])].filter((f) => !shown || !shown.includes(cleanNeedCopy(f, item?.title).toLowerCase()));
  }, [item?.facts, item?.title, uncutMessage]);

  const draftText = (preparedMatch?.body || item?.body || "").trim();
  const assistItemHref = preparedMatch?.item_id
    ? `/assist?item=${encodeURIComponent(preparedMatch.item_id)}`
    : item?.matter_id
      ? `/assist?item=${encodeURIComponent(item.matter_id)}`
      : "/assist";
  const hasOpenInAssistAbove = Boolean(preparedMatch || draftText);

  const openInAsk = () => {
    if (!item || !p) return;
    const summaryParts = [
      lineOf(item),
      uncutMessage && uncutMessage !== lineOf(item) ? uncutMessage : "",
      item.ask ? `Ask: ${item.ask}` : "",
      ...(item.facts ?? []).slice(0, 10).map((f) => `- ${f}`),
    ].filter(Boolean);
    const liveDraft = liveJob?.pieces?.find((pc) => pc.reply)?.reply || draftText || undefined;
    portToAsk(
      assistItemPortPayload(
        {
          id: item.matter_id || item.id,
          title: p.title,
          kind: item.source_label || item.kind,
          status: item.action_label || item.state,
          when: item.basis_at ? at(item.basis_at) : undefined,
          who: item.person ? formatPersonName(item.person) : undefined,
          summary: summaryParts.join("\n\n"),
          draft: liveDraft,
        },
        {
          isJob: false,
          backHref: "/",
          objectId: ref?.id ?? undefined,
        },
      ),
    );
  };

  const handleAssist = async () => {
    if (!item) return;
    const started = await act.hand(item);
    if (started) {
      setLiveJobId(started.job_id);
      setFallbackJob(started);
    }
  };

  const openActionLabel = isCommsItem
    ? previewHandle || uncutMessage
      ? "Preview thread"
      : item?.source === "teams"
        ? "Open Teams"
        : "Open email"
    : ref?.appHref?.startsWith("/assist")
      ? "Open in Assist"
      : "Open the record";

  const dedupedLinks = useMemo(() => {
    const raw = item?.links ?? [];
    const seen = new Set<string>();
    const out: { label: string; href: string; external: boolean }[] = [];
    for (const lk of raw) {
      const dest = safeHref(lk.href);
      if (!dest || seen.has(dest)) continue;
      if (ref?.appHref && dest === ref.appHref) continue;
      if (hasOpenInAssistAbove && dest === assistItemHref) continue;
      seen.add(dest);
      const external = /^https?:\/\//i.test(dest);
      out.push({ label: external ? externalOpenLabel(dest, lk.label) : lk.label, href: dest, external });
    }
    return out;
  }, [item?.links, ref?.appHref, hasOpenInAssistAbove, assistItemHref]);

  // where the item opens in its own system: the server's link for its record (MC: the approval
  // on the Approvals screen), never one guessed from its words
  const needExternalAction = useMemo(() => {
    if (!item) return null;
    const ext = dedupedLinks.find((l) => l.external);
    return ext ? { label: ext.label, href: ext.href } : null;
  }, [item, dedupedLinks]);
  const curated = useMemo(() => (item && facts ? curatedFacts(item, facts) : []), [item, facts]);
  const extraFacts = useMemo(() => {
    if (!facts) return [];
    const shownKeys = new Set(curated.map(([k]) => k.toLowerCase()));
    const shownVals = new Set(curated.map(([, v]) => v.toLowerCase()));
    return facts.filter(([k, v]) => {
      if (/^(?:body|body preview|message|text|content|html|excerpt|snippet)$/i.test(k.trim())) return false;
      if (shownKeys.has(k.toLowerCase())) return false;
      if (shownVals.has(v.trim().toLowerCase())) return false;
      return true;
    });
  }, [facts, curated]);

  const factsCard = item ? (
    <div className="card overflow-hidden" data-testid="need-facts">
      <div
        role="button"
        tabIndex={0}
        onClick={() => void record(item)}
        onKeyDown={(e) => {
          if (e.key === "Enter" || e.key === " ") {
            e.preventDefault();
            void record(item);
          }
        }}
        data-testid="need-record-card-header"
        className="flex cursor-pointer items-center justify-between gap-3 px-4 py-3 transition-colors hover:bg-[var(--w-hover)]"
      >
        <span className="min-w-0">
          <span className="block text-[15px] font-semibold">
            {item.object_type ? typeLabel(item.object_type) : item.source_label} record
          </span>
          <span className="t-meta">Noticed {at(item.basis_at)}</span>
        </span>
        {!(hasOpenInAssistAbove && openActionLabel === "Open in Assist") && (
          <span className="inline-flex shrink-0 items-center gap-1 text-[13px] font-medium text-[var(--w-accent)]">
            {finding ? "Finding..." : openActionLabel}
            <ChevronRight className="size-4" aria-hidden />
          </span>
        )}
      </div>
      {facts === null ? (
        <div className="space-y-1.5 border-t border-[var(--w-line)] px-4 py-3">
          {[0, 1, 2].map((k) => <div key={k} className="h-5 rounded-[6px] bg-[var(--w-well)]" />)}
        </div>
      ) : (curated.length > 0 || extraFacts.length > 0) && (
        <>
          {curated.length > 0 && (
            <dl className="border-t border-[var(--w-line)]" data-testid="need-curated-facts">
              {curated.map(([k, v], i) => (
                <div
                  key={`${k}-${i}`}
                  className={`grid grid-cols-[minmax(112px,144px)_minmax(0,1fr)] gap-3 px-4 py-2.5 text-[14px] ${i ? "border-t border-[var(--w-line)]" : ""}`}
                >
                  <dt className="text-[var(--w-ink-3)]">{k}</dt>
                  <dd className="min-w-0 break-words [overflow-wrap:anywhere] font-medium tabular-nums">{v}</dd>
                </div>
              ))}
            </dl>
          )}
          {extraFacts.length > 0 && (
            <details className="need-all border-t border-[var(--w-line)]">
              <summary className="cursor-pointer px-4 py-2.5 text-[13.5px] font-medium text-[var(--w-ink-2)]">
                More fields <span className="font-normal text-[var(--w-ink-3)]">{extraFacts.length}</span>
              </summary>
              <dl>
                {extraFacts.map(([k, v], i) => (
                  <div
                    key={`${k}-${i}`}
                    className="grid grid-cols-[minmax(112px,144px)_minmax(0,1fr)] gap-3 border-t border-[var(--w-line)] px-4 py-2 text-[13.5px]"
                  >
                    <dt className="text-[var(--w-ink-3)]">{k}</dt>
                    <dd className="min-w-0 break-words [overflow-wrap:anywhere] whitespace-pre-wrap">{v}</dd>
                  </div>
                ))}
              </dl>
            </details>
          )}
        </>
      )}
    </div>
  ) : null;

  const askerName = item?.person ? cleanSenderName(item.person) || formatPersonName(item.person) : "";
  const sourceBlock = item && (dedupedLinks.length > 0 || needExternalAction || item.matter_id || (isCommsItem && previewHandle && !uncutMessage)) ? (
    <section className="space-y-2" data-testid="need-source">
      {isCommsItem && previewHandle && !uncutMessage && (
        <button type="button" className="btn btn-sm" onClick={() => void record(item)} data-testid="need-read-thread">
          {finding ? "Finding..." : "Read the message"}
        </button>
      )}
      {item.matter_id && <CardEvidencePanel itemId={item.matter_id} open />}
      {(dedupedLinks.length > 0 || safeHref(needExternalAction?.href)) && (
        <div className="flex flex-wrap items-center gap-x-4 gap-y-2" data-testid="need-source-links">
          {needExternalAction && safeHref(needExternalAction.href) && !dedupedLinks.some((l) => l.href === needExternalAction.href) && (
            <a
              href={safeHref(needExternalAction.href)!}
              target="_blank"
              rel="noopener noreferrer"
              className="btn btn-sm inline-flex items-center gap-1"
              data-testid="need-open-external"
            >
              <span>{needExternalAction.label}</span>
              <ExternalLink className="size-3.5" aria-hidden />
            </a>
          )}
          {dedupedLinks.map((lk, idx) => {
            // one clear destination (the record's own page, the server's first); every other
            // place it opens is a quiet link beside it
            const primary = lk.external && lk.href === needExternalAction?.href;
            const linkHref = safeHref(lk.href);
            if (!linkHref) return null;
            const cls = primary ? "btn btn-sm inline-flex items-center gap-1" : "more-link inline-flex items-center gap-1";
            return lk.external ? (
              <a
                key={`${lk.href}-${idx}`}
                href={linkHref}
                target="_blank"
                rel="noopener noreferrer"
                className={cls}
                data-testid={primary ? "need-open-primary" : "need-open-also"}
              >
                <span>{lk.label}</span>
                <ExternalLink className="size-3.5" aria-hidden />
              </a>
            ) : (
              <Link key={`${lk.href}-${idx}`} href={linkHref} prefetch={false} onClick={onClose} className={cls} data-testid="need-open-also">
                <span>{lk.label}</span>
                <ArrowUpRight className="size-3.5" aria-hidden />
              </Link>
            );
          })}
        </div>
      )}
    </section>
  ) : null;

  const summaryBlock = item ? (
    <>
      {isCommsItem && (askerName || item.basis_at) && (
        <p className="t-meta" data-testid="need-from">
          {askerName ? <span className="font-semibold text-[var(--w-ink-2)]">{askerName}</span> : null}
          {askerName && item.basis_at ? " · " : ""}
          {item.basis_at ? at(item.basis_at) : null}
        </p>
      )}
      {item.line && item.line !== "Only you can see this." && (
        <p className="t-read whitespace-pre-wrap"><Inline text={lineOf(item)} /></p>
      )}
      {item.ask && item.ask !== lineOf(item) && (
        <div className="rounded-[12px] border border-[var(--w-line)] bg-[var(--w-well)] px-4 py-3 text-[14px] leading-[21px]">
          <span className="font-semibold text-[var(--w-ink)]">What is asked: </span>
          <span className="text-[var(--w-ink-2)]">{cleanNeedCopy(item.ask, item.title)}</span>
        </div>
      )}
      {item.who && <WhoLine who={item.who} />}
      {quotedLines.length > 0 && !preparedMatch && (
        <ul className="space-y-1.5 rounded-[12px] bg-[var(--w-well)] px-4 py-3 text-[14px] leading-[20px] text-[var(--w-ink-2)]" data-testid="need-quoted">
          {quotedLines.map((f, idx) => (
            <li key={idx} className="flex gap-2">
              <span className="text-[var(--w-ink-3)]">•</span>
              <span className="min-w-0 flex-1 break-words"><Inline text={cleanNeedCopy(f, item.title)} /></span>
            </li>
          ))}
        </ul>
      )}
    </>
  ) : null;

  const afterBlock = (
    <>
      {liveJob && (
        <section className="space-y-3 rounded-[14px] border border-[var(--w-accent)]/30 bg-[var(--w-canvas)] p-4" data-testid="need-live-assist-job">
          <div className="flex items-center justify-between gap-2">
            <span className="flex items-center gap-2 text-[14px] font-semibold">
              {liveJob.status === "queued" || liveJob.status === "running" ? (
                <Loader2 className="size-4 animate-spin text-[var(--w-accent)]" aria-hidden />
              ) : (
                <Check className="size-4 text-[var(--w-green)]" aria-hidden />
              )}
              {liveJob.status === "queued" || liveJob.status === "running"
                ? "Assist is working on this"
                : liveJob.status === "failed"
                  ? "Assist could not finish"
                  : "Prepared by Assist"}
            </span>
            <Link
              href={`/assist?job=${encodeURIComponent(liveJob.job_id)}`}
              prefetch={false}
              onClick={onClose}
              className="more-link inline-flex items-center gap-1 text-[13px]"
            >
              Open in Assist
              <ArrowUpRight className="size-3.5" aria-hidden />
            </Link>
          </div>
          {(liveJob.status === "queued" || liveJob.status === "running") && (
            <p className="text-[14px] text-[var(--w-ink-2)]">{liveJob.progress || "Reading context and preparing the draft..."}</p>
          )}
          {liveJob.summary && <Rich text={liveJob.summary} />}
          {liveJob.pieces.filter((pc) => pc.status === "prepared" || pc.status === "outdated").map((pc) => (
            <Piece
              key={pc.n}
              job={liveJob}
              piece={pc}
              onJob={(updated) => {
                setFallbackJob(updated);
                h.jobs.retry();
              }}
              onStep={() => {}}
            />
          ))}
        </section>
      )}
      {sourceBlock}
      {!isCommsItem && factsCard}
    </>
  );

  return (
    <Dialog.Root open={Boolean(item) && !suspended} onOpenChange={(o) => !o && onClose()}>
      <Dialog.Portal>
        <Dialog.Overlay className="w-scrim fixed inset-0 z-50 bg-[var(--w-scrim)] backdrop-blur-[2px]" />
        <Dialog.Content
          ref={glass}
          data-dir="w"
          data-testid="need-sheet"
          className="wn glass sheet fixed inset-0 z-50 flex h-[100dvh] max-h-[100dvh] flex-col overflow-clip sm:inset-y-auto sm:top-3 sm:right-3 sm:left-auto sm:h-auto sm:min-h-[300px] sm:max-h-[calc(100dvh-24px)] sm:w-[min(600px,calc(100vw-24px))] sm:rounded-[var(--r-sheet)]"
        >
          {item && p && (
            <>
              <div className="flex items-start gap-2.5 border-b border-[var(--w-line)] px-6 pt-5 pb-4">
                <div className="min-w-0 flex-1">
                  {threadPreview ? (
                    <button
                      type="button"
                      onClick={() => setThreadPreview(false)}
                      data-testid="need-sheet-back"
                      className="-ml-1.5 mb-1 inline-flex h-7 cursor-pointer items-center gap-1 rounded-md px-1.5 text-[12.5px] font-medium text-[var(--w-ink-2)] transition-colors hover:bg-[var(--w-hover)] hover:text-[var(--w-ink)]"
                    >
                      <ArrowLeft className="size-3.5" aria-hidden />
                      <span>Back</span>
                    </button>
                  ) : null}
                  <p className="t-meta">{threadPreview ? (item.source === "teams" ? "Teams thread" : "Email thread") : `${item.source_label}, ${ago(item.basis_at)}`}</p>
                  <Dialog.Title className="t-page mt-0.5">{p.title}</Dialog.Title>
                </div>
                {!threadPreview && (
                  <Link
                    href="/ask?port=1"
                    prefetch={false}
                    onClick={openInAsk}
                    data-testid="need-sheet-open-ask"
                    className="btn btn-sm inline-flex shrink-0 items-center gap-1"
                  >
                    <span>Open in Ask</span>
                    <ArrowUpRight className="size-3.5" aria-hidden />
                  </Link>
                )}
                <Dialog.Close aria-label="Close" className="btn btn-quiet btn-sm !px-2"><X className="size-5" /></Dialog.Close>
              </div>
              <Dialog.Description className="sr-only">What this item is, where it comes from, what Assist prepared, and what you can do next.</Dialog.Description>

              {threadPreview ? (
                <div className="min-h-0 flex-1 overflow-y-auto overscroll-contain px-6 py-4" data-testid="need-thread-preview">
                  {previewHandle ? (
                    <SourceLoader handle={previewHandle} headingLevel={2} />
                  ) : uncutMessage ? (
                    <CleanMessageBody
                      text={uncutMessage}
                      isEmail={item.source === "mail" || item.object_type === "Email"}
                      isTeams={item.source === "teams"}
                    />
                  ) : (
                    <p className="text-[13.5px] text-[var(--w-ink-2)]">No thread body available to preview.</p>
                  )}
                </div>
              ) : preparedMatch ? (
                <PreparedNeedLayout
                  prepared={preparedMatch}
                  item={item}
                  assistItemHref={assistItemHref}
                  readOnly={readOnly}
                  onClose={onClose}
                  onGone={(_id, what) => {
                    h.hide(item.id);
                    tell({ text: `${what}.` });
                    onClose();
                  }}
                  bodyBefore={summaryBlock}
                  bodyAfter={afterBlock}
                />
              ) : (
                <>
                  <div className="min-h-0 flex-1 space-y-4 overflow-y-auto overscroll-contain px-6 py-4">
                    {summaryBlock}
                    {uncutMessage && (
                      <blockquote className="well px-5 py-4" data-testid="need-full-message">
                        <CleanMessageBody
                          text={uncutMessage}
                          isEmail={item.source === "mail" || item.object_type === "Email"}
                          isTeams={item.source === "teams"}
                        />
                      </blockquote>
                    )}
                    {draftText && (
                      <section className="space-y-3 rounded-[14px] border border-[var(--w-line)] bg-[var(--w-canvas)] p-4" data-testid="need-prepared-draft">
                        <div className="flex items-center justify-between gap-2">
                          <span className="flex items-center gap-2 text-[14px] font-semibold">
                            <Mail className="size-4 text-[var(--w-accent)]" aria-hidden />
                            Prepared reply in Assist
                          </span>
                          <Link href={assistItemHref} prefetch={false} onClick={onClose} className="more-link inline-flex items-center gap-1 text-[13px]">
                            Open in Assist
                            <ArrowUpRight className="size-3.5" aria-hidden />
                          </Link>
                        </div>
                        {(item.to ?? []).length > 0 && (
                          <p className="text-[13px] text-[var(--w-ink-3)]">
                            To: <span className="font-medium text-[var(--w-ink-2)]">{(item.to ?? []).join(", ")}</span>
                          </p>
                        )}
                        <div className="rounded-[10px] bg-[var(--w-well)] px-4 py-3 text-[14.5px] leading-[22px] whitespace-pre-wrap break-words">
                          <Rich text={draftText} />
                        </div>
                        <div className="flex flex-wrap items-center gap-2">
                          <Link href={assistItemHref} prefetch={false} onClick={onClose} className="btn btn-primary btn-sm">Review &amp; send in Assist</Link>
                          <button
                            type="button"
                            className="btn btn-quiet btn-sm"
                            onClick={() => {
                              void navigator.clipboard?.writeText(draftText);
                              setCopiedDraft(true);
                              later(() => setCopiedDraft(false), 1500);
                            }}
                          >
                            {copiedDraft ? <Check className="size-3.5" /> : <Copy className="size-3.5" />}
                            {copiedDraft ? "Copied" : "Copy draft"}
                          </button>
                        </div>
                      </section>
                    )}
                    {afterBlock}
                  </div>
                  <div
                    className="flex shrink-0 items-center justify-between gap-2 border-t border-[var(--w-line)] bg-[var(--w-canvas)] px-6 py-3.5 max-sm:flex-wrap"
                    data-testid="need-sheet-footer"
                  >
                    {needExternalAction && safeHref(needExternalAction.href) && item.action === "approve" ? (
                      <a
                        href={safeHref(needExternalAction.href)!}
                        target="_blank"
                        rel="noopener noreferrer"
                        className="btn btn-primary inline-flex min-w-0 shrink items-center gap-1.5"
                        data-testid="need-footer-open-external"
                      >
                        <span className="truncate">{needExternalAction.label}</span>
                        <ExternalLink className="size-3.5 shrink-0" aria-hidden />
                      </a>
                    ) : (
                      <button
                        type="button"
                        className="btn btn-primary min-w-0 shrink"
                        onClick={() => void handleAssist()}
                        disabled={readOnly || !!act.busy}
                        title={readOnly ? "Read-only while viewing as someone else" : undefined}
                      >
                        <Workflow className="size-4 shrink-0" />
                        <span className="truncate">{act.busy === item.id + "assist" ? "Starting..." : liveJob ? "Run Assist again" : nextStep(item)}</span>
                      </button>
                    )}
                    <span className="flex shrink-0 items-center gap-1.5">
                      <button
                        type="button"
                        className="btn btn-quiet-line"
                        onClick={() => { if (readOnly) return; void act.close(item); onClose(); }}
                        disabled={readOnly || !!act.busy}
                        title={readOnly ? "Read-only while viewing as someone else" : undefined}
                      >
                        <Check className="size-4" />
                        Mark done
                      </button>
                      <button
                        type="button"
                        className="btn btn-quiet-line"
                        onClick={() => { if (readOnly) return; void act.snooze(item); onClose(); }}
                        disabled={readOnly || !!act.busy}
                        title={readOnly ? "Read-only while viewing as someone else" : undefined}
                      >
                        <Clock3 className="size-4" />
                        Tomorrow
                      </button>
                    </span>
                  </div>
                </>
              )}
            </>
          )}
        </Dialog.Content>
      </Dialog.Portal>
    </Dialog.Root>
  );
}
