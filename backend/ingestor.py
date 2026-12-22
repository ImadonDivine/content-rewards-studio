from __future__ import annotations

import html
import ipaddress
import json
import os
import re
import shutil
import socket
import subprocess
import uuid
from pathlib import Path
from typing import Any
from urllib.parse import parse_qs, quote, unquote, urlencode, urljoin, urlparse, urlunparse

import httpx

from .db import DATA_DIR, SOURCES_DIR, insert_source

GDRIVE_BIN = "/opt/antigravity/plugins/gdrive/skills/gdrive/scripts/gdrive"
if not Path(GDRIVE_BIN).exists():
    GDRIVE_BIN = "gdrive"

FOLDER_ID_RE = re.compile(r"/folders/([a-zA-Z0-9_-]{10,})")
FILE_ID_RE = re.compile(r"/file/d/([a-zA-Z0-9_-]{10,})")
ALT_ID_RE = re.compile(r"(?:/d/|[?&]id=)([a-zA-Z0-9_-]{10,})")
RAW_ID_RE = re.compile(r"^[a-zA-Z0-9_-]{15,}$")

VIDEO_EXTS = {".mp4", ".mov", ".mkv", ".webm", ".m4v", ".avi"}
BROWSER_UA = (
    "Mozilla/5.0 (Windows NT 10.0; Win64; x64) "
    "AppleWebKit/537.36 (KHTML, like Gecko) Chrome/128.0.0.0 Safari/537.36"
)

_LOW_MEM = os.environ.get("LOW_MEM_MODE", "").strip().lower() in ("1", "true", "yes")
_MAX_DOWNLOAD_BYTES = (260 if _LOW_MEM else 500) * 1024 * 1024


class MediaIngestError(RuntimeError):
    """Raised when downloading, probing, or parsing source footage fails."""


class _GDriveRestrictedError(MediaIngestError):
    """Raised when a Google Drive file or folder requires login/permission."""


class _HtmlInsteadOfMediaError(MediaIngestError):
    """Raised when a direct media URL serves an HTML/text page instead of video bytes."""


def _has_gdrive_cli() -> bool:
    return Path(GDRIVE_BIN).exists() or bool(shutil.which(GDRIVE_BIN))


def _is_forbidden_ip(ip_obj: ipaddress.IPv4Address | ipaddress.IPv6Address) -> bool:
    return (
        ip_obj.is_private
        or ip_obj.is_loopback
        or ip_obj.is_link_local
        or ip_obj.is_reserved
        or ip_obj.is_multicast
        or ip_obj.is_unspecified
    )


def _validate_public_url(url: str) -> str:
    clean = (url or "").strip()
    parsed = urlparse(clean)
    if parsed.scheme not in ("http", "https") or not parsed.hostname:
        raise MediaIngestError("Provide a valid http:// or https:// video URL.")
    host = parsed.hostname.strip().lower().rstrip(".")
    if host == "localhost" or host.endswith((".local", ".internal")):
        raise MediaIngestError("URL host is not publicly accessible.")
    try:
        ip_lit = ipaddress.ip_address(host)
        if _is_forbidden_ip(ip_lit):
            raise MediaIngestError("URL host is not publicly accessible.")
        return clean
    except ValueError:
        pass

    try:
        infos = socket.getaddrinfo(host, parsed.port or (443 if parsed.scheme == "https" else 80), proto=socket.IPPROTO_TCP)
    except socket.gaierror as exc:
        raise MediaIngestError(f"Could not resolve host '{host}': {exc}") from exc
    if not infos:
        raise MediaIngestError(f"Could not resolve host '{host}'.")
    for info in infos:
        sockaddr = info[4]
        if not sockaddr:
            continue
        ip_str = sockaddr[0]
        try:
            ip_obj = ipaddress.ip_address(ip_str)
        except ValueError:
            continue
        if _is_forbidden_ip(ip_obj):
            raise MediaIngestError("URL host is not publicly accessible.")
    return clean


