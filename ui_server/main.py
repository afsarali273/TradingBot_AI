from __future__ import annotations

import asyncio
import json
import logging
import secrets
import sqlite3
import threading
from concurrent.futures import ThreadPoolExecutor, as_completed
from datetime import datetime, timezone
import os
from pathlib import Path
import time
from typing import Any, Optional
from urllib.parse import urlencode
import uuid

import requests
from fastapi import FastAPI, Request
from fastapi.responses import HTMLResponse, JSONResponse, RedirectResponse, StreamingResponse
from fastapi.staticfiles import StaticFiles
from fastapi.templating import Jinja2Templates
from pydantic import BaseModel
from starlette.middleware.sessions import SessionMiddleware

import ccxt

from mcp_server.tools import TOOL_DEFINITIONS, execute_tool
from ai_engine.market_analyzer import MarketAnalyzer
import ai_engine.signal_engine as _SE  # canonical signal + indicator library
from ai_engine.config import (
    AI_STRATEGY_FILE,
    DECISIONS_LOG_FILE,
    FREQTRADE_CONFIG_FILE,
    GITHUB_OAUTH_TOKEN_FILE,
    LOG_DIR,
    RUNTIME,
    SIGNALS_FILE,
    read_json,
    write_json,
)
from ai_engine.github_oauth_service import GitHubOAuthService
from ai_engine.autonomous_agent import AutonomousAgent
from ai_engine.performance_tracker import PerformanceTracker

BASE_DIR = Path(__file__).resolve().parent.parent
TEMPLATES_DIR = BASE_DIR / "ui_server" / "templates"
STATIC_DIR = BASE_DIR / "ui_server" / "static"
DB_FILE = BASE_DIR / "user_data" / "tradesv3.sqlite"

LOGGER = logging.getLogger(__name__)

# ─── File logging setup ─────────────────────────────────────────────────────
# Wire every ai_engine.* and ui_server.* logger to logs/ai_engine.log so
# scan / signal / agent activity is visible in the Live Activity Log viewer.
_LOG_FILE_PATH = Path(__file__).resolve().parent.parent / "logs" / "ai_engine.log"
_LOG_FILE_PATH.parent.mkdir(parents=True, exist_ok=True)
_file_handler = logging.FileHandler(_LOG_FILE_PATH, encoding="utf-8")
_file_handler.setLevel(logging.INFO)
_file_handler.setFormatter(
    logging.Formatter("%(asctime)s [%(levelname)s] %(name)s: %(message)s",
                      datefmt="%Y-%m-%d %H:%M:%S")
)
for _log_name in ("ai_engine", "ui_server"):
    _l = logging.getLogger(_log_name)
    _l.setLevel(logging.INFO)
    if not any(isinstance(h, logging.FileHandler) and h.baseFilename == str(_LOG_FILE_PATH)
               for h in _l.handlers):
        _l.addHandler(_file_handler)
# ui_server.main (LOGGER) inherits from ui_server — no extra handler needed

# ─── Agent-activity logger (mirrors to logs/agent_activity.log) ─────────────
# All agent scheduler + endpoint logs also land in agent_activity.log so the
# "Autonomous Agent" log viewer shows a unified picture including errors.
import traceback as _traceback
_AGENT_ACTIVITY_LOG = Path(__file__).resolve().parent.parent / "logs" / "agent_activity.log"
_AGENT_ACTIVITY_LOG.parent.mkdir(parents=True, exist_ok=True)
_agent_activity_fh = logging.FileHandler(_AGENT_ACTIVITY_LOG, encoding="utf-8")
_agent_activity_fh.setLevel(logging.DEBUG)
_agent_activity_fh.setFormatter(
    logging.Formatter("%(asctime)s [%(levelname)s] %(name)s: %(message)s",
                      datefmt="%Y-%m-%d %H:%M:%S")
)
_AGENT_LOGGER = logging.getLogger("agent.scheduler")
_AGENT_LOGGER.setLevel(logging.DEBUG)
_AGENT_LOGGER.propagate = False  # only goes to agent_activity.log, not ai_engine.log
if not any(isinstance(h, logging.FileHandler) and h.baseFilename == str(_AGENT_ACTIVITY_LOG)
           for h in _AGENT_LOGGER.handlers):
    _AGENT_LOGGER.addHandler(_agent_activity_fh)
# ────────────────────────────────────────────────────────────────────────────

app = FastAPI(title="Trading Assistant Dashboard")
session_secret = os.getenv("UI_SESSION_SECRET", "change-this-in-production")
app.add_middleware(SessionMiddleware, secret_key=session_secret, max_age=60 * 60 * 8)
app.mount("/static", StaticFiles(directory=str(STATIC_DIR)), name="static")
templates = Jinja2Templates(directory=str(TEMPLATES_DIR))
oauth_service = GitHubOAuthService()


@app.get("/", response_class=HTMLResponse)
def index(request: Request) -> HTMLResponse:
    logged_in = bool(request.session.get("github_token"))
    return templates.TemplateResponse(
        "index.html",
        {
            "request": request,
            "logged_in": logged_in,
            "client_id_set": bool(RUNTIME.github_client_id),
            "now": datetime.now(timezone.utc).isoformat(),
        },
        headers={"Cache-Control": "no-store, no-cache, must-revalidate", "Pragma": "no-cache"},
    )


@app.get("/auth/github/login")
def github_login(request: Request):
    if not RUNTIME.github_client_id:
        return JSONResponse({"error": "Missing GITHUB_CLIENT_ID in environment"}, status_code=400)

    state = secrets.token_urlsafe(24)
    request.session["oauth_state"] = state

    query = urlencode(
        {
            "client_id": RUNTIME.github_client_id,
            "redirect_uri": RUNTIME.github_oauth_redirect_uri,
            "scope": "read:user user:email",
            "state": state,
        }
    )
    return RedirectResponse(url=f"https://github.com/login/oauth/authorize?{query}")


@app.get("/auth/github/callback")
def github_callback(request: Request, code: str = "", state: str = ""):
    expected = request.session.get("oauth_state")
    if not code or not state or state != expected:
        return JSONResponse({"error": "Invalid OAuth state or code."}, status_code=400)

    if not RUNTIME.github_client_id or not RUNTIME.github_client_secret:
        return JSONResponse(
            {"error": "Set GITHUB_CLIENT_ID and GITHUB_CLIENT_SECRET before OAuth callback."},
            status_code=400,
        )

    resp = requests.post(
        "https://github.com/login/oauth/access_token",
        data={
            "client_id": RUNTIME.github_client_id,
            "client_secret": RUNTIME.github_client_secret,
            "code": code,
            "redirect_uri": RUNTIME.github_oauth_redirect_uri,
            "state": state,
        },
        headers={"Accept": "application/json"},
        timeout=20,
    )
    data = resp.json()
    token = data.get("access_token", "")
    if not token:
        return JSONResponse({"error": "OAuth token exchange failed", "details": data}, status_code=400)

    request.session["github_token"] = token

    user_resp = requests.get(
        "https://api.github.com/user",
        headers={"Authorization": f"Bearer {token}", "Accept": "application/json"},
        timeout=20,
    )
    user = user_resp.json() if user_resp.status_code < 300 else {}

    write_json(
        GITHUB_OAUTH_TOKEN_FILE,
        {
            "access_token": token,
            "token_type": data.get("token_type", "bearer"),
            "scope": data.get("scope", ""),
            "user": {
                "login": user.get("login", ""),
                "id": user.get("id", ""),
            },
            "updated_at": datetime.now(timezone.utc).isoformat(),
        },
    )

    # Attempt Copilot API token exchange so the AI engine can use the Copilot endpoint.
    copilot_tok = oauth_service._exchange_copilot_token(token)
    if copilot_tok:
        existing = oauth_service._load_token_data()
        existing["copilot_token"] = copilot_tok
        oauth_service._save_token_data(existing)

    return RedirectResponse(url="/")


@app.get("/auth/github/logout")
def github_logout(request: Request):
    request.session.pop("github_token", None)
    oauth_service.clear_auth()
    return RedirectResponse(url="/")


@app.post("/api/copilot/auth")
async def copilot_auth(request: Request):
    """
    Action-based auth endpoint matching the TypeScript contract:
    - check-auth
    - authenticate
    - poll-token
    - clear-auth
    """
    try:
        payload = await request.json()
        action = payload.get("action", "")

        if action in {"check-auth", "checkAuth"}:
            state = oauth_service.auth_state()
            return {"success": True, **state}

        if action in {"authenticate", "start-auth"}:
            auth_info = oauth_service.start_device_authentication()
            return {"success": True, **auth_info}

        if action in {"poll-token", "pollToken"}:
            device_code = payload.get("deviceCode") or payload.get("device_code", "")
            interval = int(payload.get("interval", 5))
            expires_in = int(payload.get("expiresIn", payload.get("expires_in", 900)))
            wait_until_done = bool(payload.get("wait", False))

            if not device_code:
                return JSONResponse({"error": "deviceCode is required"}, status_code=400)

            if wait_until_done:
                success = oauth_service.complete_authentication(
                    device_code, interval=interval, expires_in=expires_in
                )
                result = {"success": success}
            else:
                result = oauth_service.poll_once(device_code)
                success = bool(result.get("success"))

            if success:
                request.session["github_token"] = oauth_service.get_access_token()
            return {**result, "authState": oauth_service.auth_state()}

        if action in {"clear-auth", "clearAuth"}:
            request.session.pop("github_token", None)
            oauth_service.clear_auth()
            return {"success": True, "authState": oauth_service.auth_state()}

        return JSONResponse({"error": f"Unsupported action: {action}"}, status_code=400)
    except Exception as exc:
        return JSONResponse({"error": str(exc)}, status_code=500)


_MARKET_REGIME_CACHE: dict[str, Any] = {"data": None, "ts": 0.0}


def _get_market_regime_snapshot(force_refresh: bool = False) -> dict[str, Any]:
    ttl_secs = 180.0
    now = time.time()
    cached = _MARKET_REGIME_CACHE.get("data")
    if cached and not force_refresh and (now - float(_MARKET_REGIME_CACHE.get("ts", 0.0))) < ttl_secs:
        return cached

    try:
        summary = MarketAnalyzer().market_regime_summary(
            pairs=["BTC/USD", "ETH/USD", "SOL/USD", "XRP/USD"],
            timeframe="1h",
        )
    except Exception as exc:
        summary = {
            "timeframe": "1h",
            "dominant_regime": "UNKNOWN",
            "breadth": 0.0,
            "risk_score": 0.0,
            "leaders": [],
            "error": str(exc),
        }

    _MARKET_REGIME_CACHE["data"] = summary
    _MARKET_REGIME_CACHE["ts"] = now
    return summary


@app.get("/api/status")
def api_status() -> dict[str, Any]:
    current_strategy = get_current_strategy().get("strategy", {})
    market_regime = _get_market_regime_snapshot()
    ai_strategy = read_json(AI_STRATEGY_FILE, default={})
    signals = read_json(SIGNALS_FILE, default={})
    cfg = read_json(FREQTRADE_CONFIG_FILE, default={})

    paper_stats      = _paper_daily_stats()
    daily_pnl_ratio  = _daily_pnl_ratio()
    max_daily_loss   = float(ai_strategy.get("max_daily_loss", 0.01))   if isinstance(ai_strategy, dict) else 0.01
    max_daily_profit = float(ai_strategy.get("max_daily_profit", 0.05)) if isinstance(ai_strategy, dict) else 0.05
    limits_hit = daily_pnl_ratio <= -abs(max_daily_loss) or daily_pnl_ratio >= abs(max_daily_profit)

    return {
        "mode": "paper" if bool(cfg.get("dry_run", True)) else "live",
        "pairs": ai_strategy.get("pairs", []) if isinstance(ai_strategy, dict) else [],
        "strategy_updated_at": ai_strategy.get("updated_at", "") if isinstance(ai_strategy, dict) else "",
        "signals_generated_at": signals.get("generated_at", "") if isinstance(signals, dict) else "",
        "signals": signals.get("signals", []) if isinstance(signals, dict) else [],
        "daily_pnl_ratio": round(daily_pnl_ratio, 6),
        "max_daily_loss": max_daily_loss,
        "max_daily_profit": max_daily_profit,
        "risk_limits_hit": limits_hit,
        "copilot_oauth_connected": oauth_service.is_authenticated(),
        "recent_ai_decisions": _tail_decisions(15),
        "paper_pnl": paper_stats,
        "current_strategy": current_strategy,
        "market_regime": market_regime,
    }


@app.get("/api/events")
async def api_events():
    """Server-Sent Events stream — pushes status + paper stats every 3 s."""
    async def _generate():
        while True:
            try:
                payload = api_status()
                yield f"data: {json.dumps(payload)}\n\n"
            except Exception as exc:
                yield f"data: {json.dumps({'error': str(exc)})}\n\n"
            await asyncio.sleep(3)

    return StreamingResponse(
        _generate(),
        media_type="text/event-stream",
        headers={
            "Cache-Control": "no-cache",
            "X-Accel-Buffering": "no",
            "Connection": "keep-alive",
        },
    )


@app.get("/api/copilot/ping")
def copilot_ping() -> dict[str, Any]:
    token = _copilot_token()
    if not token:
        return {"ok": False, "error": "No GitHub OAuth token or GITHUB_TOKEN configured."}

    payload = {
        "model": "gpt-4o",
        "messages": [
            {"role": "system", "content": "Reply with a short JSON object only."},
            {"role": "user", "content": "{\"ping\": true}"},
        ],
        "temperature": 0,
        "max_tokens": 20,
    }
    # Try Copilot endpoint first for plain model ids, then fall back to models endpoint with prefixed id.
    endpoints = [
        ("https://api.githubcopilot.com/chat/completions", False, "gpt-4o"),
        ("https://models.github.ai/inference/chat/completions", True, RUNTIME.github_models_model),
    ]

    last = None
    for url, prefixed, model_name in endpoints:
        payload["model"] = model_name
        headers = _chat_headers("copilot" if not prefixed else "models", token, accept="application/json")
        resp = requests.post(url, headers=headers, json=payload, timeout=20)
        last = resp
        if resp.status_code < 300:
            return {"ok": True, "status": resp.status_code}

    return {"ok": False, "status": last.status_code if last else 500, "error": last.text[:250] if last else "ping failed"}



@app.post("/api/copilot/chat")
async def copilot_chat(request: Request):
    payload = await request.json()
    requested_model = str(payload.get("model") or "").strip()
    provider = _provider_for_model(requested_model)
    token = _token_for_provider(provider)
    auth = (provider, token) if token else None
    if not auth:
        return JSONResponse({"error": "Authentication required for chat."}, status_code=401)
    provider, token = auth

    messages = _normalize_chat_messages(payload)
    if not messages:
        return JSONResponse({"error": "No message provided."}, status_code=400)

    default_model = "gpt-4" if provider == "copilot" else RUNTIME.github_models_model
    selected_model = _normalize_model_name(provider, str(payload.get("model") or default_model))
    req_payload = {
        "model": selected_model,
        "messages": messages,
        "temperature": float(payload.get("temperature", 0.2)),
        "max_tokens": int(payload.get("max_tokens", 1200)),
        "stream": False,
    }
    resp = _chat_post(provider, token, req_payload, stream=False, timeout=60)
    if resp.status_code >= 300:
        return JSONResponse(
            {
                "error": resp.text[:300],
                "status": resp.status_code,
                "provider": provider,
                "model": selected_model,
            },
            status_code=resp.status_code,
        )

    data = resp.json()
    text = (
        data.get("choices", [{}])[0]
        .get("message", {})
        .get("content", "")
    )
    return {"response": text, "model": data.get("model", req_payload["model"])}


