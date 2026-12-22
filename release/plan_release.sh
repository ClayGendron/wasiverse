#!/usr/bin/env bash
# Decide what a run of the release workflow may do, and find the build it takes its files from.
#
#     GH_TOKEN=... PUBLISH=<true|...> WINDOWS_SERVICE=<none|...> bash release/plan_release.sh
#
# It prints the workflow's outputs. A tag must name the tree's own version. A release's tag must be
# on main. A candidate's, whose version has a hyphen, must be on dev. It signs and packs as a release
# does, and it never publishes, since what PyPI and crates.io take cannot be taken back. Either way
# dev must have held exactly this source, so nothing is released that skipped it. The files come from
# a passed build of exactly this source, and without one it fails.
set -euo pipefail
cd "$(dirname "$0")/.."
fail() {
  echo "ERROR: $*" >&2
  exit 1
}

version="$(sed -n 's/^version = "\(.*\)"$/\1/p' Cargo.toml | head -n 1)"
tree="$(git rev-parse 'HEAD^{tree}')"
publish=false
if [ "$GITHUB_REF_TYPE" = tag ]; then
  [ "$GITHUB_REF_NAME" = "wasiverse-v$version" ] \
    || fail "the tag is $GITHUB_REF_NAME, and the tree's version is $version"
  branch=main
  case "$version" in *-*) branch=dev PUBLISH=false ;; esac
  git merge-base --is-ancestor HEAD "origin/$branch" || fail "$GITHUB_REF_NAME is not on $branch"
  grep -qxF -- "$tree" <<< "$(git log --format=%T origin/dev)" \
    || fail "dev never held the source of $GITHUB_REF_NAME"
  if [ "${PUBLISH:-}" = true ]; then
    # A new run would sign again, and its files would not be the ones that are out.
    python3 -I release/github_release.py unpublished --repo "$GITHUB_REPOSITORY" \
      --tag "$GITHUB_REF_NAME" >&2 \
      || fail "to finish a release, re-run the failed jobs of its own run, not every job"
    publish=true
  fi
fi

# Windows ships unsigned only where the owner's setting says exactly that. Anything else runs the
# signing job, which refuses a service it does not know.
sign_windows=true
[ "${WINDOWS_SERVICE:-}" != none ] || sign_windows=false

platforms="$(python3 -I release/platforms.py matrix)"
signed="$(jq -c --arg windows "$sign_windows" \
  '{include: [.include[] | select(.platform | startswith("macos-") or ($windows == "true" and startswith("windows-")))]}' \
  <<< "$platforms")"
build="$(python3 -I release/tested_build.py --repo "$GITHUB_REPOSITORY" --tree "$tree" --required)"
printf '%s\n' "version=$version" "build=$build" "publish=$publish" "sign_windows=$sign_windows" \
  "platforms=$platforms" "signed=$signed"
