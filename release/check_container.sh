#!/usr/bin/env bash
# Run one Linux platform's packed files on the oldest glibc they are made for.
#
#     bash release/check_container.sh <platform> <folder of the release's files>
#
# The container is AlmaLinux 8, whose glibc is that one. It is given Node, Bun, and Python, each
# pinned by its SHA-256 as the image is by its digest, and it fetches nothing itself.
# shellcheck source=release/host_common.sh
. "$(dirname "${BASH_SOURCE[0]}")/host_common.sh"

files="${2:-}"
[ -d "$files" ] || fail "name the folder of the release's files"
check="build/check-container"
rm -rf "$check"
mkdir -p "$check/packed" "$check/files" "$check/tools/node" "$check/tools/bun" "$check/tools/python"
cp dist/packed/"$platform"/* dist/npm-root/*.tgz "$check/packed/"
cp "$files"/* "$check/files/"

arch="${target%%-*}"
node_arch=x64
[ "$arch" = x86_64 ] || node_arch=arm64
node="node-v22.24.0-linux-$node_arch.tar.xz"
bun="$(py release/platforms.py bun "$platform")"
python="cpython-3.13.14+20260718-$target-install_only.tar.gz"
for pin in "$node" "$bun" "$python"; do
  py release/release_pins.py fetch "$pin" --out "$check/dl"
done
tar -xJf "$check/dl/$node" -C "$check/tools/node" --strip-components=1
tar -xzf "$check/dl/$python" -C "$check/tools/python" --strip-components=1
py -m zipfile -e "$check/dl/$bun" "$check/dl/bun"
cp "$check"/dl/bun/bun-*/bun "$check/tools/bun/bun"
chmod 755 "$check/tools/bun/bun"

image="$(py release/release_pins.py image almalinux-8.10-20261114)"
docker run --rm --network none -v "$PWD:/w:ro" -w /w "$image" \
  sh release/container_check.sh "$check/packed" "$platform" "$check/tools" "$check/files"
