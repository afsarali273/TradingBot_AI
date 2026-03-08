"""
Signal Engine — Central Signal Generation Hub
==============================================
Single source of truth for all technical analysis, signal generation,
and AI enrichment used by:
  • /api/signals/scan   (UI scan button)
  • /api/autonomous/run (Autonomous Agent)
  • /api/signals/latest (cached last scan for startup)
  • StrategyGenerator   (scheduler / Freqtrade integration)

All indicator math lives here. Nothing about HTTP, FastAPI, or LLM
callables belongs here — those are injected by callers.
"""
from __future__ import annotations

import json
import logging
import math
import re
import requests
from concurrent.futures import ThreadPoolExecutor, as_completed
from concurrent.futures import TimeoutError as FuturesTimeoutError
from datetime import datetime, timezone
from typing import Any, Callable, Optional

LOGGER = logging.getLogger(__name__)

# ── Canonical priority coin list – used by scan + agent ──────────────────────
PRIORITY_BASES: frozenset[str] = frozenset({
    "BTC", "ETH", "SOL", "DOGE", "ADA", "MATIC", "DOT", "AVAX", "LINK", "UNI",
    "XRP", "LTC", "BCH", "ATOM", "NEAR", "FIL", "APT", "ALGO", "XLM", "VET",
    "SAND", "MANA", "CRV", "COMP", "AAVE", "MKR", "SNX", "LDO", "OP", "ARB",
    "PEPE", "WIF", "BONK", "FLOKI", "INJ", "SUI", "SEI", "JUP", "TRUMP", "SHIB",
    "TRX", "TON", "HBAR", "ICP", "ETC", "RENDER", "FET", "OCEAN", "GRT", "BAT",
})

# Max possible raw score — used to normalise confidence (keep in sync with scoring block)
_MAX_SCORE = 13.0

# Module-level cache — updated after every UI scan (scan + agent both write here)
LAST_SCAN: dict[str, Any] = {}
# Separate cache for the Autonomous Agent — does NOT overwrite the UI scan cache
AGENT_LAST_SCAN: dict[str, Any] = {}

# Preselect cache — Stage 1+2 results cached for PRESELECT_TTL_SECS so that
# a 1-min scheduler interval doesn't hammer CoinGecko / Coinbase every cycle.
# Trending coins and deep-scored volatility are stable for 3–5 minutes.
_PRESELECT_CACHE: dict[str, Any] = {}   # keys: "symbols", "ts", "target"
PRESELECT_TTL_SECS: int = 180           # refresh Stage 1+2 every 3 minutes


def _strategy_aware_confidence(abs_score: float, tp_pct: float, cycle_minutes: int) -> int:
    """
    Calculate confidence score adjusted for strategy timeframe and targets.
    
    Ultra-fast scalping (0.3% TP, 1min cycle) shouldn't need the same confidence
    as swing trading (2.5% TP, 10min cycle). Lower TP = lower bar for entry.
    
    Strategy profiles:
      • Ultra Scalp  : 0.3% TP, 1min  → floor 30%, boost +15%
      • Tight Scalp  : 0.5% TP, 2min  → floor 35%, boost +10%
      • Standard     : 1.0% TP, 5min  → floor 40%, boost +5%
      • Swing Intra  : 2.0% TP, 10min → floor 50%, neutral
      • Swing Daily  : 2.5% TP, 15min → floor 55%, penalize -5%
    
    Returns: confidence 0-99
    """
    # Base confidence from technical score
    base_confidence = int(abs_score / _MAX_SCORE * 100)
    
    # Strategy adjustment based on TP target and cycle speed
    if tp_pct <= 0.35:  # Ultra Scalp
        floor = 30
        boost = 15
    elif tp_pct <= 0.6:  # Tight Scalp
        floor = 35
        boost = 10
    elif tp_pct <= 1.2:  # Standard Scalp
        floor = 40
        boost = 5
    elif tp_pct <= 2.2:  # Swing Intraday
        floor = 50
        boost = 0
    else:  # Swing Daily+
        floor = 55
        boost = -5
    
    # Apply boost and clamp
    adjusted = base_confidence + boost
    adjusted = max(floor, min(adjusted, 97))
    
    return adjusted


def _avg(values: list[float]) -> float:
    vals = [float(v) for v in values if v is not None]
    return sum(vals) / len(vals) if vals else 0.0


def _get_active_strategy_context(strategy_name: Optional[str] = None) -> dict[str, Any]:
    defaults: dict[str, Any] = {
        "name": "default",
        "display_name": "Default",
        "signal_style": "generic",
        "approved_regimes": [],
        "entry_timeframe": "1h",
        "trend_timeframe": "6h",
        "scan_limit": 20,
        "coin_filter_name": "ALL",
        "coin_filter": {"exclude": [], "min_volume_24h_usd": 0},
        "preferred_pairs": [],
        "tp_pct": 1.0,
        "sl_pct": 1.2,
        "min_confidence": 45,
        "min_rr": 0.65,
        "long_only": False,
        "autonomous_mode": False,
        "candidate_strategies": [],
        "config": {},
    }
    try:
        from ai_engine.strategy_manager import get_strategy_manager

        sm = get_strategy_manager()
        profile = sm.get_strategy_profile(strategy_name)
        return {**defaults, **profile}
    except Exception:
        if strategy_name:
            defaults["name"] = strategy_name
            defaults["display_name"] = strategy_name
        return defaults


def _is_autonomous_strategy(strategy_ctx: dict[str, Any]) -> bool:
    return bool(strategy_ctx.get("autonomous_mode")) or str(strategy_ctx.get("signal_style") or "") == "autonomous"


def _get_autonomous_candidate_contexts(parent_ctx: Optional[dict[str, Any]] = None) -> list[dict[str, Any]]:
    parent_ctx = parent_ctx or _get_active_strategy_context()
    if not _is_autonomous_strategy(parent_ctx):
        return []
    try:
        from ai_engine.strategy_manager import get_strategy_manager

        sm = get_strategy_manager()
        candidate_names = parent_ctx.get("candidate_strategies") or sm.get_autonomous_candidates()
        contexts: list[dict[str, Any]] = []
        seen: set[str] = set()
        for name in candidate_names:
            key = str(name)
            if not key or key in seen:
                continue
            ctx = _get_active_strategy_context(key)
            if _is_autonomous_strategy(ctx):
                continue
            contexts.append(ctx)
            seen.add(key)
        return contexts
    except Exception:
        return []


def _symbol_allowed(symbol: str, strategy_ctx: dict[str, Any]) -> bool:
    base = symbol.split("/")[0].upper()
    coin_filter = strategy_ctx.get("coin_filter", {}) or {}
    include = {str(x).upper() for x in coin_filter.get("include", [])}
    exclude = {str(x).upper() for x in coin_filter.get("exclude", [])}
    if include and base not in include:
        return False
    if base in exclude:
        return False
    return True


def _merge_symbols(primary: list[str], secondary: list[str], limit: int) -> list[str]:
    out: list[str] = []
    seen: set[str] = set()
    for sym in primary + secondary:
        if sym and sym not in seen:
            out.append(sym)
            seen.add(sym)
        if len(out) >= limit:
            break
    return out


