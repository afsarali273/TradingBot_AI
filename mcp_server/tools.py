"""
Live market data and browser tools used both by the MCP server
and the UI chat agent endpoint.

Tools:
  web_search        — DuckDuckGo full-text search (no API key required)
  fetch_url         — Fetch & extract readable text from any URL (Playwright fallback → requests)
  get_crypto_price  — Live prices via CoinGecko free API
  get_crypto_news   — Latest crypto/finance news RSS + CoinGecko news
  get_stock_quote   — Live stock quote via Yahoo Finance (yfinance)
"""
from __future__ import annotations

import logging
import re
import textwrap
from typing import Any

import requests

LOGGER = logging.getLogger(__name__)

# ------------------------------------------------------------------
# Tool definitions in OpenAI function-calling schema (reused by the
# chat agent endpoint and the FastMCP server).
# ------------------------------------------------------------------
TOOL_DEFINITIONS: list[dict[str, Any]] = [
    {
        "type": "function",
        "function": {
            "name": "get_portfolio_status",
            "description": (
                "Get the current paper trading portfolio: cash balance, open positions, "
                "total market value, P&L, and recent trade history."
            ),
            "parameters": {"type": "object", "properties": {}, "required": []},
        },
    },
    {
        "type": "function",
        "function": {
            "name": "execute_paper_trade",
            "description": (
                "Execute a paper trading buy or sell order on a cryptocurrency pair. "
                "Simulates real trades without real money. Use for autonomous trading decisions."
            ),
            "parameters": {
                "type": "object",
                "properties": {
                    "pair": {
                        "type": "string",
                        "description": "Trading pair, e.g. 'BTC/USD', 'ETH/USD', 'SOL/USD'",
                    },
                    "side": {
                        "type": "string",
                        "enum": ["buy", "sell"],
                        "description": "Order side: 'buy' or 'sell'",
                    },
                    "amount_usd": {
                        "type": "number",
                        "description": "USD amount to trade (for buys). Default 500.",
                    },
                },
                "required": ["pair", "side"],
            },
        },
    },
    {
        "type": "function",
        "function": {
            "name": "get_signal_scan",
            "description": (
                "Run the multi-indicator signal scanner on all available crypto pairs. "
                "Returns the top 3 highest-confidence trade setups with AI thesis."
            ),
            "parameters": {"type": "object", "properties": {}, "required": []},
        },
    },
    {
        "type": "function",
        "function": {
            "name": "get_performance_analytics",
            "description": (
                "Get comprehensive trading performance analytics: win rate, P&L, "
                "profit factor, equity curve, best/worst trades, and per-pair stats."
            ),
            "parameters": {"type": "object", "properties": {}, "required": []},
        },
    },
    {
        "type": "function",
        "function": {
            "name": "web_search",
            "description": (
                "Search the live web for latest news, prices, market data, or any "
                "current information. Always use this when the user asks about "
                "current events, live prices, or recent news."
            ),
            "parameters": {
                "type": "object",
                "properties": {
                    "query": {
                        "type": "string",
                        "description": "Search query string, e.g. 'Bitcoin price today'",
                    }
                },
                "required": ["query"],
            },
        },
    },
    {
        "type": "function",
        "function": {
            "name": "fetch_url",
            "description": (
                "Fetch and read the text content of a specific web page. "
                "Useful for reading articles, financial reports, or any URL."
            ),
            "parameters": {
                "type": "object",
                "properties": {
                    "url": {
                        "type": "string",
                        "description": "Full URL to fetch, e.g. https://example.com/article",
                    }
                },
                "required": ["url"],
            },
        },
    },
    {
        "type": "function",
        "function": {
            "name": "get_crypto_price",
            "description": (
                "Get live cryptocurrency prices, market cap, 24h volume and change "
                "from CoinGecko. Use this for any crypto price question."
            ),
            "parameters": {
                "type": "object",
                "properties": {
                    "symbols": {
                        "type": "array",
                        "items": {"type": "string"},
                        "description": "List of crypto symbols, e.g. ['BTC', 'ETH', 'DOGE', 'SOL']",
                    }
                },
                "required": ["symbols"],
            },
        },
    },
    {
        "type": "function",
        "function": {
            "name": "get_crypto_news",
            "description": (
                "Get the latest cryptocurrency and financial news headlines. "
                "Pass a topic like 'Bitcoin', 'DeFi', 'Ethereum ETF'."
            ),
            "parameters": {
                "type": "object",
                "properties": {
                    "query": {
                        "type": "string",
                        "description": "Topic or coin name to search news for",
                    }
                },
                "required": ["query"],
            },
        },
    },
    {
        "type": "function",
        "function": {
            "name": "get_stock_quote",
            "description": (
                "Get live stock market quotes including price, change%, volume and "
                "52-week range. Use for any stock/ETF ticker question."
            ),
            "parameters": {
                "type": "object",
                "properties": {
                    "symbol": {
                        "type": "string",
                        "description": "Stock ticker symbol, e.g. AAPL, MSFT, TSLA, SPY",
                    }
                },
                "required": ["symbol"],
            },
        },
    },
    {
        "type": "function",
        "function": {
            "name": "get_top_trading_coins",
            "description": (
                "Use this before running the signal scanner to discover the best crypto "
                "trading opportunities right now. Combines three live data sources: "
                "CoinGecko trending (social/search heat), top 24h gainers (momentum), "
                "and a live web search for today's trending crypto. "
                "Returns a JSON list of up to 20 ranked coin symbols with rationale "
                "for why each was selected."
            ),
            "parameters": {
                "type": "object",
                "properties": {
                    "limit": {
                        "type": "integer",
                        "description": "Maximum coins to return (default 20)",
                    }
                },
                "required": [],
            },
        },
    },
    {
        "type": "function",
        "function": {
            "name": "get_top_meme_coins",
            "description": (
                "Discover the best meme-coin candidates to trade right now. Uses CoinGecko trending, "
                "top 24h gainers, and live meme-coin news to return a ranked list of meme symbols with rationale."
            ),
            "parameters": {
                "type": "object",
                "properties": {
                    "limit": {
                        "type": "integer",
                        "description": "Maximum meme coins to return (default 15)",
                    }
                },
                "required": [],
            },
        },
    },
    {
        "type": "function",
        "function": {
            "name": "get_market_regime",
            "description": (
                "Analyze broad crypto market regime using major Coinbase pairs. Returns risk-on/risk-off, "
                "breadth, risk score, and leaders for use in trading decisions."
            ),
            "parameters": {
                "type": "object",
                "properties": {
                    "pairs": {
                        "type": "array",
                        "items": {"type": "string"},
                        "description": "Optional list of pairs like ['BTC/USD','ETH/USD']",
                    },
                    "timeframe": {
                        "type": "string",
                        "description": "Analysis timeframe (default 1h)",
                    }
                },
                "required": [],
            },
        },
    },
]

