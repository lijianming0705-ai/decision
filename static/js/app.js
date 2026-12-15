import {
  SUPPORTED_LOCALES,
  LOCALE_LABELS,
  detectInitialLocale,
  getLocale,
  setLocale,
  onLocaleChange,
  t,
  applyTranslations,
} from "./i18n.js";
import { DecisionChainViz } from "./chain-viz.js";
import { AuthBillingController } from "./auth-billing.js";

const PROVIDER_PRESETS = {
  antigravity_cli: { model: "gemini-4-neon-high", base: "" },
  deepseek: { model: "deepseek/deepseek-chat", base: "https://api.deepseek.com/v1" },
  openai: { model: "openai/gpt-4o-mini", base: "https://api.openai.com/v1" },
  openrouter: { model: "openrouter/anthropic/claude-3.5-sonnet", base: "https://openrouter.ai/api/v1" },
  dashscope: { model: "dashscope/qwen-plus", base: "https://dashscope.aliyuncs.com/compatible-mode/v1" },
  ollama: { model: "ollama/qwen2.5:7b", base: "http://127.0.0.1:11434/v1" },
};

const STAGES = ["understand", "matrix", "risk_roi", "synthesize"];

let agyModelsCache = [
  { id: "gemini-4-neon-high", label: "Gemini 4 Neon (High)" },
  { id: "gemini-4-neon-xhigh", label: "Gemini 4 Neon (XHigh)" },
  { id: "gemini-4-neon-medium", label: "Gemini 4 Neon (Medium)" },
  { id: "gemini-4-neon-low", label: "Gemini 4 Neon (Low)" },
];

let statusCache = null;
let historyItemsCache = [];
let activeHistoryItem = null;
let activeDecisionPayload = null;
let activeRawText = "";
let activeDecisionMeta = {};
let isRunning = false;
let processCollapsed = false;
let currentRunTimer = null;
let runStartTime = 0;
let reasoningBlockEl = null;
let reasoningTextAcc = "";
let lastTriggerEl = null;
let toastTimer = null;

let chainViz = null;
let authBilling = null;

