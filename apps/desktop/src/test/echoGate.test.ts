import { describe, it, expect, beforeEach, afterEach } from "vitest";
import { useAssistantStore } from "@/stores/assistant";
import {
  BARGE_IN_FRAMES,
  BARGE_IN_RMS,
  BROWSER_STT_DRIVES_HANDS_FREE,
  ECHO_STUCK_BUSY_MS,
  HANDS_FREE_AUTO_SUBMIT_MODE,
  HANDS_FREE_MAX_PARK_RETRIES,
  HANDS_FREE_MIN_VOICED_MS,
  HANDS_FREE_NO_SPEECH_MS,
  HANDS_FREE_QUIET_PEAK_RMS,
  HANDS_FREE_SILENCE_STOP_MS,
  MIC_BARGE_IN_ENABLED,
  SPEECH_SETTLE_COOLDOWN_MS,
  handsFreeClipAccepted,
  handsFreeKickAction,
  handsFreeShouldForceKick,
  handsFreeVadFrame,
  initialHandsFreeVadState,
  isEchoUnsafe,
  isSpeechSynthesisBusy,
  micButtonListening,
  resetEchoBusyClock,
} from "@/components/layout/Layout";

// jsdom has no speechSynthesis: stub it per test.
function setSynth(speaking: boolean, pending: boolean) {
  (window as unknown as { speechSynthesis: unknown }).speechSynthesis = {
    speaking,
    pending,
  };
}

describe("echo hard-gate", () => {
  beforeEach(() => {
    useAssistantStore.setState({ speechSettledAt: 0 });
  });

  afterEach(() => {
    delete (window as unknown as { speechSynthesis?: unknown }).speechSynthesis;
  });

  it("is busy while the synthesizer speaks or has utterances pending", () => {
    setSynth(true, false);
    expect(isSpeechSynthesisBusy()).toBe(true);
    expect(isEchoUnsafe()).toBe(true); // speaking, speech never settled

    setSynth(false, true);
    expect(isSpeechSynthesisBusy()).toBe(true);
    expect(isEchoUnsafe()).toBe(true); // queued sentence between utterances
  });

  it("is safe when no speech was ever queued and the synth is idle", () => {
    setSynth(false, false);
    expect(isEchoUnsafe()).toBe(false);
  });

  it("blocks during the ~700ms cooldown after speech settles", () => {
    setSynth(false, false);
    const settledAt = Date.now();
    useAssistantStore.setState({ speechSettledAt: settledAt });
    expect(isEchoUnsafe(settledAt + SPEECH_SETTLE_COOLDOWN_MS - 1)).toBe(true);
    expect(isEchoUnsafe(settledAt + SPEECH_SETTLE_COOLDOWN_MS)).toBe(false);
  });

  it("trusts the settle timestamp over a stuck speaking flag after cancel", () => {
    // Chrome leaves speaking=true after cancel(); the timestamp is
    // authoritative once speech has settled and was explicitly cancelled.
    setSynth(true, false);
    useAssistantStore.setState({
      speechSettledAt: Date.now() - 5 * SPEECH_SETTLE_COOLDOWN_MS,
      speechCancelled: true,
    });
    expect(isEchoUnsafe()).toBe(false);
  });

  it("blocks a busy synth even when a settle timestamp exists and no cancel happened", () => {
    // The safety net used to stamp speechSettledAt after 10s while TTS was
    // still live, opening the mic over JARVIS's own voice.
    setSynth(true, false);
    useAssistantStore.setState({
      speechSettledAt: Date.now(),
      speechCancelled: false,
    });
    expect(isEchoUnsafe()).toBe(true);
  });

  it("re-blocks the moment new speech starts (settledAt reset to 0)", () => {
    setSynth(true, false);
    useAssistantStore.setState({
      speechSettledAt: Date.now() - 5 * SPEECH_SETTLE_COOLDOWN_MS,
      speechCancelled: true,
    });
    expect(isEchoUnsafe()).toBe(false);
    useAssistantStore.setState({ speechSettledAt: 0 });
    expect(isEchoUnsafe()).toBe(true);
  });
});

