#!/bin/sh
# Restart the AI engine scheduler, UI server and MCP server with the venv Python
pkill -f "ai_engine.scheduler" 2>/dev/null
pkill -f "ui_server.main" 2>/dev/null
pkill -f "mcp_server.server" 2>/dev/null
sleep 1
cd /Users/afsarali/AI_POC/TradingBot
nohup .venv/bin/python -m ai_engine.scheduler >> logs/ai_engine_stdout.log 2>> logs/ai_engine_stdout.log &
echo "AI engine started with PID: $!"
nohup .venv/bin/python -m ui_server.main >> logs/ui_stdout.log 2>> logs/ui_stdout.log &
echo "UI server started with PID: $!"
nohup .venv/bin/python -m mcp_server.server --transport http --port 8091 >> logs/mcp_stdout.log 2>> logs/mcp_stdout.log &
echo "MCP server started with PID: $! (HTTP on :8091)"
