"""Write the third-party notices a wasiverse binary package carries.

    python3 -I release/third_party_notices.py --target <triple> --binary command [--binary node]
        [--out THIRD-PARTY-NOTICES.md] [--list]

Each binary is built from one crate of the workspace with the features its build uses: the
`wasiverse` command, the wheel's `_native` extension and the Node addon. A package that holds two
of them (the wheel holds the command and the extension; an npm platform package the addon and the
command) names both, and the file covers the union.

Which crates are compiled into a binary is read per binary, as its build resolves features:
`cargo tree -p <crate> -e normal,no-proc-macro --target <triple>`, which leaves out build
dependencies and procedural macros, since neither is linked. What each crate is (its licence, its
folder) is read from `cargo metadata --filter-platform <triple>`. Both run offline.

Each crate's text is its package's own licence files. A package that ships none takes the
committed text for its licence under `release/licences/`, each file checked against its line in
that folder's `SHA256SUMS` before use; an MIT text there names the package's authors as the
holders. The pins sit beside the texts, not in the list of pinned downloads: the Python set copies
that list into its own record, so a line added there would change the set's bytes.
The C code that `aws-lc-sys`, `ring` and `zstd-sys` compile adds the notices in their sources, by
path. Rust's standard library is added, with the Unicode tables in `core`.

The script fails, naming the crate, when a crate has no text it can place, or when no choice its
licence expression offers is among the approved licences. Standard library only.
"""

from __future__ import annotations

import argparse
import hashlib
import json
import re
import subprocess
import sys
from collections.abc import Iterable
from dataclasses import dataclass, field
from pathlib import Path

REPO = Path(__file__).resolve().parents[1]
# The one list of approved licences, which the check of the programs' crates reads too.
sys.path.insert(0, str(REPO / "scripts"))
from buildcheck.licences import APPROVED  # noqa: E402

LICENCES = REPO / "release" / "licences"
PINS = LICENCES / "SHA256SUMS"

# The crate each binary is built from, and the features its build passes.
BINARIES: dict[str, tuple[str, tuple[str, ...]]] = {
    "command": ("wasiverse", ()),
    "python": ("wasiverse-py", ("extension-module",)),
    "node": ("wasiverse-node", ()),
}

# The order a choice among approved licences is made in, for the text a package without its own
# files takes: the first approved choice that has a committed text.
PREFERENCE = ("MIT", "Apache-2.0 WITH LLVM-exception", "Apache-2.0")

# Committed texts, by the licence they hold.
COMMITTED = {
    "MIT": "MIT.txt",
    "Apache-2.0 WITH LLVM-exception": "Apache-2.0-WITH-LLVM-exception.txt",
    "Unicode-3.0": "Unicode-3.0.txt",
}

# The notices of C code a crate compiles, beside its own licence files.
C_NOTICES = {
    "aws-lc-sys": ("aws-lc/LICENSE",),
    "ring": ("LICENSE-BoringSSL", "LICENSE-other-bits"),
    "zstd-sys": ("zstd/LICENSE",),
}

LICENCE_FILE = re.compile(r"^(licen[cs]e|copying|copyright|notice|unlicense)([-._].*)?$", re.I)


class NoticeError(Exception):
    """A crate the notices cannot place, or a licence that is not approved."""


@dataclass
class Crate:
    name: str
    version: str
    licence: str | None
    folder: Path | None
    authors: tuple[str, ...] = ()
    licence_file: str | None = None
    texts: list[tuple[str, str]] = field(default_factory=list)


def _tokens(expr: str) -> list[str]:
    expr = expr.replace("/", " OR ")
    return re.findall(r"\(|\)|[A-Za-z0-9.+-]+", expr)


