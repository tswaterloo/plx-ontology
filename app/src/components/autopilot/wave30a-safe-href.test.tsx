import { cleanup, render, screen, within } from "@testing-library/react";
import { afterEach, describe, expect, it } from "vitest";
import { AlertCard } from "@/components/autopilot/alert";
import { JobCard } from "@/components/autopilot/job";
import { PreparedOutputs, TodoCard } from "@/components/autopilot/todo";
import { DriveStrip, driveLines } from "@/components/work-preview/drive";
import type { PreparedItem } from "@/lib/api";
import type { ProjectItem, ProjectRoadmapResponse } from "@/lib/projects-api";

afterEach(() => {
  cleanup();
});

const UNSAFE_HREFS = [
  { label: "Bad JS", href: "javascript:alert(1)" },
  { label: "Bad Data", href: "data:text/html,<script>alert(1)</script>" },
  { label: "Bad ProtoRel", href: "//evil.example/phish" },
  { label: "Bad VB", href: "vbscript:msgbox(1)" },
];

const SAFE_HREFS = [
  { label: "Record Link", href: "/object/PurchaseOrder:123" },
  { label: "Portal Link", href: "https://portal.example/po/123" },
];

function makeItem(over: Partial<PreparedItem>): PreparedItem {
  return {
    item_id: "ap_xss_1",
    sender: "Alice Buyer",
    channel: "mail",
    subject: "PO 123 check",
    message: "Please review this record.",
    kind: "alert",
    to: [],
    cc: [],
    body: "",
    edited: false,
    ask: "",
    facts: [],
    summary: "PO 123 needs attention",
    created_at: "2026-12-04T10:00:00Z",
    links: [...UNSAFE_HREFS, ...SAFE_HREFS],
    ...over,
  };
}

