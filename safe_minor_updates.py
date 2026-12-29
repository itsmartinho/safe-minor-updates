#!/usr/bin/env python3
"""Soak-gated same-major dependency updater for npm / pnpm repositories (stdlib-only).

For each project in a JSON config file:
  1. Verifies a clean Git working tree on the configured default branch, synced with origin.
  2. Lists direct dependencies and picks the highest plain release in the SAME MAJOR
     (for 0.x packages, SAME MINOR only) published at least `--min-age-days` ago
     (default: 3 days) — never prereleases, never major bumps.
  3. Updates in one batch, runs the project's own checks (`lint`, `test`, `build`),
     and automatically reverts `package.json` + lockfile and reinstalls if any check fails.
  4. Commits only `package.json` + lockfile by path (and fast-forward pushes if `--push`).

Usage:
    python3 safe_minor_updates.py plan [--config projects.json] [PROJECT ...]
    python3 safe_minor_updates.py apply [--config projects.json] [--push] [PROJECT ...]
    python3 safe_minor_updates.py status [--state state.json]
"""
from __future__ import annotations

import argparse
from datetime import datetime, timedelta, timezone
import json
import os
import pathlib
import re
import shutil
import subprocess
import sys
from typing import Any

DEFAULT_MIN_AGE_DAYS = 3
DEFAULT_STATE_PATH = pathlib.Path.home() / ".cache" / "safe-minor-updates" / "state.json"
SEMVER = re.compile(r"^(\d+)\.(\d+)\.(\d+)$")


def parse_semver(version: str) -> tuple[int, int, int] | None:
    m = SEMVER.match(version or "")
    return (int(m.group(1)), int(m.group(2)), int(m.group(3))) if m else None


def pick_version(
    current: str,
    times: dict[str, str],
    now: datetime,
    min_age_days: int = DEFAULT_MIN_AGE_DAYS,
) -> str | None:
    """Return highest plain release > current in same major (0.x: same minor) aged >= min_age_days."""
    cur = parse_semver(current)
    if not cur:
        return None
    best: tuple[tuple[int, int, int], str] | None = None
    for ver, stamp in times.items():
        parsed = parse_semver(ver)
        if not parsed or parsed[0] != cur[0] or parsed <= cur:
            continue
        if cur[0] == 0 and parsed[1] != cur[1]:
            continue
        try:
            when = datetime.fromisoformat(stamp.replace("Z", "+00:00"))
        except ValueError:
            continue
        if now - when < timedelta(days=min_age_days):
            continue
        if best is None or parsed > best[0]:
            best = (parsed, ver)
    return best[1] if best else None


def run_cmd(cmd: list[str], cwd: pathlib.Path, timeout: int = 900) -> subprocess.CompletedProcess[str]:
    return subprocess.run(cmd, cwd=cwd, capture_output=True, text=True, timeout=timeout)


def installed_version(project_path: pathlib.Path, package_name: str) -> str | None:
    try:
        data = json.loads((project_path / "node_modules" / package_name / "package.json").read_text(encoding="utf-8"))
        return data.get("version")
    except (OSError, ValueError):
        return None


def find_candidates(
    project_path: pathlib.Path,
    now: datetime,
    min_age_days: int = DEFAULT_MIN_AGE_DAYS,
    runner=run_cmd,
) -> list[dict[str, str]]:
    pkg = json.loads((project_path / "package.json").read_text(encoding="utf-8"))
    out: list[dict[str, str]] = []
    deps = sorted({**pkg.get("dependencies", {}), **pkg.get("devDependencies", {})})
    for name in deps:
        cur = installed_version(project_path, name)
        if not cur:
            continue
        res = runner(["npm", "view", name, "time", "--json"], project_path, 60)
        if res.returncode != 0:
            continue
        try:
            times = json.loads(res.stdout)
        except ValueError:
            continue
        if not isinstance(times, dict):
            continue
        target = pick_version(cur, times, now, min_age_days)
        if target:
            out.append({"name": name, "from": cur, "to": target})
    return out


