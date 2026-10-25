"""SQLite ledger with explicit write invariants.

The public page reads projections from :mod:`public_ledger.api`; this module
stores the facts and rejects inconsistent writes. Money is rounded to cents at
the write boundary and all dates are ISO ``YYYY-MM-DD`` strings.
"""

from __future__ import annotations

import re
import sqlite3
from collections.abc import Iterable
from contextlib import contextmanager
from datetime import date, datetime, timezone
from decimal import Decimal, InvalidOperation, ROUND_HALF_UP
from pathlib import Path
from typing import Any

COMMISSION_RATE = Decimal("0.00015")
LOT_SIZE = 100
SCHEMA_VERSION = 2

_CENT = Decimal("0.01")
_DATE_RE = re.compile(r"^\d{4}-\d{2}-\d{2}$")
_CODE_RE = re.compile(r"^\d{6}$")
_ACTIONS = {"BUY", "SELL", "HOLD", "CASH"}
_SIDES = {"BUY", "SELL"}
_STATUSES = {"PENDING", "PARTIAL", "FILLED", "CANCELLED", "EXPIRED"}
_SOURCES = {"shadow", "broker", "manual"}

SCHEMA_SQL = """
CREATE TABLE IF NOT EXISTS meta (
    key TEXT PRIMARY KEY,
    value TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS cash (
    date TEXT PRIMARY KEY,
    balance REAL NOT NULL CHECK (balance >= 0),
    created_at TEXT NOT NULL,
    updated_at TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS position_snapshots (
    asof TEXT PRIMARY KEY,
    source TEXT NOT NULL DEFAULT 'fill'
        CHECK (source IN ('initial', 'fill', 'snapshot', 'valuation')),
    created_at TEXT NOT NULL,
    updated_at TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS positions (
    asof TEXT NOT NULL,
    code TEXT NOT NULL,
    name TEXT NOT NULL,
    quantity INTEGER NOT NULL CHECK (quantity > 0 AND quantity % 100 = 0),
    avg_cost REAL NOT NULL CHECK (avg_cost >= 0),
    last_price REAL NOT NULL CHECK (last_price > 0),
    market_value REAL NOT NULL CHECK (market_value >= 0),
    source TEXT NOT NULL DEFAULT 'fill' CHECK (source IN ('fill', 'snapshot', 'valuation')),
    PRIMARY KEY (asof, code),
    CHECK (abs(market_value - quantity * last_price) < 0.011)
);

CREATE TABLE IF NOT EXISTS instructions (
    signal_date TEXT PRIMARY KEY,
    execute_date TEXT NOT NULL,
    action TEXT NOT NULL CHECK (action IN ('BUY', 'SELL', 'HOLD', 'CASH')),
    code TEXT,
    name TEXT,
    quantity INTEGER,
    status TEXT NOT NULL DEFAULT 'PENDING'
        CHECK (status IN ('PENDING', 'PARTIAL', 'FILLED', 'CANCELLED', 'EXPIRED')),
    note TEXT,
    created_at TEXT NOT NULL,
    updated_at TEXT NOT NULL,
    CHECK (execute_date >= signal_date),
    CHECK (quantity IS NULL OR (typeof(quantity) = 'integer' AND quantity > 0 AND quantity % 100 = 0)),
    CHECK (action IN ('HOLD', 'CASH') OR code IS NOT NULL),
    CHECK (action IN ('BUY', 'SELL') OR quantity IS NULL)
);

CREATE TABLE IF NOT EXISTS fills (
    fill_id INTEGER PRIMARY KEY AUTOINCREMENT,
    trade_date TEXT NOT NULL,
    code TEXT NOT NULL,
    name TEXT NOT NULL,
    side TEXT NOT NULL CHECK (side IN ('BUY', 'SELL')),
    quantity INTEGER NOT NULL CHECK (quantity > 0 AND quantity % 100 = 0),
    price REAL NOT NULL CHECK (price > 0),
    amount REAL NOT NULL CHECK (amount > 0),
    commission REAL NOT NULL CHECK (commission >= 0),
    cash_after REAL NOT NULL CHECK (cash_after >= 0),
    instruction_signal_date TEXT REFERENCES instructions(signal_date),
    source TEXT NOT NULL DEFAULT 'shadow' CHECK (source IN ('shadow', 'broker', 'manual')),
    external_id TEXT UNIQUE,
    created_at TEXT NOT NULL,
    CHECK (abs(amount - price * quantity) < 0.011),
    CHECK (abs(commission - amount * 0.00015) < 0.011)
);

CREATE INDEX IF NOT EXISTS fills_date_idx ON fills(trade_date);
CREATE INDEX IF NOT EXISTS fills_code_idx ON fills(code);

CREATE TABLE IF NOT EXISTS daily_valuations (
    date TEXT PRIMARY KEY,
    cash REAL NOT NULL CHECK (cash >= 0),
    market_value REAL NOT NULL CHECK (market_value >= 0),
    total_equity REAL NOT NULL CHECK (total_equity >= 0),
    created_at TEXT NOT NULL,
    updated_at TEXT NOT NULL,
    CHECK (abs(total_equity - (cash + market_value)) < 0.011)
);

PRAGMA user_version = 2;
"""


