#!/usr/bin/env python3
"""Control one short-lived Cloudflare route from the trusted deployment and QA workflows."""

from __future__ import annotations

import base64
from dataclasses import dataclass
from datetime import datetime
from decimal import Decimal
from email import policy
from email.parser import BytesParser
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


def require_complete(info, count):
    if info is not None:
        expected = {"page": 1, "total_pages": 1, "count": count, "total_count": count}
        require(isinstance(info, dict) and not info.get("cursor") and not info.get("cursors")
                and all(key not in info or type(info[key]) is int and info[key] == value
                        for key, value in expected.items()), "incomplete Cloudflare list")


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
    elif "/versions" in path:
        stage = "CF version history"
    else:
        stage = {"GET": "CF script read", "PUT": "CF upload", "DELETE": "CF script removal"}[method]
    raw, _ = request("api.cloudflare.com", "/client/v4" + path, stage=stage, method=method, headers=headers, body=data)
    try:
        answer = json.loads(raw)
    except ValueError:
        raise Refusal(f"{stage} invalid JSON") from None
    require(isinstance(answer, dict) and answer.get("success") is True
            and answer.get("errors", []) == [] and ("result" in answer or method == "DELETE"),
            f"{stage} refused")
    result = answer.get("result")
    if method == "GET":
        rows = result
        if stage in ("CF preview", "CF version history"):
            require(isinstance(result, dict), f"{stage} invalid result")
            rows = result.get("items") if path.endswith("/versions") else [result]
        require(isinstance(rows, list), f"{stage} invalid list")
        require_complete(answer.get("result_info"), len(rows))
    return result


def verify_module(path, expected):
    # Script download is raw content, not the JSON API envelope. Never
    # execute it or expose a provider response to the job log.
    raw, headers = request("api.cloudflare.com", "/client/v4" + path, stage="CF module", limit=131072,
                           headers={"Authorization": "Bearer " + os.environ["CLOUDFLARE_API_TOKEN"]})
    require(len(headers.get_all("Content-Type", [])) == 1, "CF module media type missing or ambiguous")
    if headers.get_content_type() == "multipart/form-data":
        boundary = headers.get_boundary()
        require(boundary and re.fullmatch(r"[!-~]{1,70}", boundary), "CF module boundary invalid")
        message = BytesParser(policy=policy.default).parsebytes(
            b"Content-Type: " + headers["Content-Type"].encode("ascii") + b"\r\n\r\n" + raw
        )
        parts = list(message.iter_parts())
        require(not message.defects and not message.preamble and message.epilogue in (None, "", "\r\n")
                and len(parts) == 1,
                "CF module inventory invalid")
        part = parts[0]
        require(not part.defects and not part.is_multipart()
                and len(part.get_all("Content-Disposition", [])) == 1
                and not part["Content-Disposition"].defects
                and part.get_content_disposition() == "form-data"
                and part.get_param("name", header="Content-Disposition") == "worker.js"
                and part.get_filename() in (None, "worker.js")
                and "Content-Transfer-Encoding" not in part and "Content-Encoding" not in part,
                "CF module identity invalid")
        raw = part.get_payload(decode=True)
    else:
        require(headers.get_content_type() in ("application/javascript", "text/javascript",
                                               "application/javascript+module", "text/javascript+module"),
                "CF module media type invalid")
    require(isinstance(raw, bytes) and len(raw) == len(expected) and raw == expected, "CF module bytes differ")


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


