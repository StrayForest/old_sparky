# Platform performance contract

- Status: Active reference
- Owner: Platform performance
- Last reviewed: 2027-01-01

[`docs/CURRENT.md`](../docs/CURRENT.md) owns the live production disposition
and open performance gates. This reference owns profile contracts and detailed
measurement evidence; dated checkpoints are historical evidence.

The top-level JSON files in `profiles/` are the only authored canonical load
contracts (schema 2). `tools/platform_load.py` validates, fingerprints and
dispatches them; `tools/platform_external_load.py` remains the external HTTP
implementation detail. `tools/platform_load_acceptance.py` owns the shared
SLO, capacity, spike and stress decisions.

## Scoped player profiles under hosted load

The [1 January 2027 production run](https://github.com/StrayForest/old_sparky/actions/runs/53114493318/attempts/1)
used `tournament-lifecycle-10k-v1` on `6fe4d7017c3ee019a6d7b07c6d968cf1f10f5f9f`.
All 61,740 HTTP attempts across 36 phases succeeded without retries. Exact
fixture cleanup passed. The GitHub runner was in `westus2`. Each phase below
sent 10,000 authorized profile GETs at 39.654/s using HTTP/1.1 keep-alive.
The responses were about 696 bytes. Times are milliseconds.

| Phase | HTTP p50 | p95 | p99 | First byte p95 | Body read p95 |
| --- | ---: | ---: | ---: | ---: | ---: |
| `teammate_profile` | 225.523 | 295.372 | 332.047 | 295.305 | 0.039 |
| `opponent_profile` | 211.586 | 275.611 | 296.270 | 275.542 | 0.041 |

Most client time elapsed before the first byte. These API journal means
cover only tagged requests within complete
[16-request blocks](../docs/performance-external-load-safety.md#tournament-lifecycle-timing-blocks).
Compare like phases and coverage across releases.

| Phase | Covered requests | API ms | SQL calls | SQL ms | DB acquisitions | Acquisition ms |
| --- | ---: | ---: | ---: | ---: | ---: | ---: |
| Teammate | 9,984 | 35.915 | 4.999 | 8.377 | 2.999 | 6.685 |
| Opponent | 9,983 | 20.835 | 4.001 | 5.482 | 2.001 | 3.867 |

Separate individual logs recorded a profile database fallback in 8,960 of
9,028 teammate rows and 0 of 625 opponent rows. Fallbacks trigger logging,
so those fractions cannot estimate cache miss rates. The
[isolated lifecycle](https://github.com/StrayForest/old_sparky/actions/runs/53113979220/attempts/1)
in `centralus` also observed p95 SQL counts of 5 and 4 at concurrency 128.
That loopback API test cannot establish production capacity.

The two phases reuse targets. Neither establishes EU latency or a change
in performance. Record the load generator's region for each run. Compare
HTTP percentiles only within the same region, profile digest, phase and
transport policy. Keep unknown regions separate. Report the installed
source, request rate and tagged API, SQL and connection costs alongside
the client timings. A change in network distance can affect time to first
byte independently of server work.

## Roster lock and concurrent reads

Before [roster admission](../docs/production-architecture.md#request-and-data-flow),
the isolated run above in `centralus` recorded 20 lock POSTs at p95/p99
1,641.82/1,646.02 ms and 43 detail GETs at 104.15/106.62 ms. The client
starts up to four serial reads after each successful lock while other lock
responses are outstanding. Compare read counts, percentiles and the duration
of the lock wave together. The overlap window varies with lock completion.

The [next isolated run](https://github.com/StrayForest/old_sparky/actions/runs/53147826050/attempts/1)
in `westcentralus` recorded 76 overlapping detail GETs at 249.66 ms p95.
Driver loop lag p95 rose from about 0.7 to 57.84 ms and the longest observed
driver collection from 9 to 237 ms. Different runners, sample sizes and
overlap windows prevent attributing the difference to admission.
Use the [matched post-lock replays](../docs/isolated-tournament-load.md#full-wave-diagnostics)
to compare individual reads on one VM. Compare paired API, SQL, HTTP and
validation durations and decoded body bytes for full and compact detail.
Check launch lag and cache warming. By default only full reads overlap the
locks. A separate manual `dev` run with `compact_overlap=true` pairs compact
reads during outstanding locks with the same viewers' compact replays.

The 1 January 2027 `centralus` run for PR #489 tested merge
`4b238c1c2bdb3a883afd810362c63bfdd3ae3572` from source head
`4226bfd28948769d0904c1fef8a91dc4dcd6fd2d`. It retained 76 of 76 timed pairs
for each comparison. [Hosted run](https://github.com/StrayForest/old_sparky/actions/runs/53163359782/attempts/1)

| Time (ms) | Full during lock | Full replay | Compact replay |
| --- | ---: | ---: | ---: |
| Validated read p50 / p95 | 18.19 / 52.75 | 13.03 / 19.00 | 11.06 / 14.70 |
| API p95 | 47.22 | 16.56 | 12.76 |
| DB pool checkout p95 | 12.39 | 0.76 | 0.74 |
| SQL p95 | 21.13 | 8.79 | 7.75 |
| Serialization p95 | 0.78 | 0.70 | 0.21 |

Decoded response body p95 fell from 89,554 bytes in the full replay to
15,626 in the compact replay. SQL statement count p95 was 3 and 5,
respectively. Launch lag p95 relative to the original schedule was 50.28 ms
for the full replay and 47.28 ms for compact. Fixed replay order can warm
caches. Driver loop lag p95 was 1.80 ms on this VM, so the two runs cannot
isolate a change in server latency. Compact ran after lock traffic on the
isolated API, leaving its concurrent and live-site latencies unmeasured.

The [original `centralus` run](https://github.com/StrayForest/old_sparky/actions/runs/53113979220/attempts/1)
exercised 20 rollback-only locks in batches of 1, 5, 10 and 20.
Service time through flush at p95 was 277.08, 248.97, 698.52 and 2,113.07 ms
respectively. Total elapsed time including setup and verification was 2.324,
1.292, 1.492 and 2.213 seconds. These are service diagnostics without HTTP.
The separate `westus2` production run above recorded 20 lock POSTs at HTTP
p95 3,320.511 ms. Mean API time was 2,029.392 ms including 1,627.919 ms in
28 SQL calls. Neither run measures the effect of the admission limit.

## Tournament request and rendering diagnostic

The [detail and selected-roster projections](../docs/production-architecture.md#request-and-data-flow)
bound the data needed before opening a player. With the
[large board fixture](../apps/platform_web/tests/support/mock-platform-api.mjs)
at 64 teams, seven slots per team and 63 matches, the following are UTF-8
byte counts of compact JSON before compression. They include the bracket
object only. The fixture uses null avatars. The full graph combines the
fixture's roster teams and board matches. The selected graph contains the
first team with a null seed and no matches.

| Read | Full (bytes) | Site projection (bytes) |
| --- | ---: | ---: |
| Detail without matches | 73,590 | 12,532 |
| Open one roster from the bracket | 101,453 | 1,370 |

These are synthetic response sizes. The workspace also carries up to five
registration avatars and at most one replacement. Database work still
includes finding the earliest active registrations, resolving ready media
and rechecking the tournament version for the selected roster.

A second local diagnostic compared `d7f15ae35d59` with the site changes in
production-mode Next.js builds. The desktop Chromium smoke fixtures ran on
loopback with one worker, a 1440 × 1000 viewport and an added 80 ms before
each browser API fetch. Server-side reads and route navigation had no
injected delay. A capture listener started on the DOM click. A frame loop
checked the relevant UI and sampled the next animation frame. Setup and
Playwright actionability waits are outside each interval. Each cell represents
one observation in milliseconds, useful for tracing requests. It does not
estimate a production percentile or prove a speedup.

| Click to visible state | Baseline | Updated | Browser requests on this path |
| --- | ---: | ---: | --- |
| Register account to verification prompt | 188 | 159 | One register POST |
| Gameplay edit to changed preview / saved | 13 / 1,010 | 114 / 1,017 | One CSRF read and one gameplay PUT after the 750 ms debounce |
| Create without upload to disabled submit / tournament controls | 34 / 1,027 | 45 / 821 | Code and CSRF reads, one create POST, one route navigation |
| Create with failed upload to retry option | 490 | 482 | Same creation plus one failed upload, retry reuses the tournament |
| Confirm registration to withdrawal option | 274 | 137 | One join POST after CSRF acquisition |
| Vote yes to cancellation option | 137 | 130 | One vote POST |
| Create a manual test fixture to join code | 550 | 397 | CSRF read and one create POST |
| Open / close test Ready Check | 387 / 378 | 377 / 244 | One POST each, plus CSRF on reopening the page |
| Generate test rosters to locked bracket | 414 | 235 | One generation POST |
| Open a live match panel | 252 | 130 | Local board state |
| First / returning 64-team bracket frame | 503 / 274 | 456 / 278 | One route response per visit |
| Open a team in the two-team board | 279 | 257 | One GET, 3,128 to 1,469 response bytes |
| Open a scoped player card | 195 | 199 | One authorized 675-byte GET |

On successful creation the final invite check and CSRF read previously
occupied 20–117 and 120–242 ms after submit. Both now started at 5 ms and
finished by 129 ms. The POST response headers arrived at 233 ms instead of
343 ms and navigation headers at 282 ms instead of 402 ms. The remaining
539 ms included response streaming, JavaScript and rendering. The form
also checked the invite on blur before submission. A local validation
error produced no CSRF or create request.

The registration dialog now reads the player's own profile and gameplay in
parallel with CSRF acquisition. Those two profile requests occur on each
opening, outside the confirm-click interval. The test Ready Check and
generation rows measure the successful retry after the fixture's scripted
503 and 409. The match row measures viewing an already live match.
The mock does not measure scheduling, status writes or PostgreSQL latency.
Gameplay preview and return navigation varied between builds. The gameplay
save still waits for the intentional debounce.

A separate player-card diagnostic held the scoped response for 300 ms.
Cold activation without hover or focus showed the expanded row and waiting
panel at 21 / 23 ms (baseline / updated) and completed at 433 / 412 ms.
The updated panel skipped the loading text. An immediate close and reopen
made one fresh GET per opening in both builds. With keyboard focus 500 ms
before activation, click to card took 414 / 115 ms. With a 500 ms pointer
hover it took 413 / 33 ms. The updated client started the single GET during
each intent window. A pointer leaving before activation can still cost a read.

## Tournament catalog browser diagnostic (2026-12-29)

The [catalog clock and pagination](../docs/production-architecture.md#request-and-data-flow)
were measured in a local production build with headless Chromium 149 at
1440 × 900. A loopback fixture returned nine cards per page from 10,000
synthetic tournaments with future registration and start times. Each window
began 750 ms after scrolling settled. The table shows median renderer
main-thread task time over two three-second windows at each depth, using
the DevTools `Performance.getMetrics` delta for `TaskDuration`.

| Loaded cards | Per-label timers at `a8b599d7ce5c` (ms) | Shared clock (ms) |
| ---: | ---: | ---: |
| 9 | 70 | 71 |
| 90 | 1,223 | 135 |
| 180 | 2,658 | 132 |

At 180 cards the number of active one-second timers fell from 360 to one.
Layout time fell from 979 to 50 ms per window. Loaded cards still occupy
the DOM, so appending more pages continues to incur rendering and layout
work. The first candidate run overlapped a local check. These small samples
describe browser work on a shared host and establish no production latency
target.

## SSR C32 comparison checkpoint (2026-10-29)

The retained comparison contains four accepted rows in the A1/B1/A2/B2
sequence. Together they completed `2,484/2,484` HTTP 200 responses: A1 `616`,
B1 `648`, A2 `600`, and B2 `620`. The B candidate did not meet the required
pairwise improvement threshold, so the comparison does not show a performance
gain. No capacity ceiling can be inferred from these rows.
The final B2 run [40786898526](https://github.com/StrayForest/old_sparky/actions/runs/40786898526)
generated `620` HTML requests in its SSR-capacity diagnostic; its regular
external client job was skipped and exact fixture cleanup passed.

For the accepted 20-second request windows, host CPU samples were filtered to
the report's actual request start/finish timestamps (19/18/19 one-second
samples for A1/B1/A2/B2). Mean CPU use on host CPUs 0/1 was 91.3/90.5% for A1,
93.5/93.5% for B1, 90.4/89.0% for A2, and 91.3/90.1% for B2. Per-core maxima
were 100% for A1/B1/A2 and 99.1% for B2; steal was zero in all four windows.
These short observations show CPU-heavy plateaus, not sustained utilization
or an absolute capacity limit. The API process group plus web process used
about `1.4` CPU cores across the four windows; the API row sums two workers
and retains only minimum/maximum worker durations, so this is approximate and
does not represent total host CPU. PostgreSQL used about `0.11` CPU cores. API
and web were the main measured process CPU consumers.

SSR sampling recorded `638/674/624/652` requests for A1/B1/A2/B2, with
`626/670/624/641` page-stage rows. `workspace_http_fetch` p95 was
`402/395/401/408 ms`; JSON parse was `0.85/1.22/0.98/1.24 ms` and projection
was `0.15/0.12/0.11/0.09 ms`. JSON parsing and projection were small in these
samples. These nested SSR stage times are broad aggregates, not active-window
request percentiles or CPU durations. No SSR auth-bootstrap stage,
root-layout/React tail duration, or function-level profile was captured;
broader API diagnostics record auth-bootstrap separately. API
request-performance recorded `147/161/148/153` samples, with only `66–80`
partial SSR joins; B2's API samples split into `80` workspace and `73`
auth-bootstrap rows. These records are not timestamped to the active request
window. No CPU stacks, event-loop samples, or GC samples were captured. The B
transport selector applies to `/auth/bootstrap`; the tournament workspace
request remains on the shared `platformFetch` path. The evidence does not
justify a workspace transport change or another code-level fix.

The retained A1/B1/A2/B2 PostgreSQL observer artifacts were collected before the
query-identity correction. That collector mapped null or nonnumeric query IDs to
a shared `other` identifier, so distinct statements could collide in their
query-ID-keyed deltas; those historical rows are not per-statement interval
costs and are not retroactively revalidated by this change. The reviewed
candidate collector retains validated numeric `queryid` values, excludes
invalid or ambiguous identities instead of merging them, and marks coverage
incomplete when the top-500 snapshot or unknown identities prevent a complete
pairing.
The public `other` query category is a category label, not an identifier. This
candidate fix has not been deployed; it improves observer correctness but does
not prove an application bottleneck or a specific performance gain.

Private analysis reference: `retained-resource-attribution-20261029.md`,
SHA-256 `612026f8cde27f2a5b977866d6e0ccae442497e15ece36dedc18f645e8a109c9`.
The report remains outside this repository.

The zero-credit production SSR composite is operated through the
[SSR capacity diagnostic runbook](../docs/ssr-capacity-diagnostic-runbook.md).
It defines the source-bound release preconditions, exact dispatch and
completion gates, and abort/cleanup steps. Do not treat an envelope completion
marker as proof that both phases or the fixture cleanup completed.

## Authenticated-page load comparison (2026-10-24)

Candidate [run `40114878581/1`](https://github.com/StrayForest/old_sparky/actions/runs/40114878581), source `70915e23fef5b225b6e272c0aeb50e0d2d253aec`, used the exact `authenticated-page-load-v1` profile from baseline [run `40092960587`](https://github.com/StrayForest/old_sparky/actions/runs/40092960587), source e7. Both used 20,000 users across 40 tournaments, setup concurrency 20, client concurrency 64, zero spread, a 30-second timeout, no retries and the 1,800-second maximum duration.

The candidate completed `20,000/20,000` HTTP requests with status 200 at `36.078` requests/s over `554.35` seconds. HTTP p95/p99 were `2.576/2.937` seconds; full logical p95/p99 were `526.516/549.414` seconds. Its logical SLO **failed** despite every HTTP request returning 200. The baseline duration was `628.28` seconds at `31.833` requests/s; this comparison does not change the failed acceptance result.

Exact cleanup removed all 20,000 synthetic users and 40 tournaments, preserved the control sentinel, and passed namespace/origin-boundary checks. The run earns no passing SLO credit.

The pre-separation v1 contracts and retired saturation sweeps remain under
[`profiles/retained-v1/`](profiles/retained-v1/README.md) solely as historical
semantics for interpreting retained evidence. That directory is outside the
active registry and is not selectable by the production workflow.

## Canonical profiles

| Profile | Class/status | Scenario |
| --- | --- | --- |
| `ready-vote-slo-v2` | default/active | 500-user human-shaped Ready Vote supported-load contract |
| `ready-vote-capacity-ramp-v2` | default/active | 20–80 logical Ready Vote actions/s, 30s steady phases |
| `ready-vote-saturation-ramp-v4` | diagnostic/active | 120–135 logical Ready Vote actions/s, 30s steady phases |
| `ready-vote-transport-pair-v1` | diagnostic/active | On-demand HTTP/1.1 close-versus-keepalive ABBA comparison at 70 actions/s |
| `tournament-lifecycle-10k-v1` | diagnostic/active | Twenty invite-only tournaments, 10,000 synthetic players, six rounds per bracket and exact cleanup |
| `ready-vote-stress-15k-v2` | default/active | 15,000-user aggressive Ready Vote behavior test |
| `ready-vote-stress-20k-v2` | diagnostic/active | Optional 20,000-user unresolved-question stress test |
| `ready-vote-spike-v1` | default/active | Normal → burst → normal with recovery phases |
| `read-mix-human-v2` | default/active | 500-user human-shaped authenticated reads |
| `read-mix-stress-v2` | default/active | 20,000-user authenticated reads and conditional reloads |
| `read-mix-concurrency-ramp-v1` | diagnostic/active | Full read mix at c16/c32/c48/c64/c80/c96/c112/c128 |
| `authenticated-page-load-v1` | default/active | Full authenticated Next.js tournament HTML control |
| `authenticated-page-load-v2` | diagnostic/active | HTTP/1.1 keep-alive transport comparison |

The current source portfolio contains 13 active profiles, all dispatchable
through the production external-load workflow. Eleven profiles form the final
load matrix. The two on-demand diagnostics have no matrix or supported-load
capacity credit. `ready-vote-transport-pair-v1` uses four
30-second 70-action/s phases in close/keepalive/keepalive/close order, each on
a distinct five-tournament cohort with 420 actors per tournament (the other
80 fixture users per tournament remain untouched); its timing comparison does
not alter the matrix profiles or their acceptance thresholds. The retired
saturation v1–v3 contracts are retained only under
[`profiles/retained-v1/`](profiles/retained-v1/README.md). Derive this portfolio from the executable
[profile registry](../tools/platform_load.py)
and the reviewed [production workflow choices](../../.github/workflows/platform-production-external-load.yml),
not from retained report counts.

For private fixtures, use the [ordinary unscheduled Ready Check setup](../docs/performance-external-load-safety.md#private-ready-check-setup)
on the reviewed active app. It creates invite-only tournaments from the first
request for Ready Vote (including both ramps and the transport pair), unscheduled
read mix and authenticated page loads. The optional CPU pair on
`authenticated-page-load-v1` shares that setup. Check the exact handoff and
cleanup proof before comparing runs. The profile ID alone cannot distinguish
an older public fixture. Keep the scheduled read-mix ramp, timeout diagnostics
and standalone CPU or SSR diagnostics out of private-only windows.
The lifecycle uses its own invite-only fixture.

For `tournament-lifecycle-10k-v1` follow the [lifecycle safety contract](../docs/performance-external-load-safety.md#tournament-lifecycle-host-contract)
and [origin traffic procedure](../docs/origin-traffic.md) during an approved
quiet window. The fixture creates 10,000 synthetic accounts via SQL and
20 private tournaments with zero joins. Account signup is outside this test.
A GitHub-hosted client drives tournament registration through completion
over HTTPS. The [profile](profiles/tournament-lifecycle-10k-v1.json) caps the
client at 32 concurrent operations, 3,600 seconds and 65,000 HTTP attempts.
The 36 ordered phases use at most 64,120 attempts, including up to 120
distinct assignment polls per tournament. Ready Check votes target 30/s
across all cohorts. Compare runs by source SHA, canonical profile digest
and vote rate. The same v1 selector also identifies earlier 70/s lifecycle
runs with a different digest. The separate `ready-vote-transport-pair-v1`
stress comparison stays at 70/s. No HTTP operation is retried. The disposable
[isolated lifecycle](../docs/isolated-tournament-load.md) remains independent.

## Current 11-profile production matrix

The matrix is run serially. Cells 1–8 and 10–11 completed on the previous
P4/C baseline. Cell 9 is `read-mix-concurrency-ramp-v1` run `41937909055/1`
with runner source S and app source A both
`7c6034efe3878c3413090ca1bcdb5be6e93154e8`, and host-tools C
`0de51aca4b4d04a80a2f0d392003cc258d8f1400`; exact cleanup passed. Each of the
eight stages observed 40/40 active Ready Checks and passed the state guard;
minimum deadline headroom was about 2,424 seconds. The full 170,000-action
population succeeded (160,000 HTTP 200 and 10,000 conditional 304), with no
errors, retries or drops. The stress contract failed with
`capacity_ramp_evidence` as its sole failed evaluator check; per-stage logical
p95/p99 budgets failed at all eight stages. Aggregate logical p95/p99 were
209.4/331.2 seconds against 12/20-second limits; HTTP p95/p99 were 886/1,135 ms.
Capacity attribution is unknown
(`runner_window_incomplete`) because all offered ramp tasks started late and
none were dropped. Stage goodput at c16/c32/c48/c64/c80/c96/c112/c128 was
55.3/106.8/137.5/157.6/157.3/157.3/161.0/164.1 actions per second. Origin CPU
was about 99.4–99.8% per core at c64–c128 (API about 1.42 cores, PostgreSQL
0.23–0.24 cores); no lock waiters were observed. This run does not certify a
server capacity ceiling. For each run, record runner S,
application A and host-tools C from exact workflow/deployment receipts; do not
infer one identity from another. The separate corrected SSR
capacity diagnostic is not a matrix cell. Do not switch app or host-tools
profiles while a cell is active.

Run one profile at a time in this order, using the canonical external-load
workflow dispatch and hidden control-account prompt in the
[operations runbook](../docs/operations-runbook.md#live-production-external-load):
change only `profile_id` for each cell; never batch-dispatch the matrix.

1. `ready-vote-slo-v2`
2. `read-mix-human-v2`
3. `ready-vote-spike-v1`
4. `ready-vote-capacity-ramp-v2`
5. `read-mix-stress-v2`
6. `authenticated-page-load-v1`
7. `authenticated-page-load-v2`
8. `ready-vote-saturation-ramp-v4`
9. `read-mix-concurrency-ramp-v1`
10. `ready-vote-stress-15k-v2`
11. `ready-vote-stress-20k-v2` — run only if all prior cells have closed
    cleanly and the operator's current safety/preflight checks still pass;
    otherwise mark it not run and leave the matrix incomplete.

Current disposition (2026-11-05): all 11 cells have run with authoritative
cleanup. Cell 9 passed the active Ready Check state guard in all stages, but
the stress contract failed and capacity attribution remains unknown because
the runner window was incomplete. No matrix rerun is pending. Record runner S,
app A and host-tools C from exact receipts for any future run.

| Cell | Profile | Contract result | Exact cleanup |
| ---: | --- | --- | --- |
| 1 | `ready-vote-slo-v2` | SLO PASS | PASS |
| 2 | `read-mix-human-v2` | SLO PASS | PASS |
| 3 | `ready-vote-spike-v1` | SPIKE BEHAVIOR PASS | PASS |
| 4 | `ready-vote-capacity-ramp-v2` | CAPACITY TARGET PASS through tested 80 actions/s | PASS |
| 5 | `read-mix-stress-v2` | STRESS BEHAVIOR FAIL on whole-cohort logical delay under saturated c128; 30,000/30,000 HTTP requests succeeded, including 10,000 conditional 304s | PASS |
| 6 | `authenticated-page-load-v1` | STRESS BEHAVIOR FAIL on whole-cohort schedule delay; 20,000 HTTP 200 responses | PASS |
| 7 | `authenticated-page-load-v2` | STRESS BEHAVIOR FAIL; 53/20,000 `GET tournament_detail` requests timed out; retained samples show status 0 and about 30 seconds; time clustering and Nginx reconciliation unresolved | PASS |
| 8 | `ready-vote-saturation-ramp-v4` | STRESS BEHAVIOR PASS under contract despite bounded 503 responses and shedding | PASS |
| 9 | `read-mix-concurrency-ramp-v1` | STRESS BEHAVIOR FAIL: state guard passed at all stages (40/40 active, minimum deadline headroom about 2,424 s); 170,000/170,000 HTTP actions succeeded, with zero errors, retries or drops. The sole failed evaluator check was `capacity_ramp_evidence`: per-stage logical p95 and p99 budgets failed at every stage. Aggregate logical p95/p99 were 209.4/331.2 s against 12/20 s; HTTP p95/p99 were 886/1,135 ms. Capacity attribution is unknown (`runner_window_incomplete`): 100% of offered ramp tasks started late, none were dropped; no server ceiling is certified. | PASS |
| 10 | `ready-vote-stress-15k-v2` | STRESS BEHAVIOR FAIL: 2,804/15,000 primary actions and 101/750 same-state duplicates failed; all HTTP errors were 503, with no idempotency state violation | PASS |
| 11 | `ready-vote-stress-20k-v2` | STRESS BEHAVIOR FAIL: 16,520/21,000 logical actions succeeded; 24,224/40,744 HTTP requests returned 503 | PASS |

Cells 5–7 and 9–11 failed their authored acceptance contracts. Cell 9's state
guard passed, but per-stage logical p95 and p99 budgets failed at all stages.
Capacity attribution is unknown because 100% of offered ramp tasks started
late; no server capacity ceiling is certified. Cell 11 showed CPU pressure and
no database lock queue, but the protective-shed trigger remains unproven.

Before every matrix or diagnostic dispatch, obtain a fresh canonical FULL readiness receipt
after the automatic production chain has completed and before fixture setup
starts. Use release receipts for A and its previous release, and the active
host-tools pin for C; the verifier SHA must equal A. Run this in the authorized
root shell on the VPS, before any fixture workflow is dispatched. The collector
uses the canonical locks and must not be run while a load, setup, maintenance,
release or cleanup process holds one.

```bash
set -euo pipefail
umask 077
EXPECTED_APP_SHA='<active-app-source-sha-from-release-receipt>'
EXPECTED_PREVIOUS_APP_SHA='<previous-app-source-sha-from-release-receipt>'
EXPECTED_RELEASE_MANIFEST_SHA='<active-release-manifest-sha-from-release-receipt>'
EXPECTED_PREVIOUS_RELEASE_MANIFEST_SHA='<previous-release-manifest-sha-from-release-receipt>'
EXPECTED_HOST_TOOLS_SHA='<active-host-tools-source-sha-from-pin>'
EXPECTED_PREVIOUS_HOST_TOOLS_SHA='<previous-host-tools-source-sha-from-pin>'
VERIFIER_SOURCE_SHA="$EXPECTED_APP_SHA"
EVIDENCE_DIR="$(mktemp -d /root/platform-full-readiness.XXXXXX)"
test "$(/usr/bin/stat -c '%a' "$EVIDENCE_DIR")" = 700
/usr/bin/python3.12 -I -B \
  /opt/oldsparky/platform/current/tools/platform_readonly_live_readiness.py \
  --verifier-source-sha "$VERIFIER_SOURCE_SHA" \
  --expected-app-sha "$EXPECTED_APP_SHA" \
  --expected-previous-app-sha "$EXPECTED_PREVIOUS_APP_SHA" \
  --expected-release-manifest-sha "$EXPECTED_RELEASE_MANIFEST_SHA" \
  --expected-previous-release-manifest-sha "$EXPECTED_PREVIOUS_RELEASE_MANIFEST_SHA" \
  --expected-host-tools-sha "$EXPECTED_HOST_TOOLS_SHA" \
  --expected-previous-host-tools-sha "$EXPECTED_PREVIOUS_HOST_TOOLS_SHA" \
  --expected-toolset-version production-host-tools-v5 \
  > "$EVIDENCE_DIR/readiness.json" 2> "$EVIDENCE_DIR/readiness.stderr"
test ! -s "$EVIDENCE_DIR/readiness.stderr"
test "$(/usr/bin/stat -c '%a' "$EVIDENCE_DIR/readiness.json")" = 600
/usr/bin/python3.12 -I -B - \
  "$EVIDENCE_DIR/readiness.json" "$VERIFIER_SOURCE_SHA" "$EXPECTED_APP_SHA" \
  "$EXPECTED_PREVIOUS_APP_SHA" "$EXPECTED_RELEASE_MANIFEST_SHA" \
  "$EXPECTED_PREVIOUS_RELEASE_MANIFEST_SHA" "$EXPECTED_HOST_TOOLS_SHA" \
  "$EXPECTED_PREVIOUS_HOST_TOOLS_SHA" <<'PY'
import hashlib, json, sys
from pathlib import Path

path = Path(sys.argv[1])
raw = path.read_bytes()
data = json.loads(raw)
assert len(data) == 23 and data.get("schema") == 1
assert data.get("status") == "ready"
assert data.get("purpose") == "read_only_readiness"
assert data.get("runtime_or_fixture_mutations_authorized") is False
assert data.get("verifier_source_sha") == sys.argv[2] == data.get("app_target_sha") == sys.argv[3]
assert data.get("current", {}).get("source_sha") == sys.argv[3]
assert data.get("current", {}).get("release_json_sha256") == sys.argv[5]
assert data.get("previous", {}).get("source_sha") == sys.argv[4]
assert data.get("previous", {}).get("release_json_sha256") == sys.argv[6]
host = data.get("host_tools", {})
assert host.get("source_sha") == sys.argv[7]
assert host.get("expected_previous_generation_sha") == sys.argv[8]
print("status=ready fields=23")
print("readiness_sha256=" + hashlib.sha256(raw).hexdigest())
print("evidence_path=" + str(path))
PY
```

Keep the receipt and its printed SHA in the private operator checkpoint. Only
after this command exits successfully, dispatch the selected profile from the
authenticated operator shell using the existing hidden-input procedure in the
[operations runbook](../docs/operations-runbook.md#live-production-external-load).
The installed collector owns the pinned closure, service health, lock,
marker/plan/job, maintenance, release-origin and final-consistency checks; its
`status=ready` is required in addition to the exact-source receipt assertion.
The checkpoint must bind the receipt to the same A, previous A, release
manifest digests, C and previous C used for the dispatch. A child smoke,
fixture-preparation check, or readiness check started after setup has acquired
the canonical lock is not a FULL readiness pass. Stop if the collector or any
receipt assertion fails. Do not change the runner source, active A, host-tools
C or selected runtime profile during the sequence. These are workload-profile
dispatches, not permission to apply a runtime configuration.

For every cell, dispatch one run with that exact `profile_id`; record run ID,
attempt, runner `SOURCE_GIT_SHA`, active `APP_TARGET_SHA`, host-tools C,
profile version/digest and the sanitized artifact identities. Keep fixture
setup evidence separate from measurement: setup's API registrations,
fixture-created user/tournament counts and `setup_status` are preparation
activity, not measured client HTTP requests, logical actions, rate or
throughput. Origin observer traffic is also not part of the client request
denominator. The profile's canonical JSON owns its fixture size, traffic,
expected statuses and pass/fail limits; do not override them or compare a
complete stress behavior result to an ordinary-traffic SLO.
Fixture size is profile-specific and can reach 40 tournaments × 500 users
(20,000 users); do not assume every cell uses that maximum.
The scheduled `read-mix-concurrency-ramp-v1` remains public and requires
approval for that visibility. Registration closes at +4 minutes, Ready Check
starts at +5 minutes and lasts 120 minutes. The normal automation
worker creates each round; the fixture waits at most 360 seconds for all 40 to
become active and fails if the minimum deadline remaining is at most 65
minutes. The external runner then validates every concurrency stage against
the workspace responses already in that stage's read mix: each stage must
observe an active round for all 40 tournaments, and every response must leave
more time than the load runtime's remaining budget plus a five-minute startup
margin. Missing, closed, stale-clock, or near-expiry state invalidates that
stage. Public evidence contains only cohort counts, minimum remaining time,
and minimum headroom over the per-response requirement; identifiers and
response bodies are not retained. The runner captures request start/end clock
bounds for these workspace reads independently of timeout-diagnostic IDs; it
does not enable timeout diagnostics or add diagnostic headers. Scheduled
tournament creation opens registration when its start time is due or omitted,
so the fixture uses that created state and skips the otherwise-required
open-status PATCH. Unscheduled matrix fixtures start Ready Check manually.
The private fixture timing receipt keeps monotonic stage durations and UTC
start/end bounds. Its safe matrix projection also includes aggregate status,
error, latency and response-byte metrics for tournament create, join and
registration-close API requests; these setup requests remain outside the
external runner's measured HTTP population.

The targeted `authenticated-page-load-v2` diagnostic repeat is complete for
the original 53-timeout question; its truncated sample and unavailable
client-to-Nginx join do not identify a cause. Do not repeat the full
11-profile matrix for this diagnosis. The external-load
matrix remains distinct from whole-site functional QA and does not establish
registration, profile, tournament administration or complete lifecycle
coverage.

Accept a cell only after the exact-source workflow and external client finish,
the client report validates against that profile's schema and acceptance
contract, and the run-bound finalizer passes exact cleanup, namespace/origin
boundary and control-account preservation checks. Use the canonical public
client projection `external-client/external-load.json` from the exact
`platform-production-external-load-<run_id>-<attempt>` artifact directly; it
is marked `public_projection=true` and `authoritative=false`. When present,
preserve its numeric `phases.ramp.phases` rows for per-step counts, offered
rates, latency and window evidence. Select needed numeric fields
programmatically without dumping per-request IDs or private inputs; no second
sanitizer/projection is required. The origin `server-observability.json` and
exact cleanup receipt are required alongside it. The
`external-evidence/matrix-summary.json` artifact is fixture-provisioning/setup
evidence only; it is not the HTTP workload result.
`request_perf` rows are a selected server-side diagnostic sample, not the
client request population. Align host/CPU observations to measured phase
bounds and use the public client report as the request denominator. The exact
workflow evaluator and cleanup receipt own acceptance; the public projection
does not. Record the result as PASS, FAIL, INVALID or NOT RUN; a complete run
may still fail its target.
Do not dispatch the next cell until cleanup is terminal and verified. On a
cancelled, incomplete or ambiguous run, keep the sequence stopped and follow
the same-run abort and cleanup procedure in the
[retained-load runbook](../docs/retained-load-and-web-verification.md). Never
reuse a fixture, infer cleanup from an envelope marker, or publish the
temporary fixture manifest.

The matrix covers Ready Vote requests, authenticated reads and authenticated
HTML responses. Keep signup, email verification, browser QA and whole-site
acceptance separate. The [production lifecycle](../docs/performance-external-load-safety.md#tournament-lifecycle-host-contract)
is an independent stress diagnostic. The [disposable runner](../docs/isolated-tournament-load.md)
and [QA/preprod harness](../docs/operations-runbook.md#live-production-external-load)
use separate targets and provide no production matrix credit.

Each profile owns its versioned fixture shape, setup concurrency, offered
logical actions, HTTP concurrency, spread, timeout, retry policy, expected
statuses, correctness requirements, latency/failure/resource budgets and exact
cleanup contour. The portfolio block additionally records owner, hypothesis,
class/status, cadence, environment, request/cost budget and last accepted
evidence. Only active profiles are runnable. Its SHA-256 digest is recorded
with every retained result.

## Host tmpfs allocation diagnosis

The active operator procedure has moved to [Host tmpfs allocation diagnosis](../docs/host-tmpfs-allocation-diagnostic.md), which owns its source, limits, inputs, output validation and abort contract.

## External-load execution safety

The active runner and evidence contract is owned by [External-load execution safety and evidence](../docs/performance-external-load-safety.md).

### Runtime deadlines and kill boundary

See [the active contract](../docs/performance-external-load-safety.md#runtime-deadlines-and-kill-boundary).

### Fail-closed timing and observer evidence

See [the active contract](../docs/performance-external-load-safety.md#fail-closed-timing-and-observer-evidence).

### External-load memory and diagnostic bounds

See [the active contract](../docs/performance-external-load-safety.md#external-load-memory-and-diagnostic-bounds).

### Evidence privacy boundary

See [the active contract](../docs/performance-external-load-safety.md#evidence-privacy-boundary).

## External authenticated-page and CPU diagnostic checkpoint (2026-10-18)

Historical details: [External authenticated-page and CPU diagnostic checkpoint (2026-10-18)](../docs/archive/performance-checkpoints-2026-10.md#external-authenticated-page-and-cpu-diagnostic-checkpoint-2026-10-18).

## Performance and backup checkpoint (2026-10-14)

Historical details: [Performance and backup checkpoint (2026-10-14)](../docs/archive/performance-checkpoints-2026-10.md#performance-and-backup-checkpoint-2026-10-14).

## Backup and restore follow-up (2026-10-15)

Historical details: [Backup and restore follow-up (2026-10-15)](../docs/archive/performance-checkpoints-2026-10.md#backup-and-restore-follow-up-2026-10-15).

## Historical production performance stage (2026-09-07)

Historical details: [Historical production performance stage (2026-09-07)](../docs/archive/performance-checkpoints-2026-09-07.md#historical-production-performance-stage-2026-09-07).

## Read-path candidate slice (2026-09-03)

Historical details: [Read-path candidate slice (2026-09-03)](../docs/archive/performance-checkpoints-2026-09-03.md#read-path-candidate-slice-2026-09-03).

## Ready Vote evidence (2026-08-30/31)

Historical details: [Ready Vote evidence (2026-08-30/31)](../docs/archive/performance-checkpoints-2026-08-30-to-2026-09-02.md#ready-vote-evidence-2026-08-3031).

## Ready Vote saturation after the final FastAPI fast path (2026-08-31)

Historical details: [Ready Vote saturation after the final FastAPI fast path (2026-08-31)](../docs/archive/performance-checkpoints-2026-08-30-to-2026-09-02.md#ready-vote-saturation-after-the-final-fastapi-fast-path-2026-08-31).

## Read-mix stress evidence (2026-09-01)

Historical details: [Read-mix stress evidence (2026-09-01)](../docs/archive/performance-checkpoints-2026-08-30-to-2026-09-02.md#read-mix-stress-evidence-2026-09-01).

## Read-mix stress baseline (2026-09-02)

Historical details: [Read-mix stress baseline (2026-09-02)](../docs/archive/performance-checkpoints-2026-08-30-to-2026-09-02.md#read-mix-stress-baseline-2026-09-02).

## Read-mix A/B after authenticated-read optimizations (2026-09-02)

Historical details: [Read-mix A/B after authenticated-read optimizations (2026-09-02)](../docs/archive/performance-checkpoints-2026-08-30-to-2026-09-02.md#read-mix-ab-after-authenticated-read-optimizations-2026-09-02).

## Read-mix A/B after duplicate avatar lookup removal (2026-09-02)

Historical details: [Read-mix A/B after duplicate avatar lookup removal (2026-09-02)](../docs/archive/performance-checkpoints-2026-08-30-to-2026-09-02.md#read-mix-ab-after-duplicate-avatar-lookup-removal-2026-09-02).

## Read-mix validation after conditional-detail fast path (2026-09-02)

Historical details: [Read-mix validation after conditional-detail fast path (2026-09-02)](../docs/archive/performance-checkpoints-2026-08-30-to-2026-09-02.md#read-mix-validation-after-conditional-detail-fast-path-2026-09-02).

## Read-mix A/B after diagnostic-log sampling (2026-09-02)

Historical details: [Read-mix A/B after diagnostic-log sampling (2026-09-02)](../docs/archive/performance-checkpoints-2026-08-30-to-2026-09-02.md#read-mix-ab-after-diagnostic-log-sampling-2026-09-02).

## Read-mix validation after rollback (historical checkpoint, 2026-09-02)

Historical details: [Read-mix validation after rollback (historical checkpoint, 2026-09-02)](../docs/archive/performance-checkpoints-2026-08-30-to-2026-09-02.md#read-mix-validation-after-rollback-historical-checkpoint-2026-09-02).

## Read-mix A/B after combined workspace base/access preflight (2026-09-02)

Historical details: [Read-mix A/B after combined workspace base/access preflight (2026-09-02)](../docs/archive/performance-checkpoints-2026-08-30-to-2026-09-02.md#read-mix-ab-after-combined-workspace-baseaccess-preflight-2026-09-02).

## Read-mix A/B after combined workspace base/access/Ready Check preflight (2026-09-02)

Historical details: [Read-mix A/B after combined workspace base/access/Ready Check preflight (2026-09-02)](../docs/archive/performance-checkpoints-2026-08-30-to-2026-09-02.md#read-mix-ab-after-combined-workspace-baseaccessready-check-preflight-2026-09-02).

## Rejected conditional workspace auth preflight (2026-09-02)

Historical details: [Rejected conditional workspace auth preflight (2026-09-02)](../docs/archive/performance-checkpoints-2026-08-30-to-2026-09-02.md#rejected-conditional-workspace-auth-preflight-2026-09-02).

## Exclusive API phase timers

Follow the [private timing block procedure](../docs/performance-external-load-safety.md#tournament-lifecycle-timing-blocks)
for the approved window, population and coverage checks.

For releases with exclusive phase timers, reconcile
`1000 × (api_ms - io_union_ms)` with the sum of the following integer
microsecond suffixes. Use the same `timing_` or `block_` prefix on both
sides. Allow 1 µs per recorded bucket per tagged request plus 1 µs for
rounding the two millisecond fields. A missing bucket on a verified new row
means no time was assigned. Older rows without this partition cannot
establish a breakdown. Keep raw rows private and report aggregate coverage.

| Exclusive suffix | Boundary outside the dependency union |
| --- | --- |
| `flush_us`, `commit_us`, `rollback_us`, `close_us` | Explicit async session method calls. Commit includes implicit flush work and close can include transaction rollback and pool return. |
| `orm_us` | Async session execute, scalar, scalars, get and refresh. Includes compilation, ORM loading and scheduling within these calls. |
| `auth_us` | Authenticated, optional and Ready Vote session resolution, excluding the session methods above. |
| `model_us`, `access_us` | Instrumented workspace model construction and access checks. |
| `middleware_us` | Request timer start through admission and CSRF, before the inner dispatch middleware. |
| `dispatch_us` | Dispatch through first request, lazy or Ready Vote session entry. Includes routing and earlier dependencies. Without session entry this extends to response start. |
| `app_us` | Remaining work from session entry to response start. Includes business logic, uninstrumented validation, result consumption, model conversion and JSON encoding. |
| `send_us`, `post_us` | First response start through final successful ASGI body send, then teardown and background work through app exit. An interrupted send has no post-send boundary. |

Dependency time wins every overlap. The first four table rows then take
precedence in listed order over each other and the sequential phases.
Consequently, a session close after send counts in `close_us`. To measure
all work after send separately use `api_ms - body_ms` only with a complete
body count. Do not add that difference to the exclusive totals. These
are wall times including scheduling. Pre-ASGI queueing, CPU, event-loop lag,
wire transfer, proxy compression and final request logging cannot be
isolated from them.

## Tournament lifecycle read models

The lifecycle QA mode uses the existing API flow and stores only serialized,
revisioned tournament representations in the shared Redis instance:

- `teams` — normalized `detail.teams` state;
- `workspace_detail` — the normalized team projection embedded in detail
  workspace responses;
- `bracket_summary` and `bracket_full` — the existing bracket response shapes.

PostgreSQL remains authoritative. Roster and status changes refresh affected
projections after commit. A score update advances the bracket revision and
refreshes the catalog card. The next authorized viewer read builds only the
requested projection if Redis lacks a matching revision or is unavailable.
The API [rechecks the revision](../docs/production-architecture.md#request-and-data-flow)
before sharing or caching the result. Redis writes use atomic compare-and-set
to reject older revisions. The TTL bounds retention. `request_perf` and the
QA HTTP recorder expose hit/miss, build/write/error/fallback, revision,
build/get/set timing and payload bytes.

The [lifecycle QA harness](../tools/platform_production_qa.py) reports
`teammate_profile_reads` and `opponent_profile_reads` separately and reads
the detail workspace with `workspace_view=detail`. It checks `200` and
conditional `304` responses for the full `workspace_view=bracket` workspace
and for `/bracket?teams_view=summary` refreshes. The
[external lifecycle runner](../tools/platform_external_tournament_lifecycle.py)
uses `/bracket?teams_view=summary` for bracket reads. The server-rendered
bracket page requests `workspace_view=bracket_board`. Measure that view
separately before drawing conclusions about its latency.

```bash
cd platform
.venv_platform/bin/python tools/platform_load.py list
.venv_platform/bin/python tools/platform_load.py validate
```

The production workflow accepts only a reviewed profile ID. An operator
override is a non-canonical experiment and must retain the changed values and
must not be compared directly with canonical evidence.
