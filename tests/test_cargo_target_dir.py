"""The build helpers ask `cargo metadata` for the target folder, so builds placed elsewhere by
`CARGO_TARGET_DIR` or a cargo config are found there instead of under `<repo>/target`."""

from __future__ import annotations

import subprocess
from pathlib import Path
from typing import Any

import pytest

from tests import _install


def test_cargo_target_dir_honours_env_and_caches(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    alt = (tmp_path / "alt-target").resolve()
    monkeypatch.setenv("CARGO_TARGET_DIR", str(alt))
    _install._cargo_target_dir.cache_clear()

    real_run = subprocess.run
    calls: list[list[str]] = []

    def counting_run(args: list[str], *pos: Any, **kw: Any) -> subprocess.CompletedProcess[Any]:
        calls.append(list(args))
        return real_run(args, *pos, **kw)

    monkeypatch.setattr(_install.subprocess, "run", counting_run)
    first = _install.cargo_target_dir()
    second = _install.cargo_target_dir()

    assert first.resolve() == alt
    assert second == first
    assert calls == [["cargo", "metadata", "--format-version", "1", "--no-deps"]]


def test_built_command_and_example_use_cargo_target_dir(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    alt = (tmp_path / "other-target").resolve()
    monkeypatch.setenv("CARGO_TARGET_DIR", str(alt))

    real_run = subprocess.run

    def fake_build(args: list[str], *pos: Any, **kw: Any) -> subprocess.CompletedProcess[Any]:
        if args[:2] == ["cargo", "build"]:
            return subprocess.CompletedProcess(args, 0)
        return real_run(args, *pos, **kw)

    monkeypatch.setattr(_install.subprocess, "run", fake_build)
    cmd = _install.built_command()
    example = _install.built_example("run_program")

    assert cmd.resolve() == alt / "debug" / f"wasiverse{_install.EXE}"
    assert example.resolve() == alt / "debug" / "examples" / f"run_program{_install.EXE}"
