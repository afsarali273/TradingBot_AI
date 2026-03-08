"""
Strategy Manager — Loads and applies trading strategy configs.
Allows switching between different trading styles (scalping, swing, etc.)
"""
import json
import logging
from pathlib import Path
from typing import Any, Optional

LOGGER = logging.getLogger("strategy_manager")

STRATEGIES_FILE = Path(__file__).parent.parent / "user_data" / "trading_strategies.json"


class StrategyManager:
    """Manages multiple trading strategy configurations."""
    
    def __init__(self):
        self.config: dict[str, Any] = {}
        self.active_strategy_name: str = "ultra_scalp"
        self.active_strategy: dict[str, Any] = {}
        self.coin_filters: dict[str, Any] = {}
        self.load()
    
    def load(self) -> None:
        """Load strategy config from file."""
        try:
            if STRATEGIES_FILE.exists():
                self.config = json.loads(STRATEGIES_FILE.read_text())
                self.active_strategy_name = self.config.get("active_strategy", "ultra_scalp")
                strategies = self.config.get("strategies", {})
                self.active_strategy = strategies.get(self.active_strategy_name, {})
                self.coin_filters = self.config.get("coin_filters", {})
                LOGGER.info(
                    "Loaded strategy: %s (%s)",
                    self.active_strategy_name,
                    self.active_strategy.get("name", "Unknown")
                )
            else:
                LOGGER.warning("Strategy config not found: %s — using defaults", STRATEGIES_FILE)
                self._create_default()
        except Exception as exc:
            LOGGER.error("Failed to load strategy config: %s — using defaults", exc)
            self._create_default()
    
    def _create_default(self) -> None:
        """Fallback defaults if config missing."""
        self.active_strategy_name = "default"
        self.active_strategy = {
            "name": "Default",
            "tp_pct": 1.5,
            "sl_pct": 2.0,
            "check_interval_sec": 60,
            "min_confidence": 45,
            "min_rr": 0.85,
            "max_per_trade_usd": 500,
            "min_hold_minutes": 120,
            "coin_filter": "ALL",
            "cycle_interval_minutes": 30,
        }
        self.coin_filters = {"ALL": {"exclude": [], "min_volume_24h_usd": 0}}
    
    def get(self, key: str, default: Any = None) -> Any:
        """Get a parameter from active strategy."""
        return self.active_strategy.get(key, default)

    def get_strategy(self, strategy_name: Optional[str] = None) -> dict[str, Any]:
        """Get a raw strategy config by name, defaulting to the active strategy."""
        name = strategy_name or self.active_strategy_name
        return dict(self.config.get("strategies", {}).get(name, {}))
    
    def get_tp_pct(self) -> float:
        """Get Take-Profit percentage."""
        return float(self.get("tp_pct", 1.5))
    
    def get_sl_pct(self) -> float:
        """Get Stop-Loss percentage."""
        return float(self.get("sl_pct", 2.0))
    
    def get_check_interval(self) -> int:
        """Get TP/SL check interval in seconds."""
        return int(self.get("check_interval_sec", 60))
    
    def get_min_confidence(self) -> int:
        """Get minimum signal confidence %."""
        return int(self.get("min_confidence", 45))
    
    def get_min_rr(self) -> float:
        """Get minimum risk/reward ratio."""
        return float(self.get("min_rr", 0.85))
    
    def get_max_per_trade(self) -> float:
        """Get max USD per trade."""
        return float(self.get("max_per_trade_usd", 500))
    
    def get_min_hold_minutes(self) -> int:
        """Get minimum hold time in minutes."""
        return int(self.get("min_hold_minutes", 120))
    
    def get_cycle_interval(self) -> int:
        """Get agent cycle interval in minutes."""
        return int(self.get("cycle_interval_minutes", 30))

    def get_signal_style(self) -> str:
        """Get signal style/family for the active strategy."""
        return str(self.get("signal_style", "generic"))

    def get_approved_regimes(self) -> list[str]:
        """Get approved market regimes for the active strategy."""
        regimes = self.get("approved_regimes", [])
        return list(regimes) if isinstance(regimes, list) else []

    def get_entry_timeframe(self) -> str:
        """Get entry timeframe used by the strategy."""
        return str(self.get("entry_timeframe", "1h"))

    def get_trend_timeframe(self) -> str:
        """Get higher timeframe used for trend confirmation."""
        return str(self.get("trend_timeframe", "6h"))

    def get_scan_limit(self) -> int:
        """Get how many symbols to preselect/scan for the strategy."""
        return int(self.get("scan_limit", 20))

    def is_long_only(self) -> bool:
        """Whether the strategy should avoid shorts."""
        return bool(self.get("long_only", False))

    def get_strategy_profile(self, strategy_name: Optional[str] = None) -> dict[str, Any]:
        """Get a normalized rich strategy profile for engine consumers."""
        strategy_name = strategy_name or self.active_strategy_name
        strategy = self.get_strategy(strategy_name)
        signal_style = str(strategy.get("signal_style", "generic"))
        candidate_strategies = strategy.get("candidate_strategies", [])
        return {
            "name": strategy_name,
            "display_name": strategy.get("name", strategy_name),
            "signal_style": signal_style,
            "approved_regimes": list(strategy.get("approved_regimes", [])),
            "entry_timeframe": str(strategy.get("entry_timeframe", "1h")),
            "trend_timeframe": str(strategy.get("trend_timeframe", "6h")),
            "scan_limit": int(strategy.get("scan_limit", 20) or 20),
            "coin_filter_name": str(strategy.get("coin_filter", "ALL")),
            "coin_filter": self.coin_filters.get(str(strategy.get("coin_filter", "ALL")), {"exclude": [], "min_volume_24h_usd": 0}),
            "preferred_pairs": strategy.get("preferred_pairs") or [],
            "tp_pct": float(strategy.get("tp_pct", 1.5) or 1.5),
            "sl_pct": float(strategy.get("sl_pct", 2.0) or 2.0),
            "min_confidence": int(strategy.get("min_confidence", 45) or 45),
            "min_rr": float(strategy.get("min_rr", 0.85) or 0.85),
            "max_per_trade_usd": float(strategy.get("max_per_trade_usd", 500) or 500),
            "min_hold_minutes": int(strategy.get("min_hold_minutes", 120) or 120),
            "cycle_interval_minutes": int(strategy.get("cycle_interval_minutes", 30) or 30),
            "long_only": bool(strategy.get("long_only", False)),
            "autonomous_mode": signal_style == "autonomous",
            "candidate_strategies": list(candidate_strategies) if isinstance(candidate_strategies, list) else [],
            "config": dict(strategy),
        }

    def is_autonomous_mode(self) -> bool:
        """Whether the current active strategy is the autonomous meta-strategy."""
        return str(self.get("signal_style", "generic")) == "autonomous"

    def get_autonomous_candidates(self) -> list[str]:
        """Return the strategy names the autonomous mode may choose from."""
        raw = self.active_strategy.get("candidate_strategies", []) if self.is_autonomous_mode() else []
        if isinstance(raw, list) and raw:
            return [
                str(name) for name in raw
                if name in self.config.get("strategies", {})
                and str(self.config.get("strategies", {}).get(name, {}).get("signal_style", "generic")) != "autonomous"
            ]
        return [
            name for name in self.list_strategies()
            if name != self.active_strategy_name
            and str(self.config.get("strategies", {}).get(name, {}).get("signal_style", "generic")) != "autonomous"
        ]
    
    def get_coin_filter_name(self) -> str:
        """Get coin filter mode name."""
        return str(self.get("coin_filter", "ALL"))
    
    def get_coin_filter(self) -> dict[str, Any]:
        """Get coin filter configuration."""
        filter_name = self.get_coin_filter_name()
        return self.coin_filters.get(filter_name, {"exclude": [], "min_volume_24h_usd": 0})
    
    def get_preferred_pairs(self) -> Optional[list[str]]:
        """Get preferred trading pairs if specified."""
        pairs = self.get("preferred_pairs")
        return pairs if pairs else None
    
    def should_exclude_coin(self, symbol: str) -> bool:
        """Check if a coin should be excluded per active filter."""
        coin_filter = self.get_coin_filter()
        base = symbol.split("/")[0] if "/" in symbol else symbol
        
        # Include-only mode
        if "include" in coin_filter:
            return base not in coin_filter["include"]
        
        # Exclude mode
        excluded = coin_filter.get("exclude", [])
        return base in excluded
    
    def list_strategies(self) -> list[str]:
        """List all available strategy names."""
        return list(self.config.get("strategies", {}).keys())
    
    def switch_strategy(self, strategy_name: str) -> bool:
        """Switch to a different strategy and save config."""
        strategies = self.config.get("strategies", {})
        if strategy_name not in strategies:
            LOGGER.error("Strategy not found: %s", strategy_name)
            return False
        
        self.config["active_strategy"] = strategy_name
        self.active_strategy_name = strategy_name
        self.active_strategy = strategies[strategy_name]
        
        try:
            STRATEGIES_FILE.write_text(json.dumps(self.config, indent=2))
            LOGGER.info("Switched to strategy: %s (%s)", strategy_name, self.active_strategy.get("name"))
            return True
        except Exception as exc:
            LOGGER.error("Failed to save strategy switch: %s", exc)
            return False
    
    def get_summary(self) -> dict[str, Any]:
        """Get a summary of active strategy for display."""
        return {
            "name": self.active_strategy_name,
            "display_name": self.get("name", "Unknown"),
            "description": self.get("description", ""),
            "signal_style": self.get_signal_style(),
            "approved_regimes": self.get_approved_regimes(),
            "entry_timeframe": self.get_entry_timeframe(),
            "trend_timeframe": self.get_trend_timeframe(),
            "scan_limit": self.get_scan_limit(),
            "long_only": self.is_long_only(),
            "tp_pct": self.get_tp_pct(),
            "sl_pct": self.get_sl_pct(),
            "check_interval_sec": self.get_check_interval(),
            "min_confidence": self.get_min_confidence(),
            "min_rr": self.get_min_rr(),
            "max_per_trade_usd": self.get_max_per_trade(),
            "min_hold_minutes": self.get_min_hold_minutes(),
            "coin_filter": self.get_coin_filter_name(),
            "cycle_interval_minutes": self.get_cycle_interval(),
            "autonomous_mode": self.is_autonomous_mode(),
            "candidate_strategies": self.get_autonomous_candidates() if self.is_autonomous_mode() else [],
            "notes": self.get("notes", ""),
        }


# Global singleton instance
_STRATEGY_MANAGER: Optional[StrategyManager] = None


def get_strategy_manager() -> StrategyManager:
    """Get or create the global StrategyManager singleton."""
    global _STRATEGY_MANAGER
    if _STRATEGY_MANAGER is None:
        _STRATEGY_MANAGER = StrategyManager()
    return _STRATEGY_MANAGER


def reload_strategy() -> None:
    """Force reload strategy config from disk."""
    global _STRATEGY_MANAGER
    if _STRATEGY_MANAGER is not None:
        _STRATEGY_MANAGER.load()
