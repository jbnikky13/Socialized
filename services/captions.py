"""Burn timed captions into a finished video.

Captions are drawn with ffmpeg's drawtext filter, one filter per caption, each
limited to its own time window with a fade in and out. The video is re-encoded
once; audio is copied unchanged. Text is written to temporary files so quotes,
colons and other filter-special characters never reach the filtergraph.
"""
from __future__ import annotations

import shutil
import subprocess
import tempfile
from dataclasses import dataclass
from pathlib import Path

DEFAULT_FONT_CANDIDATES = (
    "/usr/share/fonts/truetype/dejavu/DejaVuSans.ttf",
    "/usr/share/fonts/truetype/liberation/LiberationSans-Regular.ttf",
)


@dataclass(frozen=True)
class Caption:
    text: str
    start: float
    end: float

    def __post_init__(self) -> None:
        if not self.text.strip():
            raise ValueError("Caption text is empty.")
        if self.end <= self.start:
            raise ValueError(f"Caption {self.text!r} ends before it starts.")


def evenly_timed(lines: list[str], start: float, end: float, gap: float = 0.6) -> list[Caption]:
    """Spread lines across [start, end], one after another, with a short gap between them."""
    if not lines:
        return []
    span = max(0.1, end - start)
    slot = span / len(lines)
    out = []
    for i, line in enumerate(lines):
        s = start + i * slot
        e = s + max(0.5, slot - gap)
        out.append(Caption(line, round(s, 3), round(min(e, end), 3)))
    return out


def captions_from_payload(spec, total_seconds: float) -> list[Caption]:
    """Accept either explicit timed captions or a list of lines to spread over the video.

    spec: [{"text": "...", "start": 1.0, "end": 5.0}, ...]  or  {"lines": ["...", ...]}
    """
    if isinstance(spec, dict) and "lines" in spec:
        return evenly_timed([str(x) for x in spec["lines"]], 1.0, max(2.0, total_seconds - 1.0))
    if isinstance(spec, list):
        return [Caption(str(item["text"]), float(item["start"]), float(item["end"])) for item in spec]
    raise ValueError("captions must be a list of {text,start,end} or {lines:[...]}.")


def _font_path(font: str | None) -> str:
    candidates = [font] if font else []
    candidates += list(DEFAULT_FONT_CANDIDATES)
    for c in candidates:
        if c and Path(c).exists():
            return c
    raise RuntimeError("No usable font file found for captions; pass font=... explicitly.")


def _drawtext(caption: Caption, textfile: Path, font: str, fontsize: int, fade: float,
              y_expr: str) -> str:
    s, e = caption.start, caption.end
    f = min(fade, (e - s) / 2)
    # Alpha ramps 0 -> 1 -> 0 across the caption window. Commas are escaped for the filtergraph.
    alpha = (
        f"if(lt(t\\,{s})\\,0\\,"
        f"if(lt(t\\,{s + f})\\,(t-{s})/{f}\\,"
        f"if(lt(t\\,{e - f})\\,1\\,"
        f"if(lt(t\\,{e})\\,({e}-t)/{f}\\,0))))"
    )
    return (
        f"drawtext=fontfile={font}:textfile={textfile}:fontsize={fontsize}:"
        f"fontcolor=white:borderw=2:bordercolor=black@0.55:"
        f"shadowcolor=black@0.45:shadowx=2:shadowy=2:"
        f"x=(w-text_w)/2:y={y_expr}:"
        f"alpha='{alpha}'"
    )


def add_captions(src: str | Path, dst: str | Path, captions: list[Caption], *,
                 font: str | None = None, fontsize: int | None = None,
                 fade: float = 0.5, y_fraction: float = 0.80,
                 crf: int = 20, preset: str = "veryfast") -> str:
    """Re-encode src with captions burned in, writing to dst. Returns dst.

    Writes to a temporary name ending in .mp4 and renames it only when ffmpeg exits 0.
    """
    ffmpeg = shutil.which("ffmpeg")
    if not ffmpeg:
        raise RuntimeError("FFmpeg is required to burn captions.")
    if not captions:
        raise ValueError("No captions given.")
    src, dst = Path(src), Path(dst)
    font_file = _font_path(font)

    with tempfile.TemporaryDirectory(prefix="captions-") as td:
        tdp = Path(td)
        size_probe = subprocess.run(
            ["ffprobe", "-v", "error", "-select_streams", "v:0",
             "-show_entries", "stream=height", "-of", "csv=p=0", str(src)],
            capture_output=True, text=True, check=True,
        )
        height = int(size_probe.stdout.strip())
        size = fontsize or max(18, round(height * 0.055))
        y_expr = f"h*{y_fraction}"

        filters = []
        for i, cap in enumerate(captions):
            tf = tdp / f"caption_{i:03d}.txt"
            tf.write_text(cap.text, encoding="utf-8")
            filters.append(_drawtext(cap, tf, font_file, size, fade, y_expr))
        vf = ",".join(filters) + ",format=yuv420p"

        tmp_out = dst.with_name(f"{dst.stem}.partial.mp4")
        cmd = [
            ffmpeg, "-y", "-i", str(src),
            "-vf", vf,
            "-map", "0:v:0", "-map", "0:a:0?",
            "-c:v", "libx264", "-preset", preset, "-crf", str(crf), "-pix_fmt", "yuv420p",
            "-c:a", "copy", "-movflags", "+faststart",
            str(tmp_out),
        ]
        p = subprocess.run(cmd, capture_output=True, text=True)
        if p.returncode != 0:
            tmp_out.unlink(missing_ok=True)
            raise RuntimeError(f"Caption burn-in failed: {p.stderr[-3000:]}")
    tmp_out.replace(dst)
    return str(dst)
