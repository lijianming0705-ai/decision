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


def _strip_thought_blocks(text: str) -> tuple[str, str]:
    """分离 `<nanobot_thought>...</nanobot_thought>` 思考段落与剩余正文。"""
    thoughts: list[str] = []

    def _collect(match: re.Match[str]) -> str:
        body = match.group(1).strip()
        if body:
            thoughts.append(body)
        return ""

    cleaned = re.sub(r"<nanobot_thought>\s*(.*?)\s*</nanobot_thought>", _collect, text, flags=re.DOTALL)
    # 清理未闭合的残余 thought 标签
    cleaned = re.sub(r"</?nanobot_thought>", "", cleaned)
    return cleaned.strip(), "\n".join(thoughts).strip()


def _parse_tool_calls(text: str) -> tuple[str, list[ToolCallRequest], str]:
    """
    从 agy 返回文本中提取 `<nanobot_tool_calls>[...]</nanobot_tool_calls>` 与 `<nanobot_thought>`，
    转换为 Nanobot 原生 ToolCallRequest 列表。
    """
    text_no_thought, thought_text = _strip_thought_blocks(text)
    matches = list(re.finditer(r"<nanobot_tool_calls>\s*(.*?)\s*</nanobot_tool_calls>", text_no_thought, re.DOTALL))
    if not matches:
        return text_no_thought, [], thought_text

    calls: list[ToolCallRequest] = []
    spans_to_remove: list[tuple[int, int]] = []

    for m in matches:
        raw_json = m.group(1).strip()
        fence = re.search(r"```(?:json)?\s*(.*?)\s*```", raw_json, re.DOTALL)
        if fence:
            raw_json = fence.group(1).strip()

        parsed: Any = None
        try:
            parsed = json.loads(raw_json)
        except Exception:
            # 容错：尝试从文本中定位 JSON 数组/对象
            decoder = json.JSONDecoder()
            for idx, ch in enumerate(raw_json):
                if ch in "[{":
                    try:
                        parsed, _ = decoder.raw_decode(raw_json[idx:])
                        break
                    except Exception:
                        continue

        if isinstance(parsed, dict):
            parsed = [parsed]
        if not isinstance(parsed, list):
            continue

        matched_any = False
        for item in parsed:
            if not isinstance(item, dict):
                continue
            name = item.get("name")
            args = item.get("arguments", {})
            if isinstance(name, str) and name.strip():
                matched_any = True
                calls.append(
                    ToolCallRequest(
                        id=f"agy_call_{uuid.uuid4().hex[:8]}",
                        name=name.strip(),
                        arguments=args if isinstance(args, dict) else {},
                    )
                )
        if matched_any:
            spans_to_remove.append((m.start(), m.end()))

    if not spans_to_remove:
        return text_no_thought, [], thought_text

    parts: list[str] = []
    cursor = 0
    for start, end in spans_to_remove:
        parts.append(text_no_thought[cursor:start])
        cursor = end
    parts.append(text_no_thought[cursor:])
    cleaned = "".join(parts).strip()
    return cleaned, calls, thought_text


