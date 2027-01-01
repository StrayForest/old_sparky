#!/usr/bin/env bash
# Exact-source sealer orchestration. The workflow verifies this file and
# its companion Python tool against the checked-out target commit first.
set -euo pipefail
umask 077
test "$GITHUB_REPOSITORY" = "StrayForest/old_sparky"
test "$GITHUB_SERVER_URL" = "https://github.com"
root="$RUNNER_TEMP/platform-candidate-acceptance/baseline"
install -d -m 700 "$root"
# Bind the recovered profiles to the sealer's private files on this runner.
export RA8B_BASELINE_PROOF_PATH="$RUNNER_TEMP/platform-incident-active-baseline-ra8b/sealed-ra8b-baseline-input.json"
export R2A9_BASELINE_PROOF_PATH="$RUNNER_TEMP/platform-incident-active-baseline-r2a9/sealed-r2a9-baseline-input.json"
export R893_BASELINE_PROOF_PATH="$RUNNER_TEMP/platform-incident-active-baseline-r893/sealed-r893-baseline-input.json"
export RC7_BASELINE_PROOF_PATH="$RUNNER_TEMP/platform-incident-active-baseline-rc7/sealed-rc7-baseline-input.json"
export R4ED_BASELINE_PROOF_PATH="$RUNNER_TEMP/platform-incident-active-baseline-r4ed/sealed-r4ed-baseline-input.json"
/usr/bin/python3 -I -B "$GITHUB_WORKSPACE/target-source/platform/tools/platform_candidate_baseline_materializer.py" \
  "$ACTIVE_BASELINE_JSON" "$GITHUB_OUTPUT" "$WORKFLOW_MODE" \
  "$INCIDENT_BASELINE_PROOF_PATH" "$INCIDENT_BASELINE_PROOF_AUTHENTICATED" \
  "$INCIDENT_BASELINE_PROOF_SHA256" \
  "$TARGET_SHA" "$GITHUB_RUN_ID" "$GITHUB_RUN_ATTEMPT" \
  "$INCIDENT_SECURITY_RUN_ID" "$INCIDENT_SECURITY_RUN_ATTEMPT" \
  "$INCIDENT_AUTODEPLOY_RUN_ID" "$INCIDENT_AUTODEPLOY_RUN_ATTEMPT" \
  "$INCIDENT_HOST_TOOLS_SHA" "$F39_BASELINE_PROOF_PATH" \
  "$F39_BASELINE_PROOF_AUTHENTICATED" "$F39_BASELINE_PROOF_SHA256" \
  "$E61_BASELINE_PROOF_PATH" "$E61_BASELINE_PROOF_AUTHENTICATED" "$E61_BASELINE_PROOF_SHA256"
baseline_run_id="$(sed -n 's/^run_id=//p' "$GITHUB_OUTPUT" | tail -n 1)"
baseline_attempt="$(sed -n 's/^run_attempt=//p' "$GITHUB_OUTPUT" | tail -n 1)"
baseline_sha="$(sed -n 's/^source_sha=//p' "$GITHUB_OUTPUT" | tail -n 1)"
baseline_slug="$(sed -n 's/^release_slug=//p' "$GITHUB_OUTPUT" | tail -n 1)"
baseline_incident="$(sed -n 's/^incident_predecessor=//p' "$GITHUB_OUTPUT" | tail -n 1)"
baseline_p9="$(sed -n 's/^p9_predecessor=//p' "$GITHUB_OUTPUT" | tail -n 1)"
baseline_p12="$(sed -n 's/^p12_predecessor=//p' "$GITHUB_OUTPUT" | tail -n 1)"
baseline_f39="$(sed -n 's/^f39_predecessor=//p' "$GITHUB_OUTPUT" | tail -n 1)"
f39_release_artifact_id="$(sed -n 's/^f39_release_artifact_id=//p' "$GITHUB_OUTPUT" | tail -n 1)"
f39_release_artifact_digest="$(sed -n 's/^f39_release_artifact_digest=//p' "$GITHUB_OUTPUT" | tail -n 1)"
f39_release_archive_sha256="$(sed -n 's/^f39_release_archive_sha256=//p' "$GITHUB_OUTPUT" | tail -n 1)"
f39_release_json_sha256="$(sed -n 's/^f39_release_json_sha256=//p' "$GITHUB_OUTPUT" | tail -n 1)"
baseline_ra8b="$(sed -n 's/^ra8b_predecessor=//p' "$GITHUB_OUTPUT" | tail -n 1)"
ra8b_release_artifact_id="$(sed -n 's/^ra8b_release_artifact_id=//p' "$GITHUB_OUTPUT" | tail -n 1)"
ra8b_release_archive_sha256="$(sed -n 's/^ra8b_release_archive_sha256=//p' "$GITHUB_OUTPUT" | tail -n 1)"
[[ "$baseline_ra8b" =~ ^(true|false)$ ]]
baseline_r2a9="$(sed -n 's/^r2a9_predecessor=//p' "$GITHUB_OUTPUT" | tail -n 1)"
r2a9_release_artifact_id="$(sed -n 's/^r2a9_release_artifact_id=//p' "$GITHUB_OUTPUT" | tail -n 1)"
r2a9_release_archive_sha256="$(sed -n 's/^r2a9_release_archive_sha256=//p' "$GITHUB_OUTPUT" | tail -n 1)"
[[ "$baseline_r2a9" =~ ^(true|false)$ ]]
baseline_r893="$(sed -n 's/^r893_predecessor=//p' "$GITHUB_OUTPUT" | tail -n 1)"
r893_release_artifact_id="$(sed -n 's/^r893_release_artifact_id=//p' "$GITHUB_OUTPUT" | tail -n 1)"
r893_release_archive_sha256="$(sed -n 's/^r893_release_archive_sha256=//p' "$GITHUB_OUTPUT" | tail -n 1)"
[[ "$baseline_r893" =~ ^(true|false)$ ]]
baseline_rc7="$(sed -n 's/^rc7_predecessor=//p' "$GITHUB_OUTPUT" | tail -n 1)"
rc7_release_artifact_id="$(sed -n 's/^rc7_release_artifact_id=//p' "$GITHUB_OUTPUT" | tail -n 1)"
rc7_release_archive_sha256="$(sed -n 's/^rc7_release_archive_sha256=//p' "$GITHUB_OUTPUT" | tail -n 1)"
[[ "$baseline_rc7" =~ ^(true|false)$ ]]
baseline_r4ed="$(sed -n 's/^r4ed_predecessor=//p' "$GITHUB_OUTPUT" | tail -n 1)"
r4ed_release_artifact_id="$(sed -n 's/^r4ed_release_artifact_id=//p' "$GITHUB_OUTPUT" | tail -n 1)"
r4ed_release_archive_sha256="$(sed -n 's/^r4ed_release_archive_sha256=//p' "$GITHUB_OUTPUT" | tail -n 1)"
[[ "$baseline_r4ed" =~ ^(true|false)$ ]]
baseline_e61="$(sed -n 's/^e61_predecessor=//p' "$GITHUB_OUTPUT" | tail -n 1)"
e61_release_artifact_id="$(sed -n 's/^e61_release_artifact_id=//p' "$GITHUB_OUTPUT" | tail -n 1)"
e61_release_artifact_digest="$(sed -n 's/^e61_release_artifact_digest=//p' "$GITHUB_OUTPUT" | tail -n 1)"
e61_release_archive_sha256="$(sed -n 's/^e61_release_archive_sha256=//p' "$GITHUB_OUTPUT" | tail -n 1)"
e61_release_json_sha256="$(sed -n 's/^e61_release_json_sha256=//p' "$GITHUB_OUTPUT" | tail -n 1)"
baseline_deploy_incident="$(sed -n 's/^deploy_incident_predecessor=//p' "$GITHUB_OUTPUT" | tail -n 1)"
incident_release_artifact_id="$(sed -n 's/^incident_release_artifact_id=//p' "$GITHUB_OUTPUT" | tail -n 1)"
incident_release_artifact_digest="$(sed -n 's/^incident_release_artifact_digest=//p' "$GITHUB_OUTPUT" | tail -n 1)"
incident_release_archive_sha256="$(sed -n 's/^incident_release_archive_sha256=//p' "$GITHUB_OUTPUT" | tail -n 1)"
incident_release_json_sha256="$(sed -n 's/^incident_release_json_sha256=//p' "$GITHUB_OUTPUT" | tail -n 1)"
incident_failed_job_id="$(sed -n 's/^incident_failed_job_id=//p' "$GITHUB_OUTPUT" | tail -n 1)"
incident_failed_step="$(sed -n 's/^incident_failed_step=//p' "$GITHUB_OUTPUT" | tail -n 1)"
[[ "$baseline_incident" =~ ^(true|false)$ && "$baseline_p9" =~ ^(true|false)$ && "$baseline_p12" =~ ^(true|false)$ && "$baseline_f39" =~ ^(true|false)$ && "$baseline_e61" =~ ^(true|false)$ ]]
[[ "$baseline_deploy_incident" =~ ^(true|false)$ ]]
if [[ "$baseline_f39" == true ]]; then
  [[ "$baseline_incident" == false && "$baseline_p9" == false && "$baseline_p12" == false && "$baseline_e61" == false && "$baseline_deploy_incident" == false ]]
  [[ "$f39_release_artifact_id" =~ ^[1-9][0-9]{0,31}$ ]]
  [[ "$f39_release_artifact_digest" =~ ^sha256:[0-9a-f]{64}$ ]]
  [[ "$f39_release_archive_sha256" =~ ^[0-9a-f]{64}$ ]]
  [[ "$f39_release_json_sha256" == "$(sed -n 's/^release_json_sha256=//p' "$GITHUB_OUTPUT" | tail -n 1)" ]]
