"""Every catalog program's first manual example, run by name through the command, Python, Node,
Bun and Rust against one store.

The store is made with no request: the guests this tree built are installed from their folder and
the Python set it staged is linked in place. A program whose files this tree has not built is
skipped, by name, and the summary says how many ran and how many were skipped; with none run it
begins `PROGRAMS SKIPPED` and never claims a pass. Each surface's exit code, stdout and stderr
must equal the command's byte for byte, and the command's must equal its recorded output.

Two variables turn a gap into a failure, and they say different things. Where
`WASIVERSE_REQUIRE_PROGRAM_CASES` is `1`, as in CI, Python's case must run on every surface: a
Python set that is not staged, or a surface that is absent, fails the run. Where
`WASIVERSE_REQUIRE_BUILT_GUESTS` is `1`, as in the release, every guest was just built here, so
a program whose files are missing fails at once instead of being skipped.

A machine whose own build of a program differs from the build the catalog pins (another
system, another toolchain) cannot install that build under the built-in catalog's pins. Where
`WASIVERSE_BUILT_PROGRAMS` is `1` and a built file differs from its pin, each surface is given
the catalog pinned to the files under `build/guests`, through its own option for a catalog of
the caller's, and the summary says so. A run that requires every surface never takes it: there a
difference fails. Where the bytes equal the pins, the built-in catalog is used, as without the
switch, and a run without the switch, the release's among them, is unchanged by it.
"""

from __future__ import annotations

import hashlib
import os
import re
import shutil
import subprocess
import sys
import tempfile
import tomllib
from collections.abc import Callable
from pathlib import Path

REPO_ROOT = Path(__file__).resolve().parent.parent
if str(REPO_ROOT) not in sys.path:
    sys.path.insert(0, str(REPO_ROOT))

from tests._fixtures import (  # noqa: E402
    GUESTS_DIR,
    REQUIRE_BUILT_GUESTS,
    TEST_ARTIFACTS_DIR,
)
from tests._install import built_command, built_example  # noqa: E402
from tests.first_examples import (  # noqa: E402
    MANIFEST,
    PYTHON_STAGED,
    command_argv,
    command_env,
    expected,
    first_example,
    missing_files,
    programs,
    stage,
)
from tests.manual_examples import FIXTURES_DIR, GUEST_FOLDER, Example  # noqa: E402

REQUIRE = "WASIVERSE_REQUIRE_PROGRAM_CASES"
BUILT = "WASIVERSE_BUILT_PROGRAMS"
SURFACES = ("python", "node", "bun", "command", "rust")
DRIVER = REPO_ROOT / "conformance" / "program_driver.mjs"
GRANT = f"{FIXTURES_DIR}:{GUEST_FOLDER}"

PYTHON_RUN = """
import sys, wasiverse
argv = sys.argv[2:]
grant = wasiverse.Grant(sys.argv[1], "{guest}")
done = wasiverse.run(argv[0], argv[1:], grants=[grant])
sys.stdout.buffer.write(done.stdout)
sys.stderr.buffer.write(done.stderr)
sys.stdout.flush()
raise SystemExit(125 if done.exit_code is None else done.exit_code)
"""

# Run before Python's case where the catalog is pinned to the built programs: the library's
# catalog takes the digests of the files under build/guests, as its own tests' does.
PYTHON_PINNED = """
import sys
sys.path.insert(0, {repo!r})
from wasiverse import _artifacts
from tests._fixtures import GUESTS_DIR, _catalog_of
_pinned = _catalog_of(GUESTS_DIR, _artifacts._catalog())
_artifacts._catalog = lambda: _pinned
"""

# A program file's table in the catalog, or a program's, each starting a part of the text.
TABLE = re.compile(r"(?m)^(?=\[\[programs(?:\.files)?\]\]$)")
PINS = ("sha256", "size_bytes", "compressed_sha256", "compressed_size_bytes")

Outcome = tuple[int, bytes, bytes]
Surface = Callable[[Example], list[str]]


