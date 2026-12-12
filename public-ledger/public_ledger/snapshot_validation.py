"""Financial and append-only invariants shared by production and publication."""

from __future__ import annotations

import json
from collections import Counter
from datetime import date, timedelta
from decimal import Decimal, InvalidOperation
from typing import Any

from .launch import LAUNCH_DATE, validate_forward_only_snapshot
from .public_contract import assert_public_contract


CENT = Decimal("0.01")
RATIO_TOLERANCE = Decimal("0.000001")
PRICE_TOLERANCE = Decimal("0.0000005")


def _day(value: Any, label: str) -> str:
    if not isinstance(value, str):
        raise RuntimeError(f"{label}必须是 YYYY-MM-DD")
    try:
        parsed = date.fromisoformat(value).isoformat()
    except ValueError as exc:
        raise RuntimeError(f"{label}必须是 YYYY-MM-DD") from exc
    if parsed != value:
        raise RuntimeError(f"{label}必须是 YYYY-MM-DD")
    return parsed


def _number(
    value: Any, label: str, *, minimum: Decimal | None = None,
    positive: bool = False,
) -> Decimal:
    if isinstance(value, bool) or not isinstance(value, (int, float, Decimal)):
        raise RuntimeError(f"{label}不是有效数值")
    try:
        number = Decimal(str(value))
    except InvalidOperation as exc:
        raise RuntimeError(f"{label}不是有效数值") from exc
    if not number.is_finite():
        raise RuntimeError(f"{label}不是有限数值")
    if positive and number <= 0:
        raise RuntimeError(f"{label}必须大于 0")
    if minimum is not None and number < minimum:
        raise RuntimeError(f"{label}不得小于 {minimum}")
    return number


def _quantity(value: Any, label: str) -> int:
    # 份额折算可能产生非整手，不能把持仓或卖出数量限制为 100 的整数倍。
    if type(value) is not int or value <= 0:
        raise RuntimeError(f"{label}必须是正整数")
    return value


def _code(row: dict[str, Any], label: str) -> str:
    code = row.get("code")
    if not isinstance(code, str) or len(code) != 6 or not code.isascii() or not code.isdigit():
        raise RuntimeError(f"{label}代码必须是六位数字字符串")
    return code


def _equal(left: Decimal, right: Decimal, label: str, tolerance: Decimal = CENT) -> None:
    if abs(left - right) > tolerance:
        raise RuntimeError(f"{label}不一致")


