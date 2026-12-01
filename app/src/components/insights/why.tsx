"use client";

import { Fragment, useEffect, useRef, useState } from "react";
import { streamWhy, type WhyRank, type WhyStep } from "@/lib/api";
import { plainError } from "@/lib/errors";
import { onSessionReset } from "@/lib/session-cache";
import { viewingAs } from "@/lib/view-as";

const WHY_CACHE_MS = 60_000;
const whyStepsCache = new Map<string, { at: number; steps: WhyStep[] }>();
const whyPartsCache = new Map<string, { at: number; step: WhyStep }>();

export function clearWhyCache(): void {
  whyStepsCache.clear();
  whyPartsCache.clear();
}
onSessionReset(clearWhyCache);

function whyScopeKey(id: string): string {
  const v = viewingAs()?.key ?? "";
  return v ? `${v}::${id}` : id;
}

function readCachedSteps(id: string): WhyStep[] | null {
  const key = whyScopeKey(id);
  const hit = whyStepsCache.get(key);
  if (!hit) return null;
  if (Date.now() - hit.at > WHY_CACHE_MS) {
    whyStepsCache.delete(key);
    return null;
  }
  return hit.steps;
}

function readCachedParts(id: string): Record<string, WhyStep> {
  const prefix = `${whyScopeKey(id)}::`;
  const now = Date.now();
  const out: Record<string, WhyStep> = {};
  for (const [k, v] of whyPartsCache) {
    if (!k.startsWith(prefix)) continue;
    if (now - v.at > WHY_CACHE_MS) {
      whyPartsCache.delete(k);
      continue;
    }
    out[k.slice(prefix.length)] = v.step;
  }
  return out;
}

const link = "text-[12px] text-accent underline-offset-2 hover:underline cursor-pointer disabled:cursor-default disabled:opacity-50";

/** Canonical key so alias dimensions like `customer` and `customer_party` deduplicate cleanly. */
function canonicalDimensionKey(dim: string | null | undefined): string {
  return String(dim ?? "").trim().toLowerCase().replace(/_(party|name|id|code)$/, "");
}

/** Human-friendly label for underscored/party dimensions (`customer_party` -> `Customer`, `status` -> `Status`). */
export function formatWhyDimension(dim: string | null | undefined): string {
  const clean = String(dim ?? "").trim();
  if (!clean) return clean;
  if (/^customer_party$/i.test(clean)) return "Customer";
  if (/^supplier_party$/i.test(clean)) return "Supplier";
  const words = clean.replace(/_party$/i, "").replace(/_/g, " ").trim();
  return words ? words[0].toUpperCase() + words.slice(1) : clean;
}

/** Human-friendly part label replacing internal null/unreadable placeholders. */
function formatWhyPart(part: string | null | undefined): string {
  const s = String(part ?? "").trim();
  if (!s || /^(?:none readable|\(none\)|null|n\/a)$/i.test(s)) return "Unspecified";
  return s;
}

/** Clean raw internal dimension keys, null-bucket fragments, and unreadable placeholders in summary sentences. */
function cleanWhyText(text: string): string {
  return text
    .replace(/;\s*None now against None before(?:,\s*a change of 0)?/gi, "")
    .replace(/\bNone now against None before(?:,\s*a change of 0)?(?:;\s*)?/gi, "")
    .replace(/\bnone readable\b/gi, "Unspecified")
    .replace(/\b([a-z]+_[a-z_]+)\b/g, (m) => formatWhyDimension(m).toLowerCase());
}

/** Format raw numeric change or percent strings with thousand separators and clean precision. */
function formatWhyNumber(raw: string | null | undefined, suffix = ""): string {
  if (raw === null || raw === undefined) return "";
  const s = String(raw).trim();
  if (!s) return "";
  if (!/^-?\d+(?:\.\d+)?$/.test(s)) return suffix ? `${s}${suffix}` : s;
  const n = Number(s);
  if (!Number.isFinite(n)) return suffix ? `${s}${suffix}` : s;
  const hasDecimal = s.includes(".");
  const formatted = n.toLocaleString("en-US", {
    minimumFractionDigits: suffix === "%" ? (hasDecimal ? 1 : 0) : hasDecimal && Math.abs(n) >= 100 ? 2 : 0,
    maximumFractionDigits: suffix === "%" ? 1 : 2,
  });
  return `${formatted}${suffix}`;
}

