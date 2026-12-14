import { act, fireEvent, render, screen } from "@testing-library/react";
import { describe, expect, it, vi } from "vitest";
import { fastLazy } from "./fast-lazy";

function Detail({ name }: { name: string }) {
  return <p>{name}</p>;
}

describe("fastLazy", () => {
  it("shares a pending import and renders the latest props, then mounts warm", async () => {
    let resolve!: (value: typeof Detail) => void;
    const loader = vi.fn(() => new Promise<typeof Detail>((done) => { resolve = done; }));
    const Lazy = fastLazy(loader, () => "Loading");
    const request = Lazy.preload();
    expect(Lazy.preload()).toBe(request);
    const view = render(<Lazy name="old" />);
    expect(screen.getByText("Loading")).toBeInTheDocument();
    view.rerender(<Lazy name="new" />);
    await act(async () => { await Promise.resolve(); resolve(Detail); await request; });
    expect(screen.getByText("new")).toBeInTheDocument();
    view.unmount();
    render(<Lazy name="warm" />);
    expect(screen.getByText("warm")).toBeInTheDocument();
    expect(loader).toHaveBeenCalledTimes(1);
  });

  it("keeps preloads retryable even when ignored or throwing synchronously", async () => {
    const loader = vi.fn(async () => Detail)
      .mockRejectedValueOnce(new Error("hover"))
      .mockImplementationOnce(() => { throw new Error("sync"); });
    const Lazy = fastLazy(loader);
    void Lazy.preload();
    await new Promise((done) => setTimeout(done, 0));
    await expect(Lazy.preload()).rejects.toThrow("sync");
    await expect(Lazy.preload()).resolves.toBe(Detail);
  });

  it("retries a failed mount in place, without losing the draft", async () => {
    const Lazy = fastLazy(vi.fn(async () => Detail).mockRejectedValueOnce(new Error("offline")));
    render(<form><input aria-label="Draft" /><Lazy name="loaded" /></form>);
    fireEvent.change(screen.getByLabelText("Draft"), { target: { value: "keep" } });
    fireEvent.click(await screen.findByRole("button", { name: "Try again" }));
    expect(await screen.findByText("loaded")).toBeInTheDocument();
    expect(screen.queryByRole("alert")).toBeNull();
    expect(screen.getByLabelText("Draft")).toHaveValue("keep");
  });

  it("ignores failures after unmount and retries on a later mount", async () => {
    const Lazy = fastLazy(vi.fn(async () => Detail).mockRejectedValueOnce(new Error("gone")));
    const request = Lazy.preload();
    render(<Lazy name="gone" />).unmount();
    await expect(request).rejects.toThrow("gone");
    render(<Lazy name="back" />);
    expect(await screen.findByText("back")).toBeInTheDocument();
    expect(screen.queryByRole("alert")).toBeNull();
  });
});
