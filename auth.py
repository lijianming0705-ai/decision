# -*- coding: utf-8 -*-
"""
Decision — Google OAuth 2.0 (Live + Sandbox) & Session Management.
"""

from __future__ import annotations

import base64
import hashlib
import hmac
import html
import os
import secrets
import urllib.parse
from pathlib import Path
from typing import Any

import httpx
from fastapi import APIRouter, Request, Response
from fastapi.responses import HTMLResponse, JSONResponse, RedirectResponse
from pydantic import BaseModel

import db

BASE_DIR = Path(__file__).resolve().parent
AUTH_SECRET_FILE = BASE_DIR / "workspace" / ".auth_secret"
SESSION_COOKIE_NAME = "decision_session"
SESSION_TTL_DAYS = 14

GOOGLE_AUTH_URL = "https://accounts.google.com/o/oauth2/v2/auth"
GOOGLE_TOKEN_URL = "https://oauth2.googleapis.com/token"
GOOGLE_USERINFO_URL = "https://openidconnect.googleapis.com/v1/userinfo"

router = APIRouter(prefix="/api/auth", tags=["auth"])


class SandboxLoginRequest(BaseModel):
    email: str | None = None
    name: str | None = None
    locale: str | None = None


def _env(key: str, default: str = "") -> str:
    return (os.environ.get(key) or default).strip()


def get_google_client_id() -> str:
    return _env("GOOGLE_CLIENT_ID")


def get_google_client_secret() -> str:
    return _env("GOOGLE_CLIENT_SECRET")


def has_live_google_creds() -> bool:
    return bool(get_google_client_id() and get_google_client_secret())


def is_google_auth_enabled() -> bool:
    return get_auth_mode() != "disabled"


def is_sandbox_available() -> bool:
    mode = _env("AUTH_MODE", "disabled").lower()
    if mode in ("disabled", "none", "off", "false", "google"):
        return False
    if mode == "sandbox":
        return True
    # auto mode: sandbox is disabled once both live Google credentials are configured
    return not has_live_google_creds()


def get_auth_mode() -> str:
    mode = _env("AUTH_MODE", "disabled").lower()
    if mode in ("disabled", "none", "off", "false"):
        return "disabled"
    if mode == "google":
        return "google"
    if mode == "sandbox":
        return "sandbox"
    return "google" if has_live_google_creds() else "sandbox"


def get_or_create_local_user() -> dict[str, Any]:
    return db.upsert_sandbox_user(
        email="local@decision.local",
        name="Local Workspace",
        locale="en",
    )


def get_auth_secret() -> str:
    env_secret = _env("AUTH_SECRET")
    if env_secret:
        return env_secret
    AUTH_SECRET_FILE.parent.mkdir(parents=True, exist_ok=True)
    if AUTH_SECRET_FILE.is_file():
        existing = AUTH_SECRET_FILE.read_text(encoding="utf-8").strip()
        if len(existing) >= 32:
            return existing
    generated = secrets.token_urlsafe(48)
    AUTH_SECRET_FILE.write_text(generated, encoding="utf-8")
    return generated


def validate_redirect_to(redirect_to: str | None) -> str:
    if not redirect_to or not isinstance(redirect_to, str):
        return "/"
    if any(ord(c) < 32 or ord(c) == 127 for c in redirect_to):
        return "/"
    candidate = redirect_to.strip()
    if not candidate.startswith("/"):
        return "/"
    if candidate.startswith("//"):
        return "/"
    if "://" in candidate or "\\" in candidate:
        return "/"
    return candidate


def _make_pkce_pair() -> tuple[str, str]:
    verifier = secrets.token_urlsafe(48)
    digest = hashlib.sha256(verifier.encode("ascii")).digest()
    challenge = base64.urlsafe_b64encode(digest).rstrip(b"=").decode("ascii")
    return verifier, challenge


def _sign_session_token(raw_token: str) -> str:
    secret = get_auth_secret().encode("utf-8")
    sig = hmac.new(secret, raw_token.encode("utf-8"), hashlib.sha256).hexdigest()
    return f"{raw_token}.{sig}"


def _verify_session_token(cookie_val: str | None) -> str | None:
    if not cookie_val or "." not in cookie_val:
        return None
    raw_token, sig = cookie_val.rsplit(".", 1)
    if not raw_token or not sig:
        return None
    secret = get_auth_secret().encode("utf-8")
    expected = hmac.new(secret, raw_token.encode("utf-8"), hashlib.sha256).hexdigest()
    if not hmac.compare_digest(expected, sig):
        return None
    return hashlib.sha256(cookie_val.encode("utf-8")).hexdigest()


