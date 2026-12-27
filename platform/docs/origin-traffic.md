# Measure origin traffic around an external load run

- Status: Active operator how-to
- Owner: Production operator
- Last reviewed: 2026-12-27

Follow the [external load procedure](operations-runbook.md#live-production-external-load)
and [evidence safeguards](performance-external-load-safety.md) for source
bindings, readiness, authorized load and exact fixture cleanup.
Use the [read-only analyzer](../tools/platform_origin_traffic.py) on the VPS
for one approved external run at a time. The disposable tournament workflow
cannot supply origin evidence. Keep client SLOs, HTTPS site totals and
interface traffic separate. The analyzer has no acceptance authority.

1. Confirm the active app, previous release and host-tools generations from
   deployment receipts and pinned sources. After automatic deployment, choose
   a [quiet interval](operations-runbook.md#live-production-external-load)
   before each dispatch and run the installed FULL readiness collector and
   receipt checks in the [performance procedure](../performance/README.md).
   Supply `--expected-toolset-version production-host-tools-v5` for the
   current v5 pin.
   Require a fresh ready receipt, matching verifier and active app, exact
   previous/current bindings and closed cleanup for any prior fixture.
   Stop if the release changes, another load overlaps or the clocks cannot
   be verified as synchronized within the one-second guard.
2. Optionally start a private capture in a dedicated foreground VPS shell
   with existing read access. Stop on denied access. Leave permissions
   and services unchanged. Allow at least 60 seconds before dispatch and
   after fixture finalization for the usual 30-second profiles. Extend
   both margins to at least 10 minutes for the 500-second lifecycle join
   wave. Increase them if measured duration or job overhead requires it.
   Keep the comparison within two hours. Avoid other load, releases or
   service changes. Press Ctrl+C after the final margin to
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

For live alerts only, start at the current end of the Nginx log and count
only complete new records. Bound bytes, records and elapsed time per poll.
Never rescan a growing log during the workload. Stop the alert monitor
and mark coverage unknown on rotation, truncation, denied access, invalid
input, uncertain coverage, timer drift or an exceeded bound. Keep only
numeric counts, polling cadence and monitor cost (bytes read, CPU time
and elapsed time). Never print or export raw records. These alerts cannot
replace the required observer or the comparison in step 5.
Report each alert segment separately after rotation. Leave the gap unmeasured
and never use alerts to fill a missing traffic window.

3. In a separate interactive operator terminal dispatch exactly one approved
   profile from the table below. Supply the control account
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

profile = sys.argv[1]
if profile not in {
    "ready-vote-slo-v2", "read-mix-human-v2", "ready-vote-transport-pair-v1",
    "ready-vote-capacity-ramp-v2", "ready-vote-saturation-ramp-v4", "tournament-lifecycle-10k-v1",
}:
    raise SystemExit("Select the approved profile")
warnings.simplefilter("error", getpass.GetPassWarning)
json.dump({"ref": "dev", "inputs": {
    "confirmation": ("RUN-PRODUCTION-TOURNAMENT-LIFECYCLE-10K"
                     if profile == "tournament-lifecycle-10k-v1" else "RUN-PRODUCTION-EXTERNAL-LOAD"),
    "control_email": getpass.getpass("Control account email: "),
    "profile_id": profile,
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
   Require successful teardown and the [exact cleanup proof](retained-load-and-web-verification.md#verify-cleanup-evidence)
   for the selected fixture, including control preservation. In sanitized
   `external-client/external-load.json`, verify the profile ID and digest,
   `run_window_status=complete`, `phase_windows_status=complete`, full
   timing populations and zero dropped work. Reject extra, missing or unordered
   windows and partial or recovery-only results. Use the selected window's UTC
   `started_at` and `finished_at`. Record client attempts, errors, retries and
   latency separately and retain the workflow's acceptance decision.

| Supported profile | Ordered public phase windows | Measured client phase |
| --- | --- | --- |
| `ready-vote-slo-v2` | `write_burst`, `write_burst` | First window only, `phases.primary` with its raw HTTP and logical summaries. Exclude duplicate votes and follow-up state reads. |
| [`ready-vote-capacity-ramp-v2`](../performance/profiles/ready-vote-capacity-ramp-v2.json) | Seven `write_burst` windows then one duplicate `write_burst` | `rate_20`, `rate_30`, `rate_40`, `rate_50`, `rate_60`, `rate_70`, `rate_80` in order (10,500 logical actions). |
| [`ready-vote-saturation-ramp-v4`](../performance/profiles/ready-vote-saturation-ramp-v4.json) | Four `write_burst` windows then one duplicate `write_burst` | `rate_120`, `rate_125`, `rate_130`, `rate_135` in order (15,300 logical actions). |
| `read-mix-human-v2` | `read_mix_c128` | `phases.read_mix` |
| `ready-vote-transport-pair-v1` | `write_external_vote_close_a`, `write_external_vote_keepalive_b`, `write_external_vote_keepalive_c`, `write_external_vote_close_d`, `write_burst` | Compare `close_a`, `keepalive_b`, `keepalive_c` and `close_d` individually. |
| `tournament-lifecycle-10k-v1` | All 36 `traffic.phases[].name` values in the exact [profile](../performance/profiles/tournament-lifecycle-10k-v1.json) order | Use `registration_join` for the primary comparison. Compare `ready_vote`, `initial_bracket`, `teammate_profile`, `opponent_profile` and `completed_workspace` separately. |

For both ramps and the transport pair, map the ordered profile names
to `phases.ramp.phases` by replacing hyphens with underscores. Verify each
window falls inside its matching row's UTC bounds. Require `complete=true`,
`configured_actions=submitted_actions` equal to the profile's logical actions,
`missing_actions=0` and complete logical and raw HTTP timings in every row.
The last window is the zero-action duplicate pass. Exclude it and the state
reads. Compare each measured step separately with the same setup and cleanup
bounds. A complete stress comparison cannot establish supported capacity.

For lifecycle stress evidence verify that each `phase_windows[].phase`
matches its profile name and the corresponding `phases` entry. Require
10,000 completed actions in each selected phase and the [terminal database
and cleanup evidence](performance-external-load-safety.md#tournament-lifecycle-host-contract).
Run the comparison once per selected wave using the same setup and
cleanup bounds. Do not combine the waves into one interval. The transport
pair and lifecycle are on-demand diagnostics with no matrix or SLO credit.

For these profiles, the [runner](../tools/platform_external_load.py) uses
`urllib-http1-close` for ordinary votes, the rate ramps and the human read mix.
All four transport legs use [`HTTP11KeepAliveClient`](../tools/platform_http_transport.py)
with separate cohorts of 2,100 voters at 70/s for 30 seconds each. In ABBA
order, A and D use fresh connections. B and C allow reuse within a thread
and leg. Compare `connection_reused`, `connection_new` and timings per leg. These results
cannot establish [Nginx loopback reuse](production-architecture.md#loopback-http).
The [lifecycle client](../tools/platform_external_tournament_lifecycle.py)
allows reuse only for GETs on the same thread after less than one second
idle. Each write opens a fresh connection.

The [API phase filter](../python_packages/platform_infra/performance.py)
rejects hyphens in the ramp and transport request labels. Underscores in
[sanitized client windows](../tools/platform_evidence_sanitizer.py) do not
restore those API tags. Use the verified UTC windows for site-wide counts.
Do not assign untagged API timings to individual legs or subtract percentiles
from different populations to estimate network latency.

5. On the VPS run `compare` only after both background margins are complete.
   Wait at least six seconds beyond the final window for the Nginx flush.
   Use UTC values ending in `Z` or `+00:00`. Without a sampler,
   set `tool` as above and omit `--network` and its input redirection.

```bash
/usr/bin/python3.12 -I -B "$tool" compare \
  --setup-start '<setup-job-start-UTC>' --phase-start '<selected-phase-start-UTC>' \
  --phase-end '<selected-phase-finish-UTC>' --cleanup-end '<finalizer-finish-UTC>' \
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
input, 300,000 records, 16 KiB per line or 60 seconds. It discards opaque
Nginx strings such as URIs even when they contain non-UTF-8 bytes. Unknown
keys, malformed measurement fields and ambiguous rotations invalidate
the comparison. Never edit logs or loosen bounds to manufacture coverage.
Keep only numeric
summaries. Never print raw logs or export the capture.
On success or failure of the sampler, workflow or comparison, stop any
remaining sampler with Ctrl+C and exit the dedicated shell. Its exit trap
removes only the private sample and empty directory. If interrupted before
fixture cleanup use the [exact retained-load abort and cleanup procedure](retained-load-and-web-verification.md)
before another dispatch.
