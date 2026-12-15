# Missing or incompatible LiveQA engine provider

- Status: Active fail-closed operator guidance
- Owner: Production operator and platform release maintainers
- Last reviewed: 2026-12-15

The immutable provider is bound to the exact application source and runtime
manifest. A missing, stale or incompatible provider fails closed; that failure
earns no LiveQA credit and does not authorize release or pointer changes. Follow
the [CSP/live QA runbook](csp-live-qa-runbook.md) for the exact failed gate,
source and cleanup checks. For a candidate deployment failure, use the
[deployment runbook](deployment-runbook.md#release-state-activation-and-recovery)
and preserve its exact transaction and artifact bindings.

Do not install, copy or replace a provider from a checkout, temporary project
copy, prior task artifact or another release. The checked-in `provider-recover`
command is pinned to one historical source SHA and runtime-manifest digest; its
completed invocation is preserved as the
[2026-10-15 recovery record](archive/liveqa-provider-recovery-2026-10-15.md)
and is not a general repair path.

Before a new provider-only recovery can be considered, the production operator
and release maintainers must bind a reviewed procedure to the exact active
application SHA, failed workflow/run attempt, authenticated runtime artifact
and manifest, and the current/previous/active consumer identities. The
procedure must use a supported source-bound helper under the canonical release
lock and verify all protected consumers before and after publication. If the
current source does not provide that exact path, stop with the failure
preserved and route a reviewed forward correction through the normal
[GitHub Actions release chain](deployment-runbook.md#normal-production-deploy-through-github-actions).