FAILED_UPLOAD = Owner("52798502901", "1", "8f5e689aaf5b5a166939a1d7fcce1dfad6960f05")
SKIPPED_COVER = Owner("52806306721", "1", "c28f154afc0f0eba87099559e3ecc25893629b46")
VERSION_REFUSED = Owner("52813379588", "1", "16a6e8984155a73e09dcc9c985f67d528a565bf2")
AUDIT = Owner("52819793983", "1", "31ea2f6baecd5f2fa357db1570c2958c1757542e")
CALLER_REFUSED = Owner("52821321176", "1", AUDIT.sha)
FAILED_RUNS = (FAILED_UPLOAD, SKIPPED_COVER, VERSION_REFUSED, CALLER_REFUSED)
DEPLOY_WORKFLOW_ID = 339062690
# Exact job IDs in runs 1315 through 1318, then step count (zero means skipped).
SHARED_JOBS = (
    ("Validate deployment dispatch", 163429645009, 163456340370, 163480601177, 163507548936, 8),
    ("Build deterministic host-tools bundle in CI", 163429782914, 163456469607, 163480730899, 163507711861, 12),
    ("Validate exact classifier artifact before build", 163429782952, 163456469941, 163480730886, 163507711721, 10),
    ("Build deploy-only immutable release artifact in CI", 163429955480, 163456780180, 163480980147, 163507885400, 6),
    ("Verify immutable production host capabilities", 163430005386, 163456628296, 163480916941, 163507904375, 38),
    ("Production preflight", 163430542681, 163457080083, 163481365589, 163508334301, 0),
    ("Publish exact non-runtime no-op source receipt", 163430543692, 163457080608, 163481366704, 163508335120, 0),
    ("Authenticate exact report-only failed release and active baseline", 163430543742, 163457080456, 163481365832, 163508334590, 0),
    ("Exact target artifact acceptance", 163430543762, 163457079784, 163481365629, 163508335191, 19),
    ("Authenticate active production baseline and cumulative route", 163430543835, 163457079512, 163481365717, 163508334534, 0),
    ("Dispatch exact-target baseline runtime proof", 163430545040, 163457080968, 163481366173, 163508335739, 0),
    ("Validate exact-target baseline runtime proof", 163430545857, 163457081948, 163481366875, 163508337018, 0),
    ("Build immutable release artifact in CI", 163430547221, 163457083066, 163481368985, 163508338459, 0),
    ("Validate exact security provenance", 163431435270, 163458261282, 163482151156, 163509133680, 6),
    ("Verify and seal exact target and baseline archives", 163431604821, 163458407828, 163482305930, 163509347415, 21),
    ("Deploy production", 163433766310, 163460306722, 163484383251, 163510921921, 0),
    ("Dispatch automatic post-deploy live QA", 163433767603, 163460306168, 163484384860, 163510922609, 0),
)
FAILED_MODULE_SHA = "8d9b89d21d7d9e0827eb6aa53f5748dcfb4ccb59237ad42a3876d9857287cfae"
FAILED_START = "2026-12-30T17:11:56Z"
FAILED_END = "2026-12-30T17:12:09Z"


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


def validate_caller(phase, *, initial=False):
    env = os.environ
    source = env["GITHUB_SHA"]
    current = Owner(env["GITHUB_RUN_ID"], env["GITHUB_RUN_ATTEMPT"], source)
    workflow = DEPLOY if phase == "activate" else QA
    require(phase in ("activate", "confirm", "release") and env["GITHUB_REPOSITORY"] == REPO
            and env["GITHUB_REF"] == "refs/heads/dev" and env["GITHUB_EVENT_NAME"] == "workflow_dispatch"
            and env["GITHUB_WORKFLOW_REF"] == f"{REPO}/{workflow}@refs/heads/dev"
            and env["GITHUB_ACTOR"] == env["GITHUB_TRIGGERING_ACTOR"] == BOT,
            "untrusted workflow context")
    # Only the initial activation may wait for a queued first attempt.
    # Revalidate the caller and current dev ref on every observation.
    for observation in range(3):
        run = actions_run(current, workflow)
        require(github("/git/ref/heads/dev")["object"]["sha"] == source, "caller dev head changed")
        require(run["conclusion"] is None, "caller already concluded")
        if run["status"] == "in_progress":
            break
        require(initial and phase == "activate" and current.attempt == "1"
                and run["status"] == "queued" and observation < 2, "caller not in progress")
        time.sleep(2)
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


def require_terminal_qa(prior, run, *, expect_empty=False):
    for workflow in ("platform-live-launch.yml", "platform-live-user-qa.yml", "platform-postdeploy-live-qa.yml"):
        page = github(f"/actions/workflows/{workflow}/runs?head_sha={prior.sha}&per_page=100")
        runs = page["workflow_runs"]
        require(len(runs) == page["total_count"] < 100 and all(
            item["status"] == "completed" and item["head_sha"] == prior.sha
            and item["path"] == ".github/workflows/" + workflow for item in runs
        ), "previous QA may still be active")
        require(not expect_empty or not runs, "unexpected QA for historical failure")
    if run["conclusion"] == "success":
        title = f"Automatic post-deploy QA parent={prior.run}.{prior.attempt} source={prior.sha}"
        matches = [item for item in runs if item["display_title"] == title]
        require(len(matches) == 1 and matches[0]["actor"]["login"] == matches[0]["triggering_actor"]["login"] == BOT
                and matches[0]["event"] == "workflow_dispatch" and matches[0]["head_branch"] == "dev"
                and matches[0]["run_attempt"] == 1 and matches[0]["conclusion"] in ("failure", "cancelled"),
                "missing terminal failed QA evidence")


