"""Offline contracts for the temporary, deployment-owned maintenance route."""

import base64
from copy import deepcopy
from email.message import Message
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
ZONE = "3" * 32
CREATED = "2026-12-30T17:12:04.100000Z"
MODIFIED = "2026-12-30T17:12:04.700000Z"


def success(name, **extra):
    return {"name": name, "status": "completed", "conclusion": "success", **extra}


class Cloud:
    def __init__(self):
        self.routes = [{"pattern": gate.DRAFT[0], "script": gate.DRAFT[1], "id": "4" * 32}]
        self.scripts = {
            gate.DRAFT[1]: {"id": gate.DRAFT[1]},
            "foreign": {"id": "foreign", "etag": "untouched"},
        }
        self.after_delete = mock.Mock(return_value=None)
        self.after_route_delete = mock.Mock(return_value={"id": ROUTE})
        self.preview = {"enabled": False, "previews_enabled": False}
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
            if path.endswith("/subdomain"):
                return self.preview
        self.writes.append((method, path))
        if path.startswith(scripts + "/"):
            name = path.split("/")[5]
            if method == "POST" and path.endswith("/subdomain"):
                return data
            if method == "PUT" and boundary:
                if name in self.scripts:
                    raise AssertionError("script collision")
                self.scripts[name] = dict(id=name, etag="test", created_on=CREATED, modified_on=CREATED)
                return self.scripts[name].copy()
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

        # A receipt ID may differ from the script name. Only an exact
        # inventory delta authorizes the final public check.
        opaque = {"id": "5" * 32}
        for outcome, succeeds in (
            ({}, True), ({"id": OWNER.script}, True), ({"status": "ok"}, True), (True, True),
            ({"id": None}, True), ({"id": ""}, True), ({"id": "foreign"}, False), ({"id": []}, False),
            (opaque, True), ({**opaque, "script_name": OWNER.script}, True),
            ({"id": gate.DRAFT[1]}, False), ({"id": NEXT.script}, False), ({"id": " "}, False),
            ({"id": "x" * 257}, False), ({"id": False}, False),
            ({**opaque, "name": "unknown-worker"}, False), ({**opaque, "script_name": NEXT.script}, False),
            ({"id": OWNER.script, "script": "foreign"}, False), ({**opaque, "worker_name": None}, False),
            ({**opaque, "worker": gate.DRAFT[1]}, False), ({**opaque, "deleted": False}, False),
            ({**opaque, "status": "pending"}, False), ({**opaque, "success": False}, False),
            ({**opaque, "errors": [{}]}, False), (False, False), ([], False),
            ("retained", False), ("missing", False), ("changed", False), ("draft", False), ("draft-change", False),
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
                elif outcome == "draft-change":
                    cloud.scripts[gate.DRAFT[1]]["deployment_id"] = "changed"
                elif outcome == "duplicate":
                    cloud.scripts["unexpected"] = {"id": "foreign"}
                elif outcome == "route":
                    cloud.routes[0]["id"] = "9" * 32
                elif outcome == "lost":
                    raise gate.Refusal("write response lost")
                return opaque if isinstance(outcome, str) else outcome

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
                if outcome == "retained":
                    self.assertEqual(cloud.reads, [candidate.routes, candidate.scripts] * 6)
                if isinstance(outcome, dict):
                    self.assertEqual(cloud.reads, [candidate.routes, candidate.scripts])
                self.assertEqual([path for method, path in cloud.writes if method == "DELETE"],
                                 [candidate.routes + "/" + ROUTE, candidate.scripts + "/" + OWNER.script])
        self._check_inventory_delays(jobs)
        self._check_route_responses(jobs)

    def _check_inventory_delays(self, jobs):
        cloud = Cloud()
        cloud.after_delete.return_value = {"id": "opaque-deletion-receipt"}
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
        self.assertEqual(gate.time.sleep.call_args_list, [mock.call(2)] * 5)
        self.assertEqual([method for method, _ in cloud.writes], ["PUT", "POST", "POST", "DELETE", "DELETE"])
        self.assertEqual((cloud.routes, cloud.scripts), (Cloud().routes, Cloud().scripts))
        self._check_upload_stability()

    def _check_upload_stability(self):
        self.assertEqual(gate.timestamp(CREATED), gate.timestamp("2026-12-30T17:12:04.1+00:00"))
        self.assertNotEqual(gate.timestamp(CREATED), gate.timestamp("2026-12-30T17:12:04.100000001Z"))
        for outcome in ("settled", "other", "draft", "created", "etag", "missing", "route", "late",
                        "twice", "stale", "preview", "module", "final"):
            cloud = Cloud()
            reads = 0

            def provider(path, method="GET", data=None, *, boundary=None):
                nonlocal reads
                if method == "GET" and path.endswith("/workers/scripts") and cloud.writes:
                    reads += 1
                    if reads == 1:
                        cloud.scripts[OWNER.script]["created_on"] = "2026-12-30T17:12:04.1Z"
                        cloud.scripts[OWNER.script]["modified_on"] = "2026-12-30T17:12:04.10+00:00"
                    if outcome == "stale":
                        return [item for name, item in cloud.scripts.items() if name != OWNER.script]
                    if reads == 2:
                        worker = cloud.scripts[OWNER.script]
                        worker["created_on"] = CREATED
                        worker["modified_on"] = MODIFIED
                        if outcome == "other":
                            cloud.scripts["foreign"]["etag"] = "changed"
                        elif outcome == "draft":
                            cloud.scripts[gate.DRAFT[1]]["tag"] = "changed"
                        elif outcome in ("created", "etag"):
                            worker["created_on" if outcome == "created" else "etag"] = "changed"
                        elif outcome == "missing":
                            del cloud.scripts[OWNER.script]
                        elif outcome == "late":
                            worker["modified_on"] = "2026-12-30T17:12:12Z"
                        elif outcome == "preview":
                            cloud.preview["previews_enabled"] = True
                    if reads == 3 and outcome == "twice":
                        cloud.scripts[OWNER.script]["modified_on"] = "2026-12-30T17:12:04.8Z"
                    if reads == 4 and outcome == "final":
                        cloud.scripts[OWNER.script]["etag"] = "changed"
                if method == "GET" and path.endswith("/workers/routes") and reads == 1 and outcome == "route":
                    cloud.routes.append(dict(pattern=gate.PATTERN, id=ROUTE, script="foreign"))
                return cloud(path, method, data, boundary=boundary)

            gate.time.sleep.reset_mock()
            with self.subTest(upload=outcome), mock.patch.object(gate, "cf", provider), mock.patch.object(
                gate.time, "time", return_value=gate.timestamp(CREATED)
            ), mock.patch.object(gate, "verify_module") as check:
                controller = gate.Maintenance(OWNER)
                if outcome == "settled":
                    binding = controller.activate()
                    check.assert_called_once_with(controller.scripts + "/" + OWNER.script, controller.module)
                    self.assertEqual(binding, controller.binding(OWNER, (ROUTE, OWNER.script),
                                                                 ("test", CREATED, MODIFIED)))
                    self.assertEqual(gate.time.sleep.call_args_list, [mock.call(2)] * 2)
                    self.assertEqual([method for method, _ in cloud.writes], ["PUT", "POST", "POST"])
                else:
                    if outcome == "module":
                        check.side_effect = gate.Refusal("module")
                    with self.assertRaises(gate.Refusal):
                        controller.activate()
                    self.assertEqual([method for method, _ in cloud.writes], ["PUT", "POST"])
                    if outcome == "stale":
                        self.assertEqual((reads, gate.time.sleep.call_count), (6, 5))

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
        # Even a fully identified older detached script must never cause
        # another DELETE, a new upload or a route change on activation.
        for name in (OWNER.script, NEXT.script, gate.Owner("99", "1", "c" * 40).script):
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
        self._check_failed_upload()
        self._check_module_download()

    def _check_failed_upload(self):
        prior = gate.FAILED_UPLOAD
        skipped = gate.SKIPPED_COVER
        refused = gate.VERSION_REFUSED
        audited = gate.AUDIT
        obsolete = gate.CALLER_REFUSED
        owner = gate.Owner("53000000000", "1", "f" * 40)
        module, _ = gate.render(FILES, prior)
        self.assertEqual(len(module), 65883)
        self.assertEqual(gate.digest(module), "8d9b89d21d7d9e0827eb6aa53f5748dcfb4ccb59237ad42a3876d9857287cfae")
        for outcome in ("exact", "optional", "unknown", "source", "metadata", "failed", "wrong-step", "step-time",
                        "handoff", "deploy", "rerun", "wrong-history", "skipped-rerun", "skipped-ref", "skipped-id",
                        "skipped-parent", "cover-ran", "cover-steps", "gate-steps", "deploy-steps", "qa-steps",
                        "baseline", "extra-failure", "target", "cleanup", "foreign", "skipped-qa", "missing-run",
                        "parent", "intervening", "late-run", "active-qa", "caller", "denied", "public", "version",
                        "extra", "wrong-id", "etag", "wrong-time", "version-time", "secret", "extra-binding",
                        "apex", "other", "preview", "module", "drift", "lost", "delta", "list-empty-errors",
                        "refusal-step", "refusal-jobs", "refusal-attempt", "refusal-qa", "refusal-parent",
                        "audit-workflow", "audit-attempt", "audit-job", "audit-step", "audit-sha", "audit-qa",
                        "artifact-id", "artifact-name", "artifact-size", "artifact-digest", "artifact-owner",
                        "artifact-expiry", "artifact-count", "late-expiry", "extra-script", "absent-etag",
                        "list-errors", "detail-null", "detail-errors", "detail-missing", "list-missing",
                        "list-page", "detail-page", "list-false", "bad-uuid", "late-version", "no-created",
                        "duplicate-list", "duplicate-detail", "late-preview", "late-module", "malformed-json",
                        "inner-pagination", "invalid-number", "detail-false", "bad-detail-version",
                        "obsolete-id", "obsolete-step", "obsolete-gate", "obsolete-qa", "old-number", "wrong-attempt"):
            cloud = Cloud()
            if outcome != "extra-script":
                del cloud.scripts["foreign"]
            cloud.scripts[prior.script] = dict(id=prior.script, etag="test", created_on=CREATED, modified_on=MODIFIED)
            version = dict(id="18f97339-c287-4872-9bdd-e2135c07ec12", number=1,
                           metadata={"created_on": CREATED, "source": "api"})
            cloud.versions = [version]
            cloud.detail = dict(deepcopy(version), resources={
                "script": {"etag": "test"},
                "bindings": [{"name": "QA_IPV4", "type": "secret_text"}, {"name": "QA_IPV6", "type": "secret_text"}],
            })
            cover = dict(name="Cover production / Guard maintenance route", id=163433519289, status="completed",
                         conclusion="failure", started_at="2026-12-30T17:11:55Z", completed_at="2026-12-30T17:12:11Z",
                         steps=[success("Set up job", number=1),
                                dict(name="Apply exact maintenance policy", number=2, status="completed",
                                     conclusion="failure", started_at=gate.FAILED_START, completed_at=gate.FAILED_END),
                                dict(name="Maintenance binding ", number=3, status="completed", conclusion="skipped"),
                                success("Complete job", number=4)])
            def historical(name, job_id, count):
                return dict(id=job_id, name=name, status="completed", conclusion="success" if count else "skipped",
                            steps=[success(f"step {i}", number=i) for i in range(1, count + 1)])

            gate_name = "Candidate acceptance required gate"
            baseline_name = "Exact baseline journeys and migration compatibility"
            jobs, skipped_jobs, refusal_jobs, obsolete_jobs = [
                [historical(name, ids[index], n) for name, *ids, n in gate.SHARED_JOBS] for index in range(4)
            ]
            jobs.extend([cover, historical(gate_name, 163433310362, 3), historical(baseline_name, 163430543793, 21)])
            old_cover = deepcopy(cover)
            old_cover.update(id=163484125658, started_at="2026-12-30T18:35:39Z", completed_at="2026-12-30T18:35:55Z")
            old_cover["steps"][1].update(started_at="2026-12-30T18:35:40Z", completed_at="2026-12-30T18:35:53Z")
            refusal_jobs.extend([old_cover, historical(gate_name, 163484025246, 3),
                                 historical(baseline_name, 163481365481, 21)])
            last_cover = deepcopy(cover)
            last_cover.update(id=163510834026, started_at="2026-12-30T19:21:02Z", completed_at="2026-12-30T19:21:05Z")
            last_cover["steps"][1].update(started_at="2026-12-30T19:21:03Z", completed_at="2026-12-30T19:21:04Z")
            obsolete_jobs.extend([last_cover, historical(gate_name, 163510735343, 3),
                                  historical(baseline_name, 163508335025, 21)])
            audit_job = historical("Query Cloudflare production evidence", 163502348285, 5)
            for step, name in zip(audit_job["steps"], (
                "Set up job", "Require Cloudflare audit credentials", "Run read-only Cloudflare audit",
                "Upload redacted Cloudflare audit evidence", "Complete job",
            ), strict=True):
                step["name"] = name
            baseline = historical(baseline_name, 163457079751, 21)
            baseline["conclusion"] = "failure"
            for step in baseline["steps"][16:]:
                step["number"] += 12
            for index in (13, 14, 16, 17):
                baseline["steps"][index]["conclusion"] = "skipped"
            baseline["steps"][12].update(
                name="Run the full journey suite against the exact active baseline E artifact", conclusion="failure",
                started_at="2026-12-30T17:53:28Z", completed_at="2026-12-30T17:55:48Z",
            )
            baseline["steps"][15]["name"] = "Remove baseline acceptance data"
            skipped_jobs.extend([historical(gate_name, 163460304758, 0), historical("Cover production", 163460304753, 0),
                                 baseline])
            by_id = {job["id"]: job for job in jobs + skipped_jobs + refusal_jobs + obsolete_jobs}
            target = by_id[163457079784]["steps"][11]
            target["name"] = "Run full journeys against the immutable candidate artifact"
            history = ((prior, jobs), (skipped, skipped_jobs), (refused, refusal_jobs), (audited, [audit_job]),
                       (obsolete, obsolete_jobs))
            for attempt, records in history:
                for job in records:
                    job.update(run_id=int(attempt.run), run_attempt=1, head_sha=attempt.sha, head_branch="dev")
            run = dict(id=int(prior.run), run_attempt=1, head_sha=prior.sha, head_branch="dev", event="workflow_dispatch",
                       actor={"login": gate.BOT}, triggering_actor={"login": gate.BOT}, path=gate.DEPLOY,
                       repository={"full_name": gate.REPO, "id": 1341308177},
                       head_repository={"full_name": gate.REPO, "id": 1341308177},
                       status="completed", conclusion="failure", workflow_id=339062690, run_number=1315)
            failed = dict(run, id=int(skipped.run), head_sha=skipped.sha, run_number=1316)
            refusal = dict(run, id=int(refused.run), head_sha=refused.sha, run_number=1317)
            previous = dict(run, id=int(obsolete.run), head_sha=audited.sha, run_number=1318)
            audit = dict(run, id=int(audited.run), head_sha=audited.sha, workflow_id=350868939, run_number=9,
                         path=".github/workflows/platform-cloudflare-readonly-audit.yml", conclusion="success",
                         actor={"type": "User", "id": 1}, triggering_actor={"type": "User", "id": 1})
            archive = dict(id=18269995720, name="cloudflare-readonly-audit-52819793983-1", size_in_bytes=891,
                           digest="sha256:5fc5e98006ffd30ed36bdbf3a8974edc5fd3ff6f7ec36d4ed4c348a5d80fd88c",
                           expired=False, workflow_run=dict(id=int(audited.run), head_sha=audited.sha, head_branch="dev",
                                                            repository_id=1341308177, head_repository_id=1341308177))
            runs = [run, failed, refusal, previous, dict(run, id=int(owner.run), head_sha=owner.sha, run_number=1319,
                                                        status="in_progress", conclusion=None)]
            commit = {"sha": owner.sha, "parents": [{"sha": audited.sha}]}
            predecessor = {"sha": skipped.sha, "parents": [{"sha": prior.sha}]}
            denied_commit = {"sha": refused.sha, "parents": [{"sha": skipped.sha}]}
            audit_commit = {"sha": audited.sha, "parents": [{"sha": refused.sha}]}
            if outcome == "optional":
                del version["metadata"], cloud.detail["metadata"], cloud.detail["resources"]["script"]
            elif outcome == "unknown":
                version["metadata"]["source"] = "unknown"
            elif outcome == "source":
                cloud.detail["metadata"]["source"] = "dash"
            elif outcome == "metadata":
                version["metadata"] = []
            elif outcome == "refusal-step":
                old_cover["steps"][1]["completed_at"] = gate.FAILED_END
            elif outcome == "refusal-jobs":
                by_id[163484383251]["steps"] = [success("Set up job")]
            elif outcome == "refusal-attempt":
                refusal["run_attempt"] += 1
            elif outcome == "refusal-parent":
                denied_commit["parents"] = []
            elif outcome == "obsolete-id":
                last_cover["id"] += 1
            elif outcome == "obsolete-step":
                last_cover["steps"][1]["completed_at"] = gate.FAILED_END
            elif outcome == "obsolete-gate":
                by_id[163510735343]["conclusion"] = "skipped"
            elif outcome == "obsolete-qa":
                by_id[163510922609]["steps"] = [success("Set up job")]
            elif outcome == "old-number":
                runs[-1]["run_number"] = 1317
            elif outcome == "wrong-attempt":
                runs[-1]["run_attempt"] += 1
            elif outcome == "audit-workflow":
                audit["workflow_id"] += 1
            elif outcome == "audit-attempt":
                audit["run_attempt"] += 1
            elif outcome == "audit-job":
                audit_job["id"] += 1
            elif outcome == "audit-step":
                audit_job["steps"][2]["conclusion"] = "skipped"
            elif outcome == "audit-sha":
                audit["head_sha"] = prior.sha
            elif outcome == "artifact-id":
                archive["id"] += 1
            elif outcome == "artifact-name":
                archive["name"] += "-extra"
            elif outcome == "artifact-size":
                archive["size_in_bytes"] += 1
            elif outcome == "artifact-digest":
                archive["digest"] = "sha256:" + "a" * 64
            elif outcome == "artifact-owner":
                archive["workflow_run"]["head_sha"] = prior.sha
            elif outcome == "artifact-expiry":
                archive["expired"] = True
            elif outcome == "failed":
                cover["id"] += 1
            elif outcome == "wrong-step":
                cover["steps"][2]["name"] += "a" * 64
            elif outcome == "step-time":
                cover["steps"][1]["completed_at"] = gate.FAILED_START
            elif outcome == "handoff":
                by_id[163433767603]["steps"] = [success("dispatch")]
            elif outcome == "deploy":
                by_id[163433766310]["conclusion"] = "success"
            elif outcome == "rerun":
                run["run_attempt"] = 2
            elif outcome == "wrong-history":
                failed["workflow_id"] += 1
            elif outcome == "skipped-rerun":
                failed["run_attempt"] = 2
            elif outcome == "skipped-ref":
                failed["head_sha"] = prior.sha
            elif outcome == "skipped-id":
                by_id[163460304753]["id"] += 1
            elif outcome == "skipped-parent":
                predecessor["parents"] = []
            elif outcome == "cover-ran":
                by_id[163460304753]["conclusion"] = "success"
            elif outcome in ("cover-steps", "gate-steps", "deploy-steps", "qa-steps"):
                selected = {"cover-steps": 163460304753, "gate-steps": 163460304758,
                            "deploy-steps": 163460306722, "qa-steps": 163460306168}
                by_id[selected[outcome]]["steps"] = [success("Set up job")]
            elif outcome == "baseline":
                baseline["steps"][12]["name"] = "another failure"
            elif outcome == "extra-failure":
                baseline["steps"][13] = dict(baseline["steps"][12], number=14)
            elif outcome == "target":
                target["conclusion"] = "skipped"
            elif outcome == "cleanup":
                baseline["steps"][15]["conclusion"] = "skipped"
            elif outcome == "foreign":
                failed["actor"] = {"login": "foreign"}
            elif outcome == "missing-run":
                runs.pop(1)
            elif outcome == "parent":
                commit["parents"].append({"sha": "0" * 40})
            elif outcome == "intervening":
                runs[-1]["run_number"] += 1
            elif outcome == "version":
                version["number"] = 2
            elif outcome == "bad-uuid":
                version["id"] = "../path"
            elif outcome == "bad-detail-version":
                cloud.detail["number"] = True
            elif outcome == "absent-etag":
                del cloud.detail["resources"]["script"]["etag"]
            elif outcome == "no-created":
                del cloud.detail["metadata"]["created_on"]
            elif outcome == "extra":
                cloud.versions.append(version)
            elif outcome == "wrong-id":
                cloud.detail["id"] = "another"
            elif outcome == "etag":
                cloud.detail["resources"]["script"]["etag"] = "changed"
            elif outcome == "wrong-time":
                cloud.scripts[prior.script]["modified_on"] = "2026-12-30T17:12:10Z"
            elif outcome == "version-time":
                cloud.detail["metadata"]["created_on"] = MODIFIED
            elif outcome == "secret":
                cloud.detail["resources"]["bindings"][0]["type"] = "plain_text"
            elif outcome == "extra-binding":
                cloud.detail["resources"]["bindings"].append({"name": "foreign", "type": "secret_text"})
            elif outcome == "apex":
                cloud.routes.append(dict(pattern=gate.PATTERN, id=ROUTE, script=prior.script))
            elif outcome == "other":
                cloud.scripts[OWNER.script] = dict(cloud.scripts[prior.script], id=OWNER.script)
            elif outcome == "preview":
                cloud.preview["enabled"] = True
            elif outcome == "lost":
                cloud.after_delete.side_effect = gate.Refusal("response lost")
            elif outcome == "delta":
                cloud.after_delete.side_effect = lambda _: cloud.scripts[gate.DRAFT[1]].update(etag="changed")

            def github(path):
                for (attempt, records), evidence in zip(history, (run, failed, refusal, audit, previous), strict=True):
                    if path == "/actions/runs/" + attempt.run:
                        return evidence
                    if path == f"/actions/runs/{attempt.run}/attempts/1/jobs?per_page=100":
                        return {"jobs": records, "total_count": len(records)}
                if path == f"/actions/runs/{audited.run}/artifacts?per_page=100":
                    return {"artifacts": [archive], "total_count": 2 if outcome == "artifact-count" else 1}
                for row in (commit, predecessor, denied_commit, audit_commit):
                    if path == "/git/commits/" + row["sha"]:
                        return row
                if path.startswith("/actions/workflows/platform-production-deploy.yml/runs?"):
                    return {"workflow_runs": runs, "total_count": len(runs)}
                if path.startswith("/actions/workflows/") and "head_sha=" + prior.sha in path:
                    return {"workflow_runs": [], "total_count": int(outcome == "active-qa")}
                if path.startswith("/actions/workflows/") and "head_sha=" + skipped.sha in path:
                    children = [dict(status="completed", head_sha=skipped.sha,
                                     path=".github/workflows/" + path.split("/")[3])] if outcome == "skipped-qa" else []
                    return {"workflow_runs": children, "total_count": len(children)}
                for candidate, key in ((refused, "refusal-qa"), (audited, "audit-qa")):
                    if path.startswith("/actions/workflows/") and "head_sha=" + candidate.sha in path:
                        return {"workflow_runs": [], "total_count": int(outcome == key)}
                raise AssertionError("unexpected historical read")

            def version_read(host, url, *, stage, method, headers, status):
                self.assertEqual((host, method, status), ("api.cloudflare.com", "GET", 200))
                self.assertEqual(headers, {"Authorization": "Bearer fixture"})
                listing = url == "/client/v4" + path + "/versions"
                if not listing:
                    self.assertEqual(url, "/client/v4" + path + "/versions/" + version["id"])
                    self.assertNotEqual(outcome, "bad-uuid")
                name = "list" if listing else "detail"
                result = {"items": cloud.versions} if listing else cloud.detail
                errors = None if listing and outcome != "list-empty-errors" else []
                body = dict(success=True, result=result, errors=errors)
                if outcome == name + "-errors":
                    body["errors"] = [{"code": 1}]
                elif outcome == name + "-missing":
                    del body["errors"]
                elif outcome == name + "-page":
                    body["result_info"] = {"total_pages": 2}
                elif outcome == name + "-false":
                    body["success"] = 1
                elif outcome == name + "-null":
                    body["errors"] = None
                elif listing and outcome == "inner-pagination":
                    body["result"]["cursor"] = "more"
                raw = gate.encode(body)
                if outcome == "malformed-json":
                    raw = b"{"
                if outcome == "invalid-number":
                    raw = b'{"value":NaN,' + raw[1:]
                if outcome == "duplicate-" + name:
                    raw = raw.replace(b'"number":1', b'"number":2,"number":1')
                return raw, {}

            def public():
                if outcome == "public":
                    raise gate.Refusal("unexpected public response")
                if outcome == "late-run":
                    runs.append(dict(run, id=int(owner.run) + 1))
                if outcome == "drift":
                    cloud.scripts[gate.DRAFT[1]]["etag"] = "changed"
                if outcome == "late-expiry":
                    archive["expired"] = True
                if outcome == "late-version":
                    version["id"] = cloud.detail["id"] = "a" + version["id"][1:]
                if outcome == "late-preview":
                    cloud.preview["previews_enabled"] = True

            with self.subTest(repair=outcome), mock.patch.object(gate, "cf", cloud), mock.patch.dict(
                os.environ, {"DEPLOY_MODE": "deploy", "CLOUDFLARE_API_TOKEN": "fixture"}
            ), mock.patch.object(gate, "validate_caller", return_value=NEXT if outcome == "caller" else owner):
                controller = gate.Maintenance(owner)
                path = controller.scripts + "/" + prior.script
                with mock.patch.object(gate, "github", github), mock.patch.object(
                    gate, "verify_public", side_effect=public
                ), mock.patch.object(gate, "verify_module") as check, mock.patch.object(gate, "request", version_read):
                    if outcome == "module":
                        check.side_effect = gate.Refusal("module")
                    if outcome == "denied":
                        check.side_effect = gate.Refusal("CF module HTTP 403")
                    if outcome == "late-module":
                        check.side_effect = [None, gate.Refusal("changed")]
                    if outcome in ("exact", "list-empty-errors"):
                        controller.activate()
                        self.assertEqual(check.call_args_list, [mock.call(path, module)] * 2)
                        self.assertEqual([method for method, _ in cloud.writes], ["DELETE", "PUT", "POST", "POST"])
                        self.assertEqual(cloud.writes[0], ("DELETE", path))
                        self.assertEqual(cloud.routes[1]["script"], owner.script)
                    else:
                        with self.assertRaises(gate.Refusal):
                            controller.activate()
                        self.assertEqual(cloud.writes, [("DELETE", path)] if outcome in ("lost", "delta") else [])

    def _check_module_download(self):
        raw, _ = gate.render(FILES, gate.FAILED_UPLOAD)
        part = (b'--test\r\nContent-Disposition: form-data; name="worker.js"; filename="worker.js"\r\n'
                b'Content-Type: application/javascript+module\r\n\r\n' + raw + b"\r\n")
        end = b"--test--\r\n"
        multipart = "multipart/form-data; boundary=test"
        for mime, data, ok in (
            (multipart, part + end, True), ("application/javascript", raw, True),
            (multipart, part + end + b"\r\n", True), (multipart, part + end + b"\r\nextra", False),
            ("text/javascript", raw, True), ("application/javascript+module", raw, True),
            (multipart, part * 2 + end, False), (multipart, part, False),
            (multipart, part.replace(b"worker.js", b"other.js") + end, False),
            (multipart, part.replace(b'filename="worker.js"', b'filename="other.js"') + end, False),
            ("application/javascript", raw + b"x", False), ("application/json", raw, False),
        ):
            headers = Message()
            headers["Content-Type"] = mime
            with mock.patch.dict(os.environ, {"CLOUDFLARE_API_TOKEN": "fixture"}), mock.patch.object(
                gate, "request", return_value=(data, headers)
            ):
                if ok:
                    gate.verify_module("/fixture", raw)
                else:
                    with self.assertRaises(gate.Refusal):
                        gate.verify_module("/fixture", raw)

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
        queued = dict(status="queued", conclusion=None)
        active = dict(status="in_progress", conclusion=None)
        env.update(GITHUB_WORKFLOW_REF=f"{gate.REPO}/{gate.DEPLOY}@refs/heads/dev", DEPLOY_MODE="deploy")
        for states, heads, initial, sleeps, error in (
            ([queued, queued, active], [OWNER.sha] * 3, True, 2, None),
            ([queued] * 3, [OWNER.sha] * 3, True, 2, "caller not in progress"),
            ([queued], [OWNER.sha], False, 0, "caller not in progress"),
            ([queued, active], [OWNER.sha, NEXT.sha], True, 1, "caller dev head changed"),
            ([dict(active, status="waiting")], [OWNER.sha], True, 0, "caller not in progress"),
            ([dict(active, conclusion="failure")], [OWNER.sha], True, 0, "caller already concluded"),
        ):
            with (
                self.subTest(states=states, heads=heads),
                mock.patch.dict(os.environ, env),
                mock.patch.object(gate, "github", side_effect=[{"object": {"sha": sha}} for sha in heads]),
                mock.patch.object(gate, "actions_run", side_effect=states),
                mock.patch.object(gate, "inventory", return_value=[success("Candidate acceptance required gate")]),
                mock.patch.object(gate.time, "sleep") as pause,
            ):
                if error:
                    with self.assertRaisesRegex(gate.Refusal, error):
                        gate.validate_caller("activate", initial=initial)
                else:
                    self.assertEqual(gate.validate_caller("activate", initial=initial), gate.Owner("101", "1", OWNER.sha))
                self.assertEqual(pause.call_args_list, [mock.call(2)] * sleeps)
                self.assertFalse(self.cloud.writes)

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
            exact = f"/accounts/{ACCOUNT}/workers/scripts/{gate.FAILED_UPLOAD.script}"
            for other in (exact + "/versions", exact + "-extra", exact.replace(ACCOUNT, "f" * 32)):
                with self.assertRaises(gate.Refusal):
                    gate.audited_version(other)
            gate.request.assert_not_called()
            gate.request.return_value = (b'{"success":true,"errors":null,"result":{"items":[{}]}}', {})
            with self.assertRaises(gate.Refusal):
                cloud_request(exact + "/versions")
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
            for suffix, result in (
                ("versions", {"items": [{"number": 1}]}),
                ("versions/fixture", {"number": 1}),
                ("subdomain", {"enabled": False, "previews_enabled": False}),
            ):
                path = "/accounts/fixture/workers/scripts/owned/" + suffix
                gate.request.return_value = (gate.encode({**envelope, "result": result}), {})
                self.assertEqual(cloud_request(path), result)
                for invalid in ({"result_info": {"total_pages": 2}}, {"result": []}, {"errors": [{}]}):
                    gate.request.return_value = (gate.encode({**envelope, "result": result, **invalid}), {})
                    with self.assertRaises(gate.Refusal):
                        cloud_request(path)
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
