#!/usr/bin/env python3
"""Authenticate one failed production deploy as a baseline-input source only."""

from __future__ import annotations

import argparse
from dataclasses import dataclass
from datetime import datetime, timezone
import hashlib
import io
import json
import os
import re
import stat
import sys
import tempfile
import time
import zipfile
from pathlib import Path
from types import MappingProxyType
from typing import Any, Mapping

TOOLS_DIR = Path(__file__).resolve().parent
if str(TOOLS_DIR) not in sys.path:
    sys.path.insert(0, str(TOOLS_DIR))

from platform_backup_success_guard import (  # noqa: E402
    BackupBinding, BackupProofError, GitHubBackupProofApi, validate_receipt_archive,
)
from platform_live_qa_sequence import validate_actual_deploy_receipt  # noqa: E402
from platform_candidate_acceptance_receipt import (  # noqa: E402
    ReceiptError, validate_baseline_compatibility_value, validate_receipt as validate_candidate_receipt,
)
from platform_production_classifier_artifact import validate_manifest  # noqa: E402
from platform_workflow_provenance import (  # noqa: E402
    validate_autodeploy_dispatch, validate_failed_report_deployment,
    validate_recovery_source_security_gates,
)
from platform_workflow_input_guard import (  # noqa: E402
    validate_deployment_payload, validate_host_tools_payload,
)

REPOSITORY = "StrayForest/old_sparky"
DEPLOY_WORKFLOW_PATH = ".github/workflows/platform-production-deploy.yml"
DEPLOY_WORKFLOW_ID = 339062690
INCIDENT_SOURCE_SHA = "3d318f1f52e6f8b8bc0134d33690259881d620fe"
INCIDENT_DEPLOY_RUN_ID = "50394990144"
INCIDENT_DEPLOY_ATTEMPT = "1"
INCIDENT_RELEASE_SLUG = "gha-50394990144-1-3d318f1f52e6"
INCIDENT_FAILED_JOB_ID = 155487104352
INCIDENT_FAILED_JOB_NAME = "Deploy production"
INCIDENT_FAILED_STEP = "Validate actual-deployment handoff outputs"

SECURITY_RUN_ID = "50392475877"
SECURITY_RUN_ATTEMPT = "1"
SECURITY_WORKFLOW_ID = 339062797
SECURITY_ROUTE_ARTIFACT_ID = 17269302277
SECURITY_ROUTE_ARTIFACT_DIGEST = "sha256:092f1719371a0a46544c86222567b54fa02b1d8fb3ec7c1c0f6add6a32023ab0"
AUTO_RUN_ID = "50394378082"
AUTO_RUN_ATTEMPT = "1"
BACKUP_RUN_ID = "50394432119"
BACKUP_RUN_ATTEMPT = "1"
BACKUP_WORKFLOW_ID = 347174950
BACKUP_JOB_ID = 155480631209
BACKUP_ARTIFACT_ID = 17270630933
BACKUP_ARTIFACT_DIGEST = "sha256:96ed83463afa579bb813a31de26ab68b14ab8a1e47eb267b2a38fcc1bbe0ad43"

DEPLOY_INPUT_ARTIFACT_ID = 17270401821
DEPLOY_INPUT_ARTIFACT_DIGEST = "sha256:4ab4389e59e5abf39df4aa07af74d52b601f4c1ec071c34ec52ed6781e6a91b7"
HOST_TOOLS_HANDOFF_ARTIFACT_ID = 17270687205
HOST_TOOLS_HANDOFF_ARTIFACT_DIGEST = "sha256:b4c880a7b374689928e8ec0bc203e465d93d0c85854044ae0bc0a9c98c00eb03"
HOST_TOOLS_BUNDLE_ARTIFACT_ID = 17270341242
RELEASE_ARTIFACT_ID = 17269113588
RELEASE_ARTIFACT_DIGEST = "sha256:9a27caf9d4f90e19ab2591764bf5eaee439278cd3932030eedf9210213b31f1b"
ACTUAL_RECEIPT_ARTIFACT_ID = 17271470680
ACTUAL_RECEIPT_ARTIFACT_DIGEST = "sha256:8f40fa5ff1c8a9f0947c254e81cbbb727312a40ea67f3cbe1126e7eac0f005ee"
HOST_TOOLS_SHA = "5bb288d96229b04415ebce99ecc2f91b137e5fb8"

# A second, separate baseline-input attribution is pinned to the recovered
# f39 deployment. Keep it independent from the 3d report-only case above: this
# run failed during the remote deployment step, and its actual-deployment
# success receipt and post-deploy QA were never produced.
F39_SOURCE_SHA = "f39fc992c2b7279b4debf162111f9e2db16dad27"
F39_DEPLOY_RUN_ID = "50444038280"
F39_DEPLOY_ATTEMPT = "1"
F39_RELEASE_SLUG = "gha-50444038280-1-f39fc992c2b7"
F39_FAILED_JOB_ID = 155649688829
F39_FAILED_JOB_NAME = "Deploy production"
F39_FAILED_STEP = "Run production preflight or deployment"
F39_SECURITY_RUN_ID = "50442532009"
F39_SECURITY_RUN_ATTEMPT = "1"
F39_SECURITY_ROUTE_ARTIFACT_ID = 17291073232
F39_SECURITY_ROUTE_ARTIFACT_DIGEST = "sha256:26d8381fc631b37bf433129ec2e6d0b00b7395bce91296bde1597b25853465d2"
F39_SECURITY_RUNTIME_ARTIFACT_ID = 17290724933
F39_SECURITY_RUNTIME_ARTIFACT_DIGEST = "sha256:9810072790c594a0aac54c1a4e35eb3e20e2e3677e63c09cbe2b0f4f40ee8e1d"
F39_AUTO_RUN_ID = "50443609126"
F39_AUTO_RUN_ATTEMPT = "1"
F39_BACKUP_RUN_ID = "50443646828"
F39_BACKUP_RUN_ATTEMPT = "1"
F39_BACKUP_JOB_ID = 155645578979
F39_BACKUP_ARTIFACT_ID = 17291343438
F39_BACKUP_ARTIFACT_DIGEST = "sha256:e09f26d9c7d39fdef81f88c8d9846b440b5e2b8ea34d28474f4216d6c81dffd5"
F39_RELEASE_ARTIFACT_ID = 17292002078
F39_RELEASE_ARTIFACT_DIGEST = "sha256:4513a2bef1959d442c10dfa91c7d87107adfd9f9cfbe310bbcba97309db1fb5f"
F39_TARGET_ACCEPTANCE_ARTIFACT_ID = 17291794008
F39_TARGET_ACCEPTANCE_ARTIFACT_DIGEST = "sha256:1cd22bdf5802ad46f11943e361f54794e1df8a4eb2bfc566d32a1df813d2038f"
F39_BASELINE_ACCEPTANCE_ARTIFACT_ID = 17292097744
F39_BASELINE_ACCEPTANCE_ARTIFACT_DIGEST = "sha256:2a174116ee8afa3e32409cc0b12881c08ce9476f8b63f5c911567a3bd56107ae"
F39_CANDIDATE_HANDOFF_ARTIFACT_ID = 17291638634
F39_CANDIDATE_HANDOFF_ARTIFACT_DIGEST = "sha256:5fc47ce4ed4549ce710457e707f253334fa709afc118d750ed3f48d61a534100"
F39_HOST_TOOLS_HANDOFF_ARTIFACT_ID = 17292250779
F39_HOST_TOOLS_HANDOFF_ARTIFACT_DIGEST = "sha256:766f80e6afb4c611df831a1d4754068f32ec4a27bc296af7dbffe456b55a34ff"
F39_HOST_TOOLS_BUNDLE_ARTIFACT_ID = 17291657864
F39_HOST_TOOLS_BUNDLE_ARTIFACT_DIGEST = "sha256:87f7ab524650c23998777c26da821d8b79f124a0b4e9a421b8743ad18376741c"
F39_PREVIOUS_SOURCE_SHA = "9ba1ff0dd89f4bcd3dc12f8899d7b6b56f55bc25"
F39_PREVIOUS_RELEASE_SLUG = "gha-50434620524-1-9ba1ff0dd89f"
F39_PREVIOUS_DEPLOY_RUN_ID = "50434620524"
F39_PREVIOUS_RELEASE_ARTIFACT_ID = 17287053766
F39_PREVIOUS_RELEASE_ARTIFACT_DIGEST = "sha256:f5fb19a4c3f3644d036ee69aa6ae7494ef909f4fadf8a94e6853fc8d340f12ce"
F39_PREVIOUS_RELEASE_ARTIFACT_SIZE = 74_380_194
F39_DEPLOY_INPUT_ARTIFACT_ID = 17291927065
F39_DEPLOY_INPUT_ARTIFACT_DIGEST = "sha256:bf5fe3d8b58fc37a0ddbfd4d80255324ab75ba81ea232bddb1dfdaf1c743e5b2"
F39_DEPLOY_INPUT_ARTIFACT_SIZE = 419
F39_RELEASE_ARTIFACT_SIZE = 74_381_106
F39_TARGET_ACCEPTANCE_ARTIFACT_SIZE = 1_022
F39_BASELINE_ACCEPTANCE_ARTIFACT_SIZE = 1_848
F39_CANDIDATE_HANDOFF_ARTIFACT_SIZE = 148_817_678
F39_HOST_TOOLS_HANDOFF_ARTIFACT_SIZE = 743
F39_HOST_TOOLS_BUNDLE_ARTIFACT_SIZE = 507_466
F39_BACKUP_ARTIFACT_SIZE = 986
F39_SECURITY_ROUTE_ARTIFACT_SIZE = 624
F39_SECURITY_RUNTIME_ARTIFACT_SIZE = 2_389

MAX_PROOF_BYTES = 32_768
MAX_SMALL_ARTIFACT_BYTES = 1_048_576
MAX_RELEASE_ARTIFACT_BYTES = 100_000_000
PROOF_KIND = "platform-incident-active-baseline-input"
PROOF_PURPOSE = "baseline_artifact_authentication_only"
PROOF_MEMBER = "incident-baseline-input.json"
F39_PROOF_KIND = "platform-incident-active-baseline-f39-input"
F39_PROOF_MEMBER = "f39-baseline-input.json"

CONSUMER_KEYS = frozenset({
    "target_sha", "deploy_run_id", "deploy_run_attempt", "security_run_id",
    "security_run_attempt", "autodeploy_run_id", "autodeploy_run_attempt",
})
INCIDENT_KEYS = frozenset({
    "source_sha", "release_slug", "deploy_run_id", "deploy_run_attempt",
    "failed_job_id", "failed_step", "security_run_id", "security_run_attempt",
    "classifier_manifest_digest", "backup_run_id", "backup_run_attempt",
    "backup_artifact_id", "backup_artifact_digest", "backup_receipt_sha256",
    "autodeploy_run_id", "autodeploy_run_attempt", "release_artifact_id",
    "release_artifact_digest", "release_archive_sha256", "release_json_sha256",
    "actual_receipt_artifact_id", "actual_receipt_artifact_digest",
    "actual_receipt_sha256", "host_tools_sha", "host_tools_handoff_artifact_id",
    "host_tools_handoff_artifact_digest", "host_readonly_output_sha256",
})
PROOF_KEYS = frozenset({"schema", "kind", "purpose", "consumer", "incident"})
F39_INCIDENT_KEYS = frozenset({
    "source_sha", "release_slug", "deploy_run_id", "deploy_run_attempt",
    "failed_job_id", "failed_step", "security_run_id", "security_run_attempt",
    "classifier_artifact_id", "classifier_artifact_digest", "classifier_manifest_digest",
    "security_runtime_artifact_id", "security_runtime_artifact_digest",
    "deploy_input_artifact_id", "deploy_input_artifact_digest",
    "backup_run_id", "backup_run_attempt",
    "backup_artifact_id", "backup_artifact_digest", "backup_receipt_sha256",
    "autodeploy_run_id", "autodeploy_run_attempt", "release_artifact_id",
    "release_artifact_digest", "release_archive_sha256", "release_json_sha256",
    "target_acceptance_artifact_id", "target_acceptance_artifact_digest",
    "baseline_acceptance_artifact_id", "baseline_acceptance_artifact_digest",
    "candidate_handoff_artifact_id", "candidate_handoff_artifact_digest",
    "actual_deployment_receipt_absent", "host_tools_sha",
    "host_tools_handoff_artifact_id", "host_tools_handoff_artifact_digest",
    "host_tools_bundle_artifact_id", "host_tools_bundle_artifact_digest",
    "previous_source_sha", "previous_release_slug", "baseline_release_json_sha256",
    "previous_release_artifact_id", "previous_release_artifact_digest",
    "baseline_archive_sha256", "baseline_receipt_sha256", "baseline_compatibility_receipt_sha256",
    "candidate_receipt_sha256", "candidate_unit_config_sha256",
    "opened_receipt_sha256", "host_proof_sha256",
    "host_readonly_output_sha256",
})
E61_INCIDENT_KEYS = F39_INCIDENT_KEYS | frozenset({
    "verifier_host_tools_sha", "f39_baseline_proof_artifact_id",
    "f39_baseline_proof_artifact_digest", "f39_baseline_proof_sha256",
})


@dataclass(frozen=True)
class ArtifactPin:
    run_id: str
    artifact_id: int
    name: str
    digest: str
    size: int
    max_size: int = MAX_SMALL_ARTIFACT_BYTES


@dataclass(frozen=True)
class FrozenIncidentProfile:
    """One fixed, source-bound failed-deploy baseline attribution."""

    name: str
    source_sha: str
    deploy_run_id: str
    deploy_attempt: str
    release_slug: str
    failed_job_id: int
    failed_job_name: str
    failed_step: str
    failed_step_number: int
    security_run_id: str
    security_attempt: str
    security_route: ArtifactPin
    security_runtime: ArtifactPin
    security_job_count: int
    autodeploy_run_id: str
    autodeploy_attempt: str
    backup_run_id: str
    backup_attempt: str
    backup_job_id: int
    backup_artifact: ArtifactPin
    deploy_input: ArtifactPin
    host_handoff: ArtifactPin
    host_handoff_producer_job_id: str
    host_verifier_job_id: str
    host_bundle: ArtifactPin
    release_artifact: ArtifactPin
    target_acceptance: ArtifactPin
    baseline_acceptance: ArtifactPin
    candidate_handoff: ArtifactPin
    previous_source_sha: str
    previous_release_slug: str
    previous_run_id: str
    previous_release_artifact: ArtifactPin
    incident_host_tools_sha: str
    verifier_host_tools_sha: str
    proof_kind: str
    proof_member: str
    proof_artifact_prefix: str
    proof_steps: tuple[str, str, str]
    sealer_auth_step: str
    sealer_auth_conclusion: str
    incident_keys: frozenset[str]
    nested_proof_pin: ArtifactPin | None = None
    nested_proof_profile: str | None = None


def _pin(run_id: str, artifact_id: int, name: str, digest: str,
         size: int, max_size: int = MAX_SMALL_ARTIFACT_BYTES) -> ArtifactPin:
    return ArtifactPin(run_id, artifact_id, name, digest, size, max_size)


F39_PROFILE = FrozenIncidentProfile(
    name="f39", source_sha=F39_SOURCE_SHA, deploy_run_id=F39_DEPLOY_RUN_ID,
    deploy_attempt=F39_DEPLOY_ATTEMPT, release_slug=F39_RELEASE_SLUG,
    failed_job_id=F39_FAILED_JOB_ID, failed_job_name=F39_FAILED_JOB_NAME,
    failed_step=F39_FAILED_STEP, failed_step_number=26,
    security_run_id=F39_SECURITY_RUN_ID, security_attempt=F39_SECURITY_RUN_ATTEMPT,
    security_route=_pin(F39_SECURITY_RUN_ID, F39_SECURITY_ROUTE_ARTIFACT_ID,
                        f"platform-ci-route-{F39_SECURITY_RUN_ID}-1",
                        F39_SECURITY_ROUTE_ARTIFACT_DIGEST, F39_SECURITY_ROUTE_ARTIFACT_SIZE),
    security_runtime=_pin(F39_SECURITY_RUN_ID, F39_SECURITY_RUNTIME_ARTIFACT_ID,
                          f"platform-release-runtime-proof-{F39_SECURITY_RUN_ID}-1",
                          F39_SECURITY_RUNTIME_ARTIFACT_DIGEST, F39_SECURITY_RUNTIME_ARTIFACT_SIZE),
    security_job_count=24, autodeploy_run_id=F39_AUTO_RUN_ID,
    autodeploy_attempt=F39_AUTO_RUN_ATTEMPT, backup_run_id=F39_BACKUP_RUN_ID,
    backup_attempt=F39_BACKUP_RUN_ATTEMPT, backup_job_id=F39_BACKUP_JOB_ID,
    backup_artifact=_pin(F39_BACKUP_RUN_ID, F39_BACKUP_ARTIFACT_ID,
                         f"platform-backup-success-{F39_BACKUP_RUN_ID}-1",
                         F39_BACKUP_ARTIFACT_DIGEST, F39_BACKUP_ARTIFACT_SIZE),
    deploy_input=_pin(F39_DEPLOY_RUN_ID, F39_DEPLOY_INPUT_ARTIFACT_ID,
                      f"platform-production-deploy-input-{F39_DEPLOY_RUN_ID}-1",
                      F39_DEPLOY_INPUT_ARTIFACT_DIGEST, F39_DEPLOY_INPUT_ARTIFACT_SIZE),
    host_handoff=_pin(F39_DEPLOY_RUN_ID, F39_HOST_TOOLS_HANDOFF_ARTIFACT_ID,
                      f"platform-host-tools-handoff-{F39_DEPLOY_RUN_ID}-1",
                      F39_HOST_TOOLS_HANDOFF_ARTIFACT_DIGEST, F39_HOST_TOOLS_HANDOFF_ARTIFACT_SIZE),
    host_handoff_producer_job_id="155646942891",
    host_verifier_job_id="155647028220",
    host_bundle=_pin(F39_DEPLOY_RUN_ID, F39_HOST_TOOLS_BUNDLE_ARTIFACT_ID,
                     f"platform-host-tools-bundle-{F39_DEPLOY_RUN_ID}-1",
                     F39_HOST_TOOLS_BUNDLE_ARTIFACT_DIGEST, F39_HOST_TOOLS_BUNDLE_ARTIFACT_SIZE,
                     8 * 1024 * 1024),
    release_artifact=_pin(F39_DEPLOY_RUN_ID, F39_RELEASE_ARTIFACT_ID,
                          f"platform-release-artifact-{F39_DEPLOY_RUN_ID}-1",
                          F39_RELEASE_ARTIFACT_DIGEST, F39_RELEASE_ARTIFACT_SIZE,
                          MAX_RELEASE_ARTIFACT_BYTES),
    target_acceptance=_pin(F39_DEPLOY_RUN_ID, F39_TARGET_ACCEPTANCE_ARTIFACT_ID,
                           f"platform-candidate-acceptance-{F39_DEPLOY_RUN_ID}-1",
                           F39_TARGET_ACCEPTANCE_ARTIFACT_DIGEST,
                           F39_TARGET_ACCEPTANCE_ARTIFACT_SIZE),
    baseline_acceptance=_pin(F39_DEPLOY_RUN_ID, F39_BASELINE_ACCEPTANCE_ARTIFACT_ID,
                             f"platform-baseline-candidate-acceptance-{F39_DEPLOY_RUN_ID}-1",
                             F39_BASELINE_ACCEPTANCE_ARTIFACT_DIGEST,
                             F39_BASELINE_ACCEPTANCE_ARTIFACT_SIZE),
    candidate_handoff=_pin(F39_DEPLOY_RUN_ID, F39_CANDIDATE_HANDOFF_ARTIFACT_ID,
                           f"platform-candidate-acceptance-inputs-{F39_DEPLOY_RUN_ID}-1",
                           F39_CANDIDATE_HANDOFF_ARTIFACT_DIGEST,
                           F39_CANDIDATE_HANDOFF_ARTIFACT_SIZE, 256 * 1024 * 1024),
    previous_source_sha=F39_PREVIOUS_SOURCE_SHA,
    previous_release_slug=F39_PREVIOUS_RELEASE_SLUG,
    previous_run_id=F39_PREVIOUS_DEPLOY_RUN_ID,
    previous_release_artifact=_pin(F39_PREVIOUS_DEPLOY_RUN_ID,
                                   F39_PREVIOUS_RELEASE_ARTIFACT_ID,
                                   f"platform-release-artifact-{F39_PREVIOUS_DEPLOY_RUN_ID}-1",
                                   F39_PREVIOUS_RELEASE_ARTIFACT_DIGEST,
                                   F39_PREVIOUS_RELEASE_ARTIFACT_SIZE, MAX_RELEASE_ARTIFACT_BYTES),
    incident_host_tools_sha=HOST_TOOLS_SHA, verifier_host_tools_sha=HOST_TOOLS_SHA,
    proof_kind=F39_PROOF_KIND, proof_member=F39_PROOF_MEMBER,
    proof_artifact_prefix="platform-incident-active-baseline-f39-",
    proof_steps=("Verify exact recovered f39 baseline on the live host",
                 "Create exact f39 baseline input proof", "Publish exact f39 baseline input proof"),
    sealer_auth_step="Authenticate exact incident baseline input proof",
    sealer_auth_conclusion="skipped",
    incident_keys=F39_INCIDENT_KEYS,
)

