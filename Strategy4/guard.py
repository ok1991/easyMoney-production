"""持有期拉伸保护：信号、有效目标、实际账本和下一开盘指令。

保护只在原策略同一代码续持时改变权重，不改变选股、换码或原退出。
所有判断只读取 D-1 收盘及 D-1 收盘实持；D 开盘价只用于撮合和整手数量。
"""

from __future__ import annotations

from dataclasses import dataclass, field
from math import floor
from typing import Any

import numpy as np
import pandas as pd

from config import held_guard_layer_factors
from core.corporate_actions import cash_entitlement, market_activity, validate_actions
from core.metrics import compute_metrics
from core.trading_calendar import next_session as calendar_next_session
from strategy import _execute_fallback_target, _make_fallback_target


EXIT_REASONS = {"ma20_break", "third_ma20_break", "third_tail_stop", "profit_trail"}

# 执行日口径：2026-12-09 收盘信号起对应执行日 2026-12-10，正式启用持有期拉伸保护。
# 此前执行日一律不介入，保证已发布历史不被改写。
STRATEGY4_CUTOVER = "2026-12-10"


@dataclass(frozen=True)
class StretchMasks:
    """原始收盘信号与按执行日平移后的信号。"""

    raw_condition: pd.DataFrame
    raw_valid: pd.DataFrame
    raw_equal: pd.DataFrame
    raw_stretch: pd.DataFrame
    raw_close: pd.DataFrame
    raw_ma: pd.DataFrame
    raw_threshold: pd.DataFrame
    raw_max_stretch: pd.DataFrame
    condition: pd.DataFrame
    valid: pd.DataFrame
    equal: pd.DataFrame
    stretch: pd.DataFrame
    close: pd.DataFrame
    ma: pd.DataFrame
    threshold: pd.DataFrame
    max_stretch: pd.DataFrame


@dataclass
class DayLedger:
    date: pd.Timestamp
    positions_before: dict[str, int]
    positions_after: dict[str, int]
    cash_before: float
    cash_after: float
    opening_equity: float
    equity: float
    fills: list[dict[str, Any]]


@dataclass
class EffectiveTarget:
    target: pd.DataFrame
    change_dates: pd.DatetimeIndex
    evaluations: list[dict[str, Any]]
    events: list[dict[str, Any]]
    states: dict[str, str]


@dataclass(frozen=True)
class GuardTransition:
    """保护状态机的一次转移；目标权重是期望，actual_state 是已完成的实持状态。"""

    action: str
    actual_state: str
    desired_state: str
    target_weight: float
    eligible: bool
    reason: str
    pending_exit: str | None


@dataclass
class GuardRun:
    baseline_equity: pd.Series
    baseline_trades: pd.DataFrame
    baseline_signal: pd.DataFrame
    candidate_equity: pd.Series
    candidate_trades: pd.DataFrame
    effective_target: pd.DataFrame
    change_dates: pd.DatetimeIndex
    evaluations: list[dict[str, Any]]
    events: list[dict[str, Any]]
    baseline_ledger: dict[pd.Timestamp, DayLedger]
    candidate_ledger: dict[pd.Timestamp, DayLedger]
    masks: StretchMasks
    config: dict[str, Any]
    start: pd.Timestamp
    end: pd.Timestamp
    # 持有期保护唯一生效边界；None 表示从 start 起全程启用（独立执行端）。
    guard_start: pd.Timestamp | None
    ledger_error: float
    unfilled_actions: list[dict[str, Any]]
    states: dict[str, str]


def _positive_rolling_mean(panel: pd.DataFrame, window: int) -> pd.DataFrame:
    return panel.rolling(window, min_periods=window).mean()


def stretch_masks(ohlc: dict[str, pd.DataFrame], config: dict[str, Any]) -> StretchMasks:
    """构造主仓 MA60×1.30、中行 MA20×1.05 的严格拉伸信号。

    收盘或均线缺失、窗口不足时 valid=False；等于边界时 equal=True 但不触发。
    返回的 condition/valid/equal 已平移到执行日 D，即 D 使用 D-1 收盘。
    """
    close = ohlc["close"]
    activity = market_activity(ohlc)
    clean = close.where(activity & close.gt(0))
    primary, third = config["locked_daily"], config["third_choice"]
    bank = str(third["code"])
    if bank not in clean.columns:
        raise ValueError("601988 必须在行情面板中")

    main_ma = _positive_rolling_mean(clean, int(primary["trend_fast"]))
    bank_ma = _positive_rolling_mean(clean[[bank]], int(third["ma_exit"]))[bank]
    ma = main_ma.copy()
    ma[bank] = bank_ma

    max_stretch = pd.DataFrame(
        float(primary["max_stretch"]),
        index=clean.index,
        columns=clean.columns,
    )
    max_stretch[bank] = float(third["entry_ma20_stretch_max"])
    threshold = ma * (1.0 + max_stretch)
    stretch = clean / ma - 1.0
    valid = clean.notna() & ma.notna() & threshold.notna() & clean.gt(0) & ma.gt(0)
    # 先识别浮点噪声内的等边界，再判严格大于；否则 3.99 与 3.9899999999999993
    # 会被 gt 误判为突破，公开层舍入后却变成相等的两个数。
    equal = valid & np.isclose(
        clean.to_numpy(dtype=float),
        threshold.to_numpy(dtype=float),
        rtol=0.0,
        atol=1e-12,
    )
    triggered = valid & clean.gt(threshold) & ~equal

    def shifted(frame: pd.DataFrame) -> pd.DataFrame:
        return frame.shift(1, fill_value=False)

    def shifted_number(frame: pd.DataFrame) -> pd.DataFrame:
        return frame.shift(1)

    return StretchMasks(
        raw_condition=triggered,
        raw_valid=valid,
        raw_equal=equal,
        raw_stretch=stretch,
        raw_close=clean,
        raw_ma=ma,
        raw_threshold=threshold,
        raw_max_stretch=max_stretch,
        condition=shifted(triggered),
        valid=shifted(valid),
        equal=shifted(equal),
        stretch=shifted_number(stretch),
        close=shifted_number(clean),
        ma=shifted_number(ma),
        threshold=shifted_number(threshold),
        max_stretch=shifted_number(max_stretch),
    )


