from __future__ import annotations

import json
import re
import shutil
import subprocess
import uuid
from pathlib import Path
from typing import Any
from urllib.parse import urlparse

import httpx

from .db import DATA_DIR, SOURCES_DIR, insert_source

GDRIVE_BIN = "/opt/antigravity/plugins/gdrive/skills/gdrive/scripts/gdrive"
if not Path(GDRIVE_BIN).exists():
    GDRIVE_BIN = "gdrive"

FOLDER_ID_RE = re.compile(r"/folders/([a-zA-Z0-9_-]{10,})")
FILE_ID_RE = re.compile(r"(?:/file/d/|/d/|[?&]id=)([a-zA-Z0-9_-]{10,})")
RAW_ID_RE = re.compile(r"^[a-zA-Z0-9_-]{15,}$")

VIDEO_EXTS = {".mp4", ".mov", ".mkv", ".webm", ".m4v", ".avi"}


class MediaIngestError(RuntimeError):
    """Raised when downloading, probing, or parsing source footage fails."""


def probe_media(filepath: str | Path) -> dict[str, Any]:
    cmd = [
        "ffprobe",
        "-v",
        "error",
        "-show_entries",
        "format=duration",
        "-show_entries",
        "stream=width,height,codec_type,codec_name",
        "-of",
        "json",
        str(filepath),
    ]
    res = subprocess.run(cmd, capture_output=True, text=True, timeout=30)
    if res.returncode != 0:
        raise MediaIngestError(f"ffprobe failed: {res.stderr.strip()}")
    data = json.loads(res.stdout or "{}")
    fmt = data.get("format") or {}
    streams = data.get("streams") or []
    width, height = 0, 0
    vcodec = ""
    has_audio = False
    for st in streams:
        if st.get("codec_type") == "video" and width == 0:
            width = int(st.get("width") or 0)
            height = int(st.get("height") or 0)
            vcodec = str(st.get("codec_name") or "")
        elif st.get("codec_type") == "audio":
            has_audio = True
    duration = float(fmt.get("duration") or 0.0)
    if width <= 0 or height <= 0 or duration <= 0:
        raise MediaIngestError("File does not contain a valid video stream.")
    return {
        "duration_sec": round(duration, 2),
        "width": width,
        "height": height,
        "vcodec": vcodec,
        "has_audio": has_audio,
    }


def _safe_filename(name: str, default_ext: str = ".mp4") -> str:
    clean = re.sub(r"[^A-Za-z0-9._-]+", "_", name).strip("._")
    if not clean:
        clean = f"clip{default_ext}"
    if "." not in clean:
        clean += default_ext
    return clean[:120]


def ingest_upload(file_obj: Any, original_filename: str, campaign_id: str | None) -> dict[str, Any]:
    SOURCES_DIR.mkdir(parents=True, exist_ok=True)
    source_id = str(uuid.uuid4())[:12]
    safe_name = _safe_filename(original_filename)
    dest = SOURCES_DIR / f"{source_id}_{safe_name}"
    try:
        with dest.open("wb") as out:
            shutil.copyfileobj(file_obj, out)
        meta = probe_media(dest)
    except Exception as exc:
        if dest.exists():
            dest.unlink(missing_ok=True)
        raise MediaIngestError(f"Uploaded file is not a valid video: {exc}") from exc

    return insert_source(
        source_id=source_id,
        campaign_id=campaign_id,
        filename=safe_name,
        filepath=str(dest),
        origin_type="upload",
        origin_ref=original_filename,
        duration_sec=meta["duration_sec"],
        width=meta["width"],
        height=meta["height"],
    )


def extract_gdrive_id(drive_url_or_id: str) -> tuple[str, str]:
    text = drive_url_or_id.strip()
    fm = FOLDER_ID_RE.search(text)
    if fm:
        return "folder", fm.group(1)
    dm = FILE_ID_RE.search(text)
    if dm:
        return "file", dm.group(1)
    if RAW_ID_RE.match(text):
        return "unknown", text
    raise MediaIngestError("Could not extract a Google Drive folder or file ID from that link.")


