# -*- coding: utf-8 -*-
"""
Unified API wrapper for OKX and Polymarket with timeout/retry handling.
"""

from __future__ import annotations

import math
import time
import logging
from typing import Any, Dict, List, Optional
from datetime import datetime, timezone

import requests

# ═══════════════════════════════════════════════════════════
# 常量
# ═══════════════════════════════════════════════════════════
BEIJING_TZ = timezone.utc  # placeholder – actual BEIJING_TZ imported where needed

# Polymarket endpoints
LB_API_BASE    = "https://lb-api.polymarket.com"
DATA_API_BASE  = "https://data-api.polymarket.com"
GAMMA_API_BASE = "https://gamma-api.polymarket.com"
CLOB_API_BASE  = "https://clob.polymarket.com"

# OKX endpoint
OKX_API_BASE = "https://www.okx.com/api/v5/market/candles"

# Retry defaults
DEFAULT_TIMEOUT   = 15       # seconds
MAX_RETRIES       = 3
INITIAL_DELAY     = 2.0      # seconds
BACKOFF_FACTOR    = 2.0      # exponential base

logger = logging.getLogger("trade.api")


# ═══════════════════════════════════════════════════════════
# Session
# ═══════════════════════════════════════════════════════════
_SESSION = requests.Session()
_SESSION.headers.update({
    "User-Agent": (
        "Mozilla/5.0 (Macintosh; Intel Mac OS X 10_15_7) "
        "AppleWebKit/537.36 (KHTML, like Gecko) "
        "Chrome/135.0.0.0 Safari/537.36"
    ),
    "Accept": "application/json",
})


# ═══════════════════════════════════════════════════════════
# Requester — HTTP client with timeout + exponential backoff
# ═══════════════════════════════════════════════════════════
class Requester:
    """
    HTTP client with:
    - Configurable timeout via AbortController-style behavior
    - Retry with exponential backoff (max 3 attempts by default)
    - Per-request logging (method, url, status, latency)
    """

    def __init__(
        self,
        timeout: float = DEFAULT_TIMEOUT,
        max_retries: int = MAX_RETRIES,
        initial_delay: float = INITIAL_DELAY,
        backoff_factor: float = BACKOFF_FACTOR,
        session: Optional[requests.Session] = None,
    ):
        self.timeout       = timeout
        self.max_retries   = max_retries
        self.initial_delay = initial_delay
        self.backoff_factor = backoff_factor
        self._session      = session or _SESSION

    # ── private helpers ────────────────────────────────────

    def _log(self, method: str, url: str, status: Optional[int], latency_ms: float, error: Optional[str] = None):
        tag = "✔" if status and 200 <= status < 300 else "✘"
        base = f"[HTTP] {tag} {method} {url} {status or 'ERR'} ({latency_ms:.1f}ms)"
        if error:
            logger.warning(f"{base} | {error}")
        else:
            logger.debug(base)

    def _delay(self, attempt: int) -> float:
        """Return sleep duration for given attempt (0-indexed)."""
        return self.initial_delay * (self.backoff_factor ** attempt)

    # ── public API ─────────────────────────────────────────

    def get(self, url: str, params: Optional[Dict[str, Any]] = None) -> Optional[Any]:
        return self._request("GET", url, params=params)

    def post(self, url: str, json_body: Optional[Dict[str, Any]] = None) -> Optional[Any]:
        return self._request("POST", url, json_body=json_body)

    def _request(
        self,
        method: str,
        url: str,
        params: Optional[Dict[str, Any]] = None,
        json_body: Optional[Dict[str, Any]] = None,
    ) -> Optional[Any]:
        last_err: Optional[Exception] = None

        for attempt in range(self.max_retries + 1):
            t0 = time.perf_counter()
            try:
                if method == "GET":
                    resp = self._session.get(url, params=params, timeout=self.timeout)
                else:
                    resp = self._session.post(url, json=json_body, timeout=self.timeout)

                latency_ms = (time.perf_counter() - t0) * 1000
                self._log(method, url, resp.status_code, latency_ms)

                if resp.ok:
                    return resp.json()
                # 4xx/5xx – do not retry client errors
                if 400 <= resp.status_code < 500:
                    return None

                # 5xx – retry
                last_err = Exception(f"HTTP {resp.status_code}")

            except requests.Timeout as e:
                latency_ms = (time.perf_counter() - t0) * 1000
                self._log(method, url, None, latency_ms, error=str(e))
                last_err = e

            except requests.RequestException as e:
                latency_ms = (time.perf_counter() - t0) * 1000
                self._log(method, url, None, latency_ms, error=str(e))
                last_err = e

            # exponential backoff (skip on last attempt)
            if attempt < self.max_retries:
                sleep_dur = self._delay(attempt)
                logger.debug(f"[Retry] {attempt + 1}/{self.max_retries} after {sleep_dur:.1f}s")
                time.sleep(sleep_dur)

        logger.warning(f"[HTTP] {method} {url} failed after {self.max_retries + 1} attempts: {last_err}")
        return None