def repair_history(owner):
    require(owner in FAILED_RUNS, "unknown repair history")
    index = FAILED_RUNS.index(owner)
    run = actions_run(owner, DEPLOY)
    require(type(run["run_attempt"]) is int and run["status"] == "completed" and run["conclusion"] == "failure"
            and run["workflow_id"] == DEPLOY_WORKFLOW_ID and run["run_number"] == 1315 + index,
            "wrong historical deployment")
    expected = {
        name: (ids[index], "success" if count else "skipped", count)
        for name, *ids, count in SHARED_JOBS
    }
    if owner == FAILED_UPLOAD:
        expected.update({
            "Exact baseline journeys and migration compatibility": (163430543793, "success", 21),
            "Candidate acceptance required gate": (163433310362, "success", 3),
            "Cover production / Guard maintenance route": (163433519289, "failure", 4),
        })
    elif owner == VERSION_REFUSED:
        expected.update({
            "Exact baseline journeys and migration compatibility": (163481365481, "success", 21),
            "Candidate acceptance required gate": (163484025246, "success", 3),
            "Cover production / Guard maintenance route": (163484125658, "failure", 4),
        })
    elif owner == CALLER_REFUSED:
        expected.update({
            "Exact baseline journeys and migration compatibility": (163508335025, "success", 21),
            "Candidate acceptance required gate": (163510735343, "success", 3),
            "Cover production / Guard maintenance route": (163510834026, "failure", 4),
        })
    else:
        expected.update({
            "Exact baseline journeys and migration compatibility": (163457079751, "failure", 21),
            "Candidate acceptance required gate": (163460304758, "skipped", 0),
            "Cover production": (163460304753, "skipped", 0),
        })
    jobs = inventory(owner)
    require(len(jobs) == len(expected) and {row["name"] for row in jobs} == expected.keys(),
            "historical deployment inventory differs")
    for job in jobs:
        require(job["status"] == "completed" and job["head_branch"] == "dev"
                and type(job["run_attempt"]) is int and isinstance(job.get("steps"), list)
                and (job["id"], job["conclusion"], len(job["steps"])) == expected[job["name"]],
                "historical deployment job differs")
        for step in job["steps"]:
            require(step["status"] == "completed" and (step["conclusion"] in ("success", "skipped")
                    or (step["conclusion"] == "failure" and job["conclusion"] == "failure")),
                    "unexpected historical deployment step")
    require_terminal_qa(owner, run, expect_empty=True)
    return {row["name"]: row for row in jobs}


def require_failed_cover(owner):
    cover = repair_history(owner)["Cover production / Guard maintenance route"]
    start, stop, applied, refused = {
        FAILED_UPLOAD: ("2026-12-30T17:11:55Z", "2026-12-30T17:12:11Z", FAILED_START, FAILED_END),
        VERSION_REFUSED: ("2026-12-30T18:35:39Z", "2026-12-30T18:35:55Z",
                          "2026-12-30T18:35:40Z", "2026-12-30T18:35:53Z"),
        CALLER_REFUSED: ("2026-12-30T19:21:02Z", "2026-12-30T19:21:05Z",
                         "2026-12-30T19:21:03Z", "2026-12-30T19:21:04Z"),
    }[owner]
    require(cover["started_at"] == start and cover["completed_at"] == stop, "wrong failed cover window")
    steps = cover["steps"]
    require([(s["number"], s["name"], s["status"], s["conclusion"]) for s in steps] == [
        (1, "Set up job", "completed", "success"),
        (2, "Apply exact maintenance policy", "completed", "failure"),
        (3, "Maintenance binding ", "completed", "skipped"),
        (4, "Complete job", "completed", "success"),
    ] and steps[1]["started_at"] == applied and steps[1]["completed_at"] == refused,
            "wrong failed cover steps")


