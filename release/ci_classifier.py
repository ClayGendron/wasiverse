"""Path-filtered CI track classifier for wasiverse pull requests and pushes.

Reads changed file paths from ``--files``, ``--stdin``, or ``git diff --name-status``
between ``--base`` and ``--head``, and emits boolean track flags as JSON or
GitHub Actions output lines. Unrecognized paths, workflow changes, and edits to
this classifier fail closed by setting every track and ``full`` to ``true``.
"""

from __future__ import annotations

import argparse
import json
import subprocess
import sys
from pathlib import Path

TRACK_KEYS: tuple[str, ...] = (
    "rust_core",
    "cli",
    "python_binding",
    "node_binding",
    "conformance",
    "guests",
    "full",
)

CORE_FANOUT_PREFIXES: tuple[str, ...] = (
    "crates/wasiverse-core/",
    "crates/wasiverse-wasi-p1/",
    "crates/wasiverse-catalog/",
    "crates/wasiverse-store/",
    "examples/embedder_check/",
)

CORE_FANOUT_EXACT: frozenset[str] = frozenset(
    {
        "Cargo.toml",
        "Cargo.lock",
        "manifests/artifacts.toml",
        "rust-toolchain.toml",
    }
)

PYTHON_PREFIXES: tuple[str, ...] = (
    "crates/wasiverse-py/",
    "python/",
    "tests/",
)

# The program manuals, their example files and the runner of those examples: a change to any of
# them must run the examples, which the guest job does for the utilities.
MANUAL_PREFIXES: tuple[str, ...] = ("crates/wasiverse-catalog/manuals/",)
MANUAL_EXACT: frozenset[str] = frozenset({"tests/manual_examples.py"})

# The notes, and wasi-python, the older product, which lives whole under wasi-python/ and is
# released separately: a change to them runs none of wasiverse's tracks.
DOCS_TOP_DIRS: frozenset[str] = frozenset({"context", "wasi-python"})

# The site's pages and the root README: the page checks read them and run their examples. Those
# that run Python run in the Python job. Those that run Node run in the conformance job, which
# builds the addon.
SITE_PREFIXES: tuple[str, ...] = ("docs/",)
SITE_EXACT: frozenset[str] = frozenset({"README.md"})

DOCS_EXACT: frozenset[str] = frozenset(
    {
        ".gitignore",
        ".editorconfig",
        "LICENSE",
        "NOTICE",
        "CHANGELOG.md",
        "CITATION.cff",
    }
)

FAIL_CLOSED_PREFIXES: tuple[str, ...] = (
    ".github/workflows/",
    ".github/actions/",
)

FAIL_CLOSED_EXACT: frozenset[str] = frozenset(
    {
        "release/ci_classifier.py",
    }
)


def normalize_path(raw: str) -> str:
    """Normalize a repository-relative path to forward slashes without leading ``./``."""
    path = raw.strip().replace("\\", "/")
    while path.startswith("./"):
        path = path[2:]
    return path


def parse_name_status_lines(lines: list[str]) -> list[str]:
    """Extract changed paths from plain lines or ``git diff --name-status`` lines.

    Rename (``R...``) and copy (``C...``) entries yield both source and destination
    paths so moving code into or out of a tracked directory triggers both tracks.
    """
    out: list[str] = []
    for raw in lines:
        line = raw.strip()
        if not line:
            continue
        if "\t" in line:
            parts = line.split("\t")
            status = parts[0]
            if status and status[0] in {"R", "C"} and len(parts) >= 3:
                out.append(normalize_path(parts[1]))
                out.append(normalize_path(parts[2]))
                continue
            if len(parts) >= 2 and status and status[0] in {"A", "M", "D", "T", "U"}:
                out.append(normalize_path(parts[1]))
                continue
        out.append(normalize_path(line))
    return [p for p in out if p]


def _is_docs_only(path: str) -> bool:
    if path in DOCS_EXACT:
        return True
    if path.startswith("LICENSE-") or ("/" not in path and path.endswith(".md")):
        return True
    top = path.split("/", 1)[0]
    return "/" in path and top in DOCS_TOP_DIRS


def _mark_full(tracks: dict[str, bool]) -> None:
    for key in TRACK_KEYS:
        tracks[key] = True


