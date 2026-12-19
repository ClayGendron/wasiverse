# 250: npm takes the release with no stored token

- **Status:** drafted and built 2026-12-19, on the owner's choice of that day (below).
- **Owner:** Clay Gendron
- **Kind:** the release recipe (constitution §5.6): the `publish-npm` job of `.github/workflows/release.yml` and its check. No change to `crates/`, `python/`, `src/`, any guest or the artifact set. `release/npm_release.py` is unchanged. Not structural.
- **Depends on:** 231 (the release publishes to npm and reads it back), 233 (the owner's steps), 247 (the workflow is `release.yml`).
- **Research it stands on:** npm's pages, read 2026-12-19: `docs.npmjs.com/trusted-publishers`, `docs.npmjs.com/cli/v12/commands/npm-trust`, `docs.npmjs.com/about-access-tokens`, `docs.npmjs.com/staged-publishing`; `nodejs.org/dist/index.json` the same day (Node 24.24.0 carries npm 11.21.3); the commit of `actions/setup-node` v6.5.0 from GitHub's API.

## Intent

231 published to npm with a granular token that lasted seven days, and reserved trusted publishing for later. On the day of the first release the owner read npm's own warning beside the token's "bypass two-factor authentication" box ("For automation or CI/CD uses, please use Trusted Publishing instead") and its page on tokens, which says direct publishing with a granular token is removed in January 2027. Offered the token for this one release or placeholders and trusted publishing with no token, the owner chose the second: "yes, can you create the placeholders locally without a github action step?"

## Decisions

1. **npm proves the run by its identity, and no token is stored.** Each of the eleven packages names one trusted publisher: `ClayGendron/wasiverse`, the workflow `release.yml`, the environment `npm`. The job already holds `id-token: write` and names that environment. Its publish step no longer reads `NPM_TOKEN` and writes no `~/.npmrc`. The secret is never made.
2. **A package must exist before npm will trust a publisher for it** (READ, the `npm trust` page: "The package you're configuring must already exist on the npm registry"). So the owner publishes eleven placeholders by hand first, version `0.0.0`, each a `package.json` and a README that says it holds no code and to install 0.1.0 or later. They are made outside the repository and are no artifact of a release. They carry no provenance, since no workflow made them; 0.1.0 and every later version carry it. After 0.1.0 the owner marks them deprecated.
3. **Node is pinned for the npm it carries.** npm proves a run by its identity from 11.5.1, on Node 22.14.0 or later (READ). The job sets Node 24.24.0 with `actions/setup-node` at the commit of v6.5.0; that Node carries npm 11.21.3 (READ). A guard step stops before publishing if Node is not that version, if npm is below 11.5.1, if `NPM_CONFIG_USERCONFIG` points npm at a settings file, or if an `~/.npmrc` stands. The action is given no registry address, which would write a settings file that names a token.
4. **What `npm_release.py` runs is unchanged:** `npm publish <file>.tgz --provenance --access public`, the root last, a version the registry holds with the same integrity skipped. A placeholder is another version, so 0.1.0 is new to the registry. The read-back is unchanged and still asks for npm's provenance naming `release.yml` at the tag's ref.
5. **A new trusted publisher lapses in two days** unless a publish has used it (READ: "must complete its first successful publish within 2 days"). If the tag is pushed later than that, the owner makes the eleven again.

## Design

The publish job gains a Node step and a guard step before its publish step, which loses its token. The same two steps, word for word, are a job of their own, `rehearse-npm-publisher`, which every run with runners reaches, a dry run among them: it holds no environment and no identity permission, and proves the pinned action, the Node it installs, its npm and the guards on a runner before any tag. npm's client asks GitHub for the run's identity token and exchanges it at the registry; the registry compares the repository, the workflow's file and the environment with what the package trusts. That exchange cannot be rehearsed: the environment `npm` deploys from the owner's tags alone. Its first use is the first publish, after the GitHub release is out. If it fails for npm's reasons (a publisher that lapsed or is misnamed), the owner corrects it and re-runs the failed job, which keeps the attested files (231). If it fails for the workflow's reasons, a re-run reads the tag's own file, so the fix needs a new version and tag.

## Scope

In: Decisions 1 to 5, the check, the owner's steps in 233. Out: crates.io, whose token stays for this release; staged publishing; taking a second publisher for the security lanes' tags, which publish through the same file and environment and so need none.

## Acceptance criteria

The new check is seen failing first.

1. No line of `release.yml` names `NPM_TOKEN`, `NODE_AUTH_TOKEN` or `_authToken`.
2. `publish-npm` names the environment `npm`, holds `contents: read` and `id-token: write` alone, and sets Node by an action pinned to a commit, with an exact version, no package cache and no registry address, before the publish step.
3. A guard step checks Node's version, npm's floor, `NPM_CONFIG_USERCONFIG` and the absence of `~/.npmrc`, in that order, before the publish step, which refuses an `~/.npmrc` again before `npm_release.py publish`. The read-back step still refuses one. The job names no secret at all.
4. `rehearse-npm-publisher` holds the same Node step and guard step as `publish-npm`, compared whole, runs wherever runners are built, and holds no environment and `contents: read` alone. Read from the next dispatch: it is green.
5. The release's workflow checks pass with the linters required, and `actionlint` is clean.
6. Read from the first tag's run: every one of the eleven packages is published and read back with its provenance.

## What the owner does

These replace step 7 of 233.

1. **Placeholders.** `bash ~/wasiverse-signing/npm-placeholders/1-publish.sh`: logs in to npm, publishes each of the eleven at `0.0.0` with `--access public`, and prints each name with its version. Grants nothing to the workflow.
2. **Trust.** `bash ~/wasiverse-signing/npm-placeholders/2-trust.sh`: for each package, `npm trust github <name> --file release.yml --repo ClayGendron/wasiverse --env npm --allow-publish`, with npm 11.15 or later, then `npm trust list`. Or, on each package's Settings page, Trusted Publisher: `ClayGendron`, `wasiverse`, `release.yml`, `npm`. Grants: a run of that file, in that environment of that repository, may publish that package. The environment deploys from `wasiverse-v*` and `sec-runner-*` tags alone, which only the owner may create.
3. **After 0.1.0 reads back.** `npm deprecate <name>@0.0.0 "placeholder, install 0.1.0 or later"` for each of the eleven.

## Landing notes

Built 2026-12-19 on `wasiverse-build`.

- **The check, seen failing first.** `tests_wasiverse/test_release_workflow.py::test_npm_takes_the_release_with_no_stored_token` takes the place of `test_the_npm_token_lives_in_the_publish_step_alone`, which held the token to one step. It is a change to the judge, and this is its reason. Seen failing on `NPM_TOKEN` in the file before the job was changed.
- **Gates.** Three release check files with the linters required: 113 passed, 2 skipped. `actionlint` on `release.yml`: clean. `uv run pytest tests/lint`: 14 passed.
- **The review's findings.** 1 (Medium, the Node step and guards had run on no runner): fixed by `rehearse-npm-publisher` and its check, `::test_a_run_with_no_tag_sets_up_the_npm_publisher_as_the_publish_job_does`, and Design now says what a re-run can and cannot recover. 2: the `NPM_CONFIG_USERCONFIG` guard. 3: the job names no secret, asserted. 4 and 5: 233's and 231's lines now point here.
- **The second reading's two Lows, answered in writing.** 6 (a `continue-on-error` on the rehearsal job would pass its check) and 7 (on the tag itself a red rehearsal stops no publishing job, whose own guards stop it instead) are left for the change that follows 0.1.0: the rehearsal job is read green on the dry run before the tag, by eye, and the line that would hide a failure is not in the file.
- **Not tried.** The exchange itself, which needs the registry and a tag (criterion 6). The rehearsal job is no longer untried: it was green in runs 50513477504 and 50515046958 and printed `node v24.24.0, npm 11.21.3` (criterion 4 met).
- **The owner's steps, 2026-12-19.** Placeholders: all eleven names read back from the registry by `npm view`. Trust: `2-trust.sh` ended with `trusted` for all eleven (the owner's terminal); the two ids it printed are `94ba72e8-68a6-4392-843a-085585ef0558` (`wasiverse`) and `9f57ee14-2a1b-485c-a47e-8321910e3a2b` (`@wasiverse/native-linux-x86_64`). npm recorded the permissions as `publish, stage publish`, though the command asked for publish. Made at about 11:40 EST, so the first publish is due by 2026-12-21, 11:40 EST (Decision 5).
- **Review.** `../reviews/250-npm-takes-the-release-with-no-stored-token-build-2026-12-19.md`.
