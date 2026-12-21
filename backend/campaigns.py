from __future__ import annotations

import asyncio
import json
import math
import os
import re
import time
from datetime import datetime
from typing import Any

import httpx

from .db import CACHE_PATH, DATA_DIR

USER_AGENT = "ContentRewardsStudio/1.0 (+https://contentrewards.com)"
DISCOVER_URLS = [
    "https://contentrewards.com/c/discover/tiktok",
    "https://contentrewards.com/c/discover/clipping",
    "https://contentrewards.com/c/discover/high-paying",
    "https://contentrewards.com/c/discover",
]
CACHE_TTL_SECONDS = 600  # 10 minutes

_memory_cache: dict[str, Any] = {"ts": 0.0, "campaigns": []}
_geo_pattern = re.compile(
    r"(by\s+viewer\s+country|tier\s*1|\bus[,\s/+]+uk\b|\bu\.?s\.?\s+audience|audience.*%|uk[,\s/+]+au|geo[-\s]*priced)",
    re.IGNORECASE,
)
_account_gate_pattern = re.compile(
    r"(\b\d+[kK]?\+?\s*followers?\b|min(?:imum)?\s+followers|account\s*age|old\s*account|warm(?:ed)?\s*account|established\s*account|existing\s*audience|\bfan\s*page\b|dedicated\s+page)",
    re.I,
)


def extract_rsc_text(html: str) -> str:
    """Decode Next.js self.__next_f.push([1, "..."]) chunks into plain RSC payload text."""
    chunks: list[str] = []
    for m in re.finditer(r'self\.__next_f\.push\(\[1,(".*?")\]\)', html, re.S):
        try:
            decoded = json.loads(m.group(1))
            if isinstance(decoded, str):
                chunks.append(decoded)
        except Exception:
            continue
    return "".join(chunks)


def _extract_balanced_objects(text: str, marker: str) -> list[dict[str, Any]]:
    """Extract balanced JSON objects starting at `marker` using quote/escape-aware depth scanning."""
    results: list[dict[str, Any]] = []
    pos = 0
    n = len(text)
    while True:
        idx = text.find(marker, pos)
        if idx == -1:
            break
        depth = 0
        in_str = False
        esc = False
        end_idx = -1
        for i in range(idx, min(n, idx + 30000)):
            ch = text[i]
            if esc:
                esc = False
                continue
            if ch == "\\":
                esc = True
                continue
            if ch == '"':
                in_str = not in_str
                continue
            if not in_str:
                if ch == "{":
                    depth += 1
                elif ch == "}":
                    depth -= 1
                    if depth == 0:
                        end_idx = i + 1
                        break
        if end_idx != -1:
            raw_obj = text[idx:end_idx]
            try:
                parsed = json.loads(raw_obj)
                if isinstance(parsed, dict) and "id" in parsed:
                    results.append(parsed)
            except Exception:
                pass
            pos = end_idx
        else:
            pos = idx + len(marker)
    return results


def _clean_dollar_label(label: str | None) -> str:
    if not label:
        return ""
    return label.replace("$$", "$").strip()


