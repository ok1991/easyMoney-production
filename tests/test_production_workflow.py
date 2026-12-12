from __future__ import annotations

import re
import subprocess
import unittest
from pathlib import Path


ROOT = Path(__file__).resolve().parents[1]
WORKFLOW = ROOT / ".github" / "workflows" / "public-ledger.yml"


class ProductionWorkflowTest(unittest.TestCase):
    @classmethod
    def setUpClass(cls) -> None:
        cls.text = WORKFLOW.read_text(encoding="utf-8")

    def _step(self, name: str) -> str:
        match = re.search(
            rf"(?ms)^      - name: {re.escape(name)}\n"
            rf"(?P<body>.*?)(?=^      - |\Z)",
            self.text,
        )
        self.assertIsNotNone(match, f"缺少 workflow step: {name}")
        return match.group("body")

    def test_schedule_and_manual_use_one_refresh_step(self) -> None:
        self.assertIn('cron: "13 11 * * 1-5"', self.text)
        self.assertRegex(self.text, r"(?m)^  workflow_dispatch:\s*$")
        self.assertIn("default: manual", self.text)
        self.assertNotIn("no_refresh", self.text)
        self.assertNotIn("--no-refresh", self.text)
        refresh = self._step("Refresh market data")
        self.assertIn("if: steps.gate.outputs.publish == 'true'", refresh)
        self.assertIn("working-directory: Strategy4", refresh)
        command = r"(?m)^        run: python run\.py$"
        self.assertRegex(refresh, command)
        self.assertEqual(len(re.findall(command, self.text)), 1)

    def test_deduplication_precedes_all_post_checkout_work(self) -> None:
        name = "Check last published close"
        gate = self._step(name)
        self.assertIn("id: gate", gate)
        self.assertIn("DISPATCH_SOURCE: ${{ inputs.source }}", gate)
        self.assertIn("-m public_ledger.publish_gate --history deploy/easyMoney/state/public-snapshots.jsonl", gate)
        self.assertLess(self.text.index("Checkout easyMoney publish target"), self.text.index(name))
        self.assertIn("cancel-in-progress: false", self.text)
        tail = self.text.split(name, 1)[1]
        steps = re.findall(r"(?m)^      - name: (.+)$", tail)
        self.assertEqual(steps[0], "Set up Python")
        self.assertEqual(steps[-1], "Publish public snapshot only")
        for step in steps:
            with self.subTest(step=step):
                self.assertIn("if: steps.gate.outputs.publish == 'true'", self._step(step))

    def test_publish_scope_is_only_the_public_snapshot_and_holding_bars(self) -> None:
        publish = self._step("Publish public snapshot only")
        self.assertIn(
            "git add -- state/public-snapshots.jsonl state/holding-bars.json",
            publish,
        )
        self.assertIn("state/holding-bars.json", publish)
        self.assertIn('case "$path" in', publish)
        self.assertNotIn("Strategy4", publish)
        self.assertNotIn("git add -A", publish)
        self.assertIn("git push origin HEAD:main", publish)

    def test_builder_inherits_published_history_before_staging(self) -> None:
        build = self._step("Build forward-only public snapshot")
        self.assertIn("--history ../deploy/easyMoney/state/public-snapshots.jsonl", build)
        self.assertIn("working-directory: public-ledger", build)
        self.assertLess(self.text.index("Checkout easyMoney publish target"), self.text.index("Build forward-only public snapshot"))
        self.assertLess(self.text.index("Build forward-only public snapshot"), self.text.index("Stage and validate public snapshot"))
        self.assertIn("validate_snapshot_history(rows)", self._step("Validate publish payload"))
        self.assertIn(
            "validate_holding_bars(holding, rows[-1])",
            self._step("Validate publish payload"),
        )

    def test_staging_allows_only_public_snapshot_and_holding_bars(self) -> None:
        stage = self._step("Stage and validate public snapshot")
        self.assertIn(
            'cp "$GITHUB_WORKSPACE/public-ledger/state/holding-bars.json"',
            stage,
        )
        self.assertIn("--untracked-files=all", stage)
        self.assertIn('" M state/public-snapshots.jsonl"', stage)
        self.assertIn('" M state/holding-bars.json"', stage)
        self.assertIn('"?? state/holding-bars.json"', stage)

    def test_adjustment_candidates_are_uploaded_before_public_build(self) -> None:
        detect = self._step("Detect raw/qfq adjustment candidates")
        upload = self._step("Upload adjustment candidates for manual review")
        self.assertIn("python detect_actions.py", detect)
        self.assertIn("corporate-action-candidates.json", upload)
        self.assertIn("actions/upload-artifact@v4", upload)
        self.assertLess(self.text.index("Detect raw/qfq adjustment candidates"), self.text.index("Build forward-only public snapshot"))

    def test_cross_repo_access_uses_repo_scoped_deploy_key(self) -> None:
        target = self._step("Checkout easyMoney publish target")
        self.assertIn("repository: ok1991/easyMoney", target)
        self.assertIn("ssh-key: ${{ secrets.EASYMONEY_DEPLOY_KEY }}", target)
        self.assertIn("permissions:\n  contents: read", self.text)
        self.assertNotIn("permissions: write-all", self.text)

    def test_strategy4_is_the_only_execution_directory(self) -> None:
        self.assertIn("python -m compileall -q Strategy4 public-ledger tests", self.text)
        self.assertNotIn("Strategy3", self.text)
        worker = (ROOT / "ops" / "public-ledger-scheduler" / "worker.mjs").read_text(encoding="utf-8")
        self.assertIn('../../Strategy4/core/exchange-calendar.json', worker)
        self.assertNotIn("Strategy3", worker)

    def test_forbidden_runtime_files_are_not_tracked(self) -> None:
        tracked = subprocess.check_output(
            ["git", "ls-files", "-z"],
            cwd=ROOT,
        ).decode("utf-8").split("\x00")
        forbidden = [
            path
            for path in tracked
            if path
            and re.search(
                r"(?i)(?:^|/)"
                r"(?:\.env(?:\..*)?|.*\.sqlite(?:-[^/]*)?|.*\.parquet|"
                r"backups?/|.*\.log|.*\.tmp|__pycache__/|\.DS_Store)$",
                path,
            )
        ]
        self.assertEqual(forbidden, [])
        self.assertIn("public-ledger/state/public-snapshots.jsonl", tracked)


if __name__ == "__main__":
    unittest.main()
