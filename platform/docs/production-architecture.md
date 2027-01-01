# Platform production architecture

- Status: Active reference
- Owner: Platform maintainers
- Last reviewed: 2027-01-01

## Invariants

- Platform code writes only to `platformdb`, schema `platform`.
- Secrets, TLS, staging, runtimes, backups and reports live under `/opt/oldsparky/platform/shared`, outside immutable releases.
- Nginx is the only public origin listener. Application/data services bind loopback.
- PostgreSQL is authoritative for durable state; Redis owns bounded ephemeral state, locks, cache and Celery transport; R2 is not a database.
- Invite revocation, self-service join and leave, organizer participant
  changes and inactive restoration lock the tournament before lifecycle and
  capacity checks. Read-only invite lookup and bearer access make no durable
  claim, use-count or membership write.
- The self-join route dependency takes the tournament lock in a separate
  statement. Under that lock a reusable preflight reads membership, capacity
  and locked-roster state. It left joins a single `SELECT ... FOR UPDATE`
  on the requesting user and refreshes the mapped account after any wait.
  A missing tournament returns `404`. A missing or banned user or inactive
  membership returns `403` before idempotency replay.
  For a new private join by a non-owner, a fresh query after the user and
  idempotency waits reads invite revocation and expiry together with rank
  if required. The handler checks expiry against UTC time after receiving
  the row. Public and owner joins read rank only when ranks are restricted.
- Registration uses a typed `INSERT ... ON CONFLICT DO NOTHING RETURNING`
  to map the participant and database timestamps. For capacities from 1 to
  1,024 a `MATERIALIZED` CTE pairs the inserted ID with one slot ID. Its
  `CROSS JOIN LATERAL` selects the lowest free slot for the inserted row's
  tournament with `FOR UPDATE SKIP LOCKED`. The update uses that primary key
  across rescans. A duplicate locks no slot. A left join detects an insert
  with no available slot. That failure rolls back the participant, the
  `AFTER INSERT` trigger's profile access generation change and the
  idempotency reservation together, so a retry can reuse the key.
  Larger tournaments allocate sparse slots on demand. Unlimited tournaments
  skip slot claims. The unique participant key and slot table enforce admission.
- Global participation-ban mutations use the same PostgreSQL boundary. A ban
  snapshots the target user's active participation impact, locks only affected
  tournament rows in ascending ID order, then locks the user row and recomputes
  the preview fingerprint. A changed participant set or tournament state
  aborts with a conflict. Admission and inactive restoration lock Tournament
  before User, so a concurrent join either commits before the ban and invalidates
  its preview or waits and fails the final user-row check. The user row is the
  final eligibility gate; Redis does not authorize or deny participation.
- User participation-ban state is additive in the platform schema:
  `tournament_ban_reason`, `tournament_banned_at` and
  `tournament_banned_by_user_id` form a nullable, paired state. Ban revocation
  clears these fields but does not restore participant rows. Audit provenance
  uses nullable `audit_logs.actor_kind` (`user`, `system`, `deleted_user`); old
  unknown rows stay NULL and the API presents them as `unknown` rather than
  guessing their original actor.
- Ready Check is time-based. The tournament workspace sends
  `ready_check_starts_at`, `ready_check_ends_at` and a UTC `server_time` anchor;
  the browser derives a server-relative monotonic timer and changes the button
  locally at the two boundaries. The vote POST remains server-authoritative
  and validates the schedule, participant, eligibility and workflow state;
  delayed automation cannot reject a valid in-window vote. The bracket grid is
  also request-driven: the initial workspace contains the full bracket, passive
  changes appear after a manual page reload, and explicit bracket mutations may
  refetch their authoritative response. Redis remains available to unrelated
  platform services. See [the timing and bracket boundary ADR](adr/ready-check-and-bracket-boundary.md).
- Manual closure, admin override and automation freeze a regular Ready Check
  under the tournament lock. One PostgreSQL read captures eligible active,
  unbanned participants' gameplay and dream slots together. A conditional
  write fills the closed round's `profile_snapshot` JSONB once. It includes
  players whose vote may still be committing. Consumers require a persisted
  yes in that round. A profile added later cannot enter that selection.
  An empty snapshot is authoritative. NULL retains live profile reads for
  older rounds and manual fixtures. A participant DELETE trigger removes
  the user's key from that tournament's rounds, including on account
  deletion. Retaining an inactive participant preserves the snapshot.
- First lock takes the tournament, assignment run and matching finalized
  captain round in order. A single PostgreSQL array parameter selects the
  snapshot users whose tournament participation remains active. PostgreSQL locks their
  rows with `FOR UPDATE OF` on the user table in ascending ID order.
  Legacy rounds lock eligible yes voters.
  Manual fixtures lock active registrants, including later additions,
  and keep their chosen team count. After any wait a fresh query rechecks
  votes, participation, account status, bans and overlapping commitments for
  regular rounds. Filtering accounts before the wait could miss a change to
  eligibility while a vote is committing.
  This selection and the frozen gameplay feed both captain ranking and
  assignment. Display names and team names do not affect a frozen
  fingerprint. The service then locks captain entries, teams and slots.
  Only unchanged inputs and matching published rows permit reuse. It
  verifies complete, eligible teams before committing the normalized members
  and seeding the bracket in the same transaction.
