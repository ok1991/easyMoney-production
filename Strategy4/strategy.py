"""Strategy4 两个子策略计算：只读本目录 config.yaml，不导入其它执行端。"""

from __future__ import annotations

from pathlib import Path

import numpy as np
import pandas as pd

from config import (
    cache_dir_path,
    display_names,
    load_config,
    locked20_fallback_fingerprint,
    load_locked20_fallback_spec,
    universe_codes,
    universe_names,
)
from core.engine import run_backtest
from core.rules import _pick, blocked_signal, consecutive_true, exit_broken, ma20_exit, persist_mask, profit_trail_reason


ROOT = Path(__file__).resolve().parent

# 只在未来明确切换连续信号，不重写此前按上线日起算的已发布账户路径。
REFERENCE_SIGNAL_CUTOVER = "2026-11-02"


def _rolling_mean(panel: pd.DataFrame, window: int) -> pd.DataFrame:
    return panel.rolling(window, min_periods=window).mean()


def _core_panels(close: pd.DataFrame, amount: pd.DataFrame, config: dict) -> tuple[pd.DataFrame, pd.DataFrame]:
    """兜底策略只做独立状态源，不能改变主策略/2号的横截面计算。"""
    codes = universe_codes(config)
    return close.loc[:, codes], amount.loc[:, codes]


def load_ohlc(
    config: dict | None = None,
    *,
    end: str | None = None,
    adjustment: str = "qfq",
) -> dict[str, pd.DataFrame]:
    cfg = config or load_config()
    if adjustment not in {"qfq", "none"}:
        raise ValueError("adjustment 只允许 qfq/none")
    cache_dir = cache_dir_path(cfg)
    start = str(cfg["data"]["start_date"])
    start = f"{start[:4]}-{start[4:6]}-{start[6:]}" if len(start) == 8 else start
    fields = {name: {} for name in ["open", "high", "low", "close", "volume", "amount"]}
    for code in universe_codes(cfg):
        suffix = "" if adjustment == "qfq" else "_raw"
        path = cache_dir / f"{code}_daily{suffix}.parquet"
        if not path.exists():
            raise FileNotFoundError(f"{code} 缺少缓存: {path}")
        frame = pd.read_parquet(path)
        frame["date"] = pd.to_datetime(frame["date"], errors="raise")
        if frame.empty or frame["date"].duplicated().any():
            raise ValueError(f"{code} 行情为空或日期重复")
        frame = frame.set_index("date").sort_index()
        for name in fields:
            fields[name][code] = frame[name]
    third = cfg.get("third_choice")
    if not isinstance(third, dict) or not str(third.get("code", "")).isdigit():
        raise ValueError("third_choice.code必须存在且是股票代码")
    third_code = str(third["code"])
    if third_code in universe_codes(cfg):
        raise ValueError("601988不能加入主策略或2号排名股票池")
    suffix = "" if adjustment == "qfq" else "_raw"
    third_path = cache_dir / f"{third_code}_daily{suffix}.parquet"
    if not third_path.exists():
        raise FileNotFoundError(f"{third_code} 缺少兜底策略行情: {third_path}")
    third_frame = pd.read_parquet(third_path)
    third_frame["date"] = pd.to_datetime(third_frame["date"], errors="raise")
    if third_frame.empty or third_frame["date"].duplicated().any():
        raise ValueError(f"{third_code} 兜底策略行情为空或日期重复")
    third_frame = third_frame.set_index("date").sort_index()
    for name in fields:
        fields[name][third_code] = third_frame[name]
    panels = {name: pd.DataFrame(values).loc[start:end] for name, values in fields.items()}
    last_dates = [panels["close"][col].dropna().index.max() for col in panels["close"].columns]
    if last_dates:
        cutoff = min(last_dates)
        panels = {name: panel.loc[:cutoff] for name, panel in panels.items()}
    return panels


def _third_choice_status(close: pd.DataFrame, code: str, rules: dict, *, start: pd.Timestamp, end: pd.Timestamp) -> pd.DataFrame:
    """601988只在双空仓日评估，不参与主策略或2号排名。"""
    prices = close[code].sort_index()
    dates = pd.DatetimeIndex(prices.index)
    required_start = start - pd.offsets.BDay(240)
    if len(dates) == 0 or dates[0] > required_start:
        raise ValueError(f"{code} 兜底策略行情缺少均线预热: 需要不晚于{required_start.date()}")
    if dates[-1] < end:
        raise ValueError(f"{code} 兜底策略行情未覆盖评估截止日 {end.date()}")
    ma20 = prices.rolling(int(rules["ma_exit"]), min_periods=int(rules["ma_exit"])).mean()
    momentum_days = int(rules.get("momentum_days", 0))
    momentum_ok = prices.gt(prices.shift(momentum_days)) if momentum_days > 0 else pd.Series(True, index=dates)
    entry_factor = str(rules.get("factor_replacement") or "当日上涨")
    if entry_factor == "60日收益为正":
        entry_confirm = prices.gt(prices.shift(60))
    elif entry_factor == "收盘价处于120日高低区间上半区":
        high120 = prices.rolling(120, min_periods=120).max()
        low120 = prices.rolling(120, min_periods=120).min()
        entry_confirm = prices.ge((high120 + low120) / 2.0)
    elif entry_factor == "14日RSI大于50":
        delta = prices.diff()
        gain = delta.clip(lower=0.0).rolling(14, min_periods=14).mean()
        loss = (-delta.clip(upper=0.0)).rolling(14, min_periods=14).mean()
        rsi = 100.0 - 100.0 / (1.0 + gain / loss.replace(0.0, np.nan))
        entry_confirm = rsi.gt(50.0)
    elif entry_factor == "20日均线向上":
        entry_confirm = ma20.gt(ma20.shift(1))
    else:
        entry_confirm = prices.gt(prices.shift(1))
    ma20_stretch_max = rules.get("entry_ma20_stretch_max")
    if ma20_stretch_max is not None:
        stretch_max = float(ma20_stretch_max)
        if not np.isfinite(stretch_max) or stretch_max < 0.0:
            raise ValueError("601988入场MA20拉伸上限必须是非负有限数")
        # 过滤只收紧买入，不改变已持仓后的无自体退出。
        entry_stretch = prices.le(ma20 * (1.0 + stretch_max))
    else:
        entry_stretch = pd.Series(True, index=dates)
    ready = prices.ge(ma20) & entry_confirm & momentum_ok & entry_stretch
    broken = prices.lt(ma20 * (1.0 - float(rules["ma_exit_buffer"])))
    exit_factor = str(rules.get("factor_replacement") or "连续2日收盘低于MA20缓冲线")
    if exit_factor == "无自体退出":
        consecutive_break = pd.Series(False, index=dates)
    elif exit_factor == "60日收益转负":
        consecutive_break = momentum_ok.fillna(False)
    elif exit_factor == "连续2日收盘低于MA10":
        ma10 = prices.rolling(10, min_periods=10).mean()
        broken = prices.lt(ma10)
        consecutive_break = broken.fillna(False).astype(int).rolling(
            int(rules["consecutive_break_days"])
        ).sum().ge(int(rules["consecutive_break_days"]))
    else:
        consecutive_break = broken.fillna(False).astype(int).rolling(
            int(rules["consecutive_break_days"])
        ).sum().ge(int(rules["consecutive_break_days"]))
    if exit_factor == "14日RSI低于50，或原MA20连续破位":
        delta = prices.diff()
        gain = delta.clip(lower=0.0).rolling(14, min_periods=14).mean()
        loss = (-delta.clip(upper=0.0)).rolling(14, min_periods=14).mean()
        rsi = 100.0 - 100.0 / (1.0 + gain / loss.replace(0.0, np.nan))
        consecutive_break = consecutive_break | rsi.lt(50.0)
    status = pd.DataFrame(
        {
            "ready": ready.fillna(False),
            "broken": broken.fillna(False),
            "consecutive_break": consecutive_break.fillna(False),
        },
        index=dates,
    )
    return status


