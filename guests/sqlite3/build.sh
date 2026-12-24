#!/usr/bin/env bash
# Reproducibly build sqlite3.wasm (SQLite 3.55.0, zero upstream source patches) for wasm32-wasip1.
set -euo pipefail

export SOURCE_DATE_EPOCH=1767225600
export LC_ALL=C
export TZ=UTC
export ZERO_AR_DATE=1

REPO_ROOT="$(cd "$(dirname "$0")/../.." && pwd)"
SDK="$REPO_ROOT/build/tools/wasi-sdk"
TARBALL="$REPO_ROOT/downloads/sqlite-autoconf-3550000.tar.gz"
RECIPES="$REPO_ROOT/guests/sqlite3/recipes"
OUT_DIR="$REPO_ROOT/build/guests"
mkdir -p "$OUT_DIR"

build_one() {
  local workdir="$1"
  rm -rf "$workdir"
  mkdir -p "$workdir"
  tar -C "$workdir" --strip-components=1 -xzf "$TARBALL"
  python3 -I "$REPO_ROOT/guests/verify_patches.py" --tree sqlite3 "$workdir"
  (
    cd "$workdir"
    local cflags=(
      --target=wasm32-wasip1
      "--sysroot=$SDK/share/wasi-sysroot"
      -O2
      -D_WASI_EMULATED_SIGNAL
      -D_WASI_EMULATED_GETPID
      -D_WASI_EMULATED_PROCESS_CLOCKS
      -DSQLITE_OS_UNIX=1
      '-DSQLITE_DEFAULT_UNIX_VFS="unix-none"'
      -DSQLITE_THREADSAFE=0
      -DSQLITE_OMIT_LOAD_EXTENSION=1
      -DSQLITE_OMIT_POPEN=1
      -DSQLITE_OMIT_WAL=1
      -DSQLITE_TEMP_STORE=2
      -DSQLITE_ENABLE_FTS5=1
      -DSQLITE_ENABLE_JSON1=1
      -DSQLITE_ENABLE_RTREE=1
      -DSQLITE_ENABLE_MATH_FUNCTIONS=1
      -DSQLITE_HAVE_ISNAN=1
      -DHAVE_READLINE=0
      -DHAVE_EDITLINE=0
      -DHAVE_LINENOISE=0
      -DHAVE_USLEEP=1
      "-ffile-prefix-map=$workdir=/sqlite-src"
      "-ffile-prefix-map=$RECIPES=/sqlite-recipes"
      "-fmacro-prefix-map=$workdir=/sqlite-src"
      "-fmacro-prefix-map=$RECIPES=/sqlite-recipes"
      "-ffile-prefix-map=$REPO_ROOT/guests/common=/wasiverse-common"
    )
    "$SDK/bin/clang" "${cflags[@]}" -c sqlite3.c -o sqlite3.o
    "$SDK/bin/clang" "${cflags[@]}" -include "$RECIPES/wasi_pipes.h" -c shell.c -o shell.o
    "$SDK/bin/clang" "${cflags[@]}" -c "$RECIPES/wasi_stubs.c" -o wasi_stubs.o
    # The working-directory step every guest takes before main: the function and its constructor.
    "$SDK/bin/clang" "${cflags[@]}" -c "$REPO_ROOT/guests/common/start_dir.c" -o start_dir.o
    "$SDK/bin/clang" "${cflags[@]}" -DWASIVERSE_START_DIR_CONSTRUCTOR \
      -c "$REPO_ROOT/guests/common/start_dir.c" -o start_dir_ctor.o
    "$SDK/bin/clang" --target=wasm32-wasip1 "--sysroot=$SDK/share/wasi-sysroot" \
      --no-wasm-opt -Wl,--strip-all -Wl,-z,stack-size=2097152 \
      sqlite3.o shell.o wasi_stubs.o start_dir.o start_dir_ctor.o \
      -lwasi-emulated-signal -lwasi-emulated-getpid -lwasi-emulated-process-clocks -lm \
      -o "$workdir/sqlite3.wasm"
  )
}

build_one "$OUT_DIR/sqlite3-a"
build_one "$OUT_DIR/sqlite3-b"
cmp "$OUT_DIR/sqlite3-a/sqlite3.wasm" "$OUT_DIR/sqlite3-b/sqlite3.wasm" || {
  echo "REPRODUCIBILITY FAILURE: sqlite3-a/sqlite3.wasm != sqlite3-b/sqlite3.wasm" >&2
  exit 1
}
cp "$OUT_DIR/sqlite3-a/sqlite3.wasm" "$OUT_DIR/sqlite3.wasm"
rm -rf "$OUT_DIR/sqlite3-a" "$OUT_DIR/sqlite3-b"

"$REPO_ROOT/target/release/guest_tool" inspect "$OUT_DIR/sqlite3.wasm" false
"$REPO_ROOT/target/release/guest_tool" zstd19 "$OUT_DIR/sqlite3.wasm" "$OUT_DIR/sqlite3.wasm.zst"
uv run --no-sync python "$REPO_ROOT/guests/common/pack_notices.py" sqlite3 "$OUT_DIR/sqlite3-notices.zip"
echo "sqlite3: reproducible build, validate_imports(false), zstd-19, and notices OK."
