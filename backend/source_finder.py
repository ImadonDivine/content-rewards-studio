from __future__ import annotations

import asyncio
import json
import os
import re
import subprocess
from typing import Any
from urllib.parse import urlparse

import httpx

from .ingestor import extract_gdrive_id, list_gdrive_folder

AGENCY_BRANDS = {
    "clip farm",
    "clip influence",
    "reach",
    "clipping culture",
    "clippedin",
    "clipup official",
    "the clip ship",
    "clipix",
    "bloxclips",
    "cliphaus",
    "artist influence",
    "distributed",
    "burst clipping",
    "clouted",
    "content rewards",
    "alliance streaming group",
    "arabic clipping",
    "french clipping",
    "wmw clipping",
    "clip it up",
    "acrune",
    "syndicate",
    "virality",
    "cliplaunch",
    "sound network",
}

BOILERPLATE_RE = re.compile(
    r"(?:\$+[\d,.]+[kKmM]?|\[.*?\]|\(.*?\)|\b\d+x\b|"
    r"\b(?:clipping|campaign|pool|ugc|cpm|budget|clips|clip|phase\s*\d+|wave\s*\d+|"
    r"challenge|army|reposts?|edits?|multi\s*angle\s*content|launch)\b)",
    re.IGNORECASE,
)

HTML_URL_RE = re.compile(r"https?://[^\s\"'<>\\)]+")
SKIP_PORTAL_HOSTS = {
    "youtube.com",
    "www.youtube.com",
    "youtu.be",
    "tiktok.com",
    "www.tiktok.com",
    "instagram.com",
    "www.instagram.com",
    "x.com",
    "twitter.com",
    "facebook.com",
    "www.facebook.com",
    "discord.com",
    "discord.gg",
    "twitch.tv",
    "www.twitch.tv",
    "kick.com",
    "drive.google.com",
    "docs.google.com",
    "dropbox.com",
    "www.dropbox.com",
    "contentrewards.com",
    "whop.com",
}


def build_campaign_search_query(detail: dict[str, Any]) -> str:
    name = str(detail.get("name") or "").strip()
    brand = str(detail.get("brand") or "").strip()
    cleaned = BOILERPLATE_RE.sub(" ", name)
    cleaned = re.sub(r"[\s\-–—|:·•/]+", " ", cleaned).strip()
    if not cleaned:
        cleaned = re.sub(r"[\s\-–—|:·•/]+", " ", name).strip()

    if brand and brand.lower() not in AGENCY_BRANDS and brand.lower() not in cleaned.lower():
        cleaned = f"{brand} {cleaned}".strip()

    words = [w for w in cleaned.split() if len(w) > 1 or w.isalnum()]
    if len(words) == 1:
        cats = [str(c).lower() for c in (detail.get("categories") or [])]
        if any("podcast" in c for c in cats):
            cleaned = f"{cleaned} podcast"
        else:
            cleaned = f"{cleaned} official walkthrough tour"
    return cleaned[:90].strip()


def _is_direct_video_asset_url(url: str) -> bool:
    low = url.lower()
    parsed = urlparse(low)
    path = parsed.path or ""
    host = parsed.hostname or ""
    if path.endswith((".mp4", ".mov", ".webm", ".m4v")):
        return True
    if any(k in low for k in ("twitch.tv/videos/", "kick.com/", "vimeo.com/")):
        return True
    if "cdn.contentrewards.com" in host or host.endswith(".r2.dev"):
        return not path.endswith((".webp", ".jpg", ".jpeg", ".png", ".svg", ".css", ".js"))
    return False


def _is_youtube_url(url: str) -> bool:
    host = (urlparse(url).hostname or "").lower()
    return "youtube.com" in host or "youtu.be" in host


def _is_youtube_collection(url: str) -> bool:
    low = url.lower()
    return _is_youtube_url(url) and ("/watch" not in low and "youtu.be/" not in low)


def _ytdlp_flat_playlist(target: str, limit: int = 6) -> list[dict[str, Any]]:
    cmd = [
        "yt-dlp",
        "--flat-playlist",
        "--no-warnings",
        "--js-runtimes",
        "node",
        "--playlist-end",
        str(limit),
        "-J",
        target,
    ]
    res = subprocess.run(cmd, capture_output=True, text=True, timeout=18)
    if res.returncode != 0 or not res.stdout:
        return []
    try:
        data = json.loads(res.stdout)
    except Exception:
        return []
    if isinstance(data, dict) and "entries" in data and isinstance(data["entries"], list):
        return [e for e in data["entries"] if isinstance(e, dict)]
    if isinstance(data, dict) and data.get("id"):
        return [data]
    return []


