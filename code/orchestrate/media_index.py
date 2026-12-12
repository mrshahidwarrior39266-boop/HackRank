"""One-time disk-cached creative asset indexer for all 88 image/video files."""

from __future__ import annotations

import hashlib
import json
import os
import sqlite3
import struct
from pathlib import Path

from orchestrate.config import CODE_DIR, DatasetPaths
from orchestrate.creative import format_timestamp_range
from orchestrate.db import DatasetRepository
from orchestrate.models import MediaAssetDescriptor

DEFAULT_MEDIA_CACHE_PATH = CODE_DIR / ".cache" / "media_index.json"


def _sha256_file(path: Path) -> str:
    h = hashlib.sha256()
    with path.open("rb") as f:
        for chunk in iter(lambda: f.read(65536), b""):
            h.update(chunk)
    return h.hexdigest()


def _parse_jpg_dimensions(path: Path) -> tuple[int, int] | None:
    data = path.read_bytes()
    i = 2
    n = len(data)
    while i < n - 9:
        if data[i] != 0xFF:
            i += 1
            continue
        marker = data[i + 1]
        if marker in (0xC0, 0xC1, 0xC2, 0xC3):
            height, width = struct.unpack(">HH", data[i + 5 : i + 9])
            return width, height
        if marker in (0xD8, 0xD9, 0x00) or (0xD0 <= marker <= 0xD7):
            i += 2
        else:
            if i + 4 > n:
                break
            seg_len = struct.unpack(">H", data[i + 2 : i + 4])[0]
            i += 2 + max(2, seg_len)
    return None


def _parse_mp4_duration_sec(path: Path) -> float | None:
    data = path.read_bytes()
    idx = data.find(b"mvhd")
    if idx == -1 or idx + 24 > len(data):
        return None
    version = data[idx + 4]
    if version == 0:
        timescale, duration = struct.unpack(">II", data[idx + 16 : idx + 24])
    elif idx + 36 <= len(data):
        timescale, duration = struct.unpack(">IQ", data[idx + 24 : idx + 36])
    else:
        return None
    return round(duration / timescale, 2) if timescale else None


def _load_video_segments_by_ad(paths: DatasetPaths) -> dict[str, list[dict[str, str]]]:
    uri_del = f"file:{paths.delivery_report_db.as_posix()}?mode=ro"
    uri_vsm = f"file:{paths.video_segment_metrics_db.as_posix()}?mode=ro"
    with sqlite3.connect(uri_del, uri=True) as cd, sqlite3.connect(uri_vsm, uri=True) as cv:
        del_to_ad = dict(cd.execute("SELECT delivery_id, ad_id FROM delivery_report").fetchall())
        rows = cv.execute(
            "SELECT delivery_id, segment_start_ms, segment_end_ms FROM video_segment_metrics"
        ).fetchall()
    seen: dict[str, set[tuple[int, int]]] = {}
    for did, s_ms, e_ms in rows:
        ad_id = del_to_ad.get(did)
        if ad_id:
            seen.setdefault(ad_id, set()).add((int(s_ms), int(e_ms)))
    out: dict[str, list[dict[str, str]]] = {}
    for ad_id, bounds in seen.items():
        out[ad_id] = [
            {
                "timestamp": format_timestamp_range(s, e),
                "note": f"Measured playback segment {format_timestamp_range(s, e)}.",
            }
            for s, e in sorted(bounds)
        ]
    return out


