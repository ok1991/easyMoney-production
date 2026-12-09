"""Strategy4 SQLite：保护指令、逐日账本、保护事件和净值只从这里读写。"""

from __future__ import annotations

import json
import sqlite3
from datetime import datetime, timezone
from pathlib import Path
from typing import Any


ROOT = Path(__file__).resolve().parent
DB_PATH = ROOT / "state" / "strategy4.sqlite"


SCHEMA = """
CREATE TABLE IF NOT EXISTS runs (
    asof TEXT PRIMARY KEY,
    created_at TEXT NOT NULL,
    initial_capital REAL NOT NULL,
    fingerprint TEXT NOT NULL,
    data_asof TEXT NOT NULL,
    official INTEGER NOT NULL,
    note TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS instructions (
    asof TEXT PRIMARY KEY,
    action TEXT NOT NULL,
    code TEXT,
    weight REAL NOT NULL,
    reason TEXT NOT NULL,
    held TEXT,
    pending_sell TEXT,
    banned TEXT NOT NULL,
    cash_skip INTEGER NOT NULL,
    unconstrained TEXT,
    stretch_ok_first TEXT,
    rebalance_today INTEGER NOT NULL,
    next_session TEXT,
    equity_end REAL,
    payload TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS child_instructions (
    asof TEXT NOT NULL,
    child TEXT NOT NULL,
    action TEXT NOT NULL,
    code TEXT,
    weight REAL NOT NULL,
    reason TEXT NOT NULL,
    payload TEXT NOT NULL,
    PRIMARY KEY (asof, child)
);

CREATE TABLE IF NOT EXISTS fills (
    instruction_asof TEXT PRIMARY KEY,
    fill_date TEXT NOT NULL,
    expected_action TEXT NOT NULL,
    expected_code TEXT,
    actual TEXT,
    matched INTEGER NOT NULL,
    note TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS forward_fills (
    instruction_asof TEXT NOT NULL,
    fill_date TEXT NOT NULL,
    code TEXT NOT NULL,
    side TEXT NOT NULL CHECK (side IN ('buy', 'sell')),
    shares INTEGER NOT NULL CHECK (shares > 0),
    price REAL NOT NULL CHECK (price > 0),
    amount REAL NOT NULL CHECK (amount >= 0),
    commission REAL NOT NULL CHECK (commission >= 0),
    slippage_pct REAL NOT NULL CHECK (slippage_pct >= 0),
    config_fingerprint TEXT NOT NULL CHECK (config_fingerprint <> ''),
    source TEXT NOT NULL CHECK (source IN ('shadow', 'broker')),
    payload TEXT NOT NULL,
    PRIMARY KEY (instruction_asof, fill_date, code, side)
);

CREATE TABLE IF NOT EXISTS equity (
    date TEXT PRIMARY KEY,
    equity REAL NOT NULL
    ,
    locked_daily REAL NOT NULL,
    strategy2 REAL NOT NULL
    ,
    benchmark REAL NOT NULL DEFAULT 0
);

CREATE TABLE IF NOT EXISTS candidates (
    asof TEXT NOT NULL,
    rank INTEGER NOT NULL,
    code TEXT NOT NULL,
    name TEXT NOT NULL DEFAULT '',
    eligible INTEGER NOT NULL,
    score REAL,
    size REAL,
    pool INTEGER NOT NULL DEFAULT 0,
    pullback REAL,
    stretch REAL,
    turn_up INTEGER,
    above_exit INTEGER,
    change_20 REAL,
    trend_days INTEGER,
    entry_vol REAL,
    lead REAL,
    banned INTEGER NOT NULL,
    primary_entry INTEGER NOT NULL DEFAULT 0,
    secondary_entry INTEGER NOT NULL DEFAULT 0,
    buy_entry INTEGER NOT NULL DEFAULT 0,
    secondary_wash INTEGER NOT NULL DEFAULT 0,
    secondary_confirm INTEGER NOT NULL DEFAULT 0,
    secondary_gap REAL,
    secondary_gap_ok INTEGER NOT NULL DEFAULT 0,
    secondary_fast_above INTEGER NOT NULL DEFAULT 0,
    secondary_above_trend INTEGER NOT NULL DEFAULT 0,
    PRIMARY KEY (asof, rank)
);

CREATE TABLE IF NOT EXISTS fills_detail (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    child TEXT NOT NULL,
    date TEXT NOT NULL,
    code TEXT NOT NULL,
    side TEXT NOT NULL,
    shares INTEGER NOT NULL,
    price REAL NOT NULL,
    amount REAL NOT NULL,
    commission REAL NOT NULL,
    change_pct REAL,
    pnl REAL,
    pair_date TEXT,
    trade_reason TEXT,
    strategy_source TEXT,
    reason TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS closed_trades (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    code TEXT NOT NULL,
    buy_date TEXT NOT NULL,
    sell_date TEXT NOT NULL,
    shares INTEGER NOT NULL,
    buy_price REAL NOT NULL,
    sell_price REAL NOT NULL,
    change_pct REAL NOT NULL,
    pnl REAL NOT NULL,
    commission REAL NOT NULL DEFAULT 0,
    child TEXT NOT NULL DEFAULT '',
    reason TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS guard_events (
    date TEXT PRIMARY KEY,
    signal_date TEXT,
    previous_code TEXT,
    previous_weight REAL NOT NULL,
    code TEXT,
    weight REAL NOT NULL,
    action TEXT NOT NULL,
    guard_applied INTEGER NOT NULL,
    reason TEXT NOT NULL,
    layer TEXT,
    held TEXT,
    pending_exit TEXT,
    close REAL,
    ma REAL,
    threshold REAL,
    stretch REAL,
    max_stretch REAL,
    payload TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS guard_evaluations (
    date TEXT PRIMARY KEY,
    held TEXT,
    target_code TEXT,
    layer TEXT,
    condition INTEGER,
    valid INTEGER,
    equal_boundary INTEGER,
    eligible INTEGER NOT NULL,
    reason TEXT NOT NULL,
    pending_exit TEXT,
    close REAL,
    ma REAL,
    threshold REAL,
    stretch REAL,
    max_stretch REAL,
    original_weight REAL NOT NULL,
    effective_weight REAL NOT NULL,
    payload TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS guard_state (
    asof TEXT PRIMARY KEY,
    code TEXT,
    protected INTEGER NOT NULL,
    target_weight REAL NOT NULL,
    signal_date TEXT,
    close REAL,
    ma REAL,
    threshold REAL,
    stretch REAL,
    reason TEXT NOT NULL,
    payload TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS unfilled_actions (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    date TEXT NOT NULL,
    code TEXT NOT NULL,
    side TEXT NOT NULL,
    reason TEXT NOT NULL,
    kind TEXT NOT NULL,
    target_weight REAL,
    current_shares INTEGER,
    blocked_by TEXT NOT NULL,
    status TEXT NOT NULL DEFAULT '',
    next_available TEXT,
    payload TEXT NOT NULL
);
"""