E61_SOURCE_SHA = "1e61fea42e5dc92bae6f8b101ec3bfa0eef654a8"
E61_DEPLOY_RUN_ID = "50467095394"
E61_DEPLOY_ATTEMPT = "1"
E61_RELEASE_SLUG = "gha-50467095394-1-1e61fea42e5d"
# C5 passed exact-SHA Security; its immutable source is the E61 host verifier.
# The incident's historical application host-tools pin remains 5bb below.
E61_C_HOST_TOOLS_SHA = "6f0a0b40b5dc2482147ef4ef521dccef0e55ff87"
E61_PROFILE = FrozenIncidentProfile(
    name="e61", source_sha=E61_SOURCE_SHA, deploy_run_id=E61_DEPLOY_RUN_ID,
    deploy_attempt=E61_DEPLOY_ATTEMPT, release_slug=E61_RELEASE_SLUG,
    failed_job_id=155721663778, failed_job_name="Deploy production",
    failed_step="Run production preflight or deployment",
    failed_step_number=26, security_run_id="50465751540", security_attempt="1",
    security_route=_pin("50465751540", 17301230198,
                        "platform-ci-route-50465751540-1",
                        "sha256:12a9e1986456e3aa12288c6fcd727e557848507d76358e10d9feb64795068cf8",
                        660),
    security_runtime=_pin("50465751540", 17301210794,
                          "platform-release-runtime-proof-50465751540-1",
                          "sha256:5b3d54a29b34c6333d65f5e1f4a984e018636c3c421cb00887c09f2a5c4012d0",
                          2393),
    security_job_count=24, autodeploy_run_id="50466921065", autodeploy_attempt="1",
    backup_run_id="50466948046", backup_attempt="1", backup_job_id=155719113507,
    backup_artifact=_pin("50466948046", 17301895087,
                         "platform-backup-success-50466948046-1",
                         "sha256:ef21d7d85f9f99cd88371cfbf1b3716e0a603987e0f8fc1309ebac9de1565ac1",
                         986),
    deploy_input=_pin(E61_DEPLOY_RUN_ID, 17300744777,
                      "platform-production-deploy-input-50467095394-1",
                      "sha256:2507271e762bad91df154818faa47d721d069915abfa7214616faad282dc4f1b",
                      419),
    host_handoff=_pin(E61_DEPLOY_RUN_ID, 17301266985,
                      "platform-host-tools-handoff-50467095394-1",
                      "sha256:8eaca3bb6043f6b17496bd07d270cdf644f8494d47b049cb7f6cae515d6dd9f6",
                      742),
    host_handoff_producer_job_id="155719639641",
    host_verifier_job_id="155719768060",
    host_bundle=_pin(E61_DEPLOY_RUN_ID, 17300609208,
                     "platform-host-tools-bundle-50467095394-1",
                     "sha256:eab00600f129e933492e71bcd9007e86254debb66129ba6a91b726a2d7a6145e",
                     507466, 8 * 1024 * 1024),
    release_artifact=_pin(E61_DEPLOY_RUN_ID, 17301317550,
                          "platform-release-artifact-50467095394-1",
                          "sha256:7c910014aef08291569a91c51a0aaa9390bd2a75c68d8c8f458f052b70887623",
                          74_389_770, MAX_RELEASE_ARTIFACT_BYTES),
    target_acceptance=_pin(E61_DEPLOY_RUN_ID, 17301542493,
                           "platform-candidate-acceptance-50467095394-1",
                           "sha256:416612d0b1130319b69fe9148d21abdf507d44781320635d6b0e93ebc35e4ac9",
                           1_022),
    baseline_acceptance=_pin(E61_DEPLOY_RUN_ID, 17302030049,
                             "platform-baseline-candidate-acceptance-50467095394-1",
                             "sha256:8bac335d4e585f3ccff68b1714ee19eca8cd3e82cec48eaf194bc92f58c13cc5",
                             1_848),
    candidate_handoff=_pin(E61_DEPLOY_RUN_ID, 17300828912,
                           "platform-candidate-acceptance-inputs-50467095394-1",
                           "sha256:998dd0b083ec6223c5907257ac1fbb272ddea1a5fd84c68a539a3661e4a2c74c",
                           148_826_184, 256 * 1024 * 1024),
    previous_source_sha=F39_SOURCE_SHA,
    previous_release_slug=F39_RELEASE_SLUG,
    previous_run_id=F39_DEPLOY_RUN_ID,
    previous_release_artifact=_pin(F39_DEPLOY_RUN_ID, 17292002078,
                                   "platform-release-artifact-50444038280-1",
                                   "sha256:4513a2bef1959d442c10dfa91c7d87107adfd9f9cfbe310bbcba97309db1fb5f",
                                   74_381_106, MAX_RELEASE_ARTIFACT_BYTES),
    incident_host_tools_sha=HOST_TOOLS_SHA, verifier_host_tools_sha=E61_C_HOST_TOOLS_SHA,
    proof_kind="platform-incident-active-baseline-e61-input",
    proof_member="e61-baseline-input.json",
    proof_artifact_prefix="platform-incident-active-baseline-e61-",
    proof_steps=("Verify exact active 1e61 baseline on the live host",
                 "Create exact 1e61 predecessor baseline proof",
                 "Publish exact 1e61 predecessor baseline proof"),
    sealer_auth_step="Authenticate exact f39 baseline input proof",
    sealer_auth_conclusion="success",
    incident_keys=E61_INCIDENT_KEYS,
    nested_proof_pin=_pin(E61_DEPLOY_RUN_ID, 17301352546,
                          "platform-incident-active-baseline-f39-50467095394-1",
                          "sha256:67db72c6a06c384ddb7dd361764c764fda748f4d0dae71da30a50f778b15de29",
                          1_819),
    nested_proof_profile="f39",
)
# Only the recovered 4ed install can supply this predecessor. The original
# deployment marker remains failed and the new deployment must pass all gates.
R4ED_HOST_TOOLS_SHA = "b8d95133aa44eb9764ffe5cfd792ac25a47e5d9b"
R4ED_PROFILE = FrozenIncidentProfile(
    name="r4ed", source_sha="4ed8305f2ac9cbb49a105ba18439971bf7450a9c",
    deploy_run_id="50900925906", deploy_attempt="1",
    release_slug="gha-50900925906-1-4ed8305f2ac9",
    failed_job_id=157125803064, failed_job_name="Deploy production",
    failed_step="Run production preflight or deployment", failed_step_number=26,
    security_run_id="50897835023", security_attempt="1",
    security_route=_pin("50897835023", 17479527429,
        "platform-ci-route-50897835023-1",
        "sha256:09e5297d13bf075a35392b247244355ff67492834e8d13752dd2706a094e81b4",
        633),
    security_runtime=_pin("50897835023", 17478648415,
        "platform-release-runtime-proof-50897835023-1",
        "sha256:afe479eac87c48fa10d977ed2c788bc375daa13be412447364e118c609c66004",
        2_394),
    security_job_count=24, autodeploy_run_id="50900515355", autodeploy_attempt="1",
    backup_run_id="50900572381", backup_attempt="1", backup_job_id=157119719751,
    backup_artifact=_pin("50900572381", 17481006846,
        "platform-backup-success-50900572381-1",
        "sha256:3f6a8a006fd381843137e0ccceb2ea136d599d51fc7cb0a8cf2ae8500f4c0fc5",
        986),
    deploy_input=_pin("50900925906", 17481291059,
        "platform-production-deploy-input-50900925906-1",
        "sha256:db049158de88fea6a5420c0eed5441d062c40a74eee8a3ba27655144e080a3e5",
        421),
    host_handoff=_pin("50900925906", 17480958570,
        "platform-host-tools-handoff-50900925906-1",
        "sha256:d00002236aaae1270f92bc4bd3a157a04ff59e0e9d3146d48648f22ef2fb426b",
        745),
    host_handoff_producer_job_id="157121092799", host_verifier_job_id="157121276660",
    host_bundle=_pin("50900925906", 17481695645,
        "platform-host-tools-bundle-50900925906-1",
        "sha256:ddccc9bcb152a7d025f4b49f3c32317cc4940c39e021ca39c59af4466160f825",
        514_374, 8 * 1024 * 1024),
    release_artifact=_pin("50900925906", 17479589395,
        "platform-release-artifact-50900925906-1",
        "sha256:9bf1b76a7fea814af52d69375653931766314b70bfef38bfa3090e71004a547a",
        74_610_155, MAX_RELEASE_ARTIFACT_BYTES),
    target_acceptance=_pin("50900925906", 17482470837,
        "platform-candidate-acceptance-50900925906-1",
        "sha256:5322eafb98fb130fa84ecd41b8e0abbf7a8a9dda9b29e0ca0b034915d7b57f96",
        1_024),
    baseline_acceptance=_pin("50900925906", 17480393122,
        "platform-baseline-candidate-acceptance-50900925906-1",
        "sha256:437853f811eb250520c9e03eaf9d6936c8b35dda31ed68933b96c3d3118eddb4",
        1_853),
    candidate_handoff=_pin("50900925906", 17480772785,
        "platform-candidate-acceptance-inputs-50900925906-1",
        "sha256:a4c65167a3fe59ca8665c8e57893ac561eeb34647f45d704133dc23bd7bc1fd7",
        149_271_957, 256 * 1024 * 1024),
    previous_source_sha="99d93803cbbd370121f53623c991989f1baa56d1",
    previous_release_slug="gha-50870706587-1-99d93803cbbd", previous_run_id="50870706587",
    previous_release_artifact=_pin("50870706587", 17468086912,
        "platform-release-artifact-50870706587-1",
        "sha256:c16a2df3693e3e41351fa9ba29c8aa61a71a00340b5d4df5f9dee447428d2c10",
        74_609_499, MAX_RELEASE_ARTIFACT_BYTES),
    incident_host_tools_sha=R4ED_HOST_TOOLS_SHA, verifier_host_tools_sha=R4ED_HOST_TOOLS_SHA,
    proof_kind="platform-incident-active-baseline-r4ed-input",
    proof_member="r4ed-baseline-input.json",
    proof_artifact_prefix="platform-incident-active-baseline-r4ed-",
    proof_steps=("Verify exact active 4ed baseline on the live host",
                 "Create exact 4ed predecessor baseline proof",
                 "Publish exact 4ed predecessor baseline proof"),
    sealer_auth_step="Authenticate exact 1e61 predecessor baseline proof",
    sealer_auth_conclusion="skipped",
    incident_keys=F39_INCIDENT_KEYS,
)

# Only the recovered c7 install can supply this predecessor. The original
# deployment marker remains failed and the new deployment must pass all gates.
RC7_HOST_TOOLS_SHA = "4114b9641dc9dc285d496c1b00e916a42cb1805e"
RC7_PROFILE = FrozenIncidentProfile(
    name="rc7", source_sha="c7ecad385add59c2fcad73e4f60d3a9904c072d7",
    deploy_run_id="52040346712", deploy_attempt="1",
    release_slug="gha-52040346712-1-c7ecad385add",
    failed_job_id=160909901509, failed_job_name="Deploy production",
    failed_step="Run production preflight or deployment", failed_step_number=26,
    security_run_id="52038948425", security_attempt="1",
    security_route=_pin("52038948425", 17947217219,
        "platform-ci-route-52038948425-1",
        "sha256:b4fa1c945408daaa6952e738d863e97e28965edac662342984a00122729830e3",
        798),
    security_runtime=_pin("52038948425", 17946914049,
        "platform-release-runtime-proof-52038948425-1",
        "sha256:b52020f28afdd2f83ab18ddd065873c5d5789264f9271a286f4896db264b71fe",
        2_392),
    security_job_count=24, autodeploy_run_id="52040122715", autodeploy_attempt="1",
    backup_run_id="52040162737", backup_attempt="1", backup_job_id=160906777095,
    backup_artifact=_pin("52040162737", 17947099119,
        "platform-backup-success-52040162737-1",
        "sha256:21c3cf15afe70800eefc73bc7d63413e3964d2769628cde2d485c15eadd5daa1",
        986),
    deploy_input=_pin("52040346712", 17948006959,
        "platform-production-deploy-input-52040346712-1",
        "sha256:7293e7b4e38d2efd3e654da8dced75bd603547c0292c03cf0a39af6f0900930c",
        421),
    host_handoff=_pin("52040346712", 17946929555,
        "platform-host-tools-handoff-52040346712-1",
        "sha256:6ba531842297b02cc375f2a6aef0efa5c9eade8fda8de7bcceeadb69906cf9d6",
        744),
    host_handoff_producer_job_id="160907447431", host_verifier_job_id="160907568752",
    host_bundle=_pin("52040346712", 17948162377,
        "platform-host-tools-bundle-52040346712-1",
        "sha256:6b63e0ba4470c7eef4e8de07ce9042acae977c3119258b9673542dad006074f5",
        515_154, 8 * 1024 * 1024),
    release_artifact=_pin("52040346712", 17948730257,
        "platform-release-artifact-52040346712-1",
        "sha256:9e1505866002787d1ba352b57ed125b7dea60996f355dd293392b8ea20ff6630",
        74_737_615, MAX_RELEASE_ARTIFACT_BYTES),
    target_acceptance=_pin("52040346712", 17948860051,
        "platform-candidate-acceptance-52040346712-1",
        "sha256:53aa60907789bab554ebc1bf7856eb050edda7906c1ceee5402b54400d966bae",
        1_023),
    baseline_acceptance=_pin("52040346712", 17948327875,
        "platform-baseline-candidate-acceptance-52040346712-1",
        "sha256:d2e99cc2026afdcefa8aa42410971d6a744a3464bd13d771b76c40b77d6ce93e",
        1_848),
    candidate_handoff=_pin("52040346712", 17948425793,
        "platform-candidate-acceptance-inputs-52040346712-1",
        "sha256:c07a01679e59548e404048c053da50df1b358a6f377890da69e44d2f6f62b103",
        149_521_641, 256 * 1024 * 1024),
    previous_source_sha="c37db2320a4418f9c6effee6ac1560958c742d19",
    previous_release_slug="gha-52013887828-1-c37db2320a44", previous_run_id="52013887828",
    previous_release_artifact=_pin("52013887828", 17937139269,
        "platform-release-artifact-52013887828-1",
        "sha256:ca46f783a13d2b0b1a1c93ad8538bba6d47644e0140a34077b2ccfa8f309354f",
        74_727_607, MAX_RELEASE_ARTIFACT_BYTES),
    incident_host_tools_sha=RC7_HOST_TOOLS_SHA, verifier_host_tools_sha=RC7_HOST_TOOLS_SHA,
    proof_kind="platform-incident-active-baseline-rc7-input",
    proof_member="rc7-baseline-input.json",
    proof_artifact_prefix="platform-incident-active-baseline-rc7-",
    proof_steps=("Verify exact active c7 baseline on the live host",
                 "Create exact c7 predecessor baseline proof",
                 "Publish exact c7 predecessor baseline proof"),
    sealer_auth_step="Authenticate exact 1e61 predecessor baseline proof",
    sealer_auth_conclusion="skipped",
    incident_keys=F39_INCIDENT_KEYS,
)

# These checksums bind the original attempts, including every job identity
# and ordered step outcome. The fresh verifier must reproduce the receipt hashes.
RC7_JOB_DIGESTS = MappingProxyType({
    "security": "1b5fbfa2a3f567913ac01162a736591eb206e14eb15c057e40dfd76dac253791",
    "auto": "c0ca7f47600e40bb57f2544fb67b47bb0b086389a7c3e2646a737f60438b27aa",
    "backup": "69b067ba2ad0e7764d5f5af10847dc8900fcb9434cf4cdafad1ca8fe48493e0c",
    "deploy": "b7ed11a86f31788451b8310af47f5bcd0439e46e05e88e99f1b5c199d41b90a7",
})
RC7_HOST_DIGESTS = MappingProxyType({
    "release_json_sha256": "8714f2b971e049b8e233cf98930113eff556507f2511d55991e232fdec1130b6",
    "archive_sha256": "eccddd1f098b1fd6b13910b70b0ceac767e92364f70aaf4900bd03dcc5196fe0",
    "baseline_release_json_sha256": "cff8f7fce57e74e7e5e0f111a44ca65ac8328869a3053fd908832c101e8a0a31",
    "candidate_unit_config_sha256": "e6e5b7c150c8fc8810a8832e11270b549345dab15667d370721fb1e8e290eea6",
    "candidate_receipt_sha256": "0db134044251f923b4741d66dae56e2c45faa0c421e8b0e53af88d4b2cf1b18f",
    "baseline_receipt_sha256": "98d754e9920a3adab419f3f3430516bf3012d192e179af55c6972ca9578d057b",
    "baseline_compatibility_receipt_sha256": "0420fc08b1b1cdbdb0c9e444f397aa619fb3528fe8e6920b19eec07a046cb4cc",
    "host_proof_sha256": "93d2347e2e4b15de5e984c86043d3b515958750c25a6aec7f06e57259daa3126",
    "opened_receipt_sha256": "e1b0e593f6cb0546cd49d5ffbd608e8bdcce549c5326a4a687ceeb3712f0b8db",
})

# Only the recovered a8b install can supply this predecessor. The original
# deployment marker remains failed and the new deployment must pass all gates.
RA8B_HOST_TOOLS_SHA = "06f091310f276bcd1cea6a430a3bfad72b49ad74"
RA8B_PROFILE = FrozenIncidentProfile(
    name="ra8b", source_sha="a8b599d7ce5c342b7433d5d9e35b3835e6631f9f",
    deploy_run_id="52417854640", deploy_attempt="1",
    release_slug="gha-52417854640-1-a8b599d7ce5c",
    failed_job_id=162149383796, failed_job_name="Deploy production",
    failed_step="Run production preflight or deployment", failed_step_number=26,
    security_run_id="52415998278", security_attempt="1",
    security_route=_pin("52415998278", 18100348746,
        "platform-ci-route-52415998278-1",
        "sha256:bd49c28c0c9c61526075c14552695d3c4ae7dba1d86b5fd3967741a72912e1fd",
        679),
    security_runtime=_pin("52415998278", 18099968379,
        "platform-release-runtime-proof-52415998278-1",
        "sha256:4097def79af64ab4c20231cce56aa04cdd507d53ffcf70428e42a73d2849ed2d",
        2_391),
    security_job_count=24, autodeploy_run_id="52417549376", autodeploy_attempt="1",
    backup_run_id="52417592898", backup_attempt="1", backup_job_id=162145057885,
    backup_artifact=_pin("52417592898", 18099868657,
        "platform-backup-success-52417592898-1",
        "sha256:b412db71f24aa2aad566968ca106d7e4c2a25009f9a995e7aca04222c77fd785",
        986),
    deploy_input=_pin("52417854640", 18101351129,
        "platform-production-deploy-input-52417854640-1",
        "sha256:868b26bfd626bcccfa5f06b958d2371df225094f6a0e60446bdf3410b38b3b5d",
        420),
    host_handoff=_pin("52417854640", 18100418791,
        "platform-host-tools-handoff-52417854640-1",
        "sha256:c8361a0a9362ebae161c1c1899a3744f800500db6810a062c46323859cf4b4b6",
        744),
    host_handoff_producer_job_id="162146046631", host_verifier_job_id="162146173894",
    host_bundle=_pin("52417854640", 18101382097,
        "platform-host-tools-bundle-52417854640-1",
        "sha256:d5a1d08677b82f7538146106653fadf6b2fe778881f8f803b79f73841b379852",
        515_616, 8 * 1024 * 1024),
    release_artifact=_pin("52417854640", 18100544651,
        "platform-release-artifact-52417854640-1",
        "sha256:e1a710e5160f8ecbe837249fccce6897e4cc634beb5f1886c7c979c8efadf939",
        74_818_716, MAX_RELEASE_ARTIFACT_BYTES),
    target_acceptance=_pin("52417854640", 18101666253,
        "platform-candidate-acceptance-52417854640-1",
        "sha256:1a673e373756fa14f8df191f92668869d69d9563591cc693d18d2a55b0254fe3",
        1_022),
    baseline_acceptance=_pin("52417854640", 18102580600,
        "platform-baseline-candidate-acceptance-52417854640-1",
        "sha256:ebee54d65a833d3d07cbe81fc886d718538df618a7fd66837ba4b8e616109714",
        1_847),
    candidate_handoff=_pin("52417854640", 18100707631,
        "platform-candidate-acceptance-inputs-52417854640-1",
        "sha256:6dc891c20b585493ac4feddf086e6227d0d4a1ff731e76d808dba53dfa34f7e2",
        149_652_275, 256 * 1024 * 1024),
    previous_source_sha="933a445325a9aee8c58a83b6f0ecfeb45d3890ee",
    previous_release_slug="gha-52374502110-1-933a445325a9", previous_run_id="52374502110",
    previous_release_artifact=_pin("52374502110", 18082777862,
        "platform-release-artifact-52374502110-1",
        "sha256:f859d4ed3d11aa2132b28bb57b86a49e8c73540773b310381a20847f302ce745",
        74_778_959, MAX_RELEASE_ARTIFACT_BYTES),
    incident_host_tools_sha=RA8B_HOST_TOOLS_SHA, verifier_host_tools_sha=RA8B_HOST_TOOLS_SHA,
    proof_kind="platform-incident-active-baseline-ra8b-input",
    proof_member="ra8b-baseline-input.json",
    proof_artifact_prefix="platform-incident-active-baseline-ra8b-",
    proof_steps=("Verify exact active a8b baseline on the live host",
                 "Create exact a8b predecessor baseline proof",
                 "Publish exact a8b predecessor baseline proof"),
    sealer_auth_step="Authenticate exact c7 predecessor baseline proof",
    sealer_auth_conclusion="skipped",
    incident_keys=F39_INCIDENT_KEYS,
)

# These checksums bind the original attempts, including every job identity
# and ordered step outcome. The fresh verifier must reproduce the receipt hashes.
RA8B_JOB_DIGESTS = MappingProxyType({
    "security": "49860d7b4683d846720439b39c3e61029f0289e2d7792de7ca2eade7dd27e698",
    "auto": "03d879bef031313642241c430cd4e190ad934f3cf7ceb0c3e2b2e9b1e3290343",
    "backup": "4e31d55698e95c4dd309d539832a7b82bbb79ae837fa0c2e6b7b27c60311c507",
    "deploy": "19c30469f2bc80d9a7a6a3bd863fbdd991d2eaf7703fcb737d03726be3f30f0e",
})
RA8B_HOST_DIGESTS = MappingProxyType({
    "release_json_sha256": "e1ad0ffe8933c941582f7542ec851668d479160e1bfb126754b005382fadc312",
    "archive_sha256": "aac616a69638cef3d735d17e24a12ec0f3aa894b286692d307cbf39a88fc67ee",
    "baseline_release_json_sha256": "c7c13ee0ac0feb04fa76789d1118c52f78ede1910057ebff1cea80b05a0fe5aa",
    "candidate_unit_config_sha256": "a02c80eb06d6d7220150d3b037a92246a8370196f588839160aaaa071b1134b5",
    "candidate_receipt_sha256": "82cad9e442bb999ca20d1a6df7ae9286d2ab9daf37a0c4b2e17e310945169e68",
    "baseline_receipt_sha256": "0e5075b71d87be2b3d5d2b90b226666550eab0131bfb686a20e32800b084f40a",
    "baseline_compatibility_receipt_sha256": "3e54ef6fd6cb35cd24df15ecb5a0d8d27220bfe8de35b17f7511c1e0ec976df3",
    "host_proof_sha256": "5f358695fb4d8101405a6d307dc2a1b00fe70137667ed671209b65ae17b39a7c",
    "opened_receipt_sha256": "58bdaeb86a0b8d2b21e376110f76e243bba2d22aba47b793f94115ba0549dc52",
})
# The canonical output includes the recovered operation ID and no timestamps.
RA8B_HOST_OUTPUT_SHA256 = "70162453047b78a9a97d58ea47183d02953efb5d4e72a6224815cacd973c8608"

