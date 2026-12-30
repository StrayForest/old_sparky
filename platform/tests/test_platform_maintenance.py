"""Offline contracts for the temporary, deployment-owned maintenance route."""

import base64
from copy import deepcopy
import hashlib
import json
import os
from pathlib import Path
import re
import shutil
import subprocess
import tempfile
import unittest
from unittest import mock
from xml.etree import ElementTree

import yaml

from tools import platform_ci_classifier as classifier
from tools import platform_maintenance as gate


read_addresses = gate.production_addresses
verify_edge = gate.verify_visitor
http_request = gate.request
cloud_request = gate.cf
ROOT = Path(__file__).resolve().parents[2]
FILES = {path: (ROOT / path).read_bytes() for path in gate.FILES}
OWNER = gate.Owner("100", "1", "a" * 40)
NEXT = gate.Owner("102", "1", "b" * 40)
IPV4, IPV6 = "1.1.1.1", "2606:4700:4700::1111"
ACCOUNT = "1" * 32
ROUTE = "2" * 32
UNDEPLOYED = "fc70d027c5f43616560b17449e48ffc23c489ff5"
ZONE = "3" * 32


def success(name, **extra):
    return {"name": name, "status": "completed", "conclusion": "success", **extra}


def historical_pages(old, current, fingerprint):
    """Reconstruct only the release evidence consumed by the controller."""
    pages = {
        "/git/commits/" + current.sha: {"sha": current.sha, "parents": [{"sha": UNDEPLOYED}]},
        "/git/commits/" + UNDEPLOYED: {"sha": UNDEPLOYED, "parents": [{"sha": old.sha}]},
        f"/actions/workflows/platform-production-deploy.yml/runs?head_sha={UNDEPLOYED}&per_page=100": {
            "total_count": 0, "workflow_runs": [],
        },
        "/git/ref/heads/dev": {"object": {"sha": current.sha}},
    }

    def run(number, path, title, jobs, *, result="success", sha=old.sha):
        record = dict(id=number, run_attempt=1, head_sha=sha, head_branch="dev", event="workflow_dispatch",
                      actor={"login": gate.BOT}, triggering_actor={"login": gate.BOT}, path=path, display_title=title,
                      repository={"full_name": gate.REPO}, head_repository={"full_name": gate.REPO},
                      status="completed" if result else "in_progress", conclusion=result)
        pages[f"/actions/runs/{number}"] = record
        for job in jobs:
            job.update(run_id=number, run_attempt=1, head_sha=sha)
        pages[f"/actions/runs/{number}/attempts/1/jobs?per_page=100"] = {"total_count": len(jobs), "jobs": jobs}
        query = f"?head_sha={sha}" + ("&branch=dev&event=workflow_dispatch" if sha == current.sha else "")
        pages[f"/actions/workflows/{path.split('/')[-1]}/runs{query}&per_page=100"] = {
            "total_count": 1, "workflow_runs": [record],
        }

    run(52761478994, gate.DEPLOY, "Platform production deploy", [
        success("Cover production / Guard maintenance route", id=163306424154, steps=[
            success("Apply exact maintenance policy"), success("Maintenance binding " + fingerprint),
        ]),
        success("Candidate acceptance required gate", id=163306320150),
        success("Deploy production", id=163306697173),
        success("Dispatch automatic post-deploy live QA", id=163309411229, steps=[
            success("Dispatch sequencer and bind its exact run ID"), success("Upload parent-issued exact-child authorization"),
        ]),
        *(success(f"other {n}", conclusion="skipped" if n < 7 else "success") for n in range(16)),
    ])
    run(52763387658, gate.QA, f"Automatic post-deploy QA parent=52761478994.1 source={old.sha}", [
        success("Confirm maintenance at handoff / Guard maintenance route", id=163309593136,
                steps=[success("Apply exact maintenance policy")]),
        success("Validate deployment and run ordered live QA", id=163309741654, steps=[success(step) for step in (
            "Dispatch public production QA", "Upload exact public child receipt",
            "Require exact public success and dispatch UserQA", "Upload exact UserQA child receipt",
            "Require exact UserQA and cleanup success",
        )]),
        success("Reopen after verified cleanup / Guard maintenance route", id=163313640031, conclusion="failure", steps=[
            success("Set up job", number=1), success("Apply exact maintenance policy", number=2, conclusion="failure"),
            success("Maintenance binding ", number=3, conclusion="skipped"), success("Complete job", number=4),
        ]),
    ], result="failure")
    run(52763501244, ".github/workflows/platform-live-launch.yml", "Platform live launch sanity", [
        success("Validate live-launch handoff", id=163309972692), success("live-sanity", id=163310214687),
        success("Sanitize live-launch report", id=163312339751),
    ])
    run(52764270256, ".github/workflows/platform-live-user-qa.yml", "Platform live user QA", [
        success("Validate live-user QA handoff", id=163312575936),
        success("Automated live-user QA on production server", id=163312793929),
    ])
    run(int(current.run), gate.DEPLOY, "Platform production deploy", [
        success("Candidate acceptance required gate"),
    ], result=None, sha=current.sha)
    add_undeployed_pages(pages)
    return pages