def _ssrf_request_hook(request: httpx.Request) -> None:
    _validate_public_url(str(request.url))


def _extract_filename_from_cd(content_disposition: str) -> str:
    if not content_disposition:
        return ""
    m_utf8 = re.search(r"filename\*\s*=\s*(?:UTF-8|utf-8)''([^;]+)", content_disposition)
    if m_utf8:
        return unquote(m_utf8.group(1).strip().strip('"'))
    m_plain = re.search(r'filename\s*=\s*"([^"]+)"', content_disposition)
    if m_plain:
        return unquote(m_plain.group(1).strip())
    m_bare = re.search(r"filename\s*=\s*([^;\s]+)", content_disposition)
    if m_bare:
        return unquote(m_bare.group(1).strip().strip('"'))
    return ""


def _extract_gdrive_resource_key(url_or_id: str) -> str:
    raw = (url_or_id or "").strip()
    if "?" not in raw and "&" not in raw:
        return ""
    parsed = urlparse(raw)
    qs = parse_qs(parsed.query)
    for k, vals in qs.items():
        if k.lower() == "resourcekey" and vals and vals[0].strip():
            return vals[0].strip()
    return ""


def _parse_gdrive_confirm_form(body: str, base_url: str) -> str | None:
    form_m = re.search(r'<form[^>]*id=["\']download-form["\'][^>]*>(.*?)</form>', body, re.I | re.S)
    if not form_m:
        form_m = re.search(r'<form[^>]*action=["\']([^"\']*drive\.usercontent\.google\.com[^"\']*)["\'][^>]*>(.*?)</form>', body, re.I | re.S)
        if not form_m:
            return None
        action = html.unescape(form_m.group(1))
        inner = form_m.group(2)
    else:
        open_tag_m = re.search(r'<form[^>]*id=["\']download-form["\'][^>]*>', body, re.I)
        open_tag = open_tag_m.group(0) if open_tag_m else ""
        action_m = re.search(r'action=["\']([^"\']+)["\']', open_tag, re.I)
        action = html.unescape(action_m.group(1)) if action_m else base_url
        inner = form_m.group(1)

    target = urljoin(base_url, action)
    params: dict[str, str] = {}
    for inp in re.finditer(r"<input\b[^>]*>", inner, re.I):
        tag = inp.group(0)
        nm = re.search(r'name=["\']([^"\']+)["\']', tag, re.I)
        vm = re.search(r'value=["\']([^"\']*)["\']', tag, re.I)
        if nm:
            params[html.unescape(nm.group(1))] = html.unescape(vm.group(1)) if vm else ""
    if params:
        parsed = urlparse(target)
        merged = parse_qs(parsed.query)
        for k, v in params.items():
            merged[k] = [v]
        return urlunparse(parsed._replace(query=urlencode(merged, doseq=True)))
    return target


def _is_gdrive_restricted_response(final_url: str, status_code: int, snippet: str = "") -> bool:
    low_url = (final_url or "").lower()
    if "accounts.google.com" in low_url or status_code in (401, 403):
        return True
    if snippet:
        low_body = snippet.lower()
        if any(
            tok in low_body
            for tok in (
                "you need access",
                "request access",
                "sign in to google",
                "accounts.google.com/servicelogin",
                "google drive - access denied",
            )
        ):
            return True
    return False


def _is_dropbox_file_url(url: str) -> bool:
    parsed = urlparse((url or "").strip())
    host = (parsed.hostname or "").lower()
    if not host.endswith("dropbox.com"):
        return False
    path = parsed.path or ""
    low_path = path.lower()
    if "/s/" in low_path or "/scl/fi/" in low_path or "/e/scl/fi/" in low_path:
        return True
    if "/scl/fo/" in low_path and Path(low_path).suffix in VIDEO_EXTS:
        return True
    if "/sh/" in low_path:
        qs = parse_qs(parsed.query)
        for pv in qs.get("preview") or []:
            if Path(pv.lower()).suffix in VIDEO_EXTS:
                return True
    return False


