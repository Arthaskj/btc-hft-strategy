#!/usr/bin/env python3
# -*- coding: utf-8 -*-

from __future__ import annotations

import argparse
import json
import os
import re
import signal
import sys
import threading
import time
from collections import defaultdict, deque
from dataclasses import asdict, dataclass, field
from datetime import datetime, timezone
from typing import Any, Deque, Dict, List, Optional, Tuple
from zoneinfo import ZoneInfo

import requests
import websocket


GAMMA_BASE = "https://gamma-api.polymarket.com"
CLOB_BASE = "https://clob.polymarket.com"
WS_MARKET = "wss://ws-subscriptions-clob.polymarket.com/ws/market"
TIMEOUT = 20
STOP = False
BEIJING_TZ = ZoneInfo("Asia/Shanghai")
LOCAL_TIME_FORMAT = "%Y-%m-%d %H:%M:%S"

SESSION = requests.Session()
SESSION.headers.update(
    {
        "User-Agent": (
            "Mozilla/5.0 (Macintosh; Intel Mac OS X 10_15_7) "
            "AppleWebKit/537.36 (KHTML, like Gecko) "
            "Chrome/135.0.0.0 Safari/537.36"
        ),
        "Accept": "application/json",
    }
)

CRYPTO_KEYWORDS = ("bitcoin", "btc", "ethereum", "eth", "solana", "sol", "xrp")
ENV_PATH_DEFAULT = ".env"


@dataclass
class MarketCandidate:
    market_id: str
    question: str
    slug: str
    asset: str
    market_style: str
    end_date: str
    up_token_id: str
    down_token_id: str
    up_price: float
    down_price: float
    liquidity: float
    volume_24h: float
    quality_score: float


@dataclass
class RiskProfile:
    name: str
    position_fraction: float
    max_position_dollars: float
    max_concurrent_positions: int
    max_spread: float
    min_depth: float
    short_window_seconds: int
    long_window_seconds: int
    min_price_move_short: float
    min_price_move_long: float
    min_trade_volume_60s: float
    stop_loss: float
    take_profit: float
    break_even_trigger: float
    break_even_buffer: float
    max_hold_seconds: int
    min_seconds_to_end: int
    max_seconds_to_end: int
    daily_loss_limit: float


@dataclass
class PaperPosition:
    position_id: str
    market_id: str
    question: str
    slug: str
    asset: str
    side: str
    token_id: str
    shares: float
    entry_price: float
    opened_at: str
    stop_price: float
    take_profit_price: float
    break_even_armed: bool = False
    entry_note: str = ""
    closed_at: str = ""
    close_price: float = 0.0
    realized_pnl: float = 0.0
    exit_reason: str = ""


@dataclass
class PortfolioState:
    cash: float
    realized_pnl: float = 0.0
    open_positions: List[PaperPosition] = field(default_factory=list)
    closed_positions: List[PaperPosition] = field(default_factory=list)
    trade_count: int = 0
    daily_pnl: Dict[str, float] = field(default_factory=dict)
    halted_day: str = ""


RISK_PROFILES: Dict[str, RiskProfile] = {
    "capital_preserve": RiskProfile(
        name="capital_preserve",
        position_fraction=0.08,
        max_position_dollars=40.0,
        max_concurrent_positions=2,
        max_spread=0.025,
        min_depth=500.0,
        short_window_seconds=20,
        long_window_seconds=60,
        min_price_move_short=0.018,
        min_price_move_long=0.025,
        min_trade_volume_60s=80.0,
        stop_loss=0.035,
        take_profit=0.055,
        break_even_trigger=0.025,
        break_even_buffer=0.003,
        max_hold_seconds=180,
        min_seconds_to_end=180,
        max_seconds_to_end=18 * 3600,
        daily_loss_limit=25.0,
    ),
    "profit": RiskProfile(
        name="profit",
        position_fraction=0.12,
        max_position_dollars=75.0,
        max_concurrent_positions=3,
        max_spread=0.035,
        min_depth=300.0,
        short_window_seconds=18,
        long_window_seconds=50,
        min_price_move_short=0.015,
        min_price_move_long=0.022,
        min_trade_volume_60s=60.0,
        stop_loss=0.045,
        take_profit=0.075,
        break_even_trigger=0.03,
        break_even_buffer=0.004,
        max_hold_seconds=240,
        min_seconds_to_end=120,
        max_seconds_to_end=24 * 3600,
        daily_loss_limit=50.0,
    ),
    "sprint": RiskProfile(
        name="sprint",
        position_fraction=0.18,
        max_position_dollars=120.0,
        max_concurrent_positions=4,
        max_spread=0.05,
        min_depth=180.0,
        short_window_seconds=12,
        long_window_seconds=35,
        min_price_move_short=0.012,
        min_price_move_long=0.018,
        min_trade_volume_60s=40.0,
        stop_loss=0.06,
        take_profit=0.10,
        break_even_trigger=0.035,
        break_even_buffer=0.004,
        max_hold_seconds=300,
        min_seconds_to_end=90,
        max_seconds_to_end=24 * 3600,
        daily_loss_limit=90.0,
    ),
}


def now_local() -> datetime:
    return datetime.now(BEIJING_TZ)


def now_str() -> str:
    return now_local().strftime(LOCAL_TIME_FORMAT)


def today_local() -> str:
    return now_local().date().isoformat()


def load_env_file(path: str) -> Dict[str, str]:
    loaded: Dict[str, str] = {}
    if not path or not os.path.exists(path):
        return loaded

    try:
        with open(path, "r", encoding="utf-8") as f:
            for raw_line in f:
                line = raw_line.strip()
                if not line or line.startswith("#") or "=" not in line:
                    continue
                key, value = line.split("=", 1)
                key = key.strip()
                value = value.strip()
                if not key:
                    continue
                if len(value) >= 2 and value[0] == value[-1] and value[0] in {"'", '"'}:
                    value = value[1:-1]
                loaded[key] = value
                os.environ.setdefault(key, value)
    except Exception:
        return loaded

    return loaded


def env_str(names: str | Tuple[str, ...], default: str) -> str:
    key_list = (names,) if isinstance(names, str) else names
    for name in key_list:
        value = os.getenv(name)
        if value not in (None, ""):
            return value
    return default


def env_int(names: str | Tuple[str, ...], default: int) -> int:
    key_list = (names,) if isinstance(names, str) else names
    for name in key_list:
        value = os.getenv(name)
        if value in (None, ""):
            continue
        try:
            return int(value)
        except Exception:
            continue
    return default