# ------------------------------------------------------------------
# Tool implementations
# ------------------------------------------------------------------

_CORE_MEME_TICKERS = {
    "DOGE", "SHIB", "PEPE", "WIF", "BONK", "FLOKI", "TRUMP", "MEME",
    "POPCAT", "MEW", "MOG", "BOME", "TURBO", "WOJAK", "LADYS", "NEIRO",
}
_MEME_KEYWORDS = [
    "meme", "doge", "inu", "pepe", "frog", "bonk", "floki", "wif", "cat",
    "wojak", "turbo", "ladys", "akita", "elon", "trump", "popcat", "mew",
    "mog", "bome", "neiro", "shib", "dog", "moonpig",
]


def _looks_like_meme(symbol: str, name: str = "") -> bool:
    sym = symbol.upper().strip()
    hay = f"{sym} {name}".lower()
    return sym in _CORE_MEME_TICKERS or any(keyword in hay for keyword in _MEME_KEYWORDS)

def get_top_trading_coins(limit: int = 20) -> str:
    """
    MCP tool: discover the most promising crypto coins to scan right now.

    Pulls from three live sources and scores each coin that appears:
      • CoinGecko /search/trending      — coins people are searching/talking about (+3 pts)
      • CoinGecko top 24h gainers       — coins actually moving today (+2 pts, +vol bonus)
      • DuckDuckGo web search           — headlines mentioning specific tickers (+1 pt each mention)

    Returns JSON: {"coins": ["BTC", "ETH", ...], "rationale": {"BTC": "reason", ...}}
    Always returns at least `limit` symbols so the scanner always has enough to work with.
    Falls back gracefully if any source is unavailable.
    """
    import json as _json
    import re as _re
    CG = "https://api.coingecko.com/api/v3"
    HDR = {"User-Agent": "TradingBot/1.0"}
    scores: dict[str, float] = {}
    rationale: dict[str, list[str]] = {}

    def _add(ticker: str, pts: float, reason: str) -> None:
        t = ticker.upper().strip()
        if not t or len(t) > 10:
            return
        scores[t] = scores.get(t, 0.0) + pts
        rationale.setdefault(t, []).append(reason)

    # ── Source 1: CoinGecko trending (social heat, search spikes) ──────────────
    try:
        r = requests.get(f"{CG}/search/trending", timeout=8, headers=HDR)
        if r.status_code == 200:
            for rank, item in enumerate((r.json().get("coins") or [])[:10], 1):
                sym = (item.get("item", {}).get("symbol") or "").upper()
                _add(sym, 3.0 - rank * 0.15, f"CoinGecko trending #{rank}")
    except Exception as exc:
        LOGGER.debug("[TopCoins] Trending fetch failed: %s", exc)

    # ── Source 2: CoinGecko top 24h gainers (momentum) ─────────────────────────
    try:
        r = requests.get(
            f"{CG}/coins/markets",
            params={"vs_currency": "usd", "order": "price_change_percentage_24h_desc",
                    "per_page": 50, "page": 1, "sparkline": "false",
                    "price_change_percentage": "24h"},
            timeout=10, headers=HDR,
        )
        if r.status_code == 200:
            for rank, coin in enumerate(r.json()[:20], 1):
                sym = (coin.get("symbol") or "").upper()
                chg = float(coin.get("price_change_percentage_24h") or 0)
                vol = float(coin.get("total_volume") or 0)
                pts = max(0.0, min(chg / 10.0, 2.0))    # 0–2 pts based on % gain
                vol_bonus = min(vol / 1e9, 0.5)           # up to 0.5 bonus for liquidity
                _add(sym, pts + vol_bonus,
                     f"+{chg:.1f}% 24h gainer | vol ${vol/1e6:.0f}M")
    except Exception as exc:
        LOGGER.debug("[TopCoins] Gainers fetch failed: %s", exc)

    # ── Source 3: Web search for today's trending crypto ──────────────────────
    # Extract ticker symbols from headlines (ALL-CAPS 2-6 letter words)
    KNOWN_TICKERS = {
        "BTC", "ETH", "SOL", "XRP", "ADA", "DOGE", "AVAX", "LINK", "DOT", "MATIC",
        "UNI", "ATOM", "NEAR", "LTC", "APT", "OP", "ARB", "INJ", "SUI", "PEPE",
        "BONK", "WIF", "TRX", "TON", "HBAR", "ICP", "RENDER", "FET", "GRT", "BCH",
        "XLM", "VET", "ALGO", "FIL", "LDO", "COMP", "AAVE", "MKR", "SNX", "CRV",
        "SHIB", "FLOKI", "TRUMP", "SEI", "JUP", "OCEAN", "BAT", "ENS", "IMX",
        "MANA", "SAND", "ETC", "BCH", "ZEC", "DASH", "FLOW", "ROSE", "ONE",
    }
    try:
        search_text = web_search("trending cryptocurrency coins to buy today news", max_results=8)
        words = _re.findall(r'\b([A-Z]{2,6})\b', search_text)
        for w in words:
            if w in KNOWN_TICKERS:
                _add(w, 1.0, "mentioned in today's crypto trending news")
    except Exception as exc:
        LOGGER.debug("[TopCoins] Web search failed: %s", exc)

    # ── Rank and return ────────────────────────────────────────────────────────
    ranked = sorted(scores.items(), key=lambda x: x[1], reverse=True)
    selected = [sym for sym, _ in ranked[:limit]]

    # Build human-readable rationale string per coin
    rationale_str = {
        sym: " | ".join(rationale.get(sym, ["high composite score"])[:2])
        for sym in selected
    }

    LOGGER.info(
        "[TopCoins] MCP selected %d coins: %s",
        len(selected), selected,
    )
    return _json.dumps({"coins": selected, "rationale": rationale_str}, indent=2)


