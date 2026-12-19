import { useEffect, useRef, useState, useCallback } from "react";
import { invoke } from "@tauri-apps/api/core";
import { listen } from "@tauri-apps/api/event";
import {
  useAssistantStore,
  buildUserInputPayload,
  stripAssistantToolBlocks,
} from "./stores/assistant";
import type { TurnMode } from "./stores/assistant";
import {
  LeftNav,
  BottomDock,
  RightPanel,
  HomeDashboard,
  TelemetryHeader,
} from "./components/layout/Layout";
import { useActStore } from "./stores/act";
import { AnnotationCanvas } from "./components/enhance/AnnotationCanvas";
import { ClocksPanel } from "./components/enhance/ClocksPanel";
import { CommandRail } from "./components/enhance/CommandDeck";
import { CompanionOverlay } from "./components/enhance/CompanionOverlay";
import { ConfirmationPill } from "./components/enhance/ConfirmationPill";
import { DoctorPanel } from "./components/enhance/DoctorPanel";
import { ModeSwitcher } from "./components/enhance/ModeSwitcher";
import { OnboardingModal } from "./components/enhance/OnboardingModal";
import { TaskSteps } from "./components/enhance/TaskSteps";
import { UserDataPanel } from "./components/enhance/UserDataPanel";
import { ApprovalCardDisplay } from "./components/common/ApprovalCard";
import { Card, CardHeader } from "./components/common/Card";
import { Button } from "./components/common/Button";
import { Badge } from "./components/common/Badge";
import type { AssistantEvent } from "../../../packages/contracts/src/index.ts";
import { useAudioLevel } from "./hooks/useAudioLevel";
import { useLayoutPrefs } from "./hooks/useLayoutPrefs";
import { isChatCapableModel } from "./models";
import { sanitizeSpeechText, splitForSpeech } from "./speech";
import { SpeechTurnController } from "./components/voice/speechTurn";
import {
  ACCENT_PRESETS,
  applyAccent,
  applyStoredAccent,
  loadAccent,
  type AccentSelection,
} from "./theme";

// How often the speech watchdog re-checks, and how long the synthesizer may
// report itself busy without any utterance starting or finishing before the
// queue is treated as hung. Long enough that a normal sentence never trips it.
export const SPEECH_WATCHDOG_MS = 1000;
export const SPEECH_STALL_CANCEL_MS = 20000;

// Marks that the first-run guide has been seen so it only auto-opens once.
const ONBOARDING_STORAGE_KEY = "jarvis.onboarding.done";

function hasCompletedOnboarding(): boolean {
  if (typeof window === "undefined") return true;
  try {
    return window.localStorage.getItem(ONBOARDING_STORAGE_KEY) !== null;
  } catch {
    return false;
  }
}

