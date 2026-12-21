from __future__ import annotations

import re
from typing import Any

URL_RE = re.compile(r"https?://[^\s\)\]>\"']+")
HASHTAG_RE = re.compile(r"(?<![A-Za-z0-9_])#[A-Za-z][A-Za-z0-9_]{1,40}")
MENTION_RE = re.compile(r"(?<![A-Za-z0-9_.])@[A-Za-z0-9_.]{2,40}")
EMAIL_RE = re.compile(r"[A-Za-z0-9._%+-]+@[A-Za-z0-9.-]+\.[A-Za-z]{2,}")

RANGE_SEC_RE = re.compile(
    r"\b(\d{1,3})\s*(?:-|to|–|—)\s*(\d{1,3})\s*(?:s|sec|secs|seconds)\b",
    re.IGNORECASE,
)
MIN_SEC_RE = re.compile(r"(?:min(?:imum)?|at\s+least)\s*(\d{1,3})\s*(?:s|sec|secs|seconds)\b", re.IGNORECASE)
MAX_SEC_RE = re.compile(r"(?:max(?:imum)?|under|up\s+to|less\s+than)\s*(\d{1,3})\s*(?:s|sec|secs|seconds)\b", re.IGNORECASE)
HOOK_RE = re.compile(
    r"(hook|first\s+\d+\s+seconds?|on[- ]?screen\s+text|text\s+hook|opening\s+hook)",
    re.IGNORECASE,
)
GEO_RE = re.compile(
    r"(\d{1,3}\s*%\+?\s*(?:us|uk|tier\s*1|ca|au)[^.\n]*|by\s+viewer\s+country[^.\n]*|tier\s*1\s+audience[^.\n]*)",
    re.IGNORECASE,
)
BANNED_LINE_RE = re.compile(
    r"\b(no\s+|do\s+not|don['’]t|never|banned|prohibited|forbidden|avoid|only\s+approved|must\s+not)\b",
    re.IGNORECASE,
)
ACCOUNT_GATE_RE = re.compile(
    r"(\b\d+[kK]?\+?\s*followers?\b|min(?:imum)?\s+followers|account\s*age|old\s*account|warm(?:ed)?\s*account|established\s*account|existing\s*audience|\bfan\s*page\b|dedicated\s+page)",
    re.IGNORECASE,
)


def _classify_url(url: str) -> str:
    low = url.lower()
    if "drive.google.com" in low or "docs.google.com" in low:
        return "gdrive"
    if "youtube.com" in low or "youtu.be" in low:
        return "youtube"
    if "kick.com" in low or "twitch.tv" in low:
        return "stream"
    if "tiktok.com" in low:
        return "tiktok"
    if "instagram.com" in low:
        return "instagram"
    if "dropbox.com" in low or "mega.nz" in low or "frame.io" in low:
        return "cloud_folder"
    return "other"


