# Review of wasiverse 0.1.0 — pre-release security review

- **Date:** 2026-12-19
- **Reviewer:** an agent (Claude Fable 5.2), a fresh sub-agent of the release session; not the author
- **Reviewed:** `wasiverse-build` at `5a4d92ded22e04ad94e91d3052df45e9e5b1a52c`, with the working tree's uncommitted specification 247 on top of it. In that tree wasiverse's release workflow is `.github/workflows/release.yml` and wasi-python's is `wasi-python-release.yml`. Compared with the last security review's commit, `426bbd6f`. Since it: 328 commits; under `crates` and `python`, 292 files, +42,318 and -15,829 lines (EXECUTED, `git diff 426bbd6f..HEAD --stat -- crates python`).
- **Run:** none read. This reviewer makes no `gh` call. The release workflow has never run end to end.
- **Re-ran:** `cargo test -p wasiverse-core --test crash_and_security` → 26 passed, 0 failed, exit 0. `cargo test -p wasiverse --test refusals` → 10 passed, 0 failed, exit 0. `uv run pytest tests_wasiverse/test_release_workflow.py -q` → 2 passed, 38 skipped, because PyYAML is not installed here; those 38 checks were not executed by this review.
- **Box:** 45 minutes, begun 10:39 EST. The file was written inside the box. What was not read is listed near the end.
- **Facts from GitHub and the registries:** the environments, rulesets, variables, secrets and PyPI publishers named below were read today by the release session (EXECUTED by it, not by this review).

## The earlier review's findings, checked again

The review of 2026-12-14 read `426bbd6f`. It left no High and no Medium, and five Lows.

| Earlier item | Now | Evidence |
|---|---|---|
| N1, the 66-character pin | closed | `guests/SHA256SUMS`: 69 lines, every digest 64 characters (EXECUTED) |
| N4, `cargo publish` with the token ran build scripts | closed | `release/crates_release.py:134`, `:152`: `cargo package` and `cargo publish` both pass `--no-verify` (READ) |
| N3, a re-run of a partial publish | closed on paper | `release/publish_common.py:149-181` skips a version held with the attested digest and stops on another; `release/github_release.py:169-176` never changes a published release (READ) |
| N6, the cached module's start section and the uncapped turn | closed | `crates/wasiverse-core/src/cache.rs:279-311` treats an unread module as having a start section; `crash_and_security` passes (EXECUTED) |
| Low 4, `uv publish` not idempotent | closed | `release/pypi_readback.py:337-381` asks PyPI first and skips a wheel held with the same digest (READ) |
| Low 4, static npm and crates.io tokens; npm provenance read as JSON only | open | Low 3 below |
| Low 2, the Windows cache guard reads the leaf folder's access list only | open | `crates/wasiverse-core/src/platform/windows.rs` changed in message words only since `426bbd6f` (EXECUTED, diff) |
| Low 3, `Snapshot.load` allows 4 GiB | open | Low 5 below |
| Low 1, the Python licence line | open | `manifests/artifacts.toml:11` still reads `PSF-2.0 AND permissive-notices` (READ) |
| Low 5, no news file and no CHANGELOG lines | open | Release notes, below |

## Acceptance criteria against evidence

The criteria are the lines of `SECURITY.md` and the release's own promises.

**A. The sandbox.**

