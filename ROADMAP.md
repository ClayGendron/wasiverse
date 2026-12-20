# Roadmap after 0.1.0

This file lists the work that was decided to come after wasiverse 0.1.0. Version 0.1.0 ships without these, and each item says what is true today and what should be true.

Work that is put off is added here in the change that puts it off. An item leaves the file in the change that does it.

An item marked **Breaking.** changes a public name, type, default, or message, so it needs a plan for callers before it lands.

## Platforms and packaging

### Linux builds for musl

- **Today.** The release builds six platforms: Linux glibc, macOS, and Windows, each on x86-64 and arm64. The install page says musl Linux such as Alpine is not supported.
- **Wanted.** Archives, wheels, and npm packages for musl Linux on x86-64 and arm64, each run by the release's platform check.
- **Where.** `release/platforms.py:PLATFORMS`, `.github/workflows/release.yml:build-runners`, `docs/install.md`.

### Android

- **Today.** No platform row names Android, and no unused Android release code remains under `release/` (target branches remain in `crates/wasiverse-core` and `crates/wasiverse-catalog`, and the installer and Node refuse Android by name).
- **Wanted.** An Android row with its own platform check.
- **Where.** `release/platforms.py:PLATFORMS`.

### Signed Windows files

- **Today.** Windows files ship unsigned. The release signs the two Windows commands, and checks their signatures, unless the variable `WASIVERSE_WINDOWS_SIGNING_SERVICE` is `none`, and it is `none`. Nothing signs the wheel's native module or the npm addon.
- **Wanted.** A signing service is set, so the Windows commands are signed. The wheel's native module and the npm addon are signed too, and the release checks their signatures as it checks the commands'.
- **Where.** `.github/workflows/release.yml:plan-lane` (`sign_windows`), `.github/workflows/release.yml:sign-windows`.

### A Homebrew tap the release updates

- **Today.** Each release attaches a Homebrew formula, `wasiverse.rb`, as a file. No tap repository takes it, so `brew install` does not work.
- **Wanted.** A tap that each real release updates, with the formula held to the release's digests.
- **Where.** `release/package_manifests.py:homebrew`, `docs/install.md`.

### A pinned upstream licence file for each crate that ships none

- **Today.** When a crate's package carries no licence file, the packer writes the standard text of its stated licence with the authors its `Cargo.toml` names. Each written text is held to a recorded SHA-256.
- **Wanted.** The crate's own licence file from its upstream source, pinned by URL and SHA-256, in place of a written one.
- **Where.** `guests/common/pack_notices.py:_written_notice`, `guests/common/pack_notices.py:_crate_notices`.

### One notices module

- **Today.** Four things pack notices. Python's are written by `scripts/assemble_artifacts.py` and zipped by inline script in the release workflow. The other programs use `guests/common/pack_notices.py`, in another layout. The host binaries use `release/third_party_notices.py`. SPDX expressions are parsed in three places.
- **Wanted.** One module owns the parser, the approved list, the licence texts, the zip writer, and the check. Each program's build packs and then checks. The inline zip step leaves the workflow.
- **Where.** `scripts/buildcheck/notices.py`, `guests/common/pack_notices.py`, `guests/check_licenses.py`, `release/third_party_notices.py`, `.github/workflows/release.yml`.

### The notices rule asks for a licence's own file

- **Today.** The rule passes a crate folder that holds only `NOTICE` or `COPYRIGHT`. It passes any non-empty file for every CPAN distribution, though only three of Perl's five need that.
- **Wanted.** A crate folder must hold a file named as a licence or the file its `Cargo.toml` names. A CPAN distribution must hold a licence or notice file, or a README beside a META file.
- **Where.** `scripts/buildcheck/notices.py:_has_crate_notice`, `guests/common/pack_notices.py:_collect_cpan_notices`.

### Matplotlib imports without a writable folder by default

- **Today.** `import matplotlib` raises `OSError` without a writable folder for its settings and font cache. A caller passes `root=True` or grants a folder named in `MPLCONFIGDIR`. A snapshot that imports Matplotlib must be made with `root=True`.
- **Wanted.** The Python program's shipped start holds Matplotlib ready, so a default run imports it with no writable folder.
- **Where.** The Python program's snapshot build under `scripts/`, `docs/python-packages.md`.
- **Why it waits.** It changes the shipped snapshot, which needs a rebuild and new pins.

## The release workflow

### One catalog file

- **Today.** `manifests/artifacts.toml` and `crates/wasiverse-catalog/artifacts.toml` are the same bytes. Two tests, one in Rust and one in Python, hold them equal. The release writes one from the other and copies into both in three places. Fourteen tests read the root copy.
- **Wanted.** `manifests/` is deleted. Every reader uses the crate's file. The equality tests and the three copy steps go.
- **Where.** `manifests/artifacts.toml`, `crates/wasiverse-catalog/src/lib.rs:EMBEDDED_MANIFEST_TOML`, `crates/wasiverse-catalog/src/lib.rs:workspace_manifest_matches_crate_embedded_manifest`, `tests/test_front_pages.py:test_the_two_copies_of_the_catalog_are_both_there_and_the_same`, `.github/workflows/release.yml`, `release/generate_wasiverse_manifest.py`, `guests/verify_patches.py`, `release/ci_classifier.py`.
- **Why it waits.** It touches the release workflow in three places, and it costs the same after the release as before.

### The catalog's names say catalog

- **Today.** The catalog crate exports `CatalogManifest` and `EMBEDDED_MANIFEST_TOML`. The store crate exports `ArtifactStore`. The release asset is named `artifacts.toml`. The Python program's session file has the role `snapshot`, which is the public word for something a caller makes.
- **Wanted.** `Catalog`, `Store`, and an asset named `catalog.toml`. The role names the session file for what it is.
- **Where.** `crates/wasiverse-catalog/src/lib.rs:CatalogManifest`, `crates/wasiverse-store/src/store.rs:ArtifactStore`, `crates/wasiverse-catalog/artifacts.toml`.
- **Breaking.** The asset name and the role are read by callers who pass `--catalog`. The command page says a catalog file is for the version that made it, which softens this.

### The release's rules live in tested scripts

- **Today.** `release.yml` is about 2,700 lines with over 1,000 lines of inline script. The lane choice, tag equals version, tag on `main`, version unpublished, and the jobs each lane needs are written only in YAML. Sums files are written in eight places, attest-then-verify three times, and the platform row in four jobs. The product's own platform tables are held to the release's by nothing.
- **Wanted.** Three composite actions: set up, take files held to a digest, and attest then verify. Matrices come from `release/platforms.py` by `fromJSON`. Sums, staging, and release notes are scripts. One `publish` output replaces the copied conditions. A test holds the product's platform tables to the release's.
- **Where.** `.github/workflows/release.yml`, `release/platforms.py:PLATFORMS`, `crates/wasiverse-catalog/src/lib.rs`, `crates/wasiverse-core/src/lib.rs`, `crates/wasiverse-node/lib/platform.cjs`.

### Files passed between jobs are held to digests from job outputs

- **Today.** Each `packed-*` folder is checked only against the sums inside the same upload. The check holds the folder names, not the bytes.
- **Wanted.** Each digest passes through job outputs, as the first stage's manifest already does.
- **Where.** `.github/workflows/release.yml:pack`, and the jobs that download `packed-*`, which are `stage2-attest-and-verify`, `test-hosted`, `test-containers`, `verify-w3-live-download-and-upstream`, and `verify-upstream-python-shards`.

### Every tool and secret of the release is pinned or short-lived

- **Today.** rustup's toolchain and Node are pinned by version, not by SHA-256. `CARGO_REGISTRY_TOKEN` is a long-lived secret.
- **Wanted.** Both tools pinned by digest. crates.io publishing by a short-lived token or trusted publishing.
- **Where.** `.github/workflows/release.yml` (the `Install pinned Rust toolchain` steps, `setup-node`, `publish-crates`).

### A rehearsal tag is not signed on any commit

- **Today.** A rehearsal tag on any commit is signed with the real Apple keys and attested. Only the tag ruleset, which lets an admin alone push such a tag, limits it. No page says so.
- **Wanted.** A rehearsal commit's parent must be on a protected branch. Until then `SECURITY.md` and the security page say a rehearsal tag is signed and attested.
- **Where.** `.github/workflows/release.yml:plan-lane`, `SECURITY.md`, `docs/security.md`.

### Only the publish jobs can publish

- **Today.** A test holds that every job with a write permission, an environment, or a secret checks `prerelease`, except the jobs in `SIGN_A_REHEARSAL`. A job on that list may still hold a publish command, and only the registries' own settings stop it.
- **Wanted.** A test refuses every publish command outside the publish jobs. That covers the release scripts' `publish` steps, `gh release create`, `upload`, and `edit`, and a bare `cargo publish`, `uv publish`, `twine`, or `npm publish`.
- **Where.** `tests/test_release_workflow.py:SIGN_A_REHEARSAL`, `tests/test_release_workflow.py:PUBLISH_JOBS`, `release/crates_release.py`, `release/npm_release.py`, `release/pypi_readback.py`.

### The release tests are allow-lists that read everything they guard

- **Today.** The release test misses the test feature named by a variable or set by `[tool.maturin] config`. The test-build jobs are checked against a short list of ways out. The packed scan catches each case today. The check of the documented `gh attestation verify` line reads every page and the crates' READMEs, but not an npm platform package's README.
- **Wanted.** Ship jobs take only literal `--features`. Each test job's `uses:` is an allow-list and its permissions equal `contents: read`. The verify-line check also reads each npm platform package's README.
- **Where.** `tests/test_release_workflow.py:test_no_build_that_ships_can_be_given_the_test_feature`, `tests/test_release_workflow.py:test_a_build_with_the_test_switches_never_leaves_its_job`, `tests/test_release_workflow.py:SENDS_OUT`, `tests/test_install_page.py:metadata_files`.

### The release's lanes and gates have one name each

- **Today.** A lane has three spellings: the dispatch input and tag prefix `sec-runner`, `sec-guest`, and `sec-guest-python`, and the value jobs read, `class_a_runner`, `class_b_guest`, and `class_c_python`. The output `prerelease` means a rehearsal tag in every comment, message, and test, and a rehearsal never publishes, where a prerelease on GitHub is something published. "Is a tag" is `is_tag` at some sites and `startsWith(github.ref, 'refs/tags/')` at others, the publish jobs among them. `build_runners` builds what the job's own name calls host files, in a job whose `runs-on` reads `matrix.runner`, a machine. "Stage 1 ran" has no output of its own and is asked four ways. The workflow says "guest" on 159 lines where the scripts and pages say "program". One job is named `verify-w3-live-download-and-upstream`, "W3 download gate and 1,399 upstream Python suites": W3 is defined nowhere, and the job runs no upstream suite. "Rehearse" names a tag, a script's self-test, an ad-hoc signing run, and a set-up job.
- **Wanted.** One lane word. `rehearsal` for the tag. One `is_tag`, one `publishes`, and one `stage1_ran` from the plan, read everywhere. `build_host_files`. Job names that say what the job does.
- **Where.** `.github/workflows/release.yml` (`plan-lane`), `tests/test_release_workflow.py`.

