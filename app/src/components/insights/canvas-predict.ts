/** Lightweight canvas-ID predictor used by /insights/page.tsx before InsightsDashboard & bento-layout load. */
export const BENTO_STORAGE_KEY = "plx.insights.bento.v1";
export const DEFAULT_CANVAS_TILES = 6;
export const MAX_STORED_CANVAS_TILES = 16;

export const PREFERRED_DEFAULT_CANVAS_IDS = [
  "measure_revenue",
  "measure_gross_margin",
  "receivables_to_chase",
  "measure_orders_booked",
  "measure_late_orders",
  "supplier_lead_time",
  "measure_late_purchase_orders",
  "stock_vs_open_orders",
  "approvals_waiting",
] as const;

export const ROLE_CANVAS: { re: RegExp; ids: string[] }[] = [
  { re: /purchas|procure|buyer|supply/, ids: ["measure_late_purchase_orders", "measure_purchases_ordered", "supplier_lead_time", "measure_purchase_orders_placed", "measure_payables_open", "waiting_on_others"] },
  { re: /quality|qa|qc|regulat/, ids: ["measure_batches_on_hold", "measure_batch_reject_rate", "complaints_latest", "measure_batches_rejected", "feedback_topics", "measure_complaints_count"] },
  { re: /sales|customer|service|account/, ids: ["measure_orders_booked", "customers_waiting", "customers_lost", "measure_late_orders", "measure_order_value_booked", "customer_mail"] },
  { re: /production|operations|plant|manufactur|warehouse|shipping/, ids: ["measure_batches_produced", "stock_vs_open_orders", "measure_stock_on_hand", "measure_open_orders", "measure_late_orders", "approvals_waiting"] },
  { re: /financ|accounting|controller|payable|receivable/, ids: ["measure_revenue", "receivables_to_chase", "measure_gross_margin", "measure_payables_open", "measure_receivables_overdue_net", "revenue_this_month_outlook"] },
];

export function predictedCanvasIds(roles?: readonly string[]): string[] {
  if (typeof window !== "undefined") {
    try {
      const raw = window.localStorage.getItem(BENTO_STORAGE_KEY);
      if (raw) {
        const parsed = JSON.parse(raw) as { canvasIds?: unknown };
        if (Array.isArray(parsed?.canvasIds)) {
          const seen = new Set<string>();
          const ids: string[] = [];
          for (const x of parsed.canvasIds) {
            if (typeof x === "string" && x.trim() && !seen.has(x)) {
              seen.add(x);
              ids.push(x);
              if (ids.length >= MAX_STORED_CANVAS_TILES) break;
            }
          }
          return ids;
        }
      }
    } catch {
      // ignore storage errors
    }
  }
  const r = (roles ?? []).map((x) => x.toLowerCase());
  const pick = ROLE_CANVAS.find((p) => r.some((x) => p.re.test(x)));
  if (pick) return pick.ids.slice(0, DEFAULT_CANVAS_TILES);
  return [...PREFERRED_DEFAULT_CANVAS_IDS.slice(0, DEFAULT_CANVAS_TILES)];
}
