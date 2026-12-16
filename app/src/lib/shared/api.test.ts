import { afterEach, describe, expect, it, vi } from "vitest";
import { getNotices } from "./api";

// what operator_api/wire_codec.py sends for a list past 512 bytes with repeated shapes
const COMPACT = {"$w": 1, "$k": [["id", "item_id", "item_title", "comment_id", "kind", "actor_name", "snippet", "created_at", "read"]], "$s": ["Open POs for Croda this month", "shared it with you to edit", "s_aaaaaaaaaaaaaaaaaaaaaaaa", "2026-12-14T23:26:40Z"], "$d": {"notices": ["~r", 0, ["n_000000000000000000000000", ["~s", 2], ["~s", 0], null, "shared", "Ana Owner", ["~s", 1], ["~s", 3], false], ["n_000000000000000000000001", ["~s", 2], ["~s", 0], null, "shared", "Ana Owner", ["~s", 1], ["~s", 3], false], ["n_000000000000000000000002", ["~s", 2], ["~s", 0], null, "shared", "Ana Owner", ["~s", 1], ["~s", 3], false]], "unread": 3}};

afterEach(() => vi.unstubAllGlobals());

describe("shared items client", () => {
  it("reads a list the API sent in its compact form (the gallery broke on a second notice)", async () => {
    vi.stubGlobal(
      "fetch",
      vi.fn(async () => new Response(JSON.stringify(COMPACT), { status: 200, headers: { "content-type": "application/json", "x-plx-wire": "1" } })),
    );
    const got = await getNotices();
    expect(got.unread).toBe(3);
    expect(got.notices.map((n) => [n.item_title, n.kind, n.read])).toEqual(Array(3).fill(["Open POs for Croda this month", "shared", false]));
  });
});