def list_gdrive_folder(drive_url_or_id: str) -> dict[str, Any]:
    kind, drive_id = extract_gdrive_id(drive_url_or_id)
    if kind == "file":
        cmd_info = [GDRIVE_BIN, "readonly", "info", drive_id, "--json"]
        res = subprocess.run(cmd_info, capture_output=True, text=True, timeout=25)
        if res.returncode != 0:
            raise MediaIngestError(f"gdrive readonly info failed: {res.stderr.strip() or res.stdout.strip()}")
        info = json.loads(res.stdout)
        return {"kind": "file", "folder_id": drive_id, "items": [info]}

    cmd = [GDRIVE_BIN, "readonly", "ls", drive_id, "--max", "50", "--json"]
    res = subprocess.run(cmd, capture_output=True, text=True, timeout=30)
    if res.returncode != 0:
        err = res.stderr.strip() or res.stdout.strip()
        raise MediaIngestError(f"Could not list Google Drive folder ({drive_id}): {err}")

    try:
        parsed = json.loads(res.stdout or "[]")
    except Exception as exc:
        raise MediaIngestError(f"Unexpected output from gdrive readonly ls: {exc}") from exc

    items = parsed if isinstance(parsed, list) else parsed.get("files", [])
    normalized: list[dict[str, Any]] = []
    for it in items:
        if not isinstance(it, dict):
            continue
        name = str(it.get("name") or "")
        mime = str(it.get("mimeType") or "")
        ext = Path(name).suffix.lower()
        is_folder = mime == "application/vnd.google-apps.folder"
        is_video = mime.startswith("video/") or ext in VIDEO_EXTS
        normalized.append(
            {
                "id": it.get("id"),
                "name": name,
                "mimeType": mime,
                "size": int(it.get("size") or 0) if str(it.get("size") or "").isdigit() else 0,
                "is_folder": is_folder,
                "is_video": is_video,
            }
        )
    # Videos first, then folders, then others
    normalized.sort(key=lambda x: (0 if x["is_video"] else (1 if x["is_folder"] else 2), x["name"].lower()))
    return {"kind": "folder", "folder_id": drive_id, "items": normalized}


def download_gdrive_file(file_id_or_url: str, campaign_id: str | None, display_name: str = "") -> dict[str, Any]:
    _, file_id = extract_gdrive_id(file_id_or_url)
    if not display_name:
        info_res = subprocess.run([GDRIVE_BIN, "readonly", "info", file_id, "--json"], capture_output=True, text=True, timeout=20)
        if info_res.returncode == 0:
            try:
                info = json.loads(info_res.stdout)
                display_name = str(info.get("name") or "")
            except Exception:
                pass

    SOURCES_DIR.mkdir(parents=True, exist_ok=True)
    source_id = str(uuid.uuid4())[:12]
    safe_name = _safe_filename(display_name or f"gdrive_{file_id}.mp4")
    dest = SOURCES_DIR / f"{source_id}_{safe_name}"

    cmd = [GDRIVE_BIN, "readonly", "download", file_id, "--out", str(dest)]
    res = subprocess.run(cmd, capture_output=True, text=True, timeout=180)
    if res.returncode != 0 or not dest.exists():
        if dest.exists():
            dest.unlink(missing_ok=True)
        raise MediaIngestError(f"gdrive readonly download failed: {res.stderr.strip() or res.stdout.strip()}")

    try:
        meta = probe_media(dest)
    except Exception as exc:
        dest.unlink(missing_ok=True)
        raise MediaIngestError(f"Downloaded Drive file is not a valid video: {exc}") from exc

    return insert_source(
        source_id=source_id,
        campaign_id=campaign_id,
        filename=safe_name,
        filepath=str(dest),
        origin_type="gdrive",
        origin_ref=file_id,
        duration_sec=meta["duration_sec"],
        width=meta["width"],
        height=meta["height"],
    )


