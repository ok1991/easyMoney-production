from __future__ import annotations

import sys
import tempfile
import unittest
from datetime import datetime
from pathlib import Path
from zoneinfo import ZoneInfo


ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))
sys.path.insert(0, str(ROOT / "public-ledger"))

from public_ledger.publish_gate import should_publish


class PublishGateTest(unittest.TestCase):
    history = ROOT / "tests" / "fixtures" / "public-snapshots.jsonl"
    shanghai = ZoneInfo("Asia/Shanghai")
    automated_sources = (("schedule", ""), ("workflow_dispatch", "cloudflare"))

    def test_both_automated_sources_skip_a_published_close_but_manual_refreshes(self):
        close = datetime(2026, 10, 28, 19, tzinfo=self.shanghai)
        for event, source in self.automated_sources:
            with self.subTest(event=event):
                self.assertFalse(should_publish(self.history, event=event, source=source, now=close))
        self.assertTrue(should_publish(self.history, event="workflow_dispatch", source="manual", now=close))

    def test_both_automated_sources_refresh_for_an_unpublished_session(self):
        next_close = datetime(2026, 10, 29, 19, tzinfo=self.shanghai)
        for event, source in self.automated_sources:
            with self.subTest(event=event):
                self.assertTrue(should_publish(self.history, event=event, source=source, now=next_close))

    def test_calendar_or_future_history_prevents_automatic_publication(self):
        with self.assertRaisesRegex(RuntimeError, "2026-10-28 晚于最近收盘 2026-10-27"):
            should_publish(self.history, event="schedule", source="", now=datetime(2026, 10, 28, 15, 4, tzinfo=self.shanghai))
        with self.assertRaisesRegex(ValueError, "尚未配置 2028 年"):
            should_publish(self.history, event="schedule", source="", now=datetime(2028, 1, 3, 19, tzinfo=self.shanghai))

    def test_missing_or_corrupt_history_is_not_a_successful_skip(self):
        temp = Path(self.enterContext(tempfile.TemporaryDirectory()))
        path = temp / "last.jsonl"
        close = datetime(2026, 10, 28, 19, tzinfo=self.shanghai)
        with self.assertRaisesRegex(RuntimeError, "公开快照尚未生成"):
            should_publish(path, event="schedule", source="", now=close)
        path.write_text("{}\n", encoding="utf-8")
        with self.assertRaisesRegex(RuntimeError, "账户信息|account"):
            should_publish(path, event="schedule", source="", now=close)
