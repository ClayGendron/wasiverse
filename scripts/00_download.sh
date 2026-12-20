#!/bin/sh
# Fetch the pinned inputs into downloads/ and verify every one against downloads/SHA256SUMS.
#
#   scripts/00_download.sh          the build's inputs
#   scripts/00_download.sh --tests  also the test sources (the pure-Python packages' own tests)
#   scripts/00_download.sh --all    also those and the research input (Brett's 3.14.7 build)
#
# Each pin is one `get <url> <name>` line: a literal URL and the file's name in downloads/. A line
# may end in a third field, a mirror: a copy of the same bytes the project keeps as a release
# asset, asked first, with the line's own URL asked only when the mirror fails. Either is kept only
# when its SHA-256 is the pin's, so the pin is what is trusted, not the host.
# Downloads are untrusted data: they land in downloads/ only, and nothing here runs
# them. This script reads SHA256SUMS and never writes it; a mismatch fails the build.
#
# One line per pin, `fetched <name> from <url>` or `present <name>`, then shasum's `<name>: OK`
# lines, then `downloads: <n> pins, <f> fetched, <v> verified`, which build.sh shows as the step's
# line.
# curl is needed only for a pin that is not present yet, and checked there. A fetched name
# with no pin fails the step, named.
set -eu
HERE=$(CDPATH= cd "$(dirname "$0")/.." && pwd -P)
D="$HERE/downloads"
ALL=0 TESTS=0
[ "${1:-}" = "--all" ] && ALL=1 && TESTS=1
[ "${1:-}" = "--tests" ] && TESTS=1

PINS=0 FETCHED=0 NAMES=" "
# The SHA-256 downloads/SHA256SUMS pins for $1, selected by the exact name field, and exactly once.
pin_sum() {
  PIN_NAME=$1 awk '
    NF == 2 && $2 "" == ENVIRON["PIN_NAME"] "" { n++; sum = $1 }
    END { if (n == 1) print sum; exit n == 1 ? 0 : 1 }
  ' "$D/SHA256SUMS"
}
# One URL into downloads/<name>, kept only when its SHA-256 is the pin's. On a miss nothing is
# left behind and WHY says why: the curl failure, or the bytes' SHA-256 beside the pin's.
fetch_checked() { # url name sha256
  code=0
  # HTTPS only, as in get below.
  curl -fsSL --proto '=https' --proto-redir '=https' --tlsv1.2 --retry 3 -o "$D/$2.part" "$1" || code=$?
  if [ "$code" != 0 ]; then
    rm -f "$D/$2.part"
    WHY="the download failed (exit $code)"
    return 1
  fi
  got=$(shasum -a 256 "$D/$2.part") || got="unreadable"
  got=${got%% *}
  if [ "$got" != "$3" ]; then
    rm -f "$D/$2.part"
    WHY="SHA-256 $got, the pin says $3"
    return 1
  fi
  mv "$D/$2.part" "$D/$2" || { WHY="it could not be moved into place"; return 1; }
}
get() { # url name [mirror]
  PINS=$((PINS + 1))
  NAMES="$NAMES$2 "
  if [ -s "$D/$2" ]; then
    echo "present $2"
    return 0
  fi
  if ! command -v curl > /dev/null 2>&1; then
    echo "ERROR: no curl on PATH; it fetches $2" >&2
    exit 1
  fi
  if [ -z "${3:-}" ]; then
    # HTTPS only, on the first request and on every redirect, at TLS 1.2 or later. The pin's
    # SHA-256 is what makes the bytes trusted; this keeps a wrong pin from fetching over plain HTTP.
    curl -fsSL --proto '=https' --proto-redir '=https' --tlsv1.2 --retry 3 -o "$D/$2.part" "$1"
    mv "$D/$2.part" "$D/$2"
    from=$1
  else
    if ! pin=$(pin_sum "$2"); then
      echo "ERROR: $2 is not pinned exactly once in downloads/SHA256SUMS" >&2
      exit 1
    fi
    if fetch_checked "$3" "$2" "$pin"; then
      from=$3
    else
      mirror_why=$WHY
      if ! fetch_checked "$1" "$2" "$pin"; then
        echo "ERROR: $2: $3: $mirror_why; $1: $WHY" >&2
        exit 1
      fi
      echo "$2: the mirror did not serve the pinned bytes ($mirror_why); fetched from the origin" >&2
      from=$1
    fi
  fi
  FETCHED=$((FETCHED + 1))
  echo "fetched $2 from $from"
}
# Each passes its whole line on, a mirror included when it names one.
research() { # url name [mirror]: fetched only with --all
  if [ "$ALL" = 1 ]; then get "$@"; fi
}
tests() { # url name [mirror]: a test source, data the judge stages and never builds; with --tests
  if [ "$TESTS" = 1 ]; then get "$@"; fi
}
# The running build host's own inputs: its toolchain, host Python and native build-tool wheels, in
# the branch of its key (scripts/line.sh). The line's versions are named in
# scripts/line.conf; the URLs here stay literal, one pin per line.
. "$HERE/scripts/line.sh"
case "$HOST_KEY" in
  MACOS_ARM64)
    get https://github.com/WebAssembly/wasi-sdk/releases/download/wasi-sdk-34/wasi-sdk-34.0-arm64-macos.tar.gz wasi-sdk-34.0-arm64-macos.tar.gz
    get https://github.com/bytecodealliance/wasmtime/releases/download/v51.0.0/wasmtime-v51.0.0-aarch64-macos.tar.xz wasmtime-v51.0.0-aarch64-macos.tar.xz
    get https://github.com/astral-sh/python-build-standalone/releases/download/20261026/cpython-3.15.2%2B20261026-aarch64-apple-darwin-install_only.tar.gz cpython-3.15.2+20261026-aarch64-apple-darwin-install_only.tar.gz
    get https://files.pythonhosted.org/packages/ea/45/7f6988070013e16918e39b1b3dab9c5f2c8e404253a7fd10ee685bbd6902/cython-3.3.0-cp315-cp315-macosx_11_0_arm64.whl cython-3.3.0-cp315-cp315-macosx_11_0_arm64.whl
    get https://files.pythonhosted.org/packages/b5/b8/90a9518f2264637084d6199bc20c2f3fb97fefc4c474d277720150c3bd6d/ninja-1.13.2-py3-none-macosx_10_9_universal2.whl ninja-1.13.2-py3-none-macosx_10_9_universal2.whl
    get https://files.pythonhosted.org/packages/bf/67/fcd20a9e78fd6bba952e982a86e98e0240a95a216143eab389cbef045d43/pkgconf-3.0.7.post0-py3-none-macosx_11_0_arm64.whl pkgconf-3.0.7.post0-py3-none-macosx_11_0_arm64.whl
    # numpy for the build host, whose f2py writes scipy's Fortran-wrapper C
    get https://files.pythonhosted.org/packages/47/c0/d0b335a499a04b65f532c3f034346ef390f81299060f928492dabc1e0272/numpy-2.5.4-cp315-cp315-macosx_14_0_arm64.whl numpy-2.5.4-cp315-cp315-macosx_14_0_arm64.whl
    # cffi for the build host, which writes cairocffi's bindings as C at build time
    get https://files.pythonhosted.org/packages/0c/75/2f5207ff6d1a613133b23a5203cc0c2a628313b5eb3974d7956ae3c57950/cffi-2.1.1-cp315-cp315-macosx_11_0_arm64.whl cffi-2.1.1-cp315-cp315-macosx_11_0_arm64.whl
    # Rust's compiler, cargo and the host's standard library, from Rust's dist server (the
    # channel manifest of 2026-11-12)
    get https://static.rust-lang.org/dist/2026-11-12/rustc-1.100.0-aarch64-apple-darwin.tar.xz rustc-1.100.0-aarch64-apple-darwin.tar.xz
    get https://static.rust-lang.org/dist/2026-11-12/cargo-1.100.0-aarch64-apple-darwin.tar.xz cargo-1.100.0-aarch64-apple-darwin.tar.xz
    get https://static.rust-lang.org/dist/2026-11-12/rust-std-1.100.0-aarch64-apple-darwin.tar.xz rust-std-1.100.0-aarch64-apple-darwin.tar.xz
    ;;
  LINUX_AARCH64)
    get https://github.com/WebAssembly/wasi-sdk/releases/download/wasi-sdk-34/wasi-sdk-34.0-arm64-linux.tar.gz wasi-sdk-34.0-arm64-linux.tar.gz
    get https://github.com/bytecodealliance/wasmtime/releases/download/v51.0.0/wasmtime-v51.0.0-aarch64-linux.tar.xz wasmtime-v51.0.0-aarch64-linux.tar.xz
    get https://github.com/astral-sh/python-build-standalone/releases/download/20261026/cpython-3.15.2%2B20261026-aarch64-unknown-linux-gnu-install_only.tar.gz cpython-3.15.2+20261026-aarch64-unknown-linux-gnu-install_only.tar.gz
    get https://files.pythonhosted.org/packages/6e/5d/afb6866ab10236bb208dff0f172ea4b397c9693c5250280c4d9d26057218/cython-3.3.0-cp315-cp315-manylinux2014_aarch64.manylinux_2_17_aarch64.manylinux_2_28_aarch64.whl cython-3.3.0-cp315-cp315-manylinux2014_aarch64.manylinux_2_17_aarch64.manylinux_2_28_aarch64.whl
    get https://files.pythonhosted.org/packages/35/54/7368ce188625e39acc03ee362bb86cc9bfa6ad15e25c50889ae36e2889b3/ninja-1.13.2-py3-none-manylinux2014_aarch64.manylinux_2_17_aarch64.whl ninja-1.13.2-py3-none-manylinux2014_aarch64.manylinux_2_17_aarch64.whl
    get https://files.pythonhosted.org/packages/42/b9/6c5293a5c65de1152db827cffaaede42a001c5913927e1ef2e8e8aae139f/pkgconf-3.0.7.post0-py3-none-manylinux2014_aarch64.manylinux_2_17_aarch64.manylinux_2_28_aarch64.whl pkgconf-3.0.7.post0-py3-none-manylinux2014_aarch64.manylinux_2_17_aarch64.manylinux_2_28_aarch64.whl
    get https://files.pythonhosted.org/packages/b3/02/5dad269b02166965a7b4ca14adaddd75dbee0de42435bfecf561b84ba5a6/numpy-2.5.4-cp315-cp315-manylinux_2_27_aarch64.manylinux_2_28_aarch64.whl numpy-2.5.4-cp315-cp315-manylinux_2_27_aarch64.manylinux_2_28_aarch64.whl
    # cffi for the build host, which writes cairocffi's bindings as C at build time
    get https://files.pythonhosted.org/packages/e2/31/9e1313b0a6e30e91b3b3d3fff51ae99c857c07738e3afcce1f7334e1b7ab/cffi-2.1.1-cp315-cp315-manylinux2014_aarch64.manylinux_2_17_aarch64.whl cffi-2.1.1-cp315-cp315-manylinux2014_aarch64.manylinux_2_17_aarch64.whl
    # Rust's compiler, cargo and the host's standard library, from Rust's dist server (the
    # channel manifest of 2026-11-12)
    get https://static.rust-lang.org/dist/2026-11-12/rustc-1.100.0-aarch64-unknown-linux-gnu.tar.xz rustc-1.100.0-aarch64-unknown-linux-gnu.tar.xz
    get https://static.rust-lang.org/dist/2026-11-12/cargo-1.100.0-aarch64-unknown-linux-gnu.tar.xz cargo-1.100.0-aarch64-unknown-linux-gnu.tar.xz
    get https://static.rust-lang.org/dist/2026-11-12/rust-std-1.100.0-aarch64-unknown-linux-gnu.tar.xz rust-std-1.100.0-aarch64-unknown-linux-gnu.tar.xz
    ;;
  LINUX_X86_64)
    get https://github.com/WebAssembly/wasi-sdk/releases/download/wasi-sdk-34/wasi-sdk-34.0-x86_64-linux.tar.gz wasi-sdk-34.0-x86_64-linux.tar.gz
    get https://github.com/bytecodealliance/wasmtime/releases/download/v51.0.0/wasmtime-v51.0.0-x86_64-linux.tar.xz wasmtime-v51.0.0-x86_64-linux.tar.xz
    get https://github.com/astral-sh/python-build-standalone/releases/download/20261026/cpython-3.15.2%2B20261026-x86_64-unknown-linux-gnu-install_only.tar.gz cpython-3.15.2+20261026-x86_64-unknown-linux-gnu-install_only.tar.gz
    get https://files.pythonhosted.org/packages/c9/aa/4c0b6773ecf6bc1ec6cda7db8312a566611b330fb6dae87d740e44a47822/cython-3.3.0-cp315-cp315-manylinux2014_x86_64.manylinux_2_17_x86_64.manylinux_2_28_x86_64.whl cython-3.3.0-cp315-cp315-manylinux2014_x86_64.manylinux_2_17_x86_64.manylinux_2_28_x86_64.whl
    get https://files.pythonhosted.org/packages/6e/53/ebfed7b689c338dd8ebeec9c0730c8d56821292f14e2536e5f3ef1a05744/ninja-1.13.2-py3-none-manylinux2014_x86_64.manylinux_2_17_x86_64.whl ninja-1.13.2-py3-none-manylinux2014_x86_64.manylinux_2_17_x86_64.whl
    get https://files.pythonhosted.org/packages/6c/eb/4a4fe6c178d4447f3a3189b5fb740a76dc7ef8846a57886270315f22f7ee/pkgconf-3.0.7.post0-py3-none-manylinux2014_x86_64.manylinux_2_17_x86_64.manylinux_2_28_x86_64.whl pkgconf-3.0.7.post0-py3-none-manylinux2014_x86_64.manylinux_2_17_x86_64.manylinux_2_28_x86_64.whl
    get https://files.pythonhosted.org/packages/93/3a/01360c8036822ed9f7aa32189a77d1476567ec1e8e1383522389e4faac45/numpy-2.5.4-cp315-cp315-manylinux_2_27_x86_64.manylinux_2_28_x86_64.whl numpy-2.5.4-cp315-cp315-manylinux_2_27_x86_64.manylinux_2_28_x86_64.whl
    # cffi for the build host, which writes cairocffi's bindings as C at build time
    get https://files.pythonhosted.org/packages/44/16/29e6d01b388bef055ecd6ca8244b3f4d336bd09e92d5d892187b9601084e/cffi-2.1.1-cp315-cp315-manylinux2014_x86_64.manylinux_2_17_x86_64.whl cffi-2.1.1-cp315-cp315-manylinux2014_x86_64.manylinux_2_17_x86_64.whl
    # Rust's compiler, cargo and the host's standard library, from Rust's dist server (the
    # channel manifest of 2026-11-12)
    get https://static.rust-lang.org/dist/2026-11-12/rustc-1.100.0-x86_64-unknown-linux-gnu.tar.xz rustc-1.100.0-x86_64-unknown-linux-gnu.tar.xz
    get https://static.rust-lang.org/dist/2026-11-12/cargo-1.100.0-x86_64-unknown-linux-gnu.tar.xz cargo-1.100.0-x86_64-unknown-linux-gnu.tar.xz
    get https://static.rust-lang.org/dist/2026-11-12/rust-std-1.100.0-x86_64-unknown-linux-gnu.tar.xz rust-std-1.100.0-x86_64-unknown-linux-gnu.tar.xz
    # The fallback's compiler: the arm64 Linux
    # SDK's clang, under Debian's qemu-aarch64 (a static binary) with the four aarch64 libraries
    # that clang loads, each a snapshot.debian.org URL, which does not change when Debian moves on.
    # Fetched only when scripts/line.conf's switch names that SDK; a native build never asks for them.
    if [ "$COMPILER_SDK_DIR" != "$WASI_SDK_DIR" ]; then
      get https://github.com/WebAssembly/wasi-sdk/releases/download/wasi-sdk-34/wasi-sdk-34.0-arm64-linux.tar.gz wasi-sdk-34.0-arm64-linux.tar.gz
      get https://snapshot.debian.org/archive/debian/20260905T205002Z/pool/main/q/qemu/qemu-user_10.0.13%2Bds-0%2Bdeb13u1_amd64.deb qemu-user_10.0.13+ds-0+deb13u1_amd64.deb
      get https://snapshot.debian.org/archive/debian/20260711T202405Z/pool/main/g/glibc/libc6_2.41-12%2Bdeb13u4_arm64.deb libc6_2.41-12+deb13u4_arm64.deb
      get https://snapshot.debian.org/archive/debian/20250317T031857Z/pool/main/g/gcc-14/libstdc%2B%2B6_14.2.0-19_arm64.deb libstdc++6_14.2.0-19_arm64.deb
      get https://snapshot.debian.org/archive/debian/20250317T031857Z/pool/main/g/gcc-14/libgcc-s1_14.2.0-19_arm64.deb libgcc-s1_14.2.0-19_arm64.deb
      get https://snapshot.debian.org/archive/debian/20250306T211336Z/pool/main/n/ncurses/libtinfo6_6.5%2B20250216-2_arm64.deb libtinfo6_6.5+20250216-2_arm64.deb
    fi
    ;;
