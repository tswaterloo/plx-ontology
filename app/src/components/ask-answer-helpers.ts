import { isHiddenColumn, isIdColumn } from "@/components/answer-format";
import { formatDate, plural } from "@/lib/format";
import { splitTables } from "@/lib/markdown";
import { extractRecordKeysFromText } from "@/lib/record-match";
import type { Answer } from "@/lib/types";
import type { AnswerContext } from "@/components/answer-context";

const INTERNAL_ERP_SYSTEMS = new Set(["BC", "Portal", "Sage", "FileMaker", "MC"]);
const TYPE_TO_PREFIX: Record<string, string> = {
  PurchaseOrder: "po",
  SalesOrder: "so",
  AssemblyOrder: "ao",
  ManufacturingOrder: "mo",
  Batch: "bc",
  SalesInvoice: "inv",
  SupplierInvoice: "inv",
  Quote: "qt",
};

/**
 * Collect normalized record codes strictly from resolved internal ERP records cited by an Answer
 * (subjects, internal ERP evidence/fact sources, and ERP SQL table ID columns). External POs or
 * references mentioned only in emails/spreadsheets are excluded so prose never auto-links dead refs.
 */
export function knownAnswerRecords(
  answer: Answer | undefined,
  priorEvidence?: NonNullable<Answer["evidence"]>,
  priorRecords?: ReadonlySet<string>,
): ReadonlySet<string> | undefined {
  if (!answer) return undefined;
  const out = new Set<string>(priorRecords ?? []);
  const addText = (text: string | null | undefined, defaultPrefix?: string) => {
    for (const k of extractRecordKeysFromText(text, defaultPrefix)) out.add(k);
  };
  for (const s of answer.subjects ?? []) {
    const pfx = TYPE_TO_PREFIX[s.type];
    addText(s.label, pfx);
    addText(s.object_id, pfx);
  }
  for (const ev of [...(answer.evidence ?? []), ...(priorEvidence ?? [])]) {
    if (!INTERNAL_ERP_SYSTEMS.has(ev.system)) continue;
    addText(ev.title);
    addText(ev.handle);
  }
  for (const f of answer.facts ?? []) {
    for (const src of f.sources ?? []) {
      if (!INTERNAL_ERP_SYSTEMS.has(src.system)) continue;
      addText(src.label);
      addText(src.handle);
    }
  }
  for (const c of answer.cited ?? []) {
    if (c.about === "mail, Teams and documents" && !c.query) continue;
    const cols = c.columns ?? [];
    for (let j = 0; j < cols.length; j++) {
      const col = cols[j];
      if (!isIdColumn(col)) continue;
      const low = col.toLowerCase().replace(/_/g, " ");
      const pfx = /\bpo\b|purchase/.test(low)
        ? "po"
        : /\bso\b|sales/.test(low)
          ? "so"
          : /\bao\b|assembly/.test(low)
            ? "ao"
            : /\bbatch\b|\blot\b/.test(low)
              ? "bc"
              : /\binvoice\b|\binv\b/.test(low)
                ? "inv"
                : undefined;
      for (const row of c.rows ?? []) {
        const val = row[j];
        if (val != null && String(val).trim()) addText(String(val), pfx);
      }
    }
  }
  return out;
}

export type AskChart = NonNullable<Answer["charts"]>[number];
export type ChartSpec = NonNullable<AskChart["spec"]>;
export type Cited = NonNullable<Answer["cited"]>[number];

export interface CanvasArtifact {
  id: string;
  /** ``context``: the answer's own panel (a source, a figure, How I got this, a made item) */
  kind: "chart" | "table" | "document" | "context";
  title: string;
  subtitle: string;
  question: string;
  charts?: AskChart[];
  table?: {
    head: string[];
    rows: (string | null)[][];
    sql?: string | null;
    asOf?: string | null;
    totalRows?: number | null;
    truncated?: boolean;
  };
  documents?: NonNullable<Answer["documents"]>;
  cited?: Cited[];
  summary?: string;
  context?: AnswerContext;
}

/** Pure: the turn is the simple Ask's (its answer carries ``cited``, or its words streamed whole). */
export function isSimple(turn: { answer?: Answer | null; simple?: boolean }): boolean {
  return turn.answer ? turn.answer.cited != null : !!turn.simple;
}

