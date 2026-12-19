import { afterEach, beforeEach, describe, it, expect, vi } from "vitest";
import { act, createElement, type ReactElement } from "react";
import { createRoot } from "react-dom/client";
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
import { MicButton } from "@/components/voice/MicButton";
import { VoiceOrb } from "@/components/voice/VoiceOrb";
import { useAudioLevel } from "@/hooks/useAudioLevel";

(
  globalThis as { IS_REACT_ACT_ENVIRONMENT?: boolean }
).IS_REACT_ACT_ENVIRONMENT = true;

function mount(element: ReactElement) {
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

describe("push-to-talk release reliability", () => {
  beforeEach(() => {
    useAssistantStore.setState({
      state: "idle",
      voiceState: "off",
      micEnabled: true,
      micPermissionGranted: true,
    });
  });

  afterEach(() => {
    useAssistantStore.setState({ state: "idle", voiceState: "off" });
  });

  it("releases even after the button unmounts into recording", () => {
    // Starting a press transitions the assistant to "recording", which hides
    // the push-to-talk button. The release must still be delivered by the
    // window listener instead of leaving the mic stuck recording.
    const onPress = vi.fn(() => {
      useAssistantStore.setState({ state: "recording" });
    });
    const onRelease = vi.fn();
    const view = mount(
      createElement(MicButton, {
        onPress,
        onRelease,
        onClick: vi.fn(),
      }),
    );
    const button = view.container.querySelector("button");
    expect(button).not.toBeNull();
    act(() => {
      button!.dispatchEvent(
        new MouseEvent("mousedown", { bubbles: true, button: 0 }),
      );
    });
    expect(onPress).toHaveBeenCalledTimes(1);
    expect(view.container.querySelector("button")).toBeNull();
    act(() => {
      window.dispatchEvent(
        new MouseEvent("mouseup", { bubbles: true, button: 0 }),
      );
    });
    expect(onRelease).toHaveBeenCalledTimes(1);
    // A duplicate release (e.g. pointerup followed by mouseup) is ignored.
    act(() => {
      window.dispatchEvent(
        new MouseEvent("mouseup", { bubbles: true, button: 0 }),
      );
    });
    expect(onRelease).toHaveBeenCalledTimes(1);
    view.unmount();
  });

  it("ignores secondary mouse buttons and key auto-repeat", () => {
    const onPress = vi.fn();
    const onRelease = vi.fn();
    const view = mount(
      createElement(MicButton, {
        onPress,
        onRelease,
        onClick: vi.fn(),
      }),
    );
    const button = view.container.querySelector("button")!;
    act(() => {
      button.dispatchEvent(
        new MouseEvent("mousedown", { bubbles: true, button: 2 }),
      );
    });
    expect(onPress).not.toHaveBeenCalled();

    act(() => {
      button.dispatchEvent(
        new KeyboardEvent("keydown", {
          key: " ",
          bubbles: true,
          repeat: true,
        }),
      );
    });
    expect(onPress).not.toHaveBeenCalled();
    act(() => {
      button.dispatchEvent(
        new KeyboardEvent("keydown", { key: " ", bubbles: true }),
      );
    });
    expect(onPress).toHaveBeenCalledTimes(1);
    act(() => {
      button.dispatchEvent(
        new KeyboardEvent("keydown", { key: " ", bubbles: true }),
      );
    });
    expect(onPress).toHaveBeenCalledTimes(1);
    act(() => {
      window.dispatchEvent(
        new KeyboardEvent("keyup", { key: " ", bubbles: true }),
      );
    });
    expect(onRelease).toHaveBeenCalledTimes(1);
    view.unmount();
  });
});

describe("voice orb error precedence", () => {
  afterEach(() => {
    useAssistantStore.setState({
      state: "idle",
      voiceState: "off",
      voiceStatus: null,
      audioLevel: 0,
    });
  });

  it("shows the error indicator instead of a stale listening dot", () => {
    useAssistantStore.setState({
      state: "error",
      voiceState: "listening",
      voiceStatus: "Transcription failed — still listening.",
      audioLevel: 0.5,
    });
    const view = mount(createElement(VoiceOrb));
    const html = view.container.innerHTML;
    expect(html).toContain("state: error");
    expect(html).toContain("bg-status-error");
    expect(html).not.toContain("bg-status-ok");
    expect(html).toContain("Transcription failed — still listening.");
    view.unmount();
  });
});

class FakeAudioContext {
  state = "suspended";
  resume = vi.fn(() => Promise.resolve());
  close = vi.fn(() => Promise.resolve());
  createMediaStreamSource = vi.fn(() => ({ connect: vi.fn() }));
  createAnalyser = vi.fn(() => ({
    fftSize: 1024,
    getByteTimeDomainData: (buf: Uint8Array) => buf.fill(128),
  }));
}

function AudioLevelHost() {
  useAudioLevel();
  return null;
}

describe("useAudioLevel lifecycle", () => {
  let mediaDevicesDescriptor: PropertyDescriptor | undefined;

  beforeEach(() => {
    mediaDevicesDescriptor = Object.getOwnPropertyDescriptor(
      navigator,
      "mediaDevices",
    );
    useAssistantStore.setState({
      state: "idle",
      voiceState: "off",
      voiceStateEnteredAt: 0,
      voiceStateSource: null,
      micListening: false,
      micPermissionGranted: false,
      isSpeaking: false,
      reducedMotion: false,
      inputDeviceId: null,
      audioLevel: 0,
      audioLevelUser: 0,
      audioLevelAi: 0,
    });
    vi.stubGlobal(
      "requestAnimationFrame",
      vi.fn(() => 1),
    );
    vi.stubGlobal("cancelAnimationFrame", vi.fn());
  });

  afterEach(() => {
    if (mediaDevicesDescriptor) {
      Object.defineProperty(navigator, "mediaDevices", mediaDevicesDescriptor);
    } else {
      Reflect.deleteProperty(navigator, "mediaDevices");
    }
    vi.unstubAllGlobals();
  });

  function stubMediaDevices(
    getUserMedia: (
      constraints?: MediaStreamConstraints,
    ) => Promise<MediaStream>,
  ) {
    Object.defineProperty(navigator, "mediaDevices", {
      value: { getUserMedia },
      configurable: true,
    });
  }

  it("resets audio levels when unmounted", () => {
    useAssistantStore.setState({ voiceState: "speaking", reducedMotion: true });
    const view = mount(createElement(AudioLevelHost));
    expect(useAssistantStore.getState().audioLevelAi).toBe(0.4);
    expect(useAssistantStore.getState().audioLevel).toBe(0.4);
    view.unmount();
    expect(useAssistantStore.getState().audioLevelAi).toBe(0);
    expect(useAssistantStore.getState().audioLevel).toBe(0);
  });

  it("keeps the mic stream open across listening -> capturing", async () => {
    const track = { stop: vi.fn() };
    const stream = {
      getTracks: () => [track],
    } as unknown as MediaStream;
    const getUserMedia = vi.fn(() => Promise.resolve(stream));
    stubMediaDevices(getUserMedia);
    vi.stubGlobal("AudioContext", FakeAudioContext);
    useAssistantStore.setState({
      voiceState: "listening",
      micPermissionGranted: true,
    });

    const view = mount(createElement(AudioLevelHost));
    await act(async () => {
      await Promise.resolve();
    });
    expect(getUserMedia).toHaveBeenCalledTimes(1);

    act(() => {
      useAssistantStore.getState().setVoiceState("capturing", "capture");
    });
    await act(async () => {
      await Promise.resolve();
    });
    expect(getUserMedia).toHaveBeenCalledTimes(1);
    expect(track.stop).not.toHaveBeenCalled();

    view.unmount();
    expect(track.stop).toHaveBeenCalledTimes(1);
  });

  it("stops the mic stream if the analyser cannot start", async () => {
    const track = { stop: vi.fn() };
    const stream = {
      getTracks: () => [track],
    } as unknown as MediaStream;
    stubMediaDevices(vi.fn(() => Promise.resolve(stream)));
    vi.stubGlobal(
      "AudioContext",
      class {
        constructor() {
          throw new Error("no audio context");
        }
      },
    );
    useAssistantStore.setState({
      voiceState: "listening",
      micPermissionGranted: true,
      audioLevel: 0.5,
    });

    const view = mount(createElement(AudioLevelHost));
    await act(async () => {
      await Promise.resolve();
    });
    expect(track.stop).toHaveBeenCalledTimes(1);
    expect(useAssistantStore.getState().audioLevel).toBe(0);
    view.unmount();
  });

  it("ignores a late media rejection from a cleaned-up capture", async () => {
    let rejectFirst: (reason?: unknown) => void = () => undefined;
    const pending = new Promise<MediaStream>((_, reject) => {
      rejectFirst = reject;
    });
    const getUserMedia = vi.fn(() => pending);
    stubMediaDevices(getUserMedia);
    vi.stubGlobal("AudioContext", FakeAudioContext);
    useAssistantStore.setState({
      voiceState: "listening",
      micPermissionGranted: true,
    });

    const view = mount(createElement(AudioLevelHost));
    expect(getUserMedia).toHaveBeenCalledTimes(1);

    act(() => {
      useAssistantStore.getState().setVoiceState("speaking", "speech");
    });
    const aiLevel = useAssistantStore.getState().audioLevelAi;
    expect(aiLevel).toBeGreaterThan(0);

    await act(async () => {
      rejectFirst(new Error("microphone denied"));
      await Promise.resolve();
    });
    expect(useAssistantStore.getState().audioLevelAi).toBe(aiLevel);
    expect(useAssistantStore.getState().audioLevel).toBe(aiLevel);
    view.unmount();
  });
});