def _select_symbols_for_context(
    all_usd_list: list[str],
    strategy_ctx: dict[str, Any],
    limit: Optional[int] = None,
) -> list[str]:
    limit = int(limit or strategy_ctx.get("scan_limit") or 20)
    preferred_pairs = [s for s in strategy_ctx.get("preferred_pairs", []) if s in all_usd_list]
    style = str(strategy_ctx.get("signal_style") or "generic")
    coin_filter = strategy_ctx.get("coin_filter", {}) or {}
    mode = coin_filter.get("mode")

    if strategy_ctx.get("config", {}).get("use_preferred_only") and preferred_pairs:
        return preferred_pairs[:limit]

    dynamic: list[str] = []
    if mode == "mcp_pipeline":
        discovery_tool = "get_top_meme_coins" if (
            strategy_ctx.get("coin_filter_name") == "MEME_ONLY" or style == "meme_momentum"
        ) else "get_top_trading_coins"
        dynamic = _smart_preselect(
            all_usd_list,
            target=limit,
            discovery_tool=discovery_tool,
            strategy_key=strategy_ctx.get("name", "default"),
        )

    filtered_dynamic = [s for s in dynamic if s in all_usd_list and _symbol_allowed(s, strategy_ctx)]
    filtered_universe = [s for s in all_usd_list if _symbol_allowed(s, strategy_ctx)]

    if style == "range_reversion" and preferred_pairs:
        selected = preferred_pairs[:limit]
    elif preferred_pairs:
        selected = _merge_symbols(preferred_pairs, filtered_dynamic or filtered_universe, limit)
    else:
        selected = (filtered_dynamic or filtered_universe)[:limit]

    return selected


def _select_symbols_for_strategy(all_usd_list: list[str]) -> tuple[list[str], dict[str, Any], list[dict[str, Any]]]:
    strategy_ctx = _get_active_strategy_context()
    if not _is_autonomous_strategy(strategy_ctx):
        return _select_symbols_for_context(all_usd_list, strategy_ctx), strategy_ctx, []

    limit = int(strategy_ctx.get("scan_limit") or 24)
    candidate_contexts = _get_autonomous_candidate_contexts(strategy_ctx)
    if not candidate_contexts:
        return all_usd_list[:limit], strategy_ctx, []

    selected: list[str] = []
    per_strategy_limit = max(4, min(limit, math.ceil(limit / max(len(candidate_contexts), 1)) + 2))
    for candidate_ctx in candidate_contexts:
        candidate_symbols = _select_symbols_for_context(all_usd_list, candidate_ctx, limit=per_strategy_limit)
        selected = _merge_symbols(selected, candidate_symbols, limit * 2)

    if len(selected) < limit:
        selected = _merge_symbols(selected, all_usd_list, limit)
    else:
        selected = selected[:limit]

    return selected, strategy_ctx, candidate_contexts


def _score_autonomous_signal(signal: dict[str, Any]) -> tuple[float, str]:
    family = str(signal.get("strategy_family") or "generic")
    regime = str(signal.get("market_regime") or "NEUTRAL")
    pair = str(signal.get("pair") or "")
    base = float(signal.get("confidence") or 0.0)
    base += float(signal.get("signal_score") or 0.0) * 6.0
    base += float(signal.get("rr_ratio") or 0.0) * 10.0

    bonus = 0.0
    reason = "highest composite confidence/score/R:R"
    if family == "trend_pullback" and regime == "UPTREND":
        bonus = 10.0
        reason = "trend pullback best fits local uptrend"
    elif family == "volatility_breakout" and regime in {"UPTREND", "DOWNTREND", "NEUTRAL"}:
        bonus = 8.0
        reason = "breakout profile fits expansion conditions"
    elif family == "range_reversion" and regime in {"RANGING", "NEUTRAL"}:
        bonus = 10.0
        reason = "range reversion best fits non-trending market"
    elif family == "meme_momentum":
        bonus = 8.0 if pair.split("/")[0] in {"DOGE", "SHIB", "PEPE", "WIF", "BONK", "FLOKI", "TRUMP", "POPCAT", "MEW"} else 4.0
        reason = "meme momentum setup has the strongest volatility edge"
    elif family == "micro_arb":
        bonus = 12.0
        reason = "stablecoin micro-arb is the most appropriate for low-volatility pair"
    elif family in {"micro_scalp", "tight_scalp", "standard_scalp"}:
        bonus = 5.0 if regime == "NEUTRAL" else 2.0
        reason = "scalp profile best matches shorter-cycle opportunity"
    elif family in {"trend_continuation", "position_swing"}:
        bonus = 6.0 if regime in {"UPTREND", "DOWNTREND"} else 1.5
        reason = "swing continuation profile matches broader move"

    return base + bonus, reason


def _generate_autonomous_signal(
    pair: str,
    exchange: Any,
    parent_ctx: dict[str, Any],
    candidate_contexts: list[dict[str, Any]],
) -> Optional[dict[str, Any]]:
    if not candidate_contexts:
        return None

    ohlcv_cache: dict[tuple[str, int], list] = {}

    def _fetch(tf: str, limit: int) -> list:
        key = (tf, limit)
        if key not in ohlcv_cache:
            ohlcv_cache[key] = exchange.fetch_ohlcv(pair, tf, limit=limit)
        return ohlcv_cache[key]

    candidates: list[dict[str, Any]] = []
    for strategy_ctx in candidate_contexts:
        if not _symbol_allowed(pair, strategy_ctx):
            continue
        try:
            ohlcv_entry = _fetch(str(strategy_ctx.get("entry_timeframe", "1h")), 120)
            ohlcv_trend = _fetch(str(strategy_ctx.get("trend_timeframe", "6h")), 60)
            sig = generate_single(pair, ohlcv_entry, ohlcv_trend, strategy_ctx=strategy_ctx)
        except Exception:
            sig = None
        if sig and int(sig.get("confidence", 0)) >= int(strategy_ctx.get("min_confidence", 0) or 0):
            candidates.append(sig)

    if not candidates:
        return None

    best_signal: Optional[dict[str, Any]] = None
    best_rank = float("-inf")
    best_reason = ""
    for sig in candidates:
        rank, reason = _score_autonomous_signal(sig)
        if rank > best_rank:
            best_rank = rank
            best_signal = sig
            best_reason = reason

    if not best_signal:
        return None

    best_signal["strategy_selection_mode"] = "autonomous"
    best_signal["strategy_parent_profile"] = parent_ctx.get("name", "autonomous")
    best_signal["strategy_parent_display_name"] = parent_ctx.get("display_name", "Autonomous")
    best_signal["strategy_selection_score"] = round(best_rank, 2)
    best_signal["strategy_selection_reason"] = best_reason
    return best_signal


