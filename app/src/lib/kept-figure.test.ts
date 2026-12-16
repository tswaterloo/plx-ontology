import { describe, expect, it } from "vitest";
import { askedFigureWords, keptFigureWords } from "./kept-figure";

describe("a kept figure on Home says what it is", () => {
  it("names its fixed dates, when it was read and that it keeps no trend", () => {
    expect(keptFigureWords("2026-11-01 to 2026-11-30", "As of Dec 9, 12:14 PM")).toBe("Fixed to 2026-11-01 – 2026-11-30, read Dec 9, 12:14 PM; kept from your answer, no trend");
    expect(keptFigureWords(null, "As of 9:08 AM")).toBe("Kept from your answer, read 9:08 AM; no trend kept");
    expect(keptFigureWords(undefined, null)).toBe("Kept from your answer; no trend kept");
  });
});

// 12-16 (Home live): a card from the person's own question had only "As of Dec 9, 12:14 PM"
describe("a card from the person's own question says it is as of their answer", () => {
  it("names the answer's time and how to update it", () => {
    expect(askedFigureWords("As of Dec 9, 12:14 PM")).toBe("From your answer of Dec 9, 12:14 PM; ask again to update");
    expect(askedFigureWords(null)).toBe("From your answer; ask again to update");
  });
});
