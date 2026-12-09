"""Strategy4 独立执行端配置：原策略 + 持有期拉伸保护。"""

from __future__ import annotations

import hashlib
import json
import math
from pathlib import Path
from typing import Any

import yaml

ROOT = Path(__file__).resolve().parent
CONFIG_PATH = ROOT / "config.yaml"
LOCKED20_FALLBACK_SPEC_PATH = ROOT / "strategy" / "locked20_fallback_v2_preregistration.json"
THIRD_CHOICE_SPEC_PATH = ROOT / "strategy" / "third_choice_601988_preregistration.json"
HELD_GUARD_SPEC_PATH = ROOT / "strategy" / "strategy4_held_guard_binding.json"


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
    validate_cache_dir(config)
    return config


def cache_dir_path(config: dict[str, Any] | None = None) -> Path:
    """解析并校验行情缓存目录；只允许 Strategy4 内的实际路径。"""
    cfg = config or load_config()
    data = cfg.get("data")
    if not isinstance(data, dict):
        raise ValueError("data 配置必须是对象")
    raw = data.get("cache_dir")
    if not isinstance(raw, str) or not raw.strip():
        raise ValueError("data.cache_dir 必须是非空字符串")
    root = ROOT.resolve()
    candidate = Path(raw)
    if not candidate.is_absolute():
        candidate = root / candidate
    resolved = candidate.resolve(strict=False)
    if resolved == root or not resolved.is_relative_to(root):
        raise ValueError(
            f"data.cache_dir 必须位于 Strategy4 内，拒绝外部路径: {raw} -> {resolved}"
        )
    if resolved.exists() and not resolved.is_dir():
        raise ValueError(f"data.cache_dir 必须是目录: {resolved}")
    return resolved


def validate_cache_dir(config: dict[str, Any] | None = None) -> Path:
    return cache_dir_path(config)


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


def load_held_guard_spec(path: Path | None = None) -> dict[str, Any]:
    target = path or HELD_GUARD_SPEC_PATH
    if not target.exists():
        raise FileNotFoundError(f"缺少 Strategy4 持有保护绑定: {target}")
    payload = json.loads(target.read_text(encoding="utf-8"))
    if not isinstance(payload, dict):
        raise ValueError("Strategy4 持有保护绑定必须是对象")
    return payload


def held_guard_layer_factors(config: dict[str, Any] | None = None) -> dict[str, float]:
    """解析按层减仓系数；v2 用 layer_reduce_factors，旧标量仅为合成测试兼容。"""
    cfg = config or load_config()
    guard = cfg.get("held_stretch_guard")
    if not isinstance(guard, dict):
        raise ValueError("held_stretch_guard 必须是对象")
    layers = guard.get("layers")
    if not isinstance(layers, (list, tuple)) or not layers:
        raise ValueError("held_stretch_guard.layers 必须是非空列表")
    normalized = [str(layer).strip() for layer in layers]
    if any(not layer for layer in normalized):
        raise ValueError("held_stretch_guard.layers 不能包含空值")
    if len(set(normalized)) != len(normalized):
        raise ValueError("held_stretch_guard.layers 不能重复")

    has_layers = "layer_reduce_factors" in guard
    has_scalar = "reduce_factor" in guard
    if has_layers and has_scalar:
        raise ValueError("layer_reduce_factors 与 reduce_factor 不能并存")

    def checked(layer: str, value: Any) -> float:
        if isinstance(value, bool) or not isinstance(value, (int, float)):
            raise ValueError(f"减仓系数必须是数值: {layer}={value!r}")
        number = float(value)
        if not math.isfinite(number) or not 0.0 < number < 1.0:
            raise ValueError(f"减仓系数必须在 (0,1) 内: {layer}={value!r}")
        return number

    if has_layers:
        raw = guard["layer_reduce_factors"]
        if not isinstance(raw, dict):
            raise ValueError("layer_reduce_factors 必须是字典")
        keys = [str(key) for key in raw]
        if len(keys) != len(normalized) or set(keys) != set(normalized):
            raise ValueError("layer_reduce_factors 键集合必须与 layers 完全一致")
        return {layer: checked(layer, raw[layer]) for layer in normalized}

    if has_scalar:
        number = checked("reduce_factor", guard["reduce_factor"])
        return {layer: number for layer in normalized}

    raise ValueError("held_stretch_guard 必须提供 layer_reduce_factors 或 reduce_factor")