def build_inputs(close: pd.DataFrame, amount: pd.DataFrame, rules: dict) -> dict[str, pd.DataFrame]:
    if close.index.has_duplicates or close.columns.has_duplicates:
        raise ValueError("收盘面板日期和代码必须唯一")
    amount = amount.reindex_like(close)
    daily = close.pct_change(fill_method=None)
    history_days = int(rules["history_days"])
    trend_ma = int(rules["trend_ma"])
    exit_ma = int(rules["exit_ma"])
    momentum_days = int(rules["momentum_days"])
    prior_high_days = int(rules["prior_high_days"])
    top_k = int(rules["top_k"])
    ma20 = _rolling_mean(close, exit_ma)
    ma60 = _rolling_mean(close, trend_ma)
    history = close.notna().cumsum()
    vol60 = daily.rolling(trend_ma, min_periods=trend_ma).std()
    median_vol = vol60.median(axis=1, skipna=True)
    ret60 = close / close.shift(trend_ma) - 1.0
    factor = str(rules.get("factor_replacement") or "180日价格收益")
    if factor == "120日价格收益":
        score = close / close.shift(120) - 1.0
    elif factor == "250日价格收益":
        score = close / close.shift(250) - 1.0
    elif factor == "180日收益/60日波动":
        score = close / close.shift(180) - 1.0
        score = score / vol60.replace(0.0, np.nan)
    else:
        score = close / close.shift(momentum_days) - 1.0
    ma60_up = ma60.gt(ma60.shift(1))
    vol_below_median = vol60.lt(median_vol, axis=0)
    pool = (
        history.ge(history_days)
        & ma60.gt(ma60.shift(1))
        & ret60.gt(0.0)
        & vol60.lt(median_vol, axis=0)
        & score.notna()
    )
    # 单标的/合成测试面板没有完整横截面时，中位数未定义的标的仍按趋势条件评估。
    pool = pool.where(median_vol.notna(), history.ge(history_days) & ma60.gt(ma60.shift(1)) & ret60.gt(0.0) & score.notna())
    rank = score.where(pool).rank(axis=1, method="first", ascending=False)
    eligible = rank.le(top_k) & rank.notna()
    prior_high = close.shift(1).rolling(prior_high_days, min_periods=prior_high_days).max()
    depth = prior_high / close - 1.0
    entry_vol = daily.rolling(trend_ma, min_periods=trend_ma).std() * np.sqrt(252.0)
    stretch = close / ma60 - 1.0
    pullback_min = float(rules["pullback_min"])
    pullback = depth.ge(pullback_min)
    entry = eligible & pullback & close.gt(close.shift(1)) & close.ge(ma20)
    secondary_entry = entry.copy()
    secondary_reason = pd.DataFrame(False, index=close.index, columns=close.columns)
    secondary_wash = pd.DataFrame(False, index=close.index, columns=close.columns)
    secondary_confirm = secondary_wash.copy()
    secondary_gap = pd.DataFrame(np.nan, index=close.index, columns=close.columns, dtype=float)
    secondary_gap_ok = secondary_wash.copy()
    secondary_fast_above = secondary_wash.copy()
    secondary_above_trend = secondary_wash.copy()
    if bool(rules.get("secondary_entry", False)):
        # v2 二次站上入场：先有一次深跌，再等收盘连续站回20日线且短均线修复。
        wash_lookback = int(rules["secondary_wash_lookback_days"])
        confirm_days = int(rules["secondary_confirm_days"])
        stretch_cap = float(rules["secondary_stretch_cap"])
        fast_ma = int(rules["secondary_fast_ma"])
        ma_fast = _rolling_mean(close, max(fast_ma, 2))
        exit_gap = close / ma20 - 1.0
        below = exit_gap.le(-pullback_min).fillna(False)
        recent_wash = (
            below.shift(1).fillna(False).astype(float)
            .rolling(wash_lookback, min_periods=1).max().ge(1.0)
        )
        above = exit_gap.ge(0.0).fillna(False)
        confirmed = consecutive_true(above)
        secondary_wash = recent_wash.fillna(False)
        secondary_confirm = confirmed.ge(confirm_days).fillna(False)
        secondary_gap = exit_gap
        secondary_gap_ok = exit_gap.ge(0.0) & exit_gap.le(stretch_cap).fillna(False)
        secondary_fast_above = ma_fast.gt(ma20).fillna(False)
        secondary_above_trend = close.ge(ma60).fillna(False)
        secondary_reason = (
            recent_wash
            & confirmed.ge(confirm_days)
            & exit_gap.le(stretch_cap)
            & ma_fast.gt(ma20)
            & close.ge(ma60)
            & close.gt(close.shift(1))
        ).fillna(False)
        secondary_entry = entry | secondary_reason
    # 2 号策略固定满仓一只；其它字段保留给执行端候选表展示。
    size = entry.astype(float)
    trend_streak = consecutive_true(pool.fillna(False))
    change_20 = close / close.shift(20) - 1.0
    return {
        "eligible": entry.fillna(False),
        "primary_entry": entry.fillna(False),
        "secondary_entry": secondary_reason,
        "secondary_wash": secondary_wash,
        "secondary_confirm": secondary_confirm,
        "secondary_gap": secondary_gap,
        "secondary_gap_ok": secondary_gap_ok,
        "secondary_fast_above": secondary_fast_above,
        "secondary_above_trend": secondary_above_trend,
        "score": score,
        "size": size,
        "stretch": stretch,
        "pullback": depth,
        "turn_up": close.gt(close.shift(1)),
        "pool": pool.fillna(False),
        "ma60_up": ma60_up.fillna(False),
        "ret60": ret60,
        "vol60": vol60,
        "median_vol": median_vol,
        "vol_below_median": vol_below_median.fillna(False),
        "score_ready": score.notna(),
        "rank": rank,
        "change_20": change_20,
        "trend_streak": trend_streak,
        "entry_vol": entry_vol,
        "ma20": ma20,
        "trend120": pool.fillna(False),
    }


def _build_locked_inputs(close: pd.DataFrame, amount: pd.DataFrame, rules: dict) -> dict[str, pd.DataFrame]:
    """locked_daily 子策略指标；全部只用截至当日的横截面数据。"""
    if close.index.has_duplicates or close.columns.has_duplicates:
        raise ValueError("收盘面板日期和代码必须唯一")
    daily = close.pct_change(fill_method=None)
    ma20 = _rolling_mean(close, int(rules["ma_exit"]))
    ma60 = _rolling_mean(close, int(rules["trend_fast"]))
    ma120 = _rolling_mean(close, int(rules["trend_slow"]))
    history = close.notna().cumsum()
    trend60 = close.gt(close.shift(int(rules["trend_fast"]))) & close.gt(ma60)
    trend120 = close.gt(close.shift(int(rules["trend_slow"]))) & close.gt(ma120)
    above20 = close.gt(ma20)
    raw_eligible = (history.ge(int(rules["min_history"]))) & trend60 & trend120 & above20
    eligible = persist_mask(raw_eligible.fillna(False), int(rules["persist_days"]))
    trend_streak = consecutive_true(raw_eligible.fillna(False))
    stretch = close / ma60 - 1.0
    vol = daily.rolling(int(rules["trend_fast"]), min_periods=int(rules["trend_fast"])).std()
    mean_ret = daily.rolling(int(rules["trend_fast"]), min_periods=int(rules["trend_fast"])).mean()
    factor = str(rules.get("factor_replacement") or "60日收益均值/60日波动")
    if factor == "60日价格收益":
        score = close / close.shift(60) - 1.0
    elif factor == "120日收益均值/120日波动":
        vol120 = daily.rolling(120, min_periods=120).std()
        score = daily.rolling(120, min_periods=120).mean() / vol120.replace(0.0, np.nan)
    elif factor == "120日价格收益":
        score = close / close.shift(120) - 1.0
    else:
        score = mean_ret / vol.replace(0.0, np.nan)
    entry_vol = daily.rolling(60, min_periods=60).std() * np.sqrt(252.0)
    size = pd.DataFrame(1.0, index=close.index, columns=close.columns)
    return {
        "eligible": eligible,
        "score": score,
        "size": size,
        "stretch": stretch,
        "trend_streak": trend_streak,
        "entry_vol": entry_vol,
        "ma20": ma20,
        "trend120": trend120.fillna(False),
        "change_20": close / close.shift(20) - 1.0,
    }


