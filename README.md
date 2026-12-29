# safe-minor-updates

Zero-dependency Python **soak-gated same-major dependency updater** for `npm` and `pnpm` repositories.

Unlike noisy PR bots that spam dozens of pull requests or auto-install freshly published packages, `safe-minor-updates` applies same-major minor/patch updates in one verified batch with strict guardrails:
- **Supply-chain soak window:** Only selects releases published at least `--min-age-days 3` ago (configurable) — never freshly published packages, never prereleases, never major bumps, and `0.x` packages only advance within the same minor.
- **Dirty-tree safety:** Refuses to run unless the repository is clean, on its configured default branch, and fast-forward synced with `origin`.
- **Automatic rollback on failure:** Runs your project's own checks (`lint`, `test`, `build`); if any check fails, immediately restores `package.json` + lockfile via `git checkout --` and reinstalls.
- **Path-scoped commits:** Stages and commits only `package.json` + lockfile(s) by path (`--push` is opt-in).

## Usage

Copy `projects.example.json` to `projects.json` and edit your repositories:

```bash
# Preview eligible same-major updates (>= 3 days old) without touching disk
python3 safe_minor_updates.py plan --config projects.json

# Apply updates, run checks, commit locally (auto-reverts on check failure)
python3 safe_minor_updates.py apply --config projects.json

# Apply and push verified commits to origin/<branch>
python3 safe_minor_updates.py apply --config projects.json --push

# Inspect last run status
python3 safe_minor_updates.py status
```

## Testing

```bash
python3 -m unittest discover -s tests -v
```

## License

MIT — see [LICENSE](LICENSE).