def _normalize_yt_entry(entry: dict[str, Any], provenance: str, provenance_label: str) -> dict[str, Any] | None:
    vid = str(entry.get("id") or "").strip()
    url = str(entry.get("url") or entry.get("webpage_url") or "").strip()
    if not url.startswith("http") and vid:
        url = f"https://www.youtube.com/watch?v={vid}"
    if not url.startswith("http"):
        return None
    if not vid:
        m = re.search(r"(?:v=|youtu\.be/)([A-Za-z0-9_-]{6,})", url)
        vid = m.group(1) if m else ""

    thumbs = entry.get("thumbnails")
    thumb = ""
    if isinstance(thumbs, list) and thumbs:
        last = thumbs[-1]
        if isinstance(last, dict) and last.get("url"):
            thumb = str(last["url"])
    if not thumb and vid:
        thumb = f"https://i.ytimg.com/vi/{vid}/hqdefault.jpg"

    dur = entry.get("duration")
    dur_sec = int(float(dur)) if isinstance(dur, (int, float)) and dur > 0 else None
    return {
        "title": str(entry.get("title") or "YouTube Video").strip(),
        "url": url,
        "channel": str(entry.get("channel") or entry.get("uploader") or "YouTube").strip(),
        "duration_sec": dur_sec,
        "thumbnail": thumb,
        "source_kind": "youtube_external",
        "gdrive_file_id": None,
        "provenance": provenance,
        "provenance_label": provenance_label,
        "can_cloud_import": False,
        "recommended_slice": None,
    }


TIKTOK_HANDLE_RE = re.compile(r"tiktok\.com/@([A-Za-z0-9_.]{2,24})", re.I)


def _extract_brand_tiktok_handles(detail: dict[str, Any], requirements: dict[str, Any]) -> list[str]:
    handles: list[str] = []
    seen: set[str] = set()
    ignore = {
        "fyp",
        "viral",
        "tiktok",
        "foryou",
        "foryoupage",
        "contentrewards",
        "ad",
        "clips",
        "clipping",
        "unknown",
    }

    def add_handle(raw: str) -> None:
        cleaned = raw.strip().lstrip("@").strip(".,;:!?/()[]\"'").lower()
        if not cleaned or cleaned in ignore or cleaned in seen:
            return
        if not re.match(r"^[a-z0-9_.]{2,24}$", cleaned):
            return
        seen.add(cleaned)
        handles.append(cleaned)

    for h in requirements.get("required_mentions") or []:
        add_handle(str(h))
    for h in requirements.get("observed_clip_mentions") or []:
        add_handle(str(h))

    url_sources: list[str] = []
    for ref in detail.get("reference_materials") or []:
        if isinstance(ref, dict) and ref.get("url"):
            url_sources.append(str(ref["url"]))
    for lnk in requirements.get("source_links") or []:
        if isinstance(lnk, dict) and lnk.get("url"):
            url_sources.append(str(lnk["url"]))
    url_sources.append(str(detail.get("description") or ""))
    for text in url_sources:
        for m in TIKTOK_HANDLE_RE.finditer(text):
            add_handle(m.group(1))

    if not handles:
        brand = str(detail.get("brand") or "").strip()
        b_low = brand.lower()
        if brand and b_low not in AGENCY_BRANDS and "clipping" not in b_low and "agency" not in b_low:
            slug = re.sub(r"[^a-z0-9_.]", "", b_low)
            if len(slug) >= 3:
                add_handle(slug)

    return handles[:3]


def _has_video_stream(entry: dict[str, Any]) -> bool:
    vcodec = str(entry.get("vcodec") or "").strip().lower()
    if vcodec not in ("", "none"):
        return True
    for fmt in entry.get("formats") or []:
        if isinstance(fmt, dict):
            fv = str(fmt.get("vcodec") or "").strip().lower()
            if fv not in ("", "none"):
                return True
    return False


