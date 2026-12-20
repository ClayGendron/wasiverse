"""Read the program manuals in the catalog crate, check their shape, and run their examples.

A manual is plain text in seven sections, each headed by its name in capitals on its own line.
Its EXAMPLES section holds examples laid out so that they can be run:

        $ rev /examples/words.txt
        ahpla
        [exit 0]

The `$` line is a shell command line. Its first word is the name invoked; the rest are its
arguments. It may start with `printf '<text>' |`, and then `<text>` (with `\\n`, `\\t` and `\\\\`
expanded) is the standard input. The lines after it, up to the closing bracket line, are the exact
standard output, without the example's indent. The bracket line is the status: `[exit N]` for a
program that ends by itself, or `[stopped after N bytes]` for one that writes without end, whose
output is compared up to those N bytes and which is then stopped, as a reader that stops reading.

Every example runs through the Python host with the fixture folder granted read-only at
`/examples`, deterministic settings at the all-zero seed, and no working directory. Run as a script
it runs the examples of the named programs and prints how many it ran:

    python -m tests_wasiverse.manual_examples --programs utils --guests <folder> --floor 34
"""

from __future__ import annotations

import argparse
import re
import shlex
import sys
import tempfile
import threading
import tomllib
import zipfile
from collections.abc import Iterable
from dataclasses import dataclass
from pathlib import Path

REPO_ROOT = Path(__file__).resolve().parents[1]
MANUALS_DIR = REPO_ROOT / "crates" / "wasiverse-catalog" / "manuals"
FIXTURES_DIR = MANUALS_DIR / "examples"
MANIFEST_PATH = REPO_ROOT / "manifests" / "artifacts.toml"
CRATE_MANIFEST_PATH = REPO_ROOT / "crates" / "wasiverse-catalog" / "artifacts.toml"
SECTIONS = ("NAME", "SYNOPSIS", "DESCRIPTION", "OPTIONS", "DIFFERENCES", "EXIT STATUS", "EXAMPLES")
MAX_BYTES = 8192
MIN_EXAMPLES = 2
GUEST_FOLDER = "/examples"
SEED = bytes(32)

_STATUS_RE = re.compile(r"^\[(?:exit (\d+)|stopped after (\d+) bytes)\]$")


@dataclass(frozen=True)
class Example:
    """One runnable example: its line in the manual, what it runs, and what it must print."""

    file: str
    line: int
    argv: tuple[str, ...]
    stdin: bytes
    status: int | None
    stdout: bytes
    cap: int | None


def manual_map(path: Path = MANIFEST_PATH) -> dict[str, dict[str, str]]:
    """Return `{program: {name: manual file}}` from a manifest's `manuals` tables."""
    doc = tomllib.loads(path.read_text(encoding="utf-8"))
    return {str(p["name"]): dict(p.get("manuals", {})) for p in doc["programs"]}


def manual_digests(path: Path = MANIFEST_PATH) -> dict[str, str]:
    """Return `{manual file: SHA-256}` from a manifest's `manual_sha256` tables."""
    doc = tomllib.loads(path.read_text(encoding="utf-8"))
    out: dict[str, str] = {}
    for p in doc["programs"]:
        out.update(p.get("manual_sha256", {}))
    return out


def names_by_file(path: Path = MANIFEST_PATH) -> dict[str, set[str]]:
    """Return `{manual file: every name that maps to it}`."""
    out: dict[str, set[str]] = {}
    for names in manual_map(path).values():
        for name, file in names.items():
            out.setdefault(file, set()).add(name)
    return out


def headings(text: str) -> list[str]:
    """Return the section headings of a manual, in the order they appear."""
    return [line for line in text.split("\n") if line in SECTIONS]


def _section_body(text: str, name: str) -> list[tuple[int, str]]:
    lines = text.split("\n")
    out: list[tuple[int, str]] = []
    inside = False
    for idx, line in enumerate(lines, start=1):
        if line in SECTIONS:
            inside = line == name
            continue
        if inside:
            out.append((idx, line))
    return out


def _printf_text(fmt: str) -> bytes:
    out: list[str] = []
    i = 0
    while i < len(fmt):
        ch = fmt[i]
        if ch == "\\" and i + 1 < len(fmt) and fmt[i + 1] in "nt\\":
            out.append({"n": "\n", "t": "\t", "\\": "\\"}[fmt[i + 1]])
            i += 2
            continue
        if ch == "%" and fmt[i + 1 : i + 2] == "%":
            out.append("%")
            i += 2
            continue
        if ch in "\\%":
            raise ValueError(f"printf text {fmt!r} uses an escape the runner does not expand")
        out.append(ch)
        i += 1
    return "".join(out).encode("utf-8")