export default function App() {
  const {
    sidecarUrl,
    authToken,
    sidecarConnected,
    setSidecarConnected,
    setSidecarUrl,
    setAuthToken,
    setOllamaHealthy,
    setHealth,
    setInstalledModels,
    setSelectedModel,
    selectedModel,
    setEngineActive,
    setAudioStatus,
    speechEnabled,
    muted,
    setIsSpeaking,
    setSpeechSettledAt,
    setSpeechCancelled,
    setMicPermissionGranted,
    setMicEnabled,
    setState,
    processEvent,
    lastError,
    clearLastError,
    setLastError,
    setStreamingText,
    setLiveTranscript,
    setCurrentTurnId,
    addMessage,
    activeScreen,
    pendingApproval,
    setPendingApproval,
    turnMode,
    setVoiceState,
    setLastSpokenReply,
  } = useAssistantStore();

  const wsRef = useRef<WebSocket | null>(null);
  const reconnectTimeoutRef = useRef<ReturnType<typeof setTimeout> | null>(
    null,
  );
  // Drives store.audioLevel: live mic RMS while listening, synthetic
  // pulse while speaking/thinking, decay to 0 when idle.
  useAudioLevel();
  const { prefs: layoutPrefs } = useLayoutPrefs();

  // Apply the persisted HUD accent (Settings → Appearance) once on mount.
  useEffect(() => {
    applyStoredAccent();
  }, []);

  // First-run guide: opens automatically until dismissed once.
  const [onboardingOpen, setOnboardingOpen] = useState(
    () => !hasCompletedOnboarding(),
  );
  const closeOnboarding = useCallback(() => {
    try {
      window.localStorage.setItem(ONBOARDING_STORAGE_KEY, "1");
    } catch {
      // Storage may be unavailable; closing still works for this session.
    }
    setOnboardingOpen(false);
  }, []);
  const openOnboarding = useCallback(() => setOnboardingOpen(true), []);

  // Keep the desktop-action store pointed at the same sidecar as the rest of
  // the app. Config is synced when URL/token change, and state is refreshed
  // once per connection so re-renders cannot loop or trigger duplicate fetches.
  const actConnectionRef = useRef("");
  useEffect(() => {
    if (!sidecarUrl || !authToken) return;
    const act = useActStore.getState();
    const normalized = sidecarUrl.trim().replace(/\/+$/, "");
    if (act.baseUrl !== normalized || act.token !== authToken) {
      act.configure({ baseUrl: normalized, token: authToken });
    }
    if (!sidecarConnected) {
      actConnectionRef.current = "";
      return;
    }
    const key = `${normalized}|${authToken}`;
    if (actConnectionRef.current === key) return;
    actConnectionRef.current = key;
    void act.refreshState();
  }, [sidecarUrl, authToken, sidecarConnected]);

  // Support the event-based fallback used by standalone nav/guide buttons.
  useEffect(() => {
    const onOpenGuide = () => setOnboardingOpen(true);
    window.addEventListener("jarvis:open-onboarding", onOpenGuide);
    return () =>
      window.removeEventListener("jarvis:open-onboarding", onOpenGuide);
  }, []);

  const [inputValue, setInputValue] = useState("");
  const inputValueRef = useRef(inputValue);
  inputValueRef.current = inputValue;
  // Keep the ref in lock-step with the setter. Dictation inserts a transcript
  // and the user may hit Enter before React re-renders; without this the send
  // handler reads a stale ref and transmits the previous (often empty) text.
  const onInputChange = useCallback((value: string) => {
    inputValueRef.current = value;
    setInputValue(value);
  }, []);

  // Values used inside the websocket handlers. They change often, so they are
  // read through refs: depending on them directly would close the socket
  // mid-turn and drop the answer.
  const selectedModelRef = useRef(selectedModel);
  selectedModelRef.current = selectedModel;

  // ── Speech output ─────────────────────────────────────────────
  // Utterances are queued sentence by sentence so the answer is heard while
  // it is still streaming, not after the whole reply finishes.
  // Every transition is mirrored into store.speechSettledAt (epoch ms when
  // the synthesizer went fully quiet; 0 while speech is live) so the
  // hands-free echo gate in Layout never opens the mic over our own TTS.
  // The per-turn controller owns the sanitized stream buffer (stableSpeechPrefix)
  // and dedupes repeated final transcripts / late chunks so one reply is
  // spoken exactly once.
  const speechTurnRef = useRef(new SpeechTurnController());
  // Local turn id the speech controller currently accepts events for. In
  // queued mode an earlier turn keeps streaming after a new turn was sent;
  // its chunks/final must not finalize or speak over the new turn.
  const activeSpeechTurnIdRef = useRef<string | null>(null);
  const speechSafetyTimerRef = useRef<ReturnType<typeof setTimeout> | null>(
    null,
  );
  // Utterances we queued that have not finished yet. The synthesizer briefly
  // reports speaking=false and pending=false between two queued utterances,
  // so its own flags cannot be trusted to mean "the reply is over".
  const ttsPendingRef = useRef(0);
  // When speech last actually progressed (queued, started or finished). The
  // stall watchdog measures silence against this, never against the stream:
  // a news reply streams in a second but takes a minute to speak.
  const ttsLastActivityRef = useRef(0);
  // Bumped on every settle so a late onend from a cancelled queue cannot
  // settle (or un-cancel) a newer reply.
  const ttsGenerationRef = useRef(0);

  // Single place that settles the speech state, so the staging timestamp,
  // buffers and cancel flag stay consistent across every exit path.
  const settleSpeech = useCallback(
    (cancelled: boolean) => {
      if (speechSafetyTimerRef.current) {
        clearTimeout(speechSafetyTimerRef.current);
        speechSafetyTimerRef.current = null;
      }
      ttsGenerationRef.current += 1;
      ttsPendingRef.current = 0;
      ttsLastActivityRef.current = 0;
      setIsSpeaking(false);
      setSpeechSettledAt(Date.now());
      setSpeechCancelled(cancelled);
      // Speech pipeline hands the voice UI back. The resolver ignores this
      // while a capture owns the state (full duplex), and never clears a
      // steady hands-free "listening".
      setVoiceState("off", "speech");
      useAssistantStore.getState().setAudioLevelAi(0);
    },
    [setIsSpeaking, setSpeechSettledAt, setSpeechCancelled, setVoiceState],
  );

  const stopSpeech = useCallback(() => {
    try {
      window.speechSynthesis?.cancel();
    } catch {
      // ignore
    }
    settleSpeech(true);
  }, [settleSpeech]);

  // Queue one sentence. Every utterance records its own start and end as
  // progress, and the reply only settles when the last one finishes.
  const speakUtterance = useCallback(
    (sentence: string) => {
      const generation = ttsGenerationRef.current;
      const done = () => {
        if (generation !== ttsGenerationRef.current) return;
        ttsLastActivityRef.current = Date.now();
        ttsPendingRef.current = Math.max(0, ttsPendingRef.current - 1);
        if (ttsPendingRef.current === 0) settleSpeech(false);
      };
      try {
        const utterance = new SpeechSynthesisUtterance(sentence);
        ttsPendingRef.current += 1;
        ttsLastActivityRef.current = Date.now();
        utterance.onstart = () => {
          if (generation === ttsGenerationRef.current) {
            ttsLastActivityRef.current = Date.now();
          }
        };
        utterance.onend = done;
        utterance.onerror = done;
        window.speechSynthesis.speak(utterance);
      } catch {
        settleSpeech(true);
      }
    },
    [settleSpeech],
  );

  const enqueueSpeech = useCallback(
    (text: string): boolean => {
      const clean = sanitizeSpeechText(text);
      if (!clean || !speechEnabled || muted || !("speechSynthesis" in window))
        return false;
      const sentences = splitForSpeech(clean);
      if (sentences.length === 0) return false;
      setIsSpeaking(true);
      setSpeechSettledAt(0);
      setSpeechCancelled(false);
      // TTS owns the voice UI while it is audible; capture states outrank
      // it, so a full-duplex clip is never hidden by this write.
      setVoiceState("speaking", "speech");
      // Remember what JARVIS actually says: the reply-similarity guard uses
      // it to drop our own voice captured by the mic.
      setLastSpokenReply(clean);
      // One sentence per utterance: a single long utterance never reports
      // progress, which is indistinguishable from a hung queue.
      for (const sentence of sentences) speakUtterance(sentence);
      return true;
    },
    [
      speechEnabled,
      muted,
      setIsSpeaking,
      setSpeechSettledAt,
      setSpeechCancelled,
      setVoiceState,
      setLastSpokenReply,
      speakUtterance,
    ],
  );

  // Watchdog for a hung synthesizer. It never measures the reply by the
  // stream: a long news answer streams in under a second and then talks for
  // a minute, and the old timer cancelled it mid-sentence. Only real
  // inactivity cancels, and only once nothing we queued is still waiting.
  const armSpeechSafety = useCallback(() => {
    if (speechSafetyTimerRef.current) {
      clearTimeout(speechSafetyTimerRef.current);
    }
    const check = () => {
      const synth = window.speechSynthesis;
      const quiet = !synth || (!synth.speaking && !synth.pending);
      if (ttsPendingRef.current === 0 && quiet) {
        settleSpeech(false);
        return;
      }
      const idleMs = Date.now() - ttsLastActivityRef.current;
      if (ttsLastActivityRef.current > 0 && idleMs >= SPEECH_STALL_CANCEL_MS) {
        // Nothing started or finished for this long: the queue is hung.
        // Cancel it explicitly so the stale `speaking` flag clears, then
        // settle and mark the cancel so the echo gate knows it was stale.
        try {
          synth?.cancel();
        } catch {
          // ignore
        }
        settleSpeech(true);
        return;
      }
      speechSafetyTimerRef.current = setTimeout(check, SPEECH_WATCHDOG_MS);
    };
    speechSafetyTimerRef.current = setTimeout(check, SPEECH_WATCHDOG_MS);
  }, [settleSpeech]);

  // Feed streamed answer deltas: every completed sentence is spoken at once.
  const feedSpeechStream = useCallback(
    (delta: string) => {
      if (!delta) return;
      const step = speechTurnRef.current.feed(delta);
      if (!step.fresh && !step.chunk) return;
      if (step.chunk) enqueueSpeech(step.chunk);
      armSpeechSafety();
    },
    [enqueueSpeech, armSpeechSafety],
  );

  // Flush the last partial sentence; if nothing streamed (REST fallback),
  // speak the final text as one utterance. Repeated finals and late stream
  // chunks for the same turn are ignored until handleSend resets the turn.
  const finishSpeechStream = useCallback(
    (fullText: string) => {
      const step = speechTurnRef.current.finish(fullText);
      if (step.duplicate) return;
      if (speechSafetyTimerRef.current) {
        clearTimeout(speechSafetyTimerRef.current);
        speechSafetyTimerRef.current = null;
      }
      let queued = false;
      if (step.tail.trim()) queued = enqueueSpeech(step.tail);
      else if (step.fallbackFull !== null && step.fallbackFull.trim()) {
        queued = enqueueSpeech(step.fallbackFull);
      }
      // The whole reply is the reference text for the echo guard, not just
      // the last streamed sentence (enqueueSpeech records chunks as it goes).
      if (step.cleanFull.trim()) setLastSpokenReply(step.cleanFull);
      if (queued || ttsPendingRef.current > 0) {
        // The tail utterance still needs its own stall safety net.
        armSpeechSafety();
      } else {
        // Nothing was spoken (muted/disabled/silent reply): clear the interim
        // thinking state right away instead of leaving a stale TTS/voice state.
        settleSpeech(false);
      }
    },
    [enqueueSpeech, armSpeechSafety, setLastSpokenReply, settleSpeech],
  );

  const speakReply = useCallback(
    (text: string) => {
      const clean = sanitizeSpeechText(text);
      // A REST turn is complete in one shot; mark it finalized so no late
      // stream/final events can queue the same reply a second time.
      speechTurnRef.current.resetTurn();
      speechTurnRef.current.suppressUntilNextTurn();
      stopSpeech();
      if (clean.trim()) setLastSpokenReply(clean);
      if (!enqueueSpeech(clean)) {
        // speech disabled/muted: make sure "thinking" does not linger.
        settleSpeech(false);
      }
    },
    [stopSpeech, enqueueSpeech, setLastSpokenReply, settleSpeech],
  );

  const speechRef = useRef({
    speakReply,
    feedSpeechStream,
    finishSpeechStream,
    stopSpeech,
  });
  speechRef.current = {
    speakReply,
    feedSpeechStream,
    finishSpeechStream,
    stopSpeech,
  };

  // Speech was interrupted elsewhere (barge-in, mute, stop button): the
  // utterance queue is already cancelled, so just drop our pending buffer.
  useEffect(() => {
    const onStopped = () => {
      // Stop/mute/barge-in owns the rest of this turn: ignore its final
      // transcript so the cancelled reply cannot start speaking again.
      speechTurnRef.current.suppressUntilNextTurn();
      settleSpeech(true);
    };
    window.addEventListener("jarvis:speech-stopped", onStopped);
    return () => window.removeEventListener("jarvis:speech-stopped", onStopped);
  }, [settleSpeech]);

  const connectWebSocket = useCallback(
    (url: string, token: string) => {
      const ws = new WebSocket(
        `${url.replace("http", "ws")}/events?token=${encodeURIComponent(token)}`,
      );
      wsRef.current = ws;

      ws.onopen = () => {
        setSidecarConnected(true);
        // Backend runs its own state machine silently; mark UI runnable.
        setState("idle");
        clearTimeout(reconnectTimeoutRef.current!);
        reconnectTimeoutRef.current = null;
        // Fetch initial health to set Ollama status.
        fetch(`${url}/health`, {
          headers: { Authorization: `Bearer ${token}` },
        })
          .then((res) => res.json())
          .then((data) => {
            if (typeof data.ollama_healthy === "boolean") {
              setOllamaHealthy(data.ollama_healthy);
            }
            setHealth(data);
            // Surface engine + audio capability status for Models screen.
            const engine = data?.engine as { active?: unknown } | undefined;
            setEngineActive(
              typeof engine?.active === "string" ? engine.active : null,
            );
            const audio = data?.audio as
              | {
                  stt_provider?: unknown;
                  stt_model?: unknown;
                  stt_installed?: unknown;
                  tts_provider?: unknown;
                  tts_installed?: unknown;
                }
              | undefined;
            if (
              audio &&
              typeof audio.stt_provider === "string" &&
              typeof audio.tts_provider === "string"
            ) {
              setAudioStatus({
                stt_provider: audio.stt_provider,
                stt_model:
                  typeof audio.stt_model === "string" ? audio.stt_model : "",
                stt_installed: audio.stt_installed === true,
                tts_provider: audio.tts_provider,
                tts_installed: audio.tts_installed === true,
              });
            }
          })
          .catch(() => {
            // best-effort
          });
        // Fetch installed Ollama models so the dock + Models page can
        // show a real selection instead of "none".
        fetch(`${url}/v1/models`, {
          headers: { Authorization: `Bearer ${token}` },
        })
          .then((res) => res.json())
          .then((data) => {
            const names: string[] = Array.isArray(data.models)
              ? data.models.filter(
                  (m: unknown): m is string =>
                    typeof m === "string" && m.length > 0,
                )
              : [];
            setInstalledModels(names);
            if (typeof data.healthy === "boolean") {
              setOllamaHealthy(data.healthy);
            }
            const preferred: string =
              typeof data.selected === "string" ? data.selected : "";
            if (preferred && names.includes(preferred)) {
              setSelectedModel(preferred);
            } else if (!selectedModelRef.current && names.length > 0) {
              // Auto-select a text chat model. Audio/omni/vision models
              // (lfm3-audio, lfm3-omni, *-vl) answer with scratchpad text, so
              // picking one made every reply a planning trace.
              const chatModel =
                names.find((n) => isChatCapableModel(n)) ?? names[0];
              setSelectedModel(chatModel);
            }
          })
          .catch(() => {
            // best-effort
          });
      };

      ws.onmessage = (event) => {
        try {
          const payload = JSON.parse(event.data);
          const events: AssistantEvent[] = Array.isArray(payload)
            ? (payload as AssistantEvent[])
            : [payload as AssistantEvent];
          for (const ev of events) {
            useAssistantStore
              .getState()
              .pushVoiceTrace(
                "event",
                `${ev.type}${ev.type === "transcript" ? `/${ev.role}` : ""}${
                  ev.type === "transcript" && ev.role === "assistant"
                    ? ` chars=${(ev.text ?? "").length}`
                    : ""
                }`,
              );
            processEvent(ev);
            const activeSpeechTurnId = activeSpeechTurnIdRef.current;
            const eventTurnId =
              ev.type === "stream_chunk" || ev.type === "transcript"
                ? (ev.turn_id ?? "")
                : "";
            const supersededSpeechTurn =
              activeSpeechTurnId !== null &&
              eventTurnId !== "" &&
              eventTurnId !== activeSpeechTurnId;
            // Speak as the answer streams: each completed sentence is queued
            // immediately, so voice starts within a second of the first one.
            if (
              ev.type === "stream_chunk" &&
              ev.delta &&
              !supersededSpeechTurn
            ) {
              speechRef.current.feedSpeechStream(ev.delta);
            }
            if (
              ev.type === "transcript" &&
              ev.role === "assistant" &&
              ev.is_final &&
              ev.text &&
              !supersededSpeechTurn
            ) {
              speechRef.current.finishSpeechStream(ev.text);
              // Final transcript settles the interim thinking state even when
              // speech is muted/disabled (finishSpeechStream handles that).
              // A turn just completed: refresh the saved-session list so the
              // Conversations screen reflects the new message count.
              void useAssistantStore.getState().loadConversationSessions();
            }
          }
        } catch (_) {
          // ignore malformed frames
        }
      };

      ws.onclose = () => {
        setSidecarConnected(false);
        wsRef.current = null;
        if (!reconnectTimeoutRef.current) {
          reconnectTimeoutRef.current = setTimeout(() => {
            reconnectTimeoutRef.current = null;
            connectWebSocket(url, token);
          }, 3000);
        }
      };

      ws.onerror = () => {
        setSidecarConnected(false);
      };
    },
    [
      setSidecarConnected,
      setState,
      processEvent,
      setOllamaHealthy,
      setHealth,
      setInstalledModels,
      setSelectedModel,
      setEngineActive,
      setAudioStatus,
    ],
  );

  // Start the sidecar and connect the WebSocket once the sidecar reports its
  // URL and auth token. This bridges the Tauri command result to the frontend
  // bridge (__jarvisConnectSidecar) so the WebSocket can connect.
  const startSidecar = useCallback(async () => {
    // Guard: only run in Tauri context.
    if (typeof window === "undefined" || !("__TAURI_INTERNALS__" in window)) {
      setLastError({
        code: "not_tauri",
        message:
          "This app must be run inside the Tauri desktop window, not a browser.",
        recoverable: false,
      });
      return;
    }
    try {
      await invoke("start_sidecar");
      // After the sidecar is up, fetch its config (host/port/token).
      const config = await invoke<{
        host: string;
        port: number;
        auth_token: string;
      }>("sidecar_config");
      const url = `http://${config.host}:${config.port}`;
      if (typeof (window as any).__jarvisConnectSidecar === "function") {
        (window as any).__jarvisConnectSidecar(url, config.auth_token);
      } else {
        setSidecarUrl(url);
        setAuthToken(config.auth_token);
      }
    } catch (err) {
      setLastError({
        code: "sidecar_start_failed",
        message: `Failed to start sidecar: ${err}`,
        recoverable: true,
      });
      setSidecarConnected(false);
    }
  }, [setSidecarUrl, setAuthToken, setLastError, setSidecarConnected]);

  // Auto-start the sidecar on mount.
  useEffect(() => {
    startSidecar();
    // eslint-disable-next-line react-hooks/exhaustive-deps
  }, []);

  // Request microphone permission on mount.
  useEffect(() => {
    (async () => {
      try {
        if (navigator.mediaDevices && navigator.mediaDevices.getUserMedia) {
          const stream = await navigator.mediaDevices.getUserMedia({
            audio: true,
          });
          // Permission granted — stop the stream immediately (we just needed permission).
          stream.getTracks().forEach((t) => t.stop());
          setMicPermissionGranted(true);
          setMicEnabled(true);
        } else {
          setMicPermissionGranted(false);
        }
      } catch {
        setMicPermissionGranted(false);
      }
    })();
  }, [setMicPermissionGranted, setMicEnabled]);

  // Listen for Tauri-sidecar started events as a fallback bridge.
  useEffect(() => {
    if (typeof window === "undefined" || !("__TAURI_INTERNALS__" in window))
      return;
    const unlisten = listen<{ url: string; token: string }>(
      "sidecar:started",
      (event) => {
        const payload = event.payload;
        if (typeof (window as any).__jarvisConnectSidecar === "function") {
          (window as any).__jarvisConnectSidecar(payload.url, payload.token);
        } else {
          setSidecarUrl(payload.url);
          setAuthToken(payload.token);
        }
      },
    );
    return () => {
      unlisten.then((u: () => void) => u());
    };
  }, [setSidecarUrl, setAuthToken]);

  // Connect to sidecar WebSocket when told the URL/token
  useEffect(() => {
    if (!sidecarUrl || !authToken) return;
    connectWebSocket(sidecarUrl, authToken);
    return () => {
      wsRef.current?.close();
      wsRef.current = null;
    };
  }, [sidecarUrl, authToken, connectWebSocket]);

  // Expose connect for Tauri command to call after sidecar start
  (window as any).__jarvisConnectSidecar = (url: string, token: string) => {
    setSidecarUrl(url);
    setAuthToken(token);
  };

  const handleSend = useCallback(
    async (textOverride?: string, opts?: { mode?: TurnMode }) => {
      const text = (textOverride ?? inputValueRef.current).trim();
      const trace = useAssistantStore.getState().pushVoiceTrace;
      trace(
        "handle_send",
        `chars=${text.length} mode=${opts?.mode ?? turnMode}`,
      );
      if (!text) {
        trace("handle_send_empty", "no text to send");
        return;
      }
      // Barge-in: stop any ongoing speech before sending.
      speechRef.current.stopSpeech();
      // A new turn starts a fresh speech-stream/dedupe generation.
      speechTurnRef.current.resetTurn();
      // A new turn invalidates the previous reply as echo reference.
      setLastSpokenReply("");
      const turnId = crypto.randomUUID();
      activeSpeechTurnIdRef.current = turnId;
      setCurrentTurnId(turnId);
      setStreamingText("");
      setLiveTranscript(text);
      // Immediate interim feedback: clear any stale listening/advisory status
      // and show "thinking" on the same render as the send, before the
      // backend's state_transition event can arrive.
      useAssistantStore.getState().setVoiceStatus(null);
      setVoiceState("thinking", "speech");
      // Echo the user's message locally right away. The sidecar processes
      // WS turns serially, so the backend confirmation (transcript event
      // with turn_id === turnId) can lag behind in-flight turns; the store
      // dedupes it against this optimistic copy. Without this, typed
      // input looked like it was "not taken" while the queue drained.
      addMessage({
        id: `local-${turnId}`,
        role: "user",
        text,
        timestamp: new Date().toISOString(),
        turn_id: turnId,
        is_final: true,
      });
      if (textOverride === undefined) setInputValue("");
      // Prefer the streaming WebSocket path: exactly one turn, events arrive
      // live. The REST call below is only a fallback when the socket is down.
      trace(
        "ws_state",
        `open=${wsRef.current?.readyState === WebSocket.OPEN} readyState=${String(
          wsRef.current?.readyState ?? "null",
        )}`,
      );
      if (wsRef.current?.readyState === WebSocket.OPEN) {
        try {
          wsRef.current.send(
            JSON.stringify(
              buildUserInputPayload(
                text,
                useAssistantStore.getState().activeConversationId,
                turnId,
                selectedModel,
                // Hands-free auto-submits pass mode "queued" so a VAD blip
                // never cancels the reply being generated; user-initiated
                // sends (typed, push-to-talk) use the Settings turnMode.
                opts?.mode ?? turnMode,
              ),
            ),
          );
          trace("ws_sent", `turn=${turnId.slice(0, 8)}`);
          return;
        } catch (err) {
          trace("ws_send_failed", String(err));
          // fall through to REST
        }
      }
      trace("rest_fallback", `sidecar=${sidecarUrl ?? "null"}`);
      // Authoritative fallback: POST /v1/chat, then feed returned events
      // through the same store reducer the WS path uses.
      try {
        if (!sidecarUrl || !authToken) {
          setVoiceState("off", "speech");
          setLastError({
            code: "sidecar_disconnected",
            message:
              "Sidecar is not connected yet. Wait for “sidecar connected”.",
            recoverable: true,
          });
          return;
        }
        const postChat = async (token: string) =>
          fetch(`${sidecarUrl}/v1/chat`, {
            method: "POST",
            headers: {
              "Content-Type": "application/json",
              Authorization: `Bearer ${token}`,
            },
            body: JSON.stringify({
              user_input: text,
              conversation_id:
                useAssistantStore.getState().activeConversationId,
              request_id: turnId,
              model: selectedModel ?? undefined,
            }),
          });
        let res = await postChat(authToken);
        if (res.status === 401) {
          // Token mismatch (stale/rotated sidecar token): refresh the
          // sidecar config once and retry before surfacing an error.
          try {
            const cfg = (await invoke("sidecar_config")) as {
              host: string;
              port: number;
              auth_token: string;
            };
            const freshUrl = `http://${cfg.host}:${cfg.port}`;
            setSidecarUrl(freshUrl);
            setAuthToken(cfg.auth_token);
            res = await postChat(cfg.auth_token);
          } catch {
            // fall through to the status check below with the original 401
          }
        }
        if (!res.ok) {
          trace("rest_http_error", `status=${res.status}`);
          throw new Error(`chat HTTP ${res.status}`);
        }
        const data = await res.json();
        const events = Array.isArray(data.events) ? data.events : [];
        trace("rest_ok", `events=${events.length}`);
        for (const ev of events) processEvent(ev as AssistantEvent);
        void useAssistantStore.getState().loadConversationSessions();
        // Iron-Man touch: speak the assistant's final reply out loud.
        const reply = [...events]
          .reverse()
          .find(
            (e: { type?: string; role?: string; text?: string }) =>
              e?.type === "transcript" && e?.role === "assistant" && e?.text,
          )?.text as string | undefined;
        if (reply) speakReply(reply);
        else {
          setIsSpeaking(false);
          setVoiceState("off", "speech");
        }
      } catch (err) {
        setVoiceState("off", "speech");
        setLastError({
          code: "chat_failed",
          message: `Typed chat failed: ${err}`,
          recoverable: true,
        });
      }
    },
    [
      sidecarUrl,
      authToken,
      selectedModel,
      turnMode,
      setSidecarUrl,
      setAuthToken,
      setCurrentTurnId,
      setStreamingText,
      setLiveTranscript,
      setVoiceState,
      addMessage,
      processEvent,
      setLastError,
      setIsSpeaking,
      speakReply,
      setLastSpokenReply,
    ],
  );

  const handleApprove = useCallback(() => {
    wsRef.current?.send(
      JSON.stringify({
        type: "approval",
        decision: "approved_once",
        request_id: pendingApproval?.request_id ?? crypto.randomUUID(),
      }),
    );
  }, [pendingApproval]);

  const handleDeny = useCallback(() => {
    wsRef.current?.send(
      JSON.stringify({
        type: "approval",
        decision: "denied",
        request_id: pendingApproval?.request_id ?? crypto.randomUUID(),
      }),
    );
  }, [pendingApproval]);

  return (
    <div className="command-shell min-h-screen bg-surface-deep font-sans text-light selection:bg-accent-cyan/30">
      <a href="#main-content" id="skip-to-content">
        Skip to content
      </a>

      {/* Left navigation */}
      <LeftNav onOpenGuide={openOnboarding} />

      {/* Main content area */}
      <main
        id="main-content"
        className={`command-main relative min-h-[calc(100vh-80px)] flex-1 p-6 pb-28 ${
          layoutPrefs.navCollapsed ? "md:pl-16" : "md:pl-64"
        }`}
        role="main"
        aria-label="Main content"
      >
        <RightPanel />

        {/* Telemetry header: title + live state, sidecar, Ollama,
            model, mic badges and audio level meter. */}
        <TelemetryHeader
          title={screenTitle(activeScreen)}
          subtitle={screenSubtitle(activeScreen)}
          onOpenGuide={openOnboarding}
        />

        <div className="command-workspace">
          <div className="command-primary">{renderScreen()}</div>
          <aside
            className="command-rail scrollbar-hud"
            aria-label="Command deck"
            tabIndex={0}
          >
            <CommandRail />
          </aside>
        </div>

        {/* Approval card (floating, centered) */}
        {pendingApproval && (
          <div className="fixed inset-0 z-50 flex items-center justify-center p-4 pointer-events-none">
            <div className="pointer-events-auto w-full max-w-md">
              <ApprovalCardDisplay
                onApproveOnce={handleApprove}
                onRemember={() => {
                  wsRef.current?.send(
                    JSON.stringify({
                      type: "approval",
                      decision: "remembered",
                      request_id:
                        pendingApproval?.request_id ?? crypto.randomUUID(),
                    }),
                  );
                  setPendingApproval(null);
                }}
                onDeny={handleDeny}
                onCancel={() => {
                  wsRef.current?.send(
                    JSON.stringify({
                      type: "approval",
                      decision: "cancelled",
                      request_id:
                        pendingApproval?.request_id ?? crypto.randomUUID(),
                    }),
                  );
                  setPendingApproval(null);
                }}
              />
            </div>
          </div>
        )}

        {/* Error banner */}
        {lastError && (
          <div
            className="hud-alert fixed left-1/2 top-6 z-50 w-full max-w-lg -translate-x-1/2 p-4"
            role="alert"
          >
            <div className="flex items-start gap-3">
              <span className="text-status-error" aria-hidden="true">
                ⚠
              </span>
              <div className="min-w-0 flex-1">
                <p className="text-sm font-medium text-light">
                  {lastError.code}
                </p>
                <p className="break-words text-xs text-status-idle">
                  {lastError.message}
                </p>
              </div>
              {lastError.recoverable && (
                <Button variant="ghost" size="sm" onClick={clearLastError}>
                  Dismiss
                </Button>
              )}
            </div>
          </div>
        )}
      </main>

      {/* Bottom interaction dock — controlled input lives in App so
          Send always transmits what the user typed. */}
      <BottomDock
        onSendMessage={handleSend}
        inputValue={inputValue}
        onInputChange={onInputChange}
      />

      {/* Global desktop-action overlays (fixed-position, pointer-events aware). */}
      <AnnotationCanvas />
      <CompanionOverlay />
      <ConfirmationPill />

      {/* First-run guide, reopenable from the nav/header/home card. */}
      <OnboardingModal open={onboardingOpen} onClose={closeOnboarding} />
    </div>
  );

  function screenTitle(screen: string) {
    const titles: Record<string, string> = {
      home: "Home",
      conversations: "Conversations",
      memory: "Memory",
      knowledge: "Knowledge",
      automations: "Automations",
      activity: "Activity",
      models: "Models",
      settings: "Settings",
    };
    return titles[screen] || "Home";
  }

  function screenSubtitle(screen: string) {
    const subtitles: Record<string, string> = {
      home: "Assistant status and quick actions",
      conversations: "Your conversation history",
      memory: "Explicit long-term memories",
      knowledge: "Indexed documents and RAG",
      automations: "Reminders, timers, and scheduled tasks",
      activity: "Action history and audit log",
      models: "Ollama models and configuration",
      settings: "Application settings",
    };
    return subtitles[screen] || "";
  }

  function renderScreen() {
    switch (activeScreen) {
      case "home":
        return <HomeDashboard onOpenGuide={openOnboarding} />;
      case "conversations":
        return <ConversationsScreen />;
      case "memory":
        return <MemoryScreen />;
      case "knowledge":
        return <KnowledgeScreen />;
      case "automations":
        return <AutomationsScreen />;
      case "activity":
        return <ActivityScreen />;
      case "models":
        return <ModelsScreen />;
      case "settings":
        return <SettingsScreen />;
      default:
        return <HomeDashboard />;
    }
  }
}

