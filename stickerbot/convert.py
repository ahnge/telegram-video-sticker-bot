"""Convert a short video into a file that meets Telegram's video sticker rules.

Telegram accepts a video sticker only if it is:
  * WebM with VP9 video and no audio
  * exactly 512 px on its longer side (the other side 512 px or less)
  * at most 3 seconds long, at most 30 fps
  * at most 256 KB

Input videos may be up to 5 seconds, so anything longer than 3 seconds is
either sped up (default) or trimmed to fit.
"""

from __future__ import annotations

import json
import subprocess
import sys
from dataclasses import dataclass
from pathlib import Path

MAX_INPUT_SECONDS = 5.0
MAX_STICKER_SECONDS = 3.0
MAX_STICKER_BYTES = 256 * 1024
STICKER_SIDE = 512
STICKER_FPS = 30

# Aim slightly under the hard limits so container rounding never tips us over.
_TARGET_SECONDS = 2.95
_INPUT_TOLERANCE = 0.1
# Videos this close to the target just lose their last few frames. That isn't
# noticeable, so it isn't reported as sped up or trimmed.
_UNNOTICEABLE_CUT = 0.1
_MIN_BITRATE = 40_000

FIT_SPEEDUP = "speedup"
FIT_TRIM = "trim"
FIT_MODES = (FIT_SPEEDUP, FIT_TRIM)


class ConversionError(Exception):
    """The video could not be turned into a sticker. The message is user-facing."""


@dataclass(frozen=True)
class VideoInfo:
    duration: float
    width: int
    height: int
    has_alpha: bool


@dataclass(frozen=True)
class StickerResult:
    path: Path
    size_bytes: int
    duration: float
    width: int
    height: int
    speed_factor: float  # 1.0 unless the video was sped up to fit
    trimmed: bool  # False when only an unnoticeable few frames were cut


def _run(cmd: list[str], timeout: int = 120) -> subprocess.CompletedProcess:
    try:
        return subprocess.run(cmd, capture_output=True, text=True, timeout=timeout)
    except FileNotFoundError as exc:
        raise ConversionError("ffmpeg is not installed on the server.") from exc
    except subprocess.TimeoutExpired as exc:
        raise ConversionError("Converting this video took too long.") from exc


def probe(path: Path) -> VideoInfo:
    """Read duration and dimensions of the first video stream."""
    proc = _run(
        [
            "ffprobe", "-v", "error", "-select_streams", "v:0",
            "-show_entries",
            "stream=width,height,pix_fmt,duration:stream_side_data=rotation:format=duration",
            "-of", "json", str(path),
        ],
        timeout=30,
    )
    if proc.returncode != 0:
        raise ConversionError("That file doesn't look like a video I can read.")
    data = json.loads(proc.stdout or "{}")
    streams = data.get("streams") or []
    if not streams:
        raise ConversionError("That file has no video track.")
    stream = streams[0]

    duration = None
    for raw in (stream.get("duration"), (data.get("format") or {}).get("duration")):
        try:
            duration = float(raw)
            break
        except (TypeError, ValueError):
            continue
    if duration is None or duration <= 0:
        raise ConversionError("I couldn't work out how long that video is.")

    width, height = int(stream["width"]), int(stream["height"])
    # Phone videos are often stored sideways with a rotation flag; ffmpeg
    # applies it when decoding, so report the dimensions as they will look.
    for side in stream.get("side_data_list") or []:
        if abs(int(side.get("rotation", 0))) % 180 == 90:
            width, height = height, width

    pix_fmt = stream.get("pix_fmt") or ""
    has_alpha = pix_fmt.startswith(("yuva", "rgba", "bgra", "argb", "abgr", "gbrap", "ya"))
    return VideoInfo(duration, width, height, has_alpha)


