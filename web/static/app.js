(() => {
  "use strict";

  const CATEGORY_COLORS = {
    ENGINE: "#ea580c",
    RUNWAY: "#2563eb",
    WEATHER: "#0d9488",
    CFIT: "#9333ea",
    UNLABELED: "#64748b",
  };
  const LINE_PALETTE = ["#1d4ed8", "#0f766e", "#d97706", "#9333ea", "#dc2626"];

  const state = {
    status: null,
    rank: 500,
    lastSearch: null,
    lastEval: null,
    latentAxes: ["c1", "c2"],
    pdfPage: 1,
    selectedUploadFiles: [],
    statusPollTimer: null,
    svdLoaded: false,
    pdfsLoaded: false,
  };

  // ------------------------------------------------------------------
  // Helpers
  // ------------------------------------------------------------------
  const $ = (sel) => document.querySelector(sel);
  const $$ = (sel) => Array.from(document.querySelectorAll(sel));

  function esc(str) {
    return String(str ?? "")
      .replace(/&/g, "&amp;")
      .replace(/</g, "&lt;")
      .replace(/>/g, "&gt;")
      .replace(/"/g, "&quot;");
  }

  function formatBytes(bytes) {
    if (!bytes) return "0 B";
    const units = ["B", "KB", "MB", "GB"];
    let i = 0;
    let val = bytes;
    while (val >= 1024 && i < units.length - 1) {
      val /= 1024;
      i++;
    }
    return `${val.toFixed(i === 0 ? 0 : 1)} ${units[i]}`;
  }

  function catBadge(cat) {
    const c = (cat || "UNLABELED").toUpperCase();
    const cls = CATEGORY_COLORS[c] ? `cat-${c}` : "cat-UNLABELED";
    return `<span class="cat-badge ${cls}">${esc(c)}</span>`;
  }

  function highlightSnippet(text, terms) {
    let safe = esc(text);
    const uniq = [...new Set((terms || []).filter((t) => t && t.length >= 3))].sort((a, b) => b.length - a.length);
    if (!uniq.length) return safe;
    const pattern = new RegExp(`\\b(${uniq.map((t) => t.replace(/[.*+?^${}()|[\]\\]/g, "\\$&")).join("|")}\\w*)`, "gi");
    return safe.replace(pattern, "<mark>$1</mark>");
  }

  async function apiJson(url, options = {}) {
    const resp = await fetch(url, options);
    const data = await resp.json().catch(() => ({}));
    if (!resp.ok) {
      throw new Error(data.detail || `Request failed (${resp.status})`);
    }
    return data;
  }

  function showBanner(message, type = "warn") {
    const el = $("#global-banner");
    el.className = `banner ${type === "success" ? "success" : type === "error" ? "error" : ""}`;
    el.innerHTML = `<span>${esc(message)}</span><button class="btn btn-ghost btn-xs" type="button">Dismiss</button>`;
    el.querySelector("button").onclick = () => el.classList.add("hidden");
    el.classList.remove("hidden");
  }

  function hideBanner() {
    $("#global-banner").classList.add("hidden");
  }

  // Tooltip controller
  const tooltipEl = $("#chart-tooltip");
  function showTooltip(evt, html) {
    tooltipEl.innerHTML = html;
    tooltipEl.classList.remove("hidden");
    const pad = 12;
    let x = evt.clientX + pad;
    let y = evt.clientY + pad;
    if (x + 280 > window.innerWidth) x = evt.clientX - 280;
    if (y + 120 > window.innerHeight) y = evt.clientY - 100;
    tooltipEl.style.left = `${Math.max(8, x)}px`;
    tooltipEl.style.top = `${Math.max(8, y)}px`;
  }
  function hideTooltip() {
    tooltipEl.classList.add("hidden");
  }

  // ------------------------------------------------------------------
  // Navigation & Engine Status Polling
  // ------------------------------------------------------------------
  $$(".nav-tab").forEach((btn) => {
    btn.addEventListener("click", () => {
      const target = btn.dataset.tab;
      $$(".nav-tab").forEach((b) => {
        b.classList.toggle("active", b === btn);
        b.setAttribute("aria-selected", b === btn ? "true" : "false");
      });
      $$(".tab-panel").forEach((panel) => panel.classList.toggle("active", panel.id === `tab-${target}`));
      if (target === "pdfs" && !state.pdfsLoaded) {
        state.pdfsLoaded = true;
        loadPdfList();
      }
      if (target === "svd" && !state.svdLoaded && state.status?.state === "ready") {
        state.svdLoaded = true;
        loadSvdDiagnostics(parseInt($("#svd-k-num").value, 10) || 150);
      }
    });
  });

  async function refreshStatus() {
    try {
      const st = await apiJson("/api/status");
      const prevState = state.status?.state;
      state.status = st;
      renderStatus(st);

      // Populate dynamic filters once corpus is ready
      if (st.corpus) {
        state.rank = st.corpus.rank;
        const maxRange = Math.min(st.corpus.rank, 600);
        $("#search-k-range").max = String(maxRange);
        $("#search-k-num").max = String(st.corpus.rank);
        $("#svd-k-range").max = String(maxRange);
        $("#svd-k-num").max = String(st.corpus.rank);

        populateSelect("#search-category", Object.keys(st.corpus.categories), "All Categories");
        populateSelect("#search-year", st.corpus.years, "All Years");
      }
      if (st.pdf_db?.years) {
        populateSelect("#pdf-filter-year", st.pdf_db.years, "All Years");
      }

      if (prevState !== "ready" && st.state === "ready") {
        // Trigger initial search automatically so user sees rich results immediately
        if (!state.lastSearch) {
          runSearch();
        }
      }

      const shouldPoll = st.state === "initializing" || st.state === "loading" || st.state === "rebuilding" || st.rebuild?.running;
      clearTimeout(state.statusPollTimer);
      if (shouldPoll) {
        state.statusPollTimer = setTimeout(refreshStatus, 1800);
      } else if (prevState === "rebuilding" && st.state === "ready") {
        showBanner(st.rebuild?.message || "SVD index rebuilt successfully.", "success");
        if (state.pdfsLoaded) loadPdfList();
        if (state.svdLoaded) loadSvdDiagnostics(parseInt($("#svd-k-num").value, 10) || 150);
      }
    } catch (err) {
      $("#engine-status-pill").textContent = "Server offline";
      $("#engine-status-pill").className = "status-pill error";
    }
  }

  function populateSelect(selector, values, allLabel) {
    const sel = $(selector);
    const current = sel.value || "ALL";
    const opts = [`<option value="ALL">${esc(allLabel)}</option>`];
    values.forEach((v) => opts.push(`<option value="${esc(v)}">${esc(v)}</option>`));
    sel.innerHTML = opts.join("");
    if ([...sel.options].some((o) => o.value === current)) sel.value = current;
  }

  function renderStatus(st) {
    const pill = $("#engine-status-pill");
    const hdrRebuild = $("#header-rebuild-btn");
    const rebuildCard = $("#pdf-rebuild-card");
    const rebuildBtn = $("#rebuild-index-btn");

    if (st.state === "ready") {
      pill.textContent = `Ready • ${st.corpus.n_docs.toLocaleString()} docs (r=${st.corpus.rank})`;
      pill.className = "status-pill ready";
    } else if (st.state === "rebuilding") {
      pill.textContent = `Rebuilding SVD...`;
      pill.className = "status-pill rebuilding";
      showBanner(st.rebuild?.message || "Re-ingesting PDFs and computing SVD...", "warn");
    } else if (st.state === "loading" || st.state === "initializing") {
      pill.textContent = "Loading SVD cache...";
      pill.className = "status-pill loading";
    } else if (st.state === "empty") {
      pill.textContent = "Empty corpus";
      pill.className = "status-pill loading";
    } else {
      pill.textContent = "Error";
      pill.className = "status-pill error";
      showBanner(st.error || "Engine failed to load.", "error");
    }

    const isStale = Boolean(st.index_stale) && st.state === "ready";
    hdrRebuild.classList.toggle("hidden", !isStale);
    rebuildCard.classList.toggle("stale", isStale);
    rebuildBtn.disabled = Boolean(st.rebuild?.running);
    rebuildBtn.textContent = st.rebuild?.running ? "Rebuilding SVD..." : "Re-ingest & Rebuild SVD Index";
    if (isStale) {
      $("#pdf-rebuild-desc").textContent =
        `${st.pdf_db.pending_index} uploaded PDF(s) or recent deletions are not yet reflected in the active SVD index. Click rebuild to update.`;
    } else if (st.rebuild?.stage === "completed") {
      $("#pdf-rebuild-desc").textContent = st.rebuild.message;
    }
  }

  async function triggerRebuild() {
    try {
      await apiJson("/api/index/rebuild", { method: "POST" });
      showBanner("Started background PDF ingestion & SVD index rebuild...", "warn");
      refreshStatus();
    } catch (err) {
      showBanner(`Rebuild failed to start: ${err.message}`, "error");
    }
  }
  $("#header-rebuild-btn").addEventListener("click", triggerRebuild);
  $("#rebuild-index-btn").addEventListener("click", triggerRebuild);

  // ------------------------------------------------------------------
  // TAB 1: SEARCH QUERY & VISUALIZATION
  // ------------------------------------------------------------------
  function syncKInputs(rangeSel, numSel, valSel, onDone) {
    const r = $(rangeSel);
    const n = $(numSel);
    const v = $(valSel);
    r.addEventListener("input", () => {
      n.value = r.value;
      v.textContent = r.value;
    });
    r.addEventListener("change", () => onDone(parseInt(r.value, 10)));
    n.addEventListener("change", () => {
      const clamped = Math.max(1, Math.min(state.rank, parseInt(n.value, 10) || 1));
      n.value = clamped;
      r.value = Math.min(parseInt(r.max, 10), clamped);
      v.textContent = clamped;
      onDone(clamped);
    });
  }

  syncKInputs("#search-k-range", "#search-k-num", "#search-k-val", () => {
    if ($("#search-query").value.trim() && state.status?.state === "ready") {
      runSearch();
    }
  });

  syncKInputs("#svd-k-range", "#svd-k-num", "#svd-k-val", (k) => {
    if (state.status?.state === "ready") loadSvdDiagnostics(k);
  });

  $$(".chip[data-sample]").forEach((chip) => {
    chip.addEventListener("click", () => {
      $("#search-query").value = chip.dataset.sample;
      runSearch();
    });
  });

  $("#search-form").addEventListener("submit", (e) => {
    e.preventDefault();
    runSearch();
  });

  ["#search-mode", "#search-top-n", "#search-category", "#search-year"].forEach((sel) => {
    $(sel).addEventListener("change", () => {
      if (state.lastSearch) runSearch();
    });
  });

  async function runSearch() {
    const query = $("#search-query").value.trim();
    if (!query) return;
    const btn = $("#search-submit-btn");
    btn.disabled = true;
    btn.textContent = "Searching...";

    try {
      const payload = {
        query,
        k: parseInt($("#search-k-num").value, 10) || 150,
        top_n: parseInt($("#search-top-n").value, 10) || 10,
        mode: $("#search-mode").value,
        category: $("#search-category").value,
        year: $("#search-year").value,
      };
      const data = await apiJson("/api/search", {
        method: "POST",
        headers: { "Content-Type": "application/json" },
        body: JSON.stringify(payload),
      });
      state.lastSearch = data;
      hideBanner();
      renderSearchResults(data);
    } catch (err) {
      showBanner(err.message, "error");
    } finally {
      btn.disabled = false;
      btn.textContent = "Search";
    }
  }

  function renderSearchResults(data) {
    $("#search-empty-state").classList.add("hidden");
    $("#search-results-container").classList.remove("hidden");

    // 1. Query Pipeline Inspector
    const ins = data.inspection;
    const matchedHtml = ins.matched_terms.length
      ? ins.matched_terms
          .map(
            (t) =>
              `<span class="token-pill">${esc(t.source_token)} &rarr; ${esc(t.term)} <span class="token-idf">IDF ${t.idf}</span></span>`
          )
          .join("")
      : `<span class="card-sub">No vocabulary terms matched.</span>`;
    const oovHtml = ins.oov_terms.length
      ? ins.oov_terms.map((t) => `<span class="token-pill oov">${esc(t)} (OOV)</span>`).join("")
      : "";
    $("#query-inspector").innerHTML = `
      <div class="inspector-row">
        <strong>Query Pipeline (${ins.use_stemming ? "Porter Stemmed" : "Unstemmed"}):</strong>
        ${matchedHtml}
        ${oovHtml}
        <span class="card-sub mono" style="margin-left:auto">||q||<sub>2</sub> = ${ins.q_norm}</span>
      </div>
    `;

    // 2. KPI Strip
    const s = data.summary;
    $("#search-kpis").innerHTML = `
      <div class="kpi-card">
        <div class="kpi-label">Top SVD-LSI Score</div>
        <div class="kpi-value">${s.top_lsi_score.toFixed(4)}</div>
        <div class="kpi-sub">Cosine similarity at k=${data.k}</div>
      </div>
      <div class="kpi-card">
        <div class="kpi-label">Top VSM Score</div>
        <div class="kpi-value">${s.top_vsm_score.toFixed(4)}</div>
        <div class="kpi-sub">Exact TF-IDF baseline</div>
      </div>
      <div class="kpi-card">
        <div class="kpi-label">Top-${data.top_n} Overlap</div>
        <div class="kpi-value">${s.overlap_top_n} / ${data.top_n}</div>
        <div class="kpi-sub">${s.semantic_discoveries} latent-only hits</div>
      </div>
      <div class="kpi-card">
        <div class="kpi-label">Retained Energy</div>
        <div class="kpi-value">${s.energy_percent}%</div>
        <div class="kpi-sub">Frobenius err: ${s.frobenius_error}</div>
      </div>
      <div class="kpi-card">
        <div class="kpi-label">Query Latency</div>
        <div class="kpi-value">${data.elapsed_ms} ms</div>
        <div class="kpi-sub">${data.total_candidates.toLocaleString()} candidates</div>
      </div>
    `;

    // 3. Interactive SVG Charts
    renderScoreComparisonChart("#chart-score-comparison", data.charts.score_comparison, data.k);
    renderScoreVsKChart("#chart-score-vs-k", data.charts.score_vs_k, data.k);
    renderLatentProjectionChart("#chart-latent-space", data.charts.latent_projection, state.latentAxes);

    // 4. Rich Cards
    const highlightTerms = [...ins.filtered_tokens, ...ins.matched_terms.map((m) => m.term)];
    const cardsEl = $("#search-cards-list");
    if (!data.results.length) {
      cardsEl.innerHTML = `<div class="card empty-state"><p>No matching documents for the selected filters.</p></div>`;
    } else {
      cardsEl.innerHTML = data.results
        .map((hit) => {
          const lsiPct = Math.max(0, Math.min(100, Math.round(hit.lsi_score * 100)));
          const vsmPct = Math.max(0, Math.min(100, Math.round(hit.vsm_score * 100)));
          const shiftHtml =
            hit.rank_shift > 0
              ? `<span class="shift-badge shift-up" title="LSI ranked this higher than VSM">&uarr; +${hit.rank_shift} in LSI</span>`
              : hit.rank_shift < 0
              ? `<span class="shift-badge shift-down" title="VSM ranked this higher">${hit.rank_shift} vs VSM</span>`
              : `<span class="shift-badge shift-down">= same rank</span>`;

          return `
            <article class="result-card" data-doc-id="${esc(hit.doc_id)}">
              <div class="result-top">
                <div>
                  <div class="result-title-row">
                    <span class="rank-badge">#${hit.rank}</span>
                    <span class="doc-title">${esc(hit.doc_id)}</span>
                    ${catBadge(hit.category)}
                    ${shiftHtml}
                  </div>
                  <div class="meta-line">
                    <span><strong>Year/Date:</strong> ${esc(hit.date || hit.year || "-")}</span>
                    ${hit.aircraft_type ? `<span><strong>Aircraft:</strong> ${esc(hit.aircraft_type)}</span>` : ""}
                    ${hit.phase ? `<span><strong>Phase:</strong> ${esc(hit.phase)}</span>` : ""}
                    <span><strong>Words:</strong> ${hit.word_count.toLocaleString()}</span>
                    <span class="mono">LSI #${hit.lsi_rank} | VSM #${hit.vsm_rank}</span>
                  </div>
                </div>
                <div class="score-bars">
                  <div class="score-meter">
                    <div class="score-meter-head"><span>SVD-LSI</span><strong>${hit.lsi_score.toFixed(4)}</strong></div>
                    <div class="meter-track"><div class="meter-fill meter-lsi" style="width:${lsiPct}%"></div></div>
                  </div>
                  <div class="score-meter">
                    <div class="score-meter-head"><span>VSM</span><strong>${hit.vsm_score.toFixed(4)}</strong></div>
                    <div class="meter-track"><div class="meter-fill meter-vsm" style="width:${vsmPct}%"></div></div>
                  </div>
                </div>
              </div>

              <p class="snippet">${highlightSnippet(hit.snippet, highlightTerms)}</p>

              <div class="card-images-strip" id="imgs-${esc(hit.doc_id)}">
                ${hit.has_pdf ? `<span class="img-hint">Loading embedded PDF images...</span>` : `<span class="img-hint">Raw PDF not found on disk</span>`}
              </div>

              <div class="result-footer">
                <div class="btn-group">
                  <button class="btn btn-primary btn-sm preview-doc-btn" data-doc-id="${esc(hit.doc_id)}" type="button">
                    ${hit.has_pdf ? "Preview PDF &amp; Details" : "View Full Narrative"}
                  </button>
                  ${
                    hit.has_pdf
                      ? `<a class="btn btn-ghost btn-sm" href="${esc(hit.pdf_url)}?download=1" download>Download PDF</a>`
                      : ""
                  }
                </div>
                ${
                  hit.source_url
                    ? `<a class="card-sub" href="${esc(hit.source_url)}" target="_blank" rel="noopener">ASN Source &nearr;</a>`
                    : `<span class="card-sub mono">${esc(hit.pdf_filename || "")}</span>`
                }
              </div>
            </article>
          `;
        })
        .join("");

      cardsEl.querySelectorAll(".preview-doc-btn").forEach((btn) => {
        btn.addEventListener("click", () => openDocumentDrawer(btn.dataset.docId));
      });

      // Lazily load embedded PDF images for top results
      data.results.forEach((hit) => {
        if (hit.has_pdf) loadCardImages(hit.doc_id);
      });
    }

    // 5. Side-by-side Table
    const tbody = $("#search-comparison-table tbody");
    tbody.innerHTML = data.comparison_table
      .map(
        (r) => `
        <tr>
          <td class="mono"><strong>#${r.rank}</strong></td>
          <td><a href="#" class="mono preview-link" data-doc-id="${esc(r.vsm_doc_id)}">${esc(r.vsm_doc_id)}</a></td>
          <td>${catBadge(r.vsm_category)}</td>
          <td class="mono">${r.vsm_score.toFixed(4)}</td>
          <td><a href="#" class="mono preview-link" data-doc-id="${esc(r.lsi_doc_id)}">${esc(r.lsi_doc_id)}</a></td>
          <td>${catBadge(r.lsi_category)}</td>
          <td class="mono"><strong>${r.lsi_score.toFixed(4)}</strong></td>
        </tr>
      `
      )
      .join("");
    tbody.querySelectorAll(".preview-link").forEach((link) => {
      link.addEventListener("click", (e) => {
        e.preventDefault();
        openDocumentDrawer(link.dataset.docId);
      });
    });
  }

  async function loadCardImages(docId) {
    const strip = document.getElementById(`imgs-${docId}`);
    if (!strip) return;
    try {
      const manifest = await apiJson(`/api/pdfs/${encodeURIComponent(docId)}/images`);
      if (!manifest.images || !manifest.images.length) {
        strip.innerHTML = `<span class="img-hint">Text-only PDF (${manifest.page_count || "?"} pages — no embedded raster images)</span>`;
        return;
      }
      strip.innerHTML = manifest.images
        .map(
          (img) =>
            `<img class="pdf-thumb" src="${esc(img.url)}" alt="Figure p.${img.page}" title="Page ${img.page} (${img.width}x${img.height}) — click to enlarge" data-full="${esc(img.url)}" data-cap="${esc(docId)} — Page ${img.page} (${img.width}x${img.height})" />`
        )
        .join("");
      strip.querySelectorAll(".pdf-thumb").forEach((imgEl) => {
        imgEl.addEventListener("click", () => openLightbox(imgEl.dataset.full, imgEl.dataset.cap));
      });
    } catch {
      strip.innerHTML = `<span class="img-hint">Could not inspect PDF images</span>`;
    }
  }

  // Toggle cards vs comparison table
  $("#view-cards-btn").addEventListener("click", () => {
    $("#view-cards-btn").classList.add("active");
    $("#view-table-btn").classList.remove("active");
    $("#search-cards-list").classList.remove("hidden");
    $("#search-comparison-table-wrap").classList.add("hidden");
  });
  $("#view-table-btn").addEventListener("click", () => {
    $("#view-table-btn").classList.add("active");
    $("#view-cards-btn").classList.remove("active");
    $("#search-cards-list").classList.add("hidden");
    $("#search-comparison-table-wrap").classList.remove("hidden");
  });

  // Latent projection axis buttons
  $$(".axis-btn").forEach((btn) => {
    btn.addEventListener("click", () => {
      $$(".axis-btn").forEach((b) => b.classList.toggle("active", b === btn));
      state.latentAxes = btn.dataset.axes.split(",");
      if (state.lastSearch) {
        renderLatentProjectionChart("#chart-latent-space", state.lastSearch.charts.latent_projection, state.latentAxes);
      }
    });
  });

  // Search table & chart PNG downloads
  $$(".search-export-btn").forEach((btn) => {
    btn.addEventListener("click", () => {
      if (!state.lastSearch) return;
      const d = state.lastSearch;
      const qs = new URLSearchParams({
        query: d.query,
        k: String(d.k),
        top_n: String(d.top_n),
        mode: d.mode,
        fmt: btn.dataset.fmt,
      });
      window.location.href = `/api/search/export?${qs.toString()}`;
    });
  });

  $("#dl-score-comp-png").addEventListener("click", () => {
    if (!state.lastSearch) return;
    const qs = new URLSearchParams({ query: state.lastSearch.query, k: String(state.lastSearch.k), top_n: String(Math.min(10, state.lastSearch.top_n)) });
    window.open(`/api/charts/score_comparison.png?${qs}`, "_blank");
  });
  $("#dl-score-k-png").addEventListener("click", () => {
    if (!state.lastSearch) return;
    const qs = new URLSearchParams({ query: state.lastSearch.query, k: String(state.lastSearch.k), top_n: "5" });
    window.open(`/api/charts/score_vs_k.png?${qs}`, "_blank");
  });

  // ------------------------------------------------------------------
  // INTERACTIVE ZERO-DEPENDENCY SVG CHARTS
  // ------------------------------------------------------------------
  function renderScoreComparisonChart(containerSel, rows, k) {
    const host = $(containerSel);
    if (!rows || !rows.length) {
      host.innerHTML = `<p class="empty-state">No data</p>`;
      return;
    }
    const W = 540, H = 250;
    const pad = { top: 18, right: 16, bottom: 64, left: 44 };
    const cw = W - pad.left - pad.right;
    const ch = H - pad.top - pad.bottom;
    const maxVal = Math.max(0.1, ...rows.flatMap((r) => [r.vsm_score, r.lsi_score]));
    const yScale = (v) => pad.top + ch - (Math.max(0, v) / maxVal) * ch;
    const groupW = cw / rows.length;
    const barW = Math.max(6, Math.min(20, groupW * 0.34));

    let grid = "";
    for (let t = 0; t <= 4; t++) {
      const val = (maxVal * t) / 4;
      const y = yScale(val);
      grid += `<line x1="${pad.left}" y1="${y}" x2="${W - pad.right}" y2="${y}" stroke="#e2e8f0" stroke-dasharray="3,3" />`;
      grid += `<text x="${pad.left - 6}" y="${y + 4}" text-anchor="end" font-size="10" fill="#64748b">${val.toFixed(2)}</text>`;
    }

    let bars = "";
    rows.forEach((r, i) => {
      const cx = pad.left + i * groupW + groupW / 2;
      const yV = yScale(r.vsm_score);
      const yL = yScale(r.lsi_score);
      const hV = Math.max(1, pad.top + ch - yV);
      const hL = Math.max(1, pad.top + ch - yL);
      const tip = esc(`<strong>${r.doc_id}</strong><br/>Category: ${r.category}<br/>VSM: ${r.vsm_score.toFixed(4)}<br/>SVD-LSI (k=${k}): ${r.lsi_score.toFixed(4)}`);
      bars += `<rect class="svg-hover" data-tip="${tip}" x="${cx - barW - 1}" y="${yV}" width="${barW}" height="${hV}" rx="2" fill="#94a3b8" />`;
      bars += `<rect class="svg-hover" data-tip="${tip}" x="${cx + 1}" y="${yL}" width="${barW}" height="${hL}" rx="2" fill="#1d4ed8" />`;
      const shortLbl = `#${i + 1}`;
      bars += `<text x="${cx}" y="${H - 44}" text-anchor="middle" font-size="10" fill="#475569" font-family="monospace">${shortLbl}</text>`;
    });

    host.innerHTML = `
      <svg viewBox="0 0 ${W} ${H}">
        ${grid}
        <line x1="${pad.left}" y1="${pad.top + ch}" x2="${W - pad.right}" y2="${pad.top + ch}" stroke="#cbd5e1" />
        ${bars}
      </svg>
      <div class="chart-legend">
        <span class="legend-item"><span class="legend-swatch" style="background:#94a3b8"></span>VSM Baseline</span>
        <span class="legend-item"><span class="legend-swatch" style="background:#1d4ed8"></span>SVD-LSI (k=${k})</span>
      </div>
    `;
    bindSvgTooltips(host);
  }

  function renderScoreVsKChart(containerSel, chartData, activeK) {
    const host = $(containerSel);
    const { ks, series } = chartData || {};
    if (!ks || !ks.length || !series || !series.length) {
      host.innerHTML = `<p class="empty-state">No data</p>`;
      return;
    }
    const W = 540, H = 250;
    const pad = { top: 18, right: 18, bottom: 38, left: 46 };
    const cw = W - pad.left - pad.right;
    const ch = H - pad.top - pad.bottom;

    const allScores = series.flatMap((s) => s.scores);
    const minY = Math.min(0, ...allScores);
    const maxY = Math.max(0.1, ...allScores);
    const minX = ks[0];
    const maxX = Math.max(ks[ks.length - 1], minX + 1);
    const xScale = (x) => pad.left + ((x - minX) / (maxX - minX)) * cw;
    const yScale = (y) => pad.top + ch - ((y - minY) / (maxY - minY || 1)) * ch;

    let grid = "";
    for (let t = 0; t <= 4; t++) {
      const val = minY + ((maxY - minY) * t) / 4;
      const y = yScale(val);
      grid += `<line x1="${pad.left}" y1="${y}" x2="${W - pad.right}" y2="${y}" stroke="#e2e8f0" stroke-dasharray="3,3" />`;
      grid += `<text x="${pad.left - 6}" y="${y + 4}" text-anchor="end" font-size="10" fill="#64748b">${val.toFixed(2)}</text>`;
    }

    const kLineX = xScale(activeK);
    let paths = `<line x1="${kLineX}" y1="${pad.top}" x2="${kLineX}" y2="${pad.top + ch}" stroke="#dc2626" stroke-dasharray="4,4" stroke-width="1.3" />`;
    let legend = "";

    series.forEach((s, si) => {
      const color = LINE_PALETTE[si % LINE_PALETTE.length];
      const pts = ks.map((kv, i) => `${xScale(kv).toFixed(1)},${yScale(s.scores[i]).toFixed(1)}`).join(" ");
      paths += `<polyline fill="none" stroke="${color}" stroke-width="2" points="${pts}" />`;
      ks.forEach((kv, i) => {
        const tip = esc(`<strong>#${si + 1} ${s.doc_id}</strong><br/>k = ${kv}<br/>LSI Score: ${s.scores[i].toFixed(4)}`);
        paths += `<circle class="svg-hover" data-tip="${tip}" cx="${xScale(kv)}" cy="${yScale(s.scores[i])}" r="3.5" fill="${color}" stroke="#fff" stroke-width="1" />`;
      });
      legend += `<span class="legend-item"><span class="legend-swatch" style="background:${color}"></span>#${si + 1} ${esc(s.doc_id.slice(-16))}</span>`;
    });

    const xTicks = ks.filter((_, i) => i === 0 || i === ks.length - 1 || i % Math.ceil(ks.length / 5) === 0);
    const xAxisLabels = xTicks
      .map((kv) => `<text x="${xScale(kv)}" y="${H - 12}" text-anchor="middle" font-size="10" fill="#64748b">${kv}</text>`)
      .join("");

    host.innerHTML = `
      <svg viewBox="0 0 ${W} ${H}">
        ${grid}
        <line x1="${pad.left}" y1="${pad.top + ch}" x2="${W - pad.right}" y2="${pad.top + ch}" stroke="#cbd5e1" />
        ${paths}
        ${xAxisLabels}
      </svg>
      <div class="chart-legend">${legend}</div>
    `;
    bindSvgTooltips(host);
  }

  function renderLatentProjectionChart(containerSel, proj, axes) {
    const host = $(containerSel);
    if (!proj || !proj.points || !proj.points.length) {
      host.innerHTML = `<p class="empty-state">No projection data</p>`;
      return;
    }
    const [axX, axY] = axes;
    const W = 900, H = 300;
    const pad = { top: 20, right: 24, bottom: 34, left: 48 };
    const cw = W - pad.left - pad.right;
    const ch = H - pad.top - pad.bottom;

    const allX = proj.points.map((p) => p[axX]);
    const allY = proj.points.map((p) => p[axY]);
    if (proj.query_point.has_signal) {
      allX.push(proj.query_point[axX]);
      allY.push(proj.query_point[axY]);
    }
    const minX = Math.min(...allX) - 0.04;
    const maxX = Math.max(...allX) + 0.04;
    const minY = Math.min(...allY) - 0.04;
    const maxY = Math.max(...allY) + 0.04;

    const xScale = (x) => pad.left + ((x - minX) / (maxX - minX || 1)) * cw;
    const yScale = (y) => pad.top + ch - ((y - minY) / (maxY - minY || 1)) * ch;

    let bgDots = "";
    let topDots = "";

    proj.points.forEach((p) => {
      const cx = xScale(p[axX]);
      const cy = yScale(p[axY]);
      const color = CATEGORY_COLORS[p.category] || CATEGORY_COLORS.UNLABELED;
      const tip = esc(
        `<strong>${p.is_top ? `#${p.rank} ` : ""}${p.doc_id}</strong><br/>Category: ${p.category}<br/>LSI Score: ${p.score.toFixed(4)}<br/><em>Click to preview PDF</em>`
      );
      if (p.is_top) {
        topDots += `<circle class="svg-hover svg-click-doc" data-doc-id="${esc(p.doc_id)}" data-tip="${tip}" cx="${cx}" cy="${cy}" r="6" fill="${color}" stroke="#0f172a" stroke-width="1.5" style="cursor:pointer" />`;
      } else {
        bgDots += `<circle class="svg-hover svg-click-doc" data-doc-id="${esc(p.doc_id)}" data-tip="${tip}" cx="${cx}" cy="${cy}" r="3.2" fill="${color}" fill-opacity="0.32" style="cursor:pointer" />`;
      }
    });

    let queryMarker = "";
    if (proj.query_point.has_signal) {
      const qx = xScale(proj.query_point[axX]);
      const qy = yScale(proj.query_point[axY]);
      const qTip = esc(`<strong>Projected Query q&#770;</strong><br/>"${proj.query_point.label}"`);
      queryMarker = `
        <g class="svg-hover" data-tip="${qTip}" transform="translate(${qx},${qy})">
          <polygon points="0,-10 3,-3 10,-3 4.5,1.5 6.5,9 0,4.5 -6.5,9 -4.5,1.5 -10,-3 -3,-3" fill="#dc2626" stroke="#ffffff" stroke-width="1.5" />
        </g>
      `;
    }

    const zeroX = minX < 0 && maxX > 0 ? `<line x1="${xScale(0)}" y1="${pad.top}" x2="${xScale(0)}" y2="${pad.top + ch}" stroke="#cbd5e1" stroke-dasharray="3,3" />` : "";
    const zeroY = minY < 0 && maxY > 0 ? `<line x1="${pad.left}" y1="${yScale(0)}" x2="${W - pad.right}" y2="${yScale(0)}" stroke="#cbd5e1" stroke-dasharray="3,3" />` : "";

    host.innerHTML = `
      <svg viewBox="0 0 ${W} ${H}">
        <rect x="${pad.left}" y="${pad.top}" width="${cw}" height="${ch}" fill="#f8fafc" stroke="#e2e8f0" rx="4" />
        ${zeroX}${zeroY}
        ${bgDots}
        ${topDots}
        ${queryMarker}
        <text x="${W / 2}" y="${H - 8}" text-anchor="middle" font-size="11" fill="#475569">Normalized Latent Component ${axX.toUpperCase()}</text>
        <text x="14" y="${H / 2}" text-anchor="middle" font-size="11" fill="#475569" transform="rotate(-90 14 ${H / 2})">${axY.toUpperCase()}</text>
      </svg>
      <div class="chart-legend">
        <span class="legend-item"><span class="legend-swatch" style="background:#dc2626"></span>Projected Query q&#770;</span>
        ${Object.entries(CATEGORY_COLORS)
          .map(([cat, col]) => `<span class="legend-item"><span class="legend-swatch" style="background:${col}"></span>${cat}</span>`)
          .join("")}
        <span class="legend-item">(Outlined circles = Top retrieved)</span>
      </div>
    `;
    bindSvgTooltips(host);
    host.querySelectorAll(".svg-click-doc").forEach((el) => {
      el.addEventListener("click", () => openDocumentDrawer(el.dataset.docId));
    });
  }

  function renderSimpleLineChart(containerSel, points, { xKey, yKey, color, kMarker, xLabel, yLabel, baselineY, secondKey, secondColor, secondLabel }) {
    const host = $(containerSel);
    if (!points || !points.length) {
      host.innerHTML = `<p class="empty-state">No data</p>`;
      return;
    }
    const W = 540, H = 250;
    const pad = { top: 18, right: 18, bottom: 38, left: 52 };
    const cw = W - pad.left - pad.right;
    const ch = H - pad.top - pad.bottom;

    const xs = points.map((p) => Number(p[xKey]));
    const ys = points.map((p) => Number(p[yKey]));
    if (secondKey) ys.push(...points.map((p) => Number(p[secondKey])));
    if (baselineY !== undefined) ys.push(Number(baselineY));

    const minX = Math.min(...xs);
    const maxX = Math.max(...xs, minX + 1);
    const minY = Math.min(0, ...ys);
    const maxY = Math.max(0.05, ...ys) * 1.05;

    const xScale = (x) => pad.left + ((x - minX) / (maxX - minX)) * cw;
    const yScale = (y) => pad.top + ch - ((y - minY) / (maxY - minY || 1)) * ch;

    let grid = "";
    for (let t = 0; t <= 4; t++) {
      const val = minY + ((maxY - minY) * t) / 4;
      const y = yScale(val);
      grid += `<line x1="${pad.left}" y1="${y}" x2="${W - pad.right}" y2="${y}" stroke="#e2e8f0" stroke-dasharray="3,3" />`;
      grid += `<text x="${pad.left - 6}" y="${y + 4}" text-anchor="end" font-size="10" fill="#64748b">${val >= 10 ? val.toFixed(0) : val.toFixed(2)}</text>`;
    }

    const poly1 = points.map((p) => `${xScale(p[xKey]).toFixed(1)},${yScale(p[yKey]).toFixed(1)}`).join(" ");
    let extra = "";
    if (secondKey) {
      const poly2 = points.map((p) => `${xScale(p[xKey]).toFixed(1)},${yScale(p[secondKey]).toFixed(1)}`).join(" ");
      extra += `<polyline fill="none" stroke="${secondColor}" stroke-width="2" points="${poly2}" />`;
    }
    if (baselineY !== undefined) {
      const by = yScale(baselineY);
      extra += `<line x1="${pad.left}" y1="${by}" x2="${W - pad.right}" y2="${by}" stroke="#64748b" stroke-dasharray="5,4" stroke-width="1.6" />`;
      extra += `<text x="${W - pad.right - 4}" y="${by - 5}" text-anchor="end" font-size="10" fill="#475569">VSM Baseline (${Number(baselineY).toFixed(4)})</text>`;
    }
    if (kMarker !== undefined) {
      const kx = xScale(kMarker);
      extra += `<line x1="${kx}" y1="${pad.top}" x2="${kx}" y2="${pad.top + ch}" stroke="#dc2626" stroke-dasharray="4,4" stroke-width="1.5" />`;
      extra += `<text x="${Math.min(W - pad.right - 36, kx + 5)}" y="${pad.top + 13}" font-size="10" fill="#dc2626" font-weight="700">k=${kMarker}</text>`;
    }

    const showDots = points.length <= 35;
    const dots = showDots
      ? points
          .map((p) => {
            const tip = esc(`${xLabel}: ${p[xKey]}<br/>${yLabel}: ${p[yKey]}${secondKey ? `<br/>${secondLabel}: ${p[secondKey]}` : ""}`);
            return `<circle class="svg-hover" data-tip="${tip}" cx="${xScale(p[xKey])}" cy="${yScale(p[yKey])}" r="4" fill="${color}" stroke="#fff" stroke-width="1" />`;
          })
          .join("")
      : points
          .filter((_, idx) => idx % Math.max(1, Math.floor(points.length / 40)) === 0 || points[idx][xKey] === kMarker)
          .map((p) => {
            const tip = esc(`${xLabel}: ${p[xKey]}<br/>${yLabel}: ${p[yKey]}`);
            return `<circle class="svg-hover" data-tip="${tip}" cx="${xScale(p[xKey])}" cy="${yScale(p[yKey])}" r="3.5" fill="${color}" fill-opacity="0.7" />`;
          })
          .join("");

    const tickCount = 5;
    let xTicks = "";
    for (let i = 0; i <= tickCount; i++) {
      const val = Math.round(minX + ((maxX - minX) * i) / tickCount);
      xTicks += `<text x="${xScale(val)}" y="${H - 14}" text-anchor="middle" font-size="10" fill="#64748b">${val}</text>`;
    }

    host.innerHTML = `
      <svg viewBox="0 0 ${W} ${H}">
        ${grid}
        <line x1="${pad.left}" y1="${pad.top + ch}" x2="${W - pad.right}" y2="${pad.top + ch}" stroke="#cbd5e1" />
        <polyline fill="none" stroke="${color}" stroke-width="2.2" points="${poly1}" />
        ${extra}
        ${dots}
        ${xTicks}
      </svg>
      ${
        secondKey
          ? `<div class="chart-legend">
              <span class="legend-item"><span class="legend-swatch" style="background:${color}"></span>${esc(yLabel)}</span>
              <span class="legend-item"><span class="legend-swatch" style="background:${secondColor}"></span>${esc(secondLabel)}</span>
             </div>`
          : ""
      }
    `;
    bindSvgTooltips(host);
  }

  function bindSvgTooltips(container) {
    container.querySelectorAll(".svg-hover").forEach((el) => {
      el.addEventListener("mousemove", (evt) => showTooltip(evt, el.dataset.tip));
      el.addEventListener("mouseleave", hideTooltip);
    });
  }

  // ------------------------------------------------------------------
  // PDF PREVIEW DRAWER & LIGHTBOX
  // ------------------------------------------------------------------
  async function openDocumentDrawer(docId) {
    $("#drawer-backdrop").classList.remove("hidden");
    $("#pdf-drawer").classList.remove("hidden");
    $("#drawer-title").textContent = docId;
    $("#drawer-subtitle").textContent = "Loading document metadata...";
    $("#drawer-images-grid").innerHTML = `<p class="card-sub">Extracting embedded PDF images...</p>`;
    $("#drawer-narrative-text").textContent = "";
    $("#drawer-meta-grid").innerHTML = "";
    switchDrawerTab("pdf");

    try {
      const detail = await apiJson(`/api/documents/${encodeURIComponent(docId)}`);
      $("#drawer-subtitle").textContent = `${detail.category} • ${detail.date || detail.year || "Unknown year"} • ${detail.word_count.toLocaleString()} words`;

      const iframe = $("#drawer-pdf-iframe");
      const noPdf = $("#drawer-no-pdf");
      const dlLink = $("#drawer-download-link");
      const openTab = $("#drawer-open-tab");

      if (detail.has_pdf && detail.pdf_url) {
        iframe.src = detail.pdf_url;
        iframe.classList.remove("hidden");
        noPdf.classList.add("hidden");
        dlLink.href = `${detail.pdf_url}?download=1`;
        dlLink.classList.remove("hidden");
        openTab.href = detail.pdf_url;
        openTab.classList.remove("hidden");
      } else {
        iframe.src = "about:blank";
        iframe.classList.add("hidden");
        noPdf.classList.remove("hidden");
        dlLink.classList.add("hidden");
        openTab.classList.add("hidden");
        switchDrawerTab("narrative");
      }

      $("#drawer-meta-grid").innerHTML = `
        <div class="meta-item"><div class="meta-item-label">Category</div><div class="meta-item-val">${catBadge(detail.category)}</div></div>
        <div class="meta-item"><div class="meta-item-label">Date / Year</div><div class="meta-item-val">${esc(detail.date || detail.year || "-")}</div></div>
        <div class="meta-item"><div class="meta-item-label">Aircraft Type</div><div class="meta-item-val">${esc(detail.aircraft_type || "-")}</div></div>
        <div class="meta-item"><div class="meta-item-label">Flight Phase</div><div class="meta-item-val">${esc(detail.phase || "-")}</div></div>
        <div class="meta-item"><div class="meta-item-label">PDF File</div><div class="meta-item-val mono">${esc(detail.pdf_filename || "N/A")} (${formatBytes(detail.pdf_size)})</div></div>
        <div class="meta-item"><div class="meta-item-label">Status</div><div class="meta-item-val">${esc(detail.status || "indexed")}</div></div>
      `;
      $("#drawer-narrative-text").textContent = detail.narrative || "(No extracted narrative text available)";

      if (detail.has_pdf) {
        const manifest = await apiJson(`/api/pdfs/${encodeURIComponent(docId)}/images`);
        if (manifest.images && manifest.images.length) {
          $("#drawer-images-grid").innerHTML = manifest.images
            .map(
              (img) => `
              <div class="drawer-img-card">
                <img src="${esc(img.url)}" alt="Page ${img.page}" data-full="${esc(img.url)}" data-cap="${esc(docId)} — Page ${img.page} (${img.width}x${img.height})" />
                <div class="drawer-img-meta">Page ${img.page} &bull; ${img.width}&times;${img.height}px</div>
              </div>
            `
            )
            .join("");
          $("#drawer-images-grid").querySelectorAll("img").forEach((el) => {
            el.addEventListener("click", () => openLightbox(el.dataset.full, el.dataset.cap));
          });
        } else {
          $("#drawer-images-grid").innerHTML = `<div class="empty-state"><p>No embedded raster images found in this PDF (${manifest.page_count} pages).</p></div>`;
        }
      } else {
        $("#drawer-images-grid").innerHTML = `<div class="empty-state"><p>Raw PDF not available.</p></div>`;
      }
    } catch (err) {
      $("#drawer-subtitle").textContent = err.message;
    }
  }

  function closeDrawer() {
    $("#drawer-backdrop").classList.add("hidden");
    $("#pdf-drawer").classList.add("hidden");
    $("#drawer-pdf-iframe").src = "about:blank";
  }

  function switchDrawerTab(tabName) {
    $$(".drawer-tab").forEach((t) => t.classList.toggle("active", t.dataset.dtab === tabName));
    $$(".drawer-panel").forEach((p) => p.classList.toggle("active", p.id === `dtab-${tabName}`));
  }

  $$(".drawer-tab").forEach((t) => t.addEventListener("click", () => switchDrawerTab(t.dataset.dtab)));
  $("#drawer-close-btn").addEventListener("click", closeDrawer);
  $("#drawer-backdrop").addEventListener("click", closeDrawer);

  function openLightbox(src, caption) {
    $("#lightbox-img").src = src;
    $("#lightbox-caption").textContent = caption || "";
    $("#lightbox").classList.remove("hidden");
  }
  $("#lightbox-close").addEventListener("click", () => $("#lightbox").classList.add("hidden"));
  $("#lightbox").addEventListener("click", (e) => {
    if (e.target.id === "lightbox") $("#lightbox").classList.add("hidden");
  });
  document.addEventListener("keydown", (e) => {
    if (e.key === "Escape") {
      $("#lightbox").classList.add("hidden");
      closeDrawer();
    }
  });

  // ------------------------------------------------------------------
  // TAB 2: RAW PDF DATABASE & UPLOAD MANAGER
  // ------------------------------------------------------------------
  const dropzone = $("#upload-dropzone");
  const fileInput = $("#upload-file-input");

  dropzone.addEventListener("click", () => fileInput.click());
  dropzone.addEventListener("dragover", (e) => {
    e.preventDefault();
    dropzone.classList.add("dragover");
  });
  dropzone.addEventListener("dragleave", () => dropzone.classList.remove("dragover"));
  dropzone.addEventListener("drop", (e) => {
    e.preventDefault();
    dropzone.classList.remove("dragover");
    setSelectedFiles(Array.from(e.dataTransfer.files || []));
  });
  fileInput.addEventListener("change", () => setSelectedFiles(Array.from(fileInput.files || [])));

  function setSelectedFiles(files) {
    state.selectedUploadFiles = files.filter((f) => f.name.toLowerCase().endsWith(".pdf") || f.type === "application/pdf");
    const box = $("#upload-selected-files");
    const submitBtn = $("#upload-submit-btn");
    const clearBtn = $("#upload-clear-btn");

    if (!state.selectedUploadFiles.length) {
      box.classList.add("hidden");
      box.innerHTML = "";
      submitBtn.disabled = true;
      clearBtn.classList.add("hidden");
      return;
    }
    box.classList.remove("hidden");
    box.innerHTML = state.selectedUploadFiles
      .map((f) => `<span class="file-chip">${esc(f.name)} (${formatBytes(f.size)})</span>`)
      .join("");
    submitBtn.disabled = false;
    clearBtn.classList.remove("hidden");
  }

  $("#upload-clear-btn").addEventListener("click", () => {
    fileInput.value = "";
    setSelectedFiles([]);
  });

  $("#pdf-upload-form").addEventListener("submit", async (e) => {
    e.preventDefault();
    if (!state.selectedUploadFiles.length) return;
    const btn = $("#upload-submit-btn");
    btn.disabled = true;
    btn.textContent = "Uploading & Extracting...";

    try {
      const formData = new FormData();
      state.selectedUploadFiles.forEach((f) => formData.append("files", f));
      formData.append("year", $("#upload-year").value || "2026");
      formData.append("category", $("#upload-category").value || "AUTO");

      const res = await apiJson("/api/pdfs/upload", { method: "POST", body: formData });
      const report = $("#upload-report");
      report.classList.remove("hidden");
      report.innerHTML = res.items
        .map((item) => {
          if (!item.ok) {
            return `<div class="upload-report-item err"><strong>${esc(item.filename)}</strong>: ${esc(item.message)}</div>`;
          }
          const warnHtml = item.warnings?.length
            ? `<div style="margin-top:4px;color:#b45309">${item.warnings.map(esc).join(" ")}</div>`
            : "";
          return `
            <div class="upload-report-item ${item.warnings?.length ? "warn" : ""}">
              <div style="display:flex;justify-content:space-between;align-items:center;gap:8px;flex-wrap:wrap">
                <span>
                  <strong class="mono">${esc(item.doc_id)}</strong> (${esc(item.filename)}) &bull;
                  ${catBadge(item.category)} &bull; ${item.page_count} pages &bull; ${item.word_count} words
                </span>
                <button class="btn btn-ghost btn-xs preview-uploaded-btn" data-doc-id="${esc(item.doc_id)}" type="button">Preview PDF</button>
              </div>
              ${warnHtml}
            </div>
          `;
        })
        .join("");

      report.querySelectorAll(".preview-uploaded-btn").forEach((b) => {
        b.addEventListener("click", () => openDocumentDrawer(b.dataset.docId));
      });

      fileInput.value = "";
      setSelectedFiles([]);
      state.pdfPage = 1;
      await Promise.all([loadPdfList(), refreshStatus()]);
    } catch (err) {
      showBanner(`Upload failed: ${err.message}`, "error");
    } finally {
      btn.textContent = "Upload PDF(s)";
      btn.disabled = state.selectedUploadFiles.length === 0;
    }
  });

  let pdfFilterTimer = null;
  $("#pdf-filter-q").addEventListener("input", () => {
    clearTimeout(pdfFilterTimer);
    pdfFilterTimer = setTimeout(() => {
      state.pdfPage = 1;
      loadPdfList();
    }, 280);
  });
  ["#pdf-filter-year", "#pdf-filter-category", "#pdf-filter-status"].forEach((sel) => {
    $(sel).addEventListener("change", () => {
      state.pdfPage = 1;
      loadPdfList();
    });
  });
  $("#pdf-refresh-btn").addEventListener("click", () => loadPdfList());
  $("#pdf-prev-btn").addEventListener("click", () => {
    if (state.pdfPage > 1) {
      state.pdfPage--;
      loadPdfList();
    }
  });
  $("#pdf-next-btn").addEventListener("click", () => {
    state.pdfPage++;
    loadPdfList();
  });

  async function loadPdfList() {
    const qs = new URLSearchParams({
      q: $("#pdf-filter-q").value.trim(),
      year: $("#pdf-filter-year").value,
      category: $("#pdf-filter-category").value,
      status: $("#pdf-filter-status").value,
      page: String(state.pdfPage),
      page_size: "20",
    });
    try {
      const data = await apiJson(`/api/pdfs?${qs}`);
      const st = data.stats;
      $("#pdf-stats-grid").innerHTML = `
        <div class="kpi-card">
          <div class="kpi-label">Total Raw PDFs</div>
          <div class="kpi-value">${st.total_pdfs.toLocaleString()}</div>
          <div class="kpi-sub">${st.user_uploads} user uploaded</div>
        </div>
        <div class="kpi-card">
          <div class="kpi-label">Indexed in SVD</div>
          <div class="kpi-value">${(st.by_status.indexed || 0).toLocaleString()}</div>
          <div class="kpi-sub">Active in search space</div>
        </div>
        <div class="kpi-card">
          <div class="kpi-label">Pending / Unindexed</div>
          <div class="kpi-value">${((st.by_status.pending_index || 0) + (st.by_status.not_indexed || 0) + (st.by_status.too_short || 0)).toLocaleString()}</div>
          <div class="kpi-sub">${st.pending_index} awaiting rebuild</div>
        </div>
        <div class="kpi-card">
          <div class="kpi-label">Raw Archive Size</div>
          <div class="kpi-value">${formatBytes(st.total_bytes)}</div>
          <div class="kpi-sub">${st.years.length} year folders</div>
        </div>
      `;

      const tbody = $("#pdf-table tbody");
      if (!data.items.length) {
        tbody.innerHTML = `<tr><td colspan="6" class="empty-state">No PDF files match your filter.</td></tr>`;
      } else {
        const categories = ["ENGINE", "RUNWAY", "WEATHER", "CFIT", "UNLABELED"];
        tbody.innerHTML = data.items
          .map((item) => {
            const catOptions = [...new Set([...categories, item.category || "UNLABELED"])]
              .map((c) => `<option value="${esc(c)}" ${c === item.category ? "selected" : ""}>${esc(c)}</option>`)
              .join("");
            return `
              <tr>
                <td>
                  <div class="mono" style="font-weight:600;font-size:12px">${esc(item.doc_id)}</div>
                  <div class="card-sub">${esc(item.filename)}${item.aircraft_type ? ` &bull; ${esc(item.aircraft_type)}` : ""}</div>
                </td>
                <td class="mono">${esc(item.year)}</td>
                <td>
                  <select class="select pdf-cat-select" data-doc-id="${esc(item.doc_id)}" style="padding:4px 6px;font-size:12px">
                    ${catOptions}
                  </select>
                </td>
                <td class="mono">${item.word_count.toLocaleString()}w<br/><span class="card-sub">${formatBytes(item.file_size)}</span></td>
                <td><span class="status-tag status-${esc(item.status)}">${esc(item.status.replace("_", " "))}</span></td>
                <td>
                  <div class="btn-group">
                    <button class="btn btn-secondary btn-xs pdf-preview-btn" data-doc-id="${esc(item.doc_id)}" type="button">Preview</button>
                    <a class="btn btn-ghost btn-xs" href="/api/pdfs/${encodeURIComponent(item.doc_id)}/file?download=1" download>Download</a>
                    <button class="btn btn-danger-ghost btn-xs pdf-delete-btn" data-doc-id="${esc(item.doc_id)}" type="button">Delete</button>
                  </div>
                </td>
              </tr>
            `;
          })
          .join("");

        tbody.querySelectorAll(".pdf-preview-btn").forEach((b) => {
          b.addEventListener("click", () => openDocumentDrawer(b.dataset.docId));
        });
        tbody.querySelectorAll(".pdf-cat-select").forEach((sel) => {
          sel.addEventListener("change", async () => {
            try {
              await apiJson(`/api/pdfs/${encodeURIComponent(sel.dataset.docId)}`, {
                method: "PATCH",
                headers: { "Content-Type": "application/json" },
                body: JSON.stringify({ category: sel.value }),
              });
              showBanner(`Updated category for ${sel.dataset.docId} to ${sel.value}.`, "success");
            } catch (err) {
              showBanner(err.message, "error");
            }
          });
        });
        tbody.querySelectorAll(".pdf-delete-btn").forEach((b) => {
          b.addEventListener("click", async () => {
            const docId = b.dataset.docId;
            if (!confirm(`Delete raw PDF "${docId}" from disk and database?`)) return;
            try {
              await apiJson(`/api/pdfs/${encodeURIComponent(docId)}`, { method: "DELETE" });
              showBanner(`Deleted ${docId}. Rebuild the SVD index to remove it from search.`, "warn");
              await Promise.all([loadPdfList(), refreshStatus()]);
            } catch (err) {
              showBanner(err.message, "error");
            }
          });
        });
      }

      $("#pdf-page-info").textContent = `Page ${data.page} of ${data.pages} (${data.total.toLocaleString()} PDFs)`;
      $("#pdf-prev-btn").disabled = data.page <= 1;
      $("#pdf-next-btn").disabled = data.page >= data.pages;
    } catch (err) {
      showBanner(`Failed to load PDF list: ${err.message}`, "error");
    }
  }

  // ------------------------------------------------------------------
  // TAB 3: SVD DIAGNOSTICS
  // ------------------------------------------------------------------
  async function loadSvdDiagnostics(k) {
    try {
      const d = await apiJson(`/api/diagnostics/svd?k=${k}`);
      $("#svd-k-val").textContent = d.k;
      $("#svd-k-num").value = d.k;
      $("#svd-k-range").value = Math.min(parseInt($("#svd-k-range").max, 10), d.k);

      const dims = d.dimensions;
      const m = d.metrics;
      $("#svd-kpis").innerHTML = `
        <div class="kpi-card">
          <div class="kpi-label">Term-Doc Matrix A</div>
          <div class="kpi-value">${dims.A[0].toLocaleString()} &times; ${dims.A[1].toLocaleString()}</div>
          <div class="kpi-sub">Numerical rank r = ${dims.rank_r}</div>
        </div>
        <div class="kpi-card">
          <div class="kpi-label">Truncated Factors</div>
          <div class="kpi-value">k = ${d.k}</div>
          <div class="kpi-sub">U<sub>k</sub>(${dims.U_k[0]}&times;${d.k}) &bull; V<sub>k</sub><sup>T</sup>(${d.k}&times;${dims.V_k_T[1]})</div>
        </div>
        <div class="kpi-card">
          <div class="kpi-label">Retained Energy</div>
          <div class="kpi-value">${m.energy_percent.toFixed(2)}%</div>
          <div class="kpi-sub">&sigma;<sub>1</sub>=${m.sigma_1} &bull; &sigma;<sub>k</sub>=${m.sigma_k}</div>
        </div>
        <div class="kpi-card">
          <div class="kpi-label">Frobenius Error ||A - A<sub>k</sub>||<sub>F</sub></div>
          <div class="kpi-value">${m.frobenius_error.toFixed(4)}</div>
          <div class="kpi-sub">Compression: ${m.compression_ratio}&times;</div>
        </div>
        <div class="kpi-card">
          <div class="kpi-label">Orthogonality Verification</div>
          <div class="kpi-value" style="font-size:14px">U: ${m.orthogonality_U}<br/>V: ${m.orthogonality_V}</div>
          <div class="kpi-sub">||U<sup>T</sup>U - I||<sub>F</sub>, ||V<sup>T</sup>V - I||<sub>F</sub></div>
        </div>
      `;

      renderSimpleLineChart("#chart-svd-scree", d.curve, {
        xKey: "i",
        yKey: "sigma",
        color: "#1d4ed8",
        kMarker: d.k,
        xLabel: "Index i",
        yLabel: "Singular value",
      });
      renderSimpleLineChart("#chart-svd-energy", d.curve, {
        xKey: "i",
        yKey: "cumulative_energy",
        color: "#0f766e",
        kMarker: d.k,
        xLabel: "Dimension k",
        yLabel: "Cumulative Energy (%)",
      });

      const tbody = $("#svd-concepts-table tbody");
      tbody.innerHTML = d.top_concepts
        .map(
          (c) => `
          <tr>
            <td class="mono"><strong>Axis ${c.concept}</strong></td>
            <td class="mono">${c.singular_value.toFixed(2)}</td>
            <td class="mono">${c.energy_share_pct.toFixed(2)}%</td>
            <td>${c.positive_terms.map((t) => `<span class="token-pill">${esc(t.term)} <span class="token-idf">+${t.weight.toFixed(3)}</span></span>`).join(" ")}</td>
            <td>${c.negative_terms.map((t) => `<span class="token-pill" style="background:#f1f5f9;color:#475569;border-color:#cbd5e1">${esc(t.term)} <span class="token-idf">${t.weight.toFixed(3)}</span></span>`).join(" ") || '<span class="card-sub">—</span>'}</td>
          </tr>
        `
        )
        .join("");
    } catch (err) {
      showBanner(`SVD diagnostics failed: ${err.message}`, "error");
    }
  }

  $("#dl-scree-png").addEventListener("click", () => {
    const k = parseInt($("#svd-k-num").value, 10) || 150;
    window.open(`/api/charts/scree.png?k=${k}`, "_blank");
  });
  $("#dl-energy-png").addEventListener("click", () => {
    const k = parseInt($("#svd-k-num").value, 10) || 150;
    window.open(`/api/charts/energy.png?k=${k}`, "_blank");
  });

  // ------------------------------------------------------------------
  // TAB 4: EVALUATION LAB
  // ------------------------------------------------------------------
  $("#eval-form").addEventListener("submit", async (e) => {
    e.preventDefault();
    const btn = $("#eval-run-btn");
    btn.disabled = true;
    btn.textContent = "Running Evaluation...";
    $("#eval-status-text").textContent = "Computing P@N, MAP, and MRR across k-sweep...";

    try {
      const ks = $("#eval-ks")
        .value.split(",")
        .map((s) => parseInt(s.trim(), 10))
        .filter((n) => !Number.isNaN(n) && n >= 1);
      const topN = parseInt($("#eval-top-n").value, 10) || 5;
      const category = $("#eval-category").value;
      const limitVal = parseInt($("#eval-limit").value, 10) || 0;

      const customRaw = $("#eval-custom-queries").value.trim();
      let customQueries = null;
      if (customRaw) {
        if (customRaw.startsWith("[")) {
          customQueries = JSON.parse(customRaw);
        } else {
          customQueries = customRaw
            .split("\n")
            .map((line) => line.trim())
            .filter(Boolean)
            .map((line) => {
              const [q, cat] = line.split("|").map((s) => s.trim());
              return { query: q, target_category: (cat || "ENGINE").toUpperCase() };
            });
        }
      }

      const data = await apiJson("/api/eval/run", {
        method: "POST",
        headers: { "Content-Type": "application/json" },
        body: JSON.stringify({
          ks: ks.length ? ks : null,
          top_n: topN,
          category,
          limit: limitVal > 0 ? limitVal : null,
          custom_queries: customQueries,
        }),
      });

      state.lastEval = data;
      $("#eval-status-text").textContent = `Evaluated ${data.n_queries} queries across ${data.ks.length} k-values in ${data.elapsed_ms} ms.`;
      renderEvalResults(data);
    } catch (err) {
      $("#eval-status-text").textContent = "";
      showBanner(`Evaluation failed: ${err.message}`, "error");
    } finally {
      btn.disabled = false;
      btn.textContent = "Run Evaluation";
    }
  });

  function renderEvalResults(data) {
    $("#eval-results-wrap").classList.remove("hidden");
    const vsm = data.vsm_baseline;
    const best = data.best_lsi || {};
    const pKey = `P@${data.top_n}`;
    const mapDelta = best.MAP !== undefined ? best.MAP - vsm.map : 0;

    $("#eval-kpis").innerHTML = `
      <div class="kpi-card">
        <div class="kpi-label">Best SVD-LSI MAP</div>
        <div class="kpi-value">${best.MAP !== undefined ? Number(best.MAP).toFixed(4) : "-"}</div>
        <div class="kpi-sub">At optimal k = ${best.k ?? "-"} (${mapDelta >= 0 ? "+" : ""}${mapDelta.toFixed(4)} vs VSM)</div>
      </div>
      <div class="kpi-card">
        <div class="kpi-label">VSM Baseline MAP</div>
        <div class="kpi-value">${vsm.map.toFixed(4)}</div>
        <div class="kpi-sub">${pKey}: ${vsm.precision.toFixed(4)} &bull; MRR: ${vsm.mrr.toFixed(4)}</div>
      </div>
      <div class="kpi-card">
        <div class="kpi-label">Best LSI ${pKey} / MRR</div>
        <div class="kpi-value">${best[pKey] !== undefined ? Number(best[pKey]).toFixed(4) : "-"}</div>
        <div class="kpi-sub">MRR: ${best.MRR !== undefined ? Number(best.MRR).toFixed(4) : "-"}</div>
      </div>
      <div class="kpi-card">
        <div class="kpi-label">Benchmark Size</div>
        <div class="kpi-value">${data.n_queries}</div>
        <div class="kpi-sub">Evaluated in ${data.elapsed_ms} ms</div>
      </div>
    `;

    renderSimpleLineChart("#chart-eval-map", data.sensitivity, {
      xKey: "k",
      yKey: "MAP",
      color: "#1d4ed8",
      secondKey: "MRR",
      secondColor: "#0f766e",
      secondLabel: "LSI MRR",
      baselineY: vsm.map,
      xLabel: "Dimension k",
      yLabel: "LSI MAP",
    });

    // Summary table
    const sumCols = Object.keys(data.summary[0] || {});
    $("#eval-summary-table thead").innerHTML = `<tr>${sumCols.map((c) => `<th>${esc(c)}</th>`).join("")}</tr>`;
    $("#eval-summary-table tbody").innerHTML = data.summary
      .map(
        (row) =>
          `<tr>${sumCols
            .map((c) => `<td class="mono">${typeof row[c] === "number" ? row[c].toFixed(4) : esc(row[c])}</td>`)
            .join("")}</tr>`
      )
      .join("");

    renderPerQueryTable(data.per_query);
  }

  function renderPerQueryTable(rows) {
    const qFilter = $("#eval-per-query-filter").value.trim().toLowerCase();
    const filtered = qFilter
      ? rows.filter((r) => `${r.query} ${r.target} ${r.method} ${r.k}`.toLowerCase().includes(qFilter))
      : rows;
    const cols = Object.keys(rows[0] || {});
    $("#eval-per-query-table thead").innerHTML = `<tr>${cols.map((c) => `<th>${esc(c)}</th>`).join("")}</tr>`;
    $("#eval-per-query-table tbody").innerHTML = filtered
      .slice(0, 300)
      .map(
        (row) =>
          `<tr>${cols
            .map((c) => `<td class="${typeof row[c] === "number" ? "mono" : ""}">${typeof row[c] === "number" ? row[c].toFixed(4) : esc(row[c])}</td>`)
            .join("")}</tr>`
      )
      .join("");
  }

  $("#eval-per-query-filter").addEventListener("input", () => {
    if (state.lastEval) renderPerQueryTable(state.lastEval.per_query);
  });

  $$(".eval-export-btn").forEach((btn) => {
    btn.addEventListener("click", async () => {
      if (!state.lastEval) return;
      const which = btn.dataset.table;
      const fmt = btn.dataset.fmt;
      const rows = which === "sensitivity" ? state.lastEval.sensitivity : state.lastEval.summary;
      const resp = await fetch("/api/eval/export", {
        method: "POST",
        headers: { "Content-Type": "application/json" },
        body: JSON.stringify({
          rows,
          table_name: which === "sensitivity" ? "sensitivitas_k" : "metrik_ringkasan",
          caption: which === "sensitivity" ? "Sensitivitas SVD-LSI terhadap dimensi k" : "Ringkasan metrik evaluasi VSM vs SVD-LSI",
          fmt,
        }),
      });
      if (!resp.ok) return;
      const blob = await resp.blob();
      const a = document.createElement("a");
      a.href = URL.createObjectURL(blob);
      a.download = `${which === "sensitivity" ? "sensitivitas_k" : "metrik_ringkasan"}.${fmt}`;
      a.click();
      URL.revokeObjectURL(a.href);
    });
  });

  // Boot
  refreshStatus();
})();