/* ---- Screen placeholders ---- */
function relativeTime(iso: string): string {
  const then = Date.parse(iso);
  if (Number.isNaN(then)) return "";
  const diffMs = Date.now() - then;
  if (diffMs < 60_000) return "just now";
  const minutes = Math.floor(diffMs / 60_000);
  if (minutes < 60) return `${minutes}m ago`;
  const hours = Math.floor(minutes / 60);
  if (hours < 24) return `${hours}h ago`;
  const days = Math.floor(hours / 24);
  if (days < 7) return `${days}d ago`;
  return new Date(then).toLocaleDateString();
}

function ConversationsScreen() {
  const messages = useAssistantStore((s) => s.messages);
  const rawStreamingText = useAssistantStore((s) => s.streamingText);
  const streamingText = stripAssistantToolBlocks(rawStreamingText);
  const liveTranscript = useAssistantStore((s) => s.liveTranscript);
  const activeConversationId = useAssistantStore((s) => s.activeConversationId);
  const conversationSessions = useAssistantStore((s) => s.conversationSessions);
  const conversationsError = useAssistantStore((s) => s.conversationsError);
  const loadConversationSessions = useAssistantStore(
    (s) => s.loadConversationSessions,
  );
  const loadConversation = useAssistantStore((s) => s.loadConversation);
  const startNewSession = useAssistantStore((s) => s.startNewSession);

  useEffect(() => {
    void loadConversationSessions();
  }, [loadConversationSessions]);

  return (
    <Card className="hud-screen-card">
      <CardHeader title="Conversations" subtitle="Your conversation history" />
      <div className="p-4 grid gap-4 md:grid-cols-[16rem_1fr]">
        {/* Saved sessions — persisted by the sidecar, reopenable after restart. */}
        <div className="space-y-2">
          <Button
            type="button"
            variant="primary"
            size="sm"
            className="w-full"
            onClick={startNewSession}
          >
            New session
          </Button>
          {conversationsError ? (
            <p className="text-xs text-status-error" role="status">
              {conversationsError}
            </p>
          ) : null}
          <ul className="space-y-1 max-h-[60vh] overflow-y-auto">
            {conversationSessions.length === 0 && !conversationsError ? (
              <li className="text-xs text-surface-panel">
                No saved sessions yet.
              </li>
            ) : null}
            {conversationSessions.map((session) => (
              <li key={session.id}>
                <button
                  type="button"
                  onClick={() => void loadConversation(session.id)}
                  className={`w-full rounded-lg px-3 py-2 text-left text-sm transition-colors ${
                    session.id === activeConversationId
                      ? "bg-accent-blue/20 text-light"
                      : "text-light hover:bg-surface-panel hover:text-accent-cyan"
                  }`}
                  title={session.title}
                >
                  <span className="block truncate">{session.title}</span>
                  <span className="block text-[11px] text-surface-panel">
                    {relativeTime(session.updatedAt)}
                    {session.messageCount > 0
                      ? ` · ${session.messageCount} messages`
                      : ""}
                  </span>
                </button>
              </li>
            ))}
          </ul>
        </div>
        <div className="p-4 space-y-2 text-sm max-h-[60vh] overflow-y-auto">
          {messages.length === 0 && !streamingText && !liveTranscript ? (
            <p className="text-surface-panel">
              No messages yet. Type below or use push-to-talk.
            </p>
          ) : (
            messages.map((m) => (
              <div
                key={m.id}
                className={m.role === "user" ? "text-right" : "text-left"}
              >
                <span
                  className={
                    m.role === "user"
                      ? "inline-block bg-accent-blue/20 rounded-lg px-3 py-1.5 text-light"
                      : "inline-block bg-surface-deep border border-surface-panel rounded-lg px-3 py-1.5 text-light"
                  }
                >
                  {m.text}
                </span>
                <button
                  type="button"
                  onClick={() => {
                    try {
                      navigator.clipboard?.writeText(m.text);
                    } catch {
                      // ignore
                    }
                  }}
                  className="ml-2 text-xs text-surface-panel hover:text-accent-cyan"
                  title="Copy"
                  aria-label="Copy message text"
                >
                  ⎘
                </button>
              </div>
            ))
          )}
          {streamingText ? (
            <div className="text-left">
              <span className="inline-block bg-surface-deep border border-surface-panel rounded-lg px-3 py-1.5 text-light opacity-80">
                {streamingText}
                <span className="typing-cursor" aria-hidden="true" />
              </span>
            </div>
          ) : null}
        </div>
      </div>
    </Card>
  );
}
function MemoryScreen() {
  return (
    <Card className="hud-screen-card">
      <CardHeader title="Memory" subtitle="Explicit long-term memories" />
      <div className="p-4 text-surface-panel text-sm">
        Memory CRUD will render here. Memories are stored locally and can be
        edited/deleted.
      </div>
    </Card>
  );
}
function KnowledgeScreen() {
  return (
    <Card className="hud-screen-card">
      <CardHeader title="Knowledge" subtitle="Indexed documents and RAG" />
      <div className="p-4 text-surface-panel text-sm">
        Document indexing and retrieval will render here.
      </div>
    </Card>
  );
}
function AutomationsScreen() {
  return (
    <Card className="hud-screen-card">
      <CardHeader title="Automations" subtitle="Reminders and timers" />
      <div className="p-4 text-surface-panel text-sm">
        Scheduler UI will render here (Phase 8 backend ready).
      </div>
    </Card>
  );
}
function ActivityScreen() {
  return (
    <div className="space-y-4">
      <Card className="hud-screen-card">
        <CardHeader title="Activity" subtitle="Action history and audit log" />
        <div className="p-4 text-surface-panel text-sm">
          Activity log will render here with filters and clear history.
        </div>
      </Card>
      <Card className="hud-screen-card">
        <CardHeader
          title="Action steps"
          subtitle="Latest script outcomes, pending confirmations, and tasks"
        />
        <div className="p-4">
          <TaskSteps />
        </div>
      </Card>
      <ClocksPanel />
    </div>
  );
}
function ModelsScreen() {
  const {
    installedModels,
    setInstalledModels,
    selectedModel,
    setSelectedModel,
    ollamaHealthy,
    sidecarUrl,
    authToken,
    setOllamaHealthy,
    setLastError,
    engineActive,
    audioStatus,
  } = useAssistantStore();
  const [selectError, setSelectError] = useState<string | null>(null);
  const [refreshing, setRefreshing] = useState(false);

  const refreshModels = useCallback(async () => {
    if (!sidecarUrl || !authToken) return;
    setRefreshing(true);
    setSelectError(null);
    try {
      const res = await fetch(`${sidecarUrl}/v1/models`, {
        headers: { Authorization: `Bearer ${authToken}` },
      });
      if (!res.ok) throw new Error(`models HTTP ${res.status}`);
      const data = await res.json();
      const names: string[] = Array.isArray(data.models)
        ? data.models.filter(
            (m: unknown): m is string => typeof m === "string" && m.length > 0,
          )
        : [];
      setInstalledModels(names);
      if (typeof data.healthy === "boolean") {
        setOllamaHealthy(data.healthy);
      }
      if (typeof data.selected === "string" && data.selected) {
        setSelectedModel(data.selected);
      }
    } catch (err) {
      setSelectError(`Refresh failed: ${err}`);
    } finally {
      setRefreshing(false);
    }
  }, [
    sidecarUrl,
    authToken,
    setInstalledModels,
    setOllamaHealthy,
    setSelectedModel,
  ]);

  const selectModel = useCallback(
    async (name: string) => {
      if (!sidecarUrl || !authToken) return;
      setSelectError(null);
      try {
        const res = await fetch(`${sidecarUrl}/v1/models/select`, {
          method: "POST",
          headers: {
            "Content-Type": "application/json",
            Authorization: `Bearer ${authToken}`,
          },
          body: JSON.stringify({ model: name }),
        });
        if (!res.ok) {
          // Surface the sidecar's own explanation ("audio models cannot hold a
          // conversation") instead of a bare "select HTTP 400".
          const body = (await res.json().catch(() => null)) as {
            detail?: unknown;
          } | null;
          const detail = typeof body?.detail === "string" ? body.detail : "";
          throw new Error(detail || `select HTTP ${res.status}`);
        }
        const data = await res.json();
        if (typeof data.selected === "string" && data.selected) {
          setSelectedModel(data.selected);
        } else {
          setSelectedModel(name);
        }
      } catch (err) {
        const message = `Could not select ${name}: ${err}`;
        setSelectError(message);
        setLastError({
          code: "model_select_failed",
          message,
          recoverable: true,
        });
      }
    },
    [sidecarUrl, authToken, setSelectedModel, setLastError],
  );

  return (
    <div className="space-y-4">
      <Card className="hud-screen-card">
        <CardHeader
          title="Models"
          subtitle={
            ollamaHealthy
              ? `${installedModels.length} installed model${installedModels.length === 1 ? "" : "s"}`
              : "Ollama unavailable — start Ollama to load models"
          }
        />
        <div className="p-4 space-y-2">
          <div className="flex items-center justify-between pb-2">
            <span className="text-xs text-surface-panel">
              Active engine: {engineActive ?? "unknown"}
            </span>
            <Button
              variant="ghost"
              size="sm"
              onClick={() => {
                void refreshModels();
              }}
              disabled={refreshing}
            >
              {refreshing ? "Refreshing…" : "Refresh"}
            </Button>
          </div>
          {selectError && (
            <p className="text-xs text-status-error" role="alert">
              {selectError}
            </p>
          )}
          {installedModels.length === 0 ? (
            <p className="text-surface-panel text-sm">
              No models loaded yet. Connect the sidecar with Ollama running and
              models will appear here.
            </p>
          ) : (
            installedModels.map((name) => {
              const active = name === selectedModel;
              const chatCapable = isChatCapableModel(name);
              return (
                <div
                  key={name}
                  className={`flex items-center justify-between rounded-lg border px-3 py-2 text-sm ${
                    active
                      ? "border-accent-cyan/50 bg-accent-cyan/10 text-light"
                      : "border-surface-panel text-surface-panel"
                  }`}
                >
                  <span className="truncate">{name}</span>
                  {active ? (
                    <Badge variant="ok">selected</Badge>
                  ) : chatCapable ? (
                    <Button
                      variant="ghost"
                      size="sm"
                      onClick={() => {
                        void selectModel(name);
                      }}
                    >
                      Select
                    </Button>
                  ) : (
                    // Selecting one used to fail with a bare "HTTP 400".
                    <Badge variant="idle">speech/vision only</Badge>
                  )}
                </div>
              );
            })
          )}
        </div>
      </Card>
      <Card className="hud-screen-card">
        <CardHeader
          title="Audio providers"
          subtitle="Local speech pipeline status"
        />
        <div className="p-4 space-y-2 text-sm">
          {audioStatus ? (
            <>
              <div className="flex items-center justify-between">
                <span className="text-surface-panel">
                  STT: {audioStatus.stt_provider} ({audioStatus.stt_model})
                </span>
                <Badge variant={audioStatus.stt_installed ? "ok" : "idle"}>
                  {audioStatus.stt_installed ? "ready" : "not installed"}
                </Badge>
              </div>
              <div className="flex items-center justify-between">
                <span className="text-surface-panel">
                  TTS: {audioStatus.tts_provider}
                </span>
                <Badge variant={audioStatus.tts_installed ? "ok" : "idle"}>
                  {audioStatus.tts_installed ? "ready" : "not installed"}
                </Badge>
              </div>
            </>
          ) : (
            <p className="text-surface-panel text-sm">
              Audio status appears here once the sidecar connects.
            </p>
          )}
        </div>
      </Card>
    </div>
  );
}
const CLOUD_CREDENTIAL_PROVIDERS = [
  { id: "openai", label: "OpenAI" },
  { id: "anthropic", label: "Anthropic" },
  { id: "gemini", label: "Google Gemini" },
  { id: "openai_compatible", label: "OpenAI-compatible endpoint" },
] as const;

