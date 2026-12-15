# -*- coding: utf-8 -*-
"""
Decision — Core Agent & Custom Decision Tools Engine.

Built on HKUDS/nanobot (nanobot-ai) Python SDK:
  - Uses Nanobot.from_runtime_config(Config) / AgentLoop.from_config(...)
  - Registers 3 decision tools via ToolRegistry
  - Captures reasoning & tool execution timing via AgentHook (DecisionTraceHook)
  - Streams structured SSE events and constructs interactive decision_chain DAGs
  - Supports 5 locales (en, ja, ko, zh-CN, zh-TW) and tiktoken fallback metering
"""

from __future__ import annotations

import asyncio
import json
import re
import time
import uuid
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, AsyncIterator

import tiktoken
from nanobot import (
    Nanobot,
    STREAM_EVENT_REASONING_DELTA,
    STREAM_EVENT_RUN_COMPLETED,
    STREAM_EVENT_RUN_FAILED,
    STREAM_EVENT_TEXT_DELTA,
    STREAM_EVENT_TOOL_COMPLETED,
    STREAM_EVENT_TOOL_FAILED,
    STREAM_EVENT_TOOL_STARTED,
)
from nanobot.agent.hook import AgentHook, AgentHookContext
from nanobot.agent.loop import AgentLoop
from nanobot.agent.tools.base import Tool
from nanobot.agent.tools.registry import ToolRegistry
from nanobot.config.schema import Config
from nanobot.prompt_assembly import build_context_builder

from antigravity_provider import (
    AntigravityCLIProvider,
    DEFAULT_AGY_MODEL,
    list_agy_models,
    resolve_agy_binary,
)

AGY_PROVIDER_ALIASES = {"antigravity_cli", "antigravity", "antigravitycli", "agy", "-gy", "gy"}
SUPPORTED_LOCALES = ("en", "ja", "ko", "zh-CN", "zh-TW")

BASE_DIR = Path(__file__).resolve().parent
CONFIG_PATH = BASE_DIR / "config.json"
WORKSPACE_DIR = BASE_DIR / "workspace"
DECISIONS_FILE = WORKSPACE_DIR / "decisions.jsonl"

_CL100K_ENC: tiktoken.Encoding | None = None


def _count_tokens(text: str) -> int:
    global _CL100K_ENC
    if not text:
        return 0
    if _CL100K_ENC is None:
        _CL100K_ENC = tiktoken.get_encoding("cl100k_base")
    return len(_CL100K_ENC.encode(text))


def normalize_locale(locale: str | None) -> str:
    if not locale or not isinstance(locale, str):
        return "en"
    raw = locale.strip()
    if raw in SUPPORTED_LOCALES:
        return raw
    low = raw.lower().replace("_", "-")
    if low in ("zh-tw", "zh-hk", "zh-mo") or low.startswith("zh-hant"):
        return "zh-TW"
    if low.startswith("zh"):
        return "zh-CN"
    if low.startswith("ja"):
        return "ja"
    if low.startswith("ko"):
        return "ko"
    return "en"


# ---------------------------------------------------------------------------
# Localization tables (en, ja, ko, zh-CN, zh-TW)
# ---------------------------------------------------------------------------
STAGE_META_BY_LOCALE: dict[str, dict[str, tuple[int, str]]] = {
    "en": {
        "understand": (1, "Frame Problem & Constraints"),
        "matrix": (2, "Weighted Matrix Scoring"),
        "risk_roi": (3, "Risk & ROI Evaluation"),
        "synthesize": (4, "Final Verdict Synthesis"),
    },
    "ja": {
        "understand": (1, "課題と制約の整理"),
        "matrix": (2, "加重スコア評価"),
        "risk_roi": (3, "リスク・ROI 検証"),
        "synthesize": (4, "最終意思決定の統合"),
    },
    "ko": {
        "understand": (1, "문제 및 제약 구조화"),
        "matrix": (2, "가중치 매트릭스 평가"),
        "risk_roi": (3, "리스크 및 ROI 검증"),
        "synthesize": (4, "최종 의사결정 도출"),
    },
    "zh-CN": {
        "understand": (1, "理解问题与约束"),
        "matrix": (2, "多维加权评分推演"),
        "risk_roi": (3, "风险与 ROI 评估"),
        "synthesize": (4, "综合决策生成"),
    },
    "zh-TW": {
        "understand": (1, "理解問題與約束"),
        "matrix": (2, "多維加權評分推演"),
        "risk_roi": (3, "風險與 ROI 評估"),
        "synthesize": (4, "綜合決策生成"),
    },
}

STAGE_META = STAGE_META_BY_LOCALE["en"]

TOOL_META_BY_LOCALE: dict[str, dict[str, tuple[str, str]]] = {
    "en": {
        "weighted_decision_matrix": ("Weighted Decision Matrix", "matrix"),
        "risk_roi_evaluator": ("Risk & ROI Evaluator", "risk_roi"),
        "save_decision_record": ("Decision Record Staging", "synthesize"),
    },
    "ja": {
        "weighted_decision_matrix": ("加重意思決定マトリクス", "matrix"),
        "risk_roi_evaluator": ("リスク・ROI 評価器", "risk_roi"),
        "save_decision_record": ("意思決定レコード準備", "synthesize"),
    },
    "ko": {
        "weighted_decision_matrix": ("가중 의사결정 매트릭스", "matrix"),
        "risk_roi_evaluator": ("리스크 및 ROI 평가기", "risk_roi"),
        "save_decision_record": ("의사결정 기록 준비", "synthesize"),
    },
    "zh-CN": {
        "weighted_decision_matrix": ("多维加权决策矩阵", "matrix"),
        "risk_roi_evaluator": ("风险与 ROI 评估", "risk_roi"),
        "save_decision_record": ("决策记录暂存", "synthesize"),
    },
    "zh-TW": {
        "weighted_decision_matrix": ("多維加權決策矩陣", "matrix"),
        "risk_roi_evaluator": ("風險與 ROI 評估", "risk_roi"),
        "save_decision_record": ("決策紀錄暫存", "synthesize"),
    },
}

TOOL_META = TOOL_META_BY_LOCALE["en"]

POSTURE_TEXT: dict[str, dict[str, str]] = {
    "en": {
        "cautious": "Cautious pilot (high irreversible risk — validate at small scale first)",
        "decisive": "Proceed decisively (strong upside-to-risk margin)",
        "phased": "Phased rollout (set explicit milestone stop-loss gates)",
    },
    "ja": {
        "cautious": "慎重なパイロット検証（不可逆リスクが高いため小規模検証を優先）",
        "decisive": "積極的に推進（高い ROI と十分な安全余裕）",
        "phased": "段階的推進（明確なマイルストーンと撤退基準を設定）",
    },
    "ko": {
        "cautious": "신중한 파일럿 검증 (비가역적 리스크가 높아 소규모 검증 우선)",
        "decisive": "적극 추진 (높은 수익성 대비 안정적 안전 마진)",
        "phased": "단계적 추진 (명확한 마일스톤 및 손절 기준 설정)",
    },
    "zh-CN": {
        "cautious": "谨慎试水（高不可逆风险，务必先做小范围验证）",
        "decisive": "果断推进（高性价比与安全边际）",
        "phased": "分阶段推进（设好里程碑止损点）",
    },
    "zh-TW": {
        "cautious": "謹慎試水（高不可逆風險，務必先做小範圍驗證）",
        "decisive": "果斷推進（高性價比與安全邊際）",
        "phased": "分階段推進（設好里程碑停損點）",
    },
}

LOCALE_UI_STRINGS: dict[str, dict[str, str]] = {
    "en": {
        "demo_engine": "Decision Local Engine (Demo)",
        "demo_status": "No cloud API key configured — running Decision Local Engine (Demo). Add a model key in Settings to use a live LLM.",
        "live_status": "Starting Decision Agent ({engine}), orchestrating decision tools for deep analysis...",
        "understand_active": "Extracting core goals, constraints, and candidate options...",
        "understand_done": "Identified [{category}], structured {n_opts} options and {n_crit} weighted criteria",
        "understand_tools_done": "Decomposed {n_opts} options across {n_crit} criteria",
        "understand_generic_done": "Problem structured; invoking quantitative decision tools",
        "matrix_active": "Running weighted multi-criteria scoring matrix...",
        "risk_active": "Evaluating risk and ROI for top option '{winner}'...",
        "synth_active": "Synthesizing quantified results, action plan, and decision record...",
        "synth_archive": "Archiving final decision verdict...",
        "synth_done": "Decision generated — recommended '{winner}' ({confidence}% confidence)",
        "stage_done": "Completed",
        "selected_edge": "Selected",
        "verdict_tpl": "Based on multi-criteria scoring and risk analysis, '{winner}' is recommended (score {score}, leading by {margin} pts). Posture: {posture}.",
        "summary_tpl": "Evaluated {n_opts} options across {n_crit} weighted criteria with risk hedging for: '{prompt}'.",
        "narrative_tpl": "### Final Verdict\n{verdict}\n\n- **Recommended Option**: {winner} (**{confidence}%** confidence)\n- **First Action**: {step} ({timeframe})\n",
        "fallback_error": "Decision Agent ({engine}) encountered an error ({exc}); switched to Decision Local Engine.",
        "default_option": "Recommended Option",
        "default_category": "Strategic Decision",
        "default_severity": "Medium",
        "default_timeframe": "Immediate",
        "llm_lang": "Respond in English for all JSON string values (title, category, summary, verdict, option names/pros/cons/fit_scenario, criteria names, risks, action_plan).",
    },
    "ja": {
        "demo_engine": "Decision ローカル推論エンジン（デモ）",
        "demo_status": "クラウド API キー未設定のため Decision ローカル推論エンジン（デモ）で実行しています。設定からモデルキーを追加すると本番 LLM に切り替わります。",
        "live_status": "Decision エージェント（{engine}）を起動し、意思決定ツールで分析を実行しています……",
        "understand_active": "課題・制約条件・選択肢候補を抽出しています……",
        "understand_done": "【{category}】として {n_opts} 件の選択肢と {n_crit} 項目の評価軸を構造化しました",
        "understand_tools_done": "{n_opts} 件の選択肢と {n_crit} 項目の評価軸を分解しました",
        "understand_generic_done": "問題構造の整理が完了し、定量評価ツールを呼び出します",
        "matrix_active": "加重マルチ基準スコアを計算しています……",
        "risk_active": "最有力案「{winner}」のリスクと ROI を評価しています……",
        "synth_active": "定量結果・アクションプラン・決定レコードを統合しています……",
        "synth_archive": "最終決定をレコードに保存しています……",
        "synth_done": "意思決定案を生成しました — 推奨「{winner}」（信頼度 {confidence}%）",
        "stage_done": "完了",
        "selected_edge": "採用",
        "verdict_tpl": "多軸加重評価とリスク分析の結果、「{winner}」を最優先で推奨します（総合 {score} 点、次点差 {margin} 点）。実行方針：{posture}。",
        "summary_tpl": "「{prompt}」について、{n_crit} 項目の加重基準で {n_opts} 案を定量評価・リスク検証しました。",
        "narrative_tpl": "### 最終判断\n{verdict}\n\n- **推奨案**：{winner}（信頼度 **{confidence}%**）\n- **最初のアクション**：{step}（{timeframe}）\n",
        "fallback_error": "Decision エージェント（{engine}）の実行に失敗しました（{exc}）。ローカル推論エンジンへ自動切替しました。",
        "default_option": "推奨案",
        "default_category": "総合意思決定",
        "default_severity": "中",
        "default_timeframe": "直近",
        "llm_lang": "All JSON string values (title, category, summary, verdict, option names/pros/cons/fit_scenario, criteria names, risks, action_plan) MUST be written in natural Japanese (日本語).",
    },
    "ko": {
        "demo_engine": "Decision 로컬 의사결정 엔진 (데모)",
        "demo_status": "클라우드 API 키가 설정되지 않아 Decision 로컬 엔진(데모)으로 실행합니다. 설정에서 모델 키를 입력하면 실시간 LLM으로 전환됩니다.",
        "live_status": "Decision 에이전트({engine})를 시작하여 의사결정 도구를 실행하고 있습니다...",
        "understand_active": "핵심 목표, 제약 조건 및 대안 후보를 추출하고 있습니다...",
        "understand_done": "[{category}] 유형으로 {n_opts}개 대안과 {n_crit}개 가중 기준을 구조화했습니다",
        "understand_tools_done": "{n_opts}개 대안과 {n_crit}개 평가 기준을 도출했습니다",
        "understand_generic_done": "문제 구조화가 완료되어 정량 평가 도구를 실행합니다",
        "matrix_active": "다기준 가중 점수 매트릭스를 계산하고 있습니다...",
        "risk_active": "최우선 대안 '{winner}'의 리스크와 ROI를 평가하고 있습니다...",
        "synth_active": "정량 결과, 실행 계획 및 의사결정 기록을 통합하고 있습니다...",
        "synth_archive": "최종 의사결정 결론을 저장하고 있습니다...",
        "synth_done": "의사결정 완료 — 추천 '{winner}' (신뢰도 {confidence}%)",
        "stage_done": "완료",
        "selected_edge": "선택됨",
        "verdict_tpl": "다기준 가중 평가 및 리스크 분석 결과 '{winner}'을(를) 우선 추천합니다 (종합 {score}점, 2위 대비 +{margin}점). 실행 자세: {posture}.",
        "summary_tpl": "'{prompt}'에 대해 {n_crit}개 가중 기준으로 {n_opts}개 대안을 정량 평가하고 리스크를 분석했습니다.",
        "narrative_tpl": "### 최종 결론\n{verdict}\n\n- **추천 대안**: {winner} (신뢰도 **{confidence}%**)\n- **첫 번째 실행 단계**: {step} ({timeframe})\n",
        "fallback_error": "Decision 에이전트({engine}) 호출에 실패하여({exc}) 로컬 엔진으로 자동 전환되었습니다.",
        "default_option": "추천 대안",
        "default_category": "전략 의사결정",
        "default_severity": "보통",
        "default_timeframe": "단기",
        "llm_lang": "All JSON string values (title, category, summary, verdict, option names/pros/cons/fit_scenario, criteria names, risks, action_plan) MUST be written in natural Korean (한국어).",
    },
    "zh-CN": {
        "demo_engine": "Decision 本地决策工具链（演示模式）",
        "demo_status": "当前未配置云端 API Key，已自动启用「Decision 本地决策工具链（演示模式）」——可在设置中填入模型 Key 切换真 LLM Agent。",
        "live_status": "正在启动 Decision Agent（{engine}），自主调度决策工具进行深度分析……",
        "understand_active": "正在提炼核心问题、约束条件与候选方案……",
        "understand_done": "已识别【{category}】，拆解 {n_opts} 个方案与 {n_crit} 项评估维度",
        "understand_tools_done": "已拆解 {n_opts} 个候选方案与 {n_crit} 项评估维度",
        "understand_generic_done": "已完成问题拆解，开始调用决策工具进行量化推演",
        "matrix_active": "正在执行多维加权评分矩阵计算……",
        "risk_active": "正在评估首选方案「{winner}」的风险与 ROI……",
        "synth_active": "正在综合量化结果、生成行动清单并归档决策……",
        "synth_archive": "正在暂存最终决策结论……",
        "synth_done": "已生成结构化决策方案，推荐「{winner}」（信心 {confidence}%）",
        "stage_done": "已完成",
        "selected_edge": "已选",
        "verdict_tpl": "综合多维度加权评分与风险评估，建议优先选择「{winner}」（综合得分 {score} 分，领先第二名 {margin} 分）。执行姿态：{posture}。",
        "summary_tpl": "围绕「{prompt}」，基于 {n_crit} 项核心权重维度对 {n_opts} 个方案完成量化评估与风险对冲分析。",
        "narrative_tpl": "### 最终裁决\n{verdict}\n\n- **首选方案**：{winner}（信心指数 **{confidence}%**）\n- **下一步第一步**：{step}（{timeframe}）\n",
        "fallback_error": "Decision Agent（{engine}）调用失败（{exc}），已自动回退到本地决策工具链供参考。",
        "default_option": "推荐方案",
        "default_category": "综合决策",
        "default_severity": "中",
        "default_timeframe": "近期",
        "llm_lang": "All JSON string values (title, category, summary, verdict, option names/pros/cons/fit_scenario, criteria names, risks, action_plan) MUST be written in Simplified Chinese (简体中文).",
    },
    "zh-TW": {
        "demo_engine": "Decision 本地決策工具鏈（示範模式）",
        "demo_status": "目前未設定雲端 API Key，已自動啟用「Decision 本地決策工具鏈（示範模式）」——可在設定中填入模型 Key 切換真實 LLM Agent。",
        "live_status": "正在啟動 Decision Agent（{engine}），自主調度決策工具進行深度分析……",
        "understand_active": "正在提煉核心問題、約束條件與候選方案……",
        "understand_done": "已識別【{category}】，拆解 {n_opts} 個方案與 {n_crit} 項評估維度",
        "understand_tools_done": "已拆解 {n_opts} 個候選方案與 {n_crit} 項評估維度",
        "understand_generic_done": "已完成問題拆解，開始呼叫決策工具進行量化推演",
        "matrix_active": "正在執行多維加權評分矩陣計算……",
        "risk_active": "正在評估首選方案「{winner}」的風險與 ROI……",
        "synth_active": "正在綜合量化結果、生成行動清單並歸檔決策……",
        "synth_archive": "正在暫存最終決策結論……",
        "synth_done": "已生成結構化決策方案，推薦「{winner}」（信心 {confidence}%）",
        "stage_done": "已完成",
        "selected_edge": "已選",
        "verdict_tpl": "綜合多維度加權評分與風險評估，建議優先選擇「{winner}」（綜合得分 {score} 分，領先第二名 {margin} 分）。執行姿態：{posture}。",
        "summary_tpl": "圍繞「{prompt}」，基於 {n_crit} 項核心權重維度對 {n_opts} 個方案完成量化評估與風險對沖分析。",
        "narrative_tpl": "### 最終裁決\n{verdict}\n\n- **首選方案**：{winner}（信心指數 **{confidence}%**）\n- **下一步第一步**：{step}（{timeframe}）\n",
        "fallback_error": "Decision Agent（{engine}）呼叫失敗（{exc}），已自動回退至本地決策工具鏈供參考。",
        "default_option": "推薦方案",
        "default_category": "綜合決策",
        "default_severity": "中",
        "default_timeframe": "近期",
        "llm_lang": "All JSON string values (title, category, summary, verdict, option names/pros/cons/fit_scenario, criteria names, risks, action_plan) MUST be written in Traditional Chinese (繁體中文).",
    },
}


