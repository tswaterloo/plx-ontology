"use client";

import { Check, FolderUp, Loader2, X } from "@/lib/icons";
import { useEffect, useRef, useState } from "react";
import { DOC_TYPE_LABEL, refusal, sharesOf } from "@/components/templates";
import { saveTemplate } from "@/lib/api";
import { cn } from "@/lib/cn";
import type { Template, TemplateDocType, TemplateList } from "@/lib/types";
import { extractTemplateFile } from "./studio-api";
import {
  ALLOWED_TEMPLATE_EXTENSIONS,
  composeTemplateStyleNotes,
  inferFormatForDocType,
  MAX_TEMPLATE_FILE_BYTES,
  normalizeOutputFormat,
  parseTemplateStyleMeta,
  readFileAsBase64,
  type TemplateKindMode,
  type TemplateOutputFormat,
} from "./studio-types";

const TEMPLATE_MAX = 100_000;

const DEFAULT_TEMPLATE_BODY =
  "Hello {{customer_name}},\n\nYour order {{sales_order_number}} (PO {{po_number}}) is confirmed.\n\n{{items}}\n";

const DEFAULT_SKILL_BODY =
  "Objective:\nPrepare a structured update for {{customer_name}} referencing {{sales_order_number}}.\n\nSections to include:\n1. Summary\n2. Open action items and dates\n3. Confirmed quantities and delivery dates\n";

const OUTPUT_FORMATS: readonly { id: TemplateOutputFormat; label: string }[] = [
  { id: "docx", label: ".docx" },
  { id: "xlsx", label: ".xlsx" },
  { id: "pptx", label: ".pptx" },
  { id: "pdf", label: ".pdf" },
  { id: "md", label: ".md" },
];

export interface TemplateEditorModalProps {
  list: TemplateList | null;
  editing?: Template | null;
  initialMode?: "create" | "upload";
  initialKind?: TemplateKindMode;
  onClose: () => void;
  onSaved: (saved: Template) => void;
}

