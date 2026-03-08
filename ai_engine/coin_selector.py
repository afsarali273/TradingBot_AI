from __future__ import annotations

import logging
from concurrent.futures import ThreadPoolExecutor, as_completed
from statistics import mean
from typing import Any

from data_engine.candle_fetcher import CandleFetcher

LOGGER = logging.getLogger(__name__)

# Comprehensive list of known meme coins on Coinbase (auto-updated list)
# This list is used for volatility boost scoring - MCP tool discovers trending memes dynamically
MEME_TICKERS = {
    # Major meme coins
    "DOGE/USD", "SHIB/USD", "PEPE/USD", "WIF/USD", "BONK/USD", "FLOKI/USD",
    # Political & trending memes
    "TRUMP/USD", "MAGA/USD", "TREMP/USD",
    # Dog-themed memes
    "DOGE/USDT", "SHIB/USDT", "FLOKI/USDT", "BONK/USDT",
    # Frog & animal memes
    "PEPE/USDT", "WIF/USDT",
    # Newer/emerging memes (add as they get listed on Coinbase)
    "MEME/USD", "WOJAK/USD", "LADYS/USD", "TURBO/USD",
    "BABYDOGE/USD", "KISHU/USD", "ELON/USD", "AKITA/USD",
    # Cat memes
    "MEW/USD", "POPCAT/USD",
}
MIN_QUOTE_VOL = 250_000.0


