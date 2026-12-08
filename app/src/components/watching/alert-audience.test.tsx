import { fireEvent, render, screen, waitFor, within } from "@testing-library/react";
import { beforeEach, describe, expect, it, vi } from "vitest";

vi.mock("@/lib/api", () => ({ getAlertAudience: vi.fn(), setAlertAudience: vi.fn() }));

import { getAlertAudience, setAlertAudience } from "@/lib/api";
import type { AlertAudience } from "@/lib/types";
import { AlertAudienceSection } from "./alert-audience";

const audience = (over: Partial<AlertAudience["types"][number]> = {}): AlertAudience => ({
  basis: "employee",
  suggestions_read: true,
  types: [
    { event_type: "po_late", label: "Late purchase order", choice: null, suggested: "Suggested from your work: you chase supplier dates (38 POs).", routed: true, ...over },
    { event_type: "lot_on_hold", label: "Batch on quality hold", choice: null, suggested: null, routed: false },
  ],
});

describe("Which alerts are yours (people, not boxes)", () => {
  beforeEach(() => {
    vi.mocked(getAlertAudience).mockReset();
    vi.mocked(setAlertAudience).mockReset();
  });

  it("shows why a type was suggested and remembers the person's word for one type", async () => {
    vi.mocked(getAlertAudience).mockResolvedValue(audience());
    vi.mocked(setAlertAudience).mockResolvedValue(audience({ choice: "not_mine", routed: false }));
    render(<AlertAudienceSection />);
    const row = await screen.findByTestId("audience-po_late");
    expect(row).toHaveTextContent("you chase supplier dates (38 POs)");
    expect(screen.getByTestId("alert-audience")).toHaveTextContent("1 of 2 alert types reach you.");
    fireEvent.click(within(row).getByRole("button", { name: "Not mine" }));
    await waitFor(() => expect(setAlertAudience).toHaveBeenCalledWith("po_late", "not_mine"));
    await waitFor(() => expect(screen.getByTestId("audience-po_late")).toHaveTextContent("You said it is not yours."));
  });

  it("never offers the choice while viewing as someone, and says when suggestions could not be read", async () => {
    vi.mocked(getAlertAudience).mockResolvedValue({ ...audience(), suggestions_read: false });
    render(<AlertAudienceSection readOnly />);
    const row = await screen.findByTestId("audience-po_late");
    expect(within(row).queryByRole("button")).toBeNull();
    expect(screen.getByTestId("alert-audience")).toHaveTextContent("could not be read just now");
  });
});