def _command(raw: str) -> tuple[tuple[str, ...], bytes]:
    words = shlex.split(raw)
    stdin = b""
    if len(words) >= 3 and words[0] == "printf" and words[2] == "|":
        stdin = _printf_text(words[1])
        words = words[3:]
    if not words:
        raise ValueError(f"no command in {raw!r}")
    return tuple(words), stdin


def parse_examples(file: str, text: str) -> list[Example]:
    """Parse every example of a manual's EXAMPLES section; raise `ValueError` on a bad layout."""
    body = _section_body(text, "EXAMPLES")
    examples: list[Example] = []
    i = 0
    while i < len(body):
        line_no, line = body[i]
        stripped = line.lstrip(" ")
        if not stripped.startswith("$ "):
            i += 1
            continue
        indent = line[: len(line) - len(stripped)]
        argv, stdin = _command(stripped[2:])
        out_lines: list[str] = []
        i += 1
        status: int | None = None
        cap: int | None = None
        closed = False
        while i < len(body):
            _, out = body[i]
            i += 1
            match = _STATUS_RE.match(out.strip())
            if match and out.startswith(indent):
                status = int(match.group(1)) if match.group(1) is not None else None
                cap = int(match.group(2)) if match.group(2) is not None else None
                closed = True
                break
            if out and not out.startswith(indent):
                raise ValueError(f"{file}:{line_no}: output line is not indented like its $ line")
            out_lines.append(out[len(indent) :])
        if not closed:
            raise ValueError(f"{file}:{line_no}: example has no [exit N] line")
        stdout = ("\n".join(out_lines) + "\n").encode("utf-8") if out_lines else b""
        examples.append(Example(file, line_no, argv, stdin, status, stdout, cap))
    return examples


def shape_errors(file: str, text: str, names: Iterable[str]) -> list[str]:
    """Return every way a manual breaks the shape: sections, bound, examples and their names."""
    errors: list[str] = []
    if headings(text) != list(SECTIONS):
        errors.append(f"{file}: sections are {headings(text)}, not {list(SECTIONS)}")
    size = len(text.encode("utf-8"))
    if size > MAX_BYTES:
        errors.append(f"{file}: {size} bytes, over the {MAX_BYTES}-byte bound")
    if "\r" in text or not text.endswith("\n"):
        errors.append(f"{file}: must use LF line ends and end with one")
    try:
        examples = parse_examples(file, text)
    except ValueError as exc:
        return [*errors, str(exc)]
    if len(examples) < MIN_EXAMPLES:
        errors.append(f"{file}: {len(examples)} examples, fewer than {MIN_EXAMPLES}")
    allowed = set(names)
    for ex in examples:
        if ex.argv[0] not in allowed:
            errors.append(f"{file}:{ex.line}: runs {ex.argv[0]!r}, not a name of this manual")
    return errors


def read_manual(file: str) -> str:
    return (MANUALS_DIR / file).read_bytes().decode("utf-8")


def _library_grants(stdlib: Path, workdir: Path) -> list[object]:
    """Grant a program's library archive the way `run` mounts it: unpacked at `/usr/local`."""
    import wasiverse

    with zipfile.ZipFile(stdlib) as zf:
        zf.extractall(workdir)
    grants = [wasiverse.Grant(str(workdir), "/usr/local", writable=False)]
    if (workdir / "dev").is_dir():
        grants.append(wasiverse.Grant(str(workdir / "dev"), "/dev", writable=False))
    return grants


@dataclass
class _Guest:
    wasm: Path
    entrypoint: str
    allow_host_call: bool
    grants: list[object]


def _find_file(guests: Path, tag: str, local_path: str) -> Path | None:
    """A catalog file in `guests`: where a store keeps it, at its catalog path, or by name."""
    rel = Path(local_path)
    for cand in (guests / tag / rel, guests / rel, guests / rel.name):
        if cand.is_file():
            return cand
    return None


def _locate_guest(name: str, guests: Path, workdir: Path) -> _Guest:
    """Find a program's guest file, and its library if it has one, in `guests`, without its pins:
    the snapshot first, then the plain file, then the reactor, a reactor program's reactor before
    its plain file."""
    import os

    from wasiverse import _artifacts

    root = Path(os.path.abspath(guests))
    cat = _artifacts._catalog()
    entry = cat.by_name[name]
    tag = str(entry.get("release_tag") or cat.default_tag)
    reactor = str(entry.get("exec_model", "command")) == "reactor"
    order = ("snapshot", "reactor", "plain") if reactor else ("snapshot", "plain", "reactor")
    files = {str(f["role"]): str(f["local_path"]) for f in entry["files"]}
    role = next((r for r in order if r in files and _find_file(root, tag, files[r])), None)
    if role is None:
        raise FileNotFoundError(f"{name}: no guest file found in {guests}")
    wasm = _find_file(root, tag, files[role])
    assert wasm is not None
    grants: list[object] = []
    if "stdlib" in files:
        stdlib = _find_file(root, tag, files["stdlib"])
        if stdlib is None:
            raise FileNotFoundError(f"{name}: {Path(files['stdlib']).name} not found in {guests}")
        grants = _library_grants(stdlib, workdir)
    return _Guest(
        wasm=wasm,
        entrypoint="reactor" if reactor and role in ("snapshot", "reactor") else "command",
        allow_host_call=bool(entry.get("tools", False)),
        grants=grants,
    )