@app.post("/api/copilot/chat/stream")
async def copilot_chat_stream(request: Request):
    payload = await request.json()
    requested_model = str(payload.get("model") or "").strip()
    provider = _provider_for_model(requested_model)
    token = _token_for_provider(provider)
    auth = (provider, token) if token else None
    if not auth:
        return JSONResponse({"error": "Authentication required for chat."}, status_code=401)
    provider, token = auth

    messages = _normalize_chat_messages(payload)
    if not messages:
        return JSONResponse({"error": "No message provided."}, status_code=400)

    # inject plain-chat system prompt so model knows to redirect live queries to Agent Mode
    if not messages or messages[0].get("role") != "system":
        messages.insert(0, {"role": "system", "content": _PLAIN_CHAT_SYSTEM})
    elif _PLAIN_CHAT_SYSTEM[:40] not in messages[0].get("content", ""):
        messages[0] = {"role": "system", "content": _PLAIN_CHAT_SYSTEM + "\n\n" + messages[0]["content"]}

    default_model = "gpt-4" if provider == "copilot" else RUNTIME.github_models_model
    selected_model = _normalize_model_name(provider, str(payload.get("model") or default_model))
    req_payload = {
        "model": selected_model,
        "messages": messages,
        "temperature": float(payload.get("temperature", 0.2)),
        "max_tokens": int(payload.get("max_tokens", 1200)),
        "stream": True,
    }

    def event_stream():
        try:
            # Copilot endpoint can reject SSE for some tokens/clients.
            # Fallback: use non-stream response and emit incremental chunks as SSE deltas.
            if provider == "copilot":
                resp = _chat_post(provider, token, {**req_payload, "stream": False}, stream=False, timeout=120)
                if resp.status_code >= 300:
                    err = {
                        "error": resp.text[:300],
                        "status": resp.status_code,
                        "provider": provider,
                        "model": selected_model,
                    }
                    yield f"event: error\ndata: {json.dumps(err)}\n\n"
                    return

                data = resp.json()
                text = (
                    data.get("choices", [{}])[0]
                    .get("message", {})
                    .get("content", "")
                )
                if not text:
                    yield "event: done\ndata: {}\n\n"
                    return

                chunk_size = 18
                for i in range(0, len(text), chunk_size):
                    piece = text[i:i + chunk_size]
                    yield f"event: delta\ndata: {json.dumps({'delta': piece})}\n\n"
                    time.sleep(0.02)
                yield "event: done\ndata: {}\n\n"
                return

            with requests.post(
                _chat_url(provider),
                headers=_chat_headers(provider, token, accept="text/event-stream"),
                json=req_payload,
                timeout=120,
                stream=True,
            ) as resp:
                if resp.status_code >= 300:
                    err = {
                        "error": resp.text[:300],
                        "status": resp.status_code,
                        "provider": provider,
                        "model": selected_model,
                    }
                    yield f"event: error\ndata: {json.dumps(err)}\n\n"
                    return

                for raw_line in resp.iter_lines(decode_unicode=True):
                    if not raw_line:
                        continue
                    line = raw_line.strip()
                    if not line.startswith("data: "):
                        continue
                    data = line[6:]
                    if data == "[DONE]":
                        yield "event: done\ndata: {}\n\n"
                        break
                    try:
                        parsed = json.loads(data)
                    except Exception:
                        continue

                    delta = (
                        parsed.get("choices", [{}])[0]
                        .get("delta", {})
                        .get("content")
                    )
                    if delta:
                        yield f"event: delta\ndata: {json.dumps({'delta': delta})}\n\n"
        except Exception as exc:
            yield f"event: error\ndata: {json.dumps({'error': str(exc)})}\n\n"

    return StreamingResponse(
        event_stream(),
        media_type="text/event-stream",
        headers={
            "Cache-Control": "no-cache",
            "Connection": "keep-alive",
            "X-Accel-Buffering": "no",
        },
    )


# ---------------------------------------------------------------------------
# Agent chat endpoints — LLM + live tool-calling (web search, prices, news…)
# ---------------------------------------------------------------------------

_AGENT_SYSTEM = (
    "You are an intelligent trading and market assistant with access to live data tools. "
    "When the user asks about current prices, news, market data, stocks, or crypto, "
    "ALWAYS call the appropriate tool first to get real-time data before answering. "
    "You have access to: web_search, fetch_url, get_crypto_price, get_crypto_news, get_stock_quote. "
    "After retrieving tool results, synthesise a clear, concise answer with the latest data."
)

_PLAIN_CHAT_SYSTEM = (
    "You are a trading and crypto market assistant embedded in a Freqtrade dashboard. "
    "You do NOT have access to real-time or live market data in this mode. "
    "If the user asks for live prices, current news, real-time quotes, or any up-to-date market information, "
    "you MUST say: 'Please enable 🔍 Agent Mode (toggle in the chat header) to get live data via built-in tools.' "
    "Do not attempt to answer live data questions from memory or training data — always redirect to Agent Mode."
)


def _run_agent_loop(
    provider: str,
    token: str,
    model: str,
    messages: list[dict[str, Any]],
    temperature: float = 0.2,
    max_tokens: int = 1200,
    max_rounds: int = 4,
) -> tuple[str, list[dict[str, Any]]]:
    """
    Run the tool-calling loop:
    1. Call LLM with tool definitions.
    2. If tool_calls in response, execute each tool.
    3. Append tool results and call LLM again.
    4. Repeat up to max_rounds, then return final text.
    Returns (final_text, updated_messages).
    """
    msgs = list(messages)
    # Prepend agent system prompt if not already present
    if not msgs or msgs[0].get("role") != "system":
        msgs.insert(0, {"role": "system", "content": _AGENT_SYSTEM})
    elif _AGENT_SYSTEM not in msgs[0].get("content", ""):
        msgs[0] = {"role": "system", "content": _AGENT_SYSTEM + "\n\n" + msgs[0]["content"]}

    for _round in range(max_rounds):
        req_payload: dict[str, Any] = {
            "model": model,
            "messages": msgs,
            "temperature": temperature,
            "max_tokens": max_tokens,
            "tools": TOOL_DEFINITIONS,
            "tool_choice": "auto",
        }
        resp = _chat_post(provider, token, req_payload, stream=False, timeout=60)
        if resp.status_code >= 300:
            return f"LLM error {resp.status_code}: {resp.text[:200]}", msgs

        data = resp.json()
        choice = data.get("choices", [{}])[0]
        message = choice.get("message", {})
        finish = choice.get("finish_reason", "")
        tool_calls = message.get("tool_calls") or []

        # Append assistant message (may contain tool_calls)
        msgs.append(message)

        if not tool_calls or finish == "stop":
            # No more tool calls — return final content
            return message.get("content", ""), msgs

        # Execute all tool calls in this round
        for tc in tool_calls:
            tc_id = tc.get("id", "")
            fn = tc.get("function", {})
            fn_name = fn.get("name", "")
            try:
                import json as _json
                fn_args = _json.loads(fn.get("arguments", "{}"))
            except Exception:
                fn_args = {}

            LOGGER.info("Agent calling tool: %s(%s)", fn_name, fn_args)
            result = execute_tool(fn_name, fn_args)

            msgs.append({
                "role": "tool",
                "tool_call_id": tc_id,
                "name": fn_name,
                "content": result,
            })

    # If we exhausted rounds, return last assistant text
    for m in reversed(msgs):
        if m.get("role") == "assistant" and m.get("content"):
            return m["content"], msgs
    return "Agent did not produce a response.", msgs


@app.post("/api/chat/agent")
async def chat_agent(request: Request):
    """
    Agent endpoint: LLM with live tool-calling loop.
    Automatically searches the web, fetches prices, news, stock quotes as needed.
    """
    payload = await request.json()
    provider = _provider_for_model(str(payload.get("model") or ""))
    token = _token_for_provider(provider)
    if not token:
        return JSONResponse({"error": "Authentication required."}, status_code=401)

    messages = _normalize_chat_messages(payload)
    if not messages:
        return JSONResponse({"error": "No message provided."}, status_code=400)

    default_model = "gpt-4o" if provider == "copilot" else RUNTIME.github_models_model
    model = _normalize_model_name(provider, str(payload.get("model") or default_model))

    text, _ = _run_agent_loop(
        provider=provider,
        token=token,
        model=model,
        messages=messages,
        temperature=float(payload.get("temperature", 0.2)),
        max_tokens=int(payload.get("max_tokens", 1500)),
    )
    return {"response": text, "model": model, "provider": provider}


@app.post("/api/chat/agent/stream")
async def chat_agent_stream(request: Request):
    """
    Streaming agent endpoint: runs tool-calling loop then streams the final answer.
    Emits SSE events:
      event: tool   data: {"name": "...", "args": {...}}   <- tool being called
      event: delta  data: {"delta": "..."}                 <- final text chunks
      event: done   data: {}
      event: error  data: {"error": "..."}
    """
    payload = await request.json()
    provider = _provider_for_model(str(payload.get("model") or ""))
    token = _token_for_provider(provider)
    if not token:
        return JSONResponse({"error": "Authentication required."}, status_code=401)

    messages = _normalize_chat_messages(payload)
    if not messages:
        return JSONResponse({"error": "No message provided."}, status_code=400)

    default_model = "gpt-4o" if provider == "copilot" else RUNTIME.github_models_model
    model = _normalize_model_name(provider, str(payload.get("model") or default_model))
    temperature = float(payload.get("temperature", 0.2))
    max_tokens = int(payload.get("max_tokens", 1500))

    def event_stream():
        import json as _json
        try:
            msgs = list(messages)
            if not msgs or msgs[0].get("role") != "system":
                msgs.insert(0, {"role": "system", "content": _AGENT_SYSTEM})
            elif _AGENT_SYSTEM not in msgs[0].get("content", ""):
                msgs[0] = {"role": "system", "content": _AGENT_SYSTEM + "\n\n" + msgs[0]["content"]}

            for _round in range(4):
                req_payload: dict[str, Any] = {
                    "model": model,
                    "messages": msgs,
                    "temperature": temperature,
                    "max_tokens": max_tokens,
                    "tools": TOOL_DEFINITIONS,
                    "tool_choice": "auto",
                }
                resp = _chat_post(provider, token, req_payload, stream=False, timeout=60)
                if resp.status_code >= 300:
                    yield f"event: error\ndata: {_json.dumps({'error': resp.text[:200]})}\n\n"
                    return

                data = resp.json()
                choice = data.get("choices", [{}])[0]
                message = choice.get("message", {})
                finish = choice.get("finish_reason", "")
                tool_calls = message.get("tool_calls") or []
                msgs.append(message)

                if not tool_calls or finish == "stop":
                    # Stream the final answer word by word
                    text = message.get("content", "")
                    chunk_size = 16
                    for i in range(0, len(text), chunk_size):
                        piece = text[i:i + chunk_size]
                        yield f"event: delta\ndata: {_json.dumps({'delta': piece})}\n\n"
                        time.sleep(0.015)
                    yield "event: done\ndata: {}\n\n"
                    return

                # Emit tool events and execute
                for tc in tool_calls:
                    fn = tc.get("function", {})
                    fn_name = fn.get("name", "")
                    try:
                        fn_args = _json.loads(fn.get("arguments", "{}"))
                    except Exception:
                        fn_args = {}

                    yield f"event: tool\ndata: {_json.dumps({'name': fn_name, 'args': fn_args})}\n\n"
                    LOGGER.info("Agent stream calling tool: %s(%s)", fn_name, fn_args)
                    result = execute_tool(fn_name, fn_args)
                    msgs.append({
                        "role": "tool",
                        "tool_call_id": tc.get("id", ""),
                        "name": fn_name,
                        "content": result,
                    })

            yield "event: done\ndata: {}\n\n"
        except Exception as exc:
            yield f"event: error\ndata: {_json.dumps({'error': str(exc)})}\n\n"

    return StreamingResponse(
        event_stream(),
        media_type="text/event-stream",
        headers={"Cache-Control": "no-cache", "Connection": "keep-alive", "X-Accel-Buffering": "no"},
    )


def _copilot_token() -> str:
    # Prefer explicit token from environment (PAT) when provided.
    return RUNTIME.github_token or oauth_service.get_access_token()


def _chat_auth() -> tuple[str, str] | None:
    """Return (provider, token) for the best available auth method, or None."""
    token = _token_for_provider("copilot")
    if not token:
        return None
    return ("copilot", token)


def _provider_for_model(model: str) -> str:
    """
    TypeScript-compatible behavior:
    - plain model ids (gpt-5-mini, gpt-4o, etc.) => Copilot endpoint
    - provider-prefixed model ids (openai/..., anthropic/...) => GitHub Models endpoint
    """
    value = (model or "").strip()
    if "/" in value:
        return "models"
    return "copilot"


def _token_for_provider(provider: str) -> str:
    if provider == "copilot":
        # Copilot token (if available) is preferred, but fall back to access token
        # to match TS-style config usage.
        return oauth_service.get_copilot_token() or _copilot_token()
    return _copilot_token()


def _chat_url(provider: str) -> str:
    if provider == "copilot":
        return "https://api.githubcopilot.com/chat/completions"
    return "https://models.github.ai/inference/chat/completions"


def _chat_headers(provider: str, token: str, accept: str) -> dict[str, str]:
    if provider == "copilot":
        req_id = f"req-{uuid.uuid4()}"
        session_id = f"sess-{uuid.uuid4()}"
        machine_id = f"mach-{uuid.uuid4()}"
        return {
            "Authorization": f"Bearer {token}",
            "Content-Type": "application/json",
            "Accept": accept,
            "Editor-Version": "vscode/1.96.0",
            "Editor-Plugin-Version": "copilot-chat/0.26.7",
            "User-Agent": "GitHubCopilotChat/0.26.7",
            "Copilot-Integration-Id": "vscode-chat",
            "Openai-Organization": "github-copilot",
            "Openai-Intent": "conversation-panel",
            "X-Request-Id": req_id,
            "Vscode-Sessionid": session_id,
            "Vscode-Machineid": machine_id,
        }
    return {
        "Authorization": f"Bearer {token}",
        "Content-Type": "application/json",
        "Accept": accept,
    }


def _normalize_model_name(provider: str, model: str) -> str:
    value = (model or "").strip()
    if not value:
        return "gpt-4o" if provider == "copilot" else RUNTIME.github_models_model

    value = value.lstrip("/")
    if provider == "copilot":
        # Copilot endpoint generally expects model ids like "gpt-4o", not "openai/gpt-4o".
        if "/" in value:
            value = value.split("/")[-1]
        return value

    # GitHub Models endpoint expects provider-prefixed ids, e.g. "openai/gpt-4o".
    if "/" in value:
        return value
    if value.startswith("gpt-"):
        return f"openai/{value}"
    if value.startswith("claude"):
        return f"anthropic/{value}"
    if value.startswith("gemini"):
        return f"google/{value}"
    return value


def _chat_post(provider: str, token: str, payload: dict[str, Any], stream: bool, timeout: int):
    """
    Copilot endpoint may occasionally return transient 403 for the same token.
    Retry a few times before failing to reduce user-facing flakiness.
    """
    max_attempts = 6 if provider == "copilot" else 1
    last_resp = None
    for attempt in range(max_attempts):
        resp = requests.post(
            _chat_url(provider),
            headers=_chat_headers(provider, token, accept="application/json"),
            json=payload,
            timeout=timeout,
            stream=stream,
        )
        last_resp = resp
        if resp.status_code < 300:
            return resp

        body = resp.text.lower()
        transient_forbidden = resp.status_code == 403 and ("forbidden" in body or "terms of service" in body)
        if provider == "copilot" and transient_forbidden and attempt < max_attempts - 1:
            time.sleep(0.25 * (attempt + 1))
            continue
        return resp

    return last_resp


