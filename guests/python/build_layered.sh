#!/usr/bin/env bash
# Non-invasive 28-step layered cache orchestrator for the Python guest build.
#
# Preserves scripts/ and scripts/steps/ untouched while splitting coarse C-library
# and matplotlib layers into 28 deterministic cacheable boundaries, archiving
# real build/ outputs, PKG-INFO metadata, and scipy-cimport .pxd side artifacts,
# and computing canonical SHA-256 cache keys over pinned inputs, patches, recipes,
# all scripts/ build drivers, and build invariants so cached rebuilds match clean
# scripts/build.sh runs byte-for-byte.
#
# Usage:
#   guests/python/build_layered.sh --list-steps
#   guests/python/build_layered.sh --cache-key <step|all> [--cache-dir <dir>]
#   guests/python/build_layered.sh --dry-run [--cache-dir <dir>] [STEP...]
#   guests/python/build_layered.sh [--cache-dir <dir>] [--verify-parity] [STEP...]

set -euo pipefail

REPO_ROOT="$(cd "$(dirname "${BASH_SOURCE[0]}")/../.." && pwd -P)"
export SOURCE_DATE_EPOCH=1767225600
export LC_ALL=C
export PYTHONHASHSEED=0
export CANONICAL_BUILD_ROOT="/wasi-python-build"

PYTHON_VERSION="$(sed -n 's/^PYTHON_VERSION=//p' "$REPO_ROOT/scripts/line.conf" | head -n 1)"
[ -n "$PYTHON_VERSION" ] || { echo "ERROR: cannot read PYTHON_VERSION from scripts/line.conf" >&2; exit 1; }

CACHE_DIR="${WASIVERSE_PYTHON_LAYER_CACHE:-$REPO_ROOT/build/python-layer-cache}"

# The same script runs on Linux and on macOS, whose /bin/bash is 3.2: no associative arrays, and
# each command that differs between the two is chosen here once.
# sha256sum on Linux, shasum on macOS. Both print "<digest>  <name>", so a key is the same on both.
if command -v sha256sum >/dev/null 2>&1; then
  SHA256=(sha256sum)
else
  SHA256=(shasum -a 256)
fi
# GNU tar writes a layer in name order with fixed times and owners. bsdtar on macOS has no --sort
# or --mtime; a layer is a cache that only tar -x reads back, so its order and times reach no
# artifact, and the cache key is computed from the inputs, never from an archive.
if tar --version 2>/dev/null | head -n 1 | grep -q 'GNU tar'; then
  TAR_LAYER_FLAGS=(--sort=name "--mtime=@${SOURCE_DATE_EPOCH}" --owner=0 --group=0 --numeric-owner)
else
  TAR_LAYER_FLAGS=(--uid 0 --gid 0 --numeric-owner)
fi
MODE="build"
TARGET_KEY_STEP=""
VERIFY_PARITY=0
SELECTED_STEPS=()

# 28 canonical step boundaries:
# - Base 22 build steps from scripts/steps/
# - 35_stdlib_libs split into 4 per-library layers (35a..35d, +3)
# - 37_plot_libs split into 3 per-library layers (37a..37c, +2)
# - 55_matplotlib split into 2 layers (55a_pillow_deps, 55b_matplotlib_ext, +1)
STEPS=(
  "10_tools"
  "20_cpython"
  "30_zlib"
  "35a_bzip2"
  "35b_xz"
  "35c_sqlite3"
  "35d_zstd"
  "36_xml_libs"
  "37a_freetype_harfbuzz_raqm"
  "37b_qhull"
  "37c_libjpeg"
  "38_openblas"
  "39_cairo_libs"
  "40_numpy"
  "50_pandas"
  "52_rust"
  "53_regex"
  "54_lxml"
  "55a_pillow_deps"
  "55b_matplotlib_ext"
  "56_cairocffi"
  "57_scipy"
  "58_sklearn"
  "59_statsmodels"
  "60_link"
  "70_zip"
  "80_snapshot"
  "90_artifacts"
)