def get_top_meme_coins(limit: int = 15) -> str:
    """
    MCP tool: discover meme-coin candidates right now.

    Uses three live sources with meme-aware filtering:
      • CoinGecko trending endpoint
      • CoinGecko top 24h gainers
      • web/news mentions for meme coins

    Returns JSON: {"coins": [...], "rationale": {...}}
    """
    import json as _json

    CG = "https://api.coingecko.com/api/v3"
    HDR = {"User-Agent": "TradingBot/1.0"}
    scores: dict[str, float] = {}
    rationale: dict[str, list[str]] = {}

    def _add(sym: str, pts: float, reason: str) -> None:
        ticker = (sym or "").upper().strip()
        if not ticker or len(ticker) < 2 or len(ticker) > 12:
            return
        scores[ticker] = scores.get(ticker, 0.0) + pts
        rationale.setdefault(ticker, []).append(reason)

    try:
        r = requests.get(f"{CG}/search/trending", timeout=8, headers=HDR)
        if r.status_code == 200:
            for rank, item in enumerate((r.json().get("coins") or [])[:15], 1):
                data = item.get("item", {})
                sym = (data.get("symbol") or "").upper()
                name = str(data.get("name") or "")
                if _looks_like_meme(sym, name):
                    _add(sym, 3.5 - rank * 0.15, f"meme trending #{rank} on CoinGecko")
    except Exception as exc:
        LOGGER.debug("[TopMemes] Trending fetch failed: %s", exc)

    try:
        r = requests.get(
            f"{CG}/coins/markets",
            params={
                "vs_currency": "usd",
                "order": "price_change_percentage_24h_desc",
                "per_page": 100,
                "page": 1,
                "sparkline": "false",
                "price_change_percentage": "24h",
            },
            timeout=10,
            headers=HDR,
        )
        if r.status_code == 200:
            for rank, coin in enumerate(r.json()[:60], 1):
                sym = (coin.get("symbol") or "").upper()
                name = str(coin.get("name") or "")
                if not _looks_like_meme(sym, name):
                    continue
                chg = float(coin.get("price_change_percentage_24h") or 0)
                vol = float(coin.get("total_volume") or 0)
                pts = max(0.0, min(chg / 9.0, 2.5)) + min(vol / 5e8, 0.75)
                _add(sym, pts, f"meme gainer +{chg:.1f}% | vol ${vol/1e6:.0f}M")
                if rank <= 20:
                    _add(sym, 0.4, f"ranked top {rank} in 24h gainers")
    except Exception as exc:
        LOGGER.debug("[TopMemes] Gainers fetch failed: %s", exc)

    try:
        news_text = get_crypto_news("meme coins OR dogecoin OR shiba inu OR pepe", max_items=12).upper()
        for ticker in sorted(_CORE_MEME_TICKERS):
            mentions = news_text.count(ticker)
            if mentions:
                _add(ticker, min(mentions * 0.8, 2.4), f"mentioned {mentions}× in latest meme-coin news")
    except Exception as exc:
        LOGGER.debug("[TopMemes] News fetch failed: %s", exc)

    if not scores:
        for idx, ticker in enumerate(sorted(_CORE_MEME_TICKERS)[:limit], 1):
            _add(ticker, 1.0 - idx * 0.02, "fallback core meme universe")

    ranked = sorted(scores.items(), key=lambda item: item[1], reverse=True)
    selected = [sym for sym, _ in ranked[:limit]]
    if len(selected) < limit:
        for ticker in sorted(_CORE_MEME_TICKERS):
            if ticker not in selected:
                selected.append(ticker)
            if len(selected) >= limit:
                break
    rationale_str = {
        sym: " | ".join(rationale.get(sym, ["high meme composite score"])[:2])
        for sym in selected
    }
    LOGGER.info("[TopMemes] MCP selected %d meme coins: %s", len(selected), selected)
    return _json.dumps({"coins": selected, "rationale": rationale_str}, indent=2)


