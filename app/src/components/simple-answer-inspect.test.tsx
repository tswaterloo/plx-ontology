import { render, screen } from "@testing-library/react";
import { describe, expect, it, vi } from "vitest";

const auth = { me: null as null | { ops_reader?: boolean } };
vi.mock("@/components/auth", async (orig) => ({
  ...(await orig<typeof import("@/components/auth")>()),
  useAuth: () => ({ state: auth.me ? { status: "signed-in", me: auth.me } : { status: "signed-out" }, refresh: async () => {} }),
}));
import { InspectLine } from "./simple-answer";

const inspect = {
  status: "agrees" as const,
  plain: "Checked: Revenue invoiced matches a second count from sales invoices; 1,323 rows counted; CAD and USD kept apart.",
  detail: ["Revenue invoiced: measure vs sales_invoices: CAD 821,661.03 = 821,661.03"],
  seconds: 0.4,
};

describe("the answer's Checked line", () => {
  it("shows the plain line to every reader and the figures only to an Advanced reader", () => {
    auth.me = { ops_reader: false };
    const { unmount } = render(<InspectLine inspect={inspect} />);
    expect(screen.getByTestId("simple-inspect")).toHaveTextContent(inspect.plain);
    expect(screen.queryByTestId("simple-inspect-detail")).toBeNull();
    unmount();
    auth.me = { ops_reader: true };
    render(<InspectLine inspect={inspect} />);
    expect(screen.getByTestId("simple-inspect-detail")).toHaveTextContent("821,661.03 = 821,661.03");
  });

  it("marks a check that found a problem", () => {
    auth.me = null;
    render(<InspectLine inspect={{ ...inspect, status: "disagrees", plain: "Check found a problem: the answer adds CAD and USD into 1,312,625.98." }} />);
    expect(screen.getByTestId("simple-inspect").querySelector("p")?.className).toContain("text-risk");
  });
});
