"""Strategy4 收盘后执行端：原策略 + 持有期拉伸保护，生成独立指令和页面。

只依赖本目录配置、冻结行情和 state/strategy4.sqlite；不读取或修改 Strategy3。
"""

from __future__ import annotations

import json
import sys
from datetime import datetime
from pathlib import Path
from zoneinfo import ZoneInfo

import pandas as pd

from config import (
    cache_dir_path,
    held_guard_fingerprint,
    load_config,
    universe_codes,
    validate_locked20_fallback_binding,
    validate_held_guard_binding,
)
from core.corporate_actions import load_corporate_actions
from core.fetch import update_history
from core.quote_coverage import require_quote_coverage
from core.trading_calendar import require_calendar_coverage
from db import connect, load_latest, save_run
from guard import make_guard_instruction, run_held_guard
from report import write_index
from strategy import load_ohlc


ROOT = Path(__file__).resolve().parent
SHANGHAI = ZoneInfo("Asia/Shanghai")
CLOSE_HOUR = 15
BENCHMARK_CODE = "510300"


def _today() -> datetime:
    return datetime.now(SHANGHAI)


def _refresh_codes(config: dict) -> list[str]:
    codes = [*universe_codes(config), BENCHMARK_CODE]
    third = str(config.get("third_choice", {}).get("code", ""))
    if third and third not in codes:
        codes.append(third)
    return codes


def refresh_history(config: dict) -> None:
    cache_dir = cache_dir_path(config)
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


def _fee(amount: float, *, commission_pct: float, min_commission: float) -> float:
    return max(float(min_commission), float(amount) * float(commission_pct))


def fill_rows(
    trades: pd.DataFrame,
    child: str,
    *,
    commission_pct: float,
    min_commission: float = 0.0,
) -> list[dict]:
    """逐笔成交按FIFO配对；部分卖出可跨多批，佣金按实际成交金额计算。"""
    if trades is None or trades.empty:
        return []
    mode_by_date = getattr(trades, "attrs", {}).get("mode_by_date") or {}
    mode_keys = sorted(mode_by_date)

    def strategy_source(row_date: pd.Timestamp) -> str:
        key = str(row_date.date())
        mode = mode_by_date.get(key)
        if mode in {"primary", "fallback", "third"}:
            return mode
        earlier = [item for item in mode_keys if item < key]
        for item in reversed(earlier):
            if mode_by_date[item] in {"primary", "fallback", "third"}:
                return mode_by_date[item]
        return child

    rows: list[dict] = []
    lots: dict[str, list[dict]] = {}
    for row in trades.itertuples(index=False):
        code = str(row.code)
        shares = int(row.shares)
        price = float(row.price)
        amount = float(row.amount)
        commission = _fee(amount, commission_pct=commission_pct, min_commission=min_commission)
        row_date = pd.Timestamp(row.date)
        base = {
            "child": child,
            "date": str(row_date.date()),
            "code": code,
            "side": str(row.side),
            "shares": shares,
            "price": price,
            "amount": amount,
            "commission": commission,
            "reason": str(row.reason),
            "trade_reason": str(row.reason),
            "strategy_source": strategy_source(row_date),
        }
        if row.side == "buy":
            base["change_pct"] = None
            base["pnl"] = None
            base["pair_date"] = base["date"]
            lots.setdefault(code, []).append(
                {
                    "date": base["date"],
                    "shares": shares,
                    "amount": amount,
                    "commission": commission,
                }
            )
        elif row.side == "sell":
            remaining = shares
            buy_amount_total = 0.0
            buy_commission_total = 0.0
            earliest = None
            while remaining > 0:
                code_lots = lots.get(code) or []
                if not code_lots:
                    raise ValueError(f"{code} 卖出超过未平仓数量")
                lot = code_lots[0]
                taken = min(remaining, int(lot["shares"]))
                buy_amount = float(lot["amount"]) * taken / int(lot["shares"])
                buy_commission = float(lot["commission"]) * taken / int(lot["shares"])
                buy_amount_total += buy_amount
                buy_commission_total += buy_commission
                earliest = earliest or lot["date"]
                remaining -= taken
                lot["shares"] = int(lot["shares"]) - taken
                lot["amount"] = float(lot["amount"]) - buy_amount
                lot["commission"] = float(lot["commission"]) - buy_commission
                if lot["shares"] == 0:
                    code_lots.pop(0)
            base["change_pct"] = (amount / shares) / (buy_amount_total / shares) - 1.0
            base["pnl"] = amount - buy_amount_total - commission - buy_commission_total
            base["pair_date"] = earliest
        else:
            raise ValueError(f"未知成交方向: {row.side}")
        rows.append(base)
    return rows


