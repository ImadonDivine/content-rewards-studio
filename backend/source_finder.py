from __future__ import annotations

import asyncio
import html
import json
import os
import re
import subprocess
from typing import Any
from urllib.parse import parse_qs, unquote, urlparse

import httpx

from .ingestor import (
    BROWSER_UA,
    RAW_ID_RE,
    MediaIngestError,
    _is_dropbox_file_url,
    _is_dropbox_folder_url,
    _normalize_dropbox_url,
    _validate_public_url,
    download_gdrive_file,
    extract_gdrive_id,
    ingest_video_url,
    list_gdrive_folder,
)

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


GOOGLE_DOC_ID_RE = re.compile(r"docs\.google\.com/document/d/([a-zA-Z0-9_-]{10,})", re.I)
HREF_ATTR_RE = re.compile(r'href=["\']([^"\']+)["\']', re.I)


def _unwrap_google_redirect(url: str) -> str:
    clean = html.unescape((url or "").strip())
    parsed = urlparse(clean)
    if (parsed.hostname or "").lower().endswith("google.com") and parsed.path == "/url":
        qs = parse_qs(parsed.query)
        target = (qs.get("q") or qs.get("url") or [""])[0]
        if target.startswith(("http://", "https://")):
            return unquote(target)
    return clean


def _is_relevant_ref_url(u: str) -> bool:
    low = u.lower()
    if any(
        pat in low
        for pat in (
            "drive.google.com/",
            "docs.google.com/document/d/",
            "twitch.tv/",
            "kick.com/",
            "dropbox.com/",
            "youtube.com/watch",
            "youtu.be/",
            "youtube.com/@",
            "youtube.com/playlist",
            "youtube.com/channel/",
            "tiktok.com/",
            "instagram.com/reel/",
            "instagram.com/p/",
            "vimeo.com/",
            "loom.com/share/",
            "frame.io/",
        )
    ):
        return True
    return _is_direct_video_asset_url(u)


def _extract_relevant_urls_from_html(page_html: str) -> list[str]:
    raw_matches: list[str] = []
    for hm in HREF_ATTR_RE.finditer(page_html):
        raw_matches.append(hm.group(1))
    for tm in HTML_URL_RE.finditer(page_html):
        raw_matches.append(tm.group(0))

    found: list[str] = []
    seen: set[str] = set()
    for raw in raw_matches:
        u = _unwrap_google_redirect(raw).rstrip(".,;:!?\"')\\")
        if not u.startswith(("http://", "https://")):
            continue
        if u in seen:
            continue
        if _is_relevant_ref_url(u):
            seen.add(u)
            found.append(u)
    return found


async def _async_ssrf_request_hook(request: httpx.Request) -> None:
    _validate_public_url(str(request.url))


async def _fetch_google_doc(doc_url: str) -> tuple[str, list[str]]:
    m = GOOGLE_DOC_ID_RE.search(doc_url)
    if not m:
        return "", []
    doc_id = m.group(1)
    html_url = f"https://docs.google.com/document/d/{doc_id}/export?format=html"
    txt_url = f"https://docs.google.com/document/d/{doc_id}/export?format=txt"

    _validate_public_url(doc_url)
    extracted_urls: list[str] = []
    plain_text = ""

    try:
        async with httpx.AsyncClient(
            timeout=15.0,
            follow_redirects=True,
            headers={"User-Agent": BROWSER_UA},
            event_hooks={"request": [_async_ssrf_request_hook]},
        ) as client:
            html_res, txt_res = await asyncio.gather(
                client.get(html_url),
                client.get(txt_url),
                return_exceptions=True,
            )
            if isinstance(html_res, httpx.Response) and html_res.status_code == 200:
                extracted_urls = _extract_relevant_urls_from_html(html_res.text)
            if isinstance(txt_res, httpx.Response) and txt_res.status_code == 200:
                plain_text = (txt_res.text or "").strip().lstrip("\ufeff")
                if len(plain_text) > 6000:
                    plain_text = plain_text[:6000].rstrip() + "..."
                for u in _extract_relevant_urls_from_html(plain_text):
                    if u not in extracted_urls:
                        extracted_urls.append(u)
    except Exception:
        return "", []
    return plain_text, extracted_urls


