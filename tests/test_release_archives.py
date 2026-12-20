"""The release's archive names and contents: one name per platform the command is published for,
an archive that holds the command and its three papers at its top level and nothing else, made
the same way every time, and binstall's address that names the same files."""

from __future__ import annotations

import importlib.util
import io
import sys
import tarfile
import tomllib
import zipfile
from pathlib import Path
from types import ModuleType

import pytest

from tests_wasiverse._fixtures import REPO_ROOT

ARCHIVES = REPO_ROOT / "release" / "archives.py"
VERSION = "1.2.3"
MEMBERS = ["wasiverse", "LICENSE", "README.md", "THIRD-PARTY-NOTICES.md"]
CONTRACT = {
    "x86_64-unknown-linux-gnu",
    "aarch64-unknown-linux-gnu",
    "x86_64-apple-darwin",
    "aarch64-apple-darwin",
    "x86_64-pc-windows-msvc",
    "aarch64-pc-windows-msvc",
}


def load(path: Path, name: str) -> ModuleType:
    spec = importlib.util.spec_from_file_location(name, path)
    assert spec and spec.loader
    module = importlib.util.module_from_spec(spec)
    sys.modules[name] = module
    spec.loader.exec_module(module)
    return module


def archives() -> ModuleType:
    return load(ARCHIVES, "archives")


def test_one_archive_and_one_binary_name_per_contract_row() -> None:
    a = archives()
    assert set(a.TARGETS) == CONTRACT
    names = [a.archive_name(VERSION, t) for t in a.TARGETS]
    binaries = [a.binary_name(VERSION, t) for t in a.TARGETS]
    assert len(set(names) | set(binaries)) == 2 * len(CONTRACT)
    for t in a.TARGETS:
        windows = t.endswith("-windows-msvc")
        ext = ".zip" if windows else ".tar.gz"
        assert a.archive_name(VERSION, t) == f"wasiverse-{VERSION}-{t}{ext}"
        assert a.binary_name(VERSION, t) == f"wasiverse-{VERSION}-{t}" + (".exe" if windows else "")
    with pytest.raises(ValueError):
        a.archive_name(VERSION, "riscv64gc-unknown-linux-gnu")
    with pytest.raises(ValueError):
        a.archive_name("1.2.3/../x", "x86_64-unknown-linux-gnu")


def _papers(folder: Path) -> dict[str, Path]:
    files = {
        "binary": folder / "built-binary",
        "license": folder / "LICENSE.txt",
        "readme": folder / "readme-source.md",
        "notices": folder / "notices-source.md",
    }
    for key, path in files.items():
        path.write_bytes(f"{key} bytes\n".encode())
    files["binary"].chmod(0o600)
    return files


def _members(data: bytes, name: str) -> list[tuple[str, int, bytes]]:
    if name.endswith(".zip"):
        with zipfile.ZipFile(io.BytesIO(data)) as z:
            return [(i.filename, (i.external_attr >> 16) & 0o7777, z.read(i)) for i in z.infolist()]
    out = []
    with tarfile.open(fileobj=io.BytesIO(data), mode="r:gz") as t:
        for m in t.getmembers():
            assert m.isfile(), m.name
            f = t.extractfile(m)
            assert f is not None
            out.append((m.name, m.mode, f.read()))
    return out


