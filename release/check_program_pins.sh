#!/usr/bin/env bash
# Check that each program the catalog pins is one that this repository built and published.
#
#     GH_TOKEN=... bash release/check_program_pins.sh <owner/repo>
#
# Each release the catalog names must hold the file at the digest pinned for it, by that release's
# own lists. Both lists must carry GitHub's attestation from the workflow that builds the release.
set -euo pipefail
cd "$(dirname "$0")/.."

repo="$1"
manifests=(--manifest manifests/artifacts.toml --manifest crates/wasiverse-catalog/artifacts.toml)
tags="$(uv run --no-project python -I release/committed_pins.py tags "${manifests[@]}")"
releases=()
for tag in $tags; do
  folder="build/program-pins/$tag"
  rm -rf "$folder"
  mkdir -p "$folder"
  gh release download "$tag" --repo "$repo" --pattern SHA256SUMS --pattern artifacts.toml --dir "$folder"
  case "$tag" in
    programs-*) signer=(--signer-workflow "$repo/.github/workflows/programs.yml") ;;
    *) signer=(--signer-workflow "$repo/.github/workflows/release.yml" --source-ref "refs/tags/$tag") ;;
  esac
  for file in SHA256SUMS artifacts.toml; do
    gh attestation verify "$folder/$file" --repo "$repo" "${signer[@]}" --deny-self-hosted-runners
  done
  releases+=(--release "$tag=$folder")
done
uv run --no-project python -I release/committed_pins.py check "${manifests[@]}" "${releases[@]}"
