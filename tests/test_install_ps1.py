"""install.ps1, run as a user runs it on Windows, under Windows PowerShell (`powershell`) and
PowerShell 7 (`pwsh`), against a made-up release on a loopback server that counts every request.
It installs the command and the command runs, from a file and through `Invoke-Expression` of its
text as the install page's line does; it stops before unpacking on any digest it cannot match and
on a body too large; a copy cut short runs nothing; and `-AddToPath` keeps the user's stored
`Path` as it was, adding the folder. Each check skips, naming what is absent, where a shell is
missing or the machine is not Windows. The `-AddToPath` check rewrites the user's `Path` (and
puts it back), so it runs only where `WASIVERSE_TEST_USER_PATH` is 1. Where
`WASIVERSE_REQUIRE_POWERSHELL` is 1, as on the Windows CI leg, every one of those skips is a
failure instead, so a leg that ran nothing cannot look green."""

from __future__ import annotations

import os
import platform
import re
import shutil
import subprocess
import sys
from pathlib import Path
from typing import NoReturn

import pytest

from tests_wasiverse import _fixtures
from tests_wasiverse._fixtures import REPO_ROOT
from tests_wasiverse._install import (
    GuestServer,
    built_command,
    clean_env,
    dead_url,
    serving,
    version_line,
)
from tests_wasiverse.test_install_sh import (
    INSTALL_VARIABLES,
    archives,
    crate_version,
    publish,
    renderer,
    sha256,
    sums_text,
)

SCRIPT = REPO_ROOT / "release" / "install" / "install.ps1"
SHELLS = ("powershell", "pwsh")
USER_PATH_VARIABLE = "WASIVERSE_TEST_USER_PATH"
REQUIRE_VARIABLE = "WASIVERSE_REQUIRE_POWERSHELL"
LAST_LINE_START = "if ($true) { & $WasiverseInstall"


def absent(reason: str) -> NoReturn:
    """Skip, naming what is absent; a failure where the run asked for every check to run."""
    if os.environ.get(REQUIRE_VARIABLE) == "1":
        pytest.fail(f"{reason}, and {REQUIRE_VARIABLE} is 1", pytrace=False)
    _fixtures.absent(reason, REQUIRE_VARIABLE)


# What PowerShell 7 adds to an error it wraps: colour codes, and a bar that opens each new line.
COLOUR = re.compile(r"\x1b\[[0-9;]*m")
WRAP_BAR = re.compile(r"^[ \t]*\|[ \t]?", re.MULTILINE)


def said(text: str, output: str) -> bool:
    """Whether `output` holds `text`, all whitespace aside: PowerShell wraps a long error to the
    host's width, a wrap may fall anywhere in a message, and PowerShell 7 colours the error and
    opens each wrapped line with a bar."""
    plain = WRAP_BAR.sub("", COLOUR.sub("", output))
    return "".join(text.split()) in "".join(plain.split())


def test_a_wrapped_and_coloured_error_is_still_read() -> None:
    shown = (
        "\x1b[31;1mWrite-Error: SHA256SUMS gives aaaa for the zip, and this script gives\x1b[0m\n"
        "\x1b[36;1m     | \x1b[31;1mbbbb; nothing was installed.\x1b[0m\n"
    )
    assert said("and this script gives bbbb; nothing was installed.", shown)
    assert said("this script gives bb bb", "this script gives\r\nbbbb")
    assert not said("this script gives cccc", shown)


def windows_target() -> str:
    machine = platform.machine().lower()
    return (
        "aarch64-pc-windows-msvc" if machine in ("arm64", "aarch64") else "x86_64-pc-windows-msvc"
    )


@pytest.fixture(params=SHELLS)
def ps(request: pytest.FixtureRequest) -> str:
    """The PowerShell to run: Windows PowerShell 5.1 and PowerShell 7, each where it is."""
    name = str(request.param)
    found = shutil.which(name)
    if found is None:
        absent(f"{name} is absent")
    if sys.platform != "win32":
        absent("install.ps1 installs the Windows command; this check runs on Windows")
    return found