def normalize_discover_card(raw: dict[str, Any]) -> dict[str, Any]:
    cid = str(raw.get("id", "")).strip()
    ctype = str(raw.get("type") or raw.get("payoutType") or "cpm").lower()
    platforms = [str(p).lower() for p in (raw.get("platforms") or []) if isinstance(p, str)]
    rate_raw = float(raw.get("payoutSortRaw") or 0.0)
    rate_label = _clean_dollar_label(raw.get("ratePer1kLabel"))
    if ctype == "pool" and not rate_label:
        rate_label = "Pool Split"
    elif not rate_label and rate_raw > 0:
        rate_label = f"${rate_raw:.2f}"

    max_payout_cents = raw.get("maxPayoutCents")
    max_payout_usd = round(float(max_payout_cents) / 100.0, 2) if max_payout_cents else None

    budget_total = float(raw.get("budgetTotalRaw") or 0.0)
    budget_spent = float(raw.get("budgetSpentRaw") or 0.0)
    budget_rem = float(raw.get("availableBudgetRaw") or 0.0)
    if budget_total > 0 and budget_rem == 0 and budget_spent < budget_total:
        budget_rem = max(0.0, budget_total - budget_spent)

    progress_pct = float(raw.get("progressPercentage") or 0.0)
    if progress_pct == 0.0 and budget_total > 0:
        progress_pct = round(min(100.0, (budget_spent / budget_total) * 100.0), 2)

    return {
        "id": cid,
        "title": str(raw.get("title") or "Untitled Campaign").strip(),
        "brand": str(raw.get("brand") or "Unknown Brand").strip(),
        "is_verified": bool(raw.get("isVerified", False)),
        "category": str(raw.get("category") or "General").strip(),
        "type": ctype,
        "url": f"https://contentrewards.com/c/campaigns/{cid}",
        "platforms": platforms,
        "supports_tiktok": "tiktok" in platforms,
        "rate_per_1k_usd": round(rate_raw, 4),
        "rate_label": rate_label or ("Pool Split" if ctype == "pool" else "$0.00"),
        "max_payout_usd": max_payout_usd,
        "budget_total_usd": round(budget_total, 2),
        "budget_spent_usd": round(budget_spent, 2),
        "budget_remaining_usd": round(budget_rem, 2),
        "progress_pct": round(progress_pct, 2),
        "creator_count": int(raw.get("creatorCountRaw") or 0),
        "submission_count": int(raw.get("submissionCountRaw") or 0),
        "requires_application": bool(raw.get("requiresApplication", False)),
        "launched_at_ms": int(raw.get("launchedAtMs") or 0),
        "funded_ago": str(raw.get("fundedAgo") or "").split(":")[0],
        "geo_priced": bool(raw.get("geoPriced", False)),
        "description": str(raw.get("description") or "").strip(),
        "thumbnail": raw.get("thumbnail") or "",
        "avatar": raw.get("avatar") or "",
        "brand_handle": raw.get("organizationProfileHandle") or "",
    }