def _surfaces(command: Path, store: Path) -> dict[str, Surface]:
    """The command line that runs an example through each surface that is present here. The
    surfaces built in release come first, so a guest's compiled module is in the shared cache
    before the command and the Rust example, built for debugging, look for it."""
    surfaces: dict[str, Surface] = {
        "python": lambda ex: [
            sys.executable,
            "-c",
            PYTHON_RUN.format(guest=GUEST_FOLDER),
            str(FIXTURES_DIR),
            *ex.argv,
        ],
    }
    addon = REPO_ROOT / "crates" / "wasiverse-node" / "wasiverse.node"
    for runtime in ("node", "bun"):
        found = shutil.which(runtime)
        if found is None or not addon.is_file():
            print(f"skip {runtime}: {runtime} or the addon (wasiverse.node) is absent")
            continue
        surfaces[runtime] = lambda ex, rt=found: [rt, str(DRIVER), "--grant", GRANT, *ex.argv]
    surfaces["command"] = lambda ex: command_argv(command, store, ex)
    rust = built_example("run_program")
    surfaces["rust"] = lambda ex: [str(rust), "--grant", GRANT, *ex.argv]
    return surfaces


def _digest(path: Path) -> tuple[str, int] | None:
    if not path.is_file():
        return None
    data = path.read_bytes()
    return hashlib.sha256(data).hexdigest(), len(data)


def _file_pins(table: str, guests: Path, python_set: Path | None) -> dict[str, str | int]:
    """The pins of one program file's table that the bytes under `guests` give: the unpacked
    file by its name in the store, and the release asset by its asset name. A file of Python's
    set is read from `python_set`, by the name it is staged under. A precompiled module, and a
    file not built, give none."""
    item = tomllib.loads(table.split("\n", 1)[1])
    if item.get("role") == "cwasm":
        return {}
    local = str(item["local_path"])
    name = local.rsplit("/", 1)[-1]
    found: dict[str, str | int] = {}
    if local.startswith("python/"):
        asset = str(item.get("asset_name", name))
        staged = None if python_set is None else python_set / PYTHON_STAGED.get(asset, asset)
        if staged is not None and (raw := _digest(staged)) is not None:
            found["sha256"], found["size_bytes"] = raw
        return {k: v for k, v in found.items() if item.get(k) != v}
    if (raw := _digest(guests / name)) is not None:
        found["sha256"], found["size_bytes"] = raw
    asset = str(item.get("asset_name", name))
    if asset != name and (packed := _digest(guests / asset)) is not None:
        found["compressed_sha256"], found["compressed_size_bytes"] = packed
    return {k: v for k, v in found.items() if item.get(k) != v}


def repinned(text: str, guests: Path, python_set: Path | None = None) -> tuple[str, list[str]]:
    """The catalog `text` with each program file found under `guests`, or in the staged
    `python_set`, pinned to the bytes there, and the files whose pins that changed. Every other
    line is kept as it is."""
    parts = TABLE.split(text)
    changed: list[str] = []
    for i, part in enumerate(parts):
        if not part.startswith("[[programs.files]]"):
            continue
        for key, value in _file_pins(part, guests, python_set).items():
            literal = f'"{value}"' if isinstance(value, str) else str(value)
            part, n = re.subn(rf"(?m)^{key} = .*$", f"{key} = {literal}", part)
            if n != 1:
                raise AssertionError(f"a program file's table has {n} {key} lines:\n{part}")
            local = str(tomllib.loads(part.split("\n", 1)[1])["local_path"])
            if local not in changed:
                changed.append(local)
        parts[i] = part
    return "".join(parts), changed


def catalog_for_built(work: Path) -> Path | None:
    """The catalog pinned to the programs under build/guests, written in `work`, where the
    switch asks for it and a built file differs from its pin; `None` keeps the built-in one."""
    if os.environ.get(BUILT) != "1":
        return None
    text, changed = repinned(MANIFEST.read_text(encoding="utf-8"), GUESTS_DIR, TEST_ARTIFACTS_DIR)
    if not changed:
        return None
    if os.environ.get(REQUIRE) == "1":
        raise AssertionError(
            f"{REQUIRE}=1 and the built programs differ from the catalog's pins: "
            f"{', '.join(changed)}"
        )
    print(f"catalog pinned to build/guests: {', '.join(changed)} differ from the built-in pins")
    path = work / "catalog.toml"
    path.write_text(text, encoding="utf-8")
    return path


def pinned_surfaces(surfaces: dict[str, Surface], catalog: Path) -> dict[str, Surface]:
    """Each surface with the catalog given through its own option for one of the caller's: the
    command's `--catalog`, the Rust example's `--manifest` (the front door made from its parts),
    and the Python library's catalog, which it passes to its native module. A surface with no
    such option is skipped, by name."""
    given: dict[str, Surface] = {}
    pinned = PYTHON_PINNED.format(repo=str(REPO_ROOT))
    for name, argv in surfaces.items():
        if name == "command":
            given[name] = lambda ex, f=argv: [*f(ex)[:2], "--catalog", str(catalog), *f(ex)[2:]]
        elif name == "rust":
            given[name] = lambda ex, f=argv: [f(ex)[0], "--manifest", str(catalog), *f(ex)[1:]]
        elif name == "python":
            given[name] = lambda ex, f=argv: [*f(ex)[:2], pinned + f(ex)[2], *f(ex)[3:]]
        else:
            print(f"skip {name}: its driver takes no catalog of the caller's")
    return given