def require_skipped_cover():
    jobs = repair_history(SKIPPED_COVER)
    baseline = jobs["Exact baseline journeys and migration compatibility"]
    steps = baseline["steps"]
    require([s["number"] for s in steps] == [*range(1, 17), *range(29, 34)]
            and [s["conclusion"] for s in steps] == [
                *(["success"] * 12), "failure", "skipped", "skipped", "success",
                "skipped", "skipped", "success", "success", "success",
            ], "wrong historical baseline steps")
    failures = [(s["number"], s["name"], s["started_at"], s["completed_at"])
                for s in steps if s["conclusion"] == "failure"]
    require(failures == [(13, "Run the full journey suite against the exact active baseline E artifact",
                          "2026-12-30T17:53:28Z", "2026-12-30T17:55:48Z")],
            "wrong historical baseline failure")
    target = jobs["Exact target artifact acceptance"]["steps"]
    require(require_pass(steps, "Remove baseline acceptance data")["number"] == 16
            and require_pass(target, "Run full journeys against the immutable candidate artifact")["number"] == 12,
            "wrong historical acceptance steps")


def require_audit():
    # Bind the previously verified, value-free audit via authenticated
    # metadata only. Never fetch artifact bytes or follow storage redirects.
    run = actions_run(AUDIT, ".github/workflows/platform-cloudflare-readonly-audit.yml", parent=True)
    require(run["workflow_id"] == 350868939 and run["run_number"] == 9
            and type(run["run_attempt"]) is int and run["status"] == "completed" and run["conclusion"] == "success"
            and run["actor"]["type"] == run["triggering_actor"]["type"] == "User"
            and run["actor"]["id"] == run["triggering_actor"]["id"]
            and run["repository"]["id"] == run["head_repository"]["id"] == 1341308177, "wrong account audit")
    jobs = inventory(AUDIT)
    require(len(jobs) == 1, "wrong audit jobs")
    job = require_pass(jobs, "Query Cloudflare production evidence")
    require(job["id"] == 163502348285 and job["head_branch"] == "dev"
            and type(job["run_attempt"]) is int and len(job["steps"]) == 5
            and all(require_pass(job["steps"], name)["number"] == number for number, name in enumerate((
                "Set up job", "Require Cloudflare audit credentials", "Run read-only Cloudflare audit",
                "Upload redacted Cloudflare audit evidence", "Complete job",
            ), 1)), "wrong audit job")
    page = github(f"/actions/runs/{AUDIT.run}/artifacts?per_page=100")
    require(page["total_count"] == 1 and isinstance(page["artifacts"], list) and len(page["artifacts"]) == 1,
            "ambiguous audit archive")
    artifact = page["artifacts"][0]
    source = artifact["workflow_run"]
    require(artifact["id"] == 18269995720 and artifact["name"] == "cloudflare-readonly-audit-52819793983-1"
            and artifact["size_in_bytes"] == 891 and artifact["expired"] is False
            and artifact["digest"] == "sha256:5fc5e98006ffd30ed36bdbf3a8974edc5fd3ff6f7ec36d4ed4c348a5d80fd88c"
            and source["id"] == int(AUDIT.run) and source["head_sha"] == AUDIT.sha and source["head_branch"] == "dev"
            and source["repository_id"] == source["head_repository_id"] == 1341308177, "unverified audit archive")


