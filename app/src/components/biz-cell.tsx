"use client";

import Link from "next/link";
import { prefetchRecordHref } from "@/lib/api";
import { formatDate, formatMoneyCents, formatNumber, money, safeHref } from "@/lib/format";
import { hoverPrefetchProps } from "@/lib/prefetch";
import type { BizCell } from "@/lib/types";

export function Cell({ c, numeric, fixedCents }: { c: BizCell; numeric?: boolean; fixedCents?: boolean }) {
  if (c.hidden) return <span className="text-muted" title="You don't have access to this value">Restricted</span>;
  const text = c.money
    ? fixedCents
      ? formatMoneyCents(c.money.amount, c.money.currency)
      : money(c.money)
    : c.day
      ? formatDate(c.day, { short: true })
      : c.number != null
        ? formatNumber(c.number)
        : c.text ?? "";
  const href = safeHref(c.href);
  const body = href ? (
    <Link
      href={href}
      {...hoverPrefetchProps(`biz-cell:${href}`, () => prefetchRecordHref?.(href))}
      className="text-accent hover:underline"
    >
      {text}
    </Link>
  ) : (
    text
  );
  // why the value reads as it does (each system's own word where they agree, a pilot order...)
  return <span className={numeric ? "tabular-nums" : undefined} title={c.why ?? undefined}>{body}</span>;
}
