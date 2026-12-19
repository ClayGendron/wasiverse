# 231: The wasiverse release publishes every world with its proofs

- **Status:** drafted 2026-12-17, split out of 229; reviewed before the build in two rounds with 232's Decisions 1 to 5 (`../reviews/231-the-wasiverse-release-publishes-every-world-with-its-proofs-spec-2026-12-17.md`) and revised to it and to the owner's ruling "Sign from the first release" (`../decisions.md`). Signing is specification 233, which the same review covers. Built and reviewed 2026-12-17: the pull request's review reads "Lands" (`../reviews/231-the-wasiverse-release-publishes-every-world-with-its-proofs-pr-2026-12-17.md`); landed on pull request 151's branch (the landing notes).
- **Owner:** Clay Gendron
- **Kind:** the release recipe (constitution §5.6): `.github/workflows/wasiverse-release.yml`, one Windows check in `wasiverse-ci.yml`, scripts under `release/`, their checks under `tests_wasiverse/`. Its build makes the amendments to 229 listed below. No guest changes. Not structural.
- **Depends on:** 229, 232, and 227 (the glibc floor check). 233 depends on this one; a tag publishes only once both are built.
- **Research it stands on:** `../research/2026-12-17-how-wasiverse-installs-everywhere.md`, sections 4 and 9; the review above.

## Decisions

1. **One module names every file.** `release/archives.py` gives the targets of 229's contract table and, per target, `archive_name` (`wasiverse-<version>-<rust-target>.tar.gz`, `.zip` on Windows) and `binary_name` (`wasiverse-<version>-<rust-target>`, `.exe` on Windows). An archive holds `wasiverse[.exe]`, `LICENSE`, `README.md` and `THIRD-PARTY-NOTICES.md` at its root, with no folder, as 229's `bin-dir` needs. Every other step calls it.
2. **Build, sign, pack: one path for every row.** Ten rows: the eight hosted ones, and `aarch64-linux-android` and `x86_64-linux-android` built on Linux with the pinned NDK r27c, Cranelift on.
   - The build row makes the raw binary, the addon (on musl with `-C target-feature=-crt-static` for the addon's build alone; the command stays static) and the wheel without the binary. Android builds no wheel.
   - The macOS and Windows binaries go to 233's sign jobs, which build nothing; the other rows' binaries go on as built.
   - A `pack` job per row makes, from that one binary, the archive, the npm platform package (`npm pack`, a `.tgz`) and the final wheel. `release/pack_wheel.py`, which 229's build makes, adds `wasiverse-<v>.data/scripts/wasiverse[.exe]` at mode 755 with the standard library alone (`zipfile`, `hashlib`, `base64`, `csv`), members in a fixed order with fixed times, rewrites `RECORD`, and refuses a wheel that already holds the binary; nothing is added to `uv.lock`. The pack job then reads the result: the `RECORD` line's hash equals the binary's, the mode is 755, and the wheel installs with uv and runs.
   - Everything after reads the packed files. A row's binary has one digest in its archive, wheel, npm package and bare asset.
3. **Android is checked as a phone loads it.** Both rows link with `-C link-arg=-Wl,-z,max-page-size=16384`; a step reads every `LOAD` segment of the binary and of the `.node` with `llvm-readelf -l` and fails below `0x4000`.
4. **The release precompiles for Android too.** The precompile list gains both Android triples; its command has `all-arch`, without which `aarch64-linux-android` is refused (EXECUTED by the review). The manifest's `android-aarch64` and `android-x86_64` keys receive pins, whose engine hash is what a device checks (READ, `artifacts.rs:141-150`).
5. **Each row's tests run on its packed files, where the row runs, and a red one stops publishing.**
   - Hosted rows as today, with `bunx --bun` wherever Node runs.
   - musl: `docker run` of Alpine on both Linux runners. The glibc floor: `docker run` of AlmaLinux 8 beside 227's symbol check. Node, Bun and Python enter each container as pinned archives verified by SHA-256, as the NDK does.
   - Every image is pinned by digest, in `guests/SHA256SUMS` beside the NDK, one line `<digest>  <name>  docker://<registry>/<image>:<tag>`; the workflow reads its references there, and a check refuses one without a digest. The emulator's system image is pinned there by checksum, and its action by commit. Each digest is read once, when this is built.
   - macOS x86-64 on `macos-15-intel`. GitHub's changelog of 2025-09-19 says x86-64 macOS runners end when the macOS 15 image retires in fall 2027 (READ by the orchestrator). Then the row is cross-built on arm64 and tested under Rosetta 2 while that image has it; after that, a later specification drops it from the contract.
   - Android x86-64, on every full dispatch and every tag: an emulator with KVM on `ubuntu-24.04`, with `WASIVERSE_ARTIFACTS` and `WASIVERSE_CACHE` under `/data/local/tmp`, receives the binary by `adb` and runs `download jq --from`, `run jq -n 1`, and a precompiled load with `compiled == 0`.
   - Windows: a run piped to a reader that has exited prints nothing and exits 1 (229 Decision 6), checked in `wasiverse-ci.yml`'s Windows job too, so the answer is known before a tag.
   - Windows, the install script: `wasiverse-ci.yml`'s Windows job and the release's Windows test jobs run `tests_wasiverse/test_install_ps1.py` under both `powershell` and `pwsh` with `WASIVERSE_TEST_USER_PATH=1`, and a skip in that file is a failure there. This is the script's first run anywhere; the same commit fixes what it shows and 232's three open Lows (its build review, findings 13 to 15: the throwaway variable left behind, the skip that looks green, the error after a good install).
   - The built-guest pytest step also runs `tests_wasiverse/test_packaging.py` and `test_first_run.py` with `WASIVERSE_REQUIRE_BUILT_GUESTS=1`: the READMEs' first examples and the first run of jq need the real jq, which no pull request job has (229's build review, finding 3).
   - Every test job is in `stage2-attest-and-verify`'s `needs`.