esac
# The wasm runtime every host links, the same bytes for each: wasi-sdk's host-neutral sysroot and
# compiler-rt builtins, laid in place of the host tarball's own by step 10.
get https://github.com/WebAssembly/wasi-sdk/releases/download/wasi-sdk-34/wasi-sysroot-34.0.tar.gz wasi-sysroot-34.0.tar.gz
get https://github.com/WebAssembly/wasi-sdk/releases/download/wasi-sdk-34/libclang_rt-34.0.tar.gz libclang_rt-34.0.tar.gz
# Rust's standard library's source, rebuilt for the guest, and the guest's shipped standard library,
# the same bytes for each host (the channel manifest of 2026-11-12)
get https://static.rust-lang.org/dist/2026-11-12/rust-src-1.100.0.tar.xz rust-src-1.100.0.tar.xz
get https://static.rust-lang.org/dist/2026-11-12/rust-std-1.100.0-wasm32-wasip1.tar.xz rust-std-1.100.0-wasm32-wasip1.tar.xz

# Sources
get https://www.python.org/ftp/python/3.15.2/Python-3.15.2.tar.xz Python-3.15.2.tar.xz
get https://files.pythonhosted.org/packages/95/b0/c7453d0b6e2073c3264468b106ee1563750cecc910965e67357e3698c83e/numpy-2.5.4.tar.gz numpy-2.5.4.tar.gz
get https://files.pythonhosted.org/packages/55/b1/a10c0d1a7e3ce44eb42635771004aa503e3b9ddde0bd39c524dda65f7eff/pandas-3.1.0.tar.gz pandas-3.1.0.tar.gz
get https://github.com/madler/zlib/releases/download/v1.3.2/zlib-1.3.2.tar.gz zlib-1.3.2.tar.gz
# The C libraries of _bz2, _lzma, _sqlite3 and _zstd: host-neutral sources, like zlib's
get https://sourceware.org/pub/bzip2/bzip2-1.0.8.tar.gz bzip2-1.0.8.tar.gz
get https://github.com/tukaani-project/xz/releases/download/v5.8.4/xz-5.8.4.tar.gz xz-5.8.4.tar.gz
get https://sqlite.org/2026/sqlite-autoconf-3540100.tar.gz sqlite-autoconf-3540100.tar.gz
get https://github.com/facebook/zstd/releases/download/v1.5.7/zstd-1.5.7.tar.gz zstd-1.5.7.tar.gz
# regex: its sdist, whose two C files are compiled and whose package goes in the zip
get https://files.pythonhosted.org/packages/fc/f2/af1da9d3ceed77bfcdce40427d49ba0be94e4fe84245e3bfef68c10e75b6/regex-2026.9.29.tar.gz regex-2026.9.29.tar.gz
# pydantic-core: its sdist, whose Rust step 52 compiles, whose package goes in the zip and whose
# tests/ is its suite's test source
get https://files.pythonhosted.org/packages/9c/0f/34f9ce4ba701dd0b815033ef94d99b56f66200e578ee6052aa3ac26f064e/pydantic_core-2.50.4.tar.gz pydantic_core-2.50.4.tar.gz
# rpds-py: its sdist, whose Rust step 52 compiles with its carried patches, whose maps jsonschema's
# registry is built on, and whose tests/ is its suite's test source
get https://files.pythonhosted.org/packages/42/68/3bd46b8a5e01d3c2ebdf9c5e9497912e3fe0cde02bac21a7130ca866e403/rpds_py-2026.9.1.tar.gz rpds_py-2026.9.1.tar.gz
# python-calamine: its sdist, whose Rust step 52 compiles with its carried patches, whose package goes
# in the zip and whose tests/ is its suite's test source
get https://files.pythonhosted.org/packages/86/8a/ddb5975f20a9ba6c4e4a6622fffd21481faddcd32a6a608c4a7e45c23477/python_calamine-0.10.0.tar.gz python_calamine-0.10.0.tar.gz
# The Rust crates recipes/rust/Cargo.lock names, each the .crate file crates.io serves, its SHA-256
# the lock's checksum
get https://static.crates.io/crates/ahash/ahash-0.8.12.crate ahash-0.8.12.crate
get https://static.crates.io/crates/aho-corasick/aho-corasick-1.1.3.crate aho-corasick-1.1.3.crate
get https://static.crates.io/crates/android_system_properties/android_system_properties-0.1.6.crate android_system_properties-0.1.6.crate
get https://static.crates.io/crates/archery/archery-1.2.3.crate archery-1.2.3.crate
get https://static.crates.io/crates/arrayvec/arrayvec-0.7.8.crate arrayvec-0.7.8.crate
get https://static.crates.io/crates/atoi_simd/atoi_simd-0.18.1.crate atoi_simd-0.18.1.crate
get https://static.crates.io/crates/autocfg/autocfg-1.5.1.crate autocfg-1.5.1.crate
get https://static.crates.io/crates/base64/base64-0.23.1.crate base64-0.23.1.crate
get https://static.crates.io/crates/bitflags/bitflags-2.13.2.crate bitflags-2.13.2.crate
get https://static.crates.io/crates/bitvec/bitvec-1.0.1.crate bitvec-1.0.1.crate
get https://static.crates.io/crates/bumpalo/bumpalo-3.20.3.crate bumpalo-3.20.3.crate
get https://static.crates.io/crates/byteorder/byteorder-1.5.0.crate byteorder-1.5.0.crate
get https://static.crates.io/crates/calamine/calamine-0.39.0.crate calamine-0.39.0.crate
get https://static.crates.io/crates/cc/cc-1.11.0.crate cc-1.11.0.crate
get https://static.crates.io/crates/cfb/cfb-0.16.0.crate cfb-0.16.0.crate
get https://static.crates.io/crates/cfg-if/cfg-if-1.0.5.crate cfg-if-1.0.5.crate
get https://static.crates.io/crates/cfg_aliases/cfg_aliases-0.2.2.crate cfg_aliases-0.2.2.crate
get https://static.crates.io/crates/chrono/chrono-0.4.45.crate chrono-0.4.45.crate
get https://static.crates.io/crates/codepage/codepage-0.1.3.crate codepage-0.1.3.crate
get https://static.crates.io/crates/core-foundation-sys/core-foundation-sys-0.8.7.crate core-foundation-sys-0.8.7.crate
get https://static.crates.io/crates/core_detect/core_detect-1.0.0.crate core_detect-1.0.0.crate
get https://static.crates.io/crates/crc32fast/crc32fast-1.5.4.crate crc32fast-1.5.4.crate
get https://static.crates.io/crates/debug_unsafe/debug_unsafe-0.1.4.crate debug_unsafe-0.1.4.crate
get https://static.crates.io/crates/displaydoc/displaydoc-0.2.5.crate displaydoc-0.2.5.crate
get https://static.crates.io/crates/encoding_rs/encoding_rs-0.8.44.crate encoding_rs-0.8.44.crate
get https://static.crates.io/crates/enum_dispatch/enum_dispatch-0.3.13.crate enum_dispatch-0.3.13.crate
get https://static.crates.io/crates/equivalent/equivalent-1.0.3.crate equivalent-1.0.3.crate
get https://static.crates.io/crates/fast-float2/fast-float2-0.2.4.crate fast-float2-0.2.4.crate
get https://static.crates.io/crates/find-msvc-tools/find-msvc-tools-0.1.15.crate find-msvc-tools-0.1.15.crate
get https://static.crates.io/crates/flate2/flate2-1.1.10.crate flate2-1.1.10.crate
get https://static.crates.io/crates/fnv/fnv-1.0.7.crate fnv-1.0.7.crate
get https://static.crates.io/crates/foldhash/foldhash-0.2.0.crate foldhash-0.2.0.crate
get https://static.crates.io/crates/form_urlencoded/form_urlencoded-1.2.3.crate form_urlencoded-1.2.3.crate
get https://static.crates.io/crates/funty/funty-2.0.0.crate funty-2.0.0.crate
get https://static.crates.io/crates/futures-core/futures-core-0.3.34.crate futures-core-0.3.34.crate
get https://static.crates.io/crates/futures-task/futures-task-0.3.34.crate futures-task-0.3.34.crate
get https://static.crates.io/crates/futures-util/futures-util-0.3.34.crate futures-util-0.3.34.crate
get https://static.crates.io/crates/getrandom/getrandom-0.3.3.crate getrandom-0.3.3.crate
get https://static.crates.io/crates/getrandom/getrandom-0.4.3.crate getrandom-0.4.3.crate
get https://static.crates.io/crates/hashbrown/hashbrown-0.17.1.crate hashbrown-0.17.1.crate
get https://static.crates.io/crates/heck/heck-0.5.0.crate heck-0.5.0.crate
get https://static.crates.io/crates/hex/hex-0.4.3.crate hex-0.4.3.crate
get https://static.crates.io/crates/iana-time-zone/iana-time-zone-0.1.65.crate iana-time-zone-0.1.65.crate
get https://static.crates.io/crates/iana-time-zone-haiku/iana-time-zone-haiku-0.1.2.crate iana-time-zone-haiku-0.1.2.crate
get https://static.crates.io/crates/icu_collections/icu_collections-1.5.0.crate icu_collections-1.5.0.crate
get https://static.crates.io/crates/icu_locid/icu_locid-1.5.0.crate icu_locid-1.5.0.crate
get https://static.crates.io/crates/icu_locid_transform/icu_locid_transform-1.5.0.crate icu_locid_transform-1.5.0.crate
get https://static.crates.io/crates/icu_locid_transform_data/icu_locid_transform_data-1.5.0.crate icu_locid_transform_data-1.5.0.crate
get https://static.crates.io/crates/icu_normalizer/icu_normalizer-1.5.0.crate icu_normalizer-1.5.0.crate
get https://static.crates.io/crates/icu_normalizer_data/icu_normalizer_data-1.5.0.crate icu_normalizer_data-1.5.0.crate
get https://static.crates.io/crates/icu_properties/icu_properties-1.5.1.crate icu_properties-1.5.1.crate
get https://static.crates.io/crates/icu_properties_data/icu_properties_data-1.5.0.crate icu_properties_data-1.5.0.crate
get https://static.crates.io/crates/icu_provider/icu_provider-1.5.0.crate icu_provider-1.5.0.crate
get https://static.crates.io/crates/icu_provider_macros/icu_provider_macros-1.5.0.crate icu_provider_macros-1.5.0.crate
get https://static.crates.io/crates/idna/idna-1.1.0.crate idna-1.1.0.crate
get https://static.crates.io/crates/idna_adapter/idna_adapter-1.2.0.crate idna_adapter-1.2.0.crate
get https://static.crates.io/crates/indexmap/indexmap-2.14.2.crate indexmap-2.14.2.crate
get https://static.crates.io/crates/itoa/itoa-1.0.11.crate itoa-1.0.11.crate
get https://static.crates.io/crates/jiter/jiter-0.18.0.crate jiter-0.18.0.crate
get https://static.crates.io/crates/js-sys/js-sys-0.3.107.crate js-sys-0.3.107.crate
get https://static.crates.io/crates/lexical-parse-float/lexical-parse-float-1.0.6.crate lexical-parse-float-1.0.6.crate
get https://static.crates.io/crates/lexical-parse-integer/lexical-parse-integer-1.0.6.crate lexical-parse-integer-1.0.6.crate
get https://static.crates.io/crates/lexical-util/lexical-util-1.0.7.crate lexical-util-1.0.7.crate
get https://static.crates.io/crates/libc/libc-0.2.191.crate libc-0.2.191.crate
get https://static.crates.io/crates/litemap/litemap-0.7.3.crate litemap-0.7.3.crate
get https://static.crates.io/crates/log/log-0.4.35.crate log-0.4.35.crate
get https://static.crates.io/crates/lru/lru-0.18.5.crate lru-0.18.5.crate
get https://static.crates.io/crates/memchr/memchr-2.8.3.crate memchr-2.8.3.crate
get https://static.crates.io/crates/multiversion_no_op/multiversion_no_op-1.0.0.crate multiversion_no_op-1.0.0.crate
get https://static.crates.io/crates/nix/nix-0.31.3.crate nix-0.31.3.crate
get https://static.crates.io/crates/num-bigint/num-bigint-0.4.6.crate num-bigint-0.4.6.crate
get https://static.crates.io/crates/num-integer/num-integer-0.1.46.crate num-integer-0.1.46.crate
get https://static.crates.io/crates/num-traits/num-traits-0.2.19.crate num-traits-0.2.19.crate
get https://static.crates.io/crates/once_cell/once_cell-1.21.4.crate once_cell-1.21.4.crate
get https://static.crates.io/crates/percent-encoding/percent-encoding-2.3.2.crate percent-encoding-2.3.2.crate
get https://static.crates.io/crates/pin-project-lite/pin-project-lite-0.2.17.crate pin-project-lite-0.2.17.crate
get https://static.crates.io/crates/portable-atomic/portable-atomic-1.15.0.crate portable-atomic-1.15.0.crate
get https://static.crates.io/crates/proc-macro2/proc-macro2-1.0.107.crate proc-macro2-1.0.107.crate
get https://static.crates.io/crates/pyo3/pyo3-0.30.1.crate pyo3-0.30.1.crate
get https://static.crates.io/crates/pyo3-build-config/pyo3-build-config-0.30.1.crate pyo3-build-config-0.30.1.crate
get https://static.crates.io/crates/pyo3-ffi/pyo3-ffi-0.30.1.crate pyo3-ffi-0.30.1.crate
get https://static.crates.io/crates/pyo3-file/pyo3-file-0.18.0.crate pyo3-file-0.18.0.crate
get https://static.crates.io/crates/pyo3-macros/pyo3-macros-0.30.1.crate pyo3-macros-0.30.1.crate
get https://static.crates.io/crates/pyo3-macros-backend/pyo3-macros-backend-0.30.1.crate pyo3-macros-backend-0.30.1.crate
get https://static.crates.io/crates/quick-xml/quick-xml-0.42.0.crate quick-xml-0.42.0.crate
get https://static.crates.io/crates/quote/quote-1.0.47.crate quote-1.0.47.crate
get https://static.crates.io/crates/r-efi/r-efi-5.2.0.crate r-efi-5.2.0.crate
get https://static.crates.io/crates/r-efi/r-efi-6.0.0.crate r-efi-6.0.0.crate
get https://static.crates.io/crates/radium/radium-0.7.0.crate radium-0.7.0.crate
get https://static.crates.io/crates/regex/regex-1.13.1.crate regex-1.13.1.crate
get https://static.crates.io/crates/regex-automata/regex-automata-0.4.18.crate regex-automata-0.4.18.crate
get https://static.crates.io/crates/regex-syntax/regex-syntax-0.8.11.crate regex-syntax-0.8.11.crate
get https://static.crates.io/crates/rpds/rpds-1.2.1.crate rpds-1.2.1.crate
get https://static.crates.io/crates/rustversion/rustversion-1.0.23.crate rustversion-1.0.23.crate
get https://static.crates.io/crates/scopeguard/scopeguard-1.2.0.crate scopeguard-1.2.0.crate
get https://static.crates.io/crates/serde/serde-1.0.229.crate serde-1.0.229.crate
get https://static.crates.io/crates/serde_core/serde_core-1.0.229.crate serde_core-1.0.229.crate
get https://static.crates.io/crates/serde_derive/serde_derive-1.0.229.crate serde_derive-1.0.229.crate
get https://static.crates.io/crates/serde_json/serde_json-1.0.151.crate serde_json-1.0.151.crate
get https://static.crates.io/crates/shlex/shlex-2.0.1.crate shlex-2.0.1.crate
get https://static.crates.io/crates/simd-adler32/simd-adler32-0.3.10.crate simd-adler32-0.3.10.crate
get https://static.crates.io/crates/simdutf8/simdutf8-0.1.5.crate simdutf8-0.1.5.crate
get https://static.crates.io/crates/slab/slab-0.4.12.crate slab-0.4.12.crate
get https://static.crates.io/crates/smallvec/smallvec-1.16.2.crate smallvec-1.16.2.crate
get https://static.crates.io/crates/speedate/speedate-0.18.0.crate speedate-0.18.0.crate
get https://static.crates.io/crates/stable_deref_trait/stable_deref_trait-1.2.0.crate stable_deref_trait-1.2.0.crate
get https://static.crates.io/crates/strum/strum-0.28.0.crate strum-0.28.0.crate
get https://static.crates.io/crates/strum_macros/strum_macros-0.28.0.crate strum_macros-0.28.0.crate
get https://static.crates.io/crates/syn/syn-2.0.119.crate syn-2.0.119.crate
get https://static.crates.io/crates/syn/syn-3.0.9.crate syn-3.0.9.crate
get https://static.crates.io/crates/synstructure/synstructure-0.13.1.crate synstructure-0.13.1.crate
get https://static.crates.io/crates/tap/tap-1.0.1.crate tap-1.0.1.crate
get https://static.crates.io/crates/target-lexicon/target-lexicon-0.13.5.crate target-lexicon-0.13.5.crate
get https://static.crates.io/crates/tinystr/tinystr-0.7.6.crate tinystr-0.7.6.crate
get https://static.crates.io/crates/triomphe/triomphe-0.1.16.crate triomphe-0.1.16.crate
get https://static.crates.io/crates/typed-path/typed-path-0.13.0.crate typed-path-0.13.0.crate
get https://static.crates.io/crates/unicode-ident/unicode-ident-1.0.27.crate unicode-ident-1.0.27.crate
get https://static.crates.io/crates/url/url-2.5.9.crate url-2.5.9.crate
get https://static.crates.io/crates/utf16_iter/utf16_iter-1.0.5.crate utf16_iter-1.0.5.crate
get https://static.crates.io/crates/utf8_iter/utf8_iter-1.0.4.crate utf8_iter-1.0.4.crate
get https://static.crates.io/crates/uuid/uuid-1.23.4.crate uuid-1.23.4.crate
get https://static.crates.io/crates/version_check/version_check-0.9.5.crate version_check-0.9.5.crate
get https://static.crates.io/crates/wasi/wasi-0.14.2+wasi-0.2.4.crate wasi-0.14.2+wasi-0.2.4.crate
get https://static.crates.io/crates/wasm-bindgen/wasm-bindgen-0.2.130.crate wasm-bindgen-0.2.130.crate
get https://static.crates.io/crates/wasm-bindgen-macro/wasm-bindgen-macro-0.2.130.crate wasm-bindgen-macro-0.2.130.crate
get https://static.crates.io/crates/wasm-bindgen-macro-support/wasm-bindgen-macro-support-0.2.130.crate wasm-bindgen-macro-support-0.2.130.crate
get https://static.crates.io/crates/wasm-bindgen-shared/wasm-bindgen-shared-0.2.130.crate wasm-bindgen-shared-0.2.130.crate
get https://static.crates.io/crates/web-time/web-time-1.1.0.crate web-time-1.1.0.crate
get https://static.crates.io/crates/windows-core/windows-core-0.62.2.crate windows-core-0.62.2.crate
get https://static.crates.io/crates/windows-implement/windows-implement-0.60.2.crate windows-implement-0.60.2.crate
get https://static.crates.io/crates/windows-interface/windows-interface-0.59.3.crate windows-interface-0.59.3.crate
get https://static.crates.io/crates/windows-link/windows-link-0.2.1.crate windows-link-0.2.1.crate
get https://static.crates.io/crates/windows-result/windows-result-0.4.1.crate windows-result-0.4.1.crate
get https://static.crates.io/crates/windows-strings/windows-strings-0.5.1.crate windows-strings-0.5.1.crate
get https://static.crates.io/crates/windows-sys/windows-sys-0.61.2.crate windows-sys-0.61.2.crate
get https://static.crates.io/crates/wit-bindgen-rt/wit-bindgen-rt-0.39.0.crate wit-bindgen-rt-0.39.0.crate
get https://static.crates.io/crates/write16/write16-1.0.0.crate write16-1.0.0.crate
get https://static.crates.io/crates/writeable/writeable-0.5.5.crate writeable-0.5.5.crate
get https://static.crates.io/crates/wyz/wyz-0.5.1.crate wyz-0.5.1.crate
get https://static.crates.io/crates/yoke/yoke-0.7.4.crate yoke-0.7.4.crate
get https://static.crates.io/crates/yoke-derive/yoke-derive-0.7.4.crate yoke-derive-0.7.4.crate
get https://static.crates.io/crates/zerocopy/zerocopy-0.8.25.crate zerocopy-0.8.25.crate
get https://static.crates.io/crates/zerocopy-derive/zerocopy-derive-0.8.25.crate zerocopy-derive-0.8.25.crate
get https://static.crates.io/crates/zerofrom/zerofrom-0.1.4.crate zerofrom-0.1.4.crate
get https://static.crates.io/crates/zerofrom-derive/zerofrom-derive-0.1.4.crate zerofrom-derive-0.1.4.crate
get https://static.crates.io/crates/zerovec/zerovec-0.10.4.crate zerovec-0.10.4.crate
get https://static.crates.io/crates/zerovec-derive/zerovec-derive-0.10.3.crate zerovec-derive-0.10.3.crate
get https://static.crates.io/crates/zip/zip-9.2.2.crate zip-9.2.2.crate
get https://static.crates.io/crates/zlib-rs/zlib-rs-0.6.8.crate zlib-rs-0.6.8.crate
get https://static.crates.io/crates/zmij/zmij-1.0.6.crate zmij-1.0.6.crate
get https://static.crates.io/crates/zopfli/zopfli-0.8.4.crate zopfli-0.8.4.crate
# matplotlib: the five C libraries at matplotlib 3.11.2's own wrap versions, which give
# native pixel parity; qhull and SheenBidi saved under names that are their top folders (the
# release workflow's tree check names a tree by its file)
get https://download.savannah.nongnu.org/releases/freetype/freetype-2.14.3.tar.xz freetype-2.14.3.tar.xz
get https://github.com/harfbuzz/harfbuzz/releases/download/14.1.0/harfbuzz-14.1.0.tar.xz harfbuzz-14.1.0.tar.xz
get https://github.com/Tehreer/SheenBidi/archive/refs/tags/v3.0.0/sheenbidi-3.0.0.tar.gz SheenBidi-3.0.0.tar.gz
get https://github.com/HOST-Oman/libraqm/archive/v0.10.5/libraqm-0.10.5.tar.gz libraqm-0.10.5.tar.gz
get https://github.com/qhull/qhull/archive/v8.0.2/qhull-8.0.2.tar.gz qhull-8.0.2.tar.gz
get https://files.pythonhosted.org/packages/e7/c8/9aa712a0afb882649424dd8de8ad9aa6235e796e84c6052e8f6dc1598d0d/matplotlib-3.11.2.tar.gz matplotlib-3.11.2.tar.gz
get https://files.pythonhosted.org/packages/ba/07/bd78e6a8fae171ea041ef5bba3ed21a003522fa088834b069b1909981f30/kiwisolver-1.5.1.tar.gz kiwisolver-1.5.1.tar.gz
get https://files.pythonhosted.org/packages/ce/a4/9cc30690a394a8305e8be4c9036aa16d0dfddadd09079860b582f562496d/pillow-13.0.0.tar.gz pillow-13.0.0.tar.gz
# Pillow's JPEG codec: libjpeg-turbo at Pillow 13.0.0's own pinned version, compiled without SIMD
get https://github.com/libjpeg-turbo/libjpeg-turbo/releases/download/3.2.0/libjpeg-turbo-3.2.0.tar.gz libjpeg-turbo-3.2.0.tar.gz
# contourpy's sdist, a dependency of matplotlib whose C++ is compiled for the guest
get https://files.pythonhosted.org/packages/83/5a/a55177dd22553a277388e8a1b3220e92de91bacb28356cdc73caa240121d/contourpy-1.4.0.tar.gz contourpy-1.4.0.tar.gz
# lxml: libxml2 and libxslt, the newest release of each, and lxml's sdist, whose
# Cython-generated C is compiled
get https://download.gnome.org/sources/libxml2/2.15/libxml2-2.15.4.tar.xz libxml2-2.15.4.tar.xz
get https://download.gnome.org/sources/libxslt/1.1/libxslt-1.1.45.tar.xz libxslt-1.1.45.tar.xz
get https://files.pythonhosted.org/packages/23/ad/28ecd7cb894d172f3c9c80a075eeeb2017ac62e3632cee05a5f9493547eb/lxml-6.1.3.tar.gz lxml-6.1.3.tar.gz
# scipy: its sdist, built with meson against OpenBLAS 0.3.34, whose C LAPACK is the
# LAPACK (no Fortran compiler targets wasm32-wasip1)
get https://files.pythonhosted.org/packages/7e/74/66de6258867beb2ef08f35f9f2ac017a52cacd5081714d239ff1a442d458/scipy-1.18.1.tar.gz scipy-1.18.1.tar.gz
get https://github.com/OpenMathLib/OpenBLAS/releases/download/v0.3.34/OpenBLAS-0.3.34.tar.gz OpenBLAS-0.3.34.tar.gz
# scikit-learn: its sdist, Cython, C and C++ built with meson against step 57's scipy
get https://files.pythonhosted.org/packages/d2/eb/eaf5e07fcc0da7149b0e084f24e54edd7441b9a89ce7e034032ae97fe3a0/scikit_learn-1.9.1.tar.gz scikit_learn-1.9.1.tar.gz
# statsmodels: its sdist, Cython and C built with meson against step 57's scipy
get https://files.pythonhosted.org/packages/a8/1f/a3cbf6ed7cf6286afec694bfef561f3e51483197716717fb8476f1f0c50e/statsmodels-0.15.0.tar.gz statsmodels-0.15.0.tar.gz
# Header-only C++ that is compiled in (matplotlib's and kiwisolver's bindings), so its notices ship
get https://files.pythonhosted.org/packages/33/fd/8762f7ee3e4e4be6d1d846cffb4916dd9bb02b2f800d3603718a0efe494c/pybind11-3.1.0-py3-none-any.whl pybind11-3.1.0-py3-none-any.whl
get https://files.pythonhosted.org/packages/8b/3c/823fda3f226d84f983e48005527a6dd2dc365220ac4f098b770779d9f4a1/cppy-1.3.1-py3-none-any.whl cppy-1.3.1-py3-none-any.whl