def save_state(state_path: pathlib.Path, project: str, entry: dict[str, Any]) -> None:
    try:
        state = json.loads(state_path.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        state = {}
    state[project] = entry
    state_path.parent.mkdir(parents=True, exist_ok=True)
    state_path.write_text(json.dumps(state, indent=2, ensure_ascii=False) + "\n", encoding="utf-8")
    try:
        state_path.chmod(0o600)
    except OSError:
        pass


def git_ready(path: pathlib.Path, branch: str, runner=run_cmd) -> str | None:
    """Return None when the repo is clean and fast-forwardable on `branch`, else the reason."""
    if runner(["git", "status", "--porcelain"], path).stdout.strip():
        return "working tree not clean"
    if runner(["git", "rev-parse", "--abbrev-ref", "HEAD"], path).stdout.strip() != branch:
        return f"not on {branch}"
    if runner(["git", "fetch", "--quiet"], path).returncode != 0:
        return "git fetch failed"
    if runner(["git", "merge", "--ff-only", f"origin/{branch}"], path).returncode != 0:
        return f"cannot fast-forward to origin/{branch}"
    return None


def update_project(
    proj: dict[str, Any],
    *,
    apply: bool,
    push: bool,
    now: datetime,
    default_min_age_days: int = DEFAULT_MIN_AGE_DAYS,
    runner=run_cmd,
) -> dict[str, Any]:
    path = pathlib.Path(proj["path"]).expanduser()
    pm = proj.get("pm", "npm")
    branch = proj.get("branch", "main")
    min_age = int(proj.get("min_age_days", default_min_age_days))
    entry: dict[str, Any] = {
        "at": now.isoformat(timespec="minutes"),
        "status": "none",
        "updates": [],
    }
    if not (path / "package.json").exists() or not (path / "node_modules").exists():
        return {**entry, "status": "skipped", "reason": "no package.json or node_modules"}
    if apply:
        why = git_ready(path, branch, runner=runner)
        if why:
            return {**entry, "status": "skipped", "reason": why}

    ups = find_candidates(path, now, min_age_days=min_age, runner=runner)
    entry["updates"] = ups
    if not ups or not apply:
        return {**entry, "status": "planned" if ups else "none"}

    lock = proj.get("lockfile") or ("pnpm-lock.yaml" if pm == "pnpm" else "package-lock.json")
    tracked = ["package.json"] + ([lock] if (path / lock).exists() else [])
    specs = [f"{u['name']}@{u['to']}" for u in ups]
    cmd = (
        ["pnpm", "up", *specs]
        if pm == "pnpm"
        else ["npm", "install", *specs] + ([] if (path / lock).exists() else ["--no-package-lock"])
    )
    res = runner(cmd, path)
    failed = None if res.returncode == 0 else f"install failed: {res.stderr.strip()[-300:]}"

    bun_bin = shutil.which("bun")
    if not failed and lock != "bun.lock" and (path / "bun.lock").exists() and bun_bin:
        tracked.append("bun.lock")
        b = runner([bun_bin, "install", "--ignore-scripts", "--lockfile-only"], path)
        if b.returncode != 0:
            failed = f"bun.lock sync failed: {b.stderr.strip()[-300:]}"

    checks = proj.get("checks", ["build"])
    if not failed:
        for check in checks:
            c = runner([pm, "run", check], path)
            if c.returncode != 0:
                failed = f"check '{check}' failed: {(c.stderr or c.stdout).strip()[-300:]}"
                break

    if failed:
        runner(["git", "checkout", "--", *tracked], path)
        reinstall = (
            ["pnpm", "install", "--frozen-lockfile"]
            if pm == "pnpm" and (path / lock).exists()
            else [pm, "install"]
        )
        runner(reinstall, path)
        return {**entry, "status": "failed", "reason": failed}

    runner(["git", "add", "--", *tracked], path)
    msg = (
        f"chore(deps): same-major updates (soak >= {min_age}d)\n\n"
        + "\n".join(f"- {u['name']} {u['from']} -> {u['to']}" for u in ups)
        + "\n\nChecks passed: "
        + ", ".join(checks)
    )
    if runner(["git", "commit", "-m", msg, "--", *tracked], path).returncode != 0:
        return {**entry, "status": "failed", "reason": "git commit failed"}

    if push:
        runner(["git", "fetch", "--quiet"], path)
        if runner(["git", "push", "--quiet", "origin", branch], path).returncode != 0:
            return {**entry, "status": "committed-not-pushed", "reason": "push failed; commit stays local"}
        return {**entry, "status": "updated"}
    return {**entry, "status": "committed-local"}


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(description="Soak-gated same-major npm/pnpm dependency updater")
    ap.add_argument("mode", nargs="?", default="plan", choices=("plan", "apply", "status"))
    ap.add_argument("projects", nargs="*", help="Optional subset of project names to run")
    ap.add_argument(
        "--config",
        type=pathlib.Path,
        default=pathlib.Path(os.environ.get("SAFE_MINOR_UPDATES_CONFIG", "projects.json")),
        help="Path to JSON project registry",
    )
    ap.add_argument("--state", type=pathlib.Path, default=DEFAULT_STATE_PATH, help="State file path")
    ap.add_argument("--min-age-days", type=int, default=DEFAULT_MIN_AGE_DAYS, help="Minimum release soak age in days")
    ap.add_argument("--push", action="store_true", help="Push verified commits to origin/<branch> in apply mode")
    args = ap.parse_args(argv)

    if args.mode == "status":
        print(args.state.read_text(encoding="utf-8") if args.state.exists() else "{}")
        return 0

    cfg = json.loads(args.config.read_text(encoding="utf-8")).get("projects", [])
    want = set(args.projects)
    now = datetime.now(timezone.utc)
    failed = 0

    for proj in cfg:
        if want and proj["name"] not in want:
            continue
        try:
            res = update_project(
                proj,
                apply=(args.mode == "apply"),
                push=args.push,
                now=now,
                default_min_age_days=args.min_age_days,
            )
        except Exception as exc:  # noqa: BLE001
            res = {"status": "failed", "reason": f"{type(exc).__name__}: {exc}"[:300], "updates": []}

        summary = ", ".join(f"{u['name']} {u['from']}->{u['to']}" for u in res["updates"])
        reason = f" ({res['reason']})" if res.get("reason") else ""
        print(f"{proj['name']}: {res['status']} {summary}{reason}".strip())
        if args.mode == "apply":
            save_state(args.state, proj["name"], res)
            if res["status"] in ("failed", "committed-not-pushed"):
                failed += 1
    return 1 if failed else 0


if __name__ == "__main__":
    raise SystemExit(main())
