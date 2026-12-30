#!/usr/bin/env python3
"""Control one short-lived Cloudflare route from the trusted deployment and QA workflows."""

from __future__ import annotations

import base64
from dataclasses import dataclass
import hashlib
import http.client
import ipaddress
import json
import os
from pathlib import Path
import re
import secrets
import sys
import tempfile
import time

REPO = "StrayForest/old_sparky"
DEPLOY = ".github/workflows/platform-production-deploy.yml"
QA = ".github/workflows/platform-postdeploy-live-qa.yml"
DOMAIN = "old-sparky.com"
PATTERN = DOMAIN + "/*"
DRAFT = (DOMAIN + "/draft*", "old-sparky-draft")
BOT = "github-actions[bot]"
NUMBER = r"[1-9][0-9]{0,17}"
HEX_ID = r"[a-f0-9]{32}"
SOURCE = r"[a-f0-9]{40}"
MARKER = "X-Old-Sparky-Maintenance"
# Leave room for setup, finalization and the current request in the eight-minute job.
deadline = float("inf")
FILES = {
    "platform/deploy/maintenance/worker.js": "7ce9e6d366aeb59341ed77401fa16eadcc037ed8e3475bbb8385d5eeaf27158a",
    "platform/deploy/maintenance/index.html": "50299d1f485f7669da9fdf5c886531d9f1fd58572c96ad66aa005c8d7126f811",
    "platform/apps/platform_web/public/assets/main_logo/old-sparky-arena-logo-v3.webp":
        "486c426fd09863032d82355eebb358e2060b04ddd97ddeeacc2832900ec62909",
    "platform/apps/platform_web/public/assets/background/old-sparky-modern-city-v2.webp":
        "8e047b43678d746c6467cdb04da8b87c0d9f791304ab29382b878dd5588eb322",
}


class Refusal(Exception):
    """Only fixed diagnostics may reach the Actions log."""


def require(condition, reason):
    if not condition:
        raise Refusal(reason)


def digest(raw):
    return hashlib.sha256(raw).hexdigest()


def encode(value):
    return json.dumps(value, sort_keys=True, separators=(",", ":"), allow_nan=False).encode("ascii")


def request(host, path, *, stage="edge", method="GET", headers=None, body=None, limit=2_000_000, status=200):
    # No redirect following, proxy inheritance, retry of writes, or response logging.
    require(time.monotonic() < deadline, "maintenance time budget exhausted")
    connection = http.client.HTTPSConnection(host, timeout=15)
    try:
        connection.request(method, path, body=body, headers={"User-Agent": "OldSparky-maintenance", **(headers or {})})
        response = connection.getresponse()
        require(response.status == status, f"{stage} HTTP {response.status}")
        raw = response.read(limit + 1)
        require(len(raw) <= limit, f"{stage} oversize response")
        return raw, response.headers
    except (OSError, http.client.HTTPException):
        raise Refusal(f"{stage} transport unavailable") from None
    finally:
        connection.close()


def github(path, *, raw=False):
    data, _ = request("api.github.com", f"/repos/{REPO}{path}", stage="GitHub", headers={
        "Authorization": "Bearer " + os.environ["GH_TOKEN"],
        "Accept": "application/vnd.github.raw+json" if raw else "application/vnd.github+json",
    }, limit=131072 if raw else 5_000_000)
    return data if raw else json.loads(data)


def cf(path, method="GET", data=None, *, boundary=None):
    headers = {"Authorization": "Bearer " + os.environ["CLOUDFLARE_API_TOKEN"]}
    if boundary:
        headers.update({"Content-Type": f"multipart/form-data; boundary={boundary}", "If-None-Match": "*"})
    elif data is not None:
        headers["Content-Type"] = "application/json"
        data = encode(data)
    if path.startswith("/zones?"):
        stage = "CF zone"
    elif "/workers/routes" in path:
        stage = "CF route " + method
    elif path.endswith("/subdomain"):
        stage = "CF preview"
    else:
        stage = {"GET": "CF script read", "PUT": "CF upload", "DELETE": "CF script removal"}[method]
    raw, _ = request("api.cloudflare.com", "/client/v4" + path, stage=stage, method=method, headers=headers, body=data)
    answer = json.loads(raw)
    require(isinstance(answer, dict) and answer.get("success") is True
            and answer.get("errors", []) == [] and ("result" in answer or method == "DELETE"),
            f"{stage} refused")
    result = answer.get("result")
    if method == "GET":
        require(isinstance(result, list), "invalid Cloudflare list")
        info = answer.get("result_info")
        if info is not None:
            expected = {"page": 1, "total_pages": 1, "count": len(result), "total_count": len(result)}
            require(isinstance(info, dict) and not info.get("cursor") and not info.get("cursors")
                    and all(key not in info or type(info[key]) is int and info[key] == value
                            for key, value in expected.items()), "incomplete Cloudflare list")
    return result