def _ytdlp_tiktok_profile_videos(handle: str, limit: int = 10) -> list[dict[str, Any]]:
    cmd = [
        "yt-dlp",
        "--no-warnings",
        "--js-runtimes",
        "node",
        "--playlist-end",
        str(limit),
        "-J",
        f"https://www.tiktok.com/@{handle}",
    ]
    res = subprocess.run(cmd, capture_output=True, text=True, timeout=22)
    if res.returncode != 0 or not res.stdout:
        return []
    try:
        data = json.loads(res.stdout)
    except Exception:
        return []
    if isinstance(data, dict) and isinstance(data.get("entries"), list):
        return [e for e in data["entries"] if isinstance(e, dict)]
    if isinstance(data, dict) and data.get("id"):
        return [data]
    return []


def _ytdlp_probe_single_url(url: str) -> dict[str, Any] | None:
    cmd = [
        "yt-dlp",
        "--no-warnings",
        "--no-playlist",
        "--js-runtimes",
        "node",
        "-J",
        url,
    ]
    try:
        res = subprocess.run(cmd, capture_output=True, text=True, timeout=14)
    except Exception:
        return None
    if res.returncode != 0 or not res.stdout:
        return None
    try:
        data = json.loads(res.stdout)
        return data if isinstance(data, dict) else None
    except Exception:
        return None


def _normalize_tiktok_entry(entry: dict[str, Any], handle: str) -> dict[str, Any] | None:
    if not _has_video_stream(entry):
        return None

    vid = str(entry.get("id") or "").strip()
    url = str(entry.get("webpage_url") or "").strip()
    if not url.startswith("http"):
        if vid and handle:
            url = f"https://www.tiktok.com/@{handle}/video/{vid}"
        else:
            url = str(entry.get("url") or "").strip()
    if not url.startswith("http"):
        return None
    low = url.lower()
    if "/photo/" in low:
        return None
    if not vid:
        m = re.search(r"/video/(\d+)", url)
        vid = m.group(1) if m else ""
    if not vid and "/video/" not in low:
        return None

    dur = entry.get("duration")
    dur_sec = int(float(dur)) if isinstance(dur, (int, float)) and dur > 0 else None
    if dur_sec is not None and dur_sec < 5:
        return None

    thumb = str(entry.get("thumbnail") or "").strip()
    thumbs = entry.get("thumbnails")
    if not thumb and isinstance(thumbs, list) and thumbs:
        for t in reversed(thumbs):
            if isinstance(t, dict) and t.get("url"):
                thumb = str(t["url"])
                break

    raw_title = str(entry.get("title") or entry.get("description") or f"@{handle} TikTok Video").strip()
    title = re.sub(r"\s+", " ", raw_title)
    if len(title) > 120:
        title = title[:117].rstrip() + "..."

    return {
        "title": title,
        "url": url,
        "channel": f"@{handle} (Official Brand TikTok)" if handle else str(entry.get("uploader") or "TikTok"),
        "duration_sec": dur_sec,
        "thumbnail": thumb,
        "source_kind": "direct_import",
        "gdrive_file_id": None,
        "provenance": "official_tiktok",
        "provenance_label": f"Official Brand TikTok (@{handle}) — 1-Click Clip Ready",
        "can_cloud_import": True,
        "recommended_slice": None,
    }


async def _crawl_portal_links(portal_url: str) -> list[str]:
    host = (urlparse(portal_url).hostname or "").lower()
    if host in SKIP_PORTAL_HOSTS:
        return []
    try:
        async with httpx.AsyncClient(timeout=6.0, follow_redirects=True) as client:
            resp = await client.get(portal_url, headers={"User-Agent": "ContentRewardsStudio/1.0"})
            if resp.status_code != 200 or "text/html" not in (resp.headers.get("content-type") or "").lower():
                return []
            html = resp.text
    except Exception:
        return []

    found: list[str] = []
    seen: set[str] = set()
    for m in HTML_URL_RE.finditer(html):
        u = m.group(0).rstrip(".,;:!?\"'")
        low = u.lower()
        if u in seen:
            continue
        if any(
            pat in low
            for pat in (
                "drive.google.com/",
                "twitch.tv/videos/",
                "kick.com/",
                "dropbox.com/",
                "youtube.com/watch",
                "youtu.be/",
                "youtube.com/@",
                "youtube.com/playlist",
                "frame.io/",
            )
        ) or _is_direct_video_asset_url(u):
            seen.add(u)
            found.append(u)
    return found


