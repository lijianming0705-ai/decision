# -*- coding: utf-8 -*-
"""
Black-box acceptance & regression tests for subscription plans, token usage
metering (including tiktoken fallback on 0-token live runs), quota & concurrency
enforcement, Stripe Checkout (sandbox + mocked live form-encoding), sandbox
credit card completion, and Stripe webhook signature/idempotency/lifecycle.
"""

from __future__ import annotations

import asyncio
import json
import os
import tempfile
import time
import unittest
from pathlib import Path
from unittest.mock import patch

import httpx
from fastapi.testclient import TestClient

import app as app_mod
import billing
import db


def _parse_sse_events(body_text: str) -> list[dict]:
    events = []
    for block in body_text.split("\n\n"):
        for line in block.splitlines():
            if line.startswith("data: "):
                events.append(json.loads(line[6:]))
    return events


class _FakeStripeResp:
    def __init__(self, status_code: int, payload: dict):
        self.status_code = status_code
        self._payload = payload

    def json(self) -> dict:
        return self._payload


class _FakeStripeAsyncClient:
    def __init__(self):
        self.calls: list[dict] = []

    async def __aenter__(self):
        return self

    async def __aexit__(self, exc_type, exc, tb):
        return False

    async def post(self, url: str, headers: dict | None = None, data: dict | None = None, json: dict | None = None, **_kwargs):
        self.calls.append({"url": url, "headers": headers or {}, "data": data, "json": json})
        return _FakeStripeResp(
            200,
            {
                "id": "cs_live_mock_12345",
                "url": "https://checkout.stripe.com/c/pay/cs_live_mock_12345",
            },
        )


