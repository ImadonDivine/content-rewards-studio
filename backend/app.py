from __future__ import annotations

import asyncio
import logging
import re
import time
from pathlib import Path
from typing import Any
from urllib.parse import urlencode

from fastapi import FastAPI, File, Form, HTTPException, Query, UploadFile
from fastapi.responses import FileResponse, RedirectResponse
from fastapi.staticfiles import StaticFiles
from pydantic import BaseModel

from .brief_parser import parse_campaign_requirements
from .campaigns import compute_roi_metrics, fetch_campaign_detail, fetch_live_campaigns
from .compliance import _clean_campaign_subject, build_compliance_pack
from .db import (
    RENDERS_DIR,
    SOURCES_DIR,
    cleanup_old_media,
    get_bookmarked_ids,
    get_campaign_note,
    get_render,
    get_source,
    init_db,
    insert_render,
    list_renders,
    list_sources,
    update_source_transcription,
    upsert_campaign_note,
)
from .ingestor import (
    MediaIngestError,
    download_gdrive_file,
    generate_demo_source,
    ingest_upload,
    ingest_video_url,
    list_gdrive_folder,
    probe_media,
)
from .renderer import render_tiktok_clip
from .source_finder import discover_campaign_sources, join_campaign_with_token, resolve_reference_link
from .transcriber import transcribe_source_video

BASE_DIR = Path(__file__).resolve().parent.parent
STATIC_DIR = BASE_DIR / "static"
UUID_RE = re.compile(r"[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}", re.I)
QUICK_CLIP_ID = "quick-clip"
APP_VERSION = "2026.12.22-r2"
logger = logging.getLogger("cr_studio")

app = FastAPI(title="Content Rewards TikTok Clipping & ROI Studio")
_detail_cache: dict[str, tuple[float, dict[str, Any]]] = {}
_sources_cache: dict[str, tuple[float, dict[str, Any]]] = {}
DETAIL_CACHE_TTL = 180.0
SOURCES_CACHE_TTL = 300.0


def _quick_clip_detail() -> dict[str, Any]:
    return {
        "id": QUICK_CLIP_ID,
        "name": "Quick Clip — Shared Reference Video",
        "brand": "Shared Reference",
        "brand_verified": False,
        "url": "https://contentrewards.com",
        "cr_url": "https://contentrewards.com",
        "description": (
            "Standalone zero-wall clipping workspace for any shared Google Drive folder/file, "
            "Google Doc brief, Dropbox link, TikTok video, VOD, or direct MP4 URL."
        ),
        "platforms": ["tiktok"],
        "status": "active",
        "budget_total_usd": 1000.0,
        "budget_remaining_usd": 1000.0,
        "creator_count": 0,
        "approved_submission_count": 0,
        "total_views": 0,
        "content_types": ["Short-form Clipping"],
        "creator_types": ["All Creators"],
        "payout_breakdown": [
            {
                "platform": "tiktok",
                "rate_per_1k_usd": 1.0,
                "is_geo_capped": False,
                "min_views_to_qualify": 0,
                "min_payout_usd": 0.0,
                "max_payout_usd": None,
                "max_paid_views": None,
                "payout_type": "cpm",
            }
        ],
        "payout_timing": "Quick Clip mode — verify specific payout rules on your joined Content Rewards campaign.",
        "reference_materials": [],
        "top_clips": [],
        "brief_counts": {"references": 0, "contentRules": 0, "creatorRequirements": 0},
        "roi_summary": {
            "roi_score": 80,
            "acceptance_score": 80,
            "acceptance_tier": "Open",
        },
        "has_cr_token": False,
    }


@app.on_event("startup")
def _startup() -> None:
    init_db()
    cleanup_old_media()


async def _get_detail_cached(campaign_id: str, force: bool = False) -> dict[str, Any]:
    if campaign_id == QUICK_CLIP_ID:
        return _quick_clip_detail()
    now = time.time()
    if not force and campaign_id in _detail_cache:
        ts, data = _detail_cache[campaign_id]
        if (now - ts) < DETAIL_CACHE_TTL:
            return data
    detail = await fetch_campaign_detail(campaign_id)
    _detail_cache[campaign_id] = (now, detail)
    return detail


def _extract_campaign_uuid(raw: str) -> str:
    m = UUID_RE.search(raw or "")
    if not m:
        raise HTTPException(status_code=400, detail="Invalid Content Rewards campaign ID or URL.")
    return m.group(0).lower()


