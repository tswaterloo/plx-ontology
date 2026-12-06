import { readFileSync } from "node:fs";
import { join } from "node:path";
import { cleanup, fireEvent, render, screen } from "@testing-library/react";
import { renderToStaticMarkup } from "react-dom/server";
import { useRef, useState } from "react";
import { afterEach, describe, expect, it, vi } from "vitest";
import { ThemeProvider, ThemeToggle } from "@/components/theme";
import { cleanLeadingHandle, formatPersonName } from "@/lib/format";
import { GLASS_PRESETS, Glass, LiquidGlidePill, PageBar, SegmentedControl, SlideSeg, Switch, glassOptsToShape, useGlass } from "./glass";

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
    expect(wCss).toContain("--w-lg-sat: 1;");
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
    expect(pill.classList.contains("lg-glass")).toBe(true);
    expect(pill.hasAttribute("data-liquid-glass")).toBe(true);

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

  it("wires real @zakisheriff/liquid-glass refraction on large >80,000px² sidebars with zero CSP style injection", () => {
    const initialStyleCount = document.head.querySelectorAll("style").length;

    function DemoSidebarGlass() {
      const ref = useGlass<HTMLElement>(GLASS_PRESETS.sidebar);
      const [on, setOn] = useState(false);
      return (
        <>
          <aside ref={ref} data-testid="large-sidebar" className="side" />
          <Glass data-testid="glass-card" interactive className="rounded-[16px]">
            <span>Card</span>
          </Glass>
          <Switch checked={on} onCheckedChange={setOn} aria-label="Auto mode" />
        </>
      );
    }

    render(<DemoSidebarGlass />);
    const sidebar = screen.getByTestId("large-sidebar");
    // 236 × 900 = 212,400 px² (well above legacy glisse 80,000 px² VAST cutoff)
    mockBox(sidebar, { left: 10, top: 10, width: 236, height: 900 });
    expect(sidebar.getAttribute("data-lg-surface")).toBe("1");
    expect(sidebar.hasAttribute("data-liquid-glass")).toBe(true);

    const shape = glassOptsToShape(GLASS_PRESETS.sidebar);
    expect(shape.kind).toBe("surface");
    expect(shape.bezel).toBe(28);
    expect(shape.ior).toBe(1.56);
    expect(shape.dispersion).toBe(0.18);

    const card = screen.getByTestId("glass-card");
    expect(card.classList.contains("lg-glass")).toBe(true);
    expect(card.hasAttribute("data-liquid-glass")).toBe(true);

    const sw = screen.getByRole("switch", { name: "Auto mode" });
    expect(sw).toHaveAttribute("aria-checked", "false");
    fireEvent.click(sw);
    expect(sw).toHaveAttribute("aria-checked", "true");

    // Zero runtime nonceless <style> tags injected into <head>
    expect(document.head.querySelectorAll("style").length).toBe(initialStyleCount);

    const layoutSrc = readFileSync(join(process.cwd(), "src/app/layout.tsx"), "utf8");
    expect(layoutSrc).toContain('@zakisheriff/liquid-glass/styles.css');
    expect(layoutSrc).not.toContain('import "glisse/styles.css"');
    // P2-1: no inline style attribute on <html> in SSR HTML (violates strict nonce-only style-src CSP)
    expect(layoutSrc).not.toMatch(/<html[^>]*style=/);

    // P2-1: SegmentedControl SSR markup emits zero inline style="..." attributes (no CSP console error)
    const ssrHtml = renderToStaticMarkup(
      <SegmentedControl
        aria-label="Mode"
        value="ask"
        items={[
          { value: "ask", label: "Ask" },
          { value: "job", label: "Give Assist a job" },
        ]}
      />,
    );
    expect(ssrHtml).not.toMatch(/\bstyle=/i);

    const wLayoutSrc = readFileSync(join(process.cwd(), "src/app/(w)/layout.tsx"), "utf8");
    expect(wLayoutSrc).not.toContain("CompanionBot");

    const shellSrc = readFileSync(join(process.cwd(), "src/app/(w)/shell.tsx"), "utf8");
    expect(shellSrc).toContain("side lg-glass");
  });

  it("uses clear non-milky Apple Liquid Glass tokens, refractive sidebar CSS, and GPU shimmer utilities", () => {
    const wCss = readFileSync(join(process.cwd(), "src/app/(w)/w.css"), "utf8");
    // theme v2 (12-05): flat solid surfaces, no blur and no tint on content
    expect(wCss).toContain("--w-lg-blur: 0px;");
    expect(wCss).toContain("--w-lg-blur-clear: 0px;");
    expect(wCss).toContain("--w-side-glass: #f3f4f6;");
    expect(wCss).toContain("--w-glass: #ffffff;");
    expect(wCss).toContain("--w-page: #ffffff;");
    expect(wCss).toContain("--w-gutter: #f3f4f6;");
    expect(wCss).toContain("--w-ink-3: #4b5563;");
    // 12-06 (owner, option A): every page sits on the warm page colour, defined once for all page
    // content; v2's darker ink stays the base, and nothing above that one block brings beige back
    const warmAt = wCss.indexOf("/* Every page sits on the warm page colour");
    expect(warmAt).toBeGreaterThan(0);
    expect(wCss.slice(0, warmAt)).not.toMatch(/#f8f7f4|#f5f3ee|#eceae4|#526275/i);
    const warm = wCss.slice(warmAt, wCss.indexOf("}", warmAt));
    expect(warm).toContain('[data-dir="w"] #wmain, :root[data-shell] .w-app::before, [data-dir="w"] .side {');
    // the sidebar is exactly as before v2 (owner 12-06): its pre-v2 tokens are scoped to it, and its panel is white
    expect(wCss).toContain('.home-keep, [data-dir="w"] .side {');
    expect(wCss).not.toMatch(/\.side[^{}]*\{[^}]*background: var\(--w-side\)/);
    expect(warm).toContain("--w-page: #f8f7f4;");
    // surfaces only: no ink, accent, glass or blur token and no gradient in the warm block
    const decls = warm.slice(warm.indexOf("{")).split(";").map((d) => d.trim()).filter((d) => d.startsWith("--"));
    expect(decls.length).toBeGreaterThan(20);
    for (const d of decls) expect(d).not.toMatch(/^--(w-ink|fg|foreground|accent|w-accent|w-lg|w-glass|w-wash|wash)|gradient|blur/);
    expect(wCss.match(/--w-page: #f8f7f4;/g)).toHaveLength(1);
    expect(wCss).not.toMatch(/\.w-app \{ background:[^}]*gradient/);
    expect(wCss).toContain("var(--lg-filter, )");
    expect(wCss).toContain("var(--lg-rim, none)");

    const globalsCss = readFileSync(join(process.cwd(), "src/app/globals.css"), "utf8");
    expect(globalsCss).toContain("plx-skeleton-shimmer");
    expect(globalsCss).toContain(".plx-shimmer-text");
    expect(globalsCss).toContain(".plx-thinking-wave");
  });
});