def issue_session_cookie(response: Response, user_id: str) -> str:
    raw_token = secrets.token_urlsafe(32)
    cookie_val = _sign_session_token(raw_token)
    token_hash = hashlib.sha256(cookie_val.encode("utf-8")).hexdigest()
    db.create_session(user_id=user_id, token_hash=token_hash, ttl_days=SESSION_TTL_DAYS)
    response.set_cookie(
        key=SESSION_COOKIE_NAME,
        value=cookie_val,
        max_age=SESSION_TTL_DAYS * 86400,
        httponly=True,
        samesite="lax",
        path="/",
    )
    return cookie_val


def clear_session_cookie(response: Response) -> None:
    response.delete_cookie(
        key=SESSION_COOKIE_NAME,
        path="/",
        httponly=True,
        samesite="lax",
    )


def serialize_user(user: dict[str, Any] | None) -> dict[str, Any] | None:
    if not user:
        return None
    return {
        "id": user["id"],
        "email": user["email"],
        "email_verified": bool(user.get("email_verified")),
        "name": user["name"],
        "avatar_url": user.get("avatar_url") or "",
        "locale": user.get("locale") or "en",
        "is_sandbox": bool(user.get("is_sandbox")),
        "created_at": user.get("created_at") or "",
    }


def get_optional_user(request: Request) -> dict[str, Any] | None:
    if not is_google_auth_enabled():
        return get_or_create_local_user()
    cookie_val = request.cookies.get(SESSION_COOKIE_NAME)
    token_hash = _verify_session_token(cookie_val)
    if not token_hash:
        return None
    return db.get_user_by_session_hash(token_hash)


def require_current_user(request: Request) -> dict[str, Any]:
    user = get_optional_user(request)
    if not user:
        raise db.AppError(
            status_code=401,
            detail="Authentication required",
            code="AUTH_REQUIRED",
        )
    return user


def _derive_redirect_uri(request: Request) -> str:
    override = _env("GOOGLE_REDIRECT_URI")
    if override:
        return override
    base = str(request.base_url).rstrip("/")
    return f"{base}/api/auth/google/callback"


@router.get("/me")
async def auth_me(request: Request):
    user = get_optional_user(request)
    mode = get_auth_mode()
    google_enabled = is_google_auth_enabled()
    sandbox_ok = is_sandbox_available()
    if not user:
        return {
            "authenticated": False,
            "auth_mode": mode,
            "google_auth_enabled": google_enabled,
            "sandbox_available": sandbox_ok,
            "user": None,
            "subscription": None,
            "usage": None,
        }
    sub = db.get_subscription(user["id"])
    usage = db.get_usage_summary(user["id"])
    return {
        "authenticated": True,
        "auth_mode": mode,
        "google_auth_enabled": google_enabled,
        "sandbox_available": sandbox_ok,
        "user": serialize_user(user),
        "subscription": sub,
        "usage": usage,
    }


@router.get("/google/login")
async def auth_google_login(request: Request, redirect_to: str | None = "/"):
    if not is_google_auth_enabled():
        raise db.AppError(
            status_code=403,
            detail="Google account login is disabled",
            code="GOOGLE_AUTH_DISABLED",
        )
    safe_redirect = validate_redirect_to(redirect_to)
    state = secrets.token_urlsafe(32)
    verifier, challenge = _make_pkce_pair()
    db.create_oauth_state(state=state, code_verifier=verifier, redirect_to=safe_redirect)

    mode = get_auth_mode()
    if mode == "google":
        client_id = get_google_client_id()
        if not client_id:
            raise db.AppError(
                status_code=503,
                detail="Google OAuth is enabled but GOOGLE_CLIENT_ID is missing",
                code="OAUTH_NOT_CONFIGURED",
            )
        params = {
            "client_id": client_id,
            "redirect_uri": _derive_redirect_uri(request),
            "response_type": "code",
            "scope": "openid email profile",
            "state": state,
            "code_challenge": challenge,
            "code_challenge_method": "S256",
            "access_type": "offline",
            "prompt": "select_account",
        }
        url = f"{GOOGLE_AUTH_URL}?{urllib.parse.urlencode(params)}"
        return RedirectResponse(url=url, status_code=302)

    sandbox_url = f"/api/auth/google/sandbox-consent?state={urllib.parse.quote(state)}"
    return RedirectResponse(url=sandbox_url, status_code=302)


