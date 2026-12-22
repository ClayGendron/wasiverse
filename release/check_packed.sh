#!/usr/bin/env bash
# Install one platform's packed files as a user would, and run them.
#
#     bash release/check_packed.sh <platform> <folder of the release's files>
#
# It reads dist/packed/<platform> and dist/npm-root, from release/pack_host.sh. The archive's
# command, the wheel, and the npm package under Node and Bun must give one version line. Each then
# takes python and awk from the folder, which holds the programs and this platform's compiled files
# by their release names, and runs both without compiling anything.
# shellcheck source=release/host_common.sh
. "$(dirname "${BASH_SOURCE[0]}")/host_common.sh"

files="${2:-}"
[ -d "$files" ] || fail "name the folder of the release's files"
packed="$PWD/dist/packed/$platform"
work="$PWD/build/check-packed"
rm -rf "$work"
mkdir -p "$work/archive" "$work/project" "$work/no-files"
(cd "$packed" && sha256sum -c PACKED_SHA256SUMS)
(cd dist/npm-root && sha256sum -c ROOT_SHA256SUMS)

row="$(py release/archives.py names "$version" | tr -d '\r' | awk -F '\t' -v t="$target" '$1 == t')"
archive="$packed/$(printf '%s' "$row" | cut -f2)"
binary="$packed/$(printf '%s' "$row" | cut -f3)"
# A file that came through an upload has lost its mode.
chmod 755 "$binary"
want="$("$binary" --version)"
same() { [ "$2" = "$want" ] || fail "$1 says '$2', and the bare binary '$want'"; }
echo "the bare binary: $want"

case "$archive" in
  *.zip) py -m zipfile -e "$archive" "$work/archive" ;;
  *) tar -xzf "$archive" -C "$work/archive" ;;
esac
command="$work/archive/wasiverse$exe"
# Python's zipfile keeps no modes.
chmod 755 "$command"
same "the archive's command" "$("$command" --version)"

uv venv --quiet "$work/venv"
uv pip install --quiet --python "$work/venv" --no-deps --no-index "$packed"/*.whl
bin="$work/venv/bin"
[ -z "$exe" ] || bin="$work/venv/Scripts"
same "the wheel's command" "$("$bin/wasiverse$exe" --version)"
# Importing the package does not load its library. Asking for the counts does.
"$bin/python$exe" -c 'import wasiverse; wasiverse.stats()'

# The root and this platform's package, from their packed files. The other platforms' packages are
# optional and left out.
npm="$packed/wasiverse-native-$platform-$version.tgz"
(
  cd "$work/project"
  npm init -y >/dev/null
  npm install --no-audit --no-fund --omit=optional "$PWD/../../../dist/npm-root/wasiverse-$version.tgz" "$npm"
)
same "the npm command under Node" "$(cd "$work/project" && npx --no-install wasiverse --version)"
bun="$(py release/platforms.py bun "$platform" | tr -d '\r')"
if [ -n "$bun" ]; then
  py release/release_pins.py fetch "$bun" --out "$work/bun"
  py -m zipfile -e "$work/bun/$bun" "$work/bun"
  found=("$work"/bun/bun-*/bun"$exe")
  chmod 755 "${found[0]}"
  same "the npm command under Bun" "$(cd "$work/project" && "${found[0]}" x --bun wasiverse --version)"
fi

# What a user installs is built without the switches the tests have. Every name they add holds one
# word, which none of the three binaries may hold, and each way in refuses them.
py release/no_test_feature.py "$binary" "$packed"/*.whl "$npm"
status=0
"$command" download python --allow-test-catalog-modules --from "$work/no-files" \
  --store "$work/no-store" > /dev/null 2> "$work/refused.txt" || status=$?
[ "$status" = 2 ] || fail "the packed command took a switch of the tests ($status)"
grep -F "unknown option '--allow-test-catalog-modules' for download" "$work/refused.txt"
"$bin/python$exe" -c 'from wasiverse import _native; assert not hasattr(_native, "native_download_test_catalog_modules")'
refused="$(cd "$work/project" && node -e 'try { require("wasiverse")[Symbol.for("wasiverse.testCatalog")] = "x"; } catch (e) { console.log(e.message); }')"
case "$refused" in
  *"has no test switches"*) ;;
  *) fail "the packed npm package took a test catalog: '$refused'" ;;
esac

# Windows takes a cache only where no other user may write, which holds in the user's own temporary
# folder and may not in this one.
runs="$(py -c 'import tempfile; print(tempfile.mkdtemp())' | tr -d '\r')"
py release/run_release_programs.py --work "$runs" --from "$files" \
  --command "$command" --python "$bin/python$exe" --node-project "$work/project"
[ -z "$exe" ] || py release/check_broken_pipe.py "$binary"
