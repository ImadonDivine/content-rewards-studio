from __future__ import annotations

import json
import os
import sqlite3
import time
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

BASE_DIR = Path(__file__).resolve().parent.parent
DATA_DIR = Path(os.environ.get("DATA_DIR") or str(BASE_DIR / "data"))
SOURCES_DIR = DATA_DIR / "sources"
RENDERS_DIR = DATA_DIR / "renders"
DB_PATH = DATA_DIR / "clipper.db"
CACHE_PATH = DATA_DIR / "campaigns_cache.json"


def utc_now_iso() -> str:
    return datetime.now(timezone.utc).isoformat()


def get_conn() -> sqlite3.Connection:
    DATA_DIR.mkdir(parents=True, exist_ok=True)
    SOURCES_DIR.mkdir(parents=True, exist_ok=True)
    RENDERS_DIR.mkdir(parents=True, exist_ok=True)
    conn = sqlite3.connect(str(DB_PATH), check_same_thread=False)
    conn.row_factory = sqlite3.Row
    return conn


_LOW_MEM = os.environ.get("LOW_MEM_MODE", "").strip().lower() in ("1", "true", "yes")


def cleanup_old_media(max_age_hours: float | None = None, max_total_mb: float | None = None) -> None:
    """Prune stale downloaded sources and rendered MP4s so ephemeral /tmp storage stays bounded."""
    try:
        if max_age_hours is None:
            max_age_hours = 2.0 if _LOW_MEM else 6.0
        if max_total_mb is None:
            max_total_mb = 120.0 if _LOW_MEM else 350.0
        now = time.time()
        max_age_sec = max(60.0, float(max_age_hours) * 3600.0)
        max_bytes = max(10 * 1024 * 1024, int(float(max_total_mb) * 1024 * 1024))
        files: list[tuple[float, int, Path]] = []

        for folder in (SOURCES_DIR, RENDERS_DIR):
            if not folder.exists():
                continue
            for p in folder.iterdir():
                try:
                    if not p.is_file():
                        continue
                    st = p.stat()
                    if (now - st.st_mtime) > max_age_sec:
                        p.unlink(missing_ok=True)
                    else:
                        files.append((st.st_mtime, st.st_size, p))
                except Exception:
                    pass

        total_bytes = sum(sz for _, sz, _ in files)
        if total_bytes > max_bytes:
            files.sort(key=lambda item: item[0])
            for _, sz, p in files:
                if total_bytes <= max_bytes:
                    break
                try:
                    p.unlink(missing_ok=True)
                    total_bytes -= sz
                except Exception:
                    pass
    except Exception:
        pass


def init_db() -> None:
    with get_conn() as conn:
        conn.executescript(
            """
            CREATE TABLE IF NOT EXISTS campaign_notes (
                campaign_id TEXT PRIMARY KEY,
                custom_brief TEXT NOT NULL DEFAULT '',
                bookmarked INTEGER NOT NULL DEFAULT 0,
                updated_at TEXT NOT NULL
            );

            CREATE TABLE IF NOT EXISTS sources (
                id TEXT PRIMARY KEY,
                campaign_id TEXT,
                filename TEXT NOT NULL,
                filepath TEXT NOT NULL,
                origin_type TEXT NOT NULL,
                origin_ref TEXT NOT NULL,
                duration_sec REAL NOT NULL DEFAULT 0,
                width INTEGER NOT NULL DEFAULT 0,
                height INTEGER NOT NULL DEFAULT 0,
                transcript_json TEXT,
                moments_json TEXT,
                created_at TEXT NOT NULL
            );

            CREATE TABLE IF NOT EXISTS renders (
                id TEXT PRIMARY KEY,
                campaign_id TEXT NOT NULL,
                source_id TEXT NOT NULL,
                filepath TEXT NOT NULL,
                url_path TEXT NOT NULL,
                start_sec REAL NOT NULL,
                end_sec REAL NOT NULL,
                duration_sec REAL NOT NULL,
                framing TEXT NOT NULL,
                hook_text TEXT NOT NULL DEFAULT '',
                watermark_text TEXT NOT NULL DEFAULT '',
                caption_text TEXT NOT NULL DEFAULT '',
                compliance_json TEXT NOT NULL DEFAULT '{}',
                created_at TEXT NOT NULL
            );
            """
        )
        conn.commit()


def get_campaign_note(campaign_id: str) -> dict[str, Any]:
    with get_conn() as conn:
        row = conn.execute(
            "SELECT campaign_id, custom_brief, bookmarked, updated_at FROM campaign_notes WHERE campaign_id = ?",
            (campaign_id,),
        ).fetchone()
    if not row:
        return {
            "campaign_id": campaign_id,
            "custom_brief": "",
            "bookmarked": False,
            "updated_at": None,
        }
    return {
        "campaign_id": row["campaign_id"],
        "custom_brief": row["custom_brief"],
        "bookmarked": bool(row["bookmarked"]),
        "updated_at": row["updated_at"],
    }


def upsert_campaign_note(
    campaign_id: str,
    custom_brief: str | None = None,
    bookmarked: bool | None = None,
) -> dict[str, Any]:
    existing = get_campaign_note(campaign_id)
    new_brief = existing["custom_brief"] if custom_brief is None else custom_brief
    new_bookmarked = existing["bookmarked"] if bookmarked is None else bookmarked
    now = utc_now_iso()
    with get_conn() as conn:
        conn.execute(
            """
            INSERT INTO campaign_notes (campaign_id, custom_brief, bookmarked, updated_at)
            VALUES (?, ?, ?, ?)
            ON CONFLICT(campaign_id) DO UPDATE SET
                custom_brief = excluded.custom_brief,
                bookmarked = excluded.bookmarked,
                updated_at = excluded.updated_at
            """,
            (campaign_id, new_brief, int(bool(new_bookmarked)), now),
        )
        conn.commit()
    return {
        "campaign_id": campaign_id,
        "custom_brief": new_brief,
        "bookmarked": bool(new_bookmarked),
        "updated_at": now,
    }


