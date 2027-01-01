#!/usr/bin/env python3
"""Validate the live baseline identity and bind its exact release provenance.

This command is part of the trusted sealer and is run from the exact
workflow target checkout with Python isolated mode and bytecode disabled.
It treats downloaded release archives as data only.
"""

import hashlib
import json
import os
import re
import subprocess
import stat
import sys
from pathlib import Path
sys.path.insert(0, str(Path.cwd() / "target-source/platform"))
from tools.platform_p9_predecessor_attestation import (
    validate_predecessor_proof,
)
from tools.platform_p12_predecessor_attestation import (
    classify_predecessor_identity as classify_p12_predecessor,
    validate_predecessor_proof as validate_p12_predecessor_proof,
)
from tools.platform_incident_deploy_baseline import (
    E61_INCIDENT_KEYS, IncidentBaselineError, load_r2a9_predecessor,
    load_r4ed_predecessor, load_r893_predecessor, load_ra8b_predecessor, load_rc7_predecessor,
)
(active_raw, github_output, workflow_mode, incident_proof_path,
 incident_proof_authenticated, incident_proof_sha256, target_sha, consumer_run_id,
 consumer_run_attempt, security_run_id, security_run_attempt,
 autodeploy_run_id, autodeploy_run_attempt, host_tools_sha,
 f39_proof_path, f39_proof_authenticated, f39_proof_sha256,
 e61_proof_path, e61_proof_authenticated, e61_proof_sha256) = sys.argv[1:]
def unique_object(pairs):
    value = {}
    for key, item in pairs:
        if key in value:
            raise ValueError("duplicate key")
        value[key] = item
    return value
try:
    value = json.loads(active_raw, object_pairs_hook=unique_object)
except (TypeError, ValueError, json.JSONDecodeError):
    raise SystemExit("active baseline identity is malformed") from None
expected = {"schema", "source_sha", "release_slug", "release_json_sha256",
            "current_link_dev", "current_link_ino", "release_dev", "release_ino",
            "pending_operation"}
if (not isinstance(value, dict) or set(value) != expected
        or type(value.get("schema")) is not int or value["schema"] != 1
        or value.get("pending_operation") is not False
        or not re.fullmatch(r"[0-9a-f]{40}", str(value.get("source_sha", "")))
        or not re.fullmatch(r"[0-9a-f]{64}", str(value.get("release_json_sha256", "")))):
    raise SystemExit("active baseline identity is malformed")
match = re.fullmatch(r"gha-([1-9][0-9]{0,31})-([1-9][0-9]{0,31})-([0-9a-f]{12})",
                     str(value.get("release_slug", "")))
if match is None or match.group(3) != value["source_sha"][:12]:
    raise SystemExit("active baseline release origin is malformed")
try:
    consumer = {
        "target_sha": target_sha, "deploy_run_id": consumer_run_id,
        "deploy_run_attempt": consumer_run_attempt, "security_run_id": security_run_id,
        "security_run_attempt": security_run_attempt, "autodeploy_run_id": autodeploy_run_id,
        "autodeploy_run_attempt": autodeploy_run_attempt,
    }
    r4ed_incident = load_r4ed_predecessor(
        value, consumer, env=os.environ, mode=workflow_mode, host_tools_sha=host_tools_sha,
    )
    ra8b_incident = load_ra8b_predecessor(
        value, consumer, env=os.environ, mode=workflow_mode, host_tools_sha=host_tools_sha,
    )
    r2a9_incident = load_r2a9_predecessor(
        value, consumer, env=os.environ, mode=workflow_mode, host_tools_sha=host_tools_sha,
    )
    r893_incident = load_r893_predecessor(
        value, consumer, env=os.environ, mode=workflow_mode, host_tools_sha=host_tools_sha,
    )
    rc7_incident = load_rc7_predecessor(
        value, consumer, env=os.environ, mode=workflow_mode, host_tools_sha=host_tools_sha,
    )
    if any(item is not None for item in (r4ed_incident, rc7_incident, ra8b_incident, r2a9_incident, r893_incident)):
        ancestry = subprocess.run(
            ["git", "-C", str(Path.cwd() / "target-source"), "rev-list",
             "--first-parent", "--max-count=8193", target_sha],
            check=True, capture_output=True, text=True, encoding="ascii", timeout=20,
        ).stdout.splitlines()
        if (len(ancestry) > 8192 or not ancestry or ancestry[0] != target_sha
                or value["source_sha"] not in ancestry[1:]):
            if ra8b_incident is not None:
                raise IncidentBaselineError("ra8b_first_parent_invalid")
            if r2a9_incident is not None:
                raise IncidentBaselineError("r2a9_first_parent_invalid")
            if r893_incident is not None:
                raise IncidentBaselineError("r893_first_parent_invalid")
            if rc7_incident is not None:
                raise IncidentBaselineError("rc7_first_parent_invalid")
            raise IncidentBaselineError("r4ed_first_parent_invalid")
