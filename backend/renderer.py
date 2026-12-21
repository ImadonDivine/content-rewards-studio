from __future__ import annotations

import os
import subprocess
import uuid
from pathlib import Path
from typing import Any

from .db import DATA_DIR, RENDERS_DIR
from .ingestor import probe_media

LOW_MEM_MODE = os.environ.get("LOW_MEM_MODE", "").strip().lower() in ("1", "true", "yes")


def _fmt_ass_time(sec: float) -> str:
    sec = max(0.0, sec)
    cs_total = int(round(sec * 100))
    h = cs_total // 360000
    rem = cs_total % 360000
    m = rem // 6000
    rem %= 6000
    s = rem // 100
    cs = rem % 100
    return f"{h}:{m:02d}:{s:02d}.{cs:02d}"


def _esc_ass(text: str) -> str:
    return (
        text.replace("\\", "\\\\")
        .replace("{", "(")
        .replace("}", ")")
        .replace("\r\n", " ")
        .replace("\n", "\\N")
    )


def generate_ass_subtitles(
    ass_path: Path,
    words: list[dict[str, Any]],
    start_sec: float,
    clip_dur: float,
    captions_enabled: bool = True,
    hook_text: str = "",
    watermark_text: str = "",
    highlight_color_bgr: str = "&H004FD3FF&",
) -> None:
    """Create a 1080x1920 ASS subtitle file with TikTok safe-zone dynamic word highlights, 2s hook box, and watermark."""
    lines = [
        "[Script Info]",
        "ScriptType: v4.00+",
        "PlayResX: 1080",
        "PlayResY: 1920",
        "WrapStyle: 1",
        "ScaledBorderAndShadow: yes",
        "",
        "[V4+ Styles]",
        "Format: Name, Fontname, Fontsize, PrimaryColour, SecondaryColour, OutlineColour, BackColour, Bold, Italic, Underline, StrikeOut, ScaleX, ScaleY, Spacing, Angle, BorderStyle, Outline, Shadow, Alignment, MarginL, MarginR, MarginV, Encoding",
        # Lower-center TikTok safe zone (MarginV=430 stays well above TikTok bottom description & right icons)
        "Style: Captions,DejaVu Sans,68,&H00FFFFFF,&H004FD3FF,&H00000000,&H80000000,-1,0,0,0,100,100,0,0,1,5,2,2,80,80,430,1",
        # Top safe-zone 2-second hook card (BorderStyle=3 opaque box; in libass OutlineColour is box fill when BorderStyle=3)
        "Style: HookBox,DejaVu Sans,52,&H00FFFFFF,&H00FFFFFF,&H2210151E,&H2210151E,-1,0,0,0,100,100,0,0,3,22,0,8,90,90,230,1",
        # Subtle creator credit / brand tag at top
        "Style: Watermark,DejaVu Sans,32,&H45FFFFFF,&H45FFFFFF,&H60000000,&H00000000,-1,0,0,0,100,100,0,0,1,3,1,8,80,80,145,1",
        "",
        "[Events]",
        "Format: Layer, Start, End, Style, Name, MarginL, MarginR, MarginV, Effect, Text",
    ]

    if hook_text.strip():
        hook_end = min(clip_dur, 2.60)
        lines.append(
            f"Dialogue: 2,{_fmt_ass_time(0.0)},{_fmt_ass_time(hook_end)},HookBox,,0,0,0,,{_esc_ass(hook_text.strip())}"
        )

    if watermark_text.strip():
        lines.append(
            f"Dialogue: 1,{_fmt_ass_time(0.0)},{_fmt_ass_time(clip_dur)},Watermark,,0,0,0,,{_esc_ass(watermark_text.strip())}"
        )

    if captions_enabled and words:
        rel_words: list[dict[str, Any]] = []
        end_sec = start_sec + clip_dur
        for w in words:
            ws = float(w.get("start", 0.0))
            we = float(w.get("end", 0.0))
            if we <= start_sec or ws >= end_sec:
                continue
            rs = max(0.0, ws - start_sec)
            re_ = min(clip_dur, we - start_sec)
            if re_ <= rs:
                re_ = min(clip_dur, rs + 0.12)
            tok = str(w.get("word") or "").strip()
            if tok:
                rel_words.append({"word": tok, "start": rs, "end": re_})

        # Group words into crisp 3-word (max ~24 chars) chunks
        groups: list[list[dict[str, Any]]] = []
        cur: list[dict[str, Any]] = []
        for rw in rel_words:
            cur_len = sum(len(x["word"]) + 1 for x in cur) + len(rw["word"])
            if cur and (len(cur) >= 3 or cur_len > 24):
                groups.append(cur)
                cur = [rw]
            else:
                cur.append(rw)
        if cur:
            groups.append(cur)

        for gi, grp in enumerate(groups):
            next_grp_start = groups[gi + 1][0]["start"] if gi + 1 < len(groups) else clip_dur
            for wi, w in enumerate(grp):
                ev_start = w["start"]
                if wi + 1 < len(grp):
                    ev_end = min(clip_dur, max(ev_start + 0.06, grp[wi + 1]["start"]))
                else:
                    ev_end = min(clip_dur, max(w["end"] + 0.12, min(next_grp_start, w["end"] + 0.35)))
                if ev_end <= ev_start:
                    continue

                rendered_tokens: list[str] = []
                for k, gw in enumerate(grp):
                    safe_w = _esc_ass(gw["word"])
                    if k == wi:
                        rendered_tokens.append(f"{{\\c{highlight_color_bgr}}}{safe_w}{{\\c&H00FFFFFF&}}")
                    else:
                        rendered_tokens.append(safe_w)
                dialogue_txt = " ".join(rendered_tokens)
                lines.append(
                    f"Dialogue: 0,{_fmt_ass_time(ev_start)},{_fmt_ass_time(ev_end)},Captions,,0,0,0,,{dialogue_txt}"
                )

    ass_path.write_text("\n".join(lines) + "\n", encoding="utf-8")