1. A program reaches no host file outside its folders — met. The WASI layer is what the last review read. `git diff 426bbd6f..HEAD -- crates/wasiverse-wasi-p1/src` shows renamed names, `#[non_exhaustive]`, and one accessor; `os_fs.rs`, `path.rs`, `mem_fs.rs` and `zip_fs.rs` are not in it (EXECUTED). `syscalls/fd.rs` became four files; a sorted line-by-line comparison of the old file with the new four differs only in `use` lines and the four `register` functions (EXECUTED).
2. Grants are judged once, for every library — met. The Python and Node bindings call the Rust library (`crates/wasiverse-py/src/front.rs:22-23`, `crates/wasiverse-node/src/lib.rs:28-29`, READ). Its judge adds the store, the default store and the caller's protected folders (`crates/wasiverse/src/front_door.rs:289-302`), and a root joins the grants before they are judged (`crates/wasiverse/src/lower.rs:783-785`). `crates/wasiverse-core/src/grants.rs` changed in message words only (EXECUTED, diff). `refusals` passes (EXECUTED).
3. Limits hold and have defaults — met. Memory above 4 GiB is refused (`crates/wasiverse/src/options.rs:622`, `:660-669`); staged bytes are never unbounded (`options.rs:464-466`); a turn's timeout is still cut to the session's lifetime when one is set (`crates/wasiverse-core/src/session.rs:694-703`). `crash_and_security` passes, 26 of 26 (EXECUTED). One default moved: a session has no lifetime unless given (`crates/wasiverse-core/src/config.rs:176`), by the owner's ruling in `context/decisions.md:857`; the 15-minute idle limit and each turn's timeout stay.
4. No environment or argument injection — met (READ). `check_env` refuses an empty key, `=`, NUL and `_PYTHON_` names (`lower.rs:624-645`). `PWD` is set only from a checked `cwd` (`crates/wasiverse-core/src/cwd.rs:31-66`). The command passes only `--env` pairs (`crates/wasiverse/src/cli/run.rs:268-273`).
5. `unsafe` stays in the audited seam — met. Lines holding `unsafe` outside comments: `cache.rs` 1, `platform/posix.rs` 16, `platform/windows.rs` 23, and none in any other file under `crates/` (EXECUTED, `grep`). Every other source file forbids or denies it.
6. Cached and precompiled modules — met (READ). The cache's change since `426bbd6f` is renames and `install_pinned_precompiled`, which checks the engine hash and the pin and fails closed on the start section (`cache.rs:279-311`).
7. Snapshot loading is bounded — met, with Low 5. Header and memory are read under caps, the declared size is checked before inflating, and the SHA-256 is compared (`crates/wasiverse-core/src/snapshot.rs:268-353`, READ).
8. A program file runs only when it matches its pin — met (READ). The wire is hashed against the compressed pin before unpacking, and the unpacked bytes against size and digest, into temporary files renamed only on a match (`crates/wasiverse-catalog/src/download.rs:232-256`, `:347-391`). A URL is `https://` or loopback (`download.rs:65-87`). Each use verifies the files again (`crates/wasiverse/src/program.rs:381`, `:326`).
9. Tool calls are capped — met on an outline reading only (`crates/wasiverse/src/tools/host.rs:15-25`, `:190-246`, READ).
10. No secret in an error — met for download addresses: `shown_url` drops the credential, query and fragment (`download.rs:49-62`, READ, with its unit test at `:625-640`).

**B. The release pipeline.**

1. No expression reaches a shell except through `env:` — met. A scan of every `run:` block of `release.yml` finds no `${{` (EXECUTED).
2. Actions are pinned and no checkout keeps credentials — met. No `uses:` lacks a 40-hex commit; 24 checkouts, 24 `persist-credentials: false`; no `pull_request` trigger (`release.yml:11-31`) (EXECUTED).
3. A job that holds a secret or `id-token: write` builds and runs nothing untrusted — met (READ). See the audit below.
4. A branch's dispatch signs and publishes nothing — met (READ): the sign jobs need `is_tag` (`release.yml:1062`, `:1265`) and each publish job needs a tag ref and the variable (`:2299`, `:2351`, `:2451`, `:2499`). A dispatch on a **tag's** ref is not told apart from the tag's push — Medium 1.
5. Signing and publishing happen only for a commit on `main` — not evidenced. Medium 2.
6. The attestation checks bind the tag — met (READ): `--repo`, `--signer-workflow`, `--source-ref "$REF"`, `--deny-self-hosted-runners` (`release.yml:588-599`, `:2278-2289`).
7. A published file is the attested file — met within one run (READ). Each publish job checks `SHA256SUMS` against the attest job's digest (`release.yml:2325-2327`, `:2377-2379`, `:2473-2475`, `:2534-2536`). Crates are packed again and must be the attested bytes (`release/crates_release.py:133-148`). Each registry is read back (`crates_release.py:186-199`, `release/npm_release.py:219-262`, `release/pypi_readback.py:384-425`). Every release asset is downloaded and checked (`release.yml:2549-2571`). Across two runs of one tag it is not held — Medium 1.
8. The install scripts verify what they fetch — met (READ). `install.sh` fetches over https with TLS 1.2 and https-only redirects, under a size cap (`release/install/install.sh:406-407`), and installs only when the archive's SHA-256 equals both the release's `SHA256SUMS` and the digest written into the script (`:460`, `:468`). `install.ps1` does the same comparison (`release/install/install.ps1:234`, `:242`). The rendered digests are refused unless they are 64 hex digits (`release/render_install_scripts.py:71-75`).