R2A9_HOST_TOOLS_SHA = "06f091310f276bcd1cea6a430a3bfad72b49ad74"
R2A9_PROFILE = FrozenIncidentProfile(
    name="r2a9", source_sha="2a9e17dd6d5cb24e3deec6b252908b00443d576f",
    deploy_run_id="52730588491", deploy_attempt="1",
    release_slug="gha-52730588491-1-2a9e17dd6d5c",
    failed_job_id=163207624151, failed_job_name="Deploy production",
    failed_step="Run production preflight or deployment", failed_step_number=26,
    security_run_id="52728920801", security_attempt="1",
    security_route=_pin("52728920801", 18230669264,
        "platform-ci-route-52728920801-1",
        "sha256:54b93bdc8d86ea077a5dd9ab15670026b3c41d2668001a4be9e3aa29450a632c",
        602),
    security_runtime=_pin("52728920801", 18232380150,
        "platform-release-runtime-proof-52728920801-1",
        "sha256:72ccb63cda2e3e40f41901629ec4554af4ae76491887d5a77625c5986122029a",
        2_392),
    security_job_count=26, autodeploy_run_id="52730158911", autodeploy_attempt="1",
    backup_run_id="52730250406", backup_attempt="1", backup_job_id=163197677039,
    backup_artifact=_pin("52730250406", 18232472786,
        "platform-backup-success-52730250406-1",
        "sha256:7583a2a6c2b2c1bfdfa8f0bc1e0f1d270a8a3e45623f809a16f2b5dc1e686d56",
        986),
    deploy_input=_pin("52730588491", 18232677238,
        "platform-production-deploy-input-52730588491-1",
        "sha256:25f8eb8a83c3b6c30ca177d0473ecc055d95e20cb7c31ebedd841aecc2bbd12f",
        419),
    host_handoff=_pin("52730588491", 18233260362,
        "platform-host-tools-handoff-52730588491-1",
        "sha256:ec18f6a13bb2092e6f552022bfbf567b187c87c9198ab1a723d9b5fd9e8d1eeb",
        746),
    host_handoff_producer_job_id="163198995789", host_verifier_job_id="163199142247",
    host_bundle=_pin("52730588491", 18232146854,
        "platform-host-tools-bundle-52730588491-1",
        "sha256:95297e76d2322ce8f648611f0f9f59147b3f05daeb355db9124809675970eb3c",
        515_616, 8 * 1024 * 1024),
    release_artifact=_pin("52730588491", 18231683674,
        "platform-release-artifact-52730588491-1",
        "sha256:cb79bb49f58073a46c5e164471c3fd261655bb73fed3dd6489fb7c3d60db099d",
        76_430_368, MAX_RELEASE_ARTIFACT_BYTES),
    target_acceptance=_pin("52730588491", 18233375192,
        "platform-candidate-acceptance-52730588491-1",
        "sha256:b1342e937a1883ec2f468c92e7c8904586cbc37221a28e028e5291c5cdc2fc98",
        1_021),
    baseline_acceptance=_pin("52730588491", 18234016147,
        "platform-baseline-candidate-acceptance-52730588491-1",
        "sha256:5433af2b9b5f7fe5ee68dc344a2de689f8b5a3c6b528f0006fd90344e52cf0d5",
        2_775),
    candidate_handoff=_pin("52730588491", 18232491377,
        "platform-candidate-acceptance-inputs-52730588491-1",
        "sha256:22084b40409258754e407922608344b7de7d63fb2eebd245d71b49560ee5b692",
        152_925_434, 256 * 1024 * 1024),
    previous_source_sha="f8eedbd95c4807eda83e13f25cec26b3b0b6754b",
    previous_release_slug="gha-52642119062-1-f8eedbd95c48", previous_run_id="52642119062",
    previous_release_artifact=_pin("52642119062", 18194928136,
        "platform-release-artifact-52642119062-1",
        "sha256:62c2c39cb550abd6829f0e23a2643220c587f5701f67c01e49da4d46209edad4",
        76_429_848, MAX_RELEASE_ARTIFACT_BYTES),
    incident_host_tools_sha=R2A9_HOST_TOOLS_SHA, verifier_host_tools_sha=R2A9_HOST_TOOLS_SHA,
    proof_kind="platform-incident-active-baseline-r2a9-input",
    proof_member="r2a9-baseline-input.json",
    proof_artifact_prefix="platform-incident-active-baseline-r2a9-",
    proof_steps=("Verify exact active 2a9 baseline on the live host",
                 "Create exact 2a9 predecessor baseline proof",
                 "Publish exact 2a9 predecessor baseline proof"),
    sealer_auth_step="Authenticate exact a8b predecessor baseline proof",
    sealer_auth_conclusion="skipped",
    incident_keys=F39_INCIDENT_KEYS,
)

# These checksums bind the original attempts, including every job identity
# and ordered step outcome. The fresh verifier must reproduce the receipt hashes.
R2A9_JOB_DIGESTS = MappingProxyType({
    "security": "51fabfae1267c0328e90ae954af26941e5a717c34ec601d8435f5364bdb0319a",
    "auto": "c0d9c4ae2a1d3c6f360c63ce4b70f238389520bca4b7b3f066552bfd2c655591",
    "backup": "289e177e01bbc9f3bb0b9d8b0e1c5c3bfeec5a19c3b2c117a961b383da059112",
    "deploy": "5f1eb1d8cfab6efc4bb13a0aad651179ccb38f91cad628dda3e0a603ee7c5454",
})
R2A9_HOST_DIGESTS = MappingProxyType({
    "release_json_sha256": "92727d53304161fb682829682f3e26e391e15f4b70828a9370d7d220c9556bfb",
    "archive_sha256": "bf202d990052f8ebb1978504fb67f26ffcc08d83a3534dc3a3c555f55f0c0469",
    "baseline_release_json_sha256": "f9378d53c60bf8024e0946597d2224932d16f62360a1da14145a06ce05bf7a61",
    "candidate_unit_config_sha256": "a02c80eb06d6d7220150d3b037a92246a8370196f588839160aaaa071b1134b5",
    "candidate_receipt_sha256": "a236b27448fa452c438cca35f69ac69aef5e896f1b82f7330f501f7d8dcfdf18",
    "baseline_receipt_sha256": "61eaf266801b18a68f35e93dfc29706ea8ad078dca4634598f3118b0b6bb137d",
    "baseline_compatibility_receipt_sha256": "d2f1d85889d38cf0e4316956081fadfd7538a6b95a185473331eb15fe7740b2e",
    "host_proof_sha256": "66b15976ec13a2ebc5a7e697562500c99fb9525f219cc2fcba6162e4cd37891b",
    "opened_receipt_sha256": "85b68ae008d00c044b060aed24c62d2373e2d1d338ab1368f94a7eeb708041cb",
})
R2A9_HOST_OUTPUT_SHA256 = "267536a79fc79989a82bcc02d7703081115c831c174b61f575205c85ede9917a"
R2A9_RELEASE_TIMING = _pin(
    "52730588491", 18232864061, "platform-release-timing-52730588491-1",
    "sha256:0ea34a3728356d1717064e3e05cad51fbfd5ee52d6b4fe91c79ebca9544eca04", 935,
)

R893_HOST_TOOLS_SHA = "06f091310f276bcd1cea6a430a3bfad72b49ad74"
R893_PROFILE = FrozenIncidentProfile(
    name="r893", source_sha="893d65cb1f03e6910fecfe8bf4f4a5d5349da545",
    deploy_run_id="53134487318", deploy_attempt="1",
    release_slug="gha-53134487318-1-893d65cb1f03",
    failed_job_id=164540286990, failed_job_name="Deploy production",
    failed_step="Run production preflight or deployment", failed_step_number=26,
    security_run_id="53133496583", security_attempt="1",
    security_route=_pin("53133496583", 18399555985,
        "platform-ci-route-53133496583-1",
        "sha256:ecba9961a74bd00192c72f09865b6f26a474f1ad49d977cdd8992f2a06721fed",
        600),
    security_runtime=_pin("53133496583", 18399485922,
        "platform-release-runtime-proof-53133496583-1",
        "sha256:7940918db9046bd40124fea035f548d7abb1b9837324aff64c37aa679c4f0a1b",
        2_394),
    security_job_count=26, autodeploy_run_id="53134283959", autodeploy_attempt="1",
    backup_run_id="53134320830", backup_attempt="1", backup_job_id=164537662886,
    backup_artifact=_pin("53134320830", 18399223174,
        "platform-backup-success-53134320830-1",
        "sha256:9380bdf5b5afc428c76eec6dfa0652d6e556a475cbdca76ccd16ed61a2d6d277",
        986),
    deploy_input=_pin("53134487318", 18398788408,
        "platform-production-deploy-input-53134487318-1",
        "sha256:216f4eab399fc29ca804c9b3c746362617d08845d433d14aca5b2e4e0c383320",
        419),
    host_handoff=_pin("53134487318", 18398239889,
        "platform-host-tools-handoff-53134487318-1",
        "sha256:9dd0f021219ce1202798ce4c08c93bee73db153431ae9e4658a6eecfd3cdf13b",
        745),
    host_handoff_producer_job_id="164538305287", host_verifier_job_id="164538371429",
    host_bundle=_pin("53134487318", 18399307267,
        "platform-host-tools-bundle-53134487318-1",
        "sha256:0b89debe3f7e734917140b834ca5d8d0827789cd1c67de6a299853652cd00949",
        515_616, 8 * 1024 * 1024),
    release_artifact=_pin("53134487318", 18399521966,
        "platform-release-artifact-53134487318-1",
        "sha256:3026e0b075ab937403a9aef291c8f21849e2793563aaabbc9bc37fcfba6b0a6f",
        79_575_072, MAX_RELEASE_ARTIFACT_BYTES),
    target_acceptance=_pin("53134487318", 18400330417,
        "platform-candidate-acceptance-53134487318-1",
        "sha256:c61a4c13c71f8bc75ba1fc208c24164220f4069174c823d541fa4c714da4f39e",
        1_024),
    baseline_acceptance=_pin("53134487318", 18399763645,
        "platform-baseline-candidate-acceptance-53134487318-1",
        "sha256:d5cf53e89034a1196c5091a967e0e7a01e024e924d69e5b782be2a2341cc4887",
        1_852),
    candidate_handoff=_pin("53134487318", 18400141238,
        "platform-candidate-acceptance-inputs-53134487318-1",
        "sha256:de163c395eb22df7e4740878d8658731830b7d08a6902352033af96cb358fd3e",
        159_191_445, 256 * 1024 * 1024),
    previous_source_sha="6fe4d7017c3ee019a6d7b07c6d968cf1f10f5f9f",
    previous_release_slug="gha-53058530331-1-6fe4d7017c3e", previous_run_id="53058530331",
    previous_release_artifact=_pin("53058530331", 18367424558,
        "platform-release-artifact-53058530331-1",
        "sha256:a5f2595445711be62b8e320c626e3e6b9c67f82a612814d55658aab119de26d3",
        79_566_491, MAX_RELEASE_ARTIFACT_BYTES),
    incident_host_tools_sha=R893_HOST_TOOLS_SHA, verifier_host_tools_sha=R893_HOST_TOOLS_SHA,
    proof_kind="platform-incident-active-baseline-r893-input",
    proof_member="r893-baseline-input.json",
    proof_artifact_prefix="platform-incident-active-baseline-r893-",
    proof_steps=("Verify exact active 893 baseline on the live host",
                 "Create exact 893 predecessor baseline proof",
                 "Publish exact 893 predecessor baseline proof"),
    sealer_auth_step="Authenticate exact 2a9 predecessor baseline proof",
    sealer_auth_conclusion="skipped",
    incident_keys=F39_INCIDENT_KEYS,
)
R893_JOB_DIGESTS = MappingProxyType({
    "security": "323753e790df96a8cdd2ce4187d8118d729987d4dd32f185f8cbb45c02022894",
    "auto": "b3b388650d73d838a0f3e315c031f64924e0f887d805a8546a2d766cc9bd53fb",
    "backup": "77cc57eabfff4493f3f7da9ef8f933e0703b92fe494a94698f8caee54f260d27",
    "deploy": "3674bebbe3e8ca23c170fa84f83f754ae335f339d53a3fe3b02f211694ed9d63",
})
R893_HOST_DIGESTS = MappingProxyType({
    "release_json_sha256": "64b5afe00955332c00cea1da82b1820d1f13d2bc6d044a42cc9fa7c7140382df",
    "archive_sha256": "df778cd8e96f786a2a265b851dad4980160905cc277d10f28a239af9dcb5d3bb",
    "baseline_release_json_sha256": "83c3f9a772a6640412953cc1f9fc82869b31d24cf553bc2138f959ead9ae588d",
    "candidate_unit_config_sha256": "a02c80eb06d6d7220150d3b037a92246a8370196f588839160aaaa071b1134b5",
    "candidate_receipt_sha256": "8845d088a41141b596745576a4aadb5f6bc8b661db3abb65cbd322c8192d3034",
    "baseline_receipt_sha256": "dea5b1e42e08d26019ff1b01bbf6cf927733864f8c43f201ec0ab9c8f94ded37",
    "baseline_compatibility_receipt_sha256": "8712f4459698e78cdb7e3fbb3c74ddf298657179056444428ff68aa99d7dec19",
    "host_proof_sha256": "386e9505ab19333d4addec2f45bb054506063650c209b038eff295e9169ed11a",
    "opened_receipt_sha256": "2fa4445b4ceb4d1b3875c72b08b1f34ac4bbf73fc7f3578e687fba2e527fbd06",
})
R893_HOST_OUTPUT_SHA256 = "0f5616f20e170e4ce313bc52eb06ee2bfdf808b3281ea9e4705ebb21cafe1c64"
R893_RELEASE_TIMING = _pin(
    "53134487318", 18399038808, "platform-release-timing-53134487318-1",
    "sha256:41164ff45fd277bd14f477bfdcde1fbd5d0e371dace225b9306c250a7fa93dbe", 895,
)

_RECOVERED_JOB_DIGESTS = MappingProxyType({
    RC7_PROFILE: RC7_JOB_DIGESTS, RA8B_PROFILE: RA8B_JOB_DIGESTS, R2A9_PROFILE: R2A9_JOB_DIGESTS,
    R893_PROFILE: R893_JOB_DIGESTS,
})
_RECOVERED_HOST_DIGESTS = MappingProxyType({
    RC7_PROFILE: RC7_HOST_DIGESTS, RA8B_PROFILE: RA8B_HOST_DIGESTS, R2A9_PROFILE: R2A9_HOST_DIGESTS,
    R893_PROFILE: R893_HOST_DIGESTS,
})

FROZEN_PROFILES = MappingProxyType({
    "f39": F39_PROFILE, "e61": E61_PROFILE, "r4ed": R4ED_PROFILE, "rc7": RC7_PROFILE,
    "ra8b": RA8B_PROFILE,
    "r2a9": R2A9_PROFILE,
    "r893": R893_PROFILE,
})


def _profile_for_command(command: str) -> FrozenIncidentProfile | None:
    if command in {"create-f39-proof", "verify-f39-proof-artifact"}:
        return FROZEN_PROFILES["f39"]
    if command in {"create-e61-proof", "verify-e61-proof-artifact"}:
        return FROZEN_PROFILES["e61"]
    if command in {"create-rc7-proof", "verify-rc7-proof-artifact"}:
        return FROZEN_PROFILES["rc7"]
    if command in {"create-ra8b-proof", "verify-ra8b-proof-artifact"}:
        return FROZEN_PROFILES["ra8b"]
    if command in {"create-r2a9-proof", "verify-r2a9-proof-artifact"}:
        return FROZEN_PROFILES["r2a9"]
    if command in {"create-r893-proof", "verify-r893-proof-artifact"}:
        return FROZEN_PROFILES["r893"]
    if command in {"create-r4ed-proof", "verify-r4ed-proof-artifact"}:
        return FROZEN_PROFILES["r4ed"]
    return None

HOST_PROOF_KEYS = frozenset({
    "schema", "status", "source_sha", "release_slug", "release_json_sha256",
    "archive_sha256", "candidate_receipt_sha256", "candidate_unit_config_sha256",
    "baseline_source_sha", "baseline_release_slug", "baseline_release_json_sha256",
    "baseline_receipt_sha256", "baseline_compatibility_receipt_sha256",
    "workflow_run_id", "workflow_run_attempt", "classifier_run_id",
    "classifier_run_attempt", "operation_id", "opened_receipt_sha256",
    "host_proof_sha256", "transaction_pending", "systemd_runtime_policy_validated",
    "http_health_validated", "write_performed", "workflow_conclusion_attested",
})

_ID_RE = re.compile(r"[1-9][0-9]{0,19}\Z")
_ATTEMPT_RE = re.compile(r"[1-9][0-9]{0,5}\Z")
_SHA_RE = re.compile(r"[0-9a-f]{40}\Z")
_HEX_RE = re.compile(r"[0-9a-f]{64}\Z")


class IncidentBaselineError(ValueError):
    """The exact incident attribution is absent, stale, or malformed."""


def _api_sha256_digest(value: object) -> str:
    """Normalize the two closed GitHub artifact-digest presentations."""

    if not isinstance(value, str):
        raise IncidentBaselineError("artifact_digest_invalid")
    raw = value.removeprefix("sha256:")
    if _HEX_RE.fullmatch(raw) is None or value not in {raw, f"sha256:{raw}"}:
        raise IncidentBaselineError("artifact_digest_invalid")
    return f"sha256:{raw}"


def _unique_object(pairs: list[tuple[str, Any]]) -> dict[str, Any]:
    result: dict[str, Any] = {}
    for key, value in pairs:
        if key in result:
            raise IncidentBaselineError("duplicate_json_key")
        result[key] = value
    return result


def _canonical(value: Any) -> bytes:
    text = json.dumps(value, ensure_ascii=True, allow_nan=False, sort_keys=True, separators=(",", ":"))
    return (text + "\n").encode("ascii")


def _read_closed_json(path: Path, *, max_bytes: int) -> tuple[dict[str, Any], bytes]:
    try:
        info = path.lstat()
        if (not stat.S_ISREG(info.st_mode) or path.is_symlink() or info.st_uid != os.getuid()
                or info.st_nlink != 1 or stat.S_IMODE(info.st_mode) & 0o077
                or not 1 <= info.st_size <= max_bytes):
            raise IncidentBaselineError("input_file_identity_invalid")
        descriptor = os.open(path, os.O_RDONLY | os.O_NOFOLLOW | os.O_CLOEXEC)
        try:
            opened = os.fstat(descriptor)
            if (opened.st_dev, opened.st_ino, opened.st_size) != (info.st_dev, info.st_ino, info.st_size):
                raise IncidentBaselineError("input_file_changed")
            with os.fdopen(descriptor, "rb", closefd=False) as stream:
                raw = stream.read(max_bytes + 1)
            after = os.fstat(descriptor)
        finally:
            os.close(descriptor)
        if (len(raw) != info.st_size or len(raw) > max_bytes
                or (after.st_dev, after.st_ino, after.st_size, after.st_mtime_ns, after.st_ctime_ns)
                != (opened.st_dev, opened.st_ino, opened.st_size, opened.st_mtime_ns, opened.st_ctime_ns)):
            raise IncidentBaselineError("input_file_changed")
        value = json.loads(raw.decode("ascii"), object_pairs_hook=_unique_object)
    except IncidentBaselineError:
        raise
    except (OSError, UnicodeError, json.JSONDecodeError, TypeError, ValueError):
        raise IncidentBaselineError("input_json_invalid") from None
    if not isinstance(value, dict):
        raise IncidentBaselineError("input_json_invalid")
    return value, raw


def validate_host_readonly_proof(value: object, *, host_tools_sha: str) -> dict[str, Any]:
    if not isinstance(value, dict) or set(value) != HOST_PROOF_KEYS:
        raise IncidentBaselineError("host_proof_schema_invalid")
    fixed = {
        "status": "opened_release_verified", "source_sha": INCIDENT_SOURCE_SHA,
        "release_slug": INCIDENT_RELEASE_SLUG, "workflow_run_id": INCIDENT_DEPLOY_RUN_ID,
        "workflow_run_attempt": INCIDENT_DEPLOY_ATTEMPT, "classifier_run_id": SECURITY_RUN_ID,
        "classifier_run_attempt": SECURITY_RUN_ATTEMPT,
    }
    if type(value.get("schema")) is not int or value["schema"] != 1:
        raise IncidentBaselineError("host_proof_schema_invalid")
    if any(value.get(key) != expected for key, expected in fixed.items()):
        raise IncidentBaselineError("host_proof_binding_invalid")
    for field in ("transaction_pending", "write_performed", "workflow_conclusion_attested"):
        if type(value.get(field)) is not bool or value[field] is not False:
            raise IncidentBaselineError("host_proof_mutation_or_pending")
    for field in ("systemd_runtime_policy_validated", "http_health_validated"):
        if type(value.get(field)) is not bool or value[field] is not True:
            raise IncidentBaselineError("host_proof_health_invalid")
    for field in ("release_json_sha256", "archive_sha256", "candidate_receipt_sha256",
                  "candidate_unit_config_sha256", "baseline_release_json_sha256",
                  "baseline_receipt_sha256", "baseline_compatibility_receipt_sha256",
                  "opened_receipt_sha256", "host_proof_sha256"):
        if not isinstance(value.get(field), str) or _HEX_RE.fullmatch(value[field]) is None:
            raise IncidentBaselineError("host_proof_digest_invalid")
    baseline_sha = value.get("baseline_source_sha")
    baseline_slug = value.get("baseline_release_slug")
    if (_SHA_RE.fullmatch(baseline_sha) is None or not isinstance(baseline_slug, str)
            or re.fullmatch(r"gha-[1-9][0-9]{0,19}-[1-9][0-9]{0,5}-[0-9a-f]{12}", baseline_slug) is None
            or not baseline_slug.endswith(f"-{baseline_sha[:12]}")):
        raise IncidentBaselineError("host_proof_previous_identity_invalid")
    if (not isinstance(value.get("operation_id"), str)
            or not re.fullmatch(r"[A-Za-z0-9._-]{1,128}", value["operation_id"])):
        raise IncidentBaselineError("host_proof_operation_invalid")
    if host_tools_sha != HOST_TOOLS_SHA:
        raise IncidentBaselineError("host_tools_generation_invalid")
    return dict(value)


def validate_active_baseline(value: object, host: Mapping[str, Any]) -> None:
    keys = {"schema", "source_sha", "release_slug", "release_json_sha256",
            "current_link_dev", "current_link_ino", "release_dev", "release_ino", "pending_operation"}
    if (not isinstance(value, dict) or set(value) != keys
            or type(value.get("schema")) is not int or value.get("schema") != 1
            or value.get("source_sha") != INCIDENT_SOURCE_SHA
            or value.get("release_slug") != INCIDENT_RELEASE_SLUG
            or value.get("release_json_sha256") != host.get("release_json_sha256")
            or type(value.get("pending_operation")) is not bool or value["pending_operation"]
            or any(type(value.get(key)) is not int or value[key] < 0 for key in ("current_link_dev", "release_dev"))
            or any(type(value.get(key)) is not int or value[key] <= 0 for key in ("current_link_ino", "release_ino"))):
        raise IncidentBaselineError("active_baseline_identity_invalid")


def validate_frozen_host_readonly_proof(
    value: object, *, host_tools_sha: str, profile: FrozenIncidentProfile,
) -> dict[str, Any]:
    """Validate an exact fresh host proof for one fixed incident profile."""

    prefix = profile.name
    if not isinstance(value, dict) or set(value) != HOST_PROOF_KEYS:
        raise IncidentBaselineError(f"{prefix}_host_proof_schema_invalid")
    fixed = {
        "status": "opened_release_verified", "source_sha": profile.source_sha,
        "release_slug": profile.release_slug, "workflow_run_id": profile.deploy_run_id,
        "workflow_run_attempt": profile.deploy_attempt,
        "classifier_run_id": profile.security_run_id,
        "classifier_run_attempt": profile.security_attempt,
        "baseline_source_sha": profile.previous_source_sha,
        "baseline_release_slug": profile.previous_release_slug,
    }
    if profile in _RECOVERED_HOST_DIGESTS:
        fixed.update(_RECOVERED_HOST_DIGESTS[profile])
    if type(value.get("schema")) is not int or value["schema"] != 1:
        raise IncidentBaselineError(f"{prefix}_host_proof_schema_invalid")
    if any(value.get(key) != expected for key, expected in fixed.items()):
        raise IncidentBaselineError(f"{prefix}_host_proof_binding_invalid")
    for field in ("transaction_pending", "write_performed", "workflow_conclusion_attested"):
        if type(value.get(field)) is not bool or value[field] is not False:
            raise IncidentBaselineError(f"{prefix}_host_proof_mutation_or_pending")
    for field in ("systemd_runtime_policy_validated", "http_health_validated"):
        if type(value.get(field)) is not bool or value[field] is not True:
            raise IncidentBaselineError(f"{prefix}_host_proof_health_invalid")
    for field in ("release_json_sha256", "archive_sha256", "candidate_receipt_sha256",
                  "candidate_unit_config_sha256", "baseline_release_json_sha256",
                  "baseline_receipt_sha256", "baseline_compatibility_receipt_sha256",
                  "opened_receipt_sha256", "host_proof_sha256"):
        if not isinstance(value.get(field), str) or _HEX_RE.fullmatch(value[field]) is None:
            raise IncidentBaselineError(f"{prefix}_host_proof_digest_invalid")
    if (not isinstance(value.get("operation_id"), str)
            or re.fullmatch(r"[A-Za-z0-9._-]{1,128}", value["operation_id"]) is None):
        raise IncidentBaselineError(f"{prefix}_host_proof_operation_invalid")
    if (_SHA_RE.fullmatch(profile.verifier_host_tools_sha) is None
            or host_tools_sha != profile.verifier_host_tools_sha):
        raise IncidentBaselineError("host_tools_generation_invalid")
    if profile is RA8B_PROFILE and hashlib.sha256(_canonical(value)).hexdigest() != RA8B_HOST_OUTPUT_SHA256:
        raise IncidentBaselineError("ra8b_host_output_invalid")
    if profile is R2A9_PROFILE and hashlib.sha256(_canonical(value)).hexdigest() != R2A9_HOST_OUTPUT_SHA256:
        raise IncidentBaselineError("r2a9_host_output_invalid")
    if profile is R893_PROFILE and hashlib.sha256(_canonical(value)).hexdigest() != R893_HOST_OUTPUT_SHA256:
        raise IncidentBaselineError("r893_host_output_invalid")
    return dict(value)