usage() {
  cat <<'EOF'
Usage:
  guests/python/build_layered.sh --list-steps
  guests/python/build_layered.sh --cache-key <step|all> [--cache-dir <dir>]
  guests/python/build_layered.sh --dry-run [--cache-dir <dir>] [STEP...]
  guests/python/build_layered.sh [--cache-dir <dir>] [--verify-parity] [STEP...]
EOF
}

step_backing_script() {
  case "$1" in
    35a_bzip2|35b_xz|35c_sqlite3|35d_zstd) echo "scripts/steps/35_stdlib_libs.sh" ;;
    37a_freetype_harfbuzz_raqm|37b_qhull|37c_libjpeg) echo "scripts/steps/37_plot_libs.sh" ;;
    55a_pillow_deps|55b_matplotlib_ext) echo "scripts/steps/55_matplotlib.sh" ;;
    *) echo "scripts/steps/$1.sh" ;;
  esac
}

step_pin_prefixes() {
  case "$1" in
    10_tools) echo "wasi-sdk binaryen pkgconf wizer wasmtime cpython- cython- ninja- rustc- cargo- rust-std- rust-src-" ;;
    20_cpython) echo "Python-" ;;
    30_zlib) echo "zlib-" ;;
    35a_bzip2) echo "bzip2-" ;;
    35b_xz) echo "xz-" ;;
    35c_sqlite3) echo "sqlite-autoconf-" ;;
    35d_zstd) echo "zstd-" ;;
    36_xml_libs) echo "libxml2- libxslt-" ;;
    37a_freetype_harfbuzz_raqm) echo "freetype- harfbuzz- SheenBidi- libraqm-" ;;
    37b_qhull) echo "qhull-" ;;
    37c_libjpeg) echo "libjpeg-turbo-" ;;
    38_openblas) echo "OpenBLAS-" ;;
    39_cairo_libs) echo "pixman- cairo- libpng-" ;;
    40_numpy) echo "numpy-" ;;
    50_pandas) echo "pandas-" ;;
    52_rust) echo "pydantic_core- rpds_py- python_calamine- rust- cargo-" ;;
    53_regex) echo "regex-" ;;
    54_lxml) echo "lxml-" ;;
    55a_pillow_deps) echo "pillow- contourpy- kiwisolver-" ;;
    55b_matplotlib_ext) echo "matplotlib-" ;;
    56_cairocffi) echo "cairocffi- cffi-" ;;
    57_scipy) echo "scipy-" ;;
    58_sklearn) echo "scikit_learn-" ;;
    59_statsmodels) echo "statsmodels-" ;;
    60_link|70_zip|80_snapshot|90_artifacts) echo "ALL" ;;
    *) echo "" ;;
  esac
}