def validate_public_payload(
    payload: dict[str, Any], *, launch_date: str = LAUNCH_DATE,
) -> None:
    """Reject inconsistent facts without deriving a quantity from adjusted prices."""
    assert_public_contract(payload, context="公开数据")
    validate_forward_only_snapshot(payload, launch_date)
    account = payload.get("account")
    valuation = payload.get("valuation")
    performance = payload.get("performance")
    if not isinstance(account, dict) or not isinstance(valuation, dict):
        raise RuntimeError("公开数据缺少账户或估值信息")
    if not isinstance(performance, dict):
        raise RuntimeError("公开数据缺少表现信息")
    as_of = _day(account.get("as_of"), "账户日期")
    if as_of != _day(valuation.get("date"), "估值日期"):
        raise RuntimeError("账户日期与估值日期不一致")
    cash = _number(valuation.get("cash"), "现金", minimum=Decimal(0))
    market_value = _number(valuation.get("market_value"), "持仓市值", minimum=Decimal(0))
    total_equity = _number(valuation.get("total_equity"), "总资产", positive=True)
    _equal(cash + market_value, total_equity, "现金、持仓市值与总资产")

    positions = payload.get("positions")
    fills = payload.get("fills")
    if not isinstance(positions, list) or not isinstance(fills, list):
        raise RuntimeError("公开持仓或成交格式无效")
    position_total = Decimal(0)
    seen_codes: set[str] = set()
    for index, row in enumerate(positions, start=1):
        label = f"持仓第 {index} 项"
        if not isinstance(row, dict):
            raise RuntimeError(f"{label}格式无效")
        code = _code(row, label)
        if code in seen_codes:
            raise RuntimeError("持仓代码不得重复")
        seen_codes.add(code)
        quantity = _quantity(row.get("quantity"), f"{label}数量")
        price = _number(row.get("last_price"), f"{label}最新价", positive=True)
        value = _number(row.get("market_value"), f"{label}市值", minimum=Decimal(0))
        # 页面价格保留六位小数；容差只覆盖展示舍入，不放过金额级错误。
        _equal(value, quantity * price, f"{label}数量、最新价与市值", CENT + quantity * PRICE_TOLERANCE)
        position_total += value
        pnl = None if row.get("pnl_amount") is None else _number(row["pnl_amount"], f"{label}盈亏金额")
        pnl_pct = None if row.get("pnl_pct") is None else _number(row["pnl_pct"], f"{label}盈亏百分比")
        cost_amount = (
            None
            if row.get("cost_amount") is None
            else _number(row["cost_amount"], f"{label}持仓成本", positive=True)
        )
        cost_price = (
            None
            if row.get("cost_price") is None
            else _number(row["cost_price"], f"{label}成本价", positive=True)
        )
        # 单价是财务口径的锚点；总额仅按分展示，舍入差不能反向改变盈亏。
        total_cost = None
        if cost_price is not None:
            total_cost = quantity * cost_price
            if cost_amount is not None:
                _equal(
                    cost_amount,
                    total_cost,
                    f"{label}持仓成本与成本价",
                    CENT + quantity * PRICE_TOLERANCE,
                )
        elif cost_amount is not None:
            total_cost = cost_amount
        if total_cost is not None:
            if pnl is not None:
                _equal(pnl, value - total_cost, f"{label}成本与盈亏金额", CENT + quantity * PRICE_TOLERANCE)
            if pnl_pct is not None:
                ratio_tolerance = RATIO_TOLERANCE + quantity * PRICE_TOLERANCE / total_cost
                _equal(pnl_pct, value / total_cost - 1, f"{label}成本与盈亏百分比", ratio_tolerance)
    _equal(position_total, market_value, "持仓明细汇总与持仓市值")

    for index, row in enumerate(fills, start=1):
        label = f"成交第 {index} 项"
        if not isinstance(row, dict):
            raise RuntimeError(f"{label}格式无效")
        _code(row, label)
        fill_day = _day(row.get("date"), f"{label}日期")
        if not launch_date <= fill_day <= as_of:
            raise RuntimeError(f"{label}日期超出账户区间")
        if row.get("side") not in {"BUY", "SELL"}:
            raise RuntimeError(f"{label}方向无效")
        quantity = _quantity(row.get("quantity"), f"{label}数量")
        price = _number(row.get("price"), f"{label}价格", positive=True)
        amount = _number(row.get("amount"), f"{label}金额", positive=True)
        _number(row.get("commission"), f"{label}佣金", minimum=Decimal(0))
        _equal(amount, quantity * price, f"{label}数量、价格与金额", CENT + quantity * PRICE_TOLERANCE)
        if row.get("pnl") is not None:
            _number(row["pnl"], f"{label}已实现盈亏")
        intent = row.get("intent")
        if intent is not None:
            if intent not in {"REDUCE", "RESTORE"}:
                raise RuntimeError(f"{label}入账类型无效")
            if intent == "REDUCE" and row.get("side") != "SELL":
                raise RuntimeError(f"{label}减仓入账必须为卖出")
            if intent == "RESTORE" and row.get("side") != "BUY":
                raise RuntimeError(f"{label}加仓恢复入账必须为买入")

    series = performance.get("series")
    if not isinstance(series, list) or not series:
        raise RuntimeError("公开资产曲线不能为空")
    previous_day = ""
    peak = Decimal(0)
    for index, point in enumerate(series, start=1):
        label = f"公开资产曲线第 {index} 点"
        if not isinstance(point, dict):
            raise RuntimeError(f"{label}格式无效")
        day = _day(point.get("date"), f"{label}日期")
        if not launch_date <= day <= as_of or day <= previous_day:
            raise RuntimeError("公开资产曲线日期必须在账户区间内严格升序且不重复")
        previous_day = day
        value = _number(point.get("total_equity"), f"{label}总资产", positive=True)
        _number(point.get("benchmark_equity"), f"{label}基准资产", positive=True)
        drawdown = _number(point.get("drawdown"), f"{label}回撤", minimum=Decimal(-1))
        peak = max(peak, value)
        _equal(drawdown, value / peak - 1, f"{label}回撤", RATIO_TOLERANCE)
    if performance.get("period_start") != series[0]["date"]:
        raise RuntimeError("表现区间起点与资产曲线不一致")
    if performance.get("period_end") != series[-1]["date"] or series[-1]["date"] != as_of:
        raise RuntimeError("表现区间终点、资产曲线末日与账户日期不一致")
    _equal(Decimal(str(series[-1]["total_equity"])), total_equity, "资产曲线末点与账户总资产")
    plan = payload.get("next_instruction")
    if isinstance(plan, dict):
        review_date = plan.get("next_primary_review_date")
        if review_date is not None and _day(review_date, "下次定期复核日") <= as_of:
            raise RuntimeError("下次定期复核日必须晚于账户日期")
        validate_holding_reference(plan)
        if "legs" in plan:
            validate_reference_plan(plan, as_of)