def _skip_extended_weak_entries(signal, inputs, close, entry_stretch, entry_gap):
    """高拉伸且弱领先时不追新开仓；不改变已有持仓。"""
    if entry_stretch < 0 or entry_gap < 0:
        raise ValueError("入场拉伸和领先幅度不能为负数")
    snapshots = {pd.Timestamp(row["date"]): row for row in signal.attrs.get("snapshots") or []}
    for day in pd.to_datetime(signal.attrs["rebalance_dates"]):
        chosen = signal.loc[day]
        chosen = chosen[chosen > 0]
        if chosen.empty:
            continue
        code = chosen.index[0]
        prev = close.index[close.index.get_loc(day) - 1]
        if snapshots.get(prev, {}).get("held") == code:
            continue
        ranked = inputs["score"].loc[prev].where(inputs["eligible"].loc[prev]).dropna().sort_values(ascending=False)
        gap = np.inf if len(ranked) < 2 else float(ranked.iloc[0] - ranked.iloc[1])
        stretch = inputs["stretch"].at[prev, code]
        if pd.notna(stretch) and stretch >= entry_stretch and gap < entry_gap:
            signal.loc[day, code] = 0.0
    return signal


def _make_locked_signal(close: pd.DataFrame, amount: pd.DataFrame, start, end, rules: dict) -> pd.DataFrame:
    inputs = _build_locked_inputs(close, amount, rules)
    signal = blocked_signal(
        inputs["score"], inputs["eligible"], inputs["size"], close, inputs["ma20"],
        start=start,
        end=end,
        until_other=bool(rules["until_other"]),
        stretch=inputs["stretch"],
        max_stretch=float(rules["max_stretch"]),
        exit_buffer=float(rules.get("ma_exit_buffer", 0.0)),
        ban_stretch_skip=bool(rules["ban_stretch_skip"]),
        cash_stretch_skip=bool(rules["cash_stretch_skip"]),
        rebalance_days=int(rules["rebalance_days"]),
    )
    vol_cap = rules.get("vol_cap")
    if vol_cap is not None:
        vol = close.pct_change().rolling(60, min_periods=60).std() * np.sqrt(252)
        hot = vol.shift(1).gt(float(vol_cap))
        dates = pd.to_datetime(signal.attrs["rebalance_dates"])
        signal.loc[dates] = signal.loc[dates].mask(hot.loc[dates], signal.loc[dates] * float(rules.get("vol_scale", 0.0)))
    entry_stretch = rules.get("entry_stretch")
    entry_gap = rules.get("entry_gap")
    if entry_stretch is not None and entry_gap is not None:
        signal = _skip_extended_weak_entries(signal, inputs, close, float(entry_stretch), float(entry_gap))
    return signal


def _run_locked_strategy(ohlc: dict[str, pd.DataFrame], config: dict, *, end: str | None = None):
    start = config["window"]["start"]
    close, amount, rules = ohlc["close"], ohlc["amount"], config["locked_daily"]
    window = close.loc[start:end]
    if window.empty:
        raise ValueError("locked_daily 子策略窗口没有行情")
    actual_end = window.index[-1]
    signal = _make_locked_signal(close, amount, start, actual_end, rules)
    costs = config["costs"]
    equity, trades = run_backtest(
        ohlc,
        signal,
        initial_capital=float(costs["initial_capital"]),
        lot_size=int(costs["lot_size"]),
        commission_pct=float(costs["commission_pct"]),
        slippage_pct=float(costs.get("slippage_pct", 0.0)),
        min_commission=float(costs.get("min_commission", 0.0)),
        rebalance_days=int(rules["rebalance_days"]),
        rebalance_execution="next_open",
        rebalance_dates=pd.to_datetime(signal.attrs["rebalance_dates"]),
        max_weight_per_code=1.0,
        max_positions=1,
        allow_add=bool(rules.get("allow_add", False)),
        allow_trim=bool(rules.get("allow_trim", False)),
        atr_stop_mult=None,
        trail_mult=None,
        drawdown_brake=None,
        breakeven_arm=None if rules.get("breakeven_arm") is None else float(rules["breakeven_arm"]),
        start_date=start,
        close_exit_rule=ma20_exit(close, _rolling_mean(close, int(rules["ma_exit"])), exit_buffer=float(rules.get("ma_exit_buffer", 0.0))),
    )
    return equity, trades, signal


def _load_locked20_fallback_spec() -> dict:
    """确保新执行端与预登记边界一致，避免运行时静默漂移。"""
    spec = load_locked20_fallback_spec()
    boundary = spec.get("rules", {}).get("ma20_boundary", {})
    if boundary.get("above_or_equal") != "close >= MA20" or boundary.get("break") != "close < MA20":
        raise ValueError("MA20边界必须写死为站上>=、跌破<")
    if boundary.get("break_with_buffer") != "close < MA20 * (1 - 0.005)":
        raise ValueError("MA20缓冲卖出边界必须写死为严格小于")
    return spec


def _make_fallback_target(
    close: pd.DataFrame,
    amount: pd.DataFrame,
    start,
    end,
    config: dict,
    third_ready_override: pd.Series | None = None,
) -> pd.DataFrame:
    """单一满仓：主策略、2号补位、601988兜底策略按优先级执行。"""
    core_close, core_amount = _core_panels(close, amount, config)
    primary = _make_locked_signal(core_close, core_amount, start, end, config["locked_daily"])
    fallback = make_signal(core_close, core_amount, start, end, config["strategy2"])
    ma20 = _rolling_mean(close, int(config["locked_daily"]["ma_exit"]))
    buffer = float(config["locked_daily"].get("ma_exit_buffer", 0.0))
    target = pd.DataFrame(0.0, index=close.index, columns=close.columns)
    # 目标在执行日T上表达T-1收盘信号；先索引后赋值，避免链式索引。
    execution_target = target.copy()
    primary_snaps = {row["date"]: row for row in primary.attrs.get("snapshots") or []}
    fallback_snaps = {row["date"]: row for row in fallback.attrs.get("snapshots") or []}
    third_code = str(config["third_choice"]["code"])
    third_status = _third_choice_status(
        close, third_code, config["third_choice"], start=pd.Timestamp(start), end=pd.Timestamp(end)
    )
    if third_ready_override is not None:
        if not isinstance(third_ready_override, pd.Series):
            raise ValueError("third_ready_override必须是布尔Series")
        third_ready_override = third_ready_override.reindex(close.index).fillna(False).astype(bool)
        if third_ready_override.index.has_duplicates:
            raise ValueError("third_ready_override日期必须唯一")
    all_dates = close.loc[start:end].index
    primary_schedule_dates = set(pd.to_datetime(primary.attrs["rebalance_dates"]))
    primary_position: str | None = None
    mode_by_date: dict[str, str] = {}
    decisions: list[dict] = []
    snapshots: list[dict] = []
    third_active = False
    third_peak_close = 0.0
    third_tail_exit_pending = False
    third_reentry_peak_close = 0.0
    priority_reentry_cooldown_days = int(config["third_choice"].get("priority_reentry_cooldown_days", 0) or 0)
    if priority_reentry_cooldown_days < 0:
        raise ValueError("601988优先级让位后冷却天数必须是非负整数")
    priority_reentry_cooldown_until = -1
    previous_mode = ""
    tail_drawdown = float(config["third_choice"].get("tail_drawdown", 0.0))
    peak_recovery_reentry = bool(config["third_choice"].get("peak_recovery_reentry", False))
    if not np.isfinite(tail_drawdown) or not 0.0 < tail_drawdown < 1.0:
        if tail_drawdown != 0.0:
            raise ValueError("601988尾部止损阈值必须在(0,1)内，或为0表示关闭")
    for index, date in enumerate(all_dates):
        key = str(date.date())
        primary_snap = primary_snaps[key]
        if date in primary_schedule_dates:
            primary_weights = primary.loc[date]
            primary_weights = primary_weights[primary_weights > 0]
            if len(primary_weights) > 1:
                raise ValueError("locked_daily主策略在单一账户模式出现多目标")
            primary_position = str(primary_weights.index[0]) if len(primary_weights) == 1 else None
        primary_target = primary_position
        primary_held = primary_snap.get("held")
        primary_pending = primary_snap.get("pending_sell")
        fallback_signal = fallback_snaps[key].get("target_code")
        # 兜底策略沿用全端时序：T-1收盘条件决定T开盘目标；T收盘破位只排队T+1卖出。
        date_position = int(close.index.get_loc(date))
        prior_date = close.index[date_position - 1] if date_position > 0 else None
        if third_ready_override is None:
            third_ready = bool(third_status.at[prior_date, "ready"]) if prior_date is not None else False
        else:
            third_ready = bool(third_ready_override.at[prior_date]) if prior_date is not None else False
        third_exit_signal = (
            bool(third_status.at[prior_date, "consecutive_break"])
            if prior_date is not None
            else False
        )
        if third_reentry_peak_close > 0.0 and prior_date is not None:
            third_ready = (
                third_ready
                and peak_recovery_reentry
                and float(close.at[prior_date, third_code]) > third_reentry_peak_close
            )
        if third_tail_exit_pending:
            third_exit_signal = True
        third_tail_exit_pending = False
        if primary_target or fallback_signal:
            third_active = False
            third_peak_close = 0.0
            if previous_mode == "third":
                priority_reentry_cooldown_until = index + priority_reentry_cooldown_days
        elif third_active and third_exit_signal:
            third_active = False
            third_reentry_peak_close = third_peak_close
            third_peak_close = 0.0
        elif not third_active and third_ready:
            if index > priority_reentry_cooldown_until:
                third_active = True
                third_peak_close = 0.0
                third_reentry_peak_close = 0.0
        if primary_target:
            current, mode = primary_target, "primary"
        elif fallback_signal:
            current, mode = fallback_signal, "fallback"
        elif third_active:
            current, mode = third_code, "third"
        else:
            current, mode = None, "cash"
        mode_by_date[key] = mode
        third_reentry_blocked = (
            not third_active
            and third_ready
            and index <= priority_reentry_cooldown_until
        )

        if current:
            execution_target.at[date, current] = 1.0
        broken = bool(exit_broken(close, ma20, buffer).at[date, current]) if current else False
        third_exit_reason = ""
        if mode == "third" and bool(third_status.at[date, "consecutive_break"]):
            third_exit_reason = "third_ma20_break"
        elif (
            mode == "third"
            and tail_drawdown > 0.0
            and third_peak_close > 0.0
            and float(close.at[date, third_code]) <= third_peak_close * (1.0 - tail_drawdown)
        ):
            third_exit_reason = "third_tail_stop"
        third_exit = bool(third_exit_reason)
        if third_exit:
            third_tail_exit_pending = True
        if mode == "third":
            third_peak_close = max(third_peak_close, float(close.at[date, third_code]))
        pending_sell = current if broken else None
        third_pending_sell = current if third_exit else None
        # 主仓收盘破位即视为一次明确退出：当日仍记录旧主仓并排队次开卖出，
        # 次日起按 2 号/第三层/现金的既有优先级重新决定目标。
        if mode == "primary" and broken:
            primary_position = None
        decisions.append(
            {
                "date": key,
                "mode": mode,
                "target_code": current,
                "primary_target": primary_target,
                "primary_held": primary_held,
                "primary_pending_sell": primary_pending,
                "fallback_target": fallback_signal,
                "third_target": third_code if third_ready else None,
                "third_exit": third_exit,
                "third_exit_reason": third_exit_reason,
                "third_pending_sell": third_pending_sell,
                "third_reentry_blocked": third_reentry_blocked,
            }
        )
        snapshots.append(
            {
                "date": key,
                "held": current,
                "pending_sell": pending_sell,
                "mode": mode,
                "rebalance": True,
                "primary_target": primary_target,
                "fallback_target": fallback_signal,
                "third_target": third_code if third_ready else None,
                "third_exit": third_exit,
                "third_exit_reason": third_exit_reason,
                "third_pending_sell": third_pending_sell,
                "third_reentry_blocked": third_reentry_blocked,
            }
        )
        previous_mode = mode
    execution_target.attrs["rebalance_dates"] = [str(date.date()) for date in all_dates]
    execution_target.attrs["decisions"] = decisions
    execution_target.attrs["snapshots"] = snapshots
    execution_target.attrs["mode_by_date"] = mode_by_date
    return execution_target


