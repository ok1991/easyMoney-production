"""Strategy3 收盘后每日执行端:复算两个子策略并生成组合指令和 index.html。

只依赖本目录配置,不读取 300ETF 或 easyMoney。
"""

from __future__ import annotations

import json
import sys
from datetime import datetime
from pathlib import Path
from zoneinfo import ZoneInfo

import pandas as pd

from config import locked20_fallback_fingerprint, load_config, universe_codes, validate_locked20_fallback_binding
from core.fetch import update_history
from core.corporate_actions import load_corporate_actions
from core.trading_calendar import require_calendar_coverage
from db import connect, load_latest, save_run
from report import write_index
from strategy import (
    build_inputs,
    load_ohlc,
    make_locked20_fallback_instruction,
    make_locked_instruction,
    make_signal,
    next_open_instruction,
    run_locked20_fallback,
)


ROOT = Path(__file__).resolve().parent
SHANGHAI = ZoneInfo("Asia/Shanghai")
CLOSE_HOUR = 15


def _today() -> datetime:
    return datetime.now(SHANGHAI)


BENCHMARK_CODE = "510300"


def refresh_history(config: dict) -> None:
    cache_dir = ROOT / config["data"]["cache_dir"]
    failed = []
    for code in _refresh_codes(config):
        try:
            update_history(
                str(code),
                source=config["data"]["history_source"],
                cache_dir=cache_dir,
                start_date=config["data"]["start_date"],
                adjustment="qfq",
            )
            update_history(
                str(code),
                source=config["data"]["history_source"],
                cache_dir=cache_dir,
                start_date=config["data"]["start_date"],
                adjustment="none",
            )
        except Exception as exc:
            failed.append((code, repr(exc)))
    if failed:
        raise RuntimeError(f"拉行情失败: {failed}")


def _refresh_codes(config: dict) -> list[str]:
    """主池、对照和兜底策略都要刷新，不能让601988用旧缓存参与决策。"""
    codes = [*universe_codes(config), BENCHMARK_CODE]
    third = str(config.get("third_choice", {}).get("code", ""))
    if third and third not in codes:
        codes.append(third)
    return codes


def official_close(asof: pd.Timestamp, now: datetime | None = None) -> tuple[bool, str]:
    now = now or _today()
    asof_date = asof.date()
    today = now.date()
    if asof_date < today:
        return True, "completed_close"
    if asof_date > today:
        return False, "行情日期晚于今天"
    if now.hour > CLOSE_HOUR or (now.hour == CLOSE_HOUR and now.minute >= 5):
        return True, "当天已过收盘"
    return False, "当天尚未收盘,不能出正式指令"


def closed_trades(trades: pd.DataFrame, child: str, *, commission_pct: float) -> list[dict]:
    """把回测买卖配成已完成交易，计算涨跌和盈亏。未卖出的持仓不进这张表。"""
    if trades is None or trades.empty:
        return []
    frame = trades.copy()
    frame["date"] = pd.to_datetime(frame["date"])
    open_lots: dict[str, list[dict]] = {}
    closed: list[dict] = []
    for row in frame.itertuples(index=False):
        code = str(row.code)
        shares = int(row.shares)
        price = float(row.price)
        amount = float(row.amount)
        date = str(pd.Timestamp(row.date).date())
        if row.side == "buy":
            open_lots.setdefault(code, []).append(
                {
                    "buy_date": date,
                    "buy_price": price,
                    "buy_amount": amount,
                    "buy_commission": max(0.0, amount * commission_pct),
                    "shares": shares,
                    "buy_reason": str(row.reason),
                }
            )
            continue
        if row.side != "sell":
            raise ValueError(f"未知成交方向: {row.side}")
        remaining = shares
        lots = open_lots.setdefault(code, [])
        while remaining > 0:
            if not lots:
                raise ValueError(f"{code} 卖出超过未平仓数量")
            lot = lots[0]
            taken = min(remaining, lot["shares"])
            sell_amount = amount * taken / shares
            buy_amount = lot["buy_amount"] * taken / lot["shares"]
            buy_commission = float(lot.get("buy_commission", 0.0)) * taken / lot["shares"]
            sell_commission = max(0.0, sell_amount * commission_pct)
            closed.append(
                {
                    "code": code,
                    "buy_date": lot["buy_date"],
                    "sell_date": date,
                    "shares": int(taken),
                    "buy_price": lot["buy_price"],
                    "sell_price": price,
                    "change_pct": price / lot["buy_price"] - 1.0,
                    "pnl": sell_amount - buy_amount,
                    "commission": buy_commission + sell_commission,
                    "reason": str(row.reason),
                    "child": child,
                }
            )
            remaining -= taken
            if taken == lot["shares"]:
                lots.pop(0)
            else:
                lot["shares"] -= taken
                lot["buy_amount"] -= buy_amount
    return closed


