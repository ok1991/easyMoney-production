"""从数据库生成 index.html，不经 LLM 改数字。"""

from __future__ import annotations

import html
from datetime import date, datetime
from pathlib import Path
from typing import Any

from config import display_names, load_config


ROOT = Path(__file__).resolve().parent
INDEX = ROOT / "index.html"

ACTION_TEXT = {
    "BUY": "买入",
    "SELL": "卖出",
    "HOLD": "持有",
    "CASH": "空仓",
}

def _as_date(value: Any) -> date | None:
    if value is None or value == "":
        return None
    if isinstance(value, datetime):
        return value.date()
    if isinstance(value, date):
        return value
    try:
        return date.fromisoformat(str(value)[:10])
    except ValueError:
        return None


def recent_closed_trades(rows: list[dict[str, Any]], asof: Any, *, years: int = 1) -> list[dict[str, Any]]:
    """页面只展示最近一年已卖出的交易；库里仍保留全部成交。"""
    end = _as_date(asof)
    if end is None:
        return list(rows)
    try:
        start = end.replace(year=end.year - years)
    except ValueError:
        start = date(end.year - years, 2, 28)
    kept = []
    for row in rows:
        sell = _as_date(row.get("sell_date"))
        if sell is not None and sell >= start:
            kept.append(row)
    return kept


def _esc(value: Any) -> str:
    if value is None or value == "":
        return "—"
    return html.escape(str(value))


def _pct(value: Any) -> str:
    if value is None:
        return "—"
    return f"{float(value) * 100:.1f}%"


def _days(value: Any) -> str:
    if value is None:
        return "—"
    return f"{int(value)}天"


def _num(value: Any, digits: int = 4) -> str:
    if value is None:
        return "—"
    return f"{float(value):.{digits}f}"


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
    names: dict[str, str] = {}
    names.update(display_names())
    for row in snapshot.get("candidates") or []:
        code = row.get("code")
        name = row.get("name")
        if code and name:
            names[str(code)] = str(name)
    return names


def _label(code: Any, names: dict[str, str]) -> str:
    if code is None or code == "":
        return "—"
    text = str(code)
    name = names.get(text)
    return f"{text} {name}" if name else text


def _candidate_status(row: dict[str, Any]) -> tuple[str, str, str]:
    """页面只解释已有候选字段，不重新计算买卖。"""
    if str(row.get("child") or "strategy2") == "locked_daily":
        rules = load_config()["locked_daily"]
        if bool(row.get("banned")):
            return "禁买", "banned", "持有其他标的之前不买"
        stretch, score = row.get("stretch"), row.get("score")
        if stretch is None or score is None:
            return "不合格", "blocked", "历史不足"
        stretch = float(stretch)
        if stretch > float(rules["max_stretch"]):
            return "不合格", "blocked", f"高出60日均线{stretch:.0%}，超过{rules['max_stretch']:.0%}"
        if bool(row.get("eligible")):
            entry_vol = row.get("entry_vol")
            if entry_vol is not None and float(entry_vol) > float(rules["vol_cap"]):
                return "不合格", "blocked", f"60日波动{float(entry_vol):.0%}，超过{rules['vol_cap']:.0%}"
            lead = row.get("lead")
            if lead is not None and stretch >= float(rules["entry_stretch"]) and float(lead) < float(rules["entry_gap"]):
                return "不合格", "blocked", f"高出60日均线{stretch:.0%}，领先不足{rules['entry_gap']:.0%}"
            return "可买", "ready", "满足趋势条件"
        if stretch <= 0:
            return "不合格", "blocked", "未站上60日趋势"
        return "不合格", "blocked", "趋势未同时站稳"
    if bool(row.get("banned")):
        return "暂禁", "banned", "卖出后一个信号日禁止买回"
    if bool(row.get("buy_entry")):
        return "可买", "ready", "触发8%回踩或二次站上入场"
    secondary_missing = []
    if not bool(row.get("secondary_wash", False)):
        secondary_missing.append("近10日无8%深跌")
    if not bool(row.get("secondary_confirm", False)):
        secondary_missing.append("未连续2天站上20日线")
    if row.get("secondary_gap") is None:
        secondary_missing.append("20日偏离历史不足")
    elif not bool(row.get("secondary_gap_ok", False)):
        secondary_missing.append("偏离20日线超过3%")
    if not bool(row.get("secondary_fast_above", False)):
        secondary_missing.append("5日线未上穿20日线")
    if not bool(row.get("secondary_above_trend", False)):
        secondary_missing.append("收盘低于60日线")
    if not bool(row.get("turn_up", False)):
        secondary_missing.append("当日未上涨")
    if secondary_missing:
        return "不合格", "blocked", "二次站上未触发：" + "、".join(secondary_missing)
    if not bool(row.get("pool")):
        if not bool(row.get("ma60_up")):
            return "不合格", "blocked", "60日均线未上行"
        if row.get("ret60") is None:
            return "不合格", "blocked", "60日收益历史不足"
        if float(row["ret60"]) <= 0:
            return "不合格", "blocked", "60日收益不为正"
        if row.get("vol60") is None or row.get("median_vol") is None:
            return "不合格", "blocked", "60日波动历史不足"
        if row.get("vol60") is not None and not bool(row.get("vol_below_median")):
            return "不合格", "blocked", "60日波动高于当日截面中位数"
        if not bool(row.get("score_ready")):
            return "不合格", "blocked", "180日收益历史不足"
        return "不合格", "blocked", "未进入候选池"
    if row.get("score") is None:
        return "不合格", "blocked", "180日收益不足"
    pullback = row.get("pullback")
    if pullback is None:
        return "不合格", "blocked", "前20日高点或收盘历史不足"
    pullback = float(pullback)
    if pullback < 0.08:
        return "不合格", "blocked", f"前高回撤 {pullback:.1%}，需至少 8%"
    if not bool(row.get("turn_up", False)):
        return "不合格", "blocked", "当日未止跌上涨"
    if not bool(row.get("above_exit", False)):
        return "不合格", "blocked", "收盘低于20日均线"
    if not bool(row.get("eligible")):
        return "不合格", "blocked", "未进入180日收益前三"
    return "可买", "ready", "满足2号策略v2全部入场条件"


