import { describe, expect, it, beforeEach } from "vitest";
import { act, type ReactElement } from "react";
import { createRoot } from "react-dom/client";
import { AnnotationCanvas } from "@/components/enhance/AnnotationCanvas";
import { ClocksPanel } from "@/components/enhance/ClocksPanel";
import { CompanionOverlay } from "@/components/enhance/CompanionOverlay";
import { ConfirmationPill } from "@/components/enhance/ConfirmationPill";
import { DoctorPanel } from "@/components/enhance/DoctorPanel";
import { ModeSwitcher } from "@/components/enhance/ModeSwitcher";
import { OnboardingModal } from "@/components/enhance/OnboardingModal";
import { TaskSteps } from "@/components/enhance/TaskSteps";
import { UserDataPanel } from "@/components/enhance/UserDataPanel";
import { useActStore } from "@/stores/act";
import { useAssistantStore } from "@/stores/assistant";

(
  globalThis as { IS_REACT_ACT_ENVIRONMENT?: boolean }
).IS_REACT_ACT_ENVIRONMENT = true;

function renderClient(element: ReactElement): {
  html: string;
  unmount: () => void;
} {
  const container = document.createElement("div");
  document.body.appendChild(container);
  const root = createRoot(container);
  act(() => {
    root.render(element);
  });
  return {
    html: container.innerHTML,
    unmount: () => {
      act(() => {
        root.unmount();
      });
      container.remove();
    },
  };
}

function renderAndRead(element: ReactElement): string {
  const view = renderClient(element);
  const html = view.html;
  view.unmount();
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
    state: "idle",
    voiceState: "off",
    isSpeaking: false,
    streamingText: "",
  });
}

describe("enhance components render without crashing", () => {
  beforeEach(resetState);

  it("renders the mode switcher and marks the active mode", () => {
    useActStore.setState({ mode: "guide" });
    const html = renderAndRead(<ModeSwitcher />);
    expect(html).toContain("Dry run");
    expect(html).toContain("Guide");
    expect(html).toContain('aria-pressed="true"');
  });

  it("renders the companion overlay in idle and confirming states", () => {
    const idle = renderAndRead(<CompanionOverlay />);
    expect(idle).toContain("companion-orb");
    expect(idle).toContain("Idle");

    useActStore.setState({
      pending: {
        id: "conf-1",
        command_line: 1,
        command_raw: "press enter",
        reason: "Compose-like target",
        expires_at: Date.now() / 1000 + 30,
        ttl_s: 30,
      },
    });
    const confirming = renderAndRead(<CompanionOverlay />);
    expect(confirming).toContain('data-state="confirming"');
    expect(confirming).toContain("press enter");
  });

  it("renders the confirmation pill with actions and countdown", () => {
    useActStore.setState({
      pending: {
        id: "conf-1",
        command_line: 2,
        command_raw: "press enter",
        reason: "Enter may submit",
        expires_at: Date.now() / 1000 + 30,
        ttl_s: 30,
      },
    });
    const html = renderAndRead(<ConfirmationPill />);
    expect(html).toContain('role="alertdialog"');
    expect(html).toContain("press enter");
    expect(html).toContain("Enter may submit");
    expect(html).toContain("Run action now");
    expect(html).toContain("Cancel action");
  });

  it("renders every annotation shape on the overlay canvas", () => {
    const html = renderAndRead(
      <AnnotationCanvas
        bounds={{ width: 800, height: 600 }}
        annotations={[
          { kind: "point", x: 100, y: 120, text: "Here" },
          { kind: "box", x: 20, y: 30, w: 120, h: 60, text: "Box" },
          { kind: "highlight", x: 10, y: 10, w: 50, h: 20 },
          { kind: "circle", x: 200, y: 200, r: 25, text: "Circle" },
          { kind: "ellipse", x: 300, y: 100, w: 120, h: 60 },
          { kind: "arrow", x: 10, y: 20, x2: 200, y2: 150, text: "Go" },
          { kind: "step", text: "Click save" },
          { kind: "label", x: 400, y: 300, text: "Title" },
          { kind: "clear" },
        ]}
      />,
    );
    expect(html).toContain("annotation-canvas");
    expect(html).toContain("annotation-point-pulse");
    expect(html).toContain("Click save");
    expect(html).toContain("Step 1: Click save");
  });

  it("renders task steps with pending rows and task chips", () => {
    useActStore.setState({
      outcomes: [
        {
          line: 1,
          raw: 'point 10 20 "Here"',
          verb: "point",
          status: "annotated",
          message: "Annotated",
        },
      ],
      tasks: [{ title: "Write report", status: "open", active: true }],
      pending: {
        id: "conf-1",
        command_line: 2,
        command_raw: "press enter",
        reason: "Compose-like target",
        expires_at: Date.now() / 1000 + 30,
        ttl_s: 30,
      },
    });
    const html = renderAndRead(<TaskSteps />);
    expect(html).toContain("2 steps");
    expect(html).toContain("Awaiting confirmation");
    expect(html).toContain("Write report");
    expect(html).toContain("task-chip-active");
  });

  it("renders doctor, user-data and clocks panels from store snapshots", () => {
    useActStore.setState({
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
      userData: {
        bookmarks: [
          {
            name: "Project board",
            url: "https://example.com/board",
            aliases: ["board"],
          },
        ],
        shortcuts: [
          {
            phrase: "focus mode",
            keys: "ctrl+shift+f",
            description: "Toggle focus",
          },
        ],
        apps: [{ name: "Notes", target: "notepad.exe" }],
        app_notes: { Notes: ["Use the Work folder"] },
        preferences: { theme: "dark" },
      },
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
    });

    const doctorHtml = renderAndRead(<DoctorPanel />);
    expect(doctorHtml).toContain("System diagnostics");
    expect(doctorHtml).toContain("Python version");

    const userDataHtml = renderAndRead(<UserDataPanel />);
    expect(userDataHtml).toContain("User data");
    expect(userDataHtml).toContain("Project board");
    expect(userDataHtml).toContain("Bookmarks");

    const clocksHtml = renderAndRead(<ClocksPanel />);
    expect(clocksHtml).toContain("Six-clock timing");
    expect(clocksHtml).toContain("Observation");
    expect(clocksHtml).toContain("21 ms");
  });

  it("renders the onboarding modal only when open", () => {
    const closed = renderAndRead(
      <OnboardingModal open={false} onClose={() => undefined} />,
    );
    expect(closed).toBe("");
    const html = renderAndRead(
      <OnboardingModal open onClose={() => undefined} />,
    );
    expect(html).toContain("Welcome to JARVIS");
    expect(html).toContain("Step 1 of 5");
    expect(html).toContain("Close tour");
  });
});
