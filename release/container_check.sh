#!/bin/sh
# Runs one row's packed files inside a container: the bare binary, the command from the archive,
# the wheel installed with the container's Python, and the npm packages under Node and Bun. Then
# the archive's command, the wheel and the npm package under Node each download python and awk
# and run each once, precompiled, with release/run_release_programs.py.
#
#     sh release/container_check.sh <packed folder> <npm folder> <tools folder> <release files>
#
# <packed folder> holds the row's packed files and PACKED_SHA256SUMS; <npm folder> is the row's
# folder under crates/wasiverse-node/npm (linux-x86_64, ...); <tools folder> holds node/,
# bun/ and python/, each unpacked from an archive pinned in guests/SHA256SUMS and verified before
# the container started. <release files> is the folder of the release's own files, or `catalog`
# for the release the command's catalog names. Nothing else is fetched here: pip installs from
# the wheel file alone, and the npm packages are unpacked where Node looks for them. POSIX sh.
set -eu

here="$(cd "$(dirname "$0")" && pwd)"
packed="$1"
folder="$2"
tools="$3"
release="$4"
# Both folders are made whole paths: the addon is loaded from another directory further down,
# where a path from the starting directory would name nothing.
case "$packed" in /*) ;; *) packed="$PWD/$packed" ;; esac
case "$tools" in /*) ;; *) tools="$PWD/$tools" ;; esac
work="$(mktemp -d)"
trap 'rm -rf "$work"' EXIT

fail() {
  echo "FAIL: $*" >&2
  exit 1
}

(cd "$packed" && sha256sum -c PACKED_SHA256SUMS) >/dev/null || fail "PACKED_SHA256SUMS does not match"

bare=""
archive=""
for f in "$packed"/wasiverse-*; do
  case "$f" in
    *.tar.gz) archive="$f" ;;
    *.whl | *.node | *.tgz | *.zip) ;;
    *) bare="$f" ;;
  esac
done
[ -n "$bare" ] || fail "no bare binary in $packed"
[ -n "$archive" ] || fail "no archive in $packed"

# The artifact actions keep no file modes and the mount is read-only, so a copy is made runnable.
cp "$bare" "$work/wasiverse"
chmod 755 "$work/wasiverse"
want="$("$work/wasiverse" --version)" || fail "the bare binary did not run"
echo "bare binary: $want"

mkdir "$work/archive"
tar -xzf "$archive" -C "$work/archive"
got="$("$work/archive/wasiverse" --version)" || fail "the archive's command did not run"
[ "$got" = "$want" ] || fail "the archive's command says '$got', the bare binary '$want'"
echo "archive: $got"

for wheel in "$packed"/*.whl; do
  [ -f "$wheel" ] || continue
  "$tools/python/bin/python3" -m venv "$work/venv"
  "$work/venv/bin/python" -m pip install --quiet --no-index --no-deps "$wheel"
  got="$("$work/venv/bin/wasiverse" --version)" || fail "the wheel's command did not run"
  [ "$got" = "$want" ] || fail "the wheel's command says '$got', the bare binary '$want'"
  # The package loads its compiled library at the first call that needs it, so one is made: a
  # library linked for another C library imports here and fails only then.
  "$work/venv/bin/python" -c 'import wasiverse; wasiverse.stats(); print("wheel: import wasiverse", wasiverse.__version__)' \
    || fail "the wheel's library did not load"
done

modules="$work/project/node_modules"
mkdir -p "$modules/wasiverse" "$modules/@wasiverse/native-$folder"
tar -xzf "$packed"/wasiverse-[0-9]*.tgz -C "$modules/wasiverse" --strip-components=1
tar -xzf "$packed"/wasiverse-native-"$folder"-*.tgz -C "$modules/@wasiverse/native-$folder" \
  --strip-components=1
cli="$modules/wasiverse/bin/wasiverse.cjs"
got="$("$tools/node/bin/node" "$cli" --version)" || fail "the npm command did not run under Node"
[ "$got" = "$want" ] || fail "the npm command under Node says '$got', the bare binary '$want'"
echo "npm under Node: $got"
(cd "$work/project" && "$tools/node/bin/node" -e \
  'const s = require("wasiverse").stats(); if (typeof s !== "object") process.exit(1)') \
  || fail "the addon did not load under Node"
got="$("$tools/bun/bun" --bun "$cli" --version)" || fail "the npm command did not run under Bun"
[ "$got" = "$want" ] || fail "the npm command under Bun says '$got', the bare binary '$want'"
echo "npm under Bun: $got"
(cd "$work/project" && "$tools/bun/bun" --bun -e \
  'const s = require("wasiverse").stats(); if (typeof s !== "object") process.exit(1)') \
  || fail "the addon did not load under Bun"
echo "ok: every packed copy of the command runs here and gives one version line"

case "$release" in
  catalog) set -- --catalog-release ;;
  /*) set -- --from "$release" ;;
  *) set -- --from "$PWD/$release" ;;
esac
"$tools/python/bin/python3" -I "$here/run_release_programs.py" --work "$work/programs" "$@" \
  --command "$work/archive/wasiverse" --python "$work/venv/bin/python" \
  --node-project "$work/project" --node "$tools/node/bin/node" \
  || fail "a way of installing wasiverse did not run python and awk precompiled"
echo "ok: the archive's command, the wheel and the npm package run python and awk precompiled"
