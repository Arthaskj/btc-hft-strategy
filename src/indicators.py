# -*- coding: utf-8 -*-
"""
Technical indicator calculations (pure Python, no TA-Lib).
Reference: btc_hft_trader.py IndicatorEngine
"""

from __future__ import annotations

import math
from typing import List, Tuple


# ═══════════════════════════════════════════════════════════
# EMA helper
# ═══════════════════════════════════════════════════════════

def _ema(values: List[float], period: int) -> List[float]:
    """Internal EMA calculation (raw list output)."""
    if len(values) < period:
        return []
    k = 2 / (period + 1)
    ema = [sum(values[:period]) / period]
    for v in values[period:]:
        ema.append(v * k + ema[-1] * (1 - k))
    return ema


def calc_ema(prices: List[float], period: int) -> float:
    """Exponential moving average (scalar result)."""
    ema = _ema(prices, period)
    return ema[-1] if ema else prices[-1] if prices else 0.0


# ═══════════════════════════════════════════════════════════
# MACD (12, 26, 9)
# ═══════════════════════════════════════════════════════════

def calc_macd(
    prices: List[float],
    fast: int = 12,
    slow: int = 26,
    signal: int = 9,
) -> Tuple[float, float, float]:
    """
    MACD indicator.

    Returns:
        (macd_line, signal_line, histogram)
    """
    if len(prices) < slow:
        return 0.0, 0.0, 0.0
    ema_fast = _ema(prices, fast)   # len = len(prices) - fast + 1
    ema_slow = _ema(prices, slow)   # len = len(prices) - slow + 1
    # Align: ema_fast[0] corresponds to prices[fast-1], ema_slow[0] to prices[slow-1]
    # Both should start from the same point in terms of the MACD series
    offset = slow - fast  # how many extra items ema_fast has at the start
    aligned_fast = ema_fast[offset:]  # drop first offset items so both start at same logical point
    if len(aligned_fast) < signal:
        return 0.0, 0.0, 0.0
    macd_line = [aligned_fast[i] - ema_slow[i] for i in range(len(ema_slow))]
    sig = _ema(macd_line, signal)
    if len(sig) == 0:
        return 0.0, 0.0, 0.0
    macd = macd_line[-1]
    sig_val = sig[-1]
    hist = macd - sig_val
    return macd, sig_val, hist


# ═══════════════════════════════════════════════════════════
# RSI (14)
# ═══════════════════════════════════════════════════════════

def calc_rsi(prices: List[float], period: int = 14) -> float:
    """
    Relative Strength Index.

    Returns:
        RSI value (0–100)
    """
    if len(prices) < period + 1:
        return 50.0
    deltas = [prices[i] - prices[i - 1] for i in range(1, len(prices))]
    gains = [d for d in deltas[-period:] if d > 0]
    losses = [-d for d in deltas[-period:] if d < 0]
    avg_gain = sum(gains) / period if gains else 0.0
    avg_loss = sum(losses) / period if losses else 0.0
    if avg_loss == 0:
        return 100.0
    rs = avg_gain / avg_loss
    return 100 - (100 / (1 + rs))


# ═══════════════════════════════════════════════════════════
# Bollinger Bands (20, 2)
# ═══════════════════════════════════════════════════════════

def calc_bollinger(
    prices: List[float],
    period: int = 20,
    std_mult: float = 2.0,
) -> Tuple[float, float, float, float, float]:
    """
    Bollinger Bands.

    Returns:
        (upper, mid, lower, width, position)
        position: 0 = lower band, 0.5 = mid band, 1 = upper band
    """
    if len(prices) < period:
        last = prices[-1]
        return last, last, last, 0.0, 0.5
    window = prices[-period:]
    mid = sum(window) / period
    variance = sum((p - mid) ** 2 for p in window) / period
    std = math.sqrt(variance)
    upper = mid + std_mult * std
    lower = mid - std_mult * std
    width = (upper - lower) / mid if mid > 0 else 0.0
    position = (prices[-1] - lower) / (upper - lower) if upper != lower else 0.5
    return upper, mid, lower, width, position


# ═══════════════════════════════════════════════════════════
# Volume ratio
# ═══════════════════════════════════════════════════════════

def calc_volume_ratio(volumes: List[float], period: int = 20) -> float:
    """Current volume / N-period average volume."""
    if len(volumes) < period:
        return 1.0
    avg = sum(volumes[-period:]) / period
    return volumes[-1] / avg if avg > 0 else 1.0