# -*- coding: utf-8 -*-
"""
Black-box acceptance & regression tests for Google OAuth, Sandbox Auth,
PKCE + atomic state protection, session persistence, route protection,
cross-user data isolation, and agy_binary security guard.
"""

from __future__ import annotations

import base64
import hashlib
import os
import tempfile
import unittest
import urllib.parse
from datetime import datetime, timedelta, timezone
from pathlib import Path
from unittest.mock import patch

from fastapi.testclient import TestClient

import app as app_mod
import db


class _EnvSandboxMixin:
    """Isolates DECISION_DB_PATH and auth/stripe env vars per test class."""

    _ENV_KEYS = (
        "DECISION_DB_PATH",
        "AUTH_MODE",
        "GOOGLE_CLIENT_ID",
        "GOOGLE_CLIENT_SECRET",
        "GOOGLE_REDIRECT_URI",
        "ALLOW_CUSTOM_AGY_BINARY",
        "STRIPE_MODE",
        "STRIPE_SECRET_KEY",
    )

    @classmethod
    def _setup_isolated_env(cls) -> None:
        cls._tmp_dir = tempfile.TemporaryDirectory(prefix="decision_test_auth_")
        cls._orig_env = {k: os.environ.get(k) for k in cls._ENV_KEYS}
        os.environ["DECISION_DB_PATH"] = str(Path(cls._tmp_dir.name) / "decision.db")
        os.environ["AUTH_MODE"] = "auto"
        os.environ.pop("GOOGLE_CLIENT_ID", None)
        os.environ.pop("GOOGLE_CLIENT_SECRET", None)
        os.environ.pop("GOOGLE_REDIRECT_URI", None)
        os.environ["ALLOW_CUSTOM_AGY_BINARY"] = "false"
        os.environ["STRIPE_MODE"] = "sandbox"
        os.environ.pop("STRIPE_SECRET_KEY", None)
        db.init_db()

    @classmethod
    def _teardown_isolated_env(cls) -> None:
        for k, v in cls._orig_env.items():
            if v is None:
                os.environ.pop(k, None)
            else:
                os.environ[k] = v
        cls._tmp_dir.cleanup()


class _FakeAsyncResponse:
    def __init__(self, status_code: int, payload: dict):
        self.status_code = status_code
        self._payload = payload

    def json(self) -> dict:
        return self._payload


class _FakeGoogleAsyncClient:
    """Mock httpx.AsyncClient for Google token & userinfo exchange."""

    def __init__(self, *, email_verified: bool = True, sub: str = "google_sub_123", email: str = "ada@example.com"):
        self.email_verified = email_verified
        self.sub = sub
        self.email = email
        self.token_requests: list[dict] = []

    async def __aenter__(self):
        return self

    async def __aexit__(self, exc_type, exc, tb):
        return False

    async def post(self, url: str, data: dict | None = None, **_kwargs):
        self.token_requests.append({"url": url, "data": data or {}})
        return _FakeAsyncResponse(200, {"access_token": "ya29.mock_access_token"})

    async def get(self, url: str, headers: dict | None = None, **_kwargs):
        return _FakeAsyncResponse(
            200,
            {
                "sub": self.sub,
                "email": self.email,
                "email_verified": self.email_verified,
                "name": "Ada Lovelace",
                "picture": "https://example.com/ada.png",
            },
        )


