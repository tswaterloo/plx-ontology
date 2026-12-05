"use client";

// A purchase order's lifecycle (ordered, sent, acknowledged, the supplier's date, shipped,
// delivered, received, invoiced): each step as a record holds it, as its mail states it (the
// exact words; the original opens) or missing. Below it, the record updates the mail supports:
// "Prepare" makes a prepared change confirmed on its own card in two steps; receipts and AP are
// flags only. "My POs" groups a buyer's open orders by what they wait on.

import Link from "next/link";
import { useCallback, useEffect, useState } from "react";
import { preparePoUpdates, readPath } from "@/lib/api";
import { plainError } from "@/lib/errors";
import { statusWord } from "@/lib/status";
import { formatDate, readable } from "@/lib/format";
import {
  GROUP_LABEL,
  GROUPS,
  STEP_LABEL,
  formatLifecycleDetail,
  formatPoRef,
  sourceOf,
  type GroupKey,
  type LifecycleCitation,
  type LifecyclePo,
  type LifecycleStep,
  type LifecycleUpdate,
  type MyPos,
  type PoLifecycle,
  type StepKey,
} from "@/lib/po-lifecycle";
import { PreparedChanges } from "../prepared-change";
import { EvidenceDrawer } from "../source-chip";
import { Button } from "../ui/button";
import { LoadProblem } from "../ui/notice";

const STATE_WORD: Record<string, string> = { recorded: "In the record", found: "Found in mail", missing: "Missing" };
const FIELD_WORD: Record<string, string> = {
  trackingNumber: "Tracking number",
  shippedAt: "Shipped",
  description: "Comment",
};
const SYSTEM_WORD: Record<string, string> = { portal: "Portal", bc: "Business Central" };

function Cite({ c }: { c: LifecycleCitation }) {
  const [open, setOpen] = useState(false);
  // a record named by its day ("Receipt of 2025-07-18") says that day once, in words
  const label = readable(c.label);
  const day = c.date ? formatDate(c.date, { short: true }) : "";
  const dated = !!c.date && (c.label.includes(c.date.slice(0, 10)) || label.includes(day) || label.includes(formatDate(c.date)));
  return (
    <>
      <button
        type="button"
        onClick={() => setOpen(true)}
        className="max-w-[28ch] truncate text-left text-[12px] text-muted underline decoration-border-strong underline-offset-2 hover:text-fg cursor-pointer"
        title={label}
        data-testid="lifecycle-source"
      >
        {label}
        {c.date && !dated ? `, ${day}` : ""}
      </button>
      <EvidenceDrawer source={sourceOf(c)} open={open} onOpenChange={setOpen} />
    </>
  );
}

/** "3 more files", "1 more message": what the folded citations are, by their own kind. */
export function moreCitations(rest: LifecycleCitation[]): string {
  const n = rest.length;
  const noun = rest.every((c) => c.kind === "attachment") ? "file" : rest.every((c) => c.kind === "email") ? "message" : "source";
  return `${n} more ${noun}${n === 1 ? "" : "s"}`;
}

function StepRow({ st }: { st: LifecycleStep }) {
  const [all, setAll] = useState(false);
  const quote = st.state === "found" ? st.citations.find((c) => c.snippet)?.snippet : null;
  // the first source, the rest folded behind one control (four truncated file links read as noise)
  const shownCites = all ? st.citations : st.citations.slice(0, 1);
  return (
    <li className="grid grid-cols-[8.5rem_7.5rem_1fr] gap-x-3 border-t border-border/60 py-2 text-[13px] leading-5 max-sm:grid-cols-1" data-testid="lifecycle-step" data-state={st.state} data-step={st.step}>
      <span className="font-medium">{STEP_LABEL[st.step as StepKey] ?? st.step}</span>
      <span className={st.state === "missing" ? "text-risk" : "text-muted"}>
        {STATE_WORD[st.state]}
        {st.date ? <span className="block tabular-nums text-fg">{formatDate(st.date)}</span> : null}
      </span>
      <span className="min-w-0">
        <span className={st.state === "missing" ? "text-muted" : ""}>{formatLifecycleDetail(st.detail)}</span>
        {st.state === "found" && st.confidence ? <span className="ml-2 text-[12px] text-muted">{st.confidence} confidence</span> : null}
        {quote ? <span className="block text-[12px] text-muted">“{quote}”</span> : null}
        {st.citations.length ? (
          <span className="mt-0.5 flex flex-wrap gap-x-3 gap-y-0.5">
            {shownCites.map((c, i) => (
              <Cite key={`${c.handle}-${i}`} c={c} />
            ))}
            {st.citations.length > 1 && (
              <button type="button" onClick={() => setAll((v) => !v)} aria-expanded={all} className="text-[12px] font-medium text-muted hover:text-fg cursor-pointer" data-testid="lifecycle-more">
                {all ? "Show fewer" : moreCitations(st.citations.slice(1))}
              </button>
            )}
          </span>
        ) : null}
      </span>
    </li>
  );
}

