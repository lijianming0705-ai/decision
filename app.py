# -*- coding: utf-8 -*-
"""
Nanobot 智能决策工作台 — FastAPI Web 服务
支持底层 Antigravity CLI (-gy / agy) 引擎（默认模型 gemini-4-neon-high）及主流云端模型 API。
启动方式: .venv\\Scripts\\python.exe app.py  (可附加 -gy / --model gemini-4-neon-high)
"""

from __future__ import annotations

import argparse
import json
import uuid

from fastapi import FastAPI, HTTPException
from fastapi.responses import FileResponse, StreamingResponse
from fastapi.staticfiles import StaticFiles
from pydantic import BaseModel, Field

from antigravity_provider import DEFAULT_AGY_MODEL, list_agy_models, resolve_agy_binary
from decision_agent import (
    BASE_DIR,
    DECISIONS_FILE,
    WORKSPACE_DIR,
    has_configured_llm,
    is_agy_provider,
    list_decision_history,
    load_raw_config,
    run_decision_stream,
    save_raw_config,
)

STATIC_DIR = BASE_DIR / "static"

app = FastAPI(title="Nanobot 智能决策工作台", version="1.1.0")
app.mount("/static", StaticFiles(directory=str(STATIC_DIR)), name="static")


class DecideRequest(BaseModel):
    prompt: str = Field(..., min_length=2, max_length=2000, description="输入一句话描述你的问题或纠结")
    session_key: str | None = Field(default=None, description="可选会话 ID")
    force_demo: bool = Field(default=False, description="强制使用本地工具链演示模式")


class ConfigUpdateRequest(BaseModel):
    provider: str = Field(..., description="模型引擎，如 antigravity_cli / deepseek / openai / openrouter / dashscope / ollama")
    model: str = Field(..., description="模型 ID，如 gemini-4-neon-high")
    api_key: str = Field(default="", description="API Key（云端模型使用，Antigravity CLI 无需填写）")
    api_base: str = Field(default="", description="自定义 API Base URL（可选）")
    agy_binary: str = Field(default="", description="自定义 agy.EXE 路径（留空自动发现）")
    agy_effort: str = Field(default="", description="Antigravity CLI reasoning effort（可选）")


@app.get("/")
async def index():
    return FileResponse(STATIC_DIR / "index.html")


@app.get("/api/agy/models")
async def api_agy_models():
    raw = load_raw_config()
    agy_cfg = raw.get("antigravity_cli") or {}
    exe = resolve_agy_binary(agy_cfg.get("binary_path"))
    return {
        "available": bool(exe),
        "binary_path": exe or "",
        "default_model": DEFAULT_AGY_MODEL,
        "models": list_agy_models(agy_cfg.get("binary_path")),
    }


@app.get("/api/status")
async def api_status():
    raw = load_raw_config()
    ready, provider, model = has_configured_llm(raw)
    agy_cfg = raw.get("antigravity_cli") or {}
    agy_bin = resolve_agy_binary(agy_cfg.get("binary_path"))
    p_cfg = (raw.get("providers") or {}).get(provider) or {}

    if ready and is_agy_provider(provider):
        mode = "antigravity_cli"
    elif ready:
        mode = "nanobot_llm"
    else:
        mode = "local_demo"

    return {
        "nanobot_ready": ready,
        "mode": mode,
        "provider": provider,
        "model": model,
        "api_base": p_cfg.get("api_base", ""),
        "has_api_key": bool((p_cfg.get("api_key") or "").strip()),
        "agy_available": bool(agy_bin),
        "agy_binary": agy_bin or "",
        "agy_effort": agy_cfg.get("effort", ""),
        "workspace": str(WORKSPACE_DIR),
        "tools": [
            "weighted_decision_matrix",
            "risk_roi_evaluator",
            "save_decision_record",
        ],
    }


@app.post("/api/config")
async def api_update_config(req: ConfigUpdateRequest):
    raw = load_raw_config()
    provider_clean = "antigravity_cli" if is_agy_provider(req.provider) else req.provider.strip()
    model_clean = req.model.strip() or (DEFAULT_AGY_MODEL if provider_clean == "antigravity_cli" else "deepseek/deepseek-chat")

    raw.setdefault("agents", {}).setdefault("defaults", {})
    raw["agents"]["defaults"]["provider"] = provider_clean
    raw["agents"]["defaults"]["model"] = model_clean
    raw["agents"]["defaults"]["workspace"] = str(WORKSPACE_DIR)

    if provider_clean == "antigravity_cli":
        agy_cfg = raw.setdefault("antigravity_cli", {})
        agy_cfg["model"] = model_clean
        agy_cfg["binary_path"] = req.agy_binary.strip()
        agy_cfg["effort"] = req.agy_effort.strip()
    else:
        providers = raw.setdefault("providers", {})
        p_cfg = providers.setdefault(provider_clean, {})
        if req.api_key.strip():
            p_cfg["api_key"] = req.api_key.strip()
        if req.api_base.strip():
            p_cfg["api_base"] = req.api_base.strip()

    save_raw_config(raw)
    ready, provider, model = has_configured_llm(raw)
    return {
        "ok": True,
        "nanobot_ready": ready,
        "mode": "antigravity_cli" if (ready and is_agy_provider(provider)) else ("nanobot_llm" if ready else "local_demo"),
        "provider": provider,
        "model": model,
    }


@app.get("/api/history")
async def api_history(limit: int = 20):
    return {"items": list_decision_history(limit=limit)}


@app.delete("/api/history")
async def api_clear_history():
    if DECISIONS_FILE.exists():
        DECISIONS_FILE.unlink()
    return {"ok": True}


@app.post("/api/decide/stream")
async def api_decide_stream(req: DecideRequest):
    prompt = req.prompt.strip()
    if not prompt:
        raise HTTPException(status_code=400, detail="请输入需要决策的一句话")

    session_key = req.session_key or f"workbench:{uuid.uuid4().hex[:8]}"

    async def event_generator():
        async for ev in run_decision_stream(
            prompt=prompt,
            session_key=session_key,
            force_demo=req.force_demo,
        ):
            payload = json.dumps(ev, ensure_ascii=False)
            yield f"data: {payload}\n\n"

    return StreamingResponse(
        event_generator(),
        media_type="text/event-stream",
        headers={
            "Cache-Control": "no-cache",
            "Connection": "keep-alive",
            "X-Accel-Buffering": "no",
        },
    )


if __name__ == "__main__":
    import uvicorn

    parser = argparse.ArgumentParser(description="Nanobot 智能决策工作台")
    parser.add_argument("-gy", "--antigravity", action="store_true", help="强制启用 Antigravity CLI (-gy) 作为底层引擎")
    parser.add_argument("--model", default=None, help="覆盖默认模型（默认 gemini-4-neon-high）")
    parser.add_argument("--host", default="127.0.0.1")
    parser.add_argument("--port", type=int, default=8765)
    args = parser.parse_args()

    if args.antigravity or args.model:
        raw = load_raw_config()
        raw.setdefault("agents", {}).setdefault("defaults", {})
        if args.antigravity:
            raw["agents"]["defaults"]["provider"] = "antigravity_cli"
        if args.model:
            raw["agents"]["defaults"]["model"] = args.model
            if is_agy_provider(raw["agents"]["defaults"].get("provider")):
                raw.setdefault("antigravity_cli", {})["model"] = args.model
        save_raw_config(raw)

    uvicorn.run(app, host=args.host, port=args.port)
