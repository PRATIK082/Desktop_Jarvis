import { describe, it, expect, beforeEach, afterEach, vi } from "vitest";
import {
  SESSION_STORAGE_KEY,
  buildUserInputPayload,
  loadOrCreateSessionId,
  useAssistantStore,
} from "@/stores/assistant";

function resetStore() {
  window.localStorage.clear();
  useAssistantStore.setState({
    messages: [],
    streamingText: "",
    liveTranscript: "",
    activeConversationId: loadOrCreateSessionId(),
    conversationSessions: [],
    conversationsError: null,
    sidecarUrl: null,
    authToken: null,
  });
}

describe("conversation sessions", () => {
  beforeEach(resetStore);
  afterEach(() => {
    vi.unstubAllGlobals();
    window.localStorage.clear();
  });

  it("persists the session id across re-instantiation", () => {
    const first = loadOrCreateSessionId();
    // Simulating a fresh store construction reads the same localStorage value.
    const second = loadOrCreateSessionId();
    expect(second).toBe(first);
    expect(window.localStorage.getItem(SESSION_STORAGE_KEY)).toBe(first);
  });

  it("setActiveConversationId persists the id", () => {
    useAssistantStore.getState().setActiveConversationId("session-42");
    expect(useAssistantStore.getState().activeConversationId).toBe(
      "session-42",
    );
    expect(window.localStorage.getItem(SESSION_STORAGE_KEY)).toBe("session-42");
  });

  it("New session generates a different id and clears the transcript", () => {
    useAssistantStore.getState().setActiveConversationId("old-session");
    useAssistantStore.getState().addMessage({
      id: "m1",
      role: "user",
      text: "old message",
      timestamp: new Date().toISOString(),
    });

    useAssistantStore.getState().startNewSession();
    const state = useAssistantStore.getState();
    expect(state.activeConversationId).not.toBe("old-session");
    expect(state.activeConversationId.length).toBeGreaterThan(0);
    expect(state.messages).toEqual([]);
    expect(window.localStorage.getItem(SESSION_STORAGE_KEY)).toBe(
      state.activeConversationId,
    );
  });

  it("loadConversation replaces messages with the fetched history", async () => {
    useAssistantStore.setState({
      sidecarUrl: "http://127.0.0.1:9000",
      authToken: "secret",
      activeConversationId: "previous-session",
      messages: [
        {
          id: "stale",
          role: "user",
          text: "stale in-memory message",
          timestamp: new Date().toISOString(),
        },
      ],
    });
    const fetchMock = vi.fn().mockResolvedValue({
      ok: true,
      json: async () => ({
        conversation_id: "session-7",
        messages: [
          {
            id: "req-1:user",
            role: "user",
            text: "hello",
            timestamp: "2026-01-01T10:00:00+00:00",
          },
          {
            id: "req-1:assistant",
            role: "assistant",
            text: "hi there",
            timestamp: "2026-01-01T10:00:01+00:00",
          },
        ],
      }),
    });
    vi.stubGlobal("fetch", fetchMock);

    await useAssistantStore.getState().loadConversation("session-7");

    expect(fetchMock).toHaveBeenCalledWith(
      "http://127.0.0.1:9000/v1/conversations/session-7",
      { headers: { Authorization: "Bearer secret" } },
    );
    const state = useAssistantStore.getState();
    expect(state.messages.map((m) => m.text)).toEqual(["hello", "hi there"]);
    expect(state.activeConversationId).toBe("session-7");
    expect(window.localStorage.getItem(SESSION_STORAGE_KEY)).toBe("session-7");
    expect(state.conversationsError).toBeNull();
  });

  it("loadConversation hides persisted raw tool-call json assistant rows", async () => {
    useAssistantStore.setState({
      sidecarUrl: "http://127.0.0.1:9000",
      authToken: "secret",
    });
    vi.stubGlobal(
      "fetch",
      vi.fn().mockResolvedValue({
        ok: true,
        json: async () => ({
          conversation_id: "session-8",
          messages: [
            {
              id: "req-1:user",
              role: "user",
              text: "top news?",
              timestamp: "2026-01-01T10:00:00+00:00",
            },
            {
              id: "req-1:assistant-json",
              role: "assistant",
              text: '```json\n{"action":"get_top_news","args":{"query":"India"}}\n```',
              timestamp: "2026-01-01T10:00:01+00:00",
            },
            {
              id: "req-1:assistant",
              role: "assistant",
              text: "Here are the headlines.",
              timestamp: "2026-01-01T10:00:02+00:00",
            },
          ],
        }),
      }),
    );

    await useAssistantStore.getState().loadConversation("session-8");

    const state = useAssistantStore.getState();
    expect(state.messages.map((m) => m.text)).toEqual([
      "top news?",
      "Here are the headlines.",
    ]);
  });

  it("loadConversation extracts inner text from persisted artifact rows", async () => {
    useAssistantStore.setState({
      sidecarUrl: "http://127.0.0.1:9000",
      authToken: "secret",
    });
    vi.stubGlobal(
      "fetch",
      vi.fn().mockResolvedValue({
        ok: true,
        json: async () => ({
          conversation_id: "session-9",
          messages: [
            {
              id: "req-1:user",
              role: "user",
              text: "save the sheet",
              timestamp: "2026-01-01T10:00:00+00:00",
            },
            {
              id: "req-1:assistant-artifact",
              role: "assistant",
              text: '(tool_calls=[],"text":"Sheet saved.")',
              timestamp: "2026-01-01T10:00:01+00:00",
            },
            {
              id: "req-1:assistant-dict",
              role: "assistant",
              text: "{'tool_calls': [], 'text': 'Book1 is still open.'}",
              timestamp: "2026-01-01T10:00:02+00:00",
            },
            {
              id: "req-1:assistant-empty",
              role: "assistant",
              text: '(tool_calls=[],"text":"")',
              timestamp: "2026-01-01T10:00:03+00:00",
            },
          ],
        }),
      }),
    );

    await useAssistantStore.getState().loadConversation("session-9");

    expect(useAssistantStore.getState().messages.map((m) => m.text)).toEqual([
      "save the sheet",
      "Sheet saved.",
      "Book1 is still open.",
    ]);
  });

  it("loadConversation surfaces sidecar errors without throwing", async () => {
    useAssistantStore.setState({
      sidecarUrl: null,
      authToken: null,
      messages: [
        {
          id: "keep",
          role: "user",
          text: "keep me",
          timestamp: new Date().toISOString(),
        },
      ],
    });

    await expect(
      useAssistantStore.getState().loadConversation("session-7"),
    ).resolves.toBeUndefined();
    const state = useAssistantStore.getState();
    expect(state.conversationsError).toContain("Sidecar is not connected");
    expect(state.messages.map((m) => m.text)).toEqual(["keep me"]);
  });

  it("loadConversationSessions parses the list response", async () => {
    useAssistantStore.setState({
      sidecarUrl: "http://127.0.0.1:9000",
      authToken: "secret",
    });
    vi.stubGlobal(
      "fetch",
      vi.fn().mockResolvedValue({
        ok: true,
        json: async () => ({
          conversations: [
            {
              id: "newest",
              title: "latest question",
              updated_at: "2026-01-02T10:00:05+00:00",
              message_count: 4,
            },
            { id: "older", title: "", updated_at: "", message_count: 0 },
          ],
          count: 2,
        }),
      }),
    );

    await useAssistantStore.getState().loadConversationSessions();
    const sessions = useAssistantStore.getState().conversationSessions;
    expect(sessions.map((s) => s.id)).toEqual(["newest", "older"]);
    expect(sessions[0]).toMatchObject({
      title: "latest question",
      messageCount: 4,
    });
    expect(sessions[1].title).toBe("Untitled conversation");
  });

  it("buildUserInputPayload always uses the active conversation id", () => {
    const payload = buildUserInputPayload(
      "hello",
      "active-session-id",
      "req-1",
      null,
      "queued",
    );
    expect(payload).toEqual({
      type: "user_input",
      text: "hello",
      conversation_id: "active-session-id",
      request_id: "req-1",
      mode: "queued",
    });
    expect(
      buildUserInputPayload("hi", "s2", "req-2", "qwen3:14b", "interrupt"),
    ).toMatchObject({ conversation_id: "s2", model: "qwen3:14b" });
  });
});
