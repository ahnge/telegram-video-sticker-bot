import subprocess

import pytest

from stickerbot.convert import (
    FIT_SPEEDUP,
    FIT_TRIM,
    MAX_STICKER_BYTES,
    ConversionError,
    convert_to_sticker,
    probe,
)


def make_video(path, seconds, size="1280x720", source="testsrc2", audio=True):
    cmd = ["ffmpeg", "-y", "-v", "error", "-f", "lavfi", "-i",
           f"{source}=size={size}:rate=30:duration={seconds}"]
    if audio:
        cmd += ["-f", "lavfi", "-i", f"sine=frequency=440:duration={seconds}"]
    cmd += ["-pix_fmt", "yuv420p", "-shortest", str(path)]
    subprocess.run(cmd, check=True)
    return path


def audio_streams(path):
    out = subprocess.run(
        ["ffprobe", "-v", "error", "-select_streams", "a",
         "-show_entries", "stream=index", "-of", "csv=p=0", str(path)],
        capture_output=True, text=True, check=True,
    ).stdout
    return out.strip()


def codec(path):
    return subprocess.run(
        ["ffprobe", "-v", "error", "-select_streams", "v:0",
         "-show_entries", "stream=codec_name", "-of", "csv=p=0", str(path)],
        capture_output=True, text=True, check=True,
    ).stdout.strip()


def test_landscape_short_video(tmp_path):
    src = make_video(tmp_path / "in.mp4", 2)
    result = convert_to_sticker(src, tmp_path / "out.webm")
    assert (result.width, result.height) == (512, 288)
    assert result.duration <= 3.0
    assert result.size_bytes <= MAX_STICKER_BYTES
    assert result.speed_factor == 1.0 and not result.trimmed
    assert codec(result.path) == "vp9"
    assert audio_streams(result.path) == ""


def test_portrait_video_has_512_height(tmp_path):
    src = make_video(tmp_path / "in.mp4", 1, size="720x1280")
    result = convert_to_sticker(src, tmp_path / "out.webm")
    assert result.height == 512 and result.width <= 512


def test_small_video_is_scaled_up(tmp_path):
    src = make_video(tmp_path / "in.mp4", 1, size="160x120")
    result = convert_to_sticker(src, tmp_path / "out.webm")
    assert (result.width, result.height) == (512, 384)


def test_five_second_video_is_sped_up(tmp_path):
    src = make_video(tmp_path / "in.mp4", 5)
    result = convert_to_sticker(src, tmp_path / "out.webm")
    assert result.duration <= 3.0
    assert result.speed_factor == pytest.approx(5 / 2.95, rel=0.02)
    assert result.size_bytes <= MAX_STICKER_BYTES


def test_five_second_video_can_be_trimmed(tmp_path):
    src = make_video(tmp_path / "in.mp4", 5)
    result = convert_to_sticker(src, tmp_path / "out.webm", fit=FIT_TRIM)
    assert result.duration <= 3.0
    assert result.trimmed and result.speed_factor == 1.0


@pytest.mark.parametrize("fit", [FIT_SPEEDUP, FIT_TRIM])
def test_three_second_video_is_not_reported_as_changed(tmp_path, fit):
    src = make_video(tmp_path / "in.mp4", 3)
    result = convert_to_sticker(src, tmp_path / "out.webm", fit=fit)
    assert 2.9 <= result.duration <= 3.0
    assert result.speed_factor == 1.0 and not result.trimmed


def test_noisy_video_still_fits_size_limit(tmp_path):
    # Random noise is the worst case for a video encoder.
    src = tmp_path / "noise.mp4"
    subprocess.run(
        ["ffmpeg", "-y", "-v", "error", "-f", "lavfi", "-i",
         "nullsrc=size=1280x720:rate=30:duration=3,geq=random(1)*255:128:128",
         "-pix_fmt", "yuv420p", "-b:v", "8M", str(src)],
        check=True,
    )
    result = convert_to_sticker(src, tmp_path / "out.webm")
    assert result.size_bytes <= MAX_STICKER_BYTES


def test_too_long_video_is_rejected(tmp_path):
    src = make_video(tmp_path / "in.mp4", 6)
    with pytest.raises(ConversionError, match="5 seconds or shorter"):
        convert_to_sticker(src, tmp_path / "out.webm")
    assert not (tmp_path / "out.webm").exists()


def test_non_video_is_rejected(tmp_path):
    src = tmp_path / "notes.txt"
    src.write_text("hello")
    with pytest.raises(ConversionError):
        convert_to_sticker(src, tmp_path / "out.webm")


def test_probe_reports_dimensions(tmp_path):
    src = make_video(tmp_path / "in.mp4", 1, size="640x360", audio=False)
    info = probe(src)
    assert (info.width, info.height) == (640, 360)
    assert info.duration == pytest.approx(1.0, abs=0.1)
