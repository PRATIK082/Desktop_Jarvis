import { describe, expect, it } from "vitest";
import { isChatCapableModel } from "../models";

describe("model picker never offers a non-chat model", () => {
  it("accepts the models that can hold a conversation", () => {
    expect(isChatCapableModel("qwen2.5:3b")).toBe(true);
    expect(isChatCapableModel("qwen3:14b")).toBe(true);
  });

  it("rejects audio, vision and embedding models", () => {
    // Selecting lfm3-audio as the chat model produced a bare verdict word
    // ("Done") or a planning trace instead of an answer, and the sidecar now
    // returns HTTP 400, so the picker must not offer the button at all.
    expect(isChatCapableModel("lfm3-audio:latest")).toBe(false);
    expect(isChatCapableModel("lfm3-omni:latest")).toBe(false);
    expect(isChatCapableModel("qwen3-vl:8b")).toBe(false);
    expect(isChatCapableModel("nomic-embed-text:latest")).toBe(false);
  });
});