class LedgerNotInitializedError(RuntimeError):
    """Raised when a read-only consumer opens a database without the schema."""


def _now_iso() -> str:
    return datetime.now(timezone.utc).replace(microsecond=0).isoformat()


def _parse_date(value: Any, field: str = "date") -> str:
    text = str(value).strip()
    if not _DATE_RE.fullmatch(text):
        raise ValueError(f"{field} 必须是 YYYY-MM-DD")
    try:
        date.fromisoformat(text)
    except ValueError as exc:
        raise ValueError(f"{field} 不是有效日期: {text}") from exc
    return text


def _text(value: Any, field: str) -> str:
    text = str(value).strip()
    if not text:
        raise ValueError(f"{field} 不能为空")
    return text


def _code(value: Any) -> str:
    text = str(value).strip()
    if not _CODE_RE.fullmatch(text):
        raise ValueError("code 必须是六位数字")
    return text


def _decimal(value: Any, field: str) -> Decimal:
    try:
        number = Decimal(str(value))
    except (InvalidOperation, ValueError) as exc:
        raise ValueError(f"{field} 必须是数字") from exc
    if not number.is_finite():
        raise ValueError(f"{field} 必须是有限数字")
    return number


def _money(value: Any, field: str, *, allow_zero: bool = True) -> Decimal:
    number = _decimal(value, field).quantize(_CENT, rounding=ROUND_HALF_UP)
    if number < 0 or (number == 0 and not allow_zero):
        comparison = "大于 0" if not allow_zero else "不小于 0"
        raise ValueError(f"{field} 必须{comparison}")
    return number


def _price(value: Any) -> Decimal:
    number = _decimal(value, "price")
    if number <= 0:
        raise ValueError("price 必须大于 0")
    return number


def _quantity(value: Any) -> int:
    if isinstance(value, bool):
        raise ValueError("quantity 必须是整数")
    try:
        decimal_value = Decimal(str(value).strip())
    except (InvalidOperation, ValueError, AttributeError) as exc:
        raise ValueError("quantity 必须是整数") from exc
    if not decimal_value.is_finite() or decimal_value != decimal_value.to_integral_value():
        raise ValueError("quantity 必须是整数")
    number = int(decimal_value)
    if number <= 0 or number % LOT_SIZE:
        raise ValueError(f"quantity 必须是 {LOT_SIZE} 股的正整数倍")
    return number


def _action(value: Any) -> str:
    text = str(value).strip().upper()
    if text not in _ACTIONS:
        raise ValueError("action 只允许 BUY/SELL/HOLD/CASH")
    return text


def _side(value: Any) -> str:
    text = str(value).strip().upper()
    if text not in _SIDES:
        raise ValueError("side 只允许 BUY/SELL")
    return text


def _status(value: Any) -> str:
    text = str(value).strip().upper()
    if text not in _STATUSES:
        raise ValueError("status 非法")
    return text


def _source(value: Any) -> str:
    text = str(value).strip().lower()
    if text not in _SOURCES:
        raise ValueError("source 只允许 shadow/broker/manual")
    return text


def _amount(price: Decimal, quantity: int) -> Decimal:
    return (price * quantity).quantize(_CENT, rounding=ROUND_HALF_UP)


def _commission(amount: Decimal) -> Decimal:
    return (amount * COMMISSION_RATE).quantize(_CENT, rounding=ROUND_HALF_UP)


def _market_value(price: Decimal, quantity: int) -> Decimal:
    return (price * quantity).quantize(_CENT, rounding=ROUND_HALF_UP)


def connect_readonly(path: str | Path) -> sqlite3.Connection:
    """Open an existing ledger without write capability."""
    target = Path(path).expanduser().resolve()
    if not target.exists():
        raise FileNotFoundError(target)
    conn = sqlite3.connect(f"file:{target.as_posix()}?mode=ro", uri=True, timeout=5)
    try:
        conn.row_factory = sqlite3.Row
        conn.execute("PRAGMA foreign_keys = ON")
        conn.execute("PRAGMA query_only = ON")
        _assert_schema(conn)
    except Exception:
        conn.close()
        raise
    return conn


