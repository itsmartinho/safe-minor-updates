# Contributing

1. Keep `safe_minor_updates.py` Python 3.10+ standard-library only.
2. Cover version selection, rollback, and safety guards in `tests/test_safe_minor_updates.py` without hitting live npm registries.
3. Run `python3 -m unittest discover -s tests -v` before opening a pull request.