def add_undeployed_pages(pages):
    def job(identity, name, result, count, failed_number=None, failed_name=None):
        steps = [success(f"step {i}", number=i) for i in range(1, count + 1)]
        if failed_number:
            steps[failed_number - 1].update(name=failed_name, conclusion="failure")
        return success(name, id=identity, conclusion=result, head_sha=UNDEPLOYED, head_branch="dev",
                       run_attempt=1, steps=steps)

    def history(run_id, workflow_id, path, event, result, created, updated, jobs):
        pages[f"/actions/runs/{run_id}"] = dict(
            id=run_id, workflow_id=workflow_id, run_attempt=1, path=".github/workflows/" + path,
            head_sha=UNDEPLOYED, head_commit={"id": UNDEPLOYED}, head_branch="dev", event=event,
            actor=dict(type="User", id=7), triggering_actor=dict(type="User", id=7),
            repository={"full_name": gate.REPO}, head_repository={"full_name": gate.REPO},
            status="completed", conclusion=result, created_at=created, updated_at=updated,
        )
        pages[f"/actions/runs/{run_id}/attempts/1/jobs?per_page=100"] = {
            "total_count": len(jobs), "jobs": [dict(row, run_id=run_id) for row in jobs],
        }

    history(52769878476, 339062797, "platform-security.yml", "push", "failure",
            "2026-12-30T14:27:04Z", "2026-12-30T14:35:21Z", [
        job(163331647533, "status-start", "success", 3),
        job(163331648068, "CI route classifier", "success", 10),
        job(163331651165, "Authenticate internal baseline runtime proof", "skipped", 0),
        job(163331854046, "Exact-source host-tools pin preflight", "success", 7),
        job(163332007953, "Backend DB-free contours", "success", 12),
        job(163332008023, "Backend PostgreSQL and Redis integration", "success", 13),
        job(163332008073, "Security gates", "success", 8),
        job(163332008076, "Conditional release runtime fixture", "success", 12),
        job(163332008085, "Backend privileged ephemeral contour (recovery-first)", "success", 19),
        job(163332008088, "Python quality", "success", 8),
        job(163332008102, "Backend privileged ephemeral contour (remaining)", "success", 19),
        job(163332008115, "web-quality", "success", 8),
        job(163332008135, "Documentation consistency", "success", 5),
        job(163332008146, "Migration scenarios", "success", 11),
        job(163332008169, "Web hermetic build", "success", 11),
        job(163332008176, "Backend privileged ephemeral contour (rollback-restore)", "success", 19),
        job(163332008302, "Backend privileged ephemeral contour (recovery-second)", "success", 19),
        job(163332008508, "Verification contract", "success", 13),
        job(163332011602, "Trusted dev immutable release runtime", "skipped", 0),
        job(163332444215, "Web hermetic smoke (desktop-mobile)", "failure", 13,
            7, "Run exact smoke project pair on isolated runner"),
        job(163332444274, "Web hermetic core", "success", 19),
        job(163332444348, "Web hermetic smoke (wide-tablet)", "success", 13),
        job(163335792839, "Web hermetic", "failure", 8,
            4, "Require every Web build, core and smoke shard to succeed"),
        job(163336341493, "Backend aggregate", "success", 8),
        job(163336523497, "status-final", "failure", 6,
            2, "Report platform security build result"),
        job(163336650281, "Dispatch exact baseline proof finalizer", "skipped", 0),
    ])
    history(52771363421, 340729517, "platform-production-autodeploy.yml", "workflow_run", "skipped",
            "2026-12-30T14:35:24Z", "2026-12-30T14:35:25Z", [
        job(163336690582, "dispatch", "skipped", 0),
        job(163336692406, "Wait for exact host-tools generation readiness", "skipped", 0),
        job(163336692804, "Revalidate exact source and dispatch normal production child", "skipped", 0),
        job(163336787866, "Verify exact source-bound restore-verified backup", "skipped", 0),
    ])


class Cloud:
    def __init__(self):
        self.routes = [{"pattern": gate.DRAFT[0], "script": gate.DRAFT[1], "id": "4" * 32}]
        self.scripts = {
            gate.DRAFT[1]: {"id": gate.DRAFT[1]},
            "foreign": {"id": "foreign", "etag": "untouched"},
        }
        self.after_delete = mock.Mock(return_value=None)
        self.after_route_delete = mock.Mock(return_value={"id": ROUTE})
        self.reads = []
        self.writes = []

    def __call__(self, path, method="GET", data=None, *, boundary=None):
        routes = f"/zones/{ZONE}/workers/routes"
        scripts = f"/accounts/{ACCOUNT}/workers/scripts"
        if method == "GET":
            self.reads.append(path)
            if path == f"/zones?name={gate.DOMAIN}&account.id={ACCOUNT}":
                return [{"account": {"id": ACCOUNT}, "name": gate.DOMAIN, "status": "active", "id": ZONE}]
            if path == routes:
                return self.routes
            if path == scripts:
                return list(self.scripts.values())
        self.writes.append((method, path))
        if path.startswith(scripts + "/"):
            name = path.split("/")[5]
            if method == "POST" and path.endswith("/subdomain"):
                return data
            if method == "PUT" and boundary:
                if name in self.scripts:
                    raise AssertionError("script collision")
                self.scripts[name] = dict(id=name, etag="test", created_on="start", modified_on="end")
                return self.scripts[name]
            if method == "DELETE":
                return self.after_delete(self.scripts.pop(name))
        if method == "POST" and path == routes:
            self.routes.append(dict(data, id=ROUTE))
            return {"id": ROUTE, **data}
        if path == routes + "/" + ROUTE:
            if method == "PUT":
                self.routes[1].update(data)
                return {"id": ROUTE, **data}
            if method == "DELETE":
                return self.after_route_delete(self.routes.pop(1))
        raise AssertionError("unexpected provider operation")