def fill_rows(trades: pd.DataFrame, child: str, *, commission_pct: float) -> list[dict]:
    """Return every raw exchange fill; paired summaries remain in closed_trades."""
    if trades is None or trades.empty:
        return []
    rows: list[dict] = []
    open_lots: dict[str, list[dict]] = {}
    mode_by_date = getattr(trades, "attrs", {}).get("mode_by_date") or {}
    mode_keys = sorted(mode_by_date)

    def strategy_source(row_date: pd.Timestamp, row_side: str) -> str:
        key = str(row_date.date())
        mode = mode_by_date.get(key)
        if mode in {"primary", "fallback", "third"}:
            return mode
        # 信号消失后的清仓发生在空仓执行日；回看上一段实际持仓来源。
        earlier = [item for item in mode_keys if item < key]
        for item in reversed(earlier):
            if mode_by_date[item] in {"primary", "fallback", "third"}:
                return mode_by_date[item]
        return child

    for row in trades.itertuples(index=False):
        code = str(row.code)
        shares = int(row.shares)
        price = float(row.price)
        amount = float(row.amount)
        commission = max(0.0, amount * commission_pct)
        base = {
            "child": child,
            "date": str(pd.Timestamp(row.date).date()),
            "code": code,
            "side": str(row.side),
            "shares": shares,
            "price": price,
            "amount": amount,
            "commission": commission,
            "reason": str(row.reason),
            "trade_reason": str(row.reason),
            "strategy_source": strategy_source(pd.Timestamp(row.date), str(row.side)),
        }
        if row.side == "buy":
            base["change_pct"] = None
            base["pnl"] = None
            base["pair_date"] = base["date"]
            open_lots.setdefault(code, []).append(
                {
                    "date": base["date"],
                    "shares": shares,
                    "amount": amount,
                    "commission": commission,
                }
            )
        elif row.side == "sell":
            lot = open_lots[code][0]
            taken = min(shares, lot["shares"])
            buy_amount = lot["amount"] * taken / lot["shares"]
            buy_commission = lot["commission"] * taken / lot["shares"]
            base["change_pct"] = price / (buy_amount / taken) - 1.0
            base["pnl"] = amount * taken / shares - buy_amount - commission - buy_commission
            base["pair_date"] = lot.get("date")
            lot["pair_date"] = base["pair_date"]
            lot["shares"] -= taken
            lot["amount"] -= buy_amount
            lot["commission"] -= buy_commission
            if lot["shares"] == 0:
                open_lots[code].pop(0)
        else:
            raise ValueError(f"未知成交方向: {row.side}")
        rows.append(base)
    return rows


