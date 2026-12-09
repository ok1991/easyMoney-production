"""整手、现金约束、双边成本的日线回测。

调用方负责将收盘信号后移一日用于 next_open；收盘风控只生成下一交易日
的卖单，绝不倒流至当天开盘。close 模式风控在次日收盘执行，仅作研究对照。
缺失报价只允许以前收盘价估值，不允许成交；默认不模拟涨跌停和市场冲击。
"""

from __future__ import annotations

from collections import defaultdict
from collections.abc import Callable

import numpy as np
import pandas as pd

from core.corporate_actions import CorporateAction, cash_entitlement, market_activity, validate_actions


ENGINE_VERSION = "3.2-close-entry-rule"


def _atr(high: pd.DataFrame, low: pd.DataFrame, close: pd.DataFrame, n: int) -> pd.DataFrame:
    prev_close = close.ffill().shift(1)
    true_range = pd.DataFrame(
        np.fmax.reduce([
            (high - low).to_numpy(dtype=float),
            (high - prev_close).abs().to_numpy(dtype=float),
            (low - prev_close).abs().to_numpy(dtype=float),
        ]),
        index=high.index, columns=high.columns,
    )
    return true_range.rolling(n).mean()


def run_backtest(
    prices: dict[str, pd.DataFrame],
    signal: pd.DataFrame,
    *,
    initial_capital: float = 10_000,
    lot_size: int = 100,
    commission_pct: float = 0.0,
    slippage_pct: float = 0.0,
    min_commission: float = 0.0,
    rebalance_execution: str = "close",
    rebalance_days: int = 5,
    rebalance_offset: int = 0,
    rebalance_dates: pd.DatetimeIndex | None = None,
    allow_add: bool = False,
    allow_trim: bool = False,
    max_weight_per_code: float = 0.5,
    max_weight_by_code: dict[str, float] | None = None,
    atr_n: int = 14,
    atr_stop_mult: float | None = 2.0,
    drawdown_brake: float | None = 0.15,
    brake_cooldown_days: int = 15,
    trail_mult: float | None = None,
    breakeven_arm: float | None = None,
    start_date: str | pd.Timestamp | None = None,
    corporate_actions: tuple[CorporateAction, ...] = (),
    price_basis: str = "unspecified",
    dividend_cash_delay: int = 1,
    max_positions: int | None = None,
    close_exit_rule: Callable[[int, np.ndarray, np.ndarray], dict[int, str]] | None = None,
    close_entry_rule: Callable[[int, np.ndarray, dict[int, str], bool], dict[int, float]] | None = None,
) -> tuple[pd.Series, pd.DataFrame]:
    """start_date 前只预热指标，不交易；权重合计超过 1 时按比例缩至 1。"""
    if not np.isfinite(initial_capital) or initial_capital <= 0:
        raise ValueError("initial_capital 必须为正数")
    for name, value in (("lot_size", lot_size), ("rebalance_days", rebalance_days), ("atr_n", atr_n), ("brake_cooldown_days", brake_cooldown_days)):
        if not isinstance(value, (int, np.integer)) or value < 1:
            raise ValueError(f"{name} 必须为正整数")
    if not isinstance(rebalance_offset, (int, np.integer)) or not 0 <= rebalance_offset < rebalance_days:
        raise ValueError("rebalance_offset 必须在 [0, rebalance_days) 内")
    for name, value in (("commission_pct", commission_pct), ("slippage_pct", slippage_pct)):
        if not np.isfinite(value) or not 0 <= value < 1:
            raise ValueError(f"{name} 必须在 [0, 1) 内")
    if not np.isfinite(min_commission) or min_commission < 0:
        raise ValueError("min_commission 不能为负")
    for name, value in (("atr_stop_mult", atr_stop_mult), ("trail_mult", trail_mult), ("drawdown_brake", drawdown_brake)):
        if value is not None and (not np.isfinite(value) or value <= 0):
            raise ValueError(f"{name} 必须为正数或 None")
    if drawdown_brake is not None and drawdown_brake > 1:
        raise ValueError("drawdown_brake 不能超过 1")
    if rebalance_execution not in {"close", "next_open"}:
        raise ValueError("rebalance_execution 只允许 close/next_open")
    if price_basis not in {"unspecified", "raw", "adjusted"}:
        raise ValueError("price_basis只允许unspecified/raw/adjusted")
    if type(dividend_cash_delay) is not int or dividend_cash_delay < 0:
        raise ValueError("dividend_cash_delay必须为非负整数")
    if max_positions is not None and (type(max_positions) is not int or max_positions < 1):
        raise ValueError("max_positions必须为正整数或None")
    if not isinstance(allow_add, (bool, np.bool_)) or not isinstance(allow_trim, (bool, np.bool_)):
        raise ValueError("allow_add 和 allow_trim 必须为布尔值")
    if close_exit_rule is not None:
        if not callable(close_exit_rule) or rebalance_execution != "next_open":
            raise ValueError("收盘退出规则必须可调用且仅用于next_open")
        if any(value is not None for value in (atr_stop_mult, trail_mult, drawdown_brake)):
            raise ValueError("收盘退出接口不能与旧ATR、跟踪止损或回撤熔断混用")
    if close_entry_rule is not None and (
        not callable(close_entry_rule) or close_exit_rule is None or rebalance_execution != "next_open"
    ):
        raise ValueError("收盘重入接口须可调用、与收盘退出接口配对且仅用于next_open")
    required = {"high", "low", "close"}
    if rebalance_execution == "next_open":
        required.add("open")
    if not required.issubset(prices):
        raise ValueError(f"缺少行情字段: {sorted(required - prices.keys())}")
    close_raw = prices["close"].sort_index()
    if close_raw.empty or close_raw.index.has_duplicates or close_raw.columns.has_duplicates:
        raise ValueError("收盘面板不能为空，日期和代码不得重复")
    codes = list(close_raw.columns)
    actions = validate_actions(corporate_actions, codes)
    if actions and (price_basis != "raw" or rebalance_execution != "next_open"):
        raise ValueError("公司行动账须明确使用原始价格和next_open，防止在复权价上重复调整")
    if actions and (atr_stop_mult is not None or trail_mult is not None):
        raise ValueError("原始价事件账不支持未复权ATR/价格跟踪止损；请使用因果总回报信号退出")
    panels = {}
    for field in required:
        panel = prices[field]
        if panel.index.has_duplicates or panel.columns.has_duplicates:
            raise ValueError(f"{field} 存在重复日期或代码")
        panel = panel.reindex(index=close_raw.index, columns=codes).astype(float)
        if np.isinf(panel.to_numpy()).any() or (panel <= 0).any().any():
            raise ValueError(f"{field} 报价必须为正有限数或缺失值")
        panels[field] = panel
    if signal.index.has_duplicates or signal.columns.has_duplicates or not set(signal.columns).issubset(codes):
        raise ValueError("信号日期/代码重复，或含未知代码")
    signal = signal.reindex(index=close_raw.index, columns=codes).fillna(0.0).astype(float)
    if not np.isfinite(signal.to_numpy()).all() or ((signal < 0) | (signal > 1)).any().any():
        raise ValueError("单标的信号权重必须在 [0, 1] 内且有限")
    caps = np.array([(max_weight_by_code or {}).get(code, max_weight_per_code) for code in codes], dtype=float)
    if not np.isfinite(caps).all() or ((caps < 0) | (caps > 1)).any():
        raise ValueError("仓位上限必须在 [0, 1] 内")
    start_index = 0 if start_date is None else int(close_raw.index.searchsorted(pd.Timestamp(start_date)))
    if start_index >= len(close_raw):
        raise ValueError("start_date 后没有行情")
    scheduled = None
    if rebalance_dates is not None:
        if rebalance_dates.has_duplicates or not rebalance_dates.isin(close_raw.index[start_index:]).all():
            raise ValueError("显式调仓日期必须唯一且位于交易区间")
        scheduled = close_raw.index.isin(rebalance_dates)

    activity = market_activity(prices, actions).reindex_like(close_raw).to_numpy(dtype=bool)
    valuation = panels["close"].combine_first(panels["open"]) if rebalance_execution == "next_open" else panels["close"]
    historical_marks = valuation.where(activity).ffill().fillna(0.0).to_numpy(dtype=float)
    last_mark = historical_marks[start_index - 1].copy() if start_index > 0 else np.zeros(len(codes))
    observed_close = panels["close"].to_numpy(dtype=float)
    trade_v = panels["open" if rebalance_execution == "next_open" else "close"].to_numpy(dtype=float)
    atr_v = _atr(panels["high"], panels["low"], close_raw, atr_n).to_numpy(dtype=float)
    signal_v = signal.to_numpy(dtype=float)
    current = np.zeros(len(codes), dtype=np.int64)
    entry_prices = np.full(len(codes), np.nan)
    avg_price = np.zeros(len(codes))
    trail_high = np.zeros(len(codes))
    cash = float(initial_capital)
    peak = cash
    brake_until: int | None = None
    pending_exits: dict[int, str] = {}
    pending_entries: dict[int, float] = {}
    exit_queue_start: dict[str, dict[str, str]] = {}
    exit_queue_end: dict[str, dict[str, str]] = {}
    unfilled_actions: list[dict] = []
    equity_curve: list[float] = []
    exposures: list[float] = []
    trades: list[tuple] = []
    total_commission = 0.0
    total_slippage = 0.0
    entitlements: dict[str, tuple[int, float]] = {}
    receivables: dict[str, float] = {}
    action_ledger: list[dict] = []
    dividend_cash_received = 0.0
    record_events = defaultdict(list)
    effective_events = defaultdict(list)
    payment_events = defaultdict(list)
    columns = {code: position for position, code in enumerate(codes)}
    for action in actions:
        record_events[action.record_date].append(action)
        effective_events[action.effective_date].append(action)
        if action.payment_date is not None:
            side = "left" if dividend_cash_delay == 0 else "right"
            payment_index = int(close_raw.index.searchsorted(pd.Timestamp(action.payment_date), side=side))
            payment_index += max(0, dividend_cash_delay - 1)
            payment_events[payment_index].append(action)

    def record_action(action: CorporateAction, stage: str, idx: int, amount: float, shares_before: int, shares_after: int) -> None:
        action_ledger.append({
            "date": str(close_raw.index[idx].date()), "action_id": action.action_id, "code": action.code,
            "stage": stage, "amount": amount, "shares_before": shares_before, "shares_after": shares_after,
            "source_ids": list(action.source_ids),
        })

    def execute(col: int, quantity: int, side: str, reason: str, idx: int) -> None:
        nonlocal cash, total_commission, total_slippage
        reference = float(trade_v[idx, col])
        price = reference * (1 + slippage_pct if side == "buy" else 1 - slippage_pct)
        amount = quantity * price
        fee = max(min_commission, amount * commission_pct)
        if side == "buy":
            avg_price[col] = (current[col] * avg_price[col] + amount + fee) / (current[col] + quantity)
            if current[col] == 0:
                trail_high[col] = price
                entry_prices[col] = price
            current[col] += quantity
            cash -= amount + fee
        else:
            current[col] -= quantity
            cash += amount - fee
            if current[col] == 0:
                avg_price[col] = 0.0
                trail_high[col] = 0.0
                executed_exits[col] = reason
        total_commission += fee
        total_slippage += quantity * abs(price - reference)
        trades.append((close_raw.index[idx], codes[col], side, quantity, price, amount, reason))

    for idx in range(start_index, len(close_raw)):
        executed_exits: dict[int, str] = {}
        entry_prices.fill(np.nan)
        today = str(close_raw.index[idx].date())
        exit_queue_start[today] = {
            codes[col]: reason for col, reason in pending_exits.items()
        }
        for action in effective_events[today]:
            col = columns[action.code]
            if action.kind == "cash_dividend":
                eligible_shares, amount = entitlements.get(action.action_id, (0, 0.0))
                if amount:
                    receivables[action.action_id] = amount
                    record_action(action, "receivable", idx, amount, eligible_shares, eligible_shares)
                rate = float(action.cash_per_share)
                if last_mark[col] > 0:
                    if last_mark[col] <= rate:
                        raise ValueError("除息参考价格不为正，检查分红单位与原始报价")
                    last_mark[col] -= rate
                avg_price[col] -= rate if current[col] else 0
                trail_high[col] = max(0.0, trail_high[col] - rate)
            else:
                old_shares = int(current[col])
                new_shares = old_shares * action.multiplier
                if new_shares > np.iinfo(np.int64).max:
                    raise ValueError("拆分份数超出整数容量")
                current[col] = new_shares
                avg_price[col] /= action.multiplier
                trail_high[col] /= action.multiplier
                last_mark[col] /= action.multiplier
                if old_shares:
                    record_action(action, "split", idx, 0.0, old_shares, new_shares)
        # 除息先形成应收款，直到约定的可用开盘才变为现金，不能提前拿红利买入。
        for action in payment_events[idx]:
            amount = receivables.pop(action.action_id, 0.0)
            if amount:
                cash += amount
                dividend_cash_received += amount
                eligible_shares = entitlements[action.action_id][0]
                record_action(action, "payment", idx, amount, eligible_shares, eligible_shares)
        outstanding = float(sum(receivables.values()))
        trade_row = trade_v[idx]
        # 成交量仅验证回放的开盘报价是否真实有成交，不用于提前选择交易方向。
        available = activity[idx] & np.isfinite(trade_row) & (trade_row > 0)
        mark = np.where(available, trade_row, last_mark)
        if brake_until is not None and idx >= brake_until and "brake" not in pending_exits.values():
            brake_until = None
            # 熔断冷却结束重置风控高水位，避免旧峰值导致永久反复清仓；报告回撤仍按全程计算。
            peak = cash + float(current @ mark) + outstanding

        blocked = set(pending_exits)
        for col, reason in list(pending_exits.items()):
            if available[col]:
                if current[col] > 0:
                    execute(col, int(current[col]), "sell", reason, idx)
                del pending_exits[col]
            elif current[col] > 0:
                # 真实退出队列因缺价未成交；保留在队列里，下一可成交日续办。
                unfilled_actions.append(
                    {
                        "date": today,
                        "code": codes[col],
                        "side": "sell",
                        "reason": reason,
                        "kind": "exit",
                        "target_weight": 0.0,
                        "current_shares": int(current[col]),
                        "blocked_by": "missing_price",
                    }
                )

        rebalance_today = bool(scheduled[idx]) if scheduled is not None else (idx - start_index) % rebalance_days == rebalance_offset
        entry_today = bool(pending_entries) and not rebalance_today
        if (rebalance_today or entry_today) and brake_until is None:
            target = np.minimum(signal_v[idx], caps) if rebalance_today else np.zeros(len(codes))
            if entry_today:
                for col, weight in pending_entries.items():
                    target[col] = weight
            if target.sum() > 1:
                target = target / target.sum()
            for col in blocked:
                target[col] = 0.0
            opening_equity = cash + float(current @ mark) + outstanding
            actual_weight = np.divide(
                current * mark,
                opening_equity,
                out=np.zeros(len(codes), dtype=float),
                where=opening_equity > 0,
            )
            lot_weight = np.divide(
                lot_size * mark,
                opening_equity,
                out=np.full(len(codes), np.inf, dtype=float),
                where=opening_equity > 0,
            )
            intended = ((target > 0) & (current == 0)) | ((target <= 0) & (current > 0))
            intended |= (
                (target > 0)
                & (current > 0)
                & (np.abs(target - actual_weight) > lot_weight * 0.5)
            )
            if blocked:
                intended[list(blocked)] = False
            for col in np.flatnonzero(intended & ~available).tolist():
                if target[col] <= 0 or target[col] < actual_weight[col]:
                    side = "sell"
                else:
                    side = "buy"
                unfilled_actions.append(
                    {
                        "date": today,
                        "code": codes[col],
                        "side": side,
                        "reason": "rebalance" if rebalance_today else "close_entry",
                        "kind": "rebalance",
                        "target_weight": float(target[col]),
                        "current_shares": int(current[col]),
                        "blocked_by": "missing_price",
                    }
                )
            desired = current.copy()
            # 重入只补零持仓名额，不借新买入机会重新配平原有仓位。
            adjustable = available if rebalance_today else available & (current == 0) & (target > 0)
            affordable = np.floor(
                opening_equity / (trade_row[adjustable] * (1 + slippage_pct)) / lot_size
            ) * lot_size
            desired[adjustable] = np.minimum(
                np.floor(target[adjustable] * opening_equity / (trade_row[adjustable] * (1 + slippage_pct)) / lot_size) * lot_size,
                affordable,
            ).astype(np.int64)
            diff = desired - current
            if not allow_add or not allow_trim:
                kept = (current > 0) & (target > 0)
                if not allow_add:
                    diff = np.where(kept, np.minimum(diff, 0), diff)
                if not allow_trim:
                    diff = np.where(kept, np.maximum(diff, 0), diff)
            for col in np.flatnonzero((diff < 0) & available).tolist():
                execute(col, int(-diff[col]), "sell", "rebalance", idx)
            buy_order = sorted(np.flatnonzero((diff > 0) & available).tolist(), key=lambda col: diff[col], reverse=True)
            for col in buy_order:
                if max_positions is not None and current[col] == 0 and np.count_nonzero(current) >= max_positions:
                    continue
                unit_cost = trade_row[col] * (1 + slippage_pct) * lot_size
                slots = max(0, min(int((cash - min_commission) // unit_cost), int(cash // (unit_cost * (1 + commission_pct)))))
                quantity = min(int(diff[col]), slots * lot_size)
                if quantity > 0:
                    execute(col, quantity, "buy", "rebalance" if rebalance_today else "close_entry", idx)
        # 未成交请求不跨日沿用，必须由本日收盘重新确认；正常检查也覆盖旧请求。
        pending_entries = {}

        observed_today = activity[idx] & np.isfinite(observed_close[idx])
        last_mark = np.where(observed_today, observed_close[idx], mark)
        equity = cash + float(current @ last_mark) + outstanding
        if cash < -1e-7 or equity <= 0 or not np.isfinite(equity):
            raise RuntimeError("回测现金/权益 invariant 失败")
        equity_curve.append(equity)
        exposures.append(float(current @ last_mark) / equity)
        peak = max(peak, equity)
        for action in record_events[today]:
            if action.kind == "cash_dividend":
                quantity = int(current[columns[action.code]])
                amount = cash_entitlement(quantity, action.cash_per_share)
                entitlements[action.action_id] = (quantity, amount)
                if quantity:
                    record_action(action, "entitlement", idx, amount, quantity, quantity)

        # 收盘信息只能排队为下一根 K 线的订单，避免 next_open 读到当日收盘的前视。
        if close_exit_rule is not None:
            exits = close_exit_rule(idx, current.copy(), entry_prices.copy())
            if not isinstance(exits, dict):
                raise ValueError("收盘退出规则必须返回列号到原因的字典")
            for col, reason in exits.items():
                if type(col) is not int or not 0 <= col < len(codes) or current[col] <= 0:
                    raise ValueError("收盘退出只能请求卖出实际正持仓")
                if not isinstance(reason, str) or not reason.strip():
                    raise ValueError("收盘退出原因必须为非空文字")
                pending_exits.setdefault(col, reason)
        if close_entry_rule is not None:
            requests = close_entry_rule(idx, current.copy(), executed_exits.copy(), rebalance_today)
            if not isinstance(requests, dict):
                raise ValueError("收盘重入规则必须返回列号到权重的字典")
            for col, weight in requests.items():
                if type(col) is not int or not 0 <= col < len(codes) or current[col] != 0:
                    raise ValueError("收盘重入只能请求买入实际零持仓")
                if isinstance(weight, (bool, np.bool_)) or not isinstance(weight, (int, float, np.integer, np.floating)):
                    raise ValueError("收盘重入权重须为数值")
                if not np.isfinite(weight) or not 0 < weight <= caps[col]:
                    raise ValueError("收盘重入权重须为正且不超过单标的上限")
                pending_entries[col] = float(weight)
            if sum(pending_entries.values()) > 1:
                raise ValueError("收盘重入请求总预算超过100%")
        if brake_until is None and drawdown_brake is not None and equity / peak - 1 <= -drawdown_brake:
            brake_until = idx + brake_cooldown_days
            pending_exits.update({int(col): "brake" for col in np.flatnonzero(current > 0)})
        for col in np.flatnonzero(current > 0).tolist():
            if col in pending_exits or not observed_today[col]:
                continue
            price = observed_close[idx, col]
            trail_high[col] = max(trail_high[col], price)
            # 保本线不依赖 ATR：收盘浮盈达到门槛后，再跌回持仓成本就排队下一开盘卖出。
            if breakeven_arm is not None and price <= avg_price[col] and trail_high[col] >= avg_price[col] * (1 + breakeven_arm):
                pending_exits[col] = "breakeven"
                continue
            if not np.isfinite(atr_v[idx, col]):
                continue
            base_stop = -np.inf if atr_stop_mult is None else avg_price[col] - atr_stop_mult * atr_v[idx, col]
            trail_stop = -np.inf if trail_mult is None else trail_high[col] - trail_mult * atr_v[idx, col]
            if price < max(base_stop, trail_stop):
                pending_exits[col] = "trail_stop" if trail_stop > base_stop else "atr_stop"
        exit_queue_end[today] = {
            codes[col]: reason for col, reason in pending_exits.items()
        }

    equity_series = pd.Series(equity_curve, index=close_raw.index[start_index:], name="equity")
    equity_series.attrs.update(
        initial_capital=float(initial_capital), valuation_start=equity_series.index[0],
        total_commission=total_commission, total_slippage=total_slippage,
        average_exposure=float(np.mean(exposures)), active_days=int(np.count_nonzero(exposures)),
        engine_version=ENGINE_VERSION,
        price_basis=price_basis, corporate_action_count=len(actions), dividend_cash_delay=dividend_cash_delay,
        max_positions=max_positions,
        action_ledger=action_ledger, dividend_cash_received=dividend_cash_received,
        receivables_end=float(sum(receivables.values())), cash_end=float(cash),
        positions_end={code: int(current[column]) for column, code in enumerate(codes)},
        exit_queue_start=exit_queue_start, exit_queue_end=exit_queue_end,
        unfilled_actions=unfilled_actions,
    )
    if close_entry_rule is not None:
        equity_series.attrs["pending_close_entries"] = {
            codes[column]: weight for column, weight in pending_entries.items()
        }
    trades_frame = pd.DataFrame(trades, columns=["date", "code", "side", "shares", "price", "amount", "reason"])
    return equity_series, trades_frame