def _choices(expr: str) -> list[frozenset[str]]:
    """Every set of licences one choice of `expr` needs, as `OR` and `AND` combine them."""
    toks = _tokens(expr)
    pos = 0

    def atom() -> list[frozenset[str]]:
        nonlocal pos
        if pos >= len(toks):
            raise NoticeError(f"licence expression {expr!r} ends early")
        tok = toks[pos]
        pos += 1
        if tok == "(":
            inner = disjunction()
            if pos >= len(toks) or toks[pos] != ")":
                raise NoticeError(f"licence expression {expr!r} has an open parenthesis")
            pos += 1
            return inner
        name = tok
        if pos < len(toks) and toks[pos] == "WITH":
            name = f"{tok} WITH {toks[pos + 1]}"
            pos += 2
        return [frozenset({name})]

    def conjunction() -> list[frozenset[str]]:
        nonlocal pos
        out = atom()
        while pos < len(toks) and toks[pos] == "AND":
            pos += 1
            right = atom()
            out = [a | b for a in out for b in right]
        return out

    def disjunction() -> list[frozenset[str]]:
        nonlocal pos
        out = conjunction()
        while pos < len(toks) and toks[pos] == "OR":
            pos += 1
            out = out + conjunction()
        return out

    result = disjunction()
    if pos != len(toks):
        raise NoticeError(f"licence expression {expr!r} cannot be read")
    return result


def approved_choice(expr: str) -> frozenset[str] | None:
    """The approved choice `expr` offers, preferring MIT, or None when it offers none."""
    good = [c for c in _choices(expr) if c <= APPROVED]
    if not good:
        return None

    def rank(choice: frozenset[str]) -> tuple[int, int]:
        best = min((PREFERENCE.index(n) for n in choice if n in PREFERENCE), default=99)
        return (best, len(choice))

    return min(good, key=rank)


def pinned_text(name: str) -> str:
    """A committed licence text, checked against its pin."""
    path = LICENCES / name
    data = path.read_bytes()
    want = None
    for line in PINS.read_text(encoding="utf-8").splitlines():
        parts = line.split()
        if len(parts) == 2 and parts[1] == name:
            want = parts[0]
    if want is None:
        raise NoticeError(f"{path} has no line in {PINS.relative_to(REPO)}")
    if hashlib.sha256(data).hexdigest() != want:
        raise NoticeError(f"{path} does not match its pin")
    return data.decode("utf-8")


def _own_files(crate: Crate) -> list[tuple[str, str]]:
    if crate.folder is None:
        return []
    names = sorted(
        p.name for p in crate.folder.iterdir() if p.is_file() and LICENCE_FILE.match(p.name)
    )
    if crate.licence_file and crate.licence_file not in names:
        names.append(crate.licence_file)
    for notice in C_NOTICES.get(crate.name, ()):
        # A named C notice that is not where it was is a crate update to read, not a text to drop.
        if not (crate.folder / notice).is_file():
            raise NoticeError(
                f"{crate.name} {crate.version}: its C notice {notice} is not in {crate.folder}"
            )
        if notice not in names:
            names.append(notice)
    out = []
    for name in names:
        path = crate.folder / name
        if path.is_file():
            out.append((name, path.read_text(encoding="utf-8", errors="replace")))
    return out


def place(crate: Crate) -> Crate:
    """Find `crate`'s texts and check its licence, or raise naming it."""
    label = f"{crate.name} {crate.version}"
    if not crate.licence:
        raise NoticeError(f"{label} states no licence expression")
    choice = approved_choice(crate.licence)
    if choice is None:
        raise NoticeError(f"{label}: no choice of {crate.licence!r} is an approved licence")
    crate.texts = _own_files(crate)
    if crate.texts:
        return crate
    for name in sorted(choice, key=lambda n: PREFERENCE.index(n) if n in PREFERENCE else 99):
        if name not in COMMITTED:
            raise NoticeError(f"{label} ships no licence file, and {name} has no committed text")
        text = pinned_text(COMMITTED[name])
        if name == "MIT":
            holders = ", ".join(a.split(" <")[0] for a in crate.authors) or crate.name
            text = text.replace(
                "<year> <copyright holders>", f"the authors of {crate.name} ({holders})"
            )
        crate.texts.append((f"{name} (committed text)", text))
    return crate


def _run(args: list[str]) -> str:
    return subprocess.run(args, cwd=REPO, check=True, capture_output=True, text=True).stdout


def metadata(target: str) -> dict[tuple[str, str], Crate]:
    out = _run(
        [
            "cargo",
            "metadata",
            "--offline",
            "--locked",
            "--format-version",
            "1",
            "--filter-platform",
            target,
        ]
    )
    crates = {}
    for p in json.loads(out)["packages"]:
        if p["source"] is None:
            continue
        folder = Path(p["manifest_path"]).parent
        crates[(p["name"], p["version"])] = Crate(
            name=p["name"],
            version=p["version"],
            licence=p.get("license"),
            folder=folder,
            authors=tuple(p.get("authors") or ()),
            licence_file=p.get("license_file"),
        )
    return crates


