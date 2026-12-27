"""Lyric acting: a stick figure acts out a song's lyrics.

Words that match an action (run, cry, wave, ...) trigger that action for a moment.
Other lines get a mood pose from the song's energy, and the pose varies from line to
line, so the figure is not dancing all the time. Transcription uses faster-whisper.
"""
from __future__ import annotations

import math
import re
import shutil
import subprocess
from pathlib import Path

import cv2
import numpy as np

from services.character_dance import FPS, add_song, audio_energy

BG_BGR = (225, 240, 245)  # cream, the same as the dance renders (RGB 245,240,225)
INK = (40, 40, 40)

ACTION_WORDS = {
    "wave": {"hey", "hi", "hello", "wave", "bye", "goodbye"},
    "run": {"run", "running", "runs", "chase", "escape"},
    "jump": {"jump", "jumping", "hop"},
    "cry": {"cry", "crying", "tears", "tear", "sad", "alone", "lonely", "hurt", "pain"},
    "laugh": {"laugh", "laughing", "smile", "smiling", "happy", "joy", "fun"},
    "point": {"look", "there", "see"},
    "clap": {"clap", "clapping"},
    "hug": {"hug", "hold", "embrace", "love", "arms"},
    "punch": {"fight", "hit", "punch", "fist"},
    "fall": {"fall", "falling", "drop", "gone"},
    "walk": {"walk", "walking", "step", "leave"},
}
WORD_TO_ACTION = {w: a for a, words in ACTION_WORDS.items() for w in words}
MOODS = ("sway", "gesture", "stomp")

# Rig lengths, as a fraction of the figure height (about 1.0 in total).
T_LEN, NECK, HEAD_R = 0.30, 0.05, 0.065
ARM_U, ARM_L = 0.16, 0.15
LEG_U, LEG_L = 0.25, 0.25
SHOULDER_HALF, HIP_HALF = 0.09, 0.04

BASE = {"lean": 0.0, "head": 0.0, "dy": 0.0, "L1": 15.0, "L2": 10.0, "R1": -15.0, "R2": -10.0,
        "LL1": -4.0, "LL2": 0.0, "RL1": 4.0, "RL2": 0.0}


def _words(text: str) -> list[str]:
    return re.findall(r"[a-z']+", text.lower())


def _ascii(text: str) -> str:
    return text.encode("ascii", "ignore").decode("ascii").strip()


def transcribe(song: Path) -> list[dict]:
    """Return [{'start','end','text','words':[{'start','end','word'}]}] from the song's vocals."""
    from faster_whisper import WhisperModel

    model = WhisperModel("base", device="cpu", compute_type="int8")
    segments, _ = model.transcribe(str(song), word_timestamps=True, vad_filter=True)
    out = []
    for seg in segments:
        words = [{"start": float(w.start), "end": float(w.end), "word": w.word.strip()} for w in (seg.words or [])]
        text = seg.text.strip()
        if text:
            out.append({"start": float(seg.start), "end": float(seg.end), "text": text, "words": words})
    return out


def build_timeline(segments: list[dict], duration: float) -> list[dict]:
    """Spans of (start, end, kind, name, seed, text). Kind is 'action' or 'mood'."""
    spans: list[dict] = []
    for i, seg in enumerate(segments):
        text = _ascii(seg["text"])
        mood_name = MOODS[i % len(MOODS)]
        for w in seg.get("words") or []:
            action = WORD_TO_ACTION.get(_words(w["word"])[0]) if _words(w["word"]) else None
            if not action:
                continue
            start = max(0.0, w["start"])
            length = min(1.6, max(0.8, seg["end"] - start + 0.4))
            spans.append({"start": start, "end": start + length, "kind": "action", "name": action, "seed": i, "text": text})
        spans.append({"start": seg["start"], "end": seg["end"], "kind": "mood", "name": mood_name,
                      "seed": i, "text": text})
    # Actions are checked before moods when a frame is drawn; keep both lists sorted by start.
    spans = [s for s in spans if s["start"] < duration]
    return sorted(spans, key=lambda s: s["start"])


