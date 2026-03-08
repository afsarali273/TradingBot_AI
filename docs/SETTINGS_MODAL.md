# Global Settings Modal

## Overview
The Global Settings modal provides centralized configuration for AI models, trading parameters, and system preferences. All settings persist to `user_data/global_settings.json` and can be modified at runtime.

## Features

### ⚙️ Access
- **Location:** Topbar → ⚙️ Settings button (purple button, left of Strategies)
- **Keyboard:** Press `Escape` to close
- **File:** `user_data/global_settings.json`

### 🤖 AI Configuration

| Setting | Options | Default | Description |
|---------|---------|---------|-------------|
| **AI Model** | Claude Sonnet 4, Claude 3.5, GPT-4o, GPT-4o Mini, o1, o1-mini, GPT-4 Turbo | Claude Sonnet 4 (2025-05-14) | Model used for signal analysis and decisions |
| **Temperature** | 0.0 - 1.0 | 0.7 | Creativity/randomness (0=deterministic, 1=creative) |
| **Max Tokens** | 500 - 8000 | 4000 | Maximum response length |

**Model Recommendations:**
- **Claude Sonnet 4** — Best for trading decisions (recommended)
- **o1 / o1-mini** — Deep reasoning for complex market analysis
- **GPT-4o Mini** — Cost-effective for high-frequency operations
- **GPT-4o** — Multimodal analysis (charts, news images)

### 🎯 Trading Configuration

| Setting | Range | Default | Description |
|---------|-------|---------|-------------|
| **Default Strategy** | 7 strategies | ultra_scalp | Strategy loaded on server start |
| **Paper Trading Balance** | $1,000 - $1,000,000 | $10,000 | Starting capital (reset required) |
| **Max Open Positions** | 1 - 20 | 5 | Maximum concurrent trades |
| **Risk Per Trade** | 0.5% - 10% | 2.0% | % of portfolio per trade |

**Strategy Options:**
- `ultra_scalp` — 30s-5min, 0.3% TP
- `tight_scalp` — 5-15min, 0.5% TP
- `standard_scalp` — 15-60min, 1.0% TP
- `swing_intraday` — 1-6 hours, 2.0% TP
- `swing_daily` — 4-24 hours, 2.5% TP
- `stablecoin_arb` — Stablecoin arbitrage
- `meme_momentum` — Meme coin momentum

### 🔧 System Preferences

| Setting | Options | Default | Description |
|---------|---------|---------|-------------|
| **Log Level** | DEBUG, INFO, WARNING, ERROR | INFO | Console/file verbosity |
| **Theme Mode** | dark, light, auto | dark | UI color scheme |
| **Auto-refresh Interval** | 5 - 60 sec | 15 sec | UI data refresh rate |
| **Activity History Size** | 10 - 100 cycles | 20 cycles | Agent activity to show |

## API Endpoints

### GET `/api/settings/global`
Load current global settings.

**Response:**
```json
{
  "ok": true,
  "settings": {
    "ai_model": "anthropic.claude-sonnet-4-20250514",
    "temperature": 0.7,
    "max_tokens": 4000,
    "default_strategy": "ultra_scalp",
    "initial_cash": 10000,
    "max_positions": 5,
    "risk_pct": 2.0,
    "log_level": "INFO",
    "theme": "dark",
    "refresh_interval": 15,
    "history_size": 20
  }
}
```

### POST `/api/settings/global`
Save global settings.

**Request:**
```json
{
  "settings": {
    "ai_model": "gpt-4o-mini",
    "temperature": 0.5,
    "max_tokens": 3000,
    "default_strategy": "tight_scalp",
    "initial_cash": 15000,
    "max_positions": 8,
    "risk_pct": 1.5,
    "log_level": "DEBUG",
    "theme": "light",
    "refresh_interval": 10,
    "history_size": 30
  }
}
```

**Response:**
```json
{
  "ok": true,
  "message": "Settings saved successfully",
  "settings": { /* updated settings */ }
}
```

