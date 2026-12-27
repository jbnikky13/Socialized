"""Stick-figure renderer for remix clips.

Each frame is run through MediaPipe Pose (the pose model ships inside the pinned
mediapipe==0.10.18 wheel). The detected body is redrawn as a stick figure with a
round head on a plain white background. Frames with no person are left blank.
Joint positions are smoothed across frames to reduce jitter.

Limitation: one person per clip. Where several people are in view, MediaPipe picks
the most prominent one.
"""
from __future__ import annotations

import cv2
import numpy as np
from pathlib import Path

# MediaPipe pose landmark indices
NOSE = 0
L_SHOULDER, R_SHOULDER = 11, 12
L_ELBOW, R_ELBOW = 13, 14
L_WRIST, R_WRIST = 15, 16
L_HIP, R_HIP = 23, 24
L_KNEE, R_KNEE = 25, 26
L_ANKLE, R_ANKLE = 27, 28
BONES = [
    (L_SHOULDER, R_SHOULDER), (L_SHOULDER, L_ELBOW), (L_ELBOW, L_WRIST),
    (R_SHOULDER, R_ELBOW), (R_ELBOW, R_WRIST), (L_HIP, R_HIP),
    (L_SHOULDER, L_HIP), (R_SHOULDER, R_HIP),
    (L_HIP, L_KNEE), (L_KNEE, L_ANKLE), (R_HIP, R_KNEE), (R_KNEE, R_ANKLE),
]
MIN_VISIBILITY = 0.5


class StickFigureRenderer:
    def __init__(self, width: int, height: int, smoothing: float = 0.5):
        try:
            import mediapipe as mp  # imported lazily so cartoon-only renders never need it
        except ImportError as exc:
            raise RuntimeError("MediaPipe is required for stick figures (pip install mediapipe==0.10.18).") from exc
        self.width, self.height = width, height
        self.smoothing = smoothing
        self.pose = mp.solutions.pose.Pose(
            static_image_mode=False, model_complexity=1,
            min_detection_confidence=0.5, min_tracking_confidence=0.5,
        )
        self.points = None  # smoothed landmark pixel coordinates, shape (33, 2)
        self.visible = None
        self.thickness = max(2, height // 180)

    def close(self) -> None:
        self.pose.close()

    def _update(self, result) -> bool:
        if not result.pose_landmarks:
            return False
        lm = result.pose_landmarks.landmark
        xy = np.array([[p.x * self.width, p.y * self.height] for p in lm], dtype=np.float32)
        vis = np.array([p.visibility for p in lm], dtype=np.float32)
        if self.points is None:
            self.points = xy
        else:
            self.points = self.smoothing * self.points + (1 - self.smoothing) * xy
        self.visible = vis
        return True

    def draw(self, frame_rgb: np.ndarray) -> np.ndarray:
        """Return an RGB stick-figure frame of the same size as frame_rgb."""
        result = self.pose.process(frame_rgb)
        canvas = np.full((self.height, self.width, 3), 255, dtype=np.uint8)
        if not self._update(result) or self.points is None:
            return canvas
        ink = (20, 20, 20)
        pts = self.points
        vis = self.visible
        for a, b in BONES:
            if vis[a] >= MIN_VISIBILITY and vis[b] >= MIN_VISIBILITY:
                cv2.line(canvas, tuple(int(v) for v in pts[a]), tuple(int(v) for v in pts[b]), ink, self.thickness * 2, cv2.LINE_AA)
        # Head: a circle above the shoulders, sized from shoulder width.
        if vis[L_SHOULDER] >= MIN_VISIBILITY and vis[R_SHOULDER] >= MIN_VISIBILITY and vis[NOSE] >= MIN_VISIBILITY:
            shoulder_w = float(np.linalg.norm(pts[L_SHOULDER] - pts[R_SHOULDER]))
            radius = max(6, int(shoulder_w * 0.35))
            head = pts[NOSE]
            mid = (pts[L_SHOULDER] + pts[R_SHOULDER]) / 2.0
            # Neck: from the shoulder midpoint up to the bottom edge of the head circle.
            direction = head - mid
            length = float(np.linalg.norm(direction))
            if length > 1e-3:
                neck_top = head + (mid - head) / max(length, 1e-3) * radius
                cv2.line(canvas, tuple(int(v) for v in mid), tuple(int(v) for v in neck_top), ink, self.thickness * 2, cv2.LINE_AA)
            cv2.circle(canvas, (int(head[0]), int(head[1])), radius, ink, self.thickness, cv2.LINE_AA)
        return canvas


def footage_has_person(clips: list[dict], samples_per_clip: int = 3) -> bool:
    """True if MediaPipe finds a person in any sampled frame of the clips (source, start, end)."""
    import subprocess
    import tempfile
    import mediapipe as mp
    pose = mp.solutions.pose.Pose(static_image_mode=True, min_detection_confidence=0.5)
    try:
        with tempfile.TemporaryDirectory(prefix="person-") as td:
            for i, clip in enumerate(clips):
                start, end = float(clip["start"]), float(clip["end"])
                span = max(0.1, end - start)
                for k in range(samples_per_clip):
                    t = start + span * (k + 1) / (samples_per_clip + 1)
                    frame = Path(td) / f"clip{i}_{k}.jpg"
                    subprocess.run(["ffmpeg", "-v", "error", "-y", "-ss", f"{t:.3f}", "-i", str(clip["source"]),
                                    "-frames:v", "1", str(frame)], check=False)
                    img = cv2.imread(str(frame)) if frame.exists() else None
                    if img is None:
                        continue
                    result = pose.process(cv2.cvtColor(img, cv2.COLOR_BGR2RGB))
                    if result.pose_landmarks:
                        return True
        return False
    finally:
        pose.close()

