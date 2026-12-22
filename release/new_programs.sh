#!/usr/bin/env bash
# Print the programs that this source pins anew, beside dev, of those that have suites to pass. It
# prints none when there is none, so an empty answer is always a failure.
#
#     bash release/new_programs.sh
#
# On a push to dev, dev is this commit, and its first parent is what dev was before.
set -euo pipefail
cd "$(dirname "$0")/.."

if [ "${GITHUB_REF:-}" = refs/heads/dev ]; then
  before="$(git rev-parse HEAD^1)"
else
  git fetch --quiet --depth=1 origin dev
  before=FETCH_HEAD
fi
pins() {
  python3 -I -c '
import sys, tomllib
with open("tests/suites/shards.toml", "rb") as f:
    tested = {s.get("program", "python") for s in tomllib.load(f)["shard"].values()}
for program in tomllib.load(sys.stdin.buffer)["programs"]:
    if program["name"] in tested:
        print(program["name"], sorted(f["sha256"] for f in program["files"] if f["role"] != "cwasm"))'
}
now="$(pins < manifests/artifacts.toml | sort)"
was="$(git show "$before:manifests/artifacts.toml" 2> /dev/null | pins | sort || true)"
[ -n "$now" ] || { echo "ERROR: the catalog pins no program that has suites" >&2; exit 1; }
new="$(comm -23 <(echo "$now") <(echo "$was") | cut -d ' ' -f 1 | paste -s -d ' ' -)"
echo "${new:-none}"
