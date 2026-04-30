#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""
BTC 日内高频量化交易系统
数据源: Binance WebSocket K线 + Polymarket BTC Up/Down
策略:  Polymarket概率 × Binance技术指标 信号融合
执行:  虚拟交易 + 每日飞书报告
回测:  Optuna 参数优化
"""

from __future__ import annotations

import json
import math
import os
import signal
import sys
import time
import threading
import socket
from collections import deque
from dataclasses import dataclass, field, asdict
from datetime import datetime, timezone
from typing import Any, Dict, List, Optional, Tuple
from zoneinfo import ZoneInfo

import requests

# ═══════════════════════════════════════════════════════════
# 常量
# ═══════════════════════════════════════════════════════════
BEIJING_TZ    = ZoneInfo("Asia/Shanghai")
LOCAL_FMT     = "%Y-%m-%d %H:%M:%S"
DATE_FMT      = "%Y-%m-%d"

# Binance
BN_WS_BASE    = "wss://stream.binance.com:9443/ws"
BN_REST_BASE  = "https://api.binance.com/api/v3"

# Polymarket
GAMMA_BASE    = "https://gamma-api.polymarket.com"
CLOB_BASE     = "https://clob.polymarket.com"

# 交易参数（可在回测中优化）
DEFAULT_STOP_LOSS     = 0.02    # 2% 止损
DEFAULT_TAKE_PROFIT  = 0.03    # 3% 止盈
DEFAULT_MAX_HOLD_MINS = 30      # 最长持仓 30 分钟强制平
DEFAULT_POSITION_SIZE = 100    # 每笔仓位大小（USDT）

POLL_INTERVAL        = 60     # 主循环间隔（秒）
REPORT_INTERVAL       = 300    # 飞书推送间隔（秒）

STOP_GLOBAL = False

SESSION = requests.Session()
SESSION.headers.update({
    "User-Agent": (
        "Mozilla/5.0 (Macintosh; Intel Mac OS X 10_15_7) "
        "AppleWebKit/537.36 (KHTML, like Gecko) "
        "Chrome/135.0.0.0 Safari/537.36"
    ),
    "Accept": "application/json",
})


# ═══════════════════════════════════════════════════════════
# 工具函数
# ═══════════════════════════════════════════════════════════
def now_local() -> datetime:
    return datetime.now(BEIJING_TZ)


def now_str() -> str:
    return now_local().strftime(LOCAL_FMT)


def today_str() -> str:
    return now_local().strftime(DATE_FMT)


def ts_ms() -> int:
    return int(time.time() * 1000)


def to_float(v: Any, default: float = 0.0) -> float:
    try:
        return float(v)
    except Exception:
        return default


def parse_json_maybe(v: Any) -> Any:
    if isinstance(v, str):
        s = v.strip()
        if s.startswith("[") or s.startswith("{"):
            try:
                return json.loads(s)
            except Exception:
                return v
    return v


def load_env_file(path: str) -> Dict[str, str]:
    loaded: Dict[str, str] = {}
    if not os.path.exists(path):
        return loaded
    try:
        with open(path, "r", encoding="utf-8") as f:
            for line in f:
                line = line.strip()
                if not line or line.startswith("#") or "=" not in line:
                    continue
                key, val = line.split("=", 1)
                key, val = key.strip(), val.strip()
                if not key:
                    continue
                if len(val) >= 2 and val[0] == val[-1] and val[0] in {"'", '"'}:
                    val = val[1:-1]
                loaded[key] = val
                os.environ.setdefault(key, val)
    except Exception:
        return loaded
    return loaded


def env_str(names: str | Tuple[str, ...], default: str = "") -> str:
    for n in ((names,) if isinstance(names, str) else names):
        v = os.getenv(n)
        if v not in (None, ""):
            return v
    return default


def env_float(names: str | Tuple[str, ...], default: float = 0.0) -> float:
    for n in ((names,) if isinstance(names, str) else names):
        v = os.getenv(n)
        if v in (None, ""):
            continue
        try:
            return float(v)
        except Exception:
            continue
    return default


def safe_get(url: str, params: Optional[Dict] = None,
             method: str = "GET", json_body: Any = None) -> Any:
    try:
        if method == "GET":
            r = SESSION.get(url, params=params, timeout=15)
        else:
            r = SESSION.post(url, json=json_body, timeout=15)
        r.raise_for_status()
        return r.json()
    except Exception as e:
        print(f"[HTTP] {method} {url} 失败: {e}")
        return None


def safe_send_webhook(webhook: str, payload: dict) -> bool:
    try:
        r = SESSION.post(webhook, json=payload, timeout=10)
        r.raise_for_status()
        return r.json().get("code", 0) == 0
    except Exception as e:
        print(f"[Webhook] 发送失败: {e}")
        return False


def handle_signal(signum, frame):
    global STOP_GLOBAL
    STOP_GLOBAL = True


signal.signal(signal.SIGINT, handle_signal)
signal.signal(signal.SIGTERM, handle_signal)


# ═══════════════════════════════════════════════════════════
# 数据模型
# ═══════════════════════════════════════════════════════════
@dataclass
class OHLCV:
    """一根 K 线"""
    t: int          # 开盘时间戳 ms
    o: float        # 开盘价
    h: float        # 最高价
    l: float        # 最低价
    c: float        # 收盘价
    v: float        # 成交量

    @classmethod
    def from_binance(cls, k: Dict) -> "OHLCV":
        return cls(
            t=int(k["t"]),
            o=float(k["o"]),
            h=float(k["h"]),
            l=float(k["l"]),
            c=float(k["c"]),
            v=float(k["v"]),
        )

    @property
    def ts(self) -> datetime:
        return datetime.fromtimestamp(self.t / 1000, tz=BEIJING_TZ)


@dataclass
class KlineBuffer:
    """可变 K 线缓冲区，自动维护多个周期"""
    symbol: str
    intervals: Dict[str, deque]  # "1m" -> deque of OHLCV

    def push(self, interval: str, k: OHLCV):
        if interval not in self.intervals:
            self.intervals[interval] = deque(maxlen=500)
        buf = self.intervals[interval]
        # 合并同一时间的 K 线
        if buf and buf[-1].t == k.t:
            buf[-1] = k
        else:
            buf.append(k)

    def get(self, interval: str, n: int = 0) -> List[OHLCV]:
        """返回最近 n 根 K 线，0 = 全部"""
        buf = self.intervals.get(interval, deque())
        if n == 0:
            return list(buf)
        return list(buf)[-n:]

    def last(self, interval: str) -> Optional[OHLCV]:
        buf = self.intervals.get(interval)
        return buf[-1] if buf else None


@dataclass
class PMMarket:
    """Polymarket BTC 市场"""
    market_id: str
    question: str
    slug: str
    end_date: str
    up_token_id: str
    down_token_id: str
    up_price: float       # Gamma 概率
    clob_up_bid: float = 0.0
    clob_up_ask: float = 0.0
    clob_down_bid: float = 0.0
    clob_down_ask: float = 0.0
    volume_24h: float = 0.0
    liquidity: float = 0.0

    @property
    def up_mid(self) -> float:
        if self.clob_up_ask > 0:
            if self.clob_up_bid > 0:
                return (self.clob_up_bid + self.clob_up_ask) / 2
            return self.clob_up_ask
        return self.up_price

    @property
    def down_mid(self) -> float:
        if self.clob_down_ask > 0:
            if self.clob_down_bid > 0:
                return (self.clob_down_bid + self.clob_down_ask) / 2
            return self.clob_down_ask
        return 1.0 - self.up_price

    @property
    def spread(self) -> float:
        return abs(self.up_mid - self.down_mid)


@dataclass
class Position:
    """虚拟持仓"""
    direction: str          # "long" or "short"
    entry_price: float
    size: float             # 仓位大小 USDT
    quantity: float         # 数量（币）
    open_time: int         # 开仓时间戳 ms
    stop_loss: float
    take_profit: float
    reason: str = ""        # 开仓原因


@dataclass
class Trade:
    """已平仓交易记录"""
    direction: str
    entry_price: float
    exit_price: float
    size: float
    quantity: float
    pnl: float
    pnl_pct: float
    open_time: int
    close_time: int
    hold_mins: float
    exit_reason: str        # "stop_loss" / "take_profit" / "signal" / "force"
    signal_score: float     # 开仓信号强度


@dataclass
class Signal:
    """策略信号"""
    action: str             # "long" / "short" / "neutral"
    score: float            # 信号强度 -1~1
    confidence: float       # 置信度 0~1
    components: Dict[str, float] = field(default_factory=dict)
    timestamp: int = 0


@dataclass
class Indicators:
    """技术指标快照"""
    # 价格
    price: float = 0.0

    # MACD (12, 26, 9)
    macd: float = 0.0
    macd_signal: float = 0.0
    macd_hist: float = 0.0

    # RSI (14)
    rsi: float = 50.0

    # 布林带 (20, 2)
    bb_upper: float = 0.0
    bb_mid: float = 0.0
    bb_lower: float = 0.0
    bb_width: float = 0.0
    bb_position: float = 0.5   # 0=下轨 0.5=中轨 1=上轨

    # 成交量
    volume_ratio: float = 1.0   # 相对平均成交量
    volume_spike: bool = False

    # 多周期共振
    trend_1m: str = "neutral"  # "up" / "down" / "neutral"
    trend_5m: str = "neutral"
    trend_15m: str = "neutral"

    # K 线形态
    candle_pattern: str = "none"


# ═══════════════════════════════════════════════════════════
# 技术指标引擎（纯 Python，无 TA-Lib）
# ═══════════════════════════════════════════════════════════

# 从 src.indicators 导入（保持原有方法签名不变）
from src.indicators import (
    calc_macd    as _src_calc_macd,
    calc_rsi     as _src_calc_rsi,
    calc_bollinger as _src_calc_bollinger,
    calc_ema     as _src_calc_ema,
    calc_volume_ratio as _src_calc_volume_ratio,
)


class IndicatorEngine:
    """计算所有技术指标"""

    @staticmethod
    def _ema(values: List[float], period: int) -> List[float]:
        if len(values) < period:
            return []
        k = 2 / (period + 1)
        ema = [sum(values[:period]) / period]
        for v in values[period:]:
            ema.append(v * k + ema[-1] * (1 - k))
        return ema

    @staticmethod
    def calc_ema(prices: List[float], period: int) -> float:
        return _src_calc_ema(prices, period)

    @staticmethod
    def calc_macd(prices: List[float],
                  fast: int = 12, slow: int = 26, signal: int = 9
                  ) -> Tuple[float, float, float]:
        """返回 (macd_line, signal_line, histogram)"""
        return _src_calc_macd(prices, fast=fast, slow=slow, signal=signal)

    @staticmethod
    def calc_rsi(prices: List[float], period: int = 14) -> float:
        return _src_calc_rsi(prices, period=period)

    @staticmethod
    def calc_bollinger(prices: List[float],
                       period: int = 20, std_mult: float = 2.0
                       ) -> Tuple[float, float, float, float, float]:
        """返回 (upper, mid, lower, width, position)"""
        return _src_calc_bollinger(prices, period=period, std_mult=std_mult)

    @staticmethod
    def calc_volume_ratio(volumes: List[float], period: int = 20) -> float:
        return _src_calc_volume_ratio(volumes, period=period)

    @staticmethod
    def detect_candle_pattern(klines: List[OHLCV]) -> str:
        """简单 K 线形态识别"""
        if len(klines) < 3:
            return "none"
        k = klines[-1]
        body = abs(k.c - k.o)
        upper_wick = k.h - max(k.o, k.c)
        lower_wick = min(k.o, k.c) - k.l
        total_range = k.h - k.l

        if total_range == 0:
            return "none"

        # 十字星
        if body / total_range < 0.1:
            return "doji"
        # 锤子线（下影线长）
        if lower_wick / total_range > 0.6 and body / total_range < 0.3:
            return "hammer"
        # 上吊线（上影线长）
        if upper_wick / total_range > 0.6 and body / total_range < 0.3:
            return "shooting_star"
        # 吞没（最后一根吞没前一根）
        if len(klines) >= 2:
            prev = klines[-2]
            if (k.o < k.c and prev.o > prev.c and
                    k.o <= prev.c and k.c >= prev.o):
                return "bullish_engulfing"
            if (k.o > k.c and prev.o < prev.c and
                    k.o >= prev.c and k.c <= prev.o):
                return "bearish_engulfing"
        return "none"

    def compute(self, buf: KlineBuffer) -> Indicators:
        """计算所有指标"""
        k1 = buf.get("1m", 100)
        k5 = buf.get("5m", 100)
        k15 = buf.get("15m", 100)

        prices_1 = [k.c for k in k1] if k1 else []
        prices_5 = [k.c for k in k5] if k5 else []
        volumes_1 = [k.v for k in k1] if k1 else []

        ind = Indicators()

        if prices_1:
            ind.price = prices_1[-1]

        # MACD (用 1m 数据)
        if len(prices_1) >= 50:
            macd, macd_sig, macd_hist = self.calc_macd(prices_1)
            ind.macd, ind.macd_signal, ind.macd_hist = macd, macd_sig, macd_hist

        # RSI
        if len(prices_1) >= 15:
            ind.rsi = self.calc_rsi(prices_1)

        # 布林带
        if len(prices_1) >= 20:
            bb_up, bb_mid, bb_low, bb_w, bb_pos = self.calc_bollinger(prices_1)
            ind.bb_upper, ind.bb_mid, ind.bb_lower = bb_up, bb_mid, bb_low
            ind.bb_width, ind.bb_position = bb_w, bb_pos

        # 成交量
        if len(volumes_1) >= 20:
            ind.volume_ratio = self.calc_volume_ratio(volumes_1)
            ind.volume_spike = ind.volume_ratio > 1.8

        # K 线形态
        if k1:
            ind.candle_pattern = self.detect_candle_pattern(k1)

        # 多周期趋势（均线方向）
        if len(prices_1) >= 20:
            ma5 = sum(prices_1[-5:]) / 5
            ma20 = sum(prices_1[-20:]) / 20
            ind.trend_1m = "up" if ma5 > ma20 else "down"

        if len(prices_5) >= 20:
            ma5_5 = sum(prices_5[-5:]) / 5
            ma20_5 = sum(prices_5[-20:]) / 20
            ind.trend_5m = "up" if ma5_5 > ma20_5 else "down"

        if len(k15) >= 20:
            prices_15 = [k.c for k in k15]
            ma5_15 = sum(prices_15[-5:]) / 5
            ma20_15 = sum(prices_15[-20:]) / 20
            ind.trend_15m = "up" if ma5_15 > ma20_15 else "down"

        return ind


# ═══════════════════════════════════════════════════════════
# Polymarket 数据获取
# ═══════════════════════════════════════════════════════════
def is_btc_up_down(market: Dict) -> bool:
    """判断是否为 BTC 相关可交易市场（价格概率明确）"""
    q = str(market.get("question") or market.get("title") or "").lower()
    if "bitcoin" not in q and "btc" not in q:
        return False
    # 需要有 outcomePrices
    prices_raw = market.get("outcomePrices")
    if prices_raw is None:
        return False
    # 尝试解析
    prices = parse_json_maybe(prices_raw)
    if not isinstance(prices, list) or len(prices) != 2:
        return False
    try:
        p0, p1 = float(prices[0]), float(prices[1])
        # 价格和必须 ≈ 1（概率格式）
        if abs(p0 + p1 - 1.0) > 0.05:
            return False
        # 价格不能完全确定（0 或 1）
        if (p0 <= 0.0001 or p0 >= 0.9999) and (p1 <= 0.0001 or p1 >= 0.9999):
            return False
        return True
    except (TypeError, ValueError):
        return False


def list_btc_markets(limit_n: int = 100) -> List[PMMarket]:
    """
    获取 Polymarket BTC 市场
    直接从列表 API 获取价格，无需单独调详情
    """
    markets: List[PMMarket] = []
    try:
        data = safe_get(
            f"{GAMMA_BASE}/markets",
            params={"active": "true", "closed": "false",
                    "limit": limit_n, "order": "volume24hr", "ascending": "false"},
        )
        if not isinstance(data, list):
            return markets

        btc_raw = [m for m in data if is_btc_up_down(m)]
        print(f"[PM] 找到 {len(btc_raw)} 个有效 BTC 市场")

        for m_raw in btc_raw:
            mid = str(m_raw.get("id") or "")
            if not mid:
                continue

            prices_raw = m_raw.get("outcomePrices")
            prices = parse_json_maybe(prices_raw)

            outcomes_raw = m_raw.get("outcomes")
            outcomes = parse_json_maybe(outcomes_raw)

            up_price = down_price = 0.5
            if isinstance(outcomes, list) and isinstance(prices, list) \
                    and len(outcomes) == len(prices):
                for outcome, price in zip(outcomes, prices):
                    name = str(outcome).strip().lower()
                    p = to_float(price)
                    if p is None:
                        continue
                    if name in ("up", "yes"):
                        up_price = p
                    elif name in ("down", "no"):
                        down_price = p

            # 解析 tokens
            tokens_raw = m_raw.get("tokens") or []
            tokens = parse_json_maybe(tokens_raw) if isinstance(tokens_raw, str) else tokens_raw
            up_tid = down_tid = ""
            if isinstance(tokens, list):
                for item in tokens:
                    if not isinstance(item, dict):
                        continue
                    name = str(item.get("outcome") or item.get("name") or "").strip().lower()
                    tid = str(item.get("token_id") or item.get("tokenId") or "")
                    if not tid:
                        continue
                    if name in ("up", "yes"):
                        up_tid = tid
                    elif name in ("down", "no"):
                        down_tid = tid

            markets.append(PMMarket(
                market_id=mid,
                question=str(m_raw.get("question") or ""),
                slug=str(m_raw.get("slug") or ""),
                end_date=str(m_raw.get("endDate") or ""),
                up_token_id=up_tid,
                down_token_id=down_tid,
                up_price=up_price,
                volume_24h=to_float(m_raw.get("volume24hr")),
                liquidity=to_float(m_raw.get("liquidity")),
            ))

    except Exception as e:
        print(f"[PM] 获取市场失败: {e}")

    return markets


def is_sports_up_down(market: Dict) -> bool:
    """判断是否为体育类 Yes/No 可交易市场"""
    q = str(market.get("question") or market.get("title") or "").lower()
    # 体育关键词
    sports_kws = [
        "world cup", "fifa", "nba", "nfl", "nhl", "mlb",
        "football", "soccer", "basketball", "tennis",
        "win the", "championship", "finals", "playoffs",
        "spurs", "lakers", "celtics", "warriors", "heat",
        "oiliers", "ducks", "real madrid", "barcelona",
        "manchester", "liverpool", "arsenal",
    ]
    if not any(kw in q for kw in sports_kws):
        return False
    # 需要有 outcomePrices
    prices_raw = market.get("outcomePrices")
    if prices_raw is None:
        return False
    prices = parse_json_maybe(prices_raw)
    if not isinstance(prices, list) or len(prices) != 2:
        return False
    try:
        p0, p1 = float(prices[0]), float(prices[1])
        if abs(p0 + p1 - 1.0) > 0.05:
            return False
        # 过滤完全确定的市场
        if p0 <= 0.01 or p0 >= 0.99:
            return False
        return True
    except (TypeError, ValueError):
        return False


def list_sports_markets(limit_n: int = 100) -> List[PMMarket]:
    """
    获取 Polymarket 体育类市场（足球、NBA 等）
    策略：选赛前 1-48 小时内的高概率均衡市场
    """
    markets: List[PMMarket] = []
    try:
        data = safe_get(
            f"{GAMMA_BASE}/markets",
            params={"active": "true", "closed": "false",
                    "limit": limit_n, "order": "volume24hr", "ascending": "false"},
        )
        if not isinstance(data, list):
            return markets

        sports_raw = [m for m in data if is_sports_up_down(m)]
        print(f"[PM] 找到 {len(sports_raw)} 个有效体育市场")

        for m_raw in sports_raw:
            mid = str(m_raw.get("id") or "")
            if not mid:
                continue

            prices_raw = m_raw.get("outcomePrices")
            prices = parse_json_maybe(prices_raw)

            outcomes_raw = m_raw.get("outcomes")
            outcomes = parse_json_maybe(outcomes_raw)

            up_price = down_price = 0.5
            if isinstance(outcomes, list) and isinstance(prices, list) \
                    and len(outcomes) == len(prices):
                for outcome, price in zip(outcomes, prices):
                    name = str(outcome).strip().lower()
                    p = to_float(price)
                    if p is None:
                        continue
                    if name in ("up", "yes"):
                        up_price = p
                    elif name in ("down", "no"):
                        down_price = p

            tokens_raw = m_raw.get("tokens") or []
            tokens = parse_json_maybe(tokens_raw) if isinstance(tokens_raw, str) else tokens_raw
            up_tid = down_tid = ""
            if isinstance(tokens, list):
                for item in tokens:
                    if not isinstance(item, dict):
                        continue
                    name = str(item.get("outcome") or item.get("name") or "").strip().lower()
                    tid = str(item.get("token_id") or item.get("tokenId") or "")
                    if not tid:
                        continue
                    if name in ("up", "yes"):
                        up_tid = tid
                    elif name in ("down", "no"):
                        down_tid = tid

            markets.append(PMMarket(
                market_id=mid,
                question=str(m_raw.get("question") or ""),
                slug=str(m_raw.get("slug") or ""),
                end_date=str(m_raw.get("endDate") or ""),
                up_token_id=up_tid,
                down_token_id=down_tid,
                up_price=up_price,
                volume_24h=to_float(m_raw.get("volume24hr")),
                liquidity=to_float(m_raw.get("liquidity")),
            ))
    except Exception as e:
        print(f"[PM] 获取体育市场失败: {e}")

    return markets


def get_clob_prices(token_ids: List[str]) -> Dict[str, Dict[str, float]]:
    """批量获取 CLOB 订单簿价格"""
    result: Dict[str, Dict[str, float]] = {}
    if not token_ids:
        return result
    uniq = list(dict.fromkeys(token_ids))
    try:
        data = safe_get(f"{CLOB_BASE}/books", method="POST",
                        json_body=[{"token_id": tid} for tid in uniq])
        if isinstance(data, list):
            for book in data:
                tid = str(book.get("asset_id") or book.get("token_id") or "")
                if not tid:
                    continue
                bids = book.get("bids") or []
                asks = book.get("asks") or []
                result[tid] = {
                    "bid": to_float(bids[0].get("price")) if bids else 0.0,
                    "ask": to_float(asks[0].get("price")) if asks else 0.0,
                }
    except Exception as e:
        print(f"[CLOB] 获取价格失败: {e}")
    return result


def fetch_polymarket_data() -> Tuple[List[PMMarket], Dict[str, Dict[str, float]]]:
    """获取 Polymarket BTC 市场 + 实时价格"""
    markets = list_btc_markets()
    if not markets:
        return [], {}
    token_ids = []
    for m in markets:
        token_ids.extend([m.up_token_id, m.down_token_id])
    prices = get_clob_prices(token_ids)
    return markets, prices


# ═══════════════════════════════════════════════════════════
# Binance K 线数据（已废弃，保留函数签名兼容）
# Binance 在此服务器环境被封锁 (451)
# ═══════════════════════════════════════════════════════════
def fetch_binance_klines(symbol: str = "BTCUSDT",
                          interval: str = "1m",
                          limit: int = 500) -> List[OHLCV]:
    return []  # 不可用，用 OKX 代替


# ═══════════════════════════════════════════════════════════
# OKX K 线数据（主要价格源）
# ═══════════════════════════════════════════════════════════
OKX_BASE = "https://www.okx.com/api/v5/market"

# OKX bar 参数映射
OKX_BAR_MAP = {
    "1m": "1m", "5m": "5m", "15m": "15m",
    "1h": "1H", "4h": "4H", "1d": "1D",
}


def fetch_okx_klines(limit: int = 100,
                     bar: str = "1m") -> List[OHLCV]:
    """获取 OKX BTC-USDT K 线"""
    try:
        url = f"{OKX_BASE}/candles"
        params = {"instId": "BTC-USDT", "bar": bar, "limit": limit}
        resp = SESSION.get(url, params=params, timeout=15)
        resp.raise_for_status()
        data = resp.json()
        if data.get("code") != "0":
            return []
        rows = data.get("data") or []
        result = []
        for row in reversed(rows):  # 从旧到新
            # OKX K线格式: [ts, open, high, low, close, vol, ...]
            try:
                k = OHLCV(
                    t=int(row[0]),
                    o=float(row[1]),
                    h=float(row[2]),
                    l=float(row[3]),
                    c=float(row[4]),
                    v=float(row[5]),
                )
                result.append(k)
            except Exception:
                continue
        return result
    except Exception as e:
        print(f"[OKX] 获取K线失败: {e}")
        return []


def fetch_okx_price() -> Optional[float]:
    """获取 OKX BTC 当前价格"""
    try:
        url = f"{OKX_BASE}/ticker"
        params = {"instId": "BTC-USDT"}
        resp = SESSION.get(url, params=params, timeout=10)
        resp.raise_for_status()
        data = resp.json()
        if data.get("code") != "0":
            return None
        rows = data.get("data") or []
        if rows:
            return float(rows[0].get("last", 0))
    except Exception:
        pass
    return None


# ═══════════════════════════════════════════════════════════
# 策略信号引擎
# ═══════════════════════════════════════════════════════════
class StrategyEngine:
    """
    Polymarket 概率 × Binance 技术指标 融合策略

    权重分配（可配置）:
    - Polymarket 概率方向: 40%
    - MACD 金叉/死叉: 20%
    - RSI 区间: 15%
    - 布林带位置: 10%
    - 多周期共振: 10%
    - 成交量异常: 5%
    """

    def __init__(
        self,
        pm_weight: float = 0.40,
        macd_weight: float = 0.20,
        rsi_weight: float = 0.15,
        bb_weight: float = 0.10,
        multi_tf_weight: float = 0.10,
        vol_weight: float = 0.05,

        # Polymarket 信号阈值
        pm_confirm_threshold: float = 0.55,   # 概率超过 55% 才认
        pm_agree_threshold: float = 0.50,    # 两边概率agree

        # RSI 阈值
        rsi_oversold: float = 35.0,
        rsi_overbought: float = 65.0,

        # 信号阈值
        signal_long_threshold: float = 0.60,  # 综合分数 > 0.6 → 做多
        signal_short_threshold: float = -0.60, # < -0.6 → 做空
    ):
        self.pm_weight = pm_weight
        self.macd_weight = macd_weight
        self.rsi_weight = rsi_weight
        self.bb_weight = bb_weight
        self.multi_tf_weight = multi_tf_weight
        self.vol_weight = vol_weight

        self.pm_confirm_threshold = pm_confirm_threshold
        self.pm_agree_threshold = pm_agree_threshold
        self.rsi_oversold = rsi_oversold
        self.rsi_overbought = rsi_overbought
        self.signal_long_threshold = signal_long_threshold
        self.signal_short_threshold = signal_short_threshold

    def generate(
        self,
        ind: Indicators,
        pm_markets: List[PMMarket],
        current_price: float,
    ) -> Signal:
        """生成交易信号"""
        scores: Dict[str, float] = {}
        total_weight = 0.0

        # ── Polymarket 概率信号 ──────────────────────────
        pm_score = 0.0
        if pm_markets:
            # 多数市场看涨概率的平均
            up_probs = [m.up_mid for m in pm_markets]
            avg_up_prob = sum(up_probs) / len(up_probs)
            # 转换到 -1~1
            pm_score = (avg_up_prob - 0.5) * 2  # 0.6 → 0.2, 0.8 → 0.6
            # 如果两边概率差太小（不确定），降低权重
            spreads = [m.spread for m in pm_markets]
            avg_spread = sum(spreads) / len(spreads)
            pm_confidence = min(avg_spread * 2, 1.0)  # 价差大 → 置信度高
            scores["polymarket"] = pm_score * pm_confidence
            total_weight += self.pm_weight

        # ── MACD 信号 ────────────────────────────────────
        macd_score = 0.0
        if ind.macd_hist > 0:
            macd_score = min(ind.macd_hist / 0.001, 1.0)  # 正向金叉
        else:
            macd_score = max(ind.macd_hist / 0.001, -1.0)
        scores["macd"] = macd_score
        total_weight += self.macd_weight

        # ── RSI 信号 ─────────────────────────────────────
        rsi_score = 0.0
        if ind.rsi < self.rsi_oversold:
            rsi_score = (self.rsi_oversold - ind.rsi) / self.rsi_oversold  # 超卖 → 正
        elif ind.rsi > self.rsi_overbought:
            rsi_score = (self.rsi_overbought - ind.rsi) / (100 - self.rsi_overbought)  # 超买 → 负
        scores["rsi"] = rsi_score
        total_weight += self.rsi_weight

        # ── 布林带信号 ───────────────────────────────────
        bb_score = 0.0
        if ind.bb_position < 0.2:  # 接近下轨
            bb_score = (0.2 - ind.bb_position) / 0.2  # 强正
        elif ind.bb_position > 0.8:  # 接近上轨
            bb_score = (0.8 - ind.bb_position) / 0.2  # 负
        scores["bollinger"] = bb_score
        total_weight += self.bb_weight

        # ── 多周期共振 ───────────────────────────────────
        tf_score = 0.0
        trends = [ind.trend_1m, ind.trend_5m, ind.trend_15m]
        up_count = trends.count("up")
        down_count = trends.count("down")
        if up_count >= 2:
            tf_score = up_count / 3.0
        elif down_count >= 2:
            tf_score = -down_count / 3.0
        scores["multiframes"] = tf_score
        total_weight += self.multi_tf_weight

        # ── 成交量信号 ───────────────────────────────────
        vol_score = 0.0
        if ind.volume_spike:
            vol_score = 0.5  # 放量 → 加权正向
        scores["volume"] = vol_score
        total_weight += self.vol_weight

        # ── 综合评分 ─────────────────────────────────────
        if total_weight > 0:
            final_score = sum(scores.values())  # 各指标已按权重分配
        else:
            final_score = 0.0

        # 归一化到 -1~1
        final_score = max(-1.0, min(1.0, final_score))

        # ── 动作决策 ─────────────────────────────────────
        if final_score >= self.signal_long_threshold:
            action = "long"
        elif final_score <= self.signal_short_threshold:
            action = "short"
        else:
            action = "neutral"

        confidence = abs(final_score)

        return Signal(
            action=action,
            score=final_score,
            confidence=confidence,
            components=scores,
            timestamp=ts_ms(),
        )


# ═══════════════════════════════════════════════════════════
# 虚拟交易引擎
# ═══════════════════════════════════════════════════════════
class TradeEngine:
    def __init__(
        self,
        initial_balance: float = 10000.0,
        position_size: float = DEFAULT_POSITION_SIZE,
        stop_loss: float = DEFAULT_STOP_LOSS,
        take_profit: float = DEFAULT_TAKE_PROFIT,
        max_hold_mins: int = DEFAULT_MAX_HOLD_MINS,
        state_dir: str = "./state",
    ):
        self.initial_balance = initial_balance
        self.position_size = position_size
        self.stop_loss = stop_loss
        self.take_profit = take_profit
        self.max_hold_mins = max_hold_mins

        self.balance = initial_balance
        self.position: Optional[Position] = None
        self.trades: List[Trade] = []
        self.equity_curve: List[Tuple[str, float]] = []  # (date, equity)

        self.state_dir = state_dir
        os.makedirs(state_dir, exist_ok=True)

    def _save_state(self):
        path = os.path.join(self.state_dir, "portfolio.json")
        with open(path, "w", encoding="utf-8") as f:
            data = {
                "balance": self.balance,
                "position": asdict(self.position) if self.position else None,
                "trades": [asdict(t) for t in self.trades],
                "equity_curve": self.equity_curve,
            }
            json.dump(data, f, ensure_ascii=False, indent=2)

    def load_state(self):
        path = os.path.join(self.state_dir, "portfolio.json")
        if not os.path.exists(path):
            return
        try:
            with open(path, "r", encoding="utf-8") as f:
                data = json.load(f)
            self.balance = data.get("balance", self.initial_balance)
            self.trades = [Trade(**t) for t in data.get("trades", [])]
            self.equity_curve = [(e[0], e[1]) for e in data.get("equity_curve", [])]
            pos = data.get("position")
            if pos:
                self.position = Position(**pos)
        except Exception as e:
            print(f"[Trade] 加载状态失败: {e}")

    @property
    def equity(self) -> float:
        if not self.position:
            return self.balance
        p = self.position
        if p.direction == "long":
            pnl = (p.entry_price - p.quantity) * 0  # 简化
            # 实际计算：pnl = (当前价 - 开仓价) * 数量
            # 这里用 entry_price 代表开仓币价，quantity 是币数量
            return self.balance + (self._current_price - p.entry_price) * p.quantity
        else:  # short
            return self.balance + (p.entry_price - self._current_price) * p.quantity

    def update_price(self, price: float):
        self._current_price = price

    def _current_equity(self, current_price: float) -> float:
        if not self.position:
            return self.balance
        p = self.position
        if p.direction == "long":
            return self.balance + (current_price - p.entry_price) * p.quantity
        else:
            return self.balance + (p.entry_price - current_price) * p.quantity

    def check_signals(self, sig: Signal, current_price: float, now_ms: int) -> str:
        """检查止损/止盈/信号， 返回操作: 'hold' / 'close_long' / 'close_short' / 'open_long' / 'open_short'"""
        if not self.position:
            # 无持仓，按信号开仓
            if sig.action == "long" and sig.confidence >= 0.5:
                return "open_long"
            elif sig.action == "short" and sig.confidence >= 0.5:
                return "open_short"
            return "hold"

        p = self.position
        hold_mins = (now_ms - p.open_time) / 60000

        if p.direction == "long":
            pnl_pct = (current_price - p.entry_price) / p.entry_price
            # 止损
            if pnl_pct <= -self.stop_loss:
                return "close_long"
            # 止盈
            if pnl_pct >= self.take_profit:
                return "close_long"
            # 强制平仓
            if hold_mins >= self.max_hold_mins:
                return "close_long"
            # 反向信号
            if sig.action == "short" and sig.confidence >= 0.6:
                return "close_long"
        else:  # short
            pnl_pct = (p.entry_price - current_price) / p.entry_price
            if pnl_pct <= -self.stop_loss:
                return "close_short"
            if pnl_pct >= self.take_profit:
                return "close_short"
            if hold_mins >= self.max_hold_mins:
                return "close_short"
            if sig.action == "long" and sig.confidence >= 0.6:
                return "close_short"

        return "hold"

    def execute(self, action: str, price: float, sig: Signal, now_ms: int) -> bool:
        """执行交易"""
        if action == "hold":
            return False

        if action == "open_long":
            size = min(self.position_size, self.balance * 0.95)
            if size < 10:
                return False
            quantity = size / price
            self.position = Position(
                direction="long",
                entry_price=price,
                size=size,
                quantity=quantity,
                open_time=now_ms,
                stop_loss=self.stop_loss,
                take_profit=self.take_profit,
                reason=f"long:{sig.score:.2f}",
            )
            self.balance -= size
            print(f"[Trade] 🔵 开多 | 价格 ${price:.2f} | 数量 {quantity:.4f} BTC | 原因: {sig.components}")
            return True

        if action == "open_short":
            size = min(self.position_size, self.balance * 0.95)
            if size < 10:
                return False
            quantity = size / price
            self.position = Position(
                direction="short",
                entry_price=price,
                size=size,
                quantity=quantity,
                open_time=now_ms,
                stop_loss=self.stop_loss,
                take_profit=self.take_profit,
                reason=f"short:{sig.score:.2f}",
            )
            self.balance -= size
            print(f"[Trade] 🔴 开空 | 价格 ${price:.2f} | 数量 {quantity:.4f} BTC | 原因: {sig.components}")
            return True

        if action == "close_long" and self.position:
            p = self.position
            pnl = (price - p.entry_price) * p.quantity
            pnl_pct = pnl / p.size
            close_reason = self._get_close_reason(pnl_pct, p)
            self.trades.append(Trade(
                direction="long",
                entry_price=p.entry_price,
                exit_price=price,
                size=p.size,
                quantity=p.quantity,
                pnl=pnl,
                pnl_pct=pnl_pct,
                open_time=p.open_time,
                close_time=now_ms,
                hold_mins=(now_ms - p.open_time) / 60000,
                exit_reason=close_reason,
                signal_score=sig.score,
            ))
            self.balance += p.size + pnl
            print(f"[Trade] ✅ 平多 | 价格 ${price:.2f} | PnL {pnl_pct*100:+.2f}% (${pnl:+.2f}) | {close_reason}")
            self.position = None
            return True

        if action == "close_short" and self.position:
            p = self.position
            pnl = (p.entry_price - price) * p.quantity
            pnl_pct = pnl / p.size
            close_reason = self._get_close_reason(pnl_pct, p)
            self.trades.append(Trade(
                direction="short",
                entry_price=p.entry_price,
                exit_price=price,
                size=p.size,
                quantity=p.quantity,
                pnl=pnl,
                pnl_pct=pnl_pct,
                open_time=p.open_time,
                close_time=now_ms,
                hold_mins=(now_ms - p.open_time) / 60000,
                exit_reason=close_reason,
                signal_score=sig.score,
            ))
            self.balance += p.size + pnl
            print(f"[Trade] ✅ 平空 | 价格 ${price:.2f} | PnL {pnl_pct*100:+.2f}% (${pnl:+.2f}) | {close_reason}")
            self.position = None
            return True

        return False

    def _get_close_reason(self, pnl_pct: float, p: Position) -> str:
        if pnl_pct >= p.take_profit - 0.001:
            return "take_profit"
        if pnl_pct <= -p.stop_loss + 0.001:
            return "stop_loss"
        return "force"

    # ── 统计 ────────────────────────────────────────────
    def stats(self) -> Dict[str, Any]:
        if not self.trades:
            return {
                "total_trades": 0,
                "win_rate": 0.0,
                "total_pnl": 0.0,
                "total_pnl_pct": 0.0,
                "avg_pnl": 0.0,
                "sharpe": 0.0,
                "max_drawdown": 0.0,
                "best_trade": None,
                "worst_trade": None,
            }

        pnls = [t.pnl for t in self.trades]
        pct_pnls = [t.pnl_pct for t in self.trades]
        wins = [p for p in pnls if p > 0]
        losses = [p for p in pnls if p <= 0]

        # 夏普比率（月频简化版）
        if len(pnls) >= 2:
            mean_pnl = sum(pnls) / len(pnls)
            std_pnl = math.sqrt(sum((p - mean_pnl) ** 2 for p in pnls) / len(pnls))
            sharpe = (mean_pnl / std_pnl) if std_pnl > 0 else 0.0
        else:
            sharpe = 0.0

        # 最大回撤
        peak = self.initial_balance
        max_dd = 0.0
        running = self.initial_balance
        for t in self.trades:
            running += t.pnl
            if running > peak:
                peak = running
            dd = (peak - running) / peak if peak > 0 else 0
            if dd > max_dd:
                max_dd = dd

        return {
            "total_trades": len(self.trades),
            "wins": len(wins),
            "losses": len(losses),
            "win_rate": len(wins) / len(self.trades) if self.trades else 0,
            "total_pnl": sum(pnls),
            "total_pnl_pct": sum(pct_pnls),
            "avg_pnl": sum(pnls) / len(pnls),
            "sharpe": sharpe,
            "max_drawdown": max_dd,
            "best_trade": max(pnls) if pnls else None,
            "worst_trade": min(pnls) if pnls else None,
        }


# ═══════════════════════════════════════════════════════════
# 飞书推送
# ═══════════════════════════════════════════════════════════
class FeishuReporter:
    def __init__(self, webhook: str):
        self.webhook = webhook

    def send_card(self, title: str, fields: List[Tuple[str, str]],
                  note: str = "", color: str = "blue") -> bool:
        card = {
            "config": {"wide_screen_mode": True},
            "header": {"title": {"tag": "plain_text", "content": title}, "template": color},
            "elements": [{"tag": "hr"}],
        }
        i = 0
        while i < len(fields):
            k1, v1 = fields[i]
            is_short = len(k1) <= 12 and len(v1) <= 40 and "\n" not in v1
            if i + 1 < len(fields) and is_short:
                k2, v2 = fields[i + 1]
                is_short2 = len(k2) <= 12 and len(v2) <= 40 and "\n" not in v2
                if is_short2:
                    card["elements"].append({
                        "tag": "div",
                        "fields": [
                            {"is_short": True, "text": {"tag": "lark_md", "content": f"**{k1}**\n{v1}"}},
                            {"is_short": True, "text": {"tag": "lark_md", "content": f"**{k2}**\n{v2}"}},
                        ],
                    })
                    i += 2
                    continue
            card["elements"].append({
                "tag": "div",
                "fields": [{"is_short": False, "text": {"tag": "lark_md", "content": f"**{k1}**\n{v1}"}}],
            })
            i += 1
        if note:
            card["elements"].append({"tag": "div", "text": {"tag": "lark_md", "content": f"> {note}"}})
        card["elements"].append({
            "tag": "note",
            "elements": [{"tag": "plain_text", "content": f"⏰ {now_str()}"}],
        })
        return safe_send_webhook(self.webhook, {"msg_type": "interactive", "card": card})

    def report_signal(self, sig: Signal, ind: Indicators,
                       pm_markets: List[PMMarket], price: float):
        pm_avg = sum(m.up_mid for m in pm_markets) / len(pm_markets) if pm_markets else 0.5
        self.send_card(
            f"📊 BTC 信号 #{now_str()}",
            [
                ("📌 动作", sig.action.upper()),
                ("🎯 评分", f"{sig.score:.3f} (置信 {sig.confidence:.1%})"),
                ("💰 价格", f"${price:.2f}"),
                ("📈 Polymarket", f"上涨概率 {pm_avg:.1%}"),
                ("MACD", f"线={ind.macd:.6f} 信号={ind.macd_signal:.6f} 柱={ind.macd_hist:.6f}"),
                ("RSI", f"{ind.rsi:.1f} ({'超买' if ind.rsi>65 else '超卖' if ind.rsi<35 else '正常'})"),
                ("布林带", f"上={ind.bb_upper:.2f} 中={ind.bb_mid:.2f} 下={ind.bb_lower:.2f} 位置={ind.bb_position:.2f}"),
                ("趋势", f"1m={ind.trend_1m} 5m={ind.trend_5m} 15m={ind.trend_15m}"),
                ("成交量", f"放量比 {ind.volume_ratio:.2f}x {'⚠️' if ind.volume_spike else ''}"),
            ],
            color="blue",
        )

    def report_trade(self, action: str, trade: Optional[Trade], stats: Dict, equity: float):
        fields = [
            ("💼 账户权益", f"${equity:.2f}"),
            ("📋 总交易", f"{stats['total_trades']} 笔 | 胜率 {stats['win_rate']:.1%}"),
            ("💰 总盈亏", f"${stats['total_pnl']:+.2f} ({stats['total_pnl_pct']*100:+.1f}%)"),
        ]
        if stats.get("best_trade") is not None:
            fields.append(("🏆 最佳", f"${stats['best_trade']:+.2f}"))
        if stats.get("worst_trade") is not None:
            fields.append(("💥 最差", f"${stats['worst_trade']:+.2f}"))
        fields.append(("📐 夏普比率", f"{stats['sharpe']:.3f}"))
        fields.append(("📉 最大回撤", f"{stats['max_drawdown']:.1%}"))
        if trade:
            fields.append((f"{'🟢 平多' if trade.direction=='long' else '🔴 平空'}", f"${trade.pnl:+.2f} ({trade.pnl_pct*100:+.2f}%)"))
            fields.append(("平仓原因", trade.exit_reason))

        color = "green" if (stats.get("total_pnl", 0) > 0) else "red"
        self.send_card(
            f"{'✅' if stats.get('total_pnl', 0) > 0 else '❌'} BTC 交易报告 #{now_str()}",
            fields,
            color=color,
        )


# ═══════════════════════════════════════════════════════════
# 主交易系统
# ═══════════════════════════════════════════════════════════
class BTCTradingSystem:
    def __init__(self, config: Dict[str, Any]):
        self.cfg = config

        # 数据
        self.kline_buf = KlineBuffer(symbol="BTCUSDT", intervals={})
        self.pm_markets: List[PMMarket] = []
        self.current_price: float = 0.0
        self.last_signal: Optional[Signal] = None
        self.indicators: Optional[Indicators] = None

        # 引擎
        self.ind_engine = IndicatorEngine()
        self.strat_engine = StrategyEngine(**config["strategy"])
        self.trade_engine = TradeEngine(
            initial_balance=config["trading"].get("initial_balance", 10000),
            position_size=config["trading"].get("position_size", DEFAULT_POSITION_SIZE),
            stop_loss=config["trading"].get("stop_loss", DEFAULT_STOP_LOSS),
            take_profit=config["trading"].get("take_profit", DEFAULT_TAKE_PROFIT),
            max_hold_mins=config["trading"].get("max_hold_mins", DEFAULT_MAX_HOLD_MINS),
            state_dir=config.get("state_dir", "./state"),
        )
        self.trade_engine.load_state()

        # 报告
        self.feishu: Optional[FeishuReporter] = None
        if config.get("feishu_webhook"):
            self.feishu = FeishuReporter(config["feishu_webhook"])

        # 状态
        self.last_report_ts = 0.0
        self.last_pm_refresh = 0.0
        self.loop_count = 0

    def _fetch_price(self):
        """用 OKX 获取 K 线数据，更新缓冲区"""
        for interval, okx_bar in [("1m", "1m"), ("5m", "5m"), ("15m", "15m")]:
            klines = fetch_okx_klines(limit=200, bar=okx_bar)
            for k in klines:
                self.kline_buf.push(interval, k)

    def _fetch_polymarket(self):
        """获取 Polymarket 数据"""
        markets, prices = fetch_polymarket_data()
        if not markets:
            return
        self.pm_markets = markets
        for m in markets:
            up_p = prices.get(m.up_token_id, {})
            down_p = prices.get(m.down_token_id, {})
            m.clob_up_bid = up_p.get("bid", 0.0)
            m.clob_up_ask = up_p.get("ask", 0.0)
            m.clob_down_bid = down_p.get("bid", 0.0)
            m.clob_down_ask = down_p.get("ask", 0.0)

    def _build_config(self) -> Dict[str, Any]:
        return {
            "strategy": {
                "pm_weight": self.cfg.get("pm_weight", 0.40),
                "macd_weight": self.cfg.get("macd_weight", 0.20),
                "rsi_weight": self.cfg.get("rsi_weight", 0.15),
                "bb_weight": self.cfg.get("bb_weight", 0.10),
                "multi_tf_weight": self.cfg.get("multi_tf_weight", 0.10),
                "vol_weight": self.cfg.get("vol_weight", 0.05),
            },
            "trading": self.cfg.get("trading", {}),
            "feishu_webhook": self.cfg.get("feishu_webhook"),
            "state_dir": self.cfg.get("state_dir", "./state"),
        }

    def tick(self) -> bool:
        """一次决策循环"""
        self.loop_count += 1
        now = time.time()
        now_ms = int(now * 1000)
        print(f"\n[{now_str()}] ===== 第 {self.loop_count} 轮 =====")

        # 1. 刷新数据
        self._fetch_price()
        # Polymarket 每5分钟刷新一次（数据变化慢）
        if now - self.last_pm_refresh >= 300:
            self._fetch_polymarket()
            self.last_pm_refresh = now

        k1 = self.kline_buf.get("1m", 1)
        if not k1:
            print("[Tick] 等待 K 线数据...")
            return False
        self.current_price = k1[-1].c

        if self.current_price <= 0:
            return False

        # 2. 计算指标
        self.indicators = self.ind_engine.compute(self.kline_buf)
        ind = self.indicators

        # 3. 生成信号
        self.last_signal = self.strat_engine.generate(
            ind, self.pm_markets, self.current_price)
        sig = self.last_signal

        # 4. 更新交易引擎价格
        self.trade_engine.update_price(self.current_price)

        # 5. 检查交易信号
        action = self.trade_engine.check_signals(
            sig, self.current_price, now_ms)

        # 6. 执行
        traded = self.trade_engine.execute(action, self.current_price, sig, now_ms)
        self.trade_engine._save_state()

        # 7. 输出状态
        print(f"[Tick] 价格 ${self.current_price:.2f} | "
              f"信号 {sig.action} ({sig.score:.3f}, conf={sig.confidence:.1%}) | "
              f"持仓: {'有' if self.trade_engine.position else '无'} | "
              f"权益 ${self.trade_engine.balance:.2f}")
        if ind:
            print(f"     MACD hist={ind.macd_hist:.6f} RSI={ind.rsi:.1f} "
                  f"BB pos={ind.bb_position:.2f} Vol ratio={ind.volume_ratio:.2f}x")

        # 8. 定期报告
        if now - self.last_report_ts >= REPORT_INTERVAL:
            stats = self.trade_engine.stats()
            last_trade = self.trade_engine.trades[-1] if self.trade_engine.trades else None
            equity = self.trade_engine.balance + (
                sum(t.pnl for t in self.trade_engine.trades)
                + (self.trade_engine.position.size if self.trade_engine.position else 0)
            )
            if self.feishu:
                self.feishu.report_trade(action, last_trade, stats, equity)
            self.last_report_ts = now

        return True

    def run(self):
        print(f"[{now_str()}] BTC 日内高频交易系统启动")
        print(f"  初始资金: ${self.trade_engine.initial_balance:.2f}")
        print(f"  止损: {self.trade_engine.stop_loss*100:.1f}% | "
              f"止盈: {self.trade_engine.take_profit*100:.1f}% | "
              f"最大持仓: {self.trade_engine.max_hold_mins}min")

        # 初始数据拉取
        self._fetch_price()
        self._fetch_polymarket()
        self.last_pm_refresh = time.time()

        while not STOP_GLOBAL:
            try:
                self.tick()
                time.sleep(POLL_INTERVAL)
            except Exception as e:
                print(f"[Main] 异常: {e}")
                import traceback
                traceback.print_exc()
                time.sleep(10)

        print(f"[{now_str()}] 系统已停止")


# ═══════════════════════════════════════════════════════════
# 回测引擎（Optuna）
# ═══════════════════════════════════════════════════════════
def run_backtest(params: Dict) -> float:
    """
    用给定参数跑一次简单回测
    返回夏普比率（越大越好）
    """
    try:
        import math

        # 加载历史数据
        klines_1m = fetch_okx_klines(limit=500, bar="1m")
        klines_5m = fetch_okx_klines(limit=500, bar="5m")

        if len(klines_1m) < 100:
            return -999.0

        buf = KlineBuffer(symbol="BTCUSDT", intervals={})
        for k in klines_1m:
            buf.push("1m", k)
        for k in klines_5m:
            buf.push("5m", k)

        ind_eng = IndicatorEngine()
        strat = StrategyEngine(
            pm_weight=params.get("pm_weight", 0.4),
            macd_weight=params.get("macd_weight", 0.2),
            rsi_weight=params.get("rsi_weight", 0.15),
            bb_weight=params.get("bb_weight", 0.1),
            multi_tf_weight=params.get("multi_tf_weight", 0.1),
            vol_weight=params.get("vol_weight", 0.05),
            signal_long_threshold=params.get("signal_long_threshold", 0.6),
            signal_short_threshold=params.get("signal_short_threshold", -0.6),
        )

        trade_eng = TradeEngine(
            initial_balance=10000,
            position_size=params.get("position_size", 100),
            stop_loss=params.get("stop_loss", 0.02),
            take_profit=params.get("take_profit", 0.03),
            max_hold_mins=int(params.get("max_hold_mins", 30)),
        )

        k1 = buf.get("1m")
        price_data = [k.c for k in k1]

        # 简单模拟：没有 Polymarket 时用均线替代
        for i in range(50, len(k1)):
            window = price_data[max(0, i-100):i]
            if len(window) < 50:
                continue

            ind = ind_eng.compute(buf)

            # 简化信号：用技术指标模拟 Polymarket
            sig = strat.generate(ind, [], k1[i].c)

            action = trade_eng.check_signals(sig, k1[i].c, k1[i].t)
            trade_eng.execute(action, k1[i].c, sig, k1[i].t)

        stats = trade_eng.stats()
        sharpe = stats.get("sharpe", 0.0)

        # 惩罚极差结果
        if stats["total_trades"] == 0:
            sharpe = -10.0
        if sharpe < -10:
            sharpe = -10.0

        return sharpe

    except Exception as e:
        print(f"[Backtest] 失败: {e}")
        return -999.0


def optimize_strategy(n_trials: int = 100):
    """用 Optuna 优化策略参数"""
    try:
        import optuna
    except ImportError:
        print("[Backtester] 需要安装 optuna: pip install optuna")
        return

    def objective(trial):
        params = {
            "pm_weight": trial.suggest_float("pm_weight", 0.1, 0.6),
            "macd_weight": trial.suggest_float("macd_weight", 0.05, 0.4),
            "rsi_weight": trial.suggest_float("rsi_weight", 0.05, 0.3),
            "bb_weight": trial.suggest_float("bb_weight", 0.02, 0.2),
            "multi_tf_weight": trial.suggest_float("multi_tf_weight", 0.02, 0.2),
            "vol_weight": trial.suggest_float("vol_weight", 0.0, 0.15),
            "signal_long_threshold": trial.suggest_float("signal_long_threshold", 0.3, 0.9),
            "signal_short_threshold": trial.suggest_float("signal_short_threshold", -0.9, -0.3),
            "stop_loss": trial.suggest_float("stop_loss", 0.005, 0.05),
            "take_profit": trial.suggest_float("take_profit", 0.01, 0.08),
            "max_hold_mins": trial.suggest_int("max_hold_mins", 5, 60),
            "position_size": trial.suggest_float("position_size", 50, 500),
        }
        return run_backtest(params)

    study = optuna.create_study(direction="maximize")
    study.optimize(objective, n_trials=n_trials, show_progress_bar=True)

    print(f"\n最优参数 (Sharpe={study.best_value:.3f}):")
    for k, v in study.best_params.items():
        print(f"  {k}: {v}")

    return study.best_params, study.best_value


# ═══════════════════════════════════════════════════════════
# 入口
# ═══════════════════════════════════════════════════════════
def main():
    script_dir = os.path.dirname(os.path.abspath(__file__))

    # 加载环境变量
    for p in [script_dir, os.path.dirname(script_dir)]:
        env_path = os.path.join(p, ".env")
        if os.path.exists(env_path):
            load_env_file(env_path)
            break

    # 读取参数
    mode = env_str("TRADER_MODE", "run")  # "run" | "backtest"

    feishu_webhook = env_str("FEISHU_WEBHOOK", "")

    config = {
        "pm_weight": env_float("PM_WEIGHT", 0.40),
        "macd_weight": env_float("MACD_WEIGHT", 0.20),
        "rsi_weight": env_float("RSI_WEIGHT", 0.15),
        "bb_weight": env_float("BB_WEIGHT", 0.10),
        "multi_tf_weight": env_float("MULTI_TF_WEIGHT", 0.10),
        "vol_weight": env_float("VOL_WEIGHT", 0.05),
        "signal_long_threshold": env_float("SIGNAL_LONG_THRESHOLD", 0.60),
        "signal_short_threshold": env_float("SIGNAL_SHORT_THRESHOLD", -0.60),
        "strategy": {
            "pm_weight": env_float("PM_WEIGHT", 0.40),
            "macd_weight": env_float("MACD_WEIGHT", 0.20),
            "rsi_weight": env_float("RSI_WEIGHT", 0.15),
            "bb_weight": env_float("BB_WEIGHT", 0.10),
            "multi_tf_weight": env_float("MULTI_TF_WEIGHT", 0.10),
            "vol_weight": env_float("VOL_WEIGHT", 0.05),
            "signal_long_threshold": env_float("SIGNAL_LONG_THRESHOLD", 0.60),
            "signal_short_threshold": env_float("SIGNAL_SHORT_THRESHOLD", -0.60),
        },
        "trading": {
            "initial_balance": env_float("TRADE_INITIAL_BALANCE", 10000.0),
            "position_size": env_float("TRADE_POSITION_SIZE", 100.0),
            "stop_loss": env_float("TRADE_STOP_LOSS", 0.02),
            "take_profit": env_float("TRADE_TAKE_PROFIT", 0.03),
            "max_hold_mins": int(env_float("TRADE_MAX_HOLD_MINS", 30.0)),
        },
        "feishu_webhook": feishu_webhook,
        "state_dir": os.path.join(script_dir, "state"),
    }

    if mode == "backtest":
        print(f"[{now_str()}] 启动回测优化模式")
        best_params, best_sharpe = optimize_strategy(n_trials=int(env_str("BT_N_TRIALS", "100")))
        print(f"\n最优夏普比率: {best_sharpe:.3f}")
        print("将参数写入 .env 后重启即可生效")
    else:
        print(f"[{now_str()}] 启动实盘模式")
        system = BTCTradingSystem(config)
        system.run()


if __name__ == "__main__":
    main()