def convert_to_sticker(
    src: Path | str,
    dst: Path | str,
    fit: str = FIT_SPEEDUP,
) -> StickerResult:
    """Convert ``src`` into a Telegram video sticker at ``dst`` (a .webm path).

    Raises ConversionError with a user-facing message if the input is longer
    than 5 seconds, unreadable, or cannot be squeezed under 256 KB.
    """
    src, dst = Path(src), Path(dst)
    if fit not in FIT_MODES:
        raise ValueError(f"fit must be one of {FIT_MODES}")

    info = probe(src)
    if info.duration > MAX_INPUT_SECONDS + _INPUT_TOLERANCE:
        raise ConversionError(
            f"That video is {info.duration:.1f}s long. "
            f"Please send one that is {MAX_INPUT_SECONDS:g} seconds or shorter."
        )

    speed, trimmed = 1.0, False
    out_duration = info.duration
    if info.duration > _TARGET_SECONDS:
        out_duration = _TARGET_SECONDS
        if info.duration <= _TARGET_SECONDS + _UNNOTICEABLE_CUT:
            pass
        elif fit == FIT_SPEEDUP:
            speed = info.duration / _TARGET_SECONDS
        else:
            trimmed = True

    filters = []
    if speed != 1.0:
        filters.append(f"setpts=PTS/{speed:.6f}")
    filters.append(f"fps={STICKER_FPS}")
    # Longer side becomes exactly 512; the other keeps the aspect ratio (even).
    if info.width >= info.height:
        filters.append(f"scale={STICKER_SIDE}:-2:flags=lanczos")
    else:
        filters.append(f"scale=-2:{STICKER_SIDE}:flags=lanczos")
    pix_fmt = "yuva420p" if info.has_alpha else "yuv420p"

    # Start at the bitrate that would just fill the size budget, then step
    # down until the file really fits.
    bitrate = int(MAX_STICKER_BYTES * 8 * 0.92 / out_duration)
    bitrate = min(bitrate, 1_500_000)
    dst.parent.mkdir(parents=True, exist_ok=True)

    while True:
        cmd = [
            "ffmpeg", "-y", "-v", "error", "-i", str(src),
            "-map", "0:v:0", "-an", "-sn", "-map_metadata", "-1",
            "-vf", ",".join(filters),
            "-t", f"{out_duration:.3f}",
            "-c:v", "libvpx-vp9", "-pix_fmt", pix_fmt,
            "-b:v", str(bitrate), "-maxrate", str(int(bitrate * 1.2)),
            "-bufsize", str(bitrate * 2),
            "-deadline", "good", "-cpu-used", "2", "-row-mt", "1",
            "-f", "webm", str(dst),
        ]
        proc = _run(cmd)
        if proc.returncode != 0 or not dst.exists():
            raise ConversionError("ffmpeg couldn't convert that video.")
        size = dst.stat().st_size
        if size <= MAX_STICKER_BYTES:
            break
        if bitrate <= _MIN_BITRATE:
            dst.unlink(missing_ok=True)
            raise ConversionError(
                "I couldn't get that video under Telegram's 256 KB sticker limit."
            )
        # Shrink in proportion to the overshoot, with a little extra margin.
        bitrate = max(_MIN_BITRATE, int(bitrate * MAX_STICKER_BYTES / size * 0.9))

    out = probe(dst)
    return StickerResult(
        path=dst,
        size_bytes=size,
        duration=out.duration,
        width=out.width,
        height=out.height,
        speed_factor=speed,
        trimmed=trimmed,
    )


def main(argv: list[str] | None = None) -> int:
    """Command line use: python -m stickerbot.convert input.mp4 output.webm [--trim]"""
    args = list(sys.argv[1:] if argv is None else argv)
    fit = FIT_SPEEDUP
    if "--trim" in args:
        args.remove("--trim")
        fit = FIT_TRIM
    if len(args) != 2:
        print("usage: python -m stickerbot.convert INPUT OUTPUT.webm [--trim]", file=sys.stderr)
        return 2
    try:
        result = convert_to_sticker(args[0], args[1], fit=fit)
    except ConversionError as exc:
        print(f"error: {exc}", file=sys.stderr)
        return 1
    print(
        f"{result.path}: {result.width}x{result.height}, "
        f"{result.duration:.2f}s, {result.size_bytes / 1024:.0f} KB"
    )
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
