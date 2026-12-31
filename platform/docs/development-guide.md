# Platform development guide

- Status: Active how-to
- Owner: Platform maintainers
- Last reviewed: 2026-12-16

## Scope boundary

All application work belongs under `platform/`. The platform uses `platformdb`, schema `platform`. Preserve unrelated dirty files and never commit `.env*`, credentials, cookies or private reports.

Primary owners:

- `apps/platform_web`: Next.js App Router UI;
- `apps/platform_api`: FastAPI HTTP contracts and adapters;
- `python_packages/platform_domain`: workflow/domain rules;
- `python_packages/platform_infra`: persistence, security and infrastructure;
- `alembic`: expand/contract migrations;
- `tools` and `deploy`: release and runtime operations.

## Read only what the task needs

1. Read [`CURRENT.md`](CURRENT.md).
2. Use [`README.md`](README.md) to choose the one or two owner documents relevant to the change.
3. Search headings or read bounded ranges in long audits/runbooks; do not load the entire documentation tree by default.

## Task copies and temporary output

Use the supplied or primary checkout first. Create a linked worktree only for
an actual isolation need, and close only that exact task-owned worktree after
its work, review and gates finish. From `platform/`, preview its closeout with
the exact path, branch and completed HEAD. Run the command from the primary
checkout, outside the target worktree; the active-process check refuses a
closeout started inside the tree being removed. Use only a reviewed helper
already present in that primary checkout; do not import the tool from the
target worktree as root. If no trusted helper is available there, retain the
worktree and report its exact path, branch and HEAD for owner closeout after
the helper is integrated:

```bash
python3 -m tools.platform_task_worktree_closeout \
  --path /absolute/path/to/worktree \
  --branch exact-task-branch \
  --head <exact-40-or-64-digit-sha>
```

Review the preview, then repeat the exact command with `--apply` to remove the
worktree. The helper verifies the matching live `origin` ref and preserves the
local branch. If it refuses, retain the worktree and report its exact path and
reason; do not use force, broad cleanup or `git worktree prune`. Use
`platform_task_scratch.py` for ephemeral task-owned build, browser, test or
temporary source-copy output. Keep durable reports and evidence at their
existing owner paths. Follow native documented workflows for database,
production, privileged or cross-UID work and their required evidence.

