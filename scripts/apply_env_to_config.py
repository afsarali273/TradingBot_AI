from __future__ import annotations

import json
import os
from pathlib import Path

try:
    from dotenv import load_dotenv
except Exception:  # pragma: no cover
    def load_dotenv(*_args, **_kwargs):
        return False

BASE_DIR = Path(__file__).resolve().parents[1]
CONFIG_PATH = BASE_DIR / "user_data" / "config.json"


def main() -> None:
    load_dotenv(BASE_DIR / ".env")

    if not CONFIG_PATH.exists():
        raise SystemExit(f"Missing config file: {CONFIG_PATH}")

    with CONFIG_PATH.open("r", encoding="utf-8") as f:
        cfg = json.load(f)

    cfg["dry_run"] = os.getenv("DRY_RUN", "true").lower() == "true"
    cfg["stake_currency"] = os.getenv("STAKE_CURRENCY", "USD")
    cfg["stake_amount"] = float(os.getenv("STAKE_AMOUNT", "100"))
    cfg["max_open_trades"] = int(os.getenv("MAX_OPEN_TRADES", "3"))

    exchange = cfg.setdefault("exchange", {})
    exchange["key"] = os.getenv("COINBASE_KEY", "")
    exchange["secret"] = os.getenv("COINBASE_SECRET", "")
    exchange["password"] = os.getenv("COINBASE_PASSPHRASE", "")

    with CONFIG_PATH.open("w", encoding="utf-8") as f:
        json.dump(cfg, f, indent=2)

    print(f"Updated {CONFIG_PATH}")


if __name__ == "__main__":
    main()