## Workflow and release audit (rule 4b)

- **`.github/workflows/release.yml`** (READ: lines 1-202, 479-611, 715-728, 826-870, 1040-1175, 1354-1470, 2066-2572; the build and test jobs' bodies were not read). Top-level `permissions: {}` (`:33`). Jobs that hold more than `contents: read`:
  - `stage1-manifest-and-attest` and `stage2-attest-and-verify`: `id-token: write`, `attestations: write`. They hash files and run the repository's own `python3 -I release/*.py`. They build nothing and run no built file.
  - `sign-macos`, `sign-windows`: environment `signing`, the Apple or signing-service secrets. They check out `release/signing/` alone (`:1072`, `:1278`), and sign without running the command.
  - `publish-github-release`: environment `release`, `contents: write`.
  - `publish-pypi`: environment `pypi`, `id-token: write`; `uv` is pinned by checksum.
  - `publish-npm`: environment `npm`, `id-token: write`, `NPM_TOKEN` in one step (`:2470`).
  - `publish-crates`: environment `crates`, `CARGO_REGISTRY_TOKEN` in one step (`:2529`).
- **`release/github_release.py`**: a draft is filled, checked, then published once. A published release is never changed.
- **`release/publish_common.py`, `crates_release.py`, `npm_release.py`, `pypi_readback.py`**: publish only what a registry lacks; stop on a version held with other bytes; read back.
- **`release/signing/sign_macos.sh`, `check_secrets.py`**: the certificate and the key live in a temporary folder removed on exit; a random keychain password is masked; no secret is printed.
- **`release/install/install.sh`, `install.ps1`, `release/render_install_scripts.py`**: criterion B8.

## Findings, most severe first

No High.

1. **Medium — nothing stops a second run of one tag, and an agent may start one without asking** (`.github/workflows/release.yml:11-31`, `:80`, `:2299`; `release/github_release.py:177-193`; `.claude/settings.json:15`). The workflow has no `concurrency` group. Its plan reads a tag from the ref, not from the event, so `workflow_dispatch` on a tag's ref signs and publishes as the push does. `.claude/settings.json:15` pre-approves `gh workflow run release.yml` for every agent session; the owner approved that line when `release.yml` was wasi-python's, whose publish jobs need `github.event_name == 'push'` (`wasi-python-release.yml:1634`, `:1668`, `:1718`). Failure: the tag `wasiverse-v0.1.0` is pushed, `ENABLE_WASIVERSE_PUBLISH` is `true`, and the tag's run is in flight; a session runs `gh workflow run release.yml --ref wasiverse-v0.1.0`. The second run builds again, signs and notarizes again, and attests its own files under the same ref. Its macOS files differ, since each signature carries its own timestamp. It reuses the first run's draft, deletes the files whose digests differ, and uploads its own (`github_release.py:177-193`). Whichever run publishes the draft first fixes it, and each registry keeps the files of whichever run reaches it first. The outcome can be a 0.1.0 whose PyPI, npm and GitHub files come from two builds, a `SHA256SUMS` that does not list what a registry serves, two red runs, and versions that cannot be replaced. After the tag's run has ended the same command only signs a second time and stops red at `github_release.py:169-176`; nothing published changes. Why it is not High: only the owner's account can dispatch, and only the commit the owner tagged can be signed or published this way. What would close it: `github.event_name == 'push'` in the plan's tag test and in each sign and publish `if:`; a `concurrency` group on the ref; and line 15 removed or pointed at `wasi-python-release.yml`. For today: the owner takes line 15 out before setting the variable (a permission, so the owner's to do), no session dispatches on the tag, and the variable is unset when the run ends.

