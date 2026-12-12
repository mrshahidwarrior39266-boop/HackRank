"""One-time disk-cached creative asset indexer for all 88 image/video files."""

from __future__ import annotations

import base64
import hashlib
import json
import os
import sqlite3
import struct
import time
import urllib.error
import urllib.request
from pathlib import Path

from orchestrate.config import CODE_DIR, DatasetPaths
from orchestrate.creative import format_timestamp_range
from orchestrate.db import DatasetRepository
from orchestrate.llm_client import UsageLedger, load_dotenv_files
from orchestrate.models import MediaAssetDescriptor

DEFAULT_MEDIA_CACHE_PATH = CODE_DIR / ".cache" / "media_index.json"
SEED_MEDIA_INDEX_PATH = Path(__file__).resolve().parent / "media_index_seed.json"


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


def _save_cache(cache_path: Path, index: dict[str, MediaAssetDescriptor]) -> None:
    cache_path.parent.mkdir(parents=True, exist_ok=True)
    cache_path.write_text(
        json.dumps(
            {k: v.model_dump() for k, v in sorted(index.items())},
            indent=2,
            ensure_ascii=False,
        ),
        encoding="utf-8",
    )


def build_media_index(
    repo: DatasetRepository | None = None,
    cache_path: Path = DEFAULT_MEDIA_CACHE_PATH,
    enrich_with_llm: bool = False,
    ledger: UsageLedger | None = None,
    min_interval_sec: float = 4.2,
    model: str = "gemini-2.5-flash",
) -> dict[str, MediaAssetDescriptor]:
    """Index all media files under dataset/media/ with disk caching and optional Gemini enrichment."""
    load_dotenv_files()
    repo = repo or DatasetRepository()
    existing: dict[str, MediaAssetDescriptor] = {}
    load_path = cache_path if cache_path.exists() else (
        SEED_MEDIA_INDEX_PATH if SEED_MEDIA_INDEX_PATH.exists() else None
    )
    if load_path is not None:
        raw = json.loads(load_path.read_text(encoding="utf-8"))
        for k, v in raw.items():
            existing[k] = MediaAssetDescriptor(**v)

    ads_by_media: dict[str, list] = {}
    for ad in repo.get_all_ads():
        if ad.media_path:
            ads_by_media.setdefault(ad.media_path.replace("\\", "/"), []).append(ad)

    segments_by_ad = _load_video_segments_by_ad(repo.paths)

    media_files = sorted(p for p in repo.paths.media_dir.rglob("*") if p.is_file())
    api_key = os.getenv("GEMINI_API_KEY") or os.getenv("GOOGLE_API_KEY")
    last_call = 0.0

    index: dict[str, MediaAssetDescriptor] = dict(existing)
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
        media_type: str = (
            "image"
            if ext in {".jpg", ".jpeg", ".png"}
            else ("video" if ext == ".mp4" else "unknown")
        )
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

        if enrich_with_llm and api_key and media_type in ("image", "video"):
            elapsed = time.monotonic() - last_call
            if elapsed < min_interval_sec:
                time.sleep(min_interval_sec - elapsed)
            last_call = time.monotonic()
            desc = _enrich_descriptor_gemini_rest(
                file_path=file_path,
                desc=desc,
                api_key=api_key,
                model=model,
                ledger=ledger,
            )
            index[rel_path] = desc
            _save_cache(cache_path, index)
            done_cnt = sum(1 for v in index.values() if v.enrichment_source == "gemini_multimodal")
            if done_cnt % 10 == 0 or done_cnt == len(media_files):
                print(f"[media_index] Enriched {done_cnt}/{len(media_files)} assets", flush=True)
        else:
            index[rel_path] = desc

    _save_cache(cache_path, index)
    return index


def _enrich_descriptor_gemini_rest(
    file_path: Path,
    desc: MediaAssetDescriptor,
    api_key: str,
    model: str = "gemini-2.5-flash",
    ledger: UsageLedger | None = None,
    max_retries: int = 4,
) -> MediaAssetDescriptor:
    """Enrich an image or video asset via Gemini REST inline_data with backoff."""
    mime = "image/jpeg" if desc.media_type == "image" else "video/mp4"
    b64_data = base64.b64encode(file_path.read_bytes()).decode("ascii")
    prompt = (
        "Analyze this ad creative concisely for marketing budget optimization. Return ONLY JSON with keys: "
        "visual_summary (1-2 sentences describing exact scene/product/subjects), "
        "on_screen_text (array of exact visible text lines), "
        "audio_summary (1 sentence for video voiceover/audio, or empty string for image), "
        "key_scenes (array of {timestamp: 'MM:SS–MM:SS', note: 'exact visual/CTA event'} for videos, or [] for images)."
    )
    url = (
        f"https://generativelanguage.googleapis.com/v1beta/models/"
        f"{model}:generateContent?key={api_key}"
    )
    body = json.dumps(
        {
            "contents": [
                {
                    "parts": [
                        {"inline_data": {"mime_type": mime, "data": b64_data}},
                        {"text": prompt},
                    ]
                }
            ],
            "generationConfig": {
                "responseMimeType": "application/json",
                "temperature": 0.1,
            },
        }
    ).encode("utf-8")

    cur_model = model
    for attempt in range(max_retries):
        try:
            cur_url = (
                f"https://generativelanguage.googleapis.com/v1beta/models/"
                f"{cur_model}:generateContent?key={api_key}"
            )
            req = urllib.request.Request(
                cur_url, data=body, headers={"Content-Type": "application/json"}
            )
            with urllib.request.urlopen(req, timeout=120) as resp:
                data = json.loads(resp.read().decode("utf-8"))
            text = data["candidates"][0]["content"]["parts"][0]["text"]
            um = data.get("usageMetadata", {})
            if ledger is not None:
                ledger.record(
                    "gemini",
                    cur_model,
                    int(um.get("promptTokenCount", 0)),
                    int(um.get("candidatesTokenCount", 0)),
                    cached=False,
                )
            parsed = json.loads(text or "{}")
            return desc.model_copy(
                update={
                    "visual_summary": parsed.get("visual_summary") or desc.visual_summary,
                    "on_screen_text": parsed.get("on_screen_text") or desc.on_screen_text,
                    "audio_summary": parsed.get("audio_summary") or desc.audio_summary,
                    "key_scenes": parsed.get("key_scenes") or desc.key_scenes,
                    "enrichment_source": "gemini_multimodal",
                }
            )
        except urllib.error.HTTPError as exc:
            if exc.code == 429 and cur_model == "gemini-2.5-flash":
                cur_model = "gemini-2.5-flash-lite"
                time.sleep(2.0)
                continue
            if exc.code in (429, 500, 502, 503, 504) and attempt < max_retries - 1:
                time.sleep(min(60.0, (2.0**attempt) * 5.0))
                continue
            return desc
        except Exception:  # noqa: BLE001
            if attempt < max_retries - 1:
                time.sleep(2.0)
                continue
            return desc
    return desc
