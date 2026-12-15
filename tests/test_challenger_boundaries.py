# -*- coding: utf-8 -*-
"""
Challenger regression tests for concurrency/quota race, Stripe/OAuth security
boundaries, and prompt boundary validation.
"""

from __future__ import annotations

import asyncio
import hashlib
import json
import os
import tempfile
import time
import unittest
from datetime import datetime, timedelta, timezone
from pathlib import Path

import httpx

import app as app_mod
import billing
import db
import decision_agent


def _parse_sse(text: str) -> list[dict]:
    out: list[dict] = []
    for blk in text.split("\n\n"):
        for line in blk.splitlines():
            if line.startswith("data: "):
                out.append(json.loads(line[6:]))
    return out


class TestChallengerBoundaries(unittest.TestCase):
    _ENV_KEYS = (
        "DECISION_DB_PATH",
        "AUTH_MODE",
        "GOOGLE_CLIENT_ID",
        "GOOGLE_CLIENT_SECRET",
        "STRIPE_MODE",
        "STRIPE_SECRET_KEY",
        "STRIPE_WEBHOOK_SECRET",
    )

    @classmethod
    def setUpClass(cls) -> None:
        cls._tmp_dir = tempfile.TemporaryDirectory(prefix="decision_challenger_")
        cls._orig_env = {k: os.environ.get(k) for k in cls._ENV_KEYS}
        os.environ["DECISION_DB_PATH"] = str(Path(cls._tmp_dir.name) / "challenger.db")
        os.environ["AUTH_MODE"] = "sandbox"
        os.environ["STRIPE_MODE"] = "sandbox"
        os.environ.pop("GOOGLE_CLIENT_ID", None)
        os.environ.pop("GOOGLE_CLIENT_SECRET", None)
        os.environ.pop("STRIPE_SECRET_KEY", None)
        db.init_db()

    @classmethod
    def tearDownClass(cls) -> None:
        for k, v in cls._orig_env.items():
            if v is None:
                os.environ.pop(k, None)
            else:
                os.environ[k] = v
        cls._tmp_dir.cleanup()

    def test_concurrent_quota_exhaustion_race_and_slot_release(self) -> None:
        async def _run() -> None:
            transport = httpx.ASGITransport(app=app_mod.app)
            async with httpx.AsyncClient(transport=transport, base_url="http://testserver") as ac:
                r_login = await ac.post(
                    "/api/auth/sandbox/login",
                    json={"email": "race.quota@sandbox.decision.ai", "name": "Race Quota"},
                )
                self.assertEqual(r_login.status_code, 200)
                uid = r_login.json()["user"]["id"]
                cookie = r_login.cookies.get("decision_session")

                with db.transaction() as conn:
                    conn.execute(
                        """
                        INSERT INTO token_usage_ledger (
                            id, user_id, decision_id, provider, model, mode,
                            input_tokens, output_tokens, total_tokens, period_key, created_at
                        ) VALUES (?, ?, NULL, 'seed', 'seed', 'seed', 15000, 9990, 24990, ?, ?)
                        """,
                        ("use_race_seed", uid, db.current_period_key(), db.utc_now_iso()),
                    )

                async def _fire(idx: int):
                    r = await ac.post(
                        "/api/decide/stream",
                        json={"prompt": f"Near quota race {idx}: option A vs option B", "force_demo": True, "locale": "en"},
                        cookies={"decision_session": cookie},
                        timeout=30.0,
                    )
                    evs = _parse_sse(r.text) if r.status_code == 200 else []
                    return r.status_code, evs

                results = await asyncio.gather(*[_fire(i) for i in range(5)])
                codes = [c for c, _ in results]
                self.assertEqual(codes.count(200), 2)
                self.assertEqual(codes.count(429), 3)

                completed_cnt = sum(1 for c, evs in results if c == 200 and any(e.get("type") == "completed" for e in evs))
                quota_err_cnt = sum(
                    1 for c, evs in results
                    if c == 200 and any(e.get("type") == "error" and e.get("code") == "QUOTA_EXCEEDED" for e in evs)
                )
                self.assertEqual(completed_cnt, 1)
                self.assertEqual(quota_err_cnt, 1)

                usage = (await ac.get("/api/usage", cookies={"decision_session": cookie})).json()
                self.assertEqual(usage["remaining_tokens"], 0)
                self.assertLess(usage["used_tokens"], 29000)

                r_after = await ac.post(
                    "/api/decide/stream",
                    json={"prompt": "Should fail immediately with 402", "force_demo": True},
                    cookies={"decision_session": cookie},
                )
                self.assertEqual(r_after.status_code, 402)
                self.assertEqual(r_after.json().get("code"), "QUOTA_EXCEEDED")

        asyncio.run(_run())

    def test_complete_sandbox_double_submit_and_expiry_boundaries(self) -> None:
        async def _run() -> None:
            transport = httpx.ASGITransport(app=app_mod.app)
            async with httpx.AsyncClient(transport=transport, base_url="http://testserver") as ac:
                r_login = await ac.post(
                    "/api/auth/sandbox/login",
                    json={"email": "double.submit@sandbox.decision.ai", "name": "Double Submit"},
                )
                self.assertEqual(r_login.status_code, 200)
                cookie = r_login.cookies.get("decision_session")

                sid = (
                    await ac.post(
                        "/api/billing/checkout",
                        json={"plan_id": "pro"},
                        cookies={"decision_session": cookie},
                    )
                ).json()["session_id"]

                now_dt = db.utc_now()
                prev_m = now_dt.month - 1 if now_dt.month > 1 else 12
                prev_y = now_dt.year if now_dt.month > 1 else now_dt.year - 1
                for bad_expiry in (
                    {"exp_month": 0, "exp_year": 2030},
                    {"exp_month": 13, "exp_year": 2030},
                    {"exp_month": prev_m, "exp_year": prev_y},
                    {"exp_month": 12, "exp_year": 0},
                    {"exp_month": 12, "exp_year": -5},
                    {"exp_month": 12, "exp_year": 100},
                ):
                    r_bad = await ac.post(
                        "/api/billing/checkout/complete-sandbox",
                        json={"session_id": sid, "card_number": "4242424242424242", "cvc": "424", **bad_expiry},
                        cookies={"decision_session": cookie},
                    )
                    self.assertEqual(r_bad.status_code, 400, f"Expected 400 for {bad_expiry}, got {r_bad.status_code}")

                async def _submit():
                    return await ac.post(
                        "/api/billing/checkout/complete-sandbox",
                        json={"session_id": sid, "card_number": "4242424242424242", "exp_month": 12, "exp_year": 2030, "cvc": "424"},
                        cookies={"decision_session": cookie},
                    )

                res = await asyncio.gather(_submit(), _submit(), _submit())
                self.assertEqual(sorted(r.status_code for r in res), [200, 409, 409])

        asyncio.run(_run())

    def test_oauth_and_stripe_malformed_boundaries_and_decisions_jsonl_unchanged(self) -> None:
        decisions_path = decision_agent.DECISIONS_FILE
        before_hash = hashlib.sha256(decisions_path.read_bytes()).hexdigest() if decisions_path.exists() else None

        async def _run() -> None:
            transport = httpx.ASGITransport(app=app_mod.app)
            async with httpx.AsyncClient(transport=transport, base_url="http://testserver") as ac:
                for q in ("code=sandbox_alex&state=", "code=sandbox_alex&state=' OR '1'='1"):
                    r = await ac.get(f"/api/auth/google/callback?{q}", follow_redirects=False)
                    self.assertEqual(r.status_code, 400)

                past = (datetime.now(timezone.utc) - timedelta(seconds=1)).strftime("%Y-%m-%dT%H:%M:%SZ")
                with db.transaction() as conn:
                    conn.execute(
                        "INSERT INTO oauth_states (state, code_verifier, redirect_to, created_at, expires_at) VALUES (?, ?, ?, ?, ?)",
                        ("expired_challenger", "v", "/", past, past),
                    )
                self.assertEqual(
                    (await ac.get("/api/auth/google/callback?code=sandbox_alex&state=expired_challenger", follow_redirects=False)).status_code,
                    400,
                )

                now_ts = int(time.time())
                raw = b'{"id":"evt_chal_1","type":"unknown","data":{"object":{}}}'
                for bad_sig in ("", "t=1,t=2,v1=abc", f"t={now_ts + 301},v1=abc", billing.sign_stripe_payload(b"{}")):
                    r_wh = await ac.post("/api/billing/webhook", content=raw, headers={"stripe-signature": bad_sig})
                    self.assertEqual(r_wh.status_code, 400)

        asyncio.run(_run())
        after_hash = hashlib.sha256(decisions_path.read_bytes()).hexdigest() if decisions_path.exists() else None
        self.assertEqual(before_hash, after_hash)


if __name__ == "__main__":
    unittest.main()
