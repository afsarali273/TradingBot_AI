from __future__ import annotations

import json
import logging
import os
import tempfile
from dataclasses import dataclass
from pathlib import Path

try:
    from dotenv import load_dotenv
except Exception:  # pragma: no cover
    def load_dotenv(*_args, **_kwargs):
        return False

load_dotenv()

BASE_DIR = Path(__file__).resolve().parent.parent
USER_DATA_DIR = BASE_DIR / "user_data"
LOG_DIR = BASE_DIR / "logs"
DATA_DIR = USER_DATA_DIR / "data"

AI_STRATEGY_FILE = USER_DATA_DIR / "ai_strategy.json"
SIGNALS_FILE = USER_DATA_DIR / "signals.json"
PAIRLIST_FILE = USER_DATA_DIR / "pairlist.json"
FREQTRADE_CONFIG_FILE = USER_DATA_DIR / "config.json"
GITHUB_OAUTH_TOKEN_FILE = USER_DATA_DIR / "github_oauth_token.json"
DECISIONS_LOG_FILE = LOG_DIR / "ai_decisions.jsonl"

LOG_DIR.mkdir(parents=True, exist_ok=True)
DATA_DIR.mkdir(parents=True, exist_ok=True)


def setup_logging() -> None:
    """Configure logging with rotation to prevent unbounded log file growth.
    
    Rotation policy:
      • Max file size: 10 MB per log file
      • Backups: 5 rotated files kept (*.log.1, *.log.2, etc.)
      • Total disk usage: ~60 MB max per log file (10MB × 6 files)
    """
    from logging.handlers import RotatingFileHandler
    
    # Rotating file handler: 10MB max, 5 backups
    file_handler = RotatingFileHandler(
        LOG_DIR / "ai_engine.log",
        maxBytes=10 * 1024 * 1024,  # 10 MB
        backupCount=5,
        encoding="utf-8"
    )
    
    logging.basicConfig(
        level=logging.INFO,
        format="%(asctime)s | %(levelname)s | %(name)s | %(message)s",
        handlers=[
            file_handler,
            logging.StreamHandler(),
        ],
    )


@dataclass
class RuntimeConfig:
    dry_run: bool
    stake_currency: str
    stake_amount: float
    max_open_trades: int
    confidence_threshold: float
    max_daily_loss: float
    max_daily_profit: float
    github_client_id: str
    github_client_secret: str
    github_oauth_redirect_uri: str
    github_models_model: str
    github_token: str
    openai_api_key: str
    openai_model: str


RUNTIME = RuntimeConfig(
    dry_run=os.getenv("DRY_RUN", "true").lower() == "true",
    stake_currency=os.getenv("STAKE_CURRENCY", "USD"),
    stake_amount=float(os.getenv("STAKE_AMOUNT", "100")),
    max_open_trades=int(os.getenv("MAX_OPEN_TRADES", "3")),
    confidence_threshold=float(os.getenv("CONFIDENCE_THRESHOLD", "0.7")),
    max_daily_loss=float(os.getenv("MAX_DAILY_LOSS", "0.01")),
    max_daily_profit=float(os.getenv("MAX_DAILY_PROFIT", "0.05")),
    github_client_id=os.getenv("GITHUB_CLIENT_ID", ""),
    github_client_secret=os.getenv("GITHUB_CLIENT_SECRET", ""),
    github_oauth_redirect_uri=os.getenv("GITHUB_OAUTH_REDIRECT_URI", "http://127.0.0.1:8090/auth/github/callback"),
    github_models_model=os.getenv("GITHUB_MODELS_MODEL", "openai/gpt-4o-mini"),
    github_token=os.getenv("GITHUB_TOKEN", ""),
    openai_api_key=os.getenv("OPENAI_API_KEY", ""),
    openai_model=os.getenv("OPENAI_MODEL", "gpt-4o-mini"),
)


def write_json(path: Path, payload: dict | list) -> None:
    """
    Atomic JSON write to prevent partial reads between AI producer and strategy consumer.
    """
    path.parent.mkdir(parents=True, exist_ok=True)
    with tempfile.NamedTemporaryFile("w", delete=False, dir=path.parent, encoding="utf-8") as tmp:
        json.dump(payload, tmp, indent=2)
        tmp.flush()
        os.fsync(tmp.fileno())
        temp_name = tmp.name
    os.replace(temp_name, path)


def read_json(path: Path, default: dict | list) -> dict | list:
    if not path.exists():
        return default
    try:
        with path.open("r", encoding="utf-8") as f:
            return json.load(f)
    except Exception:
        return default


def append_jsonl(path: Path, payload: dict) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    with path.open("a", encoding="utf-8") as f:
        f.write(json.dumps(payload))
        f.write("\n")
