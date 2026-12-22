#!/usr/bin/env bash
# Check the source the programs are built from, without building a program.
#
#     bash release/check_program_sources.sh
set -euo pipefail
cd "$(dirname "$0")/.."

for script in guests/download.sh guests/python/build_layered.sh guests/*/build.sh; do bash -n "$script"; done
guests/python/build_layered.sh --dry-run > /dev/null
# The programs name a Rust of their own, which can stay behind the crates'.
rust="$(sed -n 's/^channel = "\(.*\)"$/\1/p' guests/rust-toolchain.toml)"
rustup toolchain install "$rust" --profile minimal --component rustfmt,clippy --target wasm32-wasip1
for program in utils js; do
  cargo "+$rust" fmt --manifest-path "guests/$program/Cargo.toml" -- --check
  cargo "+$rust" clippy --locked --manifest-path "guests/$program/Cargo.toml" --target wasm32-wasip1 -- -D warnings
done
uv run --no-project python -I guests/check_licenses.py --static-only
uv run --no-project python -I guests/verify_patches.py --drafts-only
