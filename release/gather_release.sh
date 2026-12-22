#!/usr/bin/env bash
# Gather every file of a release into release-assets, flat, with SHA256SUMS over all of them.
#
#     bash release/gather_release.sh
#
# It reads dist/packed/<platform>, dist/npm-root, dist/crates, and dist/compiled, each checked by
# the sums the build wrote beside its files, and the catalog in the tree. It adds a copy of every
# program the catalog pins, so one folder of a release's files installs everything with no network.
# The install scripts and the package managers' manifests are written here, since they carry the
# digests of the packed files.
set -euo pipefail
cd "$(dirname "$0")/.."
# macOS has shasum, and maybe not sha256sum.
command -v sha256sum >/dev/null || sha256sum() { shasum -a 256 "$@"; }

py() { uv run --no-project python -I "$@"; }
fail() {
  echo "ERROR: $*" >&2
  exit 1
}

assets=release-assets
version="$(sed -n 's/^version = "\(.*\)"$/\1/p' Cargo.toml | head -n 1)"
rm -rf "$assets" build/install-scripts build/package-manifests
uv run --no-project --python 3.14 python -I release/stage_programs.py --assets "$assets"

add() {
  local base
  base="$(basename "$1")"
  [ ! -e "$assets/$base" ] || fail "two files of the release are named $base"
  cp "$1" "$assets/$base"
}
add_listed() {
  (cd "$1" && sha256sum --check --quiet "$2") || fail "$1 is not what the build made"
  local name
  while read -r _ name; do
    # A Windows build writes each name after a star, its mark for a file read as bytes.
    add "$1/${name#\*}"
  done < "$1/$2"
}

# One folder for each platform of the table, and no other.
want="$(py release/platforms.py list | cut -f1 | LC_ALL=C sort)"
got="$(find dist/packed -mindepth 1 -maxdepth 1 -exec basename {} \; | LC_ALL=C sort)"
[ "$got" = "$want" ] || fail "the packed platforms are ${got//$'\n'/ }"
for platform in $want; do add_listed "dist/packed/$platform" PACKED_SHA256SUMS; done
add_listed dist/npm-root ROOT_SHA256SUMS
add_listed dist/crates CRATE_SHA256SUMS

# The catalog is what every user's download is held to, so the compiled files are held to it here.
cmp manifests/artifacts.toml crates/wasiverse-catalog/artifacts.toml || fail "the two catalogs differ"
add manifests/artifacts.toml
for file in dist/compiled/*.zst; do add "$file"; done
py release/check_catalog_files.py --catalog "$assets/artifacts.toml" --files "$assets"

names=()
while IFS=$'\t' read -r _ archive binary; do names+=("$archive" "$binary"); done \
  < <(py release/archives.py names "$version" | tr -d '\r')
(cd "$assets" && sha256sum -- "${names[@]}" > ARCHIVE_SHA256SUMS)
py release/render_install_scripts.py "$version" "$assets/ARCHIVE_SHA256SUMS" build/install-scripts
py release/package_manifests.py "$version" "$assets/ARCHIVE_SHA256SUMS" build/package-manifests
while IFS= read -r file; do add "$file"; done \
  < <(find build/install-scripts build/package-manifests -type f | LC_ALL=C sort)

# Every npm package of the set and every crate is here, by its exact name.
while IFS= read -r file; do
  [ -f "$assets/$file" ] || fail "$file is not among the release's files"
done < <(py release/npm_release.py set --root crates/wasiverse-node | cut -f2; py release/crates_release.py names)

(
  cd "$assets"
  find . -maxdepth 1 -type f | sed 's|^\./||' | LC_ALL=C sort > ../build/release-names
  while IFS= read -r file; do sha256sum -- "$file"; done < ../build/release-names > ../build/release-sums
)
mv build/release-sums "$assets/SHA256SUMS"
echo "gathered $(wc -l < "$assets/SHA256SUMS" | tr -d ' ') files"
