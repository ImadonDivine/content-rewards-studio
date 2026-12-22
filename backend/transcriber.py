from __future__ import annotations

import ctypes
import gc
import os
import re
import subprocess
import uuid
import wave
from pathlib import Path
from typing import Any

import numpy as np
from faster_whisper import WhisperModel

from .db import DATA_DIR

LOW_MEM_MODE = os.environ.get("LOW_MEM_MODE", "").strip().lower() in ("1", "true", "yes")
_whisper_model: WhisperModel | None = None

HOOK_TRIGGER_RE = re.compile(
    r"\b(stop|secret|mistake|never|always|million|thousand|hundred|crazy|insane|truth|nobody|why|how|wait|watch|biggest|ninety)\b|\?",
    re.IGNORECASE,
)


def get_whisper_model() -> WhisperModel:
    global _whisper_model
    if _whisper_model is None:
        _whisper_model = WhisperModel("tiny.en", device="cpu", compute_type="int8")
    return _whisper_model


def _make_hook_headline(text: str) -> str:
    clean = re.sub(r"\s+", " ", text).strip()
    if not clean:
        return "Watch This Moment"
    # Take first strong sentence or up to 8 words
    first_clause = re.split(r"[.!?]", clean)[0].strip() or clean
    words = first_clause.split()
    if len(words) > 8:
        words = words[:8]
    headline = " ".join(words).strip(" ,;:-")
    return headline.upper() if len(headline) <= 44 else headline[:44].rstrip() + "..."


def suggest_clip_moments(
    words: list[dict[str, Any]],
    segments: list[dict[str, Any]],
    total_duration: float,
    min_dur: int = 8,
    max_dur: int = 58,
    default_hook: str = "WATCH THIS MOMENT",
) -> list[dict[str, Any]]:
    clean_default_hook = (default_hook or "WATCH THIS MOMENT").strip()[:48] or "WATCH THIS MOMENT"
    if not words:
        end = min(total_duration, max(float(min_dur), min(30.0, float(max_dur))))
        return [
            {
                "rank": 1,
                "start_sec": 0.0,
                "end_sec": round(end, 2),
                "duration_sec": round(end, 2),
                "score": 72.0,
                "hook_suggestion": clean_default_hook,
                "transcript_excerpt": " ".join(s.get("text", "") for s in segments)[:220],
            }
        ]

    target_min = max(6.0, min(float(min_dur), max(6.0, total_duration - 0.5)))
    target_max = min(float(max_dur), max(target_min + 2.0, min(42.0, total_duration)))

    # If the source clip itself fits comfortably inside the allowed window, include the full usable span
    candidates: list[dict[str, Any]] = []
    if total_duration <= float(max_dur) and total_duration >= target_min:
        full_text = " ".join(w["word"].strip() for w in words)
        speech_span = (words[-1]["end"] + 0.25) - max(0.0, words[0]["start"] - 0.15)
        start_full = 0.0 if speech_span < target_min else max(0.0, round(words[0]["start"] - 0.15, 2))
        end_full = round(total_duration, 2) if speech_span < target_min else min(round(total_duration, 2), round(words[-1]["end"] + 0.25, 2))
        candidates.append(
            {
                "start_sec": start_full,
                "end_sec": end_full,
                "text": full_text,
                "words": words,
            }
        )

    # Build sliding windows starting at sentence/segment starts or every ~5 words
    start_indices = [0]
    for i in range(1, len(words)):
        prev = words[i - 1]["word"].strip()
        if prev.endswith((".", "!", "?")) or (words[i]["start"] - words[i - 1]["end"] > 0.45):
            start_indices.append(i)
    if len(start_indices) < 4 and len(words) > 12:
        for i in range(0, len(words) - 8, 6):
            if i not in start_indices:
                start_indices.append(i)

    for si in start_indices:
        s_time = max(0.0, words[si]["start"] - 0.12)
        for ei in range(si + 4, len(words)):
            e_time = min(total_duration, words[ei]["end"] + 0.2)
            dur = e_time - s_time
            if dur < target_min:
                continue
            if dur > target_max:
                break
            is_sentence_end = words[ei]["word"].strip().endswith((".", "!", "?")) or ei == len(words) - 1
            if is_sentence_end or dur >= target_min + 4.0:
                slice_words = words[si : ei + 1]
                txt = " ".join(w["word"].strip() for w in slice_words)
                candidates.append(
                    {
                        "start_sec": round(s_time, 2),
                        "end_sec": round(e_time, 2),
                        "text": txt,
                        "words": slice_words,
                    }
                )

    scored: list[dict[str, Any]] = []
    for cand in candidates:
        dur = max(1.0, cand["end_sec"] - cand["start_sec"])
        w_count = len(cand["words"])
        wps = w_count / dur
        # Sweet spot speech pace: 2.2 - 3.6 words/sec
        pace_score = max(0.0, 30.0 - abs(wps - 2.8) * 14.0)
        opening_text = " ".join(w["word"].strip() for w in cand["words"][:12])
        hook_hits = len(HOOK_TRIGGER_RE.findall(opening_text))
        hook_score = min(35.0, hook_hits * 12.0)
        clean_end = 15.0 if cand["text"].rstrip().endswith((".", "!", "?")) else 4.0
        # Prefer punchy 15-32s TikTok lengths
        len_score = 20.0 if 14.0 <= dur <= 34.0 else 12.0
        total_score = round(min(99.0, pace_score + hook_score + clean_end + len_score), 1)
        scored.append(
            {
                "start_sec": cand["start_sec"],
                "end_sec": cand["end_sec"],
                "duration_sec": round(dur, 2),
                "score": total_score,
                "hook_suggestion": _make_hook_headline(opening_text),
                "transcript_excerpt": cand["text"][:260],
            }
        )

    scored.sort(key=lambda x: x["score"], reverse=True)
    selected: list[dict[str, Any]] = []
    for item in scored:
        # Keep non-overlapping or meaningfully distinct windows
        too_close = any(
            abs(item["start_sec"] - prev["start_sec"]) < 3.0 and abs(item["end_sec"] - prev["end_sec"]) < 3.0
            for prev in selected
        )
        if not too_close:
            selected.append(item)
        if len(selected) >= 3:
            break

    for idx, item in enumerate(selected, start=1):
        item["rank"] = idx

    if not selected:
        end = min(total_duration, max(float(min_dur), min(30.0, float(max_dur))))
        return [
            {
                "rank": 1,
                "start_sec": 0.0,
                "end_sec": round(end, 2),
                "duration_sec": round(end, 2),
                "score": 68.0,
                "hook_suggestion": clean_default_hook,
                "transcript_excerpt": " ".join(s.get("text", "") for s in segments)[:220],
            }
        ]

    return selected


