# -*- coding: utf-8 -*-
"""
05_pnl_audit.py

Demonstrate PnL dual verification using the PnlVerifier class.

Method 1 — Cash Flow Replay:
    Sums the realized PnL of all closed trades.

Method 2 — Position Change Reconciliation:
    Computes: Final Balance - Initial Balance.

The script builds a mock trade history, runs both methods,
and displays the comparison using the FeishuFormatter.

Run: python examples/05_pnl_audit.py
"""

from __future__ import annotations

import sys
import os
sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from datetime import datetime, timezone
from src.formatter import FeishuFormatter, PnlVerifier


def main() -> None:
    # ── Setup: mock trade history ──────────────────────────────
    initial_balance = 1.000_000  # BTC
    final_balance   = 1.053_847  # BTC (after 10 trades)

    # Simulated closed trades (pnl in BTC, close_time in ms)
    trades = [
        ( 0.012_345, 1714400000000),   # Trade 1: +0.0123 BTC
        (-0.003_821, 1714410000000),   # Trade 2: -0.0038 BTC
        ( 0.008_912, 1714420000000),   # Trade 3: +0.0089 BTC
        ( 0.001_234, 1714430000000),   # Trade 4: +0.0012 BTC
        (-0.005_678, 1714440000000),   # Trade 5: -0.0057 BTC
        ( 0.021_456, 1714450000000),   # Trade 6: +0.0215 BTC
        (-0.001_890, 1714460000000),   # Trade 7: -0.0019 BTC
        ( 0.009_321, 1714470000000),   # Trade 8: +0.0093 BTC
        ( 0.004_567, 1714480000000),   # Trade 9: +0.0046 BTC
        ( 0.006_789, 1714490000000),   # Trade 10: +0.0068 BTC
    ]

    # ── PnlVerifier ────────────────────────────────────────────
    verifier = PnlVerifier(initial_balance=initial_balance)

    print("=" * 68)
    print("  PnL Dual Verification — BTC Trading Account")
    print("=" * 68)

    print(f"\n  Initial Balance: {initial_balance:.6f} BTC")
    print(f"  Final Balance:   {final_balance:.6f} BTC")
    print(f"\n  Closed Trades ({len(trades)} total):")
    print(f"  {'#':<4}  {'PnL (BTC)':>12}  {'Close Time (UTC)':<22}")
    print("  " + "-" * 42)

    for i, (pnl, close_ms) in enumerate(trades, 1):
        dt = datetime.fromtimestamp(close_ms / 1000, tz=timezone.utc).strftime("%Y-%m-%d %H:%M")
        sign = "+" if pnl >= 0 else ""
        print(f"  {i:<4}  {sign}{pnl:>11.6f}  {dt:<22}")

    # Feed trades into verifier
    for pnl, close_ms in trades:
        verifier.add_trade(pnl=pnl, close_time_ms=close_ms)
    verifier.set_final_balance(final_balance)

    # ── Results ─────────────────────────────────────────────────
    method1 = verifier.method1_pnl
    method2 = verifier.method2_pnl
    discrepancy = verifier.discrepancy
    mape = verifier.mape

    print("\n  " + "=" * 66)
    print("  Verification Results:")
    print("  " + "=" * 66)
    print(f"  Method 1 — Cash Flow Replay:    {method1:>+.6f} BTC")
    print(f"  Method 2 — Balance Change:      {method2:>+.6f} BTC")
    print(f"  Discrepancy (M1 - M2):          {discrepancy:>+.6f} BTC")
    print(f"  MAPE:                            {mape*100:.4f}%")
    print("  " + "-" * 66)
    status = "✅ VERIFIED" if mape < 0.01 else ("⚠️ WARNING" if mape < 0.05 else "❌ FAILED")
    print(f"  Status: {status}")
    print("  " + "=" * 66)

    # ── Feishu Card (printed as dict for demonstration) ────────
    formatter = FeishuFormatter()
    card = formatter.pnl_verification(
        method1_pnl=method1,
        method2_pnl=method2,
        discrepancy=discrepancy,
        mape=mape,
        trades=[{"pnl": p, "close_time": t} for p, t in trades],
        initial_balance=initial_balance,
        final_balance=final_balance,
    )
    print("\n  Feishu Card payload (first 300 chars):")
    import json
    card_str = json.dumps(card, indent=2, ensure_ascii=False)
    print("  " + card_str[:300] + ("\n  ... (truncated)" if len(card_str) > 300 else ""))

    print("\nDone.")


if __name__ == "__main__":
    main()