@pytest.mark.parametrize("target", ["x86_64-unknown-linux-gnu", "aarch64-pc-windows-msvc"])
def test_an_archive_holds_the_four_files_at_its_root(tmp_path: Path, target: str) -> None:
    a = archives()
    files = _papers(tmp_path)
    out = tmp_path / "out"
    code = a.main(
        ["pack", "--version", VERSION, "--target", target, "--out", str(out)]
        + [f"--{key}={path}" for key, path in files.items()]
    )
    assert code == 0
    name = a.archive_name(VERSION, target)
    assert sorted(p.name for p in out.iterdir()) == [name]
    data = (out / name).read_bytes()
    exe = ".exe" if target.endswith("-windows-msvc") else ""
    got = _members(data, name)
    assert [m[0] for m in got] == [MEMBERS[0] + exe, *MEMBERS[1:]]
    assert [m[2] for m in got] == [b"binary bytes\n", b"license bytes\n"] + [
        b"readme bytes\n",
        b"notices bytes\n",
    ]
    assert [m[1] for m in got] == [0o755, 0o644, 0o644, 0o644]

    # No time of packing reaches the bytes: the gzip header carries no time and no name (its
    # flags byte is 0 and its MTIME field zero), and every member carries one fixed time.
    if name.endswith(".tar.gz"):
        assert data[:3] == b"\x1f\x8b\x08"
        assert data[3] == 0 and data[4:8] == b"\0\0\0\0"
        with tarfile.open(fileobj=io.BytesIO(data), mode="r:gz") as t:
            assert {m.mtime for m in t.getmembers()} == {315532800}
            assert {(m.uid, m.gid, m.uname, m.gname) for m in t.getmembers()} == {(0, 0, "", "")}
    else:
        with zipfile.ZipFile(io.BytesIO(data)) as z:
            assert {i.date_time for i in z.infolist()} == {(1980, 1, 1, 0, 0, 0)}

    # The same inputs give the same bytes, whenever and wherever they are packed.
    for path in files.values():
        path.touch()
    again = tmp_path / "again"
    a.main(
        ["pack", "--version", VERSION, "--target", target, "--out", str(again)]
        + [f"--{key}={path}" for key, path in files.items()]
    )
    assert (again / name).read_bytes() == data


def test_binstalls_address_names_each_archive() -> None:
    a = archives()
    meta = tomllib.loads((REPO_ROOT / "crates" / "wasiverse" / "Cargo.toml").read_text())
    binstall = meta["package"]["metadata"]["binstall"]
    overrides = binstall.get("overrides", {})
    repo = "https://github.com/ClayGendron/wasiverse"
    for t in a.TARGETS:
        row = {**binstall, **overrides.get(t, {})}
        url = (
            row["pkg-url"]
            .replace("{ repo }", repo)
            .replace("{ version }", VERSION)
            .replace("{ target }", t)
        )
        assert url == f"{repo}/releases/download/wasiverse-v{VERSION}/{a.archive_name(VERSION, t)}"
        assert row["pkg-fmt"] == ("zip" if t.endswith("-windows-msvc") else "tgz")
    assert set(overrides) == {t for t in a.TARGETS if t.endswith("-windows-msvc")}


NPM = REPO_ROOT / "crates" / "wasiverse-node"


def test_each_row_names_its_npm_package_and_whether_it_has_a_wheel() -> None:
    import json

    a = archives()
    root = json.loads((NPM / "package.json").read_text(encoding="utf-8"))
    names = {}
    for t in a.TARGETS:
        folder = NPM / "npm" / a.npm_folder(t)
        names[t] = json.loads((folder / "package.json").read_text(encoding="utf-8"))["name"]
        assert names[t] == f"@wasiverse/native-{a.npm_folder(t)}"
        assert a.has_wheel(t)
    assert sorted(root["optionalDependencies"]) == sorted(names.values())
    assert sorted(p.name for p in (NPM / "npm").iterdir()) == sorted(a.NPM_FOLDERS.values())
    with pytest.raises(ValueError):
        a.npm_folder("riscv64gc-unknown-linux-gnu")


def _npm_tgz(target: str, binary: bytes) -> bytes:
    """A platform package as `npm pack` writes it: its files under `package/`, gzipped."""
    a = archives()
    raw = io.BytesIO()
    with tarfile.open(fileobj=raw, mode="w:gz") as t:
        for name, data in (
            ("package/package.json", b"{}"),
            (f"package/bin/{a.member_name(target)}", binary),
        ):
            info = tarfile.TarInfo(name)
            info.size = len(data)
            t.addfile(info, io.BytesIO(data))
    return raw.getvalue()


