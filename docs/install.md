# Install

wasiverse is a library for Python, Node, Bun, and Rust, and a command, `wasiverse`. Pick the route your project already uses. The Python wheel puts the command on your path. The npm package installs it in your project, where `npx wasiverse` runs it. A Rust project that adds the crate gets no command on its path, and `cargo install wasiverse` puts one there.

```sh
pip install wasiverse
npm install wasiverse
cargo add wasiverse
```

Installing wasiverse does not install its programs. A program is downloaded on its own, once, and checked against its pins. A pin is a file's SHA-256 digest, written into the package when it is released. [The First Run](#the-first-run) below shows how.

## Platforms

| Platform | Release archive | Python wheel | npm package |
|---|---|---|---|
| Linux x86-64 and aarch64, glibc 2.28 or later | yes | yes | `@wasiverse/native-linux-x86_64`, `-aarch64` |
| macOS x86-64 and aarch64 | yes | yes | `@wasiverse/native-macos-x86_64`, `-aarch64` |
| Windows x86-64 and aarch64 | yes | yes | `@wasiverse/native-windows-x86_64`, `-aarch64` |

On another platform that Rust and Wasmtime support, build the command from source with `cargo install wasiverse`.

This release does not support Android or musl Linux such as Alpine.

## Python

```sh
pip install wasiverse
uv tool install wasiverse
pipx install wasiverse
```

The wheel needs Python 3.11 or later. It puts the `wasiverse` command on your path, and `python -m wasiverse` runs the same command. The library is `import wasiverse`. [Python](python.md) is its reference, and [Your First Run in Python](first-run.md) is the place to start.

## Node and Bun

```sh
npm install wasiverse
npx wasiverse run jq -n '[1,2]|add'
```

The package needs Node 22 or later, or Bun 1.2 or later. npm installs one platform package beside `wasiverse`, chosen by your operating system, processor, and C library. It holds the native addon and the command. No install script runs.

Under Bun, run the command with `bunx --bun wasiverse`. Without `--bun`, Bun hands the command to Node when Node is installed. The library is `import { Wasiverse } from "wasiverse"`. [Node and Bun](node.md) is its reference, and [Your First Run in Node and Bun](first-run-node.md) is the place to start.

## Rust

```sh
cargo install wasiverse
```

This builds the command from source with Rust 1.98 or later. `cargo binstall wasiverse` downloads the release's prebuilt archive instead. binstall checks no attestation, the signed record GitHub keeps of which build made each release file. To check one by hand, follow the steps under [Release Archives](#release-archives).

As a library, add `wasiverse` to `Cargo.toml` with `default-features = false` and `features = ["cache", "cranelift", "download"]` to leave out the command. [Rust](rust.md) is its reference, and [Your First Run in Rust](first-run-rust.md) is the place to start.

## Install Script

On Linux and macOS, one line installs the command from the release archive for your machine.

```sh
curl -LsSf https://github.com/ClayGendron/wasiverse/releases/download/wasiverse-v0.1.2/install.sh | sh
```

On Windows, run this in PowerShell.

```powershell
powershell -ExecutionPolicy Bypass -c "irm https://github.com/ClayGendron/wasiverse/releases/download/wasiverse-v0.1.2/install.ps1 | iex"
```

The script checks the archive's SHA-256 against the release's `SHA256SUMS` and against the digests written into the script itself. It unpacks nothing until both match. It prints the platform, the address, the digest, and which check it made.

It needs no root and no administrator. It installs `wasiverse` into `~/.local/bin`, or into `%LOCALAPPDATA%\Programs\wasiverse\bin` on Windows. It changes no shell file. When the folder is not on your path, it says how to add it. On Windows, `-AddToPath` adds it to your user path and leaves the path's other entries as they are.

Each release's script installs that release. For another version, use that release's script by changing the version in the address.

| `install.sh` | `install.ps1` | What it does |
|---|---|---|
| `--to <folder>` | `-InstallDir <folder>` | Installs into another folder. `WASIVERSE_INSTALL_DIR` does the same |
| `--version <v>` | `-Version <v>` | Installs version `<v>`, checked against that release's `SHA256SUMS` alone |
| `--base-url <url>` | `-BaseUrl <url>` | Downloads from a mirror that holds each release's files under its tag. It must be `https://`, or `http://` on a loopback address. `WASIVERSE_INSTALL_BASE_URL` does the same |
| `--allow-unverified-mirror` | `-AllowUnverifiedMirror` | Lets a mirror serve a version other than the script's own. Its only check is then the mirror's own `SHA256SUMS`, and without this option it is refused |
| `--print-target` | | Prints the archive's platform for this machine and stops |

In a pipe, options follow `sh -s --`. PowerShell takes them through a script block.

```sh
base=https://github.com/ClayGendron/wasiverse/releases/download/wasiverse-v0.1.2
curl -LsSf "$base/install.sh" | sh -s -- --to ~/bin
```

```powershell
$base = "https://github.com/ClayGendron/wasiverse/releases/download/wasiverse-v0.1.2"
& ([scriptblock]::Create((irm "$base/install.ps1"))) -Version <v>
```