type CloudCredentialId = (typeof CLOUD_CREDENTIAL_PROVIDERS)[number]["id"];

function CredentialSettings() {
  const [values, setValues] = useState<Record<CloudCredentialId, string>>({
    openai: "",
    anthropic: "",
    gemini: "",
    openai_compatible: "",
  });
  const [stored, setStored] = useState<
    Record<CloudCredentialId, boolean | null>
  >({
    openai: null,
    anthropic: null,
    gemini: null,
    openai_compatible: null,
  });
  const [busy, setBusy] = useState<CloudCredentialId | null>(null);
  const [notice, setNotice] = useState("");
  const [baseUrl, setBaseUrl] = useState("https://api.openai.com/v1");
  const [connected, setConnected] = useState<
    Record<CloudCredentialId, boolean>
  >({
    openai: false,
    anthropic: false,
    gemini: false,
    openai_compatible: false,
  });

  const refreshStatus = useCallback(async () => {
    const entries = await Promise.all(
      CLOUD_CREDENTIAL_PROVIDERS.map(async (provider) => {
        try {
          const exists = await invoke<boolean>("cloud_credential_status", {
            providerId: provider.id,
          });
          return [provider.id, exists] as const;
        } catch {
          return [provider.id, null] as const;
        }
      }),
    );
    setStored((current) => ({
      ...current,
      ...Object.fromEntries(entries),
    }));
  }, []);

  useEffect(() => {
    void refreshStatus();
  }, [refreshStatus]);

  const saveCredential = async (providerId: CloudCredentialId) => {
    const secret = values[providerId];
    if (!secret.trim()) {
      setNotice("Enter a credential before saving.");
      return;
    }
    setBusy(providerId);
    setNotice("");
    try {
      if (
        connected[providerId] &&
        (providerId === "openai" || providerId === "openai_compatible")
      ) {
        await invoke("deactivate_cloud_provider", { providerId });
        setConnected((current) => ({ ...current, [providerId]: false }));
      }
      await invoke("store_cloud_credential", { providerId, secret });
      setValues((current) => ({ ...current, [providerId]: "" }));
      setStored((current) => ({ ...current, [providerId]: true }));
      setNotice("Credential saved in the operating-system vault.");
    } catch {
      setNotice(
        "Could not save the credential. Check that your OS credential store is available.",
      );
    } finally {
      setValues((current) => ({ ...current, [providerId]: "" }));
      setBusy(null);
    }
  };

  const activateCredential = async (providerId: CloudCredentialId) => {
    if (providerId !== "openai" && providerId !== "openai_compatible") {
      setNotice("This provider adapter is not available yet.");
      return;
    }
    if (providerId === "openai_compatible" && !baseUrl.trim()) {
      setNotice("Enter an HTTPS base URL for the compatible provider.");
      return;
    }
    setBusy(providerId);
    setNotice("");
    try {
      await invoke("activate_cloud_provider", {
        providerId,
        baseUrl: providerId === "openai_compatible" ? baseUrl.trim() : null,
      });
      setConnected((current) => ({ ...current, [providerId]: true }));
      setNotice(
        "Provider credential delivered to the sidecar securely. Cloud routing remains disabled until explicitly enabled.",
      );
    } catch {
      setNotice(
        "Could not activate the provider. Confirm JARVIS is running and the credential is stored.",
      );
    } finally {
      setBusy(null);
    }
  };

  const removeCredential = async (providerId: CloudCredentialId) => {
    setBusy(providerId);
    setNotice("");
    try {
      if (providerId === "openai" || providerId === "openai_compatible") {
        await invoke("deactivate_cloud_provider", { providerId });
        setConnected((current) => ({ ...current, [providerId]: false }));
      }
      await invoke("delete_cloud_credential", { providerId });
      setStored((current) => ({ ...current, [providerId]: false }));
      setNotice(
        "Credential removed from the operating-system vault and sidecar.",
      );
    } catch {
      setNotice(
        "Could not fully disconnect the provider. The stored credential was retained when disconnection failed.",
      );
    } finally {
      setBusy(null);
    }
  };

  return (
    <Card className="hud-screen-card">
      <CardHeader
        title="Cloud provider credentials"
        subtitle="Stored in your operating-system credential vault"
      />
      <div className="p-4 space-y-4 text-sm">
        <p className="text-xs text-surface-panel">
          Keys are never written to JARVIS settings or browser storage. JARVIS
          can check whether a key exists, but the interface cannot read it back.
          Saving a key does not enable cloud routing.
        </p>
        {CLOUD_CREDENTIAL_PROVIDERS.map((provider) => (
          <div
            key={provider.id}
            className="space-y-2 border-b border-surface-panel pb-3 last:border-0"
          >
            <div className="flex flex-wrap items-center justify-between gap-2">
              <span className="font-medium text-light">{provider.label}</span>
              <span className="text-xs text-surface-panel" role="status">
                {stored[provider.id] === null
                  ? "Vault status unavailable"
                  : stored[provider.id]
                    ? "Credential stored"
                    : "No credential stored"}
              </span>
            </div>
            {provider.id === "openai_compatible" ? (
              <input
                type="url"
                value={baseUrl}
                onChange={(event) => setBaseUrl(event.target.value)}
                placeholder="https://provider.example/v1"
                aria-label="OpenAI-compatible base URL"
                className="w-full rounded-lg border border-surface-panel bg-surface-deep px-3 py-2 text-light"
              />
            ) : null}
            {provider.id !== "openai" && provider.id !== "openai_compatible" ? (
              <p className="text-xs text-surface-panel">
                Credential vault storage is available; this provider adapter is
                not implemented yet.
              </p>
            ) : null}
            <div className="flex flex-wrap gap-2">
              <input
                type="password"
                autoComplete="new-password"
                spellCheck={false}
                value={values[provider.id]}
                onChange={(event) =>
                  setValues((current) => ({
                    ...current,
                    [provider.id]: event.target.value,
                  }))
                }
                placeholder="Paste API key"
                aria-label={provider.label + " API key"}
                className="min-w-0 flex-1 rounded-lg border border-surface-panel bg-surface-deep px-3 py-2 text-light"
              />
              <Button
                variant="primary"
                size="sm"
                disabled={busy !== null || !values[provider.id].trim()}
                onClick={() => void saveCredential(provider.id)}
              >
                {busy === provider.id ? "Saving…" : "Save"}
              </Button>
              {provider.id === "openai" ||
              provider.id === "openai_compatible" ? (
                <Button
                  variant="ghost"
                  size="sm"
                  disabled={
                    busy !== null ||
                    stored[provider.id] !== true ||
                    connected[provider.id]
                  }
                  onClick={() => void activateCredential(provider.id)}
                >
                  {connected[provider.id]
                    ? "Connected"
                    : busy === provider.id
                      ? "Connecting…"
                      : "Connect"}
                </Button>
              ) : null}
              <Button
                variant="danger"
                size="sm"
                disabled={busy !== null || stored[provider.id] !== true}
                onClick={() => void removeCredential(provider.id)}
              >
                Remove
              </Button>
            </div>
          </div>
        ))}
        {notice ? (
          <p
            className="text-xs text-surface-panel"
            role="status"
            aria-live="polite"
          >
            {notice}
          </p>
        ) : null}
      </div>
    </Card>
  );
}

