"""Build the daily public snapshot from the Strategy4 execution run.

The execution strategy is replayed from cached market data. The emitted JSON is
a strict allow-list; Strategy4 candidates, reasons, weights and fingerprints
never leave this module.
"""

from __future__ import annotations

import argparse
import json
import math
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
from .snapshot_validation import validate_holding_bars, validate_snapshot_history
from .reference_plan import build_reference_plan
from .public_contract import assert_public_contract


STRATEGY_ROOT = PUBLIC_ROOT.parent / "Strategy4"
BENCHMARK_PATH = STRATEGY_ROOT / "data" / "510300_daily.parquet"
HOLDING_BARS_PATH = PUBLIC_ROOT / "state" / "holding-bars.json"
HOLDING_WINDOW_DAYS = 60
MA_WINDOW_DAYS = 20


def _money(value: Any) -> float:
    return float(
        Decimal(str(value)).quantize(Decimal("0.01"), rounding=ROUND_HALF_UP)
    )


def _trade_amounts(row: Any) -> tuple[Decimal, Decimal]:
    """Normalize a Strategy4 trade to the cent-level public fact fields."""
    amount = Decimal(str(row.amount)).quantize(
        Decimal("0.01"), rounding=ROUND_HALF_UP
    )
    commission = (amount * COMMISSION_RATE).quantize(
        Decimal("0.01"), rounding=ROUND_HALF_UP
    )
    return amount, commission


def _public_price(value: Any) -> float | None:
    """Keep the guard's original precision; rounding belongs to page display."""
    try:
        number = float(value)
    except (TypeError, ValueError):
        return None
    if not math.isfinite(number) or number <= 0:
        return None
    return number


def _optional_round(value: Any, digits: int) -> float | None:
    try:
        number = float(value)
    except (TypeError, ValueError):
        return None
    if not math.isfinite(number):
        return None
    return round(number, digits)


def _empty_holding_bars(as_of: str) -> dict[str, Any]:
    return {
        "as_of": as_of,
        "code": None,
        "name": None,
        "price_basis": "qfq",
        "window_days": HOLDING_WINDOW_DAYS,
        "bars": [],
    }


def _holding_bars_payload(
    snapshot: dict[str, Any], ohlc: dict[str, Any]
) -> dict[str, Any]:
    """Build the last 60 qfq bars for the largest public position."""
    import pandas as pd

    as_of = str(snapshot["account"]["as_of"])
    positions = snapshot.get("positions") or []
    if not positions:
        payload = _empty_holding_bars(as_of)
        validate_holding_bars(payload, snapshot)
        return payload

    position = positions[0]
    code = str(position.get("code") or "")
    if not code:
        raise RuntimeError("持仓标的缺少公开代码，无法生成 K 线")
    panels: dict[str, Any] = {}
    for field in ("open", "high", "low", "close", "volume"):
        panel = ohlc.get(field)
        if panel is None or code not in panel.columns:
            raise RuntimeError(f"持仓标的 {code} 缺少前复权{field}行情")
        series = pd.to_numeric(panel[code], errors="coerce")
        series.index = pd.to_datetime(series.index, errors="raise")
        panels[field] = series

    # 先在完整 qfq 历史（截断至账户日）上滚动，再截取展示窗口。
    frame = pd.DataFrame(panels).sort_index().loc[:as_of]
    frame = frame.dropna(subset=["open", "high", "low", "close", "volume"])
    if frame.empty or str(frame.index[-1].date()) != as_of:
        raise RuntimeError(f"持仓标的 {code} 前复权行情未覆盖账户日期 {as_of}")
    frame["ma20"] = frame["close"].rolling(
        MA_WINDOW_DAYS, min_periods=MA_WINDOW_DAYS
    ).mean()
    frame["vol_ma20"] = frame["volume"].rolling(
        MA_WINDOW_DAYS, min_periods=MA_WINDOW_DAYS
    ).mean()

    bars: list[dict[str, Any]] = []
    for day, row in frame.tail(HOLDING_WINDOW_DAYS).iterrows():
        bars.append(
            {
                "date": str(pd.Timestamp(day).date()),
                "open": round(float(row["open"]), 6),
                "high": round(float(row["high"]), 6),
                "low": round(float(row["low"]), 6),
                "close": round(float(row["close"]), 6),
                "volume": round(float(row["volume"]), 2),
                "ma20": _optional_round(row["ma20"], 6),
                "vol_ma20": _optional_round(row["vol_ma20"], 2),
            }
        )
    payload = {
        "as_of": as_of,
        "code": code,
        "name": position.get("name") or None,
        "price_basis": "qfq",
        "window_days": HOLDING_WINDOW_DAYS,
        "bars": bars,
    }
    validate_holding_bars(payload, snapshot)
    return payload


