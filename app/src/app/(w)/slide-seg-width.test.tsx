import { act, render } from "@testing-library/react";
import { useEffect, useState } from "react";
import { afterEach, expect, it, vi } from "vitest";
import { SlideSeg } from "./glass";

// The control's measured node changes after the first layout: before hydration it is the
// host (no track yet), after it the library's track (seen on Home: the track shown had no
// width set and fell back to narrow tabs). A stand-in track appears one render late.
vi.mock("@zakisheriff/liquid-glass", async (load) => {
  const lib = await load<Record<string, unknown>>();
  function GlassSegmented() {
    const [ready, setReady] = useState(false);
    useEffect(() => setReady(true), []);
    return ready ? <div className="lg-track" data-late="" /> : null;
  }
  return { ...lib, GlassSegmented };
});

// SlideSeg sizes its tabs from the width of its parent's parent. A first measure taken while
// the page was still laying out (a fast load) kept the tabs narrow for good, because only the
// direct parent was watched and its size never changed afterwards (Home, 12-14).
afterEach(() => vi.unstubAllGlobals());

it("re-measures its tabs when the box it measures settles at its full width", () => {
  const observers: { cb: ResizeObserverCallback; els: Element[] }[] = [];
  vi.stubGlobal("ResizeObserver", class {
    els: Element[] = [];
    constructor(public cb: ResizeObserverCallback) { observers.push(this); }
    observe(el: Element) { this.els.push(el); }
    unobserve() {}
    disconnect() {}
  });
  let width = 264;
  vi.spyOn(HTMLElement.prototype, "clientWidth", "get").mockImplementation(() => width);
  const { container } = render(
    <form><div><SlideSeg label="What to do" value="ask" onChange={() => {}} options={[["ask", "Ask"], ["assist", "Give Assist a job"]] as const} /></div></form>,
  );
  const itemWidth = () => [...container.querySelectorAll<HTMLElement>("*")].map((e) => e.style.getPropertyValue("--lg-item-w")).find(Boolean);
  expect(itemWidth()).toBe("128px");
  const holder = [...container.querySelectorAll<HTMLElement>("*")].find((e) => e.style.getPropertyValue("--lg-item-w"))!;
  // the box whose width is read: the measured element's grandparent
  const measured = holder.parentElement!.parentElement!;
  expect(observers.flatMap((o) => o.els)).toContain(measured);
  width = 1100;
  act(() => { for (const o of observers) o.cb([], o as unknown as ResizeObserver); });
  expect(itemWidth()).toBe("168px");
});

it("sets the width on the node the control shows, also after the control replaces it", () => {
  vi.spyOn(HTMLElement.prototype, "clientWidth", "get").mockImplementation(() => 1100);
  const { container } = render(
    <form><div><SlideSeg label="What to do" value="ask" onChange={() => {}} options={[["ask", "Ask"], ["assist", "Give Assist a job"]] as const} /></div></form>,
  );
  const shown = container.querySelector<HTMLElement>("[data-late]")!;
  expect(shown).not.toBeNull();
  expect(shown.style.getPropertyValue("--lg-item-w")).toBe("168px");
});