def validate_holding_reference(plan: dict[str, Any]) -> None:
    holding_fields = (
        "holding_close",
        "holding_limit",
        "holding_status",
        "holding_comparison",
    )
    present = [field for field in holding_fields if field in plan]
    if not present:
        return
    if len(present) != len(holding_fields):
        raise RuntimeError("适用持仓边界字段必须同时提供")
    if plan.get("holding_comparison") != "strict_greater_than":
        raise RuntimeError("适用持仓拉伸边界必须使用严格大于判定")
    status = plan.get("holding_status")
    if status not in {"above", "equal", "below", "missing"}:
        raise RuntimeError("适用持仓拉伸状态无效")
    if status == "missing":
        if plan.get("holding_close") is not None or plan.get("holding_limit") is not None:
            raise RuntimeError("缺行情时不得提供拉伸边界数值")
        return
    close = _number(plan.get("holding_close"), "适用持仓前复权收盘", positive=True)
    limit = _number(plan.get("holding_limit"), "适用持仓拉伸边界", positive=True)
    if status == "above" and close <= limit:
        raise RuntimeError("适用持仓拉伸状态与收盘、边界不一致")
    if status == "below" and close >= limit:
        raise RuntimeError("适用持仓拉伸状态与收盘、边界不一致")
    if status == "equal" and abs(close - limit) > PRICE_TOLERANCE:
        raise RuntimeError("适用持仓拉伸状态与收盘、边界不一致")


def validate_holding_bars(payload: dict[str, Any], snapshot: dict[str, Any]) -> None:
    """Validate the standalone holding K-line payload against its snapshot."""
    if not isinstance(payload, dict):
        raise RuntimeError("持仓K线必须是 JSON object")
    assert_public_contract(payload, context="持仓K线")
    account = snapshot.get("account") if isinstance(snapshot, dict) else None
    positions = snapshot.get("positions") if isinstance(snapshot, dict) else None
    if not isinstance(account, dict) or not isinstance(positions, list):
        raise RuntimeError("持仓K线缺少对应快照")
    as_of = _day(payload.get("as_of"), "K线日期")
    if as_of != _day(account.get("as_of"), "账户日期"):
        raise RuntimeError("K线日期与账户日期不一致")
    if payload.get("price_basis") != "qfq":
        raise RuntimeError("K线复权口径必须为 qfq")
    if payload.get("window_days") != 60:
        raise RuntimeError("K线窗口必须为 60 个交易日")
    bars = payload.get("bars")
    if not isinstance(bars, list):
        raise RuntimeError("K线 bars 必须是数组")
    if not positions:
        if payload.get("code") is not None or payload.get("name") is not None or bars:
            raise RuntimeError("空仓时 K 线必须为空")
        return
    code = _code(payload, "K线")
    if code != positions[0].get("code"):
        raise RuntimeError("K线代码与持仓标的不一致")
    if not 1 <= len(bars) <= 60:
        raise RuntimeError("K线数量必须在 1..60")

    previous = ""
    ma_started = False
    for index, bar in enumerate(bars, start=1):
        label = f"K线第 {index} 根"
        if not isinstance(bar, dict):
            raise RuntimeError(f"{label}格式无效")
        day = _day(bar.get("date"), f"{label}日期")
        if day <= previous:
            raise RuntimeError("K线日期必须严格递增")
        previous = day
        open_price = _number(bar.get("open"), f"{label}开盘", positive=True)
        high = _number(bar.get("high"), f"{label}最高", positive=True)
        low = _number(bar.get("low"), f"{label}最低", positive=True)
        close = _number(bar.get("close"), f"{label}收盘", positive=True)
        if high < low or high < max(open_price, close) or low > min(open_price, close):
            raise RuntimeError(f"{label}OHLC 不合法")
        _number(bar.get("volume"), f"{label}成交量", minimum=Decimal(0))
        if "ma20" not in bar or "vol_ma20" not in bar:
            raise RuntimeError(f"{label}缺少均线字段")
        ma20 = bar.get("ma20")
        vol_ma20 = bar.get("vol_ma20")
        if (ma20 is None) != (vol_ma20 is None):
            raise RuntimeError(f"{label}双均线必须同时存在或同时为空")
        if ma20 is None:
            # 前复权历史不足 20 日时，前导均线允许为空；一旦开始则不得再缺失。
            if ma_started:
                raise RuntimeError(f"{label}均线不得在已开始后缺失")
            continue
        _number(ma20, f"{label}MA20", positive=True)
        _number(vol_ma20, f"{label}量能MA20", minimum=Decimal(0))
        ma_started = True

    if previous != as_of:
        raise RuntimeError("K线末日必须等于账户日期")
    if not ma_started and len(bars) >= 20:
        raise RuntimeError("K线均线缺失")