def locked20_fallback_fingerprint(config: dict[str, Any] | None = None) -> str:
    cfg = config or load_config()
    payload = {
        "data": cfg["data"],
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


def held_guard_fingerprint(config: dict[str, Any] | None = None) -> str:
    """把原策略参数和保护参数一起锁定；任何边界漂移都会改变指纹。"""
    cfg = config or load_config()
    payload = {
        "data": cfg["data"],
        "universe": cfg["universe"]["codes"],
        "costs": cfg["costs"],
        "locked_daily": cfg["locked_daily"],
        "strategy2": cfg["strategy2"],
        "third_choice": cfg["third_choice"],
        "held_stretch_guard": cfg["held_stretch_guard"],
        "mode": "strategy4_held_stretch_guard",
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
    cache_dir_path(cfg)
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


def validate_held_guard_binding(
    config: dict[str, Any] | None = None,
    spec: dict[str, Any] | None = None,
) -> dict[str, Any]:
    """校验 Strategy4 的独立绑定、原边界来源和 live=false。"""
    cfg = config or load_config()
    cache_dir_path(cfg)
    binding = spec or load_held_guard_spec()
    if binding.get("id") != "strategy4_held_stretch_guard_v3":
        raise ValueError("Strategy4 持有保护绑定 id 不一致")
    if binding.get("status") != "execution_only":
        raise ValueError("Strategy4 持有保护必须标记为 execution_only")
    if binding.get("live") is not False:
        raise ValueError("Strategy4 执行端必须保持 live=false")
    source = binding.get("source") or {}
    expected_source = {
        "config": "config.yaml",
        "entrypoint": "run.py",
        "database": "state/strategy4.sqlite",
        "report": "index.html",
    }
    if source != expected_source:
        raise ValueError("Strategy4 绑定必须指向本目录 config.yaml/run.py/state/strategy4.sqlite/index.html")
    if binding.get("config_fingerprint") != held_guard_fingerprint(cfg):
        raise ValueError("Strategy4 绑定指纹与 config.yaml 不一致")
    if [str(code) for code in binding.get("universe", [])] != universe_codes(cfg):
        raise ValueError("Strategy4 股票池与 config.yaml 不一致")

    guard = cfg.get("held_stretch_guard")
    if not isinstance(guard, dict) or guard.get("enabled") is not True:
        raise ValueError("held_stretch_guard 必须显式启用")
    layer_factors = held_guard_layer_factors(cfg)
    if layer_factors != {"primary": 0.25, "third": 0.25}:
        raise ValueError("Strategy4 v3 保护系数必须为 primary=0.25、third=0.25")
    if [str(layer) for layer in guard.get("layers", [])] != ["primary", "third"]:
        raise ValueError("持有保护只允许主策略和兜底策略层")

    primary, third = cfg["locked_daily"], cfg["third_choice"]
    boundaries = binding.get("boundaries") or {}
    expected_boundaries = {
        "main_ma": int(primary["trend_fast"]),
        "main_max_stretch": float(primary["max_stretch"]),
        "bank_ma": int(third["ma_exit"]),
        "bank_max_stretch": float(third["entry_ma20_stretch_max"]),
        "layer_reduce_factors": dict(layer_factors),
        "layers": [str(layer) for layer in guard["layers"]],
    }
    if boundaries != expected_boundaries:
        raise ValueError("Strategy4 绑定边界与 config.yaml 不一致")
    if str(third.get("code")) != "601988":
        raise ValueError("Strategy4 的兜底代码必须为 601988")
    return binding
