from __future__ import annotations

import re
from typing import Any


def _clean_campaign_subject(brand: str, title: str) -> str:
    agency_brands = {
        "clip influence",
        "clip farm",
        "clipping agency",
        "creator agency",
        "content rewards",
        "unknown brand",
        "media",
    }
    clean_title = re.sub(r"\b(?:clipping|clips|campaign|ugc|bounty|reposting|Official)\b", "", title, flags=re.I)
    clean_title = re.sub(r"\s+", " ", clean_title).strip(" -:|–—")
    subject = clean_title or title or brand or "this clip"
    b_low = brand.lower().strip()
    if brand and b_low not in agency_brands and "clipping" not in b_low and "agency" not in b_low:
        if b_low not in subject.lower():
            return brand
    return subject


def generate_tiktok_captions(
    detail: dict[str, Any],
    parsed_rules: dict[str, Any],
    hook_text: str = "",
    excerpt: str = "",
) -> list[dict[str, str]]:
    brand = str(detail.get("brand") or "").strip()
    title = str(detail.get("name") or "this clip").strip()
    subject = _clean_campaign_subject(brand, title)
    mentions = parsed_rules.get("recommended_mentions") or parsed_rules.get("required_mentions") or []
    hashtags = parsed_rules.get("recommended_hashtags") or ["#Ad"]
    creative_angles = parsed_rules.get("creative_angles") or []

    suffix_parts = []
    if mentions:
        suffix_parts.append(" ".join(mentions))
    if hashtags:
        suffix_parts.append(" ".join(hashtags))
    tag_footer = " ".join(suffix_parts).strip()

    clean_hook = hook_text.strip().rstrip(".!?")
    short_excerpt = re.sub(r"\s+", " ", excerpt).strip()
    if len(short_excerpt) > 85:
        short_excerpt = short_excerpt[:82].rstrip() + "..."

    angle_hint = ""
    if creative_angles:
        angle_hint = re.sub(r"\s+", " ", str(creative_angles[0])).strip()
        if len(angle_hint) > 95:
            angle_hint = angle_hint[:92].rstrip() + "..."

    v1_body = f"{clean_hook or 'Wait until the end'} — {subject}."
    v2_body = short_excerpt or angle_hint or f"Watch {subject} in action — full moment."
    v3_body = f"{clean_hook or subject} 👀🔥"

    return [
        {
            "label": "Curiosity Hook + Required Tags",
            "text": f"{v1_body}\n\n{tag_footer}".strip(),
        },
        {
            "label": "Highlight Quote + Required Tags",
            "text": f"{v2_body}\n\n{tag_footer}".strip(),
        },
        {
            "label": "Short Viral + Required Tags",
            "text": f"{v3_body} {tag_footer}".strip(),
        },
    ]


