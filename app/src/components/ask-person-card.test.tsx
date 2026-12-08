import { fireEvent, render, screen, waitFor } from "@testing-library/react";
import { afterEach, describe, expect, it, vi } from "vitest";
import type { AskPersonEvent } from "@/lib/types";
import { AskedPerson, AskPersonCard } from "./ask-person-card";

const ask: AskPersonEvent = {
  question_id: "q1",
  question: "Which Croda account do you mean?",
  options: [
    { label: "Croda Inc (US)", description: "The US buyer, billed in USD" },
    { label: "Croda Canada", description: null },
  ],
  allow_other: true,
  state: "pending",
  answer: null,
  option: null,
};

function answered(outcome: string, status = 200) {
  const fetch = vi.fn(async (_url: string, _init?: RequestInit) =>
    new Response(JSON.stringify({ question_id: "q1", outcome }), { status, headers: { "Content-Type": "application/json" } }),
  );
  vi.stubGlobal("fetch", fetch);
  return fetch;
}

afterEach(() => vi.unstubAllGlobals());

describe("a question the running Ask asks the person", () => {
  it("shows the question, its options with their descriptions, and room for their own answer", () => {
    render(<AskPersonCard ask={ask} conversationId="c1" />);
    expect(screen.getByText("Which Croda account do you mean?")).toBeInTheDocument();
    const options = screen.getAllByTestId("ask-person-option");
    expect(options.map((o) => o.textContent)).toEqual(["Croda Inc (US)The US buyer, billed in USD", "Croda Canada"]);
    expect(screen.getByPlaceholderText("Something else")).toBeInTheDocument();
    expect(screen.getByTestId("ask-person-footer")).toHaveTextContent("Ask never needs passwords, codes or payment details.");
  });

  it("a pick goes back to the same run and the card says it goes on", async () => {
    const fetch = answered("answered");
    render(<AskPersonCard ask={ask} conversationId="c1" />);
    fireEvent.click(screen.getByRole("button", { name: /Croda Canada/ }));
    await waitFor(() => expect(screen.getByRole("status")).toHaveTextContent("Going on with: Croda Canada"));
    expect(fetch).toHaveBeenCalledTimes(1);
    const [url, init] = fetch.mock.calls[0];
    expect(url).toBe("/api/ask/runs/c1/answer");
    expect(init?.method).toBe("POST");
    expect(JSON.parse(String(init?.body))).toEqual({ question_id: "q1", option: 1 });
    // answered once: nothing more to press
    expect(screen.getByRole("button", { name: /Croda Inc/ })).toBeDisabled();
  });

  it("their own words go back as the answer", async () => {
    const fetch = answered("answered");
    render(<AskPersonCard ask={ask} conversationId="c1" />);
    fireEvent.change(screen.getByLabelText("Something else"), { target: { value: "  the Toronto plant  " } });
    fireEvent.click(screen.getByRole("button", { name: "Answer" }));
    await waitFor(() => expect(fetch).toHaveBeenCalledTimes(1));
    expect(JSON.parse(String(fetch.mock.calls[0][1]?.body))).toEqual({ question_id: "q1", text: "the Toronto plant" });
  });

  it("a question no longer waiting says so instead of pretending it was sent", async () => {
    answered("not_pending", 409);
    render(<AskPersonCard ask={ask} conversationId="c1" />);
    fireEvent.click(screen.getByRole("button", { name: /Croda Canada/ }));
    await waitFor(() => expect(screen.getByRole("alert")).toHaveTextContent("no longer waiting"));
    expect(screen.queryByRole("status")).toBeNull();
  });

  it("a question that takes only its options has no free-text field", () => {
    render(<AskPersonCard ask={{ ...ask, allow_other: false }} conversationId="c1" />);
    expect(screen.queryByPlaceholderText("Something else")).toBeNull();
  });

  it("once answered the thread keeps what was asked and said; a waiting one is not repeated there", () => {
    render(
      <AskedPerson
        asks={[
          { ...ask, state: "answered", answer: "Croda Canada", option: "Croda Canada" },
          { ...ask, question_id: "q2", question: "Which year?", state: "pending" },
        ]}
      />,
    );
    const lines = screen.getByTestId("asked-person");
    expect(lines).toHaveTextContent("Which Croda account do you mean? Croda Canada");
    expect(lines).not.toHaveTextContent("Which year?");
  });
});
