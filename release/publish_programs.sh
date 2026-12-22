#!/usr/bin/env bash
# Gather newly built programs into one release's files, and pin them in the catalog.
#
#     bash release/publish_programs.sh <tag> <program>...
#
# It reads dist/programs, from release/build_program.sh. It writes both copies of the catalog, and
# puts the files it pins under this tag in release-assets, with the catalog and SHA256SUMS.
set -euo pipefail
cd "$(dirname "$0")/.."

tag="$1"
shift
chosen="$(IFS=,; echo "$*")"
rm -rf release-assets
mkdir -p release-assets
py() { uv run --no-project python -I "$@"; }
py release/generate_wasiverse_manifest.py --guests-dir dist/programs --programs "$chosen" \
  --release-tag "$tag" --out manifests/artifacts.toml --mirror crates/wasiverse-catalog/artifacts.toml
cp manifests/artifacts.toml release-assets/
py - "$tag" <<'PY'
import pathlib, shutil, sys, tomllib

catalog = tomllib.loads(pathlib.Path("manifests/artifacts.toml").read_text())
for program in catalog["programs"]:
    if program["release_tag"] == sys.argv[1]:
        for file in program["files"]:
            shutil.copy(pathlib.Path("dist/programs", file["asset_name"]), "release-assets")
PY
(cd release-assets && sha256sum -- * > ../build-sums && mv ../build-sums SHA256SUMS)
cat release-assets/SHA256SUMS
