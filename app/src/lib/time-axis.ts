// One time axis for charts drawn in the browser: points in time order, every month between
// the first and last present. A month with no row is `gap` (null: drawn as a break, never as
// a made-up number); a caller that knows the value is a sum or count passes 0.
// The server draws Ask charts the same way (operator_api/charts.py `_order_and_fill`).

const MONTH = /^(\d{4})-(\d{2})$/;

export interface TimeSeries { name: string; values: (number | null)[] }

export function monthIndex(label: string): number | null {
  const m = MONTH.exec(label.trim());
  if (!m) return null;
  const mo = Number(m[2]);
  return mo >= 1 && mo <= 12 ? Number(m[1]) * 12 + mo - 1 : null;
}

const MAX_FILL = 600;

/** Labels that are all ISO months (YYYY-MM) and not repeated come back sorted and complete;
 *  anything else comes back unchanged. */
export function orderAndFillMonths<S extends TimeSeries>(
  labels: string[],
  series: S[],
  gap: number | null = null,
): { labels: string[]; series: S[]; added: number } {
  const keys = labels.map(monthIndex);
  if (labels.length < 2 || keys.some((k) => k === null) || new Set(keys).size !== keys.length) {
    return { labels, series, added: 0 };
  }
  const at = new Map<number, number>();
  keys.forEach((k, i) => at.set(k as number, i));
  const lo = Math.min(...(keys as number[])), hi = Math.max(...(keys as number[]));
  const span: number[] = [];
  if (hi - lo + 1 <= MAX_FILL) for (let k = lo; k <= hi; k++) span.push(k);
  else span.push(...[...at.keys()].sort((a, b) => a - b));
  const name = (k: number) => `${String(Math.floor(k / 12)).padStart(4, "0")}-${String((k % 12) + 1).padStart(2, "0")}`;
  const outLabels = span.map((k) => (at.has(k) ? labels[at.get(k) as number] : name(k)));
  const outSeries = series.map((s) => ({
    ...s,
    values: span.map((k) => (at.has(k) ? (s.values[at.get(k) as number] ?? null) : gap)),
  }));
  return { labels: outLabels, series: outSeries, added: outLabels.length - labels.length };
}
