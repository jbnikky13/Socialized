"""Remix renderer: cut clips from uploaded videos, restyle them as 2D cartoon, join them,
and set the soundtrack from a song or from one of the uploaded videos.

Frames are decoded with ffmpeg, cartoonised with OpenCV, and encoded with ffmpeg, so
every clip uses the same size, frame rate and encoder settings before they are joined
with the concat demuxer (-c copy).

Clip spec:
  {"source": "/path/to/video.mp4", "start": 12.0, "end": 19.5}   # seconds in the source
Audio spec:
  {"type": "none"}
  {"type": "song", "path": "/path/to/song.mp3"}                  # looped to fill the video
  {"type": "video", "path": "/path/to/video.mp4", "start": 0.0}  # that video's own audio, looped
"""
from __future__ import annotations

import shutil
import subprocess
import tempfile
from pathlib import Path

import cv2
import numpy as np

FPS = 30
ENCODE_ARGS = ["-c:v", "libx264", "-preset", "veryfast", "-crf", "20", "-pix_fmt", "yuv420p", "-profile:v", "high"]
STYLES = {"cartoon", "stick"}


def cartoonize(frame_rgb: np.ndarray) -> np.ndarray:
    """Flat colours with dark outlines. Input and output are RGB uint8 arrays."""
    bgr = cv2.cvtColor(frame_rgb, cv2.COLOR_RGB2BGR)
    smooth = cv2.bilateralFilter(bgr, 9, 75, 75)
    # Quantise colours into flat bands.
    bands = (smooth.astype(np.int16) // 40) * 40 + 20
    flat = np.clip(bands, 0, 255).astype(np.uint8)
    gray = cv2.cvtColor(smooth, cv2.COLOR_BGR2GRAY)
    lines = cv2.adaptiveThreshold(cv2.medianBlur(gray, 7), 255, cv2.ADAPTIVE_THRESH_MEAN_C, cv2.THRESH_BINARY, 9, 4)
    out = cv2.bitwise_and(flat, flat, mask=lines)
    return cv2.cvtColor(out, cv2.COLOR_BGR2RGB)


def has_audio(path: Path) -> bool:
    p = subprocess.run(['ffprobe', '-v', 'error', '-select_streams', 'a', '-show_entries', 'stream=index', '-of', 'csv=p=0', str(path)],
                       capture_output=True, text=True, timeout=120)
    return p.returncode == 0 and bool(p.stdout.strip())


def _seconds(value) -> float:
    return max(0.0, float(value))


def cartoon_clip(source: Path, out: Path, start: float, end: float, width: int, height: int, style: str = "cartoon") -> float:
    """Decode [start, end] from source, restyle each frame, encode to out (no audio)."""
    ffmpeg = shutil.which("ffmpeg")
    if not ffmpeg:
        raise RuntimeError("FFmpeg is required to render remix clips.")
    if style == "stick":
        from services.stick_figure import StickFigureRenderer
        renderer = StickFigureRenderer(width, height)
        transform = renderer.draw
    else:
        renderer = None
        transform = cartoonize
    duration = end - start
    if duration <= 0:
        raise ValueError("Clip end must be after its start.")
    frame_bytes = width * height * 3
    decode = subprocess.Popen(
        [ffmpeg, "-v", "error", "-ss", f"{start:.3f}", "-t", f"{duration:.3f}", "-i", str(source),
         "-vf", f"scale={width}:{height}:force_original_aspect_ratio=increase,crop={width}:{height},fps={FPS}",
         "-an", "-f", "rawvideo", "-pix_fmt", "rgb24", "pipe:1"],
        stdout=subprocess.PIPE, stderr=subprocess.PIPE,
    )
    tmp = out.with_name(f"{out.stem}.partial.mp4")
    encode = subprocess.Popen(
        [ffmpeg, "-y", "-v", "error", "-f", "rawvideo", "-pix_fmt", "rgb24", "-s", f"{width}x{height}", "-r", str(FPS),
         "-i", "pipe:0", *ENCODE_ARGS, "-an", "-movflags", "+faststart", str(tmp)],
        stdin=subprocess.PIPE, stderr=subprocess.PIPE,
    )
    frames = 0
    try:
        while True:
            raw = decode.stdout.read(frame_bytes)
            if len(raw) < frame_bytes:
                break
            frame = np.frombuffer(raw, dtype=np.uint8).reshape((height, width, 3))
            encode.stdin.write(transform(frame).tobytes())
            frames += 1
    finally:
        if renderer is not None:
            renderer.close()
        encode.stdin.close()
        dec_err = decode.stderr.read().decode(errors="replace")
        decode.wait()
        enc_err = encode.stderr.read().decode(errors="replace")
        enc_rc = encode.wait()
    if decode.returncode not in (0, None) or enc_rc != 0:
        tmp.unlink(missing_ok=True)
        raise RuntimeError(f"Clip render failed: {(dec_err or enc_err)[-2000:]}")
    if frames == 0:
        tmp.unlink(missing_ok=True)
        raise RuntimeError(f"No frames could be read from {source.name} between {start:.2f}s and {end:.2f}s.")
    tmp.replace(out)
    return frames / FPS


def render_remix(clips: list[dict], audio: dict, out: Path, width: int, height: int, style: str = "cartoon") -> Path:
    """Render each clip in the chosen style, join them, and add the soundtrack."""
    if style not in STYLES:
        raise ValueError(f"Unknown style {style!r}; use one of {sorted(STYLES)}.")
    if not clips:
        raise ValueError("A remix needs at least one clip.")
    ffmpeg = shutil.which("ffmpeg")
    if not ffmpeg:
        raise RuntimeError("FFmpeg is required to render remixes.")
    out = Path(out)
    with tempfile.TemporaryDirectory(prefix="remix-") as td:
        tdp = Path(td)
        parts = []
        total = 0.0
        for i, clip in enumerate(clips):
            part = tdp / f"clip_{i:03d}.mp4"
            start = _seconds(clip["start"])
            end = _seconds(clip["end"])
            total += cartoon_clip(Path(clip["source"]), part, start, end, width, height, style)
            parts.append(part)

        listing = tdp / "list.txt"
        listing.write_text("".join(f"file '{p.as_posix()}'\n" for p in parts), encoding="utf-8")
        joined = tdp / "joined.mp4"
        p = subprocess.run([ffmpeg, "-y", "-v", "error", "-f", "concat", "-safe", "0", "-i", str(listing),
                            "-c", "copy", str(joined)], capture_output=True, text=True)
        if p.returncode != 0:
            raise RuntimeError(f"Clip join failed: {p.stderr[-2000:]}")

        kind = str(audio.get("type") or "none")
        tmp_out = out.with_name(f"{out.stem}.partial.mp4")
        if kind == "none":
            audio_args = ["-f", "lavfi", "-t", f"{total:.3f}", "-i", "anullsrc=r=44100:cl=stereo"]
            audio_map = ["-map", "0:v:0", "-map", "1:a:0"]
        elif kind == "song":
            audio_args = ["-stream_loop", "-1", "-i", str(audio["path"])]
            audio_map = ["-map", "0:v:0", "-map", "1:a:0"]
        elif kind == "video" and has_audio(Path(audio["path"])):
            audio_args = ["-stream_loop", "-1", "-ss", f"{_seconds(audio.get('start', 0)):.3f}", "-i", str(audio["path"])]
            audio_map = ["-map", "0:v:0", "-map", "1:a:0"]
        elif kind in ("none", "video"):
            audio_args = ["-f", "lavfi", "-t", f"{total:.3f}", "-i", "anullsrc=r=44100:cl=stereo"]
            audio_map = ["-map", "0:v:0", "-map", "1:a:0"]
        else:
            raise ValueError(f"Unknown audio type {kind!r}.")
        filt = f"[1:a]atrim=0:{total:.3f},asetpts=PTS-STARTPTS,afade=t=in:st=0:d=1,afade=t=out:st={max(0, total - 1):.3f}:d=1,loudnorm=I=-15:LRA=7:TP=-1.5[a]"
        p = subprocess.run([ffmpeg, "-y", "-v", "error", "-i", str(joined), *audio_args,
                            "-filter_complex", filt, "-map", "0:v:0", "-map", "[a]",
                            "-c:v", "copy", "-c:a", "aac", "-b:a", "128k", "-ar", "44100",
                            "-shortest", "-movflags", "+faststart", str(tmp_out)],
                           capture_output=True, text=True)
        if p.returncode != 0:
            tmp_out.unlink(missing_ok=True)
            raise RuntimeError(f"Remix audio mix failed: {p.stderr[-2000:]}")
    tmp_out.replace(out)
    return out


def remix_seconds(clips: list[dict]) -> float:
    return sum(max(0.0, float(c["end"]) - float(c["start"])) for c in clips)