def validate_reference_plan(plan: dict[str, Any], as_of: str) -> None:
    if plan.get("basis") != "RAW_CLOSE_ESTIMATE" or plan.get("quantity") is not None:
        raise RuntimeError("模型计划必须标明收盘估算，不得冒充最终数量")
    action = plan.get("action")
    if action not in {"BUY", "SELL", "HOLD", "CASH", "REDUCE", "RESTORE"}:
        raise RuntimeError("模型计划动作无效")
    validate_holding_reference(plan)
    if _day(plan.get("signal_date"), "计划信号日") != as_of:
        raise RuntimeError("计划信号日与账户日期不一致")
    if _day(plan.get("execute_date"), "计划执行日") <= as_of:
        raise RuntimeError("计划执行日必须晚于信号日")
    _number(plan.get("estimated_cash_after"), "计划剩余现金", minimum=Decimal(0))
    if action == "BUY":
        _number(plan.get("buy_budget"), "买入预算", minimum=Decimal(0))
    elif action == "RESTORE":
        _number(plan.get("buy_budget"), "加仓预算", minimum=Decimal(0))
    elif action == "REDUCE":
        if plan.get("buy_budget") is not None:
            raise RuntimeError("REDUCE 计划不得给出买入预算")
    legs = plan.get("legs")
    if not isinstance(legs, list) or len(legs) > 2:
        raise RuntimeError("标准模型计划最多包含卖买两腿")
    if action in {"HOLD", "CASH"} and legs:
        raise RuntimeError("持有或空仓计划不得包含交易")
    seen = []
    for item in legs:
        if not isinstance(item, dict) or item.get("side") not in {"SELL", "BUY"}:
            raise RuntimeError("计划方向无效")
        _code(item, "计划")
        quantity = _quantity(item.get("quantity"), "计划数量")
        _number(item.get("reference_price"), "计划参考价", positive=True)
        price = _number(item.get("estimated_price"), "计划估算价", positive=True)
        amount = _number(item.get("estimated_amount"), "计划估算金额", positive=True)
        _number(item.get("estimated_commission"), "计划估算佣金", minimum=Decimal(0))
        _equal(amount, quantity * price, "计划数量、价格与金额")
        seen.append(item["side"])
    if seen not in ([], ["BUY"], ["SELL"], ["SELL", "BUY"]):
        raise RuntimeError("计划必须先卖后买且不得重复")
    if action == "REDUCE":
        _code(plan, "计划")
        if seen not in ([], ["SELL"]) or (seen and legs[0]["code"] != plan.get("code")):
            raise RuntimeError("REDUCE 计划只能卖出本标的")
        return
    if action == "RESTORE":
        _code(plan, "计划")
        if seen not in ([], ["BUY"]) or (seen and legs[-1]["code"] != plan.get("code")):
            raise RuntimeError("RESTORE 计划只能买入本标的")
        if seen:
            _equal(
                Decimal(str(plan["buy_budget"])),
                Decimal(str(legs[-1]["estimated_amount"])) + Decimal(str(legs[-1]["estimated_commission"])) + Decimal(str(plan["estimated_cash_after"])),
                "加仓预算与预计支出、剩余现金", CENT * 2,
            )
        else:
            _equal(
                Decimal(str(plan["buy_budget"])),
                Decimal(str(plan["estimated_cash_after"])),
                "加仓预算与剩余现金", CENT * 2,
            )
        return
    if "BUY" in seen and (action != "BUY" or legs[-1]["code"] != plan.get("code")):
        raise RuntimeError("计划买入标的与动作不一致")
    if "BUY" in seen:
        _equal(
            Decimal(str(plan["buy_budget"])),
            Decimal(str(legs[-1]["estimated_amount"])) + Decimal(str(legs[-1]["estimated_commission"])) + Decimal(str(plan["estimated_cash_after"])),
            "买入预算与预计支出、剩余现金", CENT * 2,
        )