def connect(path: Path | None = None) -> sqlite3.Connection:
    db_path = path or DB_PATH
    db_path.parent.mkdir(parents=True, exist_ok=True)
    conn = sqlite3.connect(db_path)
    conn.row_factory = sqlite3.Row
    conn.execute("PRAGMA foreign_keys = ON")
    conn.executescript(SCHEMA)
    columns = {row[1] for row in conn.execute("PRAGMA table_info(candidates)").fetchall()}
    closed_columns = {row[1] for row in conn.execute("PRAGMA table_info(closed_trades)").fetchall()}
    if "commission" not in closed_columns:
        conn.execute("ALTER TABLE closed_trades ADD COLUMN commission REAL NOT NULL DEFAULT 0")
    if "child" not in closed_columns:
        conn.execute("ALTER TABLE closed_trades ADD COLUMN child TEXT NOT NULL DEFAULT ''")
    fill_columns = {row[1] for row in conn.execute("PRAGMA table_info(fills_detail)").fetchall()}
    if "change_pct" not in fill_columns:
        conn.execute("ALTER TABLE fills_detail ADD COLUMN change_pct REAL")
    if "pnl" not in fill_columns:
        conn.execute("ALTER TABLE fills_detail ADD COLUMN pnl REAL")
    if "pair_date" not in fill_columns:
        conn.execute("ALTER TABLE fills_detail ADD COLUMN pair_date TEXT")
    if "trade_reason" not in fill_columns:
        conn.execute("ALTER TABLE fills_detail ADD COLUMN trade_reason TEXT")
    if "strategy_source" not in fill_columns:
        conn.execute("ALTER TABLE fills_detail ADD COLUMN strategy_source TEXT")
    unfilled_columns = {row[1] for row in conn.execute("PRAGMA table_info(unfilled_actions)").fetchall()}
    if "status" not in unfilled_columns:
        conn.execute("ALTER TABLE unfilled_actions ADD COLUMN status TEXT NOT NULL DEFAULT ''")
    if "next_available" not in unfilled_columns:
        conn.execute("ALTER TABLE unfilled_actions ADD COLUMN next_available TEXT")
    if "name" not in columns:
        conn.execute("ALTER TABLE candidates ADD COLUMN name TEXT NOT NULL DEFAULT ''")
    if "change_20" not in columns:
        conn.execute("ALTER TABLE candidates ADD COLUMN change_20 REAL")
    if "trend_days" not in columns:
        conn.execute("ALTER TABLE candidates ADD COLUMN trend_days INTEGER")
    if "entry_vol" not in columns:
        conn.execute("ALTER TABLE candidates ADD COLUMN entry_vol REAL")
    if "lead" not in columns:
        conn.execute("ALTER TABLE candidates ADD COLUMN lead REAL")
    if "pool" not in columns:
        conn.execute("ALTER TABLE candidates ADD COLUMN pool INTEGER NOT NULL DEFAULT 0")
    if "pullback" not in columns:
        conn.execute("ALTER TABLE candidates ADD COLUMN pullback REAL")
    if "turn_up" not in columns:
        conn.execute("ALTER TABLE candidates ADD COLUMN turn_up INTEGER")
    if "above_exit" not in columns:
        conn.execute("ALTER TABLE candidates ADD COLUMN above_exit INTEGER")
    if "ma60_up" not in columns:
        conn.execute("ALTER TABLE candidates ADD COLUMN ma60_up INTEGER NOT NULL DEFAULT 0")
    if "ret60" not in columns:
        conn.execute("ALTER TABLE candidates ADD COLUMN ret60 REAL")
    if "vol60" not in columns:
        conn.execute("ALTER TABLE candidates ADD COLUMN vol60 REAL")
    if "median_vol" not in columns:
        conn.execute("ALTER TABLE candidates ADD COLUMN median_vol REAL")
    if "vol_below_median" not in columns:
        conn.execute("ALTER TABLE candidates ADD COLUMN vol_below_median INTEGER NOT NULL DEFAULT 0")
    if "score_ready" not in columns:
        conn.execute("ALTER TABLE candidates ADD COLUMN score_ready INTEGER NOT NULL DEFAULT 0")
    if "child" not in columns:
        conn.execute("ALTER TABLE candidates ADD COLUMN child TEXT NOT NULL DEFAULT 'strategy2'")
    for column, definition in (
        ("primary_entry", "INTEGER NOT NULL DEFAULT 0"),
        ("secondary_entry", "INTEGER NOT NULL DEFAULT 0"),
        ("buy_entry", "INTEGER NOT NULL DEFAULT 0"),
        ("secondary_wash", "INTEGER NOT NULL DEFAULT 0"),
        ("secondary_confirm", "INTEGER NOT NULL DEFAULT 0"),
        ("secondary_gap", "REAL"),
        ("secondary_gap_ok", "INTEGER NOT NULL DEFAULT 0"),
        ("secondary_fast_above", "INTEGER NOT NULL DEFAULT 0"),
        ("secondary_above_trend", "INTEGER NOT NULL DEFAULT 0"),
    ):
        if column not in columns:
            conn.execute(f"ALTER TABLE candidates ADD COLUMN {column} {definition}")
    equity_columns = {row[1] for row in conn.execute("PRAGMA table_info(equity)").fetchall()}
    if "locked_daily" not in equity_columns:
        conn.execute("ALTER TABLE equity ADD COLUMN locked_daily REAL NOT NULL DEFAULT 0")
    if "strategy2" not in equity_columns:
        conn.execute("ALTER TABLE equity ADD COLUMN strategy2 REAL NOT NULL DEFAULT 0")
    if "benchmark" not in equity_columns:
        conn.execute("ALTER TABLE equity ADD COLUMN benchmark REAL NOT NULL DEFAULT 0")
    forward_columns = {row[1] for row in conn.execute("PRAGMA table_info(forward_fills)").fetchall()}
    if forward_columns and "config_fingerprint" not in forward_columns:
        # 本表是新引入的前向账本；旧空表只能原地重建，已有数据必须显式迁移。
        if conn.execute("SELECT COUNT(*) FROM forward_fills").fetchone()[0]:
            raise ValueError("forward_fills缺少config_fingerprint且已有数据，必须先显式迁移")
        conn.executescript("DROP TABLE forward_fills")
        conn.executescript(SCHEMA)
    return conn


