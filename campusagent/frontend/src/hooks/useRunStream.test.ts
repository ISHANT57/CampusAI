import { act, renderHook, waitFor } from "@testing-library/react";
import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";
import { useRunStream } from "./useRunStream";

vi.mock("@/api/client", () => ({
  api: { getRun: vi.fn() },
  streamUrl: (id: number) => `http://test/stream/${id}`,
}));
vi.mock("@/api/identity", () => ({
  ensureIdentity: vi.fn().mockResolvedValue("test-token"),
}));

import { api } from "@/api/client";

/** A minimal fake of the browser's EventSource — jsdom does not implement it.
 *  Supports exactly what the hook uses: addEventListener, close(), and a test
 *  hook (`emit`) to dispatch a synthetic server event. */
class FakeEventSource {
  static instances: FakeEventSource[] = [];
  closed = false;
  private listeners: Record<string, ((e: MessageEvent) => void)[]> = {};

  constructor(public url: string) {
    FakeEventSource.instances.push(this);
  }

  addEventListener(type: string, cb: (e: MessageEvent) => void) {
    (this.listeners[type] ??= []).push(cb);
  }

  close() {
    this.closed = true;
  }

  emit(type: string, data?: unknown) {
    const event = { data: data === undefined ? undefined : JSON.stringify(data) } as MessageEvent;
    this.listeners[type]?.forEach((cb) => cb(event));
  }
}

beforeEach(() => {
  FakeEventSource.instances = [];
  vi.stubGlobal("EventSource", FakeEventSource);
});

afterEach(() => {
  vi.unstubAllGlobals();
  vi.clearAllMocks();
});

describe("useRunStream", () => {
  it("applies run/step/done events in order and dedups a repeated step index", async () => {
    const { result, unmount } = renderHook(() => useRunStream(42));

    await waitFor(() => expect(FakeEventSource.instances).toHaveLength(1));
    const source = FakeEventSource.instances[0];
    expect(source.url).toBe("http://test/stream/42");

    act(() => {
      source.emit("run", { goal: "test goal", provider: "gemini", model: "flash", status: "running" });
    });
    expect(result.current.goal).toBe("test goal");
    expect(result.current.status).toBe("running");

    act(() => {
      source.emit("step", { idx: 0, kind: "tool_call", tool: "calculator", error: null });
    });
    act(() => {
      // A duplicate of idx 0 — the backend should not send this, but a
      // reconnect resending the tail of the buffer is exactly the case the
      // hook guards against, and a silent duplicate in the timeline is a
      // confusing bug to chase later.
      source.emit("step", { idx: 0, kind: "tool_call", tool: "calculator", error: null });
    });
    act(() => {
      source.emit("step", { idx: 1, kind: "observation", tool: "calculator", error: null, ok: true });
    });
    expect(result.current.steps).toHaveLength(2);
    expect(result.current.steps.map((s) => s.idx)).toEqual([0, 1]);

    act(() => {
      source.emit("done", { status: "completed", answer: "the answer", error: null });
    });
    expect(result.current.status).toBe("completed");
    expect(result.current.answer).toBe("the answer");
    expect(source.closed).toBe(true);

    unmount();
  });

  it("falls back to polling after three consecutive transport failures", async () => {
    vi.mocked(api.getRun).mockResolvedValue({
      run_id: 42,
      status: "running",
      goal: "test goal",
      mode: "byok",
      provider: "gemini",
      model: "flash",
      answer: null,
      error: null,
      step_count: 0,
      prompt_tokens: 0,
      completion_tokens: 0,
      elapsed_seconds: 1,
      created_at: null,
      steps: [],
    });

    const { unmount } = renderHook(() => useRunStream(42));

    await waitFor(() => expect(FakeEventSource.instances).toHaveLength(1));
    const source = FakeEventSource.instances[0];

    // A transport-level failure carries no event data, unlike an in-band
    // server error — that is what tells the hook to retry rather than fail.
    act(() => {
      source.emit("error");
      source.emit("error");
      source.emit("error");
    });

    expect(source.closed).toBe(true);
    await waitFor(() => expect(api.getRun).toHaveBeenCalledWith(42));

    unmount();
  });

  it("stops at a pause for approval and reopens the stream for the next generation", async () => {
    const { result, rerender, unmount } = renderHook(({ gen }) => useRunStream(42, gen), {
      initialProps: { gen: 0 },
    });
    await waitFor(() => expect(FakeEventSource.instances).toHaveLength(1));
    const first = FakeEventSource.instances[0];

    const pending = { step_idx: 1, tool: "send_email", arguments: { to: "warden@sitare.org" } };
    act(() => first.emit("awaiting_approval", pending));

    expect(result.current.status).toBe("awaiting_approval");
    expect(result.current.pending).toEqual(pending);
    expect(first.closed).toBe(true);

    // After the decision the page bumps the generation: a fresh stream, and
    // the old pause is no longer shown.
    rerender({ gen: 1 });
    await waitFor(() => expect(FakeEventSource.instances).toHaveLength(2));
    expect(result.current.pending).toBeNull();

    unmount();
  });

  it("polling reads a tool call's arguments from its input and stops at a pause", async () => {
    vi.mocked(api.getRun).mockResolvedValue({
      run_id: 42,
      status: "awaiting_approval",
      goal: "g",
      mode: "trial",
      provider: "gemini",
      model: "flash",
      answer: null,
      error: null,
      step_count: 1,
      prompt_tokens: 0,
      completion_tokens: 0,
      elapsed_seconds: 1,
      created_at: null,
      pending_approval: { step_idx: 0, tool: "send_email", arguments: { to: "a@b.c" } },
      steps: [
        {
          idx: 0,
          kind: "tool_call",
          tool_name: "send_email",
          input: { to: "a@b.c" },
          output: { approval: "pending" },
          error: null,
        },
      ],
    });

    const { result, unmount } = renderHook(() => useRunStream(42));
    await waitFor(() => expect(FakeEventSource.instances).toHaveLength(1));
    act(() => {
      for (let i = 0; i < 3; i++) FakeEventSource.instances[0].emit("error");
    });

    await waitFor(() => expect(result.current.status).toBe("awaiting_approval"));
    expect(result.current.steps[0].arguments).toEqual({ to: "a@b.c" });
    expect(result.current.pending?.tool).toBe("send_email");
    const calls = vi.mocked(api.getRun).mock.calls.length;
    await new Promise((r) => setTimeout(r, 1700));
    // Paused: polling stopped, as it does for a finished run.
    expect(vi.mocked(api.getRun).mock.calls.length).toBe(calls);

    unmount();
  });
});