/** Pure: build a valid ChartSpec payload for POST /api/insights when pinning a chart. */
export function pinChartSpec(chart: AskChart): ChartSpec | undefined {
  if (chart.spec) return chart.spec;
  const rawSeries = chart.series.length > 0 ? chart.series : (chart.panels?.[0]?.series ?? []);
  const y = rawSeries.map((s) => s.name).filter(Boolean);
  if (y.length === 0) return undefined;
  const rawKind = chart.kind as string;
  const isStacked = rawKind === "stacked_bar";
  const kind = (isStacked ? "bar" : chart.kind) as ChartSpec["kind"];
  return {
    kind,
    x: chart.x ?? null,
    y,
    ...(isStacked ? { stacked: true } : {}),
  };
}

const ARTIFACT_LEAD_FILLER = /^(?:please\s+|can\s+you\s+|could\s+you\s+|show\s+me\s+|tell\s+me\s+(?:about\s+)?|give\s+me\s+|list\s+(?:all\s+)?|find\s+(?:all\s+)?|check\s+(?:on\s+)?)/i;

function cleanArtifactTitle(raw: string | null | undefined, fallback: string, fromQuestion = false): string {
  const text = (raw || "").trim();
  if (!text) return fallback;
  let cleaned = text.replace(/^Focus\s+on\s+[^:]+:\s*/i, "").replace(/\s+/g, " ").trim();
  if (fromQuestion) {
    const firstBreak = cleaned.search(/[?!.]\s+/);
    if (firstBreak >= 10) cleaned = cleaned.slice(0, firstBreak).trim();
    cleaned = cleaned.replace(ARTIFACT_LEAD_FILLER, "").replace(/[?!.]+$/, "").trim();
    if (cleaned.length > 44) {
      const clause = cleaned.split(/\s+(?:and|with|about|where|that|which)\s+/i)[0]?.trim();
      if (clause && clause.length >= 10) cleaned = clause;
    }
  }
  if (!cleaned) return fallback;
  const maxLen = fromQuestion ? 44 : 56;
  if (cleaned.length > maxLen) {
    const cut = cleaned.slice(0, maxLen);
    const space = cut.lastIndexOf(" ");
    cleaned = (space >= 12 ? cut.slice(0, space) : cut).replace(/[,;:\-?!.]+$/, "").trim();
  }
  if (!cleaned) return fallback;
  return cleaned[0].toUpperCase() + cleaned.slice(1);
}

const LOOKUP_ABOUT_RE = /^(?:mail,\s*teams\s+and\s+documents|names|lookup|metadata|schema|tables?)$/i;
const LOOKUP_COL_RE = /^(?:kind_total|table_name|entity_type|record_type|object_type|citation|snippet)$/i;

/** True when a table looks like an internal lookup/metadata summary (e.g. `kind / status / kind_total`) rather than user-facing business rows. */
export function isLookupMetadataTable(columns: readonly string[], about?: string | null): boolean {
  if (about && LOOKUP_ABOUT_RE.test(about.trim())) return true;
  const normCols = columns.map((c) => c.trim().toLowerCase().replace(/\s+/g, "_"));
  if (normCols.some((c) => LOOKUP_COL_RE.test(c))) return true;
  const colSet = new Set(normCols);
  if (
    colSet.has("kind") &&
    (colSet.has("status") || colSet.has("example") || colSet.has("kind_total") || colSet.has("total") || colSet.has("count") || colSet.has("n"))
  ) {
    return true;
  }
  return false;
}

export function filterHiddenTableColumns(
  head: string[],
  rows: (string | null)[][],
): { head: string[]; rows: (string | null)[][] } {
  const keep = head
    .map((h, i) => (isHiddenColumn(h, rows, i) ? -1 : i))
    .filter((i) => i >= 0);
  if (keep.length === 0 || keep.length === head.length) return { head, rows };
  return {
    head: keep.map((i) => head[i]),
    rows: rows.map((r) => keep.map((i) => r[i] ?? null)),
  };
}