describe("hands-free VAD frame rule", () => {
  it("accumulates cumulative voiced milliseconds", () => {
    let vad = initialHandsFreeVadState();
    for (let i = 0; i < 8; i++) {
      const out = handsFreeVadFrame(vad, 0.05);
      expect(out.action).toBe("continue");
      vad = out.state;
    }
    expect(vad.voicedMs).toBe(800);
    expect(vad.heardSpeech).toBe(true);
    expect(handsFreeClipAccepted(vad.voicedMs, true, false)).toBe(true);
  });

  it("a short blip never reaches the voiced minimum", () => {
    let vad = initialHandsFreeVadState();
    vad = handsFreeVadFrame(vad, 0.05).state; // 100ms of speech
    for (let i = 0; i < 12; i++) {
      // trailing silence stops the clip at ~1.2s
      const out = handsFreeVadFrame(vad, 0);
      if (out.action === "stop") {
        vad = out.state;
        break;
      }
      vad = out.state;
    }
    expect(vad.voicedMs).toBe(100);
    expect(handsFreeClipAccepted(vad.voicedMs, true, false)).toBe(false);
  });

  it("stops after speech followed by a full pause", () => {
    let vad = initialHandsFreeVadState();
    for (let i = 0; i < 8; i += 1) {
      vad = handsFreeVadFrame(vad, 0.05).state;
    }
    let action: "continue" | "stop" | "discard" = "continue";
    for (let i = 0; i < 30 && action === "continue"; i++) {
      const out = handsFreeVadFrame(vad, 0);
      action = out.action;
      vad = out.state;
    }
    expect(action).toBe("stop");
    expect(vad.silenceMs).toBeGreaterThanOrEqual(HANDS_FREE_SILENCE_STOP_MS);
  });

  it("does not cut the user off during a natural mid-sentence pause", () => {
    // Speaking pauses of 1.2-1.5s are normal; the old 1200ms stop fired
    // mid-sentence and answered a half-finished question.
    let vad = initialHandsFreeVadState();
    for (let i = 0; i < 10; i += 1) {
      vad = handsFreeVadFrame(vad, 0.05).state;
    }
    let action: "continue" | "stop" | "discard" = "continue";
    for (let i = 0; i < 15 && action === "continue"; i++) {
      const out = handsFreeVadFrame(vad, 0);
      action = out.action;
      vad = out.state;
    }
    expect(action).toBe("continue"); // 1.5s of silence must not end the clip
    // Resuming speech continues the same clip.
    const resumed = handsFreeVadFrame(vad, 0.05);
    expect(resumed.action).toBe("continue");
    expect(resumed.state.voicedMs).toBe(1100);
    expect(resumed.state.silenceMs).toBe(0);
  });

  it("keeps listening instead of ending a clip too short to accept", () => {
    // Ending here would produce a clip below the voiced minimum, which the
    // acceptance rule throws away — guaranteeing a lost turn.
    let vad = handsFreeVadFrame(initialHandsFreeVadState(), 0.05).state; // 100ms
    let action: "continue" | "stop" | "discard" = "continue";
    for (let i = 0; i < 25 && action === "continue"; i++) {
      const out = handsFreeVadFrame(vad, 0);
      action = out.action;
      vad = out.state;
    }
    expect(vad.voicedMs).toBeLessThan(HANDS_FREE_MIN_VOICED_MS);
    expect(action).toBe("continue");
  });

  it("discards a silent window instead of submitting it", () => {
    let vad = initialHandsFreeVadState();
    let action: "continue" | "stop" | "discard" = "continue";
    for (let i = 0; i < 100 && action === "continue"; i++) {
      const out = handsFreeVadFrame(vad, 0);
      action = out.action;
      vad = out.state;
    }
    expect(action).toBe("discard");
    expect(vad.noSpeechMs).toBeGreaterThanOrEqual(HANDS_FREE_NO_SPEECH_MS);
    expect(vad.peakRms).toBeLessThan(HANDS_FREE_QUIET_PEAK_RMS);
  });

  it("discards room tone instead of submitting a silent clip", () => {
    // Real logs showed 20s clips of room tone at RMS 0.0022-0.0033 being
    // submitted to STT on every cycle (it always came back empty).
    let vad = initialHandsFreeVadState();
    let action: "continue" | "stop" | "discard" = "continue";
    for (let i = 0; i < 100 && action === "continue"; i++) {
      const out = handsFreeVadFrame(vad, 0.003);
      action = out.action;
      vad = out.state;
    }
    expect(action).toBe("discard");
    expect(vad.voicedMs).toBe(0);
  });

  it("keeps (stops, not discards) a quiet-mic window with some signal", () => {
    let vad = handsFreeVadFrame(initialHandsFreeVadState(), 0.008).state;
    let action: "continue" | "stop" | "discard" = "continue";
    for (let i = 0; i < 100 && action === "continue"; i++) {
      const out = handsFreeVadFrame(vad, 0);
      action = out.action;
      vad = out.state;
    }
    expect(action).toBe("stop");
  });
});