@dataclass(frozen=True)
class Owner:
    run: str
    attempt: str
    sha: str

    def __post_init__(self):
        require(re.fullmatch(NUMBER, self.run) and re.fullmatch(NUMBER, self.attempt)
                and re.fullmatch(SOURCE, self.sha), "invalid release identity")

    @property
    def key(self):
        return f"{self.run}.{self.attempt}.{self.sha}"

    @property
    def script(self):
        return f"osa-maint-{self.run}-{self.attempt}-{self.sha[:12]}"


# This exact reopen stopped at route confirmation, before issuing a Worker DELETE.
DETACHED = Owner("52761478994", "1", "e75cedce526ce1ad30ae99677f09bc998324b910")
DETACHED_ROUTE = "14e3e046a5f84bd88b8b813221a01486"
DETACHED_BINDING = "0ca449e9f48a406739c3891fd6a1e744e091928412090c560ab28614f3790bdb"
UNDEPLOYED = "fc70d027c5f43616560b17449e48ffc23c489ff5"
# Exact job IDs, names, conclusions and step counts on the undeployed commit.
SECURITY_JOBS = [
    (163331647533, "status-start", "success", 3),
    (163331648068, "CI route classifier", "success", 10),
    (163331651165, "Authenticate internal baseline runtime proof", "skipped", 0),
    (163331854046, "Exact-source host-tools pin preflight", "success", 7),
    (163332007953, "Backend DB-free contours", "success", 12),
    (163332008023, "Backend PostgreSQL and Redis integration", "success", 13),
    (163332008073, "Security gates", "success", 8),
    (163332008076, "Conditional release runtime fixture", "success", 12),
    (163332008085, "Backend privileged ephemeral contour (recovery-first)", "success", 19),
    (163332008088, "Python quality", "success", 8),
    (163332008102, "Backend privileged ephemeral contour (remaining)", "success", 19),
    (163332008115, "web-quality", "success", 8),
    (163332008135, "Documentation consistency", "success", 5),
    (163332008146, "Migration scenarios", "success", 11),
    (163332008169, "Web hermetic build", "success", 11),
    (163332008176, "Backend privileged ephemeral contour (rollback-restore)", "success", 19),
    (163332008302, "Backend privileged ephemeral contour (recovery-second)", "success", 19),
    (163332008508, "Verification contract", "success", 13),
    (163332011602, "Trusted dev immutable release runtime", "skipped", 0),
    (163332444215, "Web hermetic smoke (desktop-mobile)", "failure", 13),
    (163332444274, "Web hermetic core", "success", 19),
    (163332444348, "Web hermetic smoke (wide-tablet)", "success", 13),
    (163335792839, "Web hermetic", "failure", 8),
    (163336341493, "Backend aggregate", "success", 8),
    (163336523497, "status-final", "failure", 6),
    (163336650281, "Dispatch exact baseline proof finalizer", "skipped", 0),
]
AUTO_JOBS = [
    (163336690582, "dispatch", "skipped", 0),
    (163336692406, "Wait for exact host-tools generation readiness", "skipped", 0),
    (163336692804, "Revalidate exact source and dispatch normal production child", "skipped", 0),
    (163336787866, "Verify exact source-bound restore-verified backup", "skipped", 0),
]


def actions_run(owner, path, *, parent=False):
    run = github("/actions/runs/" + owner.run)
    require(run["id"] == int(owner.run) and run["run_attempt"] == int(owner.attempt)
            and run["head_sha"] == owner.sha and run["head_branch"] == "dev"
            and run["repository"]["full_name"] == run["head_repository"]["full_name"] == REPO
            and run["path"] == path and run["event"] == "workflow_dispatch"
            and (parent or run["actor"]["login"] == run["triggering_actor"]["login"] == BOT),
            "untrusted workflow run")
    return run


def inventory(owner):
    page = github(f"/actions/runs/{owner.run}/attempts/{owner.attempt}/jobs?per_page=100")
    jobs = page["jobs"]
    require(isinstance(jobs, list) and 0 < len(jobs) == page["total_count"] < 100
            and all(job["head_sha"] == owner.sha and job["run_id"] == int(owner.run)
                    and job["run_attempt"] == int(owner.attempt) for job in jobs),
            "incomplete job inventory")
    return jobs


