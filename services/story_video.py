"""Illustrated story renderer.

A story is a list of scenes. Each scene is one painted (or otherwise still) image
with a slow push-in or pan, timed caption lines drawn over it, and an optional
duration. Every scene is encoded once to a file with the same settings; the
files are joined with the concat demuxer (-c copy) and a light ambience bed is
added at the end.

Scene spec:
  {"image": "/path/or/local.jpg", "seconds": 8.0,            # seconds optional
   "motion": "push" | "pan_left" | "pan_right" | "none",      # default push
   "captions": [{"text": "...", "start": 0.5, "end": 3.0}]}   # seconds within the scene
"""
from __future__ import annotations

import shutil
import subprocess
import tempfile
from pathlib import Path

from services.captions import Caption, _drawtext, _font_path

FPS = 30
ENCODE_ARGS = ["-c:v", "libx264", "-preset", "veryfast", "-crf", "20", "-pix_fmt", "yuv420p", "-profile:v", "high"]
MOTIONS = {"push", "pan_left", "pan_right", "none"}


def _scene_seconds(scene: dict) -> float:
    if scene.get("seconds"):
        return max(2.0, float(scene["seconds"]))
    caps = scene.get("captions") or []
    if caps:
        return max(4.0, max(float(c["end"]) for c in caps) + 1.0)
    return 5.0


def _zoompan(motion: str, total_frames: int, width: int, height: int) -> str:
    n = max(1, total_frames)
    if motion == "none":
        return f"zoompan=z=1:d=1:s={width}x{height}:fps={FPS}"
    if motion == "pan_left":
        return f"zoompan=z=1.12:d=1:x=(iw-iw/zoom)*(1-on/{n}):y=(ih-ih/zoom)/2:s={width}x{height}:fps={FPS}"
    if motion == "pan_right":
        return f"zoompan=z=1.12:d=1:x=(iw-iw/zoom)*on/{n}:y=(ih-ih/zoom)/2:s={width}x{height}:fps={FPS}"
    # push: slow push-in to 1.15x across the scene
    return f"zoompan=z='min(zoom+{0.15 / n:.8f},1.15)':d=1:x=(iw-iw/zoom)/2:y=(ih-ih/zoom)/2:s={width}x{height}:fps={FPS}"


def story_seconds(scenes: list[dict]) -> float:
    return sum(_scene_seconds(s) for s in scenes)


def render_scene(scene: dict, out: Path, width: int, height: int, font: str | None = None) -> float:
    """Encode one scene to out. Returns its duration in seconds."""
    ffmpeg = shutil.which("ffmpeg")
    if not ffmpeg:
        raise RuntimeError("FFmpeg is required to render story scenes.")
    image = Path(scene["image"])
    if not image.exists():
        raise RuntimeError(f"Scene image is missing: {image}")
    motion = str(scene.get("motion") or "push")
    if motion not in MOTIONS:
        raise ValueError(f"Unknown motion {motion!r}; use one of {sorted(MOTIONS)}.")
    seconds = _scene_seconds(scene)
    total_frames = int(round(seconds * FPS))

    # Source is scaled to cover 2x the output so zoom and pan stay sharp.
    cover_w, cover_h = width * 2, height * 2
    filters = [
        f"scale={cover_w}:{cover_h}:force_original_aspect_ratio=increase",
        f"crop={cover_w}:{cover_h}",
        _zoompan(motion, total_frames, width, height),
        "format=yuv420p",
    ]

    captions = [Caption(c["text"], float(c["start"]), float(c["end"])) for c in (scene.get("captions") or [])]
    font_file = _font_path(font) if captions else None
    size = max(18, round(height * 0.05))

    with tempfile.TemporaryDirectory(prefix="scene-") as td:
        tdp = Path(td)
        for i, cap in enumerate(captions):
            tf = tdp / f"caption_{i:03d}.txt"
            tf.write_text(cap.text, encoding="utf-8")
            filters.append(_drawtext(cap, tf, font_file, size, 0.5, f"h*0.80"))
        tmp = out.with_name(f"{out.stem}.partial.mp4")
        cmd = [ffmpeg, "-y", "-loop", "1", "-i", str(image), "-vf", ",".join(filters),
               "-t", f"{seconds:.3f}", "-r", str(FPS), *ENCODE_ARGS, "-an", str(tmp)]
        p = subprocess.run(cmd, capture_output=True, text=True)
        if p.returncode != 0:
            tmp.unlink(missing_ok=True)
            raise RuntimeError(f"Scene render failed: {p.stderr[-3000:]}")
    tmp.replace(out)
    return seconds


def render_story(scenes: list[dict], out: Path, width: int, height: int, ambience: bool = True) -> Path:
    """Render every scene, join them without re-encoding, and add an ambience bed."""
    if not scenes:
        raise ValueError("A story needs at least one scene.")
    ffmpeg = shutil.which("ffmpeg")
    if not ffmpeg:
        raise RuntimeError("FFmpeg is required to render stories.")
    out = Path(out)
    with tempfile.TemporaryDirectory(prefix="story-") as td:
        tdp = Path(td)
        parts = []
        for i, scene in enumerate(scenes):
            part = tdp / f"scene_{i:03d}.mp4"
            render_scene(scene, part, width, height)
            parts.append(part)

        listing = tdp / "list.txt"
        listing.write_text("".join(f"file '{p.as_posix()}'\n" for p in parts), encoding="utf-8")
        joined = tdp / "joined.mp4"
        p = subprocess.run([ffmpeg, "-y", "-f", "concat", "-safe", "0", "-i", str(listing),
                            "-c", "copy", "-movflags", "+faststart", str(joined)],
                           capture_output=True, text=True)
        if p.returncode != 0:
            raise RuntimeError(f"Scene join failed: {p.stderr[-3000:]}")

        total = story_seconds(scenes)
        tmp_out = out.with_name(f"{out.stem}.partial.mp4")
        if ambience:
            audio = ["-f", "lavfi", "-t", f"{total:.3f}", "-i", "anoisesrc=color=brown:amplitude=0.05:sample_rate=44100,lowpass=f=900,volume=0.6"]
            audio_map = ["-map", "0:v:0", "-map", "1:a:0"]
        else:
            audio = ["-f", "lavfi", "-t", f"{total:.3f}", "-i", "anullsrc=r=44100:cl=stereo"]
            audio_map = ["-map", "0:v:0", "-map", "1:a:0"]
        p = subprocess.run([ffmpeg, "-y", "-i", str(joined), *audio, *audio_map,
                            "-c:v", "copy", "-c:a", "aac", "-b:a", "128k", "-ar", "44100",
                            "-shortest", "-movflags", "+faststart", str(tmp_out)],
                           capture_output=True, text=True)
        if p.returncode != 0:
            tmp_out.unlink(missing_ok=True)
            raise RuntimeError(f"Story audio mix failed: {p.stderr[-3000:]}")
    tmp_out.replace(out)
    return out