def _chip(label: str, passed: bool, title: str) -> str:
    state = "pass" if passed else "fail"
    return (
        f"<span class='chip {state}' data-state='{state}' title='{_esc(title)}'>"
        f"{_esc(label)}</span>"
    )


def _headline(action: str, action_cn: str, code: Any, names: dict[str, str]) -> str:
    if action == "CASH" or not code:
        return action_cn
    return f"{action_cn} {_label(code, names)}"


def _reason(action_cn: str, reason: Any) -> str:
    text = "" if reason is None else str(reason).strip()
    if not text:
        return "—"
    if text.startswith(action_cn):
        rest = text[len(action_cn):].lstrip("，, ")
        return rest or text
    return text


def fill_reason_text(row: dict[str, Any], fill_details: list[dict[str, Any]]) -> str:
    """把引擎的机械成交原因翻译成用户能判断动作的页面文案。"""
    trade_reason = str(row.get("trade_reason") or row.get("reason") or "")
    side = str(row.get("side") or "")
    date = row.get("date")
    same_day = [item for item in fill_details if item.get("date") == date]
    has_buy = any(str(item.get("side")) == "buy" for item in same_day)
    has_sell = any(str(item.get("side")) == "sell" for item in same_day)

    if trade_reason == "rebalance":
        if side == "sell":
            return "换仓卖出" if has_buy else "清仓（无新目标）"
        if side == "buy":
            return "换仓买入" if has_sell else "调仓买入"
    if trade_reason == "ma20_break":
        return "跌破20日线后换仓" if side == "sell" and has_buy else "跌破20日线清仓"
    if trade_reason == "profit_trail":
        return "浮盈回吐后换仓" if side == "sell" and has_buy else "浮盈回吐清仓"
    if trade_reason == "third_ma20_break":
        return "601988连续破位后换仓" if side == "sell" and has_buy else "601988连续破位清仓"
    if trade_reason == "close_entry":
        return "收盘重入"
    return trade_reason or "-"


def _child_action(row: dict[str, Any], names: dict[str, str]) -> str:
    action = str(row.get("action") or "CASH")
    action_cn = ACTION_TEXT.get(action, action)
    code = row.get("code")
    if not code:
        return action_cn
    return f"{action_cn} {_label(code, names)}"