def env_float(names: str | Tuple[str, ...], default: float) -> float:
    key_list = (names,) if isinstance(names, str) else names
    for name in key_list:
        value = os.getenv(name)
        if value in (None, ""):
            continue
        try:
            return float(value)
        except Exception:
            continue
    return default


def safe_get(
    url: str,
    *,
    params: Optional[Dict[str, Any]] = None,
    method: str = "GET",
    json_body: Any = None,
) -> Any:
    if method == "GET":
        resp = SESSION.get(url, params=params, timeout=TIMEOUT)
    elif method == "POST":
        resp = SESSION.post(url, json=json_body, timeout=TIMEOUT)
    else:
        raise ValueError(f"Unsupported method: {method}")
    resp.raise_for_status()
    return resp.json()


def to_float(value: Any, default: Optional[float] = None) -> Optional[float]:
    try:
        return float(value)
    except Exception:
        return default


def parse_json_maybe(value: Any) -> Any:
    if isinstance(value, str):
        s = value.strip()
        if s.startswith("[") or s.startswith("{"):
            try:
                return json.loads(s)
            except Exception:
                return value
    return value


def parse_iso_to_utc(dt_str: str) -> Optional[datetime]:
    if not dt_str:
        return None
    try:
        return datetime.fromisoformat(dt_str.replace("Z", "+00:00")).astimezone(timezone.utc)
    except Exception:
        try:
            return datetime.strptime(dt_str, LOCAL_TIME_FORMAT).replace(tzinfo=BEIJING_TZ)
        except Exception:
            return None


def seconds_to_end(end_date: str) -> Optional[int]:
    dt = parse_iso_to_utc(end_date)
    if not dt:
        return None
    return int((dt - now_local()).total_seconds())


def handle_signal(signum, frame):
    global STOP
    STOP = True


signal.signal(signal.SIGINT, handle_signal)
signal.signal(signal.SIGTERM, handle_signal)


def extract_asset_name(question: str) -> str:
    lower = question.lower()
    if "bitcoin" in lower or "btc" in lower:
        return "BTC"
    if "ethereum" in lower or "eth" in lower:
        return "ETH"
    if "solana" in lower or "sol" in lower:
        return "SOL"
    if "xrp" in lower:
        return "XRP"
    return "CRYPTO"


def classify_market_style(question: str) -> str:
    lower = question.lower()
    if "5 minutes" in lower or "15 minutes" in lower:
        return "intraday"
    if "-" in question and " et" in lower and ":" in question:
        return "intraday"
    if re.search(r"\b\d{1,2}(:\d{2})?\s?(am|pm)\s+et\b", lower):
        return "intraday"
    return "daily"


def is_crypto_up_down_market(market: Dict[str, Any]) -> bool:
    question = str(market.get("question") or market.get("title") or "")
    lower = question.lower()
    if "up or down" not in lower:
        return False
    return any(k in lower for k in CRYPTO_KEYWORDS)


def list_markets(limit_total: int) -> List[Dict[str, Any]]:
    data = safe_get(
        f"{GAMMA_BASE}/markets",
        params={
            "active": "true",
            "closed": "false",
            "limit": limit_total,
            "order": "volume24hr",
            "ascending": "false",
        },
    )
    if not isinstance(data, list):
        try:
            data = safe_get(
                f"{GAMMA_BASE}/markets/keyset",
                params={"active": "true", "closed": "false", "limit": min(limit_total, 200)},
            )
            if isinstance(data, dict) and isinstance(data.get("markets"), list):
                return data["markets"][:limit_total]
        except requests.HTTPError:
            pass
        raise RuntimeError(f"Unexpected /markets response: {type(data)}")
    return data[:limit_total]


def resolve_outcome_tokens(market: Dict[str, Any]) -> Tuple[Optional[str], Optional[str]]:
    tokens = parse_json_maybe(market.get("tokens") or [])
    if isinstance(tokens, list) and tokens and isinstance(tokens[0], dict):
        up_token = None
        down_token = None
        for item in tokens:
            outcome = str(item.get("outcome") or item.get("name") or "").strip().lower()
            token_id = item.get("token_id") or item.get("tokenId") or item.get("id")
            if not token_id:
                continue
            if outcome == "up":
                up_token = str(token_id)
            elif outcome == "down":
                down_token = str(token_id)
        if up_token and down_token:
            return up_token, down_token

    outcomes = parse_json_maybe(market.get("outcomes") or [])
    clob = parse_json_maybe(market.get("clobTokenIds") or [])
    if isinstance(outcomes, list) and isinstance(clob, list) and len(outcomes) == len(clob):
        up_token = None
        down_token = None
        for outcome, token_id in zip(outcomes, clob):
            if not token_id:
                continue
            name = str(outcome).strip().lower()
            if name == "up":
                up_token = str(token_id)
            elif name == "down":
                down_token = str(token_id)
        if up_token and down_token:
            return up_token, down_token

    return None, None


def resolve_outcome_prices(market: Dict[str, Any]) -> Tuple[Optional[float], Optional[float]]:
    outcomes = parse_json_maybe(market.get("outcomes") or [])
    prices = parse_json_maybe(market.get("outcomePrices") or [])
    if not (isinstance(outcomes, list) and isinstance(prices, list) and len(outcomes) == len(prices)):
        return None, None
    up_price = None
    down_price = None
    for outcome, price in zip(outcomes, prices):
        name = str(outcome).strip().lower()
        p = to_float(price)
        if p is None:
            continue
        if name == "up":
            up_price = p
        elif name == "down":
            down_price = p
    return up_price, down_price


