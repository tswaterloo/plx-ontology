import { DOC_TYPE_LABEL } from "@/components/templates";
import type { LearnedTemplate, Template, TemplateDocType } from "@/lib/types";

export const MAX_LOGO_BYTES = 512 * 1024;
export const MAX_TEMPLATE_FILE_BYTES = 5 * 1024 * 1024;

export const ALLOWED_LOGO_MIMES = new Set([
  "image/png",
  "image/jpeg",
  "image/webp",
  "image/svg+xml",
]);

export const ALLOWED_TEMPLATE_EXTENSIONS = [".docx", ".xlsx", ".pptx", ".md", ".txt", ".csv"] as const;

export const BRAND_ACCENT_PRESETS = [
  { hex: "#0f172a", label: "Slate Ink" },
  { hex: "#1d4ed8", label: "Cobalt Blue" },
  { hex: "#0f766e", label: "Deep Teal" },
  { hex: "#15803d", label: "Forest Green" },
  { hex: "#b45309", label: "Warm Amber" },
  { hex: "#7c3aed", label: "Royal Violet" },
] as const;

export type TemplateCategoryFilter = "all" | "mine" | "skills" | "repo" | "learned";
export type TemplateFormatFilter = "all" | "xlsx" | "docx" | "pptx" | "pdf" | "md";
export type TemplateOutputFormat = "xlsx" | "docx" | "pptx" | "pdf" | "md";
export type TemplateKindMode = "template" | "skill";

export interface RepoTemplateTab {
  name: string;
  purpose: string;
}

export interface RepoTemplateEntry {
  repo_id: string;
  template_id: string;
  title: string;
  description: string;
  doc_type: string;
  output_format: string;
  version: string;
  tags: string[];
  required_fields: string[];
  placeholders: string[];
  tabs: RepoTemplateTab[];
  standard_terms: string[];
  currency_policy?: Record<string, unknown> | null;
  body_preview: string;
  ask_prompt: string;
  source: string;
}

export interface RepoTemplateListResponse {
  templates: RepoTemplateEntry[];
}

export interface BrandKit {
  company_name: string;
  header_text: string;
  footer_text: string;
  accent_color: string;
  logo_data_url: string | null;
  logo_filename: string | null;
  logo_mime: string | null;
  logo_size_bytes: number;
  updated_at: string | null;
  updated_by: string | null;
  can_edit: boolean;
}

export interface BrandKitSaveInput {
  company_name: string;
  header_text: string;
  footer_text: string;
  accent_color: string;
  logo_data_url?: string | null;
  logo_filename?: string | null;
}

export interface ExtractTemplateFileResponse {
  suggested_name: string;
  suggested_doc_type: TemplateDocType;
  detected_format: string;
  body: string;
  sections: string[];
  replaced: Array<{ name: string; value: string }>;
  record: { object_id: string; type: string; label: string; open_url?: string | null } | null;
  truncated: boolean;
}

export interface StudioTemplateItem {
  key: string;
  source: "mine" | "shared" | "repo" | "learned";
  isSkill: boolean;
  title: string;
  description: string;
  docTypeLabel: string;
  format: TemplateOutputFormat;
  formatLabel: string;
  sourceLabel: string;
  ownerNote: string;
  fields: string[];
  tags: string[];
  askPrompt: string;
  uses?: number;
  updatedAt?: string | null;
  styleNotes?: string;
  bodyPreview?: string;
  tabs?: RepoTemplateTab[];
  standardTerms?: string[];
  currencyPolicy?: Record<string, unknown> | null;
  rawTemplate?: Template;
  rawRepo?: RepoTemplateEntry;
  rawLearned?: LearnedTemplate;
}

const SKILL_TAG_RE = /\[Skill Playbook\]/i;
const FORMAT_TAG_RE = /\[Format:\s*(xlsx|docx|pptx|pdf|md)\]/i;
const HEX_COLOR_RE = /^#[0-9a-fA-F]{6}$/;

export function isValidHexColor(value: string): boolean {
  return HEX_COLOR_RE.test((value || "").trim());
}