def _point_value(row: Any, index: int) -> Any:
    return row[index] if len(row) > index else None


def _child_map(snapshot: dict[str, Any]) -> dict[str, dict[str, Any]]:
    children = snapshot.get("children") or {}
    if children:
        return {str(key): value for key, value in children.items()}
    return {"locked20_fallback": snapshot.get("instruction") or {}}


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
    total = [float(row[1]) for row in points]
    benchmark = [float(row[4]) for row in points if len(row) > 4]
    plotted = total + benchmark
    lo, hi = min(plotted), max(plotted)
    span = hi - lo if hi > lo else 1.0
    path = _polyline(total, lo=lo, span=span)
    # 按年取一个时间点，避免点太多导致标签重叠。
    year_labels: list[tuple[float, str]] = []
    seen_years: set[str] = set()
    for index, row in enumerate(points):
        raw_date = str(row[0])
        year = raw_date[:4]
        if year not in seen_years:
            seen_years.add(year)
            year_labels.append((20 + index / max(len(points) - 1, 1) * 760, year))
    lines = [
        "<svg viewBox='0 0 800 195'>",
        "<line x1='20' y1='160' x2='780' y2='160' stroke='#d7d0c4'/>",
        f"<polyline fill='none' stroke='#1f6b3a' stroke-width='2.5' points='{path}' />",
    ]
    if benchmark:
        benchmark_path = _polyline(benchmark, lo=lo, span=span)
        lines.append(
            f"<polyline fill='none' stroke='#20618a' stroke-width='2' points='{benchmark_path}' />"
        )
    for x, label in year_labels:
        lines.append(
            f"<text x='{x:.1f}' y='180' text-anchor='middle' fill='#6a6458' font-size='11'>{label}</text>"
        )
    lines.append("</svg>")
    legend = (
        "<div class='legend'>"
        "<span><i class='swatch strategy'></i>新航基金 · 清风1号-行业轮动</span>"
        "<span><i class='swatch benchmark'></i>沪深300</span>"
        "</div>"
        if benchmark
        else ""
    )
    return legend + "".join(lines)


