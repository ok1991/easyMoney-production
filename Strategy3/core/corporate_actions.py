"""已核实公司行动的共同口径：生效日期、现金权利与交易可用性。"""

from __future__ import annotations

import json
from dataclasses import asdict, dataclass
from datetime import date
from decimal import Decimal, ROUND_HALF_UP
from pathlib import Path
from typing import Any

import numpy as np
import pandas as pd


@dataclass(frozen=True)
class CorporateAction:
    action_id: str
    code: str
    kind: str
    record_date: str
    effective_date: str
    known_date: str
    source_ids: tuple[str, ...]
    cash_per_share: str = "0"
    multiplier: int = 1
    payment_date: str | None = None
    suspended_dates: tuple[str, ...] = ()

    def to_dict(self) -> dict:
        return asdict(self)


def _action_from_dict(value: Any, index: int) -> CorporateAction:
    if not isinstance(value, dict):
        raise ValueError(f"公司行动第 {index} 项必须是对象")
    required = {
        "action_id", "code", "kind", "record_date", "effective_date",
        "known_date", "source_ids",
    }
    missing = sorted(required - value.keys())
    if missing:
        raise ValueError(f"公司行动第 {index} 项缺少字段: {missing}")
    source_ids = value["source_ids"]
    if isinstance(source_ids, list):
        source_ids = tuple(source_ids)
    elif isinstance(source_ids, tuple):
        source_ids = tuple(source_ids)
    else:
        raise ValueError(f"公司行动第 {index} 项 source_ids 必须是数组")
    try:
        return CorporateAction(
            action_id=str(value["action_id"]),
            code=str(value["code"]),
            kind=str(value["kind"]),
            record_date=str(value["record_date"]),
            effective_date=str(value["effective_date"]),
            known_date=str(value["known_date"]),
            source_ids=source_ids,
            cash_per_share=str(value.get("cash_per_share", "0")),
            multiplier=value.get("multiplier", 1),
            payment_date=(
                None if value.get("payment_date") is None
                else str(value["payment_date"])
            ),
            suspended_dates=tuple(str(item) for item in value.get("suspended_dates", ())),
        )
    except (TypeError, ValueError) as exc:
        raise ValueError(f"公司行动第 {index} 项字段类型无效") from exc


def load_corporate_actions(
    path: str | Path,
    codes: list[str],
) -> tuple[CorporateAction, ...]:
    """Load the reviewed, repository-local action ledger and validate it."""
    target = Path(path)
    if not target.is_file():
        raise FileNotFoundError(f"缺少公司行动台账: {target}")
    try:
        payload = json.loads(target.read_text(encoding="utf-8"))
    except json.JSONDecodeError as exc:
        raise ValueError(f"公司行动台账不是有效 JSON: {target}") from exc
    if not isinstance(payload, list):
        raise ValueError("公司行动台账根节点必须是数组")
    actions = tuple(_action_from_dict(item, index) for index, item in enumerate(payload, start=1))
    return validate_actions(actions, codes)


def detect_adjustment_candidates(
    qfq_close: pd.DataFrame,
    raw_close: pd.DataFrame,
    *,
    minimum_change: float = 0.05,
) -> list[dict[str, Any]]:
    """Report raw/qfq factor jumps for manual review; never infer an action."""
    if not 0 < minimum_change < 1:
        raise ValueError("minimum_change 必须在 (0, 1) 内")
    if qfq_close.index.has_duplicates or raw_close.index.has_duplicates:
        raise ValueError("候选检测行情日期不得重复")
    codes = [code for code in qfq_close.columns if code in raw_close.columns]
    candidates: list[dict[str, Any]] = []
    for code in codes:
        frame = pd.DataFrame({"qfq": qfq_close[code], "raw": raw_close[code]}).dropna().sort_index()
        frame = frame[(frame["qfq"] > 0) & (frame["raw"] > 0)]
        if len(frame) < 2:
            continue
        factor = frame["qfq"] / frame["raw"]
        ratio = factor / factor.shift(1)
        for timestamp, value in ratio.dropna().items():
            change = abs(float(value) - 1.0)
            if change < minimum_change:
                continue
            inverse = 1.0 / float(value)
            implied = float(value) if value >= 1 else inverse
            nearest_integer = int(round(implied)) if implied >= 1.5 else None
            candidates.append({
                "code": str(code),
                "date": str(pd.Timestamp(timestamp).date()),
                "factor_before": round(float(factor.shift(1).loc[timestamp]), 8),
                "factor_after": round(float(factor.loc[timestamp]), 8),
                "factor_ratio": round(float(value), 8),
                "implied_ratio": round(implied, 8),
                "nearest_integer_ratio": nearest_integer,
                "raw_before": float(frame.loc[:timestamp].iloc[-2]["raw"]),
                "raw_after": float(frame.loc[timestamp, "raw"]),
                "qfq_before": float(frame.loc[:timestamp].iloc[-2]["qfq"]),
                "qfq_after": float(frame.loc[timestamp, "qfq"]),
                "status": "unconfirmed",
            })
    return sorted(candidates, key=lambda item: (item["date"], item["code"]))


