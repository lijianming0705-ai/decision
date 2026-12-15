# -*- coding: utf-8 -*-
"""
Nanobot 智能决策工作台 — 核心 Agent 与自定义决策工具引擎

深度集成 HKUDS/nanobot (nanobot-ai) Python SDK:
  - 使用 Nanobot.from_runtime_config(Config) 加载运行时
  - 通过 bot.tool_registry.register(...) 注册 3 个专业决策 Tool
  - 使用 AgentHook (DecisionTraceHook) 实时捕获推理迭代、工具调用与耗时
  - 通过 bot.stream(...) 输出流式事件给 WebUI
  - 当尚未配置 API Key 时，提供“本地决策引擎（同样复用同一套 Nanobot ToolRegistry）”实现零门槛开箱体验
"""

from __future__ import annotations

import asyncio
import json
import os
import re
import time
import uuid
from datetime import datetime
from pathlib import Path
from typing import Any, AsyncIterator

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
from nanobot.prompt_assembly import build_context_builder
from nanobot.agent.hook import AgentHook, AgentHookContext
from nanobot.agent.loop import AgentLoop
from nanobot.agent.tools.base import Tool
from nanobot.agent.tools.registry import ToolRegistry
from nanobot.config.schema import Config

from antigravity_provider import (
    AntigravityCLIProvider,
    DEFAULT_AGY_MODEL,
    list_agy_models,
    resolve_agy_binary,
)

AGY_PROVIDER_ALIASES = {"antigravity_cli", "antigravity", "antigravitycli", "agy", "-gy", "gy"}

BASE_DIR = Path(__file__).resolve().parent
CONFIG_PATH = BASE_DIR / "config.json"
WORKSPACE_DIR = BASE_DIR / "workspace"
DECISIONS_FILE = WORKSPACE_DIR / "decisions.jsonl"