def _normalize_campaign_id(raw: str | None) -> str:
    val = (raw or "").strip()
    if not val or val.lower() == QUICK_CLIP_ID:
        return QUICK_CLIP_ID
    m = UUID_RE.search(val)
    if m:
        return m.group(0).lower()
    raise HTTPException(status_code=400, detail="Invalid Content Rewards campaign ID or URL.")


class NotePayload(BaseModel):
    custom_brief: str | None = None
    bookmarked: bool | None = None


class DemoSourcePayload(BaseModel):
    campaign_id: str
    campaign_title: str = "Content Rewards Campaign"
    brand: str = "Creator Brand"


class UrlSourcePayload(BaseModel):
    campaign_id: str
    url: str
    start_sec: float | None = None
    end_sec: float | None = None


class DriveListPayload(BaseModel):
    drive_url_or_id: str


class DriveDownloadPayload(BaseModel):
    campaign_id: str
    file_id_or_url: str
    display_name: str = ""


class ResolveLinkPayload(BaseModel):
    campaign_id: str | None = None
    url_or_text: str
    auto_download: bool = True
    auto_clip: bool = False
    captions_enabled: bool = True
    polish_transform: bool = True


class TranscribePayload(BaseModel):
    min_dur: int = 8
    max_dur: int = 58


class RenderPayload(BaseModel):
    campaign_id: str
    source_id: str
    start_sec: float
    end_sec: float
    framing: str = "blur_stack"
    captions_enabled: bool = True
    hook_text: str = ""
    watermark_text: str = ""
    polish_transform: bool = True
    chosen_caption: str = ""


class AutoClipPayload(BaseModel):
    campaign_id: str
    source_id: str | None = None
    url: str | None = None
    gdrive_file_id: str | None = None
    display_name: str = ""
    start_sec: float | None = None
    end_sec: float | None = None
    framing: str | None = None
    captions_enabled: bool = True
    hook_text: str | None = None
    watermark_text: str | None = None
    polish_transform: bool = True


class CaptionAuditPayload(BaseModel):
    caption_text: str


@app.get("/api/health")
def health() -> dict[str, str]:
    return {"status": "ok", "version": APP_VERSION}


@app.get("/api/campaigns")
async def get_campaigns(
    platform: str = Query(default="tiktok"),
    sort: str = Query(default="roi_desc"),
    min_rate: float = Query(default=0.0, ge=0.0),
    min_budget: float = Query(default=0.0, ge=0.0),
    min_acceptance: float = Query(default=0.0, ge=0.0),
    no_app: bool = Query(default=False),
    hide_geo: bool = Query(default=False),
    new_account_only: bool = Query(default=False),
    bookmarked_only: bool = Query(default=False),
    search: str = Query(default=""),
    refresh: bool = Query(default=False),
) -> dict[str, Any]:
    raw_cards = await fetch_live_campaigns(force_refresh=refresh)
    bookmarked_ids = get_bookmarked_ids()

    target_plat = platform.lower().strip()
    scored_all = [compute_roi_metrics(c, target_platform=target_plat) for c in raw_cards]

    # Market summary across active campaigns matching platform
    platform_pool = [
        c
        for c in scored_all
        if (target_plat == "all" or target_plat in (c.get("platforms") or []))
        and c["budget_remaining_usd"] >= 50
        and c["progress_pct"] < 98
    ]

    filtered: list[dict[str, Any]] = []
    q = search.strip().lower()
    for c in platform_pool:
        c["bookmarked"] = c["id"] in bookmarked_ids
        if min_rate > 0 and c["rate_per_1k_usd"] < min_rate:
            continue
        if min_budget > 0 and c["budget_remaining_usd"] < min_budget:
            continue
        if min_acceptance > 0 and float(c.get("acceptance_score") or 0.0) < min_acceptance:
            continue
        if no_app and c["requires_application"]:
            continue
        if hide_geo and c["geo_restricted_hint"]:
            continue
        if new_account_only and not bool(c.get("new_account_friendly", False)):
            continue
        if bookmarked_only and not c["bookmarked"]:
            continue
        if q:
            hay = f"{c['title']} {c['brand']} {c['category']} {c['description']}".lower()
            if q not in hay:
                continue
        filtered.append(c)

    if sort == "rate_desc":
        filtered.sort(key=lambda x: (x["rate_per_1k_usd"], x["roi_score"]), reverse=True)
    elif sort == "budget_desc":
        filtered.sort(key=lambda x: (x["budget_remaining_usd"], x["roi_score"]), reverse=True)
    elif sort == "low_comp":
        filtered.sort(key=lambda x: (x["budget_per_creator_usd"], x["roi_score"]), reverse=True)
    elif sort == "newest":
        filtered.sort(key=lambda x: (x["launched_at_ms"], x["roi_score"]), reverse=True)
    elif sort == "acceptance_desc":
        filtered.sort(
            key=lambda x: (
                float(x.get("acceptance_score") or 0.0),
                float(x.get("approved_per_creator") or 0.0),
                x["roi_score"],
            ),
            reverse=True,
        )
    elif sort == "raw_roi_desc":
        filtered.sort(
            key=lambda x: (
                float(x["raw_roi_score"]) if x.get("raw_roi_score") is not None else x["roi_score"],
                x["rate_per_1k_usd"],
            ),
            reverse=True,
        )
    else:
        filtered.sort(
            key=lambda x: (x["roi_score"], float(x.get("acceptance_score") or 0.0), x["rate_per_1k_usd"]),
            reverse=True,
        )

    max_rate = max((c["rate_per_1k_usd"] for c in platform_pool), default=0.0)
    total_rem_budget = round(sum(c["budget_remaining_usd"] for c in platform_pool), 2)
    new_account_ready_count = sum(1 for c in platform_pool if c.get("new_account_friendly"))
    avg_acceptance_score = (
        round(sum(float(c.get("acceptance_score") or 0.0) for c in platform_pool) / len(platform_pool), 1)
        if platform_pool
        else 0.0
    )

    return {
        "stats": {
            "total_scraped": len(raw_cards),
            "active_platform_count": len(platform_pool),
            "filtered_count": len(filtered),
            "highest_rate_usd": round(max_rate, 2),
            "total_remaining_budget_usd": total_rem_budget,
            "new_account_ready_count": new_account_ready_count,
            "avg_acceptance_score": avg_acceptance_score,
        },
        "campaigns": filtered,
    }