def _trailing_tag_prefix_len(buf: str, tags: tuple[str, ...]) -> int:
    """
    计算 buf 末尾可能构成任意目标标签前缀的最长长度。
    用于流式缓冲，彻底防止 `<nanobot` 或 `<nanobot_tool_calls` 碎片泄漏到正文流。
    """
    last_lt = buf.rfind("<")
    if last_lt == -1:
        return 0
    tail = buf[last_lt:]
    for tag in tags:
        if tag.startswith(tail):
            return len(tail)
    return 0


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

        # 仅统计当前这一轮用户输入之后已完成的工具调用，避免同一会话多轮追问时误判
        last_user_idx = -1
        for idx, m in enumerate(messages):
            if m.get("role") == "user":
                last_user_idx = idx
        current_turn_msgs = messages[last_user_idx + 1 :] if last_user_idx >= 0 else messages
        tool_names_done = {
            str(m.get("name") or "")
            for m in current_turn_msgs
            if m.get("role") == "tool"
        }
        has_core_tools = (
            "weighted_decision_matrix" in tool_names_done
            and "risk_roi_evaluator" in tool_names_done
        )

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
                "\n【输出与工具调用协议】\n"
                "- 每轮回复开头，先用 `<nanobot_thought>...</nanobot_thought>` 输出 2–3 句简洁清晰的分析思路（说明你识别的核心矛盾、备选方案、评分维度或对工具量化结果的解读），方便用户实时看到你的思考过程。\n"
                "- 需要调用上述 Nanobot 工具时，紧跟在 `</nanobot_thought>` 后输出一个 `<nanobot_tool_calls>[{\"name\": \"工具名\", \"arguments\": {...}}, ...]</nanobot_tool_calls>` JSON 数组（支持并行调用多个工具），不要伪造工具返回结果。"
            )
            if not has_core_tools:
                lines.append(
                    "- 当前阶段（第 1 轮）：请先在 `<nanobot_thought>` 中简述核心约束与 3 个互斥方案，然后一次性并行调用 `weighted_decision_matrix` 和 `risk_roi_evaluator` 完成量化打分与风险评估。"
                )
            else:
                lines.append(
                    "- 当前阶段（最终综合阶段）：`weighted_decision_matrix` 与 `risk_roi_evaluator` 的量化结果已在下方上下文中给出。"
                    "请不要再调用工具，先用 `<nanobot_thought>` 简短总结关键得分差距与风险姿态，然后直接输出最终完整 ```json ... ``` 结构化决策对象（必须包含字段：title, category, summary, recommended_option, confidence, verdict, options, risks, action_plan；其中 options 每项含 name, score, pros, cons, fit_scenario；risks 每项含 risk, severity, mitigation；action_plan 每项含 step, timeframe, deliverable）。"
                )

        lines.append("\n【对话上下文】")
        context_blocks: list[str] = []
        for msg in messages:
            role = msg.get("role", "user")
            content = _extract_text_content(msg.get("content"))
            if role == "system":
                content = content[:3000]
                context_blocks.append(f"[SYSTEM]\n{content}")
            elif role == "user":
                context_blocks.append(f"[USER]\n{content}")
            elif role == "assistant":
                tcs = msg.get("tool_calls") or []
                tc_str = ""
                if tcs:
                    tc_str = "\n[ASSISTANT_TOOL_CALLS] " + json.dumps(tcs, ensure_ascii=False)
                context_blocks.append(f"[ASSISTANT]\n{content}{tc_str}")
            elif role == "tool":
                tname = msg.get("name", "tool")
                context_blocks.append(f"[TOOL_RESULT:{tname}]\n{content[:3500]}")

        header = "\n\n".join(lines)
        body = "\n\n".join(context_blocks)
        prompt = f"{header}\n\n{body}"

        # Windows CreateProcessW 安全长度保护（远低于 32K 限制），优先保留最新上下文与工具结果
        max_len = 24000
        if len(prompt) > max_len:
            budget = max(4000, max_len - len(header) - 64)
            trimmed_body = "...[已压缩早期历史]\n\n" + body[-budget:]
            prompt = f"{header}\n\n{trimmed_body}"
        return prompt

    async def _invoke_agy(
        self,
        prompt: str,
        model: str,
        on_content_delta: Callable[[str], Awaitable[None]] | None = None,
        on_thinking_delta: Callable[[str], Awaitable[None]] | None = None,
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
            """
            将 agy CLI 的 token 统计转换为符合 Nanobot LLMUsage 约束的规范对象。
            agy 有时将 input_tokens（未命中缓存）与 cache_read_tokens 分开上报，
            而 Nanobot LLMUsage 要求 input_tokens >= cache_read_tokens + cache_write_tokens。
            """
            try:
                raw_inp = max(0, int(u.get("input_tokens", 0) or 0))
                out = max(0, int(u.get("output_tokens", 0) or 0))
                cr_raw = u.get("cache_read_tokens")
                cw_raw = u.get("cache_write_tokens")
                cache_read = max(0, int(cr_raw)) if cr_raw is not None else None
                cache_write = max(0, int(cw_raw)) if cw_raw is not None else None
                cache_total = (cache_read or 0) + (cache_write or 0)
                logical_inp = raw_inp if raw_inp >= cache_total else (raw_inp + cache_total)
                raw_tot = max(0, int(u.get("total_tokens", 0) or 0))
                tot = max(raw_tot, logical_inp + out)
                return LLMUsage.reported(
                    input_tokens=logical_inp,
                    output_tokens=out,
                    total_tokens=tot,
                    cache_read_tokens=cache_read,
                    cache_write_tokens=cache_write,
                )
            except Exception:
                return LLMUsage.empty_request()

        proc = await asyncio.create_subprocess_exec(
            *cmd,
            stdout=asyncio.subprocess.PIPE,
            stderr=asyncio.subprocess.PIPE,
            cwd=self._workspace or None,
            limit=4 * 1024 * 1024,
        )

        # 流式标签状态机：实时路由 <nanobot_thought> 到 on_thinking_delta，并彻底拦截 <nanobot_tool_calls> 碎片
        stream_state = "normal"  # normal | thought | suppressed
        pending_buf = ""
        OPEN_THOUGHT = "<nanobot_thought>"
        CLOSE_THOUGHT = "</nanobot_thought>"
        OPEN_TOOLS = "<nanobot_tool_calls>"

        async def _emit_content(text: str) -> None:
            if text and on_content_delta:
                await on_content_delta(text)

        async def _emit_thinking(text: str) -> None:
            if text and on_thinking_delta:
                await on_thinking_delta(text)

        async def _process_stream_delta(delta: str) -> None:
            nonlocal stream_state, pending_buf
            if stream_state == "suppressed":
                return
            pending_buf += delta

            while pending_buf:
                if stream_state == "normal":
                    idx_thought = pending_buf.find(OPEN_THOUGHT)
                    idx_tools = pending_buf.find(OPEN_TOOLS)

                    # 两个标签都出现时，优先处理更靠前的
                    if idx_thought != -1 and (idx_tools == -1 or idx_thought < idx_tools):
                        before = pending_buf[:idx_thought]
                        if before.strip():
                            await _emit_content(before)
                        pending_buf = pending_buf[idx_thought + len(OPEN_THOUGHT) :]
                        stream_state = "thought"
                        continue

                    if idx_tools != -1:
                        before = pending_buf[:idx_tools]
                        if before.strip():
                            await _emit_content(before)
                        pending_buf = ""
                        stream_state = "suppressed"
                        return

                    # 保留末尾可能构成标签前缀的片段，避免 `<nanobot` 泄漏
                    hold = _trailing_tag_prefix_len(pending_buf, (OPEN_THOUGHT, OPEN_TOOLS))
                    safe_len = len(pending_buf) - hold
                    if safe_len > 0:
                        safe_chunk = pending_buf[:safe_len]
                        pending_buf = pending_buf[safe_len:]
                        await _emit_content(safe_chunk)
                    return

                if stream_state == "thought":
                    idx_close = pending_buf.find(CLOSE_THOUGHT)
                    if idx_close != -1:
                        thought_part = pending_buf[:idx_close]
                        await _emit_thinking(thought_part)
                        pending_buf = pending_buf[idx_close + len(CLOSE_THOUGHT) :]
                        stream_state = "normal"
                        continue

                    hold = _trailing_tag_prefix_len(pending_buf, (CLOSE_THOUGHT,))
                    safe_len = len(pending_buf) - hold
                    if safe_len > 0:
                        safe_chunk = pending_buf[:safe_len]
                        pending_buf = pending_buf[safe_len:]
                        await _emit_thinking(safe_chunk)
                    return

        async def _flush_pending() -> None:
            nonlocal pending_buf
            if not pending_buf or stream_state == "suppressed":
                pending_buf = ""
                return
            if stream_state == "thought":
                await _emit_thinking(pending_buf)
            elif stream_state == "normal":
                if not pending_buf.lstrip().startswith("<nanobot"):
                    await _emit_content(pending_buf)
            pending_buf = ""

        async def _read_stdout() -> None:
            nonlocal ttft_ms, final_response_text, usage_obj, err_text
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
                    step_type = su.get("step_type")
                    if step_type == "agent_response":
                        delta = su.get("text_delta") or ""
                        if delta:
                            if ttft_ms is None:
                                ttft_ms = max(0, int((time.perf_counter() - started) * 1000))
                            streamed_chunks.append(delta)
                            await _process_stream_delta(delta)
                    elif step_type in ("thinking", "agent_thought", "reasoning"):
                        t_delta = su.get("text_delta") or ""
                        if t_delta:
                            await _emit_thinking(t_delta)
                    if su.get("usage"):
                        usage_obj = _make_usage(su["usage"])
                elif etype == "result":
                    res = ev.get("result") or {}
                    if res.get("status") == "ERROR":
                        err_text = res.get("error") or "Antigravity CLI returned error"
                    final_response_text = res.get("response") or "".join(streamed_chunks)
                    if res.get("usage"):
                        usage_obj = _make_usage(res["usage"])

            await _flush_pending()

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
        cleaned_text, tool_calls, thought_text = _parse_tool_calls(full_text)

        return LLMResponse(
            content=cleaned_text if not tool_calls else (cleaned_text or None),
            tool_calls=tool_calls,
            finish_reason="tool_calls" if tool_calls else "stop",
            usage=usage_obj or LLMUsage.empty_request(),
            reasoning_content=thought_text or None,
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
        return await self._invoke_agy(prompt, target_model, on_content_delta=None, on_thinking_delta=None)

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
        _ = on_tool_call_delta
        target_model = _normalize_agy_model(model, self._default_model)
        prompt = self._build_prompt(messages, tools)
        return await self._invoke_agy(
            prompt,
            target_model,
            on_content_delta=on_content_delta,
            on_thinking_delta=on_thinking_delta,
        )
