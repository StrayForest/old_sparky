"""Offline contracts for the temporary, deployment-owned maintenance route."""

import base64
import hashlib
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
        self.scripts = {}
        self.writes = []

    def __call__(self, path, method="GET", data=None, *, boundary=None):
        routes = f"/zones/{ZONE}/workers/routes"
        scripts = f"/accounts/{ACCOUNT}/workers/scripts"
        if method == "GET":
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
                del self.scripts[name]
                return None
        if method == "POST" and path == routes:
            self.routes.append(dict(data, id=ROUTE))
            return {"id": ROUTE, **data}
        if path == routes + "/" + ROUTE:
            if method == "PUT":
                self.routes[1].update(data)
                return {"id": ROUTE, **data}
            if method == "DELETE":
                self.routes.pop(1)
                return {"id": ROUTE}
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
            mock.patch.object(gate.time, "sleep"),
        ):
            patch.start()
            self.addCleanup(patch.stop)

    def test_owner_only_release_and_changed_binding(self):
        controller = gate.Maintenance(OWNER)
        fingerprint = controller.activate()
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
            with mock.patch.object(gate, "request", return_value=(b"", {})):
                controller.release()
        self.assertEqual(len(self.cloud.routes), 1)
        self.assertEqual(self.cloud.scripts, {})

    def test_atomic_takeover_and_late_release(self):
        first = gate.Maintenance(OWNER)
        fingerprint = first.activate()
        jobs = [success("Cover production / Guard maintenance route",
                        steps=[success("Maintenance binding " + fingerprint)])]
        with mock.patch.object(gate, "inventory", return_value=jobs), mock.patch.object(
            gate, "previous_owner", return_value=OWNER,
        ):
            second = gate.Maintenance(NEXT)
            second.activate()
            with self.assertRaises(gate.Refusal):
                first.release()
        self.assertEqual(second.route(), (ROUTE, NEXT.script))
        self.assertNotIn(OWNER.script, self.cloud.scripts)
        self.assertFalse(any(method == "DELETE" and "/routes/" in path for method, path in self.cloud.writes))

    def test_unverified_routes_and_script_collisions_never_write(self):
        controller = gate.Maintenance(OWNER)
        for pattern in (gate.PATTERN, gate.DRAFT[0], gate.DOMAIN + "/api/*", "*"):
            self.cloud.routes.append({"id": ROUTE, "script": "foreign", "pattern": pattern})
            with self.subTest(pattern=pattern), self.assertRaises(gate.Refusal):
                controller.activate()
            self.cloud.routes.pop()
        self.cloud.scripts[OWNER.script] = dict(id=OWNER.script, etag="old", created_on="start", modified_on="end")
        with self.assertRaises(gate.Refusal):
            controller.activate()
        self.assertFalse(self.cloud.writes)

    def test_predeployment_probe_failure_undoes_only_known_writes(self):
        controller = gate.Maintenance(OWNER)
        with mock.patch.object(gate, "wait_for_cover", side_effect=gate.Refusal("probe")), self.assertRaises(gate.Refusal):
            controller.activate()
        self.assertIsNone(controller.route())
        self.assertEqual(self.cloud.scripts, {})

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
                gate.request("api.cloudflare.com", "/private", stage="CF zone")
            response.read.assert_not_called()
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
        for changed in (runtime_paths, paths):
            for route in (
                classifier.classify(changed, event="push", target_sha=OWNER.sha, branch="dev"),
                classifier.classify_cumulative_baseline_paths(changed, target_sha=OWNER.sha),
            ):
                self.assertEqual((route["class"], route["deployable"], route["fallback"]), ("full", True, False))
