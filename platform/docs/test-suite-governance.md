# Platform test-suite governance

- Status: Active reference
- Owner: Platform maintainers
- Last reviewed: 2026-11-29

The executable registry at `platform/tools/platform_verify.py` is the single source of truth for verification ownership, commands, environment requirements and CI membership. Use `list --json` when tooling needs the machine-readable registry. This document owns architecture and placement rules, not tool arguments.
For shared-filesystem inventory, resource checks and task-artifact cleanup, follow the [agent work protocol](agent-token-efficiency.md) and [storage-retention runbook](operator-storage-retention-runbook.md). Hosted CI is authoritative; never use broad cleanup globs.

For a local change-impact plan, run from `platform/`:

```sh
python3 tools/platform_verify.py impact --changed-path platform/tools/platform_verify.py
```

The planner maps changed sources to complete owners; unknown or malformed paths select the full canonical gate set. It is a test-selection aid only: it cannot skip owner gates or replace exact-SHA CI. Changes to test modules select their complete owner contour. The docs gate scans fenced Bash snippets without executing them; parser regression tests remain in `test_platform_docs` under `backend-tool-contract`, while docs-only CI runs the scanner through the docs gate.

Run focused local tests and obtain independent review. Omit duplicate local full owner runs only when mandatory exact-target hosted CI proves coverage and deployment fails closed; never change CI routes, gates or selection. Same-repository `dev` PRs confined to `platform/apps/platform_web/`
run `python-quality`, `security`, `docs`, `web-quality`, `web-hermetic` and `verification-contract`; backend/migration skip.
Fork, mixed, unknown, sensitive, `merge_group` and `dev` push routes retain full CI on the exact merged source.

## Verification layers

| Gate ID | Layer and owner | Environment | Normal trigger |
| --- | --- | --- | --- |
| `backend` | unit/integration, backend and domain owners | hermetic test PostgreSQL/Redis | local feedback + CI |
| `python-quality` | Python quality, backend/tooling owners | canonical hash-locked CI dependencies | local feedback + CI |
| `security` | dependency and repository security owners | canonical hash-locked CI dependencies | local feedback + CI |
| `migration` | persistence owners | disposable PostgreSQL only | CI |
| `docs` | platform maintainers | repository checkout; Markdown docs, project skill metadata and non-executing command-snippet validation | local feedback + CI |
| `web-quality` | web owners | Node 26.3.1 and locked dependencies | local feedback + CI |
| `draft-edge` | Draft/edge owners | Node 26.3.1; zero-dependency Draft package | path-selected syntax, pure tests and explicit `v1` static build; hosted Draft workflow still requires exact-bundle pinned Wrangler local Worker/Static Assets/DO room acceptance before credentials, complete manifest/CDN byte checks before Worker activation, and GET-only smoke afterward |
| `web-hermetic` | web owners | local/mocked API, pinned Chromium and WebKit; hosted WebKit uses the locked Playwright CLI to install browser system dependencies on an ephemeral Ubuntu 24.04 runner; auth lifecycle E2E requires the GitHub Actions identity plus isolated PostgreSQL/Redis services | hosted CI; full local run stops at the hosted-only auth E2E preflight |
| `verification-contract` | platform tooling owners | repository checkout; attested actionlint 1.7.12 | local feedback + CI |
| `release-runtime` | release owners | root test user; disposable staged checkout and local ZIP fixtures | conditional runtime-sensitive/fallback fixture route |
| `candidate-acceptance` | release and web owners | immutable target and baseline E archives; isolated `platformdb_test` PostgreSQL and Redis; pinned Chromium/WebKit with per-run Node/system and Chromium NSS trust for the generated candidate CA, while TLS stays strict; complete exact browser IDs and fixture absence proof | required before deploy, recovery-deploy, and every non-no-op baseline reconciliation |
| `server-smoke` | release owners | exact deployed SHA | deployment workflow |
| `live-public` | production operators | canonical public origin and dedicated QA identity | explicit/release workflow |
| `live-user-destructive` | production operators | marked production fixtures and mandatory cleanup | explicit operator workflow |
| `external-load` | performance operators | external generator to production origin | explicit operator workflow |

Operator storage-retention behavior is owned by `test_platform_operator_storage_retention.py` in `TOOL_MODULES`/`backend-tool-contract`; unit rendering and installation/timer wiring belong to `test_platform_verification_contract` under `verification-contract`. The isolated candidate QA fixture contract at `tools/platform_candidate_qa_fixtures_contract.py` also runs directly in `verification-contract` because the test catalog only discovers `platform/tests` modules.

`web-quality` owns the Node shutdown, SSR stream/heap, V8 source-map/process-CPU and Next root-directory contracts. It runs their fixtures through locked `platform_node.sh` with Node 26.3.1; shutdown and SSR fixtures bound watchdogs and clean detached process groups on failure. `backend-tool-contract` checks source ownership without executing those Node processes. The Next test protects the scoped `@next/next/no-html-link-for-pages` glob override; remove it after upstream patches `braces`. Run `tools/platform_verify.py web-quality` from `platform/`.

The first eight deterministic gates form local `ci`; runtime-sensitive/deploy
routes also require conditional `release-runtime`. Local `ci` never touches
production/browser; pin resolution uses full history and fails closed.

The workflow-only `candidate-acceptance` gate follows exact-SHA Security and immutable artifacts;
it is required before `deploy`, `recovery-deploy` and every `baseline-reconcile` whose authenticated
cumulative range has `cumulative_no_op=false`, independent of `runtime_required`, outside local `ci`.
Only a `baseline-reconcile` with an authenticated cumulative no-op skips candidate receipts and
performs no deployment writes. For `baseline-reconcile`, `runtime_required` controls only the separate
baseline-runtime proof; candidate receipts leave its digest empty when that proof is not required.
Each target and baseline acceptance run uses an isolated `platformdb_test` database with schema `platform`, Redis database 15 and a private TLS origin.
The generated CA is trusted by OS trust, Playwright Node's system CA and a per-run Chromium NSS database under temporary `HOME`; TLS stays strict and cleanup removes that database.
The candidate runner preserves `chromiumSandbox: true`; it copies only the exact Chromium 1228 helper from the locked Playwright browser cache through the noninteractive root-owned system Python stager into a per-run, token-marked root-owned `/usr/local/lib` directory (root:root mode `4755`, one link, traversable but not writable by the runner). Before launch it verifies the helper digest, non-root browser user, `NoNewPrivs=0` and a mount without `nosuid`/`noexec`; only the browser child receives `CHROME_DEVEL_SANDBOX`, and exact marker-bound cleanup follows browser process-group exit.
Each target and baseline job gives the locked Playwright install and acceptance helper the same explicit role-specific `PLAYWRIGHT_BROWSERS_PATH` directly under that job's `RUNNER_TEMP`. The helper requires the exact role-bound path to be a canonical existing directory before sudo, rechecks its `RUNNER_TEMP` binding and runner ownership in the privileged stager, then passes that cache to the browser child despite its private temporary `HOME`. Artifact materialization and acceptance-data cleanup use sibling directories and leave this cache intact until browser tests finish; the ephemeral GitHub-hosted job runner discards its `RUNNER_TEMP` tree at job end. `sudo apt-get` only installs system libraries and does not need to preserve the browser-cache environment. The workflow performs one pinned browser install and does not install a second copy during acceptance.
Each runner receives its job-owned PostgreSQL service ID, verifies one RFC1918 IPv4 container address and requires the connected server address and port to match; the client DSN remains loopback-bound. The authenticated P checkout supplies the acceptance harness,
fixtures and Playwright config; the target lane serves the exact target archive, while the baseline lane
serves the authenticated original E archive. They receive separate receipts. `candidate_gate` binds target SHA/slug; `baseline_candidate_gate` binds
`baseline_identity`; each binds receipt digest, outer artifact ID/digest, producer run/attempt and archive origin.
Baseline retrieval authenticates the exact original release artifact and fails closed if absent or expired.
The baseline journey suite runs against E's app bytes, while its test harness remains from the authenticated P checkout.
Before DB writes, exactly one E Alembic head must equal one target head; missing, multiple or divergent heads fail closed.
Future schema changes require evidence that E runs on P's migrated schema; a fresh baseline DB is not rollback proof.
All ten journeys must pass without skips, flakes or fixture leftovers: artifact identity, anonymous routes and
public rendering across desktop Chromium, Pixel 5 Chromium and iPhone 13 WebKit, plus desktop Chromium user workflow.
Run `./node_modules/.bin/playwright test --config tests/candidate-release/playwright.config.ts` from the
authenticated P checkout's `platform/apps/platform_web` directory; the candidate services still serve the
selected immutable archive. Before the journey reporter starts, the runner emits only a closed `stage`/`reason` pair for artifact, sandbox source/install/validation, browser environment/trust, migration, service, gateway and cleanup failures. The privileged helper accepts only one exact `OSCS1:<allowlisted-code>` line; raw helper output, stderr, paths and environment values stay out of logs. The candidate reporter stays fail-closed; failures emit at most ten fixed journey IDs, closed stage/family values, an unexpected-ID flag, optional bounded source coordinates only when Playwright's structured location path exactly matches `candidate-acceptance.spec.ts` (output contains only its basename and line/column), and one closed browser-startup reason code; raw Playwright errors, stacks, paths, URLs, DOM and cookie values stay out of logs. Auth diagnostics on a failed session GET may report only the pre-request cookie-presence boolean, validated HTTP status codes or fixed invalid/unavailable labels, and their closed status buckets for the session request and fixed-origin strict-TLS no-redirect explicit-cookie control; the reporter accepts only the exact diagnostic prefix/schema for the matching journey and discards all other worker stdout. The original HTTP 200 assertion remains mandatory. The CSP assertion compares the closed directive and source map in [the security runbook](security-runbook.md), allows only removal of the compatibility `unsafe-eval` source, and preserves enforced inline-script-blocking probes. Its pure contract runs in `web-hermetic`; web suite contracts belong to `web-quality`/`web-hermetic`,
fixtures to `backend-tool-contract`, and receipt/public-gate host tests to `backend-privileged`.
Public fixture downloads use fixed HTTPS sources with a 15-second socket timeout and a 15-second
absolute per-request deadline across connection, headers and body, with the existing byte caps. A `transport_timeout`
reason identifies socket or transport timeout; `request_deadline` identifies the absolute wall-clock bound. Failures
emit only the closed `phase=fetch-public stage=... reason=...` fields; keep raw exception text and response data out
of logs. Candidate preparation preserves its explicit refusal reasons. An unexpected exception emits only its fixed
prepare stage and allowlisted exception family; rollback failures use the rollback stage, while successful rollback
keeps the original failing stage. Class names, exception text, SQL, service addresses and fixture contents stay out of logs.
Public/UserQA remain explicit diagnostics; see the separate [auth E2E](auth-lifecycle-e2e.md).

## Backend catalog and contours

The executable [backend test catalog](../tools/platform_test_catalog.py) and
[catalog runner](../tools/platform_test_runner.py) own discovery, contour ownership,
IDs and the expected snapshot. Refresh on discovery changes from the actual static
registry payload; never hand-edit IDs, counts or digests. From `platform/`, project
the payload's snapshot and contour counts/digests with:
`/usr/bin/python3.12 -I -B -c 'import json,sys; sys.path.insert(0,"tools"); import platform_test_catalog as c; p=c.registry_payload(); print(json.dumps({"snapshot":p["snapshot"],"contours":[{k:x[k] for k in ("id","test_count","test_id_digest")} for x in p["contours"]]},sort_keys=True))'`. Copy fields verbatim and leave unchanged contours untouched. After test additions/renames/ownership changes, run this stdlib catalog check from `platform/`: `/usr/bin/python3.12 -B -m unittest tests.test_platform_backend_test_catalog.PlatformBackendTestCatalogTests.test_catalog_is_snapshot_complete_and_unique tests.test_platform_backend_test_catalog.PlatformBackendTestCatalogTests.test_each_contour_has_stable_boundary_snapshot_and_rationale tests.test_platform_backend_test_catalog.PlatformBackendTestCatalogTests.test_declared_module_owners_are_disjoint`. It checks unique IDs, aggregate/per-contour snapshots and disjoint owners. On mismatch, review actual ownership and copy only changed snapshot fields from the generator above; never change ownership/counts to silence it.
This supplements, never replaces, the canonical selector and changed owner contour. If their local environment is unavailable, report `LOCAL GATE BLOCKED`; exact-SHA CI remains required. Before publishing, run `tools/platform_verify.py backend-tool-contract --focused tests.test_platform_backend_test_catalog`, then the changed test's owner contour through `platform_verify.py`. CI loads only catalog-owned IDs; the
`backend` gate aggregates these five contours; `test_platform_user_account_read_models.UserAccountReadModelTests` (backend-unit) owns hit/miss, Redis failure, privacy-safe timing, response materialization and `/users/me` DB-release-before-SET behavior. `UserAccountReadModelRedisIntegrationTests.test_real_lua_generation_guard_rejects_stale_and_expired_writers` is the backend-integration exception; it runs the Lua scripts against UUID-owned Redis DB 15 keys and covers generation replacement, invalidation, expiry and legacy-envelope rejection. The same owner covers DB/Redis-free route regressions for exactly-once event finalization and attempted SET timing when writes fail or are cancelled, including final connection-release failure.