@app.get("/api/market/candles")
def market_candles(pair: str, timeframe: str = "1h", limit: int = 48):
    """
    Fetch OHLCV candle data for a single pair.
    Default: 1h candles × 48 = 2 days of history.
    Returns list of {time, open, high, low, close, volume}.
    """
    ex = ccxt.coinbase({"enableRateLimit": True})
    try:
        ex.load_markets()
        ohlcv = ex.fetch_ohlcv(pair, timeframe=timeframe, limit=limit)
        candles = [
            {
                "time": int(c[0] / 1000),   # unix seconds for lightweight-charts
                "open":   c[1],
                "high":   c[2],
                "low":    c[3],
                "close":  c[4],
                "volume": c[5],
            }
            for c in ohlcv
            if c[1] is not None
        ]
        return {"pair": pair, "timeframe": timeframe, "candles": candles}
    except Exception as exc:
        return {"pair": pair, "timeframe": timeframe, "candles": [], "error": str(exc)}


@app.get("/api/market/prices")
def market_prices(pairs: Optional[str] = None, period: int = 24):
    """period = number of hours to look back for change calculation (1, 3, 5, 12, 24)"""
    period = max(1, min(period, 168))  # clamp 1h – 7d
    symbols = []
    if pairs:
        symbols = [p.strip() for p in pairs.split(",") if p.strip()]
    if not symbols:
        cfg = read_json(AI_STRATEGY_FILE, default={})
        if isinstance(cfg, dict):
            symbols = cfg.get("pairs", [])
    symbols = [s for s in symbols if s]
    if not symbols:
        return {"tickers": []}

    ex = ccxt.coinbase({"enableRateLimit": True})
    try:
        ex.load_markets()
    except Exception:
        pass

    out = []
    for sym in symbols:
        try:
            t = ex.fetch_ticker(sym)
            last_price = t.get("last")
            pct_change = t.get("percentage")
            base_vol = t.get("baseVolume")
            quote_vol = t.get("quoteVolume")

            # Coinbase fetch_ticker doesn't return percentage / volume — compute from OHLCV
            if pct_change is None or base_vol is None:
                try:
                    ohlcv = ex.fetch_ohlcv(sym, "1h", limit=period + 1)
                    if ohlcv and len(ohlcv) >= 2:
                        open_period = ohlcv[0][1]   # open of the oldest candle in window
                        if open_period and last_price:
                            pct_change = round((last_price - open_period) / open_period * 100, 4)
                        if base_vol is None:
                            base_vol = sum(c[5] for c in ohlcv if c[5])
                            quote_vol = sum(c[5] * c[4] for c in ohlcv if c[5] and c[4])
                except Exception:
                    pass

            out.append(
                {
                    "pair": sym,
                    "price": last_price,
                    "bid": t.get("bid"),
                    "ask": t.get("ask"),
                    "change": pct_change,
                    "baseVolume": base_vol,
                    "quoteVolume": quote_vol,
                    "timestamp": t.get("datetime") or t.get("timestamp"),
                }
            )
        except Exception as exc:
            out.append({"pair": sym, "error": str(exc)})
    return {"tickers": out}


@app.get("/api/logs")
def get_logs(file: str = "ai_engine", limit: int = 4000):
    """
    Returns the tail of selected log files.
    """
    mapping = {
        "ai_engine": LOG_DIR / "ai_engine.log",
        "ai_decisions": LOG_DIR / "ai_decisions.jsonl",
        "freqtrade": Path("logs/freqtrade.log"),
    }
    path = mapping.get(file, mapping["ai_engine"])
    if not path.exists():
        return {"log": f"{path} does not exist."}

    try:
        text = path.read_text(encoding="utf-8")
        if limit and len(text) > limit:
            text = text[-limit:]
        return {"log": text}
    except Exception as exc:
        return {"log": f"Failed to read log: {exc}"}


@app.post("/api/copilot/models/test")
async def copilot_test_models(request: Request):
    auth = _chat_auth()
    if not auth:
        return JSONResponse({"error": "Authentication required for model test."}, status_code=401)
    provider, token = auth

    body = await request.json() if request.headers.get("content-type", "").startswith("application/json") else {}
    candidates = body.get("models") or ["gpt-4", "gpt-4o", "gpt-5-mini", "openai/gpt-4.1-mini", "openai/gpt-4o"]

    results = []
    best = None
    for name in candidates:
        model = _normalize_model_name(_provider_for_model(name), name)
        try:
            resp = _chat_post(_provider_for_model(model), token, {
                "model": model,
                "messages": [{"role": "user", "content": "hi"}],
                "temperature": 0,
                "max_tokens": 16,
            }, stream=False, timeout=15)
            ok = resp.status_code < 300
            results.append({"model": model, "status": resp.status_code, "ok": ok})
            if ok and not best:
                best = model
        except Exception as exc:
            results.append({"model": model, "status": 500, "ok": False, "error": str(exc)})

    return {"best": best, "results": results}


def _normalize_chat_messages(payload: dict[str, Any]) -> list[dict[str, str]]:
    raw_messages = payload.get("messages")
    out: list[dict[str, str]] = []
    if isinstance(raw_messages, list):
        for item in raw_messages[-20:]:
            if not isinstance(item, dict):
                continue
            role = str(item.get("role", "user"))
            content = str(item.get("content", ""))
            if not content:
                continue
            if role not in {"system", "user", "assistant"}:
                role = "user"
            out.append({"role": role, "content": content})

    if out:
        return out

    single_message = str(payload.get("message", "")).strip()
    if single_message:
        return [{"role": "user", "content": single_message}]
    return []


def _tail_decisions(limit: int) -> list[dict[str, Any]]:
    if not DECISIONS_LOG_FILE.exists():
        return []
    lines = DECISIONS_LOG_FILE.read_text(encoding="utf-8").strip().splitlines()
    out: list[dict[str, Any]] = []
    for line in lines[-limit:]:
        try:
            out.append(read_json_line(line))
        except Exception:
            continue
    return out


def read_json_line(line: str) -> dict[str, Any]:
    import json

    payload = json.loads(line)
    if isinstance(payload, dict):
        return payload
    return {"raw": line}


def _paper_daily_stats() -> dict:
    """Compute paper trading PnL stats: today's realized and all-time."""
    try:
        p = _load_paper()
        initial_cash = float(p.get("initial_cash", PAPER_INITIAL_CASH))
        today = datetime.utcnow().date().isoformat()
        trades = p.get("trades", [])

        # A closing trade is ANY trade with a stored pnl value (long-close sells AND
        # short-cover buys both have pnl written by paper_order / _auto_close_worker).
        daily_realized = sum(
            float(t.get("pnl") or 0)
            for t in trades
            if t.get("pnl") is not None and str(t.get("timestamp", "")).startswith(today)
        )
        total_realized = sum(
            float(t.get("pnl") or 0)
            for t in trades
            if t.get("pnl") is not None
        )
        positions = p.get("positions", {})
        cash = float(p.get("cash", initial_cash))

        # Compute invested/shorted amounts from open positions so we can neutralise
        # their cash impact before calculating P&L.
        # Long positions:  total_cost > 0 → cash was spent, so add it back.
        # Short positions: total_cost < 0 → cash was received (proceeds), so subtract it.
        long_invested   = sum(max(float(pos.get("total_cost", 0)), 0) for pos in positions.values())
        short_proceeds  = sum(abs(min(float(pos.get("total_cost", 0)), 0)) for pos in positions.values())
        total_invested  = long_invested + short_proceeds

        # Effective cash if every open position were closed at break-even price.
        # This removes the distortion caused by unrealised longs/shorts.
        effective_cash = cash + long_invested - short_proceeds

        # Estimated overall P&L (open positions assumed break-even without live prices).
        # effective_cash already captures all realized gains/losses — when a trade closes,
        # cash rises/falls by the P&L. Adding total_realized would double-count closed trades.
        est_total_pnl = effective_cash - initial_cash
        return {
            "daily_realized_usd": round(daily_realized, 4),
            "daily_realized_pct": round(daily_realized / initial_cash * 100, 4) if initial_cash else 0.0,
            "total_realized_usd": round(total_realized, 4),
            "est_total_pnl_usd": round(est_total_pnl, 4),
            "est_total_pnl_pct": round(est_total_pnl / initial_cash * 100, 4) if initial_cash else 0.0,
            "initial_cash": initial_cash,
            "open_positions": len(positions),
            "total_invested": round(total_invested, 4),
        }
    except Exception:
        return {
            "daily_realized_usd": 0.0, "daily_realized_pct": 0.0,
            "total_realized_usd": 0.0, "est_total_pnl_usd": 0.0,
            "est_total_pnl_pct": 0.0, "initial_cash": PAPER_INITIAL_CASH,
            "open_positions": 0, "total_invested": 0.0,
        }


def _daily_pnl_ratio() -> float:
    # Freqtrade DB realized PnL (live/dry-run mode)
    ft_ratio = 0.0
    if DB_FILE.exists():
        try:
            with sqlite3.connect(DB_FILE) as conn:
                cols = [r[1] for r in conn.execute("PRAGMA table_info(trades)").fetchall()]
                if "close_profit" in cols:
                    date_col = "close_date_utc" if "close_date_utc" in cols else "close_date"
                    row = conn.execute(
                        f"SELECT COALESCE(SUM(close_profit), 0.0) FROM trades "
                        f"WHERE is_open = 0 AND date({date_col}) = date('now')"
                    ).fetchone()
                    ft_ratio = float(row[0] or 0.0)
        except Exception:
            pass
    # Paper trading: today's realized ratio
    paper_ratio = _paper_daily_stats()["daily_realized_pct"] / 100
    return ft_ratio + paper_ratio


import math

# ─── Paper Trading ────────────────────────────────────────────────────────────
PAPER_PORTFOLIO_FILE = BASE_DIR / "user_data" / "paper_portfolio.json"
PAPER_INITIAL_CASH = 10_000.0
AUTO_TP_PCT = 0.3   # take-profit: close position when gain >= +0.3% (SCALPING)
AUTO_SL_PCT = 0.5   # stop-loss:   close position when loss  >= -0.5% (SCALPING)

# In-memory cache — loaded once on first access, updated on every write
_PAPER_MEM: dict | None = None


def _load_paper() -> dict:
    global _PAPER_MEM
    if _PAPER_MEM is not None:
        return _PAPER_MEM
    if PAPER_PORTFOLIO_FILE.exists():
        try:
            _PAPER_MEM = json.loads(PAPER_PORTFOLIO_FILE.read_text())
            return _PAPER_MEM
        except Exception:
            pass
    _PAPER_MEM = {"cash": PAPER_INITIAL_CASH, "initial_cash": PAPER_INITIAL_CASH, "positions": {}, "trades": []}
    return _PAPER_MEM


def _save_paper(data: dict):
    global _PAPER_MEM
    _PAPER_MEM = data
    PAPER_PORTFOLIO_FILE.write_text(json.dumps(data, indent=2))


def _active_strategy_trade_meta(extra: Optional[dict] = None) -> dict:
    meta = {
        "strategy_profile": "manual",
        "strategy_display_name": "Manual Trade",
        "strategy_family": "manual",
    }
    try:
        from ai_engine.strategy_manager import get_strategy_manager

        sm = get_strategy_manager()
        meta.update({
            "strategy_profile": sm.active_strategy_name,
            "strategy_display_name": sm.get("name", sm.active_strategy_name),
            "strategy_family": sm.get("signal_style", "generic"),
        })
    except Exception:
        pass

    if extra:
        meta.update({k: v for k, v in extra.items() if v is not None})
    return meta


def _resolve_trade_strategy_risk(trade_meta: Optional[dict] = None) -> tuple[float, float]:
    try:
        from ai_engine.strategy_manager import get_strategy_manager

        sm = get_strategy_manager()
        strategy_name = str((trade_meta or {}).get("strategy_profile") or sm.active_strategy_name)
        profile = sm.get_strategy_profile(strategy_name)
        return float(profile.get("tp_pct", AUTO_TP_PCT)), float(profile.get("sl_pct", AUTO_SL_PCT))
    except Exception:
        return AUTO_TP_PCT, AUTO_SL_PCT


def _build_exit_plan(meta: dict, tp_pct: float, sl_pct: float) -> dict[str, Any]:
    family = str(meta.get("strategy_family") or "generic")
    partial_tp_pct = 0.0
    partial_close_fraction = 0.0
    trailing_activation_pct = 0.0
    trailing_gap_pct = 0.0

    if family == "trend_pullback":
        partial_tp_pct = max(0.8, round(tp_pct * 0.55, 2))
        partial_close_fraction = 0.50
        trailing_activation_pct = max(0.9, round(tp_pct * 0.45, 2))
        trailing_gap_pct = max(0.7, round(sl_pct * 0.65, 2))
    elif family == "volatility_breakout":
        partial_tp_pct = max(1.0, round(tp_pct * 0.50, 2))
        partial_close_fraction = 0.50
        trailing_activation_pct = max(1.1, round(tp_pct * 0.45, 2))
        trailing_gap_pct = max(0.9, round(sl_pct * 0.75, 2))
    elif family == "range_reversion":
        partial_tp_pct = max(0.5, round(tp_pct * 0.80, 2))
        partial_close_fraction = 0.50
        trailing_activation_pct = max(0.5, round(tp_pct * 0.65, 2))
        trailing_gap_pct = max(0.4, round(sl_pct * 0.60, 2))
    elif family == "meme_momentum":
        partial_tp_pct = max(1.5, round(tp_pct * 0.45, 2))
        partial_close_fraction = 0.40
        trailing_activation_pct = max(1.8, round(tp_pct * 0.40, 2))
        trailing_gap_pct = max(1.0, round(sl_pct * 0.80, 2))
    elif family in {"trend_continuation", "position_swing"}:
        partial_tp_pct = max(1.0, round(tp_pct * 0.60, 2))
        partial_close_fraction = 0.40
        trailing_activation_pct = max(1.0, round(tp_pct * 0.50, 2))
        trailing_gap_pct = max(0.8, round(sl_pct * 0.70, 2))

    return {
        "partial_tp_pct": partial_tp_pct,
        "partial_close_fraction": partial_close_fraction,
        "trailing_activation_pct": trailing_activation_pct,
        "trailing_gap_pct": trailing_gap_pct,
        "partial_taken": False,
        "trailing_active": False,
        "trail_stop_price": None,
        "max_price": None,
        "min_price": None,
    }