def _merge_brief_text(detail: dict[str, Any], note: dict[str, Any]) -> str:
    return "\n".join(
        part
        for part in [
            str(note.get("custom_brief") or "").strip(),
            str(detail.get("unlocked_requirements_text") or "").strip(),
        ]
        if part
    )


@app.get("/api/campaigns/{campaign_id}/discover-sources")
async def get_campaign_discovered_sources(
    campaign_id: str,
    q: str = Query(default=""),
    refresh: bool = Query(default=False),
) -> dict[str, Any]:
    cid = _normalize_campaign_id(campaign_id)
    query_clean = q.strip()
    if cid == QUICK_CLIP_ID and not query_clean:
        return {
            "query_used": "",
            "locked_references_count": 0,
            "locked_rules_count": 0,
            "has_cr_token": False,
            "has_official_assets": False,
            "cloud_importable_count": 0,
            "candidates": [],
        }
    now = time.time()
    if not refresh and not query_clean and cid in _sources_cache:
        ts, cached = _sources_cache[cid]
        if (now - ts) < SOURCES_CACHE_TTL:
            return cached

    try:
        detail = await _get_detail_cached(cid, force=refresh)
    except ValueError as exc:
        raise HTTPException(status_code=404, detail=str(exc)) from exc
    except Exception as exc:
        raise HTTPException(status_code=502, detail=str(exc)) from exc

    note = get_campaign_note(cid)
    requirements = parse_campaign_requirements(detail, custom_brief=_merge_brief_text(detail, note))
    discovered = await discover_campaign_sources(detail, requirements, custom_query=query_clean)
    if not query_clean:
        _sources_cache[cid] = (now, discovered)
    return discovered


@app.post("/api/campaigns/{campaign_id}/join-unlock")
async def join_and_unlock_campaign(campaign_id: str) -> dict[str, Any]:
    cid = _extract_campaign_uuid(campaign_id)
    try:
        await join_campaign_with_token(cid)
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc
    except Exception as exc:
        raise HTTPException(status_code=502, detail=str(exc)) from exc

    _detail_cache.pop(cid, None)
    _sources_cache.pop(cid, None)
    detail = await _get_detail_cached(cid, force=True)
    note = get_campaign_note(cid)
    requirements = parse_campaign_requirements(detail, custom_brief=_merge_brief_text(detail, note))
    discovered = await discover_campaign_sources(detail, requirements)
    _sources_cache[cid] = (time.time(), discovered)
    return {
        "detail": detail,
        "requirements": requirements,
        "discovered": discovered,
    }


