#!/usr/bin/env python3
"""Preview or remove an exact integrated private task clone and its named worktrees."""

from __future__ import annotations

import argparse
from dataclasses import dataclass
import hashlib
import json
import os
from pathlib import Path
import re
import stat
import subprocess
import sys

from tools import platform_operator_storage_retention as retention
from tools import platform_release_test_pre_push_guard as guard
from tools import platform_release_test_pre_push_install as installer
from tools import platform_task_scratch as scratch
from tools.platform_task_clone_inventory import Inventory, inventory, remove_inventory
from tools.platform_task_worktree_closeout import CloseoutRefused, _published_head


@dataclass(frozen=True)
class Checkout:
    path: Path
    branch: str
    head: str


def _git(*args: str, index: Path | None = None, objects: Path | None = None) -> bytes:
    """Always use the trusted primary Git directory. Never load the target config."""
    env = guard._environment()
    env["GIT_NO_LAZY_FETCH"] = "1"
    if index is not None:
        env["GIT_INDEX_FILE"] = str(index)
    if objects is not None:
        env["GIT_OBJECT_DIRECTORY"] = str(objects)
    result = subprocess.run(
        [
            "/usr/bin/git", "-C", str(retention.MAIN_CHECKOUT),
            "-c", "core.fsmonitor=false", "-c", "core.hooksPath=/dev/null", *args,
        ],
        env=env, stdin=subprocess.DEVNULL, capture_output=True, timeout=90,
    )
    if result.returncode or result.stderr:
        raise CloseoutRefused("Git inventory could not be verified in the primary checkout")
    return result.stdout


def _verify_primary() -> str:
    primary = retention.MAIN_CHECKOUT
    common = primary / ".git"
    # A primary borrowing its objects from the disposable copy cannot prove
    # their independent existence. Reject redirects before Git reads them.
    mounts = scratch._mountpoints()
    if (
        primary.resolve(strict=True) != primary
        or any(
            not stat.S_ISDIR(path.lstat().st_mode) or str(path) in mounts
            for path in (common, common / "objects", common / "objects/info", common / "objects/pack")
        )
        or any(os.path.lexists(common / name) for name in (
            "commondir", "shallow", "info/grafts",
            "objects/info/alternates", "objects/info/http-alternates",
        ))
    ):
        raise CloseoutRefused("primary Git history and object store must be independent")
    if (
        _git("rev-parse", "--path-format=absolute", "--git-common-dir").strip() != os.fsencode(common)
        or _git("rev-parse", "--show-toplevel").strip() != os.fsencode(primary)
    ):
        raise CloseoutRefused("trusted primary checkout is unavailable")
    dev = _git("rev-parse", "--verify", "refs/remotes/origin/dev^{commit}").decode().strip()
    if _published_head(primary, "dev") != dev:
        raise CloseoutRefused("refresh the primary origin/dev before closeout")
    _verify_sources(primary, dev)
    return dev


def _verify_sources(primary: Path, dev: str) -> None:
    for name in (
        "platform_task_clone_closeout", "platform_task_clone_inventory",
        "platform_task_worktree_closeout", "platform_task_scratch",
        "platform_operator_storage_retention", "platform_release_test_pre_push_guard",
        "platform_release_test_pre_push_install",
    ):
        relative = f"platform/tools/{name}.py"
        path = primary / relative
        if (
            path.resolve(strict=True) != path or not stat.S_ISREG(path.lstat().st_mode)
            or path.read_bytes() != _git("cat-file", "blob", f"{dev}:{relative}")
        ):
            raise CloseoutRefused("trusted closeout helpers differ from origin/dev")


