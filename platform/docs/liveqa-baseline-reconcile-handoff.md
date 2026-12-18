# Historical LiveQA recovery after app-bearing baseline-reconcile

- Status: Exceptional operator procedure for legacy successful deployments
- Owner: Production operator
- Last reviewed: 2026-12-18

Current reviewed production workflows automatically start the exact postdeploy
QA sequence after every successful normal app deployment, including an
app-bearing `baseline-reconcile`, when the production job publishes its exact
actual-deployment receipt outputs. The sequence revalidates the parent run,
receipt artifact and source before running live QA. Do not manually dispatch a
second sequence when its exact authorization or child receipts already exist.

Use this procedure only to collect separate QA evidence for an older
successful app-bearing baseline reconciliation whose workflow had no automatic
handoff. Require its exact successful production run and actual-deployment
receipt in `mode=baseline-reconcile`. Do not use this route for failed or
cancelled deploys, recovery-deploy, preflight, or cumulative no-op. Those runs
do not establish a successful app deployment or a QA obligation; follow the
[deployment runbook](deployment-runbook.md) for recovery.

## Bind the target

Use the application source SHA from the successful production deployment
receipt. Confirm the exact run/attempt, successful `Deploy production` job,
receipt artifact name, artifact ID/digest, canonical receipt mode and source
SHA. Stop if current `dev` differs from the receipt source or the run already
has an authorized sequencer delivery.

Use `provision=false` only when the fixed bundle is within its normal freshness
window and trusted evidence confirms its exact live roster is present. Public
QA checks active source, runtime and helper, but does not validate bundle
freshness, schema or roster and does not refresh the bundle. UserQA validates
these before fixture creation; do not use that later check to infer the roster
was present before Public QA.

- For a stale bundle whose exact roster remains, use [stale-bundle recovery](liveqa-stale-bundle-recovery.md)
  only when its age and roster preconditions hold. For a proven absent roster
  (including after recovery) with a retained bundle, or an absent bundle, use
  the `provision=true` fresh-marker path in the [CSP/live QA runbook](csp-live-qa-runbook.md)
  after its locked exact-state checks; do not use `provision=false`. For other
  stale or uncertain states, use [exact-state recovery](csp-live-qa-runbook.md#exact-liveqa-state-recovery)
  first. The fresh-marker path verifies prior roster absence under lock,
  creates the roster and runs Public QA in the same workflow.

Run the commands in one shell session so the same checked target is used for
both workflows. The defaults below use `provision=false` and an empty marker.
If exact-state evidence proves the roster absent, set `PROVISION=true` and use
a fresh `liveqa-baseline-reconcile-<unique>` marker instead.

```bash
set -euo pipefail
DEPLOYED_SOURCE_SHA='<exact application source SHA from successful deployment receipt>'
PROVISION=false
MARKER=
DEV_SHA_FILE="$(mktemp)"
trap 'rm -f -- "$DEV_SHA_FILE"' EXIT
gh api repos/StrayForest/old_sparky/commits/dev --jq .sha > "$DEV_SHA_FILE"
IFS= read -r EXPECTED_TARGET_SHA < "$DEV_SHA_FILE"
test "$EXPECTED_TARGET_SHA" = "$DEPLOYED_SOURCE_SHA" || { printf '%s\n' 'dev differs from deployed source; stop.' >&2; exit 1; }
gh workflow run platform-live-launch.yml --ref dev -f base_url=https://old-sparky.com -f provision="$PROVISION" -f marker="$MARKER" -f expected_target_sha="$EXPECTED_TARGET_SHA"
```

Wait for the full Public workflow to conclude successfully, then dispatch
UserQA for the same target:

```bash
gh workflow run platform-live-user-qa.yml --ref dev -f confirmation=RUN-LIVE-USER-QA -f expected_target_sha="$EXPECTED_TARGET_SHA"
```

After both workflows pass, complete [post-UserQA cleanup](liveqa-post-userqa-cleanup.md).
These standalone runs do not repair the original deployment or create an
automatic sequencer receipt. Record their evidence separately and retain the
original production run's conclusion.
