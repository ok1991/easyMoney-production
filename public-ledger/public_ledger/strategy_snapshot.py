"""Build the daily public snapshot from the Strategy3 execution run.

The execution strategy is replayed from cached market data. The emitted JSON is
a strict allow-list; Strategy3 candidates, reasons, weights and fingerprints
never leave this module.
"""

from __future__ import annotations

import argparse
import json
import sys
from datetime import timedelta
from decimal import Decimal, ROUND_HALF_UP
from pathlib import Path
from typing import Any

from .db import COMMISSION_RATE
from .fifo import FifoPositionLedger
from .launch import (
    INITIAL_CASH,
    LAUNCH_DATE,
    bootstrap_snapshot,
    parse_launch_date,
    validate_forward_only_snapshot,
)
from .ordering import sort_public_fills
from .performance_metrics import summarize_performance
from .position_metrics import (
    position_cost_price,
    position_pnl_amount,
    position_pnl_pct,
)
from .snapshot_store import PUBLIC_ROOT, SNAPSHOT_PATH, read_snapshots
from .snapshot_history import append_snapshot
from .snapshot_validation import validate_snapshot_history
from .reference_plan import build_reference_plan


STRATEGY_ROOT = PUBLIC_ROOT.parent / "Strategy3"
BENCHMARK_PATH = STRATEGY_ROOT / "data" / "510300_daily.parquet"
FORBIDDEN_KEYS = {
    "reason",
    "score",
    "candidate",
    "candidates",
    "backtest",
    "weight",
    "target_weight",
    "config_fingerprint",
    "factor",
    "strategy",
    "source",
}


def _money(value: Any) -> float:
    return float(
        Decimal(str(value)).quantize(Decimal("0.01"), rounding=ROUND_HALF_UP)
    )


def _trade_amounts(row: Any) -> tuple[Decimal, Decimal]:
    """Normalize a Strategy3 trade to the cent-level public fact fields."""
    amount = Decimal(str(row.amount)).quantize(
        Decimal("0.01"), rounding=ROUND_HALF_UP
    )
    commission = (amount * COMMISSION_RATE).quantize(
        Decimal("0.01"), rounding=ROUND_HALF_UP
    )
    return amount, commission


def _open_buy_costs(
    trades: Any, asof: str
) -> dict[str, tuple[int, Decimal]]:
    """Replay public trade facts into remaining FIFO lots by code."""
    if trades.empty:
        return {}

    ledger = FifoPositionLedger()
    invalid_codes: set[str] = set()
    for row in trades.itertuples(index=False):
        if str(row.date)[:10] > asof:
            continue
        code = str(row.code)
        side = str(row.side).lower()
        quantity = int(row.shares)
        amount, commission = _trade_amounts(row)
        if side == "buy":
            ledger.add_buy(code, quantity, amount + commission)
            continue

        if ledger.sell(code, quantity, amount - commission) is None:
            invalid_codes.add(code)

    return {
        code: position
        for code, position in ledger.open_positions().items()
        if code not in invalid_codes
    }


def _position_rows(
    positions_end: dict[str, int],
    close: Any,
    asof: Any,
    names: dict[str, str],
    trades: Any,
) -> list[dict[str, Any]]:
    rows: list[dict[str, Any]] = []
    open_costs = _open_buy_costs(trades, str(asof.date()))
    for code, quantity in positions_end.items():
        quantity = int(quantity)
        if quantity <= 0:
            continue
        price = float(close.at[asof, code])
        market_value = _money(price * quantity)
        open_quantity, open_cost = open_costs.get(code, (0, Decimal("0")))
        cost_price = (
            position_cost_price(open_cost, quantity)
            if open_quantity == quantity
            else None
        )
        rows.append(
            {
                "code": code,
                "name": names.get(code, ""),
                "quantity": quantity,
                "cost_price": cost_price,
                "last_price": round(price, 6),
                "market_value": market_value,
                "pnl_pct": (
                    position_pnl_pct(market_value, open_cost)
                    if open_quantity == quantity
                    else None
                ),
                "pnl_amount": (
                    position_pnl_amount(market_value, open_cost)
                    if open_quantity == quantity
                    else None
                ),
            }
        )
    return sorted(rows, key=lambda row: row["market_value"], reverse=True)


