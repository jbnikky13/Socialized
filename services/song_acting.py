"""Lyric acting: stick figures act out a song's lyrics.

Words that match an action (run, cry, wave, ...) trigger that action for a moment.
Other lines get a mood pose from the song's energy, and the pose changes from line to
line, so the figures are not dancing all the time. Up to three figures appear; the
first acts on the lyrics and the others react. The background follows the genre.
Transcription uses faster-whisper.
"""
from __future__ import annotations

import bisect
import math
import re
import shutil
import subprocess
from pathlib import Path

import cv2
import numpy as np

from services.character_dance import FPS, add_song, audio_energy

SCENE_FADE = 0.8  # seconds to crossfade between story scenes
GENRES = ("auto", "hiphop", "afrobeats", "rnb", "rock", "gospel", "chill", "moody")
# With no figures, lyric lines with no story word take these backgrounds in turn, so each line changes the scene.
BACKDROPS = ("sea", "night", "moody", "rain", "ghost", "room", "afrobeats")  # no bright scenes: the caption must read
# Story scenes: a lyric line that names one of these words gets that scene (in this priority order).
STORY_WORDS = {
    "ghost": ("ghost", "ghosts", "haunt", "haunts", "haunted", "haunting", "spirit", "shadow", "shadows", "memory", "memories"),
    "room": ("room", "bedroom", "bed", "pillow", "walls", "door", "window", "home", "house", "couch", "sheets"),
    "rain": ("rain", "raining", "tears", "cry", "crying", "drown", "drowning", "storm", "hurt", "hurting", "broken"),
    "night": ("night", "nights", "moon", "midnight", "dark", "alone", "stars", "sleep", "late"),
}
STORY_KINDS = tuple(STORY_WORDS)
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


def _decode_16k(song: Path) -> np.ndarray:
    """Decode the song to 16 kHz mono float32 with ffmpeg.

    faster-whisper's own decoder calls PyAV's open() with options that some PyAV
    versions reject ("unexpected keyword argument 'metadata_errors'"), so we decode
    here and hand the samples to the model directly.
    """
    proc = subprocess.run(
        ["ffmpeg", "-v", "error", "-i", str(song), "-vn", "-ac", "1", "-ar", "16000",
         "-f", "f32le", "-"],
        stdout=subprocess.PIPE, stderr=subprocess.PIPE, check=False,
    )
    if proc.returncode != 0 or not proc.stdout:
        raise RuntimeError(f"ffmpeg could not decode the song: {proc.stderr.decode(errors='replace')[-300:]}")
    return np.frombuffer(proc.stdout, dtype=np.float32).copy()


def transcribe(song: Path) -> list[dict]:
    """Return [{'start','end','text','words':[{'start','end','word'}]}] from the song's vocals."""
    from faster_whisper import WhisperModel

    model = WhisperModel("base", device="cpu", compute_type="int8")
    audio = _decode_16k(song)
    segments, _ = model.transcribe(audio, word_timestamps=True, vad_filter=True)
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


def caption_at(segments: list[dict], t: float) -> str:
    """The lyric text on screen at time t.

    Words appear as they are sung and the line clears shortly after its last word, so a long
    transcription segment does not stay on screen for its whole length.
    """
    for seg in segments:
        start, end = float(seg["start"]), float(seg["end"])
        words = [w for w in (seg.get("words") or []) if _ascii(str(w.get("word", "")))]
        if words:
            if t < float(words[0]["start"]) - 0.3:
                continue
            spoken = [w for w in words if float(w["start"]) <= t]
            if not spoken or t > float(spoken[-1]["end"]) + 1.5:
                continue
            text = " ".join(_ascii(str(w["word"])) for w in spoken[-10:])
            return text.strip()
        if start <= t <= min(end, start + 1.5 + 0.35 * len(seg.get("text", "").split())):
            return _ascii(seg.get("text", ""))
    return ""