function SettingsScreen() {
  const {
    speechEnabled,
    setSpeechEnabled,
    micEnabled,
    setMicEnabled,
    micPermissionGranted,
    setMicPermissionGranted,
    reducedMotion,
    setReducedMotion,
    inputDeviceId,
    setInputDeviceId,
    browserSttEnabled,
    setBrowserSttEnabled,
    dictationMode,
    setDictationMode,
    turnMode,
    setTurnMode,
  } = useAssistantStore();
  const { prefs: layoutPrefs, update: updateLayout } = useLayoutPrefs();
  const [micDevices, setMicDevices] = useState<MediaDeviceInfo[]>([]);
  const [accentSelection, setAccentSelection] = useState<AccentSelection>(() =>
    loadAccent(),
  );
  const updateAccent = (next: AccentSelection) => {
    setAccentSelection(next);
    applyAccent(next);
  };

  // Enumerate input devices once permission is granted.
  useEffect(() => {
    if (!micPermissionGranted) return;
    let cancelled = false;
    const load = async () => {
      try {
        const devs = await navigator.mediaDevices.enumerateDevices();
        if (cancelled) return;
        setMicDevices(devs.filter((d) => d.kind === "audioinput"));
      } catch {
        // ignore
      }
    };
    void load();
    navigator.mediaDevices?.addEventListener?.("devicechange", load);
    return () => {
      cancelled = true;
      navigator.mediaDevices?.removeEventListener?.("devicechange", load);
    };
  }, [micPermissionGranted]);

  // Persist selected mic to localStorage.
  useEffect(() => {
    try {
      if (inputDeviceId) {
        window.localStorage.setItem("jarvis.inputDeviceId", inputDeviceId);
      } else {
        window.localStorage.removeItem("jarvis.inputDeviceId");
      }
    } catch {
      // ignore
    }
  }, [inputDeviceId]);
  return (
    <div className="space-y-4">
      <Card className="hud-screen-card">
        <CardHeader title="Appearance" subtitle="HUD accent color" />
        <div className="p-4 space-y-3 text-sm">
          <div
            className="flex flex-wrap gap-2"
            role="group"
            aria-label="Accent color presets"
          >
            {ACCENT_PRESETS.map((preset) => (
              <button
                key={preset.id}
                type="button"
                onClick={() =>
                  updateAccent({ preset: preset.id, hue: accentSelection.hue })
                }
                aria-pressed={accentSelection.preset === preset.id}
                title={preset.label}
                aria-label={`${preset.label} accent`}
                className={`w-9 h-9 rounded-full border-2 transition-transform ${
                  accentSelection.preset === preset.id
                    ? "border-light scale-110"
                    : "border-transparent"
                }`}
                style={{
                  backgroundColor: `rgb(${preset.accent[0]} ${preset.accent[1]} ${preset.accent[2]})`,
                }}
              />
            ))}
          </div>
          <label className="flex items-center justify-between gap-4">
            <span className="text-light">
              Custom hue
              <span className="block text-xs text-surface-panel">
                Fine-tune the accent; switches to the custom color.
              </span>
            </span>
            <input
              type="range"
              min={0}
              max={359}
              value={accentSelection.hue}
              onChange={(e) =>
                updateAccent({
                  preset: "custom",
                  hue: Number(e.target.value),
                })
              }
              aria-label="Custom accent hue"
            />
          </label>
        </div>
      </Card>
      <Card className="hud-screen-card">
        <CardHeader title="Settings" subtitle="Voice and interface" />
        <div className="p-4 space-y-3 text-sm">
          <label className="flex items-center justify-between gap-4">
            <span className="text-light">
              Speak replies out loud
              <span className="block text-xs text-surface-panel">
                Uses your system voice. Captions always stay on screen.
              </span>
            </span>
            <input
              type="checkbox"
              checked={speechEnabled}
              onChange={(e) => setSpeechEnabled(e.target.checked)}
              aria-label="Speak replies out loud"
            />
          </label>
          <label className="flex items-center justify-between gap-4">
            <span className="text-light">
              Microphone enabled
              <span className="block text-xs text-surface-panel">
                {micPermissionGranted
                  ? "Permission granted by the browser."
                  : "Permission not granted yet — allow it when prompted."}
              </span>
            </span>
            <input
              type="checkbox"
              checked={micEnabled}
              onChange={(e) => setMicEnabled(e.target.checked)}
              aria-label="Microphone enabled"
            />
          </label>
          <label className="flex items-center justify-between gap-4">
            <span className="text-light">
              Reduced motion
              <span className="block text-xs text-surface-panel">
                Still orb and waveform; calms non-essential animation.
              </span>
            </span>
            <input
              type="checkbox"
              checked={reducedMotion}
              onChange={(e) => setReducedMotion(e.target.checked)}
              aria-label="Reduced motion"
            />
          </label>
          <label className="flex items-center justify-between gap-4">
            <span className="text-light">
              Browser voice recognition
              <span className="block text-xs text-surface-panel">
                Uses the browser's cloud STT (requires internet). Off = offline.
              </span>
            </span>
            <input
              type="checkbox"
              checked={browserSttEnabled}
              onChange={(e) => setBrowserSttEnabled(e.target.checked)}
              aria-label="Browser voice recognition"
            />
          </label>
          <label className="flex items-center justify-between gap-4">
            <span className="text-light">
              Reply mode
              <span className="block text-xs text-surface-panel">
                Interrupt: a new question cancels the current answer. Queued:
                answers finish strictly one at a time.
              </span>
            </span>
            <select
              value={turnMode}
              onChange={(e) =>
                setTurnMode(
                  e.target.value === "queued" ? "queued" : "interrupt",
                )
              }
              aria-label="Reply mode"
              className="rounded border border-surface-panel bg-surface-deep px-2 py-1 text-light"
            >
              <option value="interrupt">Interrupt</option>
              <option value="queued">Queued</option>
            </select>
          </label>
        </div>
      </Card>
      <Card className="hud-screen-card">
        <CardHeader title="Layout" subtitle="Adaptive workspace" />
        <div className="p-4 space-y-3 text-sm">
          <label className="flex items-center justify-between gap-4">
            <span className="text-light">
              Collapse navigation
              <span className="block text-xs text-surface-panel">
                Icon-only sidebar for more workspace.
              </span>
            </span>
            <input
              type="checkbox"
              checked={layoutPrefs.navCollapsed}
              onChange={(e) => updateLayout({ navCollapsed: e.target.checked })}
              aria-label="Collapse navigation"
            />
          </label>
          <label className="flex items-center justify-between gap-4">
            <span className="text-light">
              Compact mode
              <span className="block text-xs text-surface-panel">
                Tighter spacing throughout the UI.
              </span>
            </span>
            <input
              type="checkbox"
              checked={layoutPrefs.compact}
              onChange={(e) => updateLayout({ compact: e.target.checked })}
              aria-label="Compact mode"
            />
          </label>
          <label className="flex flex-col gap-2">
            <span className="text-light">
              Panel transparency
              <span className="block text-xs text-surface-panel">
                Glass effect for side panels (
                {Math.round(layoutPrefs.panelOpacity * 100)}%).
              </span>
            </span>
            <input
              type="range"
              min={40}
              max={100}
              value={Math.round(layoutPrefs.panelOpacity * 100)}
              onChange={(e) =>
                updateLayout({ panelOpacity: Number(e.target.value) / 100 })
              }
              aria-label="Panel transparency"
            />
          </label>
        </div>
      </Card>
      <Card className="hud-screen-card">
        <CardHeader title="Microphone" subtitle="Input device selection" />
        <div className="p-4 space-y-3 text-sm">
          {!micPermissionGranted && (
            <Button
              variant="primary"
              size="sm"
              onClick={async () => {
                try {
                  const stream = await navigator.mediaDevices.getUserMedia({
                    audio: true,
                  });
                  stream.getTracks().forEach((t) => t.stop());
                  setMicPermissionGranted(true);
                  // Capture works, so the mic status indicator must say so.
                  setMicEnabled(true);
                } catch {
                  setMicPermissionGranted(false);
                }
              }}
            >
              Grant microphone access
            </Button>
          )}
          {micPermissionGranted && (
            <>
              <label className="flex flex-col gap-2">
                <span className="text-light">
                  Input device
                  <span className="block text-xs text-surface-panel">
                    Used for the audio meter and speech recognition.
                  </span>
                </span>
                <select
                  className="rounded-lg border border-surface-panel bg-surface-deep py-2 px-3 text-sm text-light"
                  value={inputDeviceId ?? ""}
                  onChange={(e) => setInputDeviceId(e.target.value || null)}
                  aria-label="Input device"
                >
                  <option value="">System default</option>
                  {micDevices.map((d) => (
                    <option key={d.deviceId} value={d.deviceId}>
                      {d.label || `Microphone ${d.deviceId.slice(0, 6)}`}
                    </option>
                  ))}
                </select>
              </label>
              {micDevices.length === 0 && (
                <p className="text-xs text-surface-panel">
                  No devices listed yet — grant access above.
                </p>
              )}
            </>
          )}
          <label className="flex items-center justify-between gap-4">
            <span className="text-light">
              Dictation mode (voice → text)
              <span className="block text-xs text-surface-panel">
                Off by default: push-to-talk auto-sends your sentence, no Send
                press needed. Turn this on to fill the input box for review
                instead. Hands-free always sends.
              </span>
            </span>
            <input
              type="checkbox"
              checked={dictationMode}
              onChange={(e) => setDictationMode(e.target.checked)}
              aria-label="Dictation mode"
            />
          </label>
          <VoiceTracePanel />
        </div>
      </Card>
      <CredentialSettings />
      <Card className="hud-screen-card">
        <CardHeader
          title="Desktop actions"
          subtitle="Choose how JARVIS may act on this computer"
        />
        <div className="p-4 space-y-3 text-sm">
          <ModeSwitcher />
          <p className="text-xs text-surface-panel">
            Dry run plans every step without touching the desktop. Background
            allows non-pointer actions only. Guide annotates the screen and
            never clicks or types. Drive executes scripts for real. Sensitive
            actions always pause for confirmation and time out safely if not
            approved.
          </p>
        </div>
      </Card>
      <UserDataPanel />
      <DoctorPanel />
      <Card className="hud-screen-card">
        <CardHeader
          title="Privacy"
          subtitle="Everything stays on this machine"
        />
        <div className="p-4 text-sm text-light">
          <p className="text-xs text-surface-panel">
            Microphone audio, transcription, inference, and memory are local.
            Raw audio is never retained. Telemetry is off.
          </p>
        </div>
      </Card>
    </div>
  );
}

