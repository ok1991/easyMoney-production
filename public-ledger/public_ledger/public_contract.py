"""Shared guardrails for every public API or static-page payload."""

from __future__ import annotations

import math
import re
from typing import Any


class PublicContractError(RuntimeError):
    """Raised when a public payload contains internal or machine-local data."""


FORBIDDEN_PUBLIC_KEY_PARTS = frozenset(
    {
        "backtest",
        "candidate",
        "candidates",
        "config_fingerprint",
        "factor",
        "guard",
        "instruction_signal_date",
        "note",
        "reason",
        "score",
        "source",
        "strategy",
        "stretch",
        "target_weight",
        "threshold",
        "weight",
    }
)
SENSITIVE_VALUE_PARTS = ("strategy3", "strategy4", "sqlite", ".env", "api key", "token")

_WINDOWS_ABSOLUTE_PATH = re.compile(
    r"(?i)(?:^|[^a-z0-9])(?:[a-z]:[\\/])"
)
_WINDOWS_UNC_PATH = re.compile(r"(?:^|[\s\"'=])\\\\[^\\\s]+[\\/]")
_LOCAL_FILE_URI = re.compile(r"(?i)(?:^|[\s\"'=])file:")
# URL 中的 ://、相对路径中的 / 和 ./、../ 不计入，其余以 / 开头的 token 视为绝对路径。
_POSIX_ABSOLUTE_PATH = re.compile(r"(?<![a-z0-9:/.])/(?!/)", re.IGNORECASE)


def _normalize_key(value: Any) -> str:
    return re.sub(r"[^a-z0-9]+", "_", str(value).lower()).strip("_")


def _contains_forbidden_key_part(key: str) -> bool:
    for forbidden in FORBIDDEN_PUBLIC_KEY_PARTS:
        if (
            key == forbidden
            or key.startswith(f"{forbidden}_")
            or key.endswith(f"_{forbidden}")
            or f"_{forbidden}_" in key
        ):
            return True
    return False


def _contains_local_absolute_path(value: str) -> bool:
    return bool(
        _LOCAL_FILE_URI.search(value)
        or _WINDOWS_ABSOLUTE_PATH.search(value)
        or _WINDOWS_UNC_PATH.search(value)
        or _POSIX_ABSOLUTE_PATH.search(value)
    )


def assert_public_contract(value: Any, *, context: str = "公开数据") -> None:
    """Reject internal fields, local paths and sensitive value markers."""
    if isinstance(value, dict):
        for key, item in value.items():
            normalized = _normalize_key(key)
            if _contains_forbidden_key_part(normalized):
                raise PublicContractError(f"{context}包含内部字段: {key}")
            if _contains_local_absolute_path(str(key)):
                raise PublicContractError(f"{context}包含本机绝对路径")
            assert_public_contract(item, context=context)
        return
    if isinstance(value, list):
        for item in value:
            assert_public_contract(item, context=context)
        return
    if isinstance(value, float) and not math.isfinite(value):
        raise PublicContractError(f"{context}包含非有限数值")
    if not isinstance(value, str):
        return

    if _contains_local_absolute_path(value):
        raise PublicContractError(f"{context}包含本机绝对路径")
    lowered = value.lower()
    if any(part in lowered for part in SENSITIVE_VALUE_PARTS):
        raise PublicContractError(f"{context}包含敏感标识")
