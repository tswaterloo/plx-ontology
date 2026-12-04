"use client";

import {
  ArrowUpRight,
  BookOpen,
  FileCode2,
  FileSpreadsheet,
  FileText,
  FolderUp,
  Plus,
  Presentation,
  Search,
  X,
} from "@/lib/icons";
import { useRouter } from "next/navigation";
import { useCallback, useEffect, useMemo, useRef, useState } from "react";
import { refusal } from "@/components/templates";
import { LoadProblem } from "@/components/ui/notice";
import { deleteTemplate, getLearnedTemplates, getTemplates } from "@/lib/api";
import { cn } from "@/lib/cn";
import { plainError } from "@/lib/errors";
import { formatDate } from "@/lib/format";
import type { LearnedTemplate, Template, TemplateList } from "@/lib/types";
import { BrandKitPanel } from "./brand-kit-panel";
import { getBrandKit, getRepoTemplates } from "./studio-api";
import {
  buildUnifiedStudioItems,
  type BrandKit,
  type RepoTemplateEntry,
  type StudioTemplateItem,
  type TemplateCategoryFilter,
  type TemplateFormatFilter,
  type TemplateOutputFormat,
} from "./studio-types";
import { TemplateEditorModal } from "./template-editor-modal";
import { TemplatePreviewModal } from "./template-preview-modal";

const CATEGORY_TABS: readonly { id: TemplateCategoryFilter; label: string }[] = [
  { id: "all", label: "All" },
  { id: "mine", label: "My templates" },
  { id: "skills", label: "Custom skills" },
  { id: "repo", label: "Structured" },
  { id: "learned", label: "Learned" },
];

const FORMAT_FILTERS: readonly { id: TemplateFormatFilter; label: string }[] = [
  { id: "all", label: "All" },
  { id: "xlsx", label: ".xlsx" },
  { id: "docx", label: ".docx" },
  { id: "pptx", label: ".pptx" },
  { id: "pdf", label: ".pdf" },
  { id: "md", label: ".md" },
];

function FormatGlyph({ format, isSkill }: { format: TemplateOutputFormat; isSkill: boolean }) {
  const cls = "size-4 shrink-0 text-muted";
  if (isSkill) return <BookOpen className={cls} strokeWidth={1.75} aria-hidden />;
  switch (format) {
    case "xlsx":
      return <FileSpreadsheet className={cls} strokeWidth={1.75} aria-hidden />;
    case "pptx":
      return <Presentation className={cls} strokeWidth={1.75} aria-hidden />;
    case "md":
      return <FileCode2 className={cls} strokeWidth={1.75} aria-hidden />;
    case "docx":
    case "pdf":
    default:
      return <FileText className={cls} strokeWidth={1.75} aria-hidden />;
  }
}

function matchesCategory(item: StudioTemplateItem, category: TemplateCategoryFilter): boolean {
  switch (category) {
    case "mine":
      return (item.source === "mine" || item.source === "shared") && !item.isSkill;
    case "skills":
      return item.isSkill;
    case "repo":
      return item.source === "repo";
    case "learned":
      return item.source === "learned";
    case "all":
    default:
      return true;
  }
}

export interface TemplatesSkillsStudioProps {
  initialCategory?: TemplateCategoryFilter;
}