def _realize_position_close(
    port: dict,
    pair: str,
    pos: dict,
    current: float,
    reason: str,
    close_qty: Optional[float] = None,
    auto: bool = True,
    partial: bool = False,
) -> dict[str, Any]:
    qty = float(pos.get("qty") or 0.0)
    abs_qty = abs(qty)
    close_qty = min(abs(close_qty or abs_qty), abs_qty)
    if close_qty <= 0:
        return {"closed": False, "trade": None, "position": pos}

    entry_price = float(pos.get("entry_price") or pos.get("avg_price") or current)
    is_short = qty < 0

    if is_short:
        cost_to_cover = close_qty * current
        pnl = (entry_price - current) * close_qty
        pnl_pct = (pnl / (entry_price * close_qty) * 100) if entry_price and close_qty else 0.0
        port["cash"] += -cost_to_cover
        pos["qty"] += close_qty
        pos["total_cost"] += cost_to_cover
        remaining_qty = abs(float(pos.get("qty") or 0.0))
        if remaining_qty > 1e-10:
            pos["avg_price"] = abs(float(pos.get("total_cost") or 0.0) / float(pos.get("qty") or -1.0))
        side_label = "buy"
        trade_val = cost_to_cover
    else:
        total_qty = float(pos.get("qty") or 0.0)
        total_cost = float(pos.get("total_cost") or 0.0)
        cost_basis = (total_cost / total_qty) * close_qty if total_qty else 0.0
        proceeds = close_qty * current
        pnl = proceeds - cost_basis
        pnl_pct = (pnl / cost_basis * 100) if cost_basis else 0.0
        port["cash"] += proceeds
        pos["qty"] -= close_qty
        pos["total_cost"] -= cost_basis
        remaining_qty = abs(float(pos.get("qty") or 0.0))
        if remaining_qty > 1e-10:
            pos["avg_price"] = float(pos.get("total_cost") or 0.0) / float(pos.get("qty") or 1.0)
        side_label = "sell"
        trade_val = proceeds

    if remaining_qty <= 1e-10:
        port.get("positions", {}).pop(pair, None)
        position_after = None
    else:
        port.setdefault("positions", {})[pair] = pos
        position_after = pos

    trade = {
        "id": str(uuid.uuid4())[:8],
        "timestamp": datetime.now(timezone.utc).isoformat(),
        "pair": pair,
        "side": side_label,
        "qty": round(close_qty, 8),
        "price": current,
        "value": round(trade_val, 8),
        "entry_price": round(entry_price, 8),
        "pnl": round(pnl, 4),
        "pnl_pct": round(pnl_pct, 4),
        "reason": reason,
        "auto": auto,
        "partial": partial,
        "opened_at": pos.get("opened_at"),
        "strategy_profile": pos.get("strategy_profile"),
        "strategy_display_name": pos.get("strategy_display_name"),
        "strategy_family": pos.get("strategy_family"),
        "market_regime": pos.get("market_regime"),
        "signal_confidence": pos.get("signal_confidence"),
        "signal_score": pos.get("signal_score"),
        "rr_ratio": pos.get("rr_ratio"),
        "max_loss_pct": pos.get("max_loss_pct"),
        "size_note": pos.get("size_note"),
        "global_market_regime": pos.get("global_market_regime"),
    }
    port.setdefault("trades", []).append(trade)
    return {"closed": True, "trade": trade, "position": position_after}


# ─── Auto-close monitor ──────────────────────────────────────────────────────
def _auto_close_worker() -> None:
    """Background thread: check open paper positions every 30 s.
    Auto-manages TP/SL plus partial take-profit and trailing-stop exits.
    TP/SL values are dynamically loaded from active strategy.
    """
    from ai_engine.strategy_manager import get_strategy_manager
    from ai_engine.config import append_jsonl
    
    while True:
        try:
            # Get current strategy config (allows live switching without restart)
            sm = get_strategy_manager()
            tp_pct = sm.get_tp_pct()
            sl_pct = sm.get_sl_pct()
            check_interval = sm.get_check_interval()
            
            port = _load_paper()
            positions = port.get("positions", {})
            save_needed = False
            if positions:
                ex = ccxt.coinbase({"enableRateLimit": True})
                ex.load_markets()
                for pair, pos in list(positions.items()):
                    try:
                        ticker = ex.fetch_ticker(pair)
                        current = float(ticker.get("last") or 0)
                        if not current:
                            continue
                        entry = pos.get("entry_price") or pos.get("avg_price", 0)
                        if not entry:
                            continue
                        # Use position-specific TP/SL if set, otherwise strategy defaults
                        pos_tp = pos.get("tp_pct", tp_pct)
                        pos_sl = pos.get("sl_pct", sl_pct)
                        is_short = pos.get("qty", 0) < 0
                        pct_chg = (current - entry) / entry * 100
                        favorable_pct = -pct_chg if is_short else pct_chg

                        exit_meta = {
                            "strategy_profile": pos.get("strategy_profile"),
                            "strategy_display_name": pos.get("strategy_display_name"),
                            "strategy_family": pos.get("strategy_family"),
                            "market_regime": pos.get("market_regime"),
                            "signal_confidence": pos.get("signal_confidence"),
                            "signal_score": pos.get("signal_score"),
                            "rr_ratio": pos.get("rr_ratio"),
                            "max_loss_pct": pos.get("max_loss_pct"),
                            "size_note": pos.get("size_note"),
                            "global_market_regime": pos.get("global_market_regime"),
                        }
                        for k, v in _build_exit_plan(exit_meta, pos_tp, pos_sl).items():
                            if k not in pos:
                                pos[k] = v
                                save_needed = True

                        if is_short:
                            current_min = pos.get("min_price")
                            new_min = current if current_min is None else min(float(current_min), current)
                            if current_min != new_min:
                                pos["min_price"] = new_min
                                save_needed = True
                        else:
                            current_max = pos.get("max_price")
                            new_max = current if current_max is None else max(float(current_max), current)
                            if current_max != new_max:
                                pos["max_price"] = new_max
                                save_needed = True

                        partial_tp_pct = float(pos.get("partial_tp_pct") or 0.0)
                        partial_fraction = max(0.0, min(float(pos.get("partial_close_fraction") or 0.0), 0.95))
                        trailing_activation_pct = float(pos.get("trailing_activation_pct") or 0.0)
                        trailing_gap_pct = float(pos.get("trailing_gap_pct") or 0.0)

                        if trailing_activation_pct > 0 and favorable_pct >= trailing_activation_pct and not pos.get("trailing_active"):
                            pos["trailing_active"] = True
                            save_needed = True

                        trail_stop_price = pos.get("trail_stop_price")
                        if pos.get("trailing_active") and trailing_gap_pct > 0:
                            if is_short:
                                anchor = float(pos.get("min_price") or current)
                                computed_stop = anchor * (1 + trailing_gap_pct / 100.0)
                                if trail_stop_price is None:
                                    pos["trail_stop_price"] = computed_stop
                                    save_needed = True
                                else:
                                    tightened_stop = min(float(trail_stop_price), computed_stop)
                                    if abs(tightened_stop - float(trail_stop_price)) > 1e-10:
                                        pos["trail_stop_price"] = tightened_stop
                                        save_needed = True
                            else:
                                anchor = float(pos.get("max_price") or current)
                                computed_stop = anchor * (1 - trailing_gap_pct / 100.0)
                                if trail_stop_price is None:
                                    pos["trail_stop_price"] = computed_stop
                                    save_needed = True
                                else:
                                    tightened_stop = max(float(trail_stop_price), computed_stop)
                                    if abs(tightened_stop - float(trail_stop_price)) > 1e-10:
                                        pos["trail_stop_price"] = tightened_stop
                                        save_needed = True

                        trail_stop_price = pos.get("trail_stop_price")
                        close_reason = None
                        partial_reason = None
                        if is_short:
                            if pct_chg >= pos_sl:
                                close_reason = f"SL hit +{pct_chg:.2f}% (limit +{pos_sl}%)"
                            elif pos.get("trailing_active") and trail_stop_price is not None and current >= float(trail_stop_price):
                                close_reason = f"Trailing stop hit at {current:.6f} (stop {float(trail_stop_price):.6f})"
                            elif pct_chg <= -pos_tp:
                                close_reason = f"TP hit {pct_chg:.2f}% (target -{pos_tp}%)"
                            elif (not pos.get("partial_taken")) and partial_tp_pct > 0 and partial_fraction > 0 and favorable_pct >= partial_tp_pct:
                                partial_reason = f"Partial TP hit {pct_chg:.2f}% (target -{partial_tp_pct}%)"
                        else:
                            if pct_chg <= -pos_sl:
                                close_reason = f"SL hit {pct_chg:.2f}% (limit -{pos_sl}%)"
                            elif pos.get("trailing_active") and trail_stop_price is not None and current <= float(trail_stop_price):
                                close_reason = f"Trailing stop hit at {current:.6f} (stop {float(trail_stop_price):.6f})"
                            elif pct_chg >= pos_tp:
                                close_reason = f"TP hit +{pct_chg:.2f}% (target +{pos_tp}%)"
                            elif (not pos.get("partial_taken")) and partial_tp_pct > 0 and partial_fraction > 0 and favorable_pct >= partial_tp_pct:
                                partial_reason = f"Partial TP hit +{pct_chg:.2f}% (target +{partial_tp_pct}%)"

                        if partial_reason:
                            close_qty = abs(float(pos.get("qty") or 0.0)) * partial_fraction
                            result = _realize_position_close(
                                port,
                                pair,
                                pos,
                                current,
                                partial_reason,
                                close_qty=close_qty,
                                auto=True,
                                partial=True,
                            )
                            if result.get("closed"):
                                save_needed = True
                                updated_pos = result.get("position")
                                trade = result.get("trade") or {}
                                append_jsonl(DECISIONS_LOG_FILE, {
                                    "ts": trade.get("timestamp") or datetime.now(timezone.utc).isoformat(),
                                    "event": "partial_close",
                                    "pair": pair,
                                    "reason": partial_reason,
                                    "pct_chg": round(pct_chg, 3),
                                    "pnl": trade.get("pnl", 0.0),
                                    "partial": True,
                                })
                                LOGGER.info("Partial auto-close %s: %s | PnL $%.2f", pair, partial_reason, trade.get("pnl", 0.0))
                                if updated_pos:
                                    updated_pos["partial_taken"] = True
                                    if trailing_gap_pct > 0 and favorable_pct >= max(trailing_activation_pct, partial_tp_pct):
                                        updated_pos["trailing_active"] = True
                                    port.setdefault("positions", {})[pair] = updated_pos
                                continue

                        if close_reason:
                            result = _realize_position_close(
                                port,
                                pair,
                                pos,
                                current,
                                close_reason,
                                auto=True,
                                partial=False,
                            )
                            if result.get("closed"):
                                save_needed = True
                                trade = result.get("trade") or {}
                                append_jsonl(DECISIONS_LOG_FILE, {
                                    "ts": trade.get("timestamp") or datetime.now(timezone.utc).isoformat(),
                                    "event": "auto_close",
                                    "pair": pair,
                                    "reason": close_reason,
                                    "pct_chg": round(pct_chg, 3),
                                    "pnl": trade.get("pnl", 0.0),
                                    "partial": False,
                                })
                                LOGGER.info("Auto-close %s: %s | PnL $%.2f", pair, close_reason, trade.get("pnl", 0.0))
                    except Exception as exc:
                        LOGGER.debug("Auto-close check failed for %s: %s", pair, exc)
                if save_needed:
                    _save_paper(port)
        except Exception as exc:
            LOGGER.debug("Auto-close monitor error: %s", exc)
        
        # Use strategy-configured check interval (default to 30s if not loaded)
        try:
            from ai_engine.strategy_manager import get_strategy_manager
            sleep_sec = get_strategy_manager().get_check_interval()
        except:
            sleep_sec = 30
        time.sleep(sleep_sec)


@app.on_event("startup")
def _start_auto_close_monitor():
    from ai_engine.strategy_manager import get_strategy_manager
    sm = get_strategy_manager()
    t = threading.Thread(target=_auto_close_worker, daemon=True, name="paper-auto-close")
    t.start()
    LOGGER.info(
        "Auto-close monitor started | Strategy: %s | TP +%.2f%% / SL -%.2f%% | Check every %ds",
        sm.active_strategy_name, sm.get_tp_pct(), sm.get_sl_pct(), sm.get_check_interval()
    )


# ── Server-side Autonomous Agent Scheduler ───────────────────────────────────
# Runs the full agent cycle on a configurable interval, completely independent
# of whether a browser tab is open. Controlled via /api/autonomous/auto.

try:
    from apscheduler.schedulers.background import BackgroundScheduler as _BGScheduler
    from apscheduler.triggers.interval import IntervalTrigger as _IntervalTrigger
    _HAVE_APScheduler = True
except ImportError:
    _HAVE_APScheduler = False

_agent_scheduler: "Optional[_BGScheduler]" = None  # type: ignore[name-defined]
_AGENT_SCHED_JOB_ID = "autonomous_agent_cycle"


def _run_agent_cycle_bg() -> None:
    """Background-safe agent cycle (no HTTP response object needed)."""
    cycle_ts = datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")
    try:
        msg = f"[AgentScheduler] ═══════ Server-triggered cycle starting @ {cycle_ts} ═══════"
        LOGGER.info(msg)
        _AGENT_LOGGER.info(msg)
        agent = AutonomousAgent()

        _AGENT_LOGGER.info("[AgentScheduler] Step 1 — CoinGecko preselect → OHLCV scan (no cache)")
        scan_result = _SE.scan(
            symbols=None, top_n=5, ai_enrich=True,
            chat_auth_fn=_chat_auth, chat_post_fn=_chat_post,
            normalize_model_fn=_normalize_model_name, workers=8,
            update_ui_cache=False,
        )
        signals = scan_result.get("signals", [])
        scanned = scan_result.get("scanned", 0)
        log_msg = f"[AgentScheduler] Step 1 done — scanned={scanned} pairs, signals={len(signals)} found"
        LOGGER.info(log_msg)
        _AGENT_LOGGER.info(log_msg)
        if not signals:
            warn = "[AgentScheduler] No tradeable signals this cycle — skipping AI decision step"
            LOGGER.warning(warn)
            _AGENT_LOGGER.warning(warn)
            return
        for sig in signals:
            _AGENT_LOGGER.info(
                "[AgentScheduler]   Signal: %s %s | conf=%.0f%% | score=%.1f",
                sig.get("pair"), sig.get("side"),
                sig.get("confidence", 0) * 100 if sig.get("confidence", 1) <= 1 else sig.get("confidence", 0),
                sig.get("score", 0),
            )

        _AGENT_LOGGER.info("[AgentScheduler] Step 2 — collecting market research for %d pairs",
                           len(signals))
        research = agent.research_market([s["pair"] for s in signals])
        _AGENT_LOGGER.info("[AgentScheduler] Step 2 done — research keys: %s",
                           ", ".join(research.keys()))

        _AGENT_LOGGER.info("[AgentScheduler] Step 3 — running AI decision + execution cycle")
        agent.run_cycle(
            signals=signals, research=research,
            chat_auth_fn=_chat_auth, chat_post_fn=_chat_post,
            normalize_model_fn=_normalize_model_name,
            paper_exec_fn=_exec_paper_trade_direct,
        )
        done_msg = "[AgentScheduler] ✓ Cycle complete"
        LOGGER.info(done_msg)
        _AGENT_LOGGER.info(done_msg)
    except Exception as exc:
        tb = _traceback.format_exc()
        err_msg = f"[AgentScheduler] ✗ Cycle FAILED: {type(exc).__name__}: {exc}"
        LOGGER.error(err_msg)
        _AGENT_LOGGER.error(err_msg)
        _AGENT_LOGGER.error("[AgentScheduler] Full traceback:\n%s", tb)


def _agent_scheduler_running() -> bool:
    return (
        _agent_scheduler is not None
        and _agent_scheduler.running
        and _agent_scheduler.get_job(_AGENT_SCHED_JOB_ID) is not None
    )


