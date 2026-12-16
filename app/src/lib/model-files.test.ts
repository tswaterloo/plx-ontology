import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";
import { makeFileByModel, setTokenProvider, settleAuth } from "@/lib/api";
import { ApiError } from "@/lib/errors";

const json = (body: unknown) =>
  new Response(JSON.stringify(body), { status: 200, headers: { "Content-Type": "application/json" } });

describe("makeFileByModel (a file the model makes outside a chat)", () => {
  const fetchMock = vi.fn<typeof fetch>();
  beforeEach(() => {
    vi.stubGlobal("fetch", fetchMock);
    fetchMock.mockReset();
    setTokenProvider(null);
    settleAuth();
  });
  afterEach(() => vi.unstubAllGlobals());

  it("starts the run, says it is still running, and returns the made file", async () => {
    fetchMock
      .mockResolvedValueOnce(json({ status: "running", job_id: "mf_1", message: "Still making the Word file (0 s so far)" }))
      .mockResolvedValueOnce(json({ status: "running", job_id: "mf_1", message: "Still making the Word file (4 s so far)" }))
      .mockResolvedValueOnce(json({ status: "made", job_id: "mf_1", file_id: "f_x", name: "Open POs.docx", kind: "docx", download_url: "/api/instruct/files/f_x" }));
    const said: string[] = [];
    const made = await makeFileByModel({ kind: "docx", name: "Open POs", chart: { kind: "bar" } }, (m) => said.push(m), async () => undefined);
    expect(made.download_url).toBe("/api/instruct/files/f_x");
    expect(said).toEqual(["Still making the Word file (0 s so far)", "Still making the Word file (4 s so far)"]);
    expect(JSON.parse(String(fetchMock.mock.calls[0][1]?.body))).toEqual({ kind: "docx", name: "Open POs", chart: { kind: "bar" } });
    expect(String(fetchMock.mock.calls[1][0])).toContain("/api/model-files/mf_1");
  });

  it("throws the model's own why when nothing was made", async () => {
    fetchMock.mockResolvedValueOnce(json({ status: "not_made", job_id: "mf_2", why: "The docx file x.docx was not made: I could not draw it." }));
    await expect(makeFileByModel({ kind: "docx", name: "x", text: "y" })).rejects.toMatchObject({
      code: "not_made",
      detail: expect.stringContaining("I could not draw it."),
    });
    expect(ApiError).toBeTruthy();
  });
});