def closed_trades(
    trades: pd.DataFrame,
    child: str,
    *,
    commission_pct: float,
    min_commission: float = 0.0,
) -> list[dict]:
    """把买卖配成已完成交易；部分卖出跨多批时逐批生成，佣金按批分摊。"""
    if trades is None or trades.empty:
        return []
    lots: dict[str, list[dict]] = {}
    closed: list[dict] = []
    for row in trades.itertuples(index=False):
        code = str(row.code)
        shares = int(row.shares)
        price = float(row.price)
        amount = float(row.amount)
        row_date = str(pd.Timestamp(row.date).date())
        if row.side == "buy":
            lots.setdefault(code, []).append(
                {
                    "buy_date": row_date,
                    "buy_price": price,
                    "buy_amount": amount,
                    "buy_commission": _fee(
                        amount,
                        commission_pct=commission_pct,
                        min_commission=min_commission,
                    ),
                    "shares": shares,
                    "buy_reason": str(row.reason),
                }
            )
            continue
        if row.side != "sell":
            raise ValueError(f"未知成交方向: {row.side}")
        sell_commission_total = _fee(
            amount,
            commission_pct=commission_pct,
            min_commission=min_commission,
        )
        remaining = shares
        code_lots = lots.setdefault(code, [])
        while remaining > 0:
            if not code_lots:
                raise ValueError(f"{code} 卖出超过未平仓数量")
            lot = code_lots[0]
            taken = min(remaining, int(lot["shares"]))
            sell_amount = amount * taken / shares
            sell_commission = sell_commission_total * taken / shares
            buy_amount = float(lot["buy_amount"]) * taken / int(lot["shares"])
            buy_commission = float(lot["buy_commission"]) * taken / int(lot["shares"])
            closed.append(
                {
                    "code": code,
                    "buy_date": lot["buy_date"],
                    "sell_date": row_date,
                    "shares": int(taken),
                    "buy_price": float(lot["buy_price"]),
                    "sell_price": price,
                    "change_pct": price / float(lot["buy_price"]) - 1.0,
                    "pnl": sell_amount - buy_amount - sell_commission - buy_commission,
                    "commission": buy_commission + sell_commission,
                    "reason": str(row.reason),
                    "child": child,
                }
            )
            remaining -= taken
            lot["shares"] = int(lot["shares"]) - taken
            lot["buy_amount"] = float(lot["buy_amount"]) - buy_amount
            lot["buy_commission"] = float(lot["buy_commission"]) - buy_commission
            if lot["shares"] == 0:
                code_lots.pop(0)
    return closed


def benchmark_equity(config: dict, dates: pd.DatetimeIndex, capital: float) -> pd.Series:
    cache_dir = cache_dir_path(config)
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


def _guard_state_payload(instruction: dict) -> dict:
    guard = instruction.get("guard") or {}
    return {
        "asof": instruction["asof"],
        "code": instruction.get("held"),
        "protected": guard.get("state") == "reduced",
        "target_weight": instruction.get("target_weight", instruction.get("weight")),
        "signal_date": guard.get("signal_date"),
        "close": guard.get("close"),
        "ma": guard.get("ma"),
        "threshold": guard.get("threshold"),
        "stretch": guard.get("stretch"),
        "reason": guard.get("reason"),
    }