/** Pure: extract side-panel deliverable artifacts (charts, structured tables, generated documents) from an answer. */
export function artifactsFromAnswer(
  answer: Answer | undefined,
  charts: AskChart[] | undefined,
  question: string | undefined,
  turnId = "turn",
): CanvasArtifact[] {
  const out: CanvasArtifact[] = [];
  const activeCharts = (answer?.charts && answer.charts.length > 0 ? answer.charts : charts) ?? [];
  const cited = answer?.cited ?? [];
  const q = (answer?.question || question || "Workbench result").trim();
  const shortQ = cleanArtifactTitle(q, "Workbench result", true);
  const summary = answer?.direct_answer ?? "";

  if (activeCharts.length > 0) {
    const first = activeCharts[0];
    const pointCount = first.labels?.length ?? first.rows ?? 0;
    const subtitleParts = [
      activeCharts.length > 1 ? `${activeCharts.length} charts` : "Interactive chart",
      pointCount > 0 ? plural(pointCount, "point") : null,
      first.as_of ? `as of ${formatDate(first.as_of)}` : null,
    ].filter(Boolean);
    out.push({
      id: `${turnId}:chart`,
      kind: "chart",
      title: cleanArtifactTitle(first.title, shortQ),
      subtitle: subtitleParts.join(" · "),
      question: q,
      charts: activeCharts,
      cited,
      summary,
    });
  } else {
    // Unified precedence with AskDisplaySwitcher: written markdown table first, then first non-lookup cited table.
    const mdTable = summary
      ? splitTables(summary).find((s) => s.kind === "table" && s.head.length > 0 && s.rows.length > 0)
      : undefined;
    const dataSource = cited.find(
      (t) =>
        (t.columns ?? []).length > 0 &&
        (t.rows ?? []).length > 0 &&
        !isLookupMetadataTable(t.columns ?? [], t.about),
    );
    if (mdTable && mdTable.kind === "table") {
      const cleanMd = filterHiddenTableColumns(mdTable.head, mdTable.rows);
      out.push({
        id: `${turnId}:table`,
        kind: "table",
        title: shortQ,
        subtitle: `Data table · ${plural(cleanMd.rows.length, "row")}`,
        question: q,
        table: {
          head: cleanMd.head,
          rows: cleanMd.rows,
          sql: dataSource?.query ?? null,
          asOf: dataSource?.as_of ?? null,
        },
        cited,
        summary,
      });
    } else if (dataSource) {
      const cleanDs = filterHiddenTableColumns(dataSource.columns ?? [], dataSource.rows ?? []);
      out.push({
        id: `${turnId}:table`,
        kind: "table",
        title: cleanArtifactTitle(dataSource.about, shortQ),
        subtitle: `Data table · ${plural(dataSource.records || cleanDs.rows.length, "row")}`,
        question: q,
        table: {
          head: cleanDs.head,
          rows: cleanDs.rows,
          sql: dataSource.query ?? null,
          asOf: dataSource.as_of ?? null,
          totalRows: dataSource.records,
          truncated: cleanDs.rows.length < dataSource.records,
        },
        cited,
        summary,
      });
    }
  }

  const docs = answer?.documents ?? [];
  if (docs.length > 0) {
    const first = docs[0];
    const kb = Math.max(1, Math.round(first.size / 1024));
    out.push({
      id: `${turnId}:document`,
      kind: "document",
      title: docs.length === 1 ? first.name : `${first.name} (${docs.length} files)`,
      subtitle: docs.length === 1 ? `Generated file · ${kb} KB` : `${docs.length} generated files`,
      question: q,
      documents: docs,
      cited,
      summary,
    });
  }

  return out;
}

/** Pure: the file a turn made that the side panel shows (opened on its own when the turn
 * ends, and by the header's Open): the turn's latest made file, alone, as the same
 * deliverable clicking it opens (`doc:<its link>`). A made file always wins over the
 * answer's tables and charts (12-15: Open showed a 47-row working table, not the page Ask
 * made). Null when the turn made none. */
export function primaryFileArtifact(answer: Answer | null | undefined, question: string): CanvasArtifact | null {
  const docs = (answer?.documents ?? []).filter((d) => !!d.download_url);
  const doc = docs[docs.length - 1];
  return doc ? fileArtifact(doc, question) : null;
}

/** Pure: one made file as the side panel shows it: the same deliverable (`doc:<its link>`)
 * whether it opened on its own when the answer ended, from its card in the answer, or from
 * the chat's files after a reload (12-15: the same workbook had three different views). */
export function fileArtifact(doc: NonNullable<Answer["documents"]>[number], question: string): CanvasArtifact {
  const kb = doc.size > 0 ? Math.max(1, Math.round(doc.size / 1024)) : 0;
  return {
    id: `doc:${doc.download_url}`,
    kind: "document",
    title: doc.name,
    subtitle: kb > 0 ? `${kb} KB` : "Generated file",
    question,
    documents: [doc],
  };
}