@app.get("/api/campaigns/{campaign_ref:path}")
async def get_campaign_detail(campaign_ref: str, refresh: bool = Query(default=False)) -> dict[str, Any]:
    cid = _normalize_campaign_id(campaign_ref)
    try:
        detail = await _get_detail_cached(cid, force=refresh)
    except ValueError as exc:
        raise HTTPException(status_code=404, detail=str(exc)) from exc
    except Exception as exc:
        raise HTTPException(status_code=502, detail=str(exc)) from exc

    note = get_campaign_note(cid)
    requirements = parse_campaign_requirements(detail, custom_brief=_merge_brief_text(detail, note))
    return {
        "detail": detail,
        "note": note,
        "requirements": requirements,
        "sources": list_sources(cid),
        "renders": list_renders(cid),
    }


@app.post("/api/campaigns/{campaign_id}/note")
async def save_campaign_note(campaign_id: str, payload: NotePayload) -> dict[str, Any]:
    cid = _normalize_campaign_id(campaign_id)
    note = upsert_campaign_note(cid, custom_brief=payload.custom_brief, bookmarked=payload.bookmarked)
    _sources_cache.pop(cid, None)
    try:
        detail = await _get_detail_cached(cid)
        requirements = parse_campaign_requirements(detail, custom_brief=_merge_brief_text(detail, note))
    except Exception:
        requirements = None
    return {"note": note, "requirements": requirements}


@app.post("/api/sources/demo")
async def create_demo_source(payload: DemoSourcePayload) -> dict[str, Any]:
    cid = _normalize_campaign_id(payload.campaign_id)
    try:
        src = await asyncio.to_thread(generate_demo_source, cid, payload.campaign_title, payload.brand)
        return {"source": src}
    except MediaIngestError as exc:
        raise HTTPException(status_code=422, detail=str(exc)) from exc
    except Exception as exc:
        logger.exception("Unexpected error generating demo source")
        raise HTTPException(status_code=502, detail=f"Source fetch failed: {exc}") from exc


@app.post("/api/sources/upload")
async def upload_source(
    campaign_id: str = Form(...),
    file: UploadFile = File(...),
) -> dict[str, Any]:
    cid = _normalize_campaign_id(campaign_id)
    try:
        src = await asyncio.to_thread(ingest_upload, file.file, file.filename or "upload.mp4", cid)
        return {"source": src}
    except MediaIngestError as exc:
        raise HTTPException(status_code=422, detail=str(exc)) from exc
    except Exception as exc:
        logger.exception("Unexpected error uploading source")
        raise HTTPException(status_code=502, detail=f"Source fetch failed: {exc}") from exc


@app.post("/api/sources/url")
async def import_video_url(payload: UrlSourcePayload) -> dict[str, Any]:
    cid = _normalize_campaign_id(payload.campaign_id)
    try:
        src = await asyncio.to_thread(
            ingest_video_url,
            payload.url,
            cid,
            payload.start_sec,
            payload.end_sec,
        )
        return {"source": src}
    except MediaIngestError as exc:
        raise HTTPException(status_code=422, detail=str(exc)) from exc
    except Exception as exc:
        logger.exception("Unexpected error importing URL %s", payload.url)
        raise HTTPException(status_code=502, detail=f"Source fetch failed: {exc}") from exc


@app.post("/api/sources/gdrive/list")
async def gdrive_list(payload: DriveListPayload) -> dict[str, Any]:
    try:
        return await asyncio.to_thread(list_gdrive_folder, payload.drive_url_or_id)
    except MediaIngestError as exc:
        raise HTTPException(status_code=422, detail=str(exc)) from exc
    except Exception as exc:
        logger.exception("Unexpected error listing Google Drive %s", payload.drive_url_or_id)
        raise HTTPException(status_code=502, detail=f"Source fetch failed: {exc}") from exc


