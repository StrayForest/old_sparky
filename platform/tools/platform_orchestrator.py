#!/usr/bin/env python3
"""Deterministic contracts and path routing for the project agent profiles.

This module deliberately does not own task/session state.  Verification
ownership comes from ``platform_verify``; instruction scope comes from the
nearest AGENTS.md files; Codex role declarations are the supported TOML files
under ``.codex/agents``.
"""

from __future__ import annotations

import argparse
import hashlib
import json
import os
from pathlib import Path, PurePosixPath
import sys
import tomllib
from typing import Any, Sequence


INDEX_RELATIVE = Path("platform/docs/agent-routing.json")
CONFIG_RELATIVE = Path(".codex/config.toml")
AGENT_DIR_RELATIVE = Path(".codex/agents")
AGENT_FIELDS = {
    "name",
    "description",
    "developer_instructions",
    "model",
    "model_reasoning_effort",
}
CONFIG_AGENT_FIELDS = {"config_file", "description"}
REASONING_EFFORTS = {"minimal", "low", "medium", "high", "xhigh"}
IGNORED_INVENTORY_DIRS = {
    ".git",
    ".next",
    "build",
    "coverage",
    "dist",
    "node_modules",
    "target",
    "venv",
    "__pycache__",
}


def _read_regular(root: Path, relative: Path) -> bytes:
    """Read a repository file without following a symlink at any path segment."""
    current = root
    for part in relative.parts:
        if part in {"", ".", ".."}:
            raise ValueError(f"unsafe repository path: {relative}")
        current = current / part
        if current.is_symlink():
            raise ValueError(f"symlink is not allowed in orchestrator source: {relative}")
    if not current.is_file():
        raise ValueError(f"required regular file is missing: {relative}")
    return current.read_bytes()


def _checked_index_target(root: Path) -> Path:
    """Return the generated index target only when every parent is an existing directory."""
    target = root / INDEX_RELATIVE
    current = root
    for part in INDEX_RELATIVE.parts[:-1]:
        current = current / part
        if current.is_symlink():
            raise ValueError(f"index parent must not be a symlink: {current.relative_to(root)}")
        if not current.exists():
            raise ValueError(f"index parent is missing: {current.relative_to(root)}")
        if not current.is_dir():
            raise ValueError(f"index parent is not a directory: {current.relative_to(root)}")
    if target.is_symlink():
        raise ValueError(f"{INDEX_RELATIVE} must not be a symlink")
    if target.exists() and not target.is_file():
        raise ValueError(f"{INDEX_RELATIVE} must be a regular file")
    return target


def _load_toml(root: Path, relative: Path) -> tuple[dict[str, Any] | None, list[str]]:
    try:
        raw = _read_regular(root, relative)
    except (OSError, ValueError) as exc:
        return None, [str(exc)]
    try:
        value = tomllib.loads(raw.decode("utf-8"))
    except (UnicodeDecodeError, tomllib.TOMLDecodeError) as exc:
        return None, [f"{relative}: invalid TOML: {exc}"]
    if not isinstance(value, dict):
        return None, [f"{relative}: expected a TOML table"]
    return value, []


def _agent_files(root: Path) -> tuple[list[Path], list[str]]:
    directory = root / AGENT_DIR_RELATIVE
    if directory.is_symlink():
        return [], [".codex/agents must not be a symlink"]
    if not directory.is_dir():
        return [], [".codex/agents is missing"]
    files: list[Path] = []
    issues: list[str] = []
    for path in sorted(directory.iterdir(), key=lambda item: item.name):
        if path.is_symlink():
            issues.append(f"{path.relative_to(root)}: symlink is not allowed")
        elif path.is_file() and path.suffix == ".toml":
            files.append(path.relative_to(root))
    return files, issues


