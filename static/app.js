(() => {
  const state = {
    campaigns: [],
    currentCampaignId: null,
    currentDetail: null,
    currentRequirements: null,
    sources: [],
    activeSource: null,
    activeRender: null,
    bookmarked: false,
    deferredInstallPrompt: null,
    mobileStudioTab: "clip",
    resolvedCandidates: [],
    lastDiscoveredPayload: null,
  };

  const $ = (id) => document.getElementById(id);

  function fmtMoney(val, digits = 0) {
    if (val === null || val === undefined || Number.isNaN(Number(val))) return "—";
    return "$" + Number(val).toLocaleString("en-US", { minimumFractionDigits: digits, maximumFractionDigits: digits });
  }

  function esc(str) {
    return String(str ?? "")
      .replace(/&/g, "&amp;")
      .replace(/</g, "&lt;")
      .replace(/>/g, "&gt;")
      .replace(/"/g, "&quot;");
  }

  function showStatus(elId, msg, kind = "info") {
    const el = $(elId);
    if (!el) return;
    if (!msg) {
      el.classList.add("hidden");
      el.textContent = "";
      return;
    }
    el.className = `status-banner status-${kind}`;
    el.textContent = msg;
    el.classList.remove("hidden");
  }

  function setMobileStudioTab(tabKey) {
    const key = ["clip", "rules", "export"].includes(tabKey) ? tabKey : "clip";
    state.mobileStudioTab = key;
    const grid = $("studio-grid");
    if (grid) grid.dataset.mobileTab = key;
    document.querySelectorAll("[data-mobile-studio-tab]").forEach((btn) => {
      btn.classList.toggle("active", btn.dataset.mobileStudioTab === key);
    });
  }

  function switchView(view) {
    const isStudio = view === "studio" && Boolean(state.currentCampaignId);
    const hasCamp = Boolean(state.currentCampaignId);
    if (isStudio) {
      $("section-discover").classList.add("hidden");
      $("section-studio").classList.remove("hidden");
      $("nav-discover").classList.remove("active");
      $("nav-studio").classList.add("active");
      $("nav-studio").disabled = false;
    } else {
      $("section-studio").classList.add("hidden");
      $("section-discover").classList.remove("hidden");
      $("nav-studio").classList.remove("active");
      $("nav-discover").classList.add("active");
    }

    const mobDisc = $("mob-nav-discover");
    const mobSaved = $("mob-nav-saved");
    const mobStudio = $("mob-nav-studio");
    if (mobStudio) mobStudio.disabled = !hasCamp;
    if (isStudio) {
      if (mobDisc) mobDisc.classList.remove("active");
      if (mobSaved) mobSaved.classList.remove("active");
      if (mobStudio) mobStudio.classList.add("active");
    } else {
      const savedOnly = Boolean($("toggle-bookmarked")?.checked);
      if (mobStudio) mobStudio.classList.remove("active");
      if (mobSaved) mobSaved.classList.toggle("active", savedOnly);
      if (mobDisc) mobDisc.classList.toggle("active", !savedOnly);
    }
  }

  async function apiJson(url, opts = {}) {
    const res = await fetch(url, opts);
    let data = {};
    try {
      data = await res.json();
    } catch (_) {}
    if (!res.ok) {
      throw new Error(data.detail || `Request failed (${res.status})`);
    }
    return data;
  }

  async function loadCampaigns(forceRefresh = false) {
    const params = new URLSearchParams({
      platform: $("filter-platform").value,
      sort: $("filter-sort").value,
      min_rate: $("filter-min-rate").value,
      min_acceptance: $("filter-min-acceptance").value,
      min_budget: $("filter-min-budget").value,
      no_app: $("toggle-no-app").checked ? "true" : "false",
      hide_geo: $("toggle-hide-geo").checked ? "true" : "false",
      new_account_only: $("toggle-new-account").checked ? "true" : "false",
      bookmarked_only: $("toggle-bookmarked").checked ? "true" : "false",
      search: $("filter-search").value.trim(),
      refresh: forceRefresh ? "true" : "false",
    });

    $("discover-error").classList.add("hidden");
    if (forceRefresh) {
      $("btn-refresh-campaigns").disabled = true;
      $("btn-refresh-campaigns").textContent = "Refreshing...";
    }

    const mobDisc = $("mob-nav-discover");
    const mobSaved = $("mob-nav-saved");
    if (mobDisc && mobSaved && $("section-discover") && !$("section-discover").classList.contains("hidden")) {
      const savedOnly = $("toggle-bookmarked").checked;
      mobSaved.classList.toggle("active", savedOnly);
      mobDisc.classList.toggle("active", !savedOnly);
    }

    try {
      const data = await apiJson(`/api/campaigns?${params.toString()}`);
      state.campaigns = data.campaigns || [];
      const stats = data.stats || {};
      $("kpi-active-count").textContent = stats.active_platform_count ?? "0";
      $("kpi-peak-rate").textContent = stats.highest_rate_usd ? `${fmtMoney(stats.highest_rate_usd, 2)}/1K` : "—";
      $("kpi-open-budget").textContent = fmtMoney(stats.total_remaining_budget_usd, 0);
      $("kpi-new-ready").textContent = stats.new_account_ready_count ?? "0";
      $("discover-results-meta").textContent = `Showing ${state.campaigns.length} of ${stats.active_platform_count ?? 0} active campaigns`;
      renderCampaignTable();
    } catch (err) {
      showStatus("discover-error", `Could not load campaigns: ${err.message}`, "error");
    } finally {
      $("btn-refresh-campaigns").disabled = false;
      $("btn-refresh-campaigns").textContent = "Refresh Feed";
    }
  }

  function renderCampaignTable() {
    const tbody = $("campaign-list-body");
    const mobCardsEl = $("campaign-mobile-cards");
    if (!state.campaigns.length) {
      tbody.innerHTML = `<tr><td colspan="8" style="text-align:center; padding:32px; color:var(--text-secondary);">No campaigns match these filters. Try lowering Min Rate, Min Acceptance, or clearing search.</td></tr>`;
      if (mobCardsEl) {
        mobCardsEl.innerHTML = `<div class="panel" style="padding:24px; text-align:center; color:var(--text-secondary); font-size:13px;">No campaigns match these filters. Tap Filters to adjust criteria or show all campaigns.</div>`;
      }
      return;
    }

    const desktopRows = [];
    const mobileCards = [];

    for (const c of state.campaigns) {
      const roiClass = c.roi_score >= 75 ? "roi-high" : c.roi_score >= 50 ? "roi-mid" : "roi-low";
      const bd = c.roi_breakdown || {};
      const tooltip = `Acceptance ${bd.acceptance_pts ?? 0}/45 | Rate ${bd.rate_pts ?? 0}/25 | Runway ${bd.runway_pts ?? 0}/18 | Comp ${bd.competition_pts ?? 0}/12`;
      const accScore = Number(c.acceptance_score || 0);
      const accClass = accScore >= 75 ? "acc-high" : accScore >= 55 ? "acc-mid" : "acc-low";
      const ab = c.acceptance_breakdown || {};
      const accTooltip = `Entry ${ab.entry_pts ?? 0}/38 | Ratio ${ab.ratio_pts ?? 0}/28 | Queue ${ab.queue_pts ?? 0}/24 | Trust ${ab.trust_pts ?? 0}/10`;
      const accTier = c.acceptance_tier || "—";
      const apprSubline = `${Number(c.approved_per_creator || 0).toFixed(1)}x/creator (${c.approved_submissions ?? c.submission_count ?? 0} appr) · ${Number(c.approvals_per_day || 0).toFixed(1)}/day`;
      const pctLeft = Math.max(0, Math.min(100, 100 - (c.progress_pct || 0)));
      const est50k = c.est_net_50k_views !== null ? `${fmtMoney(c.est_net_50k_views, 2)} net @ 50K` : "Pool split payout";
      const maxCap = c.max_payout_usd ? `Cap ${fmtMoney(c.max_payout_usd, 0)}/clip` : "No clip cap";

      const badges = [];
      if (c.new_account_friendly) {
        badges.push(`<span class="badge badge-ok">New-Acct Ready</span>`);
      }
      if (c.requires_application) {
        badges.push(`<span class="badge badge-warn">App Required</span>`);
      } else {
        badges.push(`<span class="badge badge-ok">Instant Join</span>`);
      }
      if (c.unproven_queue_warning) {
        badges.push(`<span class="badge badge-warn">0 Approved Yet</span>`);
      }
      if (c.account_gate_hint) {
        badges.push(`<span class="badge badge-bad">Account Gate</span>`);
      }
      if (c.geo_restricted_hint) {
        badges.push(`<span class="badge badge-warn">Geo / Tier-1</span>`);
      }
      if (c.low_budget_warning) {
        badges.push(`<span class="badge badge-bad">Low Pool</span>`);
      }
      if (c.high_competition_warning) {
        badges.push(`<span class="badge">Crowded</span>`);
      }

      const thumb = c.thumbnail || c.avatar || "";
      const thumbHtml = thumb
        ? `<img class="camp-thumb" src="${esc(thumb)}" alt="" loading="lazy" />`
        : `<div class="camp-thumb"></div>`;

      desktopRows.push(`
          <tr class="campaign-row" data-campaign-id="${esc(c.id)}">
            <td>
              <div class="roi-pill ${roiClass}" title="${esc(tooltip)}">
                <span>${Math.round(c.roi_score)}</span>
                <small>ROI</small>
              </div>
            </td>
            <td class="acc-cell">
              <div class="acc-pill ${accClass}" title="${esc(accTooltip)}">
                <span>${Math.round(accScore)}</span>
                <small>${esc(accTier)}</small>
              </div>
              <div class="rate-sub mono">${esc(apprSubline)}</div>
            </td>
            <td>
              <div class="camp-identity">
                ${thumbHtml}
                <div>
                  <div class="camp-title">${esc(c.title)}</div>
                  <div class="camp-subline">
                    <span>${esc(c.brand)}</span>
                    ${c.is_verified ? `<span class="verified-dot" title="Verified Brand">&check; Verified</span>` : ""}
                    <span>&middot; ${esc(c.category)}</span>
                  </div>
                </div>
              </div>
            </td>
            <td class="rate-cell">
              <div class="rate-main mono">${esc(c.rate_label)}${c.type === "pool" ? "" : "/1K"}</div>
              <div class="rate-sub mono">${esc(maxCap)}</div>
              <div class="rate-sub mono">${esc(est50k)}</div>
            </td>
            <td>
              <div class="runway-wrap">
                <div class="runway-text mono">${fmtMoney(c.budget_remaining_usd, 0)} <span style="color:var(--text-muted); font-weight:400;">/ ${fmtMoney(c.budget_total_usd, 0)}</span></div>
                <div class="runway-bar"><div class="runway-fill" style="width: ${pctLeft.toFixed(1)}%;"></div></div>
                <div class="rate-sub mono">${pctLeft.toFixed(0)}% remaining</div>
              </div>
            </td>
            <td>
              <div class="mono" style="font-size:12.5px; font-weight:600;">${c.creator_count} clippers</div>
              <div class="rate-sub mono">${fmtMoney(c.budget_per_creator_usd, 0)} / creator</div>
            </td>
            <td>
              <div class="badge-row">${badges.join("")}</div>
            </td>
            <td>
              <div class="row-actions">
                <button type="button" class="icon-btn ${c.bookmarked ? "bookmarked" : ""}" data-bookmark-id="${esc(c.id)}" title="Save campaign">
                  ${c.bookmarked ? "&#9733;" : "&#9734;"}
                </button>
                <button type="button" class="btn btn-primary btn-sm" data-open-id="${esc(c.id)}">Open &amp; Clip</button>
              </div>
            </td>
          </tr>
        `);

      mobileCards.push(`
          <article class="panel mob-camp-card" data-campaign-id="${esc(c.id)}">
            <div class="mob-camp-head">
              <div class="camp-identity">
                ${thumbHtml}
                <div style="min-width:0;">
                  <div class="camp-title">${esc(c.title)}</div>
                  <div class="camp-subline">
                    <span>${esc(c.brand)}</span>
                    ${c.is_verified ? `<span class="verified-dot">&check; Verified</span>` : ""}
                  </div>
                </div>
              </div>
              <button type="button" class="icon-btn ${c.bookmarked ? "bookmarked" : ""}" data-bookmark-id="${esc(c.id)}" title="Save campaign">
                ${c.bookmarked ? "&#9733;" : "&#9734;"}
              </button>
            </div>
            <div class="mob-kpi-grid">
              <div class="mob-kpi-cell">
                <span class="mob-kpi-label">ROI</span>
                <span class="mob-kpi-val mono">${Math.round(c.roi_score)}/100</span>
              </div>
              <div class="mob-kpi-cell">
                <span class="mob-kpi-label">Acceptance</span>
                <span class="mob-kpi-val mono">${Math.round(accScore)} (${esc(accTier)})</span>
              </div>
              <div class="mob-kpi-cell">
                <span class="mob-kpi-label">Rate &amp; Pool</span>
                <span class="mob-kpi-val mono">${esc(c.rate_label)} · ${fmtMoney(c.budget_remaining_usd, 0)}</span>
              </div>
            </div>
            <div class="badge-row">${badges.slice(0, 4).join("")}</div>
            <button type="button" class="btn btn-primary mob-camp-cta" data-open-id="${esc(c.id)}">Open &amp; 1-Click Clip</button>
          </article>
        `);
    }

    tbody.innerHTML = desktopRows.join("");
    if (mobCardsEl) mobCardsEl.innerHTML = mobileCards.join("");

    document.querySelectorAll("#campaign-list-body [data-open-id], #campaign-mobile-cards [data-open-id]").forEach((btn) => {
      btn.addEventListener("click", () => openCampaignStudio(btn.dataset.openId));
    });
    document.querySelectorAll("#campaign-list-body [data-bookmark-id], #campaign-mobile-cards [data-bookmark-id]").forEach((btn) => {
      btn.addEventListener("click", () => toggleBookmark(btn.dataset.bookmarkId));
    });
  }

  async function toggleBookmark(campaignId) {
    const item = state.campaigns.find((c) => c.id === campaignId);
    const nextState = item ? !item.bookmarked : !state.bookmarked;
    try {
      await apiJson(`/api/campaigns/${encodeURIComponent(campaignId)}/note`, {
        method: "POST",
        headers: { "Content-Type": "application/json" },
        body: JSON.stringify({ bookmarked: nextState }),
      });
      if (item) item.bookmarked = nextState;
      if (state.currentCampaignId === campaignId) {
        state.bookmarked = nextState;
        updateBookmarkButton();
      }
      renderCampaignTable();
    } catch (err) {
      console.error(err);
    }
  }

  function updateBookmarkButton() {
    const btn = $("btn-bookmark-campaign");
    btn.textContent = state.bookmarked ? "Saved \u2605" : "Save Campaign";
    btn.classList.toggle("btn-primary", state.bookmarked);
  }

  async function openCampaignStudio(campaignRef, opts = {}) {
    const ref = (campaignRef || "").trim();
    if (!ref) return false;
    $("btn-load-direct").disabled = true;
    try {
      const data = await apiJson(`/api/campaigns/${encodeURIComponent(ref)}`);
      const prevId = state.currentCampaignId;
      state.currentCampaignId = data.detail.id;
      state.currentDetail = data.detail;
      state.currentRequirements = data.requirements;
      state.sources = data.sources || [];
      state.activeSource = state.sources[0] || null;
      state.activeRender = (data.renders && data.renders[0]) || null;
      state.bookmarked = Boolean(data.note && data.note.bookmarked);
      if (prevId !== data.detail.id) {
        state.resolvedCandidates = [];
        state.lastDiscoveredPayload = null;
      }
      if (data.detail.id && data.detail.id !== "quick-clip") {
        try {
          localStorage.setItem("cr_last_campaign_id", data.detail.id);
        } catch (_) {}
      }

      renderStudioContract(data.detail, data.note, data.requirements);
      renderSourcesPanel();
      if (state.activeRender) {
        renderOutputPanel(state.activeRender);
      } else {
        $("render-output-panel").classList.add("hidden");
      }

      activateSourceTab("auto");
      $("input-discover-query").value = "";
      setMobileStudioTab("clip");
      switchView("studio");
      if (opts.skipDiscover || data.detail.id === "quick-clip") {
        renderDiscoveredSources({ candidates: [] });
      } else {
        loadDiscoveredSources("");
      }
      return true;
    } catch (err) {
      showStatus("discover-error", `Failed to open campaign: ${err.message}`, "error");
      return false;
    } finally {
      $("btn-load-direct").disabled = false;
    }
  }

  function renderStudioContract(detail, note, req) {
    $("studio-campaign-title").textContent = detail.name;
    $("studio-campaign-subtitle").textContent = `${detail.brand}${detail.brand_verified ? " (Verified)" : ""} · ${fmtMoney(detail.budget_remaining_usd, 0)} remaining of ${fmtMoney(detail.budget_total_usd, 0)} · ${detail.creator_count} clippers`;
    $("link-external-campaign").href = detail.url;

    const roiScore = Math.round(detail.roi_summary?.roi_score || 0);
    $("studio-roi-badge").textContent = `ROI ${roiScore}/100`;

    const accScore = Math.round(detail.roi_summary?.acceptance_score || 0);
    const accTier = detail.roi_summary?.acceptance_tier || "—";
    const accBadge = $("studio-acceptance-badge");
    accBadge.textContent = `Acceptance ${accScore}/100 (${accTier})`;
    const isAccOk = accScore >= 70 && accTier !== "Gated" && accTier !== "Unproven";
    accBadge.className = `badge mono ${isAccOk ? "badge-ok" : "badge-warn"}`;
    const ab = detail.roi_summary?.acceptance_breakdown;
    if (ab) {
      accBadge.title = `Entry ${ab.entry_pts ?? 0}/38 | Ratio ${ab.ratio_pts ?? 0}/28 | Queue ${ab.queue_pts ?? 0}/24 | Trust ${ab.trust_pts ?? 0}/10`;
    } else {
      accBadge.removeAttribute("title");
    }

    updateBookmarkButton();

    const payouts = detail.payout_breakdown || [];
    $("studio-payout-body").innerHTML = payouts.length
      ? payouts
          .map((p) => {
            const rateStr = p.rate_per_1k_usd > 0 ? `${p.is_geo_capped ? "Up to " : ""}${fmtMoney(p.rate_per_1k_usd, 2)}` : (p.payout_type === "pool" ? "Pool Split" : "—");
            const minStr = p.min_views_to_qualify ? `${p.min_views_to_qualify.toLocaleString()} (${fmtMoney(p.min_payout_usd, 2)})` : (p.min_payout_usd ? fmtMoney(p.min_payout_usd, 2) : "—");
            const maxStr = p.max_payout_usd ? `${fmtMoney(p.max_payout_usd, 0)}${p.max_paid_views ? ` (${(p.max_paid_views / 1000).toFixed(0)}K views)` : ""}` : "Uncapped";
            return `
              <tr class="${p.platform === "tiktok" ? "is-tiktok" : ""}">
                <td>${esc(p.platform.toUpperCase())}</td>
                <td class="mono">${esc(rateStr)}</td>
                <td class="mono">${esc(minStr)}</td>
                <td class="mono">${esc(maxStr)}</td>
              </tr>
            `;
          })
          .join("")
      : `<tr><td colspan="4" style="color:var(--text-secondary);">Pool campaign &mdash; budget split proportionally by views.</td></tr>`;

    $("studio-payout-timing").textContent = detail.payout_timing || "Standard 7-day accrual + 3-day hold before payout.";
    $("studio-description").textContent = detail.description || "No public description listed.";
    $("textarea-custom-brief").value = (note && note.custom_brief) || "";

    renderParsedRules(req);

    // Top winning clips
    const clips = detail.top_clips || [];
    $("studio-top-clips").innerHTML = clips.length
      ? clips
          .map((cl) => {
            const label = cl.title ? esc(cl.title) : `#${cl.rank || "-"} &middot; ${esc((cl.platform || "").toUpperCase())}`;
            const userMeta = cl.username ? `@${esc(cl.username)} &middot; ` : "";
            const watchHref = cl.video_url || cl.post_url;
            return `
              <div class="top-clip-item">
                <span style="overflow:hidden; text-overflow:ellipsis; white-space:nowrap;">
                  <strong>${esc((cl.platform || "").toUpperCase())}</strong> &middot; ${userMeta}<span class="mono">${Number(cl.views || 0).toLocaleString()} views</span>
                  ${cl.title ? ` &mdash; ${label}` : ""}
                </span>
                <span style="display:flex; gap:8px; flex-shrink:0;">
                  ${cl.video_url ? `<a href="${esc(cl.video_url)}" target="_blank" rel="noopener noreferrer">MP4 &nearr;</a>` : ""}
                  ${cl.post_url ? `<a href="${esc(cl.post_url)}" target="_blank" rel="noopener noreferrer">Post &nearr;</a>` : ""}
                  ${!watchHref ? "—" : ""}
                </span>
              </div>
            `;
          })
          .join("")
      : `<div style="font-size:12px; color:var(--text-secondary);">No public top clips listed yet.</div>`;
  }

  function renderParsedRules(req) {
    if (!req) return;
    const dur = req.duration_bounds_sec || { min: 8, max: 58, explicit: false };
    $("studio-duration-badge").textContent = `${dur.min}s\u2013${dur.max}s${dur.explicit ? " (Required)" : " (Target)"}`;

    const newAcctWarnings = Array.isArray(req.new_account_warnings) ? req.new_account_warnings : [];
    const readinessHtml = newAcctWarnings.length
      ? newAcctWarnings
          .map((w) => `<div class="badge badge-warn" style="white-space:normal; line-height:1.35;">${esc(w)}</div>`)
          .join("")
      : `<span class="badge badge-ok" style="white-space:normal; line-height:1.35;">New-Account Friendly: No follower, geo, or application gates detected</span>`;

    const contentTypes = Array.isArray(req.content_types) ? req.content_types : [];
    const creatorTypes = Array.isArray(req.creator_types) ? req.creator_types : [];
    const totalViews = Number(req.total_views || state.currentDetail?.total_views || 0);
    const formatsParts = [
      ...contentTypes.map((ct) => `<span class="badge badge-ok">${esc(ct)}</span>`),
      ...creatorTypes.map((cr) => `<span class="badge">${esc(cr)}</span>`),
      ...(totalViews > 0 ? [`<span class="badge mono">${totalViews.toLocaleString()} campaign views</span>`] : []),
    ];
    const formatsHtml = formatsParts.length
      ? formatsParts.join(" ")
      : `<span class="badge">Short-form TikTok / Reels / Shorts</span>`;

    const angles = Array.isArray(req.creative_angles) ? req.creative_angles : [];
    const lockedRules = Number(req.locked_rules_count || 0);
    const lockedRefs = Number(req.locked_references_count || 0);
    let creativeHtml = "";
    if (angles.length) {
      creativeHtml = `<ul class="angles-list">${angles.map((a) => `<li>${esc(a)}</li>`).join("")}</ul>`;
    } else if (contentTypes.length) {
      creativeHtml = `<div style="font-size:12px; color:var(--text-secondary); line-height:1.45;">Campaign did not publish public creative instructions outside Content Rewards, but accepts <strong>${esc(contentTypes.join(", "))}</strong>. Use the official brand videos loaded below and match winning caption tags &amp; pacing from Top Clips.</div>`;
    } else {
      creativeHtml = `<div style="font-size:12px; color:var(--text-secondary); line-height:1.45;">No extra creative notes published in the public brief preview. Study the approved Top Clips above and paste unlocked rules below if needed.</div>`;
    }

    let lockGateHtml = "";
    if (lockedRules > 0 || lockedRefs > 0) {
      const crUrl = state.currentDetail?.cr_url || "https://contentrewards.com";
      lockGateHtml = `
        <div class="rule-row">
          <div class="rule-label">Joined Campaign Reference Materials</div>
          <div class="chips-wrap" style="align-items:center;">
            <span class="badge badge-ok" style="white-space:normal;">Joined on Content Rewards? Paste or share the ${lockedRefs > 0 ? `${lockedRefs} reference link(s)` : "reference materials link"} in the <strong>1-Click Clip</strong> tab &mdash; videos fetch automatically (no login or token needed).</span>
            <a href="${esc(crUrl)}" target="_blank" rel="noopener noreferrer" class="btn btn-sm">Open on Content Rewards &nearr;</a>
          </div>
        </div>
      `;
    }

    const strictSet = new Set((req.strict_required_hashtags || []).map((t) => t.toLowerCase()));
    const tagsHtml = (req.recommended_hashtags || [])
      .map((t) => {
        const isStrict = strictSet.has(t.toLowerCase());
        const suffix = isStrict || t.toLowerCase() === "#ad" ? "" : " (top clips)";
        return `<span class="badge badge-ok mono">${esc(t)}${esc(suffix)}</span>`;
      })
      .join("");

    const strictMentions = req.required_mentions || [];
    const strictMentionSet = new Set(strictMentions.map((m) => m.toLowerCase()));
    const obsMentions = (req.observed_clip_mentions || []).filter((m) => !strictMentionSet.has(m.toLowerCase()));
    const mentionsHtml = [
      ...strictMentions.map((m) => `<span class="badge badge-ok mono">${esc(m)}</span>`),
      ...obsMentions.map((m) => `<span class="badge badge-ok mono">${esc(m)} (top clips)</span>`),
    ].join("") || `<span class="badge">No required @mention</span>`;

    const linksHtml = (req.source_links || []).length
      ? req.source_links
          .map((lnk) => {
            const canLoad = ["gdrive", "youtube", "stream", "cloud_folder"].includes(lnk.kind);
            return `
              <div class="source-chip">
                <span class="badge">${esc(lnk.kind)}</span>
                <a href="${esc(lnk.url)}" target="_blank" rel="noopener noreferrer" style="max-width:210px; overflow:hidden; text-overflow:ellipsis; white-space:nowrap;">${esc(lnk.url)}</a>
                ${canLoad ? `<button type="button" class="btn btn-sm" data-quick-src="${esc(lnk.url)}" data-quick-kind="${esc(lnk.kind)}">Use</button>` : ""}
              </div>
            `;
          })
          .join("")
      : `<span style="font-size:12px; color:var(--text-secondary);">Auto-discovering brand TikToks &amp; footage in Step 1 &rarr;</span>`;

    const warnItems = [...(req.audience_geo_rules || []), ...(req.banned_rules || [])];
    const warnsHtml = warnItems.length
      ? warnItems.map((w) => `<div class="badge badge-warn" style="white-space:normal;">${esc(w)}</div>`).join("")
      : `<span class="badge badge-ok">No explicit geo or banned restrictions parsed</span>`;

    const accHtml = (req.account_and_submission_rules || [])
      .map((r) => `<div style="font-size:12px; color:var(--text-secondary);">&bull; ${esc(r)}</div>`)
      .join("");

    $("studio-rules-grid").innerHTML = `
      <div class="rule-row rule-row-readiness">
        <div class="rule-label">New TikTok Account Readiness</div>
        <div class="chips-wrap">${readinessHtml}</div>
      </div>
      <div class="rule-row">
        <div class="rule-label">Allowed Formats &amp; Creator Roles</div>
        <div class="chips-wrap">${formatsHtml}</div>
      </div>
      <div class="rule-row">
        <div class="rule-label">Creative Brief &amp; Talking Points</div>
        <div>${creativeHtml}</div>
      </div>
      ${lockGateHtml}
      <div class="rule-row">
        <div class="rule-label">Winning Hashtags &amp; Mentions</div>
        <div class="chips-wrap">${tagsHtml} ${mentionsHtml}</div>
      </div>
      <div class="rule-row">
        <div class="rule-label">Detected Source Footage / Channels</div>
        <div class="chips-wrap">${linksHtml}</div>
      </div>
      <div class="rule-row">
        <div class="rule-label">Geo &amp; Restricted Content Signals</div>
        <div class="chips-wrap">${warnsHtml}</div>
      </div>
      <div class="rule-row">
        <div class="rule-label">Submission &amp; Account Rules</div>
        <div>${accHtml}</div>
      </div>
    `;

    $("studio-rules-grid").querySelectorAll("[data-quick-src]").forEach((btn) => {
      btn.addEventListener("click", () => {
        const url = btn.dataset.quickSrc;
        const kind = btn.dataset.quickKind;
        if (kind === "gdrive") {
          activateSourceTab("gdrive");
          $("input-gdrive-url").value = url;
          browseGdrive();
        } else {
          activateSourceTab("url");
          $("input-video-url").value = url;
        }
      });
    });

    // Prefill default watermark from brief @mention or observed brand handle from top_clips
    const recMentions = req.recommended_mentions || req.required_mentions || [];
    if (!$("input-watermark").value && recMentions.length) {
      $("input-watermark").value = recMentions[0];
    }
  }

  function activateSourceTab(tabKey) {
    document.querySelectorAll("[data-src-tab]").forEach((b) => b.classList.toggle("active", b.dataset.srcTab === tabKey));
    ["auto", "gdrive", "url", "upload", "demo"].forEach((k) => {
      $(`pane-src-${k}`).classList.toggle("hidden", k !== tabKey);
    });
  }

  function renderSourcesPanel() {
    $("source-count-badge").textContent = `${state.sources.length} loaded`;
    const listWrap = $("source-selector-wrap");
    const chipsEl = $("source-selector-list");
    if (state.sources.length) {
      listWrap.classList.remove("hidden");
      chipsEl.innerHTML = state.sources
        .map(
          (s) => `
        <button type="button" class="btn btn-sm ${state.activeSource && state.activeSource.id === s.id ? "btn-primary" : ""}" data-select-src="${esc(s.id)}">
          ${esc(s.filename)} (${s.duration_sec}s)
        </button>
      `
        )
        .join("");
      chipsEl.querySelectorAll("[data-select-src]").forEach((b) => {
        b.addEventListener("click", () => {
          state.activeSource = state.sources.find((x) => x.id === b.dataset.selectSrc) || null;
          renderSourcesPanel();
        });
      });
    } else {
      listWrap.classList.add("hidden");
    }

    if (state.activeSource) {
      $("active-source-bar").classList.remove("hidden");
      $("active-source-name").textContent = state.activeSource.filename;
      $("active-source-meta").textContent = `${state.activeSource.width}x${state.activeSource.height} · ${state.activeSource.duration_sec}s · via ${state.activeSource.origin_type}`;
      $("btn-render-clip").disabled = false;

      const dur = Number(state.activeSource.duration_sec || 20);
      if (Number($("input-end-sec").value) > dur || Number($("input-end-sec").value) <= 0) {
        $("input-start-sec").value = "0";
        $("input-end-sec").value = Math.min(dur, 25).toFixed(1);
      }
      updateClipDurationReadout();
      renderMomentsPanel();
    } else {
      $("active-source-bar").classList.add("hidden");
      $("moments-container").classList.add("hidden");
      $("btn-render-clip").disabled = true;
    }
  }

  function updateClipDurationReadout() {
    const s = parseFloat($("input-start-sec").value || "0");
    const e = parseFloat($("input-end-sec").value || "0");
    const d = Math.max(0, e - s);
    $("clip-duration-readout").textContent = `${d.toFixed(1)}s clip`;
  }

  function renderMomentsPanel() {
    const src = state.activeSource;
    if (!src || !src.moments || !src.moments.length) {
      $("moments-container").classList.add("hidden");
      return;
    }
    $("moments-container").classList.remove("hidden");
    $("transcript-preview").textContent = (src.transcript && src.transcript.full_text) || "No speech detected.";

    $("moments-list").innerHTML = src.moments
      .map(
        (m, idx) => `
      <button type="button" class="moment-card ${idx === 0 ? "selected" : ""}" data-moment-idx="${idx}">
        <div class="moment-head mono">
          <span class="badge badge-ok">Moment #${m.rank} (${m.score})</span>
          <span>${m.start_sec}s &rarr; ${m.end_sec}s (${m.duration_sec}s)</span>
        </div>
        <div class="moment-hook">${esc(m.hook_suggestion)}</div>
        <div class="moment-excerpt">${esc(m.transcript_excerpt)}</div>
      </button>
    `
      )
      .join("");

    const applyMoment = (m, idx) => {
      $("moments-list").querySelectorAll(".moment-card").forEach((el, i) => el.classList.toggle("selected", i === idx));
      $("input-start-sec").value = m.start_sec;
      $("input-end-sec").value = m.end_sec;
      $("input-hook-text").value = m.hook_suggestion || "";
      updateClipDurationReadout();
    };

    $("moments-list").querySelectorAll("[data-moment-idx]").forEach((btn) => {
      btn.addEventListener("click", () => {
        const idx = Number(btn.dataset.momentIdx);
        applyMoment(src.moments[idx], idx);
      });
    });

    // Apply top moment automatically right after transcription
    applyMoment(src.moments[0], 0);
  }

  async function loadDemoSource() {
    if (!state.currentCampaignId) return;
    $("btn-load-demo").disabled = true;
    showStatus("source-status-msg", "Synthesizing spoken 16:9 demo source video...", "info");
    try {
      const data = await apiJson("/api/sources/demo", {
        method: "POST",
        headers: { "Content-Type": "application/json" },
        body: JSON.stringify({
          campaign_id: state.currentCampaignId,
          campaign_title: state.currentDetail?.name || "Campaign",
          brand: state.currentDetail?.brand || "Brand",
        }),
      });
      state.sources.unshift(data.source);
      state.activeSource = data.source;
      renderSourcesPanel();
      showStatus("source-status-msg", "Demo source ready! Click 'Transcribe & Find Viral Moments' next.", "ok");
    } catch (err) {
      showStatus("source-status-msg", err.message, "error");
    } finally {
      $("btn-load-demo").disabled = false;
    }
  }

  async function browseGdrive(overrideId = null) {
    const ref = overrideId || $("input-gdrive-url").value.trim();
    if (!ref) return;
    $("btn-browse-gdrive").disabled = true;
    showStatus("source-status-msg", "Listing Google Drive assets (readonly)...", "info");
    try {
      const data = await apiJson("/api/sources/gdrive/list", {
        method: "POST",
        headers: { "Content-Type": "application/json" },
        body: JSON.stringify({ drive_url_or_id: ref }),
      });
      const listEl = $("gdrive-items-list");
      const items = data.items || [];
      if (!items.length) {
        listEl.classList.add("hidden");
        showStatus("source-status-msg", "Drive folder is empty or inaccessible.", "error");
        return;
      }
      listEl.classList.remove("hidden");
      listEl.innerHTML = items
        .map((it) => {
          const sizeMb = it.size ? `${(it.size / 1048576).toFixed(1)} MB` : "";
          const actionBtn = it.is_folder
            ? `<button type="button" class="btn btn-sm" data-open-folder="${esc(it.id)}">Open Folder</button>`
            : `<div class="gdrive-item-actions">
                ${it.is_video ? `<button type="button" class="btn btn-primary btn-sm" data-autoclip-file="${esc(it.id)}" data-dl-name="${esc(it.name)}">&#9889; 1-Click Clip</button>` : ""}
                <button type="button" class="btn ${it.is_video ? "" : "btn-primary"} btn-sm" data-dl-file="${esc(it.id)}" data-dl-name="${esc(it.name)}">Import</button>
              </div>`;
          return `
            <div class="gdrive-item">
              <div style="overflow:hidden; text-overflow:ellipsis; white-space:nowrap; min-width:0;">
                <strong>${it.is_folder ? "[DIR]" : it.is_video ? "[VID]" : "[FILE]"}</strong>
                ${esc(it.name)} <span class="mono" style="color:var(--text-muted); font-size:11px;">${sizeMb}</span>
              </div>
              ${actionBtn}
            </div>
          `;
        })
        .join("");

      listEl.querySelectorAll("[data-open-folder]").forEach((b) => {
        b.addEventListener("click", () => browseGdrive(b.dataset.openFolder));
      });
      listEl.querySelectorAll("[data-autoclip-file]").forEach((b) => {
        b.addEventListener("click", () =>
          runOneClickClip(
            {
              gdrive_file_id: b.dataset.autoclipFile,
              display_name: b.dataset.dlName,
              title: b.dataset.dlName,
            },
            b
          )
        );
      });
      listEl.querySelectorAll("[data-dl-file]").forEach((b) => {
        b.addEventListener("click", () => downloadDriveFile(b.dataset.dlFile, b.dataset.dlName));
      });
      showStatus("source-status-msg", `Found ${items.length} Drive item(s). Tap '\u26A1 1-Click Clip' or 'Import' on a video.`, "ok");
    } catch (err) {
      showStatus("source-status-msg", err.message, "error");
    } finally {
      $("btn-browse-gdrive").disabled = false;
    }
  }

  async function downloadDriveFile(fileId, fileName) {
    showStatus("source-status-msg", `Downloading ${fileName} from Google Drive...`, "info");
    try {
      const data = await apiJson("/api/sources/gdrive/download", {
        method: "POST",
        headers: { "Content-Type": "application/json" },
        body: JSON.stringify({
          campaign_id: state.currentCampaignId,
          file_id_or_url: fileId,
          display_name: fileName,
        }),
      });
      state.sources.unshift(data.source);
      state.activeSource = data.source;
      renderSourcesPanel();
      showStatus("source-status-msg", `Imported ${data.source.filename} (${data.source.duration_sec}s).`, "ok");
    } catch (err) {
      showStatus("source-status-msg", err.message, "error");
    }
  }

  async function fetchVideoUrl() {
    const url = $("input-video-url").value.trim();
    if (!url) return;
    const s = $("input-url-start").value ? parseFloat($("input-url-start").value) : null;
    const e = $("input-url-end").value ? parseFloat($("input-url-end").value) : null;
    $("btn-fetch-url").disabled = true;
    showStatus("source-status-msg", "Downloading video via yt-dlp (up to 1080p MP4)...", "info");
    try {
      const data = await apiJson("/api/sources/url", {
        method: "POST",
        headers: { "Content-Type": "application/json" },
        body: JSON.stringify({
          campaign_id: state.currentCampaignId,
          url,
          start_sec: s,
          end_sec: e,
        }),
      });
      state.sources.unshift(data.source);
      state.activeSource = data.source;
      renderSourcesPanel();
      showStatus("source-status-msg", `Downloaded ${data.source.filename} (${data.source.duration_sec}s).`, "ok");
    } catch (err) {
      showStatus("source-status-msg", err.message, "error");
    } finally {
      $("btn-fetch-url").disabled = false;
    }
  }

  async function uploadSourceFile() {
    const fileInput = $("input-upload-file");
    if (!fileInput.files || !fileInput.files.length) return;
    const fd = new FormData();
    fd.append("campaign_id", state.currentCampaignId);
    fd.append("file", fileInput.files[0]);
    $("btn-upload-source").disabled = true;
    showStatus("source-status-msg", "Uploading and probing video...", "info");
    try {
      const data = await apiJson("/api/sources/upload", { method: "POST", body: fd });
      state.sources.unshift(data.source);
      state.activeSource = data.source;
      renderSourcesPanel();
      showStatus("source-status-msg", `Uploaded ${data.source.filename} (${data.source.duration_sec}s).`, "ok");
    } catch (err) {
      showStatus("source-status-msg", err.message, "error");
    } finally {
      $("btn-upload-source").disabled = false;
    }
  }

  async function transcribeActiveSource() {
    if (!state.activeSource) return;
    $("btn-transcribe").disabled = true;
    $("btn-transcribe").textContent = "Transcribing...";
    showStatus("source-status-msg", "Running Faster-Whisper word-level transcription & viral moment scoring...", "info");
    const bounds = (state.currentRequirements && state.currentRequirements.duration_bounds_sec) || { min: 12, max: 58 };
    try {
      const data = await apiJson(`/api/sources/${encodeURIComponent(state.activeSource.id)}/transcribe`, {
        method: "POST",
        headers: { "Content-Type": "application/json" },
        body: JSON.stringify({ min_dur: bounds.min, max_dur: bounds.max }),
      });
      state.activeSource = data.source;
      const idx = state.sources.findIndex((s) => s.id === data.source.id);
      if (idx !== -1) state.sources[idx] = data.source;
      renderSourcesPanel();
      showStatus("source-status-msg", `Transcribed ${(data.source.transcript?.words || []).length} words and ranked ${data.source.moments.length} viral clip windows.`, "ok");
    } catch (err) {
      showStatus("source-status-msg", err.message, "error");
    } finally {
      $("btn-transcribe").disabled = false;
      $("btn-transcribe").textContent = "Transcribe & Find Viral Moments";
    }
  }

  async function renderTikTokClip() {
    if (!state.activeSource || !state.currentCampaignId) return;
    $("btn-render-clip").disabled = true;
    $("btn-render-clip").textContent = "Rendering 1080x1920 MP4...";
    showStatus("render-status-msg", "Burning word-synced captions, top hook banner, and encoding 9:16 H.264 MP4...", "info");

    try {
      const data = await apiJson("/api/renders", {
        method: "POST",
        headers: { "Content-Type": "application/json" },
        body: JSON.stringify({
          campaign_id: state.currentCampaignId,
          source_id: state.activeSource.id,
          start_sec: parseFloat($("input-start-sec").value || "0"),
          end_sec: parseFloat($("input-end-sec").value || "20"),
          framing: $("select-framing").value,
          captions_enabled: $("chk-captions").checked,
          hook_text: $("input-hook-text").value.trim(),
          watermark_text: $("input-watermark").value.trim(),
          polish_transform: $("chk-polish").checked,
        }),
      });
      state.activeRender = data.render;
      renderOutputPanel(data.render);
      setMobileStudioTab("export");
      showStatus("render-status-msg", "Clip rendered and audited against campaign requirements.", "ok");
    } catch (err) {
      showStatus("render-status-msg", err.message, "error");
    } finally {
      $("btn-render-clip").disabled = false;
      $("btn-render-clip").textContent = "Render 1080\u00d71920 TikTok Clip & Audit";
    }
  }

  function renderOutputPanel(render) {
    $("render-output-panel").classList.remove("hidden");
    const vid = $("rendered-video-preview");
    vid.src = render.url_path;
    vid.load();

    $("btn-download-mp4").href = `/api/renders/${encodeURIComponent(render.id)}/download`;
    $("btn-download-mp4").download = `tiktok_${render.id}.mp4`;
    const shareFb = $("share-feedback");
    if (shareFb) shareFb.textContent = "";
    $("render-spec-line").textContent = `1080\u00d71920 \u00b7 30fps \u00b7 ${render.duration_sec}s \u00b7 ${render.framing}`;

    const comp = render.compliance || {};
    renderCompliance(comp);

    const caps = comp.captions || [];
    $("captions-list").innerHTML = caps
      .map(
        (c, i) => `
      <button type="button" class="sub-tab ${i === 0 ? "active" : ""}" data-cap-idx="${i}">${esc(c.label)}</button>
    `
      )
      .join("");
    $("textarea-active-caption").value = render.caption_text || (caps[0] && caps[0].text) || "";

    $("captions-list").querySelectorAll("[data-cap-idx]").forEach((b) => {
      b.addEventListener("click", () => {
        $("captions-list").querySelectorAll("[data-cap-idx]").forEach((x) => x.classList.remove("active"));
        b.classList.add("active");
        const idx = Number(b.dataset.capIdx);
        $("textarea-active-caption").value = caps[idx].text;
        reauditCaption();
      });
    });

    $("submission-steps-list").innerHTML = (comp.submission_steps || [])
      .map((s) => `<li>${esc(s)}</li>`)
      .join("");
  }

  function renderCompliance(comp) {
    const passCount = comp.pass_count || 0;
    const total = comp.total_checks || 0;
    const badge = $("compliance-score-badge");
    badge.textContent = `${passCount}/${total} Passed`;
    badge.className = `badge mono ${comp.all_passed ? "badge-ok" : "badge-warn"}`;

    $("compliance-checks").innerHTML = (comp.checks || [])
      .map(
        (chk) => `
      <div class="compliance-item">
        <div>
          <div style="font-weight:600;">${esc(chk.label)}</div>
          <div style="color:var(--text-secondary); font-size:11.5px;">${esc(chk.detail)}</div>
        </div>
        <span class="badge ${chk.passed ? "badge-ok" : "badge-bad"}">${chk.passed ? "PASS" : "FIX"}</span>
      </div>
    `
      )
      .join("");
  }

  async function reauditCaption() {
    if (!state.activeRender) return;
    try {
      const data = await apiJson(`/api/renders/${encodeURIComponent(state.activeRender.id)}/audit-caption`, {
        method: "POST",
        headers: { "Content-Type": "application/json" },
        body: JSON.stringify({ caption_text: $("textarea-active-caption").value }),
      });
      renderCompliance(data.compliance);
    } catch (err) {
      console.error(err);
    }
  }

  function fmtDurationSec(sec) {
    if (!sec || Number.isNaN(Number(sec))) return "";
    const total = Math.round(Number(sec));
    const m = Math.floor(total / 60);
    const s = total % 60;
    return `${m}:${String(s).padStart(2, "0")}`;
  }

  async function loadDiscoveredSources(customQuery = "") {
    if (!state.currentCampaignId) return;
    const listEl = $("discovered-sources-list");
    const bannerText = $("auto-sources-banner-text");
    const unlockBtn = $("btn-unlock-official");
    unlockBtn.classList.add("hidden");
    bannerText.textContent = customQuery
      ? `Searching footage for "${customQuery}"...`
      : "Checking official assets, brief portals, and creator footage...";
    listEl.innerHTML = `<div style="font-size:12px; color:var(--text-secondary); padding:8px 2px;">Loading campaign footage options...</div>`;

    try {
      const qParam = customQuery ? `?q=${encodeURIComponent(customQuery)}` : "";
      const data = await apiJson(`/api/campaigns/${encodeURIComponent(state.currentCampaignId)}/discover-sources${qParam}`);
      if (!$("input-discover-query").value && data.query_used) {
        $("input-discover-query").value = data.query_used;
      }
      renderDiscoveredSources(data);
    } catch (err) {
      bannerText.textContent = `Could not scan sources: ${err.message}`;
      listEl.innerHTML = "";
    }
  }

  async function joinAndUnlockOfficial() {
    if (!state.currentCampaignId) return;
    const btn = $("btn-unlock-official");
    btn.disabled = true;
    btn.textContent = "Unlocking...";
    try {
      const data = await apiJson(`/api/campaigns/${encodeURIComponent(state.currentCampaignId)}/join-unlock`, {
        method: "POST",
      });
      if (data.detail && data.requirements) {
        state.currentDetail = data.detail;
        state.currentRequirements = data.requirements;
        renderStudioContract(data.detail, { custom_brief: $("textarea-custom-brief").value, bookmarked: state.bookmarked }, data.requirements);
      }
      if (data.discovered) {
        renderDiscoveredSources(data.discovered);
      }
      showStatus("source-status-msg", "Campaign joined and official assets unlocked!", "ok");
    } catch (err) {
      showStatus("source-status-msg", err.message, "error");
    } finally {
      btn.disabled = false;
      btn.textContent = "Join & Unlock Official Assets";
    }
  }

  async function runOneClickClip(opts, triggerBtn = null) {
    if (!state.currentCampaignId) return;
    const prevBtnText = triggerBtn ? triggerBtn.textContent : "";
    if (triggerBtn) {
      triggerBtn.disabled = true;
      triggerBtn.textContent = "Auto-Clipping...";
    }
    const autoSrcBtn = $("btn-auto-clip-source");
    const renderBtn = $("btn-render-clip");
    if (autoSrcBtn) autoSrcBtn.disabled = true;
    if (renderBtn) renderBtn.disabled = true;

    const busyMsg =
      "1-Click Auto-Clip running: cloud-importing source, transcribing audio, picking best moment, framing 9:16 & auditing compliance...";
    showStatus("source-status-msg", busyMsg, "info");
    showStatus("render-status-msg", busyMsg, "info");

    try {
      const payload = {
        campaign_id: state.currentCampaignId,
        source_id: opts.source_id || null,
        url: opts.url || null,
        gdrive_file_id: opts.gdrive_file_id || null,
        display_name: opts.display_name || opts.title || "",
        start_sec: opts.start_sec ?? null,
        end_sec: opts.end_sec ?? null,
        captions_enabled: $("chk-captions").checked,
        polish_transform: $("chk-polish").checked,
      };
      const data = await apiJson("/api/auto-clip", {
        method: "POST",
        headers: { "Content-Type": "application/json" },
        body: JSON.stringify(payload),
      });

      if (data.source) {
        const idxExisting = state.sources.findIndex((s) => s.id === data.source.id);
        if (idxExisting >= 0) {
          state.sources[idxExisting] = data.source;
        } else {
          state.sources.unshift(data.source);
        }
        state.activeSource = data.source;
        renderSourcesPanel();
      }
      if (data.render) {
        $("input-start-sec").value = data.render.start_sec;
        $("input-end-sec").value = data.render.end_sec;
        if (data.render.framing) $("select-framing").value = data.render.framing;
        if (data.render.hook_text) $("input-hook-text").value = data.render.hook_text;
        if (data.render.watermark_text) $("input-watermark").value = data.render.watermark_text;
        updateClipDurationReadout();

        state.activeRender = data.render;
        renderOutputPanel(data.render);
        setMobileStudioTab("export");

        const passCount = data.render.compliance?.pass_count ?? 0;
        const totalChecks = data.render.compliance?.total_checks ?? 0;
        const doneMsg = `1-Click Clip ready! Rendered ${data.render.duration_sec}s (${data.render.framing}) 9:16 MP4 \u2014 ${passCount}/${totalChecks} compliance checks passed.`;
        showStatus("source-status-msg", doneMsg, "ok");
        showStatus("render-status-msg", doneMsg, "ok");
        $("render-output-panel").scrollIntoView({ behavior: "smooth", block: "start" });
      }
    } catch (err) {
      showStatus("source-status-msg", err.message, "error");
      showStatus("render-status-msg", err.message, "error");
    } finally {
      if (triggerBtn) {
        triggerBtn.disabled = false;
        triggerBtn.textContent = prevBtnText;
      }
      if (autoSrcBtn) autoSrcBtn.disabled = false;
      if (renderBtn) renderBtn.disabled = !state.activeSource;
    }
  }

  async function openDirectInput(raw) {
    const text = (raw || "").trim();
    if (!text) return;
    const uuidRe = /[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}/i;
    if (uuidRe.test(text) && (/contentrewards\.com/i.test(text) || !/https?:\/\//i.test(text))) {
      await openCampaignStudio(text);
      return;
    }
    const looksLikeLinkOrId = /https?:\/\//i.test(text) || /^[a-zA-Z0-9_-]{15,}$/.test(text);
    if (looksLikeLinkOrId) {
      let lastCid = "";
      try {
        lastCid = localStorage.getItem("cr_last_campaign_id") || "";
      } catch (_) {}
      const targetCid = state.currentCampaignId || lastCid || "quick-clip";
      await openCampaignStudio(targetCid, { skipDiscover: true });
      if ($("input-quick-ref-link")) $("input-quick-ref-link").value = text;
      await resolveReferenceLink(text, false);
      return;
    }
    await openCampaignStudio(text);
  }

  async function resolveReferenceLink(rawInput, autoClip = false) {
    const text = (rawInput || "").trim();
    if (!text) {
      showStatus("source-status-msg", "Paste a Google Drive folder/file, Google Doc, Dropbox, TikTok, or video link first.", "info");
      return;
    }
    const fetchBtn = $("btn-fetch-ref-link");
    const clipBtn = $("btn-autoclip-ref-link");
    const pasteBtn = $("btn-paste-ref-link");
    const prevFetch = fetchBtn ? fetchBtn.textContent : "";
    const prevClip = clipBtn ? clipBtn.textContent : "";
    if (fetchBtn) fetchBtn.disabled = true;
    if (clipBtn) clipBtn.disabled = true;
    if (pasteBtn) pasteBtn.disabled = true;
    if (autoClip && clipBtn) clipBtn.textContent = "Fetching & Clipping...";
    else if (fetchBtn) fetchBtn.textContent = "Fetching...";

    const busyMsg = autoClip
      ? "Fetching reference link, importing video, transcribing audio, and rendering 9:16 TikTok clip..."
      : "Scanning reference link and loading video(s)...";
    showStatus("source-status-msg", busyMsg, "info");
    if (autoClip) showStatus("render-status-msg", busyMsg, "info");

    try {
      const data = await apiJson("/api/sources/resolve-link", {
        method: "POST",
        headers: { "Content-Type": "application/json" },
        body: JSON.stringify({
          campaign_id: state.currentCampaignId || "quick-clip",
          url_or_text: text,
          auto_download: true,
          auto_clip: Boolean(autoClip),
          captions_enabled: Boolean($("chk-captions")?.checked ?? true),
          polish_transform: Boolean($("chk-polish")?.checked ?? true),
        }),
      });

      if (data.requirements) {
        state.currentRequirements = data.requirements;
        renderParsedRules(data.requirements);
      }
      if (data.custom_brief && $("textarea-custom-brief")) {
        $("textarea-custom-brief").value = data.custom_brief;
      }

      if (Array.isArray(data.candidates) && data.candidates.length) {
        state.resolvedCandidates = _mergeCandidates(data.candidates, state.resolvedCandidates);
        activateSourceTab("auto");
        renderDiscoveredSources(state.lastDiscoveredPayload);
      }

      if (data.source) {
        const idxExisting = state.sources.findIndex((s) => s.id === data.source.id);
        if (idxExisting >= 0) {
          state.sources[idxExisting] = data.source;
        } else {
          state.sources.unshift(data.source);
        }
        state.activeSource = data.source;
        renderSourcesPanel();
      }

      if (data.render) {
        $("input-start-sec").value = data.render.start_sec;
        $("input-end-sec").value = data.render.end_sec;
        if (data.render.framing) $("select-framing").value = data.render.framing;
        if (data.render.hook_text) $("input-hook-text").value = data.render.hook_text;
        if (data.render.watermark_text) $("input-watermark").value = data.render.watermark_text;
        updateClipDurationReadout();

        state.activeRender = data.render;
        renderOutputPanel(data.render);
        setMobileStudioTab("export");
        $("render-output-panel").scrollIntoView({ behavior: "smooth", block: "start" });
        showStatus("render-status-msg", data.message || "Reference video fetched and 9:16 clip rendered!", "ok");
      }

      const kind = data.source || data.render || (data.candidates || []).some((c) => c.can_cloud_import) ? "ok" : "info";
      showStatus("source-status-msg", data.message || "Reference link processed.", kind);
    } catch (err) {
      showStatus("source-status-msg", err.message, "error");
      if (autoClip) showStatus("render-status-msg", err.message, "error");
    } finally {
      if (fetchBtn) {
        fetchBtn.disabled = false;
        fetchBtn.textContent = prevFetch || "Get Video(s)";
      }
      if (clipBtn) {
        clipBtn.disabled = false;
        clipBtn.textContent = prevClip || "\u26A1 Get & 1-Click Clip";
      }
      if (pasteBtn) pasteBtn.disabled = false;
    }
  }

  function _mergeCandidates(primary, secondary) {
    const out = [];
    const seen = new Set();
    for (const item of [...(primary || []), ...(secondary || [])]) {
      if (!item) continue;
      const key = String(item.gdrive_file_id || item.url || "").trim();
      if (!key || seen.has(key)) continue;
      seen.add(key);
      out.push(item);
    }
    return out;
  }

  function renderDiscoveredSources(payload) {
    if (payload) {
      state.lastDiscoveredPayload = payload;
    } else {
      payload = state.lastDiscoveredPayload || {};
    }
    const bannerText = $("auto-sources-banner-text");
    const unlockBtn = $("btn-unlock-official");
    const lockedRefs = Number(payload.locked_references_count || 0);
    const hasToken = Boolean(payload.has_cr_token);
    const hasOfficial = Boolean(payload.has_official_assets);
    const candidates = _mergeCandidates(state.resolvedCandidates, payload.candidates || []);
    const cloudCount = candidates.filter((c) => Boolean(c.can_cloud_import)).length;

    if (state.resolvedCandidates.length && cloudCount > 0) {
      bannerText.textContent = `${cloudCount} video source(s) ready (shared reference links shown first). Tap '\u26A1 1-Click Clip' to auto-render immediately.`;
      unlockBtn.classList.add("hidden");
    } else if (hasOfficial && cloudCount > 0) {
      const lockSuffix = lockedRefs > 0 ? ` (or paste any joined Drive/Doc link above for ${lockedRefs} extra ref(s))` : "";
      bannerText.textContent = `${cloudCount} 1-click cloud-ready clip source(s) found below${lockSuffix}. Click '\u26A1 1-Click Clip' to auto-render without manual download/upload.`;
      unlockBtn.classList.add("hidden");
    } else if (cloudCount > 0) {
      const lockSuffix = lockedRefs > 0 ? ` (joined? paste the reference link above to pull extra assets)` : "";
      bannerText.textContent = `${cloudCount} 1-click cloud-ready source(s) found below${lockSuffix}. Click '\u26A1 1-Click Clip' to generate a compliant 9:16 MP4 directly.`;
      if (!hasOfficial && lockedRefs > 0 && hasToken) {
        unlockBtn.classList.remove("hidden");
      } else {
        unlockBtn.classList.add("hidden");
      }
    } else if (hasOfficial) {
      bannerText.textContent = "Official campaign footage / portal assets detected below.";
      unlockBtn.classList.add("hidden");
    } else if (lockedRefs > 0 && hasToken) {
      bannerText.textContent = `${lockedRefs} official reference asset(s) are locked behind joining this campaign.`;
      unlockBtn.classList.remove("hidden");
    } else if (lockedRefs > 0) {
      bannerText.textContent = `Joined on Content Rewards? Paste or share the reference materials link in the box above to auto-fetch all ${lockedRefs} asset(s) — no login or token needed.`;
      unlockBtn.classList.add("hidden");
    } else if (state.currentCampaignId === "quick-clip") {
      bannerText.textContent = "Quick Clip mode — paste or share any Google Drive folder/file, Google Doc, Dropbox, TikTok, VOD, or MP4 link above.";
      unlockBtn.classList.add("hidden");
    } else {
      bannerText.textContent = "Showing creator footage matches and campaign reference clips.";
      unlockBtn.classList.add("hidden");
    }

    const listEl = $("discovered-sources-list");
    if (!candidates.length) {
      listEl.innerHTML = `<div style="font-size:12px; color:var(--text-secondary); padding:8px 2px;">Paste a reference link above, refine the search query, or use Google Drive / Upload MP4.</div>`;
      return;
    }

    listEl.innerHTML = candidates
      .map((c, idx) => {
        const badgeCls = ["official_asset", "official_tiktok", "official_channel", "shared_reference"].includes(c.provenance)
          ? "badge-ok"
          : "badge-warn";
        const durStr = fmtDurationSec(c.duration_sec);
        const thumbHtml = c.thumbnail
          ? `<img class="disc-thumb" src="${esc(c.thumbnail)}" alt="" loading="lazy" />`
          : `<div class="disc-thumb"></div>`;

        let actionBtns = "";
        if (c.can_cloud_import && c.source_kind === "gdrive_file") {
          actionBtns = `
            <button type="button" class="btn btn-primary btn-sm" data-disc-autoclip="${idx}">&#9889; 1-Click Clip</button>
            <button type="button" class="btn btn-sm" data-disc-gdrive="${idx}">Load to Editor</button>
          `;
        } else if (c.can_cloud_import && c.source_kind === "direct_import") {
          const clipLbl = c.recommended_slice ? `&#9889; 1-Click Clip (${esc(c.recommended_slice.label)})` : "&#9889; 1-Click Clip";
          actionBtns = `
            <button type="button" class="btn btn-primary btn-sm" data-disc-autoclip="${idx}">${clipLbl}</button>
            <button type="button" class="btn btn-sm" data-disc-import="${idx}">Load to Editor</button>
            ${c.recommended_slice ? `<button type="button" class="btn btn-sm" data-disc-custom-url="${idx}">Full / Custom</button>` : ""}
          `;
        } else if (c.source_kind === "gdrive_folder") {
          actionBtns = `<button type="button" class="btn btn-primary btn-sm" data-disc-folder="${idx}">Browse Drive Folder</button>`;
        } else {
          actionBtns = `
            <a class="btn btn-sm" href="${esc(c.url)}" target="_blank" rel="noopener noreferrer">Open on YouTube &nearr;</a>
            <button type="button" class="btn btn-primary btn-sm" data-disc-upload-hint="${idx}">Upload Saved MP4 &rarr;</button>
          `;
        }

        return `
          <div class="discovered-card">
            ${thumbHtml}
            <div class="disc-body">
              <div class="disc-title">${esc(c.title)}</div>
              <div class="disc-sub">
                <span class="badge ${badgeCls}">${esc(c.provenance_label)}</span>
                <span>${esc(c.channel)}</span>
                ${durStr ? `<span class="mono">&middot; ${durStr}</span>` : ""}
              </div>
            </div>
            <div class="disc-actions">${actionBtns}</div>
          </div>
        `;
      })
      .join("");

    listEl.querySelectorAll("[data-disc-autoclip]").forEach((btn) => {
      btn.addEventListener("click", () => {
        const c = candidates[Number(btn.dataset.discAutoclip)];
        runOneClickClip(
          {
            url: c.source_kind === "gdrive_file" ? null : c.url,
            gdrive_file_id: c.gdrive_file_id || null,
            display_name: c.title,
            start_sec: c.recommended_slice ? c.recommended_slice.start_sec : null,
            end_sec: c.recommended_slice ? c.recommended_slice.end_sec : null,
            title: c.title,
          },
          btn
        );
      });
    });

    listEl.querySelectorAll("[data-disc-gdrive]").forEach((btn) => {
      btn.addEventListener("click", () => {
        const c = candidates[Number(btn.dataset.discGdrive)];
        downloadDriveFile(c.gdrive_file_id, c.title);
      });
    });

    listEl.querySelectorAll("[data-disc-import]").forEach((btn) => {
      btn.addEventListener("click", async () => {
        const c = candidates[Number(btn.dataset.discImport)];
        const s = c.recommended_slice ? c.recommended_slice.start_sec : null;
        const e = c.recommended_slice ? c.recommended_slice.end_sec : null;
        btn.disabled = true;
        btn.textContent = "Loading...";
        showStatus("source-status-msg", `Loading "${c.title}" into Studio...`, "info");
        try {
          const data = await apiJson("/api/sources/url", {
            method: "POST",
            headers: { "Content-Type": "application/json" },
            body: JSON.stringify({
              campaign_id: state.currentCampaignId,
              url: c.url,
              start_sec: s,
              end_sec: e,
            }),
          });
          state.sources.unshift(data.source);
          state.activeSource = data.source;
          renderSourcesPanel();
          showStatus("source-status-msg", `Loaded ${data.source.filename} (${data.source.duration_sec}s). Click '\u26A1 1-Click Auto-Clip' or 'Transcribe & Find Viral Moments'.`, "ok");
        } catch (err) {
          showStatus("source-status-msg", err.message, "error");
        } finally {
          btn.disabled = false;
          btn.textContent = "Load to Editor";
        }
      });
    });

    listEl.querySelectorAll("[data-disc-custom-url]").forEach((btn) => {
      btn.addEventListener("click", () => {
        const c = candidates[Number(btn.dataset.discCustomUrl)];
        activateSourceTab("url");
        $("input-video-url").value = c.url;
      });
    });

    listEl.querySelectorAll("[data-disc-folder]").forEach((btn) => {
      btn.addEventListener("click", () => {
        const c = candidates[Number(btn.dataset.discFolder)];
        activateSourceTab("gdrive");
        $("input-gdrive-url").value = c.url;
        browseGdrive();
      });
    });

    listEl.querySelectorAll("[data-disc-upload-hint]").forEach((btn) => {
      btn.addEventListener("click", () => {
        activateSourceTab("upload");
        showStatus(
          "source-status-msg",
          "YouTube blocks direct stream downloads from cloud server IPs — save the MP4 locally from the YouTube link and upload it here, or paste a Google Drive / Twitch VOD / TikTok link.",
          "info"
        );
      });
    });
  }

  async function saveCustomBrief() {
    if (!state.currentCampaignId) return;
    $("btn-save-brief").disabled = true;
    try {
      const data = await apiJson(`/api/campaigns/${encodeURIComponent(state.currentCampaignId)}/note`, {
        method: "POST",
        headers: { "Content-Type": "application/json" },
        body: JSON.stringify({ custom_brief: $("textarea-custom-brief").value }),
      });
      if (data.requirements) {
        state.currentRequirements = data.requirements;
        renderParsedRules(data.requirements);
      }
      if (state.activeRender) {
        await reauditCaption();
      }
      loadDiscoveredSources($("input-discover-query").value.trim());
      $("btn-save-brief").textContent = "Saved!";
      setTimeout(() => {
        $("btn-save-brief").textContent = "Save & Re-Parse Rules";
      }, 1500);
    } catch (err) {
      console.error(err);
    } finally {
      $("btn-save-brief").disabled = false;
    }
  }

  // Wire event listeners
  $("nav-discover").addEventListener("click", () => switchView("discover"));
  $("nav-studio").addEventListener("click", () => switchView("studio"));
  $("btn-back-discover").addEventListener("click", () => switchView("discover"));
  $("btn-refresh-campaigns").addEventListener("click", () => loadCampaigns(true));

  [
    "filter-platform",
    "filter-sort",
    "filter-min-rate",
    "filter-min-acceptance",
    "filter-min-budget",
    "toggle-new-account",
    "toggle-no-app",
    "toggle-hide-geo",
    "toggle-bookmarked",
  ].forEach((id) => {
    $(id).addEventListener("change", () => loadCampaigns(false));
  });

  let searchTimer = null;
  $("filter-search").addEventListener("input", () => {
    clearTimeout(searchTimer);
    searchTimer = setTimeout(() => loadCampaigns(false), 220);
  });

  $("btn-load-direct").addEventListener("click", () => openDirectInput($("input-direct-campaign").value));
  $("input-direct-campaign").addEventListener("keydown", (e) => {
    if (e.key === "Enter") openDirectInput($("input-direct-campaign").value);
  });

  if ($("btn-paste-ref-link")) {
    $("btn-paste-ref-link").addEventListener("click", async () => {
      try {
        const text = (await navigator.clipboard.readText()) || "";
        if (!text.trim()) {
          showStatus("source-status-msg", "Clipboard is empty — paste your reference link directly into the box.", "info");
          return;
        }
        $("input-quick-ref-link").value = text.trim();
        await resolveReferenceLink(text.trim(), false);
      } catch (_) {
        showStatus("source-status-msg", "Clipboard access blocked by browser — long-press or Ctrl+V to paste into the box.", "info");
        $("input-quick-ref-link").focus();
      }
    });
  }
  if ($("btn-fetch-ref-link")) {
    $("btn-fetch-ref-link").addEventListener("click", () => resolveReferenceLink($("input-quick-ref-link").value, false));
  }
  if ($("btn-autoclip-ref-link")) {
    $("btn-autoclip-ref-link").addEventListener("click", () => resolveReferenceLink($("input-quick-ref-link").value, true));
  }
  if ($("input-quick-ref-link")) {
    $("input-quick-ref-link").addEventListener("keydown", (e) => {
      if (e.key === "Enter") resolveReferenceLink($("input-quick-ref-link").value, false);
    });
  }

  $("btn-bookmark-campaign").addEventListener("click", () => {
    if (state.currentCampaignId) toggleBookmark(state.currentCampaignId);
  });
  $("btn-save-brief").addEventListener("click", saveCustomBrief);

  document.querySelectorAll("[data-src-tab]").forEach((b) => {
    b.addEventListener("click", () => activateSourceTab(b.dataset.srcTab));
  });

  $("btn-discover-sources").addEventListener("click", () => loadDiscoveredSources($("input-discover-query").value.trim()));
  $("input-discover-query").addEventListener("keydown", (e) => {
    if (e.key === "Enter") loadDiscoveredSources($("input-discover-query").value.trim());
  });
  $("btn-unlock-official").addEventListener("click", joinAndUnlockOfficial);
  $("btn-load-demo").addEventListener("click", loadDemoSource);
  $("btn-browse-gdrive").addEventListener("click", () => browseGdrive());
  $("btn-fetch-url").addEventListener("click", fetchVideoUrl);
  $("btn-upload-source").addEventListener("click", uploadSourceFile);
  $("btn-auto-clip-source").addEventListener("click", () => {
    if (state.activeSource) {
      runOneClickClip(
        {
          source_id: state.activeSource.id,
          display_name: state.activeSource.filename,
          title: state.activeSource.filename,
        },
        $("btn-auto-clip-source")
      );
    }
  });
  $("btn-transcribe").addEventListener("click", transcribeActiveSource);

  $("input-start-sec").addEventListener("input", updateClipDurationReadout);
  $("input-end-sec").addEventListener("input", updateClipDurationReadout);
  $("btn-render-clip").addEventListener("click", renderTikTokClip);
  $("btn-reaudit-caption").addEventListener("click", reauditCaption);

  async function copyActiveCaption(showBadge = true) {
    const text = $("textarea-active-caption").value;
    try {
      await navigator.clipboard.writeText(text);
    } catch (_) {
      try {
        $("textarea-active-caption").select();
        document.execCommand("copy");
      } catch (_err) {}
    }
    if (showBadge) {
      $("copy-feedback").textContent = "Copied!";
      setTimeout(() => {
        $("copy-feedback").textContent = "";
      }, 1800);
    }
    return text;
  }

  async function shareToTikTok() {
    if (!state.activeRender) return;
    const btn = $("btn-share-tiktok");
    const fb = $("share-feedback");
    if (btn) {
      btn.disabled = true;
      btn.textContent = "Preparing MP4...";
    }
    if (fb) fb.textContent = "Copying caption & preparing 9:16 MP4...";

    try {
      const caption = await copyActiveCaption(false);
      const downloadUrl = `/api/renders/${encodeURIComponent(state.activeRender.id)}/download`;
      const res = await fetch(downloadUrl);
      if (!res.ok) throw new Error("Could not fetch rendered MP4.");
      const blob = await res.blob();
      const file = new File([blob], `tiktok_${state.activeRender.id}.mp4`, { type: "video/mp4" });

      if (navigator.canShare && navigator.canShare({ files: [file] })) {
        await navigator.share({
          files: [file],
          title: state.currentDetail?.name || "TikTok Clip",
          text: caption,
        });
        if (fb) fb.textContent = "Caption copied & clip sent to Share Sheet!";
      } else {
        $("btn-download-mp4").click();
        if (fb) fb.textContent = "Caption copied & MP4 downloaded! Open TikTok on your phone and upload from Files/Gallery.";
      }
    } catch (err) {
      if (err && err.name === "AbortError") {
        if (fb) fb.textContent = "Share canceled — caption copied & MP4 ready below.";
      } else {
        $("btn-download-mp4").click();
        if (fb) fb.textContent = "Caption copied & MP4 saved! Open TikTok and select the video from your Gallery/Files.";
      }
    } finally {
      if (btn) {
        btn.disabled = false;
        btn.textContent = "Share to TikTok / Phone";
      }
    }
  }

  function initPwa() {
    if ("serviceWorker" in navigator) {
      navigator.serviceWorker.register("/sw.js").catch(() => {});
    }

    const installBtn = $("btn-install-pwa");
    const banner = $("pwa-install-banner");
    const bannerBtn = $("btn-banner-install");
    const dismissBtn = $("btn-banner-dismiss");
    const bannerDesc = $("pwa-install-desc");

    let dismissed = false;
    try {
      dismissed = localStorage.getItem("cr_pwa_banner_dismissed") === "1";
    } catch (_) {}

    const triggerInstall = async () => {
      if (state.deferredInstallPrompt) {
        state.deferredInstallPrompt.prompt();
        try {
          const choice = await state.deferredInstallPrompt.userChoice;
          if (choice && choice.outcome === "accepted") {
            if (installBtn) installBtn.classList.add("hidden");
            if (banner) banner.classList.add("hidden");
          }
        } catch (_) {}
        state.deferredInstallPrompt = null;
      } else if (bannerDesc) {
        bannerDesc.textContent = "On iPhone Safari: tap the Share button at the bottom and choose 'Add to Home Screen'. On Android Chrome: open browser menu -> Install app.";
      }
    };

    window.addEventListener("beforeinstallprompt", (e) => {
      e.preventDefault();
      state.deferredInstallPrompt = e;
      if (installBtn) installBtn.classList.remove("hidden");
      if (banner && !dismissed) banner.classList.remove("hidden");
    });

    window.addEventListener("appinstalled", () => {
      state.deferredInstallPrompt = null;
      if (installBtn) installBtn.classList.add("hidden");
      if (banner) banner.classList.add("hidden");
    });

    const isIos = /(iphone|ipad|ipod)/i.test(navigator.userAgent || "");
    const isStandalone = window.matchMedia?.("(display-mode: standalone)")?.matches || window.navigator.standalone === true;
    if (isIos && !isStandalone && !dismissed && banner) {
      if (bannerDesc) bannerDesc.textContent = "Tap Safari's Share icon then 'Add to Home Screen' to install CR Studio on your iPhone.";
      if (bannerBtn) bannerBtn.textContent = "How to Install";
      banner.classList.remove("hidden");
    }

    if (installBtn) installBtn.addEventListener("click", triggerInstall);
    if (bannerBtn) bannerBtn.addEventListener("click", triggerInstall);
    if (dismissBtn) {
      dismissBtn.addEventListener("click", () => {
        if (banner) banner.classList.add("hidden");
        try {
          localStorage.setItem("cr_pwa_banner_dismissed", "1");
        } catch (_) {}
      });
    }
  }

  $("btn-copy-caption").addEventListener("click", () => copyActiveCaption(true));
  if ($("btn-share-tiktok")) {
    $("btn-share-tiktok").addEventListener("click", shareToTikTok);
  }

  document.querySelectorAll("[data-mobile-studio-tab]").forEach((btn) => {
    btn.addEventListener("click", () => setMobileStudioTab(btn.dataset.mobileStudioTab));
  });
  if ($("btn-mob-back-clip")) {
    $("btn-mob-back-clip").addEventListener("click", () => setMobileStudioTab("clip"));
  }

  if ($("mob-nav-discover")) {
    $("mob-nav-discover").addEventListener("click", () => {
      $("toggle-bookmarked").checked = false;
      loadCampaigns(false);
      switchView("discover");
    });
  }
  if ($("mob-nav-saved")) {
    $("mob-nav-saved").addEventListener("click", () => {
      $("toggle-bookmarked").checked = true;
      loadCampaigns(false);
      switchView("discover");
    });
  }
  if ($("mob-nav-studio")) {
    $("mob-nav-studio").addEventListener("click", () => switchView("studio"));
  }
  if ($("btn-toggle-mobile-filters")) {
    $("btn-toggle-mobile-filters").addEventListener("click", () => {
      const tb = $("filter-toolbar");
      const open = tb.classList.toggle("filters-open");
      $("btn-toggle-mobile-filters").setAttribute("aria-expanded", open ? "true" : "false");
      $("btn-toggle-mobile-filters").textContent = open ? "Hide Filters" : "Filters";
    });
  }

  async function handleIncomingShareParams() {
    const params = new URLSearchParams(window.location.search);
    const rawUrl = (params.get("shared_url") || params.get("url") || "").trim();
    const rawText = (params.get("shared_text") || params.get("text") || "").trim();
    const rawTitle = (params.get("shared_title") || "").trim();
    const combined = [rawUrl, rawText].filter(Boolean).join(" ").trim();
    if (!combined) return;

    try {
      window.history.replaceState({}, "", window.location.pathname || "/");
    } catch (_) {}

    const uuidRe = /[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}/i;
    const urlRe = /https?:\/\/[^\s)\]>\"']+/i;
    const isCrCampaign = /contentrewards\.com/i.test(combined) && uuidRe.test(combined);
    if (isCrCampaign) {
      await openCampaignStudio(combined);
      return;
    }

    const urlMatch = combined.match(urlRe);
    const linkToFetch = urlMatch ? urlMatch[0] : combined;
    let lastCid = "";
    try {
      lastCid = localStorage.getItem("cr_last_campaign_id") || "";
    } catch (_) {}
    const targetCid = state.currentCampaignId || lastCid || "quick-clip";
    await openCampaignStudio(targetCid, { skipDiscover: true });
    if ($("input-quick-ref-link")) {
      $("input-quick-ref-link").value = linkToFetch;
    }
    if (rawTitle) {
      showStatus("source-status-msg", `Loading shared link: ${rawTitle}...`, "info");
    }
    await resolveReferenceLink(linkToFetch, false);
  }

  // Boot
  initPwa();
  loadCampaigns(false);
  handleIncomingShareParams();
})();