@app.post("/api/sources/gdrive/download")
async def gdrive_download(payload: DriveDownloadPayload) -> dict[str, Any]:
    cid = _normalize_campaign_id(payload.campaign_id)
    try:
        src = await asyncio.to_thread(
            download_gdrive_file,
            payload.file_id_or_url,
            cid,
            payload.display_name,
        )
        return {"source": src}
    except MediaIngestError as exc:
        raise HTTPException(status_code=422, detail=str(exc)) from exc
    except Exception as exc:
        logger.exception("Unexpected error downloading Google Drive %s", payload.file_id_or_url)
        raise HTTPException(status_code=502, detail=f"Source fetch failed: {exc}") from exc


@app.post("/api/sources/{source_id}/transcribe")
async def transcribe_source(source_id: str, payload: TranscribePayload | None = None) -> dict[str, Any]:
    src = get_source(source_id)
    if not src:
        raise HTTPException(status_code=404, detail="Source video not found.")
    min_dur = payload.min_dur if payload else 8
    max_dur = payload.max_dur if payload else 58
    default_hook = "WATCH THIS MOMENT"
    if src.get("campaign_id"):
        try:
            detail = await _get_detail_cached(str(src["campaign_id"]))
            default_hook = _build_campaign_default_hook(detail)
        except Exception:
            pass
    try:
        transcript, moments = await asyncio.to_thread(
            transcribe_source_video,
            src["filepath"],
            float(src["duration_sec"]),
            min_dur,
            max_dur,
            default_hook,
        )
    except Exception as exc:
        raise HTTPException(status_code=500, detail=f"Transcription failed: {exc}") from exc

    updated = update_source_transcription(source_id, transcript, moments)
    return {"source": updated}


@app.post("/api/renders")
async def create_render(payload: RenderPayload) -> dict[str, Any]:
    cid = _normalize_campaign_id(payload.campaign_id)
    src = get_source(payload.source_id)
    if not src:
        raise HTTPException(status_code=404, detail="Source video not found.")
    if payload.end_sec <= payload.start_sec:
        raise HTTPException(status_code=400, detail="End time must be greater than start time.")
    await asyncio.to_thread(cleanup_old_media)

    detail = await _get_detail_cached(cid)
    note = get_campaign_note(cid)
    parsed_rules = parse_campaign_requirements(detail, custom_brief=note["custom_brief"])

    words = (src.get("transcript") or {}).get("words") or []
    excerpt_words = [
        w["word"]
        for w in words
        if float(w.get("end", 0)) >= payload.start_sec and float(w.get("start", 0)) <= payload.end_sec
    ]
    excerpt = " ".join(excerpt_words).strip()

    try:
        render_out = await asyncio.to_thread(
            render_tiktok_clip,
            src["filepath"],
            src,
            words,
            payload.start_sec,
            payload.end_sec,
            payload.framing,
            payload.captions_enabled,
            payload.hook_text,
            payload.watermark_text,
            payload.polish_transform,
        )
    except Exception as exc:
        raise HTTPException(status_code=500, detail=f"Video rendering failed: {exc}") from exc

    compliance = build_compliance_pack(
        detail=detail,
        parsed_rules=parsed_rules,
        render_probe=render_out["probe"],
        hook_text=payload.hook_text,
        captions_enabled=payload.captions_enabled,
        chosen_caption=payload.chosen_caption,
        excerpt=excerpt,
    )

    saved = insert_render(
        render_id=render_out["render_id"],
        campaign_id=cid,
        source_id=src["id"],
        filepath=render_out["filepath"],
        url_path=render_out["url_path"],
        start_sec=payload.start_sec,
        end_sec=payload.end_sec,
        duration_sec=render_out["probe"]["duration_sec"],
        framing=payload.framing,
        hook_text=payload.hook_text,
        watermark_text=payload.watermark_text,
        caption_text=compliance["active_caption"],
        compliance=compliance,
    )
    return {"render": saved}


def _build_campaign_default_hook(detail: dict[str, Any]) -> str:
    if detail.get("id") == QUICK_CLIP_ID:
        return "WAIT FOR THIS MOMENT"
    clean_subj = _clean_campaign_subject(str(detail.get("brand") or ""), str(detail.get("name") or ""))
    if not clean_subj:
        return "WATCH THIS MOMENT"
    hook = f"WAIT FOR {clean_subj.upper()}"
    if len(hook) <= 42:
        return hook
    return hook[:42].rsplit(" ", 1)[0].strip() or hook[:42]