def _ui_str(locale: str, key: str, **kwargs: Any) -> str:
    loc = normalize_locale(locale)
    tpl = LOCALE_UI_STRINGS.get(loc, LOCALE_UI_STRINGS["en"]).get(key, LOCALE_UI_STRINGS["en"].get(key, ""))
    return tpl.format(**kwargs) if kwargs else tpl


# ---------------------------------------------------------------------------
# 1. Decision Tools (extending nanobot.agent.tools.base.Tool)
# ---------------------------------------------------------------------------
class WeightedDecisionMatrixTool(Tool):
    """Multi-criteria weighted decision matrix scoring tool."""

    def __init__(self, result_sink: dict[str, dict[str, Any]] | None = None) -> None:
        self._result_sink = result_sink

    @property
    def name(self) -> str:
        return "weighted_decision_matrix"

    @property
    def description(self) -> str:
        return (
            "Quantitatively score multiple candidate options across weighted criteria, "
            "outputting normalized 0-100 scores, ranking, and lead margin."
        )

    @property
    def read_only(self) -> bool:
        return True

    @property
    def parameters(self) -> dict[str, Any]:
        return {
            "type": "object",
            "properties": {
                "criteria": {
                    "type": "array",
                    "description": "Evaluation criteria with name and positive weight",
                    "items": {
                        "type": "object",
                        "properties": {
                            "name": {"type": "string"},
                            "weight": {"type": "number"},
                        },
                        "required": ["name", "weight"],
                    },
                },
                "options": {
                    "type": "array",
                    "description": "Candidate options with name and criteria-to-score (0-10) mapping",
                    "items": {
                        "type": "object",
                        "properties": {
                            "name": {"type": "string"},
                            "scores": {
                                "type": "object",
                                "additionalProperties": {"type": "number"},
                            },
                        },
                        "required": ["name", "scores"],
                    },
                },
            },
            "required": ["criteria", "options"],
        }

    async def execute(self, **kwargs: Any) -> str:
        criteria = kwargs.get("criteria") or []
        options = kwargs.get("options") or []
        total_weight = sum(max(0.0, float(c.get("weight", 0))) for c in criteria) or 1.0
        norm_criteria = [
            {"name": c["name"], "weight": round(max(0.0, float(c.get("weight", 0))) / total_weight, 4)}
            for c in criteria
        ]

        ranked = []
        for opt in options:
            scores_map = opt.get("scores") or {}
            weighted_sum = 0.0
            breakdown = {}
            for c in norm_criteria:
                raw = float(scores_map.get(c["name"], 5.0))
                raw = max(0.0, min(10.0, raw))
                contrib = raw * c["weight"] * 10.0
                weighted_sum += contrib
                breakdown[c["name"]] = round(raw, 1)
            ranked.append({
                "name": opt["name"],
                "total_score": round(weighted_sum, 1),
                "breakdown": breakdown,
            })

        ranked.sort(key=lambda x: x["total_score"], reverse=True)
        winner = ranked[0] if ranked else None
        margin = round(ranked[0]["total_score"] - ranked[1]["total_score"], 1) if len(ranked) >= 2 else 0.0
        payload = {
            "normalized_criteria": norm_criteria,
            "ranking": ranked,
            "winner": winner["name"] if winner else "",
            "lead_margin": margin,
        }
        if self._result_sink is not None:
            self._result_sink[self.name] = payload
        return json.dumps(payload, ensure_ascii=False)


class RiskRoiEvaluatorTool(Tool):
    """Risk, resource cost, ROI, and reversibility evaluator tool."""

    def __init__(self, result_sink: dict[str, dict[str, Any]] | None = None, locale: str = "en") -> None:
        self._result_sink = result_sink
        self._locale = normalize_locale(locale)

    @property
    def name(self) -> str:
        return "risk_roi_evaluator"

    @property
    def description(self) -> str:
        return (
            "Evaluate expected upside, resource cost, execution risk, and reversibility "
            "for the leading option, returning an ROI index, confidence, and execution posture."
        )

    @property
    def read_only(self) -> bool:
        return True

    @property
    def parameters(self) -> dict[str, Any]:
        return {
            "type": "object",
            "properties": {
                "option_name": {"type": "string", "description": "Name of option to evaluate"},
                "expected_upside": {"type": "number", "description": "Expected upside/value (1-10)"},
                "resource_cost": {"type": "number", "description": "Money/time/effort cost (1-10, higher = costlier)"},
                "risk_level": {"type": "number", "description": "Failure/uncertainty risk (1-10, higher = riskier)"},
                "reversibility": {"type": "number", "description": "Reversibility/exit ease (1-10, higher = easier)"},
            },
            "required": ["option_name", "expected_upside", "resource_cost", "risk_level", "reversibility"],
        }

    async def execute(self, **kwargs: Any) -> str:
        upside = max(1.0, min(10.0, float(kwargs.get("expected_upside", 7))))
        cost = max(1.0, min(10.0, float(kwargs.get("resource_cost", 5))))
        risk = max(1.0, min(10.0, float(kwargs.get("risk_level", 5))))
        rev = max(1.0, min(10.0, float(kwargs.get("reversibility", 7))))

        roi_index = round((upside * 0.45 + rev * 0.25 + (11 - cost) * 0.15 + (11 - risk) * 0.15) * 10, 1)
        confidence = int(max(45, min(96, round(roi_index))))
        postures = POSTURE_TEXT.get(self._locale, POSTURE_TEXT["en"])
        if risk >= 7.5 and rev <= 4:
            posture = postures["cautious"]
        elif roi_index >= 75:
            posture = postures["decisive"]
        else:
            posture = postures["phased"]

        payload = {
            "option_name": kwargs.get("option_name", ""),
            "roi_index": roi_index,
            "recommended_confidence": confidence,
            "posture": posture,
            "metrics": {
                "expected_upside": upside,
                "resource_cost": cost,
                "risk_level": risk,
                "reversibility": rev,
            },
        }
        if self._result_sink is not None:
            self._result_sink[self.name] = payload
        return json.dumps(payload, ensure_ascii=False)


class SaveDecisionRecordTool(Tool):
    """
    Staging-only decision archive tool.
    Generates a record ID and populates result_sink for SQLite persistence in app.py
    without writing directly to workspace/decisions.jsonl.
    """

    def __init__(
        self,
        store_path: Path = DECISIONS_FILE,
        result_sink: dict[str, dict[str, Any]] | None = None,
    ) -> None:
        self._store_path = store_path
        self._result_sink = result_sink

    @property
    def name(self) -> str:
        return "save_decision_record"

    @property
    def description(self) -> str:
        return "Stage the final decision title, category, recommended option, confidence, and verdict for persistence."

    @property
    def parameters(self) -> dict[str, Any]:
        return {
            "type": "object",
            "properties": {
                "title": {"type": "string"},
                "category": {"type": "string"},
                "recommended_option": {"type": "string"},
                "confidence": {"type": "integer"},
                "verdict": {"type": "string"},
            },
            "required": ["title", "category", "recommended_option", "confidence", "verdict"],
        }

    async def execute(self, **kwargs: Any) -> str:
        record_id = f"dec_{uuid.uuid4().hex[:8]}"
        entry = {
            "id": record_id,
            "created_at": datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ"),
            "title": str(kwargs.get("title") or "Untitled Decision"),
            "category": str(kwargs.get("category") or "General"),
            "recommended_option": str(kwargs.get("recommended_option") or ""),
            "confidence": int(kwargs.get("confidence", 80)),
            "verdict": str(kwargs.get("verdict") or ""),
        }
        payload = {"saved": True, "staged": True, "record_id": record_id, "entry": entry}
        if self._result_sink is not None:
            self._result_sink[self.name] = payload
        return json.dumps(payload, ensure_ascii=False)


# ---------------------------------------------------------------------------
# 2. AgentHook — Trace reasoning iterations & tool execution latency
# ---------------------------------------------------------------------------
class DecisionTraceHook(AgentHook):
    def __init__(self) -> None:
        super().__init__()
        self.trace: list[dict[str, Any]] = []
        self._iter_start = 0.0

    async def before_iteration(self, context: AgentHookContext) -> None:
        self._iter_start = time.perf_counter()

    async def before_execute_tools(self, context: AgentHookContext) -> None:
        for tc in context.tool_calls or []:
            self.trace.append({
                "iteration": context.iteration,
                "tool": tc.name,
                "arguments": tc.arguments,
            })

    async def after_iteration(self, context: AgentHookContext) -> None:
        elapsed_ms = round((time.perf_counter() - self._iter_start) * 1000, 1)
        self.trace.append({
            "iteration": context.iteration,
            "elapsed_ms": elapsed_ms,
        })


# ---------------------------------------------------------------------------
# 3. Config helpers & Nanobot SDK construction
# ---------------------------------------------------------------------------
def load_raw_config() -> dict[str, Any]:
    if not CONFIG_PATH.exists():
        return {}
    return json.loads(CONFIG_PATH.read_text(encoding="utf-8"))


def save_raw_config(data: dict[str, Any]) -> None:
    CONFIG_PATH.write_text(json.dumps(data, ensure_ascii=False, indent=2), encoding="utf-8")


def is_agy_provider(provider: str | None) -> bool:
    return (provider or "").strip().lower() in AGY_PROVIDER_ALIASES


def has_configured_llm(raw_cfg: dict[str, Any] | None = None) -> tuple[bool, str, str]:
    """Check whether config.json points to an available LLM provider."""
    cfg = raw_cfg if raw_cfg is not None else load_raw_config()
    defaults = (cfg.get("agents") or {}).get("defaults") or {}
    provider = defaults.get("provider", "antigravity_cli")
    model = defaults.get("model", DEFAULT_AGY_MODEL)

    if is_agy_provider(provider):
        agy_cfg = cfg.get("antigravity_cli") or {}
        exe = resolve_agy_binary(agy_cfg.get("binary_path"))
        return bool(exe), "antigravity_cli", model or agy_cfg.get("model") or DEFAULT_AGY_MODEL

    providers = cfg.get("providers") or {}
    p_cfg = providers.get(provider) or {}
    api_key = (p_cfg.get("api_key") or "").strip()
    if provider == "ollama":
        return bool((p_cfg.get("api_base") or "").strip()), provider, model
    return bool(api_key), provider, model


def build_nanobot_instance(
    tool_result_sink: dict[str, dict[str, Any]] | None = None,
    locale: str = "en",
) -> Nanobot:
    """Build Nanobot runtime instance from config.json and register the 3 decision tools."""
    WORKSPACE_DIR.mkdir(parents=True, exist_ok=True)
    raw = load_raw_config()
    defaults = raw.setdefault("agents", {}).setdefault("defaults", {})
    defaults["workspace"] = str(WORKSPACE_DIR)
    provider_name = defaults.get("provider", "antigravity_cli")
    model_name = defaults.get("model", DEFAULT_AGY_MODEL)

    decision_tools = (
        WeightedDecisionMatrixTool(result_sink=tool_result_sink),
        RiskRoiEvaluatorTool(result_sink=tool_result_sink, locale=locale),
        SaveDecisionRecordTool(result_sink=tool_result_sink),
    )

    if is_agy_provider(provider_name):
        agy_cfg = raw.get("antigravity_cli") or {}
        agy_provider = AntigravityCLIProvider(
            model=model_name or agy_cfg.get("model") or DEFAULT_AGY_MODEL,
            agy_path=agy_cfg.get("binary_path") or None,
            effort=agy_cfg.get("effort") or None,
            workspace=str(WORKSPACE_DIR),
        )
        clean_raw = {k: v for k, v in raw.items() if k != "antigravity_cli"}
        clean_defaults = dict(clean_raw.get("agents", {}).get("defaults", {}))
        clean_defaults["provider"] = "auto"
        clean_defaults["model"] = agy_provider.get_default_model()
        clean_raw["agents"] = {"defaults": clean_defaults}
        config = Config.model_validate(clean_raw)

        tools = ToolRegistry()
        for tool in decision_tools:
            tools.register(tool)

        loop = AgentLoop.from_config(
            config,
            tool_registry=tools,
            context_builder=build_context_builder(config),
            provider=agy_provider,
        )
        return Nanobot(loop, config=config)

    clean_raw = {k: v for k, v in raw.items() if k != "antigravity_cli"}
    config = Config.model_validate(clean_raw)
    bot = Nanobot.from_runtime_config(config)
    for tool in decision_tools:
        bot.tool_registry.register(tool)
    return bot


def _get_stage_meta(stage: str, locale: str = "en") -> tuple[int, str]:
    loc = normalize_locale(locale)
    table = STAGE_META_BY_LOCALE.get(loc, STAGE_META_BY_LOCALE["en"])
    return table.get(stage, (1, stage))


def _get_tool_meta(name: str, locale: str = "en", fallback_stage: str = "understand") -> tuple[str, str]:
    loc = normalize_locale(locale)
    table = TOOL_META_BY_LOCALE.get(loc, TOOL_META_BY_LOCALE["en"])
    return table.get(name, (name, fallback_stage))


def _make_stage_event(
    stage: str,
    status: str,
    summary: str = "",
    data: dict[str, Any] | None = None,
    locale: str = "en",
) -> dict[str, Any]:
    index, title = _get_stage_meta(stage, locale)
    return {
        "type": "stage",
        "stage": stage,
        "index": index,
        "total": len(STAGE_META),
        "title": title,
        "status": status,
        "summary": summary,
        "data": data or {},
    }


def _parse_tool_result(raw: Any) -> Any:
    if isinstance(raw, dict):
        return raw
    if isinstance(raw, str):
        text = raw.strip()
        if text.startswith("{") or text.startswith("["):
            try:
                return json.loads(text)
            except Exception:
                return raw
    return raw


