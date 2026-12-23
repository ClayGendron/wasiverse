#!/usr/bin/env bash
# Reproducibly build js.wasm (QuickJS-ng 0.18.0 + OXC + SQLite 3.54.1) for wasm32-wasip1, and
# js-reactor.wasm, the same program linked as a reactor whose turns a session calls.
set -euo pipefail

export SOURCE_DATE_EPOCH=1767225600
export LC_ALL=C
export TZ=UTC
export ZERO_AR_DATE=1
export CARGO_INCREMENTAL=0
export CARGO_BUILD_JOBS=2

REPO_ROOT="$(cd "$(dirname "$0")/../.." && pwd)"
JS_ROOT="$REPO_ROOT/guests/js"
SDK="$REPO_ROOT/build/tools/wasi-sdk"
SYSROOT="$SDK/share/wasi-sysroot"
QJS_TARBALL="$REPO_ROOT/downloads/quickjs-ng-v0.18.0.tar.gz"
SQLITE_TARBALL="$REPO_ROOT/downloads/sqlite-autoconf-3540100.tar.gz"
OUT_DIR="$REPO_ROOT/build/guests"
mkdir -p "$OUT_DIR"
# The Rust these builds use, the release's, and a stop in one line when it is not installed.
. "$REPO_ROOT/guests/common/rust.sh"

cargo fmt --manifest-path "$JS_ROOT/Cargo.toml" -- --check
cargo clippy --manifest-path "$JS_ROOT/Cargo.toml" --target wasm32-wasip1 --locked -- -D warnings

