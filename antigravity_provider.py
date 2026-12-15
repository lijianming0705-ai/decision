# -*- coding: utf-8 -*-
"""
Antigravity CLI (-gy / agy) Provider for HKUDS/nanobot SDK.

将本机 Antigravity CLI (`agy.EXE`) 封装为标准的 `nanobot.providers.base.LLMProvider`：
  - 默认模型: gemini-4-neon-high (Gemini 4 Neon High)
  - 通过 `--output-format stream-json` 实时流式接收增量文本与 token 用量
  - 通过结构化 `<nanobot_tool_calls>` 协议桥接 Nanobot 原生 ToolRegistry 工具调用循环
  - 自动发现本机 `agy.EXE` 路径，并支持动态查询 `agy models`
"""

from __future__ import annotations

import asyncio
import json
import os
import re
import shutil
import subprocess
import time
import uuid
from pathlib import Path
from typing import Any, Awaitable, Callable

from nanobot.providers.base import LLMProvider, LLMResponse, LLMUsage, ToolCallRequest

DEFAULT_AGY_MODEL = "gemini-4-neon-high"

FALLBACK_AGY_MODELS: list[dict[str, str]] = [
    {"id": "gemini-4-neon-high", "label": "Gemini 4 Neon (High) [默认]"},
    {"id": "gemini-4-neon-xhigh", "label": "Gemini 4 Neon (XHigh)"},
    {"id": "gemini-4-neon-medium", "label": "Gemini 4 Neon (Medium)"},
    {"id": "gemini-4-neon-low", "label": "Gemini 4 Neon (Low)"},
    {"id": "gemini-4-carbon-high", "label": "Gemini 4 Carbon (High)"},
    {"id": "gemini-4-hydrogen-high", "label": "Gemini 4 Hydrogen (High)"},
    {"id": "claude-opus-5-5-high", "label": "Claude Opus 5.5 (High)"},
    {"id": "claude-sonnet-5-5-high", "label": "Claude Sonnet 5.5 (High)"},
]

DECISION_TOOL_NAMES = {
    "weighted_decision_matrix",
    "risk_roi_evaluator",
    "save_decision_record",
}


def resolve_agy_binary(custom_path: str | None = None) -> str | None:
    """定位本机 Antigravity CLI (agy / -gy) 可执行文件。"""
    candidates = []
    if custom_path:
        candidates.append(custom_path)
    for name in ("agy", "agy.exe", "antigravity", "antigravitycli"):
        found = shutil.which(name)
        if found:
            candidates.append(found)
    local_app = os.environ.get("LOCALAPPDATA", "")
    if local_app:
        candidates.append(str(Path(local_app) / "agy" / "bin" / "agy.EXE"))
    candidates.append(r"C:\Users\admin\AppData\Local\agy\bin\agy.EXE")

    for c in candidates:
        if c and Path(c).is_file():
            return str(Path(c))
    return None


def list_agy_models(custom_path: str | None = None) -> list[dict[str, str]]:
    """调用 `agy models` 获取可用模型列表，失败时返回内置预设。"""
    exe = resolve_agy_binary(custom_path)
    if not exe:
        return FALLBACK_AGY_MODELS
    try:
        r = subprocess.run(
            [exe, "models"],
            capture_output=True,
            text=True,
            encoding="utf-8",
            errors="replace",
            timeout=15,
        )
        if r.returncode != 0:
            return FALLBACK_AGY_MODELS
        models: list[dict[str, str]] = []
        for line in r.stdout.splitlines():
            line = line.strip()
            if not line or "\t" not in line:
                continue
            mid, label = line.split("\t", 1)
            mid, label = mid.strip(), label.strip()
            if mid:
                if mid == DEFAULT_AGY_MODEL:
                    label = f"{label} [默认]"
                models.append({"id": mid, "label": label})
        return models or FALLBACK_AGY_MODELS
    except Exception:
        return FALLBACK_AGY_MODELS


