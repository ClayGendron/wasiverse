"""Putting a release's staged npm packages live, against a stand-in npm that records its calls."""

from __future__ import annotations

import json
import subprocess
import sys
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT / "release"))

import npm_approve  # noqa: E402
import npm_release  # noqa: E402

PACKAGES = npm_release.package_set(ROOT / "crates" / "wasiverse-node")
VERSION = PACKAGES[-1][1]


class Npm:
    """An npm that holds one staged file for each package and answers as npm 11.21 does."""

    def __init__(self) -> None:
        self.version = "11.21.3"
        self.staged = {name: [(f"id-{i}", name.encode())] for i, (name, _) in enumerate(PACKAGES)}
        self.approved: list[str] = []

    def __call__(self, args: list[str], cwd: Path) -> subprocess.CompletedProcess[str]:
        said = ""
        if args == ["--version"]:
            said = self.version
        elif args[:2] == ["stage", "list"]:
            held = self.staged[args[2]]
            items = [{"id": i, "packageName": args[2], "version": VERSION} for i, _ in held]
            said = json.dumps([*items, {"id": "old", "packageName": args[2], "version": "0.0.1"}])
        elif args[:2] == ["stage", "download"]:
            data = next(d for held in self.staged.values() for i, d in held if i == args[2])
            (cwd / f"some-name-{args[2]}.tgz").write_bytes(data)
        elif args[:2] == ["stage", "approve"]:
            self.approved.append(args[2])
        return subprocess.CompletedProcess(args, 0, stdout=said, stderr="")


def _sums() -> str:
    return "".join(
        f"{npm_release.common.sha256(name.encode())}  {npm_release.tarball_name(name, version)}\n"
        for name, version in PACKAGES
    )


def test_every_package_is_checked_and_the_root_goes_live_last(tmp_path: Path) -> None:
    npm = Npm()
    assert npm_approve.approve(PACKAGES, _sums(), npm, tmp_path, live=lambda *_: False) == 0
    assert npm.approved == [f"id-{i}" for i in range(len(PACKAGES))]
    assert PACKAGES[-1][0] == "wasiverse"


def test_a_package_that_is_live_already_is_left_alone(tmp_path: Path) -> None:
    npm = Npm()
    first = PACKAGES[0][0]
    npm.staged[first] = []
    live = lambda name, version: name == first  # noqa: E731
    assert npm_approve.approve(PACKAGES, _sums(), npm, tmp_path, live=live) == 0
    assert npm.approved == [f"id-{i}" for i in range(1, len(PACKAGES))]


@pytest.mark.parametrize("fault", ["other bytes", "none staged", "two staged", "old npm"])
def test_one_fault_puts_nothing_live(
    tmp_path: Path, fault: str, capsys: pytest.CaptureFixture[str]
) -> None:
    npm = Npm()
    last = PACKAGES[-1][0]
    said = last
    if fault == "other bytes":
        npm.staged[last] = [("id-x", b"another file")]
    elif fault == "none staged":
        npm.staged[last] = []
    elif fault == "two staged":
        npm.staged[last] = [("id-x", last.encode()), ("id-y", last.encode())]
    else:
        npm.version = "11.12.1"
        said = "npm 11.12.1"
    assert npm_approve.approve(PACKAGES, _sums(), npm, tmp_path, live=lambda *_: False) == 1
    assert npm.approved == []
    assert said in capsys.readouterr().out
