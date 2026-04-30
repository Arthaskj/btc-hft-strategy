# -*- coding: utf-8 -*-
"""
CUI / Feishu output formatter.
Emoji + ASCII box-drawing style messages for trade events, reports, and PnL verification.
"""

from __future__ import annotations

from typing import Any, Dict, List, Optional
from dataclasses import dataclass, field


# ═══════════════════════════════════════════════════════════
# FeishuFormatter
# ═══════════════════════════════════════════════════════════

class FeishuFormatter:
    """
    飞书消息格式化工具。

    生成飞书自适应卡片（Adaptive Card）格式的 JSON payload，
    视觉上使用 emoji + ASCII box-drawing 字符呈现。
    """

    # ── 通用构建 ──────────────────────────────────────────

    @staticmethod
    def _box(lines: List[str], width: int = 40) -> str:
        """将多行文字包裹为等宽 ASCII box。"""
        top    = "╔" + "═" * (width + 2) + "╗"
        bottom = "╚" + "═" * (width + 2) + "╝"
        sep    = "╠" + "═" * (width + 2) + "╣"
        body   = "\n".join(f"║  {ln:<{width}}  ║" for ln in lines)
        return f"{top}\n{body}\n{bottom}"

    @staticmethod
    def _fmt_price(p: float) -> str:
        return f"{p:,.2f}"

    @staticmethod
    def _fmt_pnl(p: float, pct: float) -> str:
        sign = "+" if p >= 0 else ""
        return f"{sign}{p:.4f} ({sign}{pct*100:.2f}%)"

    # ── 飞书 Card Element 构造 ─────────────────────────────

    @staticmethod
    def _tag(text: str, color: str = "grey") -> Dict[str, Any]:
        """返回一个简单的 tag 元素。"""
        return {
            "tag": "markdown",
            "content": f"<font color='{color}'>{text}</font>",
        }

    @staticmethod
    def _bold(text: str) -> str:
        return f"**{text}**"

    @staticmethod
    def _italic(text: str) -> str:
        return f"*{text}*"

    # ── trade_open ────────────────────────────────────────

    def trade_open(
        self,
        direction: str,           # "LONG" or "SHORT"
        symbol: str,              # "BTC-USDT-SWAP"
        size: float,              # 仓位大小 USDT
        entry_price: float,
        reason: str = "",
        signal_score: float = 0.0,
    ) -> Dict[str, Any]:
        """
        开仓通知卡片。

        视觉示例：
        ╔══════════════════════════════════════╗
        ║  🟢 开仓通知  ║
        ╠══════════════════════════════════════╣
        ║ 方向:   LONG ▲                      ║
        ║ 品种:   BTC-USDT-SWAP                ║
        ║ 数量:   0.95 USDT                    ║
        ║ 入场价: 95,234.50                     ║
        ║ 原因:   PM偏多 + MACD金叉           ║
        ╚══════════════════════════════════════╝
        """
        emoji  = "🟢"
        arrow  = "▲" if direction.upper() == "LONG" else "▼"
        lines  = [
            f"方向:   {direction.upper()} {arrow}",
            f"品种:   {symbol}",
            f"数量:   {size:.4f} USDT",
            f"入场价: {self._fmt_price(entry_price)}",
        ]
        if reason:
            lines.append(f"原因:   {reason}")
        if signal_score:
            lines.append(f"信号分: {signal_score:.3f}")

        ascii_art = self._box(lines)

        payload = {
            "msg_type": "interactive",
            "card": {
                "header": {
                    "title": {"tag": "plain_text", "content": f"{emoji} 开仓通知", "style": 1},
                    "template": "green" if direction.upper() == "LONG" else "red",
                },
                "elements": [
                    {"tag": "markdown", "content": f"```\n{ascii_art}\n```"},
                    {"tag": "hr"},
                    {
                        "tag": "note",
                        "elements": [
                            {"tag": "plain_text", "content": f"时间: {self._ts()}"},
                        ],
                    },
                ],
            },
        }
        return payload

    # ── trade_close ───────────────────────────────────────

    def trade_close(
        self,
        direction: str,
        symbol: str,
        size: float,
        exit_price: float,
        pnl: float,
        pnl_pct: float,
        exit_reason: str = "",   # "stop_loss" / "take_profit" / "signal" / "force"
        hold_mins: float = 0.0,
    ) -> Dict[str, Any]:
        """
        平仓通知卡片。
        """
        emoji = "🎯"
        sign  = "+" if pnl >= 0 else ""
        color = "green" if pnl >= 0 else "red"

        lines = [
            f"方向:   {direction.upper()}",
            f"品种:   {symbol}",
            f"数量:   {size:.4f} USDT",
            f"出场价: {self._fmt_price(exit_price)}",
            f"盈亏:   {sign}{pnl:.4f} ({sign}{pnl_pct*100:.2f}%)",
            f"持仓:   {hold_mins:.1f} 分钟",
        ]
        if exit_reason:
            lines.append(f"原因:   {exit_reason}")

        ascii_art = self._box(lines)

        payload = {
            "msg_type": "interactive",
            "card": {
                "header": {
                    "title": {"tag": "plain_text", "content": f"{emoji} 平仓通知", "style": 1},
                    "template": color,
                },
                "elements": [
                    {"tag": "markdown", "content": f"```\n{ascii_art}\n```"},
                    {"tag": "hr"},
                    {
                        "tag": "note",
                        "elements": [
                            {"tag": "plain_text", "content": f"时间: {self._ts()}"},
                        ],
                    },
                ],
            },
        }
        return payload

    # ── trade_stop_loss ───────────────────────────────────

    def trade_stop_loss(
        self,
        direction: str,
        symbol: str,
        entry_price: float,
        stop_price: float,
        size: float,
        pnl: float,
        pnl_pct: float,
    ) -> Dict[str, Any]:
        """
        止损通知卡片。
        """
        emoji = "❌"
        lines = [
            f"方向:   {direction.upper()} ▼",
            f"品种:   {symbol}",
            f"入场价: {self._fmt_price(entry_price)}",
            f"止损价: {self._fmt_price(stop_price)}",
            f"数量:   {size:.4f} USDT",
            f"已亏:   {pnl:.4f} ({pnl_pct*100:.2f}%)",
        ]
        ascii_art = self._box(lines)

        payload = {
            "msg_type": "interactive",
            "card": {
                "header": {
                    "title": {"tag": "plain_text", "content": f"{emoji} 止损触发", "style": 1},
                    "template": "red",
                },
                "elements": [
                    {"tag": "markdown", "content": f"```\n{ascii_art}\n```"},
                    {"tag": "hr"},
                    {
                        "tag": "note",
                        "elements": [
                            {"tag": "plain_text", "content": f"时间: {self._ts()}"},
                        ],
                    },
                ],
            },
        }
        return payload

    # ── trade_take_profit ─────────────────────────────────

    def trade_take_profit(
        self,
        direction: str,
        symbol: str,
        entry_price: float,
        target_price: float,
        size: float,
        pnl: float,
        pnl_pct: float,
    ) -> Dict[str, Any]:
        """
        止盈通知卡片。
        """
        emoji = "✅"
        lines = [
            f"方向:   {direction.upper()} ▲",
            f"品种:   {symbol}",
            f"入场价: {self._fmt_price(entry_price)}",
            f"目标价: {self._fmt_price(target_price)}",
            f"数量:   {size:.4f} USDT",
            f"已盈:   {pnl:.4f} ({pnl_pct*100:.2f}%)",
        ]
        ascii_art = self._box(lines)

        payload = {
            "msg_type": "interactive",
            "card": {
                "header": {
                    "title": {"tag": "plain_text", "content": f"{emoji} 止盈触发", "style": 1},
                    "template": "green",
                },
                "elements": [
                    {"tag": "markdown", "content": f"```\n{ascii_art}\n```"},
                    {"tag": "hr"},
                    {
                        "tag": "note",
                        "elements": [
                            {"tag": "plain_text", "content": f"时间: {self._ts()}"},
                        ],
                    },
                ],
            },
        }
        return payload

    # ── daily_report ──────────────────────────────────────

    def daily_report(
        self,
        date: str,
        total_trades: int,
        win_trades: int,
        total_pnl: float,
        total_pnl_pct: float,
        avg_hold_mins: float,
        open_position: Optional[Dict[str, Any]] = None,
        remarks: str = "",
    ) -> Dict[str, Any]:
        """
        每日报告卡片。

        参数:
            date:           报告日期 YYYY-MM-DD
            total_trades:   总交易笔数
            win_trades:     盈利笔数
            total_pnl:      总盈亏金额
            total_pnl_pct:  总盈亏百分比
            avg_hold_mins:  平均持仓时间（分钟）
            open_position:  当前持仓信息字典（可选）
            remarks:        备注（可选）
        """
        emoji    = "📊"
        win_rate = win_trades / total_trades if total_trades > 0 else 0.0
        sign     = "+" if total_pnl >= 0 else ""
        color    = "green" if total_pnl >= 0 else "red"

        lines = [
            f"日期:   {date}",
            f"交易:   {total_trades} 笔  (胜 {win_trades} 笔, 胜率 {win_rate*100:.1f}%)",
            f"总盈亏: {sign}{total_pnl:.4f} ({sign}{total_pnl_pct*100:.2f}%)",
            f"均持仓: {avg_hold_mins:.1f} 分钟",
        ]
        if remarks:
            lines.append(f"备注:   {remarks}")

        ascii_art = self._box(lines)

        # 构建 elements
        elements = [
            {"tag": "markdown", "content": f"```\n{ascii_art}\n```"},
            {"tag": "hr"},
        ]

        # 如有当前持仓，附加一行
        if open_position:
            pos_lines = [
                f"持仓方向: {open_position.get('direction', 'N/A')}",
                f"持仓价格: {self._fmt_price(open_position.get('entry_price', 0))}",
                f"持仓数量: {open_position.get('size', 0):.4f} USDT",
            ]
            pos_art = self._box(pos_lines)
            elements.append({
                "tag": "markdown",
                "content": f"**📌 当前持仓**\n```\n{pos_art}\n```",
            })

        payload = {
            "msg_type": "interactive",
            "card": {
                "header": {
                    "title": {"tag": "plain_text", "content": f"{emoji} 每日报告 {date}", "style": 1},
                    "template": color,
                },
                "elements": elements,
            },
        }
        return payload

    # ── pnl_verification ──────────────────────────────────

    def pnl_verification(
        self,
        method1_pnl: float,
        method2_pnl: float,
        discrepancy: float,    # absolute difference
        mape: float,           # mean absolute percentage error
        trades: List[Dict[str, Any]],
        initial_balance: float,
        final_balance: float,
    ) -> Dict[str, Any]:
        """
        PnL 双重验证报告卡片。

        方法1: 现金流回放（已平仓交易的已实现盈亏之和）
        方法2: 仓位变化（期末余额 - 期初余额）

        视觉示例：
        ╔══════════════════════════════════════╗
        ║  🔍 PnL 验证报告  ║
        ╠══════════════════════════════════════╣
        ║ 方法1 (现金流): +0.0523 BTC           ║
        ║ 方法2 (余额):   +0.0519 BTC           ║
        ║ 误差:           -0.0004 BTC           ║
        ║ MAPE:           0.77%                 ║
        ╚══════════════════════════════════════╝
        """
        emoji = "🔍"
        lines = [
            f"方法1 (现金流): {method1_pnl:+.6f} BTC",
            f"方法2 (余额):   {method2_pnl:+.6f} BTC",
            f"误差:           {discrepancy:+.6f} BTC",
            f"MAPE:           {mape*100:.3f}%",
            f"期初余额:       {initial_balance:.6f} BTC",
            f"期末余额:       {final_balance:.6f} BTC",
        ]
        ascii_art = self._box(lines)

        status_emoji = "✅" if mape < 0.01 else ("⚠️" if mape < 0.05 else "❌")
        status_text  = "验证通过" if mape < 0.01 else ("误差较大" if mape < 0.05 else "验证失败")

        payload = {
            "msg_type": "interactive",
            "card": {
                "header": {
                    "title": {"tag": "plain_text", "content": f"{emoji} PnL 验证报告", "style": 1},
                    "template": "grey",
                },
                "elements": [
                    {"tag": "markdown", "content": f"```\n{ascii_art}\n```"},
                    {"tag": "hr"},
                    {
                        "tag": "markdown",
                        "content": f"{status_emoji} 状态: **{status_text}**  (MAPE={mape*100:.3f}%)",
                    },
                    {"tag": "hr"},
                    {
                        "tag": "note",
                        "elements": [
                            {"tag": "plain_text", "content": f"时间: {self._ts()}"},
                        ],
                    },
                ],
            },
        }
        return payload

    # ── helper ────────────────────────────────────────────

    @staticmethod
    def _ts() -> str:
        """当前北京时间时间戳字符串（简化实现，使用 datetime.now）"""
        try:
            from datetime import datetime
            from zoneinfo import ZoneInfo
            BEIJING_TZ = ZoneInfo("Asia/Shanghai")
            return datetime.now(BEIJING_TZ).strftime("%Y-%m-%d %H:%M:%S")
        except Exception:
            from datetime import datetime, timezone
            return datetime.now(timezone.utc).strftime("%Y-%m-%d %H:%M:%S (UTC)")


