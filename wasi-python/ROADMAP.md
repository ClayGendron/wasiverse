# Roadmap

This file lists the work planned for wasi-python, which is released apart from wasiverse.

## Planned

- **A release workflow.** wasi-python gets a release workflow of its own, `wasi-python-release.yml`, at the repository's root, and its PyPI publisher moves to that name. The precheck's `WORKFLOW` names that file where it lives. Its `HOOK_BODY` changes into `wasi-python/` before it runs `release/precheck.py`, so a hook installed by `--install` passes. The release checks that need the workflow then run again.
- **Continuous integration.** A workflow runs `uv run --locked pytest -m 'not slow'` and the strict site build in `wasi-python/`. It runs on changes to `wasi-python/`, `scripts/`, and `recipes/`.
- **Only what it is given.** wasi-python takes a built set by a path it is given and reads nothing else outside its folder. The harness's `REPO` and `ORACLE_HOME` stop pointing at the repository root's `build/` and `downloads/SHA256SUMS`. Its test files stop joining onto the root's `scripts/` and `recipes/`. Its `CONTEXT` path, which names a folder that does not hold the tree, is set right.