def run(*, refresh: bool = True, now: datetime | None = None) -> Path:
    config = load_config()
    validate_locked20_fallback_binding(config)
    validate_held_guard_binding(config)
    if refresh:
        expected_close = require_calendar_coverage(now)
        try:
            refresh_history(config)
        except RuntimeError as error:
            raise RuntimeError(f"目标收盘 {expected_close}：{error}") from error
        require_quote_coverage(config, expected_close)
    ohlc = load_ohlc(config, end=None, adjustment="qfq")
    raw_ohlc = load_ohlc(config, end=None, adjustment="none")
    if not ohlc["close"].index.equals(raw_ohlc["close"].index) or not ohlc["close"].columns.equals(raw_ohlc["close"].columns):
        raise RuntimeError("raw/qfq 日期或代码不一致，停止运行")
    close = ohlc["close"]
    asof = close.index.max()
    official, note = official_close(asof, now)
    if not official:
        raise RuntimeError(note)

    actions = load_corporate_actions(
        ROOT / "corporate_actions.json",
        [*universe_codes(config), BENCHMARK_CODE, str(config["third_choice"]["code"])],
    )
    result = run_held_guard(
        ohlc,
        config,
        end=str(asof.date()),
        execution_ohlc=raw_ohlc,
        corporate_actions=actions,
    )
    instruction = make_guard_instruction(
        ohlc,
        config,
        result,
        asof=asof,
        execution_close=raw_ohlc["close"],
    )
    capital = float(config["costs"]["initial_capital"])
    benchmark = benchmark_equity(config, result.candidate_equity.index, capital)
    trades = result.candidate_trades
    trades.attrs["mode_by_date"] = result.baseline_signal.attrs["mode_by_date"]
    commission_pct = float(config["costs"]["commission_pct"])
    min_commission = float(config["costs"].get("min_commission", 0.0))
    equity_pairs = [
        (
            str(index.date()),
            float(result.candidate_equity.at[index]),
            float(result.baseline_equity.at[index]),
            float(result.candidate_equity.at[index]),
            float(benchmark.at[index]),
        )
        for index in result.candidate_equity.index
    ]
    conn = connect()
    save_run(
        conn,
        {
            "fingerprint": held_guard_fingerprint(config),
            "initial_capital": capital,
            "data_asof": str(asof.date()),
            "official": True,
            "note": note,
            "instruction": instruction,
            "model_fill_checks": [],
            "equity": equity_pairs,
            "closed_trades": closed_trades(
                trades,
                "held_guard",
                commission_pct=commission_pct,
                min_commission=min_commission,
            ),
            "fills_detail": fill_rows(
                trades,
                "held_guard",
                commission_pct=commission_pct,
                min_commission=min_commission,
            ),
            "guard_events": result.events,
            "guard_evaluations": result.evaluations,
            "guard_state": _guard_state_payload(instruction),
            "unfilled_actions": result.unfilled_actions,
        },
    )
    snapshot = load_latest(conn)
    if snapshot is None:
        raise RuntimeError("写入后读不到指令")
    path = write_index(snapshot)
    print(
        f"asof={instruction['asof']} action={instruction['action']} code={instruction['code']} "
        f"target_weight={float(instruction['target_weight']):.2%} "
        f"guard={instruction['guard']['reason']} state={instruction['guard']['state']}"
    )
    print(
        f"candidate_equity={float(result.candidate_equity.iloc[-1]):,.6f} "
        f"baseline_equity={float(result.baseline_equity.iloc[-1]):,.6f} "
        f"candidate_fills={len(trades)} ledger_error={result.ledger_error:.9f}"
    )
    print(f"db -> {ROOT / 'state' / 'strategy4.sqlite'}")
    print(f"index -> {path}")
    return path


def main() -> None:
    refresh = "--no-refresh" not in sys.argv
    run(refresh=refresh)


if __name__ == "__main__":
    main()
