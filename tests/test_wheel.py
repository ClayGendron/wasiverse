"""The wheel carries the native `wasiverse` command in its scripts folder: the pack step that puts
it there, what a packed wheel holds, and the command it installs, run as `wasiverse`, as
`python -m wasiverse` and as the binary itself."""

from __future__ import annotations

import csv
import email
import importlib.util
import io
import os
import stat
import subprocess
import sys
import zipfile
from pathlib import Path
from types import ModuleType

import pytest

from tests._fixtures import REPO_ROOT, require_javascript
from tests._install import (
    EXE,
    DemoCatalog,
    built_command,
    check_the_commands,
    check_the_help,
    check_the_signal,
    clean_env,
    version_line,
)

SCRIPT = REPO_ROOT / "release" / "pack_wheel.py"
WHEEL_ENV = "WASIVERSE_WHEEL"
LICENCE_FILES = ("LICENSE", "THIRD-PARTY-NOTICES.md")


def _pack_wheel() -> ModuleType:
    spec = importlib.util.spec_from_file_location("pack_wheel", SCRIPT)
    assert spec and spec.loader
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def _plain_wheel(
    name: str = "demo", version: str = "1.0", licences: tuple[str, ...] = LICENCE_FILES
) -> bytes:
    """A small wheel as a builder writes it: a package, metadata, the licence files named and
    RECORD."""
    pw = _pack_wheel()
    dist = f"{name}-{version}.dist-info"
    files = {
        f"{name}/__init__.py": b"VALUE = 1\n",
        f"{dist}/METADATA": f"Metadata-Version: 2.4\nName: {name}\nVersion: {version}\n".encode(),
        f"{dist}/WHEEL": b"Wheel-Version: 1.0\nGenerator: test\nRoot-Is-Purelib: false\n"
        b"Tag: py3-none-any\n",
    }
    for licence in licences:
        files[f"{dist}/licenses/{licence}"] = f"the text of {licence}\n".encode()
    record = "".join(f"{n},{pw._record_hash(d)},{len(d)}\n" for n, d in files.items())
    record += f"{dist}/RECORD,,\n"
    buf = io.BytesIO()
    with zipfile.ZipFile(buf, "w") as z:
        for n, d in files.items():
            z.writestr(n, d)
        z.writestr(f"{dist}/RECORD", record)
    return buf.getvalue()


def test_a_packed_wheel_records_the_command_and_marks_it_executable() -> None:
    pw = _pack_wheel()
    binary = b"\x7fELF not really\n" * 100
    packed = pw.pack(_plain_wheel(), binary, "wasiverse")
    assert _record_problems(packed) == []
    with zipfile.ZipFile(io.BytesIO(packed)) as z:
        info = z.getinfo("demo-1.0.data/scripts/wasiverse")
        assert z.read(info) == binary
        assert stat.S_IMODE(info.external_attr >> 16) == 0o755
        names = z.namelist()
        assert names[-1] == "demo-1.0.dist-info/RECORD"
        record = z.read(names[-1]).decode()
    assert record.endswith("demo-1.0.dist-info/RECORD,,\n")
    assert record.count("demo-1.0.data/scripts/wasiverse,sha256=") == 1


def test_packing_is_deterministic_and_refuses_a_second_command() -> None:
    pw = _pack_wheel()
    plain = _plain_wheel()
    first = pw.pack(plain, b"binary", "wasiverse")
    assert pw.pack(plain, b"binary", "wasiverse") == first
    with pytest.raises(pw.PackError, match="already holds wasiverse"):
        pw.pack(first, b"binary", "wasiverse")


def test_a_wheel_without_its_licence_or_notices_is_refused() -> None:
    pw = _pack_wheel()
    for missing in LICENCE_FILES:
        kept = tuple(n for n in LICENCE_FILES if n != missing)
        with pytest.raises(pw.PackError, match=f"has no demo-1.0.dist-info/licenses/{missing}"):
            pw.pack(_plain_wheel(licences=kept), b"binary", "wasiverse")