function changeLine(u: LifecycleUpdate): string {
  return Object.entries(u.change)
    .map(([k, v]) => `${FIELD_WORD[k] ?? k}: ${k === "shippedAt" && typeof v === "string" ? v.slice(0, 10) : String(v)}`)
    .join(" · ");
}

/** One update the mail supports: what it sets and why, its sources, and Prepare (or a flag). */
export function UpdateRow({ u, prepared, onPrepared }: { u: LifecycleUpdate; prepared?: string | null; onPrepared?: (key: string, id: string) => void }) {
  const [busy, setBusy] = useState(false);
  const [error, setError] = useState<string | null>(null);
  const [made, setMade] = useState<string | null>(prepared ?? null);
  const prepare = async () => {
    setBusy(true);
    setError(null);
    try {
      const got = (await preparePoUpdates([u.key])).results[0];
      if (got?.prepared_id) {
        setMade(got.prepared_id);
        onPrepared?.(u.key, got.prepared_id);
      } else setError(got?.error ?? "Not prepared.");
    } catch (e) {
      setError(plainError(e));
    } finally {
      setBusy(false);
    }
  };
  const id = made ?? prepared ?? null;
  return (
    <li className="border-t border-border/60 py-2.5 text-[13px] leading-5" data-testid="lifecycle-update" data-kind={u.kind}>
      <div className="flex flex-wrap items-baseline justify-between gap-x-4 gap-y-1">
        <span className="font-medium">
          <Link href={`/po/${encodeURIComponent(u.po_number)}`} className="hover:underline">
            {u.title}
          </Link>
          <span className="ml-2 text-[12px] font-normal text-muted">{u.supplier}</span>
        </span>
        {u.kind === "flag" ? (
          <span className="text-[12px] text-muted">For receiving or AP to act on; nothing is written</span>
        ) : id ? null : (
          <Button size="sm" variant="secondary" loading={busy} onClick={prepare} data-testid="lifecycle-prepare">
            Prepare
          </Button>
        )}
      </div>
      {u.kind !== "flag" && (
        <p className="text-muted">
          {SYSTEM_WORD[u.system ?? ""] ?? u.system}: {changeLine(u)}
        </p>
      )}
      <p className="text-muted">
        {u.reason}. <span className="text-[12px]">{u.confidence} confidence</span>
      </p>
      <span className="mt-0.5 flex flex-wrap gap-x-3 gap-y-0.5">
        {u.citations.map((c, i) => (
          <Cite key={`${c.handle}-${i}`} c={c} />
        ))}
      </span>
      {error && <p className="mt-1 text-[12px] text-risk">{error}</p>}
      {id && (
        <div className="mt-2">
          <PreparedChanges ids={[id]} />
        </div>
      )}
    </li>
  );
}

/** One PO's lifecycle: its steps and the updates its mail supports. */
export function LifecycleOfPo({ po, showUpdates = true }: { po: LifecyclePo; showUpdates?: boolean }) {
  return (
    <div data-testid="po-lifecycle-item">
      <p className="mb-1 text-[12px] text-muted">
        {formatPoRef(po.po_number)}
        {po.supplier_po_number && po.supplier_po_number !== po.po_number ? ` (${po.supplier_po_number})` : ""} · {po.supplier} · {statusWord(po.status)}
      </p>
      <ol>
        {po.steps.map((st, i) => (
          <StepRow key={`${st.step}-${i}`} st={st} />
        ))}
      </ol>
      {showUpdates && po.updates.length > 0 && (
        <div className="mt-3">
          <h3 className="text-[12px] font-medium text-muted">What the mail says that the records do not</h3>
          <ul>
            {po.updates.map((u) => (
              <UpdateRow key={u.key} u={u} />
            ))}
          </ul>
        </div>
      )}
    </div>
  );
}

/** The lifecycle of the PO(s) a number names, read once per page (`custodyExtra` draws it on the rail). */
/**
 * The lifecycle of the POs carrying `poNumber` that `own` keeps: a number repeats across
 * suppliers and systems (PO100439 is an Actera order and an MMP International draft), so a
 * record page keeps only its own order's, never another's steps on its custody line.
 */
import { usePoLifecycle, type PoLifecycleIdentity } from "./use-po-lifecycle";
export { usePoLifecycle, type PoLifecycleIdentity };