def _paths(checkouts: tuple[Checkout, ...]) -> tuple[int, ...]:
    scratch._validate_tmp_root()
    root = checkouts[0].path.parent
    if (
        not root.is_absolute() or root.parent != scratch.TMP_ROOT
        or not re.fullmatch(r"oldsparky-task-[a-z0-9_]{8}", root.name)
        or root.resolve(strict=True) != root or str(root) in scratch._mountpoints()
        or os.path.ismount(root)
    ):
        raise CloseoutRefused("clone must be a direct child of a private task root")
    identity = scratch._identity(root)
    if identity[0] != scratch.TMP_ROOT.stat().st_dev:
        raise CloseoutRefused("task root crosses a device boundary")
    if (
        len({item.path for item in checkouts}) != len(checkouts)
        or len({item.branch for item in checkouts}) != len(checkouts)
    ):
        raise CloseoutRefused("checkout paths and branches must be unique")
    for item in checkouts:
        if (
            item.path.parent != root or item.path.resolve(strict=True) != item.path
            or not re.fullmatch(r"[a-zA-Z0-9][a-zA-Z0-9_-]{0,79}", item.path.name)
            or Path.cwd().is_relative_to(item.path)
            or retention.MAIN_CHECKOUT.is_relative_to(item.path)
            or item.path.is_relative_to(retention.MAIN_CHECKOUT)
            or not re.fullmatch(r"[a-f0-9]{40}", item.head)
            or guard.BRANCH_RE.fullmatch(f"refs/heads/{item.branch}") is None
        ):
            raise CloseoutRefused("checkout path, branch or HEAD is unsafe")
        _git("check-ref-format", f"refs/heads/{item.branch}")
    return identity


def _verify_config(common: Path) -> None:
    config = _git("config", "--file", str(common / "config"), "--no-includes", "-z", "--list")
    origin = []
    for record in config.rstrip(b"\0").split(b"\0"):
        key, value = record.decode().split("\n", 1)
        if key == "remote.origin.url":
            origin.append(value)
        elif not re.fullmatch(
            r"core\.(repositoryformatversion|filemode|bare|logallrefupdates)"
            r"|remote\.origin\.fetch|branch\.[A-Za-z0-9_./-]+\.(remote|merge)"
            r"|user\.(name|email)", key,
        ):
            raise CloseoutRefused("unexpected clone Git configuration")
    if len(origin) != 1 or origin[0] not in guard.CANONICAL_REMOTES:
        raise CloseoutRefused("clone origin is not the canonical project")


def _verify_guard(common: Path, integrated: set[str]) -> None:
    directory = common / guard.INSTALL_NAME
    hook = common / "hooks/pre-push"
    if not directory.exists() and not hook.exists():
        return
    if (
        not installer._verify_existing(directory, hook, candidate_sha=None, common_dir=common)
        or hook.read_bytes() != installer._hook_bytes(common)
    ):
        raise CloseoutRefused("unrecognized publication hook")
    manifest = json.loads((directory / "manifest.json").read_bytes())
    source = manifest["source_sha"]
    if source not in integrated:
        raise CloseoutRefused("unpublished guard source")
    for name, path in installer._manifest_payload_paths(manifest).items():
        if (directory / name).read_bytes() != _git("cat-file", "blob", f"{source}:{path}"):
            raise CloseoutRefused("publication guard differs from its reviewed source")


def _verify_objects(common: Path) -> None:
    # Include unreachable objects. A clean branch and empty stash alone cannot
    # prove that a private object database has no unique work.
    args = ("cat-file", "--batch-all-objects", "--batch-check=%(objectname) %(objecttype)")
    target = set(_git(*args, objects=common / "objects").splitlines())
    if not target or target.difference(_git(*args).splitlines()):
        raise CloseoutRefused("clone has objects missing from the trusted primary")