def test_the_record_check_names_a_member_that_does_not_match() -> None:
    pw = _pack_wheel()
    packed = pw.pack(_plain_wheel(), b"binary", "wasiverse")
    buf = io.BytesIO()
    with zipfile.ZipFile(io.BytesIO(packed)) as src, zipfile.ZipFile(buf, "w") as dst:
        for info in src.infolist():
            data = src.read(info)
            dst.writestr(info, b"VALUE = 2\n" if info.filename.endswith("__init__.py") else data)
    assert _record_problems(buf.getvalue()) == ["demo/__init__.py: RECORD says " + _row(packed)]


def _record_problems(wheel: bytes) -> list[str]:
    """Each member whose bytes do not match its RECORD line, or that has none."""
    pw = _pack_wheel()
    problems = []
    with zipfile.ZipFile(io.BytesIO(wheel)) as z:
        record_name = next(n for n in z.namelist() if n.endswith(".dist-info/RECORD"))
        rows = {r[0]: r for r in csv.reader(io.StringIO(z.read(record_name).decode())) if r}
        for name in z.namelist():
            if name == record_name:
                continue
            row = rows.get(name)
            data = z.read(name)
            if row is None:
                problems.append(f"{name}: no RECORD line")
            elif row[1] != pw._record_hash(data) or row[2] != str(len(data)):
                problems.append(f"{name}: RECORD says {row[1]} {row[2]}")
    return problems


def _row(wheel: bytes) -> str:
    with zipfile.ZipFile(io.BytesIO(wheel)) as z:
        for line in z.read("demo-1.0.dist-info/RECORD").decode().splitlines():
            name, digest, size = line.split(",")
            if name == "demo/__init__.py":
                return f"{digest} {size}"
    raise AssertionError("no row")


def _fresh_venv(tmp_path: Path, wheel: Path) -> Path:
    """A new virtual environment with `wheel` installed offline; its scripts folder."""
    venv = tmp_path / "venv"
    env = clean_env()
    subprocess.run(
        ["uv", "venv", "--offline", "--quiet", "--python", sys.executable, str(venv)],
        check=True,
        env=env,
    )
    scripts = venv / ("Scripts" if EXE else "bin")
    python = scripts / f"python{EXE}"
    subprocess.run(
        ["uv", "pip", "install", "--offline", "--quiet", "--no-deps"]
        + ["--python", str(python), str(wheel)],
        check=True,
        env=env,
    )
    return scripts


def test_a_packed_wheel_installs_a_working_command(tmp_path: Path) -> None:
    pw = _pack_wheel()
    cmd = built_command()
    wheel = tmp_path / "demo-1.0-py3-none-any.whl"
    wheel.write_bytes(pw.pack(_plain_wheel(), cmd.read_bytes(), f"wasiverse{EXE}"))
    scripts = _fresh_venv(tmp_path, wheel)
    done = subprocess.run(
        [str(scripts / f"wasiverse{EXE}"), "--version"],
        capture_output=True,
        stdin=subprocess.DEVNULL,
    )
    assert (done.returncode, done.stdout) == (0, version_line(cmd))


def _release_wheel() -> Path:
    """The wasiverse wheel this tree packed: `$WASIVERSE_WHEEL`, else the newest under
    build/wheels/. Where the variable is set and the file is missing, the check fails."""
    named = os.environ.get(WHEEL_ENV)
    if named:
        path = Path(named)
        if not path.is_file():
            pytest.fail(f"${WHEEL_ENV} names {path}, which is not a file", pytrace=False)
        return path
    found = sorted((REPO_ROOT / "build" / "wheels").glob("wasiverse-*.whl"), key=os.path.getmtime)
    if not found:
        pytest.skip(f"no wasiverse wheel under build/wheels/ and ${WHEEL_ENV} is not set")
    return found[-1]