def validate_f39_host_readonly_proof(value: object, *, host_tools_sha: str) -> dict[str, Any]:
    return validate_frozen_host_readonly_proof(
        value, host_tools_sha=host_tools_sha, profile=F39_PROFILE,
    )


def validate_frozen_active_baseline(
    value: object, host: Mapping[str, Any], *, profile: FrozenIncidentProfile,
) -> None:
    keys = {"schema", "source_sha", "release_slug", "release_json_sha256",
            "current_link_dev", "current_link_ino", "release_dev", "release_ino", "pending_operation"}
    if (not isinstance(value, dict) or set(value) != keys
            or type(value.get("schema")) is not int or value.get("schema") != 1
            or value.get("source_sha") != profile.source_sha
            or value.get("release_slug") != profile.release_slug
            or value.get("release_json_sha256") != host.get("release_json_sha256")
            or type(value.get("pending_operation")) is not bool or value["pending_operation"]
            or any(type(value.get(key)) is not int or value[key] < 0 for key in ("current_link_dev", "release_dev"))
            or any(type(value.get(key)) is not int or value[key] <= 0 for key in ("current_link_ino", "release_ino"))):
        raise IncidentBaselineError(f"{profile.name}_active_baseline_identity_invalid")


def validate_f39_active_baseline(value: object, host: Mapping[str, Any]) -> None:
    validate_frozen_active_baseline(value, host, profile=F39_PROFILE)


def validate_consumer_binding(args: argparse.Namespace, env: Mapping[str, str]) -> dict[str, str]:
    values = {
        "target_sha": args.consumer_target_sha, "deploy_run_id": args.consumer_run_id,
        "deploy_run_attempt": args.consumer_run_attempt,
        "security_run_id": args.consumer_security_run_id,
        "security_run_attempt": args.consumer_security_run_attempt,
        "autodeploy_run_id": args.consumer_autodeploy_run_id,
        "autodeploy_run_attempt": args.consumer_autodeploy_run_attempt,
    }
    if (_SHA_RE.fullmatch(values["target_sha"]) is None or values["target_sha"] != env.get("GITHUB_SHA")
            or values["target_sha"] != env.get("TARGET_SHA")
            or values["deploy_run_id"] != env.get("GITHUB_RUN_ID")
            or values["deploy_run_attempt"] != env.get("GITHUB_RUN_ATTEMPT")
            or values["security_run_id"] != env.get("SECURITY_RUN_ID")
            or values["security_run_attempt"] != env.get("SECURITY_RUN_ATTEMPT")
            or values["autodeploy_run_id"] != env.get("AUTODEPLOY_RUN_ID")
            or values["autodeploy_run_attempt"] != env.get("AUTODEPLOY_RUN_ATTEMPT")):
        raise IncidentBaselineError("consumer_binding_invalid")
    for key in ("deploy_run_id", "security_run_id", "autodeploy_run_id"):
        if _ID_RE.fullmatch(values[key]) is None:
            raise IncidentBaselineError("consumer_binding_invalid")
    for key in ("deploy_run_attempt", "security_run_attempt", "autodeploy_run_attempt"):
        if _ATTEMPT_RE.fullmatch(values[key]) is None:
            raise IncidentBaselineError("consumer_binding_invalid")
    if (env.get("GITHUB_REPOSITORY") != REPOSITORY or env.get("GITHUB_REF") != "refs/heads/dev"
            or env.get("WORKFLOW_MODE") != "deploy"):
        raise IncidentBaselineError("consumer_context_invalid")
    return values


def validate_f39_consumer_binding(args: argparse.Namespace, env: Mapping[str, str]) -> dict[str, str]:
    # The incident source remains fixed at f39, while the proof is consumed by
    # the exact current reviewed dev deploy attempt. Bind the consumer to its
    # own SHA/run tuple without requiring that new source to equal the incident.
    return validate_consumer_binding(args, env)


def build_proof(consumer: Mapping[str, str], incident: Mapping[str, str]) -> dict[str, Any]:
    if set(consumer) != CONSUMER_KEYS or set(incident) != INCIDENT_KEYS:
        raise IncidentBaselineError("proof_fields_invalid")
    return {"schema": 1, "kind": PROOF_KIND, "purpose": PROOF_PURPOSE,
            "consumer": dict(consumer), "incident": dict(incident)}


def build_frozen_proof(
    consumer: Mapping[str, str], incident: Mapping[str, str], *, profile: FrozenIncidentProfile,
) -> dict[str, Any]:
    if set(consumer) != CONSUMER_KEYS or set(incident) != profile.incident_keys:
        raise IncidentBaselineError(f"{profile.name}_proof_fields_invalid")
    return {"schema": 1, "kind": profile.proof_kind, "purpose": PROOF_PURPOSE,
            "consumer": dict(consumer), "incident": dict(incident)}


def build_f39_proof(consumer: Mapping[str, str], incident: Mapping[str, str]) -> dict[str, Any]:
    return build_frozen_proof(consumer, incident, profile=F39_PROFILE)


def validate_proof(value: object, consumer: Mapping[str, str]) -> dict[str, Any]:
    if (not isinstance(value, dict) or set(value) != PROOF_KEYS
            or type(value.get("schema")) is not int or value.get("schema") != 1
            or value.get("kind") != PROOF_KIND or value.get("purpose") != PROOF_PURPOSE
            or value.get("consumer") != dict(consumer) or not isinstance(value.get("incident"), dict)
            or set(value["incident"]) != INCIDENT_KEYS):
        raise IncidentBaselineError("proof_binding_invalid")
    row = value["incident"]
    fixed = {
        "source_sha": INCIDENT_SOURCE_SHA, "release_slug": INCIDENT_RELEASE_SLUG,
        "deploy_run_id": INCIDENT_DEPLOY_RUN_ID, "deploy_run_attempt": INCIDENT_DEPLOY_ATTEMPT,
        "failed_job_id": str(INCIDENT_FAILED_JOB_ID), "failed_step": INCIDENT_FAILED_STEP,
        "security_run_id": SECURITY_RUN_ID, "security_run_attempt": SECURITY_RUN_ATTEMPT,
        "backup_run_id": BACKUP_RUN_ID, "backup_run_attempt": BACKUP_RUN_ATTEMPT,
        "backup_artifact_id": str(BACKUP_ARTIFACT_ID),
        "backup_artifact_digest": BACKUP_ARTIFACT_DIGEST,
        "autodeploy_run_id": AUTO_RUN_ID, "autodeploy_run_attempt": AUTO_RUN_ATTEMPT,
        "release_artifact_id": str(RELEASE_ARTIFACT_ID), "release_artifact_digest": RELEASE_ARTIFACT_DIGEST,
        "actual_receipt_artifact_id": str(ACTUAL_RECEIPT_ARTIFACT_ID),
        "actual_receipt_artifact_digest": ACTUAL_RECEIPT_ARTIFACT_DIGEST,
        "host_tools_sha": HOST_TOOLS_SHA,
        "host_tools_handoff_artifact_id": str(HOST_TOOLS_HANDOFF_ARTIFACT_ID),
        "host_tools_handoff_artifact_digest": HOST_TOOLS_HANDOFF_ARTIFACT_DIGEST,
    }
    if any(row.get(key) != expected for key, expected in fixed.items()):
        raise IncidentBaselineError("proof_incident_mismatch")
    for key in INCIDENT_KEYS:
        if not isinstance(row.get(key), str) or not row[key] or len(row[key]) > 512:
            raise IncidentBaselineError("proof_incident_value_invalid")
    for key in ("classifier_manifest_digest", "backup_receipt_sha256", "release_archive_sha256",
                "release_json_sha256", "actual_receipt_sha256", "host_readonly_output_sha256"):
        if _HEX_RE.fullmatch(row[key]) is None:
            raise IncidentBaselineError("proof_incident_digest_invalid")
    for key in ("backup_artifact_id", "host_tools_handoff_artifact_id"):
        if _ID_RE.fullmatch(row[key]) is None:
            raise IncidentBaselineError("proof_incident_id_invalid")
    return value


def validate_frozen_proof(
    value: object, consumer: Mapping[str, str], *, profile: FrozenIncidentProfile,
) -> dict[str, Any]:
    prefix = profile.name
    if (not isinstance(value, dict) or set(value) != PROOF_KEYS
            or type(value.get("schema")) is not int or value.get("schema") != 1
            or value.get("kind") != profile.proof_kind or value.get("purpose") != PROOF_PURPOSE
            or value.get("consumer") != dict(consumer) or not isinstance(value.get("incident"), dict)
            or set(value["incident"]) != profile.incident_keys):
        raise IncidentBaselineError(f"{prefix}_proof_binding_invalid")
    row = value["incident"]
    fixed = {
        "source_sha": profile.source_sha, "release_slug": profile.release_slug,
        "deploy_run_id": profile.deploy_run_id, "deploy_run_attempt": profile.deploy_attempt,
        "failed_job_id": str(profile.failed_job_id), "failed_step": profile.failed_step,
        "security_run_id": profile.security_run_id, "security_run_attempt": profile.security_attempt,
        "classifier_artifact_id": str(profile.security_route.artifact_id),
        "classifier_artifact_digest": profile.security_route.digest,
        "security_runtime_artifact_id": str(profile.security_runtime.artifact_id),
        "security_runtime_artifact_digest": profile.security_runtime.digest,
        "deploy_input_artifact_id": str(profile.deploy_input.artifact_id),
        "deploy_input_artifact_digest": profile.deploy_input.digest,
        "backup_run_id": profile.backup_run_id, "backup_run_attempt": profile.backup_attempt,
        "backup_artifact_id": str(profile.backup_artifact.artifact_id),
        "backup_artifact_digest": profile.backup_artifact.digest,
        "autodeploy_run_id": profile.autodeploy_run_id,
        "autodeploy_run_attempt": profile.autodeploy_attempt,
        "release_artifact_id": str(profile.release_artifact.artifact_id),
        "release_artifact_digest": profile.release_artifact.digest,
        "target_acceptance_artifact_id": str(profile.target_acceptance.artifact_id),
        "target_acceptance_artifact_digest": profile.target_acceptance.digest,
        "baseline_acceptance_artifact_id": str(profile.baseline_acceptance.artifact_id),
        "baseline_acceptance_artifact_digest": profile.baseline_acceptance.digest,
        "candidate_handoff_artifact_id": str(profile.candidate_handoff.artifact_id),
        "candidate_handoff_artifact_digest": profile.candidate_handoff.digest,
        "actual_deployment_receipt_absent": "true",
        "host_tools_sha": profile.incident_host_tools_sha,
        "host_tools_handoff_artifact_id": str(profile.host_handoff.artifact_id),
        "host_tools_handoff_artifact_digest": profile.host_handoff.digest,
        "host_tools_bundle_artifact_id": str(profile.host_bundle.artifact_id),
        "host_tools_bundle_artifact_digest": profile.host_bundle.digest,
        "previous_source_sha": profile.previous_source_sha,
        "previous_release_slug": profile.previous_release_slug,
        "previous_release_artifact_id": str(profile.previous_release_artifact.artifact_id),
        "previous_release_artifact_digest": profile.previous_release_artifact.digest,
    }
    if profile in _RECOVERED_HOST_DIGESTS:
        fixed.update({"release_archive_sha256" if key == "archive_sha256" else key: digest
                      for key, digest in _RECOVERED_HOST_DIGESTS[profile].items()})
    if profile is RA8B_PROFILE:
        fixed["host_readonly_output_sha256"] = RA8B_HOST_OUTPUT_SHA256
    if profile is R2A9_PROFILE:
        fixed["host_readonly_output_sha256"] = R2A9_HOST_OUTPUT_SHA256
    if profile is R893_PROFILE:
        fixed["host_readonly_output_sha256"] = R893_HOST_OUTPUT_SHA256
    if profile.nested_proof_pin is not None:
        fixed.update({
            "verifier_host_tools_sha": profile.verifier_host_tools_sha,
            "f39_baseline_proof_artifact_id": str(profile.nested_proof_pin.artifact_id),
            "f39_baseline_proof_artifact_digest": profile.nested_proof_pin.digest,
        })
    if any(row.get(key) != expected for key, expected in fixed.items()):
        raise IncidentBaselineError(f"{prefix}_proof_incident_mismatch")
    for key in profile.incident_keys:
        if not isinstance(row.get(key), str) or not row[key] or len(row[key]) > 512:
            raise IncidentBaselineError(f"{prefix}_proof_incident_value_invalid")
    for key in ("classifier_manifest_digest", "backup_receipt_sha256", "release_archive_sha256",
                "release_json_sha256", "baseline_release_json_sha256", "baseline_receipt_sha256",
                "baseline_archive_sha256", "baseline_compatibility_receipt_sha256", "candidate_receipt_sha256",
                "candidate_unit_config_sha256", "opened_receipt_sha256", "host_proof_sha256",
                "host_readonly_output_sha256"):
        if key in row and _HEX_RE.fullmatch(row[key]) is None:
            raise IncidentBaselineError(f"{prefix}_proof_incident_digest_invalid")
    if profile.nested_proof_pin is not None and _HEX_RE.fullmatch(row["f39_baseline_proof_sha256"]) is None:
        raise IncidentBaselineError(f"{prefix}_proof_incident_digest_invalid")
    for key in ("classifier_artifact_id", "security_runtime_artifact_id", "deploy_input_artifact_id",
                "backup_artifact_id", "release_artifact_id", "target_acceptance_artifact_id",
                "baseline_acceptance_artifact_id", "candidate_handoff_artifact_id",
                "host_tools_handoff_artifact_id", "host_tools_bundle_artifact_id",
                "previous_release_artifact_id"):
        if key in row and _ID_RE.fullmatch(row[key]) is None:
            raise IncidentBaselineError(f"{prefix}_proof_incident_id_invalid")
    if profile.nested_proof_pin is not None and _ID_RE.fullmatch(row["f39_baseline_proof_artifact_id"]) is None:
        raise IncidentBaselineError(f"{prefix}_proof_incident_id_invalid")
    if profile.nested_proof_pin is not None and _SHA_RE.fullmatch(row["verifier_host_tools_sha"]) is None:
        raise IncidentBaselineError(f"{prefix}_proof_verifier_generation_invalid")
    return value


def validate_f39_proof(value: object, consumer: Mapping[str, str]) -> dict[str, Any]:
    return validate_frozen_proof(value, consumer, profile=F39_PROFILE)


def _api(env: Mapping[str, str]) -> GitHubBackupProofApi:
    if env.get("GITHUB_REPOSITORY") != REPOSITORY:
        raise IncidentBaselineError("repository_invalid")
    api_url = env.get("GITHUB_API_URL", "https://api.github.com")
    token = env.get("GH_TOKEN", "")
    client = GitHubBackupProofApi(REPOSITORY, api_url, token)
    client.set_deadline(time.monotonic() + 180.0, time.monotonic)
    return client


def _workflow(api: GitHubBackupProofApi, workflow_id: int, path: str, name: str) -> dict[str, Any]:
    value = api._json(f"/actions/workflows/{workflow_id}")
    if (not isinstance(value, dict) or value.get("id") != workflow_id or value.get("path") != path
            or value.get("name") != name or value.get("state") != "active"):
        raise IncidentBaselineError("workflow_identity_invalid")
    return value


def _run(api: GitHubBackupProofApi, run_id: str) -> dict[str, Any]:
    value = api.security_run(run_id)
    if not isinstance(value, dict) or value.get("id") != int(run_id):
        raise IncidentBaselineError("run_identity_invalid")
    return value


def _jobs(api: GitHubBackupProofApi, run_id: str, attempt: str,
          source_sha: str = INCIDENT_SOURCE_SHA) -> list[dict[str, Any]]:
    rows = api.security_jobs(run_id, attempt)
    if not rows or any(not isinstance(row, dict) for row in rows):
        raise IncidentBaselineError("jobs_invalid")
    ids = [row.get("id") for row in rows]
    if any(type(value) is not int or value <= 0 for value in ids) or len(ids) != len(set(ids)):
        raise IncidentBaselineError("jobs_ambiguous")
    for row in rows:
        if (row.get("run_id") != int(run_id) or row.get("head_sha") != source_sha
                or ("run_attempt" in row and row.get("run_attempt") != int(attempt))):
            raise IncidentBaselineError("job_run_binding_invalid")
    return rows


def _assert_run(run: Mapping[str, Any], *, run_id: str, attempt: str,
                workflow_id: int, sha: str, event: str, conclusion: str) -> None:
    if (run.get("id") != int(run_id) or run.get("run_attempt") != int(attempt)
            or run.get("workflow_id") != workflow_id or run.get("head_sha") != sha
            or run.get("head_branch") != "dev" or run.get("event") != event
            or run.get("status") != "completed" or run.get("conclusion") != conclusion):
        raise IncidentBaselineError("run_provenance_invalid")


def _assert_run_repository(run: Mapping[str, Any], *, path: str) -> None:
    repository = run.get("repository")
    head_repository = run.get("head_repository")
    if (run.get("path") != path or not isinstance(repository, dict)
            or repository.get("full_name") != REPOSITORY
            or not isinstance(head_repository, dict)
            or head_repository.get("full_name") != REPOSITORY):
        raise IncidentBaselineError("run_repository_or_path_invalid")


def _artifact(api: GitHubBackupProofApi, *, run_id: str, artifact_id: int,
              name: str, digest: str, expected_size: int | None = None,
              max_size: int = MAX_SMALL_ARTIFACT_BYTES,
              source_sha: str = INCIDENT_SOURCE_SHA) -> dict[str, Any]:
    rows = api.backup_artifacts(run_id)
    matches = [row for row in rows if isinstance(row, dict) and row.get("id") == artifact_id]
    if len(matches) != 1:
        raise IncidentBaselineError("artifact_missing_or_ambiguous")
    row = matches[0]
    if (row.get("name") != name or row.get("digest") != digest
            or type(row.get("size_in_bytes")) is not int or not 1 <= row["size_in_bytes"] <= max_size
            or (expected_size is not None and row["size_in_bytes"] != expected_size)
            or row.get("expired") is not False):
        raise IncidentBaselineError("artifact_identity_invalid")
    expires = row.get("expires_at")
    if not isinstance(expires, str):
        raise IncidentBaselineError("artifact_expiry_invalid")
    try:
        expiry = datetime.fromisoformat(expires.replace("Z", "+00:00"))
    except ValueError:
        raise IncidentBaselineError("artifact_expiry_invalid") from None
    if expiry.tzinfo is None or expiry <= datetime.now(timezone.utc):
        raise IncidentBaselineError("artifact_expired")
    linked = row.get("workflow_run")
    if (not isinstance(linked, dict) or linked.get("id") != int(run_id)
            or linked.get("head_sha") != source_sha or linked.get("head_branch") != "dev"):
        raise IncidentBaselineError("artifact_run_binding_invalid")
    return row


def _artifact_bytes(api: GitHubBackupProofApi, run_id: str, row: Mapping[str, Any]) -> bytes:
    raw = api.download_artifact(run_id, int(row["id"]), MAX_SMALL_ARTIFACT_BYTES)
    actual = hashlib.sha256(raw).hexdigest()
    expected = row.get("digest")
    if not isinstance(expected, str) or expected != f"sha256:{actual}":
        raise IncidentBaselineError("artifact_bytes_digest_invalid")
    return raw


def _single_zip_member(raw: bytes, *, expected_name: str, max_member_bytes: int = 65_536) -> bytes:
    try:
        with zipfile.ZipFile(io.BytesIO(raw)) as archive:
            rows = archive.infolist()
            if len(rows) != 1:
                raise IncidentBaselineError("artifact_inventory_invalid")
            item = rows[0]
            mode = (item.external_attr >> 16) & 0xFFFF
            if (item.filename != expected_name or item.is_dir() or item.flag_bits & 0x1
                    or (mode & 0o170000) not in {0, 0o100000}
                    or item.file_size > max_member_bytes or item.compress_size > len(raw)):
                raise IncidentBaselineError("artifact_member_invalid")
            content = archive.read(item)
    except IncidentBaselineError:
        raise
    except (OSError, ValueError, zipfile.BadZipFile, RuntimeError):
        raise IncidentBaselineError("artifact_zip_invalid") from None
    if len(content) != item.file_size:
        raise IncidentBaselineError("artifact_member_size_invalid")
    return content


def _closed_zip_members(raw: bytes, *, expected_names: frozenset[str],
                        max_member_bytes: int = 65_536) -> dict[str, bytes]:
    try:
        with zipfile.ZipFile(io.BytesIO(raw)) as archive:
            rows = archive.infolist()
            names = [item.filename for item in rows]
            if len(rows) != len(expected_names) or set(names) != set(expected_names) or len(names) != len(set(names)):
                raise IncidentBaselineError("artifact_inventory_invalid")
            result: dict[str, bytes] = {}
            for item in rows:
                mode = (item.external_attr >> 16) & 0xFFFF
                if (item.is_dir() or item.flag_bits & 0x1
                        or (mode & 0o170000) not in {0, 0o100000}
                        or item.file_size > max_member_bytes or item.compress_size > len(raw)):
                    raise IncidentBaselineError("artifact_member_invalid")
                content = archive.read(item)
                if len(content) != item.file_size:
                    raise IncidentBaselineError("artifact_member_size_invalid")
                result[item.filename] = content
    except IncidentBaselineError:
        raise
    except (OSError, ValueError, zipfile.BadZipFile, RuntimeError):
        raise IncidentBaselineError("artifact_zip_invalid") from None
    return result


def _job_by_id(rows: list[dict[str, Any]], job_id: int, name: str) -> dict[str, Any]:
    found = [row for row in rows if row.get("id") == job_id]
    if len(found) != 1 or found[0].get("name") != name:
        raise IncidentBaselineError("job_identity_invalid")
    return found[0]


def _assert_step(job: Mapping[str, Any], name: str, conclusion: str) -> None:
    steps = job.get("steps")
    if not isinstance(steps, list):
        raise IncidentBaselineError("job_steps_invalid")
    found = [step for step in steps if isinstance(step, dict) and step.get("name") == name]
    if len(found) != 1 or found[0].get("status") != "completed" or found[0].get("conclusion") != conclusion:
        raise IncidentBaselineError("job_step_invalid")


