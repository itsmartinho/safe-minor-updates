"""Unit tests for safe_minor_updates."""
from __future__ import annotations

from datetime import datetime, timezone
import json
import os
import pathlib
import subprocess
import tempfile
import unittest
from unittest.mock import patch

import safe_minor_updates as smu


class SafeMinorUpdatesTests(unittest.TestCase):
    def test_batch_keeps_exact_tilde_and_caret_specs_in_their_sections(self) -> None:
        manifest = {"dependencies": {"a": "1.0.0", "b": "~1.0.0"}, "devDependencies": {"c": "^1.0.0"}}
        updates = [{"name": name, "to": "1.1.0"} for name in "abc"]
        commands = smu._install_commands("npm", updates, manifest, True)
        self.assertIn(["npm", "install", "a@1.1.0", "--save-exact"], commands)
        self.assertIn(["npm", "install", "b@1.1.0", "--save-prefix=~"], commands)
        self.assertIn(["npm", "install", "c@1.1.0"], commands)
        self.assertEqual(manifest, {"dependencies": {"a": "1.1.0", "b": "~1.1.0"},
                                    "devDependencies": {"c": "^1.1.0"}})

    def test_windows_package_manager_shims(self) -> None:
        root = pathlib.Path.cwd()
        for pm in ("npm", "pnpm"):
            with patch.object(smu.os, "name", "nt"), patch.object(smu.shutil, "which", return_value=pm + ".cmd"), \
                    patch.object(smu.subprocess, "run") as run:
                smu.run_cmd([pm, "run", "test"], root)
                self.assertEqual(run.call_args.args[0], [pm + ".cmd", "run", "test"])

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

    def test_bad_timestamps_and_negative_age_cannot_bypass_soak(self) -> None:
        now = datetime(2026, 12, 29, tzinfo=timezone.utc)
        self.assertIsNone(smu.pick_version("1.0.0", {
            "1.1.0": None, "1.2.0": "2026-01-01", "1.3.0": "invalid",
        }, now))
        with self.assertRaises(ValueError):
            smu.pick_version("1.0.0", {"1.1.0": "2026-12-30T00:00:00Z"}, now, -2)