async def _crawl_portal_links(portal_url: str) -> list[str]:
    try:
        clean = _validate_public_url(portal_url)
    except MediaIngestError:
        return []
    host = (urlparse(clean).hostname or "").lower()
    if host in SKIP_PORTAL_HOSTS:
        return []
    try:
        async with httpx.AsyncClient(
            timeout=10.0,
            follow_redirects=True,
            headers={"User-Agent": BROWSER_UA},
            event_hooks={"request": [_async_ssrf_request_hook]},
        ) as client:
            resp = await client.get(clean)
            if resp.status_code != 200 or "text/html" not in (resp.headers.get("content-type") or "").lower():
                return []
            page_html = resp.text
    except Exception:
        return []

    return _extract_relevant_urls_from_html(page_html)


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


RAW_URL_EXTRACT_RE = re.compile(r"https?://[^\s\)\]>\"']+")
TWITCH_CHANNEL_RE = re.compile(r"https?://(?:www\.)?twitch\.tv/([A-Za-z0-9_]{2,32})/?(?:$|[?#])", re.I)
KICK_CHANNEL_RE = re.compile(r"https?://(?:www\.)?kick\.com/([A-Za-z0-9_]{2,32})/?(?:$|[?#])", re.I)
DIRECT_SOCIAL_VIDEO_HOSTS = (
    "instagram.com",
    "vimeo.com",
    "loom.com",
    "x.com",
    "twitter.com",
)


def _extract_input_urls(raw_input: str) -> list[str]:
    text = (raw_input or "").strip()
    if not text:
        return []
    found: list[str] = []
    seen: set[str] = set()
    for m in RAW_URL_EXTRACT_RE.finditer(text):
        u = m.group(0).rstrip(".,;:!?\"')\\")
        if u and u not in seen:
            seen.add(u)
            found.append(u)
    if not found and RAW_ID_RE.match(text):
        found.append(f"https://drive.google.com/open?id={text}")
    return found


def _ref_url_priority(url: str) -> int:
    low = url.lower()
    if "drive.google.com/" in low:
        return 0
    if "dropbox.com/" in low or _is_direct_video_asset_url(url):
        return 1
    if "tiktok.com/" in low:
        return 2
    if "twitch.tv/videos/" in low or ("kick.com/" in low and "/video" in low):
        return 3
    if "docs.google.com/document/d/" in low:
        return 4
    if "youtube.com/" in low or "youtu.be/" in low:
        return 5
    return 6