def _visible_fills(trades: Any, names: dict[str, str], cutoff: str) -> list[dict[str, Any]]:
    rows: list[dict[str, Any]] = []
    if trades.empty:
        return rows
    frame = trades.copy()
    frame["date"] = frame["date"].astype(str)
    frame["_source_order"] = range(len(frame))
    frame = frame.sort_values(["date", "_source_order"], kind="stable")
    ledger = FifoPositionLedger()
    for row in frame.itertuples(index=False):
        side = str(row.side).upper()
        quantity = int(row.shares)
        amount, commission = _trade_amounts(row)
        pnl: Decimal | None = None
        if side == "BUY":
            ledger.add_buy(str(row.code), quantity, amount + commission)
        elif side == "SELL":
            realized = ledger.sell(
                str(row.code), quantity, amount - commission
            )
            pnl = realized[0] if realized is not None else None
        if str(row.date) >= cutoff:
            rows.append(
                {
                    "date": str(row.date),
                    "code": str(row.code),
                    "name": names.get(str(row.code), ""),
                    "side": side,
                    "quantity": quantity,
                    "price": round(float(row.price), 6),
                    "amount": float(amount),
                    "commission": float(commission),
                    "pnl": float(pnl) if pnl is not None else None,
                }
            )
    return sort_public_fills(rows)


def _benchmark_equities(series: list[dict[str, Any]], path: Path) -> list[float]:
    """Align 510300 closes to account dates and normalize from the first point."""
    if not series:
        return []

    import pandas as pd

    frame = pd.read_parquet(path, columns=["date", "close"])
    closes = pd.DataFrame(
        {
            "date": pd.to_datetime(frame["date"], errors="coerce"),
            "close": pd.to_numeric(frame["close"], errors="coerce"),
        }
    ).dropna()
    closes = closes[closes["close"] > 0]
    closes = closes.drop_duplicates("date", keep="last").set_index("date")["close"].sort_index()
    dates = pd.to_datetime([point["date"] for point in series], errors="coerce")
    in_range = closes[
        (closes.index >= dates.min()) & (closes.index <= dates.max())
    ]
    if in_range.empty:
        raise RuntimeError("近一年区间内没有 510300 有效收盘价")

    # 先并入基准自身日期，起点落在周末时仍可取最近的历史收盘价；绝不回填未来值。
    benchmark_close = (
        closes.reindex(closes.index.union(dates)).ffill().reindex(dates)
    )
    if benchmark_close.empty or pd.isna(benchmark_close.iloc[0]):
        raise RuntimeError("账户区间起点没有可用的 510300 历史收盘价")
    if benchmark_close.isna().any():
        raise RuntimeError("510300 收盘价无法覆盖账户区间")

    base_close = float(benchmark_close.iloc[0])
    base_equity = float(series[0]["total_equity"])
    return [
        _money(base_equity * float(close) / base_close)
        for close in benchmark_close
    ]


def _assert_public_payload(value: Any) -> None:
    if isinstance(value, dict):
        overlap = set(value) & FORBIDDEN_KEYS
        if overlap:
            raise RuntimeError(f"公开快照包含内部字段: {sorted(overlap)}")
        for item in value.values():
            _assert_public_payload(item)
    elif isinstance(value, list):
        for item in value:
            _assert_public_payload(item)


def _run_forward_only(
    ohlc: dict[str, Any],
    config: dict[str, Any],
    *,
    start: str,
    end: str,
    execution_ohlc: dict[str, Any] | None = None,
    corporate_actions: tuple[Any, ...] = (),
) -> tuple[Any, Any, Any]:
    """Replay Strategy3 from an empty account at the public launch boundary."""
    import pandas as pd

    from strategy import (
        reference_target,
        _rolling_mean,
        ma20_exit,
        run_backtest,
        universe_codes,
    )

    close = ohlc["close"]
    signal = reference_target(
        close,
        ohlc["amount"],
        start,
        end,
        config,
    ).loc[:end]
    costs = config["costs"]
    core_close = close.loc[:, universe_codes(config)]
    primary_exit = ma20_exit(
        core_close,
        _rolling_mean(core_close, int(config["locked_daily"]["ma_exit"])),
        exit_buffer=float(config["locked_daily"]["ma_exit_buffer"]),
    )
    mode_by_date = signal.attrs["mode_by_date"]

    def close_exit_for_priority(
        position: int,
        quantity: Any,
        entry: Any,
    ) -> dict[int, str]:
        day = close.index[position]
        key = str(day.date())
        mode = mode_by_date.get(key)
        if mode == "primary":
            return primary_exit(position, quantity, entry)
        if mode != "third":
            return {}
        snapshot = next(
            row for row in signal.attrs["snapshots"] if row["date"] == key
        )
        if not snapshot.get("third_exit"):
            return {}
        code = str(config["third_choice"]["code"])
        column = int(close.columns.get_loc(code))
        return (
            {column: str(snapshot.get("third_exit_reason") or "third_exit")}
            if quantity[column] > 0
            else {}
        )

    equity, trades = run_backtest(
        execution_ohlc or ohlc,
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
        close_exit_rule=close_exit_for_priority,
        corporate_actions=corporate_actions,
        price_basis="raw" if (execution_ohlc is not None or corporate_actions) else "unspecified",
    )
    return equity, trades, signal


