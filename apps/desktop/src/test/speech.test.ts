import { describe, expect, it } from "vitest";
import { SPEECH_MAX_CHUNK_CHARS, splitForSpeech } from "../speech";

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
