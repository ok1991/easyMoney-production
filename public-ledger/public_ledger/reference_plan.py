"""Small, cash-constrained estimate for the standard model, not a live order.

REDUCE/RESTORE 与 core/engine.py 使用同一套整手、现金和费用口径：
目标股数 = floor(目标权重 × 期初权益 / (原始收盘价 × (1 + 滑点)) / 手数) × 手数。
期初权益含应收红利，但加仓预算只使用可用现金，不提前花掉未到账红利。
"""

from decimal import Decimal, ROUND_FLOOR, ROUND_HALF_UP


def _money(value):
    return float(Decimal(str(value)).quantize(Decimal("0.01"), rounding=ROUND_HALF_UP))


def _lot_floor(value: Decimal, lot: int) -> int:
    return int(value.to_integral_value(rounding=ROUND_FLOOR)) * lot


def build_reference_plan(
    instruction, positions, cash, closes, names, costs, *,
    target_weight=None, receivables=0.0,
):
    action = instruction["action"]
    code = instruction.get("code")
    target = code if action in {"BUY", "HOLD"} else None
    available = Decimal(str(cash))
    rate = Decimal(str(costs["commission_pct"]))
    minimum = Decimal(str(costs.get("min_commission", 0)))
    slip = Decimal(str(costs.get("slippage_pct", 0)))
    lot = int(costs["lot_size"])
    legs = []

    def price_of(item_code):
        price = Decimal(str(closes[item_code]))
        if not price.is_finite() or price <= 0:
            raise ValueError("计划缺少有效原始收盘价")
        return price

    def leg(side, code, quantity):
        price = price_of(code)
        execution_price = price * (1 + slip if side == "BUY" else 1 - slip)
        amount = quantity * execution_price
        fee = max(minimum, amount * rate)
        return {
            "side": side, "code": code, "name": names.get(code, ""),
            "quantity": quantity, "reference_price": float(price),
            "estimated_price": float(execution_price),
            "estimated_amount": _money(amount), "estimated_commission": _money(fee),
        }, amount, fee

    if action in {"REDUCE", "RESTORE"}:
        held_quantity = sum(
            int(position["quantity"]) for position in positions
            if str(position["code"]) == str(code)
        )
        opening_equity = available + Decimal(str(receivables))
        for position in positions:
            opening_equity += int(position["quantity"]) * price_of(position["code"])

    if action == "REDUCE":
        if code is None or target_weight is None:
            raise ValueError("REDUCE 需要目标代码和目标权重")
        if held_quantity <= 0:
            raise ValueError("REDUCE 需要实际持仓")
        desired = _lot_floor(
            Decimal(str(target_weight)) * opening_equity / (price_of(code) * (1 + slip)) / lot,
            lot,
        )
        sell_quantity = max(0, held_quantity - desired)
        if sell_quantity:
            item, amount, fee = leg("SELL", code, sell_quantity)
            legs.append(item)
            available += amount - fee
        return {
            **instruction, "quantity": None, "status": "PENDING",
            "basis": "RAW_CLOSE_ESTIMATE", "buy_budget": None,
            "estimated_cash_after": _money(available), "legs": legs,
        }

    if action == "RESTORE":
        if code is None or target_weight is None:
            raise ValueError("RESTORE 需要目标代码和目标权重")
        if held_quantity <= 0:
            raise ValueError("RESTORE 需要实际持仓")
        unit = price_of(code) * (1 + slip)
        desired = min(
            _lot_floor(Decimal(str(target_weight)) * opening_equity / unit / lot, lot),
            _lot_floor(opening_equity / unit / lot, lot),
        )
        diff = max(0, desired - held_quantity)
        unit_cost = unit * lot
        affordable = max(
            0,
            min(
                int((available - minimum) // unit_cost),
                int(available // (unit_cost * (1 + rate))),
            ),
        )
        buy_quantity = min(_lot_floor(Decimal(diff) / lot, lot), affordable * lot)
        budget = available
        if buy_quantity:
            item, amount, fee = leg("BUY", code, buy_quantity)
            legs.append(item)
            available -= amount + fee
        return {
            **instruction, "quantity": None, "status": "PENDING",
            "basis": "RAW_CLOSE_ESTIMATE", "buy_budget": _money(budget),
            "estimated_cash_after": _money(available), "legs": legs,
        }

    for position in positions:
        code = position["code"]
        if code == target and instruction["action"] == "HOLD":
            continue
        item, amount, fee = leg("SELL", code, position["quantity"])
        legs.append(item)
        available += amount - fee
    budget = max(Decimal(0), available)
    if target and action == "BUY":
        unit = Decimal(str(closes[target])) * (1 + slip) * lot
        if not unit.is_finite() or unit <= 0:
            raise ValueError("计划买入价无效")
        quantity = max(0, min(int((available - minimum) // unit), int(available // (unit * (1 + rate))))) * lot
        if quantity:
            item, amount, fee = leg("BUY", target, quantity)
            legs.append(item)
            available -= amount + fee
    return {
        **instruction, "quantity": None, "status": "PENDING",
        "basis": "RAW_CLOSE_ESTIMATE", "buy_budget": _money(budget) if action == "BUY" else None,
        "estimated_cash_after": _money(available), "legs": legs,
    }