@pytest.fixture(scope="module")
def real_zip() -> tuple[bytes, Path]:
    """A zip of the command built from this tree, packed as the release packs it."""
    cmd = built_command()
    data = archives().make_archive(
        windows_target(),
        cmd.read_bytes(),
        (REPO_ROOT / "LICENSE").read_bytes(),
        (REPO_ROOT / "crates" / "wasiverse" / "README.md").read_bytes(),
        b"third-party notices\n",
    )
    return data, cmd


class Release:
    """A release of this tree's version holding the real zip, served with install.ps1 rendered
    for it."""

    def __init__(self, tmp: Path, zip_and_cmd: tuple[bytes, Path]) -> None:
        a = archives()
        self.tmp = tmp
        self.version = crate_version()
        self.target = windows_target()
        self.archive, self.cmd = zip_and_cmd
        self.name = a.archive_name(self.version, self.target)
        self.digest = sha256(self.archive)
        text = renderer().render(
            SCRIPT.read_text(encoding="utf-8"),
            "install.ps1",
            self.version,
            [(self.name, self.digest)],
        )
        self.script = tmp / "install.ps1"
        self.script.write_text(text, encoding="utf-8")
        self.dest = tmp / "bin"
        self.files = {self.name: self.archive, "SHA256SUMS": sums_text([(self.name, self.digest)])}

    def env(self, url: str | None = None) -> dict[str, str]:
        """The environment of every run: the loopback mirror is always set, so no run can reach
        the default address, and the install folder is this check's own."""
        env = {k: v for k, v in clean_env().items() if k not in INSTALL_VARIABLES}
        env["WASIVERSE_INSTALL_BASE_URL"] = url or dead_url()
        env["WASIVERSE_INSTALL_DIR"] = str(self.dest)
        return env

    def run(
        self, ps: str, command: list[str]
    ) -> tuple[subprocess.CompletedProcess[str], GuestServer]:
        served = publish(self.tmp / "served", self.files)
        with serving(served, f"wasiverse-v{self.version}") as server:
            done = subprocess.run(
                [ps, "-NoProfile", "-NonInteractive", "-ExecutionPolicy", "Bypass", *command],
                env=self.env(server.url),
                capture_output=True,
                text=True,
                stdin=subprocess.DEVNULL,
            )
        return done, server

    def install(self, ps: str, *args: str) -> tuple[subprocess.CompletedProcess[str], GuestServer]:
        return self.run(ps, ["-File", str(self.script), *args])


@pytest.fixture
def release(tmp_path: Path, ps: str, real_zip: tuple[bytes, Path]) -> Release:
    return Release(tmp_path, real_zip)


def test_a_message_the_host_wraps_still_matches() -> None:
    wrapped = "wasiverse: SHA256SUMS is larger than\r\n    1048576 bytes; nothing was\ninstalled"
    assert said("SHA256SUMS is larger than 1048576 bytes", wrapped)
    assert not said("SHA256SUMS is smaller", wrapped)


def assert_installed(
    done: subprocess.CompletedProcess[str], server: GuestServer, r: Release
) -> None:
    assert done.returncode == 0, done.stderr
    tag = f"wasiverse-v{r.version}"
    assert server.paths == [f"/{tag}/{r.name}", f"/{tag}/SHA256SUMS"]
    assert said(f"sha256: {r.digest}, verified against this script's digests", done.stdout)
    assert sorted(p.name for p in r.dest.iterdir()) == [
        "LICENSE",
        "README.md",
        "THIRD-PARTY-NOTICES.md",
        "wasiverse.exe",
    ]
    ran = subprocess.run(
        [str(r.dest / "wasiverse.exe"), "--version"],
        capture_output=True,
        stdin=subprocess.DEVNULL,
    )
    assert (ran.returncode, ran.stdout) == (0, version_line(r.cmd))


def test_it_installs_the_command_and_the_command_runs(release: Release, ps: str) -> None:
    done, server = release.install(ps)
    assert_installed(done, server, release)
    assert said("Run this script again with -AddToPath", done.stdout)


def test_it_installs_through_invoke_expression(release: Release, ps: str) -> None:
    # The install page's route: the text is read whole and handed to Invoke-Expression, with the
    # options in the environment.
    command = f"Get-Content -Raw -LiteralPath '{release.script}' | Invoke-Expression"
    done, server = release.run(ps, ["-Command", command])
    assert_installed(done, server, release)


