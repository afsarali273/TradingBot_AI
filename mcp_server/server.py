"""
FastMCP server exposing live market data and browser tools.

Run standalone (stdio transport, for Claude Desktop / any MCP client):
    python -m mcp_server.server

Or as an HTTP server for inspection:
    python -m mcp_server.server --transport http --port 8091

Add to Claude Desktop config (claude_desktop_config.json):
  {
    "mcpServers": {
      "trading-browser": {
        "command": "/path/to/.venv/bin/python",
        "args": ["-m", "mcp_server.server"],
        "cwd": "/Users/afsarali/AI_POC/TradingBot"
      }
    }
  }
"""
from __future__ import annotations

import argparse
import logging

from mcp_server.tools import (
    execute_paper_trade,
    fetch_url,
    get_crypto_news,
    get_crypto_price,
    get_performance_analytics,
    get_portfolio_status,
    get_signal_scan,
    get_stock_quote,
    web_search,
)

LOGGER = logging.getLogger(__name__)


def _build_server():
    try:
        from mcp.server.fastmcp import FastMCP
    except ImportError:
        raise SystemExit(
            "mcp package not installed or Python <3.10. "
            "Install with: pip install mcp  (requires Python >=3.10)"
        )

    mcp = FastMCP(
        "TradingBot Browser & Market Data",
        description=(
            "Live web search, URL browsing, crypto prices, crypto news, "
            "and stock quotes for the AI trading assistant."
        ),
    )

    @mcp.tool()
    def tool_get_portfolio_status() -> str:
        """
        Get current paper trading portfolio: cash balance, open positions,
        market value, total P&L, and recent trade history.
        """
        return get_portfolio_status()

    @mcp.tool()
    def tool_execute_paper_trade(pair: str, side: str, amount_usd: float = 500.0) -> str:
        """
        Execute a paper trading buy or sell order. Simulates real trades
        without real money. Use for autonomous trading decisions.
        pair: e.g. 'BTC/USD', side: 'buy' or 'sell', amount_usd: USD to trade.
        """
        return execute_paper_trade(pair, side, amount_usd)

    @mcp.tool()
    def tool_get_signal_scan() -> str:
        """
        Run the multi-indicator AI signal scanner across all available crypto pairs.
        Returns the top 3 highest-confidence trade setups with AI thesis and entry/exit levels.
        """
        return get_signal_scan()

    @mcp.tool()
    def tool_get_performance_analytics() -> str:
        """
        Get comprehensive trading performance: win rate, total P&L, profit factor,
        max drawdown, average win/loss, and per-pair breakdown.
        """
        return get_performance_analytics()

    @mcp.tool()
    def tool_web_search(query: str) -> str:
        """
        Search the live web for latest news, prices, market data, or any
        current information. Use when the user asks about current events,
        live prices, or recent news.
        """
        return web_search(query)

    @mcp.tool()
    def tool_fetch_url(url: str) -> str:
        """
        Fetch and read the text content of a specific web page.
        Useful for reading articles, financial reports, or any URL.
        """
        return fetch_url(url)

    @mcp.tool()
    def tool_get_crypto_price(symbols: list[str]) -> str:
        """
        Get live cryptocurrency prices, market cap, 24h volume and change
        from CoinGecko. Accepts symbols like BTC, ETH, DOGE, SOL.
        """
        return get_crypto_price(symbols)

    @mcp.tool()
    def tool_get_crypto_news(query: str) -> str:
        """
        Get the latest cryptocurrency and financial news headlines.
        Pass a topic like 'Bitcoin', 'DeFi', 'Ethereum ETF'.
        """
        return get_crypto_news(query)

    @mcp.tool()
    def tool_get_stock_quote(symbol: str) -> str:
        """
        Get live stock market quotes including price, change%, volume and
        52-week range. Use for any stock/ETF ticker question (AAPL, TSLA, SPY…).
        """
        return get_stock_quote(symbol)

    return mcp


def main() -> None:
    parser = argparse.ArgumentParser(description="TradingBot MCP Server")
    parser.add_argument(
        "--transport",
        choices=["stdio", "http"],
        default="stdio",
        help="Transport type (default: stdio)",
    )
    parser.add_argument("--port", type=int, default=8091, help="HTTP port (default: 8091)")
    args = parser.parse_args()

    logging.basicConfig(level=logging.INFO)
    mcp = _build_server()

    if args.transport == "http":
        LOGGER.info("Starting MCP server on HTTP port %d", args.port)
        mcp.run(transport="streamable-http", host="127.0.0.1", port=args.port)
    else:
        mcp.run(transport="stdio")


if __name__ == "__main__":
    main()