def render_html(snapshot: dict[str, Any]) -> str:
    run = snapshot["run"]
    ins = snapshot["instruction"]
    action = ins.get("action") or "CASH"
    action_cn = ACTION_TEXT.get(action, action)
    official = "正式收盘" if run.get("official") else "非正式"
    names = _names(snapshot)
    children = _child_map(snapshot)
    primary_child = (
        ins.get("primary_instruction")
        or children.get("locked_daily")
        or children.get("locked20_fallback")
        or {}
    )
    fallback_child = (
        ins.get("fallback_instruction")
        or children.get("strategy2")
        or {}
    )
    strategy2_child = fallback_child
    primary_rebalance_date = primary_child.get("next_rebalance_date")
    primary_reason = str(primary_child.get("reason") or "")
    if primary_rebalance_date:
        primary_reason = (
            f"{primary_reason} · 调仓日 {primary_rebalance_date}"
            if primary_reason
            else f"调仓日 {primary_rebalance_date}"
        )
    closed_rows = []
    target = _label(ins.get("code"), names)
    if action == "CASH":
        next_action = "继续空仓"
    elif action == "HOLD":
        next_action = f"继续持有 {target}"
    elif action == "BUY":
        next_action = f"开盘买入 {target}"
    elif action == "SELL":
        next_action = f"开盘卖出 {target}"
    else:
        next_action = _headline(action, action_cn, ins.get("code"), names)
    reason = _reason(action_cn, ins.get("reason"))
    held = ins.get("held")
    if held:
        position = _label(held, names)
        if action == "SELL":
            position_note = "下一开盘清仓"
        elif action == "BUY":
            position_note = "下一开盘换仓"
        else:
            position_note = f"当前参考仓位 {_pct(ins.get('weight'))}"
    else:
        position = "现金"
        position_note = "下一开盘建仓" if action == "BUY" else "当前没有持仓"
    next_rebalance = ins.get("next_rebalance")
    next_day_tag = f"下一开盘执行 {next_rebalance}" if next_rebalance else "等待下一交易日"
    visible = snapshot.get("candidates") or []
    # 601988只做兜底持仓，不进入主策略/2号候选排名；候选表必须保持13只ETF。
    visible = [row for row in visible if str(row.get("code")) != "601988"]
    strategy2_by_code = {
        str(row.get("code")): row
        for row in visible
        if str(row.get("child") or "strategy2") == "strategy2"
    }
    locked_by_code = {
        str(row.get("code")): row
        for row in visible
        if str(row.get("child") or "strategy2") == "locked_daily"
    }
    overlay_rows = []
    ready_count = 0
    ranked_codes = list(strategy2_by_code)
    # 单一满仓模式没有候选因子表时，页面只展示当前指令和账本，不补造候选字段。
    if not ranked_codes:
        ranked_codes = []

    # 排序：主策略优先；其次2号补位；最后按主策略与180日排名。
    def candidate_priority(code: str):
        s2 = strategy2_by_code[code]
        locked = locked_by_code.get(code, {})
        primary = bool(s2.get("primary_entry"))
        secondary = bool(s2.get("secondary_entry"))
        trend = bool(locked.get("eligible")) and not bool(locked.get("banned"))
        triggered = sum([primary, secondary, trend])
        pullback_missing = sum([
            not bool(s2.get("pool")),
            not bool(s2.get("ma60_up")),
            not (s2.get("rank") is not None and int(s2.get("rank")) <= 3),
            not (s2.get("pullback") is not None and float(s2.get("pullback")) >= 0.08),
            not bool(s2.get("above_exit", False)),
            not bool(s2.get("turn_up", False)),
        ])
        reclaim_missing = sum([
            not bool(s2.get("secondary_wash")),
            not bool(s2.get("secondary_confirm")),
            not bool(s2.get("secondary_gap_ok")),
            not bool(s2.get("secondary_fast_above")),
            not bool(s2.get("secondary_above_trend")),
            not bool(s2.get("turn_up", False)),
        ])
        stretch = locked.get("stretch")
        trend_missing = sum([
            not bool(locked.get("eligible")),
            not bool(locked.get("trend_days", 0) and int(locked.get("trend_days")) >= 3),
            not bool(stretch is not None and float(stretch) > 0),
            not bool(stretch is not None and float(stretch) <= 0.30),
            not bool(locked.get("entry_vol") is not None and float(locked.get("entry_vol")) <= 0.45),
            bool(locked.get("banned")),
        ])
        rank = int(s2.get("rank") or 99)
        return (
            -int(trend),
            -int(primary or secondary),
            min(trend_missing, pullback_missing, reclaim_missing),
            rank,
            code,
        )

    for code in sorted(ranked_codes, key=candidate_priority):
        s2 = strategy2_by_code[code]
        locked = locked_by_code.get(code, {})
        s2_state, _, s2_reason = _candidate_status(s2)
        locked_state, _, locked_reason = _candidate_status(
            locked or {"child": "locked_daily"}
        )

        pullback_factors = [
            ("趋势池", bool(s2.get("pool")), "120日历史、60日线上行、60日收益为正、波动低于当日中位数"),
            ("60日上行", bool(s2.get("ma60_up")), "60日均线必须上行"),
            ("前三", s2.get("rank") is not None and int(s2.get("rank")) <= 3, "180日收益排名进入前三"),
            ("回撤≥8%", s2.get("pullback") is not None and float(s2.get("pullback")) >= 0.08, f"前20日高点回撤 {_pct(s2.get('pullback'))}，要求至少8%"),
            ("站上20日线", bool(s2.get("above_exit", False)), "收盘不低于20日线"),
            ("当日涨", bool(s2.get("turn_up", False)), "当日收盘上涨"),
        ]
        reclaim_factors = [
            ("深跌", bool(s2.get("secondary_wash")), "近10个交易日曾低于20日线8%以上"),
            ("2天站上", bool(s2.get("secondary_confirm")), "收盘连续2天站上20日线"),
            ("偏离≤3%", bool(s2.get("secondary_gap_ok")), "收盘站上20日线且偏离不超过3%"),
            ("5日线在上", bool(s2.get("secondary_fast_above")), "5日线在20日线上方"),
            ("60日线上", bool(s2.get("secondary_above_trend")), "收盘在60日线上方"),
            ("当日涨", bool(s2.get("turn_up", False)), "当日收盘上涨"),
        ]
        stretch = locked.get("stretch")
        trend_factors = [
            ("60/120趋势", bool(locked.get("eligible")), "60日与120日趋势同时成立"),
            ("站稳3天", bool(locked.get("trend_days", 0) and int(locked.get("trend_days")) >= 3), "趋势条件连续3天"),
            ("20日线上", bool(stretch is not None and float(stretch) > 0), "收盘站上60日趋势线"),
            ("偏离≤30%", bool(stretch is not None and float(stretch) <= 0.30), f"相对60日均线偏离 {_pct(stretch)}，要求不超过30%"),
            ("波动≤45%", bool(locked.get("entry_vol") is not None and float(locked.get("entry_vol")) <= 0.45), "60日年化波动不超过45%"),
            ("未禁买", not bool(locked.get("banned")), "卖出后直到换成其他标的前禁止买回"),
        ]

        primary_ready = bool(s2.get("primary_entry"))
        secondary_ready = bool(s2.get("secondary_entry"))
        trend_ready = locked_state == "可买"
        fallback_ready = bool(primary_ready or secondary_ready)
        triggered_count = int(trend_ready) + int(fallback_ready)
        if trend_ready:
            ready_count += 1
        if triggered_count == 0:
            opportunity = "无机会"
        elif fallback_ready:
            opportunity = "2号补位 · 主策略空仓时可用"
        else:
            opportunity = "主策略 · 优先买入"
        overlay_class = "ready" if triggered_count else "blocked"

        pullback_lines = [
            _chip("可买" if primary_ready else "不合格", primary_ready, "触发8%回踩入场")
        ] + [_chip(label, passed, title) for label, passed, title in pullback_factors]
        reclaim_lines = [
            _chip("可买" if secondary_ready else "不合格", secondary_ready, "触发二次站上入场")
        ] + [_chip(label, passed, title) for label, passed, title in reclaim_factors]
        trend_lines = [
            _chip(locked_state, trend_ready, locked_reason)
        ] + [_chip(label, passed, title) for label, passed, title in trend_factors]

        overlay_rows.append(
            f"<tr class='{overlay_class} candidate-main'>"
            f"<td>{_esc(_label(code, names))}</td>"
            f"<td>{_chip(opportunity, triggered_count > 0, opportunity + '：主策略优先，2号仅在主策略空仓期补位')}</td>"
            f"<td class='factor-stack'>{''.join(trend_lines)}</td>"
            f"<td class='factor-stack'>{''.join(pullback_lines)}</td>"
            f"<td class='factor-stack'>{''.join(reclaim_lines)}</td>"
            "</tr>"
        )
    candidate_note = (
        f"13只ETF · 可买 {ready_count} 只 · hover查看完整原因"
        if ranked_codes
        else "主策略 + 2号补位已接入，暂无候选因子"
    )
    fill_details = list(snapshot.get("fills_detail") or [])
    # 全局按成交日期倒序；同一天先显示买入，再显示卖出，便于先看到新仓位来源。
    fill_details.sort(
        key=lambda row: (
            -date.fromisoformat(str(row.get("date"))).toordinal(),
            0 if str(row.get("side")) == "buy" else 1,
            str(row.get("child") or ""),
            str(row.get("code") or ""),
        )
    )
    sell_count = sum(1 for row in fill_details if row.get("side") == "sell")
    commission_sum = sum(float(row.get("commission") or 0.0) for row in fill_details)
    closed_rows = []
    for row in fill_details:
        child = str(row.get("child") or "")
        child_text = {"primary": "主策略", "fallback": "2号补位", "third": "兜底策略"}.get(
            str(row.get("strategy_source") or ""), child
        )
        if child_text == child:
            child_text = {"primary": "主策略", "fallback": "2号补位", "third": "兜底策略"}.get(
                str(row.get("reason") or ""), child
            )
        reason = fill_reason_text(row, fill_details)
        display_reason = f"{child_text} · {reason}" if child_text and reason else child_text or reason or "-"
        side = str(row.get("side") or "")
        side_cn = "买入" if side == "buy" else "卖出" if side == "sell" else "-"
        closed_rows.append(
            "<tr>"
            f"<td>{_esc(_label(row.get('code'), names))}</td>"
            f"<td>{side_cn} <b>{_esc(row.get('date'))}</b><span>{_num(row.get('price'), 3)}</span></td>"
            f"<td>{_esc(row.get('shares'))}</td>"
            f"<td>{_money(row.get('amount'))}</td>"
            f"<td>{_money(row.get('commission'))}</td>"
            f"<td class='{_tone(row.get('change_pct'))}'>{'-' if row.get('change_pct') is None else _signed_pct(row.get('change_pct'))}</td>"
            f"<td class='{_tone(row.get('pnl'))}'>{'-' if row.get('pnl') is None else _signed_money(row.get('pnl'))}</td>"
            f"<td>{_esc(display_reason)}</td>"
            "</tr>"
        )
    equity_points = list(snapshot.get("equity") or [])
    last_equity = equity_points[-1][1] if equity_points else None
    first_equity = equity_points[0][1] if equity_points else None
    prev_equity = equity_points[-2][1] if len(equity_points) > 1 else None
    total_pnl = None if last_equity is None or first_equity is None else float(last_equity) - float(first_equity)
    total_ret = None if last_equity is None or not first_equity else float(last_equity) / float(first_equity) - 1
    open_buy_dates = [
        str(row.get("date"))
        for row in fill_details
        if held and str(row.get("code")) == str(held) and str(row.get("side")) == "buy"
    ]
    open_buy_date = max(open_buy_dates) if open_buy_dates else None
    basis_equity = next(
        (float(row[1]) for row in equity_points if str(row[0]) == open_buy_date),
        None,
    ) if open_buy_date else None
    position_pnl = (
        None
        if last_equity is None or basis_equity is None
        else float(last_equity) - float(basis_equity)
    )
    position_ret = (
        None
        if last_equity is None or not basis_equity
        else float(last_equity) / float(basis_equity) - 1
    )
    peak_equity = max((float(row[1]) for row in equity_points), default=None)
    drawdown = None if peak_equity in (None, 0) or last_equity is None else float(last_equity) / float(peak_equity) - 1
    last_benchmark = equity_points[-1][4] if equity_points and len(equity_points[-1]) > 4 else None
    benchmark_ret = None if last_benchmark is None or not first_equity else float(last_benchmark) / float(first_equity) - 1
    flat_equity = (
        len(equity_points) > 1
        and first_equity is not None
        and all(abs(float(row[1]) - float(first_equity)) < 0.005 for row in equity_points)
    )
    chart = _equity_chart(equity_points)
    chart_note = (
        "前向验证窗口尚未产生盈亏"
        if flat_equity
        else f"累计 {_signed_money(total_pnl)} · 最高 {_money(peak_equity)} · 回撤 {_signed_pct(drawdown)}"
    )
    if benchmark_ret is not None:
        chart_note += f" · 沪深300 {_signed_pct(benchmark_ret)}"
    return f"""<!DOCTYPE html>
<html lang="zh-CN">
<head>
  <meta charset="utf-8">
  <meta name="viewport" content="width=device-width, initial-scale=1">
  <title>新航基金 · 清风1号-行业轮动</title>
  <style>
    :root {{ --ink:#182016; --paper:#f2f5ef; --card:#fbfdf9; --line:#cfd8c8; --buy:#166a45; --sell:#a1362f; --hold:#20618a; --cash:#5a6358; --up:#b3261e; --down:#146c43; --accent:#0f6f59; }}
    * {{ box-sizing:border-box; }}
    body {{ margin:0; font:16px/1.45 "Segoe UI", "PingFang SC", sans-serif; color:var(--ink); background:radial-gradient(circle at 15% 0%, #dcead8 0, transparent 28%), linear-gradient(150deg,#f6f8f2,#e8efe3 65%,#f2f5ef); letter-spacing:0; }}
    main {{ max-width:1180px; margin:0 auto; padding:20px 16px 56px; }}
    h2 {{ margin: 28px 0 10px; font-size: 18px; font-weight: 650; }}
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
    .child-grid {{ display:grid; grid-template-columns:repeat(3,minmax(0,1fr)); gap:10px; margin-top:12px; }}
    .child {{ border:1px solid var(--line); border-radius:8px; padding:12px; background:#fff; }}
    .child h3 {{ margin:0 0 8px; font-size:13px; color:#59655c; }}
    .child-line {{ display:flex; justify-content:space-between; gap:8px; font-size:14px; margin-bottom:4px; }}
    .child-line b {{ font-weight:650; }}
    .stat {{ min-height:78px; padding:12px; }}
    .label {{ margin-bottom:6px; color:#6a6458; font-size:12px; }}
    .value {{ margin:0; font-size:30px; font-weight:750; line-height:1.15; overflow-wrap:anywhere; }}
    .hint, .note {{ margin:6px 0 0; color:#4a463e; }}
    .section-head {{ display:flex; justify-content:space-between; gap:12px; align-items:baseline; }}
    .section-head p {{ margin:0; color:#6a6458; font-size:13px; }}
    .scroll {{ overflow-x:auto; border:1px solid var(--line); background:var(--card); }}
    table {{ width:100%; min-width:720px; border-collapse:collapse; }}
    .candidate-table table {{ min-width:980px; }}
    .candidate-table tr.candidate-main td {{ background:#f8fbf7; }}
    .candidate-table td .chip {{ margin:0; }}
    .candidate-table .blank {{ color:#8d978c; }}
    .factor-stack {{ min-width:150px; }}
    .factor-stack .chip {{ display:flex; width:150px; justify-content:center; min-height:28px; margin:4px 0; text-align:center; box-sizing:border-box; }}
    .trade-table table {{ min-width:780px; }}
    .trade-table td b, .trade-table td span {{ line-height:1.25; }}
    .trade-pair td {{ vertical-align:middle; }}
    th, td {{ padding:8px 10px; border-bottom:1px solid var(--line); text-align:left; font-size:14px; }}
    th {{ color:#6a6458; font-size:12px; font-weight:650; }}
    td b, td span {{ display:block; }}
    td span {{ color:#6a6458; font-size:12px; }}
    .status {{ font-weight:650; }}
    .ready .status {{ color:var(--buy); }}
    .banned .status {{ color:var(--sell); }}
    .blocked .status {{ color:var(--cash); }}
    .path {{ font-weight:650; white-space:nowrap; }}
    .rank-score {{ white-space:nowrap; }}
    .chips {{ max-width:620px; display:grid; grid-template-columns:1fr 1fr; gap:8px; }}
    .locked-chips {{ max-width:none; grid-template-columns:1fr; }}
    .condition-grid {{ display:grid; align-content:start; gap:3px; padding:6px; border:1px solid var(--line); border-radius:5px; background:#faf8f2; }}
    .condition-grid b {{ color:#6a6458; font-size:11px; font-weight:650; }}
    .chip {{ display:inline-flex; align-items:center; margin:2px 4px 2px 0; padding:2px 7px; border-radius:999px; border:1px solid var(--line); font-size:12px; white-space:nowrap; cursor:help; }}
    .chip.pass {{ color:#226b45; border-color:#8db99d; background:#eaf5ed; }}
    .chip.fail {{ color:#8a4a2f; border-color:#d9ac96; background:#fbf0e9; }}
    .reason {{ max-width:320px; white-space:nowrap; overflow:hidden; text-overflow:ellipsis; }}
    .action.BUY {{ color:var(--buy); }}
    .action.SELL {{ color:var(--sell); }}
    .action.HOLD {{ color:var(--hold); }}
    .action.CASH {{ color:var(--cash); }}
    .up {{ color:var(--up); }}
    .down {{ color:var(--down); }}
    .flat {{ color:var(--cash); }}
    svg {{ width:100%; height:210px; border:1px solid var(--line); background:rgba(255,255,255,.92); border-radius:8px; }}
    .chart-note {{ margin-bottom:0; }}
    .legend {{ display:flex; gap:14px; margin:0 0 8px; color:#6a6458; font-size:12px; }}
    .legend span {{ display:inline-flex; align-items:center; gap:6px; }}
    .swatch {{ width:16px; height:2px; }}
    .swatch.strategy {{ background:#1f6b3a; }}
    .swatch.locked {{ background:#255a8a; }}
    .swatch.strategy2 {{ background:#b45309; }}
    .swatch.benchmark {{ background:#20618a; }}
    @media (max-width: 760px) {{
      .board, .stats {{ grid-template-columns: 1fr 1fr; }}
      .value {{ font-size:24px; }}
      .chips {{ grid-template-columns:1fr; }}
      .child-grid {{ grid-template-columns:1fr; }}
    }}
  </style>
</head>
<body>
  <main>
    <p class="brand">新航基金 · 清风1号-行业轮动</p>
    <div class="kicker"><span>{_esc(run.get("data_asof"))} 收盘</span><span class="badge">{_esc(official)}</span><span class="badge">{_esc(next_day_tag)}</span></div>
    <section class="board">
      <div class="panel primary">
        <div class="label">当前持仓</div>
        <p class="value">{_esc(position)}</p>
        <p class="hint">{_esc(position_note)}</p>
      </div>
        <div class="panel">
          <div class="label">下一开盘</div>
          <p class="value action {html.escape(action)}">{_esc(next_action)}</p>
          <p class="hint">{_esc(reason)}</p>
        </div>
    </section>
    <section class="child-grid">
      <div class="child">
        <h3>主策略</h3>
        <div class="child-line"><span>下一开盘</span><b class="action {html.escape(primary_child.get("action") or "CASH")}">{_esc(_child_action(primary_child, names))}</b></div>
        <div class="child-line"><span>当前参考持仓</span><b>{_esc(_label(primary_child.get("held"), names) if primary_child.get("held") else "现金")}</b></div>
        <p class="hint">{_esc(primary_reason)}</p>
      </div>
      <div class="child">
        <h3>2号补位</h3>
        <div class="child-line"><span>下一开盘</span><b class="action {html.escape(strategy2_child.get("action") or "CASH")}">{_esc(_child_action(strategy2_child, names))}</b></div>
        <div class="child-line"><span>当前参考持仓</span><b>{_esc(_label(strategy2_child.get("held"), names) if strategy2_child.get("held") else "现金")}</b></div>
        <p class="hint">{_esc(strategy2_child.get("reason") or "")}</p>
      </div>
      <div class="child">
        <h3>兜底策略</h3>
        <div class="child-line"><span>当前持仓</span><b>{_esc(_label(ins.get("held"), names) if ins.get("held") == str(run.get("third_choice", {}).get("code", "601988")) else "现金")}</b></div>
        <p class="hint">主策略和2号均无目标时，按独立兜底规则持有；优先目标出现时立即让位。</p>
      </div>
    </section>
    <section class="stats">
      <div class="stat"><div class="label">总资金</div><p class="value">{_money(last_equity)}</p></div>
      <div class="stat"><div class="label">持仓盈亏</div><p class="value {_tone(position_pnl)}">{_signed_money(position_pnl)}</p><p class="hint">开仓 {open_buy_date or '-'} · {_signed_pct(position_ret)}</p></div>
      <div class="stat"><div class="label">累计盈亏</div><p class="value {_tone(total_pnl)}">{_signed_money(total_pnl)}</p><p class="hint">{_signed_pct(total_ret)}</p></div>
      <div class="stat"><div class="label">当前回撤</div><p class="value {_tone(drawdown)}">{_signed_pct(drawdown)}</p><p class="hint">最高 {_money(peak_equity)} · 总资金 {_money(last_equity)}</p></div>
    </section>
    <div class="section-head"><h2>候选标的</h2><p>{_esc(candidate_note)}</p></div>
    <div class="scroll candidate-table"><table>
      <thead><tr><th>标的</th><th>组合机会</th><th>主策略</th><th>8%回踩</th><th>二次站上</th></tr></thead>
      <tbody>{"".join(overlay_rows) or "<tr><td colspan='4'>无候选</td></tr>"}</tbody>
    </table></div>
    <div class="section-head"><h2>总资金走势</h2><p class="chart-note">{chart_note}</p></div>
    {chart}
    <div class="section-head"><h2>历史交割单</h2><p>全部逐笔 · {len(fill_details)} 笔成交 · 卖出 {sell_count} 笔 · 佣金 {_money(commission_sum)}</p></div>
    <div class="scroll trade-table"><table>
      <thead><tr><th>标的</th><th>交割单</th><th>数量</th><th>金额</th><th>佣金</th><th>涨幅</th><th>盈亏</th><th>原因</th></tr></thead>
      <tbody>{''.join(closed_rows) or "<tr><td colspan='8'>-</td></tr>"}</tbody>
    </table></div>
  </main>
</body>
</html>
"""


def write_index(snapshot: dict[str, Any], path: Path | None = None) -> Path:
    target = path or INDEX
    target.write_text(render_html(snapshot), encoding="utf-8")
    return target
