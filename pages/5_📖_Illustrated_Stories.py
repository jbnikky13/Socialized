from __future__ import annotations

import os
import uuid

import streamlit as st
from supabase import create_client

from services.captions import evenly_timed

MAX_SCENES = 8
MAX_IMAGE_MB = 20
MOTIONS = {"Slow push-in": "push", "Pan left": "pan_left", "Pan right": "pan_right", "Still": "none"}

st.set_page_config(page_title="Illustrated Stories", page_icon="📖", layout="wide")
st.title("📖 Illustrated Story Engine")
st.caption("Painted scenes with a slow push or pan, timed caption lines and a light ambience bed. Rendering happens on GitHub Actions.")

c1, c2, c3 = st.columns(3)
story_title = c1.text_input("Story title", "The Tragic Secret of the Summer Sky")
orientation = c2.selectbox("Orientation", ["Portrait 9:16", "Landscape 16:9"], key="story_orientation")
scene_count = c3.number_input("Scenes", min_value=1, max_value=MAX_SCENES, value=3, step=1)
ambience = st.checkbox("Add ambience bed", value=True)

scenes = []
for i in range(int(scene_count)):
    with st.container(border=True):
        st.subheader(f"Scene {i + 1}")
        left, right = st.columns([1, 1])
        image = left.file_uploader(
            "Painted image (JPG, PNG or WebP)", type=["png", "jpg", "jpeg", "webp"], key=f"story_img_{i}"
        )
        motion_label = right.selectbox("Motion", list(MOTIONS), key=f"story_motion_{i}")
        seconds = right.number_input("Seconds", min_value=2.0, max_value=60.0, value=8.0, step=0.5, key=f"story_secs_{i}")
        lines_text = st.text_area(
            "Caption lines (one per line, spread evenly across this scene)",
            "",
            height=110,
            key=f"story_caps_{i}",
        )
        scenes.append({
            "image": image,
            "motion": MOTIONS[motion_label],
            "seconds": float(seconds),
            "lines": [line.strip() for line in lines_text.splitlines() if line.strip()],
        })

ready = all(s["image"] is not None for s in scenes)
st.info("Each scene's captions are timed evenly within that scene. Upload one image per scene before queueing.")

if st.button("🎞️ Queue Story Render", type="primary", use_container_width=True, disabled=not ready):
    try:
        supabase_url = st.secrets.get("SUPABASE_URL") or os.getenv("SUPABASE_URL")
        service_key = st.secrets.get("SUPABASE_SERVICE_ROLE_KEY") or os.getenv("SUPABASE_SERVICE_ROLE_KEY")
        if not supabase_url or not service_key:
            raise RuntimeError("SUPABASE_URL and SUPABASE_SERVICE_ROLE_KEY are required for queueing.")
        sb = create_client(supabase_url, service_key)
        batch = uuid.uuid4().hex[:12]
        story_scenes = []
        for idx, scene in enumerate(scenes, start=1):
            raw = scene["image"].getvalue()
            if len(raw) > MAX_IMAGE_MB * 1024 * 1024:
                raise ValueError(f"Scene {idx} image is larger than {MAX_IMAGE_MB} MB.")
            ext = scene["image"].name.rsplit(".", 1)[-1].lower()
            ext = "jpeg" if ext == "jpg" else ext
            storage_path = f"story-inputs/{batch}-scene{idx:02d}.{ext}"
            content_type = scene["image"].type or f"image/{ext}"
            sb.storage.from_("media-assets").upload(storage_path, raw, {"content-type": content_type, "upsert": "true"})
            public_url = sb.storage.from_("media-assets").get_public_url(storage_path)
            if isinstance(public_url, dict):
                public_url = public_url.get("publicUrl") or public_url.get("public_url")
            captions = [
                {"text": c.text, "start": c.start, "end": c.end}
                for c in evenly_timed(scene["lines"], 0.5, max(1.0, scene["seconds"] - 0.5))
            ]
            story_scenes.append({
                "image_url": public_url,
                "motion": scene["motion"],
                "seconds": scene["seconds"],
                "captions": captions,
            })
        payload = {
            "title": story_title,
            "orientation": "portrait" if orientation.startswith("Portrait") else "landscape",
            "story": {"scenes": story_scenes, "ambience": bool(ambience)},
        }
        row = sb.table("render_jobs").insert({
            "job_type": "story_render",
            "priority": 100,
            "payload": payload,
            "status": "queued",
            "progress": 0,
        }).execute()
        job = row.data[0] if row.data else {}
        st.success(f"Queued story render: {job.get('id', 'created')} — the worker will process it automatically.")
    except Exception as ex:
        st.error(f"Queue failed: {ex}")

st.divider()
st.caption("Production architecture: Streamlit/Vercel frontend → Supabase queue → GitHub Actions + FFmpeg → Supabase Storage.")