def _is_dropbox_folder_url(url: str) -> bool:
    parsed = urlparse((url or "").strip())
    host = (parsed.hostname or "").lower()
    if not host.endswith("dropbox.com"):
        return False
    low_path = (parsed.path or "").lower()
    return ("/scl/fo/" in low_path or "/sh/" in low_path) and not _is_dropbox_file_url(url)


def _normalize_dropbox_url(url: str) -> str:
    clean = (url or "").strip()
    if _is_dropbox_file_url(clean):
        parsed = urlparse(clean)
        qs = parse_qs(parsed.query, keep_blank_values=True)
        qs.pop("raw", None)
        qs["dl"] = ["1"]
        return urlunparse(parsed._replace(query=urlencode(qs, doseq=True)))
    return clean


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
    am = ALT_ID_RE.search(text)
    if am:
        return "unknown", am.group(1)
    if RAW_ID_RE.match(text):
        return "unknown", text
    raise MediaIngestError("Could not extract a Google Drive folder or file ID from that link.")


def _list_gdrive_folder_http(folder_id: str, resource_key: str = "") -> dict[str, Any]:
    url = f"https://drive.google.com/embeddedfolderview?id={folder_id}"
    if resource_key:
        url += f"&resourcekey={quote(resource_key)}"
    url += "#list"
    try:
        with httpx.Client(
            timeout=20.0,
            follow_redirects=True,
            headers={"User-Agent": BROWSER_UA},
        ) as client:
            resp = client.get(url)
    except (httpx.HTTPError, OSError) as exc:
        raise MediaIngestError(f"Could not reach Google Drive folder: {exc}") from exc

    body = resp.text or ""
    if _is_gdrive_restricted_response(str(resp.url), resp.status_code, body[:4000]):
        raise _GDriveRestrictedError(
            "This Google Drive link appears restricted/private. Set sharing to 'Anyone with the link', or save the video and use Upload MP4."
        )
    if resp.status_code == 404 or resp.status_code >= 400:
        raise MediaIngestError(f"Could not access Google Drive folder (HTTP {resp.status_code}).")
    if "flip-entries" not in body and "flip-entry" not in body:
        raise MediaIngestError("Google Drive link is not a publicly readable folder.")

    title_m = re.search(r"<title>(.*?)</title>", body, re.I | re.S)
    folder_title = html.unescape(title_m.group(1).strip()) if title_m else "Google Drive Folder"

    normalized: list[dict[str, Any]] = []
    chunks = body.split('<div class="flip-entry"')
    for chunk in chunks[1:]:
        id_m = re.search(r'id=["\']entry-([a-zA-Z0-9_-]+)["\']', chunk)
        if not id_m:
            continue
        item_id = id_m.group(1)
        href_m = re.search(r'<a[^>]*href=["\']([^"\']+)["\']', chunk, re.I)
        href = html.unescape(href_m.group(1)) if href_m else ""
        name_m = re.search(r'<div class=["\']flip-entry-title["\'][^>]*>(.*?)</div>', chunk, re.I | re.S)
        name = html.unescape(re.sub(r"<[^>]+>", "", name_m.group(1)).strip()) if name_m else f"item_{item_id}"
        thumb_m = re.search(r'flip-entry-thumb["\'][^>]*>\s*<img[^>]*src=["\']([^"\']+)["\']', chunk, re.I | re.S)
        thumb = html.unescape(thumb_m.group(1)) if thumb_m else ""
        icon_m = re.search(r"/16/type/([^\"'\s?#]+)", chunk, re.I)
        mime = html.unescape(icon_m.group(1).strip()) if icon_m else ""
        ext = Path(name).suffix.lower()
        is_folder = ("/folders/" in href.lower()) or (mime == "application/vnd.google-apps.folder")
        is_video = (not is_folder) and (mime.startswith("video/") or ext in VIDEO_EXTS)
        normalized.append(
            {
                "id": item_id,
                "name": name,
                "mimeType": mime or ("application/vnd.google-apps.folder" if is_folder else ""),
                "size": 0,
                "thumbnail": thumb,
                "url": href or (
                    f"https://drive.google.com/drive/folders/{item_id}"
                    if is_folder
                    else f"https://drive.google.com/file/d/{item_id}/view"
                ),
                "is_folder": is_folder,
                "is_video": is_video,
            }
        )

    normalized.sort(key=lambda x: (0 if x["is_video"] else (1 if x["is_folder"] else 2), x["name"].lower()))
    return {
        "kind": "folder",
        "folder_id": folder_id,
        "title": folder_title,
        "items": normalized,
    }


