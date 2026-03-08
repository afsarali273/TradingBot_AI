"""
Autonomous AI Trading Agent
============================
Fully independent market research, multi-factor analysis, and paper trade execution
with no human intervention required. All decisions are logged with full rationale.

Cycle:
  1. Receive pre-computed signals + research context from caller
  2. Ask LLM to make independent BUY/SELL/HOLD decision per signal
  3. Execute approved paper trades
  4. Log full decision trace (including AI reasoning)
"""
from __future__ import annotations

import json
import logging
import re
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Callable

BASE_DIR = Path(__file__).resolve().parent.parent
AGENT_LOG_FILE    = BASE_DIR / "logs" / "agent_decisions.jsonl"
AGENT_ACTIVITY_LOG = BASE_DIR / "logs" / "agent_activity.log"
AGENT_STATE_FILE  = BASE_DIR / "user_data" / "agent_state.json"
AGENT_PARAMS_FILE = BASE_DIR / "user_data" / "agent_params.json"

LOGGER = logging.getLogger(__name__)

# ── Dedicated rotating file handler for agent_activity.log ───────────────────
# Rotation: 10MB max size, 5 backups (total ~60MB max for agent logs)
AGENT_ACTIVITY_LOG.parent.mkdir(parents=True, exist_ok=True)
from logging.handlers import RotatingFileHandler
_agent_fh = RotatingFileHandler(
    AGENT_ACTIVITY_LOG,
    maxBytes=10 * 1024 * 1024,  # 10 MB
    backupCount=5,
    encoding="utf-8"
)
_agent_fh.setLevel(logging.DEBUG)
_agent_fh.setFormatter(
    logging.Formatter("%(asctime)s [%(levelname)s] %(name)s: %(message)s",
                      datefmt="%Y-%m-%d %H:%M:%S")
)
if not any(isinstance(h, RotatingFileHandler) and
           getattr(h, "baseFilename", "") == str(AGENT_ACTIVITY_LOG)
           for h in LOGGER.handlers):
    LOGGER.addHandler(_agent_fh)
LOGGER.setLevel(logging.DEBUG)
# ─────────────────────────────────────────────────────────────────────────────

# Default autonomous agent parameters (overridden by agent_params.json)
DEFAULT_PARAMS = {
    "max_per_trade_usd": 500.0,
    "min_confidence": 45,
    "min_rr": 0.85,
    "approved_regimes": ["UPTREND", "DOWNTREND", "RANGING"],
    "auto_execute": True,
    "auto_cycle_minutes": 30,
    "max_open_positions": 3,
    "risk_per_trade_pct": 0.01,
    # Minimum minutes a position must be held before the agent can close it.
    # TP/SL auto-close is NOT affected — it always fires immediately when targets are hit.
    "min_hold_minutes": 120,
}


def _load_params() -> dict:
    """Load agent parameters from multiple sources (priority order):
    1. DEFAULT_PARAMS (base defaults)
    2. agent_params.json (user overrides)
    3. Active strategy (takes precedence for matching keys)
    """
    # Start with defaults
    params = dict(DEFAULT_PARAMS)
    
    # Layer 2: Load from agent_params.json if exists
    try:
        if AGENT_PARAMS_FILE.exists():
            params.update(json.loads(AGENT_PARAMS_FILE.read_text()))
    except Exception:
        pass
    
    # Layer 3: Overlay active strategy parameters (highest priority)
    try:
        from ai_engine.strategy_manager import get_strategy_manager
        sm = get_strategy_manager()
        strategy_params = {
            "max_per_trade_usd": sm.get_max_per_trade(),
            "min_confidence": sm.get_min_confidence(),
            "min_rr": sm.get_min_rr(),
            "min_hold_minutes": sm.get_min_hold_minutes(),
            "approved_regimes": sm.get_approved_regimes() or params.get("approved_regimes", DEFAULT_PARAMS["approved_regimes"]),
            "max_open_positions": int(sm.get("max_open_positions", params.get("max_open_positions", DEFAULT_PARAMS["max_open_positions"]))),
            "risk_per_trade_pct": float(sm.get("risk_per_trade_pct", params.get("risk_per_trade_pct", DEFAULT_PARAMS["risk_per_trade_pct"]))),
        }
        params.update(strategy_params)
    except Exception:
        pass  # Fail gracefully if strategy manager not available
    
    return params