def _start_agent_scheduler(interval_minutes: int) -> None:
    global _agent_scheduler
    if not _HAVE_APScheduler:
        LOGGER.warning("[AgentScheduler] APScheduler not installed — cannot start server-side scheduler")
        return
    # Stop existing scheduler cleanly before starting a new one
    _stop_agent_scheduler()
    _agent_scheduler = _BGScheduler(timezone="UTC")
    _agent_scheduler.add_job(
        _run_agent_cycle_bg,
        _IntervalTrigger(minutes=interval_minutes),
        id=_AGENT_SCHED_JOB_ID,
        max_instances=1,
        coalesce=True,
        misfire_grace_time=120,
    )
    _agent_scheduler.start()
    start_msg = f"[AgentScheduler] Server-side scheduler started — every {interval_minutes} min"
    LOGGER.info(start_msg)
    _AGENT_LOGGER.info(start_msg)


def _stop_agent_scheduler() -> None:
    global _agent_scheduler
    if _agent_scheduler is not None and _agent_scheduler.running:
        try:
            _agent_scheduler.shutdown(wait=False)
        except Exception:
            pass
        _agent_scheduler = None
        msg = "[AgentScheduler] Server-side scheduler stopped"
        LOGGER.info(msg)
        _AGENT_LOGGER.info(msg)


@app.on_event("startup")
def _restore_agent_scheduler() -> None:
    """If agent auto was enabled before the server restarted, resume it.
    Uses the active strategy's cycle interval unless overridden in params.
    """
    params = AutonomousAgent.get_params()
    if params.get("server_auto_enabled"):
        # Try to get interval from strategy first, then fall back to params
        try:
            from ai_engine.strategy_manager import get_strategy_manager
            sm = get_strategy_manager()
            interval = sm.get_cycle_interval()
        except Exception:
            interval = int(params.get("auto_cycle_minutes", 30))
        
        msg = f"[AgentScheduler] Server restarted — restoring auto-cycle every {interval} min (from active strategy)"
        LOGGER.info(msg)
        _AGENT_LOGGER.info(msg)
        _start_agent_scheduler(interval)


@app.get("/api/paper/state")
def paper_state():
    """Return portfolio state instantly (no exchange call). Uses avg_price as estimated current price.
    Returns the same shape as /api/paper/portfolio so the UI can use one render path for both.
    """
    port = _load_paper()
    positions_out = []
    invested = 0.0
    net_exposure = 0.0  # signed (negative for shorts) for correct total
    for pair, pos in port["positions"].items():
        # Use avg_price as estimated current price when live price is unavailable
        is_short = pos["qty"] < 0
        cp = pos.get("avg_price", 0.0)
        cost = pos.get("total_cost", 0.0)
        value = pos["qty"] * cp
        entry = pos.get("entry_price", cp)
        invested += abs(cost)
        net_exposure += value     # signed
        tp_pct = pos.get("tp_pct", AUTO_TP_PCT)
        sl_pct = pos.get("sl_pct", AUTO_SL_PCT)
        # For shorts: TP is below entry, SL is above entry
        tp_price = round(entry * (1 - tp_pct / 100) if is_short else entry * (1 + tp_pct / 100), 8)
        sl_price = round(entry * (1 + sl_pct / 100) if is_short else entry * (1 - sl_pct / 100), 8)
        positions_out.append({
            "pair": pair, "qty": pos["qty"], "avg_price": cp,
            "entry_price": entry,
            "current_price": cp,  # estimated — same as avg_price
            "cost": cost, "value": value,
            "pnl": 0.0, "pnl_pct": 0.0,  # unknown without live price
            "side": "short" if is_short else "long",
            "tp_pct": tp_pct, "sl_pct": sl_pct,
            "tp_price": tp_price, "sl_price": sl_price,
            "opened_at": pos.get("opened_at"),
            "estimated": True,
        })
    total_est = port["cash"] + net_exposure  # correct for longs & shorts
    overall_pnl = total_est - port["initial_cash"]
    overall_pnl_pct = (overall_pnl / port["initial_cash"] * 100) if port["initial_cash"] else 0.0
    return {
        "cash": port["cash"], "initial_cash": port["initial_cash"],
        "invested": invested, "market_value": invested,  # estimated = cost exposure
        "total_value": total_est,
        "pnl": overall_pnl, "pnl_pct": overall_pnl_pct,
        "positions": positions_out, "trades": port["trades"][-50:],
        "live": False,  # flag: prices are estimated
    }


@app.get("/api/paper/portfolio")
def paper_portfolio():
    port = _load_paper()
    pairs = list(port["positions"].keys())
    prices: dict[str, float] = {}
    if pairs:
        try:
            ex = ccxt.coinbase({"enableRateLimit": True})
            ex.load_markets()
            for pair in pairs:
                try:
                    t = ex.fetch_ticker(pair)
                    prices[pair] = float(t.get("last") or 0) or port["positions"][pair]["avg_price"]
                except Exception:
                    prices[pair] = port["positions"].get(pair, {}).get("avg_price", 0.0)
        except Exception:
            pass  # exchange unreachable — avg_price fallback applied below

    positions_out = []
    invested = 0.0
    market_val = 0.0   # abs(value) for display
    net_exposure = 0.0 # signed: negative for shorts, used for total portfolio value
    live = bool(prices)  # True when at least one live price was fetched
    for pair, pos in port["positions"].items():
        # Fallback: use avg_price so PnL shows $0 rather than a false huge loss
        is_short = pos["qty"] < 0
        cp = prices.get(pair) or pos.get("avg_price", 0.0)
        value = pos["qty"] * cp   # negative for shorts
        cost = pos["total_cost"]  # negative for shorts
        pnl = value - cost        # works for both: short pnl = N*(entry-cp)
        pnl_pct = (pnl / abs(cost) * 100) if cost else 0.0
        invested += abs(cost)
        market_val += abs(value)
        net_exposure += value     # signed for correct total
        entry = pos.get("entry_price", pos["avg_price"])
        tp_pct = pos.get("tp_pct", AUTO_TP_PCT)
        sl_pct = pos.get("sl_pct", AUTO_SL_PCT)
        tp_price = round(entry * (1 - tp_pct / 100) if is_short else entry * (1 + tp_pct / 100), 8)
        sl_price = round(entry * (1 + sl_pct / 100) if is_short else entry * (1 - sl_pct / 100), 8)
        positions_out.append({
            "pair": pair, "qty": pos["qty"], "avg_price": pos["avg_price"],
            "entry_price": entry,
            "current_price": cp, "cost": cost, "value": value,
            "pnl": pnl, "pnl_pct": pnl_pct,
            "side": "short" if is_short else "long",
            "tp_pct": tp_pct, "sl_pct": sl_pct,
            "tp_price": tp_price, "sl_price": sl_price,
            "opened_at": pos.get("opened_at"),
        })

    total = port["cash"] + net_exposure  # correct for both longs & shorts
    overall_pnl = total - port["initial_cash"]
    overall_pnl_pct = (overall_pnl / port["initial_cash"] * 100) if port["initial_cash"] else 0.0
    return {
        "cash": port["cash"], "initial_cash": port["initial_cash"],
        "invested": invested, "market_value": market_val, "total_value": total,
        "pnl": overall_pnl, "pnl_pct": overall_pnl_pct,
        "positions": positions_out, "trades": port["trades"][-50:],
        "live": live,
    }


@app.post("/api/paper/order")
async def paper_order(request: Request):
    body = await request.json()
    pair = str(body.get("pair", "")).strip()
    side = str(body.get("side", "")).lower()
    amount_usd = float(body.get("amount_usd", 0) or 0)
    qty_req = float(body.get("qty", 0) or 0)

    if not pair or side not in ("buy", "sell"):
        return JSONResponse({"error": "pair and side (buy/sell) required"}, status_code=400)

    try:
        ex = ccxt.coinbase({"enableRateLimit": True})
        ex.load_markets()
        t = ex.fetch_ticker(pair)
        price = float(t.get("last") or 0)
        if not price:
            return JSONResponse({"error": "Could not fetch live price"}, status_code=400)
    except Exception as exc:
        return JSONResponse({"error": str(exc)}, status_code=400)

    port = _load_paper()
    close_meta: dict = {}
    trade_meta = _active_strategy_trade_meta()
    existing_meta_pos = port.get("positions", {}).get(pair)
    if existing_meta_pos:
        trade_meta = _active_strategy_trade_meta({
            "opened_at": existing_meta_pos.get("opened_at"),
            "strategy_profile": existing_meta_pos.get("strategy_profile"),
            "strategy_display_name": existing_meta_pos.get("strategy_display_name"),
            "strategy_family": existing_meta_pos.get("strategy_family"),
            "market_regime": existing_meta_pos.get("market_regime"),
            "signal_confidence": existing_meta_pos.get("signal_confidence"),
            "signal_score": existing_meta_pos.get("signal_score"),
            "rr_ratio": existing_meta_pos.get("rr_ratio"),
            "max_loss_pct": existing_meta_pos.get("max_loss_pct"),
            "size_note": existing_meta_pos.get("size_note"),
            "global_market_regime": existing_meta_pos.get("global_market_regime"),
        })

    if side == "buy":
        pos = port["positions"].get(pair)
        if pos and pos["qty"] < 0:
            # ── Cover an existing short ──
            short_qty = abs(pos["qty"])
            qty = min(qty_req if qty_req else (amount_usd / price if amount_usd else short_qty), short_qty)
            cost = qty * price
            if cost > port["cash"]:
                return JSONResponse(
                    {"error": f"Insufficient cash — have ${port['cash']:,.2f}, need ${cost:,.2f}"},
                    status_code=400,
                )
            _ep = pos.get("avg_price", price)
            _pnl_v = (_ep - price) * qty
            _pnl_pct_v = _pnl_v / (_ep * qty) * 100 if qty and _ep else 0
            close_meta = {"entry_price": round(_ep, 8), "pnl": round(_pnl_v, 4), "pnl_pct": round(_pnl_pct_v, 4)}
            port["cash"] -= cost
            pos["qty"] += qty          # less negative
            pos["total_cost"] += cost  # less negative
            if pos["qty"] >= -1e-10:
                del port["positions"][pair]
            else:
                port["positions"][pair] = pos
        else:
            # ── Regular long buy ──
            qty = qty_req if qty_req else (amount_usd / price)
            if qty <= 0:
                return JSONResponse({"error": "amount_usd or qty required"}, status_code=400)
            cost = qty * price
            if cost > port["cash"]:
                return JSONResponse(
                    {"error": f"Insufficient cash — have ${port['cash']:,.2f}, need ${cost:,.2f}"},
                    status_code=400,
                )
            port["cash"] -= cost
            pos = port["positions"].get(pair, {"qty": 0.0, "avg_price": price, "total_cost": 0.0})
            new_cost = pos["total_cost"] + cost
            new_qty = pos["qty"] + qty
            strategy_tp, strategy_sl = _resolve_trade_strategy_risk(trade_meta)
            pos.update({
                "qty": new_qty,
                "avg_price": new_cost / new_qty,
                "entry_price": pos.get("entry_price", price),
                "total_cost": new_cost,
                "tp_pct": pos.get("tp_pct", strategy_tp),
                "sl_pct": pos.get("sl_pct", strategy_sl),
                "opened_at": pos.get("opened_at", datetime.now(timezone.utc).isoformat()),
                "strategy_profile": pos.get("strategy_profile", trade_meta.get("strategy_profile")),
                "strategy_display_name": pos.get("strategy_display_name", trade_meta.get("strategy_display_name")),
                "strategy_family": pos.get("strategy_family", trade_meta.get("strategy_family")),
                "market_regime": pos.get("market_regime", trade_meta.get("market_regime")),
                "signal_confidence": pos.get("signal_confidence", trade_meta.get("signal_confidence")),
                "signal_score": pos.get("signal_score", trade_meta.get("signal_score")),
                "rr_ratio": pos.get("rr_ratio", trade_meta.get("rr_ratio")),
                "max_loss_pct": pos.get("max_loss_pct", trade_meta.get("max_loss_pct")),
                "size_note": pos.get("size_note", trade_meta.get("size_note")),
                "global_market_regime": pos.get("global_market_regime", trade_meta.get("global_market_regime")),
            })
            for k, v in _build_exit_plan(trade_meta, strategy_tp, strategy_sl).items():
                pos.setdefault(k, v)
            port["positions"][pair] = pos

    elif side == "sell":
        pos = port["positions"].get(pair)
        if pos and pos["qty"] > 0:
            # ── Close / reduce an existing long ──
            qty = min(qty_req if qty_req else pos["qty"], pos["qty"])
            cost_basis = (pos["total_cost"] / pos["qty"]) * qty
            proceeds = qty * price
            _ep = pos.get("avg_price", cost_basis / qty if qty else price)
            _pnl_v = proceeds - cost_basis
            _pnl_pct_v = _pnl_v / cost_basis * 100 if cost_basis else 0
            close_meta = {"entry_price": round(_ep, 8), "pnl": round(_pnl_v, 4), "pnl_pct": round(_pnl_pct_v, 4)}
            port["cash"] += proceeds
            pos["qty"] -= qty
            pos["total_cost"] -= cost_basis
            if pos["qty"] <= 1e-10:
                del port["positions"][pair]
            else:
                port["positions"][pair] = pos
        else:
            # ── Open a short position (sell without owning) ──
            qty = qty_req if qty_req else (amount_usd / price)
            if qty <= 0:
                return JSONResponse({"error": "amount_usd or qty required"}, status_code=400)
            proceeds = qty * price
            port["cash"] += proceeds   # receive cash upfront
            existing = port["positions"].get(pair)
            if existing and existing["qty"] < 0:
                # Add to existing short
                new_qty  = existing["qty"] - qty
                new_cost = existing["total_cost"] - proceeds
                existing.update({
                    "qty": new_qty,
                    "avg_price": abs(new_cost / new_qty),
                    "total_cost": new_cost,
                    "entry_price": existing.get("entry_price", price),
                    "strategy_profile": existing.get("strategy_profile", trade_meta.get("strategy_profile")),
                    "strategy_display_name": existing.get("strategy_display_name", trade_meta.get("strategy_display_name")),
                    "strategy_family": existing.get("strategy_family", trade_meta.get("strategy_family")),
                    "market_regime": existing.get("market_regime", trade_meta.get("market_regime")),
                    "signal_confidence": existing.get("signal_confidence", trade_meta.get("signal_confidence")),
                    "signal_score": existing.get("signal_score", trade_meta.get("signal_score")),
                    "rr_ratio": existing.get("rr_ratio", trade_meta.get("rr_ratio")),
                    "max_loss_pct": existing.get("max_loss_pct", trade_meta.get("max_loss_pct")),
                    "size_note": existing.get("size_note", trade_meta.get("size_note")),
                    "global_market_regime": existing.get("global_market_regime", trade_meta.get("global_market_regime")),
                })
                for k, v in _build_exit_plan(trade_meta, existing.get("tp_pct", AUTO_TP_PCT), existing.get("sl_pct", AUTO_SL_PCT)).items():
                    existing.setdefault(k, v)
                port["positions"][pair] = existing
            else:
                strategy_tp, strategy_sl = _resolve_trade_strategy_risk(trade_meta)
                port["positions"][pair] = {
                    "qty": -qty, "avg_price": price, "entry_price": price,
                    "total_cost": -proceeds,
                    "tp_pct": strategy_tp, "sl_pct": strategy_sl,
                    "opened_at": datetime.now(timezone.utc).isoformat(),
                    "strategy_profile": trade_meta.get("strategy_profile"),
                    "strategy_display_name": trade_meta.get("strategy_display_name"),
                    "strategy_family": trade_meta.get("strategy_family"),
                    "market_regime": trade_meta.get("market_regime"),
                    "signal_confidence": trade_meta.get("signal_confidence"),
                    "signal_score": trade_meta.get("signal_score"),
                    "rr_ratio": trade_meta.get("rr_ratio"),
                    "max_loss_pct": trade_meta.get("max_loss_pct"),
                    "size_note": trade_meta.get("size_note"),
                    "global_market_regime": trade_meta.get("global_market_regime"),
                    **_build_exit_plan(trade_meta, strategy_tp, strategy_sl),
                }

    trade = {
        "id": str(uuid.uuid4())[:8],
        "timestamp": datetime.now(timezone.utc).isoformat(),
        "pair": pair, "side": side,
        "qty": qty, "price": price, "value": qty * price,
        **trade_meta,
        **close_meta,
    }
    port["trades"].append(trade)
    _save_paper(port)
    return {"ok": True, "trade": trade, "cash": port["cash"]}