def transcribe_source_video(
    filepath: str,
    total_duration: float,
    min_dur: int = 8,
    max_dur: int = 58,
    default_hook: str = "WATCH THIS MOMENT",
) -> tuple[dict[str, Any], list[dict[str, Any]]]:
    DATA_DIR.mkdir(parents=True, exist_ok=True)
    tmp_wav = DATA_DIR / f"asr_{uuid.uuid4().hex[:10]}.wav"

    try:
        ff_cmd = [
            "ffmpeg",
            "-y",
            "-i",
            filepath,
            "-vn",
            "-acodec",
            "pcm_s16le",
            "-ac",
            "1",
            "-ar",
            "16000",
            str(tmp_wav),
        ]
        res = subprocess.run(ff_cmd, capture_output=True, text=True, timeout=60)
        if res.returncode != 0 or not tmp_wav.exists():
            err_low = (res.stderr or "").lower()
            no_audio_tokens = (
                "does not contain any stream",
                "matches no streams",
                "output file #0 does not contain any stream",
                "no audio",
            )
            if any(tok in err_low for tok in no_audio_tokens):
                empty_transcript = {
                    "language": "en",
                    "full_text": "",
                    "segments": [],
                    "words": [],
                }
                moments = suggest_clip_moments(
                    [],
                    [],
                    total_duration,
                    min_dur=min_dur,
                    max_dur=max_dur,
                    default_hook=default_hook,
                )
                return empty_transcript, moments
            raise RuntimeError(f"Audio extraction failed: {res.stderr[-300:]}")

        if tmp_wav.stat().st_size <= 44:
            empty_transcript = {
                "language": "en",
                "full_text": "",
                "segments": [],
                "words": [],
            }
            moments = suggest_clip_moments(
                [],
                [],
                total_duration,
                min_dur=min_dur,
                max_dur=max_dur,
                default_hook=default_hook,
            )
            return empty_transcript, moments

        with wave.open(str(tmp_wav), "rb") as wf:
            raw_frames = wf.readframes(wf.getnframes())
        if not raw_frames:
            empty_transcript = {
                "language": "en",
                "full_text": "",
                "segments": [],
                "words": [],
            }
            moments = suggest_clip_moments(
                [],
                [],
                total_duration,
                min_dur=min_dur,
                max_dur=max_dur,
                default_hook=default_hook,
            )
            return empty_transcript, moments
        audio_np = np.frombuffer(raw_frames, dtype=np.int16).astype(np.float32) / 32768.0
        del raw_frames

        local_model: WhisperModel | None = None
        try:
            if LOW_MEM_MODE:
                local_model = WhisperModel(
                    "tiny.en",
                    device="cpu",
                    compute_type="int8",
                    cpu_threads=1,
                    num_workers=1,
                )
                model = local_model
            else:
                model = get_whisper_model()

            raw_segments, info = model.transcribe(
                audio_np,
                word_timestamps=True,
                vad_filter=True,
            )

            segments: list[dict[str, Any]] = []
            words: list[dict[str, Any]] = []
            for idx, seg in enumerate(raw_segments):
                seg_text = (seg.text or "").strip()
                segments.append(
                    {
                        "id": idx,
                        "start": round(float(seg.start), 3),
                        "end": round(float(seg.end), 3),
                        "text": seg_text,
                    }
                )
                if seg.words:
                    for w in seg.words:
                        tok = (w.word or "").strip()
                        if tok:
                            words.append(
                                {
                                    "word": tok,
                                    "start": round(float(w.start), 3),
                                    "end": round(float(w.end), 3),
                                }
                            )
            lang = getattr(info, "language", "en")
        finally:
            del audio_np
            if local_model is not None:
                del local_model
                model = None  # type: ignore[assignment]
                gc.collect()
                try:
                    ctypes.CDLL("libc.so.6").malloc_trim(0)
                except Exception:
                    pass

        full_text = " ".join(s["text"] for s in segments).strip()
        transcript = {
            "language": lang,
            "full_text": full_text,
            "segments": segments,
            "words": words,
        }
        moments = suggest_clip_moments(
            words,
            segments,
            total_duration,
            min_dur=min_dur,
            max_dur=max_dur,
            default_hook=default_hook,
        )
        return transcript, moments
    finally:
        tmp_wav.unlink(missing_ok=True)