else
  test -z "$f39_release_artifact_id$f39_release_artifact_digest$f39_release_archive_sha256$f39_release_json_sha256"
fi
if [[ "$baseline_e61" == true ]]; then
  [[ "$baseline_incident" == false && "$baseline_p9" == false && "$baseline_p12" == false && "$baseline_f39" == false && "$baseline_deploy_incident" == false ]]
  [[ "$e61_release_artifact_id" =~ ^[1-9][0-9]{0,31}$ ]]
  [[ "$e61_release_artifact_digest" =~ ^sha256:[0-9a-f]{64}$ ]]
  [[ "$e61_release_archive_sha256" =~ ^[0-9a-f]{64}$ ]]
  [[ "$e61_release_json_sha256" == "$(sed -n 's/^release_json_sha256=//p' "$GITHUB_OUTPUT" | tail -n 1)" ]]
else
  test -z "$e61_release_artifact_id$e61_release_artifact_digest$e61_release_archive_sha256$e61_release_json_sha256"
fi
if [[ "$baseline_deploy_incident" == true ]]; then
  [[ "$baseline_incident" == false && "$baseline_p9" == false && "$baseline_p12" == false && "$baseline_f39" == false && "$baseline_e61" == false ]]
  [[ "$incident_release_artifact_id" =~ ^[1-9][0-9]{0,31}$ ]]
  [[ "$incident_release_artifact_digest" =~ ^sha256:[0-9a-f]{64}$ ]]
  [[ "$incident_release_archive_sha256" =~ ^[0-9a-f]{64}$ ]]
  [[ "$incident_release_json_sha256" == "$(sed -n 's/^release_json_sha256=//p' "$GITHUB_OUTPUT" | tail -n 1)" ]]
  [[ "$incident_failed_job_id" =~ ^[1-9][0-9]{0,31}$ ]]
  [[ "$incident_failed_step" == "Validate actual-deployment handoff outputs" ]]
else
  test -z "$incident_release_artifact_id$incident_release_artifact_digest$incident_release_archive_sha256$incident_release_json_sha256$incident_failed_job_id$incident_failed_step"
fi
if [[ "$baseline_ra8b" == true ]]; then
  [[ "$baseline_incident" == false && "$baseline_p9" == false && "$baseline_p12" == false && "$baseline_f39" == false && "$baseline_e61" == false && "$baseline_r4ed" == false && "$baseline_r2a9" == false && "$baseline_r893" == false && "$baseline_rc7" == false && "$baseline_deploy_incident" == false ]]
  [[ "$ra8b_release_artifact_id" == 18100544651 && "$ra8b_release_archive_sha256" =~ ^[0-9a-f]{64}$ ]]
  artifact_id="$ra8b_release_artifact_id"
elif [[ "$baseline_r2a9" == true ]]; then
  [[ "$baseline_incident" == false && "$baseline_p9" == false && "$baseline_p12" == false && "$baseline_f39" == false && "$baseline_e61" == false && "$baseline_r4ed" == false && "$baseline_ra8b" == false && "$baseline_r893" == false && "$baseline_rc7" == false && "$baseline_deploy_incident" == false ]]
  [[ "$r2a9_release_artifact_id" == 18231683674 && "$r2a9_release_archive_sha256" =~ ^[0-9a-f]{64}$ ]]
  artifact_id="$r2a9_release_artifact_id"
elif [[ "$baseline_r893" == true ]]; then
  [[ "$baseline_incident" == false && "$baseline_p9" == false && "$baseline_p12" == false && "$baseline_f39" == false && "$baseline_e61" == false && "$baseline_r4ed" == false && "$baseline_ra8b" == false && "$baseline_r2a9" == false && "$baseline_rc7" == false && "$baseline_deploy_incident" == false ]]
  [[ "$r893_release_artifact_id" == 18399521966 && "$r893_release_archive_sha256" =~ ^[0-9a-f]{64}$ ]]
  artifact_id="$r893_release_artifact_id"
