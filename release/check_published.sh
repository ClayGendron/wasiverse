#!/usr/bin/env bash
# Install one platform's command from its published release, and run a published program with it.
#
#     GH_TOKEN=... bash release/check_published.sh <platform> <owner/repo> <tag>
#
# The program comes from the address in the command's own catalog, as a user's does, and must run
# from its compiled file. On Linux x86-64 every other file of the release is downloaded and checked
# against SHA256SUMS too.
# shellcheck source=release/host_common.sh
. "$(dirname "${BASH_SOURCE[0]}")/host_common.sh"

repo="${2:?the repository}"
tag="${3:?the tag}"
live="$(mktemp -d)"
archive="$(py release/archives.py names "$version" | tr -d '\r' | awk -F '\t' -v t="$target" '$1 == t { print $2 }')"
wanted=(--pattern "$archive" --pattern SHA256SUMS)
[ "$platform" != linux-x86_64 ] || wanted=()
gh release download "$tag" --repo "$repo" --dir "$live" ${wanted[@]+"${wanted[@]}"}
(cd "$live" && sha256sum --check --ignore-missing SHA256SUMS)
if [ "$platform" = linux-x86_64 ]; then
  listed="$(awk '{print $2}' "$live/SHA256SUMS" | LC_ALL=C sort)"
  present="$(find "$live" -type f ! -name SHA256SUMS -exec basename {} \; | LC_ALL=C sort)"
  [ "$listed" = "$present" ] || fail "the release's files are not the ones SHA256SUMS lists"
fi

mkdir "$live/unpacked"
case "$archive" in
  *.zip) py -m zipfile -e "$live/$archive" "$live/unpacked" ;;
  *) tar -xzf "$live/$archive" -C "$live/unpacked" ;;
esac
command="$live/unpacked/wasiverse$exe"
# Python's zipfile keeps no modes.
chmod 755 "$command"
"$command" --version
mkdir -m 700 "$live/cache"
"$command" download awk --store "$live/store" --cache-dir "$live/cache"
"$command" run --store "$live/store" --cache-dir "$live/cache" --json awk 'BEGIN { print 6 * 7 }' > "$live/run.json"
py release/signing/judge_run.py --compiled 0 --loaded 1 --prints 42 "$live/run.json"
