"""Which crate may do what: the engine and the system-call layer link no network client, and
only the catalog's store downloads."""

from __future__ import annotations

import subprocess
import tomllib
from pathlib import Path

import pytest

REPO_ROOT = Path(__file__).resolve().parents[1]

# Crates that open network connections, by any route a Rust program commonly takes.
NETWORK_CLIENTS = frozenset(
    {
        "ureq",
        "reqwest",
        "hyper",
        "hyper-util",
        "curl",
        "isahc",
        "attohttpc",
        "rustls",
        "native-tls",
        "openssl",
        "socket2",
        "mio",
        "tokio",
    }
)


def features(package: str) -> str:
    """Every feature of `package` but `all-arch`, which only adds Wasmtime's other targets."""
    manifest = tomllib.loads((REPO_ROOT / "crates" / package / "Cargo.toml").read_text())
    return ",".join(sorted(f for f in manifest.get("features", {}) if f != "all-arch"))


def linked_crates(package: str) -> set[str]:
    """The names of every crate `package` links in a normal build, with its features on."""
    tree = subprocess.run(
        [
            "cargo",
            "tree",
            "-p",
            package,
            "-e",
            "normal",
            "--features",
            features(package),
            "--prefix",
            "none",
            "--format",
            "{p}",
            "--offline",
        ],
        cwd=REPO_ROOT,
        capture_output=True,
        text=True,
        check=True,
    ).stdout
    return {line.split()[0] for line in tree.splitlines() if line.strip()}


@pytest.mark.parametrize("package", ["wasiverse-core", "wasiverse-wasi-p1"])
def test_the_engine_and_the_system_calls_link_no_network_client(package: str) -> None:
    linked = linked_crates(package)
    assert package in linked
    assert linked & NETWORK_CLIENTS == set()


def test_the_catalogs_store_is_what_downloads() -> None:
    assert "ureq" in linked_crates("wasiverse-store")