def require_first_successor(owner):
    # This authorization expires with the first attempt at the exact
    # direct child of the independently reviewed account-audit source.
    require(owner.attempt == "1" and int(owner.run) > int(CALLER_REFUSED.run)
            and os.environ["DEPLOY_MODE"] == "deploy", "not the first audit successor")
    chain = (*FAILED_RUNS, owner)
    for parent, child in zip(chain, chain[1:]):
        commit = github("/git/commits/" + child.sha)
        require(commit["sha"] == child.sha and [item["sha"] for item in commit["parents"]] == [parent.sha],
                "not the direct repair successor")
    page = github("/actions/workflows/platform-production-deploy.yml/runs"
                  "?branch=dev&created=%3E%3D2026-12-30&per_page=100")
    runs = page["workflow_runs"]
    require(len(runs) == page["total_count"] < 100 and all(
        row["path"] == DEPLOY and row["head_branch"] == "dev" and row["workflow_id"] == DEPLOY_WORKFLOW_ID
        and type(row["id"]) is int and type(row["run_number"]) is int and type(row["run_attempt"]) is int
        for row in runs
    ), "incomplete successor history")
    recent = sorted((row["id"], row["run_number"], row["head_sha"], row["run_attempt"],
                     row["status"], row["conclusion"]) for row in runs
                    if row["id"] >= int(FAILED_UPLOAD.run) or row["run_number"] >= 1315)
    require(recent == [
        (int(FAILED_UPLOAD.run), 1315, FAILED_UPLOAD.sha, 1, "completed", "failure"),
        (int(SKIPPED_COVER.run), 1316, SKIPPED_COVER.sha, 1, "completed", "failure"),
        (int(VERSION_REFUSED.run), 1317, VERSION_REFUSED.sha, 1, "completed", "failure"),
        (int(CALLER_REFUSED.run), 1318, AUDIT.sha, 1, "completed", "failure"),
        (int(owner.run), 1319, owner.sha, 1, "in_progress", None),
    ] and validate_caller("activate") == owner, "intervening or ambiguous deployment")


def timestamp(value):
    # Compare UTC instants exactly even if PUT and list choose different
    # fractional precision. Never round a provider timestamp to a float.
    match = isinstance(value, str) and re.fullmatch(
        r"([0-9]{4}-[0-9]{2}-[0-9]{2}T[0-9]{2}:[0-9]{2}:[0-9]{2})(\.[0-9]{1,9})?(?:Z|\+00:00)", value
    )
    require(match, "invalid Worker timestamp")
    try:
        return int(datetime.fromisoformat(match[1] + "+00:00").timestamp()) + Decimal(match[2] or "0")
    except ValueError:
        raise Refusal("invalid Worker timestamp") from None


def audited_version(path, version_id=None):
    # This GET has no generic CF call site. Only the exact version list in
    # the independently reviewed account audit returned an explicit null.
    account = os.environ["CLOUDFLARE_ACCOUNT_ID"]
    require(re.fullmatch(HEX_ID, account) and path == f"/accounts/{account}/workers/scripts/{FAILED_UPLOAD.script}",
            "wrong audited Worker path")
    suffix = "/versions"
    if version_id is not None:
        require(isinstance(version_id, str)
                and re.fullmatch(r"[a-f0-9]{8}(?:-[a-f0-9]{4}){3}-[a-f0-9]{12}", version_id),
                "invalid failed upload version ID")
        suffix += "/" + version_id
    stage = "CF audited versions" if version_id is None else "CF audited detail"
    raw, _ = request("api.cloudflare.com", "/client/v4" + path + suffix, stage=stage, method="GET",
                     headers={"Authorization": "Bearer " + os.environ["CLOUDFLARE_API_TOKEN"]}, status=200)

    def unique(pairs):
        obj = dict(pairs)
        require(len(obj) == len(pairs), f"{stage} duplicate key")
        return obj

    def invalid_number(_):
        raise Refusal(f"{stage} invalid number")

    try:
        answer = json.loads(raw.decode("utf-8"), object_pairs_hook=unique, parse_constant=invalid_number)
    except (ValueError, RecursionError):
        raise Refusal(f"{stage} invalid JSON") from None
    require(isinstance(answer, dict) and answer.get("success") is True and "errors" in answer
            and (answer["errors"] == [] or (version_id is None and answer["errors"] is None))
            and isinstance(answer.get("result"), dict), f"{stage} refused")
    require_complete(answer.get("result_info"), 1)
    return answer["result"]


