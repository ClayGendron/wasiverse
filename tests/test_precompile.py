"""Every program is compiled for one platform, and a program that is not fails the whole step."""

from __future__ import annotations

import hashlib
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
    folder.mkdir(exist_ok=True)
    for name, data in programs.items():
        (folder / name).write_bytes(data)
    argv = [sys.executable, "-I", str(ROOT / "release" / "precompile.py")]
    argv += ["--command", str(command), "--platform", platform]
    more = tmp_path / "more"
    more.mkdir(exist_ok=True)
    (more / "sed.wasm").write_bytes(b"sed")
    argv += ["--programs", str(folder), "--programs", str(more), "--out", str(tmp_path / "out")]
    return subprocess.run(argv, capture_output=True, text=True), tmp_path / "out"


pytestmark = [
    pytest.mark.skipif(sys.platform == "win32", reason="the stand-in command is a POSIX script"),
    pytest.mark.skipif(shutil.which("zstd") is None, reason="zstd is not installed"),
]


def test_each_program_is_compiled_for_the_platform_and_compressed(tmp_path):
    done, out = _run(tmp_path, {"awk.wasm": b"awk", "jq.wasm": b"jq", "notes.txt": b"no"})
    assert done.returncode == 0, done.stderr
    names = [f"{p}-linux-aarch64-portable.cwasm" for p in ("awk", "jq", "sed")]
    assert sorted(f.name for f in out.iterdir()) == sorted(
        n + end for n in names for end in (".json", ".zst")
    )
    for name, program in zip(names, (b"awk", b"jq", b"sed"), strict=True):
        unpacked = subprocess.run(
            ["zstd", "-dc", str(out / f"{name}.zst")], capture_output=True, check=True
        ).stdout
        assert unpacked == program + b"aarch64-unknown-linux-gnu"
        said = json.loads((out / f"{name}.json").read_text())
        assert said["cpu_profile"] == "portable"
        assert said["program_sha256"] == hashlib.sha256(program).hexdigest()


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
    for platform in generator.REQUIRED_CWASM_PLATFORMS:
        done, out = _run(tmp_path, {"awk.wasm": b"awk"}, platform)
        assert done.returncode == 0, done.stderr
    pinned = hashlib.sha256(b"awk").hexdigest()
    rows = generator._collect_cwasm_entries("awk", "plain", "awk", pinned, out)
    assert {r["platform"] for r in rows} == set(generator.REQUIRED_CWASM_PLATFORMS)