def require_pass(rows, name):
    found = [row for row in rows if row["name"] == name]
    require(len(found) == 1 and found[0]["status"] == "completed" and found[0]["conclusion"] == "success",
            "required workflow evidence missing")
    return found[0]


def validate_caller(phase):
    env = os.environ
    source = env["GITHUB_SHA"]
    current = Owner(env["GITHUB_RUN_ID"], env["GITHUB_RUN_ATTEMPT"], source)
    workflow = DEPLOY if phase == "activate" else QA
    require(phase in ("activate", "confirm", "release") and env["GITHUB_REPOSITORY"] == REPO
            and env["GITHUB_REF"] == "refs/heads/dev" and env["GITHUB_EVENT_NAME"] == "workflow_dispatch"
            and env["GITHUB_WORKFLOW_REF"] == f"{REPO}/{workflow}@refs/heads/dev"
            and env["GITHUB_ACTOR"] == env["GITHUB_TRIGGERING_ACTOR"] == BOT,
            "untrusted workflow context")
    run = actions_run(current, workflow)
    require(run["status"] == "in_progress" and run["conclusion"] is None
            and github("/git/ref/heads/dev")["object"]["sha"] == source, "obsolete workflow")
    jobs = inventory(current)
    if phase == "activate":
        require(env["DEPLOY_MODE"] in ("deploy", "baseline-reconcile"), "operation outside deployment")
        require_pass(jobs, "Candidate acceptance required gate")
        return current

    owner = Owner(env["PARENT_RUN"], env["PARENT_ATTEMPT"], env["TARGET_SHA"])
    require(owner.sha == source and current.attempt == "1"
            and run["display_title"] == f"Automatic post-deploy QA parent={owner.run}.{owner.attempt} source={source}",
            "unbound QA handoff")
    parent = actions_run(owner, DEPLOY, parent=True)
    parent_jobs = inventory(owner)
    require_pass(parent_jobs, "Deploy production")
    if parent["actor"]["login"] != BOT:
        require(parent["actor"]["type"] == "User" and parent["display_title"] == "Platform production deploy",
                "unexpected manual parent")
        return None  # The existing exceptional manual path has no maintenance authority.
    require(parent["triggering_actor"]["login"] == BOT, "unexpected parent rerun")
    if phase == "release":
        require_delivery(parent, parent_jobs, jobs)
    return owner


def require_delivery(parent, parent_jobs, jobs):
    require(parent["status"] == "completed" and parent["conclusion"] == "success", "deploy not successful")
    handoff = require_pass(parent_jobs, "Dispatch automatic post-deploy live QA")
    require_pass(handoff["steps"], "Dispatch sequencer and bind its exact run ID")
    require_pass(handoff["steps"], "Upload parent-issued exact-child authorization")
    sequence = require_pass(jobs, "Validate deployment and run ordered live QA")
    for step in ("Dispatch public production QA", "Upload exact public child receipt",
                 "Require exact public success and dispatch UserQA", "Upload exact UserQA child receipt",
                 "Require exact UserQA and cleanup success"):
        require_pass(sequence["steps"], step)
    return handoff, sequence


def render(files, owner):
    worker, page, logo, city = (files[name] for name in FILES)
    require(all(digest(files[name]) == checksum for name, checksum in FILES.items()), "unverified page or script")
    html = page.decode("utf-8")
    for marker, asset in (("__OLD_SPARKY_LOGO__", logo), ("__OLD_SPARKY_CITY__", city)):
        require(html.count(marker) == 1, "invalid asset placeholder")
        html = html.replace(marker, "data:image/webp;base64," + base64.b64encode(asset).decode("ascii"))
    styles = re.findall(r"<style>(.*?)</style>", html, re.DOTALL)
    require(len(styles) == 1, "invalid inline style")
    style = base64.b64encode(hashlib.sha256(styles[0].encode("utf-8")).digest()).decode("ascii")
    for token, value in (("OWNER", owner.key), ("STYLE", style), ("HTML", html)):
        marker = encode(f"__MAINTENANCE_{token}__")
        require(worker.count(marker) == 1, "invalid worker placeholder")
        worker = worker.replace(marker, encode(value))
    return worker, html.encode("utf-8")


def trace_address(raw, version):
    body, separator, code = raw.decode("ascii").rpartition("\n")
    require(separator and code == "200" and len(raw) <= 4096, "unverified egress response")
    fields = [line.partition("=") for line in body.splitlines()]
    require([value for key, _, value in fields if key == "h"] == [DOMAIN], "unexpected trace host")
    addresses = [value for key, _, value in fields if key == "ip"]
    require(len(addresses) == 1, "ambiguous egress")
    address = ipaddress.ip_address(addresses[0])
    require(address.version == version and address.is_global and not address.is_multicast
            and not address.is_reserved and str(address) == addresses[0] and "%" not in addresses[0]
            and (version == 4 or address in ipaddress.ip_network("2000::/3")), "untrusted egress")
    return str(address)