step_output_paths() {
  # Real relative paths under build/ emitted by scripts/steps/*.sh, including exact
  # sdist PKG-INFO metadata and scipy-cimport .pxd trees read by steps 58, 59, 60, and 70.
  case "$1" in
    10_tools) echo "tools" ;;
    20_cpython) echo "Python-${PYTHON_VERSION}" ;;
    30_zlib) echo "zlib-wasi zlib-build" ;;
    35a_bzip2) echo "stdlib-libs/lib/libbz2.a stdlib-libs/include/bzlib.h" ;;
    35b_xz) echo "stdlib-libs/lib/liblzma.a stdlib-libs/include/lzma.h stdlib-libs/include/lzma" ;;
    35c_sqlite3) echo "stdlib-libs/lib/libsqlite3.a stdlib-libs/include/sqlite3.h stdlib-libs/include/sqlite3ext.h" ;;
    35d_zstd) echo "stdlib-libs/lib/libzstd.a stdlib-libs/include/zstd.h stdlib-libs/include/zdict.h stdlib-libs/include/zstd_errors.h" ;;
    36_xml_libs) echo "xml-libs" ;;
    37a_freetype_harfbuzz_raqm) echo "plot-libs/lib/libfreetype.a plot-libs/lib/libharfbuzz.a plot-libs/lib/libSheenBidi.a plot-libs/lib/libraqm.a plot-libs/include plot-libs/lib/pkgconfig" ;;
    37b_qhull) echo "plot-libs/lib/libqhull_r.a plot-libs/lib/pkgconfig/qhull_r.pc plot-libs/include/libqhull_r" ;;
    37c_libjpeg) echo "plot-libs/lib/libjpeg.a plot-libs/include/jpeglib.h plot-libs/include/jconfig.h plot-libs/include/jmorecfg.h plot-libs/include/jerror.h" ;;
    38_openblas) echo "openblas-wasi" ;;
    39_cairo_libs) echo "cairo-libs" ;;
    40_numpy) echo "numpy-build numpy-install numpy-shims numpy-host numpy-2.5.4/PKG-INFO" ;;
    50_pandas) echo "pandas-build pandas-3.1.0/PKG-INFO" ;;
    52_rust) echo "rust pydantic_core-2.50.4/PKG-INFO rpds_py-2026.9.1/PKG-INFO python_calamine-0.10.0/PKG-INFO" ;;
    53_regex) echo "regex-install regex-2026.9.29/PKG-INFO" ;;
    54_lxml) echo "lxml-install lxml-6.1.3/PKG-INFO" ;;
    55a_pillow_deps) echo "plot-install plot-modules pillow-13.0.0/PKG-INFO kiwisolver-1.5.1/PKG-INFO contourpy-1.4.0/PKG-INFO" ;;
    55b_matplotlib_ext) echo "plot-install plot-modules matplotlib-3.11.2/PKG-INFO" ;;
    56_cairocffi) echo "cffi-modules cffi-host cffi-2.1.1/PKG-INFO cairocffi-1.7.1/PKG-INFO" ;;
    57_scipy) echo "scipy-build scipy-install scipy-modules scipy-shims scipy-cimport scipy-1.18.1/PKG-INFO scipy-1.18.1/scipy/linalg/__init__.pxd scipy-1.18.1/scipy/special/__init__.pxd scipy-1.18.1/scipy/special/cython_special.pxd" ;;
    58_sklearn) echo "sklearn-build sklearn-install sklearn-modules scipy-cimport scikit_learn-1.9.1/PKG-INFO" ;;
    59_statsmodels) echo "statsmodels-build statsmodels-install statsmodels-modules scipy-cimport statsmodels-0.15.0/PKG-INFO" ;;
    60_link) echo "out/python.wasm link" ;;
    70_zip) echo "out/python-stdlib.zip" ;;
    80_snapshot) echo "out/python-snapshot.wasm out/wizer-command.txt" ;;
    90_artifacts) echo "artifacts/python.wasm artifacts/python-stdlib.zip artifacts/python-snapshot.wasm artifacts/MANIFEST artifacts/SHA256SUMS artifacts/LICENSES" ;;
    *) echo "" ;;
  esac
}

is_valid_step() {
  local want="$1"
  local s
  for s in "${STEPS[@]}"; do
    if [ "$s" = "$want" ]; then
      return 0
    fi
  done
  return 1
}

