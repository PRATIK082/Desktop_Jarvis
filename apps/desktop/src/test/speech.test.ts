import { describe, expect, it } from "vitest";
import {
  SPEECH_MAX_CHUNK_CHARS,
  sanitizeSpeechText,
  splitForSpeech,
  stableSpeechPrefix,
} from "../speech";

describe("speech is queued sentence by sentence", () => {
  it("splits a multi-sentence reply", () => {
    // A long news reply used to be queued as one utterance. Chrome never
    // reports progress for a single long utterance, so the stall watchdog
    // cancelled it after the first sentence was heard.
    expect(
      splitForSpeech("Here are the headlines. Second one. Third."),
    ).toEqual(["Here are the headlines.", "Second one.", "Third."]);
  });

  it("keeps a single sentence intact", () => {
    expect(splitForSpeech("Excel launched and verified running.")).toEqual([
      "Excel launched and verified running.",
    ]);
  });

  it("drops empty and whitespace-only input", () => {
    expect(splitForSpeech("")).toEqual([]);
    expect(splitForSpeech("   \n\n  ")).toEqual([]);
  });

  it("splits on newlines without emitting empty chunks", () => {
    expect(splitForSpeech("First line\n\nSecond line\n")).toEqual([
      "First line",
      "Second line",
    ]);
  });

  it("does not split decimals, URLs or abbreviations mid-sentence", () => {
    expect(splitForSpeech("Version 3.14 is out at example.com today.")).toEqual(
      ["Version 3.14 is out at example.com today."],
    );
    expect(splitForSpeech("Dr. Smith met J. Doe at 4 p.m. today.")).toEqual([
      "Dr. Smith met J. Doe at 4 p.m. today.",
    ]);
  });

  it("keeps closing quotes with the sentence they close", () => {
    expect(splitForSpeech('He said "Hello." Then left.')).toEqual([
      'He said "Hello."',
      "Then left.",
    ]);
  });

  it("keeps ellipsis runs with their sentence", () => {
    expect(splitForSpeech("Wait... what happened?")).toEqual([
      "Wait...",
      "what happened?",
    ]);
    expect(splitForSpeech("Hi!How are you?")).toEqual(["Hi!", "How are you?"]);
  });

  it("chunks a long sentence so one utterance cannot hang the synth", () => {
    const sentence = `Start ${Array.from(
      { length: 120 },
      (_, i) => `word${i}`,
    ).join(" ")}.`;
    expect(sentence.length).toBeGreaterThan(SPEECH_MAX_CHUNK_CHARS * 2);
    const chunks = splitForSpeech(sentence);
    expect(chunks.length).toBeGreaterThan(1);
    for (const chunk of chunks) {
      expect(chunk.length).toBeLessThanOrEqual(SPEECH_MAX_CHUNK_CHARS);
      expect(chunk.length).toBeGreaterThan(0);
    }
    expect(chunks.join(" ")).toBe(sentence);
  });

  it("hard-cuts an unbroken token that exceeds the chunk limit", () => {
    const unbroken = "x".repeat(SPEECH_MAX_CHUNK_CHARS * 2 + 5);
    const chunks = splitForSpeech(unbroken);
    expect(chunks).toHaveLength(3);
    for (const chunk of chunks) {
      expect(chunk.length).toBeLessThanOrEqual(SPEECH_MAX_CHUNK_CHARS);
    }
    expect(chunks.join("")).toBe(unbroken);
  });
});