def _single_position(positions: dict[str, int]) -> str | None:
    positive = [code for code, shares in positions.items() if shares > 0]
    if len(positive) > 1:
        raise AssertionError(f"单一账户出现多持仓: {positions}")
    return positive[0] if positive else None


def _fill_fee(amount: float, costs: dict[str, Any]) -> float:
    return max(float(costs.get("min_commission", 0.0)), amount * float(costs["commission_pct"]))


def _odd_lot_sell_allowed(
    *,
    side: str,
    code: str,
    shares: int,
    held_before: int,
    lot_size: int,
    corporate_odd: set[str],
) -> bool:
    """公司行动余仓允许全卖或减到整手；普通持仓仍必须整手。"""
    if side != "sell" or code not in corporate_odd or shares > held_before:
        return False
    remaining = held_before - shares
    return shares == held_before or remaining % lot_size == 0


def reconstruct_ledger(
    equity: pd.Series,
    trades: pd.DataFrame,
    ohlc: dict[str, pd.DataFrame],
    config: dict[str, Any],
    *,
    target: pd.DataFrame | None = None,
    change_dates: pd.DatetimeIndex | None = None,
    max_positions: int = 1,
    corporate_actions: tuple[Any, ...] = (),
    dividend_cash_delay: int = 1,
    price_basis: str = "unspecified",
) -> tuple[dict[pd.Timestamp, DayLedger], float]:
    """按真实成交重建逐日持仓/现金，并核对引擎权益和期末账本。

    账本只使用 raw 行情与公司行动台账：拆分改变股数、分红先形成应收红利，
    到账日才转现金。这样复权价不会在撮合/估值处被重复调整。
    """
    costs = config["costs"]
    lot_size = int(costs["lot_size"])
    commission_pct = float(costs["commission_pct"])
    min_commission = float(costs.get("min_commission", 0.0))
    slippage_pct = float(costs.get("slippage_pct", 0.0))
    close = ohlc["close"]
    open_panel = ohlc["open"]
    actions = validate_actions(tuple(corporate_actions), list(close.columns))
    if actions and price_basis != "raw":
        raise ValueError("公司行动账本必须明确使用原始价格")
    if type(dividend_cash_delay) is not int or dividend_cash_delay < 0:
        raise ValueError("dividend_cash_delay必须为非负整数")
    activity = market_activity(ohlc, actions)
    record_events: dict[str, list[Any]] = {}
    effective_events: dict[str, list[Any]] = {}
    payment_events: dict[pd.Timestamp, list[Any]] = {}
    for action in actions:
        record_events.setdefault(action.record_date, []).append(action)
        effective_events.setdefault(action.effective_date, []).append(action)
        if action.payment_date is not None:
            side = "left" if dividend_cash_delay == 0 else "right"
            payment_index = int(
                close.index.searchsorted(pd.Timestamp(action.payment_date), side=side)
            )
            payment_index += max(0, dividend_cash_delay - 1)
            if payment_index < len(close.index):
                payment_events.setdefault(close.index[payment_index], []).append(action)
    change_set = set(pd.DatetimeIndex(change_dates)) if change_dates is not None else None
    frame = trades.copy()
    if frame.empty:
        frame = pd.DataFrame(columns=["date", "code", "side", "shares", "price", "amount", "reason"])
    frame["date"] = pd.to_datetime(frame["date"], errors="raise")
    grouped = {date: group for date, group in frame.groupby("date", sort=False)}
    positions: dict[str, int] = {}
    cash = float(costs["initial_capital"])
    # 与 core/engine.py 的 last_mark 初始化保持同源：估值面板在 equity 首日前一根 K 线
    # 之前做有效成交回填，避免用 2015 年价格或 0 初始化 2024 年后上市的标的。
    valuation = close.combine_first(open_panel)
    historical_marks = valuation.where(activity).ffill().fillna(0.0)
    start_index = int(close.index.get_loc(pd.Timestamp(equity.index[0])))
    if start_index > 0:
        initial_row = historical_marks.iloc[start_index - 1]
        marks = {code: float(initial_row[code]) for code in close.columns}
    else:
        marks = {code: 0.0 for code in close.columns}
    receivables: dict[str, float] = {}
    entitlements: dict[str, tuple[int, float]] = {}
    corporate_odd: set[str] = set()
    ledger: dict[pd.Timestamp, DayLedger] = {}
    max_error = 0.0

    for date in equity.index:
        date = pd.Timestamp(date)
        # 公司行动先于当日开盘成交：拆分改股数，分红降除息参考价。
        for action in effective_events.get(str(date.date()), []):
            column = str(action.code)
            if action.kind == "cash_dividend":
                eligible_shares, amount = entitlements.get(action.action_id, (0, 0.0))
                if amount:
                    receivables[action.action_id] = amount
                rate = float(action.cash_per_share)
                if marks[column] > 0:
                    if marks[column] <= rate:
                        raise AssertionError(f"{date.date()} {column} 除息参考价格不为正")
                    marks[column] -= rate
            else:
                old_shares = int(positions.get(column, 0))
                positions[column] = old_shares * int(action.multiplier)
                if positions[column] == 0:
                    del positions[column]
                elif positions[column] % lot_size:
                    corporate_odd.add(column)
                marks[column] /= int(action.multiplier)
        for action in payment_events.get(date, []):
            amount = receivables.pop(action.action_id, 0.0)
            if amount:
                cash += amount
        before = dict(positions)
        cash_before = cash
        outstanding = float(sum(receivables.values()))
        open_available = activity.loc[date] & open_panel.loc[date].notna() & open_panel.loc[date].gt(0)
        opening_marks = {
            code: float(open_panel.at[date, code])
            if bool(open_available.get(code, False))
            else float(marks.get(code, 0.0))
            for code in set(before) | set(marks)
        }
        opening_equity = cash_before + sum(
            shares * float(opening_marks.get(code, 0.0)) for code, shares in before.items()
        ) + outstanding
        if not np.isfinite(opening_equity):
            raise AssertionError(f"{date.date()} 开盘权益不是有限数")
        day_fills: list[dict[str, Any]] = []
        sold_all: set[str] = set()
        for row in grouped.get(date, pd.DataFrame()).itertuples(index=False):
            code = str(row.code)
            shares = int(row.shares)
            side = str(row.side)
            if side not in {"buy", "sell"}:
                raise AssertionError(f"{date.date()} 未知成交方向 {side}")
            if not bool(activity.at[date, code]):
                raise AssertionError(f"{date.date()} {code} 无成交活动")
            held_before = int(positions.get(code, 0))
            # 公司行动（拆分）可能留下非整手持仓；此时允许全卖，或减仓后余仓回归整手。
            odd_sell = _odd_lot_sell_allowed(
                side=side,
                code=code,
                shares=shares,
                held_before=held_before,
                lot_size=lot_size,
                corporate_odd=corporate_odd,
            )
            if shares <= 0 or (shares % lot_size != 0 and not odd_sell):
                raise AssertionError(f"{date.date()} {code} 数量不是整手: {shares}")
            reference = float(open_panel.at[date, code])
            expected_price = reference * (1.0 + (slippage_pct if side == "buy" else -slippage_pct))
            if abs(float(row.price) - expected_price) > 1e-9:
                raise AssertionError(f"{date.date()} {code} 成交价与开盘价不一致")
            amount = float(row.amount)
            if abs(amount - shares * float(row.price)) > 1e-7:
                raise AssertionError(f"{date.date()} {code} 成交金额不一致")
            fee = _fill_fee(amount, costs)
            reason = str(row.reason)
            if side == "buy":
                if target is not None and float(target.at[date, code]) <= 0:
                    raise AssertionError(f"{date.date()} {code} 无目标却买入")
                if reason == "rebalance" and change_set is not None and date not in change_set:
                    raise AssertionError(f"{date.date()} {code} 非变化日却调仓买入")
                positions[code] = positions.get(code, 0) + shares
                cash -= amount + fee
            else:
                held = positions.get(code, 0)
                if held < shares:
                    raise AssertionError(f"{date.date()} {code} 卖出超过实际持仓")
                if reason in EXIT_REASONS:
                    if shares != held:
                        raise AssertionError(f"{date.date()} {code} 原退出必须全卖")
                    sold_all.add(code)
                if reason == "rebalance" and change_set is not None and date not in change_set:
                    raise AssertionError(f"{date.date()} {code} 非变化日却调仓卖出")
                remaining = held - shares
                if remaining == 0:
                    del positions[code]
                    corporate_odd.discard(code)
                else:
                    positions[code] = remaining
                    if code in corporate_odd and remaining % lot_size == 0:
                        corporate_odd.discard(code)
                cash += amount - fee
            if cash < -1e-7:
                raise AssertionError(f"{date.date()} 现金为负: {cash}")
            if len(positions) > max_positions:
                raise AssertionError(f"{date.date()} 持仓数超过 {max_positions}: {positions}")
            day_fills.append(
                {
                    "code": code,
                    "side": side,
                    "shares": shares,
                    "price": float(row.price),
                    "amount": amount,
                    "commission": fee,
                    "reason": reason,
                }
            )
        for code in sold_all:
            if code in positions:
                raise AssertionError(f"{date.date()} {code} 原退出同日回买")
        observed_today = activity.loc[date] & close.loc[date].notna()
        for code in close.columns:
            if bool(observed_today.get(code, False)):
                marks[code] = float(close.at[date, code])
        outstanding = float(sum(receivables.values()))
        marked = cash + sum(
            shares * float(marks.get(code, 0.0)) for code, shares in positions.items()
        ) + outstanding
        if not np.isfinite(marked):
            raise AssertionError(f"{date.date()} 收盘权益不是有限数")
        error = abs(marked - float(equity.at[date]))
        max_error = max(max_error, error)
        if error > 1e-6:
            raise AssertionError(f"{date.date()} 账本权益误差 {error:.9f}")
        for action in record_events.get(str(date.date()), []):
            if action.kind == "cash_dividend":
                quantity = int(positions.get(str(action.code), 0))
                entitlements[action.action_id] = (
                    quantity,
                    cash_entitlement(quantity, action.cash_per_share),
                )
        ledger[date] = DayLedger(
            date=date,
            positions_before=before,
            positions_after=dict(positions),
            cash_before=cash_before,
            cash_after=cash,
            opening_equity=float(opening_equity),
            equity=float(equity.at[date]),
            fills=day_fills,
        )

    expected_cash = float(equity.attrs.get("cash_end", cash))
    if abs(cash - expected_cash) > 1e-7:
        raise AssertionError(f"期末现金不一致: {cash} != {expected_cash}")
    expected_receivables = float(equity.attrs.get("receivables_end", sum(receivables.values())))
    if abs(sum(receivables.values()) - expected_receivables) > 1e-7:
        raise AssertionError(
            f"期末应收红利不一致: {sum(receivables.values())} != {expected_receivables}"
        )
    expected_positions = {
        code: int(shares)
        for code, shares in (equity.attrs.get("positions_end") or {}).items()
        if int(shares)
    }
    if positions != expected_positions:
        raise AssertionError(f"期末持仓不一致: {positions} != {expected_positions}")
    return ledger, max_error


