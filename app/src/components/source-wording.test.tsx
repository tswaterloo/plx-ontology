import { render, screen } from "@testing-library/react";
import { describe, expect, it, vi } from "vitest";
import { ApiError } from "@/lib/errors";

vi.mock("@/lib/api", async (importOriginal) => {
  const real = await importOriginal<typeof import("@/lib/api")>();
  return { ...real, fileOriginal: vi.fn(() => Promise.reject(new ApiError(404, "not_found"))) };
});

import { ordinal } from "./answer-sources";
import { FileViewer } from "./files";

describe("the sources' own words (12-05 review)", () => {
  it("the other records read alike are named 2nd, 3rd… never bare numbers that read as source numbers", () => {
    expect([2, 3, 4, 11, 12, 13, 21, 22, 103].map(ordinal)).toEqual(["2nd", "3rd", "4th", "11th", "12th", "13th", "21st", "22nd", "103rd"]);
  });

  it("a file page whose text opened never says it couldn't find the file when only the original won't open", async () => {
    render(<FileViewer handle="sharepoint://d/i@1" name="a.txt" textBelow />);
    expect(await screen.findByTestId("file-gone")).toHaveTextContent("The file itself can't be opened here right now; what was read from it is below.");
    expect(screen.queryByText(/Couldn't find that/)).toBeNull();
  });

  it("with nothing below it, the open failure is said as it is", async () => {
    render(<FileViewer handle="sharepoint://d/i@1" name="a.txt" />);
    expect(await screen.findByTestId("file-gone")).toHaveTextContent(/Couldn't find that/);
  });
});