def _summarize_tool_start(name: str, args: dict[str, Any], locale: str = "en") -> str:
    loc = normalize_locale(locale)
    criteria = args.get("criteria") or []
    options = args.get("options") or []
    opt_name = args.get("option_name") or _ui_str(loc, "default_option")
    title = args.get("title") or "Decision"

    if loc == "en":
        if name == "weighted_decision_matrix":
            return f"Scoring {len(options)} options across {len(criteria)} weighted criteria..."
        if name == "risk_roi_evaluator":
            return f"Evaluating upside, cost, risk, and reversibility for '{opt_name}'..."
        if name == "save_decision_record":
            return f"Staging decision record '{title}'..."
        return f"Running tool {name}..."
    if loc == "ja":
        if name == "weighted_decision_matrix":
            return f"{len(criteria)} 項目の評価軸で {len(options)} 件の選択肢を定量スコア化しています……"
        if name == "risk_roi_evaluator":
            return f"「{opt_name}」の期待リターン・コスト・リスク・可逆性を評価しています……"
        if name == "save_decision_record":
            return f"「{title}」の意思決定レコードを準備しています……"
        return f"ツール {name} を実行中……"
    if loc == "ko":
        if name == "weighted_decision_matrix":
            return f"{len(criteria)}개 가중 기준으로 {len(options)}개 대안을 정량 평가하고 있습니다..."
        if name == "risk_roi_evaluator":
            return f"'{opt_name}'의 기대 수익, 비용, 리스크 및 가역성을 평가하고 있습니다..."
        if name == "save_decision_record":
            return f"'{title}' 의사결정 기록을 준비하고 있습니다..."
        return f"도구 {name} 실행 중..."
    if loc == "zh-TW":
        if name == "weighted_decision_matrix":
            return f"正在按 {len(criteria)} 個權重維度對 {len(options)} 個候選方案進行量化打分……"
        if name == "risk_roi_evaluator":
            return f"正在評估「{opt_name}」的收益潛力、資源成本、風險等級與可逆性……"
        if name == "save_decision_record":
            return f"正在暫存「{title}」決策紀錄……"
        return f"正在執行工具 {name}……"
    # zh-CN
    if name == "weighted_decision_matrix":
        return f"正在按 {len(criteria)} 个权重维度对 {len(options)} 个候选方案进行量化打分……"
    if name == "risk_roi_evaluator":
        return f"正在评估「{opt_name}」的收益潜力、资源成本、风险等级与可逆性……"
    if name == "save_decision_record":
        return f"正在暂存「{title}」决策记录……"
    return f"正在执行工具 {name}……"


def _summarize_tool_result(name: str, res: Any, locale: str = "en") -> str:
    loc = normalize_locale(locale)
    if not isinstance(res, dict):
        return str(res)[:160]

    if name == "weighted_decision_matrix":
        winner = res.get("winner") or ""
        ranking = res.get("ranking") or []
        top_score = ranking[0].get("total_score") if ranking else None
        margin = res.get("lead_margin", 0)
        if loc == "en":
            if winner and top_score is not None:
                return f"Top option '{winner}' scored {top_score} (+{margin} lead)"
            return f"Completed weighted ranking of {len(ranking)} options"
        if loc == "ja":
            if winner and top_score is not None:
                return f"最有力「{winner}」総合 {top_score} 点（2位差 +{margin} 点）"
            return f"{len(ranking)} 案の加重スコア順を算出しました"
        if loc == "ko":
            if winner and top_score is not None:
                return f"1위 '{winner}' 종합 {top_score}점 (2위 대비 +{margin}점)"
            return f"{len(ranking)}개 대안의 가중 순위 산출 완료"
        if loc == "zh-TW":
            if winner and top_score is not None:
                return f"首選「{winner}」綜合得分 {top_score} 分，領先第二名 {margin} 分"
            return f"已完成 {len(ranking)} 個方案的加權評分排序"
        if winner and top_score is not None:
            return f"首选「{winner}」综合得分 {top_score} 分，领先第二名 {margin} 分"
        return f"已完成 {len(ranking)} 个方案的加权评分排序"

    if name == "risk_roi_evaluator":
        roi = res.get("roi_index")
        conf = res.get("recommended_confidence")
        posture = res.get("posture") or ""
        if loc == "en":
            return f"ROI {roi} · Confidence {conf}% · {posture}"
        if loc == "ja":
            return f"ROI 指数 {roi} · 推奨信頼度 {conf}% · {posture}"
        if loc == "ko":
            return f"ROI 지수 {roi} · 신뢰도 {conf}% · {posture}"
        if loc == "zh-TW":
            return f"ROI 指數 {roi} · 建議信心 {conf}% · {posture}"
        return f"ROI 指数 {roi} · 建议信心 {conf}% · {posture}"

    if name == "save_decision_record":
        rid = res.get("record_id") or ""
        if loc == "en":
            return f"Staged record ({rid})" if rid else "Staged decision record"
        if loc == "ja":
            return f"レコード準備完了（{rid}）" if rid else "レコード準備完了"
        if loc == "ko":
            return f"기록 준비 완료 ({rid})" if rid else "기록 준비 완료"
        if loc == "zh-TW":
            return f"已準備決策紀錄（{rid}）" if rid else "已準備決策紀錄"
        return f"已准备决策记录（{rid}）" if rid else "已准备决策记录"

    return json.dumps(res, ensure_ascii=False)[:160]


def extract_json_block(text: str) -> dict[str, Any] | None:
    """Extract structured decision JSON robustly from Agent output."""
    if not text or not text.strip():
        return None

    decoder = json.JSONDecoder()
    candidates: list[dict[str, Any]] = []

    def _scan_text(src: str) -> None:
        idx = 0
        n = len(src)
        while idx < n:
            pos = src.find("{", idx)
            if pos == -1:
                break
            try:
                obj, end = decoder.raw_decode(src, pos)
                if isinstance(obj, dict):
                    candidates.append(obj)
                idx = end
            except Exception:
                idx = pos + 1

    for fence in re.finditer(r"```(?:json)?\s*(.*?)\s*```", text, re.DOTALL | re.IGNORECASE):
        _scan_text(fence.group(1))

    if not candidates:
        _scan_text(text)

    for obj in reversed(candidates):
        if "recommended_option" in obj and ("verdict" in obj or "options" in obj):
            return obj
    for obj in reversed(candidates):
        if "recommended_option" in obj:
            return obj
    return None


def build_decision_chain(
    decision: dict[str, Any],
    tool_results: dict[str, dict[str, Any]] | None = None,
    trace: list[dict[str, Any]] | None = None,
    locale: str = "en",
) -> dict[str, Any]:
    """
    Build the 4-tier layered DAG decision_chain payload required by SPEC.md §3.5.
    """
    loc = normalize_locale(locale)
    tr = tool_results or {}
    matrix_res = tr.get("weighted_decision_matrix") or {}
    roi_res = tr.get("risk_roi_evaluator") or decision.get("roi_analysis") or {}

    breakdown_by_name: dict[str, dict[str, Any]] = {}
    for r in (matrix_res.get("ranking") or []):
        if isinstance(r, dict) and r.get("name"):
            breakdown_by_name[str(r["name"])] = r.get("breakdown") or {}

    options = decision.get("options") or []
    rec_opt = str(decision.get("recommended_option") or "").strip()
    winner_score = max((float(o.get("score", 0)) for o in options), default=0.0)

    _, t_understand = _get_stage_meta("understand", loc)
    _, t_risk = _get_stage_meta("risk_roi", loc)
    _, t_outcome = _get_stage_meta("synthesize", loc)
    selected_label = _ui_str(loc, "selected_edge")

    nodes: list[dict[str, Any]] = [
        {
            "id": "understand",
            "tier": 1,
            "kind": "understand",
            "title": t_understand,
            "status": "completed",
            "summary": str(decision.get("summary") or ""),
            "details": {
                "category": str(decision.get("category") or ""),
                "criteria": decision.get("criteria") or [],
                "reasoning": str(decision.get("summary") or ""),
            },
        }
    ]
    edges: list[dict[str, Any]] = []

    selected_branch_id = "branch_0"
    found_selected = False
    for idx, opt in enumerate(options):
        bid = f"branch_{idx}"
        name = str(opt.get("name") or f"Option {idx + 1}")
        score = round(float(opt.get("score", 0.0)), 1)
        is_selected = False
        if not found_selected:
            if rec_opt and name == rec_opt:
                is_selected = True
                found_selected = True
                selected_branch_id = bid
        nodes.append({
            "id": bid,
            "tier": 2,
            "kind": "branch",
            "title": name,
            "rank": idx + 1,
            "score": score,
            "selected": is_selected,
            "status": "completed",
            "summary": str(opt.get("fit_scenario") or f"#{idx + 1} · {score}"),
            "details": {
                "breakdown": breakdown_by_name.get(name, {}),
                "pros": opt.get("pros") or [],
                "cons": opt.get("cons") or [],
                "fit_scenario": str(opt.get("fit_scenario") or ""),
                "delta_from_winner": round(max(0.0, winner_score - score), 1),
            },
        })
        edges.append({
            "from": "understand",
            "to": bid,
            "selected": is_selected,
            "label": f"{score}",
        })

    # Ensure at least branch_0 is marked selected when options exist
    if options and not found_selected:
        nodes[1]["selected"] = True
        edges[0]["selected"] = True
        selected_branch_id = "branch_0"

    roi_index = roi_res.get("roi_index", 80.0) if isinstance(roi_res, dict) else 80.0
    rec_conf = roi_res.get("recommended_confidence", decision.get("confidence", 80)) if isinstance(roi_res, dict) else decision.get("confidence", 80)
    posture = str(roi_res.get("posture") or "") if isinstance(roi_res, dict) else ""
    metrics = roi_res.get("metrics") or {} if isinstance(roi_res, dict) else {}

    nodes.append({
        "id": "risk_roi",
        "tier": 3,
        "kind": "risk_roi",
        "title": t_risk,
        "status": "completed",
        "summary": posture or f"ROI {roi_index}",
        "details": {
            "roi_index": roi_index,
            "recommended_confidence": rec_conf,
            "posture": posture,
            "metrics": metrics,
            "risks": decision.get("risks") or [],
        },
    })

    if options:
        edges.append({
            "from": selected_branch_id,
            "to": "risk_roi",
            "selected": True,
            "label": selected_label,
        })
    else:
        edges.append({
            "from": "understand",
            "to": "risk_roi",
            "selected": True,
            "label": selected_label,
        })

    confidence = int(decision.get("confidence", 80))
    nodes.append({
        "id": "outcome",
        "tier": 4,
        "kind": "outcome",
        "title": t_outcome,
        "status": "completed",
        "summary": str(decision.get("verdict") or ""),
        "details": {
            "recommended_option": rec_opt,
            "confidence": confidence,
            "verdict": str(decision.get("verdict") or ""),
            "action_plan": decision.get("action_plan") or [],
            "record_id": str(decision.get("record_id") or ""),
            "trace": trace or [],
        },
    })
    edges.append({
        "from": "risk_roi",
        "to": "outcome",
        "selected": True,
        "label": f"{confidence}%",
    })

    return {"nodes": nodes, "edges": edges}


def _normalize_decision_payload(
    parsed: dict[str, Any],
    prompt: str,
    tool_results: dict[str, dict[str, Any]],
    mode_tag: str,
    engine_label: str,
    locale: str = "en",
    trace: list[dict[str, Any]] | None = None,
) -> dict[str, Any]:
    """Normalize structured decision fields and attach decision_chain."""
    loc = normalize_locale(locale)
    matrix_res = tool_results.get("weighted_decision_matrix") or {}
    roi_res = tool_results.get("risk_roi_evaluator") or {}
    save_res = tool_results.get("save_decision_record") or {}

    short_title = prompt.strip()[:42] + ("…" if len(prompt.strip()) > 42 else "")
    score_map = {
        str(item.get("name", "")): float(item.get("total_score", 70.0))
        for item in (matrix_res.get("ranking") or [])
        if isinstance(item, dict)
    }

    raw_options = parsed.get("options") if isinstance(parsed.get("options"), list) else []
    norm_options: list[dict[str, Any]] = []
    for opt in raw_options:
        if not isinstance(opt, dict):
            continue
        name = str(opt.get("name") or "").strip()
        if not name:
            continue
        raw_score = opt.get("score")
        try:
            score = float(raw_score) if raw_score is not None else score_map.get(name, 75.0)
        except Exception:
            score = score_map.get(name, 75.0)
        if 0 < score <= 10:
            score = round(score * 10.0, 1)
        else:
            score = round(max(0.0, min(100.0, score)), 1)
        pros = opt.get("pros") if isinstance(opt.get("pros"), list) else []
        cons = opt.get("cons") if isinstance(opt.get("cons"), list) else []
        norm_options.append({
            "name": name,
            "score": score,
            "pros": [str(x) for x in pros if str(x).strip()],
            "cons": [str(x) for x in cons if str(x).strip()],
            "fit_scenario": str(opt.get("fit_scenario") or ""),
        })

    if not norm_options and matrix_res.get("ranking"):
        for item in matrix_res["ranking"]:
            if isinstance(item, dict) and item.get("name"):
                norm_options.append({
                    "name": str(item["name"]),
                    "score": round(float(item.get("total_score", 70.0)), 1),
                    "pros": [],
                    "cons": [],
                    "fit_scenario": "",
                })
    norm_options.sort(key=lambda x: x["score"], reverse=True)

    rec_opt = str(parsed.get("recommended_option") or "").strip()
    if not rec_opt:
        rec_opt = str(
            matrix_res.get("winner")
            or (norm_options[0]["name"] if norm_options else _ui_str(loc, "default_option"))
        )

    try:
        confidence = int(round(float(parsed.get("confidence", roi_res.get("recommended_confidence", 80)))))
    except Exception:
        confidence = int(roi_res.get("recommended_confidence", 80))
    confidence = max(1, min(100, confidence))

    raw_risks = parsed.get("risks") if isinstance(parsed.get("risks"), list) else []
    norm_risks = [
        {
            "risk": str(r.get("risk") or ""),
            "severity": str(r.get("severity") or _ui_str(loc, "default_severity")),
            "mitigation": str(r.get("mitigation") or ""),
        }
        for r in raw_risks
        if isinstance(r, dict) and str(r.get("risk") or "").strip()
    ]

    raw_actions = parsed.get("action_plan") if isinstance(parsed.get("action_plan"), list) else []
    norm_actions = [
        {
            "step": str(a.get("step") or ""),
            "timeframe": str(a.get("timeframe") or _ui_str(loc, "default_timeframe")),
            "deliverable": str(a.get("deliverable") or ""),
        }
        for a in raw_actions
        if isinstance(a, dict) and str(a.get("step") or "").strip()
    ]

    criteria = parsed.get("criteria")
    if not isinstance(criteria, list) or not criteria:
        criteria = matrix_res.get("normalized_criteria") or []

    roi_analysis = parsed.get("roi_analysis")
    if not isinstance(roi_analysis, dict) or not roi_analysis:
        roi_analysis = roi_res or None

    decision = {
        "record_id": str(parsed.get("record_id") or save_res.get("record_id") or ""),
        "locale": loc,
        "mode": mode_tag,
        "engine": engine_label,
        "title": str(parsed.get("title") or short_title),
        "category": str(parsed.get("category") or _ui_str(loc, "default_category")),
        "summary": str(
            parsed.get("summary")
            or _ui_str(loc, "summary_tpl", prompt=prompt.strip(), n_crit=len(criteria), n_opts=len(norm_options))
        ),
        "recommended_option": rec_opt,
        "confidence": confidence,
        "verdict": str(
            parsed.get("verdict")
            or _ui_str(
                loc,
                "verdict_tpl",
                winner=rec_opt,
                score=norm_options[0]["score"] if norm_options else confidence,
                margin=matrix_res.get("lead_margin", 0),
                posture=(roi_analysis or {}).get("posture", ""),
            )
        ),
        "criteria": criteria,
        "options": norm_options,
        "roi_analysis": roi_analysis,
        "risks": norm_risks,
        "action_plan": norm_actions,
    }
    decision["decision_chain"] = build_decision_chain(decision, tool_results=tool_results, trace=trace, locale=loc)
    return decision


# ---------------------------------------------------------------------------
# 4. Localized Scenario Blueprint Engine (Local Demo Fallback)
# ---------------------------------------------------------------------------
def _extract_candidate_options(text: str) -> list[str]:
    extracted: list[str] = []
    if any(k in text.lower() for k in ("还是", "或者", "vs", "对比", " or ")):
        clean = re.sub(r"[？?！!。]", "", text)
        for sep in ("纠结", "犹豫", "不知道", "选", "该", "应该", "是", "between ", "choose ", "whether "):
            if sep in clean.lower():
                idx = clean.lower().find(sep)
                tail = clean[idx + len(sep) :]
                parts = re.split(r"还是|或者|、|/|\bvs\b|\bor\b|，|,", tail, flags=re.IGNORECASE)
                parts = [p.strip(" 呢啊吧吗好去拿做买.?!") for p in parts if 2 <= len(p.strip()) <= 36]
                if len(parts) >= 2:
                    extracted = parts[:3]
                    break
    return extracted


