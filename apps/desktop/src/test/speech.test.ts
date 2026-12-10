import { describe, expect, it } from "vitest";
import { splitForSpeech } from "../speech";

describe("speech is queued sentence by sentence", () => {
  it("splits a multi-sentence reply", () => {
    // A long news reply used to be queued as one utterance. Chrome never
    // reports progress for a single long utterance, so the stall watchdog
    // cancelled it after the first sentence was heard.
    expect(splitForSpeech("Here are the headlines. Second one. Third.")).toEqual(
      ["Here are the headlines.", "Second one.", "Third."],
    );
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
});
