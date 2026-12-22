#!/usr/bin/env bash
# Build the wheel and the Node addon that the tests use, with the switches only the tests have.
#
#     bash release/build_test_libraries.sh <platform>
#
# They go to dist/test-libraries with the command, which the wheel carries as every wheel does.
# None of them is ever published: release/build_host.sh builds those, without the switches.
# shellcheck source=release/host_common.sh
. "$(dirname "${BASH_SOURCE[0]}")/host_common.sh"

out="$PWD/dist/test-libraries"
built="${CARGO_TARGET_DIR:-target}/release"
rm -rf "$out"
mkdir -p "$out"
# The notices read every crate's manifest offline, so every crate is fetched first.
cargo fetch --locked
py release/third_party_notices.py --target "$target" --binary command --binary python --out python/THIRD-PARTY-NOTICES.md
uv venv --quiet --clear build/maturin-venv
uv pip install --quiet --python build/maturin-venv --require-hashes -r release/maturin.txt
# Features named here replace the package's own, so the extension's is named too.
(cd python && ../build/maturin-venv/bin/maturin build --release --locked --features extension-module,test-switches --out "$out")
cargo build --release --locked -p wasiverse
cp "$built/wasiverse" "$out/wasiverse"
py release/pack_wheel.py "$out"/wasiverse-*.whl "$out/wasiverse"
cargo build --release --locked -p wasiverse-node --features test-switches,test-panic
for library in "$built"/libwasiverse_node.so "$built"/libwasiverse_node.dylib; do
  [ ! -f "$library" ] || cp "$library" "$out/wasiverse.node"
done
[ -f "$out/wasiverse.node" ] || fail "no Node addon was built"