def _role_contracts(root: Path) -> tuple[dict[str, dict[str, Any]], list[str], dict[str, bytes]]:
    files, issues = _agent_files(root)
    roles: dict[str, dict[str, Any]] = {}
    sources: dict[str, bytes] = {}
    for relative in files:
        role, errors = _load_toml(root, relative)
        issues.extend(errors)
        if role is None:
            continue
        sources[relative.as_posix()] = (root / relative).read_bytes()
        unknown = set(role) - AGENT_FIELDS
        if unknown:
            issues.append(
                f"{relative}: unsupported role fields: {', '.join(sorted(unknown))}"
            )
        name = role.get("name")
        if not isinstance(name, str) or not name.strip():
            issues.append(f"{relative}: name must be a non-empty string")
            continue
        expected = relative.stem.replace("-", "_")
        if name != expected:
            issues.append(f"{relative}: name must match filename stem {expected!r}")
        if name in roles:
            issues.append(f"{relative}: duplicate role name {name!r}")
            continue
        if not isinstance(role.get("description"), str) or not role["description"].strip():
            issues.append(f"{relative}: description must be a non-empty string")
        if not isinstance(role.get("developer_instructions"), str) or not role[
            "developer_instructions"
        ].strip():
            issues.append(f"{relative}: developer_instructions must be a non-empty string")
        effort = role.get("model_reasoning_effort")
        if effort is not None and effort not in REASONING_EFFORTS:
            issues.append(f"{relative}: unsupported model_reasoning_effort {effort!r}")
        if "model" in role and (not isinstance(role["model"], str) or not role["model"].strip()):
            issues.append(f"{relative}: model must be a non-empty string")
        roles[name] = role
    return roles, issues, sources


def _config_contract(root: Path, roles: dict[str, dict[str, Any]]) -> tuple[list[str], dict[str, bytes]]:
    config, errors = _load_toml(root, CONFIG_RELATIVE)
    if config is None:
        return errors, {}
    sources = {CONFIG_RELATIVE.as_posix(): (root / CONFIG_RELATIVE).read_bytes()}
    agents = config.get("agents")
    if not isinstance(agents, dict):
        return [".codex/config.toml: [agents] table is required"], sources
    top_level_unknown = set(config) - {"agents"}
    if top_level_unknown:
        issues = [
            ".codex/config.toml: unsupported project keys: "
            + ", ".join(sorted(top_level_unknown))
        ]
    else:
        issues = []
    permitted = {
        "enabled",
        "default_subagent_model",
        "default_subagent_reasoning_effort",
        "max_threads",
        "max_depth",
        *roles,
    }
    issues.extend([
        f".codex/config.toml: unsupported [agents] keys: {', '.join(sorted(set(agents) - permitted))}"
    ] if set(agents) - permitted else [])
    if "enabled" in agents and not isinstance(agents["enabled"], bool):
        issues.append(".codex/config.toml [agents].enabled must be boolean")
    if agents.get("enabled") is False:
        issues.append(".codex/config.toml must not disable subagents")
    if agents.get("enabled") is not True:
        issues.append(".codex/config.toml must explicitly keep subagents enabled")
    if "max_threads" in agents:
        issues.append(".codex/config.toml must not pin machine/session slot capacity")
    if "max_depth" in agents:
        if not isinstance(agents["max_depth"], int) or isinstance(agents["max_depth"], bool):
            issues.append(".codex/config.toml [agents].max_depth must be an integer")
        elif agents["max_depth"] > 3:
            issues.append(".codex/config.toml max_depth must not exceed the project policy of 3")
    for field in ("default_subagent_model",):
        if field in agents and (not isinstance(agents[field], str) or not agents[field].strip()):
            issues.append(f".codex/config.toml [agents].{field} must be a non-empty string")
    if agents.get("default_subagent_model") != "gpt-6-luna":
        issues.append(".codex/config.toml must retain gpt-6-luna as the default subagent model")
    effort = agents.get("default_subagent_reasoning_effort")
    if effort is not None and effort not in REASONING_EFFORTS:
        issues.append(f".codex/config.toml has unsupported default reasoning effort {effort!r}")
    if effort != "low":
        issues.append(".codex/config.toml must retain low as the default subagent reasoning effort")
    declared: set[str] = set()
    for name in sorted(roles):
        if name not in agents:
            issues.append(f"role {name!r} is not declared in .codex/config.toml")
    for name, spec in sorted(agents.items()):
        if name in permitted and name not in roles:
            continue
        if not isinstance(spec, dict):
            issues.append(f".codex/config.toml [agents.{name}] must be a table")
            continue
        unknown = set(spec) - CONFIG_AGENT_FIELDS
        if unknown:
            issues.append(
                f".codex/config.toml [agents.{name}] has unsupported keys: "
                f"{', '.join(sorted(unknown))}"
            )
        config_file = spec.get("config_file")
        if not isinstance(config_file, str):
            issues.append(f".codex/config.toml [agents.{name}] needs config_file")
            continue
        relative = PurePosixPath(config_file)
        if relative.is_absolute() or ".." in relative.parts:
            issues.append(f".codex/config.toml [agents.{name}] config_file escapes repository")
            continue
        resolved = (CONFIG_RELATIVE.parent / Path(*relative.parts)).as_posix()
        expected = f".codex/agents/{name.replace('_', '-')}.toml"
        if resolved != expected:
            issues.append(
                f".codex/config.toml [agents.{name}] config_file must resolve to {expected}"
            )
        elif name not in roles:
            issues.append(f".codex/config.toml declares missing role file {resolved}")
        else:
            declared.add(name)
    for name in sorted(set(roles) - declared):
        issues.append(f"role file for {name!r} is not linked by .codex/config.toml")
    return issues, sources


