"""从 Strategy4 数据库生成独立 index.html，不经 LLM 改数字。"""

from __future__ import annotations

import html
import math
from pathlib import Path
from typing import Any

from config import display_names


ROOT = Path(__file__).resolve().parent
INDEX = ROOT / "index.html"

ACTION_TEXT = {
    "BUY": "买入",
    "SELL": "卖出",
    "HOLD": "持有",
    "CASH": "空仓",
    "REDUCE": "减仓",
    "RESTORE": "恢复",
}

EXPLICIT_FILL_REASON_TEXT = {
    "ma20_break": "MA20 退出",
    "third_ma20_break": "601988兜底退出",
    "third_tail_stop": "601988尾部退出",
    "profit_trail": "2号止盈退出",
    "close_entry": "收盘重入",
}


def _esc(value: Any) -> str:
    if value is None or value == "":
        return "—"
    return html.escape(str(value))


def _pct(value: Any) -> str:
    if value is None:
        return "—"
    return f"{float(value) * 100:.2f}%"


def _num(value: Any, digits: int = 4) -> str:
    if value is None:
        return "—"
    return f"{float(value):.{digits}f}"


def _price_text(value: Any, *, positive_only: bool = False) -> str | None:
    """价格四舍五入到最多 3 位小数并去掉末尾零；缺值或非法值返回 None。"""
    if value is None:
        return None
    try:
        price = float(value)
    except (TypeError, ValueError):
        return None
    if not math.isfinite(price) or (positive_only and price <= 0):
        return None
    return f"{price:.3f}".rstrip("0").rstrip(".")


def _money(value: Any) -> str:
    if value is None:
        return "—"
    return f"{float(value):,.2f}"


def _signed_money(value: Any) -> str:
    if value is None:
        return "—"
    number = float(value)
    sign = "+" if number > 0 else ""
    return f"{sign}{number:,.2f}"


def _signed_pct(value: Any) -> str:
    if value is None:
        return "—"
    number = float(value) * 100
    sign = "+" if number > 0 else ""
    return f"{sign}{number:.2f}%"


def _tone(value: Any) -> str:
    if value is None:
        return "flat"
    number = float(value)
    if number > 0:
        return "up"
    if number < 0:
        return "down"
    return "flat"


def _names(snapshot: dict[str, Any]) -> dict[str, str]:
    names = dict(display_names())
    for row in snapshot.get("candidates") or []:
        code, name = row.get("code"), row.get("name")
        if code and name:
            names[str(code)] = str(name)
    return names


def _label(code: Any, names: dict[str, str]) -> str:
    if code is None or code == "":
        return "—"
    text = str(code)
    name = names.get(text)
    return f"{text} {name}" if name else text


def _point_value(row: Any, index: int) -> Any:
    return row[index] if len(row) > index else None


def _polyline(values: list[float | None], *, lo: float, span: float) -> str:
    coords = []
    for index, value in enumerate(values):
        if value is None:
            continue
        x = 20 + index / max(len(values) - 1, 1) * 760
        y = 160 - (float(value) - lo) / span * 130
        coords.append(f"{x:.1f},{y:.1f}")
    return " ".join(coords)


def _equity_chart(points: list[tuple]) -> str:
    if not points:
        return "<p>暂无账户权益</p>"
    candidate = [float(row[1]) for row in points]
    benchmark = [float(row[4]) for row in points if len(row) > 4]
    plotted = candidate + benchmark
    lo, hi = min(plotted), max(plotted)
    span = hi - lo if hi > lo else 1.0
    lines = [
        "<svg viewBox='0 0 800 195'>",
        "<line x1='20' y1='160' x2='780' y2='160' stroke='#d7d0c4'/>",
        f"<polyline fill='none' stroke='#1f6b3a' stroke-width='2.5' points='{_polyline(candidate, lo=lo, span=span)}' />",
    ]
    if benchmark:
        lines.append(
            f"<polyline fill='none' stroke='#20618a' stroke-width='1.8' points='{_polyline(benchmark, lo=lo, span=span)}' />"
        )
    year_labels: list[tuple[float, str]] = []
    seen_years: set[str] = set()
    for index, row in enumerate(points):
        year = str(row[0])[:4]
        if year not in seen_years:
            seen_years.add(year)
            year_labels.append((20 + index / max(len(points) - 1, 1) * 760, year))
    for x, label in year_labels:
        lines.append(
            f"<text x='{x:.1f}' y='180' text-anchor='middle' fill='#6a6458' font-size='11'>{label}</text>"
        )
    lines.append("</svg>")
    legend = (
        "<div class='legend'>"
        "<span><i class='swatch strategy'></i>Strategy4 总资金</span>"
        "<span><i class='swatch benchmark'></i>沪深300</span>"
        "</div>"
    )
    return legend + "".join(lines)