def _probe_gdrive_file_http(file_id: str, resource_key: str = "") -> dict[str, Any]:
    url = f"https://drive.usercontent.google.com/download?id={file_id}&export=download&confirm=t"
    if resource_key:
        url += f"&resourcekey={quote(resource_key)}"
    try:
        with httpx.Client(
            timeout=20.0,
            follow_redirects=True,
            headers={"User-Agent": BROWSER_UA},
        ) as client:
            with client.stream("GET", url) as resp:
                final_url = str(resp.url)
                status = resp.status_code
                ct = (resp.headers.get("content-type") or "").split(";", 1)[0].strip().lower()
                cd = resp.headers.get("content-disposition") or ""
                cl = resp.headers.get("content-length") or ""
                name = _extract_filename_from_cd(cd)
                snippet = ""
                if ct == "text/html" or status >= 400:
                    buf = bytearray()
                    for chunk in resp.iter_bytes(chunk_size=16384):
                        buf.extend(chunk)
                        if len(buf) >= 65536:
                            break
                    snippet = buf.decode("utf-8", errors="ignore")
    except (httpx.HTTPError, OSError) as exc:
        raise MediaIngestError(f"Could not reach Google Drive file: {exc}") from exc

    if _is_gdrive_restricted_response(final_url, status, snippet):
        raise _GDriveRestrictedError(
            "This Google Drive file appears restricted/private. Set sharing to 'Anyone with the link', or save the video and use Upload MP4."
        )
    if status >= 400:
        raise MediaIngestError(f"Could not access Google Drive file (HTTP {status}).")

    if not name and snippet:
        m_name = re.search(r'class=["\']uc-name-size["\'][^>]*>\s*<a[^>]*>([^<]+)</a>', snippet, re.I)
        if m_name:
            name = html.unescape(m_name.group(1).strip())
    if not name:
        name = f"gdrive_{file_id[:8]}.mp4"

    ext = Path(name).suffix.lower()
    is_video = (
        ct.startswith("video/")
        or ext in VIDEO_EXTS
        or (ct in ("application/octet-stream", "text/html", "") and (ext in VIDEO_EXTS or ext == ""))
    )
    size_int = int(cl) if cl.isdigit() else 0
    file_url = f"https://drive.google.com/file/d/{file_id}/view"
    if resource_key:
        file_url += f"?resourcekey={quote(resource_key)}"
    return {
        "id": file_id,
        "name": name,
        "mimeType": ct or ("video/mp4" if is_video else "application/octet-stream"),
        "size": size_int,
        "thumbnail": "",
        "url": file_url,
        "is_folder": False,
        "is_video": is_video,
    }


def list_gdrive_folder(drive_url_or_id: str) -> dict[str, Any]:
    kind, drive_id = extract_gdrive_id(drive_url_or_id)
    resource_key = _extract_gdrive_resource_key(drive_url_or_id)

    if kind in ("folder", "unknown"):
        try:
            return _list_gdrive_folder_http(drive_id, resource_key=resource_key)
        except _GDriveRestrictedError as exc:
            if _has_gdrive_cli():
                return _list_gdrive_folder_cli(kind, drive_id)
            raise MediaIngestError(str(exc)) from exc
        except MediaIngestError as exc:
            if kind == "folder":
                if _has_gdrive_cli():
                    try:
                        return _list_gdrive_folder_cli(kind, drive_id)
                    except Exception:
                        pass
                raise MediaIngestError(str(exc)) from exc
            # For "unknown", fall through to file probe below

    try:
        item = _probe_gdrive_file_http(drive_id, resource_key=resource_key)
        return {"kind": "file", "folder_id": drive_id, "title": item["name"], "items": [item]}
    except _GDriveRestrictedError as exc:
        if _has_gdrive_cli():
            return _list_gdrive_folder_cli("file", drive_id)
        raise MediaIngestError(str(exc)) from exc
    except MediaIngestError:
        if _has_gdrive_cli():
            try:
                return _list_gdrive_folder_cli(kind, drive_id)
            except Exception:
                pass
        raise