/**
 * Voice pipeline diagnostics. Shows the last hops of the capture → transcript
 * → submit → socket → turn chain so a failed voice run names the exact step
 * that dropped the turn instead of ending in silence.
 */
function VoiceTracePanel() {
  const voiceTrace = useAssistantStore((s) => s.voiceTrace);
  const clearVoiceTrace = useAssistantStore((s) => s.clearVoiceTrace);
  const base = voiceTrace[0]?.at ?? 0;

  return (
    <div className="flex flex-col gap-2 border-t border-surface-panel pt-3">
      <div className="flex items-center justify-between gap-4">
        <span className="text-light">
          Voice diagnostics
          <span className="block text-xs text-surface-panel">
            Last {voiceTrace.length} hops of the voice pipeline. Reproduce the
            problem, then read the last line — it names where it stopped.
          </span>
        </span>
        <Button variant="ghost" size="sm" onClick={clearVoiceTrace}>
          Clear
        </Button>
      </div>
      <ol
        className="max-h-56 overflow-auto rounded-lg bg-surface-deep p-2 font-mono text-[11px] leading-5 text-light"
        aria-label="Voice diagnostics trace"
      >
        {voiceTrace.length === 0 ? (
          <li className="text-surface-panel">
            No voice activity recorded yet.
          </li>
        ) : (
          voiceTrace.map((entry, index) => (
            <li key={`${entry.at}-${index}`} className="flex gap-2">
              <span className="shrink-0 text-accent-cyan">
                +{String(entry.at - base).padStart(5, "0")}ms
              </span>
              <span className="shrink-0 text-light">{entry.hop}</span>
              {entry.detail ? (
                <span className="text-surface-panel">{entry.detail}</span>
              ) : null}
            </li>
          ))
        )}
      </ol>
    </div>
  );
}
