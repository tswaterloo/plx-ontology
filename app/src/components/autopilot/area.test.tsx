import { cleanup, render, screen, waitFor } from "@testing-library/react";
import userEvent from "@testing-library/user-event";
import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";
import { AutopilotView } from "@/components/autopilot/area";
import { mailtoOf, scoreOf, tomorrowMorning } from "@/components/autopilot/prepared";
import { optInScore } from "@/lib/autopilot";
import type { PreparedItem } from "@/lib/api";
import type { AutopilotArea } from "@/lib/types";

const nav = vi.hoisted(() => ({ params: "", replace: vi.fn() }));
vi.mock("next/navigation", () => ({ useSearchParams: () => new URLSearchParams(nav.params), useRouter: () => ({ push: vi.fn(), replace: nav.replace }) }));

const reply: PreparedItem = { item_id: "ap_1", sender: "Dana Buyer", channel: "mail", subject: "RE: PO 7", message: "Can you ship Friday?", kind: "reply", to: ["dana@customer.example"], cc: [], body: "Yes, Friday works.", edited: false, ask: "", facts: [], created_at: "2026-11-18T14:00:00Z" };

const area = (extra: Record<string, unknown> = {}) =>
  ({ owner: false, switches: { global_off: false, autopilot_off: false, master_switch: false, workflows_off: [] }, my_drafts: [], people: [], items: [], workflows: [], my_opt_ins: [], roles: [], known_workflows: [], ...extra }) as unknown as AutopilotArea;

function fetchMock(handlers: Partial<Record<string, (body: unknown) => unknown>>) {
  const calls: [string, unknown][] = [];
  vi.stubGlobal("fetch", vi.fn(async (url: string, init?: RequestInit) => {
    const path = new URL(url, "http://x").pathname;
    const body = init?.body ? JSON.parse(String(init.body)) : undefined;
    calls.push([path, body]);
    const h = handlers[path];
    return new Response(JSON.stringify(h ? h(body) : {}), { status: h ? 200 : 404, headers: { "content-type": "application/json" } });
  }));
  return calls;
}

