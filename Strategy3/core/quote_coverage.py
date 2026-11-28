"""Check per-symbol, unaligned bar coverage before running the publication model."""

import json
from datetime import date, timedelta
from pathlib import Path
from urllib.parse import urlsplit

import numpy as np
import pandas as pd

from config import ROOT, universe_codes
from .trading_calendar import CALENDAR, is_session, log_provisional_calendar


BENCHMARK_CODE = "510300"
EXCEPTIONS_PATH = ROOT / "quote-coverage-exceptions.json"
PRICES = ["open", "close", "high", "low"]
ACTIVITY = ["volume", "amount"]


def market_codes(config: dict) -> list[str]:
    return list(dict.fromkeys([*universe_codes(config), BENCHMARK_CODE, str(config["third_choice"]["code"])]))


def _expected_sessions(start: date, close: date) -> set[date]:
    required = set()
    for year in sorted(CALENDAR):
        day = max(start, date(year, 1, 1))
        last = min(close, date(year, 12, 31))
        while day <= last:
            if is_session(day):
                required.add(day)
            day += timedelta(days=1)
    return required


def _documented_absences(codes: list[str], required: set[date]) -> dict[str, set[date]]:
    entries = json.loads(EXCEPTIONS_PATH.read_text(encoding="utf-8"))
    if not isinstance(entries, list):
        raise ValueError("行情例外清单必须是数组")
    allowed = {code: set() for code in codes}
    for entry in entries:
        code = entry["code"]
        source = urlsplit(entry["source"])
        if code not in allowed or source.scheme != "https" or not source.hostname:
            raise ValueError(f"{code} 行情例外必须指定有效标的和已核对的官方公告链接")
        if entry["kind"] == "pre_listing":
            listed_on = date.fromisoformat(entry["listed_on"])
            allowed[code].update(day for day in required if day < listed_on)
        elif entry["kind"] == "suspension":
            start, end = date.fromisoformat(entry["start"]), date.fromisoformat(entry["end"])
            if start > end:
                raise ValueError(f"{code} 停牌例外起止日期倒序")
            allowed[code].update(day for day in required if start <= day <= end)
        else:
            raise ValueError(f"{code} 仅允许上市前或历史全天停牌例外")
    return allowed


def _bar_dates(path: Path, start: date) -> tuple[set[date], set[date]]:
    frame = pd.read_parquet(path, columns=["date", *PRICES, *ACTIVITY])
    timestamps = pd.to_datetime(frame["date"], errors="raise")
    if timestamps.isna().any():
        raise ValueError("行情日期缺失")
    dates = timestamps.dt.date
    in_window = dates.ge(start)
    scope = in_window & timestamps.dt.year.isin(CALENDAR)
    values = frame.loc[scope, PRICES + ACTIVITY].apply(pd.to_numeric, errors="coerce")
    bad_values = ~np.isfinite(values).all(axis=1) | values[PRICES].le(0).any(axis=1) | values[ACTIVITY].lt(0).any(axis=1)
    invalid = dates[scope & (dates.duplicated(keep=False) | timestamps.ne(timestamps.dt.normalize()))]
    return set(dates[in_window]), set(invalid) | set(dates.loc[values.index[bad_values]])


def require_quote_coverage(config: dict, expected_close: str, *, benchmark_path: Path | None = None) -> None:
    start = pd.Timestamp(config["data"]["start_date"]).date()
    close = date.fromisoformat(expected_close)
    required = _expected_sessions(start, close)
    if close not in required:
        raise RuntimeError(f"最近收盘日 {expected_close} 不在配置的行情窗口内，停止发布")
    codes = market_codes(config)
    allowed = _documented_absences(codes, required)
    cache_dir = ROOT / config["data"]["cache_dir"]
    issues = []
    calendar_years = {day.year for day in required}

    def report(label: str, kind: str, days: set[date]) -> None:
        if days:
            sample = ", ".join(day.isoformat() for day in sorted(days)[-5:])
            issues.append(f"{label} {kind}：{sample}（共 {len(days)} 天）")

    for code in codes:
        required_for_code = (required - allowed[code]) | {close}
        observed = {}
        for basis, suffix in (("qfq", ""), ("raw", "_raw")):
            path = cache_dir / f"{code}_daily{suffix}.parquet"
            if code == BENCHMARK_CODE and basis == "qfq" and benchmark_path is not None:
                path = benchmark_path
            label = f"{code} {basis}"
            try:
                days, invalid = _bar_dates(path, start)
            except (OSError, ValueError, TypeError) as error:
                issues.append(f"{label} {expected_close} 必要行情不可读：{error}")
                continue
            observed[basis] = {day for day in days if day.year in CALENDAR}
            calendar_years.update(day.year for day in observed[basis])
            conflicts = {day for day in observed[basis] if not is_session(day)}
            report(label, "行情日期与交易日历冲突", conflicts)
            report(label, "晚于最近已收盘日", {day for day in days if day > close} - conflicts)
            report(label, "行情缺行", required_for_code - days)
            report(label, "行情字段无效或日期重复", invalid)
        if "qfq" in observed and "raw" in observed:
            report(code, "raw/qfq 行情日期不一致", observed["raw"] ^ observed["qfq"])
    log_provisional_calendar(calendar_years, context="行情日期校验")
    if issues:
        raise RuntimeError(f"行情覆盖校验失败（最近收盘 {expected_close}），停止发布：\n" + "\n".join(issues))
