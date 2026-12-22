#!/bin/sh
# Runs a signed macOS command as a user would, before anything is packed from it.
#
#     sh release/signing/run_signed.sh [--keep <folder> | --ready <folder>] <signed command> \
#       [<folder of the release's jq files>]
#
# Under the hardened runtime a process may not make writable memory executable, nor map a file
# that is not signed as code, without an entitlement for each. The engine does the first for the
# code it compiles, and the second for the precompiled code it loads. So the command downloads jq (from the folder when given, else from the
# catalog's release), runs `jq -n 1` with an empty module cache, which must compile it
# (`compiled` 1, `loaded_from_cache` 0), and again with the cache the download filled, which must load it
# precompiled (`compiled` 0, `loaded_from_cache` 1). Each run's JSON is read by judge_run.py, as JSON.
#
# --keep leaves the downloaded store and cache in the folder; --ready runs from copies of a store
# and cache kept so, downloading nothing, so two commands are judged on the same files.
#
# Exits 0 when both runs pass, 3 when a run of jq failed or was judged wrong, and 2 when anything
# before that failed: the command did not start, or jq's files could not be had.
set -eu

here="$(cd "$(dirname "$0")" && pwd)"
keep=""
ready=""
case "${1:-}" in
  --keep) keep="$2"; shift 2 ;;
  --ready) ready="$2"; shift 2 ;;
esac
bin="$1"
from="${2:-}"
work="$(mktemp -d)"
trap 'rm -rf "$work"' EXIT

before() {
  echo "FAIL: $*" >&2
  exit 2
}

ran() {
  echo "FAIL: $*" >&2
  exit 3
}

mkdir -p "$work/empty"
chmod 700 "$work/empty"
"$bin" --version || before "the signed command did not start"
if [ -n "$ready" ]; then
  cp -R "$ready/store" "$work/store" || before "no kept store in $ready"
  cp -R "$ready/cache" "$work/cache" || before "no kept cache in $ready"
else
  mkdir -p "$work/store" "$work/cache"
  chmod 700 "$work/cache"
  if [ -n "$from" ]; then
    "$bin" download jq --from "$from" --store "$work/store" --cache-dir "$work/cache" \
      || before "download jq --from failed"
  else
    "$bin" download jq --store "$work/store" --cache-dir "$work/cache" || before "download jq failed"
  fi
  if [ -n "$keep" ]; then
    mkdir -p "$keep"
    cp -R "$work/store" "$work/cache" "$keep/"
  fi
fi

# The command hands its standard input to the program, and a step's may be a pipe nobody closes.
"$bin" run --no-download --store "$work/store" --cache-dir "$work/empty" --json jq -n 1 \
  < /dev/null > "$work/compiled.json" || ran "the signed command could not compile and run jq"
cat "$work/compiled.json"
python3 -I "$here/judge_run.py" --compiled 1 --loaded 0 "$work/compiled.json" \
  || ran "the run from an empty cache did not compile and run jq"

"$bin" run --no-download --store "$work/store" --cache-dir "$work/cache" --json jq -n 1 \
  < /dev/null > "$work/loaded.json" || ran "the signed command could not load the precompiled jq"
cat "$work/loaded.json"
python3 -I "$here/judge_run.py" --compiled 0 --loaded 1 "$work/loaded.json" \
  || ran "the run did not load jq precompiled"
echo "ok: the signed command compiles jq and loads it precompiled"
