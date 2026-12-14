import { render, screen } from "@testing-library/react";
import userEvent from "@testing-library/user-event";
import { describe, expect, it, vi } from "vitest";
import { ALL_MCP_SOURCE_IDS, DEPARTMENT_SKILLS } from "@/lib/ask-commands";
import { AskCommandBar, DEFAULT_OPTIONALITY_STATE, type AskOptionalityState } from "./ask-command-bar";

describe("AskCommandBar", () => {
  it("moves desktop keyboard focus into Response mode and returns to a visible trigger", async () => {
    const user = userEvent.setup();
    render(<AskCommandBar slot="compact" onAttachClick={vi.fn()} composerInput={<textarea aria-label="Question" />} />);
    const tools = screen.getByTestId("ask-tools-trigger");
    tools.focus();
    await user.keyboard("{Enter}");
    expect(screen.getByTestId("tools-attach-btn")).toHaveFocus();
    await user.tab();
    expect(screen.getByRole("button", { name: "Response mode Auto" })).toHaveFocus();
    await user.keyboard("{Enter}");
    expect(screen.getByTestId("ask-mode-auto")).toHaveFocus();
    await user.keyboard("{Escape}");
    expect(tools).toHaveFocus();
    expect(screen.queryByTestId("ask-mode-popover")).toBeNull();

    await user.keyboard("{Enter}{Tab}{Enter}{Tab}{Enter}");
    expect(tools).toHaveFocus();
    const mode = screen.getByTestId("ask-mode-trigger");
    expect(mode).toHaveTextContent("Deep");
    mode.focus();
    await user.keyboard("{Enter}");
    expect(screen.getByTestId("ask-mode-deep")).toHaveFocus();
    await user.keyboard("{Escape}");
    expect(mode).toHaveFocus();
    await user.keyboard("{Enter}{Shift>}{Tab}{/Shift}{Enter}");
    expect(screen.queryByTestId("ask-mode-trigger")).toBeNull();
    expect(tools).toHaveFocus();
  });

  it("keeps desktop Scope inside the field and moves focus through both Tools submenus", async () => {
    const user = userEvent.setup();
    render(<AskCommandBar slot="compact" composerInput={<textarea aria-label="Question" />}
      scopes={[{ id: "all", label: "All", hint: "All departments" }]} scopeId="all" onScopeChange={vi.fn()} />);
    const scope = screen.getByTestId("ask-scope-trigger");
    await user.click(scope);
    expect(screen.getByTestId("ask-scope-popover")).toHaveStyle({ right: "0px", maxWidth: "100%" });
    expect(screen.getByTestId("space-pill-all")).toHaveFocus();
    await user.keyboard("{Enter}");
    expect(scope).toHaveFocus();
    const tools = screen.getByTestId("ask-tools-trigger");
    await user.click(tools);
    for (const trigger of ["mcp-sources-trigger", "format-menu-trigger"]) {
      await user.click(screen.getByTestId(trigger));
      expect(screen.getByRole("button", { name: "Back to Tools" })).toHaveFocus();
      await user.keyboard("{Enter}");
      expect(screen.getByTestId("ask-tools-popover")).toContainElement(document.activeElement as HTMLElement);
    }
    await user.keyboard("{Escape}");
    expect(tools).toHaveFocus();
  });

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

    // owner 12-02: Builder ran as Deep plus a wording line; Fast as Auto: neither is offered
    expect(screen.queryByTestId("ask-mode-builder")).toBeNull();
    expect(screen.queryByTestId("ask-mode-fast")).toBeNull();
    await userEvent.click(screen.getByTestId("ask-mode-action"));
    expect(onChange).toHaveBeenLastCalledWith(expect.objectContaining({ mode: "action" }));
  });

  it("offers no slash-command or Playbooks menu, even when the box starts with / (owner 12-02)", async () => {
    render(<AskCommandBar value={DEFAULT_OPTIONALITY_STATE} onChange={vi.fn()} inputText="/ex" />);
    expect(screen.queryByTestId("slash-menu-trigger")).toBeNull();
    expect(screen.queryByTestId("skills-menu-trigger")).toBeNull();
    expect(screen.queryByTestId("slash-command-popover")).toBeNull();
    expect(screen.queryByTestId("skills-popover")).toBeNull();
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
    expect(screen.getByTestId("mcp-sources-trigger")).toHaveTextContent("Sources 4/4");
    expect(screen.queryByTestId("sources-preset-analytics")).toBeNull();

    // the records choice is one store on the server: unticking it drops every id that maps to it
    await userEvent.click(screen.getByTestId("mcp-source-records"));
    expect(state.sources).toEqual(["mail", "teams", "sharepoint"]);
    await userEvent.click(screen.getByTestId("mcp-source-records"));
    expect([...state.sources].sort()).toEqual(["erp", "genie_mcp", "mail", "meetings", "mission_control", "portal", "sharepoint", "teams"]);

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

    // Fast ran exactly like Auto ("Instant lookup" took 217 s in the 12-01 walk): not offered
    expect(screen.queryByTestId("ask-mode-fast")).toBeNull();
    await userEvent.click(screen.getByTestId("ask-mode-deep"));
    expect(onChange).toHaveBeenLastCalledWith(
      expect.objectContaining({
        mode: "deep",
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

    expect(topBar.className).not.toContain("z-50");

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

    // Open Tools -> quiet Templates & Brand Kit link points directly to /artifacts?tab=templates, and Attach works
    await userEvent.click(screen.getByTestId("ask-tools-trigger"));
    expect(screen.getByTestId("tools-templates-link")).toHaveAttribute("href", "/artifacts?tab=templates");
    await userEvent.click(screen.getByTestId("tools-attach-btn"));
    expect(onAttach).toHaveBeenCalledTimes(1);

    // Open Tools -> Sources -> untick Mail narrows sources and shows unobtrusive badge
    await userEvent.click(screen.getByTestId("ask-tools-trigger"));
    await userEvent.click(screen.getByTestId("mcp-sources-trigger"));
    await userEvent.click(screen.getByTestId("mcp-source-mail"));
    expect(state.sources).not.toContain("mail");
    expect(screen.getByTestId("active-sources-badge")).toHaveTextContent("Sources 3/4");
    expect(screen.getByTestId("ask-tools-active-dot")).toBeInTheDocument();

    // Go back to Tools -> Format -> Table shows unobtrusive format badge
    await userEvent.click(screen.getByRole("button", { name: "Back to Tools" }));
    await userEvent.click(screen.getByTestId("format-menu-trigger"));
    await userEvent.click(screen.getByTestId("format-option-table"));
    expect(state.format).toBe("table");
    expect(screen.getByTestId("active-format-badge")).toHaveTextContent("Table");
  });
});
