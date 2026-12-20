"""The first example of each catalog program's own manual, and a store that holds the program,
made with no request: the guests this tree built are installed from their folder, and the Python
set this tree staged is linked in place.

The command's output for each example is recorded once in `expected/first_examples.json`; the
checks hold the command to it, and the conformance suite holds every library to the command.
"""

from __future__ import annotations

import json
import os
import subprocess
import tomllib
from collections.abc import Iterable
from pathlib import Path

from tests._fixtures import (
    GUESTS_DIR,
    REPO_ROOT,
    REQUIRE_BUILT_GUESTS,
    REQUIRE_TREE_SET,
    TEST_ARTIFACTS_DIR,
    TEST_CACHE_DIR,
    absent,
)
from tests.manual_examples import (
    FIXTURES_DIR,
    GUEST_FOLDER,
    Example,
    parse_examples,
    read_manual,
)

MANIFEST = REPO_ROOT / "crates" / "wasiverse-catalog" / "artifacts.toml"
EXPECTED = Path(__file__).resolve().parent / "expected" / "first_examples.json"

# The Python set's files as this tree stages them, by their release asset names. The catalog says
# which of them a store holds: a release's catalog pins the notices, and the tree's own need not.
PYTHON_STAGED = {
    "python-snapshot.wasm": "python-snapshot.wasm",
    "python.wasm": "python.wasm",
    "python-stdlib.zip": "python-stdlib.zip",
    "python-MANIFEST": "MANIFEST",
    "python-SHA256SUMS": "SHA256SUMS",
    "python-notices.zip": "python-notices.zip",
}


def _manifest() -> dict[str, object]:
    return dict(tomllib.loads(MANIFEST.read_text(encoding="utf-8")))


def programs() -> list[dict[str, object]]:
    """Every program of the built-in catalog, in the manifest's order."""
    found = _manifest()["programs"]
    assert isinstance(found, list)
    return [dict(p) for p in found]


def release_tag() -> str:
    return str(_manifest()["release_tag"])


def first_example(program: str) -> Example:
    """The first example of the manual the program's own name opens."""
    for prog in programs():
        if prog["name"] == program:
            manuals = prog["manuals"]
            assert isinstance(manuals, dict)
            file = str(manuals[program])
            return parse_examples(file, read_manual(file))[0]
    raise KeyError(program)


def asset_names(program: str) -> list[str]:
    """The release files of one program, as the release names them."""
    for prog in programs():
        if prog["name"] == program:
            files = prog["files"]
            assert isinstance(files, list)
            return [str(f["asset_name"]) for f in files if f["role"] != "cwasm"]
    raise KeyError(program)


NOTICES_ZIP = "build/artifacts/python-notices.zip"
PACK_NOTICES = (
    "uv run --no-project python -I release/pack_python_notices.py "
    f"build/artifacts/LICENSES {NOTICES_ZIP}"
)


def missing_files(program: str) -> list[str]:
    """The files of `program` this tree has not built or staged: empty when it can be run."""
    if program == "python":
        return [
            f"build/artifacts/{PYTHON_STAGED[asset]}"
            for asset in asset_names(program)
            if not (TEST_ARTIFACTS_DIR / PYTHON_STAGED[asset]).is_file()
        ]
    return [f"build/guests/{n}" for n in asset_names(program) if not (GUESTS_DIR / n).is_file()]


def require_programs(programs: Iterable[str]) -> None:
    """Skip, naming each file of `programs` this tree has not built or staged; where the job
    staged the Python set or built the guests that are missing, fail instead."""
    missing = {program: missing_files(program) for program in programs}
    shown = [f for files in missing.values() for f in files]
    if not shown:
        return
    switches = [REQUIRE_TREE_SET] if missing.get("python") else []
    if any(files for program, files in missing.items() if program != "python"):
        switches.append(REQUIRE_BUILT_GUESTS)
    why = f"not built or staged: {', '.join(shown)}"
    if NOTICES_ZIP in shown:
        # A build of the Python set leaves the notices as a folder, which one command packs.
        why += f" (pack the notices with `{PACK_NOTICES}`)"
    absent(why, *switches)


def _local_paths(program: str) -> dict[str, str]:
    """Where a store keeps each file of `program`. A precompiled module is kept in the cache of
    compiled modules, not in a store."""
    for prog in programs():
        if prog["name"] == program:
            files = prog["files"]
            assert isinstance(files, list)
            return {
                str(f["asset_name"]): str(f["local_path"]) for f in files if f["role"] != "cwasm"
            }
    raise KeyError(program)


def stage(command: Path, store: Path, program: str) -> None:
    """Put `program` in `store` with no request. A guest is installed by the command from the
    folder of built guests, which checks each pin; the Python set is linked where the store keeps
    it, since copying it would cost hundreds of megabytes, and the run checks its pins. The link
    is a hard link where the file system allows one, because the Python library will not open a
    store file through a symbolic link."""
    if program == "python":
        base = store / release_tag()
        for asset, local in _local_paths(program).items():
            target = base / local
            target.parent.mkdir(parents=True, exist_ok=True)
            if not target.exists():
                source = TEST_ARTIFACTS_DIR / PYTHON_STAGED[asset]
                try:
                    os.link(source, target)
                except OSError:
                    target.symlink_to(source)
        return
    done = subprocess.run(
        [str(command), "download", "--store", str(store), "--from", str(GUESTS_DIR), program],
        env=command_env(),
        capture_output=True,
        stdin=subprocess.DEVNULL,
    )
    assert done.returncode == 0, done.stderr.decode()


def command_env() -> dict[str, str]:
    """The environment the command runs in: no store or mirror of the machine's own, no
    download, and the tests' warmed compiled-module cache. The cache folder is its owner's alone:
    the command and the bindings refuse one that others can read, and would then compile every
    module again, in memory, on every run."""
    drop = ("WASIVERSE_STORE", "WASIVERSE_BASE_URL")
    env = {k: v for k, v in os.environ.items() if k not in drop}
    TEST_CACHE_DIR.mkdir(parents=True, exist_ok=True)
    try:
        os.chmod(TEST_CACHE_DIR, 0o700)
    except OSError:
        pass
    env["WASIVERSE_CACHE"] = str(TEST_CACHE_DIR)
    env["WASIVERSE_NO_DOWNLOAD"] = "1"
    return env


def command_argv(command: Path, store: Path, ex: Example) -> list[str]:
    """The command line that runs `ex` against `store`, the manual's fixtures granted read-only
    where the manual reads them, and no download."""
    return [
        str(command),
        "run",
        "--no-download",
        "--store",
        str(store),
        "--grant",
        f"{FIXTURES_DIR}:{GUEST_FOLDER}",
        *ex.argv,
    ]


def expected() -> dict[str, dict[str, object]]:
    """The command's recorded output for each program's first example."""
    return dict(json.loads(EXPECTED.read_text(encoding="utf-8")))


def as_record(ex: Example, status: int | None, stdout: bytes, stderr: bytes) -> dict[str, object]:
    return {
        "argv": list(ex.argv),
        "exit_code": status,
        "stdout": stdout.decode("utf-8"),
        "stderr": stderr.decode("utf-8"),
    }