elif [[ "$baseline_deploy_incident" == true ]]; then
  run_meta="$root/original-run.json"
  workflow_meta="$root/deploy-workflow.json"
  incident_jobs="$root/incident-jobs.json"
  gh api "repos/${GITHUB_REPOSITORY}/actions/runs/${baseline_run_id}/attempts/${baseline_attempt}" > "$run_meta"
  gh api "repos/${GITHUB_REPOSITORY}/actions/workflows/platform-production-deploy.yml" > "$workflow_meta"
  gh api "repos/${GITHUB_REPOSITORY}/actions/runs/${baseline_run_id}/attempts/${baseline_attempt}/jobs?per_page=100&page=1" > "$incident_jobs"
  artifact_id="$(/usr/bin/python3 -I -B - "$run_meta" "$workflow_meta" "$incident_jobs" "$baseline_run_id" "$baseline_attempt" "$baseline_sha" "$baseline_slug" "$incident_release_artifact_id" "$incident_failed_job_id" "$incident_failed_step" <<'PY'
import json, re, sys
from pathlib import Path
run_path, workflow_path, jobs_path, run_id, attempt, source, slug, artifact_id, failed_job_id, failed_step = sys.argv[1:]
run = json.loads(Path(run_path).read_text(encoding="utf-8"))
workflow = json.loads(Path(workflow_path).read_text(encoding="utf-8"))
jobs_payload = json.loads(Path(jobs_path).read_text(encoding="utf-8"))
rows = jobs_payload.get("jobs") if isinstance(jobs_payload, dict) else None
if (run.get("id") != int(run_id) or run.get("run_attempt") != int(attempt)
        or run.get("head_sha") != source or run.get("head_branch") != "dev"
        or run.get("event") != "workflow_dispatch" or run.get("status") != "completed"
        or run.get("conclusion") != "failure"
        or run.get("workflow_id") != workflow.get("id")
        or workflow.get("path") != ".github/workflows/platform-production-deploy.yml"
        or (run_id, attempt, source, slug) != (
            "50394990144", "1", "3d318f1f52e6f8b8bc0134d33690259881d620fe",
            "gha-50394990144-1-3d318f1f52e6")
        or not isinstance(rows, list) or type(jobs_payload.get("total_count")) is not int
        or jobs_payload["total_count"] != len(rows) or len(rows) >= 100
        or re.fullmatch(r"[1-9][0-9]{0,31}", artifact_id) is None
        or re.fullmatch(r"[1-9][0-9]{0,31}", failed_job_id) is None
        or failed_step != "Validate actual-deployment handoff outputs"):
    raise SystemExit("exact 3d incident deployment attempt is not the fixed failed producer")
matches = [row for row in rows if isinstance(row, dict) and row.get("id") == int(failed_job_id)]
if len(matches) != 1 or matches[0].get("name") != "Deploy production":
    raise SystemExit("exact 3d failed Deploy production job is missing or ambiguous")
job = matches[0]
if (job.get("run_id") != int(run_id) or job.get("run_attempt") != int(attempt)
        or job.get("head_sha") != source or job.get("head_branch") != "dev"
        or job.get("status") != "completed" or job.get("conclusion") != "failure"):
    raise SystemExit("exact 3d failed Deploy production job binding is invalid")
steps = job.get("steps")
if not isinstance(steps, list):
    raise SystemExit("exact 3d failed Deploy production steps are missing")
by_name = {}
for step in steps:
    if not isinstance(step, dict) or not isinstance(step.get("name"), str):
        raise SystemExit("exact 3d failed Deploy production step inventory is malformed")
    by_name.setdefault(step["name"], []).append(step)
required_results = {
    "Run production preflight or deployment": "success",
    "Create exact actual-deployment mode receipt": "success",
    "Upload exact actual-deployment mode receipt": "success",
    "Validate actual-deployment handoff outputs": "failure",
    "Mark production deployment successful": "skipped",
    "Mark production deployment failed": "success",
}
if any(len(by_name.get(name, [])) != 1
       or by_name[name][0].get("status") != "completed"
       or by_name[name][0].get("conclusion") != result
       for name, result in required_results.items()):
    raise SystemExit("exact 3d deployment receipt/failed-step evidence is incomplete")
required_order = [
    "Run production preflight or deployment",
    "Create exact actual-deployment mode receipt",
    "Upload exact actual-deployment mode receipt",
    "Validate actual-deployment handoff outputs",
    "Mark production deployment successful",
    "Mark production deployment failed",
]
positions = [next(index for index, step in enumerate(steps) if step.get("name") == name)
             for name in required_order]
if positions != sorted(positions):
    raise SystemExit("exact 3d deployment receipt/failed-step order is invalid")
failed_steps = [step for step in steps if step.get("conclusion") == "failure"]
if (len(failed_steps) != 1 or failed_steps[0].get("status") != "completed"
        or failed_steps[0].get("name") != failed_step):
    raise SystemExit("exact 3d deployment failure step is ambiguous")
qa_jobs = [row for row in rows if isinstance(row, dict)
           and row.get("name") == "Dispatch automatic post-deploy live QA"]
if (len(qa_jobs) != 1 or qa_jobs[0].get("status") != "completed"
        or qa_jobs[0].get("conclusion") != "skipped"):
    raise SystemExit("exact 3d incident unexpectedly has post-deploy QA credit")
unexpected_steps = [step for step in steps
                    if step.get("conclusion") in {"cancelled", "timed_out", "action_required"}]
if unexpected_steps:
    raise SystemExit("exact 3d incident deployment has an unexpected terminal step")
failing_jobs = [row for row in rows if isinstance(row, dict)
                and row.get("conclusion") in {"failure", "cancelled", "timed_out", "action_required"}]
if failing_jobs != [job]:
    raise SystemExit("exact 3d incident workflow has an unexpected failed job")
print(artifact_id)
PY
  )"
elif [[ "$baseline_rc7" == true ]]; then
  [[ "$baseline_incident" == false && "$baseline_p9" == false && "$baseline_p12" == false && "$baseline_f39" == false && "$baseline_e61" == false && "$baseline_r4ed" == false && "$baseline_deploy_incident" == false ]]
  [[ "$rc7_release_artifact_id" == 17948730257 && "$rc7_release_archive_sha256" =~ ^[0-9a-f]{64}$ ]]
  artifact_id="$rc7_release_artifact_id"
elif [[ "$baseline_r4ed" == true ]]; then
  [[ "$baseline_incident" == false && "$baseline_p9" == false && "$baseline_p12" == false && "$baseline_f39" == false && "$baseline_e61" == false ]]
  [[ "$r4ed_release_artifact_id" == 17479589395 && "$r4ed_release_archive_sha256" =~ ^[0-9a-f]{64}$ ]]
  artifact_id="$r4ed_release_artifact_id"
elif [[ "$baseline_f39" == true ]]; then
  run_meta="$root/original-run.json"
  workflow_meta="$root/deploy-workflow.json"
  gh api "repos/${GITHUB_REPOSITORY}/actions/runs/${baseline_run_id}/attempts/${baseline_attempt}" > "$run_meta"
  gh api "repos/${GITHUB_REPOSITORY}/actions/workflows/platform-production-deploy.yml" > "$workflow_meta"
  artifact_id="$(/usr/bin/python3 -I -B - "$run_meta" "$workflow_meta" "$baseline_run_id" "$baseline_attempt" "$baseline_sha" "$baseline_slug" "$f39_release_artifact_id" <<'PY'