def _detect_domain(text: str) -> str:
    low = text.lower()
    if any(k in low for k in ("房贷", "理财", "买房", "股票", "基金", "投资", "预算", "存款", "攒钱", "万", "mortgage", "invest", "stock", "budget", "loan", "fund", "portfolio", "savings", "住宅ローン", "投資", "資産", "주식", "대출", "예산", "房貸", "理財", "投資")):
        return "finance"
    if any(k in low for k in ("硬件", "产品", "创业", "副业", "mvp", "项目", "儿童", "app", "小程序", "saas", "后端", "架构", "product", "startup", "launch", "build", "prototype", "platform", "architecture", "api", "製品", "起業", "プロダクト", "창업", "제품", "아키텍처", "產品", "創業", "架構")):
        return "product"
    if any(k in low for k in ("offer", "跳槽", "工作", "岗位", "外包", "辞职", "读研", "转行", "职业", "公司", "job", "career", "role", "salary", "resign", "promotion", "remote", "転職", "キャリア", "内定", "이직", "커리어", "오퍼", "離職", "職業")):
        return "career"
    return "general"


def _localized_blueprint_templates(loc: str, domain: str, opts: list[str]) -> dict[str, Any]:
    if domain == "finance":
        if loc == "en":
            o0 = opts[0] if len(opts) >= 2 else "Low-risk fixed income / debt paydown"
            o1 = opts[1] if len(opts) >= 2 else "High-upside side venture / growth assets"
            return {
                "category": "Finance & Capital Allocation",
                "criteria": [
                    {"name": "Certainty of Return", "weight": 0.30},
                    {"name": "Principal Safety", "weight": 0.30},
                    {"name": "Liquidity", "weight": 0.20},
                    {"name": "Long-term Upside", "weight": 0.20},
                ],
                "options": [
                    {
                        "name": f"70% Safe Core ({o0}) + 30% Capped Pilot ({o1})",
                        "scores": {"Certainty of Return": 8.6, "Principal Safety": 9.1, "Liquidity": 8.4, "Long-term Upside": 8.1},
                        "pros": ["Protects cash-flow runway and principal floor first", f"Allocates a capped experiment budget to test '{o1}'"],
                        "cons": ["Requires strict ring-fencing between core and pilot buckets"],
                        "fit_scenario": "Want downside protection without giving up asymmetric upside",
                    },
                    {
                        "name": f"100% Conservative ({o0})",
                        "scores": {"Certainty of Return": 8.2, "Principal Safety": 8.5, "Liquidity": 6.4, "Long-term Upside": 6.0},
                        "pros": ["Predictable outcome with minimal cognitive overhead"],
                        "cons": ["Locks all capital into a single low-elasticity path"],
                        "fit_scenario": "Zero risk tolerance and preference for simplicity",
                    },
                    {
                        "name": f"100% Aggressive ({o1})",
                        "scores": {"Certainty of Return": 5.4, "Principal Safety": 4.8, "Liquidity": 5.6, "Long-term Upside": 8.9},
                        "pros": ["Highest ceiling if thesis plays out quickly"],
                        "cons": ["High sunk-cost risk that can erode emergency reserves"],
                        "fit_scenario": "Already validated demand with ample cash buffer",
                    },
                ],
                "risks": [
                    {"risk": "Over-committing illiquid capital before stress-testing emergencies", "severity": "High", "mitigation": "Ring-fence 6-12 months of core living expenses first"},
                    {"risk": "Escalating pilot spend without positive unit economics", "severity": "High", "mitigation": "Cap trial capital at 20-30% and require positive ROI before scaling"},
                ],
                "actions": [
                    {"step": "Audit debt interest rates, cash flow, and 12-month fixed expenses", "timeframe": "Today", "deliverable": "Cash & Liability Snapshot"},
                    {"step": "Isolate emergency reserve, then split capital 70/30 into core and pilot", "timeframe": "Within 3 days", "deliverable": "Ring-fenced Allocation Plan"},
                    {"step": f"Run a 30-day low-cost validation on '{o1}' using only the 30% bucket", "timeframe": "Within 30 days", "deliverable": "Go / Stop-Loss Review"},
                ],
                "roi_params": {"expected_upside": 8.5, "resource_cost": 3.8, "risk_level": 3.0, "reversibility": 8.8},
            }
        if loc == "ja":
            o0 = opts[0] if len(opts) >= 2 else "一部繰上返済・堅実運用"
            o1 = opts[1] if len(opts) >= 2 else "高成長サイドビジネス・リスク資産"
            return {
                "category": "財務・資産配分",
                "criteria": [
                    {"name": "収益確実性", "weight": 0.30},
                    {"name": "元本安全性", "weight": 0.30},
                    {"name": "資金流動性", "weight": 0.20},
                    {"name": "長期成長余地", "weight": 0.20},
                ],
                "options": [
                    {
                        "name": f"70% 堅実基盤「{o0}」+ 30% 限定検証「{o1}」",
                        "scores": {"収益確実性": 8.6, "元本安全性": 9.1, "資金流動性": 8.4, "長期成長余地": 8.1},
                        "pros": ["家計キャッシュフローと元本防衛ラインを最優先で確保", f"上限 30% の検証枠で「{o1}」の成長性をテスト可能"],
                        "cons": ["口座・予算管理のルールを厳格に維持する必要あり"],
                        "fit_scenario": "守りを固めつつ上振れ機会も逃したくない場合",
                    },
                    {
                        "name": f"全額「{o0}」",
                        "scores": {"収益確実性": 8.2, "元本安全性": 8.5, "資金流動性": 6.4, "長期成長余地": 6.0},
                        "pros": ["確実性が高く管理の手間が最小"],
                        "cons": ["資金が単一方向に固定され柔軟性が低下"],
                        "fit_scenario": "不確実性を徹底的に排除したい場合",
                    },
                    {
                        "name": f"全額「{o1}」",
                        "scores": {"収益確実性": 5.4, "元本安全性": 4.8, "資金流動性": 5.6, "長期成長余地": 8.9},
                        "pros": ["成功時の長期リターン上限が最大"],
                        "cons": ["初期の埋没コストと損失リスクが大きい"],
                        "fit_scenario": "すでに需要検証済みで十分な余剰資金がある場合",
                    },
                ],
                "risks": [
                    {"risk": "流動性を失い突発支出時に不利な売却を強いられるリスク", "severity": "高", "mitigation": "6〜12か月分の生活防衛資金を先に別口座へ隔離する"},
                    {"risk": "検証不十分なまま追加投資し損失が拡大するリスク", "severity": "高", "mitigation": "試行枠は総資金の 20〜30% 上限とし黒字確認まで増資しない"},
                ],
                "actions": [
                    {"step": "負債金利・手元資金・今後12か月の固定支出を棚卸し", "timeframe": "今日", "deliverable": "資産・金利一覧表"},
                    {"step": "防衛資金を隔離し、7:3 で基盤枠と検証枠を分離", "timeframe": "3日以内", "deliverable": "資金配分プラン"},
                    {"step": f"30% 枠内で「{o1}」の小規模テストを実施", "timeframe": "30日以内", "deliverable": "検証データと撤退/継続判断"},
                ],
                "roi_params": {"expected_upside": 8.5, "resource_cost": 3.8, "risk_level": 3.0, "reversibility": 8.8},
            }
        if loc == "ko":
            o0 = opts[0] if len(opts) >= 2 else "안정형 부채 상환/고정금리"
            o1 = opts[1] if len(opts) >= 2 else "고성장 사이드 프로젝트/성장 자산"
            return {
                "category": "재무 및 자산 배분",
                "criteria": [
                    {"name": "수익 확실성", "weight": 0.30},
                    {"name": "원금 안전성", "weight": 0.30},
                    {"name": "자금 유동성", "weight": 0.20},
                    {"name": "장기 성장 잠재력", "weight": 0.20},
                ],
                "options": [
                    {
                        "name": f"70% 안정 기반 '{o0}' + 30% 제한 검증 '{o1}'",
                        "scores": {"수익 확실성": 8.6, "원금 안전성": 9.1, "자금 유동성": 8.4, "장기 성장 잠재력": 8.1},
                        "pros": ["현금흐름과 원금 방어선을 먼저 확보해 심리적 안정 극대화", f"30% 독립 검증 예산으로 '{o1}'의 상방 잠재력 테스트"],
                        "cons": ["계좌 분리 및 예산 상한 규칙을 철저히 준수해야 함"],
                        "fit_scenario": "하방 리스크를 막으면서 성장 기회도 함께 잡고 싶은 경우",
                    },
                    {
                        "name": f"전액 '{o0}'",
                        "scores": {"수익 확실성": 8.2, "원금 안전성": 8.5, "자금 유동성": 6.4, "장기 성장 잠재력": 6.0},
                        "pros": ["확실성이 높고 관리 부담이 거의 없음"],
                        "cons": ["자금이 한 곳에 묶여 유동성과 상방 탄력이 떨어짐"],
                        "fit_scenario": "변동성을 극도로 피하고 단순함을 선호하는 경우",
                    },
                    {
                        "name": f"전액 '{o1}'",
                        "scores": {"수익 확실성": 5.4, "원금 안전성": 4.8, "자금 유동성": 5.6, "장기 성장 잠재력": 8.9},
                        "pros": ["성공 시 장기 수익 상한이 가장 높음"],
                        "cons": ["초기 매몰 비용 및 원금 손실 충격 위험이 큼"],
                        "fit_scenario": "수요 검증이 완료되었고 충분한 비상 자금을 보유한 경우",
                    },
                ],
                "risks": [
                    {"risk": "유동성이 묶여 긴급 자금 필요 시 손실 처분할 위험", "severity": "높음", "mitigation": "6~12개월 고정 생활비를 비상금으로 먼저 분리 보관"},
                    {"risk": "초기 검증 없이 과도하게 자금을 투입해 손실이 확대될 위험", "severity": "높음", "mitigation": "시도 예산을 총자금의 20~30% 이내로 엄격히 제한"},
                ],
                "actions": [
                    {"step": "부채 금리, 현금흐름, 향후 12개월 고정 지출 정리", "timeframe": "오늘", "deliverable": "자산 및 금리 현황표"},
                    {"step": "비상금 분리 후 7:3 비율로 안정/검증 예산 확정", "timeframe": "3일 이내", "deliverable": "자금 분리 배분표"},
                    {"step": f"30% 예산 내 최소 비용으로 '{o1}' 첫 검증 실행", "timeframe": "30일 이내", "deliverable": "실측 성과 및 손절/증액 결정"},
                ],
                "roi_params": {"expected_upside": 8.5, "resource_cost": 3.8, "risk_level": 3.0, "reversibility": 8.8},
            }
        if loc == "zh-TW":
            o0 = opts[0] if len(opts) >= 2 else "部分提前還貸/穩健固收"
            o1 = opts[1] if len(opts) >= 2 else "投入高彈性副業/風險資產"
            return {
                "category": "財務與資產決策",
                "criteria": [
                    {"name": "確定性收益", "weight": 0.30},
                    {"name": "本金安全墊", "weight": 0.30},
                    {"name": "資金流動性", "weight": 0.20},
                    {"name": "長期增值潛力", "weight": 0.20},
                ],
                "options": [
                    {
                        "name": f"70% 穩健執行「{o0}」+ 30% 低風險試錯「{o1}」",
                        "scores": {"確定性收益": 8.6, "本金安全墊": 9.1, "資金流動性": 8.4, "長期增值潛力": 8.1},
                        "pros": ["先守住家庭現金流與本金安全底線，心理壓力最小", f"留出獨立試錯預算驗證「{o1}」，兼顧上限彈性"],
                        "cons": ["需要嚴格遵守資金分帳紀律，避免超預算追加"],
                        "fit_scenario": "既想穩健降風險，又不想錯過高回報成長機會",
                    },
                    {
                        "name": f"全額投入「{o0}」",
                        "scores": {"確定性收益": 8.2, "本金安全墊": 8.5, "資金流動性": 6.4, "長期增值潛力": 6.0},
                        "pros": ["方案簡單明確、確定性高，幾乎零操心成本"],
                        "cons": ["資金全部鎖死在單一方向，失去靈活性與向上彈性"],
                        "fit_scenario": "極度厭惡不確定性、追求零折騰",
                    },
                    {
                        "name": f"全額押注「{o1}」",
                        "scores": {"確定性收益": 5.4, "本金安全墊": 4.8, "資金流動性": 5.6, "長期增值潛力": 8.9},
                        "pros": ["若一次成功，長期收益天花板最高"],
                        "cons": ["前期試錯與沉沒成本偏高，一旦不及預期會衝擊安全墊"],
                        "fit_scenario": "已有明確訂單驗證且能承受全額試錯風險",
                    },
                ],
                "risks": [
                    {"risk": "把流動性全部鎖死，突發用錢時被迫折價變現", "severity": "高", "mitigation": "先單獨劃出 6–12 個月家庭剛性支出作為不可動用應急金"},
                    {"risk": "副業/進取項前期盲目砸錢，超出可控邊界", "severity": "高", "mitigation": "試錯預算嚴格控制在總資金 20%–30% 以內，未跑通正向回饋絕不加倉"},
                ],
                "actions": [
                    {"step": "盤點現有負債利率、現金流與未來 12 個月剛性開支", "timeframe": "今天", "deliverable": "家庭資產與利率清單"},
                    {"step": "先隔離應急備用金，再按 7:3 劃定穩健盤與試錯盤預算", "timeframe": "3 天內", "deliverable": "資金分帳方案"},
                    {"step": f"用 30% 預算內的極小成本先跑通「{o1}」首輪驗證", "timeframe": "30 天內", "deliverable": "真實數據覆盤與追加/停損決策"},
                ],
                "roi_params": {"expected_upside": 8.5, "resource_cost": 3.8, "risk_level": 3.0, "reversibility": 8.8},
            }
        # zh-CN
        o0 = opts[0] if len(opts) >= 2 else "部分提前还贷/稳健固收"
        o1 = opts[1] if len(opts) >= 2 else "投入高弹性副业/风险资产"
        return {
            "category": "财务与资产决策",
            "criteria": [
                {"name": "确定性收益", "weight": 0.30},
                {"name": "本金安全垫", "weight": 0.30},
                {"name": "资金流动性", "weight": 0.20},
                {"name": "长期增值潜力", "weight": 0.20},
            ],
            "options": [
                {
                    "name": f"70% 稳健执行「{o0}」+ 30% 低风险试错「{o1}」",
                    "scores": {"确定性收益": 8.6, "本金安全垫": 9.1, "资金流动性": 8.4, "长期增值潜力": 8.1},
                    "pros": ["先守住家庭现金流与本金安全底线，心理压力最小", f"留出独立试错预算验证「{o1}」，兼顾上限弹性"],
                    "cons": ["需要严格遵守资金分账纪律，避免超预算追加"],
                    "fit_scenario": "既想稳健降风险，又不想错过高回报成长机会",
                },
                {
                    "name": f"全额投入「{o0}」",
                    "scores": {"确定性收益": 8.2, "本金安全垫": 8.5, "资金流动性": 6.4, "长期增值潜力": 6.0},
                    "pros": ["方案简单明确、确定性高，几乎零操心成本"],
                    "cons": ["资金全部锁死在单一方向，失去灵活性与向上弹性"],
                    "fit_scenario": "极度厌恶不确定性、追求零折腾",
                },
                {
                    "name": f"全额押注「{o1}」",
                    "scores": {"确定性收益": 5.4, "本金安全垫": 4.8, "资金流动性": 5.6, "长期增值潜力": 8.9},
                    "pros": ["若一次成功，长期收益天花板最高"],
                    "cons": ["前期试错与沉没成本偏高，一旦不及预期会冲击安全垫"],
                    "fit_scenario": "已有明确订单验证且能承受全额试错风险",
                },
            ],
            "risks": [
                {"risk": "把流动性全部锁死，突发用钱时被迫折价变现", "severity": "高", "mitigation": "先单独划出 6–12 个月家庭刚性支出作为不可动用应急金"},
                {"risk": "副业/进取项前期盲目砸钱，超出可控边界", "severity": "高", "mitigation": "试错预算严格控制在总资金 20%–30% 以内，未跑通正向反馈绝不加仓"},
            ],
            "actions": [
                {"step": "盘点现有负债利率、现金流与未来 12 个月刚性开支", "timeframe": "今天", "deliverable": "家庭资产与利率清单"},
                {"step": "先隔离应急备用金，再按 7:3 划定稳健盘与试错盘预算", "timeframe": "3 天内", "deliverable": "资金分账方案"},
                {"step": f"用 30% 预算内的极小成本先跑通「{o1}」首轮验证", "timeframe": "30 天内", "deliverable": "真实数据复盘与追加/止损决策"},
            ],
            "roi_params": {"expected_upside": 8.5, "resource_cost": 3.8, "risk_level": 3.0, "reversibility": 8.8},
        }

    if domain == "product":
        light_kw = ("现成", "云", "mvp", "低成本", "原型", "托管", "开源", "supabase", "managed", "cloud", "lean")
        if len(opts) >= 2:
            if any(k in opts[1].lower() for k in light_kw) and not any(k in opts[0].lower() for k in light_kw):
                fast_raw, heavy_raw = opts[1], opts[0]
            else:
                fast_raw, heavy_raw = opts[0], opts[1]
        else:
            fast_raw, heavy_raw = "", ""

        if loc == "en":
            opt_fast = fast_raw or "2-week MVP + paid pilot validation"
            opt_mid = "Core differentiator custom-built + commodity stack managed"
            opt_heavy = heavy_raw or "Full custom architecture from day one"
            return {
                "category": "Product & Engineering",
                "criteria": [
                    {"name": "Time to Market", "weight": 0.30},
                    {"name": "ROI Efficiency", "weight": 0.25},
                    {"name": "Validation Speed", "weight": 0.25},
                    {"name": "Risk Control", "weight": 0.20},
                ],
                "options": [
                    {
                        "name": opt_fast,
                        "scores": {"Time to Market": 9.2, "ROI Efficiency": 9.0, "Validation Speed": 8.9, "Risk Control": 8.8},
                        "pros": ["Fastest path to real user signal with minimal burn", "Avoids over-investing in unvalidated infrastructure"],
                        "cons": ["May require targeted refactoring once scale proves out"],
                        "fit_scenario": "Small team seeking fast product-market fit",
                    },
                    {
                        "name": opt_mid,
                        "scores": {"Time to Market": 7.8, "ROI Efficiency": 8.0, "Validation Speed": 7.9, "Risk Control": 8.0},
                        "pros": ["Balances delivery speed with core IP ownership"],
                        "cons": ["Requires integration glue and slightly longer ramp"],
                        "fit_scenario": "Core workflow validated, balancing speed and control",
                    },
                    {
                        "name": opt_heavy,
                        "scores": {"Time to Market": 4.5, "ROI Efficiency": 5.2, "Validation Speed": 5.0, "Risk Control": 4.8},
                        "pros": ["Maximum long-term customization and control"],
                        "cons": ["Long cycle and high sunk engineering cost before feedback"],
                        "fit_scenario": "Proven scale revenue with dedicated engineering capacity",
                    },
                ],
                "risks": [
                    {"risk": "Over-engineering before validating willingness to pay", "severity": "High", "mitigation": "Validate with 15-30 target users or pre-orders before deep build"},
                    {"risk": "Scope creep delaying launch window", "severity": "Medium", "mitigation": "Cut non-essential features down to one core end-to-end loop"},
                ],
                "actions": [
                    {"step": "Lock one primary user workflow and a hard launch date", "timeframe": "Day 1-2", "deliverable": "MVP Scope Spec"},
                    {"step": f"Ship '{opt_fast}' to initial design-partner cohort", "timeframe": "Day 3-14", "deliverable": "Live Pilot Build"},
                    {"step": "Review retention & conversion metrics for Go/No-Go scale decision", "timeframe": "Day 15-21", "deliverable": "Post-Pilot Decision Memo"},
                ],
                "roi_params": {"expected_upside": 8.8, "resource_cost": 3.5, "risk_level": 3.2, "reversibility": 9.2},
            }
        if loc == "ja":
            opt_fast = fast_raw or "2週間の最小MVP＋先行顧客テスト"
            opt_mid = "コア機能のみ自作＋周辺基盤は既存サービス活用"
            opt_heavy = heavy_raw or "初手からフルスクラッチ本格開発"
            return {
                "category": "プロダクト・技術意思決定",
                "criteria": [
                    {"name": "立ち上げ速度", "weight": 0.30},
                    {"name": "投資対効果", "weight": 0.25},
                    {"name": "需要検証効率", "weight": 0.25},
                    {"name": "リスク制御性", "weight": 0.20},
                ],
                "options": [
                    {
                        "name": opt_fast,
                        "scores": {"立ち上げ速度": 9.2, "投資対効果": 9.0, "需要検証効率": 8.9, "リスク制御性": 8.8},
                        "pros": ["最小コスト・最短期間で実ユーザーの反応を獲得", "未検証の基盤構築への過剰投資を防止"],
                        "cons": ["スケール後に一部リファクタリングが必要になる場合がある"],
                        "fit_scenario": "少人数・短期間でPMF検証を優先したい場合",
                    },
                    {
                        "name": opt_mid,
                        "scores": {"立ち上げ速度": 7.8, "投資対効果": 8.0, "需要検証効率": 7.9, "リスク制御性": 8.0},
                        "pros": ["開発速度とコア競争力の両立が可能"],
                        "cons": ["外部連携設計に一定の工数が必要"],
                        "fit_scenario": "コア要件が固まり長期拡張も見据える場合",
                    },
                    {
                        "name": opt_heavy,
                        "scores": {"立ち上げ速度": 4.5, "投資対効果": 5.2, "需要検証効率": 5.0, "リスク制御性": 4.8},
                        "pros": ["長期的な自由度と統制力が高い"],
                        "cons": ["リードタイムと初期投資が重く市場機会を逃しやすい"],
                        "fit_scenario": "収益モデル確立済みで十分な開発体制がある場合",
                    },
                ],
                "risks": [
                    {"risk": "過剰設計により検証前にリソースを消耗するリスク", "severity": "高", "mitigation": "本格開発前に15〜30名の見込み顧客で有料/利用検証を行う"},
                    {"risk": "機能追加によるリリース遅延", "severity": "中", "mitigation": "コア導線1本に絞り非必須機能は第2フェーズへ切り出す"},
                ],
                "actions": [
                    {"step": "最重要ユースケース1つと公開期限を確定", "timeframe": "1〜2日目", "deliverable": "MVP要件定義"},
                    {"step": f"「{opt_fast}」で初期ユーザー向けプロトタイプを公開", "timeframe": "3〜14日目", "deliverable": "稼働MVP"},
                    {"step": "継続率・課金率に基づき本格投資のGo/No-Goを判断", "timeframe": "15〜21日目", "deliverable": "検証レビュー"},
                ],
                "roi_params": {"expected_upside": 8.8, "resource_cost": 3.5, "risk_level": 3.2, "reversibility": 9.2},
            }
        if loc == "ko":
            opt_fast = fast_raw or "2주 최소 MVP + 유료 파일럿 검증"
            opt_mid = "핵심 차별화 모듈 자체 개발 + 범용 기능 외부 연동"
            opt_heavy = heavy_raw or "초기부터 풀스택 자체 구축"
            return {
                "category": "제품 및 기술 의사결정",
                "criteria": [
                    {"name": "출시 속도", "weight": 0.30},
                    {"name": "투자 대비 효율", "weight": 0.25},
                    {"name": "수요 검증 속도", "weight": 0.25},
                    {"name": "리스크 통제", "weight": 0.20},
                ],
                "options": [
                    {
                        "name": opt_fast,
                        "scores": {"출시 속도": 9.2, "투자 대비 효율": 9.0, "수요 검증 속도": 8.9, "리스크 통제": 8.8},
                        "pros": ["최소 비용·최단 기간으로 실제 고객 피드백 확보", "검증되지 않은 인프라 과잉 투자 방지"],
                        "cons": ["규모 확장 시 병목 구간 부분 리팩토링 필요 가능"],
                        "fit_scenario": "소규모 팀이 빠르게 시장 검증을 끝내야 할 때",
                    },
                    {
                        "name": opt_mid,
                        "scores": {"출시 속도": 7.8, "투자 대비 효율": 8.0, "수요 검증 속도": 7.9, "리스크 통제": 8.0},
                        "pros": ["개발 속도와 핵심 기술 자산 확보를 균형 있게 달성"],
                        "cons": ["아키텍처 연동 설계 비용이 일부 발생"],
                        "fit_scenario": "핵심 요구사항이 명확하고 점진적 확장이 필요한 경우",
                    },
                    {
                        "name": opt_heavy,
                        "scores": {"출시 속도": 4.5, "투자 대비 효율": 5.2, "수요 검증 속도": 5.0, "리스크 통제": 4.8},
                        "pros": ["장기적인 커스터마이징 및 통제 자유도가 가장 높음"],
                        "cons": ["초기 개발 기간과 매몰 비용이 커 검증 적기를 놓칠 위험"],
                        "fit_scenario": "규모화된 매출이 검증되고 개발 인력이 충분한 경우",
                    },
                ],
                "risks": [
                    {"risk": "과잉 설계로 수요 검증 전 리소스를 소진할 위험", "severity": "높음", "mitigation": "본 개발 전 15~30명의 타깃 고객으로 실사용/사전결제 검증"},
                    {"risk": "기능 범위 확대로 일정이 지연될 위험", "severity": "보통", "mitigation": "핵심 사용자 흐름 1개만 남기고 부가 기능은 2차로 분리"},
                ],
                "actions": [
                    {"step": "핵심 사용자 시나리오 1개와 출시 마감일 확정", "timeframe": "1~2일차", "deliverable": "MVP 핵심 범위 문서"},
                    {"step": f"'{opt_fast}' 기준으로 초기 시드 유저용 버전 배포", "timeframe": "3~14일차", "deliverable": "작동하는 최소 제품"},
                    {"step": "리텐션 및 전환 데이터 기반으로 2차 확장 여부 결정", "timeframe": "15~21일차", "deliverable": "Go / No-Go 회고 보고서"},
                ],
                "roi_params": {"expected_upside": 8.8, "resource_cost": 3.5, "risk_level": 3.2, "reversibility": 9.2},
            }
        if loc == "zh-TW":
            opt_fast = fast_raw or "先做 2 週最小原型（MVP）+ 真實付費預售驗證"
            opt_mid = "核心差異化模組自研 + 通用能力直接複用現成方案"
            opt_heavy = heavy_raw or "直接重投入研發完整版產品"
            return {
                "category": "產品與技術決策",
                "criteria": [
                    {"name": "落地速度", "weight": 0.30},
                    {"name": "投入產出比", "weight": 0.25},
                    {"name": "需求驗證效率", "weight": 0.25},
                    {"name": "風險可控度", "weight": 0.20},
                ],
                "options": [
                    {
                        "name": opt_fast,
                        "scores": {"落地速度": 9.2, "投入產出比": 9.0, "需求驗證效率": 8.9, "風險可控度": 8.8},
                        "pros": ["以最快速度和最低人力成本拿到真實用戶回饋", "避免把寶貴時間耗在尚未驗證的基礎設施上"],
                        "cons": ["後續用戶量放大後，可能需要針對瓶頸做局部重構"],
                        "fit_scenario": "團隊精簡、時間緊、首要目標是跑通業務驗證",
                    },
                    {
                        "name": opt_mid,
                        "scores": {"落地速度": 7.8, "投入產出比": 8.0, "需求驗證效率": 7.9, "風險可控度": 8.0},
                        "pros": ["兼顧開發效率與核心壁壘，後續遷移成本低"],
                        "cons": ["架構銜接需要一定設計精力，上線略慢於純輕方案"],
                        "fit_scenario": "核心需求已基本明確、希望兼顧長期演進",
                    },
                    {
                        "name": opt_heavy,
                        "scores": {"落地速度": 4.5, "投入產出比": 5.2, "需求驗證效率": 5.0, "風險可控度": 4.8},
                        "pros": ["可控性高，長期客製自由度大"],
                        "cons": ["週期長、前期人力/資金沉沒大，容易錯過驗證窗口"],
                        "fit_scenario": "業務已跑通規模化收入且團隊人力充足",
                    },
                ],
                "risks": [
                    {"risk": "陷入「過度設計」或偽需求陷阱，上線即無人使用", "severity": "高", "mitigation": "正式深研前先拿 15–30 位目標用戶做真實使用/預售驗證"},
                    {"risk": "功能範圍蔓延導致工期失控", "severity": "中", "mitigation": "嚴格砍掉非核心功能，只保留 1 個高頻剛需主流程"},
                ],
                "actions": [
                    {"step": "鎖定 1 個最核心用戶場景與不可妥協的上線日期", "timeframe": "第 1–2 天", "deliverable": "MVP 核心功能範圍清單"},
                    {"step": f"按「{opt_fast}」搭建可體驗版本並交付首批種子用戶", "timeframe": "第 3–14 天", "deliverable": "可運行的最小閉環版本"},
                    {"step": "根據留存/付費數據決定是否投入二期重構與放大", "timeframe": "第 15–21 天", "deliverable": "Go / No-Go 覆盤結論"},
                ],
                "roi_params": {"expected_upside": 8.8, "resource_cost": 3.5, "risk_level": 3.2, "reversibility": 9.2},
            }
        # zh-CN
        opt_fast = fast_raw or "先做 2 周最小原型（MVP）+ 真实付费预售验证"
        opt_mid = "核心差异化模块自研 + 通用能力直接复用现成方案"
        opt_heavy = heavy_raw or "直接重投入研发完整版产品"
        return {
            "category": "产品与技术决策",
            "criteria": [
                {"name": "落地速度", "weight": 0.30},
                {"name": "投入产出比", "weight": 0.25},
                {"name": "需求验证效率", "weight": 0.25},
                {"name": "风险可控度", "weight": 0.20},
            ],
            "options": [
                {
                    "name": opt_fast,
                    "scores": {"落地速度": 9.2, "投入产出比": 9.0, "需求验证效率": 8.9, "风险可控度": 8.8},
                    "pros": ["以最快速度和最低人力成本拿到真实用户反馈", "避免把宝贵时间耗在尚未验证的基础设施上"],
                    "cons": ["后续用户量放大后，可能需要针对瓶颈做局部重构"],
                    "fit_scenario": "团队精简、时间紧、首要目标是跑通业务验证",
                },
                {
                    "name": opt_mid,
                    "scores": {"落地速度": 7.8, "投入产出比": 8.0, "需求验证效率": 7.9, "风险可控度": 8.0},
                    "pros": ["兼顾开发效率与核心壁垒，后续迁移成本低"],
                    "cons": ["架构衔接需要一定设计精力，上线略慢于纯轻方案"],
                    "fit_scenario": "核心需求已基本明确、希望兼顾长期演进",
                },
                {
                    "name": opt_heavy,
                    "scores": {"落地速度": 4.5, "投入产出比": 5.2, "需求验证效率": 5.0, "风险可控度": 4.8},
                    "pros": ["可控性高，长期定制自由度大"],
                    "cons": ["周期长、前期人力/资金沉没大，容易错过验证窗口"],
                    "fit_scenario": "业务已跑通规模化收入且团队人力充足",
                },
            ],
            "risks": [
                {"risk": "陷入“过度设计”或伪需求陷阱，上线即无人使用", "severity": "高", "mitigation": "正式深研前先拿 15–30 位目标用户做真实使用/预售验证"},
                {"risk": "功能范围蔓延导致工期失控", "severity": "中", "mitigation": "严格砍掉非核心功能，只保留 1 个高频刚需主流程"},
            ],
            "actions": [
                {"step": "锁定 1 个最核心用户场景与不可妥协的上线日期", "timeframe": "第 1–2 天", "deliverable": "MVP 核心功能范围清单"},
                {"step": f"按「{opt_fast}」搭建可体验版本并交付首批种子用户", "timeframe": "第 3–14 天", "deliverable": "可运行的最小闭环版本"},
                {"step": "根据留存/付费数据决定是否投入二期重构与放大", "timeframe": "第 15–21 天", "deliverable": "Go / No-Go 复盘结论"},
            ],
            "roi_params": {"expected_upside": 8.8, "resource_cost": 3.5, "risk_level": 3.2, "reversibility": 9.2},
        }

    if domain == "career":
        if loc == "en":
            o0 = opts[0] if len(opts) >= 2 else "High-growth core role with compounding skills"
            o1 = opts[1] if len(opts) >= 2 else "Higher short-term cash in a peripheral role"
            o2 = opts[2] if len(opts) >= 3 else "Stay put for 4 weeks while interviewing for a better offer"
            return {
                "category": "Career Strategy",
                "criteria": [
                    {"name": "3-Year Skill Compounding", "weight": 0.35},
                    {"name": "Cash Certainty", "weight": 0.25},
                    {"name": "Brand & Network", "weight": 0.20},
                    {"name": "Sustainability", "weight": 0.20},
                ],
                "options": [
                    {
                        "name": o0,
                        "scores": {"3-Year Skill Compounding": 8.9, "Cash Certainty": 7.6, "Brand & Network": 8.5, "Sustainability": 7.8},
                        "pros": ["Builds transferable leverage and long-term bargaining power", "Stronger career narrative for future moves"],
                        "cons": ["Year-1 cash comp may trail peak short-term offers"],
                        "fit_scenario": "Optimizing for 3-year career ceiling and compounding skills",
                    },
                    {
                        "name": o1,
                        "scores": {"3-Year Skill Compounding": 6.0, "Cash Certainty": 8.8, "Brand & Network": 6.5, "Sustainability": 6.2},
                        "pros": ["Immediate cash boost improves near-term runway"],
                        "cons": ["Risk of skill stagnation making next transition harder"],
                        "fit_scenario": "Urgent near-term cash goal with disciplined self-learning",
                    },
                    {
                        "name": o2,
                        "scores": {"3-Year Skill Compounding": 7.2, "Cash Certainty": 7.5, "Brand & Network": 7.0, "Sustainability": 8.2},
                        "pros": ["Zero transition friction while keeping optionality open"],
                        "cons": ["May miss a time-sensitive market opening"],
                        "fit_scenario": "Both current offers carry unresolved red flags",
                    },
                ],
                "risks": [
                    {"risk": "Overvaluing unvested equity or verbal promotion promises", "severity": "High", "mitigation": "Discount unwritten promises to zero; compare guaranteed cash and scope"},
                    {"risk": "Misalignment with direct manager expectations", "severity": "Medium", "mitigation": "Schedule a 15-minute pre-accept call with the hiring manager on 6-month KPIs"},
                ],
                "actions": [
                    {"step": "Compare after-tax base, core scope, and manager track record side by side", "timeframe": "Within 24h", "deliverable": "Offer Comparison Sheet"},
                    {"step": "Run 2-3 discreet backchannel checks on team stability and workload", "timeframe": "2-3 days", "deliverable": "Team Reality Check"},
                    {"step": "Negotiate scope or sign-on terms before signing final offer", "timeframe": "This week", "deliverable": "Written Confirmation"},
                ],
                "roi_params": {"expected_upside": 8.6, "resource_cost": 4.5, "risk_level": 3.8, "reversibility": 7.8},
            }
        if loc == "ja":
            o0 = opts[0] if len(opts) >= 2 else "中核業務で専門性が複利成長するポジション"
            o1 = opts[1] if len(opts) >= 2 else "短期年収は高いが周辺領域のポジション"
            o2 = opts[2] if len(opts) >= 3 else "現職に留まり4週間追加で好条件オファーを探す"
            return {
                "category": "キャリア戦略",
                "criteria": [
                    {"name": "3年後の市場価値複利", "weight": 0.35},
                    {"name": "現金収入の確実性", "weight": 0.25},
                    {"name": "ブランド・人脈", "weight": 0.20},
                    {"name": "心身の持続可能性", "weight": 0.20},
                ],
                "options": [
                    {
                        "name": o0,
                        "scores": {"3年後の市場価値複利": 8.9, "現金収入の確実性": 7.6, "ブランド・人脈": 8.5, "心身の持続可能性": 7.8},
                        "pros": ["移転可能な専門性が蓄積し交渉力が年々上昇", "次のキャリアステップにつながる実績が作れる"],
                        "cons": ["初年度の額面報酬は最高値でない可能性"],
                        "fit_scenario": "中長期の市場価値とキャリア上限を重視する場合",
                    },
                    {
                        "name": o1,
                        "scores": {"3年後の市場価値複利": 6.0, "現金収入の確実性": 8.8, "ブランド・人脈": 6.5, "心身の持続可能性": 6.2},
                        "pros": ["目先のキャッシュフローが即座に改善"],
                        "cons": ["成長鈍化により2年後の転職ハードルが上がる懸念"],
                        "fit_scenario": "短期的な資金ニーズが明確な場合",
                    },
                    {
                        "name": o2,
                        "scores": {"3年後の市場価値複利": 7.2, "現金収入の確実性": 7.5, "ブランド・人脈": 7.0, "心身の持続可能性": 8.2},
                        "pros": ["移行リスクゼロで選択肢を保持"],
                        "cons": ["現在のオファー期限を逃す可能性"],
                        "fit_scenario": "既存オファーに明確な懸念が残る場合",
                    },
                ],
                "risks": [
                    {"risk": "口頭約束や未確定ストックオプションの過大評価", "severity": "高", "mitigation": "書面記載のない約束はゼロ評価とし確定給与と業務内容のみで比較"},
                    {"risk": "直属上司との期待値ミスマッチ", "severity": "中", "mitigation": "承諾前に直属マネージャーと15分面談し半年間のKPIを確認"},
                ],
                "actions": [
                    {"step": "手取り年収・裁量範囲・上司の経歴を一覧表で並列比較", "timeframe": "24時間以内", "deliverable": "オファー比較表"},
                    {"step": "元同僚など2〜3名からチーム実態をリファレンス確認", "timeframe": "2〜3日", "deliverable": "実態メモ"},
                    {"step": "条件交渉または業務範囲の書面確認後に最終承諾", "timeframe": "今週中", "deliverable": "最終オファー承諾"},
                ],
                "roi_params": {"expected_upside": 8.6, "resource_cost": 4.5, "risk_level": 3.8, "reversibility": 7.8},
            }
        if loc == "ko":
            o0 = opts[0] if len(opts) >= 2 else "핵심 비즈니스 및 역량 복리 성장이 큰 기회"
            o1 = opts[1] if len(opts) >= 2 else "단기 현금 보상은 높지만 주변부 성격의 기회"
            o2 = opts[2] if len(opts) >= 3 else "현 직무 유지하며 4주간 더 나은 오퍼 추가 탐색"
            return {
                "category": "커리어 의사결정",
                "criteria": [
                    {"name": "3년 역량 복리", "weight": 0.35},
                    {"name": "현금 보상 확실성", "weight": 0.25},
                    {"name": "플랫폼 브랜드/네트워크", "weight": 0.20},
                    {"name": "지속 가능성", "weight": 0.20},
                ],
                "options": [
                    {
                        "name": o0,
                        "scores": {"3년 역량 복리": 8.9, "현금 보상 확실성": 7.6, "플랫폼 브랜드/네트워크": 8.5, "지속 가능성": 7.8},
                        "pros": ["전이 가능한 핵심 역량을 축적해 협상력을 지속적으로 강화", "이력서 내러티브가 매끄럽게 확장됨"],
                        "cons": ["초기 연봉 총액이 단기 최고치는 아닐 수 있음"],
                        "fit_scenario": "중장기 커리어 상한과 복리 성장을 중시할 때",
                    },
                    {
                        "name": o1,
                        "scores": {"3년 역량 복리": 6.0, "현금 보상 확실성": 8.8, "플랫폼 브랜드/네트워크": 6.5, "지속 가능성": 6.2},
                        "pros": ["단기 현금 흐름이 즉시 개선됨"],
                        "cons": ["저성장 트랙 고착 시 2년 후 이직 난이도 상승 우려"],
                        "fit_scenario": "명확한 단기 자금 목표가 있고 자기계발 관리가 가능한 경우",
                    },
                    {
                        "name": o2,
                        "scores": {"3년 역량 복리": 7.2, "현금 보상 확실성": 7.5, "플랫폼 브랜드/네트워크": 7.0, "지속 가능성": 8.2},
                        "pros": ["이직 리스크 없이 주도적 선택권 유지"],
                        "cons": ["현재 열린 채용 윈도우를 놓칠 수 있음"],
                        "fit_scenario": "기존 두 대안 모두 치명적 단점이 존재하는 경우",
                    },
                ],
                "risks": [
                    {"risk": "구두 승진 약속이나 미확정 스톡옵션에 현혹될 위험", "severity": "높음", "mitigation": "문서화되지 않은 약속은 0원으로 계산하고 확정 현금과 직무만 비교"},
                    {"risk": "직속 리더 및 팀 문화와의 미스매치", "severity": "보통", "mitigation": "최종 수락 전 직속 매니저와 15분 사전 미팅으로 6개월 KPI 확인"},
                ],
                "actions": [
                    {"step": "세후 총보상, 핵심 권한, 직속 상사 정보를 표로 나란히 정리", "timeframe": "24시간 이내", "deliverable": "오퍼 핵심 비교표"},
                    {"step": "지인/업계 네트워크 2~3명을 통해 팀 안정성 및 업무 강도 확인", "timeframe": "2~3일", "deliverable": "팀 실사 요약"},
                    {"step": "확인된 정보를 바탕으로 연봉/역할 협상 후 최종 서명", "timeframe": "이번 주 내", "deliverable": "최종 오퍼 확정"},
                ],
                "roi_params": {"expected_upside": 8.6, "resource_cost": 4.5, "risk_level": 3.8, "reversibility": 7.8},
            }
        if loc == "zh-TW":
            o0 = opts[0] if len(opts) >= 2 else "成長空間與核心業務更強的機會"
            o1 = opts[1] if len(opts) >= 2 else "短期現金更高但偏邊緣/消耗型機會"
            o2 = opts[2] if len(opts) >= 3 else "繼續騎驢找馬 4 週，爭取更優第三方 Offer"
            return {
                "category": "職業發展決策",
                "criteria": [
                    {"name": "3年能力複利", "weight": 0.35},
                    {"name": "現金確定性", "weight": 0.25},
                    {"name": "平台背書/人脈", "weight": 0.20},
                    {"name": "身心可持續性", "weight": 0.20},
                ],
                "options": [
                    {
                        "name": o0,
                        "scores": {"3年能力複利": 8.9, "現金確定性": 7.6, "平台背書/人脈": 8.5, "身心可持續性": 7.8},
                        "pros": ["能沉澱可遷移的核心能力，越往後議價權越強", "履歷敘事更順滑，進退皆有餘地"],
                        "cons": ["短期帳面薪資未必是最高選項"],
                        "fit_scenario": "看重中長期職業天花板與複利積累",
                    },
                    {
                        "name": o1,
                        "scores": {"3年能力複利": 6.0, "現金確定性": 8.8, "平台背書/人脈": 6.5, "身心可持續性": 6.2},
                        "pros": ["短期現金流立竿見影，立刻改善手頭寬裕度"],
                        "cons": ["警惕被鎖定在低成長路徑，2 年後跳槽阻力變大"],
                        "fit_scenario": "當前有明確短期資金剛需，且能自律保持外部學習",
                    },
                    {
                        "name": o2,
                        "scores": {"3年能力複利": 7.2, "現金確定性": 7.5, "平台背書/人脈": 7.0, "身心可持續性": 8.2},
                        "pros": ["零切換風險，保留主動選擇權"],
                        "cons": ["可能錯過眼前的窗口期機會"],
                        "fit_scenario": "現有兩個選項都存在明顯硬傷",
                    },
                ],
                "risks": [
                    {"risk": "被畫大餅（期權/口頭晉升）誤導真實回報", "severity": "高", "mitigation": "未落紙面條款的承諾統一按 0 折算，只比現金 + 真實業務含金量"},
                    {"risk": "忽略直屬領導與團隊真實氛圍", "severity": "中", "mitigation": "入職前務必與未來直屬主管做 15 分鐘深度對齊，了解前半年 KPI"},
                ],
                "actions": [
                    {"step": "把各選項的稅後總包、核心業務權限、直屬老闆資訊並排寫清", "timeframe": "24 小時內", "deliverable": "Offer 核心維度對比表"},
                    {"step": "透過人脈/前同事做 2–3 人背調，核實團隊穩定性與加班強度", "timeframe": "2–3 天", "deliverable": "真實團隊畫像"},
                    {"step": "據此發起一輪溫和談薪或確認核心職責邊界後再拍板", "timeframe": "本週內", "deliverable": "最終書面確認"},
                ],
                "roi_params": {"expected_upside": 8.6, "resource_cost": 4.5, "risk_level": 3.8, "reversibility": 7.8},
            }
        # zh-CN
        o0 = opts[0] if len(opts) >= 2 else "成长空间与核心业务更强的机会"
        o1 = opts[1] if len(opts) >= 2 else "短期现金更高但偏边缘/消耗型机会"
        o2 = opts[2] if len(opts) >= 3 else "继续骑驴找马 4 周，争取更优第三方 Offer"
        return {
            "category": "职业发展决策",
            "criteria": [
                {"name": "3年能力复利", "weight": 0.35},
                {"name": "现金确定性", "weight": 0.25},
                {"name": "平台背书/人脉", "weight": 0.20},
                {"name": "身心可持续性", "weight": 0.20},
            ],
            "options": [
                {
                    "name": o0,
                    "scores": {"3年能力复利": 8.9, "现金确定性": 7.6, "平台背书/人脉": 8.5, "身心可持续性": 7.8},
                    "pros": ["能沉淀可迁移的核心能力，越往后议价权越强", "简历叙事更顺滑，进退皆有余地"],
                    "cons": ["短期账面薪资未必是最高选项"],
                    "fit_scenario": "看重中长期职业天花板与复利积累",
                },
                {
                    "name": o1,
                    "scores": {"3年能力复利": 6.0, "现金确定性": 8.8, "平台背书/人脉": 6.5, "身心可持续性": 6.2},
                    "pros": ["短期现金流立竿见影，立刻改善手头宽裕度"],
                    "cons": ["警惕被锁定在低成长路径，2 年后跳槽阻力变大"],
                    "fit_scenario": "当前有明确短期资金刚需，且能自律保持外部学习",
                },
                {
                    "name": o2,
                    "scores": {"3年能力复利": 7.2, "现金确定性": 7.5, "平台背书/人脉": 7.0, "身心可持续性": 8.2},
                    "pros": ["零切换风险，保留主动选择权"],
                    "cons": ["可能错过眼前的窗口期机会"],
                    "fit_scenario": "现有两个选项都存在明显硬伤",
                },
            ],
            "risks": [
                {"risk": "被画大饼（期权/口头晋升）误导真实回报", "severity": "高", "mitigation": "未落纸面条款的承诺统一按 0 折算，只比现金 + 真实业务含金量"},
                {"risk": "忽略直属领导与团队真实氛围", "severity": "中", "mitigation": "入职前务必与未来直属主管做 15 分钟深度对齐，了解前半年 KPI"},
            ],
            "actions": [
                {"step": "把各选项的税后总包、核心业务权限、直属老板信息并排写清", "timeframe": "24 小时内", "deliverable": "Offer 核心维度对比表"},
                {"step": "通过前同事/行业人脉做 2–3 人背调，核实团队稳定性与加班强度", "timeframe": "2–3 天", "deliverable": "真实团队画像"},
                {"step": "据此发起一轮温和谈薪或确认核心职责边界后再拍板", "timeframe": "本周内", "deliverable": "最终书面确认"},
            ],
            "roi_params": {"expected_upside": 8.6, "resource_cost": 4.5, "risk_level": 3.8, "reversibility": 7.8},
        }

    # General domain
    if loc == "en":
        opt_a = opts[0] if len(opts) >= 2 else "Phased fast-feedback pilot (low cost, high reversibility)"
        opt_b = opts[1] if len(opts) >= 2 else "Full up-front commitment (high ceiling, high sunk cost)"
        opt_c = opts[2] if len(opts) >= 3 else "Staged hybrid validation (verify signal before scaling)"
        return {
            "category": "Strategic Decision",
            "criteria": [
                {"name": "Goal Alignment", "weight": 0.30},
                {"name": "Execution ROI", "weight": 0.30},
                {"name": "Safety Margin", "weight": 0.20},
                {"name": "Reversibility", "weight": 0.20},
            ],
            "options": [
                {
                    "name": opt_a,
                    "scores": {"Goal Alignment": 8.8, "Execution ROI": 9.0, "Safety Margin": 8.6, "Reversibility": 9.0},
                    "pros": ["Converts guesswork into rapid empirical feedback", "Controlled downside with high optionality"],
                    "cons": ["Requires explicit success metrics so pilot stays decisive"],
                    "fit_scenario": "Incomplete information where disciplined speed wins",
                },
                {
                    "name": opt_c,
                    "scores": {"Goal Alignment": 7.4, "Execution ROI": 7.8, "Safety Margin": 8.2, "Reversibility": 8.0},
                    "pros": ["Smooth transition balancing prudence and flexibility"],
                    "cons": ["Slightly slower momentum if decision window is narrow"],
                    "fit_scenario": "Waiting on one critical external dependency",
                },
                {
                    "name": opt_b,
                    "scores": {"Goal Alignment": 7.0, "Execution ROI": 5.8, "Safety Margin": 5.2, "Reversibility": 4.8},
                    "pros": ["Establishes immediate full-scale advantage if assumptions hold"],
                    "cons": ["High upfront cost and expensive reversal if assumptions miss"],
                    "fit_scenario": "Core assumptions already proven with high confidence",
                },
            ],
            "risks": [
                {"risk": "Over-committing resources before critical assumptions are verified", "severity": "High", "mitigation": "Split into 20% discovery budget and 80% scale budget"},
                {"risk": "Missing clear exit criteria causing prolonged indecision", "severity": "Medium", "mitigation": "Define 14-day pass/fail metrics in writing before starting"},
            ],
            "actions": [
                {"step": "Define the single most important success metric and hard constraint", "timeframe": "Today", "deliverable": "Decision Criteria Card"},
                {"step": "Launch a 7-day reversible pilot with capped resource exposure", "timeframe": "Days 1-7", "deliverable": "Empirical Pilot Data"},
                {"step": "Review pilot metrics to either scale fully or pivot cleanly", "timeframe": "Day 10", "deliverable": "Final Go/Pivot Decision"},
            ],
            "roi_params": {"expected_upside": 8.5, "resource_cost": 3.6, "risk_level": 3.4, "reversibility": 8.8},
        }
    if loc == "ja":
        opt_a = opts[0] if len(opts) >= 2 else "小さく試して検証する段階的アプローチ"
        opt_b = opts[1] if len(opts) >= 2 else "最初から全面投資する一括アプローチ"
        opt_c = opts[2] if len(opts) >= 3 else "段階的ハイブリッド案（検証後に拡大）"
        return {
            "category": "総合意思決定",
            "criteria": [
                {"name": "目標適合度", "weight": 0.30},
                {"name": "実行コスト効率", "weight": 0.30},
                {"name": "安全余裕度", "weight": 0.20},
                {"name": "可逆性", "weight": 0.20},
            ],
            "options": [
                {
                    "name": opt_a,
                    "scores": {"目標適合度": 8.8, "実行コスト効率": 9.0, "安全余裕度": 8.6, "可逆性": 9.0},
                    "pros": ["推測を低コストな実証フィードバックに変換できる", "損失上限を抑えつつ前進が速い"],
                    "cons": ["明確な検証指標を最初に決める必要がある"],
                    "fit_scenario": "不確実性が残る中で堅実に前進したい場合",
                },
                {
                    "name": opt_c,
                    "scores": {"目標適合度": 7.4, "実行コスト効率": 7.8, "安全余裕度": 8.2, "可逆性": 8.0},
                    "pros": ["移行が滑らかで調整余地を保てる"],
                    "cons": ["推進テンポがやや緩やかになる"],
                    "fit_scenario": "前提情報の確定を待ちながら進めたい場合",
                },
                {
                    "name": opt_b,
                    "scores": {"目標適合度": 7.0, "実行コスト効率": 5.8, "安全余裕度": 5.2, "可逆性": 4.8},
                    "pros": ["前提が正しければ一気に優位を築ける"],
                    "cons": ["初期コストと方向転換コストが高い"],
                    "fit_scenario": "主要仮説がすでに十分に実証されている場合",
                },
            ],
            "risks": [
                {"risk": "情報不足のまま一度に大きく賭けてしまうリスク", "severity": "高", "mitigation": "探索フェーズ（予算20%）と拡大フェーズ（80%）に分割する"},
                {"risk": "撤退基準がなく迷いが長引くリスク", "severity": "中", "mitigation": "開始前に2週間後の成功基準と撤退ラインを明文化する"},
            ],
            "actions": [
                {"step": "最も重要な成功指標1つと絶対条件を明文化", "timeframe": "今日", "deliverable": "意思決定目標カード"},
                {"step": "7日以内で完了する小規模検証アクションを開始", "timeframe": "1〜7日目", "deliverable": "初回実測フィードバック"},
                {"step": "実測結果に基づき全面投入または代替案へ切替", "timeframe": "10日目", "deliverable": "正式決定"},
            ],
            "roi_params": {"expected_upside": 8.5, "resource_cost": 3.6, "risk_level": 3.4, "reversibility": 8.8},
        }
    if loc == "ko":
        opt_a = opts[0] if len(opts) >= 2 else "소규모 빠른 검증안 (저비용 테스트 + 데이터 기반 확장)"
        opt_b = opts[1] if len(opts) >= 2 else "일괄 대규모 투입안 (높은 시작점, 긴 회수 주기)"
        opt_c = opts[2] if len(opts) >= 3 else "단계적 혼합 검증안 (선 검증 후 확장)"
        return {
            "category": "전략 의사결정",
            "criteria": [
                {"name": "목표 부합도", "weight": 0.30},
                {"name": "실행 가성비", "weight": 0.30},
                {"name": "리스크 안전 마진", "weight": 0.20},
                {"name": "행동 가역성", "weight": 0.20},
            ],
            "options": [
                {
                    "name": opt_a,
                    "scores": {"목표 부합도": 8.8, "실행 가성비": 9.0, "리스크 안전 마진": 8.6, "행동 가역성": 9.0},
                    "pros": ["추측을 저비용 실증 피드백으로 전환", "투입 통제가 가능하고 오류 복구 비용이 낮음"],
                    "cons": ["명확한 검증 지표 설정이 선행되어야 함"],
                    "fit_scenario": "정보가 불완전하지만 빠르게 전진해야 하는 상황",
                },
                {
                    "name": opt_c,
                    "scores": {"목표 부합도": 7.4, "실행 가성비": 7.8, "리스크 안전 마진": 8.2, "행동 가역성": 8.0},
                    "pros": ["안정성과 유연한 조정 여지를 균형 있게 유지"],
                    "cons": ["추진 속도가 다소 완만할 수 있음"],
                    "fit_scenario": "핵심 선행 정보 확인이 일부 남은 경우",
                },
                {
                    "name": opt_b,
                    "scores": {"목표 부합도": 7.0, "실행 가성비": 5.8, "리스크 안전 마진": 5.2, "행동 가역성": 4.8},
                    "pros": ["가정이 적중하면 단번에 선도 우위 확보"],
                    "cons": ["선행 비용과 방향 전환 비용이 큼"],
                    "fit_scenario": "핵심 가설이 이미 충분히 입증된 경우",
                },
            ],
            "risks": [
                {"risk": "정보 부족 상태에서 한 번에 과도하게 베팅할 위험", "severity": "높음", "mitigation": "탐색 단계(예산 20%)와 확장 단계(80%)로 분리 집행"},
                {"risk": "정량적 철수 기준 부재로 내적 소모가 길어질 위험", "severity": "보통", "mitigation": "착수 전 2주 뒤 성공/손절 기준을 문서로 고정"},
            ],
            "actions": [
                {"step": "가장 중요한 성공 지표 1개와 핵심 제약 확정", "timeframe": "오늘", "deliverable": "의사결정 목표 카드"},
                {"step": "7일 내 완료 가능한 소규모 검증 실행 착수", "timeframe": "1~7일차", "deliverable": "1차 실측 피드백"},
                {"step": "실측 결과 기반으로 전면 투입 또는 대안 전환 확정", "timeframe": "10일차", "deliverable": "최종 의사결정"},
            ],
            "roi_params": {"expected_upside": 8.5, "resource_cost": 3.6, "risk_level": 3.4, "reversibility": 8.8},
        }
    if loc == "zh-TW":
        opt_a = opts[0] if len(opts) >= 2 else "小步快跑驗證方案（低成本試水 + 數據驅動放大）"
        opt_b = opts[1] if len(opts) >= 2 else "一步到位重投入方案（追求高起點但週期長）"
        opt_c = opts[2] if len(opts) >= 3 else "分階段小步試錯方案（先驗證再放大）"
        return {
            "category": "綜合智能決策",
            "criteria": [
                {"name": "目標契合度", "weight": 0.30},
                {"name": "執行性價比", "weight": 0.30},
                {"name": "風險安全邊際", "weight": 0.20},
                {"name": "行動可逆性", "weight": 0.20},
            ],
            "options": [
                {
                    "name": opt_a,
                    "scores": {"目標契合度": 8.8, "執行性價比": 9.0, "風險安全邊際": 8.6, "行動可逆性": 9.0},
                    "pros": ["把決策從「猜對錯」轉化為「低成本拿真實回饋」", "投入可控、容錯率高，容易快速見到正向進展"],
                    "cons": ["需要設定清晰的驗證指標，避免淺嘗輒止"],
                    "fit_scenario": "資訊尚不完備、希望穩中求進",
                },
                {
                    "name": opt_c,
                    "scores": {"目標契合度": 7.4, "執行性價比": 7.8, "風險安全邊際": 8.2, "行動可逆性": 8.0},
                    "pros": ["過渡平緩，兼顧穩健與靈活調整空間"],
                    "cons": ["推進節奏偏慢，需防止拖延錯失窗口"],
                    "fit_scenario": "當前仍缺關鍵前置資訊",
                },
                {
                    "name": opt_b,
                    "scores": {"目標契合度": 7.0, "執行性價比": 5.8, "風險安全邊際": 5.2, "行動可逆性": 4.8},
                    "pros": ["若判斷完全準確，可一次性建立領先優勢"],
                    "cons": ["前置成本與試錯代價偏高，調頭成本大"],
                    "fit_scenario": "核心假設已被充分證實",
                },
            ],
            "risks": [
                {"risk": "資訊不足時一次性押注過大", "severity": "高", "mitigation": "拆成「探索階段（20%預算）」與「放大階段（80%預算）」"},
                {"risk": "缺乏量化退出標準導致持續內耗", "severity": "中", "mitigation": "提前寫下 2 週後的成功標準與停損線"},
            ],
            "actions": [
                {"step": "明確本次決策唯一最重要的成功指標與硬約束", "timeframe": "今天", "deliverable": "決策目標卡片"},
                {"step": "設計一個 7 天內可完成的小規模驗證動作並啟動", "timeframe": "第 1–7 天", "deliverable": "首輪實測回饋"},
                {"step": "基於實測結果決定全速投入或切換備選方案", "timeframe": "第 10 天", "deliverable": "正式決策定案"},
            ],
            "roi_params": {"expected_upside": 8.5, "resource_cost": 3.6, "risk_level": 3.4, "reversibility": 8.8},
        }
    # zh-CN
    opt_a = opts[0] if len(opts) >= 2 else "小步快跑验证方案（低成本试水 + 数据驱动放大）"
    opt_b = opts[1] if len(opts) >= 2 else "一步到位重投入方案（追求高起点但周期长）"
    opt_c = opts[2] if len(opts) >= 3 else "分阶段小步试错方案（先验证再放大）"
    return {
        "category": "综合智能决策",
        "criteria": [
            {"name": "目标契合度", "weight": 0.30},
            {"name": "执行性价比", "weight": 0.30},
            {"name": "风险安全边际", "weight": 0.20},
            {"name": "行动可逆性", "weight": 0.20},
        ],
        "options": [
            {
                "name": opt_a,
                "scores": {"目标契合度": 8.8, "执行性价比": 9.0, "风险安全边际": 8.6, "行动可逆性": 9.0},
                "pros": ["把决策从“猜对错”转化为“低成本拿真实反馈”", "投入可控、容错率高，容易快速见到正向进展"],
                "cons": ["需要设定清晰的验证指标，避免浅尝辄止"],
                "fit_scenario": "信息尚不完备、希望稳中求进",
            },
            {
                "name": opt_c,
                "scores": {"目标契合度": 7.4, "执行性价比": 7.8, "风险安全边际": 8.2, "行动可逆性": 8.0},
                "pros": ["过渡平缓，兼顾稳健与灵活调整空间"],
                "cons": ["推进节奏偏慢，需防止拖延错失窗口"],
                "fit_scenario": "当前仍缺关键前置信息",
            },
            {
                "name": opt_b,
                "scores": {"目标契合度": 7.0, "执行性价比": 5.8, "风险安全边际": 5.2, "行动可逆性": 4.8},
                "pros": ["若判断完全准确，可一次性建立领先优势"],
                "cons": ["前置成本与试错代价偏高，调头成本大"],
                "fit_scenario": "核心假设已被充分证实",
            },
        ],
        "risks": [
            {"risk": "信息不足时一次性押注过大", "severity": "高", "mitigation": "拆成“探索阶段（20%预算）”与“放大阶段（80%预算）”"},
            {"risk": "缺乏量化退出标准导致持续内耗", "severity": "中", "mitigation": "提前写下 2 周后的成功标准与止损线"},
        ],
        "actions": [
            {"step": "明确本次决策唯一最重要的成功指标与硬约束", "timeframe": "今天", "deliverable": "决策目标卡片"},
            {"step": "设计一个 7 天内可完成的小规模验证动作并启动", "timeframe": "第 1–7 天", "deliverable": "首轮实测反馈"},
            {"step": "基于实测结果决定全速投入或切换备选方案", "timeframe": "第 10 天", "deliverable": "正式决策定案"},
        ],
        "roi_params": {"expected_upside": 8.5, "resource_cost": 3.6, "risk_level": 3.4, "reversibility": 8.8},
    }


