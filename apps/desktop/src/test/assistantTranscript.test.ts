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

describe("model artifact stripping", () => {
  beforeEach(resetStore);

  it("extracts inner text from a parenthesized tool_calls artifact", () => {
    expect(
      stripAssistantToolBlocks('(tool_calls=[],"text":"Done in Excel.")'),
    ).toBe("Done in Excel.");
    expect(
      stripAssistantToolBlocks(
        'Here you go. (tool_calls=[], "text": "Sheet updated.")',
      ),
    ).toBe("Here you go. Sheet updated.");
  });

  it("drops parenthesized artifacts without text and decodes escapes", () => {
    expect(stripAssistantToolBlocks('(tool_calls=[],"text":"")')).toBe("");
    expect(
      stripAssistantToolBlocks('(tool_calls=[{"id":"1","name":"x"}])'),
    ).toBe("");
    expect(
      stripAssistantToolBlocks('(tool_calls=[],"text":"He said \\"hi\\"")'),
    ).toBe('He said "hi"');
  });

  it("extracts inner text from a Python dict repr artifact", () => {
    expect(
      stripAssistantToolBlocks(
        "{'tool_calls': [], 'text': 'Saved the workbook.'}",
      ),
    ).toBe("Saved the workbook.");
    expect(
      stripAssistantToolBlocks(
        "Result: {'tool_calls': [], 'text': 'Added sheet Finance.'}",
      ),
    ).toBe("Result: Added sheet Finance.");
  });

  it("extracts inner text from a JSON tool_calls wrapper instead of dropping it", () => {
    expect(
      stripAssistantToolBlocks('{"tool_calls": [], "text": "All set."}'),
    ).toBe("All set.");
    expect(stripAssistantToolBlocks('{"tool_calls": []}')).toBe("");
  });

  it("inserts a space when an artifact is immediately adjacent to prose", () => {
    expect(stripAssistantToolBlocks('Done.(tool_calls=[],"text":"More")')).toBe(
      "Done. More",
    );
    expect(
      stripAssistantToolBlocks("Done.{'tool_calls': [], 'text': 'More'}"),
    ).toBe("Done. More");
  });

  it("strips artifacts from string-typed tool_result values", () => {
    expect(
      summarizeToolResult('(tool_calls=[],"text":"Workbook saved.")'),
    ).toBe("Workbook saved.");
    expect(
      summarizeToolResult("{'tool_calls': [], 'text': 'Closed Book1.'}"),
    ).toBe("Closed Book1.");
  });

  it("preserves ordinary prose and backtick/tilde code fences", () => {
    const python =
      "Example:\n```python\npayload = {'tool_calls': [], 'text': 'literal'}\n```\nDone.";
    expect(stripAssistantToolBlocks(python)).toBe(python);
    const tilde = '~~~ts\nconst s = \'(tool_calls=[],"text":"x")\';\n~~~';
    expect(stripAssistantToolBlocks(tilde)).toBe(tilde);
    expect(stripAssistantToolBlocks("See (the notes) for details.")).toBe(
      "See (the notes) for details.",
    );
  });

  it("extracts only top-level text from incomplete wrappers and nested tool args", () => {
    expect(
      stripAssistantToolBlocks(
        'Sure. (tool_calls=[{"name":"write_text","arguments":{"text":"hello"}}',
      ),
    ).toBe("Sure.");
    expect(
      stripAssistantToolBlocks(
        'Sure. {"tool_calls":[{"content":"arg"}],"text":"Done."',
      ),
    ).toBe("Sure. Done.");
    expect(
      stripAssistantToolBlocks('Sure. (tool_calls=[],"text":"Done."'),
    ).toBe("Sure. Done.");
    expect(
      stripAssistantToolBlocks('Sure. {"tool_calls": [], "text": "Do'),
    ).toBe("Sure.");
  });

  it("strips singular bare wrappers, incomplete arrays and nested wrappers", () => {
    expect(stripAssistantToolBlocks('Done. tool_call=[{"id":"1"}]')).toBe(
      "Done.",
    );
    expect(stripAssistantToolBlocks('Done. tool_call=[{"id":"1"}')).toBe(
      "Done.",
    );
    expect(stripAssistantToolBlocks('Sure. [{"action":"x","args":{}}')).toBe(
      "Sure.",
    );
    expect(
      stripAssistantToolBlocks(
        '{"tool_calls": [], "text": "(tool_calls=[],\\"text\\":\\"Done.\\")"}',
      ),
    ).toBe("Done.");
  });

  it("strips artifacts from final transcript messages and streaming text", () => {
    useAssistantStore.getState().processEvent({
      type: "transcript",
      role: "assistant",
      is_final: true,
      turn_id: "t-artifact",
      text: 'Here you go. (tool_calls=[],"text":"Workbook ready.")',
    });
    let messages = useAssistantStore.getState().messages;
    expect(messages).toHaveLength(1);
    expect(messages[0].text).toBe("Here you go. Workbook ready.");

    useAssistantStore.getState().processEvent({
      type: "transcript",
      role: "assistant",
      is_final: true,
      turn_id: "t-artifact-only",
      text: "{'tool_calls': [], 'text': ''}",
    });
    expect(useAssistantStore.getState().messages).toHaveLength(1);

    useAssistantStore
      .getState()
      .setStreamingText('(tool_calls=[],"text":"Working');
    expect(useAssistantStore.getState().streamingText).toContain("tool_calls");
    useAssistantStore.getState().appendStreamingText(' on it.")');
    expect(useAssistantStore.getState().streamingText).toBe("Working on it.");
  });
});