def _verify_metadata(
    checkouts: tuple[Checkout, ...], files: Inventory, integrated: set[str],
) -> None:
    common = checkouts[0].path / ".git"
    if not stat.S_ISDIR(files.entries[Path(".git")][2]):
        raise CloseoutRefused("target is not a standalone clone")
    linked = {item.path.name for item in checkouts[1:]}
    refs: dict[str, str] = {}
    logs: list[Path] = []
    metadata_files = {"HEAD", "index", "COMMIT_EDITMSG", "FETCH_HEAD", "ORIG_HEAD", "logs/HEAD"}
    for path, signature in files.entries.items():
        if path.parts[0] != ".git" or len(path.parts) == 1:
            continue
        relative = path.relative_to(".git").as_posix()
        directory = stat.S_ISDIR(signature[2])
        if relative.startswith("worktrees/"):
            _, name, *parts = relative.split("/")
            if name not in linked:
                raise CloseoutRefused("unexpected linked worktree registration")
            if not parts and directory:
                continue
            entry = "/".join(parts)
            # Git may initialize an empty per-worktree refs directory. The
            # inventory checks each descendant separately and allows none there.
            if entry in {"logs", "refs"} and directory:
                continue
            if entry not in metadata_files | {"gitdir", "commondir"} or directory:
                raise CloseoutRefused("locked or unexpected linked worktree metadata")
        elif relative.split("/")[0] == guard.INSTALL_NAME:
            continue  # Closed installer inventory checked separately.
        elif directory:
            if not (
                relative in {
                    "branches", "hooks", "info", "logs", "objects", "objects/info",
                    "objects/pack", "worktrees", guard.EVIDENCE_NAME,
                    f"{guard.EVIDENCE_NAME}/{guard.TICKET_DIR}",
                }
                or re.fullmatch(r"objects/[a-f0-9]{2}", relative)
                or re.fullmatch(r"(?:logs/)?refs(?:/(?:heads|remotes)(?:/[^/]+)*)?", relative)
                or relative == "refs/tags"
            ):
                raise CloseoutRefused("unexpected or private Git directory")
            continue
        elif relative.startswith("hooks/") and relative.endswith(".sample"):
            template = Path("/usr/share/git-core/templates/hooks") / path.name
            if template.read_bytes() != (common / relative).read_bytes():
                raise CloseoutRefused("custom hook requires owner review")
            continue
        elif re.fullmatch(
            r"objects/(?:[a-f0-9]{2}/[a-f0-9]{38}|pack/pack-[a-f0-9]{40}\.(?:idx|pack|rev|bitmap|keep)"
            r"|info/(?:commit-graph|packs))", relative,
        ):
            if relative.startswith("objects/pack/") and not all(
                path.with_suffix(ext) in files.entries for ext in (".pack", ".idx")
            ):
                raise CloseoutRefused("incomplete Git pack inventory")
            if path.suffix == ".keep":
                peer = retention.MAIN_CHECKOUT / path
                if (
                    not all(stat.S_ISREG(peer.with_suffix(ext).lstat().st_mode) for ext in (".idx", ".pack", ".keep"))
                    or signature[6] > 4096
                    or (common / relative).read_bytes() != peer.read_bytes()
                ):
                    raise CloseoutRefused("Git pack retention marker requires owner review")
            continue
        elif re.fullmatch(r"(?:logs/)?refs/(?:heads|remotes/origin)/[A-Za-z0-9._/-]+", relative):
            if relative.endswith(".lock"):
                raise CloseoutRefused("Git lock is present")
            if relative.startswith("refs/"):
                value = (common / relative).read_text().strip()
                if relative == "refs/remotes/origin/HEAD" and value == "ref: refs/remotes/origin/dev":
                    continue
                refs[relative] = value
                continue
        elif relative not in metadata_files | {
            "config", "description", "packed-refs", "info/exclude", "hooks/pre-push",
        }:
            raise CloseoutRefused("unexpected or private Git metadata")
        if "/logs/" in f"/{relative}":
            logs.append(common / relative)
        if path.name == "ORIG_HEAD" and (common / relative).read_text().strip() not in integrated:
            raise CloseoutRefused("unintegrated prior HEAD")

    if Path(".git/packed-refs") in files.entries:
        for line in (common / "packed-refs").read_text().splitlines():
            if line.startswith("#"):
                continue
            sha, ref = line.split(" ", 1)
            if not re.fullmatch(r"refs/(?:heads|remotes/origin)/[A-Za-z0-9._/-]+", ref):
                raise CloseoutRefused("unknown packed ref")
            if sha not in integrated:
                raise CloseoutRefused("packed ref is not integrated into dev")
            refs.setdefault(ref, sha)
    if not set(refs.values()).issubset(integrated):
        raise CloseoutRefused("clone has a ref outside dev history")
    for log in logs:
        for row in log.read_bytes().splitlines():
            old, new, _ = row.split(b" ", 2)
            if any(sha != b"0" * 40 and sha.decode() not in integrated for sha in (old, new)):
                raise CloseoutRefused("clone has a reflog commit outside dev history")

    for index, item in enumerate(checkouts):
        admin = common if index == 0 else common / "worktrees" / item.path.name
        ref = f"refs/heads/{item.branch}"
        if (admin / "HEAD").read_text() != f"ref: {ref}\n" or refs.get(ref) != item.head:
            raise CloseoutRefused("branch or HEAD differs from its binding")
        if index and (
            (item.path / ".git").read_text() != f"gitdir: {admin}\n"
            or (admin / "gitdir").read_text() != f"{item.path / '.git'}\n"
            or (admin / "commondir").read_text() != "../..\n"
        ):
            raise CloseoutRefused("linked worktree registration is not reciprocal")
    _verify_config(common)
    _verify_guard(common, integrated)
    _verify_objects(common)