def render_tiktok_clip(
    source_path: str,
    source_meta: dict[str, Any],
    words: list[dict[str, Any]],
    start_sec: float,
    end_sec: float,
    framing: str = "blur_stack",
    captions_enabled: bool = True,
    hook_text: str = "",
    watermark_text: str = "",
    polish_transform: bool = True,
) -> dict[str, Any]:
    RENDERS_DIR.mkdir(parents=True, exist_ok=True)
    DATA_DIR.mkdir(parents=True, exist_ok=True)

    render_id = uuid.uuid4().hex[:12]
    out_mp4 = RENDERS_DIR / f"tiktok_{render_id}.mp4"
    ass_file = DATA_DIR / f"subs_{render_id}.ass"

    total_dur = float(source_meta.get("duration_sec") or 0.0)
    start_sec = max(0.0, float(start_sec))
    end_sec = min(total_dur, float(end_sec)) if total_dur > 0 else float(end_sec)
    clip_dur = round(max(1.0, end_sec - start_sec), 3)

    generate_ass_subtitles(
        ass_path=ass_file,
        words=words,
        start_sec=start_sec,
        clip_dur=clip_dur,
        captions_enabled=captions_enabled,
        hook_text=hook_text,
        watermark_text=watermark_text,
    )

    escaped_ass = str(ass_file).replace("\\", "/").replace(":", "\\:")

    if framing == "crop":
        base_filter = "scale=1080:1920:force_original_aspect_ratio=increase,crop=1080:1920,setsar=1"
    else:
        # blur_stack: full-width subject centered cleanly over blurred darkened 9:16 canvas
        base_filter = (
            "split[bg][fg];"
            "[bg]scale=1080:1920:force_original_aspect_ratio=increase,crop=1080:1920,boxblur=24:4,eq=brightness=-0.18:saturation=1.15[bg2];"
            "[fg]scale=1080:-2:force_original_aspect_ratio=decrease[fg2];"
            "[bg2][fg2]overlay=(W-w)/2:(H-h)/2,setsar=1"
        )

    polish_filter = ",eq=contrast=1.04:saturation=1.06,unsharp=3:3:0.35" if polish_transform else ""
    vf_chain = f"[0:v]{base_filter}{polish_filter},ass='{escaped_ass}'[vout]"

    has_audio = bool(source_meta.get("has_audio", True))
    try:
        # Probe source audio dynamically in case source_meta came from SQLite without has_audio
        live_probe = probe_media(source_path)
        has_audio = bool(live_probe.get("has_audio", True))
    except Exception:
        pass

    cmd = [
        "ffmpeg",
        "-y",
    ]
    if LOW_MEM_MODE:
        cmd.extend(["-threads", "1", "-filter_complex_threads", "1"])
    cmd.extend(
        [
            "-ss",
            f"{start_sec:.3f}",
            "-i",
            source_path,
        ]
    )
    if not has_audio:
        cmd.extend(["-f", "lavfi", "-i", "anullsrc=channel_layout=stereo:sample_rate=44100"])

    enc_args = (
        [
            "-c:v",
            "libx264",
            "-threads",
            "1",
            "-preset",
            "ultrafast",
            "-crf",
            "23",
            "-x264-params",
            "rc-lookahead=10:ref=1",
        ]
        if LOW_MEM_MODE
        else [
            "-c:v",
            "libx264",
            "-preset",
            "veryfast",
            "-crf",
            "22",
        ]
    )

    cmd.extend(
        [
            "-t",
            f"{clip_dur:.3f}",
            "-filter_complex",
            vf_chain,
            "-map",
            "[vout]",
            "-map",
            "0:a" if has_audio else "1:a",
            *enc_args,
            "-pix_fmt",
            "yuv420p",
            "-r",
            "30",
            "-c:a",
            "aac",
            "-b:a",
            "128k",
            "-movflags",
            "+faststart",
            str(out_mp4),
        ]
    )

    try:
        res = subprocess.run(cmd, capture_output=True, text=True, timeout=180)
        if res.returncode != 0 or not out_mp4.exists():
            raise RuntimeError(f"FFmpeg render failed: {res.stderr[-500:]}")
        out_probe = probe_media(out_mp4)
    finally:
        ass_file.unlink(missing_ok=True)

    return {
        "render_id": render_id,
        "filepath": str(out_mp4),
        "url_path": f"/media/renders/{out_mp4.name}",
        "probe": out_probe,
    }
