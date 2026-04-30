# Trade Examples

Self-contained example scripts demonstrating the `src/` module capabilities of the BTC trading system.

## Index

| # | Script | Description |
|---|--------|-------------|
| 1 | `01_fetch_okx_kline.py` | Fetch latest 120 × 1m K-lines from OKX for BTC-USDT-SWAP and print as a formatted table |
| 2 | `02_fetch_pm_markets.py` | Fetch active Polymarket BTC markets via Gamma API and display question, probability, end_date, liquidity |
| 3 | `03_watch_orderbook.py` | Poll Polymarket CLOB orderbook for a given token_id and display bids/asks with spread (3 polls, 5s interval) |
| 4 | `04_calculate_indicators.py` | Fetch OKX K-lines and calculate MACD, RSI, Bollinger Bands, printing latest values with interpretation |
| 5 | `05_pnl_audit.py` | Demonstrate PnL dual verification using `PnlVerifier` — cash flow replay vs. balance change reconciliation |

## Usage

All scripts are standalone and can be run directly:

```bash
# From the trade/ root directory:
python examples/01_fetch_okx_kline.py
python examples/02_fetch_pm_markets.py
python examples/03_watch_orderbook.py <token_id>   # pass a Polymarket token_id
python examples/04_calculate_indicators.py
python examples/05_pnl_audit.py
```

## Dependencies

All examples import from `src/` modules:

- `src.api` — `Requester`, `OKXClient`, `PMGammaClient`, `PMCLOBClient`
- `src.indicators` — `calc_macd`, `calc_rsi`, `calc_bollinger`
- `src.formatter` — `FeishuFormatter`, `PnlVerifier`

Ensure the project root is in `PYTHONPATH` (handled automatically when running from `/root/ws/trade/`).