def _next_action(action: str, code: Any, weight: Any, names: dict[str, str]) -> str:
    label = _label(code, names)
    if action == "CASH":
        return "继续空仓"
    if action == "BUY":
        return f"开盘买入 {label} · 目标权重 {_pct(weight)}"
    if action == "SELL":
        return f"开盘卖出 {label} · 清仓"
    if action == "REDUCE":
        return f"开盘减仓 {label} · 目标权重 {_pct(weight)}"
    if action == "RESTORE":
        return f"开盘恢复 {label} · 目标权重 {_pct(weight)}"
    return f"继续持有 {label} · 目标权重 {_pct(weight)}"


def _fill_reason(row: dict[str, Any], evaluations_by_date: dict[str, dict[str, Any]]) -> str:
    trade_reason = str(row.get("trade_reason") or "")
    reason = str(row.get("reason") or "")
    for raw_reason in (trade_reason, reason):
        if raw_reason in EXPLICIT_FILL_REASON_TEXT:
            return EXPLICIT_FILL_REASON_TEXT[raw_reason]
    primary_reason = trade_reason or reason
    if primary_reason != "rebalance":
        return primary_reason or "-"

    evaluation = evaluations_by_date.get(str(row.get("date"))) or {}
    action = str(evaluation.get("action") or "")
    held = str(evaluation.get("held") or "")
    target = str(evaluation.get("target_code") or "")
    code = str(row.get("code") or "")
    side = str(row.get("side") or "")
    if action == "REDUCE" and side == "sell" and code == held:
        return "过热减仓"
    if action == "RESTORE" and side == "buy" and code == held:
        return "恢复原权重"
    if action == "SWITCH":
        if side == "buy" and code == target:
            return "换仓买入"
        if side == "sell" and code == held:
            return "换仓卖出"
    if action == "BUY" and side == "buy" and code == target:
        return "建仓买入"
    if action == "EXIT" and side == "sell" and code == held:
        return "目标清仓"
    return "调仓买入" if side == "buy" else "调仓卖出"


