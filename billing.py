# -*- coding: utf-8 -*-
"""
Decision — Subscription Plans, Token Metering, Quota Enforcement & Stripe Billing (Live + Sandbox).
"""

from __future__ import annotations

import hashlib
import hmac
import json
import os
import re
import time
import uuid
from datetime import datetime, timezone
from typing import Any

import httpx
import tiktoken
from fastapi import APIRouter, Request
from pydantic import BaseModel, Field

import auth
import db

router = APIRouter(prefix="/api/billing", tags=["billing"])

STRIPE_CHECKOUT_URL = "https://api.stripe.com/v1/checkout/sessions"
STRIPE_SUBSCRIPTIONS_URL = "https://api.stripe.com/v1/subscriptions"

PLANS: dict[str, dict[str, Any]] = {
    "free": {
        "plan_id": "free",
        "name": "Free",
        "price_cents": 0,
        "monthly_token_quota": 25000,
        "description": "Starter monthly token allowance",
    },
    "pro": {
        "plan_id": "pro",
        "name": "Pro",
        "price_cents": 1900,
        "monthly_token_quota": 500000,
        "description": "High-volume decision runs & full chain export",
    },
    "team": {
        "plan_id": "team",
        "name": "Team",
        "price_cents": 4900,
        "monthly_token_quota": 2500000,
        "description": "Scale allowance for heavy multi-model workflows",
    },
}

_CL100K_ENC: tiktoken.Encoding | None = None


def _get_encoding() -> tiktoken.Encoding:
    global _CL100K_ENC
    if _CL100K_ENC is None:
        _CL100K_ENC = tiktoken.get_encoding("cl100k_base")
    return _CL100K_ENC


def count_tokens_cl100k(text: str) -> int:
    if not text:
        return 0
    return len(_get_encoding().encode(text))


def _env(key: str, default: str = "") -> str:
    return (os.environ.get(key) or default).strip()


def get_stripe_secret_key() -> str:
    return _env("STRIPE_SECRET_KEY")


def get_stripe_publishable_key() -> str:
    return _env("STRIPE_PUBLISHABLE_KEY", "pk_test_sandbox_decision")


def get_stripe_webhook_secret() -> str:
    return _env("STRIPE_WEBHOOK_SECRET", "whsec_test_sandbox_secret")


def get_stripe_mode() -> str:
    mode = _env("STRIPE_MODE", "auto").lower()
    if mode == "live":
        return "live"
    if mode == "sandbox":
        return "sandbox"
    return "live" if get_stripe_secret_key() else "sandbox"


def get_stripe_price_id(plan_id: str) -> str:
    if plan_id == "pro":
        return _env("STRIPE_PRICE_ID_PRO", "price_pro_monthly_sandbox")
    if plan_id == "team":
        return _env("STRIPE_PRICE_ID_TEAM", "price_team_monthly_sandbox")
    return ""


def resolve_plan_from_price_id(price_id: str | None) -> str | None:
    if not price_id:
        return None
    pid = price_id.strip()
    if pid in (get_stripe_price_id("pro"), "price_pro_monthly_sandbox"):
        return "pro"
    if pid in (get_stripe_price_id("team"), "price_team_monthly_sandbox"):
        return "team"
    return None


def _safe_int(val: Any) -> int:
    try:
        return max(0, int(val or 0))
    except Exception:
        return 0


def normalize_and_compute_usage(
    raw_usage: Any,
    *,
    prompt: str = "",
    tool_results: dict[str, Any] | None = None,
    response_text: str = "",
) -> dict[str, int]:
    """
    Normalize provider usage (supporting both input_tokens/output_tokens and
    prompt_tokens/completion_tokens) and fall back to tiktoken cl100k_base
    when total_tokens <= 0.
    """
    u: dict[str, Any] = raw_usage if isinstance(raw_usage, dict) else {}
    inp = _safe_int(u.get("input_tokens") if u.get("input_tokens") is not None else u.get("prompt_tokens"))
    out = _safe_int(u.get("output_tokens") if u.get("output_tokens") is not None else u.get("completion_tokens"))
    tot = _safe_int(u.get("total_tokens"))
    if tot <= 0 and (inp + out) > 0:
        tot = inp + out

    if tot <= 0:
        tools_dump = json.dumps(tool_results or {}, ensure_ascii=False) if tool_results else ""
        inp_text = f"{prompt}\n{tools_dump}".strip()
        out_text = response_text.strip() or tools_dump or prompt
        inp = max(1, count_tokens_cl100k(inp_text))
        out = max(1, count_tokens_cl100k(out_text))
        tot = inp + out

    return {
        "input_tokens": inp,
        "output_tokens": out,
        "total_tokens": tot,
    }


