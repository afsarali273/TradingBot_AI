from __future__ import annotations

import argparse
import shutil
import signal
import subprocess
import sys
import time
from pathlib import Path

BASE_DIR = Path(__file__).resolve().parents[1]


def parse_args() -> argparse.Namespace:
    parser = argparse.ArgumentParser(description="Run AI scheduler + Freqtrade stack.")
    parser.add_argument("--mode", choices=["paper", "live"], default="paper")
    parser.add_argument("--with-ui", action="store_true", help="Also run FastAPI dashboard on :8090")
    return parser.parse_args()


def set_dry_run(mode: str) -> None:
    import json

    cfg_path = BASE_DIR / "user_data" / "config.json"
    with cfg_path.open("r", encoding="utf-8") as f:
        cfg = json.load(f)
    cfg["dry_run"] = mode == "paper"
    with cfg_path.open("w", encoding="utf-8") as f:
        json.dump(cfg, f, indent=2)


def main() -> None:
    args = parse_args()

    if shutil.which("freqtrade") is None:
        raise SystemExit("freqtrade command not found. Install with: pip install 'freqtrade[all]'")

    set_dry_run(args.mode)

    ai_cmd = [sys.executable, "-m", "ai_engine.scheduler"]
    ft_cmd = [
        "freqtrade",
        "trade",
        "--config",
        "user_data/config.json",
        "--strategy",
        "AIStrategy",
        "--strategy-path",
        "user_data/strategies",
    ]
    ui_cmd = [sys.executable, "-m", "ui_server.main"]

    ai_proc = subprocess.Popen(ai_cmd, cwd=BASE_DIR)
    time.sleep(2)
    ft_proc = subprocess.Popen(ft_cmd, cwd=BASE_DIR)
    ui_proc = subprocess.Popen(ui_cmd, cwd=BASE_DIR) if args.with_ui else None

    def shutdown(*_args) -> None:
        procs = [ft_proc, ai_proc]
        if ui_proc is not None:
            procs.append(ui_proc)
        for proc in procs:
            if proc.poll() is None:
                proc.terminate()
        time.sleep(1)
        for proc in procs:
            if proc.poll() is None:
                proc.kill()

    signal.signal(signal.SIGINT, shutdown)
    signal.signal(signal.SIGTERM, shutdown)

    try:
        while True:
            monitored = [ai_proc, ft_proc] + ([ui_proc] if ui_proc is not None else [])
            if any(p.poll() is not None for p in monitored):
                shutdown()
                break
            time.sleep(2)
    finally:
        shutdown()


if __name__ == "__main__":
    main()