def load_transport(owner):
    # Reuse the reviewed exact pinned-host-key transport without a checkout.
    raw = github(f"/contents/platform/tools/platform_host_tools_installed_check.py?ref={owner.sha}", raw=True)
    require(digest(raw) == "5f7751e8902a2a4a90b75b202797df4ddb2a7a42ac4e126e53e726349c6a1c66",
            "unverified SSH transport")
    transport = {"__name__": "pinned_transport"}
    exec(compile(raw, "platform_host_tools_installed_check.py", "exec"), transport)
    return transport


def production_addresses(owner):
    transport = load_transport(owner)
    host = os.environ.pop("PROD_SSH_HOST")
    user = os.environ.pop("PROD_SSH_USER")
    key = os.environ.pop("PROD_SSH_KEY")
    require(re.fullmatch(r"[a-zA-Z0-9][a-zA-Z0-9.-]{0,252}", host)
            and re.fullmatch(r"[a-zA-Z0-9_][a-zA-Z0-9_.-]{0,63}", user), "invalid SSH identity")
    environment = dict(os.environ)
    try:
        # Never pass runner tokens or application secrets to an SSH subprocess.
        os.environ.clear()
        os.environ.update({"PATH": "/usr/bin:/bin", "LC_ALL": "C"})
        with tempfile.TemporaryDirectory(dir=environment["RUNNER_TEMP"]) as root:
            _, remote, created = transport["_safe_host_ssh"](host, user, key, Path(root))
            require(created, "unexpected SSH material")
            pair = []
            for version in (4, 6):
                command = (
                    "/usr/bin/setpriv --reuid=nobody --regid=nogroup --clear-groups --no-new-privs "
                    f"/usr/bin/env -i /usr/bin/curl -q -{version} --silent --fail --noproxy '*' "
                    "--proto '=https' --max-redirs 0 --connect-timeout 5 --max-time 10 --max-filesize 4000 "
                    "--write-out '\\n%{response_code}' https://old-sparky.com/cdn-cgi/trace"
                )
                result = transport["_run"]([*remote, command], timeout=25, max_output=4096)
                pair.append(trace_address(result, version))
    finally:
        os.environ.clear()
        os.environ.update(environment)
    if re.fullmatch(r"[0-9.]+", host):
        require(host == pair[0], "production address mismatch")
    return pair


def multipart(module, pair):
    boundary = secrets.token_hex(24)
    metadata = {
        "main_module": "worker.js", "compatibility_date": "2026-09-04",
        "bindings": [{"name": "QA_IPV4", "type": "secret_text", "text": pair[0]},
                     {"name": "QA_IPV6", "type": "secret_text", "text": pair[1]}],
    }
    raw = (
        f'--{boundary}\r\nContent-Disposition: form-data; name="metadata"\r\n'
        'Content-Type: application/json\r\n\r\n'
    ).encode() + encode(metadata) + (
        f'\r\n--{boundary}\r\nContent-Disposition: form-data; name="worker.js"; filename="worker.js"\r\n'
        'Content-Type: application/javascript+module\r\n\r\n'
    ).encode() + module + f"\r\n--{boundary}--\r\n".encode()
    return raw, boundary


def verify_public():
    _, headers = request(DOMAIN, "/?reopened=" + secrets.token_hex(8), status=200)
    require(headers.get(MARKER) is None, "maintenance still visible")


def verify_visitor(owner, html):
    for path, body, mime in (("/", html, "text/html"), ("/api/", b'{"status":"maintenance"}', "application/json")):
        data, headers = request(DOMAIN, path + "?maintenance=" + secrets.token_hex(8), status=503, limit=131072)
        require(data == body and headers.get(MARKER) == owner.key
                and headers.get("Retry-After") == "60" and "no-store" in headers.get("Cache-Control", "")
                and headers.get("Content-Type", "").split(";")[0] == mime, "visitor maintenance proof missing")


def wait_for_cover(owner, html):
    for attempt in range(12):
        require(time.monotonic() < deadline, "maintenance time budget exhausted")
        try:
            verify_visitor(owner, html)
            return
        except (OSError, http.client.HTTPException, Refusal):
            if attempt == 11:
                raise Refusal("maintenance propagation failed") from None
            time.sleep(5)


def evidence(owner, fingerprint):
    jobs = inventory(owner)
    job = require_pass(jobs, "Cover production / Guard maintenance route")
    require_pass(job["steps"], "Maintenance binding " + fingerprint)