# Host-neutral build tools (wheels, installed offline with their hashes)
get https://files.pythonhosted.org/packages/57/99/36cd25f9598eef70db97577440a70a360af505f6f01c2338a18d1556079c/meson-1.12.1-py3-none-any.whl meson-1.12.1-py3-none-any.whl
get https://files.pythonhosted.org/packages/b0/79/f0f1ca286b78f6f33c521a36b5cbd5bd697c0d66217d8856f443aeb9dd77/versioneer-0.29-py3-none-any.whl versioneer-0.29-py3-none-any.whl

# Pure-Python packages for the stdlib zip
get https://files.pythonhosted.org/packages/ec/57/56b9bcc3c9c6a792fcbaf139543cee77261f3651ca9da0c93f5c1221264b/python_dateutil-2.9.0.post0-py2.py3-none-any.whl python_dateutil-2.9.0.post0-py2.py3-none-any.whl
get https://files.pythonhosted.org/packages/0a/66/9a06c2227fedfd4919f0eaaa8b94377d9730882a7e4f95823c9a331ab5e1/tzdata-2026.6-py2.py3-none-any.whl tzdata-2026.6-py2.py3-none-any.whl
get https://files.pythonhosted.org/packages/b7/ce/149a00dd41f10bc29e5921b496af8b574d8413afcd5e30dfa0ed46c2cc5e/six-1.17.0-py2.py3-none-any.whl six-1.17.0-py2.py3-none-any.whl
get https://files.pythonhosted.org/packages/e7/05/c19819d5e3d95294a6f5947fb9b9629efb316b96de511b418c53d245aae6/cycler-0.12.1-py3-none-any.whl cycler-0.12.1-py3-none-any.whl
get https://files.pythonhosted.org/packages/38/bb/d215ee7c73b61497b28a5503f9f53523f294fcc936762b7caf90e0c1c2b5/pyparsing-3.3.3-py3-none-any.whl pyparsing-3.3.3-py3-none-any.whl
get https://files.pythonhosted.org/packages/63/34/ba1c580383c9eada3711951fef0795c80b829a078d72188184bcab9dd527/packaging-26.3-py3-none-any.whl packaging-26.3-py3-none-any.whl
get https://files.pythonhosted.org/packages/3d/61/4161946319472aaa9b897bd18ad5108a5b10f5ebaa503d921a001ac4fff9/fonttools-4.67.0-py3-none-any.whl fonttools-4.67.0-py3-none-any.whl
# Tier A: thirty pure-Python distributions, each its py3-none-any wheel, but pyyaml
# and markupsafe, which publish no pure wheel: their sdists, whose pure package folders step 70 takes
get https://files.pythonhosted.org/packages/c0/da/977ded879c29cbd04de313843e76868e6e13408a94ed6b987245dc7c8506/openpyxl-3.1.5-py2.py3-none-any.whl openpyxl-3.1.5-py2.py3-none-any.whl
get https://files.pythonhosted.org/packages/c1/8b/5fe2cc11fee489817272089c4203e679c63b570a5aaeb18d852ae3cbba6a/et_xmlfile-2.0.0-py3-none-any.whl et_xmlfile-2.0.0-py3-none-any.whl
get https://files.pythonhosted.org/packages/3a/0c/3662f4a66880196a590b202f0db82d919dd2f89e99a27fadef91c4a33d41/xlsxwriter-3.2.9-py3-none-any.whl xlsxwriter-3.2.9-py3-none-any.whl
get https://files.pythonhosted.org/packages/1a/62/c8d562e7766786ba6587d09c5a8ba9f718ed3fa8af7f4553e8f91c36f302/xlrd-2.0.2-py2.py3-none-any.whl xlrd-2.0.2-py2.py3-none-any.whl
get https://files.pythonhosted.org/packages/3f/4b/77e8ad4ac42c9d93600f40541a50e9feb3a61d2bbee2d76f659346072051/pypdf-6.21.4-py3-none-any.whl pypdf-6.21.4-py3-none-any.whl
get https://files.pythonhosted.org/packages/07/6c/aa3f2f849e01cb6a001cd8554a88d4c77c5c1a31c95bdf1cf9301e6d9ef4/defusedxml-0.7.1-py2.py3-none-any.whl defusedxml-0.7.1-py2.py3-none-any.whl
get https://files.pythonhosted.org/packages/88/c6/92fcd42f1ba33e1184263f25bfabf3d27c383410470f169e4b8163bf9c17/beautifulsoup4-4.15.0-py3-none-any.whl beautifulsoup4-4.15.0-py3-none-any.whl
get https://files.pythonhosted.org/packages/cd/65/7fae69a095696195334a934eab23aeb12e2715e6c3f08025d2f91942750e/soupsieve-4.1.1-py3-none-any.whl soupsieve-4.1.1-py3-none-any.whl
get https://files.pythonhosted.org/packages/6c/dd/a834df6482147d48e225a49515aabc28974ad5a4ca3215c18a882565b028/html5lib-1.1-py2.py3-none-any.whl html5lib-1.1-py2.py3-none-any.whl
get https://files.pythonhosted.org/packages/77/c6/040cbc72480d789a5f40d63fb484d3106554c4dfa2d2b70ad5022057750f/webencodings-0.6.1-py3-none-any.whl webencodings-0.6.1-py3-none-any.whl
get https://files.pythonhosted.org/packages/05/8e/961c0007c59b8dd7729d542c61a4d537767a59645b82a0b521206e1e25c2/pyyaml-6.0.3.tar.gz pyyaml-6.0.3.tar.gz
get https://files.pythonhosted.org/packages/c7/18/c86eb8e0202e32dd3df50d43d7ff9854f8e0603945ff398974c1d91ac1ef/tomli_w-1.2.0-py3-none-any.whl tomli_w-1.2.0-py3-none-any.whl
get https://files.pythonhosted.org/packages/62/a1/3d680cbfd5f4b8f15abc1d571870c5fc3e594bb582bc3b64ea099db13e56/jinja2-3.1.6-py3-none-any.whl jinja2-3.1.6-py3-none-any.whl
get https://files.pythonhosted.org/packages/38/9b/e422a865e1d5d57d0e509b4e0bf1c1a70a7f6382c29a5aa428df994c8bc8/markupsafe-3.0.4.tar.gz markupsafe-3.0.4.tar.gz
get https://files.pythonhosted.org/packages/99/55/db07de81b5c630da5cbf5c7df646580ca26dfaefa593667fc6f2fe016d2e/tabulate-0.10.0-py3-none-any.whl tabulate-0.10.0-py3-none-any.whl
get https://files.pythonhosted.org/packages/fc/ad/d07d7862a62ffa6d79d68074d14823243dd235a77c45262acbf6adeb28bf/charset_normalizer-3.5.2-py3-none-any.whl charset_normalizer-3.5.2-py3-none-any.whl
get https://files.pythonhosted.org/packages/38/34/98a2f52245f4d47be93b580dae5f9861ef58977d73a79eb47c58f1ad1f3a/xmltodict-1.0.4-py3-none-any.whl xmltodict-1.0.4-py3-none-any.whl
get https://files.pythonhosted.org/packages/dc/76/3af777226b63a5e64a6b36b1ec5855c14e2b94a37096d4760e595fc43511/networkx-3.7.tar.gz networkx-3.7.tar.gz
get https://files.pythonhosted.org/packages/a2/09/77d55d46fd61b4a135c444fc97158ef34a095e5681d0a6c10b75bf356191/sympy-1.14.0-py3-none-any.whl sympy-1.14.0-py3-none-any.whl
get https://files.pythonhosted.org/packages/43/e3/7d92a15f894aa0c9c4b49b8ee9ac9850d6e63b03c9c32c0367a13ae62209/mpmath-1.3.0-py3-none-any.whl mpmath-1.3.0-py3-none-any.whl
get https://files.pythonhosted.org/packages/20/70/cd3cf5cff538323076a879edef02cce6f13f7d75e03d12f211b0a0dbd178/patsy-1.0.3-py2.py3-none-any.whl patsy-1.0.3-py2.py3-none-any.whl
get https://files.pythonhosted.org/packages/64/b4/17d4b0b2a2dc85a6df63d1157e028ed19f90d4cd97c36717afef2bc2f395/attrs-26.1.0-py3-none-any.whl attrs-26.1.0-py3-none-any.whl
get https://files.pythonhosted.org/packages/5d/57/3c4b1c6f2e0cc29ba023802458ea3d2a996f87085559e4a5f2192d549532/more_itertools-11.2.1-py3-none-any.whl more_itertools-11.2.1-py3-none-any.whl
get https://files.pythonhosted.org/packages/db/17/4c8beb6c8c4176c6bf143bfd7e1e4dd6719b00ced90738c7ac471b71c1df/toolz-1.2.0-py3-none-any.whl toolz-1.2.0-py3-none-any.whl
get https://files.pythonhosted.org/packages/a7/03/921a3d3c75785aca9ebfbfcabfbc3a1be12e2ab5265deb026d55a5a3f83e/tqdm-4.70.1-py3-none-any.whl tqdm-4.70.1-py3-none-any.whl
get https://files.pythonhosted.org/packages/49/d3/b8441a820a491ddfc024b0b0cf0393375b75ea13866d9c66727e54c2fc80/typing_extensions-4.16.0-py3-none-any.whl typing_extensions-4.16.0-py3-none-any.whl
# pydantic and the two packages it imports beside typing-extensions: pure wheels; pydantic's
# Rust half is pydantic-core's sdist, above
get https://files.pythonhosted.org/packages/72/b8/b864503789ef5c58597d2a7b4adbee62c26440ab1e682581fc6838df8947/pydantic-2.14.3-py3-none-any.whl pydantic-2.14.3-py3-none-any.whl
get https://files.pythonhosted.org/packages/99/91/8acff4f5e50511b911bbccb72b8628a49c68ce14148cd9f6431094859a90/annotated_types-0.8.0-py3-none-any.whl annotated_types-0.8.0-py3-none-any.whl
get https://files.pythonhosted.org/packages/de/0c/ea2544850a7c135e15033a5c7a8e7211136184b7ae63e2239d557c2b3019/typing_inspection-0.4.5-py3-none-any.whl typing_inspection-0.4.5-py3-none-any.whl
# jsonschema and the two pure packages it stands on beside attrs and rpds-py; rpds-py is its
# sdist, below, whose Rust step 52 compiles
get https://files.pythonhosted.org/packages/2c/58/ca301544e1fa93ed4f80d724bf5b194f6e4b945841c5bfd555878eea9fcb/referencing-0.37.0-py3-none-any.whl referencing-0.37.0-py3-none-any.whl
get https://files.pythonhosted.org/packages/41/45/1a4ed80516f02155c51f51e8cedb3c1902296743db0bbc66608a0db2814f/jsonschema_specifications-2025.9.1-py3-none-any.whl jsonschema_specifications-2025.9.1-py3-none-any.whl
get https://files.pythonhosted.org/packages/69/90/f63fb5873511e014207a475e2bb4e8b2e570d655b00ac19a9a0ca0a385ee/jsonschema-4.26.0-py3-none-any.whl jsonschema-4.26.0-py3-none-any.whl
# altair, its pure wheel: Vega-Lite charts as JSON and HTML, on jsonschema; step 70 leaves out its
# unread vega-themes.json
get https://files.pythonhosted.org/packages/ca/b9/10a8bb13a0462e0bc4e02c0b7b8237dc24ab590f5bb4be94bec5e8f1d532/altair-6.3.0-py3-none-any.whl altair-6.3.0-py3-none-any.whl
# fpdf2, from its sdist, which step 70 stages with its carried patch: PDFs from text, images, SVG
# and simple HTML; under LGPL-3.0, so step 70 keeps its source beside its bytecode
get https://files.pythonhosted.org/packages/ec/be/440da8ede1cf7aaff73be5c5a6d0dc6f2938df6604ffbc313f9c6dc63f55/fpdf2-2.9.0.tar.gz fpdf2-2.9.0.tar.gz
get https://files.pythonhosted.org/packages/18/53/84099323c2ec4be98d935f63c033ac4151ee83836ca1050ede3b3aadf155/joblib-1.6.0-py3-none-any.whl joblib-1.6.0-py3-none-any.whl
get https://files.pythonhosted.org/packages/88/39/799be3f2f0f38cc727ee3b4f1445fe6d5e4133064ec2e4115069418a5bb6/cloudpickle-3.1.2-py3-none-any.whl cloudpickle-3.1.2-py3-none-any.whl
get https://files.pythonhosted.org/packages/43/3f/f88a53f60a472b46f4023f56d204dd7de33d34c5d2acbfa0d70a674e639e/threadpoolctl-3.7.0-py3-none-any.whl threadpoolctl-3.7.0-py3-none-any.whl
get https://files.pythonhosted.org/packages/d1/89/5d4c86da1130d9059681e5b6cd7645df5c10279a6a079c5c37dcb2cc6f3f/narwhals-2.27.1-py3-none-any.whl narwhals-2.27.1-py3-none-any.whl
# seaborn and reportlab: seaborn's sdist, which holds the licences of the five
# pieces of code it vendors (its wheel holds one licence), and reportlab's wheel; both pure Python
get https://files.pythonhosted.org/packages/86/59/a451d7420a77ab0b98f7affa3a1d78a313d2f7281a57afb1a34bae8ab412/seaborn-0.13.2.tar.gz seaborn-0.13.2.tar.gz
get https://files.pythonhosted.org/packages/db/cb/dacbc268cb68d0428ea2cbd85266195a9ab3e677449589ddae59bd7542ac/reportlab-5.0.1-py3-none-any.whl reportlab-5.0.1-py3-none-any.whl
# python-docx and python-pptx: each its sdist, since a pure package that carries a patch comes
# from its sdist, which also holds the project's own tests; both pure Python
get https://files.pythonhosted.org/packages/a9/f7/eddfe33871520adab45aaa1a71f0402a2252050c14c7e3009446c8f4701c/python_docx-1.2.0.tar.gz python_docx-1.2.0.tar.gz
get https://files.pythonhosted.org/packages/52/a9/0c0db8d37b2b8a645666f7fd8accea4c6224e013c42b1d5c17c93590cd06/python_pptx-1.0.2.tar.gz python_pptx-1.0.2.tar.gz
# statsmodels' formula engine formulaic and its two requirements, each its pure wheel;
# wrapt's py3-none-any wheel is upstream's pure form, its C file carried as source only
get https://files.pythonhosted.org/packages/fc/75/0576b03f7889ad25b5385b4f6c69e0543713425a6f193b056c9b0a2e65ce/formulaic-1.2.2-py3-none-any.whl formulaic-1.2.2-py3-none-any.whl
get https://files.pythonhosted.org/packages/a1/d3/20a61a248feb1249cd81f83ce731f0bdf5170ed96a08a298f7081cda9e90/interface_meta-2.0.1-py3-none-any.whl interface_meta-2.0.1-py3-none-any.whl
get https://files.pythonhosted.org/packages/77/8b/1ea57b936b70f98e8e7620a352578096d778dbee95b262f73c066d210ffb/wrapt-2.5.2-py3-none-any.whl wrapt-2.5.2-py3-none-any.whl
# pdfplumber, its pure wheel, and pdfminer.six, which it pins exactly, from its sdist, since it
# carries a patch; xarray from its sdist, which holds the notices of the code it adapts (its wheel
# holds one licence); all pure Python
get https://files.pythonhosted.org/packages/a2/9a/07d658e1e7fad860f1c541ab941348125dbdab773be3a0afaf32361866c7/pdfplumber-0.11.10-py3-none-any.whl pdfplumber-0.11.10-py3-none-any.whl
get https://files.pythonhosted.org/packages/34/a4/5cec1112009f0439a5ca6afa8ace321f0ab2f48da3255b7a1c8953014670/pdfminer_six-20260107.tar.gz pdfminer_six-20260107.tar.gz
get https://files.pythonhosted.org/packages/ff/f5/781c70b234f54e0401f4f7c4427a7486da38d50dbb138c7d7c55144b3d86/xarray-2026.9.0.tar.gz xarray-2026.9.0.tar.gz
# drawsvg, its pure wheel: vector drawings and SMIL animations as SVG and HTML
get https://files.pythonhosted.org/packages/15/5a/c47c10de42c49a3a9957123d77e5692b56b4fbc342b55285b52c41a8f1c1/drawsvg-2.4.2-py3-none-any.whl drawsvg-2.4.2-py3-none-any.whl
# SVG to PNG through cairo: pixman, libpng and cairo, built from their release tarballs (libpng's
# 614 files equal the tree of its tag v1.6.59, whose signature is Cosmin Truta's key
# 1FED507E3236B4A6E53E922BB292C64843FF5BCF); cffi's sdist, whose C backend is built in, and
# pycparser, which the build host's cffi reads cairocffi's declarations with; cairocffi and
# CairoSVG from their sdists; tinycss2, cssselect2 and imageio, each its pure wheel
get https://www.cairographics.org/releases/pixman-0.46.4.tar.xz pixman-0.46.4.tar.xz
get https://downloads.sourceforge.net/project/libpng/libpng16/1.6.59/libpng-1.6.59.tar.xz libpng-1.6.59.tar.xz
get https://www.cairographics.org/releases/cairo-1.18.6.tar.xz cairo-1.18.6.tar.xz
get https://files.pythonhosted.org/packages/9e/ef/008a1939e372c06329a3fce4279c02f328488f3526744906eeec3da7ad5f/cffi-2.1.1.tar.gz cffi-2.1.1.tar.gz
get https://files.pythonhosted.org/packages/b6/ae/315bbeee126a769cbde43cf4908acb4b40408d8bf8bbf334dd7368d8dadf/pycparser-3.12-py3-none-any.whl pycparser-3.12-py3-none-any.whl
get https://files.pythonhosted.org/packages/70/c5/1a4dc131459e68a173cbdab5fad6b524f53f9c1ef7861b7698e998b837cc/cairocffi-1.7.1.tar.gz cairocffi-1.7.1.tar.gz
get https://files.pythonhosted.org/packages/c6/80/db62c0a96d2e55282c83524f6b1d02f09c7fd7f612e93bf83e30de1dc75c/cairosvg-2.9.1.tar.gz cairosvg-2.9.1.tar.gz
get https://files.pythonhosted.org/packages/60/45/c7b5c3168458db837e8ceab06dc77824e18202679d0463f0e8f002143a97/tinycss2-1.5.1-py3-none-any.whl tinycss2-1.5.1-py3-none-any.whl
get https://files.pythonhosted.org/packages/bd/59/6b1daa3b94de8970e2a2787ba73616c2d0675d2f948ef4cad8bef7f21bc6/cssselect2-0.10.1-py3-none-any.whl cssselect2-0.10.1-py3-none-any.whl
get https://files.pythonhosted.org/packages/7d/8a/3b7f62b9df56460959f1b9bef094248d2a4d7f393c5b0d2da8efcdf0e40e/imageio-2.38.1-py3-none-any.whl imageio-2.38.1-py3-none-any.whl
# plotly from its sdist, since it carries a patch; pure Python. Two notices its files name only by
# URL: cmocean's licence at the last commit that touched it, and maplibre-gl-js's at the release
# plotly.js 4.1.1 bundles
get https://files.pythonhosted.org/packages/49/c3/72b369f5ed7701b04ab0ea3dcf83e9bbce71c0b3bc6f07f87568550d09ea/plotly-7.1.0.tar.gz plotly-7.1.0.tar.gz
get https://raw.githubusercontent.com/matplotlib/cmocean/501d10ef9ecb3d8f56ac093894b750c8367e044a/LICENSE.txt cmocean-501d10ef-LICENSE.txt
get https://raw.githubusercontent.com/maplibre/maplibre-gl-js/v6.9.0/LICENSE.txt maplibre-gl-js-v6.9.0-LICENSE.txt
# pytz, rich with markdown-it-py, mdurl and Pygments, Faker, and xyzservices, each its pure wheel;
# folium and branca from their sdists, since each carries a patch; all pure Python. Four notices
# the wheels name and do not carry: wcwidth's and PyFilesystem2's licences, for the tables and code
# rich takes from them, each from its wheel; text-unidecode's licence, for the transliteration table
# Faker ships, from its sdist; and BSD-2-Clause's text, for the leaflet-providers data xyzservices
# ships, from SPDX's license-list-data at the same commit as the texts below
get https://files.pythonhosted.org/packages/b6/25/564f3fc5b70c1398d706c51f2b1470d0ea0b1b2f96fee67877b6f5bdf3b6/pytz-2026.6-py2.py3-none-any.whl pytz-2026.6-py2.py3-none-any.whl
get https://files.pythonhosted.org/packages/82/3b/64d4899d73f91ba49a8c18a8ff3f0ea8f1c1d75481760df8c68ef5235bf5/rich-15.0.0-py3-none-any.whl rich-15.0.0-py3-none-any.whl
get https://files.pythonhosted.org/packages/c9/31/5f0ac2f1a1c67423c995c731a11cd4ad05d081a2be969d74f868bdb9cc70/markdown_it_py-4.3.0-py3-none-any.whl markdown_it_py-4.3.0-py3-none-any.whl
get https://files.pythonhosted.org/packages/b3/38/89ba8ad64ae25be8de66a6d463314cf1eb366222074cfda9ee839c56a4b4/mdurl-0.1.2-py3-none-any.whl mdurl-0.1.2-py3-none-any.whl
get https://files.pythonhosted.org/packages/71/46/17f022dd3e953bf20a04a028a21ec746d942f8d2af30fa0f124fa0e6a684/pygments-2.21.0-py3-none-any.whl pygments-2.21.0-py3-none-any.whl
get https://files.pythonhosted.org/packages/85/2d/031405437c6ccdc5fb24fc8cc715fbe5fbf9af492749ad070d9cc85f69dc/faker-40.54.0-py3-none-any.whl faker-40.54.0-py3-none-any.whl
get https://files.pythonhosted.org/packages/c7/76/84a1b1b00ce71f9c0c44af7d80f310c02e2e583591fe7d4cb03baecd0d3f/folium-0.20.0.tar.gz folium-0.20.0.tar.gz
get https://files.pythonhosted.org/packages/32/14/9d409124bda3f4ab7af3802aba07181d1fd56aa96cc4b999faea6a27a0d2/branca-0.8.2.tar.gz branca-0.8.2.tar.gz
get https://files.pythonhosted.org/packages/a8/71/9219fe65ef32bddc0b5d14e1d98dfefe9d2c9c1b1d1e93efca1f29fcbd4d/xyzservices-2026.9.1-py3-none-any.whl xyzservices-2026.9.1-py3-none-any.whl
get https://files.pythonhosted.org/packages/6f/0c/309b1813b230d1dbbd6f2c2ab2bb21ef68992358977605d9ef289bbfedcc/wcwidth-0.9.4-py3-none-any.whl wcwidth-0.9.4-py3-none-any.whl
get https://files.pythonhosted.org/packages/b9/5c/a3d95dc1ec6cdeb032d789b552ecc76effa3557ea9186e1566df6aac18df/fs-2.4.16-py2.py3-none-any.whl fs-2.4.16-py2.py3-none-any.whl
get https://files.pythonhosted.org/packages/ab/e2/e9a00f0ccb71718418230718b3d900e71a5d16e701a3dae079a21e9cd8f8/text-unidecode-1.3.tar.gz text-unidecode-1.3.tar.gz
get https://raw.githubusercontent.com/spdx/license-list-data/31ba1a50e5397e00a304dbadc76531740e89ee48/text/BSD-2-Clause.txt spdx-31ba1a50-BSD-2-Clause.txt
# segno, its pure wheel: QR and Micro QR codes; and qrcode-artistic, its pure wheel, segno's
# plugin for Pillow images and codes over a picture
get https://files.pythonhosted.org/packages/d6/02/12c73fd423eb9577b97fc1924966b929eff7074ae6b2e15dd3d30cb9e4ae/segno-1.6.6-py3-none-any.whl segno-1.6.6-py3-none-any.whl
get https://files.pythonhosted.org/packages/10/62/81f17a375319b3d0242a3b93dd2d30ce16e5592544e1762f8c2e7514c9d2/qrcode_artistic-3.0.2-py3-none-any.whl qrcode_artistic-3.0.2-py3-none-any.whl
# python-barcode, its pure wheel: EAN, UPC, ISBN, Code 39, Code 128 and more, as SVG or through
# Pillow; step 70 leaves out its docs folder and its font
get https://files.pythonhosted.org/packages/b2/34/810885dca784b02e5ad0f71ced9c06ba5e9d33a6493bc886f7470ce82a39/python_barcode-0.16.1-py3-none-any.whl python_barcode-0.16.1-py3-none-any.whl
# icalendar, its pure wheel: read and write .ics calendars; step 70 leaves out its tests
get https://files.pythonhosted.org/packages/a5/f9/ececbb7618626dd6f70603d2b8d6faa39d7c81631b434fa242288ede4719/icalendar-7.3.2-py3-none-any.whl icalendar-7.3.2-py3-none-any.whl
# holidays, from its sdist, which step 70 stages with its carried patch: public and market
# holidays, their names translated
get https://files.pythonhosted.org/packages/f3/34/5ed9d852606552e19ac76eb9966ce6b1f40f943ad22978fc0012b7d2ff58/holidays-0.109.tar.gz holidays-0.109.tar.gz

