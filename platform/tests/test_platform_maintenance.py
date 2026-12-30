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
ZONE = "3" * 32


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