async def resolve_reference_link(
    raw_input: str,
    campaign_id: str | None,
    auto_download: bool = True,
) -> dict[str, Any]:
    initial_urls = _extract_input_urls(raw_input)
    if not initial_urls:
        raise MediaIngestError(
            "Paste a valid reference link (Google Drive folder/file, Google Doc, Dropbox, TikTok, Twitch/Kick, or MP4 URL)."
        )

    valid_initial: list[str] = []
    last_validation_err: MediaIngestError | None = None
    for u in initial_urls:
        try:
            valid_initial.append(_validate_public_url(u))
        except MediaIngestError as exc:
            last_validation_err = exc
    if not valid_initial:
        raise last_validation_err or MediaIngestError("No publicly accessible URL found.")

    queue: list[str] = list(valid_initial)
    visited: set[str] = set()
    candidates: list[dict[str, Any]] = []
    seen_keys: set[str] = set()
    brief_parts: list[str] = []
    extracted_urls: list[str] = []
    title_hint = ""
    warnings: list[str] = []
    portals_crawled = 0
    docs_fetched = 0
    twitch_channels_probed = 0
    primary_drive_error: MediaIngestError | None = None

    def add_candidate(item: dict[str, Any]) -> None:
        key = str(item.get("gdrive_file_id") or item.get("url") or "").strip()
        if not key or key in seen_keys:
            return
        seen_keys.add(key)
        candidates.append(item)

    def add_drive_items(listed: dict[str, Any], folder_label: str = "") -> tuple[int, list[dict[str, Any]]]:
        added_videos = 0
        subfolders: list[dict[str, Any]] = []
        for it in listed.get("items") or []:
            fid = str(it.get("id") or "").strip()
            if not fid:
                continue
            if it.get("is_folder"):
                subfolders.append(it)
            elif it.get("is_video"):
                add_candidate(
                    {
                        "title": str(it.get("name") or f"Drive Video ({fid[:8]})"),
                        "url": str(it.get("url") or f"https://drive.google.com/file/d/{fid}/view"),
                        "channel": folder_label or "Google Drive Reference",
                        "duration_sec": None,
                        "thumbnail": str(it.get("thumbnail") or ""),
                        "source_kind": "gdrive_file",
                        "gdrive_file_id": fid,
                        "provenance": "shared_reference",
                        "provenance_label": "Shared Drive Reference — 1-Click Clip Ready",
                        "can_cloud_import": True,
                        "recommended_slice": None,
                    }
                )
                added_videos += 1
        return added_videos, subfolders

    def enqueue_many(urls: list[str], limit: int = 20) -> None:
        ordered = sorted(urls, key=_ref_url_priority)
        added = 0
        for u in ordered:
            if u in visited or u in queue:
                continue
            try:
                _validate_public_url(u)
            except MediaIngestError:
                continue
            if u not in extracted_urls:
                extracted_urls.append(u)
            queue.append(u)
            added += 1
            if added >= limit:
                break

    while queue and len(visited) < 28:
        cur = queue.pop(0)
        if cur in visited:
            continue
        visited.add(cur)

        try:
            clean_url = _validate_public_url(cur)
        except MediaIngestError:
            continue

        parsed = urlparse(clean_url)
        host = (parsed.hostname or "").lower()
        low = clean_url.lower()

        # 1. Google Drive folder / file / open?id=...
        if "drive.google.com" in host or (host == "docs.google.com" and "/file/d/" in low):
            try:
                kind, gid = extract_gdrive_id(clean_url)
            except MediaIngestError as exc:
                warnings.append(str(exc))
                if len(valid_initial) == 1:
                    primary_drive_error = exc
                continue

            if kind == "file":
                display = f"Shared Drive Video ({gid[:8]})"
                thumb = ""
                is_vid = True
                try:
                    info = await asyncio.to_thread(list_gdrive_folder, clean_url)
                    items = info.get("items") or []
                    if items:
                        display = str(items[0].get("name") or display)
                        is_vid = bool(items[0].get("is_video", True))
                except MediaIngestError as exc:
                    warnings.append(str(exc))
                    if len(valid_initial) == 1:
                        primary_drive_error = exc
                    continue

                if not is_vid:
                    warnings.append(f"'{display}' on Google Drive is not a video file.")
                    continue
                if not title_hint:
                    title_hint = display
                add_candidate(
                    {
                        "title": display,
                        "url": clean_url,
                        "channel": "Google Drive Reference",
                        "duration_sec": None,
                        "thumbnail": thumb,
                        "source_kind": "gdrive_file",
                        "gdrive_file_id": gid,
                        "provenance": "shared_reference",
                        "provenance_label": "Shared Drive Reference — 1-Click Clip Ready",
                        "can_cloud_import": True,
                        "recommended_slice": None,
                    }
                )
            else:
                try:
                    listed = await asyncio.to_thread(list_gdrive_folder, clean_url)
                except MediaIngestError as exc:
                    warnings.append(str(exc))
                    if len(valid_initial) == 1:
                        primary_drive_error = exc
                    continue

                if listed.get("kind") == "file":
                    items = listed.get("items") or []
                    if items:
                        it = items[0]
                        if it.get("is_video", True):
                            if not title_hint:
                                title_hint = str(it.get("name") or "")
                            add_candidate(
                                {
                                    "title": str(it.get("name") or f"Shared Drive Video ({gid[:8]})"),
                                    "url": clean_url,
                                    "channel": "Google Drive Reference",
                                    "duration_sec": None,
                                    "thumbnail": "",
                                    "source_kind": "gdrive_file",
                                    "gdrive_file_id": gid,
                                    "provenance": "shared_reference",
                                    "provenance_label": "Shared Drive Reference — 1-Click Clip Ready",
                                    "can_cloud_import": True,
                                    "recommended_slice": None,
                                }
                            )
                        else:
                            warnings.append(f"'{it.get('name')}' on Google Drive is not a video file.")
                else:
                    folder_title = str(listed.get("title") or "Google Drive Folder")
                    if not title_hint:
                        title_hint = folder_title
                    added_vids, subfolders = add_drive_items(listed, folder_label=folder_title)
                    remaining_subfolders = list(subfolders)
                    if added_vids == 0 and subfolders:
                        inspected = subfolders[:3]
                        remaining_subfolders = subfolders[3:]
                        sub_results = await asyncio.gather(
                            *(
                                asyncio.to_thread(
                                    list_gdrive_folder,
                                    f"https://drive.google.com/drive/folders/{sf['id']}",
                                )
                                for sf in inspected
                            ),
                            return_exceptions=True,
                        )
                        for sf, sres in zip(inspected, sub_results):
                            if isinstance(sres, dict):
                                sub_name = str(sres.get("title") or sf.get("name") or "Subfolder")
                                sv_count, nested_subs = add_drive_items(sres, folder_label=sub_name)
                                if sv_count == 0:
                                    remaining_subfolders.append(sf)
                                remaining_subfolders.extend(nested_subs)
                            else:
                                remaining_subfolders.append(sf)

                    for sf in remaining_subfolders:
                        sfid = str(sf.get("id") or "").strip()
                        if not sfid:
                            continue
                        add_candidate(
                            {
                                "title": str(sf.get("name") or "Drive Subfolder"),
                                "url": str(sf.get("url") or f"https://drive.google.com/drive/folders/{sfid}"),
                                "channel": folder_title,
                                "duration_sec": None,
                                "thumbnail": "",
                                "source_kind": "gdrive_folder",
                                "gdrive_file_id": sfid,
                                "provenance": "shared_reference",
                                "provenance_label": "Drive Folder — Click to Browse",
                                "can_cloud_import": False,
                                "recommended_slice": None,
                            }
                        )
            continue

        # 2. Google Doc brief
        if GOOGLE_DOC_ID_RE.search(clean_url):
            if docs_fetched >= 2:
                continue
            docs_fetched += 1
            doc_text, doc_urls = await _fetch_google_doc(clean_url)
            if doc_text:
                brief_parts.append(doc_text)
            if doc_urls:
                enqueue_many(doc_urls, limit=18)
                if not title_hint:
                    title_hint = "Google Doc Reference Brief"
            else:
                warnings.append("Google Doc was readable but contained no video links (or requires sign-in).")
            continue

        # 3. Dropbox folder warning or single-file / direct video URL
        if _is_dropbox_folder_url(clean_url):
            warnings.append(
                "Dropbox folder links can't be listed automatically — open the folder in Dropbox, copy the share link for a single video file, and paste it here."
            )
            continue

        db_norm = _normalize_dropbox_url(clean_url)
        is_dropbox_file = _is_dropbox_file_url(clean_url)
        if is_dropbox_file or (
            parsed.path.lower().endswith((".mp4", ".mov", ".webm", ".m4v"))
            or "cdn.contentrewards.com" in host
            or "crusercontent.com" in host
            or host.endswith(".r2.dev")
        ):
            name_part = unquote(parsed.path.rstrip("/").split("/")[-1] or "Shared Video")
            if len(name_part) > 90:
                name_part = name_part[:87].rstrip() + "..."
            if not title_hint:
                title_hint = name_part
            add_candidate(
                {
                    "title": name_part if name_part and "." in name_part else f"Shared Video ({host})",
                    "url": db_norm,
                    "channel": "Dropbox Reference" if is_dropbox_file else host,
                    "duration_sec": None,
                    "thumbnail": "",
                    "source_kind": "direct_import",
                    "gdrive_file_id": None,
                    "provenance": "shared_reference",
                    "provenance_label": (
                        "Shared Dropbox Video — 1-Click Clip Ready"
                        if is_dropbox_file
                        else "Direct Video Asset — 1-Click Clip Ready"
                    ),
                    "can_cloud_import": True,
                    "recommended_slice": None,
                }
            )
            continue

        # 4. TikTok video or @handle profile
        if "tiktok.com" in host:
            if "/video/" in low and "/photo/" not in low:
                m_h = TIKTOK_HANDLE_RE.search(clean_url)
                t_handle = m_h.group(1) if m_h else "tiktok"
                add_candidate(
                    {
                        "title": f"Shared TikTok Video (@{t_handle})",
                        "url": clean_url,
                        "channel": f"@{t_handle}",
                        "duration_sec": None,
                        "thumbnail": "",
                        "source_kind": "direct_import",
                        "gdrive_file_id": None,
                        "provenance": "shared_reference",
                        "provenance_label": "Shared TikTok Video — 1-Click Clip Ready",
                        "can_cloud_import": True,
                        "recommended_slice": None,
                    }
                )
            else:
                m_h = TIKTOK_HANDLE_RE.search(clean_url)
                if m_h:
                    handle = m_h.group(1)
                    if not title_hint:
                        title_hint = f"@{handle} TikTok Videos"
                    entries = await asyncio.to_thread(_ytdlp_tiktok_profile_videos, handle, 10)
                    for ent in entries:
                        norm = _normalize_tiktok_entry(ent, handle)
                        if norm:
                            add_candidate(norm)
            continue

        # 5. Twitch / Kick VODs, clips, or channels
        if "twitch.tv" in host or "kick.com" in host:
            is_vod = "twitch.tv/videos/" in low or ("kick.com/" in low and "/video" in low)
            is_clip = "clips.twitch.tv" in host or "/clip/" in low
            if is_vod or is_clip:
                add_candidate(
                    {
                        "title": f"{'VOD' if is_vod else 'Clip'} ({host})",
                        "url": clean_url,
                        "channel": host,
                        "duration_sec": None,
                        "thumbnail": "",
                        "source_kind": "direct_import",
                        "gdrive_file_id": None,
                        "provenance": "shared_reference",
                        "provenance_label": "Stream VOD — 60s Slice Ready" if is_vod else "Stream Clip — 1-Click Clip Ready",
                        "can_cloud_import": True,
                        "recommended_slice": {"start_sec": 60, "end_sec": 120, "label": "Import 60s VOD Slice"}
                        if is_vod
                        else None,
                    }
                )
            elif twitch_channels_probed < 3:
                tm = TWITCH_CHANNEL_RE.match(clean_url)
                km = KICK_CHANNEL_RE.match(clean_url)
                if tm:
                    twitch_channels_probed += 1
                    chan = tm.group(1)
                    entries = await asyncio.to_thread(_ytdlp_flat_playlist, f"https://www.twitch.tv/{chan}/videos", 4)
                    for ent in entries:
                        vurl = str(ent.get("url") or ent.get("webpage_url") or "").strip()
                        if not vurl.startswith("http"):
                            vid = str(ent.get("id") or "").strip()
                            if vid:
                                vurl = f"https://www.twitch.tv/videos/{vid}"
                        if not vurl.startswith("http"):
                            continue
                        dur = ent.get("duration")
                        dur_sec = int(float(dur)) if isinstance(dur, (int, float)) and dur > 0 else None
                        add_candidate(
                            {
                                "title": str(ent.get("title") or f"{chan} Twitch VOD"),
                                "url": vurl,
                                "channel": f"twitch.tv/{chan}",
                                "duration_sec": dur_sec,
                                "thumbnail": str(ent.get("thumbnail") or ""),
                                "source_kind": "direct_import",
                                "gdrive_file_id": None,
                                "provenance": "shared_reference",
                                "provenance_label": "Twitch VOD — 60s Slice Ready",
                                "can_cloud_import": True,
                                "recommended_slice": {"start_sec": 60, "end_sec": 120, "label": "Import 60s VOD Slice"},
                            }
                        )
                elif km:
                    twitch_channels_probed += 1
                    chan = km.group(1)
                    entries = await asyncio.to_thread(_ytdlp_flat_playlist, f"https://kick.com/{chan}/videos", 4)
                    for ent in entries:
                        vurl = str(ent.get("url") or ent.get("webpage_url") or "").strip()
                        if not vurl.startswith("http"):
                            continue
                        dur = ent.get("duration")
                        dur_sec = int(float(dur)) if isinstance(dur, (int, float)) and dur > 0 else None
                        add_candidate(
                            {
                                "title": str(ent.get("title") or f"{chan} Kick VOD"),
                                "url": vurl,
                                "channel": f"kick.com/{chan}",
                                "duration_sec": dur_sec,
                                "thumbnail": str(ent.get("thumbnail") or ""),
                                "source_kind": "direct_import",
                                "gdrive_file_id": None,
                                "provenance": "shared_reference",
                                "provenance_label": "Kick VOD — 60s Slice Ready",
                                "can_cloud_import": True,
                                "recommended_slice": {"start_sec": 60, "end_sec": 120, "label": "Import 60s VOD Slice"},
                            }
                        )
            continue

        # 6. Instagram / Vimeo / Loom / X
        if any(host.endswith(dh) or host == dh for dh in DIRECT_SOCIAL_VIDEO_HOSTS):
            add_candidate(
                {
                    "title": f"Shared Video ({host})",
                    "url": clean_url,
                    "channel": host,
                    "duration_sec": None,
                    "thumbnail": "",
                    "source_kind": "direct_import",
                    "gdrive_file_id": None,
                    "provenance": "shared_reference",
                    "provenance_label": "Shared Video Link — 1-Click Clip Ready",
                    "can_cloud_import": True,
                    "recommended_slice": None,
                }
            )
            continue

        # 7. YouTube
        if _is_youtube_url(clean_url):
            if _is_youtube_collection(clean_url):
                target = clean_url
                if "/videos" not in low and "/streams" not in low and "playlist" not in low:
                    target = clean_url.rstrip("/") + "/videos"
                entries = await asyncio.to_thread(_ytdlp_flat_playlist, target, 6)
                for ent in entries:
                    norm = _normalize_yt_entry(
                        ent,
                        provenance="shared_reference",
                        provenance_label="Shared YouTube Source (Open & Upload MP4)",
                    )
                    if norm:
                        add_candidate(norm)
            else:
                probed = await asyncio.to_thread(_ytdlp_probe_single_url, clean_url)
                if probed:
                    norm = _normalize_yt_entry(
                        probed,
                        provenance="shared_reference",
                        provenance_label="Shared YouTube Video (Open or Upload MP4)",
                    )
                    if norm:
                        add_candidate(norm)
                else:
                    add_candidate(
                        {
                            "title": "Shared YouTube Video",
                            "url": clean_url,
                            "channel": "YouTube",
                            "duration_sec": None,
                            "thumbnail": "",
                            "source_kind": "youtube_external",
                            "gdrive_file_id": None,
                            "provenance": "shared_reference",
                            "provenance_label": "Shared YouTube Video (Open or Upload MP4)",
                            "can_cloud_import": False,
                            "recommended_slice": None,
                        }
                    )
            continue

        # 8. Generic reference portal (e.g., reachclipping.com, whop.site, Notion/Linktree)
        if host not in SKIP_PORTAL_HOSTS and portals_crawled < 3:
            portals_crawled += 1
            crawled = await _crawl_portal_links(clean_url)
            if crawled:
                enqueue_many(crawled, limit=20)
                if not title_hint:
                    title_hint = host

    if primary_drive_error and not candidates and not brief_parts:
        raise primary_drive_error

    extracted_brief_text = "\n\n".join(brief_parts).strip()
    cloud_importable = [c for c in candidates if c.get("can_cloud_import")]
    imported_source: dict[str, Any] | None = None
    mode = "collection"
    message = ""

    if auto_download and len(cloud_importable) == 1:
        sole = cloud_importable[0]
        try:
            if sole.get("source_kind") == "gdrive_file" and sole.get("gdrive_file_id"):
                gdrive_ref = str(sole.get("url") or sole["gdrive_file_id"])
                imported_source = await asyncio.to_thread(
                    download_gdrive_file,
                    gdrive_ref,
                    campaign_id,
                    str(sole.get("title") or ""),
                )
            else:
                sl = sole.get("recommended_slice") or {}
                imported_source = await asyncio.to_thread(
                    ingest_video_url,
                    str(sole["url"]),
                    campaign_id,
                    sl.get("start_sec"),
                    sl.get("end_sec"),
                )
            mode = "imported"
            message = f"Automatically fetched '{imported_source['filename']}' ({imported_source['duration_sec']}s) — ready for 1-click clipping!"
        except MediaIngestError as exc:
            warnings.append(str(exc))
            message = str(exc)
    elif auto_download and not cloud_importable and len(candidates) == 1 and _is_youtube_url(str(candidates[0].get("url") or "")):
        yt_url = str(candidates[0]["url"])
        try:
            imported_source = await asyncio.to_thread(ingest_video_url, yt_url, campaign_id)
            mode = "imported"
            message = f"Automatically fetched '{imported_source['filename']}' ({imported_source['duration_sec']}s)!"
        except MediaIngestError as exc:
            warnings.append(str(exc))
            message = str(exc)

    if not message:
        if cloud_importable:
            message = f"Found {len(cloud_importable)} cloud-ready video(s) from your reference link! Tap '\u26A1 1-Click Clip' on any video below."
        elif candidates:
            message = f"Found {len(candidates)} link(s) from your reference material."
            if warnings:
                message += f" Note: {warnings[0]}"
        elif warnings:
            message = warnings[0]
        elif extracted_brief_text:
            message = "Extracted brief text from Google Doc — no direct video links found inside."
        else:
            message = "No downloadable video links found at that URL. Try pasting the direct Google Drive folder/file or MP4 link."

    return {
        "mode": mode,
        "title": title_hint or "Shared Reference Materials",
        "message": message,
        "source": imported_source,
        "candidates": candidates,
        "extracted_brief_text": extracted_brief_text,
        "extracted_urls": extracted_urls or valid_initial,
        "warnings": warnings,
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
