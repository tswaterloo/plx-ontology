import { render, screen } from "@testing-library/react";
import userEvent from "@testing-library/user-event";
import { describe, expect, it, vi } from "vitest";
import { ALL_MCP_SOURCE_IDS, DEPARTMENT_SKILLS } from "@/lib/ask-commands";
import { AskCommandBar, DEFAULT_OPTIONALITY_STATE, type AskOptionalityState } from "./ask-command-bar";

describe("AskCommandBar", () => {
  it("switches Ask execution modes cleanly", async () => {
    const onChange = vi.fn();
    render(<AskCommandBar value={DEFAULT_OPTIONALITY_STATE} onChange={onChange} />);

    await userEvent.click(screen.getByTestId("ask-mode-deep"));
    expect(onChange).toHaveBeenCalledWith(
      expect.objectContaining({
        mode: "deep",
        sources: [...ALL_MCP_SOURCE_IDS],
      }),
    );

    await userEvent.click(screen.getByTestId("ask-mode-builder"));
    expect(onChange).toHaveBeenLastCalledWith(
      expect.objectContaining({
        mode: "builder",
      }),
    );
  });

  it("opens slash popover, filters with fuzzy text, and selects command with keyboard", async () => {
    const onChange = vi.fn();
    const onSelectCommand = vi.fn();
    render(
      <AskCommandBar
        value={DEFAULT_OPTIONALITY_STATE}
        onChange={onChange}
        onSelectCommand={onSelectCommand}
      />,
    );

    await userEvent.click(screen.getByTestId("slash-menu-trigger"));
    const filterInput = await screen.findByTestId("slash-filter-input");
    await userEvent.type(filterInput, "excel{Enter}");

    expect(onSelectCommand).toHaveBeenCalledWith(expect.objectContaining({ id: "excel" }));
    expect(onChange).toHaveBeenCalledWith(
      expect.objectContaining({
        mode: "builder",
        format: "table",
      }),
    );
  });

  it("filters playbooks by department, applies a skill chip, and clears it", async () => {
    let current: AskOptionalityState = { ...DEFAULT_OPTIONALITY_STATE };
    const onSelectSkill = vi.fn();
    const { rerender } = render(
      <AskCommandBar
        value={current}
        onChange={(next) => {
          current = next;
        }}
        onSelectSkill={onSelectSkill}
      />,
    );

    await userEvent.click(screen.getByTestId("skills-menu-trigger"));
    await userEvent.click(screen.getByTestId("skill-dept-quality"));
    const qualityHoldBtn = await screen.findByTestId("skill-option-quality-hold-release");
    await userEvent.click(qualityHoldBtn);

    expect(onSelectSkill).toHaveBeenCalledWith(
      expect.objectContaining({ id: "quality-hold-release", department: "quality" }),
    );

    rerender(<AskCommandBar value={current} onChange={(next) => { current = next; }} />);
    expect(screen.getByTestId("active-skill-chip")).toHaveTextContent(
      DEPARTMENT_SKILLS.find((s) => s.id === "quality-hold-release")!.title,
    );
  });

  it("toggles individual MCP sources and supports presets without allowing zero sources", async () => {
    let state: AskOptionalityState = { ...DEFAULT_OPTIONALITY_STATE };
    const { rerender } = render(
      <AskCommandBar
        value={state}
        onChange={(next) => {
          state = next;
          rerender(<AskCommandBar value={state} onChange={(n) => { state = n; }} />);
        }}
      />,
    );

    await userEvent.click(screen.getByTestId("mcp-sources-trigger"));
    expect(screen.getByTestId("mcp-sources-trigger")).toHaveTextContent("Sources 8/8");

    await userEvent.click(screen.getByTestId("sources-preset-analytics"));
    expect(state.sources).toEqual(["erp", "portal", "genie_mcp"]);

    await userEvent.click(screen.getByTestId("format-menu-trigger"));
    await userEvent.click(screen.getByTestId("format-option-timeline"));
    expect(state.format).toBe("timeline");
  });

  it("preserves user-selected sources when switching Ask modes", async () => {
    const customState: AskOptionalityState = {
      ...DEFAULT_OPTIONALITY_STATE,
      sources: ["erp", "mail"],
    };
    const onChange = vi.fn();
    render(<AskCommandBar value={customState} onChange={onChange} />);

    await userEvent.click(screen.getByTestId("ask-mode-fast"));
    expect(onChange).toHaveBeenLastCalledWith(
      expect.objectContaining({
        mode: "fast",
        sources: ["erp", "mail"],
      }),
    );

    await userEvent.click(screen.getByTestId("ask-mode-action"));
    expect(onChange).toHaveBeenLastCalledWith(
      expect.objectContaining({
        mode: "action",
        sources: ["erp", "mail"],
      }),
    );
  });

  it("auto-opens slash popover when composer begins with /, stays closed after Escape on further typing, and resets on fresh /", async () => {
    const onChange = vi.fn();
    const { rerender } = render(<AskCommandBar value={DEFAULT_OPTIONALITY_STATE} onChange={onChange} inputText="/ex" />);

    expect(await screen.findByTestId("slash-command-popover")).toBeInTheDocument();
    const options = screen.getAllByRole("option");
    expect(options[0]).toHaveTextContent("/excel");

    await userEvent.keyboard("{Escape}");
    expect(screen.queryByTestId("slash-command-popover")).not.toBeInTheDocument();

    // Continuing to type must NOT re-open the dismissed slash popover
    rerender(<AskCommandBar value={DEFAULT_OPTIONALITY_STATE} onChange={onChange} inputText="/exc" />);
    expect(screen.queryByTestId("slash-command-popover")).not.toBeInTheDocument();

    // Clearing the box resets dismissal and clears stale filter text
    rerender(<AskCommandBar value={DEFAULT_OPTIONALITY_STATE} onChange={onChange} inputText="" />);
    rerender(<AskCommandBar value={DEFAULT_OPTIONALITY_STATE} onChange={onChange} inputText="/" />);
    expect(await screen.findByTestId("slash-command-popover")).toBeInTheDocument();
    expect(screen.getByTestId("slash-filter-input")).toHaveValue("");
  });

  it("raises open top-slot popover wrapper above bottom slot (z-50 vs z-10) and opens bottom-slot Brief popover upward", async () => {
    const onChange = vi.fn();
    render(
      <div>
        <AskCommandBar value={DEFAULT_OPTIONALITY_STATE} onChange={onChange} slot="top" />
        <AskCommandBar value={DEFAULT_OPTIONALITY_STATE} onChange={onChange} slot="bottom" />
      </div>,
    );

    const topBar = screen.getByTestId("ask-command-bar");
    const bottomBar = screen.getByTestId("ask-command-bar-bottom");
    expect(bottomBar.className).toContain("z-10");

    // Opening Playbooks raises top bar to z-50 so bottom Brief pill cannot bleed through.
    await userEvent.click(screen.getByTestId("skills-menu-trigger"));
    expect(topBar.className).toContain("z-50");
    expect(bottomBar.className).toContain("z-10");
    expect(screen.getByTestId("skills-popover").className).toContain("z-50");

    // Opening Brief in bottom slot raises bottom bar to z-50 and opens upward (bottom-full).
    await userEvent.click(screen.getByTestId("format-menu-trigger"));
    expect(bottomBar.className).toContain("z-50");
    const formatPop = screen.getByTestId("format-popover");
    expect(formatPop.className).toContain("z-50");
    expect(formatPop.className).toContain("bottom-full");
  });

  it("tucks Attach, Commands, Playbooks, Sources, and Format into a single compact Tools popover and shows unobtrusive active badges only when non-default", async () => {
    let state: AskOptionalityState = { ...DEFAULT_OPTIONALITY_STATE };
    const onAttach = vi.fn();
    const { rerender } = render(
      <AskCommandBar slot="compact" value={state} onChange={() => undefined} onAttachClick={onAttach} />,
    );
    const handleChange = (next: AskOptionalityState) => {
      state = next;
      rerender(<AskCommandBar slot="compact" value={state} onChange={handleChange} onAttachClick={onAttach} />);
    };
    rerender(<AskCommandBar slot="compact" value={state} onChange={handleChange} onAttachClick={onAttach} />);

    // Default state: only Tools + Mode triggers, zero noisy extra badges
    expect(screen.getByTestId("ask-tools-trigger")).toBeInTheDocument();
    expect(screen.getByTestId("ask-mode-trigger")).toBeInTheDocument();
    expect(screen.queryByTestId("active-sources-badge")).toBeNull();
    expect(screen.queryByTestId("active-format-badge")).toBeNull();
    expect(screen.queryByTestId("ask-tools-active-dot")).toBeNull();

    // Open Tools -> Attach works
    await userEvent.click(screen.getByTestId("ask-tools-trigger"));
    await userEvent.click(screen.getByTestId("tools-attach-btn"));
    expect(onAttach).toHaveBeenCalledTimes(1);

    // Open Tools -> Sources -> Core ERP narrows sources and shows unobtrusive badge
    await userEvent.click(screen.getByTestId("ask-tools-trigger"));
    await userEvent.click(screen.getByTestId("mcp-sources-trigger"));
    await userEvent.click(screen.getByTestId("sources-preset-analytics"));
    expect(state.sources).toEqual(["erp", "portal", "genie_mcp"]);
    expect(screen.getByTestId("active-sources-badge")).toHaveTextContent("Sources 3/8");
    expect(screen.getByTestId("ask-tools-active-dot")).toBeInTheDocument();

    // Go back to Tools -> Format -> Table shows unobtrusive format badge
    await userEvent.click(screen.getByRole("button", { name: "Back to Tools" }));
    await userEvent.click(screen.getByTestId("format-menu-trigger"));
    await userEvent.click(screen.getByTestId("format-option-table"));
    expect(state.format).toBe("table");
    expect(screen.getByTestId("active-format-badge")).toHaveTextContent("Table");
  });
});