build_one() {
  local workdir="$1"
  rm -rf "$workdir"
  mkdir -p "$workdir/qjs" "$workdir/sqlite" "$workdir/obj" "$workdir/rust-target"
  tar -C "$workdir/qjs" --strip-components=1 -xzf "$QJS_TARBALL"
  tar -C "$workdir/sqlite" --strip-components=1 -xzf "$SQLITE_TARBALL"
  python3 -I "$REPO_ROOT/guests/verify_patches.py" --tree js "$workdir/qjs"
  python3 -I "$REPO_ROOT/guests/verify_patches.py" --tree sqlite3 "$workdir/sqlite"

  # Embed bootstrap.js as a deterministic C byte array
  uv run --no-sync python -c "
from pathlib import Path
data = Path('$JS_ROOT/c/bootstrap.js').read_bytes()
hex_bytes = ','.join(str(b) for b in data)
out = f'#include <stddef.h>\n#include <stdint.h>\nconst uint8_t wasiverse_bootstrap_js[] = {{{hex_bytes},0}};\nconst size_t wasiverse_bootstrap_js_len = {len(data)};\n'
Path('$workdir/obj/bootstrap_data.c').write_text(out, encoding='utf-8')
"

  # 1. Build Rust staticlib (OXC + flate2 + toml + yaml-rust2 + crypto)
  RUSTFLAGS="--remap-path-prefix=$REPO_ROOT=/wasiverse --remap-path-prefix=$HOME=/home/build" \
    CARGO_TARGET_DIR="$workdir/rust-target" \
    cargo build --manifest-path "$JS_ROOT/Cargo.toml" --target wasm32-wasip1 --release --locked

  local cflags=(
    --target=wasm32-wasip1
    "--sysroot=$SYSROOT"
    -O2
    -D_WASI_EMULATED_SIGNAL
    -D_WASI_EMULATED_GETPID
    -D_WASI_EMULATED_PROCESS_CLOCKS
    "-I$workdir/qjs"
    "-I$workdir/sqlite"
    "-ffile-prefix-map=$workdir=/js-build"
    "-ffile-prefix-map=$JS_ROOT=/js-src"
    "-fmacro-prefix-map=$workdir=/js-build"
    "-fmacro-prefix-map=$JS_ROOT=/js-src"
    "-ffile-prefix-map=$REPO_ROOT/guests/common=/wasiverse-common"
  )

  # 2. Compile QuickJS-ng C core (zero upstream patches)
  for src in quickjs.c dtoa.c libregexp.c libunicode.c; do
    "$SDK/bin/clang" "${cflags[@]}" -D_GNU_SOURCE -c "$workdir/qjs/$src" -o "$workdir/obj/${src%.c}.o"
  done
  "$SDK/bin/llvm-ar" rcD "$workdir/obj/libqjs.a" \
    "$workdir/obj/quickjs.o" "$workdir/obj/dtoa.o" \
    "$workdir/obj/libregexp.o" "$workdir/obj/libunicode.o"

  # 3. Compile SQLite 3.54.1 amalgamation with unix-none
  "$SDK/bin/clang" "${cflags[@]}" \
    -DSQLITE_OS_UNIX=1 \
    '-DSQLITE_DEFAULT_UNIX_VFS="unix-none"' \
    -DSQLITE_THREADSAFE=0 \
    -DSQLITE_OMIT_LOAD_EXTENSION=1 \
    -DSQLITE_OMIT_POPEN=1 \
    -DSQLITE_OMIT_WAL=1 \
    -DSQLITE_TEMP_STORE=2 \
    -DSQLITE_ENABLE_FTS5=1 \
    -DSQLITE_ENABLE_JSON1=1 \
    -DSQLITE_ENABLE_RTREE=1 \
    -DSQLITE_ENABLE_MATH_FUNCTIONS=1 \
    -DSQLITE_HAVE_ISNAN=1 \
    -DHAVE_USLEEP=1 \
    -c "$workdir/sqlite/sqlite3.c" -o "$workdir/obj/sqlite3.o"
  "$SDK/bin/llvm-ar" rcD "$workdir/obj/libsqlite3.a" "$workdir/obj/sqlite3.o"

  # 4. Compile Wasiverse JS host glue + embedded bootstrap
  for src in main.c command.c reactor.c text.c host_door.c sqlite_bridge.c fs_io.c; do
    "$SDK/bin/clang" "${cflags[@]}" -Wall -Wextra -c "$JS_ROOT/c/$src" -o "$workdir/obj/${src%.c}.o"
  done
  "$SDK/bin/clang" "${cflags[@]}" -c "$workdir/obj/bootstrap_data.c" -o "$workdir/obj/bootstrap_data.o"
  # The working-directory step every guest takes at its start.
  "$SDK/bin/clang" "${cflags[@]}" -c "$REPO_ROOT/guests/common/start_dir.c" -o "$workdir/obj/start_dir.o"
  # The working folder's plain name, and an empty name that names nothing.
  "$SDK/bin/clang" "${cflags[@]}" -Wall -Wextra -c "$REPO_ROOT/guests/common/folders.c" -o "$workdir/obj/folders.o"
  local folders=("$workdir/obj/folders.o" -Wl,--wrap=chdir -Wl,--wrap=__wasilibc_find_relpath_alloc)

  # 5. Link js.wasm cleanly with 8 MiB stack (>= 4 * 2 MiB JS stack limit) and export host_alloc.
  # Its _start is command.c's, which enters the working directory itself.
  "$SDK/bin/clang" --target=wasm32-wasip1 "--sysroot=$SYSROOT" -nostartfiles \
    --no-wasm-opt -Wl,--strip-all -Wl,-z,stack-size=8388608 -Wl,--export=host_alloc \
    -Wl,--wrap=__wasi_clock_time_get \
    "$workdir/obj/command.o" \
    "$workdir/obj/main.o" \
    "$workdir/obj/text.o" \
    "$workdir/obj/host_door.o" \
    "$workdir/obj/sqlite_bridge.o" \
    "$workdir/obj/fs_io.o" \
    "$workdir/obj/bootstrap_data.o" \
    "$workdir/obj/start_dir.o" \
    "${folders[@]}" \
    "$workdir/obj/libqjs.a" \
    "$workdir/obj/libsqlite3.a" \
    "$workdir/rust-target/wasm32-wasip1/release/libwasiverse_js_native.a" \
    -lwasi-emulated-signal -lwasi-emulated-getpid -lwasi-emulated-process-clocks -lm \
    -o "$workdir/js-linked.wasm"

  # 6. Link js-reactor.wasm from the same objects: no main, and reactor.c's _initialize and turn
  # in place of the start files, so a session's snapshot can start a new instance (reactor.c).
  "$SDK/bin/clang" --target=wasm32-wasip1 "--sysroot=$SYSROOT" -mexec-model=reactor -nostartfiles \
    --no-wasm-opt -Wl,--strip-all -Wl,-z,stack-size=8388608 -Wl,--export=host_alloc \
    -Wl,--wrap=__wasi_clock_time_get \
    "$workdir/obj/reactor.o" \
    "$workdir/obj/main.o" \
    "$workdir/obj/text.o" \
    "$workdir/obj/host_door.o" \
    "$workdir/obj/sqlite_bridge.o" \
    "$workdir/obj/fs_io.o" \
    "$workdir/obj/bootstrap_data.o" \
    "$workdir/obj/start_dir.o" \
    "${folders[@]}" \
    "$workdir/obj/libqjs.a" \
    "$workdir/obj/libsqlite3.a" \
    "$workdir/rust-target/wasm32-wasip1/release/libwasiverse_js_native.a" \
    -lwasi-emulated-signal -lwasi-emulated-getpid -lwasi-emulated-process-clocks -lm \
    -o "$workdir/js-reactor-linked.wasm"

  # 7. Run each program's start once, so it holds the runtime with its bootstrap already
  # evaluated. The start reads no clock, environment, or file, and no random bytes, so the two
  # builds are the same.
  local module
  for module in js js-reactor; do
    "$REPO_ROOT/build/tools/wasmtime/wasmtime" wizer \
      -W unknown-imports-trap=y -S cli=y,inherit-stdin=n,inherit-stdout=n,inherit-stderr=y -C cache=n \
      --init-func wizer.initialize -o "$workdir/$module.wasm" "$workdir/$module-linked.wasm"
  done
}

build_one "$OUT_DIR/js-a"
build_one "$OUT_DIR/js-b"
for module in js.wasm js-reactor.wasm; do
  cmp "$OUT_DIR/js-a/$module" "$OUT_DIR/js-b/$module" || {
    echo "REPRODUCIBILITY FAILURE: js-a/$module != js-b/$module" >&2
    exit 1
  }
  cp "$OUT_DIR/js-a/$module" "$OUT_DIR/$module"
done
rm -rf "$OUT_DIR/js-a" "$OUT_DIR/js-b"

for module in js js-reactor; do
  "$REPO_ROOT/target/release/guest_tool" inspect "$OUT_DIR/$module.wasm" true
  "$REPO_ROOT/target/release/guest_tool" zstd19 "$OUT_DIR/$module.wasm" "$OUT_DIR/$module.wasm.zst"
done
uv run --no-sync python "$REPO_ROOT/guests/common/pack_notices.py" js "$OUT_DIR/js-notices.zip" --rust --cargo-manifest "$JS_ROOT/Cargo.toml"
uv run --no-sync python "$REPO_ROOT/guests/check_licenses.py" js
echo "js: reproducible build, clippy, licences, validate_imports(true), zstd-19, and notices OK."
