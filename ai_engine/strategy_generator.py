from __future__ import annotations

import logging
from datetime import datetime, timezone
from typing import Optional

import ai_engine.signal_engine as _SE
from ai_engine.config import (
    AI_STRATEGY_FILE,
    DECISIONS_LOG_FILE,
    FREQTRADE_CONFIG_FILE,
    PAIRLIST_FILE,
    RUNTIME,
    SIGNALS_FILE,
    append_jsonl,
    read_json,
    write_json,
)
from ai_engine.llm_advisor import LLMAdvisor

LOGGER = logging.getLogger(__name__)


class StrategyGenerator:
    """Generates trade signals and Freqtrade strategy files.

    Signal generation is fully delegated to ``ai_engine.signal_engine`` which
    runs a 10-indicator confluence model.  The legacy ``generate_signals``
    method is kept for backward-compat but now wraps the engine.
    """

    def __init__(self) -> None:
        self.llm = LLMAdvisor()

    # ── Legacy confidence helpers kept for external callers ──────────────────
    def _base_confidence(self, item: dict, sent: float) -> float:
        """Simple heuristic confidence (legacy — engine scoring preferred)."""
        score = 0.0
        score += 0.28 if item["rsi"] < 35 else 0.0
        score += 0.20 if item["trend"] == "up" else 0.0
        score += 0.17 if bool(item["volume_spike"]) else 0.0
        score += 0.20 if item["momentum"] > 0 else 0.0
        score += 0.10 if sent > 0 else 0.0
        score += 0.05 if item.get("macd", 0.0) > item.get("macd_signal", 0.0) else 0.0
        return max(min(score, 1.0), 0.0)

    def _action(self, item: dict, confidence: float) -> str:
        overbought = item["rsi"] > 70
        bearish = item["trend"] == "down" and item["momentum"] < 0
        if overbought or bearish:
            return "SELL"
        if confidence >= RUNTIME.confidence_threshold:
            return "BUY"
        return "HOLD"

    # ── Primary path: engine-based signal generation ─────────────────────────
    def generate_signals_from_engine(
        self,
        pairs: Optional[list[str]] = None,
        top_n: int = 10,
        ai_enrich: bool = True,
    ) -> dict:
        """Run the canonical signal_engine scan and persist results.

        This is the preferred entry-point.  It uses the full 10-indicator
        confluence model, optional LLM enrichment, and updates the shared
        ``_SE.LAST_SCAN`` cache so the UI's ``/api/signals/latest`` endpoint
        always reflects scheduler-generated signals too.
        """
        result = _SE.scan(
            symbols=pairs,
            top_n=top_n,
            ai_enrich=ai_enrich,
            chat_auth_fn=self.llm._chat_auth if hasattr(self.llm, "_chat_auth") else None,
            chat_post_fn=self.llm._chat_post if hasattr(self.llm, "_chat_post") else None,
            normalize_model_fn=None,
            workers=8,
        )
        # Persist to signals.json so Freqtrade / other integrations can read it
        write_json(SIGNALS_FILE, result)
        LOGGER.info(
            "Engine signals written — %d signals from %d pairs scanned",
            len(result.get("signals", [])),
            result.get("scanned", 0),
        )
        append_jsonl(
            DECISIONS_LOG_FILE,
            {
                "ts": datetime.now(timezone.utc).isoformat(),
                "event": "signals_generated",
                "source": "signal_engine",
                "count": len(result.get("signals", [])),
                "scanned": result.get("scanned", 0),
            },
        )
        return result

    # ── Backward-compat wrapper ───────────────────────────────────────────────
    def generate_signals(self, analyses: list[dict], sentiment: dict[str, float]) -> dict:
        """Backward-compat entry-point.

        Extracts pair symbols from *analyses*, delegates to the canonical
        signal_engine scan, and persists the result.  The richer engine output
        supersedes the old simple-scoring output.
        """
        # Derive pair list from MarketAnalyzer analyses (coin field = "BTC-USD")
        pairs: list[str] = [
            item["coin"].replace("-", "/")
            for item in analyses
            if "coin" in item
        ]
        if not pairs:
            pairs = None  # let engine use PRIORITY_BASES
        return self.generate_signals_from_engine(pairs=pairs, top_n=len(analyses) or 10)

    def generate_ai_strategy(self, top_pairs: list[str]) -> dict:
        payload = {
            "pairs": top_pairs,
            "timeframe": "1m",
            "target_profit": 0.01,
            "stop_loss": 0.01,
            "confidence_threshold": RUNTIME.confidence_threshold,
            "max_daily_loss": RUNTIME.max_daily_loss,
            "max_daily_profit": RUNTIME.max_daily_profit,
            "updated_at": datetime.now(timezone.utc).isoformat(),
        }
        write_json(AI_STRATEGY_FILE, payload)
        write_json(PAIRLIST_FILE, {"pairs": top_pairs})
        self._sync_freqtrade_pair_whitelist(top_pairs)
        LOGGER.info("AI strategy written to %s", AI_STRATEGY_FILE)
        append_jsonl(
            DECISIONS_LOG_FILE,
            {
                "ts": datetime.now(timezone.utc).isoformat(),
                "event": "strategy_updated",
                "pairs": top_pairs,
            },
        )
        return payload

    def _sync_freqtrade_pair_whitelist(self, pairs: list[str]) -> None:
        cfg = read_json(FREQTRADE_CONFIG_FILE, default={})
        if not isinstance(cfg, dict):
            return
        exchange = cfg.setdefault("exchange", {})
        exchange["pair_whitelist"] = pairs
        write_json(FREQTRADE_CONFIG_FILE, cfg)