def get_market_regime(pairs: list[str] | None = None, timeframe: str = "1h") -> str:
    """Return broad crypto market regime summary based on major Coinbase pairs."""
    import json as _json
    try:
        from ai_engine.market_analyzer import MarketAnalyzer

        analyzer = MarketAnalyzer()
        summary = analyzer.market_regime_summary(pairs=pairs, timeframe=timeframe)
        return _json.dumps(summary, indent=2)
    except Exception as exc:
        return _json.dumps({
            "timeframe": timeframe,
            "dominant_regime": "UNKNOWN",
            "error": str(exc),
        }, indent=2)


def web_search(query: str, max_results: int = 6) -> str:
    """DuckDuckGo instant-answer search — no API key required."""
    try:
        from duckduckgo_search import DDGS
        with DDGS() as ddg:
            results = list(ddg.text(query, max_results=max_results))
        if not results:
            return f"No results found for: {query}"
        lines = [f"**Web search results for: {query}**\n"]
        for i, r in enumerate(results, 1):
            title = r.get("title", "")
            href = r.get("href", "")
            body = textwrap.shorten(r.get("body", ""), width=300, placeholder="…")
            lines.append(f"{i}. [{title}]({href})\n   {body}\n")
        return "\n".join(lines)
    except ImportError:
        return _web_search_fallback(query)
    except Exception as exc:
        LOGGER.warning("web_search failed: %s", exc)
        return _web_search_fallback(query)


def _web_search_fallback(query: str) -> str:
    """Fallback: DuckDuckGo instant-answer API (no JS, very basic)."""
    try:
        resp = requests.get(
            "https://api.duckduckgo.com/",
            params={"q": query, "format": "json", "no_html": "1", "skip_disambig": "1"},
            timeout=10,
            headers={"User-Agent": "TradingBot/1.0"},
        )
        data = resp.json()
        abstract = data.get("AbstractText") or data.get("Answer") or ""
        related = data.get("RelatedTopics", [])
        lines = [f"**Search: {query}**"]
        if abstract:
            lines.append(abstract)
        for item in related[:5]:
            if isinstance(item, dict) and item.get("Text"):
                lines.append(f"- {textwrap.shorten(item['Text'], 200, placeholder='…')}")
        return "\n".join(lines) if len(lines) > 1 else f"No results found for: {query}"
    except Exception as exc:
        return f"web_search error: {exc}"


def fetch_url(url: str, max_chars: int = 4000) -> str:
    """
    Fetch a URL and return readable text content.
    Tries Playwright first for JS-heavy pages, falls back to requests + BeautifulSoup.
    """
    text = _fetch_with_playwright(url, max_chars) or _fetch_with_requests(url, max_chars)
    return text or f"Could not fetch: {url}"


