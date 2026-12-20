"""Check that shipped binaries were built without the test switches.

    python3 -I release/no_test_feature.py <file>...

A build with the cargo feature `test-switches` has switches made for tests alone, such as the
one that lets a catalog of the caller's own put compiled code into a compile cache. A Node addon
built with `test-panic` can be made to panic by a check. Each switch has a name a build without
its feature holds nowhere, so each binary is read for every name.
Each binary must also hold the core's refusal of a compiled program the built-in catalog does
not pin, which a build with the feature compiles out, so a switch the names miss is still seen.

Each file is one of three kinds. A wheel (`.whl`) is read for each extension module it holds. An
npm package (`.tgz`) is read for each `.node` addon it holds. Any other file is read whole, as the
packed command. A wheel or package that holds no binary to read fails, since nothing was checked.

Prints one line per binary read. Exits 1 when a binary holds a name or lacks the refusal, or a
package holds no binary, and 2 when a file cannot be read. Standard library only, and Python 3.9
or later.
"""

from __future__ import annotations

import sys
import tarfile
import zipfile
from pathlib import Path

# The name of each test switch, as a build with the feature holds it: the command's option, the
# Python extension's download and its lists of ending words, any reset of the process's counters,
# and the Node addon's key for a test catalog and its mark that it has the switches. Then the Node
# addon's function that plants a panic, and the panic's own words, which only `test-panic`
# compiles in. A new switch gets onto this list when it is put under a feature: the release tests
# count every use of each feature in the sources, by file, and fail on a count they do not know
# until its name is here and the count is recorded.
NAMES = (
    b"test-catalog-modules",
    b"test_catalog_modules",
    b"native_ending_words",
    b"reset_stats_for_test",
    b"testCatalogPath",
    b"TEST_SWITCHES",
    b"plantPanic",
    b"a panic planted at",
)
# The core's refusal of a compiled program the built-in catalog does not pin. Only a build without
# the feature compiles it in, so its absence shows the feature as no name in the list can.
GATE = b"; only its own are installed"
# The members of a wheel that are code the interpreter loads.
EXTENSIONS = (".so", ".pyd", ".dylib", ".dll")


class Unreadable(Exception):
    """A file named for checking could not be read."""


def binaries(path: Path) -> list[tuple[str, bytes]]:
    """Each binary `path` holds, by a name for it, with its bytes."""
    name = path.name
    try:
        if name.endswith(".whl"):
            with zipfile.ZipFile(path) as wheel:
                return [
                    (f"{name}!{member}", wheel.read(member))
                    for member in wheel.namelist()
                    if member.endswith(EXTENSIONS)
                ]
        if name.endswith(".tgz"):
            found = []
            with tarfile.open(path, "r:gz") as package:
                for member in package.getmembers():
                    if member.isfile() and member.name.endswith(".node"):
                        data = package.extractfile(member)
                        assert data is not None
                        found.append((f"{name}!{member.name}", data.read()))
            return found
        return [(name, path.read_bytes())]
    except (OSError, zipfile.BadZipFile, tarfile.TarError) as error:
        raise Unreadable(f"{path}: {error}") from error


def check(paths: list[Path]) -> tuple[list[str], list[str]]:
    """The lines for binaries that passed, and the failures."""
    passed, failed = [], []
    for path in paths:
        found = binaries(path)
        if not found:
            failed.append(f"{path} holds no binary to check")
        for label, data in found:
            held = [name.decode() for name in NAMES if name in data]
            if held:
                failed.append(f"{label} holds {', '.join(held)}: it was built with test switches")
            elif GATE not in data:
                failed.append(
                    f"{label} lacks the core's refusal of a compiled program the built-in catalog "
                    "does not pin: it was built with test switches"
                )
            else:
                passed.append(f"{label}: built without the test switches")
    return passed, failed


def main(argv: list[str] | None = None) -> int:
    args = sys.argv[1:] if argv is None else argv
    if not args or any(a.startswith("-") for a in args):
        print(__doc__.split("\n\n")[1].strip(), file=sys.stderr)
        return 2
    try:
        passed, failed = check([Path(a) for a in args])
    except Unreadable as error:
        print(f"ERROR: cannot read {error}", file=sys.stderr)
        return 2
    for line in passed:
        print(line)
    for line in failed:
        print(f"ERROR: {line}", file=sys.stderr)
    return 1 if failed else 0


if __name__ == "__main__":
    sys.exit(main())