# ---------------------------------------------------------------------------
# 1. 自定义 Nanobot 决策工具 (继承 nanobot.agent.tools.base.Tool)
# ---------------------------------------------------------------------------
class WeightedDecisionMatrixTool(Tool):
    """多维度加权决策矩阵打分工具。"""

    @property
    def name(self) -> str:
        return "weighted_decision_matrix"

    @property
    def description(self) -> str:
        return (
            "对多个候选方案按自定义维度与权重进行量化打分，输出标准化 0-100 总分、排名与差距分析。"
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
                    "description": "评估维度列表，每项包含 name 和 weight（权重正数）",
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
                    "description": "候选方案列表，每项包含 name 和 scores（维度名到 0-10 分数的映射）",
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
        return json.dumps(
            {
                "normalized_criteria": norm_criteria,
                "ranking": ranked,
                "winner": winner["name"] if winner else "",
                "lead_margin": margin,
            },
            ensure_ascii=False,
        )


class RiskRoiEvaluatorTool(Tool):
    """风险与投入产出比（ROI / 可逆性）评估工具。"""

    @property
    def name(self) -> str:
        return "risk_roi_evaluator"

    @property
    def description(self) -> str:
        return (
            "评估推荐方案的收益潜力、成本压力、执行风险与可逆性，输出综合信心指数和止损建议级别。"
        )

    @property
    def read_only(self) -> bool:
        return True

    @property
    def parameters(self) -> dict[str, Any]:
        return {
            "type": "object",
            "properties": {
                "option_name": {"type": "string", "description": "待评估方案名称"},
                "expected_upside": {"type": "number", "description": "预期收益/价值 (1-10)"},
                "resource_cost": {"type": "number", "description": "资金/精力/时间成本 (1-10，越高越贵)"},
                "risk_level": {"type": "number", "description": "失败或不确定性风险 (1-10，越高越险)"},
                "reversibility": {"type": "number", "description": "可逆性/试错退路 (1-10，越高越好掉头)"},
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
        if risk >= 7.5 and rev <= 4:
            posture = "谨慎试水（高不可逆风险，务必先做小范围验证）"
        elif roi_index >= 75:
            posture = "果断推进（高性价比与安全边际）"
        else:
            posture = "分阶段推进（设好里程碑止损点）"

        return json.dumps(
            {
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
            },
            ensure_ascii=False,
        )


class SaveDecisionRecordTool(Tool):
    """将最终决策持久化到 Nanobot 工作区历史库。"""

    def __init__(self, store_path: Path = DECISIONS_FILE) -> None:
        self._store_path = store_path

    @property
    def name(self) -> str:
        return "save_decision_record"

    @property
    def description(self) -> str:
        return "把本次智能决策的标题、分类、推荐结论和信心指数归档到工作台历史记录中。"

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
        self._store_path.parent.mkdir(parents=True, exist_ok=True)
        record_id = f"dec_{uuid.uuid4().hex[:8]}"
        entry = {
            "id": record_id,
            "created_at": datetime.now().strftime("%Y-%m-%d %H:%M:%S"),
            "title": kwargs.get("title", "未命名决策"),
            "category": kwargs.get("category", "综合决策"),
            "recommended_option": kwargs.get("recommended_option", ""),
            "confidence": int(kwargs.get("confidence", 80)),
            "verdict": kwargs.get("verdict", ""),
        }
        with self._store_path.open("a", encoding="utf-8") as f:
            f.write(json.dumps(entry, ensure_ascii=False) + "\n")
        return json.dumps({"saved": True, "record_id": record_id}, ensure_ascii=False)


# ---------------------------------------------------------------------------
# 2. 自定义 Nanobot AgentHook — 追踪每轮思考与工具执行耗时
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
# 3. 配置读写与状态检测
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
    """检查当前 config.json 是否已配置可用的模型提供商（支持 Antigravity CLI -gy 及云端 API）。"""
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


def build_nanobot_instance() -> Nanobot:
    """用项目 config.json 构造 Nanobot 实例并注册 3 个决策工具（默认挂载 Antigravity CLI -gy）。"""
    WORKSPACE_DIR.mkdir(parents=True, exist_ok=True)
    raw = load_raw_config()
    defaults = raw.setdefault("agents", {}).setdefault("defaults", {})
    defaults["workspace"] = str(WORKSPACE_DIR)
    provider_name = defaults.get("provider", "antigravity_cli")
    model_name = defaults.get("model", DEFAULT_AGY_MODEL)

    if is_agy_provider(provider_name):
        agy_cfg = raw.get("antigravity_cli") or {}
        agy_provider = AntigravityCLIProvider(
            model=model_name or agy_cfg.get("model") or DEFAULT_AGY_MODEL,
            agy_path=agy_cfg.get("binary_path") or None,
            effort=agy_cfg.get("effort") or None,
            workspace=str(WORKSPACE_DIR),
        )
        # 构造不含自定义顶级键的干净 Nanobot Config，将 agy_provider 直接注入 AgentLoop
        clean_raw = {k: v for k, v in raw.items() if k != "antigravity_cli"}
        clean_defaults = dict(clean_raw.get("agents", {}).get("defaults", {}))
        clean_defaults["provider"] = "auto"
        clean_defaults["model"] = agy_provider.get_default_model()
        clean_raw["agents"] = {"defaults": clean_defaults}
        config = Config.model_validate(clean_raw)

        tools = ToolRegistry()
        for tool in (WeightedDecisionMatrixTool(), RiskRoiEvaluatorTool(), SaveDecisionRecordTool()):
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
    for tool in (WeightedDecisionMatrixTool(), RiskRoiEvaluatorTool(), SaveDecisionRecordTool()):
        bot.tool_registry.register(tool)
    return bot


def extract_json_block(text: str) -> dict[str, Any] | None:
    """从 Nanobot Agent 输出中提取结构化决策 JSON。"""
    m = re.search(r"```json\s*(\{.*?\})\s*```", text, re.DOTALL)
    candidates = [m.group(1)] if m else []
    if not candidates:
        start = text.find("{")
        end = text.rfind("}")
        if start != -1 and end > start:
            candidates.append(text[start : end + 1])
    for cand in candidates:
        try:
            obj = json.loads(cand)
            if isinstance(obj, dict) and "recommended_option" in obj:
                return obj
        except Exception:
            continue
    return None


# ---------------------------------------------------------------------------
# 4. 内置本地决策演示引擎（未填 API Key 时自动接管，同样调用 Nanobot ToolRegistry）
# ---------------------------------------------------------------------------
def _infer_scenario_blueprint(prompt: str) -> dict[str, Any]:
    """根据用户输入的一句话智能识别领域、提取候选选项并生成评估蓝图。"""
    text = prompt.strip()

    # 尝试从“还是 / 或者 / vs / 对比”中解析用户提到的真实选项
    extracted_opts: list[str] = []
    if any(k in text for k in ("还是", "或者", "VS", "vs", "对比")):
        # 粗粒度切片提取候选表述
        clean = re.sub(r"[？?！!。]", "", text)
        for sep in ("纠结", "犹豫", "不知道", "选", "该", "应该", "是"):
            if sep in clean:
                tail = clean.split(sep, 1)[-1]
                parts = re.split(r"还是|或者|、|/|vs|VS|，", tail)
                parts = [p.strip(" 呢啊吧吗好去拿做买") for p in parts if 2 <= len(p.strip()) <= 22]
                if len(parts) >= 2:
                    extracted_opts = parts[:3]
                    break

    # 场景识别（含资金/房贷/预算优先按资产与副业组合评估）
    if any(k in text for k in ("房贷", "理财", "买房", "股票", "基金", "投资", "预算", "存款", "攒钱", "万")):
        category = "财务与资产决策"
        criteria = [
            {"name": "确定性收益", "weight": 0.30},
            {"name": "本金安全垫", "weight": 0.30},
            {"name": "资金流动性", "weight": 0.20},
            {"name": "长期增值潜力", "weight": 0.20},
        ]
        opt_names = extracted_opts if len(extracted_opts) >= 2 else ["部分提前还贷/稳健固收", "投入高弹性副业/风险资产", "保持现金观望"]
        hybrid_name = f"70% 稳健执行「{opt_names[0]}」+ 30% 低风险试错「{opt_names[1]}」"
        options = [
            {
                "name": hybrid_name,
                "scores": {"确定性收益": 8.6, "本金安全垫": 9.1, "资金流动性": 8.4, "长期增值潜力": 8.1},
                "pros": ["先守住家庭现金流与本金安全底线，心理压力最小", f"留出独立试错预算验证「{opt_names[1]}」，兼顾上限弹性"],
                "cons": ["需要严格遵守资金分账纪律，避免超预算追加"],
                "fit_scenario": "既想稳健降风险，又不想错过高回报成长机会",
            },
            {
                "name": f"全额投入「{opt_names[0]}」",
                "scores": {"确定性收益": 8.2, "本金安全垫": 8.5, "资金流动性": 6.4, "长期增值潜力": 6.0},
                "pros": ["方案简单明确、确定性高，几乎零操心成本"],
                "cons": ["资金全部锁死在单一方向，失去灵活性与向上弹性"],
                "fit_scenario": "极度厌恶不确定性、追求零折腾",
            },
            {
                "name": f"全额押注「{opt_names[1]}」",
                "scores": {"确定性收益": 5.4, "本金安全垫": 4.8, "资金流动性": 5.6, "长期增值潜力": 8.9},
                "pros": ["若一次成功，长期收益天花板最高"],
                "cons": ["前期试错与沉没成本偏高，一旦不及预期会冲击安全垫"],
                "fit_scenario": "已有明确订单验证且能承受全额试错风险",
            },
        ]
        risks = [
            {"risk": "把流动性全部锁死，突发用钱时被迫折价变现", "severity": "高", "mitigation": "先单独划出 6–12 个月家庭刚性支出作为不可动用应急金"},
            {"risk": "副业/进取项前期盲目砸钱，超出可控边界", "severity": "高", "mitigation": "试错预算严格控制在总资金 20%–30% 以内，未跑通正向反馈绝不加仓"},
        ]
        actions = [
            {"step": "盘点现有负债利率、现金流与未来 12 个月刚性开支", "timeframe": "今天", "deliverable": "家庭资产与利率清单"},
            {"step": "先隔离应急备用金，再按 7:3 划定稳健盘与试错盘预算", "timeframe": "3 天内", "deliverable": "资金分账方案"},
            {"step": f"用 30% 预算内的极小成本先跑通「{opt_names[1]}」首轮验证", "timeframe": "30 天内", "deliverable": "真实数据复盘与追加/止损决策"},
        ]
        roi_params = {"expected_upside": 8.5, "resource_cost": 3.8, "risk_level": 3.0, "reversibility": 8.8}

    elif any(k in text for k in ("硬件", "产品", "创业", "副业", "MVP", "mvp", "项目", "儿童", "App", "小程序", "SaaS", "后端", "架构")):
        category = "产品与技术决策"
        criteria = [
            {"name": "落地速度", "weight": 0.30},
            {"name": "投入产出比", "weight": 0.25},
            {"name": "需求验证效率", "weight": 0.25},
            {"name": "风险可控度", "weight": 0.20},
        ]
        if len(extracted_opts) >= 2:
            opt_a, opt_b = extracted_opts[0], extracted_opts[1]
            # 识别更轻量/云服务/MVP倾向的选项排前面
            light_kw = ("现成", "云", "MVP", "mvp", "低成本", "原型", "托管", "开源", "Supabase", "飞书")
            if any(k in opt_b for k in light_kw) and not any(k in opt_a for k in light_kw):
                opt_fast, opt_heavy = opt_b, opt_a
            else:
                opt_fast, opt_heavy = opt_a, opt_b
            opt_mid = "核心差异化模块自研 + 通用能力直接复用现成方案"
        else:
            opt_fast = "先做 2 周最小原型（MVP）+ 真实付费预售验证"
            opt_heavy = "直接重投入研发完整版产品"
            opt_mid = "核心功能自研 + 外围能力用现成工具拼装"
        options = [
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
        ]
        risks = [
            {"risk": "陷入“过度设计”或伪需求陷阱，上线即无人使用", "severity": "高", "mitigation": "正式深研前先拿 15–30 位目标用户做真实使用/预售验证"},
            {"risk": "功能范围蔓延导致工期失控", "severity": "中", "mitigation": "严格砍掉非核心功能，只保留 1 个高频刚需主流程"},
        ]
        actions = [
            {"step": "锁定 1 个最核心用户场景与不可妥协的上线日期", "timeframe": "第 1–2 天", "deliverable": "MVP 核心功能范围清单"},
            {"step": f"按「{opt_fast}」搭建可体验版本并交付首批种子用户", "timeframe": "第 3–14 天", "deliverable": "可运行的最小闭环版本"},
            {"step": "根据留存/付费数据决定是否投入二期重构与放大", "timeframe": "第 15–21 天", "deliverable": "Go / No-Go 复盘结论"},
        ]
        roi_params = {"expected_upside": 8.8, "resource_cost": 3.5, "risk_level": 3.2, "reversibility": 9.2}

    elif any(k in text for k in ("offer", "Offer", "跳槽", "工作", "岗位", "外包", "辞职", "读研", "转行", "职业", "公司")):
        category = "职业发展决策"
        criteria = [
            {"name": "3年能力复利", "weight": 0.35},
            {"name": "现金确定性", "weight": 0.25},
            {"name": "平台背书/人脉", "weight": 0.20},
            {"name": "身心可持续性", "weight": 0.20},
        ]
        opt_names = extracted_opts if len(extracted_opts) >= 2 else ["成长空间与核心业务更强的机会", "短期现金更高但偏边缘/消耗型机会", "暂留现岗边补短板边看更好机会"]
        if len(opt_names) == 2:
            opt_names.append("继续骑驴找马 4 周，争取更优第三方 Offer")
        options = [
            {
                "name": opt_names[0],
                "scores": {"3年能力复利": 8.9, "现金确定性": 7.6, "平台背书/人脉": 8.5, "身心可持续性": 7.8},
                "pros": ["能沉淀可迁移的核心能力，越往后议价权越强", "简历叙事更顺滑，进退皆有余地"],
                "cons": ["短期账面薪资未必是最高选项"],
                "fit_scenario": "看重中长期职业天花板与复利积累",
            },
            {
                "name": opt_names[1],
                "scores": {"3年能力复利": 6.0, "现金确定性": 8.8, "平台背书/人脉": 6.5, "身心可持续性": 6.2},
                "pros": ["短期现金流立竿见影，立刻改善手头宽裕度"],
                "cons": ["警惕被锁定在低成长路径，2 年后跳槽阻力变大"],
                "fit_scenario": "当前有明确短期资金刚需，且能自律保持外部学习",
            },
            {
                "name": opt_names[2],
                "scores": {"3年能力复利": 7.2, "现金确定性": 7.5, "平台背书/人脉": 7.0, "身心可持续性": 8.2},
                "pros": ["零切换风险，保留主动选择权"],
                "cons": ["可能错过眼前的窗口期机会"],
                "fit_scenario": "现有两个选项都存在明显硬伤",
            },
        ]
        risks = [
            {"risk": "被画大饼（期权/口头晋升）误导真实回报", "severity": "高", "mitigation": "未落纸面条款的承诺统一按 0 折算，只比现金 + 真实业务含金量"},
            {"risk": "忽略直属领导与团队真实氛围", "severity": "中", "mitigation": "入职前务必与未来直属主管做 15 分钟深度对齐，了解前半年 KPI"},
        ]
        actions = [
            {"step": "把各选项的税后总包、核心业务权限、直属老板信息并排写清", "timeframe": "24 小时内", "deliverable": "Offer 核心维度对比表"},
            {"step": "通过脉脉/前同事做 2–3 人背调，核实团队稳定性与加班强度", "timeframe": "2–3 天", "deliverable": "真实团队画像"},
            {"step": "据此发起一轮温和谈薪或确认核心职责边界后再拍板", "timeframe": "本周内", "deliverable": "最终书面确认"},
        ]
        roi_params = {"expected_upside": 8.6, "resource_cost": 4.5, "risk_level": 3.8, "reversibility": 7.8}

    else:
        category = "综合智能决策"
        criteria = [
            {"name": "目标契合度", "weight": 0.30},
            {"name": "执行性价比", "weight": 0.30},
            {"name": "风险安全边际", "weight": 0.20},
            {"name": "行动可逆性", "weight": 0.20},
        ]
        if len(extracted_opts) >= 2:
            opt_a, opt_b = extracted_opts[0], extracted_opts[1]
            opt_c = extracted_opts[2] if len(extracted_opts) >= 3 else "分阶段小步试错方案（先验证再放大）"
        else:
            opt_a = "小步快跑验证方案（低成本试水 + 数据驱动放大）"
            opt_b = "一步到位重投入方案（追求高起点但周期长）"
            opt_c = "维持现状观察方案（保留弹性等待更明确信号）"
        options = [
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
        ]
        risks = [
            {"risk": "信息不足时一次性押注过大", "severity": "高", "mitigation": "拆成“探索阶段（20%预算）”与“放大阶段（80%预算）”"},
            {"risk": "缺乏量化退出标准导致持续内耗", "severity": "中", "mitigation": "提前写下 2 周后的成功标准与止损线"},
        ]
        actions = [
            {"step": "明确本次决策唯一最重要的成功指标与硬约束", "timeframe": "今天", "deliverable": "决策目标卡片"},
            {"step": "设计一个 7 天内可完成的小规模验证动作并启动", "timeframe": "第 1–7 天", "deliverable": "首轮实测反馈"},
            {"step": "基于实测结果决定全速投入或切换备选方案", "timeframe": "第 10 天", "deliverable": "正式决策定案"},
        ]
        roi_params = {"expected_upside": 8.5, "resource_cost": 3.6, "risk_level": 3.4, "reversibility": 8.8}

    short_title = text[:28] + ("…" if len(text) > 28 else "")
    return {
        "title": short_title,
        "category": category,
        "criteria": criteria,
        "options": options,
        "risks": risks,
        "actions": actions,
        "roi_params": roi_params,
    }


async def stream_local_nanobot_demo(prompt: str) -> AsyncIterator[dict[str, Any]]:
    """
    未配置云端 API Key 时的本地演示引擎：
    真实调用注册在 Nanobot ToolRegistry 中的 3 个决策工具，输出与真 LLM 模式完全一致的 SSE 事件流。
    """
    yield {
        "type": "status",
        "mode": "local_demo",
        "message": "当前未配置云端 API Key，已自动启用「Nanobot 本地决策工具链（演示模式）」——可在右上角一键填入模型 Key 切换真 LLM Agent。",
    }
    await asyncio.sleep(0.15)

    # 真实使用 Nanobot 的 ToolRegistry 注册并执行工具
    registry = ToolRegistry()
    matrix_tool = WeightedDecisionMatrixTool()
    roi_tool = RiskRoiEvaluatorTool()
    save_tool = SaveDecisionRecordTool()
    for t in (matrix_tool, roi_tool, save_tool):
        registry.register(t)

    bp = _infer_scenario_blueprint(prompt)
    yield {
        "type": "reasoning",
        "delta": f"已识别决策类型：【{bp['category']}】。正在拆解候选方案并调度 Nanobot 决策工具进行量化加权评分与风险评估……\n",
    }
    await asyncio.sleep(0.2)

    # Tool 1: weighted_decision_matrix
    t1_args = {
        "criteria": bp["criteria"],
        "options": [{"name": o["name"], "scores": o["scores"]} for o in bp["options"]],
    }
    yield {"type": "tool_started", "name": matrix_tool.name, "arguments": t1_args}
    t1_raw = await registry.execute(matrix_tool.name, t1_args)
    t1_res = json.loads(t1_raw)
    yield {"type": "tool_completed", "name": matrix_tool.name, "result": t1_res}
    await asyncio.sleep(0.18)

    winner_name = t1_res["winner"]
    lead_margin = t1_res["lead_margin"]

    # Tool 2: risk_roi_evaluator
    t2_args = {"option_name": winner_name, **bp["roi_params"]}
    yield {"type": "tool_started", "name": roi_tool.name, "arguments": t2_args}
    t2_raw = await registry.execute(roi_tool.name, t2_args)
    t2_res = json.loads(t2_raw)
    yield {"type": "tool_completed", "name": roi_tool.name, "result": t2_res}
    await asyncio.sleep(0.18)

    score_by_name = {item["name"]: item["total_score"] for item in t1_res["ranking"]}
    confidence = t2_res["recommended_confidence"]
    verdict = (
        f"综合多维度加权评分与风险评估，建议优先选择「{winner_name}」"
        f"（综合得分 {score_by_name.get(winner_name, 88)} 分，领先第二名 {lead_margin} 分）。"
        f"执行姿态：{t2_res['posture']}。"
    )

    # Tool 3: save_decision_record
    t3_args = {
        "title": bp["title"],
        "category": bp["category"],
        "recommended_option": winner_name,
        "confidence": confidence,
        "verdict": verdict,
    }
    yield {"type": "tool_started", "name": save_tool.name, "arguments": t3_args}
    t3_raw = await registry.execute(save_tool.name, t3_args)
    t3_res = json.loads(t3_raw)
    yield {"type": "tool_completed", "name": save_tool.name, "result": t3_res}

    structured = {
        "record_id": t3_res.get("record_id", ""),
        "mode": "local_demo",
        "title": bp["title"],
        "category": bp["category"],
        "summary": f"围绕「{prompt.strip()}」，基于 {len(bp['criteria'])} 项核心权重维度对 {len(bp['options'])} 个方案完成量化评估与风险对冲分析。",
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
    # 按分数降序
    structured["options"].sort(key=lambda x: x["score"], reverse=True)

    narrative = (
        f"### 最终裁决\n{verdict}\n\n"
        f"- **首选方案**：{winner_name}（信心指数 **{confidence}%**）\n"
        f"- **下一步第一步**：{bp['actions'][0]['step']}（{bp['actions'][0]['timeframe']}）\n"
    )
    for ch in narrative:
        yield {"type": "text_delta", "delta": ch}
        await asyncio.sleep(0.004)

    yield {
        "type": "completed",
        "mode": "local_demo",
        "decision": structured,
        "tools_used": [matrix_tool.name, roi_tool.name, save_tool.name],
    }


# ---------------------------------------------------------------------------
# 5. 统一对外流式决策入口（优先真实 Nanobot Agent，无 Key 时自动无缝降级）
# ---------------------------------------------------------------------------
async def run_decision_stream(
    prompt: str,
    session_key: str = "workbench:default",
    force_demo: bool = False,
) -> AsyncIterator[dict[str, Any]]:
    llm_ready, provider, model = has_configured_llm()

    if force_demo or not llm_ready:
        async for ev in stream_local_nanobot_demo(prompt):
            yield ev
        return

    is_agy = is_agy_provider(provider)
    mode_tag = "antigravity_cli" if is_agy else "nanobot_llm"
    engine_label = f"Antigravity CLI (-gy) · {model}" if is_agy else f"{provider} · {model}"

    yield {
        "type": "status",
        "mode": mode_tag,
        "message": f"正在启动 Nanobot Agent（{engine_label}），自主调度决策工具进行深度分析……",
    }

    user_instruction = (
        f"用户输入了一句需要智能决策的问题：\n「{prompt.strip()}」\n\n"
        "请你严格按照工作区 SOUL.md 中的决策流程：\n"
        "1. 先拆解 3 个互斥方案，并在第 1 轮同时调用 `weighted_decision_matrix` 和 `risk_roi_evaluator` 完成量化打分与风险评估；\n"
        "2. 拿到工具结果后，调用 `save_decision_record` 归档最终结论；\n"
        "3. 最后输出完整的 ```json ... ``` 结构化决策对象（字段：title, category, summary, "
        "recommended_option, confidence, verdict, options, risks, action_plan）。"
    )

    hook = DecisionTraceHook()
    collected_text = ""
    tools_used: list[str] = []

    try:
        async with build_nanobot_instance() as bot:
            async for event in bot.stream(
                user_instruction,
                session_key=session_key,
                hooks=[hook],
            ):
                etype = event.type
                if etype == STREAM_EVENT_REASONING_DELTA and event.delta:
                    yield {"type": "reasoning", "delta": event.delta}
                elif etype == STREAM_EVENT_TOOL_STARTED:
                    if event.name:
                        tools_used.append(event.name)
                    yield {
                        "type": "tool_started",
                        "name": event.name or "tool",
                        "arguments": event.arguments or {},
                    }
                elif etype == STREAM_EVENT_TOOL_COMPLETED:
                    yield {
                        "type": "tool_completed",
                        "name": event.name or "tool",
                        "result": event.content or "",
                    }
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
                    if isinstance(parsed, dict):
                        parsed.setdefault("mode", mode_tag)
                        parsed.setdefault("engine", engine_label)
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
                        "decision": parsed,
                        "raw_text": final_content,
                        "tools_used": list(dict.fromkeys(tools_used)),
                        "usage": usage_out,
                        "trace": hook.trace,
                    }
                elif etype == STREAM_EVENT_RUN_FAILED:
                    raise RuntimeError(event.error or "Nanobot Agent 运行失败")
    except Exception as exc:
        yield {
            "type": "error",
            "message": f"Nanobot Agent（{engine_label}）调用失败（{exc}），已自动回退到本地决策工具链供参考。",
        }
        async for ev in stream_local_nanobot_demo(prompt):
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