class TestBillingAndMetering(unittest.TestCase):
    _ENV_KEYS = (
        "DECISION_DB_PATH",
        "AUTH_MODE",
        "GOOGLE_CLIENT_ID",
        "GOOGLE_CLIENT_SECRET",
        "STRIPE_MODE",
        "STRIPE_SECRET_KEY",
        "STRIPE_WEBHOOK_SECRET",
        "STRIPE_PRICE_ID_PRO",
        "STRIPE_PRICE_ID_TEAM",
    )

    @classmethod
    def setUpClass(cls) -> None:
        cls._tmp_dir = tempfile.TemporaryDirectory(prefix="decision_test_billing_")
        cls._orig_env = {k: os.environ.get(k) for k in cls._ENV_KEYS}
        os.environ["DECISION_DB_PATH"] = str(Path(cls._tmp_dir.name) / "decision.db")
        os.environ["AUTH_MODE"] = "sandbox"
        os.environ.pop("GOOGLE_CLIENT_ID", None)
        os.environ.pop("GOOGLE_CLIENT_SECRET", None)
        os.environ["STRIPE_MODE"] = "sandbox"
        os.environ.pop("STRIPE_SECRET_KEY", None)
        os.environ["STRIPE_WEBHOOK_SECRET"] = "whsec_test_sandbox_secret"
        os.environ["STRIPE_PRICE_ID_PRO"] = "price_pro_monthly_sandbox"
        os.environ["STRIPE_PRICE_ID_TEAM"] = "price_team_monthly_sandbox"
        db.init_db()

    @classmethod
    def tearDownClass(cls) -> None:
        for k, v in cls._orig_env.items():
            if v is None:
                os.environ.pop(k, None)
            else:
                os.environ[k] = v
        cls._tmp_dir.cleanup()

    def setUp(self) -> None:
        os.environ["STRIPE_MODE"] = "sandbox"
        os.environ.pop("STRIPE_SECRET_KEY", None)

    def _login_user(self, client: TestClient, email: str) -> dict:
        r = client.post("/api/auth/sandbox/login", json={"email": email, "name": email.split("@")[0]})
        self.assertEqual(r.status_code, 200)
        return r.json()["user"]

    def test_plans_endpoint(self) -> None:
        with TestClient(app_mod.app) as client:
            resp = client.get("/api/billing/plans")
            self.assertEqual(resp.status_code, 200)
            data = resp.json()
            self.assertEqual(data["stripe_mode"], "sandbox")
            by_id = {p["plan_id"]: p for p in data["plans"]}
            self.assertEqual(by_id["free"]["monthly_token_quota"], 25000)
            self.assertEqual(by_id["free"]["price_cents"], 0)
            self.assertEqual(by_id["pro"]["monthly_token_quota"], 500000)
            self.assertEqual(by_id["pro"]["price_cents"], 1900)
            self.assertEqual(by_id["team"]["monthly_token_quota"], 2500000)
            self.assertEqual(by_id["team"]["price_cents"], 4900)

    def test_token_metering_and_ledger_persistence(self) -> None:
        with TestClient(app_mod.app) as client:
            self._login_user(client, "meter@sandbox.decision.ai")
            resp = client.post(
                "/api/decide/stream",
                json={"prompt": "Build an in-house analytics warehouse or adopt Snowflake?", "force_demo": True, "locale": "en"},
            )
            self.assertEqual(resp.status_code, 200)
            events = _parse_sse_events(resp.text)
            completed = [e for e in events if e.get("type") == "completed"]
            self.assertEqual(len(completed), 1)
            usage = completed[0]["usage"]
            quota = completed[0]["quota"]

            self.assertGreater(usage["input_tokens"], 0)
            self.assertGreater(usage["output_tokens"], 0)
            self.assertEqual(usage["total_tokens"], usage["input_tokens"] + usage["output_tokens"])
            self.assertEqual(quota["used_tokens"], usage["total_tokens"])
            self.assertEqual(quota["remaining_tokens"], 25000 - usage["total_tokens"])

            usage_resp = client.get("/api/usage")
            self.assertEqual(usage_resp.status_code, 200)
            u_data = usage_resp.json()
            self.assertEqual(u_data["used_tokens"], usage["total_tokens"])
            self.assertEqual(len(u_data["ledger"]), 1)
            entry = u_data["ledger"][0]
            self.assertEqual(entry["input_tokens"], usage["input_tokens"])
            self.assertEqual(entry["output_tokens"], usage["output_tokens"])
            self.assertEqual(entry["total_tokens"], usage["total_tokens"])
            self.assertEqual(entry["decision_id"], completed[0]["decision"]["record_id"])

    def test_tiktoken_fallback_when_live_provider_returns_zero_tokens(self) -> None:
        # Direct unit check for prompt_tokens/completion_tokens normalization
        norm_openai = billing.normalize_and_compute_usage({"prompt_tokens": 120, "completion_tokens": 80})
        self.assertEqual(norm_openai, {"input_tokens": 120, "output_tokens": 80, "total_tokens": 200})

        async def _fake_live_zero_stream(*_args, **_kwargs):
            yield {"type": "status", "mode": "nanobot_llm", "engine": "mock · gpt", "message": "ok"}
            yield {"type": "text_delta", "delta": "Recommended option A with high confidence and clear ROI."}
            yield {
                "type": "completed",
                "mode": "nanobot_llm",
                "engine": "mock · gpt",
                "decision": {
                    "record_id": "dec_livezero1",
                    "title": "Live Zero Test",
                    "category": "Strategy",
                    "recommended_option": "Option A",
                    "confidence": 85,
                    "verdict": "Pick Option A.",
                    "decision_chain": {"nodes": [], "edges": []},
                },
                "raw_text": "Recommended option A with high confidence and clear ROI.",
                "tools_used": [],
                "usage": {"input_tokens": 0, "output_tokens": 0, "total_tokens": 0},
            }

        with TestClient(app_mod.app) as client:
            self._login_user(client, "zero.fallback@sandbox.decision.ai")
            with patch("app.run_decision_stream", side_effect=_fake_live_zero_stream):
                resp = client.post(
                    "/api/decide/stream",
                    json={"prompt": "Evaluate option A vs option B for regional expansion", "force_demo": False},
                )
            self.assertEqual(resp.status_code, 200)
            completed = [e for e in _parse_sse_events(resp.text) if e.get("type") == "completed"][0]
            self.assertGreater(completed["usage"]["input_tokens"], 0)
            self.assertGreater(completed["usage"]["output_tokens"], 0)
            self.assertEqual(
                completed["usage"]["total_tokens"],
                completed["usage"]["input_tokens"] + completed["usage"]["output_tokens"],
            )

            ledger = client.get("/api/usage").json()["ledger"]
            self.assertEqual(len(ledger), 1)
            self.assertEqual(ledger[0]["total_tokens"], completed["usage"]["total_tokens"])

    def test_quota_exceeded_returns_402(self) -> None:
        with TestClient(app_mod.app) as client:
            user = self._login_user(client, "quota.hit@sandbox.decision.ai")
            with db.transaction() as conn:
                conn.execute(
                    """
                    INSERT INTO token_usage_ledger (
                        id, user_id, decision_id, provider, model, mode,
                        input_tokens, output_tokens, total_tokens, period_key, created_at
                    ) VALUES (?, ?, NULL, 'test', 'test', 'test', 15000, 10000, 25000, ?, ?)
                    """,
                    ("use_exhaust_1", user["id"], db.current_period_key(), db.utc_now_iso()),
                )

            resp = client.post(
                "/api/decide/stream",
                json={"prompt": "Should we expand into Europe this quarter?", "force_demo": True},
            )
            self.assertEqual(resp.status_code, 402)
            self.assertEqual(resp.json().get("code"), "QUOTA_EXCEEDED")

    def test_concurrency_limit_returns_429(self) -> None:
        async def _run_concurrent_check() -> tuple[list[int], int]:
            gate = asyncio.Event()

            async def _slow_stream(*_args, **_kwargs):
                yield {"type": "status", "mode": "local_demo", "engine": "demo", "message": "holding"}
                await gate.wait()

            with TestClient(app_mod.app) as sync_client:
                login = sync_client.post("/api/auth/sandbox/login", json={"email": "conc@sandbox.decision.ai"})
                cookie = login.cookies.get("decision_session")

            statuses: list[int] = []
            with patch("app.run_decision_stream", side_effect=_slow_stream):
                transport = httpx.ASGITransport(app=app_mod.app)
                async with httpx.AsyncClient(
                    transport=transport,
                    base_url="http://testserver",
                    cookies={"decision_session": cookie},
                ) as ac:
                    async def _open_stream():
                        async with ac.stream(
                            "POST",
                            "/api/decide/stream",
                            json={"prompt": "Concurrent stream test prompt", "force_demo": True},
                        ) as r:
                            statuses.append(r.status_code)
                            await r.aread()

                    t1 = asyncio.create_task(_open_stream())
                    t2 = asyncio.create_task(_open_stream())
                    # Give t1 & t2 time to acquire both active slots
                    for _ in range(30):
                        if len(statuses) >= 2:
                            break
                        await asyncio.sleep(0.02)

                    r3 = await ac.post(
                        "/api/decide/stream",
                        json={"prompt": "Third concurrent stream should fail", "force_demo": True},
                    )
                    gate.set()
                    await asyncio.gather(t1, t2)
                    return statuses, r3.status_code

        stream_statuses, third_status = asyncio.run(_run_concurrent_check())
        self.assertEqual(stream_statuses, [200, 200])
        self.assertEqual(third_status, 429)

    def test_stripe_checkout_sandbox_and_mocked_live_form_encoding(self) -> None:
        with TestClient(app_mod.app) as client_a, TestClient(app_mod.app) as client_b:
            self._login_user(client_a, "buyer.a@sandbox.decision.ai")
            self._login_user(client_b, "buyer.b@sandbox.decision.ai")

            # Invalid plan -> 400
            r_bad = client_a.post("/api/billing/checkout", json={"plan_id": "enterprise"})
            self.assertEqual(r_bad.status_code, 400)

            # Sandbox checkout creates pending session
            r_chk = client_a.post("/api/billing/checkout", json={"plan_id": "pro"})
            self.assertEqual(r_chk.status_code, 200)
            chk_data = r_chk.json()
            self.assertEqual(chk_data["mode"], "sandbox")
            sess_id = chk_data["session_id"]

            # Cross-user completion rejected (403)
            r_cross = client_b.post(
                "/api/billing/checkout/complete-sandbox",
                json={"session_id": sess_id, "card_number": "4242424242424242", "exp_month": 12, "exp_year": 2030, "cvc": "424"},
            )
            self.assertEqual(r_cross.status_code, 403)

            # Declined test card -> 402 CARD_DECLINED
            r_declined = client_a.post(
                "/api/billing/checkout/complete-sandbox",
                json={"session_id": sess_id, "card_number": "4000000000000002", "exp_month": 12, "exp_year": 2030, "cvc": "424"},
            )
            self.assertEqual(r_declined.status_code, 402)
            self.assertEqual(r_declined.json().get("code"), "CARD_DECLINED")

            # Valid card -> upgrades to Pro (500,000 quota)
            r_ok = client_a.post(
                "/api/billing/checkout/complete-sandbox",
                json={"session_id": sess_id, "card_number": "4242 4242 4242 4242", "exp_month": 12, "exp_year": 2030, "cvc": "424"},
            )
            self.assertEqual(r_ok.status_code, 200)
            self.assertEqual(r_ok.json()["subscription"]["plan_id"], "pro")
            self.assertEqual(r_ok.json()["usage"]["monthly_token_quota"], 500000)

            # Replay same session -> 409
            r_replay = client_a.post(
                "/api/billing/checkout/complete-sandbox",
                json={"session_id": sess_id, "card_number": "4242424242424242", "exp_month": 12, "exp_year": 2030, "cvc": "424"},
            )
            self.assertEqual(r_replay.status_code, 409)

            # Live mode form-encoded checkout + complete-sandbox disabled (403)
            os.environ["STRIPE_MODE"] = "live"
            os.environ["STRIPE_SECRET_KEY"] = "sk_test_mock_secret"
            fake_stripe = _FakeStripeAsyncClient()
            with patch("billing.httpx.AsyncClient", return_value=fake_stripe):
                r_live = client_a.post("/api/billing/checkout", json={"plan_id": "team"})
            self.assertEqual(r_live.status_code, 200)
            self.assertEqual(r_live.json()["mode"], "live")
            self.assertEqual(r_live.json()["session_id"], "cs_live_mock_12345")
            self.assertEqual(len(fake_stripe.calls), 1)
            self.assertIsNotNone(fake_stripe.calls[0]["data"])
            self.assertIsNone(fake_stripe.calls[0]["json"])
            self.assertEqual(fake_stripe.calls[0]["data"]["mode"], "subscription")
            self.assertEqual(fake_stripe.calls[0]["data"]["line_items[0][price]"], "price_team_monthly_sandbox")

            r_sb_disabled = client_a.post(
                "/api/billing/checkout/complete-sandbox",
                json={"session_id": sess_id, "card_number": "4242424242424242", "exp_month": 12, "exp_year": 2030, "cvc": "424"},
            )
            self.assertEqual(r_sb_disabled.status_code, 403)

    def test_webhook_signatures_idempotency_and_lifecycle(self) -> None:
        with TestClient(app_mod.app) as client:
            user = self._login_user(client, "webhook@sandbox.decision.ai")
            uid = user["id"]

            sample_payload = json.dumps(
                {
                    "id": "evt_test_checkout_1",
                    "type": "checkout.session.completed",
                    "data": {
                        "object": {
                            "customer": "cus_wh_1",
                            "subscription": "sub_wh_1",
                            "metadata": {"user_id": uid, "plan_id": "pro"},
                        }
                    },
                }
            ).encode("utf-8")

            # Missing / malformed / non-int t= / expired t= / bad v1 -> 400
            for bad_sig in (
                None,
                "v1=deadbeef",
                "t=not_an_int,v1=deadbeef",
                f"t={int(time.time()) - 900},v1=deadbeef",
                f"t={int(time.time())},v1=0000000000000000",
            ):
                headers = {"stripe-signature": bad_sig} if bad_sig is not None else {}
                r = client.post("/api/billing/webhook", content=sample_payload, headers=headers)
                self.assertEqual(r.status_code, 400, f"Expected 400 for signature {bad_sig!r}")

            # Multi-v1 header where one v1 matches -> 200
            valid_sig = billing.sign_stripe_payload(sample_payload)
            ts_part, v1_part = valid_sig.split(",", 1)
            multi_v1_sig = f"{ts_part},v1=wrongsignaturehex,{v1_part}"
            r_ok = client.post(
                "/api/billing/webhook",
                content=sample_payload,
                headers={"stripe-signature": multi_v1_sig},
            )
            self.assertEqual(r_ok.status_code, 200)
            self.assertFalse(r_ok.json()["duplicate"])

            # Idempotency check
            r_dup = client.post(
                "/api/billing/webhook",
                content=sample_payload,
                headers={"stripe-signature": valid_sig},
            )
            self.assertEqual(r_dup.status_code, 200)
            self.assertTrue(r_dup.json()["duplicate"])

            sub_after_chk = client.get("/api/billing/subscription").json()["subscription"]
            self.assertEqual(sub_after_chk["plan_id"], "pro")
            self.assertEqual(sub_after_chk["monthly_token_quota"], 500000)

            # customer.subscription.updated -> upgrade to team via price_id
            upd_body = json.dumps(
                {
                    "id": "evt_test_upd_1",
                    "type": "customer.subscription.updated",
                    "data": {
                        "object": {
                            "id": "sub_wh_1",
                            "customer": "cus_wh_1",
                            "status": "active",
                            "cancel_at_period_end": False,
                            "items": {"data": [{"price": {"id": "price_team_monthly_sandbox"}}]},
                        }
                    },
                }
            ).encode("utf-8")
            r_upd = client.post(
                "/api/billing/webhook",
                content=upd_body,
                headers={"stripe-signature": billing.sign_stripe_payload(upd_body)},
            )
            self.assertEqual(r_upd.status_code, 200)
            sub_after_upd = client.get("/api/billing/subscription").json()["subscription"]
            self.assertEqual(sub_after_upd["plan_id"], "team")
            self.assertEqual(sub_after_upd["monthly_token_quota"], 2500000)

            # invoice.payment_failed -> past_due (blocks decide stream with 402)
            fail_body = json.dumps(
                {
                    "id": "evt_test_fail_1",
                    "type": "invoice.payment_failed",
                    "data": {"object": {"customer": "cus_wh_1", "subscription": "sub_wh_1"}},
                }
            ).encode("utf-8")
            client.post(
                "/api/billing/webhook",
                content=fail_body,
                headers={"stripe-signature": billing.sign_stripe_payload(fail_body)},
            )
            self.assertEqual(client.get("/api/billing/subscription").json()["subscription"]["status"], "past_due")

            # invoice.payment_succeeded -> active
            succ_body = json.dumps(
                {
                    "id": "evt_test_succ_1",
                    "type": "invoice.payment_succeeded",
                    "data": {"object": {"customer": "cus_wh_1", "subscription": "sub_wh_1"}},
                }
            ).encode("utf-8")
            client.post(
                "/api/billing/webhook",
                content=succ_body,
                headers={"stripe-signature": billing.sign_stripe_payload(succ_body)},
            )
            self.assertEqual(client.get("/api/billing/subscription").json()["subscription"]["status"], "active")

            # customer.subscription.deleted -> resets to free / active / 25000
            del_body = json.dumps(
                {
                    "id": "evt_test_del_1",
                    "type": "customer.subscription.deleted",
                    "data": {"object": {"id": "sub_wh_1", "customer": "cus_wh_1"}},
                }
            ).encode("utf-8")
            client.post(
                "/api/billing/webhook",
                content=del_body,
                headers={"stripe-signature": billing.sign_stripe_payload(del_body)},
            )
            sub_reset = client.get("/api/billing/subscription").json()["subscription"]
            self.assertEqual(sub_reset["plan_id"], "free")
            self.assertEqual(sub_reset["status"], "active")
            self.assertEqual(sub_reset["monthly_token_quota"], 25000)
            self.assertEqual(sub_reset["cancel_at_period_end"], 0)
            self.assertIsNone(sub_reset["stripe_subscription_id"])

            # Sandbox cancel immediate=True resets back to free / active / 25000
            chk2 = client.post("/api/billing/checkout", json={"plan_id": "pro"}).json()["session_id"]
            client.post(
                "/api/billing/checkout/complete-sandbox",
                json={"session_id": chk2, "card_number": "4242424242424242", "exp_month": 12, "exp_year": 2030, "cvc": "424"},
            )
            self.assertEqual(client.get("/api/billing/subscription").json()["subscription"]["plan_id"], "pro")

            r_cancel_imm = client.post("/api/billing/cancel", json={"immediate": True})
            self.assertEqual(r_cancel_imm.status_code, 200)
            sub_imm = r_cancel_imm.json()["subscription"]
            self.assertEqual(sub_imm["plan_id"], "free")
            self.assertEqual(sub_imm["status"], "active")
            self.assertEqual(sub_imm["monthly_token_quota"], 25000)


if __name__ == "__main__":
    unittest.main()
