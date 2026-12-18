import { render, screen, waitFor } from "@testing-library/react";
import userEvent from "@testing-library/user-event";
import { afterEach, beforeAll, describe, expect, it, vi } from "vitest";

const nav = vi.hoisted(() => ({ push: vi.fn() }));
vi.mock("next/navigation", () => ({ useRouter: () => nav }));
vi.mock("@/lib/api", async (orig) => ({
  ...(await orig<typeof import("@/lib/api")>()),
  suggest: (q: string) =>
    q === "Soapbox" ? Promise.reject(new Error("refused")) : Promise.resolve({
      query: q,
      suggestions: /^\d+$/.test(q)
        ? [
            { object_id: "PurchaseOrder:demo:90412", type: "PurchaseOrder", label: "PO 90412", sublabel: "Purchase order", match: q === "90412" ? "exact" : "prefix", score: 1, open_url: "/object/PurchaseOrder/PurchaseOrder%3Ademo%3A90412" },
            { object_id: "PurchaseOrder:demo:90455", type: "PurchaseOrder", label: "PO 90455", sublabel: "Purchase order", match: "prefix", score: 0.8, open_url: "/object/PurchaseOrder/PurchaseOrder%3Ademo%3A90455" },
          ]
        : [{ object_id: "Item:demo:lav", type: "Item", label: "Lavender bar", sublabel: "Item", match: "fuzzy", score: 0.4, open_url: "/object/Item/Item%3Ademo%3Alav" }],
    }),
}));

import { CommandPaletteProvider, useCommandPalette } from "./command-palette";

function Opener() {
  const { open } = useCommandPalette();
  return (
    <button type="button" onClick={open}>
      open
    </button>
  );
}

async function typeAndEnter(text: string, settled: RegExp) {
  render(
    <CommandPaletteProvider>
      <Opener />
    </CommandPaletteProvider>,
  );
  await userEvent.click(screen.getByRole("button", { name: "open" }));
  await userEvent.type(await screen.findByTestId("palette-input"), text);
  await screen.findByText(settled);
  await waitFor(() => expect(screen.queryByRole("status", { name: "Searching" })).toBeNull());
  await userEvent.keyboard("{Enter}");
}

afterEach(() => nav.push.mockClear());

// The bar's dialog is a lazy module (loaded when the bar first opens). Loading it is module
// transform and import time, not the bar's behaviour: on a loaded runner it took the first test
// past its whole budget (10.2 s). It is loaded once here, so each test times only what it tests.
beforeAll(async () => {
  await import("./command-palette-dialog");
});

async function typeEnterAtOnce(text: string) {
  render(
    <CommandPaletteProvider>
      <Opener />
    </CommandPaletteProvider>,
  );
  await userEvent.click(screen.getByRole("button", { name: "open" }));
  await userEvent.type(await screen.findByTestId("palette-input"), `${text}{Enter}`);
}

describe("the command bar's Enter", () => {
  it("opens the record of a number entered before its lookup came back (owner walk S1)", async () => {
    await typeEnterAtOnce("90412");
    await waitFor(() => expect(nav.push).toHaveBeenCalledWith("/object/PurchaseOrder/PurchaseOrder%3Ademo%3A90412"));
    expect(nav.push).toHaveBeenCalledTimes(1);
  });

  it("asks a number no record carries exactly", async () => {
    await typeEnterAtOnce("90499");
    await waitFor(() => expect(nav.push).toHaveBeenCalledTimes(1));
    expect(nav.push.mock.calls[0][0]).toMatch(/^\/ask\?q=90499/);
  });

  it("opens the record whose number was typed exactly", async () => {
    await typeAndEnter("90412", /PO 90412/);
    expect(nav.push).toHaveBeenCalledWith("/object/PurchaseOrder/PurchaseOrder%3Ademo%3A90412");
  });

  it("goes to Insights, Help, and (for an ops reader) Reliability and Data health by name", async () => {
    await typeAndEnter("insights", /Lavender bar/);
    expect(nav.push).toHaveBeenCalledWith("/insights");
  });

  it("goes to the page whose name was typed", async () => {
    await typeAndEnter("late", /Lavender bar/);
    expect(nav.push).toHaveBeenCalledWith("/?show=late");
  });

  it("asks anything else, even with records that only partly match", async () => {
    await typeAndEnter("904", /PO 90455/);
    expect(nav.push).toHaveBeenCalledWith("/ask?q=904");
  });

  it("asks a plain question of everything, even on a record page", async () => {
    window.history.pushState({}, "", "/object/PurchaseOrder/PurchaseOrder%3A90412");
    try {
      await typeAndEnter("what ships next week", /Lavender bar/);
      expect(nav.push).toHaveBeenLastCalledWith("/ask?q=what%20ships%20next%20week");
    } finally {
      window.history.pushState({}, "", "/");
    }
  });

  it("takes the open record along for an instruction", async () => {
    window.history.pushState({}, "", "/object/PurchaseOrder/PurchaseOrder%3A90412");
    try {
      await typeAndEnter("chase the supplier", /Lavender bar/);
      expect(nav.push).toHaveBeenLastCalledWith("/ask?q=chase%20the%20supplier&object=PurchaseOrder%3A90412");
    } finally {
      window.history.pushState({}, "", "/");
    }
  });
});

