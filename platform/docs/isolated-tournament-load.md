# Isolated tournament load

- Status: Active runbook
- Owner: Platform maintainers
- Last reviewed: 2026-12-22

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
start a fresh run on `dev` with no inputs. The following dispatch creates
synthetic records in disposable services.

```bash
repo=StrayForest/old_sparky
workflow=platform-tournament-load.yml
gh workflow run "$workflow" --repo "$repo" --ref dev
gh run list --repo "$repo" --workflow "$workflow" --event workflow_dispatch \
  --branch dev --limit 5 --json databaseId,headSha,createdAt,url
```

Select the exact run from the dispatch or PR checks. Verify its event,
attempt and head SHA. For a PR, the log's tested SHA identifies the checked
out merge commit separately from the source head.

```bash
repo=StrayForest/old_sparky
run_id='<exact-run-id>'
gh run view "$run_id" --repo "$repo" --json event,headSha,attempt,url
gh run watch "$run_id" --repo "$repo" --exit-status
gh run view "$run_id" --repo "$repo" --log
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

To abort, run `gh run cancel "$run_id" --repo "$repo"`. On failure, inspect
the last phase, HTTP status counts and reported adapter or QA source lines at
the tested commit. An interruption receives no pass credit. The harness attempts
targeted cleanup on failure. Actions discards the VM, containers, queue,
private logs and reports even after cancellation. No external cleanup or
artifact retrieval is required.