def _pose(name: str, t: float, length: float, e: float, seed: int) -> dict:
    p = dict(BASE)
    w = 2 * math.pi
    ph = w * (0.6 + e) * t
    if name == "wave":
        p.update(R1=158.0, R2=118.0 + 35 * math.sin(ph * 2.2), head=-6.0)
    elif name == "cry":
        s = math.sin(ph * 2)
        p.update(L1=150.0, L2=20.0, R1=-150.0, R2=-20.0, head=24.0 + 3 * s, lean=8.0, dy=0.012 * s)
    elif name == "laugh":
        b = abs(math.sin(ph * 1.5))
        p.update(L1=168.0, L2=172.0, R1=-168.0, R2=-172.0, head=-12.0, dy=0.03 * b)
    elif name == "jump":
        hop = abs(math.sin(ph * 0.9))
        p.update(L1=172.0, L2=176.0, R1=-172.0, R2=-176.0, dy=0.22 * hop, LL1=-12.0, RL1=12.0)
    elif name == "run":
        s = math.sin(ph * 2.5)
        p.update(lean=8.0, LL1=35 * s, LL2=max(0.0, -s) * 40, RL1=-35 * s, RL2=max(0.0, s) * 40,
                 L1=-40 * s, R1=40 * s, dy=0.02 * abs(math.sin(ph * 2.5)))
    elif name == "walk":
        s = math.sin(ph * 1.2)
        p.update(LL1=18 * s, RL1=-18 * s, L1=-15 * s, R1=15 * s, dy=0.01 * abs(s))
    elif name == "point":
        p.update(R1=78.0, R2=84.0, head=-4.0)
    elif name == "clap":
        s = math.sin(ph * 3)
        p.update(L1=72.0 + 6 * s, L2=-108.0, R1=-72.0 - 6 * s, R2=108.0, dy=0.01 * abs(s))
    elif name == "hug":
        p.update(L1=58.0, L2=-112.0, R1=-58.0, R2=112.0, head=8.0, lean=4.0)
    elif name == "punch":
        ext = max(0.0, math.sin(ph * 1.5))
        p.update(R1=85.0 + 5 * ext, R2=92.0 - 12 * ext, lean=-6.0 * ext)
    elif name == "fall":
        f = min(1.0, t / max(0.2, length))
        p.update(lean=30.0 * f, L1=-110.0 * f, R1=115.0 * f, LL1=-16.0 * f, RL1=16.0 * f, dy=-0.05 * f)
    else:  # mood pattern, chosen per line so the figure does not repeat one move
        amp = 0.6 + 0.8 * e
        if name == "sway":
            s = math.sin(ph)
            p.update(lean=4.0 * s, L1=15 + 8 * amp * s, R1=-15 - 8 * amp * s, dy=0.006 * abs(s))
        elif name == "gesture":
            s = math.sin(ph * 1.3)
            p.update(R1=35 + 35 * amp * max(0.0, s), R2=60 + 18 * s, L1=10.0, lean=3.0 * s, head=-3.0 * s)
        elif name == "stomp":
            s = max(0.0, math.sin(ph * 1.6))
            p.update(LL1=24 * s, RL1=-4.0, L1=18.0, R1=-18.0, dy=0.008 * e * s)
        if seed % 2 == 1:
            p["lean"] = -p["lean"]
    return p


def _joints(p: dict, base_x: float, base_y: float, unit: float) -> dict:
    """Forward kinematics. Angles are in degrees from straight down, positive towards +x."""
    def v(deg, length):
        r = math.radians(deg)
        return math.sin(r) * length, math.cos(r) * length

    def up(deg, length):
        r = math.radians(deg)
        return math.sin(r) * length, -math.cos(r) * length

    lean = math.radians(p["lean"])
    hip = np.array([base_x, base_y - p["dy"] * unit], dtype=float)
    tx, ty = up(p["lean"], T_LEN * unit)
    shoulder_c = hip + np.array([tx, ty])
    nx, ny = up(p["lean"] + p["head"] * 0.5, NECK * unit)
    neck = shoulder_c + np.array([nx, ny])
    hx, hy = up(p["lean"] + p["head"], (NECK + HEAD_R) * unit)
    head = shoulder_c + np.array([hx, hy])
    right_dir = np.array([math.cos(lean), math.sin(lean)])
    sR = shoulder_c + right_dir * SHOULDER_HALF * unit
    sL = shoulder_c - right_dir * SHOULDER_HALF * unit
    elR = sR + np.array(v(p["R1"], ARM_U * unit))
    elL = sL + np.array(v(p["L1"], ARM_U * unit))
    wrR = elR + np.array(v(p["R2"], ARM_L * unit))
    wrL = elL + np.array(v(p["L2"], ARM_L * unit))
    hipR = hip + np.array([HIP_HALF * unit, 0.0])
    hipL = hip - np.array([HIP_HALF * unit, 0.0])
    knR = hipR + np.array(v(p["RL1"], LEG_U * unit))
    knL = hipL + np.array(v(p["LL1"], LEG_U * unit))
    anR = knR + np.array(v(p["RL2"], LEG_L * unit))
    anL = knL + np.array(v(p["LL2"], LEG_L * unit))
    return {"head": head, "neck": neck, "hip": hip, "shoulder_c": shoulder_c,
            "sR": sR, "sL": sL, "elR": elR, "elL": elL, "wrR": wrR, "wrL": wrL,
            "hipR": hipR, "hipL": hipL, "knR": knR, "knL": knL, "anR": anR, "anL": anL}