import json, re, sys
from pathlib import Path
run_path, workflow_path, run_id, attempt, source, slug, artifact_id = sys.argv[1:]
run = json.loads(Path(run_path).read_text(encoding="utf-8"))
workflow = json.loads(Path(workflow_path).read_text(encoding="utf-8"))
if (run.get("id") != int(run_id) or run.get("run_attempt") != int(attempt)
        or run.get("head_sha") != source or run.get("head_branch") != "dev"
        or run.get("event") != "workflow_dispatch" or run.get("status") != "completed"
        or run.get("conclusion") != "failure"
        or run.get("workflow_id") != workflow.get("id")
        or workflow.get("path") != ".github/workflows/platform-production-deploy.yml"
        or (run_id, attempt, source, slug) != (
            "50444038280", "1", "f39fc992c2b7279b4debf162111f9e2db16dad27",
            "gha-50444038280-1-f39fc992c2b7")
        or re.fullmatch(r"[1-9][0-9]{0,31}", artifact_id) is None):
    raise SystemExit("exact f39 incident deployment attempt is not the fixed failed producer")
print(artifact_id)
PY
  )"
elif [[ "$baseline_e61" == true ]]; then
  run_meta="$root/original-run.json"
  workflow_meta="$root/deploy-workflow.json"
  gh api "repos/${GITHUB_REPOSITORY}/actions/runs/${baseline_run_id}/attempts/${baseline_attempt}" > "$run_meta"
  gh api "repos/${GITHUB_REPOSITORY}/actions/workflows/platform-production-deploy.yml" > "$workflow_meta"
  artifact_id="$(/usr/bin/python3 -I -B - "$run_meta" "$workflow_meta" "$baseline_run_id" "$baseline_attempt" "$baseline_sha" "$baseline_slug" "$e61_release_artifact_id" <<'PY'
import json, re, sys
from pathlib import Path
run_path, workflow_path, run_id, attempt, source, slug, artifact_id = sys.argv[1:]
run = json.loads(Path(run_path).read_text(encoding="utf-8"))
workflow = json.loads(Path(workflow_path).read_text(encoding="utf-8"))
if (run.get("id") != int(run_id) or run.get("run_attempt") != int(attempt)
        or run.get("head_sha") != source or run.get("head_branch") != "dev"
        or run.get("event") != "workflow_dispatch" or run.get("status") != "completed"
        or run.get("conclusion") != "failure"
        or run.get("workflow_id") != workflow.get("id")
        or workflow.get("path") != ".github/workflows/platform-production-deploy.yml"
        or (run_id, attempt, source, slug, artifact_id) != (
            "50467095394", "1", "1e61fea42e5dc92bae6f8b101ec3bfa0eef654a8",
            "gha-50467095394-1-1e61fea42e5d", "17301317550")
        or re.fullmatch(r"[1-9][0-9]{0,31}", artifact_id) is None):
    raise SystemExit("exact 1e61 predecessor run is not the fixed failed producer")
print(artifact_id)
PY
  )"
elif [[ "$baseline_p12" == true ]]; then
  artifact_id="$(/usr/bin/python3 -I -B - <<'PY'
import sys
from pathlib import Path
sys.path.insert(0, str(Path.cwd() / "target-source/platform"))
from tools.platform_p12_predecessor_attestation import P12_ARTIFACTS, P12_RUN_ATTEMPT, P12_RUN_ID
print(P12_ARTIFACTS[f"platform-release-artifact-{P12_RUN_ID}-{P12_RUN_ATTEMPT}"]["id"])
PY
)"
else
run_meta="$root/original-run.json"
workflow_meta="$root/deploy-workflow.json"
artifact_list="$root/artifacts.json"
incident_jobs="$root/incident-jobs.json"
gh api "repos/${GITHUB_REPOSITORY}/actions/runs/${baseline_run_id}/attempts/${baseline_attempt}" > "$run_meta"
gh api "repos/${GITHUB_REPOSITORY}/actions/workflows/platform-production-deploy.yml" > "$workflow_meta"
gh api "repos/${GITHUB_REPOSITORY}/actions/runs/${baseline_run_id}/artifacts?per_page=100" > "$artifact_list"
if [[ "$baseline_incident" == true || "$baseline_p9" == true ]]; then
  gh api "repos/${GITHUB_REPOSITORY}/actions/runs/${baseline_run_id}/attempts/${baseline_attempt}/jobs?per_page=100" > "$incident_jobs"
fi
artifact_id="$(/usr/bin/python3 -I -B - "$run_meta" "$workflow_meta" "$artifact_list" "$incident_jobs" "$baseline_incident" "$baseline_p9" "$baseline_run_id" "$baseline_attempt" "$baseline_sha" "$baseline_slug" <<'PY'
import json, os, re, sys
from pathlib import Path
run_path, workflow_path, list_path, jobs_path, incident_text, p9_text, run_id, attempt, source, slug = sys.argv[1:]
run = json.loads(Path(run_path).read_text(encoding="utf-8"))
workflow = json.loads(Path(workflow_path).read_text(encoding="utf-8"))
listing = json.loads(Path(list_path).read_text(encoding="utf-8"))
incident = incident_text == "true"
p9 = p9_text == "true"
if incident_text not in {"true", "false"} or p9_text not in {"true", "false"} or incident and p9:
    raise SystemExit("original active baseline incident selector is invalid")
if (run.get("id") != int(run_id) or run.get("run_attempt") != int(attempt)
        or run.get("head_sha") != source or run.get("head_branch") != "dev"
        or run.get("event") != "workflow_dispatch" or run.get("status") != "completed"
        or run.get("workflow_id") != workflow.get("id")
        or workflow.get("path") != ".github/workflows/platform-production-deploy.yml"):
    raise SystemExit("original active baseline deployment run is not the exact producer")
if p9:
    sys.path.insert(0, str(Path.cwd() / "target-source/platform"))
    from tools.platform_p9_predecessor_attestation import validate_github_producer
    jobs_payload = json.loads(Path(jobs_path).read_text(encoding="utf-8"))
    validate_github_producer(run, workflow, jobs_payload, listing)
elif run.get("conclusion") == "success":
    pass
elif incident and run.get("conclusion") == "failure":
    proof_raw = os.environ.get("BASELINE_PREDECESSOR_PROOF_JSON", "")
    try:
        proof = json.loads(proof_raw)
    except (TypeError, ValueError):
        raise SystemExit("fixed P host-predecessor proof is unavailable") from None
    jobs_payload = json.loads(Path(jobs_path).read_text(encoding="utf-8"))
    rows = jobs_payload.get("jobs") if isinstance(jobs_payload, dict) else None
    if (not isinstance(rows, list) or type(jobs_payload.get("total_count")) is not int
            or jobs_payload["total_count"] != len(rows) or len(rows) > 100):
        raise SystemExit("exact failed P deployment job listing is malformed")
    matches = [
        row for row in rows
        if isinstance(row, dict) and row.get("id") == 152090067910
        and row.get("name") == "Deploy production"
    ]
    if len(matches) != 1:
        raise SystemExit("exact failed P Deploy production job is missing or ambiguous")
    job = matches[0]
    if (job.get("run_id") != int(run_id) or job.get("run_attempt") != int(attempt)
            or job.get("head_sha") != source or job.get("head_branch") != "dev"
            or job.get("status") != "completed" or job.get("conclusion") != "failure"):
        raise SystemExit("exact failed P Deploy production job binding is invalid")
    steps = job.get("steps")
    failed_steps = [
        row for row in steps
        if isinstance(row, dict) and row.get("status") == "completed"
        and row.get("conclusion") == "failure"
    ] if isinstance(steps, list) else []
    if (len(failed_steps) != 1
            or failed_steps[0].get("name") != "Run production preflight or deployment"):
        raise SystemExit("exact P deployment marker-consumer failure was not recorded")
    if (proof.get("source_sha") != source or proof.get("release_slug") != slug
            or proof.get("outer_artifact_id") != "16818251297"
            or proof.get("outer_artifact_digest") != "sha256:ecbe8c39a84ead0b97473e00aac4d8c9e33959ca236792be985f58a603476276"):
        raise SystemExit("fixed P host-predecessor proof is not bound to the producer artifact")