class TestGoogleOAuthAndSecurity(unittest.TestCase, _EnvSandboxMixin):
    @classmethod
    def setUpClass(cls) -> None:
        cls._setup_isolated_env()

    @classmethod
    def tearDownClass(cls) -> None:
        cls._teardown_isolated_env()

    def setUp(self) -> None:
        os.environ["AUTH_MODE"] = "auto"
        os.environ.pop("GOOGLE_CLIENT_ID", None)
        os.environ.pop("GOOGLE_CLIENT_SECRET", None)
        os.environ["ALLOW_CUSTOM_AGY_BINARY"] = "false"

    def test_live_google_login_redirect_and_pkce_s256(self) -> None:
        os.environ["AUTH_MODE"] = "google"
        os.environ["GOOGLE_CLIENT_ID"] = "test-client-id.apps.googleusercontent.com"
        os.environ["GOOGLE_CLIENT_SECRET"] = "test-client-secret"

        with TestClient(app_mod.app) as client:
            resp = client.get("/api/auth/google/login?redirect_to=/workspace", follow_redirects=False)
            self.assertEqual(resp.status_code, 302)
            loc = resp.headers["location"]
            self.assertTrue(loc.startswith("https://accounts.google.com/o/oauth2/v2/auth?"))

            qs = urllib.parse.parse_qs(urllib.parse.urlparse(loc).query)
            self.assertEqual(qs["client_id"][0], "test-client-id.apps.googleusercontent.com")
            self.assertEqual(qs["response_type"][0], "code")
            self.assertEqual(qs["code_challenge_method"][0], "S256")
            self.assertIn("openid", qs["scope"][0])
            self.assertIn("email", qs["scope"][0])
            self.assertIn("profile", qs["scope"][0])

            state = qs["state"][0]
            challenge = qs["code_challenge"][0]

            conn = db.get_connection()
            try:
                row = conn.execute("SELECT * FROM oauth_states WHERE state = ?", (state,)).fetchone()
                self.assertIsNotNone(row)
                verifier = row["code_verifier"]
                expected_challenge = (
                    base64.urlsafe_b64encode(hashlib.sha256(verifier.encode("ascii")).digest())
                    .rstrip(b"=")
                    .decode("ascii")
                )
                self.assertEqual(challenge, expected_challenge)
                self.assertEqual(row["redirect_to"], "/workspace")
            finally:
                conn.close()

    def test_oauth_state_missing_expired_and_replayed_return_400(self) -> None:
        with TestClient(app_mod.app) as client:
            # Missing state / unknown state
            r_missing = client.get("/api/auth/google/callback?code=sandbox_alex", follow_redirects=False)
            self.assertEqual(r_missing.status_code, 400)

            r_unknown = client.get("/api/auth/google/callback?code=sandbox_alex&state=does-not-exist", follow_redirects=False)
            self.assertEqual(r_unknown.status_code, 400)

            # Expired state
            past = (datetime.now(timezone.utc) - timedelta(minutes=5)).strftime("%Y-%m-%dT%H:%M:%SZ")
            with db.transaction() as conn:
                conn.execute(
                    "INSERT INTO oauth_states (state, code_verifier, redirect_to, created_at, expires_at) VALUES (?, ?, ?, ?, ?)",
                    ("expired_state_1", "verifier_1", "/", past, past),
                )
            r_exp = client.get("/api/auth/google/callback?code=sandbox_alex&state=expired_state_1", follow_redirects=False)
            self.assertEqual(r_exp.status_code, 400)

            # Single-use replay rejection
            r_login = client.get("/api/auth/google/login", follow_redirects=False)
            self.assertEqual(r_login.status_code, 302)
            state_qs = urllib.parse.parse_qs(urllib.parse.urlparse(r_login.headers["location"]).query)
            state = state_qs["state"][0]

            r_ok = client.get(f"/api/auth/google/callback?code=sandbox_alex&state={state}", follow_redirects=False)
            self.assertEqual(r_ok.status_code, 302)

            r_replay = client.get(f"/api/auth/google/callback?code=sandbox_alex&state={state}", follow_redirects=False)
            self.assertEqual(r_replay.status_code, 400)

    def test_oauth_access_denied_redirects_with_auth_error(self) -> None:
        with TestClient(app_mod.app) as client:
            r_login = client.get("/api/auth/google/login", follow_redirects=False)
            state = urllib.parse.parse_qs(urllib.parse.urlparse(r_login.headers["location"]).query)["state"][0]

            r_denied = client.get(
                f"/api/auth/google/callback?error=access_denied&state={state}",
                follow_redirects=False,
            )
            self.assertEqual(r_denied.status_code, 302)
            self.assertEqual(r_denied.headers["location"], "/?auth_error=access_denied")

            # State was consumed on cancel/denial too
            r_after = client.get(f"/api/auth/google/callback?code=sandbox_alex&state={state}", follow_redirects=False)
            self.assertEqual(r_after.status_code, 400)

    def test_open_redirect_rejected_in_redirect_to(self) -> None:
        bad_targets = [
            "https://evil.example.com/phish",
            "http://evil.example.com",
            "//evil.example.com/steal",
            "\\evil.example.com",
            "javascript:alert(1)",
        ]
        with TestClient(app_mod.app) as client:
            for bad in bad_targets:
                r_login = client.get(
                    f"/api/auth/google/login?redirect_to={urllib.parse.quote(bad)}",
                    follow_redirects=False,
                )
                self.assertEqual(r_login.status_code, 302)
                state = urllib.parse.parse_qs(urllib.parse.urlparse(r_login.headers["location"]).query)["state"][0]
                r_cb = client.get(f"/api/auth/google/callback?code=sandbox_alex&state={state}", follow_redirects=False)
                self.assertEqual(r_cb.status_code, 302)
                self.assertEqual(r_cb.headers["location"], "/", f"Failed to neutralize open redirect {bad!r}")

    def test_sandbox_disabled_when_auto_with_live_google_or_google_mode(self) -> None:
        for auth_mode in ("auto", "google"):
            os.environ["AUTH_MODE"] = auth_mode
            os.environ["GOOGLE_CLIENT_ID"] = "live-client-id"
            os.environ["GOOGLE_CLIENT_SECRET"] = "live-client-secret"

            with TestClient(app_mod.app) as client:
                me = client.get("/api/auth/me")
                self.assertEqual(me.status_code, 200)
                self.assertFalse(me.json()["sandbox_available"])
                self.assertEqual(me.json()["auth_mode"], "google")

                r_consent = client.get("/api/auth/google/sandbox-consent?state=abc", follow_redirects=False)
                self.assertEqual(r_consent.status_code, 403)

                r_sb = client.post("/api/auth/sandbox/login", json={"email": "hacker@sandbox.local"})
                self.assertEqual(r_sb.status_code, 403)

    def test_live_google_callback_verification_and_sandbox_isolation(self) -> None:
        with TestClient(app_mod.app) as client:
            # First create a sandbox user with same email
            sb_resp = client.post(
                "/api/auth/sandbox/login",
                json={"email": "ada@example.com", "name": "Sandbox Ada"},
            )
            self.assertEqual(sb_resp.status_code, 200)
            sb_user_id = sb_resp.json()["user"]["id"]
            self.assertTrue(sb_resp.json()["user"]["is_sandbox"])

        os.environ["AUTH_MODE"] = "google"
        os.environ["GOOGLE_CLIENT_ID"] = "live-client-id"
        os.environ["GOOGLE_CLIENT_SECRET"] = "live-client-secret"

        with TestClient(app_mod.app) as client:
            # Unverified email -> 403
            r_login_1 = client.get("/api/auth/google/login", follow_redirects=False)
            state_1 = urllib.parse.parse_qs(urllib.parse.urlparse(r_login_1.headers["location"]).query)["state"][0]
            fake_unverified = _FakeGoogleAsyncClient(email_verified=False, sub="sub_unverified", email="unverified@example.com")
            with patch("auth.httpx.AsyncClient", return_value=fake_unverified):
                r_cb_1 = client.get(f"/api/auth/google/callback?code=authcode_1&state={state_1}", follow_redirects=False)
                self.assertEqual(r_cb_1.status_code, 403)

            # Verified email -> creates distinct is_sandbox=0 user without overwriting sandbox user
            r_login_2 = client.get("/api/auth/google/login", follow_redirects=False)
            state_2 = urllib.parse.parse_qs(urllib.parse.urlparse(r_login_2.headers["location"]).query)["state"][0]
            fake_verified = _FakeGoogleAsyncClient(email_verified=True, sub="sub_verified_ada", email="ada@example.com")
            with patch("auth.httpx.AsyncClient", return_value=fake_verified):
                r_cb_2 = client.get(f"/api/auth/google/callback?code=authcode_2&state={state_2}", follow_redirects=False)
                self.assertEqual(r_cb_2.status_code, 302)
                self.assertEqual(len(fake_verified.token_requests), 1)
                self.assertIn("code_verifier", fake_verified.token_requests[0]["data"])

            me = client.get("/api/auth/me")
            self.assertEqual(me.status_code, 200)
            me_data = me.json()
            self.assertTrue(me_data["authenticated"])
            self.assertFalse(me_data["user"]["is_sandbox"])
            self.assertNotEqual(me_data["user"]["id"], sb_user_id)


