import { afterEach, describe, expect, it } from "vitest";
import { act, createElement } from "react";
import { createRoot } from "react-dom/client";
import { useAssistantStore } from "@/stores/assistant";
import {
  ECHO_STUCK_BUSY_MS,
  ECHO_STUCK_SETTLED_MS,
  HANDS_FREE_ABANDON_MS,
  HANDS_FREE_SILENCE_STOP_MS,
  SPEECH_SETTLE_COOLDOWN_MS,
  isEchoUnsafe,
  resetEchoBusyClock,
} from "@/components/layout/Layout";
import { VoiceOrb } from "@/components/voice/VoiceOrb";
import {
  VOICE_STATUS_REPEAT_MS,
  interimVoiceFeedback,
  shouldPublishRepeatedStatus,
} from "@/components/voice/voiceFeedback";
import { SpeechTurnController } from "@/components/voice/speechTurn";
import { sanitizeSpeechText } from "@/speech";

(
  globalThis as { IS_REACT_ACT_ENVIRONMENT?: boolean }
).IS_REACT_ACT_ENVIRONMENT = true;

function mount(element: ReturnType<typeof createElement>) {
  const container = document.createElement("div");
  document.body.appendChild(container);
  const root = createRoot(container);
  act(() => {
    root.render(element);
  });
  return {
    container,
    unmount: () => {
      act(() => {
        root.unmount();
      });
      container.remove();
    },
  };
}

describe("interim voice feedback", () => {
  it("appears immediately for each active pipeline state and clears when idle", () => {
    expect(
      interimVoiceFeedback({ voiceState: "off", state: "idle" }),
    ).toBeNull();
    expect(interimVoiceFeedback({ voiceState: "arming", state: "idle" })).toBe(
      "Listening…",
    );
    expect(
      interimVoiceFeedback({ voiceState: "capturing", state: "idle" }),
    ).toBe("Listening…");
    expect(
      interimVoiceFeedback({ voiceState: "listening", state: "idle" }),
    ).toBe("Listening…");
    expect(
      interimVoiceFeedback({ voiceState: "transcribing", state: "idle" }),
    ).toBe("Transcribing…");
    expect(
      interimVoiceFeedback({ voiceState: "thinking", state: "idle" }),
    ).toBe("Thinking…");
    expect(
      interimVoiceFeedback({ voiceState: "speaking", state: "idle" }),
    ).toBe("Speaking…");
    expect(
      interimVoiceFeedback({ voiceState: "off", state: "idle" }),
    ).toBeNull();
  });

  it("keeps thinking visible while hands-free capture keeps listening", () => {
    // In full duplex voiceState can be capturing/listening while the model is
    // working; the interim status must still say Thinking.
    expect(
      interimVoiceFeedback({ voiceState: "capturing", state: "thinking" }),
    ).toBe("Thinking…");
    expect(
      interimVoiceFeedback({ voiceState: "listening", state: "executing" }),
    ).toBe("Thinking…");
    expect(
      interimVoiceFeedback({ voiceState: "listening", state: "thinking" }),
    ).toBe("Thinking…");
  });

  it("stays silent while muted or in an error state", () => {
    expect(
      interimVoiceFeedback({
        voiceState: "speaking",
        state: "idle",
        muted: true,
      }),
    ).toBeNull();
    expect(
      interimVoiceFeedback({ voiceState: "listening", state: "error" }),
    ).toBeNull();
  });
});

describe("voice status repeat suppression", () => {
  it("publishes a message once, then suppresses identical repeats", () => {
    const first = {
      text: "Ignored background noise — still listening.",
      at: 1000,
    };
    expect(shouldPublishRepeatedStatus(null, first.text, 1000)).toBe(true);
    expect(shouldPublishRepeatedStatus(first, first.text, 1000 + 500)).toBe(
      false,
    );
    expect(
      shouldPublishRepeatedStatus(
        first,
        first.text,
        1000 + VOICE_STATUS_REPEAT_MS - 1,
      ),
    ).toBe(false);
    expect(
      shouldPublishRepeatedStatus(
        first,
        first.text,
        1000 + VOICE_STATUS_REPEAT_MS,
      ),
    ).toBe(true);
  });

  it("lets a different message through immediately", () => {
    const last = { text: "still listening", at: 1000 };
    expect(
      shouldPublishRepeatedStatus(last, "Ignored my own reply", 1100),
    ).toBe(true);
    expect(shouldPublishRepeatedStatus(last, "", 1100)).toBe(false);
  });
});

describe("responsive voice thresholds", () => {
  afterEach(() => {
    delete (window as unknown as { speechSynthesis?: unknown }).speechSynthesis;
    resetEchoBusyClock();
  });

  it("keeps speech settle and stuck-echo recovery short", () => {
    expect(SPEECH_SETTLE_COOLDOWN_MS).toBeLessThanOrEqual(350);
    expect(ECHO_STUCK_BUSY_MS).toBeLessThanOrEqual(10_000);
    expect(ECHO_STUCK_SETTLED_MS).toBeLessThanOrEqual(5_000);
  });

  it("ends a hands-free clip promptly without cutting 1.5s pauses", () => {
    expect(HANDS_FREE_SILENCE_STOP_MS).toBeGreaterThan(1_500);
    expect(HANDS_FREE_SILENCE_STOP_MS).toBeLessThanOrEqual(1_800);
    expect(HANDS_FREE_ABANDON_MS).toBeLessThanOrEqual(4_000);
    expect(HANDS_FREE_ABANDON_MS).toBeGreaterThan(2_500);
  });

  it("unblocks a busy synth with a stale settle timestamp", () => {
    (window as unknown as { speechSynthesis: unknown }).speechSynthesis = {
      speaking: true,
      pending: false,
    };
    useAssistantStore.setState({
      speechSettledAt: 1_000_000,
      speechCancelled: false,
    });
    resetEchoBusyClock();
    expect(isEchoUnsafe(1_000_000 + ECHO_STUCK_SETTLED_MS - 1)).toBe(true);
    expect(isEchoUnsafe(1_000_000 + ECHO_STUCK_SETTLED_MS + 1)).toBe(false);
  });
});