@router.get("/google/sandbox-consent", response_class=HTMLResponse)
async def auth_google_sandbox_consent(state: str = ""):
    if not is_google_auth_enabled():
        raise db.AppError(
            status_code=403,
            detail="Google account login is disabled",
            code="GOOGLE_AUTH_DISABLED",
        )
    if not is_sandbox_available():
        raise db.AppError(
            status_code=403,
            detail="Sandbox authentication is disabled when Google OAuth is configured",
            code="SANDBOX_DISABLED",
        )
    escaped_state = html.escape(state, quote=True)
    doc = f"""<!DOCTYPE html>
<html lang="en">
<head>
  <meta charset="UTF-8" />
  <meta name="viewport" content="width=device-width, initial-scale=1.0" />
  <title>Decision — Sandbox Google Sign-In</title>
  <style>
    body {{ font-family: -apple-system, BlinkMacSystemFont, "Segoe UI", sans-serif; background: #F4F4F4; color: #171A20; display: flex; align-items: center; justify-content: center; min-height: 100vh; margin: 0; padding: 20px; }}
    .card {{ background: #FFFFFF; border: 1px solid #E2E3E3; border-radius: 10px; max-width: 420px; width: 100%; padding: 28px; box-shadow: 0 12px 32px rgba(23,26,32,0.08); }}
    .badge {{ display: inline-block; font-size: 11px; font-weight: 600; text-transform: uppercase; letter-spacing: 0.06em; color: #3E6AE1; background: #EEF3FC; padding: 4px 10px; border-radius: 999px; margin-bottom: 12px; }}
    h1 {{ font-size: 20px; margin: 0 0 8px; }}
    p {{ font-size: 13px; color: #5C5E62; margin: 0 0 20px; line-height: 1.5; }}
    .acct {{ display: flex; align-items: center; justify-content: space-between; width: 100%; text-align: left; background: #FAFAFA; border: 1px solid #D0D1D2; border-radius: 6px; padding: 12px 14px; margin-bottom: 10px; cursor: pointer; text-decoration: none; color: #171A20; box-sizing: border-box; }}
    .acct:hover {{ border-color: #3E6AE1; background: #F7F9FE; }}
    .acct strong {{ display: block; font-size: 14px; }}
    .acct span {{ font-size: 12px; color: #5C5E62; }}
    .cancel {{ display: block; text-align: center; margin-top: 14px; font-size: 13px; color: #5C5E62; text-decoration: none; }}
    .cancel:hover {{ color: #171A20; }}
  </style>
</head>
<body>
  <div class="card">
    <span class="badge">Google OAuth Sandbox</span>
    <h1>Choose an account to continue to Decision</h1>
    <p>Live <code>GOOGLE_CLIENT_ID</code> / <code>GOOGLE_CLIENT_SECRET</code> are not configured. Select a sandbox test profile to simulate Google OAuth 2.0 PKCE sign-in.</p>
    <a class="acct" href="/api/auth/google/callback?code=sandbox_alex&amp;state={escaped_state}">
      <div><strong>Alex Chen</strong><span>alex.chen@sandbox.decision.ai</span></div>
      <span>Continue &rarr;</span>
    </a>
    <a class="acct" href="/api/auth/google/callback?code=sandbox_maya&amp;state={escaped_state}">
      <div><strong>Maya Lin</strong><span>maya.lin@sandbox.decision.ai</span></div>
      <span>Continue &rarr;</span>
    </a>
    <a class="cancel" href="/api/auth/google/callback?error=access_denied&amp;state={escaped_state}">Cancel and return to Decision</a>
  </div>
</body>
</html>"""
    return HTMLResponse(content=doc)


