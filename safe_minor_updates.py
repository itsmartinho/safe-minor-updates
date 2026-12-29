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
SEMVER = re.compile(r"(0|[1-9][0-9]*)\.(0|[1-9][0-9]*)\.(0|[1-9][0-9]*)")
PACKAGE_NAME = re.compile(r"(?:@[a-zA-Z0-9][\w.-]*/)?[a-zA-Z0-9][\w.-]*", re.ASCII)


def parse_semver(version: str) -> tuple[int, int, int] | None:
    m = SEMVER.fullmatch(version) if isinstance(version, str) else None
    return (int(m.group(1)), int(m.group(2)), int(m.group(3))) if m else None


def pick_version(
    current: str,
    times: dict[str, str],
    now: datetime,
    min_age_days: int = DEFAULT_MIN_AGE_DAYS,
) -> str | None:
    """Return highest plain release > current in same major (0.x: same minor) aged >= min_age_days."""
    if min_age_days < 0:
        raise ValueError("Minimum release age cannot be negative")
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
        if not isinstance(stamp, str):
            continue
        try:
            when = datetime.fromisoformat(stamp.replace("Z", "+00:00"))
        except ValueError:
            continue
        if when.tzinfo is None or now - when < timedelta(days=min_age_days):
            continue
        if best is None or parsed > best[0]:
            best = (parsed, ver)
    return best[1] if best else None


def run_cmd(cmd: list[str], cwd: pathlib.Path, timeout: int = 900) -> subprocess.CompletedProcess[str]:
    # Windows resolves npm and pnpm through their command shims.
    if os.name == "nt" and cmd[0] in ("npm", "pnpm"):
        executable = shutil.which(cmd[0])
        if not executable:
            raise FileNotFoundError(cmd[0])
        cmd = [executable, *cmd[1:]]
    return subprocess.run(cmd, cwd=cwd, capture_output=True, text=True, encoding="utf-8",
                          errors="replace", timeout=timeout)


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
    deps = {**pkg.get("dependencies", {}), **pkg.get("devDependencies", {})}
    for name, spec in sorted(deps.items()):
        # Local workspaces, aliases, URLs and complex ranges are not plain registry pins.
        if not PACKAGE_NAME.fullmatch(name) or not isinstance(spec, str):
            continue
        declared = parse_semver(re.sub(r"^[~^=]", "", spec))
        if not declared:
            continue
        cur = installed_version(project_path, name)
        installed = parse_semver(cur)
        if not installed or installed < declared or installed[0] != declared[0]:
            continue
        if (declared[0] == 0 or spec.startswith("~")) and installed[1] != declared[1]:
            continue
        if not spec.startswith(("~", "^")) and installed != declared:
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


def _clean_tree(path: pathlib.Path, branch: str, runner) -> str | None:
    status = runner(["git", "status", "--porcelain", "--untracked-files=normal"], path)
    if status.returncode:
        return "git status failed"
    if status.stdout.strip():
        return "working tree not clean"
    current = runner(["git", "branch", "--show-current"], path)
    if current.returncode or not branch or current.stdout.strip() != branch:
        return f"not on {branch}"
    return None


def git_ready(path: pathlib.Path, branch: str, runner=run_cmd) -> str | None:
    """Fast-forward only from a clean branch with no unpublished local commits."""
    reason = _clean_tree(path, branch, runner)
    if reason:
        return reason
    if runner(["git", "fetch", "--quiet", "origin", f"refs/heads/{branch}"], path).returncode:
        return "git fetch failed"
    # merge --ff-only alone also succeeds when the local branch is ahead.
    if runner(["git", "merge-base", "--is-ancestor", "HEAD", "FETCH_HEAD"], path).returncode:
        return f"local commits or divergence from origin/{branch}"
    if runner(["git", "merge", "--ff-only", "FETCH_HEAD"], path).returncode:
        return f"cannot fast-forward to origin/{branch}"
    return None


def _checked(cmd, path, runner, label):
    result = runner(cmd, path)
    if result.returncode:
        raise RuntimeError(f"{label} failed (exit {result.returncode})")
    return result.stdout.strip()


def _same_checkout(path, branch, base, runner):
    return (_checked(["git", "branch", "--show-current"], path, runner, "branch check") == branch
            and _checked(["git", "rev-parse", "HEAD"], path, runner, "HEAD check") == base)


def _rollback(path, branch, base, tracked, reinstall, runner) -> str:
    """Restore only the files owned by this batch, including anything staged by a check."""
    try:
        if not _same_checkout(path, branch, base, runner):
            return "rollback skipped because the branch or HEAD changed"
        _checked(["git", "restore", f"--source={base}", "--staged", "--worktree", "--", *tracked],
                 path, runner, "manifest restore")
        _checked(reinstall, path, runner, "reinstall")
        _checked(["git", "diff", "--quiet", base, "--", *tracked], path, runner, "restore verification")
    except (OSError, RuntimeError, subprocess.SubprocessError) as exc:
        return f"rollback incomplete ({exc})"
    return "restored dependency files and reinstalled"


def _push_update(path, branch, base, runner) -> str | None:
    """Push exactly the new child of the reviewed base, even if the local branch moves later."""
    try:
        tip = _checked(["git", "rev-list", "--parents", "-1", "HEAD"], path, runner, "commit check").split()
        if len(tip) != 2 or tip[1] != base:
            return "unexpected commit history"
        _checked(["git", "fetch", "--quiet", "origin", f"refs/heads/{branch}"], path, runner, "fetch")
        if _checked(["git", "rev-parse", "FETCH_HEAD"], path, runner, "remote check") != base:
            return "remote branch moved"
        _checked(["git", "push", "--quiet", "origin", f"{tip[0]}:refs/heads/{branch}"], path, runner, "push")
    except (OSError, RuntimeError, subprocess.SubprocessError) as exc:
        return f"could not confirm push ({exc})"
    return None