def _infer_scenario_blueprint(prompt: str, locale: str = "en") -> dict[str, Any]:
    loc = normalize_locale(locale)
    text = prompt.strip()
    extracted = _extract_candidate_options(text)
    domain = _detect_domain(text)
    bp = _localized_blueprint_templates(loc, domain, extracted)
    short_title = text[:42] + ("…" if len(text) > 42 else "")
    bp["title"] = short_title
    return bp


async def stream_local_decision_demo(
    prompt: str,
    locale: str = "en",
) -> AsyncIterator[dict[str, Any]]:
    """
    Local demo engine using the same Nanobot ToolRegistry with deterministic tiktoken metering.
    """
    loc = normalize_locale(locale)
    engine_label = _ui_str(loc, "demo_engine")
    yield {
        "type": "status",
        "mode": "local_demo",
        "engine": engine_label,
        "message": _ui_str(loc, "demo_status"),
    }
    yield _make_stage_event("understand", "active", _ui_str(loc, "understand_active"), locale=loc)
    await asyncio.sleep(0.08)

    registry = ToolRegistry()
    matrix_tool = WeightedDecisionMatrixTool()
    roi_tool = RiskRoiEvaluatorTool(locale=loc)
    save_tool = SaveDecisionRecordTool()
    for t in (matrix_tool, roi_tool, save_tool):
        registry.register(t)

    bp = _infer_scenario_blueprint(prompt, locale=loc)
    opt_names = [o["name"] for o in bp["options"]]
    reasoning_line = _ui_str(loc, "understand_done", category=bp["category"], n_opts=len(opt_names), n_crit=len(bp["criteria"]))
    yield {
        "type": "reasoning",
        "stage": "understand",
        "delta": f"{reasoning_line} ({' / '.join(opt_names)})\n",
    }
    yield _make_stage_event(
        "understand",
        "completed",
        reasoning_line,
        {"criteria": bp["criteria"], "options": opt_names},
        locale=loc,
    )
    await asyncio.sleep(0.08)

    # Stage 2 & Tool 1: weighted_decision_matrix
    yield _make_stage_event("matrix", "active", _ui_str(loc, "matrix_active"), locale=loc)
    t1_args = {
        "criteria": bp["criteria"],
        "options": [{"name": o["name"], "scores": o["scores"]} for o in bp["options"]],
    }
    t1_label, t1_stage = _get_tool_meta(matrix_tool.name, loc)
    yield {
        "type": "tool_started",
        "name": matrix_tool.name,
        "label": t1_label,
        "stage": t1_stage,
        "arguments": t1_args,
        "summary": _summarize_tool_start(matrix_tool.name, t1_args, loc),
    }
    t1_raw = await registry.execute(matrix_tool.name, t1_args)
    t1_res = json.loads(t1_raw)
    t1_sum = _summarize_tool_result(matrix_tool.name, t1_res, loc)
    yield {
        "type": "tool_completed",
        "name": matrix_tool.name,
        "label": t1_label,
        "stage": t1_stage,
        "result": t1_res,
        "summary": t1_sum,
    }
    yield _make_stage_event(
        "matrix",
        "completed",
        t1_sum,
        {
            "criteria": t1_res.get("normalized_criteria", []),
            "ranking": t1_res.get("ranking", []),
            "winner": t1_res.get("winner", ""),
            "lead_margin": t1_res.get("lead_margin", 0.0),
        },
        locale=loc,
    )
    await asyncio.sleep(0.08)

    winner_name = t1_res["winner"]
    lead_margin = t1_res["lead_margin"]

    # Stage 3 & Tool 2: risk_roi_evaluator
    yield _make_stage_event("risk_roi", "active", _ui_str(loc, "risk_active", winner=winner_name), locale=loc)
    t2_args = {"option_name": winner_name, **bp["roi_params"]}
    t2_label, t2_stage = _get_tool_meta(roi_tool.name, loc)
    yield {
        "type": "tool_started",
        "name": roi_tool.name,
        "label": t2_label,
        "stage": t2_stage,
        "arguments": t2_args,
        "summary": _summarize_tool_start(roi_tool.name, t2_args, loc),
    }
    t2_raw = await registry.execute(roi_tool.name, t2_args)
    t2_res = json.loads(t2_raw)
    t2_sum = _summarize_tool_result(roi_tool.name, t2_res, loc)
    yield {
        "type": "tool_completed",
        "name": roi_tool.name,
        "label": t2_label,
        "stage": t2_stage,
        "result": t2_res,
        "summary": t2_sum,
    }
    yield _make_stage_event("risk_roi", "completed", t2_sum, t2_res, locale=loc)
    await asyncio.sleep(0.08)

    # Stage 4: synthesize & save_decision_record (staging only)
    yield _make_stage_event("synthesize", "active", _ui_str(loc, "synth_active"), locale=loc)
    score_by_name = {item["name"]: item["total_score"] for item in t1_res["ranking"]}
    confidence = t2_res["recommended_confidence"]
    verdict = _ui_str(
        loc,
        "verdict_tpl",
        winner=winner_name,
        score=score_by_name.get(winner_name, 88),
        margin=lead_margin,
        posture=t2_res["posture"],
    )

    t3_args = {
        "title": bp["title"],
        "category": bp["category"],
        "recommended_option": winner_name,
        "confidence": confidence,
        "verdict": verdict,
    }
    t3_label, t3_stage = _get_tool_meta(save_tool.name, loc)
    yield {
        "type": "tool_started",
        "name": save_tool.name,
        "label": t3_label,
        "stage": t3_stage,
        "arguments": t3_args,
        "summary": _summarize_tool_start(save_tool.name, t3_args, loc),
    }
    t3_raw = await registry.execute(save_tool.name, t3_args)
    t3_res = json.loads(t3_raw)
    t3_sum = _summarize_tool_result(save_tool.name, t3_res, loc)
    yield {
        "type": "tool_completed",
        "name": save_tool.name,
        "label": t3_label,
        "stage": t3_stage,
        "result": t3_res,
        "summary": t3_sum,
    }

    tool_results = {
        matrix_tool.name: t1_res,
        roi_tool.name: t2_res,
        save_tool.name: t3_res,
    }

    structured = {
        "record_id": t3_res.get("record_id", ""),
        "locale": loc,
        "mode": "local_demo",
        "engine": engine_label,
        "title": bp["title"],
        "category": bp["category"],
        "summary": _ui_str(loc, "summary_tpl", prompt=prompt.strip(), n_crit=len(bp["criteria"]), n_opts=len(bp["options"])),
        "recommended_option": winner_name,
        "confidence": confidence,
        "verdict": verdict,
        "criteria": t1_res["normalized_criteria"],
        "options": [
            {
                "name": o["name"],
                "score": score_by_name.get(o["name"], 70.0),
                "pros": o["pros"],
                "cons": o["cons"],
                "fit_scenario": o["fit_scenario"],
            }
            for o in bp["options"]
        ],
        "roi_analysis": t2_res,
        "risks": bp["risks"],
        "action_plan": bp["actions"],
    }
    structured["options"].sort(key=lambda x: x["score"], reverse=True)
    structured["decision_chain"] = build_decision_chain(structured, tool_results=tool_results, trace=[], locale=loc)

    yield _make_stage_event(
        "synthesize",
        "completed",
        _ui_str(loc, "synth_done", winner=winner_name, confidence=confidence),
        {
            "recommended_option": winner_name,
            "confidence": confidence,
            "record_id": structured["record_id"],
        },
        locale=loc,
    )

    narrative = _ui_str(
        loc,
        "narrative_tpl",
        verdict=verdict,
        winner=winner_name,
        confidence=confidence,
        step=bp["actions"][0]["step"],
        timeframe=bp["actions"][0]["timeframe"],
    )
    for ch in narrative:
        yield {"type": "text_delta", "delta": ch}
        await asyncio.sleep(0.002)

    input_tokens = max(
        1,
        _count_tokens(prompt)
        + _count_tokens(json.dumps(t1_args, ensure_ascii=False))
        + _count_tokens(json.dumps(t2_args, ensure_ascii=False)),
    )
    output_tokens = max(
        1,
        _count_tokens(t1_raw)
        + _count_tokens(t2_raw)
        + _count_tokens(narrative)
        + _count_tokens(json.dumps(structured, ensure_ascii=False)),
    )
    usage_out = {
        "input_tokens": input_tokens,
        "output_tokens": output_tokens,
        "total_tokens": input_tokens + output_tokens,
    }

    yield {
        "type": "completed",
        "mode": "local_demo",
        "engine": engine_label,
        "decision": structured,
        "tools_used": [matrix_tool.name, roi_tool.name, save_tool.name],
        "usage": usage_out,
        "trace": [],
    }