def _save_params(params: dict) -> None:
    AGENT_PARAMS_FILE.parent.mkdir(parents=True, exist_ok=True)
    AGENT_PARAMS_FILE.write_text(json.dumps(params, indent=2))


def _load_portfolio_snapshot() -> dict[str, Any]:
    portfolio_file = BASE_DIR / "user_data" / "paper_portfolio.json"
    try:
        if portfolio_file.exists():
            return json.loads(portfolio_file.read_text())
    except Exception:
        pass
    return {
        "cash": 10_000.0,
        "initial_cash": 10_000.0,
        "positions": {},
        "trades": [],
    }


def _parse_market_regime_summary(raw: Any) -> dict[str, Any]:
    if isinstance(raw, dict):
        return raw
    if not raw:
        return {}
    try:
        return json.loads(str(raw))
    except Exception:
        return {}


def _clamp(value: float, low: float, high: float) -> float:
    return max(low, min(high, value))


class AutonomousAgent:
    """
    Fully autonomous trading agent.

    Usage (from FastAPI endpoint):
        agent = AutonomousAgent()
        result = agent.run_cycle(
            signals=signals_list,
            research=research_dict,
            chat_auth_fn=_chat_auth,
            chat_post_fn=_chat_post,
            normalize_model_fn=_normalize_model_name,
            paper_exec_fn=_exec_paper_trade,
        )
    """

    def __init__(self) -> None:
        self.params = _load_params()

    def _trade_intent(self, portfolio: dict[str, Any], pair: str, action: str) -> str:
        pos = (portfolio.get("positions") or {}).get(pair)
        qty = float((pos or {}).get("qty") or 0.0)
        action = action.upper()
        if action == "BUY":
            if qty < 0:
                return "close_short"
            return "open_long"
        if action == "SELL":
            if qty > 0:
                return "close_long"
            return "open_short"
        return "hold"

    def _regime_allows_trade(self, decision: dict[str, Any], market_ctx: dict[str, Any]) -> tuple[bool, str]:
        dominant = str(market_ctx.get("dominant_regime") or "NEUTRAL").upper()
        strategy_family = str(decision.get("strategy_family") or "generic")
        action = str(decision.get("action") or "HOLD").upper()

        if action not in {"BUY", "SELL"}:
            return True, "No execution requested"

        if dominant == "RISK_OFF" and action == "BUY" and strategy_family in {"trend_pullback", "volatility_breakout", "meme_momentum", "trend_continuation", "position_swing"}:
            return False, f"Global regime {dominant} blocks long continuation-style entries"
        if dominant == "RANGE_BOUND" and strategy_family in {"trend_pullback", "volatility_breakout", "meme_momentum"}:
            return False, f"Global regime {dominant} favors mean reversion, not expansion/trend entries"
        if dominant == "RISK_ON" and action == "SELL" and strategy_family in {"range_reversion", "trend_pullback", "volatility_breakout"}:
            return False, f"Global regime {dominant} weakens discretionary short entries"
        return True, f"Global regime {dominant or 'NEUTRAL'} is compatible"

    def _compute_position_size(self, decision: dict[str, Any], portfolio: dict[str, Any], market_ctx: dict[str, Any]) -> tuple[float, str]:
        cash = float(portfolio.get("cash") or 0.0)
        equity = max(cash, float(portfolio.get("initial_cash") or cash or 0.0))
        base_size = float(self.params.get("max_per_trade_usd", 500.0))
        confidence = float(decision.get("confidence") or decision.get("signal", {}).get("confidence") or self.params.get("min_confidence", 45))
        rr_ratio = float(decision.get("rr_ratio") or decision.get("signal", {}).get("rr_ratio") or self.params.get("min_rr", 0.85))
        max_loss_pct = float(decision.get("max_loss_pct") or decision.get("signal", {}).get("max_loss_pct") or 1.2)
        strategy_family = str(decision.get("strategy_family") or "generic")
        action = str(decision.get("action") or "HOLD").upper()
        dominant = str(market_ctx.get("dominant_regime") or "NEUTRAL").upper()

        risk_budget_usd = equity * float(self.params.get("risk_per_trade_pct", 0.01))
        risk_based_cap = base_size
        if max_loss_pct > 0:
            risk_based_cap = risk_budget_usd / (max_loss_pct / 100.0)

        conf_mult = _clamp(confidence / max(float(self.params.get("min_confidence", 45)), 1.0), 0.75, 1.35)
        rr_mult = _clamp(rr_ratio / max(float(self.params.get("min_rr", 0.85)), 0.1), 0.80, 1.35)

        family_mult = {
            "trend_pullback": 1.10,
            "volatility_breakout": 1.00,
            "range_reversion": 0.85,
            "meme_momentum": 0.45,
            "trend_continuation": 0.95,
            "position_swing": 0.90,
            "standard_scalp": 0.75,
            "tight_scalp": 0.65,
            "micro_scalp": 0.50,
        }.get(strategy_family, 0.80)

        regime_mult = 1.0
        if dominant == "RISK_ON":
            regime_mult = 1.10 if action == "BUY" else 0.75
        elif dominant == "RISK_OFF":
            regime_mult = 0.70 if action == "BUY" else 1.00
        elif dominant == "RANGE_BOUND":
            regime_mult = 1.00 if strategy_family == "range_reversion" else 0.70

        raw_size = base_size * conf_mult * rr_mult * family_mult * regime_mult
        max_cash_fraction = 0.90 if strategy_family != "meme_momentum" else 0.50
        cash_cap = cash * max_cash_fraction
        final_size = min(raw_size, risk_based_cap, cash_cap, base_size * 1.5)
        final_size = max(50.0, final_size) if action in {"BUY", "SELL"} else 0.0

        rationale = (
            f"size=${final_size:.0f} from base=${base_size:.0f}, conf×{conf_mult:.2f}, rr×{rr_mult:.2f}, "
            f"family×{family_mult:.2f}, regime×{regime_mult:.2f}, risk_cap=${risk_based_cap:.0f}, cash_cap=${cash_cap:.0f}"
        )
        return round(final_size, 2), rationale

    # ── Public API ──────────────────────────────────────────────────────────

    def run_cycle(
        self,
        signals: list[dict],
        research: dict,
        chat_auth_fn: Callable,
        chat_post_fn: Callable,
        normalize_model_fn: Callable,
        paper_exec_fn: Callable,
    ) -> dict:
        """
        Full autonomous cycle:
          signals  : pre-scanned technical signals (from /api/signals/scan)
          research : market research context
          *_fn     : injected FastAPI helpers (avoids circular imports)
        """
        cycle_id = datetime.now(timezone.utc).strftime("%Y%m%dT%H%M%SZ")
        started = datetime.now(timezone.utc).isoformat()
        LOGGER.info("═" * 60)
        LOGGER.info("[Agent] Cycle %s STARTED — %d signal(s) received", cycle_id, len(signals))
        for sig in signals:
            LOGGER.info(
                "[Agent]   Input signal: %s %s | conf=%.0f%% | score=%.1f | regime=%s",
                sig.get("side", "?"), sig.get("pair", "?"),
                sig.get("confidence", 0), sig.get("signal_score", 0),
                sig.get("market_regime", "?"),
            )

        # Compact research snippets — persisted so Activity Center can show 20 cycles
        research_summary: dict[str, str] = {
            k: (str(v) or "")[:600].strip()
            for k, v in research.items() if v
        }

        result: dict[str, Any] = {
            "cycle_id": cycle_id,
            "started_at": started,
            "signals_received": len(signals),
            "scanned_pairs": [s.get("pair") for s in signals],
            "research_keys": list(research.keys()),
            "research_summary": research_summary,
            "decisions": [],
            "executions": [],
            "errors": [],
            "status": "running",
        }

        try:
            # Phase 1: AI decision-making
            decisions = self._ai_decide(
                signals, research,
                chat_auth_fn, chat_post_fn, normalize_model_fn,
            )
            result["decisions"] = decisions
            LOGGER.info("[Agent] Phase 1 complete — %d AI decision(s) made", len(decisions))
            for dec in decisions:
                action = dec.get("action", "HOLD")
                approved = dec.get("approved", False)
                LOGGER.info(
                    "[Agent]   Decision: %s %s | approved=%s | conf=%.0f%% | rationale=%s",
                    action, dec.get("pair", "?"),
                    approved,
                    dec.get("confidence", 0),
                    (dec.get("rationale") or dec.get("reason") or "—")[:120],
                )

            # Phase 2: Execute approved trades
            if self.params.get("auto_execute", True):
                executions = []
                portfolio = _load_portfolio_snapshot()
                market_ctx = _parse_market_regime_summary(research.get("market_regime"))
                for dec in decisions:
                    if dec.get("action") in ("BUY", "SELL") and dec.get("approved"):
                        try:
                            trade_intent = self._trade_intent(portfolio, dec["pair"], dec["action"])
                            if trade_intent.startswith("open"):
                                open_positions = len((portfolio.get("positions") or {}))
                                max_open_positions = int(self.params.get("max_open_positions", 3) or 3)
                                if open_positions >= max_open_positions:
                                    executions.append({
                                        "pair": dec["pair"],
                                        "action": dec["action"],
                                        "amount_usd": 0,
                                        "rationale": dec.get("rationale", ""),
                                        "result": {"ok": False, "skipped": True, "error": f"Max open positions reached ({open_positions}/{max_open_positions})"},
                                    })
                                    LOGGER.info("[Agent] ⊘ SKIPPED %s %s — max open positions reached", dec["action"], dec["pair"])
                                    continue

                            allowed, gate_reason = self._regime_allows_trade(dec, market_ctx)
                            if not allowed and trade_intent.startswith("open"):
                                executions.append({
                                    "pair": dec["pair"],
                                    "action": dec["action"],
                                    "amount_usd": 0,
                                    "rationale": dec.get("rationale", ""),
                                    "result": {"ok": False, "skipped": True, "error": gate_reason},
                                })
                                LOGGER.info("[Agent] ⊘ SKIPPED %s %s — %s", dec["action"], dec["pair"], gate_reason)
                                continue

                            sized_amount = float(dec.get("amount_usd") or self.params["max_per_trade_usd"])
                            size_note = ""
                            if trade_intent.startswith("open"):
                                sized_amount, size_note = self._compute_position_size(dec, portfolio, market_ctx)

                            exec_r = paper_exec_fn(
                                dec["pair"],
                                dec["action"].lower(),
                                sized_amount,
                                {
                                    "strategy_profile": dec.get("strategy_profile") or dec.get("signal", {}).get("strategy_profile"),
                                    "strategy_display_name": dec.get("strategy_display_name") or dec.get("signal", {}).get("strategy_display_name"),
                                    "strategy_family": dec.get("strategy_family") or dec.get("signal", {}).get("strategy_family"),
                                    "market_regime": dec.get("market_regime") or dec.get("signal", {}).get("market_regime"),
                                    "signal_confidence": dec.get("confidence") or dec.get("signal", {}).get("confidence"),
                                    "signal_score": dec.get("signal_score") or dec.get("signal", {}).get("signal_score"),
                                    "rr_ratio": dec.get("rr_ratio") or dec.get("signal", {}).get("rr_ratio"),
                                    "max_loss_pct": dec.get("max_loss_pct") or dec.get("signal", {}).get("max_loss_pct"),
                                    "size_note": size_note,
                                    "global_market_regime": market_ctx.get("dominant_regime"),
                                },
                            )
                            executions.append({
                                "pair": dec["pair"],
                                "action": dec["action"],
                                "amount_usd": sized_amount,
                                "rationale": dec.get("rationale", ""),
                                "sizing": size_note,
                                "result": exec_r,
                            })

                            portfolio = _load_portfolio_snapshot()
                            
                            # Enhanced logging for different execution outcomes
                            if exec_r.get("ok"):
                                LOGGER.info(
                                    "[Agent] ✓ EXECUTED %s %s $%.0f%s",
                                    dec["action"], dec["pair"],
                                    sized_amount,
                                    f" | {size_note}" if size_note else "",
                                )
                            elif exec_r.get("skipped"):
                                LOGGER.info(
                                    "[Agent] ⊘ SKIPPED %s %s — %s",
                                    dec["action"], dec["pair"],
                                    exec_r.get("error", "Duplicate or min_hold conflict"),
                                )
                            else:
                                LOGGER.warning(
                                    "[Agent] ✗ FAILED %s %s — %s",
                                    dec["action"], dec["pair"],
                                    exec_r.get("error", "Unknown error"),
                                )
                        except Exception as exec_err:
                            LOGGER.warning("[Agent] ✗ Execution FAILED %s %s: %s",
                                           dec["action"], dec["pair"], exec_err)
                            result["errors"].append(f"Exec {dec['pair']}: {exec_err}")
                result["executions"] = executions
                
                # Count execution outcomes
                success_count = len([e for e in executions if e.get("result", {}).get("ok")])
                skipped_count = len([e for e in executions if e.get("result", {}).get("skipped")])
                failed_count = len(executions) - success_count - skipped_count
                
                LOGGER.info(
                    "[Agent] Phase 2 complete — %d success, %d skipped, %d failed",
                    success_count, skipped_count, failed_count
                )

            result["status"] = "completed"
            result["ended_at"] = datetime.now(timezone.utc).isoformat()
            approved_count = len([d for d in decisions if d.get('approved')])
            exec_count = len(result.get('executions', []))
            success_count = len([e for e in result.get('executions', []) if e.get("result", {}).get("ok")])
            skipped_count = len([e for e in result.get('executions', []) if e.get("result", {}).get("skipped")])
            summary = (
                f"Processed {len(signals)} signals → {len(decisions)} AI decisions → "
                f"{approved_count} approved → {success_count} executed"
                + (f", {skipped_count} skipped" if skipped_count > 0 else "") + "."
            )
            result["summary"] = summary
            LOGGER.info("[Agent] Cycle %s COMPLETED — %s", cycle_id, summary)
            LOGGER.info("═" * 60)

        except Exception as exc:
            LOGGER.exception("[Agent] Cycle %s FAILED: %s", cycle_id, exc)
            result["status"] = "error"
            result["errors"].append(str(exc))
            result["ended_at"] = datetime.now(timezone.utc).isoformat()
            result["summary"] = f"Cycle failed: {exc}"
            LOGGER.info("═" * 60)

        self._save_state(result)
        self._append_log(result)
        return result

    def research_market(self, pairs: list[str]) -> dict:
        """
        Live market research using MCP tools — news, prices, macro context, Reddit.
        Called by the FastAPI endpoint before run_cycle().
        """
        from mcp_server.tools import get_crypto_news, get_crypto_price, get_market_regime, web_search

        bases = list({p.split("/")[0] for p in pairs if "/" in p})[:6]
        research: dict[str, str] = {}

        # Live prices
        try:
            research["prices"] = get_crypto_price(bases)
        except Exception as exc:
            research["prices"] = f"Price fetch error: {exc}"

        # News from outlets + Reddit (community sentiment)
        try:
            query = " ".join(bases[:3]) + " crypto trading signal"
            research["news"] = get_crypto_news(query, max_items=12)
        except Exception as exc:
            research["news"] = f"News fetch error: {exc}"

        # Reddit community pulse — separate targeted query for top coins
        try:
            reddit_query = " ".join(bases[:4]) + " price prediction today"
            research["reddit"] = get_crypto_news(reddit_query, max_items=8)
        except Exception as exc:
            research["reddit"] = f"Reddit fetch error: {exc}"

        # Macro sentiment
        try:
            macro_q = "crypto market risk sentiment today " + " ".join(bases[:2])
            research["macro"] = web_search(macro_q)
        except Exception as exc:
            research["macro"] = f"Macro search error: {exc}"

        try:
            regime_pairs = [p for p in ["BTC/USD", "ETH/USD", "SOL/USD"]]
            research["market_regime"] = get_market_regime(regime_pairs or None, timeframe="1h")
        except Exception as exc:
            research["market_regime"] = f"Market regime error: {exc}"

        LOGGER.info("[Agent] Market research collected — sections: %s",
                    ", ".join(research.keys()))
        return research

    def suggest_evolution(self, analytics: dict) -> dict:
        """
        Adaptive Strategy Evolution: propose parameter adjustments from performance data.
        """
        completed = analytics.get("completed_round_trips", 0)
        if completed < 5:
            return {
                "suggestions": ["Need at least 5 completed round-trip trades for evolution analysis."],
                "adjustments": {},
                "applied": False,
            }

        params = _load_params()
        suggestions = []
        adjustments: dict[str, Any] = {}

        win_rate = analytics.get("win_rate", 0)
        pf = analytics.get("profit_factor")
        pair_stats = analytics.get("pair_stats", {})

        # Confidence threshold
        if win_rate < 38:
            new_conf = min(params["min_confidence"] + 10, 70)
            suggestions.append(
                f"Win rate {win_rate:.1f}% is below target. "
                f"Raising min_confidence: {params['min_confidence']}% → {new_conf}%."
            )
            adjustments["min_confidence"] = new_conf
        elif win_rate > 68 and completed >= 10:
            new_conf = max(params["min_confidence"] - 5, 35)
            suggestions.append(
                f"Win rate {win_rate:.1f}% is strong. "
                f"Lowering min_confidence: {params['min_confidence']}% → {new_conf}% for more opportunities."
            )
            adjustments["min_confidence"] = new_conf

        # Profit factor
        if pf is not None and pf < 1.0:
            new_rr = min(params["min_rr"] + 0.2, 1.5)
            suggestions.append(
                f"Profit factor {pf:.2f} < 1.0 (losing money). "
                f"Raising min R:R: {params['min_rr']} → {new_rr}."
            )
            adjustments["min_rr"] = new_rr
        elif pf is not None and pf > 2.5 and completed >= 10:
            new_size = min(params["max_per_trade_usd"] * 1.25, 1000)
            suggestions.append(
                f"Profit factor {pf:.2f} is excellent. "
                f"Increasing position size: ${params['max_per_trade_usd']:.0f} → ${new_size:.0f}."
            )
            adjustments["max_per_trade_usd"] = new_size

        # Underperforming pairs
        for pair, stats in pair_stats.items():
            if stats["trades"] >= 3 and stats["wins"] == 0:
                suggestions.append(
                    f"{pair}: 0 wins over {stats['trades']} trades — flagging for avoidance."
                )
                adjustments[f"avoid_{pair.replace('/', '_')}"] = True

        if not suggestions:
            suggestions.append("Performance is within normal parameters. No adjustments needed.")

        # Apply adjustments
        applied = False
        if adjustments:
            for k, v in adjustments.items():
                if not k.startswith("avoid_"):
                    params[k] = v
            _save_params(params)
            self.params = params
            applied = True

        return {"suggestions": suggestions, "adjustments": adjustments, "applied": applied}

    # ── Private helpers ──────────────────────────────────────────────────────

    def _ai_decide(
        self,
        signals: list[dict],
        research: dict,
        chat_auth_fn: Callable,
        chat_post_fn: Callable,
        normalize_model_fn: Callable,
    ) -> list[dict]:
        """LLM-driven autonomous decision engine."""
        try:
            auth = chat_auth_fn()
            if not auth:
                LOGGER.warning("No auth available — using heuristic decisions")
                return self._heuristic_decide(signals)

            provider, token = auth
            model = normalize_model_fn(provider, "gpt-4o")

            SYSTEM_PROMPT = (
                "You are an autonomous crypto trading AI agent operating without human oversight. "
                "You receive technical signals with multi-indicator confluence scores, live market research "
                "(news, prices, macro context), and risk constraints. "
                "For EACH signal, independently decide BUY, SELL, or HOLD based on:\n"
                "  • Signal confidence >= {min_conf}%\n"
                "  • R:R ratio >= {min_rr}\n"
                "  • Strategy family fit (trend pullback, breakout, range reversion, meme momentum, etc.)\n"
                "  • Market regime, volume confirmation, ADX trend strength\n"
                "  • Global market regime snapshot, news sentiment, and macro context\n"
                "  • Current portfolio risk (max ${max_usd} per trade)\n"
                "Reject trades that fight the stated strategy family or approved regimes unless evidence is overwhelming.\n"
                "Approve only high-conviction setups. When in doubt, HOLD.\n"
                "Return STRICT JSON array — one object per signal: "
                '[{{"pair":"BTC/USD","action":"BUY|SELL|HOLD","approved":true|false,'
                '"amount_usd":500,"confidence_assessment":"strong|moderate|weak",'
                '"rationale":"2-3 sentence independent reasoning",'
                '"risk_note":"primary risk factor",'
                '"expected_outcome":"expected P&L scenario"}}]. No markdown, no prose.'
            ).format(
                min_conf=self.params["min_confidence"],
                min_rr=self.params["min_rr"],
                max_usd=self.params["max_per_trade_usd"],
            )

            user_content = json.dumps({
                "signals": [
                    {k: v for k, v in s.items() if k in (
                        "pair", "side", "confidence", "rr_ratio", "signal_score",
                        "market_regime", "strategy_profile", "strategy_display_name", "strategy_family",
                        "entry_timeframe", "trend_timeframe", "ai_thesis", "reasons", "indicators",
                        "entry_low", "entry_high", "tp1", "tp2", "stop_loss",
                        "max_gain_tp2_pct", "max_loss_pct", "hold_time",
                        "adx", "volume_ratio", "news_sentiment",
                    )}
                    for s in signals
                ],
                "research": {
                    "prices": (research.get("prices") or "")[:1000],
                    "news":   (research.get("news")   or "")[:1500],
                    "reddit": (research.get("reddit") or "")[:1000],
                    "macro":  (research.get("macro")  or "")[:800],
                    "market_regime": (research.get("market_regime") or "")[:1200],
                },
                "constraints": {
                    "max_per_trade_usd":  self.params["max_per_trade_usd"],
                    "min_confidence_pct": self.params["min_confidence"],
                    "min_rr_ratio":       self.params["min_rr"],
                    "approved_regimes":   self.params.get("approved_regimes", []),
                },
            }, default=str)

            resp = chat_post_fn(provider, token, {
                "model": model,
                "messages": [
                    {"role": "system", "content": SYSTEM_PROMPT},
                    {"role": "user", "content": user_content},
                ],
                "temperature": 0.05,
                "max_tokens": 900,
            }, stream=False, timeout=45)

            if resp.status_code < 300:
                raw = resp.json()["choices"][0]["message"]["content"].strip()
                try:
                    parsed = json.loads(raw)
                    if isinstance(parsed, list):
                        LOGGER.info("AI returned %d decisions", len(parsed))
                        return self._attach_signal_metadata(signals, parsed)
                except json.JSONDecodeError:
                    m = re.search(r'\[.*\]', raw, re.DOTALL)
                    if m:
                        parsed = json.loads(m.group(0))
                        if isinstance(parsed, list):
                            return self._attach_signal_metadata(signals, parsed)
            else:
                LOGGER.warning("AI decision endpoint returned %d", resp.status_code)

        except Exception as exc:
            LOGGER.warning("AI decision failed: %s — falling back to heuristics", exc)

        return self._heuristic_decide(signals)

    def _attach_signal_metadata(self, signals: list[dict], decisions: list[dict]) -> list[dict]:
        signal_map = {s.get("pair"): s for s in signals}
        enriched: list[dict] = []
        for decision in decisions:
            sig = signal_map.get(decision.get("pair"), {})
            merged = dict(decision)
            if sig:
                merged.setdefault("strategy_profile", sig.get("strategy_profile"))
                merged.setdefault("strategy_display_name", sig.get("strategy_display_name"))
                merged.setdefault("strategy_family", sig.get("strategy_family"))
                merged.setdefault("market_regime", sig.get("market_regime"))
                merged.setdefault("signal_score", sig.get("signal_score"))
                merged.setdefault("rr_ratio", sig.get("rr_ratio"))
                merged.setdefault("max_loss_pct", sig.get("max_loss_pct"))
                merged.setdefault("signal", {
                    "strategy_profile": sig.get("strategy_profile"),
                    "strategy_display_name": sig.get("strategy_display_name"),
                    "strategy_family": sig.get("strategy_family"),
                    "market_regime": sig.get("market_regime"),
                    "signal_score": sig.get("signal_score"),
                    "confidence": sig.get("confidence"),
                    "rr_ratio": sig.get("rr_ratio"),
                    "max_loss_pct": sig.get("max_loss_pct"),
                })
            enriched.append(merged)
        return enriched

    def _heuristic_decide(self, signals: list[dict]) -> list[dict]:
        """
        Rule-based fallback when LLM is unavailable.
        Uses all indicator data available in the signal — same factors the LLM considers.
        """
        decisions = []
        min_conf = self.params["min_confidence"]
        min_rr   = self.params["min_rr"]
        approved_regimes = set(self.params.get("approved_regimes",
                                               ["UPTREND", "DOWNTREND", "RANGING"]))

        for s in signals:
            conf    = s.get("confidence", 0)
            rr      = s.get("rr_ratio", 0)
            score   = s.get("signal_score", 0)
            adx     = s.get("adx", 0)
            vol_r   = s.get("volume_ratio", 1.0)
            regime  = s.get("market_regime", "NEUTRAL")
            news    = s.get("news_sentiment", "NEUTRAL")
            side    = s.get("side", "BUY")

            # Multi-factor gate (mirrors LLM instructions)
            gate_conf   = conf >= min_conf
            gate_rr     = rr   >= min_rr
            gate_regime = regime in approved_regimes
            gate_vol    = vol_r >= 0.8          # at least 80% of normal volume
            gate_adx    = adx  >= 20            # meaningful trend strength
            gate_news   = news != "BEARISH" if side == "BUY" else news != "BULLISH"

            approved = gate_conf and gate_rr and gate_regime and gate_vol

            # Build a human-readable rationale listing each factor
            factors = [
                f"conf={conf:.0f}% {'✓' if gate_conf else '✗ <'+str(min_conf)+'%'}",
                f"R:R={rr:.2f} {'✓' if gate_rr else '✗ <'+str(min_rr)}",
                f"regime={regime} {'✓' if gate_regime else '✗ not in approved'}",
                f"vol={vol_r:.2f}x {'✓' if gate_vol else '✗ <0.8x'}",
                f"ADX={adx:.1f} {'✓' if gate_adx else '⚠ weak trend'}",
                f"news={news} {'✓' if gate_news else '⚠ adverse'}",
                f"score={score:.1f}",
            ]
            verdict = "Trade approved — multi-factor heuristic pass." if approved \
                      else "Held — one or more gates failed (see rationale)."

            decisions.append({
                "pair":    s["pair"],
                "action":  side if approved else "HOLD",
                "approved": approved,
                "amount_usd": self.params["max_per_trade_usd"],
                "strategy_profile": s.get("strategy_profile"),
                "strategy_display_name": s.get("strategy_display_name"),
                "strategy_family": s.get("strategy_family"),
                "market_regime": s.get("market_regime"),
                "signal_score": s.get("signal_score"),
                "rr_ratio": s.get("rr_ratio"),
                "max_loss_pct": s.get("max_loss_pct"),
                "signal": {
                    "strategy_profile": s.get("strategy_profile"),
                    "strategy_display_name": s.get("strategy_display_name"),
                    "strategy_family": s.get("strategy_family"),
                    "market_regime": s.get("market_regime"),
                    "signal_score": s.get("signal_score"),
                    "confidence": s.get("confidence"),
                    "rr_ratio": s.get("rr_ratio"),
                    "max_loss_pct": s.get("max_loss_pct"),
                },
                "confidence_assessment": (
                    "strong" if conf >= 65 else "moderate" if conf >= 48 else "weak"
                ),
                "rationale": f"{verdict} | " + " | ".join(factors),
                "risk_note": (
                    f"Max loss: {s.get('max_loss_pct', 0):.2f}% | "
                    f"ADX {'strong' if adx >= 25 else 'moderate' if adx >= 20 else 'weak'} trend"
                ),
                "expected_outcome": (
                    f"TP1 +{s.get('max_gain_tp1_pct', 0):.2f}% / "
                    f"TP2 +{s.get('max_gain_tp2_pct', 0):.2f}% / "
                    f"SL −{s.get('max_loss_pct', 0):.2f}%"
                ),
                "source": "heuristic",
            })

            LOGGER.info(
                "[Agent][Heuristic] %s %s → %s | %s",
                side, s["pair"],
                "APPROVED" if approved else "HOLD",
                " | ".join(factors),
            )

        return decisions

    # ── Persistence ──────────────────────────────────────────────────────────

    def _save_state(self, cycle: dict) -> None:
        state = {
            "last_cycle": cycle,
            "params": self.params,
            "updated_at": datetime.now(timezone.utc).isoformat(),
        }
        try:
            AGENT_STATE_FILE.parent.mkdir(parents=True, exist_ok=True)
            AGENT_STATE_FILE.write_text(json.dumps(state, indent=2))
        except Exception as exc:
            LOGGER.warning("Failed to save agent state: %s", exc)

    def _append_log(self, cycle: dict) -> None:
        try:
            AGENT_LOG_FILE.parent.mkdir(parents=True, exist_ok=True)
            with open(AGENT_LOG_FILE, "a", encoding="utf-8") as f:
                f.write(json.dumps(cycle, default=str) + "\n")
        except Exception as exc:
            LOGGER.warning("Failed to append agent log: %s", exc)

    # ── Static helpers ────────────────────────────────────────────────────────

    @staticmethod
    def load_state() -> dict:
        """Load the last persisted agent state."""
        try:
            if AGENT_STATE_FILE.exists():
                return json.loads(AGENT_STATE_FILE.read_text())
        except Exception:
            pass
        return {}

    @staticmethod
    def load_logs(limit: int = 20) -> list[dict]:
        """Load recent decision logs in reverse-chronological order."""
        logs: list[dict] = []
        try:
            if AGENT_LOG_FILE.exists():
                lines = AGENT_LOG_FILE.read_text(encoding="utf-8").strip().splitlines()
                for line in reversed(lines):
                    try:
                        logs.append(json.loads(line))
                    except Exception:
                        pass
                    if len(logs) >= limit:
                        break
        except Exception:
            pass
        return logs

    @staticmethod
    def get_params() -> dict:
        return _load_params()

    @staticmethod
    def update_params(updates: dict) -> dict:
        params = _load_params()
        params.update(updates)
        _save_params(params)
        return params