def _holding_reference(
    instruction: dict[str, Any], config: dict[str, Any]
) -> dict[str, Any]:
    """Expose the same qfq close and strict stretch boundary used by the guard."""
    guard = instruction.get("guard")
    held = instruction.get("held")
    if not held or not isinstance(guard, dict):
        return {}
    action = str(instruction.get("action") or "").upper()
    code = str(instruction.get("code") or "")
    reason = str(guard.get("reason") or "")
    # 保护只监控实际持有的同一标的；换仓、原退出和优先退出不展示无关边界。
    if (
        code != held
        or action not in {"HOLD", "REDUCE", "RESTORE"}
        or reason in {"priority_exit", "exit", "switch", "layer_not_protected"}
    ):
        return {}
    layers = tuple(str(item) for item in config["held_stretch_guard"]["layers"])
    if str(guard.get("layer") or "") not in layers:
        # 2号补位层不适用持有期保护，页面也不展示不相关的边界。
        return {}
    comparison = str(guard.get("comparison") or "strict_greater_than")
    if comparison != "strict_greater_than":
        raise RuntimeError("持有期保护比较口径不一致")
    close = _public_price(guard.get("close"))
    limit = _public_price(guard.get("threshold"))
    if not bool(guard.get("valid")) or close is None or limit is None:
        return {
            "holding_close": None,
            "holding_limit": None,
            "holding_status": "missing",
            "holding_comparison": comparison,
        }
    if bool(guard.get("active")):
        status = "above"
    elif bool(guard.get("equal_boundary")):
        status = "equal"
    else:
        status = "below"
    # 归一化浮点噪声到 12 位；若舍入抹掉严格大小关系，则退回策略原值。
    rounded_close = round(close, 12)
    rounded_limit = round(limit, 12)
    if (
        status == "above" and rounded_close <= rounded_limit
    ) or (
        status == "below" and rounded_close >= rounded_limit
    ):
        rounded_close, rounded_limit = close, limit
    return {
        "holding_close": rounded_close,
        "holding_limit": rounded_limit,
        "holding_status": status,
        "holding_comparison": comparison,
    }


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
        cost_matches = open_quantity == quantity and open_cost > 0
        # 财务口径从未舍入的 FIFO 成本计算；总额只按分展示，不能反过来改变单价与盈亏。
        cost_amount = _money(open_cost) if cost_matches else None
        cost_price = (
            position_cost_price(open_cost, quantity)
            if cost_matches
            else None
        )
        rows.append(
            {
                "code": code,
                "name": names.get(code, ""),
                "quantity": quantity,
                "cost_amount": cost_amount,
                "cost_price": cost_price,
                "last_price": round(price, 6),
                "market_value": market_value,
                "pnl_pct": (
                    position_pnl_pct(market_value, open_cost)
                    if cost_matches
                    else None
                ),
                "pnl_amount": (
                    position_pnl_amount(market_value, open_cost)
                    if cost_matches
                    else None
                ),
            }
        )
    return sorted(rows, key=lambda row: row["market_value"], reverse=True)


def _fill_intent(
    evaluation: dict[str, Any] | None, code: str, side: str
) -> str | None:
    if not evaluation:
        return None
    action = str(evaluation.get("action") or "").upper()
    held = str(evaluation.get("held") or "")
    if action == "REDUCE" and side == "SELL" and code == held:
        return "REDUCE"
    if action == "RESTORE" and side == "BUY" and code == held:
        return "RESTORE"
    return None


