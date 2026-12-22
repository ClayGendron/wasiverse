"""Write a release's version and archive digests into the install scripts.

    python3 -I release/render_install_scripts.py <version> <ARCHIVE_SHA256SUMS> <out>

The committed `release/install/install.sh` and `release/install/install.ps1` are templates. Each
holds one release-data block between the lines `# release data begins` and
`# release data ends`, and in a template the block names no release: `own_version=''` and
`own_sums=''` in the shell script, `$OwnVersion = ''` and `$OwnSums = ''` in PowerShell. This
script replaces those two lines, and nothing else, with the release's version and one
`<sha256>  <archive>` line per archive the script installs: the eight `.tar.gz` archives for
`install.sh` and the two Windows `.zip` archives for `install.ps1`, in the order the archive
names are listed. It writes `<out>/install.sh` and `<out>/install.ps1`. An archive missing from
the sums, a template whose block already holds a release, or a block that is not there makes it
fail and write nothing. Standard library only.
"""

from __future__ import annotations

import argparse
import re
import sys
from pathlib import Path

HERE = Path(__file__).resolve().parent
sys.path.insert(0, str(HERE))
import archives  # noqa: E402

TEMPLATES = HERE / "install"
BEGIN = "# release data begins"
END = "# release data ends"
NAME = re.compile(r"[0-9A-Za-z][0-9A-Za-z._+-]*")
DIGEST = re.compile(r"[0-9a-f]{64}")
# Per script: its template's two empty lines, and how a value is written in its language.
EMPTY = {
    "install.sh": ("own_version=''", "own_sums=''"),
    "install.ps1": ("$OwnVersion = ''", "$OwnSums = ''"),
}
ASSIGN = {
    "install.sh": ("own_version='{}'", "own_sums='{}'"),
    "install.ps1": ("$OwnVersion = '{}'", "$OwnSums = '{}'"),
}


class RenderError(Exception):
    """A template or a sums file this script will not render."""


def data_block(text: str, script: str) -> tuple[int, int]:
    """The indices of the block's first and last line (its two marker lines)."""
    lines = text.split("\n")
    begins = [i for i, line in enumerate(lines) if line.strip() == BEGIN]
    ends = [i for i, line in enumerate(lines) if line.strip() == END]
    if len(begins) != 1 or len(ends) != 1 or ends[0] < begins[0]:
        raise RenderError(f"{script}: no single release-data block")
    return begins[0], ends[0]


def render(template: str, script: str, version: str, sums: list[tuple[str, str]]) -> str:
    """`template` with its release-data block holding `version` and `sums`. The values are
    written inside single quotes, so a version, a name or a digest outside its own pattern (a
    quote or a line break among them) is refused here, whoever calls."""
    if not archives.VERSION.fullmatch(version):
        raise RenderError(f"{version!r} is not a version")
    for name, digest in sums:
        if not NAME.fullmatch(name) or not DIGEST.fullmatch(digest):
            raise RenderError(f"{name!r} {digest!r} is not an archive name and its SHA-256")
    lines = template.split("\n")
    begin, end = data_block(template, script)
    body = [line.strip() for line in lines[begin + 1 : end]]
    if body != list(EMPTY[script]):
        raise RenderError(f"{script}: the release-data block is not the template's empty one")
    indent = lines[begin][: len(lines[begin]) - len(lines[begin].lstrip())]
    listing = "\n" + "".join(f"{digest}  {name}\n" for name, digest in sums)
    version_fmt, sums_fmt = ASSIGN[script]
    new = [indent + version_fmt.format(version), indent + sums_fmt.format(listing)]
    return "\n".join(lines[: begin + 1] + new + lines[end:])


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__.split("\n\n")[0])
    parser.add_argument("version")
    parser.add_argument("sums", type=Path, help="the release's ARCHIVE_SHA256SUMS")
    parser.add_argument("out", type=Path, help="folder for the rendered scripts")
    ns = parser.parse_args(argv)
    windows = [t for t in archives.TARGETS if archives.is_windows(t)]
    unix = [t for t in archives.TARGETS if not archives.is_windows(t)]
    try:
        sums = archives.read_sums(ns.sums.read_text(encoding="utf-8"))
        rendered = {
            script: render(
                (TEMPLATES / script).read_text(encoding="utf-8"),
                script,
                ns.version,
                archives.needed_sums(sums, ns.version, targets),
            )
            for script, targets in (("install.sh", unix), ("install.ps1", windows))
        }
    except (RenderError, ValueError, OSError) as e:
        print(f"render_install_scripts: {e}", file=sys.stderr)
        return 1
    ns.out.mkdir(parents=True, exist_ok=True)
    for script, text in rendered.items():
        (ns.out / script).write_text(text, encoding="utf-8", newline="\n")
        print(ns.out / script)
    return 0


if __name__ == "__main__":
    sys.exit(main())