_DEPLOY_JOB_OUTCOMES = {
    "Validate deployment dispatch": "success",
    "Validate exact classifier artifact before build": "success",
    "Build deterministic host-tools bundle in CI": "success",
    "Verify immutable production host capabilities": "success",
    "Authenticate active production baseline and cumulative route": "skipped",
    "Publish exact non-runtime no-op source receipt": "skipped",
    "Authenticate exact report-only failed release and active baseline": "skipped",
    "Dispatch exact-target baseline runtime proof": "skipped",
    "Validate exact-target baseline runtime proof": "skipped",
    "Build immutable release artifact in CI": "skipped",
    "Build deploy-only immutable release artifact in CI": "success",
    "Validate exact security provenance": "success",
    "Production preflight": "skipped",
    "Verify and seal exact target and baseline archives": "success",
    "Exact target artifact acceptance": "success",
    "Exact baseline journeys and migration compatibility": "success",
    "Candidate acceptance required gate": "success",
    "Deploy production": "failure",
    "Dispatch automatic post-deploy live QA": "skipped",
}
_INCIDENT_SUCCESS_JOB_IDS = {
    "Validate deployment dispatch": 155482544320,
    "Build deterministic host-tools bundle in CI": 155482668050,
    "Validate exact classifier artifact before build": 155482668129,
    "Verify immutable production host capabilities": 155482832869,
    "Build deploy-only immutable release artifact in CI": 155482946599,
    "Validate exact security provenance": 155484562200,
    "Verify and seal exact target and baseline archives": 155484683073,
    "Exact baseline journeys and migration compatibility": 155484856429,
    "Exact target artifact acceptance": 155484856489,
    "Candidate acceptance required gate": 155487018962,
}


def _validate_incident_deploy_jobs(rows: list[dict[str, Any]]) -> None:
    by_name: dict[str, dict[str, Any]] = {}
    for row in rows:
        name = row.get("name")
        if not isinstance(name, str) or name in by_name:
            raise IncidentBaselineError("deploy_jobs_ambiguous")
        by_name[name] = row
    if set(by_name) != set(_DEPLOY_JOB_OUTCOMES):
        raise IncidentBaselineError("deploy_job_inventory_invalid")
    for name, conclusion in _DEPLOY_JOB_OUTCOMES.items():
        job = by_name[name]
        if job.get("status") != "completed" or job.get("conclusion") != conclusion:
            raise IncidentBaselineError("deploy_job_outcome_invalid")
        expected_id = _INCIDENT_SUCCESS_JOB_IDS.get(name)
        if expected_id is not None and job.get("id") != expected_id:
            raise IncidentBaselineError("deploy_job_id_invalid")
        if "run_attempt" in job and job["run_attempt"] != 1:
            raise IncidentBaselineError("deploy_job_attempt_invalid")
    failed = _job_by_id(rows, INCIDENT_FAILED_JOB_ID, INCIDENT_FAILED_JOB_NAME)
    for name, result in (
        ("Run production preflight or deployment", "success"),
        ("Create exact actual-deployment mode receipt", "success"),
        ("Upload exact actual-deployment mode receipt", "success"),
        (INCIDENT_FAILED_STEP, "failure"),
        ("Mark production deployment successful", "skipped"),
        ("Mark production deployment failed", "success"),
        ("Remove production SSH material", "success"),
    ):
        _assert_step(failed, name, result)
    for step in failed.get("steps", []):
        if (not isinstance(step, dict)
                or step.get("conclusion") in {"failure", "cancelled", "timed_out", "action_required"}
                and step.get("name") != INCIDENT_FAILED_STEP):
            raise IncidentBaselineError("deploy_extra_step_failure")


def _validate_recovered_jobs(
    role: str, rows: list[dict[str, Any]], *, profile: FrozenIncidentProfile,
) -> None:
    """Compare the exact historical job set without timestamps or runner data."""
    inventory = []
    for job in rows:
        steps = job.get("steps")
        if (job.get("status") != "completed" or type(job.get("id")) is not int
                or type(job.get("run_attempt")) is not int or job["run_attempt"] != 1
                or not isinstance(steps, list)
                or any(not isinstance(step, dict) or step.get("status") != "completed" for step in steps)):
            raise IncidentBaselineError(f"{profile.name}_job_evidence_invalid")
        inventory.append([
            job["id"], job.get("name"), job.get("conclusion"),
            [[step.get("number"), step.get("name"), step.get("conclusion")] for step in steps],
        ])
    inventory.sort(key=lambda row: row[0])
    if hashlib.sha256(_canonical(inventory)).hexdigest() != _RECOVERED_JOB_DIGESTS[profile].get(role):
        raise IncidentBaselineError(f"{profile.name}_{role}_job_evidence_mismatch")


def _validate_frozen_deploy_jobs(
    rows: list[dict[str, Any]], *, profile: FrozenIncidentProfile,
) -> None:
    prefix = profile.name
    by_name: dict[str, dict[str, Any]] = {}
    for row in rows:
        name = row.get("name")
        if not isinstance(name, str) or name in by_name:
            raise IncidentBaselineError(f"{prefix}_deploy_jobs_ambiguous")
        by_name[name] = row
    outcomes = _DEPLOY_JOB_OUTCOMES
    if profile is R893_PROFILE:
        outcomes = outcomes | {"Cover production / Guard maintenance route": "success"}
    if set(by_name) != set(outcomes):
        raise IncidentBaselineError(f"{prefix}_deploy_job_inventory_invalid")
    for name, conclusion in outcomes.items():
        job = by_name[name]
        if job.get("status") != "completed" or job.get("conclusion") != conclusion:
            raise IncidentBaselineError(f"{prefix}_deploy_job_outcome_invalid")
        if (job.get("run_id") != int(profile.deploy_run_id)
                or job.get("head_sha") != profile.source_sha
                or ("run_attempt" in job and job.get("run_attempt") != int(profile.deploy_attempt))):
            raise IncidentBaselineError(f"{prefix}_deploy_job_binding_invalid")
    if profile in _RECOVERED_JOB_DIGESTS:
        _validate_recovered_jobs("deploy", rows, profile=profile)
    if profile.name == "r4ed":
        _job_by_id(rows, 157121283082, "Build deploy-only immutable release artifact in CI")
    host_builder = by_name["Build deterministic host-tools bundle in CI"]
    if host_builder.get("id") != int(profile.host_handoff_producer_job_id):
        raise IncidentBaselineError(f"{prefix}_host_builder_job_id_invalid")
    failed = _job_by_id(rows, profile.failed_job_id, profile.failed_job_name)
    host_verifier = by_name["Verify immutable production host capabilities"]
    if host_verifier.get("id") != int(profile.host_verifier_job_id):
        raise IncidentBaselineError(f"{prefix}_host_verifier_job_id_invalid")
    steps = failed.get("steps")
    if not isinstance(steps, list) or not steps or any(not isinstance(step, dict) for step in steps):
        raise IncidentBaselineError(f"{prefix}_deploy_steps_invalid")
    failed_steps = [step for step in steps if step.get("conclusion") == "failure"]
    if (len(failed_steps) != 1 or failed_steps[0].get("name") != profile.failed_step
            or failed_steps[0].get("number") != profile.failed_step_number
            or failed_steps[0].get("status") != "completed"):
        raise IncidentBaselineError(f"{prefix}_deploy_failure_step_invalid")
    for step in steps:
        if (step.get("status") != "completed"
                or step.get("conclusion") in {"cancelled", "timed_out", "action_required"}
                or (step.get("conclusion") == "failure" and step is not failed_steps[0])):
            raise IncidentBaselineError(f"{prefix}_deploy_extra_step_failure")
    for name, conclusion in (
        ("Create exact actual-deployment mode receipt", "skipped"),
        ("Upload exact actual-deployment mode receipt", "skipped"),
        ("Validate actual-deployment handoff outputs", "skipped"),
        ("Mark production deployment successful", "skipped"),
        ("Mark production deployment failed", "success"),
        ("Remove production SSH material", "success"),
    ):
        _assert_step(failed, name, conclusion)
    sealer = by_name["Verify and seal exact target and baseline archives"]
    for name in (
        "Verify and safely materialize the exact release artifact",
        "Authenticate and materialize the original active baseline artifact",
        "Seal exact target and baseline archives for parallel acceptance",
        "Upload authenticated E/P archive handoff",
        "Remove temporary candidate sealer material",
    ):
        _assert_step(sealer, name, "success")
    _assert_step(sealer, profile.sealer_auth_step, profile.sealer_auth_conclusion)
    if profile in _RECOVERED_JOB_DIGESTS:
        _assert_step(sealer, "Authenticate exact 4ed predecessor baseline proof", "skipped")
    if profile is RA8B_PROFILE:
        _assert_step(sealer, "Authenticate exact 1e61 predecessor baseline proof", "skipped")
    if profile is R893_PROFILE:
        cover = _job_by_id(rows, 164540183087, "Cover production / Guard maintenance route")
        _assert_step(cover, "Apply exact maintenance policy", "success")
        _assert_step(sealer, "Authenticate exact a8b predecessor baseline proof", "skipped")
    if profile in (R2A9_PROFILE, R893_PROFILE):
        _assert_step(sealer, "Authenticate exact c7 predecessor baseline proof", "skipped")
        _assert_step(sealer, "Authenticate exact 1e61 predecessor baseline proof", "skipped")
        _assert_step(failed, "Upload opened-release reconciliation evidence", "skipped")
    target_acceptance = by_name["Exact target artifact acceptance"]
    for name in (
        "Authenticate sealed inputs independently for target acceptance",
        "Run full journeys against the immutable candidate artifact",
        "Publish exact candidate acceptance receipt",
        "Remove candidate test state and private session material",
    ):
        _assert_step(target_acceptance, name, "success")
    baseline_acceptance = by_name["Exact baseline journeys and migration compatibility"]
    for name in (
        "Authenticate sealed inputs independently for baseline acceptance",
        "Revalidate original GitHub release artifact identities",
        "Run the full journey suite against the exact active baseline E artifact",
        "Prove exact E and P single-head Alembic inventory compatibility",
        "Publish baseline journey and compatibility receipts together",
        "Remove baseline acceptance data",
    ):
        _assert_step(baseline_acceptance, name, "success")
    _assert_step(by_name["Candidate acceptance required gate"],
                 "Confirm both required acceptance jobs passed", "success")


def _validate_f39_deploy_jobs(rows: list[dict[str, Any]]) -> None:
    _validate_frozen_deploy_jobs(rows, profile=F39_PROFILE)


def _artifact_named(api: GitHubBackupProofApi, *, run_id: str, artifact_id: int,
                    name: str, digest: str, expected_size: int | None = None,
                    max_size: int = MAX_SMALL_ARTIFACT_BYTES,
                    source_sha: str) -> dict[str, Any]:
    rows = api.backup_artifacts(run_id)
    names = [row for row in rows if isinstance(row, dict) and row.get("name") == name]
    if (len(names) != 1 or names[0].get("id") != artifact_id):
        raise IncidentBaselineError("artifact_name_missing_or_ambiguous")
    return _artifact(api, run_id=run_id, artifact_id=artifact_id, name=name,
                     digest=digest, expected_size=expected_size, max_size=max_size,
                     source_sha=source_sha)


def _assert_artifact_name_absent(api: GitHubBackupProofApi, *, run_id: str, name: str) -> None:
    rows = api.backup_artifacts(run_id)
    if any(isinstance(row, dict) and row.get("name") == name for row in rows):
        raise IncidentBaselineError("unexpected_artifact_present")


def _receipt_expected(*, source_sha: str, release_slug: str, archive_sha: str,
                      outer_artifact_id: int, outer_artifact_digest: str,
                      archive_origin_run_id: str, archive_origin_attempt: str,
                      workflow_run_id: str, classifier_run_id: str,
                      receipt_sha256: str, receipt: Mapping[str, Any]) -> dict[str, str]:
    security_digest = receipt.get("security_provenance_digest")
    baseline_digest = receipt.get("baseline_runtime_proof_digest")
    return {
        "source_sha": source_sha, "release_slug": release_slug,
        "archive_sha256": archive_sha, "outer_artifact_id": str(outer_artifact_id),
        "outer_artifact_digest": outer_artifact_digest,
        "archive_origin_run_id": archive_origin_run_id,
        "archive_origin_run_attempt": archive_origin_attempt,
        "workflow_run_id": workflow_run_id, "workflow_run_attempt": "1",
        "classifier_run_id": classifier_run_id, "classifier_run_attempt": "1",
        "security_provenance_digest": "none" if security_digest is None else str(security_digest),
        "baseline_proof_digest": "none" if baseline_digest is None else str(baseline_digest),
        "candidate_receipt_sha256": receipt_sha256,
    }


def _validate_frozen_acceptance_artifacts(
    api: GitHubBackupProofApi, host: Mapping[str, Any], *, profile: FrozenIncidentProfile,
) -> tuple[str, str, str]:
    prefix = profile.name
    F39_DEPLOY_RUN_ID = profile.deploy_run_id
    F39_DEPLOY_ATTEMPT = profile.deploy_attempt
    F39_SOURCE_SHA = profile.source_sha
    F39_RELEASE_SLUG = profile.release_slug
    F39_SECURITY_RUN_ID = profile.security_run_id
    F39_RELEASE_ARTIFACT_ID = profile.release_artifact.artifact_id
    F39_RELEASE_ARTIFACT_DIGEST = profile.release_artifact.digest
    F39_TARGET_ACCEPTANCE_ARTIFACT_ID = profile.target_acceptance.artifact_id
    F39_TARGET_ACCEPTANCE_ARTIFACT_DIGEST = profile.target_acceptance.digest
    F39_TARGET_ACCEPTANCE_ARTIFACT_SIZE = profile.target_acceptance.size
    F39_BASELINE_ACCEPTANCE_ARTIFACT_ID = profile.baseline_acceptance.artifact_id
    F39_BASELINE_ACCEPTANCE_ARTIFACT_DIGEST = profile.baseline_acceptance.digest
    F39_BASELINE_ACCEPTANCE_ARTIFACT_SIZE = profile.baseline_acceptance.size
    F39_PREVIOUS_SOURCE_SHA = profile.previous_source_sha
    F39_PREVIOUS_RELEASE_SLUG = profile.previous_release_slug
    F39_PREVIOUS_DEPLOY_RUN_ID = profile.previous_run_id
    F39_PREVIOUS_RELEASE_ARTIFACT_ID = profile.previous_release_artifact.artifact_id
    F39_PREVIOUS_RELEASE_ARTIFACT_DIGEST = profile.previous_release_artifact.digest

    target_artifact = _artifact_named(
        api, run_id=F39_DEPLOY_RUN_ID, artifact_id=F39_TARGET_ACCEPTANCE_ARTIFACT_ID,
        name=f"platform-candidate-acceptance-{F39_DEPLOY_RUN_ID}-{F39_DEPLOY_ATTEMPT}",
        digest=F39_TARGET_ACCEPTANCE_ARTIFACT_DIGEST,
        expected_size=F39_TARGET_ACCEPTANCE_ARTIFACT_SIZE,
        source_sha=F39_SOURCE_SHA,
    )
    target_zip = _artifact_bytes(api, F39_DEPLOY_RUN_ID, target_artifact)
    target_doc, target_raw = _json_member(target_zip, "gate-receipt.json", limit=1_000_000)
    target_receipt_sha = hashlib.sha256(target_raw).hexdigest()
    if target_raw != _canonical(target_doc) or target_receipt_sha != host.get("candidate_receipt_sha256"):
        raise IncidentBaselineError(f"{prefix}_candidate_receipt_binding_invalid")
    try:
        validate_candidate_receipt(
            target_raw,
            expected=_receipt_expected(
                source_sha=F39_SOURCE_SHA, release_slug=F39_RELEASE_SLUG,
                archive_sha=str(host["archive_sha256"]),
                outer_artifact_id=F39_RELEASE_ARTIFACT_ID,
                outer_artifact_digest=F39_RELEASE_ARTIFACT_DIGEST,
                archive_origin_run_id=F39_DEPLOY_RUN_ID,
                archive_origin_attempt=F39_DEPLOY_ATTEMPT,
                workflow_run_id=F39_DEPLOY_RUN_ID,
                classifier_run_id=F39_SECURITY_RUN_ID,
                receipt_sha256=target_receipt_sha, receipt=target_doc,
            ),
        )
    except (ReceiptError, KeyError, TypeError, ValueError):
        raise IncidentBaselineError(f"{prefix}_candidate_receipt_invalid") from None

    baseline_artifact = _artifact_named(
        api, run_id=F39_DEPLOY_RUN_ID, artifact_id=F39_BASELINE_ACCEPTANCE_ARTIFACT_ID,
        name=f"platform-baseline-candidate-acceptance-{F39_DEPLOY_RUN_ID}-{F39_DEPLOY_ATTEMPT}",
        digest=F39_BASELINE_ACCEPTANCE_ARTIFACT_DIGEST,
        expected_size=F39_BASELINE_ACCEPTANCE_ARTIFACT_SIZE,
        source_sha=F39_SOURCE_SHA,
    )
    baseline_zip = _artifact_bytes(api, F39_DEPLOY_RUN_ID, baseline_artifact)
    members = _closed_zip_members(
        baseline_zip,
        expected_names=frozenset({"gate-receipt.json", "compatibility-receipt.json"}),
        max_member_bytes=1_000_000,
    )
    # The receipt is already a closed ZIP member; parse its bytes directly and
    # retain the exact bytes for the host-stored digest comparison.
    baseline_raw = members["gate-receipt.json"]
    baseline_doc = _parse_canonical_document(baseline_raw, f"{prefix}_baseline_receipt_invalid")
    compatibility_raw = members["compatibility-receipt.json"]
    compatibility_doc = _parse_canonical_document(
        compatibility_raw, f"{prefix}_baseline_compatibility_receipt_invalid",
    )
    baseline_receipt_sha = hashlib.sha256(baseline_raw).hexdigest()
    compatibility_sha = hashlib.sha256(compatibility_raw).hexdigest()
    if (baseline_receipt_sha != host.get("baseline_receipt_sha256")
            or compatibility_sha != host.get("baseline_compatibility_receipt_sha256")):
        raise IncidentBaselineError(f"{prefix}_baseline_receipt_host_binding_invalid")
    baseline_archive_sha = baseline_doc.get("artifact_sha256")
    if not isinstance(baseline_archive_sha, str) or _HEX_RE.fullmatch(baseline_archive_sha) is None:
        raise IncidentBaselineError(f"{prefix}_baseline_archive_digest_invalid")
    try:
        validate_candidate_receipt(
            baseline_raw, allow_database_binding=profile is R2A9_PROFILE,
            expected=_receipt_expected(
                source_sha=F39_PREVIOUS_SOURCE_SHA, release_slug=F39_PREVIOUS_RELEASE_SLUG,
                archive_sha=baseline_archive_sha,
                outer_artifact_id=F39_PREVIOUS_RELEASE_ARTIFACT_ID,
                outer_artifact_digest=F39_PREVIOUS_RELEASE_ARTIFACT_DIGEST,
                archive_origin_run_id=F39_PREVIOUS_DEPLOY_RUN_ID,
                archive_origin_attempt="1", workflow_run_id=F39_DEPLOY_RUN_ID,
                classifier_run_id=F39_SECURITY_RUN_ID,
                receipt_sha256=baseline_receipt_sha, receipt=baseline_doc,
            ),
        )
    except (ReceiptError, KeyError, TypeError, ValueError):
        raise IncidentBaselineError(f"{prefix}_baseline_receipt_invalid") from None
    if (target_doc.get("security_provenance_digest") != baseline_doc.get("security_provenance_digest")
            or target_doc.get("baseline_runtime_proof_digest") != baseline_doc.get("baseline_runtime_proof_digest")):
        raise IncidentBaselineError(f"{prefix}_acceptance_provenance_disagrees")

    expected_baseline_identity = {
        "source_sha": F39_PREVIOUS_SOURCE_SHA, "release_slug": F39_PREVIOUS_RELEASE_SLUG,
        "artifact_sha256": baseline_archive_sha,
        "release_json_sha256": str(host["baseline_release_json_sha256"]),
        "outer_artifact_id": str(F39_PREVIOUS_RELEASE_ARTIFACT_ID),
        "outer_artifact_digest": F39_PREVIOUS_RELEASE_ARTIFACT_DIGEST,
        "run_id": F39_PREVIOUS_DEPLOY_RUN_ID, "run_attempt": "1",
    }
    expected_candidate_identity = {
        "source_sha": F39_SOURCE_SHA, "release_slug": F39_RELEASE_SLUG,
        "artifact_sha256": str(host["archive_sha256"]),
        "release_json_sha256": str(host["release_json_sha256"]),
        "outer_artifact_id": str(F39_RELEASE_ARTIFACT_ID),
        "outer_artifact_digest": F39_RELEASE_ARTIFACT_DIGEST,
        "run_id": F39_DEPLOY_RUN_ID, "run_attempt": F39_DEPLOY_ATTEMPT,
    }
    if profile is R2A9_PROFILE:
        # This predecessor alone used the database-bound E gate and ran E
        # again on the schema migrated by the authenticated candidate.
        if (compatibility_doc.get("schema_version") != 2 or compatibility_doc.get("alembic") != {
            "baseline_head": "20261228_0060", "candidate_head": "20261228_0061",
            "revision_count": 61, "candidate_revision_count": 62,
            "baseline_revisions_sha256": "cb2ffd8384f03cb18cbd556bda57f16f0239231a986a1c219f8225722fcfeb0e",
            "candidate_revisions_sha256": "0715c16f548032ff42afaae3e72627dcb09a97eeca3794c42e503f6f32c3b081",
            "added_revision": {
                "down_revision": ["20261228_0060"], "revision": "20261228_0061",
                "path": "alembic/versions/20261228_0061_profile_banner_removed.py",
                "sha256": "4bd9b633dbc18d7dc0f6bb06b3d0cb439e76b1b7929c880dbba51d41077e27d0",
            },
        }):
            raise IncidentBaselineError("r2a9_baseline_migration_invalid")
        try:
            validate_baseline_compatibility_value(
                compatibility_doc, compatibility_sha, baseline=expected_baseline_identity,
                candidate=expected_candidate_identity, baseline_receipt=baseline_doc,
                baseline_receipt_sha256=baseline_receipt_sha, candidate_receipt=target_doc,
            )
        except ReceiptError:
            raise IncidentBaselineError("r2a9_baseline_compatibility_invalid") from None
        return target_receipt_sha, baseline_receipt_sha, baseline_archive_sha

    expected_compatibility_keys = {"schema_version", "kind", "status", "baseline", "candidate", "alembic", "checks"}
    if (set(compatibility_doc) != expected_compatibility_keys
            or type(compatibility_doc.get("schema_version")) is not int
            or compatibility_doc.get("schema_version") != 1
            or compatibility_doc.get("kind") != "platform-candidate-baseline-compatibility"
            or compatibility_doc.get("status") != "passed"
            or compatibility_doc.get("baseline") != expected_baseline_identity
            or compatibility_doc.get("candidate") != expected_candidate_identity):
        raise IncidentBaselineError(f"{prefix}_baseline_compatibility_binding_invalid")
    alembic = compatibility_doc.get("alembic")
    checks = compatibility_doc.get("checks")
    if (not isinstance(alembic, dict)
            or set(alembic) != {"baseline_head", "candidate_head", "baseline_revisions_sha256",
                                "candidate_revisions_sha256", "revision_count"}
            or not isinstance(alembic.get("baseline_head"), str)
            or alembic["baseline_head"] != alembic.get("candidate_head")
            or not isinstance(alembic.get("baseline_revisions_sha256"), str)
            or _HEX_RE.fullmatch(alembic["baseline_revisions_sha256"]) is None
            or alembic.get("baseline_revisions_sha256") != alembic.get("candidate_revisions_sha256")
            or type(alembic.get("revision_count")) is not int or alembic["revision_count"] <= 0
            or not isinstance(checks, dict)
            or checks != {"authenticated_archive_metadata": "passed", "release_manifest_identity": "passed",
                          "single_alembic_head": "passed", "exact_revision_inventory": "passed"}):
        raise IncidentBaselineError(f"{prefix}_baseline_compatibility_result_invalid")
    if profile is R893_PROFILE and (
        alembic["baseline_head"] != "20261231_0062" or alembic["revision_count"] != 63
        or alembic["baseline_revisions_sha256"] != "6772f82d2e6345d36653e43e2a4c9bfbfaea8598d9a86678deae57a061945194"
    ):
        raise IncidentBaselineError("r893_baseline_migration_invalid")
    return target_receipt_sha, baseline_receipt_sha, baseline_archive_sha