def _guard_snapshot_values(
    masks: StretchMasks,
    date: pd.Timestamp,
    code: str | None,
    *,
    shifted: bool = False,
) -> dict[str, Any]:
    prefix = "" if shifted else "raw_"
    close_frame = getattr(masks, f"{prefix}close")
    if code is None or code not in close_frame.columns:
        return {
            "valid": False,
            "condition": False,
            "equal": False,
            "close": None,
            "ma": None,
            "threshold": None,
            "stretch": None,
            "max_stretch": None,
        }

    def number(frame: pd.DataFrame) -> float | None:
        value = frame.at[date, code]
        return float(value) if pd.notna(value) and np.isfinite(float(value)) else None

    return {
        "valid": bool(getattr(masks, f"{prefix}valid").at[date, code]),
        "condition": bool(getattr(masks, f"{prefix}condition").at[date, code]),
        "equal": bool(getattr(masks, f"{prefix}equal").at[date, code]),
        "close": number(close_frame),
        "ma": number(getattr(masks, f"{prefix}ma")),
        "threshold": number(getattr(masks, f"{prefix}threshold")),
        "stretch": number(getattr(masks, f"{prefix}stretch")),
        "max_stretch": number(getattr(masks, f"{prefix}max_stretch")),
    }


def _queue_exit(
    queue: dict[str, str] | None,
    held: str | None,
) -> str | None:
    """读取撮合引擎当日的真实原退出队列；队列为空表示没有原退出。"""
    if not queue or held is None:
        return None
    return queue.get(held)


