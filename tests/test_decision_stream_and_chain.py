# -*- coding: utf-8 -*-
"""
Black-box acceptance tests for POST /api/decide/stream across all 5 locales,
SSE event sequence, decision_chain 4-tier DAG structure, SaveDecisionRecordTool
non-mutation of workspace/decisions.jsonl, and GET /api/history/{decision_id}.
"""

from __future__ import annotations

import asyncio
import hashlib
import json
import os
import tempfile
import unittest
from pathlib import Path

from fastapi.testclient import TestClient

import app as app_mod
import db
import decision_agent


SUPPORTED_LOCALES = ("en", "ja", "ko", "zh-CN", "zh-TW")


def _parse_sse_events(body_text: str) -> list[dict]:
    events = []
    for block in body_text.split("\n\n"):
        for line in block.splitlines():
            if line.startswith("data: "):
                events.append(json.loads(line[6:]))
    return events


def _file_fingerprint(path: Path) -> tuple[bool, str | None]:
    if not path.exists():
        return False, None
    return True, hashlib.sha256(path.read_bytes()).hexdigest()


class TestDecisionStreamAndChain(unittest.TestCase):
    _ENV_KEYS = ("DECISION_DB_PATH", "AUTH_MODE", "GOOGLE_CLIENT_ID", "GOOGLE_CLIENT_SECRET")

    @classmethod
    def setUpClass(cls) -> None:
        cls._tmp_dir = tempfile.TemporaryDirectory(prefix="decision_test_stream_")
        cls._orig_env = {k: os.environ.get(k) for k in cls._ENV_KEYS}
        os.environ["DECISION_DB_PATH"] = str(Path(cls._tmp_dir.name) / "decision.db")
        os.environ["AUTH_MODE"] = "sandbox"
        os.environ.pop("GOOGLE_CLIENT_ID", None)
        os.environ.pop("GOOGLE_CLIENT_SECRET", None)
        db.init_db()

    @classmethod
    def tearDownClass(cls) -> None:
        for k, v in cls._orig_env.items():
            if v is None:
                os.environ.pop(k, None)
            else:
                os.environ[k] = v
        cls._tmp_dir.cleanup()

    def test_save_decision_record_tool_does_not_mutate_decisions_jsonl(self) -> None:
        decisions_path = decision_agent.DECISIONS_FILE
        before_exists, before_hash = _file_fingerprint(decisions_path)

        sink: dict = {}
        tool = decision_agent.SaveDecisionRecordTool(result_sink=sink)
        out = asyncio.run(
            tool.execute(
                title="Test Staging Only",
                category="Engineering",
                recommended_option="Option A",
                confidence=88,
                verdict="Use Option A.",
            )
        )
        parsed = json.loads(out)
        self.assertTrue(parsed["saved"])
        self.assertTrue(parsed["staged"])
        self.assertIn("save_decision_record", sink)

        after_exists, after_hash = _file_fingerprint(decisions_path)
        self.assertEqual((before_exists, before_hash), (after_exists, after_hash))

    def test_stream_all_5_locales_chain_structure_and_history_detail(self) -> None:
        decisions_path = decision_agent.DECISIONS_FILE
        before_exists, before_hash = _file_fingerprint(decisions_path)

        prompts_by_locale = {
            "en": "Should our 3-person startup build a custom backend or use managed cloud services?",
            "ja": "3人のスタートアップで1か月以内にMVPを出す場合、自社開発とマネージドクラウドのどちらを選ぶべき？",
            "ko": "3인 스타트업이 한 달 안에 MVP를 출시하려면 자체 백엔드 구축과 관리형 클라우드 중 무엇이 나을까?",
            "zh-CN": "3人团队要在1个月内上线MVP，自研后端还是采用托管云服务？",
            "zh-TW": "3人團隊要在1個月內上線MVP，自建後端還是採用託管雲端服務？",
        }

        observed_stage_titles: dict[str, str] = {}

        with TestClient(app_mod.app) as client:
            r_login = client.post("/api/auth/sandbox/login", json={"email": "stream.tester@sandbox.decision.ai"})
            self.assertEqual(r_login.status_code, 200)

            for loc in SUPPORTED_LOCALES:
                with self.subTest(locale=loc):
                    resp = client.post(
                        "/api/decide/stream",
                        json={"prompt": prompts_by_locale[loc], "force_demo": True, "locale": loc},
                    )
                    self.assertEqual(resp.status_code, 200)
                    events = _parse_sse_events(resp.text)
                    types = [e.get("type") for e in events]

                    self.assertIn("stage", types)
                    self.assertIn("tool_started", types)
                    self.assertIn("tool_completed", types)
                    self.assertIn("completed", types)

                    stage_names = {e.get("stage") for e in events if e.get("type") == "stage"}
                    self.assertEqual(stage_names, {"understand", "matrix", "risk_roi", "synthesize"})

                    understand_title = next(
                        e["title"] for e in events if e.get("type") == "stage" and e.get("stage") == "understand"
                    )
                    observed_stage_titles[loc] = understand_title

                    tools_started = {e.get("name") for e in events if e.get("type") == "tool_started"}
                    tools_completed = {e.get("name") for e in events if e.get("type") == "tool_completed"}
                    expected_tools = {"weighted_decision_matrix", "risk_roi_evaluator", "save_decision_record"}
                    self.assertEqual(tools_started, expected_tools)
                    self.assertEqual(tools_completed, expected_tools)

                    completed = [e for e in events if e.get("type") == "completed"][0]
                    decision = completed["decision"]
                    self.assertEqual(decision["locale"], loc)
                    rec_id = decision["record_id"]
                    self.assertTrue(rec_id.startswith("dec_"))

                    chain = decision.get("decision_chain")
                    self.assertIsInstance(chain, dict)
                    nodes = chain.get("nodes") or []
                    edges = chain.get("edges") or []

                    tiers = {int(n["tier"]) for n in nodes}
                    self.assertEqual(tiers, {1, 2, 3, 4})

                    branches = [n for n in nodes if n.get("kind") == "branch"]
                    self.assertGreaterEqual(len(branches), 2)
                    selected_branches = [b for b in branches if b.get("selected")]
                    self.assertEqual(len(selected_branches), 1)
                    self.assertEqual(selected_branches[0]["title"], decision["recommended_option"])
                    self.assertEqual(selected_branches[0]["rank"], 1)

                    risk_node = next(n for n in nodes if n.get("kind") == "risk_roi")
                    self.assertIn("roi_index", risk_node["details"])
                    self.assertIn("metrics", risk_node["details"])
                    self.assertIn("expected_upside", risk_node["details"]["metrics"])

                    outcome_node = next(n for n in nodes if n.get("kind") == "outcome")
                    self.assertEqual(outcome_node["details"]["recommended_option"], decision["recommended_option"])
                    self.assertEqual(outcome_node["details"]["confidence"], decision["confidence"])
                    self.assertTrue(len(outcome_node["details"]["action_plan"]) >= 1)

                    # Edges connect understand -> branches, selected branch -> risk_roi, risk_roi -> outcome
                    node_ids = {n["id"] for n in nodes}
                    for edge in edges:
                        self.assertIn(edge["from"], node_ids)
                        self.assertIn(edge["to"], node_ids)
                    self.assertTrue(
                        any(e["from"] == selected_branches[0]["id"] and e["to"] == "risk_roi" and e.get("selected") for e in edges)
                    )
                    self.assertTrue(
                        any(e["from"] == "risk_roi" and e["to"] == "outcome" and e.get("selected") for e in edges)
                    )

                    # History detail endpoint returns full decision + decision_chain
                    hist_detail = client.get(f"/api/history/{rec_id}")
                    self.assertEqual(hist_detail.status_code, 200)
                    h_data = hist_detail.json()
                    self.assertEqual(h_data["id"], rec_id)
                    self.assertEqual(h_data["decision"]["recommended_option"], decision["recommended_option"])
                    self.assertEqual(len(h_data["decision_chain"]["nodes"]), len(nodes))
                    self.assertEqual(len(h_data["decision_chain"]["edges"]), len(edges))

        # Each locale produced distinct localized stage labels
        self.assertEqual(len(set(observed_stage_titles.values())), len(SUPPORTED_LOCALES))

        # workspace/decisions.jsonl remained untouched throughout all streaming runs
        after_exists, after_hash = _file_fingerprint(decisions_path)
        self.assertEqual((before_exists, before_hash), (after_exists, after_hash))


if __name__ == "__main__":
    unittest.main()
