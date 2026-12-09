#!/usr/bin/env python3
"""Spike: can the local Ollama model ``lfm3-audio:latest`` serve as STT for JARVIS?

Read-only probing of a running Ollama instance. Generates a tiny WAV (1 s of a
440 Hz sine by default, or use --wav for real speech), then tries every audio
input shape Ollama exposes and records latency / output / errors.

Usage (sidecar venv):
    C:\\...\\services\\assistant\\.venv\\Scripts\\python.exe services/assistant/scripts/lfm3_audio_spike.py
    ... --wav C:\\path\\to\\speech.wav
"""

from __future__ import annotations

import argparse
import base64
import io
import json
import os
import struct
import math
import sys
import tempfile
import time
import wave
from typing import Any

import httpx

DEFAULT_BASE = "http://127.0.0.1:11434"
DEFAULT_MODEL = "lfm3-audio:latest"


def make_sine_wav(duration_s: float = 1.0, freq: float = 440.0, sr: int = 16000) -> bytes:
    buf = io.BytesIO()
    with wave.open(buf, "wb") as w:
        w.setnchannels(1)
        w.setsampwidth(2)
        w.setframerate(sr)
        for i in range(int(sr * duration_s)):
            v = int(32767 * 0.3 * math.sin(2 * math.pi * freq * i / sr))
            w.writeframes(struct.pack("<h", v))
    return buf.getvalue()


def load_wav(path: str) -> bytes:
    with open(path, "rb") as f:
        return f.read()


def b64(data: bytes) -> str:
    return base64.b64encode(data).decode("ascii")


def now() -> float:
    return time.perf_counter()


def try_post(client: httpx.Client, url: str, **kwargs: Any) -> dict[str, Any]:
    t0 = now()
    try:
        r = client.post(url, **kwargs)
        dt = now() - t0
        try:
            body = r.json()
        except Exception:  # noqa: BLE001
            body = {"_raw": r.text[:500]}
        return {"status": r.status_code, "latency_s": round(dt, 3), "body": body, "error": None}
    except Exception as exc:  # noqa: BLE001
        dt = now() - t0
        return {"status": None, "latency_s": round(dt, 3), "body": None, "error": f"{type(exc).__name__}: {exc}"}


def extract_text_chat(body: dict[str, Any]) -> str:
    if not isinstance(body, dict):
        return ""
    msg = body.get("message") or {}
    return (msg.get("content") or "").strip()


def extract_text_generate(body: dict[str, Any]) -> str:
    if not isinstance(body, dict):
        return ""
    return (body.get("response") or "").strip()


def extract_text_openai(body: dict[str, Any]) -> str:
    if not isinstance(body, dict):
        return ""
    choices = body.get("choices") or []
    if not choices:
        return ""
    return ((choices[0].get("message") or {}).get("content") or "").strip()


def extract_text_transcribe(body: dict[str, Any]) -> str:
    if not isinstance(body, dict):
        return ""
    return (body.get("text") or "").strip()