# Licence notices of what wasi-sdk 34 links in (its tarball carries none), at the commits its VERSION
# names (wasi-libc 2e6fb9d8, LLVM 895aa2c8, 23.1.0)
get https://raw.githubusercontent.com/WebAssembly/wasi-libc/2e6fb9d8ee0cdf9e431fbcabe8af3115de000a13/LICENSE wasi-libc-2e6fb9d8-LICENSE
get https://raw.githubusercontent.com/WebAssembly/wasi-libc/2e6fb9d8ee0cdf9e431fbcabe8af3115de000a13/LICENSE-APACHE wasi-libc-2e6fb9d8-LICENSE-APACHE
get https://raw.githubusercontent.com/WebAssembly/wasi-libc/2e6fb9d8ee0cdf9e431fbcabe8af3115de000a13/LICENSE-APACHE-LLVM wasi-libc-2e6fb9d8-LICENSE-APACHE-LLVM
get https://raw.githubusercontent.com/WebAssembly/wasi-libc/2e6fb9d8ee0cdf9e431fbcabe8af3115de000a13/LICENSE-MIT wasi-libc-2e6fb9d8-LICENSE-MIT
get https://raw.githubusercontent.com/WebAssembly/wasi-libc/2e6fb9d8ee0cdf9e431fbcabe8af3115de000a13/libc-top-half/musl/COPYRIGHT wasi-libc-2e6fb9d8-musl-COPYRIGHT
get https://raw.githubusercontent.com/WebAssembly/wasi-libc/2e6fb9d8ee0cdf9e431fbcabe8af3115de000a13/libc-bottom-half/cloudlibc/LICENSE wasi-libc-2e6fb9d8-cloudlibc-LICENSE
get https://raw.githubusercontent.com/llvm/llvm-project/895aa2c896ada719451be2e3673c83da8ddf1141/libcxx/LICENSE.TXT llvm-895aa2c8-libcxx-LICENSE.TXT
get https://raw.githubusercontent.com/llvm/llvm-project/895aa2c896ada719451be2e3673c83da8ddf1141/libcxxabi/LICENSE.TXT llvm-895aa2c8-libcxxabi-LICENSE.TXT
get https://raw.githubusercontent.com/llvm/llvm-project/895aa2c896ada719451be2e3673c83da8ddf1141/libunwind/LICENSE.TXT llvm-895aa2c8-libunwind-LICENSE.TXT
get https://raw.githubusercontent.com/llvm/llvm-project/895aa2c896ada719451be2e3673c83da8ddf1141/compiler-rt/LICENSE.TXT llvm-895aa2c8-compiler-rt-LICENSE.TXT
# The Unicode data terms of HarfBuzz's tables, whose tree carries no copy: the
# Unicode License V3 from Unicode's own repository at a commit, so the bytes cannot change
get https://raw.githubusercontent.com/unicode-org/unicodetools/4fd8eca90b30aa4c72543ccddb4c15d05becdf8d/LICENSE unicodetools-4fd8eca9-LICENSE
# The full MPL-2.0 text tqdm's notice needs: its wheel carries only Exhibit A;
# SPDX's license-list-data at a commit, so the bytes cannot change
get https://raw.githubusercontent.com/spdx/license-list-data/31ba1a50e5397e00a304dbadc76531740e89ee48/text/MPL-2.0.txt spdx-31ba1a50-MPL-2.0.txt
# The full GPL-3.0 text CairoSVG's LGPL-3.0 builds on, which CairoSVG's own LICENSE does not
# carry; from the same SPDX commit
get https://raw.githubusercontent.com/spdx/license-list-data/31ba1a50e5397e00a304dbadc76531740e89ee48/text/GPL-3.0-only.txt spdx-31ba1a50-GPL-3.0-only.txt
# The MIT text for the wasip1 crate compiled into Rust's standard library, which ships no licence
# file of its own; from the same SPDX commit
get https://raw.githubusercontent.com/spdx/license-list-data/31ba1a50e5397e00a304dbadc76531740e89ee48/text/MIT.txt spdx-31ba1a50-MIT.txt
# The BSD-3-Clause text for the JSON Schema metaschemas jsonschema-specifications ships, which
# its wheel does not carry; from the same SPDX commit
get https://raw.githubusercontent.com/spdx/license-list-data/31ba1a50e5397e00a304dbadc76531740e89ee48/text/BSD-3-Clause.txt spdx-31ba1a50-BSD-3-Clause.txt
# The notices of three projects scikit-learn adapts code from with no full notice of their own:
# numpydoc's docscrape, django's slugify and pytest's lines in
# sklearn/utils/_testing.py, each at the last commit that touched the file
get https://raw.githubusercontent.com/numpy/numpydoc/894c8c47646fcbb4eae4fca068c229ae761f7a62/LICENSE.txt numpydoc-894c8c47-LICENSE.txt
get https://raw.githubusercontent.com/django/django/1dae4ac1778f04805c0ed62c8debb13b281ba02b/LICENSE django-1dae4ac1-LICENSE
get https://raw.githubusercontent.com/pytest-dev/pytest/0d90a31d4a647fa7ba0d53a05b9266c2d4aaa05a/LICENSE pytest-0d90a31d-LICENSE
# The notice of the project statsmodels' parallel_func is copied from, which carries no full notice
# of its own: MNE-Python's licence at the last commit that touched it
get https://raw.githubusercontent.com/mne-tools/mne-python/2c4a3b03968a29570f87c3d741d2adc53b35f1dc/LICENSE.txt mne-python-2c4a3b03-LICENSE.txt
# The notice of Vega-Lite, whose JSON schema altair ships and generates its schema modules from,
# which altair's wheel does not carry: its licence at the commit its tag v6.4.1 names
get https://raw.githubusercontent.com/vega/vega-lite/d4492fea78c00294e1253776baba21bc280d062f/LICENSE vega-lite-d4492fea-LICENSE