For an integrated private task clone and its internal worktrees, follow
the [exact clone closeout](agent-token-efficiency.md#close-a-private-task-clone)
from the trusted primary. The private root and unrelated siblings remain
with their owners.

For every local Playwright launch, including a one-off diagnostic, provision
a fresh browser cache with `tools/platform_web_hermetic_browsers.py` in
task scratch and set `PLAYWRIGHT_BROWSERS_PATH` to that directory. Follow
the [web test procedure](test-suite-governance.md#web-hermetic-ownership).
Never point a local browser, dependency check or executable override at a
production release, LiveQA payload, provider or shared runtime, even through
a symlink. Playwright can write `DEPENDENCIES_VALIDATED` during launch.
If the isolated cache is unavailable, stop and report `LOCAL GATE BLOCKED`.

## Bootstrap and local run

```bash
cd /root/old_sparky
platform/tools/platform_bootstrap.sh
cd platform
tools/platform_run_alembic.sh upgrade head
```

Review the ignored `platform/.env.platform` before starting anything. Local tests must use environment `test`, database `platformdb_test`, Redis DB 15 and local object storage. The guarded runner rejects production resources.

Start services in separate terminals:

```bash
cd /root/old_sparky/platform
./tools/platform_run_api.sh
./tools/platform_run_worker.sh
./tools/platform_run_web.sh
```

All Node commands go through `tools/platform_node.sh` or `tools/platform_web_npm.sh`; the supported runtime is Node 26.

### Python dependency ownership

Developer bootstrap and editable iteration use `requirements-platform.txt`;
the direct lint/security pins live in `requirements-quality.txt`. CI uses the
generated, hash-locked [`requirements-ci.lock.txt`](../requirements-ci.lock.txt)
for every non-editable Python contour through
[`tools/platform_install_ci_python.sh`](../tools/platform_install_ci_python.sh).
That wrapper is scoped to the Python 3.12 Linux x86_64 GitHub runner, creates a
fresh virtualenv, installs with `--require-hashes --only-binary=:all:`, and
fails closed when the lock or runner contract is unavailable. Its pip command
crosses [`tools/platform_ci_pip_env.sh`](../tools/platform_ci_pip_env.sh),
which drops ambient pip configuration, indexes, certificates and proxy
variables. Do not replace it with a direct `pip install` or an unhashed
fallback in the security workflow.

The release artifact keeps a separate owner lock:
`requirements-platform.lock.txt` is the runtime/release wheelhouse contract;
`requirements-ci.lock.txt` is the aggregate non-editable CI contract and adds
quality/security tooling. They must not be silently substituted for one
another.

The developer bootstrap venv contains runtime dependencies, not the full local
test/quality/security set. After bootstrap, install the exact locked test set
into a separate fresh venv and use that interpreter for registry gates:

```bash
cd /root/old_sparky/platform
PLATFORM_CI_VENV_DIR=.cache/platform-ci-venv tools/platform_install_ci_python.sh
PLATFORM_CI_VENV_DIR=.cache/platform-ci-venv \
  .cache/platform-ci-venv/bin/python tools/platform_verify.py impact \
  --changed-path platform/apps/platform_api/app/main.py
```

The installer requires Python 3.12 on Linux x86_64 and refuses to reuse an
existing target venv. It does not replace the app/runtime `.venv_platform`.
On a checkout sharing a production filesystem, do not create duplicate CI
venvs or run heavy local suites; hosted CI is authoritative. See the
[test-suite resource policy](test-suite-governance.md)
before any focused local check.

For the DB-free CPU/SSR contract smoke, use the `performance-contract` contour
and only these focused selectors. Run it outside measured workload windows.
The contour is cataloged without PostgreSQL or Redis requirements; do not
substitute the `backend` aggregate or an integration contour, which performs
resource readiness checks. Reuse the locked test venv at
`.cache/platform-ci-venv`; do not install test dependencies into or replace the
app/runtime `.venv_platform`, or create a second test venv.

Use a private temporary env file containing only synthetic test settings. The
explicit `PLATFORM_ENV_FILE` prevents settings from falling back to
`.env.platform`, and `env -i` prevents inherited credentials from reaching
the verifier or tests. The loopback URLs use port 1 and this contour does not
open database or Redis connections.

```bash
# Run from the active task checkout root.
python3 platform/tools/platform_task_scratch.py -- bash -c '
  set -euo pipefail
  cd platform
  if [[ ! -e .cache/platform-ci-venv && ! -L .cache/platform-ci-venv ]]; then
    tools/platform_run_quiet.sh "locked Python 3.12 test venv install" -- \
      env -i PATH=/usr/bin:/bin LANG=C LC_ALL=C \
      PLATFORM_CI_PYTHON=/usr/bin/python3 \
      PLATFORM_CI_VENV_DIR=.cache/platform-ci-venv \
      tools/platform_install_ci_python.sh
  fi

  umask 077
  testenv_file="$TASK_OUTPUT_DIR/platform.env"
  test_db_url="postgresql+asyncpg://127.0.0.1:1/platformdb_test"
  test_redis_url="redis://127.0.0.1:1/15"
  printf "%s\\n" \
    "PLATFORM_ENVIRONMENT=test" \
    "PLATFORM_DB_SCHEMA=platform" \
    "PLATFORM_DATABASE_URL=${test_db_url}" \
    "PLATFORM_REDIS_URL=${test_redis_url}" > "$testenv_file"
  chmod 600 "$testenv_file"

  tools/platform_run_quiet.sh "CPU worker and SSR projection focused tests" -- \
    env -i PATH=/usr/bin:/bin LANG=C LC_ALL=C PYTHONDONTWRITEBYTECODE=1 \
    PLATFORM_ENV_FILE="$testenv_file" \
    PLATFORM_ENVIRONMENT=test \
    PLATFORM_DB_SCHEMA=platform \
    "PLATFORM_DATABASE_URL=${test_db_url}" \
    "PLATFORM_REDIS_URL=${test_redis_url}" \
    .cache/platform-ci-venv/bin/python tools/platform_verify.py performance-contract \
    --focused \
    tests.test_platform_cpu_profile.ReadyVoteCpuProfilerTests.test_cpu_worker_entrypoint_starts_in_cleared_environment \
    tests.test_platform_cpu_profile.ReadyVoteCpuProfilerTests.test_ssr_request_correlation_projection_retains_only_closed_aggregates
'
```

The scratch helper removes the task-owned env file on success or failure. The
safe-env parser rejects an empty file, so keep only the four synthetic
assignments shown.

For a DB-free auto-assignment comparison, run this from the repository root
at both the base and candidate SHAs on the same machine with the same locked
Python environment and generated fixtures. Record each SHA with its JSON.

```bash
python3 platform/tools/platform_task_scratch.py -- bash -c '
  cd platform &&
  env -i PATH=/usr/bin:/bin LANG=C LC_ALL=C \
    .cache/platform-ci-venv/bin/python -B -m tools.platform_auto_assignment_benchmark \
    --teams 2 4 8 16 --warmup 1 --iterations 3 --skip-memory --json
'
```

In a quiet, isolated environment, repeat with `--teams 64` for 448 roster
slots (64 captains and 384 ready players). A 500-player comparison requires
a separate fixture with 52 additional ready players.

Stop on any golden snapshot mismatch. Keep the fixture and expected digests
fixed. For ranking or tie-breaking changes, also compare the complete
`dataclasses.asdict(run)` from `AutoAssignmentEngine.solve` on identical
ordered inputs, including ties. Compare `cpu_median_ms` and `wall_median_ms`
separately by team count. Both include snapshot hashing and exclude queue
waits, database work and HTTP latency.

The generator bootstraps its exact hash-locked pip-tools environment from
[`requirements-ci-locker.lock.txt`](../requirements-ci-locker.lock.txt), so it
does not depend on an ambient `pip-compile`. Its default mode is a freshness
check that reuses all existing locked versions and must remain byte-stable.
An explicit `--update` resolves the complete dependency graph. For a reviewed
single-package refresh, `--upgrade-package NAME==VERSION` constrains every
other existing lock entry and fails if any unrelated pin or package changes.
Review the generated lock and rerun the security audit before accepting either
update. The metadata file records the complete nested input closure, lock
digests and toolchain versions.

To verify the current CI lock, run the generator on the same Python 3.12 Linux
x86_64 contract:

```bash
cd /root/old_sparky/platform
tools/platform_generate_ci_lock.sh
```

To intentionally refresh versions, use the separately reviewed update mode:

```bash
tools/platform_generate_ci_lock.sh --update
git diff -- \
  requirements-ci.in requirements-platform.txt requirements-quality.txt \
  requirements-ci-locker.lock.txt requirements-ci.lock.txt \
  requirements-ci.lock.meta.json
```

To refresh only one package while preserving every other locked pin, use the
exact package and version explicitly:

```bash
tools/platform_generate_ci_lock.sh --upgrade-package dnspython==2.9.2
```

Review the nested runtime and quality inputs together with the locked
pip-tools toolchain, generated CI lock and metadata; the existing CI lock is
the default freshness owner. `requirements-platform.lock.txt` remains the
separate release/runtime wheelhouse owner and is not silently regenerated by
this command.

The generator obtains compatible wheels from canonical PyPI through an
isolated, sanitized pip process, hashes them through the locked pip-tools
version, and writes a deterministic one-line-per-package lock. A default-mode
change is a blocked freshness failure, not an implicit upgrade. The ordinary
local bootstrap remains intentionally unhashed for developer convenience; it
is not the CI or release reproducibility contract.

## Change workflow

1. Read `CURRENT.md` and identify the owner layer/document.
2. Map every user-visible requirement to its owning surface and acceptance
   evidence. Define behavior, permissions, data impact, rollback and focused
   tests.
3. Keep routes thin; place workflow rules in domain/services and persistence in models/repositories.
4. For schema work, use an expand migration compatible with the previous release. Never edit an applied migration. The historical `20260901_0051` catalog migration is retried through `tools/platform_tournament_list_read_model_recovery.py` before the exact production `upgrade head` command; revision `20260913_0053` validates and repairs databases that already recorded 0051/0052.
5. Add regression coverage before broad gates. For async UI mutations, cover duplicate-submit, stale-response and editable-draft races when applicable; permission-sensitive UI must consume backend capabilities rather than infer access from visibility or presentation state.
6. Remove replaced imports, CSS, mocks, routes and stale documentation.
7. Push the coherent reviewed package and use GitHub Actions as the release verification authority. Local checks may help diagnose a failure but are not the normal production gate.
8. `Platform security and build` always runs its fail-closed classifier. A strict `platform/docs/**` change runs only `docs` and `verification-contract`; an out-of-scope change runs the contract check; unknown/global/dependency/config/migration/workflow/registry changes use all deterministic gates. Trusted candidate-packaging-only and recovery-bootstrap-only changes also use all deterministic gates but set `deployable=false`; neither incremental manifest grants release authority by itself. AUTO authenticates the full active-baseline-to-target range and can continue a cumulative deployable app route. Pure candidate-packaging or recovery-bootstrap ranges are no-ops.
9. For production-bound work merged or pushed to `dev`, wait for the exact-SHA `Platform security and build` push run. `Platform production auto-deploy` downloads and validates that exact classifier artifact. Deployable full routes proceed through ordinary deployment; candidate-packaging and recovery-bootstrap incremental routes enter authenticated baseline reconciliation, require the source-bound backup and reclassify the complete baseline-to-target range before allowing an app release. Strict docs-only reconciliation is the sole no-backup exception; other valid CI-only routes follow their documented no-op behavior.
10. Follow the deployment runbook and the [release state machine](release-state-machine.md) through live validation. Do not manually dispatch production for the normal `dev` path and do not call the low-level release installer directly.
11. Commit each coherent verified change/package and push it to the matching GitHub branch before handoff unless explicitly requested otherwise.

The test-group ownership and runner contract is maintained in
[`test-suite-governance.md`](test-suite-governance.md). Local and CI
verification use the stable gate IDs exposed by
`tools/platform_verify.py`; specialized runners are implementation details.
Do not use grep exclusions to define test ownership.

### CI route and fallback contract

The classifier's known routes are distinct from its fail-closed fallback. With
complete repository state, a recognized event, a non-empty normalized file
list and a valid target SHA, a known platform/workflow path is exactly
`class=full`, `fallback=false`; a strict `platform/docs/**` path is `docs-only` with
`fallback=false`, and an out-of-scope path is `out-of-scope` with
`fallback=false`. Candidate-packaging-only paths remain `class=full` with
`fallback=false` and all full gates, but set `deployable=false` for both PR and
trusted push events. Their incremental artifact is non-authorizing; AUTO may
reclassify the authenticated full baseline-to-target range and release only
when that cumulative route is itself deployable. Recovery-bootstrap-only
paths have the same non-deployable incremental authority, but require backup
before cumulative reconciliation. Application/runtime/migration/release paths are
deployable only when they are the current `push` to `dev` and pass the exact
release guard.

Unknown or global paths, malformed paths or provenance, shallow/unavailable
repository state, an unknown event and every `merge_group` event are
`class=full` with `fallback=true` and `deployable=false`. They run the full
deterministic suite but can never authorize deployment. The classifier and
manifest schema are maintained in the [canonical classifier source](../tools/platform_ci_classifier.py);
the [security workflow](../../.github/workflows/platform-security.yml)
and both release consumers validate the exact manifest before side effects.
New role/skill/config and nested `AGENTS.md` paths use the full, non-deployable
guidance route when changed alone or with platform docs. In a mixed app change,
only the classifier's previously published exact guidance allowlist is stripped
as a companion; newly introduced guidance paths force full fail-closed CI and
`deployable=false`. Runtime-sensitive files retain their route. The generated
`platform/docs/agent-routing.json` is ordinary documentation, so an app change
plus this index keeps the normal app route.

The orchestrator control-plane family is a separate closed candidate route for
cumulative baseline reconciliation. It requires at least one of the seven
published `.codex` role/config files and at least one exact orchestrator
tooling/test path: `platform/tools/platform_docs_check.py`,
`platform/tools/platform_verify.py`, the three `platform/tools/platform_orchestrator*.py`
modules, their three matching tests, or
`platform/tests/test_platform_verification_contract.py`. The exact paths are
listed in `ORCHESTRATOR_CONTROL_PLANE_GUIDANCE_FILES` and
`ORCHESTRATOR_CONTROL_PLANE_TOOL_FILES` in the
[classifier source](../tools/platform_ci_classifier.py). The family may
include existing candidate-packaging paths, root `AGENTS.md` and
`platform/docs/**`. It remains full-CI, non-deployable, non-fallback and
non-runtime-sensitive, so AUTO can verify a cumulative no-op. It does not add
paths to `CANDIDATE_PACKAGING_FILES` or trigger native artifact packaging. Any
application/runtime path, new role or skill, unknown helper, or other unlisted
path leaves this family and uses full fail-closed CI with `deployable=false`.
A single known role keeps the existing project-guidance route. See the
[agent orchestration procedure](agent-orchestration.md) for role and queue
handling.

## Commit and push safety

From the repository root:

```bash
git status --short
git diff --check
git fetch origin
git branch -vv
```

Stage only intended files, commit with a scoped message, then push without rewriting history:

```bash
git push origin HEAD:$(git branch --show-current)
```

After push:

```bash
git fetch origin
git rev-parse HEAD
git rev-parse origin/$(git branch --show-current)
git status --short
```

The two revisions must match. Never automatically use `--force` or `--force-with-lease`. If push is rejected as non-fast-forward, inspect and reconcile both histories before publishing.

A local-only commit is not a completed GitHub handoff.

## Verification commands

GitHub Actions owns the release gate. For local feedback, inspect the impact
plan and run focused checks when they provide distinct evidence for changed
inputs or a failure diagnosis. Keep local checks isolated from production
resources. For a production-bound candidate, do not run the full local `ci`
suite merely to repeat the exact-SHA `Platform security and build` suite that
must run before deployment. For example:

```bash
cd /root/old_sparky/platform
.cache/platform-ci-venv/bin/python tools/platform_verify.py impact \
  --changed-path platform/apps/platform_api/app/main.py
.cache/platform-ci-venv/bin/python tools/platform_verify.py backend-unit \
  --focused tests.test_platform_domain
.cache/platform-ci-venv/bin/python tools/platform_verify.py backend
```

Replace the example impact path and focused selector with the changed files
and tests for the current work. `backend-unit --focused` is DB-free, while
`backend` requires its DB, Redis and privileged prerequisites. Raw underlying
commands are reserved for debugging the canonical runner or isolating a CI
failure. Run `tools/platform_verify.py ci` only when a complete local
deterministic pass is separately required; it does not run production smoke,
live QA or load testing. Do not rerun the same full suite after exact-SHA CI
has passed unless its inputs changed or the gate failed and needs repair. Its
order is `docs`, `python-quality`, `security`,
`verification-contract`, `migration`, backend database preparation, `backend`,
`web-quality` and `web-hermetic`. The first four gates need no test database;
each gate runs once and stops the aggregate on its first failure. Do not rerun a
successful gate without changed inputs or a required fresh result.

For a pull request, same-repository changes confined to `platform/apps/platform_web/`
use the web owner lane. Mixed, sensitive, unknown and fork changes use full CI;
merge queues also use full CI. Every reviewed push to `dev` runs the full exact-SHA
route before auto-deploy, regardless of the PR lane.

The DB-free backend contours need test-only settings but do not connect to
PostgreSQL or Redis. To run one after bootstrap without loading the ignored
runtime dotenv, use a private test environment file with the same loopback
resource names as CI:

```bash
# Run from the active task checkout root.
python3 platform/tools/platform_task_scratch.py -- bash -c '
set -euo pipefail
cd platform
contour=backend-unit
umask 077
test_env_file="$TASK_OUTPUT_DIR/test.env"
cat > "$test_env_file" <<EOF
PLATFORM_ENVIRONMENT=test
PLATFORM_DATABASE_URL=postgresql+asyncpg://platform_user:platform_password@127.0.0.1:5432/platformdb_test
PLATFORM_DB_SCHEMA=platform
PLATFORM_SECRET_KEY=example-local-test-secret-no-production-credentials
PLATFORM_REDIS_URL=redis://127.0.0.1:6379/15
PLATFORM_CELERY_BROKER_URL=redis://127.0.0.1:6379/13
PLATFORM_CELERY_RESULT_BACKEND=redis://127.0.0.1:6379/14
PLATFORM_OBJECT_STORAGE_BACKEND=local
EOF
chmod 600 "$test_env_file"
umask 022
test_path=/usr/bin:/bin
node_args=()
if [[ "$contour" == backend-tool-contract ]]; then
  node_bin="${PLATFORM_NODE_BIN:-/usr/local/bin/node}"
  [[ "$node_bin" == /*/node && -x "$node_bin" ]]
  PLATFORM_NODE_BIN="$node_bin" tools/platform_node.sh --version
  test_path="${node_bin%/*}:$test_path"
  node_args=("PLATFORM_NODE_BIN=$node_bin")
fi
tools/platform_run_quiet.sh "$contour" -- \
  env -i PATH="$test_path" "${node_args[@]}" LANG=C LC_ALL=C PYTHONDONTWRITEBYTECODE=1 \
  TMPDIR="$TASK_OUTPUT_DIR" HOME="$TASK_OUTPUT_DIR" \
  PLATFORM_ENV_FILE="$test_env_file" \
  .cache/platform-ci-venv/bin/python tools/platform_verify.py "$contour"
'
```

Set `contour` to `backend-tool-contract` or `performance-contract` for those
DB-free contours. The full tools contour needs Node 26.3.1 for the Draft
bundle import and maintenance Worker tests. Export `PLATFORM_NODE_BIN` to
the absolute path of a supported local `node` binary if it differs from
the default. Keep its directory on `PATH` for Draft. The hosted DB-free
job exports the absolute `setup-node` selection as `PLATFORM_NODE_BIN`
before the tool contour so the test wrapper cannot default to `/usr/bin/node`.
Use a checkout created with `umask 022` inside its private directory so
tracked source modes match Git's `0644` and `0755`. Restore that umask
before the test runner creates its fixtures. The scratch helper removes
the private test env file on success or failure. `PLATFORM_ENV_FILE`
selects the same dotenv for the wrapper and application settings; an explicit
missing path disables dotenv loading, and an unset value keeps the default
`platform/.env.platform`. Use `platform_prepare_test_runtime.py --apply` and
the migration gate only when preparing the disposable database for
`backend-integration` or the full `backend` aggregate.

### Bootstrap a disposable integration target

Only when provisioning a new local test target, create a private mode-`0600`
env file with `PLATFORM_DATABASE_URL` naming a literal loopback IP, port and
`platformdb_test`, and `PLATFORM_REDIS_URL` naming loopback DB 15. From
`platform/`, run:

```bash
PLATFORM_ENV_FILE="$test_env_file" .cache/platform-ci-venv/bin/python tools/platform_prepare_test_runtime.py --apply --env-file "$test_env_file"
PLATFORM_PYTHON_BIN=.cache/platform-ci-venv/bin/python PLATFORM_ENV_FILE="$test_env_file" tools/platform_run_alembic.sh upgrade head
```

The helper creates or rotates only the test role/database and rewrites that
env file with disposable credentials. It binds administrative commands to the
URL endpoint and checks cluster identity before writes. Do not use it to
restore roles after a test-runner teardown; that teardown preserves the
Alembic marker, so `upgrade head` cannot recreate truncated data.

### Restore disposable backend integration database

After an integration runner truncates platform tables, its public Alembic
marker remains, so `upgrade head` alone will not restore the initial roles.
Using the already-validated private env file for the disposable target, reset
the migration fixture and restore the current schema:

```bash
PLATFORM_ENV_FILE="$test_env_file" .cache/platform-ci-venv/bin/python tools/platform_verify.py migration
PLATFORM_PYTHON_BIN=.cache/platform-ci-venv/bin/python PLATFORM_ENV_FILE="$test_env_file" tools/platform_run_alembic.sh upgrade head
PLATFORM_ENV_FILE="$test_env_file" .cache/platform-ci-venv/bin/python tools/platform_verify.py backend-integration
```

Both gates validate the exact disposable target. Keep the env file outside the
repository and remove it after local verification. Never substitute
`platformdb` or shared data. A refused target or failed recovery leaves the
DB-backed gate blocked; do not fall back to direct Alembic or psql commands.

### Release pre-push publication

The root-owned pre-push installation protects release-sensitive publication;
it checks the installed file manifest, exact candidate and base, Git
configuration, and a bounded read-only compatibility probe against production.
It does not import or execute candidate files and does not run tests. Install it
once from a clean checkout at the reviewed source SHA. The installer refuses an
existing hook or `core.hooksPath`; replace an installation only after reviewing
the new source and use `--replace-installed`.

```bash
repo_root="$(git rev-parse --show-toplevel)"
candidate_sha="$(git rev-parse HEAD)"
sudo -n /usr/bin/python3.12 -I -B "$repo_root/platform/tools/platform_release_test_pre_push_install.py" \
  --repo-root "$repo_root" --candidate-sha "$candidate_sha"
common_dir="$(git rev-parse --path-format=absolute --git-common-dir)"
```

For a release-sensitive push to `dev`, set the base to the authoritative old
remote tip immediately before publication. The command creates a root-owned,
short-lived single-use ticket bound to repository, branch, candidate, base and
ref, then performs one non-force push. Git's pre-push hook checks the ticket
against the remote's actual old SHA, verifies fast-forward ancestry and source
binding, then runs the installed read-only compatibility probe. A moved ref,
stale base, dirty or mismatched candidate, invalid ticket, or failed probe
blocks publication; review the new state and start again rather than retrying
with the old tuple.

```bash
expected_base_sha="$(git ls-remote origin refs/heads/dev | awk 'NR == 1 {print $1}')"
sudo -n /usr/bin/python3.12 -I -B \
  "$common_dir/oldsparky-release-prepush/platform_release_test_pre_push_guard.py" \
  --repo-root "$repo_root" --candidate-sha "$candidate_sha" \
  --expected-base-sha "$expected_base_sha" --remote-ref refs/heads/dev --publish
```

For a release-sensitive topic branch, refresh `origin/dev`, use its exact SHA
as `--expected-base-sha`, and set `--remote-ref` to the intended branch. The
candidate must contain that exact `dev` base:

```bash
git fetch --no-tags origin refs/heads/dev:refs/remotes/origin/dev
expected_base_sha="$(git rev-parse refs/remotes/origin/dev)"
remote_ref="refs/heads/<branch>"
sudo -n /usr/bin/python3.12 -I -B \
  "$common_dir/oldsparky-release-prepush/platform_release_test_pre_push_guard.py" \
  --repo-root "$repo_root" --candidate-sha "$candidate_sha" \
  --expected-base-sha "$expected_base_sha" --remote-ref "$remote_ref" --publish
```

Unrelated topic pushes are not gated. Direct `git push` of release-sensitive
changes is refused without the single-use publication ticket; ordinary
non-release pushes remain available.
The hook and pre-merge checker make bounded read-only GitHub/production
compatibility reads; they do not write GitHub state or attest CI.

The exact-SHA `Platform security and build` workflow is the complete test suite
authority for production-bound source and the result consumed by AUTO. Require
it once for the exact target. Do not duplicate the full suite locally or rerun
an already successful exact-SHA gate without changed input or a failed gate
that needs repair. Run focused local checks only for a distinct debugging need.
See the [deployment runbook](deployment-runbook.md) for the read-only PR check
and the automatic deployment chain.

For a production-bound `dev` change, final verification is the GitHub chain for the same tested execution SHA:

1. `Platform security and build` succeeds and publishes `platform-security-build=success` plus a classifier artifact whose `target_sha` matches the tested execution SHA; the exact `TESTED_SHA` and pull-request source-head boundary are defined in [test-suite governance](test-suite-governance.md).
2. `Platform production auto-deploy` accepts that SHA and validates its exact route. Docs-only and out-of-scope routes are no-ops. Candidate-packaging and recovery-bootstrap incremental routes use authenticated baseline reconciliation with source-bound backup: pure family ranges are no-ops, while a deployable cumulative app range proceeds through the normal release gates.
3. `Platform production deploy` succeeds, including immutable-artifact validation and live smoke.

Manual `Platform production deploy` remains an operator fallback/read-only preflight tool, not the routine continuation of a successful `dev` push.

## Data and test safety

- Never point local tests at `platformdb`, Redis DB 0 or production object storage.
- Do not create production fixtures without an explicit owner and cleanup path.
- Do not run destructive cleanup, load tests or a production restore without explicit approval and a fresh verified backup.
- Rollback switches code and does not automatically downgrade Alembic.