def _install_commands(pm, updates, manifest, locked):
    """Keep the original dependency sections and exact, tilde or caret policy."""
    groups: dict[str, list[str]] = {}
    for update in updates:
        name, target = update["name"], update["to"]
        section = manifest.get("devDependencies", {})
        if name not in section:
            section = manifest["dependencies"]
        prefix = section[name][:1] if section[name].startswith(("^", "~")) else ""
        section[name] = prefix + target
        groups.setdefault(prefix if pm == "npm" else "", []).append(f"{name}@{target}")
    if pm == "pnpm":
        return [["pnpm", "up", *groups[""]] + ([] if locked else ["--lockfile=false"])]
    # npm has one save policy per invocation. Its default widens exact and tilde pins.
    flags = {"": ["--save-exact"], "~": ["--save-prefix=~"], "^": []}
    return [["npm", "install", *specs, *flags[prefix]] + ([] if locked else ["--no-package-lock"])
            for prefix, specs in groups.items()]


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
    checks = proj.get("checks", ["build"])
    entry: dict[str, Any] = {"at": now.isoformat(timespec="minutes"), "updates": []}
    if pm not in ("npm", "pnpm") or min_age < 0:
        return {**entry, "status": "failed", "reason": "invalid package manager or release age"}
    if apply and (not isinstance(checks, list) or not checks or any(
        not isinstance(c, str) or not re.fullmatch(r"[\w@][\w@.:/+-]*", c) for c in checks
    )):
        return {**entry, "status": "failed", "reason": "expected at least one valid check script name"}
    if not (path / "package.json").is_file() or not (path / "node_modules").is_dir():
        return {**entry, "status": "skipped", "reason": "no package.json or node_modules"}
    if apply:
        why = git_ready(path, branch, runner=runner)
        if why:
            return {**entry, "status": "skipped", "reason": why}
        base = _checked(["git", "rev-parse", "FETCH_HEAD"], path, runner, "remote check")

    ups = find_candidates(path, now, min_age_days=min_age, runner=runner)
    entry["updates"] = ups
    if not ups or not apply:
        return {**entry, "status": "planned" if ups else "none"}

    lock = "pnpm-lock.yaml" if pm == "pnpm" else "package-lock.json"
    if pm == "npm" and (path / "npm-shrinkwrap.json").is_file():
        lock = "npm-shrinkwrap.json"
    if proj.get("lockfile") and proj["lockfile"] != lock:
        return {**entry, "status": "skipped", "reason": f"expected {lock} for {pm}"}
    locked = (path / lock).is_file()
    tracked = ["package.json"] + ([lock] if locked else [])
    bun_bin = shutil.which("bun") if (path / "bun.lock").is_file() else None
    if bun_bin:
        tracked.append("bun.lock")
    if _clean_tree(path, branch, runner) or not _same_checkout(path, branch, base, runner):
        return {**entry, "status": "skipped", "reason": "checkout changed while planning"}
    if runner(["git", "ls-files", "--error-unmatch", "--", *tracked], path).returncode:
        return {**entry, "status": "skipped", "reason": "dependency files must be tracked for rollback"}

    package = path / "package.json"
    expected = json.loads(package.read_text(encoding="utf-8"))
    installs = _install_commands(pm, ups, expected, locked)
    if pm == "pnpm":
        reinstall = ["pnpm", "install", "--frozen-lockfile" if locked else "--lockfile=false"]
    else:
        reinstall = ["npm", "ci"] if locked else ["npm", "install", "--no-package-lock"]
    msg = (
        f"chore(deps): same-major updates (soak >= {min_age}d)\n\n"
        + "\n".join(f"- {u['name']} {u['from']} -> {u['to']}" for u in ups)
        + "\n\nChecks passed: "
        + ", ".join(checks)
    )
    try:
        for cmd in installs:
            _checked(cmd, path, runner, "install")
        if bun_bin:
            _checked([bun_bin, "install", "--ignore-scripts", "--lockfile-only"], path, runner, "bun.lock sync")
        if json.loads(package.read_text(encoding="utf-8")) != expected:
            raise RuntimeError("manifest changes differ from the plan")
        installed_files = {file: (path / file).read_bytes() for file in tracked}
        for check in checks:
            _checked([pm, "run", check], path, runner, f"check '{check}'")
        if any((path / file).read_bytes() != data for file, data in installed_files.items()):
            raise RuntimeError("a check modified dependency files")
        if any(installed_version(path, u["name"]) != u["to"] for u in ups):
            raise RuntimeError("installed versions differ from the plan")
        if not _same_checkout(path, branch, base, runner):
            raise RuntimeError("checkout changed during checks")
        _checked(["git", "commit", "-m", msg, "--", *tracked], path, runner, "git commit")
    except (OSError, ValueError, RuntimeError, subprocess.SubprocessError, KeyboardInterrupt) as exc:
        rollback = _rollback(path, branch, base, tracked, reinstall, runner)
        if isinstance(exc, KeyboardInterrupt):
            print(rollback, file=sys.stderr)
            raise
        return {**entry, "status": "failed", "reason": f"{exc}. {rollback}"}

    if push:
        error = _push_update(path, branch, base, runner)
        if error:
            return {**entry, "status": "committed-not-pushed", "reason": error}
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
    args = ap.parse_intermixed_args(argv)
    if args.min_age_days < 0:
        ap.error("--min-age-days cannot be negative")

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