- Assignment freshness reads the captain user, offer order, state and team
  for the round in offer and creation order. It retains assigned entries
  and entries with a team ID. If neither exists, the first entries up to
  the team count provide the legacy mapping. At first lock a regular
  finalized round reads these fields plus entry ID and response time in
  the same order under `FOR UPDATE`. Reuse requires the exact count and
  ordered values from the new ranking, with no response time for unassigned
  entries. One update refreshes differing assigned response times. A mismatch
  loads the locked objects for repair. Manual fixtures and sessions with
  pending or loaded entries use the ORM writer from the start.
- Publication and roster replacement flush the team objects before inserting
  members. One `INSERT ... SELECT` expands eight equal-length typed arrays
  with `unnest`, preserving nullable roles and ranks. PostgreSQL generates a
  UUID per member and supplies the timestamp defaults. An empty roster skips
  the insert. The profile generation trigger from migration `20261223_0058`
  sees every changed member in the statement.
- Reuse locks all teams for the tournament in ID order, then members in
  team ID and slot order. Fresh sessions compare each slot's player,
  position, roster and assigned roles, strength, rank and subrank against
  the validated snapshot. Sessions with pending or loaded member objects
  keep the ORM flush and refresh behavior under the same locks. A missing,
  extra or different team or slot requires full replacement. The handoff
  returns members in snapshot order. A failure during insertion, commitment
  activation or bracket creation rolls back the replacement.
- Under these locks one PostgreSQL statement materializes the normalized
  roster for the tournament and assignment run once. It counts distinct
  users and uses `INTERSECT` to check their IDs against active commitments
  overlapping the tournament period. Only a matching count and no overlap
  allow rows into the insert, ordered by user ID. An empty roster yields
  zero users and zero inserts. A roster count mismatch aborts the transaction.
  On overlap the statement inserts nothing. The service then verifies each
  existing commitment against the tournament, run and team, rejects conflicts
  and fills only missing commitments on a matching partial roster. On the
  ordinary path an unexpected insert count also aborts the transaction.