def _build_rounds(
    fills_detail: list[dict[str, Any]],
) -> tuple[list[dict[str, Any] | None], dict[str, dict[str, Any]]]:
    """按 date,id 升序把实际成交归集为持仓轮次。

    买入在没有未结轮次时开新轮；卖出把实持股数减到零时结算该轮。
    返回的标注与 fills_detail 原顺序一一对应，页面仍按成交倒序渲染。
    """
    annotations: list[dict[str, Any] | None] = [None] * len(fills_detail)
    open_rounds: dict[str, dict[str, Any]] = {}
    ordered = sorted(
        enumerate(fills_detail),
        key=lambda item: (
            str(item[1].get("date") or ""),
            int(item[1].get("id") or 0),
        ),
    )
    for index, row in ordered:
        code = str(row.get("code") or "")
        side = str(row.get("side") or "")
        shares = int(row.get("shares") or 0)
        amount = float(row.get("amount") or 0.0)
        commission = float(row.get("commission") or 0.0)
        if side == "buy":
            rnd = open_rounds.get(code)
            if rnd is None:
                rnd = {
                    "code": code,
                    "start_date": str(row.get("date") or ""),
                    "first_price": float(row.get("price") or 0.0),
                    "first_investment": amount + commission,
                    "net_investment": 0.0,
                    "shares": 0,
                    "status": "open",
                    "close_date": None,
                    "pre_close_cost": None,
                    "pre_close_cost_price": None,
                    "round_pnl": None,
                    "round_return": None,
                    "broken": False,
                }
                open_rounds[code] = rnd
                annotations[index] = {"role": "open", "round": rnd}
            else:
                annotations[index] = {"role": "adjust", "round": rnd}
            rnd["net_investment"] += amount + commission
            rnd["shares"] += shares
            continue

        if side != "sell":
            annotations[index] = {"role": "invalid", "round": None}
            continue

        rnd = open_rounds.get(code)
        if rnd is None:
            # 无建仓买入的卖出无法归轮，显式标异常，不猜测成本。
            annotations[index] = {"role": "orphan", "round": None}
            continue
        pre_close_cost = rnd["net_investment"]
        pre_close_cost_price = (
            pre_close_cost / rnd["shares"] if rnd["shares"] else None
        )
        rnd["net_investment"] -= amount - commission
        rnd["shares"] -= shares
        if rnd["shares"] < 0:
            rnd["broken"] = True
        if rnd["shares"] == 0:
            rnd["status"] = "closed"
            rnd["close_date"] = str(row.get("date") or "")
            rnd["pre_close_cost"] = pre_close_cost
            rnd["pre_close_cost_price"] = pre_close_cost_price
            rnd["round_pnl"] = -rnd["net_investment"]
            first_investment = rnd["first_investment"]
            rnd["round_return"] = (
                rnd["round_pnl"] / first_investment
                if first_investment > 0
                else None
            )
            annotations[index] = {"role": "close", "round": rnd}
            del open_rounds[code]
        else:
            annotations[index] = {
                "role": "broken" if rnd["broken"] else "adjust",
                "round": rnd,
            }
    return annotations, open_rounds


def _position_metrics(
    open_rounds: dict[str, dict[str, Any]],
    code: Any,
    current_shares: Any,
    close: Any,
) -> tuple[dict[str, Any] | None, str]:
    shares = int(current_shares or 0)
    if shares <= 0:
        return None, "当前空仓"
    if not code:
        return None, "缺当前持仓代码，数据不足"
    if close is None:
        return None, "缺当期有效收盘，估值不足"
    rnd = open_rounds.get(str(code))
    if rnd is None:
        return None, "缺当前持仓轮次，数据不足"
    if rnd["broken"]:
        return None, "账本轮次异常，数据不足"
    if rnd["shares"] != shares:
        return None, "账本净股数与指令实持不一致"
    if rnd["first_investment"] <= 0:
        return None, "缺建仓投入，数据不足"
    market_value = shares * float(close)
    pnl = market_value - rnd["net_investment"]
    return {
        "pnl": pnl,
        "return": pnl / rnd["first_investment"],
        "cost": rnd["net_investment"],
        "cost_price": rnd["net_investment"] / shares,
        "market_value": market_value,
        "start_date": rnd["start_date"],
    }, ""


def _round_cost_text(annotation: dict[str, Any] | None) -> str:
    if annotation is None:
        return "—"
    role = annotation["role"]
    rnd = annotation["round"]
    if role in ("orphan", "invalid"):
        return "账本异常"
    if rnd is None:
        return "—"
    if rnd["broken"]:
        return "账本异常"
    if role not in ("open", "close"):
        return "—"
    if rnd["status"] == "closed":
        price = rnd["pre_close_cost_price"]
        if price is None:
            return "—"
        return f"清仓前 {_num(price, 3)}<span>{_esc(rnd['close_date'])}</span>"
    if rnd["shares"] <= 0:
        return "—"
    return f"当前 {_num(rnd['net_investment'] / rnd['shares'], 3)}"


