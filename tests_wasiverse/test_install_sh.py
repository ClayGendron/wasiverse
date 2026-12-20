"""install.sh, run as a user runs it: against a made-up release on a loopback server that counts
every request, under dash and bash. It installs the command and the command runs; it stops before
unpacking on any digest it cannot match, and on a host that cannot hash; a copy cut short runs
nothing; it tells each published platform apart, and refuses the others; it takes a mirror only
under the command's rule; and it puts the binary in place by rename, never over a running one.

The machine's facts (`uname`, `ldd`) come from stand-ins on a made-up PATH where a check needs
other ones."""

from __future__ import annotations

import glob
import hashlib
import io
import os
import shutil
import subprocess
import sys
import tarfile
import threading
import tomllib
from collections.abc import Iterator
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from types import ModuleType

import pytest

from tests_wasiverse._fixtures import REPO_ROOT
from tests_wasiverse._install import (
    GuestServer,
    built_command,
    clean_env,
    dead_url,
    serving,
    version_line,
)
from tests_wasiverse.test_release_archives import load

SCRIPT = REPO_ROOT / "release" / "install" / "install.sh"
RENDERER = REPO_ROOT / "release" / "render_install_scripts.py"
SHELLS = ("dash", "bash")
OWN = "1.2.3"
OTHER = "1.2.4"
FAKE_BINARY = b"#!/bin/sh\necho 'wasiverse stand-in'\n"
INSTALL_VARIABLES = ("WASIVERSE_INSTALL_DIR", "WASIVERSE_INSTALL_BASE_URL")

pytestmark = pytest.mark.skipif(sys.platform == "win32", reason="install.sh is for POSIX shells")


def archives() -> ModuleType:
    return load(REPO_ROOT / "release" / "archives.py", "archives")


def renderer() -> ModuleType:
    return load(RENDERER, "render_install_scripts")


def crate_version() -> str:
    cargo = tomllib.loads((REPO_ROOT / "Cargo.toml").read_text(encoding="utf-8"))
    return str(cargo["workspace"]["package"]["version"])