def get_bookmarked_ids() -> set[str]:
    with get_conn() as conn:
        rows = conn.execute("SELECT campaign_id FROM campaign_notes WHERE bookmarked = 1").fetchall()
    return {row["campaign_id"] for row in rows}


def insert_source(
    source_id: str,
    campaign_id: str | None,
    filename: str,
    filepath: str,
    origin_type: str,
    origin_ref: str,
    duration_sec: float,
    width: int,
    height: int,
) -> dict[str, Any]:
    now = utc_now_iso()
    with get_conn() as conn:
        conn.execute(
            """
            INSERT INTO sources (
                id, campaign_id, filename, filepath, origin_type, origin_ref,
                duration_sec, width, height, transcript_json, moments_json, created_at
            ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, NULL, NULL, ?)
            """,
            (
                source_id,
                campaign_id or "",
                filename,
                filepath,
                origin_type,
                origin_ref,
                duration_sec,
                width,
                height,
                now,
            ),
        )
        conn.commit()
    return get_source(source_id)  # type: ignore[return-value]


def _row_to_source(row: sqlite3.Row) -> dict[str, Any]:
    transcript = json.loads(row["transcript_json"]) if row["transcript_json"] else None
    moments = json.loads(row["moments_json"]) if row["moments_json"] else []
    filename = Path(row["filepath"]).name
    return {
        "id": row["id"],
        "campaign_id": row["campaign_id"],
        "filename": row["filename"],
        "filepath": row["filepath"],
        "url_path": f"/media/sources/{filename}",
        "origin_type": row["origin_type"],
        "origin_ref": row["origin_ref"],
        "duration_sec": row["duration_sec"],
        "width": row["width"],
        "height": row["height"],
        "transcript": transcript,
        "moments": moments,
        "created_at": row["created_at"],
    }


def get_source(source_id: str) -> dict[str, Any] | None:
    with get_conn() as conn:
        row = conn.execute("SELECT * FROM sources WHERE id = ?", (source_id,)).fetchone()
    return _row_to_source(row) if row else None


def list_sources(campaign_id: str | None = None) -> list[dict[str, Any]]:
    with get_conn() as conn:
        if campaign_id:
            rows = conn.execute(
                "SELECT * FROM sources WHERE campaign_id = ? ORDER BY created_at DESC",
                (campaign_id,),
            ).fetchall()
        else:
            rows = conn.execute("SELECT * FROM sources ORDER BY created_at DESC LIMIT 50").fetchall()
    return [item for item in (_row_to_source(r) for r in rows) if Path(item["filepath"]).is_file()]


def update_source_transcription(
    source_id: str,
    transcript: dict[str, Any],
    moments: list[dict[str, Any]],
) -> dict[str, Any] | None:
    with get_conn() as conn:
        conn.execute(
            "UPDATE sources SET transcript_json = ?, moments_json = ? WHERE id = ?",
            (json.dumps(transcript), json.dumps(moments), source_id),
        )
        conn.commit()
    return get_source(source_id)


def insert_render(
    render_id: str,
    campaign_id: str,
    source_id: str,
    filepath: str,
    url_path: str,
    start_sec: float,
    end_sec: float,
    duration_sec: float,
    framing: str,
    hook_text: str,
    watermark_text: str,
    caption_text: str,
    compliance: dict[str, Any],
) -> dict[str, Any]:
    now = utc_now_iso()
    with get_conn() as conn:
        conn.execute(
            """
            INSERT INTO renders (
                id, campaign_id, source_id, filepath, url_path,
                start_sec, end_sec, duration_sec, framing,
                hook_text, watermark_text, caption_text, compliance_json, created_at
            ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
            """,
            (
                render_id,
                campaign_id,
                source_id,
                filepath,
                url_path,
                start_sec,
                end_sec,
                duration_sec,
                framing,
                hook_text,
                watermark_text,
                caption_text,
                json.dumps(compliance),
                now,
            ),
        )
        conn.commit()
    return get_render(render_id)  # type: ignore[return-value]


def _row_to_render(row: sqlite3.Row) -> dict[str, Any]:
    return {
        "id": row["id"],
        "campaign_id": row["campaign_id"],
        "source_id": row["source_id"],
        "filepath": row["filepath"],
        "url_path": row["url_path"],
        "start_sec": row["start_sec"],
        "end_sec": row["end_sec"],
        "duration_sec": row["duration_sec"],
        "framing": row["framing"],
        "hook_text": row["hook_text"],
        "watermark_text": row["watermark_text"],
        "caption_text": row["caption_text"],
        "compliance": json.loads(row["compliance_json"]) if row["compliance_json"] else {},
        "created_at": row["created_at"],
    }


def get_render(render_id: str) -> dict[str, Any] | None:
    with get_conn() as conn:
        row = conn.execute("SELECT * FROM renders WHERE id = ?", (render_id,)).fetchone()
    return _row_to_render(row) if row else None


def list_renders(campaign_id: str | None = None) -> list[dict[str, Any]]:
    with get_conn() as conn:
        if campaign_id:
            rows = conn.execute(
                "SELECT * FROM renders WHERE campaign_id = ? ORDER BY created_at DESC",
                (campaign_id,),
            ).fetchall()
        else:
            rows = conn.execute("SELECT * FROM renders ORDER BY created_at DESC LIMIT 50").fetchall()
    return [item for item in (_row_to_render(r) for r in rows) if Path(item["filepath"]).is_file()]
