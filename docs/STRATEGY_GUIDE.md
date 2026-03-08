# Multi-Strategy Trading System — Quick Start Guide

## Overview

You now have **7 pre-configured trading strategies** that you can switch between instantly. Each strategy optimizes for different trading styles, timeframes, and risk profiles.

---

## Available Strategies

### 1. **Ultra Scalp** (Currently Active ✓)
- **Timeframe:** 30 seconds to 5 minutes
- **TP/SL:** +0.3% / -0.5%
- **Check Interval:** Every 30 seconds
- **Position Size:** $200 per trade
- **Coin Filter:** ALL (includes stablecoins)
- **Best For:** High-frequency trading, liquid pairs, stablecoins
- **Notes:** Targets tiny moves. Exit in seconds when 0.3% hit.

### 2. **Tight Scalp**
- **Timeframe:** 5-15 minutes
- **TP/SL:** +0.5% / -0.8%
- **Position Size:** $300
- **Coin Filter:** Excludes stablecoins
- **Best For:** Trending coins with volatility

### 3. **Standard Scalp**
- **Timeframe:** 15-60 minutes
- **TP/SL:** +1.0% / -1.2%
- **Position Size:** $400
- **Coin Filter:** High-volume coins only (>$50M daily)
- **Best For:** Classic scalping on major pairs

### 4. **Intraday Swing**
- **Timeframe:** 1-6 hours
- **TP/SL:** +2.0% / -2.5%
- **Position Size:** $500
- **Min Hold:** 30 minutes
- **Best For:** Day trading without overnight exposure

### 5. **Daily Swing** (Original Strategy)
- **Timeframe:** 6-24 hours
- **TP/SL:** +3.5% / -4.0%
- **Position Size:** $600
- **Min Hold:** 120 minutes
- **Best For:** Patient swing trading, higher conviction

### 6. **Stablecoin Micro-Arb**
- **Timeframe:** Seconds to minutes
- **TP/SL:** +0.15% / -0.25%
- **Check Interval:** Every 15 seconds
- **Position Size:** $500
- **Coin Filter:** Stablecoins ONLY (USDT, USDC, DAI)
- **Best For:** Exploiting tiny stablecoin deviations

### 7. **Meme Coin Momentum**
- **Timeframe:** 10+ minutes
- **TP/SL:** +5.0% / -3.0%
- **Position Size:** $100 (smaller due to risk)
- **Coin Filter:** Meme coins only (DOGE, SHIB, PEPE, etc.)
- **Best For:** High-risk momentum plays

---

## How to Switch Strategies

### Method 1: Edit Config File (Recommended)

```bash
nano ~/AI_POC/TradingBot/user_data/trading_strategies.json
```

Change line 8:
```json
"active_strategy": "ultra_scalp",
```

To one of:
- `"ultra_scalp"`
- `"tight_scalp"`
- `"standard_scalp"`
- `"swing_intraday"`
- `"swing_daily"`
- `"stablecoin_arb"`
- `"meme_momentum"`

Then reload:
```bash
curl -X POST http://localhost:8090/api/strategy/reload
```

### Method 2: API Call (Dynamic Switching)

```bash
# Switch to Daily Swing
curl -X POST http://localhost:8090/api/strategy/switch \
  -H "Content-Type: application/json" \
  -d '{"strategy": "swing_daily"}'

# Switch to Stablecoin Arb
curl -X POST http://localhost:8090/api/strategy/switch \
  -H "Content-Type: application/json" \
  -d '{"strategy": "stablecoin_arb"}'
```

### Method 3: Check Current Strategy

```bash
curl http://localhost:8090/api/strategy/current
```

### Method 4: List All Strategies

```bash
curl http://localhost:8090/api/strategy/list
```

---

## Creating Custom Strategies

Edit `/user_data/trading_strategies.json` and add your own:

```json
"my_custom": {
  "name": "My Custom Strategy",
  "description": "Your description here",
  "tp_pct": 0.8,
  "sl_pct": 1.0,
  "check_interval_sec": 30,
  "min_confidence": 45,
  "min_rr": 0.85,
  "max_per_trade_usd": 300,
  "min_hold_minutes": 5,
  "coin_filter": "ALL",
  "preferred_pairs": ["BTC/USD", "ETH/USD"],
  "cycle_interval_minutes": 2,
  "notes": "Your trading notes"
}
```

Then activate:
```bash
curl -X POST http://localhost:8090/api/strategy/switch \
  -H "Content-Type: application/json" \
  -d '{"strategy": "my_custom"}'
```

---

## Strategy Auto-Applies To:

✅ **TP/SL Auto-Close Worker** — exits trigger at strategy-defined %  
✅ **Position Sizing** — `max_per_trade_usd` enforced  
✅ **Agent Cycle Interval** — scan frequency adjusts  
✅ **Coin Filtering** — MCP/CoinSelector respect filter rules  
✅ **Signal Confidence** — `min_confidence` threshold applied  

---

## Monitoring Active Strategy

The server logs show the active strategy on startup:
```
Auto-close monitor started | Strategy: ultra_scalp | TP +0.30% / SL -0.50% | Check every 30s
```

Check anytime:
```bash
curl -s http://localhost:8090/api/strategy/current | jq '.strategy'
```

---

## Pro Tips

1. **Start with `ultra_scalp` or `tight_scalp`** for fast feedback
2. **Monitor first 10 trades** — if getting stopped out repeatedly, switch to looser SL
3. **Stablecoin strategies** work best during low-volatility periods
4. **Meme strategies** only during high-volatility / trending periods
5. **You can switch strategies mid-day** — existing positions keep their original TP/SL

---

## Files Reference

| File | Purpose |
|---|---|
| `user_data/trading_strategies.json` | Strategy definitions (edit this) |
| `ai_engine/strategy_manager.py` | Strategy loader logic |
| `ui_server/main.py` | API endpoints, auto-close worker |

---

## Current Status

**Active Strategy:** `ultra_scalp`  
**Server:** http://localhost:8090  
**API Docs:** Available via endpoints above  

Enjoy your multi-strategy trading system! 🚀