/** Clean, editorial Templates & Custom Skills directory (hairline rows, zero card clutter). */
export function TemplatesSkillsStudio({
  initialCategory = "all",
}: TemplatesSkillsStudioProps) {
  const router = useRouter();

  const [loading, setLoading] = useState(true);
  const [loadError, setLoadError] = useState<string | null>(null);
  const [reloadRound, setReloadRound] = useState(0);

  const [templateList, setTemplateList] = useState<TemplateList | null>(null);
  const [repoTemplates, setRepoTemplates] = useState<RepoTemplateEntry[]>([]);
  const [learnedTemplates, setLearnedTemplates] = useState<LearnedTemplate[]>([]);

  const [category, setCategory] = useState<TemplateCategoryFilter>(initialCategory);
  const [formatFilter, setFormatFilter] = useState<TemplateFormatFilter>("all");
  const [query, setQuery] = useState("");

  const [previewItem, setPreviewItem] = useState<StudioTemplateItem | null>(null);
  const [editorState, setEditorState] = useState<{
    open: boolean;
    mode: "create" | "upload";
    editing: Template | null;
  }>({ open: false, mode: "create", editing: null });

  const [confirmDeleteId, setConfirmDeleteId] = useState<number | null>(null);
  const [deletingId, setDeletingId] = useState<number | null>(null);
  const [actionError, setActionError] = useState<string | null>(null);

  const mountedRef = useRef(true);
  const deleteBusyRef = useRef(false);

  useEffect(() => {
    mountedRef.current = true;
    return () => {
      mountedRef.current = false;
    };
  }, []);

  useEffect(() => {
    setCategory(initialCategory);
  }, [initialCategory]);

  useEffect(() => {
    const ctl = new AbortController();
    if (reloadRound === 0) setLoading(true);
    setLoadError(null);

    Promise.allSettled([
      getTemplates(ctl.signal),
      getRepoTemplates(ctl.signal),
      getLearnedTemplates(ctl.signal),
    ])
      .then(([savedRes, repoRes, learnedRes]) => {
        if (ctl.signal.aborted) return;
        const allFailed =
          savedRes.status === "rejected" &&
          repoRes.status === "rejected" &&
          learnedRes.status === "rejected";
        if (allFailed) {
          setLoadError(plainError(savedRes.reason));
          return;
        }
        if (savedRes.status === "fulfilled") {
          setTemplateList(savedRes.value);
        }
        if (repoRes.status === "fulfilled" && Array.isArray(repoRes.value?.templates)) {
          setRepoTemplates(repoRes.value.templates);
        }
        if (
          learnedRes.status === "fulfilled" &&
          learnedRes.value?.status === "read" &&
          Array.isArray(learnedRes.value.templates)
        ) {
          setLearnedTemplates(learnedRes.value.templates);
        }
      })
      .finally(() => {
        if (!ctl.signal.aborted) setLoading(false);
      });

    return () => ctl.abort();
  }, [reloadRound]);

  const reload = useCallback(() => {
    setReloadRound((n) => n + 1);
  }, []);

  const allItems = useMemo(
    () =>
      buildUnifiedStudioItems({
        saved: templateList?.templates ?? [],
        repo: repoTemplates,
        learned: learnedTemplates,
      }),
    [learnedTemplates, repoTemplates, templateList],
  );

  const counts = useMemo(() => {
    return {
      all: allItems.length,
      mine: allItems.filter((i) => matchesCategory(i, "mine")).length,
      skills: allItems.filter((i) => matchesCategory(i, "skills")).length,
      repo: allItems.filter((i) => matchesCategory(i, "repo")).length,
      learned: allItems.filter((i) => matchesCategory(i, "learned")).length,
    };
  }, [allItems]);

  const filtered = useMemo(() => {
    const needle = query.trim().toLowerCase();
    return allItems.filter((item) => {
      if (!matchesCategory(item, category)) return false;
      if (formatFilter !== "all" && item.format !== formatFilter) return false;
      if (!needle) return true;
      return (
        item.title.toLowerCase().includes(needle) ||
        item.description.toLowerCase().includes(needle) ||
        item.docTypeLabel.toLowerCase().includes(needle) ||
        item.formatLabel.toLowerCase().includes(needle) ||
        item.sourceLabel.toLowerCase().includes(needle) ||
        item.fields.some((f) => f.toLowerCase().includes(needle)) ||
        item.tags.some((t) => t.toLowerCase().includes(needle))
      );
    });
  }, [allItems, category, formatFilter, query]);

  const handleUseInAsk = useCallback(
    (prompt: string) => {
      router.push(`/ask?q=${encodeURIComponent(prompt)}`);
    },
    [router],
  );

  const handleInlineDelete = async (id: number) => {
    if (deleteBusyRef.current) return;
    deleteBusyRef.current = true;
    setActionError(null);
    setDeletingId(id);
    try {
      await deleteTemplate(id);
      if (!mountedRef.current) return;
      setConfirmDeleteId(null);
      reload();
    } catch (err) {
      if (mountedRef.current) setActionError(refusal(err));
    } finally {
      deleteBusyRef.current = false;
      if (mountedRef.current) setDeletingId(null);
    }
  };

  return (
    <section
      aria-labelledby="templates-studio-heading"
      data-testid="templates-skills-studio"
      className="space-y-6"
    >
      {/* Crisp Open Typographic Header */}
      <div className="flex flex-wrap items-end justify-between gap-4">
        <div className="space-y-1">
          <div className="flex items-baseline gap-2.5">
            <h2
              id="templates-studio-heading"
              className="text-[18px] font-semibold tracking-[-0.02em] text-fg"
            >
              Templates &amp; Skills
            </h2>
            {!loading && (
              <span className="num text-[12.5px] text-faint" data-testid="templates-total-count">
                {filtered.length} of {allItems.length}
              </span>
            )}
          </div>
          <p className="max-w-[68ch] text-[13px] leading-5 text-muted">
            Structured company blueprints, learned layouts, personal templates, and reusable Ask
            playbooks ready to preview, fill, or launch.
          </p>
        </div>

        <div className="flex flex-wrap items-center gap-2">
          <button
            type="button"
            onClick={() => setEditorState({ open: true, mode: "upload", editing: null })}
            data-testid="studio-upload-template-btn"
            className="inline-flex h-8 cursor-pointer items-center gap-1.5 rounded-md border border-border bg-bg px-3 text-[12.5px] font-medium text-fg transition-colors hover:border-border-strong hover:bg-hover"
          >
            <FolderUp className="size-3.5 text-muted" aria-hidden />
            <span>Upload file</span>
          </button>
          <button
            type="button"
            onClick={() => setEditorState({ open: true, mode: "create", editing: null })}
            data-testid="studio-new-template-btn"
            className="inline-flex h-8 cursor-pointer items-center gap-1.5 rounded-md bg-fg px-3.5 text-[12.5px] font-medium text-bg transition-opacity hover:opacity-90"
          >
            <Plus className="size-3.5" aria-hidden />
            <span>New template</span>
          </button>
        </div>
      </div>

      {/* Horizontal Filter Bar: Category Underline Tabs + Quiet Format Filter + Search */}
      <div className="flex flex-wrap items-center justify-between gap-4 border-b border-border pb-3">
        <div className="flex flex-wrap items-center gap-5" role="tablist" aria-label="Template source">
          {CATEGORY_TABS.map((tab) => {
            const active = category === tab.id;
            const count = counts[tab.id];
            return (
              <button
                key={tab.id}
                type="button"
                role="tab"
                aria-selected={active}
                data-testid={`templates-cat-${tab.id}`}
                onClick={() => setCategory(tab.id)}
                className={cn(
                  "relative -mb-[13px] inline-flex cursor-pointer items-center gap-1.5 pb-3 text-[13px] transition-colors",
                  active
                    ? "font-medium text-fg after:absolute after:inset-x-0 after:bottom-0 after:h-[2px] after:bg-fg"
                    : "text-muted hover:text-fg",
                )}
              >
                <span>{tab.label}</span>
                {!loading && (
                  <span className="num text-[11.5px] text-faint">{count}</span>
                )}
              </button>
            );
          })}
        </div>

        <div className="flex flex-wrap items-center gap-3">
          {/* Quiet Monospace Format Filter */}
          <div
            className="flex items-center gap-1 text-[12px]"
            role="group"
            aria-label="Filter by format"
            data-testid="templates-format-filter"
          >
            {FORMAT_FILTERS.map((fmt) => {
              const active = formatFilter === fmt.id;
              return (
                <button
                  key={fmt.id}
                  type="button"
                  aria-pressed={active}
                  data-testid={`templates-fmt-${fmt.id}`}
                  onClick={() => setFormatFilter(fmt.id)}
                  className={cn(
                    "cursor-pointer rounded px-2 py-1 transition-colors",
                    fmt.id !== "all" && "font-mono",
                    active
                      ? "bg-surface-2 font-medium text-fg"
                      : "text-muted hover:bg-hover hover:text-fg",
                  )}
                >
                  {fmt.label}
                </button>
              );
            })}
          </div>

          {/* Hairline Search Input */}
          <div className="relative w-52 sm:w-60">
            <Search
              className="pointer-events-none absolute top-1/2 left-2.5 size-3.5 -translate-y-1/2 text-faint"
              strokeWidth={2}
              aria-hidden
            />
            <input
              type="search"
              value={query}
              onChange={(e) => setQuery(e.target.value)}
              placeholder="Search templates..."
              aria-label="Search templates and skills"
              data-testid="templates-search-input"
              className="h-8 w-full rounded-md border border-border bg-bg pr-7 pl-8 text-[12.5px] text-fg placeholder:text-faint focus:border-fg focus:outline-none"
            />
            {query && (
              <button
                type="button"
                onClick={() => setQuery("")}
                aria-label="Clear template search"
                className="absolute top-1/2 right-1.5 flex size-5 -translate-y-1/2 cursor-pointer items-center justify-center rounded text-muted hover:text-fg"
              >
                <X className="size-3.5" aria-hidden />
              </button>
            )}
          </div>
        </div>
      </div>

      {loadError && !loading && (
        <div data-testid="templates-load-error">
          <LoadProblem message={loadError} onRetry={reload} />
        </div>
      )}

      {actionError && (
        <p
          role="alert"
          data-testid="templates-action-error"
          className="rounded-md border border-late/30 bg-late-soft px-3 py-2 text-[12.5px] text-late"
        >
          {actionError}
        </p>
      )}

      {/* Editorial List / Table Rows */}
      {loading ? (
        <div className="divide-y divide-border border-b border-border" aria-busy="true" data-testid="templates-loading">
          {[0, 1, 2, 3].map((i) => (
            <div key={i} className="flex items-center justify-between gap-4 py-4">
              <div className="space-y-2">
                <div className="h-4 w-56 rounded bg-surface-2 skeleton-shimmer" />
                <div className="h-3 w-96 max-w-[70vw] rounded bg-surface-2 skeleton-shimmer" />
              </div>
              <div className="h-4 w-24 rounded bg-surface-2 skeleton-shimmer" />
            </div>
          ))}
        </div>
      ) : filtered.length === 0 ? (
        <div
          className="flex flex-col items-start gap-2 border-b border-border py-12"
          data-testid="templates-empty"
        >
          <p className="text-[14px] font-medium text-fg">
            {query.trim()
              ? `No templates match "${query.trim()}"`
              : "No templates in this view yet"}
          </p>
          <p className="max-w-[54ch] text-[13px] text-muted">
            {query.trim() || category !== "all" || formatFilter !== "all"
              ? "Clear your search or switch filters to see all structured, learned, and personal templates."
              : "Upload an existing Word, Excel, or PowerPoint file or create a reusable template or skill playbook."}
          </p>
          <div className="mt-2 flex flex-wrap items-center gap-2">
            {(query.trim() || category !== "all" || formatFilter !== "all") && (
              <button
                type="button"
                onClick={() => {
                  setQuery("");
                  setCategory("all");
                  setFormatFilter("all");
                }}
                className="inline-flex h-8 cursor-pointer items-center rounded-md border border-border bg-bg px-3 text-[12.5px] font-medium text-fg hover:bg-hover"
              >
                Reset filters
              </button>
            )}
            <button
              type="button"
              onClick={() => setEditorState({ open: true, mode: "create", editing: null })}
              className="inline-flex h-8 cursor-pointer items-center gap-1.5 rounded-md bg-fg px-3 text-[12.5px] font-medium text-bg hover:opacity-90"
            >
              <Plus className="size-3.5" aria-hidden />
              <span>New template</span>
            </button>
          </div>
        </div>
      ) : (
        <div data-testid="templates-list">
          {/* Quiet Table Column Headers */}
          <div className="hidden grid-cols-[minmax(0,1fr)_64px_124px_108px_220px] items-center gap-4 border-b border-border pb-2 text-[11.5px] font-medium text-faint md:grid">
            <span>Template</span>
            <span>Format</span>
            <span>Source</span>
            <span>Updated</span>
            <span className="text-right">Actions</span>
          </div>

          <div className="divide-y divide-border border-b border-border">
            {filtered.map((item) => {
              const saved = item.rawTemplate;
              const isOwned = Boolean(saved?.mine);
              const isConfirming = isOwned && saved && confirmDeleteId === saved.id;
              const isDeleting = isOwned && saved && deletingId === saved.id;

              const detailParts: string[] = [];
              if (item.tabs && item.tabs.length > 0) {
                detailParts.push(`${item.tabs.length} sections`);
              }
              if (item.fields.length > 0) {
                detailParts.push(
                  `${item.fields.length} ${item.fields.length === 1 ? "field" : "fields"}`,
                );
              }
              if (item.ownerNote) {
                detailParts.push(item.ownerNote);
              }

              const updatedLabel = item.updatedAt
                ? formatDate(item.updatedAt, { short: true }) || item.updatedAt.slice(0, 10)
                : item.uses
                  ? `${item.uses} uses`
                  : "Pinned";

              return (
                <article
                  key={item.key}
                  data-testid="template-gallery-row"
                  data-source={item.source}
                  data-format={item.format}
                  className="group grid grid-cols-1 items-center gap-3 py-4 transition-colors hover:bg-hover/40 md:grid-cols-[minmax(0,1fr)_64px_124px_108px_220px] md:gap-4"
                >
                  {/* Title, Description & Quiet Metadata */}
                  <div className="flex min-w-0 items-start gap-3">
                    <div className="mt-0.5">
                      <FormatGlyph format={item.format} isSkill={item.isSkill} />
                    </div>
                    <div className="min-w-0 flex-1 space-y-1">
                      <div className="flex flex-wrap items-baseline gap-x-2 gap-y-0.5">
                        <button
                          type="button"
                          onClick={() => setPreviewItem(item)}
                          className="cursor-pointer text-left text-[14px] font-medium tracking-[-0.01em] text-fg underline-offset-4 hover:underline"
                        >
                          {item.title}
                        </button>
                        <span className="font-mono text-[11.5px] text-faint md:hidden">
                          {item.formatLabel}
                        </span>
                      </div>
                      <p className="line-clamp-2 text-[13px] leading-[1.45] text-muted">
                        {item.description}
                      </p>
                      {detailParts.length > 0 && (
                        <p className="text-[11.5px] text-faint">{detailParts.join(" · ")}</p>
                      )}
                    </div>
                  </div>

                  {/* Quiet Monospace Format */}
                  <span className="hidden font-mono text-[12px] text-muted md:block">
                    {item.formatLabel}
                  </span>

                  {/* Quiet Source Label */}
                  <span className="hidden truncate text-[12.5px] text-muted md:block">
                    {item.sourceLabel}
                  </span>

                  {/* Updated / Uses */}
                  <span className="num hidden truncate text-[12px] text-faint md:block">
                    {updatedLabel}
                  </span>

                  {/* Clean Inline Actions */}
                  <div className="flex flex-wrap items-center gap-1 md:justify-end">
                    {isConfirming && saved ? (
                      <>
                        <button
                          type="button"
                          disabled={Boolean(isDeleting)}
                          onClick={() => void handleInlineDelete(saved.id)}
                          data-testid="template-row-delete-confirm"
                          className="inline-flex h-7 cursor-pointer items-center rounded border border-late/40 bg-late-soft px-2.5 text-[12px] font-medium text-late hover:bg-late/20 disabled:opacity-50"
                        >
                          {isDeleting ? "Deleting..." : "Confirm"}
                        </button>
                        <button
                          type="button"
                          disabled={Boolean(isDeleting)}
                          onClick={() => setConfirmDeleteId(null)}
                          className="inline-flex h-7 cursor-pointer items-center rounded px-2 text-[12px] text-muted hover:text-fg"
                        >
                          Cancel
                        </button>
                      </>
                    ) : (
                      <>
                        <button
                          type="button"
                          onClick={() => setPreviewItem(item)}
                          data-testid="template-row-preview"
                          className="inline-flex h-7 cursor-pointer items-center rounded px-2 text-[12px] font-medium text-muted transition-colors hover:bg-hover hover:text-fg"
                        >
                          Preview
                        </button>
                        <button
                          type="button"
                          onClick={() => handleUseInAsk(item.askPrompt)}
                          data-testid="template-row-use-ask"
                          className="inline-flex h-7 cursor-pointer items-center gap-1 rounded px-2 text-[12px] font-medium text-fg transition-colors hover:bg-hover"
                        >
                          <span>Ask</span>
                          <ArrowUpRight className="size-3 text-muted" aria-hidden />
                        </button>
                        {isOwned && saved && (
                          <>
                            <button
                              type="button"
                              onClick={() =>
                                setEditorState({ open: true, mode: "create", editing: saved })
                              }
                              data-testid="template-row-edit"
                              className="inline-flex h-7 cursor-pointer items-center rounded px-2 text-[12px] text-muted transition-colors hover:bg-hover hover:text-fg"
                            >
                              Edit
                            </button>
                            <button
                              type="button"
                              onClick={() => setConfirmDeleteId(saved.id)}
                              data-testid="template-row-delete"
                              className="inline-flex h-7 cursor-pointer items-center rounded px-2 text-[12px] text-muted transition-colors hover:text-late"
                            >
                              Delete
                            </button>
                          </>
                        )}
                      </>
                    )}
                  </div>
                </article>
              );
            })}
          </div>
        </div>
      )}

      {/* Full-Size Preview & Fill Modal */}
      {previewItem && (
        <TemplatePreviewModal
          key={previewItem.key}
          item={previewItem}
          onClose={() => setPreviewItem(null)}
          onUseInAsk={(prompt) => {
            setPreviewItem(null);
            handleUseInAsk(prompt);
          }}
          onEdit={(item) => {
            if (item.rawTemplate) {
              setEditorState({ open: true, mode: "create", editing: item.rawTemplate });
            }
          }}
          onDeleted={reload}
        />
      )}

      {/* Create / Upload / Edit Modal */}
      {editorState.open && (
        <TemplateEditorModal
          key={
            editorState.editing
              ? `edit:${editorState.editing.id}`
              : `new:${editorState.mode}:${category === "skills" ? "skill" : "template"}`
          }
          list={templateList}
          editing={editorState.editing}
          initialMode={editorState.mode}
          initialKind={category === "skills" ? "skill" : "template"}
          onClose={() => setEditorState({ open: false, mode: "create", editing: null })}
          onSaved={() => {
            setEditorState({ open: false, mode: "create", editing: null });
            reload();
          }}
        />
      )}
    </section>
  );
}

/** Standalone Brand & Logo workspace settings tab view. */
export function BrandSettingsTab() {
  const [kit, setKit] = useState<BrandKit | null>(null);
  const [loading, setLoading] = useState(true);
  const [loadError, setLoadError] = useState<string | null>(null);
  const [round, setRound] = useState(0);

  useEffect(() => {
    const ctl = new AbortController();
    if (round === 0) setLoading(true);
    setLoadError(null);
    getBrandKit(ctl.signal)
      .then((data) => {
        if (!ctl.signal.aborted) setKit(data);
      })
      .catch((err) => {
        if (!ctl.signal.aborted) setLoadError(plainError(err));
      })
      .finally(() => {
        if (!ctl.signal.aborted) setLoading(false);
      });
    return () => ctl.abort();
  }, [round]);

  return (
    <div className="space-y-4">
      {loadError && !loading && (
        <LoadProblem message={loadError} onRetry={() => setRound((n) => n + 1)} />
      )}
      <BrandKitPanel kit={kit} loading={loading} onUpdated={setKit} />
    </div>
  );
}
