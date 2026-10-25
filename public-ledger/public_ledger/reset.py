"""Back up and reset the public ledger to a clean launch state."""

from __future__ import annotations

import argparse
import hashlib
import json
import os
import shutil
import sqlite3
import tempfile
from dataclasses import dataclass
from datetime import datetime, timezone
from decimal import Decimal, InvalidOperation, ROUND_HALF_UP
from pathlib import Path

from .db import Ledger, connect_readonly
from .launch import (
    INITIAL_CASH,
    LAUNCH_DATE,
    bootstrap_snapshot,
    parse_launch_date,
)


PUBLIC_ROOT = Path(__file__).resolve().parents[1]
DEFAULT_STATE_DIR = PUBLIC_ROOT / "state"
DEFAULT_INITIAL_CASH = INITIAL_CASH
_CENT = Decimal("0.01")


@dataclass(frozen=True)
class ResetResult:
    backup_dir: Path
    database_path: Path
    snapshot_path: Path
    as_of: str
    initial_cash: str


def _parse_as_of(value: str) -> str:
    return parse_launch_date(value)


def _parse_initial_cash(value: object) -> Decimal:
    try:
        amount = Decimal(str(value))
    except (InvalidOperation, ValueError) as exc:
        raise ValueError("initial_cash 必须是正数金额") from exc
    if not amount.is_finite() or amount <= 0:
        raise ValueError("initial_cash 必须是正数金额")
    return amount.quantize(_CENT, rounding=ROUND_HALF_UP)


def _sha256(path: Path) -> str:
    digest = hashlib.sha256()
    with path.open("rb") as handle:
        for chunk in iter(lambda: handle.read(1024 * 1024), b""):
            digest.update(chunk)
    return digest.hexdigest()


def _backup_sqlite(source: Path, target: Path) -> None:
    source_conn = sqlite3.connect(f"{source.resolve().as_uri()}?mode=ro", uri=True)
    target_conn = sqlite3.connect(target)
    try:
        source_conn.backup(target_conn)
        check = target_conn.execute("PRAGMA integrity_check").fetchone()
        if check is None or str(check[0]) != "ok":
            raise RuntimeError("SQLite 备份完整性检查失败")
    finally:
        target_conn.close()
        source_conn.close()


def _backup_state(state_dir: Path, as_of: str) -> Path:
    backups_dir = state_dir / "backups"
    backups_dir.mkdir(parents=True, exist_ok=True)
    stamp = datetime.now(timezone.utc).strftime("%Y%m%dT%H%M%S%fZ")
    backup_dir = backups_dir / f"prelaunch-{stamp}"
    suffix = 1
    while backup_dir.exists():
        backup_dir = backups_dir / f"prelaunch-{stamp}-{suffix}"
        suffix += 1
    backup_dir.mkdir()

    database = state_dir / "ledger.sqlite"
    snapshot = state_dir / "public-snapshots.jsonl"
    files: list[dict[str, object]] = []
    if database.exists():
        target = backup_dir / "ledger.sqlite"
        _backup_sqlite(database, target)
        files.append({"name": database.name, "size": target.stat().st_size, "sha256": _sha256(target)})
    if snapshot.exists():
        target = backup_dir / "public-snapshots.jsonl"
        shutil.copy2(snapshot, target)
        files.append({"name": snapshot.name, "size": target.stat().st_size, "sha256": _sha256(target)})

    manifest = {
        "created_at": datetime.now(timezone.utc).isoformat(),
        "reset_as_of": as_of,
        "launch_date": as_of,
        "initial_cash": str(INITIAL_CASH),
        "files": files,
    }
    (backup_dir / "manifest.json").write_text(
        json.dumps(manifest, ensure_ascii=False, indent=2) + "\n",
        encoding="utf-8",
        newline="\n",
    )
    return backup_dir