# ═══════════════════════════════════════════════════════════
# Client instances
# ═══════════════════════════════════════════════════════════

# Shared Requester for Polymarket
_pm_requester = Requester(timeout=DEFAULT_TIMEOUT)

# ── OKX ────────────────────────────────────────────────────

class OKXClient:
    """OKX K线数据客户端"""

    BASE_URL = OKX_API_BASE

    def __init__(self, requester: Optional[Requester] = None):
        self._req = requester or Requester()

    def get_klines(
        self,
        inst_id: str = "BTC-USDT-SWAP",
        bar: str = "1m",
        limit: int = 100,
    ) -> Optional[List[Dict[str, Any]]]:
        """
        获取 OKX K线数据。

        参数:
            inst_id: 合约标的，如 "BTC-USDT-SWAP"
            bar:     K线周期，如 "1m", "5m", "15m"
            limit:   数量上限，最大300

        返回:
            K线列表，每条含 ts, o, h, l, c, vol；失败返回 None
        """
        params = {
            "instId": inst_id,
            "bar":    bar,
            "limit":  str(limit),
        }
        data = self._req.get(self.BASE_URL, params=params)
        if data is None:
            return None
        # OKX response: { "code": "0", "data": [[ts, o, h, l, c, vol, ...], ...] }
        try:
            if data.get("code") != "0":
                return None
            raw = data.get("data", [])
            # 数据按最新优先，需要反转
            klines = []
            for item in reversed(raw):
                if len(item) < 6:
                    continue
                klines.append({
                    "ts":  int(item[0]),
                    "o":   float(item[1]),
                    "h":   float(item[2]),
                    "l":   float(item[3]),
                    "c":   float(item[4]),
                    "vol": float(item[5]),
                })
            return klines
        except (KeyError, ValueError, TypeError) as e:
            logger.warning(f"[OKX] 解析失败: {e}")
            return None


# ── Polymarket Gamma ───────────────────────────────────────

class PMGammaClient:
    """Polymarket Gamma API 客户端"""

    BASE_URL = GAMMA_API_BASE

    def __init__(self, requester: Optional[Requester] = None):
        self._req = requester or _pm_requester

    def get_markets(
        self,
        limit: int = 100,
        closed: bool = False,
    ) -> Optional[List[Dict[str, Any]]]:
        """
        获取 Polymarket 市场列表。

        参数:
            limit:  返回数量上限
            closed: 是否包含已关闭市场

        返回:
            市场字典列表；失败返回 None
        """
        params = {
            "limit":  str(limit),
            "closed": "true" if closed else "false",
        }
        # Gamma API: GET /markets
        return self._req.get(f"{self.BASE_URL}/markets", params=params)

    def get_market(self, market_id: str) -> Optional[Dict[str, Any]]:
        """获取单个市场详情"""
        return self._req.get(f"{self.BASE_URL}/markets/{market_id}")

    def get_prices(self, market_id: str) -> Optional[Dict[str, Any]]:
        """获取市场当前价格（概率）"""
        return self._req.get(f"{self.BASE_URL}/prices", params={"market_id": market_id})


