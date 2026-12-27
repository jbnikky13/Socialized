"""Free 2D character dance: cut a cartoon character out of its background and make it
bounce, pump and sway to the music. Runs on the existing worker with no paid AI service.

The song's loudness per frame drives a bounce and a small zoom on each beat, and a slow
sway runs underneath. Only the figure moves; the background is a plain colour.
"""
from __future__ import annotations

import shutil
import subprocess
import tempfile
from pathlib import Path

import cv2
import numpy as np

FPS = 30
SAMPLE_RATE = 22050
ENCODE_ARGS = ["-c:v", "libx264", "-preset", "veryfast", "-crf", "20", "-pix_fmt", "yuv420p", "-profile:v", "high"]


def cutout(img_bgr: np.ndarray, threshold: float = 55.0) -> np.ndarray:
    """Return the character as a BGRA crop. The background is taken from the image border."""
    border = np.concatenate([img_bgr[0], img_bgr[-1], img_bgr[:, 0], img_bgr[:, -1]])
    background = np.median(border.astype(np.float32), axis=0)
    diff = np.linalg.norm(img_bgr.astype(np.float32) - background, axis=2)
    mask = (diff > threshold).astype(np.uint8) * 255
    mask = cv2.morphologyEx(mask, cv2.MORPH_OPEN, np.ones((3, 3), np.uint8))
    mask = cv2.morphologyEx(mask, cv2.MORPH_CLOSE, np.ones((7, 7), np.uint8))
    count, labels, stats, _ = cv2.connectedComponentsWithStats(mask)
    if count <= 1:
        raise ValueError("No character found. Use one character on a plain background.")
    largest = 1 + int(np.argmax(stats[1:, cv2.CC_STAT_AREA]))
    keep = ((labels == largest) * 255).astype(np.uint8)
    # Fill only enclosed holes (light stripes, eyes). The background reachable from the
    # outside, including the gap between the legs, stays transparent.
    outside = 255 - keep
    flood = outside.copy()
    flood_mask = np.zeros((flood.shape[0] + 2, flood.shape[1] + 2), np.uint8)
    cv2.floodFill(flood, flood_mask, (0, 0), 0)
    filled = keep | flood
    x, y, w, h = cv2.boundingRect(filled)
    bgra = cv2.cvtColor(img_bgr, cv2.COLOR_BGR2BGRA)
    bgra[:, :, 3] = filled
    return bgra[y:y + h, x:x + w].copy()


def audio_energy(audio_path: Path, duration: float) -> np.ndarray:
    """Loudness per video frame, normalised 0..1, with a fast attack and a slower release."""
    ffmpeg = shutil.which("ffmpeg")
    if not ffmpeg:
        raise RuntimeError("FFmpeg is required for the dance render.")
    raw = subprocess.run(
        [ffmpeg, "-v", "error", "-i", str(audio_path), "-vn", "-ac", "1", "-ar", str(SAMPLE_RATE), "-f", "f32le", "pipe:1"],
        capture_output=True,
    ).stdout
    samples = np.frombuffer(raw, dtype=np.float32)
    hop = SAMPLE_RATE // FPS
    frames = int(duration * FPS)
    padded = np.zeros(frames * hop, dtype=np.float32)
    usable = min(samples.size, padded.size)
    padded[:usable] = samples[:usable]
    rms = np.sqrt(np.mean(padded.reshape(frames, hop) ** 2, axis=1))
    low, high = np.percentile(rms, 5), np.percentile(rms, 95)
    env = np.clip((rms - low) / max(high - low, 1e-6), 0, 1)
    smooth = np.zeros_like(env)
    for i in range(frames):
        smooth[i] = max(env[i], smooth[i - 1] * 0.85 if i else 0.0)
    return smooth


