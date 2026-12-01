"use client";

import * as React from "react";
import {
  ALL_MCP_SOURCE_IDS,
  ASK_DEPARTMENTS,
  ASK_MODES,
  DEPARTMENT_SKILLS,
  DISPLAY_FORMATS,
  MCP_SOURCES,
  SLASH_COMMANDS,
  filterSkills,
  filterSlashCommands,
  parseSlashInput,
  type AskDepartment,
  type AskDisplayFormatId,
  type AskModeId,
  type AskSlashCommand,
  type AskSkillSpec,
  type McpSourceId,
} from "@/lib/ask-commands";
import { cn } from "@/lib/cn";
import { useGlass, useLiquidGlide } from "@/app/(w)/glass";
import { VoiceMicButton } from "./voice-mic-button";
import {
  ArrowLeft,
  BarChart3,
  BookOpen,
  Building2,
  Check,
  ChevronDown,
  ChevronRight,
  Clock,
  Database,
  FileSpreadsheet,
  FileText,
  LayoutGrid,
  Paperclip,
  Plus,
  Search,
  Send,
  ShieldCheck,
  Slash,
  Sparkles,
  Table2,
  X,
  Zap,
} from "@/lib/icons";

export interface AskOptionalityState {
  mode: AskModeId;
  format: AskDisplayFormatId;
  sources: McpSourceId[];
  skillId: string | null;
}

export interface AskScopeOption {
  id: string;
  label: string;
  hint: string;
}

export const DEFAULT_OPTIONALITY_STATE: AskOptionalityState = {
  mode: "auto",
  format: "brief",
  sources: [...ALL_MCP_SOURCE_IDS],
  skillId: null,
};

export interface AskCommandBarProps {
  value?: AskOptionalityState;
  onChange?: (next: AskOptionalityState) => void;
  /** Optional live text from the Ask input; typing `/` triggers and filters the command menu. */
  inputText?: string;
  /** Optional externally fetched skills list from `/api/ask/optionality`. */
  skills?: readonly AskSkillSpec[];
  slashOpen?: boolean;
  onSlashOpenChange?: (open: boolean) => void;
  onSelectCommand?: (command: AskSlashCommand) => void;
  onSelectSkill?: (skill: AskSkillSpec) => void;
  /** Optional file attachment trigger tucked cleanly into the compact `+` Tools popover. */
  onAttachClick?: () => void;
  /** Optional voice dictation callback when rendered standalone outside AskBox. */
  onVoiceTranscript?: (text: string) => void;
  onVoiceInterim?: (interim: string) => void;
  /** Optional department scopes rendered as a single compact `Scope: All Petra ▾` dropdown pill. */
  scopes?: readonly AskScopeOption[];
  scopeId?: string;
  onScopeChange?: (id: string) => void;
  /** Open popovers above the bar (e.g. docked bottom composer). */
  dropUp?: boolean;
  /** Compact borderless mode when nested inside the docked Ask composer. */
  compact?: boolean;
  /**
   * Layout mode:
   * - `compact`: iconic de-bloated bottom utility row (`+ Tools`, `Scope ▾`, compact Mode pill + subtle active badges)
   * - `all` | `top` | `bottom`: legacy standalone/split layout kept for backwards compatibility
   */
  slot?: "compact" | "all" | "top" | "bottom";
  disabled?: boolean;
  className?: string;
}

type PopoverKind = "tools" | "mode" | "scope" | "slash" | "skills" | "sources" | "format" | null;

function ModeIcon({ id }: { id: AskModeId }) {
  if (id === "fast") return <Zap className="size-3 shrink-0" aria-hidden />;
  if (id === "deep") return <Search className="size-3 shrink-0" aria-hidden />;
  if (id === "builder") return <FileSpreadsheet className="size-3 shrink-0" aria-hidden />;
  if (id === "action") return <Send className="size-3 shrink-0" aria-hidden />;
  return <Sparkles className="size-3 shrink-0" aria-hidden />;
}

function FormatIcon({ id }: { id: AskDisplayFormatId }) {
  if (id === "table") return <Table2 className="size-3 shrink-0" aria-hidden />;
  if (id === "chart") return <BarChart3 className="size-3 shrink-0" aria-hidden />;
  if (id === "cards") return <LayoutGrid className="size-3 shrink-0" aria-hidden />;
  if (id === "timeline") return <Clock className="size-3 shrink-0" aria-hidden />;
  if (id === "evidence") return <ShieldCheck className="size-3 shrink-0" aria-hidden />;
  return <FileText className="size-3 shrink-0" aria-hidden />;
}

const CATEGORY_LABEL: Record<AskSlashCommand["category"], string> = {
  research: "Research",
  build: "Build",
  lookup: "Lookup",
  action: "Action",
  control: "System",
};

const COMPACT_PILL_BASE =
  "inline-flex h-7 shrink-0 items-center gap-1.5 rounded-[999px] border px-2.5 text-[12px] font-medium whitespace-nowrap transition-[background-color,border-color,color,transform] duration-150 active:scale-[0.98] motion-reduce:transition-none cursor-pointer disabled:opacity-50";

/**
 * Apple Liquid Glass composer toolbar for Ask:
 * - In `compact` mode (default inside AskBox): collapses Commands, Playbooks, Sources, Format,
 *   and Attach into ONE sleek `+` Tools menu, collapses the 6 department tabs into ONE `Scope ▾`
 *   dropdown pill, and collapses the 5 mode buttons into ONE compact Mode pill.
 * - Typing `/` directly in the composer still auto-opens the filterable Slash Commands popover.
 */