**Validation:**
- `temperature`: Must be 0.0 - 1.0
- `max_tokens`: Must be 500 - 8000
- All other fields validated by UI

## Usage Examples

### Change AI Model via API
```bash
curl -X POST http://localhost:8090/api/settings/global \
  -H "Content-Type: application/json" \
  -d '{"settings": {"ai_model": "gpt-4o-mini"}}'
```

### Load Settings Programmatically
```python
import json

with open('user_data/global_settings.json') as f:
    settings = json.load(f)

print(f"Current AI model: {settings['ai_model']}")
print(f"Default strategy: {settings['default_strategy']}")
```

### Reset to Defaults
```bash
rm user_data/global_settings.json
curl http://localhost:8090/api/settings/global  # Auto-creates defaults
```

## Integration with Other Systems

### Default Strategy on Startup
The `default_strategy` setting determines which strategy loads when:
- Server starts/restarts
- Strategy manager initializes
- User clicks "Reset to Default"

**To change default strategy:**
1. Open Settings modal
2. Change "Default Strategy" dropdown
3. Click "Save Settings"
4. Restart server to apply

### AI Model Selection
The `ai_model` setting is used by:
- `ai_engine/llm_advisor.py` — Trade decision reasoning
- `ai_engine/autonomous_agent.py` — Signal analysis
- `ai_engine/news_analyzer.py` — News sentiment

**To use new model:**
1. Change "AI Model" in Settings
2. Click "Save Settings"
3. Next agent cycle uses new model (no restart needed)

### Theme Persistence
Theme changes apply immediately:
- `dark` → Dark mode (default)
- `light` → Light mode
- `auto` → Follows system preference

Theme stored in both:
- `localStorage.tradingbot_theme_v1` (browser)
- `user_data/global_settings.json` (server)

## File Structure

### `user_data/global_settings.json`
```json
{
  "ai_model": "anthropic.claude-sonnet-4-20250514",
  "temperature": 0.7,
  "max_tokens": 4000,
  "default_strategy": "ultra_scalp",
  "initial_cash": 10000,
  "max_positions": 5,
  "risk_pct": 2.0,
  "log_level": "INFO",
  "theme": "dark",
  "refresh_interval": 15,
  "history_size": 20
}
```

## Future Enhancements

**Planned Features:**
- **API Key Management** — Store/encrypt Coinbase/OpenAI keys
- **Email Notifications** — Alert settings for trades/errors
- **Backtesting Preferences** — Default date ranges, symbols
- **Risk Management Rules** — Daily loss limits, drawdown alerts
- **Performance Metrics** — Custom KPIs, benchmark indices
- **Multi-Account Support** — Switch between paper/live/demo accounts
- **Auto-Trading Toggle** — Global kill switch for autonomous agent
- **Position Size Calculator** — Kelly criterion, fixed fractional
- **Market Hours** — Trading schedule, blackout periods
- **Slippage Simulation** — Realistic paper trading fills

## Troubleshooting

**Q: Settings not persisting after restart?**
- Check `user_data/global_settings.json` exists
- Verify file permissions: `chmod 644 user_data/global_settings.json`
- Check server logs for write errors

**Q: AI model not changing?**
- Verify model name exactly matches dropdown value
- Check logs for "Global settings updated" message
- Restart server if model initialization cached

**Q: Default strategy not applying?**
- Strategy loads on server start only
- Restart server: `pkill ui_server && ./scripts/restart_ai.sh`
- Confirm strategy name matches `trading_strategies.json`

**Q: Theme not changing?**
- Clear browser cache: `Ctrl+Shift+R` (Chrome), `Cmd+Shift+R` (Mac)
- Check localStorage: `localStorage.getItem('tradingbot_theme_v1')`
- Manually set: `localStorage.setItem('tradingbot_theme_v1', 'dark')`

---

**Last Updated:** 2026-03-08  
**Component:** UI Server → Settings Modal  
**Status:** ✅ Production Ready  
**API:** `/api/settings/global` (GET/POST)