def check_quota(user_id: str) -> tuple[bool, dict[str, Any]]:
    usage = db.get_usage_summary(user_id)
    allowed = usage["status"] in ("active", "trialing") and usage["used_tokens"] < usage["monthly_token_quota"]
    return allowed, usage


def sign_stripe_payload(raw_body: bytes, secret: str | None = None, timestamp: int | None = None) -> str:
    sec = (secret or get_stripe_webhook_secret()).encode("utf-8")
    ts = int(time.time()) if timestamp is None else int(timestamp)
    signed = f"{ts}.".encode("utf-8") + raw_body
    sig = hmac.new(sec, signed, hashlib.sha256).hexdigest()
    return f"t={ts},v1={sig}"


def verify_stripe_signature(
    raw_body: bytes,
    sig_header: str | None,
    secret: str | None = None,
    tolerance_seconds: int = 300,
) -> None:
    if not sig_header or not sig_header.strip():
        raise db.AppError(status_code=400, detail="Missing Stripe-Signature header", code="INVALID_SIGNATURE")

    t_vals: list[str] = []
    v1_sigs: list[str] = []
    for part in sig_header.split(","):
        part = part.strip()
        if "=" not in part:
            continue
        k, v = part.split("=", 1)
        k = k.strip()
        v = v.strip()
        if k == "t":
            t_vals.append(v)
        elif k == "v1":
            v1_sigs.append(v)

    if len(t_vals) != 1 or not v1_sigs:
        raise db.AppError(status_code=400, detail="Malformed Stripe-Signature header", code="INVALID_SIGNATURE")

    try:
        ts = int(t_vals[0])
    except ValueError:
        raise db.AppError(status_code=400, detail="Invalid timestamp in Stripe-Signature", code="INVALID_SIGNATURE")

    now_ts = int(time.time())
    if abs(now_ts - ts) > tolerance_seconds:
        raise db.AppError(status_code=400, detail="Expired Stripe-Signature timestamp", code="INVALID_SIGNATURE")

    sec = (secret or get_stripe_webhook_secret()).encode("utf-8")
    signed_payload = f"{ts}.".encode("utf-8") + raw_body
    expected = hmac.new(sec, signed_payload, hashlib.sha256).hexdigest()
    if not any(hmac.compare_digest(expected, cand) for cand in v1_sigs):
        raise db.AppError(status_code=400, detail="Stripe-Signature mismatch", code="INVALID_SIGNATURE")