@app.post("/api/paper/reset")
def paper_reset():
    data = {"cash": PAPER_INITIAL_CASH, "initial_cash": PAPER_INITIAL_CASH, "positions": {}, "trades": []}
    _save_paper(data)
    return {"ok": True}


# ─── Backtesting ──────────────────────────────────────────────────────────────
def _sma(values: list, period: int) -> list:
    out = []
    for i in range(len(values)):
        out.append(sum(values[i - period + 1:i + 1]) / period if i >= period - 1 else None)
    return out


# ── Indicator helpers — thin wrappers delegating to signal_engine ──────────
# Kept as module-level functions so backtesting code (_sma, _rsi, _macd,
# _bollinger, _ema) and any other internal callers continue to work.

def _ema(values: list, period: int) -> list:
    return _SE._ema(values, period)


def _sma(values: list, period: int) -> list:
    return _SE._sma(values, period)


def _rsi(values: list, period: int = 14) -> list:
    return _SE._rsi(values, period)


def _macd(values: list, fast: int = 12, slow: int = 26, signal: int = 9):
    return _SE._macd(values, fast, slow, signal)


def _bollinger(values: list, period: int = 20, mult: float = 2.0):
    return _SE._bollinger(values, period, mult)


@app.post("/api/backtest")
async def run_backtest(request: Request):
    body = await request.json()
    pair = str(body.get("pair", "BTC/USD"))
    timeframe = str(body.get("timeframe", "1h"))
    limit = min(int(body.get("limit", 200)), 1000)
    strategy = str(body.get("strategy", "SMA_CROSS"))
    initial_cash = float(body.get("initial_cash", 10_000))
    fast = int(body.get("fast_period", 10))
    slow = int(body.get("slow_period", 30))
    rsi_period = int(body.get("rsi_period", 14))
    rsi_low = float(body.get("rsi_low", 30))
    rsi_high = float(body.get("rsi_high", 70))
    bb_period = int(body.get("bb_period", 20))

    try:
        ex = ccxt.coinbase({"enableRateLimit": True})
        ex.load_markets()
        ohlcv = ex.fetch_ohlcv(pair, timeframe=timeframe, limit=limit)
    except Exception as exc:
        return JSONResponse({"error": str(exc)}, status_code=400)

    if not ohlcv or len(ohlcv) < 30:
        return JSONResponse({"error": "Insufficient historical data"}, status_code=400)

    times = [c[0] for c in ohlcv]
    closes = [float(c[4]) for c in ohlcv]
    n = len(closes)
    signals = [0] * n  # 1=buy, -1=sell

    if strategy == "SMA_CROSS":
        fs = _sma(closes, fast)
        ss = _sma(closes, slow)
        for i in range(1, n):
            if None in (fs[i], ss[i], fs[i - 1], ss[i - 1]):
                continue
            if fs[i - 1] < ss[i - 1] and fs[i] >= ss[i]:
                signals[i] = 1
            elif fs[i - 1] > ss[i - 1] and fs[i] <= ss[i]:
                signals[i] = -1

    elif strategy == "RSI":
        rv = _rsi(closes, rsi_period)
        in_pos = False
        for i in range(1, n):
            if rv[i] is None:
                continue
            if not in_pos and rv[i] < rsi_low:
                signals[i] = 1; in_pos = True
            elif in_pos and rv[i] > rsi_high:
                signals[i] = -1; in_pos = False

    elif strategy == "MACD":
        ml, sl_line, hist = _macd(closes)
        for i in range(1, n):
            if hist[i] is None or hist[i - 1] is None:
                continue
            if hist[i - 1] < 0 and hist[i] >= 0:
                signals[i] = 1
            elif hist[i - 1] > 0 and hist[i] <= 0:
                signals[i] = -1

    elif strategy == "BB":
        upper, _, lower = _bollinger(closes, bb_period)
        in_pos = False
        for i in range(1, n):
            if lower[i] is None:
                continue
            if not in_pos and closes[i] <= lower[i]:
                signals[i] = 1; in_pos = True
            elif in_pos and closes[i] >= upper[i]:
                signals[i] = -1; in_pos = False

    # Simulate
    cash = initial_cash
    qty = 0.0
    trades: list = []
    equity_curve: list = []
    last_buy_value = 0.0

    for i, price in enumerate(closes):
        equity = cash + qty * price
        equity_curve.append({"time": int(times[i] / 1000), "value": round(equity, 2)})
        if signals[i] == 1 and cash > price * 0.001:
            q = (cash * 0.99) / price
            cost = q * price
            cash -= cost; qty += q; last_buy_value = cost
            trades.append({
                "time": int(times[i] / 1000), "type": "BUY",
                "price": round(price, 6), "qty": round(q, 6),
                "value": round(cost, 2), "equity": round(cash + qty * price, 2), "pnl": None,
            })
        elif signals[i] == -1 and qty > 0:
            proceeds = qty * price
            pnl = proceeds - last_buy_value
            cash += proceeds
            trades.append({
                "time": int(times[i] / 1000), "type": "SELL",
                "price": round(price, 6), "qty": round(qty, 6),
                "value": round(proceeds, 2), "equity": round(cash, 2),
                "pnl": round(pnl, 2),
            })
            qty = 0.0; last_buy_value = 0.0

    final_equity = cash + qty * closes[-1]
    total_return = (final_equity - initial_cash) / initial_cash * 100
    sells = [t for t in trades if t["type"] == "SELL"]
    wins = sum(1 for t in sells if (t.get("pnl") or 0) > 0)
    win_rate = (wins / len(sells) * 100) if sells else 0.0
    peak = initial_cash; max_dd = 0.0
    for e in equity_curve:
        if e["value"] > peak:
            peak = e["value"]
        dd = (peak - e["value"]) / peak * 100
        if dd > max_dd:
            max_dd = dd

    return {
        "metrics": {
            "pair": pair, "timeframe": timeframe, "strategy": strategy,
            "candles": n, "total_trades": len(trades),
            "buy_count": len(trades) - len(sells), "sell_count": len(sells),
            "win_rate_pct": round(win_rate, 1),
            "total_return_pct": round(total_return, 2),
            "final_equity": round(final_equity, 2),
            "max_drawdown_pct": round(max_dd, 2),
        },
        "equity_curve": equity_curve,
        "trades": trades[-100:],
    }


# ─── Advanced Signal Scanner ──────────────────────────────────────────────────


# Remaining indicator helpers — delegates to signal_engine

def _atr(ohlcv: list, period: int = 14) -> list:
    return _SE._atr(ohlcv, period)

def _stoch_rsi(closes: list, rsi_period: int = 14, stoch_period: int = 14) -> list:
    return _SE._stoch_rsi(closes, rsi_period, stoch_period)

def _adx_approx(ohlcv: list, period: int = 14) -> float:
    return _SE._adx_approx(ohlcv, period)

def _volume_trend(volumes: list, period: int = 20) -> float:
    return _SE._volume_trend(volumes, period)

def _find_support_resistance(closes: list, window: int = 20) -> tuple[float, float]:
    return _SE._find_support_resistance(closes, window)

def _classify_market(closes: list, ema_fast: list, ema_slow: list, adx: float) -> str:
    return _SE._classify_market(closes, ema_fast, ema_slow, adx)

def _news_sentiment_score(pair: str) -> tuple[str, int]:
    return _SE._news_sentiment_score(pair)


def _generate_signal(pair: str, ohlcv_1h: list, ohlcv_4h: list) -> dict | None:
    """Thin wrapper — delegates to signal_engine.generate_single (canonical)."""
    return _SE.generate_single(pair, ohlcv_1h, ohlcv_4h)  # noqa


def _ai_enrich_signals(signals: list[dict]) -> list[dict]:
    """Thin wrapper — delegates to signal_engine.ai_enrich_signals."""
    return _SE.ai_enrich_signals(signals, _chat_auth, _chat_post, _normalize_model_name)


@app.get("/api/signals/scan")
def signals_scan(pairs: Optional[str] = None):
    """
    Comprehensive multi-indicator signal scanner — delegates to SignalEngine.
    Fetches all configured pairs, runs 10+ indicator confluence analysis,
    and returns actionable buy/sell signals with full trade setups.

    We also persist every scan to disk (`user_data/signals.json`) so the UI
    can show the last result even after the server restarts or the browser
    refreshes.  The scheduler/strategy generator already writes the same
    file, but the manual scan button used by the dashboard didn't previously
    update it.
    """
    explicit_syms: list[str] | None = None
    if pairs:
        explicit_syms = [p.strip() for p in pairs.split(",") if p.strip()]

    LOGGER.info("[Signal Scanner] AI Scan started — pairs=%s", explicit_syms or "all configured")
    result = _SE.scan(
        symbols=explicit_syms,
        top_n=3,
        ai_enrich=True,
        chat_auth_fn=_chat_auth,
        chat_post_fn=_chat_post,
        normalize_model_fn=_normalize_model_name,
        workers=8,
    )
    result["market_regime"] = _get_market_regime_snapshot()
    scanned = result.get("scanned", 0)
    sig_count = len(result.get("signals", []))
    LOGGER.info(
        "[Signal Scanner] AI Scan complete — scanned=%d pairs, signals=%d setups found",
        scanned, sig_count,
    )
    for sig in result.get("signals", []):
        LOGGER.info(
            "[Signal Scanner]   %s %s | conf=%.0f%% | score=%.1f | %s",
            sig.get("side", "?"), sig.get("pair", "?"),
            sig.get("confidence", 0), sig.get("signal_score", 0),
            sig.get("ai_verdict", sig.get("reason", "")),
        )
    # persist copy to disk for later retrieval
    try:
        write_json(SIGNALS_FILE, result)
    except Exception:
        LOGGER.exception("Failed to write signals cache to %s", SIGNALS_FILE)
    return result


@app.get("/api/signals/latest")
def signals_latest():
    """Return the most recent cached scan result (no re-scan). Instant response.

    In normal operation the in‑memory ``_SE.LAST_SCAN`` holds the data, but
    that cache is lost when the server process restarts (e.g. during
    development hot-reload).  To make the dashboard resilient we fall back to
    reading the persisted JSON file.
    """
    if _SE.LAST_SCAN:
        return _SE.LAST_SCAN
    # fallback to disk -- signals.json is written by strategy_generator and now
    # also by the UI scan endpoint.
    data = read_json(SIGNALS_FILE, default={
        "signals": [],
        "scanned": 0,
        "generated_at": None,
    })
    # keep the in-memory cache updated for future calls
    if isinstance(data, dict) and data:
        _SE.LAST_SCAN = data
    return data


# ─── /api/pairs ─────────────────────────────────────────────────────────────
@app.get("/api/pairs")
def get_pairs():
    """Return the full scannable pair list for dropdowns.
    Derived from signal_engine.PRIORITY_BASES (all USD + USDT variants),
    merged with whatever is in pairlist.json.
    """
    # Build from canonical engine list — USD first, then USDT for high-volume alts
    _USDT_ALTS = {"SHIB", "BONK", "PEPE", "FLOKI", "WIF", "TON", "TRX"}
    engine_pairs: list[str] = []
    for base in sorted(_SE.PRIORITY_BASES):
        engine_pairs.append(f"{base}/USD")
        if base in _USDT_ALTS:
            engine_pairs.append(f"{base}/USDT")

    # Merge with pairlist.json (user pairs first)
    try:
        pl = json.loads((BASE_DIR / "user_data" / "pairlist.json").read_text())
        extra = pl.get("pairs", pl.get("pair_whitelist", []))
        merged = list(dict.fromkeys(extra + engine_pairs))
    except Exception:
        merged = engine_pairs
    return {"pairs": merged}


# ─── /api/logs/tail ─────────────────────────────────────────────────────────
_LOG_FILES = {
    "ai_engine":      BASE_DIR / "logs" / "ai_engine.log",
    "agent_activity": BASE_DIR / "logs" / "agent_activity.log",
    "ai_decisions":   BASE_DIR / "logs" / "agent_decisions.jsonl",
    "freqtrade":      BASE_DIR / "logs" / "freqtrade.log",
}

@app.get("/api/logs/tail")
def logs_tail(source: str = "ai_engine", lines: int = 80):
    """Return the last N lines of the requested log file."""
    path = _LOG_FILES.get(source)
    if not path or not path.exists():
        return {"lines": [], "source": source, "error": "Log file not found"}
    try:
        all_lines = path.read_text(errors="replace").splitlines()
        tail = all_lines[-lines:] if len(all_lines) > lines else all_lines
        return {"lines": tail, "source": source, "total": len(all_lines)}
    except Exception as exc:
        return {"lines": [], "source": source, "error": str(exc)}


class _SignalAnalyzeReq(BaseModel):
    signal: dict


def _heuristic_signal_analysis(sig: dict) -> dict:
    """Rule-based analysis when no AI model is reachable."""
    side = sig.get("side", "BUY")
    conf = sig.get("confidence", 0)
    rr   = sig.get("rr_ratio", 0)
    adx  = sig.get("adx", 0)
    vol  = sig.get("volume_ratio", 1)
    news = sig.get("news_sentiment", "NEUTRAL")
    regime = sig.get("market_regime", "NEUTRAL")
    score  = sig.get("signal_score", 0)
    pair   = sig.get("pair", "")
    tp2pct = sig.get("max_gain_tp2_pct", 0)
    slpct  = sig.get("max_loss_pct", 0)

    # Verdict logic
    if side == "BUY":
        if conf >= 70 and rr >= 1.5: verdict = "STRONG BUY"
        elif conf >= 55 and rr >= 1.0: verdict = "BUY"
        elif conf >= 40: verdict = "WEAK BUY"
        else: verdict = "HOLD"
    else:
        if conf >= 70 and rr >= 1.5: verdict = "STRONG SELL"
        elif conf >= 55 and rr >= 1.0: verdict = "SELL"
        elif conf >= 40: verdict = "WEAK SELL"
        else: verdict = "HOLD"

    trend_desc = {
        "UPTREND": "bullish structure with higher highs/lows",
        "DOWNTREND": "bearish structure with lower highs/lows",
        "RANGING": "sideways/ranging price action",
    }.get(regime, "mixed price action")

    analysis = (
        f"{pair} is showing {trend_desc} on the 1h chart. "
        f"The {side} setup has a signal score of {score:.1f} with {conf}% confidence, "
        f"suggesting {'a moderately' if conf < 60 else 'a well'}-confirmed setup. "
        f"R:R of {rr:.2f}× offers {'solid' if rr >= 1.2 else 'modest'} reward relative to risk."
    )
    volume_note = "above-average volume confirms the move" if vol >= 1.3 else (
        "low volume is a concern — watch for confirmation" if vol < 0.7 else "volume is neutral"
    )
    adx_note = f"ADX {adx:.0f} indicates {'strong' if adx > 30 else 'moderate' if adx > 20 else 'weak'} trend strength."
    risks = (
        f"Max downside is {slpct:.2f}% to stop loss — enforce it strictly. "
        f"{adx_note} {volume_note.capitalize()}. "
        f"News sentiment is {news.lower()}, {'which supports the trade.' if (news=='POSITIVE' and side=='BUY') or (news=='NEGATIVE' and side=='SELL') else 'watch for macro surprises.'}"
    )
    tips = (
        f"Enter within the defined entry zone. Scale out 50% at TP1 to lock in gains, "
        f"then trail stop to breakeven for the TP2 target (+{tp2pct:.2f}%). "
        f"Do not risk more than 1-2% of portfolio on this trade."
    )
    return {"analysis": analysis, "risks": risks, "execution_tips": tips, "verdict": verdict}