def _validate_staged_database(path: Path, as_of: str, initial_cash: Decimal) -> None:
    conn = connect_readonly(path)
    try:
        counts = {
            table: conn.execute(f"SELECT COUNT(*) FROM {table}").fetchone()[0]
            for table in (
                "cash",
                "daily_valuations",
                "position_snapshots",
                "positions",
                "instructions",
                "fills",
            )
        }
        meta = {
            str(row["key"]): str(row["value"])
            for row in conn.execute("SELECT key, value FROM meta").fetchall()
        }
        valuation = conn.execute(
            "SELECT date, cash, market_value, total_equity "
            "FROM daily_valuations"
        ).fetchone()
    finally:
        conn.close()

    expected_counts = {
        "cash": 1,
        "daily_valuations": 1,
        "position_snapshots": 1,
        "positions": 0,
        "instructions": 0,
        "fills": 0,
    }
    if counts != expected_counts:
        raise RuntimeError(f"重置后的表计数不符合预期: {counts}")
    if meta.get("initial_cash") != str(initial_cash):
        raise RuntimeError("重置后的初始资金不符合预期")
    if meta.get("launch_date") != as_of:
        raise RuntimeError("重置后的上线日期不符合预期")
    if meta.get("account_name") != "Public Ledger":
        raise RuntimeError("重置后的账户名不符合预期")
    expected_equity = float(initial_cash)
    if (
        valuation is None
        or str(valuation["date"]) != as_of
        or float(valuation["cash"]) != expected_equity
        or float(valuation["market_value"]) != 0.0
        or float(valuation["total_equity"]) != expected_equity
    ):
        raise RuntimeError("重置后的初始估值不符合预期")


def reset_state(
    state_dir: str | Path = DEFAULT_STATE_DIR,
    *,
    as_of: str | None = LAUNCH_DATE,
    initial_cash: object = DEFAULT_INITIAL_CASH,
) -> ResetResult:
    """Back up current files, then atomically install clean launch data."""
    target_dir = Path(state_dir).expanduser().resolve()
    target_dir.mkdir(parents=True, exist_ok=True)
    reset_day = _parse_as_of(as_of or LAUNCH_DATE)
    if reset_day != LAUNCH_DATE:
        raise ValueError(f"reset 只能使用固定上线日期 {LAUNCH_DATE}")
    amount = _parse_initial_cash(initial_cash)
    if amount != INITIAL_CASH:
        raise ValueError(f"reset 只能使用固定初始资金 {INITIAL_CASH}")
    backup_dir = _backup_state(target_dir, reset_day)

    with tempfile.TemporaryDirectory(prefix=".prelaunch-reset-", dir=target_dir) as temporary:
        stage_dir = Path(temporary)
        staged_db = stage_dir / "ledger.sqlite"
        with Ledger(staged_db) as ledger:
            ledger.set_launch_date(reset_day)
            ledger.set_initial_cash(reset_day, amount)
            ledger.conn.execute("PRAGMA wal_checkpoint(TRUNCATE)")

        _validate_staged_database(staged_db, reset_day, amount)
        staged_snapshot = stage_dir / "public-snapshots.jsonl"
        staged_snapshot.write_text(
            json.dumps(
                bootstrap_snapshot(reset_day, amount),
                ensure_ascii=False,
                separators=(",", ":"),
            )
            + "\n",
            encoding="utf-8",
            newline="\n",
        )

        database_path = target_dir / "ledger.sqlite"
        snapshot_path = target_dir / "public-snapshots.jsonl"
        for suffix in ("-wal", "-shm"):
            (target_dir / f"ledger.sqlite{suffix}").unlink(missing_ok=True)
        os.replace(staged_db, database_path)
        os.replace(staged_snapshot, snapshot_path)

    return ResetResult(
        backup_dir=backup_dir,
        database_path=database_path,
        snapshot_path=snapshot_path,
        as_of=reset_day,
        initial_cash=str(amount),
    )


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(
        prog="python -m public_ledger.reset",
        description="备份并重置 public-ledger 上线数据",
    )
    parser.add_argument(
        "--as-of",
        default=LAUNCH_DATE,
        help=f"上线日期；当前固定为 {LAUNCH_DATE}",
    )
    parser.add_argument(
        "--confirm",
        action="store_true",
        help="确认备份现有数据并清空公开账本",
    )
    args = parser.parse_args(argv)
    if not args.confirm:
        parser.error("重置会清空公开账本，请显式添加 --confirm")
    result = reset_state(as_of=args.as_of)
    print(
        json.dumps(
            {
                "backup_dir": str(result.backup_dir),
                "database_path": str(result.database_path),
                "snapshot_path": str(result.snapshot_path),
                "as_of": result.as_of,
                "initial_cash": result.initial_cash,
            },
            ensure_ascii=False,
        )
    )
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