def reset(conn: sqlite3.Connection) -> None:
    # forward_fills是前向验证账本；重置模型回测状态时不得清除真实/影子成交。
    for table in (
        "guard_events",
        "guard_evaluations",
        "guard_state",
        "fills_detail",
        "closed_trades",
        "candidates",
        "fills",
        "child_instructions",
        "equity",
        "instructions",
        "runs",
    ):
        conn.execute(f"DELETE FROM {table}")
    conn.commit()


def utc_now() -> str:
    return datetime.now(timezone.utc).isoformat()


def save_run(conn: sqlite3.Connection, snapshot: dict[str, Any]) -> None:
    instruction = snapshot["instruction"]
    asof = instruction["asof"]
    conn.execute(
        """
        INSERT INTO runs(asof, created_at, initial_capital, fingerprint, data_asof, official, note)
        VALUES (?, ?, ?, ?, ?, ?, ?)
        ON CONFLICT(asof) DO UPDATE SET
            created_at=excluded.created_at,
            initial_capital=excluded.initial_capital,
            fingerprint=excluded.fingerprint,
            data_asof=excluded.data_asof,
            official=excluded.official,
            note=excluded.note
        """,
        (
            asof,
            utc_now(),
            float(snapshot.get("initial_capital") or 10000.0),
            snapshot["fingerprint"],
            snapshot["data_asof"],
            1 if snapshot["official"] else 0,
            snapshot.get("note") or "",
        ),
    )
    conn.execute(
        """
        INSERT INTO instructions(
            asof, action, code, weight, reason, held, pending_sell, banned,
            cash_skip, unconstrained, stretch_ok_first, rebalance_today,
            next_session, equity_end, payload
        ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
        ON CONFLICT(asof) DO UPDATE SET
            action=excluded.action,
            code=excluded.code,
            weight=excluded.weight,
            reason=excluded.reason,
            held=excluded.held,
            pending_sell=excluded.pending_sell,
            banned=excluded.banned,
            cash_skip=excluded.cash_skip,
            unconstrained=excluded.unconstrained,
            stretch_ok_first=excluded.stretch_ok_first,
            rebalance_today=excluded.rebalance_today,
            next_session=excluded.next_session,
            equity_end=excluded.equity_end,
            payload=excluded.payload
        """,
        (
            asof,
            instruction["action"],
            instruction.get("code"),
            float(instruction["weight"]),
            instruction["reason"],
            instruction.get("held"),
            instruction.get("pending_sell"),
            json.dumps(instruction.get("banned") or [], ensure_ascii=False),
            1 if instruction.get("cash_skip") else 0,
            instruction.get("unconstrained"),
            instruction.get("stretch_ok_first"),
            1 if instruction.get("rebalance_today") else 0,
            instruction.get("next_session"),
            instruction.get("equity_end"),
            json.dumps(instruction, ensure_ascii=False),
        ),
    )
    conn.execute("DELETE FROM candidates WHERE asof = ?", (asof,))

    children = instruction.get("children") or {}
    conn.execute("DELETE FROM child_instructions WHERE asof = ?", (asof,))
    for child in ("locked_daily", "strategy2"):
        if child not in children:
            continue
        item = children[child]
        conn.execute(
            """
            INSERT INTO child_instructions(asof, child, action, code, weight, reason, payload)
            VALUES (?, ?, ?, ?, ?, ?, ?)
            ON CONFLICT(asof, child) DO UPDATE SET
                action=excluded.action,
                code=excluded.code,
                weight=excluded.weight,
                reason=excluded.reason,
                payload=excluded.payload
            """,
            (
                asof,
                child,
                item["action"],
                item.get("code"),
                float(item["weight"]),
                item["reason"],
                json.dumps(item, ensure_ascii=False),
            ),
        )
        if child != "locked_daily":
            continue
        for locked_rank, row in enumerate(item.get("candidates") or [], start=1):
            conn.execute(
                """
                INSERT INTO candidates(
                    asof, rank, code, name, eligible, score, size, stretch,
                    change_20, trend_days, entry_vol, lead, banned, child
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                ON CONFLICT(asof, rank) DO UPDATE SET
                    code=excluded.code,
                    name=excluded.name,
                    eligible=excluded.eligible,
                    score=excluded.score,
                    size=excluded.size,
                    stretch=excluded.stretch,
                    change_20=excluded.change_20,
                    trend_days=excluded.trend_days,
                    entry_vol=excluded.entry_vol,
                    lead=excluded.lead,
                    banned=excluded.banned,
                    child=excluded.child
                """,
                (
                    asof,
                    900 + locked_rank,
                    row["code"],
                    row.get("name") or "",
                    1 if row.get("eligible") else 0,
                    row.get("score"),
                    row.get("size"),
                    row.get("stretch"),
                    row.get("change_20"),
                    row.get("trend_days"),
                    row.get("entry_vol"),
                    row.get("lead"),
                    1 if row.get("banned") else 0,
                    "locked_daily",
                ),
            )
    strategy2_children = children.get("strategy2") or {}
    strategy2_rows = instruction.get("fallback_candidates") or strategy2_children.get("candidates") or []
    primary_rows = instruction.get("primary_candidates") or []
    for rank, row in enumerate(strategy2_rows, start=1):
        conn.execute(
            """
            INSERT INTO candidates(
                asof, rank, code, name, eligible, score, size, pool, pullback, stretch,
                turn_up, above_exit, ma60_up, ret60, vol60, median_vol,
                vol_below_median, score_ready, change_20, trend_days,
                entry_vol, lead, banned, primary_entry, secondary_entry, buy_entry,
                secondary_wash, secondary_confirm, secondary_gap, secondary_gap_ok,
                secondary_fast_above, secondary_above_trend, child
            )
            VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
            """,
            (
                asof,
                rank,
                row["code"],
                row.get("name") or "",
                1 if row.get("eligible") else 0,
                row.get("score"),
                row.get("size"),
                1 if row.get("pool") else 0,
                row.get("pullback"),
                row.get("stretch"),
                None if row.get("turn_up") is None else 1 if row.get("turn_up") else 0,
                None if row.get("above_exit") is None else 1 if row.get("above_exit") else 0,
                None if row.get("ma60_up") is None else 1 if row.get("ma60_up") else 0,
                row.get("ret60"),
                row.get("vol60"),
                row.get("median_vol"),
                1 if row.get("vol_below_median") else 0,
                1 if row.get("score_ready") else 0,
                row.get("change_20"),
                row.get("trend_days"),
                row.get("entry_vol"),
                row.get("lead"),
                1 if row.get("banned") else 0,
                1 if row.get("primary_entry") else 0,
                1 if row.get("secondary_entry") else 0,
                1 if row.get("buy_entry") else 0,
                1 if row.get("secondary_wash") else 0,
                1 if row.get("secondary_confirm") else 0,
                row.get("secondary_gap"),
                1 if row.get("secondary_gap_ok") else 0,
                1 if row.get("secondary_fast_above") else 0,
                1 if row.get("secondary_above_trend") else 0,
                "strategy2",
            ),
        )
    for locked_rank, row in enumerate(primary_rows, start=1):
        conn.execute(
            """
            INSERT INTO candidates(
                asof, rank, code, name, eligible, score, size, stretch,
                change_20, trend_days, entry_vol, lead, banned, child
            ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
            ON CONFLICT(asof, rank) DO UPDATE SET
                code=excluded.code,
                name=excluded.name,
                eligible=excluded.eligible,
                score=excluded.score,
                size=excluded.size,
                stretch=excluded.stretch,
                change_20=excluded.change_20,
                trend_days=excluded.trend_days,
                entry_vol=excluded.entry_vol,
                lead=excluded.lead,
                banned=excluded.banned,
                child=excluded.child
            """,
            (
                asof,
                900 + locked_rank,
                row["code"],
                row.get("name") or "",
                1 if row.get("eligible") else 0,
                row.get("score"),
                row.get("size"),
                row.get("stretch"),
                row.get("change_20"),
                row.get("trend_days"),
                row.get("entry_vol"),
                row.get("lead"),
                1 if row.get("banned") else 0,
                "locked_daily",
            ),
        )
    conn.execute("DELETE FROM equity")
    for row in snapshot.get("equity") or []:
        if len(row) < 4:
            raise ValueError("组合净值记录必须包含日期、组合、主策略、2号补位")
        date, equity_value, locked_value, strategy2_value = row[0], row[1], row[2], row[3]
        benchmark_value = row[4] if len(row) > 4 else float(equity_value)
        conn.execute(
            "INSERT INTO equity(date, equity, locked_daily, strategy2, benchmark) VALUES (?, ?, ?, ?, ?)",
            (date, float(equity_value), float(locked_value), float(strategy2_value), float(benchmark_value)),
        )
    # verify_fills 只是模型指令与回测路径的一致性自检，不是前向/券商成交。
    conn.execute("DELETE FROM fills")
    for fill in snapshot.get("model_fill_checks") or snapshot.get("fills") or []:
        conn.execute(
            """
            INSERT INTO fills(instruction_asof, fill_date, expected_action, expected_code, actual, matched, note)
            VALUES (?, ?, ?, ?, ?, ?, ?)
            ON CONFLICT(instruction_asof) DO UPDATE SET
                fill_date=excluded.fill_date,
                expected_action=excluded.expected_action,
                expected_code=excluded.expected_code,
                actual=excluded.actual,
                matched=excluded.matched,
                note=excluded.note
            """,
            (
                fill["instruction_asof"],
                fill["fill_date"],
                fill["expected_action"],
                fill.get("expected_code"),
                fill.get("actual"),
                1 if fill["matched"] else 0,
                fill.get("note") or "",
            ),
        )
    # save_run 每次重建回测账本；模型自检同样只保留当前运行结果。
    conn.execute("DELETE FROM fills_detail")
    for row in snapshot.get("fills_detail") or []:
        conn.execute(
            """
            INSERT INTO fills_detail(child, date, code, side, shares, price, amount, commission, change_pct, pnl, pair_date, reason, trade_reason, strategy_source)
            VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
            """,
            (
                row["child"],
                row["date"],
                row["code"],
                row["side"],
                int(row["shares"]),
                float(row["price"]),
                float(row["amount"]),
                float(row["commission"]),
                None if row.get("change_pct") is None else float(row["change_pct"]),
                None if row.get("pnl") is None else float(row["pnl"]),
                row.get("pair_date"),
                row.get("reason") or "",
                row.get("trade_reason") or "",
                row.get("strategy_source") or "",
            ),
        )
    conn.execute("DELETE FROM closed_trades")
    for row in snapshot.get("closed_trades") or []:
        conn.execute(
            """
            INSERT INTO closed_trades(
                code, buy_date, sell_date, shares, buy_price, sell_price, change_pct, pnl, commission, child, reason
            ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
            """,
            (
                row["code"],
                row["buy_date"],
                row["sell_date"],
                int(row["shares"]),
                float(row["buy_price"]),
                float(row["sell_price"]),
                float(row["change_pct"]),
                float(row["pnl"]),
                float(row.get("commission") or 0.0),
                row.get("child") or "",
                row.get("reason") or "",
            ),
        )
    conn.execute("DELETE FROM guard_events")
    for row in snapshot.get("guard_events") or []:
        conn.execute(
            """
            INSERT INTO guard_events(
                date, signal_date, previous_code, previous_weight, code, weight,
                action, guard_applied, reason, layer, held, pending_exit,
                close, ma, threshold, stretch, max_stretch, payload
            ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
            """,
            (
                str(row["date"]),
                row.get("signal_date"),
                row.get("previous_code"),
                float(row.get("previous_weight") or 0.0),
                row.get("code"),
                float(row.get("weight") or 0.0),
                str(row["action"]),
                1 if row.get("guard_applied") else 0,
                str(row.get("reason") or ""),
                row.get("layer"),
                row.get("held"),
                row.get("pending_exit"),
                None if row.get("close") is None else float(row["close"]),
                None if row.get("ma") is None else float(row["ma"]),
                None if row.get("threshold") is None else float(row["threshold"]),
                None if row.get("stretch") is None else float(row["stretch"]),
                None if row.get("max_stretch") is None else float(row["max_stretch"]),
                json.dumps(row, ensure_ascii=False, sort_keys=True),
            ),
        )
    conn.execute("DELETE FROM guard_evaluations")
    for row in snapshot.get("guard_evaluations") or []:
        conn.execute(
            """
            INSERT INTO guard_evaluations(
                date, held, target_code, layer, condition, valid, equal_boundary,
                eligible, reason, pending_exit, close, ma, threshold, stretch,
                max_stretch, original_weight, effective_weight, payload
            ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
            """,
            (
                str(row["date"]),
                row.get("held"),
                row.get("target_code"),
                row.get("layer"),
                None if row.get("condition") is None else 1 if row["condition"] else 0,
                None if row.get("valid") is None else 1 if row["valid"] else 0,
                None if row.get("equal_boundary") is None else 1 if row["equal_boundary"] else 0,
                1 if row.get("eligible") else 0,
                str(row.get("reason") or ""),
                row.get("pending_exit"),
                None if row.get("close") is None else float(row["close"]),
                None if row.get("ma") is None else float(row["ma"]),
                None if row.get("threshold") is None else float(row["threshold"]),
                None if row.get("stretch") is None else float(row["stretch"]),
                None if row.get("max_stretch") is None else float(row["max_stretch"]),
                float(row.get("original_weight") or 0.0),
                float(row.get("effective_weight") or 0.0),
                json.dumps(row, ensure_ascii=False, sort_keys=True),
            ),
        )
    conn.execute("DELETE FROM guard_state")
    guard_state = snapshot.get("guard_state")
    if guard_state:
        conn.execute(
            """
            INSERT INTO guard_state(
                asof, code, protected, target_weight, signal_date,
                close, ma, threshold, stretch, reason, payload
            ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
            """,
            (
                str(guard_state["asof"]),
                guard_state.get("code"),
                1 if guard_state.get("protected") else 0,
                float(guard_state.get("target_weight") or 0.0),
                guard_state.get("signal_date"),
                None if guard_state.get("close") is None else float(guard_state["close"]),
                None if guard_state.get("ma") is None else float(guard_state["ma"]),
                None if guard_state.get("threshold") is None else float(guard_state["threshold"]),
                None if guard_state.get("stretch") is None else float(guard_state["stretch"]),
                str(guard_state.get("reason") or ""),
                json.dumps(guard_state, ensure_ascii=False, sort_keys=True),
            ),
        )
    conn.execute("DELETE FROM unfilled_actions")
    for row in snapshot.get("unfilled_actions") or []:
        conn.execute(
            """
            INSERT INTO unfilled_actions(
                date, code, side, reason, kind, target_weight,
                current_shares, blocked_by, status, next_available, payload
            ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
            """,
            (
                str(row["date"]),
                str(row["code"]),
                str(row["side"]),
                str(row.get("reason") or ""),
                str(row.get("kind") or ""),
                None if row.get("target_weight") is None else float(row["target_weight"]),
                None if row.get("current_shares") is None else int(row["current_shares"]),
                str(row.get("blocked_by") or ""),
                str(row.get("status") or ""),
                None if row.get("next_available") is None else str(row["next_available"]),
                json.dumps(row, ensure_ascii=False, sort_keys=True),
            ),
        )
    conn.commit()