def check_contracts(repo_root: Path) -> list[str]:
    """Return role/config contract issues; this API is used by the docs gate."""
    root = Path(repo_root).resolve()
    roles, issues, _ = _role_contracts(root)
    config_issues, _ = _config_contract(root, roles)
    issues.extend(config_issues)
    for required in ("orchestrator", "executor"):
        if required not in roles:
            issues.append(f"required role {required!r} is missing")
    if roles.get("orchestrator", {}).get("model") != "gpt-6-luna":
        issues.append("orchestrator role must retain the gpt-6-luna model")
    if roles.get("executor", {}).get("model") != "gpt-6-luna":
        issues.append("executor role must retain the gpt-6-luna model")
    required_policy = {
        "orchestrator": (
            "one owner per write scope",
            "three levels",
            "unregistered chats",
            "Keep complete required gates",
            "preserve all",
        ),
        "executor": (
            "Own only the paths",
            "Preserve unrelated edits",
            "canonical checks",
            "do not claim that other chats or agents are connected",
        ),
    }
    for role_name, phrases in required_policy.items():
        text = " ".join(roles.get(role_name, {}).get("developer_instructions", "").split())
        for phrase in phrases:
            if phrase not in text:
                issues.append(f"role {role_name!r} is missing required guardrail: {phrase}")
    # Task ownership and branch audit have their own closed contracts. Delegate
    # those checks instead of duplicating their schema or safety predicates.
    source_root = Path(__file__).resolve().parents[2]
    platform_root = str(root / "platform")
    inserted = platform_root not in sys.path
    if inserted:
        sys.path.insert(0, platform_root)
    try:
        for module_name in (
            "tools.platform_orchestrator_tasks",
            "tools.platform_orchestrator_branches",
        ):
            module_file = root / "platform/tools" / f"{module_name.rsplit('.', 1)[-1]}.py"
            if module_file.is_symlink() or not module_file.is_file():
                issues.append(f"{module_name} source is missing or unsafe")
                continue
            # Temporary repositories exercise role/config contracts only; the
            # delegation APIs are checked against this checkout's real modules.
            if root != source_root:
                continue
            try:
                module = __import__(module_name, fromlist=["check_contracts"])
                checker = getattr(module, "check_contracts")
                issues.extend(checker(root))
            except (ImportError, AttributeError, OSError, ValueError) as exc:
                issues.append(f"{module_name} contract check unavailable: {type(exc).__name__}")
    finally:
        if inserted:
            sys.path.remove(platform_root)
    return sorted(set(issues))


