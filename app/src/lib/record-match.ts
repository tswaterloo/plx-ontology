/**
 * Exact normalized record-number matching for Ask prose auto-linking and `workbench:open-record`.
 * Ensures external/unmatched references (e.g. `PO4648`, `PO-00194`) never resolve to an unrelated
 * internal record (e.g. `po-4673`) even when backend search returns a fuzzy or alias `match: "exact"`.
 */

const PREFIX_RE = /^(po|so|ao|mo|bc|or|in|inv|qt|cn|cm|dn|dm|task)[-#\s_]*([0-9][a-z0-9-]*)$/i;
const BARE_NUM_RE = /^([0-9]{3,}[a-z0-9]*)$/i;

const PREFIX_TO_TYPES: Record<string, ReadonlySet<string>> = {
  po: new Set(["PurchaseOrder"]),
  so: new Set(["SalesOrder"]),
  or: new Set(["SalesOrder"]),
  ao: new Set(["AssemblyOrder", "ManufacturingOrder"]),
  mo: new Set(["AssemblyOrder", "ManufacturingOrder"]),
  bc: new Set(["Batch", "Lot"]),
  in: new Set(["SalesInvoice", "SupplierInvoice"]),
  inv: new Set(["SalesInvoice", "SupplierInvoice"]),
  qt: new Set(["Quote"]),
};

export interface ParsedRecordCode {
  prefix: string;
  core: string;
  rawNorm: string;
}

function stripLeadingZeros(core: string): string {
  const m = /^0*(\d+)(.*)$/.exec(core);
  if (!m) return core;
  return `${m[1]}${m[2]}`;
}

export function parseRecordCode(raw: string | null | undefined): ParsedRecordCode | null {
  if (!raw) return null;
  const cleaned = raw.replace(/\*\*|__|`/g, "").trim();
  if (!cleaned) return null;

  const pm = PREFIX_RE.exec(cleaned);
  if (pm) {
    const prefix = pm[1].toLowerCase();
    const compactCore = pm[2].replace(/[^a-z0-9]/gi, "").toLowerCase();
    if (!compactCore) return null;
    return {
      prefix,
      core: stripLeadingZeros(compactCore),
      rawNorm: `${prefix}${compactCore}`,
    };
  }

  const compact = cleaned.replace(/[^a-z0-9]/gi, "").toLowerCase();
  if (!compact) return null;
  const bm = BARE_NUM_RE.exec(compact);
  if (bm) {
    return {
      prefix: "",
      core: stripLeadingZeros(bm[1]),
      rawNorm: compact,
    };
  }
  return null;
}

const CROSS_PREFIX_ALIASES: Record<string, readonly string[]> = {
  or: ["so"],
  so: ["or"],
  in: ["inv"],
  inv: ["in"],
};

function addPrefixKeys(keys: Set<string>, prefix: string, core: string) {
  const p = prefix.toLowerCase();
  keys.add(`${p}:${core}`);
  for (const alias of CROSS_PREFIX_ALIASES[p] ?? []) {
    keys.add(`${alias}:${core}`);
  }
}

/** Canonical lookup keys for indexing known resolved records inside an Ask answer. */
export function recordIndexKeys(raw: string | null | undefined): string[] {
  const parsed = parseRecordCode(raw);
  if (!parsed) return [];
  const keys = new Set<string>();
  keys.add(parsed.rawNorm);
  if (parsed.prefix) {
    addPrefixKeys(keys, parsed.prefix, parsed.core);
  } else {
    keys.add(`:${parsed.core}`);
  }
  return [...keys];
}

/** Extract all record-like tokens from a record title/label/handle for indexing. */
const EXTRACT_RECORD_RE = /\b(?:(?:PO|SO|AO|MO|BC|OR|IN|INV|QT|TASK)[-#\s]?\d{3,12}[A-Z]?|\d{4,12})\b/gi;

export function extractRecordKeysFromText(text: string | null | undefined, defaultPrefix?: string): string[] {
  if (!text) return [];
  const out = new Set<string>();
  const direct = parseRecordCode(text);
  if (direct) {
    for (const k of recordIndexKeys(text)) out.add(k);
    if (!direct.prefix && defaultPrefix) {
      addPrefixKeys(out, defaultPrefix, direct.core);
    }
  }
  EXTRACT_RECORD_RE.lastIndex = 0;
  let m: RegExpExecArray | null;
  while ((m = EXTRACT_RECORD_RE.exec(text)) !== null) {
    const parsed = parseRecordCode(m[0]);
    if (!parsed) continue;
    for (const k of recordIndexKeys(m[0])) out.add(k);
    if (!parsed.prefix && defaultPrefix) {
      addPrefixKeys(out, defaultPrefix, parsed.core);
    }
  }
  return [...out];
}

function prefixCompatibleWithType(prefix: string, type?: string | null): boolean {
  if (!prefix || !type) return true;
  const allowed = PREFIX_TO_TYPES[prefix];
  return allowed ? allowed.has(type) : true;
}

function candidateTokensFromLabel(label: string): string[] {
  const tokens: string[] = [];
  const trimmed = label.trim();
  if (!trimmed) return tokens;
  tokens.push(trimmed);
  const words = trimmed.split(/[\s·(),/|]+/).filter(Boolean);
  for (let i = 0; i < words.length; i++) {
    tokens.push(words[i]);
    if (i + 1 < words.length && /^(?:po|so|ao|mo|bc|or|in|inv|qt|task|#)$/i.test(words[i])) {
      tokens.push(`${words[i]} ${words[i + 1]}`);
    }
  }
  return tokens;
}

/**
 * True ONLY when a candidate label genuinely represents the queried record code
 * (ignoring spaces/dashes/leading zeros, never allowing different numbers like PO4648 -> po-4673
 * or conflicting prefixes like PO4648 -> SO-4648).
 */
export function matchesRecordCode(
  candidateLabel: string | null | undefined,
  query: string,
  opts?: { candidateType?: string | null; wantType?: string | null },
): boolean {
  const qParsed = parseRecordCode(query);
  const qRawNorm = query.replace(/[^a-z0-9]/gi, "").toLowerCase();
  if (!qRawNorm) return false;

  const tokens = candidateTokensFromLabel(candidateLabel ?? "");
  for (const tok of tokens) {
    const cParsed = parseRecordCode(tok);
    if (qParsed && cParsed) {
      if (qParsed.core !== cParsed.core) continue;
      if (qParsed.prefix && cParsed.prefix) {
        if (qParsed.prefix === cParsed.prefix) return true;
        // Allow SO <-> OR equivalence (Sage sales orders use OR prefix)
        if (
          (qParsed.prefix === "so" && cParsed.prefix === "or") ||
          (qParsed.prefix === "or" && cParsed.prefix === "so")
        ) {
          return true;
        }
        // Allow IN <-> INV equivalence
        if (
          (qParsed.prefix === "in" && cParsed.prefix === "inv") ||
          (qParsed.prefix === "inv" && cParsed.prefix === "in")
        ) {
          return true;
        }
        continue;
      }
      // One side has a prefix and the other is a bare number (e.g. query "PO4648" vs label "4648" of type PurchaseOrder)
      const activePrefix = qParsed.prefix || cParsed.prefix;
      if (opts?.wantType && opts?.candidateType && opts.candidateType !== opts.wantType) {
        continue;
      }
      if (opts?.candidateType && !prefixCompatibleWithType(activePrefix, opts.candidateType)) {
        continue;
      }
      return true;
    }
    // Non-numeric / named record code exact fallback (e.g. customer code "ROBE11", SKU "FG-901")
    if (!qParsed) {
      const tokNorm = tok.replace(/[^a-z0-9]/gi, "").toLowerCase();
      if (tokNorm === qRawNorm) return true;
    }
  }
  return false;
}

/** Verify a `suggest()` hit genuinely matches the clicked record token before opening it. */
export function suggestionMatchesQuery(
  suggestion: { label?: string | null; type?: string | null; object_id?: string | null },
  query: string,
  wantType?: string,
): boolean {
  if (matchesRecordCode(suggestion.label, query, { candidateType: suggestion.type, wantType })) {
    return true;
  }
  const oid = (suggestion.object_id ?? "").trim();
  if (oid) {
    const tail = oid.split(/[/:]/).pop() ?? "";
    if (tail && !tail.startsWith("{") && matchesRecordCode(tail, query, { candidateType: suggestion.type, wantType })) {
      return true;
    }
  }
  return false;
}
