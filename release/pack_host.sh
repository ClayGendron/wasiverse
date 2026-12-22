#!/usr/bin/env bash
# Pack one platform's archive, bare binary, npm package, and wheel around one command.
#
#     bash release/pack_host.sh <platform> [<command>]
#
# It reads dist/built/<platform>, from release/build_host.sh, and writes dist/packed/<platform>
# with PACKED_SHA256SUMS. <command> is the signed one where a platform's is signed, and the built
# one is used without it. The root npm package, the same on every platform, goes to dist/npm-root.
# shellcheck source=release/host_common.sh
. "$(dirname "${BASH_SOURCE[0]}")/host_common.sh"

built="dist/built/$platform"
out="dist/packed/$platform"
(cd "$built" && sha256sum -c BUILD_SHA256SUMS)
command="${2:-$built/wasiverse$exe}"
[ -f "$command" ] || fail "there is no command at $command"
row="$(py release/archives.py names "$version" | tr -d '\r' | awk -F '\t' -v t="$target" '$1 == t')"
[ -n "$row" ] || fail "release/archives.py has no row for $target"
archive="$out/$(printf '%s' "$row" | cut -f2)"
binary="$out/$(printf '%s' "$row" | cut -f3)"
rm -rf "$out" dist/npm-root "build/npm/$platform"
mkdir -p "$out" dist/npm-root "build/npm/$platform/bin"

cp "$command" "$binary"
chmod 755 "$binary"
py release/archives.py pack --version "$version" --target "$target" --binary "$binary" \
  --license LICENSE --readme crates/wasiverse/README.md --notices "$built/notices-command.md" --out "$out"
cp "$built/wasiverse.node" "$out/wasiverse-node-$version-$target.node"

stage="build/npm/$platform"
cp -R "crates/wasiverse-node/npm/$platform/." "$stage/"
cp "$built/wasiverse.node" "$stage/wasiverse.node"
cp "$binary" "$stage/bin/wasiverse$exe"
chmod 755 "$stage/bin/wasiverse$exe"
cp "$built/notices-npm.md" "$stage/THIRD-PARTY-NOTICES.md"
npm pack "./$stage" --pack-destination "$out" --silent
npm="$out/wasiverse-native-$platform-$version.tgz"
[ -f "$npm" ] || fail "npm pack did not write $npm"

plain=("$built"/wasiverse-*.whl)
[ "${#plain[@]}" -eq 1 ] || fail "expected one wheel, found ${#plain[@]}"
py release/pack_wheel.py "${plain[0]}" "$binary" --out "$out"
wheel="$out/$(basename "${plain[0]}")"

# Every packed copy of the command is the bare binary's bytes, and the wheel's own list says so.
py release/archives.py same --target "$target" --binary "$binary" --archive "$archive" --npm "$npm" --wheel "$wheel"
write_sums "$out" PACKED_SHA256SUMS

# The set is read from the tree's package files, and its last line names the root's own file.
root_file="$(py release/npm_release.py set --root crates/wasiverse-node | tail -n 1 | cut -f2 | tr -d '\r')"
npm pack ./crates/wasiverse-node --pack-destination dist/npm-root --silent
[ -f "dist/npm-root/$root_file" ] || fail "npm pack did not write $root_file"
write_sums dist/npm-root ROOT_SHA256SUMS
