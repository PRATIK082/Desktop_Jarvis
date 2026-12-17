import { describe, it, expect, beforeEach, afterEach, vi } from "vitest";
import type {
  ActMode,
  ActRunResult,
  ActState,
  PendingConfirmation,
} from "../../../../packages/contracts/src/index.ts";
import { useActStore } from "@/stores/act";

function jsonResponse(body: unknown, init?: { ok?: boolean; status?: number }) {
  return {
    ok: init?.ok ?? true,
    status: init?.status ?? 200,
    json: async () => body,
    text: async () => JSON.stringify(body),
  };
}

const BASE = "http://127.0.0.1:9000";

function configure() {
  useActStore.getState().configure({ baseUrl: `${BASE}/`, token: "tok" });
}

function resetStore() {
  useActStore.setState({
    baseUrl: "",
    token: null,
    mode: "dry_run",
    pending: null,
    annotations: [],
    outcomes: [],
    tasks: [],
    notes: [],
    lastResult: null,
    loading: false,
    error: null,
    userData: null,
    doctor: null,
    clocks: [],
  });
}

const pending: PendingConfirmation = {
  id: "conf-1",
  command_line: 2,
  command_raw: "press enter",
  reason: "Enter may submit",
  expires_at: 1_700_000_030,
  ttl_s: 30,
};

const runResult: ActRunResult = {
  ok: true,
  mode: "dry_run",
  outcomes: [
    {
      line: 1,
      raw: "point 10 20",
      verb: "point",
      status: "annotated",
      message: "Pointed",
    },
  ],
  annotations: [{ kind: "point", x: 10, y: 20, text: "here" }],
  pending: null,
  notes: ["noted"],
  spoken: ["hi"],
};