def previous_owner(script, successor):
    match = re.fullmatch(rf"osa-maint-({NUMBER})-({NUMBER})-([a-f0-9]{{12}})", script)
    require(match and int(match[1]) < int(successor.run), "unrecognized or newer route")
    sha = github("/actions/runs/" + match[1])["head_sha"]
    prior = Owner(match[1], match[2], sha)
    run = actions_run(prior, DEPLOY)
    require(prior.script == script and run["status"] == "completed" and run["conclusion"] in ("success", "failure"),
            "previous deployment not terminal")
    if prior.sha != successor.sha:
        comparison = github(f"/compare/{prior.sha}...{successor.sha}?per_page=1")
        require(comparison["status"] == "ahead" and comparison["merge_base_commit"]["sha"] == prior.sha,
                "divergent maintenance owner")
    require_terminal_qa(prior, run)
    return prior


def require_terminal_qa(prior, run):
    for workflow in ("platform-live-launch.yml", "platform-live-user-qa.yml", "platform-postdeploy-live-qa.yml"):
        page = github(f"/actions/workflows/{workflow}/runs?head_sha={prior.sha}&per_page=100")
        runs = page["workflow_runs"]
        require(len(runs) == page["total_count"] < 100 and all(
            item["status"] == "completed" and item["head_sha"] == prior.sha
            and item["path"] == ".github/workflows/" + workflow for item in runs
        ), "previous QA may still be active")
    if run["conclusion"] == "success":
        title = f"Automatic post-deploy QA parent={prior.run}.{prior.attempt} source={prior.sha}"
        matches = [item for item in runs if item["display_title"] == title]
        require(len(matches) == 1 and matches[0]["actor"]["login"] == matches[0]["triggering_actor"]["login"] == BOT
                and matches[0]["event"] == "workflow_dispatch" and matches[0]["head_branch"] == "dev"
                and matches[0]["run_attempt"] == 1 and matches[0]["conclusion"] in ("failure", "cancelled"),
                "missing terminal failed QA evidence")


def require_detached_history():
    parent = actions_run(DETACHED, DEPLOY)
    parent_jobs = inventory(DETACHED)
    require(len(parent_jobs) == 20 and all(
        job["status"] == "completed" and job["conclusion"] in ("success", "skipped") for job in parent_jobs
    ), "unexpected historical deployment")
    activation = require_pass(parent_jobs, "Cover production / Guard maintenance route")
    require(activation["id"] == 163306424154
            and require_pass(parent_jobs, "Candidate acceptance required gate")["id"] == 163306320150
            and require_pass(parent_jobs, "Deploy production")["id"] == 163306697173,
            "wrong historical deployment")
    require_pass(activation["steps"], "Apply exact maintenance policy")
    require_pass(activation["steps"], "Maintenance binding " + DETACHED_BINDING)

    sequencer = Owner("52763387658", "1", DETACHED.sha)
    run = actions_run(sequencer, QA)
    jobs = inventory(sequencer)
    require(run["display_title"] == f"Automatic post-deploy QA parent=52761478994.1 source={DETACHED.sha}"
            and run["status"] == "completed" and run["conclusion"] == "failure" and len(jobs) == 3,
            "wrong historical QA run")
    handoff, sequence = require_delivery(parent, parent_jobs, jobs)
    confirm = require_pass(jobs, "Confirm maintenance at handoff / Guard maintenance route")
    require(handoff["id"] == 163309411229 and confirm["id"] == 163309593136 and sequence["id"] == 163309741654,
            "wrong historical handoff")
    require_pass(confirm["steps"], "Apply exact maintenance policy")
    reopen = [job for job in jobs if job["name"] == "Reopen after verified cleanup / Guard maintenance route"]
    require(len(reopen) == 1 and reopen[0]["id"] == 163313640031 and reopen[0]["status"] == "completed"
            and reopen[0]["conclusion"] == "failure" and [
                (step["number"], step["name"], step["status"], step["conclusion"]) for step in reopen[0]["steps"]
            ] == [
                (1, "Set up job", "completed", "success"),
                (2, "Apply exact maintenance policy", "completed", "failure"),
                (3, "Maintenance binding ", "completed", "skipped"),
                (4, "Complete job", "completed", "success"),
            ], "wrong historical reopen failure")
    for run_id, workflow, job_ids in (
        ("52763501244", "platform-live-launch.yml", {163309972692, 163310214687, 163312339751}),
        ("52764270256", "platform-live-user-qa.yml", {163312575936, 163312793929}),
    ):
        child = Owner(run_id, "1", DETACHED.sha)
        result = actions_run(child, ".github/workflows/" + workflow)
        rows = inventory(child)
        require(result["status"] == "completed" and result["conclusion"] == "success"
                and len(rows) == len(job_ids) and {row["id"] for row in rows} == job_ids
                and all(row["status"] == "completed" and row["conclusion"] == "success" for row in rows),
                "historical QA child unconfirmed")
    require_terminal_qa(DETACHED, parent)