class _BgReader:
    """Streams one real background (a video clip or a still picture with a slow pan) as frames."""

    def __init__(self, ffmpeg: str, path: str, kind: str, width: int, height: int, seconds: float):
        self.width, self.height = width, height
        self.size = width * height * 3
        seconds = max(1.0, float(seconds))
        if kind == "image":
            vf = (f"scale={int(width * 1.15)}:{int(height * 1.15)}:force_original_aspect_ratio=increase,"
                  f"crop={width}:{height}:x='(in_w-{width})*t/{seconds:.3f}':y='(in_h-{height})/2',fps={FPS}")
            cmd = [ffmpeg, "-v", "error", "-loop", "1", "-i", path, "-t", f"{seconds:.3f}"]
        else:
            vf = f"scale={width}:{height}:force_original_aspect_ratio=increase,crop={width}:{height},fps={FPS}"
            cmd = [ffmpeg, "-v", "error", "-stream_loop", "-1", "-i", path, "-t", f"{seconds:.3f}"]
        cmd += ["-vf", vf, "-f", "rawvideo", "-pix_fmt", "bgr24", "-"]
        self.proc = subprocess.Popen(cmd, stdout=subprocess.PIPE, stderr=subprocess.DEVNULL)
        self.last: np.ndarray | None = None

    def next(self, fallback: np.ndarray) -> np.ndarray:
        chunks, got = [], 0
        while got < self.size:
            part = self.proc.stdout.read(self.size - got)
            if not part:
                break
            chunks.append(part)
            got += len(part)
        if got == self.size:
            self.last = np.frombuffer(b"".join(chunks), np.uint8).reshape(self.height, self.width, 3).copy()
        if self.last is None:
            return fallback.copy()
        return self.last.copy()

    def close(self) -> None:
        if self.proc.poll() is None:
            self.proc.kill()
        if self.proc.stdout:
            self.proc.stdout.close()
        self.proc.wait()


