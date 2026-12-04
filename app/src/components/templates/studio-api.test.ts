import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";
import { beginAuthCheck, setTokenProvider, settleAuth } from "@/lib/api";
import { ApiError } from "@/lib/errors";
import { setViewingAs, VIEW_AS_HEADER } from "@/lib/view-as";
import {
  deleteBrandLogo,
  extractTemplateFile,
  getBrandKit,
  getRepoTemplates,
  saveBrandKit,
} from "./studio-api";

const VIEW_KEY = "0123456789abcdef0123";

describe("studio-api client parity", () => {
  const fetchMock = vi.fn<typeof fetch>();

  beforeEach(() => {
    vi.stubGlobal("fetch", fetchMock);
    fetchMock.mockReset();
    setViewingAs(null);
    setTokenProvider(null);
    settleAuth();
  });

  afterEach(() => {
    setViewingAs(null);
    setTokenProvider(null);
    settleAuth();
    vi.unstubAllGlobals();
  });

  it("attaches X-PLX-View-As on GET and refuses non-GET writes locally during View-As", async () => {
    setViewingAs({ key: VIEW_KEY, name: "Vince Example" });
    fetchMock.mockResolvedValue(
      new Response(JSON.stringify({ templates: [] }), {
        status: 200,
        headers: { "Content-Type": "application/json" },
      }),
    );

    await getRepoTemplates();
    expect(fetchMock).toHaveBeenCalledTimes(1);
    const repoHeaders = fetchMock.mock.calls[0][1]?.headers as Record<string, string>;
    expect(repoHeaders[VIEW_AS_HEADER]).toBe(VIEW_KEY);

    fetchMock.mockResolvedValueOnce(
      new Response(
        JSON.stringify({
          company_name: "",
          header_text: "",
          footer_text: "",
          accent_color: "#0f172a",
          logo_data_url: null,
          logo_filename: null,
          logo_mime: null,
          logo_size_bytes: 0,
          updated_at: null,
          updated_by: null,
          can_edit: false,
        }),
        { status: 200, headers: { "Content-Type": "application/json" } },
      ),
    );
    const kit = await getBrandKit();
    expect(kit.can_edit).toBe(false);
    const brandHeaders = fetchMock.mock.calls[1][1]?.headers as Record<string, string>;
    expect(brandHeaders[VIEW_AS_HEADER]).toBe(VIEW_KEY);

    fetchMock.mockClear();

    await expect(
      saveBrandKit({
        company_name: "Blocked",
        header_text: "",
        footer_text: "",
        accent_color: "#0f172a",
      }),
    ).rejects.toMatchObject({ status: 403, code: "view_as_refused" });

    await expect(deleteBrandLogo()).rejects.toMatchObject({
      status: 403,
      code: "view_as_refused",
    });

    await expect(
      extractTemplateFile({ name: "doc.md", data: "aGVsbG8=" }),
    ).rejects.toMatchObject({ status: 403, code: "view_as_refused" });

    // No network calls left the browser for refused writes
    expect(fetchMock).not.toHaveBeenCalled();
  });

  it("retries early 401 GET after Entra auth settles and preserves incident IDs on errors", async () => {
    beginAuthCheck();
    let resolveFirst!: (res: Response) => void;
    fetchMock
      .mockImplementationOnce(
        () =>
          new Promise<Response>((resolve) => {
            resolveFirst = resolve;
          }),
      )
      .mockResolvedValueOnce(
        new Response(JSON.stringify({ templates: [] }), {
          status: 200,
          headers: { "Content-Type": "application/json" },
        }),
      );

    const pending = getRepoTemplates();
    await vi.waitFor(() => expect(fetchMock).toHaveBeenCalledTimes(1));
    resolveFirst(
      new Response(
        JSON.stringify({ error: { code: "unauthenticated", message: "Sign in" } }),
        { status: 401, headers: { "Content-Type": "application/json" } },
      ),
    );
    await new Promise((r) => setTimeout(r, 0));
    setTokenProvider(async () => "entra-token-123");
    settleAuth();

    const result = await pending;
    expect(result.templates).toEqual([]);
    expect(fetchMock).toHaveBeenCalledTimes(2);
    const retryHeaders = fetchMock.mock.calls[1][1]?.headers as Record<string, string>;
    expect(retryHeaders.Authorization).toBe("Bearer entra-token-123");

    // Server internal error carries incident ID through apiErrorFrom
    fetchMock.mockResolvedValueOnce(
      new Response(
        JSON.stringify({
          error: { code: "internal", message: "Something failed (incident deadbeef12)." },
        }),
        { status: 500, headers: { "Content-Type": "application/json" } },
      ),
    );
    try {
      await getBrandKit();
      throw new Error("expected failure");
    } catch (err) {
      expect(err).toBeInstanceOf(ApiError);
      expect((err as ApiError).incident).toBe("deadbeef12");
    }
  });
});