@app.post("/api/ai/analyze-signal")
def ai_analyze_signal(req: _SignalAnalyzeReq):
    """
    Deep AI analysis of a single signal. Uses the same Copilot endpoint as Chat.
    Falls back to smart heuristics if no AI model is reachable.
    """
    sig = req.signal
    try:
        auth = _chat_auth()
        if auth:
            provider, token = auth
            model = _normalize_model_name(provider, "gpt-4o")
            system_prompt = (
                "You are a professional crypto trading analyst. Analyse the given signal deeply. "
                "Respond ONLY with strict JSON: "
                '{"analysis": "...", "risks": "...", "execution_tips": "...", "verdict": "STRONG BUY|BUY|WEAK BUY|WEAK SELL|SELL|STRONG SELL|HOLD"}'
                " — 2-4 sentences per field. No markdown, no prose outside the JSON."
            )
            user_payload = {
                "pair": sig.get("pair"),
                "side": sig.get("side"),
                "strategy": sig.get("strategy"),
                "market_regime": sig.get("market_regime"),
                "indicators_fired": sig.get("indicators"),
                "signal_reasons": sig.get("reasons"),
                "score": sig.get("signal_score"),
                "confidence": sig.get("confidence"),
                "rr_ratio": sig.get("rr_ratio"),
                "hold_time": sig.get("hold_time"),
                "atr_pct": sig.get("atr_pct"),
                "adx": sig.get("adx"),
                "volume_ratio": sig.get("volume_ratio"),
                "news_sentiment": sig.get("news_sentiment"),
                "entry_zone": [sig.get("entry_low"), sig.get("entry_high")],
                "tp1": sig.get("tp1"),
                "tp2": sig.get("tp2"),
                "stop_loss": sig.get("stop_loss"),
                "max_gain_tp2_pct": sig.get("max_gain_tp2_pct"),
                "max_loss_pct": sig.get("max_loss_pct"),
            }
            resp = _chat_post(provider, token, {
                "model": model,
                "messages": [
                    {"role": "system", "content": system_prompt},
                    {"role": "user", "content": json.dumps(user_payload)},
                ],
                "temperature": 0.1,
                "max_tokens": 500,
            }, stream=False, timeout=30)
            if resp.status_code < 300:
                raw_content = resp.json()["choices"][0]["message"]["content"]
                try:
                    result = json.loads(raw_content)
                except Exception:
                    import re as _re
                    m = _re.search(r'\{.*\}', raw_content, _re.DOTALL)
                    result = json.loads(m.group(0)) if m else None
                if result and isinstance(result, dict) and result.get("analysis") and not str(result.get("analysis", "")).startswith("AI analysis failed"):
                    result["source"] = "ai"
                    return result
    except Exception:
        pass  # Fall through to heuristic

    # Smart heuristic fallback — always returns a useful analysis
    result = _heuristic_signal_analysis(sig)
    result["source"] = "heuristic"
    return result


# ─── Autonomous Agent ─────────────────────────────────────────────────────────

def _exec_paper_trade_direct(
    pair: str,
    side: str,
    amount_usd: float,
    trade_meta: Optional[dict] = None,
) -> dict:
    """Internal paper trade executor used by the autonomous agent.

    Enforces a min_hold_minutes guard: if the agent tries to close a position
    that was opened less than min_hold_minutes ago, the close is skipped and
    TP/SL auto-close is left to handle the exit. This prevents rapid churn
    where back-to-back agent cycles open then immediately close for tiny P&L.
    """
    try:
        ex = ccxt.coinbase({"enableRateLimit": True})
        ex.load_markets()
        t = ex.fetch_ticker(pair)
        price = float(t.get("last") or 0)
        if not price:
            return {"ok": False, "error": "Could not fetch live price"}
    except Exception as exc:
        return {"ok": False, "error": str(exc)}

    # ── Load min hold period from agent params ──────────────────────────────
    try:
        from ai_engine.autonomous_agent import _load_params as _agent_params
        _ap = _agent_params()
        min_hold_minutes = float(_ap.get("min_hold_minutes", 120))
    except Exception:
        min_hold_minutes = 120.0

    port = _load_paper()
    side_l = side.lower()
    close_meta: dict = {}
    trade_meta = _active_strategy_trade_meta(trade_meta)

    # ── Prevent duplicate positions ─────────────────────────────────────────
    # Check if we already have an open position in the same direction
    existing_pos = port["positions"].get(pair)
    if existing_pos:
        trade_meta = _active_strategy_trade_meta({
            "opened_at": existing_pos.get("opened_at"),
            "strategy_profile": existing_pos.get("strategy_profile"),
            "strategy_display_name": existing_pos.get("strategy_display_name"),
            "strategy_family": existing_pos.get("strategy_family"),
            "market_regime": existing_pos.get("market_regime"),
            "signal_confidence": existing_pos.get("signal_confidence"),
            "signal_score": existing_pos.get("signal_score"),
            "rr_ratio": existing_pos.get("rr_ratio"),
            "max_loss_pct": existing_pos.get("max_loss_pct"),
            "size_note": existing_pos.get("size_note"),
            "global_market_regime": existing_pos.get("global_market_regime"),
            **(trade_meta or {}),
        })
    if existing_pos:
        existing_qty = existing_pos.get("qty", 0)
        # BUY: Don't open a new long if we already have a long position
        if side_l == "buy" and existing_qty > 0:
            return {
                "ok": False,
                "skipped": True,
                "error": f"Position already open for {pair} (long {existing_qty:.6f} units) — skipping duplicate trade",
            }
        # SELL: Don't open a new short if we already have a short position
        elif side_l == "sell" and existing_qty < 0:
            return {
                "ok": False,
                "skipped": True,
                "error": f"Position already open for {pair} (short {abs(existing_qty):.6f} units) — skipping duplicate trade",
            }

    if side_l == "buy":
        pos = port["positions"].get(pair)
        if pos and pos["qty"] < 0:
            # Cover short — respect min hold guard
            opened_at = pos.get("opened_at")
            if opened_at and min_hold_minutes > 0:
                try:
                    age_mins = (datetime.now(timezone.utc) - datetime.fromisoformat(opened_at)).total_seconds() / 60
                    if age_mins < min_hold_minutes:
                        return {
                            "ok": False,
                            "skipped": True,
                            "error": f"Min hold not reached ({age_mins:.0f}/{min_hold_minutes:.0f} min) — TP/SL will handle exit for {pair}",
                        }
                except Exception:
                    pass
            short_qty = abs(pos["qty"])
            qty = min(amount_usd / price, short_qty)
            cost = qty * price
            if cost > port["cash"]:
                return {"ok": False, "error": f"Insufficient cash — have ${port['cash']:,.2f}, need ${cost:,.2f}"}
            _ep = pos.get("avg_price", price)
            _pnl_v = (_ep - price) * qty
            _pnl_pct_v = _pnl_v / (_ep * qty) * 100 if (qty and _ep) else 0
            close_meta = {"entry_price": round(_ep, 8), "pnl": round(_pnl_v, 4), "pnl_pct": round(_pnl_pct_v, 4)}
            port["cash"] -= cost
            pos["qty"] += qty
            pos["total_cost"] += cost
            if pos["qty"] >= -1e-10:
                del port["positions"][pair]
            else:
                port["positions"][pair] = pos
        else:
            qty = amount_usd / price
            cost = qty * price
            if cost > port["cash"]:
                return {"ok": False, "error": f"Insufficient cash — have ${port['cash']:,.2f}, need ${cost:,.2f}"}
            port["cash"] -= cost
            pos = port["positions"].get(pair, {"qty": 0.0, "avg_price": price, "total_cost": 0.0})
            new_cost = pos["total_cost"] + cost
            new_qty  = pos["qty"] + qty
            strategy_tp, strategy_sl = _resolve_trade_strategy_risk(trade_meta)
            pos.update({
                "qty": new_qty, "avg_price": new_cost / new_qty, "total_cost": new_cost,
                "entry_price": pos.get("entry_price", price),
                "tp_pct": pos.get("tp_pct", strategy_tp),
                "sl_pct": pos.get("sl_pct", strategy_sl),
                "opened_at": pos.get("opened_at", datetime.now(timezone.utc).isoformat()),
                "strategy_profile": pos.get("strategy_profile", trade_meta.get("strategy_profile")),
                "strategy_display_name": pos.get("strategy_display_name", trade_meta.get("strategy_display_name")),
                "strategy_family": pos.get("strategy_family", trade_meta.get("strategy_family")),
                "market_regime": pos.get("market_regime", trade_meta.get("market_regime")),
                "signal_confidence": pos.get("signal_confidence", trade_meta.get("signal_confidence")),
                "signal_score": pos.get("signal_score", trade_meta.get("signal_score")),
                "rr_ratio": pos.get("rr_ratio", trade_meta.get("rr_ratio")),
                "max_loss_pct": pos.get("max_loss_pct", trade_meta.get("max_loss_pct")),
                "size_note": pos.get("size_note", trade_meta.get("size_note")),
                "global_market_regime": pos.get("global_market_regime", trade_meta.get("global_market_regime")),
            })
            for k, v in _build_exit_plan(trade_meta, strategy_tp, strategy_sl).items():
                pos.setdefault(k, v)
            port["positions"][pair] = pos

    elif side_l == "sell":
        pos = port["positions"].get(pair)
        if pos and pos["qty"] > 0:
            # Close long — respect min hold guard
            opened_at = pos.get("opened_at")
            if opened_at and min_hold_minutes > 0:
                try:
                    age_mins = (datetime.now(timezone.utc) - datetime.fromisoformat(opened_at)).total_seconds() / 60
                    if age_mins < min_hold_minutes:
                        return {
                            "ok": False,
                            "skipped": True,
                            "error": f"Min hold not reached ({age_mins:.0f}/{min_hold_minutes:.0f} min) — TP/SL will handle exit for {pair}",
                        }
                except Exception:
                    pass
            qty = pos["qty"]
            cost_basis = pos["total_cost"]
            proceeds = qty * price
            _ep = pos.get("avg_price", cost_basis / qty if qty else price)
            _pnl_v = proceeds - cost_basis
            _pnl_pct_v = _pnl_v / abs(cost_basis) * 100 if abs(cost_basis) else 0
            close_meta = {"entry_price": round(_ep, 8), "pnl": round(_pnl_v, 4), "pnl_pct": round(_pnl_pct_v, 4)}
            port["cash"] += proceeds
            del port["positions"][pair]
        else:
            # Open short
            qty = amount_usd / price
            proceeds = qty * price
            port["cash"] += proceeds
            existing = port["positions"].get(pair)
            if existing and existing["qty"] < 0:
                new_qty  = existing["qty"] - qty
                new_cost = existing["total_cost"] - proceeds
                existing.update({
                    "qty": new_qty,
                    "avg_price": abs(new_cost / new_qty),
                    "total_cost": new_cost,
                    "entry_price": existing.get("entry_price", price),
                    "strategy_profile": existing.get("strategy_profile", trade_meta.get("strategy_profile")),
                    "strategy_display_name": existing.get("strategy_display_name", trade_meta.get("strategy_display_name")),
                    "strategy_family": existing.get("strategy_family", trade_meta.get("strategy_family")),
                    "market_regime": existing.get("market_regime", trade_meta.get("market_regime")),
                    "signal_confidence": existing.get("signal_confidence", trade_meta.get("signal_confidence")),
                    "signal_score": existing.get("signal_score", trade_meta.get("signal_score")),
                    "rr_ratio": existing.get("rr_ratio", trade_meta.get("rr_ratio")),
                    "max_loss_pct": existing.get("max_loss_pct", trade_meta.get("max_loss_pct")),
                    "size_note": existing.get("size_note", trade_meta.get("size_note")),
                    "global_market_regime": existing.get("global_market_regime", trade_meta.get("global_market_regime")),
                })
                for k, v in _build_exit_plan(trade_meta, existing.get("tp_pct", AUTO_TP_PCT), existing.get("sl_pct", AUTO_SL_PCT)).items():
                    existing.setdefault(k, v)
                port["positions"][pair] = existing
            else:
                strategy_tp, strategy_sl = _resolve_trade_strategy_risk(trade_meta)
                port["positions"][pair] = {
                    "qty": -qty, "avg_price": price, "entry_price": price,
                    "total_cost": -proceeds,
                    "tp_pct": strategy_tp, "sl_pct": strategy_sl,
                    "opened_at": datetime.now(timezone.utc).isoformat(),
                    "strategy_profile": trade_meta.get("strategy_profile"),
                    "strategy_display_name": trade_meta.get("strategy_display_name"),
                    "strategy_family": trade_meta.get("strategy_family"),
                    "market_regime": trade_meta.get("market_regime"),
                    "signal_confidence": trade_meta.get("signal_confidence"),
                    "signal_score": trade_meta.get("signal_score"),
                    "rr_ratio": trade_meta.get("rr_ratio"),
                    "max_loss_pct": trade_meta.get("max_loss_pct"),
                    "size_note": trade_meta.get("size_note"),
                    "global_market_regime": trade_meta.get("global_market_regime"),
                    **_build_exit_plan(trade_meta, strategy_tp, strategy_sl),
                }

    else:
        return {"ok": False, "error": f"Invalid side: {side}"}

    trade = {
        "id": str(uuid.uuid4())[:8],
        "timestamp": datetime.now(timezone.utc).isoformat(),
        "pair": pair, "side": side_l,
        "qty": qty, "price": price, "value": qty * price,
        "source": "autonomous_agent",
        **trade_meta,
        **close_meta,
    }
    port["trades"].append(trade)
    _save_paper(port)
    return {"ok": True, "trade": trade, "cash": port["cash"]}


@app.get("/api/autonomous/status")
def autonomous_status():
    """Current autonomous agent status and last cycle summary."""
    state = AutonomousAgent.load_state()
    params = AutonomousAgent.get_params()
    last = state.get("last_cycle", {})
    return {
        "params": params,
        "last_cycle": {
            "cycle_id": last.get("cycle_id"),
            "status": last.get("status"),
            "started_at": last.get("started_at"),
            "ended_at": last.get("ended_at"),
            "summary": last.get("summary"),
            "signals_received": last.get("signals_received", 0),
            "decisions_count": len(last.get("decisions", [])),
            "executions_count": len(last.get("executions", [])),
            "errors": last.get("errors", []),
        } if last else None,
        "updated_at": state.get("updated_at"),
    }