def build_snapshot(*, launch_date: str = LAUNCH_DATE) -> dict[str, Any]:
    launch_day = parse_launch_date(launch_date)
    if str(STRATEGY_ROOT) not in sys.path:
        sys.path.insert(0, str(STRATEGY_ROOT))

    import pandas as pd

    from config import display_names, load_config, validate_locked20_fallback_binding
    from core.corporate_actions import load_corporate_actions
    from core.rules import next_scheduled_review_date
    from core.trading_calendar import log_provisional_calendar
    from strategy import (
        REFERENCE_SIGNAL_CUTOVER,
        load_ohlc,
        make_locked20_fallback_instruction,
    )

    config = load_config()
    validate_locked20_fallback_binding(config)
    names = display_names(config)
    ohlc = load_ohlc(config, end=None)
    raw_ohlc = load_ohlc(config, end=None, adjustment="none")
    action_path = STRATEGY_ROOT / "corporate_actions.json"
    codes = [*config["universe"]["codes"], str(config["third_choice"]["code"])]
    corporate_actions = load_corporate_actions(action_path, codes)
    close = ohlc["close"]
    if not close.index.equals(raw_ohlc["close"].index) or not close.columns.equals(raw_ohlc["close"].columns):
        raise RuntimeError("raw/qfq 日期或代码不一致，停止发布")
    asof = close.index.max()
    asof_day = str(asof.date())
    if asof_day < launch_day:
        raise RuntimeError(
            f"Strategy3 行情日期 {asof_day} 早于公开上线日期 {launch_day}"
        )
    configured_cash = Decimal(str(config["costs"]["initial_capital"])).quantize(
        Decimal("0.01"), rounding=ROUND_HALF_UP
    )
    if configured_cash != INITIAL_CASH:
        raise RuntimeError("Strategy3 初始资金与公开上线资金不一致")

    post_launch = close.index[close.index > pd.Timestamp(launch_day)]
    if post_launch.empty:
        if asof_day == launch_day:
            return bootstrap_snapshot(launch_day, INITIAL_CASH)
        raise RuntimeError("公开上线后没有可回放的 Strategy3 行情")
    forward_start = str(post_launch[0].date())
    equity, trades, signal = _run_forward_only(
        ohlc,
        config,
        start=forward_start,
        end=asof_day,
        execution_ohlc=raw_ohlc,
        corporate_actions=corporate_actions,
    )
    instruction = make_locked20_fallback_instruction(
        close, ohlc["amount"], asof, config, signal=signal, equity=equity, account_start=forward_start
    )

    cutoff = (asof - timedelta(days=365)).isoformat()[:10]
    cutoff = max(cutoff, launch_day)
    full_equity = [
        (str(day.date()), float(value)) for day, value in equity.items()
        if str(day.date()) > launch_day
    ]
    # 基准始终锚定上线日，再裁剪展示窗口；否则满一年后每天重置基准会触发历史冲突。
    series: list[dict[str, Any]] = [
        {"date": launch_day, "total_equity": float(INITIAL_CASH), "drawdown": 0.0}
    ]
    peak = float(INITIAL_CASH)
    for day, value in full_equity:
        peak = max(peak, value)
        series.append(
            {
                "date": day,
                "total_equity": _money(value),
                "drawdown": round(value / peak - 1.0, 6) if peak else 0.0,
            }
        )
    benchmark_equities = _benchmark_equities(series, BENCHMARK_PATH)
    for point, benchmark_equity in zip(series, benchmark_equities):
        point["benchmark_equity"] = benchmark_equity
    series = [point for point in series if point["date"] >= cutoff]
    peak = 0.0
    for point in series:
        peak = max(peak, point["total_equity"])
        point["drawdown"] = round(point["total_equity"] / peak - 1.0, 6)
    # 公开持仓和市值必须使用与成交回放相同的 raw 收盘价；qfq 仅用于信号计算。
    positions = _position_rows(
        equity.attrs["positions_end"], raw_ohlc["close"], asof, names, trades
    )
    market_value = sum(row["market_value"] for row in positions)
    cash = float(equity.attrs["cash_end"]) + float(equity.attrs.get("receivables_end", 0.0))
    total_equity = float(equity.iloc[-1])
    if abs(cash + market_value - total_equity) > 0.01:
        raise RuntimeError("Strategy3现金、持仓市值和总资产不一致")

    code = instruction.get("code")
    visible_fills = _visible_fills(trades, names, cutoff)
    plan = build_reference_plan(
        {"signal_date": instruction["asof"], "execute_date": instruction["next_session"],
         "action": instruction["action"], "code": code, "name": names.get(code, "") if code else None},
        positions, float(equity.attrs["cash_end"]), raw_ohlc["close"].loc[asof], names, config["costs"],
    )
    if asof_day >= REFERENCE_SIGNAL_CUTOVER:
        review_date = next_scheduled_review_date(
            close.loc[config["window"]["start"]:asof].index,
            int(config["locked_daily"]["rebalance_days"]),
        )
        if review_date:
            log_provisional_calendar([int(review_date[:4])], context=f"预计复核日 {review_date}")
        plan["next_primary_review_date"] = review_date
    snapshot = {
        "account": {
            "name": "Public Ledger",
            "as_of": asof_day,
            "launch_date": launch_day,
            "model": "STANDARD_10000", "signal_cutover": REFERENCE_SIGNAL_CUTOVER,
        },
        "valuation": {
            "date": asof_day,
            "cash": _money(cash),
            "market_value": _money(market_value),
            "total_equity": _money(total_equity),
        },
        "positions": positions,
        "next_instruction": plan,
        "assumptions": {"initial_cash": float(INITIAL_CASH), **{
            key: config["costs"][key] for key in ("lot_size", "commission_pct", "min_commission", "slippage_pct")
        }, "execution": "NEXT_RAW_OPEN", "valuation": "RAW_CLOSE"},
        "fills": visible_fills,
        "performance": {
            "period_start": series[0]["date"] if series else None,
            "period_end": series[-1]["date"] if series else None,
            **{
                **summarize_performance(series, len(visible_fills)),
                "trading_days": sum(point["date"] > launch_day for point in series),
            },
            "series": series,
        },
    }
    _assert_public_payload(snapshot)
    validate_forward_only_snapshot(snapshot, launch_day)
    return snapshot


