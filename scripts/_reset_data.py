"""Reset all paper trading data to a fresh $10,000 portfolio."""
import json, datetime, os

BASE = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))

# 1. Paper portfolio
with open(os.path.join(BASE, "user_data/paper_portfolio.json"), "w") as f:
    json.dump({"cash": 10000.0, "initial_cash": 10000.0, "positions": {}, "trades": []}, f, indent=2)
print("✅ paper_portfolio.json reset to $10,000")

# 2. Agent state — preserve params, clear last_cycle
state_path = os.path.join(BASE, "user_data/agent_state.json")
with open(state_path) as f:
    state = json.load(f)
state["last_cycle"] = None
state["updated_at"] = datetime.datetime.utcnow().isoformat()
with open(state_path, "w") as f:
    json.dump(state, f, indent=2)
print("✅ agent_state.json reset (params kept)")

# 3. Signals
with open(os.path.join(BASE, "user_data/signals.json"), "w") as f:
    json.dump({"signals": [], "scanned": [], "top_n": 0, "generated_at": None}, f, indent=2)
print("✅ signals.json cleared")

# 4. Decision logs
open(os.path.join(BASE, "logs/agent_decisions.jsonl"), "w").close()
open(os.path.join(BASE, "logs/ai_decisions.jsonl"), "w").close()
print("✅ JSONL decision logs cleared")

print("\n🎉 All data reset. Fresh $10,000 paper portfolio ready.")
