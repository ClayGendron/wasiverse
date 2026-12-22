#!/bin/sh
# Step 10: unpack the toolchain and the host Python under build/tools/, replace the toolchain's wasm
# runtime with the host-neutral one, and install the build tools (Cython, meson, ninja,
# versioneer, pkgconf) from their pinned wheels: offline, with their hashes (pkgconf
# for matplotlib), and the build host's numpy, for f2py alone. On x86_64 Linux, put
# the arm64 Linux SDK's clang, under the pinned qemu-aarch64, behind the native SDK's clang, and
# stop unless it is in place. Unpack Rust's toolchain from its five pinned tarballs.
set -eu
. "$(dirname "$0")/common.sh"

SDK_TGZ=$(pinned "$WASI_SDK_DIR.tar.gz")
WASMTIME_TXZ=$(pinned "$WASMTIME_DIR.tar.xz")
PYTHON_TGZ=$(pinned "$HOST_PYTHON_ARCHIVE")
SYSROOT_TGZ=$(pinned "wasi-sysroot-$WASI_SDK_VERSION.0.tar.gz")
RT_TGZ=$(pinned "libclang_rt-$WASI_SDK_VERSION.0.tar.gz")
WHEELS="$CYTHON_WHEEL meson-1.12.1-py3-none-any.whl
$NINJA_WHEEL versioneer-0.29-py3-none-any.whl $PKGCONF_WHEEL"

remove "$T" "$B/wheelhouse"
mkdir -p "$T" "$B/wheelhouse"
for archive in "$SDK_TGZ" "$WASMTIME_TXZ" "$PYTHON_TGZ"; do
  tar -xf "$archive" -C "$T"
done
[ -x "$HOSTPY" ] || die "the host Python did not unpack to $HOSTPY"

# The one host Python every step runs. build/tools/host-python/ holds
# python, python3 and python<major>.<minor>, each exec'ing $HOSTPY, and common.sh puts it first on
# PATH, so meson's find_program, an `env python3` shebang (HarfBuzz's and matplotlib's generators)
# and configure's probes (CPython's PYTHON_FOR_REGEN) all find the pinned interpreter. Behind it,
# scripts/build.sh puts a refusing stand-in for every other Python name. The gate:
# each name resolves to the shim, and the route a shebang takes reaches the pinned prefix.
SHIM="$T/host-python"
mkdir -p "$SHIM"
for name in python python3 "python$PYTHON_MM"; do
  printf '#!/bin/sh\nexec "%s" "$@"\n' "$HOSTPY" > "$SHIM/$name"
  chmod 755 "$SHIM/$name"
done
for name in python python3 "python$PYTHON_MM"; do
  found=$(command -v "$name" || echo nothing)
  [ "$found" = "$SHIM/$name" ] || die "host python gate: $name is $found, not $SHIM/$name"
done
prefix=$(/usr/bin/env python3 -c 'import sys; print(sys.prefix)') \
  || die "host python gate: /usr/bin/env python3 failed"
[ "$prefix" = "$T/python" ] || die "host python gate: /usr/bin/env python3's prefix is $prefix, not $T/python"
behind=$(command -v python2 || echo none)
echo "host python: python3 is ${SHIM#"$HERE"/}/python3, Python $("$HOSTPY" -c 'import platform; print(platform.python_version())'), prefix ${prefix#"$HERE"/}; behind it python2 is ${behind#"$HERE"/}"