def verify_fills(trades: pd.DataFrame, snapshots: list[dict], instructions: list[dict]) -> list[dict]:
    if trades.empty:
        trade_map: dict[str, list[str]] = {}
    else:
        frame = trades.copy()
        frame["date"] = pd.to_datetime(frame["date"])
        trade_map = {}
        for date, group in frame.groupby("date"):
            trade_map[str(date.date())] = [
                f"{'买入' if row.side == 'buy' else '卖出'} {row.code}"
                for row in group.itertuples(index=False)
            ]
    snap_by_date = {row["date"]: row for row in snapshots}
    snap_dates = sorted(pd.Timestamp(date) for date in snap_by_date)
    fills = []
    for item in instructions:
        actual_session = next((date for date in snap_dates if date > pd.Timestamp(item["asof"])), None)
        if actual_session is None:
            continue
        next_session = str(actual_session.date())
        expected_action = item["action"]
        expected_code = item.get("code")
        actual_trades = "、".join(trade_map.get(next_session, [])) or "无成交"
        held_after = snap_by_date[next_session]["held"]
        if expected_action == "SELL":
            matched = f"卖出 {expected_code}" in actual_trades.split("、")
            note = "下一开盘应卖出"
        elif expected_action == "BUY":
            matched = held_after == expected_code and f"买入 {expected_code}" in actual_trades.split("、")
            note = "下一开盘应买入目标"
        elif expected_action == "HOLD":
            matched = held_after == expected_code
            note = "下一开盘应继续持有"
        else:
            matched = held_after is None
            note = "下一开盘应保持空仓"
        fills.append(
            {
                "instruction_asof": item["asof"],
                "fill_date": next_session,
                "expected_action": expected_action,
                "expected_code": expected_code,
                "actual": f"{actual_trades};成交后持仓={held_after or '空仓'}",
                "matched": bool(matched),
                "note": note,
            }
        )
    return fills


def previous_instructions(conn) -> list[dict]:
    rows = conn.execute("SELECT payload FROM instructions ORDER BY asof").fetchall()
    out = []
    for row in rows:
        payload = row["payload"] if hasattr(row, "keys") else row[0]
        if isinstance(payload, str):
            out.append(json.loads(payload))
    return out



def benchmark_equity(config: dict, dates: pd.DatetimeIndex, capital: float) -> pd.Series:
    """510300 只作对照，不进轮动池。按总资金同一起点和同一本金缩放。"""
    cache_dir = ROOT / config["data"]["cache_dir"]
    path = cache_dir / f"{BENCHMARK_CODE}_daily.parquet"
    if not path.exists():
        raise FileNotFoundError(f"{BENCHMARK_CODE} 缺少对照行情: {path}")
    frame = pd.read_parquet(path)
    frame["date"] = pd.to_datetime(frame["date"], errors="raise")
    if frame.empty or frame["date"].duplicated().any():
        raise ValueError(f"{BENCHMARK_CODE} 行情为空或日期重复")
    close = frame.set_index("date").sort_index()["close"].astype(float)
    aligned = close.reindex(dates)
    if aligned.isna().any() or (aligned <= 0).any():
        missing = [str(day.date()) for day in dates[aligned.isna() | (aligned <= 0)]]
        raise RuntimeError(f"{BENCHMARK_CODE} 对照行情不完整: {missing[:5]}")
    return aligned / float(aligned.iloc[0]) * capital


