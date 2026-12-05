// How an answer's working reads to people: the conditions of a read in the server's plain
// words (``work.said``, operator_api.ask_queries.worded), never a statement's text.

/** A further condition the server could not put in words ("a further condition on ...
 * (the exact rule is in the statement)"): counted, never shown as a phrase. */
const UNSAID_RE = /^a further condition\b/i;

/** The conditions of one read as the end of a sentence, in the server's plain words
 * (``work.said``): " where document date on or after 1 Jan 2025 and supplier code is
 * BLAN01", the ones it could not word counted (" and 2 more conditions"), or " with 2
 * conditions" when none could be worded; "" for none. Never a statement's text. */
export function conditionsClause(said: readonly string[] | null | undefined): string {
  const all = [...new Set((said ?? []).map((x) => x.trim()).filter(Boolean))];
  const plain = all.filter((x) => !UNSAID_RE.test(x));
  const unsaid = all.length - plain.length;
  if (plain.length === 0) {
    return unsaid === 0 ? "" : unsaid === 1 ? " with one condition" : ` with ${unsaid} conditions`;
  }
  const parts = [...plain];
  if (unsaid > 0) parts.push(unsaid === 1 ? "one more condition" : `${unsaid} more conditions`);
  const joined = parts.length === 1 ? parts[0] : `${parts.slice(0, -1).join(", ")} and ${parts[parts.length - 1]}`;
  return ` where ${joined}`;
}

/** A clause as its own line: " where x" -> "Where x." */
export function sentence(clause: string): string {
  const t = clause.trim();
  if (!t) return "";
  return `${t[0].toUpperCase()}${t.slice(1)}${/[.!?]$/.test(t) ? "" : "."}`;
}

/** The windows the server's words put a read in ("invoice date from 1 Oct 2026 to 31 Oct
 * 2026", "order date in the last 365 days"): ``worded``'s own date templates, nothing else. */
const WINDOW_RE = /\b(?:in the last \d*\s*\w+|from \d{1,2} \w{3} \d{4} to \d{1,2} \w{3} \d{4}|on or after \d{1,2} \w{3} \d{4}|up to \d{1,2} \w{3} \d{4})$/;
export function windowsOf(said: readonly string[] | null | undefined): string[] {
  return [...new Set((said ?? []).filter((x) => WINDOW_RE.test(x.trim())).map((x) => x.trim()))];
}

/** "a, b and c" */
export function listed(names: readonly string[]): string {
  if (names.length <= 1) return names.join("");
  return `${names.slice(0, -1).join(", ")} and ${names[names.length - 1]}`;
}

let currencyCodes: Set<string> | null = null;
function isCurrencyCode(code: string): boolean {
  if (!currencyCodes) {
    try {
      const list = (Intl as unknown as { supportedValuesOf?: (k: string) => string[] }).supportedValuesOf?.("currency") ?? [];
      currencyCodes = new Set(list.length ? list : ["CAD", "USD", "EUR", "GBP", "MXN", "CNY", "JPY", "AUD", "CHF", "INR"]);
    } catch {
      currencyCodes = new Set(["CAD", "USD", "EUR", "GBP", "MXN", "CNY", "JPY", "AUD", "CHF", "INR"]);
    }
  }
  return currencyCodes.has(code);
}

const CURRENCY_SUFFIX_RE = /\s*\(([A-Z]{3})\)\s*$/;

/** A party's name as people say it: a trailing ISO currency code its system appends ("P.R.
 * Resources (CAD)", a Sage vendor naming habit) is dropped, unless the names shown beside it
 * would then read the same (two accounts of one supplier in two currencies keep theirs). The
 * currency stays its own field; nothing else in a name changes. */
export function displayNames(names: readonly string[]): string[] {
  const bare = names.map((n) => {
    const m = CURRENCY_SUFFIX_RE.exec(String(n ?? ""));
    return m && isCurrencyCode(m[1]) ? String(n).slice(0, m.index) : String(n ?? "");
  });
  const seen = new Map<string, number>();
  for (const b of bare) seen.set(b.toLowerCase(), (seen.get(b.toLowerCase()) ?? 0) + 1);
  return bare.map((b, i) => ((seen.get(b.toLowerCase()) ?? 0) > 1 && b !== names[i] ? String(names[i]) : b));
}
