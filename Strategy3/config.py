"""Strategy3 execution endpoint configuration."""

from __future__ import annotations

import hashlib
import json
from pathlib import Path
from typing import Any

import yaml

ROOT = Path(__file__).resolve().parent
CONFIG_PATH = ROOT / "config.yaml"
LOCKED20_FALLBACK_SPEC_PATH = ROOT / "strategy" / "locked20_fallback_v2_preregistration.json"
THIRD_CHOICE_SPEC_PATH = ROOT / "strategy" / "third_choice_601988_preregistration.json"


def _load_yaml(path: Path) -> dict[str, Any]:
    payload = yaml.safe_load(path.read_text(encoding="utf-8"))
    if not isinstance(payload, dict):
        raise ValueError(f"配置必须是对象: {path}")
    return payload


def _clean_universe(config: dict[str, Any]) -> None:
    codes = config.get("universe", {}).get("codes")
    if not isinstance(codes, list) or not codes:
        raise ValueError("universe.codes 不能为空")
    cleaned: list[str] = []
    names: dict[str, str] = {}
    seen: set[str] = set()
    for item in codes:
        if isinstance(item, dict):
            value = str(item.get("code", "")).strip()
            name = str(item.get("name", "")).strip()
        else:
            value, name = str(item).strip(), ""
        if not value.isdigit() or len(value) != 6:
            raise ValueError(f"股票代码必须是6位数字: {item}")
        if value in seen:
            raise ValueError(f"股票代码重复: {value}")
        seen.add(value)
        cleaned.append(value)
        if name:
            names[value] = name
    config["universe"]["codes"] = cleaned
    config["universe"]["names"] = names


def load_config(path: Path | None = None) -> dict[str, Any]:
    target = path or CONFIG_PATH
    if not target.exists():
        raise FileNotFoundError(f"缺少配置: {target}")
    config = _load_yaml(target)
    _clean_universe(config)
    return config


def universe_codes(config: dict[str, Any] | None = None) -> list[str]:
    return list((config or load_config())["universe"]["codes"])


def universe_names(config: dict[str, Any] | None = None) -> dict[str, str]:
    cfg = config or load_config()
    return {str(code): str(name) for code, name in cfg["universe"]["names"].items()}


def display_names(config: dict[str, Any] | None = None) -> dict[str, str]:
    """页面展示名 = 主股票池 + 兜底策略，避免601988只显示代码。"""
    cfg = config or load_config()
    names = universe_names(cfg)
    third = cfg.get("third_choice")
    if isinstance(third, dict):
        code, name = str(third.get("code", "")), str(third.get("name", ""))
        if code and name:
            names[code] = name
    return names


def load_locked20_fallback_spec(path: Path | None = None) -> dict[str, Any]:
    target = path or LOCKED20_FALLBACK_SPEC_PATH
    if not target.exists():
        raise FileNotFoundError(f"缺少locked20 fallback预登记: {target}")
    payload = json.loads(target.read_text(encoding="utf-8"))
    if not isinstance(payload, dict):
        raise ValueError("locked20 fallback预登记必须是对象")
    return payload


def load_third_choice_spec(path: Path | None = None) -> dict[str, Any]:
    target = path or THIRD_CHOICE_SPEC_PATH
    if not target.exists():
        raise FileNotFoundError(f"缺少601988兜底策略预登记: {target}")
    payload = json.loads(target.read_text(encoding="utf-8"))
    if not isinstance(payload, dict):
        raise ValueError("601988兜底策略预登记必须是对象")
    return payload


def locked20_fallback_fingerprint(config: dict[str, Any] | None = None) -> str:
    cfg = config or load_config()
    payload = {
        "universe": cfg["universe"]["codes"],
        "costs": cfg["costs"],
        "locked_daily": cfg["locked_daily"],
        "strategy2": cfg["strategy2"],
        "third_choice": cfg["third_choice"],
        "mode": "locked20_primary_fallback",
        "window": cfg.get("window"),
    }
    raw = json.dumps(payload, ensure_ascii=False, sort_keys=True, separators=(",", ":"))
    return hashlib.sha256(raw.encode("utf-8")).hexdigest()[:16]


def validate_locked20_fallback_binding(
    config: dict[str, Any] | None = None,
    spec: dict[str, Any] | None = None,
) -> dict[str, Any]:
    """接入用户指定的新执行版本，同时保留研究端live=false。"""
    cfg = config or load_config()
    binding = spec or load_locked20_fallback_spec()
    if binding.get("id") != "strategy3_locked20_fallback_v2":
        raise ValueError("locked20 fallback绑定清单 id 不一致")
    if binding.get("status") != "execution_only":
        raise ValueError("locked20 fallback v2必须标记为execution_only")
    if binding.get("live") is not False:
        raise ValueError("locked20 fallback v2执行端必须保持live=false")
    source = binding.get("source") or {}
    if source.get("config") != "config.yaml" or source.get("entrypoint") != "run.py":
        raise ValueError("locked20 fallback v2必须指向本目录config.yaml和run.py")
    if binding.get("config_fingerprint") != locked20_fallback_fingerprint(cfg):
        raise ValueError("locked20 fallback v2绑定指纹与config.yaml不一致")
    if [str(code) for code in binding.get("universe", [])] != universe_codes(cfg):
        raise ValueError("locked20 fallback v2股票池与config.yaml不一致")
    third = cfg.get("third_choice")
    if not isinstance(third, dict) or str(third.get("code")) != "601988":
        raise ValueError("601988必须是显式配置的兜底策略")
    third_spec = load_third_choice_spec()
    registered = third_spec.get("third_choice", {})
    if third_spec.get("id") != "strategy3_third_choice_601988_v1":
        raise ValueError("601988兜底策略预登记id不一致")
    if third_spec.get("status") not in {"registered_before_evaluation", "execution"}:
        raise ValueError("601988兜底策略预登记状态未登记或未接入")
    if registered.get("code") != str(third.get("code")):
        raise ValueError("601988兜底策略预登记与config.yaml不一致")
    return binding
