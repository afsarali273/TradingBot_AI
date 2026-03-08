from __future__ import annotations

import sys
from datetime import datetime, timezone
from pathlib import Path

BASE_DIR = Path(__file__).resolve().parents[1]
if str(BASE_DIR) not in sys.path:
    sys.path.insert(0, str(BASE_DIR))

from ai_engine.config import (
    AI_STRATEGY_FILE,
    FREQTRADE_CONFIG_FILE,
    PAIRLIST_FILE,
    SIGNALS_FILE,
    read_json,
    write_json,
)


def main() -> None:
    now = datetime.now(timezone.utc).isoformat()

    pairs = ["DOGE/USD", "PEPE/USD", "SHIB/USD", "BONK/USD", "FLOKI/USD"]

    write_json(
        AI_STRATEGY_FILE,
        {
            "pairs": pairs,
            "timeframe": "1m",
            "target_profit": 0.01,
            "stop_loss": 0.01,
            "confidence_threshold": 0.7,
            "max_daily_loss": 0.01,
            "max_daily_profit": 0.05,
            "updated_at": now,
        },
    )

    write_json(
        SIGNALS_FILE,
        {
            "generated_at": now,
            "signals": [
                {
                    "coin": "DOGE-USD",
                    "action": "BUY",
                    "entry": 0.082,
                    "take_profit": 0.08282,
                    "stop_loss": 0.08118,
                    "take_profit_ratio": 0.01,
                    "stop_loss_ratio": 0.01,
                    "confidence": 0.78,
                    "sentiment": 0.4,
                    "reason": {
                        "rsi": 33.2,
                        "trend": "up",
                        "volume_spike": True,
                        "momentum": 0.006,
                        "volatility": 0.012,
                    },
                }
            ],
        },
    )

    write_json(PAIRLIST_FILE, {"pairs": pairs})
    cfg = read_json(FREQTRADE_CONFIG_FILE, default={})
    if isinstance(cfg, dict):
        exchange = cfg.setdefault("exchange", {})
        exchange["pair_whitelist"] = pairs
        write_json(FREQTRADE_CONFIG_FILE, cfg)

    print("Bootstrap files + pair whitelist written.")


if __name__ == "__main__":
    main()