export function AskCommandBar({
  value,
  onChange,
  inputText = "",
  skills = DEPARTMENT_SKILLS,
  slashOpen,
  onSlashOpenChange,
  onSelectCommand,
  onSelectSkill,
  onAttachClick,
  onVoiceTranscript,
  onVoiceInterim,
  scopes,
  scopeId = "all",
  onScopeChange,
  dropUp = false,
  compact = false,
  slot = "all",
  disabled = false,
  className,
}: AskCommandBarProps) {
  const isCompactMode = slot === "compact";
  const showTop = slot === "all" || slot === "top";
  const showBottom = slot === "all" || slot === "bottom";
  const handleAutoSlash = isCompactMode || showTop;

  const [internal, setInternal] = React.useState<AskOptionalityState>(DEFAULT_OPTIONALITY_STATE);
  const state = value ?? internal;

  const commit = React.useCallback(
    (patch: Partial<AskOptionalityState>) => {
      const next: AskOptionalityState = {
        ...state,
        ...patch,
      };
      if (!value) setInternal(next);
      onChange?.(next);
    },
    [onChange, state, value],
  );

  const [openMenu, setOpenMenu] = React.useState<PopoverKind>(null);
  const [slashFilter, setSlashFilter] = React.useState("");
  const [activeCmdIdx, setActiveCmdIdx] = React.useState(0);
  const [dept, setDept] = React.useState<AskDepartment>("all");
  const [skillQuery, setSkillQuery] = React.useState("");

  const containerRef = React.useRef<HTMLDivElement>(null);
  const toolsBtnRef = React.useRef<HTMLButtonElement>(null);
  const scopeBtnRef = React.useRef<HTMLButtonElement>(null);
  const modeBtnRef = React.useRef<HTMLButtonElement>(null);
  const slashBtnRef = React.useRef<HTMLButtonElement>(null);
  const skillsBtnRef = React.useRef<HTMLButtonElement>(null);
  const sourcesBtnRef = React.useRef<HTMLButtonElement>(null);
  const formatBtnRef = React.useRef<HTMLButtonElement>(null);
  const [anchorLeft, setAnchorLeft] = React.useState<number | null>(null);
  const modeWrapRef = React.useRef<HTMLDivElement>(null);
  const modeTrackGlass = useGlass<HTMLDivElement>({
    bezel: 11,
    depth: 32,
    blur: 1.0,
    saturate: 1.85,
    dispersion: 0.18,
  });
  const setModeWrap = React.useCallback(
    (el: HTMLDivElement | null) => {
      modeWrapRef.current = el;
      modeTrackGlass(el);
    },
    [modeTrackGlass],
  );
  const modeLensRef = useLiquidGlide(modeWrapRef, {
    itemSelector: "button",
    activeSelector: 'button[aria-pressed="true"]',
    axis: "horizontal",
    hoverFollow: true,
    fadeWhenIdle: false,
    activeKey: state.mode,
    stiffness: 380,
    damping: 32,
  });
  const autoSlashRef = React.useRef(false);
  const dismissedSlashRef = React.useRef(false);
  const openMenuRef = React.useRef<PopoverKind>(openMenu);
  openMenuRef.current = openMenu;
  const [autoDropUp, setAutoDropUp] = React.useState(false);
  const [narrow, setNarrow] = React.useState(false);

  React.useEffect(() => {
    if (!showTop || typeof window === "undefined") return;
    const el = containerRef.current;
    if (!el) return;
    const measure = () => {
      const w = el.getBoundingClientRect().width;
      if (w > 0) setNarrow(w < 580);
    };
    measure();
    if (typeof ResizeObserver === "undefined") return;
    const ro = new ResizeObserver(measure);
    ro.observe(el);
    return () => ro.disconnect();
  }, [showTop]);

  const parsedInput = React.useMemo(() => parseSlashInput(inputText), [inputText]);

  // Open slash menu automatically when composer text starts with an unfinished `/query`
  React.useEffect(() => {
    if (!handleAutoSlash) return;
    if (slashOpen !== undefined) {
      autoSlashRef.current = false;
      setOpenMenu((prev) => (slashOpen ? "slash" : prev === "slash" ? null : prev));
      return;
    }
    if (!parsedInput.hasSlash) {
      dismissedSlashRef.current = false;
      if (openMenuRef.current !== "slash") {
        setSlashFilter("");
      }
      if (autoSlashRef.current && openMenuRef.current === "slash") {
        autoSlashRef.current = false;
        setSlashFilter("");
        setOpenMenu(null);
      }
      return;
    }
    if (!parsedInput.args && !parsedInput.exactCommand) {
      if (dismissedSlashRef.current) return;
      autoSlashRef.current = true;
      setOpenMenu("slash");
      setSlashFilter(parsedInput.filterQuery);
      setActiveCmdIdx(0);
    } else if (autoSlashRef.current && openMenuRef.current === "slash") {
      autoSlashRef.current = false;
      setSlashFilter("");
      setOpenMenu(null);
    }
  }, [handleAutoSlash, inputText, parsedInput.args, parsedInput.exactCommand, parsedInput.filterQuery, parsedInput.hasSlash, slashOpen]);

  const setMenu = React.useCallback(
    (next: PopoverKind) => {
      if (next === null) {
        if (parsedInput.hasSlash) {
          dismissedSlashRef.current = true;
        }
        autoSlashRef.current = false;
        setSlashFilter("");
      } else if (next === "slash") {
        dismissedSlashRef.current = false;
        setSlashFilter(parsedInput.hasSlash && !parsedInput.args ? parsedInput.filterQuery : "");
      }
      setOpenMenu(next);
      onSlashOpenChange?.(next === "slash");
      if (next === "slash") setActiveCmdIdx(0);
    },
    [onSlashOpenChange, parsedInput.args, parsedInput.filterQuery, parsedInput.hasSlash],
  );

  React.useLayoutEffect(() => {
    if (!openMenu || typeof window === "undefined") {
      setAutoDropUp(false);
      setAnchorLeft(null);
      return;
    }
    const rect = containerRef.current?.getBoundingClientRect();
    if (!rect) return;
    const below = window.innerHeight - rect.bottom;
    setAutoDropUp(slot === "bottom" ? true : below < 360 && rect.top > below);

    const triggerMap: Record<Exclude<PopoverKind, null>, HTMLButtonElement | null> = {
      tools: toolsBtnRef.current,
      scope: scopeBtnRef.current,
      mode: modeBtnRef.current,
      slash: slashBtnRef.current ?? toolsBtnRef.current,
      skills: skillsBtnRef.current ?? toolsBtnRef.current,
      sources: sourcesBtnRef.current ?? toolsBtnRef.current,
      format: formatBtnRef.current ?? toolsBtnRef.current,
    };
    const popWidthMap: Record<Exclude<PopoverKind, null>, number> = {
      tools: 280,
      scope: 300,
      mode: 280,
      slash: 420,
      skills: 480,
      sources: 400,
      format: 288,
    };
    const btn = triggerMap[openMenu];
    if (btn && rect.width > 0) {
      const btnRect = btn.getBoundingClientRect();
      const popWidth = Math.min(popWidthMap[openMenu], window.innerWidth - 24);
      const rawLeft = btnRect.left - rect.left;
      if (slot === "bottom" || isCompactMode) {
        const minLeft = Math.min(0, 12 - rect.left);
        const maxLeft = Math.max(0, window.innerWidth - rect.left - popWidth - 12);
        setAnchorLeft(Math.round(Math.max(minLeft, Math.min(rawLeft, maxLeft))));
      } else {
        const targetWidth = Math.min(popWidthMap[openMenu], rect.width);
        const clamped = Math.max(0, Math.min(rawLeft, Math.max(0, rect.width - targetWidth)));
        setAnchorLeft(Math.round(clamped));
      }
    } else {
      setAnchorLeft(0);
    }
  }, [isCompactMode, openMenu, slot]);

  const shouldDropUp = dropUp || slot === "bottom" || autoDropUp;

  React.useEffect(() => {
    if (!openMenu) return;
    const handleOutside = (event: MouseEvent) => {
      if (containerRef.current && !containerRef.current.contains(event.target as Node)) {
        setMenu(null);
      }
    };
    const handleEsc = (event: KeyboardEvent) => {
      if (event.key === "Escape") setMenu(null);
    };
    document.addEventListener("mousedown", handleOutside);
    document.addEventListener("keydown", handleEsc);
    return () => {
      document.removeEventListener("mousedown", handleOutside);
      document.removeEventListener("keydown", handleEsc);
    };
  }, [openMenu, setMenu]);

  const effectiveSlashQuery = parsedInput.hasSlash && !slashFilter ? parsedInput.filterQuery : slashFilter;
  const visibleCommands = React.useMemo(
    () => filterSlashCommands(effectiveSlashQuery, SLASH_COMMANDS),
    [effectiveSlashQuery],
  );

  React.useEffect(() => {
    setActiveCmdIdx((idx) => (visibleCommands.length === 0 ? 0 : Math.min(idx, visibleCommands.length - 1)));
  }, [visibleCommands.length]);

  const visibleSkills = React.useMemo(
    () => filterSkills(skillQuery, dept, skills),
    [dept, skillQuery, skills],
  );

  const activeSkill = React.useMemo(
    () => (state.skillId ? skills.find((s) => s.id === state.skillId) ?? null : null),
    [skills, state.skillId],
  );

  const chooseCommand = React.useCallback(
    (cmd: AskSlashCommand) => {
      commit({
        mode: cmd.mode,
        format: cmd.defaultFormat,
        sources: [...cmd.recommendedSources],
      });
      setSlashFilter("");
      setMenu(null);
      onSelectCommand?.(cmd);
    },
    [commit, onSelectCommand, setMenu],
  );

  const chooseSkill = React.useCallback(
    (skill: AskSkillSpec) => {
      commit({
        mode: skill.mode,
        format: skill.defaultFormat,
        sources: [...skill.sources],
        skillId: skill.id,
      });
      setMenu(null);
      onSelectSkill?.(skill);
    },
    [commit, onSelectSkill, setMenu],
  );

  const toggleSource = React.useCallback(
    (id: McpSourceId) => {
      const exists = state.sources.includes(id);
      const nextSources = exists
        ? state.sources.filter((s) => s !== id)
        : [...state.sources, id];
      // Prevent locking into zero sources unintentionally: keep at least one active.
      if (nextSources.length === 0) return;
      commit({ sources: nextSources });
    },
    [commit, state.sources],
  );

  const handleSlashKeyDown = (event: React.KeyboardEvent<HTMLInputElement>) => {
    if (event.key === "ArrowDown") {
      event.preventDefault();
      if (visibleCommands.length > 0) {
        setActiveCmdIdx((i) => (i + 1) % visibleCommands.length);
      }
      return;
    }
    if (event.key === "ArrowUp") {
      event.preventDefault();
      if (visibleCommands.length > 0) {
        setActiveCmdIdx((i) => (i - 1 + visibleCommands.length) % visibleCommands.length);
      }
      return;
    }
    if (event.key === "Enter" || event.key === "Tab") {
      const picked = visibleCommands[activeCmdIdx];
      if (picked) {
        event.preventDefault();
        chooseCommand(picked);
      }
      return;
    }
    if (event.key === "Escape") {
      event.preventDefault();
      setMenu(null);
    }
  };

  const activeModeSpec = ASK_MODES.find((m) => m.id === state.mode) ?? ASK_MODES[0];
  const activeFormatSpec = DISPLAY_FORMATS.find((f) => f.id === state.format) ?? DISPLAY_FORMATS[0];
  const allSourcesOn = state.sources.length === ALL_MCP_SOURCE_IDS.length;
  const activeScope = scopes?.find((s) => s.id === scopeId) ?? scopes?.[0] ?? null;
  const hasCustomTools = Boolean(activeSkill) || !allSourcesOn || state.format !== "brief";
  const toolsSubOpen = openMenu === "tools" || openMenu === "slash" || openMenu === "skills" || openMenu === "sources" || openMenu === "format";

  const popoverAnchorStyle = anchorLeft !== null ? ({ left: `${anchorLeft}px` } as React.CSSProperties) : undefined;
  const popSurface =
    "ask-pop-enter absolute left-0 z-50 rounded-2xl border border-border-strong/80 bg-[var(--w-canvas,var(--bg))] shadow-xl";

  return (
    <div
      ref={containerRef}
      data-testid={slot === "bottom" ? "ask-command-bar-bottom" : "ask-command-bar"}
      data-narrow={narrow ? "true" : undefined}
      className={cn(
        "relative",
        openMenu !== null ? "z-50" : slot === "bottom" ? "z-10" : "z-20",
        isCompactMode
          ? "inline-flex min-w-0 flex-wrap items-center gap-1.5"
          : slot === "bottom"
            ? "inline-flex shrink-0 items-center"
            : compact
              ? "py-0.5"
              : "rounded-[10px] border border-border bg-raised/90 px-2 py-1 shadow-sm backdrop-blur-md",
        className,
      )}
    >
      {isCompactMode ? (
        <div className="flex flex-wrap items-center gap-1.5">
          {/* 1. Unified `+` Tools button: tucks Attach, Commands, Playbooks, Sources, and Output Format cleanly away */}
          <button
            ref={toolsBtnRef}
            type="button"
            disabled={disabled}
            aria-expanded={toolsSubOpen}
            aria-label="Tools and options"
            title="Attach, commands, playbooks, sources, and output format"
            data-testid="ask-tools-trigger"
            onClick={() => setMenu(toolsSubOpen ? null : "tools")}
            className={cn(
              COMPACT_PILL_BASE,
              "px-2",
              toolsSubOpen || hasCustomTools
                ? "border-border-strong bg-bg/95 text-fg shadow-xs"
                : "border-border/75 bg-bg/65 text-muted hover:border-border-strong hover:bg-bg/90 hover:text-fg",
            )}
          >
            <Plus className="size-3.5 shrink-0" strokeWidth={2.1} aria-hidden />
            <span className="max-sm:hidden">Tools</span>
            {hasCustomTools && (
              <span
                className="size-1.5 rounded-[999px] bg-accent"
                aria-hidden
                data-testid="ask-tools-active-dot"
              />
            )}
          </button>

          {/* 2. Single compact Scope dropdown pill replacing the noisy 6-button department tab row */}
          {scopes && scopes.length > 0 && onScopeChange && activeScope && (
            <button
              ref={scopeBtnRef}
              type="button"
              disabled={disabled}
              aria-expanded={openMenu === "scope"}
              aria-haspopup="menu"
              aria-label={`Scope: ${activeScope.label}`}
              title={activeScope.hint}
              data-testid="ask-scope-trigger"
              onClick={() => setMenu(openMenu === "scope" ? null : "scope")}
              className={cn(
                COMPACT_PILL_BASE,
                openMenu === "scope" || activeScope.id !== "all"
                  ? "border-accent/35 bg-accent/10 text-fg"
                  : "border-border/75 bg-bg/65 text-muted hover:border-border-strong hover:bg-bg/90 hover:text-fg",
              )}
            >
              <Building2 className="size-3 shrink-0 opacity-75" strokeWidth={2} aria-hidden />
              <span className="text-muted">Scope:</span>
              <span className="font-semibold text-fg">{activeScope.label}</span>
              <ChevronDown className="size-3 shrink-0 opacity-70" aria-hidden />
            </button>
          )}

          {/* 3. Single compact Mode pill replacing the 5-button mode bar */}
          <button
            ref={modeBtnRef}
            type="button"
            disabled={disabled}
            aria-expanded={openMenu === "mode"}
            aria-haspopup="menu"
            aria-label={`Mode: ${activeModeSpec.shortLabel}`}
            title={activeModeSpec.description}
            data-testid="ask-mode-trigger"
            onClick={() => setMenu(openMenu === "mode" ? null : "mode")}
            className={cn(
              COMPACT_PILL_BASE,
              openMenu === "mode" || state.mode !== "auto"
                ? "border-border-strong bg-bg/95 text-fg shadow-xs"
                : "border-border/75 bg-bg/65 text-muted hover:border-border-strong hover:bg-bg/90 hover:text-fg",
            )}
          >
            <ModeIcon id={state.mode} />
            <span>{activeModeSpec.shortLabel}</span>
            <ChevronDown className="size-3 shrink-0 opacity-70" aria-hidden />
          </button>

          {/* Unobtrusive active badges ONLY when a non-default playbook, narrowed sources, or non-brief format is on */}
          {activeSkill && (
            <span
              data-testid="active-skill-chip"
              className="inline-flex h-7 shrink-0 items-center gap-1 rounded-[999px] border border-accent/35 bg-accent/10 px-2 text-[11.5px] text-fg"
            >
              <BookOpen className="size-3 text-accent" aria-hidden />
              <span className="max-w-[110px] truncate font-medium">{activeSkill.title}</span>
              <button
                type="button"
                aria-label={`Clear skill ${activeSkill.title}`}
                onClick={() => commit({ skillId: null })}
                className="rounded-sm p-0.5 text-muted hover:bg-hover hover:text-fg cursor-pointer"
              >
                <X className="size-3" aria-hidden />
              </button>
            </span>
          )}
          {!allSourcesOn && (
            <span
              data-testid="active-sources-badge"
              className="inline-flex h-7 shrink-0 items-center gap-1 rounded-[999px] border border-border-strong bg-bg/90 pl-2 pr-1 text-[11.5px] font-medium text-fg"
            >
              <button
                type="button"
                onClick={() => setMenu("sources")}
                className="inline-flex items-center gap-1 cursor-pointer"
              >
                <Database className="size-3 text-accent" aria-hidden />
                <span>
                  Sources {state.sources.length}/{ALL_MCP_SOURCE_IDS.length}
                </span>
              </button>
              <button
                type="button"
                aria-label="Reset sources to all"
                onClick={() => commit({ sources: [...ALL_MCP_SOURCE_IDS] })}
                className="rounded-sm p-0.5 text-muted hover:bg-hover hover:text-fg cursor-pointer"
              >
                <X className="size-3" aria-hidden />
              </button>
            </span>
          )}
          {state.format !== "brief" && (
            <span
              data-testid="active-format-badge"
              className="inline-flex h-7 shrink-0 items-center gap-1 rounded-[999px] border border-border-strong bg-bg/90 pl-2 pr-1 text-[11.5px] font-medium text-fg"
            >
              <button
                type="button"
                onClick={() => setMenu("format")}
                className="inline-flex items-center gap-1 cursor-pointer"
              >
                <FormatIcon id={state.format} />
                <span>{activeFormatSpec.label}</span>
              </button>
              <button
                type="button"
                aria-label="Reset format to Brief"
                onClick={() => commit({ format: "brief" })}
                className="rounded-sm p-0.5 text-muted hover:bg-hover hover:text-fg cursor-pointer"
              >
                <X className="size-3" aria-hidden />
              </button>
            </span>
          )}
        </div>
      ) : (
        <div
          className={cn(
            "flex flex-nowrap items-center",
            narrow ? "gap-1" : "gap-1.5",
            slot === "bottom"
              ? ""
              : "justify-between overflow-x-auto [scrollbar-width:none] [&::-webkit-scrollbar]:hidden",
          )}
        >
          {/* Execution mode segmented control — standalone/legacy layout */}
          {showTop && (
            <div
              ref={setModeWrap}
              role="group"
              aria-label="Ask mode"
              data-lg-glide-host=""
              className="liquid-glass-pill relative inline-flex shrink-0 flex-nowrap items-center gap-0.5 rounded-[999px] p-0.5 whitespace-nowrap"
            >
              <span
                ref={modeLensRef}
                aria-hidden="true"
                data-lg-glide-pill=""
                data-lg-variant="seg-active"
                className="slide-pill lg-glide-pill lg-glide-seg-active"
              />
              {ASK_MODES.map((mode) => {
                const active = state.mode === mode.id;
                return (
                  <button
                    key={mode.id}
                    type="button"
                    aria-pressed={active}
                    title={mode.description}
                    data-testid={`ask-mode-${mode.id}`}
                    onClick={() =>
                      commit({
                        mode: mode.id,
                      })
                    }
                    className={cn(
                      "relative z-[1] inline-flex shrink-0 items-center rounded-[999px] whitespace-nowrap transition-colors motion-reduce:transition-none cursor-pointer",
                      narrow
                        ? "h-6 gap-0.5 px-1.5 text-[11px]"
                        : compact
                          ? "h-6 gap-1 px-2 text-[11.5px]"
                          : "h-6.5 gap-1 px-2 text-[11.5px]",
                      active
                        ? "font-semibold text-[var(--w-ink)]"
                        : "text-muted hover:text-[var(--w-ink)]",
                    )}
                  >
                    <ModeIcon id={mode.id} />
                    <span>{mode.shortLabel}</span>
                  </button>
                );
              })}
            </div>
          )}

          {/* Controls: Slash commands, Playbooks picker (top), Data source scope, Display format (bottom / all) */}
          <div className="flex shrink-0 flex-nowrap items-center gap-1 whitespace-nowrap">
            {showTop && activeSkill && (
              <span
                data-testid="active-skill-chip"
                className="inline-flex h-6.5 shrink-0 items-center gap-1 rounded-md border border-accent/40 bg-accent/10 px-1.5 text-[11.5px] text-fg"
              >
                <BookOpen className="size-3 text-accent" aria-hidden />
                <span className="max-w-[120px] truncate font-medium">{activeSkill.title}</span>
                <button
                  type="button"
                  aria-label={`Clear skill ${activeSkill.title}`}
                  onClick={() => commit({ skillId: null })}
                  className="rounded-sm p-0.5 text-muted hover:bg-hover hover:text-fg cursor-pointer"
                >
                  <X className="size-3" aria-hidden />
                </button>
              </span>
            )}

            {showTop && (
              <button
                ref={slashBtnRef}
                type="button"
                aria-expanded={openMenu === "slash"}
                data-testid="slash-menu-trigger"
                onClick={() => setMenu(openMenu === "slash" ? null : "slash")}
                className={cn(
                  "inline-flex shrink-0 items-center rounded-md border whitespace-nowrap transition-colors motion-reduce:transition-none cursor-pointer",
                  narrow ? "h-6 gap-0.5 px-1.5 text-[11px]" : "h-6.5 gap-1 px-2 text-[11.5px]",
                  openMenu === "slash"
                    ? "border-border-strong bg-bg font-medium text-fg"
                    : "border-border bg-surface/60 text-muted hover:border-border-strong hover:text-fg",
                )}
              >
                <Slash className="size-3 shrink-0" aria-hidden />
                <span>Commands</span>
              </button>
            )}

            {showTop && (
              <button
                ref={skillsBtnRef}
                type="button"
                aria-expanded={openMenu === "skills"}
                data-testid="skills-menu-trigger"
                onClick={() => setMenu(openMenu === "skills" ? null : "skills")}
                className={cn(
                  "inline-flex shrink-0 items-center rounded-md border whitespace-nowrap transition-colors motion-reduce:transition-none cursor-pointer",
                  narrow ? "h-6 gap-0.5 px-1.5 text-[11px]" : "h-6.5 gap-1 px-2 text-[11.5px]",
                  openMenu === "skills" || activeSkill
                    ? "border-border-strong bg-bg font-medium text-fg"
                    : "border-border bg-surface/60 text-muted hover:border-border-strong hover:text-fg",
                )}
              >
                <BookOpen className="size-3 shrink-0" aria-hidden />
                <span>Playbooks</span>
                <ChevronDown className="size-3 shrink-0 text-muted" aria-hidden />
              </button>
            )}

            {showBottom && (
              <button
                ref={sourcesBtnRef}
                type="button"
                aria-expanded={openMenu === "sources"}
                data-testid="mcp-sources-trigger"
                onClick={() => setMenu(openMenu === "sources" ? null : "sources")}
                className={cn(
                  "inline-flex shrink-0 items-center gap-1 rounded-md border whitespace-nowrap transition-colors motion-reduce:transition-none cursor-pointer",
                  compact ? "h-6.5 px-2 text-[11.5px]" : "h-6.5 px-2 text-[11.5px]",
                  openMenu === "sources" || !allSourcesOn
                    ? "border-border-strong bg-bg font-medium text-fg"
                    : "border-border bg-surface/60 text-muted hover:border-border-strong hover:text-fg",
                )}
              >
                <Database className="size-3 shrink-0" aria-hidden />
                <span>
                  Sources {state.sources.length}/{ALL_MCP_SOURCE_IDS.length}
                </span>
                <ChevronDown className="size-3 text-muted" aria-hidden />
              </button>
            )}

            {showBottom && (
              <button
                ref={formatBtnRef}
                type="button"
                aria-expanded={openMenu === "format"}
                data-testid="format-menu-trigger"
                onClick={() => setMenu(openMenu === "format" ? null : "format")}
                className={cn(
                  "inline-flex shrink-0 items-center gap-1 rounded-md border whitespace-nowrap transition-colors motion-reduce:transition-none cursor-pointer",
                  compact ? "h-6.5 px-2 text-[11.5px]" : "h-6.5 px-2 text-[11.5px]",
                  openMenu === "format"
                    ? "border-border-strong bg-bg font-medium text-fg"
                    : "border-border bg-surface/60 text-muted hover:border-border-strong hover:text-fg",
                )}
              >
                <FormatIcon id={state.format} />
                <span>{activeFormatSpec.label}</span>
                <ChevronDown className="size-3 text-muted" aria-hidden />
              </button>
            )}

            {onVoiceTranscript && (
              <VoiceMicButton
                onTranscript={onVoiceTranscript}
                onInterim={onVoiceInterim}
                disabled={disabled}
                size="sm"
                data-testid="command-bar-voice-mic"
              />
            )}
          </div>
        </div>
      )}

      {/* Popover: Unified `+` Tools Hub (compact mode) */}
      {openMenu === "tools" && (
        <div
          role="dialog"
          aria-label="Tools and options"
          data-testid="ask-tools-popover"
          style={popoverAnchorStyle}
          className={cn(
            popSurface,
            "w-[min(280px,calc(100vw-32px))] p-1.5",
            shouldDropUp ? "bottom-full mb-2" : "top-full mt-2",
          )}
        >
          {onAttachClick && (
            <>
              <button
                type="button"
                data-testid="tools-attach-btn"
                onClick={() => {
                  setMenu(null);
                  onAttachClick();
                }}
                className="flex w-full items-center gap-2.5 rounded-xl px-2.5 py-2 text-left text-[13px] text-fg transition-colors hover:bg-hover cursor-pointer"
              >
                <Paperclip className="size-3.5 shrink-0 text-muted" strokeWidth={2} aria-hidden />
                <div className="min-w-0 flex-1">
                  <span className="block font-medium">Attach file or image</span>
                  <span className="block text-[11px] text-muted">PDF, spreadsheet, or screenshot</span>
                </div>
              </button>
              <div className="my-1 border-t border-border/70" />
            </>
          )}
          <button
            type="button"
            data-testid="slash-menu-trigger"
            onClick={() => setMenu("slash")}
            className="flex w-full items-center gap-2.5 rounded-xl px-2.5 py-2 text-left text-[13px] text-fg transition-colors hover:bg-hover cursor-pointer"
          >
            <Slash className="size-3.5 shrink-0 text-muted" strokeWidth={2} aria-hidden />
            <div className="min-w-0 flex-1">
              <span className="block font-medium">Commands</span>
              <span className="block text-[11px] text-muted">Type / for quick actions</span>
            </div>
            <ChevronRight className="size-3.5 shrink-0 text-faint" aria-hidden />
          </button>
          <button
            type="button"
            data-testid="skills-menu-trigger"
            onClick={() => setMenu("skills")}
            className="flex w-full items-center gap-2.5 rounded-xl px-2.5 py-2 text-left text-[13px] text-fg transition-colors hover:bg-hover cursor-pointer"
          >
            <BookOpen className="size-3.5 shrink-0 text-muted" strokeWidth={2} aria-hidden />
            <div className="min-w-0 flex-1">
              <span className="block font-medium">Playbooks</span>
              <span className="block truncate text-[11px] text-muted">
                {activeSkill ? activeSkill.title : "Department workflows"}
              </span>
            </div>
            <ChevronRight className="size-3.5 shrink-0 text-faint" aria-hidden />
          </button>
          <button
            type="button"
            data-testid="mcp-sources-trigger"
            onClick={() => setMenu("sources")}
            className="flex w-full items-center gap-2.5 rounded-xl px-2.5 py-2 text-left text-[13px] text-fg transition-colors hover:bg-hover cursor-pointer"
          >
            <Database className="size-3.5 shrink-0 text-muted" strokeWidth={2} aria-hidden />
            <div className="min-w-0 flex-1">
              <span className="block font-medium">Sources</span>
              <span className="block text-[11px] text-muted">
                {allSourcesOn
                  ? `All ${ALL_MCP_SOURCE_IDS.length} connected`
                  : `${state.sources.length} of ${ALL_MCP_SOURCE_IDS.length} active`}
              </span>
            </div>
            <ChevronRight className="size-3.5 shrink-0 text-faint" aria-hidden />
          </button>
          <button
            type="button"
            data-testid="format-menu-trigger"
            onClick={() => setMenu("format")}
            className="flex w-full items-center gap-2.5 rounded-xl px-2.5 py-2 text-left text-[13px] text-fg transition-colors hover:bg-hover cursor-pointer"
          >
            <span className="text-muted">
              <FormatIcon id={state.format} />
            </span>
            <div className="min-w-0 flex-1">
              <span className="block font-medium">Output format</span>
              <span className="block text-[11px] text-muted">{activeFormatSpec.label}</span>
            </div>
            <ChevronRight className="size-3.5 shrink-0 text-faint" aria-hidden />
          </button>
        </div>
      )}

      {/* Popover: Compact Department Scope selector */}
      {openMenu === "scope" && scopes && onScopeChange && (
        <div
          role="menu"
          aria-label="Scope"
          data-testid="ask-scope-popover"
          style={popoverAnchorStyle}
          className={cn(
            popSurface,
            "w-[min(300px,calc(100vw-32px))] p-1.5",
            shouldDropUp ? "bottom-full mb-2" : "top-full mt-2",
          )}
        >
          <p className="px-2.5 pt-1 pb-1.5 text-[11px] font-semibold tracking-[0.02em] text-faint">
            Department scope
          </p>
          {scopes.map((scope) => {
            const active = scope.id === scopeId;
            return (
              <button
                key={scope.id}
                type="button"
                role="menuitemradio"
                aria-checked={active}
                data-testid={`space-pill-${scope.id}`}
                onClick={() => {
                  onScopeChange(scope.id);
                  setMenu(null);
                }}
                className={cn(
                  "flex w-full items-start justify-between gap-2 rounded-xl px-2.5 py-2 text-left transition-colors motion-reduce:transition-none cursor-pointer",
                  active ? "bg-surface-2 text-fg" : "text-fg hover:bg-hover",
                )}
              >
                <div className="min-w-0 flex-1">
                  <span className="block text-[13px] font-medium">{scope.label}</span>
                  <span className="mt-0.5 block text-[11px] leading-4 text-muted">{scope.hint}</span>
                </div>
                {active && <Check className="mt-0.5 size-3.5 shrink-0 text-accent" aria-hidden />}
              </button>
            );
          })}
        </div>
      )}

      {/* Popover: Compact Mode selector */}
      {openMenu === "mode" && (
        <div
          role="menu"
          aria-label="Ask mode"
          data-testid="ask-mode-popover"
          style={popoverAnchorStyle}
          className={cn(
            popSurface,
            "w-[min(280px,calc(100vw-32px))] p-1.5",
            shouldDropUp ? "bottom-full mb-2" : "top-full mt-2",
          )}
        >
          <p className="px-2.5 pt-1 pb-1.5 text-[11px] font-semibold tracking-[0.02em] text-faint">
            Response mode
          </p>
          {ASK_MODES.map((mode) => {
            const active = state.mode === mode.id;
            return (
              <button
                key={mode.id}
                type="button"
                aria-pressed={active}
                data-testid={`ask-mode-${mode.id}`}
                onClick={() => {
                  commit({ mode: mode.id });
                  setMenu(null);
                }}
                className={cn(
                  "flex w-full items-start gap-2.5 rounded-xl px-2.5 py-2 text-left transition-colors motion-reduce:transition-none cursor-pointer",
                  active ? "bg-surface-2 text-fg" : "text-fg hover:bg-hover",
                )}
              >
                <span className="mt-0.5 text-muted">
                  <ModeIcon id={mode.id} />
                </span>
                <div className="min-w-0 flex-1">
                  <div className="flex items-center justify-between gap-2">
                    <span className="text-[13px] font-medium">{mode.shortLabel}</span>
                    {active && <Check className="size-3.5 shrink-0 text-accent" aria-hidden />}
                  </div>
                  <p className="mt-0.5 text-[11px] leading-4 text-muted">{mode.description}</p>
                </div>
              </button>
            );
          })}
        </div>
      )}

      {/* Popover: `/` Slash Commands */}
      {openMenu === "slash" && (
        <div
          role="dialog"
          aria-label="Slash commands"
          data-testid="slash-command-popover"
          style={popoverAnchorStyle}
          className={cn(
            popSurface,
            "w-[min(420px,calc(100vw-32px))] p-2",
            shouldDropUp ? "bottom-full mb-2" : "top-full mt-2",
          )}
        >
          {isCompactMode && !autoSlashRef.current && (
            <button
              type="button"
              onClick={() => setMenu("tools")}
              className="mb-1.5 inline-flex items-center gap-1 rounded-md px-1.5 py-0.5 text-[11.5px] font-medium text-muted hover:bg-hover hover:text-fg cursor-pointer"
            >
              <ArrowLeft className="size-3" aria-hidden />
              <span>Tools</span>
            </button>
          )}
          <div className="mb-1.5 flex items-center gap-2 rounded-lg border border-border bg-surface px-2.5 py-1.5">
            <Slash className="size-3.5 text-muted" aria-hidden />
            <input
              type="text"
              autoFocus={!autoSlashRef.current}
              data-testid="slash-filter-input"
              aria-label="Filter slash commands"
              placeholder="Filter /brief, /excel, /po, /compare"
              value={slashFilter}
              onChange={(e) => {
                setSlashFilter(e.target.value);
                setActiveCmdIdx(0);
              }}
              onKeyDown={handleSlashKeyDown}
              className="w-full bg-transparent text-[12.5px] text-fg placeholder:text-faint outline-none"
            />
          </div>
          <ul role="listbox" aria-label="Available commands" className="max-h-72 space-y-0.5 overflow-y-auto">
            {visibleCommands.length === 0 ? (
              <li className="px-2.5 py-2 text-[12px] text-muted">No matching command.</li>
            ) : (
              visibleCommands.map((cmd, idx) => {
                const selected = idx === activeCmdIdx;
                return (
                  <li key={cmd.id} role="option" aria-selected={selected}>
                    <button
                      type="button"
                      data-testid={`slash-option-${cmd.id}`}
                      onMouseEnter={() => setActiveCmdIdx(idx)}
                      onClick={() => chooseCommand(cmd)}
                      className={cn(
                        "flex w-full items-start justify-between gap-2 rounded-xl px-2.5 py-1.5 text-left transition-colors motion-reduce:transition-none cursor-pointer",
                        selected ? "bg-surface-2 text-fg" : "text-fg hover:bg-hover",
                      )}
                    >
                      <div className="min-w-0 flex-1">
                        <div className="flex items-center gap-2">
                          <span className="font-mono text-[12px] font-semibold text-accent">
                            {cmd.command}
                          </span>
                          <span className="truncate text-[12.5px] font-medium text-fg">
                            {cmd.label}
                          </span>
                        </div>
                        <p className="mt-0.5 truncate text-[11.5px] text-muted">
                          {cmd.description}
                        </p>
                      </div>
                      <span className="shrink-0 rounded-sm border border-border bg-surface px-1.5 py-0.5 text-[10.5px] text-muted">
                        {CATEGORY_LABEL[cmd.category]}
                      </span>
                    </button>
                  </li>
                );
              })
            )}
          </ul>
          <div className="mt-1.5 flex items-center justify-between border-t border-border px-1.5 pt-1 text-[11px] text-faint">
            <span>Up and Down to move, Enter or Tab to apply</span>
            <span>Esc to close</span>
          </div>
        </div>
      )}

      {/* Popover: Departmental Skills & Playbooks */}
      {openMenu === "skills" && (
        <div
          role="dialog"
          aria-label="Playbooks and skills"
          data-testid="skills-popover"
          style={popoverAnchorStyle}
          className={cn(
            popSurface,
            "w-[min(480px,calc(100vw-32px))] p-2.5",
            shouldDropUp ? "bottom-full mb-2" : "top-full mt-2",
          )}
        >
          {isCompactMode && (
            <button
              type="button"
              onClick={() => setMenu("tools")}
              className="mb-1.5 inline-flex items-center gap-1 rounded-md px-1.5 py-0.5 text-[11.5px] font-medium text-muted hover:bg-hover hover:text-fg cursor-pointer"
            >
              <ArrowLeft className="size-3" aria-hidden />
              <span>Tools</span>
            </button>
          )}
          <div className="mb-2 flex items-center justify-between gap-2">
            <div className="flex flex-1 items-center gap-2 rounded-lg border border-border bg-surface px-2.5 py-1.5">
              <Search className="size-3.5 text-muted" aria-hidden />
              <input
                type="text"
                autoFocus
                data-testid="skills-filter-input"
                aria-label="Filter skills and playbooks"
                placeholder="Search playbooks by task or workflow"
                value={skillQuery}
                onChange={(e) => setSkillQuery(e.target.value)}
                className="w-full bg-transparent text-[12.5px] text-fg placeholder:text-faint outline-none"
              />
            </div>
          </div>
          <div role="tablist" aria-label="Departments" className="mb-2 flex flex-wrap gap-1">
            {ASK_DEPARTMENTS.map((d) => {
              const active = dept === d.id;
              return (
                <button
                  key={d.id}
                  type="button"
                  role="tab"
                  aria-selected={active}
                  data-testid={`skill-dept-${d.id}`}
                  onClick={() => setDept(d.id)}
                  className={cn(
                    "h-6 rounded-md px-2 text-[11.5px] transition-colors motion-reduce:transition-none cursor-pointer",
                    active
                      ? "bg-accent font-medium text-accent-fg"
                      : "border border-border bg-surface/60 text-muted hover:text-fg",
                  )}
                >
                  {d.label}
                </button>
              );
            })}
          </div>
          <div className="max-h-72 space-y-1 overflow-y-auto">
            {visibleSkills.length === 0 ? (
              <p className="px-2 py-3 text-[12px] text-muted">No matching playbooks for this filter.</p>
            ) : (
              visibleSkills.map((skill) => {
                const chosen = state.skillId === skill.id;
                return (
                  <button
                    key={skill.id}
                    type="button"
                    data-testid={`skill-option-${skill.id}`}
                    onClick={() => chooseSkill(skill)}
                    className={cn(
                      "flex w-full items-start justify-between gap-2 rounded-xl border px-2.5 py-2 text-left transition-colors motion-reduce:transition-none cursor-pointer",
                      chosen
                        ? "border-accent bg-accent/10 text-fg"
                        : "border-transparent hover:border-border hover:bg-hover",
                    )}
                  >
                    <div className="min-w-0 flex-1">
                      <div className="flex items-center gap-2">
                        <span className="truncate text-[12.5px] font-medium text-fg">
                          {skill.title}
                        </span>
                        <span className="font-mono text-[11px] text-accent">{skill.command}</span>
                      </div>
                      <p className="mt-0.5 text-[11.5px] text-muted">{skill.description}</p>
                    </div>
                    <span className="shrink-0 rounded-sm border border-border bg-surface px-1.5 py-0.5 text-[10.5px] capitalize text-muted">
                      {skill.department}
                    </span>
                  </button>
                );
              })
            )}
          </div>
        </div>
      )}

      {/* Popover: Data Sources */}
      {openMenu === "sources" && (
        <div
          role="dialog"
          aria-label="Data sources"
          data-testid="mcp-sources-popover"
          style={popoverAnchorStyle}
          className={cn(
            popSurface,
            "w-[min(400px,calc(100vw-32px))] p-2.5",
            shouldDropUp ? "bottom-full mb-2" : "top-full mt-2",
          )}
        >
          <div className="mb-2 flex items-center justify-between gap-2 border-b border-border pb-1.5">
            <div className="flex items-center gap-1.5">
              {isCompactMode && (
                <button
                  type="button"
                  aria-label="Back to Tools"
                  onClick={() => setMenu("tools")}
                  className="inline-flex items-center rounded-md p-1 text-muted hover:bg-hover hover:text-fg cursor-pointer"
                >
                  <ArrowLeft className="size-3.5" aria-hidden />
                </button>
              )}
              <span className="text-[12px] font-medium text-fg">Data sources</span>
            </div>
            <div className="flex items-center gap-1.5">
              <button
                type="button"
                data-testid="sources-preset-all"
                onClick={() => commit({ sources: [...ALL_MCP_SOURCE_IDS] })}
                className="rounded-md border border-border px-2 py-0.5 text-[11px] text-muted hover:bg-hover hover:text-fg cursor-pointer"
              >
                All
              </button>
              <button
                type="button"
                data-testid="sources-preset-analytics"
                onClick={() => commit({ sources: ["erp", "portal", "genie_mcp"] })}
                className="rounded-md border border-border px-2 py-0.5 text-[11px] text-muted hover:bg-hover hover:text-fg cursor-pointer"
              >
                Core ERP
              </button>
            </div>
          </div>
          <div className="max-h-72 space-y-1 overflow-y-auto">
            {MCP_SOURCES.map((source) => {
              const checked = state.sources.includes(source.id);
              const cleanDesc = source.description
                .replace(/^Reader-scoped\s+/i, "")
                .replace(/\bMCP\b/g, "connected")
                .replace(/^./, (c) => c.toUpperCase());
              return (
                <button
                  key={source.id}
                  type="button"
                  role="checkbox"
                  aria-checked={checked}
                  data-testid={`mcp-source-${source.id}`}
                  onClick={() => toggleSource(source.id)}
                  className={cn(
                    "flex w-full items-start gap-2.5 rounded-xl px-2 py-1.5 text-left transition-colors motion-reduce:transition-none cursor-pointer",
                    checked ? "bg-surface/70 text-fg" : "text-muted hover:bg-hover",
                  )}
                >
                  <span
                    className={cn(
                      "mt-0.5 flex size-4 shrink-0 items-center justify-center rounded-sm border",
                      checked
                        ? "border-accent bg-accent text-accent-fg"
                        : "border-border-strong bg-bg",
                    )}
                    aria-hidden
                  >
                    {checked && <Check className="size-3" />}
                  </span>
                  <div className="min-w-0 flex-1">
                    <div className="flex items-center justify-between gap-2">
                      <span className="text-[12.5px] font-medium text-fg">{source.label}</span>
                      <span className="text-[10.5px] text-faint">{source.group}</span>
                    </div>
                    <p className="mt-0.5 text-[11.5px] text-muted">{cleanDesc}</p>
                  </div>
                </button>
              );
            })}
          </div>
        </div>
      )}

      {/* Popover: Display Format */}
      {openMenu === "format" && (
        <div
          role="dialog"
          aria-label="Output format"
          data-testid="format-popover"
          style={popoverAnchorStyle}
          className={cn(
            popSurface,
            "w-[min(288px,calc(100vw-32px))] p-1.5",
            shouldDropUp ? "bottom-full mb-2" : "top-full mt-2",
          )}
        >
          {isCompactMode && (
            <button
              type="button"
              onClick={() => setMenu("tools")}
              className="mb-1 inline-flex items-center gap-1 rounded-md px-2 py-1 text-[11.5px] font-medium text-muted hover:bg-hover hover:text-fg cursor-pointer"
            >
              <ArrowLeft className="size-3" aria-hidden />
              <span>Tools</span>
            </button>
          )}
          {DISPLAY_FORMATS.map((fmt) => {
            const selected = state.format === fmt.id;
            return (
              <button
                key={fmt.id}
                type="button"
                data-testid={`format-option-${fmt.id}`}
                onClick={() => {
                  commit({ format: fmt.id });
                  setMenu(null);
                }}
                className={cn(
                  "flex w-full items-start gap-2 rounded-xl px-2.5 py-2 text-left transition-colors motion-reduce:transition-none cursor-pointer",
                  selected ? "bg-surface-2 text-fg" : "text-fg hover:bg-hover",
                )}
              >
                <span className="mt-0.5 text-muted">
                  <FormatIcon id={fmt.id} />
                </span>
                <div className="min-w-0 flex-1">
                  <div className="flex items-center justify-between">
                    <span className="text-[12.5px] font-medium">{fmt.label}</span>
                    {selected && <Check className="size-3.5 text-accent" aria-hidden />}
                  </div>
                  <p className="text-[11px] text-muted">{fmt.description}</p>
                </div>
              </button>
            );
          })}
        </div>
      )}
    </div>
  );
}
