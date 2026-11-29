# LiveQA after an app-bearing baseline-reconcile

- Status: Active operator procedure
- Owner: Production operator
- Last reviewed: 2026-11-29

Use this procedure when an app-bearing baseline-reconcile deploys successfully
but has no automatic Public QA handoff. The normal sequencer is not authorized
for this route; do not dispatch it manually. See the [CSP/live QA runbook](csp-live-qa-runbook.md)
for gate contracts and cleanup.

## Bind the target

Use the application source SHA from the successful production deployment
receipt. Dispatch only while current `dev` equals that SHA; stop if they differ.
For `provision=false`, confirm the fixed bundle is present and within its
normal freshness window. Public QA checks active source, runtime and helper,
but does not validate bundle freshness, schema or roster and does not refresh
the bundle. UserQA validates those before fixture creation.

- For a stale bundle, use [stale-bundle recovery](liveqa-stale-bundle-recovery.md)
  only when its age and exact-roster preconditions hold; otherwise use
  [exact-state recovery](csp-live-qa-runbook.md#exact-liveqa-state-recovery).
  Then provision a fresh roster using the reviewed procedure in the
  [CSP/live QA runbook](csp-live-qa-runbook.md).
- For an absent bundle, use that fresh-roster procedure after its exact-state
  checks.

Run the commands in one shell session so the same checked target is used for
both workflows:

```bash
set -euo pipefail
DEPLOYED_SOURCE_SHA='<exact application source SHA from successful deployment receipt>'
DEV_SHA_FILE="$(mktemp)"
trap 'rm -f -- "$DEV_SHA_FILE"' EXIT
gh api repos/StrayForest/old_sparky/commits/dev --jq .sha > "$DEV_SHA_FILE"
IFS= read -r EXPECTED_TARGET_SHA < "$DEV_SHA_FILE"
test "$EXPECTED_TARGET_SHA" = "$DEPLOYED_SOURCE_SHA" || { printf '%s\n' 'dev differs from deployed source; stop.' >&2; exit 1; }
gh workflow run platform-live-launch.yml --ref dev -f base_url=https://old-sparky.com -f provision=false -f marker= -f expected_target_sha="$EXPECTED_TARGET_SHA"
```

Wait for the full Public workflow to conclude successfully, then dispatch
UserQA for the same target:

```bash
gh workflow run platform-live-user-qa.yml --ref dev -f confirmation=RUN-LIVE-USER-QA -f expected_target_sha="$EXPECTED_TARGET_SHA"
```

After both workflows pass, complete [post-UserQA cleanup](liveqa-post-userqa-cleanup.md).
