import { describe, it, expect, beforeEach } from "vitest";
import {
  useAssistantStore,
  isCaptureVoiceState,
  isSpeechVoiceState,
  resolveVoiceState,
  shouldPublishVoiceStatus,
  voiceStateMicOpen,
  voiceStateTimeout,
  VOICE_STATE_TIMEOUTS,
  type VoiceState,
} from "@/stores/assistant";
import { isEchoOfReply, selectCaptureTarget } from "@/components/layout/Layout";

describe("voice state transitions", () => {
  it("classifies capture and speech states", () => {
    expect(isCaptureVoiceState("arming")).toBe(true);
    expect(isCaptureVoiceState("listening")).toBe(true);
    expect(isCaptureVoiceState("capturing")).toBe(true);
    expect(isCaptureVoiceState("transcribing")).toBe(true);
    expect(isCaptureVoiceState("speaking")).toBe(false);
    expect(isCaptureVoiceState("off")).toBe(false);
    expect(isSpeechVoiceState("speaking")).toBe(true);
    expect(isSpeechVoiceState("thinking")).toBe(true);
    expect(isSpeechVoiceState("listening")).toBe(false);
  });

  it("keeps the mic-open mirror truthful", () => {
    expect(voiceStateMicOpen("arming")).toBe(false);
    expect(voiceStateMicOpen("listening")).toBe(true);
    expect(voiceStateMicOpen("capturing")).toBe(true);
    expect(voiceStateMicOpen("transcribing")).toBe(false);
    expect(voiceStateMicOpen("speaking")).toBe(false);
  });

  it("is a no-op for an identical transition", () => {
    expect(resolveVoiceState("listening", "listening", "capture")).toBe(
      "listening",
    );
  });

  it("lets capture take the UI from speaking (barge-in)", () => {
    expect(resolveVoiceState("speaking", "capturing", "capture")).toBe(
      "capturing",
    );
  });

  it("never lets speech clobber an in-flight capture", () => {
    for (const current of [
      "arming",
      "capturing",
      "transcribing",
    ] satisfies VoiceState[]) {
      expect(resolveVoiceState(current, "speaking", "speech")).toBe(current);
      expect(resolveVoiceState(current, "off", "speech")).toBe(current);
    }
  });

  it("lets speech start and settle while hands-free waits", () => {
    expect(resolveVoiceState("listening", "speaking", "speech")).toBe(
      "speaking",
    );
    expect(resolveVoiceState("speaking", "off", "speech")).toBe("off");
  });

  it("does not clear steady listening when TTS settles", () => {
    // Hands-free listening stays listening: the mic is genuinely still open.
    expect(resolveVoiceState("listening", "off", "speech")).toBe("listening");
    // …but the capture pipeline can still turn it off explicitly.
    expect(resolveVoiceState("listening", "off", "capture")).toBe("off");
  });
});

describe("voice state hard timeouts", () => {
  it("times out arming after 5s", () => {
    expect(VOICE_STATE_TIMEOUTS.arming).toBe(5_000);
    expect(voiceStateTimeout("arming", 1000, 1000 + 4_999).kind).toBe("none");
    expect(voiceStateTimeout("arming", 1000, 1000 + 5_000)).toEqual({
      kind: "off",
      reason: "state=arming heldMs=5000",
    });
  });

  it("force-stops a clip stuck in capturing after 20s", () => {
    expect(VOICE_STATE_TIMEOUTS.capturing).toBe(20_000);
    expect(voiceStateTimeout("capturing", 0, 19_999).kind).toBe("none");
    expect(voiceStateTimeout("capturing", 0, 20_000)).toEqual({
      kind: "force_stop",
      next: "transcribing",
      reason: "state=capturing heldMs=20000",
    });
  });

  it("surfaces an error when thinking exceeds 90s", () => {
    expect(VOICE_STATE_TIMEOUTS.thinking).toBe(90_000);
    expect(voiceStateTimeout("thinking", 0, 89_999).kind).toBe("none");
    const action = voiceStateTimeout("thinking", 0, 90_000);
    expect(action.kind).toBe("error");
    if (action.kind === "error") {
      expect(action.next).toBe("off");
      expect(action.code).toBe("voice_state_timeout");
      expect(action.message).toMatch(/90s/);
    }
  });

  it("never times out steady listening, speaking or off", () => {
    for (const state of [
      "off",
      "listening",
      "speaking",
    ] satisfies VoiceState[]) {
      expect(voiceStateTimeout(state, 0, 10 * 60_000).kind).toBe("none");
    }
  });
});