describe("Autopilot Switches tab and prepared helpers", () => {
  beforeEach(() => {
    vi.unstubAllGlobals();
    nav.params = "";
    nav.replace.mockReset();
  });
  afterEach(cleanup);

  it("legacy audit and item links redirect to log and home", async () => {
    nav.params = "tab=audit";
    render(<AutopilotView area={area()} />);
    await waitFor(() => expect(nav.replace).toHaveBeenCalledWith("/assist?show=log"));
    cleanup();
    nav.params = "item=ap_2";
    render(<AutopilotView area={area()} />);
    await waitFor(() => expect(nav.replace).toHaveBeenCalledWith("/?item=ap_2"));
  });

  it("admins get an Everyone section: who switched what on and each workflow's score, flagged below the bar", async () => {
    fetchMock({ "/api/autopilot/drafts": () => ({ items: [] }) });
    render(
      <AutopilotView
        area={area({ owner: true, people: [{ id: "p1", name: "Ana", you: false, roles: [] }], drafts_switched_on: [{ person: "p1", choice: "mail_replies", label: "Replies to mail" }, { person: "p1", choice: "teams", label: "Replies in Teams", by_owner: true }], outcomes: { by_autopilot: { customer_question: { accepted: 1, edited: 1, rejected: 10 }, task_assigned: { accepted: 0, edited: 0, rejected: 0 } } } })}
      />,
    );
    await screen.findByRole("heading", { name: "Everyone" });
    expect(screen.getByText("Ana")).toBeTruthy();
    expect(screen.getByTestId("ap-who").textContent).toBe("AnaReplies to mail, Replies in Teams (set by the owner)");
    expect(screen.getByText(/1 accepted, 1 edited, 10 rejected/)).toBeTruthy();
    expect(screen.getByText(/keep it off: 2 of 12 kept/)).toBeTruthy();
    expect(screen.queryByText(/0 accepted, 0 edited/)).toBeNull();
  });

  it("the Everyone section counts what is waiting on each person, from the items the owner already sees", async () => {
    fetchMock({ "/api/autopilot/drafts": () => ({ items: [] }) });
    const it = (item_id: string, owner: string, state: string) => ({ item_id, owner, state, autopilot: "x", label: "x", title: "x", workflow: "x", system: "mail", roles: [], mine: false, happened: {}, prepared: {}, citations: [], due_at: "", created_at: "", today: true, live_kinds: [], live: false });
    render(
      <AutopilotView
        area={area({ owner: true, people: [{ id: "p1", name: "Ana", you: false, roles: [] }, { id: "p2", name: "Sam", you: false, roles: [] }],
          items: [it("a", "p1", "waiting"), it("b", "p2", "waiting"), it("c", "p2", "edited"), it("d", "p2", "accepted"), it("e", "p1", "snoozed")] })}
      />,
    );
    await screen.findByRole("heading", { name: "Everyone" });
    expect(screen.getByTestId("ap-waiting").textContent).toBe("Sam2 waitingAna1 waiting");
    expect(screen.queryByRole("heading", { name: "How each one is doing" })).toBeNull();
  });

  it("a choice the owner's Draft file turned on shows on, set by the owner", async () => {
    fetchMock({ "/api/autopilot/drafts": () => ({ items: [] }) });
    const drafts = [
      { choice: "customer_replies", label: "Replies to customers", on: true, by_owner: true },
      { choice: "teams_replies", label: "Replies in Teams", on: true, by_owner: false, since: "2026-11-18T19:00:00Z" },
      { choice: "collections", label: "Collections and invoices", on: false },
      { choice: "approvals", label: "Approvals", on: true, partly: true, by_owner: true },
    ];
    render(<AutopilotView area={area({ my_drafts: drafts, checked_at: "2026-11-18T23:14:34Z" })} />);
    const states = (await screen.findAllByTestId("draft-choice-state")).map((e) => e.textContent);
    expect(states[0]).toBe("On, set by the owner. Prepared for you; waits for your confirmation.");
    expect(states[1]).toMatch(/^On since .*\. Prepared for you; waits for your confirmation\.$/);
    expect(states[2]).toBe("Off. Nothing is prepared for you.");
    expect(states[3]).toBe("Partly on, set by the owner. Prepared for you; waits for your confirmation.");
    expect(screen.getByRole("switch", { name: "Approvals: on" })).toHaveAttribute("aria-checked", "true");
    expect(screen.getByRole("switch", { name: "Replies to customers: on" })).toHaveAttribute("aria-checked", "true");
    expect(screen.queryByTestId("prepared-empty")).toBeNull();
  });

  it("a switched-on choice picks confirm or auto, auto only once its replay score earned it", async () => {
    const score = { judged: 40, matched: 38, percent: 95, need_judged: 15, need_percent: 90, source: "fresh set A", measured_on: "2026-11-21", window: ["2026-11-06T15:00:00Z", "2026-11-19T20:00:00Z"] };
    const earned = { choice: "supplier_followups", label: "Supplier follow-ups", on: true, mode: "confirm", auto_ok: true, score };
    const all = area({ my_drafts: [earned, { choice: "teams_replies", label: "Replies in Teams", on: true, mode: "confirm", auto_ok: false }, { choice: "collections", label: "Collections and invoices", on: false, mode: "off" }] });
    const calls = fetchMock({ "/api/autopilot/drafts": () => ({ items: [] }), "/api/autopilot/mode": () => all });
    render(<AutopilotView area={all} />);
    const groups = await screen.findAllByTestId("draft-choice-mode");
    expect(groups).toHaveLength(2);
    const autos = screen.getAllByRole("radio", { name: /^Auto/ });
    expect(autos).toHaveLength(2);
    expect(autos[0].querySelector("[data-auto-locked]")).toBeNull();
    expect(autos[1].querySelector("[data-auto-locked]")).not.toBeNull();
    await userEvent.click(autos[1]);
    expect(calls.some(([p]) => p === "/api/autopilot/mode")).toBe(false);
    expect(screen.getByTestId("draft-choice-score").textContent).toMatch(/38 of 40/);
    expect(optInScore({ eligible: false, score: { ...score, judged: 30, matched: 12, percent: 40, scope: "team" } })).toMatch(/^Not eligible: team score 12\/30 \(40\.0%\)/);
    expect(screen.getByTestId("draft-choice-score").textContent).toMatch(/6 Nov 2026 to 19 Nov 2026 on 21 Nov 2026 \(fresh set A\)/);
    await userEvent.click(autos[0]);
    await waitFor(() => expect(calls.some(([p, b]) => p === "/api/autopilot/mode" && JSON.stringify(b) === JSON.stringify({ choice: "supplier_followups", mode: "auto" }))).toBe(true));
    await userEvent.click(screen.getByRole("switch", { name: "Collections and invoices: off" }));
    await waitFor(() => expect(calls.some(([p, b]) => p === "/api/autopilot/mode" && (b as { mode: string }).mode === "confirm")).toBe(true));
  });

  it("scoreOf flags a workflow only with ten settled and under a fifth kept", () => {
    expect(scoreOf({ accepted: 1, edited: 0, rejected: 9 }).off).toBe(true);
    expect(scoreOf({ accepted: 2, edited: 0, rejected: 8 }).off).toBe(false);
    expect(scoreOf({ accepted: 0, edited: 0, rejected: 9 }).off).toBe(false);
  });

  it("limits on Auto are set on the switch: senders, days, hours and a stricter bar; a bad bar is refused before sending", async () => {
    const score = { judged: 40, matched: 38, percent: 95, need_judged: 15, need_percent: 90 };
    const sw = { choice: "supplier_followups", label: "Supplier follow-ups", on: true, mode: "auto", auto_ok: true, score };
    const calls = fetchMock({ "/api/autopilot/conditions": () => area({ my_drafts: [{ ...sw, conditions: { senders: ["@acme.example"], days: [0, 4], start: "08:00", end: "17:00", min_percent: 95 } }] }) });
    render(<AutopilotView area={area({ my_drafts: [sw] })} />);
    expect(screen.getByTestId("auto-limits").textContent).toContain("no limits of your own");
    await userEvent.click(screen.getByRole("button", { name: "Change limits" }));
    await userEvent.type(screen.getByLabelText(/Only for these senders/), "@acme.example");
    await userEvent.click(screen.getByRole("checkbox", { name: "Mon" }));
    await userEvent.click(screen.getByRole("checkbox", { name: "Fri" }));
    await userEvent.type(screen.getByLabelText("Your bar"), "lots");
    await userEvent.click(screen.getByRole("button", { name: "Save limits" }));
    expect(await screen.findByText("The bar is a percentage, for example 95.")).toBeTruthy();
    expect(calls.filter(([p]) => p === "/api/autopilot/conditions")).toEqual([]);
    await userEvent.clear(screen.getByLabelText("Your bar"));
    await userEvent.type(screen.getByLabelText("Your bar"), "95");
    await userEvent.click(screen.getByRole("button", { name: "Save limits" }));
    await waitFor(() => expect(calls.filter(([p]) => p === "/api/autopilot/conditions")).toEqual([["/api/autopilot/conditions", { choice: "supplier_followups", senders: ["@acme.example"], days: [0, 4], start: null, end: null, min_percent: 95 }]]));
    expect(await screen.findByText(/Auto: only for @acme.example; Mon, Fri; 08:00 to 17:00 ET; only work that matched you 95% or more\./)).toBeTruthy();
  });

  it("tomorrowMorning is 8 AM on the next day", () => {
    const d = tomorrowMorning(new Date(2026, 10, 30, 22, 15));
    expect([d.getFullYear(), d.getMonth(), d.getDate(), d.getHours(), d.getMinutes()]).toEqual([2026, 11, 1, 8, 0]);
  });

  it("mailto carries cc, subject and body", () => {
    expect(mailtoOf({ ...reply, cc: ["a@x.co"] }, "Hi")).toBe("mailto:dana%40customer.example?cc=a%40x.co&subject=RE%3A%20PO%207&body=Hi");
  });
});
