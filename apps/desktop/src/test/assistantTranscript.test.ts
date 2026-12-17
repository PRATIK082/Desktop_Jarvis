import { describe, it, expect, beforeEach } from "vitest";
import {
  stripAssistantToolBlocks,
  summarizeToolResult,
  useAssistantStore,
} from "@/stores/assistant";

function resetStore() {
  useAssistantStore.setState({
    messages: [],
    streamingText: "",
    liveTranscript: "",
  });
}

describe("assistant transcript display guard", () => {
  beforeEach(resetStore);

  it("strips a fenced json pseudo tool block from an assistant reply", () => {
    useAssistantStore.getState().processEvent({
      type: "transcript",
      role: "assistant",
      is_final: true,
      turn_id: "t1",
      text: 'Here is the result.\n```json\n{"action":"get_top_news","args":{"query":"India","limit":10}}\n```',
    });

    const messages = useAssistantStore.getState().messages;
    expect(messages).toHaveLength(1);
    expect(messages[0].role).toBe("assistant");
    expect(messages[0].text).toBe("Here is the result.");
  });

  it("drops an assistant final message that is only a tool-call json block", () => {
    useAssistantStore.getState().setStreamingText("leftover");
    useAssistantStore.getState().processEvent({
      type: "transcript",
      role: "assistant",
      is_final: true,
      turn_id: "t2",
      text: '```json\n{"action":"open_application","args":{"application":"Excel"}}\n```',
    });

    const state = useAssistantStore.getState();
    expect(state.messages).toEqual([]);
    expect(state.streamingText).toBe("");
  });

  it("strips unfenced raw json pseudo tool calls while keeping the prose", () => {
    useAssistantStore.getState().processEvent({
      type: "transcript",
      role: "assistant",
      is_final: true,
      turn_id: "t3",
      text: 'Opening Excel now. {"action":"open_application","args":{"application":"Excel"}}',
    });

    const messages = useAssistantStore.getState().messages;
    expect(messages).toHaveLength(1);
    expect(messages[0].text).toBe("Opening Excel now.");
    expect(messages[0].text).not.toContain('"action"');
  });

  it("keeps ordinary assistant prose and non-json fenced code", () => {
    const reply = "Try this:\n```ts\nconst answer = 42;\n```\nThat is all.";
    useAssistantStore.getState().processEvent({
      type: "transcript",
      role: "assistant",
      is_final: true,
      turn_id: "t4",
      text: reply,
    });

    const messages = useAssistantStore.getState().messages;
    expect(messages).toHaveLength(1);
    expect(messages[0].text).toBe(reply);
  });

  it("strips a tilde json fence wrapped pseudo tool block", () => {
    useAssistantStore.getState().processEvent({
      type: "transcript",
      role: "assistant",
      is_final: true,
      turn_id: "t-tilde-json",
      text: 'Here is the result.\n~~~json\n{"action":"get_top_news","args":{"query":"India"}}\n~~~',
    });

    const messages = useAssistantStore.getState().messages;
    expect(messages).toHaveLength(1);
    expect(messages[0].text).toBe("Here is the result.");
    expect(messages[0].text).not.toContain("get_top_news");
  });

  it("strips a plain tilde fence around pseudo tool json", () => {
    useAssistantStore.getState().processEvent({
      type: "transcript",
      role: "assistant",
      is_final: true,
      turn_id: "t-tilde-plain",
      text: 'Opening Excel.\n~~~\n{"action":"open_application","args":{"application":"Excel"}}\n~~~',
    });

    const messages = useAssistantStore.getState().messages;
    expect(messages).toHaveLength(1);
    expect(messages[0].text).toBe("Opening Excel.");
  });

  it("strips an unterminated tilde json fence tail", () => {
    expect(
      stripAssistantToolBlocks(
        'Opening Excel.\n~~~json\n{"action":"open_application","args":',
      ),
    ).toBe("Opening Excel.");
    expect(
      stripAssistantToolBlocks(
        'Opening Excel.\n~~~\n{"action":"open_application","args":',
      ),
    ).toBe("Opening Excel.");
  });

  it("keeps non-tool tilde fenced code untouched", () => {
    const reply = "Try this:\n~~~ts\nconst answer = 42;\n~~~\nThat is all.";
    expect(stripAssistantToolBlocks(reply)).toBe(reply);
  });

  it("sanitizes assistant messages added through addMessage", () => {
    useAssistantStore.getState().addMessage({
      id: "a1",
      role: "assistant",
      text: '```json\n{"tool":"get_top_news","arguments":{"query":"India"}}\n```',
      timestamp: new Date().toISOString(),
    });
    expect(useAssistantStore.getState().messages).toEqual([]);
  });

  it("exposes a pure stripper for callers that display assistant text", () => {
    expect(
      stripAssistantToolBlocks(
        'Done.\n```json\n{"action":"open_application","args":{}}\n```',
      ),
    ).toBe("Done.");
    expect(stripAssistantToolBlocks("Plain answer.")).toBe("Plain answer.");
  });
});