class MaintenanceTests(unittest.TestCase):
    def setUp(self):
        # Save the selected binary before clearing the fixture environment.
        self.node_bin = os.environ.get("PLATFORM_NODE_BIN") or shutil.which("node")
        self.cloud = Cloud()
        for patch in (
            mock.patch.dict(os.environ, {"CLOUDFLARE_ACCOUNT_ID": ACCOUNT}, clear=True),
            mock.patch.object(gate, "cf", self.cloud),
            mock.patch.object(gate, "github", side_effect=lambda path, raw: FILES[path.split("?")[0][10:]]),
            mock.patch.object(gate, "production_addresses", return_value=(IPV4, IPV6)),
            mock.patch.object(gate, "verify_visitor"),
            mock.patch.object(gate, "request", return_value=(b"", {})),
            mock.patch.object(gate.time, "sleep"),
        ):
            patch.start()
            self.addCleanup(patch.stop)

    def test_owner_only_release_and_changed_binding(self):
        controller = gate.Maintenance(OWNER)
        fingerprint = controller.activate()
        self.assertEqual(gate.request.call_args.kwargs["status"], 200)
        gate.request.reset_mock()
        jobs = [success("Cover production / Guard maintenance route",
                        steps=[success("Maintenance binding " + fingerprint)])]
        with mock.patch.object(gate, "inventory", return_value=jobs):
            controller.verify(OWNER)
            with self.assertRaises(gate.Refusal):
                gate.Maintenance(NEXT).release()
            for item, change in (
                (self.cloud.routes[1], {"id": "9" * 32}),
                (self.cloud.scripts[OWNER.script], {"etag": "tampered"}),
                (jobs[0], {"conclusion": "skipped"}),
            ):
                with mock.patch.dict(item, change), self.assertRaises(gate.Refusal):
                    controller.release()
            self.assertEqual(self.cloud.routes[1]["script"], OWNER.script)
            controller.release()
        self.assertEqual(self.cloud.routes, Cloud().routes)
        self.assertEqual(self.cloud.scripts, Cloud().scripts)
        gate.request.assert_called_once()

        # The response is opaque unless it explicitly identifies a Worker.
        # Only a complete, unchanged inventory minus this one script proves deletion.
        for outcome, succeeds in (
            ({}, True), ({"id": OWNER.script}, True), ({"status": "ok"}, True), (True, True),
            ({"id": None}, True), ({"id": ""}, True), ({"id": "foreign"}, False), ({"id": []}, False),
            ("retained", False), ("missing", False), ("changed", False), ("draft", False),
            ("duplicate", False), ("route", False), ("lost", False),
        ):
            cloud = Cloud()

            def after_delete(worker):
                cloud.reads.clear()
                if outcome == "retained":
                    cloud.scripts[worker["id"]] = worker
                elif outcome == "missing":
                    del cloud.scripts["foreign"]
                elif outcome == "changed":
                    cloud.scripts["foreign"]["etag"] = "changed"
                elif outcome == "draft":
                    del cloud.scripts[gate.DRAFT[1]]
                elif outcome == "duplicate":
                    cloud.scripts["unexpected"] = {"id": "foreign"}
                elif outcome == "route":
                    cloud.routes[0]["id"] = "9" * 32
                elif outcome == "lost":
                    raise gate.Refusal("write response lost")
                return outcome

            cloud.after_delete.side_effect = after_delete
            with self.subTest(outcome=outcome), mock.patch.object(gate, "cf", cloud), mock.patch.object(
                gate, "inventory", return_value=jobs,
            ):
                candidate = gate.Maintenance(OWNER)
                self.assertEqual(candidate.activate(), fingerprint)
                gate.request.reset_mock()
                if succeeds:
                    candidate.release()
                    self.assertEqual(cloud.routes, Cloud().routes)
                    self.assertEqual(cloud.scripts, Cloud().scripts)
                    gate.request.assert_called_once()
                else:
                    with self.assertRaises(gate.Refusal):
                        candidate.release()
                    gate.request.assert_not_called()
                if isinstance(outcome, dict):
                    self.assertEqual(cloud.reads, [candidate.routes, candidate.scripts])
                self.assertEqual([path for method, path in cloud.writes if method == "DELETE"],
                                 [candidate.routes + "/" + ROUTE, candidate.scripts + "/" + OWNER.script])
        self._check_inventory_delays(jobs)
        self._check_route_responses(jobs)

    def _check_inventory_delays(self, jobs):
        cloud = Cloud()
        stale = {}

        def delayed(path, method="GET", data=None, *, boundary=None):
            if method == "GET" and path in stale:
                return stale.pop(path)
            if method != "GET" and not path.endswith("/subdomain"):
                self.assertFalse(stale)
                stale[controller.routes] = deepcopy(cloud.routes)
                stale[controller.scripts] = deepcopy(list(cloud.scripts.values()))
            return cloud(path, method, data, boundary=boundary)

        gate.time.sleep.reset_mock()
        with mock.patch.object(gate, "cf", delayed), mock.patch.object(gate, "inventory", return_value=jobs):
            controller = gate.Maintenance(OWNER)
            controller.activate()
            controller.release()
        self.assertFalse(stale)
        self.assertEqual(gate.time.sleep.call_args_list, [mock.call(2)] * 4)
        self.assertEqual([method for method, _ in cloud.writes], ["PUT", "POST", "POST", "DELETE", "DELETE"])
        self.assertEqual((cloud.routes, cloud.scripts), (Cloud().routes, Cloud().scripts))

    def _check_route_responses(self, jobs):
        for outcome, succeeds in (
            (None, True), (True, True), ({}, True), ({"id": ""}, True), ({"id": None}, True),
            ({"id": "5" * 32}, False), ({"id": []}, False), ("retained", False), ("lost", False),
            ("different route", False), ("changed worker", False), ("missing draft", False), ("partial", False),
        ):
            cloud = Cloud()

            def after_route_delete(route):
                cloud.reads.clear()
                if outcome == "retained":
                    cloud.routes.append(route)
                elif outcome == "lost":
                    raise gate.Refusal("write response lost")
                elif outcome == "different route":
                    cloud.routes.append(dict(route, id="5" * 32))
                elif outcome == "changed worker":
                    cloud.scripts[OWNER.script]["modified_on"] = "new"
                elif outcome == "missing draft":
                    cloud.routes.clear()
                elif outcome == "partial":
                    cloud.routes.append(route)
                    del cloud.scripts["foreign"]
                return outcome

            cloud.after_route_delete.side_effect = after_route_delete
            with self.subTest(route=outcome), mock.patch.object(gate, "cf", cloud), mock.patch.object(
                gate, "inventory", return_value=jobs,
            ):
                candidate = gate.Maintenance(OWNER)
                candidate.activate()
                gate.request.reset_mock()
                gate.time.sleep.reset_mock()
                if succeeds:
                    candidate.release()
                    self.assertEqual(cloud.scripts, Cloud().scripts)
                    gate.request.assert_called_once()
                else:
                    with self.assertRaises(gate.Refusal):
                        candidate.release()
                    self.assertIn(OWNER.script, cloud.scripts)
                    gate.request.assert_not_called()
                    if outcome == "retained":
                        self.assertEqual(cloud.reads, [candidate.routes, candidate.scripts] * 6)
                        self.assertEqual(gate.time.sleep.call_count, 5)
                    else:
                        gate.time.sleep.assert_not_called()
                    self.assertEqual([path for method, path in cloud.writes if method == "DELETE"],
                                     [candidate.routes + "/" + ROUTE])

    def test_atomic_takeover_and_late_release(self):
        first = gate.Maintenance(OWNER)
        fingerprint = first.activate()
        jobs = [success("Cover production / Guard maintenance route",
                        steps=[success("Maintenance binding " + fingerprint)])]
        with mock.patch.object(gate, "inventory", return_value=jobs), mock.patch.object(
            gate, "previous_owner", return_value=OWNER,
        ):
            second = gate.Maintenance(NEXT)
            gate.request.reset_mock()
            with mock.patch.object(gate, "wait_for_cover", side_effect=[gate.Refusal("probe"), None]):
                with self.assertRaises(gate.Refusal):
                    second.activate()
            self.assertEqual(first.route(), (ROUTE, OWNER.script))
            self.assertIn(OWNER.script, self.cloud.scripts)
            self.assertNotIn(NEXT.script, self.cloud.scripts)
            second.activate()
            with self.assertRaises(gate.Refusal):
                first.release()
        self.assertEqual(second.route(), (ROUTE, NEXT.script))
        gate.request.assert_not_called()
        self.assertEqual(self.cloud.scripts["foreign"], Cloud().scripts["foreign"])
        self.assertNotIn(OWNER.script, self.cloud.scripts)
        self.assertFalse(any(method == "DELETE" and "/routes/" in path for method, path in self.cloud.writes))

    def test_unverified_routes_and_script_collisions_never_write(self):
        controller = gate.Maintenance(OWNER)
        for pattern in (gate.PATTERN, gate.DRAFT[0], gate.DOMAIN + "/api/*", "*"):
            self.cloud.routes.append({"id": ROUTE, "script": "foreign", "pattern": pattern})
            with self.subTest(pattern=pattern), self.assertRaises(gate.Refusal):
                controller.activate()
            self.cloud.routes.pop()
        for name in (OWNER.script, NEXT.script):
            worker = dict(id=name, etag="old", created_on="start", modified_on="end")
            with mock.patch.dict(self.cloud.scripts, {name: worker}), self.assertRaises(gate.Refusal):
                controller.activate()
        with mock.patch.dict(self.cloud.scripts, {}, clear=True), self.assertRaises(gate.Refusal):
            controller.activate()
        gate.request.assert_not_called()
        for result in ((b"", {gate.MARKER: OWNER.key}), (b"", {gate.MARKER: ""}), gate.Refusal("edge HTTP 503")):
            with mock.patch.object(gate, "request", side_effect=[result]), self.assertRaises(gate.Refusal):
                controller.activate()
        gate.production_addresses.assert_not_called()
        self.assertFalse(self.cloud.writes)

    def test_predeployment_probe_failure_undoes_only_known_writes(self):
        controller = gate.Maintenance(OWNER)
        with mock.patch.object(gate, "wait_for_cover", side_effect=gate.Refusal("probe")), self.assertRaises(gate.Refusal):
            controller.activate()
        self.assertIsNone(controller.route())
        self.assertEqual(self.cloud.scripts, Cloud().scripts)

        def drift(*_):
            self.cloud.routes[1]["script"] = "foreign"
            raise gate.Refusal("probe")

        with mock.patch.object(gate, "wait_for_cover", side_effect=drift), self.assertRaises(gate.Refusal):
            controller.activate()
        self.assertEqual(controller.route(), (ROUTE, "foreign"))

    def test_terminal_source_evidence_required_for_takeover(self):
        run = dict(id=100, run_attempt=1, head_sha=OWNER.sha, head_branch="dev", event="workflow_dispatch",
                   actor={"login": gate.BOT}, triggering_actor={"login": gate.BOT}, path=gate.DEPLOY,
                   repository={"full_name": gate.REPO}, head_repository={"full_name": gate.REPO},
                   status="completed", conclusion="success")
        qa = dict(head_sha=OWNER.sha, run_attempt=1, actor={"login": gate.BOT}, path=gate.QA,
                  status="completed", conclusion="failure", triggering_actor={"login": gate.BOT},
                  event="workflow_dispatch", head_branch="dev",
                  display_title=f"Automatic post-deploy QA parent=100.1 source={OWNER.sha}")
        comparison = {"status": "ahead", "merge_base_commit": {"sha": OWNER.sha}}
        child = dict(head_sha=OWNER.sha, status="completed", path=".github/workflows/platform-live-user-qa.yml")

        def responses(path):
            if path.startswith("/compare/"):
                return comparison
            if "/workflows/" in path:
                runs = [row for row in (qa, child) if row["path"].split("/")[-1] in path]
                return {"workflow_runs": runs, "total_count": len(runs)}
            return run

        with mock.patch.object(gate, "github", side_effect=responses):
            self.assertEqual(gate.previous_owner(OWNER.script, NEXT), OWNER)
            for doc, change in (
                (run, {"run_attempt": 2}), (run, {"path": "foreign"}), (qa, {"status": "in_progress"}),
                (qa, {"conclusion": "success"}), (comparison, {"status": "diverged"}),
                (child, {"status": "queued"}), (qa, {"triggering_actor": {"login": "foreign"}}),
            ):
                with mock.patch.dict(doc, change), self.assertRaises(gate.Refusal):
                    gate.previous_owner(OWNER.script, NEXT)
        self._check_detached_successor()

    def _check_detached_successor(self):
        old = gate.Owner("52761478994", "1", "e75cedce526ce1ad30ae99677f09bc998324b910")
        route = "14e3e046a5f84bd88b8b813221a01486"
        self.assertEqual((gate.DETACHED, gate.DETACHED_ROUTE), (old, route))
        self.assertEqual(gate.DETACHED_BINDING, "0ca449e9f48a406739c3891fd6a1e744e091928412090c560ab28614f3790bdb")
        current = gate.Owner("52780000000", "1", NEXT.sha)
        controller = gate.Maintenance(current)
        worker = dict(id=old.script, etag="test", created_on="start", modified_on="end")
        self.cloud.scripts[old.script] = worker
        with self.assertRaisesRegex(gate.Refusal, "binding mismatch"):
            controller.activate()
        fingerprint = controller.binding(old, (route, old.script), ("test", "start", "end"))
        environment = dict(GITHUB_REPOSITORY=gate.REPO, GITHUB_REF="refs/heads/dev", GITHUB_EVENT_NAME="workflow_dispatch",
                           GITHUB_WORKFLOW_REF=f"{gate.REPO}/{gate.DEPLOY}@refs/heads/dev", GITHUB_SHA=current.sha,
                           GITHUB_RUN_ID=current.run, GITHUB_RUN_ATTEMPT="1", GITHUB_ACTOR=gate.BOT,
                           GITHUB_TRIGGERING_ACTOR=gate.BOT, DEPLOY_MODE="deploy")
        pages = historical_pages(old, current, fingerprint)
        security = pages["/actions/runs/52769878476"]
        jobs = pages["/actions/runs/52769878476/attempts/1/jobs?per_page=100"]
        smoke = next(row for row in jobs["jobs"] if row["id"] == 163332444215)
        auto = pages["/actions/runs/52771363421"]
        skipped = pages["/actions/runs/52771363421/attempts/1/jobs?per_page=100"]["jobs"]
        absent = pages[f"/actions/workflows/platform-production-deploy.yml/runs?head_sha={UNDEPLOYED}&per_page=100"]
        parent_jobs = pages["/actions/runs/52761478994/attempts/1/jobs?per_page=100"]["jobs"]
        confirm, sequence, reopen = pages["/actions/runs/52763387658/attempts/1/jobs?per_page=100"]["jobs"]
        deployments = pages["/actions/workflows/platform-production-deploy.yml/runs"
                            f"?head_sha={current.sha}&branch=dev&event=workflow_dispatch&per_page=100"]
        with (
            mock.patch.object(gate, "DETACHED_BINDING", fingerprint),
            mock.patch.dict(os.environ, environment),
            mock.patch.object(gate, "github", side_effect=pages.__getitem__),
        ):
            for row, change in (
                (worker, {"modified_on": "changed"}), (worker, {"created_on": "later"}), (worker, {"etag": "changed"}),
                (self.cloud.scripts, {OWNER.script: dict(worker, id=OWNER.script)}),
                (parent_jobs[0], {"id": 0}), (parent_jobs[0]["steps"][1], {"name": "Maintenance binding " + "0" * 64}),
                (parent_jobs[3]["steps"][0], {"conclusion": "skipped"}), (confirm, {"id": 0}),
                (sequence["steps"][-1], {"conclusion": "skipped"}), (reopen, {"id": 0}),
                (reopen["steps"][1], {"conclusion": "success"}), (reopen["steps"][2], {"name": "other"}),
                (pages["/actions/runs/52763501244"], {"run_attempt": 2}),
                (pages["/actions/runs/52764270256"], {"head_sha": current.sha}),
                (pages["/actions/runs/52764270256/attempts/1/jobs?per_page=100"], {"total_count": 1}),
                (pages["/actions/runs/52763387658"], {"conclusion": "success"}),
                (pages["/actions/runs/52761478994"], {"conclusion": "failure"}),
                (pages["/git/ref/heads/dev"]["object"], {"sha": old.sha}),
                (pages["/git/commits/" + current.sha], {"parents": [{"sha": OWNER.sha}]}),
                (pages["/git/commits/" + current.sha], {"parents": [{"sha": old.sha}]}),
                (pages["/git/commits/" + current.sha], {"parents": [{"sha": UNDEPLOYED}, {"sha": old.sha}]}),
                (pages["/git/commits/" + UNDEPLOYED], {"parents": [{"sha": old.sha}, {"sha": OWNER.sha}]}),
                (pages["/git/commits/" + UNDEPLOYED], {"parents": [{"sha": OWNER.sha}]}),
                (security, {"run_attempt": 2}), (security, {"head_sha": old.sha}), (security, {"event": "pull_request"}),
                (security, {"head_branch": "other"}), (security, {"conclusion": "success"}),
                (security["triggering_actor"], {"type": "Bot"}), (security["head_repository"], {"full_name": "other"}),
                (jobs, {"jobs": jobs["jobs"][:-1], "total_count": 25}),
                (jobs, {"jobs": [smoke, *jobs["jobs"][1:]]}),
                (jobs["jobs"][0], {"head_sha": old.sha}), (smoke, {"status": "in_progress"}),
                (smoke, {"id": 0}), (smoke, {"conclusion": "success"}),
                (smoke["steps"][6], {"conclusion": "skipped"}), (smoke["steps"][6], {"number": 8}),
                (smoke["steps"][6], {"name": "other"}), (smoke["steps"][0], {"conclusion": "failure"}),
                (auto, {"workflow_id": 0}), (auto, {"event": "workflow_dispatch"}), (auto, {"conclusion": "failure"}),
                (auto["actor"], {"id": 8}), (auto, {"created_at": security["created_at"]}),
                (skipped[0], {"conclusion": "success"}), (skipped[1], {"steps": [success("unexpected")]}),
                (skipped[2], {"run_attempt": 2}), (skipped[3], {"name": "other"}),
                (absent, {"total_count": 1}), (absent, {"total_count": False}),
                (absent, {"workflow_runs": [dict(id=1)]}),
                (deployments, {"total_count": 2}), (deployments["workflow_runs"][0], {"id": 0}),
                (os.environ, {"GITHUB_ACTOR": "foreign"}), (os.environ, {"DEPLOY_MODE": "baseline-reconcile"}),
            ):
                with self.subTest(change=change), mock.patch.dict(row, change), self.assertRaises(gate.Refusal):
                    controller.activate()
            with mock.patch.object(controller, "owner", gate.Owner(current.run, "2", current.sha)), self.assertRaises(
                gate.Refusal,
            ):
                controller.activate()
            with mock.patch.object(gate, "request", return_value=(b"", {gate.MARKER: old.key})), self.assertRaises(
                gate.Refusal,
            ):
                controller.activate()

            def move_worker(*_args, **_kwargs):
                worker["etag"] = "moved"
                return b"", {}

            with mock.patch.dict(worker), mock.patch.object(gate, "request", side_effect=move_worker), self.assertRaises(
                gate.Refusal,
            ):
                controller.activate()
            self.assertFalse(self.cloud.writes)
            gate.production_addresses.assert_not_called()

            # An ambiguous DELETE cannot be repeated by dispatching the same source again.
            detached_path = controller.scripts + "/" + old.script
            with mock.patch.dict(self.cloud.scripts), mock.patch.object(
                self.cloud, "after_delete", side_effect=gate.Refusal("write response lost"),
            ), self.assertRaises(gate.Refusal):
                controller.activate()
            with mock.patch.dict(deployments, total_count=2, workflow_runs=[
                *deployments["workflow_runs"], dict(deployments["workflow_runs"][0], id=52780000001),
            ]), self.assertRaises(gate.Refusal):
                controller.activate()
            self.assertEqual(self.cloud.writes, [("DELETE", detached_path)])
            with mock.patch.object(gate, "cf", Cloud()) as clean:
                clean.scripts[old.script] = worker
                controller.activate()
                self.assertEqual(clean.writes[0], ("DELETE", detached_path))
                self.assertEqual([op for op, _ in clean.writes], ["DELETE", "PUT", "POST", "POST"])
                self.assertEqual(clean.routes[1]["script"], current.script)
                self.assertEqual(clean.scripts["foreign"], Cloud().scripts["foreign"])
                self.assertNotIn(old.script, clean.scripts)

    def test_exact_handoff_and_cleanup_authorize_release(self):
        sequence = success("Validate deployment and run ordered live QA", steps=[success(step) for step in (
            "Dispatch public production QA", "Upload exact public child receipt",
            "Require exact public success and dispatch UserQA", "Upload exact UserQA child receipt",
            "Require exact UserQA and cleanup success",
        )])
        handoff = success("Dispatch automatic post-deploy live QA", steps=[
            success("Dispatch sequencer and bind its exact run ID"), success("Upload parent-issued exact-child authorization"),
        ])
        current = dict(display_title=f"Automatic post-deploy QA parent=100.1 source={OWNER.sha}",
                       status="in_progress", conclusion=None)
        parent = dict(actor={"login": gate.BOT}, triggering_actor={"login": gate.BOT},
                      status="completed", conclusion="success")
        env = dict(GITHUB_REPOSITORY=gate.REPO, GITHUB_REF="refs/heads/dev", GITHUB_EVENT_NAME="workflow_dispatch",
                   GITHUB_WORKFLOW_REF=f"{gate.REPO}/{gate.QA}@refs/heads/dev", GITHUB_SHA=OWNER.sha,
                   GITHUB_RUN_ID="101", GITHUB_RUN_ATTEMPT="1", GITHUB_ACTOR=gate.BOT, GITHUB_TRIGGERING_ACTOR=gate.BOT,
                   PARENT_RUN="100", PARENT_ATTEMPT="1", TARGET_SHA=OWNER.sha)
        with (
            mock.patch.dict(os.environ, env),
            mock.patch.object(gate, "github", return_value={"object": {"sha": OWNER.sha}}),
            mock.patch.object(gate, "actions_run", side_effect=lambda o, *_a, **_kw: parent if o == OWNER else current),
            mock.patch.object(gate, "inventory", side_effect=lambda o: (
                [success("Deploy production"), handoff] if o == OWNER else [sequence]
            )),
        ):
            self.assertEqual(gate.validate_caller("release"), OWNER)
            for row, changes in (
                (os.environ, {"GITHUB_REF": "refs/heads/other"}), (os.environ, {"TARGET_SHA": NEXT.sha}),
                (os.environ, {"GITHUB_TRIGGERING_ACTOR": "other"}), (parent, {"conclusion": "failure"}),
                (handoff["steps"][1], {"conclusion": "skipped"}), (sequence, {"conclusion": "failure"}),
                (sequence["steps"][2], {"conclusion": "skipped"}), (sequence["steps"][-1], {"conclusion": "skipped"}),
            ):
                with mock.patch.dict(row, changes), self.assertRaises(gate.Refusal):
                    gate.validate_caller("release")

    def test_isolated_pinned_dual_stack_trace(self):
        def probe(argv, *, timeout, max_output):
            self.assertEqual(set(os.environ), {"PATH", "LC_ALL"})
            self.assertEqual((timeout, max_output), (25, 4096))
            command = argv[-1]
            self.assertIn("/usr/bin/env -i /usr/bin/curl -q -", command)
            self.assertIn("--no-new-privs", command)
            self.assertIn("--max-redirs 0", command)
            self.assertTrue(command.endswith(" https://old-sparky.com/cdn-cgi/trace"))
            ip = IPV4 if " -4 " in command else IPV6
            return f"h=old-sparky.com\nip={ip}\n\n200".encode()

        transport = {"_safe_host_ssh": mock.Mock(return_value=(None, ["mock"], True)), "_run": probe}
        with tempfile.TemporaryDirectory() as directory:
            env = dict(PROD_SSH_HOST=IPV4, PROD_SSH_KEY="dummy", PROD_SSH_USER="dummy", RUNNER_TEMP=directory,
                       GH_TOKEN="test", CLOUDFLARE_API_TOKEN="test")
            with mock.patch.object(gate, "load_transport", return_value=transport), mock.patch.dict(os.environ, env):
                self.assertEqual(read_addresses(OWNER), [IPV4, IPV6])
                self.assertFalse(list(Path(directory).iterdir()))
            with mock.patch.object(gate, "load_transport", return_value=transport), mock.patch.dict(
                os.environ, dict(env, PROD_SSH_HOST="8.8.8.8"),
            ), self.assertRaises(gate.Refusal):
                read_addresses(OWNER)
        for trace in (
            "h=bad\nip=1.1.1.1\n200", "h=old-sparky.com\nip=1.1.1.1\n301",
            "h=old-sparky.com\nip=1.1.1.1\nip=1.1.1.1\n200",
            "h=old-sparky.com\nip=127.0.0.1\n200", "h=old-sparky.com\nip=::1\n200",
        ):
            with self.assertRaises(gate.Refusal):
                gate.trace_address(trace.encode(), 4)

    def test_rendered_worker_visitor_host_and_subrequest_boundaries(self):
        worker, page = gate.render(FILES, OWNER)
        self.assertEqual(page.count(b"data:image/webp;base64,"), 2)
        self.assertNotIn(b"<script", page)
        svg = ElementTree.fromstring(re.search(rb"<svg .*?</svg>", page, re.S)[0])
        for node in svg.iter():
            self.assertIn(node.tag, {"svg", "g", "path", "circle", "ellipse", "rect", "line", "polygon"})
            self.assertFalse(set(node.attrib) - {
                "aria-hidden", "viewBox", "width", "height", "x", "y", "x1", "y1", "x2", "y2",
                "cx", "cy", "r", "rx", "ry", "points", "d", "fill", "stroke", "stroke-linecap",
                "stroke-linejoin", "stroke-width", "opacity",
            })
            self.assertNotIn("url(", str(node.attrib).lower())
        raw, _ = gate.multipart(worker, (IPV4, IPV6))
        self.assertEqual(raw.count(b'"type":"secret_text"'), 2)
        for address in (IPV4, IPV6):
            self.assertNotIn(address.encode(), worker)
        encoded = base64.b64encode(worker).decode("ascii")
        program = f'const gate = (await import("data:text/javascript;base64,{encoded}")).default;\n' + """
        import assert from "node:assert/strict";
        assert.equal(process.env.CLOUDFLARE_ACCOUNT_ID, undefined);
        const env = {QA_IPV4:"1.1.1.1", QA_IPV6:"2606:4700:4700::1111"};
        globalThis.fetch = async request => request;
        async function run(path, ip, method="GET", extra={}, cf={}) {
          const request = new Request("https://" + path, {method, headers:{"CF-Connecting-IP":ip, ...extra}});
          request.cf = cf;
          const result = await gate.fetch(request, env);
          if (result === request) return "origin";
          assert.equal(result.status, 503);
          assert.equal(result.headers.get("retry-after"), "60");
          assert.match(result.headers.get("cache-control"), /no-store/);
          assert.match(result.headers.get("content-security-policy"), /style-src 'sha256-/);
          assert.equal(result.headers.get("x-old-sparky-maintenance"), "100.1." + "a".repeat(40));
          return result.text();
        }
        const site = "old-sparky.com/";
        assert.equal(await run(site, env.QA_IPV4), "origin");
        assert.equal(await run(site+"api/", env.QA_IPV6, "POST"), "origin");
        assert.equal(await run(site, "8.8.8.8", "HEAD"), "");
        assert.equal(JSON.parse(await run(site+"api/example", "8.8.8.8")).status, "maintenance");
        for (const blocked of [
          await run(site, "8.8.8.8", "GET", {"x-real-ip":env.QA_IPV4, "x-forwarded-for":env.QA_IPV4}),
          await run(site, env.QA_IPV4, "GET", {"cf-worker":"worker"}),
          await run(site, env.QA_IPV4, "GET", {"cf-ew-via":"worker"}),
          await run(site, env.QA_IPV4, "GET", {}, {worker:"internal"}),
          await run("other.example/", env.QA_IPV4),
        ]) assert.match(blocked, /Технические/);
        """
        if not self.node_bin or not Path(self.node_bin).is_absolute() or Path(self.node_bin).name != "node":
            self.fail("Set PLATFORM_NODE_BIN to an absolute Node 26.3.1 executable or put it on PATH")
        subprocess.run(
            [ROOT / "platform/tools/platform_node.sh", "--input-type=module", "-"],
            env={"PATH": "/usr/bin:/bin", "PLATFORM_NODE_BIN": self.node_bin},
            input=program, text=True, timeout=15, check=True,
            stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
        )
        with self.assertRaises(gate.Refusal):
            gate.render({**FILES, next(iter(FILES)): b"tampered"}, OWNER)

    def test_edge_probes_require_both_exact_responses(self):
        with mock.patch.object(gate.http.client, "HTTPSConnection") as factory:
            response = factory.return_value.getresponse.return_value
            response.status = 403
            with self.assertRaisesRegex(gate.Refusal, r"^CF zone HTTP 403$"):
                http_request("api.cloudflare.com", "/private", stage="CF zone")
            response.read.assert_not_called()
        envelope = {"success": True, "errors": [], "result": [{"id": gate.DRAFT[1]}]}
        with mock.patch.dict(os.environ, {"CLOUDFLARE_API_TOKEN": "fixture"}):
            gate.request.return_value = (b'{"success":true}', {})
            self.assertIsNone(cloud_request("/accounts/fixture/workers/scripts/owned", "DELETE"))
            self.assertIsNone(cloud_request("/zones/fixture/workers/routes/owned", "DELETE"))
            for refusal in (b'{"success":false}', b'{"success":true,"errors":[{}]}', b'{"success":true,"errors":null}'):
                gate.request.return_value = (refusal, {})
                with self.assertRaises(gate.Refusal):
                    cloud_request("/zones/fixture/workers/routes/owned", "DELETE")
            gate.request.return_value = (b'{"success":true}', {})
            with self.assertRaises(gate.Refusal):
                cloud_request("/accounts/fixture/workers/scripts")
            for invalid in (
                {"success": False}, {"errors": [{"code": 1}]}, {"errors": None}, {"result": {}},
                {"result_info": {"total_pages": 2}}, {"result_info": {"total_count": 2}},
                {"result_info": {"page": 2}}, {"result_info": {"count": 0}},
                {"result_info": {"cursor": "more"}}, {"result_info": {"cursors": {"after": "next"}}},
            ):
                gate.request.return_value = (json.dumps({**envelope, **invalid}).encode(), {})
                with self.subTest(invalid=invalid), self.assertRaises(gate.Refusal):
                    cloud_request("/accounts/fixture/workers/scripts")
        html = b"maintenance page"
        headers = {gate.MARKER: OWNER.key, "Cache-Control": "no-store", "Retry-After": "60"}
        page = (html, {**headers, "Content-Type": "text/html"})
        api = (b'{"status":"maintenance"}', {**headers, "Content-Type": "application/json"})
        with mock.patch.object(gate, "request", side_effect=[page, api]) as requests:
            verify_edge(OWNER, html)
            self.assertEqual([call.kwargs["status"] for call in requests.call_args_list], [503, 503])
        with mock.patch.object(gate, "request", side_effect=[page, (api[0], {**api[1], gate.MARKER: NEXT.key})]):
            with self.assertRaises(gate.Refusal):
                verify_edge(OWNER, html)

    def test_workflow_authority_source_and_routing(self):
        edge = ".github/workflows/platform-maintenance.yml"
        text = (ROOT / edge).read_text(encoding="utf-8")
        self.assertEqual(set(yaml.safe_load(text)[True]), {"workflow_call"})
        self.assertIn("group: platform-maintenance-route", text)
        self.assertIn("environment: production", text)
        self.assertNotIn("actions/checkout", text)
        self.assertNotIn("secrets: inherit", text)
        self.assertIn(hashlib.sha256((ROOT / "platform/tools/platform_maintenance.py").read_bytes()).hexdigest(), text)
        transport = (ROOT / "platform/tools/platform_host_tools_installed_check.py").read_bytes()
        self.assertIn(hashlib.sha256(transport).hexdigest(), Path(gate.__file__).read_text(encoding="utf-8"))
        deploy = yaml.safe_load((ROOT / gate.DEPLOY).read_text(encoding="utf-8"))["jobs"]
        self.assertEqual(deploy["maintenance"]["needs"], "candidate-acceptance")
        self.assertIn("github.actor == 'github-actions[bot]'", deploy["maintenance"]["if"])
        self.assertIn("inputs.mode == 'baseline-reconcile'", deploy["maintenance"]["if"])
        self.assertIn("needs.maintenance.outputs.ready == 'true'", deploy["production"]["if"])
        self.assertEqual(deploy["maintenance"]["with"]["phase"], "activate")
        qa = yaml.safe_load((ROOT / gate.QA).read_text(encoding="utf-8"))["jobs"]
        self.assertEqual(qa["maintenance"]["with"]["phase"], "confirm")
        self.assertEqual(qa["sequence"]["needs"], "maintenance")
        self.assertIn("status=passed userqa_run_id=$USER_QA_CHILD_RUN_ID", qa["sequence"]["steps"][-1]["run"])
        self.assertEqual(qa["release"]["needs"], "sequence")
        self.assertIn("needs.sequence.result == 'success'", qa["release"]["if"])
        self.assertEqual(qa["release"]["with"]["phase"], "release")
        self.assertNotIn("PROD_SSH_KEY", str(qa))
        runtime_paths = [
            ".github/workflows/platform-security.yml", "platform/tests/test_platform_maintenance.py",
            "platform/tests/test_platform_release_audit_hardening.py", "platform/docs/development-guide.md",
            "platform/docs/test-suite-governance.md",
        ]
        paths = [
            *runtime_paths,
            edge, gate.DEPLOY, gate.QA, "platform/tools/platform_maintenance.py", "platform/tools/platform_test_catalog.py",
            "platform/tests/test_platform_candidate_workflow_contract.py",
            "platform/tools/platform_host_tools_provision_operator.py", "platform/tests/test_platform_host_tools_bundle.py",
            "platform/tests/test_platform_secret_job_isolation.py",
            "platform/deploy/maintenance/index.html", "platform/deploy/maintenance/worker.js",
            "platform/docs/deployment-runbook.md", "platform/docs/cloudflare-production-checklist.md",
            "platform/docs/production-architecture.md", "platform/docs/csp-live-qa-runbook.md",
        ]
        cleanup_paths = [
            edge, "platform/tools/platform_maintenance.py", "platform/tests/test_platform_maintenance.py",
            "platform/tests/test_platform_secret_job_isolation.py", "platform/docs/cloudflare-production-checklist.md",
            "platform/docs/csp-live-qa-runbook.md", "platform/docs/test-suite-governance.md",
        ]
        for changed in (runtime_paths, paths, cleanup_paths):
            for route in (
                classifier.classify(changed, event="push", target_sha=OWNER.sha, branch="dev"),
                classifier.classify_cumulative_baseline_paths(changed, target_sha=OWNER.sha),
            ):
                self.assertEqual((route["class"], route["deployable"], route["fallback"]), ("full", True, False))