def _fetch_with_playwright(url: str, max_chars: int) -> str:
    try:
        from playwright.sync_api import sync_playwright
        with sync_playwright() as p:
            browser = p.chromium.launch(headless=True)
            page = browser.new_page()
            page.goto(url, wait_until="domcontentloaded", timeout=15000)
            text = page.inner_text("body")
            browser.close()
        return _clean_text(text, max_chars)
    except Exception:
        return ""


def _fetch_with_requests(url: str, max_chars: int) -> str:
    try:
        resp = requests.get(
            url,
            timeout=12,
            headers={"User-Agent": "Mozilla/5.0 (compatible; TradingBot/1.0)"},
        )
        resp.raise_for_status()
        from bs4 import BeautifulSoup
        soup = BeautifulSoup(resp.text, "html.parser")
        for tag in soup(["script", "style", "nav", "header", "footer", "aside"]):
            tag.decompose()
        text = soup.get_text(separator="\n")
        return _clean_text(text, max_chars)
    except ImportError:
        # BeautifulSoup not installed, return raw stripped text
        try:
            resp = requests.get(url, timeout=12, headers={"User-Agent": "TradingBot/1.0"})
            text = re.sub(r"<[^>]+>", " ", resp.text)
            return _clean_text(text, max_chars)
        except Exception as exc:
            return f"fetch_url error: {exc}"
    except Exception as exc:
        return f"fetch_url error: {exc}"


def _clean_text(text: str, max_chars: int) -> str:
    lines = [l.strip() for l in text.splitlines()]
    lines = [l for l in lines if l]
    cleaned = "\n".join(lines)
    if len(cleaned) > max_chars:
        cleaned = cleaned[:max_chars] + "\n…[truncated]"
    return cleaned


def get_crypto_price(symbols: list[str]) -> str:
    """Live prices from CoinGecko free public API — no key needed."""
    # Resolve common tickers to CoinGecko coin IDs
    TICKER_TO_ID = {
        "BTC": "bitcoin", "ETH": "ethereum", "BNB": "binancecoin",
        "SOL": "solana", "XRP": "ripple", "ADA": "cardano",
        "DOGE": "dogecoin", "SHIB": "shiba-inu", "PEPE": "pepe",
        "BONK": "bonk", "FLOKI": "floki", "AVAX": "avalanche-2",
        "DOT": "polkadot", "LINK": "chainlink", "LTC": "litecoin",
        "BCH": "bitcoin-cash", "UNI": "uniswap", "MATIC": "matic-network",
        "POL": "matic-network", "TON": "the-open-network", "TRX": "tron",
        "ATOM": "cosmos", "NEAR": "near", "APT": "aptos",
        "OP": "optimism", "ARB": "arbitrum", "INJ": "injective-protocol",
        "SUI": "sui", "SEI": "sei-network", "RENDER": "render-token",
        "FET": "fetch-ai", "PAXG": "pax-gold",
    }
    ids = []
    sym_map: dict[str, str] = {}
    for sym in symbols:
        clean = sym.upper().replace("/USD", "").replace("-USD", "").replace("USDT", "").strip()
        cg_id = TICKER_TO_ID.get(clean, clean.lower())
        ids.append(cg_id)
        sym_map[cg_id] = clean

    try:
        resp = requests.get(
            "https://api.coingecko.com/api/v3/simple/price",
            params={
                "ids": ",".join(ids),
                "vs_currencies": "usd",
                "include_24hr_change": "true",
                "include_24hr_vol": "true",
                "include_market_cap": "true",
            },
            timeout=12,
            headers={"User-Agent": "TradingBot/1.0"},
        )
        data = resp.json()
    except Exception as exc:
        return f"get_crypto_price error: {exc}"

    lines = ["**Live Crypto Prices (CoinGecko)**\n"]
    for cg_id in ids:
        ticker = sym_map.get(cg_id, cg_id.upper())
        info = data.get(cg_id, {})
        if not info:
            lines.append(f"• {ticker}: not found on CoinGecko")
            continue
        price = info.get("usd", "N/A")
        change = info.get("usd_24h_change", 0.0)
        vol = info.get("usd_24h_vol", 0)
        mcap = info.get("usd_market_cap", 0)
        arrow = "▲" if (change or 0) >= 0 else "▼"
        lines.append(
            f"• **{ticker}**: ${price:,.6g}  {arrow}{abs(change or 0):.2f}% 24h | "
            f"Vol: ${vol:,.0f} | MCap: ${mcap:,.0f}"
        )
    return "\n".join(lines)