def _verify_files(item: Checkout, files: Inventory, index: Path) -> None:
    tree = _git("ls-tree", "-r", "-z", item.head)
    expected_index = bytearray()
    tracked: set[Path] = set()
    for row in tree.rstrip(b"\0").split(b"\0"):
        header, name = row.split(b"\t", 1)
        mode, kind, oid = header.split()
        relative = Path(os.fsdecode(name))
        if kind != b"blob" or mode not in {b"100644", b"100755"}:
            raise CloseoutRefused("unsupported tracked content")
        expected_index.extend(b"H " + mode + b" " + oid + b" 0\t" + name + b"\0")
        tracked.update(relative.parents)
        tracked.add(relative)
        signature = files.entries.get(relative)
        if signature is None or not stat.S_ISREG(signature[2]):
            raise CloseoutRefused("tracked file is missing or unsafe")
        if bool(signature[2] & stat.S_IXUSR) != (mode == b"100755"):
            raise CloseoutRefused("tracked file mode changed")
        if relative == retention.TRACKED_ENV_TEMPLATE and (
            stat.S_IMODE(signature[2]) != 0o644
            or signature[6] > retention.TRACKED_ENV_TEMPLATE_MAX_BYTES
        ):
            raise CloseoutRefused("tracked environment template is unsafe")
        # Compare bytes with the primary's published tree even for index flags
        # such as assume-unchanged. No attributes, filters or hooks are invoked.
        blob = hashlib.sha1(f"blob {signature[6]}\0".encode(), usedforsecurity=False)
        fd = os.open(item.path / relative, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK)
        with os.fdopen(fd, "rb") as stream:
            opened = os.fstat(fd)
            if (
                (opened.st_dev, opened.st_ino) != signature[:2]
                or not stat.S_ISREG(opened.st_mode)
            ):
                raise CloseoutRefused("tracked file identity changed")
            for block in iter(lambda: stream.read(1024 * 1024), b""):
                blob.update(block)
        if blob.hexdigest().encode() != oid:
            raise CloseoutRefused("tracked file differs from its published bytes")
    if _git("ls-files", "-v", "--stage", "-z", index=index) != expected_index:
        raise CloseoutRefused("staged or hidden index changes")
    generated: set[Path] = set()
    for relative, signature in files.entries.items():
        if relative in tracked or relative.parts[0] == ".git":
            continue
        if any(parent in generated for parent in relative.parents):
            continue
        if relative == Path("platform/.cache") and Path("platform/.cache/platform-ci-venv") in files.entries:
            continue
        if (
            retention._generated_worktree_root(relative, item.path) != relative
            or relative.name in {"test-results", "playwright-report"}
            or (not stat.S_ISDIR(signature[2]) and not relative.name.endswith(".tsbuildinfo"))
        ):
            raise CloseoutRefused("untracked or unknown ignored checkout content")
        generated.add(relative)


def _idle(path: Path) -> None:
    if scratch._process_references(path):
        raise CloseoutRefused("checkout still has active consumers")


