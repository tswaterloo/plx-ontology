import { fireEvent, render, screen, within } from "@testing-library/react";
import { describe, expect, it, vi } from "vitest";
import type { EvidenceItem } from "@/lib/types";
import { DecisionOptions } from "./decision-options";
import { EvidenceList } from "./evidence-list";
import { parseStructuredOptions } from "./answer-parts";

describe("DecisionOptions", () => {
  const options = [
    { label: "Yes, picked up Nov 21", reply: "Hi Lisa, PO 8738 was picked up on Nov 21.", why: "The BOL for PO 8738 is dated Nov 21", risk: "None if the BOL is final", recommended: true },
    { label: "Not yet", reply: "", why: null, risk: "Lisa plans for an arrival that is not coming" },
  ];

  it("letters each choice and says why, what it does and its risk; Other carries your own words", () => {
    const onChoose = vi.fn();
    const onOther = vi.fn();
    render(<DecisionOptions question="When was PO 8738 picked up?" options={options} onChoose={onChoose} onOther={onOther} />);
    const rows = screen.getAllByTestId("decision-option");
    expect(rows).toHaveLength(2);
    expect(rows[0]).toHaveTextContent("A");
    expect(rows[0]).toHaveTextContent("Why: The BOL for PO 8738 is dated Nov 21");
    expect(rows[0]).toHaveTextContent("puts this reply in the draft");
    expect(rows[0]).toHaveTextContent("Risk: None if the BOL is final");
    expect(within(rows[0]).getByTestId("decision-recommended")).toBeInTheDocument();
    // a choice with no reply written yet is drafted from, for you to confirm
    expect(rows[1]).toHaveTextContent("drafts the reply from this choice for you to confirm");
    expect(within(rows[1]).queryByTestId("decision-recommended")).toBeNull();
    fireEvent.click(within(rows[1]).getByRole("button", { name: "Choose B" }));
    expect(onChoose).toHaveBeenCalledWith(options[1]);
    fireEvent.change(screen.getByPlaceholderText(/Other/), { target: { value: "Picked up Nov 24, BOL to follow" } });
    fireEvent.click(screen.getByRole("button", { name: "Use this" }));
    expect(onOther).toHaveBeenCalledWith("Picked up Nov 24, BOL to follow");
  });

  it("is read-only while viewing as someone else", () => {
    render(<DecisionOptions options={options} onChoose={vi.fn()} onOther={vi.fn()} readOnly />);
    for (const b of screen.getAllByTestId("decision-choose")) expect(b).toBeDisabled();
  });
});

describe("EvidenceList: why and the reason a link is missing", () => {
  it("shows why each source is evidence and, without a link, why there is none", () => {
    const items: EvidenceItem[] = [
      { handle: "graph-mail://vince/m@1", system: "Email", kind: "Email", title: "Re: DHS PO 8738", opened: true,
        excerpt: "Can you advise what date the shipments were picked up", why: "The message this card is about",
        external_url: null, no_link: "This copy is in another person's mailbox and you have no copy of it, so Outlook cannot open it for you; it opens here.",
        open_url: "/source?handle=graph-mail%3A%2F%2Fvince%2Fm%401" },
      { handle: "sharepoint://d/bol@1", system: "File", kind: "SharePoint file", title: "Petra PO 8738 LOG.pdf", opened: true,
        excerpt: "Pickup date: Nov 21", why: "Shares with this card: 8738, Nov, 21",
        external_url: "https://contoso.sharepoint.com/BOL.pdf", external_label: "Open in SharePoint", no_link: null },
    ];
    render(<EvidenceList items={items} />);
    const rows = screen.getAllByTestId("evidence-item");
    expect(within(rows[0]).getByTestId("evidence-why")).toHaveTextContent("The message this card is about");
    // a captured copy says whose mailbox it is on its own Open copy action (no badge, no legend line: 12-05 owner)
    expect(within(rows[0]).getByTestId("evidence-open-copy")).toHaveAttribute("title", expect.stringContaining("another person's mailbox"));
    expect(within(rows[0]).queryByTestId("evidence-copy-badge")).toBeNull();
    expect(screen.queryByTestId("evidence-copy-legend")).toBeNull();
    expect(within(rows[0]).queryByTestId("evidence-open-external")).toBeNull();
    expect(within(rows[1]).getByTestId("evidence-open-external")).toHaveAttribute("href", "https://contoso.sharepoint.com/BOL.pdf");
    expect(within(rows[1]).queryByTestId("evidence-no-link")).toBeNull();
  });
});

describe("parseStructuredOptions hardening (Wave 17A)", () => {
  it("preserves non-bullet bodyLines when an option title also splits on an em-dash into summary", () => {
    const md = [
      "### Option A: Expedite air freight — keeps the Dec 10 production fill line on schedule.",
      "Carrier confirmed morning cutoff at 11:00 AM EST.",
      "Warehouse team is ready to receive same day.",
      "",
      "### Option B: Standard ocean freight — saves $1,200 in expedite surcharges.",
      "Arrival shifts to Dec 19.",
    ].join("\n");

    const parsed = parseStructuredOptions(md);
    expect(parsed).not.toBeNull();
    expect(parsed?.options).toHaveLength(2);
    expect(parsed?.options[0].title).toBe("Expedite air freight");
    expect(parsed?.options[0].summary).toContain("keeps the Dec 10 production fill line on schedule.");
    expect(parsed?.options[0].summary).toContain("Carrier confirmed morning cutoff at 11:00 AM EST.");
    expect(parsed?.options[0].summary).toContain("Warehouse team is ready to receive same day.");
    expect(parsed?.options[1].summary).toContain("saves $1,200 in expedite surcharges.");
    expect(parsed?.options[1].summary).toContain("Arrival shifts to Dec 19.");
  });

  it("rejects plain prose mentioning Option A/B and rejects Option A/B separated by an unrelated heading", () => {
    const plainProse = [
      "Option A was rejected by Finance last week because of lead time.",
      "",
      "Option B is currently awaiting confirmation from the supplier.",
    ].join("\n");
    expect(parseStructuredOptions(plainProse)).toBeNull();

    const splitByHeading = [
      "### Option A: Expedite air freight",
      "- Why: Fast delivery.",
      "",
      "## Unrelated Inventory Summary",
      "Stock levels are stable across Toronto.",
      "",
      "### Option B: Standard ocean",
      "- Why: Lower freight cost.",
    ].join("\n");
    expect(parseStructuredOptions(splitByHeading)).toBeNull();
  });

  it("stops optionsEnd before trailing closing prose after a blank line so it lands in after", () => {
    const md = [
      "Two choices for PO 100432:",
      "",
      "### Option A: Expedite air freight (Recommended)",
      "- Why: Keeps the Dec 10 fill line on schedule.",
      "",
      "### Option B: Wait for standard ocean ETA",
      "- Why: Preserves freight budget.",
      "- Cons: Pushes production back 9 days.",
      "",
      "Let me know if you want me to email the freight forwarder or check alternate stock.",
    ].join("\n");

    const parsed = parseStructuredOptions(md);
    expect(parsed).not.toBeNull();
    expect(parsed?.options).toHaveLength(2);
    expect(parsed?.options[1].summary).not.toContain("email the freight forwarder");
    expect(parsed?.after).toBe("Let me know if you want me to email the freight forwarder or check alternate stock.");
  });
});
