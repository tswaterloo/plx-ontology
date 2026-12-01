import { readFileSync } from "node:fs";
import { resolve } from "node:path";
import { cleanup, fireEvent, render, screen, waitFor } from "@testing-library/react";
import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";
import type { AlertKinds, HomeNeedItem, Me, WorkLogEvent } from "@/lib/types";

const openRecordMock = vi.fn();

const TEST_ME: Me = {
  auth: "dev",
  data_label: "test",
  dev_mode: true,
  display_name: "Vince",
  email: "vince@example.com",
  owner: true,
  principal: "employee:vince",
  proof: "fixture",
  roles: ["owner"],
  tenant: "test",
};

vi.mock("@/components/auth", () => ({
  useAuth: () => ({
    state: { status: "signed-in" as const, me: TEST_ME },
    signOut: vi.fn(),
    retry: vi.fn(),
  }),
}));

vi.mock("@/components/shell", () => ({
  MobileAccount: () => null,
  MobileSearch: () => null,
}));

vi.mock("@/app/(w)/shell", () => ({
  useW: () => ({
    openRecord: openRecordMock,
    tell: vi.fn(),
    search: vi.fn(),
  }),
}));

vi.mock("@/components/record-list", () => ({
  RecordList: () => <div data-testid="record-list-stub" />,
}));

import {
  cancelPrefetchRecords,
  prefetchRecord,
  prefetchRouteData,
} from "@/lib/api";
import { pinnable } from "@/lib/pins";
import { clearSavedFor, setSavedUser } from "@/lib/saved";
import { PinButton } from "@/components/ui/toolbar";
import { Button } from "@/components/ui/button";
import { WorkLogRow } from "@/components/work-log";
import { AlertKindsSection } from "@/components/watching/alert-kinds";
import { DeliverableArtwork } from "@/components/artifacts/deliverable-artwork";
import type { StudioFormatId } from "@/components/artifacts/artifacts-studio";
import { WeekTracker } from "@/components/team/dashboard";
import { Holds, resolveHoldTarget } from "@/components/quality-holds";

const APP_ROOT = resolve(process.cwd());

function jsonResponse(body: unknown, status = 200): Response {
  return new Response(JSON.stringify(body), {
    status,
    headers: { "Content-Type": "application/json" },
  });
}

