"""Use the checked-out public ledger to skip redundant automatic runs."""

import argparse
import os
from datetime import datetime
from pathlib import Path

from Strategy4.core.trading_calendar import require_calendar_coverage

from .snapshot_store import read_snapshots
from .snapshot_validation import validate_snapshot_history


def should_publish(path: Path, *, event: str, source: str, now: datetime | None = None) -> bool:
    if event == "workflow_dispatch" and source in {"", "manual"}:
        print("手动运行：刷新行情并执行完整校验")
        return True
    if event != "schedule" and (event, source) != ("workflow_dispatch", "cloudflare"):
        raise ValueError("未知发布触发来源")

    expected = require_calendar_coverage(now)
    rows = read_snapshots(path)
    validate_snapshot_history(rows)
    published = rows[-1]["account"]["as_of"]
    if published > expected:
        raise RuntimeError(f"已发布快照 {published} 晚于最近收盘 {expected}，停止发布")
    if published == expected:
        print(f"最近收盘 {expected} 的快照已发布，跳过自动运行")
        return False
    print(f"最近收盘 {expected} 尚未发布（已发布至 {published}），继续刷新行情")
    return True


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--history", type=Path, required=True)
    args = parser.parse_args()
    publish = should_publish(args.history, event=os.environ["GITHUB_EVENT_NAME"], source=os.environ.get("DISPATCH_SOURCE", ""))
    with Path(os.environ["GITHUB_OUTPUT"]).open("a", encoding="utf-8") as output:
        print(f"publish={str(publish).lower()}", file=output)


if __name__ == "__main__":
    main()
