set -euo pipefail
test -f "$RUNNER_TEMP/deploy-input/platform-production-deploy-input.json" && test ! -L "$RUNNER_TEMP/deploy-input/platform-production-deploy-input.json"
/usr/bin/python3 - "$RUNNER_TEMP/deploy-input/platform-production-deploy-input.json" "$TARGET_SHA" "$DEPLOY_MODE" "$RUNTIME_PROFILE" "$WEB_COMPRESSION" "$CLASSIFIER_RUN_ID" "$CLASSIFIER_RUN_ATTEMPT" <<'PY'
import json
from pathlib import Path
import re
import sys

path, target_sha, mode, runtime_profile, web_compression, run_id, attempt = sys.argv[1:]
payload = json.loads(Path(path).read_text(encoding="utf-8"))
expected = {
    "schema", "mode", "runtime_profile", "release_slug", "target_sha",
    "artifact_remote_dir", "classifier_run_id", "classifier_run_attempt",
    "web_compression",
}
if set(payload) != expected:
    raise SystemExit("deployment handoff schema is not closed")
if payload.get("schema") not in (1, "1"):
    raise SystemExit("deployment handoff schema version is invalid")
if payload.get("mode") != mode or payload.get("mode") != "deploy":
    raise SystemExit("deployment handoff mode is not deploy")
if payload.get("runtime_profile") != runtime_profile:
    raise SystemExit("deployment handoff runtime profile mismatch")
if payload.get("web_compression") != web_compression:
    raise SystemExit("deployment handoff compression mismatch")
if payload.get("target_sha") != target_sha or re.fullmatch(r"[0-9a-f]{40}", target_sha) is None:
    raise SystemExit("deployment handoff exact target SHA mismatch")
if re.fullmatch(r"[1-9][0-9]{0,31}", str(payload.get("classifier_run_id"))) is None or payload.get("classifier_run_id") != run_id:
    raise SystemExit("deployment handoff classifier run mismatch")
if re.fullmatch(r"[1-9][0-9]{0,31}", str(payload.get("classifier_run_attempt"))) is None or payload.get("classifier_run_attempt") != attempt:
    raise SystemExit("deployment handoff classifier attempt mismatch")
release_slug = payload.get("release_slug")
if (
    not isinstance(release_slug, str)
    or re.fullmatch(r"gha-[1-9][0-9]{0,31}-[1-9][0-9]{0,31}-[0-9a-f]{12}", release_slug) is None
    or not release_slug.endswith(f"-{target_sha[:12]}")
):
    raise SystemExit("deployment handoff release slug is not source-bound")
if re.fullmatch(r"/tmp/old-sparky-platform-artifact-[1-9][0-9]{0,31}-[1-9][0-9]{0,31}", str(payload.get("artifact_remote_dir"))) is None:
    raise SystemExit("deployment handoff artifact path is unsafe")
print("closed deployment handoff accepted for exact target SHA")
PY