| Catalog contour | Timeout | Shared-resource execution | Ownership boundary |
| --- | ---: | --- | --- |
| `backend-unit` | 300s | not serial-resource constrained | unit/domain/backend tests with no external operator contour |
| `backend-tool-contract` | 600s | not serial-resource constrained | hermetic repository tools, backup restore diagnostics (including paired scratch PostgreSQL startup settings), privacy-safe projections (`test_platform_evidence_privacy`), external-fixture API setup and schedule guards (`test_platform_production_qa_contract`), patch warm-up summary/workflow schema interoperability (`test_platform_patch_translation_qa_privacy`), and the bounded loopback content-read diagnostic without root-owned host metadata |
| `backend-integration` | 1200s | serial | PostgreSQL/Redis integration tests and real workflow races |
| `backend-privileged` | 1200s | serial per runner; two isolated GitHub-hosted runners in parallel | root/service-identity, media, Redis DB 15 purge, release/install/systemd, root-owned artifact metadata and privileged wrapper tests |
| `performance-contract` | 900s | not serial-resource constrained | deterministic load/observer/acceptance contracts, including request sampling (`test_platform_request_performance`), production-QA summary (`test_platform_production_qa_write_burst_profile`), and bounded tmpfs diagnostic contracts (`test_platform_performance_contract`) |
| `backend` (aggregate) | 3600s | serial orchestration | disjoint union of the five contours |

`test_platform_admin_tournament_tests` (`backend-integration`) covers cross-admin access, truthful human votes with guaranteed assignment, fake limits, private codes and safe cleanup; `test_platform_admin_api` rejects generic preprod cleanup of fixture-owned fakes.

`test_platform_external_load` (performance-contract) covers bounded HTTP body failures, phase accounting, client CPU sampler lifecycle, cgroup-capacity reason parsing and mount-root mapping, inline retry queue attribution, the guarded SSR capacity diagnostic's bounded phase/error samples and actual-versus-planned timestamps, full-population fixed transport-error counts, and HTTP/1.1 SSR response-ID capture with valid, missing and malformed header cases. Its typed SSR plan producer case enforces the 20-second total plan-preparation bound used by the trace skew floor and proves a rejected prepared plan retains the existing expiry/cleanup obligation. `test_platform_http_transport` (backend-unit) owns the closed HTTP response-header projection, including preservation of the server-issued SSR response ID while rejecting unapproved headers, transport-error classification order and body-read connection handling. `test_platform_cpu_profile` owns sanitized legacy-report round trips and rejects partial unavailable evidence; missing or ambiguous visible quota evidence remains UNKNOWN. `test_platform_evidence_privacy` (backend-tool-contract) owns whole-series run-window, production observer-row mapping, observer-timeline and identity-stripping projections, the closed transport-code field in SSR capacity failure records (including legacy record compatibility), fixed transport-code allowlisting with legacy-report compatibility, plus exact retained-load abort binding against the root-owned run marker when the credential manifest has been retired. Its negative cases reject a missing marker, schema 2, missing/extra/duplicate keys, mismatched run ID, unsafe ownership, wrong source/app SHA, stale attempt and a present manifest whose digest no longer matches. `test_platform_user_account_read_models` (backend-unit) owns hit/miss and Redis/build error timing events for the supplemental `/users/me` account read-model; `test_platform_request_performance` and `test_platform_production_qa_write_burst_profile` own event retention and summary parsing. These timings are diagnostic wall-time spans and do not claim route CPU or full request coverage. `test_platform_live_qa_runtime_install` (backend-privileged) exercises the copied dispatcher against its installed release validator, including missing/tampered refusal. The existing `test_platform_live_qa_guard` lock cases own the shared machine-lock boundary, while `test_platform_storage_maintenance` checks backup-only lazy imports and maintenance-to-guard lock identity. `test_platform_public_content` (backend-unit) owns Steam image-token cleanup, Mid Boss grouping/icon selection, hero-image fallback and intro-versus-balance presentation; `test_platform_patch_translation_persistence` owns delayed transient-retry cases in its existing backend-unit and backend-integration contours. `test_platform_public_content_diagnostic` is also in `backend-tool-contract`; its tests cover the current four home-feed rows, bounded loopback reads, cache headers, deadlines, metadata readiness and privacy-safe summaries. Optional dispatch manifest inputs scope exact IDs to one release; the automatic sample remains diagnostic only, not a capacity benchmark.
The same request-performance owner tests cover the closed `diagnostic_activation` outcome on selected API workspace records and its safe aggregate projection; outcomes describe trace/plan/phase matching only and do not certify profiler or journal capture. The `test_platform_public_content` (backend-unit) case `test_halloween_bbcode_sections_and_nurse_alias_route_changes_to_entities` pins inline BBCode headings, catalog-backed Nurse/Doorman aliases, ability ownership, item/objective grouping, owner-prefix and Steam image/link markup cleanup, and protected entity names. Compare source changes with their destination entities; section and translation counts alone do not prove correct ownership. Candidate readiness and cache-policy changes require the complete DB-free backend-unit contour, since sitemap and other cache consumers share those semantics; focused API selectors do not cover them. The public browser case `live four current patch DTOs render owner-scoped hero and ability changes` checks the four current indexed details read-only, matching each rendered heading/change row to its DTO owner, ability-row placement, one real icon or one fallback per ability, decoded natural width for Celeste/Nurse/Mid Boss images, canonical English hero headings without duplicate translated captions, new-hero overview ability descriptions, no ordinary-patch ability reference descriptions, no detached owner prefixes or raw Steam markup, and responsive overflow. Its pure `patch-acceptance.ts` check also rejects substantive English rows, Steam/scope markup, doubled numeric percentages, unsupported percent speed units and known effectiveness direction inversions; source-backed Street Brawl and Move Piece changes must retain their owners. The companion web-hermetic case runs deterministic positive/negative cases for the same helper, then replays the four checked-in source-derived DTOs and verifies ownership, introduction/balance presentation, canonical hero heading fallback, nested item list ownership, indexed entity metadata references and responsive overflow locally. Its reporter title/key registration belongs to the same suite; counts alone do not prove line ownership. Screenshots remain outside the repository. The public-content catalog owner also covers candidate validation, old-catalog readiness refresh and last-good retention; the patch-detail renderer and Draft Solo browser scenarios exercise a failed first candidate followed by a decoded alternate, while Draft `tests/app-static.test.mjs` checks bounded fallback attributes on hero cards, miniatures and selected-action images. The automatic Draft Cloudflare workflow runs the Draft package tests before publishing.
`test_platform_patch_detail.PatchDetailParserTests` owns source-derived patch-block metadata, cached reparse and translation-merge preservation; the patch-detail browser renderer owns semantic heading/paragraph/list rendering, nested item children and indexed reference metadata for the latest Steam fixture.

The existing `test_platform_live_qa_guard` and `test_platform_live_qa_wrappers` cases also own the exact immutable-payload stale-bundle recovery admission and retained-state-on-cleanup-failure behavior; their synthetic fixtures never run production database cleanup.

The required `backend-privileged` contour is split across two fresh GitHub-hosted runners. The `recovery-boundaries` shard owns the catalog-discovered `test_platform_release_recovery_boundaries` module; `remaining` owns the dynamic complement. Each runner executes serially with root, its own workspace and Redis service/DB 15. The catalog helper and backend aggregate prove the shard IDs are disjoint and their exact union equals the current privileged contour; missing, duplicate, failed, incomplete, or unapproved-skipped results fail the backend gate. Do not use `pytest-xdist` or parallel workers within one runner: the suite shares root-owned host paths, service identities, fixed verification lock, and Redis DB 15 state. The root-only isolated-restore signal test and disk-image fixture directory identity/mode test remain on the privileged contour, with successful aggregate timing required. The directory test verifies actual root-owned fixture preconditions and must not be moved to a non-root contour or mocked as root. Local execution without root/Redis capability is `LOCAL GATE BLOCKED`; exact-SHA hosted Security success is required. This evidence does not replace the separately source- and parent-bound `baseline-runtime` proof, and does not authorize reuse across runs.

The synthetic PG16 restore diagnostic is hosted Security-only in `backend-privileged`. It creates a fixed 32 MiB custom dump (4,096 rows × 8,192-byte payloads) with a `pg_trgm` GIN index and Alembic marker, then runs the three fixed serial restore arms using the explicitly selected scratch backend. `tmpfs_v1` remains the default; the separate `disk_ext4_image_v1` diagnostic uses the verified bounded ext4 image, formatted with discard disabled and eager inode-table initialization. After formatting, the exact open image inode is reallocated before the unchanged full-allocation predicate is checked, covering formatter zero-range fallback that may punch holes in regular files. The full-allocation predicate is also checked during mount verification. Both backends retain the verified 640 MiB, zero-swap unit and the same restore, isolation and cleanup checks. Each arm checks exact row digests and payload bytes before/after both schema restores, plus schema, index plan/result and Alembic equivalence. The sanitized source-bound artifact records separate cluster-wide WAL counter deltas; each after-snapshot waits for all sessions in the exact restore database to exit, flushing backend-local WAL statistics before observation. It also records `pg_restore` command time, precheck-through-postcheck phase time, reset cgroup peak and the selected backend's sampled filesystem high-water for `restore_platform` and `restore_public`. This synthetic diagnostic does not prove production capacity or change production defaults.
The SSR admission-shed parser remains in `test_platform_ssr_observability` (performance-contract), public projection privacy in `test_platform_evidence_privacy` (backend-tool-contract), and the bounded web scheduler in the existing `frontend-audit-regressions.spec.ts` smoke owner. Server workspace admission belongs to the `server-only` workspace wrapper; that source contract checks the two SSR callers and the built browser chunks for scheduler code, while scheduler tests retain success, error, abort, deadline, and permit-release coverage. The inline retry queue regression adds one ID to the existing performance-contract module; it adds no module or gate-ownership entry. The composite authenticated-HTML capacity/CPU diagnostic uses the existing `backend` aggregate and web gates; it adds no workflow route. `test_platform_cpu_profile` (performance-contract) owns Python plan authorization, middleware sampling bounds, sanitized observer projection, and the private failure-target to single bounded Nginx scan contract. Its tests keep the 1-in-8 API/SSR sample unchanged, cap failure IDs at eight and the Nginx union at 1,008, and verify v1 compatibility plus the ID-free v2 failure projection. `test_platform_source_binding_dispatch` owns the cleanup payload guard for that bounded private envelope. The standalone HTML capacity workload uses the same bounded request-ID correlation contract. The catalogued, DB-free `test_platform_ssr_request_correlation` module owns bounded deterministic selection and one-to-many joins. In the web package, `ssr-stream-diagnostics-contract.cjs` (web-quality) owns selector/capture behavior plus proxy-receipt trace eligibility from `on_start_ms-28_000` through fixed expiry. It verifies that active OFF/ON requests retain their physical phase and original CPU/usage/memory/V8 starts, while only idle-margin requests are trace-only. API request telemetry uses the same bounded correlation interval without changing CPU/usage activation. The collector reads that interval but joins only exact IDs selected from the client-started ON cohort; OFF, idle and unselected IDs cannot add ON credit. Receipts before the floor or after expiry remain uncorrelated, and the full-cohort gate still rejects any missing selected ID. `ssr-diagnostic-e2e/response-header.spec.ts` exercises the real Next plan parser and response-ID handoff, and `frontend-audit-regressions.spec.ts` (web-hermetic) covers integration. Keep sampling inputs and IDs private; assert one-in-eight hash selection, fixed plan expiry, unchanged phase capture starts and full-cohort joins. Update discovery only through the canonical registry; do not add test IDs to workflow YAML. The same module tests the composite SSR producer-to-sanitizer round trip and closed, value-free rejection artifact.

