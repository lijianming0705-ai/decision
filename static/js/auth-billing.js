import { t, getLocale } from "./i18n.js";

function escapeHtml(str) {
  return String(str == null ? "" : str)
    .replace(/&/g, "&amp;")
    .replace(/</g, "&lt;")
    .replace(/>/g, "&gt;")
    .replace(/"/g, "&quot;");
}

function formatNumber(n) {
  const num = Number(n);
  if (!Number.isFinite(num)) return "0";
  return num.toLocaleString("en-US");
}

function formatPriceUsd(cents) {
  const num = Number(cents || 0);
  if (num <= 0) return "$0";
  return `$${(num / 100).toFixed(num % 100 === 0 ? 0 : 2)}`;
}

const FALLBACK_PLANS = [
  { id: "free", name: "Free", price_cents: 0, monthly_token_quota: 25000 },
  { id: "pro", name: "Pro", price_cents: 1900, monthly_token_quota: 500000 },
  { id: "team", name: "Team", price_cents: 4900, monthly_token_quota: 2500000 },
];

export class AuthBillingController {
  constructor({ onAuthChanged = null, onBeforeOpenModal = null, onToast = null } = {}) {
    this.onAuthChanged = onAuthChanged;
    this.onBeforeOpenModal = onBeforeOpenModal;
    this.onToast = onToast;

    this.state = {
      loaded: false,
      authenticated: false,
      auth_mode: "google",
      google_auth_enabled: true,
      sandbox_available: false,
      stripe_mode: "sandbox",
      user: null,
      subscription: null,
      usage: null,
      plans: FALLBACK_PLANS,
    };

    this.pendingAction = null;
    this.pendingCheckoutSession = null;
    this.lastTriggerEl = null;
    this.quotaExceededFlag = false;
  }

  isAuthenticated() {
    return Boolean(this.state.authenticated && this.state.user);
  }

  getQuotaSummary() {
    const sub = this.state.subscription || {};
    const usage = this.state.usage || {};
    const quota = Number(usage.monthly_token_quota ?? sub.monthly_token_quota ?? 25000);
    const used = Number(usage.used_tokens ?? 0);
    const remaining = Number(usage.remaining_tokens ?? Math.max(0, quota - used));
    const planId = sub.plan_id || usage.plan_id || "free";
    return {
      planId,
      planName: this._planLabel(planId),
      quota,
      used,
      remaining,
      status: sub.status || "active",
      cancelAtPeriodEnd: Boolean(sub.cancel_at_period_end),
      periodKey: usage.period_key || "",
    };
  }

  _planLabel(planId) {
    const found = (this.state.plans || []).find((p) => (p.plan_id || p.id) === planId);
    if (found && found.name) return found.name;
    if (planId === "pro") return "Pro";
    if (planId === "team") return "Team";
    return "Free";
  }

  async init() {
    const urlParams = this._consumeUrlFeedbackParams();
    await Promise.all([this.refreshAuth(), this.loadPlans()]);

    if (urlParams.checkout === "success") {
      await this.refreshUsage();
      this._emitToast(t("billing.checkoutSuccess"), "success");
    } else if (urlParams.checkout === "cancel") {
      this._emitToast(t("billing.checkoutCanceled"), "info");
    }
    if (urlParams.authError) {
      this._emitToast(t("auth.authErrorPrefix", { error: urlParams.authError }), "error");
    }
    this.renderAll();
    if (this.state.auth_mode === "google" && !this.isAuthenticated()) {
      this.openAuthModal({ reasonMessage: t("auth.authRequired") });
    }
  }

  _consumeUrlFeedbackParams() {
    if (typeof window === "undefined" || !window.location) {
      return { checkout: null, authError: null };
    }
    const url = new URL(window.location.href);
    const checkout = url.searchParams.get("checkout");
    const authError = url.searchParams.get("auth_error");
    const hasSessionId = url.searchParams.has("session_id");

    if (checkout || authError || hasSessionId) {
      url.searchParams.delete("checkout");
      url.searchParams.delete("session_id");
      url.searchParams.delete("auth_error");
      const cleanPath = `${url.pathname}${url.search}${url.hash}`;
      window.history.replaceState({}, document.title, cleanPath || "/");
    }
    return { checkout, authError };
  }

  _emitToast(message, tone = "info") {
    if (typeof this.onToast === "function") {
      this.onToast(message, tone);
    }
  }

  async refreshAuth() {
    try {
      const res = await fetch("/api/auth/me", { credentials: "same-origin" });
      if (!res.ok) throw new Error(`HTTP ${res.status}`);
      const data = await res.json();
      this.state.loaded = true;
      this.state.authenticated = Boolean(data.authenticated);
      this.state.auth_mode = data.auth_mode || "disabled";
      this.state.google_auth_enabled =
        data.google_auth_enabled !== undefined
          ? Boolean(data.google_auth_enabled)
          : this.state.auth_mode !== "disabled";
      this.state.sandbox_available = Boolean(data.sandbox_available);
      this.state.user = data.user || null;
      this.state.subscription = data.subscription || null;
      this.state.usage = data.usage || null;
    } catch (_) {
      this.state.loaded = true;
    }
    this.renderTopbarAndLanding();
    if (typeof this.onAuthChanged === "function") {
      this.onAuthChanged(this.state);
    }
    return this.state;
  }

  async refreshUsage() {
    if (!this.isAuthenticated()) return null;
    try {
      const res = await fetch("/api/usage", { credentials: "same-origin" });
      if (!res.ok) return null;
      const data = await res.json();
      this.state.usage = {
        period_key: data.period_key,
        used_tokens: data.used_tokens,
        monthly_token_quota: data.monthly_token_quota,
        remaining_tokens: data.remaining_tokens,
        plan_id: data.plan_id,
        status: data.status,
      };
      if (this.state.subscription) {
        this.state.subscription.plan_id = data.plan_id || this.state.subscription.plan_id;
        this.state.subscription.status = data.status || this.state.subscription.status;
        this.state.subscription.monthly_token_quota =
          data.monthly_token_quota ?? this.state.subscription.monthly_token_quota;
      }
      this.renderTopbarAndLanding();
      if (document.getElementById("billingModal")?.classList.contains("open")) {
        this.renderBillingModal();
      }
      return data;
    } catch (_) {
      return null;
    }
  }

  applyStreamQuota(quotaObj) {
    if (!quotaObj || typeof quotaObj !== "object") return;
    if (!this.state.usage) this.state.usage = {};
    if (quotaObj.used_tokens != null) this.state.usage.used_tokens = quotaObj.used_tokens;
    if (quotaObj.monthly_token_quota != null) {
      this.state.usage.monthly_token_quota = quotaObj.monthly_token_quota;
    }
    if (quotaObj.remaining_tokens != null) {
      this.state.usage.remaining_tokens = quotaObj.remaining_tokens;
    }
    if (quotaObj.plan_id) {
      this.state.usage.plan_id = quotaObj.plan_id;
      if (this.state.subscription) this.state.subscription.plan_id = quotaObj.plan_id;
    }
    this.renderTopbarAndLanding();
  }

  async loadPlans() {
    try {
      const res = await fetch("/api/billing/plans", { credentials: "same-origin" });
      if (!res.ok) return;
      const data = await res.json();
      this.state.stripe_mode = data.stripe_mode || "sandbox";
      if (Array.isArray(data.plans) && data.plans.length) {
        this.state.plans = data.plans.map((p) => ({
          ...p,
          id: p.id || p.plan_id,
          plan_id: p.plan_id || p.id,
        }));
      }
    } catch (_) {
      // keep fallback plans
    }
  }

  renderAll() {
    this.renderTopbarAndLanding();
    if (document.getElementById("authModal")?.classList.contains("open")) {
      this.renderAuthModal();
    }
    if (document.getElementById("billingModal")?.classList.contains("open")) {
      this.renderBillingModal();
    }
  }

  renderTopbarAndLanding() {
    const quotaBtn = document.getElementById("quotaBadge");
    const authBtn = document.getElementById("authTriggerBtn");
    const accountBtn = document.getElementById("accountTriggerBtn");
    const landingBar = document.getElementById("landingQuotaBar");

    const authed = this.isAuthenticated();
    const authDisabled = this.state.auth_mode === "disabled" || !this.state.google_auth_enabled;
    const user = this.state.user;
    const q = this.getQuotaSummary();

    if (authed && user) {
      if (authBtn) authBtn.style.display = "none";
      if (accountBtn) {
        if (authDisabled) {
          accountBtn.style.display = "none";
        } else {
          accountBtn.style.display = "inline-flex";
          const avatarEl = document.getElementById("accountAvatar");
          const nameEl = document.getElementById("accountName");
          if (nameEl) nameEl.textContent = user.name || user.email || "User";
          if (avatarEl) {
            if (user.avatar_url) {
              avatarEl.innerHTML = `<img src="${escapeHtml(user.avatar_url)}" alt="" width="20" height="20" />`;
            } else {
              const initial = (user.name || user.email || "D").trim().charAt(0).toUpperCase();
              avatarEl.textContent = initial;
            }
          }
        }
      }
      if (quotaBtn) {
        quotaBtn.style.display = "inline-flex";
        const planTag = quotaBtn.querySelector(".quota-plan-tag");
        const valTag = quotaBtn.querySelector(".quota-val-tag");
        if (planTag) planTag.textContent = q.planName;
        if (valTag) {
          valTag.textContent = t("nav.quotaRemaining", { remaining: formatNumber(q.remaining) });
        }
      }
      if (landingBar) {
        landingBar.innerHTML = `
          <span>${escapeHtml(
            t("landing.ctaSignedIn", {
              plan: q.planName,
              remaining: formatNumber(q.remaining),
              quota: formatNumber(q.quota),
            })
          )}</span>
          <button type="button" class="btn-link" id="landingManagePlanBtn">${escapeHtml(
            t("landing.managePlanLink")
          )}</button>
        `;
        document
          .getElementById("landingManagePlanBtn")
          ?.addEventListener("click", () => this.openBillingModal());
      }
    } else {
      if (authBtn) authBtn.style.display = authDisabled ? "none" : "inline-flex";
      if (accountBtn) accountBtn.style.display = "none";
      if (quotaBtn) quotaBtn.style.display = "none";
      if (landingBar) {
        if (authDisabled) {
          landingBar.innerHTML = "";
        } else {
          landingBar.innerHTML = `
            <span>${escapeHtml(t("landing.ctaSignedOut"))}</span>
            <button type="button" class="btn-link" id="landingSignInBtn">${escapeHtml(
              t("nav.signIn")
            )}</button>
          `;
          document
            .getElementById("landingSignInBtn")
            ?.addEventListener("click", () => this.openAuthModal());
        }
      }
    }
  }

  openAuthModal({ pendingAction = null, reasonMessage = "" } = {}) {
    if (this.state.auth_mode === "disabled" || !this.state.google_auth_enabled) {
      return;
    }
    if (typeof this.onBeforeOpenModal === "function") {
      this.onBeforeOpenModal("auth");
    }
    this.lastTriggerEl = document.activeElement;
    if (pendingAction) {
      this.pendingAction = pendingAction;
    }

    this.renderAuthModal(reasonMessage);
    const modal = document.getElementById("authModal");
    if (modal) {
      modal.classList.add("open");
      const firstBtn = modal.querySelector("a.btn-primary, button.btn-primary, #sandboxLoginBtn");
      if (firstBtn) firstBtn.focus();
    }
  }

  closeAuthModal(restoreFocus = true) {
    const modal = document.getElementById("authModal");
    if (!modal || !modal.classList.contains("open")) return;
    modal.classList.remove("open");
    if (restoreFocus && this.lastTriggerEl && typeof this.lastTriggerEl.focus === "function") {
      this.lastTriggerEl.focus();
    }
  }

  renderAuthModal(reasonMessage = "") {
    const googleLink = document.getElementById("googleOAuthLink");
    if (googleLink) {
      const redirectTo = window.location.pathname || "/";
      googleLink.setAttribute(
        "href",
        `/api/auth/google/login?redirect_to=${encodeURIComponent(redirectTo)}`
      );
    }

    const sandboxSection = document.getElementById("sandboxAuthSection");
    if (sandboxSection) {
      sandboxSection.style.display = this.state.sandbox_available ? "flex" : "none";
    }

    const noticeEl = document.getElementById("authPendingNotice");
    if (noticeEl) {
      const msg = reasonMessage || (this.pendingAction ? t("auth.pendingNotice") : "");
      noticeEl.textContent = msg;
      noticeEl.style.display = msg ? "block" : "none";
    }

    const errEl = document.getElementById("authErrorBanner");
    if (errEl) {
      errEl.style.display = "none";
      errEl.textContent = "";
    }
  }

  async performSandboxLogin() {
    const btn = document.getElementById("sandboxLoginBtn");
    const errEl = document.getElementById("authErrorBanner");
    const nameInput = document.getElementById("sandboxNameInput");
    const emailInput = document.getElementById("sandboxEmailInput");

    if (btn) btn.disabled = true;
    if (errEl) {
      errEl.style.display = "none";
      errEl.textContent = "";
    }

    try {
      const payload = {};
      if (nameInput && nameInput.value.trim()) payload.name = nameInput.value.trim();
      if (emailInput && emailInput.value.trim()) payload.email = emailInput.value.trim();

      const res = await fetch("/api/auth/sandbox/login", {
        method: "POST",
        headers: { "Content-Type": "application/json" },
        credentials: "same-origin",
        body: JSON.stringify(payload),
      });

      const data = await res.json().catch(() => ({}));
      if (!res.ok) {
        throw new Error(data.detail || t("auth.loginError"));
      }

      this.state.authenticated = true;
      this.state.user = data.user || null;
      this.state.subscription = data.subscription || null;
      this.state.usage = data.usage || null;

      this.closeAuthModal(false);
      this.renderTopbarAndLanding();

      if (typeof this.onAuthChanged === "function") {
        await this.onAuthChanged(this.state);
      }

      const pending = this.pendingAction;
      this.pendingAction = null;
      if (typeof pending === "function") {
        await pending();
      }
    } catch (err) {
      if (errEl) {
        errEl.textContent = err.message || t("auth.loginError");
        errEl.style.display = "block";
      }
    } finally {
      if (btn) btn.disabled = false;
    }
  }

  async logout() {
    try {
      await fetch("/api/auth/logout", {
        method: "POST",
        credentials: "same-origin",
      });
    } catch (_) {
      // ignore
    }
    this.state.authenticated = false;
    this.state.user = null;
    this.state.subscription = null;
    this.state.usage = null;
    this.pendingAction = null;
    this.closeBillingModal(false);
    this.renderTopbarAndLanding();
    if (typeof this.onAuthChanged === "function") {
      await this.onAuthChanged(this.state);
    }
  }

  async openBillingModal({ quotaExceeded = false } = {}) {
    if (!this.isAuthenticated()) {
      this.openAuthModal({
        reasonMessage: t("auth.authRequired"),
      });
      return;
    }

    if (typeof this.onBeforeOpenModal === "function") {
      this.onBeforeOpenModal("billing");
    }
    this.lastTriggerEl = document.activeElement;
    this.quotaExceededFlag = quotaExceeded;
    this.pendingCheckoutSession = null;

    await Promise.all([this.refreshUsage(), this.loadPlans()]);
    this.renderBillingModal();

    const modal = document.getElementById("billingModal");
    if (modal) {
      modal.classList.add("open");
      const closeBtn = document.getElementById("billingCloseBtn");
      if (closeBtn) closeBtn.focus();
    }
  }

  closeBillingModal(restoreFocus = true) {
    const modal = document.getElementById("billingModal");
    if (!modal || !modal.classList.contains("open")) return;
    modal.classList.remove("open");
    this.pendingCheckoutSession = null;
    this.quotaExceededFlag = false;
    if (restoreFocus && this.lastTriggerEl && typeof this.lastTriggerEl.focus === "function") {
      this.lastTriggerEl.focus();
    }
  }

  renderBillingModal(feedbackMsg = "", feedbackTone = "info") {
    const quotaAlert = document.getElementById("billingQuotaAlert");
    if (quotaAlert) {
      if (this.quotaExceededFlag) {
        quotaAlert.style.display = "block";
        quotaAlert.innerHTML = `
          <strong>${escapeHtml(t("billing.quotaExceededTitle"))}</strong>
          <div>${escapeHtml(t("billing.quotaExceededDesc"))}</div>
        `;
      } else {
        quotaAlert.style.display = "none";
      }
    }

    const feedbackEl = document.getElementById("billingFeedbackBanner");
    if (feedbackEl) {
      if (feedbackMsg) {
        feedbackEl.style.display = "block";
        feedbackEl.className = `inline-banner tone-${feedbackTone}`;
        feedbackEl.textContent = feedbackMsg;
      } else {
        feedbackEl.style.display = "none";
        feedbackEl.textContent = "";
      }
    }

    // Account summary row
    const accountBox = document.getElementById("billingAccountSummary");
    const user = this.state.user;
    const authDisabled = this.state.auth_mode === "disabled" || !this.state.google_auth_enabled;
    if (accountBox && user) {
      if (authDisabled) {
        accountBox.style.display = "none";
        accountBox.innerHTML = "";
      } else {
        accountBox.style.display = "";
        accountBox.innerHTML = `
          <div class="billing-user-info">
            <span class="billing-user-name">${escapeHtml(
              t("auth.signedInAs", { name: user.name || user.email })
            )}</span>
            <span class="billing-user-email">${escapeHtml(user.email || "")}</span>
            ${user.is_sandbox ? `<span class="chain-pill">${escapeHtml(t("auth.sandboxBadge"))}</span>` : ""}
          </div>
          <button type="button" class="btn-subtle" id="billingSignOutBtn">${escapeHtml(
            t("auth.logoutBtn")
          )}</button>
        `;
        document
          .getElementById("billingSignOutBtn")
          ?.addEventListener("click", () => this.logout());
      }
    }

    // Current plan & usage bar
    const q = this.getQuotaSummary();
    const pct = q.quota > 0 ? Math.min(100, Math.round((q.used / q.quota) * 100)) : 0;
    const statusMap = {
      active: t("billing.statusActive"),
      trialing: t("billing.statusTrialing"),
      past_due: t("billing.statusPastDue"),
      canceled: t("billing.statusCanceled"),
    };
    const statusText = statusMap[q.status] || q.status;

    const usageSummaryEl = document.getElementById("billingUsageSummary");
    if (usageSummaryEl) {
      usageSummaryEl.innerHTML = `
        <div class="usage-top-row">
          <div>
            <div class="usage-kicker">${escapeHtml(t("billing.currentPlanLabel"))}</div>
            <div class="usage-plan-row">
              <span class="usage-plan-name">${escapeHtml(q.planName)}</span>
              <span class="chain-pill ${q.status === "active" ? "accent" : ""}">${escapeHtml(statusText)}</span>
              ${q.cancelAtPeriodEnd ? `<span class="chain-pill">${escapeHtml(t("billing.cancelingBadge"))}</span>` : ""}
            </div>
          </div>
          <div class="usage-period">${escapeHtml(
            t("billing.periodLabel", { period: q.periodKey || new Date().toISOString().slice(0, 7) })
          )}</div>
        </div>
        <div class="usage-meter-head">
          <span>${escapeHtml(t("billing.usageLabel"))}</span>
          <span>${escapeHtml(
            t("billing.usageTokens", { used: formatNumber(q.used), quota: formatNumber(q.quota) })
          )}</span>
        </div>
        <div class="bar-bg"><div class="bar-fill usage-bar-fill" style="width:${pct}%"></div></div>
        <div class="usage-meter-foot">
          <span>${escapeHtml(t("billing.tokensRemaining", { remaining: formatNumber(q.remaining) }))}</span>
          ${
            q.planId !== "free"
              ? `<div class="usage-cancel-actions">
                  ${
                    !q.cancelAtPeriodEnd
                      ? `<button type="button" class="btn-link" id="cancelPeriodEndBtn">${escapeHtml(
                          t("billing.cancelPlanBtn")
                        )}</button>`
                      : ""
                  }
                  ${
                    this.state.stripe_mode === "sandbox"
                      ? `<button type="button" class="btn-link" id="cancelImmediateBtn">${escapeHtml(
                          t("billing.cancelImmediateBtn")
                        )}</button>`
                      : ""
                  }
                </div>`
              : ""
          }
        </div>
      `;

      document
        .getElementById("cancelPeriodEndBtn")
        ?.addEventListener("click", () => this.cancelPlan(false));
      document
        .getElementById("cancelImmediateBtn")
        ?.addEventListener("click", () => this.cancelPlan(true));
    }

    // Plans grid vs Sandbox Card Checkout View
    const plansView = document.getElementById("billingPlansView");
    const cardView = document.getElementById("sandboxCardView");

    if (this.pendingCheckoutSession) {
      if (plansView) plansView.style.display = "none";
      if (cardView) {
        cardView.style.display = "flex";
        this._renderSandboxCardForm();
      }
      return;
    }

    if (cardView) cardView.style.display = "none";
    if (plansView) {
      plansView.style.display = "block";
      const grid = document.getElementById("billingPlansGrid");
      if (grid) {
        const featureMap = {
          free: t("billing.freeFeatures"),
          pro: t("billing.proFeatures"),
          team: t("billing.teamFeatures"),
        };
        grid.innerHTML = (this.state.plans || FALLBACK_PLANS)
          .map((plan) => {
            const pid = plan.plan_id || plan.id;
            const isCurrent = pid === q.planId;
            const price = formatPriceUsd(plan.price_cents);
            const quotaTxt = t("billing.tokensPerMonth", {
              quota: formatNumber(plan.monthly_token_quota),
            });
            let actionHtml = "";
            if (isCurrent) {
              actionHtml = `<button type="button" class="btn-secondary plan-action-btn" disabled>${escapeHtml(
                t("billing.currentBtn")
              )}</button>`;
            } else if (pid === "free") {
              actionHtml = `<span class="plan-note">${escapeHtml(t("billing.downgradeNote"))}</span>`;
            } else {
              actionHtml = `<button type="button" class="btn-primary plan-action-btn" data-upgrade-plan="${escapeHtml(
                pid
              )}">${escapeHtml(t("billing.upgradeBtn", { plan: plan.name }))}</button>`;
            }

            return `
              <div class="plan-card ${isCurrent ? "current" : ""}" data-plan-id="${escapeHtml(pid)}">
                <div class="plan-card-head">
                  <div class="plan-name">${escapeHtml(plan.name)}</div>
                  <div class="plan-price">
                    <span class="plan-price-num">${escapeHtml(price)}</span>
                    ${plan.price_cents > 0 ? `<span class="plan-price-unit">${escapeHtml(t("billing.perMonth"))}</span>` : ""}
                  </div>
                </div>
                <div class="plan-quota">${escapeHtml(quotaTxt)}</div>
                <p class="plan-desc">${escapeHtml(featureMap[pid] || plan.description || "")}</p>
                <div class="plan-card-foot">${actionHtml}</div>
              </div>
            `;
          })
          .join("");

        const upgradeBtns = grid.querySelectorAll("[data-upgrade-plan]");
        for (const btn of upgradeBtns) {
          btn.addEventListener("click", () => {
            const pid = btn.getAttribute("data-upgrade-plan");
            this.startCheckout(pid, btn);
          });
        }
      }
    }
  }

  async startCheckout(planId, triggerBtn = null) {
    if (!planId) return;
    if (triggerBtn) triggerBtn.disabled = true;

    try {
      const origin = window.location.origin;
      const langParam = `lang=${encodeURIComponent(getLocale())}`;
      const res = await fetch("/api/billing/checkout", {
        method: "POST",
        headers: { "Content-Type": "application/json" },
        credentials: "same-origin",
        body: JSON.stringify({
          plan_id: planId,
          success_url: `${origin}/?checkout=success&${langParam}`,
          cancel_url: `${origin}/?checkout=cancel&${langParam}`,
        }),
      });
      const data = await res.json().catch(() => ({}));
      if (!res.ok) {
        throw new Error(data.detail || `HTTP ${res.status}`);
      }

      if (data.mode === "live" && data.checkout_url) {
        window.location.href = data.checkout_url;
        return;
      }

      // Sandbox mode -> show interactive credit card checkout form
      const planObj =
        data.plan ||
        (this.state.plans || []).find((p) => (p.plan_id || p.id) === planId) || {
          id: planId,
          plan_id: planId,
          name: this._planLabel(planId),
          price_cents: planId === "team" ? 4900 : 1900,
        };
      this.pendingCheckoutSession = {
        session_id: data.session_id,
        plan: planObj,
      };
      this.renderBillingModal();
    } catch (err) {
      this.renderBillingModal(err.message || String(err), "error");
    } finally {
      if (triggerBtn) triggerBtn.disabled = false;
    }
  }

  _renderSandboxCardForm() {
    const sess = this.pendingCheckoutSession;
    if (!sess) return;
    const plan = sess.plan || {};
    const pid = plan.plan_id || plan.id;
    const subtitleEl = document.getElementById("sandboxCardSubtitle");
    if (subtitleEl) {
      subtitleEl.textContent = t("billing.cardFormSubtitle", {
        plan: plan.name || this._planLabel(pid),
        price: formatPriceUsd(plan.price_cents),
      });
    }
    const payBtn = document.getElementById("sandboxCardPayBtn");
    if (payBtn) {
      payBtn.textContent = t("billing.cardPayBtn", {
        plan: plan.name || this._planLabel(pid),
      });
    }
    const errEl = document.getElementById("cardFormError");
    if (errEl) {
      errEl.style.display = "none";
      errEl.textContent = "";
    }
    const cardInput = document.getElementById("cardNumberInput");
    if (cardInput) cardInput.focus();
  }

  async submitSandboxCard(e) {
    if (e) e.preventDefault();
    if (!this.pendingCheckoutSession) return;

    const cardNumber = (document.getElementById("cardNumberInput")?.value || "").replace(/\s+/g, "");
    const expMonth = Number(document.getElementById("cardExpMonthInput")?.value || 0);
    const expYear = Number(document.getElementById("cardExpYearInput")?.value || 0);
    const cvc = (document.getElementById("cardCvcInput")?.value || "").trim();

    const errEl = document.getElementById("cardFormError");
    const payBtn = document.getElementById("sandboxCardPayBtn");

    if (errEl) {
      errEl.style.display = "none";
      errEl.textContent = "";
    }

    if (!/^\d{13,19}$/.test(cardNumber) || expMonth < 1 || expMonth > 12 || expYear < 2024 || !/^\d{3,4}$/.test(cvc)) {
      if (errEl) {
        errEl.textContent = t("billing.cardInvalid");
        errEl.style.display = "block";
      }
      return;
    }

    if (payBtn) {
      payBtn.disabled = true;
      payBtn.textContent = t("billing.cardProcessing");
    }

    try {
      const res = await fetch("/api/billing/checkout/complete-sandbox", {
        method: "POST",
        headers: { "Content-Type": "application/json" },
        credentials: "same-origin",
        body: JSON.stringify({
          session_id: this.pendingCheckoutSession.session_id,
          card_number: cardNumber,
          exp_month: expMonth,
          exp_year: expYear,
          cvc,
        }),
      });

      const data = await res.json().catch(() => ({}));
      if (!res.ok) {
        const msg =
          data.code === "CARD_DECLINED" || res.status === 402
            ? t("billing.cardDeclined")
            : data.detail || t("billing.cardInvalid");
        throw new Error(msg);
      }

      this.state.subscription = data.subscription || this.state.subscription;
      this.state.usage = data.usage || this.state.usage;
      const upgradedPlan = this.pendingCheckoutSession.plan;
      this.pendingCheckoutSession = null;
      this.quotaExceededFlag = false;

      this.renderTopbarAndLanding();
      const q = this.getQuotaSummary();
      const successMsg = t("billing.upgradeSuccess", {
        plan: upgradedPlan?.name || q.planName,
        quota: formatNumber(q.quota),
      });
      this.renderBillingModal(successMsg, "success");
      this._emitToast(successMsg, "success");
    } catch (err) {
      if (errEl) {
        errEl.textContent = err.message || t("billing.cardDeclined");
        errEl.style.display = "block";
      }
      if (payBtn && this.pendingCheckoutSession) {
        const plan = this.pendingCheckoutSession.plan || {};
        payBtn.textContent = t("billing.cardPayBtn", {
          plan: plan.name || this._planLabel(plan.plan_id || plan.id),
        });
      }
    } finally {
      if (payBtn) payBtn.disabled = false;
    }
  }

  cancelSandboxCardForm() {
    this.pendingCheckoutSession = null;
    this.renderBillingModal();
  }

  async cancelPlan(immediate = false) {
    try {
      const res = await fetch("/api/billing/cancel", {
        method: "POST",
        headers: { "Content-Type": "application/json" },
        credentials: "same-origin",
        body: JSON.stringify({ immediate: Boolean(immediate) }),
      });
      const data = await res.json().catch(() => ({}));
      if (!res.ok) throw new Error(data.detail || `HTTP ${res.status}`);
      if (data.subscription) {
        this.state.subscription = data.subscription;
      } else if (data.plan_id) {
        this.state.subscription = data;
      }
      await this.refreshUsage();
      this.renderBillingModal(t("billing.cancelDone"), "info");
    } catch (err) {
      this.renderBillingModal(err.message || String(err), "error");
    }
  }
}

export default AuthBillingController;