def _format_yt_timestamp(sec: float) -> str:
    sec_i = max(0, int(sec))
    h = sec_i // 3600
    m = (sec_i % 3600) // 60
    s = sec_i % 60
    return f"{h:02d}:{m:02d}:{s:02d}"


def _is_direct_media_url(url: str) -> bool:
    parsed = urlparse(url)
    host = (parsed.hostname or "").lower()
    path = (parsed.path or "").lower()
    if path.endswith((".mp4", ".mov", ".webm", ".m4v")):
        return True
    if any(h in host for h in ("cdn.contentrewards.com", "crusercontent.com")) or host.endswith(".r2.dev"):
        return True
    return False


def _download_direct_media(
    clean_url: str,
    source_id: str,
    start_sec: float | None,
    end_sec: float | None,
) -> Path:
    parsed = urlparse(clean_url)
    ext = Path(parsed.path or "").suffix.lower()
    if ext not in {".mp4", ".mov", ".webm", ".m4v"}:
        ext = ".mp4"
    raw_dest = SOURCES_DIR / f"{source_id}_direct_raw{ext}"
    final_dest = SOURCES_DIR / f"{source_id}_source.mp4"

    try:
        with httpx.Client(timeout=120.0, follow_redirects=True) as client:
            with client.stream("GET", clean_url, headers={"User-Agent": "ContentRewardsStudio/1.0"}) as resp:
                resp.raise_for_status()
                with raw_dest.open("wb") as out:
                    for chunk in resp.iter_bytes(chunk_size=1024 * 256):
                        if chunk:
                            out.write(chunk)
    except Exception as exc:
        raw_dest.unlink(missing_ok=True)
        raise MediaIngestError(f"Direct video download failed: {exc}") from exc

    if start_sec is not None and end_sec is not None and end_sec > start_sec:
        trim_cmd = [
            "ffmpeg",
            "-y",
            "-ss",
            f"{float(start_sec):.2f}",
            "-to",
            f"{float(end_sec):.2f}",
            "-i",
            str(raw_dest),
            "-c:v",
            "libx264",
            "-preset",
            "veryfast",
            "-crf",
            "22",
            "-pix_fmt",
            "yuv420p",
            "-c:a",
            "aac",
            "-b:a",
            "128k",
            str(final_dest),
        ]
        res = subprocess.run(trim_cmd, capture_output=True, text=True, timeout=180)
        raw_dest.unlink(missing_ok=True)
        if res.returncode != 0 or not final_dest.exists():
            final_dest.unlink(missing_ok=True)
            raise MediaIngestError(f"Failed trimming downloaded video slice: {res.stderr[-300:]}")
        return final_dest

    if raw_dest.suffix.lower() != ".mp4":
        raw_dest.rename(final_dest)
        return final_dest
    return raw_dest