export function normalizeOutputFormat(raw: string | null | undefined): TemplateOutputFormat {
  const clean = (raw || "").trim().toLowerCase().replace(/^\./, "");
  if (clean === "xlsx" || clean === "xls" || clean === "csv") return "xlsx";
  if (clean === "docx" || clean === "doc") return "docx";
  if (clean === "pptx" || clean === "ppt") return "pptx";
  if (clean === "pdf") return "pdf";
  return "md";
}

export function formatExtensionLabel(fmt: TemplateOutputFormat): string {
  return `.${fmt}`;
}

export function parseTemplateStyleMeta(styleNotes: string | null | undefined): {
  isSkill: boolean;
  format: TemplateOutputFormat | null;
  cleanNotes: string;
} {
  const raw = (styleNotes || "").trim();
  const isSkill = SKILL_TAG_RE.test(raw);
  const fmtMatch = FORMAT_TAG_RE.exec(raw);
  const format = fmtMatch ? normalizeOutputFormat(fmtMatch[1]) : null;
  const cleanNotes = raw
    .replace(SKILL_TAG_RE, "")
    .replace(FORMAT_TAG_RE, "")
    .replace(/\s*·\s*·\s*/g, " · ")
    .replace(/^\s*·\s*|\s*·\s*$/g, "")
    .trim();
  return { isSkill, format, cleanNotes };
}

export function composeTemplateStyleNotes(opts: {
  isSkill: boolean;
  format: TemplateOutputFormat;
  notes: string;
}): string {
  const parts: string[] = [];
  if (opts.isSkill) parts.push("[Skill Playbook]");
  parts.push(`[Format: ${opts.format}]`);
  const clean = opts.notes.trim();
  if (clean) parts.push(clean);
  return parts.join(" · ").slice(0, 2000);
}

export function inferFormatForDocType(docType: TemplateDocType): TemplateOutputFormat {
  switch (docType) {
    case "quote":
    case "price_list":
      return "xlsx";
    case "proposal":
    case "spec_sheet":
    case "coa":
    case "letter":
    case "order_confirmation":
    case "form":
      return "docx";
    default:
      return "md";
  }
}