def require_failed_version(path, script):
    # GitHub records seconds. Include the last second of the failed step.
    start, stop = timestamp(FAILED_START), timestamp(FAILED_END) + 1
    etag, created, modified = script
    require(start <= timestamp(created) <= timestamp(modified) < stop, "Worker outside failed upload window")
    listing = audited_version(path)
    require(set(listing) == {"items"}, "unexpected failed upload history fields")
    items = listing["items"]
    require(isinstance(items, list) and len(items) == 1 and isinstance(items[0], dict),
            "failed upload version history ambiguous")
    version_id = items[0].get("id")
    require(version_id is not None and type(items[0].get("number")) is int and items[0]["number"] == 1,
            "invalid failed upload version")
    detail = audited_version(path, version_id)
    stamps = {}
    for version in (items[0], detail):
        require(isinstance(version, dict) and version.get("id") == version_id
                and type(version.get("number")) is int and version["number"] == 1,
                "failed upload is not the sole first version")
        metadata = version.get("metadata")
        require(isinstance(metadata, dict) and metadata.get("hasPreview", False) is False
                and metadata.get("source") == "api" and "created_on" in metadata,
                "invalid failed upload metadata")
        for field in ("created_on", "modified_on"):
            if field in metadata:
                stamp = timestamp(metadata[field])
                require(start <= stamp < stop and stamps.setdefault(field, stamp) == stamp,
                        "failed upload version timestamp mismatch")
    require(stamps["created_on"] <= stamps.get("modified_on", stop),
            "failed upload version timestamps reversed")
    resources = detail.get("resources")
    require(isinstance(resources, dict) and isinstance(resources.get("script"), dict)
            and resources["script"].get("etag") == etag, "failed upload version content changed")
    bindings = resources.get("bindings")
    require(isinstance(bindings, list) and len(bindings) == 2
            and all(isinstance(item, dict) and item.get("type") == "secret_text"
                    and isinstance(item.get("name"), str) for item in bindings)
            and {item.get("name") for item in bindings} == {"QA_IPV4", "QA_IPV6"},
            "failed upload binding inventory changed")
    return version_id, stamps


def require_disabled(path):
    state = cf(path + "/subdomain")
    require(state.get("enabled") is False and state.get("previews_enabled") is False,
            "Worker preview or subdomain not disabled")