@app.post("/api/autonomous/run")
def autonomous_run():
    """
    Trigger a full autonomous agent cycle:
      1. Scan all coins for signals
      2. Conduct live market research (news + prices + macro)
      3. AI makes independent BUY/SELL/HOLD decisions
      4. Execute approved paper trades
      5. Log complete decision trace
    """
    cycle_ts = datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")
    try:
        agent = AutonomousAgent()

        # Step 1: Scan
        hdr = f"[Agent Run] ═══════ Manual cycle @ {cycle_ts} ═══════"
        LOGGER.info(hdr)
        _AGENT_LOGGER.info(hdr)
        LOGGER.info("[Agent Run] Step 1 — fresh OHLCV scan for all pairs (no cache used)")
        _AGENT_LOGGER.info("[Agent Run] Step 1 — fresh OHLCV scan for all pairs (no cache used)")
        scan_result = _SE.scan(
            symbols=None,
            top_n=5,
            ai_enrich=True,
            chat_auth_fn=_chat_auth,
            chat_post_fn=_chat_post,
            normalize_model_fn=_normalize_model_name,
            workers=8,
            update_ui_cache=False,
        )
        signals: list[dict] = scan_result.get("signals", [])
        scanned: int        = scan_result.get("scanned", 0)
        step1_msg = f"[Agent Run] Step 1 done — scanned={scanned} pairs, signals={len(signals)} found"
        LOGGER.info(step1_msg)
        _AGENT_LOGGER.info(step1_msg)
        if not signals:
            reason = scan_result.get("error", "no signals found")
            warn_msg = f"[Agent Run] No tradeable signals: {reason}"
            LOGGER.warning(warn_msg)
            _AGENT_LOGGER.warning(warn_msg)
            return {
                "status": "no_signals",
                "summary": f"Scanned {scanned} pairs — no tradeable signals found.",
                "scanned": scanned,
                "decisions": [],
                "executions": [],
            }
        for sig in signals:
            _AGENT_LOGGER.info(
                "[Agent Run]   Signal: %s %s | conf=%.0f%% | score=%.1f",
                sig.get("pair"), sig.get("side"),
                sig.get("confidence", 0) * 100 if sig.get("confidence", 1) <= 1 else sig.get("confidence", 0),
                sig.get("score", 0),
            )

        # Step 2: Market research
        LOGGER.info("[Agent Run] Step 2 — market research for %d pairs", len(signals))
        _AGENT_LOGGER.info("[Agent Run] Step 2 — market research for %d pairs", len(signals))
        research = agent.research_market([s["pair"] for s in signals])
        step2_msg = f"[Agent Run] Step 2 done — research keys: {', '.join(research.keys())}"
        LOGGER.info(step2_msg)
        _AGENT_LOGGER.info(step2_msg)

        # Step 3+4+5: AI decide + execute + log
        LOGGER.info("[Agent Run] Step 3 — AI decision + execution cycle")
        _AGENT_LOGGER.info("[Agent Run] Step 3 — AI decision + execution cycle")
        result = agent.run_cycle(
            signals=signals,
            research=research,
            chat_auth_fn=_chat_auth,
            chat_post_fn=_chat_post,
            normalize_model_fn=_normalize_model_name,
            paper_exec_fn=_exec_paper_trade_direct,
        )
        result["scanned"] = scanned
        done_msg = f"[Agent Run] ✓ Cycle complete — status={result.get('status')}"
        LOGGER.info(done_msg)
        _AGENT_LOGGER.info(done_msg)
        return result

    except Exception as exc:
        tb = _traceback.format_exc()
        err_msg = f"[Agent Run] ✗ FAILED: {type(exc).__name__}: {exc}"
        LOGGER.error(err_msg)
        _AGENT_LOGGER.error(err_msg)
        _AGENT_LOGGER.error("[Agent Run] Full traceback:\n%s", tb)
        return JSONResponse(
            status_code=200,
            content={
                "status": "error",
                "error": f"{type(exc).__name__}: {exc}",
                "summary": f"Agent cycle failed: {type(exc).__name__}: {exc} — see Autonomous Agent log for full details.",
                "decisions": [],
                "executions": [],
            },
        )


@app.get("/api/autonomous/logs")
def autonomous_logs(limit: int = 20):
    """Recent autonomous agent decision logs."""
    logs = AutonomousAgent.load_logs(limit=limit)
    return {"logs": logs, "count": len(logs)}


@app.get("/api/autonomous/history")
def autonomous_history(limit: int = 20):
    """
    Last `limit` autonomous agent cycles in reverse-chronological order.
    Each entry includes: cycle_id, started_at, status, summary,
    signals_received, scanned_pairs, decisions, executions, research_summary.
    Used by the Activity Center modal (AI Decisions + Market Research tabs).
    """
    cycles = AutonomousAgent.load_logs(limit=limit)
    return {"cycles": cycles, "count": len(cycles)}


@app.post("/api/autonomous/params")
async def autonomous_params_update(request: Request):
    """Update autonomous agent parameters (confidence threshold, R:R, trade size, etc.)."""
    body = await request.json()
    updated = AutonomousAgent.update_params(body)
    return {"ok": True, "params": updated}


@app.get("/api/autonomous/auto")
def autonomous_auto_status():
    """Return server-side auto-cycle status."""
    params = AutonomousAgent.get_params()
    running = _agent_scheduler_running()
    next_run = None
    if running and _agent_scheduler:
        job = _agent_scheduler.get_job(_AGENT_SCHED_JOB_ID)
        if job and job.next_run_time:
            next_run = job.next_run_time.isoformat()
    return {
        "enabled": running,
        "interval_minutes": int(params.get("auto_cycle_minutes", 30)),
        "next_run": next_run,
    }


@app.post("/api/autonomous/auto")
async def autonomous_auto_toggle(request: Request):
    """Enable or disable the server-side autonomous agent auto-cycle.

    Body: {"enabled": true, "interval_minutes": 30}
    """
    body = await request.json()
    enabled  = bool(body.get("enabled", False))
    interval = int(body.get("interval_minutes", 30))

    # Persist preference so it survives server restarts
    AutonomousAgent.update_params({
        "server_auto_enabled": enabled,
        "auto_cycle_minutes":  interval,
    })

    if enabled:
        _start_agent_scheduler(interval)
        on_msg = f"[AgentScheduler] Enabled via API — every {interval} min"
        LOGGER.info(on_msg)
        _AGENT_LOGGER.info(on_msg)
    else:
        _stop_agent_scheduler()
        off_msg = "[AgentScheduler] Disabled via API"
        LOGGER.info(off_msg)
        _AGENT_LOGGER.info(off_msg)

    return {
        "ok": True,
        "enabled": _agent_scheduler_running(),
        "interval_minutes": interval,
    }


@app.get("/api/analytics/performance")
def analytics_performance():
    """Comprehensive trading performance analytics from paper portfolio history."""
    tracker = PerformanceTracker()
    analytics = tracker.compute_analytics()

    # Enrich with cash-based P&L stats (accurate even when trades lack stored pnl)
    paper_stats = _paper_daily_stats()
    analytics["est_total_pnl_usd"]  = paper_stats["est_total_pnl_usd"]
    analytics["est_total_pnl_pct"]  = paper_stats["est_total_pnl_pct"]
    analytics["daily_realized_usd"] = paper_stats["daily_realized_usd"]
    analytics["daily_realized_pct"] = paper_stats["daily_realized_pct"]
    analytics["initial_cash"]       = paper_stats["initial_cash"]

    # Also suggest evolution
    agent = AutonomousAgent()
    evolution = agent.suggest_evolution(analytics)
    analytics["evolution"] = evolution
    analytics["current_strategy"] = get_current_strategy().get("strategy", {})
    analytics["market_regime"] = _get_market_regime_snapshot()
    return analytics


@app.get("/api/market/regime")
def market_regime(force_refresh: bool = False):
    """Cached market regime snapshot derived from major Coinbase pairs."""
    return {"ok": True, "market_regime": _get_market_regime_snapshot(force_refresh=force_refresh)}


# ── Strategy Management API ───────────────────────────────────────────────────

@app.get("/api/strategy/current")
def get_current_strategy():
    """Get currently active trading strategy configuration."""
    from ai_engine.strategy_manager import get_strategy_manager, reload_strategy as reload_sm
    reload_sm()
    sm = get_strategy_manager()
    return {"strategy": sm.get_summary()}


@app.get("/api/strategy/list")
def list_strategies():
    """List all available trading strategies."""
    from ai_engine.strategy_manager import get_strategy_manager, reload_strategy as reload_sm
    reload_sm()
    sm = get_strategy_manager()
    strategies = []
    for name in sm.list_strategies():
        strat = sm.config.get("strategies", {}).get(name, {})
        strategies.append({
            "id": name,
            "name": strat.get("name", name),
            "description": strat.get("description", ""),
            "signal_style": strat.get("signal_style", "generic"),
            "tp_pct": strat.get("tp_pct"),
            "sl_pct": strat.get("sl_pct"),
            "check_interval_sec": strat.get("check_interval_sec"),
            "max_per_trade_usd": strat.get("max_per_trade_usd"),
            "coin_filter": strat.get("coin_filter"),
            "approved_regimes": strat.get("approved_regimes", []),
            "entry_timeframe": strat.get("entry_timeframe", "1h"),
            "trend_timeframe": strat.get("trend_timeframe", "6h"),
            "cycle_interval_minutes": strat.get("cycle_interval_minutes"),
            "autonomous_mode": strat.get("signal_style") == "autonomous",
            "candidate_strategies": strat.get("candidate_strategies", []),
            "notes": strat.get("notes"),
            "active": name == sm.active_strategy_name,
        })
    return {"strategies": strategies, "active": sm.active_strategy_name}


@app.post("/api/strategy/switch")
def switch_strategy(request: dict):
    """Switch to a different trading strategy."""
    from ai_engine.strategy_manager import get_strategy_manager, reload_strategy as reload_sm
    strategy_name = request.get("strategy")
    if not strategy_name:
        raise HTTPException(status_code=400, detail="Missing 'strategy' parameter")
    
    reload_sm()
    sm = get_strategy_manager()
    if sm.switch_strategy(strategy_name):
        # Reload strategy in auto-close worker (will apply on next check cycle)
        LOGGER.info("Strategy switched to: %s", strategy_name)
        
        # If auto-scheduler is running, restart it with new cycle interval
        if _agent_scheduler_running():
            try:
                new_interval = sm.get_cycle_interval()
                _stop_agent_scheduler()
                _start_agent_scheduler(new_interval)
                LOGGER.info(f"[AgentScheduler] Restarted with new cycle interval: {new_interval} min")
            except Exception as e:
                LOGGER.warning(f"Failed to restart scheduler: {e}")
        
        return {
            "ok": True,
            "message": f"Switched to {strategy_name}",
            "strategy": sm.get_summary(),
        }
    else:
        raise HTTPException(status_code=404, detail=f"Strategy '{strategy_name}' not found")


@app.post("/api/strategy/update")
def update_strategy(request: Request):
    """Update parameters for a specific strategy in the JSON file."""
    import json
    import asyncio
    
    data = asyncio.run(request.json())
    strategy_name = data.get("strategy")
    updates = data.get("updates", {})
    
    if not strategy_name or not updates:
        raise HTTPException(status_code=400, detail="Missing strategy name or updates")
    
    # Load current config
    config_path = Path("user_data/trading_strategies.json")
    with open(config_path, "r") as f:
        config = json.load(f)
    
    # Check if strategy exists
    if strategy_name not in config["strategies"]:
        raise HTTPException(status_code=404, detail=f"Strategy '{strategy_name}' not found")
    
    # Update the strategy
    for key, value in updates.items():
        if key in config["strategies"][strategy_name]:
            config["strategies"][strategy_name][key] = value
    
    # Save back to disk
    with open(config_path, "w") as f:
        json.dump(config, f, indent=2)
    
    LOGGER.info(f"Updated strategy '{strategy_name}' with new parameters")
    
    # Reload strategy manager
    from ai_engine.strategy_manager import reload_strategy as reload_sm
    reload_sm()
    
    return {"ok": True, "message": f"Strategy '{strategy_name}' updated successfully"}


@app.post("/api/strategy/reload")
def reload_strategy():
    """Force reload strategy config from disk."""
    from ai_engine.strategy_manager import reload_strategy as reload_sm
    reload_sm()
    from ai_engine.strategy_manager import get_strategy_manager
    sm = get_strategy_manager()
    LOGGER.info("Strategy config reloaded: %s", sm.active_strategy_name)
    return {"ok": True, "strategy": sm.get_summary()}


# ── Global Settings ──────────────────────────────────────────────────────────
GLOBAL_SETTINGS_FILE = Path("user_data/global_settings.json")
DEFAULT_SETTINGS = {
    # AI Configuration
    "ai_model": "anthropic.claude-sonnet-4-20250514",
    "temperature": 0.7,
    "max_tokens": 4000,
    
    # Trading Configuration
    "default_strategy": "ultra_scalp",
    "initial_cash": 10000,
    "max_positions": 5,
    "risk_pct": 2.0,
    
    # System Preferences
    "log_level": "INFO",
    "theme": "dark",
    "refresh_interval": 15,
    "history_size": 20,
}


@app.get("/api/settings/global")
def get_global_settings():
    """Load global application settings."""
    try:
        if GLOBAL_SETTINGS_FILE.exists():
            with open(GLOBAL_SETTINGS_FILE, "r") as f:
                settings = json.load(f)
        else:
            settings = DEFAULT_SETTINGS.copy()
            # Create default settings file
            GLOBAL_SETTINGS_FILE.parent.mkdir(parents=True, exist_ok=True)
            with open(GLOBAL_SETTINGS_FILE, "w") as f:
                json.dump(settings, f, indent=2)
        
        return {"ok": True, "settings": settings}
    except Exception as e:
        LOGGER.error(f"Failed to load global settings: {e}")
        return {"ok": True, "settings": DEFAULT_SETTINGS.copy()}


@app.post("/api/settings/global")
def save_global_settings(request: Request):
    """Save global application settings."""
    import asyncio
    
    try:
        data = asyncio.run(request.json())
        settings = data.get("settings", {})
        
        if not settings:
            raise HTTPException(status_code=400, detail="Missing settings data")
        
        # Merge with defaults to ensure all keys exist
        merged_settings = DEFAULT_SETTINGS.copy()
        merged_settings.update(settings)
        
        # Validate settings
        if merged_settings.get("temperature", 0) < 0 or merged_settings.get("temperature", 0) > 1:
            raise HTTPException(status_code=400, detail="Temperature must be between 0 and 1")
        
        if merged_settings.get("max_tokens", 0) < 500 or merged_settings.get("max_tokens", 0) > 8000:
            raise HTTPException(status_code=400, detail="Max tokens must be between 500 and 8000")
        
        # Save to disk
        GLOBAL_SETTINGS_FILE.parent.mkdir(parents=True, exist_ok=True)
        with open(GLOBAL_SETTINGS_FILE, "w") as f:
            json.dump(merged_settings, f, indent=2)
        
        LOGGER.info("Global settings updated: model=%s, strategy=%s, theme=%s", 
                   merged_settings.get("ai_model"), 
                   merged_settings.get("default_strategy"),
                   merged_settings.get("theme"))
        
        return {"ok": True, "message": "Settings saved successfully", "settings": merged_settings}
    
    except HTTPException:
        raise
    except Exception as e:
        LOGGER.error(f"Failed to save global settings: {e}")
        raise HTTPException(status_code=500, detail=f"Failed to save settings: {str(e)}")


if __name__ == "__main__":
    import uvicorn

    uvicorn.run("ui_server.main:app", host="127.0.0.1", port=8090, reload=False)