# The pure-Python packages' own tests: each sdist, or its release tag's archive where the
# sdist carries none (named -tag.tar.gz), and pypdf's sample files at the commit its 6.21.4
# tag records for its sample-files submodule. Data only: the judge unpacks and stages them.
tests https://files.pythonhosted.org/packages/94/36/102e180f8f5dbaee88b26595b01ca8aa80bf4e62128d9aa94265b3996c96/fonttools-4.67.0.tar.gz fonttools-4.67.0.tar.gz
tests https://files.pythonhosted.org/packages/e4/11/b213bebff182584360cb8d17c72c1677fec5c5c228de439e63bcf8ab1c8f/pyparsing-3.3.3.tar.gz pyparsing-3.3.3.tar.gz
tests https://files.pythonhosted.org/packages/7d/fa/3944b40b07da9ce895c0e6303a5ab7d53da063554f534556b134a54d6093/packaging-26.3.tar.gz packaging-26.3.tar.gz
tests https://files.pythonhosted.org/packages/66/c0/0c8b6ad9f17a802ee498c46e004a0eb49bc148f2fd230864601a86dcf6db/python-dateutil-2.9.0.post0.tar.gz python-dateutil-2.9.0.post0.tar.gz
tests https://files.pythonhosted.org/packages/94/e7/b2c673351809dca68a0e064b6af791aa332cf192da575fd474ed7d6f16a2/six-1.17.0.tar.gz six-1.17.0.tar.gz
tests https://files.pythonhosted.org/packages/7a/29/6a1391d31cd00ff9e927215a224a880e1e84e826b64ba80a499e51c074d8/tzdata-2026.6.tar.gz tzdata-2026.6.tar.gz
tests https://files.pythonhosted.org/packages/1e/e1/ec8f4d155c997c45917153a5521e60d6ee6389d68abdcbc8e44e564caffc/pypdf-6.21.4.tar.gz pypdf-6.21.4.tar.gz
tests https://files.pythonhosted.org/packages/43/65/318323f98dbee45d42dff61d8f047181bc6f2268a9068cfad035a46be5af/beautifulsoup4-4.15.0.tar.gz beautifulsoup4-4.15.0.tar.gz
tests https://files.pythonhosted.org/packages/1f/52/ee5646b65d98a252e807ccc37725363942372a4113072e0bce7ed22f8b84/soupsieve-4.1.1.tar.gz soupsieve-4.1.1.tar.gz
tests https://files.pythonhosted.org/packages/ac/b6/b55c3f49042f1df3dcd422b7f224f939892ee94f22abcf503a9b7339eaf2/html5lib-1.1.tar.gz html5lib-1.1.tar.gz
tests https://files.pythonhosted.org/packages/d5/a0/8fd707bcb776a7be556bad06a2ea5fb9bd519df78ef8e26f70ccf0f38bff/webencodings-0.6.1.tar.gz webencodings-0.6.1.tar.gz
tests https://files.pythonhosted.org/packages/0f/d5/c66da9b79e5bdb124974bfe172b4daf3c984ebd9c2a06e2b8a4dc7331c72/defusedxml-0.7.1.tar.gz defusedxml-0.7.1.tar.gz
tests https://files.pythonhosted.org/packages/19/70/80f3b7c10d2630aa66414bf23d210386700aa390547278c789afa994fd7e/xmltodict-1.0.4.tar.gz xmltodict-1.0.4.tar.gz
tests https://files.pythonhosted.org/packages/df/bf/f7da0350254c0ed7c72f3e33cef02e048281fec7ecec5f032d4aac52226b/jinja2-3.1.6.tar.gz jinja2-3.1.6.tar.gz
tests https://files.pythonhosted.org/packages/46/58/8c37dea7bbf769b20d58e7ace7e5edfe65b849442b00ffcdd56be88697c6/tabulate-0.10.0.tar.gz tabulate-0.10.0.tar.gz
tests https://files.pythonhosted.org/packages/33/1c/f41d4e74c28ab327ff3acd36053f7ea506c55872d7a90b0fa71aa3ab0c89/charset_normalizer-3.5.2.tar.gz charset_normalizer-3.5.2.tar.gz
tests https://files.pythonhosted.org/packages/08/e3/950e513affdfe1c1864397b4f40d6ed06ec1b54f608e462c27f151dd72df/patsy-1.0.3.tar.gz patsy-1.0.3.tar.gz
tests https://files.pythonhosted.org/packages/83/d3/803453b36afefb7c2bb238361cd4ae6125a569b4db67cd9e79846ba2d68c/sympy-1.14.0.tar.gz sympy-1.14.0.tar.gz
tests https://files.pythonhosted.org/packages/e0/47/dd32fa426cc72114383ac549964eecb20ecfd886d1e5ccf5340b55b02f57/mpmath-1.3.0.tar.gz mpmath-1.3.0.tar.gz
tests https://files.pythonhosted.org/packages/9a/8e/82a0fe20a541c03148528be8cac2408564a6c9a0cc7e9171802bc1d26985/attrs-26.1.0.tar.gz attrs-26.1.0.tar.gz
tests https://files.pythonhosted.org/packages/52/b8/c63995bebbb9ac9c059350e0fb8c82c2420c85aeca7d34e40aecf3df9281/more_itertools-11.2.1.tar.gz more_itertools-11.2.1.tar.gz
tests https://files.pythonhosted.org/packages/31/6f/ae20c212a07aa2d156c787383d8088a5e045ee39628661edb190c97e1659/toolz-1.2.0.tar.gz toolz-1.2.0.tar.gz
tests https://files.pythonhosted.org/packages/0d/ea/b2a5bd54b28a324dae8211928b2d730b6547500342c7e6c6dea08bd0a485/tqdm-4.70.1.tar.gz tqdm-4.70.1.tar.gz
tests https://files.pythonhosted.org/packages/f6/cc/6253133b5bb138fc3306cebfbda2c520f545d36b5be2c7255cc528bb45d6/typing_extensions-4.16.0.tar.gz typing_extensions-4.16.0.tar.gz
tests https://files.pythonhosted.org/packages/d5/1d/537ab090f302b838943a1b56497dd53059b9a9b46a074936470173a2e207/joblib-1.6.0.tar.gz joblib-1.6.0.tar.gz
tests https://files.pythonhosted.org/packages/bf/21/f64d6b2dbea7bf3f8c38cdc786dcc6ef012ca3d173ad208c782c9a7bedf6/narwhals-2.27.1.tar.gz narwhals-2.27.1.tar.gz
tests https://files.pythonhosted.org/packages/f1/87/e7b9b39d218793f159d7425e264c0ac196da07f1decc333001502fac02fb/formulaic-1.2.2.tar.gz formulaic-1.2.2.tar.gz
tests https://files.pythonhosted.org/packages/28/5b/202a48a1ccdef721a95357fbe263c54ef87c18c4972df1ab5c22fe0f33d5/interface_meta-2.0.1.tar.gz interface_meta-2.0.1.tar.gz
tests https://files.pythonhosted.org/packages/4a/51/dbe28534ae12c852f61be91f039f343305fd1f34f1c66b8de75afae7a525/reportlab-5.0.1.tar.gz reportlab-5.0.1.tar.gz
tests https://files.pythonhosted.org/packages/9c/b0/f752d19e1e83ab8bd64aeccfde32ff086aee3ef08520f7340b69a8d0a4d2/wrapt-2.5.2.tar.gz wrapt-2.5.2.tar.gz
tests https://github.com/matplotlib/cycler/archive/refs/tags/v0.12.1.tar.gz cycler-0.12.1-tag.tar.gz
tests https://github.com/cloudpipe/cloudpickle/archive/refs/tags/v3.1.2.tar.gz cloudpickle-3.1.2-tag.tar.gz
tests https://github.com/joblib/threadpoolctl/archive/refs/tags/3.7.0.tar.gz threadpoolctl-3.7.0-tag.tar.gz
tests https://github.com/hukkin/tomli-w/archive/refs/tags/1.2.0.tar.gz tomli_w-1.2.0-tag.tar.gz
tests https://github.com/python-excel/xlrd/archive/refs/tags/2.0.2.tar.gz xlrd-2.0.2-tag.tar.gz
tests https://github.com/jmcnamara/XlsxWriter/archive/refs/tags/RELEASE_3.2.9.tar.gz xlsxwriter-3.2.9-tag.tar.gz
tests https://foss.heptapod.net/openpyxl/openpyxl/-/archive/3.1.5/openpyxl-3.1.5.tar.gz openpyxl-3.1.5-tag.tar.gz https://github.com/ClayGendron/wasi-python/releases/download/test-sources-2026-10-28/openpyxl-3.1.5-tag.tar.gz
tests https://foss.heptapod.net/openpyxl/et_xmlfile/-/archive/2.0.0/et_xmlfile-2.0.0.tar.gz et_xmlfile-2.0.0-tag.tar.gz https://github.com/ClayGendron/wasi-python/releases/download/test-sources-2026-10-28/et_xmlfile-2.0.0-tag.tar.gz
tests https://github.com/py-pdf/sample-files/archive/818dc013ad1f537198e9fcfae8a6b0dffe25ffa3.tar.gz pypdf-6.21.4-sample-files-tag.tar.gz
# pdfplumber's and pdfminer.six's release tags: their sdists hold the tests but not the PDF files the
# tests read
tests https://github.com/jsvine/pdfplumber/archive/refs/tags/v0.11.10.tar.gz pdfplumber-0.11.10-tag.tar.gz
tests https://github.com/pdfminer/pdfminer.six/archive/refs/tags/20260107.tar.gz pdfminer_six-20260107-tag.tar.gz
# The tests of the packages that draw through cairo: tinycss2's, cssselect2's and imageio's sdists,
# and imageio's test images at one commit, which its suite would clone with git. CairoSVG's own
# tests are in its sdist (cairosvg/test_api.py), and cairocffi's in its sdist too.
tests https://files.pythonhosted.org/packages/a3/ae/2ca4913e5c0f09781d75482874c3a95db9105462a92ddd303c7d285d3df2/tinycss2-1.5.1.tar.gz tinycss2-1.5.1.tar.gz
tests https://files.pythonhosted.org/packages/06/00/2456b6b664c7a770989cbe3c352aac4eb962c938486f03a2e1255ae963c6/cssselect2-0.10.1.tar.gz cssselect2-0.10.1.tar.gz
tests https://files.pythonhosted.org/packages/f3/cd/69e4ac55b6dafdd2b5f32075236841a3945dea7323d0232d80f28c37cea8/imageio-2.38.1.tar.gz imageio-2.38.1.tar.gz
tests https://github.com/imageio/test_images/archive/f676c96b1af7e04bb1eed1e4551e058eb2f14acd.tar.gz imageio-test-images-f676c96b-tag.tar.gz
# plotly's release tag: its sdist holds no tests
tests https://github.com/plotly/plotly.py/archive/refs/tags/v7.1.0.tar.gz plotly-7.1.0-tag.tar.gz
# pydantic's, annotated-types' and typing-inspection's sdists, which carry their tests;
# pydantic-core's come from its sdist, the source step 52 builds, above
tests https://files.pythonhosted.org/packages/b4/fc/1203d011145c98ddce3cd2f505bb54375ef8d43223053df6bfcf3c746f46/pydantic-2.14.3.tar.gz pydantic-2.14.3.tar.gz
tests https://files.pythonhosted.org/packages/5f/56/a8120250d128bed162cd73c76d45f6ef9991f3e068f62a8ee060afa3104a/annotated_types-0.8.0.tar.gz annotated_types-0.8.0.tar.gz
tests https://files.pythonhosted.org/packages/ff/50/0195198eb1d75bab716bb0a813abea4cc394bfa17a92a189f021a34859af/typing_inspection-0.4.5.tar.gz typing_inspection-0.4.5.tar.gz
# jsonschema's, referencing's and jsonschema-specifications' sdists, which carry their tests;
# rpds-py's come from its sdist, the source step 52 builds, above
tests https://files.pythonhosted.org/packages/22/f5/df4e9027acead3ecc63e50fe1e36aca1523e1719559c499951bb4b53188f/referencing-0.37.0.tar.gz referencing-0.37.0.tar.gz
tests https://files.pythonhosted.org/packages/19/74/a633ee74eb36c44aa6d1095e7cc5569bebf04342ee146178e2d36600708b/jsonschema_specifications-2025.9.1.tar.gz jsonschema_specifications-2025.9.1.tar.gz
tests https://files.pythonhosted.org/packages/b3/fc/e067678238fa451312d4c62bf6e6cf5ec56375422aee02f9cb5f909b3047/jsonschema-4.26.0.tar.gz jsonschema-4.26.0.tar.gz
# segno's and qrcode-artistic's sdists, which carry their tests
tests https://files.pythonhosted.org/packages/1c/2e/b396f750c53f570055bf5a9fc1ace09bed2dff013c73b7afec5702a581ba/segno-1.6.6.tar.gz segno-1.6.6.tar.gz
tests https://files.pythonhosted.org/packages/4f/cf/5fff014b4ba48c7e985343bc59827e134a11bae71227c15a47bee3b999aa/qrcode-artistic-3.0.2.tar.gz qrcode-artistic-3.0.2.tar.gz
# python-barcode's sdist, which carries its tests
tests https://files.pythonhosted.org/packages/0e/f2/4c0b07f100e1e184ba682021322c336bbba6aa7adfabd2616f70eff917d9/python_barcode-0.16.1.tar.gz python_barcode-0.16.1.tar.gz
# icalendar's sdist, which carries its tests
tests https://files.pythonhosted.org/packages/9d/2d/db155eaa6ffe65b370b9899a69ac67cd439a33a9e9610327cef1ffaac86e/icalendar-7.3.2.tar.gz icalendar-7.3.2.tar.gz