export function buildUnifiedStudioItems(params: {
  saved: Template[];
  repo: RepoTemplateEntry[];
  learned: LearnedTemplate[];
}): StudioTemplateItem[] {
  const items: StudioTemplateItem[] = [];

  for (const t of params.saved) {
    const meta = parseTemplateStyleMeta(t.style_notes);
    const fmt = meta.format ?? inferFormatForDocType(t.doc_type);
    const firstLine =
      t.body
        .split("\n")
        .map((l) => l.replace(/^#+\s*/, "").trim())
        .find(Boolean) ?? "";
    const fields = (t.placeholders ?? []).map((p) => p.label || p.name);
    const docLabel = DOC_TYPE_LABEL[t.doc_type] ?? t.doc_type;
    const source: "mine" | "shared" = t.mine ? "mine" : "shared";
    const sourceLabel = meta.isSkill
      ? t.mine
        ? "Custom Skill"
        : "Shared Skill"
      : t.mine
        ? "My Template"
        : "Shared";
    const sharedCount = (t.shared_with ?? []).length;
    const ownerNote = t.mine
      ? sharedCount > 0
        ? `Shared with ${sharedCount} ${sharedCount === 1 ? "recipient" : "recipients"}`
        : "Private to you"
      : "Shared with you";

    const askPrompt = meta.isSkill
      ? `Run my reusable skill "${t.name}" (${formatExtensionLabel(fmt)}): ${meta.cleanNotes || firstLine}`
      : `Use my "${t.name}" template (${formatExtensionLabel(fmt)}) for `;

    items.push({
      key: `saved:${t.id}`,
      source,
      isSkill: meta.isSkill,
      title: t.name,
      description: meta.cleanNotes || firstLine || `${docLabel} template ready to fill from live records.`,
      docTypeLabel: docLabel,
      format: fmt,
      formatLabel: formatExtensionLabel(fmt),
      sourceLabel,
      ownerNote,
      fields,
      tags: [docLabel, fmt, ...(meta.isSkill ? ["skill", "playbook"] : [])],
      askPrompt,
      uses: t.uses ?? 0,
      updatedAt: t.updated_at,
      styleNotes: meta.cleanNotes,
      bodyPreview: t.body,
      rawTemplate: t,
    });
  }

  for (const r of params.repo) {
    const fmt = normalizeOutputFormat(r.output_format);
    const fields = r.required_fields.length > 0 ? r.required_fields : r.placeholders;
    items.push({
      key: `repo:${r.template_id}`,
      source: "repo",
      isSkill: false,
      title: r.title,
      description: r.description || "Structured company blueprint with live fields and formatting.",
      docTypeLabel: r.doc_type.replace(/_/g, " "),
      format: fmt,
      formatLabel: formatExtensionLabel(fmt),
      sourceLabel: "Structured (Petra)",
      ownerNote: `Version ${r.version}`,
      fields: fields.map((f) => f.replace(/_/g, " ")),
      tags: r.tags,
      askPrompt: r.ask_prompt || `Use the ${r.title} template (${r.repo_id}) for `,
      bodyPreview: r.body_preview,
      tabs: r.tabs,
      standardTerms: r.standard_terms,
      currencyPolicy: r.currency_policy,
      rawRepo: r,
    });
  }

  for (const l of params.learned) {
    const fmt: TemplateOutputFormat =
      l.kind === "price_list" || l.kind === "quote" ? "xlsx" : "docx";
    items.push({
      key: `learned:${l.kind}`,
      source: "learned",
      isSkill: false,
      title: `${l.label} (Your Usual Layout)`,
      description: `Learned from ${l.documents} sent ${l.documents === 1 ? "document" : "documents"} so Ask mirrors your layout and wording.`,
      docTypeLabel: l.label,
      format: fmt,
      formatLabel: formatExtensionLabel(fmt),
      sourceLabel: "Learned from Files",
      ownerNote: l.last_sent ? `Latest sent ${l.last_sent}` : `${l.documents} documents`,
      fields: [],
      tags: ["learned", l.kind, l.label.toLowerCase()],
      askPrompt: l.ask,
      updatedAt: l.last_sent,
      rawLearned: l,
    });
  }

  return items;
}

const SAFE_LOGO_DATA_URL_RE = /^data:image\/(?:png|jpeg|webp|svg\+xml);base64,[A-Za-z0-9+/=\s]+$/i;

export function isSafeLogoDataUrl(value: string | null | undefined): value is string {
  return typeof value === "string" && SAFE_LOGO_DATA_URL_RE.test(value.trim());
}

const UNSAFE_SVG_PATTERNS: readonly { pattern: RegExp; reason: string }[] = [
  {
    pattern: /<!\s*(?:DOCTYPE|ENTITY)\b/i,
    reason: "SVG files cannot include DOCTYPE or ENTITY declarations.",
  },
  {
    pattern: /<\?\s*xml-stylesheet\b/i,
    reason: "SVG files cannot include xml-stylesheet directives.",
  },
  {
    pattern:
      /<\s*(?:[a-z0-9_-]+:)?(?:a|animate|animateColor|animateMotion|animateTransform|applet|audio|base|button|canvas|discard|embed|feImage|foreignObject|form|handler|iframe|input|link|listener|math|meta|mpath|object|portal|script|set|slot|template|textarea|video)(?=[\s/>])/i,
    reason: "SVG logo contains disallowed active or embedded tags.",
  },
  {
    pattern: /\bon[a-z]+\s*=/i,
    reason: "SVG logo cannot contain inline event handlers.",
  },
  {
    pattern:
      /\b(?:(?:[a-z0-9_-]+:)?href|src|action|formaction)\s*=\s*(?:["']\s*(?!#[A-Za-z_][A-Za-z0-9_.:-]*\s*["'])|(?![\s"']*#[A-Za-z_]))/i,
    reason: "SVG logo cannot link to scripts or external URLs.",
  },
  {
    pattern: /@import\b|expression\s*\(|image-set\s*\(|javascript\s*:|vbscript\s*:/i,
    reason: "SVG logo contains unsafe CSS directives.",
  },
  {
    pattern:
      /<\s*(?:[a-z0-9_-]+:)?style\b[^>]*>[\s\S]*?\\|\b(?:style|fill|stroke|filter|clip-path|mask|cursor|marker(?:-(?:start|mid|end))?)\s*=\s*(?:"[^"]*\\[^"]*"|'[^']*\\[^']*'|[^\s>]*\\[^\s>]*)/i,
    reason: "SVG logo contains disallowed CSS escape sequences.",
  },
  {
    pattern: /url\s*\(\s*['"]?\s*(?!#[A-Za-z_][A-Za-z0-9_.:-]*\s*['"]?\s*\))/i,
    reason: "SVG logo url() references may only point to local #id definitions.",
  },
];

export function validateSvgMarkup(svgText: string): string | null {
  const trimmed = (svgText || "").trim();
  if (!trimmed || !/<\s*(?:[a-z0-9_-]+:)?svg[\s>]/i.test(trimmed)) {
    return "SVG file must contain a valid <svg> root element.";
  }
  for (const check of UNSAFE_SVG_PATTERNS) {
    if (check.pattern.test(trimmed)) {
      return check.reason;
    }
  }
  return null;
}

export async function validateAndReadLogoFile(
  file: File,
): Promise<{ ok: true; dataUrl: string; filename: string; mime: string; sizeBytes: number } | { ok: false; error: string }> {
  const mime = (file.type || "").toLowerCase();
  const nameLower = (file.name || "").toLowerCase();
  const inferredMime =
    mime ||
    (nameLower.endsWith(".svg")
      ? "image/svg+xml"
      : nameLower.endsWith(".png")
        ? "image/png"
        : nameLower.endsWith(".jpg") || nameLower.endsWith(".jpeg")
          ? "image/jpeg"
          : nameLower.endsWith(".webp")
            ? "image/webp"
            : "");

  if (!ALLOWED_LOGO_MIMES.has(inferredMime)) {
    return { ok: false, error: "Upload a PNG, JPEG, WEBP, or SVG logo image." };
  }
  if (file.size <= 0) {
    return { ok: false, error: "Selected logo file is empty." };
  }
  if (file.size > MAX_LOGO_BYTES) {
    return { ok: false, error: "Logo must be 512 KB or smaller." };
  }

  if (inferredMime === "image/svg+xml") {
    const svgText = await file.text();
    const svgErr = validateSvgMarkup(svgText);
    if (svgErr) {
      return { ok: false, error: svgErr };
    }
  }

  const dataUrl = await new Promise<string>((resolve, reject) => {
    const reader = new FileReader();
    reader.onload = () => {
      if (typeof reader.result === "string") resolve(reader.result);
      else reject(new Error("Could not read image"));
    };
    reader.onerror = () => reject(new Error("Could not read image"));
    reader.readAsDataURL(file);
  });

  // Ensure data URL carries the normalized MIME prefix
  const normalizedDataUrl = dataUrl.startsWith("data:")
    ? dataUrl.replace(/^data:[^;]*;base64,/i, `data:${inferredMime};base64,`)
    : dataUrl;

  return {
    ok: true,
    dataUrl: normalizedDataUrl,
    filename: file.name || "company-logo",
    mime: inferredMime,
    sizeBytes: file.size,
  };
}

export async function readFileAsBase64(file: File): Promise<string> {
  const dataUrl = await new Promise<string>((resolve, reject) => {
    const reader = new FileReader();
    reader.onload = () => {
      if (typeof reader.result === "string") resolve(reader.result);
      else reject(new Error("Could not read file"));
    };
    reader.onerror = () => reject(new Error("Could not read file"));
    reader.readAsDataURL(file);
  });
  const comma = dataUrl.indexOf(",");
  return comma >= 0 ? dataUrl.slice(comma + 1) : dataUrl;
}