def save_forward_fills(
    conn: sqlite3.Connection,
    fills: list[dict[str, Any]],
    *,
    config_fingerprint: str,
) -> None:
    """独立保存影子/券商成交；前向验证不得复用模型自检表。"""
    expected_fingerprint = str(config_fingerprint or "")
    if not expected_fingerprint:
        raise ValueError("保存前向成交必须提供config_fingerprint")
    for fill in fills:
        config_fingerprint = str(fill.get("config_fingerprint") or "")
        if config_fingerprint != expected_fingerprint:
            raise ValueError("前向成交的config_fingerprint与本次写入绑定不一致")
        conn.execute(
            """
            INSERT INTO forward_fills(
                instruction_asof, fill_date, code, side, shares, price, amount,
                commission, slippage_pct, config_fingerprint, source, payload
            ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
            ON CONFLICT(instruction_asof, fill_date, code, side) DO UPDATE SET
                shares=excluded.shares,
                price=excluded.price,
                amount=excluded.amount,
                commission=excluded.commission,
                slippage_pct=excluded.slippage_pct,
                config_fingerprint=excluded.config_fingerprint,
                source=excluded.source,
                payload=excluded.payload
            """,
            (
                str(fill["instruction_asof"]),
                str(fill["fill_date"]),
                str(fill["code"]),
                str(fill["side"]),
                int(fill["shares"]),
                float(fill["price"]),
                float(fill["amount"]),
                float(fill["commission"]),
                float(fill["slippage_pct"]),
                config_fingerprint,
                str(fill["source"]),
                json.dumps(fill, ensure_ascii=False, sort_keys=True),
            ),
        )
    conn.commit()