class TestPersistenceRouteGuardsAndIsolation(unittest.TestCase, _EnvSandboxMixin):
    @classmethod
    def setUpClass(cls) -> None:
        cls._setup_isolated_env()

    @classmethod
    def tearDownClass(cls) -> None:
        cls._teardown_isolated_env()

    def test_unauthenticated_routes_return_401(self) -> None:
        with TestClient(app_mod.app) as client:
            for method, path, kwargs in (
                ("GET", "/api/history", {}),
                ("GET", "/api/history/dec_nonexistent", {}),
                ("DELETE", "/api/history", {}),
                ("GET", "/api/usage", {}),
                ("POST", "/api/config", {"json": {"provider": "antigravity_cli", "model": "gemini-4-neon-high"}}),
                ("POST", "/api/decide/stream", {"json": {"prompt": "Should we launch now or wait?", "force_demo": True}}),
            ):
                resp = client.request(method, path, **kwargs)
                self.assertEqual(resp.status_code, 401, f"{method} {path} expected 401, got {resp.status_code}")
                self.assertEqual(resp.json().get("code"), "AUTH_REQUIRED")

    def test_sandbox_session_persists_across_app_reinitialization(self) -> None:
        with TestClient(app_mod.app) as client1:
            r_login = client1.post(
                "/api/auth/sandbox/login",
                json={"email": "persist.user@sandbox.decision.ai", "name": "Persist User"},
            )
            self.assertEqual(r_login.status_code, 200)
            cookie_val = client1.cookies.get("decision_session")
            self.assertTrue(cookie_val)
            user_id = r_login.json()["user"]["id"]

        # Simulate server restart with a brand new TestClient instance against same DECISION_DB_PATH
        with TestClient(app_mod.app) as client2:
            client2.cookies.set("decision_session", cookie_val)
            me = client2.get("/api/auth/me")
            self.assertEqual(me.status_code, 200)
            data = me.json()
            self.assertTrue(data["authenticated"])
            self.assertEqual(data["user"]["id"], user_id)
            self.assertEqual(data["subscription"]["plan_id"], "free")
            self.assertEqual(data["subscription"]["monthly_token_quota"], 25000)

            # Logout invalidates session
            r_out = client2.post("/api/auth/logout")
            self.assertEqual(r_out.status_code, 200)
            me_after = client2.get("/api/auth/me")
            self.assertFalse(me_after.json()["authenticated"])

    def test_cross_user_history_isolation(self) -> None:
        with TestClient(app_mod.app) as client_a, TestClient(app_mod.app) as client_b:
            r_a = client_a.post("/api/auth/sandbox/login", json={"email": "user.a@sandbox.decision.ai", "name": "User A"})
            r_b = client_b.post("/api/auth/sandbox/login", json={"email": "user.b@sandbox.decision.ai", "name": "User B"})
            self.assertEqual(r_a.status_code, 200)
            self.assertEqual(r_b.status_code, 200)

            stream_resp = client_a.post(
                "/api/decide/stream",
                json={"prompt": "Choose PostgreSQL vs DynamoDB for our transactional SaaS", "force_demo": True, "locale": "en"},
            )
            self.assertEqual(stream_resp.status_code, 200)

            hist_a = client_a.get("/api/history").json()["items"]
            self.assertGreaterEqual(len(hist_a), 1)
            dec_id = hist_a[0]["id"]

            # User B cannot list, read, or delete User A's decision
            hist_b = client_b.get("/api/history").json()["items"]
            self.assertEqual(len(hist_b), 0)

            get_b = client_b.get(f"/api/history/{dec_id}")
            self.assertEqual(get_b.status_code, 404)

            del_b_one = client_b.delete(f"/api/history/{dec_id}")
            self.assertEqual(del_b_one.status_code, 404)

            del_b_all = client_b.delete("/api/history")
            self.assertEqual(del_b_all.status_code, 200)
            self.assertEqual(del_b_all.json()["deleted"], 0)

            # User A's record is untouched
            get_a = client_a.get(f"/api/history/{dec_id}")
            self.assertEqual(get_a.status_code, 200)
            self.assertEqual(get_a.json()["id"], dec_id)

    def test_config_rejects_arbitrary_agy_binary(self) -> None:
        os.environ["ALLOW_CUSTOM_AGY_BINARY"] = "false"
        with TestClient(app_mod.app) as client:
            client.post("/api/auth/sandbox/login", json={"email": "cfg.user@sandbox.decision.ai"})
            resp = client.post(
                "/api/config",
                json={
                    "provider": "antigravity_cli",
                    "model": "gemini-4-neon-high",
                    "agy_binary": "C:\\Windows\\System32\\cmd.exe",
                },
            )
            self.assertEqual(resp.status_code, 403)
            self.assertEqual(resp.json().get("code"), "CUSTOM_AGY_BINARY_DISABLED")

    def test_mandatory_google_auth_by_default(self) -> None:
        prev = os.environ.pop("AUTH_MODE", None)
        try:
            with TestClient(app_mod.app) as client:
                me = client.get("/api/auth/me")
                self.assertEqual(me.status_code, 200)
                me_body = me.json()
                self.assertEqual(me_body["auth_mode"], "google")
                self.assertTrue(me_body["google_auth_enabled"])
                self.assertFalse(me_body["sandbox_available"])
                self.assertFalse(me_body["authenticated"])
                self.assertIsNone(me_body["user"])

                # Protected routes require authentication
                self.assertEqual(client.get("/api/history").status_code, 401)
                self.assertEqual(client.get("/api/usage").status_code, 401)

                # Sandbox login is blocked in mandatory google mode
                sb = client.post("/api/auth/sandbox/login", json={"email": "x@example.com"})
                self.assertEqual(sb.status_code, 403)
                self.assertEqual(sb.json().get("code"), "SANDBOX_DISABLED")

                # Explicit disabled mode still works if opted in
                os.environ["AUTH_MODE"] = "disabled"
                me_dis = client.get("/api/auth/me").json()
                self.assertEqual(me_dis["auth_mode"], "disabled")
                self.assertFalse(me_dis["google_auth_enabled"])
                self.assertTrue(me_dis["authenticated"])
        finally:
            if prev is None:
                os.environ.pop("AUTH_MODE", None)
            else:
                os.environ["AUTH_MODE"] = prev


if __name__ == "__main__":
    unittest.main()
