import { fireEvent, render, screen, within } from "@testing-library/react";
import { describe, expect, it, vi } from "vitest";
import type { EvidenceItem } from "@/lib/types";
import { DecisionOptions } from "./decision-options";
import { EvidenceList } from "./evidence-list";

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
    expect(within(rows[0]).getByTestId("evidence-no-link")).toHaveTextContent("another person's mailbox");
    expect(within(rows[0]).queryByTestId("evidence-open-external")).toBeNull();
    expect(within(rows[1]).getByTestId("evidence-open-external")).toHaveAttribute("href", "https://contoso.sharepoint.com/BOL.pdf");
    expect(within(rows[1]).queryByTestId("evidence-no-link")).toBeNull();
  });
});
