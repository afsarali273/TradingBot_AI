from __future__ import annotations

import logging
from concurrent.futures import ThreadPoolExecutor, as_completed
from typing import Dict

import feedparser

LOGGER = logging.getLogger(__name__)

# ── RSS feed registry ─────────────────────────────────────────────────────────
# Each entry: (label, url, max_entries)
RSS_FEEDS: list[tuple[str, str, int]] = [
    # News outlets
    ("CoinDesk",       "https://www.coindesk.com/arc/outboundfeeds/rss/",               30),
    ("CoinTelegraph",  "https://cointelegraph.com/rss",                                  30),
    ("Decrypt",        "https://decrypt.co/feed",                                        25),
    ("BeInCrypto",     "https://beincrypto.com/feed/",                                   25),
    ("Bitcoinist",     "https://bitcoinist.com/feed/",                                   20),
    ("CryptoSlate",    "https://cryptoslate.com/feed/",                                  20),
    ("TheBlock",       "https://www.theblock.co/rss.xml",                                20),
    ("CryptoPanic",    "https://cryptopanic.com/news/rss/",                              30),
    # Reddit (JSON-based RSS, always public)
    ("r/CryptoCurrency", "https://www.reddit.com/r/CryptoCurrency/.rss",                30),
    ("r/CryptoMarkets",  "https://www.reddit.com/r/CryptoMarkets/.rss",                 25),
    ("r/Bitcoin",        "https://www.reddit.com/r/Bitcoin/.rss",                        20),
    ("r/ethereum",       "https://www.reddit.com/r/ethereum/.rss",                       20),
    ("r/altcoin",        "https://www.reddit.com/r/altcoin/.rss",                        15),
    ("r/SatoshiStreetBets", "https://www.reddit.com/r/SatoshiStreetBets/.rss",          15),
]

POSITIVE_WORDS = {
    # Price action
    "surge", "rally", "bull", "bullish", "gain", "gains", "breakout", "pump",
    "uptrend", "upside", "recovery", "rebound", "outperform", "skyrocket",
    "ath", "all-time high", "moon", "mooning", "parabolic", "explosive",
    # Fundamentals
    "adoption", "approval", "growth", "launch", "partnership", "integration",
    "upgrade", "mainnet", "listing", "etf", "institutional", "investment",
    "accumulate", "accumulation", "inflow", "whale buy", "demand",
    # Sentiment
    "bullish", "optimistic", "positive", "strong", "confident", "opportunity",
    "buy", "long", "undervalued", "support",
}
NEGATIVE_WORDS = {
    # Price action
    "drop", "crash", "bear", "bearish", "loss", "losses", "dump", "dumping",
    "downtrend", "downside", "plunge", "plummet", "collapse", "selloff", "correction",
    "bleed", "bleeding", "wipe", "wiped",
    # Risk
    "hack", "hacked", "exploit", "breach", "scam", "rug", "rug pull",
    "lawsuit", "ban", "banned", "regulation", "sec", "enforcement",
    "decline", "concern", "warning", "risk", "fear", "fraud", "ponzi",
    # Sentiment
    "sell", "short", "overvalued", "resistance", "outflow", "whale sell",
    "capitulation", "panic",
}

# Expanded coin aliases (symbol → list of text patterns to match in headlines)
COIN_ALIASES: dict[str, list[str]] = {
    "BTC":    ["btc", "bitcoin"],
    "ETH":    ["eth", "ethereum", "ether"],
    "SOL":    ["sol", "solana"],
    "XRP":    ["xrp", "ripple"],
    "ADA":    ["ada", "cardano"],
    "DOGE":   ["doge", "dogecoin"],
    "SHIB":   ["shib", "shiba", "shiba inu"],
    "AVAX":   ["avax", "avalanche"],
    "DOT":    ["dot", "polkadot"],
    "LINK":   ["link", "chainlink"],
    "MATIC":  ["matic", "polygon"],
    "UNI":    ["uni", "uniswap"],
    "ATOM":   ["atom", "cosmos"],
    "LTC":    ["ltc", "litecoin"],
    "BCH":    ["bch", "bitcoin cash"],
    "NEAR":   ["near", "near protocol"],
    "FIL":    ["fil", "filecoin"],
    "APT":    ["apt", "aptos"],
    "ALGO":   ["algo", "algorand"],
    "XLM":    ["xlm", "stellar"],
    "VET":    ["vet", "vechain"],
    "SAND":   ["sand", "sandbox"],
    "MANA":   ["mana", "decentraland"],
    "AAVE":   ["aave"],
    "MKR":    ["mkr", "maker"],
    "CRV":    ["crv", "curve"],
    "COMP":   ["comp", "compound"],
    "SNX":    ["snx", "synthetix"],
    "LDO":    ["ldo", "lido"],
    "OP":     ["op", "optimism"],
    "ARB":    ["arb", "arbitrum"],
    "INJ":    ["inj", "injective"],
    "SUI":    ["sui"],
    "SEI":    ["sei"],
    "JUP":    ["jup", "jupiter"],
    "PEPE":   ["pepe"],
    "WIF":    ["wif", "dogwifhat"],
    "BONK":   ["bonk"],
    "FLOKI":  ["floki"],
    "TRUMP":  ["trump"],
    "TRX":    ["trx", "tron"],
    "TON":    ["ton", "toncoin"],
    "HBAR":   ["hbar", "hedera"],
    "ICP":    ["icp", "internet computer"],
    "ETC":    ["etc", "ethereum classic"],
    "RENDER": ["render", "rndr"],
    "FET":    ["fet", "fetch.ai", "fetch ai"],
    "OCEAN":  ["ocean", "ocean protocol"],
    "GRT":    ["grt", "graph", "the graph"],
    "BAT":    ["bat", "basic attention"],
}