compute_step_cache_key() {
  local step="$1"
  local parent_key="$2"
  local backing
  backing="$(step_backing_script "$step")"
  local prefixes
  prefixes="$(step_pin_prefixes "$step")"

  {
    printf 'step=%s\n' "$step"
    printf 'parent=%s\n' "$parent_key"
    printf 'SOURCE_DATE_EPOCH=%s\n' "$SOURCE_DATE_EPOCH"
    printf 'LC_ALL=%s\n' "$LC_ALL"
    printf 'PYTHONHASHSEED=%s\n' "$PYTHONHASHSEED"
    printf 'CANONICAL_BUILD_ROOT=%s\n' "$CANONICAL_BUILD_ROOT"
    printf 'backing=%s\n' "$backing"
    # Hash all build drivers, line.conf, wrappers, and step helpers so edits invalidate cleanly.
    (
      cd "$REPO_ROOT"
      find scripts -maxdepth 2 -type f ! -path '*/__pycache__/*' | LC_ALL=C sort | xargs "${SHA256[@]}"
    )
    if [ "$prefixes" = "ALL" ]; then
      "${SHA256[@]}" "$REPO_ROOT/downloads/SHA256SUMS"
    else
      local p
      for p in $prefixes; do
        grep -E "[[:space:]]$p" "$REPO_ROOT/downloads/SHA256SUMS" || true
      done | LC_ALL=C sort
    fi
    if [ -d "$REPO_ROOT/recipes" ]; then
      (cd "$REPO_ROOT" && find recipes -type f | LC_ALL=C sort | xargs "${SHA256[@]}")
    fi
    # The one source the link takes from the other programs' folder.
    (cd "$REPO_ROOT" && "${SHA256[@]}" guests/common/folders.c)
  } | "${SHA256[@]}" | awk '{print $1}'
}

stage_side_artifacts() {
  local step="$1"
  if [ "$step" = "57_scipy" ] && [ -f "$REPO_ROOT/scripts/stage_scipy_cimports.sh" ]; then
    sh "$REPO_ROOT/scripts/stage_scipy_cimports.sh" \
      "$REPO_ROOT/build/scipy-1.18.1" \
      "$REPO_ROOT/build/scipy-build" \
      "$REPO_ROOT/build/scipy-cimport"
  fi
}

pack_layer_archive() {
  local step="$1"
  local key="$2"
  local archive="$CACHE_DIR/${step}-${key}.tar.zst"
  local rels=()
  local missing=()
  local rel
  for rel in $(step_output_paths "$step"); do
    if [ -e "$REPO_ROOT/build/$rel" ]; then
      rels+=("$rel")
    else
      missing+=("$rel")
    fi
  done
  if [ "${#missing[@]}" -gt 0 ]; then
    echo "ERROR: step '$step' did not produce expected outputs: ${missing[*]}" >&2
    return 1
  fi
  mkdir -p "$CACHE_DIR"
  local tmp="${archive}.tmp.$$"
  tar "${TAR_LAYER_FLAGS[@]}" -C "$REPO_ROOT/build" -cf - "${rels[@]}" | zstd -q -T0 -3 -o "$tmp"
  mv -f "$tmp" "$archive"
}

restore_layer_archive() {
  local step="$1"
  local key="$2"
  local archive="$CACHE_DIR/${step}-${key}.tar.zst"
  if [ ! -f "$archive" ]; then
    return 1
  fi
  mkdir -p "$REPO_ROOT/build"
  zstd -q -dc "$archive" | tar -C "$REPO_ROOT/build" -xf -
  return 0
}

while [ "$#" -gt 0 ]; do
  case "$1" in
    --list-steps) MODE="list" ;;
    --dry-run) MODE="dry-run" ;;
    --verify-parity) VERIFY_PARITY=1 ;;
    --cache-key)
      [ "$#" -ge 2 ] || { echo "ERROR: --cache-key needs a step name or 'all'" >&2; exit 2; }
      MODE="cache-key"
      TARGET_KEY_STEP="$2"
      shift
      ;;
    --cache-dir)
      [ "$#" -ge 2 ] || { echo "ERROR: --cache-dir needs a directory path" >&2; exit 2; }
      CACHE_DIR="$2"
      shift
      ;;
    -h|--help)
      usage
      exit 0
      ;;
    -*)
      echo "ERROR: unknown option $1" >&2
      usage >&2
      exit 2
      ;;
    *)
      if ! is_valid_step "$1"; then
        echo "ERROR: unknown step '$1' (run --list-steps)" >&2
        exit 2
      fi
      SELECTED_STEPS+=("$1")
      ;;
  esac
  shift
done

