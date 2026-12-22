"""Every program is compiled for one platform, and a program that is not fails the whole step."""

from __future__ import annotations

import importlib.util
import json
import shutil
import subprocess
import sys
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parent.parent

# A stand-in for the command: it writes what it was asked to compile, and says so as JSON.
COMMAND = """#!{python} -I
import hashlib, json, pathlib, sys
a = sys.argv
wasm, out, target = (a[a.index(k) + 1] for k in ("--wasm", "--out", "--target"))
if pathlib.Path(wasm).read_bytes() == b"bad":
    sys.exit("error: refused")
module = pathlib.Path(wasm).read_bytes() + target.encode()
pathlib.Path(out).write_bytes(module)
print(json.dumps({{
    "cpu_profile": a[a.index("--cpu-profile") + 1], "size_bytes": len(module),
    "sha256": hashlib.sha256(module).hexdigest(), "engine_compat_hash": "0" * 16,
}}))
"""


def _run(tmp_path: Path, programs: dict[str, bytes], platform: str = "linux-aarch64"):
    command = tmp_path / "wasiverse"
    command.write_text(COMMAND.format(python=sys.executable))
    command.chmod(0o755)
    folder = tmp_path / "programs"
    folder.mkdir()
    for name, data in programs.items():
        (folder / name).write_bytes(data)
    argv = [sys.executable, "-I", str(ROOT / "release" / "precompile.py")]
    argv += ["--command", str(command), "--platform", platform]
    argv += ["--programs", str(folder), "--out", str(tmp_path / "out")]
    return subprocess.run(argv, capture_output=True, text=True), tmp_path / "out"


pytestmark = [
    pytest.mark.skipif(sys.platform == "win32", reason="the stand-in command is a POSIX script"),
    pytest.mark.skipif(shutil.which("zstd") is None, reason="zstd is not installed"),
]


def test_each_program_is_compiled_for_the_platform_and_compressed(tmp_path):
    done, out = _run(tmp_path, {"awk.wasm": b"awk", "jq.wasm": b"jq", "notes.txt": b"no"})
    assert done.returncode == 0, done.stderr
    names = [f"{p}-linux-aarch64-portable.cwasm" for p in ("awk", "jq")]
    assert sorted(f.name for f in out.iterdir()) == sorted(
        n + end for n in names for end in (".json", ".zst")
    )
    for name, program in zip(names, (b"awk", b"jq"), strict=True):
        unpacked = subprocess.run(
            ["zstd", "-dc", str(out / f"{name}.zst")], capture_output=True, check=True
        ).stdout
        assert unpacked == program + b"aarch64-unknown-linux-gnu"
        assert json.loads((out / f"{name}.json").read_text())["cpu_profile"] == "portable"


@pytest.mark.parametrize(
    ("programs", "platform", "said"),
    [
        ({"awk.wasm": b"awk", "jq.wasm": b"bad"}, "linux-aarch64", "jq.wasm"),
        ({}, "linux-aarch64", "no program"),
        ({"awk.wasm": b"awk"}, "plan9", "plan9"),
    ],
)
def test_a_step_that_did_not_compile_everything_fails(tmp_path, programs, platform, said):
    done, _ = _run(tmp_path, programs, platform)
    assert done.returncode != 0
    assert said in done.stderr


def test_the_catalog_writer_takes_what_it_writes(tmp_path):
    spec = importlib.util.spec_from_file_location(
        "generator", ROOT / "release" / "generate_wasiverse_manifest.py"
    )
    assert spec and spec.loader
    generator = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(generator)
    done, out = _run(tmp_path, {"awk.wasm": b"awk"})
    assert done.returncode == 0, done.stderr
    (row,) = generator._collect_cwasm_entries("awk", "plain", "awk", out, False)
    assert (row["platform"], row["cpu_profile"]) == ("linux-aarch64", "portable")
    assert row["asset_name"] == "awk-linux-aarch64-portable.cwasm.zst"