def build_market_universe(limit: int, max_markets: int) -> List[MarketCandidate]:
    markets = list_markets(limit)
    out: List[MarketCandidate] = []

    for market in markets:
        if not market.get("enableOrderBook", False):
            continue
        if not is_crypto_up_down_market(market):
            continue

        up_token_id, down_token_id = resolve_outcome_tokens(market)
        up_price, down_price = resolve_outcome_prices(market)
        if not up_token_id or not down_token_id or up_price is None or down_price is None:
            continue

        secs_left = seconds_to_end(str(market.get("endDate") or ""))
        if secs_left is None or secs_left <= 60:
            continue

        liquidity = to_float(market.get("liquidity"), 0.0) or 0.0
        volume_24h = to_float(market.get("volume24hr"), 0.0) or 0.0
        asset = extract_asset_name(str(market.get("question") or market.get("title") or ""))
        market_style = classify_market_style(str(market.get("question") or market.get("title") or ""))
        quality_score = volume_24h * 0.7 + liquidity * 0.3
        if market_style == "intraday":
            quality_score *= 1.2
        if asset == "BTC" and market_style == "intraday":
            quality_score *= 1.3

        out.append(
            MarketCandidate(
                market_id=str(market.get("id") or ""),
                question=str(market.get("question") or market.get("title") or ""),
                slug=str(market.get("slug") or ""),
                asset=asset,
                market_style=market_style,
                end_date=str(market.get("endDate") or ""),
                up_token_id=up_token_id,
                down_token_id=down_token_id,
                up_price=float(up_price),
                down_price=float(down_price),
                liquidity=liquidity,
                volume_24h=volume_24h,
                quality_score=quality_score,
            )
        )

    out.sort(key=lambda x: x.quality_score, reverse=True)
    return out[:max_markets]


def get_books_bulk(token_ids: List[str]) -> Dict[str, Dict[str, Any]]:
    if not token_ids:
        return {}
    uniq = list(dict.fromkeys(token_ids))
    payload = [{"token_id": token_id} for token_id in uniq]
    data = safe_get(f"{CLOB_BASE}/books", method="POST", json_body=payload)

    result: Dict[str, Dict[str, Any]] = {}
    if isinstance(data, list):
        for book in data:
            token_id = str(book.get("asset_id") or book.get("market") or book.get("token_id") or "")
            if token_id:
                result[token_id] = book
    elif isinstance(data, dict):
        books = data.get("books")
        if isinstance(books, list):
            for book in books:
                token_id = str(book.get("asset_id") or book.get("market") or book.get("token_id") or "")
                if token_id:
                    result[token_id] = book
    return result


def best_bid_ask(book: Dict[str, Any]) -> Tuple[Optional[float], Optional[float]]:
    bids = book.get("bids") or []
    asks = book.get("asks") or []
    best_bid = to_float(bids[0].get("price")) if bids and isinstance(bids[0], dict) else None
    best_ask = to_float(asks[0].get("price")) if asks and isinstance(asks[0], dict) else None
    return best_bid, best_ask


def calc_depth(book: Dict[str, Any], levels: int = 3) -> float:
    total = 0.0
    for side in ("bids", "asks"):
        rows = book.get(side) or []
        for row in rows[:levels]:
            if isinstance(row, dict):
                total += to_float(row.get("size"), 0.0) or 0.0
    return total


def market_url(slug: str) -> str:
    return f"https://polymarket.com/event/{slug}" if slug else "-"


def parse_iso_or_none(dt_str: str) -> Optional[datetime]:
    return parse_iso_to_utc(dt_str) if dt_str else None


def format_duration_seconds(seconds: float) -> str:
    total = max(0, int(seconds))
    minutes, sec = divmod(total, 60)
    hours, minutes = divmod(minutes, 60)
    if hours > 0:
        return f"{hours}h {minutes}m {sec}s"
    if minutes > 0:
        return f"{minutes}m {sec}s"
    return f"{sec}s"


def summarize_positions(positions: List[PaperPosition]) -> Dict[str, Any]:
    count = len(positions)
    pnl_values = [p.realized_pnl for p in positions]
    wins = [x for x in pnl_values if x > 0]
    losses = [x for x in pnl_values if x < 0]
    breakeven = [x for x in pnl_values if x == 0]
    hold_seconds: List[float] = []
    by_reason: Dict[str, int] = defaultdict(int)
    by_asset: Dict[str, float] = defaultdict(float)

    for p in positions:
        by_reason[p.exit_reason or "OPEN"] += 1
        by_asset[p.asset] += p.realized_pnl
        opened = parse_iso_or_none(p.opened_at)
        closed = parse_iso_or_none(p.closed_at) or now_local()
        if opened:
            hold_seconds.append((closed - opened).total_seconds())

    total_pnl = sum(pnl_values)
    avg_pnl = total_pnl / count if count else 0.0
    win_rate = (len(wins) / count) if count else 0.0
    avg_hold = (sum(hold_seconds) / len(hold_seconds)) if hold_seconds else 0.0
    profit_factor = (sum(wins) / abs(sum(losses))) if losses else (999.0 if wins else 0.0)

    return {
        "count": count,
        "total_pnl": total_pnl,
        "avg_pnl": avg_pnl,
        "win_rate": win_rate,
        "wins": len(wins),
        "losses": len(losses),
        "breakeven": len(breakeven),
        "avg_hold_seconds": avg_hold,
        "profit_factor": profit_factor,
        "by_reason": dict(sorted(by_reason.items())),
        "by_asset": dict(sorted(by_asset.items())),
    }


def build_report_payload(portfolio: PortfolioState, *, as_of: Optional[str] = None) -> Dict[str, Any]:
    report_time = as_of or now_str()
    today = today_local()
    closed = list(portfolio.closed_positions)
    daily_closed = [p for p in closed if (p.closed_at or "").startswith(today)]
    open_positions = list(portfolio.open_positions)
    open_cost = sum(p.shares * p.entry_price for p in open_positions)
    open_market_count = len({p.market_id for p in open_positions})

    cumulative = summarize_positions(closed)
    daily = summarize_positions(daily_closed)

    return {
        "as_of": report_time,
        "cash": portfolio.cash,
        "realized_pnl": portfolio.realized_pnl,
        "daily_realized_pnl": float(portfolio.daily_pnl.get(today, 0.0)),
        "trade_count": portfolio.trade_count,
        "halted_day": portfolio.halted_day,
        "open_position_count": len(open_positions),
        "open_market_count": open_market_count,
        "open_cost_basis": open_cost,
        "cumulative": cumulative,
        "daily": daily,
        "open_positions": [asdict(p) for p in open_positions],
        "recent_closed": [asdict(p) for p in closed[-10:]],
    }