describe("tool_result transcript status", () => {
  beforeEach(resetStore);

  it("summarizes news headlines from event.result", () => {
    useAssistantStore.getState().processEvent({
      type: "tool_result",
      tool_id: "get_top_news",
      success: true,
      request_id: "req-news",
      duration_ms: 120,
      verdict: "done",
      result: {
        count: 10,
        query: "India",
        items: [
          { title: "Headline one", source: "Example News" },
          { title: "Headline two", source: "Example News" },
        ],
      },
    });

    const messages = useAssistantStore.getState().messages;
    expect(messages).toHaveLength(1);
    expect(messages[0].role).toBe("system");
    expect(messages[0].text).toBe(
      "Tool get_top_news: completed — 10 headlines: Headline one; Headline two",
    );
    expect(messages[0].text).not.toContain('"action"');
  });

  it("summarizes a launched app and its path", () => {
    useAssistantStore.getState().processEvent({
      type: "tool_result",
      tool_id: "open_application",
      success: true,
      request_id: "req-app",
      duration_ms: 30,
      verdict: "done",
      result: {
        application: "Excel",
        path: "C:\\Program Files\\Microsoft Office\\EXCEL.EXE",
        launched: true,
      },
    });

    const messages = useAssistantStore.getState().messages;
    expect(messages[0].text).toBe(
      "Tool open_application: completed — launched Excel (C:\\Program Files\\Microsoft Office\\EXCEL.EXE)",
    );
  });

  it("summarizes an opened URL and preserved assistant reply", () => {
    useAssistantStore.getState().processEvent({
      type: "tool_result",
      tool_id: "browse_to",
      success: true,
      request_id: "req-url",
      duration_ms: 30,
      verdict: "done",
      result: {
        url: "https://www.youtube.com/results?search_query=news",
        hostname: "www.youtube.com",
        opened: true,
      },
    });
    useAssistantStore.getState().processEvent({
      type: "transcript",
      role: "assistant",
      is_final: true,
      turn_id: "req-url",
      text: "I opened YouTube search for news.",
    });

    const messages = useAssistantStore.getState().messages;
    expect(messages.map((m) => m.role)).toEqual(["system", "assistant"]);
    expect(messages[0].text).toBe(
      "Tool browse_to: completed — opened www.youtube.com",
    );
    expect(messages[1].text).toBe("I opened YouTube search for news.");
  });

  it("keeps the compact status when no result payload is present", () => {
    useAssistantStore.getState().processEvent({
      type: "tool_result",
      tool_id: "open_application",
      success: true,
      request_id: "req-none",
      duration_ms: 4,
      verdict: "done",
    });

    const messages = useAssistantStore.getState().messages;
    expect(messages).toHaveLength(1);
    expect(messages[0].role).toBe("system");
    expect(messages[0].text).toBe("Tool open_application: completed");
  });

  it("reports failed tool results with the error message", () => {
    useAssistantStore.getState().processEvent({
      type: "tool_result",
      tool_id: "open_application",
      success: false,
      error: "application not found: Excel",
      duration_ms: 5,
      request_id: "req-fail",
      verdict: "failed",
    });

    const messages = useAssistantStore.getState().messages;
    expect(messages[0].text).toBe(
      "Tool open_application: failed — application not found: Excel",
    );
  });

  it("never summarizes raw json strings as a status", () => {
    expect(summarizeToolResult('{"action":"get_top_news"}')).toBe("");
    expect(summarizeToolResult(null)).toBe("");
  });
});