describe("R6-5 Enterprise Audit Fixes", () => {
  const realFetch = globalThis.fetch;

  beforeEach(() => {
    openRecordMock.mockReset();
    clearSavedFor("vince@example.com");
    setSavedUser("vince@example.com");
    window.history.replaceState({}, "", "/");
  });

  afterEach(() => {
    cleanup();
    globalThis.fetch = realFetch;
    cancelPrefetchRecords();
    clearSavedFor("vince@example.com");
    setSavedUser(null);
    window.history.replaceState({}, "", "/");
  });

  describe("1. PinButton and pinnable() on >300-char URLs", () => {
    it("allows valid internal meeting brief paths up to 1024 chars and blocks unsafe or oversized URLs", () => {
      const longHref = `/meetings/brief/CalendarEvent/${"AAMkAGI2THVSAAA=".repeat(22)}?view=summary`;
      expect(longHref.length).toBeGreaterThan(360);
      expect(longHref.length).toBeLessThanOrEqual(1024);
      expect(pinnable(longHref)).toBe(true);

      const maxEdge = `/${"a".repeat(1023)}`;
      expect(maxEdge.length).toBe(1024);
      expect(pinnable(maxEdge)).toBe(true);

      const tooLong = `/${"a".repeat(1024)}`;
      expect(tooLong.length).toBe(1025);
      expect(pinnable(tooLong)).toBe(false);

      expect(pinnable("//evil.example/steal")).toBe(false);
      expect(pinnable("/path\\backslash")).toBe(false);
      expect(pinnable("https://evil.example/foo")).toBe(false);
      expect(pinnable("javascript:alert(1)")).toBe(false);
      expect(pinnable("/javascript:alert(1)")).toBe(false);
      expect(pinnable("/bad\u0007control")).toBe(false);
      expect(pinnable("/qc/legacy")).toBe(false);
      expect(pinnable("/rd-projects/legacy")).toBe(false);
    });

    it("renders and toggles PinButton cleanly on a 380-char /meetings/brief URL", async () => {
      const briefHref = `/meetings/brief/CalendarEvent/${"X9kQp2Lm".repeat(44)}`;
      expect(briefHref.length).toBeGreaterThan(380);
      window.history.replaceState({}, "", briefHref);
      globalThis.fetch = vi.fn().mockResolvedValue(jsonResponse({ ok: true }));

      render(<PinButton label="Weekly Ops Sync Brief" />);

      const btn = await screen.findByTestId("pin-page");
      expect(btn).toHaveAttribute("aria-pressed", "false");

      fireEvent.click(btn);
      await waitFor(() => {
        expect(screen.getByTestId("pin-page")).toHaveAttribute("aria-pressed", "true");
      });

      fireEvent.click(screen.getByTestId("pin-page"));
      await waitFor(() => {
        expect(screen.getByTestId("pin-page")).toHaveAttribute("aria-pressed", "false");
      });
    });
  });

  describe("2. Prefetch storm removal, concurrency cap, and abort safety", () => {
    it("does not flood heavy or 425/500 backend endpoints across routes", async () => {
      const requested: string[] = [];
      globalThis.fetch = vi.fn(async (input: RequestInfo | URL) => {
        const url = typeof input === "string" ? input : input instanceof URL ? input.toString() : input.url;
        requested.push(url);
        return jsonResponse({});
      });

      for (const route of ["/", "/assist", "/insights", "/team", "/data-health"]) {
        prefetchRouteData(route);
      }
      await new Promise((r) => setTimeout(r, 20));

      const forbidden = [
        "/api/insights/",
        "/api/autopilot/drafts",
        "/api/home/needs",
        "/api/team",
        "/api/data-health",
        "/api/trust",
        "/api/answers/",
        "/api/measures/candidates",
        "/api/feedback",
      ];
      for (const url of requested) {
        for (const bad of forbidden) {
          expect(url).not.toContain(bad);
        }
      }
    });

    it("caps concurrent route prefetches at <= 2 in flight", async () => {
      let currentInFlight = 0;
      let maxInFlight = 0;
      const pendingResolvers: Array<() => void> = [];

      globalThis.fetch = vi.fn(
        () =>
          new Promise<Response>((resolve) => {
            currentInFlight += 1;
            maxInFlight = Math.max(maxInFlight, currentInFlight);
            pendingResolvers.push(() => {
              currentInFlight -= 1;
              resolve(jsonResponse({ ok: true }));
            });
          }),
      );

      prefetchRouteData("/ops");
      prefetchRouteData("/records");
      await new Promise((r) => setTimeout(r, 10));
      expect(maxInFlight).toBeLessThanOrEqual(2);

      while (pendingResolvers.length > 0) {
        const next = pendingResolvers.shift();
        next?.();
        await new Promise((r) => setTimeout(r, 0));
      }
      expect(maxInFlight).toBeLessThanOrEqual(2);
    });

    it("sends X-PLX-Ahead on prefetchRecord without polling and aborts on cancelPrefetchRecords()", async () => {
      const requested: string[] = [];
      const headersSeen: Array<string | null> = [];
      globalThis.fetch = vi.fn(async (input: RequestInfo | URL, init?: RequestInit) => {
        const url = typeof input === "string" ? input : input instanceof URL ? input.toString() : input.url;
        requested.push(url);
        const hdrs = new Headers(init?.headers);
        headersSeen.push(hdrs.get("X-PLX-Ahead"));
        return jsonResponse({ reading: true });
      });

      prefetchRecord("PurchaseOrder", "PO-R6-900");
      await new Promise((r) => setTimeout(r, 30));

      expect(globalThis.fetch).toHaveBeenCalledTimes(2);
      expect(requested.some((u) => u.includes("quick=1&core=1"))).toBe(true);
      expect(requested.some((u) => u.endsWith("?quick=1"))).toBe(true);
      expect(headersSeen).toEqual(["1", "1"]);

      const deferredSignals: AbortSignal[] = [];
      globalThis.fetch = vi.fn(
        (_input: RequestInfo | URL, init?: RequestInit) =>
          new Promise<Response>((_resolve, reject) => {
            if (init?.signal) deferredSignals.push(init.signal);
            init?.signal?.addEventListener("abort", () => {
              reject(new DOMException("Aborted", "AbortError"));
            });
          }),
      );

      prefetchRecord("SalesOrder", "SO-R6-901");
      await new Promise((r) => setTimeout(r, 5));
      expect(deferredSignals.length).toBe(2);
      expect(deferredSignals.every((s) => !s.aborted)).toBe(true);

      cancelPrefetchRecords();
      expect(deferredSignals.every((s) => s.aborted)).toBe(true);
    });
  });

  describe("3. /assist?tab=log horizontal wrap and overflow protection", () => {
    it("renders WorkLogRow with wrapping and overflow clipping instead of nowrap truncate", () => {
      const evt: WorkLogEvent = {
        at: "2026-11-29T00:00:00Z",
        kind: "action",
        mine: true,
        pinned: false,
        seq: 1,
        source: "actions_journal",
        thread: "thr-r6-1",
        title: "Approve Vince's Mission Control request (TASK-6033-UNBROKEN-IDENTIFIER-MUST-WRAP-CLEANLY)",
        verb: "executed",
      };

      render(<WorkLogRow e={evt} />);
      const row = screen.getByTestId("work-log-row");
      expect(row.className).toContain("overflow-hidden");
      expect(row.className).toContain("min-w-0");

      const titleSpan = screen.getByText(evt.title);
      expect(titleSpan.className).toContain("break-words");
      expect(titleSpan.className).toContain("[overflow-wrap:anywhere]");
      expect(titleSpan.parentElement?.className).not.toContain("truncate");
      expect(titleSpan.parentElement?.className).toContain("[overflow-wrap:anywhere]");
    });

    it("keeps wrap and overflow classes on assist log tab source", () => {
      const assistSource = readFileSync(resolve(APP_ROOT, "src/app/(w)/assist/page.tsx"), "utf8");
      expect(assistSource).toContain("card mt-6 min-w-0 overflow-hidden p-5");
      expect(assistSource).toContain("break-words [overflow-wrap:anywhere]");
      expect(assistSource).not.toContain("text-[var(--w-line-2)]");
    });
  });

  describe("4. /?show=alerts alert-kinds non-crushing layout", () => {
    it("gives kind and type labels explicit wrap floor instead of shrinking to single characters", () => {
      const reg: AlertKinds = {
        rule: "per-type",
        kinds: [
          { kind: "purchasing", label: "Purchasing", surface: "alert" },
          { kind: "quality", label: "Quality holds", surface: "alert" },
        ],
        types: [
          {
            kind: "purchasing",
            type: "late_po",
            label: "Late purchase order",
            default: "on",
            actionable: true,
            home: true,
          },
          {
            kind: "quality",
            type: "batch_hold",
            label: "Batch on quality hold",
            default: "on",
            actionable: true,
            home: true,
          },
        ],
      };

      const { container } = render(
        <AlertKindsSection data={{ reg, briefing: null, error: null, retry: () => {} }} compact />,
      );

      const poLabel = screen.getByText("Late purchase order");
      expect(poLabel.className).toContain("min-w-[min(160px,100%)]");
      expect(poLabel.className).toContain("break-words");

      const kindLabel = screen.getByText("Purchasing");
      expect(kindLabel.className).toContain("min-w-[min(140px,100%)]");
      expect(kindLabel.className).toContain("break-words");

      const summary = container.querySelector("summary");
      expect(summary?.className).toContain("flex-wrap");
    });
  });

  describe("5. DeliverableArtwork SVG contrast and readability", () => {
    const formats: StudioFormatId[] = ["sheets", "docs", "slides", "charts", "custom"];

    it("has zero low-contrast fills and zero sub-7px text nodes across all 5 deliverable previews", () => {
      const bannedFills = new Set(["#FFFFFF", "#C9C2B8", "#A8A29E", "#059669", "#D97706", "#0369A1"]);
      for (const fmt of formats) {
        const { container } = render(<DeliverableArtwork id={fmt} active />);
        const texts = Array.from(container.querySelectorAll("svg text"));
        expect(texts.length).toBeGreaterThan(0);

        for (const node of texts) {
          const fill = (node.getAttribute("fill") ?? "").toUpperCase();
          expect(bannedFills.has(fill)).toBe(false);

          const rawSize = node.getAttribute("font-size");
          expect(rawSize).not.toBeNull();
          expect(Number(rawSize)).toBeGreaterThanOrEqual(7);
        }

        if (fmt === "sheets") {
          const totalText = Array.from(container.querySelectorAll("svg text")).find(
            (n) => n.textContent?.trim() === "$305,370",
          );
          expect(totalText?.getAttribute("fill")?.toUpperCase()).toBe("#065F46");
        }
        cleanup();
      }
    });
  });

  describe("6. Contrast tokens and /quality fast batch hold clicks", () => {
    it("removes text-faint/45 from team dashboard and renders dashes with readable muted ink", () => {
      const teamSource = readFileSync(resolve(APP_ROOT, "src/components/team/dashboard.tsx"), "utf8");
      expect(teamSource).not.toContain("text-faint/45");

      const homeSource = readFileSync(resolve(APP_ROOT, "src/app/(w)/page.tsx"), "utf8");
      expect(homeSource).not.toContain("text-[var(--w-line-2)]");

      render(
        <WeekTracker
          weeks={[
            {
              week: "2026-11-23",
              to: "2026-11-27",
              partial: true,
              done: 12,
              received: 8,
              closed: 2,
              replies: 0,
              reply_minutes: null,
              saved_minutes: null,
            },
          ]}
          waiting={0}
        />,
      );

      const dash = screen.getByLabelText("none");
      expect(dash.className).toContain("text-muted");
      expect(dash.className).not.toContain("text-faint/45");
    });

    it("gives disabled primary buttons high-contrast muted surface styling instead of pale white-on-accent", () => {
      render(<Button disabled>Save draft</Button>);
      const btn = screen.getByRole("button", { name: "Save draft" });
      expect(btn.className).toContain("disabled:opacity-100");
      expect(btn.className).toContain("disabled:bg-surface-2");
      expect(btn.className).toContain("disabled:text-muted");

      const wCss = readFileSync(resolve(APP_ROOT, "src/app/(w)/w.css"), "utf8");
      expect(wCss).toContain("[data-dir=\"w\"] :is(button, a).bg-fg.text-bg:disabled");
      expect(wCss).not.toContain("rgb(255 255 255 / 0.65)");
    });

    it("resolves and opens Batch hold rows immediately without blocking on /api/suggest", async () => {
      const holdItem: HomeNeedItem = {
        id: "hold-batch-9001",
        action: "decide",
        action_label: "Review hold",
        draft_ready: false,
        href: "/object/Batch/BATCH-9001",
        kind: "alert",
        line: "QA hold awaiting release",
        object_id: "BATCH-9001",
        object_type: "Batch",
        rank: 1,
        source: "alerts",
        source_label: "Quality",
        state: "open",
        still_open: true,
        title: "Batch BATCH-9001 on hold",
      };

      expect(resolveHoldTarget(holdItem)).toEqual({
        objectId: "BATCH-9001",
        href: "/object/Batch/BATCH-9001",
      });
      expect(
        resolveHoldTarget({
          ...holdItem,
          href: "/batches?h=batch-h-1",
          object_id: null,
        }),
      ).toEqual({
        objectId: "batch-h-1",
        href: "/batches?h=batch-h-1",
      });
      expect(
        resolveHoldTarget({
          ...holdItem,
          href: "/quality",
          object_id: null,
          links: [{ label: "BATCH-77", href: "/object/Batch/BATCH-77" }],
        }),
      ).toEqual({
        objectId: "BATCH-77",
        href: "/object/Batch/BATCH-77",
      });

      const fetchedUrls: string[] = [];
      globalThis.fetch = vi.fn(async (input: RequestInfo | URL) => {
        const url = typeof input === "string" ? input : input instanceof URL ? input.toString() : input.url;
        fetchedUrls.push(url);
        if (url.includes("/api/home/needs")) {
          return jsonResponse({ items: [holdItem], parts: [] });
        }
        return jsonResponse({ suggestions: [] });
      });

      render(<Holds />);

      const rowButton = await screen.findByRole("button", { name: /Batch BATCH-9001 on hold/i });
      fireEvent.click(rowButton);

      expect(openRecordMock).toHaveBeenCalledTimes(1);
      expect(openRecordMock).toHaveBeenCalledWith("BATCH-9001", "/object/Batch/BATCH-9001");
      expect(fetchedUrls.some((u) => u.includes("/api/suggest"))).toBe(false);
    });
  });
});
