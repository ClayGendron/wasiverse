"""Make a tag's GitHub release as a draft, fill it, check it, then publish it.

    python3 -I release/github_release.py upload --repo <owner>/<repo> --tag <tag>
        --dir <assets> --sums <SHA256SUMS> --notes <file> [--target <commit>]
    python3 -I release/github_release.py check --repo <owner>/<repo> --tag <tag>
        --dir <assets> --sums <SHA256SUMS>
    python3 -I release/github_release.py publish --repo <owner>/<repo> --tag <tag>
    python3 -I release/github_release.py unpublished --repo <owner>/<repo> --tag <tag>

The repository keeps its releases immutable once published, so a release is made whole while it
is a draft and published once. `upload` creates the tag's release the first time, as a draft
with "latest" off and its notes read from a file (`gh release create --draft --latest=false
--notes-file`); a later run of the same tag reuses that draft. The tag must be there already,
unless `--target` names the commit that GitHub tags when the release is published. It then uploads
every file SHA256SUMS lists, and SHA256SUMS itself, from the release's folder: a file the draft
already holds with the same SHA-256 is skipped, one it holds with another is deleted and uploaded
again, and an asset the release did not make is deleted. Nothing is ever uploaded over a file in
place (no `--clobber`). A release that is already published is never changed: `upload` passes only
when it already holds every file with its SHA-256, which is what a re-run after publishing finds.

`check` reads the release's assets back and requires exactly those files, each with the SHA-256
SHA256SUMS gives (GitHub's own digest of each asset; an asset without one is downloaded and
hashed). `publish` turns the draft into the release, and GitHub marks it "latest" when it is
wasiverse's own and not one of its programs'. `unpublished` fails when the release is out already.
Every call goes through `gh`. Standard library only.
"""

from __future__ import annotations

import argparse
import hashlib
import json
import subprocess
import sys
import tempfile
import time
from collections.abc import Callable
from concurrent.futures import ThreadPoolExecutor
from dataclasses import dataclass
from pathlib import Path
from typing import Any

Run = Callable[[list[str]], tuple[int, str]]
SUMS = "SHA256SUMS"


class ReleaseError(Exception):
    """The release cannot be made, or is not what the run made."""


def run_gh(args: list[str]) -> tuple[int, str]:
    done = subprocess.run(["gh", *args], capture_output=True, text=True)
    if done.returncode != 0:
        sys.stderr.write(done.stderr)
    return done.returncode, done.stdout


@dataclass
class Asset:
    id: int
    name: str
    digest: str  # hex SHA-256, or "" where GitHub gives none


@dataclass
class Found:
    id: int
    draft: bool
    assets: dict[str, Asset]


def wanted(folder: Path, sums: str) -> dict[str, str]:
    """Every file the release uploads, with its SHA-256: each SHA256SUMS lists, checked against
    the folder, and SHA256SUMS itself."""
    want: dict[str, str] = {}
    for n, line in enumerate(sums.splitlines(), 1):
        parts = line.split()
        if not parts:
            continue
        if len(parts) != 2:
            raise ReleaseError(f"SHA256SUMS line {n} is not '<sha256>  <name>'")
        digest, name = parts[0].lower(), parts[1].lstrip("*")
        if "/" in name or name in want or name == SUMS:
            raise ReleaseError(f"SHA256SUMS line {n} names {name!r}, which cannot be an asset")
        path = folder / name
        if not path.is_file():
            raise ReleaseError(f"{name} is in SHA256SUMS and not in {folder}")
        got = hashlib.sha256(path.read_bytes()).hexdigest()
        if got != digest:
            raise ReleaseError(f"{name} has SHA-256 {got}; SHA256SUMS gives {digest}")
        want[name] = digest
    if not want:
        raise ReleaseError("SHA256SUMS lists no file")
    own = folder / SUMS
    if not own.is_file() or own.read_text(encoding="utf-8") != sums:
        raise ReleaseError(f"{own} is not the SHA256SUMS given")
    want[SUMS] = hashlib.sha256(own.read_bytes()).hexdigest()
    return want