def _cutoff(as_of: str, launch_date: str) -> str:
    return max(launch_date, (date.fromisoformat(as_of) - timedelta(days=365)).isoformat())


_DISPLAY_ONLY_POSITION_FIELDS = ("cost_amount",)
_DISPLAY_ONLY_FILL_FIELDS = ("intent",)
_DISPLAY_ONLY_PLAN_FIELDS = (
    "holding_close",
    "holding_limit",
    "holding_status",
    "holding_comparison",
)


def snapshot_without_display_only_fields(snapshot: dict[str, Any]) -> dict[str, Any]:
    """Clone a snapshot without optional display additions for idempotence checks."""
    value = json.loads(json.dumps(snapshot, ensure_ascii=False, allow_nan=False))
    for row in value.get("positions") or []:
        if isinstance(row, dict):
            for field in _DISPLAY_ONLY_POSITION_FIELDS:
                row.pop(field, None)
    for row in value.get("fills") or []:
        if isinstance(row, dict):
            for field in _DISPLAY_ONLY_FILL_FIELDS:
                row.pop(field, None)
    plan = value.get("next_instruction")
    if isinstance(plan, dict):
        for field in _DISPLAY_ONLY_PLAN_FIELDS:
            plan.pop(field, None)
    return value


def _fill_financial_key(fill: dict[str, Any]) -> str:
    value = {key: item for key, item in fill.items() if key != "intent"}
    return json.dumps(value, ensure_ascii=False, sort_keys=True, allow_nan=False)


def _fill_label_key(fill: dict[str, Any]) -> str:
    return json.dumps(fill, ensure_ascii=False, sort_keys=True, allow_nan=False)


def _assert_unchanged(previous: dict[str, Any], current: dict[str, Any], launch_date: str) -> None:
    last_day = previous["account"]["as_of"]
    cutoff = max(_cutoff(last_day, launch_date), _cutoff(current["account"]["as_of"], launch_date))

    def fills(row: dict[str, Any]) -> list[dict[str, Any]]:
        return [
            fill for fill in row["fills"]
            if cutoff <= fill["date"] <= last_day
        ]

    previous_fills = fills(previous)
    current_fills = fills(current)
    # 同日可有多笔相同成交，保留重数；不能用 set 掩盖成交丢失或重复。
    if Counter(map(_fill_financial_key, previous_fills)) != Counter(
        map(_fill_financial_key, current_fills)
    ):
        raise RuntimeError("已发布历史成交发生变化，停止发布；请核实复权或公司行动并显式更正")
    # 已发布标签不能删除或改写；旧版本未带标签的同笔成交允许在后续快照补标签。
    published_labels = Counter(
        _fill_label_key(fill) for fill in previous_fills if "intent" in fill
    )
    current_labels = Counter(
        _fill_label_key(fill) for fill in current_fills if "intent" in fill
    )
    if published_labels - current_labels:
        raise RuntimeError("已发布历史成交发生变化，停止发布；请核实复权或公司行动并显式更正")
    old_points = [point for point in previous["performance"]["series"] if cutoff <= point["date"] <= last_day]
    new_points = [point for point in current["performance"]["series"] if cutoff <= point["date"] <= last_day]
    # 滚动窗口重算回撤是合法变化，历史日期的资产和基准价格不能跟着改变。
    fields = ("date", "total_equity", "benchmark_equity")
    if [[point[key] for key in fields] for point in old_points] != [[point[key] for key in fields] for point in new_points]:
        raise RuntimeError("已发布历史资产曲线发生变化，停止发布；请核实行情修订并显式更正")


def validate_snapshot_history(
    rows: list[dict[str, Any]], *, launch_date: str = LAUNCH_DATE,
) -> None:
    """Validate every row, its ordering, and overlapping immutable financial facts."""
    if not rows:
        raise RuntimeError("公开快照尚未生成")
    previous: dict[str, Any] | None = None
    for index, row in enumerate(rows, start=1):
        assert_public_contract(row, context=f"公开快照第 {index} 行")
        try:
            validate_forward_only_snapshot(row, launch_date)
        except (RuntimeError, ValueError) as exc:
            raise RuntimeError(f"公开快照第 {index} 行未通过上线日校验: {exc}") from exc
        validate_public_payload(row, launch_date=launch_date)
        if previous is not None:
            if row["account"]["as_of"] <= previous["account"]["as_of"]:
                raise RuntimeError("公开快照日期必须升序且不得重复")
            _assert_unchanged(previous, row, launch_date)
        previous = row