def _smart_preselect(
    coinbase_usd_symbols: list[str],
    target: int = 20,
    discovery_tool: str = "get_top_trading_coins",
    strategy_key: str = "default",
) -> list[str]:
    """
    3-Stage pipeline to select the best coins to feed into the signal scanner.

    Stage 1+2 results are cached for PRESELECT_TTL_SECS (default 3 min) so a
    1-min scheduler interval doesn't re-hit CoinGecko / Coinbase every cycle.
    Stage 3 (signal scan) always runs fresh on whatever coins Stage 1+2 chose.

    ┌─────────────────────────────────────────────────────────────────────────┐
    │ STAGE 1 — MCP tool  (breadth)                                           │
    │   get_top_trading_coins → ~30 raw tickers based on:                     │
    │     • CoinGecko trending (social/search heat)                           │
    │     • Top 24h gainers (raw momentum)                                    │
    │     • Web headlines mentioning specific tickers (news heat)              │
    │   Output: list of ~30 tickers ranked by MCP composite score             │
    ├─────────────────────────────────────────────────────────────────────────┤
    │ STAGE 2 — CoinSelector  (depth)                                         │
    │   Takes the MCP list, intersects with live Coinbase pairs, then deep-   │
    │   scores each using:                                                    │
    │     • Real-time ticker: quote volume + 24h % change                     │
    │     • Live 1-min OHLCV: intraday volatility std dev + net move %        │
    │     • Meme-coin boost for high-momentum meme coins                      │
    │   Output: top `target` symbols actually tradeable and live-validated    │
    ├─────────────────────────────────────────────────────────────────────────┤
    │ STAGE 3 — signal_engine.scan()  (signal generation, called after this) │
    │   Runs full technical analysis (RSI, MACD, Bollinger, etc.) + AI enrich │
    └─────────────────────────────────────────────────────────────────────────┘
    """
    import json as _json
    import time as _time
    from ai_engine.coin_selector import CoinSelector, MEME_TICKERS

    cb_lookup: dict[str, str] = {s.split("/")[0].upper(): s for s in coinbase_usd_symbols}

    # ── Cache check: return cached Stage 1+2 result if still fresh ───────────
    _cache = _PRESELECT_CACHE
    cache_age = _time.monotonic() - _cache.get("ts", 0)
    cache_key = f"{strategy_key}:{discovery_tool}:{target}"
    if (
        _cache.get("symbols")
        and _cache.get("target") == target
        and _cache.get("cache_key") == cache_key
        and cache_age < PRESELECT_TTL_SECS
    ):
        LOGGER.info(
            "[Preselect] Cache hit (%.0fs old, TTL %ds) — skipping Stage 1+2, reusing: %s",
            cache_age, PRESELECT_TTL_SECS,
            [s.split("/")[0] for s in _cache["symbols"]],
        )
        return _cache["symbols"]

    LOGGER.info("[Preselect] Cache miss (age=%.0fs) — running Stage 1+2 now", cache_age)

    # ── STAGE 1: MCP tool → raw coin list (breadth, low latency) ─────────────
    mcp_candidates: list[str] = []   # Coinbase symbols validated from MCP picks
    try:
        from mcp_server.tools import execute_tool as _mcp_exec
        # Ask for more than target so CoinSelector has enough to deep-filter
        raw = _mcp_exec(discovery_tool, {"limit": target + 15})
        data = _json.loads(raw)
        mcp_tickers: list[str] = data.get("coins", [])
        rationale: dict = data.get("rationale", {})

        LOGGER.info("[Preselect][Stage1] MCP returned %d coins: %s", len(mcp_tickers), mcp_tickers)

        # Intersect with what's actually tradeable on Coinbase
        seen: set[str] = set()
        for ticker in mcp_tickers:
            cb_sym = cb_lookup.get(ticker.upper())
            if cb_sym and cb_sym not in seen:
                mcp_candidates.append(cb_sym)
                seen.add(cb_sym)

        LOGGER.info(
            "[Preselect][Stage1] %d of %d MCP coins are tradeable on Coinbase: %s",
            len(mcp_candidates), len(mcp_tickers),
            [s.split("/")[0] for s in mcp_candidates],
        )
        # Log MCP rationale for top picks
        for sym in mcp_candidates[:6]:
            tick = sym.split("/")[0]
            if tick in rationale:
                LOGGER.info("[Preselect][Stage1]   %s: %s", tick, rationale[tick])

    except Exception as exc:
        LOGGER.warning(
            "[Preselect][Stage1] MCP tool %s failed (%s) — using PRIORITY_BASES fallback for Stage 2",
            discovery_tool, exc,
        )

    # Fallback: if MCP returned nothing useful, seed with PRIORITY_BASES
    if not mcp_candidates:
        seen_bases: set[str] = set()
        meme_bases = {sym.split("/")[0] for sym in MEME_TICKERS}
        for s in coinbase_usd_symbols:
            base = s.split("/")[0]
            is_candidate = base in PRIORITY_BASES
            if discovery_tool == "get_top_meme_coins":
                is_candidate = base in meme_bases or base in {"DOGE", "SHIB", "PEPE", "WIF", "BONK", "FLOKI", "TRUMP", "POPCAT", "MEW"}
            if is_candidate and base not in seen_bases:
                mcp_candidates.append(s)
                seen_bases.add(base)
        LOGGER.info("[Preselect][Stage1] Using %d PRIORITY_BASES coins as fallback candidates", len(mcp_candidates))

    # ── STAGE 2: CoinSelector deep-analyse the MCP candidates ────────────────
    final: list[str] = []
    try:
        selector = CoinSelector()
        final = selector.top_from_candidates(mcp_candidates, limit=target)
        LOGGER.info(
            "[Preselect][Stage2] CoinSelector refined to %d coins: %s",
            len(final), [s.split("/")[0] for s in final],
        )
    except Exception as exc:
        LOGGER.warning("[Preselect][Stage2] CoinSelector failed (%s) — using MCP list directly", exc)
        final = mcp_candidates[:target]

    # ── Safety pad: ensure we always return `target` symbols ─────────────────
    # Track by both full symbol AND base to avoid "BTC/USD" + "BTC/USDT" dupes.
    if len(final) < target:
        seen_syms = set(final)
        seen_bases = {s.split("/")[0] for s in final}
        
        # Priority 1: Fill from remaining MCP candidates (keep trending focus)
        for s in mcp_candidates:
            base = s.split("/")[0]
            if s not in seen_syms and base not in seen_bases:
                final.append(s)
                seen_syms.add(s)
                seen_bases.add(base)
            if len(final) >= target:
                break
        
        # Priority 2: Only if MCP candidates exhausted, use generic Coinbase list
        if len(final) < target:
            for s in coinbase_usd_symbols:
                base = s.split("/")[0]
                if s not in seen_syms and base not in seen_bases:
                    final.append(s)
                    seen_syms.add(s)
                    seen_bases.add(base)
                if len(final) >= target:
                    break

    result = final[:target]
    # ── Cache the Stage 1+2 result ──────────────────────────────────────────
    _PRESELECT_CACHE["symbols"] = result
    _PRESELECT_CACHE["target"] = target
    _PRESELECT_CACHE["ts"] = _time.monotonic()
    _PRESELECT_CACHE["cache_key"] = cache_key
    LOGGER.info(
        "[Preselect] ✓ Pipeline complete — %d coins ready for signal scanner (cached for %ds): %s",
        len(result), PRESELECT_TTL_SECS, [s.split("/")[0] for s in result],
    )
    return result


def _sfround(v: float, sig: int = 6) -> float:
    """Round to `sig` significant figures — handles micro-priced coins correctly."""
    if v == 0:
        return 0.0
    from math import floor, log10
    mag = floor(log10(abs(v)))
    return round(v, sig - 1 - int(mag))


# ═══════════════════════════════════════════════════════════════════════════════
#  Indicator Math
# ═══════════════════════════════════════════════════════════════════════════════

def _ema(values: list, period: int) -> list:
    k = 2 / (period + 1)
    out: list = [None] * len(values)
    for i in range(len(values)):
        if i == period - 1:
            out[i] = sum(values[:period]) / period
        elif i > period - 1 and out[i - 1] is not None:
            out[i] = values[i] * k + out[i - 1] * (1 - k)
    return out


def _sma(values: list, period: int) -> list:
    out: list = [None] * len(values)
    for i in range(period - 1, len(values)):
        out[i] = sum(values[i - period + 1: i + 1]) / period
    return out


def _rsi(values: list, period: int = 14) -> list:
    out: list = [None] * len(values)
    if len(values) < period + 1:
        return out
    gains, losses = [], []
    for i in range(1, period + 1):
        d = values[i] - values[i - 1]
        gains.append(max(d, 0))
        losses.append(max(-d, 0))
    ag, al = sum(gains) / period, sum(losses) / period
    for i in range(period, len(values)):
        if i > period:
            d = values[i] - values[i - 1]
            ag = (ag * (period - 1) + max(d, 0)) / period
            al = (al * (period - 1) + max(-d, 0)) / period
        out[i] = 100 - 100 / (1 + ag / al) if al > 0 else 100.0
    return out


def _macd(
    values: list, fast: int = 12, slow: int = 26, signal: int = 9
) -> tuple[list, list, list]:
    fe = _ema(values, fast)
    se = _ema(values, slow)
    ml = [f - s if f is not None and s is not None else None for f, s in zip(fe, se)]
    valid_ml = [v for v in ml if v is not None]
    raw_sig = _ema(valid_ml, signal) if len(valid_ml) >= signal else [None] * len(valid_ml)
    sl: list = [None] * len(ml)
    vi = 0
    for i, v in enumerate(ml):
        if v is not None:
            sl[i] = raw_sig[vi]
            vi += 1
    hist = [m - s if m is not None and s is not None else None for m, s in zip(ml, sl)]
    return ml, sl, hist