else:
    raise SystemExit("original active baseline deployment run is not an allowed producer")
rows = listing.get("artifacts") if isinstance(listing, dict) else None
name = f"platform-release-artifact-{run_id}-{attempt}"
matches = [row for row in rows if isinstance(row, dict) and row.get("name") == name] if isinstance(rows, list) else []
if not matches and (run_id, attempt, source, slug) == (
        "46333083805", "1", "e587696c3e320ae32484d5b3ba826b94745af5ec",
        "gha-46333083805-1-e587696c3e32"):
    print("fallback-missing")
    raise SystemExit(0)
if len(matches) != 1:
    raise SystemExit("original active baseline release artifact is missing or ambiguous")
item = matches[0]
digest = item.get("digest")
linked = item.get("workflow_run")
if (type(item.get("id")) is not int or item["id"] <= 0 or type(item.get("expired")) is not bool
        or not isinstance(digest, str) or re.fullmatch(r"sha256:[0-9a-f]{64}", digest) is None
        or not isinstance(linked, dict) or linked.get("id") != int(run_id)
        or linked.get("head_sha") != source or linked.get("head_branch") != "dev"
        or (linked.get("run_attempt") is not None and linked.get("run_attempt") != int(attempt))):
    raise SystemExit("original active baseline artifact metadata is invalid")
if incident:
    proof_raw = os.environ.get("BASELINE_PREDECESSOR_PROOF_JSON", "")
    proof = json.loads(proof_raw)
    if (item["id"] != int(proof["outer_artifact_id"])
            or digest != proof["outer_artifact_digest"]):
        raise SystemExit("original P artifact does not match the host-predecessor proof")
if p9:
    sys.path.insert(0, str(Path.cwd() / "target-source/platform"))
    from tools.platform_p9_predecessor_attestation import P9_ARTIFACTS
    expected_p9 = P9_ARTIFACTS["platform-release-artifact-49858464650-1"]
    if item["id"] != expected_p9["id"] or digest != expected_p9["digest"]:
        raise SystemExit("P9 release artifact differs from the C17 predecessor attestation")
if item.get("expired") is True:
    print("fallback-expired")
    raise SystemExit(0)
print(item["id"])
PY
)"
fi
if [[ "$baseline_p9" == true ]]; then
  p9_root="$root/p9-history"
  install -d -m 700 "$p9_root"
  gh api "repos/${GITHUB_REPOSITORY}/actions/artifacts/17028182894/zip" > "$p9_root/deploy-input.zip"
  gh api "repos/${GITHUB_REPOSITORY}/actions/artifacts/17029655204/zip" > "$p9_root/host-tools-handoff.zip"
  gh api "repos/${GITHUB_REPOSITORY}/actions/artifacts/17030025837/zip" > "$p9_root/candidate-receipt.zip"
  gh api "repos/${GITHUB_REPOSITORY}/actions/artifacts/17028747946/zip" > "$p9_root/baseline-receipts.zip"
  /usr/bin/python3 -I -B - "$p9_root/deploy-input.zip" "$p9_root/host-tools-handoff.zip" \
    "$p9_root/candidate-receipt.zip" "$p9_root/baseline-receipts.zip" <<'PY'
import sys
from pathlib import Path
sys.path.insert(0, str(Path.cwd() / "target-source/platform"))
from tools.platform_p9_predecessor_attestation import (
    validate_host_tools_handoff_archive,
    validate_preflight_input_archive,
    validate_receipt_artifact_archives,
)
deploy_input, host_handoff, candidate_receipts, baseline_receipts = map(Path, sys.argv[1:])
validate_preflight_input_archive(deploy_input)
validate_host_tools_handoff_archive(host_handoff)
validate_receipt_artifact_archives(candidate_receipts, baseline_receipts)
PY
fi
outer="$root/release-artifact.zip"
if [[ "$baseline_p12" == true ]]; then
  p12_tuple="$(/usr/bin/python3 -I -B - "$ACTIVE_BASELINE_JSON" "$BASELINE_PREDECESSOR_PROOF_JSON" \
    "$P12_PREDECESSOR_RECOVERY_BINDING_JSON" "$TARGET_SHA" "$root" <<'PY'
import hashlib
import json
import os
from pathlib import Path
import re
import subprocess
import sys

sys.path.insert(0, str(Path.cwd() / "target-source/platform"))
from tools import platform_p12_predecessor_attestation as p12

active_raw, proof_raw, binding_raw, target_sha, root_raw = sys.argv[1:]
try:
    active = json.loads(active_raw, object_pairs_hook=p12._unique_object)
    binding = json.loads(binding_raw, object_pairs_hook=p12._unique_object)
    ancestry_result = subprocess.run(
        ["git", "-C", str(Path.cwd() / "target-source"), "rev-list", "--first-parent",
         "--max-count=8193", target_sha], check=True, capture_output=True,
        text=True, encoding="ascii",
    )
    ancestry = ancestry_result.stdout.splitlines()
    proof = p12.validate_predecessor_proof(
        proof_raw, active, target_sha=target_sha,
        first_parent_shas=ancestry, expected_recovery_binding=binding,
    )
except (KeyError, OSError, subprocess.CalledProcessError, TypeError, ValueError):
    raise SystemExit("P12 recovered predecessor proof is invalid") from None

receipt = proof["disposition_receipt"]
artifact_id = receipt["baseline_evidence_artifact_id"]
artifact_name = receipt["baseline_evidence_artifact_name"]
command = ["gh", "api", f"repos/{os.environ['GITHUB_REPOSITORY']}/actions/artifacts/{artifact_id}"]
metadata_result = subprocess.run(command, capture_output=True, check=False)
if metadata_result.returncode != 0 or len(metadata_result.stdout) > 256 * 1024:
    raise SystemExit("P12 retained evidence artifact metadata is unavailable")
try:
    metadata = json.loads(metadata_result.stdout.decode("utf-8"), object_pairs_hook=p12._unique_object)
except (UnicodeError, json.JSONDecodeError, ValueError):
    raise SystemExit("P12 retained evidence metadata is malformed") from None