6. **A dispatch run builds every file and publishes nothing.** The `experimental_android` input and its job go: a full dispatch builds and tests the Android rows as any other. Its macOS and Windows files are unsigned (233 Decision 5), and its summary says so. The Android npm packages set `"os": ["android"]` and `"cpu": ["arm64"]` or `["x64"]`.
7. **The owner's device record is a committed file the tag's run reads.** The owner installs a dispatch run's Android archive and npm packages on a device and commits, in the release pull request, `context/device-records/<tag>.toml`: `dispatch_run`, `device`, `date`, and one `[[file]]` per file that ran, with `name` and `sha256`. The tag's run prints in its summary, per Android file, whether its digest equals the record's; with no record it prints `no device record for <tag>`. Neither is a red run, and no tag waits: the owner pushes the tag, and the owner tests. The same runner image, toolchain, paths and `SOURCE_DATE_EPOCH` make equal bytes likely (INFERRED), not promised; a difference is recorded, not failed.
8. **Every published file carries every proof.**
   - Stage 2 writes `ARCHIVE_SHA256SUMS` (the archives and bare binaries). 232's `release/render_install_scripts.py` and `release/package_manifests.py` read it; then the final `SHA256SUMS` is written, listing every asset: archives, bare binaries, wheels, npm `.tgz` files, `.node` files, crates, scripts and manifests.
   - Every file is attested and verified before publishing. Read back after: each wheel (PyPI's digest and PEP 740 provenance), each npm `.tgz` (the attested file's sha512 equals `dist.integrity`, and npm's SLSA provenance is present), each crate (crates.io's checksum).
   - The npm set is the root's `optionalDependencies` plus the root; the crate set is `wasiverse-manifest`, `wasiverse-wasi-p1`, `wasiverse-core`, `wasiverse`, in that order, from `cargo metadata`; the wheel set is the built rows.
   - No wasiverse release has run, so no earlier proof is dropped.
