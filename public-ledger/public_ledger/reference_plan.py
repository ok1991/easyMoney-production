"""Small, cash-constrained estimate for the standard model, not a live order."""

from decimal import Decimal, ROUND_HALF_UP


def _money(value):
    return float(Decimal(str(value)).quantize(Decimal("0.01"), rounding=ROUND_HALF_UP))


def build_reference_plan(instruction, positions, cash, closes, names, costs):
    target = instruction["code"] if instruction["action"] in {"BUY", "HOLD"} else None
    available = Decimal(str(cash))
    rate = Decimal(str(costs["commission_pct"]))
    minimum = Decimal(str(costs.get("min_commission", 0)))
    slip = Decimal(str(costs.get("slippage_pct", 0)))
    lot = int(costs["lot_size"])
    legs = []

    def leg(side, code, quantity):
        price = Decimal(str(closes[code]))
        if not price.is_finite() or price <= 0:
            raise ValueError("计划缺少有效原始收盘价")
        execution_price = price * (1 + slip if side == "BUY" else 1 - slip)
        amount = quantity * execution_price
        fee = max(minimum, amount * rate)
        return {
            "side": side, "code": code, "name": names.get(code, ""),
            "quantity": quantity, "reference_price": float(price),
            "estimated_price": float(execution_price),
            "estimated_amount": _money(amount), "estimated_commission": _money(fee),
        }, amount, fee

    for position in positions:
        code = position["code"]
        if code == target and instruction["action"] == "HOLD":
            continue
        item, amount, fee = leg("SELL", code, position["quantity"])
        legs.append(item)
        available += amount - fee
    budget = max(Decimal(0), available)
    if target and instruction["action"] == "BUY":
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
        "basis": "RAW_CLOSE_ESTIMATE", "buy_budget": _money(budget) if instruction["action"] == "BUY" else None,
        "estimated_cash_after": _money(available), "legs": legs,
    }