- Migration `20261226_0059` adds `ends_on` to tournaments and their catalog
  projection. PostgreSQL generates the tournament's `commitment_period`
  daterange from the [Moscow calendar rules](product-reference.md#tournament-contract).
  A composite foreign key binds active commitments to that period and
  cascades reschedules. The migration backfills active rows. A trigger
  fills omitted periods for legacy writers and clears them on release.
  The GiST exclusion constraint `ex_player_commitments_active_dates` pairs
  a singleton user ID range with the date range. It rejects overlapping
  active rows for that user, including concurrent inserts and schedule moves.
  Rescheduling and reactivation lock the tournament and affected users in
  ID order before checking for conflicts. [Admin roster corrections](adr/admin-roster-control-center.md)
  synchronize only the affected tournament's commitments and preserve the
  user's other disjoint dates. The viewer's workspace selects
  one overlapping commitment in period and ID order and includes its ID
  in the ETag. See [rollback compatibility](production-rollback-runbook.md#preflight-and-smoke).
- Public media rendering is one-way `R2 -> CDN -> browser`; the API does not proxy media object bytes or fall back to local-disk reads.

## Request and data flow

```text
Browser
  -> Cloudflare (DNS, edge TLS, cache, WAF, Turnstile)
     -> HTTPS Full(strict)
        -> Nginx :443
           -> Next.js standalone 127.0.0.1:3000
           -> FastAPI/Gunicorn 127.0.0.1:8010
              -> PostgreSQL 127.0.0.1:5432
              -> Redis 127.0.0.1:6379
              -> Celery worker through Redis
              -> R2 S3 API for prepared-media mutations

Browser -> cdn.old-sparky.com -> Cloudflare cache -> public R2 variants
```

Each Next.js process caches public home cards with formatted dates for 300 seconds. Hits render synchronously. Cold and expired requests share one anonymous `/api/v1/content/home` read through Suspense with a five-second timeout and no Next.js data cache. Failures leave the cache empty. Only display fields and the ribbon flag computed at render time reach the feed client component.
Nginx passes through `public, max-age=300, stale-while-revalidate=900` only when the upstream returns that exact policy on a `200` GET or HEAD to the bare URI.
Nginx defaults to `no-store` and always uses it for requests with `Cookie` or `Authorization`, responses with `Set-Cookie` or `Vary`, and `X-CSRF-Token` in either direction. Proxy caching stays off.

For the anonymous, unfiltered first nine tournament cards, each Next.js process shares one in-flight request with a five-second timeout. The fetch omits credentials and bypasses the Next.js data cache.
The process holds a successful page for 15 seconds. After expiry callers wait for a fresh read. Failures leave the slot empty. The browser reuses the initial page and paginates only while its query matches the selected filters and sort. Future registration and start times within 240 px of the viewport share one clock. It stops in hidden tabs and refreshes from wall time when the tab or a label returns to view.

The API validates ranks and decodes the cursor for the selected sort before looking up normalized public filters, sort, limit and cursor in Redis. On a miss one worker reserves the `platform:tournament:list:v1` key for two seconds.
It releases the database connection before caching the response for five seconds. Only the worker holding the current reservation can publish or remove its marker.
Other readers wait without a database connection. A Redis lookup error or the 500 ms deadline sends them to PostgreSQL without publishing.

Nginx emits `public, max-age=5, s-maxage=15, stale-while-revalidate=30` for GET and HEAD on the exact catalog path. The [Cloudflare production checklist](cloudflare-production-checklist.md) covers anonymous `MISS` then `HIT` and `DYNAMIC` for `__Host-old_sparky_session` or `Authorization`. Personal `/tournaments/mine` responses remain private and uncached.

The catalog list path reads the rebuildable PostgreSQL
`tournament_list_read_models` projection. Its rows contain the card fields,
organizer metadata, participant count and locked-roster flag, so the hot read
does not join profiles or aggregate participant/assignment rows. PostgreSQL
remains the source of truth. The read query applies indexed filters,
keyset predicates and `LIMIT + 1` to derive `has_more` without an exact
total count.

Tournament, participant, workflow, profile and media mutations refresh
catalog cards in separate best-effort transactions after commit. For a single card, SQLAlchemy caches the compiled `INSERT ... SELECT ... ON CONFLICT`
statement and binds the tournament ID on each execution. PostgreSQL reads current source rows and timestamps. An older source `updated_at` cannot
replace a newer card. A missing tournament contributes no rows and the foreign key cascades deletion. Organizer-wide refreshes use the same fields
and timestamp guard. The Alembic backfill and bounded repair service can restore the projection after an interrupted refresh.

Match writers check manager access before taking the tournament row lock, refresh the ORM state and recheck access. The last three indexed bracket slots
distinguish a [sole final, two semifinals or an earlier round](product-reference.md#tournament-contract).
When a later round exists, reopening a result requires an unplayed destination linked by source match ID.
Winner propagation, commitments, audit and revision commit together. The default response returns the committed match and round context.

Migration `20261231_0062` adds a nullable semifinal format and stores the round default beside each effective match time. A differing time or explicit override
preserves individual settings, including legacy schedules. Downgrade refuses distinct semifinal formats,
round defaults and explicitly cleared match times even after the round default is removed.
Round schedule PATCH locks the tournament then slots in sequence order, checks neighbors and commits one revision.

The board requests `?return_bracket=summary` on match schedule PATCH and report POST. Round schedule PATCH always returns the summary. After validating
the edit, the API negotiates encoding, flushes changes and runs two ordered selects for matches and teams under the same lock. It encodes the graph before commit,
then returns it with `Cache-Control: private, no-store` and no ETag. Terminal capabilities reflect completion. Shared caches never store manager responses.

The board replaces the graph and clears its GET validator only at the next revision for the same tournament.
A legacy response, invalid graph or conflict triggers one summary GET. The board ignores stale reads and never resubmits an edit.

Only `detail` and `bracket` include Ready Check data. Authenticated workspace preflight uses `json_array_length` for the eligible count, leaving player IDs in PostgreSQL.
Authenticated workspace and conditional reads join the viewer's unique slot. The response and ETag include their team key and substitute flag. The shared bracket contains neither.

The site requests `workspace_view=detail&teams_view=summary`. After registration closes, it reads ordered team columns without matches or roster members.
The default detail view retains full rosters for existing clients. The two representations use distinct validators. Both `detail` and `bracket_board`
include a registration preview after workspace authorization, even when `participants_limit=0`. It selects the first five active participants by
creation time and participant ID. A viewer among those five receives one additional entry for immediate replacement after a successful withdrawal.
An empty count skips the preview. Otherwise the preview statement checks the participant generation captured with the count. A change triggers
the bounded workspace retry with fresh authorization before media lookup or cache publication. The active participant index scopes the tournament
but lacks creation order, so ranking may scan all its active registrations. Only five or six rows proceed to the profile join.
Only user IDs and ready avatar URLs leave the projection. Media resolution uses one batch and prefers the 128 px variant. The shared public snapshot
contains at most five entries. Conditional reads follow the workspace version, so an avatar-only change may require an unconditional read.

The team directory requests `GET /api/v1/tournaments/{slug}/bracket?teams_view=full&team_id={team_key}`.
The selected team has no matches or global seed. Unknown keys return no teams. Rank, captain and reserve flags come from roster slots, names and media from live profiles.
After bracket and invite checks, current session roles and membership authorize roles and heroes only for active players, the organizer and admins. The member
query joins the card's source round and yes vote, falling back to live gameplay. Shared graphs and bearer access alone never include these fields.
Signed-in ETags hash the authorized selection including live values. Selected rosters and compact detail bypass full-graph caches and recheck tournament version.
Profile cards require separate authentication. Registration loads identity and gameplay concurrently and prewarms CSRF. After local validation, creation starts the
same single-flight token read alongside the final invite check. Known conflicts block submission. Creation enforces uniqueness even if that check is unavailable.
The [browser measurements](../performance/README.md#tournament-request-and-rendering-diagnostic) separate feedback from completion and navigation.

After a match mutation the API refreshes the catalog card. The next authorized viewer read builds only the requested bracket summary, full
bracket or detail projection for that revision. Cold summary requests select ordered match and team columns without loading match or team ORM entities,
members, report notes or profiles. On private bracket reads an organizer or platform admin has independent access, so the handler skips the extra
participant lookup for those viewers. Each API event loop shares in-flight reads only for the same tournament, representation, revision and response
type. Waiters release their database connection and validate their own copy of the JSON. Managers bypass this path. A cold build rechecks the PostgreSQL version
before sharing or caching bytes, and Redis rejects older writes. A concurrent score change discards the build for all viewers. Each viewer rechecks session,
visibility, membership and invite validity in a new transaction before evaluating validators or sharing another build. Invite-bearing requests
bypass the public workspace snapshot and incur the bearer rate limit once per request. A second interruption uses one uncached,
read-only PostgreSQL repeatable-read snapshot for authorization and response without locking the tournament row or publishing snapshot data.

Roster and status changes refresh their selected projections eagerly after commit. Publication and lock build teams, workspace detail, bracket summary
and full bracket together. Ordered team and match columns feed the shared serializers. The member query reads slots in team and slot order, pairing
roster rank and role with live user and profile names. Avatar URLs use the same batched media descriptors and fallback rules as an uncached read.
Summary-only refreshes skip members and profiles. Shared projections carry no manager privileges. Profile access and catalog refreshes remain separate.

The refresh discards a build if the PostgreSQL version changes or the tournament disappears during collection. It releases the connection before
encoding the projections and awaiting Redis. A nontransactional pipeline batches multiple writes, each with its own revision check. A newer cached
revision wins independently for each key. A failed write leaves successful writes intact. After a partial failure or outage the next authorized reader
rebuilds missing or stale data from PostgreSQL. Cache failure cannot undo the committed mutation.

Request logs sum `redis_read_model_set_ms` across write events. The first
key's event carries the elapsed batch time once, including failed attempts.
Each key retains its own outcome. The lifecycle pipeline timer already covers
the shared wait, so the two measurements overlap.

Standalone `GET /api/v1/tournaments/{slug}/bracket?teams_view=summary` negotiates
gzip after authorization. Identity and gzip share a weak structural ETag
and send `Cache-Control: private, no-cache` and `Vary: Cookie, Accept-Encoding`
on both 200 and 304. A matching validator skips graph loading and compression.
Gzip level 1 applies from 4 KiB, or below that threshold when identity is
forbidden. The summary carries each team's `captain_id` and aggregate strength.
Member lists stay empty. The response omits player profiles, invite codes
and session tokens. Each API process can reuse up to 32 compressed public
viewer summaries of at most 128 KiB each before compression. Reuse requires
byte-identical JSON after the current authorized read. Managers and private
graphs bypass this cache.
The full roster and workspace paths retain their existing encoding. The
external tournament lifecycle client requests `Accept-Encoding: identity`,
so its response byte counts cannot establish a browser's gzip savings.

The public and personal catalog serializers use a compact card DTO rather than
the detail/workspace DTO. Description, invite, automation and workflow fields
remain available only on detail-oriented responses, reducing Redis payload,
edge payload and browser parsing work without changing authorization.

### Catalog plan evidence

On 2026-09-01, a disposable 20,000-row projection fixture was used for bounded
`EXPLAIN (ANALYZE, BUFFERS)` checks. The default public page used
`ix_tournament_list_public_created_at_id` without a sort (about 0.083 ms);
participant-desc sorting used its projection index without a sort (about
0.062 ms); the organizer `/mine` path used
`ix_tournament_list_organizer_created_at_id` without a sort (about 0.197 ms);
and lower-name search used a bitmap scan on the trigram index
`ix_tournament_list_name_lower_trgm`. These are plan-shape checks on a
disposable synthetic fixture, not production latency SLOs. Re-run them against
production-sized data before changing index or projection strategy.

The platform connects directly to PostgreSQL with explicit API and worker pool
limits within the ordinary connection budget. Reads with optional authentication
validate the session in their request transaction and skip `last_seen_at` writes.
Ready Check state and tournament profile GETs require authentication. A
scoped player card uses one PostgreSQL session lookup with current roles for
both the membership guard and the handler. It ignores cached roles. A denial
evicts invalid sessions or superseded roles from the optional cache. Missing
and invalid sessions still go through the anonymous guard, so malformed invite
codes and unknown tournaments retain their error priority.
Both GETs release the request connection after membership and role checks,
before the conditional `last_seen_at` transaction. Ready Check then reacquires
a connection for its preflight. Profile cache misses can load access and
profile data without holding a second connection. Mutation handlers retain
their transaction locks.

Authentication reuses up to eight SQLAlchemy statements by email verification
policy and projection (session and user with or without roles, session ID for
optional authentication, or user ID for a Ready Check vote). Each execution
binds the request's token digest and UTC lookup time as `auth_token_digest`
and `auth_now`. Even an existing optional session cache hit requires a fresh
PostgreSQL check for invalidation, expiry, active status and any required email
verification. A missing session evicts that entry before the full role lookup.
Statement reuse adds no result cache and leaves roles and permissions unchanged.

When the private tournament read guard checks membership, it binds the viewer
and slug as `membership_user_id` and `membership_slug` on each execution.
Its left join reads visibility, organizer, participant status and profile
access generation again, including after withdrawal. Eligible workspace reads
still check membership in their own preflight. If a Ready Check vote takes the
tournament lock to close registration or create a round, it rechecks the voting
window and reads participation, profile and roster flags again under lock
before resolving the active round.

The tournament profile pipeline and the post-commit join update use the
API's bounded Redis pool. The pipeline reads access metadata, viewer and
roster membership, and profile bytes in one round trip. Access requires a
matching PostgreSQL generation or a fresh database snapshot. After access
checks, an empty profile key from a successful pipeline saves one Redis
`GET` before the single-flight lock. The lock owner still checks the key
again to catch concurrent fills. An unavailable pipeline falls back to the
database for access and retains the initial profile cache check.

After authorization, one PostgreSQL query reads the current captain name, contacts, visibility flags, banner ID, removal preference and frozen gameplay.
Cold builds, expired lock waits and Redis outages include live profile and media in that query. Cache hits drop unlinked banners and rebuild the card if the active asset differs.
Snapshot and yes-vote lookups bind the same tournament and player. Published or locked assignments identify the source Ready Check. Earlier reads use the latest round. Missing votes or snapshots retain live gameplay.

The builder releases its connection before caching and answers from its own read even if a newer revision wins. Missing profiles return 404 and use a short negative cache only for absent keys.
Shared bytes omit snapshots and private assignment inputs and set Discord and Telegram to null. The [tournament card](product-reference.md#tournament-contract) overlays frozen gameplay and current permitted contacts.
Rollback and database restore purge and verify `platform:profile:read-model:v1:*` within the profile access purge limits.

The editor sends `X-Profile-Owner`. A mismatch with the authenticated user returns HTTP 409. Legacy clients may omit it. Personal edits apply supplied fields only under the shared user lock.
Contact and gameplay saves skip catalog refreshes. Owner reads share one serializer. Profile audits omit both handles.
Migration `20261228_0060` stores hidden Discord values in `hidden_discord_account` and keeps the legacy column null through rollback. Downgrade refuses to discard contact settings or retained team avatars.

Migration `20261228_0061` defaults `player_profiles.banner_removed` to false for existing and new profiles. Under the profile lock, deletion sets the flag even for bundled art. Only attaching a ready upload clears it.
Keep the migrated schema on rollback. Downgrade refuses to discard removal preferences. The `0060` app cannot record new removals and its worker leaves the flag unchanged, so active assets take precedence on all reads.
The `0059` worker cannot clean up replaced team avatars after the grace period. If players uploaded team avatars, restore cleanup through a compatible forward release and verify media reconciliation.

Migration `20261223_0058` groups inserted or deleted roster members by
tournament using PostgreSQL statement transition tables. Each statement
updates the affected tournaments in ID order and advances each profile
access generation by the number of changed members. Member moves retain
the row trigger for the old and new identities. Updates that leave both
identities unchanged leave the generation unchanged.

The authenticated SSR bootstrap path is intentionally smaller than the full
`/users/me` account snapshot. `GET /api/v1/auth/bootstrap` returns the
identity, status, roles, credits and avatar fields needed by the global layout;
profile, Steam, password, quota and other account details remain owned by
`/api/v1/users/me`. PostgreSQL/authentication remains authoritative. The
bootstrap service may reuse the versioned profile read model for media fields,
with a database fallback on a cache miss; it does not cache authorization or
account-security decisions. The web server uses this endpoint for the global
layout and requests the full user snapshot only from account-owner surfaces.
The current development candidate reads that profile model with the process-local
shared Redis pool and checks the cache before taking the single-flight lock.
Absent profiles use a versioned 60-second negative sentinel in the same cache
envelope; profile writes and profile creation paths invalidate the entry after
commit. This candidate remains unmeasured against the retained production
baseline until the reviewed A/B is run.

The tournament detail and bracket server-rendered pages pass their internal
workspace reads through a server-only, per-process FIFO admission queue. It
allows 24 active reads, holds up to 128 pending reads for at most five seconds,
and maps queue saturation or expiry to a typed `503`; request cancellation and
workspace fetch behavior remain unchanged. The browser page uses the shared
workspace API function without importing the scheduler. This bounds only
server-rendered internal reads; it is not an authorization decision or a
database-wide limit. The gate and client-bundle boundary are covered by the
web-hermetic contract in [test-suite governance](test-suite-governance.md).

The full account-owner `/users/me` response uses a versioned, 60-second Redis
read-model for supplemental profile/security-display fields. The small monthly
quota count is refreshed from PostgreSQL on each cache hit because it is
derived from tournament rows and must remain current across maintenance or
backfill writes. The authoritative auth dependency still validates the session
and supplies roles, status and credits from PostgreSQL. Cache invalidation
follows the relevant profile, identity, password, credit, role and
private-tournament writes; Redis is never an auth or authorization authority.
The account read-model uses the existing per-user key with a v2 envelope whose
JSON body is an array, so the previous object-only reader treats it as a miss.
Each cache miss atomically reserves a random generation in that key; a writer
may publish only while the same generation remains present and its revision is
not older than the cached one. Invalidation deletes the key, which makes an
in-flight writer's generation check fail. New readers never serve v1 or
malformed envelopes: they rebuild from PostgreSQL and replace them with a v2
reservation. During rollback, the previous reader treats v2 arrays as misses
and returns its PostgreSQL-built response; old writers may cause cache churn,
but the v2 reader rejects their object envelope on the next read. Cache writes
for `/users/me` happen only after its `UserResponse` and fresh monthly quota
have been materialized and the request's database connection has been
released. Redis read or write failures still leave PostgreSQL authoritative;
failed reservation skips warming because there is no generation to guard.
The diagnostic outcome `miss` means the request built its response from
PostgreSQL; it does not certify that the cache write was accepted, since an
invalidation or newer generation can reject that write without affecting the
response. The per-request timing event retains the attempted Redis SET wall
time when the write raises or is cancelled, and route cleanup records it even
if final connection release raises. This diagnostic timing does not change the
response or exception behavior.

Authentication routes use a shared human-verification trust grant for the
browser after a successful Cloudflare Turnstile Siteverify call. The grant is
an opaque HttpOnly cookie backed by a Redis key with the configured
`PLATFORM_AUTH_HUMAN_VERIFICATION_TTL_SECONDS` TTL (900 seconds in the
baseline); it never stores or replays the one-time Turnstile token. Password
login, registration and password-reset requests use the same grant, so only
the first challenged operation calls Siteverify. Steam OpenID and the optional
Google authorization-code flow use provider-bound, single-use state and their
own rate limits; they do not start a second Turnstile widget. The grant is
fixed-term, not refreshed on reads; a missing/expired Redis record requires a
fresh Turnstile check, while a Redis lookup failure fails closed. Rate limits
and account cooldowns remain independent protections.

Hot authenticated reads are instrumented with separate
`pool_checkout_wait_ms`, `pool_connection_hold_ms`, `db_sql_ms` and request
duration signals. The workspace preflight materializes a frozen primitive
snapshot from a column-oriented query rather than hydrating ORM entities. A
route may release the SQLAlchemy session immediately after materializing its
response model, before Redis, ETag and response serialization work; dependency
teardown remains idempotent. These are runtime changes under review, not a
claim that the retained production baseline has already changed.

For [isolated tournament load](isolated-tournament-load.md), the first
roster lock labels selected SQL statements with fixed execution options.
These identify the assignment run, frozen snapshot, user locks, eligibility,
captain entries, teams, members, commitment activation and match locks.
The single `activate` label covers the roster count, date check and
conditional insert together. Unlabelled work, including
automatic ORM flushes, stays separate. The labels carry no SQL text,
parameters or identifiers.

The [isolated comparisons](isolated-tournament-load.md#full-wave-diagnostics)
keep read-only outer join, intersection and array checks separate from
activation. The rollback-only activation baseline uses the array check
labelled `guard` before a separate insert. Only that baseline produces
separate check and insert timings. Guard timings alone cannot establish
end-to-end lock latency.

Organizer roster lock and admin fixture team generation share two active slots
per API worker loop. Up to 20 cookie-bearing requests wait FIFO for 10 seconds
before checkout and fresh session and role checks. A full queue or expired wait
returns `503` with `Retry-After: 1`. The queue never cancels or replays admitted work.
For already locked fixtures, the route builds the response and closes the session
without committing. This releases row locks and the connection before the slot.
Slots release before response send. Reads and scheduled automation run independently.

The separate per-process authenticated-read A/B is disabled by default. When
enabled, it caps cookie-bearing GET/HEAD reads before checkout with a typed
`503` on overflow. Authorization and pool limits still apply. Pre-ping defaults
on and Uvicorn loop/HTTP to `auto`. Experiments can vary these and pool size.

Tournament router policies are route-scoped. Public catalog and `/mine` do not
resolve private-read, write-serialization or invite-claim policy dependencies;
private child GETs and the exact protected mutations declare the corresponding
policy locally. This keeps policy ownership explicit and avoids a policy
database checkout on a cached public catalog hit.

PostgreSQL sessions use stable `application_name` labels for API, worker, QA,
observer and maintenance processes. Origin load evidence aggregates current,
maximum, average and last connection counts per label. The external observer's
`pg_stat_statements` snapshot includes all normalized application queries except
its own diagnostic reads.

### Loopback HTTP

Each [Nginx](../deploy/nginx/deadlock-platform.conf) worker keeps up to [32 idle connections](https://nginx.org/en/docs/http/ngx_http_upstream_module.html#keepalive) per loopback upstream (`platform_api` and `platform_web`). Connections close after three idle seconds or 64 requests.
Public proxy locations explicitly use HTTP/1.1 and [clear the upstream Connection header](https://nginx.org/en/docs/http/ngx_http_proxy_module.html#proxy_set_header) to allow reuse across client requests.
The release renderer separately pins the readiness location and the private `127.0.0.1:8443` listener.

## Component ownership

- Next.js owns presentation, responsive behavior and browser API calls. It does not own authorization or tournament transitions.
  Shared header and footer links to public pages, including the brand,
  enable Next.js prefetching on focus, mouse entry or touch start. Changing
  the pathname or destination clears that intent in the persistent layout.
  Account, admin and tournament creation links keep prefetching disabled.
  Draft and external links use native browser navigation.
- FastAPI owns HTTP schemas, authentication context and adapter orchestration.
- Domain/services own permissions, workflow invariants and concurrency rules.
- SQLAlchemy/Alembic own persistence and expand/contract schema evolution.
- Celery owns image processing, assignment compute, reconciliation and
  external refresh work that must not block HTTP. Existing Redis transport is
  split into high/default/low queues with prefetch-one and late acknowledgements
  so workflow work has priority over cleanup/refresh backlog.
- Nginx owns origin TLS, proxy limits, cache headers and browser-hardening headers for HTML, API, static and error responses.
- Cloudflare owns public DNS/edge TLS/HSTS/cache/WAF/Access. Edge controls never grant an application role.

## Runtime identity and credential boundary

- Next.js runs as `oldsparky-web`, FastAPI as `oldsparky-api`, and Celery as `oldsparky-worker`; each has a private primary group.
- `/opt/oldsparky/platform/shared/.env.platform` is the root-owned canonical operator source and is not readable by runtime identities.
- Deployment renders least-privilege service inputs under `/opt/oldsparky/platform/shared/env/`; each unit loads only its own runtime env.
- The web runtime receives no database, session-signing, R2 secret, mail-delivery, Turnstile secret or OpenAI credential.
- API and worker share only the `oldsparky-media` supplementary group required for media staging. Worker scratch space and web cache remain service-owned.
- systemd process visibility is restricted with `ProtectProc=invisible`; runtime scripts fail closed if a service is started with the wrong service identity/environment contract.

## Media boundary

Uploads stream into bounded private staging. The worker decodes, validates, normalizes and re-encodes WebP variants, writes immutable R2 keys, commits metadata and removes staging. Public R2 contains no new originals. API serialization builds CDN descriptors from committed media rows and makes no render-path S3 read.

The authenticated `/api/v1/profiles/me/team-avatar` routes share personal avatar limits. Only `profile_team_avatar` targets `player_profiles.team_avatar_asset_id`. The media service uses `profile_avatar` for image preparation, validation and cleanup keys. Asset IDs separate the files. Replacement and deletion lock the profile before its assets. Workers reload the locked processing row so an intervening unlink wins.

FastAPI exposes no `/api/v1/uploads/*` media-serving route and has no uploads `StaticFiles` mount. Normal runtime storage has no object-read API, R2 `get_object()`/`Body.read()` proxy path or R2-to-local-disk read fallback. Historical `avatar_url`, `banner_url` and `cover_url` fields remain only as API/data-migration compatibility fields; runtime resolution ignores their stored values, and only ready `MediaDescriptor` URLs can reach public serialization. Legacy upload-URL parsing and object mutation helpers are migration tooling for existing data only and must not become browser delivery paths. Physical field removal requires a reviewed API/schema migration after data and consumer inventory.

## Trust boundaries

- Only managed Cloudflare ranges may supply `CF-Connecting-IP`; FastAPI accepts proxy headers only from loopback.
- Cookie mutations require application CSRF controls even behind Cloudflare.
- Anonymous public response DTOs are explicit schema allowlists: account/contact email and Steam authentication identity do not cross the public-profile boundary, while participant moderation note, moderator identity and moderation timestamps are restricted to the organizer-management DTO.
- Invite-only summary/workspace/roster/matches/bracket reads require a valid
  bearer code, active participant membership or explicit organizer/admin
  authority. Retained `withdrawn`/`disqualified` participant rows grant no
  access without a valid code and never authorize profile/workflow/manage
  surfaces.
- A valid nonrevoked, nonexpired invite code is an unlimited, non-consuming
  bearer read capability only for the exact summary, workspace, participant,
  matches and bracket GET routes. FastAPI's matched route template is checked
  against a closed allowlist; profile/workflow/manage reads and all writes do
  not inherit bearer access. Direct bearer attempts use an HMAC-derived
  IP/code Redis bucket and fail closed when Redis is unavailable. Workspace
  serialization omits default invite discovery and echoes only the exact
  validated presented code; legacy invite usage counters remain
  non-authoritative compatibility fields. The shared raw-code validator also
  gates custom tournament creation and code-status lookup (10–24 ASCII
  alphanumeric characters, uppercase canonical form) without lossy cleanup;
  malformed values return a generic `422` before persistence. Bracket reads
  complete current authorization and rate-limit checks before any `304`.
  Shared bracket ETags cover structural state. Signed-in selected-team
  ETags also hash the currently authorized roster representation.
- Ready Check timing is carried by the authenticated/eligible tournament
  workspace response and is not an authorization grant. The browser timer is
  presentation-only; the vote transaction checks server time and all durable
  eligibility/workflow rules, and the worker may remain responsible for
  timeout/no-show and later workflow side effects. The explicit Ready Check
  state read remains available for workspace, organizer/admin and recovery
  flows, but it is not polled to discover a known timestamp.
- R2, DB, mail, session and Turnstile secrets are backend-only and are not present in the web runtime environment.
- The public media bucket and private backup bucket/tokens are separate.

## Release and recovery

GitHub builds an immutable archive containing app bytes and verifies its
source/provenance. A fixed, installed C host-tools generation owns dispatch,
receipt validation, routing, install and rollback; it does not execute
controller scripts from the target archive. Before any production mutation,
the exact target archive and the original immutable E baseline archive pass
separate acceptance runs in CI against isolated `platformdb_test` and Redis.
Each produces an independently archive-origin-bound receipt; trusted C
verifies both and persists root-owned mode-0600 copies under
`shared/candidate-acceptance/<slug>/<receipt_sha256>.json`.

Under the canonical release lock, C writes durable transaction state, closes
the public Nginx gate and confirms that old workers have drained before
quiescing or changing venvs, pointers or static files. Before database changes, C requires
identical single-head Alembic inventories (schema 1) or the unchanged baseline inventory
plus one direct child (schema 2). The latter requires a database-bound E receipt and proof
that E passed all journeys again on that same isolated database after P’s migration.
A [fixed recovered predecessor](deployment-runbook.md) supplies E only after fresh host
verification and authentication of its original release and failed workflow.

C starts the actual final API, web and worker with production configuration behind the
closed gate, validates required timers, then stages and reloads the exact
installed Nginx config while public access remains closed. Only a host-bound
proof of final config, service readiness, private Host/SNI probes and closed
gate permits opening the fixed public gate. Failure retains the transaction
and leaves the origin closed or restores the verified old release. Rollback
does not downgrade Alembic. See the
[`deployment runbook`](deployment-runbook.md) and
[`release-state-machine.md`](release-state-machine.md).

Before an automatic deploy or app-bearing reconciliation mutates the host,
the [temporary Cloudflare Worker](cloudflare-production-checklist.md#temporary-deployment-maintenance)
covers the apex with a non-cacheable 503. Draft retains its specific route.
Only direct production IPv4/IPv6 egress can reach the origin through that Worker.
The separate origin gate and pre-open proofs remain mandatory. After it opens,
the verified [Public and UserQA sequence](csp-live-qa-runbook.md) runs under cover.
Only matching success and cleanup authorize automatic removal. Cached old bytes
can still surface after removal. Diagnostic runs do not authorize reopening.

Candidate acceptance has ten exact browser IDs: artifact identity, anonymous
public routes and public content rendering on desktop Chromium, Pixel 5
Chromium and iPhone 13 WebKit, plus a desktop Chromium user workflow. All IDs
must pass with no skip or flake and QA fixtures must be absent after cleanup.
Archive origin and QA producer identity remain separate receipt fields. The
[`host-tools provisioning ADR`](adr/production-host-tools-provisioning.md)
continues to own host bundle generation and pin lifecycle.

Daily maintenance restore-verifies DB backups before pruning known artifacts. Off-host encrypted backup remains an operator gate until separate bucket/token and offline key-recovery evidence exist.

## Capacity boundary

The current VPS has two CPU cores and about 3.7 GiB RAM. Ready Check and the
bracket grid are request-driven: waiting users create no Ready Check network
traffic, and the `starts_at`/`ends_at` transition creates no request. The
replacement production QA is a short Ready vote burst that measures POST
latency, accepted/rejected reasons, duplicate/idempotency behavior, database
pool wait and locks, and API/PostgreSQL CPU and connections.

Additional workers, exporters, transforms, poolers or nodes require retained CPU/RSS/queue/DB evidence against the operations targets.