def _fallback_exit_rule(close: pd.DataFrame, config: dict, signal: pd.DataFrame):
    """原策略退出优先：主策略用MA20缓冲，兜底策略用自身预登记退出。"""
    core_close = close.loc[:, universe_codes(config)]
    primary_exit = ma20_exit(
        core_close,
        _rolling_mean(core_close, int(config["locked_daily"]["ma_exit"])),
        exit_buffer=float(config["locked_daily"]["ma_exit_buffer"]),
    )
    mode_by_date = signal.attrs["mode_by_date"]
    snapshots_by_date = {row["date"]: row for row in signal.attrs.get("snapshots") or []}

    def close_exit_for_priority(position: int, quantity: np.ndarray, entry: np.ndarray) -> dict[int, str]:
        date = close.index[position]
        key = str(date.date())
        mode = mode_by_date.get(key)
        # 只有主策略套用MA20缓冲；兜底策略用自身预登记退出；2号由目标状态机退出。
        if mode == "primary":
            return primary_exit(position, quantity, entry)
        if mode != "third":
            return {}
        snapshot = snapshots_by_date.get(key) or {}
        if not snapshot.get("third_exit"):
            return {}
        code = str(config["third_choice"]["code"])
        column = int(close.columns.get_loc(code))
        return {column: str(snapshot.get("third_exit_reason") or "third_exit")} if quantity[column] > 0 else {}

    return close_exit_for_priority


def _execute_fallback_target(
    ohlc: dict[str, pd.DataFrame],
    config: dict,
    signal: pd.DataFrame,
    *,
    allow_add: bool = False,
    allow_trim: bool = False,
    rebalance_dates: pd.DatetimeIndex | None = None,
    start_date: str | None = None,
    signal_close: pd.DataFrame | None = None,
    corporate_actions=(),
    price_basis: str = "unspecified",
):
    """用同一个撮合引擎执行原目标或保护后的有效目标。

    信号来自 qfq 面板，撮合与估值必须使用 raw 面板和公司行动台账；
    否则复权价会在分红/拆分处重复调整。
    """
    close = ohlc["close"]
    costs = config["costs"]
    if signal_close is not None:
        # close_exit_rule 按位置取前收；索引错位会静默套用错误标的的退出规则。
        if not signal_close.index.equals(close.index) or not signal_close.columns.equals(close.columns):
            raise AssertionError("signal_close 与撮合行情日期或代码不一致")
    if rebalance_dates is None:
        rebalance_dates = pd.to_datetime(signal.attrs["rebalance_dates"])
    equity, trades = run_backtest(
        ohlc,
        signal,
        initial_capital=float(costs["initial_capital"]),
        lot_size=int(costs["lot_size"]),
        commission_pct=float(costs["commission_pct"]),
        slippage_pct=float(costs.get("slippage_pct", 0.0)),
        min_commission=float(costs.get("min_commission", 0.0)),
        rebalance_days=1,
        rebalance_execution="next_open",
        rebalance_dates=rebalance_dates,
        max_weight_per_code=1.0,
        max_positions=1,
        allow_add=allow_add,
        allow_trim=allow_trim,
        atr_stop_mult=None,
        trail_mult=None,
        drawdown_brake=None,
        breakeven_arm=None,
        start_date=start_date or config["window"]["start"],
        close_exit_rule=_fallback_exit_rule(signal_close if signal_close is not None else close, config, signal),
        corporate_actions=corporate_actions,
        price_basis=price_basis,
    )
    return equity, trades


def run_locked20_fallback(
    ohlc: dict[str, pd.DataFrame],
    config: dict,
    *,
    end: str | None = None,
    execution_ohlc: dict[str, pd.DataFrame] | None = None,
    corporate_actions=(),
    allow_research_factor: bool = False,
    third_ready_override: pd.Series | None = None,
):
    """运行locked20主策略 + 2号v2空仓补位单一账户。"""
    if "breakeven_arm" in config.get("locked_daily", {}):
        raise ValueError("locked_daily.breakeven_arm未接入当前执行端，不能作为生产参数")
    _load_locked20_fallback_spec()
    allow_research_factor = allow_research_factor or bool(
        config["third_choice"].get("tail_drawdown", 0.0)
    )
    expected_fingerprint = load_locked20_fallback_spec().get("config_fingerprint")
    research_factor = any(
        "factor_replacement" in config.get(layer, {})
        for layer in ("locked_daily", "strategy2")
    ) or (
        "factor_replacement" in config.get("third_choice", {})
        and config["third_choice"].get("factor_replacement") != "无自体退出"
    ) or float(config.get("third_choice", {}).get("tail_drawdown", 0.0) or 0.0) > 0.0 or bool(
        config.get("third_choice", {}).get("research_baseline", False)
    ) or int(config.get("third_choice", {}).get("priority_reentry_cooldown_days", 0) or 0) > 0
    if research_factor and not allow_research_factor:
        raise ValueError("研究因子替换不能通过生产执行入口")
    if not research_factor and locked20_fallback_fingerprint(config) != expected_fingerprint:
        raise ValueError("locked20 fallback绑定指纹与预登记不一致")
    if "close" not in ohlc:
        raise ValueError("缺少行情close面板")
    start = config["window"]["start"]
    close = ohlc["close"]
    evaluation_ohlc = ohlc
    if end is not None and close.index.max() > pd.Timestamp(end):
        # 信号和撮合都截断到评估窗口，防止完整行情面板把end后的日期继续纳入回测。
        evaluation_ohlc = {name: panel.loc[:end] for name, panel in ohlc.items()}
        close = evaluation_ohlc["close"]
    window = close.loc[start:end]
    if window.empty:
        raise ValueError("locked20 fallback窗口没有行情")
    actual_end = window.index[-1]
    execution = execution_ohlc or evaluation_ohlc
    if execution_ohlc is not None:
        execution = {
            name: panel.loc[:actual_end] if end is not None else panel
            for name, panel in execution_ohlc.items()
        }
    signal = _make_fallback_target(
        close,
        ohlc["amount"],
        start,
        actual_end,
        config,
        third_ready_override=third_ready_override,
    )
    # 回测结果从正式窗口末尾截断，避免完整行情面板把end后的日期继续纳入回测。
    signal = signal.loc[:actual_end]
    equity, trades = _execute_fallback_target(
        execution,
        config,
        signal,
        signal_close=close,
        corporate_actions=corporate_actions,
        price_basis="raw" if (corporate_actions or execution_ohlc is not None) else "unspecified",
    )
    return equity, trades, signal