def compute_roi_metrics(card: dict[str, Any], target_platform: str | None = "tiktok") -> dict[str, Any]:
    enriched = dict(card)
    platforms = enriched.get("platforms") or []
    ctype = enriched.get("type", "cpm")
    rate = float(enriched.get("rate_per_1k_usd") or 0.0)
    budget_rem = float(enriched.get("budget_remaining_usd") or 0.0)
    budget_spent = float(enriched.get("budget_spent_usd") or 0.0)
    progress_pct = float(enriched.get("progress_pct") or 0.0)
    creators = int(enriched.get("creator_count") or 0)
    launched_ms = int(enriched.get("launched_at_ms") or 0)
    max_cap = enriched.get("max_payout_usd")
    requires_app = bool(enriched.get("requires_application", False))
    is_verified = bool(enriched.get("is_verified", False))
    title = str(enriched.get("title") or "")
    desc = str(enriched.get("description") or "")
    rate_label = str(enriched.get("rate_label") or "")

    budget_per_creator = round(budget_rem / max(creators, 1), 2)
    effective_bpc = budget_rem / max(creators, 5)
    now_ms = int(time.time() * 1000)
    age_days = max(0.1, (now_ms - launched_ms) / 86_400_000.0) if launched_ms > 0 else 14.0

    geo_hint = bool(enriched.get("geo_priced") or _geo_pattern.search(f"{title}\n{desc}\n{rate_label}"))
    account_gate_hint = bool(_account_gate_pattern.search(f"{title}\n{desc}"))

    approved_submissions = int(enriched.get("submission_count") or 0)
    approved_per_creator = round(approved_submissions / creators, 2) if creators > 0 else 0.0
    approvals_per_day = round(approved_submissions / max(age_days, 0.25), 2)

    # Check platform & pool exhaustion first
    platform_ok = True
    if target_platform and target_platform != "all":
        platform_ok = target_platform in platforms

    exhausted = budget_rem < 50.0 or progress_pct >= 98.0

    if not platform_ok or exhausted:
        acceptance_score = 0.0
        acceptance_breakdown = {
            "entry_pts": 0.0,
            "ratio_pts": 0.0,
            "queue_pts": 0.0,
            "trust_pts": 0.0,
        }
        raw_roi_score = 0.0
        roi_score = 0.0
        breakdown = {
            "acceptance_pts": 0.0,
            "rate_pts": 0.0,
            "runway_pts": 0.0,
            "competition_pts": 0.0,
        }
    else:
        entry_pts = 38.0
        if requires_app:
            entry_pts -= 26.0
        if account_gate_hint:
            entry_pts -= 20.0
        if geo_hint:
            entry_pts -= 20.0
        entry_pts = max(0.0, entry_pts)

        ratio_pts = (
            3.0
            if approved_submissions == 0
            else min(28.0, 8.0 + math.log10(max(1.0, approved_per_creator)) * 20.0)
        )

        if approved_submissions == 0:
            queue_pts = 2.0
        else:
            queue_pts = (
                min(12.0, math.log10(max(1.0, approved_submissions)) * 4.8)
                + min(7.0, math.log10(max(1.0, approvals_per_day + 1.0)) * 5.2)
                + (5.0 if budget_spent >= 100.0 else (2.5 if budget_spent > 0 else 0.0))
            )

        trust_pts = 10.0 if is_verified else 5.0

        acceptance_score = round(min(100.0, max(0.0, entry_pts + ratio_pts + queue_pts + trust_pts)), 1)
        acceptance_breakdown = {
            "entry_pts": round(entry_pts, 1),
            "ratio_pts": round(ratio_pts, 1),
            "queue_pts": round(queue_pts, 1),
            "trust_pts": round(trust_pts, 1),
        }

        if ctype == "pool":
            raw_rate_pts = min(28.0, (effective_bpc / 250.0) * 28.0)
        else:
            raw_rate_pts = min(40.0, (rate / 2.50) * 40.0)

        raw_runway_base = min(20.0, math.log10(max(1.0, budget_rem)) * 5.0)
        raw_runway_pct_pts = min(10.0, max(0.0, (100.0 - progress_pct) / 10.0))
        raw_runway_penalty = 15.0 if (budget_rem < 300.0 or progress_pct > 90.0) else 0.0
        raw_runway_pts = max(0.0, raw_runway_base + raw_runway_pct_pts - raw_runway_penalty)

        raw_comp_base = min(14.0, math.log10(max(1.0, effective_bpc)) * 6.0)
        raw_freshness = 6.0 if age_days <= 3.0 else (3.0 if age_days <= 7.0 else 0.0)
        raw_comp_pts = raw_comp_base + raw_freshness

        raw_friction_pts = (5.0 if not requires_app else 0.0) + (5.0 if is_verified else 0.0)

        raw_roi_score = round(
            min(100.0, max(0.0, raw_rate_pts + raw_runway_pts + raw_comp_pts + raw_friction_pts)),
            1,
        )

        acceptance_pts = round(acceptance_score * 0.45, 1)
        rate_pts = (
            min(16.0, (effective_bpc / 250.0) * 16.0)
            if ctype == "pool"
            else min(25.0, (rate / 2.50) * 25.0)
        )
        runway_pts = max(
            0.0,
            min(12.0, math.log10(max(1.0, budget_rem)) * 3.0)
            + min(6.0, max(0.0, (100.0 - progress_pct) / 16.6))
            - (10.0 if (budget_rem < 300.0 or progress_pct > 90.0) else 0.0),
        )
        competition_pts = min(12.0, math.log10(max(1.0, effective_bpc)) * 4.2)

        roi_score = round(min(100.0, max(0.0, acceptance_pts + rate_pts + runway_pts + competition_pts)), 1)
        breakdown = {
            "acceptance_pts": round(acceptance_pts, 1),
            "rate_pts": round(rate_pts, 1),
            "runway_pts": round(runway_pts, 1),
            "competition_pts": round(competition_pts, 1),
        }

    if approved_submissions == 0:
        acceptance_tier = "Unproven"
    elif requires_app or account_gate_hint:
        acceptance_tier = "Gated"
    elif acceptance_score >= 85.0:
        acceptance_tier = "Very High"
    elif acceptance_score >= 70.0:
        acceptance_tier = "High"
    elif acceptance_score >= 50.0:
        acceptance_tier = "Moderate"
    else:
        acceptance_tier = "Low"

    unproven_queue_warning = approved_submissions == 0
    new_account_friendly = (
        (not requires_app)
        and (not account_gate_hint)
        and (not geo_hint)
        and (approved_submissions >= 5)
    )

    def est_net(views: int) -> float | None:
        if ctype == "pool" or rate <= 0:
            return None
        gross = (views / 1000.0) * rate
        if max_cap is not None and max_cap > 0:
            gross = min(gross, float(max_cap))
        return round(gross * 0.90, 2)

    low_budget_warning = budget_rem < 500.0 or progress_pct >= 85.0
    high_comp_warning = creators > 500 and budget_per_creator < 25.0

    enriched.update(
        {
            "budget_per_creator_usd": budget_per_creator,
            "age_days": round(age_days, 1),
            "roi_score": roi_score,
            "roi_breakdown": breakdown,
            "raw_roi_score": raw_roi_score,
            "acceptance_score": acceptance_score,
            "acceptance_tier": acceptance_tier,
            "acceptance_breakdown": acceptance_breakdown,
            "approved_submissions": approved_submissions,
            "approved_per_creator": approved_per_creator,
            "approvals_per_day": approvals_per_day,
            "account_gate_hint": account_gate_hint,
            "unproven_queue_warning": unproven_queue_warning,
            "new_account_friendly": new_account_friendly,
            "est_net_10k_views": est_net(10_000),
            "est_net_50k_views": est_net(50_000),
            "est_net_100k_views": est_net(100_000),
            "geo_restricted_hint": geo_hint,
            "low_budget_warning": low_budget_warning,
            "high_competition_warning": high_comp_warning,
        }
    )
    return enriched


