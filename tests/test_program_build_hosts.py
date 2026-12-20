"""The eight smaller programs build on the same three hosts as Python: arm64 macOS, arm64 Linux,
and x86_64 Linux. `guests/download.sh` picks each host's own wasi-sdk and binaryen by its system
and its processor, and both are pinned in `guests/SHA256SUMS`. The wasi-sdk it picks is the one
`scripts/line.conf` names for that host, so the two builds compile with the same compiler. An
Intel Mac is refused in one line. The scripts the programs build with call no command that only
Linux has.

The script runs as a copy in a temporary folder, with stand-ins for `uname` and `curl` on its PATH,
so it reads the host the check names and can reach no network."""

from __future__ import annotations

import os
import re
import shutil
import subprocess
import sys
from pathlib import Path

import pytest

from tests_wasiverse._fixtures import REPO_ROOT

GUESTS = REPO_ROOT / "guests"
PINS = GUESTS / "SHA256SUMS"
LINE_CONF = REPO_ROOT / "scripts" / "line.conf"
PROGRAMS = ("awk", "jq", "js", "perl", "rg", "sed", "sqlite3", "utils")

# Each build host's key in scripts/line.conf, and what `uname -s` and `uname -m` print there.
HOSTS = {
    "MACOS_ARM64": ("Darwin", "arm64"),
    "LINUX_AARCH64": ("Linux", "aarch64"),
    "LINUX_X86_64": ("Linux", "x86_64"),
}

# Commands and options that GNU systems have and macOS does not, or not in its oldest supported
# release: each needs a portable form in the scripts the programs build with.
LINUX_ONLY = {
    r"\breadlink -f\b": "readlink -f",
    r"\brealpath\b": "realpath",
    r"\bnproc\b": "nproc",
    r"--sort=": "tar --sort",
    r"--owner=": "tar --owner",
    r"--mtime=": "tar --mtime",
    r"\bsed -i\b": "sed -i",
    r"\bstat -c\b": "stat -c",
    r"\bdate -d\b": "date -d",
    r"-printf\b": "find -printf",
    r"\bdeclare -A\b": "an associative array, which bash 3.2 on macOS lacks",
    r"\bmapfile\b|\breadarray\b": "mapfile, which bash 3.2 on macOS lacks",
}

pytestmark = pytest.mark.skipif(sys.platform == "win32", reason="the program builds run in bash")


def pinned_names() -> dict[str, list[str]]:
    """Each name in guests/SHA256SUMS and the URLs its lines give."""
    names: dict[str, list[str]] = {}
    for line in PINS.read_text(encoding="utf-8").splitlines():
        parts = line.split()
        if len(parts) >= 3 and not parts[0].startswith("#"):
            names.setdefault(parts[1], []).append(parts[2])
    return names


def line_conf_sdk(key: str) -> str:
    """The wasi-sdk folder scripts/line.conf names for one build host."""
    m = re.search(rf"^{key}_WASI_SDK_DIR=(\S+)$", LINE_CONF.read_text(encoding="utf-8"), re.M)
    assert m, f"scripts/line.conf names no {key}_WASI_SDK_DIR"
    return m[1]


def run_download(tmp_path: Path, system: str, machine: str) -> subprocess.CompletedProcess[str]:
    """`guests/download.sh --host-tools`, copied into tmp_path, on a host that says it is
    `system` and `machine`. A curl stand-in fails, so the script fetches nothing."""
    guests = tmp_path / "guests"
    guests.mkdir(exist_ok=True)
    shutil.copy2(GUESTS / "download.sh", guests / "download.sh")
    shutil.copy2(PINS, guests / "SHA256SUMS")
    bin_dir = tmp_path / "bin"
    bin_dir.mkdir(exist_ok=True)
    uname = bin_dir / "uname"
    uname.write_text(
        "#!/bin/sh\n"
        'case "$1" in\n'
        f"  -s) echo {system} ;;\n"
        f"  -m) echo {machine} ;;\n"
        f"  *) echo {system} ;;\n"
        "esac\n",
        encoding="utf-8",
    )
    curl = bin_dir / "curl"
    curl.write_text("#!/bin/sh\necho 'curl stand-in: no network in this check' >&2\nexit 7\n")
    for stand_in in (uname, curl):
        stand_in.chmod(0o755)
    env = {**os.environ, "PATH": f"{bin_dir}{os.pathsep}{os.environ['PATH']}"}
    return subprocess.run(
        ["bash", str(guests / "download.sh"), "--host-tools"],
        capture_output=True,
        text=True,
        env=env,
        timeout=60,
        check=False,
    )