def _advance_actual_state(
    state: str,
    positions_before: dict[str, int],
    positions_after: dict[str, int],
    fills: list[dict[str, Any]],
) -> str:
    """只按已完成成交推进实持保护状态；未成交动作不得改变该状态。"""
    if state not in {"flat", "normal", "reduced"}:
        raise ValueError(f"未知保护状态: {state}")
    held_before = _single_position(positions_before)
    held_after = _single_position(positions_after)
    if held_after is None:
        return "flat"
    if held_before is None or held_after != held_before or state == "flat":
        return "normal"
    rebalances = [
        fill
        for fill in fills
        if str(fill.get("code")) == held_after
        and str(fill.get("reason")) == "rebalance"
    ]
    sold = any(str(fill.get("side")) == "sell" for fill in rebalances)
    bought = any(str(fill.get("side")) == "buy" for fill in rebalances)
    if state == "normal" and sold:
        return "reduced"
    if state == "reduced" and bought:
        return "normal"
    return state


def _guard_transition(
    *,
    held: str | None,
    target_code: str | None,
    original_weight: float,
    layer: str | None,
    layers: tuple[str, ...],
    actual_state: str,
    eligible: bool,
    pending: str | None,
    reduce_factor: float,
    reason: str,
) -> GuardTransition:
    """唯一保护转移规则：实持状态与最新期望分开，回放、指令和页面共用。"""
    if target_code is None:
        return GuardTransition("EXIT", actual_state, "flat", 0.0, False, reason, pending)
    if held is None:
        return GuardTransition(
            "BUY", actual_state, "normal", original_weight, False, reason, pending
        )
    if target_code != held:
        return GuardTransition(
            "SWITCH", actual_state, "normal", original_weight, eligible, reason, pending
        )
    if pending is not None:
        # 原退出优先；目标保持原权重，卖出由真实退出队列执行。
        return GuardTransition(
            "HOLD", actual_state, actual_state, original_weight, False, reason, pending
        )
    desired_state = "reduced" if eligible and layer in layers else "normal"
    if actual_state == "flat":
        actual_state = "normal"
    if actual_state == desired_state:
        action = "HOLD"
    elif desired_state == "reduced":
        action = "REDUCE"
    else:
        action = "RESTORE"
    target_weight = original_weight * (reduce_factor if desired_state == "reduced" else 1.0)
    return GuardTransition(
        action,
        actual_state,
        desired_state,
        target_weight,
        eligible,
        reason,
        pending,
    )


def _transition_changes_target(
    *,
    held: str | None,
    target_code: str | None,
    previous_code: str | None,
    previous_weight: float,
    previous_original_weight: float,
    original_weight: float,
    transition: GuardTransition,
) -> bool:
    """目标变化日只在需要真实动作时生成；已完成的同状态不重复再平衡。"""
    if target_code != previous_code:
        return True
    if abs(original_weight - previous_original_weight) > 1e-12:
        return True
    if target_code is None:
        return abs(previous_weight) > 1e-12
    if held is None or target_code != held:
        # 未成交的买入/换码由续办日期驱动，不能每天重复生成目标事件。
        return False
    return (
        transition.action in {"REDUCE", "RESTORE"}
        and abs(transition.target_weight - previous_weight) > 1e-12
    )


