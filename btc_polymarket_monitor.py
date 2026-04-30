#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""
Polymarket BTC Up/Down 市场监控器
- 筛选所有比特币 "up or down" 市场
- 每 5 分钟 REST 轮询价格 → 飞书卡片推送
- 价格剧烈波动（±3%）时立即告警
- 记录历史价格，追踪 5 分钟变动率
"""

from __future__ import annotations

import json
import os
import signal
import sys
import time
from collections import defaultdict
from dataclasses import dataclass, asdict
from datetime import datetime
from typing import Any, Dict, List, Optional, Tuple
from zoneinfo import ZoneInfo

import requests

# ─── 常量 ───────────────────────────────────────────────
GAMMA_BASE     = "https://gamma-api.polymarket.com"
CLOB_BASE      = "https://clob.polymarket.com"
TIMEOUT        = 20
POLL_INTERVAL  = 300          # 每 5 分钟推送一次
ALERT_THRESHOLD = 0.03        # 价格变动 ±3% 立即告警
HISTORY_MAX    = 60           # 最多保留 N 条价格记录
BEIJING_TZ     = ZoneInfo("Asia/Shanghai")
LOCAL_FMT      = "%Y-%m-%d %H:%M:%S"
STOP           = False

SESSION = requests.Session()
SESSION.headers.update({
    "User-Agent": (
        "Mozilla/5.0 (Macintosh; Intel Mac OS X 10_15_7) "
        "AppleWebKit/537.36 (KHTML, like Gecko) "
        "Chrome/135.0.0.0 Safari/537.36"
    ),
    "Accept": "application/json",
})


# ─── 工具函数 ───────────────────────────────────────────
def now_local() -> datetime:
    return datetime.now(BEIJING_TZ)


def now_str() -> str:
    return now_local().strftime(LOCAL_FMT)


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
                key, value = key.strip(), value.strip()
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
    for name in ((names,) if isinstance(names, str) else names):
        v = os.getenv(name)
        if v not in (None, ""):
            return v
    return default


def env_int(names: str | Tuple[str, ...], default: int) -> int:
    for name in ((names,) if isinstance(names, str) else names):
        v = os.getenv(name)
        if v in (None, ""):
            continue
        try:
            return int(v)
        except Exception:
            continue
    return default


def safe_get(url: str, params: Optional[Dict[str, Any]] = None,
             method: str = "GET", json_body: Any = None) -> Any:
    if method == "GET":
        resp = SESSION.get(url, params=params, timeout=TIMEOUT)
    else:
        resp = SESSION.post(url, json=json_body, timeout=TIMEOUT)
    resp.raise_for_status()
    return resp.json()


def to_float(v: Any, default: Optional[float] = None) -> Optional[float]:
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


def handle_signal(signum, frame):
    global STOP
    STOP = True


signal.signal(signal.SIGINT, handle_signal)
signal.signal(signal.SIGTERM, handle_signal)


# ─── 数据模型 ───────────────────────────────────────────
@dataclass
class BTCMarket:
    market_id: str
    question: str
    slug: str
    end_date: str
    up_token_id: str
    down_token_id: str
    up_price: float       # Gamma API 价格（概率）
    down_price: float     # Gamma API 价格
    spread: float
    liquidity: float
    volume_24h: float
    market_url: str

    # CLOB 实时价格
    clob_up_bid: float = 0.0
    clob_up_ask: float = 0.0
    clob_down_bid: float = 0.0
    clob_down_ask: float = 0.0

    # 价格历史 [(timestamp_str, up_mid, down_mid)]
    price_history: List[Tuple[str, float, float]] = None

    def __post_init__(self):
        if self.price_history is None:
            self.price_history = []

    @property
    def up_mid(self) -> float:
        if self.clob_up_ask > 0:
            return (self.clob_up_bid + self.clob_up_ask) / 2 if self.clob_up_bid > 0 else self.clob_up_ask
        return self.up_price

    @property
    def down_mid(self) -> float:
        if self.clob_down_ask > 0:
            return (self.clob_down_bid + self.clob_down_ask) / 2 if self.clob_down_bid > 0 else self.clob_down_ask
        return self.down_price

    def snapshot(self) -> Tuple[float, float]:
        """返回当前中间价快照"""
        return self.up_mid, self.down_mid

    def push_history(self, ts: str, up: float, down: float):
        self.price_history.append((ts, up, down))
        if len(self.price_history) > HISTORY_MAX:
            self.price_history = self.price_history[-HISTORY_MAX:]

    def calc_change_pct(self) -> Tuple[float, float]:
        """计算相对于上一条历史记录的变动百分比"""
        if len(self.price_history) < 2:
            return 0.0, 0.0
        oldest = self.price_history[-2]
        newest = self.price_history[-1]
        up_ch = (newest[1] - oldest[1]) / max(oldest[1], 0.001)
        down_ch = (newest[2] - oldest[2]) / max(oldest[2], 0.001)
        return up_ch, down_ch


# ─── 飞书通知 ───────────────────────────────────────────
class FeishuBot:
    def __init__(self, webhook: str, timeout: int = 10):
        self.webhook = webhook
        self.timeout = timeout
        self.session = requests.Session()

    def _field(self, key: str, val: str) -> Dict[str, str]:
        return {"tag": "lark_md", "content": f"**{key}**\n{val}"}

    def _short(self, key: str, val: str) -> bool:
        return len(key) <= 12 and len(val) <= 40 and "\n" not in val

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
            has2 = i + 1 < len(fields)
            if has2 and self._short(k1, v1) and self._short(fields[i + 1][0], fields[i + 1][1]):
                k2, v2 = fields[i + 1]
                card["elements"].append({
                    "tag": "div",
                    "fields": [
                        {"is_short": True, "text": self._field(k1, v1)},
                        {"is_short": True, "text": self._field(k2, v2)},
                    ],
                })
                i += 2
                continue
            card["elements"].append({
                "tag": "div",
                "fields": [{"is_short": False, "text": self._field(k1, v1)}],
            })
            i += 1

        if note:
            card["elements"].append({"tag": "div", "text": {"tag": "lark_md", "content": f"> {note}"}})

        card["elements"].append({
            "tag": "note",
            "elements": [{"tag": "plain_text", "content": f"⏰ {now_str()}"}],
        })

        try:
            r = self.session.post(self.webhook, json={"msg_type": "interactive", "card": card}, timeout=self.timeout)
            r.raise_for_status()
            return r.json().get("code", 0) == 0
        except Exception as e:
            print(f"[Feishu] 发送失败: {e}")
            return False


# ─── Polymarket API ─────────────────────────────────────
def is_btc_up_down(market: Dict[str, Any]) -> bool:
    q = str(market.get("question") or market.get("title") or "").lower()
    return "up or down" in q and ("bitcoin" in q or "btc" in q)


def list_markets(limit_n: int = 200) -> List[Dict[str, Any]]:
    data = safe_get(
        f"{GAMMA_BASE}/markets",
        params={"active": "true", "closed": "false",
                "limit": limit_n, "order": "volume24hr", "ascending": "false"},
    )
    if not isinstance(data, list):
        try:
            data = safe_get(
                f"{GAMMA_BASE}/markets/keyset",
                params={"active": "true", "closed": "false", "limit": min(limit_n, 200)},
            )
            if isinstance(data, dict) and isinstance(data.get("markets"), list):
                return data["markets"]
        except requests.HTTPError:
            pass
        raise RuntimeError(f"Unexpected /markets response: {type(data)}")
    return data


def resolve_tokens(market: Dict[str, Any]) -> Tuple[Optional[str], Optional[str]]:
    tokens = parse_json_maybe(market.get("tokens") or [])
    if isinstance(tokens, list) and tokens and isinstance(tokens[0], dict):
        up = down = None
        for item in tokens:
            name = str(item.get("outcome") or item.get("name") or "").strip().lower()
            tid = item.get("token_id") or item.get("tokenId") or item.get("id")
            if not tid:
                continue
            if name == "up":
                up = str(tid)
            elif name == "down":
                down = str(tid)
        if up and down:
            return up, down

    outcomes = parse_json_maybe(market.get("outcomes") or [])
    clob = parse_json_maybe(market.get("clobTokenIds") or [])
    if isinstance(outcomes, list) and isinstance(clob, list) and len(outcomes) == len(clob):
        up = down = None
        for outcome, token_id in zip(outcomes, clob):
            if not token_id:
                continue
            name = str(outcome).strip().lower()
            if name == "up":
                up = str(token_id)
            elif name == "down":
                down = str(token_id)
        if up and down:
            return up, down
    return None, None


def resolve_prices(market: Dict[str, Any]) -> Tuple[Optional[float], Optional[float]]:
    outcomes = parse_json_maybe(market.get("outcomes") or [])
    prices = parse_json_maybe(market.get("outcomePrices") or [])
    if not (isinstance(outcomes, list) and isinstance(prices, list)
            and len(outcomes) == len(prices)):
        return None, None
    up = down = None
    for outcome, price in zip(outcomes, prices):
        name = str(outcome).strip().lower()
        p = to_float(price)
        if p is None:
            continue
        if name == "up":
            up = p
        elif name == "down":
            down = p
    return up, down


def get_books_bulk(token_ids: List[str]) -> Dict[str, Dict[str, Any]]:
    if not token_ids:
        return {}
    uniq = list(dict.fromkeys(token_ids))
    try:
        data = safe_get(f"{CLOB_BASE}/books", method="POST",
                        json_body=[{"token_id": tid} for tid in uniq])
    except Exception:
        return {}
    result: Dict[str, Dict[str, Any]] = {}
    if isinstance(data, list):
        for book in data:
            tid = str(book.get("asset_id") or book.get("market") or book.get("token_id") or "")
            if tid:
                result[tid] = book
    elif isinstance(data, dict) and isinstance(data.get("books"), list):
        for book in data["books"]:
            tid = str(book.get("asset_id") or book.get("market") or book.get("token_id") or "")
            if tid:
                result[tid] = book
    return result


def best_bid_ask(book: Dict[str, Any]) -> Tuple[Optional[float], Optional[float]]:
    bids, asks = book.get("bids") or [], book.get("asks") or []
    bid = to_float(bids[0].get("price")) if bids else None
    ask = to_float(asks[0].get("price")) if asks else None
    return bid, ask


# ─── 核心监控类 ─────────────────────────────────────────
class BTCMonitor:
    def __init__(
        self,
        feishu: Optional[FeishuBot],
        snapshot_path: str,
        poll_interval: int = POLL_INTERVAL,
    ):
        self.feishu = feishu
        self.snapshot_path = snapshot_path
        self.poll_interval = poll_interval
        self.markets: Dict[str, BTCMarket] = {}
        self.push_count = 0
        self.last_push_ts = 0.0
        self.last_snapshot_ts = 0.0
        self.alert_cooldown: Dict[str, float] = {}  # market_id → last alert ts

    # ── 数据加载 ────────────────────────────────────────
    def load_markets(self) -> int:
        try:
            raw = list_markets(200)
            new_markets: Dict[str, BTCMarket] = {}

            for m_raw in raw:
                if not m_raw.get("enableOrderBook", False):
                    continue
                if not is_btc_up_down(m_raw):
                    continue

                up_tid, down_tid = resolve_tokens(m_raw)
                up_p, down_p = resolve_prices(m_raw)
                if not all([up_tid, down_tid, up_p, down_p]):
                    continue

                mid = str(m_raw.get("id") or "")
                slug = str(m_raw.get("slug") or "")

                # 保留已有历史
                existing = self.markets.get(mid)

                market = BTCMarket(
                    market_id=mid,
                    question=str(m_raw.get("question") or m_raw.get("title") or ""),
                    slug=slug,
                    end_date=str(m_raw.get("endDate") or ""),
                    up_token_id=up_tid,
                    down_token_id=down_tid,
                    up_price=float(up_p),
                    down_price=float(down_p),
                    spread=abs(float(up_p) - float(down_p)),
                    liquidity=to_float(m_raw.get("liquidity"), 0.0) or 0.0,
                    volume_24h=to_float(m_raw.get("volume24hr"), 0.0) or 0.0,
                    market_url=f"https://polymarket.com/event/{slug}" if slug else "-",
                    price_history=existing.price_history if existing else [],
                )
                new_markets[mid] = market

            self.markets = new_markets
            self._save_snapshot()
            return len(new_markets)
        except Exception as e:
            print(f"[Monitor] 加载市场失败: {e}")
            return 0

    def _save_snapshot(self):
        with open(self.snapshot_path, "w", encoding="utf-8") as f:
            json.dump([{
                **asdict(m),
                "price_history": m.price_history,
            } for m in self.markets.values()], f, ensure_ascii=False, indent=2)

    # ── 价格更新 ────────────────────────────────────────
    def refresh_prices(self):
        """REST 轮询 CLOB 订单簿，更新实时价格"""
        if not self.markets:
            return

        token_ids = []
        for m in self.markets.values():
            token_ids.extend([m.up_token_id, m.down_token_id])

        books = get_books_bulk(token_ids)
        ts = now_str()

        for m in self.markets.values():
            up_book = books.get(m.up_token_id, {})
            down_book = books.get(m.down_token_id, {})

            up_bid, up_ask = best_bid_ask(up_book)
            down_bid, down_ask = best_bid_ask(down_book)

            if up_bid is not None and up_ask is not None:
                m.clob_up_bid, m.clob_up_ask = up_bid, up_ask
            if down_bid is not None and down_ask is not None:
                m.clob_down_bid, m.clob_down_ask = down_bid, down_ask

            # 记录中间价到历史
            m.push_history(ts, m.up_mid, m.down_mid)

        self._save_snapshot()

    # ── 告警检测 ───────────────────────────────────────
    def _should_alert(self, m: BTCMarket) -> Optional[str]:
        if len(m.price_history) < 2:
            return None

        key = m.market_id
        now = time.time()
        if key in self.alert_cooldown and (now - self.alert_cooldown[key]) < 600:
            return None  # 10 分钟冷却期

        up_ch, down_ch = m.calc_change_pct()

        if abs(up_ch) >= ALERT_THRESHOLD:
            direction = "暴涨 📈" if up_ch > 0 else "暴跌 📉"
            self.alert_cooldown[key] = now
            pct = abs(up_ch) * 100
            return f"BTC {direction} {pct:.1f}%\n市场: {m.question[:50]}\n当前: ↑{m.up_mid:.1%} ↓{m.down_mid:.1%}"

        if abs(down_ch) >= ALERT_THRESHOLD:
            direction = "暴涨 📈" if down_ch > 0 else "暴跌 📉"
            self.alert_cooldown[key] = now
            pct = abs(down_ch) * 100
            return f"BTC {direction} {pct:.1f}%\n市场: {m.question[:50]}\n当前: ↑{m.up_mid:.1%} ↓{m.down_mid:.1%}"

        return None

    # ── 推送 ────────────────────────────────────────────
    def _fmt_vol(self, vol: float) -> str:
        if vol >= 1_000_000:
            return f"${vol/1_000_000:.1f}M"
        if vol >= 1_000:
            return f"${vol/1_000:.0f}K"
        return f"${vol:.0f}"

    def push_alert(self, m: BTCMarket, reason: str):
        self.feishu and self.feishu.send_card(
            "🚨 BTC 剧烈波动告警",
            [("⚠️ 告警内容", reason)],
            note="概率在短时间变动超过 3%，请关注！",
            color="orange"
        )
        print(f"[Alert] {reason}")

    def push_periodic_report(self):
        if not self.markets:
            return

        self.push_count += 1
        markets = list(self.markets.values())
        markets.sort(key=lambda x: x.volume_24h, reverse=True)

        fields: List[Tuple[str, str]] = []

        for m in markets[:8]:
            up_ch, down_ch = m.calc_change_pct()

            change_bits = []
            if abs(up_ch) >= 0.005:
                change_bits.append(f"↑{up_ch*100:+.1f}%")
            if abs(down_ch) >= 0.005:
                change_bits.append(f"↓{down_ch*100:+.1f}%")
            change_str = " | ".join(change_bits) if change_bits else ""

            spread_pct = m.spread * 100
            fields.append((
                f"📊 {m.question[:38]}...",
                f"↑{m.up_mid:.1%} ↓{m.down_mid:.1%}\n"
                f"价差 {spread_pct:.1f}pp | 24h {self._fmt_vol(m.volume_24h)}"
                + (f"\n5m {change_str}" if change_str else "")
            ))

        total_vol = sum(m.volume_24h for m in markets)
        total_liq = sum(m.liquidity for m in markets)

        fields.append((
            "📈 统计",
            f"监控 {len(markets)} 个市场 | "
            f"总成交量 {self._fmt_vol(total_vol)} | "
            f"总流动性 {self._fmt_vol(total_liq)}"
        ))

        # 汇总概率
        if len(markets) >= 2:
            avg_up = sum(m.up_mid for m in markets) / len(markets)
            fields.append((
                "🎯 市场共识",
                f"平均 BTC 上涨概率: {avg_up:.1%}"
            ))

        title = f"₿ Bitcoin 涨跌监控 #{self.push_count}"
        note = ("💡 价格为 Polymarket 概率 | "
                "↑ = 上涨概率 | ↓ = 下跌概率 | "
                "5m = 本轮轮询间隔变动")
        color = "blue"

        ok = self.feishu and self.feishu.send_card(title, fields, note, color)
        print(f"[{now_str()}] 推送 {'✅ 成功' if ok else '❌ 失败'} | "
              f"监控 {len(markets)} 个市场")

    # ── 主循环 ──────────────────────────────────────────
    def run(self):
        print(f"[{now_str()}] BTC Polymarket 监控启动 (轮询模式)")

        # 初始加载
        count = self.load_markets()
        print(f"[{now_str()}] 加载了 {count} 个 BTC 市场")
        self.last_push_ts = time.time()
        self.last_snapshot_ts = time.time()

        if not self.feishu:
            print("⚠️ 未配置 FEISHU_WEBHOOK，将只输出到终端")

        while not STOP:
            try:
                now = time.time()

                # 每轮询间隔：刷新市场列表 + 价格
                if now - self.last_snapshot_ts >= self.poll_interval:
                    self.load_markets()
                    self.last_snapshot_ts = now

                # 立即获取最新价格
                self.refresh_prices()

                # 检查紧急告警
                for m in self.markets.values():
                    reason = self._should_alert(m)
                    if reason:
                        self.push_alert(m, reason)

                # 推送定期报告
                if now - self.last_push_ts >= self.poll_interval:
                    self.push_periodic_report()
                    self.last_push_ts = now

                # 睡眠（避免过于频繁）
                time.sleep(30)

            except Exception as e:
                print(f"[Monitor] 主循环异常: {e}")
                time.sleep(10)

        print(f"[{now_str()}] 监控已停止")


# ─── 入口 ───────────────────────────────────────────────
def main():
    script_dir = os.path.dirname(os.path.abspath(__file__))
    for p in [script_dir, os.path.dirname(script_dir)]:
        env_path = os.path.join(p, ".env")
        if os.path.exists(env_path):
            load_env_file(env_path)
            break

    webhook = env_str("FEISHU_WEBHOOK", "")
    feishu = FeishuBot(webhook) if webhook else None

    poll_interval = env_int(["BTC_POLL_INTERVAL", "PAPER_POLL_INTERVAL"], POLL_INTERVAL)
    snapshot_path = os.path.join(script_dir, env_str(
        "BTC_SNAPSHOT_OUT", "btc_polymarket_snapshot.json"))

    monitor = BTCMonitor(
        feishu=feishu,
        snapshot_path=snapshot_path,
        poll_interval=poll_interval,
    )

    monitor.run()


if __name__ == "__main__":
    main()