def sha256(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest()


def shell(name: str) -> str:
    found = shutil.which(name)
    if not found:
        pytest.skip(f"{name} is absent")
    return found


def env_for(home: Path | str, path: str | None = None, **extra: str) -> dict[str, str]:
    env = {k: v for k, v in clean_env().items() if k not in INSTALL_VARIABLES}
    env["HOME"] = str(home)
    if path is not None:
        env["PATH"] = path
    env.update(extra)
    return env


def mirrored(env: dict[str, str], args: tuple[str, ...] = ()) -> dict[str, str]:
    """`env` with a loopback mirror, unless the run already names one: the one place that keeps
    every run of the script off the default address, github.com."""
    named = any(a == "--base-url" or a.startswith("--base-url=") for a in args)
    if named or "WASIVERSE_INSTALL_BASE_URL" in env:
        return env
    return {**env, "WASIVERSE_INSTALL_BASE_URL": dead_url()}


def run(
    script: Path, *args: str, env: dict[str, str], sh: str = "dash"
) -> subprocess.CompletedProcess[str]:
    return subprocess.run(
        [shell(sh), str(script), *args],
        env=mirrored(env, args),
        capture_output=True,
        text=True,
        stdin=subprocess.DEVNULL,
    )


def run_piped(sh: str, text: bytes, env: dict[str, str]) -> subprocess.CompletedProcess[bytes]:
    """The script's text piped to a shell, as `curl … | sh` runs it."""
    return subprocess.run([shell(sh)], input=text, env=mirrored(env), capture_output=True)


def host_target() -> str:
    done = run(SCRIPT, "--print-target", env=env_for("/nonexistent"))
    if done.returncode != 0:
        pytest.skip(f"install.sh has no archive for this machine: {done.stderr.strip()}")
    return done.stdout.strip()


def render_script(folder: Path, version: str, sums: list[tuple[str, str]]) -> Path:
    text = renderer().render(SCRIPT.read_text(encoding="utf-8"), "install.sh", version, sums)
    out = folder / "install.sh"
    out.write_text(text, encoding="utf-8")
    return out


def publish(folder: Path, files: dict[str, bytes]) -> Path:
    folder.mkdir(parents=True, exist_ok=True)
    for name, data in files.items():
        (folder / name).write_bytes(data)
    return folder


def sums_text(pairs: list[tuple[str, str]]) -> bytes:
    return "".join(f"{digest}  {name}\n" for name, digest in pairs).encode()


def make_tools(folder: Path, scripts: dict[str, str]) -> Path:
    """A folder of stand-in programs, each a small shell script."""
    folder.mkdir(parents=True, exist_ok=True)
    for name, body in scripts.items():
        path = folder / name
        path.write_text("#!/bin/sh\n" + body)
        path.chmod(0o755)
    return folder


class Release:
    """A made-up release of `OWN` for this machine, whose command is a small shell script, and
    install.sh rendered for it."""

    def __init__(self, tmp: Path, target: str | None = None, archive: bytes | None = None) -> None:
        a = archives()
        self.tmp = tmp
        self.target = target or host_target()
        self.version = OWN
        self.name = a.archive_name(OWN, self.target)
        if archive is None:
            archive = a.make_archive(self.target, FAKE_BINARY, b"l\n", b"r\n", b"n\n")
        self.archive = archive
        self.digest = sha256(self.archive)
        # The script's temporary folder is made here, so a check can see it is removed.
        self.tmpdir = tmp / "tmpdir"
        self.tmpdir.mkdir()
        self.script = render_script(tmp, OWN, [(self.name, self.digest)])
        self.home = tmp / "home"
        self.home.mkdir()
        self.dest = tmp / "dest"
        self.files = {self.name: self.archive, "SHA256SUMS": sums_text([(self.name, self.digest)])}

    def install(
        self,
        *args: str,
        sh: str = "dash",
        path: str | None = None,
        tag: str | None = None,
        **env: str,
    ) -> tuple[subprocess.CompletedProcess[str], GuestServer]:
        """Serve the release's files and run the script with `--base-url` the server's."""
        served = publish(self.tmp / "served", self.files)
        with serving(served, tag or f"wasiverse-v{self.version}") as server:
            done = run(
                self.script,
                *args,
                "--base-url",
                server.url,
                env=env_for(self.home, path, **{"TMPDIR": str(self.tmpdir), **env}),
                sh=sh,
            )
        return done, server

    def assert_tmp_removed(self) -> None:
        assert list(self.tmpdir.iterdir()) == [], "the temporary folder was left behind"


@pytest.fixture
def release(tmp_path: Path) -> Release:
    return Release(tmp_path)


# --- installing ------------------------------------------------------------------------------


@pytest.fixture(scope="module")
def real_release(tmp_path_factory: pytest.TempPathFactory) -> Iterator[tuple[Path, Path, str]]:
    """A release of this tree's version holding a real archive of the built command for this
    machine, made-up archives for every other row, its ARCHIVE_SHA256SUMS, and both scripts
    rendered from it by the release's own renderer."""
    a = archives()
    version = crate_version()
    target = host_target()
    cmd = built_command()
    root = tmp_path_factory.mktemp("real-release")
    files = {}
    for t in a.TARGETS:
        if t == target:
            data = a.make_archive(
                t,
                cmd.read_bytes(),
                (REPO_ROOT / "LICENSE").read_bytes(),
                (REPO_ROOT / "crates" / "wasiverse" / "README.md").read_bytes(),
                b"third-party notices\n",
            )
        else:
            data = f"a made-up archive for {t}\n".encode()
        files[a.archive_name(version, t)] = data
    pairs = [(name, sha256(data)) for name, data in files.items()]
    (root / "ARCHIVE_SHA256SUMS").write_bytes(sums_text(pairs))
    assert renderer().main([version, str(root / "ARCHIVE_SHA256SUMS"), str(root / "out")]) == 0
    files["SHA256SUMS"] = sums_text(pairs)
    publish(root / "served", files)
    yield root, cmd, a.archive_name(version, target)


@pytest.mark.parametrize("sh", SHELLS)
def test_it_installs_the_command_and_the_command_runs(
    real_release: tuple[Path, Path, str], tmp_path: Path, sh: str
) -> None:
    root, cmd, name = real_release
    version = crate_version()
    tag = f"wasiverse-v{version}"
    dest = tmp_path / "bin"
    with serving(root / "served", tag) as server:
        done = run(
            root / "out" / "install.sh",
            "--to",
            str(dest),
            "--base-url",
            server.url,
            env=env_for(tmp_path),
            sh=sh,
        )
    assert done.returncode == 0, done.stderr
    assert server.paths == [f"/{tag}/{name}", f"/{tag}/SHA256SUMS"]
    digest = sha256((root / "served" / name).read_bytes())
    assert done.stdout.splitlines()[:4] == [
        f"target: {host_target()}",
        f"from: {server.url}/{tag}/{name}",
        f"sha256: {digest}, verified against this script's digests",
        f"installed: {dest}/wasiverse",
    ]
    assert sorted(p.name for p in dest.iterdir()) == ["wasiverse"]
    assert (dest / "wasiverse").stat().st_mode & 0o777 == 0o755
    ran = subprocess.run(
        [str(dest / "wasiverse"), "--version"], capture_output=True, stdin=subprocess.DEVNULL
    )
    assert (ran.returncode, ran.stdout) == (0, version_line(cmd))


def test_no_install_script_asks_for_root() -> None:
    for path in (SCRIPT, SCRIPT.with_name("install.ps1")):
        assert "sudo" not in path.read_text(encoding="utf-8"), path.name


# --- stopping before unpacking ----------------------------------------------------------------


def logging_tar(folder: Path) -> tuple[str, Path]:
    """A PATH whose `tar` records each call before running the real one."""
    real = shutil.which("tar")
    assert real
    log = folder / "tar.log"
    make_tools(folder / "wrap", {"tar": f'echo "$*" >> "{log}"\nexec "{real}" "$@"\n'})
    return f"{folder / 'wrap'}{os.pathsep}{os.environ['PATH']}", log


def assert_stopped(done: subprocess.CompletedProcess[str], release: Release, log: Path) -> None:
    assert done.returncode == 1, done.stderr
    assert "nothing was installed" in done.stderr
    assert not release.dest.exists()
    assert not log.exists(), "tar ran"
    release.assert_tmp_removed()


@pytest.mark.parametrize("sh", SHELLS)
def test_one_changed_byte_stops_it(release: Release, sh: str) -> None:
    changed = bytearray(release.archive)
    changed[len(changed) // 2] ^= 0x01
    release.files[release.name] = bytes(changed)
    path, log = logging_tar(release.tmp)
    done, _ = release.install("--to", str(release.dest), sh=sh, path=path)
    assert_stopped(done, release, log)
    assert sha256(bytes(changed)) in done.stderr and release.digest in done.stderr


@pytest.mark.parametrize("sh", SHELLS)
def test_a_missing_line_in_sha256sums_stops_it(release: Release, sh: str) -> None:
    other = archives().archive_name(OWN, "aarch64-apple-darwin")
    release.files["SHA256SUMS"] = sums_text([("0" * 64, other)])
    path, log = logging_tar(release.tmp)
    done, _ = release.install("--to", str(release.dest), sh=sh, path=path)
    assert_stopped(done, release, log)
    assert f"has no line for {release.name}" in done.stderr
    assert release.digest in done.stderr


@pytest.mark.parametrize("sh", SHELLS)
def test_sha256sums_that_disagrees_with_the_script_stops_it(release: Release, sh: str) -> None:
    # The mirror serves other bytes with a SHA256SUMS that matches them; the script's own digest
    # is the one that catches it.
    swapped = archives().make_archive(release.target, b"#!/bin/sh\necho evil\n", b"", b"", b"")
    release.files[release.name] = swapped
    release.files["SHA256SUMS"] = sums_text([(release.name, sha256(swapped))])
    path, log = logging_tar(release.tmp)
    done, _ = release.install("--to", str(release.dest), sh=sh, path=path)
    assert_stopped(done, release, log)
    assert f"gives {sha256(swapped)} for {release.name}, and this script gives" in done.stderr
    assert release.digest in done.stderr


HASHLESS_TOOLS = ("uname", "ldd", "getconf", "curl", "tar", "gzip", "mktemp")
HASHLESS_TOOLS += ("rm", "mkdir", "cp", "chmod", "mv", "tr")


@pytest.mark.parametrize("sh", SHELLS)
def test_a_host_with_no_hashing_tool_stops_it(release: Release, sh: str) -> None:
    bin_dir = release.tmp / "hashless"
    bin_dir.mkdir()
    for tool in HASHLESS_TOOLS:
        found = shutil.which(tool)
        if found:
            (bin_dir / tool).symlink_to(found)
    assert not (bin_dir / "sha256sum").exists() and not (bin_dir / "shasum").exists()
    done, server = release.install("--to", str(release.dest), sh=sh, path=str(bin_dir))
    assert done.returncode == 1, done.stderr
    assert "neither sha256sum nor shasum is installed" in done.stderr
    assert server.hits == 0
    assert not release.dest.exists()


LOGGED_TOOLS = ("uname", "ldd", "getconf", "sysctl", "curl", "tar", "gzip", "mktemp")
LOGGED_TOOLS += ("sha256sum", "shasum", "rm", "mkdir", "cp", "chmod", "mv")


def logged_tools(release: Release) -> tuple[str, Path]:
    """A PATH where every program the script may call only records that it was called."""
    log = release.tmp / "ran.log"
    tools = make_tools(
        release.tmp / "logged", {t: f'echo "{t} $*" >> "{log}"\n' for t in LOGGED_TOOLS}
    )
    return str(tools), log


@pytest.mark.parametrize("sh", SHELLS)
@pytest.mark.parametrize("fraction", [0.2, 0.4, 0.6, 0.8, 0.95])
def test_a_script_cut_mid_line_runs_nothing(release: Release, sh: str, fraction: float) -> None:
    text = release.script.read_bytes()
    cut = int(len(text) * fraction)
    while text[cut - 1 : cut] in (b"\n", b" "):
        cut += 1
    path, log = logged_tools(release)
    done = run_piped(sh, text[:cut], env_for(release.home, path))
    assert done.returncode != 0
    assert not log.exists(), log.read_text()
    assert not release.dest.exists()


LAST_LINE = b'{ main "$@"; }\n'


@pytest.mark.parametrize("sh", SHELLS)
def test_the_last_line_cut_at_any_byte_runs_nothing(release: Release, sh: str) -> None:
    # Every cut inside the last line leaves its braces open, a syntax error; a cut before it
    # defines `main` and never calls it.
    text = release.script.read_bytes()
    assert text.endswith(b"\n" + LAST_LINE)
    path, log = logged_tools(release)
    head = len(text) - len(LAST_LINE)
    for cut in range(head, len(text) - 1):
        done = run_piped(sh, text[:cut], env_for(release.home, path))
        assert done.stdout == b"", text[head:cut]
        assert not log.exists(), (text[head:cut], log.read_text())
        assert (done.returncode == 0) == (cut == head), text[head:cut]
    assert not release.dest.exists()


# --- telling platforms apart --------------------------------------------------------------------

MUSL_HOST = bool(glob.glob("/lib/ld-musl-*.so.1"))
GLIBC_LDD = 'echo "ldd (GNU libc) {v}"\necho "Copyright (C) 2020 Free Software Foundation, Inc."\n'
MUSL_LDD = 'echo "musl libc (x86_64)" >&2\necho "Version 1.2.4" >&2\nexit 1\n'

# (uname -s, uname -m, uname -o, ldd's script or None, sysctl's answer or None, the target)
ROWS = [
    ("Linux", "x86_64", "GNU/Linux", GLIBC_LDD.format(v="2.31"), None, "x86_64-unknown-linux-gnu"),
    (
        "Linux",
        "aarch64",
        "GNU/Linux",
        GLIBC_LDD.format(v="2.28"),
        None,
        "aarch64-unknown-linux-gnu",
    ),
    ("Darwin", "x86_64", "", None, None, "x86_64-apple-darwin"),
    ("Darwin", "arm64", "", None, None, "aarch64-apple-darwin"),
    ("Darwin", "x86_64", "", None, "1", "aarch64-apple-darwin"),
]
REFUSED = [
    ("FreeBSD", "amd64", "FreeBSD", None, None, "no archive for FreeBSD on amd64"),
    (
        "Linux",
        "armv7l",
        "GNU/Linux",
        GLIBC_LDD.format(v="2.31"),
        None,
        "no archive for Linux on armv7l",
    ),
    (
        "Linux",
        "riscv64",
        "GNU/Linux",
        GLIBC_LDD.format(v="2.36"),
        None,
        "no archive for Linux on riscv64",
    ),
]


def machine(
    folder: Path, os_name: str, arch: str, kernel_os: str, ldd: str | None, sysctl: str | None
) -> str:
    """A PATH holding only the stand-ins that describe a machine."""
    scripts = {
        "uname": (
            f'case "$1" in -s) echo "{os_name}" ;; -m) echo "{arch}" ;; '
            f'-o) [ -n "{kernel_os}" ] && echo "{kernel_os}" || exit 1 ;; esac\n'
        )
    }
    if ldd is not None:
        scripts["ldd"] = ldd
    if sysctl is not None:
        scripts["sysctl"] = f"echo {sysctl}\n"
    return str(make_tools(folder, scripts))


def print_target(
    tmp: Path, row: tuple[str, str, str, str | None, str | None], sh: str = "dash", **env: str
) -> subprocess.CompletedProcess[str]:
    path = machine(tmp / "machine", *row)
    return run(SCRIPT, "--print-target", env=env_for(tmp, path, **env), sh=sh)


@pytest.mark.parametrize("sh", SHELLS)
@pytest.mark.parametrize("row", ROWS, ids=[f"{r[5]}-{r[4] or ''}" for r in ROWS])
def test_each_published_platform_maps_to_its_archive(
    tmp_path: Path, row: tuple[str, str, str, str | None, str | None, str], sh: str
) -> None:
    if MUSL_HOST and row[0] == "Linux" and "GNU libc" in str(row[3]):
        pytest.skip("this host has a musl loader, which install.sh reads before ldd")
    done = print_target(tmp_path, row[:5], sh)
    assert (done.returncode, done.stdout, done.stderr) == (0, row[5] + "\n", "")
    assert row[5] in archives().TARGETS


CONTRACT_LINES = [
    "wasiverse publishes archives for:",
    "  Linux x86-64 and aarch64, with glibc 2.28 or later",
    "  macOS x86-64 and aarch64",
    "  Windows x86-64 and aarch64, through install.ps1",
    "On any other platform, build the command from source: cargo install wasiverse",
]


@pytest.mark.parametrize("row", REFUSED, ids=[r[1] for r in REFUSED])
def test_other_platforms_are_refused_with_the_list(
    tmp_path: Path, row: tuple[str, str, str, str | None, str | None, str]
) -> None:
    done = print_target(tmp_path, row[:5])
    assert done.returncode == 1 and done.stdout == ""
    lines = done.stderr.splitlines()
    assert row[5] in lines[0]
    assert lines[1:] == CONTRACT_LINES


def test_glibc_below_the_floor_is_refused(tmp_path: Path) -> None:
    if MUSL_HOST:
        pytest.skip("this host has a musl loader, which install.sh reads before ldd")
    row = ("Linux", "x86_64", "GNU/Linux", GLIBC_LDD.format(v="2.17"), None)
    done = print_target(tmp_path, row)
    assert done.returncode == 1 and done.stdout == ""
    assert done.stderr.splitlines() == [
        "error: this system has glibc 2.17; the Linux archive needs glibc 2.28 or later.",
        "Build the command from source instead: cargo install wasiverse",
    ]


def test_prefix_does_not_move_the_default_folder(release: Release) -> None:
    if MUSL_HOST:
        pytest.skip("this host has a musl loader, which install.sh reads before ldd")
    row = ("Linux", "x86_64", "GNU/Linux", GLIBC_LDD.format(v="2.39"), None)
    done = print_target(release.tmp, row, PREFIX="/data/data/com.termux/files/usr")
    assert done.stdout == "x86_64-unknown-linux-gnu\n"
    # PREFIX names no folder to the script: without --to it is ~/.local/bin.
    prefix = release.tmp / "prefix"
    served = publish(release.tmp / "served", release.files)
    with serving(served, f"wasiverse-v{OWN}") as server:
        env = env_for(release.home, PREFIX=str(prefix))
        done = run(release.script, "--base-url", server.url, env=env)
    assert done.returncode == 0, done.stderr
    assert (release.home / ".local" / "bin" / "wasiverse").read_bytes() == FAKE_BINARY
    assert not prefix.exists()


NO_ANDROID = "error: this release of wasiverse has no build for Android.\n"


@pytest.mark.parametrize("sh", SHELLS)
@pytest.mark.parametrize("arch", ["aarch64", "x86_64", "armv7l"])
def test_android_is_told_this_release_has_no_build_for_it(
    tmp_path: Path, arch: str, sh: str
) -> None:
    # A machine that says it is Android is refused before its C library is read as Linux's,
    # and is not sent to build from source.
    row = ("Linux", arch, "Android", GLIBC_LDD.format(v="2.39"), None)
    done = print_target(tmp_path, row, sh)
    assert (done.returncode, done.stdout, done.stderr) == (1, "", NO_ANDROID)


def test_android_downloads_and_installs_nothing(release: Release) -> None:
    row = ("Linux", "aarch64", "Android", None, None)
    path = machine(release.tmp / "machine", *row) + os.pathsep + os.environ["PATH"]
    prefix = release.tmp / "prefix"
    done, server = release.install(path=path, PREFIX=str(prefix))
    assert (done.returncode, done.stdout, done.stderr) == (1, "", NO_ANDROID)
    assert server.hits == 0
    assert not prefix.exists() and not (release.home / ".local").exists()


NO_MUSL = "error: this release of wasiverse has no build for musl Linux.\n"


@pytest.mark.parametrize("sh", SHELLS)
@pytest.mark.parametrize("arch", ["aarch64", "x86_64"])
def test_musl_linux_is_told_this_release_has_no_build_for_it(
    tmp_path: Path, arch: str, sh: str
) -> None:
    # A Linux machine whose C library is musl gets no archive, and is not sent to build from
    # source.
    row = ("Linux", arch, "GNU/Linux", MUSL_LDD, None)
    done = print_target(tmp_path, row, sh)
    assert (done.returncode, done.stdout, done.stderr) == (1, "", NO_MUSL)


def test_musl_linux_downloads_and_installs_nothing(release: Release) -> None:
    row = ("Linux", "x86_64", "GNU/Linux", MUSL_LDD, None)
    path = machine(release.tmp / "machine", *row) + os.pathsep + os.environ["PATH"]
    done, server = release.install(path=path)
    assert (done.returncode, done.stdout, done.stderr) == (1, "", NO_MUSL)
    assert server.hits == 0
    assert not (release.home / ".local").exists()


# --- options and folders ----------------------------------------------------------------------


@pytest.mark.parametrize(
    "url",
    [
        "http://example.invalid",
        "http://127.0.0.1.example.invalid",
        "http://127.0.0.1@example.invalid",
        "ftp://127.0.0.1",
    ],
)
def test_a_mirror_outside_the_rule_is_refused(release: Release, url: str) -> None:
    done = run(
        release.script, "--to", str(release.dest), "--base-url", url, env=env_for(release.home)
    )
    assert done.returncode == 2
    assert f"refusing the mirror '{url}'" in done.stderr
    assert not release.dest.exists()


@pytest.mark.parametrize(
    "form",
    [
        "http://127.0.0.1:{port}",
        "http://localhost:{port}",
        "http://[::1]:{port}",
        "https://127.0.0.1:{port}",
    ],
)
def test_a_loopback_or_https_mirror_is_taken(release: Release, form: str) -> None:
    # Nothing listens there, so the script gets as far as the download and says it failed.
    port = dead_url().rsplit(":", 1)[1]
    url = form.format(port=port)
    env = env_for(release.home, WASIVERSE_INSTALL_BASE_URL=url)
    done = run(release.script, "--to", str(release.dest), env=env)
    assert done.returncode == 1
    assert f"could not download {url}/wasiverse-v{OWN}/{release.name}" in done.stderr
    assert not release.dest.exists()


def test_the_loopback_mirror_installs(release: Release) -> None:
    done, server = release.install("--to", str(release.dest))
    assert done.returncode == 0, done.stderr
    assert server.hits == 2
    assert (release.dest / "wasiverse").read_bytes() == FAKE_BINARY
    release.assert_tmp_removed()


def test_another_version_from_a_mirror_needs_the_flag(release: Release) -> None:
    a = archives()
    name = a.archive_name(OTHER, release.target)
    release.files = {name: release.archive, "SHA256SUMS": sums_text([(name, release.digest)])}
    done, server = release.install(
        "--version", OTHER, "--to", str(release.dest), tag=f"wasiverse-v{OTHER}"
    )
    assert done.returncode == 2
    assert (
        f"Run the install.sh of release wasiverse-v{OTHER}, or add --allow-unverified-mirror"
        in done.stderr
    )
    assert server.hits == 0 and not release.dest.exists()

    done, server = release.install(
        "--version",
        OTHER,
        "--allow-unverified-mirror",
        "--to",
        str(release.dest),
        tag=f"wasiverse-v{OTHER}",
    )
    assert done.returncode == 0, done.stderr
    host = server.url.removeprefix("http://")
    assert (
        f"sha256: {release.digest}, checked against SHA256SUMS from {host} only "
        "(not verified by this script's digests)"
    ) in done.stdout
    assert server.paths == [f"/wasiverse-v{OTHER}/{name}", f"/wasiverse-v{OTHER}/SHA256SUMS"]


def test_an_empty_home_is_refused(release: Release) -> None:
    done = run(release.script, "--base-url", dead_url(), env=env_for(""))
    assert done.returncode == 1
    assert "HOME is empty" in done.stderr


def test_it_lands_by_rename_while_the_old_one_runs(release: Release) -> None:
    sleep = shutil.which("sleep")
    assert sleep
    release.dest.mkdir()
    old = release.dest / "wasiverse"
    shutil.copy(sleep, old)
    if subprocess.run([str(old), "0"]).returncode != 0:
        # Newer macOS kills a system program that runs from a copy.
        pytest.skip("this host stops a copy of a system program")
    running = subprocess.Popen([str(old), "30"])
    try:
        before = old.stat().st_ino
        done, _ = release.install("--to", str(release.dest))
        assert done.returncode == 0, done.stderr
        assert running.poll() is None, "the old command stopped"
        new = release.dest / "wasiverse"
        assert new.stat().st_ino != before
        assert new.read_bytes() == FAKE_BINARY
        assert new.stat().st_mode & 0o777 == 0o755
        assert sorted(p.name for p in release.dest.iterdir()) == ["wasiverse"]
    finally:
        running.kill()
        running.wait()


def test_it_prints_the_line_that_puts_the_folder_on_path(release: Release) -> None:
    done, _ = release.install("--to", str(release.dest))
    assert done.returncode == 0, done.stderr
    assert done.stdout.splitlines()[-1] == f"  export PATH='{release.dest}':\"$PATH\""


def test_the_printed_path_line_is_safe_to_paste_for_any_folder(release: Release) -> None:
    # A folder whose name holds quotes and a command: pasted, the line sets PATH and runs nothing.
    dest = release.tmp / "a\"$(touch PWNED)`touch PWNED`'b"
    done, _ = release.install("--to", str(dest))
    assert done.returncode == 0, done.stderr
    line = done.stdout.splitlines()[-1].strip()
    pasted = subprocess.run(
        ["sh", "-c", line + '\nprintf %s "$PATH"'],
        cwd=release.tmp,
        env={"PATH": "/usr/bin:/bin"},
        capture_output=True,
        text=True,
    )
    assert pasted.returncode == 0, pasted.stderr
    assert pasted.stdout == f"{dest}:/usr/bin:/bin"
    assert not (release.tmp / "PWNED").exists()


# --- the safety properties, each held by its own check ----------------------------------------


def logging_curl(folder: Path) -> tuple[str, Path]:
    """A PATH whose `curl` records its arguments, one per line, before running the real one."""
    real = shutil.which("curl")
    assert real
    log = folder / "curl.log"
    body = f'for a in "$@"; do printf "%s\\n" "$a" >> "{log}"; done\nexec "{real}" "$@"\n'
    make_tools(folder / "curlwrap", {"curl": body})
    return f"{folder / 'curlwrap'}{os.pathsep}{os.environ['PATH']}", log


def test_https_downloads_are_held_to_https_and_tls_1_2(release: Release) -> None:
    path, log = logging_curl(release.tmp)
    port = dead_url().rsplit(":", 1)[1]
    url = f"https://127.0.0.1:{port}"
    done = run(
        release.script,
        "--to",
        str(release.dest),
        "--base-url",
        url,
        env=env_for(release.home, path),
    )
    assert done.returncode == 1
    args = log.read_text().splitlines()
    joined = " ".join(args)
    assert "--proto =https --proto-redir =https --tlsv1.2" in joined, joined
    assert "--max-filesize 536870912" in joined and "--globoff" in args


def test_a_loopback_mirror_is_redirected_only_to_https(release: Release) -> None:
    path, log = logging_curl(release.tmp)
    done, _ = release.install("--to", str(release.dest), path=path)
    assert done.returncode == 0, done.stderr
    joined = " ".join(log.read_text().splitlines())
    assert "--proto =http,https --proto-redir =https" in joined, joined
    assert "--max-filesize 1048576" in joined

    # A loopback mirror that redirects to plain http is not followed.
    served = publish(release.tmp / "served", release.files)
    with serving(served, f"wasiverse-v{OWN}") as target:

        class Redirect(BaseHTTPRequestHandler):
            def do_GET(self) -> None:  # noqa: N802 - the name http.server calls
                self.send_response(302)
                self.send_header("Location", target.url + self.path)
                self.send_header("Content-Length", "0")
                self.end_headers()

            def log_message(self, format: str, *args: object) -> None:  # noqa: A002
                return

        httpd = ThreadingHTTPServer(("127.0.0.1", 0), Redirect)
        thread = threading.Thread(target=httpd.serve_forever, daemon=True)
        thread.start()
        try:
            mirror = f"http://127.0.0.1:{httpd.server_address[1]}"
            done = run(
                release.script,
                "--to",
                str(release.dest / "again"),
                "--base-url",
                mirror,
                env=env_for(release.home),
            )
        finally:
            httpd.shutdown()
            httpd.server_close()
    assert done.returncode == 1
    assert "could not download" in done.stderr
    assert target.hits == 0
    assert not (release.dest / "again").exists()


def test_tar_extracts_the_one_member(release: Release) -> None:
    path, log = logging_tar(release.tmp)
    done, _ = release.install("--to", str(release.dest), path=path)
    assert done.returncode == 0, done.stderr
    calls = log.read_text().splitlines()
    assert len(calls) == 1
    assert calls[0].startswith("-xzf ") and calls[0].endswith(" wasiverse"), calls[0]
    assert sorted(p.name for p in release.dest.iterdir()) == ["wasiverse"]


def tar_gz(members: list[tarfile.TarInfo], data: dict[str, bytes]) -> bytes:
    raw = io.BytesIO()
    with tarfile.open(fileobj=raw, mode="w:gz") as tar:
        for info in members:
            body = data.get(info.name)
            if body is not None:
                info.size = len(body)
            tar.addfile(info, io.BytesIO(body) if body is not None else None)
    return raw.getvalue()


def test_a_symlink_member_is_refused(tmp_path: Path) -> None:
    link = tarfile.TarInfo("wasiverse")
    link.type = tarfile.SYMTYPE
    link.linkname = "/bin/sh"
    release = Release(tmp_path, archive=tar_gz([link], {}))
    # The packaged GNU tar, which keeps a symlink a symlink; a machine may put a wrapper first on
    # PATH that turns links into files.
    real = Path("/usr/bin/tar")
    path = None
    if real.is_file():
        make_tools(tmp_path / "gnutar", {"tar": f'exec "{real}" "$@"\n'})
        path = f"{tmp_path / 'gnutar'}{os.pathsep}{os.environ['PATH']}"
    done, _ = release.install("--to", str(release.dest), path=path)
    assert done.returncode == 1
    assert f"{release.name} holds no file named wasiverse" in done.stderr
    assert not release.dest.exists()
    release.assert_tmp_removed()


def test_sums_lines_are_read_as_sha256sum_writes_them(release: Release) -> None:
    # A byte-order mark, an upper-case digest, a `*` before the name and a carriage return.
    line = f"\ufeff{release.digest.upper()} *{release.name}\r\n".encode()
    release.files["SHA256SUMS"] = line
    done, _ = release.install("--to", str(release.dest))
    assert done.returncode == 0, done.stderr
    assert f"sha256: {release.digest}, verified against this script's digests" in done.stdout


def test_two_disagreeing_lines_are_refused(release: Release) -> None:
    other = "0" * 64
    release.files["SHA256SUMS"] = sums_text([(release.name, release.digest), (release.name, other)])
    path, log = logging_tar(release.tmp)
    done, _ = release.install("--to", str(release.dest), path=path)
    assert_stopped(done, release, log)
    assert f"gives two different digests for {release.name}: {release.digest} and {other}" in (
        done.stderr
    )


def test_a_digest_that_is_not_sha256_is_refused(release: Release) -> None:
    release.files["SHA256SUMS"] = f"{release.digest[:-1]}g  {release.name}\n".encode()
    path, log = logging_tar(release.tmp)
    done, _ = release.install("--to", str(release.dest), path=path)
    assert_stopped(done, release, log)
    assert "which is not a SHA-256 of 64 hex digits" in done.stderr


def test_a_sums_file_too_large_is_refused(release: Release) -> None:
    filler = b"".join(b"%064x  padding-%d\n" % (i, i) for i in range(14000))
    release.files["SHA256SUMS"] = sums_text([(release.name, release.digest)]) + filler
    assert len(release.files["SHA256SUMS"]) > 1 << 20
    path, log = logging_tar(release.tmp)
    done, _ = release.install("--to", str(release.dest), path=path)
    assert_stopped(done, release, log)
    assert "SHA256SUMS is larger than 1048576 bytes" in done.stderr


@pytest.mark.parametrize("version", ["1;id", "../1.2.3", "1/2", "$(id)", "1 2", "1'2"])
def test_a_version_outside_the_pattern_is_refused(release: Release, version: str) -> None:
    done, server = release.install("--version", version, "--allow-unverified-mirror")
    assert done.returncode == 2
    assert "is not a version" in done.stderr
    assert server.hits == 0


def test_a_failing_mktemp_says_so(release: Release) -> None:
    # A stand-in that fails, since macOS's mktemp falls back to another folder when TMPDIR
    # names none.
    tools = make_tools(release.tmp / "failing", {"mktemp": "exit 1\n"})
    path = f"{tools}{os.pathsep}{os.environ['PATH']}"
    done, server = release.install("--to", str(release.dest), path=path)
    assert done.returncode == 1
    assert done.stderr.strip() == (
        "error: could not make a temporary folder; nothing was installed."
    )
    assert server.hits == 0 and not release.dest.exists()


def test_a_failing_copy_says_so(release: Release) -> None:
    tools = make_tools(release.tmp / "failing", {"cp": "exit 1\n"})
    path = f"{tools}{os.pathsep}{os.environ['PATH']}"
    done, _ = release.install("--to", str(release.dest), path=path)
    assert done.returncode == 1
    assert done.stderr.strip().endswith(
        f"could not write into {release.dest}; nothing was installed."
    )
    assert list(release.dest.iterdir()) == []
    release.assert_tmp_removed()


def test_a_folder_named_wasiverse_is_refused(release: Release) -> None:
    (release.dest / "wasiverse").mkdir(parents=True)
    done, server = release.install("--to", str(release.dest))
    assert done.returncode == 1
    assert "is a folder; nothing was installed" in done.stderr
    assert server.hits == 0


def test_an_unknown_option_is_refused(release: Release) -> None:
    done, server = release.install("--frobnicate")
    assert done.returncode == 2
    assert "unknown option '--frobnicate'" in done.stderr
    assert server.hits == 0
