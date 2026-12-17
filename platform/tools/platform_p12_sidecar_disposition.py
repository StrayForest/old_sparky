#!/usr/bin/env python3
"""Create the closed public receipt for the exact P12 sidecar disposition."""

from __future__ import annotations

import json
import os
import re
import sys
from pathlib import Path

P12 = {
    "source_sha": "58834e2eb0c37330e61b5fdab78aac9f7a1d539e",
    "deploy_run_id": "49951423152",
    "deploy_run_attempt": "1",
    "release_slug": "gha-49951423152-1-58834e2eb0c3",
    "install_operation_id": "4dd02fa0361349498db4239059a2a7c6",
    "gate_operation_id": "bb80a1d6b8b925d5d1f9454991e9e392",
    "observed_pre_resume_transaction_sha256": "ca7017db7ef1b055b8a22709cc067af360e025f75f325ad16d9ae397f1bf9b35",
    "sidecar_sha256": "7592bf30f522dd5ad0cdcc8dba0a99a73c16f4e31e16aa924dda307a93f11487",
}
FIELDS = (
    "schema kind status write_performed reason action source_sha deploy_run_id deploy_run_attempt release_slug "
    "install_operation_id gate_operation_id observed_pre_resume_transaction_sha256 sidecar_sha256 disposition_sha256 "
    "recovery_source_sha recovery_run_id recovery_run_attempt confirmation security_run_id security_run_attempt recovery_build_run_id "
    "recovery_build_run_attempt recovery_build_job_id publisher_run_id publisher_run_attempt publisher_job_id "
    "publisher_bundle_artifact_id publisher_bundle_artifact_sha256 bundle_name bundle_artifact_sha256 "
    "baseline_evidence_artifact_id baseline_evidence_artifact_sha256 baseline_evidence_artifact_name workflow_conclusion_attested"
).split()
MARKER = re.compile(
    r"^RELEASE_SYSTEMD_SIDECAR schema=1 status=(archived|already_archived) write_performed=(true|false) "
    r"reason=committed_p12_resume source_sha=([0-9a-f]{40}) run_id=([1-9][0-9]*) run_attempt=([1-9][0-9]*) "
    r"release_slug=([A-Za-z0-9][A-Za-z0-9._-]{0,179}) recovery_run_id=([1-9][0-9]*) "
    r"recovery_run_attempt=([1-9][0-9]*) install_operation_id=([0-9a-f]{32}) gate_operation_id=([0-9a-f]{32}) "
    r"observed_pre_resume_transaction_sha256=([0-9a-f]{64}) sidecar_sha256=([0-9a-f]{64}) disposition_sha256=([0-9a-f]{64})$"
)


def build_receipt(marker_text: str, provenance: dict[str, str]) -> dict[str, object]:
    lines = [line for line in marker_text.splitlines() if line.startswith("RELEASE_SYSTEMD_SIDECAR ")]
    if len(lines) != 1:
        raise ValueError("expected exactly one sidecar disposition marker")
    match = MARKER.fullmatch(lines[0])
    if not match:
        raise ValueError("sidecar disposition marker is invalid")
    status, write, source, run_id, attempt, slug, recovery_id, recovery_attempt, install, gate, tx, sidecar, digest = match.groups()
    if (status, write) not in (("archived", "true"), ("already_archived", "false")):
        raise ValueError("sidecar disposition status/write pair is invalid")
    observed = dict(zip(("source_sha", "deploy_run_id", "deploy_run_attempt", "release_slug", "install_operation_id", "gate_operation_id", "observed_pre_resume_transaction_sha256", "sidecar_sha256"), (source, run_id, attempt, slug, install, gate, tx, sidecar)))
    if observed != P12:
        raise ValueError("sidecar disposition does not match the fixed P12 identity")
    if set(provenance) != set(FIELDS) - set(P12) - {"schema", "kind", "status", "write_performed", "reason", "disposition_sha256"}:
        raise ValueError("receipt provenance fields are not closed")
    if provenance.get("recovery_run_id") != recovery_id or provenance.get("recovery_run_attempt") != recovery_attempt:
        raise ValueError("recovery run identity does not match marker")
    if re.fullmatch(r"[0-9a-f]{40}", provenance.get("recovery_source_sha", "")) is None:
        raise ValueError("recovery workflow source identity is invalid")
    if provenance.get("action") != "retire_committed_systemd_sidecar" or provenance.get("confirmation") != "RETIRE-P12-COMMITTED-SYSTEMD-SIDECAR":
        raise ValueError("recovery action or confirmation is invalid")
    if provenance.get("workflow_conclusion_attested") != "false":
        raise ValueError("receipt cannot attest workflow conclusion")
    if (re.fullmatch(r"[1-9][0-9]{0,31}", provenance.get("baseline_evidence_artifact_id", "")) is None
            or re.fullmatch(r"[0-9a-f]{64}", provenance.get("baseline_evidence_artifact_sha256", "")) is None
            or provenance.get("baseline_evidence_artifact_name") !=
            f"platform-p12-baseline-evidence-{recovery_id}-{recovery_attempt}"):
        raise ValueError("baseline evidence artifact identity is invalid")
    if not re.fullmatch(r"[0-9a-f]{64}", digest):
        raise ValueError("disposition digest is invalid")
    receipt: dict[str, object] = {"schema": 1, "kind": "platform-p12-sidecar-disposition", "status": status,
        "write_performed": write == "true", "reason": "committed_p12_resume", "action": "retire_committed_systemd_sidecar", **P12,
        "disposition_sha256": digest, **provenance}
    if set(receipt) != set(FIELDS):
        raise ValueError("receipt schema is not closed")
    for key, value in receipt.items():
        if key not in {"schema", "write_performed"} and (not isinstance(value, str) or not value):
            raise ValueError("receipt contains an empty or non-text value")
    return receipt


def main() -> int:
    if len(sys.argv) != 4:
        raise SystemExit("usage: platform_p12_sidecar_disposition.py MARKER_FILE PROVENANCE_JSON OUTPUT")
    marker = Path(sys.argv[1]).read_text(encoding="ascii")
    provenance = json.loads(Path(sys.argv[2]).read_text(encoding="ascii"))
    if not isinstance(provenance, dict) or any(not isinstance(k, str) or not isinstance(v, str) for k, v in provenance.items()):
        raise SystemExit("receipt provenance must be a string map")
    receipt = build_receipt(marker, provenance)
    target = Path(sys.argv[3])
    data = (json.dumps(receipt, sort_keys=True, separators=(",", ":"), ensure_ascii=True) + "\n").encode("ascii")
    fd = os.open(target, os.O_WRONLY | os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW, 0o600)
    with os.fdopen(fd, "wb") as stream:
        stream.write(data)
        stream.flush()
        os.fsync(stream.fileno())
    return 0


if __name__ == "__main__":
    try:
        raise SystemExit(main())
    except (OSError, ValueError, json.JSONDecodeError) as exc:
        raise SystemExit(str(exc)) from exc