def report_to_markdown(payload: Dict[str, Any], profile_name: str) -> str:
    daily = payload["daily"]
    cumulative = payload["cumulative"]
    lines = [
        "# Polymarket Paper Trader Report",
        "",
        f"- As of: `{payload['as_of']}`",
        f"- Risk profile: `{profile_name}`",
        f"- Cash: `${payload['cash']:.2f}`",
        f"- Realized PnL: `${payload['realized_pnl']:.2f}`",
        f"- Daily Realized PnL: `${payload['daily_realized_pnl']:.2f}`",
        f"- Open positions: `{payload['open_position_count']}` across `{payload['open_market_count']}` markets",
        f"- Open cost basis: `${payload['open_cost_basis']:.2f}`",
        "",
        "## Daily Summary",
        "",
        f"- Closed trades: `{daily['count']}`",
        f"- Win rate: `{daily['win_rate'] * 100:.1f}%`",
        f"- Total PnL: `${daily['total_pnl']:.2f}`",
        f"- Avg PnL per trade: `${daily['avg_pnl']:.2f}`",
        f"- Avg hold time: `{format_duration_seconds(daily['avg_hold_seconds'])}`",
        "",
        "## Cumulative Summary",
        "",
        f"- Closed trades: `{cumulative['count']}`",
        f"- Win rate: `{cumulative['win_rate'] * 100:.1f}%`",
        f"- Total PnL: `${cumulative['total_pnl']:.2f}`",
        f"- Avg PnL per trade: `${cumulative['avg_pnl']:.2f}`",
        f"- Profit factor: `{cumulative['profit_factor']:.2f}`",
        f"- Avg hold time: `{format_duration_seconds(cumulative['avg_hold_seconds'])}`",
        "",
        "## Exit Reasons",
        "",
    ]

    if cumulative["by_reason"]:
        for reason, count in cumulative["by_reason"].items():
            lines.append(f"- `{reason}`: `{count}`")
    else:
        lines.append("- No closed trades yet.")

    lines.extend(["", "## PnL by Asset", ""])
    if cumulative["by_asset"]:
        for asset, pnl in cumulative["by_asset"].items():
            lines.append(f"- `{asset}`: `${pnl:.2f}`")
    else:
        lines.append("- No closed trades yet.")

    lines.extend(["", "## Open Positions", ""])
    if payload["open_positions"]:
        for pos in payload["open_positions"]:
            lines.append(
                f"- `{pos['asset']}` {pos['side']} | entry `{pos['entry_price']:.4f}` | shares `{pos['shares']:.2f}` | opened `{pos['opened_at']}`"
            )
    else:
        lines.append("- No open positions.")

    lines.extend(["", "## Recent Closed Trades", ""])
    if payload["recent_closed"]:
        for pos in reversed(payload["recent_closed"]):
            lines.append(
                f"- `{pos['asset']}` {pos['side']} | `{pos['entry_price']:.4f} -> {pos['close_price']:.4f}` | pnl `${pos['realized_pnl']:.2f}` | reason `{pos['exit_reason']}`"
            )
    else:
        lines.append("- No closed trades yet.")

    return "\n".join(lines) + "\n"


class FeishuBot:
    def __init__(self, webhook: str, timeout: int = 10):
        self.webhook = webhook
        self.timeout = timeout
        self.session = requests.Session()

    def _field_text(self, key: str, value: str) -> Dict[str, str]:
        return {"tag": "lark_md", "content": f"**{key}**\n{value}"}

    def _is_short_field(self, key: str, value: str) -> bool:
        return len(key) <= 10 and len(value) <= 36 and "\n" not in value

    def send_card(self, title: str, fields: List[Tuple[str, str]], note: str = "") -> bool:
        card = {
            "config": {"wide_screen_mode": True},
            "header": {"title": {"tag": "plain_text", "content": title}},
            "elements": [],
        }

        card["elements"].append({"tag": "hr"})

        i = 0
        while i < len(fields):
            k1, v1 = fields[i]
            has_pair = i + 1 < len(fields)
            if has_pair:
                k2, v2 = fields[i + 1]
                if self._is_short_field(k1, v1) and self._is_short_field(k2, v2):
                    card["elements"].append(
                        {
                            "tag": "div",
                            "fields": [
                                {"is_short": True, "text": self._field_text(k1, v1)},
                                {"is_short": True, "text": self._field_text(k2, v2)},
                            ],
                        }
                    )
                    i += 2
                    continue

            card["elements"].append(
                {
                    "tag": "div",
                    "fields": [
                        {
                            "is_short": False,
                            "text": self._field_text(k1, v1),
                        }
                    ],
                }
            )
            i += 1

        if note:
            card["elements"].append(
                {
                    "tag": "div",
                    "text": {"tag": "lark_md", "content": f"**说明**\n> {note}"},
                }
            )
        card["elements"].append(
            {
                "tag": "note",
                "elements": [
                    {
                        "tag": "plain_text",
                        "content": f"更新时间 {now_str()}",
                    }
                ],
            }
        )
        try:
            resp = self.session.post(self.webhook, json={"msg_type": "interactive", "card": card}, timeout=self.timeout)
            resp.raise_for_status()
            data = resp.json()
            return data.get("code", 0) == 0
        except Exception:
            return False


class PaperPortfolio:
    def __init__(self, initial_cash: float, state_path: str):
        self.state_path = state_path
        self.state = self.load_state(initial_cash)

    def load_state(self, initial_cash: float) -> PortfolioState:
        if not os.path.exists(self.state_path):
            return PortfolioState(cash=initial_cash)
        try:
            with open(self.state_path, "r", encoding="utf-8") as f:
                raw = json.load(f)
            return PortfolioState(
                cash=float(raw.get("cash", initial_cash)),
                realized_pnl=float(raw.get("realized_pnl", 0.0)),
                open_positions=[PaperPosition(**p) for p in raw.get("open_positions", [])],
                closed_positions=[PaperPosition(**p) for p in raw.get("closed_positions", [])],
                trade_count=int(raw.get("trade_count", 0)),
                daily_pnl={str(k): float(v) for k, v in (raw.get("daily_pnl") or {}).items()},
                halted_day=str(raw.get("halted_day") or ""),
            )
        except Exception:
            return PortfolioState(cash=initial_cash)

    def save(self):
        tmp = self.state_path + ".tmp"
        payload = {
            "cash": self.state.cash,
            "realized_pnl": self.state.realized_pnl,
            "open_positions": [asdict(x) for x in self.state.open_positions],
            "closed_positions": [asdict(x) for x in self.state.closed_positions],
            "trade_count": self.state.trade_count,
            "daily_pnl": self.state.daily_pnl,
            "halted_day": self.state.halted_day,
        }
        with open(tmp, "w", encoding="utf-8") as f:
            json.dump(payload, f, ensure_ascii=False, indent=2)
        os.replace(tmp, self.state_path)

    def current_day_pnl(self) -> float:
        return float(self.state.daily_pnl.get(today_local(), 0.0))

    def is_halted(self) -> bool:
        return self.state.halted_day == today_local()

    def halt_today(self):
        self.state.halted_day = today_local()
        self.save()

    def open_position(self, position: PaperPosition, cost: float):
        self.state.cash -= cost
        self.state.trade_count += 1
        self.state.open_positions.append(position)
        self.save()

    def close_position(self, position_id: str, close_price: float, reason: str) -> Optional[PaperPosition]:
        idx = next((i for i, p in enumerate(self.state.open_positions) if p.position_id == position_id), None)
        if idx is None:
            return None
        pos = self.state.open_positions.pop(idx)
        proceeds = pos.shares * close_price
        cost = pos.shares * pos.entry_price
        pnl = proceeds - cost
        pos.closed_at = now_str()
        pos.close_price = close_price
        pos.realized_pnl = pnl
        pos.exit_reason = reason
        self.state.cash += proceeds
        self.state.realized_pnl += pnl
        self.state.closed_positions.append(pos)
        self.state.daily_pnl[today_local()] = self.current_day_pnl() + pnl
        self.save()
        return pos