def route_paths(repo_root: Path, paths: Sequence[str]) -> dict[str, Any]:
    """Return the canonical verify plan and applicable repository instructions."""
    root = Path(repo_root).resolve()
    normalized: list[str] = []
    for raw in paths:
        path = PurePosixPath(raw)
        if path.is_absolute() or ".." in path.parts or not raw.strip():
            raise ValueError(f"unsafe changed path: {raw!r}")
        normalized.append(path.as_posix())
    from tools.platform_verify import impact_plan

    plan = impact_plan(normalized)
    instructions = {"AGENTS.md"}
    for path in normalized:
        parts = PurePosixPath(path).parts
        for end in range(1, len(parts)):
            candidate = Path(*parts[:end]) / "AGENTS.md"
            if (root / candidate).is_file() and not (root / candidate).is_symlink():
                instructions.add(candidate.as_posix())
        if path.startswith(".agents/skills/") and path.endswith("/SKILL.md"):
            instructions.add(path)
        if path.startswith(".codex/"):
            instructions.add(path)
            instructions.add(CONFIG_RELATIVE.as_posix())
    plan["applicable_instructions"] = sorted(instructions)
    contract_issues = check_contracts(root)
    if contract_issues:
        raise ValueError("; ".join(contract_issues))
    roles, _, _ = _role_contracts(root)
    reviewers: set[str] = set()
    for path in normalized:
        if path.startswith("platform/apps/platform_web/"):
            reviewers.add("frontend_reviewer")
        if path.startswith(("platform/tools/platform_release_", "platform/deploy/", ".github/workflows/platform-production")):
            reviewers.add("release_safety_reviewer")
        if path.startswith(("platform/tests/", "platform/apps/", "platform/python_packages/")):
            reviewers.add("platform_qa_reviewer")
        if path == "AGENTS.md" or path.endswith("/AGENTS.md") or path.startswith((".codex/", ".agents/")):
            reviewers.add("orchestrator")
    plan["role_assignment"] = {
        "executor": "executor" if "executor" in roles else None,
        "reviewers": sorted(reviewers & set(roles)),
        "basis": "executor owns implementation; reviewer candidates are path-scoped and must be assigned explicitly",
    }
    return plan


def _component_records(root: Path) -> tuple[list[dict[str, Any]], dict[str, bytes]]:
    components: list[dict[str, Any]] = []
    sources: dict[str, bytes] = {}
    for base, kind in (
        (Path("platform/apps"), "application"),
        (Path("platform/python_packages"), "python-package"),
    ):
        directory = root / base
        if directory.is_symlink():
            raise ValueError(f"{base.as_posix()} must not be a symlink")
        if not directory.is_dir():
            continue
        for path in sorted(directory.iterdir(), key=lambda item: item.name):
            if path.is_symlink():
                raise ValueError(f"{path.relative_to(root)}: symlink is not allowed")
            if not path.is_dir():
                continue
            relative = path.relative_to(root).as_posix()
            representative = next(
                (
                    path / name
                    for name in ("AGENTS.md", "README.md", "__init__.py", "package.json")
                    if (path / name).is_file() and not (path / name).is_symlink()
                ),
                path,
            )
            route = route_paths(root, [representative.relative_to(root).as_posix()])
            if representative.is_file():
                sources[f"routing-basis:{representative.relative_to(root).as_posix()}"] = representative.read_bytes()
            assignment = route["role_assignment"]
            status = route.get("status", "broad_ci_required")
            components.append({
                "path": relative,
                "kind": kind,
                "routing_basis": representative.relative_to(root).as_posix(),
                "status": status,
                "executor": assignment["executor"],
                "reviewers": assignment["reviewers"],
                "instructions": route["applicable_instructions"],
                "required_gates": route.get("required_gates", []),
            })
            sources[f"inventory:{relative}"] = b"directory"
    nested_scopes: list[str] = []
    for base in (Path("platform/apps"), Path("platform/python_packages")):
        directory = root / base
        if not directory.is_dir() or directory.is_symlink():
            continue
        for current, directories, files in os.walk(directory, followlinks=False):
            current_path = Path(current)
            kept: list[str] = []
            for name in sorted(directories):
                candidate = current_path / name
                if name in IGNORED_INVENTORY_DIRS or name.startswith((".venv", ".cache")):
                    continue
                if candidate.is_symlink():
                    raise ValueError(f"{candidate.relative_to(root)}: symlink is not allowed")
                kept.append(name)
            directories[:] = kept
            if "AGENTS.md" not in files:
                continue
            instruction = current_path / "AGENTS.md"
            if instruction.is_symlink():
                raise ValueError(f"{instruction.relative_to(root)}: symlink is not allowed")
            relative = instruction.relative_to(root).as_posix()
            nested_scopes.append(relative)
            sources[relative] = instruction.read_bytes()
    if nested_scopes:
        components.append({"instruction_scopes": nested_scopes})
    return components, sources