9. **Each crate's tarball is named exactly.** `<crate>-<version>.crate`, the version from `cargo metadata`. A missing file stops the release. The glob `<crate>-*.crate` goes (229's review, finding 4, EXECUTED).
10. **Publishing is scripted and repeats safely.** `release/npm_release.py`, `release/crates_release.py` and a wasiverse mode of `release/pypi_readback.py`, each with `publish`, `readback` and `rehearse` (against a loopback server answering in its registry's shape). `npm publish <file>.tgz --provenance` publishes the attested file. `publish` skips a file the registry already holds with the attested digest, and stops, naming both digests, on any other. npm publishes the platform packages first and the root last, so a partial publish installs nothing. A red publish job is recovered by re-running the failed jobs, never by a new run of the tag.
11. **The GitHub release is a draft until it is whole.** It is created once per tag, `gh release create --draft --latest=false --notes-file <notes>`, the notes written from a file and never generated against a wasi-python tag; a re-run reuses the tag's draft and, on the draft only, replaces an asset whose digest differs. Every asset of both stages is uploaded to the draft, with no `--clobber`; a step checks the uploaded digests against `SHA256SUMS`; then `gh release edit --draft=false --latest=false` publishes it. wasi-python's releases (`v*`) hold "latest". After publishing, one job downloads every asset and runs `sha256sum -c SHA256SUMS`, and the confirmation runs the archives' binaries.
12. **The security fast lanes stay, with every proof.** Specification 219 made them: `sec-runner-*` (Class A) rebuilds and publishes the host packages; `sec-guest-<name>-*` (Class B) and `sec-guest-python-*` (Class C) rebuild and publish guests. A `sec-runner-*` tag runs every stage-2 job a `wasiverse-v*` tag runs, signs exactly as it does (233), and is red without the signing secrets. A `sec-guest-*` tag runs stage 1 alone (the guests' build, the same-bytes check, the precompile, the manifest and its attestation) and publishes through `release` only; no host binary is rebuilt or signed. Each lane's tag has its own release, made as Decision 11 makes one, and its files carry every proof a `wasiverse-v*` tag's same files carry. 233 lists the tag rules each lane needs. *Amended in the build, 2026-12-17:* a `sec-runner-*` tag's release is not `wasiverse-v<version>`, the address the install scripts, the Homebrew, Scoop and winget manifests and `cargo binstall` name, so that lane renders no install script and no package manifest, still writes `ARCHIVE_SHA256SUMS`, and says on the run's summary page that those routes stay on the last `wasiverse-v*` release until the next one and that `cargo binstall` builds that version from source.

## Amendments to 229 that this build makes

1. 229 Decision 3: the wheel receives its binary from `release/pack_wheel.py`, which exists from 229's build, not from maturin's `data` folder; 231's pack job calls it.
2. 229's contract: the Android npm packages gain their `"cpu"` fields (Decision 6).
3. 229 Decision 6: Windows's broken-pipe answer is read in `wasiverse-ci.yml` before a tag, not first in a release run.
4. `install.md`: the quarantine line goes; 233's signature checks and offline note come in.

## Intent

A tagged release publishes every package of every platform in the contract, each with the proofs every other carries, and nothing a check has not seen.

## Design

```
build -> sign (233) -> pack -> tests -> ARCHIVE_SHA256SUMS -> scripts, manifests -> SHA256SUMS -> attest
-> draft release -> upload -> check -> publish -> npm, crates, PyPI -> read back
```

## Scope

In: Decisions 1 to 12, the scripts and their checks. Out: signing itself and what the owner does before the first tag (233); pushing to a tap, winget or Scoop (232, the owner's); trusted publishing for npm and crates.io in place of `NPM_TOKEN` and `CARGO_REGISTRY_TOKEN`, a later specification at the owner's word once each name has published; arm64 Android in CI. (npm's came on 2026-12-19: 250.)

## Build order

With 233. Decision 1, then the scripts and their tests, then the workflow. Only a release run shows the rows' builds and tests, the attestations, the read-backs, the emulator and the device.

## Acceptance criteria

1. `archive_name` and `binary_name` give one name per contract row; an archive made here holds exactly the four files at its root; the workflow, binstall's `pkg-url` and 232's scripts match them.
2. `pack_wheel.py`, given a wheel built here and the unsigned Linux binary, writes a wheel whose `RECORD` hash equals the binary's, mode 755, which `uv pip install` puts in a fresh venv where `wasiverse --version` runs; two runs on the same inputs give the same bytes, and a wheel already holding the binary is refused; the binary in the archive, the wheel and the `.tgz` has the bare asset's digest.
3. Each script's `rehearse` passes against a loopback server, and fails, naming the package, on a wrong checksum, a missing provenance, a missing package and an npm integrity other than the attested file's; it skips a file held with the attested digest and stops on another; npm's root is published last. Each failure seen first.
4. The crate script picks `<crate>-<version>.crate` exactly and stops when `wasiverse-<version>.crate` is absent while `wasiverse-core-<version>.crate` is present.
5. The npm set holds the ten platform packages and the root; a package added to the root without a build row fails.
6. The workflow passes `actionlint` and `shellcheck`, pinned in `uv.lock`, and, parsed as YAML, holds Decisions 2, 3, 5, 6, 8 and 11's order and flags: test jobs in the attest job's `needs`; build, sign, pack, attest; scripts between the two sums files; one draft `--latest=false` create per tag, no `--clobber` or `--generate-notes`; images by digest; no `experimental` name; a `sec-runner-*` tag needs the sign jobs, and a `sec-guest-*` tag runs no build, sign or pack.
7. The alignment step fails on a binary and on a shared library linked here with `-z max-page-size=4096`, and passes with `16384`.
8. The device-record reader prints equal or different per file for a made-up record, and the no-record line for none; it exits 0 in each.
9. `uv run --no-sync pytest tests_wasiverse -q` and the lint tier stay green.

## The owner's choices

The Windows signing service is 233's. One is open: whether a runner lane should instead make its release under `wasiverse-v<version>`, so that its install scripts, package manifests and binstall address resolve. That needs the workflow to create that tag, which today only the owner does (Decision 12's amendment takes the smaller change until they decide).

## Landing notes

Built 2026-12-17 by an agent (Claude Opus 5.5), a sub-agent of https://claude.ai/code/session_01BD1pVHH8rHm6TApnVz8VM4, on `spec/231-release`, rebased onto 234 at `f23deac`. Reviewed by a fresh sub-agent of the same session, not the author. No news file and no CHANGELOG line, by the owner's ruling of 2026-12-16 for this work. The release workflow has never run: nothing here is published, and no tag exists.

- **Commits** (after the rebase): `39bb200`, `f15dd81`, `3ce32b9`, `3829bd7`, `372fbf4`, `4ce1e5c` (the build); `464c08b` (review, round one); `4303a4e` (fix round one); `949718e` (its disposition); `6784d3f` (review, round two); `1c28371` (234's addresses in the packages, and PyPI's listings named when unreadable); `2559002` (context); `77715f0` (the reviewer's read after the rebase). The review file names some by their ids before the replays: `811d373` is `4303a4e`, `9a0063c` is `1c28371`, `05e9f0c` is `2559002`; `9bbf7ac` was the branch's tip before its first replay.
- **The review.** Round one: does not land yet, two Highs, five Mediums, eleven Lows. The Highs: a bare command downloaded between jobs had lost its execute bit before the test jobs ran it, and the Bun step called `bunx`, which Bun's release zip does not hold. All eighteen were fixed or answered in `4303a4e`. Round two: "Lands", with Lows 19 and 20, closed in `1c28371` and `2559002`; the reviewer read both after the rebase, made four more mutations, each red, and signed.
- **The code owner's rulings.** A `sec-runner-*` release renders no install scripts and no package manifests, and its summary page says so (Decision 12's amendment; the choice it leaves is under the owner's choices). The npm `repository.url` check is strict only on a publishing tag. `rust-core` has 45 minutes, and its Windows leg no longer builds the binding.
- **Runs on this machine** (the coordinating session's, on the rebased branch, loopback `WASIVERSE_BASE_URL`). With the release linters in a tool environment of their own: the ten check files of the release, the install scripts and the front pages with `tests/lint`, 278 passed, 16 skipped (`install.ps1`'s Windows cases); `actionlint` with `shellcheck` clean on every workflow; `ruff` clean. In the main tree on the tree's Python set: Node's and Bun's `node_bun`, `platform` and `programs` runs pass, and all of `tests_wasiverse` gives 762 passed, 42 skipped (the 16 above; 25 workflow checks that need the linters, which ran in the 278; one other). The npm, crates and PyPI rehearsals against loopback registries end as they should.
- **PowerShell.** `install.ps1` ran here only under PowerShell 7.5.5 for Linux, with its Windows guard switched off in a scratch copy: seven of nine cases passed, one skipped, one stopped at the registry read. Windows PowerShell 5.1 has run it nowhere; CI's Windows leg runs it for the first time on the push that carries this work.
- **One slip by the builder, recorded.** A run of `release/pypi_readback.py rehearse` in its old mode sent one read-only request to pypi.org. The wasiverse mode's rehearsal names a loopback registry, and the checks run only that.
- **wasi-python's judge.** `pyproject.toml` and `uv.lock` gain the `release-lint` group (actionlint, shellcheck, pyyaml, each pinned), so the scoreboard's "judge changed" line names them.
- **Found by wasi-python's fast tier on the joined branch.** Its rule checks read every file of the tree, and two lines of this work failed them: `release/loopback_registries.py` bound the name `email` twice at module level, and the plan step's `curl` named no protocol for a redirect. Neither check runs in this pull request's CI. The coordinating session fixed both in `2a2a94e`, the reviewer read it and signed (`465010f`), and the tier then gave 18 failed, 4971 passed, 90 skipped: the 18 that fail on the base (234's landing notes) and no other.
- **CI, and the installer's first run on Windows.** Run 50144369329 on `fa87655` was green in eleven jobs and red in the Windows leg, where `install.ps1` ran for the first time: Windows PowerShell 5.1 passed every case, and PowerShell 7 failed two. One was the installer's: on PowerShell 7 with .NET 9 an empty string no longer removes a user variable, and PowerShell hands `$null` to .NET as one, so `-AddToPath` left `WASIVERSE_INSTALL_PATH_CHANGED` behind, empty. It is cleared with `[NullString]::Value` now (the same two calls were tried here under PowerShell 7.5.5: `$null` leaves the variable, the true null removes it). The other was the check's: its matcher stopped at the colour codes and the bar PowerShell 7 puts into a wrapped error. Both are fixed in `9caa6f9` by the coordinating session. No fresh agent read that commit: the owner's instruction of that hour was that the coordinating session finish the work itself, with no more sub-agents. Its run is read on the pull request.
- **For the owner.** Before the first tag, one `workflow_dispatch` run of the full lane publishes nothing and shows every item below; it is theirs to start. `windows-11-arm`, the Android emulator and the registries' own rules are met there for the first time.

What only a run can show (each INFERRED until then):

- Python's processor on `windows-11-arm`, with `UV_PYTHON_DOWNLOADS: never`: an x64 Python would not install the `win_arm64` wheel in `pack` or `test-hosted`, and `post-publish-confirm` runs Python there too.
- The musl Node addon linked by Ubuntu's `cc`: the Alpine legs of `test-containers` load it before anything is attested.
- The artifact actions' loss of file modes, and the `chmod` after each download.
- `bun x --bun` from Bun's release zip on the five rows with Bun.
- macOS's `shasum` fallback where `sha256sum` is absent, BSD `find -maxdepth`/`-mindepth`, and bash 3.2 on the macOS rows.
- Python's `zipfile` through `uv` on the Windows rows of `post-publish-confirm`; `mktemp` and path conversion in Git Bash.
- BusyBox `tar --strip-components` in Alpine, and `tar` in the AlmaLinux 8 image; Docker on `ubuntu-24.04-arm`.
- `pwsh`, Node and npm on `windows-11-arm`; Windows PowerShell 5.1 and PowerShell 7 running `install.ps1` at all.
- npm tolerating a 404 for the root's other optional packages online.
- The emulator action's `pre-emulator-launch-script`, the system image's zip layout, KVM on the runner, and the step's `env:` reaching its `script:`.
- The NDK link of the Android rows and the 16 KB page check on the real files.
- Every attestation and its verification, the draft release and its publish, each registry upload and read-back, and the registries' answers in the shapes the scripts read.
- The `rust-core` Windows leg's time with its two checks, under the 45-minute limit.
- npm's rule that a package's `repository.url` match its provenance's repository, and whether npm compares the two case-folded, as stage 2's check does.
- npm reading `${NODE_AUTH_TOKEN}` in `~/.npmrc` from its environment. (Gone since 250, 2026-12-19: npm takes the run's identity and no token.)
- What `gh api --paginate` prints for the list of releases.
- PyPI, npm and crates.io answering the read-backs with no redirect off their host.
- A re-run of failed jobs keeping the packed artifacts and their bytes.
