#!/usr/bin/env bash
# Put everything a test can ask for in its place in the tree.
#
#     bash release/use_test_libraries.sh <platform>
#
# That is the pinned programs, the libraries from release/build_test_libraries.sh, Bun, and
# TypeScript.
# shellcheck source=release/host_common.sh
. "$(dirname "${BASH_SOURCE[0]}")/host_common.sh"

# A test that installs a built crate or reads its manifest does so offline.
cargo fetch --locked
uv run --no-project --python 3.14 python -I release/stage_programs.py
uv sync --quiet --group dev --group release-lint
uv pip install --quiet --force-reinstall --no-deps dist/test-libraries/wasiverse-*.whl
cp dist/test-libraries/wasiverse.node crates/wasiverse-node/wasiverse.node
bash release/test_tools.sh "$platform"