def get_crypto_news(query: str, max_items: int = 8) -> str:
    """Fetch latest crypto news from multiple outlets + Reddit community feeds."""
    import feedparser
    headlines: list[str] = []

    # 1) CoinGecko news search (free, no key)
    try:
        resp = requests.get(
            "https://api.coingecko.com/api/v3/news",
            timeout=10,
            headers={"User-Agent": "TradingBot/1.0"},
        )
        if resp.status_code < 300:
            items = resp.json() if isinstance(resp.json(), list) else resp.json().get("data", [])
            q = query.lower()
            for item in items[:40]:
                title = item.get("title", "") or item.get("news_article_title", "")
                url   = item.get("url", "")   or item.get("news_article_url", "")
                if q in title.lower() or not q:
                    headlines.append(f"- [CoinGecko] [{title}]({url})")
                if len(headlines) >= max_items:
                    break
    except Exception:
        pass

    # 2) Additional RSS outlets
    _HEADERS = {"User-Agent": "Mozilla/5.0 TradingBot/2.0"}
    _RSS_SOURCES: list[tuple[str, str]] = [
        ("CryptoPanic",  f"https://cryptopanic.com/news/rss/?q={requests.utils.quote(query)}"),
        ("CoinTelegraph", "https://cointelegraph.com/rss"),
        ("Decrypt",       "https://decrypt.co/feed"),
        ("BeInCrypto",    "https://beincrypto.com/feed/"),
        ("Bitcoinist",    "https://bitcoinist.com/feed/"),
        ("TheBlock",      "https://www.theblock.co/rss.xml"),
        # Reddit — coin-specific subreddits when query matches
        ("r/CryptoCurrency", "https://www.reddit.com/r/CryptoCurrency/.rss"),
        ("r/CryptoMarkets",  "https://www.reddit.com/r/CryptoMarkets/.rss"),
        ("r/Bitcoin",        "https://www.reddit.com/r/Bitcoin/.rss"),
        ("r/ethereum",       "https://www.reddit.com/r/ethereum/.rss"),
    ]
    q_lower = query.lower()
    for label, feed_url in _RSS_SOURCES:
        if len(headlines) >= max_items * 2:
            break
        try:
            feed = feedparser.parse(feed_url, request_headers=_HEADERS)
            for entry in feed.entries[:15]:
                title = entry.get("title", "")
                link  = entry.get("link", "")
                if title and (not q_lower or q_lower in title.lower() or "crypto" in title.lower()):
                    headlines.append(f"- [{label}] [{title}]({link})")
                if len(headlines) >= max_items * 2:
                    break
        except Exception:
            pass

    if not headlines:
        return f"No recent news found for: {query}"
    # De-duplicate by title prefix
    seen: set[str] = set()
    unique: list[str] = []
    for h in headlines:
        key = h[:60]
        if key not in seen:
            seen.add(key)
            unique.append(h)
    return f"**Latest crypto news: {query}**\n" + "\n".join(unique[:max_items])


def get_stock_quote(symbol: str) -> str:
    """Live stock/ETF quote from Yahoo Finance via yfinance."""
    sym = symbol.upper().strip()
    try:
        import yfinance as yf
        ticker = yf.Ticker(sym)
        info = ticker.fast_info
        hist = ticker.history(period="1d", interval="1m")

        price = getattr(info, "last_price", None) or (hist["Close"].iloc[-1] if not hist.empty else None)
        prev_close = getattr(info, "previous_close", None)
        change = ((price - prev_close) / prev_close * 100) if price and prev_close else None
        volume = getattr(info, "last_volume", None)
        week_high = getattr(info, "fifty_two_week_high", None)
        week_low = getattr(info, "fifty_two_week_low", None)
        market_cap = getattr(info, "market_cap", None)

        arrow = "▲" if (change or 0) >= 0 else "▼"
        lines = [f"**{sym} — Live Quote (Yahoo Finance)**"]
        if price:
            lines.append(f"Price: ${price:,.4f}")
        if change is not None:
            lines.append(f"Change: {arrow}{abs(change):.2f}% today")
        if prev_close:
            lines.append(f"Prev Close: ${prev_close:,.4f}")
        if volume:
            lines.append(f"Volume: {volume:,}")
        if week_high and week_low:
            lines.append(f"52w Range: ${week_low:,.2f} – ${week_high:,.2f}")
        if market_cap:
            lines.append(f"Market Cap: ${market_cap:,.0f}")
        return "\n".join(lines)
    except ImportError:
        return _stock_quote_fallback(sym)
    except Exception as exc:
        LOGGER.warning("yfinance quote failed for %s: %s", sym, exc)
        return _stock_quote_fallback(sym)


def _stock_quote_fallback(symbol: str) -> str:
    """Fallback using Yahoo Finance JSON API directly."""
    try:
        url = f"https://query1.finance.yahoo.com/v8/finance/chart/{symbol}?interval=1d&range=5d"
        resp = requests.get(url, timeout=10, headers={"User-Agent": "Mozilla/5.0"})
        data = resp.json()
        meta = data["chart"]["result"][0]["meta"]
        price = meta.get("regularMarketPrice")
        prev = meta.get("previousClose") or meta.get("chartPreviousClose")
        change = ((price - prev) / prev * 100) if price and prev else None
        arrow = "▲" if (change or 0) >= 0 else "▼"
        lines = [f"**{symbol} — Live Quote**", f"Price: ${price:,.4f}"]
        if change is not None:
            lines.append(f"Change: {arrow}{abs(change):.2f}% today")
        if prev:
            lines.append(f"Prev Close: ${prev:,.4f}")
        return "\n".join(lines)
    except Exception as exc:
        return f"get_stock_quote error for {symbol}: {exc}"