# Research inputs: the reference build the harness self-tests use
research https://github.com/brettcannon/cpython-wasi-build/releases/download/v3.14.7/python-3.14.7-wasi_sdk-24.zip python-3.14.7-wasi_sdk-24.zip

# shasum's lines go to a file, never through a pipe: sh has no pipefail, so a pipe would hide a
# mismatch. The file is shown whole, then its OK lines are counted.
mkdir -p "$HERE/build"
checked="$HERE/build/downloads-verified.txt"
cd "$D"
if shasum -a 256 --ignore-missing -c SHA256SUMS > "$checked" 2>&1; then
  cat "$checked"
else
  cat "$checked"
  # A present file that does not match is never fetched again on its own, since a poisoned cache
  # must be seen, not silently replaced: each one is named with the fix.
  while IFS= read -r line; do
    case "$line" in
      *": FAILED"*)
        name=${line%%: FAILED*}
        echo "ERROR: downloads/$name does not match its pin: delete downloads/$name and run again" >&2;;
    esac
  done < "$checked"
  echo "ERROR: a download does not match its pin in downloads/SHA256SUMS" >&2
  exit 1
fi
# Verified counts this run's pins; a file that is no pin of this run (the research input, say) and
# still verifies is named apart, so no count exceeds the pins.
VERIFIED=0 OTHER=0
while IFS= read -r line; do
  case "$line" in
    *": OK")
      case "$NAMES" in
        *" ${line%: OK} "*) VERIFIED=$((VERIFIED + 1));;
        *) OTHER=$((OTHER + 1));;
      esac;;
  esac
done < "$checked"
summary="downloads: $PINS pins, $FETCHED fetched, $VERIFIED verified"
case "$OTHER" in
  0) ;;
  1) summary="$summary; 1 other file in downloads/ verified too";;
  *) summary="$summary; $OTHER other files in downloads/ verified too";;
esac
echo "$summary"
# Every pin this run fetched or found must have verified: a name with no line in SHA256SUMS is
# skipped by --ignore-missing, so it is named here and fails the step.
# set -f: the names are split on spaces, never expanded as patterns.
UNPINNED=""
set -f
for name in $NAMES; do
  grep -Fqx "$name: OK" "$checked" || UNPINNED="$UNPINNED $name"
done
set +f
if [ -n "$UNPINNED" ]; then
  echo "ERROR: no pin in downloads/SHA256SUMS for:$UNPINNED" >&2
  exit 1
fi
