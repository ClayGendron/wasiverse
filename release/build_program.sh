#!/usr/bin/env bash
# Build one of the catalog's programs from its pinned sources, and check it.
#
#     bash release/build_program.sh <program>
#
# Its files go to dist/programs, by the names a release gives them. Each program's own script builds
# it twice and stops unless the two agree. The checks are the program's own tests, the comparison
# with the real program, and the examples of its manual. A Python takes about two hours.
set -euo pipefail
cd "$(dirname "$0")/.."

program="$1"
out=dist/programs
mkdir -p "$out"
py() { uv run --no-project python -I "$@"; }
uv sync --group dev

if [ "$program" = python ]; then
  scripts/00_download.sh
  guests/python/build_layered.sh --verify-parity
  py release/check_python_set.py build/artifacts
  cp build/artifacts/python-snapshot.wasm build/artifacts/python.wasm build/artifacts/python-stdlib.zip "$out/"
  cp build/artifacts/MANIFEST "$out/python-MANIFEST"
  cp build/artifacts/SHA256SUMS "$out/python-SHA256SUMS"
  py release/pack_python_notices.py build/artifacts/LICENSES "$out/python-notices.zip"
  py scripts/buildcheck/notices.py python "$out/python-notices.zip" build/artifacts/MANIFEST
  exit 0
fi

# The programs name a Rust of their own, which can stay behind the crates'.
rust="$(sed -n 's/^channel = "\(.*\)"$/\1/p' guests/rust-toolchain.toml)"
rustup toolchain install "$rust" --profile minimal --component rustfmt,clippy --target wasm32-wasip1

[ -x "guests/$program/build.sh" ] || { echo "ERROR: there is no program '$program'" >&2; exit 1; }
cargo build --release --locked -p wasiverse-tools --bin guest_tool
guests/download.sh
uv run --no-sync python guests/check_licenses.py --require-downloads
uv run --no-sync python guests/verify_patches.py
"guests/$program/build.sh"

uv venv --quiet --clear build/maturin-venv
uv pip install --quiet --python build/maturin-venv --require-hashes -r release/maturin.txt
(cd python && ../build/maturin-venv/bin/maturin build --release --locked --out ../build/wheels)
uv pip install --force-reinstall --no-deps build/wheels/wasiverse-*.whl
uv run --no-sync python guests/verify_all.py --require-upstream "$program"
# The utilities' manuals hold most of the examples, and losing them would pass unseen.
floor=1
[ "$program" != utils ] || floor=34
uv run --no-sync python -m tests.manual_examples --programs "$program" --guests build/guests --floor "$floor"
find build/guests -maxdepth 1 -type f \
  \( -name '*.wasm' -o -name '*.wasm.zst' -o -name '*-notices.zip' -o -name perl-lib.zip \) \
  -exec cp '{}' "$out/" \;