def _remove(
    bound: dict[Path, Inventory], root_identity: tuple[int, ...], dev: str,
) -> None:
    moved: dict[Path, Path] = {}
    verified: dict[Path, Inventory] = {}
    try:
        for path, before in bound.items():
            quarantine = path.with_name(f"{path.name}.cleanup")
            if scratch._identity(path.parent) != root_identity:
                raise CloseoutRefused("private task root changed")
            _idle(path)
            scratch._rename_noreplace(path, quarantine)
            moved[path] = quarantine
            after = inventory(quarantine, root_identity[0])
            # renameat2 changes the root ctime only.
            if before.root[:-1] != after.root[:-1] or before.entries != after.entries:
                raise CloseoutRefused("checkout changed during quarantine")
            verified[quarantine] = after
        if _verify_primary() != dev:
            raise CloseoutRefused("published dev changed during closeout")
        for path, quarantine in moved.items():
            if scratch._identity(path.parent) != root_identity or os.path.lexists(path):
                raise CloseoutRefused("checkout path was rebound")
            if inventory(quarantine, root_identity[0]) != verified[quarantine]:
                raise CloseoutRefused("quarantine changed during publication checks")
            _idle(quarantine)
    except BaseException:
        for path, quarantine in reversed(moved.items()):
            try:
                scratch._rename_noreplace(quarantine, path)
            except scratch.ScratchRefused:
                pass  # Never overwrite a replacement. Owner resolves both names.
        raise

    # Keep the object store until all linked worktrees are gone. On a partial
    # filesystem failure leave any remainder quarantined for the owner.
    for quarantine, files in reversed(verified.items()):
        remove_inventory(quarantine, files)
    if any(os.path.lexists(path) for path in (*moved, *verified)):
        raise CloseoutRefused("original or quarantine path remains after removal")


def closeout(
    checkouts: tuple[Checkout, ...], *, apply: bool = False, expected_digest: str | None = None,
) -> str:
    """Reconstruct the preview independently for apply and bind every identity."""
    if apply != (expected_digest is not None):
        raise CloseoutRefused("apply requires the exact preview digest")
    root = _paths(checkouts)
    dev = _verify_primary()
    integrated = set(_git("rev-list", dev).decode().splitlines())
    common = checkouts[0].path / ".git"
    bound: dict[Path, Inventory] = {}
    digest = hashlib.sha256(repr((root, dev, checkouts)).encode())
    for item in checkouts:
        _idle(item.path)
        if os.path.lexists(item.path.with_name(f"{item.path.name}.cleanup")):
            raise CloseoutRefused("checkout quarantine already exists")
        files = inventory(item.path, root[0])
        bound[item.path] = files
        digest.update(files.digest().encode())
    _verify_metadata(checkouts, bound[checkouts[0].path], integrated)
    for position, item in enumerate(checkouts):
        admin = common if position == 0 else common / "worktrees" / item.path.name
        _verify_files(item, bound[item.path], admin / "index")
    preview = digest.hexdigest()
    if not apply:
        bindings = [
            f"path={item.path} branch={item.branch} head={item.head}" for item in checkouts
        ]
        return "\n".join([*bindings, f"preview: checkouts={len(bound)} dev={dev} digest={preview}"])
    if preview != expected_digest:
        raise CloseoutRefused("preview changed, review a new inventory")
    _remove(bound, root, dev)
    return f"closed: checkouts={len(bound)} dev={dev} digest={preview}"


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__, allow_abbrev=False)
    for name in ("clone", "linked"):
        parser.add_argument(
            f"--{name}", nargs=3, metavar=("PATH", "BRANCH", "HEAD"),
            action="append" if name == "linked" else "store", required=name == "clone",
        )
    parser.add_argument("--apply", action="store_true")
    parser.add_argument("--expected-digest")
    args = parser.parse_args(argv)
    try:
        trusted = retention.MAIN_CHECKOUT / "platform"
        if (
            os.geteuid() != 0 or Path.cwd() != trusted
            or Path(__file__).resolve() != trusted / "tools/platform_task_clone_closeout.py"
            or any(key.startswith("GIT_") for key in os.environ)
        ):
            raise CloseoutRefused("run as root from the trusted primary platform directory in a clean environment")
        checkouts = tuple(
            Checkout(Path(path), branch, head)
            for path, branch, head in [args.clone, *(args.linked or [])]
        )
        print(closeout(checkouts, apply=args.apply, expected_digest=args.expected_digest))
    except (CloseoutRefused, scratch.ScratchRefused) as exc:
        print(f"refused: {exc}", file=sys.stderr)
        return 2
    except (OSError, ValueError, KeyError, subprocess.SubprocessError, installer.InstallError):
        print("refused: incomplete or unsafe clone inventory, inspect original and quarantine paths", file=sys.stderr)
        return 2
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