### A release job owns one thing, and a release rule has one home

- **Today.** `build-runners` builds the host files, packs the crates on one row, and checks earlier releases' attestations. `test-hosted` tests the packed files and also runs the source's own `cargo test --workspace`. `stage2-attest-and-verify` enforces which jobs each lane needs, assembles the sums and scripts, and attests. `release/pypi_readback.py` is the script that publishes to PyPI, beside `npm_release.py` and `crates_release.py`. Rules sit in several homes that nothing holds equal. The tag grammar is in the workflow's triggers and plan, in `docs.yml`, in `package_manifests.py`, and in `install.sh`. The glibc floor of 2.28 is in the release matrix, in the CI workflow, in `check_glibc_floor.py`, in `install.sh`, and on the install page. `archives.py` calls itself the one place archive names are spelled, and the workflow spells them again by hand. `render_install_scripts.py` says eight `.tar.gz` archives where the table gives four.
- **Wanted.** Each job named above gives up its second task to a job or a script of its own. `pypi_release.py`. The tag grammar and the glibc floor are each one value in `release/platforms.py` or beside it, read by the rest and held by a test.
- **Where.** `.github/workflows/release.yml`, `.github/workflows/docs.yml`, `.github/workflows/wasiverse-ci.yml`, `release/package_manifests.py`, `release/install/install.sh`, `release/check_glibc_floor.py`, `release/archives.py`, `release/render_install_scripts.py`, `docs/install.md`.

## The compile of a caller's WebAssembly file

### A bound on a whole file's compile

- **Today.** Each function is measured alone. Functions compile in parallel, so memory adds up per core. A 100 KB file whose functions were each under the default passed 6.3 GiB in 1.8 seconds. A typical 1 MB file took 58 seconds of processor time and 2.3 GiB. A 10 MB file of functions under the default took 263 seconds of processor time, so a hostile file at the default `max_wasm_bytes` of 128 MiB can take hours. The pages say the limits guard against known shapes and bound no compile.
- **Wanted.** A file-wide cap on the summed function cost, set above the shipped Python program's sum, that bounds processor time and memory.
- **Where.** `crates/wasiverse-core/src/wasm_limits.rs:check_wasm_limits`, `crates/wasiverse/src/options.rs:RunOptions`.
- **Why it waits.** The cap must sit above every shipped program's sum, and that sum is not measured yet.

### The function cost is held to more shapes

- **Today.** `max_wasm_function_cost` sums terms. Each branch counts the branches before it on every path, and the branches squared count lightly. The rest are the branches times the locals, the blocks that carry values times those values, the values branches carry, the locals joined where blocks end, the locals written inside nested ifs with an else, the values calls pass and return, and the `try_table` blocks and catch clauses squared. The weights were lightened until every large real program measured estimates under a third of the default, so some hostile shapes at the default cost more than the shapes measured alone. A function of many blocks that each carry a value, as a parser's generated code has, took 3.9 GiB at an estimate of 999. A function that mixes joins with nested blocks of many values took 1.6 to 2.1 GiB. The terms' costs multiply in a mix, and a sum does not. The live depth of the value stack is not counted. A function of a million live values compiled in 1.7 seconds and 1.1 GiB, held there by the size of one function.
- **Wanted.** The estimate tells an honest block of one value from a hostile one, and counts the product of joins and block values. Then no function under the default takes more than about 1 GiB.
- **Where.** `crates/wasiverse-core/src/wasm_limits.rs:measure`, `Shape::terms`.

### The refusal reports the whole estimate

- **Today.** A refusal reports the estimate where it first passed the limit, as "at least 1001", and the counts of the term at that point. A caller choosing a new limit does not learn the function's whole estimate.
- **Wanted.** The refusal measures the function to its end and reports its whole estimate and counts.
- **Where.** `crates/wasiverse-core/src/wasm_limits.rs:measure`, `crates/wasiverse-core/src/wasm_limits.rs:over`, the refusal's words in `docs/sandbox.md`, `docs/cli.md`, `docs/python.md`, and `docs/node.md`.

### Every public compile takes the limits

- **Today.** `precompile_for_target` in the core crate is public and takes no limits. Its callers are the build and `compile --out`, which checks the file first. Its doc says so. Four more core functions take no limits at all and write the disk cache. They are `SandboxEngine::load_or_compile_wasm` and `SandboxEngine::load_or_compile_wasm_file`, and `ModuleCache::load_or_compile_wasm` and `ModuleCache::load_or_compile_wasm_file`. Their `Option` is the expected SHA-256. `prepare_arbitrary_wasm` and `ArbitraryWasmCache::compile_or_get` take the limits as an `Option`, and compile with none when given `None`. The core crate is not for direct use.
- **Wanted.** Each takes the limits as an argument that is not optional, as `prepare_arbitrary_wasm` takes them now when they are given.
- **Where.** `crates/wasiverse-core/src/lib.rs:precompile_for_target`, `SandboxEngine::load_or_compile_wasm`, `SandboxEngine::load_or_compile_wasm_file`, `prepare_arbitrary_wasm`, `crates/wasiverse-core/src/cache.rs:ModuleCache::load_or_compile_wasm`, `ModuleCache::load_or_compile_wasm_file`, `ArbitraryWasmCache::compile_or_get`.
- **Breaking.** A public function's arguments change.

### A catalog of the caller's own is held to the limits

- **Today.** A program of a catalog of the caller's own, which `--catalog` or a library's options name, is compiled with no compile limit and written to the disk cache. That holds for a run, for `compile --program` with no `--out`, and for `download --compile`. Only `compile --program --out` holds it to the two limits. The caller chooses its file and its pin. The command's page and the security pages say so.
- **Wanted.** A program of a catalog other than the built-in one is held to `max_wasm_bytes` and `max_wasm_function_cost`, as a file of the caller's own is.
- **Where.** `crates/wasiverse/src/program.rs`, `crates/wasiverse/src/cli/compile.rs`, `crates/wasiverse/src/cli/download.rs` (`--compile`), `crates/wasiverse-core/src/lib.rs:load_or_compile_wasm_file`.

### A cache file changed in place is told from a copy

- **Today.** A cache entry whose file was changed in place, not copied, is refused with words that say its record was written for another file, as a copy's is. It was not copied.
- **Wanted.** The words say that its record names another file, as a copy's does, or that the file was changed.
- **Where.** `crates/wasiverse-core/src/cache.rs`, the refusal of a record that names another file.

### A bare `ruff format --check` passes

- **Today.** CI names the folders it formats, and is clean. `ruff format --check` with no paths would reformat code blocks in `docs/agent-loop.md`, `docs/run-or-session.md`, `docs/sandbox.md`, and `docs/tool-protocol.md`.
- **Wanted.** The code blocks are formatted, or the pages are left out in `pyproject.toml`, so the bare command agrees with CI.
- **Where.** `pyproject.toml` (`[tool.ruff]`), the pages named.

### An opt-in compile on one thread

- **Today.** wasiverse never calls Wasmtime's `Config::parallel_compilation(false)`. On one thread, peak memory fell by a third to a half on hostile files, and an honest large file took about 4.7 times the wall time.
- **Wanted.** An option for callers who compile files they do not trust. It is not the default.
- **Where.** `crates/wasiverse-core/src/lib.rs:build_wasmtime_config`.

### A single-pass compiler for files you do not trust

- **Today.** Every file is compiled by Cranelift, whose time and memory grow faster than the file for some shapes.
- **Wanted.** An option to compile a caller's file with a single-pass compiler, whose cost grows with the file.
- **Where.** `crates/wasiverse-core/src/lib.rs:build_wasmtime_config`.
- **Why it waits.** It needs a design and a measure of the cost to honest files.

### A compile that can be stopped

- **Today.** Wasmtime cannot stop a compile. A compile that uses the time limit ends as `timeout` only after it finishes. The pages tell a caller to compile a stranger's file in a process whose memory and time are capped from outside.
- **Wanted.** wasiverse compiles a caller's file in a child process that it can kill at the time limit and cap in memory.
- **Where.** `crates/wasiverse/src/front_door.rs` (`start_wasm`), `crates/wasiverse-core/src/cache.rs:ArbitraryWasmCache::compile_or_get`.
- **Why it waits.** It needs a design.

## The compiled-program cache

### A cache record bound by a key kept outside the cache folder

- **Today.** A copied cache is used only when the caller turns on `trust_copied_cache`. The record's BLAKE3 is a checksum that whoever made the copy can write.
- **Wanted.** The record carries a keyed MAC. The key lives outside the cache folder, such as in the user's config folder. A cache copied with its own image is trusted with no switch. A folder copied from a stranger is not.
- **Where.** `crates/wasiverse-core/src/cache.rs:open_entry`.
- **Why it waits.** It needs a design for where the key lives and how an image carries it.

### The Windows cache stamp on a network share

- **Today.** On Windows the stamp holds the volume serial number, the file index, the creation time, the size, and the last-write time. A share whose index or serial number changes between opens makes the stamp stale at every start. Then every start compiles, about 24 to 38 seconds for Python, with a warning that wrongly says the file is a copy.
- **Wanted.** A measured answer on a network share, and a line on the production page.
- **Where.** `crates/wasiverse-core/src/platform/mod.rs:file_stamp`, `docs/production.md`.

### Windows cache folder checks match POSIX's

- **Today.** On Windows the check reads only allow entries of type 0 and counts no callback or conditional entries. No folder above the cache is checked for its owner or its ACL. The walk to it refuses only a reparse point. The folder is checked, closed, and the file then opened by path. On POSIX the ancestor check reads owner and mode, not ACLs.
- **Wanted.** Every entry type counted, the ancestors checked, and the file opened from the checked folder handle. ACLs read above the folder on POSIX.
- **Where.** `crates/wasiverse-core/src/platform/windows.rs:verify_handle_security`, `crates/wasiverse-core/src/platform/posix.rs:check_one_ancestor`.

### A link in the cache path inside a folder others can write

- **Today.** The cache path is resolved first, and only the folder it leads to is checked. A link in a sticky folder anyone can write is followed with no warning. Grants refuse the same shape.
- **Wanted.** A link in the cache path inside a folder others can write is refused or warned about, as grants do.
- **Where.** `crates/wasiverse-core/src/platform/posix.rs` (`verify_existing_cache_dir_fd`).

## Mounts and providers (shared)

### One path adapter in Rust under all three libraries

- **Today.** The path adapter is written twice, about 900 lines in Python and 550 in Node, held alike by shared cases. Rust has no path provider. The staging budget is counted in each library.
- **Wanted.** One adapter in `crates/wasiverse` over a trait of the eight path methods, able to pause at each provider call. Python and Node forward to it. Rust gains `MountSource::Paths`.
- **Where.** `python/wasiverse/_mounts.py:_PathMountAdapter`, `crates/wasiverse-node/lib/mounts.cjs:PathMountAdapter`, `crates/wasiverse/src/options.rs:MountSource`.
- **Why it waits.** It is about 1,500 lines, and the shared cases hold the behaviour while it moves.

