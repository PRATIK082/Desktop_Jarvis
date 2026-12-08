#!/usr/bin/env python3
"""Build an optimized, looping demo GIF from ordered PNG frames.

The script reads PNG frames from a directory (``docs/demo/frames`` by
default), sorted naturally (``frame_0001.png``, ``frame_0002.png``, ...,
``frame_0010.png``), scales each frame to a target width, and writes one
looping GIF.  All frames share a single adaptive palette derived from the
whole sequence, so text and flat colors do not flicker between frames.

Timing can be controlled with an optional ``manifest.json`` inside the
frames directory::

    {"frames": [
        {"file": "frame_0001.png", "duration_ms": 1200},
        {"file": "frame_0002.png"}
    ]}

When the manifest is present it defines both the order and the timings of
the frames (an entry without ``duration_ms`` uses ``--default-duration``).
When it is absent, every ``*.png`` file in the directory is used in natural
sort order with ``--default-duration`` milliseconds per frame.  The final
frame is held ``--hold-last`` extra milliseconds.

RGBA frames are composited over white before quantizing because GIF only
supports binary transparency.  Frame delays are rounded to GIF's 10 ms
resolution by the encoder.

Usage::

    python scripts/build_demo_gif.py \
        --frames docs/demo/frames \
        --out assets/demo.gif \
        --width 900 \
        --default-duration 800

Requires Python 3.11+ and Pillow.
"""

from __future__ import annotations

import argparse
import json
import math
import re
import sys
from pathlib import Path
from typing import NoReturn, Sequence

from PIL import Image, ImageChops

MANIFEST_NAME = "manifest.json"
BACKGROUND_COLOR = (255, 255, 255)
GIF_COLORS = 256
# Upper bound for the image the shared palette is computed from.  The frames
# are downscaled proportionally when their combined pixel count exceeds it,
# which keeps memory usage and quantization time predictable for long demos.
MAX_PALETTE_PIXELS = 16_000_000


def fail(message: str) -> NoReturn:
    """Print an error message and exit with status code 1."""
    print(f"error: {message}", file=sys.stderr)
    raise SystemExit(1)


def natural_key(name: str) -> list[tuple[int, object]]:
    """Return a sort key that orders ``frame_2`` before ``frame_10``."""
    return [
        (0, int(part)) if part.isdigit() else (1, part.lower())
        for part in re.split(r"(\d+)", name)
    ]


def load_manifest(frames_dir: Path) -> list[dict[str, object]] | None:
    """Load and validate ``frames_dir/manifest.json`` if it exists."""
    manifest_path = frames_dir / MANIFEST_NAME
    if not manifest_path.is_file():
        return None
    try:
        data = json.loads(manifest_path.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError) as exc:
        fail(f"could not read {manifest_path}: {exc}")
    entries = data.get("frames") if isinstance(data, dict) else None
    if not isinstance(entries, list) or not entries:
        fail(f"{manifest_path} must contain a non-empty 'frames' list")
    for index, entry in enumerate(entries):
        if not isinstance(entry, dict) or not isinstance(entry.get("file"), str):
            fail(f"{manifest_path}: frames[{index}] must be an object with a 'file' string")
        duration = entry.get("duration_ms")
        if duration is not None and (
            not isinstance(duration, (int, float)) or isinstance(duration, bool) or duration < 0
        ):
            fail(f"{manifest_path}: frames[{index}].duration_ms must be a non-negative number")
    return entries


def collect_frames(frames_dir: Path, default_duration: int) -> list[tuple[Path, int]]:
    """Return ``(path, duration_ms)`` pairs in playback order."""
    manifest = load_manifest(frames_dir)
    if manifest is not None:
        frames: list[tuple[Path, int]] = []
        for entry in manifest:
            path = frames_dir / str(entry["file"])
            if not path.is_file():
                fail(f"manifest references a missing frame: {path}")
            duration = entry.get("duration_ms")
            frames.append(
                (path, default_duration if duration is None else int(round(float(duration))))
            )
        return frames

    if not frames_dir.is_dir():
        fail(f"frames directory not found: {frames_dir}")
    paths = sorted(
        (path for path in frames_dir.iterdir() if path.is_file() and path.suffix.lower() == ".png"),
        key=lambda path: natural_key(path.name),
    )
    if not paths:
        fail(
            f"no PNG frames found in {frames_dir} "
            "(add frame_0001.png ... or a manifest.json)"
        )
    return [(path, default_duration) for path in paths]


def load_and_scale(path: Path, width: int) -> Image.Image:
    """Load a frame, flatten it to RGB and scale it to ``width`` pixels wide."""
    try:
        with Image.open(path) as image:
            frame = image.convert("RGBA")
    except OSError as exc:
        fail(f"could not read frame {path}: {exc}")
    background = Image.new("RGBA", frame.size, (*BACKGROUND_COLOR, 255))
    flattened = Image.alpha_composite(background, frame).convert("RGB")
    height = max(1, round(flattened.height * width / flattened.width))
    return flattened.resize((width, height), Image.Resampling.LANCZOS)