def _stopped(done: subprocess.CompletedProcess[str], release: Release) -> str:
    out = done.stdout + done.stderr
    assert done.returncode != 0
    assert said("nothing was installed", out)
    assert not release.dest.exists()
    return out


def test_one_changed_byte_stops_it(release: Release, ps: str) -> None:
    changed = bytearray(release.archive)
    changed[len(changed) // 2] ^= 0x01
    release.files[release.name] = bytes(changed)
    done, _ = release.install(ps)
    assert said(sha256(bytes(changed)), _stopped(done, release))


def test_a_missing_line_in_sha256sums_stops_it(release: Release, ps: str) -> None:
    release.files["SHA256SUMS"] = b""
    done, _ = release.install(ps)
    assert said(f"has no line for {release.name}", _stopped(done, release))


def test_sha256sums_that_disagrees_with_the_script_stops_it(release: Release, ps: str) -> None:
    swapped = archives().make_archive(release.target, b"MZ not the command", b"", b"", b"")
    release.files[release.name] = swapped
    release.files["SHA256SUMS"] = sums_text([(release.name, sha256(swapped))])
    done, _ = release.install(ps)
    assert said("and this script gives " + release.digest, _stopped(done, release))


def test_a_sums_file_too_large_is_refused(release: Release, ps: str) -> None:
    filler = b"".join(b"%064x  padding-%d\n" % (i, i) for i in range(14000))
    release.files["SHA256SUMS"] = sums_text([(release.name, release.digest)]) + filler
    done, _ = release.install(ps)
    assert said("SHA256SUMS is larger than 1048576 bytes", _stopped(done, release))


def test_a_script_cut_short_runs_nothing(release: Release, ps: str) -> None:
    # Cuts through the file, and at every character of the last line, each handed to
    # Invoke-Expression in one PowerShell; none may make a request or install anything.
    text = release.script.read_text(encoding="utf-8")
    head = text.rindex(LAST_LINE_START)
    cuts = [int(len(text) * f) for f in (0.2, 0.5, 0.8, 0.95)] + list(range(head, len(text) - 1))
    folder = release.tmp / "cuts"
    folder.mkdir()
    for n, cut in enumerate(cuts):
        (folder / f"{n:04d}.txt").write_text(text[:cut], encoding="utf-8")
    loop = (
        f"Get-ChildItem -LiteralPath '{folder}' -Filter *.txt | ForEach-Object "
        "{ try { Get-Content -Raw -LiteralPath $_.FullName | Invoke-Expression } catch { } }"
    )
    done, server = release.run(ps, ["-Command", loop])
    assert server.hits == 0, done.stdout
    assert not release.dest.exists()


def test_add_to_path_keeps_the_stored_path(release: Release, ps: str) -> None:
    if os.environ.get(USER_PATH_VARIABLE) != "1":
        absent(f"{USER_PATH_VARIABLE} is not 1: this check rewrites the user's Path")
    import winreg  # Windows only, as the fixture `ps` ensures

    stored = r"%USERPROFILE%\wasiverse-check-entry;C:\wasiverse-check-plain"
    access = winreg.KEY_READ | winreg.KEY_SET_VALUE
    with winreg.OpenKey(winreg.HKEY_CURRENT_USER, "Environment", 0, access) as key:
        found: tuple[str, int] | None
        try:
            found = winreg.QueryValueEx(key, "Path")
        except FileNotFoundError:
            found = None
        try:
            winreg.SetValueEx(key, "Path", 0, winreg.REG_EXPAND_SZ, stored)
            done, server = release.install(ps, "-AddToPath")
            assert_installed(done, server, release)
            value, kind = winreg.QueryValueEx(key, "Path")
            assert kind == winreg.REG_EXPAND_SZ
            assert value == f"{release.dest};{stored}"
            with pytest.raises(FileNotFoundError):
                winreg.QueryValueEx(key, "WASIVERSE_INSTALL_PATH_CHANGED")
        finally:
            # The script sets and clears a throwaway variable to announce the change; an install
            # stopped between the two would leave it behind.
            for name in ("Path", "WASIVERSE_INSTALL_PATH_CHANGED"):
                if name == "Path" and found is not None:
                    winreg.SetValueEx(key, "Path", 0, found[1], found[0])
                    continue
                try:
                    winreg.DeleteValue(key, name)
                except FileNotFoundError:
                    pass