def write_snapshot(
    path: Path | None = None,
    *,
    launch_date: str = LAUNCH_DATE,
    history_path: Path | None = None,
) -> Path:
    launch_day = parse_launch_date(launch_date)
    target = path or SNAPSHOT_PATH
    if history_path is not None and not history_path.is_file():
        raise FileNotFoundError("已发布历史快照不存在，拒绝退回启动快照")
    # CI 工作区每天重建，必须先读取展示仓库的历史，而不是生产仓库的启动副本。
    existing = read_snapshots(history_path if history_path is not None else target)
    if history_path is not None or existing:
        validate_snapshot_history(existing, launch_date=launch_day)
    snapshot = build_snapshot(launch_date=launch_day)
    if existing and snapshot["account"]["as_of"] == existing[-1]["account"]["as_of"]:
        plan = snapshot.get("next_instruction")
        published_plan = existing[-1].get("next_instruction")
        if isinstance(plan, dict) and isinstance(published_plan, dict) and "next_primary_review_date" not in published_plan:
            plan.pop("next_primary_review_date", None)
    rows = append_snapshot(existing, snapshot, launch_date=launch_day)
    if rows == existing and (history_path is None or history_path.resolve() == target.resolve()):
        return target
    target.parent.mkdir(parents=True, exist_ok=True)
    temporary = target.with_suffix(".tmp")
    try:
        with temporary.open("w", encoding="utf-8", newline="\n") as handle:
            for row in rows:
                handle.write(json.dumps(row, ensure_ascii=False, separators=(",", ":"), allow_nan=False) + "\n")
        temporary.replace(target)
    finally:
        temporary.unlink(missing_ok=True)
    return target


def main(argv: list[str] | None = None) -> None:
    parser = argparse.ArgumentParser(description="追加公开快照并保护已发布历史")
    parser.add_argument("--history", type=Path, help="展示仓库的已发布 JSONL，缺失即停止")
    args = parser.parse_args(argv)
    if str(STRATEGY_ROOT) not in sys.path:
        sys.path.insert(0, str(STRATEGY_ROOT))
    from config import load_config
    from core.quote_coverage import require_quote_coverage
    from core.trading_calendar import require_calendar_coverage

    expected_close = require_calendar_coverage()
    require_quote_coverage(load_config(), expected_close, benchmark_path=BENCHMARK_PATH)
    print(write_snapshot(history_path=args.history))


if __name__ == "__main__":
    main()
