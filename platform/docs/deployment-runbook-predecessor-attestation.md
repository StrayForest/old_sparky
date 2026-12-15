# Committed predecessor attestation

Use this one-time procedure only for active baseline P `1b3b150bd0b6ff2f68b5a78e05b15715ed9ab91c` while its deployment workflow remains failed and the current production pointers still identify P and baseline E `e587696c3e320ae32484d5b3ba826b94745af5ec`.

The original closed public-gate receipt bytes were overwritten when the gate opened. The closed preimage and prior deploy workflow success cannot be reconstructed. The fixed host proof reports both limitations; it does not mark the failed workflow successful or authorize replay.

## Procedure

1. Publish and pass exact-SHA Security for the reviewed C-only host-tools change. Resolve the host pin against that exact source and follow the standard C provisioning procedure in the [host-tools ADR](adr/production-host-tools-provisioning.md).
2. Select exact P as the target. Require the exact P source Security run and immutable release artifact producer, with matching run, attempt, artifact ID, digest, archive, `RELEASE.json`, candidate receipt and provenance.
3. Run source-bound `workflow_dispatch` mode `preflight` against P with its dispatch-input and host-tools bundle artifacts. Provision only on the documented eligible missing-C failure. Then require a fresh successful preflight for the same P and retry the original AUTO attempt once.
4. Before ordinary candidate acceptance, invoke the pinned, no-argument `host-active-predecessor-proof`. Accept its closed schema only if the active baseline remains exact P, pending markers are absent, all retained gate, stage, host, candidate, baseline and compatibility receipt hashes match, and the current C968 unit configuration digest is validated. The workflow must separately authenticate the exact failed P deployment attempt and successful P Security/artifact producers.
5. Continue all normal target source, restore-verified backup, host preflight, candidate-gate and install checks. Only the new exact P attempt can become successful.

Stop without changing release state if any source, run, artifact, host pointer, transaction marker or proof binding differs; if the host proof is unavailable; or if any current target check fails. Never rerun the prior deploy child, synthesize a deployment marker, or use this exception for another release.
