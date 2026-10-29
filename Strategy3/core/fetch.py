"""历史日线数据管道：腾讯主源（直连 K 线接口，全量复权快照），新浪备选。

约定列: date/open/close/high/low/volume/amount
- 腾讯源 volume 原生单位为"手"，amount 为"万元"，此处统一换算为 股 / 元；
- 通过 requests 直连腾讯接口，规避 akshare 空年份在 pandas 3 下的崩溃。
"""

from __future__ import annotations

import sys
import re
from datetime import datetime
from pathlib import Path
from zoneinfo import ZoneInfo

import numpy as np
import pandas as pd

ROOT = Path(__file__).resolve().parent.parent
SHANGHAI = ZoneInfo("Asia/Shanghai")


def shanghai_today() -> pd.Timestamp:
    return pd.Timestamp(datetime.now(SHANGHAI).date())


def normalize_symbol(symbol: str) -> str:
    """515880 -> sh515880; 159259 -> sz159259"""
    symbol = symbol.strip().lower()
    if not re.fullmatch(r"(?:sh|sz)?\d{6}", symbol):
        raise ValueError("symbol 必须为六位 ETF 代码，可带 sh/sz 前缀")
    if symbol.startswith(("sh", "sz")):
        return symbol
    prefix = "sh" if symbol.startswith(("5", "6")) else "sz"
    return f"{prefix}{symbol}"


def _deduplicate_bars(frame: pd.DataFrame) -> pd.DataFrame:
    duplicated = frame["date"].duplicated(keep=False)
    if duplicated.any():
        fields = ["open", "close", "high", "low", "volume", "amount"]
        conflicts = frame.loc[duplicated].groupby("date", sort=False)[fields].nunique(dropna=False).gt(1).any(axis=1)
        if conflicts.any():
            raise ValueError("同一日期存在冲突行情，不能静默保留最后一条")
    return frame.drop_duplicates(subset="date", keep="last")


def parse_tencent_response(payload: dict, symbol: str, year: int, adjustment: str) -> list[tuple]:
    if adjustment not in {"qfq", "none"}:
        raise ValueError("adjustment 只允许 qfq/none")
    try:
        if payload.get("code", 0) != 0:
            raise ValueError(f"接口错误码: {payload.get('code')}")
        bars = payload["data"][symbol]
    except (KeyError, TypeError, ValueError) as error:
        raise RuntimeError(f"腾讯 {symbol} {year} 响应异常") from error
    if adjustment == "none" and "day" not in bars:
        raise ValueError("腾讯响应缺少原始价格，不能用复权价格冒充")
    day = (bars.get("qfqday") or bars.get("day") or []) if adjustment == "qfq" else bars["day"]
    records = []
    for row in day:
        if len(row) < 9:
            raise ValueError(f"腾讯 {symbol} {year} K 线缺少必要字段")
        records.append((row[0], row[1], row[2], row[3], row[4], row[5], row[8]))
    return records


def normalize_tencent_rows(records: list[tuple], start: pd.Timestamp, end: pd.Timestamp) -> pd.DataFrame:
    frame = pd.DataFrame(records, columns=["date", "open", "close", "high", "low", "volume", "amount"])
    if frame.empty:
        return frame
    for col in ["open", "close", "high", "low", "volume", "amount"]:
        frame[col] = pd.to_numeric(frame[col], errors="raise")
    frame["volume"] = frame["volume"] * 100
    frame["amount"] = frame["amount"] * 10000
    frame["date"] = pd.to_datetime(frame["date"])
    return _deduplicate_bars(frame.loc[frame["date"].between(start, end)]).sort_values("date")


def fetch_tencent(
    symbol: str, start_date: str, end_date: str = "20500101", *,
    adjustment: str = "qfq", on_response=None,
) -> pd.DataFrame:
    import requests

    if adjustment not in {"qfq", "none"}:
        raise ValueError("adjustment 只允许 qfq/none")
    url = "https://proxy.finance.qq.com/ifzqgtimg/appstock/app/newfqkline/get"
    start = pd.to_datetime(start_date, format="%Y%m%d")
    end = min(pd.to_datetime(end_date, format="%Y%m%d"), shanghai_today())
    if start > end:
        raise ValueError("start_date 不能晚于 end_date")
    records: list[tuple] = []
    for year in range(start.year, end.year + 1):
        suffix = "qfq" if adjustment == "qfq" else ""
        params = {"param": f"{symbol},day,{year}-01-01,{year}-12-31,640,{suffix}"}
        resp = requests.get(url, params=params, timeout=15)
        if on_response is not None:
            on_response(resp, year, dict(params))
        resp.raise_for_status()
        try:
            payload = resp.json()
        except ValueError as error:
            raise RuntimeError(f"腾讯 {symbol} {year} 响应异常") from error
        records.extend(parse_tencent_response(payload, symbol, year, adjustment))
    return normalize_tencent_rows(records, start, end)