async def _fetch_url_text(client: httpx.AsyncClient, sem: asyncio.Semaphore, url: str) -> str:
    async with sem:
        resp = await client.get(url, timeout=20.0, follow_redirects=True)
        resp.raise_for_status()
        return resp.text


async def fetch_live_campaigns(force_refresh: bool = False) -> list[dict[str, Any]]:
    now = time.time()
    if not force_refresh and _memory_cache["campaigns"] and (now - _memory_cache["ts"]) < CACHE_TTL_SECONDS:
        return _memory_cache["campaigns"]

    if not force_refresh and CACHE_PATH.exists():
        try:
            payload = json.loads(CACHE_PATH.read_text(encoding="utf-8"))
            if (now - float(payload.get("ts", 0))) < CACHE_TTL_SECONDS and payload.get("campaigns"):
                _memory_cache["ts"] = float(payload["ts"])
                _memory_cache["campaigns"] = payload["campaigns"]
                return payload["campaigns"]
        except Exception:
            pass

    sem = asyncio.Semaphore(2)
    headers = {"User-Agent": USER_AGENT, "Accept": "text/html,application/xhtml+xml"}
    async with httpx.AsyncClient(headers=headers) as client:
        tasks = [_fetch_url_text(client, sem, u) for u in DISCOVER_URLS]
        pages = await asyncio.gather(*tasks, return_exceptions=True)

    by_id: dict[str, dict[str, Any]] = {}
    for page in pages:
        if isinstance(page, Exception):
            continue
        rsc = extract_rsc_text(page)
        for raw_card in _extract_balanced_objects(rsc, '{"availableBudgetRaw":'):
            norm = normalize_discover_card(raw_card)
            cid = norm["id"]
            if not cid:
                continue
            # Keep the copy with higher budget/more complete fields if seen across lists
            if cid not in by_id or norm["budget_remaining_usd"] > by_id[cid]["budget_remaining_usd"]:
                by_id[cid] = norm

    campaigns = list(by_id.values())
    if campaigns:
        DATA_DIR.mkdir(parents=True, exist_ok=True)
        _memory_cache["ts"] = now
        _memory_cache["campaigns"] = campaigns
        try:
            CACHE_PATH.write_text(json.dumps({"ts": now, "campaigns": campaigns}), encoding="utf-8")
        except Exception:
            pass
    elif CACHE_PATH.exists():
        try:
            payload = json.loads(CACHE_PATH.read_text(encoding="utf-8"))
            campaigns = payload.get("campaigns", [])
        except Exception:
            pass

    return campaigns


def _parse_payout_timing_from_md(md_text: str) -> str:
    m = re.search(r"##\s+Payout timing\s*(.*?)(?:\n##|\nRequirements and payout terms|$)", md_text, re.S | re.I)
    if m:
        return " ".join(m.group(1).split())
    return ""


def _extract_unlocked_requirements_text(payload: Any) -> str:
    if not isinstance(payload, dict):
        return ""
    data = payload.get("data") if isinstance(payload.get("data"), dict) else payload
    if not isinstance(data, dict):
        return ""
    parts: list[str] = []
    content_req = data.get("contentRequirements")
    if isinstance(content_req, dict):
        if content_req.get("guidelines"):
            parts.append(str(content_req["guidelines"]).strip())
        for it in content_req.get("items") or []:
            if isinstance(it, dict):
                txt = it.get("description") or it.get("label") or it.get("title") or it.get("text")
                if txt:
                    parts.append(str(txt).strip())
            elif isinstance(it, str):
                parts.append(it.strip())
    for item in data.get("creatorRequirements") or []:
        if isinstance(item, dict):
            txt = item.get("description") or item.get("label") or item.get("title") or item.get("text")
            if txt:
                parts.append(str(txt).strip())
        elif isinstance(item, str):
            parts.append(item.strip())
    return "\n".join(p for p in parts if p)


