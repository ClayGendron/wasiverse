"""Put a release's npm packages live, after checking each is the file the release attested.

    uv run --no-project python -I release/npm_approve.py [--repo <owner/repo>]

A release only stages its npm packages. This is the step a person takes on their own machine, signed
in to npm with a second factor. It reads the release's SHA256SUMS from GitHub and checks that the
release workflow attested it. It then downloads every staged package of the tree's version and holds
each to its line there. Only when all of them match does it approve them, the platforms' packages
first and `wasiverse` last, so nobody can install a root whose platform is missing. npm asks for the
second factor. A package that is live already is left alone, so it can be run again after a stop.
Needs npm 11.15 or later and `gh`. Standard library only.
"""

from __future__ import annotations

import argparse
import json
import subprocess
import sys
import tempfile
from collections.abc import Callable
from pathlib import Path

HERE = Path(__file__).resolve().parent
sys.path.insert(0, str(HERE))
import archives  # noqa: E402
import npm_release  # noqa: E402
import publish_common as common  # noqa: E402
from check_npm_publisher import FIRST_NPM  # noqa: E402

Npm = Callable[[list[str], Path], "subprocess.CompletedProcess[str]"]


def run_npm(args: list[str], cwd: Path) -> subprocess.CompletedProcess[str]:
    # An approval asks for the second factor, so it has the terminal to itself.
    asks = args[:2] == ["stage", "approve"]
    return subprocess.run(
        ["npm", *args], cwd=cwd, stdout=None if asks else subprocess.PIPE, text=True
    )


def on_npm(name: str, version: str) -> bool:
    doc = common.get_json_or_none(common.fetch_url, f"{npm_release.REGISTRY}/{name}", name)
    return version in ((doc or {}).get("versions") or {})


def _said(npm: Npm, args: list[str], cwd: Path) -> str:
    done = npm(args, cwd)
    if done.returncode != 0:
        raise common.Wrong(f"npm {' '.join(args)} exited {done.returncode}")
    return done.stdout or ""


def _staged(npm: Npm, name: str, version: str, want: str, work: Path) -> str:
    """The id of the one staged file of this version, held to its digest."""
    items = json.loads(_said(npm, ["stage", "list", name, "--json"], work))
    found = [str(item["id"]) for item in items if item["version"] == version]
    if len(found) != 1:
        raise common.Wrong(f"{name}@{version} has {len(found)} staged files, not one")
    folder = work / found[0]
    folder.mkdir()
    _said(npm, ["stage", "download", found[0]], folder)
    (file,) = folder.glob("*.tgz")
    got = common.sha256(file.read_bytes())
    if got != want:
        raise common.Wrong(f"{name}@{version} is staged as {got}, and the release has {want}")
    return found[0]


def approve(
    packages: list[tuple[str, str]],
    sums: str,
    npm: Npm,
    work: Path,
    live: Callable[[str, str], bool] = on_npm,
) -> int:
    listed = archives.read_sums(sums)
    ready = []
    try:
        version = _said(npm, ["--version"], work).strip()
        if tuple(int(n) for n in version.split(".")[:2]) < FIRST_NPM[:2]:
            raise common.Wrong(f"npm {version} has no staging; install npm 11.15 or later")
        for name, version in packages:
            if live(name, version):
                print(f"{name}@{version} is live already")
                continue
            want = listed[npm_release.tarball_name(name, version)]
            ready.append((name, version, _staged(npm, name, version, want, work)))
            print(f"{name}@{version} is the release's file")
        for name, version, stage in ready:
            _said(npm, ["stage", "approve", stage], work)
            print(f"{name}@{version} is live")
    except (common.Wrong, KeyError, ValueError) as error:
        print(f"FAIL: {error}")
        return 1
    return 0


def release_sums(repo: str, tag: str, work: Path) -> str:
    """The release's SHA256SUMS, after GitHub says the release workflow wrote it at its tag."""
    download = ["gh", "release", "download", tag, "--repo", repo, "--pattern", "SHA256SUMS"]
    subprocess.run([*download, "--dir", str(work)], check=True)
    verify = ["gh", "attestation", "verify", str(work / "SHA256SUMS"), "--repo", repo]
    verify += ["--signer-workflow", f"{repo}/{npm_release.WORKFLOW_PATH}"]
    subprocess.run([*verify, "--source-ref", f"refs/tags/{tag}"], check=True)
    return (work / "SHA256SUMS").read_text(encoding="utf-8")


def main() -> int:
    parser = argparse.ArgumentParser(description=(__doc__ or "").split("\n\n")[0])
    parser.add_argument("--repo", default="ClayGendron/wasiverse")
    ns = parser.parse_args()
    packages = npm_release.package_set(HERE.parent / "crates" / "wasiverse-node")
    with tempfile.TemporaryDirectory() as folder:
        work = Path(folder)
        sums = release_sums(ns.repo, f"wasiverse-v{packages[-1][1]}", work)
        return approve(packages, sums, run_npm, work)


if __name__ == "__main__":
    sys.exit(main())