async def _run_auto_clip_for_source(
    cid: str,
    src: dict[str, Any],
    detail: dict[str, Any],
    parsed_rules: dict[str, Any],
    framing_override: str | None = None,
    captions_enabled: bool = True,
    hook_text_override: str | None = None,
    watermark_text_override: str | None = None,
    polish_transform: bool = True,
) -> tuple[dict[str, Any], dict[str, Any]]:
    dur_bounds = parsed_rules.get("duration_bounds_sec") or {"min": 8, "max": 58}
    min_dur = int(dur_bounds.get("min", 8))
    max_dur = int(dur_bounds.get("max", 58))

    default_hook = _build_campaign_default_hook(detail)
    if not src.get("transcript") or not src.get("moments"):
        try:
            transcript, moments = await asyncio.to_thread(
                transcribe_source_video,
                src["filepath"],
                float(src["duration_sec"]),
                min_dur,
                max_dur,
                default_hook,
            )
        except Exception as exc:
            raise HTTPException(status_code=500, detail=f"Auto-transcription failed: {exc}") from exc
        src = update_source_transcription(src["id"], transcript, moments)  # type: ignore[assignment]

    moments = src.get("moments") or []
    best = moments[0] if moments else None
    src_dur = max(1.0, float(src.get("duration_sec") or 10.0))

    if best:
        clip_start = float(best.get("start_sec") or 0.0)
        clip_end = float(best.get("end_sec") or min(src_dur, float(max_dur)))
    else:
        clip_start, clip_end = 0.0, min(src_dur, float(max_dur))

    clip_start = max(0.0, clip_start)
    clip_end = min(src_dur, clip_end)
    if clip_end <= clip_start:
        clip_start, clip_end = 0.0, min(src_dur, float(max_dur))
    if (clip_end - clip_start) < float(min_dur) and src_dur >= float(min_dur):
        if clip_start + float(min_dur) <= src_dur:
            clip_end = round(clip_start + float(min_dur), 2)
        else:
            clip_start = 0.0
            clip_end = round(min(src_dur, float(max_dur)), 2)

    src_w = int(src.get("width") or 0)
    src_h = int(src.get("height") or 0)
    framing = framing_override or ("crop" if (src_h > src_w > 0) else "blur_stack")

    hook_text = (
        hook_text_override
        if hook_text_override is not None
        else str((best or {}).get("hook_suggestion") or default_hook)
    ).strip() or default_hook
    clean_subj = "" if cid == QUICK_CLIP_ID else _clean_campaign_subject(str(detail.get("brand") or ""), str(detail.get("name") or ""))
    rec_mentions = parsed_rules.get("recommended_mentions") or []
    default_wm = clean_subj[:26].strip() or (str(rec_mentions[0]) if rec_mentions else "")
    watermark_text = (watermark_text_override if watermark_text_override is not None else default_wm).strip()

    words = (src.get("transcript") or {}).get("words") or []
    excerpt_words = [
        w["word"]
        for w in words
        if float(w.get("end", 0)) >= clip_start and float(w.get("start", 0)) <= clip_end
    ]
    excerpt = " ".join(excerpt_words).strip() or str((best or {}).get("transcript_excerpt") or "").strip()

    try:
        render_out = await asyncio.to_thread(
            render_tiktok_clip,
            src["filepath"],
            src,
            words,
            clip_start,
            clip_end,
            framing,
            captions_enabled,
            hook_text,
            watermark_text,
            polish_transform,
        )
    except Exception as exc:
        raise HTTPException(status_code=500, detail=f"1-click video rendering failed: {exc}") from exc

    compliance = build_compliance_pack(
        detail=detail,
        parsed_rules=parsed_rules,
        render_probe=render_out["probe"],
        hook_text=hook_text,
        captions_enabled=captions_enabled,
        chosen_caption="",
        excerpt=excerpt,
    )

    saved = insert_render(
        render_id=render_out["render_id"],
        campaign_id=cid,
        source_id=src["id"],
        filepath=render_out["filepath"],
        url_path=render_out["url_path"],
        start_sec=clip_start,
        end_sec=clip_end,
        duration_sec=render_out["probe"]["duration_sec"],
        framing=framing,
        hook_text=hook_text,
        watermark_text=watermark_text,
        caption_text=compliance["active_caption"],
        compliance=compliance,
    )
    return src, saved