async def fetch_campaign_detail(campaign_id: str) -> dict[str, Any]:
    html_url = f"https://contentrewards.com/c/campaigns/{campaign_id}"
    md_url = f"https://contentrewards.com/c/campaigns/{campaign_id}.md"
    api_disc_url = f"https://contentrewards.com/api/campaign/campaigns/discover/{campaign_id}"
    api_req_url = f"https://contentrewards.com/api/campaign/campaigns/{campaign_id}/requirements"
    headers = {"User-Agent": USER_AGENT}
    cr_token = os.environ.get("CONTENT_REWARDS_TOKEN", "").strip()
    auth_headers = {"User-Agent": USER_AGENT, "Authorization": f"Bearer {cr_token}"} if cr_token else headers

    async with httpx.AsyncClient(headers=headers, timeout=20.0, follow_redirects=True) as client:
        coros = [
            client.get(html_url),
            client.get(md_url),
            client.get(
                api_disc_url,
                params={"ownRows": "true"} if cr_token else None,
                headers=auth_headers,
            ),
        ]
        if cr_token:
            coros.append(client.get(api_req_url, headers=auth_headers))
        results = await asyncio.gather(*coros, return_exceptions=True)

    html_res = results[0]
    md_res = results[1]
    api_disc_res = results[2]
    api_req_res = results[3] if len(results) > 3 else None

    if isinstance(html_res, Exception):
        raise RuntimeError(f"Failed to fetch campaign page: {html_res}")
    if html_res.status_code == 404:
        raise ValueError(f"Campaign {campaign_id} not found on Content Rewards.")
    html_res.raise_for_status()

    md_text = ""
    if not isinstance(md_res, Exception) and md_res.status_code == 200:
        md_text = md_res.text

    api_discover_data: dict[str, Any] = {}
    if not isinstance(api_disc_res, Exception) and api_disc_res.status_code == 200:
        try:
            body = api_disc_res.json()
            if isinstance(body, dict) and isinstance(body.get("data"), dict):
                api_discover_data = body["data"]
        except Exception:
            pass

    unlocked_requirements_text = ""
    if api_req_res is not None and not isinstance(api_req_res, Exception) and api_req_res.status_code == 200:
        try:
            unlocked_requirements_text = _extract_unlocked_requirements_text(api_req_res.json())
        except Exception:
            pass

    rsc = extract_rsc_text(html_res.text)
    detail_data: dict[str, Any] = {}
    card_data: dict[str, Any] = {}

    for line in rsc.splitlines():
        m = re.match(r"^[0-9a-f]+:(.*)$", line)
        if not m or '"queries":' not in m.group(1):
            continue
        try:
            arr = json.loads(m.group(1))
            queries = arr[3]["state"]["queries"]
        except Exception:
            continue
        if not isinstance(queries, list):
            continue
        for q in queries:
            if not isinstance(q, dict):
                continue
            qh = str(q.get("queryHash") or "")
            data = (q.get("state") or {}).get("data")
            if not isinstance(data, dict):
                continue
            if '"campaigns","detail"' in qh:
                detail_data = data
            elif '"campaigns","discover-card"' in qh:
                card_data = data

    if api_discover_data:
        merged_card = dict(card_data)
        for k, v in api_discover_data.items():
            if v is not None:
                merged_card[k] = v
        card_data = merged_card

    if not detail_data and not card_data:
        raise ValueError(f"Could not parse campaign details from {html_url}.")

    config = detail_data.get("configuration") if isinstance(detail_data.get("configuration"), dict) else {}
    req_cfg = config.get("requirement") if isinstance(config.get("requirement"), dict) else {}
    content_cfg = config.get("content") if isinstance(config.get("content"), dict) else {}
    creator_cfg = config.get("creator") if isinstance(config.get("creator"), dict) else {}
    categories_raw = content_cfg.get("contentCategories")
    if not isinstance(categories_raw, list):
        categories_raw = card_data.get("categories") if isinstance(card_data.get("categories"), list) else []
    categories = [c.get("name") for c in categories_raw if isinstance(c, dict) and c.get("name")]

    content_types_raw = content_cfg.get("contentTypes")
    if not isinstance(content_types_raw, list):
        content_types_raw = card_data.get("contentTypes") if isinstance(card_data.get("contentTypes"), list) else []
    content_types = [
        (str(c.get("name") or c.get("label") or c.get("type") or "").strip() if isinstance(c, dict) else str(c).strip())
        for c in content_types_raw
    ]
    content_types = [c for c in content_types if c]

    creator_types_raw = creator_cfg.get("creatorTypes")
    if not isinstance(creator_types_raw, list):
        creator_types_raw = card_data.get("creatorTypes") if isinstance(card_data.get("creatorTypes"), list) else []
    creator_types = [
        (str(c.get("name") or c.get("label") or c.get("type") or "").strip() if isinstance(c, dict) else str(c).strip())
        for c in creator_types_raw
    ]
    creator_types = [c for c in creator_types if c]

    org = detail_data.get("organization") if isinstance(detail_data.get("organization"), dict) else {}
    brand_name = str(org.get("name") or card_data.get("organizationName") or "Unknown Brand")
    brand_verified = bool(org.get("verified") if "verified" in org else card_data.get("organizationVerified", False))

    budget_cents = int(config.get("budget") or card_data.get("budgetCents") or 0)
    budget_total_usd = round(budget_cents / 100.0, 2)

    metrics = detail_data.get("metrics") if isinstance(detail_data.get("metrics"), dict) else {}
    card_metrics = card_data.get("metrics") if isinstance(card_data.get("metrics"), dict) else {}
    spent_cents = int(metrics.get("budgetSpentCents") or card_metrics.get("budgetSpentCents") or 0)
    budget_spent_usd = round(spent_cents / 100.0, 2)
    budget_remaining_usd = round(max(0.0, budget_total_usd - budget_spent_usd), 2)
    creator_count = int(metrics.get("creatorCount") or card_metrics.get("creatorCount") or 0)
    approved_count = int(metrics.get("approvedSubmissionCount") or card_metrics.get("approvedSubmissionCount") or 0)
    total_views = int(metrics.get("totalViews") or card_metrics.get("totalViews") or 0)

    # Build per-platform payout math (configuration.payoutModel uses cents!)
    payout_breakdown: list[dict[str, Any]] = []
    payout_model = config.get("payoutModel")
    card_payouts = card_data.get("payouts")
    ctype = str(detail_data.get("type") or card_data.get("payoutType") or "cpm").lower()
    geo_priced = bool(card_data.get("geoPriced", False))
    cpm_max_usd = round(float(card_data["cpmMaxRateCents"]) / 100.0, 2) if card_data.get("cpmMaxRateCents") else 0.0

    if isinstance(payout_model, list) and payout_model:
        for item in payout_model:
            if not isinstance(item, dict):
                continue
            plat = str(item.get("platform") or "").lower()
            rate_usd = round(float(item.get("rate") or 0) / 100.0, 2)
            is_geo_capped = False
            if rate_usd == 0.0 and geo_priced and cpm_max_usd > 0:
                rate_usd = cpm_max_usd
                is_geo_capped = True
            min_usd = round(float(item.get("minPayout") or 0) / 100.0, 2) if item.get("minPayout") else None
            max_usd = round(float(item.get("maxPayout") or 0) / 100.0, 2) if item.get("maxPayout") else None
            min_views = math.ceil((min_usd / rate_usd) * 1000) if (min_usd and rate_usd > 0) else None
            max_views = math.floor((max_usd / rate_usd) * 1000) if (max_usd and rate_usd > 0) else None
            payout_breakdown.append(
                {
                    "platform": plat,
                    "payout_type": ctype,
                    "rate_per_1k_usd": rate_usd,
                    "is_geo_capped": is_geo_capped,
                    "min_payout_usd": min_usd,
                    "max_payout_usd": max_usd,
                    "min_views_to_qualify": min_views,
                    "max_paid_views": max_views,
                }
            )
    elif isinstance(card_payouts, list):
        for item in card_payouts:
            if not isinstance(item, dict):
                continue
            plat = str(item.get("platform") or "").lower()
            ptype = str(item.get("payoutType") or ctype).lower()
            rate_usd = round(float(item.get("rateCents") or 0) / 100.0, 2) if item.get("rateCents") else 0.0
            is_geo_capped = False
            if rate_usd == 0.0 and geo_priced and cpm_max_usd > 0:
                rate_usd = cpm_max_usd
                is_geo_capped = True
            min_usd = round(float(item.get("minPayoutCents") or 0) / 100.0, 2) if item.get("minPayoutCents") else None
            max_usd = round(float(item.get("maxPayoutCents") or 0) / 100.0, 2) if item.get("maxPayoutCents") else None
            min_views = math.ceil((min_usd / rate_usd) * 1000) if (min_usd and rate_usd > 0) else None
            max_views = math.floor((max_usd / rate_usd) * 1000) if (max_usd and rate_usd > 0) else None
            payout_breakdown.append(
                {
                    "platform": plat,
                    "payout_type": ptype,
                    "rate_per_1k_usd": rate_usd,
                    "is_geo_capped": is_geo_capped,
                    "min_payout_usd": min_usd,
                    "max_payout_usd": max_usd,
                    "min_views_to_qualify": min_views,
                    "max_paid_views": max_views,
                }
            )

    platforms = [p["platform"] for p in payout_breakdown if p["platform"]]
    if not platforms and isinstance(card_data.get("platforms"), list):
        platforms = [str(p).lower() for p in card_data["platforms"] if isinstance(p, str)]

    raw_top_clips = card_metrics.get("topClips") if isinstance(card_metrics.get("topClips"), list) else []
    raw_ex_clips = card_metrics.get("exampleClips") if isinstance(card_metrics.get("exampleClips"), list) else []
    top_clips: list[dict[str, Any]] = []
    seen_clip_keys: set[str] = set()
    for clip in (raw_top_clips + raw_ex_clips):
        if not isinstance(clip, dict):
            continue
        key = str(clip.get("postUrl") or clip.get("videoUrl") or clip.get("submissionId") or "").strip()
        if not key or key in seen_clip_keys:
            continue
        seen_clip_keys.add(key)
        raw_views = clip.get("totalViews") if clip.get("totalViews") is not None else clip.get("views")
        top_clips.append(
            {
                "rank": clip.get("rank"),
                "platform": clip.get("platform"),
                "post_url": clip.get("postUrl") or "",
                "views": int(raw_views or 0),
                "thumbnail_url": clip.get("thumbnailUrl") or "",
                "title": clip.get("title") or "",
                "username": clip.get("username") or "",
                "video_url": clip.get("videoUrl") or "",
            }
        )
        if len(top_clips) >= 10:
            break

    raw_refs = card_data.get("referenceMaterials") if isinstance(card_data.get("referenceMaterials"), list) else []
    reference_materials: list[dict[str, str]] = []
    seen_ref_urls: set[str] = set()
    for ref in raw_refs:
        if isinstance(ref, dict) and ref.get("url"):
            rurl = str(ref["url"]).strip()
            if rurl and rurl not in seen_ref_urls:
                seen_ref_urls.add(rurl)
                reference_materials.append(
                    {
                        "url": rurl,
                        "type": str(ref.get("type") or "brandAsset"),
                        "mediaType": str(ref.get("mediaType") or "external"),
                    }
                )

    brief_counts = detail_data.get("briefCounts") if isinstance(detail_data.get("briefCounts"), dict) else {}
    tiktok_payout = next((p for p in payout_breakdown if p["platform"] == "tiktok"), None)
    best_rate = max([p["rate_per_1k_usd"] for p in payout_breakdown], default=0.0)
    tiktok_rate = tiktok_payout["rate_per_1k_usd"] if tiktok_payout else best_rate
    tiktok_max = tiktok_payout["max_payout_usd"] if tiktok_payout else None

    description = str(detail_data.get("description") or card_data.get("description") or "").strip()
    progress_pct = round(min(100.0, (budget_spent_usd / budget_total_usd) * 100.0), 2) if budget_total_usd > 0 else 0.0

    launch_iso = str(detail_data.get("launchDate") or card_data.get("launchDate") or "").strip()
    launched_at_ms = 0
    if launch_iso:
        try:
            launched_at_ms = int(datetime.fromisoformat(launch_iso.replace("Z", "+00:00")).timestamp() * 1000)
        except Exception:
            launched_at_ms = 0

    # Synthesize card-compatible summary for ROI scoring even if opened directly by ID
    synth_card = {
        "id": campaign_id,
        "title": str(detail_data.get("name") or card_data.get("name") or "Campaign"),
        "brand": brand_name,
        "is_verified": brand_verified,
        "category": categories[0] if categories else "General",
        "type": ctype,
        "url": html_url,
        "platforms": platforms,
        "supports_tiktok": "tiktok" in platforms,
        "rate_per_1k_usd": tiktok_rate,
        "rate_label": f"Up to ${tiktok_rate:.2f}" if geo_priced and tiktok_rate > 0 else (f"${tiktok_rate:.2f}" if tiktok_rate > 0 else ("Pool Split" if ctype == "pool" else "$0.00")),
        "max_payout_usd": tiktok_max,
        "budget_total_usd": budget_total_usd,
        "budget_spent_usd": budget_spent_usd,
        "budget_remaining_usd": budget_remaining_usd,
        "progress_pct": progress_pct,
        "creator_count": creator_count,
        "submission_count": approved_count,
        "requires_application": bool(detail_data.get("requiresApplication", False)),
        "launched_at_ms": launched_at_ms,
        "geo_priced": geo_priced,
        "description": description,
        "thumbnail": detail_data.get("banner") or card_data.get("bannerUrl") or "",
        "avatar": org.get("logoUrl") or card_data.get("organizationLogoSrc") or "",
    }
    scored = compute_roi_metrics(synth_card, target_platform="tiktok")

    if bool(req_cfg.get("preApproval", False)):
        scored["acceptance_score"] = round(max(0.0, scored["acceptance_score"] - 18.0), 1)
        acceptance_pts = round(scored["acceptance_score"] * 0.45, 1)
        scored["roi_breakdown"]["acceptance_pts"] = acceptance_pts
        rb = scored["roi_breakdown"]
        scored["roi_score"] = round(
            min(100.0, max(0.0, acceptance_pts + rb["rate_pts"] + rb["runway_pts"] + rb["competition_pts"])),
            1,
        )
        scored["acceptance_tier"] = "Gated"
        scored["new_account_friendly"] = False

    return {
        "id": campaign_id,
        "name": synth_card["title"],
        "url": html_url,
        "brand": brand_name,
        "brand_verified": brand_verified,
        "brand_logo": synth_card["avatar"],
        "banner": synth_card["thumbnail"],
        "status": str(detail_data.get("status") or card_data.get("status") or "active"),
        "type": ctype,
        "fee_schedule": str(detail_data.get("feeSchedule") or "standard"),
        "requires_application": bool(detail_data.get("requiresApplication", False)),
        "pre_approval": bool(req_cfg.get("preApproval", False)),
        "max_submissions_per_user": config.get("maxSubmissionsPerUser"),
        "geo_priced": bool(card_data.get("geoPriced", False)),
        "categories": categories,
        "platforms": platforms,
        "budget_total_usd": budget_total_usd,
        "budget_spent_usd": budget_spent_usd,
        "budget_remaining_usd": budget_remaining_usd,
        "progress_pct": progress_pct,
        "creator_count": creator_count,
        "approved_submission_count": approved_count,
        "total_views": total_views,
        "content_types": content_types,
        "creator_types": creator_types,
        "description": description,
        "brief_counts": brief_counts,
        "reference_materials": reference_materials,
        "unlocked_requirements_text": unlocked_requirements_text,
        "has_cr_token": bool(cr_token),
        "payout_breakdown": payout_breakdown,
        "payout_timing": _parse_payout_timing_from_md(md_text),
        "top_clips": top_clips,
        "roi_summary": {
            "roi_score": scored["roi_score"],
            "roi_breakdown": scored["roi_breakdown"],
            "raw_roi_score": scored["raw_roi_score"],
            "acceptance_score": scored["acceptance_score"],
            "acceptance_tier": scored["acceptance_tier"],
            "acceptance_breakdown": scored["acceptance_breakdown"],
            "approved_submissions": scored["approved_submissions"],
            "approved_per_creator": scored["approved_per_creator"],
            "approvals_per_day": scored["approvals_per_day"],
            "account_gate_hint": scored["account_gate_hint"],
            "new_account_friendly": scored["new_account_friendly"],
            "budget_per_creator_usd": scored["budget_per_creator_usd"],
            "est_net_10k_views": scored["est_net_10k_views"],
            "est_net_50k_views": scored["est_net_50k_views"],
            "est_net_100k_views": scored["est_net_100k_views"],
            "geo_restricted_hint": scored["geo_restricted_hint"] or bool(card_data.get("geoPriced", False)),
        },
    }
