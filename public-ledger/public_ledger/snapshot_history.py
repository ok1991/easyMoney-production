"""Append daily facts without overwriting an already published observation."""

from __future__ import annotations

from typing import Any

from .launch import LAUNCH_DATE
from .snapshot_validation import (
    snapshot_without_display_only_fields,
    validate_public_payload,
    validate_snapshot_history,
)


def append_snapshot(
    rows: list[dict[str, Any]], snapshot: dict[str, Any], *,
    launch_date: str = LAUNCH_DATE,
) -> list[dict[str, Any]]:
    if rows:
        validate_snapshot_history(rows, launch_date=launch_date)
    validate_public_payload(snapshot, launch_date=launch_date)
    if rows:
        latest = rows[-1]["account"]["as_of"]
        as_of = snapshot["account"]["as_of"]
        if as_of < latest:
            raise RuntimeError("新快照日期早于已发布最新日期，停止发布")
        if as_of == latest:
            if snapshot_without_display_only_fields(
                snapshot
            ) != snapshot_without_display_only_fields(rows[-1]):
                raise RuntimeError("同日快照与已发布记录不同，停止覆盖；请显式更正")
            return list(rows)
    result = [*rows, snapshot]
    validate_snapshot_history(result, launch_date=launch_date)
    return result
