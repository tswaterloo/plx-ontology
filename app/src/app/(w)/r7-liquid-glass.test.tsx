import { readFileSync } from "node:fs";
import { join } from "node:path";
import { cleanup, fireEvent, render, screen } from "@testing-library/react";
import { useRef, useState } from "react";
import { afterEach, describe, expect, it, vi } from "vitest";
import { ThemeProvider, ThemeToggle } from "@/components/theme";
import { cleanLeadingHandle, formatPersonName } from "@/lib/format";
import { LiquidGlidePill, PageBar, SlideSeg, useGlass } from "./glass";

afterEach(() => {
  cleanup();
  document.documentElement.classList.remove("dark");
});

function mockBox(el: HTMLElement, rect: Partial<DOMRect>) {
  const full = {
    x: rect.left ?? 0,
    y: rect.top ?? 0,
    left: rect.left ?? 0,
    top: rect.top ?? 0,
    right: (rect.left ?? 0) + (rect.width ?? 100),
    bottom: (rect.top ?? 0) + (rect.height ?? 36),
    width: rect.width ?? 100,
    height: rect.height ?? 36,
    toJSON: () => ({}),
  } as DOMRect;
  vi.spyOn(el, "getBoundingClientRect").mockReturnValue(full);
}

describe("R7 light-only lock, Apple Liquid Glass optics, fluid glide pills, and clean person handles", () => {
  it("locks light mode permanently and hides ThemeToggle", () => {
    document.documentElement.classList.add("dark");
    window.localStorage.setItem("theme", "dark");

    const { container } = render(
      <ThemeProvider>
        <div data-testid="inside">Light Workspace</div>
        <ThemeToggle />
      </ThemeProvider>,
    );

    expect(screen.getByTestId("inside")).toBeInTheDocument();
    expect(document.documentElement.classList.contains("dark")).toBe(false);
    expect(document.documentElement.style.colorScheme).toBe("light");
    expect(container.querySelector('[role="radiogroup"]')).toBeNull();

    const wCss = readFileSync(join(process.cwd(), "src/app/(w)/w.css"), "utf8");
    expect(wCss).not.toMatch(/:root\.dark/);
    expect(wCss).toContain("--w-lg-sat: 2.0");
    expect(wCss).toContain(".lg-glide-sidebar");
    expect(wCss).toContain(".lg-glide-row");
    expect(wCss).toContain("align-self: start");
  });

  it("attaches live pointer-tracking specular sheen coordinates via useGlass on all browsers", () => {
    const origRaf = window.requestAnimationFrame;
    window.requestAnimationFrame = ((cb: FrameRequestCallback) => {
      cb(16);
      return 1;
    }) as typeof window.requestAnimationFrame;
    try {
      function DemoGlass() {
        const ref = useGlass<HTMLDivElement>();
        return <div ref={ref} data-testid="glass-pane" className="glass" />;
      }
      render(<DemoGlass />);
      const pane = screen.getByTestId("glass-pane");
      mockBox(pane, { left: 10, top: 20, width: 240, height: 400 });

      expect(pane.getAttribute("data-lg-surface")).toBe("1");
      fireEvent.pointerMove(pane, { clientX: 90, clientY: 140 });
      expect(pane.getAttribute("data-lg-hover")).toBe("1");
      expect(pane.style.getPropertyValue("--lg-x")).toBe("80.0px");
      expect(pane.style.getPropertyValue("--lg-y")).toBe("120.0px");

      fireEvent.pointerLeave(pane);
      expect(pane.getAttribute("data-lg-hover")).toBeNull();
    } finally {
      window.requestAnimationFrame = origRaf;
    }
  });

  it("glides LiquidGlidePill across sidebar items on pointermove and settles back on pointerleave", () => {
    function DemoSidebar() {
      const scrollRef = useRef<HTMLDivElement | null>(null);
      return (
        <div ref={scrollRef} data-testid="side-scroll" data-lg-glide-host="">
          <LiquidGlidePill
            containerRef={scrollRef}
            itemSelector=".nav-a"
            activeSelector='.nav-a[aria-current="page"]'
            axis="vertical"
            variant="sidebar"
            activeKey="home"
          />
          <a href="/" aria-current="page" className="nav-a" data-testid="nav-home">Home</a>
          <a href="/ask" className="nav-a" data-testid="nav-ask">Ask</a>
        </div>
      );
    }

    const { container } = render(<DemoSidebar />);
    const scroll = screen.getByTestId("side-scroll");
    const home = screen.getByTestId("nav-home");
    const ask = screen.getByTestId("nav-ask");
    mockBox(scroll, { left: 0, top: 0, width: 212, height: 400 });
    mockBox(home, { left: 0, top: 8, width: 212, height: 36 });
    mockBox(ask, { left: 0, top: 46, width: 212, height: 36 });

    const pill = container.querySelector<HTMLSpanElement>("[data-lg-glide-pill]")!;
    expect(pill).toBeTruthy();
    expect(pill.getAttribute("data-lg-variant")).toBe("sidebar");

    fireEvent.pointerMove(ask, { clientX: 60, clientY: 60 });
    expect(pill.getAttribute("data-lg-gliding")).toBe("1");

    fireEvent.pointerLeave(scroll);
    expect(pill.getAttribute("data-lg-gliding")).toBeNull();
  });

  it("renders a real Glisse SegmentedControl in SlideSeg (no double ghost pill) and Glisse Glass in PageBar", () => {
    function DemoControls() {
      const [v, setV] = useState<"a" | "b">("a");
      return (
        <>
          <PageBar title="Home">
            <button type="button">Customize</button>
          </PageBar>
          <SlideSeg label="Mode" value={v} onChange={setV} options={[["a", "Ask"], ["b", "Assist"]] as const} />
        </>
      );
    }
    const { container } = render(<DemoControls />);
    expect(container.querySelector(".page-bar-tools")).toBeTruthy();
    expect(container.querySelector(".lg-segmented")).toBeTruthy();
    expect(container.querySelector('.slide-seg [data-lg-variant="seg-hover"]')).toBeNull();

    fireEvent.click(screen.getByRole("radio", { name: "Assist" }));
    expect(screen.getByRole("radio", { name: "Assist" })).toHaveAttribute("aria-checked", "true");
  });

  it("formats raw username handles into clean display names without breaking organizations or prose", () => {
    expect(formatPersonName("taylorvalton")).toBe("Taylor Valton");
    expect(formatPersonName("taylorvalton@plx.com")).toBe("Taylor Valton");
    expect(formatPersonName("taylor.valton@plx.com")).toBe("Taylor Valton");
    expect(formatPersonName("taylor_valton")).toBe("Taylor Valton");
    expect(formatPersonName("taylorValton")).toBe("Taylor Valton");
    expect(formatPersonName("Taylor Valton <taylorvalton@plx.com>")).toBe("Taylor Valton");
    expect(formatPersonName("YMCA of Oakville")).toBe("YMCA of Oakville");
    expect(formatPersonName("FURGENICS")).toBe("FURGENICS");

    expect(cleanLeadingHandle("taylorvalton: Build the Workbench Teams notification endpoint")).toBe(
      "Taylor Valton: Build the Workbench Teams notification endpoint",
    );
    expect(cleanLeadingHandle("taylorvalton: Build the Workbench Teams notification endpoint", "taylorvalton")).toBe(
      "Build the Workbench Teams notification endpoint",
    );
    expect(cleanLeadingHandle("note: follow up tomorrow")).toBe("note: follow up tomorrow");
  });
});