_TRADING_BASE = "http://localhost:8090"


def get_portfolio_status() -> str:
    """Fetch current paper portfolio from the TradingBot API."""
    try:
        resp = requests.get(f"{_TRADING_BASE}/api/paper/portfolio", timeout=10)
        resp.raise_for_status()
        d = resp.json()
        lines = [
            "**📊 Paper Portfolio Status**",
            f"Cash: ${d.get('cash', 0):,.2f}",
            f"Invested: ${d.get('invested', 0):,.2f}",
            f"Market Value: ${d.get('market_value', 0):,.2f}",
            f"Total Value: ${d.get('total_value', 0):,.2f}",
            f"P&L: ${d.get('pnl', 0):+,.2f} ({d.get('pnl_pct', 0):+.2f}%)",
            "",
            "**Open Positions:**",
        ]
        positions = d.get("positions", [])
        if positions:
            for p in positions:
                lines.append(
                    f"  • {p['pair']}: {p['qty']:.4f} @ avg ${p['avg_price']:,.4f}  "
                    f"→ ${p['value']:,.2f}  ({p['pnl_pct']:+.2f}%)"
                )
        else:
            lines.append("  No open positions.")
        trades = d.get("trades", [])
        if trades:
            lines += ["", "**Last 5 Trades:**"]
            for t in trades[-5:]:
                lines.append(
                    f"  {t.get('timestamp','')[:16]}  {t['side'].upper()} {t['pair']}  "
                    f"qty={t['qty']:.4f}  @${t['price']:,.4f}"
                )
        return "\n".join(lines)
    except Exception as exc:
        return f"get_portfolio_status error: {exc}"


def execute_paper_trade(pair: str, side: str, amount_usd: float = 500.0) -> str:
    """Execute a paper trade via the TradingBot API."""
    try:
        resp = requests.post(
            f"{_TRADING_BASE}/api/paper/order",
            json={"pair": pair, "side": side.lower(), "amount_usd": amount_usd},
            timeout=15,
        )
        d = resp.json()
        if not resp.ok or d.get("error"):
            return f"Trade failed: {d.get('error', resp.text)}"
        t = d.get("trade", {})
        return (
            f"**✅ Paper Trade Executed**\n"
            f"  {side.upper()} {pair}  qty={t.get('qty', 0):.6f}  "
            f"@${t.get('price', 0):,.4f}  value=${t.get('value', 0):,.2f}\n"
            f"  Remaining cash: ${d.get('cash', 0):,.2f}"
        )
    except Exception as exc:
        return f"execute_paper_trade error: {exc}"


def get_signal_scan() -> str:
    """Run the AI signal scanner and return top signals."""
    try:
        resp = requests.get(f"{_TRADING_BASE}/api/signals/scan", timeout=180)
        resp.raise_for_status()
        d = resp.json()
        signals = d.get("signals", [])
        if not signals:
            return f"Signal scan complete — no tradeable signals found (scanned {d.get('scanned', 0)} pairs)."
        lines = [
            f"**🎯 Signal Scan — {len(signals)} Top Signal(s) from {d.get('scanned', 0)} pairs:**",
            "",
        ]
        for s in signals:
            lines += [
                f"**{s['pair']} — {s['side']}**",
                f"  Confidence: {s['confidence']}%  |  R:R: {s['rr_ratio']}  |  Regime: {s['market_regime']}",
                f"  Entry: ${s.get('entry_low', 0):,.4f}–${s.get('entry_high', 0):,.4f}",
                f"  TP1: ${s.get('tp1', 0):,.4f}  TP2: ${s.get('tp2', 0):,.4f}  SL: ${s.get('stop_loss', 0):,.4f}",
                f"  AI Thesis: {s.get('ai_thesis', 'N/A')}",
                "",
            ]
        return "\n".join(lines)
    except Exception as exc:
        return f"get_signal_scan error: {exc}"