@router.get("/google/callback")
async def auth_google_callback(
    request: Request,
    code: str | None = None,
    state: str | None = None,
    error: str | None = None,
    email: str | None = None,
    name: str | None = None,
):
    if not is_google_auth_enabled():
        raise db.AppError(
            status_code=403,
            detail="Google account login is disabled",
            code="GOOGLE_AUTH_DISABLED",
        )
    if error and not code:
        if state:
            db.consume_oauth_state(state)
        err_q = urllib.parse.quote(error)
        return RedirectResponse(url=f"/?auth_error={err_q}", status_code=302)

    if not code or not state:
        raise db.AppError(
            status_code=400,
            detail="Missing OAuth code or state",
            code="INVALID_OAUTH_CALLBACK",
        )

    state_row = db.consume_oauth_state(state)
    if not state_row:
        raise db.AppError(
            status_code=400,
            detail="Invalid or expired OAuth state",
            code="INVALID_OAUTH_STATE",
        )

    redirect_to = validate_redirect_to(state_row.get("redirect_to"))
    mode = get_auth_mode()

    if mode == "google":
        client_id = get_google_client_id()
        client_secret = get_google_client_secret()
        if not client_id or not client_secret:
            raise db.AppError(
                status_code=503,
                detail="Google OAuth credentials are not configured",
                code="OAUTH_NOT_CONFIGURED",
            )
        token_payload = {
            "code": code,
            "client_id": client_id,
            "client_secret": client_secret,
            "redirect_uri": _derive_redirect_uri(request),
            "grant_type": "authorization_code",
            "code_verifier": state_row["code_verifier"],
        }
        async with httpx.AsyncClient(timeout=20.0) as client:
            token_resp = await client.post(GOOGLE_TOKEN_URL, data=token_payload)
            if token_resp.status_code != 200:
                raise db.AppError(
                    status_code=400,
                    detail="Failed to exchange Google OAuth code",
                    code="OAUTH_TOKEN_EXCHANGE_FAILED",
                )
            token_data = token_resp.json()
            access_token = token_data.get("access_token")
            if not access_token:
                raise db.AppError(
                    status_code=400,
                    detail="Google OAuth token response missing access_token",
                    code="OAUTH_TOKEN_MISSING",
                )
            info_resp = await client.get(
                GOOGLE_USERINFO_URL,
                headers={"Authorization": f"Bearer {access_token}"},
            )
            if info_resp.status_code != 200:
                raise db.AppError(
                    status_code=400,
                    detail="Failed to fetch Google user profile",
                    code="OAUTH_USERINFO_FAILED",
                )
            profile = info_resp.json()

        if profile.get("email_verified") is not True:
            raise db.AppError(
                status_code=403,
                detail="Google account email is not verified",
                code="EMAIL_NOT_VERIFIED",
            )
        google_sub = str(profile.get("sub") or "").strip()
        user_email = str(profile.get("email") or "").strip()
        if not google_sub or not user_email:
            raise db.AppError(
                status_code=400,
                detail="Google profile missing sub or email",
                code="OAUTH_PROFILE_INCOMPLETE",
            )
        user = db.upsert_google_user(
            google_sub=google_sub,
            email=user_email,
            email_verified=True,
            name=str(profile.get("name") or user_email.split("@")[0]),
            avatar_url=str(profile.get("picture") or ""),
        )
    else:
        if not is_sandbox_available():
            raise db.AppError(
                status_code=403,
                detail="Sandbox authentication is disabled",
                code="SANDBOX_DISABLED",
            )
        if code == "sandbox_maya":
            sb_email = "maya.lin@sandbox.decision.ai"
            sb_name = "Maya Lin"
        else:
            sb_email = (email or "alex.chen@sandbox.decision.ai").strip()
            sb_name = (name or "Alex Chen").strip()
        user = db.upsert_sandbox_user(email=sb_email, name=sb_name)

    resp = RedirectResponse(url=redirect_to, status_code=302)
    issue_session_cookie(resp, user["id"])
    return resp


@router.post("/sandbox/login")
async def auth_sandbox_login(req: SandboxLoginRequest, response: Response):
    if not is_google_auth_enabled():
        raise db.AppError(
            status_code=403,
            detail="Google account login is disabled",
            code="GOOGLE_AUTH_DISABLED",
        )
    if not is_sandbox_available():
        raise db.AppError(
            status_code=403,
            detail="Sandbox authentication is disabled when live Google OAuth is active",
            code="SANDBOX_DISABLED",
        )
    sb_email = (req.email or "alex.chen@sandbox.decision.ai").strip()
    if "@" not in sb_email:
        raise db.AppError(status_code=400, detail="Valid email is required", code="INVALID_EMAIL")
    sb_name = (req.name or sb_email.split("@")[0].replace(".", " ").title()).strip() or "Sandbox User"
    locale = (req.locale or "en").strip() or "en"
    user = db.upsert_sandbox_user(email=sb_email, name=sb_name, locale=locale)

    payload = {
        "ok": True,
        "user": serialize_user(user),
        "subscription": db.get_subscription(user["id"]),
        "usage": db.get_usage_summary(user["id"]),
    }
    resp = JSONResponse(content=payload)
    issue_session_cookie(resp, user["id"])
    return resp


@router.post("/logout")
async def auth_logout(request: Request):
    cookie_val = request.cookies.get(SESSION_COOKIE_NAME)
    token_hash = _verify_session_token(cookie_val)
    if token_hash:
        db.delete_session_by_hash(token_hash)
    resp = JSONResponse(content={"ok": True})
    clear_session_cookie(resp)
    return resp
