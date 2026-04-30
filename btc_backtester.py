#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""
BTC 回测优化器
使用 Optuna-style Grid/Random Search 寻找最优参数
目标: 最大化夏普比率，要求胜率 >50%
"""

import json
import math
import os
import random
import statistics
import time
from dataclasses import dataclass, field
from datetime import datetime, timedelta
from typing import Callable, Dict, List, Optional, Tuple

import numpy as np

try:
    import btc_hft_trader as trader
    FROM_MAIN = True
except ImportError:
    FROM_MAIN = False
    print("[警告] 无法导入 btc_hft_trader，将使用独立数据源")

# ── 常量 ──────────────────────────────────────────────────
DAILY_REPORTS_DIR = "/root/ws/trade/backtest_reports"
os.makedirs(DAILY_REPORTS_DIR, exist_ok=True)


@dataclass
class BTCDay:
    """单日历史数据"""
    date: str              # "2026-04-21"
    klines_1m: List        # CandleList
    klines_5m: List        # CandleList
    pm_up_prob: float      # Polymarket Up 概率 (日内变化模拟)
    close: float           # 收盘价


@dataclass
class TradeRecord:
    """交易记录"""
    date: str
    entry_time: str
    exit_time: str
    direction: str         # "long" or "short"
    entry_price: float
    exit_price: float
    pnl_pct: float
    pnl_usdt: float
    reason: str            # 退出原因：止损/止盈/收盘


@dataclass
class BacktestResult:
    """回测结果"""
    params: Dict
    total_trades: int
    win_rate: float
    sharpe_ratio: float
    max_drawdown: float
    total_pnl_pct: float
    avg_holding_min: float
    trades: List[TradeRecord] = field(default_factory=list)


# ═══════════════════════════════════════════════════════════
# 数据获取
# ═══════════════════════════════════════════════════════════

def fetch_history_for_days(days: int = 30,
                           interval: str = "1m") -> List:
    """
    获取近 N 天的历史 K 线 (OKX)
    interval: "1m" / "5m" / "1h" / "1d"
    """
    bar_map = {"1m": "1m", "5m": "5m", "1h": "1H", "1d": "1D"}
    limit_map = {"1m": 720, "5m": 288, "1h": 720, "1d": 30}  # 最多这么多条

    if FROM_MAIN:
        raw = trader.fetch_okx_klines(
            limit=limit_map.get(interval, 300),
            bar=bar_map.get(interval, "1m"),
        )
        return raw if raw else []

    return []


def build_ohlcv_df(klines: List) -> "pd.DataFrame":
    """K线列表转 pandas DataFrame"""
    import pandas as pd
    if not klines:
        return pd.DataFrame()
    df = pd.DataFrame([{"t": k.t, "o": k.o, "h": k.h, "l": k.l,
                        "c": k.c, "v": k.v} for k in klines])
    df["dt"] = pd.to_datetime(df["t"], unit="ms")
    df.set_index("dt", inplace=True)
    return df


# ═══════════════════════════════════════════════════════════
# 技术指标计算 (纯 NumPy)
# ═══════════════════════════════════════════════════════════

def calc_ema_numpy(prices: np.ndarray, period: int) -> np.ndarray:
    """指数移动平均 (NumPy)"""
    ema = np.zeros_like(prices)
    ema[0] = prices[0]
    alpha = 2.0 / (period + 1)
    for i in range(1, len(prices)):
        ema[i] = alpha * prices[i] + (1 - alpha) * ema[i-1]
    return ema


def calc_macd_numpy(prices: np.ndarray,
                    fast: int = 12, slow: int = 26, signal: int = 9
                    ) -> Tuple[np.ndarray, np.ndarray, np.ndarray]:
    """MACD: (macd_line, signal_line, hist)"""
    ema_fast = calc_ema_numpy(prices, fast)
    ema_slow = calc_ema_numpy(prices, slow)
    macd_line = ema_fast - ema_slow
    signal_line = calc_ema_numpy(macd_line, signal)
    hist = macd_line - signal_line
    return macd_line, signal_line, hist


def calc_rsi_numpy(prices: np.ndarray, period: int = 14) -> np.ndarray:
    """RSI (NumPy)"""
    deltas = np.diff(prices)
    gains = np.where(deltas > 0, deltas, 0)
    losses = np.where(deltas < 0, -deltas, 0)
    avg_gain = np.zeros_like(prices)
    avg_loss = np.zeros_like(prices)
    avg_gain[period] = np.mean(gains[:period])
    avg_loss[period] = np.mean(losses[:period])
    for i in range(period + 1, len(prices)):
        avg_gain[i] = (avg_gain[i-1] * (period - 1) + gains[i-1]) / period
        avg_loss[i] = (avg_loss[i-1] * (period - 1) + losses[i-1]) / period
    rs = np.divide(avg_gain, avg_loss, where=avg_loss != 0, out=np.zeros_like(avg_gain))
    rsi = 100 - (100 / (1 + rs))
    return rsi


def calc_bollinger_numpy(prices: np.ndarray, period: int = 20,
                         num_std: float = 2.0
                         ) -> Tuple[np.ndarray, np.ndarray, np.ndarray]:
    """布林带: (upper, middle, lower)"""
    middle = calc_ema_numpy(prices, period)
    # 用 rolling 计算标准差
    std = np.zeros_like(prices)
    for i in range(period, len(prices)):
        std[i] = np.std(prices[i-period:i])
    upper = middle + num_std * std
    lower = middle - num_std * std
    return upper, middle, lower


def calc_volatility(prices: np.ndarray, window: int = 20) -> np.ndarray:
    """波动率 (rolling std)"""
    vol = np.zeros_like(prices)
    for i in range(window, len(prices)):
        vol[i] = np.std(prices[i-window:i])
    return vol


# ═══════════════════════════════════════════════════════════
# 信号生成器
# ═══════════════════════════════════════════════════════════

def generate_signal(pm_up_prob: float,
                    macd_hist: float, macd_prev: float,
                    rsi: float,
                    bb_upper: float, bb_lower: float, bb_mid: float,
                    close: float,
                    params: Dict) -> str:
    """
    基于参数生成交易信号
    pm_up_prob: Polymarket Up 概率 [0, 1]
    返回: "long" / "short" / "neutral"
    """
    pm_threshold = params.get("pm_threshold", 0.55)
    pm_weight = params.get("pm_weight", 0.5)

    score = 0.0
    reasons = []

    # 1. Polymarket 信号
    pm_dir = 0  # -1=看空, 0=中性, 1=看多
    if pm_up_prob >= pm_threshold:
        pm_dir = 1
        reasons.append(f"PM强多({pm_up_prob:.0%})")
    elif pm_up_prob <= (1 - pm_threshold):
        pm_dir = -1
        reasons.append(f"PM强空({pm_up_prob:.0%})")
    score += pm_dir * pm_weight

    # 2. MACD 信号 (动量)
    macd_th = params.get("macd_threshold", 0.0)
    if macd_hist > macd_th and macd_prev <= macd_th:
        score += params.get("macd_weight", 0.2) * 1
        reasons.append("MACD金叉")
    elif macd_hist < -macd_th and macd_prev >= -macd_th:
        score -= params.get("macd_weight", 0.2) * 1
        reasons.append("MACD死叉")

    # 3. RSI 信号
    rsi_buy = params.get("rsi_buy", 35)
    rsi_sell = params.get("rsi_sell", 65)
    if rsi <= rsi_buy:
        score += params.get("rsi_weight", 0.15) * 1
        reasons.append(f"RSI超卖({rsi:.0f})")
    elif rsi >= rsi_sell:
        score -= params.get("rsi_weight", 0.15) * 1
        reasons.append(f"RSI超买({rsi:.0f})")

    # 4. 布林带信号
    bb_threshold = params.get("bb_threshold", 0.02)  # 价格偏离中轨的阈值
    bandwidth = (bb_upper - bb_lower) / bb_mid
    if bandwidth < params.get("bb_squeeze", 0.02):
        score += params.get("bb_weight", 0.15) * pm_dir  # 收缩后突破方向跟随 PM
        reasons.append("BB收缩")
    if close <= bb_lower:
        score += params.get("bb_weight", 0.15) * 1
        reasons.append("触及下轨")
    elif close >= bb_upper:
        score -= params.get("bb_weight", 0.15) * 1
        reasons.append("触及上轨")

    # 最终判决
    long_th = params.get("signal_long_threshold", 0.3)
    short_th = params.get("signal_short_threshold", -0.3)
    if score >= long_th:
        return "long"
    elif score <= short_th:
        return "short"
    return "neutral"


# ═══════════════════════════════════════════════════════════
# 模拟 Polymarket 概率日内变化
# ═══════════════════════════════════════════════════════════

def simulate_pm_prob(date: str, base_prob: float, n_steps: int,
                     drift: float = 0.0) -> List[float]:
    """
    模拟 Polymarket 概率的日内随机变动
    base_prob: 当天基准概率
    drift: 漂移倾向（0 = 无）
    """
    np.random.seed(hash(date) & 0xFFFFFFFF)
    probs = [base_prob]
    for _ in range(n_steps - 1):
        change = np.random.normal(drift / n_steps, 0.005)
        new_p = probs[-1] + change
        probs.append(max(0.05, min(0.95, new_p)))
    return probs


# ═══════════════════════════════════════════════════════════
# 单次回测引擎
# ═══════════════════════════════════════════════════════════

def run_backtest(klines_1m: List, klines_5m: List,
                 pm_up_prob: float,
                 params: Dict,
                 initial_capital: float = 10000.0
                 ) -> BacktestResult:
    """
    运行单次回测
    """
    if not klines_1m or len(klines_1m) < 60:
        return BacktestResult(params=params, total_trades=0,
                              win_rate=0, sharpe_ratio=0,
                              max_drawdown=0, total_pnl_pct=0,
                              avg_holding_min=0)

    closes_1m = np.array([k.c for k in klines_1m])
    volumes_1m = np.array([k.v for k in klines_1m])
    times_1m = [k.t for k in klines_1m]

    # 预计算指标
    macd_line, signal_line, macd_hist = calc_macd_numpy(closes_1m)
    rsi = calc_rsi_numpy(closes_1m)
    bb_upper, bb_mid, bb_lower = calc_bollinger_numpy(closes_1m)

    capital = initial_capital
    position = 0.0          # 持仓数量
    entry_price = 0.0
    entry_time = ""
    direction = ""           # "long" / "short"

    trades: List[TradeRecord] = []
    daily_pnls = []

    stop_loss_pct = params.get("stop_loss_pct", 0.02)
    take_profit_pct = params.get("take_profit_pct", 0.04)
    max_holding_min = params.get("max_holding_min", 120)

    for i in range(60, len(klines_1m)):
        t = times_1m[i]
        dt = datetime.fromtimestamp(t / 1000)
        date_str = dt.strftime("%Y-%m-%d")
        time_str = dt.strftime("%H:%M")
        close = closes_1m[i]
        macd_h = macd_hist[i]
        macd_h_prev = macd_hist[i-1] if i > 0 else 0
        rsi_val = rsi[i] if i < len(rsi) else 50
        bb_u = bb_upper[i]
        bb_l = bb_lower[i]
        bb_m = bb_mid[i]

        # 分钟级别信号 (每5分钟检查一次关键位)
        interval_check = (i % 5 == 0)

        # 持仓检查
        if position > 0:
            hold_min = (t - int(entry_time.split(":")[0]) * 60
                        if entry_time else 0) / 60
            pnl_pct = (close - entry_price) / entry_price
            exit_reason = ""

            # 止损
            if pnl_pct <= -stop_loss_pct:
                exit_reason = "止损"
            # 止盈
            elif pnl_pct >= take_profit_pct:
                exit_reason = "止盈"
            # 超时
            elif hold_min >= max_holding_min:
                exit_reason = "超时"

            if exit_reason:
                pnl_usdt = position * entry_price * pnl_pct
                capital += pnl_usdt
                trades.append(TradeRecord(
                    date=date_str,
                    entry_time=entry_time,
                    exit_time=time_str,
                    direction=direction,
                    entry_price=entry_price,
                    exit_price=close,
                    pnl_pct=pnl_pct,
                    pnl_usdt=pnl_usdt,
                    reason=exit_reason,
                ))
                daily_pnls.append(pnl_pct)
                position = 0
                entry_price = 0
                entry_time = ""
                direction = ""

        # 开仓信号 (无持仓时)
        if position == 0 and interval_check:
            sig = generate_signal(
                pm_up_prob=pm_up_prob,
                macd_hist=macd_h, macd_prev=macd_h_prev,
                rsi=rsi_val,
                bb_upper=bb_u, bb_lower=bb_l, bb_mid=bb_m,
                close=close,
                params=params,
            )
            if sig in ("long", "short"):
                position = (capital * params.get("position_size", 0.95)) / close
                if sig == "short":
                    position = -position
                entry_price = close
                entry_time = time_str
                direction = sig

    # 计算指标
    if not trades:
        return BacktestResult(
            params=params, total_trades=0, win_rate=0,
            sharpe_ratio=0, max_drawdown=0,
            total_pnl_pct=0, avg_holding_min=0,
        )

    pnls_pct = [t.pnl_pct for t in trades]
    wins = sum(1 for p in pnls_pct if p > 0)
    win_rate = wins / len(trades)
    total_pnl_pct = sum(pnls_pct)
    avg_holding = statistics.mean(
        float(t.exit_time.split(":")[0]) * 60 + float(t.exit_time.split(":")[1])
        - float(t.entry_time.split(":")[0]) * 60 - float(t.entry_time.split(":")[1])
        for t in trades
    ) / 60

    # 夏普比率
    if len(pnls_pct) >= 2:
        returns = np.array(pnls_pct)
        sharpe = returns.mean() / returns.std() * math.sqrt(252)
    else:
        sharpe = 0.0

    # 最大回撤
    cumulative = np.cumsum(pnls_pct)
    peak = np.maximum.accumulate(cumulative)
    drawdown = peak - cumulative
    max_drawdown = drawdown.max() if len(drawdown) > 0 else 0

    return BacktestResult(
        params=params,
        total_trades=len(trades),
        win_rate=win_rate,
        sharpe_ratio=sharpe,
        max_drawdown=max_drawdown,
        total_pnl_pct=total_pnl_pct,
        avg_holding_min=avg_holding,
        trades=trades,
    )


# ═══════════════════════════════════════════════════════════
# Optuna-style 参数搜索
# ═══════════════════════════════════════════════════════════

PARAM_SPACE: Dict[str, List] = {
    # Polymarket 参数（降低权重，减少假信号依赖）
    "pm_threshold":      [0.50, 0.52, 0.55, 0.58, 0.60],
    "pm_weight":          [0.10, 0.15, 0.20],          # 原[0.3-0.6]，降低

    # MACD 参数
    "macd_weight":        [0.10, 0.15, 0.20],
    "macd_threshold":     [0.0, 0.5, 1.0],

    # RSI 参数（扩大范围，更灵活）
    "rsi_buy":            [25, 30, 35],
    "rsi_sell":           [65, 70, 75],
    "rsi_weight":         [0.10, 0.15, 0.20],

    # 布林带参数（提高阈值，减少噪音）
    "bb_threshold":       [0.025, 0.03, 0.04],         # 原[0.015-0.03]
    "bb_squeeze":         [0.02, 0.025],
    "bb_weight":          [0.10, 0.15],

    # 信号阈值（大幅提高，减少频繁开仓）
    "signal_long_threshold":  [0.35, 0.45, 0.55, 0.65], # 原[0.2-0.4]
    "signal_short_threshold": [-0.65, -0.55, -0.45, -0.35], # 原[-0.4 - -0.2]

    # 止损止盈
    "stop_loss_pct":      [0.015, 0.02],               # 移除0.025
    "take_profit_pct":    [0.04, 0.05, 0.06],          # 增加0.06

    # 持仓管理（延长持仓，减少被噪音打止损）
    "position_size":      [0.30, 0.40, 0.50, 0.60],    # 原[0.8-0.95]，大幅降低
    "max_holding_min":    [180, 240, 360],             # 原[60-120]，延长3倍+
}


def generate_param_combinations(method: str = "grid",
                                 n_random: int = 100
                                 ) -> List[Dict]:
    """生成参数组合"""
    keys = list(PARAM_SPACE.keys())

    if method == "grid":
        # 网格搜索 - 所有组合
        import itertools
        values = [PARAM_SPACE[k] for k in keys]
        combos = list(itertools.product(*values))
        return [dict(zip(keys, v)) for v in combos]

    elif method == "random":
        # 随机搜索
        combos = []
        for _ in range(n_random):
            combo = {k: random.choice(PARAM_SPACE[k]) for k in keys}
            combos.append(combo)
        return combos

    elif method == "bayes":
        # 简化贝叶斯优化 (用随机 + 历史最佳引导)
        combos = []
        best = None
        for i in range(n_random):
            if i == 0 or best is None:
                combo = {k: random.choice(PARAM_SPACE[k]) for k in keys}
            else:
                # 基于 best 小幅扰动
                combo = {}
                for k in keys:
                    vals = PARAM_SPACE[k]
                    idx = vals.index(best[k]) if best[k] in vals else 0
                    # 邻居采样
                    offset = random.choice([-1, 0, 1])
                    new_idx = max(0, min(len(vals)-1, idx + offset))
                    combo[k] = vals[new_idx]
            combos.append(combo)
            best = combo
        return combos


def optimize_params(klines_1m: List, klines_5m: List,
                    pm_up_prob: float,
                    method: str = "random",
                    n_trials: int = 50,
                    min_win_rate: float = 0.50,
    min_total_trades: int = 5,        # 最少交易笔数（避免样本太少）
    cb_progress: Optional[Callable] = None
    ) -> BacktestResult:
    """
    运行参数优化
    method: "grid" / "random" / "bayes"
    评分 = 夏普 × 衰减因子（笔数越多越可靠）
    """
    print(f"\n[优化] 生成参数组合 (method={method}, n={n_trials})...")
    param_list = generate_param_combinations(method=method, n_random=n_trials)
    print(f"[优化] 共 {len(param_list)} 组参数待测试 (最少{min_total_trades}笔交易, 胜率≥{min_win_rate})")

    best_result: Optional[BacktestResult] = None
    best_sharpe = -999

    for i, params in enumerate(param_list):
        result = run_backtest(klines_1m, klines_5m, pm_up_prob, params)

        # 过滤胜率不达标或交易太少（样本不足）
        if result.win_rate < min_win_rate:
            status = "❌"
        elif result.total_trades < min_total_trades:
            status = "⚠️"  # 不选但继续
        else:
            # 综合评分 = 夏普 × 交易笔数衰减（≥5笔=100%，越少越低）
            trade_factor = min(result.total_trades / min_total_trades, 3.0)  # 上限3倍
            score = result.sharpe_ratio * trade_factor
            if score > best_sharpe:
                best_sharpe = score
                best_result = result
                status = "✅ NEW BEST"
            else:
                status = "  "

        print(f"  [{i+1}/{len(param_list)}] "
              f"PM={params['pm_threshold']:.0%} "
              f"SL={params['stop_loss_pct']:.1%} "
              f"TP={params['take_profit_pct']:.1%} "
              f"→ 胜率={result.win_rate:.0%} "
              f"夏普={result.sharpe_ratio:.2f} "
              f"回撤={result.max_drawdown:.2%} "
              f"{status}")

        if cb_progress:
            cb_progress(i + 1, len(param_list))

    if best_result:
        print(f"\n🏆 最优参数:")
        for k, v in best_result.params.items():
            print(f"    {k} = {v}")
        print(f"    胜率={best_result.win_rate:.0%} "
              f"夏普={best_result.sharpe_ratio:.2f} "
              f"回撤={best_result.max_drawdown:.2%} "
              f"总交易={best_result.total_trades}")

    return best_result


# ═══════════════════════════════════════════════════════════
# 主流程
# ═══════════════════════════════════════════════════════════

def run_full_backtest(symbol: str = "BTCUSDT",
                      days: int = 30,
                      pm_base_prob: float = 0.50,
                      method: str = "random",
                      n_trials: int = 300,
                      min_total_trades: int = 5,
                      save_report: bool = True) -> Optional[BacktestResult]:
    """完整回测流程"""
    print(f"=" * 60)
    print(f"BTC 回测优化器 (参数空间已更新)")
    print(f"  数据: {days}天, {symbol}")
    print(f"  方法: {method} ({n_trials}组)")
    print(f"  PM基准概率: {pm_base_prob:.0%}")
    print(f"  最少交易笔数: {min_total_trades}")
    print(f"=" * 60)

    # 1. 获取历史数据
    print(f"\n[1/4] 获取 OKX K线数据...")
    klines_1m = fetch_history_for_days(days, "1m")
    klines_5m = fetch_history_for_days(days, "5m")
    print(f"    1m: {len(klines_1m)} 条, 5m: {len(klines_5m)} 条")

    if not klines_1m:
        print("[错误] 无历史数据，回测终止")
        return None

    closes = [k.c for k in klines_1m]
    print(f"    价格范围: ${min(closes):,.0f} ~ ${max(closes):,.0f}")

    # 2. 模拟 PM 概率时间序列
    print("\n[2/4] 模拟 Polymarket 概率日内变化...")
    pm_probs = simulate_pm_prob(
        date=datetime.now().strftime("%Y-%m-%d"),
        base_prob=pm_base_prob,
        n_steps=len(klines_1m),
    )
    print(f"    生成 {len(pm_probs)} 个概率点")
    print(f"    范围: {min(pm_probs):.1%} ~ {max(pm_probs):.1%}")

    # 3. 参数优化
    print("\n[3/4] 运行参数优化...")
    best = optimize_params(
        klines_1m, klines_5m,
        pm_probs[0],
        method=method,
        n_trials=n_trials,
        min_total_trades=min_total_trades,
    )

    if not best:
        print("[错误] 未找到有效参数组合")
        return None

    # 4. 生成报告
    if save_report:
        report_path = save_backtest_report(best, days, method)
        print(f"\n[4/4] 报告已保存: {report_path}")

    return best


def save_backtest_report(result: BacktestResult,
                         days: int,
                         method: str) -> str:
    """保存回测报告"""
    ts = datetime.now().strftime("%Y%m%d_%H%M%S")
    path = f"{DAILY_REPORTS_DIR}/backtest_{ts}.json"

    report = {
        "created_at": datetime.now().isoformat(),
        "days": days,
        "method": method,
        "params": result.params,
        "metrics": {
            "total_trades": result.total_trades,
            "win_rate": round(result.win_rate, 4),
            "sharpe_ratio": round(result.sharpe_ratio, 4),
            "max_drawdown": round(result.max_drawdown, 4),
            "total_pnl_pct": round(result.total_pnl_pct, 4),
            "avg_holding_min": round(result.avg_holding_min, 2),
        },
        "trades": [
            {
                "date": t.date,
                "direction": t.direction,
                "entry": t.entry_price,
                "exit": t.exit_price,
                "pnl_pct": round(t.pnl_pct, 4),
                "reason": t.reason,
            }
            for t in result.trades
        ],
    }

    with open(path, "w") as f:
        json.dump(report, f, indent=2, ensure_ascii=False)

    return path


# ═══════════════════════════════════════════════════════════
# CLI 入口
# ═══════════════════════════════════════════════════════════

if __name__ == "__main__":
    import argparse

    parser = argparse.ArgumentParser(description="BTC 回测优化器")
    parser.add_argument("--days", type=int, default=30, help="回测天数")
    parser.add_argument("--method", choices=["grid", "random", "bayes"],
                        default="random", help="优化方法")
    parser.add_argument("--trials", type=int, default=300, help="测试组数")
    parser.add_argument("--pm-prob", type=float, default=0.50,
                        help="Polymarket Up 基准概率")
    parser.add_argument("--min-trades", type=int, default=5,
                        help="最少交易笔数（过滤低样本量）")
    parser.add_argument("--save", action="store_true", help="保存报告")

    args = parser.parse_args()

    result = run_full_backtest(
        days=args.days,
        pm_base_prob=args.pm_prob,
        method=args.method,
        n_trials=args.trials,
        min_total_trades=args.min_trades,
        save_report=args.save,
    )

    if result:
        print(f"\n{'='*50}")
        print(f"回测完成: {result.total_trades} 笔交易, "
              f"胜率 {result.win_rate:.0%}, "
              f"夏普 {result.sharpe_ratio:.2f}")
    else:
        print("\n回测失败，请检查数据源和参数")