def _normalize_agy_model(model: str | None, default_model: str = DEFAULT_AGY_MODEL) -> str:
    """规范化模型名，支持 neon4 high / antigravity_cli/gemini-4-neon-high 等别名。"""
    if not model:
        return default_model
    m = model.strip()
    for prefix in ("antigravity_cli/", "antigravity/", "agy/", "gy/"):
        if m.lower().startswith(prefix):
            m = m[len(prefix):]
    low = m.lower().replace("_", "-").replace(" ", "-")
    alias_map = {
        "neon4-high": "gemini-4-neon-high",
        "neon-4-high": "gemini-4-neon-high",
        "gemini4-neon-high": "gemini-4-neon-high",
        "neon4-xhigh": "gemini-4-neon-xhigh",
        "neon4-medium": "gemini-4-neon-medium",
        "neon4-low": "gemini-4-neon-low",
    }
    return alias_map.get(low, m or default_model)


def _extract_text_content(content: Any) -> str:
    if content is None:
        return ""
    if isinstance(content, str):
        return content
    if isinstance(content, list):
        parts = []
        for item in content:
            if isinstance(item, dict):
                if item.get("type") == "text":
                    parts.append(str(item.get("text", "")))
                elif "text" in item:
                    parts.append(str(item["text"]))
            else:
                parts.append(str(item))
        return "\n".join(p for p in parts if p)
    return str(content)


def _parse_tool_calls(text: str) -> tuple[str, list[ToolCallRequest]]:
    """
    从 agy 返回文本中提取 `<nanobot_tool_calls>[...]</nanobot_tool_calls>`，
    转换为 Nanobot 原生 ToolCallRequest 列表。
    """
    m = re.search(r"<nanobot_tool_calls>\s*(.*?)\s*</nanobot_tool_calls>", text, re.DOTALL)
    if not m:
        return text, []

    raw_json = m.group(1).strip()
    # 兼容被 ```json 包裹的情况
    fence = re.search(r"```(?:json)?\s*(.*?)\s*```", raw_json, re.DOTALL)
    if fence:
        raw_json = fence.group(1).strip()

    try:
        parsed = json.loads(raw_json)
    except Exception:
        return text, []

    if isinstance(parsed, dict):
        parsed = [parsed]
    if not isinstance(parsed, list):
        return text, []

    calls: list[ToolCallRequest] = []
    for item in parsed:
        if not isinstance(item, dict):
            continue
        name = item.get("name")
        args = item.get("arguments", {})
        if isinstance(name, str) and name.strip():
            calls.append(
                ToolCallRequest(
                    id=f"agy_call_{uuid.uuid4().hex[:8]}",
                    name=name.strip(),
                    arguments=args if isinstance(args, dict) else {},
                )
            )

    cleaned = (text[: m.start()] + text[m.end() :]).strip()
    return cleaned, calls


