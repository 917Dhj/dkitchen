# Development

- Install with `python -m pip install -e '.[dev]'`.
- Run `python -m pytest tests/test_codex_session.py tests/test_records.py tests/test_kitchen.py tests/test_reference_scripts.py tests/test_check.py tests/test_claude_executor.py tests/test_orca_*.py skills/build-runner/reference/test_runner.py` after code changes.
- Tests must not send messages to real Codex sessions or write to GitHub.

## Orca extension

- `extensions/orca/src/probe.py` uses private dkitchen interfaces (`roles._latest`, `orca._metadata`); retest the extension when changing those modules.
- For changes under `extensions/orca/`, run `node --test extensions/orca/src/*.test.mjs` with Node 22+ and Python 3.10+. On macOS also run `xcrun swiftc -swift-version 6 -typecheck extensions/orca/native/Peek.swift` and `orca plugin check extensions/orca --json`.
- To prepare a listing, commit the plugin first. Use `orca plugin release-entry extensions/orca --json` from that commit to update the pinned release in `orca-catalog.json`, then run `orca plugin validate orca-catalog.json --json`. Regenerate the entry if the pinned commit is rewritten.
- Coordinate the plugin version with the next dkitchen release before listing. The repository's `v*` tags trigger PyPI publishing.
