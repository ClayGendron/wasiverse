# shellcheck shell=bash disable=SC2034
# What the host scripts share. They run on Linux, macOS, and Windows (in Git's bash), from the root
# of the tree, and each takes a platform's name from release/platforms.py.
set -euo pipefail
cd "$(dirname "${BASH_SOURCE[0]}")/.."

# macOS has shasum, and maybe not sha256sum.
command -v sha256sum >/dev/null || sha256sum() { shasum -a 256 "$@"; }

py() { uv run --no-project python -I "$@"; }

fail() {
  echo "ERROR: $*" >&2
  exit 1
}

# Every plain file of a folder, listed with its SHA-256 in the file named.
write_sums() {
  (
    cd "$1"
    rm -f "$2"
    find . -maxdepth 1 -type f | sed 's|^\./||' | LC_ALL=C sort > "../.sums-names"
    while IFS= read -r f; do sha256sum -- "$f"; done < ../.sums-names > "../.sums"
    rm ../.sums-names
    mv ../.sums "$2"
    [ -s "$2" ] || fail "$1 holds no files"
  )
}

platform="${1:-}"
target="$(py release/platforms.py list | tr -d '\r' | awk -F '\t' -v p="$platform" '$1 == p { print $2 }')"
[ -n "$target" ] || fail "'$platform' is not a platform wasiverse is released for"
exe=""
case "$target" in *-windows-*) exe=".exe" ;; esac
version="$(sed -n 's/^version = "\(.*\)"$/\1/p' Cargo.toml | head -n 1)"
export SOURCE_DATE_EPOCH=1767225600