describe("store: voiceState is the single source of truth", () => {
  beforeEach(() => {
    useAssistantStore.setState({
      voiceState: "off",
      voiceStateEnteredAt: 0,
      voiceStateSource: null,
      micListening: false,
      voiceStatus: null,
      voiceStatusAt: 0,
      lastSpokenReply: "",
    });
  });

  it("keeps micListening derived from voiceState", () => {
    const { setVoiceState } = useAssistantStore.getState();
    setVoiceState("listening", "capture");
    expect(useAssistantStore.getState().voiceState).toBe("listening");
    expect(useAssistantStore.getState().micListening).toBe(true);
    setVoiceState("transcribing", "capture");
    expect(useAssistantStore.getState().micListening).toBe(false);
    setVoiceState("off", "capture");
    expect(useAssistantStore.getState().voiceState).toBe("off");
    expect(useAssistantStore.getState().micListening).toBe(false);
  });

  it("records when a new state was entered", () => {
    const before = Date.now();
    useAssistantStore.getState().setVoiceState("arming", "capture");
    const enteredAt = useAssistantStore.getState().voiceStateEnteredAt;
    expect(enteredAt).toBeGreaterThanOrEqual(before);
    const again = useAssistantStore.getState().voiceStateEnteredAt;
    // Same-state writes must not reset the timeout clock.
    useAssistantStore.getState().setVoiceState("arming", "capture");
    expect(useAssistantStore.getState().voiceStateEnteredAt).toBe(again);
  });

  it("keeps the legacy micListening setter for compatibility", () => {
    useAssistantStore.getState().setMicListening(true);
    expect(useAssistantStore.getState().micListening).toBe(true);
  });
});

describe("voice status debounce", () => {
  it("suppresses identical and rapid messages", () => {
    expect(shouldPublishVoiceStatus(null, 0, "heard nothing", 1000)).toBe(true);
    expect(
      shouldPublishVoiceStatus("heard nothing", 1000, "heard nothing", 2000),
    ).toBe(false);
    expect(
      shouldPublishVoiceStatus("heard nothing", 1000, "mic busy", 2000),
    ).toBe(false);
    expect(
      shouldPublishVoiceStatus("heard nothing", 1000, "mic busy", 6000),
    ).toBe(true);
  });

  it("always allows a clear", () => {
    expect(shouldPublishVoiceStatus(null, 0, null, 1)).toBe(false);
    expect(shouldPublishVoiceStatus("x", 0, null, 1)).toBe(true);
  });
});

describe("capture target selection", () => {
  it("push-to-talk auto-sends by default", () => {
    expect(
      selectCaptureTarget({
        handsFree: false,
        bargeIn: false,
        dictationMode: false,
      }),
    ).toBe("send");
  });

  it("dictation inserts instead of sending", () => {
    expect(
      selectCaptureTarget({
        handsFree: false,
        bargeIn: false,
        dictationMode: true,
      }),
    ).toBe("insert");
  });

  it("hands-free always sends, even with dictation enabled", () => {
    expect(
      selectCaptureTarget({
        handsFree: true,
        bargeIn: false,
        dictationMode: true,
      }),
    ).toBe("send");
  });

  it("a barge-in clip always sends", () => {
    expect(
      selectCaptureTarget({
        handsFree: false,
        bargeIn: true,
        dictationMode: true,
      }),
    ).toBe("send");
    expect(
      selectCaptureTarget({
        handsFree: true,
        bargeIn: true,
        dictationMode: true,
      }),
    ).toBe("send");
  });
});

describe("echo similarity guard", () => {
  const reply =
    "I have opened the browser and searched for the latest weather forecast for you.";

  it("drops a transcript that is the spoken reply", () => {
    expect(isEchoOfReply(reply, reply)).toBe(true);
    expect(isEchoOfReply(reply.toUpperCase(), reply)).toBe(true);
  });

  it("drops a partial (>=60% length) capture of the reply", () => {
    const partial =
      "I have opened the browser and searched for the latest weather forecast";
    expect(partial.length / reply.length).toBeGreaterThanOrEqual(0.6);
    expect(isEchoOfReply(partial, reply)).toBe(true);
  });

  it("keeps a genuine new sentence", () => {
    expect(isEchoOfReply("what is the capital of France", reply)).toBe(false);
  });

  it("keeps a near-identical paraphrase", () => {
    expect(
      isEchoOfReply("could you open the browser and search the weather", reply),
    ).toBe(false);
  });

  it("treats empty text as non-echo", () => {
    expect(isEchoOfReply("", reply)).toBe(false);
    expect(isEchoOfReply(reply, "")).toBe(false);
  });
});