def _list_gdrive_folder_cli(kind: str, drive_id: str) -> dict[str, Any]:
    try:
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

        parsed = json.loads(res.stdout or "[]")
    except MediaIngestError:
        raise
    except (OSError, subprocess.SubprocessError, json.JSONDecodeError) as exc:
        raise MediaIngestError(f"Could not list Google Drive folder ({drive_id}): {exc}") from exc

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
    normalized.sort(key=lambda x: (0 if x["is_video"] else (1 if x["is_folder"] else 2), x["name"].lower()))
    return {"kind": "folder", "folder_id": drive_id, "items": normalized}


def _stream_gdrive_download_http(
    file_id: str,
    dest_dir: Path,
    source_id: str,
    display_name: str,
    resource_key: str = "",
) -> tuple[Path, str]:
    initial_url = f"https://drive.usercontent.google.com/download?id={file_id}&export=download&confirm=t"
    if resource_key:
        initial_url += f"&resourcekey={quote(resource_key)}"
    target_url = initial_url
    try:
        with httpx.Client(
            timeout=180.0,
            follow_redirects=True,
            headers={"User-Agent": BROWSER_UA},
        ) as client:
            for attempt in range(2):
                with client.stream("GET", target_url) as resp:
                    final_url = str(resp.url)
                    ct = (resp.headers.get("content-type") or "").split(";", 1)[0].strip().lower()
                    cd = resp.headers.get("content-disposition") or ""
                    cl = resp.headers.get("content-length") or ""
                    if cl.isdigit() and int(cl) > _MAX_DOWNLOAD_BYTES:
                        max_mb = _MAX_DOWNLOAD_BYTES // (1024 * 1024)
                        raise MediaIngestError(
                            f"Google Drive file is {int(cl) // (1024 * 1024)} MB, exceeding the {max_mb} MB server limit."
                        )

                    if resp.status_code in (401, 403) or "accounts.google.com" in final_url.lower():
                        raise _GDriveRestrictedError(
                            "This Google Drive file appears restricted/private. Set sharing to 'Anyone with the link', or save the video and use Upload MP4."
                        )
                    if resp.status_code >= 400:
                        raise MediaIngestError(f"Google Drive download failed (HTTP {resp.status_code}).")

                    if ct == "text/html":
                        body_bytes = bytearray()
                        for chunk in resp.iter_bytes(chunk_size=32768):
                            body_bytes.extend(chunk)
                            if len(body_bytes) >= 262144:
                                break
                        html_body = body_bytes.decode("utf-8", errors="ignore")
                        if _is_gdrive_restricted_response(final_url, resp.status_code, html_body):
                            raise _GDriveRestrictedError(
                                "This Google Drive file appears restricted/private. Set sharing to 'Anyone with the link', or save the video and use Upload MP4."
                            )
                        if attempt == 0:
                            confirm_url = _parse_gdrive_confirm_form(html_body, final_url)
                            if confirm_url:
                                target_url = confirm_url
                                continue
                        raise MediaIngestError(
                            "Google Drive returned a web page instead of a video stream. Ensure sharing is set to 'Anyone with the link'."
                        )

                    inferred_name = display_name.strip() or _extract_filename_from_cd(cd) or f"gdrive_{file_id[:8]}.mp4"
                    safe_name = _safe_filename(inferred_name)
                    dest = dest_dir / f"{source_id}_{safe_name}"
                    total = 0
                    try:
                        with dest.open("wb") as out:
                            for chunk in resp.iter_bytes(chunk_size=1024 * 256):
                                if not chunk:
                                    continue
                                total += len(chunk)
                                if total > _MAX_DOWNLOAD_BYTES:
                                    max_mb = _MAX_DOWNLOAD_BYTES // (1024 * 1024)
                                    raise MediaIngestError(
                                        f"Google Drive download exceeded the {max_mb} MB server limit."
                                    )
                                out.write(chunk)
                    except Exception:
                        dest.unlink(missing_ok=True)
                        raise
                    return dest, safe_name
    except MediaIngestError:
        raise
    except (httpx.HTTPError, OSError) as exc:
        raise MediaIngestError(f"Google Drive download failed: {exc}") from exc
    raise MediaIngestError("Google Drive download failed after confirmation retry.")