describe("hands-free clip acceptance rule", () => {
  it("requires >=800ms of cumulative voiced speech when the VAD ran", () => {
    expect(handsFreeClipAccepted(0, true, false)).toBe(false);
    expect(
      handsFreeClipAccepted(HANDS_FREE_MIN_VOICED_MS - 100, true, false),
    ).toBe(false);
    expect(handsFreeClipAccepted(HANDS_FREE_MIN_VOICED_MS, true, false)).toBe(
      true,
    );
    expect(handsFreeClipAccepted(2000, true, false)).toBe(true);
  });

  it("skips the voiced rule when the VAD could not run (legacy path)", () => {
    expect(handsFreeClipAccepted(0, false, false)).toBe(true);
  });

  it("always rejects clips flagged as discard (echo overlap)", () => {
    expect(handsFreeClipAccepted(2000, true, true)).toBe(false);
    expect(handsFreeClipAccepted(0, false, true)).toBe(false);
  });
});

describe("barge-in strictness", () => {
  it("requires sustained loud energy, not ambient noise", () => {
    expect(BARGE_IN_RMS).toBeGreaterThanOrEqual(0.09);
    expect(BARGE_IN_FRAMES).toBeGreaterThanOrEqual(8); // >= 800ms sustained
  });
});

describe("store: optimistic user echo dedupe", () => {
  beforeEach(() => {
    useAssistantStore.setState({ messages: [] });
  });

  it("skips the backend user transcript when the turn was echoed locally", () => {
    const { addMessage, processEvent } = useAssistantStore.getState();
    addMessage({
      id: "local-t1",
      role: "user",
      text: "hello jarvis",
      timestamp: new Date().toISOString(),
      turn_id: "t1",
      is_final: true,
    });
    processEvent({
      type: "transcript",
      role: "user",
      text: "hello jarvis",
      is_final: true,
      turn_id: "t1",
    });
    const messages = useAssistantStore.getState().messages;
    expect(messages.filter((m) => m.role === "user")).toHaveLength(1);
  });

  it("appends user transcripts for turns without a local echo", () => {
    const { processEvent } = useAssistantStore.getState();
    processEvent({
      type: "transcript",
      role: "user",
      text: "wake word turn",
      is_final: true,
      turn_id: "t2",
    });
    const messages = useAssistantStore.getState().messages;
    expect(messages.filter((m) => m.role === "user")).toHaveLength(1);
    expect(messages[0].text).toBe("wake word turn");
  });

  it("setSpeechSettledAt records the settle timestamp", () => {
    const { setSpeechSettledAt } = useAssistantStore.getState();
    const at = Date.now();
    setSpeechSettledAt(at);
    expect(useAssistantStore.getState().speechSettledAt).toBe(at);
  });

  it("does not duplicate a transcript that was already echoed with a different turn_id", () => {
    const { addMessage, processEvent } = useAssistantStore.getState();
    addMessage({
      id: "voice-local",
      role: "user",
      text: "Hello, can you hear me?",
      timestamp: new Date().toISOString(),
      turn_id: "local-voice-turn",
      is_final: true,
    });
    processEvent({
      type: "transcript",
      role: "user",
      text: "Hello, can you hear me?",
      is_final: true,
      turn_id: "backend-different-turn",
    });
    const userMessages = useAssistantStore
      .getState()
      .messages.filter((m) => m.role === "user");
    expect(userMessages).toHaveLength(1);
  });

  it("still appends a genuinely new message with different text", () => {
    const { addMessage, processEvent } = useAssistantStore.getState();
    addMessage({
      id: "first",
      role: "user",
      text: "first question",
      timestamp: new Date().toISOString(),
      turn_id: "t-first",
      is_final: true,
    });
    processEvent({
      type: "transcript",
      role: "user",
      text: "a completely different question",
      is_final: true,
      turn_id: "t-second",
    });
    const userMessages = useAssistantStore
      .getState()
      .messages.filter((m) => m.role === "user");
    expect(userMessages).toHaveLength(2);
  });
});

