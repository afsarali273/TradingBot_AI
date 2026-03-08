"""
Performance Analytics Engine
==============================
Computes comprehensive P&L analytics from paper portfolio trade history.

Features:
  • Round-trip P&L pairing (buy→sell matching FIFO)
  • Win/loss rate, profit factor, avg win/loss
  • Per-pair performance breakdown
  • Equity curve reconstruction
  • Daily realized P&L
  • Drawdown calculation
  • Adaptive strategy evolution suggestions (delegates to AutonomousAgent)
"""
from __future__ import annotations

import json
from collections import defaultdict
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

BASE_DIR = Path(__file__).resolve().parent.parent
PAPER_PORTFOLIO_FILE = BASE_DIR / "user_data" / "paper_portfolio.json"
PAPER_INITIAL_CASH   = 10_000.0


def _load_portfolio() -> dict:
    try:
        if PAPER_PORTFOLIO_FILE.exists():
            return json.loads(PAPER_PORTFOLIO_FILE.read_text())
    except Exception:
        pass
    return {
        "cash": PAPER_INITIAL_CASH,
        "initial_cash": PAPER_INITIAL_CASH,
        "positions": {},
        "trades": [],
    }


class PerformanceTracker:
    """Compute live performance analytics from paper portfolio."""

    def __init__(self) -> None:
        self._portfolio = _load_portfolio()

    def refresh(self) -> "PerformanceTracker":
        """Reload the portfolio from disk."""
        self._portfolio = _load_portfolio()
        return self

    # ── Public API ─────────────────────────────────────────────────────────

    def compute_analytics(self) -> dict[str, Any]:
        """Full analytics computation — call this from the endpoint."""
        self.refresh()
        trades = self._portfolio.get("trades", [])
        initial_cash = float(self._portfolio.get("initial_cash", PAPER_INITIAL_CASH))

        if not trades:
            return self._empty(initial_cash)

        # Core metrics
        round_trips = self._pair_round_trips(trades)
        completed   = [r for r in round_trips if r.get("pnl") is not None]

        total_trades = len(trades)
        total_buys   = sum(1 for t in trades if t.get("side") == "buy")
        total_sells  = sum(1 for t in trades if t.get("side") == "sell")

        wins   = [r for r in completed if r["pnl"] > 0]
        losses = [r for r in completed if r["pnl"] <= 0]
        win_rate    = len(wins) / len(completed) * 100 if completed else 0.0
        total_pnl   = sum(r["pnl"] for r in completed)
        avg_pnl     = total_pnl / len(completed) if completed else 0.0
        avg_win     = sum(r["pnl"] for r in wins)  / len(wins)   if wins   else 0.0
        avg_loss    = sum(r["pnl"] for r in losses) / len(losses) if losses else 0.0

        gross_win  = sum(r["pnl"] for r in wins)
        gross_loss = abs(sum(r["pnl"] for r in losses))
        profit_factor = round(gross_win / gross_loss, 3) if gross_loss > 0 else None

        best_trade  = max(completed, key=lambda r: r["pnl"], default=None)
        worst_trade = min(completed, key=lambda r: r["pnl"], default=None)

        # Per-pair breakdown
        pair_stats: dict[str, dict] = {}
        for r in completed:
            p = r["pair"]
            if p not in pair_stats:
                pair_stats[p] = {"trades": 0, "wins": 0, "total_pnl": 0.0}
            pair_stats[p]["trades"] += 1
            pair_stats[p]["total_pnl"] += r["pnl"]
            if r["pnl"] > 0:
                pair_stats[p]["wins"] += 1
        for p, s in pair_stats.items():
            s["win_rate"] = round(s["wins"] / s["trades"] * 100, 1) if s["trades"] else 0.0
            s["total_pnl"] = round(s["total_pnl"], 4)

        strategy_stats = self._group_stats(completed, "strategy_profile")
        regime_stats = self._group_stats(completed, "market_regime")
        session_stats = self._group_stats(completed, "session_bucket")

        # Equity curve
        equity_curve = self._build_equity_curve(trades, initial_cash)

        # Max drawdown (from equity curve)
        max_drawdown = self._max_drawdown(equity_curve)

        # Daily realized P&L
        daily_pnl = self._daily_pnl(completed)

        return {
            "total_trades": total_trades,
            "total_buys": total_buys,
            "total_sells": total_sells,
            "completed_round_trips": len(completed),
            "open_positions": len(self._portfolio.get("positions", {})),
            "win_count": len(wins),
            "loss_count": len(losses),
            "win_rate": round(win_rate, 2),
            "total_pnl": round(total_pnl, 4),
            "avg_pnl_per_trade": round(avg_pnl, 4),
            "avg_win": round(avg_win, 4),
            "avg_loss": round(avg_loss, 4),
            "profit_factor": profit_factor,
            "max_drawdown_usd": round(max_drawdown, 4),
            "best_trade": best_trade,
            "worst_trade": worst_trade,
            "pair_stats": pair_stats,
            "strategy_stats": strategy_stats,
            "regime_stats": regime_stats,
            "session_stats": session_stats,
            "equity_curve": equity_curve[-60:],
            "daily_pnl": daily_pnl[-30:],
            "round_trips": list(reversed(completed))[:20],
            "generated_at": datetime.now(timezone.utc).isoformat(),
        }

    def _group_stats(self, completed: list[dict], key: str) -> dict[str, dict[str, Any]]:
        grouped: dict[str, dict[str, Any]] = {}
        for item in completed:
            label = str(item.get(key) or "UNKNOWN")
            stats = grouped.setdefault(label, {"trades": 0, "wins": 0, "total_pnl": 0.0})
            stats["trades"] += 1
            stats["total_pnl"] += float(item.get("pnl") or 0.0)
            if float(item.get("pnl") or 0.0) > 0:
                stats["wins"] += 1
        for label, stats in grouped.items():
            trades = stats["trades"]
            stats["win_rate"] = round(stats["wins"] / trades * 100, 1) if trades else 0.0
            stats["avg_pnl"] = round(stats["total_pnl"] / trades, 4) if trades else 0.0
            stats["total_pnl"] = round(stats["total_pnl"], 4)
        return grouped

    # ── Round-trip pairing ─────────────────────────────────────────────────

    def _pair_round_trips(self, trades: list[dict]) -> list[dict]:
        """Build closed round-trip records.

        Primary source: trades that already have a stored ``pnl`` field
        (written by paper_order close_meta and _auto_close_worker for both
        long-close sells and short-cover buys).

        Fallback: FIFO matching for old sell-side trades recorded before
        close_meta was introduced (long-only, no stored pnl).
        """
        open_lots: dict[str, list[dict]] = defaultdict(list)
        round_trips: list[dict] = []

        for t in trades:
            pair  = t.get("pair", "")
            side  = t.get("side", "")
            qty   = float(t.get("qty", 0))
            price = float(t.get("price", 0))
            ts    = t.get("timestamp", "")
            stored_pnl = t.get("pnl")  # None for opening trades

            if stored_pnl is not None:
                # This is a closing trade with an accurate pnl already computed:
                #   long-close: side="sell", pnl = proceeds - cost_basis
                #   short-cover: side="buy",  pnl = (entry - exit) * qty
                entry_price = t.get("entry_price") or price
                round_trips.append({
                    "pair": pair,
                    "qty": round(qty, 6),
                    "entry_price": round(float(entry_price), 6),
                    "exit_price": round(price, 6),
                    "pnl": round(float(stored_pnl), 4),
                    "pnl_pct": round(float(t.get("pnl_pct") or 0), 3),
                    "closed_at": ts,
                    "opened_at": t.get("opened_at"),
                    "strategy_profile": t.get("strategy_profile") or t.get("strategy_name") or "UNKNOWN",
                    "strategy_family": t.get("strategy_family") or "UNKNOWN",
                    "market_regime": t.get("market_regime") or "UNKNOWN",
                    "signal_confidence": t.get("signal_confidence"),
                    "session_bucket": self._session_bucket(ts),
                    "outcome": "WIN" if float(stored_pnl) > 0 else "LOSS",
                    "reason": t.get("reason"),
                    "auto": t.get("auto", False),
                })
                # Keep open_lots in sync: remove any lot for this pair if the
                # stored close fully liquidated it.
                if side == "sell" and open_lots[pair]:
                    rem = qty
                    while open_lots[pair] and rem > 1e-10:
                        lot = open_lots[pair][0]
                        used = min(lot["qty"], rem)
                        lot["qty"] -= used; rem -= used
                        if lot["qty"] <= 1e-10:
                            open_lots[pair].pop(0)

            elif side == "buy":
                # Entry for a long position — track for FIFO fallback
                open_lots[pair].append({"qty": qty, "price": price, "ts": ts})

            elif side == "sell":
                # Old sell without stored pnl — FIFO match as long close
                lots = open_lots[pair]
                sell_qty = qty
                cost_basis = 0.0
                while lots and sell_qty > 1e-10:
                    lot = lots[0]
                    matched = min(lot["qty"], sell_qty)
                    cost_basis += matched * lot["price"]
                    lot["qty"] -= matched; sell_qty -= matched
                    if lot["qty"] <= 1e-10:
                        lots.pop(0)
                if cost_basis > 0:
                    proceeds = qty * price
                    pnl = proceeds - cost_basis
                    pnl_pct = pnl / cost_basis * 100
                    round_trips.append({
                        "pair": pair, "qty": round(qty, 6),
                        "entry_price": round(cost_basis / qty, 6) if qty else 0,
                        "exit_price": round(price, 6),
                        "pnl": round(pnl, 4), "pnl_pct": round(pnl_pct, 3),
                        "closed_at": ts,
                        "opened_at": None,
                        "strategy_profile": t.get("strategy_profile") or "UNKNOWN",
                        "strategy_family": t.get("strategy_family") or "UNKNOWN",
                        "market_regime": t.get("market_regime") or "UNKNOWN",
                        "signal_confidence": t.get("signal_confidence"),
                        "session_bucket": self._session_bucket(ts),
                        "outcome": "WIN" if pnl > 0 else "LOSS",
                    })

        return round_trips

    def _session_bucket(self, timestamp: str) -> str:
        try:
            hour = datetime.fromisoformat(timestamp).hour
        except Exception:
            return "UNKNOWN"
        if 0 <= hour < 8:
            return "ASIA"
        if 8 <= hour < 16:
            return "EUROPE"
        return "US"

    # ── Equity curve ───────────────────────────────────────────────────────

    def _build_equity_curve(self, trades: list[dict], initial_cash: float) -> list[dict]:
        """Reconstruct equity after each trade (cash + holdings at trade price)."""
        cash = initial_cash
        holdings: dict[str, dict] = {}  # pair → {qty, avg_cost}
        curve: list[dict] = [{"ts": None, "equity": round(cash, 2), "label": "Start"}]

        for t in trades:
            pair  = t.get("pair", "")
            side  = t.get("side", "")
            qty   = float(t.get("qty", 0))
            price = float(t.get("price", 0))
            value = qty * price

            if side == "buy":
                cash -= value
                h = holdings.get(pair, {"qty": 0.0, "avg_cost": price, "total_cost": 0.0})
                new_total = h["total_cost"] + value
                new_qty   = h["qty"] + qty
                holdings[pair] = {
                    "qty": new_qty,
                    "avg_cost": new_total / new_qty if new_qty else price,
                    "total_cost": new_total,
                }

            elif side == "sell":
                cash += value
                h = holdings.get(pair)
                if h and h["qty"] > 0:
                    sell_frac = min(qty / h["qty"], 1.0)
                    h["total_cost"] -= h["total_cost"] * sell_frac
                    h["qty"] -= qty
                    if h["qty"] <= 1e-10:
                        del holdings[pair]
                    else:
                        holdings[pair] = h

            # Equity = cash + holdings valued at last known price
            holding_val = sum(
                hd["qty"] * (price if p == pair else hd["avg_cost"])
                for p, hd in holdings.items()
            )
            equity = cash + holding_val
            curve.append({
                "ts": t.get("timestamp"),
                "equity": round(equity, 2),
                "label": f"{side.upper()} {pair}",
            })

        return curve

    # ── Max drawdown ───────────────────────────────────────────────────────

    def _max_drawdown(self, equity_curve: list[dict]) -> float:
        """Maximum peak-to-trough drawdown in USD."""
        equities = [p["equity"] for p in equity_curve]
        if not equities:
            return 0.0
        peak = equities[0]
        max_dd = 0.0
        for e in equities:
            if e > peak:
                peak = e
            dd = peak - e
            if dd > max_dd:
                max_dd = dd
        return max_dd

    # ── Daily P&L ─────────────────────────────────────────────────────────

    def _daily_pnl(self, completed_trips: list[dict]) -> list[dict]:
        """Aggregate realized P&L by calendar date."""
        daily: dict[str, float] = {}
        for r in completed_trips:
            ts = r.get("closed_at", "") or ""
            day = ts[:10] if len(ts) >= 10 else "unknown"
            daily[day] = round(daily.get(day, 0.0) + r["pnl"], 4)
        return [{"date": d, "pnl": v} for d, v in sorted(daily.items())]

    # ── Empty state ────────────────────────────────────────────────────────

    @staticmethod
    def _empty(initial_cash: float) -> dict:
        return {
            "total_trades": 0, "total_buys": 0, "total_sells": 0,
            "completed_round_trips": 0, "open_positions": 0,
            "win_count": 0, "loss_count": 0, "win_rate": 0.0,
            "total_pnl": 0.0, "avg_pnl_per_trade": 0.0,
            "avg_win": 0.0, "avg_loss": 0.0, "profit_factor": None,
            "max_drawdown_usd": 0.0, "best_trade": None, "worst_trade": None,
            "pair_stats": {}, "strategy_stats": {}, "regime_stats": {}, "session_stats": {},
            "equity_curve": [], "daily_pnl": [], "round_trips": [],
            "generated_at": datetime.now(timezone.utc).isoformat(),
        }
