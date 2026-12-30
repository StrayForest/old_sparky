# Cloudflare production checklist

- Status: Active operator checklist
- Owner: Cloudflare account owner
- Last reviewed: 2026-09-05

`DONE` requires live/dashboard evidence. `VERIFY` needs dashboard confirmation;
source code alone is not evidence. Never use a Global API Key. The manual
[`Platform Cloudflare read-only audit`](../../.github/workflows/platform-cloudflare-readonly-audit.yml)
workflow uses the existing GitHub Actions secrets for GET-only API evidence and
stores a redacted report as a short-lived artifact; an API permission failure is
evidence that access is missing, not evidence that the control is configured.
The full read-only API run on 2026-09-05 produced `9 PASS` and `8 REVIEW`.
The narrow Cache Rule repair then succeeded in remediation run
[`33964594777`](https://github.com/StrayForest/old_sparky/actions/runs/33964594777),
and the follow-up read-only evidence is retained in
[`33964617403`](https://github.com/StrayForest/old_sparky/actions/runs/33964617403).
The durable summary is in
[`archive/as-02-cloudflare-api-audit-2026-09-05.md`](archive/as-02-cloudflare-api-audit-2026-09-05.md).
The follow-up operator run applied the CAA, Certificate Transparency and
plan-compatible login edge-rate controls; evidence and provider rejection
details are in
[`archive/as-02-cloudflare-operator-remediation-2026-09-05.md`](archive/as-02-cloudflare-operator-remediation-2026-09-05.md).

## Read-only evidence for the detached Worker

1. The account owner selects **Platform Cloudflare read-only audit** in
   GitHub Actions and runs it on the reviewed `dev` head with no inputs.
   Verify the repository, workflow, ref, exact head, run and attempt before
   using `cloudflare-readonly-audit-<run_id>-<attempt>`. The artifact expires
   after 14 days. Inspect only the redacted `cloudflare-audit-report.json`.
2. Check `worker-account` and both inventories against the
   [failed upload](#verify-the-failed-upload). The active zone must belong
   to the configured account. Require the Draft route alone, the Draft
   script and only the expected maintenance script, with its ETag and
   timestamps within the upload window. Require `inventory-stable` across
   the observations. No provider identities or binding values are recorded.
3. Inspect `versions` and `version-detail` separately. Compare HTTP status,
   success, errors shape, result, pagination and item count. HTTP 200 with
   success true and null errors stays `REVIEW`. The diagnostic may still
   read the sole first version by canonical UUID. Compare list and detail
   source categories, timestamps, identity, ETag when present, both secret
   binding matches and both disabled flags. Inspect `module` for the expected
   bytes below. A matching `worker.js` alongside metadata or another part
   remains `REVIEW` even if `worker_match` is true.
4. Evaluate the Worker checks from `worker-zone` onward separately from the
   existing zone, DNS, certificate, cache and R2 observations. Stop for
   independent investigation before any repair if Worker evidence is missing,
   changes, or shows `REVIEW` or `UNAVAILABLE`. Retain the run reference and
   fixed observations.
   The audit grants no repair authority, cannot renew the one-use deployment
   authorization and never triggers a deployment.

## DNS and certificates

- DONE: the read-only audit confirmed the apex A record and
  `cdn.old-sparky.com` are proxied; no apex AAAA record was returned, and
  `www.old-sparky.com` has no DNS records.
- DECISION: `old-sparky.com` is the only supported public hostname. `www.old-sparky.com` intentionally has no DNS alias and must not be introduced as a second canonical origin without an explicit redirect/SEO decision.
- DONE: DNSSEC is enabled and the operator confirmed the production DNSSEC/DS
  contour on 2026-08-21.
- DONE: apex CAA policy explicitly permits `issue` and `issuewild` for the
  four Cloudflare partner CAs used for Universal/backup certificates; the
  operator run observed all eight records present.
- DONE: the edge certificate API returned an active Universal certificate and
  an issued Let’s Encrypt backup certificate for the production hosts.
- DONE: Certificate Transparency alerting is enabled with the operator email
  destination. The Universal SSL lifecycle alert type was not available in
  the account alert catalog, so provider-plan expiry/lifecycle alerting is a
  remaining review item.

## Edge TLS

- DONE: encryption mode is **Full (strict)**; operator-confirmed in Cloudflare
  on 2026-08-21.
- DONE: minimum visitor TLS is 1.2 and TLS 1.3/HTTP3 are enabled;
  operator-confirmed in Cloudflare on 2026-08-21.
- OBSERVED: the supplied scan accepts TLS 1.2 ECDHE-CBC compatibility suites.
  Cloudflare documents that its default legacy-compatible edge set can be
  flagged by scanners and that custom edge suites require Advanced Certificate
  Manager. Decide whether the compatibility/paid-feature trade-off justifies
  customization; the origin now has an independent AEAD-only allowlist.
- DONE: Cloudflare owns HSTS and the Edge Certificates dashboard showed HSTS
  **On**, `max-age=15552000` (6 months), `includeSubDomains` Off and preload Off
  on 2026-08-21. Nginx must not add a second HSTS header. Closure evidence is in
  [`archive/as-14-cloudflare-hsts-ownership.md`](archive/as-14-cloudflare-hsts-ownership.md).
- INFO: no OCSP stapling/HPKP result is not an application change request.
  HPKP is intentionally not used; Cloudflare owns edge certificate status.

## Cache and R2

- DONE: read-only API evidence confirms the public media bucket is Standard,
  `r2.dev` is disabled and browser PUT CORS is absent. The R2 custom domain
  `cdn.old-sparky.com` is enabled with active ownership/SSL and minimum TLS
  1.2; see [`archive/as-02-cloudflare-api-audit-2026-09-05.md`](archive/as-02-cloudflare-api-audit-2026-09-05.md).
- VERIFY: media token is bucket-scoped and not reused for backups. The checked-
  in runtime contract enforces separate media/backup buckets and credentials,
  but Cloudflare does not expose the secret token’s scope through this API.
- DONE: the reviewed cache ruleset now bypasses the public catalog for
  `Authorization` or the actual `__Host-old_sparky_session` cookie. Anonymous
  catalog requests returned `HIT`, while a session-cookie request returned
  `DYNAMIC`; `/api/v1/tournaments/mine` remained `401`/`no-store`/`DYNAMIC`.
  The API rule definition and live smoke are retained in the two linked runs
  above and in [`archive/as-02-cloudflare-catalog-cache-2026-09-05.md`](archive/as-02-cloudflare-catalog-cache-2026-09-05.md).
- DONE: public catalog cache behavior is live-proven for
  `old-sparky.com/api/v1/tournaments`: warmed anonymous GETs returned
  `CF-Cache-Status: HIT`; the actual
  production session cookie `__Host-old_sparky_session` and `Authorization`
  returned `DYNAMIC`; `/api/v1/tournaments/mine` returned `401`,
  `Cache-Control: no-store` and `DYNAMIC`. Closure evidence is in
  [`archive/as-02-cloudflare-catalog-cache-2026-09-05.md`](archive/as-02-cloudflare-catalog-cache-2026-09-05.md).
- VERIFY: capture the Cloudflare Trace/dashboard rule expression to retain
  direct operator evidence for the scope: GET/HEAD HTTP 200 only, full query
  string in the cache key, origin `s-maxage=15` and
  `stale-while-revalidate=30`, bypass for `Authorization` or the production
  session cookie, and no match for `/api/v1/tournaments/mine`, other `/api/`
  routes or HTML. Do not enable Cache Everything on the apex.
- VERIFY: inspect the read-only audit entries
  `response-buffering-zone-setting` and `response-body-buffering-rules`. The
  former reports the legacy Enterprise zone setting; the latter reports
  per-request Configuration Rules. Keep response-body buffering disabled only
  for the measured authenticated HTML path after confirming that the path does
  not require response-body inspection by WAF/Bot Management. No global edge
  setting is changed by the audit.
- TODO: purge/revalidate pre-2026-08-08 `old-sparky.com/assets/*` responses that
  retain pre-security-header metadata.
- DO NOT ENABLE without a measured need: Cache Reserve, Images transforms,
  Rocket Loader or Cache Everything on the apex.

## Security and admin edge

- REVIEW: the zone is not entitled to execute the Cloudflare Managed WAF
  ruleset through the API; no managed-WAF rule was created. Revisit after a
  plan/entitlement change.
- PARTIAL: one plan-compatible login edge rate limit is active. The current
  plan exposes one edge rule slot and a ten-second period; application Redis
  controls remain authoritative for register and reset, while invite/support/
  upload have no edge rule in this plan.
- DONE: read-only API evidence shows the active Turnstile widget allowlist is
  only `old-sparky.com`.
- DONE: Cloudflare Access protects `/platform-ops*` and `/api/v1/admin*` with an
  operator-scoped Allow policy and independent MFA. A TOTP device was enrolled
  and a fresh incognito login verified the identity -> MFA -> application path
  on 2026-08-21; application RBAC remains authoritative. Closure evidence is in
  [`archive/as-02-cloudflare-access-mfa.md`](archive/as-02-cloudflare-access-mfa.md).
- DECISION: keep Bot Fight Mode disabled (`fight_mode: false`). The applied
  operator run recorded an API 400/code 10400 when attempting to enable it;
  the live API/catalog/private-route smoke passed with it disabled. Revisit
  only through a dashboard/plan review and an API/mobile/crawler smoke.

## Temporary deployment maintenance

The [maintenance workflow](../../.github/workflows/platform-maintenance.yml)
is callable only by the automatic production and post-deploy workflows on
`dev`. Never invoke the controller manually. Automatic deploy and app-bearing
baseline reconciliation require cover after candidate acceptance and before
the production job. No-ops, preflight, bootstrap, recovery, exceptional
operator deployments and diagnostics have no authority over this route.

### Verify prerequisites

1. Confirm named repository secrets are available to the production job.
   Use `CLOUDFLARE_API_TOKEN` and `CLOUDFLARE_ACCOUNT_ID` for the one active zone.
   Require Zone Read, Workers Routes Edit and account Workers Scripts Edit,
   including script downloads, version reads and disabling previews. Confirm Workers quota
   and fail-closed routing on errors or quota exhaustion. Never enable
   fail-open or `passThroughOnException`. Keep the more specific
   [Draft route](https://developers.cloudflare.com/workers/configuration/routing/routes/)
   `old-sparky.com/draft*` on `old-sparky-draft`. Any additional route outside
   the exact maintenance binding stops automation.
2. Require exclusive, stable, globally routable production egress in both
   address families, direct Cloudflare client IP headers and unmodified
   HTML and JSON responses. No shared proxy, IP rewriting or bypass header
   is supported. Only activation uses the existing `PROD_SSH_HOST`,
   `PROD_SSH_USER` and `PROD_SSH_KEY` with the pinned SSH host key.
   The controller drops privileges for bounded IPv4 and IPv6 HTTPS reads of
   `https://old-sparky.com/cdn-cgi/trace`. Each must give HTTP 200, the exact
   host and one canonical public address of that family. A literal SSH address
   must match. Both addresses stay in memory and go only into Worker
   `secret_text` bindings. Never record the values, their hashes or trace
   bodies. A missing family stops setup. Worker subrequests cannot use the
   production exception.
3. For an asset change, review the exact source SHA and compare
   `git show "$SHA:platform/deploy/maintenance/index.html" | sha256sum`
   and the equivalent digest for each path in `platform_maintenance.py`
   against its file pins. Review the pinned SSH transport the same way.
   Bind the reviewed controller digest in the caller-only workflow and its
   final digest in `test_platform_secret_job_isolation.py`. Require
   the offline controller and Worker contracts and exact-SHA Security before
   deployment. The controller fetches digest-bound bytes without a checkout.

### Verify and recover

Use the exact deploy run ID and attempt. Inspect only job and step states
with `gh api "repos/StrayForest/old_sparky/actions/runs/$RUN/attempts/$ATTEMPT/jobs?per_page=100" --jq '.jobs[] | [.name,.status,.conclusion] | @tsv'`.
Repeat with the authorized post-deploy run and attempt. Require all of the
following evidence for the same source.

1. Require the exact bot run in progress, no conclusion, current `dev`
   head and passed candidate acceptance. During initial activation only,
   an exact queued first attempt may receive two more read-only checks
   two seconds apart. A changed head or unexpected state stops the job.
   Before any activation write, require complete same-account Worker and
   same-zone route inventories. A detached maintenance script blocks all
   writes except the [exact upload repair](#verify-the-failed-upload).
   An uncovered apex must have only the Draft route
   and no maintenance scripts. Require a fresh visitor GET with HTTP 200
   and no maintenance header before setup. Recheck both inventories
   unchanged before uploading the new Worker. Upload once and disable
   previews once. Allow up to six inventory reads two seconds apart.
   Require two consecutive matching observations of the new script,
   unchanged route and remaining Workers, and disabled preview and
   subdomain readback. The exact pre-upload state may persist before first
   visibility. Only the new script's modification time may advance once
   within the two setup writes. Require unchanged creation time, upload
   ETag and identical downloaded module bytes for this transition. Freeze
   the complete result and recheck it immediately before writing the route.
   `Cover production / Guard maintenance route` records the route ID,
   `osa-maint-<run>-<attempt>-<short-sha>` and the full owner identity.
   The successful binding step commits to that route, script metadata,
   rendered module and source. Both `/` and `/api/` from a hosted runner
   must return the exact 503 body, `Retry-After: 60`, `no-store` and
   `X-Old-Sparky-Maintenance: <run>.<attempt>.<full-sha>`. A failed setup
   can restore the prior route or remove a new one only before host work,
   with exact unchanged ownership. Uncertain writes stop for inspection.
2. Require the exact authorized [QA sequence](csp-live-qa-runbook.md#automatic-post-deployment-qa-and-explicit-diagnostics).
   `Confirm maintenance at handoff` checks the same binding and 503 responses.
   Only successful Public QA, authenticated UserQA and cleanup let
   `Reopen after verified cleanup` recheck the owner and remove the exact
   route and Worker. Require HTTP 200 and provider success without errors.
   For [route deletion](https://developers.cloudflare.com/api/workers/routes/methods/delete/),
   require any nonempty result ID to match the exact route ID.
   [Worker deletion](https://developers.cloudflare.com/api/workers/legacy/scripts/methods/delete/)
   has no guaranteed script-name echo. An opaque receipt ID alone cannot
   prove deletion. Stop for a malformed receipt, an explicit conflicting
   name, or an ID naming another inventoried Worker or maintenance script.
   After route changes and script removal, read both inventories up to six times, two seconds
   apart. Only the exact unchanged prior state allows another read. Require
   the complete expected change before proceeding. A route DELETE must
   leave all scripts intact. A Worker DELETE must remove only its target.
   The Draft route ID and binding, remaining Worker names and available
   identity metadata must be unchanged. Finally require public HTTP 200
   without `X-Old-Sparky-Maintenance`, even as an empty header.
3. Record install, QA child results, UserQA cleanup, edge removal and
   visitor reopening separately. A failure after route removal can leave
   the site open. Retain any remaining cover and record the fixed stage,
   HTTP status if present and non-secret owner evidence. Correct the cause through the
   [release procedure](deployment-runbook.md). A fresh automatic deployment
   can replace the same route in one write only after proof of the older
   terminal deployment, no active QA children, failed or cancelled matching
   QA following a successful install, identical coverage and unchanged binding.
   The new source must equal or descend from the owner. Late runs cannot
   release the replacement.
4. For missing evidence, drift, partial setup, failed removal or a foreign
   route, stop. Have the account owner compare the read-only route and script
   inventory, timestamps and deployment evidence under independent review.
   Bind the account, zone, deployment run, attempt, source, route ID and
   script name to the activation record. Record whether the exact route is
   absent and whether the script remains detached. Require a reviewed
   exact-owner repair plan for any detached Worker. Never delete by pattern,
   retry DELETE or replay QA to repair the workflow conclusion.

#### Verify the failed upload

Deployment 1317/1 has spent its authorization. Never replay it. Only
reviewed automatic deployment 1319/1 in `deploy` mode on the direct child of
`31ea2f6baecd5f2fa357db1570c2958c1757542e` can remove the exact detached
`osa-maint-52798502901-1-8f5e689aaf5b`. Never invoke the controller manually.
If that script is absent, skip repair and retain all normal activation checks.

1. Verify the four failed bot attempts of workflow 339062690 in sequence
   with the [jobs command](#verify-and-recover). Compare all 20 jobs per
   attempt against `repair_history`. Require skipped deployment and QA
   dispatch with empty steps in each attempt, no QA runs, a single parent
   at every source transition and no extra attempts or deployments.
   - 1315, run 52798502901/1, source `8f5e689aaf5b5a166939a1d7fcce1dfad6960f05`.
     Acceptance passed. Cover job 163433519289 failed before binding.
   - 1316, run 52806306721/1, source `c28f154afc0f0eba87099559e3ecc25893629b46`.
     Only baseline job 163457079751 failed at step 13. Cleanup passed.
     Gate 163460304758 and cover 163460304753 were skipped with no steps.
   - 1317, run 52813379588/1, source `16a6e8984155a73e09dcc9c985f67d528a565bf2`.
     Acceptance passed. Verify the reviewed `CF version history refused`
     failure in cover job 163484125658 at step 2, 18:35:40–18:35:53 UTC
     on 2026-12-30. Its binding step was skipped. No write was attempted.
   - 1318, run 52821321176/1, on the audit source above. Gate 163510735343
     passed. Cover job 163510834026 stopped at step 2 with `obsolete workflow`
     at 19:21:03–19:21:04 UTC on 2026-12-30 before provider access.
     Require the binding skipped and no steps in deployment 163510921921
     or QA dispatch 163510922609.
2. Require the [reviewed audit](#read-only-evidence-for-the-detached-worker)
   on the same source as 1318, workflow 350868939, run 52819793983/1,
   job 163502348285. Compare
   `gh api repos/StrayForest/old_sparky/actions/runs/52819793983/artifacts --jq '.artifacts[] | [.id,.name,.size_in_bytes,.digest,.expired]'`
   with sole unexpired artifact 18269995720,
   `cloudflare-readonly-audit-52819793983-1`, 891 bytes, SHA-256
   `5fc5e98006ffd30ed36bdbf3a8974edc5fd3ff6f7ec36d4ed4c348a5d80fd88c`.
   The credential job reads metadata only. The reviewed artifact had
   17 passing Worker checks and one review for the version-list envelope.
3. Require a matching active account and zone, the Draft route alone, only
   the Draft and target Workers, and an unmarked public HTTP 200. Creation
   and modification must be within 17:11:56–17:12:09 UTC inclusive on
   2026-12-30. Require HTTP 200, true success, complete results and no
   duplicate keys for both version reads. Only this exact Worker’s
   [version list](https://developers.cloudflare.com/api/workers/legacy/scripts/versions/methods/list/)
   GET may return explicit null errors or an empty array. Require exactly
   one canonical UUID for version one. Its
   [detail](https://developers.cloudflare.com/api/workers/legacy/scripts/versions/methods/get/)
   must return an empty errors array, the same version and UUID, a matching
   ETag and exactly the two expected secret bindings. Both records must
   report API source and the same creation instant in the upload window.
   Never record provider bodies or binding values.
4. Require disabled subdomain and previews and the exact
   [module](https://developers.cloudflare.com/api/workers/legacy/scripts/methods/get/)
   of 65,883 bytes with SHA-256
   `8d9b89d21d7d9e0827eb6aa53f5748dcfb4ccb59237ad42a3876d9857287cfae`.
   Repeat the authenticated history, audit metadata and all provider checks.
   Require the same UUID, timestamps, account, zone and inventories before
   one Worker DELETE.
   Verify only that Worker disappeared and repeat normal activation
   prerequisites. Missing permission, drift or uncertainty stops the job.
   A later delivery cannot retry this repair.

#### Confirm public availability

After uncertain removal, use this read-only check from a visitor network
outside production egress. It discards the body and reports no headers.

```bash
/usr/bin/python3 -I -B - <<'PY'
import http.client, secrets
connection = http.client.HTTPSConnection("old-sparky.com", timeout=15)
try:
    connection.request("GET", "/?reopened=" + secrets.token_hex(8))
    response = connection.getresponse()
    if response.status != 200 or response.getheader("X-Old-Sparky-Maintenance") is not None:
        raise SystemExit("Public reopening unconfirmed")
    print("Visitor HTTP 200, maintenance marker absent")
finally:
    connection.close()
PY
```

Record the observation with the exact source and attempt. It proves public
availability only. Keep the original sequencer conclusion and require the
next automatic release to earn its own install, QA and reopening evidence.

## Origin protection

- DONE: UFW permits 80/443 only from managed Cloudflare IPv4/IPv6 ranges and
  retains SSH/out-of-band console access.
- DONE: the daily `Platform Cloudflare range and UFW parity alert` workflow
  runs a read-only parity proof over pinned SSH and opens/updates a GitHub
  alert issue on failure. Configure repository notifications to deliver those
  issue alerts to the operator mailbox; the Cloudflare Certificate
  Transparency alert uses the separately configured Cloudflare email channel.
- OPTIONAL: Authenticated Origin Pulls is later defense-in-depth and does not
  replace Full(strict).

References: [Cloudflare cipher suites](https://developers.cloudflare.com/ssl/edge-certificates/additional-options/cipher-suites/),
[minimum TLS](https://developers.cloudflare.com/ssl/edge-certificates/additional-options/minimum-tls/),
[R2 cache](https://developers.cloudflare.com/cache/interaction-cloudflare-products/r2/).
