# Fixed P1 public-gate snippet repair

- Status: Operator procedure, available after audited C14 host-tools provisioning
- Owner: Platform release operators
- Last reviewed: 2026-12-16

Use only for release `gha-49409072065-1-1b3b150bd0b6` when the exact root-owned
mode-0644 closed snippet is the sole disk drift. The provisioning receipt's
`target_sha` is the deployable P source authenticated by its successful Security
run; `host_tools_sha` is the separate reviewed C14 source installed as the
generation. This action does not replay a deployment or alter release receipts.

## Preconditions

1. Complete ordinary C14 host-tools provisioning and retain its successful
   `HOST_TOOLS_PROVISION` marker, exact `host_tools_sha`, receipt path, and
   `receipt_sha256`. The receipt is root-owned mode 0600 under
   `/root/.oldsparky/host-tools-provision-<preflight-run-id>-<attempt>/`.
2. Verify the receipt digest against the provisioning marker and validate its
   `target_sha`, `host_tools_sha`, `manifest_sha256`, `published_generation`,
   and `self_test=passed`. Confirm the installed manifest and every member
   against that receipt. The generation path must end in the receipt's exact
   `host_tools_sha`; never use C968 or a workspace checkout.
3. Use the root console on the host. Do not invoke SSH dispatch or pass an app
   path, release slug, receipt, or snippet bytes to the repair command.

## Repair

Set `PROVISION_MARKER` to the exact successful `HOST_TOOLS_PROVISION` line.
Derive the executable generation only after matching its receipt digest and the
authenticated Security, first preflight and host-tools generation identities:

```bash
set -eu
: "${PROVISION_MARKER:?Set the exact successful HOST_TOOLS_PROVISION marker}"
HOST_TOOLS_ID="$(/usr/bin/python3.12 -I -B - "$PROVISION_MARKER" <<'PY'
import hashlib
import json
import os
import re
import stat
import subprocess
import sys

marker = re.fullmatch(
    r"HOST_TOOLS_PROVISION status=passed target_sha=([0-9a-f]{40}) "
    r"host_tools_sha=([0-9a-f]{40}) generation_inode=([0-9]+):([0-9]+) "
    r"self_test=passed receipt_sha256=([0-9a-f]{64}) receipt_path="
    r"(/root/\.oldsparky/host-tools-provision-([1-9][0-9]{0,31})-([1-9][0-9]{0,31})/provisioning-receipt\.json)",
    sys.argv[1],
)
if marker is None:
    raise SystemExit("invalid provisioning marker")
target, host, marker_dev, marker_ino, digest, path, preflight_id, preflight_attempt = marker.groups()
receipt_dir = os.path.dirname(path)
directory_stat = os.stat(receipt_dir, follow_symlinks=False)
if (
    not stat.S_ISDIR(directory_stat.st_mode) or directory_stat.st_uid != 0
    or directory_stat.st_gid != 0 or stat.S_IMODE(directory_stat.st_mode) != 0o700
):
    raise SystemExit("unsafe receipt directory")
receipt_stat = os.lstat(path)
if (
    not stat.S_ISREG(receipt_stat.st_mode) or receipt_stat.st_uid != 0
    or receipt_stat.st_gid != 0 or stat.S_IMODE(receipt_stat.st_mode) != 0o600
    or receipt_stat.st_nlink != 1
):
    raise SystemExit("unsafe provisioning receipt")
fd = os.open(path, os.O_RDONLY | os.O_NOFOLLOW | os.O_CLOEXEC)
with os.fdopen(fd, "rb") as stream:
    receipt_raw = stream.read(1_000_001)
if len(receipt_raw) > 1_000_000 or hashlib.sha256(receipt_raw).hexdigest() != digest:
    raise SystemExit("receipt digest mismatch")
receipt = json.loads(receipt_raw)
if (
    receipt.get("schema") != 1 or receipt.get("status") != "passed"
    or host != "03d8f4d1905d17b1466e70568c2d31cf93706435"
    or receipt.get("target_sha") != target or receipt.get("host_tools_sha") != host
    or receipt.get("bundle_source_sha") != host or receipt.get("self_test") != "passed"
    or receipt.get("preflight_run_id") != preflight_id
    or receipt.get("preflight_run_attempt") != int(preflight_attempt)
    or receipt.get("bundle_producer_run_id") != int(preflight_id)
    or receipt.get("bundle_producer_run_attempt") != int(preflight_attempt)
    or receipt.get("bundle_producer_workflow_path") != ".github/workflows/platform-production-deploy.yml"
    or receipt.get("published_generation") != f"/opt/oldsparky/platform/shared/host-tools/{host}"
    or type(receipt.get("published_device")) is not int
    or type(receipt.get("published_inode")) is not int
    or (receipt["published_device"], receipt["published_inode"])
    != (int(marker_dev), int(marker_ino))
):
    raise SystemExit("receipt binding mismatch")
security_run_id = receipt.get("security_run_id")
security_run_attempt = receipt.get("security_run_attempt")
if (
    not isinstance(security_run_id, str) or not re.fullmatch(r"[1-9][0-9]{0,31}", security_run_id)
    or type(security_run_attempt) is not int or security_run_attempt < 1
):
    raise SystemExit("receipt Security run identity is malformed")

api_env = {"HOME": "/root", "PATH": "/usr/bin:/bin", "LANG": "C", "LC_ALL": "C"}
if subprocess.run(
    ["/usr/bin/gh", "auth", "status"], env=api_env,
    stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL, check=False,
).returncode:
    raise SystemExit("authenticated GitHub API access is unavailable")

def workflow_attempt(run_id, attempt):
    endpoint = (
        f"repos/StrayForest/old_sparky/actions/runs/{run_id}/attempts/{attempt}"
    )
    result = subprocess.run(
        ["/usr/bin/gh", "api", "--hostname", "github.com", endpoint],
        env=api_env, stdout=subprocess.PIPE, stderr=subprocess.DEVNULL,
        timeout=20, check=False,
    )
    if result.returncode or len(result.stdout) > 1_000_000:
        raise SystemExit("authenticated workflow identity lookup failed")
    try:
        value = json.loads(result.stdout)
    except (UnicodeDecodeError, json.JSONDecodeError) as exc:
        raise SystemExit("workflow identity response is malformed") from exc
    return value

security = workflow_attempt(int(security_run_id), security_run_attempt)
if (
    security.get("id") != int(security_run_id)
    or security.get("run_attempt") != security_run_attempt
    or security.get("name") != "Platform security and build"
    or security.get("path") != ".github/workflows/platform-security.yml"
    or security.get("event") != "push" or security.get("head_branch") != "dev"
    or security.get("head_sha") != target or security.get("status") != "completed"
    or security.get("conclusion") != "success"
    or not isinstance(security.get("repository"), dict)
    or security["repository"].get("full_name") != "StrayForest/old_sparky"
):
    raise SystemExit("exact Security run does not bind the deployable target")
preflight = workflow_attempt(int(preflight_id), int(preflight_attempt))
if (
    preflight.get("id") != int(preflight_id)
    or preflight.get("run_attempt") != int(preflight_attempt)
    or preflight.get("name") != "Platform production deploy"
    or preflight.get("path") != ".github/workflows/platform-production-deploy.yml"
    or preflight.get("event") != "workflow_dispatch"
    or preflight.get("head_branch") != "dev" or preflight.get("head_sha") != target
    or preflight.get("status") != "completed" or preflight.get("conclusion") != "failure"
    or not isinstance(preflight.get("repository"), dict)
    or preflight["repository"].get("full_name") != "StrayForest/old_sparky"
):
    raise SystemExit("exact first preflight does not bind the deployable target")
if (
    type(receipt.get("preflight_failed_job_id")) is not int
    or receipt["preflight_failed_job_id"] <= 0
    or type(receipt.get("preflight_builder_job_id")) is not int
    or receipt["preflight_builder_job_id"] <= 0
    or not re.fullmatch(r"[0-9a-f]{64}", receipt.get("missing_generation_step_sha256", ""))
):
    raise SystemExit("receipt preflight job provenance is malformed")
jobs_endpoint = (
    f"repos/StrayForest/old_sparky/actions/runs/{preflight_id}/attempts/"
    f"{preflight_attempt}/jobs?per_page=100"
)
jobs_result = subprocess.run(
    ["/usr/bin/gh", "api", "--hostname", "github.com", jobs_endpoint],
    env=api_env, stdout=subprocess.PIPE, stderr=subprocess.DEVNULL,
    timeout=20, check=False,
)
if jobs_result.returncode or len(jobs_result.stdout) > 1_000_000:
    raise SystemExit("preflight job identity lookup failed")
try:
    jobs_payload = json.loads(jobs_result.stdout)
    jobs = jobs_payload.get("jobs")
except (UnicodeDecodeError, json.JSONDecodeError, AttributeError) as exc:
    raise SystemExit("preflight job response is malformed") from exc
if (
    not isinstance(jobs, list) or not jobs or len(jobs) > 100
    or type(jobs_payload.get("total_count")) is not int
    or jobs_payload["total_count"] != len(jobs)
):
    raise SystemExit("preflight job inventory is invalid")
if any(
    not isinstance(job, dict) or type(job.get("id")) is not int
    or job.get("run_id") != int(preflight_id)
    or job.get("run_attempt") != int(preflight_attempt)
    or job.get("head_sha") != target or not isinstance(job.get("name"), str)
    for job in jobs
):
    raise SystemExit("preflight job identities are malformed")
if len({job["id"] for job in jobs}) != len(jobs) or len({job["name"] for job in jobs}) != len(jobs):
    raise SystemExit("preflight job identity repeats")
# The root-owned provisioner issued this receipt only after validating the exact
# preflight job set, the single expected host-capabilities failure step, and
# that step's downloaded log with parse_missing_generation_log(). The receipt
# digest above binds that verified log hash to this exact failed-job identity.
failed_job = next((job for job in jobs if isinstance(job, dict) and job.get("id") == receipt["preflight_failed_job_id"]), None)
builder_job = next((job for job in jobs if isinstance(job, dict) and job.get("id") == receipt["preflight_builder_job_id"]), None)
if (
    failed_job is None or failed_job.get("name") != "Verify immutable production host capabilities"
    or failed_job.get("status") != "completed" or failed_job.get("conclusion") != "failure"
    or builder_job is None or builder_job.get("name") != "Build deterministic host-tools bundle in CI"
    or builder_job.get("status") != "completed" or builder_job.get("conclusion") != "success"
    or any(job.get("conclusion") == "failure" for job in jobs if job is not failed_job)
):
    raise SystemExit("preflight jobs do not match the provisioned missing-C receipt")
builder_steps = builder_job.get("steps")
for step_name in (
    "Build and verify deterministic host-tools bundle",
    "Publish exact host-tools bundle",
):
    matches = [step for step in builder_steps if isinstance(step, dict) and step.get("name") == step_name] if isinstance(builder_steps, list) else []
    if len(matches) != 1 or matches[0].get("status") != "completed" or matches[0].get("conclusion") != "success":
        raise SystemExit("preflight host-tools builder steps are incomplete")

root = receipt["published_generation"]
generation_stat = os.stat(root, follow_symlinks=False)
generation_identity = (generation_stat.st_dev, generation_stat.st_ino)
if (
    not stat.S_ISDIR(generation_stat.st_mode) or generation_stat.st_uid != 0
    or generation_stat.st_gid != 0 or stat.S_IMODE(generation_stat.st_mode) != 0o555
    or generation_identity != (int(marker_dev), int(marker_ino))
):
    raise SystemExit("unsafe generation identity")
manifest_path = os.path.join(root, "manifest.json")
manifest_stat = os.stat(manifest_path, follow_symlinks=False)
if (
    not stat.S_ISREG(manifest_stat.st_mode) or manifest_stat.st_uid != 0
    or manifest_stat.st_gid != 0 or stat.S_IMODE(manifest_stat.st_mode) != 0o444
    or manifest_stat.st_nlink != 1
):
    raise SystemExit("unsafe manifest")
manifest_fd = os.open(manifest_path, os.O_RDONLY | os.O_NOFOLLOW | os.O_CLOEXEC)
with os.fdopen(manifest_fd, "rb") as stream:
    manifest_raw = stream.read(524_289)
if (
    len(manifest_raw) > 524_288
    or hashlib.sha256(manifest_raw).hexdigest() != receipt.get("manifest_sha256")
):
    raise SystemExit("manifest digest mismatch")
manifest = json.loads(manifest_raw)
records = {
    row.get("path"): row for row in manifest.get("files", [])
    if isinstance(row, dict)
}
if (
    manifest.get("generation") != host or manifest.get("source_sha") != host
    or manifest.get("toolset_version") != receipt.get("toolset_version")
    or set(os.listdir(root)) != set(records) | {"manifest.json"}
    or "platform_nginx_public_gate.py" not in records
):
    raise SystemExit("manifest source, repair CLI, or inventory mismatch")
capability_path = os.path.join(root, "capabilities.txt")
capability_fd = os.open(capability_path, os.O_RDONLY | os.O_NOFOLLOW | os.O_CLOEXEC)
with os.fdopen(capability_fd, "rb") as stream:
    capability_raw = stream.read(65_537)
if (
    len(capability_raw) > 65_536
    or hashlib.sha256(capability_raw).hexdigest() != receipt.get("capabilities_sha256")
):
    raise SystemExit("capabilities digest mismatch")
for name, record in records.items():
    if not isinstance(name, str) or "/" in name or name.startswith(".") or type(record.get("mode")) is not int:
        raise SystemExit("invalid manifest member")
    member_path = os.path.join(root, name)
    member_stat = os.stat(member_path, follow_symlinks=False)
    if (
        not stat.S_ISREG(member_stat.st_mode) or member_stat.st_uid != 0
        or member_stat.st_gid != 0 or stat.S_IMODE(member_stat.st_mode) != record["mode"]
        or member_stat.st_nlink != 1
    ):
        raise SystemExit("unsafe host-tools member")
    member_fd = os.open(member_path, os.O_RDONLY | os.O_NOFOLLOW | os.O_CLOEXEC)
    with os.fdopen(member_fd, "rb") as stream:
        data = stream.read(8_388_609)
    if len(data) > 8_388_608 or hashlib.sha256(data).hexdigest() != record.get("sha256"):
        raise SystemExit("host-tools member digest mismatch")
after_stat = os.stat(root, follow_symlinks=False)
if (after_stat.st_dev, after_stat.st_ino) != generation_identity:
    raise SystemExit("published generation changed during validation")
print(host, receipt["manifest_sha256"], receipt["capabilities_sha256"])
PY
)"
read -r HOST_TOOLS_SHA MANIFEST_SHA256 CAPABILITIES_SHA256 <<< "$HOST_TOOLS_ID"
HOST_TOOLS_DIR="/opt/oldsparky/platform/shared/host-tools/${HOST_TOOLS_SHA}"
HOST_TOOLS_CONTRACT="$(/usr/bin/python3.12 -I -B "$HOST_TOOLS_DIR/platform_workflow_remote_dispatch.py" host-contract "$HOST_TOOLS_SHA" "$MANIFEST_SHA256" "$CAPABILITIES_SHA256")"
test "$HOST_TOOLS_CONTRACT" = "HOST_TOOLS_CONTRACT source_sha=$HOST_TOOLS_SHA generation=$HOST_TOOLS_SHA manifest_sha256=$MANIFEST_SHA256 capabilities_sha256=$CAPABILITIES_SHA256"
/usr/bin/python3.12 -I -B "$HOST_TOOLS_DIR/platform_nginx_public_gate.py" repair-incident-open-gate
```