if [ "$MODE" = "list" ]; then
  idx=1
  for step in "${STEPS[@]}"; do
    printf '%02d %-26s backing=%s outputs=%s\n' \
      "$idx" "$step" "$(step_backing_script "$step")" "$(step_output_paths "$step")"
    idx=$((idx + 1))
  done
  exit 0
fi

# Each step's key, at the step's own index in STEPS.
STEP_KEYS=()
prev_key="root"
for step in "${STEPS[@]}"; do
  k="$(compute_step_cache_key "$step" "$prev_key")"
  STEP_KEYS+=("$k")
  prev_key="$k"
done

step_key() {
  local i
  for i in "${!STEPS[@]}"; do
    if [ "${STEPS[$i]}" = "$1" ]; then
      echo "${STEP_KEYS[$i]}"
      return 0
    fi
  done
  return 1
}

if [ "$MODE" = "cache-key" ]; then
  if [ "$TARGET_KEY_STEP" = "all" ]; then
    for step in "${STEPS[@]}"; do
      printf '%-26s %s\n' "$step" "$(step_key "$step")"
    done
    exit 0
  fi
  if ! is_valid_step "$TARGET_KEY_STEP"; then
    echo "ERROR: unknown step '$TARGET_KEY_STEP'" >&2
    exit 2
  fi
  step_key "$TARGET_KEY_STEP"
  exit 0
fi

if [ "${#SELECTED_STEPS[@]}" -eq 0 ]; then
  SELECTED_STEPS=("${STEPS[@]}")
fi

# The backing scripts already run, as " <script> <script> ", and the steps a cache hit restored, as
# " <script>:<step> " pairs, so a split group's sibling layers can be laid back over its script.
EXECUTED_BACKING=" "
RESTORED_IN_GROUP=" "
for step in "${SELECTED_STEPS[@]}"; do
  key="$(step_key "$step")"
  archive="$CACHE_DIR/${step}-${key}.tar.zst"
  backing="$(step_backing_script "$step")"
  if [ "$MODE" = "dry-run" ]; then
    state="MISS"
    [ -f "$archive" ] && state="HIT"
    printf '%-4s %-26s key=%s backing=%s\n' "$state" "$step" "${key:0:16}" "$backing"
    continue
  fi
  if restore_layer_archive "$step" "$key"; then
    printf 'CACHE HIT  %-26s (%s)\n' "$step" "${key:0:16}"
    RESTORED_IN_GROUP="$RESTORED_IN_GROUP$backing:$step "
    continue
  fi
  printf 'CACHE MISS %-26s -> %s\n' "$step" "$backing"
  case "$EXECUTED_BACKING" in
    *" $backing "*) ;;
    *)
      # Handed to sh, as scripts/build.sh hands each step: some are not executable in the tree.
      sh "$REPO_ROOT/$backing"
      EXECUTED_BACKING="$EXECUTED_BACKING$backing "
      # Re-overlay any sibling layers in the same split group that hit cache earlier
      # so the backing script's clean-prefix removal never discards cached siblings.
      for pair in $RESTORED_IN_GROUP; do
        case "$pair" in
          "$backing:"*)
            restored="${pair#"$backing:"}"
            restore_layer_archive "$restored" "$(step_key "$restored")"
            ;;
        esac
      done
      ;;
  esac
  stage_side_artifacts "$step"
  pack_layer_archive "$step" "$key"
done

if [ "$VERIFY_PARITY" -eq 1 ] && [ "$MODE" = "build" ]; then
  for art in python.wasm python-stdlib.zip python-snapshot.wasm; do
    if [ ! -f "$REPO_ROOT/build/artifacts/$art" ]; then
      echo "ERROR: missing expected artifact build/artifacts/$art for parity check" >&2
      exit 1
    fi
  done
  "${SHA256[@]}" "$REPO_ROOT/build/artifacts/python.wasm" \
    "$REPO_ROOT/build/artifacts/python-stdlib.zip" \
    "$REPO_ROOT/build/artifacts/python-snapshot.wasm"
fi
