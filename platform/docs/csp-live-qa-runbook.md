# Platform CSP and live QA runbook

- Status: Active how-to
- Owner: Production operator
- Last reviewed: 2026-12-27

This document owns CSP policy and explicit production browser/user diagnostics.
Normal candidate acceptance, release and install-transaction recovery are owned by
[`deployment-runbook.md`](deployment-runbook.md); application rollback and
interrupted rollback recovery are owned by the
[production rollback runbook](production-rollback-runbook.md).

## Preconditions

1. Commit the reviewed release scope and preserve unrelated work. Release
   metadata records `HEAD`; never build an artifact from dirty release sources.
2. Run focused checks and all gates required by the changed owners.
3. Confirm migration expand/rollback compatibility.
4. Confirm services healthy, disk has at least `max(5 GiB, 10% of total
   capacity)` available and at most 90% conservative use, and protected
   `current`/`previous` releases.
5. Create a fresh restore-verified backup.

## Build

Build and publish through the canonical GitHub Actions release chain on `dev`:
exact-SHA `Platform security and build`, source-bound backup proof and
automatic production deployment. Follow the current source bindings,
preconditions and recovery steps in the
[`deployment-runbook.md`](deployment-runbook.md). Do not build or install a
normal production release with local release scripts.

Every CSP release is built once as an immutable enforced release. There is no
production Report-Only candidate or temporary mode switch. The build gate
requires byte-identical direct requirements, the tracked hash-locked Python
lock, generated freeze, wheelhouse manifest and web package lock. Every build
installs the hash-locked `requirements-platform.lock.txt`, regenerates the
sorted freeze and refuses any package-pin difference before packaging.
Dependency updates require their own reviewed release. Release builds require
the exact reviewed Node `26.3.1` and npm `11.16.0` toolchain recorded in
`RELEASE.json`.

Record the tarball path, SHA-256 and source commit from `RELEASE.json`.
Verify the adjacent immutable checksum before installation; the installer
repeats this check and refuses malformed archives before extraction:

```bash
(cd platform/dist/releases && \
  sha256sum -c <release-slug>.tar.gz.sha256)
```

## Stage and activate

Normal release activation is automatic and follows the
[`deployment runbook`](deployment-runbook.md). The target archive and original
baseline E archive must pass the workflow-only `candidate-acceptance` job
before production starts; neither Public QA nor authenticated UserQA substitutes
for that evidence. The installed C controller closes public Nginx and drains
old workers before it changes runtimes or release pointers. It starts API,
web, worker and required timers with final production configuration behind the
closed gate, validates the exact installed Nginx configuration, and opens the
fixed public gate only after bound host readiness evidence passes.

Do not print the shared environment, invoke low-level deploy/preflight tools on
the normal route, or operate the public gate outside the controller. Recovery
and rollback use their linked owner runbooks. Enforced CSP stays mandatory;
the nonce-capable web process owns the document policy and Nginx remains
CSP-free.

## Nginx changes

The fixed C controller owns Nginx installation and gate transitions. It first
closes the public vhost and verifies old worker drain, stages the validated
candidate config without reload, then validates the installed config and
dependencies before reloading while still closed. Any failed or ambiguous
transition keeps the gate closed and the durable operation record. The local
private Host/SNI checks are read-only; the public CDN route is a read-only
post-open monitor because edge cache state cannot be proven before opening.

## CSP production change

1. Build one immutable release with the enforced policy described in the
   [security runbook](security-runbook.md). Do not deploy a temporary
   Report-Only policy.
2. Require exact-SHA Security/classifier success and the exact target plus
   baseline E candidate receipts before production mutation. The acceptance
   suite requires all ten exact browser IDs to pass, with no skip or flake and
   proven fixture cleanup. Public and UserQA are post-deployment QA, not
   prepublication gates; successful normal deploys start their sequenced run
   through the exact automatic handoff below.
3. After the fixed gate opens, observe the enforced release. There must be no
   unexplained first-party CSP report, missing/duplicate/wrong-mode header,
   nonce/cache failure, new 5xx/service warning, queue/DB pressure or accepted
   performance regression. Classify browser-extension noise without weakening
   the policy.

Any wrong CSP mode, unexpected directive/source, reused or short nonce,
nonce-bearing cached HTML, live-user cleanup failure or unexplained first-party
violation stops progression. Keep `eval()` and inline style attributes
blocked in production. Do not add sources to silence a report. The exact policy,
ownership and report limiter are in the [security runbook](security-runbook.md).

## Automatic post-deployment QA and explicit diagnostics

