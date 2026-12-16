import { describe, expect, it } from "vitest";
import { chatFiles } from "./ask-chat-files";

const f = (n: number) => `/api/instruct/files/f_${String(n).padStart(24, "0")}`;

describe("chatFiles", () => {
  it("lists a file a later answer shows as its earlier version once, at its newest", () => {
    // 12-15 walk: a page built (v1, v2), then edited in a follow-up (v3): one file, not two
    const turns = [
      { answer: { documents: [{ name: "rev.html", kind: "html", size: 5, download_url: f(2), versions: [{ download_url: f(1) }] }] } },
      { answer: { documents: [
        { name: "rev.html", kind: "html", size: 6, download_url: f(3), versions: [{ download_url: f(1) }, { download_url: f(2) }] },
        { name: "shot.png", kind: "png", size: 7, download_url: f(4) },
      ] } },
    ];
    const files = chatFiles(turns as never, "c1", "2026-12-15T00:00:00Z");
    expect(files.map((x) => x.downloadUrl)).toEqual([f(3), f(4)]);
  });

  it("keeps different files that share a name", () => {
    const turns = [
      { answer: { documents: [{ name: "a.csv", kind: "csv", size: 1, download_url: f(1) }] } },
      { answer: { documents: [{ name: "a.csv", kind: "csv", size: 2, download_url: f(2) }] } },
      { answer: null },
    ];
    expect(chatFiles(turns as never, null, "d").map((x) => x.downloadUrl)).toEqual([f(2), f(1)]);
  });
});