def _wheel_with(
    binary: bytes, script: str = "wasiverse", mode: int = 0o755, recorded: bytes | None = None
) -> bytes:
    """A wheel holding `binary` as its script, at `mode`, with a RECORD line for `recorded`
    (the binary itself unless given)."""
    import base64
    import hashlib

    name = f"demo-1.0.data/scripts/{script}"
    digest = hashlib.sha256(binary if recorded is None else recorded).digest()
    line = f"{name},sha256={base64.urlsafe_b64encode(digest).rstrip(b'=').decode()},{len(binary)}"
    raw = io.BytesIO()
    with zipfile.ZipFile(raw, "w") as z:
        z.writestr("demo/__init__.py", b"")
        info = zipfile.ZipInfo(name)
        info.external_attr = (0o100000 | mode) << 16
        z.writestr(info, binary)
        z.writestr("demo-1.0.dist-info/RECORD", f"{line}\ndemo-1.0.dist-info/RECORD,,\n")
    return raw.getvalue()


@pytest.mark.parametrize("target", ["x86_64-unknown-linux-gnu", "x86_64-pc-windows-msvc"])
def test_every_packed_copy_of_the_command_is_the_bare_binary(target: str) -> None:
    a = archives()
    binary = b"the command\n" * 50
    other = b"another build\n" * 50
    archive = a.make_archive(target, binary, b"l", b"r", b"n")
    script = a.member_name(target)
    assert (
        a.same_binary(
            target, binary, archive, _npm_tgz(target, binary), _wheel_with(binary, script)
        )
        == []
    )
    # Each copy that differs is named; the others are not.
    wrong = a.same_binary(
        target,
        binary,
        a.make_archive(target, other, b"l", b"r", b"n"),
        _npm_tgz(target, binary),
        _wheel_with(other, script),
    )
    assert [line.split(":")[0] for line in wrong] == ["archive", "wheel"]
    assert all(a._sha256(other) in line for line in wrong)
    wrong = a.same_binary(
        target, binary, archive, _npm_tgz(target, other), _wheel_with(binary, script)
    )
    assert [line.split(":")[0] for line in wrong] == ["npm package"]
    # A row with a wheel must be given it.
    assert a.same_binary(target, binary, archive, _npm_tgz(target, binary), None) == [
        f"{target} has a wheel and none was given"
    ]


@pytest.mark.parametrize(
    "target",
    [
        "aarch64-linux-android",
        "x86_64-linux-android",
        "aarch64-unknown-linux-musl",
        "x86_64-unknown-linux-musl",
    ],
)
def test_android_and_musl_are_not_rows_of_the_release(target: str) -> None:
    a = archives()
    refused = "is not a target the command is published for"
    for name in (a.archive_name, a.binary_name):
        with pytest.raises(ValueError, match=refused):
            name(VERSION, target)
    for of_row in (a.npm_folder, a.has_wheel):
        with pytest.raises(ValueError, match=refused):
            of_row(target)
    with pytest.raises(ValueError, match=refused):
        a.same_binary(target, b"x", b"x", b"x", None)


def test_the_wheels_record_line_and_mode_must_say_the_same() -> None:
    a = archives()
    target = "x86_64-unknown-linux-gnu"
    binary = b"the command\n" * 50
    archive = a.make_archive(target, binary, b"l", b"r", b"n")
    npm = _npm_tgz(target, binary)
    assert a.same_binary(target, binary, archive, npm, _wheel_with(binary, mode=0o755)) == []
    assert a.same_binary(target, binary, archive, npm, _wheel_with(binary, mode=0o644)) == [
        "wheel: the command's mode is 0o644, not 0o755"
    ]
    wrong = a.same_binary(target, binary, archive, npm, _wheel_with(binary, recorded=b"x"))
    assert len(wrong) == 1 and wrong[0].startswith("wheel: RECORD gives the command sha256=")