describe("speech sanitization strips tool JSON before speaking", () => {
  it("removes fenced json pseudo tool blocks and thinking tags", () => {
    const reply = `<${"think"}>private plan</${"think"}>Here are the headlines:
\`\`\`json
{"action":"get_top_news","args":{"query":"India"}}
\`\`\``;
    expect(sanitizeSpeechText(reply)).toBe("Here are the headlines:");
  });

  it("removes unfenced pseudo tool calls while keeping spoken prose", () => {
    expect(
      sanitizeSpeechText(
        'Opening Excel now. {"action":"open_application","args":{"application":"Excel"}}',
      ),
    ).toBe("Opening Excel now.");
  });

  it("keeps ordinary prose and non-tool fenced code", () => {
    expect(sanitizeSpeechText("Plain answer.")).toBe("Plain answer.");
  });

  it("strips tool_calls wrappers and speaks only the inner text", () => {
    expect(
      sanitizeSpeechText('Sure. (tool_calls=[],"text":"Saved Book1.")'),
    ).toBe("Sure. Saved Book1.");
    expect(
      sanitizeSpeechText(
        "{'tool_calls': [], 'text': 'Opened the Finance sheet.'}",
      ),
    ).toBe("Opened the Finance sheet.");
    expect(sanitizeSpeechText('{"tool_calls": [], "text": "All set."}')).toBe(
      "All set.",
    );
  });
});

describe("streaming speech holds incomplete tool JSON", () => {
  it("withholds an unfinished JSON tail until the next chunks arrive", () => {
    const first = 'Opening Excel now. {"action":"open_app';
    expect(stableSpeechPrefix(first)).toBe("Opening Excel now.");

    const second = `${first}lication","args":{"application":"Excel"}}`;
    expect(stableSpeechPrefix(second)).toBe("Opening Excel now.");
  });

  it("keeps split fenced json out of the sanitized prefix", () => {
    const part1 = "Done.\n```json";
    expect(sanitizeSpeechText(part1)).toBe("Done.");
    const part2 = part1 + '\n{"tool":"get_top_news","arguments":{}}\n```';
    expect(sanitizeSpeechText(part2)).toBe("Done.");
  });

  it("strips tilde json and plain tilde pseudo tool fences", () => {
    expect(
      sanitizeSpeechText(
        'Here are the headlines.\n~~~json\n{"action":"get_top_news","args":{}}\n~~~',
      ),
    ).toBe("Here are the headlines.");
    expect(
      sanitizeSpeechText(
        'Opening Excel.\n~~~\n{"action":"open_application","args":{"application":"Excel"}}\n~~~',
      ),
    ).toBe("Opening Excel.");
  });

  it("holds incomplete parenthesized and Python dict artifacts", () => {
    expect(stableSpeechPrefix('Opening Excel. (tool_calls=[],"text":"Do')).toBe(
      "Opening Excel.",
    );
    expect(
      stableSpeechPrefix('Opening Excel. (tool_calls=[],"text":"Done.")'),
    ).toBe("Opening Excel. Done.");
    expect(
      stableSpeechPrefix('Opening Excel. (tool_calls=[],"text":"Done."'),
    ).toBe("Opening Excel. Done.");
    expect(
      stableSpeechPrefix(
        'Opening Excel. (tool_calls=[{"name":"write_text","arguments":{"text":"hello"}}',
      ),
    ).toBe("Opening Excel.");
    expect(
      stableSpeechPrefix("Opening Excel. {'tool_calls': [], 'text': 'Do"),
    ).toBe("Opening Excel.");
    expect(
      stableSpeechPrefix("Opening Excel. {'tool_calls': [], 'text': 'Done.'}"),
    ).toBe("Opening Excel. Done.");
    expect(stableSpeechPrefix('Opening Excel. [{"action":"x","args":{}}')).toBe(
      "Opening Excel.",
    );
  });

  it("holds partial and unterminated tilde fences during streaming", () => {
    expect(stableSpeechPrefix("Here are the headlines.\n~~")).toBe(
      "Here are the headlines.",
    );
    expect(stableSpeechPrefix("Here are the headlines.\n~~~")).toBe(
      "Here are the headlines.",
    );
    expect(
      stableSpeechPrefix(
        'Here are the headlines.\n~~~json\n{"action":"get_top_news"',
      ),
    ).toBe("Here are the headlines.");
    expect(
      stableSpeechPrefix(
        'Here are the headlines.\n~~~json\n{"action":"get_top_news","args":{}}\n~~~',
      ),
    ).toBe("Here are the headlines.");
  });
});