def parse_campaign_requirements(detail: dict[str, Any], custom_brief: str = "") -> dict[str, Any]:
    public_desc = str(detail.get("description") or "").strip()
    combined = "\n".join(part for part in [public_desc, custom_brief.strip()] if part).strip()

    # Strip emails before extracting @mentions so emails aren't treated as handles
    no_emails = EMAIL_RE.sub(" ", combined)

    strict_hashtags: list[str] = []
    seen_tags: set[str] = set()
    for m in HASHTAG_RE.finditer(combined):
        tag = m.group(0)
        low = tag.lower()
        if low not in seen_tags:
            seen_tags.add(low)
            strict_hashtags.append(tag)

    mentions: list[str] = []
    seen_mentions: set[str] = set()
    for m in MENTION_RE.finditer(no_emails):
        handle = m.group(0).rstrip(".,;:!?")
        low = handle.lower()
        if low not in seen_mentions:
            seen_mentions.add(low)
            mentions.append(handle)

    # Mine proven hashtags and @mentions from winning top_clips titles
    ignore_clip_mentions = {"@fyp", "@viral", "@tiktok", "@foryou", "@foryoupage"}
    ignore_clip_hashtags = {"#fyp", "#viral", "#foryou", "#foryoupage", "#tiktok"}
    observed_clip_hashtags: list[str] = []
    seen_obs_tags: set[str] = set()
    observed_clip_mentions: list[str] = []
    seen_obs_mentions: set[str] = set()

    for clip in detail.get("top_clips") or []:
        if not isinstance(clip, dict):
            continue
        clip_text = EMAIL_RE.sub(" ", str(clip.get("title") or "").strip())
        if not clip_text:
            continue
        for m in HASHTAG_RE.finditer(clip_text):
            tag = m.group(0)
            low = tag.lower()
            if low in ignore_clip_hashtags or low in seen_obs_tags:
                continue
            seen_obs_tags.add(low)
            observed_clip_hashtags.append(tag)
        for m in MENTION_RE.finditer(clip_text):
            handle = m.group(0).rstrip(".,;:!?")
            low = handle.lower()
            if len(handle) < 3 or low in ignore_clip_mentions or low in seen_obs_mentions:
                continue
            seen_obs_mentions.add(low)
            observed_clip_mentions.append(handle)

    recommended_hashtags = list(strict_hashtags)
    seen_rec_tags = set(seen_tags)
    for tag in observed_clip_hashtags:
        low = tag.lower()
        if low not in seen_rec_tags and len(recommended_hashtags) < 7:
            seen_rec_tags.add(low)
            recommended_hashtags.append(tag)
    if "#ad" not in seen_rec_tags:
        recommended_hashtags.append("#Ad")

    recommended_mentions = list(mentions)
    seen_rec_mentions = set(seen_mentions)
    for handle in observed_clip_mentions:
        low = handle.lower()
        if low not in seen_rec_mentions and len(recommended_mentions) < 4:
            seen_rec_mentions.add(low)
            recommended_mentions.append(handle)

    source_links: list[dict[str, str]] = []
    seen_urls: set[str] = set()
    for m in URL_RE.finditer(combined):
        u = m.group(0).rstrip(".,;:!?")
        if u not in seen_urls:
            seen_urls.add(u)
            source_links.append({"url": u, "kind": _classify_url(u)})

    # Duration bounds
    min_sec = 8
    max_sec = 58
    explicit_duration = False
    rm = RANGE_SEC_RE.search(combined)
    if rm:
        a, b = int(rm.group(1)), int(rm.group(2))
        if 3 <= a < b <= 180:
            min_sec, max_sec = a, b
            explicit_duration = True
    else:
        mn = MIN_SEC_RE.search(combined)
        mx = MAX_SEC_RE.search(combined)
        if mn:
            min_sec = max(3, int(mn.group(1)))
            explicit_duration = True
        if mx:
            max_sec = min(180, int(mx.group(1)))
            explicit_duration = True
        if min_sec >= max_sec:
            max_sec = max(min_sec + 15, 58)

    # Hook instruction
    hook_required = False
    hook_notes: list[str] = []
    for line in combined.splitlines():
        if HOOK_RE.search(line):
            hook_required = True
            hook_notes.append(line.strip())

    # Geo / audience rules
    geo_rules: list[str] = []
    if detail.get("geo_priced"):
        geo_rules.append("Campaign uses geo-priced rates (payout varies by viewer country).")
    for m in GEO_RE.finditer(combined):
        txt = m.group(0).strip()
        if txt and txt not in geo_rules:
            geo_rules.append(txt)

    # Banned / negative rules
    banned_rules: list[str] = []
    for raw_line in combined.splitlines():
        line = raw_line.strip(" -•*\t")
        if line and BANNED_LINE_RE.search(line) and line not in banned_rules:
            banned_rules.append(line)

    # Extract explicit banned terms (e.g. "no other brands or phones", "banned: ...")
    banned_terms: list[str] = []
    for m in re.finditer(r"(?:banned\s+(?:words?|terms?|claims?)\s*[:\-]\s*)([^\n]+)", combined, re.I):
        for token in re.split(r"[,;/]", m.group(1)):
            clean = token.strip()
            if clean:
                banned_terms.append(clean)

    brief_counts = detail.get("brief_counts") or {}
    hidden_rules_count = int(brief_counts.get("contentRules") or 0) + int(brief_counts.get("creatorRequirements") or 0)
    hidden_refs_count = int(brief_counts.get("references") or 0)

    account_rules = [
        "Post publicly from a TikTok account connected in Content Rewards Settings BEFORE posting.",
        "Submit your live TikTok post URL on Content Rewards within 30 minutes of publishing.",
    ]
    if detail.get("pre_approval"):
        account_rules.insert(0, "PRE-APPROVAL REQUIRED: This campaign asks for draft/pre-approval before posting publicly.")
    if detail.get("requires_application"):
        account_rules.insert(0, "APPLICATION REQUIRED: Apply and get accepted on Content Rewards before submitting clips.")
    if detail.get("max_submissions_per_user"):
        account_rules.append(f"Submission cap: maximum {detail['max_submissions_per_user']} submissions per creator.")
    if hidden_rules_count > 0 or hidden_refs_count > 0:
        if not custom_brief.strip():
            account_rules.append(
                f"Campaign page lists {hidden_rules_count} creator/content rule item(s) and {hidden_refs_count} reference asset(s) behind join/sign-in — paste the full brief text below once joined to enforce every rule automatically."
            )

    new_account_warnings: list[str] = []
    if detail.get("requires_application"):
        new_account_warnings.append(
            "Manual application required — brand-new TikTok accounts without post history risk rejection."
        )
    if detail.get("pre_approval"):
        new_account_warnings.append(
            "Draft pre-approval required before posting publicly — adds review friction before clips go live."
        )

    gate_matches: list[str] = []
    seen_gates: set[str] = set()
    for m in ACCOUNT_GATE_RE.finditer(combined):
        phrase = m.group(0).strip()
        low = phrase.lower()
        if phrase and low not in seen_gates:
            seen_gates.add(low)
            gate_matches.append(phrase)
    if gate_matches:
        new_account_warnings.append(
            f"Account/follower gate detected ({', '.join(gate_matches[:3])}) — may disqualify brand-new accounts."
        )

    if geo_rules:
        new_account_warnings.append(
            "Geo / Tier-1 viewer country requirements detected — difficult for unestablished new TikTok accounts."
        )

    if int(detail.get("approved_submission_count") or 0) == 0:
        new_account_warnings.append(
            "0 approved clips so far (unproven review queue) — no confirmed track record of approvals yet."
        )

    for payout in detail.get("payout_breakdown") or []:
        if not isinstance(payout, dict):
            continue
        if str(payout.get("platform") or "").lower() == "tiktok":
            min_views = payout.get("min_views_to_qualify")
            if min_views is not None and int(min_views) > 2500:
                new_account_warnings.append(
                    f"High minimum view threshold ({int(min_views):,}+ views on TikTok required before qualifying for review/payout)."
                )
                break

    # Extract actionable creative angles / brief talking points from combined brief (excluding payout/URL boilerplate)
    creative_angles: list[str] = []
    seen_angles: set[str] = set()
    boilerplate_line_re = re.compile(
        r"(?:\b(?:cpm|rpm|payout\s*(?:rate|model|cap)?|max\s*payout|minimum\s*views|min\s*views|"
        r"total\s*budget|remaining\s*pool|join\s*(?:our\s*)?discord|discord\.gg|submit\s*your\s*link|"
        r"https?://|www\.)\b|\$\s*\d+(?:\.\d+)?\s*/\s*1[,.]?000)",
        re.I,
    )
    if combined:
        raw_lines = [ln.strip() for ln in combined.splitlines()]
        candidates: list[str] = []
        for ln in raw_lines:
            cleaned = re.sub(r"^(?:[#>*\-•\d.)]+\s*)+", "", ln).strip()
            cleaned = re.sub(r"\*{1,2}([^*]+)\*{1,2}", r"\1", cleaned).strip()
            if not cleaned:
                continue
            for sent in re.split(r"(?<=[.!?])\s+", cleaned):
                s = re.sub(r"\s+", " ", sent).strip()
                if s:
                    candidates.append(s)
        for s in candidates:
            if len(s) < 18 or len(s) > 260:
                continue
            if URL_RE.search(s) or boilerplate_line_re.search(s):
                continue
            if s.endswith(":") and len(s.split()) <= 4:
                continue
            low = s.lower()
            if low in seen_angles:
                continue
            seen_angles.add(low)
            creative_angles.append(s)
            if len(creative_angles) >= 5:
                break

    brief_counts = detail.get("brief_counts") if isinstance(detail.get("brief_counts"), dict) else {}
    unlocked_text = str(detail.get("unlocked_requirements_text") or "").strip()
    refs_list = detail.get("reference_materials") if isinstance(detail.get("reference_materials"), list) else []
    locked_rules_count = (
        0
        if (unlocked_text or custom_brief.strip())
        else (int(brief_counts.get("contentRules") or 0) + int(brief_counts.get("creatorRequirements") or 0))
    )
    locked_references_count = max(0, int(brief_counts.get("references") or 0) - len(refs_list))

    return {
        "strict_required_hashtags": strict_hashtags,
        "recommended_hashtags": recommended_hashtags,
        "required_mentions": mentions,
        "recommended_mentions": recommended_mentions,
        "observed_clip_hashtags": observed_clip_hashtags,
        "observed_clip_mentions": observed_clip_mentions,
        "content_types": list(detail.get("content_types") or []),
        "creator_types": list(detail.get("creator_types") or []),
        "total_views": int(detail.get("total_views") or 0),
        "creative_angles": creative_angles,
        "locked_rules_count": locked_rules_count,
        "locked_references_count": locked_references_count,
        "source_links": source_links,
        "duration_bounds_sec": {
            "min": min_sec,
            "max": max_sec,
            "explicit": explicit_duration,
        },
        "hook_required": hook_required,
        "hook_notes": hook_notes,
        "audience_geo_rules": geo_rules,
        "banned_rules": banned_rules,
        "banned_terms": banned_terms,
        "account_and_submission_rules": account_rules,
        "new_account_warnings": new_account_warnings,
        "has_custom_brief": bool(custom_brief.strip()),
        "combined_brief_text": combined,
    }