def build_media_index(
    repo: DatasetRepository | None = None,
    cache_path: Path = DEFAULT_MEDIA_CACHE_PATH,
    enrich_with_llm: bool = False,
) -> dict[str, MediaAssetDescriptor]:
    """Index all media files under dataset/media/ with disk caching and optional Gemini enrichment."""
    repo = repo or DatasetRepository()
    existing: dict[str, MediaAssetDescriptor] = {}
    if cache_path.exists():
        raw = json.loads(cache_path.read_text(encoding="utf-8"))
        for k, v in raw.items():
            existing[k] = MediaAssetDescriptor(**v)

    ads_by_media: dict[str, list] = {}
    for ad in repo.get_all_ads():
        if ad.media_path:
            ads_by_media.setdefault(ad.media_path.replace("\\", "/"), []).append(ad)

    segments_by_ad = _load_video_segments_by_ad(repo.paths)

    media_files = sorted(
        p for p in repo.paths.media_dir.rglob("*") if p.is_file()
    )

    index: dict[str, MediaAssetDescriptor] = {}
    for file_path in media_files:
        rel_path = str(file_path.relative_to(repo.paths.dataset_dir)).replace("\\", "/")
        sha = _sha256_file(file_path)
        cached = existing.get(rel_path)
        if cached and cached.sha256 == sha and (
            not enrich_with_llm or cached.enrichment_source == "gemini_multimodal"
        ):
            index[rel_path] = cached
            continue

        ext = file_path.suffix.lower()
        media_type: str = "image" if ext in {".jpg", ".jpeg", ".png"} else ("video" if ext == ".mp4" else "unknown")
        width, height, duration_sec = None, None, None
        if media_type == "image":
            dims = _parse_jpg_dimensions(file_path)
            if dims:
                width, height = dims
        elif media_type == "video":
            duration_sec = _parse_mp4_duration_sec(file_path)

        linked_ads = ads_by_media.get(rel_path, [])
        ad_ids = [a.ad_id for a in linked_ads]
        brand = linked_ads[0].brand if linked_ads else None
        ad_copy = linked_ads[0].ad_copy if linked_ads else None
        cta = linked_ads[0].cta if linked_ads else None

        key_scenes: list[dict[str, str]] = []
        for aid in ad_ids:
            for seg in segments_by_ad.get(aid, []):
                if seg not in key_scenes:
                    key_scenes.append(seg)

        desc = MediaAssetDescriptor(
            media_path=rel_path,
            media_type=media_type,  # type: ignore[arg-type]
            sha256=sha,
            file_size_bytes=file_path.stat().st_size,
            width=width,
            height=height,
            duration_sec=duration_sec,
            ad_ids=ad_ids,
            brand=brand,
            ad_copy=ad_copy,
            cta=cta,
            visual_summary=(
                f"{brand or 'Unknown'} {media_type} asset ({file_path.name})"
                + (f", {width}x{height}px" if width and height else "")
                + (f", {duration_sec}s" if duration_sec else "")
                + "."
            ),
            key_scenes=key_scenes,
            enrichment_source="local_metadata",
        )

        if enrich_with_llm and (os.getenv("GEMINI_API_KEY") or os.getenv("GOOGLE_API_KEY")):
            desc = _enrich_descriptor_gemini(file_path, desc)

        index[rel_path] = desc

    cache_path.parent.mkdir(parents=True, exist_ok=True)
    cache_path.write_text(
        json.dumps(
            {k: v.model_dump() for k, v in sorted(index.items())},
            indent=2,
            ensure_ascii=False,
        ),
        encoding="utf-8",
    )
    return index


def _enrich_descriptor_gemini(
    file_path: Path, desc: MediaAssetDescriptor
) -> MediaAssetDescriptor:
    """Optional free-tier Gemini multimodal enrichment when google-genai and API key exist."""
    try:
        from google import genai
        from google.genai import types
    except ImportError:
        return desc

    api_key = os.getenv("GEMINI_API_KEY") or os.getenv("GOOGLE_API_KEY")
    if not api_key:
        return desc

    client = genai.Client(api_key=api_key)
    mime = "image/jpeg" if desc.media_type == "image" else "video/mp4"
    prompt = (
        "Analyze this ad creative concisely for marketing optimization. Return JSON with keys: "
        "visual_summary (1-2 sentences), on_screen_text (list of exact visible text lines), "
        "audio_summary (1 sentence if video, else empty), "
        "key_scenes (list of {timestamp: 'MM:SS–MM:SS', note: 'what happens'} for videos)."
    )
    data = file_path.read_bytes()
    resp = client.models.generate_content(
        model="gemini-2.5-flash",
        contents=[
            types.Part.from_bytes(data=data, mime_type=mime),
            prompt,
        ],
        config=types.GenerateContentConfig(response_mime_type="application/json"),
    )
    parsed = json.loads(resp.text or "{}")
    return desc.model_copy(
        update={
            "visual_summary": parsed.get("visual_summary") or desc.visual_summary,
            "on_screen_text": parsed.get("on_screen_text") or desc.on_screen_text,
            "audio_summary": parsed.get("audio_summary") or desc.audio_summary,
            "key_scenes": parsed.get("key_scenes") or desc.key_scenes,
            "enrichment_source": "gemini_multimodal",
        }
    )