def ingest_video_url(
    url: str,
    campaign_id: str | None,
    start_sec: float | None = None,
    end_sec: float | None = None,
) -> dict[str, Any]:
    clean_url = url.strip()
    if not clean_url.startswith(("http://", "https://")):
        raise MediaIngestError("Provide a valid http:// or https:// video URL.")
    if "drive.google.com" in clean_url.lower():
        kind, gid = extract_gdrive_id(clean_url)
        if kind == "file":
            return download_gdrive_file(gid, campaign_id)
        raise MediaIngestError("This is a Google Drive folder link — click 'Browse Drive Folder' to pick a video inside it.")

    SOURCES_DIR.mkdir(parents=True, exist_ok=True)
    source_id = str(uuid.uuid4())[:12]

    if _is_direct_media_url(clean_url):
        dest = _download_direct_media(clean_url, source_id, start_sec, end_sec)
    else:
        out_tpl = str(SOURCES_DIR / f"{source_id}_%(title).50s.%(ext)s")
        cmd = [
            "yt-dlp",
            "--no-playlist",
            "--no-warnings",
            "--js-runtimes",
            "node",
            "-f",
            "480p/720p60/720p/bestvideo[height<=1280][ext=mp4]+bestaudio[ext=m4a]/best[vcodec!=none][height<=1280][ext=mp4]/best[vcodec!=none][ext=mp4]/best[vcodec!=none]",
            "--merge-output-format",
            "mp4",
            "-o",
            out_tpl,
        ]
        if start_sec is not None and end_sec is not None and end_sec > start_sec:
            cmd.extend(["--download-sections", f"*{_format_yt_timestamp(start_sec)}-{_format_yt_timestamp(end_sec)}"])
        cmd.append(clean_url)

        res = subprocess.run(cmd, capture_output=True, text=True, timeout=180)
        if res.returncode != 0:
            err = (res.stderr or res.stdout or "").strip()
            low_url = clean_url.lower()
            low_err = err.lower()
            if ("youtube.com" in low_url or "youtu.be" in low_url) and any(
                tok in low_err for tok in ["403", "not a bot", "sign in", "forbidden", "cookies"]
            ):
                raise MediaIngestError(
                    "YouTube blocks direct video stream downloads from cloud server IPs (HTTP 403). "
                    "To clip this video: open the YouTube link, save the MP4 locally and use 'Upload MP4', "
                    "OR paste the campaign's Google Drive asset folder in the 'Google Drive' tab."
                )
            if any(tok in low_err for tok in ["not a bot", "sign in to confirm", "cookies", "login required"]):
                raise MediaIngestError(
                    "Video host blocked unauthenticated download for this link. "
                    "Please import the campaign's Google Drive folder/file or upload an MP4 directly instead."
                )
            raise MediaIngestError(f"Video download failed: {err[:400]}")

        matches = sorted(SOURCES_DIR.glob(f"{source_id}_*"))
        if not matches:
            raise MediaIngestError("Download completed but output video file was not found.")
        dest = matches[0]

    try:
        meta = probe_media(dest)
    except Exception as exc:
        dest.unlink(missing_ok=True)
        msg = str(exc)
        if "valid video stream" in msg.lower():
            raise MediaIngestError(
                "This post is a photo slideshow or audio-only link (no downloadable MP4 video stream). "
                "Pick one of the verified MP4 cards or CDN references instead."
            ) from exc
        raise MediaIngestError(f"Downloaded file failed media validation: {exc}") from exc

    return insert_source(
        source_id=source_id,
        campaign_id=campaign_id,
        filename=dest.name,
        filepath=str(dest),
        origin_type="url",
        origin_ref=clean_url,
        duration_sec=meta["duration_sec"],
        width=meta["width"],
        height=meta["height"],
    )