def write_report_files(portfolio: PaperPortfolio, profile_name: str, json_path: str, md_path: str) -> Dict[str, Any]:
    payload = build_report_payload(portfolio.state)
    with open(json_path, "w", encoding="utf-8") as f:
        json.dump(payload, f, ensure_ascii=False, indent=2)
    with open(md_path, "w", encoding="utf-8") as f:
        f.write(report_to_markdown(payload, profile_name))
    return payload


class StrategyEngine:
    def __init__(
        self,
        *,
        profile: RiskProfile,
        portfolio: PaperPortfolio,
        feishu: Optional[FeishuBot],
        snapshot_path: str,
        report_json_path: str,
        report_md_path: str,
        poll_interval: int,
        no_trade_notify_interval: int,
    ):
        self.profile = profile
        self.portfolio = portfolio
        self.feishu = feishu
        self.snapshot_path = snapshot_path
        self.report_json_path = report_json_path
        self.report_md_path = report_md_path
        self.poll_interval = poll_interval
        self.no_trade_notify_interval = no_trade_notify_interval
        self.lock = threading.RLock()
        self.candidates: Dict[str, MarketCandidate] = {}
        self.market_by_token: Dict[str, Tuple[str, str]] = {}
        self.books: Dict[str, Dict[str, Any]] = {}
        self.price_window: Dict[str, Deque[Tuple[float, float]]] = defaultdict(lambda: deque(maxlen=240))
        self.volume_window: Dict[str, Deque[Tuple[float, float]]] = defaultdict(lambda: deque(maxlen=240))
        self.last_entry_ts: Dict[str, float] = {}
        self.last_ws_message_ts: float = 0.0
        self.last_ws_open_ts: float = 0.0
        self.last_health_notice_ts: float = 0.0
        self.last_no_trade_notice_ts: Dict[str, float] = {}

    def update_candidates(self, candidates: List[MarketCandidate]):
        by_market = {c.market_id: c for c in candidates}
        by_token: Dict[str, Tuple[str, str]] = {}
        for c in candidates:
            by_token[c.up_token_id] = (c.market_id, "UP")
            by_token[c.down_token_id] = (c.market_id, "DOWN")
        with self.lock:
            self.candidates = by_market
            self.market_by_token = by_token
        with open(self.snapshot_path, "w", encoding="utf-8") as f:
            json.dump([asdict(x) for x in candidates], f, ensure_ascii=False, indent=2)

    def notify(self, title: str, fields: List[Tuple[str, str]], note: str = ""):
        if not self.feishu:
            return
        self.feishu.send_card(title=title, fields=fields, note=note)

    def write_reports(self) -> Dict[str, Any]:
        return write_report_files(
            self.portfolio,
            self.profile.name,
            self.report_json_path,
            self.report_md_path,
        )

    def current_assets_summary(self) -> str:
        if not self.candidates:
            return "-"
        parts = []
        for market in list(self.candidates.values())[:6]:
            parts.append(f"{market.asset}/{market.market_style}:{market.question}")
        return "\n".join(parts)

    def notify_startup(self):
        self.notify(
            "Paper Trader 已启动",
            [
                ("风险档位", self.profile.name),
                ("现金", f"${self.portfolio.state.cash:.2f}"),
                ("监控市场数", str(len(self.candidates))),
                ("轮询兜底", f"{self.poll_interval}s"),
                ("报告", self.report_md_path),
            ],
            note=self.current_assets_summary(),
        )

    def maybe_notify_ws_degraded(self):
        now_ts = time.time()
        if now_ts - self.last_health_notice_ts < 300:
            return
        self.last_health_notice_ts = now_ts
        age = now_ts - self.last_ws_message_ts if self.last_ws_message_ts else None
        age_text = f"{int(age)}s" if age is not None else "never"
        self.notify(
            "数据链路降级",
            [
                ("风险档位", self.profile.name),
                ("最近 WS 消息", age_text),
                ("轮询兜底", f"{self.poll_interval}s"),
                ("现金", f"${self.portfolio.state.cash:.2f}"),
            ],
            note="WebSocket 数据流异常，系统已退回 REST 轮询模式继续观察和决策。",
        )

    def maybe_notify_no_trade(self, market: MarketCandidate, reason: str, detail: str):
        if self.portfolio.state.open_positions:
            return
        now_ts = time.time()
        prev = self.last_no_trade_notice_ts.get(market.market_id, 0.0)
        if now_ts - prev < self.no_trade_notify_interval:
            return
        self.last_no_trade_notice_ts[market.market_id] = now_ts
        self.notify(
            "暂不入场",
            [
                ("风险档位", self.profile.name),
                ("市场", market.question),
                ("资产", market.asset),
                ("周期", market.market_style),
                ("未开仓原因", reason),
                ("细节", detail),
                ("现金", f"${self.portfolio.state.cash:.2f}"),
                ("链接", market_url(market.slug)),
            ],
            note="系统已观察到市场，但当前信号或风控条件未满足，继续等待。",
        )

    def trim_windows(self):
        now_ts = time.time()
        min_keep = max(self.profile.long_window_seconds, 60)
        for window in self.price_window.values():
            while len(window) >= 2 and now_ts - window[0][0] > min_keep:
                window.popleft()
        for window in self.volume_window.values():
            while len(window) >= 2 and now_ts - window[0][0] > 60:
                window.popleft()

    def calc_market_view(self, market: MarketCandidate) -> Optional[Dict[str, Any]]:
        up_book = self.books.get(market.up_token_id)
        down_book = self.books.get(market.down_token_id)
        if not up_book or not down_book:
            return None
        up_bid, up_ask = best_bid_ask(up_book)
        down_bid, down_ask = best_bid_ask(down_book)
        if up_bid is None or up_ask is None or down_bid is None or down_ask is None:
            return None
        up_mid = (up_bid + up_ask) / 2
        down_mid = (down_bid + down_ask) / 2
        spread = max(0.0, up_ask - up_bid)
        depth = min(calc_depth(up_book), calc_depth(down_book))
        return {
            "up_bid": up_bid,
            "up_ask": up_ask,
            "up_mid": up_mid,
            "down_bid": down_bid,
            "down_ask": down_ask,
            "down_mid": down_mid,
            "spread": spread,
            "depth": depth,
        }

    def process_market_tick(self, market: MarketCandidate):
        self.trim_windows()
        self.maybe_open_position(market)
        self.maybe_manage_positions()

    def update_book_from_snapshot(self, token_id: str, book: Dict[str, Any], *, synthetic_volume: Optional[float] = None):
        self.books[token_id] = book
        bid, ask = best_bid_ask(book)
        mid = None
        if bid is not None and ask is not None:
            mid = (bid + ask) / 2
        elif bid is not None:
            mid = bid
        elif ask is not None:
            mid = ask
        if mid is not None:
            self.price_window[token_id].append((time.time(), mid))
        if synthetic_volume is not None and synthetic_volume > 0:
            self.volume_window[token_id].append((time.time(), synthetic_volume))

    def calc_recent_move(self, token_id: str, window_seconds: int) -> float:
        now_ts = time.time()
        window = self.price_window[token_id]
        newest = window[-1][1] if window else None
        if newest is None:
            return 0.0
        baseline = None
        for ts, price in window:
            if now_ts - ts <= window_seconds:
                baseline = price
                break
        if baseline is None:
            baseline = window[0][1] if window else newest
        return newest - baseline

    def volume_last_60s(self, token_id: str) -> float:
        now_ts = time.time()
        return sum(size for ts, size in self.volume_window[token_id] if now_ts - ts <= 60)

    def can_open_more(self) -> bool:
        return len(self.portfolio.state.open_positions) < self.profile.max_concurrent_positions

    def has_market_position(self, market_id: str) -> bool:
        return any(p.market_id == market_id for p in self.portfolio.state.open_positions)

    def maybe_open_position(self, market: MarketCandidate):
        if self.portfolio.is_halted():
            self.maybe_notify_no_trade(market, "DAILY_RISK_HALTED", f"当日亏损已触发熔断，暂停新开仓。")
            return
        if not self.can_open_more():
            self.maybe_notify_no_trade(
                market,
                "POSITION_LIMIT",
                f"当前持仓数 {len(self.portfolio.state.open_positions)} 已达上限 {self.profile.max_concurrent_positions}。",
            )
            return
        if self.has_market_position(market.market_id):
            return

        secs_left = seconds_to_end(market.end_date)
        if secs_left is None:
            self.maybe_notify_no_trade(market, "END_TIME_UNKNOWN", "无法解析市场结束时间。")
            return
        if secs_left < self.profile.min_seconds_to_end or secs_left > self.profile.max_seconds_to_end:
            self.maybe_notify_no_trade(
                market,
                "TIME_WINDOW_FILTERED",
                f"距离到期 {secs_left}s，不在允许区间 [{self.profile.min_seconds_to_end}, {self.profile.max_seconds_to_end}]。",
            )
            return

        view = self.calc_market_view(market)
        if not view:
            self.maybe_notify_no_trade(market, "BOOK_INCOMPLETE", "买一卖一盘口不完整，无法形成可靠报价。")
            return
        if view["spread"] > self.profile.max_spread:
            self.maybe_notify_no_trade(
                market,
                "SPREAD_TOO_WIDE",
                f"spread={view['spread']:.4f}，高于阈值 {self.profile.max_spread:.4f}。",
            )
            return
        if view["depth"] < self.profile.min_depth:
            self.maybe_notify_no_trade(
                market,
                "DEPTH_TOO_THIN",
                f"depth={view['depth']:.2f}，低于阈值 {self.profile.min_depth:.2f}。",
            )
            return

        up_short = self.calc_recent_move(market.up_token_id, self.profile.short_window_seconds)
        up_long = self.calc_recent_move(market.up_token_id, self.profile.long_window_seconds)
        up_volume = self.volume_last_60s(market.up_token_id)
        down_volume = self.volume_last_60s(market.down_token_id)

        direction = None
        token_id = ""
        ask = None
        confidence_bits: List[str] = []
        if (
            up_short >= self.profile.min_price_move_short
            and up_long >= self.profile.min_price_move_long
            and up_volume >= self.profile.min_trade_volume_60s
        ):
            direction = "UP"
            token_id = market.up_token_id
            ask = view["up_ask"]
            confidence_bits.append(f"up_move={up_short:.4f}/{up_long:.4f}")
            confidence_bits.append(f"up_vol60={up_volume:.1f}")
        elif (
            up_short <= -self.profile.min_price_move_short
            and up_long <= -self.profile.min_price_move_long
            and down_volume >= self.profile.min_trade_volume_60s
        ):
            direction = "DOWN"
            token_id = market.down_token_id
            ask = view["down_ask"]
            confidence_bits.append(f"down_move={-up_short:.4f}/{-up_long:.4f}")
            confidence_bits.append(f"down_vol60={down_volume:.1f}")

        if not direction or ask is None:
            self.maybe_notify_no_trade(
                market,
                "MOMENTUM_NOT_CONFIRMED",
                (
                    f"up_short={up_short:.4f}, up_long={up_long:.4f}, "
                    f"up_vol60={up_volume:.1f}, down_vol60={down_volume:.1f}"
                ),
            )
            return

        last_entry = self.last_entry_ts.get(market.market_id, 0.0)
        if time.time() - last_entry < 30:
            return

        stake = min(self.profile.max_position_dollars, self.portfolio.state.cash * self.profile.position_fraction)
        if stake < 10:
            self.maybe_notify_no_trade(market, "STAKE_TOO_SMALL", f"可用仓位仅 ${stake:.2f}，低于最小下单金额 10。")
            return
        if ask <= 0:
            self.maybe_notify_no_trade(market, "INVALID_ASK", f"ask={ask}，无法按非正价格入场。")
            return

        shares = stake / ask
        stop_price = max(0.01, ask - self.profile.stop_loss)
        take_profit_price = min(0.99, ask + self.profile.take_profit)
        pos = PaperPosition(
            position_id=f"{market.market_id}-{int(time.time())}",
            market_id=market.market_id,
            question=market.question,
            slug=market.slug,
            asset=market.asset,
            side=direction,
            token_id=token_id,
            shares=round(shares, 6),
            entry_price=round(ask, 6),
            opened_at=now_str(),
            stop_price=round(stop_price, 6),
            take_profit_price=round(take_profit_price, 6),
            entry_note="; ".join(confidence_bits),
        )
        self.portfolio.open_position(pos, cost=pos.shares * pos.entry_price)
        self.write_reports()
        self.last_entry_ts[market.market_id] = time.time()
        self.notify(
            "纸面开仓",
            [
                ("风险档位", self.profile.name),
                ("市场", market.question),
                ("资产", market.asset),
                ("周期", market.market_style),
                ("方向", direction),
                ("入场价", f"{pos.entry_price:.4f}"),
                ("仓位", f"${pos.shares * pos.entry_price:.2f} / {pos.shares:.2f} shares"),
                ("盘口", f"spread={view['spread']:.4f}, depth={view['depth']:.1f}"),
                ("到期", market.end_date),
                ("链接", market_url(market.slug)),
            ],
            note="; ".join(confidence_bits),
        )

    def maybe_manage_positions(self):
        positions = list(self.portfolio.state.open_positions)
        for pos in positions:
            market = self.candidates.get(pos.market_id)
            if not market:
                continue
            view = self.calc_market_view(market)
            if not view:
                continue
            bid = view["up_bid"] if pos.side == "UP" else view["down_bid"]
            if bid is None:
                continue

            if (bid - pos.entry_price) >= self.profile.break_even_trigger and not pos.break_even_armed:
                pos.break_even_armed = True
                pos.stop_price = max(pos.stop_price, pos.entry_price + self.profile.break_even_buffer)
                self.portfolio.save()

            age_seconds = int((now_local() - parse_iso_to_utc(pos.opened_at)).total_seconds()) if parse_iso_to_utc(pos.opened_at) else 0
            secs_left = seconds_to_end(market.end_date) or 0

            reason = ""
            if bid <= pos.stop_price:
                reason = "STOP_LOSS" if not pos.break_even_armed else "BREAK_EVEN_EXIT"
            elif bid >= pos.take_profit_price:
                reason = "TAKE_PROFIT"
            elif age_seconds >= self.profile.max_hold_seconds:
                reason = "TIME_EXIT"
            elif secs_left <= self.profile.min_seconds_to_end:
                reason = "PRE_EXPIRY_EXIT"

            if not reason:
                continue

            closed = self.portfolio.close_position(pos.position_id, close_price=round(bid, 6), reason=reason)
            if not closed:
                continue
            self.write_reports()
            if self.portfolio.current_day_pnl() <= -self.profile.daily_loss_limit:
                self.portfolio.halt_today()
                self.write_reports()
                self.notify(
                    "风控熔断",
                    [
                        ("风险档位", self.profile.name),
                        ("日期", today_local()),
                        ("当日盈亏", f"${self.portfolio.current_day_pnl():.2f}"),
                    ],
                    note="已触发单日亏损上限，今日停止新开仓。",
                )
            self.notify(
                "纸面平仓",
                [
                    ("风险档位", self.profile.name),
                    ("市场", closed.question),
                    ("资产", closed.asset),
                    ("方向", closed.side),
                    ("出场原因", closed.exit_reason),
                    ("入场/出场", f"{closed.entry_price:.4f} -> {closed.close_price:.4f}"),
                    ("实现盈亏", f"${closed.realized_pnl:.2f}"),
                    ("现金", f"${self.portfolio.state.cash:.2f}"),
                    ("链接", market_url(closed.slug)),
                ],
                note="break_even 已启用" if closed.exit_reason == "BREAK_EVEN_EXIT" else "",
            )

    def on_message(self, ws, message: str):
        try:
            data = json.loads(message)
        except Exception:
            return

        messages = data if isinstance(data, list) else [data]
        with self.lock:
            known_tokens = set(self.market_by_token.keys())
        self.last_ws_message_ts = time.time()

        for msg in messages:
            if not isinstance(msg, dict):
                continue
            token_id = str(msg.get("asset_id") or msg.get("token_id") or msg.get("market") or msg.get("assetId") or "")
            if not token_id or token_id not in known_tokens:
                continue

            bids = msg.get("bids")
            asks = msg.get("asks")
            if isinstance(bids, list) or isinstance(asks, list):
                self.books[token_id] = {"bids": bids or [], "asks": asks or []}
                bid, ask = best_bid_ask(self.books[token_id])
                mid = None
                if bid is not None and ask is not None:
                    mid = (bid + ask) / 2
                elif bid is not None:
                    mid = bid
                elif ask is not None:
                    mid = ask
                if mid is not None:
                    self.price_window[token_id].append((time.time(), mid))

            event_type = str(msg.get("event_type") or msg.get("type") or msg.get("event") or "").lower()
            size = to_float(msg.get("size") or msg.get("amount"))
            if ("trade" in event_type or "match" in event_type or event_type == "") and size is not None:
                self.volume_window[token_id].append((time.time(), size))

            market_id, _ = self.market_by_token[token_id]
            market = self.candidates.get(market_id)
            if market:
                self.process_market_tick(market)

    def on_error(self, ws, error):
        print(f"[{now_str()}] ws error: {error}", file=sys.stderr)

    def on_close(self, ws, code, msg):
        print(f"[{now_str()}] ws closed: code={code} msg={msg}")

    def on_open(self, ws):
        with self.lock:
            assets = list(self.market_by_token.keys())
        if not assets:
            print(f"[{now_str()}] ws open but no assets to subscribe")
            return
        self.last_ws_open_ts = time.time()
        ws.send(json.dumps({"assets_ids": assets, "type": "market"}))
        print(f"[{now_str()}] ws subscribed assets={len(assets)}")

    def run_ws_forever(self):
        while not STOP:
            try:
                ws = websocket.WebSocketApp(
                    WS_MARKET,
                    on_open=self.on_open,
                    on_message=self.on_message,
                    on_error=self.on_error,
                    on_close=self.on_close,
                )
                ws.run_forever(ping_interval=20, ping_timeout=10)
            except Exception as e:
                print(f"[{now_str()}] ws reconnect after error: {e}", file=sys.stderr)
            if not STOP:
                time.sleep(3)

    def poll_books_once(self):
        with self.lock:
            candidates = list(self.candidates.values())
        token_ids: List[str] = []
        for market in candidates:
            token_ids.extend([market.up_token_id, market.down_token_id])
        books = get_books_bulk(token_ids)
        for market in candidates:
            up_book = books.get(market.up_token_id)
            down_book = books.get(market.down_token_id)
            if up_book:
                self.update_book_from_snapshot(
                    market.up_token_id,
                    up_book,
                    synthetic_volume=calc_depth(up_book, levels=1),
                )
            if down_book:
                self.update_book_from_snapshot(
                    market.down_token_id,
                    down_book,
                    synthetic_volume=calc_depth(down_book, levels=1),
                )
            if up_book and down_book:
                self.process_market_tick(market)

    def poll_loop(self):
        while not STOP:
            try:
                self.poll_books_once()
                now_ts = time.time()
                if self.last_ws_message_ts == 0.0 or (now_ts - self.last_ws_message_ts) > (self.poll_interval * 2):
                    self.maybe_notify_ws_degraded()
            except Exception as e:
                print(f"[{now_str()}] poll error: {e}", file=sys.stderr)
            for _ in range(self.poll_interval):
                if STOP:
                    break
                time.sleep(1)