stream_local_nanobot_demo = stream_local_decision_demo


# ---------------------------------------------------------------------------
# 5. Unified Streaming Entrypoint
# ---------------------------------------------------------------------------
async def run_decision_stream(
    prompt: str,
    session_key: str = "workbench:default",
    force_demo: bool = False,
    locale: str = "en",
) -> AsyncIterator[dict[str, Any]]:
    loc = normalize_locale(locale)
    llm_ready, provider, model = has_configured_llm()

    if force_demo or not llm_ready:
        async for ev in stream_local_decision_demo(prompt, locale=loc):
            yield ev
        return

    is_agy = is_agy_provider(provider)
    mode_tag = "antigravity_cli" if is_agy else "nanobot_llm"
    engine_label = f"Antigravity CLI (-gy) · {model}" if is_agy else f"{provider} · {model}"

    yield {
        "type": "status",
        "mode": mode_tag,
        "engine": engine_label,
        "message": _ui_str(loc, "live_status", engine=engine_label),
    }
    yield _make_stage_event("understand", "active", _ui_str(loc, "understand_active"), locale=loc)

    lang_instruction = _ui_str(loc, "llm_lang")
    user_instruction = (
        f"User decision prompt:\n\"{prompt.strip()}\"\n\n"
        "Follow the Decision Chief Advisor workflow:\n"
        "1. Identify core tensions and 3 mutually exclusive options, then call both `weighted_decision_matrix` "
        "and `risk_roi_evaluator` in round 1 for quantitative scoring and risk/ROI evaluation.\n"
        "2. After receiving both tool outputs, output a complete ```json ... ``` decision object containing: "
        "title, category, summary, recommended_option, confidence, verdict, options, risks, action_plan.\n"
        f"3. Language requirement: {lang_instruction}"
    )

    hook = DecisionTraceHook()
    collected_text = ""
    tools_used: list[str] = []
    tool_results: dict[str, dict[str, Any]] = {}
    current_stage = "understand"
    stage_completed: set[str] = set()
    stage_active: set[str] = {"understand"}

    try:
        async with build_nanobot_instance(tool_result_sink=tool_results, locale=loc) as bot:
            async for event in bot.stream(
                user_instruction,
                session_key=session_key,
                hooks=[hook],
            ):
                etype = event.type
                if etype == STREAM_EVENT_REASONING_DELTA and event.delta:
                    yield {
                        "type": "reasoning",
                        "stage": current_stage,
                        "delta": event.delta,
                    }
                elif etype == STREAM_EVENT_TOOL_STARTED:
                    tname = event.name or "tool"
                    targs = event.arguments if isinstance(event.arguments, dict) else {}
                    tlabel, tstage = _get_tool_meta(tname, loc, current_stage)
                    tools_used.append(tname)

                    if "understand" not in stage_completed:
                        understand_data: dict[str, Any] = {}
                        if tname == "weighted_decision_matrix":
                            crit = targs.get("criteria") or []
                            opts = [
                                o.get("name")
                                for o in (targs.get("options") or [])
                                if isinstance(o, dict) and o.get("name")
                            ]
                            understand_data = {"criteria": crit, "options": opts}
                            u_sum = _ui_str(loc, "understand_tools_done", n_opts=len(opts), n_crit=len(crit))
                        else:
                            u_sum = _ui_str(loc, "understand_generic_done")
                        stage_completed.add("understand")
                        yield _make_stage_event("understand", "completed", u_sum, understand_data, locale=loc)

                    if tstage not in stage_active and tstage in STAGE_META:
                        stage_active.add(tstage)
                        current_stage = tstage
                        yield _make_stage_event(tstage, "active", _summarize_tool_start(tname, targs, loc), locale=loc)

                    yield {
                        "type": "tool_started",
                        "name": tname,
                        "label": tlabel,
                        "stage": tstage,
                        "arguments": targs,
                        "summary": _summarize_tool_start(tname, targs, loc),
                    }
                elif etype == STREAM_EVENT_TOOL_COMPLETED:
                    tname = event.name or "tool"
                    tlabel, tstage = _get_tool_meta(tname, loc, current_stage)
                    parsed_res = _parse_tool_result(event.content or "")
                    if not isinstance(parsed_res, dict) and tname in tool_results:
                        parsed_res = tool_results[tname]
                    elif isinstance(parsed_res, dict):
                        tool_results[tname] = parsed_res
                    summary = _summarize_tool_result(tname, parsed_res, loc)

                    yield {
                        "type": "tool_completed",
                        "name": tname,
                        "label": tlabel,
                        "stage": tstage,
                        "result": parsed_res,
                        "summary": summary,
                    }

                    if tname == "weighted_decision_matrix" and isinstance(parsed_res, dict):
                        stage_completed.add("matrix")
                        yield _make_stage_event(
                            "matrix",
                            "completed",
                            summary,
                            {
                                "criteria": parsed_res.get("normalized_criteria", []),
                                "ranking": parsed_res.get("ranking", []),
                                "winner": parsed_res.get("winner", ""),
                                "lead_margin": parsed_res.get("lead_margin", 0.0),
                            },
                            locale=loc,
                        )
                    elif tname == "risk_roi_evaluator" and isinstance(parsed_res, dict):
                        stage_completed.add("risk_roi")
                        yield _make_stage_event("risk_roi", "completed", summary, parsed_res, locale=loc)

                    if (
                        "matrix" in stage_completed
                        and "risk_roi" in stage_completed
                        and "synthesize" not in stage_active
                    ):
                        stage_active.add("synthesize")
                        current_stage = "synthesize"
                        yield _make_stage_event(
                            "synthesize",
                            "active",
                            _ui_str(loc, "synth_active"),
                            locale=loc,
                        )
                elif etype == STREAM_EVENT_TOOL_FAILED:
                    yield {
                        "type": "tool_failed",
                        "name": event.name or "tool",
                        "error": event.error or "tool execution failed",
                    }
                elif etype == STREAM_EVENT_TEXT_DELTA and event.delta:
                    collected_text += event.delta
                    yield {"type": "text_delta", "delta": event.delta}
                elif etype == STREAM_EVENT_RUN_COMPLETED:
                    final_content = (event.result.content if event.result else "") or collected_text
                    parsed = extract_json_block(final_content)
                    if not isinstance(parsed, dict):
                        raise RuntimeError(
                            f"Model output did not contain valid structured decision JSON ({final_content[:120]!r})"
                        )

                    normalized = _normalize_decision_payload(
                        parsed=parsed,
                        prompt=prompt,
                        tool_results=tool_results,
                        mode_tag=mode_tag,
                        engine_label=engine_label,
                        locale=loc,
                        trace=hook.trace,
                    )

                    if "save_decision_record" not in tool_results:
                        if "synthesize" not in stage_active:
                            stage_active.add("synthesize")
                            current_stage = "synthesize"
                            yield _make_stage_event("synthesize", "active", _ui_str(loc, "synth_archive"), locale=loc)
                        save_tool = SaveDecisionRecordTool()
                        save_args = {
                            "title": normalized["title"],
                            "category": normalized["category"],
                            "recommended_option": normalized["recommended_option"],
                            "confidence": normalized["confidence"],
                            "verdict": normalized["verdict"],
                        }
                        slabel, sstage = _get_tool_meta(save_tool.name, loc, "synthesize")
                        tools_used.append(save_tool.name)
                        yield {
                            "type": "tool_started",
                            "name": save_tool.name,
                            "label": slabel,
                            "stage": sstage,
                            "arguments": save_args,
                            "summary": _summarize_tool_start(save_tool.name, save_args, loc),
                        }
                        save_raw = await save_tool.execute(**save_args)
                        save_res = _parse_tool_result(save_raw)
                        if isinstance(save_res, dict):
                            tool_results[save_tool.name] = save_res
                            normalized["record_id"] = save_res.get("record_id", "")
                            normalized["decision_chain"] = build_decision_chain(
                                normalized, tool_results=tool_results, trace=hook.trace, locale=loc
                            )
                        yield {
                            "type": "tool_completed",
                            "name": save_tool.name,
                            "label": slabel,
                            "stage": sstage,
                            "result": save_res,
                            "summary": _summarize_tool_result(save_tool.name, save_res, loc),
                        }

                    done_label = _ui_str(loc, "stage_done")
                    for st in ("understand", "matrix", "risk_roi"):
                        if st not in stage_completed:
                            stage_completed.add(st)
                            yield _make_stage_event(st, "completed", done_label, locale=loc)

                    stage_completed.add("synthesize")
                    yield _make_stage_event(
                        "synthesize",
                        "completed",
                        _ui_str(
                            loc,
                            "synth_done",
                            winner=normalized["recommended_option"],
                            confidence=normalized["confidence"],
                        ),
                        {
                            "recommended_option": normalized["recommended_option"],
                            "confidence": normalized["confidence"],
                            "record_id": normalized["record_id"],
                        },
                        locale=loc,
                    )

                    raw_usage = event.result.usage if event.result else {}
                    if hasattr(raw_usage, "__dataclass_fields__"):
                        from dataclasses import asdict
                        usage_out = asdict(raw_usage)
                    elif isinstance(raw_usage, dict):
                        usage_out = raw_usage
                    else:
                        usage_out = {}

                    yield {
                        "type": "completed",
                        "mode": mode_tag,
                        "engine": engine_label,
                        "decision": normalized,
                        "raw_text": final_content,
                        "tools_used": list(dict.fromkeys(tools_used)),
                        "usage": usage_out,
                        "trace": hook.trace,
                    }
                elif etype == STREAM_EVENT_RUN_FAILED:
                    raise RuntimeError(event.error or "Decision Agent run failed")
    except Exception as exc:
        yield {
            "type": "error",
            "message": _ui_str(loc, "fallback_error", engine=engine_label, exc=exc),
        }
        async for ev in stream_local_decision_demo(prompt, locale=loc):
            yield ev


def list_decision_history(limit: int = 20) -> list[dict[str, Any]]:
    if not DECISIONS_FILE.exists():
        return []
    records: list[dict[str, Any]] = []
    for line in DECISIONS_FILE.read_text(encoding="utf-8").splitlines():
        line = line.strip()
        if not line:
            continue
        try:
            records.append(json.loads(line))
        except Exception:
            continue
    return list(reversed(records[-limit:]))
