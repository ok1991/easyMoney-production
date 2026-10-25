"""Read the public JSONL snapshot file without internal strategy dependencies."""

from __future__ import annotations

import json
from pathlib import Path
from typing import Any


PUBLIC_ROOT = Path(__file__).resolve().parents[1]
SNAPSHOT_PATH = PUBLIC_ROOT / "state" / "public-snapshots.jsonl"


def read_snapshots(path: Path | None = None) -> list[dict[str, Any]]:
    target = path or SNAPSHOT_PATH
    if not target.exists():
        return []
    rows: list[dict[str, Any]] = []
    with target.open("r", encoding="utf-8") as handle:
        for line_number, line in enumerate(handle, start=1):
            if not line.strip():
                continue
            try:
                payload = json.loads(line)
            except json.JSONDecodeError as exc:
                raise ValueError(
                    f"公开快照第 {line_number} 行不是合法 JSON: {exc}"
                ) from exc
            if not isinstance(payload, dict):
                raise ValueError(f"公开快照第 {line_number} 行必须是 JSON object")
            rows.append(payload)
    return rows
