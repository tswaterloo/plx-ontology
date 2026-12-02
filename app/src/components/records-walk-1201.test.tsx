import { fireEvent, render, screen } from "@testing-library/react";
import { describe, expect, it, vi } from "vitest";
import { searchTermOf } from "@/lib/format";
import { FieldGrid } from "./source-view";

describe("Records walk 12-01", () => {
  it("search finds a number typed the way the app shows it ('PO 100109')", () => {
    expect(searchTermOf("PO 100109")).toBe("PO100109");
    expect(searchTermOf("so 154555")).toBe("SO154555");
    expect(searchTermOf("Croda")).toBe("Croda");
    expect(searchTermOf("PO croda")).toBe("PO croda");
  });

  it("a field naming an order number opens that order", () => {
    const opened = vi.fn();
    window.addEventListener("workbench:open-record", (e) => opened((e as CustomEvent).detail));
    render(<FieldGrid pairs={[["Order number", "PO100109"], ["Supplier", "Croda Canada Ltd"]]} />);
    fireEvent.click(screen.getByRole("button", { name: "PO100109" }));
    expect(opened).toHaveBeenCalledWith(expect.objectContaining({ q: "PO100109" }));
    expect(screen.queryByRole("button", { name: "Croda Canada Ltd" })).toBeNull();
  });
});

describe("Follow says why it failed (walk 12-01: 422 shown only as a red tint)", () => {
  it("shows the server's sentence beside the button", async () => {
    vi.resetModules();
    vi.doMock("@/lib/ready", () => ({ afterReady: (f: () => void) => { f(); return () => undefined; } }));
    vi.doMock("@/lib/api", async (orig) => {
      const { ApiError } = await import("@/lib/errors");
      return {
        ...(await orig<typeof import("@/lib/api")>()),
        getWatchlist: () => Promise.resolve({ configured: true, follows: [] }),
        setFollowing: () => Promise.reject(new ApiError(422, "follow_refused", undefined, "That is not a record id.")),
      };
    });
    const { FollowButton } = await import("./follow-button");
    render(<FollowButton objectId={'Batch:bc.batches:{"id":1}'} />);
    fireEvent.click(await screen.findByRole("button", { name: /Follow/ }));
    expect(await screen.findByTestId("follow-problem")).toHaveTextContent("Not followed: That is not a record id.");
  });
});