except (ValueError, OSError, RuntimeError, subprocess.SubprocessError):
    raise SystemExit("exact recovered predecessor proof is invalid or out of scope") from None
predecessor = classify_p12_predecessor(value)
is_incident = predecessor == "p1"
is_p9 = predecessor == "p9"
is_p12 = predecessor == "p12"
f39_source = "f39fc992c2b7279b4debf162111f9e2db16dad27"
f39_slug = "gha-50444038280-1-f39fc992c2b7"
is_f39 = value["source_sha"] == f39_source or value["release_slug"] == f39_slug
f39_incident = None
if is_f39:
    if (workflow_mode != "deploy" or value["source_sha"] != f39_source
            or value["release_slug"] != f39_slug
            or f39_proof_authenticated != "true"):
        raise SystemExit("exact f39 baseline proof is missing or out of scope")
    proof_path = Path(f39_proof_path)
    try:
        before = proof_path.lstat()
        if (not stat.S_ISREG(before.st_mode) or proof_path.is_symlink()
                or before.st_uid != os.getuid() or before.st_nlink != 1
                or stat.S_IMODE(before.st_mode) != 0o600 or before.st_size > 32768):
            raise ValueError
        descriptor = os.open(proof_path, os.O_RDONLY | os.O_NOFOLLOW | os.O_CLOEXEC)
        try:
            with os.fdopen(descriptor, "rb", closefd=False) as proof_stream:
                opened = os.fstat(descriptor)
                if (opened.st_dev, opened.st_ino, opened.st_size) != (
                        before.st_dev, before.st_ino, before.st_size):
                    raise ValueError
                proof_raw = proof_stream.read(32769)
                after = os.fstat(descriptor)
        finally:
            os.close(descriptor)
        if (len(proof_raw) != before.st_size or len(proof_raw) > 32768
                or (after.st_dev, after.st_ino, after.st_size, after.st_mtime_ns, after.st_ctime_ns)
                != (opened.st_dev, opened.st_ino, opened.st_size, opened.st_mtime_ns, opened.st_ctime_ns)):
            raise ValueError
        proof = json.loads(proof_raw.decode("ascii"), object_pairs_hook=unique_object)
    except (OSError, UnicodeError, json.JSONDecodeError, ValueError):
        raise SystemExit("exact f39 baseline proof file is invalid") from None
    if (re.fullmatch(r"[0-9a-f]{64}", f39_proof_sha256) is None
            or hashlib.sha256(proof_raw).hexdigest() != f39_proof_sha256):
        raise SystemExit("exact f39 baseline proof changed after authentication")
    consumer_keys = {
        "target_sha", "deploy_run_id", "deploy_run_attempt",
        "security_run_id", "security_run_attempt",
        "autodeploy_run_id", "autodeploy_run_attempt",
    }
    incident_keys = {
        "source_sha", "release_slug", "deploy_run_id", "deploy_run_attempt",
        "failed_job_id", "failed_step", "security_run_id", "security_run_attempt",
        "classifier_manifest_digest", "classifier_artifact_id", "classifier_artifact_digest",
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
        "previous_source_sha", "previous_release_slug", "previous_release_artifact_id",
        "previous_release_artifact_digest", "baseline_archive_sha256",
        "baseline_release_json_sha256",
        "baseline_receipt_sha256", "baseline_compatibility_receipt_sha256",
        "candidate_receipt_sha256", "candidate_unit_config_sha256",
        "opened_receipt_sha256", "host_proof_sha256", "host_readonly_output_sha256",
    }
    if (not isinstance(proof, dict)
            or set(proof) != {"schema", "kind", "purpose", "consumer", "incident"}
            or type(proof.get("schema")) is not int or proof["schema"] != 1
            or proof.get("kind") != "platform-incident-active-baseline-f39-input"
            or proof.get("purpose") != "baseline_artifact_authentication_only"
            or proof_raw != (json.dumps(proof, ensure_ascii=True, sort_keys=True,
                                        separators=(",", ":")) + "\n").encode("ascii")):
        raise SystemExit("exact f39 baseline proof schema is invalid")
    consumer = proof.get("consumer")
    incident = proof.get("incident")
    consumer_expected = {
        "target_sha": target_sha,
        "deploy_run_id": consumer_run_id,
        "deploy_run_attempt": consumer_run_attempt,
        "security_run_id": security_run_id,
        "security_run_attempt": security_run_attempt,
        "autodeploy_run_id": autodeploy_run_id,
        "autodeploy_run_attempt": autodeploy_run_attempt,
    }
    if (not isinstance(consumer, dict) or set(consumer) != consumer_keys
            or consumer != consumer_expected or not isinstance(incident, dict)
            or set(incident) != incident_keys):
        raise SystemExit("exact f39 baseline proof binding is invalid")
    if (incident.get("source_sha") != f39_source
            or incident.get("release_slug") != f39_slug
            or incident.get("deploy_run_id") != "50444038280"
            or incident.get("deploy_run_attempt") != "1"
            or incident.get("failed_job_id") != "155649688829"
            or incident.get("failed_step") != "Run production preflight or deployment"
            or incident.get("security_run_id") != "50442532009"
            or incident.get("security_run_attempt") != "1"
            or incident.get("host_tools_sha") != "5bb288d96229b04415ebce99ecc2f91b137e5fb8"
            or incident.get("actual_deployment_receipt_absent") != "true"
            or incident.get("previous_source_sha") != "9ba1ff0dd89f4bcd3dc12f8899d7b6b56f55bc25"
            or incident.get("previous_release_slug") != "gha-50434620524-1-9ba1ff0dd89f"
            or incident.get("release_json_sha256") != value["release_json_sha256"]
            or re.fullmatch(r"[1-9][0-9]{0,31}", str(incident.get("release_artifact_id", ""))) is None
            or re.fullmatch(r"sha256:[0-9a-f]{64}", str(incident.get("release_artifact_digest", ""))) is None
            or re.fullmatch(r"[0-9a-f]{64}", str(incident.get("release_archive_sha256", ""))) is None
            or re.fullmatch(r"[0-9a-f]{64}", str(incident.get("release_json_sha256", ""))) is None
            or re.fullmatch(r"[0-9a-f]{64}", str(incident.get("host_readonly_output_sha256", ""))) is None):
        raise SystemExit("exact f39 baseline proof does not bind the active release")
    f39_incident = incident
