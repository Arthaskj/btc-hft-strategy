# -*- coding: utf-8 -*-
"""
03_watch_orderbook.py

Poll Polymarket CLOB orderbook for a given token_id (market).
Displays bids and asks with spread. If no token_id is provided via CLI,
uses a sample BTC market token.

Run: python examples/03_watch_orderbook.py [token_id]

Example token_id: 6957687045403623938451323657656634574623769812055303379618464058538062262549
"""

from __future__ import annotations

import sys
import os
sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

import time
from src.api import PMCLOBClient


def print_orderbook(book: dict, token_id: str, iteration: int) -> None:
    """Pretty-print a single orderbook snapshot."""
    bids = book.get("bids", [])
    asks = book.get("asks", [])

    best_bid = float(bids[0]["price"]) if bids else None
    best_ask = float(asks[0]["price"]) if asks else None
    spread = (best_ask - best_bid) if (best_bid and best_ask) else None

    print(f"\n--- CLOB Orderbook  |  token_id={token_id[:20]}...  |  Poll #{iteration} ---")
    print(f"  {'Bids':<6}  {'Price':>14}  {'Size':>12}  |  {'Asks':<6}  {'Price':>14}  {'Size':>12}")
    print("  " + "-" * 62)

    max_rows = max(len(bids), len(asks))
    for i in range(max_rows):
        b_side = ""
        a_side = ""
        if i < len(bids):
            b = bids[i]
            b_side = f"{float(b['price']):>14,.4f}  {float(b['size']):>12,.4f}"
        if i < len(asks):
            a = asks[i]
            a_side = f"{float(a['price']):>14,.4f}  {float(a['size']):>12,.4f}"

        sep = "  |  " if (b_side and a_side) else ("  |" if b_side else "|  ")
        print(f"  {b_side}{sep}{a_side}")

    print("  " + "-" * 62)
    if spread is not None:
        print(f"  Best Bid: {best_bid:,.4f}  |  Best Ask: {best_ask:,.4f}  |  Spread: {spread:,.4f} ({spread/best_bid*100:.4f}%)")
    print(f"  Total Bids: {len(bids)}  |  Total Asks: {len(asks)}")
    print()


def main() -> None:
    token_id = None
    if len(sys.argv) > 1:
        token_id = sys.argv[1]
    else:
        # A known BTC-related Polymarket token (Will BTC be above $100k by end of 2025?)
        # Replace with any valid token_id from Polymarket markets
        token_id = os.environ.get("PM_TOKEN_ID", "")

    if not token_id:
        print("[ERROR] No token_id provided. Pass as CLI argument or set PM_TOKEN_ID env var.")
        print("Example: python examples/03_watch_orderbook.py <token_id>")
        return

    client = PMCLOBClient()
    polls = 3
    poll_interval = 5  # seconds

    print(f"\n{'=' * 70}")
    print(f"  Polymarket CLOB Orderbook Watcher")
    print(f"  Token ID: {token_id}")
    print(f"  Polling:  {polls} times, {poll_interval}s interval")
    print(f"{'=' * 70}")

    for i in range(1, polls + 1):
        book = client.get_order_book(market_id=token_id, depth=10)
        if book:
            print_orderbook(book, token_id, i)
        else:
            print(f"[ERROR] Failed to fetch orderbook at poll #{i}")
        if i < polls:
            time.sleep(poll_interval)

    print("\nDone.")


if __name__ == "__main__":
    main()