2. **Medium — nothing outside the tagged commit holds signing and publishing to `main`** (`.github/workflows/release.yml:105-110`, `:1062`). The ancestor-of-`main` check runs only when publishing is on, and it is the tagged commit's own file that runs it. `sign-macos` needs only a tag. The tag ruleset covers `refs/tags/v*` alone, and no environment has a required reviewer (EXECUTED by the release session). Failure: a tag `sec-runner-x`, or `wasiverse-v0.1.0` with publishing unset, is pushed at a commit that is not on `main`; `sign-macos` signs and notarizes that commit's command with the Developer ID certificate, and the signed files stay as the run's artifacts. With publishing on, a tag at a commit whose `release.yml` leaves the check out passes every environment's ref rule, and PyPI's publisher names a file and an environment, not a ref. A `wasiverse-v*` tag can also be deleted and pushed again at another commit; `--source-ref` binds the tag's name, not its commit. Why it is not High: a tag needs write access, which the owner's account alone has. What would close it: the tag ruleset extended to `wasiverse-v*`, `sec-runner-*` and `sec-guest-*` (the owner's to run); the ancestor check moved out of the `PUBLISH_ENABLED` test so signing needs it too; a required reviewer on `signing`, `pypi`, `npm` and `crates`.

3. **Low — the npm job's tool is the runner's own, the two registry tokens are static, and npm's provenance is read as JSON without checking its signature** (`release.yml:2466-2483`, `release/npm_release.py:183`, `:244-259`). Carried from the last review. Fix: revoke the 7-day npm token when the run ends; move npm and crates.io to trusted publishing after 0.1.0.

4. **Low — the pages and the release notes tell a reader to verify with `--repo` alone** (`docs/wasiverse/install.md:101`, `:130`; `release.yml:2335`). The repository holds two release workflows and four tag families, and a rehearsal or a second run attests other bytes for the same source. Fix text: `gh attestation verify <file> --repo ClayGendron/wasiverse --signer-workflow ClayGendron/wasiverse/.github/workflows/release.yml@refs/tags/wasiverse-v<version> --source-ref refs/tags/wasiverse-v<version> --deny-self-hosted-runners`, as `docs/how-to/verify-a-download.md:20-22` does for the other product.

5. **Low — carried bounds and one stale comment.** `Snapshot::load(path)` allows a 4 GiB image (`crates/wasiverse-core/src/snapshot.rs:262-264`, `:315-317`; Python's `Snapshot.load` gives no cap, `python/wasiverse/_snapshot.py:66`); fix: default the cap to the memory limit. The Windows cache guard reads the leaf folder's access list only. `crates/wasiverse-core/src/session.rs:84-85` says a turn with no timeout is "still bounded by session `lifetime`"; a session now has none by default, so the comment should say "when one is set".

6. **Low — downloads follow redirects by the client's defaults.** `ureq::get(asset_url).call()` sets no redirect rule (`crates/wasiverse-catalog/src/download.rs:184`), so a mirror may send the request to plain http (INFERRED from the client's defaults; not executed). `install.ps1` checks the size after the file is on disk and sets no redirect rule (`release/install/install.ps1:125-131`). The pins decide in both, so no wrong file is installed. Fix: refuse a redirect off https in both.

7. **Low — wasi-python's PyPI publisher still names `ClayGendron/wasi-python`, `release.yml`, `pypi`** (specification 247, "What the owner does", step 2, open). If the tag were pushed before the rename, the run would stop before attesting, since each npm package names `ClayGendron/wasiverse` (`release.yml:2234-2248`, READ). Fix: rename first, as planned, and remove that publisher.

8. **Low — `.claude/settings.json:14` pre-approves `gh run watch`**, which AGENTS.md forbids. Fix: remove the line.

## Constitution checks

