"""已核实公司行动的共同口径：生效日期、现金权利与交易可用性。"""

from __future__ import annotations

from dataclasses import asdict, dataclass
from datetime import date
from decimal import Decimal, ROUND_HALF_UP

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