### Python and Node agree on an unknown handle and on a listing

- **Today.** Python's path adapter answers an unknown handle with EINVAL, or ENOTDIR at a listing, and Node's answers EBADF. Python takes any iterable of name and kind pairs from `list`, a generator and a `set` among them, and a set lists in no fixed order. Node takes an array alone, and a generator, `Map`, or `Set` is a fault.
- **Wanted.** EBADF in both. One rule for what a listing may be. Each held by a shared case.
- **Where.** `python/wasiverse/_mounts.py:_PathMountAdapter`, `crates/wasiverse-node/lib/mounts.cjs:PathMountAdapter._requireHandle`, `crates/wasiverse-node/lib/mounts.cjs:checkedList`.
- **Breaking.** A program sees a different errno, and narrowing Python's rule refuses providers that work today.

### An emptying open on a path provider whose stat refuses

- **Today.** An open with create and truncate asks `stat` first. When `stat` answers EACCES, the open fails, though `write` would take the file. The mounts page says so. Tests hold a `stat` that answers EACCES at an exclusive create and at an append, and none holds it at an emptying open.
- **Wanted.** A shared case of an open with create and truncate whose `stat` answers EACCES.
- **Where.** `conformance/adapters.json`, `python/wasiverse/_mounts.py:_PathMountAdapter`, `crates/wasiverse-node/lib/mounts.cjs:PathMountAdapter._openSteps`.

### A bound on the provider calls one path call makes

- **Today.** Each `..` after a name costs a lookup. 4,096 bytes of `d/..` cost 819 `stat` calls. Forty chained links cost 31,282 provider calls for one `stat`. The file-call limit bounds it, since each lookup is charged.
- **Wanted.** A cap on the lookups of one call, and a sentence that a `..` path is charged per lookup.
- **Where.** `crates/wasiverse-wasi-p1/src/syscalls/path.rs:walk_climbs`.

### Windows names beyond device names

- **Today.** Device names are refused on every host. Short names such as `PROGRA~1` reach a provider, and Windows opens the long-named file for them. The characters `<>"|?*` reach a provider. Case folding is ASCII only, so `conın$` with a dotless i passes. A provider's listing may hold a name the check refuses, which the program can list and never open.
- **Wanted.** A rule for each, measured on Windows, and the mounts page says what a provider on Windows must guard.
- **Where.** `crates/wasiverse-wasi-p1/src/path.rs:check_host_name_parts`, `crates/wasiverse-catalog/src/lib.rs:is_name_windows_reads_otherwise`.

### A provider's answer is bounded by the time limit

- **Today.** Python, and Node's blocking `run`, wait as long as a provider takes. A provider that slept 5 seconds under a 1-second limit returned after 5 seconds. Only Node's `runAsync` stops waiting at the limit.
- **Wanted.** The time limit ends a turn that waits on a provider in every door, as it ends one that waits on a tool.
- **Where.** `python/wasiverse/_drive.py`, `crates/wasiverse-node/index.cjs:driveSync`.
- **Why it waits.** A provider is the caller's own code, so this needs a design for a blocking call that cannot be interrupted.

### A file made again where an open one was removed gets a number of its own

- **Today.** A file removed while it is still open, and a new file made at the same path, report one inode number for both. This holds on Python's path and handle mounts and on Node's path mount. Linux gives no new file a number an open file still holds. Python's `WatchedFileHandler`, whose log is removed and made again, never reopens it, and writes every later record to the removed file.
- **Wanted.** A remove of a path with open files holds a fresh number for the path, as a rename does for its source, and the open files keep the old one.
- **Where.** `python/wasiverse/_mounts.py:_PathMountAdapter`, `python/wasiverse/_mounts.py:_HandleMountAdapter`, `crates/wasiverse-node/lib/mounts.cjs:PathMountAdapter._markRemoved`.

### The adapters' inode tables let go of what no file holds

- **Today.** An adapter's inode table grows by one entry for each fresh name a rename leaves, and only the run's end frees one. 1,000 atomic saves, each a write to a new temporary name and a rename onto the target, leave 1,001 entries on both of Python's adapters, and Node's path adapter keeps a table of the same kind. A session that saves under a fresh name each time grows its table without bound.
- **Wanted.** An entry is dropped when no file and no open file needs it, such as at a remove of a path that nothing holds open.
- **Where.** `python/wasiverse/_mounts.py:_PathMountAdapter._move_inos`, `python/wasiverse/_mounts.py:_HandleMountAdapter._moved`, `crates/wasiverse-node/lib/mounts.cjs:PathMountAdapter._moveInodes`.

### A write a provider answers with a count of 0 ends

- **Today.** A handle provider that answers a count of 0 to every write is no fault, in Python, Node, or Rust. A program's buffered write then tries again and again until the time limit ends the run.
- **Wanted.** A rule for a count of 0 to a write of some bytes, such as a fault after a set number in a row, held by a shared case, and a sentence on the mounts page.
- **Where.** `crates/wasiverse-wasi-p1/src/syscalls/fd/io.rs:write_file`, `python/wasiverse/_mounts.py:_wrong_handle_answer`, `crates/wasiverse-node/lib/mounts.cjs:checkWritten`.

### The engine holds a Rust provider's written count to the write

- **Today.** The engine takes a Rust provider's `FsReply::Written(n)` as given, even when `n` is more than the bytes it sent. Python and Node refuse such a count as the provider's fault.
- **Wanted.** A count past the bytes sent is the provider's fault in the engine, so all three libraries hold it alike.
- **Where.** `crates/wasiverse-wasi-p1/src/syscalls/fd/io.rs:write_file`.

### A file keeps its number when a folder above it is renamed

- **Today.** A file under a renamed folder keeps its inode number while it is open. A file there that is not open takes the number of its new path. This holds on Python's path and handle mounts and on Node's path mount. Linux keeps every file's number across a rename.
- **Wanted.** Every file under a renamed folder keeps its number, open or not, and the mounts page says so.
- **Where.** `python/wasiverse/_mounts.py:_PathMountAdapter._move_inos`, `python/wasiverse/_mounts.py:_HandleMountAdapter._moved`, `crates/wasiverse-node/lib/mounts.cjs:PathMountAdapter._moveInodes`.

### The provider contract is written once

- **Today.** The path provider's rules are on one page. The handle provider's are restated by library, to different depths: Python's page names 14 methods, Node's names 6 of 18 request kinds and points at docs.rs, and Rust's names all 18. No page lists each request's fields and answers. The three shapes differ in kind. Rust is a trait with `serve` over `FsRequest`. Node is one function, `handle`, over that enum as serde writes it, so a Rust field's name is a Node caller's key. `index.d.ts` promises all 18 kinds, and one Node test holds the shape of five of them as they arrive. Python is 14 methods with no `set_times`, `readlink`, `symlink`, or `link`. Python and Node each turn a file request into a wire shape of their own, `{"op": "stat_path"}` and `{ StatPath: {} }`, so the two path adapters cannot be read side by side. Python's path adapter also holds each call twice, once plain and once `async`, the same lines but for `await`, where Node's writes each once as a generator. That last point adds to "One path adapter in Rust under all three libraries".
- **Wanted.** One page that lists every request, its fields, and its answers, which each library's page points at. A test that holds every kind of Node's `FileRequest` to Rust's `FsRequest`, and Python's methods to the same list.
- **Where.** `docs/sandbox.md`, `docs/python.md`, `docs/node.md`, `docs/rust.md`, `crates/wasiverse-node/index.d.ts`, `python/wasiverse/_types.py`, `python/wasiverse/_mounts.py`, `crates/wasiverse-wasi-p1/src/fs.rs`, `crates/wasiverse-node/test/node_bun.test.mjs`.

## The Python library

### `StopReason` and `forked` in the Python word types

- **Today.** `StopReason` is `Literal[...] | str`, so a type checker reads it as `str`. `SessionEnd` lists `forked`, but in a forked child `session.close()` answers `closed` and `skipped`, and a run raises `RuntimeError`. Only a Rust caller can see `forked`.
- **Wanted.** `StopReason` is typed without collapsing to plain `str`, and Python's forked child reports `forked` or the Python type leaves it out.
- **Where.** `python/wasiverse/_types.py`, `python/wasiverse/_session.py:Session.close`.
- **Breaking.** Dropping `forked` from the type, or a changed word at a fork.

### Python's words for a surrogate pair and a released `memoryview`

- **Today.** A `MemorySource` text that holds a surrogate pair as two code points, or a `surrogateescape` byte, is refused as "a lone surrogate". A released `memoryview` raises Python's own `ValueError`, which does not name the source.
- **Wanted.** Each refusal names the file and says what is wrong in true words.
- **Where.** `python/wasiverse/_types.py` (`MemorySource.__init__`).

### Staging holds no more than its limit at a flush

- **Today.** A flush writes `bytes(st.buf)`, a second copy of the staged file. 60 MiB staged peaked 120 MiB over the baseline. An open copies the provider's bytes into a `bytearray`.
- **Wanted.** The flush hands the provider a view or the buffer itself, so the peak stays near the limit.
- **Where.** `python/wasiverse/_mounts.py:_PathMountAdapter` (the flush and open paths).

### One staging budget for all of a call's mounts

- **Today.** In Python and Node, the memory mounts and the path mounts each get the whole of `max_staged_bytes`. Under a limit of N, a program can make the host hold 2N plus its own memory.
- **Wanted.** One budget that every writable mount of a call draws from, as the name says.
- **Where.** `python/wasiverse/_mounts.py:_Staging`, `crates/wasiverse-node/lib/mounts.cjs:StagingBudget`.
- **Breaking.** A call that fits two budgets today may be refused.

### Fewer copies of a `MemorySource`