def _bollinger(values: list, period: int = 20, mult: float = 2.0) -> tuple[list, list, list]:
    upper, mid, lower = [], [], []
    for i in range(len(values)):
        if i < period - 1:
            upper.append(None); mid.append(None); lower.append(None)
        else:
            w = values[i - period + 1: i + 1]
            m = sum(w) / period
            sd = math.sqrt(sum((v - m) ** 2 for v in w) / period)
            mid.append(m)
            upper.append(m + mult * sd)
            lower.append(m - mult * sd)
    return upper, mid, lower


def _atr(ohlcv: list, period: int = 14) -> list:
    trs: list = [None]
    for i in range(1, len(ohlcv)):
        h, l, pc = ohlcv[i][2], ohlcv[i][3], ohlcv[i - 1][4]
        trs.append(max(h - l, abs(h - pc), abs(l - pc)))
    out: list = [None] * len(trs)
    valid = [v for v in trs if v is not None]
    if len(valid) < period:
        return out
    out[period] = sum(valid[:period]) / period
    for i in range(period + 1, len(trs)):
        if trs[i] is not None and out[i - 1] is not None:
            out[i] = (out[i - 1] * (period - 1) + trs[i]) / period
    return out


def _stoch_rsi(closes: list, rsi_period: int = 14, stoch_period: int = 14) -> list:
    rv = _rsi(closes, rsi_period)
    out: list = [None] * len(rv)
    for i in range(stoch_period - 1, len(rv)):
        window = [v for v in rv[i - stoch_period + 1: i + 1] if v is not None]
        if len(window) < stoch_period:
            continue
        lo, hi = min(window), max(window)
        out[i] = (rv[i] - lo) / (hi - lo) * 100 if hi > lo else 50.0
    return out


def _adx_approx(ohlcv: list, period: int = 14) -> float:
    """Approximate ADX (trend strength 0–100). >25 = trending."""
    if len(ohlcv) < period * 2:
        return 0.0
    dm_plus, dm_minus, trs_v = [], [], []
    for i in range(1, len(ohlcv)):
        h, l, ph, pl = ohlcv[i][2], ohlcv[i][3], ohlcv[i - 1][2], ohlcv[i - 1][3]
        pc = ohlcv[i - 1][4]
        up_move = h - ph
        down_move = pl - l
        dm_plus.append(up_move if up_move > down_move and up_move > 0 else 0)
        dm_minus.append(down_move if down_move > up_move and down_move > 0 else 0)
        trs_v.append(max(h - l, abs(h - pc), abs(l - pc)))

    def wilders(vals: list, p: int) -> list:
        out_w: list = [None] * len(vals)
        if len(vals) < p:
            return out_w
        out_w[p - 1] = sum(vals[:p])
        for j in range(p, len(vals)):
            out_w[j] = out_w[j - 1] - out_w[j - 1] / p + vals[j]
        return out_w

    atr_w = wilders(trs_v, period)
    dmp_w = wilders(dm_plus, period)
    dmm_w = wilders(dm_minus, period)
    dx_list = []
    for i in range(len(atr_w)):
        if atr_w[i] and atr_w[i] > 0:
            pdi = 100 * (dmp_w[i] or 0) / atr_w[i]
            mdi = 100 * (dmm_w[i] or 0) / atr_w[i]
            if pdi + mdi > 0:
                dx_list.append(100 * abs(pdi - mdi) / (pdi + mdi))
    if not dx_list:
        return 0.0
    return sum(dx_list[-period:]) / min(len(dx_list), period)


def _volume_trend(volumes: list, period: int = 20) -> float:
    valid = [v for v in volumes[-period:] if v]
    if len(valid) < 2:
        return 1.0
    avg = sum(valid[:-1]) / (len(valid) - 1)
    return valid[-1] / avg if avg else 1.0


def _find_support_resistance(closes: list, window: int = 30) -> tuple[float, float]:
    recent = closes[-window:]
    return min(recent), max(recent)


def _classify_market(
    closes: list, ema_fast: list, ema_slow: list, adx: float
) -> str:
    if adx > 28:
        if ema_fast[-1] and ema_slow[-1]:
            return "UPTREND" if ema_fast[-1] > ema_slow[-1] else "DOWNTREND"
    if adx < 18:
        return "RANGING"
    return "NEUTRAL"


def _news_sentiment_score(pair: str) -> tuple[str, int]:
    """Quick news sentiment: +1 positive, -1 negative, 0 neutral."""
    base = pair.replace("/USD", "").replace("/USDT", "")
    try:
        from mcp_server.tools import get_crypto_news  # lazy import — mcp_server may not be needed everywhere
        news = get_crypto_news(base)
        text = news.lower()
        positives = sum(text.count(w) for w in [
            "bullish", "breakout", "surge", "rally", "pump", "upgrade", "buy", "moon",
            "all-time high", "ath", "recovery", "gain", "rise", "soar", "outperform",
        ])
        negatives = sum(text.count(w) for w in [
            "bearish", "crash", "dump", "sell", "drop", "decline", "hack", "sec",
            "lawsuit", "ban", "fear", "fud", "correction", "collapse", "warning",
        ])
        if positives > negatives + 1:
            return "POSITIVE", 1
        elif negatives > positives + 1:
            return "NEGATIVE", -1
        return "NEUTRAL", 0
    except Exception:
        return "NEUTRAL", 0