def build_effective_target(
    base_target: pd.DataFrame,
    signal: pd.DataFrame,
    ledger: dict[pd.Timestamp, DayLedger],
    masks: StretchMasks,
    config: dict[str, Any],
    *,
    exit_queue: dict[str, dict[str, str]],
    project_state: bool = False,
    guard_start: str | pd.Timestamp | None = None,
) -> EffectiveTarget:
    """把原目标展开为保护后的有效目标；只读取 D 之前实际持仓和真实退出队列。

    project_state 仅用于首次从基线账本生成目标：保护动作尚无候选成交可读，
    按目标转移推演后续状态；候选重建必须使用真实成交推进，不能假设已成交。
    """
    guard_cfg = config["held_stretch_guard"]
    layers = tuple(str(layer) for layer in guard_cfg["layers"])
    layer_factors = held_guard_layer_factors(config)
    mode_by_date = signal.attrs["mode_by_date"]
    dates = list(base_target.index)
    columns = list(base_target.columns)
    column_index = {code: index for index, code in enumerate(columns)}
    values = base_target.to_numpy(dtype=float)
    effective_values = values.copy()
    change_dates: list[pd.Timestamp] = []
    evaluations: list[dict[str, Any]] = []
    events: list[dict[str, Any]] = []
    previous_code: str | None = None
    previous_weight = 0.0
    previous_original_weight = 0.0
    actual_state = "flat"
    states: dict[str, str] = {}
    # guard_start=None 表示从 start 起全程启用（独立执行端全历史一致）；
    # 只有公开账本显式传入 STRATEGY4_CUTOVER 时才存在前向切换边界。
    cutover = pd.Timestamp(guard_start) if guard_start is not None else None

    for position, date in enumerate(dates):
        day = ledger.get(date)
        held = _single_position(day.positions_before) if day is not None else None
        if held is None:
            actual_state = "flat"
        elif actual_state == "flat":
            actual_state = "normal"
        layer = mode_by_date.get(str(date.date()))
        row = values[position]
        positive = np.flatnonzero(row > 0)
        if len(positive) > 1:
            raise AssertionError(f"{date.date()} 原目标出现多持仓")
        code = columns[int(positive[0])] if len(positive) else None
        original_weight = float(row[int(positive[0])]) if len(positive) else 0.0
        previous_date = dates[position - 1] if position > 0 else None
        pending = _queue_exit(exit_queue.get(str(date.date())), held)
        values_at = _guard_snapshot_values(masks, date, held, shifted=True)
        eligible = False
        pre_cutover = cutover is not None and date < cutover
        if pre_cutover:
            # 切换前保持原策略路径；保护不介入，也不得产生任何历史改写。
            reason = "pre_cutover"
            actual_state = "normal" if held else "flat"
        elif not held:
            reason = "flat"
        elif code is None:
            reason = "exit"
        elif code != held:
            reason = "switch"
        elif layer not in layers:
            reason = "layer_not_protected"
        elif pending:
            reason = "priority_exit"
        elif not values_at["valid"]:
            reason = "missing_data"
        elif values_at["condition"]:
            reason = "stretched"
            eligible = True
        elif values_at["equal"]:
            reason = "equal_boundary"
        else:
            reason = "not_stretched"

        transition = _guard_transition(
            held=held,
            target_code=code,
            original_weight=original_weight,
            layer=layer,
            layers=layers,
            actual_state=actual_state,
            eligible=eligible,
            pending=pending,
            reduce_factor=layer_factors.get(layer, 1.0),
            reason=reason,
        )
        effective_weight = transition.target_weight
        effective_values[position] = 0.0
        if code is not None:
            effective_values[position, column_index[code]] = effective_weight

        evaluations.append(
            {
                "date": str(date.date()),
                "held": held,
                "target_code": code,
                "layer": layer,
                "condition": values_at["condition"] if held else None,
                "valid": values_at["valid"] if held else None,
                "equal_boundary": values_at["equal"] if held else None,
                "eligible": eligible,
                "reason": reason,
                "pending_exit": pending,
                "close": values_at["close"],
                "ma": values_at["ma"],
                "threshold": values_at["threshold"],
                "stretch": values_at["stretch"],
                "max_stretch": values_at["max_stretch"],
                "original_weight": original_weight,
                "effective_weight": effective_weight,
                "actual_state": actual_state,
                "desired_state": transition.desired_state,
                "action": transition.action,
            }
        )

        if _transition_changes_target(
            held=held,
            target_code=code,
            previous_code=previous_code,
            previous_weight=previous_weight,
            previous_original_weight=previous_original_weight,
            original_weight=original_weight,
            transition=transition,
        ):
            events.append(
                {
                    "date": str(date.date()),
                    "signal_date": str(previous_date.date()) if previous_date is not None else None,
                    "previous_code": previous_code,
                    "previous_weight": previous_weight,
                    "code": code,
                    "weight": effective_weight,
                    "action": transition.action,
                    "guard_applied": eligible,
                    "reason": reason,
                    "layer": layer,
                    "held": held,
                    "pending_exit": pending,
                    "close": values_at["close"],
                    "ma": values_at["ma"],
                    "threshold": values_at["threshold"],
                    "stretch": values_at["stretch"],
                    "max_stretch": values_at["max_stretch"],
                    "actual_state": actual_state,
                    "desired_state": transition.desired_state,
                }
            )
            change_dates.append(date)
        previous_code, previous_weight = code, effective_weight
        previous_original_weight = original_weight
        if project_state:
            if transition.action in {"BUY", "SWITCH", "RESTORE"}:
                actual_state = "normal"
            elif transition.action == "REDUCE":
                actual_state = "reduced"
            elif transition.action == "EXIT":
                actual_state = "flat"
        elif day is not None:
            actual_state = _advance_actual_state(
                actual_state,
                day.positions_before,
                day.positions_after,
                day.fills,
            )
        states[str(date.date())] = actual_state

    effective = pd.DataFrame(effective_values, index=base_target.index, columns=base_target.columns)
    effective.attrs = dict(base_target.attrs)
    effective.attrs["guard_events"] = events
    effective.attrs["guard_evaluations"] = evaluations
    effective.attrs["guard_reduce_factor"] = dict(layer_factors)
    start = pd.Timestamp(config["window"]["start"])
    changes = pd.DatetimeIndex([date for date in change_dates if date >= start])
    return EffectiveTarget(effective, changes, evaluations, events, states)


def _assert_same_codes(
    baseline: dict[pd.Timestamp, DayLedger],
    candidate: dict[pd.Timestamp, DayLedger],
) -> None:
    if set(baseline) != set(candidate):
        raise AssertionError("基线与候选账本日期不一致")
    for date in sorted(baseline):
        left, right = baseline[date], candidate[date]
        if set(left.positions_before) != set(right.positions_before):
            raise AssertionError(f"{date.date()} 开盘持仓代码不一致")
        if set(left.positions_after) != set(right.positions_after):
            raise AssertionError(f"{date.date()} 收盘持仓代码不一致")


def _assert_priority_exits(
    baseline_trades: pd.DataFrame,
    candidate_trades: pd.DataFrame,
) -> None:
    def exits(frame: pd.DataFrame) -> set[tuple[str, str, str]]:
        if frame.empty:
            return set()
        rows = frame[frame["side"].eq("sell") & frame["reason"].isin(EXIT_REASONS)]
        return {
            (str(pd.Timestamp(row.date).date()), str(row.code), str(row.reason))
            for row in rows.itertuples(index=False)
        }

    baseline_exits = exits(baseline_trades)
    candidate_exits = exits(candidate_trades)
    if baseline_exits != candidate_exits:
        missing = sorted(baseline_exits - candidate_exits)
        extra = sorted(candidate_exits - baseline_exits)
        raise AssertionError(f"原退出优先不一致: missing={missing}, extra={extra}")