def _index_bytes(root: Path) -> tuple[bytes, dict[str, bytes]]:
    roles, issues, sources = _role_contracts(root)
    config_issues, config_sources = _config_contract(root, roles)
    issues.extend(config_issues)
    if issues:
        raise ValueError("; ".join(sorted(set(issues))))
    sources.update(config_sources)
    for relative in (
        Path("AGENTS.md"),
        Path("platform/AGENTS.md"),
        Path("platform/tools/platform_orchestrator.py"),
        Path("platform/tools/platform_verify.py"),
        Path("platform/tools/platform_orchestrator_tasks.py"),
        Path("platform/tools/platform_orchestrator_branches.py"),
        Path("platform/tools/platform_test_catalog.py"),
        Path("platform/tools/platform_test_runner.py"),
        Path("platform/tools/platform_ci_classifier.py"),
    ):
        try:
            sources[relative.as_posix()] = _read_regular(root, relative)
        except ValueError as exc:
            raise ValueError(f"orchestrator source binding failed: {exc}") from exc
    skill_root = root / ".agents" / "skills"
    skills: list[dict[str, str]] = []
    if skill_root.is_symlink():
        raise ValueError(".agents/skills must not be a symlink")
    if skill_root.is_dir():
        for directory in sorted(skill_root.iterdir(), key=lambda item: item.name):
            if directory.is_symlink():
                raise ValueError(f"{directory.relative_to(root)}: symlink is not allowed")
            if not directory.is_dir():
                continue
            instruction = directory / "SKILL.md"
            if instruction.is_symlink():
                raise ValueError(f"{instruction.relative_to(root)}: symlink is not allowed")
            if instruction.is_file():
                relative = instruction.relative_to(root).as_posix()
                skill_text = instruction.read_text(encoding="utf-8")
                declared_name = next(
                    (line.partition(":")[2].strip() for line in skill_text.splitlines()[:12]
                     if line.strip().startswith("name:")),
                    "",
                )
                if declared_name != directory.name:
                    raise ValueError(f"{relative}: skill name does not match directory identity")
                skills.append({"name": directory.name, "path": relative})
                sources[relative] = instruction.read_bytes()
    components, component_sources = _component_records(root)
    sources.update(component_sources)
    # Keep the derived index minimal: it supports role discovery. Path-to-gate
    # routing is dynamically sourced from platform_verify.impact_plan().
    payload = {
        "schema": 1,
        "roles": [
            {
                "name": name,
                "description": roles[name]["description"],
                "config_file": f".codex/agents/{name.replace('_', '-')}.toml",
            }
            for name in sorted(roles)
        ],
        "skills": skills,
        "components": components,
        "verification_source": "platform/tools/platform_verify.py",
    }
    return (json.dumps(payload, ensure_ascii=False, indent=2, sort_keys=True) + "\n").encode(), sources


def _digest(data: bytes | None) -> str:
    return "absent" if data is None else hashlib.sha256(data).hexdigest()


