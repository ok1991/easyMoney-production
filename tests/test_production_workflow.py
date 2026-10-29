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

    def test_schedule_is_beijing_1630_and_refreshes_data(self) -> None:
        self.assertIn('cron: "30 8 * * 1-5"', self.text)
        step = self._step("Refresh market data (scheduled)")
        self.assertIn("github.event_name == 'schedule'", step)
        self.assertRegex(step, r"(?m)^        run: python run\.py\s*$")
        self.assertNotIn("--no-refresh", step)

    def test_manual_no_refresh_requires_explicit_true(self) -> None:
        refresh = self._step("Refresh market data (manual)")
        self.assertIn("workflow_dispatch", refresh)
        self.assertIn("inputs.no_refresh != true", refresh)
        self.assertNotIn("--no-refresh", refresh)

        cached = self._step("Recalculate from cache (manual)")
        self.assertIn("inputs.no_refresh == true", cached)
        self.assertRegex(
            cached,
            r"(?m)^        run: python run\.py --no-refresh\s*$",
        )

    def test_publish_scope_is_only_the_public_snapshot(self) -> None:
        publish = self._step("Publish public snapshot only")
        self.assertIn("git add -- state/public-snapshots.jsonl", publish)
        self.assertIn(
            'if [ "$published" != "state/public-snapshots.jsonl" ]',
            publish,
        )
        self.assertNotIn("Strategy3", publish)
        self.assertNotIn("git add -A", publish)
        self.assertIn("git push origin HEAD:main", publish)

    def test_builder_inherits_published_history_before_staging(self) -> None:
        build = self._step("Build forward-only public snapshot")
        self.assertIn("--history ../deploy/easyMoney/state/public-snapshots.jsonl", build)
        self.assertIn("working-directory: public-ledger", build)
        self.assertLess(self.text.index("Checkout easyMoney publish target"), self.text.index("Build forward-only public snapshot"))
        self.assertLess(self.text.index("Build forward-only public snapshot"), self.text.index("Stage and validate public snapshot"))
        self.assertIn("validate_snapshot_history(rows)", self._step("Validate publish payload"))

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