# ── Polymarket CLOB ────────────────────────────────────────

class PMCLOBClient:
    """Polymarket CLOB（订单簿）客户端"""

    BASE_URL = CLOB_API_BASE

    def __init__(self, requester: Optional[Requester] = None):
        self._req = requester or _pm_requester

    def get_order_book(self, market_id: str, depth: int = 10) -> Optional[Dict[str, Any]]:
        """
        获取 CLOB 订单簿。

        参数:
            market_id: 市场 ID（token ID）
            depth:     档位数

        返回:
            订单簿字典，含 bids, asks；失败返回 None
        """
        params = {"market": market_id, "depth": str(depth)}
        return self._req.get(f"{self.BASE_URL}/orderbook", params=params)

    def get_ticker(self, market_id: str) -> Optional[Dict[str, Any]]:
        """获取 Ticker 信息（最新价格/成交量）"""
        return self._req.get(f"{self.BASE_URL}/ticker", params={"market_id": market_id})

    def get_trades(self, market_id: str, limit: int = 50) -> Optional[Dict[str, Any]]:
        """获取最近成交"""
        return self._req.get(f"{self.BASE_URL}/trades", params={"market_id": market_id, "limit": str(limit)})


# ── Polymarket LB (Leaderboard / Data) ────────────────────

class PMLBClient:
    """Polymarket LB API 客户端"""

    BASE_URL = LB_API_BASE

    def __init__(self, requester: Optional[Requester] = None):
        self._req = requester or _pm_requester

    def get_activity_page(
        self,
        address: str,
        page: int = 1,
        size: int = 50,
    ) -> Optional[Dict[str, Any]]:
        """
        获取用户活动页面（交易历史）。

        参数:
            address: 钱包地址
            page:    页码（从1开始）
            size:    每页条数

        返回:
            含 trades 列表的响应；失败返回 None
        """
        params = {"address": address, "page": str(page), "size": str(size)}
        return self._req.get(f"{self.BASE_URL}/activity-page", params=params)

    def get_balance(self, address: str) -> Optional[Dict[str, Any]]:
        """获取用户余额信息"""
        return self._req.get(f"{self.BASE_URL}/balance", params={"address": address})

    def get_positions(self, address: str) -> Optional[Dict[str, Any]]:
        """获取用户持仓"""
        return self._req.get(f"{self.BASE_URL}/positions", params={"address": address})


# ── Convenience wrappers ───────────────────────────────────

def get_klines_okx(
    inst_id: str = "BTC-USDT-SWAP",
    bar: str = "1m",
    limit: int = 100,
) -> Optional[List[Dict[str, Any]]]:
    """OKX K线快捷方法"""
    return OKXClient().get_klines(inst_id=inst_id, bar=bar, limit=limit)


def get_pm_markets(
    limit: int = 100,
    closed: bool = False,
) -> Optional[List[Dict[str, Any]]]:
    """Polymarket Gamma 市场列表快捷方法"""
    return PMGammaClient().get_markets(limit=limit, closed=closed)


def get_clob_book(
    market_id: str,
    depth: int = 10,
) -> Optional[Dict[str, Any]]:
    """Polymarket CLOB 订单簿快捷方法"""
    return PMCLOBClient().get_order_book(market_id=market_id, depth=depth)


def get_activity_page(
    address: str,
    page: int = 1,
    size: int = 50,
) -> Optional[Dict[str, Any]]:
    """Polymarket LB 活动页面快捷方法"""
    return PMLBClient().get_activity_page(address=address, page=page, size=size)