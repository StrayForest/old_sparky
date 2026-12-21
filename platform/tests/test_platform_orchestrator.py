from __future__ import annotations

import json
from pathlib import Path
import shutil
import tempfile
import unittest

from tools import platform_orchestrator as orchestrator


def write_fixture(root: Path) -> None:
    (root / "AGENTS.md").write_text("# Root instructions\n", encoding="utf-8")
    agents = root / ".codex" / "agents"
    agents.mkdir(parents=True)
    config = [
        "[agents]",
        'enabled = true',
        'default_subagent_model = "gpt-6-luna"',
        'default_subagent_reasoning_effort = "low"',
    ]
    roles = {
        "orchestrator": (
            "one owner per write scope; three levels; unregistered chats; "
            "Keep complete required gates; preserve all unrelated changes",
            "medium",
        ),
        "executor": (
            "Own only the paths; Preserve unrelated edits; canonical checks; "
            "do not claim that other chats or agents are connected",
            "low",
        ),
    }
    for name, (instructions, effort) in roles.items():
        (agents / f"{name}.toml").write_text(
            "\n".join(
                (
                    f'name = "{name}"',
                    f'description = "{name} role"',
                    'model = "gpt-6-luna"',
                    f'model_reasoning_effort = "{effort}"',
                    f'developer_instructions = "{instructions}"',
                    "",
                )
            ),
            encoding="utf-8",
        )
        config.extend(
            (
                "",
                f"[agents.{name}]",
                f'description = "{name} role"',
                f'config_file = "agents/{name}.toml"',
            )
        )
    (root / ".codex" / "config.toml").write_text("\n".join(config), encoding="utf-8")
    tools = root / "platform" / "tools"
    tools.mkdir(parents=True)
    (root / "platform" / "docs").mkdir()
    (root / "platform" / "AGENTS.md").write_text("# Platform instructions\n", encoding="utf-8")
    (tools / "platform_orchestrator_tasks.py").write_text("# fixture\n", encoding="utf-8")
    (tools / "platform_orchestrator_branches.py").write_text("# fixture\n", encoding="utf-8")
    (tools / "platform_orchestrator.py").write_text("# fixture\n", encoding="utf-8")
    (tools / "platform_verify.py").write_text("# fixture\n", encoding="utf-8")
    (tools / "platform_test_catalog.py").write_text("# fixture\n", encoding="utf-8")
    (tools / "platform_test_runner.py").write_text("# fixture\n", encoding="utf-8")
    (tools / "platform_ci_classifier.py").write_text("# fixture\n", encoding="utf-8")