def main() -> int:
    ap = argparse.ArgumentParser(description="Probe Ollama lfm3-audio as STT")
    ap.add_argument("--base", default=DEFAULT_BASE)
    ap.add_argument("--model", default=DEFAULT_MODEL)
    ap.add_argument("--wav", default=None, help="Path to a WAV file to use instead of a generated sine")
    ap.add_argument("--duration", type=float, default=1.0, help="Seconds of generated sine (default 1.0)")
    ap.add_argument("--timeout", type=float, default=60.0, help="Per-request timeout seconds")
    args = ap.parse_args()

    if args.wav:
        audio = load_wav(args.wav)
        audio_desc = f"file:{args.wav}"
    else:
        audio = make_sine_wav(args.duration)
        audio_desc = f"generated {args.duration}s 440Hz sine"

    print(f"Base:   {args.base}")
    print(f"Model:  {args.model}")
    print(f"Audio:  {audio_desc} ({len(audio)} bytes)")
    print()

    client = httpx.Client(timeout=args.timeout)
    results: list[dict[str, Any]] = []

    # 1. version
    t0 = now()
    try:
        r = client.get(f"{args.base}/api/version")
        ver = r.json() if r.status_code == 200 else r.text
        ver_str = ver.get("version") if isinstance(ver, dict) else str(ver)
        print(f"[version] {r.status_code} {round(now()-t0,3)}s -> {ver_str}")
    except Exception as exc:  # noqa: BLE001
        print(f"[version] ERROR {exc}")
    print()

    # 2. show
    t0 = now()
    try:
        r = client.post(f"{args.base}/api/show", json={"name": args.model})
        d = r.json() if r.status_code == 200 else {}
        caps = d.get("capabilities")
        details = d.get("details") or {}
        print(f"[show] {r.status_code} {round(now()-t0,3)}s")
        print(f"  capabilities: {caps}")
        print(f"  details: family={details.get('family')} size={details.get('parameter_size')} quant={details.get('quantization_level')} runner={details.get('runner')}")
        print(f"  requires: {d.get('requires')}")
    except Exception as exc:  # noqa: BLE001
        print(f"[show] ERROR {exc}")
    print()

    audio_b64 = b64(audio)
    system_prompt = "Transcribe the audio exactly as spoken. Output only the spoken words."

    # 3. /api/chat with images (the working shape)
    res = try_post(
        client,
        f"{args.base}/api/chat",
        json={
            "model": args.model,
            "think": False,
            "messages": [
                {"role": "system", "content": system_prompt},
                {"role": "user", "content": "", "images": [audio_b64]},
            ],
            "stream": False,
            "options": {"temperature": 0, "num_predict": 256},
        },
    )
    out = extract_text_chat(res["body"]) if res["body"] else ""
    print(f"[/api/chat images] status={res['status']} latency={res['latency_s']}s pec={_pec(res['body'])}")
    print(f"  output: {out[:200]!r}")
    if res["error"]:
        print(f"  error: {res['error']}")
    results.append({"endpoint": "/api/chat", "shape": "images", **res, "output": out})
    print()

    # 4. /api/chat with audio key (expected to be silently ignored / timeout)
    res = try_post(
        client,
        f"{args.base}/api/chat",
        json={
            "model": args.model,
            "think": False,
            "messages": [
                {"role": "system", "content": system_prompt},
                {"role": "user", "content": "Transcribe this audio.", "audio": [audio_b64]},
            ],
            "stream": False,
            "options": {"temperature": 0, "num_predict": 64},
        },
    )
    out = extract_text_chat(res["body"]) if res["body"] else ""
    print(f"[/api/chat audio] status={res['status']} latency={res['latency_s']}s pec={_pec(res['body'])}")
    print(f"  output: {out[:200]!r}  (audio key is expected to be ignored)")
    if res["error"]:
        print(f"  error: {res['error']}")
    results.append({"endpoint": "/api/chat", "shape": "audio", **res, "output": out})
    print()

    # 5. /api/generate with images
    res = try_post(
        client,
        f"{args.base}/api/generate",
        json={
            "model": args.model,
            "prompt": system_prompt,
            "images": [audio_b64],
            "stream": False,
            "think": False,
            "options": {"temperature": 0, "num_predict": 256},
        },
    )
    out = extract_text_generate(res["body"]) if res["body"] else ""
    print(f"[/api/generate images] status={res['status']} latency={res['latency_s']}s pec={_pec(res['body'])}")
    print(f"  output: {out[:200]!r}")
    if res["error"]:
        print(f"  error: {res['error']}")
    results.append({"endpoint": "/api/generate", "shape": "images", **res, "output": out})
    print()

    # 6. OpenAI-compatible /v1/chat/completions with input_audio
    res = try_post(
        client,
        f"{args.base}/v1/chat/completions",
        json={
            "model": args.model,
            "messages": [
                {"role": "system", "content": system_prompt},
                {"role": "user", "content": [{"type": "input_audio", "input_audio": {"data": audio_b64, "format": "wav"}}]},
            ],
            "temperature": 0,
            "max_tokens": 256,
            "stream": False,
            "think": False,
        },
    )
    out = extract_text_openai(res["body"]) if res["body"] else ""
    print(f"[/v1/chat/completions input_audio] status={res['status']} latency={res['latency_s']}s")
    print(f"  output: {out[:200]!r}")
    if res["error"]:
        print(f"  error: {res['error']}")
    results.append({"endpoint": "/v1/chat/completions", "shape": "input_audio", **res, "output": out})
    print()

    # 7. OpenAI-compatible /v1/audio/transcriptions (multipart)
    t0 = now()
    try:
        with tempfile.NamedTemporaryFile(suffix=".wav", delete=False) as tmp:
            tmp.write(audio)
            tmp_path = tmp.name
        with open(tmp_path, "rb") as f:
            files = {"file": ("audio.wav", f, "audio/wav")}
            data = {"model": args.model, "language": "en"}
            r = client.post(f"{args.base}/v1/audio/transcriptions", data=data, files=files)
        os.unlink(tmp_path)
        dt = now() - t0
        try:
            body = r.json()
        except Exception:  # noqa: BLE001
            body = {"_raw": r.text[:500]}
        out = extract_text_transcribe(body)
        print(f"[/v1/audio/transcriptions] status={r.status_code} latency={round(dt,3)}s")
        print(f"  output: {out[:200]!r}")
        results.append({"endpoint": "/v1/audio/transcriptions", "shape": "multipart file", "status": r.status_code, "latency_s": round(dt, 3), "body": body, "error": None, "output": out})
    except Exception as exc:  # noqa: BLE001
        dt = now() - t0
        print(f"[/v1/audio/transcriptions] ERROR {exc}")
        results.append({"endpoint": "/v1/audio/transcriptions", "shape": "multipart file", "status": None, "latency_s": round(dt, 3), "body": None, "error": str(exc), "output": ""})
    print()

    # summary
    print("=" * 70)
    print("SUMMARY")
    print("=" * 70)
    for r in results:
        print(f"{r['endpoint']:32} {r['shape']:16} status={r['status']} lat={r['latency_s']}s out={r['output'][:60]!r}")

    # optional JSON dump
    out_path = os.environ.get("LFM3_SPIKE_OUT")
    if out_path:
        with open(out_path, "w", encoding="utf-8") as f:
            json.dump(results, f, indent=2, default=str)
        print(f"\nWrote results to {out_path}")

    return 0


def _pec(body: Any) -> Any:
    if isinstance(body, dict):
        return body.get("prompt_eval_count")
    return None


if __name__ == "__main__":
    sys.exit(main())
PY
