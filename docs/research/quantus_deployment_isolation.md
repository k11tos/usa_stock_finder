# Deployment isolation proposal for Quantus research

## Current behavior

Reviewed GitHub `main` at `70d578747d8163d2ec0e0c9de540939a896ae20f`. The existing Expansion Stage C, quarterly live integration and legacy portfolio-simulation branch tips are ancestors of this main revision and add no unmerged commits. The relevant backtest and Expansion replay sources and the two workflow files match the local baseline.

- [Docker Build & Push](../../.github/workflows/docker-build-push.yml) runs for every push to `main` and supports manual dispatch. Main builds and publishes the AMD64/ARM64 image with `latest` and other tags, cleans older untagged versions and stages the immutable digest on the Pi. Pi staging pulls and inspects the image. Container replacement and execution are operator steps described in the [rollout guide](../production_rollout.md). Manual runs on another branch still publish branch tags.
- [PR Check](../../.github/workflows/pr-check.yml) runs automatically for pull requests against `main`. Its jobs are `syntax-and-tests`, `lint` and `docker-build`. The latter builds both architectures with `push: false`. The workflow also supports manual dispatch. The actual rulesets, required job names and branch protections require repository settings access. Workflow definitions alone cannot establish them.
- Published builds use context `.` and the [Dockerfile](../../Dockerfile) ends with `COPY . /py_app`. The current [.dockerignore](../../.dockerignore) excludes Git metadata, workflows and certain operational outputs, including `portfolio/*` and `data/`. It includes the new Python, tests, fixtures and research docs in the build context. [.gitignore](../../.gitignore) controls Git tracking independently. An accidental main push that only adds these research files still changes the published image contents.

Use a same-repository research integration branch created at the reviewed main SHA and a separate Stage A head. Leave the PR in draft while the branch's review and CI limits are assessed. The main-target PR workflow does not automatically run on the research draft. Record local checks and obtain authorized review before promoting the work. Keep the existing rules and required checks in place.

## Proposed separately reviewed guard

Keep the deployment workflow's event triggers and the PR Check workflow at workflow scope. Add a read-only classifier job to the deployment workflow. Keep classification independent of credentials used to push images or stage the Pi. The job would emit `skip_deployment=true` only under all of these conditions.

1. The event is a normal, non-forced `push` updating `refs/heads/main`. The before and after refs are nonzero, resolve to commits and the before commit is an ancestor of after. Fetch sufficient history and validate both ends.
2. Enumerate the changed paths across the whole push using a NUL-delimited Git diff of the before/after trees, with rename detection disabled so both endpoints count. Include deletions and type/mode changes. Also check each introduced commit against its parent trees so a live change followed by a revert in the same push still takes the deployment path. Bound classifier work and treat incomplete history or an oversized diff as ambiguous.
3. Require at least one changed path. Every changed path must match an explicitly reviewed research-only file or narrow synthetic fixture prefix. Start with the two Stage A Python files, the two research Markdown files and the exact files in the synthetic example directory. Reject symlink, submodule and unexpected mode changes from the skip case. Keep `.github/`, Dockerfile, ignores, requirements, shared code, config and unexpected paths outside the allowlist. Check live imports, tests and startup alongside any allowlist expansion. Files in the current Docker context will still be packaged the next time a normal image builds.

Gate all package mutation and Pi paths on the classifier outcome, including registry cleanup and staging notifications. Preserve the normal build/publish/pull chain for changes outside the allowlist, manual dispatch, and unknown or failed classification. With a job-level condition, use an explicit status check that handles failed or skipped classifier output and honors cancellation. A stable named job should report the decision on skipped deployments. Keep push workflow names and PR job names stable until the actual rulesets are checked. Top-level paths filters can leave a required check pending when the workflow never starts. If a deployment job is required, verify the exact skipped/success behavior on a sandbox branch and approve any needed stable-check migration before rollout.

## Proposed decision tests

| Input | Expected behavior |
| --- | --- |
| Single or multi-commit push with allowlisted regular files only | Skip publishing, cleanup, Pi stage and staging notifications. Emit decision. |
| All endpoints of a research-only rename or deletion allowlisted | Skip. |
| Mixed research and live/config/dependency changes, or unknown paths | Run existing deployment chain. |
| Rename across an allowlist boundary, merge with an affected live path, live file modified then reverted | Run existing deployment chain. |
| Changes to guard, Dockerfile, ignores, shared imports or workflows | Run existing deployment chain. |
| Forced push, zero or missing commits, incomplete history/diff, unsupported file mode or empty effective change | Run existing deployment chain. |
| Manual dispatch on main | Publish and stage digest under the existing manual semantics. |
| Manual dispatch off main | Publish branch tags with no Pi stage under existing semantics. |
| PR targeting main with only research changes | Existing required PR jobs run, including build without push. |
| Draft PR targeting research base | No automatic PR Check. Record local evidence and consult protection settings. |

Validate this matrix with local synthetic Git histories and an isolated test workflow using fake publish/stage jobs before requesting approval. The first guard PR modifies a workflow and therefore takes the normal production path when pushed to main. Schedule that as an explicit deployment-affecting change and pin the known-good image digest beforehand. If the first merge cannot safely publish or stage, defer it until an independently approved isolation arrangement is available. For rollback, use the documented operator procedure with the known-good digest. A revert of the workflow on main is itself a deployment-triggering push and needs the same coordination. Keep research on its integration branch until this isolation is approved and demonstrated.
