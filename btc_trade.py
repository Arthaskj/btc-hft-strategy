#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""
BTC 实时交易脚本 (轮询模式)
每分钟判断一次，虚拟交易执行，每日汇总报告推飞书
"""

import json
import math
import os
import sys
import time
import threading
from dataclasses import dataclass, field, asdict
from datetime import datetime, timedelta
from typing import Dict, List, Optional

try:
    import btc_hft_trader as trader
    FROM_MAIN = True
except ImportError:
    FROM_MAIN = False

# ── 改进: 飞书格式化器 (src.formatter) ─────────────────────
try:
    sys.path.insert(0, SCRIPT_DIR)
    from src.formatter import FeishuFormatter, PnlVerifier
    _FORMATTER = FeishuFormatter()
except Exception:
    _FORMATTER = None

# ── 配置文件路径 ─────────────────────────────────────────
SCRIPT_DIR = os.path.dirname(os.path.abspath(__file__))
STATE_DIR = os.path.join(SCRIPT_DIR, "state")
os.makedirs(STATE_DIR, exist_ok=True)

STATE_FILE = os.path.join(STATE_DIR, "trade_state.json")
PARAMS_FILE = os.path.join(STATE_DIR, "best_params.json")
DAILY_REPORT_DIR = os.path.join(SCRIPT_DIR, "daily_reports")
os.makedirs(DAILY_REPORT_DIR, exist_ok=True)

# 飞书 Webhook (从环境变量或配置文件读取)
# 飞书 Webhook
def _load_feishu_webhook() -> str:
    """尝试从多个来源加载飞书 webhook"""
    # 1. 环境变量 FEISHU_WEBHOOK (不带_URL后缀)
    webhook = os.environ.get("FEISHU_WEBHOOK", "")
    if webhook and webhook != "https://open.feishu.cn/open-apis/bot/v2/hook/xxx":
        return webhook
    # 2. config.json
    cfg_path = os.path.join(SCRIPT_DIR, "config.json")
    if os.path.exists(cfg_path):
        try:
            with open(cfg_path) as f:
                cfg = json.load(f)
            wh = cfg.get("FEISHU_WEBHOOK", "")
            if wh:
                return wh
        except:
            pass
    # 3. .env
    env_path = os.path.join(SCRIPT_DIR, ".env")
    if os.path.exists(env_path):
        try:
            with open(env_path) as f:
                for line in f:
                    if line.startswith("FEISHU_WEBHOOK="):
                        return line.split("=", 1)[1].strip()
        except:
            pass
    return "https://open.feishu.cn/open-apis/bot/v2/hook/xxx"

FEISHU_WEBHOOK = _load_feishu_webhook()
print(f"[飞书] Webhook: {FEISHU_WEBHOOK[:50]}...")


def select_best_pm_market(markets: List, current_btc_price: float) -> Optional[object]:
    """
    从 Polymarket BTC 市场列表中，选择最佳短期市场用于信号。

    ⚠️ 重要教训（2026-04-23）：
    - "Will Bitcoin reach $80k in April?" 是月度目标市场，不是短期动量信号
    - 月度市场概率变化极慢，无法反映小时级价格变动
    - 应该选 24小时内 到期/结算 的短期市场
    - 如果没有短期市场 → 暂时不用 PM 信号，避免误导

    策略：
    1. 优先选当日/明日到期、概率在 20%~80% 之间的市场
    2. 过滤掉价格门槛已明显满足或已失效的市场（Up≈1.0 或 ≈0.0）
    3. 选概率最接近 50%（信息量最大）的
    4. 如果没有短期市场，选概率最均衡的长期市场作备用
    """
    if not markets:
        return None

    today = datetime.now().strftime("%Y-%m-%d")[:10]
    now = datetime.now()
    candidates = []

    for m in markets:
        up = m.up_price
        # 过滤概率已被决定的市场（信息量为零）
        if up > 0.98 or up < 0.02:
            continue

        end = m.end_date[:10] if m.end_date else ""
        question = m.question.lower()

        # ── 价格门槛过滤 ──────────────────────────────────
        price_threshold = None
        for kw in ["\$80,000", "\$80k", "80,000", "80k"]:
            if kw.replace("\\$", "") in question.replace("\\$", "").replace(",", ""):
                try:
                    price_threshold = 80_000
                except:
                    pass
        for kw in ["\$90,000", "\$90k", "90,000", "90k"]:
            if kw.replace("\\$", "") in question.replace("\\$", "").replace(",", ""):
                try:
                    price_threshold = 90_000
                except:
                    pass
        for kw in ["\$85,000", "\$85k", "85,000", "85k"]:
            if kw.replace("\\$", "") in question.replace("\\$", "").replace(",", ""):
                try:
                    price_threshold = 85_000
                except:
                    pass
        for kw in ["\$82,000", "\$82k", "82,000", "82k"]:
            if kw.replace("\\$", "") in question.replace("\\$", "").replace(",", ""):
                try:
                    price_threshold = 82_000
                except:
                    pass
        for kw in ["\$84,000", "\$84k", "84,000", "84k"]:
            if kw.replace("\\$", "") in question.replace("\\$", "").replace(",", ""):
                try:
                    price_threshold = 84_000
                except:
                    pass

        # ── 判断是否短期市场 ──────────────────────────────
        # 当日或次日到期视为"短期"，能反映即时情绪
        # len(end) >= 10 过滤只有时间无日期的异常数据（如 '20:05'）
        is_same_day = (len(end) >= 10 and end == today)
        is_next_day = (len(end) >= 10 and end == (now + timedelta(days=1)).strftime("%Y-%m-%d")[:10])
        is_short_term = is_same_day or is_next_day

        info_score = 1 - abs(up - 0.5) * 2  # 0.5时最高=1，0或1时=0

        candidates.append({
            "market": m,
            "end_date": end,
            "is_short_term": is_short_term,
            "is_same_day": is_same_day,
            "is_next_day": is_next_day,
            "is_monthly": not is_short_term,
            "info_score": info_score,
            "up": up,
            "threshold": price_threshold,
        })

    if not candidates:
        return None

    # ── 优先：真正的短期当日市场 + 概率均衡 ──────────────────
    short_same_day = [c for c in candidates if c["is_same_day"] and 0.20 <= c["up"] <= 0.80]
    if short_same_day:
        short_same_day.sort(key=lambda x: -x["info_score"])
        chosen = short_same_day[0]["market"]
        chosen._pm_type = "short"
        print(f"  [PM] 选中当日到期市场: {chosen.question[:45]}")
        return chosen

    short_next_day = [c for c in candidates if c["is_next_day"] and 0.20 <= c["up"] <= 0.80]
    if short_next_day:
        short_next_day.sort(key=lambda x: -x["info_score"])
        chosen = short_next_day[0]["market"]
        chosen._pm_type = "short"
        print(f"  [PM] 选中次日到期市场: {chosen.question[:45]}")
        return chosen

    # ── 月度市场：权重低、阈值高、参考为主 ───────────────────
    # 月度市场概率常在极端值，5%~95%都有参考价值
    monthly = [c for c in candidates if not c["is_short_term"] and 0.05 <= c["up"] <= 0.95]
    if monthly:
        monthly.sort(key=lambda x: -x["info_score"])
        chosen = monthly[0]["market"]
        chosen._pm_type = "monthly"
        days_left = (datetime.strptime(chosen.end_date[:10], "%Y-%m-%d") - datetime.now()).days + 1
        print(f"  [PM] 选用月度市场（{days_left}天后到期）: {chosen.question[:45]}")
        return chosen

    # 无任何可用市场 → 调用方处理
    return None


def select_best_sports_market(markets: List, prev_prob: float = None) -> Optional[object]:
    """
    从 Polymarket 体育市场列表中，选择最佳市场用于信号。

    体育市场策略：
    - 选赛前 1-48 小时内到期的市场（情绪聚集窗口）
    - 概率在 20%~80% 之间（信息量最大）
    - 如果有历史概率，比较变化率（概率突变 = 新信息）
    - 优先选概率变化大的市场
    """
    if not markets:
        return None

    now = datetime.now()
    candidates = []

    for m in markets:
        up = m.up_price
        # 过滤极端概率
        if up > 0.82 or up < 0.18:
            continue

        end = m.end_date[:10] if m.end_date else ""
        if len(end) < 10:
            continue

        try:
            end_dt = datetime.strptime(end, "%Y-%m-%d")
            hours_to_event = (end_dt - now).total_seconds() / 3600
        except Exception:
            continue

        # 距开赛 0.5h~72h 之间（赛前30分钟到3天内，过滤已结束/太远的）
        if hours_to_event < 0.5 or hours_to_event > 168:
            continue

        # 信息量评分：越接近 50% 信息量越大
        info_score = 1 - abs(up - 0.5) * 2

        # 概率变化评分（如果有历史数据）
        change_score = 0.0
        if prev_prob is not None:
            change = abs(up - prev_prob)
            change_score = min(change * 10, 1.0)  # 0~1，变化越大分数越高

        # 赛前 24 小时内加分（最强信号窗口）
        urgency_score = 1.0 if hours_to_event <= 24 else 0.5

        candidates.append({
            "market": m,
            "hours_to_event": hours_to_event,
            "info_score": info_score,
            "change_score": change_score,
            "urgency_score": urgency_score,
            "up": up,
        })

    if not candidates:
        return None

    # 综合评分：信息量 × 0.4 + 变化率 × 0.3 + 紧迫度 × 0.3
    for c in candidates:
        c["total_score"] = c["info_score"] * 0.4 + c["change_score"] * 0.3 + c["urgency_score"] * 0.3

    candidates.sort(key=lambda x: -x["total_score"])
    chosen = candidates[0]["market"]
    chosen._pm_type = "sports"
    chosen._hours_left = candidates[0]["hours_to_event"]
    print(f"  [PM] 选中体育市场: {chosen.question[:45]}")
    print(f"  概率: {chosen.up:.1%} | 距开赛: {candidates[0]['hours_to_event']:.1f}h | 评分: {candidates[0]['total_score']:.2f}")
    return chosen


def generate_sports_signal(sports_up_prob: float,
                           hours_to_event: float,
                           prev_prob: float = None,
                           params: Dict = None) -> str:
    """
    体育市场专用信号生成。

    逻辑：
    - 赛前 1-6 小时：概率 > 50% → 做多（市场共识）
    - 赛前 6-24 小时：需要概率 > 55% 才做多
    - 概率突变（+5%）：市场接收到新信息，顺势跟
    - 概率 > 70% 且开赛在即：强信号

    返回: 'long' / 'short' / 'neutral'
    """
    if params is None:
        params = {}

    score = 0.0
    i = -1

    # 概率偏离 50% 的程度（信息量）
    prob_diff = sports_up_prob - 0.5  # -0.5 ~ +0.5

    # 基础信号：概率 > 50% 做多，< 50% 做空
    if sports_up_prob >= 0.55:
        score += 0.30
    elif sports_up_prob <= 0.45:
        score -= 0.30

    # 赛前紧迫度加权
    if hours_to_event <= 6:
        # 赛前 6 小时内：市场情绪最强，直接按概率方向
        if sports_up_prob >= 0.60:
            score += 0.35
        elif sports_up_prob <= 0.40:
            score -= 0.35
    elif hours_to_event <= 24:
        # 赛前 24 小时：中等强度
        if sports_up_prob >= 0.58:
            score += 0.20
        elif sports_up_prob <= 0.42:
            score -= 0.20
    else:
        # 24 小时以外：参考为主，轻仓
        if sports_up_prob >= 0.65:
            score += 0.10
        elif sports_up_prob <= 0.35:
            score -= 0.10

    # 概率突变检测（新信息注入）
    if prev_prob is not None:
        change = sports_up_prob - prev_prob
        if change >= 0.05:
            score += 0.25  # 大幅上涨 → 做多信号
        elif change <= -0.05:
            score -= 0.25  # 大幅下跌 → 做空信号

    # 阈值判决
    if score >= 0.40:
        return "long"
    elif score <= -0.40:
        return "short"
    return "neutral"


# ═══════════════════════════════════════════════════════════
# 数据结构
# ═══════════════════════════════════════════════════════════

@dataclass
class Position:
    """持仓"""
    direction: str          # "long" / "short"
    entry_price: float
    entry_time: str        # "%Y-%m-%d %H:%M"（完整时间戳，避免日期错配）
    size: float            # 数量 (BTC)
    stop_loss: float       # 触发价格
    take_profit: float     # 触发价格
    reason: str            # "signal" / "manual"


@dataclass
class TradeRecord:
    """成交记录"""
    ts: str
    date: str
    direction: str
    entry_price: float
    exit_price: float
    pnl_pct: float
    pnl_usdt: float
    reason: str            # 止损/止盈/收盘/信号反转
    holding_min: float


@dataclass
class DailyReport:
    """每日报告"""
    date: str
    trades: List[TradeRecord] = field(default_factory=list)
    total_pnl_pct: float = 0.0
    total_pnl_usdt: float = 0.0
    win_count: int = 0
    loss_count: int = 0
    win_rate: float = 0.0
    sharpe_ratio: float = 0.0
    initial_balance: float = 10000.0
    final_balance: float = 10000.0


# ═══════════════════════════════════════════════════════════
# 技术指标计算 (纯 NumPy)
# ═══════════════════════════════════════════════════════════

def calc_ema(prices: List[float], period: int) -> List[float]:
    alpha = 2.0 / (period + 1)
    ema = [prices[0]]
    for p in prices[1:]:
        ema.append(alpha * p + (1 - alpha) * ema[-1])
    return ema


def calc_macd_np(closes: List[float],
                 fast: int = 12, slow: int = 26, signal: int = 9
                 ) -> tuple:
    """返回 (macd_line, signal_line, hist) 列表"""
    import numpy as np
    arr = np.array(closes)
    ema_fast = np.array(calc_ema(closes, fast))
    ema_slow = np.array(calc_ema(closes, slow))
    macd_line = ema_fast - ema_slow
    sig = calc_ema(list(macd_line), signal)
    hist = list(macd_line - np.array(sig))
    return list(macd_line), sig, hist


def calc_rsi(prices: List[float], period: int = 14) -> List[float]:
    deltas = []
    for i in range(1, len(prices)):
        deltas.append(prices[i] - prices[i-1])
    gains = [max(d, 0) for d in deltas]
    losses = [abs(min(d, 0)) for d in deltas]

    avg_gains = [sum(gains[:period]) / period]
    avg_losses = [sum(losses[:period]) / period]

    for i in range(period, len(deltas)):
        avg_gains.append((avg_gains[-1] * (period - 1) + gains[i]) / period)
        avg_losses.append((avg_losses[-1] * (period - 1) + losses[i]) / period)

    rsi = []
    for ag, al in zip(avg_gains, avg_losses):
        if al == 0:
            rsi.append(100.0)
        else:
            rs = ag / al
            rsi.append(100 - (100 / (1 + rs)))
    return [50.0] * period + rsi


def calc_bollinger(closes: List[float], period: int = 20,
                   num_std: float = 2.0
                   ) -> tuple:
    """返回 (upper, mid, lower) 列表"""
    mid = calc_ema(closes, period)
    upper, lower = [], []
    for i in range(len(closes)):
        if i < period - 1:
            upper.append(mid[i])
            lower.append(mid[i])
        else:
            window = closes[i - period + 1:i + 1]
            std = math.sqrt(sum((p - mid[i]) ** 2 for p in window) / period)
            upper.append(mid[i] + num_std * std)
            lower.append(mid[i] - num_std * std)
    return upper, mid, lower


# ═══════════════════════════════════════════════════════════
# 信号生成
# ═══════════════════════════════════════════════════════════

def generate_signal(pm_up_prob: float,
                    closes: List[float], macd_hist: List[float],
                    rsi: List[float], bb_upper: List[float],
                    bb_lower: List[float], bb_mid: List[float],
                    params: Dict,
                    has_pm_signal: bool = True,
                    pm_type: str = None) -> str:
    """
    pm_type: 'short' | 'monthly' | None
    - short:   当日/次日到期市场，权重正常 0.15，阈值正常
    - monthly: 月度市场，权重降低至 0.05，阈值提高，趋势确认才用
    """
    """
    返回 'long' / 'short' / 'neutral'

    改进（2026-04-23）：
    - PM 权重大幅降低：0.5 → 0.15（月度市场不靠谱）
    - 信号阈值大幅提高：0.3 → 0.50（减少频繁开仓）
    - 增加 PM 信号有效性标记（无有效 PM 市场时退化为纯技术指标）
    """
    i = -1  # 最新值

    score = 0.0
    pm_th = params.get("pm_threshold", 0.52)
    pm_w = params.get("pm_weight", 0.15)  # 默认/短期

    # Polymarket 信号
    if has_pm_signal and pm_type in ("short", "monthly"):
        if pm_type == "monthly":
            # 月度市场：权重大幅降低，阈值提高（概率偏离50%很多才用）
            monthly_th = 0.58  # 需要更明确的信号
            monthly_w = 0.05  # 只作微调
            if pm_up_prob >= monthly_th:
                score += monthly_w
            elif pm_up_prob <= (1 - monthly_th):
                score -= monthly_w
            # 月度市场同时要求 MACD 趋势确认
            macd_confirm = macd_hist[i] * macd_hist[i-1] > 0 if len(macd_hist) >= 2 else False
            if not macd_confirm:
                # MACD 方向不确认，月度 PM 信号失效
                has_pm_signal = False
        else:
            # 短期市场：正常逻辑
            if pm_up_prob >= pm_th:
                score += pm_w
            elif pm_up_prob <= (1 - pm_th):
                score -= pm_w
    elif has_pm_signal:
        # 无 pm_type，保守处理
        pass
    # else: 无有效 PM 市场，纯技术指标决策

    # MACD 交叉（动量指标，最可靠）
    macd_w = params.get("macd_weight", 0.20)
    macd_th = params.get("macd_threshold", 0.0)
    if len(macd_hist) >= 2:
        # 金叉：hist 从负转正
        if macd_hist[i] > macd_th and macd_hist[i-1] <= macd_th:
            score += macd_w
        # 死叉：hist 从正转负
        elif macd_hist[i] < -macd_th and macd_hist[i-1] >= -macd_th:
            score -= macd_w

    # RSI（超买超卖，有反转预期）
    rsi_w = params.get("rsi_weight", 0.10)  # 降低权重
    rsi_buy = params.get("rsi_buy", 30)
    rsi_sell = params.get("rsi_sell", 70)
    if rsi[i] <= rsi_buy:
        score += rsi_w
    elif rsi[i] >= rsi_sell:
        score -= rsi_w

    # 布林带（震盪指标，配合其他信号使用）
    bb_w = params.get("bb_weight", 0.10)
    bb_th = params.get("bb_threshold", 0.03)  # 提高阈值
    bw = (bb_upper[i] - bb_lower[i]) / bb_mid[i] if bb_mid[i] else 1
    if bw < params.get("bb_squeeze", 0.025):
        # 布林带收缩后，如果 PM 偏多则跟随多，反之跟空
        score += bb_w * (1 if pm_up_prob > 0.5 else -1) if has_pm_signal else 0
    # 价格触及下轨
    if closes[i] <= bb_lower[i]:
        score += bb_w
    elif closes[i] >= bb_upper[i]:
        score -= bb_w

    # ── 最终判决：大幅提高阈值 ─────────────────────────────
    long_th  = params.get("signal_long_threshold", 0.50)   # 原 0.35
    short_th = params.get("signal_short_threshold", -0.50)  # 原 -0.65

    if score >= long_th:
        return "long"
    elif score <= short_th:
        return "short"
    return "neutral"


# ═══════════════════════════════════════════════════════════
# 状态管理
# ═══════════════════════════════════════════════════════════

class TradeState:
    def __init__(self):
        self.balance = 10000.0      # USDT 余额
        self.position: Optional[Position] = None
        self.trades: List[TradeRecord] = []
        self.daily_pnl: float = 0.0
        self.last_trade_date: str = ""
        self.params: Dict = {}
        self.load()

    def load(self):
        if os.path.exists(STATE_FILE):
            try:
                with open(STATE_FILE) as f:
                    d = json.load(f)
                    self.balance = d.get("balance", 10000.0)
                    self.daily_pnl = d.get("daily_pnl", 0.0)
                    self.last_trade_date = d.get("last_trade_date", "")
                    self.params = d.get("params", {})
                    # 如果文件中的 params 为空或很少，优先用回测最优参数
                    if len(self.params) < 5:
                        default_params = self._default_params()
                        print(f"[状态] 文件参数不足，用回测最优参数替代")
                        self.params = default_params
                    p = d.get("position")
                    if p:
                        self.position = Position(**p)
                    self.trades = [TradeRecord(**t) for t in d.get("trades", [])]
                print(f"[状态] 加载: 余额={self.balance:.2f} USDT, "
                      f"持仓={'有' if self.position else '无'}")
            except Exception as e:
                print(f"[状态] 加载失败: {e}, 使用默认状态")

    def save(self):
        d = {
            "balance": self.balance,
            "daily_pnl": self.daily_pnl,
            "last_trade_date": self.last_trade_date,
            "params": self.params,
            "position": asdict(self.position) if self.position else None,
            "trades": [asdict(t) for t in self.trades],
        }
        with open(STATE_FILE, "w") as f:
            json.dump(d, f, ensure_ascii=False)

    def load_params(self) -> Dict:
        if os.path.exists(PARAMS_FILE):
            try:
                with open(PARAMS_FILE) as f:
                    p = json.load(f)
                    print(f"[参数] 从 {PARAMS_FILE} 加载最优参数")
                    return p
            except Exception:
                pass
        # 默认参数（2026-04-23 升级版）
        return {
            # ── Polymarket（大幅降低权重）──────────────────
            "pm_threshold": 0.52,
            "pm_weight": 0.15,          # 原 0.5，月度市场权重过高容易误导
            # ── MACD（标准）───────────────────────────────
            "macd_weight": 0.20,
            "macd_threshold": 0.0,
            # ── RSI（扩大范围）─────────────────────────────
            "rsi_buy": 30,              # 原 35，更敏感
            "rsi_sell": 70,             # 原 65，更敏感
            "rsi_weight": 0.10,         # 原 0.15，降低
            # ── 布林带（提高阈值减少噪音）────────────────
            "bb_threshold": 0.03,        # 原 0.02
            "bb_squeeze": 0.025,        # 原 0.02
            "bb_weight": 0.10,
            # ── 信号阈值（大幅提高，减少频繁开仓）─────────
            "signal_long_threshold": 0.50,   # 原 0.35
            "signal_short_threshold": -0.50,  # 原 -0.65
            # ── 止损止盈（标准）──────────────────────────
            "stop_loss_pct": 0.015,     # 1.5% 止损
            "take_profit_pct": 0.04,    # 4% 止盈
            # ── 仓位管理（降风险）────────────────────────
            "position_size": 0.40,       # 原 0.95，降到 40%
            "max_holding_min": 90,      # 原 240，缩短到 90 分钟
        }

    def open_position(self, direction: str, price: float,
                      reason: str = "signal"):
        """开仓"""
        if self.position:
            return False

        size = (self.balance * self.params.get("position_size", 0.95)) / price
        stop_pct = self.params.get("stop_loss_pct", 0.02)
        tp_pct = self.params.get("take_profit_pct", 0.04)

        if direction == "long":
            stop_loss = price * (1 - stop_pct)
            take_profit = price * (1 + tp_pct)
        else:
            stop_loss = price * (1 + stop_pct)
            take_profit = price * (1 - tp_pct)

        self.position = Position(
            direction=direction,
            entry_price=price,
            entry_time=datetime.now().strftime("%Y-%m-%d %H:%M"),  # 完整时间戳
            size=size,
            stop_loss=stop_loss,
            take_profit=take_profit,
            reason=reason,
        )
        self.save()
        return True

    def close_position(self, exit_price: float, reason: str):
        """平仓"""
        if not self.position:
            return

        pos = self.position
        if pos.direction == "long":
            pnl_pct = (exit_price - pos.entry_price) / pos.entry_price
        else:
            pnl_pct = (pos.entry_price - exit_price) / pos.entry_price

        pnl_usdt = pos.size * pos.entry_price * pnl_pct

        # 实际资金变化
        if pos.direction == "long":
            cost = pos.size * pos.entry_price
            self.balance += pos.size * exit_price - cost + pnl_usdt
        else:
            cost = pos.size * pos.entry_price
            self.balance -= cost - pos.size * exit_price + abs(pnl_usdt)
            self.balance = max(self.balance, 0.01)

        # 持仓时长（兼容完整 "%Y-%m-%d %H:%M" 和旧版截断格式 "HH:MM"）
        try:
            entry_dt = datetime.strptime(pos.entry_time, "%Y-%m-%d %H:%M")
        except ValueError:
            # 旧版格式 "HH:MM" — 降级为当日持仓时长（避免 state 不一致导致 crash）
            try:
                t_parts = pos.entry_time.split(":")
                entry_dt = datetime.now().replace(hour=int(t_parts[0]), minute=int(t_parts[1]), second=0, microsecond=0)
            except Exception:
                entry_dt = datetime.now() - timedelta(minutes=0)  # 保底
        exit_dt = datetime.now()
        hold_min = (exit_dt - entry_dt).total_seconds() / 60

        self.trades.append(TradeRecord(
            ts=datetime.now().isoformat(),
            date=datetime.now().strftime("%Y-%m-%d"),
            direction=pos.direction,
            entry_price=pos.entry_price,
            exit_price=exit_price,
            pnl_pct=pnl_pct,
            pnl_usdt=pnl_usdt,
            reason=reason,
            holding_min=hold_min,  # 现在能正确计算了
        ))

        self.position = None
        self.daily_pnl += pnl_pct
        self.last_trade_date = datetime.now().strftime("%Y-%m-%d")
        self.save()

    def check_position(self, current_price: float, current_time: str):
        """检查持仓是否触发止损/止盈"""
        if not self.position:
            return None

        pos = self.position
        triggered = None

        if pos.direction == "long":
            if current_price <= pos.stop_loss:
                triggered = "止损"
            elif current_price >= pos.take_profit:
                triggered = "止盈"
        else:
            if current_price >= pos.stop_loss:
                triggered = "止损"
            elif current_price <= pos.take_profit:
                triggered = "止盈"

        # 超时检查（兼容完整 "%Y-%m-%d %H:%M" 和旧版截断格式 "HH:MM"）
        try:
            entry_dt = datetime.strptime(pos.entry_time, "%Y-%m-%d %H:%M")
        except ValueError:
            try:
                t_parts = pos.entry_time.split(":")
                entry_dt = datetime.now().replace(hour=int(t_parts[0]), minute=int(t_parts[1]), second=0, microsecond=0)
            except Exception:
                entry_dt = datetime.now() - timedelta(minutes=0)
        cur_dt = datetime.now()
        hold_min = (cur_dt - entry_dt).total_seconds() / 60
        max_hold = self.params.get("max_holding_min", 90)
        if hold_min >= max_hold:
            triggered = "超时"

        if triggered:
            self.close_position(current_price, triggered)
            return triggered
        return None


# ═══════════════════════════════════════════════════════════
# 飞书通知
# ═══════════════════════════════════════════════════════════

def _send_payload(payload: dict):
    """发送飞书卡片 payload（统一发送逻辑）"""
    try:
        import requests
        requests.post(FEISHU_WEBHOOK, json=payload, timeout=10)
    except Exception as e:
        print(f"[飞书] 发送失败: {e}")


def send_feishu_card(content: str, trend: str = "neutral"):
    """发送飞书卡片消息（兼容旧 content 字符串格式）"""
    if _FORMATTER is not None:
        # 新的格式化器模式：根据 trend 类型分发
        color_map = {"profit": "green", "loss": "red", "signal": "blue", "neutral": "grey"}
        color = color_map.get(trend, "grey")
        payload = {
            "msg_type": "interactive",
            "card": {
                "header": {
                    "title": {"tag": "plain_text", "content": f"📊 BTC 交易 {trend.upper()}"},
                    "template": color,
                },
                "elements": [{"tag": "div", "text": {"tag": "lark_md", "content": content}}],
            },
        }
        _send_payload(payload)
    else:
        # 兜底：直接发送（兼容无 formatter 的情况）
        try:
            import requests
            payload = {
                "msg_type": "interactive",
                "card": {
                    "header": {
                        "title": {"tag": "plain_text", "content": f"📊 BTC 交易 {trend.upper()}"},
                        "template": "grey",
                    },
                    "elements": [{"tag": "div", "text": {"tag": "lark_md", "content": content}}],
                },
            }
            requests.post(FEISHU_WEBHOOK, json=payload, timeout=10)
        except Exception as e:
            print(f"[飞书] 发送失败: {e}")


def send_daily_report(report: DailyReport):
    """发送每日汇总"""
    lines = [
        f"**📋 BTC 每日交易报告**",
        f"**日期:** {report.date}",
        f"**初始余额:** ${report.initial_balance:,.2f}",
        f"**最终余额:** ${report.final_balance:,.2f}",
        f"**当日盈亏:** {report.total_pnl_pct:+.2%} "
        f"({report.total_pnl_usdt:+.2f} USDT)",
        f"",
        f"**交易统计:**",
        f"- 总交易笔数: {len(report.trades)}",
        f"- 盈利: {report.win_count} / 亏损: {report.loss_count}",
        f"- 胜率: {report.win_rate:.0%}",
        f"- 夏普比率: {report.sharpe_ratio:.2f}",
    ]

    if report.trades:
        lines.append("")
        lines.append("**交易明细:**")
        for t in report.trades:
            emoji = "✅" if t.pnl_pct > 0 else "❌"
            lines.append(
                f"{emoji} {t.direction} "
                f"入={t.entry_price:.1f} 出={t.exit_price:.1f} "
                f"{t.pnl_pct:+.2%} ({t.pnl_usdt:+.2f}U) "
                f"{t.reason} {t.holding_min:.0f}min"
            )

    content = "\n".join(lines)
    send_feishu_card(content, "neutral" if report.total_pnl_pct >= 0 else "loss")


# ═══════════════════════════════════════════════════════════
# 主交易循环
# ═══════════════════════════════════════════════════════════

def run_trading_cycle(state: TradeState,
                      price: float,
                      pm_up_prob: float,
                      klines_1m: List,
                      klines_5m: List,
                      force_close: bool = False,
                      has_pm_signal: bool = True,
                      pm_type: str = None,
                      sports_signal: str = "neutral"):
    """
    执行一次交易判断
    has_pm_signal: PM 市场是否有效（短期当日/次日到期市场）
    sports_signal: 体育市场信号，优先级高于 BTC 信号
                   'long' / 'short' / 'neutral'
    """
    now_str = datetime.now().strftime("%H:%M")
    date_str = datetime.now().strftime("%Y-%m-%d")

    # ── 1. 检查持仓止损/止盈 ───────────────────────────
    if state.position:
        triggered = state.check_position(price, now_str)
        if triggered:
            direction = state.trades[-1].direction
            pnl = state.trades[-1].pnl_pct
            entry_price = state.trades[-1].entry_price
            size = state.trades[-1].size
            hold_mins = state.trades[-1].holding_min
            pnl_usdt = state.trades[-1].pnl_usdt

            if _FORMATTER is not None:
                try:
                    is_stop_loss = triggered in ("止损触发", "stop_loss")
                    is_tp = triggered in ("止盈触发", "take_profit")

                    if is_stop_loss:
                        stop_pct = state.params.get("stop_loss_pct", 0.02)
                        stop_price = entry_price * (1 - stop_pct) if direction == "long" else entry_price * (1 + stop_pct)
                        payload = _FORMATTER.trade_stop_loss(
                            direction=direction.upper(),
                            symbol="BTC-USDT-SWAP",
                            entry_price=entry_price,
                            stop_price=stop_price,
                            size=size,
                            pnl=pnl_usdt,
                            pnl_pct=pnl,
                        )
                    elif is_tp:
                        tp_pct = state.params.get("take_profit_pct", 0.04)
                        tp_price = entry_price * (1 + tp_pct) if direction == "long" else entry_price * (1 - tp_pct)
                        payload = _FORMATTER.trade_take_profit(
                            direction=direction.upper(),
                            symbol="BTC-USDT-SWAP",
                            entry_price=entry_price,
                            target_price=tp_price,
                            size=size,
                            pnl=pnl_usdt,
                            pnl_pct=pnl,
                        )
                    else:
                        payload = _FORMATTER.trade_close(
                            direction=direction.upper(),
                            symbol="BTC-USDT-SWAP",
                            size=size,
                            exit_price=price,
                            pnl=pnl_usdt,
                            pnl_pct=pnl,
                            exit_reason=triggered,
                            hold_mins=hold_mins,
                        )
                    _send_payload(payload)
                except Exception as e:
                    print(f"[飞书] 平仓通知失败: {e}, 回退文字模式")
                    emoji = "📈" if pnl > 0 else "📉"
                    content = (
                        f"{emoji} **平仓 {triggered}**\n"
                        f"方向: {direction}\n"
                        f"入场: ${entry_price:.1f}\n"
                        f"出场: ${price:.1f}\n"
                        f"盈亏: {pnl:+.2%} ({pnl_usdt:+.2f} USDT)\n"
                        f"持仓时长: {hold_mins:.0f} 分钟"
                    )
                    send_feishu_card(content, "profit" if pnl > 0 else "loss")
            else:
                emoji = "📈" if pnl > 0 else "📉"
                content = (
                    f"{emoji} **平仓 {triggered}**\n"
                    f"方向: {direction}\n"
                    f"入场: ${entry_price:.1f}\n"
                    f"出场: ${price:.1f}\n"
                    f"盈亏: {pnl:+.2%} ({pnl_usdt:+.2f} USDT)\n"
                    f"持仓时长: {hold_mins:.0f} 分钟"
                )
                send_feishu_card(content, "profit" if pnl > 0 else "loss")
            state.save()
            return

    # ── 2. 检查是否需要收盘 (无持仓时每日结算) ────────
    if force_close or (not state.position and state.trades
                       and state.last_trade_date != date_str):
        # 新的一天，清空交易记录，开始新的一天
        pass

    # ── 3. 计算技术指标 ───────────────────────────────
    if len(klines_1m) < 60:
        return

    closes = [k.c for k in klines_1m]
    macd_line, signal_line, macd_hist = calc_macd_np(closes)
    rsi = calc_rsi(closes)
    bb_upper, bb_mid, bb_lower = calc_bollinger(closes)

    # ── 4. 生成信号 ──────────────────────────────────
    if state.position:
        return  # 有持仓不新开仓

    # 体育信号优先——如果体育信号强，直接用它；否则用 BTC 信号
    if sports_signal != "neutral":
        signal = sports_signal
        signal_source = "体育"
    else:
        signal = generate_signal(
            pm_up_prob=pm_up_prob,
            closes=closes,
            macd_hist=macd_hist,
            rsi=rsi,
            bb_upper=bb_upper,
            bb_lower=bb_lower,
            bb_mid=bb_mid,
            params=state.params,
            has_pm_signal=has_pm_signal,
            pm_type=pm_type,
        )
        signal_source = "BTC"

    if signal == "neutral":
        return

    # ── 5. 开仓 ──────────────────────────────────────
    pos_size = state.balance * state.params.get("position_size", 0.95) / price
    stop_pct = state.params.get("stop_loss_pct", 0.02)
    tp_pct = state.params.get("take_profit_pct", 0.04)

    if signal == "long":
        stop_loss = price * (1 - stop_pct)
        take_profit = price * (1 + tp_pct)
    else:
        stop_loss = price * (1 + stop_pct)
        take_profit = price * (1 - tp_pct)

    state.position = Position(
        direction=signal,
        entry_price=price,
        entry_time=now_str,
        size=pos_size,
        stop_loss=stop_loss,
        take_profit=take_profit,
        reason="signal",
    )
    state.save()

    # ── 4. 开仓通知（优先用 FeishuFormatter 美化格式） ───────
    stop_pct = state.params.get("stop_loss_pct", 0.02)
    tp_pct = state.params.get("take_profit_pct", 0.04)

    if _FORMATTER is not None:
        try:
            stop_loss_price = price * (1 - stop_pct) if signal == "long" else price * (1 + stop_pct)
            tp_price = price * (1 + tp_pct) if signal == "long" else price * (1 - tp_pct)
            stop_loss_pct_val = stop_pct
            tp_pct_val = tp_pct

            # 构建 reason 描述
            reason_parts = []
            if has_pm_signal and pm_type:
                reason_parts.append(f"PM({pm_type})")
            reason_parts.append(f"{'MACD金叉' if signal == 'long' else 'MACD死叉'}")
            reason_str = " + ".join(reason_parts) if reason_parts else "信号开仓"

            payload = _FORMATTER.trade_open(
                direction=signal.upper(),
                symbol="BTC-USDT-SWAP",
                size=pos_size,
                entry_price=price,
                reason=reason_str,
            )
            _send_payload(payload)
        except Exception as e:
            print(f"[飞书] 开仓通知失败: {e}, 回退文字模式")
            content = (
                f"🚀 **开仓 {signal.upper()}** [{signal_source}]\n"
                f"开仓价格: ${price:.1f}\n"
                f"止损价格: ${price*(1-stop_pct):.1f} ({stop_pct:.1%})\n"
                f"止盈价格: ${price*(1+tp_pct):.1f} ({tp_pct:.1%})\n"
                f"Polymarket Up: {pm_up_prob:.1%}\n"
                f"余额: {state.balance:.2f} USDT"
            )
            send_feishu_card(content, "signal")
    else:
        content = (
            f"🚀 **开仓 {signal.upper()}** [{signal_source}]\n"
            f"开仓价格: ${price:.1f}\n"
            f"止损价格: ${price*(1-stop_pct):.1f} ({stop_pct:.1%})\n"
            f"止盈价格: ${price*(1+tp_pct):.1f} ({tp_pct:.1%})\n"
            f"Polymarket Up: {pm_up_prob:.1%}\n"
            f"余额: {state.balance:.2f} USDT"
        )
        send_feishu_card(content, "signal")


def daily_report_if_needed(state: TradeState):
    """每日生成并发送报告"""
    today = datetime.now().strftime("%Y-%m-%d")
    if state.last_trade_date and state.last_trade_date != today:
        return  # 还没到新的一天

    # 只在交易日结束(23:58)生成报告
    now = datetime.now()
    if now.hour != 23 or now.minute < 55:
        return

    today_trades = [t for t in state.trades if t.date == today]
    if not today_trades:
        return

    win_count = sum(1 for t in today_trades if t.pnl_pct > 0)
    loss_count = len(today_trades) - win_count
    win_rate = win_count / len(today_trades) if today_trades else 0
    total_pnl = sum(t.pnl_pct for t in today_trades)
    total_pnl_usdt = sum(t.pnl_usdt for t in today_trades)

    pnls = [t.pnl_pct for t in today_trades]
    import numpy as np
    sharpe = (np.mean(pnls) / np.std(pnls) * math.sqrt(252)
             if len(pnls) >= 2 and np.std(pnls) > 0 else 0)

    report = DailyReport(
        date=today,
        trades=today_trades,
        total_pnl_pct=total_pnl,
        total_pnl_usdt=total_pnl_usdt,
        win_count=win_count,
        loss_count=loss_count,
        win_rate=win_rate,
        sharpe_ratio=sharpe,
        initial_balance=10000.0,
        final_balance=state.balance,
    )

    send_daily_report(report)

    # 保存报告
    report_path = os.path.join(
        DAILY_REPORT_DIR, f"report_{today}.json"
    )
    with open(report_path, "w") as f:
        json.dump(asdict(report), f, ensure_ascii=False, indent=2)


# ═══════════════════════════════════════════════════════════
# 主循环
# ═══════════════════════════════════════════════════════════

def main():
    print("=" * 60)
    print("BTC 实时交易脚本 (轮询模式)")
    print("=" * 60)

    state = TradeState()
    loaded_params = state.load_params()
    # 优先用回测最优参数，否则用默认
    state.params = loaded_params

    print(f"\n当前参数:")
    for k, v in list(state.params.items())[:6]:
        print(f"  {k} = {v}")
    print(f"  ... (共 {len(state.params)} 项)")

    print(f"\n初始余额: ${state.balance:.2f} USDT")

    # 加载 Polymarket 市场列表（初选在循环内根据价格决定）
    pm_markets = []
    sports_markets = []
    selected_market = None  # 当前选定的PM市场
    selected_sports = None  # 当前选定的体育市场
    prev_sports_prob = None  # 上个周期体育市场概率（用于检测突变）
    sports_prob = 0.50
    if FROM_MAIN:
        try:
            pm_markets = trader.list_btc_markets()
            if pm_markets:
                print(f"\nPolymarket BTC 市场: {len(pm_markets)} 个")
        except Exception as e:
            print(f"[PM] 获取BTC市场失败: {e}")
        try:
            sports_markets = trader.list_sports_markets()
            if sports_markets:
                print(f"Polymarket 体育市场: {len(sports_markets)} 个")
        except Exception as e:
            print(f"[PM] 获取体育市场失败: {e}")

    # 主循环
    cycle = 0
    last_pm_fetch = 0
    cached_pm_prob = 0.50

    while True:
        cycle += 1
        now = datetime.now()
        now_ts = now.strftime("%Y-%m-%d %H:%M")

        print(f"\n[{now_ts}] 循环 #{cycle}")

        try:
            # ── 获取 OKX K线 ──────────────────────────
            if FROM_MAIN:
                klines_1m = trader.fetch_okx_klines(limit=120, bar="1m")
                klines_5m = trader.fetch_okx_klines(limit=100, bar="5m")
            else:
                klines_1m, klines_5m = [], []

            if not klines_1m:
                print(f"[{now_ts}] 无K线数据，等待...")
                time.sleep(60)
                continue

            price = klines_1m[-1].c
            print(f"  BTC 价格: ${price:.1f} | K线: {len(klines_1m)} 条")

            # ── 获取 Polymarket 概率 (每分钟刷新) ────
            has_pm = False
            pm_type = None
            if now.timestamp() - last_pm_fetch > 60:
                # BTC 市场刷新
                if FROM_MAIN and pm_markets:
                    try:
                        fresh = trader.list_btc_markets()
                        if fresh:
                            pm_markets = fresh
                        selected_market = select_best_pm_market(pm_markets, price)
                        if selected_market:
                            cached_pm_prob = selected_market.up_price
                            pm_type = getattr(selected_market, '_pm_type', 'unknown')
                            has_pm = True
                            print(f"  BTC PM: {selected_market.question[:40]}")
                            print(f"  BTC PM 概率: Up={cached_pm_prob:.1%}")
                        else:
                            print(f"  [PM] BTC市场无有效信号")
                    except Exception as e:
                        print(f"  BTC PM 刷新失败: {e}")

                # 体育市场刷新（每60秒）
                if FROM_MAIN and sports_markets:
                    try:
                        fresh_sports = trader.list_sports_markets()
                        if fresh_sports:
                            sports_markets = fresh_sports
                        selected_sports = select_best_sports_market(sports_markets, prev_sports_prob)
                        if selected_sports:
                            sports_prob = selected_sports.up_price
                            hours_left = getattr(selected_sports, '_hours_left', 999)
                            has_sports = True
                            print(f"  体育 PM: {selected_sports.question[:40]}")
                            print(f"  体育 PM 概率: Up={sports_prob:.1%} | 距开赛: {hours_left:.1f}h")
                        else:
                            print(f"  [PM] 体育市场无有效信号")
                            has_sports = False
                    except Exception as e:
                        print(f"  体育 PM 刷新失败: {e}")
                        has_sports = False
                else:
                    has_sports = False

                # 体育信号生成
                sports_signal = "neutral"
                if selected_sports and has_sports:
                    sports_signal = generate_sports_signal(
                        sports_prob,
                        hours_left,
                        prev_sports_prob,
                        state.params
                    )
                    print(f"  体育信号: {sports_signal}")

                last_pm_fetch = now.timestamp()
                prev_sports_prob = sports_prob

            # ── 执行交易判断 ─────────────
            run_trading_cycle(state, price, cached_pm_prob,
                              klines_1m, klines_5m,
                              has_pm_signal=has_pm,
                              pm_type=pm_type if has_pm else None,
                              sports_signal=sports_signal if 'sports_signal' in dir() else "neutral")

            # ── 每日报告检查 ─────────────────────────
            daily_report_if_needed(state)

            # ── 每日收盘强制平仓 (23:58) ─────────────
            if now.hour == 23 and now.minute >= 58 and state.position:
                print(f"  [收盘] 强制平仓")
                price_now = klines_1m[-1].c
                state.close_position(price_now, "收盘")
                send_feishu_card(
                    f"🕐 **每日收盘强制平仓**\n"
                    f"价格: ${price_now:.1f}\n"
                    f"余额: ${state.balance:.2f}",
                    "neutral",
                )

            # ── 状态摘要 ─────────────────────────────
            if state.position:
                pos = state.position
                cur_pnl = ((price - pos.entry_price) / pos.entry_price
                            if pos.direction == "long"
                            else (pos.entry_price - price) / pos.entry_price)
                print(f"  持仓: {pos.direction} "
                      f"入=${pos.entry_price:.1f} "
                      f"现=${price:.1f} "
                      f"{cur_pnl:+.2%}")
            else:
                print(f"  无持仓 | 余额: ${state.balance:.2f}")

        except Exception as e:
            print(f"[错误] 循环失败: {e}")

        # 等待下一分钟
        sleep_sec = 60 - datetime.now().second
        time.sleep(max(sleep_sec, 10))


if __name__ == "__main__":
    try:
        main()
    except KeyboardInterrupt:
        print("\n交易脚本已停止")
        sys.exit(0)