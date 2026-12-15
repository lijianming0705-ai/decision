# -*- coding: utf-8 -*-
"""
Black-box acceptance tests for Decision brand identity, nano-banana-pro logo
assets & provenance, favicon/HTML/API endpoints, secret non-leakage, and zero
legacy user-facing product naming.
"""

from __future__ import annotations

import hashlib
import json
import os
import re
import tempfile
import unittest
from pathlib import Path

from fastapi.testclient import TestClient
from PIL import Image

import app as app_mod
import db

BASE_DIR = Path(__file__).resolve().parent.parent


class TestBrandingAndAssets(unittest.TestCase):
    _ENV_KEYS = (
        "DECISION_DB_PATH",
        "AUTH_MODE",
        "GOOGLE_CLIENT_ID",
        "GOOGLE_CLIENT_SECRET",
        "STRIPE_SECRET_KEY",
        "STRIPE_WEBHOOK_SECRET",
        "AUTH_SECRET",
    )

    @classmethod
    def setUpClass(cls) -> None:
        cls._tmp_dir = tempfile.TemporaryDirectory(prefix="decision_test_brand_")
        cls._orig_env = {k: os.environ.get(k) for k in cls._ENV_KEYS}
        os.environ["DECISION_DB_PATH"] = str(Path(cls._tmp_dir.name) / "decision.db")
        os.environ["AUTH_MODE"] = "sandbox"
        db.init_db()

    @classmethod
    def tearDownClass(cls) -> None:
        for k, v in cls._orig_env.items():
            if v is None:
                os.environ.pop(k, None)
            else:
                os.environ[k] = v
        cls._tmp_dir.cleanup()

    def test_logo_and_favicon_assets_exist_with_expected_specs(self) -> None:
        expected_pngs = {
            "static/assets/decision-logo-raw.png": (1024, 1024),
            "static/assets/decision-logo.png": (256, 256),
            "static/assets/decision-logo-64.png": (64, 64),
            "static/favicon-32x32.png": (32, 32),
            "static/apple-touch-icon.png": (180, 180),
        }
        for rel, expected_size in expected_pngs.items():
            p = BASE_DIR / rel
            self.assertTrue(p.is_file(), f"Missing asset: {rel}")
            with Image.open(p) as im:
                self.assertEqual(im.format, "PNG", f"{rel} must be PNG")
                self.assertEqual(im.size, expected_size, f"{rel} size mismatch")

        ico_path = BASE_DIR / "static/favicon.ico"
        self.assertTrue(ico_path.is_file(), "Missing static/favicon.ico")
        with Image.open(ico_path) as ico:
            self.assertEqual(ico.format, "ICO")
            ico_sizes = set(ico.info.get("sizes") or set())
            self.assertTrue({(16, 16), (32, 32), (48, 48)}.issubset(ico_sizes), f"Unexpected ICO sizes: {ico_sizes}")

    def test_logo_provenance_records_nano_banana_pro_and_real_hashes(self) -> None:
        prov_md = BASE_DIR / "docs/LOGO_PROVENANCE.md"
        prov_json = BASE_DIR / "static/assets/logo-provenance.json"
        self.assertTrue(prov_md.is_file())
        self.assertTrue(prov_json.is_file())

        md_text = prov_md.read_text(encoding="utf-8")
        self.assertIn("nano-banana-pro", md_text)
        self.assertIn("meshy_text_to_image", md_text)

        data = json.loads(prov_json.read_text(encoding="utf-8"))
        self.assertEqual(data["brand"], "Decision")
        gen = data["generator"]
        self.assertEqual(gen["ai_model"], "nano-banana-pro")
        self.assertEqual(gen["mcp_tool"], "meshy_text_to_image")
        self.assertTrue(gen.get("task_id") and len(gen["task_id"]) >= 16)
        self.assertEqual(gen["status"], "SUCCEEDED")
        self.assertIn(gen["task_id"], md_text)

        for entry in data["outputs"].values():
            asset_path = BASE_DIR / entry["path"]
            self.assertTrue(asset_path.is_file(), f"Missing output {entry['path']}")
            actual_sha = hashlib.sha256(asset_path.read_bytes()).hexdigest()
            self.assertEqual(actual_sha, entry["sha256"], f"SHA mismatch for {entry['path']}")

    def test_http_branding_favicon_and_no_secret_leaks(self) -> None:
        sentinel_google_secret = "GOCSPX_SENTINEL_SECRET_DO_NOT_LEAK"
        sentinel_stripe_secret = "sk_test_SENTINEL_STRIPE_DO_NOT_LEAK"
        sentinel_webhook_secret = "whsec_SENTINEL_WEBHOOK_DO_NOT_LEAK"
        sentinel_auth_secret = "auth_SENTINEL_HMAC_SECRET_DO_NOT_LEAK_32CHARS"

        os.environ["GOOGLE_CLIENT_SECRET"] = sentinel_google_secret
        os.environ["STRIPE_SECRET_KEY"] = sentinel_stripe_secret
        os.environ["STRIPE_WEBHOOK_SECRET"] = sentinel_webhook_secret
        os.environ["AUTH_SECRET"] = sentinel_auth_secret

        with TestClient(app_mod.app) as client:
            r_home = client.get("/")
            self.assertEqual(r_home.status_code, 200)
            html = r_home.text
            self.assertIn("<title>Decision", html)
            self.assertIn("/static/assets/decision-logo.png", html)
            self.assertIn("/favicon.ico", html)
            self.assertIn("/static/favicon-32x32.png", html)
            self.assertIn("/static/apple-touch-icon.png", html)

            r_fav = client.get("/favicon.ico")
            self.assertEqual(r_fav.status_code, 200)
            self.assertGreater(len(r_fav.content), 100)

            r_status = client.get("/api/status")
            self.assertEqual(r_status.status_code, 200)
            status_raw = r_status.text
            status_json = r_status.json()
            self.assertEqual(status_json["brand"], "Decision")

            for secret in (
                sentinel_google_secret,
                sentinel_stripe_secret,
                sentinel_webhook_secret,
                sentinel_auth_secret,
            ):
                self.assertNotIn(secret, status_raw)
                self.assertNotIn(secret, html)

    def test_zero_legacy_nanobot_user_facing_branding(self) -> None:
        # Strict check on all user-facing frontend, config, SOUL, and launch scripts
        strict_paths = [
            BASE_DIR / "static/index.html",
            BASE_DIR / "static/css/app.css",
            BASE_DIR / "static/js/i18n.js",
            BASE_DIR / "static/js/chain-viz.js",
            BASE_DIR / "static/js/auth-billing.js",
            BASE_DIR / "workspace/SOUL.md",
            BASE_DIR / "start.bat",
        ]
        for p in strict_paths:
            text = p.read_text(encoding="utf-8")
            self.assertNotRegex(text, re.compile(r"nanobot", re.IGNORECASE), f"Legacy 'nanobot' found in {p}")

        cfg = json.loads((BASE_DIR / "config.json").read_text(encoding="utf-8"))
        self.assertEqual(cfg["agents"]["defaults"]["bot_name"], "Decision")

        # app.js may only reference internal API contract keys (nanobot_ready / nanobot_llm) or defensive regex
        app_js = (BASE_DIR / "static/js/app.js").read_text(encoding="utf-8")
        cleaned_js = re.sub(r"nanobot_ready|nanobot_llm|/nanobot/i", "", app_js)
        self.assertNotRegex(cleaned_js, re.compile(r"nanobot", re.IGNORECASE))

        # README.md may mention HKUDS/nanobot SDK and repo folder path, never legacy product brand
        readme = (BASE_DIR / "README.md").read_text(encoding="utf-8")
        self.assertIn("# Decision", readme)
        for legacy in ("Nanobot 智能决策工作台", "Nanobot 智能决策助手", "Nanobot Decision Workbench"):
            self.assertNotIn(legacy, readme)

        # User-facing UI strings in decision_agent.py and app.py must not contain Nanobot
        for py_rel in ("app.py", "decision_agent.py"):
            py_text = (BASE_DIR / py_rel).read_text(encoding="utf-8")
            for legacy in ("Nanobot 智能决策工作台", "Nanobot 智能决策助手", "Nanobot Decision", "Nanobot Local"):
                self.assertNotIn(legacy, py_text, f"Legacy '{legacy}' found in {py_rel}")


if __name__ == "__main__":
    unittest.main()