# ═══════════════════════════════════════════════════════════
# PnlVerifier — 双重 PnL 验证
# ═══════════════════════════════════════════════════════════

@dataclass
class ClosedTrade:
    """已平仓交易（用于现金流回放）"""
    pnl: float          # 已实现盈亏
    close_time: int     # 平仓时间戳 ms


class PnlVerifier:
    """
    双重 PnL 验证器。

    方法1 — 现金流回放（Cash Flow Replay）:
        遍历所有已平仓交易，将每笔交易的已实现盈亏相加。

    方法2 — 仓位变化（Position Change Reconciliation）:
        用期末账户余额减去期初账户余额。

    结果比对两者差异，并计算 MAPE（Mean Absolute Percentage Error）。
    """

    def __init__(self, initial_balance: float):
        """
        参数:
            initial_balance: 期初账户余额（BTC 或 USDT）
        """
        self.initial_balance = initial_balance
        self._method1_pnl: float = 0.0
        self._method2_pnl: float = 0.0
        self._trades: List[ClosedTrade] = []

    # ── 数据录入 ──────────────────────────────────────────

    def add_trade(self, pnl: float, close_time_ms: int) -> None:
        """记录一笔已平仓交易（方法1累加）。"""
        self._trades.append(ClosedTrade(pnl=pnl, close_time=close_time_ms))
        self._method1_pnl += pnl

    def set_final_balance(self, balance: float) -> None:
        """
        设置期末余额（方法2计算用）。
        必须在所有交易录入完成后调用。
        """
        self._method2_pnl = balance - self.initial_balance

    # ── 查询 ──────────────────────────────────────────────

    @property
    def method1_pnl(self) -> float:
        """现金流回放 PnL（已平仓交易盈亏之和）。"""
        return self._method1_pnl

    @property
    def method2_pnl(self) -> float:
        """仓位变化 PnL（期末 - 期初）。"""
        return self._method2_pnl

    @property
    def discrepancy(self) -> float:
        """两种方法的绝对差异。"""
        return self._method1_pnl - self._method2_pnl

    @property
    def mape(self) -> float:
        """
        Mean Absolute Percentage Error。
        以 method1_pnl 为基准计算相对误差。
        """
        if abs(self._method1_pnl) < 1e-12:
            # 若 method1 为零，转为使用 method2 估算
            return abs(self.discrepancy) / (abs(self._method2_pnl) + 1e-12)
        return abs(self.discrepancy) / abs(self._method1_pnl)

    @property
    def is_valid(self) -> bool:
        """MAPE < 1% 视为验证通过。"""
        return self.mape < 0.01

    # ── 报告 ──────────────────────────────────────────────

    def summary(self) -> Dict[str, Any]:
        """返回验证摘要字典。"""
        return {
            "initial_balance": self.initial_balance,
            "method1_pnl":     self._method1_pnl,   # cash flow replay
            "method2_pnl":     self._method2_pnl,   # position change
            "discrepancy":     self.discrepancy,
            "mape":            self.mape,
            "is_valid":        self.is_valid,
            "num_trades":      len(self._trades),
        }

    def verify_and_report(self, final_balance: float) -> Dict[str, Any]:
        """
        完整验证流程：
        1. 累加所有已平仓交易的 pnl（方法1）
        2. 计算期末 - 期初（方法2）
        3. 计算误差
        4. 返回摘要

        返回:
            包含验证结果和飞书 payload 的字典
        """
        self.set_final_balance(final_balance)
        fmt = FeishuFormatter()
        card_payload = fmt.pnl_verification(
            method1_pnl=self._method1_pnl,
            method2_pnl=self._method2_pnl,
            discrepancy=self.discrepancy,
            mape=self.mape,
            trades=[{"pnl": t.pnl, "close_time": t.close_time} for t in self._trades],
            initial_balance=self.initial_balance,
            final_balance=final_balance,
        )
        return {
            "summary": self.summary(),
            "card_payload": card_payload,
        }