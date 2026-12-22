#!/usr/bin/env bash
# Pack the published crates into dist/crates, each by its exact name, with CRATE_SHA256SUMS.
#
#     bash release/pack_crates.sh
#
# The catalog in the tree goes into the packed wasiverse-catalog, so the release's is put there
# first, and the tree then differs from its commit.
set -euo pipefail
cd "$(dirname "$0")/.."
# macOS has shasum, and maybe not sha256sum.
command -v sha256sum >/dev/null || sha256sum() { shasum -a 256 "$@"; }

cargo package --locked --allow-dirty --no-verify \
  -p wasiverse-catalog -p wasiverse-store -p wasiverse-wasi-p1 -p wasiverse-core -p wasiverse
rm -rf dist/crates
mkdir -p dist/crates
# A pattern would also match another crate's file, wasiverse-core's for wasiverse's.
uv run --no-project python -I release/crates_release.py names | while IFS= read -r name; do
  cp "${CARGO_TARGET_DIR:-target}/package/$name" "dist/crates/$name"
done
(cd dist/crates && sha256sum -- *.crate > CRATE_SHA256SUMS && sha256sum -c CRATE_SHA256SUMS)