- **§4.2, §4.8 (pinned, untrusted downloads):** hold for what was read: the catalog's pins are checked before a file is used, and a download writes only under the store and the cache.
- **§4.4 (two channels):** holds; `crates/wasiverse-core/src/imports.rs` changed in names only (EXECUTED, diff).
- **§4.15 (safe by default):** holds; the session lifetime default moved by the owner's ruling, and the turn timeout and idle limit stay.
- **§4.1 (patches named in the CHANGELOG):** not met for the three guest patches; see Release notes.
- **§7 ("publish a release ... without the owner's explicit instruction"):** `.claude/settings.json:15` lets a session start a publishing run without asking. Medium 1.
- **AGENTS.md, "A release keeps every proof of origin":** this is wasiverse's first release, so there is no earlier one to compare. Windows ships unsigned by the owner's ruling (specification 248), and the release notes say so (`release.yml:2336-2339`).

## Release notes

`CHANGELOG.md` has no wasiverse section and `context/changes/` holds no wasiverse news file (EXECUTED, `grep -i wasiverse CHANGELOG.md` prints nothing), so there is nothing for `release/version.py notes` to print. The notes a reader will see are the lines `release.yml:2331-2340` writes: the version, that every file is in `SHA256SUMS` and has a GitHub attestation, and that the Windows command is not signed. Read as an embedder would: they are true, and they say nothing of what the release holds. Three things are missing. The verify command binds the repository only (Low 4). The carried guest patches (`guests/jq/patches/0001-wasi-skip-dirs-repl-history.patch`, `guests/rg/patches/0001-wasi-single-thread-and-subprocess-refusal.patch`, `guests/sed/patches/0001-optional-inplace-and-e-refusal.patch`) are named nowhere a reader looks, which constitution §4.1 asks of the CHANGELOG. And the notes link no page; one line pointing at the documentation's install and security pages would do. These are Lows: write-ins to the notes' text, none a wrong statement.

## What was not read

- `crates/wasiverse-core/src/session.rs` beyond its limit lines, `expiry.rs` beyond its outline, and `snapshot.rs` beyond `check` and `load`.
- `crates/wasiverse/src/session.rs`, `drive.rs`, `results.rs`, `program.rs` beyond its verify and mount lines, and `tools/bound.rs`, `json.rs`, `schema.rs`.
- `crates/wasiverse-node/index.cjs` and `lib/mounts.cjs`; `crates/wasiverse-py/src/front*.rs`; `python/wasiverse/_session.py`, `_run.py`, `_door_tools.py`, `tools.py`.
- In `release.yml`: the bodies of the guest build, precompile, runner build, test and post-publish-confirm jobs. `release/package_manifests.py`, `archives.py`, `sign_windows.py`, `check_signature.py`, and specifications 231 and 233 beyond the lines cited.
- No release run exists to read, and the 38 workflow checks that need PyYAML did not run here.

## Disposition (filled in by the author, then confirmed by the reviewer)

1. Medium 1 — the pre-approval is removed. Asked on 2026-12-19, the owner said "yes, remove the settings line", and `.claude/settings.json` no longer names `gh workflow run`. The workflow itself is unchanged: nobody dispatches on the tag while its run is in flight, and the owner unsets `ENABLE_WASIVERSE_PUBLISH` after the release, as the finding's steps for the day say. A guard in the workflow is a change to the release recipe and is reserved for after 0.1.0.
2. Medium 2 — the ruleset is widened. The owner ran `gh api -X PUT repos/ClayGendron/wasiverse/rulesets/25363091` on 2026-12-19; its answer lists `refs/tags/v*`, `refs/tags/wasiverse-v*`, `refs/tags/sec-runner-*` and `refs/tags/sec-guest-*` under creation, deletion, non-fast-forward and update, with the admin role alone bypassing (READ, the answer; `updated_at` 2026-12-19T10:56:19-05:00). The ancestor check still runs only when publishing is on.
3. Lows 3 to 8 —

## Verdict

Lands: the release may go ahead on security with no High to wait on, provided that today no second run of the tag is started and `.claude/settings.json:15` is taken out before publishing is turned on (Medium 1), with Medium 2 and the Lows written into a specification before the next tag.