def run_example(ex: Example, guest: _Guest | None) -> tuple[int | None, bytes, str | None]:
    """Run one example; return `(exit status, stdout, trap)`. Python runs from the built set."""
    import wasiverse

    grants: list[object] = [wasiverse.Grant(str(FIXTURES_DIR), GUEST_FOLDER, writable=False)]
    cancel = threading.Event()
    seen = bytearray()

    def on_output(chunk: wasiverse.OutputChunk) -> None:
        if chunk.stream == "stdout":
            seen.extend(chunk.data)
            if ex.cap is not None and len(seen) >= ex.cap:
                cancel.set()

    common = {
        "stdin": ex.stdin,
        "determinism": wasiverse.Determinism.deterministic(SEED),
        "cancel": cancel,
        "on_output": on_output,
    }
    if guest is None:
        done = wasiverse.run(
            ex.argv[0],
            list(ex.argv[1:]),
            grants=grants,  # type: ignore[arg-type]
            **common,  # type: ignore[arg-type]
        )
    else:
        done = wasiverse.run_wasm(
            guest.wasm,
            list(ex.argv),
            entrypoint=guest.entrypoint,
            allow_host_call=guest.allow_host_call,
            grants=[*grants, *guest.grants],  # type: ignore[list-item]
            **common,  # type: ignore[arg-type]
        )
    return done.exit_code, done.stdout, done.stopped


def mismatch(ex: Example, status: int | None, stdout: bytes, stopped: str | None) -> str | None:
    """Describe how a run differs from its example, or return `None` when it matches."""
    where = f"{ex.file}:{ex.line} ({shlex.join(ex.argv)})"
    if ex.cap is not None:
        if stopped != "cancelled":
            return f"{where}: expected to be stopped after {ex.cap} bytes; ended {status}/{stopped}"
        if stdout[: ex.cap] != ex.stdout[: ex.cap]:
            return f"{where}: first {ex.cap} bytes {stdout[: ex.cap]!r} != {ex.stdout[: ex.cap]!r}"
        return None
    if status != ex.status or stopped is not None:
        return f"{where}: exit {status} (trap {stopped}), expected {ex.status}"
    if stdout != ex.stdout:
        return f"{where}: stdout {stdout!r} != {ex.stdout!r}"
    return None


def files_for(programs: Iterable[str]) -> list[str]:
    """Return the distinct manual files of the named programs, in map order."""
    mapping = manual_map()
    out: list[str] = []
    for program in programs:
        for file in mapping[program].values():
            if file not in out:
                out.append(file)
    return out


def run_manuals(files: list[str], guests: Path | None) -> tuple[int, list[str]]:
    """Run every example of `files`; return `(examples run, failures)`."""
    failures: list[str] = []
    ran = 0
    with tempfile.TemporaryDirectory() as td:
        located: dict[str, _Guest | None] = {}
        for file in files:
            examples = parse_examples(file, read_manual(file))
            if len(examples) < MIN_EXAMPLES:
                failures.append(f"{file}: {len(examples)} examples, fewer than {MIN_EXAMPLES}")
            for ex in examples:
                name = ex.argv[0]
                if name not in located:
                    if name in ("python", "python3"):
                        located[name] = None
                    else:
                        if guests is None:
                            raise ValueError(f"{name}: a guest folder is needed")
                        workdir = Path(td) / f"lib-{name}"
                        workdir.mkdir()
                        located[name] = _locate_guest(name, guests, workdir)
                status, stdout, stopped = run_example(ex, located[name])
                ran += 1
                problem = mismatch(ex, status, stdout, stopped)
                if problem is not None:
                    failures.append(problem)
    return ran, failures


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="Run the examples of program manuals.")
    parser.add_argument("--programs", required=True, help="Comma-separated catalog programs.")
    parser.add_argument("--guests", type=Path, help="Folder holding the programs' guest files.")
    parser.add_argument("--floor", type=int, default=0, help="Fewest examples that must run.")
    args = parser.parse_args(argv)
    programs = [p for p in args.programs.split(",") if p]
    files = files_for(programs)
    ran, failures = run_manuals(files, args.guests)
    for line in failures:
        print(f"FAIL {line}", file=sys.stderr)
    print(f"ran {ran} examples from {len(files)} manuals ({', '.join(programs)})")
    if ran < args.floor:
        print(f"FAIL {ran} examples is below the floor of {args.floor}", file=sys.stderr)
        return 1
    return 1 if failures else 0


if __name__ == "__main__":
    raise SystemExit(main())
