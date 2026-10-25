"""日频指标：252 日年化，Sharpe 使用日超额收益算术均值。"""

from __future__ import annotations

import numpy as np
import pandas as pd

TRADING_DAYS = 252


def _initial_value(equity: pd.Series, initial_capital: float | None) -> float | None:
    if initial_capital is not None:
        if not np.isfinite(initial_capital) or initial_capital <= 0:
            raise ValueError("initial_capital 必须为正有限数")
        return float(initial_capital)
    if equity.attrs.get("valuation_start") == equity.index[0]:
        return equity.attrs.get("initial_capital")
    return None


def equity_returns(equity: pd.Series, *, initial_capital: float | None = None) -> pd.Series:
    """完整引擎曲线计入首日收益/费用；切片曲线须显式给出起始资金才补首日。"""
    if equity.empty or not np.isfinite(equity.to_numpy(dtype=float)).all() or (equity <= 0).any():
        raise ValueError("权益序列必须非空且为正有限数")
    if equity.index.has_duplicates or not equity.index.is_monotonic_increasing:
        raise ValueError("权益日期必须唯一且递增")
    returns = equity.pct_change(fill_method=None)
    initial = _initial_value(equity, initial_capital)
    if initial is not None:
        returns.iloc[0] = equity.iloc[0] / initial - 1
    returns.attrs = {}
    return returns.dropna()


def equity_from_returns(returns: pd.Series, *, initial_capital: float = 1.0) -> pd.Series:
    if returns.empty or not np.isfinite(returns.to_numpy(dtype=float)).all() or (returns <= -1).any():
        raise ValueError("收益序列必须非空、有限且大于 -100%")
    if not np.isfinite(initial_capital) or initial_capital <= 0:
        raise ValueError("initial_capital 必须为正有限数")
    equity = (1 + returns).cumprod() * initial_capital
    equity.attrs.update(initial_capital=float(initial_capital), valuation_start=equity.index[0])
    return equity


def max_drawdown(equity: pd.Series, *, initial_capital: float | None = None) -> float:
    equity_returns(equity, initial_capital=initial_capital)
    peak = equity.cummax()
    initial = _initial_value(equity, initial_capital)
    if initial is not None:
        peak = peak.clip(lower=initial)
    return float((equity / peak - 1).min())


def compute_metrics(
    equity: pd.Series,
    benchmark: pd.Series | None = None,
    *,
    initial_capital: float | None = None,
    risk_free_rate: float = 0.0,
) -> dict[str, float]:
    if not np.isfinite(risk_free_rate) or risk_free_rate <= -1:
        raise ValueError("risk_free_rate 必须为有限数且大于 -1")
    returns = equity_returns(equity, initial_capital=initial_capital)
    days = len(returns)
    initial = _initial_value(equity, initial_capital)
    total_return = float(equity.iloc[-1] / (initial if initial is not None else equity.iloc[0]) - 1)
    annual_return = float((1 + total_return) ** (TRADING_DAYS / days) - 1) if days else 0.0
    daily_std = float(returns.std(ddof=1)) if days > 1 else 0.0
    annual_vol = daily_std * np.sqrt(TRADING_DAYS)
    daily_excess = returns - ((1 + risk_free_rate) ** (1 / TRADING_DAYS) - 1)
    sharpe = float(daily_excess.mean() / daily_std * np.sqrt(TRADING_DAYS)) if daily_std > 0 else np.nan
    if not days or (returns == 0).all():
        sharpe = 0.0 if risk_free_rate == 0 else np.nan
    drawdown = max_drawdown(equity, initial_capital=initial_capital)
    metrics = {
        "total_return": total_return,
        "annual_return": annual_return,
        "annual_vol": float(annual_vol),
        "sharpe": sharpe,
        "max_drawdown": drawdown,
        "calmar": annual_return / abs(drawdown) if drawdown < 0 else np.nan,
        "win_rate": float((returns > 0).mean()) if days else 0.0,
        "trading_days": float(days),
    }
    if benchmark is not None:
        benchmark = benchmark.reindex(equity.index)
        if benchmark.isna().any():
            raise ValueError("基准必须覆盖所有权益日期，不能静默丢弃缺失样本")
        benchmark_metrics = compute_metrics(benchmark, risk_free_rate=risk_free_rate)
        benchmark_annual = benchmark_metrics["annual_return"]
        metrics["bench_annual_return"] = benchmark_annual
        metrics["excess_annual_return"] = annual_return - benchmark_annual
        aligned = pd.concat([returns, equity_returns(benchmark)], axis=1).dropna()
        if len(aligned) > 2 and aligned.iloc[:, 1].var() > 0:
            metrics["beta"] = float(aligned.cov().iloc[0, 1] / aligned.iloc[:, 1].var())
    return metrics