describe("speech turn controller: one reply spoken once", () => {
  it("queues streamed sentences once, flushes the tail, and ignores duplicates", () => {
    const controller = new SpeechTurnController();
    const first = controller.feed("Hello there. How ");
    expect(first.fresh).toBe(true);
    expect(first.chunk).toBe("Hello there.");
    const second = controller.feed("are you?");
    expect(second.fresh).toBe(true);
    expect(second.chunk).toBe("How are you?");

    const finish = controller.finish("Hello there. How are you?");
    expect(finish.duplicate).toBe(false);
    expect(finish.tail).toBe("");
    expect(finish.fallbackFull).toBeNull();
    expect(finish.cleanFull).toBe("Hello there. How are you?");

    // A duplicate final transcript for the same turn must not speak again.
    const duplicate = controller.finish("Hello there. How are you?");
    expect(duplicate.duplicate).toBe(true);
    expect(duplicate.tail).toBe("");
    expect(duplicate.fallbackFull).toBeNull();

    // Late stream chunks after the final are ignored until the next turn.
    expect(controller.feed("Late duplicate.")).toEqual({
      fresh: false,
      chunk: null,
    });

    // The next user turn resets the guard and can speak the same reply again.
    controller.resetTurn();
    const next = controller.finish("Hello there. How are you?");
    expect(next.duplicate).toBe(false);
    expect(next.fallbackFull).toBe("Hello there. How are you?");
  });

  it("flushes a partial tail that never reached sentence punctuation", () => {
    const controller = new SpeechTurnController();
    expect(controller.feed("Partial sentence")).toEqual({
      fresh: true,
      chunk: null,
    });
    const finish = controller.finish("Partial sentence");
    expect(finish.duplicate).toBe(false);
    expect(finish.tail).toBe("Partial sentence");
    expect(finish.fallbackFull).toBeNull();
  });

  it("sanitizes the fallback and streamed text through the speech hooks", () => {
    const controller = new SpeechTurnController();
    const reply =
      'Opening Excel now. {"action":"open_application","args":{"application":"Excel"}}';
    const finish = controller.finish(reply);
    expect(finish.duplicate).toBe(false);
    expect(finish.fallbackFull).toBe(sanitizeSpeechText(reply));
    expect(finish.fallbackFull).toBe("Opening Excel now.");
    expect(finish.fallbackFull).not.toContain('"action"');

    controller.resetTurn();
    const part1 = controller.feed('Opening Excel now. {"action":"open_app');
    expect(part1.chunk).toBe("Opening Excel now.");
    controller.feed('lication","args":{"application":"Excel"}}');
    const streamedFinish = controller.finish(reply);
    expect(streamedFinish.tail).toBe("");
    expect(streamedFinish.fallbackFull).toBeNull();
    expect(streamedFinish.cleanFull).toBe("Opening Excel now.");
  });

  it("suppresses the rest of a stopped turn until the next turn resets", () => {
    const controller = new SpeechTurnController();
    controller.feed("Starting to spe");
    controller.suppressUntilNextTurn();
    const suppressed = controller.finish("Starting to speak.");
    expect(suppressed.duplicate).toBe(true);
    expect(controller.feed("more text.")).toEqual({
      fresh: false,
      chunk: null,
    });
    controller.resetTurn();
    const next = controller.finish("Starting to speak.");
    expect(next.duplicate).toBe(false);
    expect(next.fallbackFull).toBe("Starting to speak.");
  });
});

describe("VoiceOrb interim feedback", () => {
  afterEach(() => {
    useAssistantStore.setState({
      state: "idle",
      voiceState: "off",
      voiceStatus: null,
      audioLevel: 0,
      reducedMotion: true,
    });
  });

  it("shows listening feedback immediately and clears when idle", () => {
    useAssistantStore.setState({
      state: "idle",
      voiceState: "listening",
      voiceStatus: null,
    });
    const view = mount(createElement(VoiceOrb));
    expect(view.container.innerHTML).toContain("Listening…");
    act(() => {
      useAssistantStore.getState().setVoiceState("off", "capture");
    });
    expect(view.container.innerHTML).not.toContain("Listening…");
    view.unmount();
  });

  it("shows thinking feedback even while hands-free capture is listening", () => {
    useAssistantStore.setState({
      state: "thinking",
      voiceState: "capturing",
      voiceStatus: null,
    });
    const view = mount(createElement(VoiceOrb));
    const html = view.container.innerHTML;
    expect(html).toContain("Generating reply…");
    expect(html).toContain('aria-busy="true"');
    view.unmount();
  });
});