def stage_argv(command: Path, store: Path, program: str, catalog: Path) -> list[str]:
    """The command line that installs `program` from build/guests under `catalog`."""
    return [
        str(command),
        "download",
        "--catalog",
        str(catalog),
        "--store",
        str(store),
        "--from",
        str(GUESTS_DIR),
        program,
    ]


def _stage(command: Path, store: Path, program: str, catalog: Path | None) -> None:
    """Put `program` in `store`: as the built-in catalog pins it, or as `catalog` does. The
    Python set is not under build/guests, so its pins are the same in both."""
    if catalog is None or program == "python":
        stage(command, store, program)
        return
    argv = stage_argv(command, store, program, catalog)
    done = subprocess.run(argv, env=command_env(), capture_output=True, stdin=subprocess.DEVNULL)
    assert done.returncode == 0, done.stderr.decode()


def summary(ran: list[str], skipped: list[str], surfaces: list[str], pinned: bool = False) -> str:
    """The last line: never a pass over nothing, and never a pass of the built-in catalog's
    pins when the run was given the built programs' own."""
    through = ", ".join(surfaces)
    if pinned:
        through += ", against the catalog pinned to build/guests"
    if not ran:
        return f"PROGRAMS SKIPPED: no program ran; this tree has not built {', '.join(skipped)}."
    line = f"PROGRAMS PASS: {len(ran)} programs ({', '.join(ran)}), each through {through}"
    if skipped:
        return f"{line}; {len(skipped)} skipped ({', '.join(skipped)})."
    return f"{line}."


def required_missing(skipped: list[str], surfaces: list[str]) -> str | None:
    """Why a run that must run Python's case on every surface fails; `None` when it may go on."""
    if os.environ.get(REQUIRE) != "1":
        return None
    absent = [s for s in SURFACES if s not in surfaces]
    if "python" in skipped:
        return f"{REQUIRE}=1 and the Python set is not staged under build/artifacts"
    if absent:
        return f"{REQUIRE}=1 and these surfaces are absent: {', '.join(absent)}"
    return None


def _outcome(argv: list[str], env: dict[str, str], cwd: Path) -> Outcome:
    done = subprocess.run(argv, env=env, cwd=cwd, capture_output=True, stdin=subprocess.DEVNULL)
    return done.returncode, done.stdout, done.stderr


def run_program_cases() -> int:
    """Run every staged program's case on every surface; return the number of programs run."""
    recorded = expected()
    command = built_command()
    ran: list[str] = []
    skipped: list[str] = []
    with tempfile.TemporaryDirectory(prefix="wasiverse-programs-") as tmp:
        work = Path(tmp)
        store = work / "store"
        env = command_env()
        env["WASIVERSE_STORE"] = str(store)
        surfaces = _surfaces(command, store)
        catalog = catalog_for_built(work)
        if catalog is not None:
            surfaces = pinned_surfaces(surfaces, catalog)
        for prog in programs():
            name = str(prog["name"])
            missing = missing_files(name)
            if missing and os.environ.get(REQUIRE_BUILT_GUESTS) == "1":
                # The guests were just built here, so a missing one is a broken build.
                raise AssertionError(f"program {name}: {', '.join(missing)} is missing")
            if missing:
                print(f"skip {name}: this tree has not built {', '.join(missing)}")
                skipped.append(name)
                continue
            _stage(command, store, name, catalog)
            ex = first_example(name)
            want = recorded[name]
            want_outcome = (
                want["exit_code"],
                str(want["stdout"]).encode(),
                str(want["stderr"]).encode(),
            )
            for surface, argv in surfaces.items():
                got = _outcome(argv(ex), env, work)
                if got != want_outcome:
                    raise AssertionError(
                        f"program {name} through {surface}: {got!r} != recorded {want_outcome!r}"
                    )
            ran.append(name)
        print(summary(ran, skipped, list(surfaces), pinned=catalog is not None))
        refusal = required_missing(skipped, list(surfaces))
        if refusal is not None:
            raise AssertionError(refusal)
    return len(ran)