def validate_actions(actions: tuple[CorporateAction, ...] | list[CorporateAction], codes: list[str]) -> tuple[CorporateAction, ...]:
    seen_ids = set()
    seen_events = set()
    for action in actions:
        if not isinstance(action, CorporateAction):
            raise TypeError("公司行动必须为CorporateAction，不能直接接受未核对的公告对象")
        if not isinstance(action.action_id, str) or not action.action_id or action.action_id in seen_ids or action.code not in codes:
            raise ValueError("公司行动编号重复、为空或标的未知")
        for value in (action.record_date, action.effective_date, action.known_date, *action.suspended_dates):
            if not isinstance(value, str) or date.fromisoformat(value).isoformat() != value:
                raise ValueError("公司行动日期必须为YYYY-MM-DD")
        if action.known_date > action.record_date or action.record_date >= action.effective_date:
            raise ValueError("须在登记日前有已知依据，生效须晚于登记日")
        if not isinstance(action.source_ids, tuple) or not action.source_ids or any(not isinstance(value, str) or not value for value in action.source_ids) or len(set(action.source_ids)) != len(action.source_ids):
            raise ValueError("必须保存不重复的来源公告编号")
        if not isinstance(action.cash_per_share, str):
            raise ValueError("分红单价须使用明确的十进制字符串")
        cash = Decimal(action.cash_per_share)
        if not cash.is_finite() or cash < 0:
            raise ValueError("每份分红必须为有限非负数")
        if action.kind == "cash_dividend":
            if cash <= 0 or type(action.multiplier) is not int or action.multiplier != 1 or action.payment_date is None or action.suspended_dates:
                raise ValueError("现金分红的金额、份额或发放信息异常")
            if date.fromisoformat(action.payment_date).isoformat() != action.payment_date or action.payment_date < action.effective_date:
                raise ValueError("现金发放日不得早于除息日")
        elif action.kind == "split":
            if cash != 0 or type(action.multiplier) is not int or action.multiplier < 2 or action.payment_date is not None:
                raise ValueError("当前撮合仅支持已核实的整数倍拆分；非整数折算不能擅自取整")
            if any(value < action.effective_date for value in action.suspended_dates):
                raise ValueError("拆分停牌日期不得早于本模型的生效日期")
        else:
            raise ValueError("未知公司行动种类")
        identity = (action.code, action.kind, action.effective_date)
        if identity in seen_events:
            raise ValueError("相同公司行动被重复登记，先合并核实而不是重复派现")
        seen_ids.add(action.action_id)
        seen_events.add(identity)
    return tuple(sorted(actions, key=lambda action: (action.effective_date, action.kind, action.action_id)))


def cash_entitlement(shares: int, cash_per_share: str) -> float:
    if type(shares) is not int or shares < 0:
        raise ValueError("分红份数必须为非负整数")
    rate = Decimal(cash_per_share)
    if not rate.is_finite() or rate < 0:
        raise ValueError("分红单价异常")
    return float((Decimal(shares) * rate).quantize(Decimal("0.01"), rounding=ROUND_HALF_UP))


def market_activity(prices: dict[str, pd.DataFrame], actions: tuple[CorporateAction, ...] = ()) -> pd.DataFrame:
    close = prices["close"]
    if not isinstance(close.index, pd.DatetimeIndex) or close.index.has_duplicates or close.columns.has_duplicates:
        raise ValueError("行情日期和代码必须唯一")
    active = pd.DataFrame(True, index=close.index, columns=close.columns)
    for field in ("volume", "amount"):
        if field not in prices:
            continue
        frame = prices[field]
        if frame.index.has_duplicates or frame.columns.has_duplicates:
            raise ValueError(f"{field}日期或代码重复")
        frame = frame.reindex_like(close).astype(float)
        if np.isinf(frame.to_numpy()).any() or (frame < 0).any().any():
            raise ValueError(f"{field}必须为非负有限数或缺失值")
        active &= frame.gt(0) & frame.notna()
    for action in actions:
        if action.code not in close.columns:
            raise ValueError("停牌标的不在行情中")
        for suspended in action.suspended_dates:
            timestamp = pd.Timestamp(suspended)
            if timestamp in active.index:
                active.loc[timestamp, action.code] = False
    return active