def fetch_sina(symbol: str) -> pd.DataFrame:
    import akshare as ak

    df = ak.fund_etf_hist_sina(symbol=symbol)
    df["date"] = pd.to_datetime(df["date"])
    return df[["date", "open", "close", "high", "low", "volume", "amount"]]


def validate(df: pd.DataFrame) -> pd.DataFrame:
    if df.empty:
        return df
    if df[["date", "open", "close", "high", "low", "volume", "amount"]].isna().any().any():
        raise ValueError("行情含缺失字段，拒绝写入不完整缓存")
    numeric = df[["open", "close", "high", "low", "volume", "amount"]]
    if not np.isfinite(numeric.to_numpy(dtype=float)).all():
        raise ValueError("行情含无穷值")
    if (numeric[["open", "close", "high", "low"]] <= 0).any().any() or (numeric[["volume", "amount"]] < 0).any().any():
        raise ValueError("行情价格必须为正，成交量额不能为负")
    df = df.sort_values("date")
    df = _deduplicate_bars(df)
    bad = df["high"] < df[["open", "close"]].max(axis=1)
    bad |= df["low"] > df[["open", "close"]].min(axis=1)
    if bad.any():
        raise ValueError(f"OHLC 校验失败 {int(bad.sum())} 行；拒绝静默剔除")
    return df


def update_history(
    symbol: str,
    source: str = "tencent",
    cache_dir: str | Path | None = None,
    *,
    start_date: str = "20050101",
    adjustment: str = "qfq",
) -> Path:
    cache_dir = Path(cache_dir) if cache_dir else ROOT / "data"
    cache_dir.mkdir(parents=True, exist_ok=True)

    raw_symbol = symbol.strip()
    symbol = normalize_symbol(symbol)
    if adjustment not in {"qfq", "none"}:
        raise ValueError("adjustment 只允许 qfq/none")
    if source == "sina" and adjustment == "none":
        raise ValueError("新浪备用源不提供原始价格，不能生成raw执行缓存")
    suffix = "" if adjustment == "qfq" else "_raw"
    store_path = cache_dir / f"{raw_symbol}_daily{suffix}.parquet"

    today_str = shanghai_today().strftime("%Y%m%d")
    if source not in {"tencent", "sina"}:
        raise ValueError("source 只允许 tencent/sina")
    # 前复权会重写历史价格，不能把不同分红时点的复权切片拼接成一条假净值。
    new = (
        fetch_sina(symbol)
        if source == "sina"
        else fetch_tencent(symbol, start_date, today_str, adjustment=adjustment)
    )
    new = validate(new)
    if new.empty:
        raise RuntimeError(f"{symbol} 没有返回历史数据，旧缓存保持不变")
    merged = new.reset_index(drop=True)
    temporary_path = store_path.with_suffix(".parquet.tmp")
    try:
        merged.to_parquet(temporary_path, index=False)
        temporary_path.replace(store_path)
    finally:
        temporary_path.unlink(missing_ok=True)
    print(f"[ok] {symbol} 共 {len(merged)} 行 -> {store_path.name}")
    return store_path


def main() -> None:
    from config import load_config, universe_codes

    config = load_config()
    source = config["data"]["history_source"]
    cache_dir = ROOT / config["data"]["cache_dir"]
    failed = []
    for code in universe_codes(config):
        try:
            update_history(str(code), source=source, cache_dir=cache_dir, start_date=config["data"]["start_date"])
        except Exception as exc:
            failed.append((code, exc))
            print(f"[fail] {code}: {exc!r}")
    if failed:
        sys.exit(f"拉取失败: {failed}")


if __name__ == "__main__":
    main()
