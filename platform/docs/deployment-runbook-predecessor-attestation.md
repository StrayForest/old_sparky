# Committed predecessor attestation

Use this one-time procedure only for active baseline P `1b3b150bd0b6ff2f68b5a78e05b15715ed9ab91c` while its deployment workflow remains failed and the current production pointers still identify P and baseline E `e587696c3e320ae32484d5b3ba826b94745af5ec`.

The original closed public-gate receipt bytes were overwritten when the gate opened. The closed preimage and prior deploy workflow success cannot be reconstructed. The fixed host proof reports both limitations; it does not mark the failed workflow successful or authorize replay.

## Procedure

### C bootstrap context

The non-activating C validator is accepted only for an exact `push` to `refs/heads/dev`, with the full, non-deployable C classifier tuple. A topic-branch `workflow_dispatch` or pull request runs the ordinary host-pin resolver and cannot validate the unpinned C source; do not retry that event or relax pin checks. After the reviewed C commit passes exact-SHA Security on `dev`, follow the standard C provisioning procedure in the [host-tools ADR](adr/production-host-tools-provisioning.md). Keep the active pin unchanged in C.

1. In the reviewed P source, set `platform/contracts/host_tools_pin.json` to the exact C commit and regenerate its 43-member closure from that commit. Validate the pin against the full P target history before running Security.
2. Select exact P as the target. Require the exact P source Security run and immutable release artifact producer, with matching run, attempt, artifact ID, digest, archive, `RELEASE.json`, candidate receipt and provenance.
3. Run source-bound `workflow_dispatch` mode `preflight` against P with its dispatch-input and host-tools bundle artifacts. Provision only on the documented eligible missing-C failure. Then require a fresh successful preflight for the same P and retry the original AUTO attempt once.
4. Before ordinary candidate acceptance, invoke the pinned, no-argument `host-active-predecessor-proof`. Keep P's recorded v1 unit-config digest as an opaque, receipt-bound historical value; do not compare it with today's host state. Validate today's configuration under `stable-config-v2`: installed unit bytes must match the verified immutable release source (Cloudflare must match the pinned C968 renderer), effective `ExecStart` argv and nonvolatile properties must match, and fragment paths, drop-ins, daemon-reload state and enablement must be exact. Validate service/timer runtime state separately and fail closed on unsupported states. Accept the closed proof only if both checks pass, the active baseline remains exact P, pending markers are absent, and all retained gate, stage, host, candidate, baseline and compatibility receipt hashes match. The workflow must separately authenticate the exact failed P deployment attempt and successful P Security/artifact producers.
5. Continue all normal target source, restore-verified backup, host preflight, candidate-gate and install checks. Only the new exact P attempt can become successful.

Stop without changing release state if any source, run, artifact, host pointer, transaction marker or proof binding differs; if the host proof is unavailable; or if any current target check fails. Never rerun the prior deploy child, synthesize a deployment marker, or use this exception for another release.

## Following normal releases

This attestation applies only to the fixed P predecessor. For later releases, retain the exact closed receipt bytes and the separate close-intent digest; the ordinary opened-gate verifier must validate both. Require the exact prior workflow result and normal source, backup, preflight, candidate and install checks. The fixed P attestation must reject every other baseline.