describe("useActStore", () => {
  beforeEach(() => {
    resetStore();
  });

  afterEach(() => {
    vi.unstubAllGlobals();
  });

  it("configure normalizes baseUrl and stores token", () => {
    useActStore.getState().configure({
      baseUrl: " http://127.0.0.1:9000/// ",
      token: "abc",
    });
    const state = useActStore.getState();
    expect(state.baseUrl).toBe("http://127.0.0.1:9000");
    expect(state.token).toBe("abc");
  });

  it("refreshState fetches state with auth header and applies it", async () => {
    configure();
    const payload: ActState = {
      mode: "guide",
      pending,
      tasks: [{ title: "Write report", status: "open", active: true }],
      notes: ["remember this"],
    };
    const fetchMock = vi.fn().mockResolvedValue(jsonResponse(payload));
    vi.stubGlobal("fetch", fetchMock);

    await useActStore.getState().refreshState();

    expect(fetchMock).toHaveBeenCalledWith(`${BASE}/v1/act/state`, {
      method: "GET",
      headers: {
        "Content-Type": "application/json",
        Accept: "application/json",
        Authorization: "Bearer tok",
      },
    });
    const state = useActStore.getState();
    expect(state.mode).toBe("guide");
    expect(state.pending).toEqual(pending);
    expect(state.tasks).toEqual([
      { title: "Write report", status: "open", active: true },
    ]);
    expect(state.notes).toEqual(["remember this"]);
    expect(state.error).toBeNull();
    expect(state.loading).toBe(false);
  });

  it("surfaces API error detail and does not throw", async () => {
    configure();
    vi.stubGlobal(
      "fetch",
      vi
        .fn()
        .mockResolvedValue(
          jsonResponse({ detail: "Invalid mode" }, { ok: false, status: 400 }),
        ),
    );

    await useActStore.getState().runScript("move 1 2");

    const state = useActStore.getState();
    expect(state.error).toContain("Invalid mode");
    expect(state.loading).toBe(false);
  });

  it("setMode is optimistic and keeps the new mode on success", async () => {
    configure();
    const fetchMock = vi.fn().mockResolvedValue(
      jsonResponse({
        mode: "background",
        pending: null,
        tasks: [],
        notes: [],
      }),
    );
    vi.stubGlobal("fetch", fetchMock);

    const promise = useActStore.getState().setMode("background");
    expect(useActStore.getState().mode).toBe("background");
    await promise;

    expect(fetchMock).toHaveBeenCalledWith(`${BASE}/v1/act/mode`, {
      method: "POST",
      headers: {
        "Content-Type": "application/json",
        Accept: "application/json",
        Authorization: "Bearer tok",
      },
      body: JSON.stringify({ mode: "background" }),
    });
    expect(useActStore.getState().mode).toBe("background");
    expect(useActStore.getState().error).toBeNull();
  });

  it("setMode reverts and records error on failure", async () => {
    configure();
    vi.stubGlobal(
      "fetch",
      vi
        .fn()
        .mockResolvedValue(
          jsonResponse({ detail: "bad mode" }, { ok: false, status: 400 }),
        ),
    );

    await useActStore.getState().setMode("drive");

    const state = useActStore.getState();
    expect(state.mode).toBe("dry_run");
    expect(state.error).toContain("bad mode");
  });

  it("runScript posts script with extra flags and applies the result", async () => {
    configure();
    const fetchMock = vi.fn().mockResolvedValue(jsonResponse(runResult));
    vi.stubGlobal("fetch", fetchMock);

    await useActStore
      .getState()
      .runScript("point 10 20", { confirmed: true, front_app: "Editor" });

    expect(fetchMock).toHaveBeenCalledWith(`${BASE}/v1/act/run`, {
      method: "POST",
      headers: {
        "Content-Type": "application/json",
        Accept: "application/json",
        Authorization: "Bearer tok",
      },
      body: JSON.stringify({
        confirmed: true,
        front_app: "Editor",
        script: "point 10 20",
      }),
    });
    const state = useActStore.getState();
    expect(state.lastResult).toMatchObject({ ok: true, mode: "dry_run" });
    expect(state.outcomes).toHaveLength(1);
    expect(state.annotations).toHaveLength(1);
    expect(state.pending).toBeNull();
    expect(state.notes).toEqual(["noted"]);
    expect(state.loading).toBe(false);
  });

  it("confirm sends pending id and clears pending", async () => {
    configure();
    useActStore.setState({ pending });
    const fetchMock = vi.fn().mockResolvedValue(
      jsonResponse({
        ...runResult,
        mode: "drive",
        pending: pending,
      }),
    );
    vi.stubGlobal("fetch", fetchMock);

    await useActStore.getState().confirm(true);

    expect(fetchMock).toHaveBeenCalledWith(`${BASE}/v1/act/confirm`, {
      method: "POST",
      headers: {
        "Content-Type": "application/json",
        Accept: "application/json",
        Authorization: "Bearer tok",
      },
      body: JSON.stringify({ confirmation_id: "conf-1", approve: true }),
    });
    const state = useActStore.getState();
    expect(state.pending).toBeNull();
    expect(state.mode).toBe("drive");
    expect(state.outcomes).toHaveLength(1);
  });

  it("confirm without pending records an error and skips fetch", async () => {
    configure();
    const fetchMock = vi.fn();
    vi.stubGlobal("fetch", fetchMock);

    await useActStore.getState().confirm(false);

    expect(fetchMock).not.toHaveBeenCalled();
    expect(useActStore.getState().error).toBeTruthy();
  });

  it("refreshUserData and applyUserData update the snapshot", async () => {
    configure();
    const snapshot = {
      bookmarks: [{ name: "Docs", url: "https://example.com" }],
      shortcuts: [{ phrase: "mail", keys: "ctrl+m", description: "" }],
      apps: [{ name: "Editor", target: "notepad.exe" }],
      app_notes: { Editor: ["prefers dark mode"] },
      preferences: { theme: "dark" },
    };
    const fetchMock = vi
      .fn()
      .mockResolvedValueOnce(jsonResponse(snapshot))
      .mockResolvedValueOnce(
        jsonResponse({
          ...snapshot,
          preferences: { theme: "light" },
        }),
      );
    vi.stubGlobal("fetch", fetchMock);

    await useActStore.getState().refreshUserData();
    expect(fetchMock).toHaveBeenNthCalledWith(1, `${BASE}/v1/user-data`, {
      method: "GET",
      headers: {
        "Content-Type": "application/json",
        Accept: "application/json",
        Authorization: "Bearer tok",
      },
    });
    expect(useActStore.getState().userData?.preferences.theme).toBe("dark");

    await useActStore.getState().applyUserData("set_preference", {
      key: "theme",
      value: "light",
    });
    expect(fetchMock).toHaveBeenNthCalledWith(2, `${BASE}/v1/user-data`, {
      method: "POST",
      headers: {
        "Content-Type": "application/json",
        Accept: "application/json",
        Authorization: "Bearer tok",
      },
      body: JSON.stringify({
        action: "set_preference",
        payload: { key: "theme", value: "light" },
      }),
    });
    expect(useActStore.getState().userData?.preferences.theme).toBe("light");
  });

  it("refreshDoctor stores the report", async () => {
    configure();
    const report = {
      healthy: false,
      checks: [
        {
          id: "powershell",
          label: "PowerShell",
          status: "warn",
          detail: "not found",
          fix: "Install PowerShell",
        },
      ],
      generated_at: "2026-01-01T00:00:00Z",
      platform: "win32/Windows",
    };
    const fetchMock = vi.fn().mockResolvedValue(jsonResponse(report));
    vi.stubGlobal("fetch", fetchMock);

    await useActStore.getState().refreshDoctor();

    expect(fetchMock).toHaveBeenCalledWith(`${BASE}/v1/doctor`, {
      method: "GET",
      headers: {
        "Content-Type": "application/json",
        Accept: "application/json",
        Authorization: "Bearer tok",
      },
    });
    expect(useActStore.getState().doctor?.healthy).toBe(false);
    expect(useActStore.getState().doctor?.checks[0].id).toBe("powershell");
  });

  it("refreshClocks requests limit and stores entries", async () => {
    configure();
    const entries = [
      {
        timestamp: "2026-01-01T00:00:00Z",
        observation_ms: 1,
        transport_ms: 2,
        inference_ms: 3,
        dispatch_ms: 4,
        app_response_ms: 5,
        feedback_ms: 6,
        total_ms: 21,
      },
    ];
    const fetchMock = vi.fn().mockResolvedValue(jsonResponse({ entries }));
    vi.stubGlobal("fetch", fetchMock);

    await useActStore.getState().refreshClocks();

    expect(fetchMock).toHaveBeenCalledWith(
      `${BASE}/v1/telemetry/clocks?limit=50`,
      {
        method: "GET",
        headers: {
          "Content-Type": "application/json",
          Accept: "application/json",
          Authorization: "Bearer tok",
        },
      },
    );
    expect(useActStore.getState().clocks).toHaveLength(1);
    expect(useActStore.getState().clocks[0].total_ms).toBe(21);
  });

  it("omits Authorization when no token is configured", async () => {
    useActStore.getState().configure({ baseUrl: BASE });
    const fetchMock = vi
      .fn()
      .mockResolvedValue(
        jsonResponse({ mode: "dry_run", pending: null, tasks: [], notes: [] }),
      );
    vi.stubGlobal("fetch", fetchMock);

    await useActStore.getState().refreshState();

    const call = fetchMock.mock.calls[0] as [string, RequestInit];
    const headers = call[1].headers as Record<string, string>;
    expect(headers.Authorization).toBeUndefined();
  });

  it("handleToolResult accepts ActRunResult shapes and preserves tasks/notes", async () => {
    configure();
    useActStore.setState({
      tasks: [{ title: "Existing task", status: "open" }],
      notes: ["existing note"],
      pending,
    });

    const recognized = useActStore
      .getState()
      .handleToolResult({ ...runResult, notes: undefined });

    expect(recognized).toBe(true);
    const state = useActStore.getState();
    expect(state.mode).toBe("dry_run");
    expect(state.outcomes).toHaveLength(1);
    expect(state.annotations).toHaveLength(1);
    expect(state.pending).toBeNull();
    expect(state.lastResult?.ok).toBe(true);
    expect(state.tasks).toEqual([{ title: "Existing task", status: "open" }]);
    expect(state.notes).toEqual(["existing note"]);
  });

  it("handleToolResult clears pending when result carries a new pending", () => {
    const recognized = useActStore
      .getState()
      .handleToolResult({ ...runResult, pending });
    expect(recognized).toBe(true);
    expect(useActStore.getState().pending).toEqual(pending);
  });

  it("handleToolResult rejects unrelated payloads", () => {
    const before = useActStore.getState();
    expect(before.handleToolResult(null)).toBe(false);
    expect(before.handleToolResult({ hello: "world" })).toBe(false);
    expect(before.handleToolResult({ mode: "dry_run", outcomes: "nope" })).toBe(
      false,
    );
    expect(useActStore.getState().lastResult).toBeNull();
  });

  it("clearAnnotations empties only annotations", () => {
    useActStore.setState({
      annotations: runResult.annotations,
      outcomes: runResult.outcomes,
    });
    useActStore.getState().clearAnnotations();
    expect(useActStore.getState().annotations).toEqual([]);
    expect(useActStore.getState().outcomes).toHaveLength(1);
  });

  it("expireIfNeeded clears pending once expires_at has passed", () => {
    useActStore.setState({ pending });
    // 1 second before expiry (expires_at is in epoch seconds).
    useActStore.getState().expireIfNeeded(pending.expires_at * 1000 - 1000);
    expect(useActStore.getState().pending).toEqual(pending);

    useActStore.getState().expireIfNeeded(pending.expires_at * 1000);
    expect(useActStore.getState().pending).toBeNull();
  });

  it("rejects API calls when baseUrl is not configured", async () => {
    const fetchMock = vi.fn();
    vi.stubGlobal("fetch", fetchMock);
    const mode: ActMode = "drive";

    await useActStore.getState().setMode(mode);

    expect(fetchMock).not.toHaveBeenCalled();
    expect(useActStore.getState().mode).toBe("dry_run");
    expect(useActStore.getState().error).toBeTruthy();
  });

  it("sanitizes malformed outcomes and annotations from tool results", () => {
    const recognized = useActStore.getState().handleToolResult({
      ok: true,
      mode: "drive",
      outcomes: [
        null,
        "bad",
        { raw: 4, verb: 2, status: false },
        { line: 2, raw: "point 1 2", verb: "point", status: "annotated" },
      ],
      annotations: [null, { kind: "point", x: 1, y: 2 }, { x: 3 }],
    });

    expect(recognized).toBe(true);
    const state = useActStore.getState();
    expect(state.outcomes).toHaveLength(1);
    expect(state.outcomes[0]).toMatchObject({
      line: 2,
      raw: "point 1 2",
      verb: "point",
      status: "annotated",
    });
    expect(state.annotations).toEqual([{ kind: "point", x: 1, y: 2 }]);
  });

  it("clears a stale error when a valid act tool result arrives", () => {
    useActStore.setState({ error: "old failure" });
    expect(useActStore.getState().handleToolResult(runResult)).toBe(true);
    expect(useActStore.getState().error).toBeNull();
  });

  it("re-reads act state after a task script so tasks stay current", async () => {
    configure();
    const taskResult: ActRunResult = {
      ...runResult,
      mode: "drive",
      outcomes: [
        {
          line: 1,
          raw: 'task add "Plan"',
          verb: "task",
          status: "done",
          message: "Added task 1: Plan.",
        },
      ],
      annotations: [],
    };
    const fetchMock = vi
      .fn()
      .mockResolvedValueOnce(jsonResponse(taskResult))
      .mockResolvedValueOnce(
        jsonResponse({
          mode: "drive",
          pending: null,
          tasks: [{ title: "Plan", status: "open", active: false }],
          notes: ["saved note"],
        }),
      );
    vi.stubGlobal("fetch", fetchMock);

    await useActStore.getState().runScript('task add "Plan"');

    await vi.waitFor(() => {
      expect(useActStore.getState().tasks).toEqual([
        { title: "Plan", status: "open", active: false },
      ]);
    });
    expect(fetchMock).toHaveBeenNthCalledWith(
      2,
      `${BASE}/v1/act/state`,
      expect.objectContaining({ method: "GET" }),
    );
    expect(useActStore.getState().notes).toEqual(["saved note"]);
  });

  it("applyActState updates mode, pending, tasks and notes without network or loading side effects", () => {
    const fetchMock = vi.fn();
    vi.stubGlobal("fetch", fetchMock);
    const tasks = [
      { title: "Write report", status: "open", active: true },
      { title: "Send email", status: "done" },
    ];

    useActStore.getState().applyActState({
      mode: "drive",
      pending,
      tasks,
      notes: ["remember this"],
    });

    const state = useActStore.getState();
    expect(state.mode).toBe("drive");
    expect(state.pending).toEqual(pending);
    expect(state.tasks).toEqual(tasks);
    expect(state.notes).toEqual(["remember this"]);
    expect(state.loading).toBe(false);
    expect(fetchMock).not.toHaveBeenCalled();
  });

  it("applyActState clears pending when pending is null", () => {
    useActStore.setState({ pending });

    useActStore.getState().applyActState({
      mode: "guide",
      pending: null,
      tasks: [],
      notes: [],
    });

    const state = useActStore.getState();
    expect(state.mode).toBe("guide");
    expect(state.pending).toBeNull();
    expect(state.tasks).toEqual([]);
    expect(state.notes).toEqual([]);
  });

  it("applyActState normalizes malformed fields and preserves prior values", () => {
    useActStore.setState({
      mode: "guide",
      pending,
      tasks: [{ title: "Keep", status: "open" }],
      notes: ["keep note"],
      loading: false,
      error: null,
    });

    useActStore.getState().applyActState({
      mode: "bogus" as ActMode,
      pending: { id: "", command_line: 1 } as PendingConfirmation,
      tasks: "nope" as unknown as ActState["tasks"],
      notes: 42 as unknown as string[],
    });

    const state = useActStore.getState();
    expect(state.mode).toBe("guide");
    expect(state.pending).toBeNull();
    expect(state.tasks).toEqual([{ title: "Keep", status: "open" }]);
    expect(state.notes).toEqual(["keep note"]);
    expect(state.loading).toBe(false);
    expect(state.error).toBeNull();
  });

  it("applyActState ignores non-object payloads", () => {
    const before = useActStore.getState();
    (useActStore.getState().applyActState as (value: unknown) => void)(null);
    expect(useActStore.getState().mode).toBe(before.mode);
    expect(useActStore.getState().pending).toBe(before.pending);
    expect(useActStore.getState().tasks).toEqual(before.tasks);
    expect(useActStore.getState().notes).toEqual(before.notes);
  });

  it("panel refreshes do not toggle the action loading flag", async () => {
    configure();
    let resolveFetch: (value: unknown) => void = () => undefined;
    const deferred = new Promise<unknown>((resolve) => {
      resolveFetch = resolve;
    });
    vi.stubGlobal("fetch", vi.fn().mockReturnValue(deferred));

    const pendingRefresh = useActStore.getState().refreshClocks();
    expect(useActStore.getState().loading).toBe(false);

    resolveFetch(jsonResponse({ entries: [] }));
    await pendingRefresh;

    expect(useActStore.getState().loading).toBe(false);
    expect(useActStore.getState().clocks).toEqual([]);
  });
});
