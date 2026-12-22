#!/usr/bin/env bash
# Print true when this source pins another Python program than dev does, and false when it does not.
#
#     bash release/new_python.sh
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
for program in tomllib.load(sys.stdin.buffer)["programs"]:
    if program["name"] == "python":
        print(sorted(f["sha256"] for f in program["files"] if f["role"] != "cwasm"))'
}
now="$(pins < manifests/artifacts.toml)"
was="$(git show "$before:manifests/artifacts.toml" 2> /dev/null | pins || true)"
[ -n "$now" ] || { echo "ERROR: the catalog pins no Python" >&2; exit 1; }
if [ "$now" = "$was" ]; then echo false; else echo true; fi
