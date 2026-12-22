#!/usr/bin/env bash
# Hold the published crates to what they may depend on and what they may package.
#
#     bash release/check_crates.sh
set -euo pipefail
cd "$(dirname "$0")/.."

# No library pulls in an async runtime, Wasmtime's own WASI, or another language's bindings.
refuse() {
  local crate="$1" words="$2"
  shift 2
  if cargo tree --locked -p "$crate" --edges no-dev "$@" | grep -E "\b($words)\b"; then
    echo "ERROR: $crate depends on a crate it may not" >&2
    exit 1
  fi
}
refuse wasiverse-core 'tokio|wasmtime-wasi|pyo3|napi'
refuse wasiverse-wasi-p1 'tokio|wasmtime-wasi|pyo3|napi'
refuse wasiverse 'tokio|wasmtime-wasi|pyo3|napi|clap' --features cli
refuse wasiverse-node 'tokio|wasmtime-wasi|pyo3'

files="$(cargo package --locked --allow-dirty --no-verify --list -p wasiverse-core)"
if grep -E '(guest_tool|conformance_driver)' <<< "$files"; then
  echo "ERROR: wasiverse-core packages a tool of this repository" >&2
  exit 1
fi
echo "ok: the crates depend on and package only what they may"