def rebuild_loop(engine: StrategyEngine, *, limit: int, max_markets: int, interval: int):
    while not STOP:
        try:
            candidates = build_market_universe(limit=limit, max_markets=max_markets)
            token_ids: List[str] = []
            for c in candidates:
                token_ids.extend([c.up_token_id, c.down_token_id])
            books = get_books_bulk(token_ids)
            engine.update_candidates(candidates)
            engine.books.update(books)
            engine.write_reports()
            print(f"[{now_str()}] rebuilt markets={len(candidates)} cash=${engine.portfolio.state.cash:.2f}")
        except Exception as e:
            print(f"[{now_str()}] rebuild error: {e}", file=sys.stderr)
        for _ in range(interval):
            if STOP:
                break
            time.sleep(1)


def parse_args():
    p = argparse.ArgumentParser(description="Polymarket crypto paper trader")
    p.add_argument("--env-file", type=str, default=ENV_PATH_DEFAULT)
    p.add_argument("--limit", type=int, default=env_int(("PAPER_LIMIT", "PM_LIMIT"), 500))
    p.add_argument("--max-markets", type=int, default=env_int(("PAPER_MAX_MARKETS", "PM_MAX_MARKETS"), 12))
    p.add_argument(
        "--risk-profile",
        choices=sorted(RISK_PROFILES.keys()),
        default=env_str(("PAPER_RISK_PROFILE", "PM_RISK_PROFILE"), "capital_preserve"),
    )
    p.add_argument("--paper-cash", type=float, default=env_float(("PAPER_CASH", "PM_PAPER_CASH"), 500.0))
    p.add_argument("--rebuild-interval", type=int, default=env_int(("PAPER_REBUILD_INTERVAL", "PM_REBUILD_INTERVAL"), 180))
    p.add_argument("--poll-interval", type=int, default=env_int(("PAPER_POLL_INTERVAL", "PM_POLL_INTERVAL"), 15))
    p.add_argument("--no-trade-notify-interval", type=int, default=env_int(("PAPER_NO_TRADE_NOTIFY_INTERVAL", "PM_NO_TRADE_NOTIFY_INTERVAL"), 300))
    p.add_argument("--state-out", type=str, default=env_str(("PAPER_STATE_OUT", "PM_STATE_OUT"), "paper_portfolio_state.json"))
    p.add_argument("--snapshot-out", type=str, default=env_str(("PAPER_SNAPSHOT_OUT", "PM_SNAPSHOT_OUT"), "paper_market_snapshot.json"))
    p.add_argument("--report-json-out", type=str, default=env_str(("PAPER_REPORT_JSON_OUT", "PM_REPORT_JSON_OUT"), "paper_report.json"))
    p.add_argument("--report-md-out", type=str, default=env_str(("PAPER_REPORT_MD_OUT", "PM_REPORT_MD_OUT"), "paper_report.md"))
    p.add_argument("--feishu-webhook", type=str, default=env_str("FEISHU_WEBHOOK", ""))
    p.add_argument("--report-only", action="store_true")
    return p.parse_args()