def _apply_strategy_profile(
    pair: str,
    strategy_ctx: dict[str, Any],
    features: dict[str, float | str | bool],
    score: float,
    reasons: list[str],
    indicators_triggered: list[str],
    news_score: int,
) -> tuple[float, bool, str]:
    style = str(strategy_ctx.get("signal_style") or "generic")
    config = strategy_ctx.get("config", {}) or {}
    approved_regimes = set(strategy_ctx.get("approved_regimes") or [])
    market_regime = str(features.get("market_regime") or "NEUTRAL")
    trend_6h = str(features.get("trend_6h") or "NEUTRAL")

    if approved_regimes and market_regime not in approved_regimes and style not in {
        "trend_pullback", "volatility_breakout", "meme_momentum"
    }:
        return score, True, style

    setup_label = style or "generic"

    if style == "trend_pullback":
        pullback_zone = float(config.get("pullback_buy_zone_pct", 1.3))
        dist_to_e21 = float(features.get("dist_to_e21_pct") or 999.0)
        ema_aligned = bool(features.get("ema_bull_stack"))
        rsi_val = float(features.get("rsi") or 50.0)
        vol_ratio = float(features.get("vol_ratio") or 1.0)
        dist_to_resist = float(features.get("dist_to_resist") or 99.0)

        if trend_6h != "UP" or not ema_aligned:
            return score, True, "Trend Pullback"
        if score <= 0:
            return score, True, "Trend Pullback"
        if dist_to_e21 <= pullback_zone and 38 <= rsi_val <= 58:
            score += 2.2
            reasons.append(f"Trend pullback into EMA21 support ({dist_to_e21:.2f}% from EMA21)")
            indicators_triggered.append("PROFILE")
        if vol_ratio >= 1.1:
            score += 0.5
            reasons.append(f"Trend rebound volume {vol_ratio:.1f}× average")
        if dist_to_resist < 1.0:
            score -= 1.0
            reasons.append("Upside compressed near resistance — weaker pullback entry")
        setup_label = "Trend Pullback"

    elif style == "volatility_breakout":
        min_volume_ratio = float(config.get("min_volume_ratio", 1.35))
        min_atr_pct = float(config.get("min_atr_pct", 1.1))
        breakout_buffer = float(config.get("breakout_buffer_pct", 0.25))
        buffer_mult = breakout_buffer / 100.0
        vol_ratio = float(features.get("vol_ratio") or 1.0)
        atr_pct = float(features.get("atr_pct") or 0.0)
        current_price = float(features.get("current_price") or 0.0)
        recent_high = float(features.get("recent_high") or current_price)
        recent_low = float(features.get("recent_low") or current_price)
        was_squeezed = bool(features.get("was_squeezed"))
        breakout_up = current_price >= recent_high * (1.0 - buffer_mult)
        breakout_down = current_price <= recent_low * (1.0 + buffer_mult)

        if atr_pct < min_atr_pct and vol_ratio < min_volume_ratio:
            return score, True, "Volatility Breakout"

        if breakout_up and vol_ratio >= min_volume_ratio:
            score += 2.4
            reasons.append(f"Range breakout above {recent_high:.4f} with volume {vol_ratio:.1f}×")
            indicators_triggered.append("PROFILE")
        elif breakout_down and vol_ratio >= min_volume_ratio:
            score -= 2.4
            reasons.append(f"Breakdown below {recent_low:.4f} with volume {vol_ratio:.1f}×")
            indicators_triggered.append("PROFILE")
        elif not was_squeezed:
            return score, True, "Volatility Breakout"
        setup_label = "Volatility Breakout"

    elif style == "range_reversion":
        max_adx = float(config.get("max_adx", 18))
        bb_pos = float(features.get("bb_pos") or 0.5)
        rsi_val = float(features.get("rsi") or 50.0)
        stoch_val = float(features.get("stoch") or 50.0)
        adx = float(features.get("adx") or 0.0)

        if adx > max_adx or market_regime not in {"RANGING", "NEUTRAL"}:
            return score, True, "Range Reversion"
        if bb_pos < 0.2 and rsi_val < 42 and stoch_val < 25:
            score += 2.0
            reasons.append("Range reversion long setup at lower band extreme")
            indicators_triggered.append("PROFILE")
        elif bb_pos > 0.8 and rsi_val > 58 and stoch_val > 75:
            score -= 2.0
            reasons.append("Range reversion short setup at upper band extreme")
            indicators_triggered.append("PROFILE")
        else:
            return score, True, "Range Reversion"
        setup_label = "Range Reversion"

    elif style == "meme_momentum":
        min_volume_ratio = float(config.get("min_volume_ratio", 1.4))
        min_atr_pct = float(config.get("min_atr_pct", 2.5))
        vol_ratio = float(features.get("vol_ratio") or 1.0)
        atr_pct = float(features.get("atr_pct") or 0.0)

        if atr_pct < min_atr_pct or vol_ratio < min_volume_ratio or score <= 0:
            return score, True, "Meme Momentum"
        score += 1.0
        reasons.append(f"Meme volatility regime confirmed (ATR {atr_pct:.2f}% | vol {vol_ratio:.1f}×)")
        indicators_triggered.append("PROFILE")
        if trend_6h == "UP":
            score += 0.6
        if news_score > 0:
            score += 0.6
        elif news_score < 0:
            score -= 0.8
        setup_label = "Meme Momentum"

    elif style in {"trend_continuation", "position_swing"}:
        if trend_6h == "UP" and score > 0:
            score += 0.8
            reasons.append("Higher timeframe trend continuation alignment")
        elif trend_6h == "DOWN" and score < 0:
            score -= 0.8
            reasons.append("Higher timeframe bearish continuation alignment")
        elif trend_6h == "NEUTRAL":
            return score, True, "Trend Continuation"
        setup_label = "Trend Continuation"

    elif style in {"standard_scalp", "tight_scalp", "micro_scalp"}:
        vol_ratio = float(features.get("vol_ratio") or 1.0)
        atr_pct = float(features.get("atr_pct") or 0.0)
        if vol_ratio < 1.0 and atr_pct < 0.5:
            return score, True, "Scalp"
        if 0.5 <= atr_pct <= 2.0:
            score += 0.4 if score > 0 else -0.4
        setup_label = "Scalp"

    if strategy_ctx.get("long_only") and score <= 0:
        return score, True, setup_label

    return score, False, setup_label


# ═══════════════════════════════════════════════════════════════════════════════
#  Core Signal Generator (single pair)
# ═══════════════════════════════════════════════════════════════════════════════