@pytest.mark.parametrize("key", sorted(HOSTS))
def test_every_build_host_has_its_own_pinned_toolchain(key: str) -> None:
    names = pinned_names()
    sdk = f"{line_conf_sdk(key)}.tar.gz"
    assert len(names.get(sdk, [])) == 1, f"{key}: {sdk} is not pinned once in guests/SHA256SUMS"
    url = names[sdk][0]
    assert url.startswith("https://") and url.endswith(f"/{sdk}"), f"{sdk}: {url}"


@pytest.mark.parametrize("key", sorted(HOSTS))
def test_download_picks_the_host_toolchain(tmp_path: Path, key: str) -> None:
    system, machine = HOSTS[key]
    result = run_download(tmp_path, system, machine)
    assert result.returncode == 0, result.stderr
    picked = result.stdout.split()
    assert len(picked) == 2, f"{key}: expected a wasi-sdk and a binaryen, got {picked}"
    sdk, binaryen = picked
    assert sdk == f"{line_conf_sdk(key)}.tar.gz", f"{key}: picks {sdk}"
    assert binaryen.startswith("binaryen-") and binaryen.endswith(".tar.gz"), binaryen
    names = pinned_names()
    for name in picked:
        assert len(names.get(name, [])) == 1, f"{key}: {name} is not pinned once"
    # Each name says which system it runs on, so a Linux tarball never lands on a Mac.
    own = "macos" if system == "Darwin" else "linux"
    for name in picked:
        assert own in name, f"{key}: {name} is not built for {system}"


def test_every_host_links_the_runtime_python_links() -> None:
    """Each host's SDK carries a runtime built on that host's machine; the download replaces it
    with wasi-sdk's host-neutral sysroot and builtins, pinned to the same bytes as Python's."""
    python_pins = {}
    for line in (REPO_ROOT / "downloads" / "SHA256SUMS").read_text(encoding="utf-8").splitlines():
        parts = line.split()
        if len(parts) == 2:
            python_pins[parts[1]] = parts[0]
    ours = {}
    for line in PINS.read_text(encoding="utf-8").splitlines():
        parts = line.split()
        if len(parts) >= 3 and not parts[0].startswith("#"):
            ours[parts[1]] = parts[0]
    script = (GUESTS / "download.sh").read_text(encoding="utf-8")
    for name in ("wasi-sysroot-34.0.tar.gz", "libclang_rt-34.0.tar.gz"):
        assert name in ours, f"{name} is not pinned in guests/SHA256SUMS"
        assert ours[name] == python_pins.get(name), f"{name}: not the digest Python's build pins"
        assert f'"{name}"' in script, f"guests/download.sh does not use {name}"


def test_download_refuses_an_intel_mac_in_one_line(tmp_path: Path) -> None:
    result = run_download(tmp_path, "Darwin", "x86_64")
    assert result.returncode != 0
    assert result.stdout == ""
    lines = result.stderr.strip().splitlines()
    assert len(lines) == 1 and "Intel" in lines[0], result.stderr


def build_scripts() -> list[Path]:
    """The scripts the eight programs build with, and the download script they all need."""
    paths = [GUESTS / "download.sh", GUESTS / "perl" / "lib_index.sh"]
    paths += [GUESTS / program / "build.sh" for program in PROGRAMS]
    paths.append(GUESTS / "perl" / "recipes" / "wasi-cc")
    return paths


def test_program_builds_call_no_linux_only_command() -> None:
    problems = []
    for path in build_scripts():
        rel = path.relative_to(REPO_ROOT)
        lines = path.read_text(encoding="utf-8").splitlines()
        code = [line for line in lines if not line.lstrip().startswith("#")]
        for line in code:
            for pattern, what in LINUX_ONLY.items():
                if re.search(pattern, line):
                    problems.append(f"{rel}: {what}: {line.strip()}")
        # sha256sum comes from GNU coreutils, and older macOS has only shasum: a script that runs
        # one asks whether sha256sum is there and runs shasum when it is not.
        text = "\n".join(code)
        if re.search(r"\bsha256sum\b", text) and not (
            "command -v sha256sum" in text and "shasum -a 256" in text
        ):
            problems.append(f"{rel}: sha256sum with no shasum in its place")
    assert not problems, "\n".join(problems)