def _draw(frame: np.ndarray, p: dict, unit: float, base_x: float, base_y: float, caption: str) -> None:
    j = _joints(p, base_x, base_y, unit)
    th = max(2, int(unit * 0.012))
    pt = lambda k: tuple(int(round(c)) for c in j[k])
    for a, b in [("neck", "hip"), ("sR", "elR"), ("elR", "wrR"), ("sL", "elL"), ("elL", "wrL"),
                 ("hipR", "knR"), ("knR", "anR"), ("hipL", "knL"), ("knL", "anL"), ("sR", "sL")]:
        cv2.line(frame, pt(a), pt(b), INK, th, cv2.LINE_AA)
    cv2.circle(frame, pt("head"), int(HEAD_R * unit), INK, th, cv2.LINE_AA)
    if caption:
        scale = max(0.5, frame.shape[0] / 800)
        (tw, _), _ = cv2.getTextSize(caption, cv2.FONT_HERSHEY_SIMPLEX, scale, 2)
        x = max(10, (frame.shape[1] - tw) // 2)
        cv2.putText(frame, caption, (x, int(frame.shape[0] * 0.1)), cv2.FONT_HERSHEY_SIMPLEX, scale, INK, 2, cv2.LINE_AA)


def _smooth(current: dict, target: dict, dt: float) -> dict:
    k = 1 - math.exp(-dt * 9.0)
    return {key: current[key] + (target[key] - current[key]) * k for key in target}


def render_song_acting(song: Path, out: Path, width: int, height: int, seconds: float,
                       segments: list[dict] | None = None) -> Path:
    """Render a stick figure acting the lyrics over the song, and mux the song in."""
    ffmpeg = shutil.which("ffmpeg")
    if not ffmpeg:
        raise RuntimeError("FFmpeg is required for lyric acting.")
    seconds = max(2.0, float(seconds))
    if segments is None:
        segments = transcribe(song)
    energy = audio_energy(song, seconds)
    timeline = build_timeline(segments, seconds)
    actions = [s for s in timeline if s["kind"] == "action"]
    moods = [s for s in timeline if s["kind"] == "mood"]
    texts = [(s["start"], s["end"], _ascii(s["text"])) for s in segments]

    unit = height * 0.72
    base_x = width / 2
    base_y = height * 0.92 - (LEG_U + LEG_L) * unit  # hips, so the feet stand on the ground line
    out = Path(out)
    silent = out.with_name(f"{out.stem}_silent.mp4")
    cmd = [ffmpeg, "-y", "-v", "error", "-f", "rawvideo", "-pix_fmt", "bgr24", "-s", f"{width}x{height}",
           "-r", str(FPS), "-i", "-", "-an", "-c:v", "libx264", "-preset", "veryfast", "-crf", "20",
           "-pix_fmt", "yuv420p", str(silent)]
    proc = subprocess.Popen(cmd, stdin=subprocess.PIPE)
    try:
        current = dict(BASE)
        frames = len(energy)
        bg = np.full((height, width, 3), BG_BGR, dtype=np.uint8)
        for i in range(frames):
            t = i / FPS
            e = float(energy[i])
            span = next((s for s in actions if s["start"] <= t < s["end"]), None)
            if span is None:
                span = next((s for s in moods if s["start"] <= t < s["end"]), None)
            if span is not None:
                target = _pose(span["name"], t - span["start"], span["end"] - span["start"], e, span["seed"])
            else:
                target = _pose("sway", t, 1.0, e, 0)
            current = _smooth(current, target, 1.0 / FPS)
            frame = bg.copy()
            cap = next((txt for st, en, txt in texts if st <= t < en), "")
            _draw(frame, current, unit, base_x, base_y, cap)
            proc.stdin.write(frame.tobytes())
    finally:
        proc.stdin.close()
        rc = proc.wait()
    if rc != 0:
        raise RuntimeError("Lyric acting render failed.")
    add_song(silent, song, out)
    silent.unlink(missing_ok=True)
    return out