@app.post("/api/auto-clip")
async def auto_clip(payload: AutoClipPayload) -> dict[str, Any]:
    cid = _normalize_campaign_id(payload.campaign_id)
    await asyncio.to_thread(cleanup_old_media)
    detail = await _get_detail_cached(cid)
    note = get_campaign_note(cid)
    parsed_rules = parse_campaign_requirements(detail, custom_brief=note["custom_brief"])

    if payload.source_id:
        src = get_source(payload.source_id)
        if not src:
            raise HTTPException(status_code=404, detail="Source video not found.")
    elif payload.gdrive_file_id:
        try:
            src = await asyncio.to_thread(
                download_gdrive_file,
                payload.gdrive_file_id,
                cid,
                payload.display_name,
            )
        except MediaIngestError as exc:
            raise HTTPException(status_code=422, detail=str(exc)) from exc
        except Exception as exc:
            logger.exception("Unexpected error auto-clipping Drive %s", payload.gdrive_file_id)
            raise HTTPException(status_code=502, detail=f"Source fetch failed: {exc}") from exc
    elif payload.url:
        try:
            src = await asyncio.to_thread(
                ingest_video_url,
                payload.url,
                cid,
                payload.start_sec,
                payload.end_sec,
            )
        except MediaIngestError as exc:
            raise HTTPException(status_code=422, detail=str(exc)) from exc
        except Exception as exc:
            logger.exception("Unexpected error auto-clipping URL %s", payload.url)
            raise HTTPException(status_code=502, detail=f"Source fetch failed: {exc}") from exc
    else:
        raise HTTPException(
            status_code=400,
            detail="Provide source_id, url, or gdrive_file_id for 1-click auto-clipping.",
        )

    src, saved = await _run_auto_clip_for_source(
        cid=cid,
        src=src,
        detail=detail,
        parsed_rules=parsed_rules,
        framing_override=payload.framing,
        captions_enabled=payload.captions_enabled,
        hook_text_override=payload.hook_text,
        watermark_text_override=payload.watermark_text,
        polish_transform=payload.polish_transform,
    )
    return {"source": src, "render": saved}


@app.post("/api/sources/resolve-link")
async def resolve_link(payload: ResolveLinkPayload) -> dict[str, Any]:
    cid = _normalize_campaign_id(payload.campaign_id)
    await asyncio.to_thread(cleanup_old_media)

    try:
        res = await resolve_reference_link(
            payload.url_or_text,
            cid,
            auto_download=(payload.auto_download or payload.auto_clip),
        )
    except MediaIngestError as exc:
        raise HTTPException(status_code=422, detail=str(exc)) from exc
    except Exception as exc:
        logger.exception("Unexpected error resolving reference link")
        raise HTTPException(status_code=502, detail=f"Source fetch failed: {exc}") from exc

    detail = await _get_detail_cached(cid)
    note = get_campaign_note(cid)
    updated_brief = str(note.get("custom_brief") or "").strip()

    if cid != QUICK_CLIP_ID:
        additions: list[str] = []
        for u in res.get("extracted_urls") or []:
            if u and u not in updated_brief:
                additions.append(u)
        doc_text = str(res.get("extracted_brief_text") or "").strip()
        if doc_text:
            snippet = doc_text[:2500]
            if snippet[:100] not in updated_brief:
                additions.append(snippet)
        if additions:
            sep = "\n\n" if updated_brief else ""
            updated_brief = f"{updated_brief}{sep}" + "\n".join(additions)
            note = upsert_campaign_note(cid, custom_brief=updated_brief)
            _sources_cache.pop(cid, None)

    parsed_rules = parse_campaign_requirements(detail, custom_brief=_merge_brief_text(detail, note))
    src = res.get("source")
    candidates = res.get("candidates") or []
    rendered: dict[str, Any] | None = None
    mode = str(res.get("mode") or "collection")
    message = str(res.get("message") or "")

    if payload.auto_clip:
        if not src:
            cloud_cands = [c for c in candidates if c.get("can_cloud_import")]
            if cloud_cands:
                top = cloud_cands[0]
                try:
                    if top.get("source_kind") == "gdrive_file" and top.get("gdrive_file_id"):
                        gdrive_ref = str(top.get("url") or top["gdrive_file_id"])
                        src = await asyncio.to_thread(
                            download_gdrive_file,
                            gdrive_ref,
                            cid,
                            str(top.get("title") or ""),
                        )
                    else:
                        sl = top.get("recommended_slice") or {}
                        src = await asyncio.to_thread(
                            ingest_video_url,
                            str(top["url"]),
                            cid,
                            sl.get("start_sec"),
                            sl.get("end_sec"),
                        )
                    mode = "imported"
                except MediaIngestError as exc:
                    message = str(exc)
                except Exception as exc:
                    logger.exception("Unexpected error auto-clipping resolved candidate")
                    message = f"Source fetch failed: {exc}"

        if src:
            src, rendered = await _run_auto_clip_for_source(
                cid=cid,
                src=src,
                detail=detail,
                parsed_rules=parsed_rules,
                captions_enabled=payload.captions_enabled,
                polish_transform=payload.polish_transform,
            )
            extra = f" Also listed {len(candidates) - 1} more video(s) below." if len(candidates) > 1 else ""
            message = f"Fetched '{src['filename']}' and rendered your 9:16 TikTok clip!{extra}"

    return {
        "campaign_id": cid,
        "mode": mode,
        "title": res.get("title") or "Shared Reference Materials",
        "message": message,
        "source": src,
        "render": rendered,
        "candidates": candidates,
        "requirements": parsed_rules,
        "custom_brief": note.get("custom_brief") or "",
        "warnings": res.get("warnings") or [],
    }