elif f39_proof_authenticated or f39_proof_sha256 or Path(f39_proof_path).exists():
    raise SystemExit("f39 baseline proof is not allowed for this active release")
e61_source = "1e61fea42e5dc92bae6f8b101ec3bfa0eef654a8"
e61_slug = "gha-50467095394-1-1e61fea42e5d"
is_e61 = value["source_sha"] == e61_source or value["release_slug"] == e61_slug
e61_incident = None
if is_e61:
    if (workflow_mode != "deploy" or value["source_sha"] != e61_source
            or value["release_slug"] != e61_slug
            or e61_proof_authenticated != "true"
            or is_incident or is_p9 or is_p12 or is_f39):
        raise SystemExit("exact 1e61 predecessor proof is missing or out of scope")
    proof_path = Path(e61_proof_path)
    try:
        before = proof_path.lstat()
        if (not stat.S_ISREG(before.st_mode) or proof_path.is_symlink()
                or before.st_uid != os.getuid() or before.st_nlink != 1
                or stat.S_IMODE(before.st_mode) != 0o600 or before.st_size > 32768):
            raise ValueError
        descriptor = os.open(proof_path, os.O_RDONLY | os.O_NOFOLLOW | os.O_CLOEXEC)
        try:
            with os.fdopen(descriptor, "rb", closefd=False) as proof_stream:
                opened = os.fstat(descriptor)
                if (opened.st_dev, opened.st_ino, opened.st_size) != (
                        before.st_dev, before.st_ino, before.st_size):
                    raise ValueError
                proof_raw = proof_stream.read(32769)
                after = os.fstat(descriptor)
        finally:
            os.close(descriptor)
        if (len(proof_raw) != before.st_size or len(proof_raw) > 32768
                or (after.st_dev, after.st_ino, after.st_size, after.st_mtime_ns, after.st_ctime_ns)
                != (opened.st_dev, opened.st_ino, opened.st_size, opened.st_mtime_ns, opened.st_ctime_ns)):
            raise ValueError
        proof = json.loads(proof_raw.decode("ascii"), object_pairs_hook=unique_object)
    except (OSError, UnicodeError, json.JSONDecodeError, ValueError):
        raise SystemExit("exact 1e61 predecessor proof file is invalid") from None
    if (re.fullmatch(r"[0-9a-f]{64}", e61_proof_sha256) is None
            or hashlib.sha256(proof_raw).hexdigest() != e61_proof_sha256):
        raise SystemExit("exact 1e61 predecessor proof changed after authentication")
    consumer_keys = {
        "target_sha", "deploy_run_id", "deploy_run_attempt",
        "security_run_id", "security_run_attempt",
        "autodeploy_run_id", "autodeploy_run_attempt",
    }
    consumer_expected = {
        "target_sha": target_sha,
        "deploy_run_id": consumer_run_id,
        "deploy_run_attempt": consumer_run_attempt,
        "security_run_id": security_run_id,
        "security_run_attempt": security_run_attempt,
        "autodeploy_run_id": autodeploy_run_id,
        "autodeploy_run_attempt": autodeploy_run_attempt,
    }
    incident = proof.get("incident") if isinstance(proof, dict) else None
    if (not isinstance(proof, dict)
            or set(proof) != {"schema", "kind", "purpose", "consumer", "incident"}
            or type(proof.get("schema")) is not int or proof["schema"] != 1
            or proof.get("kind") != "platform-incident-active-baseline-e61-input"
            or proof.get("purpose") != "baseline_artifact_authentication_only"
            or proof_raw != (json.dumps(proof, ensure_ascii=True, sort_keys=True,
                                        separators=(",", ":")) + "\n").encode("ascii")):
        raise SystemExit("exact 1e61 predecessor proof schema is invalid")
    consumer = proof.get("consumer")
    if (not isinstance(consumer, dict) or set(consumer) != consumer_keys
            or consumer != consumer_expected or not isinstance(incident, dict)
            or set(incident) != E61_INCIDENT_KEYS):
        raise SystemExit("exact 1e61 predecessor proof binding is invalid")
    if (incident.get("source_sha") != e61_source
            or incident.get("release_slug") != e61_slug
            or incident.get("deploy_run_id") != "50467095394"
            or incident.get("deploy_run_attempt") != "1"
            or incident.get("failed_job_id") != "155721663778"
            or incident.get("failed_step") != "Run production preflight or deployment"
            or incident.get("security_run_id") != "50465751540"
            or incident.get("security_run_attempt") != "1"
            or incident.get("autodeploy_run_id") != "50466921065"
            or incident.get("autodeploy_run_attempt") != "1"
            or incident.get("backup_run_id") != "50466948046"
            or incident.get("backup_run_attempt") != "1"
            or incident.get("backup_artifact_id") != "17301895087"
            or incident.get("backup_artifact_digest") != "sha256:ef21d7d85f9f99cd88371cfbf1b3716e0a603987e0f8fc1309ebac9de1565ac1"
            or incident.get("actual_deployment_receipt_absent") != "true"
            or incident.get("host_tools_sha") != "5bb288d96229b04415ebce99ecc2f91b137e5fb8"
            or incident.get("verifier_host_tools_sha") != host_tools_sha
            or incident.get("f39_baseline_proof_artifact_id") != "17301352546"
            or incident.get("f39_baseline_proof_artifact_digest") != "sha256:67db72c6a06c384ddb7dd361764c764fda748f4d0dae71da30a50f778b15de29"
            or incident.get("release_artifact_id") != "17301317550"
            or incident.get("release_artifact_digest") != "sha256:7c910014aef08291569a91c51a0aaa9390bd2a75c68d8c8f458f052b70887623"
            or incident.get("previous_source_sha") != "f39fc992c2b7279b4debf162111f9e2db16dad27"
            or incident.get("previous_release_slug") != "gha-50444038280-1-f39fc992c2b7"
            or incident.get("previous_release_artifact_id") != "17292002078"
            or incident.get("previous_release_artifact_digest") != "sha256:4513a2bef1959d442c10dfa91c7d87107adfd9f9cfbe310bbcba97309db1fb5f"
            or incident.get("release_json_sha256") != value["release_json_sha256"]
            or re.fullmatch(r"[1-9][0-9]{0,31}", str(incident.get("release_artifact_id", ""))) is None
            or re.fullmatch(r"sha256:[0-9a-f]{64}", str(incident.get("release_artifact_digest", ""))) is None
            or re.fullmatch(r"[0-9a-f]{64}", str(incident.get("release_archive_sha256", ""))) is None
            or re.fullmatch(r"[0-9a-f]{64}", str(incident.get("release_json_sha256", ""))) is None
            or re.fullmatch(r"[0-9a-f]{64}", str(incident.get("host_readonly_output_sha256", ""))) is None):
        raise SystemExit("exact 1e61 predecessor proof does not bind the active release")
    e61_incident = incident
