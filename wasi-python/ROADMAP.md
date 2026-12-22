# Roadmap

This file lists the work planned for wasi-python, which is released apart from wasiverse.

## Planned

- **The PyPI publisher.** PyPI's trusted publisher for wasi-python names `wasi-python-release.yml`.
- **Continuous integration.** A workflow runs `uv run --locked pytest -m 'not slow'` and the strict site build in `wasi-python/`. It runs on changes to `wasi-python/`, `scripts/`, and `recipes/`.
- **Only what it is given.** wasi-python takes a built set by a path it is given and reads nothing else outside its folder. The harness's `REPO` and `ORACLE_HOME` stop pointing at the repository root's `build/` and `downloads/SHA256SUMS`. Its test files stop joining onto the root's `scripts/` and `recipes/`. Its `CONTEXT` path, which names a folder that does not hold the tree, is set right.