def render_dance(character_bgra: np.ndarray, energy: np.ndarray, out: Path, width: int, height: int,
                 background_rgb=(245, 240, 225)) -> Path:
    """Render one frame per energy value. Writes a silent MP4 to out. Frames are RGB."""
    ffmpeg = shutil.which("ffmpeg")
    if not ffmpeg:
        raise RuntimeError("FFmpeg is required for the dance render.")
    character_bgra = cv2.cvtColor(character_bgra, cv2.COLOR_BGRA2RGBA)
    ch, cw = character_bgra.shape[:2]
    base_scale = (height * 0.78) / ch
    background = np.full((height, width, 3), background_rgb, dtype=np.uint8)
    out = Path(out)
    tmp = out.with_name(f"{out.stem}.partial.mp4")
    encode = subprocess.Popen(
        [ffmpeg, "-y", "-v", "error", "-f", "rawvideo", "-pix_fmt", "rgb24", "-s", f"{width}x{height}", "-r", str(FPS),
         "-i", "pipe:0", *ENCODE_ARGS, "-an", "-movflags", "+faststart", str(tmp)],
        stdin=subprocess.PIPE, stderr=subprocess.PIPE,
    )
    try:
        for i, e in enumerate(energy):
            t = i / FPS
            scale = base_scale * (1.0 + 0.05 * e)
            angle = 2.0 * np.sin(2 * np.pi * 0.5 * t) + 1.5 * e
            bounce = height * 0.06 * e
            bottom_x = width / 2.0
            bottom_y = height * 0.92 - bounce
            matrix = cv2.getRotationMatrix2D((cw / 2.0, ch), angle, scale)
            matrix[0, 2] += bottom_x - cw / 2.0
            matrix[1, 2] += bottom_y - ch
            warped = cv2.warpAffine(character_bgra, matrix, (width, height), flags=cv2.INTER_LINEAR,
                                    borderMode=cv2.BORDER_CONSTANT, borderValue=(0, 0, 0, 0))
            alpha = warped[:, :, 3:4].astype(np.float32) / 255.0
            frame = background * (1 - alpha) + warped[:, :, :3] * alpha
            encode.stdin.write(frame.astype(np.uint8).tobytes())
    finally:
        encode.stdin.close()
        err = encode.stderr.read().decode(errors="replace")
        rc = encode.wait()
    if rc != 0:
        tmp.unlink(missing_ok=True)
        raise RuntimeError(f"Dance render failed: {err[-2000:]}")
    tmp.replace(out)
    return out


def add_song(video: Path, audio_path: Path, out: Path) -> Path:
    """Mux the song onto the silent render, ending with the shorter of the two."""
    ffmpeg = shutil.which("ffmpeg")
    tmp = out.with_name(f"{out.stem}.partial.mp4")
    p = subprocess.run([ffmpeg, "-y", "-v", "error", "-i", str(video), "-i", str(audio_path),
                        "-map", "0:v:0", "-map", "1:a:0", "-c:v", "copy", "-c:a", "aac", "-b:a", "128k",
                        "-ar", "44100", "-af", "loudnorm=I=-15:LRA=7:TP=-1.5", "-shortest",
                        "-movflags", "+faststart", str(tmp)], capture_output=True, text=True)
    if p.returncode != 0:
        tmp.unlink(missing_ok=True)
        raise RuntimeError(f"Song mix failed: {p.stderr[-2000:]}")
    tmp.replace(out)
    return out


def song_seconds(audio_path: Path, cap: float = 600.0) -> float:
    p = subprocess.run(["ffprobe", "-v", "error", "-show_entries", "format=duration", "-of", "csv=p=0", str(audio_path)],
                       capture_output=True, text=True, timeout=120)
    if p.returncode != 0 or not p.stdout.strip():
        raise RuntimeError("Could not read the song's length.")
    return max(2.0, min(float(p.stdout.strip()), cap))


def silent_energy(duration: float) -> np.ndarray:
    """A steady 120 BPM pulse for remixes with no soundtrack."""
    frames = int(duration * FPS)
    t = np.arange(frames) / FPS
    return (0.25 + 0.2 * (0.5 + 0.5 * np.sin(2 * np.pi * 2 * t))).astype(np.float64)


def render_character_remix(character_path: Path, soundtrack, seconds: float, out: Path, width: int, height: int) -> Path:
    """Animate one character to a soundtrack (or a steady pulse) for `seconds`, writing an MP4 to out."""
    img = cv2.imread(str(character_path), cv2.IMREAD_COLOR)
    if img is None:
        raise ValueError("Could not read the character picture.")
    character = cutout(img)
    energy = audio_energy(Path(soundtrack), seconds) if soundtrack else silent_energy(seconds)
    silent = out.with_name(f"{out.stem}_silent.mp4")
    render_dance(character, energy, silent, width, height)
    if soundtrack:
        add_song(silent, Path(soundtrack), out)
    else:
        silent.replace(out)
    return out