def graph(binary: str, target: str) -> set[tuple[str, str]]:
    """The registry crates compiled into `binary` for `target`, as `(name, version)`."""
    crate, features = BINARIES[binary]
    args = ["cargo", "tree", "--offline", "--locked", "-p", crate]
    if features:
        args += ["--features", ",".join(features)]
    args += ["-e", "normal,no-proc-macro", "--target", target, "--prefix", "none", "-f", "{p}"]
    found = set()
    for line in _run(args).splitlines():
        # `name vX.Y.Z`, then `(*)` for a repeat or `(<folder>)` for a workspace crate.
        m = re.match(r"^(\S+) v(\S+)(.*)$", line.strip())
        if m and "(/" not in m.group(3) and "(\\" not in m.group(3) and ":\\" not in m.group(3):
            found.add((m.group(1), m.group(2)))
    return found


def rust_std_section() -> str:
    mit = pinned_text(COMMITTED["MIT"]).replace(
        "<year> <copyright holders>",
        "The Rust Project Developers (see https://thanks.rust-lang.org)",
    )
    unicode = pinned_text(COMMITTED["Unicode-3.0"])
    return (
        "## Rust's standard library\n\n"
        "Every binary links Rust's standard library and the crates it vendors, under the MIT\n"
        "licence of their `MIT OR Apache-2.0` offer, and the Unicode tables in `core`, under\n"
        "Unicode-3.0. Each crate's own copyright lines are in Rust's `COPYRIGHT-library` file.\n\n"
        f"```text\n{mit.rstrip()}\n```\n\n```text\n{unicode.rstrip()}\n```\n"
    )


def render(binaries: Iterable[str], target: str, crates: list[Crate]) -> str:
    names = ", ".join(binaries)
    lines = [
        "# Third-party notices",
        "",
        f"This package's binaries ({names}, built for `{target}`) are wasiverse, under the",
        "Apache License 2.0 in `LICENSE`, compiled with the crates below. Each crate's licence",
        "and notices follow, grouped where their text is the same.",
        "",
        "| Crate | Version | Licence |",
        "|---|---|---|",
    ]
    for c in crates:
        lines.append(f"| {c.name} | {c.version} | {c.licence} |")
    lines.append("")
    groups: dict[str, list[str]] = {}
    for c in crates:
        for _, text in c.texts:
            groups.setdefault(text.rstrip(), []).append(f"{c.name} {c.version}")
    lines.append("## Licence texts")
    lines.append("")
    for text, users in groups.items():
        lines.append(f"### {', '.join(sorted(set(users)))}")
        lines.append("")
        lines.append("```text")
        lines.append(text.replace("```", "'''"))
        lines.append("```")
        lines.append("")
    return "\n".join(lines) + "\n" + rust_std_section()


def notices(binaries: list[str], target: str) -> tuple[str, list[Crate]]:
    known = metadata(target)
    wanted: set[tuple[str, str]] = set()
    for b in binaries:
        wanted |= graph(b, target)
    crates = []
    for key in sorted(wanted):
        if key not in known:
            raise NoticeError(f"{key[0]} {key[1]} is in the graph but not in cargo metadata")
        crates.append(place(known[key]))
    return render(binaries, target, crates), crates


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__.split("\n\n")[0])
    parser.add_argument("--target", required=True)
    parser.add_argument("--binary", action="append", choices=sorted(BINARIES), required=True)
    parser.add_argument("--out", type=Path)
    parser.add_argument("--list", action="store_true", help="print the crates, one per line")
    ns = parser.parse_args(argv)
    try:
        text, crates = notices(ns.binary, ns.target)
    except NoticeError as e:
        print(f"third_party_notices: {e}", file=sys.stderr)
        return 1
    if ns.list:
        print("\n".join(f"{c.name} {c.version}" for c in crates))
    if ns.out:
        ns.out.write_text(text, encoding="utf-8")
    return 0


if __name__ == "__main__":
    sys.exit(main())
