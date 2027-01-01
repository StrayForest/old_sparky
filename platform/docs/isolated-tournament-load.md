# Isolated tournament load

- Status: Active runbook
- Owner: Platform maintainers
- Last reviewed: 2027-01-01

Use the [hosted workflow](../../.github/workflows/platform-tournament-load.yml)
to exercise the [tournament lifecycle](operations-runbook.md) on a fresh
Ubuntu 24.04 runner. The [adapter](../tools/platform_tournament_load.py)
uses the existing [QA harness](../tools/platform_production_qa.py).
This diagnostic has no deployment authority and provides no production
capacity or browser-rendering evidence.

## Run and inspect

A same-repository PR targeting `dev` runs this job when the workflow or
adapter changes. It tests the PR merge commit. A newer run for the same
ref cancels its predecessor. Once the workflow is on the default branch,
start a fresh run on `dev`. Before checkout, manual runs require the exact
case-sensitive ref `refs/heads/dev`. Each dispatch creates synthetic records
in disposable services. PRs and dispatches without inputs measure full rosters
during lock. For a separate [compact comparison](#full-wave-diagnostics),
use the optional boolean `compact_overlap` on a manual `dev` run only.
Choose one command and wait for it to finish before starting another run.

```bash
repo=StrayForest/old_sparky
workflow=platform-tournament-load.yml
gh workflow run "$workflow" --repo "$repo" --ref dev
```

For the compact comparison, use this dispatch instead.

```bash
repo=StrayForest/old_sparky
workflow=platform-tournament-load.yml
gh workflow run "$workflow" --repo "$repo" --ref dev -f compact_overlap=true
```

Find the run for the chosen dispatch.

```bash
gh run list --repo "$repo" --workflow "$workflow" --event workflow_dispatch \
  --branch dev --limit 5 --json databaseId,headSha,createdAt,url
```

Select the exact run and attempt from the dispatch or PR checks. Verify its
event, source head SHA and conclusion. For a PR, confirm its number and head
in `pull_requests`, then record the log's `Tested SHA` separately as the
checked-out merge commit.
For a manual comparison, require the intended `dev` SHA in both fields and
the requested mode in the step summary. Discard mismatched evidence.

```bash
repo=StrayForest/old_sparky
run_id='<exact-run-id>'
attempt='<exact-attempt>'
gh api "repos/$repo/actions/runs/$run_id/attempts/$attempt" \
  --jq '{id,run_attempt,event,head_sha,status,conclusion,html_url,pull_requests:[.pull_requests[] | {number,head_sha:.head.sha,base_sha:.base.sha}]}'
gh run view "$run_id" --repo "$repo" --attempt "$attempt" --log \
  | rg -o 'Tested SHA [0-9a-f]{40}$'
```

## Scope and acceptance

The job migrates PostgreSQL 16 `platformdb_test`, schema `platform`, and uses
Redis 7 databases 15, 13 and 14 for cache, queue and results. The API binds
to loopback with two Gunicorn workers. Two Celery processes consume the
default queue without a scheduler. The adapter checks API and queue readiness,
uses a per-job secret with CSRF enabled and rejects inherited configuration.
Never point this job at a shared environment.

| Wave | Tournaments | Users per tournament | Teams per tournament | Completed matches | Concurrency |
| --- | ---: | ---: | ---: | ---: | ---: |
| Smoke | 2 | 28 | 4 | 6 | 8 |
| Full | 20 | 500 | 64 | 1,260 | 128 |

Users, profiles and sessions are seeded directly. Tournament creation, joining,
Ready Check, team assignment, bracket reads, result reporting and completed
state reads use the API. Ready Vote has a separate limit of eight concurrent
requests.

Gunicorn's five-second keep-alive matches the API launcher's default. The
regular HTTP client expires idle connections after one second. A separate
client for score reports retains no idle connections between requests.
Both clients use the same connection limit and 60-second timeout. They
reject redirects and ignore proxy settings. Each score report still uses
the organizer's session, CSRF token and expected bracket revision.

Roster lock seeds the whole bracket. The first `workspace_view=bracket`
wave verifies revision 1 and every scheduled slot, including source match
links. The detail view supplies roster data only. Results use the original
match IDs and advance the revision once per match. Each round's
`teams_view=summary` wave checks the graph, scores and propagated winners
for every tournament. A 3–0 final closes the tournament at revision 4 or 64.
Before cleanup, verify both minimum and maximum database revisions match this
value. The targeted, scale and write-burst setup paths also read and validate
the graph after lock without issuing a second seed request.
Any unexpected conflict fails the wave. Do not manually seed this fixture.

Read the step summary for HTTP attempts, errors, retries, latency
and successful attempts per second by phase. Status zero means the harness
recorded no HTTP response. The transport column counts each recognized HTTPX
exception type, groups unknown transport exceptions under `OtherTransportError`
and reports the mean and maximum failed attempt durations in milliseconds
and the last failure's offset from phase start in seconds. No exception messages
or request details are published. The p95 and p99 include failed attempts.
Completed phases count failed attempts followed by a bounded retry.
Interrupted phases leave retries unknown.

Lifecycle GET requests can retry a transport error or HTTP 503 up to eight
times. Ready Vote can retry up to eight times only after an explicit HTTP 503.
A failed score request stops the wave after already active reports finish.
Never replay a score report or treat a database count as proof of a missing
response. A committed result can outlive a lost response, and
other matches in the same wave can finish concurrently. Keep the failed
run as evidence and use a fresh disposable run to verify any correction.

The API columns use only `request_perf` rows observed during the matching
phase. Workers log every sixteenth completion plus triggers such as slow
requests, profile cache fallbacks and 5xx responses. Read these columns as a
diagnostic sample. Use the client counters above for all attempts.
The first column counts retained rows, 503s, other HTTP errors and discarded
records. The next two show p95 checkout wait, connection hold, SQL duration
(all in milliseconds) and SQL statement count across the sample and its 503s
respectively. Missing percentiles are unavailable. A failed phase still
reports observations through interruption. Late logs may miss that window.
The adapter drains private API stderr without saving it, rejecting oversized
lines above 16 KiB, invalid numeric samples and rows beyond 50,000 per phase.

Require both waves to pass, including the independent before-cleanup database
counts, seven roster members per team, release of all player commitments,
successful harness cleanup and zero residual rows in the checked
fixture tables. Each wave also reports sampled API CPU, RSS and PostgreSQL
connections and lock waiters. All processes share the runner.

## Full-wave diagnostics

By default the full wave reorders existing reads. Each successful lock can advance up
to four detail reads for its own tournament while peer locks remain
outstanding. Check the same team and member counts as in the later detail
phase and skip only those validated users there. The first viewer stays
in the later phase for the roster check. The lock HTTP totals include
these reads. Use the separate lock POST intervals for client lock latency.
The API lock sample excludes the detail reads. The separate read
intervals show overlap with outstanding client calls. They cannot establish
simultaneous SQL execution.

After all lock POSTs and their reads drain, `mixed_control_detail` repeats
each validated `mixed_lock_detail` GET once with the same viewer, tournament,
client, retry policy and full roster checks. Once this replay drains,
`mixed_compact_detail` repeats the same reads using the site's detail query
`?participants_limit=0&participants_offset=0&workspace_view=detail&teams_view=summary&include_current_user=false`.
Both check the 500-participant total without participant rows or current user.
Require the requested tournament's ready bracket at revision 1 with 64
distinct teams in seed order, empty member arrays and no matches in the
compact response. The full response still requires 448 members.

With `compact_overlap=true`, the full wave uses the same compact query and
checks for both `mixed_lock_detail` and its single `mixed_compact_detail`
replay. Require the summary to say `Compact overlap enabled`. The smoke
wave, lock POSTs and terminal checks stay unchanged. All 10,000 viewers
still undergo full roster validation after lock. For N overlapping reads
(0–76), lifecycle totals therefore include N extra GETs and exclude the N
compact replays. The default excludes 2N replays. Both modes issue 10,000
full roster reads and 2N additional requests across these windows before
retries. N varies with lock completion. Zero overlap gives no comparison.

All replays preserve the original start order and wait at least the original
gap from the preceding actual launch. A late launch shifts later reads.
Check launch lag and sampler and GC overlaps across the measured windows.
Each replay counts physical requests outside the lifecycle HTTP totals and
reports p95 decoded response body bytes for successful 200s. The compact
comparison also reports this size during lock, excluding POSTs. Compression
can change bytes on the wire. Failed validation or exhausted retries stop
the run. Replays extend wall time and may warm caches for later phases.

For these three markers only, the disposable test API returns numeric timings
on successful workspace GETs. Response headers bind timings to each read
without recording a correlation ID. Compare the paired sample size with
the number of validated reads. A retry or missing or invalid timing on
either side excludes that pair from the timing comparison. The validated
intervals still include retries. Zero timed pairs provide no API comparison.
API time ends at response start. The difference from HTTP time also covers
queueing before middleware, body delivery and driver scheduling. SQL,
connection hold and workspace stages overlap. Compute paired differences
before taking percentiles. The default compares mixed minus full control,
then full control minus compact. Only the opt-in run compares compact
reads during outstanding locks with the same viewers' compact replays.
Use that within-run comparison to limit runner differences. Cache warming
and scheduling effects can still affect the result.

### Profile coverage and resource windows

Only the full hosted wave rotates profile targets. Require 10,000 distinct
viewers and 8,960 distinct targets in each of the teammate and opponent
phases. Each roster member sees the next teammate in a seven-player cycle
and the same slot on the opposing team. Each of the remaining 52 viewers
per tournament sees one player from each side of an opening match. The
zero-based viewer position selects the match modulo 32 and slot modulo 7.
Detail supplies the seeds. Verify every pair against the first validated
bracket. Preserve the same target on retries and check every returned
profile identity. Mixed rounds reuse these pairs. The terminal wave still
checks completed detail and summary together, then conditional summary
and opponent profiles. Compare the changed profile workload separately
from older runs with fewer distinct targets.

For each dedicated and mixed profile phase, compare sampled HTTP 200
responses by explicit profile events. `miss+build` saw a build after a
miss, `miss+hit` saw a subsequent hit, and `direct hit` saw only a hit.
These events do not prove lock ownership. Read p95 completed pool holds
and SQL statement counts alongside sample sizes and unclassified totals.
Fallback triggers bias the sample toward builds.

Compare CPU windows with the matching phase's successful attempts/s for
join, publish, lock, post-lock detail, both profile phases, mixed rounds and
terminal reads. Use validated throughput and launch lag for each initial
bracket step. Each CPU field gives a time-weighted mean, valid versus
whole interval counts and covered seconds within the monotonic window.
Exclude straddling intervals, missing counters, resets and changes to a
process group's visible membership. A short phase can have no complete
interval. Treat unavailable values as unknown. Observed zero is valid.
Per-core busy includes steal, which is also shown separately. API,
PostgreSQL and worker CPU cover visible processes only. Each 100% uses
one core. Driver process CPU seconds include runner threads and overlap
host CPU. Use the 250 ms driver loop timer's p95 and maximum delay to
check generator pressure. Only callbacks inside the window count. A
window without a callback reports lag unavailable. Never add overlapping
CPU measurements.

Both hosted waves collect the local process and kernel counters on one
worker thread per sample. Each available `/proc/net/tcp` and `/proc/net/tcp6`
table is read once for all socket states and the local HTTP, API, PostgreSQL
and Redis port counts. PostgreSQL waits, queue reads, CPU observations and
sample publication stay on the event loop. Sampling is serialized. On
cancellation the adapter drains the worker and discards the cancelled
result. The production QA sampler keeps its existing defaults.

In the full wave, compare sampler and driver event-loop garbage collection
durations (p95 and maximum in milliseconds) with the 250 ms timer. Use
only complete intervals inside the same window. The adapter retains the
latest 4,096 sampler intervals and up to 4,096 completed event-loop
collections per window. For bracket steps, each
positive launch delay spans its scheduled start to its actual launch.
Count it once for each kind of activity it overlaps, even if several
samples overlap. A delay can overlap both kinds. Coincidence alone does
not identify the cause. These diagnostics never change pacing, pressure
thresholds, validation or abort decisions.

Before and after the lock wave the adapter compares three read-only
assignment guards on the published and locked fixtures. Require 448 distinct
members and agreement on conflict absence before lock and presence after
lock. Each triple shares one repeatable-read snapshot. Execution order
cycles through six permutations. Widths 1, 5, 10 and 20 have 6, 2, 1 and
1 batches respectively. Compare within the same fixture state and width.
The first batch may include compilation and pool warmup. No cache is
flushed. Measurements share the runner and include contention between
candidates. Report peak concurrent comparisons and checkout separately.
Before post-lock timings, one grouped read must verify exactly the 20
fixture tournament IDs with 448 active commitments each. Any mismatch
fails the wave. The synthetic `other` comparison repeats the locked widths and order with
the target tournament excluded from every active-commitment relation.
Expect 8,512 active commitments from other tournaments and no player
conflict. This approximates a large population without a match. Keep it
separate from first-lock measurements. Both post-lock cohorts share one
240-second timeout. A mismatch, 15-second statement timeout or 240-second
boundary timeout fails the wave. These queries measure the guard alone.

### Rollback comparisons before the lock POSTs

After the published guard comparison, verify all 20 published runs at
revision zero, 8,960 distinct roster members and no matches or commitments.
Use only the disposable workflow above. The following probes execute writes.

1. Compare two activation paths for one published roster inside a single
   transaction. A checks the original array guard before the separate insert.
   B checks intersecting users and inserts from the same materialized roster
   in one statement. Read the A/B/B/A intervals in order. Compare A's combined
   interval with B. Repeat after activating the 19 other rosters in the same
   transaction. Those 8,512 peer commitments are visible to the target
   without an extra tournament filter.
2. Read the separate `EXPLAIN (ANALYZE, BUFFERS, FORMAT JSON)` measurements
   for each population. Every timing or plan arm has its own savepoint.
   Require 448 inserted rows, roll back each savepoint and verify the peer
   counts before continuing. The summary includes estimated cost, execution
   time, buffer counts, commitment scan rows and loops, and trigger calls and
   time. The total includes the assignment check (`0041`) and period trigger
   (`0059`). Each must fire 448 times per insert. Plans and parameters stay
   private. Roll back the transaction including the peers.
3. Exercise the lock service through flush for all 20 tournaments at each
   batch width of 1, 5, 10 and 20. Each task checks out an independent
   session and preloads the parents before the batch starts together.
   Require no rebalancing or unavailable players, 448 active commitments,
   63 matches and a locked assignment at bracket revision 1. Roll back every
   session. The separate [integration test](../tests/test_platform_tournament_teams.py)
   checks each commitment against the published player and team identities.
   Compare service times separately from checkout and rollback. The elapsed
   batch series includes setup and verification. Runner process CPU covers
   the driver and in-process service. Host mean CPU uses all cores and
   includes PostgreSQL and other workloads.

After the direct comparison and after each width, a new session must see
the original published runs and initial counts. Any mismatch, failed task,
15-second statement or synchronization timeout, or 240-second overall probe
timeout stops the wave before real lock POSTs. Inspect the failed phase and
residual counts after cleanup and use a fresh run for corrections.
Rollback can leave warm pages, dead tuples and WAL. These measurements omit
HTTP, commit and post-commit refresh costs. Use the actual HTTP wave to
assess the complete operation.

### HTTP lock and bracket diagnostics

The test API also reports each real lock's first 64 cursor durations by
completion ordinal and allowlisted SQLAlchemy execution label. Treat
`other` as unclassified and compare a given ordinal only with its label.
Require a complete successful row per lock with no overflow before using
the summary. No SQL, parameters or request identifiers leave the runner.

The 10,000 initial bracket GETs alternate tournaments. After 100 warmup
calls at 10/s, each measurement step targets 14 seconds at 5, 10, 20, 30,
40, 60, 80, 100, 150 and 200 starts/s. The last 170 reads target 10/s
for recovery. All ETag and graph checks remain mandatory. Logical arrivals
follow a fixed clock with minimum spacing of three quarters of an interval.
The step summary includes mean/p50/p90/p95/p99/max for generator launch lag
and logical duration through validation, including retries. Start rate
uses first to last start. For a single deferred read this rate is unavailable.
Only the rate check needs two starts. All other guards still apply.
Validated throughput includes the final drain.
Only validated reads enter that duration distribution. Report failed and
cancelled intervals separately. API p95 samples follow the column order
above. Distinct hosted-only markers `initial_step_0` through `initial_step_11`
exclude late logs from subsequent steps, including recovery.

Stop escalation on any HTTP error, start rate below 95% of target,
validated-read p95 above one second, launch lag above 100 ms or launch lag
p95 above 50 ms. Eight consecutive starts over 100 ms late also interrupt
the current step. Drain and validate every started read, then schedule
only the unstarted suffix at 5/s under a distinct `_tail` marker. Report
these deferred reads separately from unconfirmed attempts. Run later
steps and recovery at 5/s, retaining the skipped target in the summary.
Never credit a partial, pressured or skipped rate. Require exactly 10,000
validated logical reads and zero unconfirmed across the whole phase.

Launch lag above one second fails the wave. The scheduler checks before
creating each task, and the task checks again before recording a start or
sending the GET. Pressure at 5/s, during recovery or backoff, 128 outstanding
calls at the next arrival, an unhandled read error or any step exceeding its
schedule by 15 seconds also fails the wave. A backoff step has the same guards.
For example, 2,800 reads at 5/s have a 575-second deadline. The 165-minute runner
deadline still bounds both waves and cleanup.

To abort, run `gh run cancel "$run_id" --repo "$repo"`. On failure, inspect
the last phase, HTTP status counts and reported adapter or QA source lines at
the tested commit. An interruption receives no pass credit. The harness attempts
targeted cleanup on failure. Actions discards the VM, containers, queue,
private logs and reports even after cancellation. No external cleanup or
artifact retrieval is required.