def classify_paths(paths: list[str]) -> dict[str, bool]:
    """Classify normalized repository paths into CI execution tracks."""
    tracks = {key: False for key in TRACK_KEYS}
    for raw in paths:
        path = normalize_path(raw)
        if not path:
            continue
        if path in FAIL_CLOSED_EXACT or path.startswith(FAIL_CLOSED_PREFIXES):
            _mark_full(tracks)
            continue
        if path in MANUAL_EXACT or path.startswith(MANUAL_PREFIXES):
            tracks["guests"] = True
        if path in CORE_FANOUT_EXACT or path.startswith(CORE_FANOUT_PREFIXES):
            tracks["rust_core"] = True
            tracks["cli"] = True
            tracks["python_binding"] = True
            tracks["node_binding"] = True
            tracks["conformance"] = True
            continue
        if path.startswith("crates/wasiverse-tools/"):
            tracks["rust_core"] = True
            tracks["node_binding"] = True
            tracks["conformance"] = True
            tracks["guests"] = True
            continue
        if path.startswith("fuzz/"):
            tracks["rust_core"] = True
            continue
        if path.startswith("crates/wasiverse/"):
            # The command; the wheel carries it as its script, so its suite runs too.
            tracks["cli"] = True
            tracks["python_binding"] = True
            continue
        if path.startswith(PYTHON_PREFIXES):
            tracks["python_binding"] = True
            tracks["conformance"] = True
            continue
        if path.startswith("crates/wasiverse-node/"):
            tracks["rust_core"] = True
            tracks["node_binding"] = True
            tracks["conformance"] = True
            continue
        if path.startswith("conformance/"):
            tracks["conformance"] = True
            continue
        if path.startswith("guests/"):
            tracks["guests"] = True
            continue
        if path in SITE_EXACT or path.startswith(SITE_PREFIXES):
            tracks["python_binding"] = True
            tracks["conformance"] = True
            continue
        if _is_docs_only(path):
            continue
        _mark_full(tracks)
    return tracks


def git_diff_paths(base: str, head: str, cwd: Path | None = None) -> list[str]:
    """Read changed paths from ``git diff --name-status <base>...<head>``."""
    three_dot = ["git", "diff", "--name-status", "--find-renames", f"{base}...{head}"]
    proc = subprocess.run(three_dot, cwd=cwd, capture_output=True, text=True)
    if proc.returncode != 0:
        two_dot = ["git", "diff", "--name-status", "--find-renames", base, head]
        proc = subprocess.run(two_dot, cwd=cwd, capture_output=True, text=True, check=True)
    return parse_name_status_lines(proc.stdout.splitlines())


def write_github_output(output_path: Path, tracks: dict[str, bool]) -> None:
    """Append ``key=true`` / ``key=false`` lines to a GitHub Actions output file."""
    lines = [f"{key}={'true' if tracks[key] else 'false'}\n" for key in TRACK_KEYS]
    with output_path.open("a", encoding="utf-8") as handle:
        handle.writelines(lines)


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(description="Classify changed paths into CI tracks.")
    parser.add_argument("--files", nargs="*", help="Explicit changed repository paths.")
    parser.add_argument("--stdin", action="store_true", help="Read paths or name-status on stdin.")
    parser.add_argument("--base", help="Base git ref for git diff --name-status.")
    parser.add_argument("--head", help="Head git ref for git diff --name-status.")
    parser.add_argument("--json", action="store_true", help="Print track booleans as JSON.")
    parser.add_argument("--github-output", type=Path, help="Append track outputs to file.")
    return parser


def main(argv: list[str] | None = None) -> int:
    parser = build_parser()
    args = parser.parse_args(argv)
    sources = sum(
        [
            args.files is not None,
            bool(args.stdin),
            args.base is not None or args.head is not None,
        ]
    )
    if sources != 1:
        parser.error("specify exactly one input source: --files, --stdin, or --base/--head")
    if (args.base is None) != (args.head is None):
        parser.error("--base and --head must be passed together")

    if args.files is not None:
        paths = parse_name_status_lines(list(args.files))
    elif args.stdin:
        paths = parse_name_status_lines(sys.stdin.read().splitlines())
    else:
        paths = git_diff_paths(args.base, args.head)

    tracks = classify_paths(paths)
    if args.github_output is not None:
        write_github_output(args.github_output, tracks)
    if args.json or args.github_output is None:
        print(json.dumps(tracks, indent=2, sort_keys=True))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