if not isinstance(metadata, dict):
    raise SystemExit("P12 retained evidence metadata has the wrong shape")
linked = metadata.get("workflow_run") if isinstance(metadata, dict) else None
digest = metadata.get("digest") if isinstance(metadata, dict) else None
size = metadata.get("size_in_bytes") if isinstance(metadata, dict) else None
if (
    metadata.get("id") != int(artifact_id)
    or metadata.get("name") != artifact_name
    or metadata.get("expired") is not False
    or type(size) is not int or size <= 0 or size > p12.MAX_EVIDENCE_ARCHIVE_BYTES
    or digest != "sha256:" + receipt["baseline_evidence_artifact_sha256"]
    or not isinstance(linked, dict)
    or linked.get("id") != int(receipt["recovery_run_id"])
    or linked.get("head_sha") != receipt["recovery_source_sha"]
    or linked.get("head_branch") != "dev"
    or ("run_attempt" in linked and linked["run_attempt"] != int(receipt["recovery_run_attempt"]))
):
    raise SystemExit("P12 retained evidence metadata does not bind the signed recovery")
zip_result = subprocess.run(
    ["gh", "api", f"repos/{os.environ['GITHUB_REPOSITORY']}/actions/artifacts/{artifact_id}/zip"],
    capture_output=True, check=False,
)
evidence_zip = zip_result.stdout
if (zip_result.returncode != 0 or len(evidence_zip) != size
        or hashlib.sha256(evidence_zip).hexdigest() != receipt["baseline_evidence_artifact_sha256"]):
    raise SystemExit("P12 retained evidence ZIP does not match authenticated API metadata")
root = Path(root_raw)
evidence_path = root / "p12-retained-evidence.zip"
fd = os.open(evidence_path, os.O_WRONLY | os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW, 0o600)
with os.fdopen(fd, "wb") as stream:
    stream.write(evidence_zip)
    stream.flush()
    os.fsync(stream.fileno())
members = p12.validate_p12_evidence_archive(evidence_path)
release_name = f"platform-release-artifact-{p12.P12_RUN_ID}-{p12.P12_RUN_ATTEMPT}"
release_metadata = p12.P12_ARTIFACTS[release_name]
release_zip = members[release_name + ".zip"]
expected_digest = release_metadata["digest"].removeprefix("sha256:")
if len(release_zip) != release_metadata["size"] or hashlib.sha256(release_zip).hexdigest() != expected_digest:
    raise SystemExit("P12 retained release artifact differs from its fixed producer metadata")
outer = root / "release-artifact.zip"
fd = os.open(outer, os.O_WRONLY | os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW, 0o600)
with os.fdopen(fd, "wb") as stream:
    stream.write(release_zip)
    stream.flush()
    os.fsync(stream.fileno())
print(f"{release_metadata['id']}|{expected_digest}|{len(release_zip)}")
PY
  )"
  IFS='|' read -r artifact_id outer_digest expected_size <<< "$p12_tuple"
  [[ "$artifact_id" =~ ^[1-9][0-9]*$ && "$outer_digest" =~ ^[0-9a-f]{64}$ && "$expected_size" =~ ^[1-9][0-9]*$ ]]
else
if [[ "$artifact_id" == fallback-* ]]; then
  /usr/bin/python3 -I -B "$GITHUB_WORKSPACE/target-source/platform/tools/platform_baseline_artifact_expiry_fallback.py" \
    --root "$root/expired-E-fallback" --active-json "$ACTIVE_BASELINE_JSON" --github-output "$GITHUB_OUTPUT"
  exit 0
fi
artifact_meta="$root/artifact-metadata.json"
if ! gh api "repos/${GITHUB_REPOSITORY}/actions/artifacts/${artifact_id}" > "$artifact_meta"; then
  if [[ "$baseline_r2a9" == true ]]; then
    echo "2a9 predecessor baseline requires the exact unexpired original artifact." >&2
    exit 1
  fi
  if [[ "$baseline_r893" == true ]]; then
    echo "893 predecessor baseline requires the exact unexpired original artifact." >&2
    exit 1
  fi
  if [[ "$baseline_p9" == true || "$baseline_deploy_incident" == true || "$baseline_f39" == true || "$baseline_e61" == true || "$baseline_r4ed" == true || "$baseline_rc7" == true || "$baseline_ra8b" == true ]]; then
    echo "Exact attested predecessor baseline artifact metadata became unavailable." >&2
    exit 1
  fi
  /usr/bin/python3 -I -B "$GITHUB_WORKSPACE/target-source/platform/tools/platform_baseline_artifact_expiry_fallback.py" \
    --root "$root/expired-E-fallback" --active-json "$ACTIVE_BASELINE_JSON" --github-output "$GITHUB_OUTPUT"
  exit 0
fi
expected_size="$(/usr/bin/python3 -I -B - "$artifact_meta" "$artifact_id" "$baseline_run_id" "$baseline_attempt" "$baseline_sha" "$baseline_incident" "$baseline_p9" "$baseline_deploy_incident" "$incident_release_artifact_digest" "$baseline_f39" "$f39_release_artifact_digest" "$baseline_e61" "$e61_release_artifact_digest" "$baseline_r4ed" "$baseline_rc7" "$baseline_ra8b" "$baseline_r2a9" "$baseline_r893" <<'PY'
import json, os, re, sys
from pathlib import Path
path, artifact_id, run_id, attempt, source, incident_text, p9_text, deploy_incident_text, expected_deploy_digest, f39_text, expected_f39_digest, e61_text, expected_e61_digest, r4ed_text, rc7_text, ra8b_text, r2a9_text, r893_text = sys.argv[1:]
value = json.loads(Path(path).read_text(encoding="utf-8"))
linked = value.get("workflow_run")
size = value.get("size_in_bytes")
if (value.get("id") != int(artifact_id) or value.get("name") != f"platform-release-artifact-{run_id}-{attempt}"
        or not isinstance(size, int) or isinstance(size, bool)
        or not 1 <= size <= 2_000_000_000 or not isinstance(linked, dict)
        or linked.get("id") != int(run_id) or linked.get("head_sha") != source
        or linked.get("head_branch") != "dev"
        or (linked.get("run_attempt") is not None and linked.get("run_attempt") != int(attempt))
        or not re.fullmatch(r"sha256:[0-9a-f]{64}", str(value.get("digest", "")))):
    raise SystemExit("original active baseline artifact API identity is invalid")
if deploy_incident_text == "true":
    if (value.get("id") != int(artifact_id)
            or value.get("digest") != expected_deploy_digest
            or value.get("expired") is not False):
        raise SystemExit("3d incident baseline artifact differs from its authenticated proof")
elif deploy_incident_text != "false":
    raise SystemExit("3d incident baseline selector is malformed")
if f39_text == "true":
    if (value.get("id") != int(artifact_id)
            or value.get("digest") != expected_f39_digest
            or value.get("expired") is not False):
        raise SystemExit("f39 incident baseline artifact differs from its authenticated proof")
elif f39_text != "false":
    raise SystemExit("f39 incident baseline selector is malformed")