class AntigravityCLIProvider(LLMProvider):
    """
    基于本机 Antigravity CLI (`agy.EXE` / `-gy`) 的 Nanobot LLMProvider 实现。
    """

    def __init__(
        self,
        model: str = DEFAULT_AGY_MODEL,
        agy_path: str | None = None,
        effort: str | None = None,
        workspace: str | None = None,
        timeout_s: int = 180,
    ) -> None:
        super().__init__(api_key="antigravity-cli-local", api_base="local://agy", provider_name="antigravity_cli")
        self._default_model = _normalize_agy_model(model, DEFAULT_AGY_MODEL)
        self._agy_path = resolve_agy_binary(agy_path)
        self._effort = (effort or "").strip() or None
        self._workspace = workspace
        self._timeout_s = timeout_s

    def get_default_model(self) -> str:
        return self._default_model

    def _build_prompt(
        self,
        messages: list[dict[str, Any]],
        tools: list[dict[str, Any]] | None,
    ) -> str:
        """将 Nanobot 的多轮消息和决策工具定义编译为紧凑、无歧义的 agy 推理提示词。"""
        # 仅保留决策工作台关心的工具定义，避免把无关文件系统工具喂给 agy 造成上下文膨胀
        filtered_tools: list[dict[str, Any]] = []
        for t in tools or []:
            fn = t.get("function") if isinstance(t, dict) else None
            if isinstance(fn, dict) and fn.get("name") in DECISION_TOOL_NAMES:
                filtered_tools.append({
                    "name": fn["name"],
                    "description": fn.get("description", ""),
                    "parameters": fn.get("parameters", {}),
                })

        has_tool_results = any(m.get("role") == "tool" for m in messages)
        lines: list[str] = [
            "【运行模式指令】",
            "你现在作为 Nanobot 智能决策工作台的底层推理模型运行。",
            "严禁调用你自身 CLI 内置的任何文件/终端/浏览器/搜索工具！你只能纯文本推理输出。",
        ]

        if filtered_tools:
            lines.append("")
            lines.append("【Nanobot 宿主提供的决策工具】")
            lines.append(json.dumps(filtered_tools, ensure_ascii=False, indent=2))
            lines.append(
                "\n【工具调用协议】\n"
                "- 如果你需要调用上述 Nanobot 工具，请只输出一个 `<nanobot_tool_calls>[{\"name\": \"工具名\", \"arguments\": {...}}, ...]</nanobot_tool_calls>` JSON 数组（可以一次并行调用多个工具以加快速度），不要伪造工具返回结果。\n"
                "- 如果下方对话中已经包含了 `weighted_decision_matrix`、`risk_roi_evaluator` 和 `save_decision_record` 的工具返回结果，请不要再重复调用工具，直接输出最终完整回复（包含 ```json ... ``` 结构化决策对象）。"
            )
            if not has_tool_results:
                lines.append(
                    "- 提示：当前是第 1 轮，建议一次性并行调用 `weighted_decision_matrix` 和 `risk_roi_evaluator` 完成量化打分与风险评估。"
                )

        lines.append("\n【对话上下文】")
        for msg in messages:
            role = msg.get("role", "user")
            content = _extract_text_content(msg.get("content"))
            if role == "system":
                # 截取核心 SOUL / 系统指令，防止系统提示词过长超过命令行长度限制
                content = content[:3500]
                lines.append(f"[SYSTEM]\n{content}")
            elif role == "user":
                lines.append(f"[USER]\n{content}")
            elif role == "assistant":
                tcs = msg.get("tool_calls") or []
                tc_str = ""
                if tcs:
                    tc_str = "\n[ASSISTANT_TOOL_CALLS] " + json.dumps(tcs, ensure_ascii=False)
                lines.append(f"[ASSISTANT]\n{content}{tc_str}")
            elif role == "tool":
                tname = msg.get("name", "tool")
                lines.append(f"[TOOL_RESULT:{tname}]\n{content[:3000]}")

        prompt = "\n\n".join(lines)
        # Windows CreateProcessW 安全长度保护（远低于 32K 限制）
        if len(prompt) > 24000:
            prompt = prompt[:24000] + "\n...[已截断过长历史]"
        return prompt

    async def _invoke_agy(
        self,
        prompt: str,
        model: str,
        on_content_delta: Callable[[str], Awaitable[None]] | None = None,
    ) -> LLMResponse:
        exe = self._agy_path or resolve_agy_binary()
        if not exe:
            return LLMResponse(
                content="Error: 未在本机找到 Antigravity CLI (agy.EXE)，请确认已安装 agy。",
                finish_reason="error",
                error_kind="config",
            )

        cmd = [
            exe,
            "--model",
            model,
            "--output-format",
            "stream-json",
            "--disable-slash-commands",
        ]
        if self._effort:
            cmd.extend(["--effort", self._effort])
        cmd.append(f"-p={prompt}")

        started = time.perf_counter()
        ttft_ms: int | None = None
        streamed_chunks: list[str] = []
        final_response_text = ""
        usage_obj: LLMUsage | None = None
        err_text = ""

        def _make_usage(u: dict[str, Any]) -> LLMUsage:
            inp = max(0, int(u.get("input_tokens", 0) or 0))
            out = max(0, int(u.get("output_tokens", 0) or 0))
            tot = max(int(u.get("total_tokens", 0) or 0), inp + out)
            cache_read = u.get("cache_read_tokens")
            return LLMUsage(
                input_tokens=inp,
                output_tokens=out,
                total_tokens=tot,
                cache_read_tokens=max(0, int(cache_read)) if cache_read is not None else None,
                reported_tokens=tot,
                estimated_tokens=0,
                request_count=1,
            )

        proc = await asyncio.create_subprocess_exec(
            *cmd,
            stdout=asyncio.subprocess.PIPE,
            stderr=asyncio.subprocess.PIPE,
            cwd=self._workspace or None,
        )

        # 实时读取 NDJSON 行；若文本看起来是工具调用标记则先缓冲不直接推给正文流
        suppress_stream = False

        async def _read_stdout() -> None:
            nonlocal ttft_ms, final_response_text, usage_obj, err_text, suppress_stream
            assert proc.stdout is not None
            while True:
                raw_line = await proc.stdout.readline()
                if not raw_line:
                    break
                line = raw_line.decode("utf-8", errors="replace").strip()
                if not line or not line.startswith("{"):
                    continue
                try:
                    ev = json.loads(line)
                except Exception:
                    continue

                etype = ev.get("event")
                if etype == "step_update":
                    su = ev.get("step_update") or {}
                    if su.get("step_type") == "agent_response":
                        delta = su.get("text_delta") or ""
                        if delta:
                            if ttft_ms is None:
                                ttft_ms = max(0, int((time.perf_counter() - started) * 1000))
                            streamed_chunks.append(delta)
                            joined = "".join(streamed_chunks)
                            if "<nanobot_tool_calls" in joined:
                                suppress_stream = True
                            if on_content_delta and not suppress_stream:
                                await on_content_delta(delta)
                    if su.get("usage"):
                        usage_obj = _make_usage(su["usage"])
                elif etype == "result":
                    res = ev.get("result") or {}
                    if res.get("status") == "ERROR":
                        err_text = res.get("error") or "Antigravity CLI returned error"
                    final_response_text = res.get("response") or "".join(streamed_chunks)
                    if res.get("usage"):
                        usage_obj = _make_usage(res["usage"])

        try:
            await asyncio.wait_for(_read_stdout(), timeout=self._timeout_s)
            _, stderr_bytes = await asyncio.wait_for(proc.communicate(), timeout=15)
        except asyncio.TimeoutError:
            proc.kill()
            return LLMResponse(
                content=f"Error: Antigravity CLI ({model}) 执行超时（>{self._timeout_s}s）",
                finish_reason="error",
                error_kind="timeout",
            )

        elapsed_ms = max(0, int((time.perf_counter() - started) * 1000))
        stderr_str = (stderr_bytes or b"").decode("utf-8", errors="replace").strip()

        if proc.returncode != 0 or err_text:
            msg = err_text or stderr_str or f"agy exited with code {proc.returncode}"
            return LLMResponse(
                content=f"Error: {msg}",
                finish_reason="error",
                generation_ms=elapsed_ms,
                ttft_ms=ttft_ms,
                error_kind="server",
            )

        full_text = (final_response_text or "".join(streamed_chunks)).strip()
        cleaned_text, tool_calls = _parse_tool_calls(full_text)

        return LLMResponse(
            content=cleaned_text if not tool_calls else (cleaned_text or None),
            tool_calls=tool_calls,
            finish_reason="tool_calls" if tool_calls else "stop",
            usage=usage_obj or LLMUsage(input_tokens=0, output_tokens=0, total_tokens=0),
            generation_ms=elapsed_ms,
            ttft_ms=ttft_ms,
        )

    async def chat(
        self,
        messages: list[dict[str, Any]],
        tools: list[dict[str, Any]] | None = None,
        model: str | None = None,
        max_tokens: int = 4096,
        temperature: float = 0.7,
        reasoning_effort: str | None = None,
        tool_choice: str | dict[str, Any] | None = None,
    ) -> LLMResponse:
        target_model = _normalize_agy_model(model, self._default_model)
        prompt = self._build_prompt(messages, tools)
        return await self._invoke_agy(prompt, target_model, on_content_delta=None)

    async def chat_stream(
        self,
        messages: list[dict[str, Any]],
        tools: list[dict[str, Any]] | None = None,
        model: str | None = None,
        max_tokens: int = 4096,
        temperature: float = 0.7,
        reasoning_effort: str | None = None,
        tool_choice: str | dict[str, Any] | None = None,
        on_content_delta: Callable[[str], Awaitable[None]] | None = None,
        on_thinking_delta: Callable[[str], Awaitable[None]] | None = None,
        on_tool_call_delta: Callable[[dict[str, Any]], Awaitable[None]] | None = None,
    ) -> LLMResponse:
        _ = on_thinking_delta, on_tool_call_delta
        target_model = _normalize_agy_model(model, self._default_model)
        prompt = self._build_prompt(messages, tools)
        return await self._invoke_agy(prompt, target_model, on_content_delta=on_content_delta)