def make_locked20_fallback_instruction(
    close: pd.DataFrame,
    amount: pd.DataFrame,
    asof,
    config: dict,
    *,
    signal: pd.DataFrame | None = None,
    equity: pd.Series | None = None,
    account_start: str | None = None,
) -> dict:
    """生成locked20主策略+2号补位的下一开盘指令。"""
    asof = pd.Timestamp(asof)
    if asof not in close.index:
        raise ValueError("截止日期不在行情里")
    start = account_start or config["window"]["start"]
    make_target = reference_target if account_start else _make_fallback_target
    if signal is None:
        signal = make_target(close, amount, start, asof, config)
    snapshots = signal.attrs.get("snapshots") or []
    snap = next((row for row in snapshots if row["date"] == str(asof.date())), None)
    if snap is None:
        raise ValueError("locked20 fallback收盘状态缺失")

    later = close.index[close.index > asof]
    from core.trading_calendar import next_session

    evaluation_end = pd.Timestamp(later[0]) if len(later) else pd.Timestamp(next_session(str(asof.date())))
    next_key = str(evaluation_end.date())
    snap_next = next((row for row in snapshots if row["date"] == next_key), None)
    if snap_next is None:
        # 没有现成的下一交易日状态时，只用 asof 及之前的数据外推；
        # 空行保证不会读到 asof 之后的收盘。
        empty = pd.DataFrame(index=[evaluation_end], columns=close.columns, dtype=float)
        extended_close = pd.concat([close.loc[:asof], empty]).sort_index()
        extended_amount = pd.concat([amount.reindex_like(close).loc[:asof], empty]).sort_index()
        signal = make_target(extended_close, extended_amount, start, evaluation_end, config)
        snapshots = signal.attrs.get("snapshots") or []
        snap_next = next((row for row in snapshots if row["date"] == next_key), None)
    if snap_next is None:
        raise ValueError("locked20 fallback下一交易日状态缺失")
    actual_positions = equity.attrs.get("positions_end") if equity is not None else None
    held_codes = [code for code, quantity in (actual_positions or {}).items() if quantity > 0]
    if len(held_codes) > 1:
        raise ValueError("标准模型只支持单一持仓")
    held = (held_codes[0] if held_codes else None) if actual_positions is not None else snap.get("held")
    pending_sell = snap.get("pending_sell")
    next_mode = snap_next.get("mode")
    target = signal.loc[evaluation_end]
    targets = list(target[target > 0].index)
    if len(targets) > 1:
        raise ValueError("标准模型下一开盘出现多个目标")
    next_held = str(targets[0]) if targets else None
    pending_exits = (
        dict((equity.attrs.get("exit_queue_end") or {}).get(str(asof.date())) or {})
        if equity is not None
        else {}
    )
    if held is not None and held in pending_exits:
        pending_sell = pending_exits[held]
    if next_held in pending_exits or (actual_positions is None and next_held == pending_sell):
        next_held = None
    if next_held and next_held != held:
        action, code, weight = "BUY", next_held, 1.0
        sold = pending_sell or held
        mode_name = {"primary": "主策略", "fallback": "2号补位", "third": "兜底策略"}.get(next_mode, next_mode)
        reason = f"先卖出 {sold}，再买入{mode_name}目标" if sold else f"买入{mode_name}目标"
    elif next_held:
        action, code, weight, reason = "HOLD", next_held, 1.0, "继续持有当前目标"
    elif held:
        action, code, weight, reason = "SELL", held, 0.0, "目标消失或触发退出，下一开盘清仓"
    else:
        action, code, weight, reason = "CASH", None, 0.0, "主策略和2号补位均无目标"
    return {
        "asof": str(asof.date()),
        "action": action,
        "code": code,
        "weight": weight,
        "reason": reason,
        "held": held,
        "pending_sell": pending_sell,
        "banned": [],
        "cash_skip": False,
        "unconstrained": None,
        "stretch_ok_first": None,
        "rebalance_today": False,
        "next_session": next_key,
        "equity_end": None if equity is None or asof not in equity.index else float(equity.at[asof]),
        "children": {},
        "fallback_candidates": [],
        "fallback_instruction": None,
        "candidates": [],
        "third_choice": {
            "code": str(config["third_choice"]["code"]),
            "name": str(config["third_choice"].get("name") or ""),
            "label": "兜底策略",
            "ready": bool(snap_next.get("third_target")),
            "active": next_mode == "third",
            "exit": bool(snap_next.get("third_exit")),
        },
    }


def reference_target(close, amount, account_start, end, config):
    """公开账户口径：上线前按上线日重置，切点后改用连续锚点。

    只替换信号锚点，不重写已发布的 2026-10-25 ~ 2026-11-01 路径。
    """
    legacy = _make_fallback_target(close, amount, account_start, end, config)
    if pd.Timestamp(end) < pd.Timestamp(REFERENCE_SIGNAL_CUTOVER):
        return legacy
    continuous = _make_fallback_target(close, amount, config["window"]["start"], end, config)
    legacy.loc[REFERENCE_SIGNAL_CUTOVER:] = continuous.loc[REFERENCE_SIGNAL_CUTOVER:]
    for key in ("snapshots", "decisions"):
        legacy.attrs[key] = [row for row in legacy.attrs[key] if row["date"] < REFERENCE_SIGNAL_CUTOVER] + [
            row for row in continuous.attrs[key] if row["date"] >= REFERENCE_SIGNAL_CUTOVER
        ]
    legacy.attrs["mode_by_date"].update(
        {
            key: mode
            for key, mode in continuous.attrs["mode_by_date"].items()
            if key >= REFERENCE_SIGNAL_CUTOVER
        }
    )
    return legacy


