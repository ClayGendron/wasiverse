"""Print a release's notes for GitHub.

    uv run --no-project python -I release/release_notes.py --repo <owner/repo> --version <version>
        [--windows-signed]

The known faults are the lines of release/known.md. The notes are written here and never generated.
GitHub would list the changes since the repository's latest tag, which can be another product's.
Standard library only.
"""

from __future__ import annotations

import argparse
from pathlib import Path

NOTES = """\
wasiverse {version}

{rehearsal}Every file of this release is listed with its SHA-256 in SHA256SUMS, and each has a \
GitHub attestation from this repository's release workflow at its tag:

    gh attestation verify <file> --repo {repo} \
--signer-workflow {repo}/.github/workflows/release.yml \
--source-ref refs/tags/wasiverse-v{version} --deny-self-hosted-runners

This release is built for Linux with glibc 2.28 or later, macOS, and Windows, each on x86-64 and \
aarch64. No prebuilt file serves another Linux C library or a mobile system.

Known in this release:

{known}

The macOS command is signed and notarized. The Linux command is not signed. {windows} On Windows, \
the wheel's native module and the npm addon are not signed. No Homebrew tap serves the attached \
formula yet.
"""
REHEARSAL = "This is a release candidate. A plain install never picks it.\n\n"
WINDOWS = {
    True: "The Windows command is signed.",
    False: "The Windows command is not signed, and Windows may warn about it or block it.",
}


def notes(repo: str, version: str, windows_signed: bool) -> str:
    known = (Path(__file__).resolve().parent / "known.md").read_text(encoding="utf-8")
    return NOTES.format(
        repo=repo,
        version=version,
        rehearsal=REHEARSAL if "-" in version else "",
        known=known.strip(),
        windows=WINDOWS[windows_signed],
    )


def main() -> None:
    parser = argparse.ArgumentParser(description=(__doc__ or "").split("\n\n")[0])
    parser.add_argument("--repo", required=True)
    parser.add_argument("--version", required=True)
    parser.add_argument("--windows-signed", action="store_true")
    ns = parser.parse_args()
    print(notes(ns.repo, ns.version, ns.windows_signed), end="")


if __name__ == "__main__":
    main()