describe("office_document tool_result summaries", () => {
  beforeEach(resetStore);

  it("reports added sheet name and workbook", () => {
    useAssistantStore.getState().processEvent({
      type: "tool_result",
      tool_id: "office_document",
      success: true,
      request_id: "req-office-1",
      duration_ms: 40,
      verdict: "done",
      result: {
        app: "excel",
        action: "add_sheet",
        detail: "added sheet 'Finance'",
        workbook: "Book1",
        sheet: "Finance",
        document: "",
      },
    });
    const text = useAssistantStore.getState().messages[0].text;
    expect(text).toBe(
      "Tool office_document: completed — added sheet 'Finance' in Book1",
    );
    expect(text).not.toContain("{");
  });

  it("reports written cells with workbook and sheet context", () => {
    const text = summarizeToolResult(
      {
        app: "excel",
        action: "write_cells",
        detail: "wrote 3 row(s) at A1",
        workbook: "Book1",
        sheet: "Finance",
      },
      "office_document",
    );
    expect(text).toBe("wrote 3 row(s) at A1 (Book1, Finance)");
  });

  it("reports saved and closed workbook info", () => {
    expect(
      summarizeToolResult(
        {
          app: "excel",
          action: "close_workbook",
          detail: "closed Book1",
          workbook: "Book1",
          closed: ["Book1"],
          saved: true,
        },
        "office_document",
      ),
    ).toBe("saved and closed Book1");
    expect(
      summarizeToolResult(
        {
          app: "excel",
          action: "close_workbook",
          workbook: "Book1",
          saved: false,
        },
        "office_document",
      ),
    ).toBe("closed Book1 (not saved)");
    expect(
      summarizeToolResult(
        {
          app: "excel",
          action: "close_workbook",
          detail: "closed Book1",
          workbook: "Book1",
          saved: "true",
        },
        "office_document",
      ),
    ).toBe("saved and closed Book1");
    expect(
      summarizeToolResult(
        {
          app: "excel",
          action: "close_workbook",
          workbook: "Book1",
          saved: "false",
        },
        "office_document",
      ),
    ).toBe("closed Book1 (not saved)");
    expect(
      summarizeToolResult(
        {
          app: "excel",
          action: "close_workbook",
          detail: "closed workbook(s): Book1",
          workbook: "Book1",
          closed: ["Book1"],
        },
        "office_document",
      ),
    ).toBe("closed workbook(s): Book1");
  });

  it("reports kept and closed workbooks for close_other_workbooks", () => {
    expect(
      summarizeToolResult(
        {
          app: "excel",
          action: "close_other_workbooks",
          kept: "Book1",
          closed: ["Book2", "Book3"],
          saved: false,
        },
        "office_document",
      ),
    ).toBe("kept Book1; closed Book2, Book3 (not saved)");
    expect(
      summarizeToolResult(
        {
          app: "excel",
          action: "close_other_workbooks",
          kept: "Book1",
          closed: ["Book2"],
          saved: "true",
        },
        "office_document",
      ),
    ).toBe("kept Book1; closed Book2 (saved)");
    expect(
      summarizeToolResult(
        {
          app: "excel",
          action: "close_other_workbooks",
          kept: "Book1",
          closed: ["Book2"],
        },
        "office_document",
      ),
    ).toBe("kept Book1; closed Book2");
    expect(
      summarizeToolResult(
        {
          app: "excel",
          action: "close_other_workbooks",
          detail: "kept workbook 'Book1' and closed 0 other workbook(s)",
          workbook: "Book1",
          kept: "Book1",
          closed: [],
          saved: false,
        },
        "office_document",
      ),
    ).toBe("kept Book1; no other workbooks open");
  });

  it("summarizes real OfficeControl workbook, sheet and range shapes", () => {
    expect(
      summarizeToolResult(
        {
          app: "excel",
          action: "select_workbook",
          detail: "selected workbook 'Book1'",
          workbook: "Book1",
          sheet: "Sheet1",
          active_sheet: "Sheet1",
        },
        "office_document",
      ),
    ).toBe("selected workbook 'Book1' (active sheet Sheet1)");
    expect(
      summarizeToolResult(
        {
          app: "excel",
          action: "list_sheets",
          detail: "workbook 'Book1' has 2 sheet(s)",
          workbook: "Book1",
          sheet: "Finance",
          sheets: ["Sheet1", "Finance"],
          active_sheet: "Finance",
        },
        "office_document",
      ),
    ).toBe("Book1 — 2 sheets: Sheet1, Finance");
    expect(
      summarizeToolResult(
        {
          app: "excel",
          action: "delete_sheet",
          detail: "deleted sheet 'Sheet2' from workbook 'Book1'",
          workbook: "Book1",
          sheet: "Sheet2",
        },
        "office_document",
      ),
    ).toBe("deleted sheet 'Sheet2' from workbook 'Book1'");
    expect(
      summarizeToolResult(
        {
          app: "excel",
          action: "format_range",
          detail: "formatted range 'A1:B2' on sheet 'Finance' (bold)",
          workbook: "Book1",
          sheet: "Finance",
        },
        "office_document",
      ),
    ).toBe("formatted range 'A1:B2' on sheet 'Finance' (bold) in Book1");
    expect(
      summarizeToolResult(
        {
          app: "word",
          action: "new_document",
          detail: "created a new document",
          document: "Document1",
        },
        "office_document",
      ),
    ).toBe("created a new document (Document1)");
  });

  it("lists workbooks and strips wrapper artifacts from detail", () => {
    expect(
      summarizeToolResult(
        {
          app: "excel",
          action: "list_workbooks",
          workbooks: [{ name: "Book1" }, { name: "Book2" }],
          active_workbook: "Book1",
        },
        "office_document",
      ),
    ).toBe("2 workbooks: Book1; Book2");
    expect(
      summarizeToolResult(
        {
          app: "excel",
          action: "add_sheet",
          detail: '(tool_calls=[],"text":"added sheet \'Data\'")',
          workbook: "Book1",
          sheet: "Data",
        },
        "office_document",
      ),
    ).toBe("added sheet 'Data' in Book1");
  });
});

