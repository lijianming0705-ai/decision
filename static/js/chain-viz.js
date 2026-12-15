import { t } from "./i18n.js";

function escapeHtml(str) {
  return String(str == null ? "" : str)
    .replace(/&/g, "&amp;")
    .replace(/</g, "&lt;")
    .replace(/>/g, "&gt;")
    .replace(/"/g, "&quot;");
}

function formatWeight(w) {
  const num = Number(w);
  if (!Number.isFinite(num)) return String(w ?? "");
  if (num > 0 && num <= 1) return `${Math.round(num * 100)}%`;
  return t("steps.weightPrefix", { weight: num });
}

export class DecisionChainViz {
  constructor(rootEl) {
    this.rootEl = rootEl;
    this.canvasEl = rootEl.querySelector(".chain-canvas");
    this.tiersEl = rootEl.querySelector(".chain-tiers");
    this.svgEl = rootEl.querySelector(".chain-edges");
    this.labelsEl = rootEl.querySelector(".chain-edge-labels");
    this.inspectorEl = rootEl.querySelector(".chain-inspector");

    this.chain = { nodes: [], edges: [] };
    this.decisionMeta = null;
    this.selectedNodeId = null;
    this.rafId = null;

    this._setupObservers();
  }

  _setupObservers() {
    if (typeof ResizeObserver !== "undefined" && this.canvasEl) {
      this.resizeObserver = new ResizeObserver(() => {
        this.scheduleEdgeRedraw();
      });
      this.resizeObserver.observe(this.canvasEl);
      if (this.tiersEl) this.resizeObserver.observe(this.tiersEl);
    }

    if (typeof window !== "undefined") {
      window.addEventListener("resize", () => this.scheduleEdgeRedraw(), { passive: true });
    }
  }

  reset() {
    this.chain = { nodes: [], edges: [] };
    this.decisionMeta = null;
    this.selectedNodeId = null;
    this.render();
  }

  setChain(chainData, decisionMeta = null) {
    if (!chainData || !Array.isArray(chainData.nodes)) {
      this.chain = { nodes: [], edges: [] };
    } else {
      this.chain = {
        nodes: chainData.nodes.map((n) => ({ ...n })),
        edges: Array.isArray(chainData.edges) ? chainData.edges.map((e) => ({ ...e })) : [],
      };
    }
    this.decisionMeta = decisionMeta;

    // Auto-select the winning branch or outcome if nothing is selected or old selection missing
    const exists = this.chain.nodes.some((n) => n.id === this.selectedNodeId);
    if (!exists && this.chain.nodes.length) {
      const winnerBranch = this.chain.nodes.find((n) => n.kind === "branch" && n.selected);
      const outcomeNode = this.chain.nodes.find((n) => n.kind === "outcome");
      const firstNode = this.chain.nodes[0];
      this.selectedNodeId = (winnerBranch || outcomeNode || firstNode).id;
    }

    this.render();
  }

  updateLiveStage(stageKey, status, payload = {}) {
    const nodes = [...this.chain.nodes];
    const edges = [...this.chain.edges];

    const upsertNode = (nodeObj) => {
      const idx = nodes.findIndex((n) => n.id === nodeObj.id);
      if (idx >= 0) {
        nodes[idx] = { ...nodes[idx], ...nodeObj };
      } else {
        nodes.push(nodeObj);
      }
    };

    const upsertEdge = (edgeObj) => {
      const idx = edges.findIndex((e) => e.from === edgeObj.from && e.to === edgeObj.to);
      if (idx >= 0) {
        edges[idx] = { ...edges[idx], ...edgeObj };
      } else {
        edges.push(edgeObj);
      }
    };

    if (stageKey === "understand") {
      upsertNode({
        id: "understand",
        tier: 1,
        kind: "understand",
        title: payload.title || t("chain.nodeUnderstand"),
        status: status === "done" ? "completed" : "active",
        summary: payload.summary || "",
        details: {
          category: (payload.data && payload.data.category) || "",
          criteria: (payload.data && payload.data.criteria) || [],
          reasoning: payload.summary || "",
        },
      });
      if (!this.selectedNodeId) this.selectedNodeId = "understand";
    } else if (stageKey === "matrix") {
      const ranking = payload.data && Array.isArray(payload.data.ranking) ? payload.data.ranking : [];
      if (ranking.length) {
        // Remove stale placeholder branch nodes if real ranking arrived
        for (let i = nodes.length - 1; i >= 0; i--) {
          if (nodes[i].kind === "branch") nodes.splice(i, 1);
        }
        const topScore = Number(ranking[0].total_score || 0);
        ranking.forEach((r, idx) => {
          const id = `branch_${idx}`;
          const score = Number(r.total_score || 0);
          upsertNode({
            id,
            tier: 2,
            kind: "branch",
            title: r.name,
            rank: idx + 1,
            score,
            selected: idx === 0,
            status: "completed",
            summary: payload.summary || "",
            details: {
              breakdown: r.breakdown || {},
              pros: [],
              cons: [],
              fit_scenario: "",
              delta_from_winner: Number((score - topScore).toFixed(1)),
            },
          });
          upsertEdge({
            from: "understand",
            to: id,
            selected: idx === 0,
            label: `${score.toFixed(1)}`,
          });
        });
        this.selectedNodeId = "branch_0";
      }
    } else if (stageKey === "risk_roi") {
      const d = payload.data || {};
      upsertNode({
        id: "risk_roi",
        tier: 3,
        kind: "risk_roi",
        title: payload.title || t("chain.nodeRiskRoi"),
        status: status === "done" ? "completed" : "active",
        summary: payload.summary || d.posture || "",
        details: {
          roi_index: d.roi_index,
          recommended_confidence: d.recommended_confidence,
          posture: d.posture || "",
          metrics: d.metrics || {},
          risks: d.risks || [],
        },
      });
      const selectedBranch = nodes.find((n) => n.kind === "branch" && n.selected) || nodes.find((n) => n.kind === "branch");
      if (selectedBranch) {
        upsertEdge({
          from: selectedBranch.id,
          to: "risk_roi",
          selected: true,
          label: t("chain.edgeSelected"),
        });
      }
      if (status === "done") this.selectedNodeId = "risk_roi";
    } else if (stageKey === "synthesize") {
      const d = payload.data || {};
      upsertNode({
        id: "outcome",
        tier: 4,
        kind: "outcome",
        title: d.recommended_option || payload.title || t("chain.nodeOutcome"),
        status: status === "done" ? "completed" : "active",
        summary: payload.summary || "",
        details: {
          recommended_option: d.recommended_option || "",
          confidence: d.confidence,
          verdict: payload.summary || "",
          action_plan: [],
          record_id: d.record_id || "",
        },
      });
      if (nodes.some((n) => n.id === "risk_roi")) {
        upsertEdge({
          from: "risk_roi",
          to: "outcome",
          selected: true,
          label: d.confidence != null ? `${d.confidence}%` : "",
        });
      }
    }

    this.chain = { nodes, edges };
    this.render();
  }

  selectNode(nodeId) {
    if (!nodeId || this.selectedNodeId === nodeId) return;
    this.selectedNodeId = nodeId;
    const nodeEls = this.tiersEl ? this.tiersEl.querySelectorAll(".chain-node") : [];
    for (const el of nodeEls) {
      const isSel = el.getAttribute("data-node-id") === nodeId;
      el.classList.toggle("selected", isSel);
      el.setAttribute("aria-selected", String(isSel));
    }
    this.renderInspector();
  }

  refreshLabels() {
    this.render();
  }

  render() {
    if (!this.tiersEl) return;

    const nodes = this.chain.nodes || [];
    if (!nodes.length) {
      this.tiersEl.innerHTML = "";
      if (this.svgEl) this.svgEl.innerHTML = "";
      if (this.labelsEl) this.labelsEl.innerHTML = "";
      this.renderInspector();
      return;
    }

    const tier1 = nodes.filter((n) => Number(n.tier) === 1 || n.kind === "understand");
    const tier2 = nodes.filter((n) => Number(n.tier) === 2 || n.kind === "branch");
    const tier3 = nodes.filter((n) => Number(n.tier) === 3 || n.kind === "risk_roi");
    const tier4 = nodes.filter((n) => Number(n.tier) === 4 || n.kind === "outcome");

    const tiersHtml = [];
    if (tier1.length) {
      tiersHtml.push(`
        <div class="chain-tier" data-tier="1">
          <div class="chain-tier-label">${escapeHtml(t("chain.tier1"))}</div>
          <div class="chain-single-row">
            ${tier1.map((n) => this._renderNodeCard(n)).join("")}
          </div>
        </div>
      `);
    }
    if (tier2.length) {
      tiersHtml.push(`
        <div class="chain-tier" data-tier="2">
          <div class="chain-tier-label">${escapeHtml(t("chain.tier2"))}</div>
          <div class="chain-branches-grid">
            ${tier2.map((n) => this._renderNodeCard(n)).join("")}
          </div>
        </div>
      `);
    }
    if (tier3.length) {
      tiersHtml.push(`
        <div class="chain-tier" data-tier="3">
          <div class="chain-tier-label">${escapeHtml(t("chain.tier3"))}</div>
          <div class="chain-single-row">
            ${tier3.map((n) => this._renderNodeCard(n)).join("")}
          </div>
        </div>
      `);
    }
    if (tier4.length) {
      tiersHtml.push(`
        <div class="chain-tier" data-tier="4">
          <div class="chain-tier-label">${escapeHtml(t("chain.tier4"))}</div>
          <div class="chain-single-row">
            ${tier4.map((n) => this._renderNodeCard(n)).join("")}
          </div>
        </div>
      `);
    }

    this.tiersEl.innerHTML = tiersHtml.join("");

    // Attach click and keyboard handlers
    const nodeBtns = this.tiersEl.querySelectorAll(".chain-node");
    for (const btn of nodeBtns) {
      btn.addEventListener("click", () => {
        const nid = btn.getAttribute("data-node-id");
        this.selectNode(nid);
      });
      btn.addEventListener("keydown", (e) => {
        if (e.key === "Enter" || e.key === " ") {
          e.preventDefault();
          const nid = btn.getAttribute("data-node-id");
          this.selectNode(nid);
        }
      });
    }

    this.renderInspector();
    this.scheduleEdgeRedraw();
  }

  _renderNodeCard(node) {
    const isSelected = node.id === this.selectedNodeId;
    const isBranch = node.kind === "branch";
    const isWinner = isBranch && Boolean(node.selected);
    const isActive = node.status === "active";

    const classes = [
      "chain-node",
      `kind-${node.kind || "generic"}`,
      isWinner ? "is-winner" : "",
      isBranch && !isWinner ? "is-alternative" : "",
      isSelected ? "selected" : "",
      isActive ? "is-running" : "",
    ]
      .filter(Boolean)
      .join(" ");

    let metaHtml = "";
    let extraHtml = "";

    if (node.kind === "understand") {
      const cat = node.details && node.details.category;
      const critCount = node.details && Array.isArray(node.details.criteria) ? node.details.criteria.length : 0;
      metaHtml = cat ? `<span class="chain-pill">${escapeHtml(cat)}</span>` : "";
      if (critCount) {
        extraHtml = `<div class="chain-node-foot">${escapeHtml(t("chain.detailCriteria"))}: ${critCount}</div>`;
      }
    } else if (isBranch) {
      const rank = node.rank != null ? t("chain.rankPrefix", { rank: node.rank }) : "";
      const score = node.score != null ? Number(node.score).toFixed(1) : "—";
      const badgeText = isWinner ? t("chain.selectedBadge") : t("chain.alternativeBadge");
      metaHtml = `
        <span class="chain-pill ${isWinner ? "accent" : ""}">${escapeHtml(badgeText)}</span>
        ${rank ? `<span class="chain-rank">${escapeHtml(rank)}</span>` : ""}
      `;
      const pct = Math.min(100, Math.max(8, Number(node.score) || 0));
      extraHtml = `
        <div class="chain-score-row">
          <span class="chain-score-label">${escapeHtml(t("chain.scoreLabel"))}</span>
          <span class="chain-score-val">${escapeHtml(score)}</span>
        </div>
        <div class="chain-score-bar"><div class="chain-score-fill" style="width:${pct}%"></div></div>
      `;
    } else if (node.kind === "risk_roi") {
      const roi = node.details && node.details.roi_index != null ? node.details.roi_index : "—";
      const posture = (node.details && node.details.posture) || "";
      metaHtml = `<span class="chain-pill">${escapeHtml(t("chain.detailRoiIndex"))}: ${escapeHtml(roi)}</span>`;
      if (posture) {
        extraHtml = `<div class="chain-node-foot">${escapeHtml(posture)}</div>`;
      }
    } else if (node.kind === "outcome") {
      const conf = node.details && node.details.confidence != null ? `${node.details.confidence}%` : "";
      metaHtml = conf ? `<span class="chain-pill accent">${escapeHtml(conf)}</span>` : "";
    }

    return `
      <button
        type="button"
        class="${classes}"
        data-node-id="${escapeHtml(node.id)}"
        aria-selected="${isSelected ? "true" : "false"}"
      >
        <div class="chain-node-top">${metaHtml}</div>
        <div class="chain-node-title">${escapeHtml(node.title || node.id)}</div>
        ${node.summary ? `<div class="chain-node-summary">${escapeHtml(node.summary)}</div>` : ""}
        ${extraHtml}
      </button>
    `;
  }

  renderInspector() {
    if (!this.inspectorEl) return;
    const nodes = this.chain.nodes || [];
    if (!nodes.length) {
      this.inspectorEl.innerHTML = `
        <div class="inspector-header">
          <h3 class="inspector-title">${escapeHtml(t("chain.inspectorTitle"))}</h3>
        </div>
        <p class="inspector-empty">${escapeHtml(t("chain.inspectorEmpty"))}</p>
      `;
      return;
    }

    const node = nodes.find((n) => n.id === this.selectedNodeId);
    if (!node) {
      this.inspectorEl.innerHTML = `
        <div class="inspector-header">
          <h3 class="inspector-title">${escapeHtml(t("chain.inspectorTitle"))}</h3>
        </div>
        <p class="inspector-empty">${escapeHtml(t("chain.inspectorPrompt"))}</p>
      `;
      return;
    }

    const d = node.details || {};
    let bodyHtml = "";

    if (node.kind === "understand") {
      const criteria = Array.isArray(d.criteria) ? d.criteria : [];
      bodyHtml = `
        ${d.category ? `<div class="inspector-kv"><span class="kv-label">${escapeHtml(t("chain.detailCategory"))}</span><span class="kv-val">${escapeHtml(d.category)}</span></div>` : ""}
        ${d.reasoning ? `<div class="inspector-block"><div class="inspector-subhead">${escapeHtml(t("chain.detailReasoning"))}</div><p class="inspector-text">${escapeHtml(d.reasoning)}</p></div>` : ""}
        ${criteria.length ? `
          <div class="inspector-block">
            <div class="inspector-subhead">${escapeHtml(t("chain.detailCriteria"))}</div>
            <div class="criteria-tags">
              ${criteria.map((c) => `<span class="criteria-tag"><span>${escapeHtml(c.name)}</span><span class="criteria-weight">${escapeHtml(formatWeight(c.weight))}</span></span>`).join("")}
            </div>
          </div>
        ` : ""}
      `;
    } else if (node.kind === "branch") {
      const breakdown = d.breakdown && typeof d.breakdown === "object" ? Object.entries(d.breakdown) : [];
      const pros = Array.isArray(d.pros) ? d.pros : [];
      const cons = Array.isArray(d.cons) ? d.cons : [];
      const deltaText =
        node.selected
          ? t("chain.deltaWinner")
          : d.delta_from_winner != null
            ? `${Number(d.delta_from_winner).toFixed(1)}`
            : "—";

      bodyHtml = `
        <div class="inspector-metrics-row">
          <div class="inspector-metric">
            <span class="kv-label">${escapeHtml(t("chain.scoreLabel"))}</span>
            <span class="kv-val">${escapeHtml(node.score != null ? Number(node.score).toFixed(1) : "—")}</span>
          </div>
          <div class="inspector-metric">
            <span class="kv-label">${escapeHtml(t("chain.detailDelta"))}</span>
            <span class="kv-val">${escapeHtml(deltaText)}</span>
          </div>
        </div>
        ${breakdown.length ? `
          <div class="inspector-block">
            <div class="inspector-subhead">${escapeHtml(t("chain.detailBreakdown"))}</div>
            <div class="breakdown-list">
              ${breakdown.map(([k, v]) => `
                <div class="breakdown-row">
                  <div class="breakdown-head"><span>${escapeHtml(k)}</span><span>${escapeHtml(v)} / 10</span></div>
                  <div class="mini-bar-bg"><div class="mini-bar-fill" style="width:${Math.min(100, Math.max(5, Number(v) * 10))}%"></div></div>
                </div>
              `).join("")}
            </div>
          </div>
        ` : ""}
        ${pros.length ? `
          <div class="inspector-block">
            <div class="inspector-subhead">${escapeHtml(t("chain.detailPros"))}</div>
            <ul class="inspector-list">${pros.map((p) => `<li>${escapeHtml(p)}</li>`).join("")}</ul>
          </div>
        ` : ""}
        ${cons.length ? `
          <div class="inspector-block">
            <div class="inspector-subhead">${escapeHtml(t("chain.detailCons"))}</div>
            <ul class="inspector-list">${cons.map((c) => `<li>${escapeHtml(c)}</li>`).join("")}</ul>
          </div>
        ` : ""}
        ${d.fit_scenario ? `
          <div class="inspector-block">
            <div class="inspector-subhead">${escapeHtml(t("chain.detailFit"))}</div>
            <p class="inspector-text">${escapeHtml(d.fit_scenario)}</p>
          </div>
        ` : ""}
      `;
    } else if (node.kind === "risk_roi") {
      const m = d.metrics || {};
      const risks = Array.isArray(d.risks) ? d.risks : [];
      bodyHtml = `
        <div class="inspector-metrics-row">
          <div class="inspector-metric">
            <span class="kv-label">${escapeHtml(t("chain.detailRoiIndex"))}</span>
            <span class="kv-val">${escapeHtml(d.roi_index ?? "—")}</span>
          </div>
          <div class="inspector-metric">
            <span class="kv-label">${escapeHtml(t("chain.detailConfidence"))}</span>
            <span class="kv-val">${escapeHtml(d.recommended_confidence != null ? `${d.recommended_confidence}%` : "—")}</span>
          </div>
        </div>
        ${d.posture ? `<div class="inspector-block"><div class="inspector-subhead">${escapeHtml(t("chain.detailPosture"))}</div><p class="inspector-text">${escapeHtml(d.posture)}</p></div>` : ""}
        ${Object.keys(m).length ? `
          <div class="inspector-block">
            <div class="inspector-subhead">${escapeHtml(t("chain.detailMetrics"))}</div>
            <div class="roi-grid roi-grid-compact">
              <div class="roi-cell"><span class="roi-cell-label">${escapeHtml(t("steps.expectedUpside"))}</span><span class="roi-cell-val">${escapeHtml(m.expected_upside ?? "—")}/10</span></div>
              <div class="roi-cell"><span class="roi-cell-label">${escapeHtml(t("steps.resourceCost"))}</span><span class="roi-cell-val">${escapeHtml(m.resource_cost ?? "—")}/10</span></div>
              <div class="roi-cell"><span class="roi-cell-label">${escapeHtml(t("steps.riskLevel"))}</span><span class="roi-cell-val">${escapeHtml(m.risk_level ?? "—")}/10</span></div>
              <div class="roi-cell"><span class="roi-cell-label">${escapeHtml(t("steps.reversibility"))}</span><span class="roi-cell-val">${escapeHtml(m.reversibility ?? "—")}/10</span></div>
            </div>
          </div>
        ` : ""}
        ${risks.length ? `
          <div class="inspector-block">
            <div class="inspector-subhead">${escapeHtml(t("chain.detailRisks"))}</div>
            <div class="inspector-risks">
              ${risks.map((r) => `
                <div class="inspector-risk-card">
                  <div class="inspector-risk-title">${escapeHtml(r.risk || "")}</div>
                  ${r.mitigation ? `<div class="inspector-risk-mit">${escapeHtml(t("chain.detailMitigation"))}: ${escapeHtml(r.mitigation)}</div>` : ""}
                </div>
              `).join("")}
            </div>
          </div>
        ` : ""}
      `;
    } else if (node.kind === "outcome") {
      const actions = Array.isArray(d.action_plan) ? d.action_plan : [];
      bodyHtml = `
        <div class="inspector-metrics-row">
          <div class="inspector-metric">
            <span class="kv-label">${escapeHtml(t("chain.detailRecommendation"))}</span>
            <span class="kv-val">${escapeHtml(d.recommended_option || node.title || "—")}</span>
          </div>
          <div class="inspector-metric">
            <span class="kv-label">${escapeHtml(t("chain.detailConfidence"))}</span>
            <span class="kv-val">${escapeHtml(d.confidence != null ? `${d.confidence}%` : "—")}</span>
          </div>
        </div>
        ${d.verdict ? `<div class="inspector-block"><div class="inspector-subhead">${escapeHtml(t("chain.detailVerdict"))}</div><p class="inspector-text">${escapeHtml(d.verdict)}</p></div>` : ""}
        ${actions.length ? `
          <div class="inspector-block">
            <div class="inspector-subhead">${escapeHtml(t("chain.detailActionPlan"))}</div>
            <ol class="inspector-list">
              ${actions.map((a) => `<li><strong>${escapeHtml(a.step || "")}</strong>${a.timeframe ? ` (${escapeHtml(a.timeframe)})` : ""}${a.deliverable ? ` — ${escapeHtml(a.deliverable)}` : ""}</li>`).join("")}
            </ol>
          </div>
        ` : ""}
        ${d.record_id ? `<div class="inspector-kv"><span class="kv-label">${escapeHtml(t("chain.detailRecordId"))}</span><span class="kv-val">${escapeHtml(d.record_id)}</span></div>` : ""}
      `;
    }

    const badge =
      node.kind === "branch"
        ? node.selected
          ? t("chain.selectedBadge")
          : t("chain.alternativeBadge")
        : t(`chain.tier${node.tier || 1}`);

    this.inspectorEl.innerHTML = `
      <div class="inspector-header">
        <div>
          <div class="inspector-kicker">${escapeHtml(badge)}</div>
          <h3 class="inspector-title">${escapeHtml(node.title || node.id)}</h3>
        </div>
      </div>
      ${bodyHtml}
    `;
  }

  scheduleEdgeRedraw() {
    if (this.rafId !== null && typeof cancelAnimationFrame !== "undefined") {
      cancelAnimationFrame(this.rafId);
    }
    const cb = () => {
      this.rafId = null;
      this.drawEdges();
    };
    if (typeof requestAnimationFrame !== "undefined") {
      this.rafId = requestAnimationFrame(cb);
    } else {
      cb();
    }
  }

  drawEdges() {
    if (!this.canvasEl || !this.svgEl || !this.labelsEl) return;

    const canvasRect = this.canvasEl.getBoundingClientRect();
    const width = Math.max(1, Math.round(canvasRect.width));
    const height = Math.max(1, Math.round(canvasRect.height));

    this.svgEl.setAttribute("viewBox", `0 0 ${width} ${height}`);
    this.svgEl.setAttribute("width", String(width));
    this.svgEl.setAttribute("height", String(height));

    const edges = this.chain.edges || [];
    if (!edges.length) {
      this.svgEl.innerHTML = "";
      this.labelsEl.innerHTML = "";
      return;
    }

    // Collect node rects relative to .chain-canvas
    const nodeEls = Array.from(this.canvasEl.querySelectorAll(".chain-node"));
    const rectMap = new Map();
    const allNodeRects = [];
    for (const el of nodeEls) {
      const id = el.getAttribute("data-node-id");
      const r = el.getBoundingClientRect();
      const rel = {
        left: r.left - canvasRect.left,
        right: r.right - canvasRect.left,
        top: r.top - canvasRect.top,
        bottom: r.bottom - canvasRect.top,
        width: r.width,
        height: r.height,
        cx: r.left - canvasRect.left + r.width / 2,
        cy: r.top - canvasRect.top + r.height / 2,
      };
      if (id) rectMap.set(id, rel);
      allNodeRects.push(rel);
    }

    // Detect if Tier 2 branches span multiple vertical rows (mobile 1-col OR multi-row wrap)
    const branchRects = nodeEls
      .filter((el) => el.classList.contains("kind-branch"))
      .map((el) => rectMap.get(el.getAttribute("data-node-id")))
      .filter(Boolean);

    const uniqueRowTops = [];
    for (const r of branchRects) {
      if (!uniqueRowTops.some((t) => Math.abs(t - r.top) <= 12)) {
        uniqueRowTops.push(r.top);
      }
    }
    uniqueRowTops.sort((a, b) => a - b);

    const getBranchRowIdx = (r) => {
      if (!r) return 0;
      let best = 0;
      let bestDist = Infinity;
      uniqueRowTops.forEach((t, idx) => {
        const dist = Math.abs(t - r.top);
        if (dist < bestDist) {
          bestDist = dist;
          best = idx;
        }
      });
      return best;
    };

    const isMultiRowTier2 = branchRects.length > 1 && uniqueRowTops.length > 1;
    const isSingleColTier2 = isMultiRowTier2 && uniqueRowTops.length === branchRects.length;
    this.canvasEl.classList.toggle("stacked-mode", isSingleColTier2);
    const minGridLeft = branchRects.length
      ? Math.min(...branchRects.map((b) => b.left))
      : 42;
    const maxGridRight = branchRects.length
      ? Math.max(...branchRects.map((b) => b.right))
      : width - 42;

    const paths = [];
    const pendingLabels = [];

    edges.forEach((edge, edgeIdx) => {
      const fromR = rectMap.get(edge.from);
      const toR = rectMap.get(edge.to);
      if (!fromR || !toR) return; // Skip edges whose nodes aren't rendered yet

      const isSelected = Boolean(edge.selected);
      const fromNode = this.chain.nodes.find((n) => n.id === edge.from);
      const toNode = this.chain.nodes.find((n) => n.id === edge.to);

      let d = "";
      let labelAnchor = { x: (fromR.cx + toR.cx) / 2, y: (fromR.bottom + toR.top) / 2, align: "center" };

      if (isSingleColTier2 && fromNode && fromNode.kind === "understand" && toNode && toNode.kind === "branch") {
        // Mobile / 1-column: route along LEFT gutter (20px-28px outside node left edge)
        const branchIdx = branchRects.indexOf(toR);
        const offsetSlot = Math.max(0, branchIdx);
        const minLeft = Math.min(fromR.left, minGridLeft);
        const gutterX = Math.max(8, minLeft - 24 - (offsetSlot % 3) * 3);
        const startX = fromR.left;
        const startY = fromR.top + Math.min(fromR.height - 10, 22 + offsetSlot * 5);
        const endX = toR.left;
        const endY = toR.top + Math.min(toR.height * 0.45, 28);

        d = `M ${startX.toFixed(1)} ${startY.toFixed(1)} C ${gutterX.toFixed(1)} ${startY.toFixed(1)}, ${gutterX.toFixed(1)} ${endY.toFixed(1)}, ${endX.toFixed(1)} ${endY.toFixed(1)}`;
        labelAnchor = {
          x: toR.left + 12,
          y: toR.top - 20,
          align: "left",
        };
      } else if (isSingleColTier2 && fromNode && fromNode.kind === "branch" && toNode && toNode.kind === "risk_roi") {
        // Mobile / 1-column: route along RIGHT gutter (20px-28px outside node right edge)
        const maxRight = Math.max(toR.right, maxGridRight);
        const gutterX = Math.min(width - 8, maxRight + 24);
        const startX = fromR.right;
        const startY = fromR.top + fromR.height * 0.5;
        const endX = toR.right;
        const endY = toR.top + toR.height * 0.5;

        d = `M ${startX.toFixed(1)} ${startY.toFixed(1)} C ${gutterX.toFixed(1)} ${startY.toFixed(1)}, ${gutterX.toFixed(1)} ${endY.toFixed(1)}, ${endX.toFixed(1)} ${endY.toFixed(1)}`;
        labelAnchor = {
          x: toR.cx,
          y: toR.top - 22,
          align: "center",
        };
      } else if (
        isMultiRowTier2 &&
        fromNode &&
        fromNode.kind === "understand" &&
        toNode &&
        toNode.kind === "branch" &&
        getBranchRowIdx(toR) > 0
      ) {
        // Multi-row wrap (row >= 1): route outside the Tier 2 grid bounding box so edge never crosses row 0 cards
        const branchIdx = branchRects.indexOf(toR);
        const slot = Math.max(0, branchIdx);
        const useLeftSide = toR.cx <= width / 2;
        if (useLeftSide) {
          const gutterX = Math.max(8, Math.min(fromR.left, minGridLeft) - 22 - (slot % 3) * 3);
          const startX = fromR.left;
          const startY = fromR.top + Math.min(fromR.height - 10, 22 + slot * 4);
          const endX = toR.left;
          const endY = toR.top + Math.min(toR.height * 0.45, 28);
          d = `M ${startX.toFixed(1)} ${startY.toFixed(1)} C ${gutterX.toFixed(1)} ${startY.toFixed(1)}, ${gutterX.toFixed(1)} ${endY.toFixed(1)}, ${endX.toFixed(1)} ${endY.toFixed(1)}`;
        } else {
          const gutterX = Math.min(width - 8, Math.max(fromR.right, maxGridRight) + 22 + (slot % 3) * 3);
          const startX = fromR.right;
          const startY = fromR.top + Math.min(fromR.height - 10, 22 + slot * 4);
          const endX = toR.right;
          const endY = toR.top + Math.min(toR.height * 0.45, 28);
          d = `M ${startX.toFixed(1)} ${startY.toFixed(1)} C ${gutterX.toFixed(1)} ${startY.toFixed(1)}, ${gutterX.toFixed(1)} ${endY.toFixed(1)}, ${endX.toFixed(1)} ${endY.toFixed(1)}`;
        }
        labelAnchor = {
          x: toR.cx,
          y: toR.top - 20,
          align: "center",
        };
      } else if (
        isMultiRowTier2 &&
        fromNode &&
        fromNode.kind === "branch" &&
        toNode &&
        toNode.kind === "risk_roi" &&
        getBranchRowIdx(fromR) < uniqueRowTops.length - 1
      ) {
        // Multi-row wrap: upper-row branch to risk_roi routes along RIGHT outer gutter
        const gutterX = Math.min(width - 8, Math.max(toR.right, maxGridRight) + 22);
        const startX = fromR.right;
        const startY = fromR.top + fromR.height * 0.5;
        const endX = toR.right;
        const endY = toR.top + toR.height * 0.5;
        d = `M ${startX.toFixed(1)} ${startY.toFixed(1)} C ${gutterX.toFixed(1)} ${startY.toFixed(1)}, ${gutterX.toFixed(1)} ${endY.toFixed(1)}, ${endX.toFixed(1)} ${endY.toFixed(1)}`;
        labelAnchor = {
          x: toR.cx,
          y: toR.top - 22,
          align: "center",
        };
      } else {
        // Single-row Tier 2 OR bottom-row branch OR adjacent vertical tier edge (bottom -> top)
        const startX = fromR.cx;
        const startY = fromR.bottom;
        const endX = toR.cx;
        const endY = toR.top;
        const dy = Math.max(24, (endY - startY) * 0.52);
        d = `M ${startX.toFixed(1)} ${startY.toFixed(1)} C ${startX.toFixed(1)} ${(startY + dy).toFixed(1)}, ${endX.toFixed(1)} ${(endY - dy).toFixed(1)}, ${endX.toFixed(1)} ${endY.toFixed(1)}`;

        if (fromNode && fromNode.kind === "understand" && toNode && toNode.kind === "branch") {
          labelAnchor = {
            x: toR.cx,
            y: toR.top - 22,
            align: "center",
          };
        } else {
          labelAnchor = {
            x: (startX + endX) / 2,
            y: (startY + endY) / 2,
            align: "center",
          };
        }
      }

      paths.push(
        `<path class="chain-edge-path ${isSelected ? "selected" : ""}" d="${d}" fill="none" data-edge-index="${edgeIdx}" />`
      );

      if (edge.label) {
        pendingLabels.push({
          text: String(edge.label),
          selected: isSelected,
          anchor: labelAnchor,
        });
      }
    });

    this.svgEl.innerHTML = paths.join("");

    // Render labels then adjust positions to guarantee zero overlap/clipping
    this.labelsEl.innerHTML = pendingLabels
      .map(
        (lbl, i) =>
          `<span class="chain-edge-label ${lbl.selected ? "selected" : ""}" data-label-idx="${i}">${escapeHtml(lbl.text)}</span>`
      )
      .join("");

    const labelEls = Array.from(this.labelsEl.querySelectorAll(".chain-edge-label"));
    const placedRects = [];

    const overlapsAny = (candidate, rects, pad = 4) => {
      for (const r of rects) {
        if (
          candidate.left < r.right + pad &&
          candidate.right + pad > r.left &&
          candidate.top < r.bottom + pad &&
          candidate.bottom + pad > r.top
        ) {
          return true;
        }
      }
      return false;
    };

    labelEls.forEach((el, idx) => {
      const info = pendingLabels[idx];
      if (!info) return;
      const lw = el.offsetWidth || 44;
      const lh = el.offsetHeight || 20;

      let left =
        info.anchor.align === "left"
          ? info.anchor.x
          : info.anchor.x - lw / 2;
      let top = info.anchor.y - lh / 2;

      const clampPos = () => {
        left = Math.max(4, Math.min(width - lw - 4, left));
        top = Math.max(4, Math.min(height - lh - 4, top));
      };
      clampPos();

      const makeBox = (l, t) => ({
        left: l,
        top: t,
        right: l + lw,
        bottom: t + lh,
      });

      let box = makeBox(left, top);
      if (overlapsAny(box, allNodeRects, 3) || overlapsAny(box, placedRects, 4)) {
        const yCandidates = [0, -10, -18, -26, 10, 18, 26];
        const xCandidates = [0, -24, 24, -48, 48, -72, 72, -96, 96];
        let found = false;
        for (const dy of yCandidates) {
          for (const dx of xCandidates) {
            const nl = Math.max(4, Math.min(width - lw - 4, left + dx));
            const nt = Math.max(4, Math.min(height - lh - 4, top + dy));
            const nb = makeBox(nl, nt);
            if (!overlapsAny(nb, allNodeRects, 3) && !overlapsAny(nb, placedRects, 4)) {
              left = nl;
              top = nt;
              box = nb;
              found = true;
              break;
            }
          }
          if (found) break;
        }
      }

      placedRects.push(box);
      el.style.left = `${Math.round(left)}px`;
      el.style.top = `${Math.round(top)}px`;
    });
  }
}

export default DecisionChainViz;