def generate_single(
    pair: str,
    ohlcv_entry: list,
    ohlcv_trend: list,
    strategy_ctx: Optional[dict[str, Any]] = None,
) -> Optional[dict]:
    """
    Run the full 10-indicator confluence analysis on a single pair.
    Returns a fully-structured signal dict or None if no tradeable setup found.

    Scoring weights (total possible ±13.0):
      RSI              ±1.5   (oversold / overbought)
      MACD crossover   ±2.0   (histogram direction change)
      Bollinger Bands  ±1.5   (band position)
      EMA alignment    ±2.0   (9/21/50 stack + golden/death cross ±1.5)
      Volume           ±0.8   (directional spike confirmation)
      Stoch RSI        ±1.0   (extreme levels)
      6h trend         ±1.5   (higher-TF confirmation)
      Support/Resist   ±1.0   (proximity)
      News sentiment   ±0.8   (from MCP news tool)

    Confidence = abs_score / MAX_SCORE * 100 (clamped 42–97)
    """
    strategy_ctx = strategy_ctx or _get_active_strategy_context()

    if len(ohlcv_entry) < 55:
        return None

    closes_1h = [float(c[4]) for c in ohlcv_entry]
    volumes_1h = [float(c[5]) for c in ohlcv_entry]
    current_price = closes_1h[-1]

    # ── Indicators ────────────────────────────────────────────────────────────
    rsi        = _rsi(closes_1h, 14)
    rsi_val    = rsi[-1]

    macd_line, _sig_line, hist = _macd(closes_1h, 12, 26, 9)
    macd_h_cur  = hist[-1]
    macd_h_prev = hist[-2] if len(hist) > 1 else None

    bb_upper, bb_mid, bb_lower = _bollinger(closes_1h, 20, 2.0)
    bb_u, bb_m, bb_l = bb_upper[-1], bb_mid[-1], bb_lower[-1]

    ema9  = _ema(closes_1h, 9)
    ema21 = _ema(closes_1h, 21)
    ema50 = _ema(closes_1h, 50)
    e9, e21, e50 = ema9[-1], ema21[-1], ema50[-1]

    atr_vals = _atr(ohlcv_entry, 14)
    atr      = atr_vals[-1]
    if not atr:
        return None
    atr_pct = atr / current_price * 100

    stoch_rsi = _stoch_rsi(closes_1h)
    stoch_val = stoch_rsi[-1]

    vol_ratio = _volume_trend(volumes_1h, 20)
    support, resistance = _find_support_resistance(closes_1h, 30)
    adx_1h = _adx_approx(ohlcv_entry[-50:], 14)
    bb_widths = [
        (u - l) / closes_1h[idx] * 100
        for idx, (u, l) in enumerate(zip(bb_upper, bb_lower))
        if idx < len(closes_1h) and closes_1h[idx] and u is not None and l is not None
    ]
    bb_width_pct = bb_widths[-1] if bb_widths else 0.0
    bb_width_prev_avg = _avg(bb_widths[-12:-1]) if len(bb_widths) > 12 else bb_width_pct
    recent_high_20 = max(closes_1h[-20:]) if len(closes_1h) >= 20 else current_price
    recent_low_20 = min(closes_1h[-20:]) if len(closes_1h) >= 20 else current_price
    dist_to_e21_pct = abs((current_price - e21) / current_price * 100) if e21 else 999.0

    # ── 6h trend confirmation ─────────────────────────────────────────────────
    trend_6h = "NEUTRAL"
    if len(ohlcv_trend) >= 21:
        c4   = [float(c[4]) for c in ohlcv_trend]
        e4_9  = _ema(c4, 9)
        e4_21 = _ema(c4, 21)
        if e4_9[-1] and e4_21[-1]:
            trend_6h = "UP" if e4_9[-1] > e4_21[-1] else "DOWN"

    market_regime = _classify_market(closes_1h, ema9, ema21, adx_1h)

    # ── Scoring (+BUY / −SELL) ────────────────────────────────────────────────
    score: float = 0.0
    reasons: list[str] = []
    indicators_triggered: list[str] = []

    # RSI (±1.5)
    if rsi_val is not None:
        if rsi_val < 32:
            score += 1.5
            reasons.append(f"RSI oversold at {rsi_val:.1f} — reversal zone")
            indicators_triggered.append("RSI")
        elif rsi_val < 45:
            score += 0.7
            reasons.append(f"RSI recovering ({rsi_val:.1f}) — momentum building")
            indicators_triggered.append("RSI")
        elif rsi_val > 68:
            score -= 1.5
            reasons.append(f"RSI overbought at {rsi_val:.1f} — pullback risk")
            indicators_triggered.append("RSI")
        elif rsi_val > 55:
            score -= 0.7
            reasons.append(f"RSI elevated ({rsi_val:.1f}) — losing steam")

    # MACD crossover (±2.0)
    if macd_h_cur is not None and macd_h_prev is not None:
        if macd_h_prev < 0 and macd_h_cur >= 0:
            score += 2.0
            reasons.append("MACD histogram bullish crossover (negative → positive)")
            indicators_triggered.append("MACD")
        elif macd_h_prev > 0 and macd_h_cur <= 0:
            score -= 2.0
            reasons.append("MACD histogram bearish crossover (positive → negative)")
            indicators_triggered.append("MACD")
        elif macd_h_cur > 0 and macd_h_cur > macd_h_prev:
            score += 1.0
            reasons.append(f"MACD histogram expanding bullishly ({macd_h_cur:.2f})")
        elif macd_h_cur < 0 and macd_h_cur < macd_h_prev:
            score -= 1.0
            reasons.append(f"MACD histogram expanding bearishly ({macd_h_cur:.2f})")

    # Bollinger Bands (±1.5)
    if bb_u and bb_l and bb_m:
        bb_width = bb_u - bb_l
        bb_pos = (current_price - bb_l) / bb_width if bb_width else 0.5
        if bb_pos < 0.15:
            score += 1.5
            reasons.append(f"Price at lower BB ({bb_pos*100:.0f}% position) — buy zone")
            indicators_triggered.append("BB")
        elif bb_pos < 0.30:
            score += 0.8
            reasons.append("Price near lower BB — potential bounce")
        elif bb_pos > 0.85:
            score -= 1.5
            reasons.append(f"Price at upper BB ({bb_pos*100:.0f}% position) — sell zone")
            indicators_triggered.append("BB")
        elif bb_pos > 0.70:
            score -= 0.8
            reasons.append("Price near upper BB — resistance ahead")

    # EMA alignment (±2.0) + golden/death cross (±1.5)
    if e9 and e21 and e50:
        if e9 > e21 > e50 and current_price > e9:
            score += 2.0
            reasons.append("Full EMA alignment (9>21>50) — confirmed uptrend")
            indicators_triggered.append("EMA")
        elif e9 > e21 and current_price > e21:
            score += 1.0
            reasons.append(f"EMA9 ({e9:.4f}) above EMA21 ({e21:.4f}) — short-term bullish")
        elif e9 < e21 < e50 and current_price < e9:
            score -= 2.0
            reasons.append("Full EMA alignment (9<21<50) — confirmed downtrend")
            indicators_triggered.append("EMA")
        elif e9 < e21 and current_price < e21:
            score -= 1.0
            reasons.append(f"EMA9 ({e9:.4f}) below EMA21 ({e21:.4f}) — short-term bearish")
        # Golden/Death cross (4-bar look-back)
        if len(ema9) > 4 and len(ema21) > 4:
            e9_prev  = ema9[-4]
            e21_prev = ema21[-4]
            if e9_prev and e21_prev:
                if e9_prev < e21_prev and e9 > e21:
                    score += 1.5
                    reasons.append("Golden cross forming (EMA9 crossing above EMA21)")
                    indicators_triggered.append("CROSS")
                elif e9_prev > e21_prev and e9 < e21:
                    score -= 1.5
                    reasons.append("Death cross forming (EMA9 crossing below EMA21)")
                    indicators_triggered.append("CROSS")

    # Volume confirmation (±0.8)
    if vol_ratio > 1.8:
        direction_bonus = 0.8 if score > 0 else -0.8
        score += direction_bonus
        reasons.append(f"Volume spike {vol_ratio:.1f}× avg — confirms directional move")
        indicators_triggered.append("VOL")
    elif vol_ratio > 1.4:
        reasons.append(f"Above-average volume ({vol_ratio:.1f}×) — interest increasing")

    # Stochastic RSI (±1.0)
    if stoch_val is not None:
        if stoch_val < 20:
            score += 1.0
            reasons.append(f"Stoch RSI {stoch_val:.1f} — deep oversold")
            indicators_triggered.append("StochRSI")
        elif stoch_val > 80:
            score -= 1.0
            reasons.append(f"Stoch RSI {stoch_val:.1f} — overbought")
            indicators_triggered.append("StochRSI")

    # 6h trend (±1.5)
    if trend_6h == "UP":
        score += 1.5
        reasons.append("6h EMA trend bullish — higher timeframe supports longs")
        indicators_triggered.append("6H")
    elif trend_6h == "DOWN":
        score -= 1.5
        reasons.append("6h EMA trend bearish — higher timeframe favors shorts")
        indicators_triggered.append("6H")

    # Support/Resistance (±1.0)
    dist_to_support = (current_price - support) / current_price * 100
    dist_to_resist  = (resistance - current_price) / current_price * 100
    if dist_to_support < 1.5:
        score += 1.0
        reasons.append(f"Price near {dist_to_support:.1f}% above support ({support:.4f})")
    if dist_to_resist < 1.5:
        score -= 1.0
        reasons.append(f"Price near {dist_to_resist:.1f}% below resistance ({resistance:.4f})")

    # ADX strength filter
    if adx_1h > 30:
        reasons.append(f"ADX {adx_1h:.1f} — strong trend in progress")
    elif adx_1h < 15:
        reasons.append(f"ADX {adx_1h:.1f} — low trend strength, ranging market")
        if abs(score) > 1:
            score *= 0.7  # attenuate trend signals in ranging markets

    # News sentiment (±0.8)
    news_sentiment, news_score = _news_sentiment_score(pair)
    if news_score != 0:
        score += news_score * 0.8
        reasons.append(f"News sentiment: {news_sentiment.lower()}")

    # ── Strategy profile adjustment / gating ─────────────────────────────────
    features = {
        "market_regime": market_regime,
        "trend_6h": trend_6h,
        "rsi": rsi_val or 50.0,
        "stoch": stoch_val or 50.0,
        "bb_pos": bb_pos if bb_u and bb_l and bb_m else 0.5,
        "vol_ratio": vol_ratio,
        "adx": adx_1h,
        "atr_pct": atr_pct,
        "dist_to_resist": dist_to_resist,
        "dist_to_support": dist_to_support,
        "dist_to_e21_pct": dist_to_e21_pct,
        "ema_bull_stack": bool(e9 and e21 and e50 and e9 > e21 > e50),
        "ema_bear_stack": bool(e9 and e21 and e50 and e9 < e21 < e50),
        "current_price": current_price,
        "recent_high": recent_high_20,
        "recent_low": recent_low_20,
        "bb_width_pct": bb_width_pct,
        "bb_width_prev_avg": bb_width_prev_avg,
        "was_squeezed": bb_width_pct <= bb_width_prev_avg * 1.15 if bb_width_prev_avg else False,
    }
    score, hard_reject, profile_label = _apply_strategy_profile(
        pair, strategy_ctx, features, score, reasons, indicators_triggered, news_score,
    )
    if hard_reject:
        return None

    # ── Threshold gate ────────────────────────────────────────────────────────
    min_signal_score = float(strategy_ctx.get("config", {}).get("min_signal_score", 2.5))
    if abs(score) < min_signal_score:
        return None

    side     = "BUY" if score > 0 else "SELL"
    abs_score = abs(score)

    # ── Trade setup from ATR ──────────────────────────────────────────────────
    if side == "BUY":
        entry_low  = _sfround(current_price * 0.9995)
        entry_high = _sfround(current_price + atr * 0.35)
        stop_loss  = _sfround(current_price - atr * 1.5)
        tp1        = min(_sfround(current_price + atr * 1.2), _sfround(resistance * 0.998))
        tp2        = _sfround(current_price + atr * 2.5)
    else:
        entry_high = _sfround(current_price * 1.0005)
        entry_low  = _sfround(current_price - atr * 0.35)
        stop_loss  = _sfround(current_price + atr * 1.5)
        tp1        = max(_sfround(current_price - atr * 1.2), _sfround(support * 1.002))
        tp2        = _sfround(current_price - atr * 2.5)

    max_loss_pct      = abs(current_price - stop_loss) / current_price * 100
    max_gain_pct_tp1  = abs(tp1 - current_price) / current_price * 100
    max_gain_pct_tp2  = abs(tp2 - current_price) / current_price * 100
    rr                = max_gain_pct_tp1 / max_loss_pct if max_loss_pct else 0

    if rr < float(strategy_ctx.get("min_rr", 0.65)):
        return None

    tp_pct = float(strategy_ctx.get("tp_pct", 1.0) or 1.0)
    cycle_minutes = int(strategy_ctx.get("cycle_interval_minutes", 5) or 5)
    confidence = _strategy_aware_confidence(abs_score, tp_pct, cycle_minutes)
    LOGGER.debug(
        "[Signal] %s strategy-aware confidence: base_score=%.1f, tp=%.2f%%, cycle=%sm → conf=%s%%",
        pair, abs_score, tp_pct, cycle_minutes, confidence,
    )

    # ── Hold time ─────────────────────────────────────────────────────────────
    style = str(strategy_ctx.get("signal_style") or "generic")
    if style in {"micro_scalp", "tight_scalp", "standard_scalp"}:
        hold_time = "15m–2h"
    elif style == "range_reversion":
        hold_time = "30m–4h"
    elif style == "meme_momentum":
        hold_time = "30m–8h"
    elif adx_1h > 28:
        hold_time = "2–6h" if abs_score < 6 else "4–12h"
    elif abs_score >= 7:
        hold_time = "3–8h"
    else:
        hold_time = "1–4h"

    # ── Dynamic strategy name ─────────────────────────────────────────────────
    strat_parts = []
    if "CROSS" in indicators_triggered:
        strat_parts.append("EMA Golden/Death Cross")
    elif "EMA" in indicators_triggered:
        strat_parts.append("EMA Trend Alignment")
    if "MACD" in indicators_triggered:
        strat_parts.append("MACD Crossover")
    if "RSI" in indicators_triggered and "BB" in indicators_triggered:
        strat_parts.append("RSI+BB Reversal")
    elif "RSI" in indicators_triggered:
        strat_parts.append("RSI Bounce")
    elif "BB" in indicators_triggered:
        strat_parts.append("BB Band Play")
    if "6H" in indicators_triggered:
        strat_parts.append("Multi-TF Confluence")
    if "VOL" in indicators_triggered:
        strat_parts.append("Volume Breakout")
    if not strat_parts:
        strat_parts.append("Multi-Indicator Scan")

    strategy_name = " + ".join(strat_parts[:3])
    if news_score > 0:
        strategy_name += " [+News]"
    elif news_score < 0:
        strategy_name += " [-News]"

    if profile_label:
        strategy_name = f"{profile_label} | {strategy_name}"

    return {
        "pair": pair,
        "side": side,
        "strategy": strategy_name,
        "strategy_profile": strategy_ctx.get("name", "default"),
        "strategy_display_name": strategy_ctx.get("display_name", strategy_ctx.get("name", "Default")),
        "strategy_family": strategy_ctx.get("signal_style", "generic"),
        "market_regime": market_regime,
        "current_price": current_price,
        "entry_low": entry_low,
        "entry_high": entry_high,
        "tp1": tp1,
        "tp2": tp2,
        "stop_loss": stop_loss,
        "rr_ratio": round(rr, 2),
        "max_gain_tp1_pct": round(max_gain_pct_tp1, 2),
        "max_gain_tp2_pct": round(max_gain_pct_tp2, 2),
        "max_loss_pct": round(max_loss_pct, 2),
        "hold_time": hold_time,
        "confidence": confidence,
        "signal_score": round(abs_score, 1),
        "raw_score": round(score, 2),
        "news_sentiment": news_sentiment,
        "reasons": reasons[:6],
        "indicators": list(set(indicators_triggered)),
        "atr_pct": round(atr_pct, 3),
        "volume_ratio": round(vol_ratio, 2),
        "adx": round(adx_1h, 1),
        "entry_timeframe": strategy_ctx.get("entry_timeframe", "1h"),
        "trend_timeframe": strategy_ctx.get("trend_timeframe", "6h"),
        "generated_at": datetime.now(timezone.utc).isoformat(),
        # AI-enrichment placeholders — filled by ai_enrich_signals()
        "ai_thesis": "",
        "ai_confidence_adj": 0,
    }