def _round_result_cells(
    annotation: dict[str, Any] | None,
) -> tuple[str, str, str, str]:
    if annotation is None or annotation["role"] != "close" or annotation["round"] is None:
        return "—", "—", "flat", "flat"
    rnd = annotation["round"]
    return (
        _signed_pct(rnd["round_return"]),
        _signed_money(rnd["round_pnl"]),
        _tone(rnd["round_return"]),
        _tone(rnd["round_pnl"]),
    )


def _guard_state_label(guard: dict[str, Any]) -> str:
    """保护标签只接受 (0,1) 内的层系数；未成交恢复日不能显示 100%仓。"""
    if guard.get("state") != "reduced":
        return "正常 · 原权重"
    for key in ("current_target_weight", "reduce_factor"):
        value = guard.get(key)
        if isinstance(value, bool) or not isinstance(value, (int, float)):
            continue
        number = float(value)
        if math.isfinite(number) and 0.0 < number < 1.0:
            return f"保护中 · {number:.0%}仓"
    return "保护中 · 减仓"


def render_html(snapshot: dict[str, Any]) -> str:
    run = snapshot["run"]
    ins = snapshot["instruction"]
    guard = ins.get("guard") or {}
    action = str(ins.get("action") or "CASH")
    action_cn = ACTION_TEXT.get(action, action)
    names = _names(snapshot)
    held = ins.get("held")
    code = ins.get("code")
    target_weight = ins.get("target_weight", ins.get("weight"))
    official = "正式收盘" if run.get("official") else "非正式"
    next_session = ins.get("next_session")
    guard_state = _guard_state_label(guard)
    next_action = _next_action(action, code, target_weight, names)
    reason_text = str(ins.get("reason") or "")
    if action == "HOLD" and str(guard.get("reason") or "") == "not_stretched":
        boundary_price = _price_text(guard.get("threshold"), positive_only=True)
        if boundary_price is not None:
            boundary_note = f"边界价 {boundary_price} 元"
            reason_text = f"{reason_text} · {boundary_note}" if reason_text else boundary_note
    position = _label(held, names) if held else "现金"
    current_shares = ins.get("current_shares")
    current_weight = ins.get("current_weight_actual")
    equity_points = list(snapshot.get("equity") or [])
    last_equity = _point_value(equity_points[-1], 1) if equity_points else None
    last_benchmark = _point_value(equity_points[-1], 4) if equity_points else None
    first_equity = _point_value(equity_points[0], 1) if equity_points else None
    first_benchmark = _point_value(equity_points[0], 4) if equity_points else None
    peak_equity = max((float(row[1]) for row in equity_points), default=None)
    drawdown = (
        None
        if peak_equity in (None, 0) or last_equity is None
        else float(last_equity) / float(peak_equity) - 1
    )
    total_pnl = None if last_equity is None or first_equity is None else float(last_equity) - float(first_equity)
    total_ret = None if last_equity is None or not first_equity else float(last_equity) / float(first_equity) - 1
    benchmark_ret = (
        None
        if last_benchmark is None or not first_benchmark
        else float(last_benchmark) / float(first_benchmark) - 1
    )
    evaluations_by_date = {
        str(row.get("date")): row
        for row in snapshot.get("guard_evaluations") or []
        if row.get("date")
    }
    # 顺序由 db.load_latest 按 date DESC, id DESC 给出；同日保留账本写入倒序。
    fill_details = list(snapshot.get("fills_detail") or [])
    commission_sum = sum(float(row.get("commission") or 0.0) for row in fill_details)
    sell_count = sum(1 for row in fill_details if str(row.get("side")) == "sell")
    round_annotations, open_rounds = _build_rounds(fill_details)
    position_metrics, position_note = _position_metrics(
        open_rounds,
        held,
        current_shares,
        guard.get("close"),
    )
    if position_metrics is None:
        position_value = "—"
        position_hint = position_note
        position_tone = "flat"
    else:
        position_value = _signed_money(position_metrics["pnl"])
        cost_price_text = _price_text(position_metrics["cost_price"]) or "—"
        position_hint = (
            f"{_signed_pct(position_metrics['return'])} · "
            f"实际成本价 {cost_price_text} · "
            f"起算 {position_metrics['start_date']}"
        )
        position_tone = _tone(position_metrics["pnl"])
    unfilled_actions = list(snapshot.get("unfilled_actions") or [])
    unfilled_actions.sort(
        key=lambda row: (
            str(row.get("date")),
            str(row.get("code")),
            str(row.get("side")),
            str(row.get("kind")),
        )
    )

    fill_rows = []
    for index, row in enumerate(fill_details):
        side_cn = "买入" if str(row.get("side")) == "buy" else "卖出"
        annotation = round_annotations[index]
        round_return, round_pnl, return_tone, pnl_tone = _round_result_cells(annotation)
        fill_rows.append(
            "<tr>"
            f"<td>{_esc(_label(row.get('code'), names))}</td>"
            f"<td>{side_cn} <b>{_esc(row.get('date'))}</b><span>{_num(row.get('price'), 3)}</span></td>"
            f"<td>{_esc(row.get('shares'))}</td>"
            f"<td>{_money(row.get('amount'))}</td>"
            f"<td>{_money(row.get('commission'))}</td>"
            f"<td>{_round_cost_text(annotation)}</td>"
            f"<td class='{return_tone}'>{round_return}</td>"
            f"<td class='{pnl_tone}'>{round_pnl}</td>"
            f"<td>{_esc(_fill_reason(row, evaluations_by_date))}</td>"
            "</tr>"
        )

    unfilled_rows = []
    for row in unfilled_actions:
        side_cn = "买入" if str(row.get("side")) == "buy" else "卖出"
        kind_cn = "原退出" if str(row.get("kind")) == "exit" else "调仓/保护"
        reason = str(row.get("reason") or "")
        reason_cn = {
            "rebalance": "目标变化/保护",
            "close_entry": "收盘重入",
            "ma20_break": "原MA20退出",
            "third_ma20_break": "601988兜底退出",
            "third_tail_stop": "601988尾部退出",
            "profit_trail": "2号止盈退出",
        }.get(reason, reason or "-")
        blocked_cn = "缺开盘价/停牌" if row.get("blocked_by") == "missing_price" else str(row.get("blocked_by") or "-")
        status_cn = {
            "continued": "已续办",
            "canceled": "已取消",
            "open": "待续办",
        }.get(str(row.get("status") or ""), "待确认")
        unfilled_rows.append(
            "<tr>"
            f"<td>{_esc(row.get('date'))}</td>"
            f"<td>{_esc(_label(row.get('code'), names))}</td>"
            f"<td>{side_cn}</td>"
            f"<td>{kind_cn}</td>"
            f"<td>{_pct(row.get('target_weight'))}</td>"
            f"<td>{_esc(row.get('current_shares'))}</td>"
            f"<td>{blocked_cn}</td>"
            f"<td>{status_cn}</td>"
            f"<td>{_esc(reason_cn)}</td>"
            "</tr>"
        )

    chart = _equity_chart(equity_points)
    chart_note = (
        f"累计 {_signed_money(total_pnl)} · 最高 {_money(peak_equity)} · 回撤 {_signed_pct(drawdown)}"
    )
    if benchmark_ret is not None:
        chart_note += f" · 沪深300 {_signed_pct(benchmark_ret)}"
    unfilled_section = ""
    if unfilled_rows:
        unfilled_section = (
            "<div class=\"section-head\"><h2>未成交/续办</h2>"
            "<p>缺价未成交不补记；下一可成交日按同一动作续办，不因价格漂移每日重配</p></div>"
            "<div class=\"scroll\"><table>"
            "<thead><tr><th>日期</th><th>标的</th><th>方向</th><th>类型</th>"
            "<th>目标权重</th><th>当时持仓</th><th>阻塞</th><th>状态</th><th>原因</th></tr></thead>"
            f"<tbody>{''.join(unfilled_rows)}</tbody>"
            "</table></div>"
        )
    return f"""<!DOCTYPE html>
<html lang="zh-CN">
<head>
  <meta charset="utf-8">
  <meta name="viewport" content="width=device-width, initial-scale=1">
  <title>Strategy4 · 持有期拉伸保护</title>
  <style>
    :root {{ --ink:#182016; --paper:#f2f5ef; --card:#fbfdf9; --line:#cfd8c8; --buy:#166a45; --sell:#a1362f; --hold:#20618a; --cash:#5a6358; --up:#b3261e; --down:#146c43; --accent:#0f6f59; }}
    * {{ box-sizing:border-box; }}
    body {{ margin:0; font:16px/1.45 "Segoe UI", "PingFang SC", sans-serif; color:var(--ink); background:radial-gradient(circle at 15% 0%, #dcead8 0, transparent 28%), linear-gradient(150deg,#f6f8f2,#e8efe3 65%,#f2f5ef); }}
    main {{ max-width:1180px; margin:0 auto; padding:20px 16px 56px; }}
    h2 {{ margin:28px 0 10px; font-size:18px; font-weight:650; }}
    .brand {{ margin:0 0 8px; font-size:13px; color:#6a6458; }}
    .kicker {{ display:flex; flex-wrap:wrap; gap:8px; margin-bottom:12px; color:#6a6458; font-size:13px; }}
    .badge {{ border:1px solid var(--line); background:var(--card); border-radius:4px; padding:2px 8px; }}
    .board, .stats {{ display:grid; gap:12px; }}
    .board {{ grid-template-columns:1fr 1fr; }}
    .stats {{ grid-template-columns:repeat(4,minmax(0,1fr)); margin-top:12px; }}
    .panel, .stat {{ border:1px solid var(--line); background:rgba(251,253,249,.95); box-shadow:0 6px 18px rgba(24,32,22,.05); border-radius:8px; }}
    .panel {{ min-height:132px; padding:16px; }}
    .panel.primary {{ border-color:#a9c3af; box-shadow:0 10px 24px rgba(15,111,89,.12); }}
    .panel.primary .label {{ color:var(--accent); }}
    .stat {{ min-height:78px; padding:12px; }}
    .label {{ margin-bottom:6px; color:#6a6458; font-size:12px; }}
    .value {{ margin:0; font-size:30px; font-weight:750; line-height:1.15; overflow-wrap:anywhere; }}
    .hint, .note {{ margin:6px 0 0; color:#4a463e; }}
    .section-head {{ display:flex; justify-content:space-between; gap:12px; align-items:baseline; }}
    .section-head p {{ margin:0; color:#6a6458; font-size:13px; }}
    .scroll {{ overflow-x:auto; border:1px solid var(--line); background:var(--card); }}
    table {{ width:100%; min-width:1080px; border-collapse:collapse; }}
    .trade-table td b, .trade-table td span {{ line-height:1.25; }}
    th, td {{ padding:8px 10px; border-bottom:1px solid var(--line); text-align:left; font-size:14px; }}
    th {{ color:#6a6458; font-size:12px; font-weight:650; }}
    td b, td span {{ display:block; }}
    td span {{ color:#6a6458; font-size:12px; }}
    .action.BUY {{ color:var(--buy); }}
    .action.SELL {{ color:var(--sell); }}
    .action.HOLD {{ color:var(--hold); }}
    .action.CASH {{ color:var(--cash); }}
    .action.REDUCE {{ color:var(--sell); }}
    .action.RESTORE {{ color:var(--buy); }}
    .up {{ color:var(--up); }}
    .down {{ color:var(--down); }}
    .flat {{ color:var(--cash); }}
    svg {{ width:100%; height:210px; border:1px solid var(--line); background:rgba(255,255,255,.92); border-radius:8px; }}
    .chart-note {{ margin-bottom:0; }}
    .legend {{ display:flex; gap:14px; margin:0 0 8px; color:#6a6458; font-size:12px; }}
    .legend span {{ display:inline-flex; align-items:center; gap:6px; }}
    .swatch {{ width:16px; height:2px; }}
    .swatch.strategy {{ background:#1f6b3a; }}
    .swatch.benchmark {{ background:#20618a; }}
    @media (max-width:960px) {{ .stats {{ grid-template-columns:repeat(2,minmax(0,1fr)); }} }}
    @media (max-width:760px) {{ .value {{ font-size:24px; }} }}
    @media (max-width:480px) {{
      .board, .stats {{ grid-template-columns:minmax(0,1fr); }}
      .section-head {{ display:block; margin-bottom:8px; }}
    }}
  </style>
</head>
<body>
  <main>
    <p class="brand">Strategy4 · 独立执行端 · 持有期拉伸保护</p>
    <div class="kicker">
      <span>{_esc(run.get("data_asof"))} 收盘</span>
      <span class="badge">{_esc(official)}</span>
      <span class="badge">下一开盘 {_esc(next_session)}</span>
      <span class="badge">{_esc(guard_state)}</span>
      <span class="badge">模型回放，不是实盘/前向</span>
    </div>
    <section class="board">
      <div class="panel primary">
        <div class="label">当前实际持仓</div>
        <p class="value">{_esc(position)}</p>
        <p class="hint">{_esc(current_shares if current_shares is not None else 0)} 股/份 · 实际权重 {_pct(current_weight)}</p>
      </div>
      <div class="panel">
        <div class="label">下一开盘动作</div>
        <p class="value action {html.escape(action)}">{_esc(action_cn)}</p>
        <p class="hint">{_esc(next_action)}</p>
        <p class="hint">{_esc(reason_text)}</p>
      </div>
    </section>
    <div class="section-head"><h2>账户统计</h2><p>Strategy4 口径 · 模型回放</p></div>
    <section class="stats">
      <div class="stat"><div class="label">总资金</div><p class="value">{_money(last_equity)}</p></div>
      <div class="stat"><div class="label">持仓盈亏</div><p class="value {position_tone}">{position_value}</p><p class="hint">{_esc(position_hint)}</p></div>
      <div class="stat"><div class="label">累计盈亏</div><p class="value {_tone(total_pnl)}">{_signed_money(total_pnl)}</p><p class="hint">{_signed_pct(total_ret)}</p></div>
      <div class="stat"><div class="label">当前回撤</div><p class="value {_tone(drawdown)}">{_signed_pct(drawdown)}</p><p class="hint">最高 {_money(peak_equity)}</p></div>
    </section>
    <div class="section-head"><h2>总资金走势</h2><p class="chart-note">{_esc(chart_note)}</p></div>
    {chart}
    {unfilled_section}
    <div class="section-head"><h2>历史交割单</h2><p>全部逐笔 · {len(fill_details)} 笔成交 · 卖出 {sell_count} 笔 · 佣金 {_money(commission_sum)} · 实际成本与整轮盈亏按建仓轮次</p></div>
    <div class="scroll trade-table"><table>
      <thead><tr><th>标的</th><th>交割单</th><th>数量</th><th>金额</th><th>佣金</th><th>实际成本</th><th>整轮收益率</th><th>整轮盈亏</th><th>原因</th></tr></thead>
      <tbody>{''.join(fill_rows) or "<tr><td colspan='9'>-</td></tr>"}</tbody>
    </table></div>
    <p class="note">口径：持仓盈亏按建仓/换仓买入起算，减仓与恢复买入同属一轮，实持股数归零结算；净投入=累计买入含佣−卖出扣佣，实际成本=净投入÷当前余股。Strategy4 账户与曲线按同一撮合账本计算；D 开盘执行，只用 D-1 收盘和 D-1 收盘实持，开盘价只用于撮合和整手数量。原 MA20/换码/清仓优先，2号补位不触发新保护。历史模型回放不是实盘、前向样本或券商成交；不接券商、不启用调度。</p>
  </main>
</body>
</html>
"""


def write_index(snapshot: dict[str, Any], path: Path | None = None) -> Path:
    target = path or INDEX
    target.write_text(render_html(snapshot), encoding="utf-8")
    return target
