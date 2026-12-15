# -*- coding: utf-8 -*-
"""
Decision — FastAPI Web Service & SSE Streaming Workbench.
"""

from __future__ import annotations

import argparse
import asyncio
import json
import os
import uuid
from contextlib import asynccontextmanager
from typing import Any

from dotenv import load_dotenv
from fastapi import FastAPI, Request
from fastapi.responses import FileResponse, JSONResponse, StreamingResponse
from fastapi.staticfiles import StaticFiles
from pydantic import BaseModel, Field

import auth
import billing
import db
from antigravity_provider import DEFAULT_AGY_MODEL, list_agy_models, resolve_agy_binary
from decision_agent import (
    BASE_DIR,
    WORKSPACE_DIR,
    has_configured_llm,
    is_agy_provider,
    load_raw_config,
    normalize_locale,
    run_decision_stream,
    save_raw_config,
)

load_dotenv(BASE_DIR / ".env")

STATIC_DIR = BASE_DIR / "static"
MAX_CONCURRENT_STREAMS_PER_USER = 2
_active_streams: dict[str, int] = {}
_active_streams_lock = asyncio.Lock()


@asynccontextmanager
async def lifespan(_app: FastAPI):
    db.init_db()
    auth.get_auth_secret()
    yield


app = FastAPI(title="Decision", version="2.0.0", lifespan=lifespan)
app.mount("/static", StaticFiles(directory=str(STATIC_DIR)), name="static")
app.include_router(auth.router)
app.include_router(billing.router)


@app.exception_handler(db.AppError)
async def app_error_handler(_request: Request, exc: db.AppError):
    body: dict[str, Any] = {"detail": exc.detail, "code": exc.code}
    if exc.extra:
        body.update(exc.extra)
    return JSONResponse(status_code=exc.status_code, content=body)


class DecideRequest(BaseModel):
    prompt: str = Field(..., min_length=2, max_length=2000, description="Decision prompt")
    session_key: str | None = Field(default=None, description="Optional session identifier")
    force_demo: bool = Field(default=False, description="Force local demo engine")
    locale: str | None = Field(default=None, description="UI locale (en|ja|ko|zh-CN|zh-TW)")


class ConfigUpdateRequest(BaseModel):
    provider: str = Field(..., description="Model provider")
    model: str = Field(..., description="Model ID")
    api_key: str = Field(default="", description="API Key")
    api_base: str = Field(default="", description="Custom API Base URL")
    agy_binary: str = Field(default="", description="Custom agy.EXE path")
    agy_effort: str = Field(default="", description="Antigravity CLI reasoning effort")


@app.get("/")
async def index():
    return FileResponse(STATIC_DIR / "index.html")


@app.get("/favicon.ico")
async def favicon():
    ico_path = STATIC_DIR / "favicon.ico"
    if not ico_path.is_file():
        raise db.AppError(status_code=404, detail="Favicon not found", code="NOT_FOUND")
    return FileResponse(ico_path, media_type="image/x-icon")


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
        "brand": "Decision",
        "version": "2.0.0",
        "nanobot_ready": ready,
        "mode": mode,
        "provider": provider,
        "model": model,
        "api_base": p_cfg.get("api_base", ""),
        "has_api_key": bool((p_cfg.get("api_key") or "").strip()),
        "agy_available": bool(agy_bin),
        "agy_binary": agy_bin or "",
        "agy_effort": agy_cfg.get("effort", ""),
        "auth_mode": auth.get_auth_mode(),
        "stripe_mode": billing.get_stripe_mode(),
        "tools": [
            "weighted_decision_matrix",
            "risk_roi_evaluator",
            "save_decision_record",
        ],
    }


@app.post("/api/config")
async def api_update_config(req: ConfigUpdateRequest, request: Request):
    auth.require_current_user(request)
    allow_custom_bin = (os.environ.get("ALLOW_CUSTOM_AGY_BINARY") or "false").strip().lower() in ("true", "1", "yes")
    if req.agy_binary.strip() and not allow_custom_bin:
        raise db.AppError(
            status_code=403,
            detail="Custom agy_binary path overrides are disabled",
            code="CUSTOM_AGY_BINARY_DISABLED",
        )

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
        agy_cfg["binary_path"] = req.agy_binary.strip() if allow_custom_bin else ""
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
async def api_history(request: Request, limit: int = 20):
    user = auth.require_current_user(request)
    return {"items": db.list_user_decisions(user["id"], limit=limit)}


@app.get("/api/history/{decision_id}")
async def api_history_detail(decision_id: str, request: Request):
    user = auth.require_current_user(request)
    item = db.get_user_decision(user["id"], decision_id)
    if not item:
        raise db.AppError(status_code=404, detail="Decision record not found", code="NOT_FOUND")
    return item