describe("browser_control tool_result summaries", () => {
  it("summarizes search, open_url and tab actions", () => {
    expect(
      summarizeToolResult(
        {
          action: "search",
          query: "latest news",
          hostname: "www.google.com",
        },
        "browser_control",
      ),
    ).toBe("searched for latest news — www.google.com");
    expect(
      summarizeToolResult(
        {
          action: "open_url",
          detail: "opened new tab",
          hostname: "www.youtube.com",
          url: "https://www.youtube.com/",
        },
        "browser_control",
      ),
    ).toBe("opened new tab — www.youtube.com");
    expect(
      summarizeToolResult(
        { action: "new_tab", title: "Example Domain" },
        "browser_control",
      ),
    ).toBe("opened new tab: Example Domain");
  });

  it("summarizes scroll, click_link and read_page without raw JSON", () => {
    expect(
      summarizeToolResult(
        { action: "scroll", direction: "down", amount: 3 },
        "browser_control",
      ),
    ).toBe("scrolled down 3");
    expect(
      summarizeToolResult(
        { action: "click_link", text: "Sign in" },
        "browser_control",
      ),
    ).toBe("clicked Sign in");
    expect(
      summarizeToolResult(
        {
          action: "read_page",
          title: "Headlines",
          detail: '{"raw":"json"}',
        },
        "browser_control",
      ),
    ).toBe("read Headlines");
  });

  it("uses real BrowserControl result fields for click, tabs and read_page", () => {
    expect(
      summarizeToolResult(
        {
          action: "click_link",
          clicked: "Indian Cricket",
          role: "link",
          window: "Indian Cricket - Google Chrome",
          browser: "chrome",
          how: "click",
          count: 1,
        },
        "browser_control",
      ),
    ).toBe("clicked Indian Cricket");
    expect(
      summarizeToolResult(
        {
          action: "click_link",
          clicked: { name: "Indian Cricket" },
          window: "Google Chrome",
        },
        "browser_control",
      ),
    ).toBe("clicked Indian Cricket");
    expect(
      summarizeToolResult(
        {
          action: "select_tab",
          window: "Google Chrome",
          browser: "chrome",
          tab: 2,
          mode: "index",
          keys: "Ctrl+2",
          fire_and_forget: true,
        },
        "browser_control",
      ),
    ).toBe("selected tab 2");
    expect(
      summarizeToolResult(
        {
          action: "select_tab",
          window: "Indian Cricket - Google Chrome",
          browser: "chrome",
          tab: "Indian Cricket",
          mode: "title",
          role: "tab",
          how: "click",
          count: 1,
        },
        "browser_control",
      ),
    ).toBe("selected tab Indian Cricket");
    expect(
      summarizeToolResult(
        {
          action: "read_page",
          window: "Indian Cricket - Google Chrome",
          browser: "chrome",
          text: "India won the match.",
          characters: 20,
          truncated: false,
        },
        "browser_control",
      ),
    ).toBe("read Indian Cricket - Google Chrome — India won the match.");
    expect(
      summarizeToolResult(
        {
          action: "read_page",
          window: "Google Chrome",
          browser: "chrome",
          text: "",
          characters: 0,
          truncated: false,
        },
        "browser_control",
      ),
    ).toBe("read Google Chrome — no text found");
    expect(
      summarizeToolResult(
        {
          action: "new_tab",
          window: "Indian Cricket - Google Chrome",
          browser: "chrome",
          keys: "Ctrl+T",
          fire_and_forget: true,
        },
        "browser_control",
      ),
    ).toBe("opened a new tab — Indian Cricket - Google Chrome");
    expect(
      summarizeToolResult(
        {
          action: "open_url",
          url: "https://www.youtube.com/",
          hostname: "www.youtube.com",
          browser: "chrome",
          reused: true,
          new_tab: false,
          window_title: "YouTube",
          verified: true,
        },
        "browser_control",
      ),
    ).toBe("opened www.youtube.com");
  });
});
