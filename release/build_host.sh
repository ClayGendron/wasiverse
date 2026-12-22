#!/usr/bin/env bash
# Build one platform's command, Node addon, and wheel, with the notices of each.
#
#     bash release/build_host.sh <platform>
#
# They go to dist/built/<platform>, with BUILD_SHA256SUMS. The wheel has no command in it yet:
# release/pack_host.sh adds the one it is given, signed where a platform's is, so every copy of
# the command is the same bytes. On Linux the files are linked against an old glibc and held to it.
# shellcheck source=release/host_common.sh
. "$(dirname "${BASH_SOURCE[0]}")/host_common.sh"

out="dist/built/$platform"
rm -rf "$out"
mkdir -p "$out"

# Python's builder and its tools, each installed from a list of pinned hashes.
tool_env() {
  uv venv --quiet --clear "build/$1-venv"
  uv pip install --quiet --python "build/$1-venv" --require-hashes -r "release/$1.txt"
}

# The notices read every crate's manifest offline, so every crate is fetched first.
cargo fetch --locked
notices() { py release/third_party_notices.py --target "$target" "$@"; }
notices --binary command --out "$out/notices-command.md"
notices --binary command --binary node --out "$out/notices-npm.md"
notices --binary command --binary python --out python/THIRD-PARTY-NOTICES.md

tool_env maturin
maturin="$PWD/build/maturin-venv/bin/maturin"
[ -z "$exe" ] || maturin="$PWD/build/maturin-venv/Scripts/maturin.exe"
wheel=(build --release --locked --target "$target" --out "$PWD/$out")

case "$platform" in
  linux-*)
    floor="$(py release/platforms.py floor)"
    tool_env linker
    export PATH="$PWD/build/linker-venv/bin:$PATH"
    cargo zigbuild --release --locked --target "$target.$floor" -p wasiverse
    cargo zigbuild --release --locked --target "$target.$floor" -p wasiverse-node
    wheel+=(--compatibility "manylinux_${floor//./_}" --zig)
    library=libwasiverse_node.so
    ;;
  *)
    cargo build --release --locked --target "$target" -p wasiverse
    cargo build --release --locked --target "$target" -p wasiverse-node
    library=libwasiverse_node.dylib
    [ -z "$exe" ] || library=wasiverse_node.dll
    ;;
esac
built="${CARGO_TARGET_DIR:-target}/$target/release"
cp "$built/wasiverse$exe" "$out/wasiverse$exe"
cp "$built/$library" "$out/wasiverse.node"
(cd python && "$maturin" "${wheel[@]}")

case "$platform" in
  linux-*)
    py release/check_glibc_floor.py --floor "$floor" "$out/wasiverse" "$out/wasiverse.node" "$out"/wasiverse-*.whl
    ;;
esac
write_sums "$out" BUILD_SHA256SUMS
