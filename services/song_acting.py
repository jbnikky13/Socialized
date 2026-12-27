"""Lyric acting: stick figures act out a song's lyrics.

Words that match an action (run, cry, wave, ...) trigger that action for a moment.
Other lines get a mood pose from the song's energy, and the pose changes from line to
line, so the figures are not dancing all the time. Up to three figures appear; the
first acts on the lyrics and the others react. The background follows the genre.
Transcription uses faster-whisper.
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

GENRES = ("auto", "hiphop", "afrobeats", "rnb", "rock", "gospel", "chill")
LOOKS = ("flat", "stick")
NAMES = ("Lead", "Friend", "Crew")
FLAT_OUTFITS = [  # BGR: purple, pink, teal bodies like the reference video
    {"body": (240, 110, 150), "cap": (170, 60, 120)},
    {"body": (165, 80, 235), "cap": (150, 40, 90)},
    {"body": (170, 190, 60), "cap": (60, 120, 40)},
]
INK = (40, 40, 40)
SKIN = (150, 185, 225)  # BGR
COLLAR = (240, 240, 240)
OUTFITS = [
    {"jacket": (58, 52, 48), "trousers": (34, 34, 34), "cap": (30, 30, 30)},   # charcoal suit, black cap
    {"jacket": (48, 30, 120), "trousers": (30, 30, 58), "cap": (40, 25, 95)},  # burgundy jacket, wine cap
    {"jacket": (110, 62, 28), "trousers": (58, 42, 30), "cap": (55, 35, 20)},  # navy-brown, brown cap
]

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
        for w in seg.get("words") or []:
            tokens = _words(w["word"])
            action = WORD_TO_ACTION.get(tokens[0]) if tokens else None
            if not action:
                continue
            start = max(0.0, w["start"])
            length = min(1.6, max(0.8, seg["end"] - start + 0.4))
            spans.append({"start": start, "end": start + length, "kind": "action", "name": action, "seed": i, "text": text})
        spans.append({"start": seg["start"], "end": seg["end"], "kind": "mood", "name": MOODS[i % len(MOODS)],
                      "seed": i, "text": text})
    spans = [s for s in spans if s["start"] < duration]
    return sorted(spans, key=lambda s: s["start"])


def _pose(name: str, t: float, length: float, e: float, seed: int) -> dict:
    p = dict(BASE)
    ph = 2 * math.pi * (0.6 + e) * t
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
    else:  # mood patterns, picked per line so the figure does not repeat one move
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
        return np.array([math.sin(r) * length, math.cos(r) * length])

    def up(deg, length):
        r = math.radians(deg)
        return np.array([math.sin(r) * length, -math.cos(r) * length])

    lean = math.radians(p["lean"])
    hip = np.array([base_x, base_y - p["dy"] * unit], dtype=float)
    shoulder_c = hip + up(p["lean"], T_LEN * unit)
    neck = shoulder_c + up(p["lean"] + p["head"] * 0.5, NECK * unit)
    head = shoulder_c + up(p["lean"] + p["head"], (NECK + HEAD_R) * unit)
    right_dir = np.array([math.cos(lean), math.sin(lean)])
    sR = shoulder_c + right_dir * SHOULDER_HALF * unit
    sL = shoulder_c - right_dir * SHOULDER_HALF * unit
    elR = sR + v(p["R1"], ARM_U * unit)
    elL = sL + v(p["L1"], ARM_U * unit)
    wrR = elR + v(p["R2"], ARM_L * unit)
    wrL = elL + v(p["L2"], ARM_L * unit)
    hipR = hip + np.array([HIP_HALF * unit, 0.0])
    hipL = hip - np.array([HIP_HALF * unit, 0.0])
    knR = hipR + v(p["RL1"], LEG_U * unit)
    knL = hipL + v(p["LL1"], LEG_U * unit)
    anR = knR + v(p["RL2"], LEG_L * unit)
    anL = knL + v(p["LL2"], LEG_L * unit)
    return {"head": head, "neck": neck, "hip": hip, "shoulder_c": shoulder_c,
            "sR": sR, "sL": sL, "elR": elR, "elL": elL, "wrR": wrR, "wrL": wrL,
            "hipR": hipR, "hipL": hipL, "knR": knR, "knL": knL, "anR": anR, "anL": anL}


def _draw_figure(frame: np.ndarray, p: dict, unit: float, base_x: float, base_y: float, outfit: dict) -> None:
    """A dressed stick figure: trousers, shoes, jacket with a white collar, sleeves, skin, and a cap."""
    j = _joints(p, base_x, base_y, unit)
    pt = lambda k: tuple(int(round(c)) for c in j[k])
    trouser_th = max(3, int(unit * 0.05))
    sleeve_th = max(3, int(unit * 0.04))
    for a, b in [("hipR", "knR"), ("knR", "anR"), ("hipL", "knL"), ("knL", "anL")]:
        cv2.line(frame, pt(a), pt(b), outfit["trousers"], trouser_th, cv2.LINE_AA)
    for k in ("anR", "anL"):
        cv2.circle(frame, pt(k), max(2, int(unit * 0.03)), (25, 25, 25), -1, cv2.LINE_AA)
    torso = np.array([pt("sL"), pt("sR"), pt("hipR"), pt("hipL")], np.int32)
    cv2.fillPoly(frame, [torso], outfit["jacket"], cv2.LINE_AA)
    collar_th = max(1, int(unit * 0.012))
    cv2.line(frame, pt("neck"), pt("sR"), COLLAR, collar_th, cv2.LINE_AA)
    cv2.line(frame, pt("neck"), pt("sL"), COLLAR, collar_th, cv2.LINE_AA)
    for a, b in [("sR", "elR"), ("elR", "wrR"), ("sL", "elL"), ("elL", "wrL")]:
        cv2.line(frame, pt(a), pt(b), outfit["jacket"], sleeve_th, cv2.LINE_AA)
    for k in ("wrR", "wrL"):
        cv2.circle(frame, pt(k), max(2, int(unit * 0.018)), SKIN, -1, cv2.LINE_AA)
    cv2.line(frame, pt("neck"), pt("shoulder_c"), SKIN, max(2, int(unit * 0.02)), cv2.LINE_AA)
    hc = pt("head")
    r = int(HEAD_R * unit)
    cv2.circle(frame, hc, r, SKIN, -1, cv2.LINE_AA)
    cap_y = hc[1] - max(1, r // 6)
    cv2.ellipse(frame, (hc[0], cap_y), (r + 2, r + 2), 0, 180, 360, outfit["cap"], -1, cv2.LINE_AA)
    cv2.line(frame, (hc[0] - r - 2, cap_y), (hc[0] + r + int(r * 0.9), cap_y + max(1, r // 8)),
             outfit["cap"], max(2, r // 4), cv2.LINE_AA)


def _caption(frame: np.ndarray, text: str) -> None:
    if not text:
        return
    scale = max(0.5, frame.shape[0] / 800)
    (tw, _), _ = cv2.getTextSize(text, cv2.FONT_HERSHEY_SIMPLEX, scale, 2)
    x = max(10, (frame.shape[1] - tw) // 2)
    y = int(frame.shape[0] * 0.1)
    cv2.putText(frame, text, (x, y), cv2.FONT_HERSHEY_SIMPLEX, scale, (20, 20, 20), 6, cv2.LINE_AA)
    cv2.putText(frame, text, (x, y), cv2.FONT_HERSHEY_SIMPLEX, scale, (250, 250, 250), 2, cv2.LINE_AA)


def _gradient(h: int, w: int, top, bottom) -> np.ndarray:
    t = np.linspace(0.0, 1.0, h, dtype=np.float32)[:, None, None]
    top_a = np.array(top, dtype=np.float32)[None, None, :]
    bottom_a = np.array(bottom, dtype=np.float32)[None, None, :]
    col = top_a * (1 - t) + bottom_a * t  # (h, 1, 3)
    return np.repeat(col, w, axis=1).astype(np.uint8)


def make_background(genre: str, width: int, height: int) -> np.ndarray:
    """A still background for the genre, in BGR. Shapes use a fixed seed so they repeat."""
    rng = np.random.default_rng(7)
    if genre == "hiphop":
        img = _gradient(height, width, (50, 22, 18), (95, 30, 60))
        for _ in range(26):
            bw = int(rng.integers(width // 30, width // 12))
            bh = int(rng.integers(height // 8, height // 2))
            x = int(rng.integers(0, width))
            cv2.rectangle(img, (x, height - bh), (x + bw, height), (30, 14, 22), -1)
        cv2.line(img, (0, int(height * 0.78)), (width, int(height * 0.78)), (255, 0, 200), 3, cv2.LINE_AA)
        cv2.line(img, (0, int(height * 0.3)), (width, int(height * 0.36)), (255, 255, 0), 2, cv2.LINE_AA)
    elif genre == "afrobeats":
        img = _gradient(height, width, (60, 110, 230), (120, 60, 200))
        cv2.circle(img, (int(width * 0.7), int(height * 0.5)), int(height * 0.14), (80, 190, 255), -1, cv2.LINE_AA)
        dune = np.array([[0, height], [0, int(height * 0.82)], [width // 3, int(height * 0.76)],
                         [width * 2 // 3, int(height * 0.84)], [width, int(height * 0.78)], [width, height]], np.int32)
        cv2.fillPoly(img, [dune], (40, 60, 120), cv2.LINE_AA)
    elif genre == "rnb":
        img = _gradient(height, width, (40, 10, 25), (95, 30, 70))
        overlay = img.copy()
        for _ in range(18):
            cx, cy = int(rng.integers(0, width)), int(rng.integers(0, height))
            rad = int(rng.integers(height // 12, height // 4))
            cv2.circle(overlay, (cx, cy), rad, (140, 90, 200), -1, cv2.LINE_AA)
        img = cv2.addWeighted(overlay, 0.22, img, 0.78, 0)
    elif genre == "rock":
        img = _gradient(height, width, (14, 10, 10), (40, 30, 34))
        overlay = img.copy()
        for x0, x1 in ((width * 0.15, width * 0.3), (width * 0.7, width * 0.85)):
            tri = np.array([[width // 2, 0], [int(x0), height], [int(x1), height]], np.int32)
            cv2.fillPoly(overlay, [tri], (150, 150, 190), cv2.LINE_AA)
        img = cv2.addWeighted(overlay, 0.25, img, 0.75, 0)
    elif genre == "gospel":
        img = _gradient(height, width, (250, 250, 255), (120, 200, 250))
        overlay = img.copy()
        for k in range(18):
            ang = math.radians(-70 + k * 8)
            x2 = int(width / 2 + math.cos(ang) * width)
            y2 = int(height * 0.1 + abs(math.sin(ang)) * height * 1.4)
            cv2.line(overlay, (width // 2, 0), (x2, y2), (200, 250, 255), 26, cv2.LINE_AA)
        img = cv2.addWeighted(overlay, 0.35, img, 0.65, 0)
    else:  # chill / default: the cream background used by the other renders
        img = np.full((height, width, 3), (225, 240, 245), dtype=np.uint8)
        overlay = img.copy()
        for _ in range(10):
            cx, cy = int(rng.integers(0, width)), int(rng.integers(0, height))
            cv2.circle(overlay, (cx, cy), int(rng.integers(height // 10, height // 4)), (200, 225, 240), -1, cv2.LINE_AA)
        img = cv2.addWeighted(overlay, 0.3, img, 0.7, 0)
    return img


def _draw_flat_figure(frame: np.ndarray, p: dict, unit: float, base_x: float, base_y: float, outfit: dict) -> None:
    """A flat cartoon figure: round head with a smile, boxy body, tinted limbs, and a cap."""
    j = _joints(p, base_x, base_y, unit)
    pt = lambda k: tuple(int(round(c)) for c in j[k])
    body = outfit["body"]
    limb = tuple(int(c * 0.55 + 255 * 0.45) for c in body)
    leg = tuple(int(c * 0.75) for c in body)
    limb_th = max(4, int(unit * 0.06))
    for a, b in [("hipR", "knR"), ("knR", "anR"), ("hipL", "knL"), ("knL", "anL")]:
        cv2.line(frame, pt(a), pt(b), leg, max(4, int(unit * 0.07)), cv2.LINE_AA)
    for k in ("anR", "anL"):
        cv2.circle(frame, pt(k), max(3, int(unit * 0.045)), (35, 35, 40), -1, cv2.LINE_AA)
    torso = np.array([pt("sL"), pt("sR"), pt("hipR"), pt("hipL")], np.int32)
    cv2.fillPoly(frame, [torso], body, cv2.LINE_AA)
    for a, b in [("sR", "elR"), ("elR", "wrR"), ("sL", "elL"), ("elL", "wrL")]:
        cv2.line(frame, pt(a), pt(b), limb, limb_th, cv2.LINE_AA)
    for k in ("wrR", "wrL"):
        cv2.circle(frame, pt(k), max(3, int(unit * 0.045)), limb, -1, cv2.LINE_AA)
    hc = pt("head")
    r = int(HEAD_R * unit * 1.5)
    cv2.circle(frame, hc, r, body, -1, cv2.LINE_AA)
    cap_y = hc[1] - r // 3
    cv2.ellipse(frame, (hc[0], cap_y), (r + 1, r + 1), 0, 180, 360, outfit["cap"], -1, cv2.LINE_AA)
    cv2.line(frame, (hc[0] - r, cap_y), (hc[0] + r + r // 2, cap_y + max(1, r // 8)), outfit["cap"], max(2, r // 4), cv2.LINE_AA)
    eye = max(2, r // 9)
    for ex in (-r * 0.35, r * 0.35):
        cv2.circle(frame, (int(hc[0] + ex), int(hc[1] + r * 0.05)), eye, (35, 35, 40), -1, cv2.LINE_AA)
    cv2.ellipse(frame, (hc[0], int(hc[1] + r * 0.3)), (int(r * 0.45), int(r * 0.3)), 0, 20, 160,
                (250, 250, 250), max(2, r // 12), cv2.LINE_AA)


def _add_stage(bg: np.ndarray) -> np.ndarray:
    h, w = bg.shape[:2]
    top = int(h * 0.78)
    overlay = bg.copy()
    cv2.rectangle(overlay, (0, top), (w, h), (45, 35, 50), -1)
    out = cv2.addWeighted(overlay, 0.9, bg, 0.1, 0)
    cv2.line(out, (0, top), (w, top), (120, 100, 140), 2, cv2.LINE_AA)
    return out


def _title_card(frame: np.ndarray, title: str, lyric: str) -> None:
    h, w = frame.shape[:2]
    x0, y0 = int(w * 0.04), int(h * 0.05)
    x1, y1 = int(w * 0.62), y0 + int(h * 0.2)
    roi = frame[y0:y1, x0:x1]
    frame[y0:y1, x0:x1] = cv2.addWeighted(roi, 0.35, np.full_like(roi, (30, 22, 28)), 0.65, 0)
    scale = h / 720
    cv2.putText(frame, _ascii(title).upper()[:40] or "LYRIC ACTING", (x0 + int(w * 0.02), y0 + int(h * 0.07)),
                cv2.FONT_HERSHEY_SIMPLEX, 0.6 * scale, (255, 255, 255), 2, cv2.LINE_AA)
    if lyric:
        cv2.putText(frame, lyric[:60], (x0 + int(w * 0.02), y0 + int(h * 0.15)),
                    cv2.FONT_HERSHEY_SIMPLEX, 0.55 * scale, (215, 205, 235), 1, cv2.LINE_AA)


def _labels(frame: np.ndarray, xs: list[float], base_y: float, unit: float) -> None:
    h = frame.shape[0]
    scale = h / 720
    for k, x in enumerate(xs):
        name = NAMES[k % len(NAMES)]
        (tw, _), _ = cv2.getTextSize(name, cv2.FONT_HERSHEY_SIMPLEX, 0.55 * scale, 1)
        y = int(base_y + LEG_L * unit + h * 0.075)
        cv2.putText(frame, name, (int(x - tw / 2), y), cv2.FONT_HERSHEY_SIMPLEX, 0.55 * scale, (235, 235, 240), 1, cv2.LINE_AA)


def _progress(frame: np.ndarray, frac: float) -> None:
    h, w = frame.shape[:2]
    y = h - 6
    cv2.line(frame, (0, y), (w, y), (70, 60, 80), 4)
    cv2.line(frame, (0, y), (int(w * min(1.0, max(0.0, frac))), y), (255, 255, 255), 4)


def _smooth(current: dict, target: dict, dt: float) -> dict:
    k = 1 - math.exp(-dt * 9.0)
    return {key: current[key] + (target[key] - current[key]) * k for key in target}


def render_song_acting(song: Path, out: Path, width: int, height: int, seconds: float,
                       segments: list[dict] | None = None, genre: str = "auto", figures: int = 1,
                       look: str = "flat", title: str = "") -> Path:
    """Render stick figures acting the lyrics over the song, on a genre background, and mux the song in."""
    ffmpeg = shutil.which("ffmpeg")
    if not ffmpeg:
        raise RuntimeError("FFmpeg is required for lyric acting.")
    seconds = max(2.0, float(seconds))
    figures = max(1, min(3, int(figures)))
    genre = genre if genre in GENRES and genre != "auto" else "chill"
    if segments is None:
        segments = transcribe(song)
    energy = audio_energy(song, seconds)
    timeline = build_timeline(segments, seconds)
    actions = [s for s in timeline if s["kind"] == "action"]
    moods = [s for s in timeline if s["kind"] == "mood"]
    texts = [(s["start"], s["end"], _ascii(s["text"])) for s in segments]

    unit = height * {1: 0.72, 2: 0.6, 3: 0.52}[figures]
    base_y = height * 0.92 - (LEG_U + LEG_L) * unit
    xs = [width * (i + 1) / (figures + 1) for i in range(figures)]
    look = look if look in LOOKS else "flat"
    background = make_background(genre, width, height)
    if look == "flat":
        background = _add_stage(background)
    out = Path(out)
    silent = out.with_name(f"{out.stem}_silent.mp4")
    cmd = [ffmpeg, "-y", "-v", "error", "-f", "rawvideo", "-pix_fmt", "bgr24", "-s", f"{width}x{height}",
           "-r", str(FPS), "-i", "-", "-an", "-c:v", "libx264", "-preset", "veryfast", "-crf", "20",
           "-pix_fmt", "yuv420p", str(silent)]
    proc = subprocess.Popen(cmd, stdin=subprocess.PIPE)
    rc = 1
    try:
        currents = [dict(BASE) for _ in range(figures)]
        for i in range(len(energy)):
            t = i / FPS
            e = float(energy[i])
            lead = next((s for s in actions if s["start"] <= t < s["end"]), None)
            mood = next((s for s in moods if s["start"] <= t < s["end"]), None)
            frame = background.copy()
            for k in range(figures):
                if k == 0 and lead is not None:
                    target = _pose(lead["name"], t - lead["start"], lead["end"] - lead["start"], e, lead["seed"])
                elif mood is not None:
                    # Other figures react with a gesture while the lead acts, and follow the line's mood otherwise.
                    name = "gesture" if (lead is not None and k > 0) else mood["name"]
                    target = _pose(name, t - mood["start"], mood["end"] - mood["start"], e, mood["seed"] + 3 * k)
                else:
                    target = _pose("sway", t, 1.0, e, k)
                currents[k] = _smooth(currents[k], target, 1.0 / FPS)
                if look == "flat":
                    _draw_flat_figure(frame, currents[k], unit, xs[k], base_y, FLAT_OUTFITS[k % len(FLAT_OUTFITS)])
                else:
                    _draw_figure(frame, currents[k], unit, xs[k], base_y, OUTFITS[k % len(OUTFITS)])
            lyric = next((txt for st, en, txt in texts if st <= t < en), "")
            if look == "flat":
                _labels(frame, xs, base_y, unit)
                _title_card(frame, title, lyric)
                _progress(frame, t / seconds)
            else:
                _caption(frame, lyric)
            proc.stdin.write(frame.tobytes())
    finally:
        proc.stdin.close()
        rc = proc.wait()
    if rc != 0:
        raise RuntimeError("Lyric acting render failed.")
    add_song(silent, song, out)
    silent.unlink(missing_ok=True)
    return out
