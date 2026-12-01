import { afterEach, describe, expect, it, vi } from "vitest";
import { lensMap, rimMap } from "./glass";

// A panel narrower than twice the rim band (the sidebar folded to its 60 px rail) has no flat
// middle to skip. The skip then set x back by one on every pass and the loop never ended: the
// page froze on load for anyone whose sidebar was folded (11-28 to 11-29).
describe("glass maps on a panel narrower than its rim", () => {
  afterEach(() => vi.restoreAllMocks());

  function fakeCanvas() {
    const put = vi.fn();
    vi.spyOn(HTMLCanvasElement.prototype, "getContext").mockImplementation(function (this: HTMLCanvasElement) {
      const w = this.width, h = this.height;
      return {
        createImageData: () => ({ data: new Uint8ClampedArray(w * h * 4), width: w, height: h }),
        putImageData: put,
      } as unknown as CanvasRenderingContext2D;
    } as never);
    vi.spyOn(HTMLCanvasElement.prototype, "toDataURL").mockReturnValue("data:image/png;base64,AA==");
    return put;
  }

  it("ends for the folded sidebar's size, and for a wide panel", () => {
    const put = fakeCanvas();
    for (const [w, h] of [[60, 800], [44, 44], [45, 300], [236, 800]] as const) {
      expect(lensMap(w, h, 16, 22 + w / 1000)).toContain("data:image/png");
      expect(rimMap(w, h, 16, 22 + w / 1000)).toContain("data:image/png");
    }
    expect(put).toHaveBeenCalledTimes(8);
  });
});