def _unix_to_iso(ts: Any) -> str | None:
    try:
        val = int(ts)
        if val <= 0:
            return None
        return datetime.fromtimestamp(val, tz=timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")
    except Exception:
        return None


def _locate_subscription_row(
    conn: Any,
    *,
    stripe_subscription_id: str | None = None,
    stripe_customer_id: str | None = None,
    user_id: str | None = None,
) -> dict[str, Any] | None:
    if stripe_subscription_id:
        row = conn.execute(
            "SELECT * FROM subscriptions WHERE stripe_subscription_id = ?",
            (stripe_subscription_id,),
        ).fetchone()
        if row:
            return dict(row)
    if stripe_customer_id:
        row = conn.execute(
            "SELECT * FROM subscriptions WHERE stripe_customer_id = ?",
            (stripe_customer_id,),
        ).fetchone()
        if row:
            return dict(row)
    if user_id:
        user_exists = conn.execute("SELECT id FROM users WHERE id = ?", (user_id,)).fetchone()
        if user_exists:
            return db._ensure_default_subscription_tx(conn, user_id)
    return None


def _apply_webhook_event_tx(conn: Any, event: dict[str, Any]) -> dict[str, Any]:
    stripe_event_id = str(event.get("id") or "").strip()
    if not stripe_event_id:
        raise db.AppError(status_code=400, detail="Webhook event missing id", code="INVALID_EVENT")

    existing = conn.execute(
        "SELECT id FROM billing_events WHERE stripe_event_id = ?",
        (stripe_event_id,),
    ).fetchone()
    if existing:
        return {"ok": True, "duplicate": True, "event_id": stripe_event_id}

    event_type = str(event.get("type") or "").strip()
    obj = (event.get("data") or {}).get("object") or {}
    now_iso = db.utc_now_iso()
    p_start, p_end = db.current_month_bounds()
    target_user_id: str | None = None

    if event_type == "checkout.session.completed":
        meta = obj.get("metadata") or {}
        uid = str(meta.get("user_id") or obj.get("client_reference_id") or "").strip() or None
        plan_id = str(meta.get("plan_id") or "").strip().lower()
        if plan_id not in PLANS:
            plan_id = resolve_plan_from_price_id(meta.get("price_id")) or "pro"
        sub_row = _locate_subscription_row(
            conn,
            stripe_subscription_id=obj.get("subscription"),
            stripe_customer_id=obj.get("customer"),
            user_id=uid,
        )
        if sub_row:
            target_user_id = sub_row["user_id"]
            plan = PLANS[plan_id]
            conn.execute(
                """
                UPDATE subscriptions
                SET plan_id = ?,
                    status = 'active',
                    monthly_token_quota = ?,
                    stripe_customer_id = COALESCE(?, stripe_customer_id),
                    stripe_subscription_id = COALESCE(?, stripe_subscription_id),
                    current_period_start = ?,
                    current_period_end = ?,
                    cancel_at_period_end = 0,
                    updated_at = ?
                WHERE user_id = ?
                """,
                (
                    plan["plan_id"],
                    plan["monthly_token_quota"],
                    obj.get("customer"),
                    obj.get("subscription"),
                    p_start,
                    p_end,
                    now_iso,
                    target_user_id,
                ),
            )

    elif event_type == "customer.subscription.updated":
        meta = obj.get("metadata") or {}
        sub_id = str(obj.get("id") or "").strip() or None
        cust_id = str(obj.get("customer") or "").strip() or None
        uid = str(meta.get("user_id") or "").strip() or None
        sub_row = _locate_subscription_row(
            conn,
            stripe_subscription_id=sub_id,
            stripe_customer_id=cust_id,
            user_id=uid,
        )
        if sub_row:
            target_user_id = sub_row["user_id"]
            items_data = ((obj.get("items") or {}).get("data") or [])
            price_id = None
            if items_data and isinstance(items_data[0], dict):
                price_id = ((items_data[0].get("price") or {}).get("id"))
            if not price_id and isinstance(obj.get("plan"), dict):
                price_id = obj["plan"].get("id")

            plan_id = resolve_plan_from_price_id(price_id)
            if not plan_id:
                meta_plan = str(meta.get("plan_id") or "").strip().lower()
                plan_id = meta_plan if meta_plan in PLANS else sub_row["plan_id"]
            plan = PLANS.get(plan_id, PLANS["free"])

            new_status = str(obj.get("status") or sub_row["status"])
            cancel_at_end = 1 if obj.get("cancel_at_period_end") else 0
            cps = _unix_to_iso(obj.get("current_period_start")) or sub_row["current_period_start"]
            cpe = _unix_to_iso(obj.get("current_period_end")) or sub_row["current_period_end"]

            conn.execute(
                """
                UPDATE subscriptions
                SET plan_id = ?,
                    status = ?,
                    monthly_token_quota = ?,
                    stripe_customer_id = COALESCE(?, stripe_customer_id),
                    stripe_subscription_id = COALESCE(?, stripe_subscription_id),
                    current_period_start = ?,
                    current_period_end = ?,
                    cancel_at_period_end = ?,
                    updated_at = ?
                WHERE user_id = ?
                """,
                (
                    plan["plan_id"],
                    new_status,
                    plan["monthly_token_quota"],
                    cust_id,
                    sub_id,
                    cps,
                    cpe,
                    cancel_at_end,
                    now_iso,
                    target_user_id,
                ),
            )

    elif event_type == "customer.subscription.deleted":
        meta = obj.get("metadata") or {}
        sub_id = str(obj.get("id") or "").strip() or None
        cust_id = str(obj.get("customer") or "").strip() or None
        uid = str(meta.get("user_id") or "").strip() or None
        sub_row = _locate_subscription_row(
            conn,
            stripe_subscription_id=sub_id,
            stripe_customer_id=cust_id,
            user_id=uid,
        )
        if sub_row:
            target_user_id = sub_row["user_id"]
            conn.execute(
                """
                UPDATE subscriptions
                SET plan_id = 'free',
                    status = 'active',
                    monthly_token_quota = ?,
                    stripe_subscription_id = NULL,
                    cancel_at_period_end = 0,
                    updated_at = ?
                WHERE user_id = ?
                """,
                (PLANS["free"]["monthly_token_quota"], now_iso, target_user_id),
            )

    elif event_type == "invoice.payment_failed":
        sub_id = str(obj.get("subscription") or "").strip() or None
        cust_id = str(obj.get("customer") or "").strip() or None
        sub_row = _locate_subscription_row(conn, stripe_subscription_id=sub_id, stripe_customer_id=cust_id)
        if sub_row:
            target_user_id = sub_row["user_id"]
            conn.execute(
                "UPDATE subscriptions SET status = 'past_due', updated_at = ? WHERE user_id = ?",
                (now_iso, target_user_id),
            )

    elif event_type == "invoice.payment_succeeded":
        sub_id = str(obj.get("subscription") or "").strip() or None
        cust_id = str(obj.get("customer") or "").strip() or None
        sub_row = _locate_subscription_row(conn, stripe_subscription_id=sub_id, stripe_customer_id=cust_id)
        if sub_row:
            target_user_id = sub_row["user_id"]
            lines = ((obj.get("lines") or {}).get("data") or [])
            period = (lines[0].get("period") or {}) if (lines and isinstance(lines[0], dict)) else {}
            cps = _unix_to_iso(period.get("start") or obj.get("period_start")) or sub_row["current_period_start"]
            cpe = _unix_to_iso(period.get("end") or obj.get("period_end")) or sub_row["current_period_end"]
            conn.execute(
                """
                UPDATE subscriptions
                SET status = 'active',
                    current_period_start = ?,
                    current_period_end = ?,
                    updated_at = ?
                WHERE user_id = ?
                """,
                (cps, cpe, now_iso, target_user_id),
            )

    evt_row_id = f"evt_{uuid.uuid4().hex[:12]}"
    conn.execute(
        """
        INSERT INTO billing_events (id, stripe_event_id, user_id, event_type, status, payload_json, processed_at)
        VALUES (?, ?, ?, ?, 'processed', ?, ?)
        """,
        (evt_row_id, stripe_event_id, target_user_id, event_type, json.dumps(event, ensure_ascii=False), now_iso),
    )
    return {
        "ok": True,
        "duplicate": False,
        "event_id": stripe_event_id,
        "event_type": event_type,
        "user_id": target_user_id,
    }


class CheckoutRequest(BaseModel):
    plan_id: str = Field(..., description="pro | team")
    success_url: str | None = None
    cancel_url: str | None = None


class CompleteSandboxCheckoutRequest(BaseModel):
    session_id: str
    card_number: str
    exp_month: int
    exp_year: int
    cvc: str


class CancelSubscriptionRequest(BaseModel):
    immediate: bool = False


@router.get("/plans")
async def api_billing_plans():
    return {
        "stripe_mode": get_stripe_mode(),
        "publishable_key": get_stripe_publishable_key(),
        "plans": list(PLANS.values()),
    }


@router.get("/subscription")
async def api_billing_subscription(request: Request):
    user = auth.require_current_user(request)
    return {
        "stripe_mode": get_stripe_mode(),
        "subscription": db.get_subscription(user["id"]),
        "usage": db.get_usage_summary(user["id"]),
        "plans": list(PLANS.values()),
    }


@router.post("/checkout")
async def api_billing_checkout(req: CheckoutRequest, request: Request):
    user = auth.require_current_user(request)
    plan_id = req.plan_id.strip().lower()
    if plan_id not in ("pro", "team"):
        raise db.AppError(status_code=400, detail="plan_id must be 'pro' or 'team'", code="INVALID_PLAN")

    base = str(request.base_url).rstrip("/")
    success_url = req.success_url or f"{base}/?checkout=success"
    cancel_url = req.cancel_url or f"{base}/?checkout=cancel"
    mode = get_stripe_mode()

    if mode == "live":
        secret_key = get_stripe_secret_key()
        if not secret_key:
            raise db.AppError(status_code=503, detail="STRIPE_SECRET_KEY is not configured", code="STRIPE_NOT_CONFIGURED")
        price_id = get_stripe_price_id(plan_id)
        form_data = {
            "mode": "subscription",
            "line_items[0][price]": price_id,
            "line_items[0][quantity]": "1",
            "success_url": success_url,
            "cancel_url": cancel_url,
            "client_reference_id": user["id"],
            "customer_email": user["email"],
            "metadata[user_id]": user["id"],
            "metadata[plan_id]": plan_id,
            "subscription_data[metadata][user_id]": user["id"],
            "subscription_data[metadata][plan_id]": plan_id,
        }
        async with httpx.AsyncClient(timeout=20.0) as client:
            resp = await client.post(
                STRIPE_CHECKOUT_URL,
                headers={"Authorization": f"Bearer {secret_key}"},
                data=form_data,
            )
            if resp.status_code >= 400:
                raise db.AppError(
                    status_code=502,
                    detail="Failed to create Stripe checkout session",
                    code="STRIPE_API_ERROR",
                )
            data = resp.json()
        return {
            "mode": "live",
            "session_id": data.get("id", ""),
            "checkout_url": data.get("url", ""),
            "plan": PLANS[plan_id],
        }

    session_id = f"cs_sandbox_{uuid.uuid4().hex[:16]}"
    now_iso = db.utc_now_iso()
    payload = {
        "session_id": session_id,
        "user_id": user["id"],
        "plan_id": plan_id,
        "success_url": success_url,
        "cancel_url": cancel_url,
    }
    with db.transaction() as conn:
        conn.execute(
            """
            INSERT INTO billing_events (id, stripe_event_id, user_id, event_type, status, payload_json, processed_at)
            VALUES (?, NULL, ?, 'sandbox_checkout_session', 'pending', ?, ?)
            """,
            (session_id, user["id"], json.dumps(payload, ensure_ascii=False), now_iso),
        )

    return {
        "mode": "sandbox",
        "session_id": session_id,
        "checkout_url": f"/?checkout=sandbox&session_id={session_id}&plan={plan_id}",
        "plan": PLANS[plan_id],
    }


@router.post("/checkout/complete-sandbox")
async def api_billing_complete_sandbox(req: CompleteSandboxCheckoutRequest, request: Request):
    user = auth.require_current_user(request)
    if get_stripe_mode() != "sandbox":
        raise db.AppError(
            status_code=403,
            detail="Sandbox checkout completion is disabled in live Stripe mode",
            code="SANDBOX_DISABLED",
        )

    conn = db.get_connection()
    try:
        sess_row = conn.execute(
            "SELECT * FROM billing_events WHERE id = ? AND event_type = 'sandbox_checkout_session'",
            (req.session_id,),
        ).fetchone()
    finally:
        conn.close()

    if not sess_row:
        raise db.AppError(status_code=404, detail="Checkout session not found", code="SESSION_NOT_FOUND")
    if sess_row["user_id"] != user["id"]:
        raise db.AppError(status_code=403, detail="Checkout session belongs to another user", code="FORBIDDEN")
    if sess_row["status"] != "pending":
        raise db.AppError(status_code=409, detail="Checkout session already completed", code="SESSION_ALREADY_COMPLETED")

    digits = re.sub(r"[\s\-]", "", req.card_number or "")
    if not digits.isdigit() or not (13 <= len(digits) <= 19):
        raise db.AppError(status_code=400, detail="Invalid card number format", code="INVALID_CARD")

    if not (1 <= int(req.exp_month) <= 12):
        raise db.AppError(status_code=400, detail="Invalid expiration month", code="INVALID_EXPIRY")

    exp_year = int(req.exp_year)
    if exp_year < 100:
        exp_year += 2000
    now_dt = db.utc_now()
    if (exp_year, int(req.exp_month)) < (now_dt.year, now_dt.month):
        raise db.AppError(status_code=400, detail="Card has expired", code="EXPIRED_CARD")

    cvc_clean = (req.cvc or "").strip()
    if not cvc_clean.isdigit() or not (3 <= len(cvc_clean) <= 4):
        raise db.AppError(status_code=400, detail="Invalid CVC", code="INVALID_CVC")

    if digits == "4000000000000002":
        raise db.AppError(status_code=402, detail="Card declined", code="CARD_DECLINED")

    sess_payload = json.loads(sess_row["payload_json"])
    plan_id = sess_payload.get("plan_id", "pro")
    if plan_id not in ("pro", "team"):
        plan_id = "pro"

    synthetic_event = {
        "id": f"evt_sandbox_{uuid.uuid4().hex[:16]}",
        "type": "checkout.session.completed",
        "data": {
            "object": {
                "id": req.session_id,
                "customer": f"cus_sandbox_{user['id']}",
                "subscription": f"sub_sandbox_{uuid.uuid4().hex[:12]}",
                "client_reference_id": user["id"],
                "metadata": {
                    "user_id": user["id"],
                    "plan_id": plan_id,
                    "price_id": get_stripe_price_id(plan_id),
                },
            }
        },
    }
    raw_body = json.dumps(synthetic_event, ensure_ascii=False).encode("utf-8")
    sig_header = sign_stripe_payload(raw_body)
    verify_stripe_signature(raw_body, sig_header)

    with db.transaction() as tx:
        cur = tx.execute(
            """
            UPDATE billing_events
            SET status = 'completed'
            WHERE id = ? AND user_id = ? AND status = 'pending'
            """,
            (req.session_id, user["id"]),
        )
        if (cur.rowcount or 0) != 1:
            raise db.AppError(status_code=409, detail="Checkout session already completed", code="SESSION_ALREADY_COMPLETED")
        _apply_webhook_event_tx(tx, synthetic_event)

    return {
        "ok": True,
        "subscription": db.get_subscription(user["id"]),
        "usage": db.get_usage_summary(user["id"]),
    }


@router.post("/webhook")
async def api_billing_webhook(request: Request):
    raw_body = await request.body()
    sig_header = request.headers.get("stripe-signature")
    verify_stripe_signature(raw_body, sig_header)

    try:
        event = json.loads(raw_body.decode("utf-8"))
    except Exception:
        raise db.AppError(status_code=400, detail="Invalid JSON payload", code="INVALID_JSON")

    if not isinstance(event, dict):
        raise db.AppError(status_code=400, detail="Webhook payload must be a JSON object", code="INVALID_EVENT")

    with db.transaction() as conn:
        result = _apply_webhook_event_tx(conn, event)
    return result


@router.post("/cancel")
async def api_billing_cancel(request: Request, req: CancelSubscriptionRequest | None = None):
    user = auth.require_current_user(request)
    immediate = bool(req.immediate) if req else False
    mode = get_stripe_mode()
    sub = db.get_subscription(user["id"])
    now_iso = db.utc_now_iso()

    if immediate and mode == "sandbox":
        with db.transaction() as conn:
            conn.execute(
                """
                UPDATE subscriptions
                SET plan_id = 'free',
                    status = 'active',
                    monthly_token_quota = ?,
                    stripe_subscription_id = NULL,
                    cancel_at_period_end = 0,
                    updated_at = ?
                WHERE user_id = ?
                """,
                (PLANS["free"]["monthly_token_quota"], now_iso, user["id"]),
            )
    else:
        if mode == "live" and sub.get("stripe_subscription_id"):
            secret_key = get_stripe_secret_key()
            if secret_key:
                async with httpx.AsyncClient(timeout=20.0) as client:
                    resp = await client.post(
                        f"{STRIPE_SUBSCRIPTIONS_URL}/{sub['stripe_subscription_id']}",
                        headers={"Authorization": f"Bearer {secret_key}"},
                        data={"cancel_at_period_end": "true"},
                    )
                    if resp.status_code >= 400:
                        raise db.AppError(
                            status_code=502,
                            detail="Failed to cancel Stripe subscription",
                            code="STRIPE_API_ERROR",
                        )
        with db.transaction() as conn:
            conn.execute(
                """
                UPDATE subscriptions
                SET cancel_at_period_end = 1,
                    updated_at = ?
                WHERE user_id = ?
                """,
                (now_iso, user["id"]),
            )

    return {
        "ok": True,
        "subscription": db.get_subscription(user["id"]),
        "usage": db.get_usage_summary(user["id"]),
    }