def download_gdrive_file(file_id_or_url: str, campaign_id: str | None, display_name: str = "") -> dict[str, Any]:
    kind, file_id = extract_gdrive_id(file_id_or_url)
    if kind == "folder":
        raise MediaIngestError(
            "This is a Google Drive folder link. Paste it in 'Reference Link' or 'Google Drive -> Browse Drive' to pick a video inside it."
        )
    resource_key = _extract_gdrive_resource_key(file_id_or_url)
    SOURCES_DIR.mkdir(parents=True, exist_ok=True)
    source_id = str(uuid.uuid4())[:12]

    dest: Path | None = None
    safe_name = ""
    try:
        dest, safe_name = _stream_gdrive_download_http(
            file_id,
            SOURCES_DIR,
            source_id,
            display_name,
            resource_key=resource_key,
        )
    except _GDriveRestrictedError as exc:
        if not _has_gdrive_cli():
            raise MediaIngestError(str(exc)) from exc
        try:
            if not display_name:
                info_res = subprocess.run([GDRIVE_BIN, "readonly", "info", file_id, "--json"], capture_output=True, text=True, timeout=20)
                if info_res.returncode == 0:
                    try:
                        info = json.loads(info_res.stdout)
                        display_name = str(info.get("name") or "")
                    except Exception:
                        pass
            safe_name = _safe_filename(display_name or f"gdrive_{file_id}.mp4")
            dest = SOURCES_DIR / f"{source_id}_{safe_name}"
            cmd = [GDRIVE_BIN, "readonly", "download", file_id, "--out", str(dest)]
            res = subprocess.run(cmd, capture_output=True, text=True, timeout=180)
            if res.returncode != 0 or not dest.exists():
                dest.unlink(missing_ok=True)
                raise MediaIngestError(f"gdrive readonly download failed: {res.stderr.strip() or res.stdout.strip()}") from exc
        except MediaIngestError:
            raise
        except (OSError, subprocess.SubprocessError) as cli_exc:
            if dest:
                dest.unlink(missing_ok=True)
            raise MediaIngestError(f"Google Drive download failed: {cli_exc}") from cli_exc

    try:
        meta = probe_media(dest)
    except Exception as exc:
        if dest:
            dest.unlink(missing_ok=True)
        raise MediaIngestError(
            "This Google Drive file is not a video (or contains no valid video stream). Pick an MP4/MOV/WEBM video file."
        ) from exc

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
    if host.endswith("dropbox.com"):
        if not _is_dropbox_file_url(url):
            return False
        qs = parse_qs(parsed.query)
        return qs.get("dl") == ["1"]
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
    _validate_public_url(clean_url)
    parsed = urlparse(clean_url)
    ext = Path(parsed.path or "").suffix.lower()
    if ext not in {".mp4", ".mov", ".webm", ".m4v"}:
        ext = ".mp4"
    raw_dest = SOURCES_DIR / f"{source_id}_direct_raw{ext}"
    final_dest = SOURCES_DIR / f"{source_id}_source.mp4"

    try:
        with httpx.Client(
            timeout=120.0,
            follow_redirects=True,
            event_hooks={"request": [_ssrf_request_hook]},
        ) as client:
            with client.stream("GET", clean_url, headers={"User-Agent": BROWSER_UA}) as resp:
                resp.raise_for_status()
                ct = (resp.headers.get("content-type") or "").split(";", 1)[0].strip().lower()
                if ct in ("text/html", "application/xhtml+xml", "text/plain", "application/json"):
                    buf = bytearray()
                    for chunk in resp.iter_bytes(chunk_size=16384):
                        buf.extend(chunk)
                        if len(buf) >= 65536:
                            break
                    snippet = buf.decode("utf-8", errors="ignore")
                    title_m = re.search(r"<title>(.*?)</title>", snippet, re.I | re.S)
                    page_title = html.unescape(re.sub(r"\s+", " ", title_m.group(1)).strip()) if title_m else ""
                    detail = f" ({page_title[:80]})" if page_title else ""
                    raise _HtmlInsteadOfMediaError(
                        f"Link returned a web page instead of a video stream{detail}."
                    )
                if ct.startswith("image/") or ct in ("application/pdf", "application/zip", "application/x-zip-compressed"):
                    kind_label = "an image" if ct.startswith("image/") else ("a PDF" if ct == "application/pdf" else "a ZIP archive")
                    raise MediaIngestError(
                        f"This link points to {kind_label} ({ct}), not a single video file. Open it and share an individual MP4/MOV/WEBM video link."
                    )

                cl = resp.headers.get("content-length") or ""
                if cl.isdigit() and int(cl) > _MAX_DOWNLOAD_BYTES:
                    max_mb = _MAX_DOWNLOAD_BYTES // (1024 * 1024)
                    raise MediaIngestError(
                        f"Video file is {int(cl) // (1024 * 1024)} MB, exceeding the {max_mb} MB server limit."
                    )
                cd_name = _extract_filename_from_cd(resp.headers.get("content-disposition") or "")
                cd_ext = Path(cd_name).suffix.lower() if cd_name else ""
                if cd_ext in {".mp4", ".mov", ".webm", ".m4v"} and cd_ext != ext:
                    ext = cd_ext
                    raw_dest = SOURCES_DIR / f"{source_id}_direct_raw{ext}"
                total = 0
                checked_head = False
                with raw_dest.open("wb") as out:
                    for chunk in resp.iter_bytes(chunk_size=1024 * 256):
                        if not chunk:
                            continue
                        if not checked_head:
                            checked_head = True
                            head = chunk.lstrip()[:32].lower()
                            if head.startswith((b"<!doctype", b"<html", b"<?xml")):
                                raise _HtmlInsteadOfMediaError(
                                    "Link returned an HTML web page instead of a video stream."
                                )
                        total += len(chunk)
                        if total > _MAX_DOWNLOAD_BYTES:
                            max_mb = _MAX_DOWNLOAD_BYTES // (1024 * 1024)
                            raise MediaIngestError(f"Video download exceeded the {max_mb} MB server limit.")
                        out.write(chunk)
    except MediaIngestError:
        raw_dest.unlink(missing_ok=True)
        raise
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
        try:
            res = subprocess.run(trim_cmd, capture_output=True, text=True, timeout=180)
        except (OSError, subprocess.SubprocessError) as exc:
            raw_dest.unlink(missing_ok=True)
            final_dest.unlink(missing_ok=True)
            raise MediaIngestError(f"Failed trimming downloaded video slice: {exc}") from exc
        raw_dest.unlink(missing_ok=True)
        if res.returncode != 0 or not final_dest.exists():
            final_dest.unlink(missing_ok=True)
            raise MediaIngestError(f"Failed trimming downloaded video slice: {res.stderr[-300:]}")
        return final_dest

    return raw_dest