if e61_text == "true":
    if (value.get("id") != int(artifact_id)
            or value.get("digest") != expected_e61_digest
            or value.get("expired") is not False):
        raise SystemExit("1e61 predecessor baseline artifact differs from its authenticated proof")
elif e61_text != "false":
    raise SystemExit("1e61 predecessor baseline selector is malformed")
if ra8b_text == "true":
    sys.path.insert(0, str(Path.cwd() / "target-source/platform"))
    from tools.platform_incident_deploy_baseline import RA8B_PROFILE
    pin = RA8B_PROFILE.release_artifact
    if (value.get("id") != pin.artifact_id or value.get("digest") != pin.digest
            or size != pin.size or value.get("expired") is not False):
        raise SystemExit("a8b predecessor baseline artifact differs from its authenticated proof")
if r2a9_text == "true":
    sys.path.insert(0, str(Path.cwd() / "target-source/platform"))
    from tools.platform_incident_deploy_baseline import R2A9_PROFILE
    pin = R2A9_PROFILE.release_artifact
    if (value.get("id") != pin.artifact_id or value.get("digest") != pin.digest
            or size != pin.size or value.get("expired") is not False):
        raise SystemExit("2a9 predecessor baseline artifact differs from its authenticated proof")
if r893_text == "true":
    sys.path.insert(0, str(Path.cwd() / "target-source/platform"))
    from tools.platform_incident_deploy_baseline import R893_PROFILE
    pin = R893_PROFILE.release_artifact
    if (value.get("id") != pin.artifact_id or value.get("digest") != pin.digest
            or size != pin.size or value.get("expired") is not False):
        raise SystemExit("893 predecessor baseline artifact differs from its authenticated proof")
if rc7_text == "true":
    sys.path.insert(0, str(Path.cwd() / "target-source/platform"))
    from tools.platform_incident_deploy_baseline import RC7_PROFILE
    pin = RC7_PROFILE.release_artifact
    if (value.get("id") != pin.artifact_id or value.get("digest") != pin.digest
            or size != pin.size or value.get("expired") is not False):
        raise SystemExit("c7 predecessor baseline artifact differs from its authenticated proof")
if r4ed_text == "true":
    sys.path.insert(0, str(Path.cwd() / "target-source/platform"))
    from tools.platform_incident_deploy_baseline import R4ED_PROFILE
    pin = R4ED_PROFILE.release_artifact
    if (value.get("id") != pin.artifact_id or value.get("digest") != pin.digest
            or size != pin.size or value.get("expired") is not False):
        raise SystemExit("4ed predecessor baseline artifact differs from its authenticated proof")
if incident_text == "true":
    proof = json.loads(os.environ.get("BASELINE_PREDECESSOR_PROOF_JSON", ""))
    if (value.get("id") != int(proof["outer_artifact_id"])
            or value.get("digest") != proof["outer_artifact_digest"]):
        raise SystemExit("original P artifact metadata differs from host-predecessor proof")
if p9_text == "true":
    sys.path.insert(0, str(Path.cwd() / "target-source/platform"))
    from tools.platform_p9_predecessor_attestation import P9_ARTIFACTS
    expected_p9 = P9_ARTIFACTS["platform-release-artifact-49858464650-1"]
    if (value.get("id") != expected_p9["id"]
            or value.get("digest") != expected_p9["digest"]
            or value.get("size_in_bytes") != expected_p9["size"]
            or value.get("expired") is not False):
        raise SystemExit("P9 release artifact API record differs from C17 attested facts")
if value.get("expired") is True:
    if f39_text == "true" or e61_text == "true":
        raise SystemExit("attested predecessor baseline artifact is expired")
    print("expired")
elif value.get("expired") is False:
    print(size)
else:
    raise SystemExit("original active baseline artifact expiry state is invalid")
PY
)"
if [[ "$expected_size" == expired ]]; then
  /usr/bin/python3 -I -B "$GITHUB_WORKSPACE/target-source/platform/tools/platform_baseline_artifact_expiry_fallback.py" \
    --root "$root/expired-E-fallback" --active-json "$ACTIVE_BASELINE_JSON" --github-output "$GITHUB_OUTPUT"
  exit 0
fi
outer_digest="$(/usr/bin/python3 -I -B - "$artifact_meta" <<'PY'
import json, sys
from pathlib import Path
print(json.loads(Path(sys.argv[1]).read_text(encoding="utf-8"))["digest"].removeprefix("sha256:"))
PY
)"
gh api "repos/${GITHUB_REPOSITORY}/actions/artifacts/${artifact_id}/zip" > "$outer"
test "$(stat -c '%s' -- "$outer")" = "$expected_size"
printf '%s  %s\n' "$outer_digest" "$outer" | sha256sum -c - >/dev/null 2>&1
fi
/usr/bin/python3 -I -B - "$outer" "$root" "$baseline_slug" "$baseline_sha" "$(sed -n 's/^release_json_sha256=//p' "$GITHUB_OUTPUT" | tail -n 1)" "$artifact_id" "$outer_digest" "$baseline_run_id" "$baseline_attempt" "$GITHUB_OUTPUT" "$baseline_incident" "$baseline_p9" "$baseline_p12" "$baseline_deploy_incident" "$incident_release_archive_sha256" "$incident_release_json_sha256" "$baseline_f39" "$f39_release_archive_sha256" "$f39_release_json_sha256" "$baseline_e61" "$e61_release_archive_sha256" "$e61_release_json_sha256" "$baseline_r4ed" "$r4ed_release_archive_sha256" "$baseline_rc7" "$rc7_release_archive_sha256" "$baseline_ra8b" "$ra8b_release_archive_sha256" "$baseline_r2a9" "$r2a9_release_archive_sha256" "$baseline_r893" "$r893_release_archive_sha256" <<'PY'
import hashlib, json, os, re, stat, sys, zipfile
from pathlib import Path
import tarfile
outer, root, slug, source, release_json_sha, artifact_id, digest, run_id, attempt, output, incident_text, p9_text, p12_text, deploy_incident_text, deploy_incident_archive_sha, deploy_incident_release_json_sha, f39_text, f39_archive_sha, f39_release_json_sha, e61_text, e61_archive_sha, e61_release_json_sha, r4ed_text, r4ed_archive_sha, rc7_text, rc7_archive_sha, ra8b_text, ra8b_archive_sha, r2a9_text, r2a9_archive_sha, r893_text, r893_archive_sha = sys.argv[1:]
members = [f"{slug}.tar.gz", f"{slug}.tar.gz.sha256", "RELEASE.provenance.json"]
destination = Path(root)
with zipfile.ZipFile(outer, allowZip64=False) as bundle:
    infos = bundle.infolist()
    if len(infos) != len(members) or {row.filename for row in infos} != set(members):
        raise SystemExit("original baseline artifact member set is not closed")
    for row in infos:
        kind = (row.external_attr >> 16) & 0o170000
        if row.is_dir() or kind not in (0, stat.S_IFREG) or row.file_size > 2_000_000_000 or row.flag_bits & 1:
            raise SystemExit("original baseline artifact contains an unsafe member")
        fd = os.open(destination / row.filename, os.O_WRONLY | os.O_CREAT | os.O_EXCL | getattr(os, "O_NOFOLLOW", 0), 0o600)
        with os.fdopen(fd, "wb") as target, bundle.open(row) as source_stream:
            for chunk in iter(lambda: source_stream.read(1024 * 1024), b""):
                target.write(chunk)
