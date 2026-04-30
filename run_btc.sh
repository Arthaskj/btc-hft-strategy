#!/bin/bash
cd /root/ws/trade
exec python3 btc_trade.py >> live_trades_v6.log 2>&1
