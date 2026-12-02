import { render, screen } from "@testing-library/react";
import { describe, expect, it } from "vitest";
import { CurrencyAuditStrip } from "./currency-audit-strip";

describe("CurrencyAuditStrip", () => {
  it("renders USD, CAD, and Functional CAD with FX rate in exact display order", () => {
    render(
      <CurrencyAuditStrip
        label="2026 YTD"
        bucket={{
          period: "ytd",
          usd_amount: 100000,
          cad_amount: 150000,
          functional_cad: 275000,
          exchange_rate_applied: 1.25,
          rate_source: "sage_invoice_exchange_rate",
          missing_rate_count: 0,
          missing_rate_usd: 0,
        }}
      />,
    );

    const strip = screen.getByTestId("currency-audit-strip");
    expect(strip.className).toContain("bg-surface");
    expect(screen.getByTestId("currency-audit-label")).toHaveTextContent("2026 YTD");

    const usd = screen.getByTestId("currency-audit-usd");
    const cad = screen.getByTestId("currency-audit-cad");
    const functional = screen.getByTestId("currency-audit-functional");

    expect(usd).toHaveTextContent("USD");
    expect(usd).toHaveTextContent("$100,000.00");
    expect(cad).toHaveTextContent("CAD");
    expect(cad).toHaveTextContent("$150,000.00");
    expect(functional).toHaveTextContent("Functional CAD");
    expect(functional).toHaveTextContent("$275,000.00");
    expect(screen.getByTestId("currency-audit-fx")).toHaveTextContent("FX 1.2500");
    expect(screen.getByTestId("currency-audit-fx")).toHaveTextContent("Sage invoice rate");

    // Verify strict DOM order: USD before CAD before Functional CAD
    expect(usd.compareDocumentPosition(cad) & Node.DOCUMENT_POSITION_FOLLOWING).toBeTruthy();
    expect(cad.compareDocumentPosition(functional) & Node.DOCUMENT_POSITION_FOLLOWING).toBeTruthy();
    expect(screen.queryByTestId("currency-audit-notes")).toBeNull();
  });

  it("reports missing FX rate lines honestly without inventing an exchange rate", () => {
    render(
      <CurrencyAuditStrip
        compact
        bucket={{
          period: "2026-03",
          usd_amount: 500,
          cad_amount: 250,
          functional_cad: 250,
          exchange_rate_applied: null,
          rate_source: "missing",
          missing_rate_count: 2,
          missing_rate_usd: 500,
        }}
      />,
    );

    expect(screen.getByTestId("currency-audit-fx")).toHaveTextContent("FX rate unavailable");
    expect(screen.getByTestId("currency-audit-missing-fx")).toHaveTextContent(
      "2 USD lines ($500.00 USD) left out of Functional CAD (no invoice FX rate)",
    );
  });
});