def test_the_wheel_holds_the_command_licences_and_readme() -> None:
    wheel = _release_wheel()
    data = wheel.read_bytes()
    assert _record_problems(data) == []
    with zipfile.ZipFile(io.BytesIO(data)) as z:
        names = z.namelist()
        dist = next(n.split("/")[0] for n in names if n.split("/")[0].endswith(".dist-info"))
        stem = dist.removesuffix(".dist-info")
        scripts = [n for n in names if n.startswith(f"{stem}.data/scripts/")]
        assert len(scripts) == 1 and scripts[0].rsplit("/", 1)[1] in ("wasiverse", "wasiverse.exe")
        assert stat.S_IMODE(z.getinfo(scripts[0]).external_attr >> 16) == 0o755
        root = REPO_ROOT / "LICENSE"
        assert z.read(f"{dist}/licenses/LICENSE") == root.read_bytes()
        notices = z.read(f"{dist}/licenses/THIRD-PARTY-NOTICES.md").decode()
        assert notices.startswith("# Third-party notices")
        assert f"{dist}/entry_points.txt" not in names
        meta = email.message_from_bytes(z.read(f"{dist}/METADATA"))
    readme = (REPO_ROOT / "python" / "README.md").read_text(encoding="utf-8")
    assert meta.get_payload().strip() == readme.strip()
    assert meta["Description-Content-Type"].startswith("text/markdown")
    urls = dict(u.split(", ", 1) for u in meta.get_all("Project-URL") or [])
    assert {"Homepage", "Documentation", "Install", "Source", "Issues"} <= set(urls)
    assert set(meta.get_all("License-File") or []) == {"LICENSE", "THIRD-PARTY-NOTICES.md"}


def test_the_wheels_command_passes_from_every_door(tmp_path: Path) -> None:
    wheel = _release_wheel()
    cmd = built_command()
    scripts = _fresh_venv(tmp_path, wheel)
    installed = scripts / f"wasiverse{EXE}"
    expected = version_line(installed)
    assert expected.startswith(b"wasiverse ")
    env = clean_env(WASIVERSE_NO_DOWNLOAD="1")
    # Help needs no guest and runs everywhere; the commands below need Linux.
    check_the_help([str(scripts / f"python{EXE}"), "-m", "wasiverse"], [str(installed)], env)
    demo = DemoCatalog(tmp_path / "demo")
    store = demo.stock(installed, tmp_path / "store")
    env = clean_env(WASIVERSE_STORE=str(store), WASIVERSE_NO_DOWNLOAD="1")
    check_the_commands([str(installed)], env, expected, demo)
    check_the_commands([str(scripts / f"python{EXE}"), "-m", "wasiverse"], env, expected, demo)
    # The binary built from this tree, which the wheel's is a release build of.
    check_the_commands([str(cmd)], env, version_line(cmd), demo)