class NewsAnalyzer:
    """Fetches and scores crypto sentiment from news outlets + Reddit."""

    # Reddit requires a browser-like UA or it returns a 429/403
    _HEADERS = {"User-Agent": "Mozilla/5.0 TradingBot/2.0 (compatible; feedparser)"}

    def _fetch_feed(self, label: str, url: str, max_entries: int) -> list[str]:
        """Fetch a single RSS/Atom feed and return normalised text blobs."""
        blobs: list[str] = []
        try:
            feed = feedparser.parse(url, request_headers=self._HEADERS)
            for entry in feed.entries[:max_entries]:
                title   = (entry.get("title")   or "").lower()
                summary = (entry.get("summary") or entry.get("description") or "").lower()
                # Strip HTML tags
                import re
                summary = re.sub(r"<[^>]+>", " ", summary)
                blobs.append(f"[{label}] {title} {summary}")
        except Exception as exc:
            LOGGER.debug("Feed error [%s] %s: %s", label, url, exc)
        return blobs

    def _fetch_blobs(self) -> list[str]:
        """Fetch all feeds in parallel (max 8 workers, 8 s timeout each)."""
        blobs: list[str] = []
        with ThreadPoolExecutor(max_workers=8) as ex:
            futures = {
                ex.submit(self._fetch_feed, label, url, max_e): label
                for label, url, max_e in RSS_FEEDS
            }
            try:
                for fut in as_completed(futures, timeout=12):
                    try:
                        blobs.extend(fut.result())
                    except Exception:
                        pass
            except TimeoutError:
                # Collect any feeds that did finish within the deadline
                LOGGER.warning("News fetch timed out — using partial results from %d blobs so far", len(blobs))
                for fut in futures:
                    if fut.done() and not fut.cancelled():
                        try:
                            blobs.extend(fut.result(timeout=0))
                        except Exception:
                            pass
        LOGGER.info("Fetched %d blobs from %d feeds", len(blobs), len(RSS_FEEDS))
        return blobs

    def sentiment_scores(self, symbols: list[str]) -> Dict[str, float]:
        text_blobs = self._fetch_blobs()

        result: Dict[str, float] = {}
        for symbol in symbols:
            base    = symbol.split("/")[0].upper()
            aliases = COIN_ALIASES.get(base, [base.lower()])
            relevant = [
                blob for blob in text_blobs
                if any(alias in blob for alias in aliases) or "crypto" in blob
            ]
            if not relevant:
                result[symbol] = 0.0
                continue

            score = 0
            for blob in relevant:
                score += sum(1 for w in POSITIVE_WORDS if w in blob)
                score -= sum(1 for w in NEGATIVE_WORDS if w in blob)

            # Normalise: divide by relevant blob count so high-coverage coins
            # aren't artificially penalised by noise
            norm = max(min(score / max(len(relevant), 1), 1.0), -1.0)
            result[symbol] = round(float(norm), 4)

        LOGGER.info("Sentiment scores computed for %d symbols", len(result))
        return result

    def headlines_for(self, base: str, limit: int = 10) -> list[str]:
        """Return the most relevant raw headline strings for a single coin."""
        aliases = COIN_ALIASES.get(base.upper(), [base.lower()])
        blobs   = self._fetch_blobs()
        hits    = [b for b in blobs if any(a in b for a in aliases)]
        return hits[:limit]