# ═══════════════════════════════════════════════════════════════════════════════
#  AI Enrichment (LLM callables injected by caller)
# ═══════════════════════════════════════════════════════════════════════════════

def ai_enrich_signals(
    signals: list[dict],
    chat_auth_fn: Callable,
    chat_post_fn: Callable,
    normalize_model_fn: Callable,
) -> list[dict]:
    """
    Ask the LLM for a 1-2 sentence trade thesis + confidence adjustment per signal.
    Mutates and returns the same list. Always safe to call — falls back silently.
    """
    if not signals:
        return signals

    try:
        auth = chat_auth_fn()
        if not auth:
            return signals
        provider, token = auth
        model = normalize_model_fn(provider, "gpt-4o")

        signal_summaries = [
            {
                "pair": s["pair"],
                "side": s["side"],
                "market_regime": s["market_regime"],
                "score": s["signal_score"],
                "confidence": s["confidence"],
                "rr": s["rr_ratio"],
                "atr_pct": s["atr_pct"],
                "adx": s["adx"],
                "volume_ratio": s["volume_ratio"],
                "news": s["news_sentiment"],
                "indicators": s["indicators"],
                "reasons": s["reasons"],
                "strategy": s["strategy"],
                "strategy_profile": s.get("strategy_profile", "default"),
                "strategy_family": s.get("strategy_family", "generic"),
                "entry_low": s["entry_low"],
                "entry_high": s["entry_high"],
                "tp1": s["tp1"],
                "tp2": s["tp2"],
                "stop_loss": s["stop_loss"],
                "max_gain_tp2_pct": s["max_gain_tp2_pct"],
                "max_loss_pct": s["max_loss_pct"],
                "hold_time": s["hold_time"],
            }
            for s in signals
        ]

        system_prompt = (
            "You are a professional crypto trading analyst. "
            "For EACH signal, produce a concise trade thesis (1-2 sentences) and a confidence "
            "adjustment integer in [-12, 12] reflecting how strong the setup is beyond pure "
            "technicals (consider market regime, R:R, volume, news sentiment). "
            "Return STRICT JSON array matching input order: "
            '[{"pair":"BTC/USD","thesis":"...","conf_delta":5}]. No markdown, no prose.'
        )

        resp = chat_post_fn(provider, token, {
            "model": model,
            "messages": [
                {"role": "system", "content": system_prompt},
                {"role": "user", "content": json.dumps({"signals": signal_summaries})},
            ],
            "temperature": 0.1,
            "max_tokens": 600,
        }, stream=False, timeout=45)

        if resp.status_code >= 300:
            return signals

        raw = resp.json()["choices"][0]["message"]["content"]
        try:
            result = json.loads(raw)
        except Exception:
            m = re.search(r'\[.*\]', raw, re.DOTALL)
            result = json.loads(m.group(0)) if m else []

        ai_list = result if isinstance(result, list) else result.get("signals", result.get("items", []))
        ai_map: dict[str, dict] = {
            item["pair"]: item
            for item in (ai_list if isinstance(ai_list, list) else [])
            if isinstance(item, dict) and "pair" in item
        }

        for sig in signals:
            ai = ai_map.get(sig["pair"], {})
            sig["ai_thesis"] = str(ai.get("thesis", "")).strip()
            try:
                delta = max(-12, min(12, int(float(ai.get("conf_delta", 0)))))
            except Exception:
                delta = 0
            sig["ai_confidence_adj"] = delta
            if delta:
                sig["confidence"] = max(0, min(99, sig["confidence"] + delta))

    except Exception as exc:
        LOGGER.warning("AI signal enrichment failed: %s", exc)

    return signals