def _assert_schema(conn: sqlite3.Connection) -> None:
    tables = {
        str(row[0])
        for row in conn.execute(
            "SELECT name FROM sqlite_master WHERE type = 'table'"
        ).fetchall()
    }
    required = {
        "meta",
        "cash",
        "position_snapshots",
        "positions",
        "instructions",
        "fills",
        "daily_valuations",
    }
    if not required.issubset(tables):
        raise LedgerNotInitializedError("账本尚未初始化")


def _connect_readwrite(path: Path) -> sqlite3.Connection:
    conn = sqlite3.connect(path, timeout=5)
    conn.row_factory = sqlite3.Row
    conn.execute("PRAGMA foreign_keys = ON")
    conn.execute("PRAGMA busy_timeout = 5000")
    conn.execute("PRAGMA journal_mode = WAL")
    return conn


def _initialize_schema(path: Path) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    conn = _connect_readwrite(path)
    try:
        conn.executescript(SCHEMA_SQL)
        now = _now_iso()
        conn.execute(
            "INSERT INTO meta(key, value) VALUES('schema_version', ?) "
            "ON CONFLICT(key) DO UPDATE SET value = excluded.value",
            (str(SCHEMA_VERSION),),
        )
        conn.execute(
            "INSERT OR IGNORE INTO meta(key, value) VALUES('account_name', ?)",
            ("Public Ledger",),
        )
        conn.execute(
            "INSERT OR IGNORE INTO meta(key, value) VALUES('created_at', ?)",
            (now,),
        )
        conn.execute(
            "INSERT OR IGNORE INTO position_snapshots(asof, source, created_at, updated_at) "
            "SELECT asof, "
            "CASE WHEN MAX(source) = 'snapshot' THEN 'snapshot' "
            "WHEN MAX(source) = 'valuation' THEN 'valuation' ELSE 'fill' END, "
            "?, ? FROM positions GROUP BY asof",
            (now, now),
        )
        conn.commit()
    finally:
        conn.close()


