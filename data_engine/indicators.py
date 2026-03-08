from __future__ import annotations

import pandas as pd
from ta.momentum import RSIIndicator
from ta.trend import EMAIndicator, MACD


def _true_range(df: pd.DataFrame) -> pd.Series:
    high_low = df["high"] - df["low"]
    high_close = (df["high"] - df["close"].shift(1)).abs()
    low_close = (df["low"] - df["close"].shift(1)).abs()
    return pd.concat([high_low, high_close, low_close], axis=1).max(axis=1)


def enrich_indicators(df: pd.DataFrame) -> pd.DataFrame:
    out = df.copy()
    out = out.sort_values("timestamp").reset_index(drop=True)
    out["rsi"] = RSIIndicator(out["close"], window=14).rsi()
    out["ema_fast"] = EMAIndicator(out["close"], window=9).ema_indicator()
    out["ema_slow"] = EMAIndicator(out["close"], window=21).ema_indicator()
    out["ema_trend"] = EMAIndicator(out["close"], window=50).ema_indicator()

    macd = MACD(out["close"], window_slow=26, window_fast=12, window_sign=9)
    out["macd"] = macd.macd()
    out["macd_signal"] = macd.macd_signal()
    out["macd_hist"] = out["macd"] - out["macd_signal"]

    out["momentum"] = out["close"].pct_change(3)
    out["vol_ma"] = out["volume"].rolling(20).mean()
    out["volume_spike"] = out["volume"] > (1.5 * out["vol_ma"])
    vol_denom = out["vol_ma"].replace(0, pd.NA)
    out["volume_ratio"] = (out["volume"] / vol_denom).fillna(0.0)

    out["bb_mid"] = out["close"].rolling(20).mean()
    bb_std = out["close"].rolling(20).std(ddof=0)
    out["bb_upper"] = out["bb_mid"] + (2.0 * bb_std)
    out["bb_lower"] = out["bb_mid"] - (2.0 * bb_std)
    bb_width = (out["bb_upper"] - out["bb_lower"])
    out["bb_width_pct"] = (bb_width / out["close"] * 100).fillna(0.0)
    bb_width_safe = bb_width.replace(0, pd.NA)
    out["bb_position"] = ((out["close"] - out["bb_lower"]) / bb_width_safe).clip(lower=0.0, upper=1.0).fillna(0.5)

    tr = _true_range(out)
    out["atr"] = tr.rolling(14).mean()
    out["atr_pct"] = (out["atr"] / out["close"] * 100).fillna(0.0)

    returns = out["close"].pct_change().fillna(0.0)
    out["volatility"] = returns.rolling(30).std().fillna(0.0)
    out["volatility_pct"] = (out["volatility"] * 100).fillna(0.0)
    out["price_vs_ema_slow_pct"] = ((out["close"] - out["ema_slow"]) / out["close"] * 100).fillna(0.0)
    out["price_vs_ema_trend_pct"] = ((out["close"] - out["ema_trend"]) / out["close"] * 100).fillna(0.0)
    out["range_high_20"] = out["high"].rolling(20).max()
    out["range_low_20"] = out["low"].rolling(20).min()
    out["trend_strength_pct"] = ((out["ema_fast"] - out["ema_slow"]).abs() / out["close"] * 100).fillna(0.0)
    return out


def summarize_latest(df: pd.DataFrame, pair: str) -> dict:
    row = df.iloc[-1]
    trend = "up" if row["ema_fast"] > row["ema_slow"] else "down"
    trend_regime = "ranging"
    if row.get("trend_strength_pct", 0.0) > 1.0:
        trend_regime = "uptrend" if trend == "up" else "downtrend"
    return {
        "coin": pair,
        "timestamp": row["timestamp"].isoformat() if "timestamp" in row else "",
        "price": float(row["close"]),
        "rsi": float(row["rsi"]),
        "ema_fast": float(row["ema_fast"]),
        "ema_slow": float(row["ema_slow"]),
        "ema_trend": float(row["ema_trend"]) if pd.notna(row.get("ema_trend")) else 0.0,
        "macd": float(row["macd"]),
        "macd_signal": float(row["macd_signal"]),
        "macd_hist": float(row["macd_hist"]) if pd.notna(row.get("macd_hist")) else 0.0,
        "volume_spike": bool(row["volume_spike"]),
        "volume_ratio": float(row["volume_ratio"]) if pd.notna(row.get("volume_ratio")) else 0.0,
        "momentum": float(row["momentum"]) if pd.notna(row["momentum"]) else 0.0,
        "volatility": float(row["volatility"]) if pd.notna(row["volatility"]) else 0.0,
        "volatility_pct": float(row["volatility_pct"]) if pd.notna(row.get("volatility_pct")) else 0.0,
        "atr": float(row["atr"]) if pd.notna(row.get("atr")) else 0.0,
        "atr_pct": float(row["atr_pct"]) if pd.notna(row.get("atr_pct")) else 0.0,
        "bb_position": float(row["bb_position"]) if pd.notna(row.get("bb_position")) else 0.5,
        "bb_width_pct": float(row["bb_width_pct"]) if pd.notna(row.get("bb_width_pct")) else 0.0,
        "price_vs_ema_slow_pct": float(row["price_vs_ema_slow_pct"]) if pd.notna(row.get("price_vs_ema_slow_pct")) else 0.0,
        "price_vs_ema_trend_pct": float(row["price_vs_ema_trend_pct"]) if pd.notna(row.get("price_vs_ema_trend_pct")) else 0.0,
        "trend_strength_pct": float(row["trend_strength_pct"]) if pd.notna(row.get("trend_strength_pct")) else 0.0,
        "range_high_20": float(row["range_high_20"]) if pd.notna(row.get("range_high_20")) else 0.0,
        "range_low_20": float(row["range_low_20"]) if pd.notna(row.get("range_low_20")) else 0.0,
        "volume": float(row["volume"]),
        "trend": trend,
        "regime": trend_regime,
    }