Every aggregate and backend sub-contour is guarded before test discovery by one pure, fail-closed resource validator. It requires
the exact values `PLATFORM_ENVIRONMENT=test`, `PLATFORM_DB_SCHEMA=platform`, database `platformdb_test`, a literal IP loopback
database host, and a literal IP loopback Redis host with path `/15`. Missing values, DNS names, host lists, malformed URLs,
userinfo ambiguity, query strings and fragments are rejected; the validator performs no connection, DNS lookup or client
operation. The shell wrapper and runner both invoke this same validator, including the aggregate-only artifact-verification path,
so a skipped wrapper check cannot open a production target. A production environment or `platformdb` target is a `LOCAL GATE
BLOCKED` refusal, not a test run. The aggregate and `backend-integration` runner additionally perform a read-only resource
preflight: PostgreSQL must expose exactly the current Alembic head and the complete initial role seed, and Redis DB 15 must answer
a ping. Missing migrations or roles return `LOCAL GATE BLOCKED`; the migration gate clears the schema and Alembic marker, then
the canonical wrapper restores the current schema. Test-runner teardown preserves the marker while truncating data, so
`upgrade head` alone cannot restore roles. Follow the [disposable database recovery procedure](development-guide.md#restore-disposable-backend-integration-database).
`backend-privileged` requires
root, disposable Redis DB 15 and the `nginx` executable for the mandatory
isolated public-gate integration test; it does not require PostgreSQL. The
catalog preflight fails closed before test discovery when Nginx is missing.
The verifier resolves the safe dotenv once and passes the validated mapping
to the child and timeout cleanup. CI provisions Redis 7 for both lanes; teardown flushes only DB 15. On timeout, the parent reaps
its direct child before reacquiring the privileged lock; cleanup errors do not replace timeout 124. `backend-integration` and
`backend-privileged` are serial because they share database, Redis or host-identity resources; the aggregate preserves that
boundary. Release/install and systemd modules remain privileged even with temporary-directory fixtures because production paths
enforce root ownership, fixed release paths or systemd state. Tests mock subprocess contracts instead of requiring a real mount
namespace or `CAP_SYS_ADMIN` on the CI runner. `test_profile_access_cache_purge_is_fixed_bounded_and_verified` is
`backend-integration`; it verifies fixed rollback/restore namespaces, bounded scans and fail-closed handling.
`test_restore_profile_access_cache_purge_requires_stopped_services_and_skips_retention` is `backend-privileged`; it verifies restore purge requires stopped API/worker and skips backup/retention.

The four root-only supervisor fixture IDs in the catalog (`test_supervisor_cleanup_covers_upload_failures_and_closes_locks`, `test_host_tools_contract_failure_emits_marker_before_locks`, `test_deploy_only_artifact_preparation_errors_emit_markers_without_app_writes`, `test_retained_lock_supervisor_preserves_callback_failure_marker`) require the hosted Linux root environment. Their helper checks exact ID, runner environment and UID before `/opt` or `/run/lock` writes; local execution fails with `LOCAL GATE BLOCKED`, and positive fixtures remain in the hosted privileged contour.

The 11 catalogued `test_platform_load_runtime` cases that create real PID namespaces require a non-root Linux process with PID-namespace capability. The canonical verifier and direct runner check this exact ID set before execution; a local miss is `LOCAL GATE BLOCKED`, not an exclusion or skip. The CPU pair worker-entry smoke starts the actual worker through `run_supervised`, submits only a synthetic malformed payload, and must finish the namespace handshake and prove closure before the worker rejects it; it makes no fixture or HTTP requests. The explicit namespace-probe refusal test remains runnable on root; the complete contour runs on the hosted Security runner.
`test_candidate_capture_runner_is_private_bounded_and_composes_with_dispatcher` is a root-only `backend-privileged` and
`release-runtime` fixture exercising the production runner, marker, dispatcher and isolated fake candidates for bounded capture,
status, no-follow setup, cleanup and descendant termination. Successful captures are removed after reap and durable metadata;
failed ones stay root-only for scoped owner cleanup, and raw output never enters logs.
`release-runtime` also covers candidate preflight stage markers through the producer, wrapper, supervisor and dispatcher using synthetic values.
It also owns the active LiveQA cache repair's guard-only and guard-plus-machine-lock shape tests, including strict post-move validation, rollback and refusal of all other shapes, plus unprotected subprocess tests for the staged builder and recovery importer no-cache boundary.
`test_cloudflare_failed_oneshot_is_quiescent_only_with_empty_cgroup_contract` is a root-only
`backend-privileged`/`release-runtime` fixture accepting only failed process-free oneshots with empty `ControlGroup`; all else
fails closed. Privileged release-lock tests hold a serial test guard and use unique root-owned files directly beneath `/run/lock`;
cleanup removes only the exact test-prefixed regular file and never the production canonical lock.

Local/canonical invocations that use the host test services hold one global
cross-UID lock at the fixed
`/run/lock/oldsparky-platform-verification/oldsparky-platformdb-test.lock`
pathname. Root provisions its parent (exact mode `755`) and the root-owned
read-only lock file (exact mode `444`) atomically before CI; missing or
misowned/wrong-mode provisioning is a `LOCAL GATE BLOCKED` refusal. The
acquirer validates every parent component and the lock's device/inode, owner,
link count and mode before and after opening and after taking a non-blocking
`flock`. It never trusts or writes a marker, and therefore a non-root caller
cannot replace, chmod or truncate the lock identity. Normal completion and
handled termination signals release the lock. DB-free contours do not acquire
this resource, so local verification does not become globally serial. GitHub
jobs retain parallelism because each database/Redis service container is
isolated per job; the migration, integration and privileged CI jobs all
provision this same fixed lock before invoking their guarded runners.
Root-required runner contours reject a non-root caller before configuration or
resource validation, lock acquisition, catalog discovery or cleanup; the
aggregate component-manifest verifier is the explicit DB-free exception.

The privileged preflight is fail-closed: normal aggregate execution and
`backend-privileged` require the root test user; aggregate component-manifest
verification is the DB-free exception. Media-processor cases also
require Pillow, `/usr/bin/runuser`, `/usr/bin/test` and the `oldsparky-media`
group. Mode-sensitive fixtures chmod directories to their exact expected
modes after creation so checks remain valid under private umask `0077`,
including each synthetic media import-path directory needed by service users.
Git clones restore indexed modes before pinned checks; checkout keeps umask modes.
Wrapper cases additionally require `/usr/bin/setpriv`. Missing prerequisites
are blocked before tests start and must not be converted into skips. The sole
intentional strict-contour skip is the exact catalog ID
`tests.test_platform_live_qa_mailbox_helper.MailboxHelperTests.test_live_shared_env_metadata_matches_reviewed_contour_when_present`,
with the exact reason `production shared env path is absent`; the catalog
checks that source declaration and any other skip fails the contour.

### Migration ownership and safety

The `migration` gate is the only owner of populated Alembic verification. Its
support helper resolves the source graph with Alembic's `ScriptDirectory`,
checks `alembic current --check-heads`, and compares the official
`MigrationContext` current head with exactly one `public.alembic_version` row.
The source head is discovered at runtime; callers must not copy a `HEAD_REVISION`
constant. Backend integration preflight reuses the same source/database-head
helper before test discovery.

Every Alembic or migration-owned recovery subprocess has a typed 180-second timeout. The migration workflow keeps a five-minute job deadline, retains its loopback `platformdb_test` PostgreSQL service, and has no production URL or database access. The scenario checks a compact critical schema contract from `information_schema` and `pg_catalog`, including `indisvalid`, `indisready` and `indislive` for required indexes.

The verifier starts each gate command in its own POSIX session and observes child exit without reaping until the TERM cleanup window closes. During supervision, timeout or cancellation sends `SIGTERM` to that command's group, waits one second, sends `SIGKILL` if needed, and then reaps the direct child; only ordinary descendants in the group are covered, so children creating a new session must own their cleanup. It never matches or signals unrelated processes. Timeout remains a failed gate with status `124`; cleanup cannot turn it into a pass or skip checks.

The real disposable-database scenario selects only the latest reversible edge
after inspecting its downgrade body, upgrades and downgrades that edge, and
then upgrades again. It separately expects revision `20260829_0046` to refuse
downgrade because its historical invite-access data cannot be restored. It
does not infer that an older range such as `0038` to `base` is safe. Fixture
cleanup revalidates the exact test URL and `platform` schema, removes only that
schema/version table, and preserves the primary migration exception if cleanup
also fails.

## CI route and release authority

`Platform security and build` is intentionally always scheduled for pull
requests, pushes to `dev`, merge queues and explicit dispatches. It does not
use a top-level `paths`/`paths-ignore` filter: the first classifier job reads a
complete, exact-SHA file range and publishes the digest-bound,
`classifier-manifest.json` artifact. The manifest schema/version, target SHA,
event, route class, expected gates, deployability, fallback flag, reason and
digest are validated by the downstream release workflows.

The route class and fallback bit are both part of the exact classifier manifest. Known, complete repository state and a recognized event can produce
`class=full`, `fallback=false`; deployability is a separate authority bit. The
trusted host-tools candidate packaging paths are deliberately full-coverage
but CI-only, while application/runtime/migration/release paths retain normal
trusted-push authority. The exact candidate allowlist is owned by the
[classifier source](../tools/platform_ci_classifier.py). The routes are:

| Route/provenance | Expected gates | `fallback` | Production authority |
| --- | --- | --- | --- |
| known `docs-only` | `docs`, `verification-contract` | `false` | never deployable; auto-deploy is a successful no-op |
| exact deployment runbook, production host-tools provisioning ADR and recovery-bootstrap-only family, excluding the active LiveQA guard and runtime builder | all first eight gates | `false` | the deployment runbook has this route so policy changes use full-gate baseline reconcile with a source-bound backup; the child authenticates the full cumulative range, producing a no-op only for an allowed cumulative no-op and releasing an app only for a deployable full range; active payload/runtime-builder fixes use the runtime-sensitive ordinary full route so a reviewed `dev` push builds and installs them |
| known `out-of-scope` | `verification-contract` | `false` | never deployable; auto-deploy is a successful no-op |
| known full candidate-packaging-only path set (candidate workflow/helper, contract test/catalog/verification updates, trusted host-tools provisioning controller, platform docs, and the exact audited web lockfile companion) | all first eight gates | `false` | the incremental manifest never grants deploy authority. The closed `HOST_TOOLS_PROVISIONING_FILES` set includes the C controller/renderer/proof tools, candidate smoke helper and exact smoke/Nginx contract tests; P activation workflow and pin are outside it. The recovery-bootstrap publisher is artifact-only and excluded from the installed 43-tool closure. In a C/R overlap it suppresses C only when the exact publisher is present and the entire changed set is recovery-only; without it, C keeps precedence. Publisher-only recovery changes use R. The one-off web `package-lock.json` companion is admitted only by its before/target content digests and beside a genuine C source member in an otherwise closed C range. Lock-only, `package.json`, P-pin or app-path changes do not qualify. AUTO sends a trusted push through authenticated baseline reconciliation with the source-bound backup; it is a no-op only when the full active-baseline-to-target range is itself the closed candidate-packaging family. A cumulative deployable app route follows the ordinary release path. |
| exact storage-operations family (diagnostics/maintenance workflow or exact storage-retention skill, plus only its closed classifier/AUTO/recovery-workflow/tests/catalog set and docs) | all first eight gates plus runtime-sensitive gates | `false` | full verification, non-deployable; AUTO takes no-deploy; producer uploads an attested skip receipt; publisher checks exact producer/parent CI evidence and performs no host-bundle or marker action |
| exact project-guidance variants (the enumerated AGENTS files, project skills, references, metadata and two exact performance owner documents in [`platform_ci_classifier.py`](../tools/platform_ci_classifier.py), plus only `platform/docs/**`) | all first eight gates; the storage-retention skill variant also uses runtime-sensitive gates | `false` | non-deployable; AUTO takes no-deploy and recovery-bootstrap authenticates a source-bound skip receipt. The storage-retention skill variant keeps `runtime_sensitive=true`; adding or renaming any owner path requires an explicit allowlist and contract-test update |
| cumulative runtime-guidance plus known recovery/candidate tooling (the closed guidance, recovery-bootstrap and candidate-packaging sets above, including only the two exact renamed performance sources) | all first eight gates plus runtime-sensitive gates | `false` | non-deployable authenticated baseline reconcile with the source-bound backup; a no-op requires the entire baseline-to-target range to remain inside those closed sets, preserves `runtime_sensitive=true`, and requires the exact baseline runtime proof and source-bound receipt |
| exact project-guidance file co-changed with a recognized full platform/app or workflow path | the gates required by that full route | unchanged by the companion | the guidance file adds no deployment authority; the underlying full path decides whether the exact-SHA route is deployable. Unknown `.agents/` paths remain fail-closed |
| known `full` application/runtime/migration/release path (including `platform/tools/platform_workflow_remote_dispatch.py`, invoked by external-load from the active app) | all first eight gates | `false` | deployable only for a non-fallback push to current `dev`; dispatcher changes are runtime-sensitive |
| unknown or malformed full fallback | all first eight gates | `true` | never deployable; fail-closed verification only |

Host-tools lifecycle files use full-route verification. The exact host-tools provisioning ADR is in the recovery-bootstrap-only family so its enforced pin contract receives the full gate set; it remains non-deployable by itself. Active payload helper `platform/tools/platform_live_qa_guard.py` and release artifact builder `platform/tools/platform_build_live_qa_runtime.py` are excluded because their changes must reach a new immutable app release; their runtime-sensitive full routes require exact runtime gates. The exact C-owned test path `platform/tests/test_platform_live_qa_runtime_install.py` remains source-only when changed without installer code. Changing `platform/tools/platform_live_qa_runtime_install.py` alone remains runtime-sensitive and deployable; the C source-only route requires pairing it with a closed immutable C recovery/controller entrypoint that executes the helper against transaction-bound release data. Eligible entrypoints include `platform/tools/platform_release_deploy.sh` for retained-install recovery and `platform/tools/platform_release_rollback.sh` for normal rollback, plus the recovery bootstrap and restore entrypoints; app or unknown-path mixtures stay on the ordinary runtime-sensitive route. The separate exact publisher companion may accompany a qualifying C range but is not a controller or installed tool; it cannot qualify by itself and does not change the pinned 43-tool closure.
Candidate-packaging-only incremental changes remain non-deployable by themselves. AUTO authenticates the cumulative active-baseline-to-target route: a closed packaging-only range is a no-op, while a deployable full app range continues through backup and the ordinary release path. A mixed application change is classified on its app path and may deploy on a trusted push. Host-only pin/bundle/bootstrap remain no-op.

In C/R overlap, C remains the route unless the exact publisher is present and
the entire changed set is recovery-only; then R takes precedence. Baseline-only,
baseline-plus-provenance-test, original six-member and lock-companion ranges
remain C. Triggerless-three-plus-publisher and the seven-path recovery
increment remain R. The lock companion uses immutable before/target and
unchanged `package.json` digests in the
[host-tools provisioning ADR](adr/production-host-tools-provisioning.md#c2-to-v5-candidate-controller-bootstrap).
Publisher-only recovery changes use R. The LiveQA runtime installer and
contract module remain deployable alone; C admits them source-only only beside
an exact C recovery/controller entry point. AUTO requires a source-bound
backup for full baseline reconciliation; only strict docs-only may skip it.
The cumulative classifier decides whether an app release is allowed.
`platform/contracts/host_tools_pin.json` is the single bounded pin contract: application-only changes keep the reviewed
`HOST_TOOLS_SHA`, while a host-control closure edit must update the pin and its
closure baseline. Create closure commit **C** and push it to `dev`. Require its
successful exact-SHA full `Platform security and build` push run before
creating **P**; PR and `workflow_dispatch` runs do not qualify. Then create
pin-only **P** as a descendant of **C**. P updates the pin to C's exact paths,
modes and digests and may include separately scoped activation workflow,
acceptance, test and documentation companions, but it does not change pinned
host-tool source bytes. Push P only after C's gate passes; run exact-P full CI
and signed-bundle preflight, provision and self-test C only after success, then
require a fresh exact-P preflight. The only eligible pre-install refusal is
the exact missing-C host capability before transaction, transfer or protected
write; C is never self-pinned and its source SHA is not installation evidence.
The pin resolver checks the exact lowercase commit,
repository, reachability, ancestry, path set, modes and digests; the
host-tools contract tests therefore fail before a closure edit can merge
without an intentional pin bump. `HostToolsBundleTests.test_readiness_source_binding_uses_the_active_release_pin`, `test_readiness_release_pointer_requires_exact_source_and_manifest_digest`, `test_readiness_final_consistency_rejects_changed_pointer_or_service`, `test_installed_generation_verifies_manifest_normalized_modes` and `test_installed_generation_rejects_mode_digest_and_inventory_mismatch` own read-only readiness source, pin, mode and end-of-collection consistency checks: exact release-manifest digests, manifest-normalized `0555`/`0444` modes, member hashes, exact inventory, stable release pointers and service identities. `TARGET_SHA` remains the classifier,
release-artifact, provenance, migration and deployed-receipt identity.

The `verification-contract` CI job owns the real installed-pin resolve: it
checks out the exact target with `fetch-depth: 0` and runs the canonical
resolver against the repository and target SHA. The fast DB-free backend
contour stays shallow and proves the static contract plus the synthetic A/B
pin-bump lifecycle; it does not silently skip historical ancestry proof.

Operation-bound legacy LiveQA and maintenance-failure evidence fixtures in `test_platform_recovery_bootstrap` stay in `backend-privileged`; they cover receipt/pointer/venv identity, service/timer snapshot, bounded readiness retries, immutable evidence binding, fixed reset-failed diagnostics and receipt-last cleanup. The maintenance recovery workflow contract validates the host-local capture path and closed receipt artifact: exact workflow/run/source binding, archive digest, one-member ZIP, allowed receipt fields and exclusion of journal, PIDs, host identity and exception data. It does not require or transport a certificate/private key or raw evidence. Its recovery-binding regression resolves the workflow by exact path and workflow ID while retaining failed-run, source, repository, ref and attempt checks; it does not accept a display-name prefix or add an unreviewed host operation.
`test_platform_release_recovery_boundaries` covers clamped reconcile timeout, retained receipts, retry after partial publish, and refusal to resume rollback without durable cache-purge proof. Its transaction-bound purge test uses the current release/pre-rollback venv for rollback and the candidate release/venv for install-abort. The copied executable rollback entry point owns selector-call coverage for the current installer and exact receipt arguments; quiesce fault-injection cases stub the earlier bootstrap preflight so they reach the intended post-quiesce receipt boundary. The protected activation recovery cases bind the exact prior provider and durable migration authorization, restore only the recorded core services while the health timer remains quiesced, and require a fresh successful health-monitor invocation before ordinary receipt-bound restoration. Their write-barrier fixtures verify refusal before authorization and stop before the first pointer mutation in the authorized path. `test_platform_live_qa_runtime_install` covers fixed retention-failure diagnostics, provider reuse without relaxing generation checks, M8 rollback reconciliation, the bounded provider-only recovery boundary, and zero-extra payload retention after the current/previous/active recursively referenced closure is protected. Its source-bound preflight diagnostic test covers every fixed validation stage, preserves generic output when caller identity is absent, and rejects a self-read source mismatch without printing that value. The release-build contract executes the actual wrapper, supervisor capture, public marker builder and remote-dispatch validator for every stage, rejecting unknown, duplicate and source-spoofed markers; its workflow contract confirms the final marker filter accepts the same closed stage set. The retention fixtures exercise preview without writes, apply of all remaining unreferenced payloads, a referenced provider absent during repair then materialized, and malformed owner-reference refusal. Recovery tests verify the complete v1 runtime validator, source-manifest binding, all three logical pointer roles with deduplicated owner manifests, refusal to overwrite invalid targets, safe failure diagnostics, and private-stage cleanup on reference drift or publication failure. Its exact bytecode-only recovery fixture verifies prepare→plan-SHA→apply against a real canonical payload, full post-move validation, no-overwrite quarantine/rollback, release-before-QA lock ordering, bundled guard idle/collected checks, receipt failure boundaries, and subprocess resume after durable-intent, quarantine-rename, rollback, stale-temp, and validation interruption points. The companion workflow contract executes the exact Security provenance verifier and checks source binding plus the canonical release wrapper. Its new candidate-owned provider rebind and receipt-derived rollback cases also cover the changed app-lock digest and transaction-bound install-failure recovery. The transport handoff test executes actual `scp -p` mode preservation and the extracted root-owned cleanup validator against captured inode/owner/mode tuples, including cleanup collision refusals. It checks closed outcomes for helper/cleanup failure and unknown residual state, suppression of raw diagnostics/paths/unexpected markers, and plan-SHA publication only after exact cleanup. Fixtures use local files and stub SSH, never production. These are `backend-privileged` because they exercise release state and privileged payload ownership.

`test_platform_candidate_acceptance_receipt` builds opened install receipts with
the real gate writer and checks their closed digest, host proof and Nginx
generation evidence through the read-only verifier. The
`test_platform_candidate_rollback_lifecycle` module owns completed-P rollback
authority: opened-P verification, E snapshot/venv transition, crash replay at
the exchange and pointer boundaries, catchable failures, and proof that E/P
release-local rollback scripts remain unused. These modules belong to
`backend-privileged`; they use root-owned temporary fixtures and never touch
production.

`LiveQaRuntimeInstallTests.test_typed_provider_payload_digest_binds_aliases_and_cleanup_is_closed` exercises legacy, self-owned and reused provider generations as installer-published payloads: standalone dispatcher `verify` and safe-env `validate-runtime` accept each generation, while guard whole-payload/runtime-root and mount-alias helpers validate the same identities directly (not through a guard CLI). Source-owned aliases materialize only from exact typed `engine_links`; an external provider's validated link map remains metadata and creates no local `provider-runtime` links. `LiveQaWrapperContractTests.test_live_launch_workflow_delegates_to_server_supervisor` checks that the workflow parser and dispatcher agree on the closed Live Launch `stage`/`check` vocabulary.
`test_platform_live_qa_wrappers` also owns the source-bound fixed-stage status contract for public launch failures before the browser supervisor starts and the retained-abort workflow's exact terminal-failure controller proof, including complete jobs, latest-attempt rechecks, and rejection of nonterminal or mismatched identities. `test_platform_evidence_privacy` covers missing-exit abort proof, locked run-owned-process scans, and refusal to report cleanup success without a typed receipt; these failure tests remain in `backend-privileged` and invoke no browser or database work.
The same wrapper owns the optional closed browser-count line, bound to source/app/marker hashes and logical-case/attempt partitions before terminal launch status. Its one-case, no-retry live-user journey succeeds only with one executed/passed case and attempt and no skips or failures. Workflow `test_count` counts executed logical outcomes; total and skipped remain separate. Missing/invalid counts stay unavailable and sanitization never invents QA results. QA-only child-capture tests cover concurrent pipe draining, bounded output, closed diagnostics, timeout cleanup, secret privacy, and fixed systemd/Playwright commands; generic release subprocesses remain outside this adapter.
`test_liveqa_reconcile_stderr_is_available_only_to_private_candidate_capture` checks private reconcile stderr. Its companion `test_candidate_capture_runner_is_private_bounded_and_composes_with_dispatcher` verifies private capture and closed stdout/public markers; the executable catalog snapshot tracks both IDs.
Privileged release tests prove promoted dependencies stay readable, relocation removes only wheel/RECORD-bound generated caches, cleanup is receipt/readiness/cgroup-bound, and runtime summaries stay out of deployment markers.
Venv reuse requires an exact active quiesce receipt and wheel/`RECORD` integrity; tampering is refused. The origin proof follows a bounded, cycle-checked unchanged-release chain until the installer writes its root-private candidate-bound receipt. Owner tests cover two unchanged hops, pruning intermediate releases, receipt tampering and chain gaps; proof misses fail before fresh-venv allocation when required. The required-reuse policy integration test invokes the real proof CLI and installer receipt path; its fixture models runtime/integrity/space inputs and accepts only the four exact `pip check`/`pip freeze --all` command vectors, while the transaction-status CLI, proof/policy checks and receipt binding remain real. Synthetic archive and transaction-directory modes are explicitly normalized so this fixture is independent of process umask; production metadata rejection remains exercised. Separate tests cover the production runtime and wheel/`RECORD` integrity guards. These root-owned cases remain in `backend-privileged`; bootstrap extraction and release-size projection tests in `test_platform_validate_release_artifact` belong here because they validate the privileged release boundary.
`test_platform_cpu_profile` also owns the fixed-schema diagnostic-plan, process CPU-window, and bounded CPU-profile contracts in `performance-contract`; they cover exact service/process/phase binding, one-use request selection, released-runtime identity, fixed-category summaries without exporting raw frames, and failure-only SSR receipts/fingerprints that keep prepare/cleanup transport classifications, report projection failures and runner identity UNKNOWN states bounded and non-authoritative. `test_platform_api_cpu_plan_permissions` owns the hosted `backend-privileged` mode-0711 plan-directory permission regression, using the canonical producer and an `oldsparky-api` reader. `test_platform_external_load` owns the sampler's closed all-false identity shape before namespace initialization; these observations remain UNKNOWN and cannot earn capacity credit. `test_platform_load_runtime` owns the closed startup-stage bytes for watchdog and inner namespace 125 failures, CLOEXEC/no-leak guarantees, exact READY marker parsing, startup code fallback, and precedence for existing pidfd cleanup diagnostics. `test_platform_cpu_profile` owns the fixture-free CPU pair worker-entry namespace smoke and CPU report's allowlisted supervisor startup-stage projection; these fields are diagnostic only, expose no raw process output, and do not change containment or measurement credit.
`TmpfsAllocationAuditTests` in `test_platform_performance_contract` owns the metadata-only tmpfs diagnostic contracts in `performance-contract`. Synthetic private trees cover no-follow symlinks, regular-file hardlink deduplication, two-pass identity drift, entry caps, bounded `MemAvailable`/`Shmem` parsing, private outputs, the final execution-receipt rule and a complete synthetic `main` run. These tests do not scan the host `/dev/shm`, read service/process state, or permit cleanup.
`test_platform_load_runtime` and `test_platform_external_load` own source-bound timeout checkpoints in `performance-contract`; diagnostic counters include completed HTTP attempts only and never grant acceptance. For acceptance, `schedule_delay` and `late_start` each require one applicable sample per raw request's first attempt, derived as that summary's request count minus its exact retry count; phase and aggregate retry reconciliation remains mandatory. Queue, service, observed-latency and lifecycle evidence still covers every HTTP attempt, so missing first-attempt samples remain structural failures. `PerformanceProfileContractTests.test_observer_progress_receipt_is_private_bound_monotonic_and_non_authoritative` verifies its private source/run/profile-bound monotonic receipt remains non-authoritative.
`test_platform_profile_read_models` owns the profile cache-generation CAS service regressions in `backend-integration`; the real trigger/Redis ordering test in `test_platform_tournament_concurrency_integration` verifies join generation advancement and rejection of a stale leave delta.
`platform_test_catalog.py` is authoritative for aggregate and contour counts, test IDs and digests; `registry_payload()` computes them from discovery. `DraftReleaseSelectorTests` in `test_platform_secret_artifact_boundary` executes the actual selector with synthetic Git history and invalid provenance, checks manual force and stale-source refusal, and verifies that bundle generation returns to the repository root. The Wrangler runtime cap case executes both builder and publisher validators with a sparse oversized pinned-path fixture, then rejects an oversized sibling. The source-bound backup proof module contributes hermetic tool-contract cases, including the named-pair removal proof and tamper checks. Its helper-bundle workflow contract remains in the existing release-build contract module, whose full ownership is backend-privileged; it therefore runs in the isolated privileged contour. The maintenance-failure evidence/reset helper cases in `test_platform_recovery_bootstrap` are also backend-privileged and use synthetic receipt, unit and journal fixtures. Storage-maintenance tests also cover the canonical required release pins and private, source-bound backup-failure receipt while keeping failed maintenance distinct from success evidence. The strict venv-reuse contract exercises the real proof CLI, policy/floor checks, transaction and pointer behavior, and receipt flow with test-copy runtime, integrity and space inputs. Separate tests cover the real runtime and wheel/RECORD integrity predicates. The production content-diagnostics workflow contract in `test_platform_release_audit_hardening` checks the fixed phase-marker schema and order, rejects duplicate/malformed markers, and verifies that only a validated terminal failure marker is projected before private raw logs are removed while the job remains failed. The Ready Vote transport-pair profile is a separate diagnostic contract; it adds no production workflow input beyond the fixed profile choice and does not count toward the 11-profile load matrix. `test_platform_service_recovery_workflow` belongs to `backend-privileged` because its controller fixtures validate root-owned release metadata and systemd unit identity. It checks exact synchronization between the canonical controller and no-checkout workflow heredoc, active-release SHA/slug binding, narrow inactive-success prestate, API and node-bound Celery readiness, ordered API/worker/nginx startup, nginx config identity and loopback proxy health, timer-state preservation using only timer-applicable systemd properties, reverse-order rollback, relative and absolute release pointer acceptance with traversal/alias refusal, early refusal receipt projection through the exact workflow wrapper under nonroot, and YAML-parsed Bash syntax for each actual workflow script. Its worker-bootstrap tests execute the pinned runtime helper and safe environment loader as a nonroot identity with a test-only broker sentinel, validate Celery 5.6's nested worker ping envelope, distinguish closed probe failure classes under a fixed deadline, and refuse missing or malformed worker environments without projecting values. Its disk boundary case executes both controller copies and proves the exact `max(5 GiB, ceil(10% of total))` available-free floor, including reserved-block accounting. The production recovery path remains explicit workflow-only and requires post-release QA; these fixtures do not start host services.
`test_platform_release_capture_probe` belongs to `backend-tool-contract`. Its workflow-contract case keeps the existing diagnostics mode as the default and verifies isolation of the explicit read-only capture probe; helper cases use temporary release metadata, symlink fixtures and mocked unit-state reads to cover closed check results without touching host state. The actual pinned snapshot path also checks finite state/return-code observations for the failing owned-unit query without exposing command output or issuing another query. The default-off `--diagnostic-systemd-state` route separately validates the exact pending target and canonical systemd receipt, emits bounded private expected/observed unit facts, and does not run payload, nginx, health, restore or recovery actions; collection, validation, current-state comparison and historical-cause status are distinct. `test_platform_release_active_artifact_proof` also belongs to `backend-tool-contract`; it executes a read-only proof with a tiny synthetic archive, archive-derived payload comparison, generated bytecode validation, closed receipt/current-pointer refusals, traversal-error handling and no-write assertions. The existing `test_platform_recovery_bootstrap` owner verifies default-off reconcile, proof-success skip and proof-refusal stop behavior. Its workflow-capability regression compares both evidence consumers with the canonical closed list and retains field-set/non-deployable guards. Release retention tests own locked candidate-set rechecks and belong to `backend-privileged`; `test_platform_release_venv_rollback` additionally verifies fresh-snapshot and reused-lineage shared-venv origin resolution, while `test_platform_storage_maintenance` verifies canonical plans protect that origin and fail before planning if lineage is unresolved.

`test_platform_backup_restore_drill` owns newest-pair restore and keep-one retention proof behavior in `backend-tool-contract`; it verifies complete dump/sidecar pairing, preserves the newly verified pair across partial-prune failure, validates ordered identity-bound removal evidence, and rejects changed, incomplete or path-escaping pairs. Its source-bound summary contract verifies bounded proof fields without exposing pair identities, names, paths or digests; low-level create and dump-only CLI cases prove production mutation requires lock-aware storage maintenance. The post-publication member-change regression proves that the final inventory check rejects a changed old member before pruning. Its schema-1/schema-2 private lifecycle diagnostic validator, closed host-memory guard-site frame, binary `/proc/<pid>/stat` start-time parser, closed first-fault projection, and optional private phase-boundary projection are also covered here, including a real self-process read, malformed byte fixtures, and preservation of the original controller failure when secondary diagnostic collection fails. Phase events are ordered boundary history with separate worker/controller clocks; tests keep malformed or partial observations secondary to the original guard. Its root-only isolated-restore signal, two-phase worker-authorization barrier, resource-guard lifecycle and scratch-directory mode-before-ownership capability regression tests are assigned to `backend-privileged`, where they exercise the real root-owned `/run` scratch boundary without skipping the coverage. These owner tests also keep the tmpfs default, propagate the selected backend through every restore resource guard, check the exact postgres owner after the disk-root transition, and exercise the child CLI failure JSON/frame pair through parent polling and cleanup without sending DONE. `test_platform_storage_maintenance` owns lock-held build-cache eviction/fallback-compaction integration and the canonical keep-one lock-aware backup workflow contract in `backend-privileged`, including schema-1 compatibility, closed schema-2 scratch-unit and host-memory diagnostic projections, the optional private phase-attribution handoff, dual-channel validation of the private host-guard receipt, rejection of malformed summaries, backup-only rotation and verify-only no-prune wiring, and the exclusive no-archive authorization-probe CLI contract. Its backup workflow regression also executes the extracted remote normalizer call with runner-only uppercase flag variables absent, proving the validated lowercase positional values reach the real normalizer under Bash `nounset`. `test_platform_backup_probe_workflow_contract` owns source-bound authorization-probe workflow validation in `backend-tool-contract`; it checks exact Security/source/helper gating, the no-database/no-backup path, closed success/failure envelopes, durable private receipt binding/no-overwrite/no-upload, and first-fault/phase-attribution privacy. `test_platform_maintenance_qa_evidence` owns source-bound live-QA artifact validation in `backend-tool-contract`; its positive reports are emitted by the checked-in live-launch and live-user sanitizers with synthetic inputs, while fake API metadata and ZIP archives cover exact workflow/run/attempt binding, expiry, digest, malformed archive, closed report behavior and binding of the private protected-retention proof to the manifest and new archive. Its diagnostic-preview contract also pins the systemd property allowlist and validator pipeline in the storage-retention skill and operations runbook to the checked-in diagnostic workflow; run `backend-tool-contract` after changing those examples. `test_platform_release_build_contract` covers pinned cache integrity/regeneration. New aggregate scratch-allocation schema/privacy, bounded metadata-walk, mount-identity, parent-root-view, and first-fault-precedence regressions also belong to `test_platform_backup_restore_drill` under `backend-tool-contract`; they use synthetic proc/mount records and disposable temporary trees and never read production paths or change a resource guard. Named-backup cases remain in these existing owners; the catalog remains authoritative and all tests use synthetic paths only.

The full-maintenance backup-failure receipt contract stays in the existing storage owners: `test_platform_storage_maintenance` (`backend-privileged`) verifies the root-only atomic write, exact systemd/source/time binding, no-overwrite behavior, typed disk/admission projection, absence of raw exception text, and no pruning after backup failure; `test_platform_maintenance_qa_evidence` (`backend-tool-contract`) verifies closed projection, binding mismatch rejection and preservation of failure status through the canonical storage workflow.

The `test_synthetic_pg16_restore_diagnostic_under_root` case is assigned to `backend-privileged`. On the ephemeral Ubuntu 24.04 runner it builds a tiny deterministic PostgreSQL 16 custom archive and performs three serial restores inside the verified resource boundary. The default `tmpfs_v1` backend retains the existing 640 MiB, zero-swap, 512 MiB tmpfs systemd configuration. The separately selected `disk_ext4_image_v1` backend uses the reviewed fixed-size ext4 image and retains the same host and unit memory guards, isolation, durability, fixture and restore checks. Its output reports filesystem capacity and peak only as disk metrics; it does not emit tmpfs metrics or claim RAM savings. The report checks exact fixture rows, the Alembic marker and `pg_trgm`, and includes per-arm logical hashes, cgroup peak memory, WAL bytes and elapsed time. The sanitized `synthetic-restore-diagnostic.json` binds the selected backend and measurements to the tested source SHA. A standard Security `workflow_dispatch` on a non-`dev` ref may choose exactly one backend, defaulting to tmpfs. Push, pull-request, `dev`, and non-standard dispatches are forced to tmpfs regardless of dispatch input; the choice is not a production backup or deployment input. Run the tmpfs and disk choices as separate feature dispatches, and review the first artifact plus cleanup, health, storage and fresh resource admission before dispatching the second. Do not chain into disk after a failed tmpfs run. Compare the same fixture identity, PostgreSQL version, arm definitions and per-arm logical hashes, not archive hashes. Failure skips the full contour but still reaches the one existing always-upload step; success removes only the two fixed synthetic reports before the unchanged full contour. The early dispatch is diagnostic-only, while the full contour remains required for `dev` publication. Failure evidence retains the pre-teardown fixed unit snapshot and a bounded exact-unit journal query normalized to closed reason, namespace, errno and target enums; raw journal messages are never exported. Capture first requests bounded-time `journalctl --sync`; separate sync and query statuses distinguish synchronization from reading the query to EOF under caps, which does not claim a complete causal trace. Failed synthetic units are stopped, reset if still loaded and required to become `not-found` before mount cleanup. Before this synthetic unit starts, its root GitHub-hosted test provisions only missing directories from the complete fixed `InaccessiblePaths=` target set as root-owned mode `0700`, records inode identities, and removes only those still-empty created directories after unit unload; pre-existing targets remain untouched and unsafe layout/cleanup fails closed. This ephemeral fixture does not alter production host paths. The report is diagnostic-only: it proves real archive I/O for this small fixture, not a full application restore or production capacity. Workflow preflight fails if PostgreSQL 16 binaries or `pg_trgm` are unavailable, and does not start the runner's global PostgreSQL service.

`test_platform_backup_success_guard` is `backend-tool-contract`: fake GitHub API records and synthetic ZIPs exercise the closed exact-source backup receipt, complete backup-run and attempt-scoped job pagination, exact Security/backup identity and timestamp ordering without requiring the backup to start before Security completes, artifact digest, redirect credential boundary, and fail-closed polling behavior without network or production access. Executed jobs require ordered start/completion timestamps. Only exact terminal `skipped` no-execution jobs on the validated `push` route may invert timestamps: the baseline proof finalizer requires `steps` null/empty; baseline proof authentication also requires all four runner fields null; conditional release runtime fixture and trusted dev immutable release runtime each require `steps=[]`, `labels=["ubuntu-latest"]`, and all four runner fields present and null. Every timestamp must parse and remain within the exact run; completions stay in the conservative maximum. Tests reject wrong names, events, results, steps, labels, runner metadata, out-of-run times and inverted executed jobs. The auto-deploy workflow contract in `test_platform_release_build_contract` proves this guard must pass before its sole child-dispatch request, ignores the workflow event's nullable completion timestamp, and keeps full exact-source history available before resolving the pinned host-tools commit while disabling checkout credential persistence.
`test_platform_live_qa_guard` owns the reversible Chromium subtree transaction, partial-delete recovery, sandboxed probes and signed-provider verification, including bounded hashing of large runtime members, in the same contour.

The `platform-host-tools-candidate.yml` workflow is a separate trusted `workflow_run` contract, not a production gate. Its validator and bundle tests belong to `backend-tool-contract` through
`test_platform_host_tools_bundle`, except the active-baseline reader test, which exercises root-owned release metadata and belongs to `backend-privileged`; catalog snapshots track both. Its locked installed-generation payload test keeps structured, digest-bound `capabilities.txt` separate from the dispatcher's one-line `host-capabilities` output and covers lock-contention exit 75 versus fatal remote errors. Its pin-resolver contract compares full history with a depth-one clone and requires a closed shallow-history diagnostic while preserving full-ancestry resolution.
The operator bootstrap contract also verifies a real active v4 generation through the v5 candidate verifier and rejects an active manifest that claims the candidate version; pinned active member digests remain checked separately.
Its operator attestation verifier contract allows historical verified rows but requires exactly one row bound to the exact source, workflow, run/attempt, and bundle subject.
The `platform-codex-archive-retention-build.yml` workflow is a read-only build and native-test workflow for the private Codex companion; it has no installation or deletion authority. `test_platform_codex_archive_retention` belongs to `backend-tool-contract` and uses synthetic SQLite metadata, non-content rollout fixtures, and a fake CLI to cover archive eligibility, active-session exclusion, graph ordering, provenance, and fail-closed behavior. It never reads a real Codex home or rollout payload. The focused Rust lifecycle tests run only in the hosted companion-build workflow.
The existing SSH-key contract generates an ephemeral OpenSSH key and validates its multiline private-key format with `/usr/bin/ssh-keygen`; that executable is a required test prerequisite. Negative configuration cases assert only closed reason codes and the existing exit contract, never secret values, digests or public-key output. If the parser executable is unavailable, report `LOCAL GATE BLOCKED` rather than skipping the case or substituting a mock parser.
The `verification-contract` gate runs pinned actionlint 1.7.12 on every workflow YAML file with shellcheck and pyflakes disabled; owner tests exercise positive and negative `runner.environment` context fixtures. Security CI downloads the official archive into private `RUNNER_TEMP`, checks its fixed SHA-256, and verifies its GitHub attestation against the exact release tag and [upstream release workflow](https://github.com/rhysd/actionlint/blob/v1.7.12/.github/workflows/release.yaml) before extraction or execution. The [installation guide](https://github.com/rhysd/actionlint/blob/v1.7.12/docs/install.md) and [GitHub CLI attestation command](https://cli.github.com/manual/gh_attestation_verify) document this verification; a missing exact local binary is `LOCAL GATE BLOCKED`, never a skipped workflow check.

GitHub documents native FIFO concurrency with `queue: max` in its [workflow concurrency guide](https://docs.github.com/en/actions/how-tos/write-workflows/choose-when-workflows-run/control-workflow-concurrency). Pinned actionlint 1.7.12 does not recognize that key ([upstream issue](https://github.com/rhysd/actionlint/issues/746)), so `.github/actionlint.yaml` ignores its exact syntax diagnostic only for the public launch, UserQA and post-deploy sequencer workflows. The workflow contract independently requires exactly one `queue: max` and `cancel-in-progress: false` on each workflow; every other actionlint diagnostic remains fatal.
The same gate invokes `host_tools_candidate_workflow_issues()` so default-branch guards, narrow permissions, pinned actions, data-only candidate handling, isolated-Python use, TOCTOU rechecks and production artifact isolation fail closed. A base-reachable pin is a successful no-op; only a novel eligible pin reaches build, attestation and upload. `test_platform_noop_source_binding` belongs to `backend-tool-contract` and covers the closed no-op receipt, distinct runner/application SHA binding, authenticated artifact metadata, bounded archive extraction and redirect handling without production access. Its output is review evidence only, not production authority.
Production workflows must not consume the candidate workflow's artifact prefixes.
The handoff context keeps the triggering PR source head **E** separate from
the synthetic merge SHA **M** that the security workflow tested.  The trusted
validator binds the exact workflow/run/attempt and its embedded PR snapshot,
then requires the current PR, the singular
`refs/pull/<N>/merge` matching-ref response, and the commit API to agree on
`[base, E]`, exactly two ordered parents and a valid tree.  The final summary
must target **M**; any optional split provenance fields are a closed,
type-checked exact comparison.  The route artifact is checked independently
for `target_sha == M` and for the classifier digest shared with the summary.
Jobs are read from the exact-attempt API and every row identity supplied by
GitHub (`run_id`, `run_attempt`, source-head `head_sha`, source `head_branch`,
`workflow_name`) is bound to the same run.  Artifact metadata uses the same
source-head identity.  The complete immutable context is fetched and
compared again immediately before attestation and upload, so PR synchronize,
base/head/merge-ref/tree changes and reruns fail closed.  The candidate
checkout remains data-only, while all validator code is checked out from
trusted `dev` and invoked with `python -I -B`.

Unknown paths/events or malformed provenance fail into full verification with
`fallback=true`, `deployable=false` and `release-runtime`; sensitive/fallback
trusted `dev` routes and the authenticated baseline-runtime proof also require
`release-runtime-real`. Ordinary deployable `dev` pushes retain the fixture gate
and leave the full real build to the production child. Recognized paths
use `fallback=false`; full verification alone grants no production authority.
Each consumer applies its policy to the authenticated, digest-bound manifest:

| Consumer | Docs-only / out-of-scope | Full routes |
| --- | --- | --- |
| Trusted PR candidate workflow | Authenticated no-candidate completion; no candidate artifacts | Strict full verification and existing candidate eligibility checks |
| Push auto-deploy | Docs-only uses authenticated baseline reconciliation with no app writes; out-of-scope completes no-deploy/no-backup | Preserve route policy: candidate and recovery use authenticated baseline reconciliation with source-bound backup; storage skips deployment/backup; ordinary eligible full push may deploy |
| Recovery bootstrap producer/publisher | Docs, out-of-scope, storage and candidate-packaging each produce their distinct authenticated skip receipt; no recovery bundle | Ordinary eligible full and recovery-bootstrap routes retain bundle validation; a candidate-packaging skip receipt grants no recovery authority, and AUTO separately authenticates the cumulative route before any app release |

Consumers bind route family, source, run/attempt and digest; malformed, failed or mismatched evidence fails closed. A missing/null nested artifact attempt is omitted only after exact name, run ID and head binding; a non-null value must match, and the source attempt is independently checked. `test_platform_ci_classifier` owns classifier/AUTO selection; `test_platform_verification_contract` owns impact-planner source mapping; `test_platform_host_tools_bundle` owns candidate handling; `test_platform_release_build_contract` and `test_platform_workflow_provenance` own auto-deploy/provenance; `test_platform_recovery_bootstrap` owns bundle validation. The [classifier](../tools/platform_ci_classifier.py), artifact validator and workflows own implementation. The retained-load abort's source-job exception is also owned by `test_platform_workflow_provenance`: only an exact digest-valid, deployable, non-fallback, runtime-insensitive full `push` route may skip `Trusted dev immutable release runtime`; `Conditional release runtime fixture` and every other source gate must succeed, with no route or job rewriting.

For `baseline-runtime`, `test_platform_workflow_provenance` owns exact source Security run/attempt gate validation, proof job inventory, and the finalizer terminal-status contract. Canonical source gates may be skipped only after that guard succeeds; both runtime gates must succeed in the proof run. Its workflow contract exercises reused source gates, guard failure and each skipped runtime gate. The internal finalizer inventory requires skipped Web hermetic build/core/aggregate jobs and one literal skipped smoke-matrix API row; expanded smoke rows are rejected in this dispatch mode. Finalizer coverage proves that post-auth terminal API/validation failures publish only the exact latest proof attempt as failure, while pre-authentication and superseded attempts publish nothing; the proof waiter selects statuses by exact attempt URL before choosing the latest row. The summary keeps child gates as skipped and names the separate source run as their authority.

`test_platform_release_build_contract` owns profile-switch Security binding, A↔B handoff, lock/source checks, web-only mutation/readiness/rollback, installed release-root pin identity, and preflight/install bypass. The profile-switch handoff cases and exact legacy service-env renderer transition regression belong to `backend-tool-contract`; `test_profile_switch_identity_uses_installed_release_root_host_pin` runs in `backend-privileged` because its exact source predicate requires root-owned release receipt and pin fixtures. The renderer regression proves its verify-only exception and rejects other API, web, or worker projections.

The event and conditional-job behavior follows the primary GitHub Actions
contracts for [workflow events](https://docs.github.com/en/actions/reference/events-that-trigger-workflows),
[job conditions](https://docs.github.com/en/actions/using-jobs/using-conditions-to-control-job-execution),
[workflow artifacts](https://docs.github.com/en/actions/using-workflows/storing-workflow-data-as-artifacts),
and [dependency caching](https://docs.github.com/en/actions/using-workflows/caching-dependencies-to-speed-up-workflows).

## Ownership rules

Use the lowest suitable layer in the test pyramid:

The host disk policy is a shared release/operations contract owned by
`tools/platform_disk_policy.py`. The health-monitor unit test and storage-
maintenance privileged test must cover the independent exact 5 GiB floor and
the exact 10% free / 90% used boundaries, fail-closed invalid usage, and the
conservative `total - available` formula with systemd/CLI wiring. A threshold
or formula change requires updating the policy helper, both consumers, the runbook owner in
[`operations-runbook.md`](operations-runbook.md), and the executable catalog
snapshot in the same change; it must not be hidden by a route-specific test
skip.

1. Put domain and API behavior in the auto-discovered `platform/tests/test_*.py`
   tree. A new ordinary backend test requires no workflow or filename-list
   edit.
2. Put important cross-component browser journeys in the existing hermetic
   Playwright suites under `apps/platform_web/tests`. The package’s hermetic
   script owns suite discovery; a new ordinary scenario requires no workflow
   edit.
3. Add a new deterministic contour to the executable registry, its runner,
   the verification-contract self-test and the CI job that invokes the gate.
4. Keep deployment smoke and real-origin QA in their protected production
   workflows. They are not substitutes for hermetic tests and do not expand
   into a production regression suite.
5. Add load, stress, spike, soak or capacity scenarios as versioned profiles
   under `platform/performance/profiles/`. The profile
   owns the complete scenario and acceptance contract. The same external-load
   workflow should orchestrate a new reviewed profile.

Async backend tests inherit `PlatformIsolatedAsyncioTestCase` from
`tests/platform_async_case.py`. Its finalizer closes process-shared Redis
clients and the SQLAlchemy async engine on the event loop that owns them,
before `IsolatedAsyncioTestCase` closes that loop. Direct inheritance from the
stdlib async test case is prohibited by a backend contract test so a new suite
cannot silently reintroduce cross-loop Redis/asyncpg cleanup warnings.
The shared base retains asyncio debug mode but uses a five-second slow-callback
threshold for real PostgreSQL integration steps; dedicated performance gates,
not the generic unittest 100 ms threshold, own latency acceptance.

Never add an individual ordinary test by editing GitHub workflow YAML. Do not
hide deterministic failures with grep exclusions or silent retries. A flaky
test is explicit test debt with an owner, not a reason to weaken a gate.

### Web hermetic ownership

The web package has three deterministic owners: source contracts, full hermetic suites and the isolated image-inventory WebKit fixtures. `test:source-contract` owns source assertions; [`playwright.source-contract.config.ts`](../apps/platform_web/playwright.source-contract.config.ts) must not define `webServer`. Local [`platform_web_hermetic.sh`](../tools/platform_web_hermetic.sh) still runs the full suite. Hosted `web-hermetic` uses one exact-source standalone build artifact, a core runner and two independent smoke runners (`desktop-mobile`, `wide-tablet`); each smoke VM verifies the source/run/attempt binding and starts its own Next and mock API servers. The smoke aggregate requires both rows and the unchanged project union. Core owns source-contract, serial auth lifecycle, participant, SSR diagnostics and image-inventory; auth keeps one worker with its isolated PostgreSQL/Redis services. Phase timing reports contain only source/run/attempt identity, fixed phase names, duration and result; the aggregate rejects missing, extra, failed or mismatched reports. Its pure Node objective-screenshot contract checks closed diagnostic fields, privacy and original-error preservation before browser startup. After WebKit it passes generated body-only, hook-only and combined producer payloads through the reporter, ephemeral guard reader, actual `public_browser_counts_line` publisher and retained-report validator before cleanup; missing fixtures fail. `live-user-browser-gate.spec.ts` exercises the shared UserQA observer with a local routed page and verifies closed category/phase counts, privacy and caps. The smoke and participant contours use fresh API/web processes (`reuseExistingServer: false`). The image fixtures use no server/API/database/external images; WebKit covers 128 dynamically added lazy images, immediate `IntersectionObserver` source assignment, an oversized request URL that overflows request-start membership after more than 64 starts, a same-node responsive `currentSrc` generation change and a deliberate failed tail image retained in the bounded diagnostic sample. Inventory completion still requires every image loaded with a current source and three identical full-DOM snapshots (two equal-signature comparisons) within the fixed 30-second budget.

When hosted-services preflight blocks `web-hermetic`, run the focused WebKit producer and reporter/guard roundtrip from `platform/`:

```bash
TASK_WEBKIT_DIR="$(mktemp -d /tmp/oldsparky-image-inventory.XXXXXX)"
trap 'python3 -c "import shutil,sys; shutil.rmtree(sys.argv[1], ignore_errors=True)" "$TASK_WEBKIT_DIR"' EXIT
mkdir -m 700 "$TASK_WEBKIT_DIR/build"
python3 tools/platform_web_hermetic_browsers.py --web-root apps/platform_web --output "$TASK_WEBKIT_DIR/browsers"
(cd apps/platform_web && PLAYWRIGHT_BROWSERS_PATH="$TASK_WEBKIT_DIR/browsers" PLATFORM_WEB_HERMETIC_BUILD_DIR="$TASK_WEBKIT_DIR/build" ../../tools/platform_run_quiet.sh "WebKit image inventory contract" -- ../../tools/platform_web_npm.sh run test:image-inventory:webkit)
(cd apps/platform_web && \
  PLATFORM_WEB_IMAGE_INVENTORY_BODY_FIXTURE="$TASK_WEBKIT_DIR/build/producer-image-inventory-body-v2.json" PLATFORM_WEB_IMAGE_INVENTORY_BODY_REQUEST_FIXTURE="$TASK_WEBKIT_DIR/build/producer-browser-request-failures-body-v1.json" \
  PLATFORM_WEB_IMAGE_INVENTORY_HOOK_FIXTURE="$TASK_WEBKIT_DIR/build/producer-image-inventory-hook-v2.json" PLATFORM_WEB_IMAGE_INVENTORY_REQUEST_FAILURE_FIXTURE="$TASK_WEBKIT_DIR/build/producer-browser-request-failures-hook-v1.json" \
  PLATFORM_WEB_IMAGE_INVENTORY_BOTH_FIXTURE="$TASK_WEBKIT_DIR/build/producer-image-inventory-both-v2.json" PLATFORM_WEB_IMAGE_INVENTORY_BOTH_REQUEST_FIXTURE="$TASK_WEBKIT_DIR/build/producer-browser-request-failures-both-v1.json" \
  ../../tools/platform_run_quiet.sh "Live count reporter contract" -- ../../tools/platform_node.sh tests/support/live-count-reporter-contract.cjs)
```

Focused standalone diagnosis must mirror the exact case's project/config fixture settings and test deadline, including `test.setTimeout`; raw `browser.newContext()` lacks `@playwright/test` fixture defaults. Keep collector `timeoutMs` separate from the test-body budget and wait for the same route, app shell and content response before image attribution. It earns no canonical QA credit and does not replace exact-SHA `web-hermetic` CI or the owner full-suite live-QA wrapper.

The responsive smoke project owns `desktop`, `wide-1300`, `tablet-820` and `mobile-layout`; the explicit desktop-only list
in [`playwright.config.ts`](../apps/platform_web/playwright.config.ts) is owned only by `desktop`. The participant-progressive suite owns a sequential one-worker contour and explicit desktop/mobile projects in [`playwright.participant.config.ts`](../apps/platform_web/playwright.participant.config.ts). Do not infer viewport ownership from a test name or silently add exclusions; update the owning config and contract test with matrix changes.

The `platform-routes.spec.ts` suite owns raw SSR (`page.goto()`), SPA URL/DOM and password-login Turnstile: pending login stays alert-free; rejected retries keep actionable errors visible.

## Local and GitHub verification

Use the canonical registry for focused local feedback, then run each affected owner gate; impact planning is advisory.

Replace example paths/selectors with current changes. Draft owners run `draft-edge`; its local `v1` build does not replace hosted room acceptance. Backend needs `backend`; web needs `web-quality` and `web-hermetic`.
`backend-unit --focused` is DB-free; `backend` needs DB, Redis and privileged resources. Run `ci` for a full local pass; Actions remain the release authority. `test_platform_cpu_profile` owns API cProfile safe-ID projection/category conservation and parent parser cases in `performance-contract`; `frontend-audit-regressions.spec.ts` owns the V8 sample interval/cap and safe function-ID projection under web gates. Keep the `platform_cpu_diagnostic_plan.py`, `platform_cpu_diagnostic_pair.py` and `platform_workflow_remote_dispatch.py` projections synchronized; tests verify raw frame names and paths do not escape.

Changes to the CPU profile row schema must also run the downstream remote-dispatch contract before the full privileged contour. Its positive fixture is `tests.test_platform_live_qa_wrappers.LiveQaWrapperContractTests.test_cpu_diagnostic_dispatch_uses_closed_canonical_stdin`; keep its web `sample_class_counts` conserved with `sample_count` and preserve the API row's explicit `null`. Run that focused case from `platform/` with the canonical quiet wrapper; the full `backend-privileged` gate remains required in CI.

When the local runner cannot create PID namespaces, run the other `performance-contract` IDs as a local subset. Keep the summary outside the repository; hosted CI still requires the full contour.

```bash
cd platform
.cache/platform-ci-venv/bin/python -c 'from tools import platform_test_catalog as c; from tools.platform_verify import main;
r = c.TEST_NONROOT_PID_NAMESPACE_REQUIREMENTS; ids = [x.test_id for x in c.cases_for_contour("performance-contract") if x.test_id not in r];
raise SystemExit(main(["performance-contract", "--focused", *ids, "--summary", "/tmp/performance-contract-focused-summary.json", "--quiet"]))'
```

Report `LOCAL GATE BLOCKED` when local requirements are unavailable; never spoof runner markers or claim full-contour success.

For full local Python gate dependencies, see [the development guide](development-guide.md#python-dependency-ownership).

The privileged storage-maintenance host-contract test requires its catalogued GitHub-hosted Linux markers; local runs report `LOCAL GATE BLOCKED` and hosted Security CI remains required. Never spoof markers or skip host-safety checks.

For packaged LiveQA spec/support-import or `RUNTIME_SOURCE_FILES` changes, run this read-only stdlib source-closure preflight from `platform/` before pushing: `/usr/bin/python3.12 -I -B -c 'import sys; from pathlib import Path; sys.path.insert(0, "tools"); import platform_build_live_qa_runtime as r; r.validate_runtime_source_imports(Path("apps/platform_web"), r.RUNTIME_SOURCE_FILES)'`. Exit 0 with no output confirms recognized relative imports resolve to declared package members; failure blocks the push until corrected. `test_platform_release_build_contract` owns staged source fixtures and `test_platform_validate_release_artifact` owns archive validation: include imported helpers in the fixture and builder/installer/validator closures, require helpers conditionally on imports, preserve historical importless archives and keep a negative missing-helper fixture.

### Python CI dependency contract

`requirements-platform.txt` owns runtime inputs used by the release artifact;
`requirements-quality.txt` owns direct lint/security inputs. The canonical
non-editable Python CI environment is generated from
[`requirements-ci.in`](../requirements-ci.in) into
[`requirements-ci.lock.txt`](../requirements-ci.lock.txt) with
`tools/platform_generate_ci_lock.sh`. The lock contains every transitive
runtime, test/quality and security package, including exact hashed `pip`,
`setuptools` and `wheel` bootstrap pins.

The generator's separate
[`requirements-ci-locker.lock.txt`](../requirements-ci-locker.lock.txt)
pins pip-tools and its own transitive bootstrap set. Default generation stays
byte-stable under current-lock constraints. Full `--update` may refresh every
pin; focused `--upgrade-package NAME==VERSION` changes only that pin and fails
closed otherwise. [`requirements-ci.lock.meta.json`](../requirements-ci.lock.meta.json)
records the nested input closure, target, toolchain versions and digests; new
`-r` includes cannot bypass it.

The lock is currently scoped to Python 3.12 on Linux x86_64 because the
platform and quality pins include native wheels. The generator and installer
fail closed for another interpreter or architecture; a new runner target
requires its own generated lock and an explicit workflow contract. The
`platform-security.yml` Python jobs all call
[`tools/platform_install_ci_python.sh`](../tools/platform_install_ci_python.sh),
which creates a fresh virtualenv, installs only the lock with
`--require-hashes --only-binary=:all:`, and runs `pip check`. Missing or
malformed lock inputs are errors, never a skipped dependency contour.
The installer and generator sanitize ambient pip configuration through
[`tools/platform_ci_pip_env.sh`](../tools/platform_ci_pip_env.sh), use only
the canonical PyPI index, and never forward extra indexes, trusted hosts,
find-links, certificate paths or proxy variables.
The `security` gate runs `pip-audit` from the hash-locked CI environment against both `requirements-ci.lock.txt` and the separate release/runtime `requirements-platform.lock.txt`. This keeps the audit tool pinned while checking every locked deployment dependency; setup-python caches follow the CI lock, and local bootstrap stays separate from hash-locked CI.
`backend-static`, `backend-integration`, `release-runtime` and `release-runtime-real` use `ubuntu-latest`; `backend-privileged` and `verification-contract` remain on
`ubuntu-24.04`. Keep jobs current and adapt fixtures/tooling to their contract. The privileged builder validates
setup-python 3.12 source/ABI, copies to private root-owned storage, then restores prefix mode 0700 after `cp -a`.
Check symlink containment, strip group/other write from copied non-symlinks and assert the predicate. Restrict
`LD_LIBRARY_PATH` to the copy; both venv bases resolve inside it. Full smoke checks each command, ABI/layout,
clean-env imports and both venvs; early-exit output is not a pass. Git archive excludes the copy/venv. Privileged
tests set `PLATFORM_RELEASE_PYTHON` to their actual interpreter; fake venv probes answer metadata queries.

GitHub Actions owns runner images, service containers, dependency bootstrap,
parallelism, caches, artifacts, permissions, environment authorization and
commit statuses. The security workflow invokes stable gate IDs and retains
parallel full-route jobs; reduced routes skip only gates absent from their
manifest. Its aggregate `platform-security-build=success` status for the exact
tested execution SHA remains the release authority; the workflow names that
value `TESTED_SHA=${{ github.sha }}` for pull-request synthetic merges, pushes,
merge queues and manual dispatches. On a pull request, the source-head SHA is
used only for the changed-file diff and never replaces `TESTED_SHA`; the
trusted default-branch SHA used to check out the classifier is separate
implementation provenance. Manual commit statuses are published only for
`push` and `workflow_dispatch`, and target `TESTED_SHA`. A local pass is
neither necessary nor sufficient for deployment.

The auto-deploy and production-deploy provenance gates read the exact
commit's paginated raw status rows through GitHub's [list commit statuses
endpoint](https://docs.github.com/en/rest/commits/statuses#list-commit-statuses-for-a-reference).
The auto-deploy page assembler retains each row, including `creator`, and the shared validator
requires the exact context/state, `github-actions[bot]` creator, attempt URL,
run attempt and target SHA before a status can authorize release behavior.

## Production and performance boundaries

Deployment smoke runs only after immutable deployment activation and checks
that the exact SHA started and critical interfaces are alive. Live public and
destructive user QA are separate operator contours with their own identities,
confirmation and cleanup rules.

The tracked browser journeys `apps/platform_web/tests/smoke/live-launch.spec.ts` and `apps/platform_web/tests/smoke/live-user-journey.spec.ts` belong to their respective production launch and Live User QA workflows; run only against the exact deployed `dev` SHA through those workflows, whose supervisors own fixture cleanup. When changing the public launch cases, update the reporter title/key contract, Python wrapper and guard diagnostic IDs, and both exact-total consumers (`.github/workflows/platform-live-launch.yml` and `platform/tools/platform_maintenance_qa_evidence.py`) with their owner tests. Keep the reporter's closed failure-ID map complete for every discovered public title. Static relative imports from the launch spec must be included in the immutable runtime builder and installer allowlists; the runtime-builder fixture verifies the packaged import closure and rejects a missing helper. The objective-patch case checks the current index/detail and durable asset URLs; its source-aware ownership and semantic checks are hermetic. Dispatch and recovery procedures are in [the CSP live-QA runbook](csp-live-qa-runbook.md).
The `test_platform_live_qa_wrappers` module belongs to `backend-privileged`. It owns fixed-enum early-stage diagnostics and the `engine_preflight` ordering/mode contract; `test_platform_live_qa_guard` owns the exact installed wrapper and locked child command. Preflight runs after `identity_report` and before account installation/provisioning under the existing QA UID, locks and read-only mounts; it has no account or database fixture. Only enumerated stages/checks are exposed. Failures before the trusted Python dispatcher starts remain unclassified, and markers do not change workflow failure or cleanup behavior. The public browser wrapper stdout is exactly three lines (counts, child diagnostic, teardown); informational success text is stderr-only, and wrapper tests feed actual success output through the supervisor parser.
The same module owns public browser failure-report validation, private root-store publication/retention, exact gate/source/marker binding, cleanup survival, identity-only fallback publication when rich evidence is absent/invalid, closed failure-summary transport, Playwright exit-1 classification, count-protocol FD fallback and same-invocation confirmed Public failure cleanup. Cleanup tests bind successful provisioning, complete guard counts, closed teardown, idle/locks, exact roster recovery/absence and bounded `cleaned`/`recovery_required`/`not_attempted` outcomes without UserQA pass credit. They also cover `provision=false` terminal failure publishing the canonical recovery inventory while the Public path remains database-read-only. The guard suite owns strict retained-bundle owner identity; the separate stale-bundle suite keeps its original four-hour eligibility. Workflow tests validate failure identities against attempt counts and retain cleanup projection for failed Playwright runs and `run_status=passed` runs rejected by Public failure-count policy; reports remain `status=failed`. `test_platform_cleanup_live_user_qa` owns a same-verification-session zero-count cleanup proof; `test_platform_live_qa_guard` verifies its source/app/marker/gate/inventory binding and durable latest-receipt publication before state removal. The new `test_platform_live_user_qa_browser_gate_evidence` module owns the CJS writer-to-ephemeral-reader-to-publisher-to-retained-guard round trip and the status-43 shell protocol regression in `backend-privileged`. `web-hermetic` owns the CommonJS reporter's closed title-to-ID map, independent identity sidecar, nested image-inventory v1/v2 compatibility, UserQA browser-gate v2/v3 lifecycle/privacy/bounds, safe locations and byte/mode limits. Browser-gate v3 adds finite origin-family, context-role and journey-checkpoint fields only to failed-request events; v2 remains readable and the event fields never suppress gate failures. Browser-gate evidence tests also validate matching-test-only navigation, decoded-image and screenshot diagnostic attachments while preserving legacy records. These tests need no production QA fixture.
The same module owns the nested Live User QA timeout route: the fixed desktop journey gets its browser-child budget, other captured browser actions retain the default, and dispatcher timeout tests verify process-group termination. `test_platform_release_audit_hardening` also owns the fixed dispatcher-budget and unchanged-operation-limit assertions.
The `workflow_dispatch` `control_email` and live `marker` values cross the
production boundary only after the dependency-free canonical parser applies a
bounded ASCII grammar. The runner writes the accepted fields to a mode-0600
JSON handoff; an invalid value stops before SSH credentials, keyscan or an SSH
command is reached. SSH carries only the fixed
`platform_workflow_remote_dispatch.py` mode on its command line and the JSON on
stdin. Every immutable dispatcher invocation is explicit
`/usr/bin/python3.12 -I -B`; `-I` supplies import isolation and `-B` prevents
bytecode writes into root-owned generations. The remote dispatcher rejects a
host-generation invocation without `-B` before loading sibling code and emits
`python_bytecode_disabled=1` in its capability contract. The host capability
test runs under a bounded file-size limit and compares the complete inventory
before and after the self-test, including the absence of `__pycache__`/`.pyc`.
The remote dispatcher validates the closed schema again before passing values
as data to a fixed-argv helper, and no email, marker or parser detail is
printed into a public report. The adversarial workflow contract covers shell
punctuation, quoting, newlines, command substitutions, option-like prefixes,
Unicode/control/NUL-equivalent values and overlong values.

The same guard owns exact operator confirmations, lower-case 40-character
production SHAs, strict UTC timestamp shapes and bounded numeric dispatch
inputs in the release-recovery, service-recovery, storage-maintenance, origin
proof and runtime-diagnostics workflows. Each of those workflows checks the
reviewed guard before exposing an SSH secret; host-side revalidation fails
closed when the installed helper is absent or returns an error. The canonical
load-profile registry remains the owner of profile IDs and dispatchability.

The canonical load-profile registry is `platform/performance/`; it owns profile IDs and dispatchability. Profiles bind fixture shape, logical actions, HTTP attempts, concurrency, retry semantics, expected status, correctness, resource evidence and cleanup. The generator runs on GitHub-hosted runners; production hosts perform only bounded fixture, observer and exact-cleanup work.

External-load evidence binds exact source SHA, profile ID/version/digest, run ID, fixture shape, actions, HTTP attempts and outcome. Correctness and exact cleanup are required for acceptance; canceled runs use the run-keyed abort/cleanup workflow. `test_platform_external_load_workflow_contract` owns cleanup-evidence handoff through origin artifact and evaluator sanitization, plus observer shutdown ordering. `test_platform_source_binding_dispatch`, `test_platform_cleanup_retained_orphan` and `test_platform_retained_load_export_executor` own no-start proof, zero-credit receipts and lock/process/path refusal. `test_platform_secret_job_isolation` owns secret-job separation.

Production workflow secrets remain step-local; candidate checkout/build/load and environment-approved SSH run in separate fresh jobs. Secret-bearing jobs never check out or execute candidate code and consume only fixed-schema handoffs or immutable artifacts after exact target SHA, artifact digest and provenance validation. Cleanup failures fail closed. Detailed external-load transport, abort and cleanup procedure is in the [external-load safety guide](performance-external-load-safety.md); production SSH procedure is in the [deployment runbook](deployment-runbook.md).

The production-deploy DAG always schedules its dispatch validator; validator and non-secret build must both pass before the exact artifact reaches a production job without checkout or candidate build tools. `verification-contract` owns this assertion. Credential setup uses a literal per-workflow `$RUNNER_TEMP/...-ssh` directory and rejects symlinks. `always()` cleanup removes only named credential/config/socket paths, verifies absence, clears `SSH_DIR`, and gates later artifacts; cleanup failure fails the job. Host-key checks use two fresh bounded mode-600 scans, require one pinned exact-host Ed25519 record, and expose only bounded diagnostics. `test_platform_release_audit_hardening` owns workflow-wide secret scope, retries and cleanup; read-only runtime diagnostics publish fixed-schema summaries and fail closed on producer/helper errors.

Before workflow edits, run from `platform/`: `python3 -m unittest tests.test_platform_release_audit_hardening.ReleaseHardeningContractTests.test_all_workflow_ssh_secrets_are_scoped_to_trusted_run_steps`. For source-binding changes, run `/usr/bin/python3.12 -m unittest tests.test_platform_secret_job_isolation tests.test_platform_external_load_workflow_contract`; hosted `backend-privileged` retains the full modules. Credential transport tests preserve the nested `age/age` archive location, encrypted inputs/manifests, descriptor binding and cleanup; never publish plaintext fixture credentials or accept caller-provided bindings.

Every accepted performance result binds the exact run, and cleanup must pass before acceptance. The matching abort/cleanup workflow is keyed by that run ID.

CPU-pair contracts belong to `test_platform_cpu_profile` and `test_platform_external_load_workflow_contract`: bind runner `SOURCE_GIT_SHA` independently from application `APP_TARGET_SHA`, validate CSRF as the issuer's 43 URL-safe characters, period, and 64 lowercase hexadecimal HMAC, and exercise the fixed two-key `/proc` environment projection without copying unrelated values. The CPU profile owner also covers the root-plan refusal token across helper, dispatcher and runner, verifies that cleanup errors retain a distinct code without replacing the first run failure, and checks the fixed stage/exception projection for handled failures after plan preparation. CPU-only abort evidence remains separate from canonical measurement results and cannot set namespace closure or award diagnostic credit. Keep session-token validation separate and preserve authentication, profiling, pairing and threshold guards. The web-quality gate checks the Node emitter against `tests/fixtures/cpu-diagnostic-memory-complete-v1.protocol`; the Python CPU-profile owner test consumes that same golden event and evaluates the complete cgroup projection, while rejecting legacy field names. This keeps the Python contour independent of an unpinned Node executable. Missing canonical interpreter means `LOCAL GATE BLOCKED`; supplemental tests are reported separately. `test_platform_external_load_workflow_contract.test_pair_job_source_binding_reaches_parent_worker_and_sanitizer` owns the workflow handoff boundary: it executes the exact exporter in the no-secret resolver job against synthetic verified-no-op input and manifest, then exercises the actual output mapping and parent, isolated-worker and sanitizer readers. `test_platform_secret_job_isolation` ensures this exporter stays outside SSH-bearing jobs. For workflow/source-binding changes, run both full modules from `platform/`: `/usr/bin/python3.12 -m unittest tests.test_platform_secret_job_isolation tests.test_platform_external_load_workflow_contract`. These tests reject missing or mismatched bindings and preserve the same-source empty-binding path; do not add caller-provided overrides or weaken the manifest loader.

External-generator capacity attribution is owned by `test_platform_external_load` and `test_platform_evidence_privacy`. Behavioral tests exercise the actual closed-loop and paced producers: unavoidable positive start jitter does not become a permanent client-limit verdict, while sustained p99 queue/schedule lag beyond the 2 ms diagnostic floor does. The floor affects only capacity attribution; raw timing and SLO acceptance remain unchanged. Runner quota claims require bound outer cgroup evidence and sanitizer cross-checks against the paired client timing/resource samples; missing or inconsistent evidence remains UNKNOWN. The external-load workflow contract also verifies the optional SSR concurrency input crosses the validator's explicit environment allowlist into its closed handoff.

## Contract self-test

The privileged contour owns immutable recovery-bootstrap tests (`tests.test_platform_recovery_bootstrap`), including the paired AUTO/child contract that permits a skipped backup only for strict docs-only reconciliation and rejects recovery no-backup attempts; backend-tool-contract owns cumulative-baseline provenance tests (`tests.test_platform_workflow_provenance`), including source-runtime status tuples and the separate requirement for both fresh exact-target runtime-proof gates.
Verification-contract owns failed-report caller tests and the synthetic `unittest.subTest` accounting regression: multiple failures/errors count as one executed parent ID while native failure/error rows remain in the summary. Backend-tool-contract also owns the deferred-origin budget-failure pipeline (`tests.test_external_load_pending_origin_pipeline`).
Contract tests cover closed bundles, exact manifest/provenance schemas, content-addressed installation, receipt identity, migration-uncertainty guards, and secret/SSH ordering. `tests.test_platform_release_systemd_state` covers operation-ID/path/inode mismatch, helper-manifest tampering and rollback-target retry binding; `tests.test_platform_release_recovery_boundaries` covers rollback/recovery subprocess faults, gated recovery forward to authenticated E, and the schema-2 pre-open host-proof fixture. `tests.test_platform_install_nginx` and `tests.test_platform_nginx_public_gate` cover the exact rendered readiness directive tuple, the candidate-only `satisfy all` transform, inherited authorization rejection, and receipt-bound policy digest; the non-C application vhost remains unchanged.
`test_platform_release_recovery_boundaries` remains `backend-privileged` and owns populated-quiesce quarantine, exact-receipt resume, fail-closed identity/collision cases, and the separate signed `prune_quarantined_candidate` transaction. Its first-install migration case runs the real nested Alembic wrapper against the real renderer with a legacy API projection and stubs only the final Alembic command. Pruning fixtures prove original receipt bytes stay unchanged, only the exact consumed candidate is removed, tombstone replay does not touch paths, stale F/receipt/sidecar/pointer bindings refuse, mutation before the first unlink stops, interrupted deletion resumes only the same stage inode, and symlink/mount/cross-device trees are not followed or removed. Recovery-bootstrap tests own signed capability, workflow source-bound U/F argument and success-marker contracts, as well as attestation variants and the legacy-v2 no-systemd bridge; live recovery remains workflow-only. Generated Python fixture sources for smoke/reconcile/Nginx/acceptance/gate are compiled before write; source-only diagnosis may AST-extract literals and compile but must not import fixture modules, call builders or launch scripts. Gated copied-runtime failure evidence is mode-0600 and limited to an allowlisted component/result or preflight class/result; it excludes arguments, environment values and child output.
Migration diagnostics use a bounded mode-600 local temp report retained on failure; CI does not upload it, and ephemeral runner files disappear after the job. Composite SSR observer/control failure fingerprint projection remains owned by the existing `test_platform_cpu_profile` performance-contract module. The test_platform_cpu_profile_conservation module separately owns the real-cProfile API summary conservation boundary: category CPU and call totals, bounded overflow folding, the exact plan collector and pair validator, and the SSR telemetry projection. It imports the checked-out `python_packages.platform_infra` package directly from the platform root without changing `sys.path`.

The `docs` gate checks document shape, repository-local links and project skill
frontmatter/interface metadata. `verification-contract` checks registry/CI
membership, workflow gate names, classifier route ownership and artifact
guards, direct command duplication, exclusion bypasses, backend discovery,
hermetic suite registration, production reachability from `ci`, documentation
gate IDs, load-profile schema/deduplication, workflow-owned load budgets and
the external-generator topology. Keep it deterministic and small enough to run on every CI change.