To check the script before you run it, download it and verify its attestation.

```sh
base=https://github.com/ClayGendron/wasiverse/releases/download/wasiverse-v0.1.2
curl -LsSfO "$base/install.sh"
gh attestation verify install.sh --repo ClayGendron/wasiverse --signer-workflow ClayGendron/wasiverse/.github/workflows/release.yml --source-ref refs/tags/wasiverse-v0.1.2 --deny-self-hosted-runners
sh install.sh
```

## Homebrew, winget, and Scoop

Each release attaches three package manifests. Each names that release's archives and their SHA-256 digests.

- `wasiverse.rb` is a Homebrew formula for the macOS and Linux (glibc) archives, for a Homebrew tap.
- `ClayGendron.Wasiverse.yaml`, `ClayGendron.Wasiverse.installer.yaml`, and `ClayGendron.Wasiverse.locale.en-US.yaml` are a winget manifest for the Windows archives, for winget's package repository.
- `wasiverse.json` is a Scoop manifest for the Windows archives.

Scoop installs from the manifest's address.

```powershell
$base = "https://github.com/ClayGendron/wasiverse/releases/download/wasiverse-v0.1.2"
scoop install "$base/wasiverse.json"
```

## Release Archives

Each release attaches one archive per platform, named for its version and target. Name the version in the address. The repository's latest release may be another product's.

```sh
base=https://github.com/ClayGendron/wasiverse/releases/download/wasiverse-v0.1.2
archive=wasiverse-0.1.2-x86_64-unknown-linux-gnu.tar.gz
curl -fLO "$base/$archive"
curl -fLO "$base/SHA256SUMS"
sha256sum --check --ignore-missing SHA256SUMS
gh attestation verify "$archive" --repo ClayGendron/wasiverse --signer-workflow ClayGendron/wasiverse/.github/workflows/release.yml --source-ref refs/tags/wasiverse-v0.1.2 --deny-self-hosted-runners
tar -xzf "$archive"
```

Windows archives end in `.zip`. The command, `wasiverse`, sits at the archive's top level. Put it anywhere on your path.

## Signatures

The macOS command is signed. The Windows and Linux commands are not. Every route that downloads the command installs the same bytes for your platform. `cargo install wasiverse` builds the command on your machine, and that copy does not carry the project's signature.

On macOS, `wasiverse` is signed with a Developer ID certificate, for the hardened runtime, and notarized by Apple. A bare command cannot carry Apple's ticket. When a browser has downloaded it, macOS checks the notarization online the first time it opens, and offline that first launch is refused.

```sh
codesign --verify --strict wasiverse
codesign -dvvv wasiverse
spctl --assess --type execute -vv wasiverse
```

`codesign -dvvv` shows `Authority=Developer ID Application: …`, a `TeamIdentifier`, and `flags=0x10000(runtime)`. The release refuses a command whose `TeamIdentifier` is not the project's Apple team. `spctl` may answer that the code does not seem to be an app, since the command is not inside one.

On Windows, `wasiverse.exe` is not signed. SmartScreen may warn about a copy a browser downloaded, and runs it once you choose "Run anyway". Where Smart App Control is on, Windows 11 may block the command, and it has no setting that allows one program.

`SHA256SUMS` and the attestation check every file, signed or not.

## The First Run

A program's files are not part of any package. The command fetches a program the first time it runs it, checks each file against its pin, and keeps it for later runs in the store, the folder where wasiverse keeps programs.

```text
$ wasiverse run jq -n '[1,2]|add'
wasiverse: jq is not downloaded; fetching 3 files, 4.2 MiB from github.com
wasiverse: verified jq
3
```

The libraries never fetch during a run. Call `download` first, or run `wasiverse download` once.

```python
import wasiverse

# fetch jq once, then run it as often as you like
wasiverse.download("jq")
done = wasiverse.run("jq", ["-n", "[1,2]|add"])
```

- `wasiverse download jq python` fetches programs ahead of time. `wasiverse catalog` lists the catalog, the list of programs built into each package. [The Store](store.md#the-store) says how long a download waits before it gives up.
- `--no-download` turns first-run fetching off. A missing program then exits with status 3 and says how to get it.

[Environment Variables](store.md#environment-variables) lists the variables that turn fetching off, name a mirror, and name another store.

## Without a Network

Copy a program's files into a folder on the offline machine, then install them from there. Take them from the release of the wasiverse version you installed, which holds every file its catalog names. A program's files are the release's assets named for it, such as `jq.wasm.zst`, `jq-notices.zip`, and its compiled program, `jq-linux-x86_64-portable.cwasm.zst` on Linux x86-64. The files of `utils` start with `wasiverse-utils`. Copy every asset whose name starts with the program's name, or copy them all. Programs with sessions ship more than one WebAssembly file and more than one `.cwasm.zst` file per platform. The command reads only the files the program needs, by name, checks every pin, and opens no connection.

```sh
wasiverse download --from ./release-files jq
```

In Python, `wasiverse.download("jq", from_dir="./release-files")` does the same. [The Store and the Cache](store.md) says where each is kept.