def _caption(frame: np.ndarray, text: str) -> None:
    if not text:
        return
    scale = max(0.6, frame.shape[0] / 600)
    (tw, _), _ = cv2.getTextSize(text, cv2.FONT_HERSHEY_SIMPLEX, scale, 2)
    x = max(10, (frame.shape[1] - tw) // 2)
    y = int(frame.shape[0] * 0.1)
    # A translucent dark band behind the text keeps it readable on any picture.
    pad = int(12 * scale)
    band = frame.copy()
    cv2.rectangle(band, (x - pad, y - int(40 * scale) - pad // 2), (x + tw + pad, y + pad), (15, 15, 15), -1)
    cv2.addWeighted(band, 0.55, frame, 0.45, 0, dst=frame)
    cv2.putText(frame, text, (x, y), cv2.FONT_HERSHEY_SIMPLEX, scale, (20, 20, 20), 6, cv2.LINE_AA)
    cv2.putText(frame, text, (x, y), cv2.FONT_HERSHEY_SIMPLEX, scale, (250, 250, 250), 2, cv2.LINE_AA)


def _gradient(h: int, w: int, top, bottom) -> np.ndarray:
    t = np.linspace(0.0, 1.0, h, dtype=np.float32)[:, None, None]
    top_a = np.array(top, dtype=np.float32)[None, None, :]
    bottom_a = np.array(bottom, dtype=np.float32)[None, None, :]
    col = top_a * (1 - t) + bottom_a * t  # (h, 1, 3)
    return np.repeat(col, w, axis=1).astype(np.uint8)


PALETTES = {  # top and bottom colours (BGR) for each genre and story scene
    "moody": ((100, 80, 80), (130, 112, 112)),
    "sea": ((150, 120, 90), (120, 92, 60)),
    "room": ((95, 80, 100), (120, 108, 125)),
    "ghost": ((62, 40, 66), (100, 66, 90)),
    "rain": ((100, 92, 84), (128, 118, 108)),
    "night": ((110, 62, 32), (150, 98, 58)),
    "hiphop": ((50, 22, 18), (95, 30, 60)),
    "afrobeats": ((60, 110, 230), (120, 60, 200)),
    "rnb": ((40, 10, 25), (95, 30, 70)),
    "rock": ((14, 10, 10), (48, 36, 40)),
    "gospel": ((250, 250, 255), (130, 205, 250)),
    "chill": ((245, 232, 225), (225, 240, 245)),
}


def _jitter(color, rng, amount: int = 18):
    return tuple(int(min(255, max(0, c + rng.integers(-amount, amount + 1)))) for c in color)


def _scene_items(genre: str, width: int, height: int, rng) -> list[dict]:
    """Things that move over the still background: rain, clouds, bokeh, light beams, dust, and so on."""
    items: list[dict] = []
    n = {"sea": 0, "hiphop": 70, "afrobeats": 40, "rnb": 16, "rock": 12, "gospel": 70, "chill": 14,
         "moody": 12, "room": 20, "ghost": 10, "rain": 90, "night": 60}[genre]
    for _ in range(n):
        items.append({
            "x": float(rng.uniform(0, width)), "y": float(rng.uniform(0, height)),
            "r": float(rng.uniform(height * 0.01, height * 0.06)),
            "vx": float(rng.uniform(-30, 30)), "vy": float(rng.uniform(-40, 40)),
            "phase": float(rng.uniform(0, 2 * math.pi)),
            "color": _jitter((255, 255, 255), rng, 40),
        })
    if genre == "hiphop":
        for it in items:
            it.update(r=float(rng.uniform(height * 0.02, height * 0.05)), vy=float(rng.uniform(420, 600)), vx=0.0)
    elif genre == "afrobeats":
        for it in items:
            it.update(vx=float(rng.uniform(14, 40)), vy=0.0, r=float(rng.uniform(height * 0.05, height * 0.12)))
    elif genre == "gospel":
        for it in items:
            it.update(vx=float(rng.uniform(-6, 6)), vy=float(rng.uniform(-22, -8)), r=float(rng.uniform(2, height * 0.006)))
    elif genre == "rain":
        for it in items:
            it.update(r=float(rng.uniform(height * 0.02, height * 0.04)), vy=float(rng.uniform(700, 900)), vx=-70.0)
    elif genre == "ghost":
        for it in items:
            it.update(r=float(rng.uniform(height * 0.03, height * 0.06)), vx=float(rng.uniform(8, 18)),
                      vy=float(rng.uniform(-4, 4)))
    elif genre == "night":
        for it in items:
            it.update(r=float(rng.uniform(1.5, 3.5)), vx=0.0, vy=0.0)
    elif genre == "room":
        for it in items:
            it.update(r=float(rng.uniform(2, 5)), vx=float(rng.uniform(-6, 6)), vy=float(rng.uniform(-10, -3)))
    elif genre == "moody":
        for it in items:
            it.update(r=float(rng.uniform(height * 0.1, height * 0.2)), vx=float(rng.uniform(6, 14)), vy=0.0)
    return items


def _windows(base: np.ndarray, rng, height: int) -> None:
    """Lit windows on the city skyline for the hip-hop scene."""
    h, w = base.shape[:2]
    for _ in range(26):
        bw = int(rng.integers(w // 30, w // 12))
        bh = int(rng.integers(h // 8, h // 2))
        x = int(rng.integers(0, w))
        cv2.rectangle(base, (x, h - bh), (x + bw, h), (30, 14, 22), -1)
        for wy in range(h - bh + 10, h - 10, 22):
            for wx in range(x + 6, x + bw - 6, 16):
                if rng.random() < 0.35:
                    cv2.rectangle(base, (wx, wy), (wx + 6, wy + 9), (90, 210, 255), -1)


def make_background(genre: str, width: int, height: int, title: str = "") -> dict:
    """A still base for the genre, with per-song colour variation (seeded by the title), plus moving items."""
    seed = sum(ord(c) * (i + 1) for i, c in enumerate(title or "x")) % 100000
    rng = np.random.default_rng(seed)
    top, bottom = PALETTES.get(genre, PALETTES["chill"])
    base = _gradient(height, width, _jitter(top, rng), _jitter(bottom, rng))
    if genre == "hiphop":
        _windows(base, rng, height)
        cv2.line(base, (0, int(height * 0.78)), (width, int(height * 0.78)), (255, 0, 200), 3, cv2.LINE_AA)
    elif genre == "afrobeats":
        sun = (int(width * 0.7), int(height * 0.5))
        for rad, alpha in ((int(height * 0.26), 0.18), (int(height * 0.19), 0.3), (int(height * 0.14), 1.0)):
            layer = base.copy()
            cv2.circle(layer, sun, rad, (80, 190, 255), -1, cv2.LINE_AA)
            base = cv2.addWeighted(layer, alpha, base, 1 - alpha, 0)
        dune = np.array([[0, height], [0, int(height * 0.82)], [width // 3, int(height * 0.76)],
                         [width * 2 // 3, int(height * 0.84)], [width, int(height * 0.78)], [width, height]], np.int32)
        cv2.fillPoly(base, [dune], (40, 60, 120), cv2.LINE_AA)
    elif genre == "rock":
        cv2.fillPoly(base, [np.array([[0, height], [0, int(height * 0.9)], [width, int(height * 0.9)], [width, height]], np.int32)],
                     (20, 16, 18), cv2.LINE_AA)
    elif genre == "gospel":
        cv2.circle(base, (width // 2, int(height * 0.08)), int(height * 0.16), (200, 250, 255), -1, cv2.LINE_AA)
    elif genre == "sea":
        # Sky, horizon, a low sun, and water.
        horizon = int(height * 0.55)
        cv2.rectangle(base, (0, horizon), (width, height), PALETTES["sea"][1], -1)
        sun = base.copy()
        cv2.circle(sun, (int(width * 0.7), horizon - int(height * 0.04)), int(height * 0.12), (110, 190, 250), -1, cv2.LINE_AA)
        base = cv2.addWeighted(sun, 0.5, base, 0.5, 0)
    elif genre == "room":
        # A window with moonlight coming in, and a floor.
        wx0, wy0, wx1, wy1 = int(width * 0.12), int(height * 0.12), int(width * 0.46), int(height * 0.5)
        cv2.rectangle(base, (wx0, wy0), (wx1, wy1), (200, 215, 230), -1)
        cv2.line(base, ((wx0 + wx1) // 2, wy0), ((wx0 + wx1) // 2, wy1), (80, 70, 90), 6, cv2.LINE_AA)
        cv2.line(base, (wx0, (wy0 + wy1) // 2), (wx1, (wy0 + wy1) // 2), (80, 70, 90), 6, cv2.LINE_AA)
        cv2.rectangle(base, (0, int(height * 0.8)), (width, height), (70, 62, 78), -1)
    elif genre == "ghost":
        glow = base.copy()
        cv2.circle(glow, (width // 2, int(height * 0.3)), int(height * 0.22), (170, 150, 190), -1, cv2.LINE_AA)
        base = cv2.addWeighted(glow, 0.2, base, 0.8, 0)
    elif genre == "rain":
        cv2.rectangle(base, (0, int(height * 0.9)), (width, height), (72, 64, 58), -1)
    elif genre == "night":
        glow = base.copy()
        cv2.circle(glow, (int(width * 0.8), int(height * 0.18)), int(height * 0.16), (120, 150, 180), -1, cv2.LINE_AA)
        base = cv2.addWeighted(glow, 0.35, base, 0.65, 0)
        cv2.circle(base, (int(width * 0.8), int(height * 0.18)), int(height * 0.07), (225, 238, 248), -1, cv2.LINE_AA)
    return {"base": base, "items": _scene_items(genre, width, height, rng), "genre": genre, "seed": seed}


def animated_frame(scene: dict, t: float, width: int, height: int) -> np.ndarray:
    """One frame of the background at time t: the still base with the moving items drawn on top."""
    frame = scene["base"].copy()
    genre = scene["genre"]
    layer = frame.copy()
    for it in scene["items"]:
        x = (it["x"] + it["vx"] * t) % width
        y = (it["y"] + it["vy"] * t) % height
        if genre == "hiphop":
            cv2.line(layer, (int(x), int(y)), (int(x), int(y + it["r"] * 2.5)), (230, 230, 255), 2, cv2.LINE_AA)
        elif genre == "afrobeats":
            cv2.ellipse(layer, (int(x), int(y)), (int(it["r"] * 1.8), int(it["r"] * 0.7)), 0, 0, 360, (255, 245, 255), -1, cv2.LINE_AA)
        elif genre == "gospel":
            twinkle = 0.5 + 0.5 * math.sin(t * 2 + it["phase"])
            cv2.circle(layer, (int(x), int(y)), max(1, int(it["r"] * (0.6 + twinkle))), (230, 250, 255), -1, cv2.LINE_AA)
        elif genre == "rock":
            # Slow drifting haze.
            cv2.circle(layer, (int(x), int(y)), int(it["r"] * 2), (95, 90, 105), -1, cv2.LINE_AA)
        elif genre == "rain":
            cv2.line(layer, (int(x), int(y)), (int(x) - 10, int(y + it["r"] * 3)), (230, 222, 214), 2, cv2.LINE_AA)
        elif genre == "ghost":
            cv2.ellipse(layer, (int(x), int(y)), (int(it["r"] * 1.4), int(it["r"] * 0.9)), 0, 0, 360, (190, 176, 214), -1, cv2.LINE_AA)
        elif genre == "night":
            twinkle = 0.5 + 0.5 * math.sin(t * 1.5 + it["phase"])
            cv2.circle(layer, (int(x), int(y)), max(1, int(it["r"] * (0.5 + twinkle))), (235, 240, 255), -1, cv2.LINE_AA)
        elif genre == "room":
            cv2.circle(layer, (int(x), int(y)), max(1, int(it["r"])), (235, 240, 255), -1, cv2.LINE_AA)
        elif genre == "moody":
            cv2.circle(layer, (int(x), int(y)), int(it["r"]), (150, 128, 140), -1, cv2.LINE_AA)
        else:
            cv2.circle(layer, (int(x), int(y)), int(it["r"]), it["color"], -1, cv2.LINE_AA)
    if genre == "rock":
        for k, x0 in enumerate((width * 0.12, width * 0.88)):
            sway = math.sin(t * 0.8 + k * 2.0) * width * 0.12
            tri = np.array([[width // 2, 0], [int(x0 + sway), height], [int(x0 + sway + width * 0.08), height]], np.int32)
            cv2.fillPoly(layer, [tri], (150, 150, 190), cv2.LINE_AA)
    if genre == "sea":
        # Wave lines rolling across the water, each one moving at its own pace.
        horizon = int(height * 0.55)
        for k in range(16):
            y = horizon + int((height - horizon) * (k + 0.5) / 16)
            amp = 4 + k * 1.2
            pts = [(x, int(y + amp * math.sin(x / (width * 0.08) + t * (1.2 + 0.08 * k)))) for x in range(0, width + 40, 40)]
            cv2.polylines(layer, [np.array(pts, np.int32)], False, (200, 190, 170), 2, cv2.LINE_AA)
    if genre == "gospel":
        for k in range(14):
            ang = math.radians(-80 + k * 11 + t * 4)
            x2 = int(width / 2 + math.cos(ang) * width)
            y2 = int(height * 0.08 + abs(math.sin(ang)) * height * 1.3)
            cv2.line(layer, (width // 2, int(height * 0.08)), (x2, y2), (210, 250, 255), 22, cv2.LINE_AA)
    if genre == "hiphop":
        pulse = 0.5 + 0.5 * math.sin(t * 3)
        cv2.line(layer, (0, int(height * 0.3)), (width, int(height * 0.36)), (255, 255, int(120 + 135 * pulse)), 3, cv2.LINE_AA)
    alpha = 0.35 if genre in ("rnb", "rock", "chill", "afrobeats", "moody", "room", "ghost", "rain", "night", "sea") else 0.45
    return cv2.addWeighted(layer, alpha, frame, 1 - alpha, 0)


def story_for(text: str) -> str | None:
    """The story scene a lyric line calls for, or None if it names none of the story words."""
    words = set(_words(text))
    for kind in STORY_KINDS:
        if words & set(STORY_WORDS[kind]):
            return kind
    return None


def story_timeline(segments: list[dict], default: str, title: str = "", cycle: bool = False) -> list[dict]:
    """[{'start','end','key'}] per lyric line: its story scene, else the genre's scene.

    With cycle=True (no figures), lines without a story word take the next backdrop in turn.
    """
    fallback = story_for(title) or default
    spans = []
    for i, seg in enumerate(segments):
        key = story_for(seg["text"])
        if key is None:
            key = BACKDROPS[i % len(BACKDROPS)] if cycle else fallback
        spans.append({"start": float(seg["start"]), "end": float(seg["end"]), "key": key})
    return spans


def scene_key_at(spans: list[dict], t: float, default: str) -> str:
    """The scene for time t: the line being sung, or the most recent line for a short gap, else the default."""
    current = None
    for sp in spans:
        if sp["start"] <= t:
            current = sp
        else:
            break
    if current is None or t - current["end"] > 3.0:
        return default
    return current["key"]


def _smooth(current: dict, target: dict, dt: float) -> dict:
    k = 1 - math.exp(-dt * 9.0)
    return {key: current[key] + (target[key] - current[key]) * k for key in target}


def render_song_acting(song: Path, out: Path, width: int, height: int, seconds: float,
                       segments: list[dict] | None = None, genre: str = "auto", figures: int = 1,
                       title: str = "", backgrounds: list[dict] | None = None) -> Path:
    """Render stick figures acting the lyrics over the song, on a genre background, and mux the song in."""
    ffmpeg = shutil.which("ffmpeg")
    if not ffmpeg:
        raise RuntimeError("FFmpeg is required for lyric acting.")
    seconds = max(2.0, float(seconds))
    figures = max(0, min(3, int(figures)))
    genre = genre if genre in GENRES and genre != "auto" else "chill"
    if segments is None:
        segments = transcribe(song)
    energy = audio_energy(song, seconds)
    timeline = build_timeline(segments, seconds)
    actions = [s for s in timeline if s["kind"] == "action"]
    moods = [s for s in timeline if s["kind"] == "mood"]
    segments = sorted(segments, key=lambda s: float(s["start"]))
    seg_starts = [float(s["start"]) for s in segments]
    backgrounds = [b for b in (backgrounds or []) if b.get("path")]

    unit = height * {0: 0.72, 1: 0.72, 2: 0.6, 3: 0.52}[figures]
    base_y = height * 0.92 - (LEG_U + LEG_L) * unit
    xs = [width * (i + 1) / (figures + 1) for i in range(figures)]
    scenes: dict[str, dict] = {}

    def scene_for(key: str) -> dict:
        if key not in scenes:
            scenes[key] = make_background(key, width, height, title)
        return scenes[key]

    spans = story_timeline(segments, genre, title, cycle=figures == 0)
    out = Path(out)
    silent = out.with_name(f"{out.stem}_silent.mp4")
    cmd = [ffmpeg, "-y", "-v", "error", "-f", "rawvideo", "-pix_fmt", "bgr24", "-s", f"{width}x{height}",
           "-r", str(FPS), "-i", "-", "-an", "-c:v", "libx264", "-preset", "veryfast", "-crf", "20",
           "-pix_fmt", "yuv420p", str(silent)]
    proc = subprocess.Popen(cmd, stdin=subprocess.PIPE)
    rc = 1
    try:
        currents = [dict(BASE) for _ in range(figures)]
        active, since, previous = genre, 0.0, None
        bg_index, reader = -1, None
        try:
            for i in range(len(energy)):
                t = i / FPS
                e = float(energy[i])
                lead = next((s for s in actions if s["start"] <= t < s["end"]), None)
                mood = next((s for s in moods if s["start"] <= t < s["end"]), None)
                if backgrounds:
                    # Each lyric line shows the next uploaded picture or clip, as real motion.
                    idx = bisect.bisect_right(seg_starts, t) - 1
                    if idx >= 0 and idx != bg_index:
                        if reader is not None:
                            reader.close()
                        bg = backgrounds[idx % len(backgrounds)]
                        nxt = seg_starts[idx + 1] if idx + 1 < len(seg_starts) else seconds
                        reader = _BgReader(ffmpeg, str(bg["path"]), str(bg.get("kind") or "video"),
                                           width, height, min(20.0, max(2.0, nxt - seg_starts[idx])))
                        bg_index = idx
                    fallback = animated_frame(scene_for(genre), t, width, height)
                    frame = reader.next(fallback) if reader is not None and idx >= 0 else fallback
                else:
                    key = scene_key_at(spans, t, genre)
                    if key != active:
                        previous, active, since = active, key, t
                    frame = animated_frame(scene_for(key), t, width, height)
                    if previous is not None and t - since < SCENE_FADE:
                        # Crossfade from the previous scene when the story changes.
                        k = (t - since) / SCENE_FADE
                        frame = cv2.addWeighted(animated_frame(scene_for(previous), t, width, height), 1 - k, frame, k, 0)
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
                    _draw_figure(frame, currents[k], unit, xs[k], base_y, OUTFITS[k % len(OUTFITS)])
                _caption(frame, caption_at(segments, t))
                proc.stdin.write(frame.tobytes())
        finally:
            if reader is not None:
                reader.close()
            proc.stdin.close()
            rc = proc.wait()
        if rc != 0:
            raise RuntimeError("Lyric acting render failed.")
        add_song(silent, song, out)
        silent.unlink(missing_ok=True)
        return out
    finally:
        pass