def _row_with_payload(row: sqlite3.Row) -> dict[str, Any]:
    """列字段覆盖 payload，兼容旧库缺少 action 等新字段。"""
    item = dict(row)
    payload = item.pop("payload", None)
    if payload:
        item = {**json.loads(payload), **item}
    return item


def load_latest(conn: sqlite3.Connection) -> dict[str, Any] | None:
    run = conn.execute("SELECT * FROM runs ORDER BY asof DESC LIMIT 1").fetchone()
    if run is None:
        return None
    instruction = conn.execute("SELECT * FROM instructions WHERE asof = ?", (run["asof"],)).fetchone()
    candidates = conn.execute(
        "SELECT * FROM candidates WHERE asof = ? ORDER BY rank", (run["asof"],)
    ).fetchall()
    children = conn.execute(
        "SELECT * FROM child_instructions WHERE asof = ? ORDER BY child", (run["asof"],)
    ).fetchall()
    fills = conn.execute("SELECT * FROM fills ORDER BY fill_date DESC, instruction_asof DESC").fetchall()
    forward_fills = conn.execute(
        """
        SELECT instruction_asof, fill_date, code, side, shares, price, amount,
               commission, slippage_pct, config_fingerprint, source, payload
        FROM forward_fills
        ORDER BY fill_date, instruction_asof, code, side
        """
    ).fetchall()
    equity = conn.execute(
        "SELECT date, equity, locked_daily, strategy2, benchmark FROM equity ORDER BY date"
    ).fetchall()
    history = conn.execute(
        """
        SELECT i.asof, i.action, i.code, i.weight, i.reason, i.equity_end
        FROM instructions i
        ORDER BY i.asof DESC
        """
    ).fetchall()
    fill_details = conn.execute(
        """
        SELECT id, child, date, code, side, shares, price, amount, commission, change_pct, pnl, pair_date, reason, trade_reason, strategy_source
        FROM fills_detail
        ORDER BY date DESC, id DESC
        """
    ).fetchall()
    closed = conn.execute(
        """
        SELECT code, buy_date, sell_date, shares, buy_price, sell_price, change_pct, pnl, commission, child, reason
        FROM closed_trades
        ORDER BY sell_date DESC, buy_date DESC, code
        """
    ).fetchall()
    guard_events = conn.execute(
        """
        SELECT date, signal_date, previous_code, previous_weight, code, weight,
               action, guard_applied, reason, layer, held, pending_exit,
               close, ma, threshold, stretch, max_stretch
        FROM guard_events
        ORDER BY date
        """
    ).fetchall()
    guard_evaluations = conn.execute(
        """
        SELECT date, held, target_code, layer, condition, valid, equal_boundary,
               eligible, reason, pending_exit, close, ma, threshold, stretch,
               max_stretch, original_weight, effective_weight, payload
        FROM guard_evaluations
        ORDER BY date
        """
    ).fetchall()
    guard_state = conn.execute("SELECT * FROM guard_state ORDER BY asof DESC LIMIT 1").fetchone()
    unfilled_actions = conn.execute(
        """
        SELECT date, code, side, reason, kind, target_weight, current_shares,
               blocked_by, status, next_available
        FROM unfilled_actions
        ORDER BY date, code, side, kind
        """
    ).fetchall()
    loaded = dict(instruction) if instruction else {}
    # 新字段先放进完整指令，旧库没有对应列时仍能读出来。
    if loaded.get("payload"):
        loaded = {**json.loads(loaded["payload"]), **loaded}
        loaded.pop("payload", None)
    return {
        "run": dict(run),
        "instruction": loaded,
        "candidates": [dict(row) for row in candidates],
        "children": {
            dict(row)["child"]: {**dict(row), **json.loads(dict(row)["payload"])}
            for row in children
        },
        "fills": [dict(row) for row in fills],
        "forward_fills": [dict(row) for row in forward_fills],
        "equity": [
            (row["date"], row["equity"], row["locked_daily"], row["strategy2"], row["benchmark"])
            for row in equity
        ],
        "history": [dict(row) for row in history],
        "closed_trades": [dict(row) for row in closed],
        "fills_detail": [dict(row) for row in fill_details],
        "guard_events": [dict(row) for row in guard_events],
        "guard_evaluations": [_row_with_payload(row) for row in guard_evaluations],
        "guard_state": dict(guard_state) if guard_state else None,
        "unfilled_actions": [dict(row) for row in unfilled_actions],
    }