def make_signal(close: pd.DataFrame, amount: pd.DataFrame, start, end, rules: dict) -> pd.DataFrame:
    inputs = build_inputs(close, amount, rules)
    dates = close.index
    start_ts, end_ts = pd.Timestamp(start), pd.Timestamp(end)
    window = dates[(dates >= start_ts) & (dates <= end_ts)]
    if window.empty or dates.get_loc(window[0]) == 0:
        raise ValueError("策略窗口没有行情或缺少预热收盘")
    start_pos, end_pos = int(dates.get_loc(window[0])), int(dates.get_loc(window[-1]))
    target = pd.DataFrame(0.0, index=dates, columns=close.columns)
    held: str | None = None
    entry_signal_close = 0.0
    peak_signal_close = 0.0
    entry_signal: dict[str, dict[str, str | float]] = {}
    blocked_until: dict[str, int] = {}
    decisions: list[dict] = []
    snapshots: list[dict] = []
    for pos in range(start_pos, end_pos + 1):
        signal_pos, signal_date, fill_date = pos - 1, dates[pos - 1], dates[pos]
        previous, action, reason = held, "hold", ""
        price = close.at[signal_date, held] if held is not None else np.nan
        ma_value = inputs["ma20"].at[signal_date, held] if held is not None else np.nan
        if held is not None and pd.notna(price) and pd.notna(ma_value) and bool(price < ma_value):
            blocked_until[held] = signal_pos + int(rules["rebuy_block_days"])
            reason, action, held, entry_signal_close, peak_signal_close = "ma", "sell", None, 0.0, 0.0
        elif held is not None and bool(rules.get("profit_trailing_exit", False)):
            peak_signal_close = max(peak_signal_close, float(price))
            armed = peak_signal_close >= entry_signal_close * (1.0 + float(rules["profit_trail_arm"]))
            gave_back = peak_signal_close > 0.0 and float(price) <= peak_signal_close * (
                1.0 - float(rules["profit_trail_giveback"])
            )
            if armed and gave_back:
                blocked_until[held] = signal_pos + int(rules["rebuy_block_days"])
                reason, action, held, entry_signal_close, peak_signal_close = (
                    "profit_trail", "sell", None, 0.0, 0.0,
                )
        blocked = {code for code, until in blocked_until.items() if until >= signal_pos}
        if held is None:
            primary = inputs["primary_entry"].loc[signal_date]
            secondary = inputs["secondary_entry"].loc[signal_date]
            eligible = inputs["eligible"].loc[signal_date]
            ranked = inputs["score"].loc[signal_date].where(primary | secondary)
            for code in blocked:
                if code in ranked.index:
                    ranked.loc[code] = np.nan
            chosen = ranked.dropna().sort_values(ascending=False)
            if not chosen.empty:
                held = str(chosen.index[0])
                entry_signal_close = float(close.at[signal_date, held])
                peak_signal_close = entry_signal_close
                entry_signal[held] = {
                    "signal_date": str(signal_date.date()),
                    "close": entry_signal_close,
                }
                target.at[fill_date, held] = 1.0
                action = "buy"
                reason = "8%回踩入场" if bool(primary.get(held, False)) else "二次站上入场"
        elif held is not None:
            target.at[fill_date, held] = 1.0
        pending_sell = None
        if held is not None and fill_date in close.index:
            ma_at_fill = inputs["ma20"].at[fill_date, held]
            if pd.notna(ma_at_fill) and float(close.at[fill_date, held]) < float(ma_at_fill):
                pending_sell = held
        decisions.append(
            {
                "date": str(fill_date.date()),
                "signal_date": str(signal_date.date()),
                "held": held or "",
                "previous": previous or "",
                "action": action if previous != held else ("hold" if held else "flat"),
                "reason": reason,
                "blocked": ",".join(sorted(blocked)),
            }
        )
        # 快照记录成交日收盘后的状态，供 next_open_instruction 读取下一根开盘动作。
        snapshots.append(
            {
                "date": str(fill_date.date()),
                "held": held,
                "pending_sell": pending_sell,
                "target_code": held,
                "target_weight": 1.0 if held else 0.0,
                "rebalance": True,
                "banned": sorted(blocked),
                "ever_sold": bool(blocked_until),
            }
        )
    # 每个交易日都重新确认目标；卖出请求由收盘风控排到下一开盘。
    target.attrs["rebalance_dates"] = [str(day.date()) for day in window]
    target.attrs["entry_signal_close"] = {
        str(code): float(info["close"]) for code, info in entry_signal.items()
    }
    target.attrs["entry_signal_close_dates"] = {
        str(code): pd.Timestamp(str(info["signal_date"])) for code, info in entry_signal.items()
    }
    target.attrs["decisions"] = decisions
    target.attrs["snapshots"] = snapshots
    target.attrs["strategy"] = "strategy2_v2_profit_lock"
    return target


def make_locked_instruction(close: pd.DataFrame, amount: pd.DataFrame, asof, config: dict, *, equity: pd.Series | None = None) -> dict:
    """生成 locked_daily 子账户下一开盘指令。"""
    asof = pd.Timestamp(asof)
    if asof not in close.index:
        raise ValueError("locked_daily 截止日期不在行情里")
    rules = config["locked_daily"]
    start = config["window"]["start"]
    later = close.index[close.index > asof]
    evaluation_end = pd.Timestamp(later[0]) if len(later) else asof + pd.offsets.BusinessDay(1)
    if evaluation_end not in close.index:
        empty = pd.DataFrame(index=[evaluation_end], columns=close.columns, dtype=float)
        close_eval = pd.concat([close, empty]).sort_index()
        amount_eval = pd.concat([amount.reindex_like(close), empty]).sort_index()
    else:
        close_eval, amount_eval = close, amount

    signal = _make_locked_signal(close_eval, amount_eval, start, evaluation_end, rules)
    schedule_dates = [str(date) for date in signal.attrs.get("rebalance_dates") or []]
    next_rebalance_date = next((date for date in schedule_dates if date > str(asof.date())), None)
    if next_rebalance_date is None and schedule_dates:
        # 已到历史调仓序列末尾时，从最后一次调仓日按20个交易日往后推。
        cursor = pd.Timestamp(schedule_dates[-1])
        step = int(rules["rebalance_days"])
        for _ in range(step):
            later = close_eval.index[close_eval.index > cursor]
            cursor = pd.Timestamp(later[0]) if len(later) else cursor + pd.offsets.BDay(1)
        next_rebalance_date = str(cursor.date())
    inputs = _build_locked_inputs(close, amount, rules)
    snapshots = signal.attrs.get("snapshots") or []
    asof_key, next_key = str(asof.date()), str(evaluation_end.date())
    snap = next((row for row in snapshots if row["date"] == asof_key), None)
    snap_next = next((row for row in snapshots if row["date"] == next_key), None)
    if snap is None or snap_next is None:
        raise ValueError("locked_daily 子策略收盘状态不完整")

    held = snap["held"]
    pending_sell = snap["pending_sell"]
    rebalance_next = bool(snap_next.get("rebalance"))
    if rebalance_next:
        target_code = snap_next["target_code"]
        target_weight = float(snap_next["target_weight"])
        if target_code and (target_code != held or pending_sell):
            action, code, weight = "BUY", target_code, target_weight
            reason = f"先卖出 {pending_sell or held}，再买入第一名" if pending_sell or held else "调仓日买入第一名"
        elif target_code:
            action, code, weight, reason = "HOLD", target_code, target_weight, "调仓日继续持有"
        elif held:
            action, code, weight, reason = "SELL", held, 0.0, "调仓日无合格标的，下一开盘清仓"
        else:
            action, code, weight, reason = "CASH", None, 0.0, "调仓日无合格标的，继续空仓"
    elif pending_sell:
        buffer = float(rules.get("ma_exit_buffer", 0.0))
        reason = "跌破20日均线，下一开盘卖出" if buffer == 0 else f"跌破20日均线{buffer:.1%}，下一开盘卖出"
        action, code, weight = "SELL", pending_sell, 0.0
    elif held:
        action, code, weight, reason = "HOLD", held, float(snap["target_weight"]), "非调仓日继续持有"
    else:
        action, code, weight, reason = "CASH", None, 0.0, "空仓等待下一调仓日"

    decision = next((row for row in signal.attrs.get("decisions") or [] if row["date"] == next_key), None)
    if decision is not None:
        banned = [code for code in str(decision.get("banned") or "").split(",") if code]
        unconstrained = decision.get("unconstrained")
        stretch_ok_first = decision.get("stretch_ok_first")
        cash_skip = bool(decision.get("cash_skip"))
    else:
        banned = list(snap["banned"])
        unconstrained, _ = _pick(inputs["score"], inputs["eligible"], inputs["size"], asof, set())
        stretch_ok_first, _ = _pick(
            inputs["score"], inputs["eligible"], inputs["size"], asof, set(),
            stretch=inputs["stretch"], max_stretch=float(rules["max_stretch"]),
        )
        cash_skip = bool(held is None and snap.get("ever_sold") and unconstrained and unconstrained != stretch_ok_first)
    ranked = []
    eligible = inputs["eligible"].loc[asof]
    score = inputs["score"].loc[asof]
    size = inputs["size"].loc[asof]
    stretch = inputs["stretch"].loc[asof]
    change_20 = inputs["change_20"].loc[asof]
    trend_streak = inputs["trend_streak"].loc[asof]
    entry_vol = inputs["entry_vol"].loc[asof]
    eligible_score = score.where(eligible)
    first_score = eligible_score.max(skipna=True)
    second_score = eligible_score.mask(eligible_score.eq(first_score)).max(skipna=True)
    lead = np.inf if not np.isfinite(second_score) else float(first_score - second_score)
    names = display_names(config)
    for name in score.sort_values(ascending=False).index:
        code_key = str(name)
        change_value = change_20.get(name, np.nan)
        streak_value = trend_streak.get(name, np.nan)
        ranked.append(
            {
                "code": code_key,
                "name": names.get(code_key, ""),
                "eligible": bool(eligible.get(name, False)),
                "score": None if not np.isfinite(score.get(name, np.nan)) else float(score.get(name)),
                "size": None if not np.isfinite(size.get(name, np.nan)) else float(size.get(name)),
                "stretch": None if not np.isfinite(stretch.get(name, np.nan)) else float(stretch.get(name)),
                "change_20": None if not np.isfinite(change_value) else float(change_value),
                "trend_days": None if not np.isfinite(streak_value) else int(streak_value),
                "entry_vol": None if not np.isfinite(entry_vol.get(name, np.nan)) else float(entry_vol.get(name)),
                "lead": None if not np.isfinite(lead) else float(lead),
                "banned": code_key in banned,
            }
        )
    return {
        "child": "locked_daily",
        "asof": asof_key,
        "next_session": next_key,
        "action": action,
        "code": code,
        "weight": weight,
        "reason": reason,
        "held": held,
        "pending_sell": pending_sell,
        "banned": banned,
        "cash_skip": cash_skip,
        "candidates": ranked,
        "unconstrained": unconstrained,
        "stretch_ok_first": stretch_ok_first,
        "rebalance_next": rebalance_next,
        "next_rebalance_date": next_rebalance_date,
        "equity_end": None if equity is None or asof not in equity.index else float(equity.at[asof]),
    }


