"""Generate raw/qfq adjustment candidates for manual review only."""

from __future__ import annotations

import json
from pathlib import Path

from config import load_config, universe_codes
from core.corporate_actions import detect_adjustment_candidates
from strategy import load_ohlc


ROOT = Path(__file__).resolve().parent


def main() -> None:
    config = load_config()
    qfq = load_ohlc(config, adjustment="qfq")
    raw = load_ohlc(config, adjustment="none")
    codes = [*universe_codes(config), str(config["third_choice"]["code"])]
    candidates = detect_adjustment_candidates(
        qfq["close"].loc[:, codes],
        raw["close"].loc[:, codes],
    )
    output = ROOT / "state" / "corporate-action-candidates.json"
    output.parent.mkdir(parents=True, exist_ok=True)
    output.write_text(
        json.dumps(candidates, ensure_ascii=False, indent=2, allow_nan=False) + "\n",
        encoding="utf-8",
    )
    print(f"候选事件 {len(candidates)} 条 -> {output}")


if __name__ == "__main__":
    main()
