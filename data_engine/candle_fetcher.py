from __future__ import annotations

import logging
from typing import Any

import ccxt
import pandas as pd

LOGGER = logging.getLogger(__name__)


class CandleFetcher:
    def __init__(self, exchange_name: str = "coinbase") -> None:
        self.exchange = getattr(ccxt, exchange_name)({"enableRateLimit": True})
        self._markets_loaded = False

    def load_markets(self) -> None:
        if not self._markets_loaded:
            self.exchange.load_markets()
            self._markets_loaded = True

    def fetch_ohlcv(self, pair: str, timeframe: str = "1m", limit: int = 200) -> pd.DataFrame:
        self.load_markets()
        data = self.exchange.fetch_ohlcv(pair, timeframe=timeframe, limit=limit)
        df = pd.DataFrame(data, columns=["timestamp", "open", "high", "low", "close", "volume"])
        df["timestamp"] = pd.to_datetime(df["timestamp"], unit="ms", utc=True)
        return df

    def fetch_tickers(self) -> dict[str, Any]:
        self.load_markets()
        return self.exchange.fetch_tickers()

    def usd_spot_symbols(self) -> list[str]:
        self.load_markets()
        symbols: list[str] = []
        for symbol, market in self.exchange.markets.items():
            if market.get("spot") and market.get("quote") == "USD" and market.get("active", True):
                symbols.append(symbol)
        return sorted(symbols)