The command takes the canonical release and retained-load locks exclusively
in production order. It revalidates the P1/E pointers and immutable receipt,
stage, host-proof and CI graph; rejects transaction, operation, reclose and
migration markers; verifies the unchanged vhost, active Nginx/API serving and
the fixed quiescent Cloudflare updater state. It accepts only the exact pinned
closed snippet, root:root mode 0644. It atomically restores only the pinned
open snippet, then validates `nginx -t`, effective configuration projection
and final file identity. It never reloads Nginx or changes receipts.

Success prints the fixed release identity, before/after hashes, original opened
receipt/stage/host-proof/candidate-receipt hashes, operation ID and
`nginx_reload=false`; retain that output with the authenticated operator record.
On any refusal, stop and use the owning recovery procedure. Do not edit the
snippet, supply alternate inputs, or retry outside the fixed precheck.

## Verify the pinned updater before another release

After the repair command succeeds, run the already-installed Cloudflare
maintenance unit through systemd. Its `ExecStart` is pinned by P1's immutable
host-tools pin; do not invoke the updater script directly, reset its failure
state, or reload Nginx by hand. Run the following in the same shell session as
the provisioning validation block above; it refuses if that validated C14
identity is unavailable or changed:

```bash
set -eu
: "${HOST_TOOLS_DIR:?Run the provisioning validation block in this shell first}"
: "${HOST_TOOLS_SHA:?Run the provisioning validation block in this shell first}"
: "${MANIFEST_SHA256:?Run the provisioning validation block in this shell first}"
: "${CAPABILITIES_SHA256:?Run the provisioning validation block in this shell first}"
test "$HOST_TOOLS_SHA" = "03d8f4d1905d17b1466e70568c2d31cf93706435"
test "$HOST_TOOLS_DIR" = "/opt/oldsparky/platform/shared/host-tools/$HOST_TOOLS_SHA"
HOST_TOOLS_CONTRACT="$(/usr/bin/python3.12 -I -B "$HOST_TOOLS_DIR/platform_workflow_remote_dispatch.py" host-contract "$HOST_TOOLS_SHA" "$MANIFEST_SHA256" "$CAPABILITIES_SHA256")"
test "$HOST_TOOLS_CONTRACT" = "HOST_TOOLS_CONTRACT source_sha=$HOST_TOOLS_SHA generation=$HOST_TOOLS_SHA manifest_sha256=$MANIFEST_SHA256 capabilities_sha256=$CAPABILITIES_SHA256"
sudo -n /usr/bin/systemctl start deadlock-cloudflare-ips.service
sudo -n /usr/bin/systemctl show deadlock-cloudflare-ips.service \
  --property=Result --property=ExecMainCode --property=ExecMainStatus \
  --property=ActiveState --property=SubState --property=MainPID \
  --property=ControlPID --property=ControlGroup
sudo -n /usr/bin/systemctl list-jobs --no-legend --no-pager
sudo -n /usr/sbin/nginx -t
sudo -n /usr/bin/python3.12 -I -B - "$HOST_TOOLS_DIR/platform_nginx_public_gate.py" <<'PY'
import json
import runpy
import sys

helper = runpy.run_path(sys.argv[1])
certificate_reader = helper["_origin_certificate_der"]
request = helper["_https_response"]
certificate = certificate_reader()
root_status, _, _ = request("127.0.0.1", "/", certificate)
live_status, live_body, _ = request(
    "127.0.0.1", "/api/v1/health/live", certificate,
)
try:
    live = json.loads(live_body.decode("utf-8"))
except (UnicodeError, json.JSONDecodeError) as exc:
    raise SystemExit("origin API health response is invalid") from exc
if (
    root_status != 200 or live_status != 200
    or not isinstance(live, dict) or live.get("status") != "ok"
    or live.get("service") != "deadlock-platform-api"
):
    raise SystemExit("public origin health check failed")
print("P1 origin health: ok")
PY
```

Continue only when the service reports `Result=success`, `ExecMainCode=1`,
`ExecMainStatus=0`, `ActiveState=inactive`, `SubState=dead`, zero `MainPID` and
`ControlPID`, and an empty `ControlGroup`; require no rows from
`systemctl list-jobs --no-legend --no-pager`, successful `nginx -t`, and the exact loopback origin/API health
result above. The Python check loads only the manifest-verified C14 generation
and pins the served certificate before requesting the local vhost. These checks
establish a successful run of the pinned updater before the next release's
strict runtime proof. If start or any check fails, stop and retain the repair
output and unit status for the release operator. Do not retry, reset failure
state, or continue to deployment without a newly reviewed procedure.
