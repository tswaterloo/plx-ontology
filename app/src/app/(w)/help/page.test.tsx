import { fireEvent, render, screen } from "@testing-library/react";
import { beforeEach, describe, expect, it, vi } from "vitest";
import { GUIDES } from "@/lib/onboarding";

const authMock = vi.hoisted(() => ({
  me: {
    principal: "employee:demo-ops-1",
    display_name: "Alex Rivera",
    owner: false,
    roles: ["Warehouse"],
  } as { principal: string; display_name: string; owner: boolean; roles: string[] },
  searchRole: null as string | null,
  replace: vi.fn(),
}));

vi.mock("@/components/auth", () => ({
  useAuth: () => ({
    state: { status: "signed-in", me: authMock.me },
  }),
}));

vi.mock("next/navigation", () => ({
  useRouter: () => ({ replace: authMock.replace, push: vi.fn() }),
  useSearchParams: () => new URLSearchParams(authMock.searchRole ? `role=${authMock.searchRole}` : ""),
}));

vi.mock("@/components/ui/toolbar", () => ({
  Toolbar: ({ title }: { title: string }) => <h1>{title}</h1>,
}));

vi.mock("@/components/ui/page-intro", () => ({
  PageIntro: () => null,
}));

import HelpPage from "./page";

describe("/help page role auto-select and Assist copy", () => {
  beforeEach(() => {
    window.localStorage.clear();
    authMock.replace.mockClear();
    authMock.searchRole = null;
    authMock.me = {
      principal: "employee:demo-ops-1",
      display_name: "Alex Rivera",
      owner: false,
      roles: ["Warehouse"],
    };
  });

  it("auto-selects the viewer's known role on initial load when ?role= is absent", () => {
    render(<HelpPage />);
    expect(screen.getByTestId("help-role-production_planning")).toHaveAttribute("aria-checked", "true");
    expect(screen.getByTestId("role-guide")).toBeInTheDocument();
    expect(screen.queryByTestId("help-pick")).toBeNull();
  });

  it("auto-selects owner for an owner with no explicit department role", () => {
    authMock.me = {
      principal: "employee:demo-owner-1",
      display_name: "Jordan Patel",
      owner: true,
      roles: [],
    };
    render(<HelpPage />);
    expect(screen.getByTestId("help-role-owner")).toHaveAttribute("aria-checked", "true");
  });

  it("renders zero stale Autopilot strings across all 8 role pills", () => {
    render(<HelpPage />);
    for (const g of GUIDES) {
      fireEvent.click(screen.getByTestId(`help-role-${g.role}`));
      expect(screen.getByTestId(`help-role-${g.role}`)).toHaveAttribute("aria-checked", "true");
      expect(document.body.textContent ?? "", `role=${g.role}`).not.toMatch(/autopilot/i);
    }
    expect(screen.getByTestId("onboarding-checklist").textContent).toContain("in Assist");
  });
});