def preview(repo_root: Path) -> dict[str, Any]:
    root = Path(repo_root).resolve()
    proposed, sources = _index_bytes(root)
    target = _checked_index_target(root)
    current = target.read_bytes() if target.is_file() else None
    source_identity = "\n".join(
        f"{name}:{hashlib.sha256(content).hexdigest()}" for name, content in sorted(sources.items())
    ).encode()
    prior = _digest(current).encode()
    preview_id = hashlib.sha256(
        b"orchestrator-preview-v1\0" + source_identity + b"\0" + prior + b"\0" + proposed
    ).hexdigest()
    return {
        "preview_id": preview_id,
        "index_path": INDEX_RELATIVE.as_posix(),
        "current_sha256": _digest(current),
        "proposed_sha256": hashlib.sha256(proposed).hexdigest(),
        "changed": current != proposed,
        "proposed": json.loads(proposed),
    }


def apply(repo_root: Path, expected_preview_id: str) -> bool:
    root = Path(repo_root).resolve()
    proposal = preview(root)
    if proposal["preview_id"] != expected_preview_id:
        raise ValueError("stale preview id; source or current index changed")
    target = _checked_index_target(root)
    lock = target.with_name(f".{target.name}.lock")
    if lock.is_symlink():
        raise ValueError("orchestrator index lock must not be a symlink")
    try:
        descriptor = lock.open("x", encoding="ascii")
    except FileExistsError as exc:
        raise ValueError("orchestrator index is already being applied; inspect its lock") from exc
    lock_stat = None
    try:
        lock_stat = lock.stat(follow_symlinks=False)
        descriptor.write(expected_preview_id + "\n")
        descriptor.flush()
        descriptor.close()
        proposed, _ = _index_bytes(root)
        current = target.read_bytes() if target.is_file() else None
        # Recompute after acquiring the exclusive lock to reject stale previews.
        if (
            _digest(current) != proposal["current_sha256"]
            or preview(root)["preview_id"] != expected_preview_id
        ):
            raise ValueError("stale preview id; source or current index changed")
        if current == proposed:
            return False
        temporary = target.with_name(f".{target.name}.{expected_preview_id[:12]}.tmp")
        if temporary.exists() or temporary.is_symlink():
            raise ValueError(f"refusing pre-existing temporary path: {temporary.name}")
        try:
            with temporary.open("xb") as stream:
                stream.write(proposed)
                stream.flush()
            if preview(root)["preview_id"] != expected_preview_id:
                raise ValueError("stale preview id; source or current index changed")
            temporary.replace(target)
        finally:
            if temporary.exists() and not temporary.is_symlink():
                temporary.unlink()
        return True
    finally:
        try:
            current_lock_stat = lock.stat(follow_symlinks=False)
        except FileNotFoundError:
            pass
        else:
            if (current_lock_stat.st_dev, current_lock_stat.st_ino) == (
                lock_stat.st_dev if lock_stat else -1,
                lock_stat.st_ino if lock_stat else -1,
            ):
                lock.unlink()


def main(argv: Sequence[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("command", choices=("preview", "check", "apply"))
    parser.add_argument("--repo-root", type=Path, default=Path(__file__).resolve().parents[2])
    parser.add_argument("--expected-preview-id")
    parser.add_argument("--changed-path", action="append", default=[])
    args = parser.parse_args(argv)
    root = args.repo_root.resolve()
    try:
        issues = check_contracts(root)
        if issues:
            print(json.dumps({"status": "invalid", "issues": issues}, indent=2))
            return 1
        if args.changed_path:
            print(json.dumps(route_paths(root, args.changed_path), indent=2, sort_keys=True))
        if args.command == "preview":
            print(json.dumps(preview(root), indent=2, sort_keys=True))
            return 0
        if args.command == "check":
            proposal = preview(root)
            if proposal["changed"]:
                print(json.dumps({"status": "drift", **proposal}, indent=2, sort_keys=True))
                return 1
            print("platform orchestrator: ok")
            return 0
        if not args.expected_preview_id:
            parser.error("apply requires --expected-preview-id from preview")
        changed = apply(root, args.expected_preview_id)
        print("platform orchestrator: updated" if changed else "platform orchestrator: unchanged")
        return 0
    except (OSError, ValueError) as exc:
        print(f"platform orchestrator: {exc}", file=sys.stderr)
        return 1


if __name__ == "__main__":
    raise SystemExit(main())
