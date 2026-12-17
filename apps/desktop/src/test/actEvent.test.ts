import { describe, it, expect, beforeEach, afterEach, vi } from "vitest";
import { useAssistantStore } from "@/stores/assistant";
import { useActStore } from "@/stores/act";

const ACT_RESULT = {
  ok: true,
  mode: "drive",
  outcomes: [
    {
      line: 1,
      raw: 'point 120 80 "target"',
      verb: "point",
      status: "annotated",
      message: "Annotated",
      annotation: {
        kind: "point",
        x: 120,
        y: 80,
        text: "target",
        color: "accent",
      },
      data: {},
    },
  ],
  annotations: [
    {
      kind: "point",
      x: 120,
      y: 80,
      text: "target",
      color: "accent",
    },
  ],
  pending: null,
};

function resetStores() {
  useAssistantStore.setState({
    state: "idle",
    messages: [],
    streamingText: "",
    liveTranscript: "",
    pendingApproval: null,
    approvalHistory: [],
    latencyMetrics: [],
    lastError: null,
  });
  useActStore.setState({
    mode: "dry_run",
    pending: null,
    annotations: [],
    outcomes: [],
    tasks: [],
    notes: [],
    lastResult: null,
    loading: false,
    error: null,
  });
}

describe("assistant store tool_result routing", () => {
  beforeEach(resetStores);
  afterEach(() => {
    vi.unstubAllGlobals();
  });

  it("forwards an act tool_result to the act store", () => {
    useAssistantStore.getState().processEvent({
      type: "tool_result",
      tool_id: "act",
      success: true,
      result: ACT_RESULT,
      duration_ms: 12,
      request_id: "req-1",
      verdict: "done",
    });

    const act = useActStore.getState();
    expect(act.mode).toBe("drive");
    expect(act.outcomes).toEqual(ACT_RESULT.outcomes);
    expect(act.annotations).toEqual(ACT_RESULT.annotations);
    expect(act.pending).toBeNull();
    expect(act.lastResult).not.toBeNull();
    expect(act.lastResult?.mode).toBe("drive");

    // Existing assistant transcript behavior is preserved.
    const messages = useAssistantStore.getState().messages;
    expect(messages).toHaveLength(1);
    expect(messages[0].role).toBe("system");
    expect(messages[0].text).toBe("Tool act: completed — 1 action");
  });

  it("updates act pending confirmation from the act tool_result", () => {
    const pending = {
      id: "confirm-1",
      command_line: 2,
      command_raw: "press enter",
      reason: "Compose-like target",
      expires_at: 1_800_000_000,
      ttl_s: 30,
    };
    useAssistantStore.getState().processEvent({
      type: "tool_result",
      tool_id: "act",
      success: true,
      result: {
        ...ACT_RESULT,
        ok: true,
        mode: "drive",
        pending,
      },
      duration_ms: 8,
      request_id: "req-2",
      verdict: "ask",
    });

    expect(useActStore.getState().pending).toEqual(pending);
  });

  it("does not touch the act store for non-act tool results", () => {
    useActStore.setState({
      mode: "guide",
      annotations: [
        { kind: "point", x: 5, y: 6, text: "keep", color: "accent" },
      ],
      outcomes: [],
      lastResult: null,
      pending: null,
    });

    useAssistantStore.getState().processEvent({
      type: "tool_result",
      tool_id: "open_application",
      success: true,
      result: {
        application: "Excel",
        path: "C:\\Program Files\\Microsoft Office\\EXCEL.EXE",
        launched: true,
      },
      duration_ms: 4,
      request_id: "req-3",
      verdict: "done",
    });

    const act = useActStore.getState();
    expect(act.mode).toBe("guide");
    expect(act.annotations).toEqual([
      { kind: "point", x: 5, y: 6, text: "keep", color: "accent" },
    ]);
    expect(act.outcomes).toEqual([]);
    expect(act.lastResult).toBeNull();

    const messages = useAssistantStore.getState().messages;
    expect(messages).toHaveLength(1);
    expect(messages[0].text).toBe(
      "Tool open_application: completed — launched Excel (C:\\Program Files\\Microsoft Office\\EXCEL.EXE)",
    );
  });

  it("ignores malformed act results without losing existing state", () => {
    useActStore.setState({
      mode: "background",
      annotations: [
        { kind: "box", x: 1, y: 2, w: 3, h: 4, text: "", color: "accent" },
      ],
      outcomes: [],
      lastResult: null,
      pending: null,
    });

    useAssistantStore.getState().processEvent({
      type: "tool_result",
      tool_id: "act",
      success: false,
      result: { unexpected: true },
      error: "Malformed payload",
      duration_ms: 1,
      request_id: "req-4",
      verdict: "failed",
    });

    const act = useActStore.getState();
    expect(act.mode).toBe("background");
    expect(act.annotations).toHaveLength(1);
    expect(act.lastResult).toBeNull();
    expect(act.pending).toBeNull();

    const messages = useAssistantStore.getState().messages;
    expect(messages).toHaveLength(1);
    expect(messages[0].text).toBe("Tool act: failed — Malformed payload");
  });

  it("applies an act_state event to the act store without touching messages or network", () => {
    const fetchMock = vi.fn();
    vi.stubGlobal("fetch", fetchMock);
    const pending = {
      id: "confirm-state-1",
      command_line: 3,
      command_raw: "press enter",
      reason: "May submit the form",
      expires_at: 1_800_000_000,
      ttl_s: 30,
    };
    const tasks = [
      { title: "Open email", status: "done", active: false },
      { title: "Reply", status: "open", active: true },
    ];
    useAssistantStore.getState().processEvent({
      type: "act_state",
      mode: "drive",
      pending,
      tasks,
      notes: ["mode switched"],
      timestamp: "2026-01-01T00:00:00Z",
      request_id: "req-state-1",
      conversation_id: "conv-1",
    });

    const act = useActStore.getState();
    expect(act.mode).toBe("drive");
    expect(act.pending).toEqual(pending);
    expect(act.tasks).toEqual(tasks);
    expect(act.notes).toEqual(["mode switched"]);
    expect(act.loading).toBe(false);
    expect(act.error).toBeNull();
    expect(fetchMock).not.toHaveBeenCalled();
    expect(useAssistantStore.getState().messages).toEqual([]);
  });

  it("clears pending when an act_state event reports no confirmation", () => {
    useActStore.setState({
      mode: "guide",
      pending: {
        id: "stale",
        command_line: 1,
        command_raw: "click",
        reason: "old",
        expires_at: 1_800_000_000,
        ttl_s: 30,
      },
    });

    useAssistantStore.getState().processEvent({
      type: "act_state",
      mode: "background",
      pending: null,
      tasks: [],
      notes: [],
      timestamp: "2026-01-01T00:00:01Z",
      request_id: "req-state-2",
      conversation_id: "conv-1",
    });

    const act = useActStore.getState();
    expect(act.mode).toBe("background");
    expect(act.pending).toBeNull();
    expect(act.tasks).toEqual([]);
    expect(act.notes).toEqual([]);
  });

  it("forwards a failed act tool_result with structured outcomes", () => {
    const failed = {
      ...ACT_RESULT,
      ok: false,
      mode: "background",
      outcomes: [
        {
          line: 1,
          raw: "move 1 2",
          verb: "move",
          status: "blocked",
          message: "Pointer actions are blocked in background mode.",
          annotation: null,
          data: {},
        },
      ],
      annotations: [],
      pending: null,
    };
    useAssistantStore.getState().processEvent({
      type: "tool_result",
      tool_id: "act",
      success: false,
      result: failed,
      error: "Background mode: 1 action blocked",
      duration_ms: 3,
      request_id: "req-5",
      verdict: "failed",
    });

    const act = useActStore.getState();
    expect(act.lastResult?.ok).toBe(false);
    expect(act.outcomes).toHaveLength(1);
    expect(act.outcomes[0].status).toBe("blocked");
    const messages = useAssistantStore.getState().messages;
    expect(messages[0].text).toContain("Tool act: failed");
  });
});