class Maintenance:
    def __init__(self, owner):
        self.owner = owner
        self.files = {path: github(f"/contents/{path}?ref={owner.sha}", raw=True) for path in FILES}
        self.module, self.html = render(self.files, owner)
        account = os.environ["CLOUDFLARE_ACCOUNT_ID"]
        require(re.fullmatch(HEX_ID, account), "invalid account")
        self.routes = self.route_path(account)
        self.scripts = f"/accounts/{account}/workers/scripts"
        self.draft_id = None

    @staticmethod
    def route_path(account):
        zones = cf(f"/zones?name={DOMAIN}&account.id={account}")
        require(len(zones) == 1 and zones[0]["account"]["id"] == account and zones[0]["name"] == DOMAIN
                and zones[0]["status"] == "active" and re.fullmatch(HEX_ID, zones[0]["id"]), "wrong active zone")
        return f"/zones/{zones[0]['id']}/workers/routes"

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

    @staticmethod
    def check_worker_receipt(result, name, scripts):
        # A Worker DELETE has no documented script-name echo. Its receipt
        # cannot establish removal, but it can contradict the bound target.
        if result is None or result is True:
            return
        require(isinstance(result, dict) and result.get("success", True) is True
                and result.get("deleted", True) is True and result.get("errors", []) == []
                and result.get("status", "ok") in ("ok", "success", "deleted"),
                "invalid Worker deletion receipt")
        for field in ("name", "script", "script_name", "worker", "worker_name"):
            require(field not in result or result[field] == name, "conflicting Worker deletion name")
        token = result.get("id")
        if token not in (None, "", name):
            require(isinstance(token, str) and re.fullmatch(r"[!-~]{1,256}", token)
                    and token not in scripts and not token.startswith("osa-maint-"),
                    "conflicting Worker deletion identity")

    def wait_inventory(self, before, matches, *, deleted_route=None, deleted_worker=None, result=None):
        # Only an intact pre-write snapshot permits another read. Never retry
        # writes or wait through a partial, malformed or contradictory state.
        for attempt in range(6):
            if attempt:
                time.sleep(2)
            observed = self.snapshot()
            if deleted_route and isinstance(result, dict):
                require(result.get("id") in (None, "", deleted_route), "conflicting route deletion identity")
            if deleted_worker:
                self.check_worker_receipt(result, deleted_worker, before[1])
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
        route, current = self.snapshot()
        require(route == before, "apex route changed before write")
        require(current.get(owner.script) == scripts.get(owner.script), "target Worker changed before route write")
        require(current == scripts, "other Workers changed before route write")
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
                            deleted_route=route[0], result=result)

    def remove_script(self, owner, scripts, remaining_route):
        before = remaining_route, scripts
        require(owner.script in scripts and (not remaining_route or remaining_route[1] != owner.script)
                and self.snapshot() == before, "Worker removal ownership changed")
        remaining = {name: fields for name, fields in scripts.items() if name != owner.script}
        self.require_bound(remaining_route, remaining)
        result = cf(self.scripts + "/" + owner.script, "DELETE")
        self.wait_inventory(before, lambda state: state == (remaining_route, remaining),
                            deleted_worker=owner.script, result=result)

    def activation_inventory(self):
        route, scripts = self.snapshot()
        if FAILED_UPLOAD.script not in scripts:
            self.require_bound(route, scripts)
            return route, scripts
        require(route is None and set(scripts) == {DRAFT[1], FAILED_UPLOAD.script}, "wrong audited inventory")
        remaining = dict(scripts)
        script = remaining.pop(FAILED_UPLOAD.script)
        module, _ = render(self.files, FAILED_UPLOAD)
        require(len(module) == 65883 and digest(module) == FAILED_MODULE_SHA, "failed upload source differs")
        path = self.scripts + "/" + FAILED_UPLOAD.script
        version = None
        for _ in range(2):
            require_failed_cover(FAILED_UPLOAD)
            require_skipped_cover()
            require_failed_cover(VERSION_REFUSED)
            require_failed_cover(CALLER_REFUSED)
            require_audit()
            require_first_successor(self.owner)
            require(self.route_path(os.environ["CLOUDFLARE_ACCOUNT_ID"]) == self.routes, "audited zone changed")
            observed = require_failed_version(path, script)
            require(version is None or observed == version, "audited version changed")
            version = observed
            verify_module(path, module)
            require_disabled(path)
            verify_public()
            require(self.snapshot() == (None, scripts), "failed upload inventory changed")
        # remove_script checks both inventories immediately before the only
        # DELETE and verifies the exact delta. No route operation is allowed.
        self.remove_script(FAILED_UPLOAD, scripts, None)
        return None, remaining

    def stable_upload(self, previous, initial, upload, started, finished):
        # Disabling previews can settle after the upload first becomes visible.
        # Only the new script's modification time may advance, once, within
        # these two writes. Never replace the ownership guard with a retry.
        name = self.owner.script
        path = self.scripts + "/" + name
        pending = None
        advanced = False
        for attempt in range(6):
            if attempt:
                time.sleep(2)
            route, scripts = self.snapshot()
            require(route == previous, "apex route changed during upload")
            require({key: value for key, value in scripts.items() if key != name} == initial,
                    "other Workers changed during upload")
            script = scripts.get(name)
            if not script:
                require(pending is None, "uploaded Worker disappeared")
                continue
            etag, created, modified = script
            require(etag == upload["etag"], "uploaded Worker content changed")
            created_at, modified_at = timestamp(created), timestamp(modified)
            require(created_at == timestamp(upload.get("created_on", created))
                    and (pending is None or created_at == pending[1]),
                    "uploaded Worker creation changed")
            require(created_at <= modified_at, "uploaded Worker timestamps reversed")
            identity = (etag, created_at, modified_at)
            if pending == identity:
                require_disabled(path)
                if advanced:
                    verify_module(path, self.module)
                return scripts
            earlier = pending[2] if pending else timestamp(upload.get("modified_on", modified))
            if earlier != modified_at:
                require(not advanced and started <= created_at <= earlier < modified_at < finished,
                        "uploaded Worker modification unexpected")
                advanced = True
            pending = identity
        raise Refusal("uploaded Worker did not stabilize")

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
        started = int(time.time())
        upload = cf(path, "PUT", body, boundary=boundary)
        require(isinstance(upload, dict) and upload.get("id") == owner.script and upload.get("etag"),
                "Worker upload identity invalid")
        subdomain = cf(path + "/subdomain", "POST", {"enabled": False, "previews_enabled": False})
        require(isinstance(subdomain, dict) and subdomain.get("enabled") is False
                and subdomain.get("previews_enabled") is False, "public preview enabled")
        staged = self.stable_upload(previous, initial, upload, started, int(time.time()) + 1)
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
        owner = validate_caller(phase, initial=True)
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
