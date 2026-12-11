import { act, fireEvent, render, screen } from "@testing-library/react";
import { afterEach, describe, expect, it, vi } from "vitest";
import { ProductDemo } from "./ProductDemo";

function mockReducedMotion(reduce: boolean) {
  vi.stubGlobal("matchMedia", (query: string) => ({
    matches: reduce && query.includes("reduce"),
    media: query,
    addEventListener: () => {},
    removeEventListener: () => {},
  }));
}

afterEach(() => {
  vi.unstubAllGlobals();
  vi.useRealTimers();
});

describe("ProductDemo", () => {
  it("shows the finished run, without animating, when motion is reduced", () => {
    mockReducedMotion(true);
    const { container } = render(<ProductDemo />);
    expect(container).toHaveTextContent("Completed · 3 steps · 2 sources cited");
    expect(container).toHaveTextContent("knowledge_search");
    expect(screen.queryByRole("button", { name: /pause demo/i })).toBeNull();
  });

  it("plays the run in order, and the pause button stops it", () => {
    mockReducedMotion(false);
    vi.useFakeTimers();
    const { container } = render(<ProductDemo />);
    expect(container).not.toHaveTextContent("knowledge_search");

    act(() => vi.advanceTimersByTime(4000));
    expect(container).toHaveTextContent("knowledge_search");
    expect(container).not.toHaveTextContent("Completed");

    fireEvent.click(screen.getByRole("button", { name: /pause demo/i }));
    act(() => vi.advanceTimersByTime(20000));
    expect(container).not.toHaveTextContent("Completed");

    fireEvent.click(screen.getByRole("button", { name: /play demo/i }));
    act(() => vi.advanceTimersByTime(7000));
    expect(container).toHaveTextContent("Completed");
  });

  it("is labelled as a sample and described for screen readers", () => {
    mockReducedMotion(true);
    const { container } = render(<ProductDemo />);
    expect(container).toHaveTextContent("Demo · sample answer");
    expect(container.querySelector(".sr-only")).toHaveTextContent(/agent plans, searches/);
  });
});