describe("Wave 30A Pass J P1: safeHref sanitization across autopilot & work-preview", () => {
  it("AlertCard (list and detail) drops unsafe hrefs and keeps safe /object and https links", () => {
    for (const detail of [false, true]) {
      cleanup();
      render(<AlertCard item={makeItem({ kind: "alert" })} detail={detail} onGone={() => undefined} />);
      const card = screen.getByTestId("prepared-alert");
      for (const bad of UNSAFE_HREFS) {
        expect(within(card).queryByRole("link", { name: bad.label })).toBeNull();
      }
      const rec = within(card).getByRole("link", { name: "Record Link" });
      expect(rec.getAttribute("href")).toBe("/object/PurchaseOrder/PurchaseOrder%3A123");
      expect(rec.getAttribute("target")).toBeNull();

      const ext = within(card).getByRole("link", { name: "Portal Link" });
      expect(ext.getAttribute("href")).toBe("https://portal.example/po/123");
      expect(ext.getAttribute("target")).toBe("_blank");
      expect(ext.getAttribute("rel")).toContain("noopener");
    }
  });

  it("JobCard (list and detail) drops unsafe hrefs and keeps safe links", () => {
    for (const detail of [false, true]) {
      cleanup();
      render(<JobCard item={makeItem({ kind: "job" })} detail={detail} onGone={() => undefined} />);
      const card = screen.getByTestId("prepared-job");
      for (const bad of UNSAFE_HREFS) {
        expect(within(card).queryByRole("link", { name: bad.label })).toBeNull();
      }
      const rec = within(card).getByRole("link", { name: "Record Link" });
      expect(rec.getAttribute("href")).toBe("/object/PurchaseOrder:123");
      const ext = within(card).getByRole("link", { name: "Portal Link" });
      expect(ext.getAttribute("href")).toBe("https://portal.example/po/123");
      expect(ext.getAttribute("target")).toBe("_blank");
    }
  });

  it("TodoCard (list and detail) and PreparedOutputs drop unsafe hrefs and download_urls", () => {
    for (const detail of [false, true]) {
      cleanup();
      render(
        <TodoCard
          item={makeItem({
            kind: "todo",
            prepared_documents: [
              { file_id: "", name: "bad.pdf", summary: "Bad doc", download_url: "javascript:alert(1)" },
              { file_id: "", name: "good.pdf", summary: "Good doc", download_url: "https://files.example/good.pdf" },
            ],
          })}
          detail={detail}
          onGone={() => undefined}
        />,
      );
      const card = screen.getByTestId("prepared-todo");
      for (const bad of UNSAFE_HREFS) {
        expect(within(card).queryByRole("link", { name: bad.label })).toBeNull();
      }
      expect(within(card).getByRole("link", { name: "Record Link" }).getAttribute("href")).toBe("/object/PurchaseOrder:123");
      expect(within(card).getByRole("link", { name: "Portal Link" }).getAttribute("href")).toBe("https://portal.example/po/123");
    }

    cleanup();
    render(
      <PreparedOutputs
        item={makeItem({
          kind: "todo",
          prepared_documents: [
            { file_id: "", name: "evil.html", summary: "Unsafe", download_url: "javascript:alert(1)" },
            { file_id: "", name: "proto.html", summary: "ProtoRel", download_url: "//evil.example/file" },
            { file_id: "", name: "ok.pdf", summary: "Safe", download_url: "/api/instruct/files/f1" },
          ],
        })}
      />,
    );
    const anchors = screen.getAllByRole("link");
    expect(anchors).toHaveLength(1);
    expect(anchors[0].getAttribute("href")).toBe("/api/instruct/files/f1");
  });

  it("driveLines and DriveStrip drop unsafe open_url/href values and render safe ones", () => {
    const mkProj = (id: string, title: string, open_url: string | null): ProjectItem => ({
      id,
      title,
      source: "mc",
      scope: "company",
      stage: "blocked",
      priority: "normal",
      pool_status: "claimed",
      owner: "Ana",
      collaborators: [],
      ball_in_court: "Ana",
      ball_mine: true,
      passed_to_me: false,
      mine: true,
      waiting_on: "",
      progress_pct: 50,
      measure: null,
      measure_note: "",
      blockers: [{ kind: "gate", label: "Waiting on approval", count: 1, oldest_days: 2 }],
      last_activity: null,
      open_url,
      open_label: "Open",
      health: null,
      value_usd: null,
      value_cad: null,
      due_date: null,
      linked_records: [],
      threads: [],
      notes: "",
      workbench_notes: "",
      handoff_log: [],
      negotiation: null,
      comments: [],
      updated_at: "",
      agent_lease: {
        status: "none",
        job_id: null,
        objective: "",
        by: "",
        at: null,
        progress: "",
        summary: "",
        note: "",
        mine: false,
        inspect_url: null,
      },
    });

    const projects: ProjectRoadmapResponse = {
      as_of: "2026-12-04",
      items: [
        mkProj("p1", "Evil JS", "javascript:alert(1)"),
        mkProj("p2", "Evil Data", "data:text/html,<script>alert(1)</script>"),
        mkProj("p3", "Evil Proto", "//evil.example/x"),
        mkProj("p4", "Safe HTTPS", "https://mc.example/p4"),
        mkProj("p5", "Safe Path", "/object/Project/p5"),
      ],
      counts: { all: 5, company: 5, cross_team: 0, team_pool: 0, personal: 0, unclaimed_pool: 0 },
      source_counts: { mc: 5 },
      summary: {
        projects: 5,
        active_projects: 5,
        blocked: 5,
        passed_to_me: 0,
        with_agent_job: 0,
        tasks_open: 5,
        tasks_closed_7d: 0,
        tasks_opened_7d: 0,
        tasks_opened_7d_note: "",
        overdue_by_age: { under_7d: 0, d7_30: 0, over_30d: 0 },
        gates_pending: 5,
        people: [],
        recurring: [],
      },
      parts: [],
    };

    const lines = driveLines({
      who: { You: "You", you: "you" },
      insights: null,
      finished: [],
      waiting: [],
      projects,
      now: Date.parse("2026-12-04T12:00:00Z"),
    });
    expect(lines.blockers.map((b) => [b.key, b.href])).toEqual([
      ["p1", null],
      ["p2", null],
      ["p3", null],
      ["p4", "https://mc.example/p4"],
      ["p5", "/object/Project/p5"],
    ]);

    // Also verify DriveStrip itself sanitizes direct DriveLines input
    render(
      <DriveStrip
        lines={{
          work: "You work on orders.",
          progress: "Progress.",
          blockers: [
            { key: "b1", text: "Blocked JS.", href: "javascript:alert(1)" },
            { key: "b2", text: "Blocked Safe.", href: "https://mc.example/ok" },
            { key: "b3", text: "Blocked Internal.", href: "/object/Project/p5" },
          ],
          measures: [],
        }}
      />,
    );
    const strip = screen.getByTestId("wp-drive");
    const links = within(strip).getAllByRole("link", { name: "Open it" });
    expect(links).toHaveLength(2);
    expect(links[0].getAttribute("href")).toBe("https://mc.example/ok");
    expect(links[0].getAttribute("target")).toBe("_blank");
    expect(links[1].getAttribute("href")).toBe("/object/Project/p5");
    expect(links[1].getAttribute("target")).toBeNull();
  });
});