def require_undeployed_parent():
    # These are two frozen observations on the same push. The Actions run
    # endpoint does not expose a workflow_run parent ID.
    actor_id = None
    failures = []
    for run_id, workflow_id, path, event, result, created, updated in (
        ("52769878476", 339062797, "platform-security.yml", "push", "failure",
         "2026-12-30T14:27:04Z", "2026-12-30T14:35:21Z"),
        ("52771363421", 340729517, "platform-production-autodeploy.yml", "workflow_run", "skipped",
         "2026-12-30T14:35:24Z", "2026-12-30T14:35:25Z"),
    ):
        run = github("/actions/runs/" + run_id)
        require(run["id"] == int(run_id) and run["workflow_id"] == workflow_id
                and type(run["run_attempt"]) is int and run["run_attempt"] == 1
                and run["repository"]["full_name"] == run["head_repository"]["full_name"] == REPO
                and run["path"] == ".github/workflows/" + path and run["event"] == event
                and run["head_sha"] == run["head_commit"]["id"] == UNDEPLOYED and run["head_branch"] == "dev"
                and run["status"] == "completed" and run["conclusion"] == result
                and run["created_at"] == created and run["updated_at"] == updated, "wrong undeployed run")
        for actor in (run["actor"], run["triggering_actor"]):
            require(actor["type"] == "User" and type(actor["id"]) is int and actor["id"] > 0
                    and actor_id in (None, actor["id"]), "wrong undeployed actor")
            actor_id = actor["id"]
        jobs = inventory(Owner(run_id, "1", UNDEPLOYED))
        require(all(job["status"] == "completed" and job["head_branch"] == "dev" and isinstance(job["steps"], list)
                    for job in jobs), "incomplete undeployed jobs")
        for job in jobs:
            for step in job["steps"]:
                require(step["status"] == "completed" and step["conclusion"] in ("success", "skipped", "failure"),
                        "incomplete undeployed step")
                if step["conclusion"] == "failure":
                    failures.append((job["id"], step["number"], step["name"]))
        observed = sorted((job["id"], job["name"], job["conclusion"], len(job["steps"])) for job in jobs)
        require(observed == (SECURITY_JOBS if event == "push" else AUTO_JOBS), "changed undeployed job inventory")
    require(sorted(failures) == [
        (163332444215, 7, "Run exact smoke project pair on isolated runner"),
        (163335792839, 4, "Require every Web build, core and smoke shard to succeed"),
        (163336523497, 2, "Report platform security build result"),
    ], "wrong Security failure")
    page = github(f"/actions/workflows/platform-production-deploy.yml/runs?head_sha={UNDEPLOYED}&per_page=100")
    require(type(page["total_count"]) is int and page["total_count"] == 0 and page["workflow_runs"] == [],
            "intervening deployment cannot be excluded")


def require_first_successor(owner):
    # A rerun, a second dispatch or a later commit must never retry an uncertain DELETE.
    require(owner.attempt == "1" and int(owner.run) > 52771363421 and os.environ["DEPLOY_MODE"] == "deploy",
            "not the first deployment")
    for sha, parent in ((owner.sha, UNDEPLOYED), (UNDEPLOYED, DETACHED.sha)):
        commit = github("/git/commits/" + sha)
        require(commit["sha"] == sha and [item["sha"] for item in commit["parents"]] == [parent],
                "not the immediate successor")
    require_undeployed_parent()
    page = github("/actions/workflows/platform-production-deploy.yml/runs"
                  f"?head_sha={owner.sha}&branch=dev&event=workflow_dispatch&per_page=100")
    runs = page["workflow_runs"]
    require(len(runs) == page["total_count"] == 1 and runs[0]["id"] == int(owner.run)
            and runs[0]["head_sha"] == owner.sha and runs[0]["run_attempt"] == 1
            and runs[0]["path"] == DEPLOY and runs[0]["event"] == "workflow_dispatch"
            and validate_caller("activate") == owner, "ambiguous successor deployment")