After a successful `mode=deploy` or app-bearing `mode=baseline-reconcile`, the separate handoff authorizes Public QA, authenticated UserQA and cleanup for that exact deployment. Require the validated actual-deployment receipt and four nonempty production job outputs covering artifact ID, artifact digest, receipt SHA-256 and mode. The secret-free handoff derives expected source from `github.sha` and release slug `gha-<run-id>-<attempt>-<first-12-sha-digits>` from the same workflow run. Before dispatch, the sequencer must match all six fields to authenticated artifact metadata and the canonical receipt. Missing or conflicting evidence earns no QA credit. For automatic deployments, confirm the [Cloudflare maintenance checklist](cloudflare-production-checklist.md#temporary-deployment-maintenance) binding before the sequence. Require the exact successful `wait-userqa` result with matching child ID and source, then verify removal of the exact route and Worker with bounded read-only polling of both inventories and a visitor HTTP 200 without a maintenance marker. Poll only while both inventories still match the exact pre-write state. Stop on any unexpected change. A failed edge cleanup after successful UserQA cleanup leaves the sequencer failed. Preserve the separate install and QA evidence, confirm public state read-only and never replay the children or repeat DELETE. A detached maintenance Worker blocks activation unless the single authorized deployment verifies the [failed upload, intervening outcomes and account evidence](cloudflare-production-checklist.md#verify-the-failed-upload) and removes only the audited script before setup. The audit grants no QA credit or repair authority. Follow the [inventory review procedure](cloudflare-production-checklist.md#verify-and-recover) before any repair. A skipped step, failed handoff or missing cleanup leaves maintenance in place. Diagnostics cannot authorize reopening.

Preflight, recovery-deploy, failed/cancelled production and cumulative no-op reconciliation skip QA; a no-op has no receipt or QA obligation. The sequencer binds the receipt to its authorization, rechecks terminal parent success, deployment status and receipt before live work, and prevents duplicate parent claims.
The duplicate check reads up to 10,000 sequencer runs in pages of 50. For `stage=api reason=response_too_large`, retain the parent and sequencer run IDs and attempts, then identify which response exceeded 1 MiB before recovery.

Dispatch/upload errors leave handoff unconfirmed because the child may already exist; the sequencer validates any authorization and only exact Public, UserQA and cleanup receipts earn credit. Check exact parent/sequencer receipts before recovery; never directly dispatch or repeat an authorized delivery. Handoff failure does not alter install success. Public QA does not exercise auth or Turnstile; candidate browser acceptance belongs to [test-suite governance](test-suite-governance.md).

The trusted `platform_live_browser_qa.sh public` stdout is a fixed three-line protocol (counts, child diagnostic, teardown); success text is stderr-only, and extra/missing lines fail closed before Public failure cleanup.

Both child workflows and UserQA cleanup/absence must pass for QA credit. A failed launch earns no credit; route by trusted evidence and never reuse an uncertain roster:

- A pre-roster provision refusal preserves the prior bundle. Use the [`provision=false` Public QA and UserQA route](csp-live-qa-failed-provision-recovery.md). If that read-only Public run ends in a confirmed terminal browser failure, its trusted supervisor publishes the exact retained-roster recovery inventory and reports `recovery_required`; it does not mutate database rows. Run the exact-state recovery below immediately, without waiting for stale-bundle age. The Public result stays failed and earns no QA credit.
- After provisioning, automatic cleanup requires trusted `failed/browser_qa` status, complete
  non-interrupted counts proving a failed/timed-out attempt, a closed child diagnostic, and
  successful trusted teardown. A count may say `run_status=passed` when its validated failure
  predicate rejects an actual failed/timed-out attempt; rely on the sanitized outcome, not raw counts.
  The immutable supervisor validates marker, helper, sources and locks; it never launches UserQA
  or credits the parent. In the sanitized report, `public_failure_cleanup.status=cleaned` confirms
  exact roster/test-data absence and state removal; bundle/helper remain until rotation. A fresh
  marker's next `provision=true` run can replace them after its locked absence check, without
  waiting four hours. `recovery_required` supplies the state basename for
  [exact-state recovery](csp-live-qa-runbook.md#exact-liveqa-state-recovery). With
  `not_attempted`, retain and recover the roster. The launch remains failed in every case.
- For interruption, incomplete evidence, unknown publication or other ambiguity, retain exact state
  and use [exact-state recovery](csp-live-qa-runbook.md#exact-liveqa-state-recovery). Use
  [stale-bundle recovery](liveqa-stale-bundle-recovery.md) only when age and exact-roster
  preconditions hold.

For confirmed `provision=false` terminal failure, exact recovery removes the 13 QA users and validated QA-owned data, proves absence, then removes the state; only the two fixed bundle/helper files remain as metadata for the next locked fresh-marker provision, which replaces them after exact absence without a four-hour wait. Those two files do not accumulate. Start another run only after cleanup/absence or canonical recovery. Public failure is never UserQA success. After successful UserQA, follow [post-UserQA cleanup](liveqa-post-userqa-cleanup.md).

The credential-bearing journey never runs a candidate checkout or unverified mailbox helper. The source-only `liveqa-runtime` manifest v3 adds confined declared `engine_links` to the v2 keys (no `source_sha`); its engine-tree digest uses the typed, domain-separated `oldsparky-liveqa-engine-v2` encoding for regular-file digests and exact symlink targets. The provider manifest v2 binds `source_sha`, carries the same link map and installs candidate-owned bytes under `provider-runtime`; prior complete v1 generations remain immutable at `runtime` and may serve only when their exact engine map and package-lock digest match. Activation checks Node 26.3.1, package lock, required Playwright packages, browser roots, Chromium sandbox and the exact file/link maps under the release lock, then records the provider generation in the digest-bound payload before switching active. Missing, stale or incompatible providers fail closed; no environment or candidate-checkout path is trusted. Provider hashing stays bounded by signed member limits; release bootstrap validates the full archive before omitting only the wheelhouse and standalone web bundle from its temporary control tree. For current failure handling, see the [fail-closed provider recovery guidance](liveqa-provider-recovery.md); its archived operation is eligible only for its recorded source and artifact.

The runtime contract treats one installer-produced payload as one identity: standalone dispatcher `verify`, safe-env `validate-runtime` and root guard payload/runtime-root resolution must agree before activation. Only source-owned typed `engine_links` materialize in the payload; an external provider's validated link map remains metadata and creates no local `provider-runtime` links. A mismatch fails closed.

The fixed root-owned supervisor at
`/root/.oldsparky/liveqa/platform_live_user_qa_trusted.sh` (mode `0755`) then
dispatches only that active generation; a missing, stale, symlinked or
interrupted installation fails closed. The host still needs the dedicated
account/AppArmor profile. Run as root and first create the root-only bundle
through the public shell wrapper:

The root-only generation remains under `/root`, which the dedicated browser
identity cannot traverse. The trusted runner therefore binds the validated
suite and engine directories read-only into unique
`/var/lib/oldsparky-liveqa/runtime-suite-<source-sha>-<gate-nonce>` and
`runtime-engine-<provider-sha>-<gate-nonce>` paths in the transient systemd
unit's private mount namespace. The aliases exist only for that collected
unit and are removed after its processes have exited; the host mount table and
generation ownership do not change. The browser's preseeded input, home,
temporary files and test results remain in its dedicated writable
`/run/oldsparky-liveqa` gate.

The generation manifest includes the launch supervisor's direct script and data dependencies, including the provisioning shell wrapper, its Python implementation and reviewed AppArmor profile. Reconciliation rejects an incomplete required-member set. Before any account installation or provisioning, the supervisor runs the fixed `web/tests/support/live-engine-preflight.cjs` through the existing `engine-preflight` wrapper mode after identity checks. It opens and closes an `about:blank` page in Chromium and WebKit under the normal QA UID, locks and read-only mounts; it navigates no app route and needs no account or database. Failure is an early `engine_preflight` stage/check, not a Live QA pass.

```bash
cd /root/old_sparky
install -d -o root -g root -m 0700 /root/.oldsparky/liveqa
platform/tools/platform_install_live_qa_user.sh --apply
PLATFORM_APP_DIR=/opt/oldsparky/platform \
platform/tools/platform_provision_live_csp_qa.sh \
  --marker liveqa-csp-candidate-<unique> \
  --bundle-path /root/.oldsparky/liveqa/csp-live-qa.json \
  --primary-email 'REPLACE_WITH_APPROVED_LIVE_QA_PRIMARY_EMAIL' \
  --mailbox-helper /root/.oldsparky/liveqa/platform_live_qa_mailbox_helper.py
```

The `--primary-email` argument is the approved QA bundle's validated base `email`, not the operator `control_email`. Read `live_qa_primary_email` from `/root/old_sparky/.local/private/operator-inputs.md` first. Only if that key is absent and the validated bundle is still retained, preserve its validated base email under that key before retiring the bundle, without printing the value. Keep the value only in that private file; never copy it into repository docs, logs or reports.

For an existing bundle, release reconciliation owns the fixed mailbox helper
alongside the supervisor and dispatcher. Automated secret-bearing workflows
never refresh it from a checkout. The dispatcher checks the fixed
`/root/.oldsparky/liveqa/platform_live_qa_mailbox_helper.py` path, root-only
`0500` mode, its active-manifest digest and the bundle's exact helper binding
before invoking the trusted supervisor. Never bypass that check or copy a
helper from an unrelated checkout.

Preflight, recovery-deploy and no-op skip the handoff; app-bearing baseline-reconcile uses it only with the exact deployment receipt. Use the [baseline-reconcile handoff](liveqa-baseline-reconcile-handoff.md) solely for its historical/missed-handoff case, never manual sequencer dispatch. The [standalone public rerun](csp-live-qa-failed-provision-recovery.md) is only for fixture-provision failure. Fresh-roster replacement still requires locked exact-absence proof; stale-bundle recovery requires age over four hours and the exact 13-account roster. Never reuse cleaned/unknown state. Install success is independent; exact parent and sequencer receipts determine QA credit.

For a direct rerun, `expected_target_sha` is the current `dev` commit that the
workflow runner will check out. The workflow separately authenticates the
active deployed app source and its QA runtime; in a docs-only/no-op state those
SHAs can differ.

```bash
gh api repos/StrayForest/old_sparky/commits/dev --jq .sha
EXPECTED_TARGET_SHA='<copy the exact dev SHA printed above>'
gh workflow run platform-live-user-qa.yml \
  --ref dev \
  -f confirmation=RUN-LIVE-USER-QA \
  -f expected_target_sha="$EXPECTED_TARGET_SHA"
```

No fixture is created until release lock, active SHA, host supervisor/helper,
bundle and browser preflight checks pass.
The fixed desktop journey uses a 1,500-second child cap for its 600-second Playwright test plus separate 600-second teardown (300 seconds planning reserve); systemd stays capped at 30 minutes.
The complete public `live-launch.spec.ts` suite uses a separate 1,500-second inner capture cap only for the exact fixed, target-bound browser command; engine preflight, project subsets and other browser-child paths retain the 300-second cap. The 1,500-second capture sits below the existing 1,800-second systemd `RuntimeMaxSec`. These are bounded operational budgets, not Playwright-recommended values or a guarantee of passing. Playwright applies a per-test timeout and separate teardown allowance, and tests run sequentially unless parallel execution is enabled ([timeout semantics](https://playwright.dev/docs/test-timeouts), [parallel execution](https://playwright.dev/docs/test-parallel)). The trusted public command uses source-to-alias read-only mounts: the immutable suite and engine sources are mounted at the exact validated runtime-suite and runtime-engine targets. Timeout recognition accepts only those exact source/target pairs and the full target-bound public spec; altered sources, targets, projects or commands retain the short cap or are refused. On timeout, the wrapper stops the fixed browser unit and verifies both its cgroup and the dedicated QA identity are empty. A transient unit already collected by systemd is clean only when it reports not-found/inactive and both process checks remain empty. If closure cannot be proved, stop and recover only the retained exact public gate through `platform_live_browser_qa.sh recover`; do not rerun public QA or start UserQA until cleanup and fixture ownership are reconciled.
The remote operation cap is 2,400 seconds, providing a 900-second planning budget beyond the child capture, within the 2,700-second workflow job. The job leaves 300 seconds for bounded handoff/report steps; pre-helper checks and setup consume time inside the remote cap. External setup/network time is not guaranteed, other action limits are unchanged, and timeout/cleanup uncertainty fails closed.
The workflow accepts a bounded dispatcher diagnostic only when its fixed schema and child exit code agree. Early-failure `stage` and `check` values are closed enums; the sanitizer publishes no exception text, paths, environment values or stderr. Once the trusted dispatcher starts, fixed markers identify validated pre-child, helper-trust, spawn, and known live-user wrapper boundaries; a started child’s unmarked nonzero exit remains stage-free `unclassified`, timeout remains `child_timeout`, and a zero-exit child missing valid counts or its success diagnostic becomes `protocol_failure` and cannot pass. Failures before the dispatcher starts—including SSH setup—and SSH exit 255 remain unclassified. Markers preserve the original failure outcome and ordinary fixture cleanup. The direct-exec UserQA entrypoint uses `/usr/bin/env -S /usr/bin/python3.12 -I -B` so the fixed sudo command keeps isolated imports and disables bytecode writes. These diagnostics cannot establish the cause of historical runs.

When failed browser counts accompany an ordinary Playwright result (exit 1),
The wrapper may attach an identity summary only when the closed sidecar validates against the source, app, marker and counts. The diagnostic kind and reason distinguish a published private report from an unavailable store. The sanitized artifact may include only closed test ID, project, status and attempt tuples under `browser_failure_metadata`; `tests` remains empty and no assertion text is published. The QA status stays failed. Explicit launch, timeout and cleanup diagnostics retain priority and do not carry a failure summary token.

For UserQA, reporter statuses 42 and 43 both carry the validated counts line and one closed failure-summary line. The wrapper consumes the summary, keeps counts available for the private report and preserves the child result; malformed or missing lines fail closed, and the summary is not forwarded to public output.

A raw HTTP probe that receives Cloudflare Error 1010 (`browser_signature_banned`)
is a blocked client signature, not evidence that the application route failed.
Do not retry the raw probe or change Cloudflare protections. Use the canonical
source-bound browser QA for public rendering evidence; an origin/API response
alone does not establish that browser rendering passed.

The public-route smoke waits for `load` except the public profile shell, which
uses a shared helper for `DOMContentLoaded`, HTTP 200, visible banner/heading,
the hydrated app route-announcer, computed font-family, three equal layout
snapshots within eight frames, and ≤2px horizontal overflow. The local
mobile-layout regression calls the same helper while holding a fixture lazy
hero image, then verifies its 200 response and reserved geometry after release.
The 30-second test timeout, other routes/IDs and `afterEach` CSP, page-error,
failed-request and forbidden-auth assertions remain unchanged.

A failed canonical browser run writes two separately bounded, closed records beside counts. The reporter first writes an identity-only fallback with the gate/source/app/marker binding and each failed test ID, project, status and attempt; it contains no source locations or error detail. It then attempts the richer record. Under the QA lock, the guard validates IDs, projects, statuses, attempt counts and safe source locations against the immutable payload before atomically publishing `public-live-qa.<gate-id>.failure-v2.json` under `/root/.oldsparky/liveqa/diagnostics/`. Failed attempts include a closed page-error class and route; a source asset basename and bounded line/column are retained only when a stack frame matches a successfully loaded same-origin Next chunk. The optional `duration_vs_timeout` enum compares result duration with the test timeout; omission means unavailable or removed to fit the report cap. The afterEach hook attaches an explicit empty-or-captured result; observed empty is absent, while missing or malformed evidence is unavailable. When the rich record is missing or invalid but the identity fallback validates, the guard publishes a summary-only `failure-v4.json` with the fixed `rich_report_unavailable` reason and preserves the failed QA outcome. If the root-only store cannot publish a record, the trusted workflow diagnostic carries only the validated, capped identity summary and a fixed reason category; the workflow still fails. The one-day sanitized workflow artifact may project this closed identity summary, but never error text. If the identity fallback is also unavailable, the diagnostic contains the fixed unavailable reason without guessed IDs. Raw error messages, stacks, full URLs or queries, DOM, attachment bytes, credentials and personal data are never persisted or projected. The root-only directory and regular files use `0700`/`0600`; reports are capped at 16 KiB, retained seven days and at most ten records. They are private operator records, separate from the sanitized workflow summary and public counts. Gate/source/app/manifest/tree/marker digests and timestamp support workflow/ledger correlation but do not cryptographically bind a GitHub run/attempt. Existing v1 records remain readable by retention. Store preparation is best effort and cannot skip the browser suite or change a passing result; ordinary gate cleanup still runs after either diagnostic path. For the `objective_icons` screenshot only, the helper attaches `objective-screenshot-error-v1` with a closed error category/name/code, `resolve_options` or `capture` phase, bounded viewport, height/elapsed buckets and page/browser state; dimensions are null or 1–10,000. It retains no message/path/DOM/screenshot bytes, and attachment failure rethrows the original error. Reporter and guard accept the optional pair only for `objective_icons`; invalid evidence is unavailable. The desktop screenshot is a viewport-sized artifact captured after its route, HTTP/MIME, PNG-signature and overflow assertions; it is not a golden-image comparison. A capture failure remains a failed test and rethrows the original error.

For `image_csp_hosts`, private schema-v2 failure rows may pair
`image_inventory_state` and `image_inventory: {schema:1|2,routes:[...]}`; legacy nested v1 aggregates remain valid.
One to three route summaries record capped image/missing-`currentSrc`/unloaded counts and completeness; nested v2 adds at most 16 prioritized per-image rows with ordinal/generation, presence/load booleans, `loading`, viewport/scroll state, request/CSP outcome and coarse timing.

V2 coverage reports `captured`, `truncated` or `unavailable`; request events start before navigation, and URL/path joins stay in memory. The collector keeps a separate control-membership set of up to 512 distinct request-start URLs (2,048 characters per URL, 32 KiB total) so starts beyond the 64 detailed-event rows do not look absent to the viewport controller. The set never becomes report evidence. If detailed-event coverage fills, network coverage is `truncated` while request-start membership remains available within its own bounds. If request-start membership overflows, missing joins are unknown; the collector waits for a real `IntersectionObserver` entry before recording a viewport opportunity for the current source generation, then avoids rescrolling that same generation. It does not claim that a request started when membership could not retain it. Joins outside detailed-event rows remain unavailable. Shared/repeated generations are ambiguous; `not_observed` is not proof of no request. Response headers and terminal `request_finished`/`request_failed` are distinct; pending duration runs from request start to final snapshot. No source, host, hash or DOM identifier is serialized.

Caps are 512 route images, 64 request/CSP events, 2,048 characters and 32 KiB for ephemeral URI history, 8 KiB per attachment and 16 KiB per report. Invalid/omitted evidence is unavailable, not zero; `complete=true` requires at least one image, zero missing/unloaded counts and three identical full-DOM snapshots, with two equal-signature comparisons at the existing 50 ms interval, within the 30-second collector budget. These fields do not establish a CSP/network/lazy/decode/application cause or change assertions, policy, timeouts or retries; the public summary keeps its existing schema and bounded-report rules. Raw URLs, hosts, sources, alt text, DOM and assertion text are never retained.

Any allowlisted failed Public test may retain the optional `live-browser-request-failures-v1` or `-v2` attachment as a private closed request-failure summary, bound to that test ID, project, status and attempt. Both record `failure_phase` (`body`, `hook`, `both` or `unknown`) and up to 32 ordered events; v1 records resource type, start route, navigation relation, failure class and coarse duration, while v2 also records bounded method, failure route, endpoint family and navigation phase enums. Neither version retains request URLs, IDs, query values or error text. Coverage starts before route navigation; missing request metadata is `unknown`, and the event list/attachment is explicitly marked truncated when bounded. The reporter and guard accept legacy failures without these optional pairs; malformed or oversized evidence becomes unavailable while retaining the failure identity. A canceled fetch remains a failure unless it began before an explicit QA navigation intent on the same main frame and source route, failed during that intent, and the exact target route returned a successful response. Unknown or unmatched cancellations and all other request failures remain failures. For `image_csp_hosts`, the image-inventory pair remains part of the row contract; other failure IDs may carry the request pair without image-inventory fields. The sanitized workflow projection and public counts remain unchanged. A test ID identifies the owning test case, not necessarily the failing assertion; use the validated source location and source kind to attribute failure because an `afterEach` hook assertion can be recorded under the test ID after its body succeeds.

For `csp_nonce_rotation`, `live-navigation-failure-v1` records only final-route and main-frame commit classes, document and exact `/info` RSC response status/phase/coarse timing, nonce-comparison states, and query/fragment/trailing-slash/click booleans. Four ordered `patch_owner_sections_slot_N` cases cover the first four current patch IDs; slot 1 is required, while absent slots 2–4 are annotated expected skips. Each slot may attach `decoded-image-failure-v1` with only patch ID, image role, bounded section/element indexes, decode state/error enums, dimension buckets and currentSrc-presence/change booleans. Neither attachment stores URLs, nonce values, image sources/names, DOM or free-form errors; malformed evidence is unavailable and never changes the original assertion, timeout, status or public counts. Each patch slot has its own 120-second test deadline; the existing per-image 15-second decode/load assertion remains unchanged.

LiveUserQA failures use the same private store through `live-user-failures-v3.json` and are published before gate cleanup as `live-user-qa.<gate-id>.failure-v3.json`. The guard binds the record to the gate, source/app SHAs and marker, then validates it against the active immutable payload; this does not cryptographically bind a GitHub run or attempt. A record retains only the fixed journey ID/project, failure `status` (`failed`, `timedOut` or `interrupted`), matching `run_status` (`failed`, `timedout` or `interrupted`) and attempt, an allowlisted repository-relative `TestResult.errors[].location`, and a closed `apiJson` operation/method/status/error-kind tuple only when its candidate frame exactly matches the terminal error location. The optional `browser_gate_state`/`browser_gate` pair records bounded counts and up to 32 closed events for CSP violations/console errors, forbidden authentication requests, page errors and failed requests, split into journey and logout phases before context close. The nested browser-gate evidence schema v3 adds only `origin_family` (`app_origin`, `cloudflare_analytics` or `other_external`), `context_role` (`organizer`, `player` or `roster`) and `checkpoint` (`setup`, `profile`, `registration`, `ready_check`, `assignment`, `bracket`, `score` or `logout`) enums to `request_failed` events. The checkpoint is the fixed UserQA journey window at observation time, providing coarse context, not causal proof. The reporter groups other destinations under `other_external`. The retained-report reader also recognizes the three retired origin labels in previously stored v3 reports. New evidence rejects them. These fields contain no URL, host, path, request/response body, identifier or value; they are diagnostic context only and never suppress, fix or exempt a failed gate. V2 browser-gate records remain readable. The evidence stores no error text or credential. Missing or malformed evidence is unavailable, not zero; legacy top-level v3 records without the pair remain readable. Public counts and failure status remain unchanged; the private report is excluded from public artifacts and uses the same size and retention limits above.

An empty sanitized workflow artifact does not show that a private record is absent. Public browser incident reads cover only the public v2/v4 filename namespaces within the ten-record store limit. UserQA v3 uses a separate root-local forensic projection.

There is no supported UserQA v3 reader CLI, SSH read path or raw-report export, and this runbook does not authorize an ad hoc projection. A separately authorized, incident-specific root-local projection must independently derive `PLATFORM_LIVE_QA_INSTALL_ROOT` from the verified root-owned active LiveQA generation and `PLATFORM_LIVE_QA_TARGET_SHA` from the verified active application SHA before the first import. It must start with `PYTHONDONTWRITEBYTECODE=1` and `/usr/bin/python3.12 -I -B -` before importing the guard; `-B` is the effective bytecode control because isolated mode ignores Python environment variables. Do not import the guard in an interactive interpreter, run projection code from the repository checkout or application `current` release, or save an ad hoc reader to a file. Validate the exact immutable generation against the active symlink, signed source-bound release receipt, active manifest and independent handoff/ledger before importing guard bytes from that generation. Require the site release source SHA and active LiveQA source SHA to match, the target SHA to equal the verified application SHA, the guard digest to match the active manifest, a successful full no-follow payload validation, and no undeclared cache or other tree entries. When an unexpected bytecode cache is present, stop and use the exact [LiveQA payload repair](liveqa-payload-repair-runbook.md); manual cache removal or mode changes are not allowed. A failed or unavailable provenance check aborts before reading diagnostics.

The projection opens the root-only diagnostics directory with a no-follow directory descriptor, enforces the ten-record store bound, and reads only matching UserQA v3 names through `_read_failure_store_file`. Each candidate must pass `_validate_retained_failure_report` and match the exact gate/source/app/marker and active-manifest/tree bindings; require exactly one record corroborated by the independent workflow handoff or ledger. Compare the candidate `marker_sha256` with the corresponding marker digest from the independently validated parent ledger; an empty child input field is not a match and cannot bypass that comparison. A v3 record does not cryptographically bind a GitHub run or attempt. Take strict no-follow payload and diagnostics-store inventories before and after the read; require their identities and the active pointer/manifest to remain unchanged. Project only the closed v3 fields required for diagnosis. Never print or persist raw JSON, dynamic gate/marker/source identifiers, account or tournament identifiers, URLs, credentials, error text or stacks; do not write an artifact or temporary copy. Close descriptors without pruning or deleting anything. If there is no record, more than one match, invalid evidence, or any pre/post drift, return `unavailable` and stop. A missing v3 record does not establish whether the browser ran or whether fixture cleanup completed; those facts require their own exact run-bound evidence. A cleanup-absence receipt is cleanup evidence, not authorization for this read or for further cleanup.

The normal wrapper removes root state only after exact-inventory cleanup succeeds. Cleanup commits the deletion, then uses one fresh database session to verify zero recorded user, tournament, media, session and audit rows, plus no marker-owned users or tournaments. That same verification result writes a root-only `cleanup-absence.json` into the exact state before returning; it contains only zero counts and the runner/app/marker/gate-state/inventory digests. State removal requires that proof, the exact browser gate to be absent and the app/runner bindings still to match. Before deleting state, the guard atomically updates the single bounded `live-user-cleanup-absence.json` proof under `/root/.oldsparky/liveqa/`; it replaces only an existing valid receipt and leaves it intact if publication fails. This receipt is the latest successful proof, not a complete run history. No database mutation occurs between verification and state removal.
The launch workflow validates `base_url`, `provision` and the optional marker with the canonical bounded-ASCII workflow-input parser before it creates any SSH key file or performs keyscan. It hands the accepted values to the remote
host as private mode-0600 JSON on stdin; the SSH command contains only the
literal `live-launch` dispatcher mode. The remote dispatcher and
the trusted launch wrapper pass the values as fixed argv in this order: base
URL, provision flag, marker, and target SHA. The wrapper requires exactly four
arguments, validates them, verifies the target, and invokes the release-locked
dispatcher; the managed `platform_live_launch_supervisor.sh` validates them
again. The wrapper does not depend on custom environment variables surviving
`sudo`. Shell punctuation, quotes, newlines,
command substitutions, option-like prefixes, Unicode/control/NUL-equivalent
and overlong markers are rejected without reaching SSH, and rejected values
are never printed in the browser report.

To rotate a stale existing bundle, dispatch the same launch workflow with
`provision=true` and a fresh marker. The provisioner does not unlink the old
bundle: under the release lock it checks the prior exact roster IDs, marker
tournaments and recovery state, then atomically publishes a new bundle and
roster. Any remaining old scope fails closed and must be recovered before a
retry.

```bash
gh api repos/StrayForest/old_sparky/commits/dev --jq .sha
EXPECTED_TARGET_SHA='<copy the exact dev SHA printed above>'
gh workflow run platform-live-launch.yml \
  --ref dev \
  -f base_url=https://old-sparky.com \
  -f provision=true \
  -f marker=liveqa-csp-rotate-<unique> \
  -f expected_target_sha="$EXPECTED_TARGET_SHA"
```

The dedicated `oldsparky-liveqa` system account has `/nonexistent` as its home,
`/usr/sbin/nologin` as its shell, its same-named non-root primary group and no
supplementary groups. `oldsparky-platform` must exist because it owns platform
runtime paths. The legacy `oldsparky` identity may be absent; when present, it
remains reserved and must not collide with the dedicated LiveQA UID or GID.
The trusted supervisor consumes only the active release-bound generation; it
checks the active `current/RELEASE.json` source commit before starting and
refuses any candidate-provided path that is not digest-bound by the installed
manifest.

The supervisor suppresses ordinary installer, identity and browser output.
The trusted dispatcher also emits the same fixed `LIVE_LAUNCH_STATUS` line
when a `run-launch` check fails before the supervisor starts. Its `stage` is
one of the existing closed values (`validation`, `identity`,
`trusted_generation` or `dispatch`); it carries only the target source SHA and
numeric exit status. The dispatcher accepts success only for a complete
browser run with exit status zero; an absent, duplicate, malformed or
mismatched line fails closed. The workflow publishes only the closed
stage/status projection and never persists SSH stderr or raw child output as
the browser report.

The same installer loads two named AppArmor profiles granting `userns` only to
the checksum-pinned Chromium and headless-shell revision paths below the
root-owned immutable installed runtime. It validates the profile before loading it
and requires the installed root-owned `0644` copy to match the reviewed source.
Keep `kernel.apparmor_restrict_unprivileged_userns=1` and
`kernel.unprivileged_userns_clone=1`; automated preflight refuses a disabled
global restriction or either missing named profile. Never replace this narrow
profile with a global sysctl change.

`platform_provision_live_csp_qa.py` is the wrapper's internal implementation;
do not invoke it directly or print/load the production environment in the
interactive shell. The provisioner writes only to `platformdb`, schema
`platform`, and success output contains only the marker, bundle path and account
count. It never prints generated credentials. In trusted runs, safe-env binds
the interpreter's Python path to the complete immutable QA payload root; each
database helper derives its nested `platform` package directory from its own
installed file path before importing platform packages.

The bundle is an exact v1 object:

```json
{
  "version": 1,
  "marker": "liveqa-csp-candidate-<unique>",
  "created_at": "<recent-UTC-timestamp>",
  "email": "REPLACE_WITH_PRIMARY_LIVE_QA_EMAIL",
  "password": "<generated-primary-password>",
  "mailbox_helper": "/root/.oldsparky/liveqa/platform_live_qa_mailbox_helper.py",
  "roster_accounts": [
    {"id": "<exact-user-id>", "email": "<marked-email>", "password": "<generated-password>"}
  ]
}
```

`roster_accounts` must contain exactly 13 unique preverified entries of the
shown shape. The top-level `email` and `password` are reserved for an optional
human auth diagnostic; provisioning does not pre-create that account. The bundle
directory, bundle and helper must be root-owned regular non-symlink paths with
modes `0700`, `0600` and `0500` respectively; their ancestors must remain
root-controlled and not group/world writable. The mailbox boundary rejects a
bundle older than four hours or more than 60 seconds in the future. Provision
shortly before the run.

### Automated tournament/bracket contour

Run the complete public browser suite through the dedicated non-root
supervisor, bound to the exact deployed source's immutable LiveQA generation.
Do not use the mutable checkout, direct `npm run test:live`, root Playwright or
root Chromium:

```bash
set -euo pipefail
source_sha="$(/usr/bin/python3.12 -c 'import json; from pathlib import Path; print(json.loads(Path("/opt/oldsparky/platform/current/RELEASE.json").read_text(encoding="utf-8"))["source_git_commit"])')"; install_root="/root/.oldsparky/liveqa/releases/$source_sha"
[[ "$source_sha" = "${install_root##*/}" && -x "$install_root/platform/tools/platform_live_browser_qa.sh" ]]
PLATFORM_APP_DIR=/opt/oldsparky/platform PLATFORM_LIVE_QA_INSTALL_ROOT="$install_root" \
PLATFORM_LIVE_QA_TARGET_SHA="$source_sha" PLATFORM_LIVE_QA_RUNNER_SHA="$source_sha" \
PLATFORM_LIVE_CSP_QA_BUNDLE=/root/.oldsparky/liveqa/csp-live-qa.json PLAYWRIGHT_LIVE_BASE_URL=https://old-sparky.com \
"$install_root/platform/tools/platform_live_browser_qa.sh" public
```

The entrypoint verifies the immutable target before acquiring the QA lock.
Leave `PLATFORM_LIVE_QA_MARKER_SHA256` unset for a no-marker run; use the
managed workflow when a release or launch marker is present.

The browser runner reserves FD 3 only when invoked by the trusted launch
supervisor for its bounded count/status protocol. A direct public-runner call
keeps its dynamically assigned QA lock descriptor untouched and writes the
same sanitized count record to stdout; redirect stdout and stderr together if
retaining a local run log.

The supervisor consumes the already-installed, root-owned immutable runtime
under `/root/.oldsparky/liveqa/releases/<source-commit>/runtime`. The release
builder obtains the pinned official Node 26 executable, lock-installed
Playwright packages, exact browser revisions and checksum-pinned browser
archives; the runtime and payload manifests are verified again on the host.
Chromium runs as `oldsparky-liveqa` with its matching root-owned mode `4755`
SUID sandbox helper at the exact reviewed path and digest. Do not disable the
sandbox, change the global AppArmor/sysctl contour, or add
`--no-sandbox`/`--disable-setuid-sandbox`. The only AppArmor exception is the
reviewed profile installed above for the two pinned executable paths.

Release reconciliation retains only inactive generation directories after
exact active/current/previous SHA identity checks; it never removes the active
generation or a secret bundle. The guard and dispatcher recompute payload/file
digests before execution, reject symlinks and every special bit except the
exact checksum-pinned sandbox, and fail closed on an interrupted
pointer/manifest switch. Storage maintenance still owns the legacy
`/var/lib/oldsparky-liveqa/runtime-<40 lowercase hex>` fallback caches used by
the non-trusted browser contour. Preview and apply commands are owned by the
[operations runbook](operations-runbook.md#retention-and-disk-safety).

The normal workflow dispatch runs the host-installed trusted supervisor on the
server. For a manually controlled host run, invoke that same fixed path:

```bash
PLATFORM_APP_DIR=/opt/oldsparky/platform \
PLATFORM_LIVE_CSP_QA_BUNDLE=/root/.oldsparky/liveqa/csp-live-qa.json \
PLAYWRIGHT_LIVE_BASE_URL=https://old-sparky.com \
/root/.oldsparky/liveqa/platform_live_user_qa_trusted.sh
```

Before Playwright starts, the wrapper derives the marker from the bundle and
creates a root-owned `0700` temporary state directory. It seeds a `0600`
inventory with the 13 roster IDs, creates one additional disposable workflow
player, and issues exactly 14 browser sessions with a maximum one-hour TTL.
Only session-token digests enter `platformdb`; plaintext tokens exist only in a
root-owned `0600` ephemeral session file. Playwright injects the production
host-only cookie into isolated contexts and confirms each exact user identity
through the normal session endpoint before using it.

This contour covers tournament creation and joining, Ready Check with its server-known
timer, assignment, bracket progression and the CSP/browser gate.
The player follows the visible bracket link, checks two seconds without background
refresh and reloads once to verify the persisted schedule.
Both actions [wait for page-local POST fetches](test-suite-governance.md) within
their original deadlines. Every unexpected request failure still fails the gate.
Bounded fixture logout is the only auth mutation. This journey excludes
registration, verification, login, password reset/change and Turnstile.
An active member reads a private tournament through membership. The workspace
omits supplied invite codes and links to the exact query-free bracket route.
Anonymous and inactive bearer readers retain only their exact validated invite code
and use the query-bound bracket route.

The EXIT trap deletes only the exact 14 user/session IDs and exact
tournament/media IDs recorded through atomic replacement, then proves that no
marked row remains. Marker-only bulk deletion is forbidden. On any cleanup
failure the root-only inventory and session file are retained for explicit
operator recovery, and rollout progression is blocked.

### Exact LiveQA state recovery

Normal runs refuse any retained `live-user-qa.*` state. Recover only the exact
path printed by the failed supervisor; do not create or edit an inventory:

```bash
PLATFORM_APP_DIR=/opt/oldsparky/platform \
PLATFORM_LIVE_CSP_QA_BUNDLE=/root/.oldsparky/liveqa/csp-live-qa.json \
platform/tools/platform_live_user_qa.sh recover \
  /root/.oldsparky/liveqa/live-user-qa.<exact-suffix>
```

Recovery uses the same per-bundle lock and validates its exact root-owned state.
If the browser committed one marker tournament without recording its ID,
recovery resolves only that row after owner/graph validation; exact cleanup must
prove absence before retained state is removed. For a stale bundle with its
13-account roster still present, use the separate [stale-bundle recovery
procedure](liveqa-stale-bundle-recovery.md); it runs only from the active
immutable QA payload under both canonical locks.

All QA commands share one machine-wide nonblocking lock. If SIGKILL interrupts
setup, remove only the retained path after validation:

```bash
platform/tools/platform_live_user_qa.sh recover-setup \
  /root/.oldsparky/liveqa/.live-user-qa.setup-<exact-id>
```

If SIGKILL interrupts the public suite, recover its non-secret `/run` gate:

```bash
platform/tools/platform_live_browser_qa.sh recover \
  /run/oldsparky-liveqa/public-live-qa.<exact-suffix>
```

### Optional production auth and Turnstile diagnostic

This is optional, never a gate; run only after both production workflows and
UserQA cleanup pass. The [auth E2E reference](auth-lifecycle-e2e.md) explains why
the fixture cannot prove production Cloudflare scoring. Use ordinary Chrome,
not WebDriver/CDP, Playwright/Selenium, Xvfb or a personal profile. Use a fresh
disposable unsynchronized profile; disable password saving/autofill and avoid
DevTools, network exports and clipboard credentials. Cloudflare warns automation
is detected, outcomes are unpredictable, and dummy sitekeys are for testing.
See
[Turnstile testing](https://developers.cloudflare.com/turnstile/troubleshooting/testing/)
and [client-side error codes](https://developers.cloudflare.com/turnstile/troubleshooting/client-side-errors/error-codes/).

Export only these non-secret paths and prepare the manual state. Preparation
fails unless the automated fixture scope is already absent:

```bash
cd /root/old_sparky
export PLATFORM_APP_DIR=/opt/oldsparky/platform
export PLATFORM_LIVE_CSP_QA_BUNDLE=/root/.oldsparky/liveqa/csp-live-qa.json
platform/tools/platform_manual_live_auth_qa.sh prepare
platform/tools/platform_manual_live_auth_qa.sh show-email
platform/tools/platform_manual_live_auth_qa.sh show-display-name
platform/tools/platform_manual_live_auth_qa.sh show-password registration
```

The `show-*` commands reveal a value only on `/dev/tty` and refuse a non-root or
non-interactive caller. Never use command substitution or redirection and never
paste those values into a command, log, report or chat. Type them directly into
Chrome, including the exact displayed `liveqa-*` display name, complete
registration with the real production Turnstile, then obtain
and enter the verification code:

```bash
platform/tools/platform_manual_live_auth_qa.sh code email-verification
```

In Chrome, finish verification, logout, login with the registration password,
logout again and submit a password-reset request. Then obtain the reset code
and the independently generated reset password:

```bash
platform/tools/platform_manual_live_auth_qa.sh code password-reset
platform/tools/platform_manual_live_auth_qa.sh show-password reset
```

Confirm the password reset with that reset password. In the authenticated
account UI, change the password back from the reset password to the original
registration password, using `show-password reset` and `show-password
registration` again if needed, then perform the final logout. Do not copy a
Turnstile token or attempt to reuse it.

The Resend sent-copy helper uses only the fixed sent-email list/retrieve API and
its key from the root-owned production environment file, never the database,
OTP rows or application logs. It accepts only a marker-derived recipient and
exactly one message at or after the bundle timestamp. Dummy keys, a protection
bypass or retrieving OTP from the database/logs are forbidden. After final QA,
rotate the application to a `sending_access` key; do not leave a read-capable
key in the application environment for future convenience.

After the human flow, the operator tool must attest the exact audit sequence,
resolve the one manual account to its exact ID, prove the 13 automated roster
IDs remain absent, perform exact-ID session/user cleanup and prove no marker
residue remains:

```bash
platform/tools/platform_manual_live_auth_qa.sh attest-and-cleanup
unset PLATFORM_LIVE_CSP_QA_BUNDLE PLATFORM_APP_DIR
```

After the final logout and successful attested cleanup, close Chrome and delete
only that exact disposable profile directory.

If the human flow is interrupted, a Turnstile/auth step fails, or attestation
refuses the sequence, do not construct an inventory by hand. Run the bounded
recovery command, which never records a passing gate:

```bash
platform/tools/platform_manual_live_auth_qa.sh abort-and-cleanup
```

It accepts an expired but otherwise unchanged root-only state/bundle solely to
resolve zero users or the one exact derived-email user, refuses any ambiguous
tournament/participant/media scope, and confirms absence before removing the
recovery files. After an abort, provision a fresh marker before retrying.

`prepare` and `attest-and-cleanup` are the only commands that load the fixed
production environment/database contour during a passing run;
`abort-and-cleanup` loads the same contour only for recovery. The state is a
root-owned `0600` file beside the bundle and expires after two hours. For the
standard bundle its path
is `/root/.oldsparky/liveqa/csp-live-qa.manual-auth-state.json`; the recovery
inventory is
`/root/.oldsparky/liveqa/csp-live-qa.manual-auth-inventory.json`. Cleanup
publishes that exact one-user `0600` inventory only after attestation; on any
ambiguity it retains the state/inventory for recovery instead of performing
marker-wide deletion. A missing step, unexpected account/tournament/media,
failed Turnstile, audit mismatch or cleanup failure blocks progression. Use
the reviewed shell interface rather than invoking its internal Python module.

Run an optional diagnostic only after automated auth, public QA and UserQA
cleanup pass. Bundle replacement requires absence of the previous marker and
all exact IDs; never reuse stale state. Root-run QA is not a filesystem
sandbox: use reviewed source against the configured production origin. See
[security runbook](security-runbook.md#live-csp-qa-and-mailbox-boundary) for
the full boundary.

After successful public QA and UserQA cleanup/absence, follow the [post-UserQA credential-file cleanup](liveqa-post-userqa-cleanup.md). It binds removal to the exact successful UserQA marker digest and active app/LiveQA source and removes only the fixed bundle and mailbox helper under both canonical locks. If a human diagnostic ran, also remove its manual state/inventory only after its exact absence proof. Never retain, commit or log retired credentials.

## Post-open monitoring

The successful host receipt binds the release, source, pointers, configuration,
CI proof and public-gate transaction. After opening, monitor public edge and
availability read-only and record only source-bound metadata. Do not make
mandatory runtime or pointer changes after exposure; close the gate and use
the release transaction's recovery path if monitoring finds a release fault.
Cloudflare can serve cached old bytes until its cache naturally changes; the
candidate itself is never seeded before acceptance and host proof pass.

## Rollback

Follow the canonical [production rollback procedure](production-rollback-runbook.md),
including its local-first host identification, lock-protected dry run, explicit
review, apply-by-default command, receipt handling and post-rollback smoke.
If a rollback is interrupted, follow the canonical
[interrupted rollback recovery](production-rollback-runbook.md#interrupted-rollback);
do not use a compatibility shim as recovery control code. After recovery,
rerun preflight and smoke for the restored CSP mode before deciding whether to
retry installation or perform a normal rollback. A CSP release rolls back to the exact previous
application release by the normal pointer/service rollback; both releases keep
the document policy in the Next.js proxy, so rollback does not enable a
diagnostic Report-Only policy. Validate the restored release with the expected
CSP mode required by the canonical rollback procedure.

If a rollback ever targets a release predating nonce CSP, rerun preflight and
invoke that old release's deploy-smoke tool without `--expected-csp-mode`; that
option did not exist in those releases. Do not downgrade DB migrations
automatically; use a compatible release or a reviewed forward fix.