class PlatformOrchestratorTests(unittest.TestCase):
    def test_role_config_and_supported_fields_are_checked(self) -> None:
        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary)
            write_fixture(root)
            self.assertEqual(orchestrator.check_contracts(root), [])
            role_file = root / ".codex/agents/executor.toml"
            role_file.write_text(
                role_file.read_text(encoding="utf-8") + 'sandbox_mode = "read-only"\n',
                encoding="utf-8",
            )
            self.assertTrue(
                any("unsupported role fields: sandbox_mode" in issue
                    for issue in orchestrator.check_contracts(root))
            )

    def test_guardrail_removal_and_orphan_role_declaration_fail_closed(self) -> None:
        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary)
            write_fixture(root)
            role = root / ".codex/agents/orchestrator.toml"
            role.write_text(
                role.read_text(encoding="utf-8").replace("three levels; ", ""),
                encoding="utf-8",
            )
            (root / ".codex/config.toml").write_text(
                (root / ".codex/config.toml").read_text(encoding="utf-8")
                + '\n[agents.unowned]\ndescription = "orphan"\nconfig_file = "agents/unowned.toml"\n',
                encoding="utf-8",
            )
            issues = orchestrator.check_contracts(root)
            self.assertTrue(any("three levels" in issue for issue in issues))
            self.assertTrue(any("missing role file" in issue for issue in issues))

    def test_removing_default_model_or_disabling_agents_is_rejected(self) -> None:
        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary)
            write_fixture(root)
            config = root / ".codex/config.toml"
            text = config.read_text(encoding="utf-8").replace('enabled = true', 'enabled = false')
            text = text.replace('default_subagent_model = "gpt-6-luna"', '')
            config.write_text(text, encoding="utf-8")
            issues = orchestrator.check_contracts(root)
            self.assertTrue(any("must explicitly keep subagents enabled" in issue for issue in issues))
            self.assertTrue(any("must retain gpt-6-luna" in issue for issue in issues))

    def test_preview_apply_is_idempotent_and_rejects_stale_sources(self) -> None:
        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary)
            write_fixture(root)
            proposal = orchestrator.preview(root)
            self.assertTrue(proposal["changed"])
            self.assertTrue(orchestrator.apply(root, proposal["preview_id"]))
            self.assertEqual(json.loads((root / orchestrator.INDEX_RELATIVE).read_text()), proposal["proposed"])
            current = orchestrator.preview(root)
            self.assertFalse(current["changed"])
            self.assertFalse(orchestrator.apply(root, current["preview_id"]))
            role = root / ".codex/agents/executor.toml"
            role.write_text(role.read_text(encoding="utf-8") + "\n# changed after preview\n", encoding="utf-8")
            with self.assertRaisesRegex(ValueError, "stale preview id"):
                orchestrator.apply(root, current["preview_id"])

    def test_symlinked_role_source_is_rejected(self) -> None:
        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary)
            write_fixture(root)
            role = root / ".codex/agents/executor.toml"
            content = role.read_text(encoding="utf-8")
            role.unlink()
            target = root / "outside.toml"
            target.write_text(content, encoding="utf-8")
            role.symlink_to(target)
            self.assertTrue(
                any("symlink is not allowed" in issue for issue in orchestrator.check_contracts(root))
            )

    def test_index_refuses_symlinked_or_missing_parent(self) -> None:
        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary)
            write_fixture(root)
            docs = root / "platform/docs"
            docs.rmdir()
            outside = root / "outside"
            outside.mkdir()
            docs.symlink_to(outside, target_is_directory=True)
            with self.assertRaisesRegex(ValueError, "index parent must not be a symlink"):
                orchestrator.preview(root)

        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary)
            write_fixture(root)
            (root / "platform/docs").rmdir()
            with self.assertRaisesRegex(ValueError, "index parent is missing"):
                orchestrator.preview(root)

    def test_component_and_skill_add_rename_delete_rebuilds_only_active_entries(self) -> None:
        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary)
            write_fixture(root)
            index = root / orchestrator.INDEX_RELATIVE
            initial = orchestrator.preview(root)
            orchestrator.apply(root, initial["preview_id"])
            self.assertEqual(json.loads(index.read_text(encoding="utf-8"))["components"], [])

            component = root / "platform/apps/new_module"
            component.mkdir(parents=True)
            skill = root / ".agents/skills/new-skill"
            skill.mkdir(parents=True)
            (skill / "SKILL.md").write_text(
                "---\nname: new-skill\ndescription: test skill\n---\n",
                encoding="utf-8",
            )
            added = orchestrator.preview(root)
            self.assertTrue(added["changed"])
            active = added["proposed"]
            component_record = next(item for item in active["components"] if item.get("path") == "platform/apps/new_module")
            self.assertEqual(component_record["executor"], "executor")
            self.assertIn("platform/AGENTS.md", component_record["instructions"])
            self.assertTrue(component_record["required_gates"])
            self.assertIn(
                {"name": "new-skill", "path": ".agents/skills/new-skill/SKILL.md"},
                active["skills"],
            )
            skill_route = orchestrator.route_paths(root, [".agents/skills/new-skill/SKILL.md"])
            self.assertIn(".agents/skills/new-skill/SKILL.md", skill_route["applicable_instructions"])
            self.assertIn("orchestrator", skill_route["role_assignment"]["reviewers"])
            orchestrator.apply(root, added["preview_id"])
            self.assertFalse(orchestrator.preview(root)["changed"])

            renamed_component = root / "platform/apps/renamed_module"
            component.rename(renamed_component)
            renamed_skill = root / ".agents/skills/renamed-skill"
            skill.rename(renamed_skill)
            (renamed_skill / "SKILL.md").write_text(
                "---\nname: renamed-skill\ndescription: test skill\n---\n",
                encoding="utf-8",
            )
            renamed = orchestrator.preview(root)
            self.assertNotIn("platform/apps/new_module", [item.get("path") for item in renamed["proposed"]["components"]])
            self.assertIn("platform/apps/renamed_module", [item.get("path") for item in renamed["proposed"]["components"]])
            self.assertNotIn("new-skill", [item["name"] for item in renamed["proposed"]["skills"]])
            orchestrator.apply(root, renamed["preview_id"])

            renamed_component.rmdir()
            shutil.rmtree(renamed_skill)
            deleted = orchestrator.preview(root)
            self.assertNotIn("platform/apps/renamed_module", [item.get("path") for item in deleted["proposed"]["components"]])
            self.assertEqual(deleted["proposed"]["skills"], [])
            orchestrator.apply(root, deleted["preview_id"])
            self.assertFalse(orchestrator.preview(root)["changed"])

    def test_new_component_path_routes_to_live_instructions_role_and_fail_closed_gates(self) -> None:
        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary)
            write_fixture(root)
            (root / "platform/apps/new_module").mkdir(parents=True)
            route = orchestrator.route_paths(root, ["platform/apps/new_module/source.py"])
            self.assertEqual(route["role_assignment"]["executor"], "executor")
            self.assertEqual(route["applicable_instructions"], ["AGENTS.md", "platform/AGENTS.md"])
            self.assertEqual(route["status"], "broad_ci_required")
            self.assertGreater(len(route["required_gates"]), 1)


if __name__ == "__main__":
    unittest.main()