describe("quiet real speech is heard", () => {
  it("counts RMS 0.009 frames as voiced and accepts the clip", () => {
    // Real mic clips of normal speech measured 0.007-0.010 RMS in the logs.
    // The old 0.015 VAD floor discarded every one of them as "heard nothing".
    let state = initialHandsFreeVadState();
    for (let i = 0; i < HANDS_FREE_MIN_VOICED_MS / 100; i += 1) {
      state = handsFreeVadFrame(state, 0.009).state;
    }
    expect(state.voicedMs).toBeGreaterThanOrEqual(HANDS_FREE_MIN_VOICED_MS);
    expect(handsFreeClipAccepted(state.voicedMs, true, false)).toBe(true);
  });

  it("still ignores digital silence at RMS 0.0005", () => {
    let state = initialHandsFreeVadState();
    for (let i = 0; i < 10; i += 1) {
      state = handsFreeVadFrame(state, 0.0005).state;
    }
    expect(state.voicedMs).toBe(0);
    expect(handsFreeClipAccepted(state.voicedMs, true, false)).toBe(false);
  });
});

describe("mic button stays steady in continuous mode", () => {
  const armed = {
    isListeningSTT: false,
    continuousListening: true,
    muted: false,
    micPermissionGranted: true,
  };

  it("does not blink across the per-clip record/stop/restart cycle", () => {
    expect(micButtonListening({ ...armed, isRecording: true })).toBe(true);
    // Clip rejected -> onstop clears isRecording -> 300ms restart.
    expect(micButtonListening({ ...armed, isRecording: false })).toBe(true);
    expect(micButtonListening({ ...armed, isRecording: true })).toBe(true);
  });

  it("goes dark when muted or before permission is granted", () => {
    expect(
      micButtonListening({ ...armed, isRecording: false, muted: true }),
    ).toBe(false);
    expect(
      micButtonListening({
        ...armed,
        isRecording: false,
        micPermissionGranted: false,
      }),
    ).toBe(false);
  });

  it("follows real recording state in push-to-talk mode", () => {
    const ptt = { ...armed, continuousListening: false };
    expect(micButtonListening({ ...ptt, isRecording: false })).toBe(false);
    expect(micButtonListening({ ...ptt, isRecording: true })).toBe(true);
    expect(
      micButtonListening({ ...ptt, isRecording: false, isListeningSTT: true }),
    ).toBe(true);
  });
});

describe("hands-free auto-submit never cancels the in-flight turn", () => {
  it("queues behind the running turn instead of interrupting it", () => {
    // Regression guard: an earlier build submitted every hands-free clip
    // in interrupt mode, so each VAD blip silently cancelled the reply
    // being generated ("sent but no response").
    expect(HANDS_FREE_AUTO_SUBMIT_MODE).toBe("queued");
  });
});