class CoinSelector:
    def __init__(self) -> None:
        self.fetcher = CandleFetcher(exchange_name="coinbase")

    def _score_ticker(self, symbol: str, ticker: dict[str, Any], volatility: float, move_pct: float) -> float:
        quote_vol = float(ticker.get("quoteVolume") or 0)
        pct = abs(float(ticker.get("percentage") or move_pct))
        
        is_meme = symbol in MEME_TICKERS
        
        # Meme coins: prioritize volatility over volume
        # Higher volatility → higher boost (1.2x to 1.8x range)
        if is_meme:
            # Volatility-dependent boost: base 1.2x + up to 0.6x for high volatility
            volatility_factor = min(volatility * 100, 1.0)  # Cap at 1.0 for extreme volatility
            meme_boost = 1.2 + (0.6 * volatility_factor)
            # Weight volatility 3x higher for meme coins (0.6 vs 0.2)
            raw = (0.30 * quote_vol) + (0.60 * volatility * 1_000_000) + (0.10 * pct * 10_000)
        else:
            # Standard coins: balanced scoring
            meme_boost = 1.0
            raw = (0.55 * quote_vol) + (0.25 * volatility * 1_000_000) + (0.20 * pct * 10_000)
        
        return meme_boost * raw

    def _volatility_and_move(self, symbol: str) -> tuple[float, float]:
        try:
            df = self.fetcher.fetch_ohlcv(symbol, timeframe="1m", limit=120)
            if df.empty:
                return 0.0, 0.0
            returns = df["close"].pct_change().fillna(0.0)
            volatility = float(returns.std())
            move_pct = float(abs((df["close"].iloc[-1] / df["close"].iloc[0]) - 1.0) * 100)
            return volatility, move_pct
        except Exception:
            return 0.0, 0.0

    def top_coins(self, limit: int = 5) -> list[str]:
        all_tickers = self.fetcher.fetch_tickers()
        candidates: list[tuple[str, float]] = []

        usd_symbols = set(self.fetcher.usd_spot_symbols())
        if not usd_symbols:
            usd_symbols = {s for s in all_tickers if s.endswith("/USD")}

        # Pre-filter by quote volume for speed.
        volumes: list[tuple[str, float]] = []
        for symbol, ticker in all_tickers.items():
            if symbol not in usd_symbols:
                continue
            quote_vol = float(ticker.get("quoteVolume") or 0.0)
            if quote_vol < MIN_QUOTE_VOL:
                continue
            volumes.append((symbol, quote_vol))

        volumes.sort(key=lambda x: x[1], reverse=True)
        shortlist = [s for s, _ in volumes[:40]]

        for symbol in shortlist:
            ticker = all_tickers.get(symbol, {})
            volatility, move_pct = self._volatility_and_move(symbol)
            score = self._score_ticker(symbol, ticker, volatility, move_pct)
            if score > 0:
                candidates.append((symbol, score))

        candidates.sort(key=lambda x: x[1], reverse=True)
        top = [c[0] for c in candidates[:limit]]

        # Keep meme candidates in rotation when they meet basic liquidity requirements.
        meme_eligible = [
            s
            for s, v in volumes
            if s in MEME_TICKERS and v >= MIN_QUOTE_VOL and s not in top
        ]
        while len(top) < limit and meme_eligible:
            top.append(meme_eligible.pop(0))

        # Final fallback for startup/network edge cases.
        if not top:
            top = list(MEME_TICKERS)[:limit]

        avg_vol = mean([v for _, v in volumes[:10]]) if volumes else 0.0
        LOGGER.info("Top coins selected: %s | avg_top10_quote_vol=%.2f", top, avg_vol)
        return top

    def top_from_candidates(self, candidates: list[str], limit: int = 10) -> list[str]:
        """
        Deep-evaluate a pre-filtered candidate list (e.g. from the MCP tool) and
        return the best `limit` coins using the same live scoring as top_coins():
          • Real-time ticker: quote volume + 24h % change
          • Live 1-min OHLCV: intraday volatility + net move %
          • Meme-coin boost for high-momentum meme coins

        This is Stage 2 of the pipeline:
          MCP (20 trending/news coins) → CoinSelector.top_from_candidates() → signal scanner

        Args:
            candidates: list of Coinbase symbols like ["BTC/USD", "ETH/USD", ...]
            limit: how many to return (default 10, scanner will further filter)

        Returns:
            Sorted list of the best `limit` symbols from the candidates.
        """
        if not candidates:
            LOGGER.warning("[CoinSelector] top_from_candidates called with empty list — returning empty")
            return []

        # Fetch live tickers for ALL candidates in one call (much faster than per-symbol)
        try:
            all_tickers = self.fetcher.fetch_tickers()
        except Exception as exc:
            LOGGER.warning("[CoinSelector] Could not fetch tickers: %s — returning candidates as-is", exc)
            return candidates[:limit]

        scored: list[tuple[str, float]] = []
        fallback_untickered: list[str] = []

        # Pre-filter by liquidity before expensive OHLCV fetches
        ohlcv_needed: list[str] = []
        for symbol in candidates:
            ticker = all_tickers.get(symbol, {})
            quote_vol = float(ticker.get("quoteVolume") or 0.0)
            if ticker and quote_vol < MIN_QUOTE_VOL:
                LOGGER.debug("[CoinSelector] %s skipped — quote vol %.0f < %.0f", symbol, quote_vol, MIN_QUOTE_VOL)
                continue
            if ticker:
                ohlcv_needed.append(symbol)
            else:
                fallback_untickered.append(symbol)

        # Fetch OHLCV in parallel (was sequential — ~2s×30 coins = 60s → now ~3s total)
        def _score_one(symbol: str) -> tuple[str, float]:
            ticker = all_tickers.get(symbol, {})
            quote_vol = float(ticker.get("quoteVolume") or 0.0)
            volatility, move_pct = self._volatility_and_move(symbol)
            score = self._score_ticker(symbol, ticker, volatility, move_pct)
            LOGGER.debug("[CoinSelector] %s → score=%.2f (vol=%.0f, stdev=%.4f, move=%.2f%%)",
                         symbol, score, quote_vol, volatility, move_pct)
            return symbol, score

        workers = min(len(ohlcv_needed), 12)   # cap at 12 parallel OHLCV fetches
        if workers > 0:
            with ThreadPoolExecutor(max_workers=workers) as pool:
                futs = {pool.submit(_score_one, sym): sym for sym in ohlcv_needed}
                for fut in as_completed(futs, timeout=30):
                    try:
                        sym, sc = fut.result()
                        scored.append((sym, sc))
                    except Exception as exc:
                        LOGGER.debug("[CoinSelector] OHLCV failed for %s: %s", futs[fut], exc)

        scored.sort(key=lambda x: x[1], reverse=True)
        result = [sym for sym, _ in scored[:limit]]

        # If scored list is short, pad with untickered candidates
        if len(result) < limit:
            for sym in fallback_untickered:
                if sym not in result:
                    result.append(sym)
                if len(result) >= limit:
                    break

        LOGGER.info(
            "[CoinSelector] Deep-scored %d candidates → selected %d: %s",
            len(candidates), len(result),
            [s.split("/")[0] for s in result],
        )
        return result