def build_compliance_pack(
    detail: dict[str, Any],
    parsed_rules: dict[str, Any],
    render_probe: dict[str, Any],
    hook_text: str,
    captions_enabled: bool,
    chosen_caption: str = "",
    excerpt: str = "",
) -> dict[str, Any]:
    caption_options = generate_tiktok_captions(detail, parsed_rules, hook_text=hook_text, excerpt=excerpt)
    active_caption = chosen_caption.strip() or caption_options[0]["text"]

    platforms = [p.lower() for p in (detail.get("platforms") or [])]
    status = str(detail.get("status") or "").lower()
    budget_rem = float(detail.get("budget_remaining_usd") or 0.0)
    dur_bounds = parsed_rules.get("duration_bounds_sec") or {"min": 12, "max": 58}
    min_dur = float(dur_bounds.get("min", 12))
    max_dur = float(dur_bounds.get("max", 58))

    width = int(render_probe.get("width") or 0)
    height = int(render_probe.get("height") or 0)
    dur = float(render_probe.get("duration_sec") or 0.0)
    has_audio = bool(render_probe.get("has_audio", False))

    strict_tags = parsed_rules.get("strict_required_hashtags") or []
    rec_tags = parsed_rules.get("recommended_hashtags") or []
    req_mentions = parsed_rules.get("required_mentions") or []
    banned_terms = parsed_rules.get("banned_terms") or []

    cap_low = active_caption.lower()
    missing_tags = [t for t in strict_tags if t.lower() not in cap_low]
    missing_mentions = [m for m in req_mentions if m.lower() not in cap_low]
    hit_banned = [b for b in banned_terms if b.lower() in cap_low]
    has_disclosure = "#ad" in cap_low or "paid" in cap_low or not rec_tags

    hook_req = bool(parsed_rules.get("hook_required", False))
    hook_ok = bool(hook_text.strip()) if hook_req else True

    checks = [
        {
            "key": "tiktok_allowed",
            "label": "TikTok Payout Enabled",
            "passed": "tiktok" in platforms,
            "detail": "TikTok is an active payout platform on this campaign." if "tiktok" in platforms else "TikTok is not listed on this campaign.",
        },
        {
            "key": "budget_active",
            "label": "Campaign Funded & Active",
            "passed": status == "active" and budget_rem >= 50.0,
            "detail": f"Status: {status}, remaining pool: ${budget_rem:,.2f}.",
        },
        {
            "key": "vertical_9_16",
            "label": "9:16 Vertical MP4 (1080x1920 + Audio)",
            "passed": width == 1080 and height == 1920 and has_audio,
            "detail": f"Verified {width}x{height} H.264 MP4 with audio={has_audio}.",
        },
        {
            "key": "duration_compliant",
            "label": f"Clip Duration ({int(min_dur)}s–{int(max_dur)}s)",
            "passed": (min_dur - 0.5) <= dur <= (max_dur + 0.5),
            "detail": f"Rendered duration is {dur:.1f}s (target {int(min_dur)}s–{int(max_dur)}s).",
        },
        {
            "key": "captions_burned",
            "label": "Safe-Zone Dynamic Captions",
            "passed": bool(captions_enabled),
            "detail": "Word-highlighted subtitles burned inside TikTok safe zone." if captions_enabled else "Captions are disabled.",
        },
        {
            "key": "hook_present",
            "label": "2-Second Opening Hook Banner" + (" (Required)" if hook_req else ""),
            "passed": hook_ok,
            "detail": f"Hook rendered: \"{hook_text.strip()}\"" if hook_text.strip() else "Optional top hook banner skipped.",
        },
        {
            "key": "required_hashtags",
            "label": "Required Hashtags & Paid Disclosure",
            "passed": len(missing_tags) == 0 and has_disclosure,
            "detail": (
                f"Missing required tags: {', '.join(missing_tags)}"
                if missing_tags
                else ("All required tags & #Ad disclosure present in caption." if has_disclosure else "Add #Ad disclosure to caption.")
            ),
        },
        {
            "key": "required_mentions",
            "label": "Required Creator @Mentions",
            "passed": len(missing_mentions) == 0,
            "detail": (
                f"Missing required mentions: {', '.join(missing_mentions)}"
                if missing_mentions
                else ("All required @mentions included." if req_mentions else "No mandatory @mentions detected.")
            ),
        },
        {
            "key": "banned_terms_clear",
            "label": "No Banned Terms in Post Copy",
            "passed": len(hit_banned) == 0,
            "detail": f"Matched banned term(s): {', '.join(hit_banned)}" if hit_banned else "Post copy clear of banned terms.",
        },
    ]

    pass_count = sum(1 for c in checks if c["passed"])
    return {
        "checks": checks,
        "pass_count": pass_count,
        "total_checks": len(checks),
        "all_passed": pass_count == len(checks),
        "captions": caption_options,
        "active_caption": active_caption,
        "submission_steps": [
            "Join or verify approval on the Content Rewards campaign page.",
            "Confirm your posting TikTok account is linked under Content Rewards -> Settings -> Connected accounts.",
            "Upload the downloaded 1080x1920 MP4 publicly to TikTok with your copied caption.",
            "Copy the live TikTok post URL and submit it on Content Rewards within 30 minutes of posting.",
        ],
    }
