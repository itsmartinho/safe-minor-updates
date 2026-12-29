# safe-minor-updates

Zero-dependency Python **soak-gated same-major dependency updater** for `npm` and `pnpm` repositories.

Preview eligible direct dependencies, run project checks and commit one reviewed batch. Python 3.10+, Git and npm are required. Install pnpm for pnpm projects.

- **Selection** uses the installed version and the published timestamp reported by `npm view`. The default minimum age is three days. Prereleases and major upgrades are excluded. For `0.x`, the minor version also stays fixed.
- **Scope** covers plain exact, caret and tilde specs in `dependencies` and `devDependencies`. Local paths, workspaces, aliases, complex ranges and incompatible installed versions are skipped. The age check covers the selected direct updates. Review transitive dependencies separately.
- **Apply** requires a clean configured branch with no unpublished commits. The updater can fast-forward it from `origin`. It checks the resulting manifest, installed versions and lockfile before committing by path. Use trusted projects because package installs and check scripts execute project code.
- **Push** is opt-in. The updater checks the remote again and pushes the specific new commit. If the branch moved, the commit stays local for review.

## Usage

Copy `projects.example.json` to `projects.json` and edit your repositories:

```bash
# Preview without changing project files
python3 safe_minor_updates.py plan --config projects.json

# Apply updates, run checks, commit locally (auto-reverts on check failure)
python3 safe_minor_updates.py apply --config projects.json

# Apply and push verified commits to origin/<branch>
python3 safe_minor_updates.py apply --config projects.json --push

# Inspect last run status
python3 safe_minor_updates.py status
```

## Recovery

On an install failure, failed check, timeout or interrupt, the updater restores the tracked manifest and lockfiles from the starting commit in both the working tree and index. It then runs `npm ci` or `pnpm install --frozen-lockfile` for locked projects. Without a lockfile the reinstall is best effort. Use a tracked lockfile for reproducible recovery.

If the branch or HEAD changed, recovery stops to protect concurrent edits. Review any `rollback incomplete` or `rollback skipped` message before retrying. Other files and external side effects from project scripts are outside rollback.

## Testing

```bash
python3 -m unittest discover -s tests -v
```

## License

MIT — see [LICENSE](LICENSE).