function NotRead({ status }: { status: string }) {
  if (status === "ok") return null;
  return (
    <p className="mb-2 text-[12px] text-risk" role="status" data-testid="lifecycle-not-read">
      Steps from mail are not shown: {status.replace(/^[a-z_]+:\s*/, "")}.
    </p>
  );
}

/** The record page's lifecycle card (the PO, or each PO sharing its number, never merged). */
export function PoLifecycleCard({ state }: { state: ReturnType<typeof usePoLifecycle> }) {
  const { data, error, retry } = state;
  if (error) return <LoadProblem message={error} onRetry={retry} />;
  if (!data) return <p className="text-[12px] text-muted">Reading the order's lifecycle...</p>;
  if (!data.items.length) return null;
  return (
    <section aria-label="Lifecycle" data-testid="po-lifecycle">
      <h2 className="mb-2 text-[12px] font-medium leading-4 text-muted">Lifecycle</h2>
      <NotRead status={data.events_status} />
      <div className="space-y-5">
        {data.items.map((po) => (
          <LifecycleOfPo key={po.po_handle} po={po} />
        ))}
      </div>
    </section>
  );
}

function PoLine({ po, group }: { po: LifecyclePo; group: GroupKey }) {
  const [open, setOpen] = useState(false);
  const step = (k: string) => po.steps.find((s) => s.step === k);
  const why =
    group === "past_eta"
      ? `Supplier date ${formatDate(po.eta_date)}`
      : group === "awaiting_ack"
        ? `Ordered ${formatDate(po.order_date)}`
        : group === "delivered_no_receipt"
          ? `Delivered ${formatDate(step("delivered")?.date)}`
          : `Invoiced ${formatDate(step("invoiced")?.date)}`;
  return (
    <li className="border-t border-border/60 py-2 text-[13px]" data-testid="my-po">
      <div className="flex flex-wrap items-baseline gap-x-3">
        <Link href={po.open_url} className="font-medium hover:underline">
          {formatPoRef(po.po_number)}
        </Link>
        <span className="text-muted">{po.supplier}</span>
        <span className="tabular-nums">{why}</span>
        <button type="button" onClick={() => setOpen((o) => !o)} className="ml-auto text-[12px] text-muted underline decoration-border-strong underline-offset-2 hover:text-fg cursor-pointer" aria-expanded={open}>
          {open ? "Hide steps" : "Steps"}
        </button>
      </div>
      {open && (
        <div className="mt-2">
          <LifecycleOfPo po={po} showUpdates={false} />
        </div>
      )}
    </li>
  );
}

const PAGE = 25;

function Group({ k, items }: { k: GroupKey; items: LifecyclePo[] }) {
  const [shown, setShown] = useState(PAGE);
  return (
    <section aria-label={GROUP_LABEL[k]} data-testid={`my-pos-${k}`}>
      <h3 className="text-[13px] font-medium">
        {GROUP_LABEL[k]} <span className="text-muted tabular-nums">{items.length}</span>
      </h3>
      {items.length === 0 ? (
        <p className="py-2 text-[12px] text-muted">None.</p>
      ) : (
        <ul>
          {items.slice(0, shown).map((po) => (
            <PoLine key={po.po_handle} po={po} group={k} />
          ))}
        </ul>
      )}
      {items.length > shown && (
        <button type="button" onClick={() => setShown(items.length)} className="mt-1 text-[12px] text-muted underline underline-offset-2 hover:text-fg cursor-pointer">
          Show all {items.length}
        </button>
      )}
    </section>
  );
}