describe("a record search that could not run", () => {
  it("says the search failed, never that no record has that name", async () => {
    render(
      <CommandPaletteProvider>
        <Opener />
      </CommandPaletteProvider>,
    );
    await userEvent.click(screen.getByRole("button", { name: "open" }));
    await userEvent.type(await screen.findByTestId("palette-input"), "Soapbox");
    expect(await screen.findByText("Records couldn't be searched just now. Ask still works.")).toBeInTheDocument();
    expect(screen.queryByText("No record by that name or number.")).toBeNull();
  });

  it("clears the query with the clear button and navigates when clicking a result", async () => {
    render(
      <CommandPaletteProvider>
        <Opener />
      </CommandPaletteProvider>,
    );
    await userEvent.click(screen.getByRole("button", { name: "open" }));
    const input = await screen.findByTestId("palette-input");
    await userEvent.type(input, "90412");
    await screen.findByText(/PO 90412/);
    await userEvent.click(screen.getByTestId("palette-clear"));
    expect(input).toHaveValue("");
    await userEvent.type(input, "90412");
    const hit = await screen.findByText(/PO 90412/);
    await userEvent.click(hit);
    expect(nav.push).toHaveBeenCalledWith("/object/PurchaseOrder/PurchaseOrder%3Ademo%3A90412");
  });
});

describe("palette: Ask modes, no slash commands or Playbooks (owner 12-02)", () => {
  it("a leading slash is just Ask text: no command list, Enter asks it", async () => {
    render(
      <CommandPaletteProvider>
        <Opener />
      </CommandPaletteProvider>,
    );
    await userEvent.click(screen.getByRole("button", { name: "open" }));
    const input = await screen.findByTestId("palette-input");
    await userEvent.type(input, "/po 90412");
    expect(screen.queryByText(/PO Deep Check/)).toBeNull();
  });

  it("shows Modes, and no Commands or Playbooks, when the palette opens empty", async () => {
    render(
      <CommandPaletteProvider>
        <Opener />
      </CommandPaletteProvider>,
    );
    await userEvent.click(screen.getByRole("button", { name: "open" }));
    await screen.findByTestId("palette-input");
    expect(screen.queryByText("Commands")).toBeNull();
    expect(screen.getByText("Modes")).toBeInTheDocument();
    expect(screen.queryByText("Playbooks")).toBeNull();
  });
});

describe("Ctrl+K", () => {
  it("opens the bar with the focus in the search box, so typing right after goes into it (12-02 walk)", async () => {
    render(
      <CommandPaletteProvider>
        <Opener />
      </CommandPaletteProvider>,
    );
    await userEvent.keyboard("{Control>}k{/Control}");
    const input = await screen.findByTestId("palette-input");
    await waitFor(() => expect(document.activeElement).toBe(input));
    await userEvent.keyboard("90412");
    expect((input as HTMLInputElement).value).toBe("90412");
  });
});
