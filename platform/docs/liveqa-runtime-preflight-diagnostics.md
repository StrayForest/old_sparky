# Candidate LiveQA runtime preflight diagnostics

Candidate LiveQA preflight runs under the canonical release lock before
quiesce, receipt creation, migration or activation. It validates the exact
artifact/runtime, active payload and protected provider; it does not start
candidate services or browser QA. A failure has no candidate transaction
receipt.

Use the exact automatic production-child run and attempt authenticated by its
AUTO parent and successful Security run. Read its failed-step logs:

```bash
gh run view <PRODUCTION_CHILD_RUN_ID> \
  --repo StrayForest/old_sparky \
  --attempt <PRODUCTION_CHILD_ATTEMPT> \
  --log-failed \
  | rg '^RELEASE_DEPLOY schema=1 status=failed class=deployment .*candidate_class=liveqa_runtime candidate_stage='
```

Require exactly one marker whose `release_slug` matches the authenticated
artifact slug and whose `source_sha` equals that child's `TARGET_SHA` from the
same successful Security attempt. Generic `runtime_prepare` is the compatibility
fallback and does not identify a predicate. If the marker is absent, duplicated,
mismatched or generic, stop with cause unresolved; do not manually rerun the
wrapper, installer or preflight.

The stage identifies the exact validation boundary to inspect in the same
source:

| Marker stage | Validation boundary |
| --- | --- |
| `runtime_preflight_lock` | Canonical release-lock ancestry and inode identity. |
| `runtime_preflight_bootstrap_identity` | Authenticated bootstrap root, mode, release directory and slug. |
| `runtime_preflight_candidate_metadata` | `RELEASE.json` syntax, source SHA and release-slug binding. |
| `runtime_preflight_artifact` / `runtime_preflight_artifact_reserve` | Artifact binding, archive inventory and expanded-space reserve. |
| `runtime_preflight_runtime_inventory` / `runtime_preflight_runtime_manifest` / `runtime_preflight_runtime_filemap` / `runtime_preflight_runtime_members` | Candidate runtime tree, manifest schema, declared digests and required files/links. |
| `runtime_preflight_active_manifest` / `runtime_preflight_active_payload` / `runtime_preflight_active_runtime_*` | Active immutable manifest, payload tree and installed runtime contract. |
| `runtime_preflight_provider_binding` / `runtime_preflight_provider_protection` / `runtime_preflight_provider_tree` | Provider metadata match, protected-release closure and provider bytes/tree digest. |
| `runtime_preflight_tool_inventory` / `runtime_preflight_source_trees` / `runtime_preflight_source_apparmor` | Candidate tools, API/package source trees and fixed AppArmor profile. |
| `runtime_preflight_capacity` | Host free-space floor and candidate provider-copy projection. This marker may represent either the provider-only check or the later artifact-bound combined check: the shared capacity helper resets the diagnostic stage to `runtime_preflight_capacity` on entry. |
| `runtime_preflight_artifact_reserve` | Validation and sizing of the exact bootstrap archive and its `RELEASE.json` allocation evidence. If that reserve is valid but the combined capacity check fails, the emitted stage is `runtime_preflight_capacity`, not this stage. |

The provider-copy check runs twice when the candidate needs a new engine
provider. The first call checks the copy alone. After the exact bootstrap
archive is validated, the second call adds its extraction and fresh-venv
reserve. For that second call, let `B` be the payload filesystem's allocation
block size, `A` its available bytes, and `T` its total bytes. The engine copy
projection is the sum of each provider file and candidate `web/package-lock.json`
rounded up independently to `B`, plus `(engine_files + engine_links + 64) * B`.
The artifact reserve is the archive's block-rounded expanded members plus the
three validated `python_venv_install_evidence` allocations from `RELEASE.json`.
The check passes only when:

```text
A >= max(5 GiB, ceil(10% * T)) + 128 MiB
     + engine copy projection
     + artifact reserve
     + 128 MiB
```

The available and total bytes must describe the filesystem containing the
canonical LiveQA provider payload root, not a convenient parent such as `/`.
The two 128 MiB terms are separate existing reserves; do not subtract either,
round the combined requirement down, or change the threshold.

For retrospective attribution, use only the exact child run/attempt's
authenticated handoff: bind the candidate artifact and its outer digest, the
artifact's source SHA and release slug, the matching `RELEASE.json` evidence,
and the host capacity observation to that same invocation. A private,
read-only calculation from those sealed inputs can show which budget failed;
it is diagnostic evidence, not release authorization. If a required input or
same-filesystem observation is missing, keep the cause unresolved. There is no
standalone operator capacity CLI: do not invoke the installer, wrapper or
preflight manually, and do not infer provider capacity from an unrelated disk
report. The production child remains the owner of the source-bound check.

This pre-quiesce failure needs no transaction abort, rollback or candidate
receipt cleanup. The trusted supervisor owns bootstrap/artifact scratch cleanup;
require the exact child job's normal cleanup path to complete. If cleanup is
missing or fails, stop and use the [release recovery procedure](deployment-runbook.md#release-state-activation-and-recovery)
for the exact child state; never delete host paths by hand. A marker is
diagnostic evidence, not proof of cause or permission to change a check. Use the
exact failed predicate and its regression owner for a targeted fix; ordinary
Security, backup, AUTO and production-child requirements still apply.
After storage cleanup, the failed child and its AUTO attempt remain terminal;
do not rerun either. A fresh production attempt must follow the
[deployment runbook](deployment-runbook.md): use a fresh reviewed source push
and let exact-SHA Security, the source-bound backup and AUTO start a new child.
That child rechecks the exact artifact reserve against then-current provider
filesystem capacity before quiescence. Only its passing preflight establishes
admission; an offline estimate or completed cleanup does not.

For `runtime_preflight_active_payload`, use only the canonical [LiveQA payload
repair procedure](liveqa-payload-repair-runbook.md) when the exact observed
delta is one source-identical root-owned guard cache file or that file plus the
source-identical machine-lock cache file, and every other payload, manifest,
provider and release identity validates. Prepare must prove the selected
closed shape again under lock; apply must quarantine the whole cache directory
and pass the active-payload verifier. A machine-lock cache alone or any other
delta is outside that procedure and remains unresolved. Do not remove bytecode
or run a separate verifier by hand.