class ProjectTests(unittest.TestCase):
    """Use a real index and a local-only origin. No network or package downloads."""

    def setUp(self) -> None:
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        env = patch.dict(os.environ, {
            "GIT_AUTHOR_NAME": "Demo", "GIT_COMMITTER_NAME": "Demo",
            "GIT_AUTHOR_EMAIL": "demo@example.org", "GIT_COMMITTER_EMAIL": "demo@example.org",
            "GIT_CONFIG_GLOBAL": os.devnull, "GIT_CONFIG_NOSYSTEM": "1", "GIT_ALLOW_PROTOCOL": "file",
        })
        env.start()
        self.addCleanup(env.stop)
        self.root = pathlib.Path(temp.name) / "demo app"
        self.root.mkdir()
        self.now = datetime(2026, 12, 29, tzinfo=timezone.utc)
        self.proj = {"name": "demo", "path": str(self.root), "checks": ["test"]}
        self.calls = []
        self.package = self.root / "package.json"
        self.package.write_text(json.dumps({"dependencies": {"demo": "^1.0.0"}}), encoding="utf-8")
        self.module = self.root / "node_modules" / "demo" / "package.json"
        self.module.parent.mkdir(parents=True)
        self.module.write_text('{"name":"demo","version":"1.0.0"}', encoding="utf-8")
        self.lock = self.root / "package-lock.json"
        self.lock.write_text("{}\n", encoding="utf-8")
        (self.root / ".gitignore").write_text("node_modules/\n", encoding="utf-8")
        self.git("init", "-qb", "main")
        self.git("add", "--", "package.json", self.lock.name, ".gitignore")
        self.git("commit", "-qm", "base")
        self.git("init", "--bare", "-q", "../origin.git")
        self.git("remote", "add", "origin", "../origin.git")
        self.git("push", "-q", "origin", "main")
        self.base = self.git("rev-parse", "HEAD")
        self.failure = None
        self.fail_reinstall = False

    def git(self, *args):
        return subprocess.check_output(["git", *args], cwd=self.root, text=True, stderr=subprocess.PIPE).strip()

    def runner(self, cmd, cwd, timeout=900):
        self.calls.append(cmd)
        if cmd[0] == "git":
            if self.failure == cmd[1]:
                return subprocess.CompletedProcess(cmd, 1, "", "error")
            return smu.run_cmd(cmd, cwd, timeout)
        if cmd[:2] == ["npm", "view"]:
            return subprocess.CompletedProcess(cmd, 0, '{"1.1.0":"2026-12-01T00:00:00Z"}', "")
        if cmd[1] in ("install", "up") and "demo@1.1.0" in cmd:
            self.package.write_text('{"dependencies":{"demo":"^1.1.0"}}', encoding="utf-8")
            self.lock.write_text("changed", encoding="utf-8")
            self.module.write_text('{"name":"demo","version":"1.1.0"}', encoding="utf-8")
            if self.failure == "timeout":
                raise subprocess.TimeoutExpired(cmd, timeout)
            if self.failure == "install":
                return subprocess.CompletedProcess(cmd, 1, "", "install error")
        elif cmd[1] == "run":
            if self.failure == "check":
                self.git("add", "--", "package.json")
                return subprocess.CompletedProcess(cmd, 1, "", "unit test failed")
            if self.failure == "launch":
                raise FileNotFoundError("missing program")
            if self.failure == "interrupt":
                raise KeyboardInterrupt
            if self.failure == "unrelated":
                (cwd / "notes.txt").write_text("other work", encoding="utf-8")
                self.git("add", "--", "notes.txt")
            if self.failure == "rewrite":
                self.lock.write_text("changed after install", encoding="utf-8")
        elif cmd[1] in ("ci", "install"):
            if self.fail_reinstall:
                return subprocess.CompletedProcess(cmd, 1, "", "reinstall failed")
            self.module.write_text('{"name":"demo","version":"1.0.0"}', encoding="utf-8")
        else:
            self.fail(f"unexpected command: {cmd}")
        return subprocess.CompletedProcess(cmd, 0, "", "")

    def update(self, *, apply=True, push=False):
        return smu.update_project(self.proj, apply=apply, push=push, now=self.now, runner=self.runner)

    def assert_restored(self):
        self.assertEqual(self.git("rev-parse", "HEAD"), self.base)
        self.assertEqual(self.git("status", "--porcelain"), "")
        self.assertEqual(smu.installed_version(self.root, "demo"), "1.0.0")

    def test_rollback_restores_index_and_files_after_errors(self):
        for failure in ("check", "install", "timeout", "launch", "commit", "rewrite"):
            with self.subTest(failure=failure):
                self.calls.clear()
                self.failure = failure
                result = self.update(push=True)
                self.assertEqual(result["status"], "failed")
                if failure == "check":
                    self.assertIn("check 'test' failed", result["reason"])
                self.assertIn(["npm", "ci"], self.calls)
                self.assert_restored()
                self.assertFalse(any(c[:2] == ["git", "push"] for c in self.calls))

    def test_interrupt_rolls_back_before_propagating(self):
        self.failure = "interrupt"
        with patch("builtins.print"), self.assertRaises(KeyboardInterrupt):
            self.update()
        self.assert_restored()

    def test_pnpm_rollback_uses_frozen_lock(self):
        self.proj["pm"] = "pnpm"
        self.git("mv", "package-lock.json", "pnpm-lock.yaml")
        self.lock = self.root / "pnpm-lock.yaml"
        self.git("commit", "-qm", "pnpm")
        self.git("push", "-q", "origin", "main")
        self.base = self.git("rev-parse", "HEAD")
        self.failure = "check"
        self.assertEqual(self.update()["status"], "failed")
        self.assertIn(["pnpm", "install", "--frozen-lockfile"], self.calls)
        self.assert_restored()

    def test_reinstall_failure_is_reported(self):
        self.failure = "check"
        self.fail_reinstall = True
        result = self.update()
        self.assertIn("check 'test' failed", result["reason"])
        self.assertIn("reinstall failed", result["reason"])
        self.assertEqual(self.git("status", "--porcelain"), "")

    def test_local_commits_never_ride_along(self):
        self.git("commit", "--allow-empty", "-qm", "unpublished")
        result = self.update(push=True)
        self.assertEqual(result["status"], "skipped")
        self.assertFalse(any(c[0] == "npm" for c in self.calls))
        self.assertEqual(self.git("rev-parse", "origin/main"), self.base)

    def test_commit_is_scoped_and_push_is_opt_in(self):
        self.failure = "unrelated"
        self.assertEqual(self.update()["status"], "committed-local")
        self.assertEqual(self.git("diff", "--cached", "--name-only"), "notes.txt")
        self.assertEqual(self.git("rev-parse", "origin/main"), self.base)
        self.assertEqual(set(self.git("diff", "--name-only", self.base, "HEAD").splitlines()),
                         {"package.json", "package-lock.json"})

    def test_opt_in_push_updates_only_the_test_remote(self):
        self.assertEqual(self.update(push=True)["status"], "updated")
        self.assertNotEqual(self.git("rev-parse", "HEAD"), self.base)
        self.assertEqual(self.git("rev-parse", "origin/main"), self.git("rev-parse", "HEAD"))

    def test_post_commit_fetch_failure_leaves_update_local(self):
        def fail_second_fetch(cmd, cwd, timeout=900):
            if cmd[:2] == ["git", "fetch"] and any(c[:2] == ["git", "commit"] for c in self.calls):
                return subprocess.CompletedProcess(cmd, 1, "", "offline")
            return self.runner(cmd, cwd, timeout)

        result = smu.update_project(self.proj, apply=True, push=True, now=self.now, runner=fail_second_fetch)
        self.assertEqual(result["status"], "committed-not-pushed")
        self.assertNotEqual(self.git("rev-parse", "HEAD"), self.base)
        self.assertEqual(self.git("rev-parse", "origin/main"), self.base)
        self.assertFalse(any(c[:2] == ["git", "push"] for c in self.calls))

    def test_dirty_and_unreadable_trees_never_install(self):
        self.failure = "status"
        self.assertNotEqual(self.update()["status"], "committed-local")
        self.failure = None
        (self.root / "notes.txt").write_text("other work", encoding="utf-8")
        self.assertEqual(self.update()["status"], "skipped")
        self.assertFalse(any(c[0] == "npm" for c in self.calls))

    def test_local_alias_and_incompatible_specs_never_reach_registry(self):
        for spec in ("workspace:*", "link:../demo", "file:demo", "npm:other@1", "^2.0.0", "^1.2.0"):
            with self.subTest(spec=spec):
                self.package.write_text(json.dumps({"dependencies": {"demo": spec}}), encoding="utf-8")
                self.assertEqual(self.update(apply=False)["updates"], [])
        self.assertEqual(self.calls, [])

    def test_plan_accepts_project_names_after_options(self):
        config = self.root / "list.json"
        config.write_text(json.dumps({"projects": [self.proj]}), encoding="utf-8")
        with patch.object(smu, "update_project", return_value={"status": "none", "updates": []}) as update:
            with patch("builtins.print"):
                self.assertEqual(smu.main(["plan", "--config", str(config), "demo"]), 0)
            update.assert_called_once()


if __name__ == "__main__":
    unittest.main()
