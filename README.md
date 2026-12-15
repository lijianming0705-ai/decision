# Decision

**Turn complex choices into quantified clarity.**

**Decision** is a production-ready AI decision workbench powered by FastAPI, SQLite (WAL), Google OAuth 2.0, Stripe subscription token billing, 5-language internationalization (`en`, `ja`, `ko`, `zh-CN`, `zh-TW`), and an interactive **Decision-Chain** DAG visualization.

---

## Key Capabilities

1. **Quantified Decision Agent (`decision_agent.py`)**
   - Built on **HKUDS/nanobot (`nanobot-ai`)** with support for **Antigravity CLI (`-gy` / `gemini-4-neon-high`)** and cloud/local LLM providers (DeepSeek, OpenAI, OpenRouter, DashScope, Ollama), plus an automatic **Decision Local Engine (Demo)** fallback.
   - Orchestrates `weighted_decision_matrix`, `risk_roi_evaluator`, and `save_decision_record` tools and produces a 4-tier `decision_chain` DAG (`understand` -> `branch_*` -> `risk_roi` -> `outcome`).
2. **5-Language Internationalization**
   - Full UI and backend decision localization across **English (`en`)**, **Japanese (`ja`)**, **Korean (`ko`)**, **Simplified Chinese (`zh-CN`)**, and **Traditional Chinese (`zh-TW`)**, with automatic browser locale detection and runtime switching.
3. **Google OAuth 2.0 Authentication & User Persistence (`auth.py`, `db.py`)**
   - PKCE (`S256`) + atomic single-use `state` CSRF protection, strict same-origin `redirect_to` validation, verified Google profile persistence (`is_sandbox=0`), and `HttpOnly; SameSite=Lax` HMAC-signed session cookies stored in SQLite (`workspace/decision.db`).
   - Automatically defaults to **Google OAuth Sandbox Mode** when `GOOGLE_CLIENT_ID` / `GOOGLE_CLIENT_SECRET` are omitted, and disables sandbox endpoints whenever live Google OAuth is active.
4. **Subscription Token Billing & Stripe Checkout (`billing.py`)**
   - Monthly plans: **Free** (25,000 tokens), **Pro** ($19/mo, 500,000 tokens), **Team** ($49/mo, 2,500,000 tokens).
   - Accurate token metering (`input_tokens`, `output_tokens`, `total_tokens`) with `tiktoken` (`cl100k_base`) fallback, atomic `BEGIN IMMEDIATE` quota enforcement (`402 QUOTA_EXCEEDED`), Stripe Checkout sessions, and idempotent HMAC-SHA256 webhook processing (`POST /api/billing/webhook`).
   - Automatically defaults to **Stripe Sandbox Mode** with an interactive test-card checkout flow when `STRIPE_SECRET_KEY` is omitted.

---

## Quick Start (Sandbox / Local)

```powershell
cd C:\Users\admin\Desktop\nanobot-decision-workbench
.venv\Scripts\python.exe app.py -gy --model gemini-4-neon-high
```

Or double-click `start.bat`, then open `http://127.0.0.1:8765`.

---

## Production Deployment Configuration

Copy `.env.example` to `.env` and configure the environment variables below:

### Environment Variables

| Variable | Default / Sandbox | Production Description |
|---|---|---|
| `AUTH_MODE` | `auto` | `auto` (live when `GOOGLE_CLIENT_ID` & `GOOGLE_CLIENT_SECRET` are set), `sandbox`, or `google` |
| `AUTH_SECRET` | Auto-persisted in `workspace/.auth_secret` | 32+ char secret for HMAC-signed session cookies |
| `GOOGLE_CLIENT_ID` | `""` | Google Cloud OAuth 2.0 Web Client ID |
| `GOOGLE_CLIENT_SECRET` | `""` | Google Cloud OAuth 2.0 Client Secret |
| `GOOGLE_REDIRECT_URI` | Auto-derived `/api/auth/google/callback` | Registered Google OAuth redirect URI (e.g. `https://decision.example.com/api/auth/google/callback`) |
| `ALLOW_CUSTOM_AGY_BINARY` | `false` | Keep `false` in production to reject arbitrary `agy_binary` overrides in `POST /api/config` |
| `STRIPE_MODE` | `auto` | `auto` (live when `STRIPE_SECRET_KEY` is set), `sandbox`, or `live` |
| `STRIPE_SECRET_KEY` | `""` | Stripe secret key (`sk_live_...` or `sk_test_...`) |
| `STRIPE_PUBLISHABLE_KEY` | `pk_test_sandbox_decision` | Stripe publishable key (`pk_live_...` or `pk_test_...`) |
| `STRIPE_WEBHOOK_SECRET` | `whsec_test_sandbox_secret` | Stripe webhook endpoint signing secret (`whsec_...`) |
| `STRIPE_PRICE_ID_PRO` | `price_pro_monthly_sandbox` | Stripe recurring Price ID for Pro ($19/mo) |
| `STRIPE_PRICE_ID_TEAM` | `price_team_monthly_sandbox` | Stripe recurring Price ID for Team ($49/mo) |
| `DECISION_DB_PATH` | `workspace/decision.db` | SQLite database file path |
| `GEMINI_API_KEY` | `""` | Optional Gemini API key for CLI logo regeneration |

### Google Cloud OAuth Setup
1. Create an **OAuth 2.0 Client ID** (Web application) in Google Cloud Console.
2. Add your Authorized Redirect URI: `https://<your-domain>/api/auth/google/callback` (or `http://127.0.0.1:8765/api/auth/google/callback` for local testing).
3. Set `GOOGLE_CLIENT_ID`, `GOOGLE_CLIENT_SECRET`, and a strong `AUTH_SECRET` in `.env`. Once both Google credentials are set (`AUTH_MODE=auto`), sandbox sign-in is automatically disabled.

### Stripe Setup
1. Create recurring monthly Products/Prices for **Pro** ($19/mo) and **Team** ($49/mo) in the Stripe Dashboard.
2. Configure a Stripe Webhook pointing to `https://<your-domain>/api/billing/webhook` subscribing to:
   - `checkout.session.completed`
   - `customer.subscription.updated`
   - `customer.subscription.deleted`
   - `invoice.payment_failed`
   - `invoice.payment_succeeded`
3. Set `STRIPE_SECRET_KEY`, `STRIPE_PUBLISHABLE_KEY`, `STRIPE_WEBHOOK_SECRET`, `STRIPE_PRICE_ID_PRO`, and `STRIPE_PRICE_ID_TEAM` in `.env`.
