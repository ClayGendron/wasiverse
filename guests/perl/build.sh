#!/usr/bin/env bash
# Reproducibly build perl.wasm, perl-reactor.wasm, and perl-lib.zip (Perl 5.42.3 + XS/pure CPAN + Host::Door).
set -euo pipefail

export SOURCE_DATE_EPOCH=1767225600
export LC_ALL=C
export TZ=UTC
export ZERO_AR_DATE=1

REPO_ROOT="$(cd "$(dirname "$0")/../.." && pwd)"
PERL_ROOT="$REPO_ROOT/guests/perl"
RECIPES="$PERL_ROOT/recipes"
DOWNLOADS="$REPO_ROOT/downloads"
SDK="$REPO_ROOT/build/tools/wasi-sdk"
SYSROOT="$SDK/share/wasi-sysroot"
WASM_OPT="$REPO_ROOT/build/tools/binaryen/bin/wasm-opt"
OUT_DIR="$REPO_ROOT/build/guests"
NATIVE_BASE="$OUT_DIR/perl-native"
PERL_TARBALL="$DOWNLOADS/perl-5.42.3.tar.xz"
JOBS="${WASIVERSE_PERL_JOBS:-2}"
mkdir -p "$OUT_DIR"

chmod +x "$RECIPES/wasi-cc" "$PERL_ROOT/lib_index.sh"

# 1. Build host native perl 5.42.3 once (miniperl + generate_uudmap + installed perl)
if [ ! -x "$NATIVE_BASE/install/bin/perl" ] || [ ! -x "$NATIVE_BASE/src/miniperl" ]; then
  rm -rf "$NATIVE_BASE"
  mkdir -p "$NATIVE_BASE/src" "$NATIVE_BASE/install"
  tar -C "$NATIVE_BASE/src" --strip-components=1 -xf "$PERL_TARBALL"
  (
    cd "$NATIVE_BASE/src"
    sh ./Configure -des -Dprefix="$NATIVE_BASE/install" -Dman1dir=none -Dman3dir=none >/dev/null
    make -j"$JOBS" >/dev/null
    make install >/dev/null
  )
fi

WASM_OPT_FEATURES=(
  --enable-mutable-globals
  --enable-nontrapping-float-to-int
  --enable-bulk-memory
  --enable-bulk-memory-opt
  --enable-sign-ext
  --enable-exception-handling
  --enable-reference-types
  --enable-multivalue
  --enable-extended-const
  --enable-call-indirect-overlong
  --enable-simd
)

