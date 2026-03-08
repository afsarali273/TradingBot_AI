from __future__ import annotations

import asyncio
import json
import logging
from datetime import datetime, timezone
from pathlib import Path
from typing import Iterable

import websockets

LOGGER = logging.getLogger(__name__)

COINBASE_WS_URL = "wss://advanced-trade-ws.coinbase.com"


async def stream_tickers(product_ids: Iterable[str], output_path: Path | None = None) -> None:
    subscribe = {
        "type": "subscribe",
        "channel": "ticker",
        "product_ids": list(product_ids),
    }
    while True:
        try:
            async with websockets.connect(COINBASE_WS_URL, ping_interval=20) as ws:
                await ws.send(json.dumps(subscribe))
                LOGGER.info("Subscribed to %s", product_ids)

                while True:
                    msg = await ws.recv()
                    payload = {
                        "received_at": datetime.now(timezone.utc).isoformat(),
                        "message": msg,
                    }
                    LOGGER.info("WS tick received")
                    if output_path:
                        output_path.parent.mkdir(parents=True, exist_ok=True)
                        with output_path.open("a", encoding="utf-8") as f:
                            f.write(json.dumps(payload))
                            f.write("\n")
        except Exception as exc:
            LOGGER.warning("WS disconnected: %s. Reconnecting in 3s...", exc)
            await asyncio.sleep(3)


if __name__ == "__main__":
    logging.basicConfig(level=logging.INFO)
    asyncio.run(stream_tickers(["DOGE-USD", "SHIB-USD"]))