def run(*, refresh: bool = True, now: datetime | None = None) -> Path:
    config = load_config()
    validate_locked20_fallback_binding(config)
    if refresh:
        require_calendar_coverage(now)
        refresh_history(config)
    ohlc = load_ohlc(config, end=None, adjustment="qfq")
    raw_ohlc = load_ohlc(config, end=None, adjustment="none")
    action_path = ROOT / "corporate_actions.json"
    actions = load_corporate_actions(action_path, [*universe_codes(config), BENCHMARK_CODE, str(config["third_choice"]["code"])])
    close = ohlc["close"]
    asof = close.index.max()
    official, note = official_close(asof, now)
    if not official:
        raise RuntimeError(note)
    equity, trades, signal = run_locked20_fallback(
        ohlc,
        config,
        end=str(asof.date()),
        execution_ohlc=raw_ohlc,
        corporate_actions=actions,
    )
    trades.attrs["mode_by_date"] = signal.attrs["mode_by_date"]
    # 2号排名必须使用13只ETF核心面板；601988只能作为独立兜底状态源。
    core_close = close[universe_codes(config)]
    core_amount = ohlc["amount"][universe_codes(config)]
    fallback_signal = make_signal(core_close, core_amount, config["window"]["start"], asof, config["strategy2"])
    fallback_instruction = next_open_instruction(
        core_close,
        core_amount,
        asof,
        {**config, "rules": config["strategy2"]},
        signal=fallback_signal,
        inputs=build_inputs(core_close, core_amount, config["strategy2"]),
        equity=equity,
    )
    instruction = make_locked20_fallback_instruction(
        close, ohlc["amount"], asof, config, signal=signal, equity=equity
    )
    primary_close = close[universe_codes(config)]
    primary_amount = ohlc["amount"][universe_codes(config)]
    primary_instruction = make_locked_instruction(
        primary_close, primary_amount, asof, config, equity=equity
    )
    instruction["fallback_instruction"] = fallback_instruction
    instruction["fallback_candidates"] = fallback_instruction.get("candidates") or []
    instruction["primary_candidates"] = primary_instruction.get("candidates") or []
    instruction["primary_instruction"] = primary_instruction
    instruction["children"] = {"strategy2": fallback_instruction}
    capital = float(config["costs"]["initial_capital"])
    lock_end = pd.Timestamp(config["window"]["lock_end"])
    live_equity = equity.loc[lock_end:] if lock_end in equity.index else equity
    instruction["equity_end"] = float(live_equity.iloc[-1])
    start_equity = float(live_equity.iloc[0]) if len(live_equity) else capital
    benchmark = benchmark_equity(config, equity.index, capital)
    live_trades = trades[pd.to_datetime(trades["date"]) > lock_end] if not trades.empty else trades
    live_snaps = [row for row in (signal.attrs.get("snapshots") or []) if pd.Timestamp(row["date"]) > lock_end]
    conn = connect()
    # 这是模型指令与回测路径的一致性自检，不是实盘/影子成交。
    model_fill_checks = [
        {**item, "child": "locked20_fallback"}
        for item in verify_fills(live_trades, live_snaps, [instruction])
    ]
    equity_pairs = [
        (
            str(idx.date()),
            float(equity.at[idx]),
            float(equity.at[idx]),
            float(equity.at[idx]),
            float(benchmark.at[idx]),
        )
        for idx in equity.index
    ]
    # 历史账本按真实子账户成交保存；前向验证在 lock_end 之后继续累计。
    save_run(
        conn,
        {
            "fingerprint": locked20_fallback_fingerprint(config),
            "initial_capital": capital,
            "data_asof": str(asof.date()),
            "official": True,
            "note": note,
            "instruction": instruction,
            "model_fill_checks": model_fill_checks,
            "equity": equity_pairs,
            "closed_trades": closed_trades(
                trades,
                "locked20_fallback",
                commission_pct=float(config["costs"]["commission_pct"]),
            ),
            "fills_detail": fill_rows(
                trades,
                "locked20_fallback",
                commission_pct=float(config["costs"]["commission_pct"]),
            ),
        },
    )
    snapshot = load_latest(conn)
    if snapshot is None:
        raise RuntimeError("写入后读不到指令")
    path = write_index(snapshot)
    live_return = float(live_equity.iloc[-1] / live_equity.iloc[0] - 1) if len(live_equity) else 0.0
    print(f"asof={instruction['asof']} action={instruction['action']} code={instruction['code']} weight={instruction['weight']:.2%}")
    print(f"live_start={start_equity:,.2f} live_equity={live_equity.iloc[-1]:,.2f} live_return={live_return:.2%}")
    print(f"index -> {path}")
    return path


def main() -> None:
    refresh = "--no-refresh" not in sys.argv
    run(refresh=refresh)


if __name__ == "__main__":
    main()
