import { render, screen } from "@testing-library/react";
import { beforeEach, describe, expect, it, vi } from "vitest";

const replace = vi.hoisted(() => vi.fn());
vi.mock("next/navigation", () => ({
  useRouter: () => ({ push: vi.fn(), replace }),
}));

vi.mock("@/components/shared/library", () => ({
  Library: () => <div data-testid="library">Library</div>,
}));

vi.mock("@/components/ui/toolbar", () => ({
  Toolbar: ({ title }: { title: string }) => (
    <header>
      <h1>{title}</h1>
    </header>
  ),
}));

import { ArtifactsStudio, movedTab } from "./artifacts-studio";

describe("ArtifactsStudio", () => {
  beforeEach(() => {
    vi.clearAllMocks();
    window.history.replaceState(null, "", "/artifacts");
  });

  it("is the library alone: no Templates or Brand & Logo tab, no house look on this page (owner 12-14)", () => {
    render(<ArtifactsStudio />);
    expect(screen.getByTestId("library")).toBeInTheDocument();
    expect(screen.queryAllByRole("tab")).toEqual([]);
    for (const gone of ["Templates", "Brand & Logo"]) expect(screen.queryByText(gone)).toBeNull();
    expect(replace).not.toHaveBeenCalled();
  });

  it("opens an old templates or logo link where they live now, on the Templates page", () => {
    expect(movedTab("?tab=templates", "")).toBe("/templates");
    expect(movedTab("?tab=skills", "")).toBe("/templates");
    expect(movedTab("?tab=brand", "")).toBe("/templates#company-logo");
    expect(movedTab("", "#logo")).toBe("/templates#company-logo");
    expect(movedTab("?tab=deliverables", "")).toBeNull();
    expect(movedTab("?view=shared", "")).toBeNull();
    window.history.replaceState(null, "", "/artifacts?tab=brand");
    render(<ArtifactsStudio />);
    expect(replace).toHaveBeenCalledWith("/templates#company-logo");
  });
});