def _next_available_date(
    available: pd.DataFrame,
    open_panel: pd.DataFrame,
    code: str,
    after: pd.Timestamp,
    dates: pd.DatetimeIndex,
) -> pd.Timestamp | None:
    """返回 after 之后该标的第一可成交日；缺价/停牌日不能补记成交。"""
    if code not in open_panel.columns:
        return None
    for date in dates[dates > after]:
        if (
            bool(available.at[date, code])
            and pd.notna(open_panel.at[date, code])
            and float(open_panel.at[date, code]) > 0
        ):
            return pd.Timestamp(date)
    return None


def _unfilled_continues(evaluation: dict[str, Any] | None, action: dict[str, Any]) -> bool:
    """最新前收仍要求同一动作时才续办；条件失效的旧动作必须取消。"""
    if evaluation is None:
        return False
    side = str(action.get("side"))
    code = str(action.get("code"))
    transition = str(evaluation.get("action"))
    if side == "sell":
        return str(evaluation.get("held")) == code and transition in {
            "REDUCE",
            "SWITCH",
            "EXIT",
        }
    if side == "buy":
        return str(evaluation.get("target_code")) == code and transition in {
            "BUY",
            "SWITCH",
            "RESTORE",
        }
    return False


def _annotate_unfilled_actions(
    actions: list[dict[str, Any]],
    effective: EffectiveTarget,
    available: pd.DataFrame,
    open_panel: pd.DataFrame,
    trading_dates: pd.DatetimeIndex,
) -> list[dict[str, Any]]:
    """给未成交动作标注续办/取消，取消的旧动作不得在后续日期复活。"""
    evaluations = {str(row["date"]): row for row in effective.evaluations}
    annotated: list[dict[str, Any]] = []
    for action in actions:
        row = dict(action)
        next_date = _next_available_date(
            available,
            open_panel,
            str(action["code"]),
            pd.Timestamp(action["date"]),
            trading_dates,
        )
        if next_date is None:
            status = "open"
        elif _unfilled_continues(evaluations.get(str(next_date.date())), action):
            status = "continued"
        else:
            status = "canceled"
        row["status"] = status
        row["next_available"] = str(next_date.date()) if next_date is not None else None
        annotated.append(row)
    return annotated


def run_held_guard(
    ohlc: dict[str, pd.DataFrame],
    config: dict[str, Any],
    *,
    end: str | None = None,
    execution_ohlc: dict[str, pd.DataFrame] | None = None,
    corporate_actions: tuple[Any, ...] = (),
    start_date: str | pd.Timestamp | None = None,
    guard_start: str | pd.Timestamp | None = None,
    base_target_fn=None,
) -> GuardRun:
    """复现原基线，再用实际持仓构造保护目标并撮合候选。

    信号与拉伸掩码只读 qfq 面板；撮合、账本与估值只读 raw 面板加公司行动。
    """
    close_all = ohlc["close"]
    if end is not None and close_all.index.max() > pd.Timestamp(end):
        signal_ohlc = {name: panel.loc[:end] for name, panel in ohlc.items()}
    else:
        signal_ohlc = ohlc
    close = signal_ohlc["close"]
    start = pd.Timestamp(start_date or config["window"]["start"])
    guard_cutover = pd.Timestamp(guard_start) if guard_start is not None else None
    window = close.loc[start:end]
    if window.empty:
        raise ValueError("持有保护窗口没有行情")
    actual_end = pd.Timestamp(window.index[-1])
    if corporate_actions and execution_ohlc is None:
        raise ValueError("公司行动回放必须提供 raw execution_ohlc")
    execution = execution_ohlc or signal_ohlc
    if execution_ohlc is not None:
        execution = {
            name: panel.loc[:actual_end] for name, panel in execution_ohlc.items()
        }
    price_basis = "raw" if (corporate_actions or execution_ohlc is not None) else "unspecified"
    target_fn = base_target_fn or _make_fallback_target

    baseline_signal = target_fn(
        close,
        signal_ohlc["amount"],
        start,
        actual_end,
        config,
    )
    baseline_equity, baseline_trades = _execute_fallback_target(
        execution,
        config,
        baseline_signal,
        start_date=str(start.date()),
        signal_close=close,
        corporate_actions=corporate_actions,
        price_basis=price_basis,
    )
    baseline_ledger, baseline_error = reconstruct_ledger(
        baseline_equity,
        baseline_trades,
        execution,
        config,
        target=baseline_signal,
        corporate_actions=corporate_actions,
        price_basis=price_basis,
    )
    masks = stretch_masks(signal_ohlc, config)
    baseline_exit_queue = baseline_equity.attrs.get("exit_queue_start")
    if baseline_exit_queue is None:
        raise RuntimeError("基线撮合缺少真实退出队列")
    effective = build_effective_target(
        baseline_signal,
        baseline_signal,
        baseline_ledger,
        masks,
        config,
        exit_queue=baseline_exit_queue,
        project_state=True,
        guard_start=guard_cutover,
    )
    available = market_activity(execution, tuple(corporate_actions))
    open_panel = execution["open"]
    trading_dates = close.loc[start:actual_end].index
    retry_dates: set[pd.Timestamp] = set()
    candidate_equity: pd.Series | None = None
    candidate_trades: pd.DataFrame | None = None
    candidate_ledger: dict[pd.Timestamp, DayLedger] | None = None
    candidate_error = 0.0
    executed_dates = effective.change_dates
    for _ in range(len(trading_dates) + 1):
        executed_dates = pd.DatetimeIndex(
            sorted(set(effective.change_dates) | retry_dates)
        )
        candidate_equity, candidate_trades = _execute_fallback_target(
            execution,
            config,
            effective.target,
            allow_add=True,
            allow_trim=True,
            rebalance_dates=executed_dates,
            start_date=str(start.date()),
            signal_close=close,
            corporate_actions=corporate_actions,
            price_basis=price_basis,
        )
        candidate_ledger, candidate_error = reconstruct_ledger(
            candidate_equity,
            candidate_trades,
            execution,
            config,
            target=effective.target,
            change_dates=executed_dates,
            corporate_actions=corporate_actions,
            price_basis=price_basis,
        )
        candidate_exit_queue = candidate_equity.attrs.get("exit_queue_start")
        if candidate_exit_queue is None:
            raise RuntimeError("候选撮合缺少真实退出队列")
        next_effective = build_effective_target(
            baseline_signal,
            baseline_signal,
            candidate_ledger,
            masks,
            config,
            exit_queue=candidate_exit_queue,
            guard_start=guard_cutover,
        )
        evaluations_by_date = {
            str(row["date"]): row for row in next_effective.evaluations
        }
        next_retry = set(retry_dates)
        for action in candidate_equity.attrs.get("unfilled_actions") or []:
            if action.get("kind") != "rebalance":
                continue
            next_date = _next_available_date(
                available,
                open_panel,
                str(action["code"]),
                pd.Timestamp(action["date"]),
                trading_dates,
            )
            if next_date is None:
                continue
            if _unfilled_continues(evaluations_by_date.get(str(next_date.date())), action):
                next_retry.add(next_date)
        stable = (
            next_retry == retry_dates
            and next_effective.target.equals(effective.target)
            and next_effective.change_dates.equals(effective.change_dates)
        )
        if stable:
            effective = next_effective
            break
        effective = next_effective
        retry_dates = next_retry
    else:
        raise RuntimeError("保护目标与未成交续办未收敛")
    if candidate_equity is None or candidate_trades is None or candidate_ledger is None:
        raise RuntimeError("候选撮合没有结果")
    _assert_same_codes(baseline_ledger, candidate_ledger)
    _assert_priority_exits(baseline_trades, candidate_trades)
    unfilled_actions = _annotate_unfilled_actions(
        list(candidate_equity.attrs.get("unfilled_actions") or []),
        effective,
        available,
        open_panel,
        trading_dates,
    )
    return GuardRun(
        baseline_equity=baseline_equity,
        baseline_trades=baseline_trades,
        baseline_signal=baseline_signal,
        candidate_equity=candidate_equity,
        candidate_trades=candidate_trades,
        effective_target=effective.target,
        change_dates=executed_dates,
        evaluations=effective.evaluations,
        events=effective.events,
        baseline_ledger=baseline_ledger,
        candidate_ledger=candidate_ledger,
        masks=masks,
        config=config,
        start=start,
        end=actual_end,
        guard_start=guard_cutover,
        ledger_error=max(baseline_error, candidate_error),
        unfilled_actions=unfilled_actions,
        states=effective.states,
    )


