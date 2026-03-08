# AI-Enhanced Crypto Trading Assistant (Freqtrade + Coinbase + GitHub Copilot OAuth)

Complete MVP that uses Freqtrade for execution, AI modules for signal generation, GitHub OAuth for authentication, and GitHub Models (Copilot ecosystem) as the primary AI provider.

## Full Folder Structure

```text
TradingBot/
├── .env.example
├── README.md
├── requirements.txt
├── ai_engine/
│   ├── __init__.py
│   ├── __main__.py
│   ├── config.py
│   ├── coin_selector.py
│   ├── copilot_sdk.py
│   ├── github_oauth_service.py
│   ├── llm_advisor.py
│   ├── market_analyzer.py
│   ├── news_analyzer.py
│   ├── scheduler.py
│   └── strategy_generator.py
├── data_engine/
│   ├── __init__.py
│   ├── candle_fetcher.py
│   ├── indicators.py
│   └── websocket_client.py
├── logs/
├── scripts/
│   ├── apply_env_to_config.py
│   ├── bootstrap_files.py
│   └── run_stack.py
├── ui_server/
│   ├── __init__.py
│   ├── main.py
│   ├── static/
│   │   └── styles.css
│   └── templates/
│       └── index.html
└── user_data/
    ├── ai_strategy.json
    ├── config.json
    ├── github_oauth_token.json
    ├── pairlist.json
    ├── signals.json
    ├── data/
    └── strategies/
        └── AIStrategy.py
```

## Key Features

- Coinbase + Freqtrade execution engine.
- Paper/live mode support.
- 1-minute scalp-oriented AI loop.
- AI modules for coin discovery, indicators, sentiment, and signal generation.
- GitHub OAuth login flow in UI.
- GitHub Device Code OAuth flow (TypeScript-style action API):
  - `check-auth`
  - `authenticate`
  - `poll-token`
  - `clear-auth`
- Copilot/GitHub Models-backed AI adjustments via `ai_engine/copilot_sdk.py`.
- Dashboard UI with important info:
  - mode (paper/live)
  - daily PnL ratio
  - risk status
  - selected pairs
  - latest signals
  - recent AI decisions
- Embedded chat widget with streaming AI responses.
  - Plain model ids (for example `gpt-4`, `gpt-4o`) route to `api.githubcopilot.com` (TS-style).
  - Provider-prefixed model ids (for example `openai/gpt-4o`) route to GitHub Models.
- Risk caps:
  - stop new entries at daily loss <= 1%
  - stop new entries at daily profit >= 5%

## Install

```bash
python3.11 -m venv .venv
source .venv/bin/activate
pip install -r requirements.txt
pip install "freqtrade[all]"
```

## Environment

```bash
cp .env.example .env
```

Required for trading:
- `COINBASE_KEY`
- `COINBASE_SECRET`
- `COINBASE_PASSPHRASE`

Required for GitHub OAuth + Copilot integration:
- `GITHUB_CLIENT_ID`
- `GITHUB_CLIENT_SECRET`
- `GITHUB_OAUTH_REDIRECT_URI` (default: `http://127.0.0.1:8090/auth/github/callback`)

Optional:
- `GITHUB_TOKEN` (fallback if OAuth not connected in UI)
- `GITHUB_MODELS_MODEL` (default: `openai/gpt-4.1-mini`)
- `OPENAI_API_KEY` (secondary fallback provider)

## GitHub OAuth App Setup

1. In GitHub settings, create an OAuth App.
2. Set homepage URL to your local app URL (for example `http://127.0.0.1:8090`).
3. Set Authorization callback URL to `http://127.0.0.1:8090/auth/github/callback`.
4. Put client ID/secret in `.env`.

## Device OAuth API (TS-Compatible)

`POST /api/copilot/auth` with JSON action payload:

- `{"action":"check-auth"}`
- `{"action":"authenticate"}`
- `{"action":"poll-token","deviceCode":"...","interval":5,"expiresIn":900}`
- `{"action":"clear-auth"}`
- Optional blocking poll: `{"action":"poll-token","deviceCode":"...","wait":true}`

This mirrors your existing TypeScript action-driven auth contract.

## Initialize

```bash
python scripts/apply_env_to_config.py
python scripts/bootstrap_files.py
```

## Run

### Run AI + Freqtrade (paper)

```bash
python scripts/run_stack.py --mode paper
```

### Run AI + Freqtrade + UI

```bash
python scripts/run_stack.py --mode paper --with-ui
```

Dashboard URL:
- `http://127.0.0.1:8090`

OAuth UI flow:
1. Click `Start Device Flow`
2. Click `Open Verify Page` and enter displayed `User Code`
3. Use `Poll Once` or `Start Auto Poll` until status becomes authenticated
4. Use `Clear Auth` to reset tokens

### Run only UI

```bash
python -m ui_server.main
```

### Run only AI scheduler

```bash
python -m ai_engine.scheduler
```

One-shot scheduler:

```bash
python -m ai_engine.scheduler --once
```

## Switch Paper / Live

- Paper: `python scripts/run_stack.py --mode paper`
- Live: `python scripts/run_stack.py --mode live`

Or manually set `"dry_run": true/false` in `user_data/config.json`.

## Important Notes

- The AI provider path used by this project is GitHub Models endpoint (`https://models.github.ai/inference/chat/completions`) with a GitHub-authenticated token.
- OAuth token from UI is stored at `user_data/github_oauth_token.json` for AI module reuse.
- This is an MVP and not financial advice.