def run_strategy(ohlc: dict[str, pd.DataFrame], config: dict, *, end: str | None = None):
    start = config["window"]["start"]
    close, amount = _core_panels(ohlc["close"], ohlc["amount"], config)
    window = close.loc[start:end]
    if window.empty:
        raise ValueError("策略窗口没有行情")
    actual_end = window.index[-1]
    # Strategy4 config nests Strategy2 rules under the child key.
    config = {**config, "rules": config["strategy2"]}
    rules = config["rules"]
    signal = make_signal(close, amount, start, actual_end, rules)
    costs = config["costs"]
    equity, trades = run_backtest(
        ohlc,
        signal,
        initial_capital=float(costs["initial_capital"]),
        lot_size=int(costs["lot_size"]),
        commission_pct=float(costs["commission_pct"]),
        slippage_pct=float(costs.get("slippage_pct", 0.0)),
        min_commission=float(costs.get("min_commission", 0.0)),
        rebalance_days=1,
        rebalance_execution="next_open",
        rebalance_dates=pd.to_datetime(signal.attrs["rebalance_dates"]),
        max_weight_per_code=1.0,
        max_positions=1,
        allow_add=False,
        allow_trim=False,
        atr_stop_mult=None,
        trail_mult=None,
        drawdown_brake=None,
        breakeven_arm=None,
        start_date=start,
        close_exit_rule=_close_exit_rule(
            close,
            _rolling_mean(close, int(rules["exit_ma"])),
            rules,
            signal.attrs.get("entry_signal_close", {}),
            signal.attrs.get("entry_signal_close_dates", {}),
        ),
    )
    return equity, trades, signal


def run_overlay(
    ohlc: dict[str, pd.DataFrame],
    config: dict,
    *,
    end: str | None = None,
):
    """真实组合账本：两个子账户各占50%初始资金，独立复利后合计。"""
    child_capital = float(config["costs"].get("child_initial_capital", 5000.0))
    locked_config = {**config, "costs": {**config["costs"], "initial_capital": child_capital}}
    locked_equity, locked_trades, _locked_signal = _run_locked_strategy(ohlc, locked_config, end=end)
    strategy2_equity, strategy2_trades, _strategy2_signal = run_strategy(ohlc, locked_config, end=end)
    if not locked_equity.index.equals(strategy2_equity.index):
        raise ValueError("两个子策略的交易日历必须一致")
    locked_weight = float(config["overlay"]["locked_daily_weight"])
    strategy2_weight = float(config["overlay"]["strategy2_weight"])
    if abs(locked_weight + strategy2_weight - 1.0) > 1e-12:
        raise ValueError("组合层权重合计必须为100%")
    overlay_equity = locked_equity + strategy2_equity
    overlay_equity.attrs["initial_capital"] = float(config["costs"]["initial_capital"])
    overlay_equity.attrs["locked_daily_weight"] = locked_weight
    overlay_equity.attrs["strategy2_weight"] = strategy2_weight
    return (
        overlay_equity,
        locked_equity,
        strategy2_equity,
        locked_trades,
        strategy2_trades,
        _locked_signal,
        _strategy2_signal,
    )


def _close_exit_rule(
    close: pd.DataFrame,
    ma20: pd.DataFrame,
    rules: dict,
    entry_signal_close: dict[str, float],
    entry_signal_close_dates: dict[str, pd.Timestamp],
):
    """回测收盘检查队列下一开盘卖出；浮盈止盈按信号日收盘计算。"""
    codes = list(close.columns)
    ma_exit = ma20_exit(close, ma20, exit_buffer=0.0)
    if not bool(rules.get("profit_trailing_exit", False)):
        return ma_exit
    reasons = pd.DataFrame("", index=close.index, columns=codes, dtype=object)
    for code in codes:
        if code not in entry_signal_close:
            continue
        reasons[code] = profit_trail_reason(
            close[[code]],
            ma20[[code]],
            entry_signal_close=pd.Series([entry_signal_close[code]], index=[entry_signal_close_dates[code]]),
            arm=float(rules["profit_trail_arm"]),
            giveback=float(rules["profit_trail_giveback"]),
        )[code]

    def review(position: int, quantity: np.ndarray, _entry: np.ndarray) -> dict[int, str]:
        date = close.index[position]
        exits = ma_exit(position, quantity, _entry)
        for code in codes:
            column = codes.index(code)
            reason = str(reasons.at[date, code])
            if quantity[column] <= 0 or not reason:
                continue
            exits.setdefault(column, reason)
        return exits

    return review


