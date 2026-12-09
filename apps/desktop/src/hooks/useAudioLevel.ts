import { useEffect } from "react";
import { useAssistantStore } from "../stores/assistant";

const LISTENING_STATES = new Set([
  "recording",
  "wake_word_listening",
  "transcribing",
]);
const TALKING_STATES = new Set([
  "speaking",
  "thinking",
  "proposing_action",
  "executing",
]);

/**
 * useAudioLevel — drives store.audioLevelUser / audioLevelAi from a real source.
 *
 * - While the assistant is listening: opens the microphone via
 *   getUserMedia + AnalyserNode and publishes smoothed RMS with peak hold
 *   + decay (~10 Hz).
 * - While the assistant is speaking/thinking: publishes a gentle synthetic
 *   envelope on audioLevelAi.
 * - Otherwise: decays both levels to 0.
 */
export function useAudioLevel() {
  const state = useAssistantStore((s) => s.state);
  const micPermissionGranted = useAssistantStore((s) => s.micPermissionGranted);
  const reducedMotion = useAssistantStore((s) => s.reducedMotion);
  const inputDeviceId = useAssistantStore((s) => s.inputDeviceId);
  const micListening = useAssistantStore((s) => s.micListening);
  const isSpeaking = useAssistantStore((s) => s.isSpeaking);
  const voiceState = useAssistantStore((s) => s.voiceState);

  useEffect(() => {
    const { setAudioLevel, setAudioLevelUser, setAudioLevelAi } =
      useAssistantStore.getState();
    let stopped = false;
    let rafId = 0;
    let pulseId: ReturnType<typeof setInterval> | null = null;
    let stream: MediaStream | null = null;
    let ctx: AudioContext | null = null;

    const teardown = () => {
      stopped = true;
      cancelAnimationFrame(rafId);
      if (pulseId !== null) {
        clearInterval(pulseId);
        pulseId = null;
      }
      stream?.getTracks().forEach((t) => t.stop());
      stream = null;
      void ctx?.close().catch(() => undefined);
      ctx = null;
    };

    // The authoritative voice state decides what the meter reflects. The
    // legacy turn flags are only a fallback while voiceState is still "off"
    // (paths that have not migrated yet).
    const voiceActive = voiceState !== "off";
    const listening =
      voiceState === "listening" ||
      voiceState === "capturing" ||
      (!voiceActive && (LISTENING_STATES.has(state) || micListening));
    const talking =
      voiceState === "speaking" ||
      voiceState === "thinking" ||
      (!voiceActive && (TALKING_STATES.has(state) || isSpeaking));
    if (listening && micPermissionGranted) {
      if (!navigator.mediaDevices?.getUserMedia) {
        setAudioLevel(0);
        setAudioLevelUser(0);
        return teardown;
      }
      let smoothed = 0;
      let peak = 0;
      let peakHold = 0;
      let lastPush = 0;
      const constraints: MediaStreamConstraints = {
        audio: inputDeviceId ? { deviceId: { exact: inputDeviceId } } : true,
      };
      navigator.mediaDevices
        .getUserMedia(constraints)
        .then((s) => {
          if (stopped) {
            s.getTracks().forEach((t) => t.stop());
            return;
          }
          stream = s;
          ctx = new AudioContext();
          const src = ctx.createMediaStreamSource(s);
          const analyser = ctx.createAnalyser();
          analyser.fftSize = 1024;
          src.connect(analyser);
          const buf = new Uint8Array(analyser.fftSize);
          const tick = () => {
            if (stopped) return;
            analyser.getByteTimeDomainData(buf);
            let sum = 0;
            for (let i = 0; i < buf.length; i++) {
              const v = (buf[i] - 128) / 128;
              sum += v * v;
            }
            const rawRms = Math.sqrt(sum / buf.length);
            // Lower noise floor threshold so quiet mics still register.
            const rms = rawRms < 0.003 ? 0 : Math.min(1, rawRms * 2.2);
            // Peak hold + decay.
            if (rms >= peak) {
              peak = rms;
              peakHold = 6;
            } else if (peakHold > 0) {
              peakHold -= 1;
            } else {
              peak = Math.max(rms, peak * 0.88);
            }
            const target = Math.max(rms, peak);
            smoothed = smoothed * 0.6 + target * 0.4;
            const now = performance.now();
            if (now - lastPush > 100) {
              lastPush = now;
              const value = Number(smoothed.toFixed(3));
              setAudioLevel(value);
              setAudioLevelUser(value);
            }
            rafId = requestAnimationFrame(tick);
          };
          tick();
        })
        .catch(() => {
          setAudioLevel(0);
          setAudioLevelUser(0);
        });
      return teardown;
    }

    if (talking) {
      if (reducedMotion) {
        setAudioLevelAi(0.4);
        setAudioLevel(0.4);
      } else {
        pulseId = setInterval(() => {
          if (stopped) return;
          const level = 0.45 + 0.35 * Math.sin(Date.now() / 300);
          const value = Number(level.toFixed(3));
          setAudioLevelAi(value);
          setAudioLevel(value);
        }, 120);
      }
      // Decay user level while assistant speaks.
      setAudioLevelUser(0);
      return teardown;
    }

    setAudioLevel(0);
    setAudioLevelUser(0);
    setAudioLevelAi(0);
    return teardown;
  }, [
    state,
    micPermissionGranted,
    reducedMotion,
    inputDeviceId,
    micListening,
    isSpeaking,
    voiceState,
  ]);
}