function parseWhyMagnitude(raw: string | null | undefined): number {
  if (raw === null || raw === undefined) return 0;
  const n = Number(String(raw).trim());
  return Number.isFinite(n) ? Math.abs(n) : 0;
}

function isUnspecifiedPart(part: string | null | undefined): boolean {
  const s = String(part ?? "").trim();
  return !s || /^(?:none readable|\(none\)|null|n\/a|unspecified)$/i.test(s);
}

const CURRENCY_KEY = /(?:^|_)(?:currency|ccy)$/i;

export function rowCurrency(r: WhyRank, fallbackCurrency?: string | null): string | null {
  for (const [k, v] of Object.entries(r)) {
    if (!CURRENCY_KEY.test(k)) continue;
    const code = String(v ?? "").trim().toUpperCase();
    if (/^[A-Z]{3}$/.test(code)) return code;
  }
  if (fallbackCurrency && /^[A-Z]{3}$/.test(fallbackCurrency.trim().toUpperCase())) {
    return fallbackCurrency.trim().toUpperCase();
  }
  return null;
}

/**
 * Deduplicate identical/alias dimensions (e.g. `customer` + `customer_party`, or repeated `item_code`
 * rows across empty/zero-change currency slices) and always rank real non-zero drivers ahead of
 * `0`-change `Unspecified` rows.
 */
export function dedupeWhyRanking(ranking: readonly WhyRank[]): WhyRank[] {
  const parseNum = (raw: string | number | null | undefined): number => {
    if (raw === null || raw === undefined) return NaN;
    const n = Number(String(raw).trim().replace(/%$/, ""));
    return Number.isFinite(n) ? n : NaN;
  };
  const ranked = ranking.map((r, idx) => {
    const parts = parseNum(r.parts);
    const sharePct = Math.abs(parseNum(r.top_share_of_change_pct));
    const concPct = Math.abs(parseNum(r.concentration_pct));
    const unspec = isUnspecifiedPart(r.top_part);
    const singleBucket =
      (Number.isFinite(parts) && parts <= 1) ||
      (Number.isFinite(concPct) && concPct > 95) ||
      (Number.isFinite(sharePct) && sharePct > 95 && ((Number.isFinite(parts) && parts <= 2) || unspec));
    return {
      r,
      idx,
      mag: parseWhyMagnitude(r.top_change),
      unspec,
      singleBucket,
    };
  });
  const hasRealDriver = ranked.some((x) => x.mag > 0);
  const hasInformativeDriver = ranked.some((x) => x.mag > 0 && !x.unspec && !x.singleBucket);
  // Filter out 0-change Unspecified rows and useless >95% single-bucket / Unspecified dimensions
  // whenever real informative drivers exist.
  const candidates = hasInformativeDriver
    ? ranked.filter((x) => !x.singleBucket && !x.unspec && x.mag > 0)
    : hasRealDriver
      ? ranked.filter((x) => !(x.mag === 0 && x.unspec))
      : ranked;
  // Rank real non-zero drivers ahead of any remaining 0-change rows, preserving original order within tier
  candidates.sort((a, b) => {
    const aReal = a.mag > 0 ? 0 : 1;
    const bReal = b.mag > 0 ? 0 : 1;
    if (aReal !== bReal) return aReal - bReal;
    if (a.unspec !== b.unspec) return a.unspec ? 1 : -1;
    return a.idx - b.idx;
  });

  const seen = new Map<string, number>();
  const out: WhyRank[] = [];
  for (const { r, mag } of candidates) {
    const canon = canonicalDimensionKey(r.dimension);
    const prevIdx = seen.get(canon);
    if (prevIdx === undefined) {
      seen.set(canon, out.length);
      out.push(r);
      continue;
    }
    const prev = out[prevIdx];
    const prevMag = parseWhyMagnitude(prev.top_change);
    const prevIsAlias = /_party$/i.test(prev.dimension ?? "");
    const curIsAlias = /_party$/i.test(r.dimension ?? "");
    // Always keep the higher-impact non-zero entry; on ties prefer the non-`_party` key
    if (mag > prevMag || (mag === prevMag && prevIsAlias && !curIsAlias)) {
      out[prevIdx] = r;
    }
  }
  return out;
}