def test_the_same_command_names_the_copy_that_differs(tmp_path: Path) -> None:
    a = archives()
    target = "x86_64-unknown-linux-gnu"
    files = {
        "binary": b"bytes\n",
        "archive": a.make_archive(target, b"bytes\n", b"", b"", b""),
        "npm": _npm_tgz(target, b"other\n"),
        "wheel": _wheel_with(b"bytes\n"),
    }
    args = ["same", "--target", target]
    for key, data in files.items():
        (tmp_path / key).write_bytes(data)
        args += [f"--{key}", str(tmp_path / key)]
    assert a.main(args) == 1
    files["npm"] = _npm_tgz(target, b"bytes\n")
    (tmp_path / "npm").write_bytes(files["npm"])
    assert a.main(args) == 0


CONTAINER_CHECK = REPO_ROOT / "release" / "container_check.sh"


def _script(path: Path, body: str) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text("#!/bin/sh\n" + body, encoding="utf-8")
    path.chmod(0o755)


def _tgz(path: Path, members: dict[str, bytes]) -> None:
    with tarfile.open(path, "w:gz") as tar:
        for name, data in members.items():
            info = tarfile.TarInfo(name)
            info.size, info.mode = len(data), 0o755
            tar.addfile(info, io.BytesIO(data))


@pytest.mark.skipif(sys.platform == "win32", reason="the check is a POSIX shell script")
def test_the_container_check_runs_from_folders_named_by_relative_paths(tmp_path: Path) -> None:
    """The release names the packed files and the tools by paths from the working directory, and
    the check changes directory to load the addon. A tool found only from where it started
    would be lost there, and every container row would fail."""
    import shutil
    import subprocess

    if shutil.which("sha256sum") is None:
        pytest.skip("sha256sum is not on PATH")
    line = "wasiverse 9.9.9 (stand-in)"
    says = f'case " $* " in *" --version "*) echo "{line}" ;; esac\n'
    packed = tmp_path / "check" / "packed"
    _script(packed / "wasiverse-9.9.9-stand-in", says)
    _tgz(packed / "wasiverse-9.9.9-stand-in.tar.gz", {"wasiverse": ("#!/bin/sh\n" + says).encode()})
    _tgz(packed / "wasiverse-9.9.9.tgz", {"package/bin/wasiverse.cjs": b""})
    _tgz(packed / "wasiverse-native-linux-x86_64-9.9.9.tgz", {"package/package.json": b"{}"})
    names = sorted(p.name for p in packed.iterdir())
    sums = subprocess.run(
        ["sha256sum", *names], cwd=packed, check=True, capture_output=True, text=True
    ).stdout
    (packed / "PACKED_SHA256SUMS").write_text(sums, encoding="utf-8")
    tools = tmp_path / "check" / "tools"
    _script(tools / "node" / "bin" / "node", says)
    _script(tools / "bun" / "bun", says)
    # The container's Python runs the programs' check; the stand-in keeps the words it was given.
    _script(tools / "python" / "bin" / "python3", 'echo "$@" > "$(dirname "$0")/said"\n')
    for release, source in (
        ("check/stage1", f"--from {tmp_path}/check/stage1"),
        ("catalog", "--catalog-release"),
    ):
        done = subprocess.run(
            ["sh", str(CONTAINER_CHECK), "check/packed", "linux-x86_64", "check/tools", release],
            cwd=tmp_path,
            capture_output=True,
            text=True,
        )
        assert done.returncode == 0, done.stderr
        assert "ok: every packed copy of the command runs here" in done.stdout
        assert "ok: the archive's command, the wheel and the npm package run" in done.stdout
        said = (tools / "python" / "bin" / "said").read_text(encoding="utf-8").split()
        assert said[:3] == ["-I", str(REPO_ROOT / "release" / "run_release_programs.py"), "--work"]
        assert " ".join(said[4:]).startswith(source + " --command "), said
        assert said[said.index("--node") + 1] == str(tools / "node" / "bin" / "node")