def next_open_instruction(
    close: pd.DataFrame,
    amount: pd.DataFrame,
    asof,
    config: dict,
    *,
    signal: pd.DataFrame | None = None,
    inputs: dict | None = None,
    equity: pd.Series | None = None,
) -> dict:
    asof = pd.Timestamp(asof)
    if asof not in close.index:
        raise ValueError("截止日期不在行情里")
    rules = config.get("rules") or config["strategy2"]
    start = config["window"]["start"]
    inputs = inputs if inputs is not None else build_inputs(close, amount, rules)

    later = close.index[close.index > asof]
    # 回测在下一交易日 T 的开盘执行 T-1 收盘产生的信号。缓存若还没有 T，
    # 用下一个工作日占位，让同一状态机生成下一开盘要用的状态。
    evaluation_end = pd.Timestamp(later[0]) if len(later) else asof + pd.offsets.BusinessDay(1)
    if evaluation_end in close.index:
        close_eval = close
        amount_eval = amount
    else:
        empty = pd.DataFrame(index=[evaluation_end], columns=close.columns, dtype=float)
        close_eval = pd.concat([close, empty]).sort_index()
        amount_eval = pd.concat([amount.reindex_like(close), empty]).sort_index()

    next_key = str(evaluation_end.date())
    existing_snapshots = (signal.attrs.get("snapshots") or []) if signal is not None else []
    # 传入的 signal 通常只算到信号日；缺少下一交易日快照时必须重算。
    if (
        signal is None
        or evaluation_end not in signal.index
        or not any(row["date"] == next_key for row in existing_snapshots)
    ):
        signal = make_signal(close_eval, amount_eval, start, evaluation_end, rules)

    snapshots = signal.attrs.get("snapshots") or []
    asof_key = str(asof.date())
    snap = next((row for row in snapshots if row["date"] == asof_key), None)
    snap_next = next((row for row in snapshots if row["date"] == next_key), None)
    if snap is None or snap_next is None:
        raise ValueError("收盘状态日期和下一交易日不一致")

    decision = next(
        (row for row in (signal.attrs.get("decisions") or []) if row["date"] == next_key),
        None,
    )
    held = snap["held"]
    pending_sell = snap["pending_sell"]
    next_signal_ready = bool(snap_next.get("rebalance"))
    if next_signal_ready:
        target_code = snap_next["target_code"]
        target_weight = float(snap_next["target_weight"])
    else:
        target_code = snap["target_code"]
        target_weight = float(snap["target_weight"])

    # 以回测引擎在下一开盘实际会留下的持仓为准，而不是只看信号日快照。
    if next_signal_ready:
        if target_code and (not held or pending_sell):
            action, code, weight = "BUY", target_code, target_weight
            sold = pending_sell or held
            reason = f"先卖出 {sold}，再买入第一名" if sold else "下一开盘买入第一名"
        elif target_code:
            action, code, weight, reason = "HOLD", target_code, target_weight, "继续持有当前标的"
        elif held:
            action, code, weight, reason = "SELL", held, 0.0, "信号日无合格标的，下一开盘清仓"
        else:
            action, code, weight, reason = "CASH", None, 0.0, "信号日无合格标的，继续空仓"
    elif pending_sell:
        action, code, weight, reason = "SELL", pending_sell, 0.0, "跌破20日均线，下一开盘卖出"
    elif held:
        action, code, weight, reason = "HOLD", held, target_weight, "继续持有，跌破20日线或浮盈回吐才卖"
    else:
        action, code, weight, reason = "CASH", None, 0.0, "空仓等待新的8%回踩信号"

    schedule = [str(date) for date in (signal.attrs.get("rebalance_dates") or [])]
    upcoming = next((date for date in schedule if date > asof_key), None)
    # 信号日期只覆盖已有行情。表已用尽时，按同一交易日间隔从最后一次往后推。
    if upcoming is None and schedule and not next_signal_ready:
        step = 1
        cursor = pd.Timestamp(schedule[-1])
        while str(cursor.date()) <= asof_key:
            later = close_eval.index[close_eval.index > cursor]
            cursor = pd.Timestamp(later[step - 1]) if len(later) >= step else cursor + pd.offsets.BDay(step)
        upcoming = str(cursor.date())
    next_rebalance = next_key if next_signal_ready else upcoming

    if decision is not None:
        banned = [code for code in str(decision.get("banned") or "").split(",") if code]
        unconstrained = decision.get("unconstrained")
        stretch_ok_first = decision.get("stretch_ok_first")
        cash_skip = bool(decision.get("cash_skip"))
    else:
        banned = list(snap["banned"])
        eligible_now = inputs["eligible"].loc[asof]
        ranked_now = inputs["score"].loc[asof].where(eligible_now).dropna().sort_values(ascending=False)
        unconstrained = str(ranked_now.index[0]) if not ranked_now.empty else None
        stretch_ok_first = unconstrained
        cash_skip = False

    ranked = []
    eligible = inputs["eligible"].loc[asof]
    primary_entry = inputs["primary_entry"].loc[asof]
    secondary_entry = inputs["secondary_entry"].loc[asof]
    score = inputs["score"].loc[asof]
    size = inputs["size"].loc[asof]
    stretch = inputs["stretch"].loc[asof]
    pool = inputs["pool"].loc[asof]
    ma60_up = inputs["ma60_up"].loc[asof]
    ret60 = inputs["ret60"].loc[asof]
    vol60 = inputs["vol60"].loc[asof]
    median_vol = pd.Series(
        inputs["median_vol"].loc[asof],
        index=score.index,
        dtype=float,
    ) if not isinstance(inputs["median_vol"].loc[asof], pd.Series) else inputs["median_vol"].loc[asof]
    vol_below_median = inputs["vol_below_median"].loc[asof]
    score_ready = inputs["score_ready"].loc[asof]
    rank = inputs["rank"].loc[asof]
    pullback = inputs["pullback"].loc[asof]
    turn_up = inputs["turn_up"].loc[asof]
    above_exit = close.loc[asof].ge(inputs["ma20"].loc[asof])
    # 旧调用只传买卖所需字段时，这些展示列留空，不补造数字。
    change_20 = inputs["change_20"].loc[asof] if "change_20" in inputs else pd.Series(np.nan, index=score.index)
    trend_streak = inputs["trend_streak"].loc[asof] if "trend_streak" in inputs else pd.Series(np.nan, index=score.index)
    entry_vol = inputs["entry_vol"].loc[asof] if "entry_vol" in inputs else pd.Series(np.nan, index=score.index)
    secondary_wash = inputs["secondary_wash"].loc[asof] if "secondary_wash" in inputs else pd.Series(False, index=score.index)
    secondary_confirm = inputs["secondary_confirm"].loc[asof] if "secondary_confirm" in inputs else pd.Series(False, index=score.index)
    secondary_gap = inputs["secondary_gap"].loc[asof] if "secondary_gap" in inputs else pd.Series(np.nan, index=score.index)
    secondary_gap_ok = inputs["secondary_gap_ok"].loc[asof] if "secondary_gap_ok" in inputs else pd.Series(False, index=score.index)
    secondary_fast_above = inputs["secondary_fast_above"].loc[asof] if "secondary_fast_above" in inputs else pd.Series(False, index=score.index)
    secondary_above_trend = inputs["secondary_above_trend"].loc[asof] if "secondary_above_trend" in inputs else pd.Series(False, index=score.index)
    buy_entry = primary_entry | secondary_entry
    eligible_score = score.where(eligible)
    first_score = eligible_score.max(skipna=True)
    second_score = eligible_score.mask(eligible_score.eq(first_score)).max(skipna=True)
    lead = np.inf if not np.isfinite(second_score) else float(first_score - second_score)
    names = display_names(config)
    for name in score.sort_values(ascending=False).index:
        code_key = str(name)
        change_value = change_20.get(name, np.nan)
        streak_value = trend_streak.get(name, np.nan)
        ranked.append(
            {
                "code": code_key,
                "name": names.get(code_key, ""),
                "eligible": bool(eligible.get(name, False)),
                "primary_entry": bool(primary_entry.get(name, False)),
                "secondary_entry": bool(secondary_entry.get(name, False)),
                "buy_entry": bool(buy_entry.get(name, False)),
                "score": None if not np.isfinite(score.get(name, np.nan)) else float(score.get(name)),
                "size": None if not np.isfinite(size.get(name, np.nan)) else float(size.get(name)),
                "pool": bool(pool.get(name, False)),
                "ma60_up": bool(ma60_up.get(name, False)),
                "ret60": None if not np.isfinite(ret60.get(name, np.nan)) else float(ret60.get(name)),
                "vol60": None if not np.isfinite(vol60.get(name, np.nan)) else float(vol60.get(name)),
                "median_vol": None if not np.isfinite(median_vol.get(name, np.nan)) else float(median_vol.get(name)),
                "vol_below_median": bool(vol_below_median.get(name, False)),
                "score_ready": bool(score_ready.get(name, False)),
                "rank": None if not np.isfinite(rank.get(name, np.nan)) else int(rank.get(name)),
                "pullback": None if not np.isfinite(pullback.get(name, np.nan)) else float(pullback.get(name)),
                "stretch": None if not np.isfinite(stretch.get(name, np.nan)) else float(stretch.get(name)),
                "turn_up": bool(turn_up.get(name, False)) if pd.notna(turn_up.get(name, np.nan)) else None,
                "above_exit": bool(above_exit.get(name, False)) if pd.notna(above_exit.get(name, np.nan)) else None,
                "change_20": None if not np.isfinite(change_value) else float(change_value),
                "trend_days": None if not np.isfinite(streak_value) else int(streak_value),
                "entry_vol": None if not np.isfinite(entry_vol.get(name, np.nan)) else float(entry_vol.get(name)),
                "secondary_wash": bool(secondary_wash.get(name, False)),
                "secondary_confirm": bool(secondary_confirm.get(name, False)),
                "secondary_gap": None if not np.isfinite(secondary_gap.get(name, np.nan)) else float(secondary_gap.get(name, np.nan)),
                "secondary_gap_ok": bool(secondary_gap_ok.get(name, False)),
                "secondary_fast_above": bool(secondary_fast_above.get(name, False)),
                "secondary_above_trend": bool(secondary_above_trend.get(name, False)),
                "lead": None if not np.isfinite(lead) else float(lead),
                "banned": code_key in banned,
            }
        )
    return {
        "asof": str(asof.date()),
        "action": action,
        "code": code,
        "weight": float(weight),
        "reason": reason,
        "held": held,
        "pending_sell": pending_sell,
        "target_code": target_code,
        "target_weight": target_weight,
        "banned": banned,
        "rebalance_today": False,
        "rebalance_next": False,
        "next_rebalance": next_rebalance,
        "next_session": str(evaluation_end.date()),
        "unconstrained": unconstrained,
        "stretch_ok_first": stretch_ok_first,
        "cash_skip": cash_skip,
        "candidates": ranked,
        "equity_end": None if equity is None or asof not in equity.index else float(equity.at[asof]),
    }
