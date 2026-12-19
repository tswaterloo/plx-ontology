import { describe, expect, it } from "vitest";
import { askedFigureWords, keptFigureWords } from "./kept-figure";

describe("a kept figure on Home says what it is", () => {
  it("names its fixed dates, when it was read and that it keeps no trend", () => {
    expect(keptFigureWords("2026-11-01 to 2026-11-30", "As of Dec 9, 12:14 PM")).toBe("Fixed to 2026-11-01 – 2026-11-30, read Dec 9, 12:14 PM; kept from your answer, no trend");
    expect(keptFigureWords(null, "As of 9:08 AM")).toBe("Kept from your answer, read 9:08 AM; no trend kept");
    expect(keptFigureWords(undefined, null)).toBe("Kept from your answer; no trend kept");
  });
});

// 12-16 (Home live): a card from the person's own question had only "As of Dec 9, 12:14 PM";
// 12-18 walk: "From your answer of Dec 9, 12:14 PM; ask again to update" read as broken
describe("a card from the person's own question says its period and when it was answered", () => {
  const now = new Date("2026-12-19T02:30:00Z");
  it("names the period its model gave and the day of the answer, never 'ask again'", () => {
    expect(askedFigureWords("2026-12-09T17:14:32Z", "November 2026", now)).toBe("November 2026 · answered Dec 9");
    expect(askedFigureWords("2026-12-09T17:14:32Z", null, now)).toBe("Answered Dec 9");
    expect(askedFigureWords("2025-11-02T17:14:32Z", "", now)).toBe("Answered Nov 2, 2025");
    expect(askedFigureWords(null, "November 2026", now)).toBe("November 2026");
    expect(askedFigureWords("not a time", null, now)).toBe("From your answer");
    for (const said of [askedFigureWords("2026-12-09T17:14:32Z", "November 2026", now), askedFigureWords(null, null, now)]) {
      expect(said).not.toMatch(/ask again/i);
    }
  });
});