archive_path = destination / members[0]
archive_sha = hashlib.sha256(archive_path.read_bytes()).hexdigest()
if ra8b_text == "true":
    sys.path.insert(0, str(Path.cwd() / "target-source/platform"))
    from tools.platform_incident_deploy_baseline import RA8B_HOST_DIGESTS
    if (archive_sha != ra8b_archive_sha or archive_sha != RA8B_HOST_DIGESTS["archive_sha256"]
            or release_json_sha != RA8B_HOST_DIGESTS["release_json_sha256"]):
        raise SystemExit("a8b predecessor baseline archive differs from its authenticated proof")
if r2a9_text == "true":
    sys.path.insert(0, str(Path.cwd() / "target-source/platform"))
    from tools.platform_incident_deploy_baseline import R2A9_HOST_DIGESTS
    if (archive_sha != r2a9_archive_sha or archive_sha != R2A9_HOST_DIGESTS["archive_sha256"]
            or release_json_sha != R2A9_HOST_DIGESTS["release_json_sha256"]):
        raise SystemExit("2a9 predecessor baseline archive differs from its authenticated proof")
if r893_text == "true":
    sys.path.insert(0, str(Path.cwd() / "target-source/platform"))
    from tools.platform_incident_deploy_baseline import R893_HOST_DIGESTS
    if (archive_sha != r893_archive_sha or archive_sha != R893_HOST_DIGESTS["archive_sha256"]
            or release_json_sha != R893_HOST_DIGESTS["release_json_sha256"]):
        raise SystemExit("893 predecessor baseline archive differs from its authenticated proof")
if rc7_text == "true" and archive_sha != rc7_archive_sha:
    raise SystemExit("c7 predecessor baseline archive differs from its authenticated proof")
if r4ed_text == "true" and archive_sha != r4ed_archive_sha:
    raise SystemExit("4ed predecessor baseline archive differs from its authenticated proof")
if deploy_incident_text == "true":
    if (archive_sha != deploy_incident_archive_sha
            or release_json_sha != deploy_incident_release_json_sha):
        raise SystemExit("3d incident baseline archive differs from its authenticated proof")
elif deploy_incident_text != "false":
    raise SystemExit("3d incident baseline selector is malformed")
if f39_text == "true":
    if archive_sha != f39_archive_sha or release_json_sha != f39_release_json_sha:
        raise SystemExit("f39 incident baseline archive differs from its authenticated proof")
elif f39_text != "false":
    raise SystemExit("f39 incident baseline selector is malformed")
if e61_text == "true":
    if archive_sha != e61_archive_sha or release_json_sha != e61_release_json_sha:
        raise SystemExit("1e61 predecessor baseline archive differs from its authenticated proof")
elif e61_text != "false":
    raise SystemExit("1e61 predecessor baseline selector is malformed")
if p9_text == "true":
    sys.path.insert(0, str(Path.cwd() / "target-source/platform"))
    from tools.platform_p9_predecessor_attestation import P9_ARCHIVE_SHA256
    if archive_sha != P9_ARCHIVE_SHA256:
        raise SystemExit("P9 release archive differs from the C17 read-only attestation")
if p12_text == "true":
    sys.path.insert(0, str(Path.cwd() / "target-source/platform"))
    from tools.platform_p12_predecessor_attestation import (
        P12_ARCHIVE_SHA256, P12_ARTIFACTS, P12_RELEASE_JSON_SHA256,
    )
    expected_p12 = P12_ARTIFACTS[f"platform-release-artifact-{run_id}-{attempt}"]
    if (artifact_id != str(expected_p12["id"])
            or f"sha256:{digest}" != expected_p12["digest"]
            or archive_sha != P12_ARCHIVE_SHA256
            or release_json_sha != P12_RELEASE_JSON_SHA256):
        raise SystemExit("P12 release artifact differs from its fixed retained evidence proof")
    proof = json.loads(os.environ.get("BASELINE_PREDECESSOR_PROOF_JSON", ""))
    if (proof.get("archive_sha256") != archive_sha
            or proof.get("release_json_sha256") != release_json_sha
            or proof.get("source_sha") != source or proof.get("release_slug") != slug
            or proof.get("deploy_run_conclusion") != "failure"
            or proof.get("deployment_workflow_conclusion_attested") is not False):
        raise SystemExit("P12 retained predecessor proof does not bind the failed release artifact")
if incident_text == "true":
    proof = json.loads(os.environ.get("BASELINE_PREDECESSOR_PROOF_JSON", ""))
    if (proof.get("archive_sha256") != archive_sha
            or proof.get("outer_artifact_id") != artifact_id
            or proof.get("outer_artifact_digest") != f"sha256:{digest}"):
        raise SystemExit("original P archive does not match the host-predecessor proof")
provenance = json.loads((destination / members[2]).read_text(encoding="utf-8"))
if provenance != {"schema": 1, "artifact_file": members[0], "artifact_sha256": archive_sha, "source_git_commit": source}:
    raise SystemExit("original baseline provenance does not bind the exact archive")
if (destination / members[1]).read_text(encoding="ascii") != f"{archive_sha}  {members[0]}\n":
    raise SystemExit("original baseline inner archive checksum is invalid")
with tarfile.open(archive_path, "r:gz") as archive:
    try:
        manifest = archive.extractfile(f"{slug}/RELEASE.json")
        raw = manifest.read(65537) if manifest else b""
    except (KeyError, tarfile.TarError):
        raw = b""
if len(raw) > 65536 or hashlib.sha256(raw).hexdigest() != release_json_sha:
    raise SystemExit("original baseline RELEASE.json differs from the live host identity")
if deploy_incident_text == "true" and hashlib.sha256(raw).hexdigest() != deploy_incident_release_json_sha:
    raise SystemExit("3d incident baseline RELEASE.json differs from its authenticated proof")
if f39_text == "true" and hashlib.sha256(raw).hexdigest() != f39_release_json_sha:
    raise SystemExit("f39 incident baseline RELEASE.json differs from its authenticated proof")
if e61_text == "true" and hashlib.sha256(raw).hexdigest() != e61_release_json_sha:
    raise SystemExit("1e61 predecessor baseline RELEASE.json differs from its authenticated proof")
release = json.loads(raw.decode("ascii"))
if release.get("source_git_commit") != source or release.get("release_slug") != slug:
    raise SystemExit("original baseline release manifest identity is invalid")
with Path(output).open("a", encoding="utf-8") as stream:
    for key, value in (("baseline_archive_path", str(archive_path)), ("baseline_archive_sha256", archive_sha),
                       ("baseline_outer_artifact_id", artifact_id), ("baseline_outer_artifact_digest", f"sha256:{digest}"),
                       ("baseline_run_id", run_id), ("baseline_run_attempt", attempt)):
        stream.write(f"{key}={value}\n")
PY