/** Airy Create / Upload / Edit modal for document templates and custom skills. */
export function TemplateEditorModal({
  list,
  editing = null,
  initialMode = "create",
  initialKind = "template",
  onClose,
  onSaved,
}: TemplateEditorModalProps) {
  const isEditing = Boolean(editing);
  const parsedMeta = editing ? parseTemplateStyleMeta(editing.style_notes) : null;

  const [entryMode, setEntryMode] = useState<"create" | "upload">(
    isEditing ? "create" : initialMode,
  );
  const [kindMode, setKindMode] = useState<TemplateKindMode>(
    parsedMeta ? (parsedMeta.isSkill ? "skill" : "template") : initialKind,
  );
  const [name, setName] = useState(editing?.name ?? "");
  const [docType, setDocType] = useState<TemplateDocType>(
    editing?.doc_type ?? (initialKind === "skill" ? "other" : "order_confirmation"),
  );
  const [format, setFormat] = useState<TemplateOutputFormat>(
    parsedMeta?.format ?? (editing ? inferFormatForDocType(editing.doc_type) : "docx"),
  );
  const [body, setBody] = useState(
    editing?.body ?? (initialKind === "skill" ? DEFAULT_SKILL_BODY : DEFAULT_TEMPLATE_BODY),
  );
  const [notes, setNotes] = useState(parsedMeta?.cleanNotes ?? "");
  const [share, setShare] = useState((editing?.shared_with ?? []).join(", "));

  // Upload path state
  const [uploadRecord, setUploadRecord] = useState("");
  const [extracting, setExtracting] = useState(false);
  const [extractedFilename, setExtractedFilename] = useState<string | null>(null);
  const [extractedSections, setExtractedSections] = useState<string[]>([]);
  const [replacedCount, setReplacedCount] = useState(0);
  const fileInputRef = useRef<HTMLInputElement>(null);

  const [saving, setSaving] = useState(false);
  const [problem, setProblem] = useState<string | null>(null);

  const mountedRef = useRef(true);
  const saveBusyRef = useRef(false);
  const extractBusyRef = useRef(false);
  const extractSeqRef = useRef(0);
  const extractAbortRef = useRef<AbortController | null>(null);

  useEffect(() => {
    mountedRef.current = true;
    return () => {
      mountedRef.current = false;
      extractSeqRef.current += 1;
      extractAbortRef.current?.abort();
      extractAbortRef.current = null;
    };
  }, []);

  useEffect(() => {
    const onKeyDown = (e: KeyboardEvent) => {
      if (e.key === "Escape") onClose();
    };
    window.addEventListener("keydown", onKeyDown);
    return () => window.removeEventListener("keydown", onKeyDown);
  }, [onClose]);

  const bodyTooLong = body.length > TEMPLATE_MAX;

  const handleFileUpload = async (file: File | null | undefined) => {
    if (!file || extractBusyRef.current || saveBusyRef.current) return;
    setProblem(null);
    const lower = file.name.toLowerCase();
    const okExt = ALLOWED_TEMPLATE_EXTENSIONS.some((ext) => lower.endsWith(ext));
    if (!okExt) {
      setProblem("Upload a .docx, .xlsx, .pptx, .md, .txt, or .csv file.");
      return;
    }
    if (file.size <= 0) {
      setProblem("Selected file is empty.");
      return;
    }
    if (file.size > MAX_TEMPLATE_FILE_BYTES) {
      setProblem("Uploaded file must be 5 MB or smaller.");
      return;
    }

    extractAbortRef.current?.abort();
    const ctl = new AbortController();
    extractAbortRef.current = ctl;
    const seq = ++extractSeqRef.current;
    extractBusyRef.current = true;
    setExtracting(true);
    try {
      const b64 = await readFileAsBase64(file);
      if (!mountedRef.current || seq !== extractSeqRef.current || ctl.signal.aborted) return;
      const extracted = await extractTemplateFile(
        {
          name: file.name,
          data: b64,
          record: uploadRecord.trim() || null,
        },
        ctl.signal,
      );
      if (!mountedRef.current || seq !== extractSeqRef.current || ctl.signal.aborted) return;
      setName((prev) => prev.trim() || extracted.suggested_name);
      setDocType(extracted.suggested_doc_type);
      setFormat(normalizeOutputFormat(extracted.detected_format));
      setBody(extracted.body);
      setExtractedFilename(file.name);
      setExtractedSections(extracted.sections ?? []);
      setReplacedCount((extracted.replaced ?? []).length);
      setEntryMode("create");
    } catch (err) {
      if (!mountedRef.current || seq !== extractSeqRef.current || ctl.signal.aborted) return;
      setProblem(refusal(err));
    } finally {
      if (seq === extractSeqRef.current) {
        extractBusyRef.current = false;
        if (extractAbortRef.current === ctl) extractAbortRef.current = null;
        if (mountedRef.current) setExtracting(false);
      }
    }
  };

  const handleSave = async (e: React.FormEvent) => {
    e.preventDefault();
    if (!name.trim() || !body.trim() || saveBusyRef.current || extractBusyRef.current) return;
    if (body.length > TEMPLATE_MAX) {
      setProblem(`Template content must be ${TEMPLATE_MAX.toLocaleString("en-US")} characters or fewer.`);
      return;
    }
    setProblem(null);
    saveBusyRef.current = true;
    setSaving(true);
    try {
      const styleNotes = composeTemplateStyleNotes({
        isSkill: kindMode === "skill",
        format,
        notes,
      });
      const saved = await saveTemplate(
        {
          name: name.trim(),
          doc_type: docType,
          body,
          style_notes: styleNotes,
          shared_with: sharesOf(share),
          source_ref: editing?.source_ref ?? null,
        },
        editing?.id,
      );
      if (!mountedRef.current) return;
      onSaved(saved);
    } catch (err) {
      if (mountedRef.current) setProblem(refusal(err));
    } finally {
      saveBusyRef.current = false;
      if (mountedRef.current) setSaving(false);
    }
  };

  const inputClass =
    "h-9 w-full rounded-md border border-border bg-bg px-3 text-[13px] text-fg placeholder:text-faint transition-colors focus:border-fg focus:outline-none";

  const knownFields = list?.fields ?? [];

  return (
    <div
      className="fixed inset-0 z-50 flex items-center justify-center bg-black/45 p-4 sm:p-6"
      role="dialog"
      aria-modal="true"
      aria-labelledby="template-editor-title"
      data-testid="template-editor-modal"
      onClick={(e) => {
        if (e.target === e.currentTarget) onClose();
      }}
    >
      <div className="flex max-h-[90vh] w-full max-w-[740px] flex-col overflow-hidden rounded-lg border border-border bg-bg shadow-xl">
        {/* Header */}
        <div className="flex items-center justify-between gap-4 border-b border-border px-6 py-4">
          <h2
            id="template-editor-title"
            className="text-[16px] font-semibold tracking-[-0.015em] text-fg"
          >
            {isEditing
              ? `Edit ${kindMode === "skill" ? "skill" : "template"}`
              : "New template or skill"}
          </h2>
          <button
            type="button"
            onClick={onClose}
            aria-label="Close modal"
            data-testid="template-editor-close"
            className="inline-flex size-8 cursor-pointer items-center justify-center rounded-md text-muted transition-colors hover:bg-hover hover:text-fg"
          >
            <X className="size-4" aria-hidden />
          </button>
        </div>

        {/* Minimal Underline Entry Mode Tabs (Create vs Upload) */}
        {!isEditing && (
          <div className="flex items-center gap-6 border-b border-border px-6">
            <button
              type="button"
              onClick={() => setEntryMode("create")}
              data-testid="editor-tab-create"
              className={cn(
                "relative cursor-pointer py-2.5 text-[13px] transition-colors",
                entryMode === "create"
                  ? "font-medium text-fg after:absolute after:inset-x-0 after:bottom-0 after:h-[2px] after:bg-fg"
                  : "text-muted hover:text-fg",
              )}
            >
              Create from scratch
            </button>
            <button
              type="button"
              onClick={() => setEntryMode("upload")}
              data-testid="editor-tab-upload"
              className={cn(
                "relative cursor-pointer py-2.5 text-[13px] transition-colors",
                entryMode === "upload"
                  ? "font-medium text-fg after:absolute after:inset-x-0 after:bottom-0 after:h-[2px] after:bg-fg"
                  : "text-muted hover:text-fg",
              )}
            >
              Upload existing file
            </button>
          </div>
        )}

        {/* Body */}
        <div className="flex-1 overflow-y-auto px-6 py-5">
          {entryMode === "upload" && !isEditing ? (
            <div className="space-y-5" data-testid="editor-upload-pane">
              <p className="text-[13px] leading-5 text-muted">
                Upload an existing Word, Excel, PowerPoint, Markdown, or CSV file. Its text and
                section structure will be extracted so you can review placeholders and save in one click.
              </p>

              <label className="block space-y-1.5 text-[12px] font-medium text-muted">
                <span>Optional record reference (auto-converts matching values to placeholders)</span>
                <input
                  type="text"
                  value={uploadRecord}
                  onChange={(e) => setUploadRecord(e.target.value)}
                  placeholder="e.g. PO 1234 or SO 5512"
                  data-testid="editor-upload-record"
                  className={inputClass}
                />
              </label>

              <div className="flex flex-col items-start justify-between gap-4 rounded-md border border-border bg-surface p-5 sm:flex-row sm:items-center">
                <div className="space-y-1">
                  <p className="text-[13.5px] font-medium text-fg">
                    Select a file to extract
                  </p>
                  <p className="font-mono text-[11.5px] text-muted">
                    .docx · .xlsx · .pptx · .md · .txt · .csv (max 5 MB)
                  </p>
                </div>

                <input
                  ref={fileInputRef}
                  type="file"
                  accept=".docx,.xlsx,.pptx,.md,.txt,.csv"
                  className="sr-only"
                  data-testid="editor-file-input"
                  onChange={(e) => {
                    void handleFileUpload(e.target.files?.[0]);
                    e.target.value = "";
                  }}
                />
                <button
                  type="button"
                  disabled={extracting}
                  onClick={() => fileInputRef.current?.click()}
                  data-testid="editor-file-choose-btn"
                  className="inline-flex h-9 cursor-pointer items-center gap-2 rounded-md bg-fg px-3.5 text-[13px] font-medium text-bg transition-opacity hover:opacity-90 disabled:opacity-50"
                >
                  {extracting ? (
                    <Loader2 className="size-3.5 animate-spin" aria-hidden />
                  ) : (
                    <FolderUp className="size-3.5" aria-hidden />
                  )}
                  <span>{extracting ? "Extracting structure..." : "Choose file"}</span>
                </button>
              </div>

              {problem && (
                <p
                  role="alert"
                  data-testid="editor-problem"
                  className="rounded-md border border-late/30 bg-late-soft px-3 py-2 text-[12.5px] text-late"
                >
                  {problem}
                </p>
              )}
            </div>
          ) : (
            <form
              id="template-editor-form"
              onSubmit={handleSave}
              className="space-y-4"
              data-testid="editor-create-form"
            >
              {extractedFilename && (
                <div
                  className="flex flex-wrap items-center justify-between gap-2 rounded-md border border-border bg-surface px-3.5 py-2.5 text-[12.5px]"
                  data-testid="editor-extracted-banner"
                >
                  <span className="inline-flex items-center gap-1.5 text-fg">
                    <Check className="size-3.5 text-ok" aria-hidden />
                    <span>
                      Extracted from <span className="font-mono">{extractedFilename}</span>
                      {extractedSections.length > 0
                        ? ` · ${extractedSections.length} sections detected`
                        : ""}
                      {replacedCount > 0 ? ` · ${replacedCount} placeholders proposed` : ""}
                    </span>
                  </span>
                </div>
              )}

              {/* Category: Document Template vs Custom Skill */}
              <div className="flex flex-wrap items-center justify-between gap-3 border-b border-border pb-3.5">
                <span className="text-[12.5px] font-medium text-fg">Category</span>
                <div className="inline-flex items-center gap-1 rounded-md border border-border bg-surface p-0.5">
                  <button
                    type="button"
                    onClick={() => {
                      setKindMode("template");
                      if (!editing && body === DEFAULT_SKILL_BODY) setBody(DEFAULT_TEMPLATE_BODY);
                    }}
                    data-testid="editor-kind-template"
                    className={cn(
                      "h-7 cursor-pointer rounded px-2.5 text-[12px] transition-colors",
                      kindMode === "template"
                        ? "bg-bg font-medium text-fg shadow-xs"
                        : "text-muted hover:text-fg",
                    )}
                  >
                    Document template
                  </button>
                  <button
                    type="button"
                    onClick={() => {
                      setKindMode("skill");
                      if (!editing && body === DEFAULT_TEMPLATE_BODY) setBody(DEFAULT_SKILL_BODY);
                    }}
                    data-testid="editor-kind-skill"
                    className={cn(
                      "h-7 cursor-pointer rounded px-2.5 text-[12px] transition-colors",
                      kindMode === "skill"
                        ? "bg-bg font-medium text-fg shadow-xs"
                        : "text-muted hover:text-fg",
                    )}
                  >
                    Custom skill / playbook
                  </button>
                </div>
              </div>

              <div className="grid grid-cols-1 gap-3 sm:grid-cols-[minmax(0,1fr)_160px_110px]">
                <label className="block space-y-1 text-[12px] font-medium text-muted">
                  <span>Name</span>
                  <input
                    type="text"
                    value={name}
                    onChange={(e) => setName(e.target.value)}
                    maxLength={120}
                    placeholder={
                      kindMode === "skill"
                        ? "Weekly supplier delay triage"
                        : "Customer order confirmation"
                    }
                    data-testid="editor-name"
                    className={inputClass}
                  />
                </label>

                <label className="block space-y-1 text-[12px] font-medium text-muted">
                  <span>Document type</span>
                  <select
                    value={docType}
                    onChange={(e) => setDocType(e.target.value as TemplateDocType)}
                    data-testid="editor-doc-type"
                    className={inputClass}
                  >
                    {Object.entries(DOC_TYPE_LABEL).map(([k, v]) => (
                      <option key={k} value={k}>
                        {v}
                      </option>
                    ))}
                  </select>
                </label>

                <label className="block space-y-1 text-[12px] font-medium text-muted">
                  <span>Format</span>
                  <select
                    value={format}
                    onChange={(e) => setFormat(e.target.value as TemplateOutputFormat)}
                    data-testid="editor-format"
                    className={cn(inputClass, "font-mono")}
                  >
                    {OUTPUT_FORMATS.map((f) => (
                      <option key={f.id} value={f.id}>
                        {f.label}
                      </option>
                    ))}
                  </select>
                </label>
              </div>

              <label className="block space-y-1 text-[12px] font-medium text-muted">
                <span>
                  {kindMode === "skill"
                    ? "Playbook instructions & sections (use {{field}} for live record fields)"
                    : "Template content (use {{field}} where a record value goes)"}
                </span>
                <textarea
                  value={body}
                  onChange={(e) => setBody(e.target.value)}
                  maxLength={TEMPLATE_MAX}
                  rows={8}
                  data-testid="editor-body"
                  className="w-full rounded-md border border-border bg-bg p-3 font-mono text-[12.5px] leading-5 text-fg placeholder:text-faint focus:border-fg focus:outline-none"
                />
                <span
                  className={cn(
                    "block text-[11.5px] font-normal",
                    bodyTooLong ? "text-late" : "text-faint",
                  )}
                >
                  {body.length.toLocaleString("en-US")} of {TEMPLATE_MAX.toLocaleString("en-US")}{" "}
                  characters{bodyTooLong ? " (exceeds limit)" : ""}
                </span>
              </label>

              {knownFields.length > 0 && (
                <div className="space-y-1.5" data-testid="editor-known-fields">
                  <p className="text-[11.5px] text-muted">
                    Insert record placeholder:
                  </p>
                  <div className="flex flex-wrap gap-1.5">
                    {knownFields.slice(0, 14).map((f) => (
                      <button
                        key={f.name}
                        type="button"
                        onClick={() => setBody((prev) => `${prev}{{${f.name}}}`)}
                        className="cursor-pointer rounded border border-border bg-surface px-2 py-0.5 font-mono text-[11.5px] text-muted transition-colors hover:border-border-strong hover:text-fg"
                      >
                        {f.label}
                      </button>
                    ))}
                  </div>
                </div>
              )}

              <div className="grid grid-cols-1 gap-3 sm:grid-cols-2">
                <label className="block space-y-1 text-[12px] font-medium text-muted">
                  <span>Style notes (tone, layout, sign-off)</span>
                  <input
                    type="text"
                    value={notes}
                    onChange={(e) => setNotes(e.target.value)}
                    maxLength={1800}
                    placeholder="Concise executive tone, include PO reference"
                    data-testid="editor-style-notes"
                    className={inputClass}
                  />
                </label>

                <label className="block space-y-1 text-[12px] font-medium text-muted">
                  <span>Share with (roles or emails, comma separated)</span>
                  <input
                    type="text"
                    value={share}
                    onChange={(e) => setShare(e.target.value)}
                    placeholder={(list?.share_roles ?? []).slice(0, 3).join(", ") || "Private"}
                    data-testid="editor-share"
                    className={inputClass}
                  />
                </label>
              </div>

              <p className="text-[12px] text-faint">
                Prices, amounts, and pay terms stay out of saved templates and are filled at use time.
              </p>

              {problem && (
                <p
                  role="alert"
                  data-testid="editor-problem"
                  className="rounded-md border border-late/30 bg-late-soft px-3 py-2 text-[12.5px] text-late"
                >
                  {problem}
                </p>
              )}
            </form>
          )}
        </div>

        {/* Footer */}
        <div className="flex items-center justify-end gap-2 border-t border-border bg-surface/50 px-6 py-3.5">
          <button
            type="button"
            onClick={onClose}
            className="inline-flex h-8 cursor-pointer items-center rounded-md px-3 text-[12.5px] text-muted transition-colors hover:bg-hover hover:text-fg"
          >
            Cancel
          </button>
          {(entryMode === "create" || isEditing) && (
            <button
              type="submit"
              form="template-editor-form"
              disabled={saving || extracting || !name.trim() || !body.trim() || bodyTooLong}
              data-testid="editor-save-btn"
              className="inline-flex h-8 cursor-pointer items-center gap-1.5 rounded-md bg-fg px-3.5 text-[12.5px] font-medium text-bg transition-opacity hover:opacity-90 disabled:cursor-not-allowed disabled:opacity-50"
            >
              {saving && <Loader2 className="size-3.5 animate-spin" aria-hidden />}
              <span>
                {saving
                  ? "Saving..."
                  : isEditing
                    ? "Save changes"
                    : kindMode === "skill"
                      ? "Save skill"
                      : "Save template"}
              </span>
            </button>
          )}
        </div>
      </div>
    </div>
  );
}