build_one() {
  local workdir="$1"
  rm -rf "$workdir"
  local src="$workdir/target"
  local stubs="$workdir/stubs"
  local stage="$workdir/stage"
  local art="$workdir/art"
  local index="$workdir/index"
  local link="$workdir/link"
  mkdir -p "$src" "$stubs" "$stage" "$art" "$index" "$link" "$workdir/host-tools"

  export WASIVERSE_PERL_STUBS="$stubs"
  export WASIVERSE_PERL_WORKDIR="$workdir"

  # Build support stubs and fd-table archive
  "$RECIPES/wasi-cc" -O2 -Wall -Wextra -Werror -c "$RECIPES/wasi-stubs.c" -o "$stubs/wasi-stubs.o"
  # The working-directory step every guest takes: the function, linked into both modules, and its
  # constructor, linked into perl.wasm alone (the reactor calls the function at its run entry).
  "$RECIPES/wasi-cc" -O2 -Wall -Wextra -Werror "-ffile-prefix-map=$REPO_ROOT/guests/common=/wasiverse-common" \
    -c "$REPO_ROOT/guests/common/start_dir.c" -o "$stubs/start_dir.o"
  "$RECIPES/wasi-cc" -O2 -Wall -Wextra -Werror "-ffile-prefix-map=$REPO_ROOT/guests/common=/wasiverse-common" \
    -DWASIVERSE_START_DIR_CONSTRUCTOR -c "$REPO_ROOT/guests/common/start_dir.c" -o "$stubs/start_dir_ctor.o"
  "$RECIPES/wasi-cc" -O2 -Wall -Wextra -Werror -c "$RECIPES/wasi-posix-stubs.c" -o "$stubs/wasi-posix-stubs.o"
  "$RECIPES/wasi-cc" -O2 -msimd128 -Wall -Wextra -Werror -c "$RECIPES/wasi-memchr.c" -o "$stubs/wasi-memchr.o"
  "$RECIPES/wasi-cc" -O2 -Wall -Wextra -Werror -c "$RECIPES/wasi-fd-table.c" -o "$stubs/wasi-fd-table.o"
  "$RECIPES/wasi-cc" -O2 -Wall -Wextra -Werror -c "$RECIPES/wasi-lib-index-empty.c" -o "$stubs/wasi-lib-index-empty.o"
  "$RECIPES/wasi-cc" -O2 -Wall -Wextra -Werror "-ffile-prefix-map=$REPO_ROOT/guests/common=/wasiverse-common" \
    -c "$REPO_ROOT/guests/common/folders.c" -o "$stubs/folders.o"
  "$SDK/bin/llvm-ar" rcD "$stubs/libwasi-perl-fd-table.a" "$stubs/wasi-fd-table.o" "$stubs/folders.o" \
    "$stubs/wasi-lib-index-empty.o"

  # Unpack Perl 5.42.3 and XS CPAN distributions
  tar -C "$src" --strip-components=1 -xf "$PERL_TARBALL"
  python3 -I "$REPO_ROOT/guests/verify_patches.py" --tree perl "$src"
  while read -r tball folder; do
    [ -z "${tball:-}" ] && continue
    case "$tball" in \#*) continue ;; esac
    mkdir -p "$src/cpan/$folder"
    tar -C "$src/cpan/$folder" --strip-components=1 -xf "$DOWNLOADS/$tball"
  done <"$RECIPES/cpan-xs"

  (
    cd "$src"
    # Two of the recipe's settings name a Linux host's facts, and macOS differs in both. Makefile.SH
    # writes Makefile and then removes the first makefile, named makefile: on a file system that
    # ignores case, as macOS's does by default, that removes Makefile too, so there the first
    # makefile is GNUmakefile, as Perl's own macOS hints name it. And ln is /usr/bin/ln on Linux and
    # /bin/ln on macOS, so where the first is absent ln is found on PATH. Both reach only
    # Config_heavy.pl, where they are set back to the recipe's values below, so the library is the
    # same from every host.
    local first_makefile=makefile lns='/usr/bin/ln -s'
    : >"$src/.case-probe"
    if [ -e "$src/.CASE-PROBE" ]; then
      first_makefile=GNUmakefile
    fi
    rm -f "$src/.case-probe"
    [ -x /usr/bin/ln ] || lns='ln -s'
    sed -e "s|^firstmakefile='makefile'\$|firstmakefile='$first_makefile'|" \
        -e "s|^lns='/usr/bin/ln -s'\$|lns='$lns'|" \
        -e "s|@ROOT@|$PERL_ROOT|g" \
        -e "s|@BUILD@|$workdir|g" \
        -e "s|@SDK@|$SDK|g" \
        -e "s|@SYSROOT@|$SYSROOT|g" \
        -e "s|@NATIVE@|$NATIVE_BASE/src|g" \
        -e "s|@NATIVEPERL@|$NATIVE_BASE/install/bin/perl|g" \
        "$RECIPES/config.sh" >config.sh
    sh ./Configure -S >/dev/null

    # Compile sandbox refusals and canonical Host::Door XS bridge against configured Perl headers
    # shellcheck disable=SC2046
    $(sh cflags "optimize='-O2'" sandbox_refusals.o) -Werror -Wno-c++-keyword -I"$src" \
      "$RECIPES/sandbox-refusals.c" -o "$stubs/sandbox-refusals.o"
    "$SDK/bin/llvm-ar" rcD "$stubs/libwasi-perl-refusals.a" "$stubs/sandbox-refusals.o"

    # shellcheck disable=SC2046
    $(sh cflags "optimize='-O2'" wasiverse_host_door.o) -Werror -Wno-c++-keyword -I"$src" \
      "$RECIPES/wasiverse-host-door.c" -o "$stubs/wasiverse-host-door.o"
    "$SDK/bin/llvm-ar" rcD "$stubs/libwasi-perl-host-door.a" "$stubs/wasiverse-host-door.o"

    make generate_uudmap.o >/dev/null
    cp "$NATIVE_BASE/src/generate_uudmap" "$workdir/host-tools/generate_uudmap"
    make -j"$JOBS" uni.data >/dev/null
    make -j"$JOBS" perl utils/Makefile >/dev/null
    make -C utils PERL=../miniperl REALPERL=../miniperl >/dev/null
    make -j"$JOBS" >/dev/null

    # Compile reactor entrypoint
    # shellcheck disable=SC2046
    $(sh cflags "optimize='-O2'" perlmain.o) -Werror -Wno-c++-keyword -I"$src" \
      -fmacro-prefix-map="$src/=" -fmacro-prefix-map="$RECIPES/=" \
      "$RECIPES/wasi-reactor.c" -o "$stubs/wasi-reactor.o"

    # Stage Perl stdlib + pure-Perl CPAN + Host/Door.pm
    ./miniperl installperl --destdir="$stage" >/dev/null
    mkdir -p "$art/lib/perl5" "$art/dev"
    cp -R "$stage/usr/local/lib/perl5/5.42" "$art/lib/perl5/5.42"
    local lib="$art/lib/perl5/5.42"
    while read -r tball; do
      [ -z "${tball:-}" ] && continue
      case "$tball" in \#*) continue ;; esac
      local ptmp="$workdir/pure-$(basename "$tball")"
      mkdir -p "$ptmp"
      tar -C "$ptmp" --strip-components=1 -xf "$DOWNLOADS/$tball"
      (
        cd "$ptmp/lib"
        find . -type f | sed 's|^\./||' | while read -r f; do
          mkdir -p "$lib/$(dirname "$f")"
          # Perl installs its own copy of a module read-only, and only -f replaces that.
          cp -f "$f" "$lib/$f"
          chmod 0444 "$lib/$f"
        done
      )
    done <"$RECIPES/cpan-pure"

    mkdir -p "$lib/Host"
    cat >"$lib/Host/Door.pm" <<'EOF'
package Host::Door;
use strict;
use warnings;
our $VERSION = '0.1.0';
1;
EOF
    chmod 0444 "$lib/Host/Door.pm"
    # The host's tools by name, over the door (recipes/Host/Tools.pm).
    cp "$RECIPES/Host/Tools.pm" "$lib/Host/Tools.pm"
    chmod 0444 "$lib/Host/Tools.pm"

    find "$lib" \( -name pod -o -name CORE \) -type d -prune -exec rm -rf {} +
    find "$lib" -type f \( -name '*.pod' -o -name '*.a' -o -name '.packlist' -o -name '*.bs' \
      -o -name 'extralibs.ld' -o -name 'extralibs.all' -o -name '*.h' -o -name '*.e2x' \) -delete
    rm -f "$lib/ExtUtils/xsubpp" "$lib/ExtUtils/typemap"
    find "$lib" -depth -type d -empty -delete

    # Normalize build checkout paths inside Config.pm and Config_heavy.pl for deterministic bytes
    uv run --no-sync python -c "
from pathlib import Path
for rel in ('wasm32-wasi/Config.pm', 'wasm32-wasi/Config_heavy.pl'):
    p = Path('$lib') / rel
    txt = p.read_text(encoding='utf-8')
    for old, new in [('$workdir', '/perl-build'), ('$NATIVE_BASE', '/perl-native'), ('$REPO_ROOT', '/wasiverse'),
                     (\"firstmakefile='GNUmakefile'\", \"firstmakefile='makefile'\"),
                     (\"lns='ln -s'\", \"lns='/usr/bin/ln -s'\")]:
        txt = txt.replace(old, new)
    p.chmod(0o644)
    p.write_text(txt, encoding='utf-8')
    p.chmod(0o444)
"
    : >"$art/dev/null"

    # Build library index object and relink both reactor and command modules
    sh "$PERL_ROOT/lib_index.sh" "$art/lib/perl5" "$index/lib-index.c"
    "$RECIPES/wasi-cc" -O2 -Wall -Wextra -Werror -c "$index/lib-index.c" -o "$index/lib-index.o"

    local libs cldflags wraps
    libs=$(sed -n "s/^libs='\(.*\)'\$/\1/p" "$src/config.sh")
    cldflags=$(sed -n 's/^CLDFLAGS = //p' "$src/Makefile")
    wraps='-Wl,--wrap=Perl_newSVpvn_share,--wrap=Perl_boot_core_PerlIO,--wrap=Perl_boot_core_UNIVERSAL,--wrap=Perl_boot_core_builtin,--wrap=Perl_boot_core_mro,--wrap=Perl_newXS,--wrap=__wasi_clock_time_get'

    rm -f perl
    make perl "perlmain_objs=$stubs/wasi-reactor.o" "libs=$index/lib-index.o $stubs/start_dir.o $libs" \
      "CLDFLAGS=$cldflags -mexec-model=reactor -nostartfiles $wraps" >/dev/null
    cp perl "$link/perl-reactor.wasm"

    rm -f perl
    make perl "libs=$index/lib-index.o $stubs/start_dir.o $stubs/start_dir_ctor.o $libs" >/dev/null
    cp perl "$link/perl.wasm"

    for module in perl.wasm perl-reactor.wasm; do
      BINARYEN_CORES="$JOBS" "$WASM_OPT" -O3 "${WASM_OPT_FEATURES[@]}" \
        "$link/$module" -o "$workdir/$module"
    done

    # Package deterministic perl-lib.zip (lib/perl5/5.42 + dev/null)
    uv run --no-sync python -c "
import zipfile
from pathlib import Path
art = Path('$art')
with zipfile.ZipFile('$workdir/perl-lib.zip', 'w', compression=zipfile.ZIP_DEFLATED, compresslevel=9) as zf:
    for p in sorted(art.rglob('*')):
        if not p.is_file():
            continue
        rel = p.relative_to(art).as_posix()
        zi = zipfile.ZipInfo(rel, date_time=(2026, 1, 1, 0, 0, 0))
        zi.external_attr = 0o444 << 16
        zf.writestr(zi, p.read_bytes())
"
  )
}

build_one "$OUT_DIR/perl-a"
build_one "$OUT_DIR/perl-b"

for artifact in perl.wasm perl-reactor.wasm perl-lib.zip; do
  cmp "$OUT_DIR/perl-a/$artifact" "$OUT_DIR/perl-b/$artifact" || {
    echo "REPRODUCIBILITY FAILURE: perl-a/$artifact != perl-b/$artifact" >&2
    exit 1
  }
  cp "$OUT_DIR/perl-a/$artifact" "$OUT_DIR/$artifact"
done
rm -rf "$OUT_DIR/perl-a" "$OUT_DIR/perl-b"

"$REPO_ROOT/target/release/guest_tool" inspect "$OUT_DIR/perl.wasm" true
"$REPO_ROOT/target/release/guest_tool" inspect "$OUT_DIR/perl-reactor.wasm" true
"$REPO_ROOT/target/release/guest_tool" zstd19 "$OUT_DIR/perl.wasm" "$OUT_DIR/perl.wasm.zst"
"$REPO_ROOT/target/release/guest_tool" zstd19 "$OUT_DIR/perl-reactor.wasm" "$OUT_DIR/perl-reactor.wasm.zst"
uv run --no-sync python "$REPO_ROOT/guests/common/pack_notices.py" perl "$OUT_DIR/perl-notices.zip" \
  --perl-cpan "$DOWNLOADS" "$RECIPES/cpan-xs" "$RECIPES/cpan-pure"
echo "perl: reproducible build (command + reactor + lib.zip), validate_imports(true), zstd-19, and notices OK."