def main():
    preload_args = argparse.ArgumentParser(add_help=False)
    preload_args.add_argument("--env-file", type=str, default=ENV_PATH_DEFAULT)
    known_args, _ = preload_args.parse_known_args()
    load_env_file(known_args.env_file)

    args = parse_args()
    profile = RISK_PROFILES[args.risk_profile]
    webhook = args.feishu_webhook.strip() or os.getenv("FEISHU_WEBHOOK", "").strip()
    feishu = FeishuBot(webhook) if webhook else None
    portfolio = PaperPortfolio(initial_cash=args.paper_cash, state_path=args.state_out)
    if args.report_only:
        payload = write_report_files(portfolio, profile.name, args.report_json_out, args.report_md_out)
        print(
            f"report written json={args.report_json_out} md={args.report_md_out} "
            f"daily_pnl=${payload['daily_realized_pnl']:.2f} realized_pnl=${payload['realized_pnl']:.2f}"
        )
        return

    engine = StrategyEngine(
        profile=profile,
        portfolio=portfolio,
        feishu=feishu,
        snapshot_path=args.snapshot_out,
        report_json_path=args.report_json_out,
        report_md_path=args.report_md_out,
        poll_interval=args.poll_interval,
        no_trade_notify_interval=args.no_trade_notify_interval,
    )

    print(f"using profile={profile.name} cash=${portfolio.state.cash:.2f}")
    initial = build_market_universe(limit=args.limit, max_markets=args.max_markets)
    token_ids: List[str] = []
    for c in initial:
        token_ids.extend([c.up_token_id, c.down_token_id])
    engine.update_candidates(initial)
    engine.books.update(get_books_bulk(token_ids))
    engine.write_reports()
    print(f"initial markets={len(initial)} open_positions={len(portfolio.state.open_positions)}")
    engine.notify_startup()

    t = threading.Thread(
        target=rebuild_loop,
        kwargs={
            "engine": engine,
            "limit": args.limit,
            "max_markets": args.max_markets,
            "interval": args.rebuild_interval,
        },
        daemon=True,
    )
    t.start()

    p = threading.Thread(target=engine.poll_loop, daemon=True)
    p.start()

    engine.run_ws_forever()


if __name__ == "__main__":
    main()
