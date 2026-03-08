from __future__ import annotations

import argparse
import logging
import signal
import threading
import time
from datetime import datetime, timezone

from apscheduler.schedulers.background import BackgroundScheduler
from apscheduler.triggers.cron import CronTrigger
from apscheduler.triggers.interval import IntervalTrigger

from ai_engine.coin_selector import CoinSelector
from ai_engine.config import AI_STRATEGY_FILE, read_json, setup_logging
from ai_engine.strategy_generator import StrategyGenerator
import ai_engine.signal_engine as _SE

LOGGER = logging.getLogger(__name__)

# ── Intervals ─────────────────────────────────────────────────────────────────
# Market analysis scans 50 coins × 2 timeframes (100 OHLCV calls) + 14 RSS
# feeds — this realistically takes 3–8 minutes depending on network latency.
# Running it every 1 min caused every execution to be "skipped" by APScheduler
# because the previous run never finished. 10 min is a safe, realistic cadence.
MARKET_ANALYSIS_INTERVAL_MINUTES = 10
MARKET_ANALYSIS_TIMEOUT_SECONDS  = 480   # 8 min hard limit — kills a hung scan

# Derive default pair list from canonical engine list (all USD pairs)
SELECTED_PAIRS: list[str] = sorted(
    [f"{base}/USD" for base in _SE.PRIORITY_BASES]
)


def _load_pairs_from_strategy_file() -> list[str]:
    cfg = read_json(AI_STRATEGY_FILE, default={})
    if isinstance(cfg, dict) and isinstance(cfg.get("pairs"), list):
        pairs = [str(p) for p in cfg["pairs"] if isinstance(p, str)]
        if pairs:
            return pairs
    return SELECTED_PAIRS


def run_coin_discovery() -> None:
    global SELECTED_PAIRS
    try:
        selector = CoinSelector()
        pairs = selector.top_coins(limit=5)
        if pairs:
            SELECTED_PAIRS = pairs
        StrategyGenerator().generate_ai_strategy(SELECTED_PAIRS)
        LOGGER.info("Coin discovery finished at %s", datetime.now(timezone.utc).isoformat())
    except Exception as exc:
        LOGGER.exception("Coin discovery failed: %s", exc)


def run_market_analysis() -> None:
    """Run a full signal scan via the canonical signal_engine (all priority pairs).

    Runs in a daemon thread with a hard timeout so a slow API or hung RSS feed
    cannot block APScheduler's worker pool indefinitely.
    """
    start = time.monotonic()
    result: dict = {}
    exc_holder: list = []

    def _worker() -> None:
        try:
            gen = StrategyGenerator()
            gen.generate_signals_from_engine(pairs=SELECTED_PAIRS, top_n=10, ai_enrich=True)
            result["ok"] = True
        except Exception as exc:
            exc_holder.append(exc)

    t = threading.Thread(target=_worker, daemon=True, name="market-analysis-worker")
    t.start()
    t.join(timeout=MARKET_ANALYSIS_TIMEOUT_SECONDS)

    elapsed = time.monotonic() - start
    if t.is_alive():
        LOGGER.warning(
            "Market analysis timed out after %.0f s — worker thread abandoned. "
            "Consider reducing SELECTED_PAIRS or increasing MARKET_ANALYSIS_TIMEOUT_SECONDS.",
            elapsed,
        )
    elif exc_holder:
        LOGGER.exception("Market analysis failed after %.1f s: %s", elapsed, exc_holder[0])
    else:
        LOGGER.info("Market analysis finished in %.1f s at %s", elapsed, datetime.now(timezone.utc).isoformat())


def run_strategy_update() -> None:
    try:
        StrategyGenerator().generate_ai_strategy(SELECTED_PAIRS)
        LOGGER.info("Strategy refresh finished at %s", datetime.now(timezone.utc).isoformat())
    except Exception as exc:
        LOGGER.exception("Strategy refresh failed: %s", exc)


def _parse_args() -> argparse.Namespace:
    parser = argparse.ArgumentParser(description="AI scheduler for crypto assistant.")
    parser.add_argument("--once", action="store_true", help="Run discovery and analysis once, then exit.")
    return parser.parse_args()


def main() -> None:
    global SELECTED_PAIRS
    args = _parse_args()
    setup_logging()
    SELECTED_PAIRS = _load_pairs_from_strategy_file()

    run_coin_discovery()
    run_market_analysis()

    if args.once:
        LOGGER.info("One-shot mode complete.")
        return

    scheduler = BackgroundScheduler(timezone="UTC")

    # coin_discovery: every hour — lightweight, no overlap risk
    scheduler.add_job(
        run_coin_discovery,
        IntervalTrigger(hours=1),
        id="coin_discovery",
        max_instances=1,
        coalesce=True,
        misfire_grace_time=300,
    )

    # market_analysis: every 10 min — realistic for 50-coin scan + news fetch
    scheduler.add_job(
        run_market_analysis,
        IntervalTrigger(minutes=MARKET_ANALYSIS_INTERVAL_MINUTES),
        id="market_analysis",
        max_instances=1,       # never overlap
        coalesce=True,         # if a run was missed, fire once (not N times)
        misfire_grace_time=120,  # tolerate up to 2 min late start
    )

    # strategy_update: every 5 min — fast, just writes JSON
    scheduler.add_job(
        run_strategy_update,
        CronTrigger(minute="*/5"),
        id="strategy_update",
        max_instances=1,
        coalesce=True,
        misfire_grace_time=60,
    )

    scheduler.start()
    LOGGER.info(
        "AI scheduler started — market_analysis every %d min, coin_discovery every 1 h.",
        MARKET_ANALYSIS_INTERVAL_MINUTES,
    )

    try:
        while True:
            time.sleep(5)
    except KeyboardInterrupt:
        LOGGER.info("Stopping scheduler...")
        scheduler.shutdown(wait=False)


if __name__ == "__main__":
    main()