def test_the_linux_only_checks_skip_elsewhere(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    demo = DemoCatalog(tmp_path / "demo")
    monkeypatch.setattr(sys, "platform", "darwin")
    with pytest.raises(pytest.skip.Exception, match="needs Linux"):
        check_the_commands(["wasiverse"], {}, b"", demo)
    with pytest.raises(pytest.skip.Exception, match="needs Linux"):
        check_the_signal(["wasiverse"], {}, demo)


def _without_the_command(wheel: bytes) -> tuple[bytes, bytes, str]:
    """A packed wheel taken back to what maturin writes, with the command it held and that
    command's name: the script and its RECORD line are dropped, every other member kept."""
    with zipfile.ZipFile(io.BytesIO(wheel)) as src:
        scripts = [n for n in src.namelist() if "/scripts/" in n and ".data/" in n]
        assert len(scripts) == 1, scripts
        binary = src.read(scripts[0])
        buf = io.BytesIO()
        with zipfile.ZipFile(buf, "w", zipfile.ZIP_DEFLATED) as dst:
            for info in src.infolist():
                if info.filename == scripts[0]:
                    continue
                data = src.read(info)
                if info.filename.endswith(".dist-info/RECORD"):
                    lines = data.decode().splitlines(keepends=True)
                    data = "".join(x for x in lines if not x.startswith(scripts[0] + ",")).encode()
                dst.writestr(info, data)
    return buf.getvalue(), binary, scripts[0].rsplit("/", 1)[1]


def test_the_release_packs_a_built_wheel_with_its_unsigned_command(tmp_path: Path) -> None:
    """The release's path for one row, on a wheel and a command built on this machine: the wheel
    maturin wrote and the bare binary go in, a wheel comes out whose RECORD line and mode are the
    command's, which uv installs into a fresh environment where the command runs; the same inputs
    give the same bytes; a wheel that already holds the command is refused; and the archive, the
    wheel and the npm package carry the bare binary's bytes."""
    pw = _pack_wheel()
    built = _release_wheel()
    plain, binary, name = _without_the_command(built.read_bytes())
    plain_wheel = tmp_path / "plain" / built.name
    plain_wheel.parent.mkdir()
    plain_wheel.write_bytes(plain)
    bare = tmp_path / ("wasiverse-bare" + (".exe" if name.endswith(".exe") else ""))
    bare.write_bytes(binary)
    bare.chmod(0o755)
    outs = []
    for run in ("one", "two"):
        out = tmp_path / run
        done = subprocess.run(
            [sys.executable, "-I", str(SCRIPT), str(plain_wheel), str(bare), "--out", str(out)],
            capture_output=True,
            text=True,
        )
        assert done.returncode == 0, done.stderr
        outs.append((out / built.name).read_bytes())
    assert outs[0] == outs[1]
    packed = outs[0]
    assert _record_problems(packed) == []
    record_hash = pw._record_hash(binary)
    with zipfile.ZipFile(io.BytesIO(packed)) as z:
        dist = next(n.split("/")[0] for n in z.namelist() if ".dist-info/" in n)
        script = f"{dist.removesuffix('.dist-info')}.data/scripts/{name}"
        assert stat.S_IMODE(z.getinfo(script).external_attr >> 16) == 0o755
        rows = z.read(f"{dist}/RECORD").decode().splitlines()
    assert f"{script},{record_hash},{len(binary)}" in rows
    with pytest.raises(pw.PackError, match="already holds"):
        pw.pack(packed, binary, name)
    wheel = tmp_path / "installed" / built.name
    wheel.parent.mkdir()
    wheel.write_bytes(packed)
    scripts = _fresh_venv(tmp_path, wheel)
    ran = subprocess.run(
        [str(scripts / name), "--version"], capture_output=True, stdin=subprocess.DEVNULL
    )
    assert ran.returncode == 0 and ran.stdout.startswith(b"wasiverse "), ran

    # The archive, the npm package and the wheel of one row hold one set of bytes.
    spec = importlib.util.spec_from_file_location("archives", REPO_ROOT / "release" / "archives.py")
    assert spec and spec.loader
    a = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(a)
    target = "x86_64-unknown-linux-gnu"
    archive = a.make_archive(target, binary, b"licence", b"readme", b"notices")
    package = tmp_path / "npm"
    package.mkdir()
    (package / "package.json").write_text(
        '{"name": "demo-platform", "version": "1.0.0", "files": ["bin/wasiverse"]}',
        encoding="utf-8",
    )
    (package / "bin").mkdir()
    (package / "bin" / "wasiverse").write_bytes(binary)
    npm = require_javascript("npm", addon=False)
    done = subprocess.run(
        [npm, "pack", "--pack-destination", str(tmp_path), "--ignore-scripts"],
        cwd=package,
        capture_output=True,
        text=True,
        env=clean_env(npm_config_cache=str(tmp_path / "npm-cache"), npm_config_offline="true"),
    )
    assert done.returncode == 0, done.stderr
    tgz = (tmp_path / "demo-platform-1.0.0.tgz").read_bytes()
    assert a.same_binary(target, binary, archive, tgz, packed) == []