elif e61_proof_authenticated or e61_proof_sha256 or Path(e61_proof_path).exists():
    raise SystemExit("1e61 predecessor proof is not allowed for this active release")
deploy_incident_source = "3d318f1f52e6f8b8bc0134d33690259881d620fe"
deploy_incident_slug = "gha-50394990144-1-3d318f1f52e6"
is_deploy_incident = (
    value["source_sha"] == deploy_incident_source
    or value["release_slug"] == deploy_incident_slug
)
deploy_incident = None
if is_deploy_incident:
    if (
        workflow_mode != "deploy"
        or value["source_sha"] != deploy_incident_source
        or value["release_slug"] != deploy_incident_slug
        or incident_proof_authenticated != "true"
        or is_f39
    ):
        raise SystemExit("exact 3d incident baseline proof is missing or out of scope")
    proof_path = Path(incident_proof_path)
    try:
        before = proof_path.lstat()
        if (not stat.S_ISREG(before.st_mode) or proof_path.is_symlink()
                or before.st_uid != os.getuid() or before.st_nlink != 1
                or stat.S_IMODE(before.st_mode) != 0o600 or before.st_size > 32768):
            raise ValueError
        descriptor = os.open(proof_path, os.O_RDONLY | os.O_NOFOLLOW | os.O_CLOEXEC)
        with os.fdopen(descriptor, "rb", closefd=False) as proof_stream:
            opened = os.fstat(descriptor)
            if (opened.st_dev, opened.st_ino, opened.st_size) != (
                    before.st_dev, before.st_ino, before.st_size):
                raise ValueError
            proof_raw = proof_stream.read(32769)
            after = os.fstat(descriptor)
        os.close(descriptor)
        if (len(proof_raw) != before.st_size or len(proof_raw) > 32768
                or (after.st_dev, after.st_ino, after.st_size, after.st_mtime_ns, after.st_ctime_ns)
                != (opened.st_dev, opened.st_ino, opened.st_size, opened.st_mtime_ns, opened.st_ctime_ns)):
            raise ValueError
        proof = json.loads(proof_raw.decode("ascii"), object_pairs_hook=unique_object)
    except (OSError, UnicodeError, json.JSONDecodeError, ValueError):
        raise SystemExit("exact 3d incident baseline proof file is invalid") from None
    if (re.fullmatch(r"[0-9a-f]{64}", incident_proof_sha256) is None
            or hashlib.sha256(proof_raw).hexdigest() != incident_proof_sha256):
        raise SystemExit("exact 3d incident baseline proof changed after authentication")
    proof_top = {"schema", "kind", "purpose", "consumer", "incident"}
    consumer_keys = {
        "target_sha", "deploy_run_id", "deploy_run_attempt",
        "security_run_id", "security_run_attempt",
        "autodeploy_run_id", "autodeploy_run_attempt",
    }
    incident_keys = {
        "source_sha", "release_slug", "deploy_run_id", "deploy_run_attempt",
        "failed_job_id", "failed_step", "security_run_id", "security_run_attempt",
        "classifier_manifest_digest", "backup_run_id", "backup_run_attempt",
        "backup_artifact_id", "backup_artifact_digest", "backup_receipt_sha256",
        "autodeploy_run_id", "autodeploy_run_attempt", "release_artifact_id",
        "release_artifact_digest", "release_archive_sha256", "release_json_sha256",
        "actual_receipt_artifact_id", "actual_receipt_artifact_digest",
        "actual_receipt_sha256", "host_tools_sha", "host_tools_handoff_artifact_id",
        "host_tools_handoff_artifact_digest", "host_readonly_output_sha256",
    }
    if (not isinstance(proof, dict) or set(proof) != proof_top
            or type(proof.get("schema")) is not int or proof["schema"] != 1
            or proof.get("kind") != "platform-incident-active-baseline-input"
            or proof.get("purpose") != "baseline_artifact_authentication_only"
            or proof_raw != (json.dumps(proof, ensure_ascii=True, sort_keys=True,
                                        separators=(",", ":")) + "\n").encode("ascii")):
        raise SystemExit("exact 3d incident baseline proof schema is invalid")
    consumer = proof.get("consumer")
    incident = proof.get("incident")
    consumer_expected = {
        "target_sha": target_sha,
        "deploy_run_id": consumer_run_id,
        "deploy_run_attempt": consumer_run_attempt,
        "security_run_id": security_run_id,
        "security_run_attempt": security_run_attempt,
        "autodeploy_run_id": autodeploy_run_id,
        "autodeploy_run_attempt": autodeploy_run_attempt,
    }
    if (not isinstance(consumer, dict) or set(consumer) != consumer_keys
            or consumer != consumer_expected or not isinstance(incident, dict)
            or set(incident) != incident_keys):
        raise SystemExit("exact 3d incident baseline proof binding is invalid")
    if (incident.get("source_sha") != deploy_incident_source
            or incident.get("release_slug") != deploy_incident_slug
            or incident.get("deploy_run_id") != "50394990144"
            or incident.get("deploy_run_attempt") != "1"
            or re.fullmatch(r"[1-9][0-9]{0,31}", str(incident.get("failed_job_id", ""))) is None
            or incident.get("failed_step") != "Validate actual-deployment handoff outputs"
            or incident.get("host_tools_sha") != "5bb288d96229b04415ebce99ecc2f91b137e5fb8"
            or incident.get("release_json_sha256") != value["release_json_sha256"]
            or re.fullmatch(r"[1-9][0-9]{0,31}", str(incident.get("release_artifact_id", ""))) is None
            or re.fullmatch(r"sha256:[0-9a-f]{64}", str(incident.get("release_artifact_digest", ""))) is None
            or re.fullmatch(r"[0-9a-f]{64}", str(incident.get("release_archive_sha256", ""))) is None
            or re.fullmatch(r"[0-9a-f]{64}", str(incident.get("release_json_sha256", ""))) is None
            or re.fullmatch(r"[0-9a-f]{64}", str(incident.get("host_readonly_output_sha256", ""))) is None):
        raise SystemExit("exact 3d incident baseline proof does not bind the active release")
    deploy_incident = incident