def _listed(out: str) -> list[dict[str, Any]]:
    """Every release `gh api --paginate` printed: one JSON array per page, one after another."""
    decoder = json.JSONDecoder()
    releases: list[dict[str, Any]] = []
    at = 0
    while True:
        while at < len(out) and out[at].isspace():
            at += 1
        if at == len(out):
            return releases
        page, at = decoder.raw_decode(out, at)
        if not isinstance(page, list) or not all(isinstance(r, dict) for r in page):
            raise ReleaseError("GitHub's API listed the releases in another shape")
        releases += page


def find(run: Run, repo: str, tag: str) -> Found | None:
    """The tag's release, draft or published, as GitHub's API lists it. The tag is compared here,
    never written into a query."""
    code, out = run(["api", "--paginate", f"repos/{repo}/releases"])
    if code != 0:
        raise ReleaseError(f"GitHub's API would not list the releases of {repo}")
    try:
        found = [r for r in _listed(out) if r.get("tag_name") == tag]
    except ValueError as error:
        raise ReleaseError(f"GitHub's API listed the releases with no JSON: {error}") from error
    if len(found) > 1:
        raise ReleaseError(f"{len(found)} releases carry the tag {tag}")
    if not found:
        return None
    doc = found[0]
    assets = {}
    for a in doc.get("assets") or []:
        digest = str(a.get("digest") or "")
        assets[a["name"]] = Asset(int(a["id"]), a["name"], digest.removeprefix("sha256:"))
    return Found(int(doc["id"]), bool(doc["draft"]), assets)


def _digest_of(run: Run, repo: str, tag: str, asset: Asset) -> str:
    """GitHub's digest of an asset, or the SHA-256 of its bytes where GitHub gives none."""
    if asset.digest:
        return asset.digest
    with tempfile.TemporaryDirectory() as tmp:
        code, _ = run(["release", "download", tag, "--repo", repo, "-p", asset.name, "-D", tmp])
        path = Path(tmp) / asset.name
        if code != 0 or not path.is_file():
            raise ReleaseError(f"{asset.name} could not be downloaded from the release")
        return hashlib.sha256(path.read_bytes()).hexdigest()


# GitHub's list of releases can leave out a draft made a moment ago. The upload looks again this
# many times, this many seconds apart, before it gives up.
LOOKS_FOR_A_NEW_DRAFT = 24
SECONDS_BETWEEN_LOOKS = 5.0
UPLOADS_AT_ONCE = 8


def upload(
    run: Run,
    repo: str,
    tag: str,
    folder: Path,
    sums: str,
    notes: Path,
    out: Callable[[str], object],
    target: str | None = None,
    pause: Callable[[float], object] = time.sleep,
) -> None:
    want = wanted(folder, sums)
    release = find(run, repo, tag)
    if release is None:
        code, _ = run(
            ["release", "create", tag, "--repo", repo, "--draft", "--latest=false"]
            + (["--target", target] if target else ["--verify-tag"])
            + ["--title", tag, "--notes-file", str(notes)]
        )
        if code != 0:
            raise ReleaseError(f"the draft release of {tag} could not be created")
        out(f"created the draft release of {tag}")
        release = find(run, repo, tag)
        for _ in range(LOOKS_FOR_A_NEW_DRAFT):
            if release is not None:
                break
            pause(SECONDS_BETWEEN_LOOKS)
            release = find(run, repo, tag)
        if release is None:
            raise ReleaseError(f"the draft release of {tag} was created and cannot be found")
    elif not release.draft:
        problems = check_assets(run, repo, tag, release, want)
        if problems:
            raise ReleaseError(
                f"the release of {tag} is published and cannot change: " + "; ".join(problems)
            )
        out(f"the release of {tag} is published and already holds every file")
        return
    else:
        out(f"reusing the draft release of {tag}")
    for name, extra in sorted(release.assets.items()):
        if name not in want:
            _delete(run, repo, extra)
            out(f"deleted {name} from the draft: the release did not make it")
    missing = []
    for name, digest in want.items():
        asset = release.assets.get(name)
        if asset is not None:
            if _digest_of(run, repo, tag, asset) == digest:
                out(f"skip: {name} is on the draft with its SHA-256")
                continue
            _delete(run, repo, asset)
            out(f"deleted {name} from the draft: its SHA-256 was not {digest}")
        missing.append(name)

    def send(name: str) -> tuple[str, int]:
        return name, run(["release", "upload", tag, str(folder / name), "--repo", repo])[0]

    # One after another, a release's files take several minutes.
    with ThreadPoolExecutor(UPLOADS_AT_ONCE) as pool:
        for name, code in pool.map(send, missing):
            if code != 0:
                raise ReleaseError(f"{name} could not be uploaded to the draft of {tag}")
            out(f"uploaded {name}")