# ═══════════════════════════════════════════════════════════════════════════════
#  Parallel Scanner
# ═══════════════════════════════════════════════════════════════════════════════

def scan(
    symbols: Optional[list[str]] = None,
    top_n: int = 3,
    ai_enrich: bool = True,
    chat_auth_fn: Optional[Callable] = None,
    chat_post_fn: Optional[Callable] = None,
    normalize_model_fn: Optional[Callable] = None,
    workers: int = 8,
    update_ui_cache: bool = True,  # False when called from the Autonomous Agent
) -> dict:
    """
    Scan a set of symbols (defaults to priority list from Coinbase) in parallel.
    Returns a dict suitable for both /api/signals/scan and the Autonomous Agent.

      top_n          : how many signals to return (3 for UI scan, 5+ for agent)
      ai_enrich      : whether to call LLM for thesis + confidence adj
      chat_*_fn      : injected callables (needed when ai_enrich=True)
      workers        : ThreadPoolExecutor size
    """
    import ccxt  # local import to keep ai_engine free of ccxt at module level

    strategy_ctx = _get_active_strategy_context()
    autonomous_candidate_contexts = _get_autonomous_candidate_contexts(strategy_ctx)

    if symbols is None:
        try:
            ex_probe = ccxt.coinbase({"enableRateLimit": True})
            ex_probe.load_markets()
            all_markets = ex_probe.markets or {}
            all_usd = [
                sym for sym, m in all_markets.items()
                if m.get("active")
                and m.get("quote") in ("USD", "USDT")
                and m.get("type", "spot") == "spot"
            ]
            priority = [s for s in all_usd if s.split("/")[0] in PRIORITY_BASES]
            others   = [s for s in all_usd if s.split("/")[0] not in PRIORITY_BASES]
            all_usd_list = priority + [s for s in others if s not in priority]
            symbols, strategy_ctx, autonomous_candidate_contexts = _select_symbols_for_strategy(all_usd_list)
        except Exception as exc:
            LOGGER.error("Failed to load Coinbase markets: %s", exc)
            return {
                "signals": [], "scanned": 0, "top_n": top_n,
                "generated_at": datetime.now(timezone.utc).isoformat(),
                "error": str(exc),
            }

    scanned = len(symbols)
    signals_out: list[dict] = []

    def _fetch_one(sym: str) -> Optional[dict]:
        try:
            # 7 s per request (×2 fetches = 14 s max per pair).
            # With 8 workers and 65 pairs: ceil(65/8)×14 s ≈ 126 s — well within the 240 s ceiling.
            _ex = ccxt.coinbase({"enableRateLimit": True, "timeout": 7000})
            if _is_autonomous_strategy(strategy_ctx) and autonomous_candidate_contexts:
                LOGGER.debug("[SignalEngine] Autonomous strategy evaluation: %s across %d candidate strategies", sym, len(autonomous_candidate_contexts))
                return _generate_autonomous_signal(sym, _ex, strategy_ctx, autonomous_candidate_contexts)

            entry_tf = str(strategy_ctx.get("entry_timeframe", "1h"))
            trend_tf = str(strategy_ctx.get("trend_timeframe", "6h"))
            LOGGER.debug("[SignalEngine] Fresh OHLCV fetch: %s (%s+%s)", sym, entry_tf, trend_tf)
            ohlcv_entry = _ex.fetch_ohlcv(sym, entry_tf, limit=120)
            ohlcv_trend = _ex.fetch_ohlcv(sym, trend_tf, limit=60)
            return generate_single(sym, ohlcv_entry, ohlcv_trend, strategy_ctx=strategy_ctx)
        except Exception:
            return None

    LOGGER.info("SignalEngine.scan: scanning %d symbols with %d workers", scanned, workers)
    pool = ThreadPoolExecutor(max_workers=workers)
    try:
        futs = {pool.submit(_fetch_one, sym): sym for sym in symbols}
        try:
            for fut in as_completed(futs, timeout=240):
                try:
                    sig = fut.result()
                    if sig:
                        signals_out.append(sig)
                except Exception:
                    pass
        except (TimeoutError, FuturesTimeoutError):
            # Python 3.9: concurrent.futures.TimeoutError != built-in TimeoutError
            # Collect whatever finished, cancel the rest, and continue gracefully.
            LOGGER.warning(
                "SignalEngine: scan timed out after 240 s — collected %d signals so far "
                "(%d pairs still pending). Partial results will be used.",
                len(signals_out),
                sum(1 for f in futs if not f.done()),
            )
            for fut, sym in futs.items():
                if fut.done() and not fut.cancelled():
                    try:
                        sig = fut.result(timeout=0)
                        if sig and sig not in signals_out:
                            signals_out.append(sig)
                    except Exception:
                        pass
                elif not fut.done():
                    fut.cancel()   # ask thread pool to not start pending futures
    finally:
        # cancel_futures=True (Python 3.9+) stops any queued-but-not-started futures;
        # wait=False avoids blocking here — threads already running will finish on their own.
        pool.shutdown(wait=False, cancel_futures=True)

    min_confidence = int(strategy_ctx.get("min_confidence", 0) or 0)
    if min_confidence > 0:
        signals_out = [s for s in signals_out if int(s.get("confidence", 0)) >= min_confidence]

    # Sort: confidence desc, then R:R desc
    signals_out.sort(key=lambda s: (s["confidence"], s["rr_ratio"]), reverse=True)
    signals_out = signals_out[:top_n]

    # AI enrichment
    if ai_enrich and chat_auth_fn and chat_post_fn and normalize_model_fn:
        signals_out = ai_enrich_signals(signals_out, chat_auth_fn, chat_post_fn, normalize_model_fn)

    result = {
        "signals": signals_out,
        "scanned": scanned,
        "top_n": top_n,
        "strategy_profile": strategy_ctx.get("name", "default"),
        "autonomous_mode": _is_autonomous_strategy(strategy_ctx),
        "candidate_strategies": [ctx.get("name") for ctx in autonomous_candidate_contexts],
        "generated_at": datetime.now(timezone.utc).isoformat(),
    }

    # Update module-level cache so /api/signals/latest always has fresh data
    # Agent scans write to AGENT_LAST_SCAN only — they do NOT overwrite the UI cache
    global LAST_SCAN, AGENT_LAST_SCAN
    if update_ui_cache:
        LAST_SCAN = result
    else:
        AGENT_LAST_SCAN = result
    LOGGER.info(
        "SignalEngine.scan done: %d signals from %d pairs",
        len(signals_out), scanned,
    )
    return result
