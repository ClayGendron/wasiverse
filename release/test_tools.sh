#!/usr/bin/env bash
# Fetch the Bun and the TypeScript that the tests run, each held to its SHA-256.
#
#     bash release/test_tools.sh <platform>
#
# They go to build/bun/bun and build/typescript/node_modules.
# shellcheck source=release/host_common.sh
. "$(dirname "${BASH_SOURCE[0]}")/host_common.sh"

rm -rf build/bun build/typescript
mkdir -p build/bun build/typescript/node_modules
fetch() { py release/release_pins.py fetch "$1" --out build/typescript; }

bun="$(py release/platforms.py bun "$platform")"
py release/release_pins.py fetch "$bun" --out build/bun
py -m zipfile -e "build/bun/$bun" build/bun/unpacked
cp build/bun/unpacked/bun-*/bun build/bun/bun
chmod 755 build/bun/bun

for package in typescript-6.0.2:typescript types-node-26.1.2:@types/node undici-types-8.3.0:undici-types; do
  folder="build/typescript/node_modules/${package#*:}"
  mkdir -p "$folder"
  fetch "${package%%:*}.tgz"
  tar -xzf "build/typescript/${package%%:*}.tgz" -C "$folder" --strip-components=1 --no-same-owner
done
