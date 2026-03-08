from __future__ import annotations

import logging
from statistics import mean
from typing import Any

from data_engine.candle_fetcher import CandleFetcher
from data_engine.indicators import enrich_indicators, summarize_latest

LOGGER = logging.getLogger(__name__)


class MarketAnalyzer:
    def __init__(self) -> None:
        self.fetcher = CandleFetcher(exchange_name="coinbase")

    def _classify_pair_regime(self, latest: dict[str, Any]) -> str:
        trend_strength = float(latest.get("trend_strength_pct") or 0.0)
        rsi = float(latest.get("rsi") or 50.0)
        bb_width = float(latest.get("bb_width_pct") or 0.0)
        bb_pos = float(latest.get("bb_position") or 0.5)
        price_vs_trend = float(latest.get("price_vs_ema_trend_pct") or 0.0)

        if trend_strength >= 1.25 and price_vs_trend > 0.5 and rsi >= 52:
            return "UPTREND"
        if trend_strength >= 1.25 and price_vs_trend < -0.5 and rsi <= 48:
            return "DOWNTREND"
        if bb_width <= 4.0 and 0.2 <= bb_pos <= 0.8:
            return "RANGING"
        if bb_width >= 7.0 and price_vs_trend > 1.0:
            return "BREAKOUT"
        if bb_width >= 7.0 and price_vs_trend < -1.0:
            return "BREAKDOWN"
        return "NEUTRAL"

    def _setup_bias(self, latest: dict[str, Any]) -> str:
        regime = latest.get("regime", "NEUTRAL")
        rsi = float(latest.get("rsi") or 50.0)
        bb_pos = float(latest.get("bb_position") or 0.5)
        volume_ratio = float(latest.get("volume_ratio") or 1.0)

        if regime in {"UPTREND", "BREAKOUT"} and rsi < 62:
            return "trend_pullback_long"
        if regime in {"DOWNTREND", "BREAKDOWN"} and rsi > 38:
            return "trend_short"
        if regime == "RANGING" and bb_pos < 0.25:
            return "range_reversion_long"
        if regime == "RANGING" and bb_pos > 0.75:
            return "range_reversion_short"
        if volume_ratio > 1.6:
            return "watch_breakout"
        return "wait"

    def analyze_pairs(self, pairs: list[str], timeframe: str = "1h") -> list[dict]:
        analyses: list[dict] = []
        for pair in pairs:
            try:
                df = self.fetcher.fetch_ohlcv(pair, timeframe=timeframe, limit=240)
                if df.empty:
                    continue
                enriched = enrich_indicators(df)
                latest = summarize_latest(enriched, pair.replace("/", "-"))
                latest["regime"] = self._classify_pair_regime(latest)
                latest["setup_bias"] = self._setup_bias(latest)
                analyses.append(latest)
            except Exception as exc:
                LOGGER.exception("Failed to analyze %s: %s", pair, exc)
        LOGGER.info("Market analyses generated for %d/%d pairs", len(analyses), len(pairs))
        return analyses

    def market_regime_summary(
        self,
        pairs: list[str] | None = None,
        timeframe: str = "1h",
    ) -> dict[str, Any]:
        focus_pairs = pairs or ["BTC/USD", "ETH/USD", "SOL/USD", "XRP/USD"]
        analyses = self.analyze_pairs(focus_pairs, timeframe=timeframe)
        if not analyses:
            return {
                "timeframe": timeframe,
                "dominant_regime": "UNKNOWN",
                "breadth": 0.0,
                "risk_score": 0.0,
                "leaders": [],
                "pairs": [],
            }

        bullish = sum(1 for a in analyses if a.get("regime") in {"UPTREND", "BREAKOUT"})
        bearish = sum(1 for a in analyses if a.get("regime") in {"DOWNTREND", "BREAKDOWN"})
        ranging = sum(1 for a in analyses if a.get("regime") == "RANGING")
        breadth = (bullish - bearish) / len(analyses)
        risk_score = mean(
            [
                float(a.get("trend_strength_pct") or 0.0) * 8.0
                + float(a.get("volume_ratio") or 1.0) * 10.0
                + float(a.get("atr_pct") or 0.0) * 6.0
                for a in analyses
            ]
        )

        dominant_regime = "NEUTRAL"
        if bullish >= max(bearish, ranging) and breadth > 0.2:
            dominant_regime = "RISK_ON"
        elif bearish > bullish and abs(breadth) > 0.2:
            dominant_regime = "RISK_OFF"
        elif ranging >= max(bullish, bearish):
            dominant_regime = "RANGE_BOUND"

        leaders = sorted(
            analyses,
            key=lambda item: (
                float(item.get("trend_strength_pct") or 0.0),
                float(item.get("momentum") or 0.0),
                float(item.get("volume_ratio") or 0.0),
            ),
            reverse=True,
        )[:3]

        return {
            "timeframe": timeframe,
            "dominant_regime": dominant_regime,
            "breadth": round(breadth, 3),
            "risk_score": round(risk_score, 2),
            "counts": {
                "bullish": bullish,
                "bearish": bearish,
                "ranging": ranging,
                "total": len(analyses),
            },
            "leaders": [a.get("coin") for a in leaders],
            "pairs": analyses,
        }