def _validate_f39_acceptance_artifacts(
    api: GitHubBackupProofApi, host: Mapping[str, Any],
) -> tuple[str, str, str]:
    return _validate_frozen_acceptance_artifacts(api, host, profile=F39_PROFILE)


def authenticate_frozen_incident_and_build_fields(
    env: Mapping[str, str], host: Mapping[str, Any], host_readonly_output_sha256: str,
    *, profile: FrozenIncidentProfile,
) -> dict[str, str]:
    # Keep one authenticated producer/consumer path for both frozen profiles.
    # These local aliases keep the existing checks readable while every
    # incident-specific value comes from the immutable profile record.
    F39_SOURCE_SHA = profile.source_sha
    F39_DEPLOY_RUN_ID = profile.deploy_run_id
    F39_DEPLOY_ATTEMPT = profile.deploy_attempt
    F39_RELEASE_SLUG = profile.release_slug
    F39_FAILED_JOB_ID = profile.failed_job_id
    F39_FAILED_STEP = profile.failed_step
    F39_SECURITY_RUN_ID = profile.security_run_id
    F39_SECURITY_RUN_ATTEMPT = profile.security_attempt
    F39_SECURITY_ROUTE_ARTIFACT_ID = profile.security_route.artifact_id
    F39_SECURITY_ROUTE_ARTIFACT_DIGEST = profile.security_route.digest
    F39_SECURITY_ROUTE_ARTIFACT_SIZE = profile.security_route.size
    F39_SECURITY_RUNTIME_ARTIFACT_ID = profile.security_runtime.artifact_id
    F39_SECURITY_RUNTIME_ARTIFACT_DIGEST = profile.security_runtime.digest
    F39_SECURITY_RUNTIME_ARTIFACT_SIZE = profile.security_runtime.size
    F39_AUTO_RUN_ID = profile.autodeploy_run_id
    F39_AUTO_RUN_ATTEMPT = profile.autodeploy_attempt
    F39_BACKUP_RUN_ID = profile.backup_run_id
    F39_BACKUP_RUN_ATTEMPT = profile.backup_attempt
    F39_BACKUP_JOB_ID = profile.backup_job_id
    F39_BACKUP_ARTIFACT_ID = profile.backup_artifact.artifact_id
    F39_BACKUP_ARTIFACT_DIGEST = profile.backup_artifact.digest
    F39_BACKUP_ARTIFACT_SIZE = profile.backup_artifact.size
    F39_DEPLOY_INPUT_ARTIFACT_ID = profile.deploy_input.artifact_id
    F39_DEPLOY_INPUT_ARTIFACT_DIGEST = profile.deploy_input.digest
    F39_DEPLOY_INPUT_ARTIFACT_SIZE = profile.deploy_input.size
    F39_HOST_TOOLS_HANDOFF_ARTIFACT_ID = profile.host_handoff.artifact_id
    F39_HOST_TOOLS_HANDOFF_ARTIFACT_DIGEST = profile.host_handoff.digest
    F39_HOST_TOOLS_HANDOFF_ARTIFACT_SIZE = profile.host_handoff.size
    F39_HOST_TOOLS_BUNDLE_ARTIFACT_ID = profile.host_bundle.artifact_id
    F39_HOST_TOOLS_BUNDLE_ARTIFACT_DIGEST = profile.host_bundle.digest
    F39_HOST_TOOLS_BUNDLE_ARTIFACT_SIZE = profile.host_bundle.size
    F39_PREVIOUS_SOURCE_SHA = profile.previous_source_sha
    F39_PREVIOUS_RELEASE_SLUG = profile.previous_release_slug
    F39_PREVIOUS_DEPLOY_RUN_ID = profile.previous_run_id
    F39_PREVIOUS_RELEASE_ARTIFACT_ID = profile.previous_release_artifact.artifact_id
    F39_PREVIOUS_RELEASE_ARTIFACT_DIGEST = profile.previous_release_artifact.digest
    F39_PREVIOUS_RELEASE_ARTIFACT_SIZE = profile.previous_release_artifact.size
    F39_RELEASE_ARTIFACT_ID = profile.release_artifact.artifact_id
    F39_RELEASE_ARTIFACT_DIGEST = profile.release_artifact.digest
    F39_RELEASE_ARTIFACT_SIZE = profile.release_artifact.size
    F39_TARGET_ACCEPTANCE_ARTIFACT_ID = profile.target_acceptance.artifact_id
    F39_TARGET_ACCEPTANCE_ARTIFACT_DIGEST = profile.target_acceptance.digest
    F39_BASELINE_ACCEPTANCE_ARTIFACT_ID = profile.baseline_acceptance.artifact_id
    F39_BASELINE_ACCEPTANCE_ARTIFACT_DIGEST = profile.baseline_acceptance.digest
    F39_CANDIDATE_HANDOFF_ARTIFACT_ID = profile.candidate_handoff.artifact_id
    F39_CANDIDATE_HANDOFF_ARTIFACT_DIGEST = profile.candidate_handoff.digest
    F39_CANDIDATE_HANDOFF_ARTIFACT_SIZE = profile.candidate_handoff.size
    F39_HOST_TOOLS_HANDOFF_PRODUCER_JOB_ID = profile.host_handoff_producer_job_id

    api = _api(env)
    consumer = {
        "deploy_run_id": env.get("GITHUB_RUN_ID", ""),
        "deploy_run_attempt": env.get("GITHUB_RUN_ATTEMPT", ""),
        "target_sha": env.get("GITHUB_SHA", ""),
    }
    _validate_current_run(api, consumer, env)
    if profile in _RECOVERED_JOB_DIGESTS:
        _validate_recovered_consumer_runs(api, {
            **consumer,
            "security_run_id": env.get("SECURITY_RUN_ID", ""),
            "security_run_attempt": env.get("SECURITY_RUN_ATTEMPT", ""),
            "autodeploy_run_id": env.get("AUTODEPLOY_RUN_ID", ""),
            "autodeploy_run_attempt": env.get("AUTODEPLOY_RUN_ATTEMPT", ""),
        }, profile=profile)
    deploy_workflow = _workflow(api, DEPLOY_WORKFLOW_ID, DEPLOY_WORKFLOW_PATH, "Platform production deploy")
    security_workflow = _workflow(
        api, SECURITY_WORKFLOW_ID, ".github/workflows/platform-security.yml", "Platform security and build",
    )
    auto_workflow = api._json("/actions/workflows/platform-production-autodeploy.yml")
    if (not isinstance(auto_workflow, dict)
            or auto_workflow.get("path") != ".github/workflows/platform-production-autodeploy.yml"
            or auto_workflow.get("name") != "Platform production auto-deploy"
            or auto_workflow.get("state") != "active"):
        raise IncidentBaselineError("f39_autodeploy_workflow_invalid")
    backup_workflow = api.backup_workflow(".github/workflows/platform-production-backup.yml")
    if (backup_workflow.get("id") != BACKUP_WORKFLOW_ID
            or backup_workflow.get("path") != ".github/workflows/platform-production-backup.yml"
            or backup_workflow.get("state") != "active"):
        raise IncidentBaselineError("f39_backup_workflow_invalid")

    security_run = _run(api, F39_SECURITY_RUN_ID)
    _assert_run(security_run, run_id=F39_SECURITY_RUN_ID, attempt=F39_SECURITY_RUN_ATTEMPT,
                workflow_id=SECURITY_WORKFLOW_ID, sha=F39_SOURCE_SHA,
                event="push", conclusion="success")
    _assert_run_repository(security_run, path=".github/workflows/platform-security.yml")
    security_jobs = _jobs(api, F39_SECURITY_RUN_ID, F39_SECURITY_RUN_ATTEMPT, F39_SOURCE_SHA)
    if profile in _RECOVERED_JOB_DIGESTS:
        _validate_recovered_jobs("security", security_jobs, profile=profile)
    if (len(security_jobs) != profile.security_job_count
            or any(job.get("status") != "completed"
                   or job.get("conclusion") not in {"success", "skipped"}
                   for job in security_jobs)):
        raise IncidentBaselineError("f39_security_job_inventory_invalid")
    route_artifact = _artifact_named(
        api, run_id=F39_SECURITY_RUN_ID, artifact_id=F39_SECURITY_ROUTE_ARTIFACT_ID,
        name=f"platform-ci-route-{F39_SECURITY_RUN_ID}-{F39_SECURITY_RUN_ATTEMPT}",
        digest=F39_SECURITY_ROUTE_ARTIFACT_DIGEST,
        expected_size=F39_SECURITY_ROUTE_ARTIFACT_SIZE, source_sha=F39_SOURCE_SHA,
    )
    route_bytes = _artifact_bytes(api, F39_SECURITY_RUN_ID, route_artifact)
    scratch_root = env.get("RUNNER_TEMP")
    if not scratch_root:
        raise IncidentBaselineError("scratch_root_missing")
    with tempfile.TemporaryDirectory(prefix="incident-f39-baseline-", dir=scratch_root) as temporary:
        route_path = Path(temporary) / "classifier.zip"
        descriptor = os.open(route_path, os.O_WRONLY | os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW, 0o600)
        with os.fdopen(descriptor, "wb") as stream:
            stream.write(route_bytes)
        route_manifest = validate_manifest(route_path, target_sha=F39_SOURCE_SHA)
    if route_manifest.get("deployable") is not True or route_manifest.get("event") != "push":
        raise IncidentBaselineError("f39_classifier_not_deployable")
    runtime_artifact = _artifact_named(
        api, run_id=F39_SECURITY_RUN_ID, artifact_id=F39_SECURITY_RUNTIME_ARTIFACT_ID,
        name=f"platform-release-runtime-proof-{F39_SECURITY_RUN_ID}-{F39_SECURITY_RUN_ATTEMPT}",
        digest=F39_SECURITY_RUNTIME_ARTIFACT_DIGEST,
        expected_size=F39_SECURITY_RUNTIME_ARTIFACT_SIZE, source_sha=F39_SOURCE_SHA,
    )
    del runtime_artifact
    validate_recovery_source_security_gates(
        security_workflow, security_run, security_jobs, _statuses(api, F39_SOURCE_SHA),
        expected_run_id=int(F39_SECURITY_RUN_ID), expected_attempt=int(F39_SECURITY_RUN_ATTEMPT),
        expected_target_sha=F39_SOURCE_SHA, route_manifest=route_manifest,
    )

    auto_run = _run(api, F39_AUTO_RUN_ID)
    _assert_run_repository(auto_run, path=".github/workflows/platform-production-autodeploy.yml")
    auto_jobs = _jobs(api, F39_AUTO_RUN_ID, F39_AUTO_RUN_ATTEMPT, F39_SOURCE_SHA)
    if profile in _RECOVERED_JOB_DIGESTS:
        _validate_recovered_jobs("auto", auto_jobs, profile=profile)
    validate_autodeploy_dispatch(
        auto_workflow, auto_run, auto_jobs, expected_run_id=int(F39_AUTO_RUN_ID),
        expected_attempt=int(F39_AUTO_RUN_ATTEMPT), expected_target_sha=F39_SOURCE_SHA,
    )
    auto_backup_jobs = [job for job in auto_jobs
                        if job.get("name") == "Verify exact source-bound restore-verified backup"]
    if (len(auto_backup_jobs) != 1 or auto_backup_jobs[0].get("status") != "completed"
            or auto_backup_jobs[0].get("conclusion") != "success"):
        raise IncidentBaselineError("f39_auto_backup_gate_invalid")
    _assert_step(auto_backup_jobs[0], "Verify exact source-bound restore-verified backup", "success")

    backup_run = _run(api, F39_BACKUP_RUN_ID)
    _assert_run(backup_run, run_id=F39_BACKUP_RUN_ID, attempt=F39_BACKUP_RUN_ATTEMPT,
                workflow_id=BACKUP_WORKFLOW_ID, sha=F39_SOURCE_SHA,
                event="workflow_dispatch", conclusion="success")
    _assert_run_repository(backup_run, path=".github/workflows/platform-production-backup.yml")
    expected_title = f"Platform backup/probe create s{F39_SECURITY_RUN_ID}.{F39_SECURITY_RUN_ATTEMPT} {F39_SOURCE_SHA}"
    if backup_run.get("display_title") != expected_title:
        raise IncidentBaselineError("f39_backup_run_title_invalid")
    backup_jobs = _jobs(api, F39_BACKUP_RUN_ID, F39_BACKUP_RUN_ATTEMPT, F39_SOURCE_SHA)
    if profile in _RECOVERED_JOB_DIGESTS:
        _validate_recovered_jobs("backup", backup_jobs, profile=profile)
    backup_job = _job_by_id(backup_jobs, F39_BACKUP_JOB_ID, "Create restore-verified backup")
    if backup_job.get("status") != "completed" or backup_job.get("conclusion") != "success":
        raise IncidentBaselineError("f39_backup_producer_invalid")
    backup_artifact = _artifact_named(
        api, run_id=F39_BACKUP_RUN_ID, artifact_id=F39_BACKUP_ARTIFACT_ID,
        name=f"platform-backup-success-{F39_BACKUP_RUN_ID}-{F39_BACKUP_RUN_ATTEMPT}",
        digest=F39_BACKUP_ARTIFACT_DIGEST, expected_size=F39_BACKUP_ARTIFACT_SIZE,
        source_sha=F39_SOURCE_SHA,
    )
    backup_zip = _artifact_bytes(api, F39_BACKUP_RUN_ID, backup_artifact)
    backup_receipt_raw = _single_zip_member(
        backup_zip, expected_name="platform-backup-success-receipt.json", max_member_bytes=4096,
    )
    binding = BackupBinding(REPOSITORY, "refs/heads/dev", F39_SECURITY_RUN_ID,
                            F39_SECURITY_RUN_ATTEMPT, F39_SOURCE_SHA)
    validate_receipt_archive(backup_zip, F39_BACKUP_ARTIFACT_DIGEST, binding,
                             backup_run_id=F39_BACKUP_RUN_ID,
                             backup_run_attempt=F39_BACKUP_RUN_ATTEMPT)

    deploy_run = _run(api, F39_DEPLOY_RUN_ID)
    _assert_run(deploy_run, run_id=F39_DEPLOY_RUN_ID, attempt=F39_DEPLOY_ATTEMPT,
                workflow_id=DEPLOY_WORKFLOW_ID, sha=F39_SOURCE_SHA,
                event="workflow_dispatch", conclusion="failure")
    _assert_run_repository(deploy_run, path=DEPLOY_WORKFLOW_PATH)
    deploy_jobs = _jobs(api, F39_DEPLOY_RUN_ID, F39_DEPLOY_ATTEMPT, F39_SOURCE_SHA)
    _validate_frozen_deploy_jobs(deploy_jobs, profile=profile)
    validate_failed_report_deployment(
        deploy_workflow, deploy_run, deploy_jobs, _statuses(api, F39_SOURCE_SHA),
        expected_run_id=int(F39_DEPLOY_RUN_ID), expected_attempt=int(F39_DEPLOY_ATTEMPT),
        expected_target_sha=F39_SOURCE_SHA,
    )

    deploy_input = _artifact_named(
        api, run_id=F39_DEPLOY_RUN_ID, artifact_id=F39_DEPLOY_INPUT_ARTIFACT_ID,
        name=f"platform-production-deploy-input-{F39_DEPLOY_RUN_ID}-{F39_DEPLOY_ATTEMPT}",
        digest=F39_DEPLOY_INPUT_ARTIFACT_DIGEST, expected_size=F39_DEPLOY_INPUT_ARTIFACT_SIZE,
        source_sha=F39_SOURCE_SHA,
    )
    deploy_input_zip = _artifact_bytes(api, F39_DEPLOY_RUN_ID, deploy_input)
    deploy_input_doc, _ = _json_member(
        deploy_input_zip, "platform-production-deploy-input.json", limit=16_384,
    )
    try:
        deploy_payload = validate_deployment_payload(deploy_input_doc)
    except (ValueError, TypeError, KeyError):
        raise IncidentBaselineError("f39_deploy_input_invalid") from None
    if (deploy_payload.get("mode") != "preflight"
            or deploy_payload.get("target_sha") != F39_SOURCE_SHA
            or deploy_payload.get("release_slug") != F39_RELEASE_SLUG
            or deploy_payload.get("classifier_run_id") != F39_SECURITY_RUN_ID
            or deploy_payload.get("classifier_run_attempt") != F39_SECURITY_RUN_ATTEMPT):
        raise IncidentBaselineError("f39_deploy_input_binding_invalid")

    host_handoff = _artifact_named(
        api, run_id=F39_DEPLOY_RUN_ID, artifact_id=F39_HOST_TOOLS_HANDOFF_ARTIFACT_ID,
        name=f"platform-host-tools-handoff-{F39_DEPLOY_RUN_ID}-{F39_DEPLOY_ATTEMPT}",
        digest=F39_HOST_TOOLS_HANDOFF_ARTIFACT_DIGEST,
        expected_size=F39_HOST_TOOLS_HANDOFF_ARTIFACT_SIZE, source_sha=F39_SOURCE_SHA,
    )
    host_handoff_zip = _artifact_bytes(api, F39_DEPLOY_RUN_ID, host_handoff)
    host_handoff_doc, _ = _json_member(host_handoff_zip, "platform-host-tools-handoff.json", limit=16_384)
    try:
        host_tools = validate_host_tools_payload(host_handoff_doc)
    except (ValueError, TypeError, KeyError):
        raise IncidentBaselineError("f39_host_tools_handoff_invalid") from None
    if (host_tools.get("target_sha") != F39_SOURCE_SHA
            or host_tools.get("host_tools_sha") != profile.incident_host_tools_sha
            or host_tools.get("producer_workflow_path") != DEPLOY_WORKFLOW_PATH
            or host_tools.get("producer_run_id") != F39_DEPLOY_RUN_ID
            or host_tools.get("producer_run_attempt") != F39_DEPLOY_ATTEMPT
            or host_tools.get("producer_job_id") != F39_HOST_TOOLS_HANDOFF_PRODUCER_JOB_ID):
        raise IncidentBaselineError("f39_host_tools_handoff_binding_invalid")
    host_bundle_name = f"platform-host-tools-bundle-{F39_DEPLOY_RUN_ID}-{F39_DEPLOY_ATTEMPT}"
    if (host_tools.get("artifact_id") != str(F39_HOST_TOOLS_BUNDLE_ARTIFACT_ID)
            or host_tools.get("artifact_name") != host_bundle_name):
        raise IncidentBaselineError("f39_host_tools_bundle_reference_invalid")
    _artifact_named(
        api, run_id=F39_DEPLOY_RUN_ID, artifact_id=F39_HOST_TOOLS_BUNDLE_ARTIFACT_ID,
        name=host_bundle_name, digest=F39_HOST_TOOLS_BUNDLE_ARTIFACT_DIGEST,
        expected_size=F39_HOST_TOOLS_BUNDLE_ARTIFACT_SIZE, max_size=8 * 1024 * 1024,
        source_sha=F39_SOURCE_SHA,
    )

    release_artifact = _artifact_named(
        api, run_id=F39_DEPLOY_RUN_ID, artifact_id=F39_RELEASE_ARTIFACT_ID,
        name=f"platform-release-artifact-{F39_DEPLOY_RUN_ID}-{F39_DEPLOY_ATTEMPT}",
        digest=F39_RELEASE_ARTIFACT_DIGEST, expected_size=F39_RELEASE_ARTIFACT_SIZE,
        max_size=MAX_RELEASE_ARTIFACT_BYTES, source_sha=F39_SOURCE_SHA,
    )
    del release_artifact
    candidate_handoff = _artifact_named(
        api, run_id=F39_DEPLOY_RUN_ID, artifact_id=F39_CANDIDATE_HANDOFF_ARTIFACT_ID,
        name=f"platform-candidate-acceptance-inputs-{F39_DEPLOY_RUN_ID}-{F39_DEPLOY_ATTEMPT}",
        digest=F39_CANDIDATE_HANDOFF_ARTIFACT_DIGEST,
        expected_size=F39_CANDIDATE_HANDOFF_ARTIFACT_SIZE,
        max_size=256 * 1024 * 1024, source_sha=F39_SOURCE_SHA,
    )
    del candidate_handoff
    if profile in _RECOVERED_JOB_DIGESTS:
        previous = _run(api, profile.previous_run_id)
        _assert_run(previous, run_id=profile.previous_run_id, attempt="1",
                    workflow_id=DEPLOY_WORKFLOW_ID, sha=profile.previous_source_sha,
                    event="workflow_dispatch", conclusion="success")
        _assert_run_repository(previous, path=DEPLOY_WORKFLOW_PATH)
    previous_release_artifact = _artifact_named(
        api, run_id=F39_PREVIOUS_DEPLOY_RUN_ID,
        artifact_id=F39_PREVIOUS_RELEASE_ARTIFACT_ID,
        name=f"platform-release-artifact-{F39_PREVIOUS_DEPLOY_RUN_ID}-1",
        digest=F39_PREVIOUS_RELEASE_ARTIFACT_DIGEST,
        expected_size=F39_PREVIOUS_RELEASE_ARTIFACT_SIZE,
        max_size=MAX_RELEASE_ARTIFACT_BYTES, source_sha=F39_PREVIOUS_SOURCE_SHA,
    )
    del previous_release_artifact
    target_receipt_sha, baseline_receipt_sha, baseline_archive_sha = _validate_frozen_acceptance_artifacts(
        api, host, profile=profile,
    )
    _assert_artifact_name_absent(
        api, run_id=F39_DEPLOY_RUN_ID,
        name=f"platform-actual-deployment-{F39_DEPLOY_RUN_ID}-{F39_DEPLOY_ATTEMPT}",
    )
    _assert_artifact_name_absent(
        api, run_id=F39_DEPLOY_RUN_ID,
        name=f"platform-actual-deployment-reconciliation-{F39_DEPLOY_RUN_ID}-{F39_DEPLOY_ATTEMPT}",
    )
    if profile in _RECOVERED_TIMING:
        _validate_deploy_artifact_inventory(api, profile=profile)

    manifest_digest = route_manifest.get("digest")
    if not isinstance(manifest_digest, str) or _HEX_RE.fullmatch(manifest_digest) is None:
        raise IncidentBaselineError("f39_classifier_manifest_digest_invalid")
    fields = {
        "source_sha": F39_SOURCE_SHA,
        "release_slug": F39_RELEASE_SLUG,
        "deploy_run_id": F39_DEPLOY_RUN_ID,
        "deploy_run_attempt": F39_DEPLOY_ATTEMPT,
        "failed_job_id": str(F39_FAILED_JOB_ID),
        "failed_step": F39_FAILED_STEP,
        "security_run_id": F39_SECURITY_RUN_ID,
        "security_run_attempt": F39_SECURITY_RUN_ATTEMPT,
        "classifier_artifact_id": str(F39_SECURITY_ROUTE_ARTIFACT_ID),
        "classifier_artifact_digest": F39_SECURITY_ROUTE_ARTIFACT_DIGEST,
        "classifier_manifest_digest": manifest_digest,
        "security_runtime_artifact_id": str(F39_SECURITY_RUNTIME_ARTIFACT_ID),
        "security_runtime_artifact_digest": F39_SECURITY_RUNTIME_ARTIFACT_DIGEST,
        "deploy_input_artifact_id": str(F39_DEPLOY_INPUT_ARTIFACT_ID),
        "deploy_input_artifact_digest": F39_DEPLOY_INPUT_ARTIFACT_DIGEST,
        "backup_run_id": F39_BACKUP_RUN_ID,
        "backup_run_attempt": F39_BACKUP_RUN_ATTEMPT,
        "backup_artifact_id": str(F39_BACKUP_ARTIFACT_ID),
        "backup_artifact_digest": F39_BACKUP_ARTIFACT_DIGEST,
        "backup_receipt_sha256": hashlib.sha256(backup_receipt_raw).hexdigest(),
        "autodeploy_run_id": F39_AUTO_RUN_ID,
        "autodeploy_run_attempt": F39_AUTO_RUN_ATTEMPT,
        "release_artifact_id": str(F39_RELEASE_ARTIFACT_ID),
        "release_artifact_digest": F39_RELEASE_ARTIFACT_DIGEST,
        "release_archive_sha256": str(host["archive_sha256"]),
        "release_json_sha256": str(host["release_json_sha256"]),
        "target_acceptance_artifact_id": str(F39_TARGET_ACCEPTANCE_ARTIFACT_ID),
        "target_acceptance_artifact_digest": F39_TARGET_ACCEPTANCE_ARTIFACT_DIGEST,
        "baseline_acceptance_artifact_id": str(F39_BASELINE_ACCEPTANCE_ARTIFACT_ID),
        "baseline_acceptance_artifact_digest": F39_BASELINE_ACCEPTANCE_ARTIFACT_DIGEST,
        "candidate_handoff_artifact_id": str(F39_CANDIDATE_HANDOFF_ARTIFACT_ID),
        "candidate_handoff_artifact_digest": F39_CANDIDATE_HANDOFF_ARTIFACT_DIGEST,
        "actual_deployment_receipt_absent": "true",
        "host_tools_sha": profile.incident_host_tools_sha,
        "host_tools_handoff_artifact_id": str(F39_HOST_TOOLS_HANDOFF_ARTIFACT_ID),
        "host_tools_handoff_artifact_digest": F39_HOST_TOOLS_HANDOFF_ARTIFACT_DIGEST,
        "host_tools_bundle_artifact_id": str(F39_HOST_TOOLS_BUNDLE_ARTIFACT_ID),
        "host_tools_bundle_artifact_digest": F39_HOST_TOOLS_BUNDLE_ARTIFACT_DIGEST,
        "previous_source_sha": F39_PREVIOUS_SOURCE_SHA,
        "previous_release_slug": F39_PREVIOUS_RELEASE_SLUG,
        "previous_release_artifact_id": str(F39_PREVIOUS_RELEASE_ARTIFACT_ID),
        "previous_release_artifact_digest": F39_PREVIOUS_RELEASE_ARTIFACT_DIGEST,
        "baseline_release_json_sha256": str(host["baseline_release_json_sha256"]),
        "baseline_archive_sha256": baseline_archive_sha,
        "baseline_receipt_sha256": baseline_receipt_sha,
        "baseline_compatibility_receipt_sha256": str(host["baseline_compatibility_receipt_sha256"]),
        "candidate_receipt_sha256": target_receipt_sha,
        "candidate_unit_config_sha256": str(host["candidate_unit_config_sha256"]),
        "opened_receipt_sha256": str(host["opened_receipt_sha256"]),
        "host_proof_sha256": str(host["host_proof_sha256"]),
        "host_readonly_output_sha256": host_readonly_output_sha256,
    }
    if profile.nested_proof_pin is not None:
        nested_profile = FROZEN_PROFILES.get(profile.nested_proof_profile or "")
        nested_pin = profile.nested_proof_pin
        if (nested_profile is None or nested_profile.name != "f39"
                or profile.previous_source_sha != nested_profile.source_sha
                or profile.previous_release_slug != nested_profile.release_slug
                or nested_pin.run_id != profile.deploy_run_id):
            raise IncidentBaselineError(f"{profile.name}_nested_proof_profile_invalid")
        nested_artifact = _artifact_named(
            api, run_id=nested_pin.run_id, artifact_id=nested_pin.artifact_id,
            name=nested_pin.name, digest=nested_pin.digest,
            expected_size=nested_pin.size, max_size=nested_pin.max_size,
            source_sha=profile.source_sha,
        )
        nested_zip = _artifact_bytes(api, nested_pin.run_id, nested_artifact)
        nested_raw = _single_zip_member(
            nested_zip, expected_name=nested_profile.proof_member,
            max_member_bytes=MAX_PROOF_BYTES,
        )
        nested_value = _parse_canonical_document(
            nested_raw, f"{profile.name}_nested_proof_invalid",
        )
        nested_consumer = {
            "target_sha": profile.source_sha,
            "deploy_run_id": profile.deploy_run_id,
            "deploy_run_attempt": profile.deploy_attempt,
            "security_run_id": profile.security_run_id,
            "security_run_attempt": profile.security_attempt,
            "autodeploy_run_id": profile.autodeploy_run_id,
            "autodeploy_run_attempt": profile.autodeploy_attempt,
        }
        validate_frozen_proof(
            nested_value, nested_consumer, profile=nested_profile,
        )
        fields.update({
            "verifier_host_tools_sha": profile.verifier_host_tools_sha,
            "f39_baseline_proof_artifact_id": str(nested_pin.artifact_id),
            "f39_baseline_proof_artifact_digest": nested_pin.digest,
            "f39_baseline_proof_sha256": hashlib.sha256(nested_raw).hexdigest(),
        })
    return fields