- **Today.** Python holds two copies for a run given `bytes`, and three for a run given a `bytearray` or text and for a session. A 64 MiB source added 192 MiB to a session.
- **Wanted.** One copy in wasiverse beside the caller's own.
- **Where.** `python/wasiverse/_types.py` (`MemorySource`), `python/wasiverse/_run.py:_held_files`, `crates/wasiverse-py/src/front.rs:shared`, `crates/wasiverse/src/session.rs` (the session's `lower::mounts`).

### A Ctrl-C in a tool reaches the caller

- **Today.** A tool that raises `KeyboardInterrupt` or calls `sys.exit` is answered to the program as a tool error. A real Ctrl-C that lands in a tool is lost.
- **Wanted.** `KeyboardInterrupt` and `SystemExit` end the run and reach the caller.
- **Where.** `python/wasiverse/_door_tools.py:_tool_raised`.

### A cancel reaches the engine without a polling thread

- **Today.** Python bridges a `threading.Event` to the engine's cancel with a thread that polls every 10 ms.
- **Wanted.** The event's set reaches the engine at once, with no thread.
- **Where.** `python/wasiverse/_drive.py:_CANCEL_POLL_S`, `crates/wasiverse/src/options.rs:CancelHandle`.

### A provider's error while a session opens or closes is kept

- **Today.** During a run, an unknown request part raises out of `run()`. While a session opens or closes, it is answered EIO, and the provider's exception is dropped.
- **Wanted.** Both paths agree, and the exception reaches the record or the caller.
- **Where.** `crates/wasiverse-py/src/convert.rs:unknown_request`, `crates/wasiverse-py/src/front_session.rs:PythonMount::serve`.

## The Node library

### Memory source bytes cross without base64 in JSON

- **Today.** A `MemorySource`'s files cross to the engine as base64 text inside one JSON string. The cost is about 11.5 copies. Node 22 refuses a run that would send more than 535,822,312 characters, about 383 MiB of files. Just under it a run peaked at 4.5 GiB of host memory.
- **Wanted.** The bytes pass as `Buffer`s through N-API, held about once.
- **Where.** `crates/wasiverse-node/lib/mounts.cjs:prepareMounts`, `crates/wasiverse-node/lib/mounts.cjs:sendableChars`.

### File bytes in mount replies cross without arrays of numbers

- **Today.** A read reply crosses as a JSON array of numbers, one per byte. An 8 MiB reply cost 1,977 MiB of host memory. Reads of 64 KiB from a 32 MiB staged file, to the time limit, added 704 MiB. The program chooses these reads. A handle provider's read may answer with a `Buffer` or a `Uint8Array`, but each is made into the same array of numbers. A 1 MiB read raised a run's peak by about 117 MiB, whether the bytes came as a `Buffer` or as an array.
- **Wanted.** Bytes cross as base64 or as a `Buffer`, so the cost stays near the size.
- **Where.** `crates/wasiverse-node/lib/mounts.cjs:PathMountAdapter._dispatchLocal` (the `Bytes` reply), `crates/wasiverse-node/lib/mounts.cjs:toWire`, `crates/wasiverse-node/lib/mounts.cjs:byteValues`.

### A write-and-sync loop does not hand over the whole file each time

- **Today.** Each sync hands the provider a view of the whole file. A program that rewrote a 60 MiB file and synced in a loop made 3,976 pairs in 60 seconds, 238 GB of views, and grew the host by 681 MiB. The time and file-call limits bound it.
- **Wanted.** A sync hands over what changed, or the cost per sync is bounded.
- **Where.** `crates/wasiverse-node/lib/mounts.cjs:PathMountAdapter._syncedBytes`.

### Bun's send limit is measured at its edge

- **Today.** Bun's string limit gives a send limit about four times Node's. A Bun source of 405,000,000 bytes ran at 4,019 MiB. Whether Bun's JSON and N-API path holds 1.5 GiB of text is unknown. A run at the edge needs about 15 GiB.
- **Wanted.** The edge run on a machine that can hold it, and the page gives Bun's own figure.
- **Where.** `crates/wasiverse-node/lib/mounts.cjs:sendableChars`, `docs/sandbox.md`.

### A long listing does not block the event loop

- **Today.** One listing of 20,000 names through a path provider blocked the event loop for 4.9 seconds. Node keeps the whole listing for each open handle and copies each page through JSON, about twice Python's time.
- **Wanted.** A page is built from where the cursor stands, with no copy of the whole listing.
- **Where.** `crates/wasiverse-node/lib/mounts.cjs:PathMountAdapter` (the listing steps).

### A session can be closed off JavaScript's thread

- **Today.** `Session.close()` runs the program's shutdown on JavaScript's thread. A close whose exit handler loops took 5,011 ms. Three such sessions dropped without a close stalled the event loop 15 seconds at a collection.
- **Wanted.** An awaited close that runs the shutdown on a worker.
- **Where.** `crates/wasiverse-node/index.cjs:Session.close`, `crates/wasiverse-node/src/lib.rs` (`close`).

### An async start and compile run off JavaScript's thread

- **Today.** `runAsync` returned its promise after about 3 seconds, since the start runs on JavaScript's thread. `runWasmAsync` compiles there.
- **Wanted.** The start and the compile run on a worker, so the promise returns at once.
- **Where.** `crates/wasiverse-node/src/lib.rs:start`, `crates/wasiverse-node/src/lib.rs:start_wasm`.

### A caller's own throw while its options are read carries a code

- **Today.** A throwing getter or a Proxy trap on an options object is refused with `ERR_WASIVERSE_INVALID`. A `dirs` iterator, or a getter or a Proxy trap inside a value the library writes as JSON, such as a tool's schema, passes its own error through with no wasiverse code. A Proxy that lies about its prototype passes the plainness check. One with a million keys takes 4.4 seconds to refuse. The walk that writes the options reads an array's length at each step, as does the walk that writes a tool's result. A Proxy array whose length grows ran 20 seconds to 2.4 GiB, then threw `Invalid array length` with no code.
- **Wanted.** Each is refused with `ERR_WASIVERSE_INVALID` in words that name the option, and the page says a Proxy is read by its traps. Each walk reads an array's length once.
- **Where.** `crates/wasiverse-node/lib/errors.cjs` (`checkPlain`, `jsonText`), `crates/wasiverse-node/lib/tools.cjs:toWire`, `crates/wasiverse-node/lib/mounts.cjs:MemorySource`.

### A tool's arguments and results cross whole and safe

- **Today.** A key named `__proto__` anywhere in a tool's arguments fails the call. `constructor` and `prototype` pass, so a merge that follows `constructor.prototype` is not protected. A tool that returns `2 ** 60` gives the program 1152921504606847000, not 1152921504606846976, though JavaScript held the exact value. A change to `BigInt.prototype.toString` changes the digits a result sends.
- **Wanted.** A decision on both keys, with a comment that claims no more than the code does. A number past 2^53 crosses exactly, or is refused. A `BigInt` is written by a function kept when the library loads.
- **Where.** `crates/wasiverse-node/lib/tools.cjs`.

### A Node `MemorySource` reads its input once

- **Today.** Each read of `files` copies every file. Ten reads of a 64 MiB source copied 640 MiB.
- **Wanted.** One frozen copy, or a note in the page and the types that says what each read costs.
- **Where.** `crates/wasiverse-node/lib/mounts.cjs:MemorySource` (`get files`).

### A Node provider's wrong answers name what came

- **Today.** Two reasons still mislead. A generator that `list` returns is named "an object of type object". An errno from a newer copy of the library, whose name this copy does not know, is a fault whose reason says "a stat must be a plain object" from `stat`, or "returned an object of type Errno" from a change, and never says it is an errno this version does not know.
- **Wanted.** Each reason names the type it got, as Python's do, and an errno this version does not know is named as one.
- **Where.** `crates/wasiverse-node/lib/mounts.cjs:described`, `crates/wasiverse-node/lib/mounts.cjs:checkedStat`, `crates/wasiverse-node/lib/mounts.cjs:lookalikeErrno`.

### The record after a stop inside a call

- **Today.** In `runAsync`, the caller's signal or the time limit that lands inside a call ends the race before the call settles. The library then awaits the call, but records it `ECANCELED` and refused even when the provider applied it. So a committing close or a write the mount took is named refused, with cause `denied`.
- **Wanted.** An answer that settles within the grace is kept, and the record names what the mount took.
- **Where.** `crates/wasiverse-node/index.cjs:race`, `crates/wasiverse-node/index.cjs:serveAsync`, `crates/wasiverse-node/index.cjs:driveAsync`.

### The addon and its loader

- **Today.** A panic in the addon is turned into an error, and Rust's default message still goes to the host's standard error. No version check ties the JavaScript to the addon it loads.
- **Wanted.** A panic hook that keeps the message for the error alone. The package refuses an addon of another version by name.
- **Where.** `crates/wasiverse-node/src/lib.rs`, `crates/wasiverse-node/index.cjs` (the native loader).

### A cut after a write past the buffer does not move the whole file

- **Today.** A file cut below a quarter of its buffer gives room back. A one-byte write past the buffer's end, then a cut to just under a quarter, moves the whole file each time. On a 16 MiB file, 200 such pairs allocated 9.6 GB in 283 ms. The comment above the rule says no program can do this. The time and file-call limits bound it.
- **Wanted.** No pair of a write and a cut moves the whole file each time, or the comment claims no more than the rule does.
- **Where.** `crates/wasiverse-node/lib/mounts.cjs:PathMountAdapter._dispatchLocal` (the cut).

### A lone surrogate in a tool's or a mount's name is refused when it is made

- **Today.** `tool()` takes a name or a description that holds a lone surrogate, and `new Mount` takes such a path. Each is refused only when a run starts, as `options.tools[0].name holds a lone surrogate`. A program's name that holds one shows U+FFFD in its refusal.
- **Wanted.** Each is refused when it is made, in words that name it, as a memory source's names are.
- **Where.** `crates/wasiverse-node/lib/tools.cjs:Tool`, `crates/wasiverse-node/lib/mounts.cjs:Mount`, `crates/wasiverse-node/index.cjs:checkName`.

### `args` is read once, by index

- **Today.** `checkArgs` calls the array's own `every` and `findIndex`, and copies it through its own iterator. A subclass of `Array` that overrides them can let a lone surrogate through as U+FFFD, or send other arguments than the ones checked.
- **Wanted.** The arguments are copied by index once, and that copy is checked and sent.
- **Where.** `crates/wasiverse-node/index.cjs:checkArgs`.

### A number past 2^53 - 1 in a handle answer says to use a `BigInt`

- **Today.** A number of 2^53 or more in a handle provider's answer, such as a stat's `size` or `ino`, is a fault that says `invalid type: floating point ..., expected u64`, and does not say to answer with a `BigInt`.
- **Wanted.** The fault for a number past 2^53 - 1 names the field and says to use a `BigInt`.
- **Where.** `crates/wasiverse-node/src/events.rs` (the reply's numbers).

### A handle provider's replies are typed

- **Today.** `index.d.ts` types `handle()` as returning `unknown`, so TypeScript checks no handle reply. A wrong reply is refused only when the program makes the call.
- **Wanted.** `handle()` returns a union of each request's reply and `Errno`, so a type checker refuses a wrong variant or key where the provider is written.
- **Where.** `crates/wasiverse-node/index.d.ts` (`HandleFileProvider`).
- **Breaking.** A provider that type-checks today may not, though it runs as before.

### A buffer a provider detaches later is named in the fault

- **Today.** A path provider that detaches the buffer its `read` returned, or the one `write` handed it, gives the program `EIO` on that file. The fault stays with the file, and does not say why.
- **Wanted.** The adapter keeps no buffer a provider can detach, or the fault names the detached buffer.
- **Where.** `crates/wasiverse-node/lib/mounts.cjs:PathMountAdapter`.

### A memory source reads a `Map` by functions kept when the library loads

- **Today.** `new MemorySource(map)` calls `Map.prototype.entries` as it is at the call, and steps its iterator by the iterator's own `next`. A program that patched `entries` to throw gets its own error, with no code. A patched `entries`, or a patched `next`, can give other files.
- **Wanted.** `entries` and the iterator's `next` are kept when the library loads, as `size` and the typed-array readers are.
- **Where.** `crates/wasiverse-node/lib/mounts.cjs:entriesOf`.

### A grant refusal names an import path entry as Node writes it

- **Today.** A writable grant over the folder a read-only grant serves an import path entry from is refused with words that name `import_path[0]`, Python's spelling. The name sits between two of your paths, where Node cannot find it for sure, so Node leaves it as it came.
- **Wanted.** The engine names the entry in words both libraries share, or each library gives the name it writes.
- **Where.** `crates/wasiverse/src/lower.rs` (the label of a folder that serves the import path), `crates/wasiverse-core/src/grants.rs`, `crates/wasiverse-node/src/convert.rs:NODE_WORDS`.

### The names table uses the template that fits best

- **Today.** `node_names` rewrites a message by the first template whose head and tail fit it. A message whose free text starts with `import_path[N]` and ends with another template's tail fits the general `import_path[{n}]{}` first, and keeps that tail in Python's spelling. No message the engine writes today does so.
- **Wanted.** The template with the most fixed words wins, so what a caller reads never hangs on the order of the table.
- **Where.** `crates/wasiverse-node/src/convert.rs:node_names`.

### The refusal of options too long for one string names the large part

- **Today.** The refusal names only the largest option at the top, so a large schema is named as `tools`. When two options are as large, it names the one first in the library's order. It says to serve a large input or file from a provider even when the memory files and stdin take nothing.
- **Wanted.** The refusal names the part that is large, such as a tool's schema, and offers a provider only when the memory files or stdin take a large share.
- **Where.** `crates/wasiverse-node/index.cjs:optionsText`.

### Node reads each option from one table

- **Today.** An option's name is in a list of allowed keys, its check and its copy to the addon are in `prepareOptions`, its read is in the addon's `options.rs`, its type is in `index.d.ts`, and its Python spelling is in the names table. A key added to the allowed list and not to the copy is taken and dropped without a word.
- **Wanted.** One table row an option, with its name, its check, and whether it crosses. The allowed list and the copy both come from it.
- **Where.** `crates/wasiverse-node/index.cjs`, `crates/wasiverse-node/src/options.rs`, `crates/wasiverse-node/index.d.ts`.

## The Rust library

### A Rust session holds a memory source's files once

- **Today.** A run moves its memory files into the engine and holds one copy. A session copies them, since it lowers from a borrowed options value. 64 MiB added 128 MiB to a session.
- **Wanted.** A session moves the files, as a run does.
- **Where.** `crates/wasiverse/src/session.rs` (`lower::mounts`), `crates/wasiverse/src/lower.rs:owned_mounts`.

### The public record sees every change that breaks a caller

- **Today.** The record misses the target of a type alias that is not re-exported, a `cfg` on a module or on an inherent impl block, a new `pub unsafe fn` or `pub async fn`, a trait impl's associated items, and an impl inside an inline module.
- **Wanted.** Each is recorded, so the record test fails on each.
- **Where.** `crates/wasiverse/tests/public_api.rs`.

### The file types' serde form is a promise or is hidden

- **Today.** The re-exported file types derive `Serialize` and `Deserialize`, and their wire form is held by no record. A field added to a `#[non_exhaustive]` struct breaks reading old data unless it takes `#[serde(default)]`. `From<Value>` for `serde_json::Value` makes serde_json 1.x part of the API.
- **Wanted.** A decision: the wire form is promised and recorded, or the derives leave the public types.
- **Where.** `crates/wasiverse-wasi-p1/src/types.rs`, `crates/wasiverse/src/lib.rs`, `crates/wasiverse/src/tools/json.rs` (`Value`).
- **Breaking.** Removing a derive breaks callers who use it.

### A binding is loud about a display kind it does not know

- **Today.** Python skips an unknown display kind with `continue`, and Node with `None`. A value disappears from the result with no sign.
- **Wanted.** A debug build fails loudly, or a test lists every display kind.
- **Where.** `crates/wasiverse-py/src/front.rs` (`display_to_py`), `crates/wasiverse-node/src/events.rs` (`display_json`).

### Internal names and lookups for the ending words

- **Today.** `SessionEnd::from` and `ShutdownOutcome::from` are crate functions named like `From::from`. `Ending::after_close` gives `EndNow` for `ClosedUnrun` and `Lapsed`, which never reach it, and its table test leaves them out. The `Deserialize` for `RefusedAt` and `RefusedCause` finds the word by its own loop over `ALL`, while `FromStr` uses another path. They agree today.
- **Wanted.** `from_core`, to match `Error::from_core`. The two arms say they are unreachable. One lookup, so serde and `FromStr` cannot drift.
- **Where.** `crates/wasiverse/src/endings.rs`, `crates/wasiverse-core/src/ending.rs:Ending::after_close`, `crates/wasiverse-wasi-p1/src/words.rs:word_serde`.

### The test switches as a build setting, not a cargo feature

- **Today.** `test-switches` is a cargo feature. It shows on crates.io, any dependent can turn it on, and features unify across one cargo call.
- **Wanted.** A `cfg` set by a build script from an environment variable, which no dependent can set.
- **Where.** `crates/wasiverse-core/Cargo.toml`, `crates/wasiverse/Cargo.toml`, `crates/wasiverse-py/Cargo.toml`, `crates/wasiverse-node/Cargo.toml`.
- **Breaking.** A published feature name goes away.

### Names that differ across the libraries

- **Today.** Python names the folders `store`, `cache_dir`, and `disable_cache`, and Rust uses `Cache::{Default, Folder, Off}`. Rust has a `Results` enum where the others have two booleans. Rust's error code is `NOT_DOWNLOADED` and Node's is `ERR_WASIVERSE_NOT_DOWNLOADED`.
- **Wanted.** One set of words for each, chosen once.
- **Where.** `crates/wasiverse/src/front_door.rs` (`Cache`), `crates/wasiverse/src/results.rs` (`Results`), `crates/wasiverse/src/error.rs`, `python/wasiverse/_wasiverse.py` (`Wasiverse.__init__`).
- **Breaking.** Public names change.

### The words a caller reads are typed wherever they appear

- **Today.** Rust's `Error::SessionEnded` carries `reason: String` where `Session::ended_reason()` gives a `SessionEnd`, so the crate's own tests compare text, `reason == "idle"`. Python's `Session` has no `program` and its `Snapshot` no `memory`, which Node and Rust both have. Python types five sets of words and leaves the rest as `str`: `Stat.kind`, `OutputChunk.stream`, `Completed.truncated`, and a handle provider's `access`, each a union in Node. Node takes `shutdownTimeoutMs: null` as the default, and Python refuses `shutdown_timeout_s=None`. Node's failed-snapshot error types `completed.fuelUsed` as `null`, a field that can hold nothing.
- **Wanted.** The error gains a typed field beside its text. Python gains the two members and the four `Literal`s. Python takes `None` as Node takes `null`. Each is an addition.
- **Where.** `crates/wasiverse/src/error.rs`, `crates/wasiverse/src/session.rs`, `python/wasiverse/_session.py`, `python/wasiverse/_snapshot.py`, `python/wasiverse/_types.py`, `crates/wasiverse-node/index.cjs`, `crates/wasiverse-node/index.d.ts`.

## Sessions, leaves, and cancels

### `Session::abandon` refuses a thread that does not hold the event

- **Today.** The doc says only the thread that holds the event may call it. Nothing checks. From another thread, the abandon closes every file while the holder is still inside the provider, so two calls reach one mount at once.
- **Wanted.** A call from another thread is refused, or leaves the turn to the holder, as `close()` from another thread does.
- **Where.** `crates/wasiverse/src/session.rs:Session::abandon`.
- **Breaking.** A call that runs today is refused.

### A Ctrl-C in a provider during the shutdown reaches the caller

- **Today.** A `KeyboardInterrupt` raised in a provider during the program's shutdown, at a quit or a close, never reaches the caller. `run` or `close` returns with `shutdown_outcome` `finished`. A path provider's shutdown write is lost without a word.
- **Wanted.** The interrupt ends the shutdown and reaches the caller.
- **Where.** `crates/wasiverse/src/session.rs:shut_down`, `python/wasiverse/_session.py:Session`, `crates/wasiverse-py/src/front_session.rs:PythonMount::serve`.

### A mount's panic leaves a healthy mount's files closed

- **Today.** A panic in a mount Rust serves closes nothing on any mount while it unwinds, by design. So a second, healthy mount's open files get no close, in a turn and in the shutdown. A panic in a close made as a shutdown panics out of `close()`, `run` at a quit, a drop between turns, and an `abandon()` or a drop once the turn has finished. The process lives. The provider that panicked is not called again in the session, at any path it is mounted at. Only a caller that steps by hand, catches its own panic, and keeps the session gets the healthy mount's closes, with `commit` false, at its drop.
- **Wanted.** The healthy mount's files close with `commit` false, and the panic reaches the caller as an error.
- **Where.** `crates/wasiverse/src/session.rs:shut_down`, `crates/wasiverse/src/session.rs:finish_closed`.

### A leave during a cancel's closes sends each close once

- **Today.** In Node's `runAsync`, a caller whose code throws while it answers a close made after a cancel leaves the run. The leave then sends a second close with `commit` false for the file whose close it was answering. The page tells a provider to treat a close of a handle it no longer holds as done.
- **Wanted.** The leave skips a handle whose close was answered, so each file gets one close.
- **Where.** `crates/wasiverse/src/drive.rs:Run::leave`, `crates/wasiverse/src/drive.rs:HostSide::closed_answer`.

### Staged bytes after a Node one-shot panic are freed at once

- **Today.** A panic in the addon that ends a Node one-shot run leaves the path adapter holding its staged bytes and handles until garbage collection. The budget belongs to that call alone, so no later run is short of room.
- **Wanted.** The adapter is ended as the call throws, and its bytes go at once.
- **Where.** `crates/wasiverse-node/index.cjs:Wasiverse.run`, `crates/wasiverse-node/index.cjs:Wasiverse.runAsync`, `crates/wasiverse-node/lib/mounts.cjs:PathMountAdapter.end`.

### A time limit in a turn's hand-over stops the turn

- **Today.** In Node's `runAsync`, a time limit that lands while an async provider serves a finished turn's hand-over, or a one-shot run's closes at its exit, answers the call it catches ECANCELED once the call settles or its grace ends. A call that does not settle within the grace leaves that mount called no more. The hand-over goes on with the other mounts while that call is still pending, so their syncs and committing closes overlap it. The turn returns with `stopped` null. The session goes on, and every later call to that mount fails, in later turns and at `close()`, where it gets no close.
- **Wanted.** The turn is stopped `timeout`, as a cancel in the hand-over stops it `cancelled`. Each file still open is closed with `commit` false.
- **Where.** `crates/wasiverse-node/index.cjs:serveAsync`, `crates/wasiverse-core/src/session.rs:SessionMachine`.

### The shutdown word says `stopped` exactly when a write was thrown away

- **Today.** A cancel that comes after a quit's shutdown has made its last close says `stopped`, though every file was handed over. A Python `run_async` leave at a shutdown close says `finished`, though the later files were closed with `commit` false.
- **Wanted.** `stopped` exactly when a file was closed without a commit.
- **Where.** `crates/wasiverse-core/src/session.rs:ShutdownWork::run`.

### A cancel in a quit's shutdown names its files in the record

- **Today.** The turn's record names no file after a cancel in a quit's shutdown, though the files still open were closed with `commit` false. A cancel in the hand-over names them.
- **Wanted.** Each such file is named as refused at `end`, with the cause `stopped`.
- **Where.** `crates/wasiverse-core/src/session.rs:cancelled_in_shutdown`.

### A stop's graces share one deadline

- **Today.** In Node each mount whose call does not settle adds its own second, so two such mounts take two seconds.
- **Wanted.** One deadline for all the closes a stop makes, or a page sentence that says the graces add up.
- **Where.** `crates/wasiverse-node/index.cjs:settlesInGrace`, `docs/results.md`.

### A file event does not copy the provider table

- **Today.** Each file event a Rust caller steps copies every mount's path and provider into the guard it holds.
- **Wanted.** The guard holds the shared table and one address.
- **Where.** `crates/wasiverse/src/drive.rs:HostSide::on_request`, `crates/wasiverse/src/lower.rs:ProviderTable`.

### An idle or lifetime ending lets go of staged bytes at once

- **Today.** After an idle or lifetime end, each library's path adapter keeps the open file's staged bytes and its handle until the caller next touches the session. A session nobody asks again holds up to `max_staged_bytes`, 20 MiB in the measured case.
- **Wanted.** The timer's ending ends each adapter, so the bytes go when the session ends.
- **Where.** `python/wasiverse/_mounts.py:_MountDispatcher.end`, `crates/wasiverse-node/lib/mounts.cjs:PathMountAdapter.end`, `crates/wasiverse-core/src/expiry.rs`.

### An async handle provider in Python is told of its files at an abandon

- **Today.** A Python `async def` handle provider gets no close for any open file at a Ctrl-C, a timeout, or a cancel. Its handles are never released. The page says it is told nothing.
- **Wanted.** Each open file gets one close with `commit` false, awaited one at a time under a bounded drain. The drain awaits the shielded closes again at each cancel, and cuts off a close that has not returned by its bound. A plain `asyncio.shield` is not sound: a second cancel ends the caller's wait while the closes go on after the caller has left, and a close that never returns holds the leave.
- **Where.** `python/wasiverse/_session.py` (`_door_abort`), `python/wasiverse/_drive.py` (`drain`, `_drive_async`), `python/wasiverse/_mounts.py:_HandleMountAdapter`.

### The pages say how long a tool call waits with no time limit

- **Today.** A tool call with a cancel and no time limit ends after 3,600 seconds. No page says so.
- **Wanted.** A sentence on the page.
- **Where.** `crates/wasiverse/src/tools/bound.rs:WAIT_CEILING`, `docs/results.md`, `docs/tools.md`.

### A caller that leaves has one verb for each case

- **Today.** Two acts share four verbs. A caller that gives up the event it holds is `give_up` in the core's cancel handle, `begin_abandon` in the core's session, `Session::abandon` in the Rust library, `abandon` in both bindings' native classes, and `Run::leave` and `internal::leave_run` for a one-shot run. A caller that left at a moment it did not choose is `CancelHandle::leave`, `begin_leave`, `Session::leave`, `internal::leave`, and `Closer::Leaver`, and Python's method for it is `_door_abort`. So `leave` on a `Run` is what `abandon` is on a `Session`, and `leave` on a `Session` is something else. A third meaning sits beside them: `FileAction::Leave` and `leave_open_files` are what the engine does with files. Python's driver takes `leaves=` on one path and `abandons=` on the other. The reason for a stop is four booleans on one handle, `cancelled`, `closing`, `leaving`, and `given_up`.
- **Wanted.** `abandon` for an event given up, on a run and a session alike. `leave` for a caller that left, and for nothing else. The reason for a stop is one enum.
- **Where.** `crates/wasiverse-core/src/step.rs` (`CancelHandle`), `crates/wasiverse-core/src/session.rs`, `crates/wasiverse-core/src/ending.rs`, `crates/wasiverse/src/drive.rs` (`Run::leave`), `crates/wasiverse/src/session.rs`, `crates/wasiverse/src/internal.rs`, `python/wasiverse/_session.py`, `python/wasiverse/_drive.py`, `crates/wasiverse-node/index.cjs`.

### A mount that is called no more has one owner

- **Today.** "Called no more" is one phrase with two owners, two causes, and two identities. In Rust the front door's `ProviderTable` marks a provider that panicked, by the provider's address, so every path it is mounted at stops. In Node a module-level `WeakSet` named `unsettled` marks an adapter whose call did not settle within the grace, by the adapter, so the same provider at a second path is still called. Each writes its own refusal words. Python has neither. The engine knows of none of it, so a file call for such a mount still crosses to JavaScript to be refused there. The table that decides lives in `lower.rs`, the module that turns options into the engine's.
- **Wanted.** One type in the front door that holds why a mount is called no more, a panic or a call that never settled, and answers for it. Node tells it, and asks it nothing after.
- **Where.** `crates/wasiverse/src/lower.rs` (`ProviderTable`), `crates/wasiverse/src/drive.rs` (`HeldCall`), `crates/wasiverse-node/index.cjs`.

## Memory and zip mounts

### A zip archive is held within a limit

- **Today.** A zip mount's archive is read whole into host memory at each run's and each session's start, counted against nothing. A 200 MiB archive adds about 200 MiB to each.
- **Wanted.** The archive is read from the file as needed, or counted against a limit.
- **Where.** `crates/wasiverse/src/lower.rs:owned_mounts` (`MountSource::Zip`).

### A stored zip member is counted

- **Today.** A member stored without compression is served from the archive and charged to nothing. 50 MiB was read under a limit of 1 byte.
- **Wanted.** One rule for stored and compressed members, stated on the page.
- **Where.** `crates/wasiverse-wasi-p1/src/zip_fs.rs:ZipFs`.

### A zip mount with no room

- **Today.** A zip open with no room fails with ENOMEM and records a fault. A memory mount's starting files can use the whole budget and starve the zip. `import pkg` from the zip raises `OSError: [Errno 48] Out of memory`, not `ImportError`. Each ENOMEM is a fault, so a loop of failed opens fills the 1,000 recorded faults and crowds out a provider's real ones.
- **Wanted.** A zip budget of its own, or members counted at the start. An ENOMEM is not recorded as a fault of the caller's.
- **Where.** `crates/wasiverse-wasi-p1/src/zip_fs.rs:ZipFs::from_bytes_with_budget`, `crates/wasiverse/src/lower.rs:check_memory_mounts`.

### Names, folders, and links count against a limit

- **Today.** Names, folders, link targets, and inodes count against no byte limit. Under the default file-call limit, 10,000 links of 4,000-byte targets add about 45 MiB to the host. With no file-call limit, 100,000 add 443 MiB.
- **Wanted.** Their bytes count against `max_staged_bytes`, or a count of entries is bounded.
- **Where.** `crates/wasiverse-wasi-p1/src/mem_fs.rs:MemFs`.

### One refusal for one input in every library

- **Today.** The shared rows agree, but which key a refusal names depends on order. Python and Node keep the caller's order, Node puts integer-like keys first, and Rust sorts. `{"/2", "2"}` is named one way in Python and the other in Node. The prefixes differ too.
- **Wanted.** Keys sorted before the check in every library, so one input gives one message.
- **Where.** `python/wasiverse/_types.py` (`MemorySource`), `crates/wasiverse-node/lib/mounts.cjs:MemorySource`, `crates/wasiverse/src/lower.rs:check_memory_mounts`.
- **Breaking.** A message changes.

## Security hardening

### Remaining caller-path opens set `O_NOCTTY`

- **Today.** `HostDirFs` in `wasiverse-wasi-p1` and `wasiverse-core`'s host opens set `O_NOCTTY`, while seven opens of caller-supplied paths outside those crates still use plain `std::fs::read`, `std::fs::read_to_string`, or `File::open`.
- **Wanted.** Every remaining caller-path open sets `O_NOCTTY` on Unix too.
- **Where.** `crates/wasiverse/src/cli/run.rs` and `crates/wasiverse/src/cli/compile.rs` (`--wasm`), `crates/wasiverse/src/lower.rs` (Zip mount source), `crates/wasiverse/src/cli/args.rs` and `crates/wasiverse/src/catalog.rs` (`--catalog`, `Catalog::from_file`), `crates/wasiverse-py/src/lib.rs` (catalog file), `crates/wasiverse-store/src/download.rs` (`DownloadFrom::Folder`).

### Store files are read as they were checked

- **Today.** The standard library is checked when a run starts and then read through the checked handle. A rename over it is not seen, but bytes written in place, or through a hard link, are read as changed. Listing a program's packages checks the file and then opens it again by path, so a rename between the two lists another archive's packages. The store is trusted, so neither is a hole in the model.
- **Wanted.** A private copy, or a check on each read, and the page says the check is at the start of each run. The listing reads through the checked handle.
- **Where.** `crates/wasiverse-wasi-p1/src/mem_fs.rs` (`add_readonly_host_handle`), `crates/wasiverse/src/program.rs:CheckedLibrary`, `crates/wasiverse/src/listing.rs:packages`.

### Download waits on a page, and an overall bound

- **Today.** A download fails below about 64 KiB a second on average, after a 1 MiB allowance. A 110 MB file is bounded at about 29 minutes and Python's files at about 80. The store page gives the waits, and the install page does not. There is no overall bound.
- **Wanted.** The waits on the install page, and one bound for the whole download.
- **Where.** `crates/wasiverse-store/src/download.rs`, `docs/install.md`, `docs/store.md`.

### A private root has a size bound

- **Today.** `root=True` makes a folder in the temporary folder with no size limit. A 3 GiB sparse file was accepted. `SECURITY.md` names the disk a private root fills as yours to guard. The security page's note on your disk names writable grants alone.
- **Wanted.** A limit on what a private root holds, or the security page says it fills the temporary folder.
- **Where.** `crates/wasiverse/src/private_root.rs:Scratch`, `docs/security.md`.

### A read-only grant above the temporary folder hides other runs' roots

- **Today.** A read-only grant of `/` or the home folder is allowed. It shows the program the private roots of the user's other runs. The security page says hiding them is planned.
- **Wanted.** Other runs' private roots are hidden inside any grant.
- **Where.** `crates/wasiverse-core/src/grants.rs:judge_host_grants`, `docs/security.md`.

### A `root=` folder on Windows is made through a held handle

- **Today.** A missing `root=` folder is made by path on Windows. A junction swapped in at a part already made leaves an empty folder elsewhere.
- **Wanted.** Each part is made relative to a held handle of its parent, as on POSIX.
- **Where.** `crates/wasiverse-core/src/platform/windows.rs:make_private_dirs`.

## Code structure

### What a path names is decided once

- **Today.** Ten handlers call the link walk by hand at 13 sites. Twenty reads of `trailing_slash` and `last_is_dot*` sit across ten handlers. The limit of 40 links is defined three times. `ResolvedPath.trailing_slash` also means "the last part is `.`".
- **Wanted.** `resolve_dir_and_path` calls the walk and returns what the path names, and handlers match on that. The field is `names_folder`. One link limit.
- **Where.** `crates/wasiverse-wasi-p1/src/path.rs:ResolvedPath`, `crates/wasiverse-wasi-p1/src/syscalls/path.rs`.

### The private root has one owner and one name

- **Today.** The type is `Scratch`, the module `private_root.rs`, and the option `Root::Private`. The core refuses a grant at any name that starts with a root's prefix, in any case. The sweep takes only a name of the full grammar, so the two rules differ. The sweep's thread is started detached, and its only record is the static `REMOVING_IN`.
- **Wanted.** `PrivateRoot`. One home for the name grammar. The sweep's thread and flag belong to the process state that owns every other process-wide thing.
- **Where.** `crates/wasiverse/src/private_root.rs:Scratch`, `crates/wasiverse/src/private_root.rs:REMOVING_IN`, `crates/wasiverse-core/src/grants.rs`.

### "Made in this process" is one type

- **Today.** Ten places record a process id so a forked child neither uses nor frees what its parent made.
- **Wanted.** One type in the front door that holds a value and its process id and forgets the value in a child. `Run`, `Session`, and `Wasiverse` hold their parts in it.
- **Where.** `crates/wasiverse/src/private_root.rs`, `crates/wasiverse-py/src/front.rs`, `crates/wasiverse-py/src/front_session.rs`, `python/wasiverse/_session.py`, `crates/wasiverse-core/src/process.rs`.

### How a program is hosted is one type

- **Today.** The front door checks `entry.name == "python"` at about ten sites to choose the first argument, the library mount, the reserved folder, the session file, and the allowed options. `"perl"` appears too. A caller's catalog entry named `python` gets all of it.
- **Wanted.** One `Hosting` value for each program kind, chosen once.
- **Where.** `crates/wasiverse/src/program.rs`, `crates/wasiverse/src/lower.rs`, `crates/wasiverse/src/session.rs`, `crates/wasiverse/src/listing.rs`.

### The options share one shape

- **Today.** `RunOptions` and `SessionOptions` share 23 fields. The core's `RunConfig` and `SessionConfig` do the same, and bridges exist only for that.
- **Wanted.** One struct for what a program may reach and use, inside both options types.
- **Where.** `crates/wasiverse/src/options.rs`, `crates/wasiverse-core/src/config.rs`.
- **Breaking.** Public fields move.

### Retired words leave the code

- **Today.** The code a maintainer reads still says `door` 327 times, `guest` 468, and `deadline` 141. Files are named `front_door.rs`, `_door_tools.py`, `tests/test_front_doors.py`, and `examples/embedder_check`. Python's `_run`, `_runner`, and `_wasm_run` do not say what they hold, and `_artifacts.py` holds the catalog. No glossary page maps the old words to the new. The glossary test does not read `tests/`.
- **Wanted.** Files and types renamed as they are touched, a glossary page with both columns, and the test reads every folder.
- **Where.** `crates/wasiverse/src/front_door.rs`, `python/wasiverse/_door_tools.py`, `tests/test_glossary.py`.

### The Python program builds as a peer

- **Today.** Eight programs build under `guests/<name>/`. Python builds from `scripts/` (65 files), `recipes/` (133 files, mixing what ships with what builds), and `guests/python/build_layered.sh`. There are two pin lists, two output folders, and three cache keys. Six scripts have no caller in the build. They are `bench_native.py`, `bench_native_pandas.py`, `compare_snapshots.py`, `audit_openblas_void.py`, `make_openblas_void_patch.sh`, and `openblas_make_void.py`. Two of them are run only by a check of wasi-python's.
- **Wanted.** One folder per program under `programs/`, with one entry, one pin list, and the shipped source apart from the build inputs. The six scripts go.
- **Where.** `scripts/`, `recipes/`, `downloads/SHA256SUMS`, `guests/SHA256SUMS`, `guests/python/build_layered.sh`, `release/set_key.py`.
- **Why it waits.** It moves about 200 files and is too large to make safely beside a first release.

### The build's tests and names leave wasi-python

- **Today.** The tests of wasiverse's Python build (`test_line.py`, `test_build_progress.py`, `test_patches.py`, `test_set_key.py`) sit in wasi-python's folder, under its `tests/unit/`, and nothing runs them. `test_set_key.py` calls `gate_files`, which `release/set_key.py` lacks. The built set is named `wasi-python-set` in CI, and the build's folder is `/wasi-python-build`.
- **Wanted.** The build's tests run under `tests/` as build tests. The names say wasiverse. The separation test also holds the reverse direction, with a list of what wasi-python still reads.
- **Where.** wasi-python's `tests/unit/`, `.github/workflows/wasiverse-ci.yml`, `.github/workflows/set-cache.yml`, `guests/python/build_layered.sh:CANONICAL_BUILD_ROOT`, `tests/test_front_pages.py`.

### `release/` holds the release's files only

- **Today.** `release/` holds files of four owners. `set_key.py`, `build-constraints.txt`, `build-backend.in`, `maturin.txt`, and `linker.txt` are the build's. `ci_classifier.py` is CI's, and it names a root `rust-toolchain.toml` that does not exist. `loopback_registries.py` is a test tool. Names such as `release_pins.py` beside `committed_pins.py` do not say what they do.
- **Wanted.** Each file lives with its owner, and each name says what it does.
- **Where.** `release/`, `release/ci_classifier.py`.

### The tool schema rules have one source

- **Today.** Python vets a tool's schema with its own copies of the checked and ignored keyword lists. A descriptor is rendered as a Python signature in two files with the same private names.
- **Wanted.** One source for the keyword lists, held equal by a shared case. One signature renderer that the build copies into the program.
- **Where.** `python/wasiverse/_tool_schema.py`, `python/wasiverse/tools.py`, `recipes/guest/host/tools.py`, `crates/wasiverse/src/tools/schema.rs`.

### The test folder is sorted by kind

- **Today.** `tests/` holds about 130 test files. 54 run no program, and only names tell the kinds apart. Four grab-bags remain: `test_audit_regressions.py`, `test_runner_and_limits.py`, `test_tools_results_output.py`, and `test_sessions_snapshots_wasm_cli.py`. `test_session_programs.py` and `test_program_sessions.py` mirror each other. `conformance/programs.py` imports test modules, one by a private name, and a test module imports it back. The Rust tests have no shared module, and `crash_and_security.rs` is about 2,400 lines on six subjects.
- **Wanted.** Folders for pages, build, release, CI, and the repository. The grab-bags dissolve. One shared helper module for `tests/` and `conformance/`. A shared module for the Rust tests.
- **Where.** `tests/`, `tests/_fixtures.py`, `conformance/programs.py`, `crates/wasiverse-core/tests/crash_and_security.rs`.

### The suites harness has one base

- **Today.** `Stream` and `Session` are defined in both `pytest_suites.py` and `cpython_suite.py`, and other run types twice. `TIERS` and `SHARD_LIST` are each defined twice. "upstream" is used 143 times.
- **Wanted.** One module owns plans, groups, and tiers, and one owns the run types.
- **Where.** `tests/suites/pytest_suites.py`, `tests/suites/cpython_suite.py`, `tests/suites/tiers.py`, `tests/suites/shards.py`, `tests/suites/places.py`.

### Small structural names

- **Today.** Two types are named `CancelHandle`, the core's and the front door's. The bindings' event kinds are `raw` and `fs` where Rust says `HostCall` and `File`. The tool-thread count is kept in Python and mirrored into the core. `Bound` means a call's time limits in Rust and a keyword in Python's `_bound_keywords`. The check before program code runs is called at three entries. Every module of the core and the file layer is `pub` but two, the core's `ending` and the file layer's `words`.
- **Wanted.** One name for each idea, one function for the entry check, and modules public only where a crate means them to be.
- **Where.** `crates/wasiverse-core/src/step.rs:CancelHandle`, `python/wasiverse/_drive.py`, `crates/wasiverse-node/src/events.rs`, `python/wasiverse/tools.py:_bound_keywords`, `crates/wasiverse-core/src/lib.rs`, `crates/wasiverse-wasi-p1/src/lib.rs`.

### The core's session has one way in

- **Today.** `SessionMachine` keeps a blocking form of each act beside the split form the product uses: `run_turn`, `checkpoint`, `close`, `close_with_handler`, and `finish_turn_step`. No product code calls them. The front door uses `start_turn_step`, `begin_checkpoint`, and `begin_close`. Twenty-six calls of `run_turn` across six of the core's test files test a path no caller takes.
- **Wanted.** The blocking forms move to a test helper built on the split ones, or go, so the core's tests drive the session as the front door does.
- **Where.** `crates/wasiverse-core/src/session.rs`, `crates/wasiverse-core/tests/`.

### A refusal names its option by a key each front end spells

- **Today.** The engine and the front door write each refusal with the option named as Python spells it. Node rewrites the text by a table of 22 templates and a second rule for limits, and the command rewrites it by two string replacements. An option added to a message needs a new row, and nothing fails without one. Two items already here, "The names table uses the template that fits best" and "A grant refusal names an import path entry as Node writes it", are symptoms of it.
- **Wanted.** A refusal carries the option's key apart from its words, and each library and the command spell the key as their caller wrote it. The table and both replacements go.
- **Where.** `crates/wasiverse-node/src/convert.rs` (`NODE_WORDS`), `crates/wasiverse/src/cli/run.rs` (`in_flag_words`), `crates/wasiverse/src/error.rs` (`Error::Invalid`).

### A cache entry's record is one type

- **Today.** The record beside a compiled program is one line of text, written by `format!` in one place and rewritten token by token in another. Five places read it, each by its own split: the program it names, the digest, the stamp, and the start flag twice. The code calls it a record and a sidecar, and its file ends `.blake3` though it now holds four things. The decision to trust an entry is in one function, which is right, and the format it reads is not.
- **Wanted.** One `EntryRecord` with a parse and a line. Every reader and both writers use it, and one word names it.
- **Where.** `crates/wasiverse-core/src/cache.rs`.

### Modules past one job are split

- **Today.** Six files hold several jobs each. `crates/wasiverse/src/lower.rs` (1,241 lines) holds the provider table that serves mounts as a program runs, the lowering of grants and mounts, Python's import-path checks, the refusals of a call's options, and the start of a run. `crates/wasiverse-core/src/session.rs` (2,031) holds the session machine, the shutdown, the checkpoint, the shared machine, the turn's stepper, and the making of a snapshot. `crates/wasiverse-node/index.cjs` (1,410) holds option reading, the serving of events, and the classes. `crates/wasiverse-node/lib/mounts.cjs` (1,782) holds `MemorySource`, `Mount`, the handle adapter and its reply checks, the path adapter, and the one-string send limit. `python/wasiverse/_mounts.py` (1,546) holds both adapters and the dispatcher. `crates/wasiverse-node/test/node_bun.test.mjs` is 6,932 lines with 120 flat cases on about fourteen subjects.
- **Wanted.** `lower.rs` gives `providers.rs`, `python_imports.rs`, and `refusals.rs`. The core's `session.rs` gives `shutdown.rs`, `checkpoint.rs`, `shared.rs`, and `turn.rs`. `index.cjs` gives `lib/options.cjs` and `lib/serve.cjs`. `mounts.cjs` gives `memory.cjs`, `handles.cjs`, `paths.cjs`, and `send.cjs`. `_mounts.py` gives one file an adapter. The Node test gives one file a subject.
- **Where.** The six files named.

### The catalog crate holds the catalog alone

- **Today.** `wasiverse-catalog` is the workspace's one crate with no crate below it, so it also holds what every crate needs: `sha256_hex`, `verify_bytes_sha256`, `current_host_platform`, and the rule for names Windows reads otherwise. The file layer depends on the catalog for that one rule.
- **Wanted.** A small base crate holds the four, or the name rule lives in the file layer, and the file layer names no catalog.
- **Where.** `crates/wasiverse-catalog/src/lib.rs`, `crates/wasiverse-wasi-p1/src/path.rs`, `crates/wasiverse-wasi-p1/Cargo.toml`.
- **Breaking.** Public items of a published crate move.

## Tests and CI

### Each test is seen green on CI's pinned tools and on its own system

- **Today.** CI pins Bun 1.2.14. The Node suite has passed on it on Linux, and its abort, wedge, and fuzz probes were run only on Bun 1.4.4. CI pins TypeScript 6.0.2 with `@types/node` 26.1.2, and local checks used 5.0.2 and 5.8.3. Windows code was only type-checked and linted from macOS. Not yet seen on their own systems are the Windows cache stamp tests, the trailing-slash answer on Windows, `catch_unwind` across the MSVC unwinder with thin LTO, and the zig-linked glibc 2.28 addon unwinding.
- **Wanted.** Each seen green on the pinned versions and on a runner of its own system.
- **Where.** `.github/workflows/wasiverse-ci.yml`, `.github/workflows/release.yml:test-hosted`, `crates/wasiverse-node/test/node_bun.test.mjs`.

### A Windows test of device names in a granted folder

- **Today.** The host-folder half of the device-name rule runs only under `cfg(windows)`, and no test opens `CON` or `a.` in a granted folder.
- **Wanted.** A `#[cfg(windows)]` device-name test, seen failing first.
- **Where.** `crates/wasiverse-wasi-p1/src/os_fs.rs:HostDirFs`.

### Shared handle-mount cases for the size bound and the inode

- **Today.** Shared cases hold a handle file's stat of 2^63 bytes as a fault by path, by open, and by handle, and a handle file's inode by `stat`, `fstat`, and `scandir`. No shared case lists a handle file of 2^63 bytes with `scandir`.
- **Wanted.** A shared case of `scandir` over a handle file of 2^63 bytes.
- **Where.** `conformance/adapters.json`, `tests/test_path_adapters_agree.py`.

### A test of a session's peak memory

- **Today.** No test in any library holds `peak_memory_bytes` for a session turn or a run from a snapshot.
- **Wanted.** A test of two turns, where the second's peak is at least the first's.
- **Where.** `crates/wasiverse/tests/`.

### `compile_fail` doctests fail for the reason they state

- **Today.** On stable Rust a `compile_fail` doctest's error code is not checked. A doctest that later fails for another reason, such as a renamed field, still passes.
- **Wanted.** A nightly doctest job, or a twin beside each that builds the same value the allowed way.
- **Where.** `crates/wasiverse/src/lib.rs`, `.github/workflows/wasiverse-ci.yml`.

### The worker-pool test discriminates on a small machine

- **Today.** The Node pool test tells the old code from the new only where the pool holds three workers or more. On a two-thread machine the old code passes too.
- **Wanted.** A test that fails on the old rule on any machine.
- **Where.** `crates/wasiverse-node/test/node_bun.test.mjs`, `crates/wasiverse-node/src/worker.rs`.

### The shared cases have one runner and a stated format

- **Today.** Four shared files have four unrelated runners: a script with its own host table for `cases.json`, a second script with its own for `sessions.json`, a pytest file that starts Node for `adapters.json`, and three separate readers for `memory_sources.json`. Nothing says every library runs every file, and no test fails when one skips. `adapters.json` never runs under Bun. Each file carries `schema_version`, and no driver reads it. The format lives only in the drivers, which already differ: a case with no `tick_per_call_ns` gets 0 in Python and 1,000 in Node and Rust. The fixtures are split between `conformance/fixtures/` and the Node crate's test folder, and the engine's own tests read from the Node crate.
- **Wanted.** One runner that lists the shared files and the libraries, and fails when a library runs fewer cases than a file holds. A page or a schema for each file's keys, and drivers that refuse a key they do not know. One fixtures folder that every crate reads.
- **Where.** `conformance/run_conformance.py`, `conformance/node_driver.mjs`, `crates/wasiverse-tools/src/bin/conformance_driver.rs`, `conformance/sessions.py`, `tests/test_path_adapters_agree.py`, `crates/wasiverse-core/tests/session_endings.rs`, `crates/wasiverse-node/test/fixtures/`.

### The public records see what a caller can name

- **Today.** Python's record lists a class's methods and a dataclass's fields. It misses every property, `Session.ended_reason`, `Session.shutdown_outcome`, `Snapshot.origin`, `Mount.kind`, `Wasiverse.store`, `MemorySource.files`, and `Tool.input_schema` among them. It misses a dataclass's methods, an exception's fields such as `SessionEnded.reason`, and every annotation. `Wasiverse`'s methods take `**options`, so the record holds none of their options. Rust's record says it cannot see what a macro makes, and the five enums of words get `as_str` and `Display` from one. This extends "The public record sees every change that breaks a caller", which lists other misses.
- **Wanted.** Python's record lists properties, a dataclass's public methods, and an exception's fields, and a test holds each `Wasiverse` method's options to its function's. Rust's record lists what `words!` makes.
- **Where.** `tests/test_public_api.py` (`_symbol_lines`), `tests/public_api.txt`, `python/wasiverse/_wasiverse.py`, `crates/wasiverse/tests/public_api.rs`, `crates/wasiverse-wasi-p1/src/words.rs`.

## wasi-python (the older product)

### A release workflow for wasi-python

- **Today.** wasi-python lives under `wasi-python/` and has no release workflow. Its release checks skip by a need, and 77 checks need the workflow that was removed. The precheck's `WORKFLOW` names `.github/workflows/wasi-python-release.yml` inside wasi-python's folder, and its checks look for that file at the repository's root. Neither exists. Its `HOOK_BODY` runs `release/precheck.py` from the repository's root, where it is not, so a hook installed by `--install` would fail every push.
- **Wanted.** A release workflow of its own, named `wasi-python-release.yml`, with its PyPI publisher moved to that name. The precheck names it at the repository's root. The hook changes into `wasi-python/` first.
- **Where.** `.github/workflows/`, `wasi-python/release/precheck.py:WORKFLOW`, `wasi-python/release/precheck.py:HOOK_BODY`.

### CI for wasi-python

- **Today.** No workflow runs wasi-python's tests, its site, or its generated-page checks. A change under `wasi-python/` runs only wasiverse's lint.
- **Wanted.** A workflow that runs `uv run --locked pytest -m 'not slow'` and the strict site build in `wasi-python/`, on changes to `wasi-python/`, `scripts/`, and `recipes/`.
- **Where.** `.github/workflows/`, `release/ci_classifier.py:DOCS_TOP_DIRS`.

### wasi-python reads only what it is given

- **Today.** The harness sets `REPO` to the parent folder and reads `build/` and `downloads/SHA256SUMS` there. The two oracle paths resolve under the root's `build/`. 22 test files join onto the root's `scripts/` or `recipes/`. `CONTEXT` points at `wasi-python/context/`, which does not hold the tree.
- **Wanted.** wasi-python takes a built set by a path it is given and reads nothing else outside its folder.
- **Where.** In wasi-python's folder, `tests/harness/paths.py:REPO` and `tests/harness/jobs.py:ORACLE_HOME`.

## Recorded differences

### `utime` with no times stamps the host's time under a virtual clock

- **Today.** With a virtual clock and file details not normalized, `os.utime(path)` stamps the host's real time. CPython's `test_utime_current` and `test_utime_current_old` are expected failures. The rule is that file times are the host's unless file details are normalized.
- **Wanted.** A decision to keep the rule or follow the virtual clock, stated in the release notes.
- **Where.** `crates/wasiverse-wasi-p1/src/os_fs.rs:HostDirFs` (set times), `tests/suites/plans/python.toml` (`host-file-times`).
- **Why it waits.** Following the virtual clock for `utime` alone would put two timelines in one folder.

### A backslash in a file name is refused on every system

- **Today.** A backslash in a name is refused with EINVAL, so a name means the same file wherever the sandbox runs. Two zipfile tests are expected failures.
- **Wanted.** The rule stays, named in the release notes, or a backslash is taken as a character on POSIX hosts.
- **Where.** `crates/wasiverse-wasi-p1/src/path.rs`, `tests/suites/plans/python.toml` (`backslash-names`).

### A cancel from another thread lets one more call through

- **Today.** A cancel set while the program computes lets one more tool call, host call, or output callback through before the run stops. The pages say a cancel is seen at the program's next check.
- **Wanted.** No call reaches the caller after a cancel is set.
- **Where.** `crates/wasiverse/src/drive.rs`, `crates/wasiverse-core/src/step.rs:CancelHandle`.

### A fault handler set after the first run, and a second engine

- **Today.** On macOS a fault or SIGILL handler set after wasiverse's first run would kill or hang the process at the next trap, so wasiverse refuses every later run. A second WebAssembly engine made in the same process, such as the `wasmtime` Python package, causes the same refusal. So does a second installed copy of the Node package, such as a provider package's own: once the second copy's engine starts, every run of the first throws `ERR_WASIVERSE_RUNTIME`, since its handler for SIGSEGV was replaced. Two copies can share `Errno` values, and only one of them may run programs.
- **Wanted.** wasiverse survives a handler set later, or restores its own, so the refusal can go, and two copies of the Node package each run programs in one process.
- **Where.** `crates/wasiverse-core/src/process.rs`, `docs/results.md`, `docs/when-a-run-fails.md`.

## To confirm

These were measured and not traced in the code, so each needs a check before work starts.

- **Two descriptors on one path-mount file.** Each does not see the other's writes until a sync and a reopen, and a zero-length `pwrite` past the end extends the file. Both were measured on Node.
- **`compile --out` into a missing folder.** The folder is made by `create_dir_all`, so at mode 0755 under a umask of 022, where a cache folder is made at 0700. An `--out` inside a cache is refused. Check whether a missing `--out` folder should be made for the user alone.
- **A constructor for `Answer::Ended`.** It is a struct variant in `crates/wasiverse/src/drive.rs`. The enum is `#[non_exhaustive]`, and the variant is not and has no constructor, so a caller builds it by its fields. Check whether it needs a constructor before a field is added.
- **`manual()` for an unknown name.** Python raises `UnknownProgram`, Rust returns `None`, and Node returns `null`. It was left as it is in the public names.
- **`runWasm(path)` shows the first four bytes of a host file in its error.**
