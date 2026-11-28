"""60日趋势轮动：站稳3天入场，并按自身卖出记录禁止买回。

买回限制只作用于实际因跌破20日均线卖掉的那只，不把市场上所有回踩均线的品种一起关掉。
调仓信号仍用前一日收盘，下一开盘成交，与现有回测引擎一致。

锁定组合（2022-01-01 至 2026-09-18，满仓1只、不含黄金）：
站稳3天入场 + 跌破20日均线卖出 + 刚卖掉的那只在换成别的之前禁止买回
+ 相对60日均线拉伸超过30%不追买，被跳过的那只也要等真正换成别的才能再买
+ 空仓时不把拉伸超限的第一名换成第二名硬填进去。
"""

from __future__ import annotations

import numpy as np
import pandas as pd


def _rebalance_step(rebalance_days: int) -> int:
    if not isinstance(rebalance_days, (int, np.integer)) or int(rebalance_days) < 1:
        raise ValueError("rebalance_days 必须为正整数")
    return int(rebalance_days)


def next_scheduled_review_date(sessions: pd.DatetimeIndex, rebalance_days: int) -> str | None:
    """Project the next signal close for a schedule anchored at the first opening session."""
    from core.trading_calendar import UnverifiedCalendarYearError, next_session

    step = _rebalance_step(rebalance_days)
    if sessions.empty:
        return None
    remaining_sessions = step - len(sessions) % step
    review_date = sessions[-1].date().isoformat()
    try:
        for _ in range(remaining_sessions):
            review_date = next_session(review_date)
    except UnverifiedCalendarYearError:
        return None
    return review_date


def persist_mask(eligible: pd.DataFrame, days: int) -> pd.DataFrame:
    if days <= 1:
        return eligible
    return eligible & (eligible.astype("int8").rolling(days, min_periods=days).sum() >= days)


def consecutive_true(mask: pd.DataFrame) -> pd.DataFrame:
    values = mask.to_numpy()
    out = np.zeros(values.shape, dtype=np.int16)
    for col in range(values.shape[1]):
        run = 0
        src = values[:, col]
        dest = out[:, col]
        for i, flag in enumerate(src):
            run = run + 1 if flag else 0
            dest[i] = run
    return pd.DataFrame(out, index=mask.index, columns=mask.columns)


def scheduled_signal(
    score: pd.DataFrame,
    eligible: pd.DataFrame,
    size: pd.DataFrame,
    start,
    end,
    stretch: pd.DataFrame | None = None,
    max_stretch: float | None = None,
    rebalance_days: int = 20,
) -> pd.DataFrame:
    allowed = eligible
    if max_stretch is not None:
        if stretch is None:
            raise ValueError("限制拉伸时需要 stretch")
        allowed = eligible & stretch.le(max_stretch)
    ranked = score.where(allowed)
    rank = ranked.rank(axis=1, method="first", ascending=False)
    weights = rank.eq(1).astype(float).mul(size.clip(lower=0, upper=1), axis=0).shift(1).fillna(0.0)
    dates = weights.loc[start:end].index
    schedule = dates[::_rebalance_step(rebalance_days)]
    target = pd.DataFrame(0.0, index=weights.index, columns=weights.columns)
    target.loc[dates] = weights.loc[schedule].reindex(dates, method="ffill")
    target.attrs["rebalance_dates"] = [str(date.date()) for date in schedule]
    return target


def _pick(
    score: pd.DataFrame,
    eligible: pd.DataFrame,
    size: pd.DataFrame,
    date,
    blocked: set[str],
    stretch: pd.DataFrame | None = None,
    max_stretch: float | None = None,
):
    allowed = eligible.loc[date].copy()
    if blocked:
        allowed.loc[list(blocked)] = False
    if max_stretch is not None:
        if stretch is None:
            raise ValueError("限制拉伸时需要 stretch")
        allowed = allowed & stretch.loc[date].le(max_stretch)
    ranked = score.loc[date].where(allowed)
    rank = ranked.rank(method="first", ascending=False)
    chosen = rank[rank.eq(1)]
    if chosen.empty:
        return None, 0.0
    code = chosen.index[0]
    weight = float(np.clip(size.at[date, code], 0.0, 1.0))
    if not np.isfinite(weight) or weight <= 0:
        return None, 0.0
    return code, weight


