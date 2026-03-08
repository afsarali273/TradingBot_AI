# TradingBot — Crypto Recommendation Engine

> Complete reference for how signals are generated, how the AI makes its decisions, and how paper trades are executed.

---

## Table of Contents

1. [High-Level Flow](#1-high-level-flow)
2. [Step 1 — Intelligent Coin Discovery (3-Stage Pipeline)](#2-step-1--intelligent-coin-discovery-3-stage-pipeline)
3. [Step 2 — Candle Data Fetch](#3-step-2--candle-data-fetch)
4. [Step 3 — Technical Indicators](#4-step-3--technical-indicators)
5. [Step 4 — Signal Scoring (Confidence)](#5-step-4--signal-scoring-confidence)
6. [Step 5 — Market Research & News](#6-step-5--market-research--news)
7. [Step 6 — AI Decision Engine (LLM)](#7-step-6--ai-decision-engine-llm)
8. [Step 7 — Trade Execution (Paper)](#8-step-7--trade-execution-paper)
9. [Step 8 — Auto TP/SL Worker](#9-step-8--auto-tpsl-worker)
10. [Step 9 — Self-Tuning Evolution](#10-step-9--self-tuning-evolution)
    - [Autonomous Scheduler](#101-autonomous-scheduler)
11. [Configurable Parameters](#11-configurable-parameters)
12. [Data Sources](#12-data-sources)
13. [Key Files Reference](#13-key-files-reference)

---

## 1. High-Level Flow

```
┌─────────────────────────────────────────────────────────────────┐
│  STAGE 1: MCP Coin Discovery (get_top_trading_coins)           │
│  ├── CoinGecko trending coins (social heat, search spikes)     │
│  ├── CoinGecko top 24h gainers (momentum + volume)             │
│  └── DuckDuckGo web headlines (ticker mentions in news)        │
│  → Returns ~25-30 candidate tickers (BTC, SOL, ETH, ...)       │
└─────────────────────────────────────────────────────────────────┘
        │
        ▼
┌─────────────────────────────────────────────────────────────────┐
│  STAGE 2: CoinSelector OHLCV Deep Scoring (parallel)           │
│  ├── Fetch live Coinbase tickers (1 API call for all pairs)    │
│  ├── Filter: min quote volume $250K                            │
│  ├── Parallel OHLCV fetch (12 workers, 30s timeout)            │
│  └── Score: volatility + price movement + volume + momentum    │
│  → Returns top 20 pairs (BTC/USD, ETH/USD, SOL/USD, ...)       │
└─────────────────────────────────────────────────────────────────┘
        │
        ▼ (cached for 3 min — enables 1-min agent cycles)
┌─────────────────────────────────────────────────────────────────┐
│  STAGE 3: Technical Signal Scan (20 pre-selected coins)        │
│  ├── Fetch Candles (Coinbase — 1h + 4h via OHLCV API)          │
│  ├── Compute 9 Technical Indicators per coin                    │
│  ├── Score each coin (0–13 pts) → Confidence %                 │
│  └── Filter: confidence ≥ min_confidence threshold              │
│  → Returns 0-5 signals that meet criteria                       │
└─────────────────────────────────────────────────────────────────┘
        │
        ├─── No signals? → Log "no_signals" cycle, wait for next run
        │
        ▼
┌─────────────────────────────────────────────────────────────────┐
│  Market Research (for signals that fired)                       │
│  ├── Live prices      (CoinGecko for specific coins)            │
│  ├── News headlines   (14 RSS feeds incl. Reddit)               │
│  ├── Reddit pulse     (price prediction queries)                │
│  └── Macro sentiment  (DuckDuckGo web search)                   │
│  → Returns research context for AI decision-making              │
└─────────────────────────────────────────────────────────────────┘
        │
        ▼
AI Decision (GPT-4o via Copilot OAuth)
  Receives: signals + research + constraints
  Returns:  BUY / SELL / HOLD per coin, with rationale
        │
        ├─── HOLD or below thresholds? → SKIP
        │
        ▼
Execute Paper Trade
  ├── Check available cash
  ├── Check position doesn't already exist
  └── Record trade with entry price + timestamp
        │
        ▼
TP/SL Auto-Close Worker (runs every 60 s)
  ├── +1.5% gain hit → close at Take-Profit
  └── −2.0% loss hit → close at Stop-Loss
        │
        ▼
Performance Analytics → Self-Tuning Evolution
  └── Adjust confidence threshold, R:R, position size
```

---

## 2. Step 1 — Intelligent Coin Discovery (3-Stage Pipeline)

### Overview

Instead of scanning a fixed coin universe, the system now uses a **3-stage smart pipeline** that discovers trending coins dynamically and scores them using live market data before running technical signal scans.

---

### Stage 1: MCP Tool — `get_top_trading_coins`

**File:** `mcp_server/tools.py` → `get_top_trading_coins(limit=20)`

This MCP tool aggregates data from three live sources and scores each coin:

| Source | Weight | Data Retrieved |
|---|---|---|
| **CoinGecko /search/trending** | +3 pts | Coins with high social search volume (Twitter, Reddit mentions) |
| **CoinGecko top 24h gainers** | +0–2 pts + vol bonus | Coins with highest 24h price gains + liquidity |
| **DuckDuckGo web headlines** | +1 pt per mention | Ticker symbols mentioned in today's crypto news |

**Returns:** `{"coins": ["BTC", "SOL", "ETH", ...], "rationale": {"BTC": "CoinGecko trending #1 + news mentions", ...}}`

**Typical output:** ~25-30 candidate tickers

---

### Stage 2: CoinSelector — OHLCV Deep Scoring

**File:** `ai_engine/coin_selector.py` → `top_from_candidates(candidates, limit=10)`

Takes the MCP candidates and scores them using **live Coinbase market data**:

1. **Fetch all tickers** at once (1 API call)
2. **Pre-filter:**
   - Must have Coinbase `/USD` or `/USDT` pair
   - Quote volume ≥ $250K (filters low-liquidity coins)
3. **Parallel OHLCV fetch** (ThreadPoolExecutor, 12 workers, 30s timeout)
   - Fetches 50 most recent candles for each candidate
4. **Score each coin:**
   - **Volatility** (0–30 pts): Higher ATR = better for short-term trades
   - **Price movement** (0–20 pts): Recent % change indicates momentum
   - **Volume** (0–30 pts): Relative to average; higher = more reliable
   - **Momentum** (0–20 pts): ATR trend direction

**Returns:** Top 20 pairs ranked by composite score

**Performance:** Stage 1+2 complete in ~5 seconds total (cold)

---

### Stage 3: Signal Engine — Technical Scan

**File:** `ai_engine/signal_engine.py` → `scan()`

Now scans only the **20 pre-selected pairs** from Stage 2:
- Fetches 1h + 4h candles
- Computes all technical indicators
- Generates signals with confidence scoring
- Applies AI enrichment if enabled

**Performance:** ~33 seconds for 20 coins

---

### Preselect Cache (Enables 1-Min Agent Cycles)

**File:** `ai_engine/signal_engine.py` → `_PRESELECT_CACHE`

```python
_PRESELECT_CACHE: dict[str, Any] = {}
PRESELECT_TTL_SECS: int = 180  # 3 minutes
```

- **Cold cycle** (cache miss): Stage 1+2 = ~5s, Stage 3 = ~33s → **~38s total**
- **Warm cycle** (cache hit): Stage 3 only = ~33s → **fits 1-min interval**

This allows the autonomous agent to run every **1 minute** while still using the full 3-stage pipeline (refreshed every 3 min).

---

### Why This Approach?

| Old Approach | New Approach |
|---|---|
| Fixed 50-coin universe | Dynamic discovery of trending coins |
| No prioritization | Multi-source scoring (social + momentum + news) |
| Scanned all 50 every cycle | Scans only top 20 pre-selected |
| ~90s scan time for 50 coins | ~33s for 20 coins |
| Not viable for 1-min cycles | 1-min capable with cache |

---

## 3. Step 2 — Candle Data Fetch

**File:** `data_engine/candle_fetcher.py`

- **Exchange:** Coinbase (via CCXT)
- **Timeframes fetched:** 1h (primary) + 4h (trend confirmation)
- **Candles per fetch:** 200 candles per timeframe per coin
- **Minimum required:** 55 candles — coins with less data are skipped

Each candle is `[timestamp, open, high, low, close, volume]`.

---

## 4. Step 3 — Technical Indicators

All indicator math is computed in-house (no TA-Lib dependency).

**File:** `ai_engine/signal_engine.py`

| Indicator | Period | Purpose |
|---|---|---|
| **EMA** | 9 / 21 / 50 | Trend direction; 9>21>50 = uptrend stack |
| **RSI** | 14 | Overbought (>68) / Oversold (<32) |
| **MACD** | 12 / 26 / 9 | Momentum; histogram crossover = signal |
| **Bollinger Bands** | 20, 2σ | Price squeeze and breakout zones |
| **ATR** | 14 | Volatility; used to size stop-loss distance |
| **Stochastic RSI** | 14 / 14 | Fine-grained entry timing within RSI |
| **ADX** (approximate) | 14 | Trend *strength* (>25 = trending, <18 = ranging) |
| **Volume Ratio** | 20 SMA | Current volume vs 20-period average |
| **Support / Resistance** | 30 bars | Local swing low (support) and swing high (resistance) |
| **6h EMA Trend** | 9 / 21 on 4h | Higher-timeframe trend filter |

#### Market Regime Classification

| ADX | EMA Condition | Regime |
|---|---|---|
| > 28 | EMA9 > EMA21 | `UPTREND` |
| > 28 | EMA9 < EMA21 | `DOWNTREND` |
| < 18 | — | `RANGING` |
| 18–28 | — | `NEUTRAL` |

---

## 5. Step 4 — Signal Scoring (Confidence)

**File:** `ai_engine/signal_engine.py` → `generate_single()`

Each possible indicator condition awards or deducts points. The direction of the score determines the trade side:
- **Positive total** → BUY signal
- **Negative total** → SELL / SHORT signal

### Scoring Table

| Indicator | Condition | Points |
|---|---|---|
| **RSI** | < 32 (deep oversold) | +1.5 |
| | 32–45 (recovering) | +0.7 |
| | 55–68 (elevated) | −0.7 |
| | > 68 (overbought) | −1.5 |
| **MACD Histogram** | Crosses from negative → positive | +2.0 |
| | Crosses from positive → negative | −2.0 |
| | Expanding bullishly | +1.0 |
| | Expanding bearishly | −1.0 |
| **Bollinger Bands** | Price < 15% from lower band | +1.5 |
| | Price 15–30% from lower band | +0.8 |
| | Price > 85% toward upper band | −1.5 |
| | Price 70–85% toward upper band | −0.8 |
| **EMA Alignment** | Full stack: 9 > 21 > 50, price > EMA9 | +2.0 |
| | EMA9 > EMA21 only | +1.0 |
| | Full stack: 9 < 21 < 50, price < EMA9 | −2.0 |
| | EMA9 < EMA21 only | −1.0 |
| **Golden Cross** | EMA9 crossing above EMA21 | +1.5 |
| **Death Cross** | EMA9 crossing below EMA21 | −1.5 |
| **Volume** | Spike > 1.8× avg (in signal direction) | ±0.8 |
| **Stochastic RSI** | < 20 (deep oversold) | +1.0 |
| | > 80 (overbought) | −1.0 |
| **6h Trend** | 4h EMA9 > EMA21 | +1.5 |
| | 4h EMA9 < EMA21 | −1.5 |
| **Support/Resistance** | Price within 1.5% above support | +1.0 |
| | Price within 1.5% below resistance | −1.0 |
| **News Sentiment** | Positive from RSS/Reddit feeds | +0.8 |
| | Negative from RSS/Reddit feeds | −0.8 |

**Maximum possible raw score: ±13.0**

### Confidence Calculation

```
confidence = (abs(score) / 13.0) × 100    →  clamped between 42% and 97%
```

### Risk / Reward (R:R)

Calculated from ATR-based targets:
```
entry      = current_price
stop_loss  = entry − (1.5 × ATR)          # longs
tp1        = entry + (1.5 × ATR)
tp2        = entry + (2.5 × ATR)
R:R        = (tp2 − entry) / (entry − stop_loss)
```

Signals where `R:R < min_rr` are flagged but still passed to the AI for review.

---

## 6. Step 5 — Market Research & News

**Files:** `ai_engine/autonomous_agent.py` → `research_market()`, `ai_engine/news_analyzer.py`, `mcp_server/tools.py`

> ⚠️ **Important:** Research is collected **AFTER** signal generation, not before. The system first generates signals (Stage 3), then researches only the specific coins that fired signals.

Four research sections are collected for each cycle:

### 6.1 Live Prices
Source: **CoinGecko free API**
- Coins are extracted from the signal list (e.g., "BTC/USD" → "BTC")
- Top 6 unique base assets are queried
- Returns current USD price, 24h change
- Example: For signals ["BTC/USD", "USDT/USD"], queries "BTC USDT"

### 6.2 News Headlines
Query template: `"{base1} {base2} {base3} crypto trading signal"`

**14 RSS feeds fetched in parallel (max 8 workers, 12 s timeout):**

| Category | Source |
|---|---|
| News outlets | CoinDesk, CoinTelegraph, Decrypt, BeInCrypto, Bitcoinist, CryptoSlate, TheBlock, CryptoPanic |
| Reddit communities | r/CryptoCurrency, r/CryptoMarkets, r/Bitcoin, r/ethereum, r/altcoin, r/SatoshiStreetBets |

Each headline is labelled by source (e.g. `[r/CryptoMarkets]`, `[TheBlock]`).

### 6.3 Reddit Community Pulse
Query template: `"{base1} {base2} {base3} {base4} price prediction today"`

A second targeted news fetch specifically to surface Reddit community sentiment that may differ from outlet coverage. Uses the same RSS feeds but with a different query angle.

### 6.4 Macro Sentiment
Query template: `"crypto market risk sentiment today {base1} {base2}"`

A **DuckDuckGo web search** to capture broader macro risk-on / risk-off environment and overall market sentiment that may affect all crypto assets.

### Sentiment Scoring in Signal Engine

The `NewsAnalyzer` class scores each coin's news sentiment independently:

```
score = (positive_word_count − negative_word_count) / relevant_blob_count
result = clamp(score, −1.0, +1.0)
```

**Positive keywords (40+):** surge, rally, bullish, breakout, adoption, ETF, institutional, accumulation, moon, ATH, recovery, partnership, upgrade, listing, inflow, whale buy…

**Negative keywords (40+):** crash, bearish, dump, collapse, ban, SEC, lawsuit, hack, rug pull, capitulation, selloff, FUD, panic, correction, outflow, whale sell…

---

### Purpose and Timing of Research

The research gathered in this step serves a **different purpose** than the MCP coin discovery in Stage 1:

| Stage | What | Purpose |
|---|---|---|
| **Stage 1 (MCP Tool)** | Trending coins + gainers + headlines | **Coin selection** — which 20 coins to scan |
| **Stage 5 (Research)** | Prices + news + Reddit + macro for *signal pairs* | **Trade approval** — help AI decide BUY/SELL/HOLD |

**Example flow:**
1. Stage 1: MCP tool discovers "BTC, SOL, USDT..." are trending → Stage 2+3 scan them
2. Stage 3: USDT/USD fires a SELL signal (technical setup detected)
3. **Stage 5 (here):** Research fetches USDT-specific news: "Are there any stablecoin risks? Macro sentiment?"
4. Stage 6: AI reads research + signal → decides whether to approve the trade

The research is **not** used to select which coins to scan — that's already done by Stage 1-2. Research helps the AI make more informed trade decisions on the signals that already fired.

---

## 7. Step 6 — AI Decision Engine (LLM)

**File:** `ai_engine/autonomous_agent.py` → `_ai_decide()`

### Model
**GPT-4o** via your Copilot OAuth token at `temperature = 0.05` (near-deterministic).

### What the LLM Receives

```json
{
  "signals": [
    {
      "pair": "BTC/USD",
      "side": "BUY",
      "confidence": 74,
      "rr_ratio": 1.82,
      "signal_score": 9.1,
      "market_regime": "UPTREND",
      "ai_thesis": "...",
      "reasons": ["RSI oversold at 31.2", "MACD bullish crossover", ...],
      "indicators": ["RSI", "MACD", "EMA", "6H"],
      "entry_low": 84200,
      "entry_high": 84500,
      "tp1": 85200,
      "tp2": 86100,
      "stop_loss": 83100,
      "max_gain_tp2_pct": 2.25,
      "max_loss_pct": 1.32,
      "adx": 31.4,
      "volume_ratio": 2.1,
      "news_sentiment": "POSITIVE"
    }
  ],
  "research": {
    "prices": "BTC: $84,350 (+1.2% 24h)...",
    "news": "[CoinDesk] Bitcoin breaks above key resistance...",
    "reddit": "[r/CryptoCurrency] BTC looking strong, expecting continuation...",
    "macro": "Risk-on sentiment improving, crypto market cap +3%..."
  },
  "constraints": {
    "max_per_trade_usd": 500,
    "min_confidence_pct": 45,
    "min_rr_ratio": 0.85
  }
}
```

### System Prompt Instructions to GPT-4o

> *"You are an autonomous crypto trading AI agent. For EACH signal, independently decide BUY, SELL, or HOLD based on: signal confidence, R:R ratio, market regime, ADX trend strength, news sentiment, Reddit community sentiment, and macro context. Approve only high-conviction setups. When in doubt, HOLD."*

### LLM Output Format

```json
[
  {
    "pair": "BTC/USD",
    "action": "BUY",
    "approved": true,
    "amount_usd": 500,
    "confidence_assessment": "strong",
    "rationale": "RSI oversold with MACD bullish crossover. Reddit sentiment positive. 6h trend confirms upside momentum.",
    "risk_note": "Resistance at $86,100 could cap gains.",
    "expected_outcome": "TP2 +2.25% / SL −1.32%"
  }
]
```

### Heuristic Fallback (no Copilot auth)

If authentication is unavailable, a simple rule-based fallback is used:
```
approved = (confidence >= min_confidence) AND (rr_ratio >= min_rr)
action   = signal.side if approved else "HOLD"
```

---

## 8. Step 7 — Trade Execution (Paper)

**File:** `ui_server/main.py` → `_exec_paper_trade_direct()`

### Pre-execution Checks

| Check | Condition to abort |
|---|---|
| Cash available | `cash < amount_usd` |
| Duplicate position | Long already open for this pair |
| Min hold guard (close) | Position age < `min_hold_minutes` (default 120 min) |

### Long (BUY) Entry

```
qty           = amount_usd / current_price
cash         -= amount_usd
position      = { avg_price, qty, side: "long", opened_at }
```

### Short (SELL) Entry

```
qty           = amount_usd / current_price
cash         += amount_usd     (short proceeds credited)
position      = { avg_price, qty, side: "short", opened_at }
```

### On Close — P&L Calculation

```
# Long close:
proceeds   = qty × exit_price
cost_basis = qty × avg_entry_price
pnl        = proceeds − cost_basis
pnl_pct    = pnl / cost_basis × 100

# Short close:
pnl        = (entry_price − exit_price) × qty
pnl_pct    = pnl / (entry_price × qty) × 100
```

---

## 9. Step 8 — Auto TP/SL Worker

**File:** `ui_server/main.py` → `_tp_sl_worker()`

Runs in a background thread every **60 seconds**, checking every open position.

| Event | Condition | Action |
|---|---|---|
| Take-Profit (long) | `current_price ≥ entry × 1.015` (+1.5%) | Auto-close at market |
| Stop-Loss (long) | `current_price ≤ entry × 0.980` (−2.0%) | Auto-close at market |
| Take-Profit (short) | `current_price ≤ entry × 0.985` (−1.5%) | Auto-cover at market |
| Stop-Loss (short) | `current_price ≥ entry × 1.020` (+2.0%) | Auto-cover at market |

> ⚠ The `min_hold_minutes` guard does **not** apply to TP/SL auto-close. Safety exits always fire immediately.

---

## 10. Step 9 — Self-Tuning Evolution

**File:** `ai_engine/autonomous_agent.py` → `suggest_evolution()`

After **≥ 5 completed round-trip trades**, the system reviews performance and proposes parameter adjustments:

| Condition | Adjustment |
|---|---|
| Win rate < 38% | Raise `min_confidence` by +10% (max 70%) |
| Win rate > 68% (≥10 trades) | Lower `min_confidence` by −5% (min 35%) |
| Profit factor < 1.0 | Raise `min_rr` by +0.2 (max 1.5) |
| Profit factor > 2.5 (≥10 trades) | Increase `max_per_trade_usd` × 1.25 (max $1,000) |
| Pair with 0 wins over ≥3 trades | Flag pair for avoidance |

Adjustments are **automatically applied** and saved to `user_data/agent_params.json`.

---

## 10.1 Autonomous Scheduler

**File:** `ui_server/main.py` → `_run_agent_cycle_bg()`

The autonomous agent runs on an **APScheduler background job** that can be configured to run as frequently as **every 1 minute**.

### How It Works

```python
def _run_agent_cycle_bg():
    # Step 1: Run 3-stage pipeline to get signals
    scan_result = signal_engine.scan(
        symbols=None,      # Uses _smart_preselect() → Stage 1+2
        top_n=5,
        ai_enrich=True,
        workers=8
    )
    signals = scan_result.get("signals", [])
    
    # Step 2: Research only the coins that fired signals
    research = agent.research_market([s["pair"] for s in signals])
    
    # Step 3: AI decision + execution
    agent.run_cycle(signals=signals, research=research, ...)
```

### Timing Breakdown (1-min cycle viability)

| Run Type | Stage 1+2 | Stage 3 | Research | AI + Exec | Total |
|---|---|---|---|---|---|
| **Cold** (cache miss) | ~5s | ~33s | ~4s | ~6s | **~48s** |
| **Warm** (cache hit) | ~0s | ~33s | ~4s | ~6s | **~43s** |

The **3-min preselect cache** ensures that:
- Every 3 minutes: Full 3-stage pipeline runs (~48s)
- Minutes 1-2: Cached preselect, only Stage 3 runs (~43s)
- Result: **1-min cycles are viable** with headroom

### No-Signal Behavior

If no signals meet criteria after Stage 3:
- Logs `"no_signals"` cycle to `agent_decisions.jsonl`
- Waits for next scheduled interval
- No research or AI decision phases are executed

---

## 11. Configurable Parameters

All parameters can be changed in the **Agent Activity Center → ⚙ Settings** tab in the UI, or by editing `user_data/agent_params.json`.

| Parameter | Default | Description |
|---|---|---|
| `min_confidence` | 45% | Minimum signal confidence to consider a trade |
| `min_rr` | 0.85 | Minimum risk/reward ratio required |
| `max_per_trade_usd` | $500 | Maximum USD allocation per trade |
| `auto_execute` | true | Whether the agent auto-executes approved decisions |
| `auto_cycle_minutes` | 1 | How often the auto scheduler runs a cycle (UI-selectable: 1m to 2h; 1-min enabled via preselect cache) |
| `min_hold_minutes` | 120 | Minimum minutes a position must be held before agent can close it |
| `approved_regimes` | ALL | Market regimes the agent is allowed to trade in |
| `AUTO_TP_PCT` | 1.5% | Take-profit threshold (code constant in `main.py`) |
| `AUTO_SL_PCT` | 2.0% | Stop-loss threshold (code constant in `main.py`) |

---

## 12. Data Sources

| Data | Provider | Auth Required |
|---|---|---|
| **Coin Discovery (Stage 1)** | CoinGecko trending + top gainers, DuckDuckGo news search | No |
| **OHLCV Scoring (Stage 2)** | Coinbase tickers + candles (via CCXT) | No |
| OHLCV candles (Stage 3) | Coinbase (via CCXT) | No |
| Live prices | CoinGecko free API | No |
| News (8 outlets) | CoinDesk, CoinTelegraph, Decrypt, BeInCrypto, Bitcoinist, CryptoSlate, TheBlock, CryptoPanic RSS | No |
| Reddit community | r/CryptoCurrency, r/CryptoMarkets, r/Bitcoin, r/ethereum, r/altcoin, r/SatoshiStreetBets RSS | No |
| Macro web search | DuckDuckGo (via scraping) | No |
| AI decisions | GPT-4o via GitHub Copilot | Copilot OAuth token |
| Heuristic fallback | Built-in rule engine | None |

---

## 13. Key Files Reference

| File | Role |
|---|---|
| `ai_engine/signal_engine.py` | All indicator math + scoring + signal generation + 3-stage pipeline orchestration |
| `ai_engine/coin_selector.py` | OHLCV-based coin scoring for Stage 2 preselection |
| `ai_engine/autonomous_agent.py` | Agent orchestration, research, LLM decisions, logging |
| `ai_engine/news_analyzer.py` | RSS + Reddit parallel fetch + keyword sentiment scoring |
| `ai_engine/performance_tracker.py` | Round-trip P&L, win rate, profit factor, drawdown |
| `mcp_server/tools.py` | MCP tools: `get_top_trading_coins()` (Stage 1), `get_crypto_news()`, `get_crypto_price()`, `web_search()` |
| `data_engine/candle_fetcher.py` | Coinbase OHLCV fetch via CCXT |
| `data_engine/indicators.py` | DataFrame-based indicator wrappers |
| `ui_server/main.py` | FastAPI server, paper trading engine, TP/SL worker |
| `ui_server/templates/index.html` | Dashboard UI |
| `user_data/agent_params.json` | Persisted agent parameters (auto-updated by evolution) |
| `user_data/paper_portfolio.json` | Live portfolio state (cash, positions, trade history) |
| `user_data/agent_state.json` | Last cycle result + params snapshot |
| `logs/agent_decisions.jsonl` | Append-only full decision log (one JSON object per cycle) |
| `logs/ai_decisions.jsonl` | Individual AI decision entries |