class Ledger:
    """Validated write surface for one SQLite ledger file."""

    def __init__(self, db_path: str | Path, *, readonly: bool = False) -> None:
        self.path = Path(db_path).expanduser().resolve()
        self.readonly = bool(readonly)
        if self.readonly:
            self.conn = connect_readonly(self.path)
        else:
            _initialize_schema(self.path)
            self.conn = _connect_readwrite(self.path)
            self.conn.row_factory = sqlite3.Row

    def close(self) -> None:
        self.conn.close()

    def __enter__(self) -> "Ledger":
        return self

    def __exit__(self, exc_type, exc, tb) -> None:
        self.close()

    def _require_write(self) -> None:
        if self.readonly:
            raise PermissionError("账本以只读模式打开")

    @contextmanager
    def _transaction(self):
        self._require_write()
        try:
            self.conn.execute("BEGIN IMMEDIATE")
            yield
            self.conn.commit()
        except Exception:
            self.conn.rollback()
            raise

    def _meta(self, key: str, default: str | None = None) -> str | None:
        row = self.conn.execute("SELECT value FROM meta WHERE key = ?", (key,)).fetchone()
        return str(row["value"]) if row is not None else default

    def set_account_name(self, name: str) -> None:
        self._require_write()
        text = _text(name, "account_name")
        with self._transaction():
            self.conn.execute(
                "INSERT INTO meta(key, value) VALUES('account_name', ?) "
                "ON CONFLICT(key) DO UPDATE SET value = excluded.value",
                (text,),
            )

    def set_launch_date(self, asof: str) -> None:
        """Persist the first day that may appear in the public account."""
        self._require_write()
        day = _parse_date(asof, "launch_date")
        with self._transaction():
            self.conn.execute(
                "INSERT INTO meta(key, value) VALUES('launch_date', ?) "
                "ON CONFLICT(key) DO UPDATE SET value = excluded.value",
                (day,),
            )

    def set_daily_import_digest(self, digest: str) -> None:
        """Record the last successfully imported daily fact-file digest."""
        self._require_write()
        text = str(digest).strip().lower()
        if len(text) != 64 or any(char not in "0123456789abcdef" for char in text):
            raise ValueError("daily_import_digest 必须是 64 位十六进制 SHA-256")
        with self._transaction():
            self.conn.execute(
                "INSERT INTO meta(key, value) VALUES('daily_import_digest', ?) "
                "ON CONFLICT(key) DO UPDATE SET value = excluded.value",
                (text,),
            )

    def set_initial_cash(self, asof: str, amount: Any) -> dict[str, Any]:
        """Seed the ledger once. Existing cash history is never overwritten."""
        self._require_write()
        day = _parse_date(asof, "asof")
        balance = _money(amount, "amount", allow_zero=False)
        with self._transaction():
            if self.conn.execute("SELECT 1 FROM cash LIMIT 1").fetchone() is not None:
                raise ValueError("现金账本已存在，不能用初始资金覆盖")
            now = _now_iso()
            self.conn.execute(
                "INSERT INTO cash(date, balance, created_at, updated_at) VALUES(?, ?, ?, ?)",
                (day, float(balance), now, now),
            )
            self.conn.execute(
                "INSERT INTO position_snapshots(asof, source, created_at, updated_at) "
                "VALUES(?, 'initial', ?, ?)",
                (day, now, now),
            )
            self.conn.execute(
                "INSERT INTO daily_valuations(date, cash, market_value, total_equity, created_at, updated_at) "
                "VALUES(?, ?, 0, ?, ?, ?)",
                (day, float(balance), float(balance), now, now),
            )
            self.conn.execute(
                "INSERT INTO meta(key, value) VALUES('initial_cash', ?) "
                "ON CONFLICT(key) DO UPDATE SET value = excluded.value",
                (str(balance),),
            )
        return {"date": day, "cash": float(balance)}

    def record_instruction(
        self,
        signal_date: str,
        execute_date: str,
        action: str,
        code: str | None = None,
        name: str | None = None,
        quantity: Any | None = None,
        *,
        status: str = "PENDING",
        note: str | None = None,
    ) -> dict[str, Any]:
        """Write one next-open instruction; signal_date is the idempotency key."""
        self._require_write()
        signal = _parse_date(signal_date, "signal_date")
        execute = _parse_date(execute_date, "execute_date")
        if execute < signal:
            raise ValueError("execute_date 不能早于 signal_date")
        act = _action(action)
        code_text = _code(code) if code is not None else None
        name_text = _text(name, "name") if name is not None else None
        if act in {"BUY", "SELL"} and code_text is None:
            raise ValueError("BUY/SELL 指令必须提供 code")
        if act in {"BUY", "SELL"} and name_text is None:
            raise ValueError("BUY/SELL 指令必须提供 name")
        qty = _quantity(quantity) if quantity is not None else None
        status_text = _status(status)
        if act in {"BUY", "SELL"} and qty is None:
            raise ValueError("BUY/SELL 指令必须提供 quantity")
        if act in {"HOLD", "CASH"} and qty is not None:
            raise ValueError("HOLD/CASH 指令不能带 quantity")
        if act == "CASH" and (code_text is not None or name_text is not None):
            raise ValueError("CASH 指令不能带标的")
        note_text = str(note).strip() if note is not None else None
        now = _now_iso()

        with self._transaction():
            existing = self.conn.execute(
                "SELECT * FROM instructions WHERE signal_date = ?", (signal,)
            ).fetchone()
            if existing is not None:
                expected = {
                    "execute_date": execute,
                    "action": act,
                    "code": code_text,
                    "name": name_text,
                    "quantity": qty,
                    "note": note_text,
                }
                actual = {key: existing[key] for key in expected}
                if actual == expected:
                    return dict(existing)
                raise ValueError("同一 signal_date 的指令内容不一致")
            self.conn.execute(
                "INSERT INTO instructions("
                "signal_date, execute_date, action, code, name, quantity, status, note, created_at, updated_at"
                ") VALUES(?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
                (signal, execute, act, code_text, name_text, qty, status_text, note_text, now, now),
            )
        return self._instruction(signal)

    def update_instruction_status(self, signal_date: str, status: str) -> dict[str, Any]:
        self._require_write()
        signal = _parse_date(signal_date, "signal_date")
        status_text = _status(status)
        with self._transaction():
            instruction = self.conn.execute(
                "SELECT * FROM instructions WHERE signal_date = ?", (signal,)
            ).fetchone()
            if instruction is None:
                raise ValueError("指令不存在")
            current = str(instruction["status"])
            if current in {"FILLED", "CANCELLED", "EXPIRED"} and status_text != current:
                raise ValueError("已结束指令不能重新打开")

            filled = int(
                self.conn.execute(
                    "SELECT COALESCE(SUM(quantity), 0) FROM fills "
                    "WHERE instruction_signal_date = ?",
                    (signal,),
                ).fetchone()[0]
            )
            target = instruction["quantity"]
            if str(instruction["action"]) in {"BUY", "SELL"}:
                if status_text == "FILLED" and (target is None or filled < int(target)):
                    raise ValueError("成交数量不足，不能标记 FILLED")
                if status_text == "PARTIAL" and (
                    target is None or filled <= 0 or filled >= int(target)
                ):
                    raise ValueError("没有部分成交事实，不能标记 PARTIAL")
                if status_text == "PENDING" and filled > 0:
                    raise ValueError("已有成交的指令不能回到 PENDING")

            self.conn.execute(
                "UPDATE instructions SET status = ?, updated_at = ? WHERE signal_date = ?",
                (status_text, _now_iso(), signal),
            )
        return self._instruction(signal)

    def _instruction(self, signal_date: str) -> dict[str, Any]:
        row = self.conn.execute(
            "SELECT * FROM instructions WHERE signal_date = ?", (signal_date,)
        ).fetchone()
        if row is None:
            raise ValueError("指令不存在")
        return dict(row)

    def _cash_before(self, trade_date: str) -> sqlite3.Row:
        later = self._later_ledger_fact(trade_date)
        if later is not None and later["day"] is not None:
            raise ValueError("不能向已有后续账本记录的日期倒序写入成交")
        row = self.conn.execute(
            "SELECT * FROM cash WHERE date <= ? ORDER BY date DESC LIMIT 1", (trade_date,)
        ).fetchone()
        if row is None:
            raise ValueError("现金账本为空，请先 set_initial_cash")
        return row

    def _later_ledger_fact(self, day: str) -> sqlite3.Row:
        return self.conn.execute(
            "SELECT MIN(day) AS day FROM ("
            "SELECT date AS day FROM cash WHERE date > ? "
            "UNION ALL SELECT asof FROM position_snapshots WHERE asof > ? "
            "UNION ALL SELECT date FROM daily_valuations WHERE date > ? "
            "UNION ALL SELECT trade_date FROM fills WHERE trade_date > ?"
            ")",
            (day, day, day, day),
        ).fetchone()

    def _positions_before(self, trade_date: str) -> dict[str, dict[str, Any]]:
        row = self.conn.execute(
            "SELECT MAX(asof) AS day FROM position_snapshots WHERE asof <= ?",
            (trade_date,),
        ).fetchone()
        if row is None or row["day"] is None:
            return {}
        rows = self.conn.execute(
            "SELECT * FROM positions WHERE asof = ?", (row["day"],)
        ).fetchall()
        return {str(item["code"]): dict(item) for item in rows}

    def record_fill(
        self,
        trade_date: str,
        code: str,
        name: str,
        side: str,
        quantity: Any,
        price: Any,
        *,
        instruction_signal_date: str | None = None,
        source: str = "shadow",
        external_id: str | None = None,
    ) -> dict[str, Any]:
        """Write one fill, update cash and the same-day position snapshot.

        ``shadow`` fills must be linked to an instruction. ``broker`` and
        ``manual`` fills may be unlinked for reconciliation/import.
        """
        self._require_write()
        day = _parse_date(trade_date, "trade_date")
        code_text = _code(code)
        name_text = _text(name, "name")
        side_text = _side(side)
        qty = _quantity(quantity)
        price_value = _price(price)
        amount = _amount(price_value, qty)
        commission = _commission(amount)
        source_text = _source(source)
        instruction_key = (
            _parse_date(instruction_signal_date, "instruction_signal_date")
            if instruction_signal_date is not None
            else None
        )
        external = str(external_id).strip() if external_id is not None else None
        if external == "":
            raise ValueError("external_id 不能为空字符串")
        if source_text == "shadow" and instruction_key is None:
            raise ValueError("shadow 成交必须绑定 instruction_signal_date")

        with self._transaction():
            if external is not None:
                duplicate = self.conn.execute(
                    "SELECT * FROM fills WHERE external_id = ?", (external,)
                ).fetchone()
                if duplicate is not None:
                    same = (
                        duplicate["trade_date"] == day
                        and duplicate["code"] == code_text
                        and duplicate["side"] == side_text
                        and int(duplicate["quantity"]) == qty
                        and abs(float(duplicate["price"]) - float(price_value)) < 1e-9
                        and abs(float(duplicate["amount"]) - float(amount)) < 1e-9
                        and abs(float(duplicate["commission"]) - float(commission)) < 1e-9
                        and duplicate["instruction_signal_date"] == instruction_key
                        and duplicate["source"] == source_text
                    )
                    if same:
                        return dict(duplicate)
                    raise ValueError("external_id 已存在且内容不一致")

            instruction = None
            if instruction_key is not None:
                instruction = self.conn.execute(
                    "SELECT * FROM instructions WHERE signal_date = ?", (instruction_key,)
                ).fetchone()
                if instruction is None:
                    raise ValueError("绑定的指令不存在")
                if instruction["status"] in {"FILLED", "CANCELLED", "EXPIRED"}:
                    raise ValueError("绑定指令已结束，不能继续成交")
                if instruction["action"] not in {"BUY", "SELL"}:
                    raise ValueError("HOLD/CASH 指令不能产生成交")
                if instruction["action"] != side_text:
                    raise ValueError("成交方向与指令 action 不一致")
                if str(instruction["code"]) != code_text:
                    raise ValueError("成交代码与指令 code 不一致")
                if str(instruction["execute_date"]) != day:
                    raise ValueError("成交日期必须等于指令 execute_date")
                if instruction["quantity"] is not None:
                    filled = self.conn.execute(
                        "SELECT COALESCE(SUM(quantity), 0) AS qty FROM fills "
                        "WHERE instruction_signal_date = ?",
                        (instruction_key,),
                    ).fetchone()["qty"]
                    if int(filled) + qty > int(instruction["quantity"]):
                        raise ValueError("成交数量超过指令数量")

            cash_row = self._cash_before(day)
            snapshot = self.conn.execute(
                "SELECT source FROM position_snapshots WHERE asof = ?", (day,)
            ).fetchone()
            if (
                snapshot is not None
                and snapshot["source"] == "snapshot"
                and self.conn.execute(
                    "SELECT 1 FROM fills WHERE trade_date = ? LIMIT 1", (day,)
                ).fetchone() is None
            ):
                raise ValueError("同日已有券商持仓快照，不能与成交混写")

            positions = self._positions_before(day)
            if side_text == "SELL":
                held = positions.get(code_text)
                if held is None or int(held["quantity"]) < qty:
                    raise ValueError("卖出数量超过当前持仓")

            old_cash = _money(cash_row["balance"], "cash")
            if side_text == "BUY":
                new_cash = old_cash - amount - commission
            else:
                new_cash = old_cash + amount - commission
            if new_cash < 0:
                raise ValueError("买入后现金为负")

            now = _now_iso()
            if cash_row["date"] == day:
                self.conn.execute(
                    "UPDATE cash SET balance = ?, updated_at = ? WHERE date = ?",
                    (float(new_cash), now, day),
                )
            else:
                self.conn.execute(
                    "INSERT INTO cash(date, balance, created_at, updated_at) VALUES(?, ?, ?, ?)",
                    (day, float(new_cash), now, now),
                )

            if side_text == "BUY":
                old_qty = int(positions.get(code_text, {}).get("quantity", 0))
                old_avg = float(positions.get(code_text, {}).get("avg_cost", 0.0))
                new_qty = old_qty + qty
                new_avg = ((old_qty * old_avg) + float(amount) + float(commission)) / new_qty
                positions[code_text] = {
                    "code": code_text,
                    "name": name_text,
                    "quantity": new_qty,
                    "avg_cost": round(new_avg, 6),
                    "last_price": float(price_value),
                    "market_value": float(_market_value(price_value, new_qty)),
                }
            else:
                held = positions[code_text]
                new_qty = int(held["quantity"]) - qty
                if new_qty == 0:
                    positions.pop(code_text)
                else:
                    positions[code_text] = {
                        **held,
                        "quantity": new_qty,
                        "last_price": float(price_value),
                        "market_value": float(_market_value(price_value, new_qty)),
                    }

            self.conn.execute("DELETE FROM positions WHERE asof = ?", (day,))
            self.conn.execute(
                "INSERT INTO position_snapshots(asof, source, created_at, updated_at) "
                "VALUES(?, 'fill', ?, ?) "
                "ON CONFLICT(asof) DO UPDATE SET source = excluded.source, "
                "updated_at = excluded.updated_at",
                (day, now, now),
            )
            for item in positions.values():
                self.conn.execute(
                    "INSERT INTO positions(asof, code, name, quantity, avg_cost, last_price, market_value, source) "
                    "VALUES(?, ?, ?, ?, ?, ?, ?, 'fill')",
                    (
                        day,
                        item["code"],
                        item["name"],
                        int(item["quantity"]),
                        float(item["avg_cost"]),
                        float(item["last_price"]),
                        float(item["market_value"]),
                    ),
                )

            cursor = self.conn.execute(
                "INSERT INTO fills("
                "trade_date, code, name, side, quantity, price, amount, commission, cash_after, "
                "instruction_signal_date, source, external_id, created_at"
                ") VALUES(?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
                (
                    day,
                    code_text,
                    name_text,
                    side_text,
                    qty,
                    float(price_value),
                    float(amount),
                    float(commission),
                    float(new_cash),
                    instruction_key,
                    source_text,
                    external,
                    now,
                ),
            )
            fill_id = int(cursor.lastrowid)

            market = sum(
                (Decimal(str(item["market_value"])) for item in positions.values()),
                Decimal("0"),
            )
            total_equity = new_cash + market
            self.conn.execute(
                "INSERT INTO daily_valuations("
                "date, cash, market_value, total_equity, created_at, updated_at"
                ") VALUES(?, ?, ?, ?, ?, ?) "
                "ON CONFLICT(date) DO UPDATE SET cash = excluded.cash, "
                "market_value = excluded.market_value, "
                "total_equity = excluded.total_equity, updated_at = excluded.updated_at",
                (
                    day,
                    float(new_cash),
                    float(market),
                    float(total_equity),
                    now,
                    now,
                ),
            )

            if instruction is not None:
                filled = self.conn.execute(
                    "SELECT COALESCE(SUM(quantity), 0) AS qty FROM fills "
                    "WHERE instruction_signal_date = ?",
                    (instruction_key,),
                ).fetchone()["qty"]
                target = instruction["quantity"]
                next_status = "FILLED" if target is None or int(filled) >= int(target) else "PARTIAL"
                self.conn.execute(
                    "UPDATE instructions SET status = ?, updated_at = ? WHERE signal_date = ?",
                    (next_status, now, instruction_key),
                )

        row = self.conn.execute("SELECT * FROM fills WHERE fill_id = ?", (fill_id,)).fetchone()
        return dict(row)

    def record_valuation(self, asof: str, prices: dict[str, Any] | None = None) -> dict[str, Any]:
        """Materialize one day's real total assets from cash + positions."""
        self._require_write()
        day = _parse_date(asof, "asof")
        cash_row = self.conn.execute(
            "SELECT * FROM cash WHERE date <= ? ORDER BY date DESC LIMIT 1", (day,)
        ).fetchone()
        if cash_row is None:
            raise ValueError("现金账本为空，不能生成估值")
        positions = self._positions_before(day)
        price_map = self._prices(prices, positions)
        market = Decimal("0")
        for code, item in positions.items():
            market += _market_value(price_map[code], int(item["quantity"]))
        cash_value = _money(cash_row["balance"], "cash")
        total = cash_value + market
        now = _now_iso()
        with self._transaction():
            self.conn.execute("DELETE FROM positions WHERE asof = ?", (day,))
            self.conn.execute(
                "INSERT INTO position_snapshots(asof, source, created_at, updated_at) "
                "VALUES(?, 'valuation', ?, ?) "
                "ON CONFLICT(asof) DO UPDATE SET source = "
                "CASE WHEN position_snapshots.source = 'snapshot' THEN 'snapshot' "
                "ELSE 'valuation' END, "
                "updated_at = excluded.updated_at",
                (day, now, now),
            )
            for code, item in positions.items():
                self.conn.execute(
                    "INSERT INTO positions(asof, code, name, quantity, avg_cost, last_price, market_value, source) "
                    "VALUES(?, ?, ?, ?, ?, ?, ?, 'valuation')",
                    (
                        day,
                        code,
                        item["name"],
                        int(item["quantity"]),
                        float(item["avg_cost"]),
                        float(price_map[code]),
                        float(_market_value(price_map[code], int(item["quantity"]))),
                    ),
                )
            self.conn.execute(
                "INSERT INTO daily_valuations(date, cash, market_value, total_equity, created_at, updated_at) "
                "VALUES(?, ?, ?, ?, ?, ?) "
                "ON CONFLICT(date) DO UPDATE SET cash = excluded.cash, market_value = excluded.market_value, "
                "total_equity = excluded.total_equity, updated_at = excluded.updated_at",
                (day, float(cash_value), float(market), float(total), now, now),
            )
        return {
            "date": day,
            "cash": float(cash_value),
            "market_value": float(market),
            "total_equity": float(total),
        }

    def _prices(
        self, prices: dict[str, Any] | None, positions: dict[str, dict[str, Any]]
    ) -> dict[str, Decimal]:
        supplied = prices or {}
        unknown = set(supplied) - set(positions)
        if unknown:
            raise ValueError(f"估值价格包含未持仓代码: {sorted(unknown)}")
        result: dict[str, Decimal] = {}
        for code, item in positions.items():
            value = supplied.get(code, item["last_price"])
            result[code] = _price(value)
        return result

    def record_daily_snapshot(
        self,
        asof: str,
        cash_balance: Any,
        positions: Iterable[dict[str, Any]],
        *,
        prices: dict[str, Any] | None = None,
    ) -> dict[str, Any]:
        """Import a broker/manual end-of-day snapshot.

        This path is deliberately not mixed with same-day fills. Use it for the
        initial position or a reconciliation snapshot, then continue with
        ``record_fill`` on later sessions.
        """
        self._require_write()
        day = _parse_date(asof, "asof")
        cash_value = _money(cash_balance, "cash_balance")
        cleaned = self._clean_snapshot(positions)
        if self.conn.execute(
            "SELECT 1 FROM fills WHERE trade_date = ? LIMIT 1", (day,)
        ).fetchone() is not None:
            raise ValueError("同日已有成交，不能用快照覆盖")
        later = self._later_ledger_fact(day)
        if later is not None and later["day"] is not None:
            raise ValueError("不能向已有后续账本记录的日期倒插快照")
        price_map = self._prices(prices, cleaned)
        market = sum(
            (_market_value(price_map[code], int(item["quantity"])) for code, item in cleaned.items()),
            Decimal("0"),
        )
        total = cash_value + market
        now = _now_iso()
        with self._transaction():
            self.conn.execute(
                "INSERT INTO cash(date, balance, created_at, updated_at) VALUES(?, ?, ?, ?) "
                "ON CONFLICT(date) DO UPDATE SET balance = excluded.balance, updated_at = excluded.updated_at",
                (day, float(cash_value), now, now),
            )
            self.conn.execute("DELETE FROM positions WHERE asof = ?", (day,))
            self.conn.execute(
                "INSERT INTO position_snapshots(asof, source, created_at, updated_at) "
                "VALUES(?, 'snapshot', ?, ?) "
                "ON CONFLICT(asof) DO UPDATE SET source = excluded.source, "
                "updated_at = excluded.updated_at",
                (day, now, now),
            )
            for item in cleaned.values():
                self.conn.execute(
                    "INSERT INTO positions(asof, code, name, quantity, avg_cost, last_price, market_value, source) "
                    "VALUES(?, ?, ?, ?, ?, ?, ?, 'snapshot')",
                    (
                        day,
                        item["code"],
                        item["name"],
                        int(item["quantity"]),
                        float(item["avg_cost"]),
                        float(price_map[item["code"]]),
                        float(_market_value(price_map[item["code"]], int(item["quantity"]))),
                    ),
                )
            self.conn.execute(
                "INSERT INTO daily_valuations(date, cash, market_value, total_equity, created_at, updated_at) "
                "VALUES(?, ?, ?, ?, ?, ?) "
                "ON CONFLICT(date) DO UPDATE SET cash = excluded.cash, market_value = excluded.market_value, "
                "total_equity = excluded.total_equity, updated_at = excluded.updated_at",
                (day, float(cash_value), float(market), float(total), now, now),
            )
        return {
            "date": day,
            "cash": float(cash_value),
            "market_value": float(market),
            "total_equity": float(total),
            "positions": list(cleaned.values()),
        }

    def _clean_snapshot(self, positions: Iterable[dict[str, Any]]) -> dict[str, dict[str, Any]]:
        cleaned: dict[str, dict[str, Any]] = {}
        for item in positions:
            code = _code(item.get("code"))
            if code in cleaned:
                raise ValueError(f"持仓代码重复: {code}")
            name = _text(item.get("name"), "name")
            quantity = _quantity(item.get("quantity"))
            avg_cost = _money(item.get("avg_cost", 0), "avg_cost")
            last_price = _price(item.get("last_price"))
            cleaned[code] = {
                "code": code,
                "name": name,
                "quantity": quantity,
                "avg_cost": float(avg_cost),
                "last_price": float(last_price),
                "market_value": float(_market_value(last_price, quantity)),
            }
        return cleaned

    def snapshot(self, *, as_of: str | None = None, fill_days: int = 365) -> dict[str, Any]:
        """Convenience method for callers that already have a write handle."""
        from .api import public_snapshot

        return public_snapshot(self.path, as_of=as_of, fill_days=fill_days)
