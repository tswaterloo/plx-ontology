import { cleanup, render, screen } from "@testing-library/react";
import userEvent from "@testing-library/user-event";
import { afterEach, describe, expect, it, vi } from "vitest";

const getViewAsPeople = vi.fn();
vi.mock("@/lib/api", () => ({
  getViewAsPeople: (...args: unknown[]) => getViewAsPeople(...args),
}));

const switchTo = vi.fn();
vi.mock("./view-as", () => ({
  switchTo: (...args: unknown[]) => switchTo(...args),
}));

import ViewAsPicker from "./view-as-picker";

afterEach(() => {
  cleanup();
  getViewAsPeople.mockReset();
  switchTo.mockReset();
});

describe("ViewAsPicker", () => {
  it("displays email and department/role sublines and matches searches by name, email, or department", async () => {
    getViewAsPeople.mockResolvedValue({
      available: true,
      people: [
        {
          key: "0123456789abcdef0123",
          name: "Vince Alton",
          email: "vince@petrasoap.com",
          department: "Operations",
          role: "VP Operations",
        },
        {
          key: "abcdef0123456789abcd",
          name: "Connie Patel (connie@petrasoap.com)",
          department: "Finance",
        },
      ],
    });

    render(<ViewAsPicker open onOpenChange={vi.fn()} />);

    expect(await screen.findByText("Vince Alton")).toBeInTheDocument();
    expect(screen.getByText("Operations · VP Operations · vince@petrasoap.com")).toBeInTheDocument();
    expect(screen.getByText("Connie Patel")).toBeInTheDocument();
    expect(screen.getByText("Finance · connie@petrasoap.com")).toBeInTheDocument();

    const input = screen.getByRole("textbox", { name: "Find a person" });
    await userEvent.type(input, "vince@petrasoap.com");
    expect(screen.getByText("Vince Alton")).toBeInTheDocument();
    expect(screen.queryByText("Connie Patel")).toBeNull();

    await userEvent.clear(input);
    await userEvent.type(input, "finance");
    expect(screen.getByText("Connie Patel")).toBeInTheDocument();
    expect(screen.queryByText("Vince Alton")).toBeNull();
  });
});
