"""The store the tests stage is safe to stage from several processes at once."""

from __future__ import annotations

import os
import subprocess
import sys
import time
import tomllib
from pathlib import Path

from tests_wasiverse._fixtures import _STAGED_PYTHON_NAMES, REPO_ROOT, stage_store

_STAGE_AT = """
import sys, time
from pathlib import Path
sys.path.insert(0, sys.argv[1])
from tests_wasiverse._fixtures import stage_store
root = Path(sys.argv[2])
while time.time() < float(sys.argv[3]):
    pass
stage_store(root / "artifacts", guests=root / "guests")
"""


def _layout(root: Path) -> list[tuple[Path, Path]]:
    """Make a source file for every file the catalog names, and return each with the place
    the store keeps it."""
    catalog = tomllib.loads((REPO_ROOT / "manifests" / "artifacts.toml").read_text("utf-8"))
    store, guests = root / "artifacts", root / "guests"
    store.mkdir(parents=True)
    guests.mkdir()
    pairs = []
    for program in catalog["programs"]:
        tag = str(program.get("release_tag") or catalog["release_tag"])
        for item in program["files"]:
            if item["role"] == "cwasm":
                continue
            local = Path(str(item["local_path"]))
            if program["name"] == "python":
                asset = str(item["asset_name"])
                source = store / _STAGED_PYTHON_NAMES.get(asset, asset)
            else:
                source = guests / local.name
            source.write_bytes(local.name.encode())
            pairs.append((source, store / tag / local))
    return pairs


def test_four_processes_staging_an_empty_store_at_once_all_succeed(tmp_path: Path) -> None:
    """Test workers start together, and each stages the store before its first test. Every one
    of them ends with every file in place, whichever of them put it there."""
    for attempt in range(5):
        root = tmp_path / str(attempt)
        pairs = _layout(root)
        start = str(time.time() + 1.0)
        workers = [
            subprocess.Popen(
                [sys.executable, "-c", _STAGE_AT, str(REPO_ROOT), str(root), start],
                stderr=subprocess.PIPE,
            )
            for _ in range(4)
        ]
        errors = [w.communicate()[1].decode()[-600:] for w in workers]
        assert [w.returncode for w in workers] == [0, 0, 0, 0], errors
        for source, target in pairs:
            assert os.path.samefile(source, target), target


def test_a_stale_file_is_replaced_and_a_file_in_place_is_left_alone(tmp_path: Path) -> None:
    pairs = _layout(tmp_path)
    source, target = pairs[0]
    target.parent.mkdir(parents=True)
    target.write_bytes(b"from an older build")
    stage_store(tmp_path / "artifacts", guests=tmp_path / "guests")
    assert os.path.samefile(source, target)
    before = sorted(p.name for p in target.parent.iterdir())
    stage_store(tmp_path / "artifacts", guests=tmp_path / "guests")
    assert sorted(p.name for p in target.parent.iterdir()) == before
    assert all(os.path.samefile(s, t) for s, t in pairs)


def test_a_staging_file_a_killed_worker_left_does_not_stop_the_next(tmp_path: Path) -> None:
    pairs = _layout(tmp_path)
    for source, target in pairs:
        target.parent.mkdir(parents=True, exist_ok=True)
        os.link(source, target.with_name(f".{target.name}.{os.getpid()}.staging"))
    stage_store(tmp_path / "artifacts", guests=tmp_path / "guests")
    assert all(os.path.samefile(s, t) for s, t in pairs)
    assert not [p for _, t in pairs for p in t.parent.iterdir() if p.name.endswith(".staging")]