def _strip_dropbox_dl_flag(url: str) -> str:
    parsed = urlparse((url or "").strip())
    if not (parsed.hostname or "").lower().endswith("dropbox.com"):
        return url
    qs = parse_qs(parsed.query, keep_blank_values=True)
    qs["dl"] = ["0"]
    return urlunparse(parsed._replace(query=urlencode(qs, doseq=True)))


def _run_ytdlp_download(target_url: str, source_id: str, start_sec: float | None, end_sec: float | None) -> Path:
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
    cmd.append(target_url)

    try:
        res = subprocess.run(cmd, capture_output=True, text=True, timeout=180)
    except (OSError, subprocess.SubprocessError) as exc:
        raise MediaIngestError(f"Video download failed: {exc}") from exc

    if res.returncode != 0:
        err = (res.stderr or res.stdout or "").strip()
        low_url = target_url.lower()
        low_err = err.lower()
        if ("youtube.com" in low_url or "youtu.be" in low_url) and any(
            tok in low_err for tok in ["403", "not a bot", "sign in", "forbidden", "cookies"]
        ):
            raise MediaIngestError(
                "YouTube blocks direct video stream downloads from cloud server IPs (HTTP 403). "
                "To clip this video: open the YouTube link, save the MP4 locally and use 'Upload MP4', "
                "OR paste the campaign's Google Drive / Dropbox / TikTok reference link."
            )
        if any(tok in low_err for tok in ["not a bot", "sign in to confirm", "cookies", "login required"]):
            raise MediaIngestError(
                "Video host blocked unauthenticated download for this link. "
                "Please paste the campaign's Google Drive folder/file or upload an MP4 directly instead."
            )
        raise MediaIngestError(f"Video download failed: {err[:400]}")

    matches = sorted(SOURCES_DIR.glob(f"{source_id}_*"))
    if not matches:
        raise MediaIngestError("Download completed but output video file was not found.")
    return matches[0]


