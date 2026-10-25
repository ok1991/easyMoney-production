"""Shared ordering rules for publicly visible fills."""

from __future__ import annotations

from collections.abc import Iterable, Mapping
from typing import Any


def _side_rank(fill: Mapping[str, Any]) -> int:
    side = str(fill.get("side") or "").upper()
    if side == "BUY":
        return 0
    if side == "SELL":
        return 1
    return 2


def sort_public_fills(fills: Iterable[Mapping[str, Any]]) -> list[dict[str, Any]]:
    """Sort new dates first, then BUY before SELL, preserving source order on ties."""
    ordered = list(enumerate(fills))
    ordered.sort(key=lambda pair: _side_rank(pair[1]))
    ordered.sort(key=lambda pair: str(pair[1].get("date") or ""), reverse=True)
    return [dict(fill) for _, fill in ordered]
