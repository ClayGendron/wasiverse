"""The install page and the release's install files never point at the repository's "latest"
release, which is another product's; and every wasiverse install line on the page names the
release of the `wasiverse` crate's version, so a version bump that leaves the page behind fails.
Every verify line a user reads, on any page or in an install script, is as strict as the
release's own verify."""

from __future__ import annotations

import re
from pathlib import Path

from tests._fixtures import DOCS_DIR, REPO_ROOT
from tests.test_install_sh import crate_version
from tests.test_package_manifests import generate
from tests.test_render_install_scripts import made_up_sums

PAGE = DOCS_DIR / "install.md"
DOWNLOAD = "https://github.com/ClayGendron/wasiverse/releases/download/"
LATEST = "releases/latest"


def metadata_files() -> list[Path]:
    """Every file a published package shows as its metadata or its page."""
    files = sorted((REPO_ROOT / "crates").glob("*/Cargo.toml"))
    files += sorted((REPO_ROOT / "crates").glob("*/README.md"))
    files += [REPO_ROOT / "python" / "pyproject.toml", REPO_ROOT / "python" / "README.md"]
    node = REPO_ROOT / "crates" / "wasiverse-node"
    files += [node / "package.json", *sorted((node / "npm").glob("*/package.json"))]
    return [f for f in files if f.is_file()]


def test_nothing_names_the_latest_release(tmp_path: Path) -> None:
    scanned = [p for p in (REPO_ROOT / "docs").rglob("*") if p.is_file()]
    scanned += sorted((REPO_ROOT / "release" / "install").iterdir())
    _, out = generate(tmp_path, made_up_sums())
    scanned += [p for p in out.rglob("*") if p.is_file()]
    scanned += metadata_files()
    assert len(metadata_files()) >= 10
    hits = [
        p.relative_to(REPO_ROOT if p.is_relative_to(REPO_ROOT) else tmp_path).as_posix()
        for p in scanned
        if LATEST in p.read_bytes().decode("utf-8", "replace")
    ]
    assert hits == []


def test_every_install_line_names_the_crates_release() -> None:
    version = crate_version()
    tag = f"wasiverse-v{version}"
    text = PAGE.read_text(encoding="utf-8")
    lines = text.splitlines()

    # Each address of a release file names this version's tag, written out.
    downloads = [line for line in lines if "releases/download" in line]
    assert downloads, "the page names no release file"
    for line in downloads:
        assert re.search(re.escape(DOWNLOAD + tag) + r"(?![0-9A-Za-z.+-])", line), line
    # Every tag the page names is this version's, and every version a command sets is this one.
    assert set(re.findall(r"wasiverse-v([^\s/\"'`)]*)", text)) == {version}
    assert set(re.findall(r"^\s*version=(\S*)$", text, re.M)) <= {version}
    assert set(re.findall(r"wasiverse-(\d[0-9A-Za-z.+]*)-[a-z0-9_]+-", text)) <= {version}

    # The two scripts' lines are there, as a user copies them.
    url = DOWNLOAD + tag
    assert f"curl -LsSf {url}/install.sh | sh" in lines
    assert f'powershell -ExecutionPolicy Bypass -c "irm {url}/install.ps1 | iex"' in lines
    # A verify line is as strict as the release's own: the release workflow at this tag made the
    # file on a hosted runner, not any workflow of the repository.
    pinned = (
        " --repo ClayGendron/wasiverse"
        " --signer-workflow ClayGendron/wasiverse/.github/workflows/release.yml"
        f" --source-ref refs/tags/{tag} --deny-self-hosted-runners"
    )
    assert f"gh attestation verify install.sh{pinned}" in lines
    verifies = [line for line in lines if "gh attestation verify" in line]
    assert len(verifies) >= 2
    for line in verifies:
        assert line.endswith(pinned), line


VERIFY = re.compile(r"\bgh\s+attestation\s+verify\b")
REPO = "ClayGendron/wasiverse"


def verify_faults(text: str, repo: str, tag: str) -> list[str]:
    """Each `gh attestation verify` command in `text` that is not as strict as the release's own:
    this repository, its release workflow, this tag, and a hosted runner. A command continued
    over lines is read as one, and a flag given with `=` as one given with a space."""
    pinned = (
        f"--repo {repo}",
        f"--signer-workflow {repo}/.github/workflows/release.yml",
        f"--source-ref refs/tags/{tag}",
        "--deny-self-hosted-runners",
    )
    faults = []
    joined = re.sub(r"[ \t]*\\\r?\n[ \t]*", " ", text)
    for line in joined.splitlines():
        for found in VERIFY.finditer(line):
            command = " ".join(re.sub(r"(--[\w-]+)=", r"\1 ", line[found.start() :]).split())
            for flag in pinned:
                # The flag's value ends there: a longer tag or path is another one.
                if not re.search(re.escape(flag) + r"(?=$|[\s\"'`)])", command):
                    faults.append(f"{command!r} lacks {flag!r}")
    return faults


def verify_pages() -> list[Path]:
    """Every page a user reads a verify line from: the front pages, the site, the packages'
    pages, and the install scripts, whose messages a user reads."""
    pages = [REPO_ROOT / "README.md", REPO_ROOT / "SECURITY.md"]
    pages += sorted(p for p in (REPO_ROOT / "docs").rglob("*") if p.is_file())
    pages += sorted((REPO_ROOT / "release" / "install").iterdir())
    return pages + metadata_files()


def test_every_verify_line_on_every_page_is_pinned() -> None:
    tag = f"wasiverse-v{crate_version()}"
    faults = {
        p.relative_to(REPO_ROOT).as_posix(): verify_faults(
            p.read_bytes().decode("utf-8", "replace"), REPO, tag
        )
        for p in verify_pages()
    }
    assert {page: found for page, found in faults.items() if found} == {}
    assert "docs/install.md" in faults and "README.md" in faults


def test_the_verify_check_finds_each_loose_line() -> None:
    tag = "wasiverse-v0.1.0"
    good = (
        f"gh attestation verify x --repo {REPO}"
        f" --signer-workflow {REPO}/.github/workflows/release.yml"
        f" --source-ref refs/tags/{tag} --deny-self-hosted-runners"
    )
    assert verify_faults(good, REPO, tag) == []
    assert verify_faults(good.replace(" --", " \\\n  --"), REPO, tag) == []
    assert verify_faults(good.replace("--source-ref ", "--source-ref="), REPO, tag) == []
    loose = {
        "no pins": f"gh attestation verify x --repo {REPO}",
        "two spaces": f"gh  attestation verify x --repo {REPO}",
        "no hosted runner": good.replace(" --deny-self-hosted-runners", ""),
        "another tag": good.replace(tag, f"{tag}-rc.1"),
        "another workflow": good.replace("release.yml", "release.yml-x.yml"),
        "another repository": good.replace(f"--repo {REPO}", "--repo someone/else"),
        "a second, loose line": f"{good}\ngh attestation verify y --repo {REPO}",
    }
    for what, text in loose.items():
        assert verify_faults(text, REPO, tag), what
