# -*- coding: utf-8 -*-
"""
02_fetch_pm_markets.py

Fetch active Polymarket BTC markets via the Gamma API
and display them as a table showing question, probability, end_date, and liquidity.

Run: python examples/02_fetch_pm_markets.py
"""

from __future__ import annotations

import sys
import os
sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from src.api import PMGammaClient


def main() -> None:
    client = PMGammaClient()
    markets = client.get_markets(limit=100, closed=False)

    if not markets:
        print("[ERROR] Failed to fetch markets from Polymarket")
        return

    # Filter for BTC-related markets (case-insensitive)
    btc_markets = [
        m for m in markets
        if isinstance(m, dict) and "question" in m
        and ("btc" in m.get("question", "").lower() or "bitcoin" in m.get("question", "").lower())
    ]

    print("=" * 90)
    print(f"  Polymarket BTC Markets  —  {len(btc_markets)} active")
    print("=" * 90)
    print(f"{'#':<3}  {'Question':<50}  {'Prob':>6}  {'End Date':<12}  {'Liquidity':>12}")
    print("-" * 90)

    if not btc_markets:
        print("  No active BTC markets found.")
        for i, m in enumerate(markets[:10], 1):
            q = m.get("question", "N/A")[:48]
            print(f"{i:<3}  {q:<50}")
        print("  (Showing first 10 non-BTC markets above)")
    else:
        for i, m in enumerate(btc_markets, 1):
            question = m.get("question", "N/A")[:48]
            # Probability from 'outcomePrices' or 'price' field
            prob_raw = m.get("outcomePrices") or m.get("price") or ["0"]
            try:
                prob = float(prob_raw[0]) if isinstance(prob_raw, list) else float(prob_raw)
                prob_str = f"{prob:.2%}"
            except (ValueError, TypeError):
                prob_str = "N/A"

            end_date = m.get("end_date", "N/A")
            if end_date and len(end_date) > 10:
                end_date = end_date[:10]

            liquidity = m.get("liquidity", m.get("volume", 0))
            try:
                liq_str = f"${liquidity:,.0f}"
            except (ValueError, TypeError):
                liq_str = "N/A"

            print(f"{i:<3}  {question:<50}  {prob_str:>6}  {end_date:<12}  {liq_str:>12}")

    print("-" * 90)
    print(f"  Source: Polymarket Gamma API  |  Retrieved: {len(markets)} total markets")
    print("=" * 90)


if __name__ == "__main__":
    main()