def _streak_after(streak: pd.DataFrame, code: str, signal_pos: int, sell_pos: int) -> int:
    # 只承认卖出之后重新累计的站稳天数，避免把卖出前的旧趋势算进来。
    if signal_pos <= sell_pos:
        return 0
    return int(min(streak.iat[signal_pos, streak.columns.get_loc(code)], signal_pos - sell_pos))


def exit_broken(close: pd.DataFrame, ma_exit: pd.DataFrame, buffer: float = 0.0) -> pd.DataFrame:
    """收盘严格低于缓冲后均线阈值才算跌破；相等日仍视为站上。"""
    if not np.isfinite(buffer) or buffer < 0 or buffer >= 1:
        raise ValueError("均线卖出缓冲必须在 0 到 1 之间")
    return close.lt(ma_exit * (1.0 - buffer))


def blocked_signal(
    score: pd.DataFrame,
    eligible: pd.DataFrame,
    size: pd.DataFrame,
    close: pd.DataFrame,
    ma20: pd.DataFrame,
    *,
    start,
    end,
    block_rebals: int = 0,
    block_days: int = 0,
    reentry_p3: int = 0,
    consume_empty: bool = True,
    until_other: bool = False,
    stretch: pd.DataFrame | None = None,
    max_stretch: float | None = None,
    exit_buffer: float = 0.0,
    ban_stretch_skip: bool = False,
    cash_stretch_skip: bool = False,
    rebalance_days: int = 20,
) -> pd.DataFrame:
    """按自身跌破均线卖出记录，禁止立刻买回同一只。"""
    if min(block_rebals, block_days, reentry_p3) < 0:
        raise ValueError("买回限制不能为负数")
    if max_stretch is not None and max_stretch < 0:
        raise ValueError("拉伸上限不能为负数")
    dates = close.loc[start:end].index
    full = close.index
    schedule = dates[::_rebalance_step(rebalance_days)]
    schedule_set = set(schedule)
    # eligible 已经是站稳3天结果；卖出后只重新累计这一段，不再叠一层。
    streak = consecutive_true(eligible) if reentry_p3 else None
    last_sell_pos: dict[str, int] = {}
    rebals_left: dict[str, int] = {}
    banned = set()
    target = pd.DataFrame(0.0, index=close.index, columns=close.columns)
    current_pick = None
    held = None
    pending = None
    decisions: list[dict] = []
    snapshots: list[dict] = []
    start_pos = int(full.get_loc(dates[0]))
    end_pos = int(full.get_loc(dates[-1]))
    if start_pos == 0:
        raise ValueError("调仓信号需要起始日之前的收盘")

    for pos in range(start_pos, end_pos + 1):
        date = full[pos]
        if pending is not None:
            last_sell_pos[pending] = pos
            if block_rebals:
                rebals_left[pending] = block_rebals
            if until_other:
                banned.add(pending)
            held = None
            pending = None

        if date in schedule_set:
            sig_date = full[pos - 1]
            blocked = set(banned)
            if block_rebals:
                blocked.update(code for code, left in rebals_left.items() if left > 0)
            if block_days or reentry_p3:
                for code, sell_pos in last_sell_pos.items():
                    if block_days and pos - 1 - sell_pos <= block_days:
                        blocked.add(code)
                    if reentry_p3 and _streak_after(streak, code, pos - 1, sell_pos) < reentry_p3:
                        blocked.add(code)
            raw_code, _raw_weight = _pick(
                score, eligible, size, sig_date, set(), stretch=stretch, max_stretch=max_stretch,
            )
            code, weight = _pick(
                score, eligible, size, sig_date, blocked, stretch=stretch, max_stretch=max_stretch,
            )
            unconstrained, _unconstrained_weight = _pick(score, eligible, size, sig_date, set())
            # 空仓时不把拉伸超限的第一名换成第二名硬填进去。
            cash_skip = (
                cash_stretch_skip
                and held is None
                and bool(last_sell_pos)
                and unconstrained is not None
                and unconstrained != raw_code
            )
            if cash_skip:
                code, weight = None, 0.0
            current_pick = (code, weight) if code else None
            consume = consume_empty or current_pick is not None or raw_code in rebals_left
            if block_rebals and consume:
                for name in list(rebals_left):
                    rebals_left[name] -= 1
                    if rebals_left[name] <= 0:
                        del rebals_left[name]
            held = current_pick[0] if current_pick else None
            # 只要换成别的品种，才解除上一只的禁买；空仓调仓日继续禁。
            # 先解禁再把当天因拉伸跳过的票加回去。对比无拉伸首选和拉伸后首选，
            # 不能对比实际买入；否则这只会在它仍是首选时被永远禁掉。
            if held is not None:
                banned.clear()
            if ban_stretch_skip and unconstrained is not None and unconstrained != raw_code:
                banned.add(unconstrained)
            decisions.append(
                {
                    "date": str(date.date()),
                    "signal_date": str(sig_date.date()),
                    "pick": code,
                    "weight": float(weight),
                    "unconstrained": unconstrained,
                    "stretch_ok_first": raw_code,
                    "cash_skip": bool(cash_skip),
                    "banned": ",".join(sorted(blocked)),
                }
            )

        if current_pick:
            target.at[date, current_pick[0]] = current_pick[1]

        if held is not None and bool(exit_broken(close, ma20, exit_buffer).at[date, held]):
            pending = held

        snapshots.append(
            {
                "date": str(date.date()),
                "held": held,
                "pending_sell": pending,
                "target_code": current_pick[0] if current_pick else None,
                "target_weight": float(current_pick[1]) if current_pick else 0.0,
                "banned": sorted(banned),
                "ever_sold": bool(last_sell_pos),
                "rebalance": date in schedule_set,
            }
        )

    target.attrs["rebalance_dates"] = [str(date.date()) for date in schedule]
    target.attrs["decisions"] = decisions
    target.attrs["snapshots"] = snapshots
    return target


