"""A snapshot saved by one library loads in another.

Python, Node, Bun, and Rust each write and read a snapshot file through the same engine, so a file
one of them saves is a file the others load. These checks hold that from outside. Python makes a
snapshot of the Python program and saves it; Node, Bun where it is installed, and a small Rust
driver load the file, read its origin, and start a run and a session from it whose output shows
the saved state came across. Then the other way: Node, Bun, or Rust makes and saves a snapshot,
and Python loads it.

The origin is compared field by field, the time it was made included, so the file carried the
whole record and not only the memory. Each JavaScript runtime, and the Rust driver, runs in a
child process with the same store and compile cache as the Python side.

A second snapshot, made from a session that started from the first, carries the fields the first
leaves empty: it was made from a session, and it names its parent's memory.

The checks need the staged Python set and the addon, and are skipped where either is absent, or
where the runtime is. Where `WASIVERSE_REQUIRE_JAVASCRIPT` is 1, as in the job that builds the
addon and installs Bun, a missing runtime or addon is a failure. The Rust checks need only the
staged Python set, and build their driver from this tree.
"""

from __future__ import annotations

import json
import os
import subprocess
from pathlib import Path
from typing import Any

import pytest
import wasiverse

from tests_wasiverse._fixtures import (
    REPO_ROOT,
    TEST_ARTIFACTS_DIR,
    TEST_CACHE_DIR,
    _wasiverse_test_env,
    artifacts_ready,
    require_javascript,
)
from tests_wasiverse._install import EXE, clean_env

__all__ = ["_wasiverse_test_env", "artifacts_ready"]

PACKAGE = REPO_ROOT / "crates" / "wasiverse-node"
ENTRY = PACKAGE / "index.mjs"
ADDON = PACKAGE / "wasiverse.node"

# The origin's fields as Python names them, beside the names Node gives the same field.
ORIGIN_FIELDS = {
    "program": "program",
    "made_from": "madeFrom",
    "code": "code",
    "code_sha256": "codeSha256",
    "code_fuel_used": "codeFuelUsed",
    "memory_bytes": "memoryBytes",
    "memory_sha256": "memorySha256",
    "home": "home",
    "sandbox_paths": "sandboxPaths",
    "env_names": "envNames",
    "wasm_sha256": "wasmSha256",
    "library_sha256": "librarySha256",
    "wasiverse_version": "wasiverseVersion",
    "made_at": "madeAt",
    "parent_memory_sha256": "parentMemorySha256",
}

# What a JavaScript child prints of a snapshot's origin: every field, by Python's name.
ORIGIN_OF = (
    "const originOf = (s) => ({"
    + ", ".join(f"{py}: s.origin.{js}" for py, js in ORIGIN_FIELDS.items())
    + "});\n"
)

# Python's code, which leaves a value only a snapshot can carry into another process.
PYTHON_CODE = "import json\nCARRIED = [7, 11]\n"
# Node's code, likewise.
NODE_CODE = "import json\nCARRIED = {'from': 'node'}\n"
# Rust's code, likewise.
RUST_CODE = "import json\nCARRIED = {'from': 'rust'}\n"


# Set to "1" where Node, Bun, and the addon are always there: a skip for any is then a failure.


def runtime(name: str) -> str:
    """The path of Node, or of Bun, which `WASIVERSE_BUN` may name; skip where it is absent, or
    fail where the environment requires it."""
    return require_javascript(name)


def run_js(exe: str, tmp_path: Path, body: str) -> Any:
    """Run `body` as an async module in a child of `exe`, with the package as `api`, and return
    the JSON value it returns."""
    script = tmp_path / "child.mjs"
    script.write_text(
        f"import * as api from {json.dumps(ENTRY.as_uri())};\n"
        + ORIGIN_OF
        + f"const out = await (async () => {{\n{body}\n}})();\n"
        + "process.stdout.write(JSON.stringify(out));\n",
        encoding="utf-8",
    )
    env = clean_env(
        WASIVERSE_STORE=str(TEST_ARTIFACTS_DIR),
        WASIVERSE_CACHE=str(TEST_CACHE_DIR),
    )
    done = subprocess.run(
        [exe, str(script)],
        env=env,
        cwd=tmp_path,
        capture_output=True,
        stdin=subprocess.DEVNULL,
        check=False,
    )
    assert done.returncode == 0, done.stderr.decode()
    return json.loads(done.stdout)


def run_rust(tmp_path: Path, *args: str) -> Any:
    """Build the Rust snapshot driver (a no-op when it is fresh), run it with `args`, and return
    the JSON value it prints."""
    subprocess.run(
        ["cargo", "build", "-q", "-p", "wasiverse-tools", "--bin", "snapshot_driver"],
        cwd=REPO_ROOT,
        check=True,
        env={**os.environ, "CARGO_BUILD_JOBS": "2"},
    )
    exe = REPO_ROOT / "target" / "debug" / f"snapshot_driver{EXE}"
    env = clean_env(
        WASIVERSE_STORE=str(TEST_ARTIFACTS_DIR),
        WASIVERSE_CACHE=str(TEST_CACHE_DIR),
    )
    done = subprocess.run(
        [str(exe), *args],
        env=env,
        cwd=tmp_path,
        capture_output=True,
        stdin=subprocess.DEVNULL,
        check=False,
    )
    assert done.returncode == 0, done.stderr.decode()
    return json.loads(done.stdout)


def python_origin(snapshot: wasiverse.Snapshot) -> dict[str, Any]:
    """The origin's fields as JSON would carry them."""
    origin = snapshot.origin
    return {
        name: list(value) if isinstance(value, tuple) else value
        for name in ORIGIN_FIELDS
        for value in [getattr(origin, name)]
    }


