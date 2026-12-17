import { beforeEach, describe, expect, it } from "vitest";
import { act, type ReactElement } from "react";
import { createRoot } from "react-dom/client";
import { CommandRail } from "@/components/enhance/CommandDeck";
import { HomeDashboard } from "@/components/layout/Layout";
import { useActStore } from "@/stores/act";
import { useAssistantStore } from "@/stores/assistant";

(
  globalThis as { IS_REACT_ACT_ENVIRONMENT?: boolean }
).IS_REACT_ACT_ENVIRONMENT = true;

function renderAndRead(element: ReactElement): string {
  const container = document.createElement("div");
  document.body.appendChild(container);
  const root = createRoot(container);
  act(() => {
    root.render(element);
  });
  const html = container.innerHTML;
  act(() => {
    root.unmount();
  });
  container.remove();
  return html;
}

function resetState() {
  useActStore.setState({
    baseUrl: "",
    token: null,
    mode: "dry_run",
    pending: null,
    annotations: [],
    outcomes: [],
    tasks: [],
    notes: [],
    lastResult: null,
    loading: false,
    error: null,
    userData: null,
    doctor: null,
    clocks: [],
  });
  useAssistantStore.setState({
    sidecarConnected: false,
    state: "idle",
    ollamaHealthy: false,
    selectedModel: null,
    engineActive: null,
    audioStatus: null,
    micEnabled: false,
    micPermissionGranted: false,
    voiceState: "off",
    isSpeaking: false,
    streamingText: "",
    messages: [],
    audioLevelUser: 0,
    audioLevelAi: 0,
    latencyMetrics: [],
    reducedMotion: true,
  });
}

describe("command-center split view", () => {
  beforeEach(resetState);

  it("renders live system, act, companion, task, guide, clock and doctor readouts", () => {
    useAssistantStore.setState({
      sidecarConnected: true,
      state: "executing",
      ollamaHealthy: true,
      selectedModel: "qwen2.5:7b",
      engineActive: "ollama",
      audioStatus: {
        stt_provider: "faster_whisper",
        stt_model: "base",
        stt_installed: true,
        tts_provider: "piper",
        tts_installed: true,
      },
      micEnabled: true,
      micPermissionGranted: true,
      voiceState: "thinking",
      streamingText: "Working",
      audioLevelUser: 0.42,
      audioLevelAi: 0.17,
      latencyMetrics: [{ name: "first_token", duration_ms: 412 }],
    });
    useActStore.setState({
      mode: "guide",
      annotations: [{ kind: "point", x: 10, y: 20, text: "Click save" }],
      outcomes: [
        {
          line: 1,
          raw: "point 10 20",
          verb: "point",
          status: "done",
          message: "Annotated",
        },
      ],
      tasks: [{ title: "Write report", status: "open", active: true }],
      clocks: [
        {
          timestamp: "2026-01-01T00:00:00Z",
          observation_ms: 1,
          transport_ms: 2,
          inference_ms: 3,
          dispatch_ms: 4,
          app_response_ms: 5,
          feedback_ms: 6,
          total_ms: 21,
          turn_id: "turn-123456789",
          mode: "drive",
        },
      ],
      doctor: {
        healthy: true,
        checks: [
          {
            id: "python",
            label: "Python version",
            status: "ok",
            detail: "Python 3.12",
          },
        ],
        generated_at: "2026-01-01T00:00:00Z",
        platform: "win32/Windows",
      },
    });

    const html = renderAndRead(<CommandRail />);
    expect(html).toContain("Command Deck");
    expect(html).toContain("System Status");
    expect(html).toContain("qwen2.5:7b");
    expect(html).toContain("Act Mode");
    expect(html).toContain("Guide");
    expect(html).toContain("Companion Status");
    expect(html).toContain("Working");
    expect(html).toContain("Click save");
    expect(html).toContain("Write report");
    expect(html).toContain("21 ms");
    expect(html).toContain("first_token");
    expect(html).toContain("Healthy");
    expect(html).toContain("42%");
  });

  it("shows empty states from store defaults without inventing data", () => {
    const html = renderAndRead(<CommandRail />);
    expect(html).toContain("No annotations on screen.");
    expect(html).toContain("No timing samples yet.");
    expect(html).toContain("Diagnostics have not run yet.");
    expect(html).toContain("No action steps yet");
  });

  it("renders the home command stream and quick actions", () => {
    useAssistantStore.setState({
      state: "idle",
      voiceState: "off",
      isSpeaking: false,
      streamingText: "Streaming reply",
      messages: [
        {
          id: "m1",
          role: "user",
          text: "Open my notes",
          timestamp: "2026-01-01T00:00:00Z",
        },
        {
          id: "m2",
          role: "assistant",
          text: "Opening notes.",
          timestamp: "2026-01-01T00:00:01Z",
        },
      ],
      selectedModel: "qwen2.5:7b",
      ollamaHealthy: true,
      micEnabled: true,
      micPermissionGranted: true,
      audioLevelUser: 0.2,
      audioLevelAi: 0.1,
      reducedMotion: true,
    });
    useActStore.setState({ mode: "dry_run" });

    const html = renderAndRead(<HomeDashboard onOpenGuide={() => undefined} />);
    expect(html).toContain("Voice Interface");
    expect(html).toContain("Conversation Stream");
    expect(html).toContain("Open my notes");
    expect(html).toContain("Streaming reply");
    expect(html).toContain("Quick Actions");
    expect(html).toContain("Typed chat");
    expect(html).toContain("Push-to-talk");
    expect(html).toContain("Open guide");
    expect(html).toContain("Dry run");
  });
});