def ma20_exit(close: pd.DataFrame, ma20: pd.DataFrame, trail: float | None = None, exit_buffer: float = 0.0):
    codes = list(close.columns)
    broken = exit_broken(close, ma20, exit_buffer)
    peak = {}

    def review(position, quantity, _entry):
        date = close.index[position]
        exits = {}
        for column, code in enumerate(codes):
            qty = int(quantity[column])
            if qty <= 0:
                peak.pop(column, None)
                continue
            price = float(close.at[date, code])
            peak[column] = max(peak.get(column, price), price)
            if bool(broken.at[date, code]):
                exits[column] = "ma20_break"
                continue
            if trail is not None and peak[column] > 0 and price <= peak[column] * (1 - trail):
                exits[column] = "trail"
        return exits

    return review


def profit_trail_reason(
    close: pd.DataFrame,
    ma20: pd.DataFrame,
    *,
    entry_signal_close: pd.Series,
    arm: float,
    giveback: float,
) -> pd.DataFrame:
    """按2号规则标记卖点；峰值只在持仓期内累计，均线破位优先。"""
    entry_date = entry_signal_close.index[0]
    if entry_date not in close.index:
        raise ValueError("入场信号日不在收盘行情里")
    if entry_date not in ma20.index:
        raise ValueError("入场信号日不在均线行情里")
    if not np.isfinite(arm) or not np.isfinite(giveback) or arm < 0 or not 0 < giveback < 1:
        raise ValueError("浮盈止盈参数必须满足 arm >= 0 且 0 < giveback < 1")
    entry_price = float(entry_signal_close.iloc[0])
    peak = close.where(pd.DataFrame(close.index >= entry_date, index=close.index, columns=close.columns)).cummax()
    locked = peak.ge(entry_price * (1.0 + arm)) & close.le(peak * (1.0 - giveback))
    broken = close.lt(ma20)
    return pd.DataFrame(
        np.where(broken, "ma20_break", np.where(locked, "profit_trail", "")),
        index=close.index,
        columns=close.columns,
    )
