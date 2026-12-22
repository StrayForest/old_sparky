# Measure origin traffic around a supported-load run

- Status: Active operator how-to
- Owner: Production operator
- Last reviewed: 2026-12-22

Follow the [external load procedure](operations-runbook.md#live-production-external-load)
and [evidence safeguards](performance-external-load-safety.md) for source
bindings, readiness, authorized load and exact fixture cleanup.
Use the [read-only analyzer](../tools/platform_origin_traffic.py) on the VPS
for one approved external run at a time. The disposable tournament workflow
cannot supply origin evidence. Keep client SLOs, HTTPS site totals and
interface traffic separate. The analyzer has no acceptance authority.

1. Confirm the active app, previous release and host-tools generations from
   deployment receipts and pinned sources. After automatic deployment
   and before each dispatch, run the installed FULL readiness collector and
   receipt checks in the [performance procedure](../performance/README.md).
   Supply `--expected-toolset-version production-host-tools-v5` for the
   current v5 pin. The older v4 example applies only to its matching pin.
   Require a fresh ready receipt, matching verifier and active app, exact
   previous/current bindings and closed cleanup for any prior fixture.
   Stop if the release changes, another load overlaps or the clocks cannot
   be verified as synchronized within the one-second guard.
2. Optionally start a private capture in a dedicated foreground VPS shell
   with existing read access. Stop on denied access. Leave permissions
   and services unchanged. Allow at least 60 seconds before dispatch and
   after fixture finalization for the usual 30-second profiles. Extend
   both margins for longer waves. Press Ctrl+C after the final margin to
   finish early. The sampler exits automatically after two hours.

```bash
set -euo pipefail
umask 077
traffic_dir="$(mktemp -d)"
trap 'rm -f -- "$traffic_dir/interface.json" && rmdir -- "$traffic_dir"' EXIT
tool="$(readlink -f /opt/oldsparky/platform/current/tools/platform_origin_traffic.py)"
test -f "$tool"
/usr/bin/python3.12 -I -B "$tool" sample --seconds 7200 > "$traffic_dir/interface.json"
```

3. In a separate interactive operator terminal dispatch exactly one of
   `ready-vote-slo-v2` and `read-mix-human-v2`. Supply the control account
   through the hidden terminal prompt. Never expose it in arguments or logs.

```bash
set -euo pipefail
profile='<approved-profile-id>'
python3 - "$profile" <<'PY' | gh api --method POST \
  repos/StrayForest/old_sparky/actions/workflows/platform-production-external-load.yml/dispatches \
  --input -
import getpass
import json
import sys
import warnings

if sys.argv[1] not in {"ready-vote-slo-v2", "read-mix-human-v2"}:
    raise SystemExit("Select the approved profile")
warnings.simplefilter("error", getpass.GetPassWarning)
json.dump({"ref": "dev", "inputs": {
    "confirmation": "RUN-PRODUCTION-EXTERNAL-LOAD",
    "control_email": getpass.getpass("Control account email: "),
    "profile_id": sys.argv[1],
}}, sys.stdout, separators=(",", ":"))
sys.stdout.write("\n")
PY
```

Confirm the unique run ID, attempt and runner commit and the workflow's
binding to the active app. Record the setup job's `started_at` and
successful finalizer's `completed_at` in UTC.

```bash
repo=StrayForest/old_sparky
run_id='<verified-run-id>'
attempt='<verified-attempt>'
gh api "repos/$repo/actions/runs/$run_id/attempts/$attempt" \
  --jq '[.id,.run_attempt,.path,.head_sha,.status,.conclusion]'
gh api "repos/$repo/actions/runs/$run_id/attempts/$attempt/jobs?per_page=100" \
  --jq '.jobs[] | select(.name == "Prepare external fixture with ephemeral SSH" or .name == "Signal fixture completion and collect origin evidence") | [.name,.started_at,.completed_at,.conclusion]'
```

4. Verify the exact `platform-production-external-load-<run-id>-<attempt>`
   artifact identity, size and digest before opening its private ZIP.
   Require the cleanup summary to confirm control account preservation.
   In sanitized `external-load.json`, verify the profile ID and digest,
   `run_window_status=complete`, `phase_windows_status=complete`, full
   timing populations and zero dropped
   work. Use the first phase's UTC `started_at` and `finished_at`. Reject
   extra, missing or unordered windows. Keep the workflow's acceptance
   result and record synthetic attempts, errors, retries and latency from
   the corresponding client phase separately.

| Supported profile | Ordered public phase windows | Measured client phase |
| --- | --- | --- |
| `ready-vote-slo-v2` | `write_burst`, `write_burst` | `phases.primary` with its raw HTTP and logical summaries. Exclude duplicate votes and follow-up state reads. |
| `read-mix-human-v2` | `read_mix_c128` | `phases.read_mix` |

5. On the VPS wait at least six seconds beyond the final window for the
   Nginx flush. Use UTC values ending in `Z` or `+00:00`. Without a sampler,
   set `tool` as above and omit `--network` and its input redirection.

```bash
/usr/bin/python3.12 -I -B "$tool" compare \
  --setup-start '<setup-job-start-UTC>' --phase-start '<first-phase-start-UTC>' \
  --phase-end '<first-phase-finish-UTC>' --cleanup-end '<finalizer-finish-UTC>' \
  --network < "$traffic_dir/interface.json"
```

The half-open windows have equal duration. The analyzer drops partial
seconds and one more second at each measured edge. Background windows end
before setup and start after cleanup with the same guard. HTTPS totals
include every logged `old-sparky.com` completion in those seconds, including
non-test traffic. Response-body bytes exclude headers and ingress. The
nearest-rank request time percentiles include errors. 429 and 499 are
subsets of 4xx. Interface deltas cover all traffic on the unique IPv4
default interface, including SSH. Rates use monotonic elapsed time, with
samples within 100 ms of UTC ticks. Cloudflare cache hits may never reach
the origin. Never subtract synthetic attempts to infer visitor traffic.

Unavailable evidence earns no measurement credit. Check coverage on both
sides, clock stability and sample continuity. The reader needs matching
site rows bracketing the comparison in the active file or up to seven
rotations modified since the first window. Sparse traffic can leave such
evidence unavailable. Bracketing cannot prove continuous logging. Treat
known gaps as unknown. The reader stops at 192 MiB of physical or decoded
input, 300,000 records, 16 KiB per line or 60 seconds. Keep only numeric
summaries. Never print raw logs or export the capture.
On success or failure of the sampler, workflow or comparison, stop any
remaining sampler with Ctrl+C and exit the dedicated shell. Its exit trap
removes only the private sample and empty directory. If interrupted before
fixture cleanup use the [exact retained-load abort and cleanup procedure](retained-load-and-web-verification.md)
before another dispatch.