def _statuses(api: GitHubBackupProofApi, sha: str) -> list[dict[str, Any]]:
    if not isinstance(sha, str) or _SHA_RE.fullmatch(sha) is None:
        raise IncidentBaselineError("status_sha_invalid")
    statuses: list[dict[str, Any]] = []
    seen_ids: set[int] = set()
    for page in range(1, 11):
        value = api._json(
            f"/commits/{sha}/statuses?per_page=100&page={page}",
            max_bytes=1_048_576,
        )
        if not isinstance(value, list) or len(value) > 100:
            raise IncidentBaselineError("statuses_invalid")
        for item in value:
            if not isinstance(item, dict):
                raise IncidentBaselineError("statuses_invalid")
            status_id = item.get("id")
            if type(status_id) is not int or status_id <= 0 or status_id in seen_ids:
                raise IncidentBaselineError("status_identity_invalid")
            seen_ids.add(status_id)
            statuses.append(item)
        if len(value) < 100:
            return statuses
    raise IncidentBaselineError("statuses_pagination_exceeded")


def _json_member(raw: bytes, member: str, *, limit: int = 65_536) -> tuple[dict[str, Any], bytes]:
    content = _single_zip_member(raw, expected_name=member, max_member_bytes=limit)
    try:
        value = json.loads(content.decode("ascii"), object_pairs_hook=_unique_object)
    except (UnicodeError, json.JSONDecodeError):
        raise IncidentBaselineError("artifact_json_invalid") from None
    if not isinstance(value, dict):
        raise IncidentBaselineError("artifact_json_invalid")
    return value, content


def _parse_canonical_document(raw: bytes, refusal: str) -> dict[str, Any]:
    try:
        value = json.loads(raw.decode("ascii"), object_pairs_hook=_unique_object)
    except (UnicodeError, json.JSONDecodeError):
        raise IncidentBaselineError(refusal) from None
    if not isinstance(value, dict) or raw != _canonical(value):
        raise IncidentBaselineError(refusal)
    return value


def _validate_current_run(api: GitHubBackupProofApi, consumer: Mapping[str, str],
                          env: Mapping[str, str]) -> dict[str, Any]:
    if env.get("GITHUB_ACTOR") != "github-actions[bot]":
        raise IncidentBaselineError("consumer_actor_invalid")
    run = _run(api, consumer["deploy_run_id"])
    if (run.get("workflow_id") != DEPLOY_WORKFLOW_ID
            or run.get("run_attempt") != int(consumer["deploy_run_attempt"])
            or run.get("head_sha") != consumer["target_sha"]
            or run.get("head_branch") != "dev" or run.get("event") != "workflow_dispatch"
            or run.get("status") not in {"in_progress", "queued", "waiting"}
            or run.get("conclusion") is not None):
        raise IncidentBaselineError("consumer_run_identity_invalid")
    _assert_run_repository(run, path=DEPLOY_WORKFLOW_PATH)
    return run


def authenticate_incident_and_build_fields(
    env: Mapping[str, str], host: Mapping[str, Any], host_readonly_output_sha256: str,
) -> dict[str, str]:
    api = _api(env)
    _validate_current_run(api, {
        "deploy_run_id": env.get("GITHUB_RUN_ID", ""),
        "deploy_run_attempt": env.get("GITHUB_RUN_ATTEMPT", ""),
        "target_sha": env.get("GITHUB_SHA", ""),
    }, env)
    deploy_workflow = _workflow(api, DEPLOY_WORKFLOW_ID, DEPLOY_WORKFLOW_PATH, "Platform production deploy")
    security_workflow = _workflow(api, SECURITY_WORKFLOW_ID,
                                  ".github/workflows/platform-security.yml", "Platform security and build")
    auto_workflow = api._json("/actions/workflows/platform-production-autodeploy.yml")
    if (not isinstance(auto_workflow, dict)
            or auto_workflow.get("path") != ".github/workflows/platform-production-autodeploy.yml"
            or auto_workflow.get("name") != "Platform production auto-deploy"
            or auto_workflow.get("state") != "active"):
        raise IncidentBaselineError("autodeploy_workflow_identity_invalid")
    backup_workflow = api.backup_workflow(".github/workflows/platform-production-backup.yml")
    if (backup_workflow.get("id") != BACKUP_WORKFLOW_ID
            or backup_workflow.get("path") != ".github/workflows/platform-production-backup.yml"
            or backup_workflow.get("state") != "active"):
        raise IncidentBaselineError("backup_workflow_identity_invalid")

    security_run = _run(api, SECURITY_RUN_ID)
    _assert_run(security_run, run_id=SECURITY_RUN_ID, attempt=SECURITY_RUN_ATTEMPT,
                workflow_id=SECURITY_WORKFLOW_ID, sha=INCIDENT_SOURCE_SHA,
                event="push", conclusion="success")
    _assert_run_repository(security_run, path=".github/workflows/platform-security.yml")
    security_jobs = _jobs(api, SECURITY_RUN_ID, SECURITY_RUN_ATTEMPT)
    if (len(security_jobs) != 24
            or any(job.get("status") != "completed"
                   or job.get("conclusion") not in {"success", "skipped"}
                   for job in security_jobs)):
        raise IncidentBaselineError("security_job_inventory_or_outcome_invalid")
    route_artifact = _artifact(
        api, run_id=SECURITY_RUN_ID, artifact_id=SECURITY_ROUTE_ARTIFACT_ID,
        name=f"platform-ci-route-{SECURITY_RUN_ID}-{SECURITY_RUN_ATTEMPT}",
        digest=SECURITY_ROUTE_ARTIFACT_DIGEST, expected_size=602,
    )
    route_bytes = _artifact_bytes(api, SECURITY_RUN_ID, route_artifact)
    scratch_root = env.get("RUNNER_TEMP")
    if not scratch_root:
        raise IncidentBaselineError("scratch_root_missing")
    with tempfile.TemporaryDirectory(prefix="incident-baseline-", dir=scratch_root) as temporary:
        archive_path = Path(temporary) / "classifier.zip"
        fd = os.open(archive_path, os.O_WRONLY | os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW, 0o600)
        with os.fdopen(fd, "wb") as stream:
            stream.write(route_bytes)
        route_manifest = validate_manifest(archive_path, target_sha=INCIDENT_SOURCE_SHA)
    if route_manifest.get("deployable") is not True or route_manifest.get("event") != "push":
        raise IncidentBaselineError("classifier_route_not_deployable")
    validate_recovery_source_security_gates(
        security_workflow, security_run, security_jobs, _statuses(api, INCIDENT_SOURCE_SHA),
        expected_run_id=int(SECURITY_RUN_ID), expected_attempt=int(SECURITY_RUN_ATTEMPT),
        expected_target_sha=INCIDENT_SOURCE_SHA, route_manifest=route_manifest,
    )

    auto_run = _run(api, AUTO_RUN_ID)
    _assert_run_repository(auto_run, path=".github/workflows/platform-production-autodeploy.yml")
    auto_jobs = _jobs(api, AUTO_RUN_ID, AUTO_RUN_ATTEMPT)
    validate_autodeploy_dispatch(
        auto_workflow, auto_run, auto_jobs, expected_run_id=int(AUTO_RUN_ID),
        expected_attempt=int(AUTO_RUN_ATTEMPT), expected_target_sha=INCIDENT_SOURCE_SHA,
    )
    backup_proof_jobs = [job for job in auto_jobs if job.get("name") == "Verify exact source-bound restore-verified backup"]
    if len(backup_proof_jobs) != 1:
        raise IncidentBaselineError("autodeploy_backup_gate_missing")
    backup_proof_job = backup_proof_jobs[0]
    if backup_proof_job.get("status") != "completed" or backup_proof_job.get("conclusion") != "success":
        raise IncidentBaselineError("autodeploy_backup_gate_failed")
    _assert_step(backup_proof_job, "Verify exact source-bound restore-verified backup", "success")

    backup_run = _run(api, BACKUP_RUN_ID)
    _assert_run(backup_run, run_id=BACKUP_RUN_ID, attempt=BACKUP_RUN_ATTEMPT,
                workflow_id=BACKUP_WORKFLOW_ID, sha=INCIDENT_SOURCE_SHA,
                event="workflow_dispatch", conclusion="success")
    _assert_run_repository(backup_run, path=".github/workflows/platform-production-backup.yml")
    expected_title = f"Platform backup/probe create s{SECURITY_RUN_ID}.{SECURITY_RUN_ATTEMPT} {INCIDENT_SOURCE_SHA}"
    if backup_run.get("display_title") != expected_title:
        raise IncidentBaselineError("backup_run_title_invalid")
    backup_jobs = _jobs(api, BACKUP_RUN_ID, BACKUP_RUN_ATTEMPT)
    backup_job = _job_by_id(backup_jobs, BACKUP_JOB_ID, "Create restore-verified backup")
    if backup_job.get("status") != "completed" or backup_job.get("conclusion") != "success":
        raise IncidentBaselineError("backup_producer_failed")
    backup_artifact = _artifact(
        api, run_id=BACKUP_RUN_ID, artifact_id=BACKUP_ARTIFACT_ID,
        name=f"platform-backup-success-{BACKUP_RUN_ID}-{BACKUP_RUN_ATTEMPT}",
        digest=BACKUP_ARTIFACT_DIGEST, expected_size=986,
    )
    backup_zip = _artifact_bytes(api, BACKUP_RUN_ID, backup_artifact)
    backup_receipt_raw = _single_zip_member(
        backup_zip, expected_name="platform-backup-success-receipt.json", max_member_bytes=4096,
    )
    backup_binding = BackupBinding(REPOSITORY, "refs/heads/dev", SECURITY_RUN_ID,
                                   SECURITY_RUN_ATTEMPT, INCIDENT_SOURCE_SHA)
    validate_receipt_archive(backup_zip, BACKUP_ARTIFACT_DIGEST, backup_binding,
                             backup_run_id=BACKUP_RUN_ID,
                             backup_run_attempt=BACKUP_RUN_ATTEMPT)
    deploy_run = _run(api, INCIDENT_DEPLOY_RUN_ID)
    _assert_run(deploy_run, run_id=INCIDENT_DEPLOY_RUN_ID, attempt=INCIDENT_DEPLOY_ATTEMPT,
                workflow_id=DEPLOY_WORKFLOW_ID, sha=INCIDENT_SOURCE_SHA,
                event="workflow_dispatch", conclusion="failure")
    _assert_run_repository(deploy_run, path=DEPLOY_WORKFLOW_PATH)
    deploy_jobs = _jobs(api, INCIDENT_DEPLOY_RUN_ID, INCIDENT_DEPLOY_ATTEMPT)
    validate_failed_report_deployment(
        deploy_workflow, deploy_run, deploy_jobs, _statuses(api, INCIDENT_SOURCE_SHA),
        expected_run_id=int(INCIDENT_DEPLOY_RUN_ID), expected_attempt=int(INCIDENT_DEPLOY_ATTEMPT),
        expected_target_sha=INCIDENT_SOURCE_SHA,
    )
    _validate_incident_deploy_jobs(deploy_jobs)
    deploy_input_artifact = _artifact(
        api, run_id=INCIDENT_DEPLOY_RUN_ID, artifact_id=DEPLOY_INPUT_ARTIFACT_ID,
        name=f"platform-production-deploy-input-{INCIDENT_DEPLOY_RUN_ID}-{INCIDENT_DEPLOY_ATTEMPT}",
        digest=DEPLOY_INPUT_ARTIFACT_DIGEST, expected_size=420,
    )
    deploy_input_zip = _artifact_bytes(api, INCIDENT_DEPLOY_RUN_ID, deploy_input_artifact)
    deploy_input_doc, _ = _json_member(
        deploy_input_zip, "platform-production-deploy-input.json", limit=65_536,
    )
    try:
        deploy_input = validate_deployment_payload(deploy_input_doc)
    except (ValueError, TypeError, KeyError):
        raise IncidentBaselineError("deploy_input_invalid") from None
    if (deploy_input.get("mode") != "preflight" or deploy_input.get("target_sha") != INCIDENT_SOURCE_SHA
            or deploy_input.get("release_slug") != INCIDENT_RELEASE_SLUG
            or deploy_input.get("classifier_run_id") != SECURITY_RUN_ID
            or deploy_input.get("classifier_run_attempt") != SECURITY_RUN_ATTEMPT):
        raise IncidentBaselineError("deploy_input_binding_invalid")

    handoff_artifact = _artifact(
        api, run_id=INCIDENT_DEPLOY_RUN_ID, artifact_id=HOST_TOOLS_HANDOFF_ARTIFACT_ID,
        name=f"platform-host-tools-handoff-{INCIDENT_DEPLOY_RUN_ID}-{INCIDENT_DEPLOY_ATTEMPT}",
        digest=HOST_TOOLS_HANDOFF_ARTIFACT_DIGEST, expected_size=743,
    )
    handoff_zip = _artifact_bytes(api, INCIDENT_DEPLOY_RUN_ID, handoff_artifact)
    handoff_doc, _ = _json_member(handoff_zip, "platform-host-tools-handoff.json", limit=16_384)
    try:
        handoff = validate_host_tools_payload(handoff_doc)
    except (ValueError, TypeError, KeyError):
        raise IncidentBaselineError("host_tools_handoff_invalid") from None
    if (handoff.get("target_sha") != INCIDENT_SOURCE_SHA or handoff.get("host_tools_sha") != HOST_TOOLS_SHA
            or handoff.get("producer_workflow_path") != DEPLOY_WORKFLOW_PATH
            or handoff.get("producer_run_id") != INCIDENT_DEPLOY_RUN_ID
            or handoff.get("producer_run_attempt") != INCIDENT_DEPLOY_ATTEMPT
            or handoff.get("producer_job_id") != "155482668050"):
        raise IncidentBaselineError("host_tools_handoff_binding_invalid")
    bundle_name = f"platform-host-tools-bundle-{INCIDENT_DEPLOY_RUN_ID}-{INCIDENT_DEPLOY_ATTEMPT}"
    if (handoff.get("artifact_id") != str(HOST_TOOLS_BUNDLE_ARTIFACT_ID)
            or handoff.get("artifact_name") != bundle_name):
        raise IncidentBaselineError("host_tools_bundle_identity_invalid")
    _artifact(
        api, run_id=INCIDENT_DEPLOY_RUN_ID, artifact_id=HOST_TOOLS_BUNDLE_ARTIFACT_ID,
        name=bundle_name, digest=f"sha256:{handoff['artifact_digest']}",
        expected_size=int(handoff["artifact_size"]), max_size=8 * 1024 * 1024,
    )
    receipt_artifact = _artifact(
        api, run_id=INCIDENT_DEPLOY_RUN_ID, artifact_id=ACTUAL_RECEIPT_ARTIFACT_ID,
        name=f"platform-actual-deployment-{INCIDENT_DEPLOY_RUN_ID}-{INCIDENT_DEPLOY_ATTEMPT}",
        digest=ACTUAL_RECEIPT_ARTIFACT_DIGEST, expected_size=401,
    )
    receipt_zip = _artifact_bytes(api, INCIDENT_DEPLOY_RUN_ID, receipt_artifact)
    receipt_raw = _single_zip_member(
        receipt_zip, expected_name="actual-deployment-receipt.json", max_member_bytes=4096,
    )
    try:
        receipt = json.loads(receipt_raw.decode("ascii"), object_pairs_hook=_unique_object)
        mode = validate_actual_deploy_receipt(
            receipt, repository=REPOSITORY, run_id=int(INCIDENT_DEPLOY_RUN_ID),
            attempt=int(INCIDENT_DEPLOY_ATTEMPT), source_sha=INCIDENT_SOURCE_SHA,
        )
    except (UnicodeError, json.JSONDecodeError, ValueError, TypeError, KeyError):
        raise IncidentBaselineError("actual_deploy_receipt_invalid") from None
    if mode != "deploy" or receipt.get("release_slug") != INCIDENT_RELEASE_SLUG:
        raise IncidentBaselineError("actual_deploy_receipt_mode_or_slug_invalid")
    _artifact(
        api, run_id=INCIDENT_DEPLOY_RUN_ID, artifact_id=RELEASE_ARTIFACT_ID,
        name=f"platform-release-artifact-{INCIDENT_DEPLOY_RUN_ID}-{INCIDENT_DEPLOY_ATTEMPT}",
        digest=RELEASE_ARTIFACT_DIGEST, expected_size=74_368_096,
        max_size=MAX_RELEASE_ARTIFACT_BYTES,
    )
    manifest_digest = route_manifest.get("digest")
    if not isinstance(manifest_digest, str) or _HEX_RE.fullmatch(manifest_digest) is None:
        raise IncidentBaselineError("classifier_manifest_digest_invalid")
    return {
        "source_sha": INCIDENT_SOURCE_SHA,
        "release_slug": INCIDENT_RELEASE_SLUG,
        "deploy_run_id": INCIDENT_DEPLOY_RUN_ID,
        "deploy_run_attempt": INCIDENT_DEPLOY_ATTEMPT,
        "failed_job_id": str(INCIDENT_FAILED_JOB_ID),
        "failed_step": INCIDENT_FAILED_STEP,
        "security_run_id": SECURITY_RUN_ID,
        "security_run_attempt": SECURITY_RUN_ATTEMPT,
        "classifier_manifest_digest": manifest_digest,
        "backup_run_id": BACKUP_RUN_ID,
        "backup_run_attempt": BACKUP_RUN_ATTEMPT,
        "backup_artifact_id": str(BACKUP_ARTIFACT_ID),
        "backup_artifact_digest": BACKUP_ARTIFACT_DIGEST,
        "backup_receipt_sha256": hashlib.sha256(backup_receipt_raw).hexdigest(),
        "autodeploy_run_id": AUTO_RUN_ID,
        "autodeploy_run_attempt": AUTO_RUN_ATTEMPT,
        "release_artifact_id": str(RELEASE_ARTIFACT_ID),
        "release_artifact_digest": RELEASE_ARTIFACT_DIGEST,
        "release_archive_sha256": str(host["archive_sha256"]),
        "release_json_sha256": str(host["release_json_sha256"]),
        "actual_receipt_artifact_id": str(ACTUAL_RECEIPT_ARTIFACT_ID),
        "actual_receipt_artifact_digest": ACTUAL_RECEIPT_ARTIFACT_DIGEST,
        "actual_receipt_sha256": hashlib.sha256(receipt_raw).hexdigest(),
        "host_tools_sha": HOST_TOOLS_SHA,
        "host_tools_handoff_artifact_id": str(HOST_TOOLS_HANDOFF_ARTIFACT_ID),
        "host_tools_handoff_artifact_digest": HOST_TOOLS_HANDOFF_ARTIFACT_DIGEST,
        "host_readonly_output_sha256": host_readonly_output_sha256,
    }