def get_performance_analytics() -> str:
    """Fetch performance analytics from the TradingBot API."""
    try:
        resp = requests.get(f"{_TRADING_BASE}/api/analytics/performance", timeout=15)
        resp.raise_for_status()
        d = resp.json()
        lines = [
            "**📈 Trading Performance Analytics**",
            f"Total Trades: {d.get('total_trades', 0)} ({d.get('total_buys', 0)} buys / {d.get('total_sells', 0)} sells)",
            f"Completed Round-Trips: {d.get('completed_round_trips', 0)}",
            f"Win Rate: {d.get('win_rate', 0):.1f}%  (W:{d.get('win_count', 0)} / L:{d.get('loss_count', 0)})",
            f"Total Realized P&L: ${d.get('total_pnl', 0):+,.4f}",
            f"Profit Factor: {d.get('profit_factor') or 'N/A'}",
            f"Max Drawdown: ${d.get('max_drawdown_usd', 0):,.2f}",
            f"Avg Win: ${d.get('avg_win', 0):+,.4f}  |  Avg Loss: ${d.get('avg_loss', 0):+,.4f}",
        ]
        current_strategy = d.get("current_strategy") or {}
        if current_strategy:
            lines.append(
                f"Active Strategy: {current_strategy.get('display_name', current_strategy.get('name', '—'))} "
                f"({current_strategy.get('signal_style', 'generic')})"
            )
        market_regime = d.get("market_regime") or {}
        if market_regime:
            lines.append(
                f"Market Regime: {market_regime.get('dominant_regime', '—')} | "
                f"breadth={market_regime.get('breadth', 0):+.2f} | risk_score={market_regime.get('risk_score', 0):.2f}"
            )
        best = d.get("best_trade")
        if best:
            lines.append(f"Best Trade: {best['pair']} +${best['pnl']:,.4f} ({best['pnl_pct']:+.2f}%)")
        worst = d.get("worst_trade")
        if worst:
            lines.append(f"Worst Trade: {worst['pair']} ${worst['pnl']:,.4f} ({worst['pnl_pct']:+.2f}%)")
        pair_stats = d.get("pair_stats", {})
        if pair_stats:
            lines += ["", "**Per-Pair P&L:**"]
            for pair, stats in sorted(pair_stats.items(), key=lambda x: -x[1]["total_pnl"]):
                lines.append(
                    f"  {pair}: {stats['trades']} trades  WR={stats['win_rate']}%  "
                    f"P&L=${stats['total_pnl']:+,.4f}"
                )
        strategy_stats = d.get("strategy_stats", {})
        if strategy_stats:
            lines += ["", "**By Strategy:**"]
            for name, stats in sorted(strategy_stats.items(), key=lambda x: -x[1]["total_pnl"]):
                lines.append(
                    f"  {name}: {stats['trades']} trades  WR={stats['win_rate']}%  "
                    f"Avg=${stats['avg_pnl']:+,.4f}  P&L=${stats['total_pnl']:+,.4f}"
                )
        regime_stats = d.get("regime_stats", {})
        if regime_stats:
            lines += ["", "**By Regime:**"]
            for name, stats in sorted(regime_stats.items(), key=lambda x: -x[1]["total_pnl"]):
                lines.append(
                    f"  {name}: {stats['trades']} trades  WR={stats['win_rate']}%  "
                    f"P&L=${stats['total_pnl']:+,.4f}"
                )
        session_stats = d.get("session_stats", {})
        if session_stats:
            lines += ["", "**By Session:**"]
            for name, stats in sorted(session_stats.items(), key=lambda x: -x[1]["total_pnl"]):
                lines.append(
                    f"  {name}: {stats['trades']} trades  WR={stats['win_rate']}%  "
                    f"P&L=${stats['total_pnl']:+,.4f}"
                )
        return "\n".join(lines)
    except Exception as exc:
        return f"get_performance_analytics error: {exc}"


# ------------------------------------------------------------------
# Dispatcher — called by the chat agent loop
# ------------------------------------------------------------------

def execute_tool(name: str, arguments: dict[str, Any]) -> str:
    """Dispatch a tool call by name and return the result as a string."""
    try:
        if name == "get_portfolio_status":
            return get_portfolio_status()
        if name == "execute_paper_trade":
            return execute_paper_trade(
                str(arguments.get("pair", "")),
                str(arguments.get("side", "buy")),
                float(arguments.get("amount_usd", 500)),
            )
        if name == "get_signal_scan":
            return get_signal_scan()
        if name == "get_performance_analytics":
            return get_performance_analytics()
        if name == "web_search":
            return web_search(str(arguments.get("query", "")))
        if name == "fetch_url":
            return fetch_url(str(arguments.get("url", "")))
        if name == "get_crypto_price":
            syms = arguments.get("symbols", [])
            if isinstance(syms, str):
                syms = [syms]
            return get_crypto_price(syms)
        if name == "get_crypto_news":
            return get_crypto_news(str(arguments.get("query", "")))
        if name == "get_stock_quote":
            return get_stock_quote(str(arguments.get("symbol", "")))
        if name == "get_top_trading_coins":
            return get_top_trading_coins(int(arguments.get("limit", 20)))
        if name == "get_top_meme_coins":
            return get_top_meme_coins(int(arguments.get("limit", 15)))
        if name == "get_market_regime":
            pairs = arguments.get("pairs")
            if isinstance(pairs, str):
                pairs = [pairs]
            return get_market_regime(pairs, str(arguments.get("timeframe", "1h")))
        return f"Unknown tool: {name}"
    except Exception as exc:
        LOGGER.exception("Tool %s execution error: %s", name, exc)
        return f"Tool {name} error: {exc}"