class Maintenance:
    def __init__(self, owner):
        self.owner = owner
        self.files = {path: github(f"/contents/{path}?ref={owner.sha}", raw=True) for path in FILES}
        self.module, self.html = render(self.files, owner)
        account = os.environ["CLOUDFLARE_ACCOUNT_ID"]
        require(re.fullmatch(HEX_ID, account), "invalid account")
        zones = cf(f"/zones?name={DOMAIN}&account.id={account}")
        require(len(zones) == 1 and zones[0]["account"]["id"] == account and zones[0]["name"] == DOMAIN
                and zones[0]["status"] == "active" and re.fullmatch(HEX_ID, zones[0]["id"]), "wrong active zone")
        self.routes = f"/zones/{zones[0]['id']}/workers/routes"
        self.scripts = f"/accounts/{account}/workers/scripts"
        self.draft_id = None

    def route(self):
        routes = cf(self.routes)
        require(isinstance(routes, list) and all(
            isinstance(row, dict) and isinstance(row.get("id"), str) and re.fullmatch(HEX_ID, row["id"])
            and isinstance(row.get("script"), str) and row["script"] for row in routes
        ), "invalid route inventory")
        apex = [r for r in routes if r.get("pattern") == PATTERN]
        draft = [r for r in routes if (r.get("pattern"), r["script"]) == DRAFT]
        require(len(apex) <= 1 and len(draft) == 1 and len(routes) == len(apex) + 1,
                "unexpected route inventory")
        require(self.draft_id in (None, draft[0]["id"]), "Draft route changed")
        self.draft_id = draft[0]["id"]
        if not apex:
            return None
        row = apex[0]
        require(row["id"] != self.draft_id, "invalid maintenance route")
        return row["id"], row["script"]

    def script_inventory(self):
        rows = cf(self.scripts)
        require(isinstance(rows, list), "invalid Worker inventory")
        scripts = {}
        for row in rows:
            name = row.get("id") if isinstance(row, dict) else None
            require(isinstance(name, str) and name and name == name.strip() and name not in scripts,
                    "invalid or duplicate Worker identity")
            fields = tuple(row.get(field) for field in ("etag", "created_on", "modified_on"))
            if name.startswith("osa-maint-"):
                # Keep the original three-field activation fingerprint.
                require(all(isinstance(field, str) and field for field in fields), "missing Worker identity")
            else:
                fields += (row.get("tag"), row.get("deployment_id"))
            scripts[name] = fields
        require(DRAFT[1] in scripts, "Draft Worker missing")
        return scripts

    def snapshot(self):
        return self.route(), self.script_inventory()

    @staticmethod
    def require_bound(route, scripts):
        maintenance = {name for name in scripts if name.startswith("osa-maint-")}
        require(maintenance == ({route[1]} if route else set()), "unbound maintenance Worker")

    def bound_inventory(self):
        state = self.snapshot()
        self.require_bound(*state)
        return state

    def wait_inventory(self, before, matches, *, deleted=None, result=None):
        # Only an intact pre-write snapshot permits another read. Never retry
        # writes or wait through a partial, malformed or contradictory state.
        for attempt in range(6):
            if attempt:
                time.sleep(2)
            observed = self.snapshot()
            if deleted and isinstance(result, dict):
                require(result.get("id") in (None, "", deleted), "conflicting deletion identity")
            if observed != before:
                require(matches(observed), "unexpected maintenance inventory change")
                return observed
        raise Refusal("maintenance inventory propagation timed out")

    def binding(self, owner, route, script):
        require(route and route[1] == owner.script and script, "unowned maintenance route")
        module, _ = render(self.files, owner)
        return digest(encode([owner.key, self.routes, route, script, digest(module)]))

    def verify(self, owner):
        route, scripts = self.bound_inventory()
        fingerprint = self.binding(owner, route, scripts.get(owner.script))
        evidence(owner, fingerprint)
        verify_visitor(owner, self.html)
        require(self.bound_inventory() == (route, scripts), "maintenance ownership changed")
        return route, scripts

    def change_route(self, owner, before, scripts):
        data = {"pattern": PATTERN, "script": owner.script}
        require(self.snapshot() == (before, scripts), "route changed before write")
        if before:
            response = cf(self.routes + "/" + before[0], "PUT", data)
            require(response["id"] == before[0], "route replacement uncertain")
        else:
            response = cf(self.routes, "POST", data)
        require(re.fullmatch(HEX_ID, response["id"]) and all(response.get(key, value) == value for key, value in data.items()),
                "unexpected route write response")
        route = response["id"], owner.script
        self.wait_inventory((before, scripts), lambda state: state == (route, scripts))
        print(f"Maintenance route={route[0]} script={owner.script} owner={owner.key}")
        return route

    def remove_route(self, route, scripts):
        require(self.snapshot() == (route, scripts), "route removal ownership changed")
        result = cf(self.routes + "/" + route[0], "DELETE")
        self.wait_inventory((route, scripts), lambda state: state == (None, scripts),
                            deleted=route[0], result=result)

    def remove_script(self, owner, scripts, remaining_route):
        before = remaining_route, scripts
        require(owner.script in scripts and (not remaining_route or remaining_route[1] != owner.script)
                and self.snapshot() == before, "Worker removal ownership changed")
        remaining = {name: fields for name, fields in scripts.items() if name != owner.script}
        self.require_bound(remaining_route, remaining)
        result = cf(self.scripts + "/" + owner.script, "DELETE")
        self.wait_inventory(before, lambda state: state == (remaining_route, remaining),
                            deleted=owner.script, result=result)
        return remaining

    def activation_inventory(self):
        route, scripts = self.snapshot()
        if route is None and DETACHED.script in scripts:
            self.require_bound(None, {name: row for name, row in scripts.items() if name != DETACHED.script})
            require(self.draft_id != DETACHED_ROUTE and self.binding(
                DETACHED, (DETACHED_ROUTE, DETACHED.script), scripts[DETACHED.script],
            ) == DETACHED_BINDING, "detached Worker binding mismatch")
            verify_public()
            require_detached_history()
            require_first_successor(self.owner)
            verify_public()
            scripts = self.remove_script(DETACHED, scripts, None)
        self.require_bound(route, scripts)
        return route, scripts

    def activate(self):
        owner = self.owner
        previous, initial = self.activation_inventory()
        require(owner.script not in initial, "Worker name already exists")
        if previous:
            prior = previous_owner(previous[1], owner)
            require(self.verify(prior) == (previous, initial), "stale route changed")
        else:
            verify_public()
        body, boundary = multipart(self.module, production_addresses(owner))
        require(self.bound_inventory() == (previous, initial), "pre-activation inventory changed")
        path = self.scripts + "/" + owner.script
        upload = cf(path, "PUT", body, boundary=boundary)
        require(upload["id"] == owner.script, "Worker upload identity invalid")
        subdomain = cf(path + "/subdomain", "POST", {"enabled": False, "previews_enabled": False})
        require(subdomain["enabled"] is False and subdomain["previews_enabled"] is False, "public preview enabled")

        def uploaded(state):
            current, scripts = state
            script = scripts.get(owner.script)
            return current == previous and script and script[0] == upload["etag"] and scripts == {
                **initial, owner.script: script,
            }

        _, staged = self.wait_inventory((previous, initial), uploaded)
        script = staged[owner.script]
        route = self.change_route(owner, previous, staged)
        try:
            wait_for_cover(owner, self.html)
            require(self.route() == route and self.script_inventory() == staged, "activation changed")
        except Exception:
            # Only a positively identified setup failure before the production
            # job may undo the new route. A lost write response is never retried.
            require(self.route() == route and self.script_inventory() == staged, "rollback ownership uncertain")
            if previous:
                self.change_route(prior, route, staged)
                wait_for_cover(prior, self.html)
            else:
                self.remove_route(route, staged)
            self.remove_script(owner, staged, previous)
            raise
        if previous:
            self.remove_script(prior, staged, route)
        return self.binding(owner, route, script)

    def release(self):
        route, scripts = self.verify(self.owner)
        self.remove_route(route, scripts)
        self.remove_script(self.owner, scripts, None)
        for attempt in range(12):
            require(time.monotonic() < deadline, "maintenance time budget exhausted")
            try:
                verify_public()
                return
            except (OSError, http.client.HTTPException, Refusal):
                if attempt == 11:
                    raise Refusal("public reopening unconfirmed") from None
                time.sleep(5)


def main():
    global deadline
    deadline = time.monotonic() + 360
    phase = os.environ["PHASE"]
    try:
        owner = validate_caller(phase)
        if owner is None:
            print("Manual deployment outside automatic maintenance scope")
            return 0
        gate = Maintenance(owner)
        if phase == "activate":
            fingerprint = gate.activate()
            with open(os.environ["GITHUB_OUTPUT"], "a", encoding="ascii") as output:
                output.write(f"binding={fingerprint}\n")
        elif phase == "confirm":
            gate.verify(owner)
        else:
            gate.release()
        print(f"Maintenance {phase} completed for {owner.key}")
    except Refusal as error:
        print(f"Maintenance refused: {error}", file=sys.stderr)
        return 1
    except Exception:
        print("Maintenance failed. Verify exact route ownership before recovery.", file=sys.stderr)
        return 1
    return 0


if __name__ == "__main__":
    sys.exit(main())