/**
 * "Why did this change?" on a measure tile: the steps appear as each is read (the change, which dimension holds it,
 * that dimension's parts), each with the best answer so far. "Answer now" stops reading and keeps that answer: it is
 * true after every step, so stopping early never leaves a guess.
 */
export function WhyDidItChange({
  id,
  testId,
  autoStart = false,
  currency = null,
}: {
  id: string;
  testId: string;
  autoStart?: boolean;
  currency?: string | null;
}) {
  const [steps, setSteps] = useState<WhyStep[]>(() => readCachedSteps(id) ?? []);
  const [state, setState] = useState<"idle" | "reading" | "stopped" | "done">(() => (readCachedSteps(id)?.length ? "done" : "idle"));
  const [error, setError] = useState<string | null>(null);
  const ctl = useRef<AbortController | null>(null);
  const startedAuto = useRef(false);
  const start = () => {
    ctl.current?.abort();
    const c = new AbortController();
    ctl.current = c;
    const collected: WhyStep[] = [];
    setSteps([]);
    setError(null);
    setState("reading");
    streamWhy(
      id,
      (s) => {
        collected.push(s);
        setSteps((all) => [...all, s]);
      },
      c.signal,
    ).then(
      () => {
        if (c.signal.aborted) return;
        if (collected.length > 0 && !collected.some((s) => s.error)) {
          whyStepsCache.set(whyScopeKey(id), { at: Date.now(), steps: collected });
        }
        setState("done");
      },
      (e) => {
        if (c.signal.aborted) return;
        setError(plainError(e));
        setState("done");
      },
    );
  };
  useEffect(() => {
    const cached = readCachedSteps(id);
    if (cached?.length) {
      setSteps(cached);
      setState("done");
      setError(null);
      setParts(readCachedParts(id));
      startedAuto.current = true;
    } else if (autoStart && !startedAuto.current) {
      startedAuto.current = true;
      start();
    }
    return () => {
      ctl.current?.abort();
    };
    // eslint-disable-next-line react-hooks/exhaustive-deps
  }, [autoStart, id]);
  const stop = () => {
    ctl.current?.abort();
    setState("stopped");
  };
  const [parts, setParts] = useState<Record<string, WhyStep | "reading">>(() => readCachedParts(id));
  const drill = (dimension: string) => {
    const cacheKey = `${whyScopeKey(id)}::${dimension}`;
    const hit = whyPartsCache.get(cacheKey);
    if (hit && Date.now() - hit.at <= WHY_CACHE_MS) {
      setParts((p) => ({ ...p, [dimension]: hit.step }));
      return;
    }
    setParts((p) => ({ ...p, [dimension]: "reading" }));
    streamWhy(
      id,
      (s) => {
        if (!s.error) {
          whyPartsCache.set(cacheKey, { at: Date.now(), step: s });
        }
        setParts((p) => ({ ...p, [dimension]: s }));
      },
      undefined,
      { drill: dimension },
    ).catch((e) =>
      setParts((p) => ({ ...p, [dimension]: { step: 1, of: 1, says: dimension, answer: "", error: { code: "failed", message: plainError(e), status: 0 } } })));
  };
  const last = steps[steps.length - 1];
  const failed = steps.find((s) => s.error);
  return (
    <div className="space-y-1 text-[13px]" data-testid={testId}>
      {state === "idle" && <button type="button" className={link} onClick={start}>Why did this change?</button>}
      {state === "reading" && <button type="button" className={link} onClick={stop}>Answer now</button>}
      {state !== "idle" && state !== "reading" && <button type="button" className={link} onClick={start}>Read again</button>}
      {steps.map((s) => (
        <p key={s.step} className="text-muted" data-testid={`${testId}-step-${s.step}`}>
          Step {s.step} of {s.of}: {cleanWhyText(s.says)}{s.error ? ` could not be read (${s.error.message ?? s.error.code})` : ""}
        </p>
      ))}
      {steps.map((s) => {
        if (!s.ranking) return null;
        const rows = dedupeWhyRanking(s.ranking);
        return (
          <div key={`rank-${s.step}`} className="w-full max-w-full overflow-x-auto rounded-md border border-border/70">
            <table className="w-full table-auto border-collapse text-[11.5px]" data-testid={`${testId}-ranking`}>
              <thead>
                <tr className="border-b border-border bg-surface/60 text-left text-muted">
                  <th className="px-3 py-2 font-medium whitespace-nowrap">Dimension</th>
                  <th className="px-2 py-2 font-medium">Biggest part</th>
                  <th className="px-2 py-2 text-right font-medium whitespace-nowrap">Change</th>
                  <th className="pl-1.5 pr-2.5 py-2 text-right font-medium whitespace-nowrap">Breakdown</th>
                </tr>
              </thead>
              <tbody className="divide-y divide-border/60">
                {rows.map((r: WhyRank, i) => {
                  const key = `${r.dimension}`;
                  const got = rows.findIndex((x) => x.dimension === r.dimension) === i ? parts[key] : undefined;
                  const ccy = rowCurrency(r, currency);
                  const changeText = formatWhyNumber(r.top_change);
                  const shareText = r.top_share_of_change_pct == null ? "" : formatWhyNumber(r.top_share_of_change_pct, "%");
                  const halfText = r.parts_for_half == null ? "" : `${r.parts_for_half}/${r.parts}`;
                  const subMeta = [shareText, halfText].filter(Boolean).join(" · ");
                  return (
                    <Fragment key={`${key}-${i}`}>
                      <tr className="hover:bg-hover/40">
                        <td className="px-3 py-2 font-medium text-fg whitespace-nowrap">{formatWhyDimension(r.dimension)}</td>
                        <td className="max-w-[130px] break-words px-2 py-2 text-fg">{formatWhyPart(r.top_part)}</td>
                        <td className="px-2 py-2 text-right tabular-nums">
                          <div className="whitespace-nowrap font-medium text-fg">
                            {changeText ? (ccy ? `${changeText} ${ccy}` : changeText) : ""}
                          </div>
                          {subMeta && (
                            <div className="whitespace-nowrap text-[10.5px] text-muted">{subMeta}</div>
                          )}
                        </td>
                        <td className="pl-1.5 pr-2.5 py-2 text-right whitespace-nowrap">
                          <button type="button" className={`${link} shrink-0 whitespace-nowrap text-right`} onClick={() => drill(key)}>Breakdown</button>
                        </td>
                      </tr>
                      {got && (
                        <tr data-testid={`${testId}-parts-${key}`}>
                          <td colSpan={4} className="bg-surface/30 px-2.5 py-2 text-muted">
                            {got === "reading" ? "Reading" : got.error ? `Could not be read (${got.error.message ?? got.error.code})` : (
                              <div className="overflow-x-auto">
                                <table className="w-full border-collapse text-[11.5px]">
                                  <thead>
                                    <tr className="border-b border-border/60 text-left">
                                      {(got.columns ?? []).map((c) => (
                                        <th key={c} className="px-2 py-1.5 font-medium">{formatWhyDimension(c)}</th>
                                      ))}
                                    </tr>
                                  </thead>
                                  <tbody className="divide-y divide-border/40">
                                    {(got.rows ?? []).map((row, j) => (
                                      <tr key={j}>
                                        {row.map((c, k) => {
                                          const isNum = c !== null && c !== undefined && /^-?\d+(?:\.\d+)?$/.test(String(c).trim());
                                          return (
                                            <td key={k} className={isNum ? "px-2 py-1.5 text-right tabular-nums whitespace-nowrap" : "px-2 py-1.5 break-words"}>
                                              {isNum ? formatWhyNumber(String(c)) : formatWhyPart(c)}
                                            </td>
                                          );
                                        })}
                                      </tr>
                                    ))}
                                  </tbody>
                                </table>
                              </div>
                            )}
                          </td>
                        </tr>
                      )}
                    </Fragment>
                  );
                })}
              </tbody>
            </table>
          </div>
        );
      })}
      {state === "reading" && <p className="text-muted">Reading</p>}
      {last?.answer && (
        <p className="break-words leading-5" data-testid={`${testId}-answer`}>
          {state === "reading" ? "So far: " : state === "stopped" ? "Answer so far: " : ""}{cleanWhyText(last.answer)}
        </p>
      )}
      {failed && last?.answer ? <p className="text-muted">It stopped at step {failed.step}; the answer above is what was read before it.</p> : null}
      {error && <p className="text-late" role="alert">{error}</p>}
    </div>
  );
}