def _window_metrics(equity: pd.Series, config: dict[str, Any], boundary: pd.Timestamp) -> dict[str, float]:
    capital = float(config["costs"]["initial_capital"])
    return compute_metrics(equity.loc[:boundary], initial_capital=capital)


def guard_metrics(run: GuardRun, boundary: pd.Timestamp) -> dict[str, Any]:
    boundary = pd.Timestamp(boundary)
    baseline = _window_metrics(run.baseline_equity, run.config, boundary)
    candidate = _window_metrics(run.candidate_equity, run.config, boundary)
    return {
        "baseline": baseline,
        "candidate": candidate,
        "drawdown_gain_pp": float(candidate["max_drawdown"] - baseline["max_drawdown"]) * 100.0,
        "sharpe_delta": float(candidate["sharpe"] - baseline["sharpe"]),
        "end_ratio": float(candidate["total_return"] + 1.0) / float(baseline["total_return"] + 1.0),
        "baseline_fills": int(pd.to_datetime(run.baseline_trades["date"]).le(boundary).sum()) if not run.baseline_trades.empty else 0,
        "candidate_fills": int(pd.to_datetime(run.candidate_trades["date"]).le(boundary).sum()) if not run.candidate_trades.empty else 0,
    }


def _raw_guard_values(masks: StretchMasks, asof: pd.Timestamp, code: str | None) -> dict[str, Any]:
    return _guard_snapshot_values(masks, asof, code)