def _verify_current_artifact(args: argparse.Namespace, consumer: Mapping[str, str],
                             env: Mapping[str, str]) -> None:
    artifact_digest = _api_sha256_digest(args.artifact_digest)
    env_artifact_digest = _api_sha256_digest(env.get("INCIDENT_PROOF_ARTIFACT_DIGEST"))
    if (str(args.artifact_id) != env.get("INCIDENT_PROOF_ARTIFACT_ID")
            or artifact_digest != env_artifact_digest):
        raise IncidentBaselineError("proof_artifact_input_binding_invalid")
    api = _api(env)
    _validate_current_run(api, consumer, env)
    jobs = _jobs(api, consumer["deploy_run_id"], consumer["deploy_run_attempt"], consumer["target_sha"])
    matching = [job for job in jobs if job.get("name") == "Verify immutable production host capabilities"]
    if len(matching) != 1:
        raise IncidentBaselineError("proof_producer_job_missing")
    producer = matching[0]
    if (producer.get("status") != "completed" or producer.get("conclusion") != "success"
            or producer.get("run_id") != int(consumer["deploy_run_id"])
            or producer.get("head_sha") != consumer["target_sha"]):
        raise IncidentBaselineError("proof_producer_job_invalid")
    if ("run_attempt" in producer and producer.get("run_attempt") != int(consumer["deploy_run_attempt"])):
        raise IncidentBaselineError("proof_producer_attempt_invalid")
    names = [
        "Verify exact incident deployment on the live host",
        "Create exact incident baseline input proof",
        "Publish exact incident baseline input proof",
    ]
    steps = producer.get("steps")
    if not isinstance(steps, list):
        raise IncidentBaselineError("proof_producer_steps_invalid")
    positions: list[int] = []
    for wanted in names:
        found = [(index, row) for index, row in enumerate(steps)
                 if isinstance(row, dict) and row.get("name") == wanted]
        if (len(found) != 1 or found[0][1].get("status") != "completed"
                or found[0][1].get("conclusion") != "success"):
            raise IncidentBaselineError("proof_producer_step_invalid")
        positions.append(found[0][0])
    if positions != sorted(positions) or len(set(positions)) != len(positions):
        raise IncidentBaselineError("proof_producer_step_order_invalid")
    artifact = _artifact(
        api, run_id=consumer["deploy_run_id"], artifact_id=args.artifact_id,
        name=f"platform-incident-active-baseline-{consumer['deploy_run_id']}-{consumer['deploy_run_attempt']}",
        digest=artifact_digest, max_size=MAX_SMALL_ARTIFACT_BYTES,
        source_sha=consumer["target_sha"],
    )
    zip_bytes = _artifact_bytes(api, consumer["deploy_run_id"], artifact)
    proof_raw = _single_zip_member(zip_bytes, expected_name=PROOF_MEMBER, max_member_bytes=MAX_PROOF_BYTES)
    try:
        value = json.loads(proof_raw.decode("ascii"), object_pairs_hook=_unique_object)
    except (UnicodeError, json.JSONDecodeError):
        raise IncidentBaselineError("proof_artifact_json_invalid") from None
    if proof_raw != _canonical(value):
        raise IncidentBaselineError("proof_artifact_not_canonical")
    validate_proof(value, consumer)
    _atomic_private_write(args.output_proof, proof_raw)


def _verify_frozen_current_artifact(
    args: argparse.Namespace,
    consumer: Mapping[str, str],
    env: Mapping[str, str],
    *,
    profile: FrozenIncidentProfile,
) -> None:
    prefix = profile.name
    artifact_digest = _api_sha256_digest(args.artifact_digest)
    artifact_id_env = f"{prefix.upper()}_BASELINE_PROOF_ARTIFACT_ID"
    artifact_digest_env = f"{prefix.upper()}_BASELINE_PROOF_ARTIFACT_DIGEST"
    env_artifact_digest = _api_sha256_digest(env.get(artifact_digest_env))
    if (str(args.artifact_id) != env.get(artifact_id_env)
            or artifact_digest != env_artifact_digest):
        raise IncidentBaselineError(f"{prefix}_proof_artifact_input_binding_invalid")
    api = _api(env)
    _validate_current_run(api, consumer, env)
    jobs = _jobs(api, consumer["deploy_run_id"], consumer["deploy_run_attempt"], consumer["target_sha"])
    matching = [job for job in jobs if job.get("name") == "Verify immutable production host capabilities"]
    if len(matching) != 1:
        raise IncidentBaselineError(f"{prefix}_proof_producer_job_missing")
    producer = matching[0]
    if (producer.get("status") != "completed" or producer.get("conclusion") != "success"
            or producer.get("run_id") != int(consumer["deploy_run_id"])
            or producer.get("head_sha") != consumer["target_sha"]):
        raise IncidentBaselineError(f"{prefix}_proof_producer_job_invalid")
    if ("run_attempt" in producer
            and producer.get("run_attempt") != int(consumer["deploy_run_attempt"])):
        raise IncidentBaselineError(f"{prefix}_proof_producer_attempt_invalid")
    steps = producer.get("steps")
    if not isinstance(steps, list):
        raise IncidentBaselineError(f"{prefix}_proof_producer_steps_invalid")
    positions: list[int] = []
    for wanted in profile.proof_steps:
        found = [(index, row) for index, row in enumerate(steps)
                 if isinstance(row, dict) and row.get("name") == wanted]
        if (len(found) != 1 or found[0][1].get("status") != "completed"
                or found[0][1].get("conclusion") != "success"):
            raise IncidentBaselineError(f"{prefix}_proof_producer_step_invalid")
        positions.append(found[0][0])
    if positions != sorted(positions) or len(set(positions)) != len(positions):
        raise IncidentBaselineError(f"{prefix}_proof_producer_step_order_invalid")
    artifact = _artifact_named(
        api, run_id=consumer["deploy_run_id"], artifact_id=args.artifact_id,
        name=f"{profile.proof_artifact_prefix}{consumer['deploy_run_id']}-{consumer['deploy_run_attempt']}",
        digest=artifact_digest, max_size=MAX_SMALL_ARTIFACT_BYTES,
        source_sha=consumer["target_sha"],
    )
    zip_bytes = _artifact_bytes(api, consumer["deploy_run_id"], artifact)
    proof_raw = _single_zip_member(
        zip_bytes, expected_name=profile.proof_member, max_member_bytes=MAX_PROOF_BYTES,
    )
    proof = _parse_canonical_document(proof_raw, f"{prefix}_proof_artifact_json_invalid")
    validate_frozen_proof(proof, consumer, profile=profile)
    _atomic_private_write(args.output_proof, proof_raw)


_RECOVERED_TIMING = MappingProxyType({R2A9_PROFILE: R2A9_RELEASE_TIMING, R893_PROFILE: R893_RELEASE_TIMING})


def _validate_deploy_artifact_inventory(api: GitHubBackupProofApi, *, profile: FrozenIncidentProfile) -> None:
    """Close the failed child's inventory, including timing and no success or QA receipt."""
    timing_pin = _RECOVERED_TIMING[profile]
    pins = (profile.deploy_input, profile.host_handoff, profile.host_bundle, profile.release_artifact,
            profile.target_acceptance, profile.baseline_acceptance, profile.candidate_handoff, timing_pin)
    rows = api.backup_artifacts(profile.deploy_run_id)
    if len(rows) != len(pins) or any(not isinstance(row, dict) for row in rows):
        raise IncidentBaselineError(f"{profile.name}_deploy_artifact_inventory_invalid")
    for pin in pins:
        matches = [row for row in rows if row.get("id") == pin.artifact_id]
        if len(matches) != 1 or matches[0].get("name") != pin.name:
            raise IncidentBaselineError(f"{profile.name}_deploy_artifact_inventory_invalid")
    timing = _artifact(api, run_id=profile.deploy_run_id, artifact_id=timing_pin.artifact_id,
                       name=timing_pin.name, digest=timing_pin.digest,
                       expected_size=timing_pin.size, source_sha=profile.source_sha)
    if timing["workflow_run"].get("run_attempt", 1) != 1:
        raise IncidentBaselineError(f"{profile.name}_artifact_attempt_invalid")


def _revalidate_recovered_artifacts(api: GitHubBackupProofApi, *, profile: FrozenIncidentProfile) -> None:
    """Recheck the original evidence at materialization, without downloading archives."""
    for pin in (
        profile.security_route, profile.security_runtime, profile.backup_artifact,
        profile.deploy_input, profile.host_handoff, profile.host_bundle, profile.release_artifact,
        profile.target_acceptance, profile.baseline_acceptance, profile.candidate_handoff,
        profile.previous_release_artifact,
    ):
        source = profile.previous_source_sha if pin.run_id == profile.previous_run_id else profile.source_sha
        row = _artifact_named(api, run_id=pin.run_id, artifact_id=pin.artifact_id,
                              name=pin.name, digest=pin.digest, expected_size=pin.size,
                              max_size=pin.max_size, source_sha=source)
        if row["workflow_run"].get("run_attempt", 1) != 1:
            raise IncidentBaselineError(f"{profile.name}_artifact_attempt_invalid")
    for prefix in ("platform-actual-deployment", "platform-actual-deployment-reconciliation"):
        _assert_artifact_name_absent(api, run_id=profile.deploy_run_id,
                                     name=f"{prefix}-{profile.deploy_run_id}-{profile.deploy_attempt}")
    if profile in _RECOVERED_TIMING:
        _validate_deploy_artifact_inventory(api, profile=profile)


def _validate_recovered_consumer_runs(
    api: GitHubBackupProofApi, consumer: Mapping[str, str], *, profile: FrozenIncidentProfile,
) -> None:
    """Only allow the current normal automatic child of a successful reviewed push."""
    target = consumer["target_sha"]
    run_ids = {consumer[key] for key in ("security_run_id", "autodeploy_run_id", "deploy_run_id")}
    if (target == profile.source_sha or len(run_ids) != 3
            or run_ids.intersection({profile.deploy_run_id, profile.security_run_id,
                                    profile.autodeploy_run_id, profile.backup_run_id})):
        raise IncidentBaselineError(f"{profile.name}_consumer_reuse")
    security = _run(api, consumer["security_run_id"])
    _assert_run(security, run_id=consumer["security_run_id"], attempt=consumer["security_run_attempt"],
                workflow_id=SECURITY_WORKFLOW_ID, sha=target, event="push", conclusion="success")
    _assert_run_repository(security, path=".github/workflows/platform-security.yml")
    workflow = _workflow(api, 340729517, ".github/workflows/platform-production-autodeploy.yml",
                         "Platform production auto-deploy")
    auto_id, attempt = consumer["autodeploy_run_id"], consumer["autodeploy_run_attempt"]
    auto = _run(api, auto_id)
    _assert_run_repository(auto, path=workflow["path"])
    jobs = _jobs(api, auto_id, attempt, target)
    validate_autodeploy_dispatch(workflow, auto, jobs, expected_run_id=int(auto_id),
                                 expected_attempt=int(attempt), expected_target_sha=target)
    name = "Verify exact source-bound restore-verified backup"
    backup = [job for job in jobs if job.get("name") == name]
    if (len(backup) != 1 or backup[0].get("status") != "completed"
            or backup[0].get("conclusion") != "success"):
        raise IncidentBaselineError(f"{profile.name}_consumer_backup_invalid")
    _assert_step(backup[0], name, "success")


def load_r4ed_predecessor(
    active: Mapping[str, Any], consumer: Mapping[str, str], *,
    env: Mapping[str, str], mode: str, host_tools_sha: str,
) -> dict[str, str] | None:
    return _load_predecessor(active, consumer, env=env, mode=mode,
                             host_tools_sha=host_tools_sha, profile=R4ED_PROFILE)


def load_rc7_predecessor(
    active: Mapping[str, Any], consumer: Mapping[str, str], *,
    env: Mapping[str, str], mode: str, host_tools_sha: str,
) -> dict[str, str] | None:
    return _load_predecessor(active, consumer, env=env, mode=mode,
                             host_tools_sha=host_tools_sha, profile=RC7_PROFILE)


def load_ra8b_predecessor(
    active: Mapping[str, Any], consumer: Mapping[str, str], *,
    env: Mapping[str, str], mode: str, host_tools_sha: str,
) -> dict[str, str] | None:
    return _load_predecessor(active, consumer, env=env, mode=mode,
                             host_tools_sha=host_tools_sha, profile=RA8B_PROFILE)


def load_r2a9_predecessor(
    active: Mapping[str, Any], consumer: Mapping[str, str], *,
    env: Mapping[str, str], mode: str, host_tools_sha: str,
) -> dict[str, str] | None:
    return _load_predecessor(active, consumer, env=env, mode=mode,
                             host_tools_sha=host_tools_sha, profile=R2A9_PROFILE)


def load_r893_predecessor(
    active: Mapping[str, Any], consumer: Mapping[str, str], *,
    env: Mapping[str, str], mode: str, host_tools_sha: str,
) -> dict[str, str] | None:
    return _load_predecessor(active, consumer, env=env, mode=mode,
                             host_tools_sha=host_tools_sha, profile=R893_PROFILE)


def _load_predecessor(
    active: Mapping[str, Any], consumer: Mapping[str, str], *,
    env: Mapping[str, str], mode: str, host_tools_sha: str, profile: FrozenIncidentProfile,
) -> dict[str, str] | None:
    """Bind the sealer's private proof to this attempt and the original failed producer."""
    prefix = profile.name.upper()
    proof_path = env.get(f"{prefix}_BASELINE_PROOF_PATH", "")
    authenticated = env.get(f"{prefix}_BASELINE_PROOF_AUTHENTICATED", "")
    digest = env.get(f"{prefix}_BASELINE_PROOF_SHA256", "")
    if profile in _RECOVERED_HOST_DIGESTS and (
            str(active.get("release_slug", "")).startswith(f"gha-{profile.deploy_run_id}-")
            or active.get("release_json_sha256") == _RECOVERED_HOST_DIGESTS[profile]["release_json_sha256"]):
        if active.get("source_sha") != profile.source_sha or active.get("release_slug") != profile.release_slug:
            raise IncidentBaselineError(f"{profile.name}_ambiguous_baseline")
    if (active.get("source_sha") != profile.source_sha
            and active.get("release_slug") != profile.release_slug):
        if authenticated or digest or (proof_path and os.path.lexists(proof_path)):
            raise IncidentBaselineError(f"{profile.name}_unexpected_proof")
        return None
    if (mode != "deploy" or authenticated != "true" or not proof_path
            or host_tools_sha != profile.verifier_host_tools_sha
            or consumer.get("target_sha") == profile.source_sha
            or consumer.get("deploy_run_id") == profile.deploy_run_id):
        raise IncidentBaselineError(f"{profile.name}_proof_out_of_scope")
    document, raw = _read_closed_json(Path(proof_path), max_bytes=MAX_PROOF_BYTES)
    if _canonical(document) != raw or hashlib.sha256(raw).hexdigest() != digest:
        raise IncidentBaselineError(f"{profile.name}_sealed_input_invalid")
    proof = validate_frozen_proof(document, consumer, profile=profile)
    incident = proof["incident"]
    validate_frozen_active_baseline(active, incident, profile=profile)

    api = _api(env)
    _validate_current_run(api, consumer, env)
    if profile in _RECOVERED_JOB_DIGESTS:
        _validate_recovered_consumer_runs(api, consumer, profile=profile)
    run = _run(api, profile.deploy_run_id)
    _assert_run(run, run_id=profile.deploy_run_id, attempt=profile.deploy_attempt,
                workflow_id=DEPLOY_WORKFLOW_ID, sha=profile.source_sha,
                event="workflow_dispatch", conclusion="failure")
    _assert_run_repository(run, path=DEPLOY_WORKFLOW_PATH)
    jobs = _jobs(api, profile.deploy_run_id, profile.deploy_attempt, profile.source_sha)
    _validate_frozen_deploy_jobs(jobs, profile=profile)
    if profile in _RECOVERED_JOB_DIGESTS:
        _revalidate_recovered_artifacts(api, profile=profile)
    return incident


def _verify_f39_current_artifact(args: argparse.Namespace, consumer: Mapping[str, str],
                                 env: Mapping[str, str]) -> None:
    _verify_frozen_current_artifact(args, consumer, env, profile=F39_PROFILE)


def _parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(description=__doc__)
    sub = parser.add_subparsers(dest="command", required=True)
    common = (
        ("--consumer-target-sha", "consumer_target_sha"),
        ("--consumer-run-id", "consumer_run_id"),
        ("--consumer-run-attempt", "consumer_run_attempt"),
        ("--consumer-security-run-id", "consumer_security_run_id"),
        ("--consumer-security-run-attempt", "consumer_security_run_attempt"),
        ("--consumer-autodeploy-run-id", "consumer_autodeploy_run_id"),
        ("--consumer-autodeploy-run-attempt", "consumer_autodeploy_run_attempt"),
        ("--host-tools-sha", "host_tools_sha"),
    )
    for name in (
        "create-proof", "verify-proof-artifact",
        "create-f39-proof", "verify-f39-proof-artifact",
        "create-e61-proof", "verify-e61-proof-artifact",
        "create-rc7-proof", "verify-rc7-proof-artifact",
        "create-ra8b-proof", "verify-ra8b-proof-artifact",
        "create-r2a9-proof", "verify-r2a9-proof-artifact",
        "create-r893-proof", "verify-r893-proof-artifact",
        "create-r4ed-proof", "verify-r4ed-proof-artifact",
    ):
        child = sub.add_parser(name)
        for flag, dest in common:
            child.add_argument(flag, dest=dest, required=True)
    create = sub.choices["create-proof"]
    create.add_argument("--host-proof-path", required=True, type=Path)
    create.add_argument("--output", required=True, type=Path)
    verify = sub.choices["verify-proof-artifact"]
    verify.add_argument("--artifact-id", required=True, type=int)
    verify.add_argument("--artifact-digest", required=True)
    verify.add_argument("--output-proof", required=True, type=Path)
    create_f39 = sub.choices["create-f39-proof"]
    create_f39.add_argument("--host-proof-path", required=True, type=Path)
    create_f39.add_argument("--output", required=True, type=Path)
    verify_f39 = sub.choices["verify-f39-proof-artifact"]
    verify_f39.add_argument("--artifact-id", required=True, type=int)
    verify_f39.add_argument("--artifact-digest", required=True)
    verify_f39.add_argument("--output-proof", required=True, type=Path)
    for profile_name in ("e61", "r4ed", "rc7", "ra8b", "r2a9", "r893"):
        create_profile = sub.choices[f"create-{profile_name}-proof"]
        create_profile.add_argument("--incident-source-sha", required=True)
        create_profile.add_argument("--host-proof-path", required=True, type=Path)
        create_profile.add_argument("--output", required=True, type=Path)
        verify_profile = sub.choices[f"verify-{profile_name}-proof-artifact"]
        verify_profile.add_argument("--incident-source-sha", required=True)
        verify_profile.add_argument("--artifact-id", required=True, type=int)
        verify_profile.add_argument("--artifact-digest", required=True)
        verify_profile.add_argument("--output-proof", required=True, type=Path)
    return parser


def _atomic_private_write(path: Path, raw: bytes) -> None:
    parent = path.parent
    try:
        info = parent.lstat()
    except OSError:
        raise IncidentBaselineError("proof_output_directory_missing") from None
    if (not stat.S_ISDIR(info.st_mode) or parent.is_symlink() or info.st_uid != os.getuid()
            or stat.S_IMODE(info.st_mode) != 0o700 or path.exists() or path.is_symlink()):
        raise IncidentBaselineError("proof_output_path_invalid")
    descriptor = os.open(path, os.O_WRONLY | os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW | os.O_CLOEXEC, 0o600)
    try:
        with os.fdopen(descriptor, "wb", closefd=False) as stream:
            stream.write(raw)
            stream.flush()
            os.fsync(stream.fileno())
    except BaseException:
        try:
            path.unlink()
        except OSError:
            pass
        raise
    finally:
        os.close(descriptor)


def main(argv: list[str] | None = None) -> int:
    args = _parser().parse_args(argv)
    env = os.environ
    profile = _profile_for_command(args.command)
    try:
        consumer = validate_consumer_binding(args, env)
        if (profile is not None and profile.name in {"e61", "r4ed", "rc7", "ra8b", "r2a9", "r893"}
                and args.incident_source_sha != profile.source_sha):
            raise IncidentBaselineError("incident_source_binding_invalid")
        expected_host_tools_sha = (
            profile.verifier_host_tools_sha if profile is not None else HOST_TOOLS_SHA
        )
        if (_SHA_RE.fullmatch(expected_host_tools_sha) is None
                or args.host_tools_sha != expected_host_tools_sha):
            raise IncidentBaselineError("host_tools_generation_invalid")
        if args.command in {"create-proof", "create-f39-proof", "create-e61-proof", "create-r4ed-proof",
                            "create-rc7-proof", "create-ra8b-proof", "create-r2a9-proof", "create-r893-proof"}:
            host, host_raw = _read_closed_json(args.host_proof_path, max_bytes=16_384)
            if host_raw != _canonical(host):
                prefix = f"{profile.name}_" if profile is not None else ""
                raise IncidentBaselineError(f"{prefix}host_proof_not_canonical")
            if profile is None:
                host = validate_host_readonly_proof(host, host_tools_sha=args.host_tools_sha)
            else:
                host = validate_frozen_host_readonly_proof(
                    host, host_tools_sha=args.host_tools_sha, profile=profile,
                )
            active_raw = env.get("ACTIVE_BASELINE_JSON", "")
            if not active_raw or len(active_raw) > 4096:
                prefix = f"{profile.name}_" if profile is not None else ""
                raise IncidentBaselineError(f"{prefix}active_baseline_json_invalid")
            try:
                active = json.loads(active_raw, object_pairs_hook=_unique_object)
            except (UnicodeError, json.JSONDecodeError):
                prefix = f"{profile.name}_" if profile is not None else ""
                raise IncidentBaselineError(f"{prefix}active_baseline_json_invalid") from None
            if profile is None:
                validate_active_baseline(active, host)
                incident = authenticate_incident_and_build_fields(
                    env, host, hashlib.sha256(host_raw).hexdigest(),
                )
                proof = validate_proof(build_proof(consumer, incident), consumer)
            else:
                validate_frozen_active_baseline(active, host, profile=profile)
                incident = authenticate_frozen_incident_and_build_fields(
                    env, host, hashlib.sha256(host_raw).hexdigest(), profile=profile,
                )
                proof = validate_frozen_proof(
                    build_frozen_proof(consumer, incident, profile=profile),
                    consumer, profile=profile,
                )
            encoded = _canonical(proof)
            if len(encoded) > MAX_PROOF_BYTES:
                prefix = f"{profile.name}_" if profile is not None else ""
                raise IncidentBaselineError(f"{prefix}proof_oversized")
            _atomic_private_write(args.output, encoded)
        elif args.command == "verify-proof-artifact":
            _verify_current_artifact(args, consumer, env)
        else:
            if profile is None:
                raise IncidentBaselineError("proof_profile_invalid")
            _verify_frozen_current_artifact(args, consumer, env, profile=profile)
        print(
            f"{profile.name} incident baseline proof authenticated"
            if profile is not None else "incident baseline proof authenticated"
        )
        return 0
    except (IncidentBaselineError, BackupProofError, ReceiptError, OSError, ValueError, TypeError, KeyError, zipfile.BadZipFile):
        prefix = f"{profile.name} " if profile is not None else ""
        print(f"{prefix}incident baseline proof refused: exact_binding", file=sys.stderr)
        return 1


if __name__ == "__main__":
    raise SystemExit(main())