def generate_demo_source(campaign_id: str | None, campaign_title: str = "Content Rewards Campaign", brand: str = "Creator Brand") -> dict[str, Any]:
    """Synthesize a crisp 1280x720 spoken-word test video using espeak-ng + ffmpeg for instant studio testing."""
    SOURCES_DIR.mkdir(parents=True, exist_ok=True)
    source_id = str(uuid.uuid4())[:12]
    safe_brand = re.sub(r"[^A-Za-z0-9 &!-]+", "", brand)[:35] or "Creator Brand"
    safe_title = re.sub(r"[^A-Za-z0-9 &!-]+", "", campaign_title)[:45] or "Content Rewards Campaign"

    script = (
        f"Stop scrolling! Here is the biggest mistake clippers make on {safe_brand}. "
        f"Most beginners upload raw footage with zero hook and lose ninety percent of viewers in the first two seconds. "
        f"Instead, watch how a tight opening question, punchy word captions, and clean vertical framing turn one clip from {safe_title} "
        f"into thousands of real views and steady payouts."
    )

    tmp_wav = DATA_DIR / f"tmp_{source_id}.wav"
    tmp_ass = DATA_DIR / f"tmp_demo_{source_id}.ass"
    dest = SOURCES_DIR / f"{source_id}_demo_source.mp4"

    try:
        espeak_res = subprocess.run(
            ["espeak-ng", "-s", "152", "-p", "46", "-w", str(tmp_wav), script],
            capture_output=True,
            text=True,
            timeout=30,
        )
        if espeak_res.returncode != 0 or not tmp_wav.exists():
            raise MediaIngestError(f"espeak-ng failed: {espeak_res.stderr}")

        # Measure wav duration
        probe_wav = subprocess.run(
            ["ffprobe", "-v", "error", "-show_entries", "format=duration", "-of", "default=noprint_wrappers=1:nokey=1", str(tmp_wav)],
            capture_output=True,
            text=True,
            timeout=15,
        )
        dur = float((probe_wav.stdout or "22").strip()) + 0.6

        clean_title_ass = safe_title.replace("{", "(").replace("}", ")")
        clean_brand_ass = safe_brand.replace("{", "(").replace("}", ")")
        ass_content = f"""[Script Info]
ScriptType: v4.00+
PlayResX: 1280
PlayResY: 720

[V4+ Styles]
Format: Name, Fontname, Fontsize, PrimaryColour, SecondaryColour, OutlineColour, BackColour, Bold, Italic, Underline, StrikeOut, ScaleX, ScaleY, Spacing, Angle, BorderStyle, Outline, Shadow, Alignment, MarginL, MarginR, MarginV, Encoding
Style: Title,DejaVu Sans,46,&H00F4F6FA,&H00FFFFFF,&H00000000,&H00000000,-1,0,0,0,100,100,0,0,1,2,0,8,60,60,90,1
Style: Sub,DejaVu Sans,28,&H00A3B1C6,&H00FFFFFF,&H00000000,&H00000000,0,0,0,0,100,100,0,0,1,1,0,8,60,60,152,1

[Events]
Format: Layer, Start, End, Style, Name, MarginL, MarginR, MarginV, Effect, Text
Dialogue: 0,0:00:00.00,0:01:00.00,Title,,0,0,0,,{clean_brand_ass} — Studio Source Footage
Dialogue: 0,0:00:00.00,0:01:00.00,Sub,,0,0,0,,{clean_title_ass} (16:9 Master Clip for Vertical Cutting)
"""
        tmp_ass.write_text(ass_content, encoding="utf-8")
        escaped_ass = str(tmp_ass).replace("\\", "/").replace(":", "\\:")

        filter_complex = (
            f"color=c=#111722:s=1280x720:r=30:d={dur:.2f}[bg];"
            f"[1:a]showwaves=s=1040x220:mode=cline:rate=30:colors=#38d399|#7ce8c3[waves];"
            f"[bg][waves]overlay=120:360,ass='{escaped_ass}'[v]"
        )

        ff_cmd = [
            "ffmpeg",
            "-y",
            "-f",
            "lavfi",
            "-i",
            f"color=c=#111722:s=1280x720:r=30:d={dur:.2f}",
            "-i",
            str(tmp_wav),
            "-filter_complex",
            filter_complex.split("[bg];", 1)[1].replace("[bg]", "[0:v]"),
            "-map",
            "[v]",
            "-map",
            "1:a",
            "-c:v",
            "libx264",
            "-preset",
            "veryfast",
            "-crf",
            "23",
            "-pix_fmt",
            "yuv420p",
            "-c:a",
            "aac",
            "-b:a",
            "128k",
            "-shortest",
            str(dest),
        ]
        ff_res = subprocess.run(ff_cmd, capture_output=True, text=True, timeout=60)
        if ff_res.returncode != 0 or not dest.exists():
            raise MediaIngestError(f"ffmpeg demo synthesis failed: {ff_res.stderr[-400:]}")
        meta = probe_media(dest)
    finally:
        tmp_wav.unlink(missing_ok=True)
        tmp_ass.unlink(missing_ok=True)

    return insert_source(
        source_id=source_id,
        campaign_id=campaign_id,
        filename=dest.name,
        filepath=str(dest),
        origin_type="demo",
        origin_ref=safe_title,
        duration_sec=meta["duration_sec"],
        width=meta["width"],
        height=meta["height"],
    )
