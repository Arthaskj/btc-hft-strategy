# -*- coding: utf-8 -*-
"""
04_calculate_indicators.py

Fetch 120 × 1m OKX K-lines for BTC-USDT-SWAP and calculate:
  - MACD (12, 26, 9)
  - RSI (14)
  - Bollinger Bands (20, 2)

Prints the latest values in a formatted table.

Run: python examples/04_calculate_indicators.py
"""

from __future__ import annotations

import sys
import os
sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from datetime import datetime, timezone
from src.api import OKXClient
from src.indicators import calc_macd, calc_rsi, calc_bollinger


def main() -> None:
    client = OKXClient()
    klines = client.get_klines(inst_id="BTC-USDT-SWAP", bar="1m", limit=120)

    if not klines:
        print("[ERROR] Failed to fetch K-lines from OKX")
        return

    closes = [k["c"] for k in klines]
    volumes = [k["vol"] for k in klines]
    ts = klines[-1]["ts"]

    # Calculate indicators
    macd_val, macd_sig, macd_hist = calc_macd(closes)
    rsi_val = calc_rsi(closes, period=14)
    bb_upper, bb_mid, bb_lower, bb_width, bb_pos = calc_bollinger(closes)

    latest_price = closes[-1]
    dt = datetime.fromtimestamp(ts / 1000, tz=timezone.utc).strftime("%Y-%m-%d %H:%M:%S")

    # Print results
    print("=" * 65)
    print(f"  Technical Indicators  —  BTC-USDT-SWAP  1m  @ {dt}")
    print("=" * 65)

    print(f"\n  Price Data:")
    print(f"    Latest Close:  {latest_price:>12,.2f}  USDT")
    print(f"    120 bars from {datetime.fromtimestamp(klines[0]['ts']/1000, tz=timezone.utc).strftime('%H:%M:%S')} to {dt}")

    print(f"\n  ── MACD (12, 26, 9) ──────────────────────────────")
    print(f"    MACD Line:     {macd_val:>+12.4f}")
    print(f"    Signal Line:   {macd_sig:>+12.4f}")
    print(f"    Histogram:     {macd_hist:>+12.4f}  ({'bullish' if macd_hist > 0 else 'bearish'})")

    print(f"\n  ── RSI (14) ────────────────────────────────────")
    print(f"    RSI:           {rsi_val:>12.2f}  ({'overbought' if rsi_val > 70 else 'oversold' if rsi_val < 30 else 'neutral'})")

    print(f"\n  ── Bollinger Bands (20, 2) ─────────────────────")
    print(f"    Upper Band:   {bb_upper:>12,.2f}")
    print(f"    Mid Band (MA): {bb_mid:>12,.2f}")
    print(f"    Lower Band:   {bb_lower:>12,.2f}")
    print(f"    Bandwidth:     {bb_width:>12.4f}")
    print(f"    Position:      {bb_pos:>12.2%}  ({'near upper band' if bb_pos > 0.8 else 'near lower band' if bb_pos < 0.2 else 'mid-range'})")

    print(f"\n  ── Volume ──────────────────────────────────────")
    avg_vol = sum(volumes) / len(volumes)
    vol_ratio = volumes[-1] / avg_vol if avg_vol > 0 else 1.0
    print(f"    Latest Vol:    {volumes[-1]:>14,.0f}")
    print(f"    Avg Vol (120): {avg_vol:>14,.0f}")
    print(f"    Vol Ratio:     {vol_ratio:>12.2f}x  ({'high' if vol_ratio > 1.5 else 'low' if vol_ratio < 0.5 else 'normal'})")

    print("\n" + "=" * 65)


if __name__ == "__main__":
    main()