def fit_to_canvas(frame: Image.Image, size: tuple[int, int]) -> Image.Image:
    """Center ``frame`` on a canvas of ``size`` (cropping the overflow)."""
    if frame.size == size:
        return frame
    canvas = Image.new("RGB", size, BACKGROUND_COLOR)
    offset = ((size[0] - frame.width) // 2, (size[1] - frame.height) // 2)
    canvas.paste(frame, offset)
    return canvas


def merge_duplicate_frames(
    frames: Sequence[Image.Image], durations: Sequence[int]
) -> tuple[list[Image.Image], list[int]]:
    """Collapse runs of identical consecutive frames into one longer frame."""
    merged_frames = [frames[0]]
    merged_durations = [durations[0]]
    for frame, duration in zip(frames[1:], durations[1:]):
        if ImageChops.difference(frame, merged_frames[-1]).getbbox() is None:
            merged_durations[-1] += duration
        else:
            merged_frames.append(frame)
            merged_durations.append(duration)
    return merged_frames, merged_durations


def build_palette(frames: Sequence[Image.Image]) -> Image.Image:
    """Quantize a montage of every frame into one shared adaptive palette."""
    total_pixels = sum(frame.width * frame.height for frame in frames)
    scale = min(1.0, math.sqrt(MAX_PALETTE_PIXELS / total_pixels)) if total_pixels else 1.0

    thumbnails = []
    for frame in frames:
        if scale < 1.0:
            frame = frame.resize(
                (max(1, round(frame.width * scale)), max(1, round(frame.height * scale))),
                Image.Resampling.LANCZOS,
            )
        thumbnails.append(frame)

    montage = Image.new("RGB", (max(t.width for t in thumbnails), sum(t.height for t in thumbnails)))
    y = 0
    for thumbnail in thumbnails:
        montage.paste(thumbnail, (0, y))
        y += thumbnail.height
    return montage.quantize(colors=GIF_COLORS, method=Image.Quantize.MEDIANCUT)


def quantize_frames(frames: Sequence[Image.Image], palette: Image.Image) -> list[Image.Image]:
    """Map every frame onto the same fixed palette (no per-frame flicker)."""
    return [
        frame.quantize(palette=palette, dither=Image.Dither.FLOYDSTEINBERG)
        for frame in frames
    ]


def save_gif(frames: Sequence[Image.Image], durations: Sequence[int], out: Path) -> None:
    """Write an optimized, infinitely looping GIF."""
    out.parent.mkdir(parents=True, exist_ok=True)
    frames[0].save(
        out,
        save_all=True,
        append_images=list(frames[1:]),
        duration=list(durations),
        loop=0,
        optimize=True,
        disposal=1,
    )


def parse_args(argv: Sequence[str] | None = None) -> argparse.Namespace:
    parser = argparse.ArgumentParser(
        description="Build an optimized looping demo GIF from ordered PNG frames.",
        formatter_class=argparse.ArgumentDefaultsHelpFormatter,
    )
    parser.add_argument(
        "--frames",
        type=Path,
        default=Path("docs/demo/frames"),
        help="directory containing PNG frames (and optional manifest.json)",
    )
    parser.add_argument(
        "--out", type=Path, default=Path("assets/demo.gif"), help="output GIF path"
    )
    parser.add_argument("--width", type=int, default=900, help="target frame width in pixels")
    parser.add_argument(
        "--default-duration",
        type=int,
        default=800,
        help="milliseconds per frame when the manifest gives no duration",
    )
    parser.add_argument(
        "--hold-last",
        type=int,
        default=2000,
        help="extra milliseconds to hold the final frame",
    )
    args = parser.parse_args(argv)
    if args.width < 1:
        parser.error("--width must be at least 1")
    if args.default_duration < 0:
        parser.error("--default-duration must be non-negative")
    if args.hold_last < 0:
        parser.error("--hold-last must be non-negative")
    return args


def main(argv: Sequence[str] | None = None) -> int:
    args = parse_args(argv)

    frame_paths = collect_frames(args.frames, args.default_duration)
    scaled = [load_and_scale(path, args.width) for path, _ in frame_paths]
    durations = [duration for _, duration in frame_paths]

    canvas = scaled[0].size
    frames = [fit_to_canvas(frame, canvas) for frame in scaled]
    frames, durations = merge_duplicate_frames(frames, durations)
    durations[-1] += args.hold_last

    palette = build_palette(frames)
    gif_frames = quantize_frames(frames, palette)
    save_gif(gif_frames, durations, args.out)

    size_kib = args.out.stat().st_size / 1024
    print(
        f"Wrote {args.out} ({size_kib:.1f} KiB, {len(gif_frames)} frames, "
        f"{sum(durations)} ms, {args.width}x{canvas[1]} px)"
    )
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
