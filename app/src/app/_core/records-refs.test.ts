import { describe, expect, it, vi } from "vitest";

const mocks = vi.hoisted(() => ({ getSource: vi.fn() }));
vi.mock("@/lib/api", async (orig) => ({
  ...(await orig<typeof import("@/lib/api")>()),
  getSource: (...a: unknown[]) => mocks.getSource(...a),
}));

import { readRef } from "./records";

describe("readRef", () => {
  it("never asks the server for a session's short reference (it opens nothing outside its session)", async () => {
    mocks.getSource.mockReset();
    const got = await readRef("graph-mail://r.jb4ipvs4uy");
    expect(mocks.getSource).not.toHaveBeenCalled();
    expect(got.failed).toBe(true);
    expect(got.ready).toBe(true);
  });

  it("still reads a full handle", async () => {
    mocks.getSource.mockReset();
    mocks.getSource.mockResolvedValue({ handle: "h", system: "graph_mail", label: "Email", kind: "text", title: "Re: PO 5563", text: "x", fields: {} });
    const h = "graph-mail://29e05178-0bd1-49b9-be6e-b01be1975f70/AAkALgAAAAAAHYQDEapmEc2byACqAC-EWg0Adt0t@CQAAAB";
    await readRef(h);
    expect(mocks.getSource).toHaveBeenCalledWith(h);
  });
});
