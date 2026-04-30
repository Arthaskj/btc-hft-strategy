# -*- coding: utf-8 -*-
"""
01_fetch_okx_kline.py

Fetch the latest 120 1-minute K-lines from OKX for BTC-USDT-SWAP
and print them as a formatted table.

Run: python examples/01_fetch_okx_kline.py
"""

from __future__ import annotations

import sys
import os
sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from datetime import datetime, timezone
from src.api import OKXClient


def main() -> None:
    client = OKXClient()
    klines = client.get_klines(inst_id="BTC-USDT-SWAP", bar="1m", limit=120)

    if not klines:
        print("[ERROR] Failed to fetch K-lines from OKX")
        return

    # Header
    print("=" * 72)
    print(f"  OKX BTC-USDT-SWAP  —  Latest {len(klines)} × 1m K-lines")
    print("=" * 72)
    print(f"{'#':>4}  {'Timestamp':<22}  {'Open':>12}  {'High':>12}  {'Low':>12}  {'Close':>12}  {'Volume':>14}")
    print("-" * 72)

    for i, k in enumerate(reversed(klines), 1):
        ts = datetime.fromtimestamp(k["ts"] / 1000, tz=timezone.utc).strftime("%Y-%m-%d %H:%M:%S")
        print(
            f"{i:>4}  {ts:<22}  "
            f"{k['o']:>12,.2f}  {k['h']:>12,.2f}  {k['l']:>12,.2f}  "
            f"{k['c']:>12,.2f}  {k['vol']:>14,.0f}"
        )

    print("-" * 72)
    print(f"  Total: {len(klines)} bars  |  Latest close: {klines[-1]['c']:,.2f}")
    print("=" * 72)


if __name__ == "__main__":
    main()