def make_guard_instruction(
    ohlc: dict[str, pd.DataFrame],
    config: dict[str, Any],
    run: GuardRun,
    *,
    asof: str | pd.Timestamp,
    base_target_fn=None,
    account_start: str | None = None,
    execution_close: pd.DataFrame | None = None,
) -> dict[str, Any]:
    """生成下一开盘的保护感知指令；只用 asof 收盘和 asof 实持。"""
    asof = pd.Timestamp(asof)
    close = ohlc["close"]
    if asof not in close.index:
        raise ValueError("截止日期不在行情里")
    start = account_start or config["window"]["start"]
    later = close.index[close.index > asof]
    # 最新收盘日没有下一根 K 线时必须查交易所日历，不能退化为忽略节假日的 BusinessDay。
    next_session = (
        pd.Timestamp(later[0])
        if len(later)
        else pd.Timestamp(calendar_next_session(str(asof.date())))
    )
    next_key = str(next_session.date())
    # 下一开市日只能用 asof 及之前的数据外推；即使该日行情已在面板里，
    # 也必须用空行代替，避免读取 asof 之后的收盘价。
    empty = pd.DataFrame(index=[next_session], columns=close.columns, dtype=float)
    close_eval = pd.concat([close.loc[:asof], empty]).sort_index()
    amount_eval = pd.concat(
        [ohlc["amount"].loc[:asof].reindex_like(close.loc[:asof]), empty]
    ).sort_index()
    target_fn = base_target_fn or _make_fallback_target
    next_signal = target_fn(
        close_eval, amount_eval, start, next_session, config
    )
    target_row = next_signal.loc[next_session]
    layer = next_signal.attrs["mode_by_date"].get(next_key)

    day = run.candidate_ledger.get(asof)
    if day is None:
        raise ValueError("保护指令缺少 asof 实际账本")
    held = _single_position(day.positions_after)
    positive = target_row[target_row > 0]
    if len(positive) > 1:
        raise AssertionError("下一交易日原目标出现多持仓")
    target_code = str(positive.index[0]) if len(positive) else None
    exit_queue_end = run.candidate_equity.attrs.get("exit_queue_end")
    if exit_queue_end is None:
        raise RuntimeError("候选撮合缺少 asof 真实退出队列")
    pending = _queue_exit(exit_queue_end.get(str(asof.date())), held)
    guard_cfg = config["held_stretch_guard"]
    layers = tuple(str(item) for item in guard_cfg["layers"])
    layer_factors = held_guard_layer_factors(config)
    reduce_factor = layer_factors.get(layer) if layer is not None else None
    factor_text = f"{reduce_factor:.0%}" if reduce_factor is not None else "减仓"
    values_at = _raw_guard_values(run.masks, asof, held)
    guard_start = run.guard_start
    # 切换边界只认 GuardRun 的唯一真值源，不能在指令端另写一份常量。
    pre_cutover = guard_start is not None and next_session < guard_start
    eligible = bool(
        held
        and target_code == held
        and layer in layers
        and pending is None
        and values_at["valid"]
        and values_at["condition"]
        and not pre_cutover
    )
    actual_state = run.states.get(str(asof.date()))
    if actual_state is None:
        raise ValueError("保护指令缺少 asof 实际保护状态")
    current_target_weight = (
        float(run.effective_target.at[asof, held]) if held is not None else 0.0
    )
    protected = actual_state == "reduced"
    equity_end = float(run.candidate_equity.at[asof])
    baseline_equity_end = float(run.baseline_equity.at[asof])
    current_shares = int(day.positions_after.get(held, 0)) if held else 0
    current_weight_actual = None
    raw_close = (
        float(execution_close.at[asof, held])
        if execution_close is not None and held is not None and asof in execution_close.index
        else values_at["close"]
    )
    if held and raw_close is not None and equity_end > 0:
        current_weight_actual = current_shares * raw_close / equity_end

    if target_code is None:
        desired_state = "flat"
        if held:
            action, code, target_weight = "SELL", held, 0.0
            if pending is not None:
                reason = f"原退出优先（{pending}），下一开盘清仓；保护不拦截"
                guard_reason = "priority_exit"
            else:
                reason = "原策略目标消失，下一开盘清仓；保护不拦截"
                guard_reason = "exit"
        else:
            action, code, target_weight = "CASH", None, 0.0
            reason = "原策略无目标，继续空仓"
            guard_reason = "flat"
    elif target_code != held:
        desired_state = "normal"
        action, code, target_weight = "BUY", target_code, float(target_row[target_code])
        reason = (
            f"先卖出 {held}，再按原权重买入 {target_code}；新买/换码不套用保护"
            if held
            else f"按原权重买入 {target_code}；新买不套用保护"
        )
        guard_reason = "switch" if held else "new_entry"
    elif pending is not None:
        desired_state = actual_state
        action, code, target_weight = "SELL", held, 0.0
        reason = f"原退出优先（{pending}），下一开盘清仓；不执行保护"
        guard_reason = "priority_exit"
    else:
        transition = _guard_transition(
            held=held,
            target_code=target_code,
            original_weight=float(target_row[target_code]),
            layer=layer,
            layers=layers,
            actual_state=actual_state,
            eligible=eligible,
            pending=pending,
            reduce_factor=reduce_factor if reduce_factor is not None else 1.0,
            reason="",
        )
        desired_state = transition.desired_state
        action, code, target_weight = transition.action, held, transition.target_weight
        if pre_cutover:
            guard_reason = "pre_cutover"
            reason = (
                f"Strategy4 持有期拉伸保护自 {guard_start.date()} 起生效，"
                "切换前保持原策略目标权重"
            )
        elif layer not in layers:
            guard_reason = "layer_not_protected"
            reason = (
                "层级不再适用保护，下一开盘恢复原权重"
                if action == "RESTORE"
                else "2号补位层不适用新保护，继续持有原权重"
            )
        elif not values_at["valid"]:
            guard_reason = "missing_data"
            reason = (
                "缺有效收盘/均线或历史不足，保护解除，下一开盘恢复原权重"
                if action == "RESTORE"
                else "缺有效收盘/均线或历史不足，不触发保护，继续持有"
            )
        elif values_at["equal"]:
            guard_reason = "equal_boundary"
            reason = (
                "收盘等于拉伸边界，保护解除，下一开盘恢复原权重"
                if action == "RESTORE"
                else "收盘等于拉伸边界，不触发保护，继续持有"
            )
        elif values_at["condition"]:
            guard_reason = "stretched"
            reason = (
                f"仍在保护状态，维持{factor_text}；同一状态不重复再平衡"
                if action == "HOLD"
                else f"前收严格超拉伸边界，下一开盘把原目标权重减至{factor_text}"
            )
        else:
            guard_reason = "not_stretched"
            reason = (
                "拉伸条件解除，下一开盘恢复原目标权重"
                if action == "RESTORE"
                else "未超拉伸边界，继续持有原权重"
            )

    return {
        "asof": str(asof.date()),
        "next_session": next_key,
        "action": action,
        "code": code,
        "weight": float(target_weight),
        "target_weight": float(target_weight),
        "reason": reason,
        "held": held,
        "pending_sell": pending,
        "current_shares": current_shares,
        "current_weight_actual": current_weight_actual,
        "equity_end": equity_end,
        "baseline_equity_end": baseline_equity_end,
        "model_only": True,
        "banned": [],
        "cash_skip": False,
        "unconstrained": None,
        "stretch_ok_first": None,
        "rebalance_today": False,
        "children": {},
        "candidates": [],
        "guard": {
            "enabled": bool(guard_cfg.get("enabled")),
            "eligible": eligible,
            "active": bool(values_at["condition"]),
            "state": "reduced" if protected else "normal",
            "actual_state": actual_state,
            "desired_state": desired_state,
            "action": action,
            "reason": guard_reason,
            "signal_date": str(asof.date()),
            "layer": layer,
            "close": values_at["close"],
            "ma": values_at["ma"],
            "threshold": values_at["threshold"],
            "stretch": values_at["stretch"],
            "max_stretch": values_at["max_stretch"],
            "valid": values_at["valid"],
            "equal_boundary": values_at["equal"],
            "pending_exit": pending,
            "current_target_weight": current_target_weight,
            "desired_target_weight": float(target_weight),
            "reduce_factor": reduce_factor,
            "layer_reduce_factors": dict(layer_factors),
            "comparison": "strict_greater_than",
        },
    }