@app.delete("/api/history")
async def api_clear_history(request: Request):
    user = auth.require_current_user(request)
    deleted = db.delete_user_decisions(user["id"])
    return {"ok": True, "deleted": deleted}


@app.delete("/api/history/{decision_id}")
async def api_delete_history_item(decision_id: str, request: Request):
    user = auth.require_current_user(request)
    ok = db.delete_user_decision(user["id"], decision_id)
    if not ok:
        raise db.AppError(status_code=404, detail="Decision record not found", code="NOT_FOUND")
    return {"ok": True}


@app.get("/api/usage")
async def api_usage(request: Request):
    user = auth.require_current_user(request)
    summary = db.get_usage_summary(user["id"])
    ledger = db.get_usage_ledger(user["id"])
    return {
        **summary,
        "ledger": ledger,
    }


@app.post("/api/decide/stream")
async def api_decide_stream(req: DecideRequest, request: Request):
    user = auth.require_current_user(request)
    prompt = req.prompt.strip()
    if len(prompt) < 2:
        raise db.AppError(status_code=400, detail="Please enter a decision prompt (at least 2 characters)", code="INVALID_PROMPT")

    user_id = user["id"]
    allowed, usage = billing.check_quota(user_id)
    if not allowed:
        raise db.AppError(
            status_code=402,
            detail="Monthly token quota exceeded",
            code="QUOTA_EXCEEDED",
            extra={"usage": usage},
        )

    locale = normalize_locale(req.locale or user.get("locale") or "en")
    session_key = req.session_key or f"decision:{user_id}:{uuid.uuid4().hex[:8]}"
    _, cfg_provider, cfg_model = has_configured_llm()

    async with _active_streams_lock:
        current_count = _active_streams.get(user_id, 0)
        if current_count >= MAX_CONCURRENT_STREAMS_PER_USER:
            raise db.AppError(
                status_code=429,
                detail="Too many concurrent decision streams",
                code="CONCURRENCY_LIMIT",
            )
        _active_streams[user_id] = current_count + 1

    async def _release_slot() -> None:
        async with _active_streams_lock:
            cnt = _active_streams.get(user_id, 0)
            if cnt <= 1:
                _active_streams.pop(user_id, None)
            else:
                _active_streams[user_id] = cnt - 1

    async def event_generator():
        text_chunks: list[str] = []
        tool_results: dict[str, Any] = {}
        try:
            async for ev in run_decision_stream(
                prompt=prompt,
                session_key=session_key,
                force_demo=req.force_demo,
                locale=locale,
            ):
                etype = ev.get("type")
                if etype == "text_delta" and ev.get("delta"):
                    text_chunks.append(str(ev["delta"]))
                elif etype == "tool_completed" and ev.get("name"):
                    tool_results[str(ev["name"])] = ev.get("result")
                elif etype == "completed":
                    run_mode = str(ev.get("mode") or "local_demo")
                    run_provider = "local_demo" if run_mode == "local_demo" else cfg_provider
                    run_model = "decision-local-demo" if run_mode == "local_demo" else cfg_model
                    norm_usage = billing.normalize_and_compute_usage(
                        ev.get("usage"),
                        prompt=prompt,
                        tool_results=tool_results,
                        response_text="".join(text_chunks) or str(ev.get("raw_text") or ""),
                    )
                    try:
                        committed_dec, updated_quota = db.commit_decision_and_usage(
                            user_id=user_id,
                            prompt=prompt,
                            decision=ev["decision"],
                            provider=run_provider,
                            model=run_model,
                            mode=run_mode,
                            input_tokens=norm_usage["input_tokens"],
                            output_tokens=norm_usage["output_tokens"],
                            total_tokens=norm_usage["total_tokens"],
                        )
                    except db.QuotaExceededError as q_err:
                        err_payload = json.dumps(
                            {
                                "type": "error",
                                "code": "QUOTA_EXCEEDED",
                                "message": "Monthly token quota exceeded",
                                "usage": q_err.usage,
                            },
                            ensure_ascii=False,
                        )
                        yield f"data: {err_payload}\n\n"
                        return

                    ev["decision"] = committed_dec
                    ev["usage"] = norm_usage
                    ev["quota"] = updated_quota

                payload = json.dumps(ev, ensure_ascii=False)
                yield f"data: {payload}\n\n"
        finally:
            await _release_slot()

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

    parser = argparse.ArgumentParser(description="Decision Workbench Server")
    parser.add_argument("-gy", "--antigravity", action="store_true", help="Enable Antigravity CLI (-gy) provider")
    parser.add_argument("--model", default=None, help="Override default model (default gemini-4-neon-high)")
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