describe("hands-free loop can never be parked forever", () => {
  afterEach(() => {
    delete (window as unknown as { speechSynthesis?: unknown }).speechSynthesis;
    resetEchoBusyClock();
  });

  it("releases a stuck speaking flag after the busy ceiling", () => {
    // Chrome leaves speaking=true forever with no settle timestamp: the old
    // rule returned unsafe forever and parked HF for 186s.
    useAssistantStore.setState({ speechSettledAt: 0, speechCancelled: false });
    resetEchoBusyClock();
    setSynth(true, false);
    const t0 = 1_000_000;
    expect(isEchoUnsafe(t0)).toBe(true);
    expect(isEchoUnsafe(t0 + 1000)).toBe(true);
    expect(isEchoUnsafe(t0 + ECHO_STUCK_BUSY_MS + 1)).toBe(false);
  });

  it("re-blocks when the synthesizer reports idle again", () => {
    useAssistantStore.setState({ speechSettledAt: 0, speechCancelled: false });
    resetEchoBusyClock();
    setSynth(true, false);
    expect(isEchoUnsafe(1_000_000)).toBe(true);
    setSynth(false, false);
    expect(isEchoUnsafe(1_000_100)).toBe(false);
  });

  it("bounds how many consecutive parks may block a restart", () => {
    expect(handsFreeShouldForceKick(0)).toBe(false);
    expect(handsFreeShouldForceKick(HANDS_FREE_MAX_PARK_RETRIES - 1)).toBe(
      false,
    );
    expect(handsFreeShouldForceKick(HANDS_FREE_MAX_PARK_RETRIES)).toBe(true);
  });
});

describe("hands-free kick picks the right action", () => {
  it("records when idle, monitors while speaking, retries when recording", () => {
    expect(handsFreeKickAction({ recording: false, speaking: false })).toBe(
      "record",
    );
    // Recording over TTS only captured our own echo for the full 20s cap.
    expect(handsFreeKickAction({ recording: false, speaking: true })).toBe(
      "barge_in_monitor",
    );
    expect(handsFreeKickAction({ recording: true, speaking: false })).toBe(
      "retry",
    );
  });
});

describe("hands-free never depends on browser speech recognition", () => {
  it("runs the local sidecar path even when browser STT is enabled", () => {
    // With browser STT enabled the local hands-free loop used to be disabled
    // entirely, so hands-free captured nothing and only showed
    // "browser voice recognition lost its connection" while offline.
    expect(BROWSER_STT_DRIVES_HANDS_FREE).toBe(false);
  });
});

describe("the microphone may not cut a reply off", () => {
  it("has mic barge-in disabled", () => {
    // Speaker bleed crossed BARGE_IN_RMS for 8 frames and stopped the reply
    // after 10-20 words. Interrupting is the Stop button's job.
    expect(MIC_BARGE_IN_ENABLED).toBe(false);
  });
});

describe("short commands and fast re-arm", () => {
  it("accepts a short command like 'open Excel'", () => {
    // ~400ms of voiced audio. The old 800ms floor rejected every short
    // command, which is why only 7-9 of 10 utterances were ever taken.
    let state = initialHandsFreeVadState();
    for (let i = 0; i < 5; i += 1) {
      state = handsFreeVadFrame(state, 0.02).state;
    }
    expect(state.voicedMs).toBe(500);
    expect(handsFreeClipAccepted(state.voicedMs, true, false)).toBe(true);
  });

  it("still rejects a 200ms blip", () => {
    let state = initialHandsFreeVadState();
    for (let i = 0; i < 2; i += 1) {
      state = handsFreeVadFrame(state, 0.02).state;
    }
    expect(handsFreeClipAccepted(state.voicedMs, true, false)).toBe(false);
  });

  it("has a short post-speech settle so the next command is heard", () => {
    expect(SPEECH_SETTLE_COOLDOWN_MS).toBeLessThanOrEqual(500);
  });
});