/** Ross's view: his open POs by what they wait on, and one review list of the updates the mail supports. */
export function MyPosView() {
  const [scope, setScope] = useState<"mine" | "all">("mine");
  const [data, setData] = useState<MyPos | null>(null);
  const [error, setError] = useState<string | null>(null);
  const [n, setN] = useState(0);
  const [prepared, setPrepared] = useState<Record<string, string>>({});
  const [batch, setBatch] = useState<{ busy: boolean; errors: string[] }>({ busy: false, errors: [] });
  useEffect(() => {
    const ctl = new AbortController();
    setData(null);
    setError(null);
    readPath<MyPos>(`/api/po/mine?scope=${scope}`, ctl.signal)
      .then((d) => {
        if (ctl.signal.aborted) return;
        if (!d || !Array.isArray(d.updates) || !d.groups) setError("Your purchase orders came back in a form this page cannot read.");
        else setData(d);
      })
      .catch((e) => !ctl.signal.aborted && setError(plainError(e)));
    return () => ctl.abort();
  }, [scope, n]);
  const writes = (data?.updates ?? []).filter((u) => u.kind !== "flag");
  const flags = (data?.updates ?? []).filter((u) => u.kind === "flag");
  const open = writes.filter((u) => !prepared[u.key]);
  const pos = new Set(writes.map((u) => u.po_number)).size;
  const prepareAll = async () => {
    setBatch({ busy: true, errors: [] });
    const errors: string[] = [];
    const got: Record<string, string> = {};
    // the server prepares at most 50 per request: every one is asked for, in turn
    for (let i = 0; i < open.length; i += 50) {
      try {
        const res = await preparePoUpdates(open.slice(i, i + 50).map((u) => u.key));
        for (const r of res.results) {
          if (r.prepared_id) got[r.key] = r.prepared_id;
          else errors.push(`${writes.find((u) => u.key === r.key)?.title ?? r.key}: ${r.error ?? "not prepared"}`);
        }
      } catch (e) {
        errors.push(plainError(e));
      }
    }
    setPrepared((p) => ({ ...p, ...got }));
    setBatch({ busy: false, errors });
  };
  return (
    <div className="space-y-6" data-testid="my-pos">
      <div className="flex flex-wrap items-center gap-3">
        <div className="inline-flex rounded-md border border-border p-0.5" role="tablist" aria-label="Whose POs">
          {(["mine", "all"] as const).map((s) => (
            <button
              key={s}
              type="button"
              role="tab"
              aria-selected={scope === s}
              onClick={() => setScope(s)}
              className={`rounded px-2.5 py-1 text-[12px] cursor-pointer ${scope === s ? "bg-accent-soft text-accent" : "text-muted hover:text-fg"}`}
            >
              {s === "mine" ? "Mine" : "All I can see"}
            </button>
          ))}
        </div>
        {data && (
          <span className="text-[12px] text-muted">
            {data.evaluated} open orders read, as of {formatDate(data.as_of)}. Yours: their mail is in your mailbox.
          </span>
        )}
      </div>
      {error && <LoadProblem message={error} onRetry={() => setN((x) => x + 1)} />}
      {!data && !error && <p className="text-[12px] text-muted">Reading your purchase orders...</p>}
      {data && (
        <>
          <NotRead status={data.events_status} />
          {scope === "mine" &&
            data.evaluated > 0 &&
            Object.values(data.counts ?? {}).every((c) => c === 0) &&
            writes.length === 0 &&
            flags.length === 0 && (
              <div
                className="flex flex-wrap items-center justify-between gap-3 rounded-lg border border-border bg-surface px-4 py-3 text-[13px]"
                data-testid="my-pos-empty-switch"
              >
                <span className="text-muted">
                  No open PO emails matched your personal mailbox in the {data.evaluated} evaluated orders.
                </span>
                <Button size="sm" variant="secondary" onClick={() => setScope("all")}>
                  Show all I can see
                </Button>
              </div>
            )}
          <section aria-label="Updates to review" data-testid="my-pos-updates">
            <div className="flex flex-wrap items-baseline justify-between gap-3">
              <h2 className="text-[15px] font-semibold">
                {pos === 0 ? "No record updates found in mail" : `${pos} PO${pos === 1 ? " has" : "s have"} dates or tracking in mail but not in the system`}
              </h2>
              {open.length > 1 && (
                <Button size="sm" loading={batch.busy} onClick={prepareAll} data-testid="lifecycle-prepare-all">
                  Prepare all {open.length}
                </Button>
              )}
            </div>
            <p className="text-[12px] text-muted">Preparing reads each record from its system as you and shows before and after; nothing is written until you confirm each one.</p>
            {batch.errors.length > 0 && (
              <ul className="mt-1 text-[12px] text-risk">
                {batch.errors.map((e) => (
                  <li key={e}>{e}</li>
                ))}
              </ul>
            )}
            <ul>
              {writes.map((u) => (
                <UpdateRow key={u.key} u={u} prepared={prepared[u.key]} onPrepared={(k, id) => setPrepared((p) => ({ ...p, [k]: id }))} />
              ))}
            </ul>
          </section>
          {flags.length > 0 && (
            <section aria-label="Flags" data-testid="my-pos-flags">
              <h2 className="text-[15px] font-semibold">Receipts and AP to chase</h2>
              <ul>
                {flags.map((u) => (
                  <UpdateRow key={u.key} u={u} />
                ))}
              </ul>
            </section>
          )}
          <div className="grid gap-6 lg:grid-cols-2">
            {GROUPS.map((k) => (
              <Group key={k} k={k} items={data.groups[k] ?? []} />
            ))}
          </div>
        </>
      )}
    </div>
  );
}
