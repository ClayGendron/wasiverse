#!/usr/bin/env bash
# Offer dev the newest Wasmtime, as a pull request with its build already started.
#
#     bash release/wasmtime_pr.sh look
#     bash release/wasmtime_pr.sh open <version>
#
# `look` prints the version to move to, or nothing when dev has it or the owner was already asked.
# A pull request that was closed was turned down, and is not opened again. `open` makes the branch,
# starts its build, and opens the pull request. Each step is left out when an earlier try did it,
# so a try that stopped halfway is finished by the next one.
set -euo pipefail
cd "$(dirname "$0")/.."
repo="$GITHUB_REPOSITORY"

if [ "$1" = look ]; then
  new="$(python3 -I release/wasmtime_watch.py)"
  [ -n "$new" ] || exit 0
  # A fork can name a branch anything, so only this repository's own counts.
  asked="$(gh pr list --repo "$repo" --head "wasmtime-$new" --state all --json isCrossRepository \
    --jq 'map(select(.isCrossRepository | not)) | length')"
  [ "$asked" != 0 ] || echo "$new"
  exit 0
fi

new="$2"
branch="wasmtime-$new"
version() { sed -n 's/^version = "\(.*\)"$/\1/p' Cargo.toml | head -n 1; }
if [ -n "$(git ls-remote origin "refs/heads/$branch")" ]; then
  git fetch --quiet origin "refs/heads/$branch"
  git switch --quiet --create "$branch" FETCH_HEAD
else
  python3 -I release/wasmtime_update.py "$new"
  # A version that is out is never released twice, so the next one is made ready here.
  now="$(version)"
  out="$(git ls-remote origin "refs/tags/wasiverse-v$now")"
  if [ -n "$out" ]; then
    python3 -I release/set_version.py "${now%.*}.$((${now##*.} + 1))"
  fi
  git switch --quiet --create "$branch"
  git -c user.name="github-actions[bot]" \
    -c user.email="41898282+github-actions[bot]@users.noreply.github.com" \
    commit --quiet --all --message "Wasmtime $new"
  git push --quiet "${PUSH_TO:-https://x-access-token:$GH_TOKEN@github.com/$repo}" "$branch"
fi

# GitHub starts no workflow for a branch that a workflow pushed.
started="$(gh run list --repo "$repo" --workflow build.yml --branch "$branch" --json databaseId --jq length)"
if [ "$started" = 0 ]; then
  gh workflow run build.yml --repo "$repo" --ref "$branch"
  # A few at a time, so the build is not kept waiting for a machine.
  gh workflow run upstream.yml --repo "$repo" --ref "$branch" --field parallel=4
fi

body="$(mktemp)"
trap 'rm -f "$body"' EXIT
cat > "$body" << BODY
Wasmtime $new is out: https://github.com/bytecodealliance/wasmtime/releases/tag/v$new

This moves the workspace to it and makes $(version) the next version. A full build of this branch
has started. When it passes, press **Approve workflows to run** below. GitHub holds the checks of a
pull request that a workflow opened until somebody does. The check then finds the finished build, and
passes without building again. Pressed sooner, it builds everything a second time.

Then merge this into dev, merge dev into main, and tag main \`wasiverse-v$(version)\`. The release
takes the files this build made.

The test suites of CPython, its packages, JavaScript, and Perl have started too, on the new
engine. They take longer than the build, and nothing waits for them. Look at them before the tag
when there is time to.
BODY
gh pr create --repo "$repo" --base dev --head "$branch" --title "Wasmtime $new" \
  --body-file "$body" --assignee "$GITHUB_REPOSITORY_OWNER"