proof_raw = os.environ.get("BASELINE_PREDECESSOR_PROOF_JSON", "")
if is_incident:
    incident_source = "1b3b150bd0b6ff2f68b5a78e05b15715ed9ab91c"
    incident_slug = "gha-49409072065-1-1b3b150bd0b6"
    proof_expected = {
        "schema": 1,
        "status": "committed_host_predecessor",
        "source_sha": incident_source,
        "release_slug": incident_slug,
        "release_json_sha256": "97939583340f031fcc605df8a52da46d628880967f703bfd9546040ec0d7012c",
        "archive_sha256": "9d6a544832c716ab78d6dd9b9f11fd8abff6eec68cb207f14904608674cd859a",
        "outer_artifact_id": "16818251297",
        "outer_artifact_digest": "sha256:ecbe8c39a84ead0b97473e00aac4d8c9e33959ca236792be985f58a603476276",
        "candidate_receipt_sha256": "b31f603a324626a2b235af1908e07d6b8489ea83858307373b1e96f5f80ae551",
        "security_provenance_digest": "f359012e7c493731dbd879f3cd96cc5a4a49de06e684e73f7aa087dad759a053",
        "security_run_id": "49398653773",
        "security_run_attempt": "1",
        "baseline_source_sha": "e587696c3e320ae32484d5b3ba826b94745af5ec",
        "baseline_release_slug": "gha-46333083805-1-e587696c3e32",
        "baseline_archive_sha256": "8f79ea09cd5fdda5cae0f812fa7ded6a5ede7d03893037dc1b6112a63e0610c2",
        "baseline_receipt_sha256": "e256345f8bc63fa8401ecafff493f264fcf066b9c5d04b04b9072da0187846af",
        "baseline_compatibility_receipt_sha256": "1146294007f76f94da0a2775c7fc5ba0e2eb6d1b26275cad0756f934ec80b5a5",
        "operation_id": "a66c62d212cbd491444f5b39f6fc9746",
        "gate_closed_unix_ns": 1797288447228932385,
        "gate_opened_unix_ns": 1797288589189726593,
        "closed_receipt_sha256": "4bb20215b1e4cadc866e2e80763518ea024ee3b881e33be7e8cfb6e8f7ff9aa7",
        "opened_receipt_sha256": "c354b79db74d171b7abe107176c8fea2ab0c857095f1c8738eb7aecea6f0bd78",
        "stage_receipt_sha256": "4539c44c2dc1ea6ba68d979828d352f043d30a9cdffbb38adb036913a5c2cf9d",
        "host_proof_sha256": "06302a43bb0248affe01d538c2faa13c470065c03b463dc193cd377f7423c965",
        "preopen_smoke_sha256": "867cac23dc350a0bd995201caf9276532c92ff32f094b4d258d9b0ea96339dcf",
        "host_checks_passed": 14,
        "preopen_checks_passed": 33,
        "transaction_pending": False,
        "deploy_workflow_conclusion_attested": False,
        "historical_closed_receipt_preimage_available": False,
        "historical_candidate_unit_config_sha256": "60340eaf8b124be7e071251bc54b2b97955db1a5cb55dbba7d96a5dc937b6299",
        "historical_candidate_unit_config_reproducible": False,
        "current_candidate_unit_config_sha256": "d9f28bafd37c4a5abbf8e74fdb4aa00159a41c072450cb8f86f88c3eeb4b1c69",
        "current_candidate_unit_config_validated": True,
        "current_candidate_unit_config_policy": "stable-config-v2",
        "current_candidate_unit_config_host_tools_sha": "968017b49ddbd8b7acef64ab3cb6a94fc18b2c98",
    }
    try:
        proof = json.loads(proof_raw)
    except (TypeError, ValueError):
        raise SystemExit("fixed P host-predecessor proof is missing or malformed") from None
    if (
        not isinstance(proof, dict)
        or set(proof) != set(proof_expected)
        or type(proof.get("schema")) is not int
        or type(proof.get("gate_closed_unix_ns")) is not int
        or type(proof.get("gate_opened_unix_ns")) is not int
        or type(proof.get("host_checks_passed")) is not int
        or type(proof.get("preopen_checks_passed")) is not int
        or any(type(proof.get(name)) is not str for name in set(proof_expected) - {
            "schema", "gate_closed_unix_ns", "gate_opened_unix_ns",
            "host_checks_passed", "preopen_checks_passed", "transaction_pending",
            "deploy_workflow_conclusion_attested", "historical_closed_receipt_preimage_available",
            "historical_candidate_unit_config_reproducible",
            "current_candidate_unit_config_validated",
        })
        or any(type(proof.get(name)) is not bool for name in (
            "transaction_pending", "deploy_workflow_conclusion_attested",
            "historical_closed_receipt_preimage_available",
            "historical_candidate_unit_config_reproducible",
            "current_candidate_unit_config_validated",
        ))
        or proof != proof_expected
        or proof_raw != json.dumps(proof, ensure_ascii=True, sort_keys=True, separators=(",", ":"))
        or value["source_sha"] != proof["source_sha"]
        or value["release_slug"] != proof["release_slug"]
        or value["release_json_sha256"] != proof["release_json_sha256"]
    ):
        raise SystemExit("fixed P host-predecessor proof does not bind the active identity")