@app.post("/api/renders/{render_id}/audit-caption")
async def audit_render_caption(render_id: str, payload: CaptionAuditPayload) -> dict[str, Any]:
    ren = get_render(render_id)
    if not ren:
        raise HTTPException(status_code=404, detail="Rendered clip not found.")
    detail = await _get_detail_cached(ren["campaign_id"])
    note = get_campaign_note(ren["campaign_id"])
    parsed_rules = parse_campaign_requirements(detail, custom_brief=note["custom_brief"])
    probe = await asyncio.to_thread(probe_media, ren["filepath"])
    compliance = build_compliance_pack(
        detail=detail,
        parsed_rules=parsed_rules,
        render_probe=probe,
        hook_text=ren["hook_text"],
        captions_enabled=True,
        chosen_caption=payload.caption_text,
    )
    return {"compliance": compliance}


@app.get("/api/renders/{render_id}/download")
def download_render_mp4(render_id: str) -> FileResponse:
    ren = get_render(render_id)
    if not ren:
        raise HTTPException(status_code=404, detail="Rendered clip not found.")
    fpath = Path(ren["filepath"])
    if not fpath.is_file():
        raise HTTPException(status_code=404, detail="Rendered video file is no longer cached on disk.")
    return FileResponse(
        str(fpath),
        media_type="video/mp4",
        filename=f"tiktok_{ren['id']}.mp4",
    )


@app.get("/share")
def pwa_share_target(
    url: str = Query(default=""),
    text: str = Query(default=""),
    title: str = Query(default=""),
) -> RedirectResponse:
    params: dict[str, str] = {}
    if url.strip():
        params["shared_url"] = url.strip()
    if text.strip():
        params["shared_text"] = text.strip()
    if title.strip():
        params["shared_title"] = title.strip()
    target = f"/?{urlencode(params)}" if params else "/"
    return RedirectResponse(url=target, status_code=302)


@app.get("/healthz")
def healthz() -> dict[str, str]:
    return {"status": "ok", "service": "content-rewards-studio", "version": APP_VERSION}


@app.get("/manifest.webmanifest")
def serve_manifest() -> FileResponse:
    return FileResponse(
        str(STATIC_DIR / "manifest.webmanifest"),
        media_type="application/manifest+json",
        headers={"Cache-Control": "no-cache"},
    )


@app.get("/sw.js")
def serve_sw() -> FileResponse:
    return FileResponse(
        str(STATIC_DIR / "sw.js"),
        media_type="application/javascript",
        headers={
            "Service-Worker-Allowed": "/",
            "Cache-Control": "no-cache",
        },
    )


# Ensure folders exist before StaticFiles mount
SOURCES_DIR.mkdir(parents=True, exist_ok=True)
RENDERS_DIR.mkdir(parents=True, exist_ok=True)
STATIC_DIR.mkdir(parents=True, exist_ok=True)

app.mount("/media/sources", StaticFiles(directory=str(SOURCES_DIR)), name="media_sources")
app.mount("/media/renders", StaticFiles(directory=str(RENDERS_DIR)), name="media_renders")
app.mount("/static", StaticFiles(directory=str(STATIC_DIR)), name="static")


@app.get("/")
def serve_index() -> FileResponse:
    return FileResponse(
        str(STATIC_DIR / "index.html"),
        headers={"Cache-Control": "no-cache, no-store, must-revalidate"},
    )
