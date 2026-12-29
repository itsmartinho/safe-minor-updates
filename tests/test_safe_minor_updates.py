"""Unit tests for safe_minor_updates."""
from __future__ import annotations

from datetime import datetime, timezone
import json
import pathlib
import subprocess
import tempfile
import unittest

import safe_minor_updates as smu


class SafeMinorUpdatesTests(unittest.TestCase):
    def test_pick_version_enforces_major_zero_minor_prerelease_and_soak_age(self) -> None:
        now = datetime(2026, 12, 29, 12, 0, tzinfo=timezone.utc)
        times = {
            "2.1.0": "2026-11-01T00:00:00Z",
            "2.2.0": "2026-12-20T00:00:00Z",       # eligible (9d old)
            "2.3.0": "2026-12-28T00:00:00Z",       # too fresh (1.5d < 3d)
            "2.4.0-rc.1": "2026-12-01T00:00:00Z",  # prerelease ignored
            "3.0.0": "2026-12-01T00:00:00Z",       # major bump ignored
        }
        self.assertEqual(smu.pick_version("2.1.0", times, now, min_age_days=3), "2.2.0")

        # 0.x packages only allow patch updates within the same minor
        zero_times = {
            "0.4.1": "2026-12-01T00:00:00Z",
            "0.4.3": "2026-12-20T00:00:00Z",
            "0.5.0": "2026-12-10T00:00:00Z",
        }
        self.assertEqual(smu.pick_version("0.4.1", zero_times, now, min_age_days=3), "0.4.3")

    def test_update_project_rolls_back_when_check_fails(self) -> None:
        now = datetime(2026, 12, 29, 12, 0, tzinfo=timezone.utc)
        calls: list[list[str]] = []

        def fake_runner(cmd: list[str], cwd: pathlib.Path, timeout: int = 900) -> subprocess.CompletedProcess[str]:
            calls.append(cmd)
            if cmd[:2] == ["git", "status"]:
                return subprocess.CompletedProcess(cmd, 0, "", "")
            if cmd[:2] == ["git", "rev-parse"]:
                return subprocess.CompletedProcess(cmd, 0, "main\n", "")
            if cmd[:2] == ["npm", "view"]:
                return subprocess.CompletedProcess(cmd, 0, json.dumps({"1.0.0": "2026-01-01T00:00:00Z", "1.1.0": "2026-12-01T00:00:00Z"}), "")
            if cmd == ["npm", "run", "test"]:
                return subprocess.CompletedProcess(cmd, 1, "", "unit test failed")
            return subprocess.CompletedProcess(cmd, 0, "", "")

        with tempfile.TemporaryDirectory() as td:
            root = pathlib.Path(td)
            (root / "package.json").write_text(json.dumps({"dependencies": {"demo": "^1.0.0"}}), encoding="utf-8")
            (root / "package-lock.json").write_text("{}", encoding="utf-8")
            mod = root / "node_modules" / "demo"
            mod.mkdir(parents=True)
            (mod / "package.json").write_text(json.dumps({"name": "demo", "version": "1.0.0"}), encoding="utf-8")

            res = smu.update_project(
                {"name": "demo-app", "path": str(root), "pm": "npm", "checks": ["test"]},
                apply=True,
                push=False,
                now=now,
                runner=fake_runner,
            )
            self.assertEqual(res["status"], "failed")
            self.assertIn("check 'test' failed", res["reason"])
            self.assertIn(["git", "checkout", "--", "package.json", "package-lock.json"], calls)
            self.assertIn(["npm", "install"], calls)


if __name__ == "__main__":
    unittest.main()