elif is_p9:
    try:
        validate_predecessor_proof(proof_raw, value)
    except (TypeError, ValueError):
        raise SystemExit("exact P9 C17/C19 host predecessor proof is missing or invalid") from None
elif is_p12:
    try:
        recovery_binding = json.loads(
            os.environ.get("P12_PREDECESSOR_RECOVERY_BINDING_JSON", "")
        )
        ancestry = subprocess.run(
            ["git", "-C", str(Path.cwd() / "target-source"), "rev-list",
             "--first-parent", "--max-count=8193", os.environ["TARGET_SHA"]],
            check=True, capture_output=True, text=True, encoding="ascii",
        ).stdout.splitlines()
        validate_p12_predecessor_proof(
            proof_raw, value,
            target_sha=os.environ["TARGET_SHA"],
            first_parent_shas=ancestry,
            expected_recovery_binding=recovery_binding,
        )
    except (KeyError, OSError, subprocess.CalledProcessError, TypeError, ValueError):
        raise SystemExit("exact P12 failed-deploy and signed-recovery proof is missing or invalid") from None
elif proof_raw:
    raise SystemExit("host-predecessor proof is not allowed for an ordinary baseline")
with Path(github_output).open("a", encoding="utf-8") as output:
    for key, item in (("source_sha", value["source_sha"]),
                      ("release_slug", value["release_slug"]),
                      ("release_json_sha256", value["release_json_sha256"]),
                      ("run_id", match.group(1)), ("run_attempt", match.group(2)),
                      ("incident_predecessor", "true" if is_incident else "false"),
                      ("p9_predecessor", "true" if is_p9 else "false"),
                      ("p12_predecessor", "true" if is_p12 else "false"),
                      ("f39_predecessor", "true" if f39_incident is not None else "false"),
                      ("f39_release_artifact_id", f39_incident["release_artifact_id"] if f39_incident else ""),
                      ("f39_release_artifact_digest", f39_incident["release_artifact_digest"] if f39_incident else ""),
                      ("f39_release_archive_sha256", f39_incident["release_archive_sha256"] if f39_incident else ""),
                      ("f39_release_json_sha256", f39_incident["release_json_sha256"] if f39_incident else ""),
                      ("ra8b_predecessor", "true" if ra8b_incident is not None else "false"),
                      ("ra8b_release_artifact_id", ra8b_incident["release_artifact_id"] if ra8b_incident else ""),
                      ("ra8b_release_archive_sha256", ra8b_incident["release_archive_sha256"] if ra8b_incident else ""),
                      ("r2a9_predecessor", "true" if r2a9_incident is not None else "false"),
                      ("r2a9_release_artifact_id", r2a9_incident["release_artifact_id"] if r2a9_incident else ""),
                      ("r2a9_release_archive_sha256", r2a9_incident["release_archive_sha256"] if r2a9_incident else ""),
                      ("r893_predecessor", "true" if r893_incident is not None else "false"),
                      ("r893_release_artifact_id", r893_incident["release_artifact_id"] if r893_incident else ""),
                      ("r893_release_archive_sha256", r893_incident["release_archive_sha256"] if r893_incident else ""),
                      ("rc7_predecessor", "true" if rc7_incident is not None else "false"),
                      ("rc7_release_artifact_id", rc7_incident["release_artifact_id"] if rc7_incident else ""),
                      ("rc7_release_archive_sha256", rc7_incident["release_archive_sha256"] if rc7_incident else ""),
                      ("r4ed_predecessor", "true" if r4ed_incident is not None else "false"),
                      ("r4ed_release_artifact_id", r4ed_incident["release_artifact_id"] if r4ed_incident else ""),
                      ("r4ed_release_archive_sha256", r4ed_incident["release_archive_sha256"] if r4ed_incident else ""),
                      ("e61_predecessor", "true" if e61_incident is not None else "false"),
                      ("e61_release_artifact_id", e61_incident["release_artifact_id"] if e61_incident else ""),
                      ("e61_release_artifact_digest", e61_incident["release_artifact_digest"] if e61_incident else ""),
                      ("e61_release_archive_sha256", e61_incident["release_archive_sha256"] if e61_incident else ""),
                      ("e61_release_json_sha256", e61_incident["release_json_sha256"] if e61_incident else ""),
                      ("deploy_incident_predecessor", "true" if deploy_incident is not None else "false"),
                      ("incident_release_artifact_id", deploy_incident["release_artifact_id"] if deploy_incident else ""),
                      ("incident_release_artifact_digest", deploy_incident["release_artifact_digest"] if deploy_incident else ""),
                      ("incident_release_archive_sha256", deploy_incident["release_archive_sha256"] if deploy_incident else ""),
                      ("incident_release_json_sha256", deploy_incident["release_json_sha256"] if deploy_incident else ""),
                      ("incident_failed_job_id", deploy_incident["failed_job_id"] if deploy_incident else ""),
                      ("incident_failed_step", deploy_incident["failed_step"] if deploy_incident else "")):
        output.write(f"{key}={item}\n")