def _delete(run: Run, repo: str, asset: Asset) -> None:
    code, _ = run(["api", "-X", "DELETE", f"repos/{repo}/releases/assets/{asset.id}"])
    if code != 0:
        raise ReleaseError(f"{asset.name} could not be deleted from the draft")


def check_assets(run: Run, repo: str, tag: str, release: Found, want: dict[str, str]) -> list[str]:
    problems = []
    for name, digest in want.items():
        asset = release.assets.get(name)
        if asset is None:
            problems.append(f"{name} is not on the release")
            continue
        got = _digest_of(run, repo, tag, asset)
        if got != digest:
            problems.append(f"{name} is on the release with SHA-256 {got}, not {digest}")
    for name in sorted(set(release.assets) - set(want)):
        problems.append(f"{name} is on the release and the release did not make it")
    return problems


def check(run: Run, repo: str, tag: str, folder: Path, sums: str) -> list[str]:
    release = find(run, repo, tag)
    if release is None:
        return [f"there is no release of {tag}"]
    return check_assets(run, repo, tag, release, wanted(folder, sums))


def publish(run: Run, repo: str, tag: str, out: Callable[[str], object]) -> None:
    release = find(run, repo, tag)
    if release is None:
        raise ReleaseError(f"there is no release of {tag} to publish")
    if not release.draft:
        out(f"the release of {tag} is already published")
        return
    latest = tag.startswith("wasiverse-v")
    flag = f"--latest={str(latest).lower()}"
    code, _ = run(["release", "edit", tag, "--repo", repo, "--draft=false", flag])
    if code != 0:
        raise ReleaseError(f"the draft of {tag} could not be published")
    out(f"published the release of {tag}{'' if latest else ', not marked latest'}")


def main(argv: list[str] | None = None, run: Run = run_gh) -> int:
    parser = argparse.ArgumentParser(description=__doc__.split("\n\n")[0])
    sub = parser.add_subparsers(dest="command", required=True)
    for verb in ("upload", "check", "publish", "unpublished"):
        p = sub.add_parser(verb)
        p.add_argument("--repo", required=True)
        p.add_argument("--tag", required=True)
        if verb in ("upload", "check"):
            p.add_argument("--dir", type=Path, required=True)
            p.add_argument("--sums", type=Path, required=True)
        if verb == "upload":
            p.add_argument("--notes", type=Path, required=True)
            p.add_argument("--target")
    ns = parser.parse_args(argv)
    try:
        if ns.command == "publish":
            publish(run, ns.repo, ns.tag, print)
            return 0
        if ns.command == "unpublished":
            release = find(run, ns.repo, ns.tag)
            if release is not None and not release.draft:
                raise ReleaseError(f"the release of {ns.tag} is published already")
            return 0
        sums = ns.sums.read_text(encoding="utf-8")
        if ns.command == "upload":
            upload(run, ns.repo, ns.tag, ns.dir, sums, ns.notes, print, ns.target)
            return 0
        problems = check(run, ns.repo, ns.tag, ns.dir, sums)
    except ReleaseError as error:
        print(f"FAIL: {error}")
        return 1
    for line in problems:
        print(f"FAIL: {line}")
    if problems:
        return 1
    print(f"ok: the release of {ns.tag} holds every file SHA256SUMS lists, with its SHA-256")
    return 0


if __name__ == "__main__":
    sys.exit(main())