function escapeHtml(str) {
  return String(str == null ? "" : str)
    .replace(/&/g, "&amp;")
    .replace(/</g, "&lt;")
    .replace(/>/g, "&gt;")
    .replace(/"/g, "&quot;");
}

function safeJsonParse(val) {
  if (val && typeof val === "object") return val;
  if (typeof val !== "string") return null;
  try {
    return JSON.parse(val);
  } catch (_) {
    return null;
  }
}

function showToast(message, tone = "info") {
  const el = document.getElementById("globalToast");
  if (!el || !message) return;
  el.textContent = message;
  el.className = `global-toast visible tone-${tone}`;
  clearTimeout(toastTimer);
  toastTimer = setTimeout(() => {
    el.classList.remove("visible");
  }, 5000);
}

function autoResizeTextarea(el) {
  if (!el) return;
  el.style.height = "auto";
  el.style.height = `${Math.min(140, Math.max(38, el.scrollHeight))}px`;
}

function closeAllModals(except = "") {
  if (except !== "history") closeHistoryDrawer(false);
  if (except !== "config") closeConfigModal(false);
  if (except !== "auth" && authBilling) authBilling.closeAuthModal(false);
  if (except !== "billing" && authBilling) authBilling.closeBillingModal(false);
}

/* Status & Config */
function syncConfigRows() {
  const providerEl = document.getElementById("cfgProvider");
  if (!providerEl) return;
  const isAgy = providerEl.value === "antigravity_cli";
  document.getElementById("agyModelSelectRow").style.display = isAgy ? "block" : "none";
  document.getElementById("agyBinaryRow").style.display = isAgy ? "block" : "none";
  document.getElementById("cloudBaseRow").style.display = isAgy ? "none" : "block";
  document.getElementById("cloudKeyRow").style.display = isAgy ? "none" : "block";
}

function renderAgyModelOptions(selectedModel) {
  const sel = document.getElementById("cfgAgyModel");
  if (!sel) return;
  sel.innerHTML = agyModelsCache
    .map(
      (m) =>
        `<option value="${escapeHtml(m.id)}">${escapeHtml(m.label)} (${escapeHtml(m.id)})</option>`
    )
    .join("");
  const target = selectedModel || "gemini-4-neon-high";
  if ([...sel.options].some((o) => o.value === target)) sel.value = target;
}

async function loadAgyModels(selectedModel) {
  renderAgyModelOptions(selectedModel);
  try {
    const res = await fetch("/api/agy/models");
    const data = await res.json();
    if (Array.isArray(data.models) && data.models.length) {
      agyModelsCache = data.models;
      renderAgyModelOptions(selectedModel);
    }
  } catch (_) {
    // keep cached defaults
  }
}

function renderStatusBadge() {
  const dot = document.getElementById("modeDot");
  const txt = document.getElementById("modeText");
  if (!dot || !txt) return;
  const data = statusCache;
  if (!data) {
    dot.classList.remove("live");
    txt.textContent = t("nav.statusChecking");
    return;
  }
  if (data.error) {
    dot.classList.remove("live");
    txt.textContent = t("nav.statusError");
    return;
  }
  if (data.mode === "antigravity_cli") {
    dot.classList.add("live");
    txt.textContent = t("nav.statusAgy", { model: data.model || "gemini-4-neon-high" });
  } else if (data.nanobot_ready) {
    dot.classList.add("live");
    txt.textContent = t("nav.statusCloud", { model: data.model || "LLM" });
  } else {
    dot.classList.remove("live");
    txt.textContent = t("nav.statusLocalDemo");
  }
}

async function loadStatus() {
  try {
    const res = await fetch("/api/status");
    const data = await res.json();
    statusCache = data;
    renderStatusBadge();

    const cfgProvider = document.getElementById("cfgProvider");
    const cfgModel = document.getElementById("cfgModel");
    const cfgApiBase = document.getElementById("cfgApiBase");
    const cfgAgyBinary = document.getElementById("cfgAgyBinary");
    if (cfgProvider) cfgProvider.value = data.provider || "antigravity_cli";
    if (cfgModel) cfgModel.value = data.model || "gemini-4-neon-high";
    if (cfgApiBase) cfgApiBase.value = data.api_base || "";
    if (cfgAgyBinary) cfgAgyBinary.value = data.agy_binary || "";
    syncConfigRows();
    await loadAgyModels(data.model);
  } catch (_) {
    statusCache = { error: true };
    renderStatusBadge();
  }
}

function openConfigModal() {
  lastTriggerEl = document.activeElement;
  closeAllModals("config");
  syncConfigRows();
  const errEl = document.getElementById("configErrorBanner");
  if (errEl) {
    errEl.style.display = "none";
    errEl.textContent = "";
  }
  document.getElementById("configModal")?.classList.add("open");
  document.getElementById("cfgProvider")?.focus();
}

function closeConfigModal(restoreFocus = true) {
  const modal = document.getElementById("configModal");
  if (!modal || !modal.classList.contains("open")) return;
  modal.classList.remove("open");
  if (restoreFocus && lastTriggerEl && typeof lastTriggerEl.focus === "function") {
    lastTriggerEl.focus();
  }
}

function onProviderChange() {
  const p = document.getElementById("cfgProvider").value;
  const preset = PROVIDER_PRESETS[p];
  if (preset) {
    document.getElementById("cfgModel").value = preset.model;
    document.getElementById("cfgApiBase").value = preset.base;
  }
  syncConfigRows();
}

async function saveConfig() {
  const errEl = document.getElementById("configErrorBanner");
  if (errEl) {
    errEl.style.display = "none";
    errEl.textContent = "";
  }

  const body = {
    provider: document.getElementById("cfgProvider").value,
    model: document.getElementById("cfgModel").value,
    api_base: document.getElementById("cfgApiBase").value,
    api_key: document.getElementById("cfgApiKey").value,
    agy_binary: document.getElementById("cfgAgyBinary").value,
  };

  try {
    const res = await fetch("/api/config", {
      method: "POST",
      headers: { "Content-Type": "application/json" },
      credentials: "same-origin",
      body: JSON.stringify(body),
    });
    if (res.status === 401) {
      closeConfigModal(false);
      authBilling?.openAuthModal({ reasonMessage: t("auth.authRequired") });
      return;
    }
    const data = await res.json().catch(() => ({}));
    if (!res.ok) {
      throw new Error(data.detail || t("config.saveError", { status: res.status }));
    }
    document.getElementById("cfgApiKey").value = "";
    closeConfigModal();
    await loadStatus();
  } catch (err) {
    if (errEl) {
      errEl.textContent = err.message || t("config.saveError", { status: "error" });
      errEl.style.display = "block";
    }
  }
}

/* History Drawer */
function openHistoryDrawer() {
  lastTriggerEl = document.activeElement;
  closeAllModals("history");
  document.getElementById("historyDrawer")?.classList.add("open");
  document.getElementById("historyCloseBtn")?.focus();
  loadHistory();
}

function closeHistoryDrawer(restoreFocus = true) {
  const drawer = document.getElementById("historyDrawer");
  if (!drawer || !drawer.classList.contains("open")) return;
  drawer.classList.remove("open");
  if (restoreFocus && lastTriggerEl && typeof lastTriggerEl.focus === "function") {
    lastTriggerEl.focus();
  }
}

async function loadHistory() {
  const countEl = document.getElementById("historyCount");
  const box = document.getElementById("historyList");
  if (!box) return;

  if (authBilling && authBilling.state.loaded && !authBilling.isAuthenticated()) {
    historyItemsCache = [];
    if (countEl) countEl.textContent = "";
    box.innerHTML = `
      <div class="history-empty">
        <p>${escapeHtml(t("history.signInRequired"))}</p>
        <button type="button" class="btn-primary" id="historySignInBtn">${escapeHtml(t("nav.signIn"))}</button>
      </div>
    `;
    document.getElementById("historySignInBtn")?.addEventListener("click", () => {
      closeHistoryDrawer(false);
      authBilling.openAuthModal();
    });
    return;
  }

  try {
    const res = await fetch("/api/history?limit=20", { credentials: "same-origin" });
    if (res.status === 401) {
      historyItemsCache = [];
      if (countEl) countEl.textContent = "";
      box.innerHTML = `
        <div class="history-empty">
          <p>${escapeHtml(t("history.signInRequired"))}</p>
          <button type="button" class="btn-primary" id="historySignInBtn">${escapeHtml(t("nav.signIn"))}</button>
        </div>
      `;
      document.getElementById("historySignInBtn")?.addEventListener("click", () => {
        closeHistoryDrawer(false);
        authBilling?.openAuthModal();
      });
      return;
    }
    const data = await res.json();
    const items = data.items || [];
    historyItemsCache = items;
    if (countEl) countEl.textContent = items.length ? `(${items.length})` : "";
    renderHistoryList();
  } catch (_) {
    box.innerHTML = `<div class="history-empty">${escapeHtml(t("history.loadError"))}</div>`;
  }
}

function renderHistoryList() {
  const box = document.getElementById("historyList");
  if (!box) return;
  const items = historyItemsCache;
  if (!items.length) {
    box.innerHTML = `<div class="history-empty">${escapeHtml(t("history.empty"))}<br/>${escapeHtml(t("history.emptyDetail"))}</div>`;
    return;
  }

  box.innerHTML = items
    .map(
      (it, idx) => `
      <div class="history-card-wrap">
        <button type="button" class="history-card" data-history-idx="${idx}">
          <div class="history-card-title">${escapeHtml(it.title || t("history.untitled"))}</div>
          <div class="history-card-rec">${escapeHtml(t("history.recPrefix"))}${escapeHtml(it.recommended_option || "—")}</div>
          <div class="history-card-meta">
            <span>${escapeHtml(it.category || t("brand.name"))} · ${escapeHtml(
              t("history.confidenceShort", { confidence: it.confidence ?? "—" })
            )}</span>
            <span>${escapeHtml(it.created_at || "")}</span>
          </div>
        </button>
        <button
          type="button"
          class="history-delete-btn"
          data-delete-id="${escapeHtml(it.id)}"
          aria-label="${escapeHtml(t("history.deleteAria"))}"
          title="${escapeHtml(t("history.deleteAria"))}"
        >
          <svg width="14" height="14" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="1.8" aria-hidden="true">
            <polyline points="3 6 5 6 21 6"></polyline>
            <path d="M19 6l-1 14H6L5 6"></path>
            <path d="M10 11v6"></path>
            <path d="M14 11v6"></path>
          </svg>
        </button>
      </div>
    `
    )
    .join("");

  for (const btn of box.querySelectorAll("[data-history-idx]")) {
    btn.addEventListener("click", () => {
      const idx = Number(btn.getAttribute("data-history-idx"));
      previewHistoryItem(idx);
    });
  }
  for (const delBtn of box.querySelectorAll("[data-delete-id]")) {
    delBtn.addEventListener("click", (e) => {
      e.stopPropagation();
      const id = delBtn.getAttribute("data-delete-id");
      deleteHistoryRecord(id);
    });
  }
}

async function deleteHistoryRecord(decisionId) {
  if (!decisionId) return;
  try {
    const res = await fetch(`/api/history/${encodeURIComponent(decisionId)}`, {
      method: "DELETE",
      credentials: "same-origin",
    });
    if (res.ok) {
      await loadHistory();
    }
  } catch (_) {
    // ignore
  }
}

async function clearAllHistory() {
  if (!authBilling?.isAuthenticated()) return;
  try {
    const res = await fetch("/api/history", {
      method: "DELETE",
      credentials: "same-origin",
    });
    if (res.ok) {
      await loadHistory();
    }
  } catch (_) {
    // ignore
  }
}

async function previewHistoryItem(idx) {
  const summaryItem = historyItemsCache[idx];
  if (!summaryItem || isRunning) return;
  closeHistoryDrawer(false);

  document.getElementById("landingState").style.display = "none";
  document.getElementById("sessionFlow").classList.add("active");
  document.getElementById("dockNewBtn").classList.add("visible");
  document.getElementById("processVisualizer").style.display = "none";
  document.getElementById("activeQuestion").textContent = summaryItem.prompt || summaryItem.title || t("history.untitled");

  const banner = document.getElementById("historyBanner");
  banner.classList.add("visible");
  document.getElementById("historyBannerText").textContent = t("history.loading");

  let fullRecord = summaryItem;
  if (summaryItem.id) {
    try {
      const res = await fetch(`/api/history/${encodeURIComponent(summaryItem.id)}`, {
        credentials: "same-origin",
      });
      if (res.ok) {
        fullRecord = await res.json();
      }
    } catch (_) {
      // fallback to summary item
    }
  }

  activeHistoryItem = fullRecord;
  document.getElementById("activeQuestion").textContent =
    fullRecord.prompt || fullRecord.title || t("history.untitled");
  document.getElementById("historyBannerText").textContent = t("session.historyBannerMeta", {
    date: fullRecord.created_at || "",
    id: fullRecord.id || "",
  });

  const decisionObj = fullRecord.decision || {
    record_id: fullRecord.id,
    title: fullRecord.title,
    category: fullRecord.category,
    recommended_option: fullRecord.recommended_option,
    confidence: fullRecord.confidence,
    verdict: fullRecord.verdict,
    summary: t("answer.archiveSummary", { date: fullRecord.created_at || t("answer.unknownTime") }),
    options: [],
    risks: [],
    action_plan: [],
  };
  const chainObj = fullRecord.decision_chain || decisionObj.decision_chain || buildFallbackChain(decisionObj);

  document.getElementById("chainVizSection").style.display = "block";
  chainViz?.setChain(chainObj, decisionObj);

  activeDecisionPayload = decisionObj;
  activeRawText = "";
  activeDecisionMeta = { archived: true, created_at: fullRecord.created_at };
  renderDecisionAnswer(decisionObj, "", activeDecisionMeta);
  window.scrollTo({ top: 0, behavior: "smooth" });
}

function rerunHistoryPrompt() {
  if (!activeHistoryItem) return;
  const input = document.getElementById("promptInput");
  input.value = activeHistoryItem.prompt || activeHistoryItem.title || "";
  autoResizeTextarea(input);
  runDecision();
}

/* Session Reset */
function resetSession() {
  if (isRunning) return;
  activeHistoryItem = null;
  activeDecisionPayload = null;
  activeRawText = "";
  activeDecisionMeta = {};

  document.getElementById("landingState").style.display = "flex";
  document.getElementById("sessionFlow").classList.remove("active");
  document.getElementById("dockNewBtn").classList.remove("visible");
  document.getElementById("historyBanner").classList.remove("visible");
  document.getElementById("processVisualizer").style.display = "flex";
  document.getElementById("chainVizSection").style.display = "none";
  chainViz?.reset();

  const answerEl = document.getElementById("decisionAnswer");
  answerEl.classList.remove("visible");
  answerEl.innerHTML = "";
  document.getElementById("processDetails").innerHTML = "";
  document.getElementById("dockStatusHint").textContent = "";

  const input = document.getElementById("promptInput");
  input.value = "";
  autoResizeTextarea(input);
  input.focus();
  window.scrollTo({ top: 0, behavior: "smooth" });
}

/* Process Visualizer Helpers */
function setProcessCollapsed(collapsed) {
  processCollapsed = collapsed;
  const details = document.getElementById("processDetails");
  const btn = document.getElementById("processToggleBtn");
  if (details) details.classList.toggle("collapsed", collapsed);
  if (btn) {
    btn.setAttribute("aria-expanded", String(!collapsed));
    btn.textContent = collapsed ? t("session.expandBtn") : t("session.collapseBtn");
  }
}

function toggleProcessDetails() {
  setProcessCollapsed(!processCollapsed);
}

function resetProcessVisualizer() {
  reasoningBlockEl = null;
  reasoningTextAcc = "";
  document.getElementById("processVisualizer").style.display = "flex";
  document.getElementById("processDetails").innerHTML = "";
  setProcessCollapsed(false);

  const dot = document.getElementById("processDot");
  if (dot) dot.className = "process-dot running";
  document.getElementById("processTitle").textContent = t("session.processRunning");
  document.getElementById("processMeta").textContent = t("session.processStartedMeta");

  STAGES.forEach((key) => setStageState(key, "pending"));
  setStageState("understand", "active");
}

function setStageState(stageKey, state) {
  const idx = STAGES.indexOf(stageKey);
  if (idx === -1) return;

  if (state === "active" || state === "done") {
    for (let i = 0; i < idx; i++) {
      const prevEl = document.querySelector(`.stage-step[data-stage="${STAGES[i]}"]`);
      if (prevEl && !prevEl.classList.contains("done")) {
        applyStageDomState(prevEl, "done");
      }
    }
  }
  const el = document.querySelector(`.stage-step[data-stage="${stageKey}"]`);
  if (el) applyStageDomState(el, state);
}

function applyStageDomState(el, state) {
  el.classList.remove("active", "done", "error");
  const tag = el.querySelector(".stage-state-tag");
  if (state === "active") {
    el.classList.add("active");
    if (tag) tag.textContent = t("stages.active");
  } else if (state === "done") {
    el.classList.add("done");
    if (tag) tag.textContent = t("stages.done");
  } else if (state === "error") {
    el.classList.add("error");
    if (tag) tag.textContent = t("stages.error");
  } else {
    if (tag) tag.textContent = t("stages.pending");
  }
}

function refreshStageTagsForLocale() {
  for (const el of document.querySelectorAll(".stage-step")) {
    const state = el.classList.contains("done")
      ? "done"
      : el.classList.contains("active")
        ? "active"
        : el.classList.contains("error")
          ? "error"
          : "pending";
    applyStageDomState(el, state);
  }
  const toggleBtn = document.getElementById("processToggleBtn");
  if (toggleBtn) {
    toggleBtn.textContent = processCollapsed ? t("session.expandBtn") : t("session.collapseBtn");
  }
}

function mapStageKey(rawStage, fallbackTool) {
  const s = String(rawStage || "").toLowerCase();
  if (s === "understand" || s.includes("parse") || s.includes("intent") || s === "1" || s === "stage_1") return "understand";
  if (s === "matrix" || s.includes("score") || s.includes("weight") || s === "2" || s === "stage_2") return "matrix";
  if (s === "risk_roi" || s === "risk" || s.includes("roi") || s === "3" || s === "stage_3") return "risk_roi";
  if (s === "synthesize" || s.includes("synth") || s.includes("final") || s.includes("save") || s.includes("report") || s === "4" || s === "stage_4") return "synthesize";

  if (fallbackTool === "weighted_decision_matrix") return "matrix";
  if (fallbackTool === "risk_roi_evaluator") return "risk_roi";
  if (fallbackTool === "save_decision_record") return "synthesize";
  return null;
}

function formatWeight(w) {
  const num = Number(w);
  if (!Number.isFinite(num)) return String(w ?? "");
  if (num > 0 && num <= 1) return `${Math.round(num * 100)}%`;
  return t("steps.weightPrefix", { weight: num });
}

function renderCriteriaTags(criteria) {
  if (!Array.isArray(criteria) || !criteria.length) return "";
  return `<div class="criteria-tags">${criteria
    .map(
      (c) =>
        `<span class="criteria-tag"><span>${escapeHtml(c.name)}</span><span class="criteria-weight">${escapeHtml(
          formatWeight(c.weight)
        )}</span></span>`
    )
    .join("")}</div>`;
}

function appendStepBlock({ title, badge, badgeAccent = false, state = "active", bodyHtml = "", id = "" }) {
  const container = document.getElementById("processDetails");
  let el = id ? document.getElementById(id) : null;
  if (!el) {
    el = document.createElement("div");
    if (id) el.id = id;
    container.appendChild(el);
  }
  el.className = `step-block ${state}`;
  el.innerHTML = `
    <div class="step-block-head">
      <span class="step-block-title">${escapeHtml(title)}</span>
      ${badge ? `<span class="step-block-badge ${badgeAccent ? "accent" : ""}">${escapeHtml(badge)}</span>` : ""}
    </div>
    ${bodyHtml}
  `;
  return el;
}

function appendReasoningDelta(delta) {
  let clean = String(delta == null ? "" : delta);
  if (!clean) return;
  if (!reasoningTextAcc) {
    clean = clean.replace(/^\s+/, "");
    if (!clean) return;
  }
  reasoningTextAcc += clean;
  reasoningBlockEl = appendStepBlock({
    id: "step-reasoning-live",
    title: t("steps.liveThinkingTitle"),
    badge: t("steps.liveThinking"),
    badgeAccent: true,
    state: "active",
    bodyHtml: `<p class="step-block-text">${escapeHtml(reasoningTextAcc)}</p>`,
  });
}

function finalizeReasoningBlock() {
  if (reasoningBlockEl) {
    reasoningBlockEl.className = "step-block done";
    const badge = reasoningBlockEl.querySelector(".step-block-badge");
    if (badge) {
      badge.classList.remove("accent");
      badge.textContent = t("stages.done");
    }
  }
}

function renderUnderstandCard(title, summary, data, state) {
  const criteriaHtml = renderCriteriaTags(data && data.criteria);
  const options = data && Array.isArray(data.options) ? data.options : [];
  const optNames = options.map((o) => (typeof o === "string" ? o : o && o.name)).filter(Boolean);
  const optLine = optNames.length
    ? `<p class="step-block-text">${escapeHtml(t("steps.identifiedOptions", { options: optNames.join(" / ") }))}</p>`
    : "";
  const summaryLine = summary ? `<p class="step-block-text">${escapeHtml(summary)}</p>` : "";

  appendStepBlock({
    id: "step-stage-understand",
    title: title || t("stages.understand"),
    badge: state === "done" ? t("stages.done") : t("steps.analyzing"),
    badgeAccent: state === "active",
    state,
    bodyHtml: `${summaryLine}${criteriaHtml}${optLine}`,
  });

  chainViz?.updateLiveStage("understand", state, { title, summary, data });
}

function renderMatrixStarted(args, summary) {
  const parsed = safeJsonParse(args) || {};
  const tagsHtml = renderCriteriaTags(parsed.criteria);
  const options = parsed.options || [];
  const optNames = options.map((o) => (typeof o === "string" ? o : o && o.name)).filter(Boolean).join(", ");
  const infoLine = summary
    ? `<p class="step-block-text">${escapeHtml(summary)}</p>`
    : optNames
      ? `<p class="step-block-text">${escapeHtml(t("steps.evaluatingOptions", { options: optNames }))}</p>`
      : "";

  appendStepBlock({
    id: "step-stage-matrix",
    title: t("stages.matrix"),
    badge: t("steps.calculating"),
    badgeAccent: true,
    state: "active",
    bodyHtml: `${tagsHtml}${infoLine}`,
  });
}

function renderMatrixCompleted(result, summary) {
  const parsed = safeJsonParse(result);
  if (!parsed || !Array.isArray(parsed.ranking) || !parsed.ranking.length) {
    appendStepBlock({
      id: "step-stage-matrix",
      title: t("stages.matrix"),
      badge: t("stages.done"),
      state: "done",
      bodyHtml: `<p class="step-block-text">${escapeHtml(
        summary || (typeof result === "string" ? result : t("steps.matrixDoneFallback"))
      )}</p>`,
    });
    return;
  }

  const criteriaList = parsed.normalized_criteria || parsed.criteria || [];
  const ranking = parsed.ranking || [];
  const leadMargin = parsed.lead_margin;
  const tagsHtml = renderCriteriaTags(criteriaList);

  const rankHtml = `<div class="mini-rank-list">${ranking
    .map((r, i) => {
      const bd =
        r.breakdown && typeof r.breakdown === "object"
          ? Object.entries(r.breakdown)
              .map(([k, v]) => `${k} ${v}`)
              .join(" · ")
          : "";
      const rowName =
        i === 0
          ? t("steps.rankPreferred", { name: r.name })
          : `0${i + 1} · ${r.name}`;
      return `
      <div class="mini-rank-row ${i === 0 ? "top" : ""}">
        <div class="mini-rank-head">
          <span class="mini-rank-name">${escapeHtml(rowName)}</span>
          <span class="mini-rank-score">${escapeHtml(t("steps.scoreUnit", { score: r.total_score }))}</span>
        </div>
        <div class="mini-bar-bg">
          <div class="mini-bar-fill" style="width:${Math.min(100, Math.max(8, Number(r.total_score) || 0))}%"></div>
        </div>
        ${bd ? `<div class="mini-rank-breakdown">${escapeHtml(bd)}</div>` : ""}
      </div>
    `;
    })
    .join("")}</div>`;

  const badgeText =
    leadMargin !== undefined && leadMargin !== null && Number(leadMargin) > 0
      ? t("steps.leadMargin", { margin: leadMargin })
      : t("stages.done");

  appendStepBlock({
    id: "step-stage-matrix",
    title: t("stages.matrix"),
    badge: badgeText,
    badgeAccent: true,
    state: "done",
    bodyHtml: `${summary ? `<p class="step-block-text">${escapeHtml(summary)}</p>` : ""}${tagsHtml}${rankHtml}`,
  });

  chainViz?.updateLiveStage("matrix", "done", { summary, data: parsed });
}

function renderRiskStarted(args, summary) {
  const parsed = safeJsonParse(args) || {};
  const desc =
    summary ||
    (parsed.option_name
      ? t("steps.riskTestingOption", { option: parsed.option_name })
      : t("steps.riskTestingFallback"));
  appendStepBlock({
    id: "step-stage-risk_roi",
    title: t("stages.risk_roi"),
    badge: t("steps.evaluating"),
    badgeAccent: true,
    state: "active",
    bodyHtml: `<p class="step-block-text">${escapeHtml(desc)}</p>`,
  });
}

function renderRiskCompleted(result, summary) {
  const parsed = safeJsonParse(result);
  if (!parsed || typeof parsed.roi_index === "undefined") {
    appendStepBlock({
      id: "step-stage-risk_roi",
      title: t("stages.risk_roi"),
      badge: t("stages.done"),
      state: "done",
      bodyHtml: `<p class="step-block-text">${escapeHtml(
        summary || (typeof result === "string" ? result : t("steps.riskDoneFallback"))
      )}</p>`,
    });
    return;
  }

  const m = parsed.metrics || {};
  const gridHtml = `
    <div class="roi-summary-line">
      <span>${escapeHtml(t("steps.riskTarget"))} <strong>${escapeHtml(parsed.option_name || t("steps.preferredFallback"))}</strong></span>
      <span class="roi-posture">${escapeHtml(parsed.posture || "")}</span>
    </div>
    <div class="roi-grid">
      <div class="roi-cell">
        <span class="roi-cell-label">${escapeHtml(t("steps.roiIndex"))}</span>
        <span class="roi-cell-val">${escapeHtml(parsed.roi_index)}</span>
      </div>
      <div class="roi-cell">
        <span class="roi-cell-label">${escapeHtml(t("steps.expectedUpside"))}</span>
        <span class="roi-cell-val">${escapeHtml(m.expected_upside ?? "—")} / 10</span>
      </div>
      <div class="roi-cell">
        <span class="roi-cell-label">${escapeHtml(t("steps.resourceCost"))}</span>
        <span class="roi-cell-val">${escapeHtml(m.resource_cost ?? "—")} / 10</span>
      </div>
      <div class="roi-cell">
        <span class="roi-cell-label">${escapeHtml(t("steps.riskLevel"))}</span>
        <span class="roi-cell-val">${escapeHtml(m.risk_level ?? "—")} / 10</span>
      </div>
      <div class="roi-cell">
        <span class="roi-cell-label">${escapeHtml(t("steps.reversibility"))}</span>
        <span class="roi-cell-val">${escapeHtml(m.reversibility ?? "—")} / 10</span>
      </div>
    </div>
  `;

  appendStepBlock({
    id: "step-stage-risk_roi",
    title: t("stages.risk_roi"),
    badge: t("steps.recommendedConfidence", { confidence: parsed.recommended_confidence ?? "—" }),
    badgeAccent: true,
    state: "done",
    bodyHtml: gridHtml,
  });

  chainViz?.updateLiveStage("risk_roi", "done", { summary, data: parsed });
}

function renderSaveStarted(args, summary) {
  const parsed = safeJsonParse(args) || {};
  const desc =
    summary ||
    (parsed.recommended_option
      ? t("steps.archivingOption", { option: parsed.recommended_option })
      : t("steps.archivingFallback"));
  appendStepBlock({
    id: "step-stage-synthesize",
    title: t("stages.synthesize"),
    badge: t("steps.generating"),
    badgeAccent: true,
    state: "active",
    bodyHtml: `<p class="step-block-text">${escapeHtml(desc)}</p>`,
  });
}

function renderSaveCompleted(result, summary) {
  const parsed = safeJsonParse(result) || {};
  const recId = parsed.record_id || parsed.id;
  const optName = parsed.recommended_option;
  const conf = parsed.confidence;
  let desc = summary || "";
  if (!desc) {
    if (optName) {
      desc = t("steps.archivedSummary", {
        option: optName,
        conf: conf != null ? ` (${conf}%)` : "",
        rec: recId ? ` · ${recId}` : "",
      });
    } else {
      desc = t("steps.archivedGeneric");
    }
  }
  appendStepBlock({
    id: "step-stage-synthesize",
    title: t("stages.synthesize"),
    badge: recId ? t("steps.archivedBadge", { id: recId }) : t("stages.done"),
    state: "done",
    bodyHtml: `<p class="step-block-text">${escapeHtml(desc)}</p>`,
  });
  chainViz?.updateLiveStage("synthesize", "done", { summary: desc, data: parsed });
}

function handleStageOrProgressEvent(ev) {
  const stageKey = mapStageKey(ev.stage || ev.stage_id || ev.step || ev.index, ev.tool);
  const rawStatus = String(ev.status || ev.state || "active").toLowerCase();
  const mappedState =
    rawStatus === "done" || rawStatus === "completed" || rawStatus === "finished"
      ? "done"
      : rawStatus === "error" || rawStatus === "failed"
        ? "error"
        : "active";

  if (stageKey) setStageState(stageKey, mappedState);

  const title = ev.title || ev.label || ev.stage_title || t("steps.stageProgress");
  const summary = ev.summary || ev.message || ev.detail || "";
  const data = ev.data || ev.metrics || null;

  if (stageKey === "understand") {
    renderUnderstandCard(title, summary, data, mappedState);
    return;
  }
  if (stageKey === "matrix") {
    if (mappedState === "done" && data && Array.isArray(data.ranking) && data.ranking.length) {
      renderMatrixCompleted(data, summary);
    } else if (mappedState === "active") {
      renderMatrixStarted(data || {}, summary);
    } else if (summary) {
      renderMatrixCompleted(data, summary);
    }
    return;
  }
  if (stageKey === "risk_roi") {
    if (mappedState === "done" && data && typeof data.roi_index !== "undefined") {
      renderRiskCompleted(data, summary);
    } else if (mappedState === "active") {
      renderRiskStarted(data || {}, summary);
    } else if (summary) {
      renderRiskCompleted(data, summary);
    }
    return;
  }
  if (stageKey === "synthesize") {
    if (mappedState === "done") {
      renderSaveCompleted(data || {}, summary);
    } else {
      renderSaveStarted(data || {}, summary);
    }
  }
}

/* Fallback Chain Builder if a historical/minimal payload lacks decision_chain */
function buildFallbackChain(d) {
  if (!d) return { nodes: [], edges: [] };
  const options = Array.isArray(d.options) ? d.options : [];
  const rec = d.recommended_option || (options[0] && options[0].name) || t("answer.recommendedFallback");
  const nodes = [
    {
      id: "understand",
      tier: 1,
      kind: "understand",
      title: d.title || t("chain.nodeUnderstand"),
      status: "completed",
      summary: d.summary || "",
      details: {
        category: d.category || "",
        criteria: Array.isArray(d.criteria) ? d.criteria : [],
        reasoning: d.summary || "",
      },
    },
  ];
  const edges = [];

  if (options.length) {
    const topScore = Number(options[0].score || 0);
    options.forEach((opt, idx) => {
      const id = `branch_${idx}`;
      const selected = idx === 0 || opt.name === rec;
      nodes.push({
        id,
        tier: 2,
        kind: "branch",
        title: opt.name,
        rank: idx + 1,
        score: Number(opt.score || 0),
        selected,
        status: "completed",
        summary: opt.fit_scenario || "",
        details: {
          breakdown: {},
          pros: opt.pros || [],
          cons: opt.cons || [],
          fit_scenario: opt.fit_scenario || "",
          delta_from_winner: Number((Number(opt.score || 0) - topScore).toFixed(1)),
        },
      });
      edges.push({
        from: "understand",
        to: id,
        selected,
        label: opt.score != null ? `${Number(opt.score).toFixed(1)}` : "",
      });
    });
  } else {
    nodes.push({
      id: "branch_0",
      tier: 2,
      kind: "branch",
      title: rec,
      rank: 1,
      score: Number(d.confidence || 80),
      selected: true,
      status: "completed",
      summary: d.verdict || "",
      details: { breakdown: {}, pros: [], cons: [], fit_scenario: "", delta_from_winner: 0 },
    });
    edges.push({ from: "understand", to: "branch_0", selected: true, label: "" });
  }

  const roi = d.roi_analysis || {};
  nodes.push({
    id: "risk_roi",
    tier: 3,
    kind: "risk_roi",
    title: t("chain.nodeRiskRoi"),
    status: "completed",
    summary: roi.posture || "",
    details: {
      roi_index: roi.roi_index ?? d.confidence ?? 80,
      recommended_confidence: roi.recommended_confidence ?? d.confidence ?? 80,
      posture: roi.posture || "",
      metrics: roi.metrics || {},
      risks: Array.isArray(d.risks) ? d.risks : [],
    },
  });

  const winnerNode = nodes.find((n) => n.kind === "branch" && n.selected) || nodes.find((n) => n.kind === "branch");
  if (winnerNode) {
    edges.push({ from: winnerNode.id, to: "risk_roi", selected: true, label: t("chain.edgeSelected") });
  }

  nodes.push({
    id: "outcome",
    tier: 4,
    kind: "outcome",
    title: rec,
    status: "completed",
    summary: d.verdict || "",
    details: {
      recommended_option: rec,
      confidence: d.confidence ?? 80,
      verdict: d.verdict || "",
      action_plan: Array.isArray(d.action_plan) ? d.action_plan : [],
      record_id: d.record_id || "",
    },
  });
  edges.push({
    from: "risk_roi",
    to: "outcome",
    selected: true,
    label: d.confidence != null ? `${d.confidence}%` : "",
  });

  return { nodes, edges };
}

function normalizeSeverityTone(sev) {
  const s = String(sev || "").toLowerCase();
  if (s.includes("high") || s.includes("高") || s.includes("높") || s.includes("critical")) return "high";
  if (s.includes("low") || s.includes("低") || s.includes("낮")) return "low";
  return "med";
}

/* Render Final Structured Decision Answer */
function renderDecisionAnswer(d, rawText, meta = {}) {
  const container = document.getElementById("decisionAnswer");
  if (!container) return;
  container.classList.add("visible");

  if (!d) {
    container.innerHTML = `
      <div class="verdict-hero">
        <div class="verdict-kicker">${escapeHtml(t("answer.rawKicker"))}</div>
        <pre class="raw-verdict-pre">${escapeHtml(rawText || t("answer.noOutput"))}</pre>
      </div>
    `;
    return;
  }

  const options = Array.isArray(d.options) ? d.options : [];
  const risks = Array.isArray(d.risks) ? d.risks : [];
  const actions = Array.isArray(d.action_plan) ? d.action_plan : [];

  const optsHtml = options
    .map(
      (o, idx) => `
    <div class="opt-row ${idx === 0 ? "winner" : ""}">
      <div class="opt-head">
        <span class="opt-name">
          ${idx === 0 ? `<span class="opt-badge">${escapeHtml(t("answer.bestBadge"))}</span>` : `<span class="opt-rank-num">0${idx + 1}</span>`}
          <span>${escapeHtml(o.name)}</span>
        </span>
        <span class="opt-score">${escapeHtml(t("steps.scoreUnit", { score: o.score }))}</span>
      </div>
      <div class="bar-bg"><div class="bar-fill" style="width:${Math.min(100, Math.max(8, Number(o.score) || 0))}%"></div></div>
      <div class="opt-details">
        ${o.pros && o.pros.length ? `<div><strong>${escapeHtml(t("answer.prosLabel"))}</strong>${escapeHtml(o.pros.join(" · "))}</div>` : ""}
        ${o.cons && o.cons.length ? `<div><strong>${escapeHtml(t("answer.consLabel"))}</strong>${escapeHtml(o.cons.join(" · "))}</div>` : ""}
        ${o.fit_scenario ? `<div><strong>${escapeHtml(t("answer.fitLabel"))}</strong>${escapeHtml(o.fit_scenario)}</div>` : ""}
      </div>
    </div>
  `
    )
    .join("");

  const risksHtml = risks
    .map((r) => {
      const tone = normalizeSeverityTone(r.severity);
      const sevLabel =
        r.severity ||
        (tone === "high"
          ? t("answer.severityHigh")
          : tone === "low"
            ? t("answer.severityLow")
            : t("answer.severityMed"));
      return `
        <div class="risk-item">
          <div class="risk-head">
            <span class="sev sev-${tone}">${escapeHtml(sevLabel)}${escapeHtml(t("answer.riskLevelSuffix"))}</span>
            <span>${escapeHtml(r.risk)}</span>
          </div>
          <div class="item-sub">${escapeHtml(t("answer.mitigationLabel"))}${escapeHtml(r.mitigation || "—")}</div>
        </div>
      `;
    })
    .join("");

  const actionsHtml = actions
    .map(
      (a, i) => `
    <div class="action-item">
      <div class="action-head">
        <span class="action-title">${escapeHtml(t("answer.stepPrefix", { num: i + 1 }))}${escapeHtml(a.step)}</span>
        <span class="action-time">${escapeHtml(a.timeframe || "")}</span>
      </div>
      <div class="item-sub">${escapeHtml(t("answer.deliverableLabel"))}${escapeHtml(a.deliverable || "—")}</div>
    </div>
  `
    )
    .join("");

  const modeVal = d.mode || meta.mode;
  let engineLabel = d.engine || meta.engine || "";
  if (!engineLabel || /nanobot/i.test(engineLabel)) {
    engineLabel =
      modeVal === "antigravity_cli"
        ? "Antigravity CLI"
        : modeVal === "nanobot_llm"
          ? t("answer.engineCloud")
          : t("answer.engineDemo");
  }
  const kickerText = meta.archived
    ? `${d.category || t("brand.name")} · ${t("answer.archiveKicker")}`
    : `${d.category || t("brand.name")} · ${engineLabel}`;

  container.innerHTML = `
    <div class="verdict-hero">
      <div class="verdict-top">
        <div>
          <div class="verdict-kicker">${escapeHtml(kickerText)}</div>
          <h2 class="verdict-option">${escapeHtml(d.recommended_option || t("answer.recommendedFallback"))}</h2>
          <p class="verdict-text">${escapeHtml(d.verdict || t("answer.noVerdict"))}</p>
        </div>
        <div class="conf-box">
          <div class="conf-num">${escapeHtml(d.confidence ?? 0)}%</div>
          <div class="conf-label">${escapeHtml(t("answer.confidenceLabel"))}</div>
        </div>
      </div>
      ${d.summary ? `<div class="verdict-summary">${escapeHtml(t("answer.summaryPrefix", { summary: d.summary }))}</div>` : ""}
    </div>

    ${
      options.length
        ? `
      <div>
        <div class="section-head">
          <h3 class="section-title">${escapeHtml(t("answer.matrixTitle"))}</h3>
          <span class="section-meta">${escapeHtml(t("answer.matrixCount", { count: options.length }))}</span>
        </div>
        <div class="opt-list">${optsHtml}</div>
      </div>
    `
        : ""
    }

    ${
      risks.length || actions.length
        ? `
      <div class="grid-2">
        <div>
          <div class="section-head">
            <h3 class="section-title">${escapeHtml(t("answer.risksTitle"))}</h3>
          </div>
          <div class="card-stack">${risksHtml || `<div class="item-sub">${escapeHtml(t("answer.noRisks"))}</div>`}</div>
        </div>
        <div>
          <div class="section-head">
            <h3 class="section-title">${escapeHtml(t("answer.actionsTitle"))}</h3>
          </div>
          <div class="card-stack">${actionsHtml || `<div class="item-sub">${escapeHtml(t("answer.noActions"))}</div>`}</div>
        </div>
      </div>
    `
        : ""
    }
  `;
}

/* Sample & Main Stream Runner */
function useSample(promptText) {
  const input = document.getElementById("promptInput");
  if (!input) return;
  input.value = promptText;
  autoResizeTextarea(input);

  if (authBilling && !authBilling.isAuthenticated()) {
    authBilling.openAuthModal({
      pendingAction: () => runDecision(),
      reasonMessage: t("auth.pendingNotice"),
    });
    return;
  }
  input.focus();
}

async function runDecision() {
  const input = document.getElementById("promptInput");
  if (!input) return;
  const prompt = input.value.trim();
  if (!prompt || isRunning) return;

  if (authBilling && !authBilling.isAuthenticated()) {
    authBilling.openAuthModal({
      pendingAction: () => runDecision(),
      reasonMessage: t("auth.pendingNotice"),
    });
    return;
  }

  isRunning = true;
  activeHistoryItem = null;
  activeDecisionPayload = null;
  activeRawText = "";
  activeDecisionMeta = {};

  const btn = document.getElementById("runBtn");
  btn.disabled = true;
  btn.textContent = t("dock.runningBtn");
  document.getElementById("dockStatusHint").textContent = t("dock.streamingHint");

  document.getElementById("landingState").style.display = "none";
  document.getElementById("historyBanner").classList.remove("visible");
  document.getElementById("sessionFlow").classList.add("active");
  document.getElementById("dockNewBtn").classList.add("visible");
  document.getElementById("activeQuestion").textContent = prompt;

  document.getElementById("chainVizSection").style.display = "block";
  chainViz?.reset();

  const answerEl = document.getElementById("decisionAnswer");
  answerEl.classList.remove("visible");
  answerEl.innerHTML = "";

  resetProcessVisualizer();
  input.value = "";
  autoResizeTextarea(input);
  window.scrollTo({ top: 0, behavior: "smooth" });

  runStartTime = Date.now();
  clearInterval(currentRunTimer);
  currentRunTimer = setInterval(() => {
    const sec = ((Date.now() - runStartTime) / 1000).toFixed(1);
    document.getElementById("processMeta").textContent = t("session.processRunningMeta", { sec });
  }, 200);

  let completedNormally = false;

  try {
    const resp = await fetch("/api/decide/stream", {
      method: "POST",
      headers: { "Content-Type": "application/json" },
      credentials: "same-origin",
      body: JSON.stringify({ prompt, locale: getLocale() }),
    });

    if (resp.status === 401) {
      input.value = prompt;
      autoResizeTextarea(input);
      isRunning = false;
      clearInterval(currentRunTimer);
      resetSession();
      input.value = prompt;
      autoResizeTextarea(input);
      authBilling?.openAuthModal({
        pendingAction: () => runDecision(),
        reasonMessage: t("auth.authRequired"),
      });
      return;
    }

    if (resp.status === 402) {
      input.value = prompt;
      autoResizeTextarea(input);
      isRunning = false;
      clearInterval(currentRunTimer);
      resetSession();
      input.value = prompt;
      autoResizeTextarea(input);
      authBilling?.openBillingModal({ quotaExceeded: true });
      return;
    }

    if (resp.status === 429) {
      throw new Error(t("billing.concurrencyError"));
    }

    if (!resp.ok || !resp.body) {
      const errData = await resp.json().catch(() => ({}));
      throw new Error(errData.detail || `HTTP ${resp.status}`);
    }

    const reader = resp.body.getReader();
    const decoder = new TextDecoder("utf-8");
    let buffer = "";

    while (true) {
      const { value, done } = await reader.read();
      if (done) break;
      buffer += decoder.decode(value, { stream: true });
      const parts = buffer.split("\n\n");
      buffer = parts.pop() || "";

      for (const part of parts) {
        const line = part.split("\n").find((l) => l.startsWith("data: "));
        if (!line) continue;
        let ev;
        try {
          ev = JSON.parse(line.slice(6));
        } catch (_) {
          continue;
        }

        if (ev.type === "status") {
          setStageState("understand", "active");
          let modeNice = ev.engine || "";
          if (!modeNice || /nanobot/i.test(modeNice)) {
            modeNice =
              ev.mode === "antigravity_cli"
                ? "Antigravity CLI"
                : ev.mode === "nanobot_llm"
                  ? t("answer.engineCloud")
                  : t("answer.engineDemo");
          }
          appendStepBlock({
            id: "step-status",
            title: t("steps.engineInit"),
            badge: modeNice,
            state: "done",
            bodyHtml: `<p class="step-block-text">${escapeHtml(ev.message || t("steps.engineConnected"))}</p>`,
          });
        } else if (ev.type === "stage" || ev.type === "progress") {
          handleStageOrProgressEvent(ev);
        } else if (ev.type === "reasoning") {
          const rStage = mapStageKey(ev.stage) || "understand";
          setStageState(rStage, "active");
          appendReasoningDelta(ev.delta || ev.message || "");
        } else if (ev.type === "tool_started") {
          finalizeReasoningBlock();
          const stageKey = mapStageKey(ev.stage, ev.name);
          if (stageKey) setStageState(stageKey, "active");

          if (ev.name === "weighted_decision_matrix") {
            renderMatrixStarted(ev.arguments, ev.summary);
          } else if (ev.name === "risk_roi_evaluator") {
            renderRiskStarted(ev.arguments, ev.summary);
          } else if (ev.name === "save_decision_record") {
            renderSaveStarted(ev.arguments, ev.summary);
          } else {
            appendStepBlock({
              id: `step-tool-${ev.name}`,
              title: ev.label || ev.title || t("steps.toolRunning", { name: ev.name }),
              badge: t("stages.active"),
              badgeAccent: true,
              state: "active",
              bodyHtml: `<p class="step-block-text">${escapeHtml(ev.summary || t("steps.toolRunningSummary"))}</p>`,
            });
          }
        } else if (ev.type === "tool_completed") {
          const stageKey = mapStageKey(ev.stage, ev.name);
          if (stageKey) setStageState(stageKey, "done");

          if (ev.name === "weighted_decision_matrix") {
            renderMatrixCompleted(ev.result, ev.summary);
          } else if (ev.name === "risk_roi_evaluator") {
            renderRiskCompleted(ev.result, ev.summary);
          } else if (ev.name === "save_decision_record") {
            renderSaveCompleted(ev.result, ev.summary);
          } else {
            appendStepBlock({
              id: `step-tool-${ev.name}`,
              title: ev.label || ev.title || t("steps.toolDone", { name: ev.name }),
              badge: t("stages.done"),
              state: "done",
              bodyHtml: `<p class="step-block-text">${escapeHtml(ev.summary || t("steps.toolDoneSummary"))}</p>`,
            });
          }
        } else if (ev.type === "tool_failed") {
          appendStepBlock({
            title: t("steps.toolFailed", { name: ev.name || "tool" }),
            badge: t("steps.fallback"),
            state: "warn",
            bodyHtml: `<p class="step-block-text">${escapeHtml(ev.error || t("steps.toolFailedSummary"))}</p>`,
          });
        } else if (ev.type === "error") {
          appendStepBlock({
            title: t("steps.engineNotice"),
            badge: t("steps.handled"),
            state: "warn",
            bodyHtml: `<p class="step-block-text">${escapeHtml(ev.message || t("steps.engineErrorFallback"))}</p>`,
          });
        } else if (ev.type === "completed") {
          completedNormally = true;
          finalizeReasoningBlock();
          STAGES.forEach((key) => setStageState(key, "done"));
          const elapsed = ((Date.now() - runStartTime) / 1000).toFixed(1);
          const toolsCount = (ev.tools_used || []).length;
          document.getElementById("processDot").className = "process-dot done";
          document.getElementById("processTitle").textContent = t("session.processDone");
          document.getElementById("processMeta").textContent = t("session.processDoneMeta", {
            count: toolsCount,
            sec: elapsed,
          });
          setProcessCollapsed(true);

          const decisionObj = ev.decision || null;
          activeDecisionPayload = decisionObj;
          activeRawText = ev.raw_text || "";
          activeDecisionMeta = { mode: ev.mode, engine: ev.engine };

          const chainData =
            (decisionObj && decisionObj.decision_chain) ||
            ev.decision_chain ||
            buildFallbackChain(decisionObj);
          chainViz?.setChain(chainData, decisionObj);

          renderDecisionAnswer(decisionObj, ev.raw_text, activeDecisionMeta);

          if (ev.quota) {
            authBilling?.applyStreamQuota(ev.quota);
          } else {
            authBilling?.refreshUsage();
          }
          loadHistory();
        }
      }
    }

    if (!completedNormally) {
      document.getElementById("processDot").className = "process-dot error";
      document.getElementById("processTitle").textContent = t("session.processEnded");
    }
  } catch (err) {
    document.getElementById("processDot").className = "process-dot error";
    document.getElementById("processTitle").textContent = t("session.processError");
    appendStepBlock({
      title: t("steps.connectionError"),
      badge: t("steps.errorBadge"),
      state: "warn",
      bodyHtml: `<p class="step-block-text">${escapeHtml(err.message || String(err))}</p>`,
    });
  } finally {
    clearInterval(currentRunTimer);
    isRunning = false;
    btn.disabled = false;
    btn.textContent = t("dock.runBtn");
    document.getElementById("dockStatusHint").textContent = "";
  }
}

/* Locale Switcher Wiring */
function initLocaleSwitcher() {
  const initial = detectInitialLocale();
  setLocale(initial, { persist: false, apply: true });

  const select = document.getElementById("localeSelect");
  if (select) {
    select.innerHTML = SUPPORTED_LOCALES.map(
      (loc) => `<option value="${escapeHtml(loc)}">${escapeHtml(LOCALE_LABELS[loc] || loc)}</option>`
    ).join("");
    select.value = getLocale();
    select.addEventListener("change", (e) => {
      setLocale(e.target.value);
    });
  }

  onLocaleChange(() => {
    if (select) select.value = getLocale();
    applyTranslations(document);
    renderStatusBadge();
    refreshStageTagsForLocale();
    authBilling?.renderAll();
    chainViz?.refreshLabels();
    if (historyItemsCache.length || document.getElementById("historyDrawer")?.classList.contains("open")) {
      renderHistoryList();
    }
    if (activeDecisionPayload || activeRawText) {
      renderDecisionAnswer(activeDecisionPayload, activeRawText, activeDecisionMeta);
    }
    if (activeHistoryItem) {
      document.getElementById("historyBannerText").textContent = t("session.historyBannerMeta", {
        date: activeHistoryItem.created_at || "",
        id: activeHistoryItem.id || "",
      });
    }
  });
}

/* Bootstrap */
async function bootstrap() {
  initLocaleSwitcher();

  const chainRoot = document.getElementById("chainVizSection");
  if (chainRoot) {
    chainViz = new DecisionChainViz(chainRoot);
  }

  authBilling = new AuthBillingController({
    onBeforeOpenModal: (kind) => closeAllModals(kind),
    onToast: (msg, tone) => showToast(msg, tone),
    onAuthChanged: async () => {
      await loadHistory();
    },
  });

  // Wire top-bar & workspace controls
  document.getElementById("wordmarkBtn")?.addEventListener("click", resetSession);
  document.getElementById("dockNewBtn")?.addEventListener("click", resetSession);
  document.getElementById("sessionNewBtn")?.addEventListener("click", resetSession);
  document.getElementById("runBtn")?.addEventListener("click", runDecision);
  document.getElementById("processToggleBtn")?.addEventListener("click", toggleProcessDetails);
  document.getElementById("rerunHistoryBtn")?.addEventListener("click", rerunHistoryPrompt);

  // Sample buttons
  document.querySelectorAll(".suggestion-btn[data-sample-key]").forEach((btn) => {
    btn.addEventListener("click", () => {
      const key = btn.getAttribute("data-sample-key");
      useSample(t(key));
    });
  });

  // History drawer controls
  document.getElementById("historyTrigger")?.addEventListener("click", openHistoryDrawer);
  document.getElementById("historyCloseBtn")?.addEventListener("click", () => closeHistoryDrawer());
  document.getElementById("historyRefreshBtn")?.addEventListener("click", loadHistory);
  document.getElementById("historyClearBtn")?.addEventListener("click", clearAllHistory);
  document.getElementById("historyDrawer")?.addEventListener("click", (e) => {
    if (e.target === document.getElementById("historyDrawer")) closeHistoryDrawer();
  });

  // Config modal controls
  document.getElementById("configTrigger")?.addEventListener("click", openConfigModal);
  document.getElementById("configCloseBtn")?.addEventListener("click", () => closeConfigModal());
  document.getElementById("configCancelBtn")?.addEventListener("click", () => closeConfigModal());
  document.getElementById("configSaveBtn")?.addEventListener("click", saveConfig);
  document.getElementById("cfgProvider")?.addEventListener("change", onProviderChange);
  document.getElementById("cfgAgyModel")?.addEventListener("change", (e) => {
    const modelInput = document.getElementById("cfgModel");
    if (modelInput) modelInput.value = e.target.value;
  });
  document.getElementById("configModal")?.addEventListener("click", (e) => {
    if (e.target === document.getElementById("configModal")) closeConfigModal();
  });

  // Auth & Billing modal controls
  document.getElementById("authTriggerBtn")?.addEventListener("click", () => authBilling.openAuthModal());
  document.getElementById("authCloseBtn")?.addEventListener("click", () => authBilling.closeAuthModal());
  document.getElementById("sandboxLoginBtn")?.addEventListener("click", () => authBilling.performSandboxLogin());
  document.getElementById("authModal")?.addEventListener("click", (e) => {
    if (e.target === document.getElementById("authModal")) authBilling.closeAuthModal();
  });

  document.getElementById("quotaBadge")?.addEventListener("click", () => authBilling.openBillingModal());
  document.getElementById("accountTriggerBtn")?.addEventListener("click", () => authBilling.openBillingModal());
  document.getElementById("billingCloseBtn")?.addEventListener("click", () => authBilling.closeBillingModal());
  document.getElementById("billingModal")?.addEventListener("click", (e) => {
    if (e.target === document.getElementById("billingModal")) authBilling.closeBillingModal();
  });
  document.getElementById("sandboxCardForm")?.addEventListener("submit", (e) => authBilling.submitSandboxCard(e));
  document.getElementById("sandboxCardBackBtn")?.addEventListener("click", () => authBilling.cancelSandboxCardForm());

  // Prompt input auto-resize & shortcuts
  const promptInput = document.getElementById("promptInput");
  if (promptInput) {
    promptInput.addEventListener("input", () => autoResizeTextarea(promptInput));
    promptInput.addEventListener("keydown", (e) => {
      if ((e.ctrlKey || e.metaKey) && e.key === "Enter") {
        e.preventDefault();
        runDecision();
      }
    });
  }

  document.addEventListener("keydown", (e) => {
    if (e.key === "Escape") {
      closeHistoryDrawer();
      closeConfigModal();
      authBilling?.closeAuthModal();
      authBilling?.closeBillingModal();
    }
  });

  await Promise.all([authBilling.init(), loadStatus()]);
  await loadHistory();
}

if (document.readyState === "loading") {
  document.addEventListener("DOMContentLoaded", bootstrap);
} else {
  bootstrap();
}