@pytest.mark.parametrize("surface", ["node", "bun"])
def test_a_snapshot_python_saved_loads_in_javascript(
    surface: str, artifacts_ready: Path, tmp_path: Path
) -> None:
    exe = runtime(surface)
    made = wasiverse.make_snapshot("python", PYTHON_CODE)
    file = tmp_path / "from-python.snapshot"
    made.save(file)
    with wasiverse.open_session("python", snapshot=made) as session:
        session.run("CARRIED.append(13)")
        later = session.snapshot()
    later_file = tmp_path / "from-a-python-session.snapshot"
    later.save(later_file)

    out = run_js(
        exe,
        tmp_path,
        f"""const snapshot = api.Snapshot.load({json.dumps(str(file))});
        snapshot.check();
        const done = api.run("python", ["-c", "print(sum(CARRIED))"], {{ snapshot }});
        const session = api.openSession("python", {{ snapshot }});
        const turn = session.run("print(json.dumps(CARRIED))");
        session.close();
        const later = api.Snapshot.load({json.dumps(str(later_file))});
        later.check();
        const after = api.run("python", ["-c", "print(sum(CARRIED))"], {{ snapshot: later }});
        return {{
          origin: originOf(snapshot),
          run: [done.exitCode, done.stdout.toString(), done.snapshotMemorySha256],
          turn: [turn.exitCode, turn.stdout.toString()],
          later: originOf(later),
          after: [after.exitCode, after.stdout.toString()],
        }};""",
    )
    assert out["origin"] == python_origin(made)
    assert out["origin"]["made_from"] == "code" and out["origin"]["code"] == PYTHON_CODE
    assert out["run"] == [0, "18\n", made.origin.memory_sha256]
    assert out["turn"] == [0, "[7, 11]\n"]
    assert out["later"] == python_origin(later)
    assert out["later"]["made_from"] == "session"
    assert out["later"]["parent_memory_sha256"] == made.origin.memory_sha256
    assert out["after"] == [0, "31\n"]


@pytest.mark.parametrize("surface", ["node", "bun"])
def test_a_snapshot_javascript_saved_loads_in_python(
    surface: str, artifacts_ready: Path, tmp_path: Path
) -> None:
    exe = runtime(surface)
    file = tmp_path / f"from-{surface}.snapshot"
    later_file = tmp_path / f"from-a-{surface}-session.snapshot"
    out = run_js(
        exe,
        tmp_path,
        f"""const snapshot = api.makeSnapshot("python", {{ code: {json.dumps(NODE_CODE)} }});
        snapshot.save({json.dumps(str(file))});
        const session = api.openSession("python", {{ snapshot }});
        session.run("CARRIED['later'] = True");
        const later = session.snapshot();
        session.close();
        later.save({json.dumps(str(later_file))});
        return {{ first: originOf(snapshot), later: originOf(later) }};""",
    )

    loaded = wasiverse.Snapshot.load(file)
    loaded.check()
    assert python_origin(loaded) == out["first"]
    assert loaded.origin.made_from == "code" and loaded.origin.code == NODE_CODE
    done = wasiverse.run("python", ["-c", "print(CARRIED['from'])"], snapshot=loaded)
    assert (done.exit_code, done.stdout) == (0, b"node\n")
    assert done.snapshot_memory_sha256 == loaded.origin.memory_sha256
    with wasiverse.open_session("python", snapshot=loaded) as session:
        turn = session.run("print(json.dumps(CARRIED))")
    assert (turn.exit_code, turn.stdout) == (0, b'{"from": "node"}\n')

    later = wasiverse.Snapshot.load(later_file)
    later.check()
    assert python_origin(later) == out["later"]
    assert later.origin.made_from == "session"
    assert later.origin.parent_memory_sha256 == loaded.origin.memory_sha256
    after = wasiverse.run("python", ["-c", "print(CARRIED['later'])"], snapshot=later)
    assert (after.exit_code, after.stdout) == (0, b"True\n")


def test_a_snapshot_python_saved_loads_in_rust(artifacts_ready: Path, tmp_path: Path) -> None:
    made = wasiverse.make_snapshot("python", PYTHON_CODE)
    file = tmp_path / "from-python.snapshot"
    made.save(file)

    out = run_rust(tmp_path, "load", str(file), "print(sum(CARRIED))", "print(json.dumps(CARRIED))")
    assert out["origin"] == python_origin(made)
    assert out["origin"]["made_from"] == "code" and out["origin"]["code"] == PYTHON_CODE
    assert out["run"] == [0, "18\n", made.origin.memory_sha256]
    assert out["turn"] == [0, "[7, 11]\n"]


def test_a_snapshot_rust_saved_loads_in_python(artifacts_ready: Path, tmp_path: Path) -> None:
    file = tmp_path / "from-rust.snapshot"
    out = run_rust(tmp_path, "make", str(file), RUST_CODE)

    loaded = wasiverse.Snapshot.load(file)
    loaded.check()
    assert python_origin(loaded) == out["origin"]
    assert loaded.origin.made_from == "code" and loaded.origin.code == RUST_CODE
    done = wasiverse.run("python", ["-c", "print(CARRIED['from'])"], snapshot=loaded)
    assert (done.exit_code, done.stdout) == (0, b"rust\n")
    assert done.snapshot_memory_sha256 == loaded.origin.memory_sha256
    with wasiverse.open_session("python", snapshot=loaded) as session:
        turn = session.run("print(json.dumps(CARRIED))")
    assert (turn.exit_code, turn.stdout) == (0, b'{"from": "rust"}\n')