# The wasm runtime every host links: a host tarball keeps only its compiler.
# Its own sysroot and its wasm32-wasip1 builtins are removed and replaced by wasi-sdk's host-neutral
# ones, the same bytes on every host. The SDK is a downloaded binary toolchain, not a source tree.
neutral_runtime() { # an SDK tree under build/tools/
  set -- "$1" "$1"/lib/clang/*
  [ "$#" -eq 2 ] && [ -d "$2" ] || die "$1 has $(($# - 1)) lib/clang/* directories, not exactly one"
  builtins="$2/lib/wasm32-unknown-wasip1"
  [ -d "$builtins" ] || die "the SDK has no $builtins"
  remove "$1/share/wasi-sysroot" "$builtins" "$B/neutral-rt"
  mkdir -p "$1/share/wasi-sysroot" "$builtins" "$B/neutral-rt"
  tar -xzf "$SYSROOT_TGZ" -C "$1/share/wasi-sysroot" --strip-components=1
  tar -xzf "$RT_TGZ" -C "$B/neutral-rt" --strip-components=1
  cp "$B/neutral-rt/wasm32-unknown-wasip1/"* "$builtins/"
  remove "$B/neutral-rt"
}
neutral_runtime "$SDK"

# Every compile contracts nothing. -ffp-contract=off goes into the
# toolchain's own configuration files, bin/clang.cfg and bin/clang++.cfg, which every clang and
# clang++ call reads whatever the caller (CPython's driver, wasi-cc and wasi-cxx, meson, autoconf,
# a direct compile), so no compile can miss it. wasi-sdk's x86_64 and aarch64 builds of the same
# clang order two stack slots differently only where the IR holds llvm.fmuladd, which this flag
# removes. On wasm32 nothing fuses a multiply and an add, so run-time arithmetic
# does not change; a constant the compiler folds moves to the value the run time computes.
contract_off() { # an SDK tree
  for cfg in clang.cfg clang++.cfg; do
    f="$1/bin/$cfg"
    [ -f "$f" ] || die "compiler gate: $1 has no bin/$cfg"
    [ -z "$(tail -c 1 "$f")" ] || printf '\n' >> "$f"
    printf '%s\n' "-ffp-contract=off" >> "$f"
    [ "$(grep -c -x -F -- '-ffp-contract=off' "$f")" = 1 ] \
      || die "compiler gate: $f does not hold -ffp-contract=off exactly once"
  done
}
contract_off "$SDK"
# The gate: each driver's -cc1 line carries -ffp-contract=off once and no other -ffp-contract=
# value, through $SDK/bin/<driver> as every step calls it.
G="$B/compiler-gate"
mkdir -p "$G"
printf 'int main(void) { return 0; }\n' > "$G/fp-probe.c"
fp_probe() { # the driver's name, then its language flags
  name=$1
  shift
  "$SDK/bin/$name" --target=wasm32-wasip1 -### -c "$@" "$G/fp-probe.c" -o "$G/fp-probe.o" \
    > "$G/fp-$name.txt" 2>&1 || die "compiler gate: $name -### failed (build/compiler-gate/fp-$name.txt)"
  cc1=$(grep -F -- '"-cc1"' "$G/fp-$name.txt" | head -n 1)
  [ -n "$cc1" ] || die "compiler gate: $name -### printed no -cc1 line (build/compiler-gate/fp-$name.txt)"
  values=$(printf '%s\n' "$cc1" | grep -o -E -- '"-ffp-contract=[^"]*"' | tr '\n' ' ')
  [ "$values" = '"-ffp-contract=off" ' ] \
    || die "compiler gate: $name's -cc1 line carries ${values:-no -ffp-contract}, not -ffp-contract=off once (build/compiler-gate/fp-$name.txt)"
  echo "compiler gate: $name contracts nothing (-ffp-contract=off)"
}
fp_probe clang
fp_probe clang++ -x c++

# Only the pinned wheels, and a requirements file carrying their pinned hashes.
REQS="$B/tools-requirements.txt"
: > "$REQS"
for wheel in $WHEELS; do
  cp "$(pinned "$wheel")" "$B/wheelhouse/"
  sha=$(pin_of "$wheel")
  dist=${wheel%%-*}
  rest=${wheel#*-}
  printf '%s==%s --hash=sha256:%s\n' "$dist" "${rest%%-*}" "$sha" >> "$REQS"
done
uv pip install --python "$HOSTPY" --target "$T/pylib" --offline --no-index --find-links "$B/wheelhouse" --require-hashes -r "$REQS"

"$HOSTPY" -c "import platform, sys; assert platform.python_version() == sys.argv[1], sys.version" "$PYTHON_VERSION"
for tool in meson ninja cython; do
  command -v "$tool" > /dev/null || die "$tool is not on PATH from build/tools/pylib/bin"
done
# The pinned pkgconf binary itself, never the wheel's Python entry point, which would run a
# pkg-config it finds on PATH instead. Steps 37 and 55 name it in their cross file.
[ -x "$PKGCONF" ] || die "the pkgconf wheel did not install $PKGCONF"
# f2py's numpy: the build host's own pinned numpy wheel, in a folder of its
# own, never in build/tools/pylib, where it would shadow the host-side numpy stand-in that pandas'
# and scipy's builds import. scripts/f2py-host runs f2py from it, on scipy's .pyf files only.
F2PY="$T/f2py-numpy"
cp "$(pinned "$NUMPY_HOST_WHEEL")" "$B/wheelhouse/"
sha=$(pin_of "$NUMPY_HOST_WHEEL")
printf 'numpy==2.5.4 --hash=sha256:%s\n' "$sha" > "$B/f2py-requirements.txt"
uv pip install --python "$HOSTPY" --target "$F2PY" --offline --no-index --find-links "$B/wheelhouse" --require-hashes -r "$B/f2py-requirements.txt"
f2py_version=$(PYTHONPATH="$F2PY" "$HOSTPY" -s -c 'import numpy; print(numpy.__version__)')
[ "$f2py_version" = 2.5.4 ] || die "build/tools/f2py-numpy holds numpy $f2py_version, not 2.5.4"
# Rust (step 52): the compiler, cargo and the host's standard library for build scripts and proc
# macros, rust-src for the standard library step 52 rebuilds, and the wasip1 standard library for
# its self-contained crt and libc. Each tarball's `components` file names its component folders,
# copied into build/tools/rust/. No install.sh is run: that is a script from a download.
RUST="$T/rust"
remove "$RUST" "$B/rust-unpack"
mkdir -p "$RUST" "$B/rust-unpack"
for archive in "$RUSTC_ARCHIVE" "$CARGO_ARCHIVE" "$RUST_STD_ARCHIVE" "$RUST_SRC_ARCHIVE" "$RUST_STD_WASIP1_ARCHIVE"; do
  top="$B/rust-unpack/${archive%.tar.xz}"
  tar -xJf "$(pinned "$archive")" -C "$B/rust-unpack"
  [ -f "$top/components" ] || die "$archive did not unpack to build/rust-unpack/${archive%.tar.xz} with a components file"
  for c in $(cat "$top/components"); do
    case "$c" in *[!a-z0-9_.-]*) die "$archive names a component $c";; esac
    [ -d "$top/$c" ] || die "$archive names a component $c it does not hold"
    cp -R "$top/$c/." "$RUST/"
  done
done
rm -f "$RUST/manifest.in"
remove "$B/rust-unpack"
rustc_v=$("$RUST/bin/rustc" -V)
cargo_v=$("$RUST/bin/cargo" -V)
[ "$rustc_v" = "rustc $RUST_VERSION (0ef1bc386 2026-11-09)" ] || die "build/tools/rust's rustc is $rustc_v"
[ "$cargo_v" = "cargo $RUST_VERSION (3acc79c0c 2026-11-05)" ] || die "build/tools/rust's cargo is $cargo_v"
echo "rust: $rustc_v, $cargo_v, $(du -sk "$RUST" | cut -f1) KiB"
echo "tools: python $("$HOSTPY" -c 'import platform; print(platform.python_version())'), meson $(meson --version), ninja $(ninja --version), cython $(cython --version 2>&1 | cut -d' ' -f3), pkgconf $("$PKGCONF" --version), f2py numpy $f2py_version"