def ingest_video_url(
    url: str,
    campaign_id: str | None,
    start_sec: float | None = None,
    end_sec: float | None = None,
) -> dict[str, Any]:
    original_url = _validate_public_url(url)
    if _is_dropbox_folder_url(original_url):
        raise MediaIngestError(
            "This is a Dropbox folder link. Open the folder in Dropbox, tap a specific video, copy its share link, and paste it here."
        )
    clean_url = _normalize_dropbox_url(original_url)

    if "drive.google.com" in clean_url.lower():
        kind, _ = extract_gdrive_id(clean_url)
        if kind == "file":
            return download_gdrive_file(clean_url, campaign_id)
        if kind == "unknown":
            listed = list_gdrive_folder(clean_url)
            if listed.get("kind") == "file":
                return download_gdrive_file(clean_url, campaign_id, display_name=str(listed.get("title") or ""))
        raise MediaIngestError("This is a Google Drive folder link — paste it in 'Reference Link' or 'Google Drive' to browse videos inside it.")

    SOURCES_DIR.mkdir(parents=True, exist_ok=True)
    source_id = str(uuid.uuid4())[:12]

    if _is_direct_media_url(clean_url):
        try:
            dest = _download_direct_media(clean_url, source_id, start_sec, end_sec)
        except _HtmlInsteadOfMediaError as html_exc:
            is_dropbox = (urlparse(clean_url).hostname or "").lower().endswith("dropbox.com")
            fallback_url = _strip_dropbox_dl_flag(original_url) if is_dropbox else original_url
            try:
                dest = _run_ytdlp_download(fallback_url, source_id, start_sec, end_sec)
            except MediaIngestError as yt_exc:
                if is_dropbox:
                    yt_low = str(yt_exc).lower()
                    if "password" in yt_low:
                        raise MediaIngestError(
                            "This Dropbox link is password-protected. Save the MP4 locally and use 'Upload MP4'."
                        ) from yt_exc
                    raise MediaIngestError(
                        f"Dropbox did not serve a downloadable video for this link ({html_exc}). "
                        "It may be expired, invalid, private, or have downloads disabled — open it in your browser to verify, or save the MP4 and use 'Upload MP4'."
                    ) from yt_exc
                raise MediaIngestError(f"{html_exc} Fallback extractor also failed: {yt_exc}") from yt_exc
    else:
        dest = _run_ytdlp_download(clean_url, source_id, start_sec, end_sec)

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
