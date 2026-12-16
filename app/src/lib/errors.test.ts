import { describe, expect, it } from "vitest";
import { ApiError, apiErrorFrom, GENERIC_ERROR, incidentOf, plainError, statementError, userMessage } from "./errors";
import { say } from "@/app/_core/run";
import { splitTables } from "./markdown";

describe("plainError", () => {
  it("maps known codes and statuses to plain sentences", () => {
    expect(plainError(new ApiError(401, "sign_in_required"))).toMatch(/Sign in again/);
    expect(plainError(new ApiError(403, "no_workbench_access"))).toMatch(/doesn't have Workbench access/);
    expect(plainError(new ApiError(500, "internal", "9f3a01bc"))).toMatch(/incident 9f3a01bc/);
    expect(plainError(new ApiError(403, "http_403"))).toMatch(/don't have access/);
    expect(plainError(new ApiError(504, "weird"))).toMatch(/Timed out/);
    // an alert list not read yet is said as that, never as "no access" (UX walk 11-13)
    expect(plainError(new ApiError(404, "alerts_not_read"))).toMatch(/haven't been read on this server yet/);
    expect(plainError(new ApiError(404, "alerts_not_read"))).not.toMatch(/access/);
    expect(plainError(new TypeError("Failed to fetch"))).toMatch(/Can't reach/);
  });

  it("never echoes server text, codes or stacks", () => {
    const nasty = 'KeyError: \'po\'\n  File "/srv/operator_api/app.py", line 12';
    for (const e of [new ApiError(500, nasty), new Error(nasty), { code: nasty }, nasty, null, undefined]) {
      const msg = plainError(e);
      expect(msg).toBe(GENERIC_ERROR);
      expect(msg).not.toContain("KeyError");
    }
  });
});

describe("apiErrorFrom", () => {
  it("reads operator_api's {error:{code,message}} and keeps only a hex incident id", async () => {
    const e = await apiErrorFrom(
      new Response(JSON.stringify({ error: { code: "internal", message: "Something went wrong; quote incident 0a1b2c3d." } }), { status: 500 }),
    );
    expect(e).toMatchObject({ status: 500, code: "internal", incident: "0a1b2c3d" });
    expect(incidentOf("quote incident <script>")).toBeUndefined();
  });

  it("survives a non-JSON body", async () => {
    expect(await apiErrorFrom(new Response("<html>502</html>", { status: 502 }))).toMatchObject({ code: "http_502" });
  });
});

describe("a refused action is said in words, never as its code (walk 12-01: 'Server: ops_walk_outside_refused')", () => {
  it("uses the server's sentence for a refusal it explains, and the known sentence for a known code", () => {
    const refused = new ApiError(403, "ops_walk_outside_refused", undefined, "This walk session never sends, approves or writes outside the Workbench.");
    expect(say(refused)).toBe("This walk session never sends, approves or writes outside the Workbench.");
    expect(say(refused)).not.toMatch(/_refused/);
    expect(userMessage(new ApiError(404, "not_found"))).toBe(plainError(new ApiError(404, "not_found")));
    // a refusal with no sentence never shows its code either
    expect(say(new ApiError(403, "some_new_refusal"))).not.toMatch(/some_new_refusal/);
  });
});

describe("answer tables", () => {
  it("turn an HTML line break inside a cell into a line break, never the text <br>", () => {
    const [t] = splitTables("| PO | Receipts |\n|---|---|\n| PO100109 | 107065: 500 KG<br>107066: 500 KG |");
    expect(t.kind).toBe("table");
    if (t.kind !== "table") return;
    expect(t.rows[0][1]).toBe("107065: 500 KG\n107066: 500 KG");
    expect(t.rows[0][1]).not.toMatch(/<br/i);
  });
});

describe("statementError", () => {
  // 12-15: a refused statement read under an answer said "Try rephrasing it"
  it("never asks to rephrase a statement the person did not type, and keeps the server's own sentence", () => {
    const refused = statementError(new ApiError(422, "invalid_request", "9f3a01bc"));
    expect(refused).not.toMatch(/rephras/i);
    expect(refused).toContain("9f3a01bc");
    expect(statementError(new ApiError(422, "filter_unworkable", undefined, "the statement has no such filter"))).toBe("the statement has no such filter");
  });
});