def _visible_fills(
    trades: Any,
    names: dict[str, str],
    cutoff: str,
    evaluations: list[dict[str, Any]] | None = None,
) -> list[dict[str, Any]]:
    rows: list[dict[str, Any]] = []
    if trades.empty:
        return rows
    evaluations_by_date = {
        str(row.get("date")): row for row in (evaluations or [])
    }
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
            item = {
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
            intent = _fill_intent(
                evaluations_by_date.get(str(row.date)), str(row.code), side
            )
            if intent is not None:
                item["intent"] = intent
            rows.append(item)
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


def _run_forward_only(
    ohlc: dict[str, Any],
    config: dict[str, Any],
    *,
    start: str,
    end: str,
    execution_ohlc: dict[str, Any] | None = None,
    corporate_actions: tuple[Any, ...] = (),
) -> tuple[Any, dict[str, Any]]:
    """Replay Strategy4 from an empty account at the public launch boundary."""
    from guard import STRATEGY4_CUTOVER, make_guard_instruction, run_held_guard
    from strategy import reference_target

    def target_fn(close: Any, amount: Any, _account_start: str, target_end: str, cfg: dict[str, Any]) -> Any:
        # 公开账户锚点固定为上线后首个交易日，不随每日回放窗口漂移。
        return reference_target(close, amount, start, target_end, cfg)

    guard_run = run_held_guard(
        ohlc,
        config,
        end=end,
        execution_ohlc=execution_ohlc,
        corporate_actions=corporate_actions,
        start_date=start,
        guard_start=STRATEGY4_CUTOVER,
        base_target_fn=target_fn,
    )
    execution = execution_ohlc or ohlc
    instruction = make_guard_instruction(
        ohlc,
        config,
        guard_run,
        asof=end,
        base_target_fn=target_fn,
        account_start=start,
        execution_close=execution["close"],
    )
    return guard_run, instruction


def build_snapshot(
    *,
    launch_date: str = LAUNCH_DATE,
    _holding_bars_out: dict[str, Any] | None = None,
) -> dict[str, Any]:
    launch_day = parse_launch_date(launch_date)
    if str(STRATEGY_ROOT) not in sys.path:
        sys.path.insert(0, str(STRATEGY_ROOT))

    import pandas as pd

    from config import (
        display_names,
        load_config,
        validate_held_guard_binding,
        validate_locked20_fallback_binding,
    )
    from core.corporate_actions import load_corporate_actions
    from core.rules import next_scheduled_review_date
    from core.trading_calendar import log_provisional_calendar
    from strategy import (
        REFERENCE_SIGNAL_CUTOVER,
        load_ohlc,
    )

    config = load_config()
    validate_locked20_fallback_binding(config)
    validate_held_guard_binding(config)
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
            f"Strategy4 行情日期 {asof_day} 早于公开上线日期 {launch_day}"
        )
    configured_cash = Decimal(str(config["costs"]["initial_capital"])).quantize(
        Decimal("0.01"), rounding=ROUND_HALF_UP
    )
    if configured_cash != INITIAL_CASH:
        raise RuntimeError("Strategy4 初始资金与公开上线资金不一致")

    post_launch = close.index[close.index > pd.Timestamp(launch_day)]
    if post_launch.empty:
        if asof_day == launch_day:
            snapshot = bootstrap_snapshot(launch_day, INITIAL_CASH)
            if _holding_bars_out is not None:
                _holding_bars_out.update(_empty_holding_bars(asof_day))
            return snapshot
        raise RuntimeError("公开上线后没有可回放的 Strategy4 行情")
    forward_start = str(post_launch[0].date())
    guard_run, instruction = _run_forward_only(
        ohlc,
        config,
        start=forward_start,
        end=asof_day,
        execution_ohlc=raw_ohlc,
        corporate_actions=corporate_actions,
    )
    equity = guard_run.candidate_equity
    trades = guard_run.candidate_trades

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
        raise RuntimeError("Strategy4现金、持仓市值和总资产不一致")

    code = instruction.get("code")
    visible_fills = _visible_fills(
        trades, names, cutoff, getattr(guard_run, "evaluations", None)
    )
    plan = build_reference_plan(
        {"signal_date": instruction["asof"], "execute_date": instruction["next_session"],
         "action": instruction["action"], "code": code, "name": names.get(code, "") if code else None},
        positions, float(equity.attrs["cash_end"]), raw_ohlc["close"].loc[asof], names, config["costs"],
        target_weight=float(instruction["target_weight"]),
        receivables=float(equity.attrs.get("receivables_end", 0.0)),
    )
    plan.update(_holding_reference(instruction, config))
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
    assert_public_contract(snapshot, context="公开快照")
    validate_forward_only_snapshot(snapshot, launch_day)
    if _holding_bars_out is not None:
        _holding_bars_out.update(_holding_bars_payload(snapshot, ohlc))
    return snapshot


def _write_holding_bars(path: Path, payload: dict[str, Any]) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    temporary = path.with_suffix(".tmp")
    try:
        with temporary.open("w", encoding="utf-8", newline="\n") as handle:
            json.dump(
                payload,
                handle,
                ensure_ascii=False,
                separators=(",", ":"),
                allow_nan=False,
            )
            handle.write("\n")
        temporary.replace(path)
    finally:
        temporary.unlink(missing_ok=True)


def write_snapshot(
    path: Path | None = None,
    *,
    launch_date: str = LAUNCH_DATE,
    history_path: Path | None = None,
    holding_bars_path: Path | None = None,
) -> Path:
    launch_day = parse_launch_date(launch_date)
    target = path or SNAPSHOT_PATH
    holding_target = holding_bars_path or (
        HOLDING_BARS_PATH if path is None else target.parent / "holding-bars.json"
    )
    if history_path is not None and not history_path.is_file():
        raise FileNotFoundError("已发布历史快照不存在，拒绝退回启动快照")
    # CI 工作区每天重建，必须先读取展示仓库的历史，而不是生产仓库的启动副本。
    existing = read_snapshots(history_path if history_path is not None else target)
    if history_path is not None or existing:
        validate_snapshot_history(existing, launch_date=launch_day)
    holding_bars: dict[str, Any] = {}
    snapshot = build_snapshot(
        launch_date=launch_day, _holding_bars_out=holding_bars
    )
    if existing and snapshot["account"]["as_of"] == existing[-1]["account"]["as_of"]:
        plan = snapshot.get("next_instruction")
        published_plan = existing[-1].get("next_instruction")
        if isinstance(plan, dict) and isinstance(published_plan, dict) and "next_primary_review_date" not in published_plan:
            plan.pop("next_primary_review_date", None)
    rows = append_snapshot(existing, snapshot, launch_date=launch_day)
    _write_holding_bars(holding_target, holding_bars)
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