async def discover_campaign_sources(
    detail: dict[str, Any],
    requirements: dict[str, Any],
    custom_query: str = "",
) -> dict[str, Any]:
    candidates: list[dict[str, Any]] = []
    seen_keys: set[str] = set()

    def add_candidate(item: dict[str, Any]) -> None:
        key = str(item.get("gdrive_file_id") or item.get("url") or "").strip()
        if not key or key in seen_keys:
            return
        seen_keys.add(key)
        candidates.append(item)

    # Layer 1: Collect official reference_materials + public source_links + crawl brief portals
    seed_urls: list[str] = []
    for ref in detail.get("reference_materials") or []:
        if isinstance(ref, dict) and ref.get("url"):
            seed_urls.append(str(ref["url"]).strip())
    for lnk in requirements.get("source_links") or []:
        if isinstance(lnk, dict) and lnk.get("url"):
            seed_urls.append(str(lnk["url"]).strip())

    # Crawl any external brief portals (like reachclipping.com/Jynxzi) concurrently
    portal_urls = [u for u in seed_urls if (urlparse(u).hostname or "").lower() not in SKIP_PORTAL_HOSTS and not _is_direct_video_asset_url(u)]
    if portal_urls:
        crawled_lists = await asyncio.gather(*(_crawl_portal_links(u) for u in portal_urls[:4]), return_exceptions=True)
        for res in crawled_lists:
            if isinstance(res, list):
                for cu in res:
                    if cu not in seed_urls:
                        seed_urls.append(cu)

    for raw_url in seed_urls:
        low = raw_url.lower()
        if "drive.google.com" in low:
            try:
                kind, gid = extract_gdrive_id(raw_url)
            except Exception:
                continue
            if kind == "folder":
                try:
                    listed = await asyncio.to_thread(list_gdrive_folder, gid)
                    for f in listed.get("items") or []:
                        if f.get("is_video") and f.get("id"):
                            add_candidate(
                                {
                                    "title": f.get("name") or "Drive Video",
                                    "url": f"https://drive.google.com/file/d/{f['id']}/view",
                                    "channel": "Google Drive Asset",
                                    "duration_sec": None,
                                    "thumbnail": "",
                                    "source_kind": "gdrive_file",
                                    "gdrive_file_id": f["id"],
                                    "provenance": "official_asset",
                                    "provenance_label": "Official Drive Video",
                                    "can_cloud_import": True,
                                    "recommended_slice": None,
                                }
                            )
                except Exception:
                    pass
                add_candidate(
                    {
                        "title": "Official Campaign Google Drive Folder",
                        "url": raw_url,
                        "channel": "Google Drive",
                        "duration_sec": None,
                        "thumbnail": "",
                        "source_kind": "gdrive_folder",
                        "gdrive_file_id": gid,
                        "provenance": "official_asset",
                        "provenance_label": "Official Drive Folder",
                        "can_cloud_import": False,
                        "recommended_slice": None,
                    }
                )
            elif kind == "file":
                add_candidate(
                    {
                        "title": f"Official Drive Asset ({gid[:8]})",
                        "url": raw_url,
                        "channel": "Google Drive",
                        "duration_sec": None,
                        "thumbnail": "",
                        "source_kind": "gdrive_file",
                        "gdrive_file_id": gid,
                        "provenance": "official_asset",
                        "provenance_label": "Official Drive Video",
                        "can_cloud_import": True,
                        "recommended_slice": None,
                    }
                )
        elif _is_direct_video_asset_url(raw_url):
            is_vod = "twitch.tv/videos/" in low or "kick.com/" in low
            host_label = urlparse(raw_url).hostname or "Video Asset"
            add_candidate(
                {
                    "title": f"Official VOD / Footage ({host_label})",
                    "url": raw_url,
                    "channel": host_label,
                    "duration_sec": None,
                    "thumbnail": str(detail.get("banner") or ""),
                    "source_kind": "direct_import",
                    "gdrive_file_id": None,
                    "provenance": "official_asset",
                    "provenance_label": "Official Stream / VOD" if is_vod else "Official Campaign Footage",
                    "can_cloud_import": True,
                    "recommended_slice": {"start_sec": 60, "end_sec": 120, "label": "Import 60s VOD Slice"}
                    if is_vod
                    else None,
                }
            )
        elif "tiktok.com/" in low and "/video/" in low and "/photo/" not in low:
            m_handle = TIKTOK_HANDLE_RE.search(raw_url)
            t_handle = m_handle.group(1) if m_handle else "brand"
            add_candidate(
                {
                    "title": f"Official Brand TikTok (@{t_handle})",
                    "url": raw_url,
                    "channel": f"@{t_handle} (Official Brand TikTok)",
                    "duration_sec": None,
                    "thumbnail": str(detail.get("banner") or ""),
                    "source_kind": "direct_import",
                    "gdrive_file_id": None,
                    "provenance": "official_tiktok",
                    "provenance_label": f"Official Brand TikTok (@{t_handle}) — 1-Click Clip Ready",
                    "can_cloud_import": True,
                    "recommended_slice": None,
                }
            )
        elif _is_youtube_url(raw_url):
            target = raw_url
            if _is_youtube_collection(raw_url) and "/videos" not in low and "/streams" not in low and "playlist" not in low:
                target = raw_url.rstrip("/") + "/videos"
            entries = await asyncio.to_thread(_ytdlp_flat_playlist, target, 4)
            for ent in entries:
                norm = _normalize_yt_entry(
                    ent,
                    provenance="official_channel",
                    provenance_label="Official YouTube Source (Download Locally -> Upload MP4)",
                )
                if norm:
                    add_candidate(norm)

    # Layer 1B: Official Brand TikTok @handle videos (verified real MP4 streams via yt-dlp)
    tiktok_handles = _extract_brand_tiktok_handles(detail, requirements)
    min_dur = int((requirements.get("duration_bounds_sec") or {}).get("min", 8))
    if tiktok_handles and not custom_query.strip():
        tt_results = await asyncio.gather(
            *(asyncio.to_thread(_ytdlp_tiktok_profile_videos, h, 10) for h in tiktok_handles[:2]),
            return_exceptions=True,
        )
        for handle, res in zip(tiktok_handles[:2], tt_results):
            if not isinstance(res, list):
                continue
            valid_tt: list[dict[str, Any]] = []
            for ent in res:
                norm = _normalize_tiktok_entry(ent, handle)
                if norm:
                    valid_tt.append(norm)
            valid_tt = [
                item
                for _, item in sorted(
                    enumerate(valid_tt),
                    key=lambda pair: (0 if (pair[1].get("duration_sec") or 0) >= min_dur else 1, pair[0]),
                )
            ]
            for norm in valid_tt[:4]:
                add_candidate(norm)

    # Layer 1C: Approved Campaign Clips on Content Rewards CDN or verified TikTok post_url (1-click cloud importable)
    ref_items: list[tuple[dict[str, Any], str, bool]] = []
    probe_indices: list[int] = []
    probe_urls: list[str] = []
    for clip in detail.get("top_clips") or []:
        if not isinstance(clip, dict):
            continue
        vurl = str(clip.get("video_url") or "").strip()
        purl = str(clip.get("post_url") or "").strip()
        if vurl.startswith("http"):
            ref_items.append((clip, vurl, False))
        elif purl.startswith("http") and "tiktok.com/" in purl.lower() and "/video/" in purl.lower() and "/photo/" not in purl.lower():
            probe_indices.append(len(ref_items))
            probe_urls.append(purl)
            ref_items.append((clip, purl, True))

    probed_map: dict[int, dict[str, Any] | None] = {}
    if probe_urls:
        probe_results = await asyncio.gather(
            *(asyncio.to_thread(_ytdlp_probe_single_url, u) for u in probe_urls[:4]),
            return_exceptions=True,
        )
        for ref_idx, pres in zip(probe_indices[:4], probe_results):
            probed_map[ref_idx] = pres if isinstance(pres, dict) else None

    added_refs = 0
    for ref_idx, (clip, import_url, is_tiktok_ref) in enumerate(ref_items):
        probed_info: dict[str, Any] | None = None
        if is_tiktok_ref:
            probed_info = probed_map.get(ref_idx)
            if not probed_info or not _has_video_stream(probed_info):
                continue

        views = int(clip.get("views") or 0)
        uname = str(clip.get("username") or "creator").strip()
        ctitle = str(clip.get("title") or "").strip() or f"Approved Clip by @{uname}"
        if len(ctitle) > 105:
            ctitle = ctitle[:102].rstrip() + "..."
        dur_val = probed_info.get("duration") if probed_info else None
        dur_sec = int(float(dur_val)) if isinstance(dur_val, (int, float)) and dur_val > 0 else None
        thumb = str(clip.get("thumbnail_url") or (probed_info.get("thumbnail") if probed_info else "") or "").strip()
        add_candidate(
            {
                "title": f"{ctitle} ({views:,} views)",
                "url": import_url,
                "channel": f"@{uname} ({str(clip.get('platform') or 'clip').upper()})",
                "duration_sec": dur_sec,
                "thumbnail": thumb,
                "source_kind": "direct_import",
                "gdrive_file_id": None,
                "provenance": "reference_example",
                "provenance_label": (
                    "Approved TikTok Reference (1-Click Remix / Style Study)"
                    if is_tiktok_ref
                    else "Approved CDN Reference (1-Click Import / Style Study)"
                ),
                "can_cloud_import": True,
                "recommended_slice": None,
            }
        )
        added_refs += 1
        if added_refs >= 3:
            break

    # Layer 2: Smart YouTube Creator / Brand Video Discovery
    query = custom_query.strip() or build_campaign_search_query(detail)
    official_count = len(
        [c for c in candidates if c["provenance"] in ("official_asset", "official_tiktok", "official_channel")]
    )
    if query and (custom_query.strip() or official_count < 4):
        search_entries = await asyncio.to_thread(_ytdlp_flat_playlist, f"ytsearch6:{query}", 6)
        added_yt = 0
        for ent in search_entries:
            dur = ent.get("duration")
            if isinstance(dur, (int, float)) and 0 < dur < 35:
                continue
            norm = _normalize_yt_entry(
                ent,
                provenance="youtube_match",
                provenance_label="Matched YouTube Footage (Open & Upload MP4)",
            )
            if norm:
                add_candidate(norm)
                added_yt += 1
                if added_yt >= 5:
                    break

    def _sort_key(item: dict[str, Any]) -> int:
        prov = str(item.get("provenance") or "")
        kind = str(item.get("source_kind") or "")
        can_imp = bool(item.get("can_cloud_import"))
        if prov == "official_asset" and can_imp:
            return 0
        if prov == "official_tiktok" and can_imp:
            return 1
        if kind == "gdrive_folder":
            return 2
        if prov == "reference_example" and can_imp:
            return 3
        return 4

    candidates = [item for _, item in sorted(enumerate(candidates), key=lambda pair: (_sort_key(pair[1]), pair[0]))]

    brief_counts = detail.get("brief_counts") or {}
    locked_refs = int(brief_counts.get("references") or 0)
    locked_rules = int(brief_counts.get("contentRules") or 0) + int(brief_counts.get("creatorRequirements") or 0)

    return {
        "query_used": query,
        "locked_references_count": locked_refs,
        "locked_rules_count": locked_rules,
        "has_cr_token": bool(detail.get("has_cr_token")),
        "has_official_assets": any(
            c["provenance"] in ("official_asset", "official_tiktok", "official_channel") for c in candidates
        ),
        "cloud_importable_count": sum(1 for c in candidates if c.get("can_cloud_import")),
        "candidates": candidates,
    }


async def join_campaign_with_token(campaign_id: str) -> dict[str, Any]:
    token = os.environ.get("CONTENT_REWARDS_TOKEN", "").strip()
    if not token:
        raise ValueError(
            "CONTENT_REWARDS_TOKEN is not set. Add your Content Rewards Bearer token or join on contentrewards.com and paste the Google Drive link."
        )
    url = f"https://contentrewards.com/api/campaign/campaigns/{campaign_id}/join"
    async with httpx.AsyncClient(timeout=20.0, follow_redirects=True) as client:
        resp = await client.post(
            url,
            headers={"User-Agent": "ContentRewardsStudio/1.0", "Authorization": f"Bearer {token}"},
        )
    if resp.status_code >= 400:
        raise RuntimeError(f"Content Rewards join API returned {resp.status_code}: {resp.text[:250]}")
    try:
        return resp.json()
    except Exception:
        return {"ok": True}
